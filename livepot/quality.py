# -*- coding: utf-8 -*-
"""智能选档、Cookie 解析、B站登录校验/选集与全平台画质探测。"""
import json
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

from . import config, env, netproxy, router

# 点播元信息短期内存缓存（避免 粘贴→取画质→智能选档→播放 重复调用 2~3 次 yt-dlp -J）
_YTDLP_INFO_CACHE = {}  # (url, proxy, cookie_sig) -> (ts, info_dict)
_YTDLP_INFO_LOCK = threading.Lock()
_YTDLP_INFO_TTL = 240.0

_BILI_QN_NOTES = {
    127: "8K 超高清",
    126: "杜比视界",
    125: "HDR 真彩",
    120: "4K 超清",
    116: "1080P 60帧",
    112: "1080P+ 高码率",
    80: "1080P 高清",
    64: "720P 高清",
    32: "480P 清晰",
    16: "360P 流畅",
}


def _pick_by_kbps(cands, limits):
    """cands=[(name,kbps)]，挑带宽吃得下的最高档；都吃不下取最低档。"""
    ordered = sorted(cands, key=lambda x: x[1], reverse=True)
    if not ordered:
        return None
    cap = limits.get("capacity_kbps")
    if not cap:
        return ordered[0]
    for name, kbps in ordered:
        if kbps <= cap:
            return name, kbps
    return ordered[-1]


def pick_smart(url, proxy=None):
    """智能选档：结合实测带宽 + 屏幕/CPU 上限。返回 (画质名, 说明)。"""
    env_data = env.probe_env()
    lim = env_data.get("limits") or {}
    platform = router.detect_platform(url)
    mbps = lim.get("measured_mbps")

    if router.is_vod(url):
        hs = []
        try:
            if platform == "douyin" and config.douyin_mod is not None:
                # 抖音走浏览器接口，顺带能拿到真实档位；yt-dlp 那条路要 cookie，别白试
                info = config.douyin_mod.fetch(url)
                hs = sorted({min(i["width"], i["height"]) for i in info["items"]
                             if i.get("width") and i.get("height")}, reverse=True)
            else:
                info = _ytdlp_info(url, proxy)
                hs = sorted({int(f["height"]) for f in (info.get("formats") or [])
                             if f.get("height") and f.get("vcodec") not in (None, "none")},
                            reverse=True)
        except Exception as exc:
            config.log(f"点播档位探测失败：{exc}")
        if hs:
            max_h = lim.get("max_height") or 1080
            # 点播不是实时流：带宽够（≥40Mbps）且有 4K 档时，允许选 2160，
            # 由显卡降采样到屏幕分辨率，比 1080P 更清晰（大会员 4K 档常带高码率）。
            if mbps and mbps >= 40 and any(h >= 2160 for h in hs):
                max_h = max(max_h, 2160)
            cap = lim.get("capacity_kbps")
            for h in hs:
                if h > max_h:
                    continue
                if cap and env.RES_KBPS.get(h, 6000) > cap:
                    continue
                return f"{h}P", f"带宽 {mbps}Mbps、上限 {max_h}P → 选 {h}P"
            return f"{hs[-1]}P", "带宽偏低，已退到最低档"
        return "best", "信息不足，用自适应 best"

    if platform == "huya":
        try:
            quals, _ = config.huya.list_qualities(url)
            # HDR 档需要 HEVC 编码参数，当前签名路径（codec=264）取不到，
            # 智能选档时排除，避免选到播不了的档。
            cands = [(q["name"], (q.get("bitrate") or 0) or 8000) for q in quals
                     if "HDR" not in (q.get("name") or "").upper()]
            pick = _pick_by_kbps(cands, lim)
            if pick:
                name, kbps = pick
                return name, f"带宽 {mbps}Mbps → 选 {name}（约 {kbps}kbps）"
        except Exception as exc:
            config.log(f"虎牙码率探测失败：{exc}")
        return "best", "取不到码率表，用原画/最高档"

    return "best", "该平台没有码率信息，用自适应 best"


# ---------------------------------------------------------------------------
# 画质列表与 Cookie
# ---------------------------------------------------------------------------

def _cookie_cfg():
    return (config._load_config().get("cookies") or {})


def _ytdlp_cookie_args():
    """Cookie 来源：导出的 cookies.txt 优先，否则直读本机浏览器登录态。

    只读浏览器本地 cookie 数据库或用户自己导出的文件，不接触账号密码。"""
    cfg = _cookie_cfg()
    f = cfg.get("file")
    if f and Path(f).exists():
        return ["--cookies", str(f)]
    b = (cfg.get("browser") or "").strip()
    if b:
        return ["--cookies-from-browser", b]
    return []


def _netscape_cookies(url):
    """从导出的 cookies.txt 取出与目标域名匹配的 cookie 对（供 streamlink 用）。"""
    cfg = _cookie_cfg()
    f = cfg.get("file")
    if not f or not Path(f).exists() or not url:
        return []
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    out = []
    try:
        for line in Path(f).read_text(encoding="utf-8", errors="replace").splitlines():
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) < 7:
                continue
            domain, _flag, _path, _sec, _exp, name, value = parts[:7]
            d = domain.lstrip(".").lower()
            if host == d or host.endswith("." + d):
                out.append((name, value))
    except Exception:
        return []
    return out


def _streamlink_common(proxy, url=None):
    args = []
    if proxy:
        args += ["--http-proxy", proxy, "--https-proxy", proxy]
    for name, value in _netscape_cookies(url or ""):
        args += ["--http-cookie", f"{name}={value}"]
    return args


def _cookie_error_hint(err):
    """浏览器 Cookie 读不出来时，给出可执行的替代做法。"""
    text = (err or "").lower()
    if "cookie database" in text or "could not copy" in text or "failed to decrypt" in text:
        return ("读取浏览器 Cookie 失败（新版 Chrome/Edge 有加密保护或数据库被占用）。"
                "请改用导出的 cookies.txt：在浏览器装「Get cookies.txt LOCALLY」扩展导出 B 站 cookie，"
                "然后在工具里点「选 cookies.txt」选中该文件；或改用 Firefox 登录。")
    return ""


def _vod_label(height, f):
    """点播档位标签：标出 60 帧 / HDR / 大会员高码率，一眼看出值不值得选。"""
    try:
        fps = float(f.get("fps") or 0)
    except (TypeError, ValueError):
        fps = 0.0
    note = (f.get("format_note") or "").strip()
    dr = (f.get("dynamic_range") or "").upper()
    tbr = f.get("tbr") or f.get("vbr") or 0
    bits = [f"{height}P"]
    if fps >= 50:
        bits.append("60帧")
    elif fps >= 40:
        bits.append(f"{int(fps)}帧")
    if "DOLBY" in dr or "DV" in dr:
        bits.append("杜比视界")
    elif dr and dr not in ("SDR", "UNKNOWN"):
        bits.append("HDR")
    if note and (any(k in note for k in ("高码率", "大会员", "会员", "8K", "4K"))
                 or "+" in note):
        if note not in " ".join(bits):
            bits.append(note)
    head = " ".join(bits)
    if tbr:
        return f"{head} · {tbr / 1000:.1f}Mbps"
    return head


def _bili_cookie_header():
    """把配置里的 B 站 cookie 拼成请求头（仅用于验证登录身份）。"""
    pairs = _netscape_cookies("https://api.bilibili.com/")
    return "; ".join(f"{k}={v}" for k, v in pairs)


def bili_login_check():
    """查询 B 站 nav 接口，返回登录状态与大会员信息。"""
    hdr = _bili_cookie_header()
    if not hdr:
        return {"ok": False,
                "msg": "没有可用的 cookies.txt。浏览器方式无法直接验证身份，"
                       "建议导出 cookies.txt 后用「选 cookies.txt」。"}
    req = urllib.request.Request(
        "https://api.bilibili.com/x/web-interface/nav",
        headers={"User-Agent": config.UA, "Referer": "https://www.bilibili.com/",
                 "Cookie": hdr})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:
        return {"ok": False, "msg": f"查询 B 站接口失败：{exc}"}
    d = data.get("data") or {}
    if not d.get("isLogin"):
        return {"ok": False, "msg": "Cookie 无效或已过期（isLogin=false），请重新导出。"}
    vip = d.get("vipStatus") == 1
    label = (d.get("vip_label") or {})
    lv = d.get("level")
    if lv is None:
        lv = ((d.get("level_info") or {}).get("current_level"))
    return {"ok": True, "uname": d.get("uname") or "", "level": lv,
            "vip": vip,
            "vip_label": label.get("text") if isinstance(label, dict) else "",
            "msg": f"已登录：{d.get('uname')}（Lv{lv if lv is not None else '?'}）"
                   + ("，大会员有效" if vip else "，未检测到大会员")}


def _info_cache_key(url, proxy=None):
    ck = _cookie_cfg()
    ck_sig = f"{ck.get('file') or ''}|{ck.get('browser') or ''}"
    return (router.normalize_url(url), proxy or "", ck_sig)


def clear_ytdlp_info_cache():
    with _YTDLP_INFO_LOCK:
        _YTDLP_INFO_CACHE.clear()


def get_cached_ytdlp_info(url, proxy=None):
    """仅读取尚未过期的进程内点播元信息缓存，不触发网络或子进程。"""
    key = _info_cache_key(url, proxy)
    now = time.monotonic()
    with _YTDLP_INFO_LOCK:
        hit = _YTDLP_INFO_CACHE.get(key)
        if hit and (now - hit[0]) < _YTDLP_INFO_TTL:
            return hit[1]
    return None


def _parse_bili_bvid_and_page(url):
    m = re.search(r"bilibili\.com/video/(BV[0-9A-Za-z]+)", url or "", re.IGNORECASE)
    if not m:
        return None, 1
    bvid = m.group(1)
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    try:
        page = max(1, int((qs.get("p") or ["1"])[0]))
    except (TypeError, ValueError):
        page = 1
    return bvid, page


def _bili_fast_info(url):
    """直连 B 站开放接口快速获取视频元信息与 DASH 流（~0.25s，绕开代理，严格排除 av01）。

    仅在普通 B 站 /video/BV... 且未配置浏览器直读 Cookie 时生效；异常或缺失 DASH 时返回 None 回退 yt-dlp。
    """
    bvid, page = _parse_bili_bvid_and_page(url)
    if not bvid:
        return None
    ck_cfg = _cookie_cfg()
    if not ck_cfg.get("file") and ck_cfg.get("browser"):
        # 用户显式选了 browser cookie 时仍走 yt-dlp 读取浏览器登录态
        return None

    headers = {"User-Agent": config.UA, "Referer": "https://www.bilibili.com/"}
    ck_hdr = _bili_cookie_header()
    if ck_hdr:
        headers["Cookie"] = ck_hdr

    try:
        req1 = urllib.request.Request(
            f"https://api.bilibili.com/x/web-interface/view?bvid={urllib.parse.quote(bvid)}",
            headers=headers,
        )
        with netproxy._NO_PROXY_OPENER.open(req1, timeout=6) as resp1:
            j1 = json.loads(resp1.read().decode("utf-8", "replace"))
        if j1.get("code") != 0 or not isinstance(j1.get("data"), dict):
            return None
        vd = j1["data"]
        pages = vd.get("pages") or []
        chosen_p = None
        for p_item in pages:
            if int(p_item.get("page") or 0) == page:
                chosen_p = p_item
                break
        if chosen_p is None and pages:
            chosen_p = pages[min(page - 1, len(pages) - 1)]
        cid = (chosen_p or {}).get("cid") or vd.get("cid")
        if not cid:
            return None
        dur = float((chosen_p or {}).get("duration") or vd.get("duration") or 0)

        play_api = (
            f"https://api.bilibili.com/x/player/playurl?"
            f"bvid={urllib.parse.quote(bvid)}&cid={cid}&qn=127&fnval=4048&fourk=1"
        )
        req2 = urllib.request.Request(play_api, headers=headers)
        with netproxy._NO_PROXY_OPENER.open(req2, timeout=6) as resp2:
            j2 = json.loads(resp2.read().decode("utf-8", "replace"))
        if j2.get("code") != 0 or not isinstance(j2.get("data"), dict):
            return None
        dash = (j2["data"].get("dash") or {})
        v_list = dash.get("video") or []
        a_list = dash.get("audio") or []
        if not v_list or not a_list:
            return None

        formats = []
        play_hdrs = {"User-Agent": config.UA, "Referer": "https://www.bilibili.com/"}
        for v in v_list:
            codec = str(v.get("codecs") or "")
            # 严格遵守不变量 2：排除 AV1（av01 / codecid==13）
            if codec.lower().startswith("av01") or int(v.get("codecid") or 0) == 13:
                continue
            v_url = v.get("baseUrl") or v.get("base_url") or ""
            if not v_url:
                continue
            fps_raw = str(v.get("frameRate") or v.get("frame_rate") or "0")
            try:
                if "/" in fps_raw:
                    num, den = fps_raw.split("/", 1)
                    fps_val = float(num) / max(1.0, float(den))
                else:
                    fps_val = float(fps_raw)
            except Exception:
                fps_val = 0.0
            qn_id = int(v.get("id") or 0)
            sb = v.get("SegmentBase") or v.get("segment_base") or {}
            tbr = float(v.get("bandwidth") or 0) / 1000.0
            formats.append({
                "format_id": f"bili_v_{qn_id}_{v.get('codecid') or 0}",
                "ext": "mp4",
                "width": int(v.get("width") or 0),
                "height": int(v.get("height") or 0),
                "fps": round(fps_val, 2),
                "vcodec": codec or "avc1",
                "acodec": "none",
                "tbr": tbr,
                "vbr": tbr,
                "format_note": _BILI_QN_NOTES.get(qn_id, ""),
                "dynamic_range": "HDR" if qn_id == 125 else ("DOLBY" if qn_id == 126 else "SDR"),
                "url": v_url,
                "http_headers": dict(play_hdrs),
                "_bili_mime": v.get("mimeType") or v.get("mime_type") or "video/mp4",
                "_bili_dash_init": sb.get("Initialization") or sb.get("initialization") or "",
                "_bili_dash_index": sb.get("indexRange") or sb.get("index_range") or "",
            })

        for a in a_list:
            a_url = a.get("baseUrl") or a.get("base_url") or ""
            if not a_url:
                continue
            codec = str(a.get("codecs") or "mp4a.40.2")
            sb = a.get("SegmentBase") or a.get("segment_base") or {}
            abr = float(a.get("bandwidth") or 0) / 1000.0
            formats.append({
                "format_id": f"bili_a_{a.get('id') or 0}",
                "ext": "m4a",
                "vcodec": "none",
                "acodec": codec,
                "abr": abr,
                "tbr": abr,
                "url": a_url,
                "http_headers": dict(play_hdrs),
                "_bili_mime": a.get("mimeType") or a.get("mime_type") or "audio/mp4",
                "_bili_dash_init": sb.get("Initialization") or sb.get("initialization") or "",
                "_bili_dash_index": sb.get("indexRange") or sb.get("index_range") or "",
            })

        if not any(f.get("vcodec") != "none" for f in formats):
            return None
        owner = vd.get("owner") or {}
        bili_parts = []
        if len(pages) > 1:
            for p_item in pages:
                pno = int(p_item.get("page") or 0)
                if pno <= 0:
                    continue
                pname = (p_item.get("part") or "").strip()
                p_url = f"https://www.bilibili.com/video/{bvid}" + (f"?p={pno}" if pno > 1 else "")
                bili_parts.append({
                    "page": pno,
                    "part": pname,
                    "label": f"P{pno}" + (f" · {pname}" if pname else ""),
                    "url": p_url,
                })
        return {
            "id": bvid,
            "title": vd.get("title") or "",
            "uploader": owner.get("name") or "",
            "channel": owner.get("name") or "",
            "duration": dur,
            "formats": formats,
            "_bili_parts": bili_parts,
            "_fast_source": "bilibili-api",
        }
    except Exception:
        return None


def select_dash_pair(info, height=None):
    """从元信息 formats 中选出最佳非 av01 视频轨 + AAC 音轨，返回 (v_fmt, a_fmt) 或 (None, None)。

    严格遵循不变量 2：排除 av01，同档优先高码率（H.264/HEVC 均可无损 remux/DASH）。
    """
    if not isinstance(info, dict):
        return None, None
    fmts = info.get("formats") or []
    v_cands = [
        f for f in fmts
        if f.get("url")
        and f.get("vcodec") not in (None, "none")
        and not str(f.get("vcodec") or "").lower().startswith("av01")
    ]
    if height:
        capped = [f for f in v_cands if int(f.get("height") or 0) <= int(height)]
        if capped:
            v_cands = capped
    if not v_cands:
        return None, None

    # 若候选里有带音视频合一的流且没有独立音轨，交由调用方处理
    a_cands = [
        f for f in fmts
        if f.get("url")
        and f.get("acodec") not in (None, "none")
        and f.get("vcodec") in (None, "none")
    ]
    v_only = [f for f in v_cands if f.get("acodec") in (None, "none")]

    def _v_score(f):
        vc = str(f.get("vcodec") or "").lower()
        codec_pref = 2 if vc.startswith("avc1") or vc.startswith("h264") else (1 if vc.startswith(("hev1", "hvc1", "hevc")) else 0)
        return (int(f.get("height") or 0), float(f.get("tbr") or f.get("vbr") or 0.0), codec_pref)

    if v_only and a_cands:
        v_best = max(v_only, key=_v_score)
        aac_cands = [f for f in a_cands if str(f.get("acodec") or "").lower().startswith("mp4a")]
        a_pool = aac_cands or a_cands
        a_best = max(a_pool, key=lambda f: float(f.get("abr") or f.get("tbr") or 0.0))
        return v_best, a_best

    # 单流（音视频合一）
    muxed = [f for f in v_cands if f.get("acodec") not in (None, "none")]
    if muxed:
        return max(muxed, key=_v_score), None
    return None, None


def _ytdlp_info(url, proxy=None, use_cache=True):
    """读取点播视频元信息（含 4 分钟内存缓存 + B站直连极速解析 + 进程内 yt_dlp）。"""
    key = _info_cache_key(url, proxy)
    if use_cache:
        cached = get_cached_ytdlp_info(url, proxy)
        if cached is not None:
            return cached

    # 1) B 站普通视频直连官方接口（~0.24s，绕过代理与 yt-dlp 启动开销）
    norm_u = router.normalize_url(url)
    if not proxy and router.detect_platform(norm_u) == "bilibili" and "/video/BV" in norm_u:
        t0 = time.monotonic()
        fast = _bili_fast_info(norm_u)
        if fast is not None:
            config.log(f"B站极速解析完成（{time.monotonic() - t0:.2f}s，直连官方接口）。")
            with _YTDLP_INFO_LOCK:
                _YTDLP_INFO_CACHE[key] = (time.monotonic(), fast)
            return fast

    # 2) 进程内 yt_dlp（省去拉起新 Python 进程与重复 import 开销）
    config.log("yt-dlp 读取视频信息 …")
    try:
        import yt_dlp
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
        }
        ck_cfg = _cookie_cfg()
        ck_file = ck_cfg.get("file")
        if ck_file and Path(ck_file).exists():
            ydl_opts["cookiefile"] = str(ck_file)
        elif (ck_cfg.get("browser") or "").strip():
            ydl_opts["cookiesfrombrowser"] = ((ck_cfg.get("browser") or "").strip(),)
        if proxy:
            ydl_opts["proxy"] = proxy
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
        if isinstance(info, dict):
            with _YTDLP_INFO_LOCK:
                _YTDLP_INFO_CACHE[key] = (time.monotonic(), info)
            return info
    except Exception as exc:
        err_s = str(exc)
        hint = _cookie_error_hint(err_s)
        if hint:
            config.log(hint)
            raise RuntimeError(f"yt-dlp 解析失败：{err_s[-600:]}") from exc
        # 非 Cookie 报错时回退到外部子进程（保持冻结版与特殊环境兼容）

    cmd = [sys.executable, "-m", "yt_dlp", "-J", "--no-warnings", url]
    cmd += _ytdlp_cookie_args()
    if proxy:
        cmd += ["--proxy", proxy]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=240,
                          creationflags=config.NO_WINDOW)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        hint = _cookie_error_hint(err)
        if hint:
            config.log(hint)
        raise RuntimeError(f"yt-dlp 解析失败：{err[-600:]}")
    info = json.loads(proc.stdout)
    with _YTDLP_INFO_LOCK:
        _YTDLP_INFO_CACHE[key] = (time.monotonic(), info)
    return info


_SL_SESSION = None
_SL_SESSION_LOCK = threading.Lock()


def _streamlink_fetch_inprocess(url, proxy=None):
    """优先进程内调用 streamlink API（省去每次 3 秒 python 子进程冷启动），失败返回 None 回退子进程。"""
    global _SL_SESSION
    try:
        import streamlink
    except Exception:
        return None
    with _SL_SESSION_LOCK:
        if _SL_SESSION is None:
            _SL_SESSION = streamlink.Streamlink()
        sess = _SL_SESSION
    try:
        sess.set_option("http-proxy", proxy or None)
        sess.set_option("https-proxy", proxy or None)
        ck_pairs = _netscape_cookies(url or "")
        sess.set_option("http-cookies", dict(ck_pairs) if ck_pairs else {})
        plugin_name, plugin_cls, resolved_url = sess.resolve_url(url)
        plugin = plugin_cls(sess, resolved_url)
        streams = plugin.streams()
        if not streams:
            raise RuntimeError(
                "这个直播间现在没有可播的流 —— 多半是主播未开播 / 已下播 / 房间号变了。\n"
                "请先在浏览器里打开该链接，确认页面显示「直播中」再点获取画质。"
            )
        meta_author = ""
        meta_title = ""
        try:
            meta_author = str(plugin.get_author() or "")
            meta_title = str(plugin.get_title() or "")
        except Exception:
            pass
        return {
            "plugin": plugin_name or "",
            "streams": {k: True for k in streams.keys()},
            "metadata": {"author": meta_author, "title": meta_title},
        }
    except RuntimeError:
        raise
    except Exception as exc:
        ename = type(exc).__name__
        if ename == "NoPluginError":
            raise RuntimeError(
                "streamlink 不认识这个链接。请直接粘贴直播间或视频页地址"
                "（例如 https://live.douyin.com/123456789 或 https://www.douyin.com/video/xxx）。"
            )
        return None


def format_seek_hms(seconds):
    """将秒数格式化为 PotPlayer / 章节标准 HH:MM:SS 字符串。"""
    try:
        sec = max(0, int(round(float(seconds or 0.0))))
    except (TypeError, ValueError):
        sec = 0
    h = sec // 3600
    m = (sec % 3600) // 60
    s = sec % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def extract_chapters(info):
    """从 yt-dlp / 视频元数据提取标准章节列表 [{"index","title","start_time","end_time","label"}]。"""
    raw = (info or {}).get("chapters")
    if not isinstance(raw, list) or not raw:
        return []
    out = []
    for idx, ch in enumerate(raw, 1):
        if not isinstance(ch, dict):
            continue
        try:
            st = max(0.0, float(ch.get("start_time") or 0.0))
        except (TypeError, ValueError):
            st = 0.0
        try:
            et = max(st, float(ch.get("end_time") or st))
        except (TypeError, ValueError):
            et = st
        title = str(ch.get("title") or f"章节 {idx}").strip() or f"章节 {idx}"
        hms = format_seek_hms(st)
        out.append({
            "index": idx,
            "title": title,
            "start_time": st,
            "end_time": et,
            "hms": hms,
            "label": f"{idx:02d} · {hms}  {title}",
        })
    return out


def list_qualities(url, proxy=None):
    """返回 (qualities, meta)。

    qualities: [{"name", "label"}]，name 用于播放参数，label 用于显示。
    首个元素固定为 best（自动）。"""
    url = router.normalize_url(url)
    platform = router.detect_platform(url)
    config.log(f"取画质：{url}")
    if router.is_douyin_non_playable_page(url):
        raise RuntimeError(
            "这是抖音首页或推荐流地址（不含具体视频 ID，也不是直播间）。\n"
            "请在抖音页面点「分享 → 复制链接」，或点开视频详情页复制带 /video/ 或 modal_id= 的链接后再粘贴。"
        )
    best = {"name": "best", "label": "自动（best）"}
    smart = {"name": "smart", "label": "智能（按本机带宽/硬件自动选）"}

    # 第三方直链流（.m3u8 / .mp4 / .flv / .mpd / .webm / .mkv）：<1ms 秒识
    if router.is_direct_media(url):
        kind = config.web_sniffer.media_kind(url).upper() if config.web_sniffer is not None else "MEDIA"
        items = [best, {"name": "sniff:0", "label": f"直链流（{kind}）"}]
        meta = {"platform": "other", "plugin": "direct-media",
                "author": urllib.parse.urlparse(url).netloc,
                "title": config.web_sniffer.Path_stem_from_url(url) if config.web_sniffer is not None else url}
        return items, meta

    if router.is_vod(url):
        # 抖音视频优先纯 HTTP 秒解，失败回退常驻 Edge 池，支持主页/合集解析最新一条
        if platform == "douyin" and config.douyin_mod is not None:
            try:
                if hasattr(config.douyin_mod, "is_profile_or_collection") and config.douyin_mod.is_profile_or_collection(url):
                    latest = config.douyin_mod.resolve_latest_video(url)
                    config.log(f"已从抖音主页/合集解析最新视频：{latest}")
                    url = latest
                items, meta = config.douyin_mod.qualities(url)
                meta["resolved_url"] = url
                return items, meta
            except Exception as exc:
                config.log(f"抖音直取失败（{exc}），改走 yt-dlp。")
        info = _ytdlp_info(url, proxy)
        fmts = [f for f in (info.get("formats") or [])
                if f.get("height") and f.get("vcodec") not in (None, "none")]
        groups = {}
        for f in fmts:
            groups.setdefault(int(f["height"]), []).append(f)
        items = [smart, best]
        for h in sorted(groups, reverse=True):
            best_f = max(groups[h],
                         key=lambda f: f.get("tbr") or f.get("vbr") or 0)
            items.append({"name": f"{h}p", "label": _vod_label(h, best_f)})
        if len(items) <= 2:
            raise RuntimeError("yt-dlp 没找到可用的视频格式（可能需要登录或该视频受限）。")
        meta = {"platform": platform, "plugin": "yt-dlp",
                "author": info.get("uploader") or info.get("channel") or "",
                "title": info.get("title") or ""}
        if info.get("_bili_parts"):
            meta["parts"] = info["_bili_parts"]
        chapters = extract_chapters(info)
        if chapters:
            meta["chapters"] = chapters
        return items, meta

    if platform == "huya":
        quals, info = config.huya.list_qualities(url)
        items = [smart, best]
        for q in quals:
            name = q["name"]
            # sDisplayName 本身已是人可读档名（如 蓝光50M/超清/流畅/2K），
            # 只额外标记原画档，避免再拼码率造成"0M/双M"之类的歧义。
            label = f"{name}（原画）" if q["original"] else name
            items.append({"name": name, "label": label})
        meta = {"platform": "huya", "author": info.get("nick"),
                "title": info.get("introduction")}
        return items, meta

    # 其他平台：优先进程内 streamlink（<0.5s），回退子进程 streamlink --json；
    # 若为不知名第三方网页（streamlink 不支持），自动接力 yt-dlp → 通用网页嗅探引擎 web_sniffer！
    if platform == "other":
        # 1) 先尝试 yt-dlp（原生支持 Vimeo/TED/AcFun/Twitter/Reddit 等上千站点）
        try:
            info = _ytdlp_info(url, proxy)
            fmts = [f for f in (info.get("formats") or [])
                    if f.get("height") and f.get("vcodec") not in (None, "none")]
            groups = {}
            for f in fmts:
                groups.setdefault(int(f["height"]), []).append(f)
            if groups:
                items = [smart, best]
                for h in sorted(groups, reverse=True):
                    best_f = max(groups[h], key=lambda f: f.get("tbr") or f.get("vbr") or 0)
                    items.append({"name": f"{h}p", "label": _vod_label(h, best_f)})
                meta = {"platform": "other", "plugin": "yt-dlp",
                        "author": info.get("uploader") or urllib.parse.urlparse(url).netloc,
                        "title": info.get("title") or ""}
                chapters = extract_chapters(info)
                if chapters:
                    meta["chapters"] = chapters
                return items, meta
        except Exception:
            pass
        # 2) 回退万能第三方网页视频嗅探（纯 HTTP HTML/iframe -> 无头 Edge 网络流捕获）
        if config.web_sniffer is not None:
            config.log(f"未知第三方网页，启动万能视频嗅探：{url}")
            sn = config.web_sniffer.sniff(url, proxy=proxy)
            items = [best]
            for idx_s, st in enumerate(sn.get("streams") or []):
                items.append({"name": f"sniff:{idx_s}", "label": st.get("label") or f"嗅探流 #{idx_s + 1}"})
            meta = {"platform": "other", "plugin": sn.get("source", "web-sniffer"),
                    "author": sn.get("host") or "",
                    "title": sn.get("title") or ""}
            config.log(f"第三方网页嗅探成功（来源={sn.get('source')}，发现 {len(items) - 1} 条可播流）。")
            return items, meta

    t_sl = time.monotonic()
    data = _streamlink_fetch_inprocess(url, proxy)
    if data is not None:
        config.log(f"streamlink 进程内解析完成（{time.monotonic() - t_sl:.2f}s）。")
    else:
        cmd = [sys.executable, "-m", "streamlink", "--json"] + _streamlink_common(proxy, url) + [url]
        config.log(f"streamlink 取画质：{' '.join(cmd[:4])} …")
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45,
                                  creationflags=config.NO_WINDOW)
        except subprocess.TimeoutExpired:
            raise RuntimeError("获取画质超时（45 秒）。可能是该直播间未开播，"
                               "或网络到平台的连接不稳定。")
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            low = err.lower()
            if "no playable streams" in low:
                raise RuntimeError(
                    "这个直播间现在没有可播的流 —— 多半是主播未开播 / 已下播 / 房间号变了。\n"
                    "请先在浏览器里打开该链接，确认页面显示「直播中」再点获取画质。")
            if "no plugin can handle url" in low:
                raise RuntimeError(
                    "streamlink 不认识这个链接。请直接粘贴直播间或视频页地址"
                    "（例如 https://live.douyin.com/123456789）。")
            raise RuntimeError(f"streamlink 解析失败：{err[-600:]}")
        data = json.loads(proc.stdout)
    streams = data.get("streams", {})
    names = list(streams.keys())
    items = [smart, best]
    dy_labels = {"full_hd1": "原画（full_hd1）", "hd1": "高清（hd1）",
                 "sd2": "标清（sd2）", "sd1": "流畅（sd1）"}
    for n in names:
        if n in ("best", "worst"):
            continue
        if config.live_radar is not None:
            label = config.live_radar.friendly_quality_label(platform, n)
        else:
            label = dy_labels.get(n, n) if platform == "douyin" else n
        items.append({"name": n, "label": label})
    # 让 worst 也可见，但放到最后
    worst_lbl = config.live_radar.friendly_quality_label(platform, "worst") if config.live_radar is not None else "worst（最低）"
    items.append({"name": "worst", "label": worst_lbl})
    meta = {"platform": platform, "plugin": data.get("plugin", ""),
            "author": (data.get("metadata") or {}).get("author", ""),
            "title": (data.get("metadata") or {}).get("title", "")}
    return items, meta


def list_qualities_with_timeout(url, proxy=None, timeout=45.0):
    """带外层看门狗的取画质封装（默认 45 秒），防止抖音/虎牙/yt-dlp/streamlink 无限转圈。"""
    box = {"res": None, "err": None}
    done = threading.Event()

    def _run():
        try:
            box["res"] = list_qualities(url, proxy)
        except Exception as exc:
            box["err"] = exc
        finally:
            done.set()

    t = threading.Thread(target=_run, name="LivePot-Fetch-Watchdog", daemon=True)
    t.start()
    if not done.wait(timeout=float(timeout)):
        raise TimeoutError(
            f"获取画质超时（{int(timeout)} 秒）。可能是直播间未开播、网络波动或页面加载卡住，"
            "建议重试、切换代理状态或换一条线路。"
        )
    if box["err"] is not None:
        raise box["err"]
    return box["res"]


def resolve_bili_part_url(url, part_num):
    """把 B 站多 P 视频或番剧链接解析到第 part_num 集（1-indexed），返回 (part_url, label, all_parts)。"""
    if config.live_radar is None:
        return url, "", []
    parts = config.live_radar.fetch_bili_parts(url, cookie_header=_bili_cookie_header())
    if not parts:
        return url, "", []
    idx = max(1, int(part_num or 1))
    chosen = next((p for p in parts if int(p.get("page") or 0) == idx), None)
    if chosen is None:
        chosen = parts[min(len(parts) - 1, idx - 1)]
    return chosen.get("url") or url, chosen.get("label") or "", parts


def compute_part_sequence(parts, start_part=1, end_part=None):
    """按 1-indexed 集号范围切出多 P / 番剧自动连播队列。"""
    if not parts:
        return []
    n = len(parts)
    try:
        s = max(1, min(n, int(start_part or 1)))
    except Exception:
        s = 1
    if end_part is None:
        e = n
    else:
        try:
            e = max(s, min(n, int(end_part)))
        except Exception:
            e = n
    # 优先按 page 字段匹配起止索引，未命中则按位置切片
    start_idx = next((i for i, p in enumerate(parts) if int(p.get("page") or 0) == s), s - 1)
    end_idx = next((i for i, p in enumerate(parts) if int(p.get("page") or 0) == e), e - 1)
    if end_idx < start_idx:
        end_idx = start_idx
    return list(parts[start_idx : end_idx + 1])
