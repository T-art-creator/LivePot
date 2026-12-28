# -*- coding: utf-8 -*-
"""智能选档、Cookie 解析、B站登录校验/选集与全平台画质探测。"""
import json
import subprocess
import sys
import threading
import urllib.parse
import urllib.request
from pathlib import Path

from . import config, env, router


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


def _ytdlp_info(url, proxy=None):
    """用 yt-dlp 读取视频元信息（含格式列表），用于点播视频页。"""
    cmd = [sys.executable, "-m", "yt_dlp", "-J", "--no-warnings", url]
    cmd += _ytdlp_cookie_args()
    if proxy:
        cmd += ["--proxy", proxy]
    config.log("yt-dlp 读取视频信息 …")
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=240,
                          creationflags=config.NO_WINDOW)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        hint = _cookie_error_hint(err)
        if hint:
            config.log(hint)
        raise RuntimeError(f"yt-dlp 解析失败：{err[-600:]}")
    return json.loads(proc.stdout)


def list_qualities(url, proxy=None):
    """返回 (qualities, meta)。

    qualities: [{"name", "label"}]，name 用于播放参数，label 用于显示。
    首个元素固定为 best（自动）。"""
    url = router.normalize_url(url)
    platform = router.detect_platform(url)
    config.log(f"取画质：{url}")
    best = {"name": "best", "label": "自动（best）"}
    smart = {"name": "smart", "label": "智能（按本机带宽/硬件自动选）"}

    if router.is_vod(url):
        # 抖音视频用浏览器抓接口（不需要 cookie），支持主页/合集解析最新一条与常驻预热池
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

    # 其他平台：streamlink --json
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
