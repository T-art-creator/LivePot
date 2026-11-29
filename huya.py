# -*- coding: utf-8 -*-
"""虎牙直播解析器（从已验证的 Codex 旧方案 huya_live.py 移植并泛化）。

原方案只支持硬编码的单个房间，这里把房间 URL 参数化，并暴露两个入口：
- list_qualities(url)   -> 返回该房间实际提供的画质列表
- resolve_url(url, name) -> 返回签名后的 FLV 直链（选最快可用 CDN）

签名算法与 Streamlink 的 huya 插件一致，不依赖账号 Cookie，不经过第三方中转。
"""
import base64
import concurrent.futures
import hashlib
import gzip
import html
import json
import random
import re
import time
import urllib.parse
import urllib.request

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "Chrome/131.0 Safari/537.36"
    ),
    "Accept-Encoding": "identity",
}


class OfflineError(RuntimeError):
    """主播当前未开播。"""


class ResolveError(RuntimeError):
    """页面解析或取流失败。"""


def _fetch_page(url):
    headers = dict(HEADERS)
    headers["Referer"] = url
    headers["Origin"] = "https://www.huya.com"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=12) as resp:
        raw = resp.read()
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        return raw.decode(resp.headers.get_content_charset() or "utf-8")


def resolve_room(url):
    """拉取房间页并解析，返回 (room, data, info, cdns, qualities)。"""
    page = _fetch_page(url)

    m = re.search(r"var\s+TT_ROOM_DATA\s*=\s*", page)
    room = json.JSONDecoder().raw_decode(page[m.end():])[0] if m else {}
    if room.get("isReplay") or room.get("isOff") or room.get("isOn") is False:
        raise OfflineError("该直播间当前未开播。")

    start = page.find("var hyPlayerConfig")
    if start < 0:
        raise ResolveError("虎牙页面结构已变化，未找到直播信息。")

    m2 = re.search(r"\bstream\s*:\s*", page[start:])
    if not m2:
        raise ResolveError("当前页面未提供直播流。")

    data = json.JSONDecoder().raw_decode(page[start + m2.end():])[0]
    if isinstance(data, str):
        data = json.loads(base64.b64decode(data))

    info = data["data"][0]["gameLiveInfo"]
    cdns = data["data"][0]["gameStreamInfoList"]
    qualities = data.get("vMultiStreamInfo") or []
    return room, data, info, cdns, qualities


def list_qualities(url):
    """返回 (qualities, info)。

    qualities: [{"name", "bitrate", "original"}...]，bitrate 单位 kbps，
    iBitRate==0 表示原画档。"""
    _, _, info, _, qualities = resolve_room(url)
    result = []
    for q in qualities:
        name = q.get("sDisplayName") or ""
        bitrate = q.get("iBitRate") or 0
        result.append({
            "name": name,
            "bitrate": bitrate,
            "original": bitrate == 0,
        })
    return result, info


def _find_quality(qualities, name):
    """按用户选择匹配画质档位。

    支持精确匹配 sDisplayName、按码率数值匹配（如 "50" -> 蓝光50M）、
    以及 "best"/"自动"/"原画" 语义。"""
    if name in ("best", "自动", "原画", "auto"):
        # 优先原画（iBitRate==0），否则码率最高档
        original = next((q for q in qualities if q.get("iBitRate") == 0), None)
        if original is not None:
            return original
        return max(qualities, key=lambda q: q.get("iBitRate") or 0)

    target = str(name)
    exact = next(
        (q for q in qualities if q.get("sDisplayName", "").strip() == target), None
    )
    if exact is not None:
        return exact

    upper = target.upper()
    contains = next(
        (q for q in qualities if upper in q.get("sDisplayName", "").upper()), None
    )
    if contains is not None:
        return contains

    if target.isdigit():
        want = int(target) * 1000
        by_rate = next((q for q in qualities if q.get("iBitRate") == want), None)
        if by_rate is not None:
            return by_rate

    return None


def _stream_url(cdn, ratio):
    """用虎牙 anti-code 签名算法生成带签名的 FLV 地址。"""
    anti = dict(urllib.parse.parse_qsl(html.unescape(cdn["sFlvAntiCode"])))
    uid = random.randint(12340000, 12349999)
    converted_uid = ((uid << 8) | (uid >> 24)) & 0xFFFFFFFF
    timestamp = int(time.time() * 1000)
    seqid = uid + timestamp
    ctype = anti.get("ctype", "huya_live")
    prefix = base64.b64decode(urllib.parse.unquote(anti["fm"])).decode().split("_")[0]
    h = hashlib.md5(f"{seqid}|{ctype}|100".encode()).hexdigest()
    secret = hashlib.md5(
        f"{prefix}_{converted_uid}_{cdn['sStreamName']}_{h}_{anti['wsTime']}".encode()
    ).hexdigest()
    params = dict(
        wsSecret=secret,
        wsTime=anti["wsTime"],
        ctype=ctype,
        fs=anti.get("fs", ""),
        seqid=seqid,
        u=converted_uid,
        sdk_sid=timestamp,
        ratio=ratio,
        t=100,
        ver=1,
        sv=2401090219,
        codec=264,
    )
    base = re.sub(r"^http:", "https:", cdn["sFlvUrl"])
    return f"{base}/{cdn['sStreamName']}.{cdn['sFlvUrlSuffix']}?{urllib.parse.urlencode(params)}"


def _check_cdn(cdn, ratio):
    url = _stream_url(cdn, ratio)
    started = time.monotonic()
    try:
        req = urllib.request.Request(url, headers=dict(HEADERS))
        with urllib.request.urlopen(req, timeout=5) as resp:
            magic = resp.read(13)
            if magic[:3] != b"FLV":
                raise ResolveError("不是可播放的 FLV 流")
        return {
            "cdn": cdn.get("sCdnType"),
            "url": url,
            "response_seconds": round(time.monotonic() - started, 3),
        }
    except Exception as exc:  # noqa: BLE001 - 只记录类型，不落签名 URL
        return {"cdn": cdn.get("sCdnType"), "error": type(exc).__name__}


def resolve_url(url, quality_name):
    """返回 (stream, info, quality)，stream 含选中的最快 CDN 及签名 URL。"""
    _, data, info, cdns, qualities = resolve_room(url)
    quality = _find_quality(qualities, quality_name)
    if quality is None:
        available = ", ".join(
            q.get("sDisplayName", str(q.get("iBitRate"))) for q in qualities
        )
        raise ResolveError(f"当前没有画质「{quality_name}」，可用画质：{available}")

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        results = list(
            pool.map(lambda c: _check_cdn(c, quality["iBitRate"]), cdns)
        )
    working = sorted(
        (r for r in results if "url" in r), key=lambda r: r["response_seconds"]
    )
    if not working:
        raise ResolveError("所有虎牙直播线路暂时不可达，请稍后重试。")

    selected = working[0]
    selected["quality"] = quality.get("sDisplayName", quality_name)
    selected["ratio"] = quality["iBitRate"]
    selected["author"] = info.get("nick")
    selected["title"] = info.get("introduction")
    return selected, info, quality
