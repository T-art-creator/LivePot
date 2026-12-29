# -*- coding: utf-8 -*-
"""通用第三方网页视频嗅探引擎（三层递进：直链秒识 -> 纯 HTTP 页面解析 -> 无头 Edge 网络流捕获）。

适用场景：
- 任意不知名的第三方影视站、动漫站、网课站、博客内嵌播放器、公开直播页，以及直接的 `.m3u8` / `.mp4` / `.flv` / `.mpd` 媒体链接；
- 当 `streamlink` 与 `yt-dlp` 均不支持某小众网页时自动接管，提取真实媒体地址与所需的 `Referer` / `User-Agent`，
  配合 `livepot/netproxy.py` 的 `/hls`（防盗链清单重写）与 `/p`（Range 拖动代理）直接送入 PotPlayer 播放。

安全与合规边界：
- 仅提取公开可播放的未加密直链/HLS/DASH 流，绝不破解 DRM、不绕过付费墙、不绕过验证码；
- 国内/未开代理场景严格走 `_NO_PROXY_OPENER` 绕开系统代理（不变量 5），仅用户显式启用代理时走代理。
"""
from __future__ import annotations

import html
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

DIRECT_MEDIA_EXTS = (".m3u8", ".mp4", ".flv", ".mpd", ".webm", ".mkv", ".ts", ".mov", ".m4v")

_MEDIA_CONTENT_TYPES = (
    "application/vnd.apple.mpegurl",
    "application/x-mpegurl",
    "audio/mpegurl",
    "audio/x-mpegurl",
    "video/mp4",
    "video/x-flv",
    "video/webm",
    "video/mp2t",
    "video/quicktime",
    "video/x-matroska",
    "application/dash+xml",
)

# 过滤广告、统计、小图标、缩略图预览等明显非正片地址
_NOISE_HINTS = (
    "doubleclick", "googlesyndication", "googleadservices", "adservice",
    "analytics", "beacon", "pixel", "tracker", "favicon", "sprite",
    "poster", "thumb", "thumbnail", "preview_gif", "loading.mp4",
    "watermark", "logo.mp4", "blank.mp4", "ad_", "/ads/", "advert",
)

_URL_CANDIDATE_RE = re.compile(
    r"""(?P<u1>https?:\\?/\\?/(?:\\/|[^\s"'<>\\)\]}])+?\.(?:m3u8|mp4|flv|mpd|webm|mkv)(?:\?(?:\\/|[^\s"'<>\\)\]}])*)?)""",
    re.IGNORECASE,
)
_REL_MEDIA_RE = re.compile(
    r"""["'](?P<u2>\\?/[^"'\s<>]+?\.(?:m3u8|mp4|flv|mpd|webm)(?:\?[^"'\s<>]*)?)["']""",
    re.IGNORECASE,
)
_SRC_TAG_RE = re.compile(
    r"""<(?:video|source)\b[^>]*?\bsrc\s*=\s*["']([^"']+)["']""",
    re.IGNORECASE,
)
_OG_VIDEO_RE = re.compile(
    r"""<meta\b[^>]*?(?:property|name)\s*=\s*["']og:video(?::url|:secure_url)?["'][^>]*?\bcontent\s*=\s*["']([^"']+)["']""",
    re.IGNORECASE,
)
_IFRAME_SRC_RE = re.compile(
    r"""<iframe\b[^>]*?\bsrc\s*=\s*["']([^"']+)["']""",
    re.IGNORECASE,
)
_TITLE_RE = re.compile(r"""<title[^>]*>(.*?)</title>""", re.IGNORECASE | re.DOTALL)

_SNIFF_CACHE = {}  # (url, proxy) -> (ts, result_dict)
_SNIFF_LOCK = threading.Lock()
_SNIFF_TTL = 180.0


def _opener_for(proxy=None):
    if proxy:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        )
    return _NO_PROXY_OPENER


def is_direct_media_url(url: str) -> bool:
    """判断 URL 本身是否直接指向可播放的流媒体/视频文件（.m3u8/.mp4/.flv/.mpd/.webm/.mkv/.ts）。"""
    if not url or not str(url).strip().lower().startswith(("http://", "https://")):
        return False
    path = (urllib.parse.urlparse(str(url).strip()).path or "").lower()
    return any(path.endswith(ext) for ext in DIRECT_MEDIA_EXTS)


def media_kind(url: str, content_type: str = "") -> str:
    """识别媒体类型：hls / dash / flv / mp4 / webm / video。"""
    ct = (content_type or "").lower()
    path = (urllib.parse.urlparse(url or "").path or "").lower()
    if "mpegurl" in ct or path.endswith(".m3u8"):
        return "hls"
    if "dash+xml" in ct or path.endswith(".mpd"):
        return "dash"
    if "flv" in ct or path.endswith(".flv"):
        return "flv"
    if "webm" in ct or path.endswith(".webm"):
        return "webm"
    if "mp4" in ct or path.endswith((".mp4", ".m4v", ".mov")):
        return "mp4"
    return "video"


def _clean_candidate_url(raw: str, base_url: str) -> str:
    if not raw:
        return ""
    s = html.unescape(str(raw).strip())
    s = s.replace("\\/", "/").replace("\\u002F", "/").replace("\\u0026", "&")
    s = s.strip(" \"'`\\")
    if not s or s.startswith(("data:", "blob:", "javascript:", "mailto:")):
        return ""
    if s.startswith("//"):
        scheme = urllib.parse.urlparse(base_url).scheme or "https"
        s = f"{scheme}:{s}"
    elif not s.startswith(("http://", "https://")):
        s = urllib.parse.urljoin(base_url, s)
    if not s.startswith(("http://", "https://")):
        return ""
    return s


def _is_noise_url(url: str) -> bool:
    low = (url or "").lower()
    return any(k in low for k in _NOISE_HINTS)


def _score_candidate(url: str, kind: str, content_length: int = 0) -> int:
    """给候选流打分：正片 HLS/DASH/MP4 靠前，过小文件与疑似广告/切片靠后。"""
    low = (url or "").lower()
    score = 0
    if kind == "hls":
        score += 120
        if any(k in low for k in ("master", "index", "playlist", "chunklist")):
            score += 20
    elif kind == "dash":
        score += 110
    elif kind == "mp4":
        score += 100
    elif kind == "flv":
        score += 95
    else:
        score += 70
    if any(k in low for k in ("1080", "2160", "4k", "hd", "fhd", "high")):
        score += 15
    if low.endswith(".ts"):
        score -= 60  # 优先拿 .m3u8 列表而非单个 .ts 分片
    if content_length and content_length >= 1_000_000:
        score += 25
    elif content_length and 0 < content_length < 40_000 and kind != "hls":
        score -= 50
    if _is_noise_url(low):
        score -= 200
    return score


def extract_media_candidates_from_html(html_text: str, base_url: str):
    """纯文本/HTML 静态解析，从 <video>/<source>/og:video/JS 配置提取候选视频地址与内嵌 iframe。"""
    if not html_text:
        return [], [], ""
    m_t = _TITLE_RE.search(html_text)
    title = html.unescape(re.sub(r"\s+", " ", m_t.group(1)).strip()) if m_t else ""

    seen = set()
    cands = []

    def _add(raw_u):
        u = _clean_candidate_url(raw_u, base_url)
        if not u or u in seen or _is_noise_url(u):
            return
        seen.add(u)
        cands.append(u)

    for m in _OG_VIDEO_RE.finditer(html_text):
        _add(m.group(1))
    for m in _SRC_TAG_RE.finditer(html_text):
        _add(m.group(1))
    for m in _URL_CANDIDATE_RE.finditer(html_text):
        _add(m.group("u1"))
    for m in _REL_MEDIA_RE.finditer(html_text):
        _add(m.group("u2"))

    iframes = []
    seen_if = set()
    for m in _IFRAME_SRC_RE.finditer(html_text):
        iu = _clean_candidate_url(m.group(1), base_url)
        if iu and iu not in seen_if and not _is_noise_url(iu):
            seen_if.add(iu)
            iframes.append(iu)

    cands.sort(key=lambda u: _score_candidate(u, media_kind(u)), reverse=True)
    return cands, iframes, title


def _probe_candidate(url: str, referer: str, proxy=None, timeout: float = 5.0):
    """轻量探测候选流（Range 0-1023），验证真正可访问且内容为合法视频/HLS 清单。"""
    opener = _opener_for(proxy)
    hdrs = {"User-Agent": UA, "Accept": "*/*", "Range": "bytes=0-1023"}
    if referer:
        hdrs["Referer"] = referer
    try:
        req = urllib.request.Request(url, headers=hdrs, method="GET")
        with opener.open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status not in (200, 206):
                return None
            ct = (resp.headers.get("Content-Type") or "").lower()
            cl_raw = resp.headers.get("Content-Length") or ""
            cr = resp.headers.get("Content-Range") or ""
            total = 0
            if "/" in cr:
                tail = cr.rsplit("/", 1)[-1].strip()
                if tail.isdigit():
                    total = int(tail)
            elif cl_raw.isdigit():
                total = int(cl_raw)
            head = resp.read(1024)
            head_txt = head.decode("utf-8", errors="ignore").lstrip()
            is_hls = head_txt.startswith("#EXTM3U") or "mpegurl" in ct
            is_dash = "<MPD" in head_txt or "dash+xml" in ct
            is_mp4 = b"ftyp" in head[:64] or "video/mp4" in ct
            is_flv = head.startswith(b"FLV") or "flv" in ct
            is_webm = head.startswith(b"\x1a\x45\xdf\xa3") or "webm" in ct or "matroska" in ct
            is_vid = any(m in ct for m in _MEDIA_CONTENT_TYPES) or ct.startswith("video/")
            if not (is_hls or is_dash or is_mp4 or is_flv or is_webm or is_vid):
                return None
            kind = (
                "hls" if is_hls else
                "dash" if is_dash else
                "flv" if is_flv else
                "webm" if is_webm else
                "mp4" if is_mp4 else
                media_kind(url, ct)
            )
            return {
                "url": resp.geturl() or url,
                "kind": kind,
                "content_type": ct,
                "content_length": total,
                "referer": referer,
                "headers": {"User-Agent": UA, "Referer": referer} if referer else {"User-Agent": UA},
                "score": _score_candidate(url, kind, total),
            }
    except Exception:
        return None


def _sniff_http_layer(page_url: str, proxy=None, timeout: float = 8.0):
    """第 1 层：纯 HTTP 抓取网页（含 1 跳 iframe 播放器），免启浏览器快速嗅探（~0.5~1.5s）。"""
    opener = _opener_for(proxy)
    hdrs = {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8", "Accept-Language": "zh-CN,zh;q=0.9"}
    try:
        req = urllib.request.Request(page_url, headers=hdrs)
        with opener.open(req, timeout=timeout) as resp:
            ct = (resp.headers.get("Content-Type") or "").lower()
            final_url = resp.geturl() or page_url
            # 若重定向后本身就是直链流，直接命中！
            if any(m in ct for m in _MEDIA_CONTENT_TYPES) or ct.startswith("video/"):
                kind = media_kind(final_url, ct)
                return {
                    "title": Path_stem_from_url(final_url),
                    "source": "direct-redirect",
                    "streams": [{
                        "url": final_url,
                        "kind": kind,
                        "content_type": ct,
                        "content_length": 0,
                        "referer": page_url,
                        "headers": {"User-Agent": UA, "Referer": page_url},
                        "score": 150,
                    }],
                }
            raw = resp.read(1_500_000)
            html_text = raw.decode("utf-8", errors="replace")
    except Exception:
        return None

    cands, iframes, title = extract_media_candidates_from_html(html_text, final_url)
    # 主页没直接暴露直链时，探测最多 2 个疑似播放器 iframe（仅 1 跳，防递归风暴）
    if not cands and iframes:
        for ifr in iframes[:2]:
            try:
                req_i = urllib.request.Request(ifr, headers={"User-Agent": UA, "Referer": final_url})
                with opener.open(req_i, timeout=min(timeout, 5.0)) as r_i:
                    if_html = r_i.read(1_000_000).decode("utf-8", errors="replace")
                ic, _, ititle = extract_media_candidates_from_html(if_html, ifr)
                for u in ic:
                    if u not in cands:
                        cands.append(u)
                if not title and ititle:
                    title = ititle
            except Exception:
                continue

    verified = []
    for cand in cands[:6]:
        hit = _probe_candidate(cand, referer=final_url, proxy=proxy, timeout=min(timeout, 5.0))
        if hit:
            verified.append(hit)
            if len(verified) >= 4:
                break

    if not verified:
        return None
    verified.sort(key=lambda x: x["score"], reverse=True)
    return {"title": title, "source": "http-html-sniff", "streams": verified}


def _sniff_browser_layer(page_url: str, proxy=None, timeout: float = 18.0):
    """第 2 层：无头 Edge 实时监听页面网络响应，捕获 JS 动态拼装的 .m3u8 / .mp4 / .flv 视频流。"""
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return None

    found = []
    seen = set()
    title_box = [""]

    launch_args = [
        "--disable-blink-features=AutomationControlled",
        "--mute-audio",
        "--autoplay-policy=no-user-gesture-required",
    ]
    if proxy:
        launch_args.append(f"--proxy-server={proxy}")

    def _on_response(resp):
        try:
            status = resp.status
            if status not in (200, 206):
                return
            u = resp.url
            if not u or u in seen or _is_noise_url(u):
                return
            ct = (resp.headers.get("content-type") or "").lower()
            is_media_ct = any(m in ct for m in _MEDIA_CONTENT_TYPES) or ct.startswith("video/")
            is_media_ext = is_direct_media_url(u) and not (urllib.parse.urlparse(u).path or "").lower().endswith(".ts")
            if not (is_media_ct or is_media_ext):
                return
            seen.add(u)
            kind = media_kind(u, ct)
            cl = 0
            cl_s = resp.headers.get("content-length") or ""
            if cl_s.isdigit():
                cl = int(cl_s)
            ref = resp.request.headers.get("referer") or page_url
            found.append({
                "url": u,
                "kind": kind,
                "content_type": ct,
                "content_length": cl,
                "referer": ref,
                "headers": {"User-Agent": UA, "Referer": ref},
                "score": _score_candidate(u, kind, cl),
            })
        except Exception:
            pass

    def _block_assets(route):
        try:
            rt = route.request.resource_type
            if rt in ("image", "font"):
                route.abort()
                return
        except Exception:
            pass
        try:
            route.continue_()
        except Exception:
            pass

    try:
        with sync_playwright() as pw:
            browser = None
            for ch in ("msedge", "chrome", None):
                try:
                    kw = {"headless": True, "args": launch_args}
                    if ch:
                        kw["channel"] = ch
                    browser = pw.chromium.launch(**kw)
                    break
                except Exception:
                    continue
            if browser is None:
                return None
            try:
                ctx = browser.new_context(user_agent=UA, locale="zh-CN", viewport={"width": 1280, "height": 800})
                page = ctx.new_page()
                try:
                    page.route("**/*", _block_assets)
                except Exception:
                    pass
                page.on("response", _on_response)
                try:
                    page.goto(page_url, wait_until="domcontentloaded", timeout=int(min(timeout, 15.0) * 1000))
                except Exception:
                    pass
                # 给页面播放器发出真实流请求的时间（拿到主清单/视频流后最多再等 1s 收集备用清晰度即提前结束）
                deadline = time.monotonic() + min(timeout, 12.0)
                first_hit_at = 0.0
                while time.monotonic() < deadline:
                    if found:
                        if not first_hit_at:
                            first_hit_at = time.monotonic()
                        elif (time.monotonic() - first_hit_at) >= 1.2:
                            break
                    page.wait_for_timeout(150)
                try:
                    title_box[0] = (page.title() or "").strip()
                except Exception:
                    pass
                try:
                    ctx.close()
                except Exception:
                    pass
            finally:
                try:
                    browser.close()
                except Exception:
                    pass
    except Exception:
        return None

    if not found:
        return None
    found.sort(key=lambda x: x["score"], reverse=True)
    return {"title": title_box[0], "source": "edge-network-sniff", "streams": found[:8]}


def Path_stem_from_url(url: str) -> str:
    p = (urllib.parse.urlparse(url or "").path or "").rstrip("/")
    seg = p.rsplit("/", 1)[-1] if "/" in p else p
    return seg or (urllib.parse.urlparse(url or "").netloc or "web-video")


def clear_sniff_cache():
    with _SNIFF_LOCK:
        _SNIFF_CACHE.clear()


def sniff(url: str, proxy=None, timeout: float = 18.0, allow_browser: bool = True) -> dict:
    """三层通用网页视频嗅探：直链秒识 -> 纯 HTTP 页面解析 -> 无头 Edge 网络流捕获。"""
    u = (url or "").strip()
    if not u.startswith(("http://", "https://")):
        raise ValueError("请输入完整的 http:// 或 https:// 网页或视频直链。")

    # 第 0 层：直链秒识（<1ms）
    if is_direct_media_url(u):
        kind = media_kind(u)
        origin = "{0.scheme}://{0.netloc}/".format(urllib.parse.urlparse(u))
        return {
            "page_url": u,
            "title": Path_stem_from_url(u),
            "host": urllib.parse.urlparse(u).netloc,
            "source": "direct-url",
            "streams": [{
                "url": u,
                "kind": kind,
                "content_type": "",
                "content_length": 0,
                "referer": origin,
                "headers": {"User-Agent": UA, "Referer": origin},
                "score": 200,
                "label": f"直链流（{kind.upper()}）",
            }],
        }

    key = (u, proxy or "")
    now = time.monotonic()
    with _SNIFF_LOCK:
        hit = _SNIFF_CACHE.get(key)
    if hit and (now - hit[0]) < _SNIFF_TTL:
        return hit[1]

    # 第 1 层：纯 HTTP 静态/iframe 解析（~0.5~1.5s，零浏览器开销）
    res = _sniff_http_layer(u, proxy=proxy, timeout=min(timeout, 8.0))
    # 第 2 层：无头 Edge 动态网络捕获（专治 JS 异步加载播放器）
    if not res and allow_browser:
        res = _sniff_browser_layer(u, proxy=proxy, timeout=timeout)

    if not res or not res.get("streams"):
        raise RuntimeError(
            "未能从该第三方网页嗅探到公开可播放的视频流。\n"
            "可能原因：页面需要登录/人机验证、视频受 DRM 加密保护，或该页面不含视频播放器。"
        )

    streams = res["streams"]
    for idx, st in enumerate(streams, 1):
        kind_tag = st.get("kind", "video").upper()
        sz_mb = (st.get("content_length") or 0) / 1048576.0
        sz_note = f" · {sz_mb:.1f}MB" if sz_mb >= 0.5 else ""
        st["label"] = f"嗅探流 #{idx} · {kind_tag}{sz_note}"

    out = {
        "page_url": u,
        "title": res.get("title") or Path_stem_from_url(u),
        "host": urllib.parse.urlparse(u).netloc,
        "source": res.get("source", "sniff"),
        "streams": streams,
    }
    with _SNIFF_LOCK:
        _SNIFF_CACHE[key] = (time.monotonic(), out)
    return out
