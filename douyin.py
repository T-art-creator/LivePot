"""抖音视频（点播）解析。

抖音网页端的 `aweme/v1/web/aweme/detail` 接口需要 a_bogus 签名和新鲜 cookie，
纯 HTTP 拿不到（实测：无 cookie → 空响应/403；伪造 s_v_web_id/msToken → 403）。
而用本机已装的 Edge（Chromium 内核）真实打开页面时，浏览器自己会带签名，
接口返回完整的 aweme_detail。所以这里用 Playwright 驱动本机浏览器抓取。

对外接口：
    video_id(url) -> str
    fetch(url, timeout=60) -> dict   # {"title","author","duration_ms","items":[...]}
    qualities(url) -> (items, meta)  # 供 LivePot.list_qualities 使用
    resolve(url, quality="best") -> (play_url, meta, quality_label)
"""
from __future__ import annotations

import json
import re
from pathlib import Path

_VIDEO_PATTERNS = (
    re.compile(r"modal_id=(\d{8,})"),
    re.compile(r"/video/(\d{8,})"),
    re.compile(r"/share/video/(\d{8,})"),
    re.compile(r"item_ids=(\d{8,})"),
    re.compile(r"/(\d{15,})(?:[/?#]|$)"),
)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


class DouyinError(RuntimeError):
    pass


def video_id(url: str) -> str:
    """从各种形态的抖音链接中取出视频 id（纯数字）。"""
    s = (url or "").strip()
    if s.isdigit():
        return s
    for pat in _VIDEO_PATTERNS:
        m = pat.search(s)
        if m:
            return m.group(1)
    return ""


def _pick_gear(detail: dict) -> list:
    """把 aweme_detail.video 里的档位整理成按清晰度去重后的 [{label,url,bitrate,w,h}]。

    抖音同一清晰度会返回多条（不同 CDN 域名、不同码率微调），这里按「短边像素」
    归组，每组取码率最高的一条，标签用 1080P / 720P / 540P 这类人类看得懂的名字。
    """
    video = (detail or {}).get("video") or {}
    groups = {}

    def consider(url, bitrate, w, h):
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
        consider(urls[0], br.get("bit_rate"),
                 pa.get("width") or video.get("width"),
                 pa.get("height") or video.get("height"))

    # 兜底：play_addr / play_addr_h264 / download_addr（默认清晰度）
    for key in ("play_addr", "play_addr_h264", "download_addr"):
        pa = video.get(key) or {}
        urls = pa.get("url_list") or []
        if urls:
            consider(urls[0], 0,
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


_CACHE: dict = {}
_CACHE_TTL = 600  # 秒：同一视频短时间内重复点「获取画质 / 播放」不必重开浏览器


def fetch(url: str, timeout: int = 60) -> dict:
    """用本机浏览器打开视频页，拦截 detail 接口，返回元信息与档位。"""
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # pragma: no cover
        raise DouyinError(
            "解析抖音视频需要 playwright，请先执行：\n"
            "  pip install playwright\n"
            "（不需要 playwright install；会直接使用本机已安装的 Edge / Chrome）"
        ) from exc

    vid = video_id(url)
    if not vid:
        raise DouyinError("没能从链接里认出抖音视频 id，请粘贴 https://www.douyin.com/video/<id> 这类地址。")

    import time as _time
    hit = _CACHE.get(vid)
    if hit and _time.time() - hit[0] < _CACHE_TTL:
        return hit[1]

    page_url = f"https://www.douyin.com/video/{vid}"
    detail = {"data": None}
    title = {"text": ""}

    def on_response(resp):
        try:
            u = resp.url
            if "aweme/detail" in u and resp.status == 200:
                try:
                    body = resp.json()
                except Exception:
                    return
                if isinstance(body, dict) and body.get("aweme_detail"):
                    detail["data"] = body["aweme_detail"]
        except Exception:
            pass

    with sync_playwright() as p:
        browser = None
        last = None
        for kw in ({"channel": "msedge"}, {"channel": "chrome"}, {}):
            try:
                browser = p.chromium.launch(headless=True, **kw)
                break
            except Exception as exc:
                last = exc
        if browser is None:
            raise DouyinError(f"启动浏览器失败：{last}")

        try:
            ctx = browser.new_context(user_agent=UA, locale="zh-CN",
                                      viewport={"width": 1280, "height": 800})
            page = ctx.new_page()
            page.on("response", on_response)
            try:
                page.goto(page_url, wait_until="domcontentloaded",
                          timeout=timeout * 1000)
            except Exception:
                pass
            # 给前端一点时间发出 detail 请求
            for _ in range(30):
                if detail["data"]:
                    break
                page.wait_for_timeout(500)
            try:
                title["text"] = page.title() or ""
            except Exception:
                pass
            ctx.close()
        finally:
            browser.close()

    d = detail["data"]
    if not d:
        raise DouyinError(
            "打开页面后没拿到抖音的视频数据（可能是地区限制、验证码，或该视频已删除）。\n"
            "请在浏览器里手动打开这个链接确认能播，再重试。")

    items = _pick_gear(d)
    if not items:
        raise DouyinError("抖音返回的数据里没有可用的视频地址。")

    info = {
        "id": vid,
        "title": (d.get("desc") or title["text"] or "").strip(),
        "author": ((d.get("author") or {}).get("nickname") or "").strip(),
        "duration_ms": int(((d.get("video") or {}).get("duration")) or 0),
        "items": items,
    }
    _CACHE[vid] = (_time.time(), info)
    return info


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
