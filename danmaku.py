# -*- coding: utf-8 -*-
"""LivePot 实时弹幕采集与置顶半透明侧边弹幕窗。

零额外第三方依赖（仅使用 Python 标准库 + 现有 playwright + tkinter + ctypes）。
所有 B 站 HTTP 请求一律通过 `_NO_PROXY_OPENER` 直连，避开 Clash/TUN 误代理国内流量。

对外接口：
    BiliDanmakuClient(room_url, on_danmaku, on_status=None, log_fn=None)
    DouyinDanmakuClient(room_url, on_danmaku, on_status=None, log_fn=None)
    DouyuDanmakuClient(room_url, on_danmaku, on_status=None, log_fn=None)
    HuyaDanmakuClient(room_url, on_danmaku, on_status=None, log_fn=None)
    DanmakuFilter(blocked_keywords=(), dedupe_window_sec=3.0, max_same_text=2, min_len=1, enabled=True)
    start_danmaku(url, on_danmaku, on_status=None, log_fn=None)
    DanmakuOverlay(parent=None, font_size=13, opacity=0.78, width=360, height=440, x=None, y=None, on_close=None, on_state_change=None, dm_filter=None)
    format_ass_time(seconds)
    escape_ass_text(text)
    DanmakuRecorder(out_path, fmt=None, duration_sec=8.0, font_size=38, tracks=10, play_res_x=1920, play_res_y=1080)
"""
from __future__ import annotations

import atexit
import base64
import collections
import ctypes
import gzip
import json
import os
import queue
import re
import socket
import ssl
import struct
import threading
import time
import tkinter as tk
import urllib.error
import urllib.parse
import urllib.request
import weakref
from pathlib import Path

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 严格直连 opener：所有国内平台请求不经过系统代理（防 Clash/TUN 劫持国内接口）
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_BASE_DIR = Path(__file__).resolve().parent

GWL_EXSTYLE = -20
GWLP_HWNDPARENT = -8
WS_EX_TOPMOST = 0x00000008
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040
TOPMOST_HEARTBEAT_MS = 250

_ACTIVE_DOUYIN_CLIENTS: weakref.WeakSet = weakref.WeakSet()
_ACTIVE_CLIENTS_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# 通用辅助
# ---------------------------------------------------------------------------

class _BoundedDedupe:
    """保序有界去重集合（O(1) 查找 + 固定上限淘汰最旧键）。"""

    def __init__(self, maxlen: int = 500):
        self._maxlen = max(1, int(maxlen))
        self._order: collections.deque = collections.deque()
        self._seen: set = set()

    def add(self, key) -> bool:
        """若 key 未出现过则记录并返回 True；已存在返回 False。"""
        if key in self._seen:
            return False
        if len(self._order) >= self._maxlen:
            oldest = self._order.popleft()
            self._seen.discard(oldest)
        self._order.append(key)
        self._seen.add(key)
        return True

    def contains(self, key) -> bool:
        return key in self._seen

    def clear(self) -> None:
        self._order.clear()
        self._seen.clear()

    def __len__(self) -> int:
        return len(self._seen)


class DanmakuFilter:
    """弹幕关键词/正则屏蔽 + 滚动时间窗防刷屏节流器（线程安全、零外部依赖）。"""

    def __init__(
        self,
        blocked_keywords=(),
        dedupe_window_sec: float = 3.0,
        max_same_text: int = 2,
        min_len: int = 1,
        enabled: bool = True,
    ):
        self._lock = threading.Lock()
        self._enabled = bool(enabled)
        self._dedupe_window_sec = max(0.0, float(dedupe_window_sec or 0.0))
        self._max_same_text = max(1, int(max_same_text or 1))
        self._min_len = max(0, int(min_len or 0))
        self._substrs: list[str] = []
        self._regexes: list[re.Pattern] = []
        self._recent: dict[str, collections.deque] = {}
        self._dropped = 0
        self.update_rules(blocked_keywords=blocked_keywords)

    def update_rules(
        self,
        blocked_keywords=None,
        dedupe_window_sec=None,
        max_same_text=None,
        enabled=None,
    ) -> None:
        with self._lock:
            if enabled is not None:
                self._enabled = bool(enabled)
            if dedupe_window_sec is not None:
                self._dedupe_window_sec = max(0.0, float(dedupe_window_sec))
            if max_same_text is not None:
                self._max_same_text = max(1, int(max_same_text))
            if blocked_keywords is not None:
                substrs: list[str] = []
                regexes: list[re.Pattern] = []
                for raw in blocked_keywords:
                    kw = str(raw or "").strip()
                    if not kw or kw.startswith("#"):
                        continue
                    if len(kw) >= 2 and kw.startswith("/") and kw.endswith("/"):
                        try:
                            regexes.append(re.compile(kw[1:-1], re.IGNORECASE))
                        except re.error:
                            substrs.append(kw.lower())
                    else:
                        substrs.append(kw.lower())
                self._substrs = substrs
                self._regexes = regexes

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def set_enabled(self, flag: bool) -> bool:
        with self._lock:
            self._enabled = bool(flag)
            return self._enabled

    @property
    def dropped_count(self) -> int:
        with self._lock:
            return self._dropped

    def allow(self, user: str, text: str, now: float | None = None) -> bool:
        """返回 True 表示放行展示，False 表示被关键词或刷屏节流拦截。"""
        with self._lock:
            if not self._enabled:
                return True
            t = re.sub(r"\s+", " ", str(text or "")).strip()
            if len(t) < self._min_len:
                self._dropped += 1
                return False
            low = t.lower()
            u_low = str(user or "").lower()
            for kw in self._substrs:
                if kw in low or kw in u_low:
                    self._dropped += 1
                    return False
            for pat in self._regexes:
                if pat.search(t) or pat.search(str(user or "")):
                    self._dropped += 1
                    return False
            if self._dedupe_window_sec > 0.0:
                ts = time.monotonic() if now is None else float(now)
                norm = re.sub(r"[\s！!？?。.,，~～]+", "", low) or low
                dq = self._recent.get(norm)
                if dq is None:
                    if len(self._recent) >= 400:
                        # 惰性清理最旧键避免长期运行内存增长
                        self._recent.pop(next(iter(self._recent)))
                    dq = collections.deque()
                    self._recent[norm] = dq
                cutoff = ts - self._dedupe_window_sec
                while dq and dq[0] < cutoff:
                    dq.popleft()
                if len(dq) >= self._max_same_text:
                    self._dropped += 1
                    return False
                dq.append(ts)
            return True


def _safe_call(fn, *args, **kwargs) -> None:
    if fn is None:
        return
    try:
        fn(*args, **kwargs)
    except Exception:
        pass


def _http_get_json(url: str, headers: dict | None = None, timeout: float = 4.0) -> dict:
    hdrs = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Encoding": "gzip, identity",
    }
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read()
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        charset = resp.headers.get_content_charset() or "utf-8"
        text = raw.decode(charset, errors="replace")
    data = json.loads(text)
    return data if isinstance(data, dict) else {}


def _load_bili_cookie_header(explicit_cookie: str = "") -> str:
    """读取 B 站 Cookie（优先调用方传入，其次 config.json / 同目录 cookies.txt）。"""
    if explicit_cookie and explicit_cookie.strip():
        return explicit_cookie.strip()

    candidates: list[Path] = []
    cfg_path = _BASE_DIR / "config.json"
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            ck_file = ((cfg.get("cookies") or {}).get("file") or "").strip()
            if ck_file:
                candidates.append(Path(ck_file))
        except Exception:
            pass
    default_ck = _BASE_DIR / "cookies.txt"
    if default_ck not in candidates:
        candidates.append(default_ck)

    for path in candidates:
        if not path.is_file():
            continue
        pairs: dict[str, str] = {}
        try:
            content = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for raw_line in content.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("#HttpOnly_"):
                line = line[len("#HttpOnly_"):]
            elif line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) < 7:
                continue
            domain = parts[0].lstrip(".").lower()
            if domain == "bilibili.com" or domain.endswith(".bilibili.com"):
                name = parts[5].strip()
                value = parts[6].strip()
                if name:
                    pairs[name] = value
        if pairs:
            return "; ".join(f"{k}={v}" for k, v in pairs.items())
    return ""


def _parse_bili_room_id(room_url: str) -> str:
    s = str(room_url or "").strip()
    if not s:
        return ""
    if s.isdigit():
        return s
    candidate = s if "://" in s else f"https://{s}"
    p = urllib.parse.urlparse(candidate)
    m = re.search(r"/(\d+)(?:[/?#]|$)", p.path or "")
    if m:
        return m.group(1)
    qs = urllib.parse.parse_qs(p.query or "")
    for key in ("roomid", "room_id", "id"):
        vals = qs.get(key)
        if vals and vals[0].isdigit():
            return vals[0]
    return ""


# ---------------------------------------------------------------------------
# 1. Bilibili Live 弹幕采集器
# ---------------------------------------------------------------------------

class BiliDanmakuClient:
    """B 站直播间实时弹幕采集器（直连 gethistory 轮询，零代理污染）。"""

    platform = "bilibili"

    def __init__(
        self,
        room_url: str,
        on_danmaku,
        on_status=None,
        log_fn=None,
        poll_interval: float = 1.5,
        timeout: float = 4.0,
        cookie_header: str = "",
    ):
        self.room_url = str(room_url or "").strip()
        self._on_danmaku = on_danmaku
        self._on_status = on_status
        self._log_fn = log_fn
        self._poll_interval = max(0.5, float(poll_interval))
        self._timeout = max(1.0, float(timeout))
        self._cookie_header = str(cookie_header or "").strip()

        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._dedupe = _BoundedDedupe(maxlen=500)
        self.real_room_id: str | None = None

    def _log(self, msg: str) -> None:
        _safe_call(self._log_fn, f"[弹幕/B站] {msg}")

    def _status(self, msg: str) -> None:
        _safe_call(self._on_status, msg)

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start(self) -> "BiliDanmakuClient":
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self
            self._stop_event.clear()
            self._dedupe.clear()
            t = threading.Thread(
                target=self._run,
                name="BiliDanmakuClient",
                daemon=True,
            )
            self._thread = t
            t.start()
        return self

    def stop(self, timeout: float = 3.0) -> None:
        """幂等停止：置位 stop_event 并在 timeout 内回收轮询线程。"""
        self._stop_event.set()
        with self._lock:
            t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            try:
                t.join(timeout=max(0.1, float(timeout)))
            except Exception:
                pass
        with self._lock:
            if self._thread is t and (t is None or not t.is_alive()):
                self._thread = None

    def _resolve_real_room(self, rid: str) -> tuple[str, int | None]:
        url = f"https://api.live.bilibili.com/room/v1/Room/room_init?id={urllib.parse.quote(rid)}"
        try:
            data = _http_get_json(
                url,
                headers={"Referer": f"https://live.bilibili.com/{rid}"},
                timeout=self._timeout,
            )
            if data.get("code") == 0 and isinstance(data.get("data"), dict):
                info = data["data"]
                real_id = str(info.get("room_id") or rid)
                live_status = info.get("live_status")
                return real_id, int(live_status) if live_status is not None else None
        except Exception as exc:
            self._log(f"room_init 解析失败，回退使用房间号 {rid}：{exc}")
        return rid, None

    def _poll_history(self, real_rid: str, cookie_hdr: str) -> list[dict]:
        url = f"https://api.live.bilibili.com/xlive/web-room/v1/dM/gethistory?roomid={urllib.parse.quote(real_rid)}"
        headers = {
            "Referer": f"https://live.bilibili.com/{real_rid}",
            "Origin": "https://live.bilibili.com",
        }
        if cookie_hdr:
            headers["Cookie"] = cookie_hdr
        data = _http_get_json(url, headers=headers, timeout=self._timeout)
        if data.get("code") != 0:
            raise RuntimeError(f"gethistory 返回异常 code={data.get('code')} msg={data.get('message')}")
        inner = data.get("data")
        if not isinstance(inner, dict):
            return []
        room_msgs = inner.get("room")
        return room_msgs if isinstance(room_msgs, list) else []

    def _run(self) -> None:
        rid = _parse_bili_room_id(self.room_url)
        if not rid:
            self._status("无法识别 B 站直播间号")
            self._log(f"无效的 B 站房间链接：{self.room_url}")
            return

        self._status(f"正在连接 B站直播间 {rid}…")
        real_rid, live_status = self._resolve_real_room(rid)
        self.real_room_id = real_rid
        if self._stop_event.is_set():
            return

        cookie_hdr = _load_bili_cookie_header(self._cookie_header)
        connected_msg = (
            f"B站直播间 {real_rid}（未开播，监听中）"
            if live_status == 0
            else f"已连接 B站直播间 {real_rid}"
        )
        self._status(connected_msg)
        self._log(f"开始轮询房间 {real_rid}（原始={rid}，已加载Cookie={'是' if cookie_hdr else '否'}）")

        seeded = False
        err_streak = 0
        no_cookie_hinted = False

        while not self._stop_event.is_set():
            try:
                raw_items = self._poll_history(real_rid, cookie_hdr)
                if self._stop_event.is_set():
                    break

                if err_streak > 0:
                    err_streak = 0
                    self._status(connected_msg)

                parsed = []
                for item in raw_items:
                    if not isinstance(item, dict):
                        continue
                    text = str(item.get("text") or "").strip()
                    if not text:
                        continue
                    timeline = str(item.get("timeline") or "").strip()
                    uid = str(item.get("uid") or "").strip()
                    nickname = str(item.get("nickname") or "").strip()
                    user = nickname or (f"UID:{uid}" if uid else "观众")
                    key = (timeline, uid, text)
                    meta = {
                        "platform": "bilibili",
                        "room_id": real_rid,
                        "uid": uid,
                        "timeline": timeline,
                        "is_admin": bool(item.get("isadmin")),
                        "medal": item.get("medal") or [],
                        "initial": not seeded,
                    }
                    parsed.append((key, user, text, meta))

                if not seeded:
                    # 首次轮询：全部历史键写入去重集合，仅展示最近 3 条，避免旧弹幕刷屏
                    for key, _u, _t, _m in parsed:
                        self._dedupe.add(key)
                    for _key, user, text, meta in parsed[-3:]:
                        if self._stop_event.is_set():
                            break
                        _safe_call(self._on_danmaku, user, text, meta)
                    seeded = True
                    if not parsed and not cookie_hdr and live_status == 1 and not no_cookie_hinted:
                        no_cookie_hinted = True
                        self._status(f"B站直播间 {real_rid}（未登录Cookie，如无弹幕请先扫码登录）")
                else:
                    for key, user, text, meta in parsed:
                        if self._stop_event.is_set():
                            break
                        if self._dedupe.add(key):
                            _safe_call(self._on_danmaku, user, text, meta)

            except Exception as exc:
                if self._stop_event.is_set():
                    break
                err_streak += 1
                self._log(f"轮询异常（第 {err_streak} 次）：{exc}")
                if err_streak >= 3:
                    self._status(f"B站直播间 {real_rid} 连接波动，正在重试…")

            if self._stop_event.wait(self._poll_interval):
                break

        self._log(f"已停止 B站直播间 {real_rid} 弹幕采集")


# ---------------------------------------------------------------------------
# 2. Douyin Live 弹幕采集器
# ---------------------------------------------------------------------------

_DOUYIN_LAUNCH_ARGS = [
    "--mute-audio",
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
]

_DOUYIN_STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
"""

# 注入抖音直播间的 DOM 监听器 + 增量提取函数（幂等可重复调用）
_DOUYIN_DRAIN_JS = r"""
() => {
  const ITEM_SELECTORS = [
    '[class*="webcast-chatroom___item"]',
    '[data-e2e="chatroom-item"]',
    '[class*="webcast-chatroom___list"] > div',
    '[class*="chatroom___item"]'
  ];
  const LIST_SELECTORS = [
    '[class*="webcast-chatroom___list"]',
    '[class*="webcast-chatroom"]',
    '[data-e2e*="chatroom"]'
  ];
  const NOISE_RE = /^(欢迎来到直播间|直播间严禁|抖音倡导|绿色直播|系统提示)/;

  if (!window.__livepotDm) {
    window.__livepotDm = {
      seen: new WeakSet(),
      queue: [],
      observer: null,
      root: null
    };
  }
  const st = window.__livepotDm;

  const cleanText = (s) => (s || '').replace(/\s+/g, ' ').trim();

  const extractNode = (node) => {
    if (!node || node.nodeType !== 1 || st.seen.has(node)) return;
    const rawAll = cleanText(node.innerText || node.textContent || '');
    if (!rawAll) return;

    let user = '';
    let text = '';

    const authorEl = node.querySelector(
      '[class*="webcast-chatroom___author"], [class*="author"], [class*="nickname"], [data-e2e*="user"]'
    );
    const contentEl = node.querySelector(
      '[class*="webcast-chatroom___content"], [class*="content"], [class*="message"], [data-e2e*="content"]'
    );

    if (authorEl) {
      user = cleanText(authorEl.innerText || authorEl.textContent || '').replace(/[：:]\s*$/, '');
    }
    if (contentEl) {
      text = cleanText(contentEl.innerText || contentEl.textContent || '');
      if (user && text.startsWith(user)) {
        text = text.slice(user.length).replace(/^\s*[：:]\s*/, '').trim();
      }
      text = text.replace(/^\s*[：:]\s*/, '').trim();
    }

    if (!text) {
      const m = rawAll.match(/^([^：:]{1,40})[：:]\s*(.+)$/);
      if (m) {
        user = user || cleanText(m[1]);
        text = cleanText(m[2]);
      }
    }

    st.seen.add(node);
    if (!text || NOISE_RE.test(text) || NOISE_RE.test(rawAll)) return;
    if (text.length > 300) text = text.slice(0, 300);

    const nodeId = node.getAttribute('data-id') || node.id || '';
    st.queue.push({ id: nodeId, user: user || '观众', text });
    if (st.queue.length > 300) {
      st.queue.splice(0, st.queue.length - 300);
    }
  };

  const scanContainer = (root) => {
    if (!root || !root.querySelectorAll) return 0;
    let found = 0;
    for (const sel of ITEM_SELECTORS) {
      const nodes = root.querySelectorAll(sel);
      if (nodes && nodes.length > 0) {
        found += nodes.length;
        for (const n of nodes) extractNode(n);
        break;
      }
    }
    return found;
  };

  const findChatRoot = () => {
    for (const sel of LIST_SELECTORS) {
      const el = document.querySelector(sel);
      if (el) return el;
    }
    return null;
  };

  const chatRoot = findChatRoot();
  const targetRoot = chatRoot || document.body;
  if (targetRoot && st.root !== targetRoot) {
    if (st.observer) {
      try { st.observer.disconnect(); } catch (e) {}
    }
    st.root = targetRoot;
    st.observer = new MutationObserver((mutations) => {
      for (const mut of mutations) {
        for (const added of mut.addedNodes) {
          if (!added || added.nodeType !== 1) continue;
          let matched = false;
          for (const sel of ITEM_SELECTORS) {
            try {
              if (added.matches && added.matches(sel)) {
                extractNode(added);
                matched = true;
                break;
              }
            } catch (e) {}
          }
          if (!matched) {
            scanContainer(added);
          }
        }
      }
    });
    try {
      st.observer.observe(targetRoot, { childList: true, subtree: true });
    } catch (e) {}
  }

  const matchedCount = scanContainer(chatRoot || document);

  // 静音并暂停页面视频流，降低无头浏览器 CPU/带宽占用
  try {
    document.querySelectorAll('video').forEach((v) => {
      v.muted = true;
      if (!v.paused) v.pause();
    });
  } catch (e) {}

  // 状态探测（验证码 / 封禁 / 停播）
  const title = cleanText(document.title || '');
  const bodySnippet = cleanText((document.body && document.body.innerText) || '').slice(0, 600);
  const hasCaptchaEl = Boolean(
    document.querySelector('#captcha_container, [class*="captcha"], iframe[src*="verify"]')
  );
  let status = chatRoot || matchedCount > 0 ? 'ok' : 'loading';
  if (
    hasCaptchaEl ||
    /验证码|安全验证|请完成下列验证|滑动拼图|captcha/i.test(title + ' ' + bodySnippet)
  ) {
    status = 'captcha';
  } else if (/直播已结束|主播暂未开播|该直播间已关闭/.test(bodySnippet)) {
    status = 'offline';
  } else if (/访问受限|网络异常/.test(bodySnippet) && !chatRoot) {
    status = 'blocked';
  }

  const items = st.queue.splice(0, st.queue.length);
  return { status, items, title };
}
"""


_BLOCKED_MEDIA_EXTS = (".flv", ".m3u8", ".ts", ".mp4", ".m4s", ".webm", ".aac")


def _should_block_danmaku_resource(resource_type: str, url: str) -> bool:
    """无头浏览器仅采弹幕时拦截音视频/图片/字体流，显著降低带宽与 CPU 占用。"""
    rt = (resource_type or "").lower()
    if rt in ("media", "image", "font"):
        return True
    u = (url or "").lower().split("?", 1)[0]
    return any(u.endswith(ext) for ext in _BLOCKED_MEDIA_EXTS)


def _install_media_blocker(page) -> None:
    def _route_handler(route):
        try:
            req = route.request
            if _should_block_danmaku_resource(req.resource_type, req.url):
                route.abort()
                return
        except Exception:
            pass
        try:
            route.continue_()
        except Exception:
            pass

    try:
        page.route("**/*", _route_handler)
    except Exception:
        pass


def _launch_douyin_browser(pw):
    """按本机 Edge -> Chrome -> 默认 Chromium 顺序启动无头浏览器。"""
    last_exc = None
    for kw in ({"channel": "msedge"}, {"channel": "chrome"}, {}):
        try:
            return pw.chromium.launch(
                headless=True,
                args=_DOUYIN_LAUNCH_ARGS,
                **kw,
            )
        except Exception as exc:
            last_exc = exc
    raise RuntimeError(f"启动无头浏览器失败：{last_exc}")


class DouyinDanmakuClient:
    """抖音直播间实时弹幕采集器（独立线程独占 Playwright 无头 Edge）。"""

    platform = "douyin"

    def __init__(
        self,
        room_url: str,
        on_danmaku,
        on_status=None,
        log_fn=None,
        poll_interval: float = 0.8,
        goto_timeout: float = 25.0,
    ):
        self.room_url = str(room_url or "").strip()
        self._on_danmaku = on_danmaku
        self._on_status = on_status
        self._log_fn = log_fn
        self._poll_interval = max(0.25, float(poll_interval))
        self._goto_timeout = max(5.0, float(goto_timeout))

        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._dedupe = _BoundedDedupe(maxlen=500)

    def _log(self, msg: str) -> None:
        _safe_call(self._log_fn, f"[弹幕/抖音] {msg}")

    def _status(self, msg: str) -> None:
        _safe_call(self._on_status, msg)

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start(self) -> "DouyinDanmakuClient":
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self
            self._stop_event.clear()
            self._dedupe.clear()
            t = threading.Thread(
                target=self._run,
                name="DouyinDanmakuClient",
                daemon=True,
            )
            self._thread = t
            with _ACTIVE_CLIENTS_LOCK:
                _ACTIVE_DOUYIN_CLIENTS.add(self)
            t.start()
        return self

    def stop(self, timeout: float = 5.0) -> None:
        """幂等停止：在专属线程 finally 中关闭 page/context/browser + pw.stop()，零残留 msedge。"""
        self._stop_event.set()
        with self._lock:
            t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            try:
                t.join(timeout=max(0.2, float(timeout)))
            except Exception:
                pass
        with self._lock:
            if self._thread is t and (t is None or not t.is_alive()):
                self._thread = None

    def _run(self) -> None:
        target_url = self.room_url
        if not target_url:
            self._status("无效的抖音直播间链接")
            return
        if "://" not in target_url:
            target_url = f"https://{target_url}"

        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:
            self._log(f"缺少 playwright：{exc}")
            self._status("抖音实时弹幕需要 playwright，请先安装 playwright")
            return

        pw = None
        browser = None
        context = None
        page = None

        try:
            if self._stop_event.is_set():
                return

            self._status("正在启动无头浏览器连接抖音弹幕…")
            pw = sync_playwright().start()
            if self._stop_event.is_set():
                return

            browser = _launch_douyin_browser(pw)
            if self._stop_event.is_set():
                return

            context = browser.new_context(
                user_agent=UA,
                locale="zh-CN",
                viewport={"width": 1280, "height": 800},
            )
            context.add_init_script(_DOUYIN_STEALTH_JS)
            if self._stop_event.is_set():
                return

            page = context.new_page()
            _install_media_blocker(page)
            self._status("正在打开抖音直播间…")
            try:
                page.goto(
                    target_url,
                    wait_until="domcontentloaded",
                    timeout=int(self._goto_timeout * 1000),
                )
            except Exception as exc:
                if self._stop_event.is_set():
                    return
                self._log(f"页面导航告警（继续尝试挂载弹幕监听器）：{exc}")
                self._status("抖音页面加载较慢，仍在尝试监听弹幕…")

            if self._stop_event.is_set():
                return

            last_state = ""
            first_batch = True
            err_streak = 0

            while not self._stop_event.is_set():
                try:
                    res = page.evaluate(_DOUYIN_DRAIN_JS)
                    err_streak = 0
                except Exception as exc:
                    if self._stop_event.is_set():
                        break
                    err_streak += 1
                    self._log(f"DOM 采样异常（第 {err_streak} 次）：{exc}")
                    if err_streak >= 5:
                        self._status("抖音直播页连接已中断，弹幕采集停止")
                        break
                    if self._stop_event.wait(self._poll_interval):
                        break
                    continue

                if self._stop_event.is_set():
                    break

                res = res if isinstance(res, dict) else {}
                state = str(res.get("status") or "loading")
                items = res.get("items") or []

                if state != last_state:
                    last_state = state
                    if state == "ok":
                        self._status("已连接 抖音直播间弹幕")
                    elif state == "captcha":
                        self._status("抖音触发安全验证，暂无法读取实时弹幕")
                        self._log("检测到抖音安全验证/验证码拦截")
                    elif state == "blocked":
                        self._status("抖音访问受限，暂无法读取实时弹幕")
                        self._log("检测到抖音访问受限提示")
                    elif state == "offline":
                        self._status("抖音直播间未开播或已结束")
                    else:
                        self._status("正在等待抖音聊天室加载…")

                if items:
                    normalized = []
                    for it in items:
                        if not isinstance(it, dict):
                            continue
                        user = str(it.get("user") or "").strip() or "观众"
                        text = str(it.get("text") or "").strip()
                        if not text:
                            continue
                        item_id = str(it.get("id") or "").strip()
                        key = (item_id, user, text) if item_id else (user, text)
                        normalized.append((key, user, text, item_id))

                    if first_batch:
                        for key, _u, _t, _iid in normalized:
                            self._dedupe.add(key)
                        for _key, user, text, item_id in normalized[-5:]:
                            if self._stop_event.is_set():
                                break
                            _safe_call(
                                self._on_danmaku,
                                user,
                                text,
                                {
                                    "platform": "douyin",
                                    "room_url": target_url,
                                    "item_id": item_id,
                                    "initial": True,
                                },
                            )
                        first_batch = False
                    else:
                        for key, user, text, item_id in normalized:
                            if self._stop_event.is_set():
                                break
                            if self._dedupe.add(key):
                                _safe_call(
                                    self._on_danmaku,
                                    user,
                                    text,
                                    {
                                        "platform": "douyin",
                                        "room_url": target_url,
                                        "item_id": item_id,
                                        "initial": False,
                                    },
                                )

                if self._stop_event.wait(self._poll_interval):
                    break

        except Exception as exc:
            if not self._stop_event.is_set():
                self._log(f"抖音弹幕线程异常：{exc}")
                self._status("抖音弹幕连接失败（可能被风控拦截或浏览器异常）")
        finally:
            # 严格在创建 Playwright 的同一工作线程中按顺序回收资源，杜绝残留 msedge 进程
            if page is not None:
                try:
                    page.close()
                except Exception:
                    pass
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass
            if pw is not None:
                try:
                    pw.stop()
                except Exception:
                    pass
            self._log("已关闭抖音无头浏览器并停止弹幕采集")


def _cleanup_douyin_clients_at_exit() -> None:
    with _ACTIVE_CLIENTS_LOCK:
        clients = list(_ACTIVE_DOUYIN_CLIENTS)
    for client in clients:
        try:
            client.stop(timeout=5.0)
        except Exception:
            pass


atexit.register(_cleanup_douyin_clients_at_exit)


# ---------------------------------------------------------------------------
# 2.5 斗鱼直播实时弹幕采集器（纯标准库 WSS + 二进制 STT 协议，零第三方依赖）
# ---------------------------------------------------------------------------

_DOUYU_WSS_HOST = "danmuproxy.douyu.com"
_DOUYU_WSS_PORTS = (8506, 8505, 8504, 8503, 8502, 8501)


def _douyu_pack(body: str) -> bytes:
    """按斗鱼 STT 协议打包：4B长度 + 4B长度 + 2B消息类型(689) + 2B保留 + UTF8正文 + \\0。"""
    payload = body.encode("utf-8") + b"\x00"
    length = len(payload) + 8
    return struct.pack("<IIHBB", length, length, 689, 0, 0) + payload


def _douyu_unescape(s: str) -> str:
    return s.replace("@S", "/").replace("@A", "@")


def _douyu_parse_stt(body: str) -> dict:
    out: dict[str, str] = {}
    for kv in body.split("/"):
        if "@=" in kv:
            k, v = kv.split("@=", 1)
            out[_douyu_unescape(k)] = _douyu_unescape(v)
    return out


def _douyu_extract_frames(data: bytes) -> list[dict]:
    """从一条 WebSocket 二进制帧中解析出全部粘包/单包斗鱼 STT 消息字典。"""
    msgs: list[dict] = []
    pos = 0
    total_len = len(data)
    while pos + 12 <= total_len:
        plen = struct.unpack_from("<I", data, pos)[0]
        frame_len = plen + 4
        if plen < 8 or pos + frame_len > total_len:
            break
        raw = data[pos + 12 : pos + frame_len].rstrip(b"\x00").decode("utf-8", errors="replace")
        pos += frame_len
        if raw:
            msgs.append(_douyu_parse_stt(raw))
    return msgs


def _parse_douyu_room_id(room_url: str, resolve_online: bool = True, timeout: float = 4.0) -> str:
    s = str(room_url or "").strip()
    if not s:
        return ""
    if s.isdigit():
        return s
    candidate = s if "://" in s else f"https://{s}"
    p = urllib.parse.urlparse(candidate)
    qs = urllib.parse.parse_qs(p.query or "")
    for key in ("rid", "room_id", "roomid"):
        vals = qs.get(key)
        if vals and vals[0].isdigit():
            return vals[0]
    m = re.search(r"/(\d+)(?:[/?#]|$)", p.path or "")
    if m:
        return m.group(1)
    if not resolve_online:
        return ""
    # 个性域名兜底：通过 _NO_PROXY_OPENER 抓取页面中的 $ROOM.room_id
    try:
        req = urllib.request.Request(candidate, headers={"User-Agent": UA})
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read(262144)
            if raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            html = raw.decode("utf-8", errors="ignore")
        m2 = re.search(r'"room_id"\s*:\s*(\d+)|\$ROOM\.room_id\s*=\s*(\d+)', html)
        if m2:
            return m2.group(1) or m2.group(2) or ""
    except Exception:
        pass
    return ""


def _ws_send_binary(sock, data: bytes) -> None:
    mask = os.urandom(4)
    hdr = bytearray([0x82])
    n = len(data)
    if n < 126:
        hdr.append(0x80 | n)
    elif n < 65536:
        hdr.extend([0x80 | 126, (n >> 8) & 0xFF, n & 0xFF])
    else:
        hdr.append(0x80 | 127)
        hdr.extend(struct.pack(">Q", n))
    hdr.extend(mask)
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
    sock.sendall(bytes(hdr) + masked)


def _ws_send_pong(sock, payload: bytes = b"") -> None:
    mask = os.urandom(4)
    hdr = bytearray([0x8A, 0x80 | min(125, len(payload))])
    hdr.extend(mask)
    p = payload[:125]
    sock.sendall(bytes(hdr) + bytes(b ^ mask[i & 3] for i, b in enumerate(p)))


def _ws_recv_frame(sock) -> tuple[int, bytes]:
    def _exact(n: int) -> bytes:
        out = bytearray()
        while len(out) < n:
            chunk = sock.recv(n - len(out))
            if not chunk:
                raise EOFError("WebSocket closed")
            out.extend(chunk)
        return bytes(out)

    b1, b2 = _exact(2)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    ln = b2 & 0x7F
    if ln == 126:
        ln = struct.unpack(">H", _exact(2))[0]
    elif ln == 127:
        ln = struct.unpack(">Q", _exact(8))[0]
    mask = _exact(4) if masked else b""
    payload = _exact(ln) if ln else b""
    if masked and mask:
        payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return opcode, payload


def _ws_connect_douyu(host: str, port: int, timeout: float = 5.0):
    raw_sock = socket.create_connection((host, port), timeout=timeout)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        ctx.set_ciphers("ALL:@SECLEVEL=0")
    except ssl.SSLError:
        pass
    ssock = ctx.wrap_socket(raw_sock, server_hostname=host)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    hs = (
        f"GET / HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n"
        f"Origin: https://www.douyu.com\r\n"
        f"User-Agent: {UA}\r\n\r\n"
    )
    ssock.sendall(hs.encode("ascii"))
    resp = b""
    while b"\r\n\r\n" not in resp and len(resp) < 8192:
        chunk = ssock.recv(1024)
        if not chunk:
            break
        resp += chunk
    if b"101 " not in resp.split(b"\r\n", 1)[0]:
        ssock.close()
        raise RuntimeError(f"斗鱼 WSS 握手失败：{resp[:120]!r}")
    return ssock


class DouyuDanmakuClient:
    """斗鱼直播间实时弹幕采集器（纯 stdlib WSS + STT 协议，零第三方依赖、毫秒级停机）。"""

    platform = "douyu"

    def __init__(
        self,
        room_url: str,
        on_danmaku,
        on_status=None,
        log_fn=None,
        timeout: float = 5.0,
        heartbeat_sec: float = 40.0,
    ):
        self.room_url = str(room_url or "").strip()
        self._on_danmaku = on_danmaku
        self._on_status = on_status
        self._log_fn = log_fn
        self._timeout = max(1.0, float(timeout))
        self._heartbeat_sec = max(10.0, float(heartbeat_sec))

        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._sock = None
        self._dedupe = _BoundedDedupe(maxlen=500)
        self.room_id: str | None = None

    def _log(self, msg: str) -> None:
        _safe_call(self._log_fn, f"[弹幕/斗鱼] {msg}")

    def _status(self, msg: str) -> None:
        _safe_call(self._on_status, msg)

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start(self) -> "DouyuDanmakuClient":
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self
            self._stop_event.clear()
            self._dedupe.clear()
            t = threading.Thread(target=self._run, name="DouyuDanmakuClient", daemon=True)
            self._thread = t
            t.start()
        return self

    def stop(self, timeout: float = 3.0) -> None:
        """幂等停止：立即关闭底层 socket 解除 recv 阻塞并在 timeout 内回收线程。"""
        self._stop_event.set()
        with self._lock:
            s = self._sock
            self._sock = None
            t = self._thread
        if s is not None:
            try:
                s.close()
            except Exception:
                pass
        if t is not None and t.is_alive() and t is not threading.current_thread():
            try:
                t.join(timeout=max(0.1, float(timeout)))
            except Exception:
                pass
        with self._lock:
            if self._thread is t and (t is None or not t.is_alive()):
                self._thread = None

    def _run(self) -> None:
        rid = _parse_douyu_room_id(self.room_url, resolve_online=True, timeout=self._timeout)
        if not rid:
            self._status("无法识别斗鱼直播间号")
            self._log(f"无效的斗鱼房间链接：{self.room_url}")
            return
        self.room_id = rid
        self._status(f"正在连接 斗鱼直播间 {rid}…")

        backoff = 1.0
        while not self._stop_event.is_set():
            sock = None
            connected_port = None
            last_err = None
            for port in _DOUYU_WSS_PORTS:
                if self._stop_event.is_set():
                    return
                try:
                    sock = _ws_connect_douyu(_DOUYU_WSS_HOST, port, timeout=self._timeout)
                    connected_port = port
                    break
                except Exception as exc:
                    last_err = exc
            if sock is None:
                self._log(f"连接斗鱼弹幕服务器失败：{last_err}")
                self._status(f"斗鱼直播间 {rid} 连接失败，重试中…")
                if self._stop_event.wait(min(backoff, 8.0)):
                    break
                backoff = min(backoff * 2.0, 8.0)
                continue

            backoff = 1.0
            with self._lock:
                self._sock = sock
            try:
                sock.settimeout(1.0)
                _ws_send_binary(sock, _douyu_pack(f"type@=loginreq/roomid@={rid}/"))
                _ws_send_binary(sock, _douyu_pack(f"type@=joingroup/rid@={rid}/gid@=-9999/"))
                self._status(f"已连接 斗鱼直播间 {rid}")
                self._log(f"已连接 {_DOUYU_WSS_HOST}:{connected_port}（房间 {rid}）")
                last_hb = time.monotonic()

                while not self._stop_event.is_set():
                    now = time.monotonic()
                    if now - last_hb >= self._heartbeat_sec:
                        _ws_send_binary(sock, _douyu_pack("type@=mrkl/"))
                        last_hb = now
                    try:
                        opcode, payload = _ws_recv_frame(sock)
                    except socket.timeout:
                        continue
                    if opcode == 0x8:  # close
                        break
                    if opcode == 0x9:  # ping
                        try:
                            _ws_send_pong(sock, payload)
                        except Exception:
                            pass
                        continue
                    if opcode not in (0x1, 0x2) or not payload:
                        continue
                    for msg in _douyu_extract_frames(payload):
                        if msg.get("type") != "chatmsg":
                            continue
                        text = str(msg.get("txt") or "").strip()
                        if not text:
                            continue
                        user = str(msg.get("nn") or "").strip() or "观众"
                        cid = str(msg.get("cid") or "").strip()
                        uid = str(msg.get("uid") or "").strip()
                        key = (cid, uid, text) if cid else (uid, user, text)
                        if self._dedupe.add(key):
                            _safe_call(
                                self._on_danmaku,
                                user,
                                text,
                                {
                                    "platform": "douyu",
                                    "room_id": rid,
                                    "uid": uid,
                                    "cid": cid,
                                    "initial": False,
                                },
                            )
            except Exception as exc:
                if not self._stop_event.is_set():
                    self._log(f"斗鱼弹幕连接中断（将重连）：{exc}")
                    self._status(f"斗鱼直播间 {rid} 连接波动，正在重连…")
            finally:
                with self._lock:
                    if self._sock is sock:
                        self._sock = None
                try:
                    sock.close()
                except Exception:
                    pass

            if not self._stop_event.is_set():
                if self._stop_event.wait(1.5):
                    break

        self._log(f"已停止斗鱼直播间 {rid} 弹幕采集")


# ---------------------------------------------------------------------------
# 2.6 虎牙直播实时弹幕采集器（独立线程无头 Edge + 媒体拦截 + DOM 监听）
# ---------------------------------------------------------------------------

_HUYA_DRAIN_JS = r"""
() => {
  const NOISE_RE = /^(系统消息|主播：|禁止未成年人|虎牙依法|温馨提示|欢迎来到)/;

  if (!window.__livepotHuyaDm) {
    window.__livepotHuyaDm = {
      seen: new WeakSet(),
      queue: [],
      observer: null,
      root: null
    };
  }
  const st = window.__livepotHuyaDm;
  const cleanText = (s) => (s || '').replace(/\s+/g, ' ').trim();

  const extractLi = (li) => {
    if (!li || li.nodeType !== 1 || st.seen.has(li)) return;
    const msgBox = li.querySelector('.msg-normal, .msg-bubble, .msg-onTVLottery') || li;
    const msgEl = msgBox.querySelector('.msg.J_msg, .J_msg, .msg');
    if (!msgEl) {
      // 跳过公告/系统提示卡片（无 .msg 元素）
      st.seen.add(li);
      return;
    }
    const nameEl = msgBox.querySelector('.name.J_userMenu, .J_userMenu, .name');
    const user = cleanText(nameEl ? (nameEl.innerText || nameEl.textContent) : '').replace(/[：:]\s*$/, '');
    let text = cleanText(msgEl.innerText || msgEl.textContent || '');
    st.seen.add(li);
    if (!text || NOISE_RE.test(text)) return;
    if (text.length > 300) text = text.slice(0, 300);
    const cmid = li.getAttribute('data-cmid') || li.id || '';
    st.queue.push({ id: cmid, user: user || '观众', text });
    if (st.queue.length > 300) {
      st.queue.splice(0, st.queue.length - 300);
    }
  };

  const listEl = document.querySelector('#chat-room__list, .chat-room__list');
  if (listEl && st.root !== listEl) {
    if (st.observer) {
      try { st.observer.disconnect(); } catch (e) {}
    }
    st.root = listEl;
    st.observer = new MutationObserver((mutations) => {
      for (const mut of mutations) {
        for (const added of mut.addedNodes) {
          if (added && added.nodeType === 1) extractLi(added);
        }
      }
    });
    try {
      st.observer.observe(listEl, { childList: true });
    } catch (e) {}
  }

  if (listEl) {
    for (const child of listEl.children) extractLi(child);
  }

  try {
    document.querySelectorAll('video').forEach((v) => {
      v.muted = true;
      if (!v.paused) v.pause();
    });
  } catch (e) {}

  const bodySnippet = cleanText((document.body && document.body.innerText) || '').slice(0, 500);
  let status = listEl ? 'ok' : 'loading';
  if (/主播暂未开播|该主播不在播/.test(bodySnippet) && !listEl) {
    status = 'offline';
  }
  const items = st.queue.splice(0, st.queue.length);
  return { status, items, title: cleanText(document.title || '') };
}
"""


def _parse_huya_room_id(room_url: str) -> str:
    s = str(room_url or "").strip()
    if not s:
        return ""
    if "://" not in s and "/" not in s:
        return s
    candidate = s if "://" in s else f"https://{s}"
    p = urllib.parse.urlparse(candidate)
    segs = [seg for seg in (p.path or "").split("/") if seg]
    return segs[0] if segs else ""


class HuyaDanmakuClient:
    """虎牙直播间实时弹幕采集器（独立线程无头 Edge + 拦截视频流 + #chat-room__list 监听）。"""

    platform = "huya"

    def __init__(
        self,
        room_url: str,
        on_danmaku,
        on_status=None,
        log_fn=None,
        poll_interval: float = 0.8,
        goto_timeout: float = 25.0,
    ):
        self.room_url = str(room_url or "").strip()
        self._on_danmaku = on_danmaku
        self._on_status = on_status
        self._log_fn = log_fn
        self._poll_interval = max(0.25, float(poll_interval))
        self._goto_timeout = max(5.0, float(goto_timeout))

        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._dedupe = _BoundedDedupe(maxlen=500)

    def _log(self, msg: str) -> None:
        _safe_call(self._log_fn, f"[弹幕/虎牙] {msg}")

    def _status(self, msg: str) -> None:
        _safe_call(self._on_status, msg)

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start(self) -> "HuyaDanmakuClient":
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self
            self._stop_event.clear()
            self._dedupe.clear()
            t = threading.Thread(target=self._run, name="HuyaDanmakuClient", daemon=True)
            self._thread = t
            with _ACTIVE_CLIENTS_LOCK:
                _ACTIVE_DOUYIN_CLIENTS.add(self)
            t.start()
        return self

    def stop(self, timeout: float = 5.0) -> None:
        """幂等停止：在专属线程 finally 中关闭 page/context/browser + pw.stop()，零残留 msedge。"""
        self._stop_event.set()
        with self._lock:
            t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            try:
                t.join(timeout=max(0.2, float(timeout)))
            except Exception:
                pass
        with self._lock:
            if self._thread is t and (t is None or not t.is_alive()):
                self._thread = None

    def _run(self) -> None:
        target_url = self.room_url
        if not target_url:
            self._status("无效的虎牙直播间链接")
            return
        if "://" not in target_url:
            target_url = f"https://{target_url}"
        rid = _parse_huya_room_id(target_url)

        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:
            self._log(f"缺少 playwright：{exc}")
            self._status("虎牙实时弹幕需要 playwright，请先安装 playwright")
            return

        pw = browser = context = page = None
        try:
            if self._stop_event.is_set():
                return
            self._status(f"正在连接 虎牙直播间 {rid} 弹幕…")
            pw = sync_playwright().start()
            if self._stop_event.is_set():
                return
            browser = _launch_douyin_browser(pw)
            if self._stop_event.is_set():
                return
            context = browser.new_context(
                user_agent=UA,
                locale="zh-CN",
                viewport={"width": 1280, "height": 800},
            )
            context.add_init_script(_DOUYIN_STEALTH_JS)
            if self._stop_event.is_set():
                return
            page = context.new_page()
            _install_media_blocker(page)
            try:
                page.goto(
                    target_url,
                    wait_until="domcontentloaded",
                    timeout=int(self._goto_timeout * 1000),
                )
            except Exception as exc:
                if self._stop_event.is_set():
                    return
                self._log(f"虎牙页面加载告警（继续监听聊天室）：{exc}")

            last_state = ""
            first_batch = True
            err_streak = 0
            while not self._stop_event.is_set():
                try:
                    res = page.evaluate(_HUYA_DRAIN_JS)
                    err_streak = 0
                except Exception as exc:
                    if self._stop_event.is_set():
                        break
                    err_streak += 1
                    self._log(f"虎牙 DOM 采样异常（第 {err_streak} 次）：{exc}")
                    if err_streak >= 5:
                        self._status("虎牙直播页连接中断，弹幕采集停止")
                        break
                    if self._stop_event.wait(self._poll_interval):
                        break
                    continue

                if self._stop_event.is_set():
                    break
                res = res if isinstance(res, dict) else {}
                state = str(res.get("status") or "loading")
                items = res.get("items") or []

                if state != last_state:
                    last_state = state
                    if state == "ok":
                        self._status(f"已连接 虎牙直播间 {rid}")
                    elif state == "offline":
                        self._status(f"虎牙直播间 {rid} 暂未开播")
                    else:
                        self._status(f"正在等待虎牙直播间 {rid} 聊天室加载…")

                if items:
                    normalized = []
                    for it in items:
                        if not isinstance(it, dict):
                            continue
                        user = str(it.get("user") or "").strip() or "观众"
                        text = str(it.get("text") or "").strip()
                        if not text:
                            continue
                        cmid = str(it.get("id") or "").strip()
                        key = (cmid, user, text) if cmid else (user, text)
                        normalized.append((key, user, text, cmid))
                    if first_batch:
                        for key, _u, _t, _cid in normalized:
                            self._dedupe.add(key)
                        for _key, user, text, cmid in normalized[-5:]:
                            if self._stop_event.is_set():
                                break
                            _safe_call(
                                self._on_danmaku,
                                user,
                                text,
                                {"platform": "huya", "room_id": rid, "item_id": cmid, "initial": True},
                            )
                        first_batch = False
                    else:
                        for key, user, text, cmid in normalized:
                            if self._stop_event.is_set():
                                break
                            if self._dedupe.add(key):
                                _safe_call(
                                    self._on_danmaku,
                                    user,
                                    text,
                                    {"platform": "huya", "room_id": rid, "item_id": cmid, "initial": False},
                                )

                if self._stop_event.wait(self._poll_interval):
                    break
        except Exception as exc:
            if not self._stop_event.is_set():
                self._log(f"虎牙弹幕线程异常：{exc}")
                self._status("虎牙弹幕连接失败")
        finally:
            for obj, meth in ((page, "close"), (context, "close"), (browser, "close"), (pw, "stop")):
                if obj is not None:
                    try:
                        getattr(obj, meth)()
                    except Exception:
                        pass
            self._log(f"已关闭虎牙无头浏览器并停止房间 {rid} 弹幕采集")


# ---------------------------------------------------------------------------
# 3. 统一入口
# ---------------------------------------------------------------------------

class _NoopDanmakuClient:
    """不支持平台时返回的空操作控制器，提供统一的 .stop() 接口。"""

    platform = "unsupported"

    def __init__(self, room_url: str = ""):
        self.room_url = room_url

    @property
    def is_running(self) -> bool:
        return False

    def start(self) -> "_NoopDanmakuClient":
        return self

    def stop(self, timeout: float = 0.0) -> None:
        del timeout


def start_danmaku(url: str, on_danmaku, on_status=None, log_fn=None):
    """根据直播间 URL 自动选择 B站 / 抖音 / 斗鱼 / 虎牙 弹幕采集器并启动。

    返回具备 `.stop()` 方法的控制器对象；不支持的平台返回空操作控制器。
    """
    raw = str(url or "").strip()
    if raw:
        candidate = raw if "://" in raw else f"https://{raw}"
        parsed = urllib.parse.urlparse(candidate)
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "").lower()

        if host == "live.bilibili.com" or host.endswith(".live.bilibili.com"):
            client = BiliDanmakuClient(
                raw,
                on_danmaku=on_danmaku,
                on_status=on_status,
                log_fn=log_fn,
            )
            return client.start()

        if (
            host == "live.douyin.com"
            or host.endswith(".live.douyin.com")
            or ("douyin.com" in host and "/follow/live" in path)
        ):
            client = DouyinDanmakuClient(
                raw,
                on_danmaku=on_danmaku,
                on_status=on_status,
                log_fn=log_fn,
            )
            return client.start()

        if host == "douyu.com" or host.endswith(".douyu.com"):
            client = DouyuDanmakuClient(
                raw,
                on_danmaku=on_danmaku,
                on_status=on_status,
                log_fn=log_fn,
            )
            return client.start()

        if host == "huya.com" or host.endswith(".huya.com"):
            client = HuyaDanmakuClient(
                raw,
                on_danmaku=on_danmaku,
                on_status=on_status,
                log_fn=log_fn,
            )
            return client.start()

    _safe_call(on_status, "当前平台暂不支持实时弹幕（已支持 B站 / 抖音 / 斗鱼 / 虎牙直播）")
    return _NoopDanmakuClient(raw)


# ---------------------------------------------------------------------------
# 4. 置顶半透明侧边弹幕浮窗（DanmakuOverlay）
# ---------------------------------------------------------------------------

def _apply_win32_click_through(hwnd_val: int, enabled: bool) -> bool:
    """使用 64 位安全的 Win32 ctypes 调用切换 WS_EX_LAYERED | WS_EX_TRANSPARENT。"""
    if os.name != "nt" or not hwnd_val:
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        is_64bit = ctypes.sizeof(ctypes.c_void_p) == 8
        long_ptr = ctypes.c_ssize_t

        get_parent = user32.GetParent
        get_parent.argtypes = [ctypes.c_void_p]
        get_parent.restype = ctypes.c_void_p

        if is_64bit and hasattr(user32, "GetWindowLongPtrW") and hasattr(user32, "SetWindowLongPtrW"):
            get_long = user32.GetWindowLongPtrW
            set_long = user32.SetWindowLongPtrW
        else:
            get_long = user32.GetWindowLongW
            set_long = user32.SetWindowLongW

        get_long.argtypes = [ctypes.c_void_p, ctypes.c_int]
        get_long.restype = long_ptr
        set_long.argtypes = [ctypes.c_void_p, ctypes.c_int, long_ptr]
        set_long.restype = long_ptr

        set_window_pos = user32.SetWindowPos
        set_window_pos.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
        ]
        set_window_pos.restype = ctypes.c_int

        parent_hwnd = get_parent(ctypes.c_void_p(hwnd_val))
        target_hwnd = ctypes.c_void_p(parent_hwnd if parent_hwnd else hwnd_val)

        # 解除 owner 绑定并维持置顶/无焦点/工具窗样式，防止 PotPlayer 全屏将其压到底层
        set_long(target_hwnd, GWLP_HWNDPARENT, 0)

        style = int(get_long(target_hwnd, GWL_EXSTYLE))
        base = style | WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        if enabled:
            new_style = base | WS_EX_TRANSPARENT
        else:
            new_style = base & ~WS_EX_TRANSPARENT

        set_long(target_hwnd, GWL_EXSTYLE, new_style)
        set_window_pos(
            target_hwnd,
            ctypes.c_void_p(HWND_TOPMOST),
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW | SWP_FRAMECHANGED,
        )
        return True
    except Exception:
        return False


def _assert_win32_topmost(hwnd_val: int) -> bool:
    """非激活重申 HWND_TOPMOST Z 序，确保全屏播放器无法遮挡弹幕浮窗。"""
    if os.name != "nt" or not hwnd_val:
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        get_parent = user32.GetParent
        get_parent.argtypes = [ctypes.c_void_p]
        get_parent.restype = ctypes.c_void_p
        parent_hwnd = get_parent(ctypes.c_void_p(hwnd_val))
        target_hwnd = ctypes.c_void_p(parent_hwnd if parent_hwnd else hwnd_val)
        set_window_pos = user32.SetWindowPos
        set_window_pos.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
        ]
        set_window_pos.restype = ctypes.c_int
        set_window_pos(
            target_hwnd,
            ctypes.c_void_p(HWND_TOPMOST),
            0, 0, 0, 0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
        )
        return True
    except Exception:
        return False


class DanmakuOverlay:
    """置顶半透明侧边实时弹幕浮窗（默认停靠屏幕右侧中部，不与底部字幕窗冲突）。"""

    MAX_LINES = 120

    def __init__(
        self,
        parent=None,
        font_size=13,
        opacity=0.78,
        width=400,
        height=440,
        x=None,
        y=None,
        on_close=None,
        on_state_change=None,
        dm_filter=None,
    ):
        self._owns_root = parent is None
        self._tk_thread_id = threading.get_ident()
        self.win = tk.Tk() if self._owns_root else tk.Toplevel(parent)
        self._on_close = on_close
        self._on_state_change = on_state_change
        self._filter = dm_filter if dm_filter is not None else DanmakuFilter(enabled=False)
        self._closed = False
        self._destroyed = False
        self._ui_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._poll_after_id = None
        self._topmost_after_id = None
        self._win32_styled = False
        self._font_size = max(9, min(32, int(font_size or 13)))
        self._opacity = max(0.20, min(1.0, float(opacity if opacity is not None else 0.78)))
        self._width = max(220, int(width or 360))
        self._height = max(180, int(height or 440))
        self._init_x = x
        self._init_y = y
        self._click_through = False
        self._drag_x = 0
        self._drag_y = 0
        self._dragging = False

        self.win.title("LivePot 实时弹幕")
        self.win.overrideredirect(True)
        self.win.configure(bg="#101010")
        try:
            self.win.wm_attributes("-topmost", True)
            self.win.wm_attributes("-alpha", self._opacity)
        except Exception:
            pass

        self._container = tk.Frame(
            self.win,
            bg="#101010",
            highlightbackground="#282828",
            highlightthickness=1,
        )
        self._container.pack(fill="both", expand=True)

        # 顶部极简控制条：状态 + [A-] [A+] [清空] [穿透:关] [×]
        self._bar = tk.Frame(self._container, bg="#181818", padx=8, pady=4)
        self._bar.pack(fill="x")

        self._status_lbl = tk.Label(
            self._bar,
            text="LivePot 实时弹幕准备中…",
            fg="#A0A0A0",
            bg="#181818",
            font=("Microsoft YaHei UI", 9),
            anchor="w",
        )
        self._status_lbl.pack(side="left", fill="x", expand=True, padx=(0, 4))

        btn_style = dict(
            bg="#262626",
            fg="#DCDCDC",
            activebackground="#3E3E3E",
            activeforeground="#FFFFFF",
            bd=0,
            padx=5,
            pady=1,
            font=("Microsoft YaHei UI", 9),
            cursor="hand2",
        )
        tk.Button(
            self._bar,
            text="A-",
            command=lambda: self.set_font(self._font_size - 1),
            **btn_style,
        ).pack(side="left", padx=1)
        tk.Button(
            self._bar,
            text="A+",
            command=lambda: self.set_font(self._font_size + 1),
            **btn_style,
        ).pack(side="left", padx=1)
        tk.Button(
            self._bar,
            text="清空",
            command=self.clear,
            **btn_style,
        ).pack(side="left", padx=1)
        self._filter_btn = tk.Button(
            self._bar,
            text=f"过滤:{'开' if self._filter.enabled else '关'}",
            command=self.toggle_filter,
            **btn_style,
        )
        self._filter_btn.pack(side="left", padx=1)
        self._ct_btn = tk.Button(
            self._bar,
            text="穿透:关",
            command=self.toggle_click_through,
            **btn_style,
        )
        self._ct_btn.pack(side="left", padx=1)
        tk.Button(
            self._bar,
            text="×",
            command=self.close,
            **btn_style,
        ).pack(side="left", padx=(1, 0))

        # 弹幕滚动区域（只读，最多保留 120 行）
        body = tk.Frame(self._container, bg="#101010", padx=6, pady=4)
        body.pack(fill="both", expand=True)

        self._scrollbar = tk.Scrollbar(body, orient="vertical", width=10)
        self._scrollbar.pack(side="right", fill="y")

        self._text = tk.Text(
            body,
            width=1,
            height=1,
            bg="#101010",
            fg="#F2F2F2",
            insertbackground="#F2F2F2",
            selectbackground="#2C4A63",
            selectforeground="#FFFFFF",
            bd=0,
            highlightthickness=0,
            wrap="word",
            state="disabled",
            cursor="arrow",
            spacing1=2,
            spacing3=2,
            font=("Microsoft YaHei UI", self._font_size),
            yscrollcommand=self._scrollbar.set,
        )
        self._text.pack(side="left", fill="both", expand=True)
        self._scrollbar.config(command=self._text.yview)

        self._configure_text_tags()

        # 支持拖动移动窗口
        for widget in (self.win, self._container, self._bar, self._status_lbl, self._text):
            widget.bind("<ButtonPress-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._on_drag)
            widget.bind("<ButtonRelease-1>", self._end_drag)

        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self._dock_right_middle()
        self._schedule_poll()
        self._schedule_topmost_heartbeat()

    def _is_ui_thread(self) -> bool:
        return threading.get_ident() == self._tk_thread_id

    def _schedule_poll(self) -> None:
        if self._closed:
            return
        try:
            self._poll_after_id = self.win.after(20, self._poll_ui_queue)
        except Exception:
            self._poll_after_id = None

    def _poll_ui_queue(self) -> None:
        self._poll_after_id = None
        if self._closed:
            self._destroy_now()
            return
        self._drain_ui_queue()
        self._schedule_poll()

    def _drain_ui_queue(self) -> None:
        if self._closed:
            return
        pending_msgs: list[tuple[str, str]] = []

        def _flush_msgs() -> None:
            if not pending_msgs or self._closed:
                return
            try:
                self._text.config(state="normal")
                for u, t in pending_msgs:
                    if u:
                        self._text.insert("end", f"{u}: ", "user")
                    self._text.insert("end", f"{t}\n", "msg")
                # 每条弹幕占 1 逻辑行；end-1c 为 "<行数+1>.0"
                total_lines = int(self._text.index("end-1c").split(".")[0]) - 1
                if total_lines > self.MAX_LINES:
                    excess = total_lines - self.MAX_LINES
                    self._text.delete("1.0", f"{excess + 1}.0")
                self._text.see("end")
                self._text.config(state="disabled")
            except Exception:
                pass
            pending_msgs.clear()

        while not self._closed:
            try:
                item = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            if item[0] == "push":
                pending_msgs.append((item[1], item[2]))
            else:
                _flush_msgs()
                try:
                    item[1]()
                except Exception:
                    pass
        _flush_msgs()

    def _run_ui(self, fn) -> None:
        """无死锁线程安全投递：非 UI 线程仅入无锁队列，UI 线程用 after(0, ...) 立即派发。"""
        if self._closed:
            return
        self._ui_queue.put(("fn", fn))
        if self._is_ui_thread():
            try:
                self.win.after(0, self._drain_ui_queue)
            except Exception:
                pass

    def _configure_text_tags(self) -> None:
        self._text.config(font=("Microsoft YaHei UI", self._font_size))
        self._text.tag_configure(
            "user",
            foreground="#66CCFF",
            font=("Microsoft YaHei UI", self._font_size, "bold"),
        )
        self._text.tag_configure(
            "msg",
            foreground="#F2F2F2",
            font=("Microsoft YaHei UI", self._font_size),
        )

    def _dock_right_middle(self) -> None:
        """恢复已保存位置（自动夹紧到当前屏幕），首次或越界时停靠在屏幕右侧中部。"""
        try:
            self.win.update_idletasks()
            sw = max(320, self.win.winfo_screenwidth())
            sh = max(240, self.win.winfo_screenheight())
            req_bar_w = int(self._bar.winfo_reqwidth() or 0) + 22
            w = min(max(self._width, req_bar_w), max(220, sw - 20))
            h = min(self._height, max(180, sh - 160))
            if self._init_x is not None and self._init_y is not None:
                px = max(0, min(int(self._init_x), max(0, sw - w - 6)))
                py = max(0, min(int(self._init_y), max(0, sh - h)))
            else:
                px = max(0, sw - w - 16)
                py = max(24, (sh - h) // 2 - 36)
                if sh >= h + 180:
                    py = min(py, sh - h - 160)
                py = max(0, min(py, max(0, sh - h)))
            geo = f"{w}x{h}+{px}+{py}"
            try:
                self.win.wm_attributes("-alpha", 0.0)
            except Exception:
                pass
            self.win.geometry(geo)
            self.win.update()
            self.win.geometry(geo)
            try:
                self.win.wm_attributes("-alpha", self._opacity)
            except Exception:
                pass
            self._keep_topmost()
        except Exception:
            pass

    def _emit_state(self) -> None:
        if self._on_state_change is None or self._closed:
            return
        try:
            st = {
                "win_x": int(self.win.winfo_x()),
                "win_y": int(self.win.winfo_y()),
                "win_w": int(self.win.winfo_width() or self._width),
                "win_h": int(self.win.winfo_height() or self._height),
                "font_size": int(self._font_size),
                "opacity": round(float(self._opacity), 2),
                "filter_enabled": bool(self._filter.enabled),
            }
            _safe_call(self._on_state_change, st)
        except Exception:
            pass

    def toggle_filter(self, enabled=None) -> bool:
        """切换弹幕关键词/刷屏过滤开关。"""
        target = (not self._filter.enabled) if enabled is None else bool(enabled)
        self._filter.set_enabled(target)

        def _apply():
            if self._closed:
                return
            try:
                self._filter_btn.config(text=f"过滤:{'开' if target else '关'}")
                self._emit_state()
            except Exception:
                pass

        if self._is_ui_thread():
            self._drain_ui_queue()
            _apply()
        else:
            self._run_ui(_apply)
        return target

    def _keep_topmost(self) -> None:
        if self._closed:
            return
        try:
            self.win.wm_attributes("-topmost", True)
            if os.name == "nt":
                hwnd_val = int(self.win.winfo_id())
                if not self._win32_styled:
                    self._win32_styled = _apply_win32_click_through(hwnd_val, self._click_through)
                else:
                    _assert_win32_topmost(hwnd_val)
            else:
                self.win.lift()
        except Exception:
            pass

    def _schedule_topmost_heartbeat(self) -> None:
        if self._closed:
            return
        try:
            self._topmost_after_id = self.win.after(TOPMOST_HEARTBEAT_MS, self._topmost_tick)
        except Exception:
            self._topmost_after_id = None

    def _topmost_tick(self) -> None:
        self._topmost_after_id = None
        if self._closed:
            return
        if not self._dragging:
            self._keep_topmost()
        self._schedule_topmost_heartbeat()

    def _start_drag(self, event) -> None:
        self._dragging = True
        self._drag_x = event.x_root - self.win.winfo_x()
        self._drag_y = event.y_root - self.win.winfo_y()

    def _on_drag(self, event) -> None:
        if not self._dragging or self._closed:
            return
        x = event.x_root - self._drag_x
        y = event.y_root - self._drag_y
        try:
            sw = max(320, self.win.winfo_screenwidth())
            sh = max(240, self.win.winfo_screenheight())
            ww = self.win.winfo_width()
            if ww <= 10:
                ww = self._width
            x = max(-ww + 60, min(x, sw - 60))
            y = max(0, min(y, sh - 36))
            self.win.geometry(f"+{int(x)}+{int(y)}")
        except Exception:
            pass

    def _end_drag(self, event=None) -> None:
        del event
        was_dragging = self._dragging
        self._dragging = False
        if was_dragging:
            self._emit_state()

    def push(self, user: str, text: str, meta=None) -> bool:
        """线程安全：过滤后追加一条弹幕并保持最多 120 行，返回是否通过过滤。"""
        del meta
        if self._closed:
            return False
        u = re.sub(r"[\r\n]+", " ", str(user or "")).strip()
        t = re.sub(r"[\r\n]+", " ", str(text or "")).strip()
        if not t and not u:
            return False
        if self._filter is not None and not self._filter.allow(u, t):
            return False
        self._ui_queue.put(("push", u, t))
        if self._is_ui_thread():
            try:
                self.win.after(0, self._drain_ui_queue)
            except Exception:
                pass
        return True

    def set_status(self, msg: str) -> None:
        """线程安全：更新顶部状态标签。"""
        text = re.sub(r"[\r\n]+", " ", str(msg or "")).strip()

        def _apply():
            if self._closed:
                return
            try:
                self._status_lbl.config(text=text)
            except Exception:
                pass

        self._run_ui(_apply)

    def set_font(self, px: int) -> int:
        """调整弹幕字体字号（9~32 px），线程安全。"""
        size = max(9, min(32, int(px)))
        self._font_size = size

        def _apply():
            if self._closed:
                return
            try:
                self._configure_text_tags()
                self._emit_state()
            except Exception:
                pass

        if self._is_ui_thread():
            self._drain_ui_queue()
            _apply()
        else:
            self._run_ui(_apply)
        return self._font_size

    def set_opacity(self, a: float) -> float:
        """调整窗口透明度（0.20~1.00），线程安全。"""
        alpha = max(0.20, min(1.0, float(a)))
        self._opacity = alpha

        def _apply():
            if self._closed:
                return
            try:
                self.win.wm_attributes("-alpha", self._opacity)
                self._emit_state()
            except Exception:
                pass

        if self._is_ui_thread():
            self._drain_ui_queue()
            _apply()
        else:
            self._run_ui(_apply)
        return self._opacity

    def toggle_click_through(self, enabled=None) -> bool:
        """切换 Windows 鼠标穿透（WS_EX_LAYERED | WS_EX_TRANSPARENT，64 位 ctypes）。"""
        target = (not self._click_through) if enabled is None else bool(enabled)
        self._click_through = target

        def _apply():
            if self._closed:
                return
            try:
                self._ct_btn.config(text=f"穿透:{'开' if self._click_through else '关'}")
                self.win.update_idletasks()
                _apply_win32_click_through(int(self.win.winfo_id()), self._click_through)
            except Exception:
                pass

        if self._is_ui_thread():
            self._drain_ui_queue()
            _apply()
        else:
            self._run_ui(_apply)
        return self._click_through

    def clear(self) -> None:
        """清空当前弹幕显示区，线程安全。"""
        def _apply():
            if self._closed:
                return
            try:
                self._text.config(state="normal")
                self._text.delete("1.0", "end")
                self._text.config(state="disabled")
            except Exception:
                pass

        if self._is_ui_thread():
            self._drain_ui_queue()
            _apply()
        else:
            self._run_ui(_apply)

    def close(self) -> None:
        """幂等关闭弹幕窗并触发 on_close 回调。"""
        if self._closed:
            return
        self._closed = True
        cb = self._on_close
        self._on_close = None
        _safe_call(cb)

        if self._is_ui_thread():
            self._destroy_now()

    def _destroy_now(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        if self._topmost_after_id is not None:
            try:
                self.win.after_cancel(self._topmost_after_id)
            except Exception:
                pass
            self._topmost_after_id = None
        if self._poll_after_id is not None:
            try:
                self.win.after_cancel(self._poll_after_id)
            except Exception:
                pass
            self._poll_after_id = None
        try:
            if self._owns_root:
                self.win.quit()
            self.win.destroy()
        except Exception:
            pass

    def mainloop(self) -> None:
        if self._owns_root and not self._closed:
            self.win.mainloop()


# ---------------------------------------------------------------------------
# 实时弹幕录制器（PotPlayer 原生滚动 .ass 字幕 / .txt 文本记录）
# ---------------------------------------------------------------------------

def format_ass_time(seconds: float) -> str:
    """将非负秒数格式化为 ASS 时间戳 ``H:MM:SS.cc``（厘秒精度，负数/异常值钳位到 0）。"""
    try:
        val = float(seconds)
    except (TypeError, ValueError):
        val = 0.0
    if val != val or val == float("inf") or val <= 0.0:
        return "0:00:00.00"
    total_cs = int(round(val * 100.0))
    cs = total_cs % 100
    total_s = total_cs // 100
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def escape_ass_text(text: str) -> str:
    """清理换行并转义 ASS 特殊字符（\\、{、}），防止弹幕文本破坏 ASS 覆写标签。"""
    if text is None:
        return ""
    s = str(text).replace("\x00", "")
    s = re.sub(r"[\r\n]+", " ", s)
    # ASS 中 { } 为覆写标签定界符，\ 可触发 \N/\n/\h 控制序列；
    # 转为全角字符可彻底杜绝标签注入，且在 Microsoft YaHei / PotPlayer 中正常渲染。
    s = s.replace("\\", "＼").replace("{", "｛").replace("}", "｝")
    return s.strip()


def _estimate_ass_width(text: str, font_size: int) -> int:
    """估算单行弹幕在指定字号下的渲染像素宽度（区分全角/CJK 与半角字符）。"""
    units = 0.0
    for ch in text:
        if ch == " ":
            units += 0.35
        elif ord(ch) > 0x7F:
            units += 1.0
        else:
            units += 0.58
    return max(font_size, int(round(units * font_size)) + font_size)


class DanmakuRecorder:
    """线程安全的实时弹幕录制器，支持 PotPlayer 原生滚动 ``.ass`` 字幕与 ``.txt`` 文本记录。

    所有输出文件统一以 UTF-8 with BOM（UTF-8-SIG）编码写入，确保 PotPlayer 与 Windows 记事本
    打开中文弹幕零乱码。
    """

    def __init__(
        self,
        out_path: str | os.PathLike,
        fmt: str | None = None,
        duration_sec: float = 8.0,
        font_size: int = 38,
        tracks: int = 10,
        play_res_x: int = 1920,
        play_res_y: int = 1080,
    ) -> None:
        self._path = Path(out_path)
        if fmt is None or not str(fmt).strip():
            detected = "txt" if self._path.suffix.lower() == ".txt" else "ass"
        else:
            detected = str(fmt).strip().lower().lstrip(".")
            if detected not in ("ass", "txt"):
                raise ValueError(
                    f"Unsupported danmaku record format: {fmt!r} (expected 'ass' or 'txt')"
                )
        self._fmt = detected
        self._duration_sec = max(0.5, float(duration_sec))
        self._font_size = max(12, int(font_size))
        self._tracks = max(1, int(tracks))
        self._play_res_x = max(320, int(play_res_x))
        self._play_res_y = max(240, int(play_res_y))

        self._lock = threading.Lock()
        self._count = 0
        self._closed = False
        self._started_at = time.monotonic()

        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._fp = self._path.open("w", encoding="utf-8", newline="\n")
        try:
            # 立即写入 UTF-8 BOM（\xef\xbb\xbf），即使 0 条弹幕也可被 PotPlayer/记事本正确识别编码
            self._fp.write("\ufeff")
            if self._fmt == "ass":
                self._write_ass_header()
            self._fp.flush()
        except Exception:
            self.close()
            raise

    def _write_ass_header(self) -> None:
        header = (
            "[Script Info]\n"
            "; Script generated by LivePot DanmakuRecorder\n"
            "Title: LivePot Danmaku\n"
            "ScriptType: v4.00+\n"
            "WrapStyle: 2\n"
            "ScaledBorderAndShadow: yes\n"
            "YCbCr Matrix: TV.709\n"
            f"PlayResX: {self._play_res_x}\n"
            f"PlayResY: {self._play_res_y}\n"
            "\n"
            "[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
            "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
            "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding\n"
            f"Style: Danmaku,Microsoft YaHei,{self._font_size},"
            "&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,"
            "-1,0,0,0,100,100,0,0,1,2,1,7,0,0,0,1\n"
            "\n"
            "[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        )
        self._fp.write(header)

    @property
    def count(self) -> int:
        with self._lock:
            return self._count

    @property
    def path(self) -> Path:
        return self._path

    @property
    def fmt(self) -> str:
        return self._fmt

    def add(self, user: str, text: str, rel_sec: float | None = None) -> int:
        """线程安全地追加一条弹幕并立即刷新落盘，返回累计条数（空内容或已关闭返回 0）。"""
        if self._fmt == "ass":
            escaped_text = escape_ass_text(text)
            if not escaped_text:
                return 0
            clean_user = ""
            clean_text = ""
        else:
            escaped_text = ""
            clean_user = re.sub(
                r"[\r\n]+", " ", "" if user is None else str(user)
            ).replace("\x00", "").strip()
            clean_text = re.sub(
                r"[\r\n]+", " ", "" if text is None else str(text)
            ).replace("\x00", "").strip()
            if not clean_text:
                return 0

        with self._lock:
            if self._closed or self._fp is None:
                return 0

            if rel_sec is None:
                rel = max(0.0, time.monotonic() - self._started_at)
            else:
                try:
                    rel = float(rel_sec)
                except (TypeError, ValueError):
                    rel = 0.0
                if rel != rel or rel == float("inf") or rel < 0.0:
                    rel = 0.0

            if self._fmt == "ass":
                track_idx = self._count % self._tracks
                y = 48 + track_idx * (self._font_size + 10)
                end_sec = rel + self._duration_sec
                est_w = _estimate_ass_width(escaped_text, self._font_size)
                x1 = self._play_res_x
                x2 = -est_w
                start = format_ass_time(rel)
                end = format_ass_time(end_sec)
                line = (
                    f"Dialogue: 0,{start},{end},Danmaku,,0,0,0,,"
                    f"{{\\move({x1},{y},{x2},{y})}}{escaped_text}\n"
                )
            else:
                total_tenths = int(round(rel * 10.0))
                mm, rem_tenths = divmod(total_tenths, 600)
                ss = rem_tenths / 10.0
                line = f"[{mm:02d}:{ss:04.1f}] {clean_user}: {clean_text}\n"

            self._fp.write(line)
            self._fp.flush()
            self._count += 1
            return self._count

    def close(self) -> None:
        """幂等刷盘并关闭输出文件句柄。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            fp = self._fp
            self._fp = None
        if fp is not None:
            try:
                fp.flush()
            except Exception:
                pass
            try:
                fp.close()
            except Exception:
                pass

    def __enter__(self) -> "DanmakuRecorder":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        self.close()
        return False


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("用法: python -X utf8 danmaku.py <B站或抖音直播间URL>")
        raise SystemExit(1)

    target = sys.argv[1]
    ctrl_box: dict = {"ctrl": None}

    def _on_close():
        c = ctrl_box.get("ctrl")
        if c is not None:
            c.stop()

    overlay = DanmakuOverlay(on_close=_on_close)
    ctrl_box["ctrl"] = start_danmaku(
        target,
        on_danmaku=overlay.push,
        on_status=overlay.set_status,
        log_fn=print,
    )
    overlay.mainloop()
