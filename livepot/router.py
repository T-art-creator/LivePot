# -*- coding: utf-8 -*-
"""平台识别、链接归一化、点播判定与代理路由判断。"""
import re
import urllib.parse
import urllib.request

from . import config


def detect_platform(url):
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


def normalize_url(url):
    """把各平台分享页/关注页链接统一成插件能识别的标准直播间地址。

    目前主要处理抖音：streamlink 的 douyin 插件只认 live.douyin.com/<web_rid>，
    而用户从网页复制来的往往是 www.douyin.com/follow/live/<id>?anchor_id=… 这类地址。
      - https://live.douyin.com/<id>                         -> 原样
      - https://www.douyin.com/follow/live/<id>?anchor_id=…  -> https://live.douyin.com/<id>
      - https://v.douyin.com/xxxx/（短链）                   -> 先解跳转再归一
    """
    if not url:
        return url
    url = url.strip()
    # 手机 App 分享文案提取（如 "4.15 ... https://v.douyin.com/xxx/ 复制打开抖音"）
    if config.win_tray is not None and (any(c.isspace() for c in url) or not url.startswith(("http://", "https://"))):
        extracted = config.win_tray.extract_supported_url(url)
        if extracted:
            url = extracted
    p = urllib.parse.urlparse(url)
    host = (p.netloc or "").lower()

    # 用户常常只复制到链接的后半截（没有 https://www.douyin.com/ 前缀），
    # 例如：HQ4kd?from_tab_name=main&modal_id=7716164623619181878
    if not host:
        m = (re.search(r"modal_id=(\d{8,})", url)
             or re.search(r"(?:^|[/?&])video/(\d{8,})", url)
             or re.search(r"(\d{15,})", url))
        if m:
            return f"https://www.douyin.com/video/{m.group(1)}"
        return url

    if "bilibili.com" in host:
        m = re.match(r"^/video/(BV[0-9A-Za-z]+|av\d+)/?$", p.path, re.IGNORECASE)
        if m:
            vid = m.group(1)
            qs = urllib.parse.parse_qs(p.query)
            p_val = (qs.get("p") or [""])[0]
            base = f"https://www.bilibili.com/video/{vid}"
            if p_val.isdigit() and int(p_val) > 1:
                return f"{base}?p={int(p_val)}"
            return base
        return url

    if "douyin.com" not in host:
        return url

    if host.startswith("live.douyin.com"):
        m = re.match(r"/+([0-9A-Za-z_]+)", p.path)
        return f"https://live.douyin.com/{m.group(1)}" if m else url

    if host.startswith("v.douyin.com"):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": config.UA})
            with urllib.request.urlopen(req, timeout=12) as resp:
                url = resp.geturl()
            p = urllib.parse.urlparse(url)
            host = (p.netloc or "").lower()
            if host.startswith("live.douyin.com"):
                m = re.match(r"/+([0-9A-Za-z_]+)", p.path)
                return f"https://live.douyin.com/{m.group(1)}" if m else url
        except Exception:
            return url

    m = re.search(r"/live/([0-9A-Za-z_]+)", p.path)
    if m:
        return f"https://live.douyin.com/{m.group(1)}"
    return url


def is_vod(url):
    """判断是否为「点播视频」页。

    streamlink 的插件大多只处理直播，B 站的视频页/番剧页它直接报
    "No plugin can handle URL"，这类地址要交给 yt-dlp 处理。
    """
    p = urllib.parse.urlparse(url)
    host = (p.netloc or "").lower()
    path = p.path or ""
    if "bilibili.com" in host or "b23.tv" in host:
        return "/video/" in path or "/bangumi/" in path or "b23.tv" in host
    if "youtube.com" in host or "youtu.be" in host:
        return "/watch" in path or "/shorts/" in path or "youtu.be" in host
    if "douyin.com" in host:
        if config.douyin_mod is not None and hasattr(config.douyin_mod, "is_profile_or_collection"):
            if config.douyin_mod.is_profile_or_collection(url):
                return True
        return ("/video/" in path or "/share/video/" in path
                or "modal_id" in url)
    return False


def needs_proxy(url):
    host = (urllib.parse.urlparse(url).netloc or "").lower()
    return any(d in host for d in config.NEED_PROXY_DOMAINS)


def platform_name(platform):
    return {
        "huya": "虎牙", "douyu": "斗鱼", "bilibili": "B站",
        "douyin": "抖音", "kuaishou": "快手", "twitch": "Twitch",
        "youtube": "YouTube", "other": "其他",
    }.get(platform, platform)
