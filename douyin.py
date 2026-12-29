"""抖音视频（点播）解析 — 常驻 Warm Edge 浏览器池 + 主页/合集最新视频解析。

抖音网页端的 `aweme/v1/web/aweme/detail` 接口需要 a_bogus 签名和新鲜 cookie，
纯 HTTP 拿不到（实测：无 cookie → 空响应/403；伪造 s_v_web_id/msToken → 403）。
而用本机已装的 Edge（Chromium 内核）真实打开页面时，浏览器自己会带签名，
接口返回完整的 aweme_detail。

为避免每次切视频都冷启动一次 Edge（耗费 10~15s），本模块内置线程安全的
`_BrowserPool`（单一专属后台线程持有 `sync_playwright` 与常驻 `browser`）：
- 首次请求启动无头 Edge 并保活，后续视频仅新建轻量 `BrowserContext` 并及时关闭；
- 闲置 `IDLE_TTL`（默认 300 秒）后自动关闭浏览器并释放 Playwright，无残留进程；
- 注册 `atexit.register(shutdown_pool)`，程序退出时保证干净回收。

对外接口：
    video_id(url) -> str
    is_profile_or_collection(url) -> bool
    resolve_latest_video(url, timeout=35) -> str
    fetch(url, timeout=60) -> dict   # {"id","title","author","duration_ms","items":[...]}
    qualities(url) -> (items, meta)  # 供 LivePot.list_qualities 使用
    resolve(url, quality="best") -> (play_url, meta, quality_label)
    warmup() -> None
    shutdown_pool() -> None
"""
from __future__ import annotations

import atexit
import json
import queue
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

_VIDEO_PATTERNS = (
    re.compile(r"(?:^|[?&])(?:modal_id|vid|aweme_id|item_ids)=(\d{8,})"),
    re.compile(r"/video/(\d{8,})"),
    re.compile(r"/share/video/(\d{8,})"),
    re.compile(r"/note/(\d{8,})"),
    re.compile(r"/(\d{15,})(?:[/?#]|$)"),
)

_PROFILE_COLLECTION_RE = re.compile(r"/(?:user|collection)/([^/?#]+)")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)
# 国内直连必须绕开系统代理（不变量 5）
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIR_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), _NoRedirectHandler()
)

IDLE_TTL = 300  # 秒：浏览器池闲置 5 分钟后自动关闭释放内存与 Edge 进程


class DouyinError(RuntimeError):
    pass


def _import_playwright():
    try:
        from playwright.sync_api import sync_playwright
        return sync_playwright
    except Exception as exc:  # pragma: no cover
        raise DouyinError(
            "解析抖音视频需要 playwright，请先执行：\n"
            "  pip install playwright\n"
            "（不需要 playwright install；会直接使用本机已安装的 Edge / Chrome）"
        ) from exc


def is_profile_or_collection(url: str) -> bool:
    """判断链接是否为抖音用户主页（/user/<sec_uid>）或合集页（/collection/<id>）。

    若链接已携带具体视频标识（如 /video/<id>、modal_id=<id>、item_ids=<id>），
    则视作单条视频而非主页/合集。
    """
    s = (url or "").strip()
    if not s:
        return False
    if re.search(r"(?:modal_id|vid|aweme_id|item_ids)=\d{8,}", s):
        return False
    if "/video/" in s or "/share/video/" in s or "/note/" in s:
        return False

    candidate = s if "://" in s else f"https://{s}"
    p = urllib.parse.urlparse(candidate)
    host = (p.netloc or "").lower()
    if "douyin.com" not in host:
        return False
    return bool(_PROFILE_COLLECTION_RE.search(p.path or ""))


def video_id(url: str) -> str:
    """从各种形态的抖音链接中取出视频 id（纯数字）。"""
    s = (url or "").strip()
    if not s:
        return ""
    if s.isdigit():
        return s
    if is_profile_or_collection(s):
        return ""
    for pat in _VIDEO_PATTERNS:
        m = pat.search(s)
        if m:
            return m.group(1)
    return ""


def _is_pcdn_host(url: str) -> bool:
    """判断直链是否落到了典型家宽/PCDN 限速节点（非 80/443 高端口或 ncdn/pcdn 特征域）。"""
    try:
        p = urllib.parse.urlparse(url or "")
        host = (p.hostname or "").lower()
        port = p.port
        if port and port not in (80, 443):
            return True
        if any(tag in host for tag in ("ncdn", "pcdn", "qtaeixd", "mcdn")):
            return True
    except Exception:
        pass
    return False


def _pick_best_cdn_url(urls) -> str:
    """在抖音 url_list 多镜像中优先挑选官方高速 Web CDN（v*-web*.douyinvod.com），避开 PCDN 与中转链。"""
    clean = [str(u).strip() for u in (urls or []) if u and str(u).strip().startswith("http")]
    if not clean:
        return ""

    def _score(u: str) -> int:
        low = u.lower()
        host = (urllib.parse.urlparse(low).hostname or "")
        s = 0
        if "douyinvod.com" in host:
            s += 40
        if "-web" in host or "v26-" in host or "v11-" in host or "v3-" in host:
            s += 25
        if _is_pcdn_host(u):
            s -= 60
        if host.endswith("douyin.com") or "snssdk.com" in host:
            s -= 10
        return s

    return max(clean, key=_score)


def _pick_gear(detail: dict) -> list:
    """把 aweme_detail.video 里的档位整理成按清晰度去重后的 [{label,url,bitrate,w,h}]。

    抖音同一清晰度会返回多条（不同 CDN 域名、不同码率微调），这里按「短边像素」
    归组，每组取码率最高的一条，并优先挑官方高速 CDN（避开限速 PCDN 节点）。
    """
    video = (detail or {}).get("video") or {}
    groups = {}

    def consider(urls, bitrate, w, h):
        url = _pick_best_cdn_url(urls) if isinstance(urls, (list, tuple)) else str(urls or "")
        if not url:
            return
        w, h = int(w or 0), int(h or 0)
        key = min(w, h) if w and h else 0
        cur = groups.get(key)
        if cur is None or int(bitrate or 0) > cur[1]:
            groups[key] = (url, int(bitrate or 0), w, h)

    for br in (video.get("bit_rate") or []):
        pa = br.get("play_addr") or {}
        urls = pa.get("url_list") or []
        if not urls:
            continue
        consider(urls, br.get("bit_rate"),
                 pa.get("width") or video.get("width"),
                 pa.get("height") or video.get("height"))

    # 兜底：play_addr / play_addr_h264 / download_addr（默认清晰度）
    for key in ("play_addr", "play_addr_h264", "download_addr"):
        pa = video.get(key) or {}
        urls = pa.get("url_list") or []
        if urls:
            consider(urls, 0,
                     pa.get("width") or video.get("width"),
                     pa.get("height") or video.get("height"))

    out = []
    for short in sorted((k for k in groups if k), reverse=True):
        url, bitrate, w, h = groups[short]
        kbps = bitrate // 1000
        speed = (f"{kbps / 1000:.1f}Mbps" if kbps >= 1000
                 else (f"{kbps}kbps" if kbps else ""))
        label = f"{short}P" + (f" · {speed}" if speed else "")
        out.append({"label": label, "url": url, "bitrate": bitrate,
                    "width": w, "height": h})
    if not out:  # 完全没有分辨率信息时，至少给一条能播的
        for key in ("play_addr", "download_addr"):
            urls = ((video.get(key) or {}).get("url_list")) or []
            if urls:
                out.append({"label": "默认", "url": urls[0], "bitrate": 0,
                            "width": 0, "height": 0})
                break
    return out


# ---------------------------------------------------------------------------
# 单线程常驻 Playwright Edge 浏览器池
# ---------------------------------------------------------------------------

def _launch_browser(pw):
    """按 Edge -> Chrome -> Playwright 默认 Chromium 顺序启动无头浏览器。"""
    last = None
    for kw in ({"channel": "msedge"}, {"channel": "chrome"}, {}):
        try:
            return pw.chromium.launch(headless=True, **kw)
        except Exception as exc:
            last = exc
    raise DouyinError(f"启动浏览器失败：{last}")


def _is_browser_dead(browser, exc: Exception) -> bool:
    """判断异常是否源于底层浏览器崩溃/断连，以便重建重连。"""
    try:
        if browser is None or not browser.is_connected():
            return True
    except Exception:
        return True
    msg = str(exc).lower()
    markers = (
        "browser has been closed",
        "target page, context or browser has been closed",
        "connection closed",
        "epipe",
        "target closed",
        "crashed",
    )
    return any(m in msg for m in markers)


class _BrowserPool:
    """线程安全的常驻 Playwright 浏览器池。

    Playwright sync_api 必须在启动 `sync_playwright().start()` 的同一线程调用，
    因此由单一 daemon worker 线程持有 `pw` 与 `browser`，调用线程通过
    `queue.Queue` 投递任务并同步等待结果；闲置 `IDLE_TTL` 秒自动回收退出。
    """

    def __init__(self, idle_ttl: float = IDLE_TTL):
        self._idle_ttl = idle_ttl
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._req_q: queue.Queue | None = None

    def _ensure_worker(self) -> queue.Queue:
        with self._lock:
            if self._thread is None or not self._thread.is_alive() or self._req_q is None:
                req_q: queue.Queue = queue.Queue()
                t = threading.Thread(
                    target=self._worker_loop,
                    args=(req_q,),
                    name="DouyinBrowserPool",
                    daemon=True,
                )
                self._req_q = req_q
                self._thread = t
                t.start()
            return self._req_q

    def _detach_if_same(self, req_q: queue.Queue) -> None:
        with self._lock:
            if self._req_q is req_q:
                self._req_q = None
                self._thread = None

    def _worker_loop(self, req_q: queue.Queue) -> None:
        pw = None
        browser = None

        def close_browser():
            nonlocal browser
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass
                browser = None

        def stop_all():
            nonlocal pw
            close_browser()
            if pw is not None:
                try:
                    pw.stop()
                except Exception:
                    pass
                pw = None

        def ensure_browser():
            nonlocal pw, browser
            if pw is None:
                sync_playwright = _import_playwright()
                pw = sync_playwright().start()
            if browser is not None:
                try:
                    if browser.is_connected():
                        return browser
                except Exception:
                    pass
                close_browser()
            browser = _launch_browser(pw)
            return browser

        try:
            while True:
                try:
                    item = req_q.get(timeout=self._idle_ttl)
                except queue.Empty:
                    # 闲置到期：在锁内二次确认队列为空，避免与新任务并发竞态
                    with self._lock:
                        if not req_q.empty():
                            continue
                        if self._req_q is req_q:
                            self._req_q = None
                            self._thread = None
                    break

                op, payload, resp_q = item

                if op == "shutdown":
                    stop_all()
                    if resp_q is not None:
                        resp_q.put((True, None))
                    break

                if op == "warmup":
                    try:
                        ensure_browser()
                        if resp_q is not None:
                            resp_q.put((True, True))
                    except Exception as exc:
                        stop_all()
                        if resp_q is not None:
                            resp_q.put((False, exc))
                    continue

                if op == "run":
                    fn = payload
                    try:
                        b = ensure_browser()
                        try:
                            res = fn(b)
                        except DouyinError:
                            raise
                        except Exception as exc:
                            if not _is_browser_dead(b, exc):
                                raise
                            # 底层浏览器崩溃/断连：重建一次并透明重试
                            stop_all()
                            b = ensure_browser()
                            res = fn(b)
                        if resp_q is not None:
                            resp_q.put((True, res))
                    except Exception as exc:
                        if _is_browser_dead(browser, exc):
                            stop_all()
                        if resp_q is not None:
                            resp_q.put((False, exc))
        finally:
            stop_all()
            self._detach_if_same(req_q)

    def run(self, fn, timeout: float = 90.0):
        """在专属 Playwright 线程中执行 `fn(browser)` 并返回结果。"""
        req_q = self._ensure_worker()
        resp_q: queue.Queue = queue.Queue(maxsize=1)
        req_q.put(("run", fn, resp_q))
        try:
            ok, val = resp_q.get(timeout=timeout)
        except queue.Empty as exc:
            raise TimeoutError("抖音浏览器池执行超时") from exc
        if ok:
            return val
        raise val

    def warmup(self) -> None:
        """非阻塞后台预热 Edge 浏览器，减少首个抖音视频的等待耗时。"""
        try:
            _import_playwright()
        except DouyinError:
            return
        req_q = self._ensure_worker()
        req_q.put(("warmup", None, None))

    def shutdown(self, wait: float = 10.0) -> None:
        """同步关闭常驻浏览器并停止 Playwright 线程，确保零残留 Edge 进程。"""
        with self._lock:
            t = self._thread
            req_q = self._req_q
            if t is None or not t.is_alive() or req_q is None:
                self._thread = None
                self._req_q = None
                return
            self._thread = None
            self._req_q = None

        ack_q: queue.Queue = queue.Queue(maxsize=1)
        try:
            req_q.put(("shutdown", None, ack_q))
            ack_q.get(timeout=wait)
        except Exception:
            pass
        try:
            t.join(timeout=max(1.0, wait))
        except Exception:
            pass


_POOL = _BrowserPool(idle_ttl=IDLE_TTL)


def warmup() -> None:
    """后台异步预热无头 Edge 浏览器（非阻塞）。"""
    _POOL.warmup()


def shutdown_pool() -> None:
    """主动关闭并释放常驻无头 Edge 浏览器池。"""
    try:
        _POOL.shutdown()
    except Exception:
        pass


atexit.register(shutdown_pool)


# ---------------------------------------------------------------------------
# 视频解析与主页/合集解析
# ---------------------------------------------------------------------------

_CACHE: dict = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 600  # 秒：同一视频短时间内重复点「获取画质 / 播放」不必重开浏览器


def _fetch_http_fast(vid: str, timeout: float = 8.0) -> dict | None:
    """纯 HTTP 极速解析抖音视频（~0.7~1.3s，免启动 Edge，严格绕系统代理，校验 CDN 206 + MP4 魔数）。

    若分享页受限或 CDN 节点握手失败，返回 None 由常驻 Edge 池透明兜底。
    """
    try:
        req = urllib.request.Request(
            f"https://www.iesdouyin.com/share/video/{vid}/",
            headers={"User-Agent": _MOBILE_UA, "Accept-Language": "zh-CN,zh;q=0.9"},
        )
        with _NO_PROXY_OPENER.open(req, timeout=min(timeout, 6.0)) as resp:
            body = resp.read().decode("utf-8", "replace")
        m = re.search(r"window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", body, re.S)
        if not m:
            return None
        rd = json.loads(m.group(1))
        item = None
        for v in (rd.get("loaderData") or {}).values():
            if isinstance(v, dict) and "videoInfoRes" in v:
                lst = (v["videoInfoRes"].get("item_list") or [])
                if lst and isinstance(lst[0], dict):
                    item = lst[0]
                    break
        if not item:
            return None
        vo = item.get("video") or {}
        url_list = ((vo.get("play_addr") or {}).get("url_list") or [])
        if not url_list or not url_list[0]:
            return None
        raw_nowm = url_list[0].replace("/playwm/", "/play/")
        w = int(vo.get("width") or 0)
        h = int(vo.get("height") or 0)
        dur_ms = int(vo.get("duration") or item.get("duration") or 0)
        short_edge = min(w, h) if (w and h) else 720
        ratios = ("1080p", "720p") if short_edge >= 1000 else ("720p",)

        items = []
        seen_sizes = set()
        # 关键防卡顿策略：aweme.snssdk.com 的 line=0 极易分配到家宽 PCDN 慢节点（实测 0.37Mbps 卡死），
        # 优先试 line=1 官方直连 CDN（实测 30+ Mbps），并实测 256KB 吞吐速度；若均低于流畅阈值则
        # 返回 None 透明回退常驻 Edge 获取官方 Web 高速 CDN（v26-web.douyinvod.com，400+ Mbps）。
        probe_bytes = 262144
        for ratio in ratios:
            base_r = re.sub(r"ratio=[^&]+", f"ratio={ratio}", raw_nowm) if "ratio=" in raw_nowm else f"{raw_nowm}&ratio={ratio}"
            best_cand = None
            for line_id in ("1", "0"):
                cand = re.sub(r"line=\d+", f"line={line_id}", base_r) if "line=" in base_r else f"{base_r}&line={line_id}"
                try:
                    req_cdn = urllib.request.Request(
                        cand,
                        headers={"User-Agent": _MOBILE_UA, "Range": f"bytes=0-{probe_bytes - 1}"},
                    )
                    t_open = time.monotonic()
                    with _NO_PROXY_OPENER.open(req_cdn, timeout=min(timeout, 4.5)) as r_cdn:
                        final_url = r_cdn.geturl() or cand
                        status = getattr(r_cdn, "status", 200)
                        ct = (r_cdn.headers.get("Content-Type") or "").lower()
                        cr = r_cdn.headers.get("Content-Range") or ""
                        t_read0 = time.monotonic()
                        head_chunks = []
                        got = 0
                        while got < probe_bytes and (time.monotonic() - t_read0) < 1.5:
                            b = r_cdn.read(min(65536, probe_bytes - got))
                            if not b:
                                break
                            head_chunks.append(b)
                            got += len(b)
                        dt_read = max(0.001, time.monotonic() - t_read0)
                    head = b"".join(head_chunks)
                    if status not in (200, 206) or got < 64:
                        continue
                    if b"ftyp" not in head[:64] and "video" not in ct and "octet-stream" not in ct:
                        continue
                    mbps = (got * 8.0) / dt_read / 1_000_000.0
                    is_pcdn = _is_pcdn_host(final_url)
                    # PCDN 节点要求实测 >= 8 Mbps，普通 CDN 要求 >= 5 Mbps，否则视为限速慢节点直接抛弃
                    min_ok = 8.0 if is_pcdn else 5.0
                    if mbps < min_ok:
                        continue
                    total_bytes = 0
                    m_sz = re.search(r"/(\d+)$", cr)
                    if m_sz:
                        total_bytes = int(m_sz.group(1))
                    best_cand = (final_url, total_bytes, mbps)
                    break  # 首选高速线路已达标，立刻采纳
                except Exception:
                    continue

            if best_cand is None:
                continue
            loc, total_bytes, _mbps = best_cand
            if total_bytes and total_bytes in seen_sizes:
                continue
            if total_bytes:
                seen_sizes.add(total_bytes)
            tier_h = 1080 if ratio == "1080p" else 720
            est_bps = int((total_bytes * 8) / max(1.0, dur_ms / 1000.0)) if (total_bytes and dur_ms > 0) else (tier_h * 2200)
            lbl = f"{tier_h}P"
            if est_bps and dur_ms > 0:
                lbl += f" · {est_bps / 1_000_000:.1f}Mbps" if est_bps >= 1_000_000 else f" · {est_bps // 1000}kbps"
            items.append({
                "label": lbl,
                "url": loc,
                "bitrate": est_bps,
                "width": w or (1920 if tier_h == 1080 else 1280),
                "height": h or tier_h,
            })

        if not items:
            return None
        items.sort(key=lambda x: (min(x["width"], x["height"]), x["bitrate"]), reverse=True)
        return {
            "id": vid,
            "title": (item.get("desc") or "").strip(),
            "author": ((item.get("author") or {}).get("nickname") or "").strip(),
            "duration_ms": dur_ms,
            "items": items,
            "_fast_source": "douyin-http-fast",
        }
    except Exception:
        return None


def _fetch_in_browser(browser, vid: str, timeout: int) -> tuple[dict | None, str]:
    """在已启动的 `browser` 中新建轻量 context 抓取单条视频的 aweme_detail（拦截图片/音视频/字体提速）。"""
    page_url = f"https://www.douyin.com/video/{vid}"
    detail = {"data": None}
    title_text = ""

    def on_response(resp):
        try:
            if "aweme/detail" in resp.url and resp.status == 200:
                try:
                    body = resp.json()
                except Exception:
                    return
                if isinstance(body, dict) and body.get("aweme_detail"):
                    detail["data"] = body["aweme_detail"]
        except Exception:
            pass

    def _block_heavy(route):
        try:
            req = route.request
            rt = req.resource_type
            u = req.url.lower()
            if rt in ("image", "media", "font") or any(ext in u for ext in (".mp4", ".flv", ".m3u8", ".ts", ".webp", ".woff")):
                route.abort()
                return
        except Exception:
            pass
        try:
            route.continue_()
        except Exception:
            pass

    ctx = browser.new_context(
        user_agent=UA,
        locale="zh-CN",
        viewport={"width": 1280, "height": 800},
    )
    try:
        page = ctx.new_page()
        try:
            page.route("**/*", _block_heavy)
        except Exception:
            pass
        page.on("response", on_response)
        try:
            page.goto(page_url, wait_until="domcontentloaded",
                      timeout=timeout * 1000)
        except Exception:
            pass
        # 给前端发出 aweme/detail 请求的时间（100ms 轮询，拿到即退出）
        max_ticks = max(150, int(min(timeout, 30) * 10))
        for _ in range(max_ticks):
            if detail["data"]:
                break
            page.wait_for_timeout(100)
        try:
            title_text = page.title() or ""
        except Exception:
            title_text = ""
    finally:
        try:
            ctx.close()
        except Exception:
            pass

    return detail["data"], title_text


def _fetch_cold(vid: str, timeout: int) -> tuple[dict | None, str]:
    """兜底冷启动：仅在浏览器池发生不可恢复故障时透明回退使用。"""
    sync_playwright = _import_playwright()
    with sync_playwright() as p:
        browser = _launch_browser(p)
        try:
            return _fetch_in_browser(browser, vid, timeout)
        finally:
            try:
                browser.close()
            except Exception:
                pass


def fetch(url: str, timeout: int = 60) -> dict:
    """优先纯 HTTP 极速解析（~0.8~1.3s，免启浏览器），失败自动回退常驻 Edge 浏览器池。"""
    vid = video_id(url)
    if not vid:
        raise DouyinError("没能从链接里认出抖音视频 id，请粘贴 https://www.douyin.com/video/<id> 这类地址。")

    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(vid)
    if hit and now - hit[0] < _CACHE_TTL:
        return hit[1]

    # Tier 1：纯 HTTP 秒级直解（无需 Edge/Playwright，0.7~1.3s 出无水印直链）
    fast = _fetch_http_fast(vid, timeout=min(float(timeout), 8.0))
    if fast and fast.get("items"):
        with _CACHE_LOCK:
            _CACHE[vid] = (time.time(), fast)
        return fast

    # Tier 2：回退常驻无头 Edge 池拦截 aweme/detail
    _import_playwright()
    try:
        d, title_text = _POOL.run(
            lambda b: _fetch_in_browser(b, vid, timeout),
            timeout=max(timeout + 30, 90),
        )
    except DouyinError:
        raise
    except Exception:
        # 池异常时透明降级到冷启动，保证可用性
        d, title_text = _fetch_cold(vid, timeout)

    if not d:
        raise DouyinError(
            "打开页面后没拿到抖音的视频数据（可能是地区限制、验证码，或该视频已删除）。\n"
            "请在浏览器里手动打开这个链接确认能播，再重试。")

    items = _pick_gear(d)
    if not items:
        raise DouyinError("抖音返回的数据里没有可用的视频地址。")

    info = {
        "id": vid,
        "title": (d.get("desc") or title_text or "").strip(),
        "author": ((d.get("author") or {}).get("nickname") or "").strip(),
        "duration_ms": int(((d.get("video") or {}).get("duration")) or 0),
        "items": items,
    }
    with _CACHE_LOCK:
        _CACHE[vid] = (time.time(), info)
    return info


def _resolve_latest_in_browser(browser, url: str, timeout: int) -> str:
    """在已启动的 `browser` 中打开主页/合集页，提取首条视频 ID。"""
    found = {"api_vid": "", "dom_vid": ""}

    def on_response(resp):
        if found["api_vid"]:
            return
        try:
            u = resp.url
            if (("/aweme/v1/web/aweme/post/" in u or "/aweme/v1/web/mix/aweme/" in u)
                    and resp.status == 200):
                try:
                    body = resp.json()
                except Exception:
                    return
                if isinstance(body, dict):
                    aweme_list = body.get("aweme_list") or []
                    for item in aweme_list:
                        if isinstance(item, dict):
                            aid = str(item.get("aweme_id") or "").strip()
                            if aid.isdigit():
                                found["api_vid"] = aid
                                return
        except Exception:
            pass

    def _scan_dom(page) -> str:
        selectors = (
            '[data-e2e="user-post-list"] a[href*="/video/"]',
            'ul a[href*="/video/"]',
            'a[href*="/video/"]',
        )
        for sel in selectors:
            try:
                hrefs = page.eval_on_selector_all(
                    sel,
                    "els => els.slice(0, 20).map(e => e.getAttribute('href') || '')",
                )
            except Exception:
                continue
            for href in (hrefs or []):
                m = re.search(r"/video/(\d{8,})", str(href))
                if m:
                    return m.group(1)
        return ""

    ctx = browser.new_context(
        user_agent=UA,
        locale="zh-CN",
        viewport={"width": 1280, "height": 800},
    )
    try:
        page = ctx.new_page()
        page.on("response", on_response)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
        except Exception:
            pass

        max_ticks = max(40, int(min(timeout, 25) * 5))  # 200ms 一轮
        for tick in range(max_ticks):
            if found["api_vid"]:
                return found["api_vid"]
            if tick >= 5 and tick % 3 == 0:
                dom_vid = _scan_dom(page)
                if dom_vid:
                    found["dom_vid"] = dom_vid
                    # 给 API 留 2 秒机会拿到精确首条；超过后直接采纳 DOM 结果
                    if tick >= 15:
                        return dom_vid
            page.wait_for_timeout(200)

        return found["api_vid"] or found["dom_vid"] or _scan_dom(page)
    finally:
        try:
            ctx.close()
        except Exception:
            pass


def resolve_latest_video(url: str, timeout: int = 35) -> str:
    """从抖音用户主页（/user/<sec_uid>）或合集页（/collection/<id>）提取最新/第一条视频链接。"""
    _import_playwright()

    s = (url or "").strip()
    if not s:
        raise DouyinError("链接为空，无法解析抖音主页或合集。")
    if not is_profile_or_collection(s):
        vid = video_id(s)
        if vid:
            return f"https://www.douyin.com/video/{vid}"
        raise DouyinError("不是有效的抖音主页（/user/...）或合集（/collection/...）链接。")

    target = s if "://" in s else f"https://{s}"

    try:
        vid = _POOL.run(
            lambda b: _resolve_latest_in_browser(b, target, timeout),
            timeout=max(timeout + 30, 65),
        )
    except DouyinError:
        raise
    except Exception:
        sync_playwright = _import_playwright()
        with sync_playwright() as p:
            browser = _launch_browser(p)
            try:
                vid = _resolve_latest_in_browser(browser, target, timeout)
            finally:
                try:
                    browser.close()
                except Exception:
                    pass

    if not vid:
        raise DouyinError(
            "未能从该抖音主页或合集页面拿到最新视频（可能是私密账号、触发验证码或暂无公开作品）。"
        )
    return f"https://www.douyin.com/video/{vid}"


def qualities(url: str):
    """给 LivePot 用的画质列表。"""
    info = fetch(url)
    items = [{"name": "smart", "label": "智能（按本机带宽/硬件自动选）"},
             {"name": "best", "label": "自动（最高画质）"}]
    for it in info["items"]:
        items.append({"name": it["label"], "label": it["label"]})
    meta = {"platform": "douyin", "author": info["author"], "title": info["title"]}
    return items, meta


def resolve(url: str, quality: str = "best"):
    """选出实际播放地址：返回 (play_url, meta, 选中档位名)。"""
    info = fetch(url)
    items = info["items"]
    if not items:
        raise DouyinError("没有可用的视频地址。")

    def score(it):
        return (it.get("bitrate") or 0, it.get("height") or 0)

    chosen = None
    if quality and quality not in ("best", "smart", "自动", "智能"):
        q = quality.split(" ·")[0].strip().lower()
        for it in items:
            if it["label"].split(" ·")[0].strip().lower() == q:
                chosen = it
                break
    if chosen is None:
        chosen = max(items, key=score)
    meta = {"platform": "douyin", "author": info["author"],
            "title": info["title"], "duration_ms": info["duration_ms"]}
    return chosen["url"], meta, chosen["label"]
