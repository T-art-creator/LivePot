# -*- coding: utf-8 -*-
"""LivePot 开播雷达 + B站多P/番剧选集 + 统一中文画质标签。

零额外第三方依赖（仅使用 Python 标准库与现有 `huya` 模块只读调用）。
所有国内平台 HTTP 请求一律通过 `_NO_PROXY_OPENER` 直连，避开 Clash 系统代理污染。

对外接口：
    check_live_status(url, timeout=8.0) -> dict
    check_many(favorites, max_workers=6, timeout=8.0) -> dict
    fetch_bili_parts(url, cookie_header="", timeout=10.0) -> list
    friendly_quality_label(platform, name, raw_label=None) -> str
    LiveMonitor
"""
from __future__ import annotations

import concurrent.futures
import gzip
import inspect
import json
import re
import threading
import time
import urllib.parse
import urllib.request

import huya

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 严格直连 opener：所有国内平台请求不经过系统代理（防 Clash/TUN 误代理国内接口）
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_BILI_BV_RE = re.compile(r"\b(BV[0-9A-Za-z]{10,})\b")
_BILI_AV_RE = re.compile(r"(?i)(?:/video/|/|\b)av(\d+)")
_BILI_EP_RE = re.compile(r"(?i)/ep(\d+)")
_BILI_SS_RE = re.compile(r"(?i)/ss(\d+)")

_QUALITY_EXACT_MAP = {
    "best": "自动（最高画质）",
    "worst": "流畅（最低档）",
    "audio_only": "仅音频",
    "hls": "原画 (HLS)",
    "hls_alt": "原画 备用 (HLS)",
    "httpstream": "原画 (FLV)",
    "httpstream_alt": "原画 备用 (FLV)",
    "full_hd1": "原画（full_hd1）",
    "hd1": "高清（hd1）",
    "sd2": "标清（sd2）",
    "sd1": "流畅（sd1）",
}

_RES_RE = re.compile(r"^(\d{3,4})p(\d+)?(?:_alt(\d*))?$", re.IGNORECASE)
_STREAM_ALT_RE = re.compile(r"^(hls|httpstream)_alt(\d+)$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# 基础辅助
# ---------------------------------------------------------------------------

def _detect_platform(url: str) -> str:
    host = (urllib.parse.urlparse(url).netloc or "").lower()
    if "huya.com" in host:
        return "huya"
    if "douyu.com" in host:
        return "douyu"
    if "bilibili.com" in host or "b23.tv" in host:
        return "bilibili"
    if "douyin.com" in host:
        return "douyin"
    if "kuaishou.com" in host:
        return "kuaishou"
    if "twitch.tv" in host:
        return "twitch"
    if "youtube.com" in host or "youtu.be" in host:
        return "youtube"
    return "other"


def _is_vod_url(url: str) -> bool:
    p = urllib.parse.urlparse(url)
    host = (p.netloc or "").lower()
    path = p.path or ""
    if "bilibili.com" in host or "b23.tv" in host:
        return "/video/" in path or "/bangumi/" in path
    if "douyin.com" in host:
        return (
            "/video/" in path
            or "/share/video/" in path
            or "modal_id=" in (p.query or "")
        )
    if "youtube.com" in host or "youtu.be" in host:
        return "/watch" in path or "/shorts/" in path or "youtu.be" in host
    return False


def _http_get_json(url: str, headers: dict | None = None, timeout: float = 8.0) -> dict:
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


def _fmt_duration(seconds: int) -> str:
    sec = max(0, int(seconds or 0))
    if sec >= 3600:
        return f"{sec // 3600:02d}:{(sec % 3600) // 60:02d}:{sec % 60:02d}"
    return f"{sec // 60:02d}:{sec % 60:02d}"


def _make_status(
    url: str,
    platform: str,
    live: bool | None = None,
    title: str = "",
    author: str = "",
    online: int = 0,
    status_text: str = "⚪ 暂未自动探测",
) -> dict:
    return {
        "url": url,
        "platform": platform,
        "live": live,
        "title": str(title or "").strip(),
        "author": str(author or "").strip(),
        "online": int(online or 0),
        "status_text": status_text,
    }


# ---------------------------------------------------------------------------
# A) 开播状态检测
# ---------------------------------------------------------------------------

def _check_bilibili_live(url: str, timeout: float) -> dict:
    p = urllib.parse.urlparse(url)
    m = re.search(r"/(\d+)", p.path or "")
    if not m:
        return _make_status(url, "bilibili", live=None, status_text="⚪ 暂未自动探测")
    rid = m.group(1)

    api = f"https://api.live.bilibili.com/room/v1/Room/get_info?room_id={rid}"
    data = _http_get_json(api, headers={"Referer": "https://live.bilibili.com/"}, timeout=timeout)
    if data.get("code") != 0 or not isinstance(data.get("data"), dict):
        return _make_status(url, "bilibili", live=None, status_text="⚪ 检测失败")

    info = data["data"]
    title = info.get("title") or ""
    online = int(info.get("online") or 0)
    live_status = info.get("live_status")
    author = ""

    uid = info.get("uid")
    if uid:
        try:
            uinfo = _http_get_json(
                f"https://api.live.bilibili.com/live_user/v1/Master/info?uid={uid}",
                headers={"Referer": "https://live.bilibili.com/"},
                timeout=min(timeout, 4.0),
            )
            author = (((uinfo.get("data") or {}).get("info") or {}).get("uname")) or ""
        except Exception:
            author = ""

    if live_status == 1:
        return _make_status(
            url, "bilibili",
            live=True, title=title, author=author, online=online,
            status_text=f"🟢 直播中 ({online}人气)",
        )
    return _make_status(
        url, "bilibili",
        live=False, title=title, author=author, online=online,
        status_text="⚫ 未开播",
    )


def _check_huya_live(url: str, timeout: float) -> dict:
    del timeout  # huya.resolve_room 使用内置超时，不改动 huya.py
    target = url if "://" in url else f"https://{url}"
    try:
        room, _data, info, _cdns, _qualities = huya.resolve_room(target)
    except huya.OfflineError:
        return _make_status(url, "huya", live=False, status_text="⚫ 未开播")
    except huya.ResolveError as exc:
        msg = str(exc)
        if "未提供直播流" in msg:
            return _make_status(url, "huya", live=False, status_text="⚫ 未开播")
        return _make_status(url, "huya", live=None, status_text="⚪ 检测失败")
    except Exception:
        return _make_status(url, "huya", live=None, status_text="⚪ 检测失败")

    info = info if isinstance(info, dict) else {}
    room = room if isinstance(room, dict) else {}
    title = info.get("introduction") or room.get("introduction") or ""
    author = info.get("nick") or room.get("nick") or ""
    online = int(info.get("totalCount") or room.get("totalCount") or 0)
    return _make_status(
        url, "huya",
        live=True, title=title, author=author, online=online,
        status_text="🟢 直播中",
    )


def _check_douyu_live(url: str, timeout: float) -> dict:
    p = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(p.query or "")
    rid = (qs.get("rid") or [""])[0]
    if not rid:
        segs = [s for s in (p.path or "").split("/") if s]
        for seg in reversed(segs):
            if seg.isdigit():
                rid = seg
                break
        if not rid and segs:
            rid = segs[-1]
    if not rid:
        return _make_status(url, "douyu", live=None, status_text="⚪ 暂未自动探测")

    api = f"https://open.douyucdn.cn/api/RoomApi/room/{urllib.parse.quote(rid)}"
    data = _http_get_json(api, headers={"Referer": "https://www.douyu.com/"}, timeout=timeout)
    if data.get("error") != 0 or not isinstance(data.get("data"), dict):
        return _make_status(url, "douyu", live=None, status_text="⚪ 检测失败")

    info = data["data"]
    title = info.get("room_name") or ""
    author = info.get("owner_name") or ""
    online = int(info.get("online") or info.get("hn") or 0)
    is_live = str(info.get("room_status")) == "1"
    if is_live:
        st = f"🟢 直播中 ({online}人气)" if online > 0 else "🟢 直播中"
        return _make_status(url, "douyu", live=True, title=title, author=author,
                            online=online, status_text=st)
    return _make_status(url, "douyu", live=False, title=title, author=author,
                        online=0, status_text="⚫ 未开播")


def _check_douyin_live(url: str, timeout: float) -> dict:
    p = urllib.parse.urlparse(url)
    host = (p.netloc or "").lower()
    rid = ""
    if host.startswith("live.douyin.com"):
        m = re.match(r"/+([0-9A-Za-z_]+)", p.path or "")
        if m:
            rid = m.group(1)
    else:
        m = re.search(r"/live/([0-9A-Za-z_]+)", p.path or "")
        if m:
            rid = m.group(1)
    if not rid:
        return _make_status(url, "douyin", live=None, status_text="⚪ 点播时检测")

    api = (
        "https://live.douyin.com/webcast/room/web/enter/"
        f"?aid=6383&device_platform=web&enter_from=web_live&web_rid={urllib.parse.quote(rid)}"
    )
    headers = {
        "Referer": f"https://live.douyin.com/{rid}",
        "Cookie": "__ac_nonce=064000000000000000001; ttwid=1%7C",
    }
    try:
        data = _http_get_json(api, headers=headers, timeout=timeout)
    except Exception:
        return _make_status(url, "douyin", live=None, status_text="⚪ 点播时检测")

    inner = data.get("data")
    if not isinstance(inner, dict):
        return _make_status(url, "douyin", live=None, status_text="⚪ 点播时检测")

    rooms = inner.get("data")
    if not isinstance(rooms, list) or not rooms or not isinstance(rooms[0], dict):
        return _make_status(url, "douyin", live=None, status_text="⚪ 点播时检测")

    room = rooms[0]
    status = room.get("status")
    user = inner.get("user") if isinstance(inner.get("user"), dict) else {}
    owner = room.get("owner") if isinstance(room.get("owner"), dict) else {}
    title = room.get("title") or ""
    author = user.get("nickname") or owner.get("nickname") or ""
    online = int(room.get("user_count") or 0)

    if status == 2:
        st = f"🟢 直播中 ({online}人)" if online > 0 else "🟢 直播中"
        return _make_status(url, "douyin", live=True, title=title, author=author,
                            online=online, status_text=st)
    if status in (4, 0):
        return _make_status(url, "douyin", live=False, title=title, author=author,
                            online=0, status_text="⚫ 未开播")
    return _make_status(url, "douyin", live=None, title=title, author=author,
                        online=online, status_text="⚪ 点播时检测")


def check_live_status(url: str, timeout: float = 8.0) -> dict:
    """探测单个直播间/视频链接的开播状态。

    返回 dict:
        {"url", "platform", "live", "title", "author", "online", "status_text"}
    任何网络或解析异常都会安全兜底，绝不向调用方抛出未捕获异常。
    """
    raw_url = (url or "").strip()
    if not raw_url:
        return _make_status(raw_url, "other", live=None, status_text="⚪ 暂未自动探测")

    parsed_url = raw_url if "://" in raw_url else f"https://{raw_url}"
    platform = _detect_platform(parsed_url)

    if _is_vod_url(parsed_url):
        return _make_status(raw_url, platform, live=None, status_text="🎬 点播")

    host = (urllib.parse.urlparse(parsed_url).netloc or "").lower()
    try:
        if platform == "bilibili" and "live.bilibili.com" in host:
            res = _check_bilibili_live(parsed_url, timeout)
            res["url"] = raw_url
            return res
        if platform == "huya":
            res = _check_huya_live(parsed_url, timeout)
            res["url"] = raw_url
            return res
        if platform == "douyu":
            res = _check_douyu_live(parsed_url, timeout)
            res["url"] = raw_url
            return res
        if platform == "douyin" and (
            host.startswith("live.douyin.com")
            or "/live/" in (urllib.parse.urlparse(parsed_url).path or "")
        ):
            res = _check_douyin_live(parsed_url, timeout)
            res["url"] = raw_url
            return res
    except Exception:
        fallback = "⚪ 点播时检测" if platform == "douyin" else "⚪ 检测失败"
        return _make_status(raw_url, platform, live=None, status_text=fallback)

    return _make_status(raw_url, platform, live=None, status_text="⚪ 暂未自动探测")


# ---------------------------------------------------------------------------
# B) 并发批量检测收藏列表
# ---------------------------------------------------------------------------

def check_many(favorites: list, max_workers: int = 6, timeout: float = 8.0) -> dict:
    """并发检测多个收藏链接的开播状态，返回 `{url: status_dict}`。

    `favorites` 既支持纯 URL 字符串列表，也支持 LivePot 的收藏 dict 列表
    （元素含 `"url"` 键）。
    """
    urls = []
    seen = set()
    for item in (favorites or []):
        u = item.get("url") if isinstance(item, dict) else item
        if not isinstance(u, str):
            continue
        u = u.strip()
        if u and u not in seen:
            seen.add(u)
            urls.append(u)

    if not urls:
        return {}

    workers = max(1, min(int(max_workers or 6), len(urls)))
    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        future_map = {
            pool.submit(check_live_status, u, timeout): u
            for u in urls
        }
        for fut in concurrent.futures.as_completed(future_map):
            u = future_map[fut]
            try:
                results[u] = fut.result()
            except Exception:
                results[u] = _make_status(
                    u, _detect_platform(u), live=None, status_text="⚪ 检测失败"
                )
    return results


# ---------------------------------------------------------------------------
# C) B站多P分集 / 番剧剧集列表
# ---------------------------------------------------------------------------

def _resolve_b23_short(url: str, timeout: float) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
        return resp.geturl() or url


def fetch_bili_parts(url: str, cookie_header: str = "", timeout: float = 10.0) -> list:
    """拉取 B 站视频多 P 分集或番剧选集列表；非 B 站链接或出错时返回 `[]`。

    每项结构：
        {"page": int, "part": str, "duration": int, "label": str, "url": str}
    """
    raw = (url or "").strip()
    if not raw:
        return []

    target = raw if "://" in raw else f"https://{raw}"
    p = urllib.parse.urlparse(target)
    host = (p.netloc or "").lower()

    if "b23.tv" in host:
        try:
            target = _resolve_b23_short(target, timeout)
            p = urllib.parse.urlparse(target)
            host = (p.netloc or "").lower()
        except Exception:
            return []

    if "bilibili.com" not in host:
        return []

    headers = {"Referer": "https://www.bilibili.com/"}
    if cookie_header:
        headers["Cookie"] = cookie_header

    path = p.path or ""

    # 1. 番剧/影视剧集（/bangumi/play/ep... 或 ss...）
    ep_m = _BILI_EP_RE.search(path)
    ss_m = _BILI_SS_RE.search(path)
    if "/bangumi/" in path or ep_m or ss_m:
        try:
            if ep_m:
                api = f"https://api.bilibili.com/pgc/view/web/season?ep_id={ep_m.group(1)}"
            elif ss_m:
                api = f"https://api.bilibili.com/pgc/view/web/season?season_id={ss_m.group(1)}"
            else:
                return []
            data = _http_get_json(api, headers=headers, timeout=timeout)
            if data.get("code") != 0:
                return []
            episodes = ((data.get("result") or {}).get("episodes")) or []
            out = []
            for idx, ep in enumerate(episodes, start=1):
                if not isinstance(ep, dict):
                    continue
                ep_id = ep.get("id") or ep.get("ep_id")
                if not ep_id:
                    continue
                short_t = str(ep.get("title") or "").strip()
                long_t = str(ep.get("long_title") or "").strip()
                show_t = str(ep.get("show_title") or "").strip()
                if show_t:
                    part_title = show_t
                elif short_t and long_t and short_t != long_t:
                    prefix = f"第{short_t}话" if short_t.isdigit() else short_t
                    part_title = f"{prefix} {long_t}"
                else:
                    part_title = long_t or (f"第{short_t}话" if short_t.isdigit() else short_t) or f"第{idx}话"

                raw_dur = int(ep.get("duration") or 0)
                # PGC 接口 duration 通常为毫秒，规范化为秒
                dur_sec = raw_dur // 1000 if raw_dur >= 10000 else raw_dur
                label = (
                    f"P{idx} · {part_title} ({_fmt_duration(dur_sec)})"
                    if dur_sec > 0
                    else f"P{idx} · {part_title}"
                )
                out.append({
                    "page": idx,
                    "part": part_title,
                    "duration": dur_sec,
                    "label": label,
                    "url": f"https://www.bilibili.com/bangumi/play/ep{ep_id}",
                })
            return out
        except Exception:
            return []

    # 2. 普通投稿视频（BV... 或 av...）
    bv_m = _BILI_BV_RE.search(target)
    av_m = _BILI_AV_RE.search(target) if not bv_m else None
    if not bv_m and not av_m:
        return []

    try:
        if bv_m:
            bvid = bv_m.group(1)
            api = f"https://api.bilibili.com/x/player/pagelist?bvid={bvid}"
            base_url = f"https://www.bilibili.com/video/{bvid}"
        else:
            aid = av_m.group(1)
            api = f"https://api.bilibili.com/x/player/pagelist?aid={aid}"
            base_url = f"https://www.bilibili.com/video/av{aid}"

        data = _http_get_json(api, headers=headers, timeout=timeout)
        if data.get("code") != 0 or not isinstance(data.get("data"), list):
            return []

        out = []
        for idx, item in enumerate(data["data"], start=1):
            if not isinstance(item, dict):
                continue
            page = int(item.get("page") or idx)
            part = str(item.get("part") or f"P{page}").strip()
            dur_sec = int(item.get("duration") or 0)
            label = (
                f"P{page} · {part} ({_fmt_duration(dur_sec)})"
                if dur_sec > 0
                else f"P{page} · {part}"
            )
            out.append({
                "page": page,
                "part": part,
                "duration": dur_sec,
                "label": label,
                "url": f"{base_url}?p={page}",
            })
        return out
    except Exception:
        return []


# ---------------------------------------------------------------------------
# D) 统一中文画质标签映射
# ---------------------------------------------------------------------------

def friendly_quality_label(platform: str, name: str, raw_label: str | None = None) -> str:
    """将 streamlink / 各平台隐晦画质档位名映射为统一的友好中文标签。"""
    del platform  # 预留平台扩展位
    key = (name or "").strip().lower()
    if key in _QUALITY_EXACT_MAP:
        return _QUALITY_EXACT_MAP[key]

    m_alt = _STREAM_ALT_RE.match(key)
    if m_alt:
        kind = "HLS" if m_alt.group(1).lower() == "hls" else "FLV"
        idx = m_alt.group(2)
        return f"原画 备用{idx} ({kind})"

    m_res = _RES_RE.match(key)
    if m_res:
        height = m_res.group(1)
        fps = m_res.group(2)
        alt = m_res.group(3)
        base = f"{height}P {fps}帧" if fps else f"{height}P"
        if alt is not None:
            return f"{base} 备用{alt}" if alt else f"{base} 备用"
        return base

    return raw_label if raw_label else (name or "")


# ---------------------------------------------------------------------------
# E) 后台开播状态轮询监控
# ---------------------------------------------------------------------------

class LiveMonitor:
    """收藏直播间后台开播监控器（仅在未开播 -> 开播边沿触发回调）。

    - 首轮轮询仅记录基线状态（除非显式设置 `notify_on_first_poll=True`），
      避免软件启动时对已开播主播刷屏提醒。
    - 瞬时探测失败（`live is None`）不覆盖已记录的 `True`/`False` 状态，
      避免网络抖动引发重复提醒。
    - 后台休眠基于 `threading.Event.wait`，调用 `stop()` 可在毫秒级退出。
    - 默认探测函数为 `check_many`，国内平台请求严格走 `_NO_PROXY_OPENER` 直连。
    """

    def __init__(
        self,
        get_favorites_fn,
        on_went_live,
        on_batch_result=None,
        log_fn=None,
        interval_sec: float = 120.0,
        max_workers: int = 4,
        check_fn=None,
        notify_on_first_poll: bool = False,
        timeout: float = 8.0,
    ) -> None:
        self._get_favorites_fn = get_favorites_fn
        self._on_went_live = on_went_live
        self._on_batch_result = on_batch_result
        self._log_fn = log_fn
        self._interval_sec: float = max(0.1, float(interval_sec))
        self._max_workers: int = max(1, int(max_workers or 4))
        self._check_fn = check_fn if check_fn is not None else check_many
        self._notify_on_first_poll: bool = bool(notify_on_first_poll)
        self._timeout: float = max(1.0, float(timeout))

        self._lock = threading.Lock()
        self._poll_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._stop_event.set()
        self._wakeup_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._seeded: bool = False
        self._prev_live: dict[str, bool | None] = {}
        self._last_went_live: dict | None = None
        self._last_results: dict[str, dict] = {}

    @property
    def is_running(self) -> bool:
        with self._lock:
            t = self._thread
            stopped = self._stop_event.is_set()
        return bool(t is not None and t.is_alive() and not stopped)

    @property
    def interval_sec(self) -> float:
        with self._lock:
            return self._interval_sec

    @property
    def last_went_live(self) -> dict | None:
        with self._lock:
            return dict(self._last_went_live) if self._last_went_live is not None else None

    @property
    def last_results(self) -> dict[str, dict]:
        with self._lock:
            return dict(self._last_results)

    def set_interval(self, sec: float) -> None:
        new_interval = max(0.1, float(sec))
        with self._lock:
            self._interval_sec = new_interval
            wake_ev = self._wakeup_event
        wake_ev.set()

    def start(self) -> "LiveMonitor":
        """启动后台监控线程（幂等，返回 self）。"""
        with self._lock:
            if (
                self._thread is not None
                and self._thread.is_alive()
                and not self._stop_event.is_set()
            ):
                return self
            stop_ev = threading.Event()
            wake_ev = threading.Event()
            self._stop_event = stop_ev
            self._wakeup_event = wake_ev
            t = threading.Thread(
                target=self._run_loop,
                args=(stop_ev, wake_ev),
                name="LivePot-LiveMonitor",
                daemon=True,
            )
            self._thread = t
            interval_snapshot = self._interval_sec
            t.start()
        self._log(f"[LiveMonitor] 后台开播监控已启动（间隔 {interval_snapshot:g}s）")
        return self

    def stop(self, timeout: float = 3.0) -> None:
        """停止后台监控线程（幂等，基于 Event 秒级唤醒退出）。"""
        with self._lock:
            self._stop_event.set()
            self._wakeup_event.set()
            t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=max(0.0, float(timeout)))
        with self._lock:
            if self._thread is t and (t is None or not t.is_alive()):
                self._thread = None

    def poll_once(self) -> list[tuple[dict, dict]]:
        """立即执行一轮开播探测，返回本轮新开播的 `(fav_item, status_dict)` 列表。"""
        return self._poll_internal(stop_ev=None)

    def _log(self, msg: str) -> None:
        if callable(self._log_fn):
            try:
                self._log_fn(msg)
            except Exception:
                pass

    def _invoke_checker(self, favorites: list) -> dict:
        if self._check_fn is check_many:
            return check_many(
                favorites,
                max_workers=self._max_workers,
                timeout=self._timeout,
            )
        try:
            sig = inspect.signature(self._check_fn)
        except (TypeError, ValueError):
            return self._check_fn(favorites)

        kwargs: dict = {}
        has_var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD
            for p in sig.parameters.values()
        )
        kw_kinds = (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
        p_workers = sig.parameters.get("max_workers")
        if has_var_kw or (p_workers is not None and p_workers.kind in kw_kinds):
            kwargs["max_workers"] = self._max_workers
        p_timeout = sig.parameters.get("timeout")
        if has_var_kw or (p_timeout is not None and p_timeout.kind in kw_kinds):
            kwargs["timeout"] = self._timeout
        return self._check_fn(favorites, **kwargs)

    def _poll_internal(self, stop_ev: threading.Event | None) -> list[tuple[dict, dict]]:
        with self._poll_lock:
            if stop_ev is not None and stop_ev.is_set():
                return []

            try:
                raw_favs = self._get_favorites_fn() if callable(self._get_favorites_fn) else []
            except Exception as exc:
                self._log(f"[LiveMonitor] 读取收藏列表失败：{exc}")
                return []

            normalized_favs: list[dict] = []
            url_to_fav: dict[str, dict] = {}
            for item in (raw_favs or []):
                if isinstance(item, dict):
                    u = str(item.get("url") or "").strip()
                    fav_obj = item
                elif isinstance(item, str):
                    u = item.strip()
                    fav_obj = {"name": u, "url": u}
                else:
                    continue
                if u and u not in url_to_fav:
                    url_to_fav[u] = fav_obj
                    normalized_favs.append(fav_obj)

            if normalized_favs:
                try:
                    raw_results = self._invoke_checker(normalized_favs)
                    results = raw_results if isinstance(raw_results, dict) else {}
                except Exception as exc:
                    self._log(f"[LiveMonitor] 开播探测失败：{exc}")
                    return []
            else:
                results = {}

            if stop_ev is not None and stop_ev.is_set():
                return []

            newly_live: list[tuple[dict, dict]] = []
            with self._lock:
                was_seeded = self._seeded
                for stale_url in list(self._prev_live.keys()):
                    if stale_url not in url_to_fav:
                        del self._prev_live[stale_url]

                for url, fav_item in url_to_fav.items():
                    status = results.get(url)
                    if status is None and isinstance(fav_item, dict):
                        status = results.get(fav_item.get("url"))
                    if not isinstance(status, dict):
                        continue

                    curr = status.get("live")
                    if curr is True:
                        prev = self._prev_live.get(url)
                        self._prev_live[url] = True
                        if (not was_seeded and self._notify_on_first_poll) or (
                            was_seeded and prev is False
                        ):
                            newly_live.append((fav_item, status))
                    elif curr is False:
                        self._prev_live[url] = False
                    else:
                        self._prev_live.setdefault(url, None)

                self._seeded = True
                self._last_results = dict(results)

            if callable(self._on_batch_result):
                try:
                    self._on_batch_result(dict(results))
                except Exception as exc:
                    self._log(f"[LiveMonitor] on_batch_result 回调异常：{exc}")

            for fav_item, status in newly_live:
                if stop_ev is not None and stop_ev.is_set():
                    break
                with self._lock:
                    self._last_went_live = {
                        "fav": fav_item,
                        "status": status,
                        "ts": time.time(),
                    }
                label = (
                    (fav_item.get("name") if isinstance(fav_item, dict) else "")
                    or status.get("author")
                    or (fav_item.get("url") if isinstance(fav_item, dict) else "")
                )
                self._log(f"[LiveMonitor] 检测到开播：{label}")
                if callable(self._on_went_live):
                    try:
                        self._on_went_live(fav_item, status)
                    except Exception as exc:
                        self._log(f"[LiveMonitor] on_went_live 回调异常：{exc}")

            return newly_live

    def _wait_interval(self, stop_ev: threading.Event, wake_ev: threading.Event) -> bool:
        started = time.monotonic()
        while not stop_ev.is_set():
            wake_ev.clear()
            if stop_ev.is_set():
                return True
            with self._lock:
                interval = self._interval_sec
            remaining = interval - (time.monotonic() - started)
            if remaining <= 0:
                return False
            wake_ev.wait(remaining)
        return True

    def _run_loop(self, stop_ev: threading.Event, wake_ev: threading.Event) -> None:
        try:
            with self._lock:
                need_initial = not self._seeded
            if need_initial and not stop_ev.is_set():
                self._poll_internal(stop_ev=stop_ev)

            while not stop_ev.is_set():
                if self._wait_interval(stop_ev, wake_ev):
                    break
                self._poll_internal(stop_ev=stop_ev)
        finally:
            self._log("[LiveMonitor] 后台开播监控线程已退出")
