# -*- coding: utf-8 -*-
"""LivePot — 把任意直播间 / 点播视频交给 PotPlayer 播放（窗口 + 命令行双模式）。

用法：
  双击 / 无参数        -> 打开图形窗口
  python LivePot.pyw --url <链接> --quality <画质名> [--proxy]
  python LivePot.pyw --diagnose [--out report.md]

播放优先级（按任务书）：
  1. 虎牙：复用旧方案验证过的签名取流 + ffmpeg 换封装管道喂 PotPlayer；
  2. 其他平台：streamlink <url> <quality> --player "<PotPlayer>"；
  3. 兜底：yt-dlp -g 取直链交给 PotPlayer；点播视频用 yt-dlp + ffmpeg 双输入合成。

所有数据（配置 / 收藏 / 日志 / cookie）都在本目录，不写入系统其它位置。
"""
import argparse
import atexit
import hashlib
import http.server
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import huya

try:
    import bili_login
except Exception:  # 缺 qrcode 等依赖时不影响其它功能
    bili_login = None

try:
    import douyin as douyin_mod
except Exception:  # 缺 playwright 时其余功能照常
    douyin_mod = None

try:
    import asr_engine
except Exception:  # 缺 faster-whisper/numpy 时不影响主播放
    asr_engine = None

try:
    import caption_window
except Exception:
    caption_window = None

try:
    import win_tray
except Exception:
    win_tray = None

try:
    import live_radar
except Exception:
    live_radar = None

try:
    import danmaku as danmaku_mod
except Exception:
    danmaku_mod = None

BASE = Path(__file__).resolve().parent
FAV_FILE = BASE / "favorites.json"
HISTORY_FILE = BASE / "history.json"
HISTORY_LIMIT = 30
LOG_FILE = BASE / "run.log"
CFG_FILE = BASE / "config.json"

APP_NAME = "LivePot"
APP_TITLE = "LivePot — 直播间 / 视频 一键 PotPlayer"
VERSION = "0.10.0"

# 便携目录：把 ffmpeg.exe 放进 tools/ 也能被找到（发布包默认做法）
TOOLS_DIR = BASE / "tools"

# 不硬编码任何个人路径：先看 config.json，再看 tools/ 目录，再看 PATH，最后看常见安装位置
FFMPEG_NAMES = ["ffmpeg.exe", "ffmpeg"]
POTPLAYER_CANDIDATES = [
    str(TOOLS_DIR / "PotPlayerMini64.exe"),
    r"C:\Program Files\DAUM\PotPlayer\PotPlayerMini64.exe",
    r"C:\Program Files\DAUM\PotPlayer\PotPlayerMini.exe",
    r"C:\Program Files (x86)\DAUM\PotPlayer\PotPlayerMini64.exe",
    r"C:\Program Files (x86)\DAUM\PotPlayer\PotPlayerMini.exe",
    r"D:\Program Files\DAUM\PotPlayer\PotPlayerMini64.exe",
]
DEFAULT_PROXY = "http://127.0.0.1:7890"
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW，避免弹出黑框

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"

# 需要走代理的海外平台域名
NEED_PROXY_DOMAINS = ("twitch.tv", "youtube.com", "youtu.be")


# ---------------------------------------------------------------------------
# 路径检测
# ---------------------------------------------------------------------------

def _load_config():
    if CFG_FILE.exists():
        try:
            return json.loads(CFG_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def detect_potplayer():
    cfg = _load_config()
    v = cfg.get("potplayer")
    if v and Path(v).is_file():
        return v
    for p in POTPLAYER_CANDIDATES:
        if Path(p).is_file():
            return p
    # 兜底：注册表
    try:
        import winreg
        for root, key in ((winreg.HKEY_CURRENT_USER, r"Software\DAUM\PotPlayer64"),
                          (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\DAUM\PotPlayer64")):
            try:
                with winreg.OpenKey(root, key) as k:
                    folder, _ = winreg.QueryValueEx(k, "ProgramFolder")
                    exe = Path(folder) / "PotPlayerMini64.exe"
                    if exe.is_file():
                        return str(exe)
            except OSError:
                continue
    except Exception:
        pass
    return None


def _find_tool(names, extra_dirs=()):
    """在 tools/、PATH 与常见位置里找一个可执行文件。"""
    for d in (TOOLS_DIR, TOOLS_DIR / "bin"):
        for n in names:
            p = d / n
            if p.is_file():
                return str(p)
    for n in names:
        w = shutil.which(n)
        if w:
            return w
    for d in extra_dirs:
        for n in names:
            try:
                p = Path(d) / n
                if p.is_file():
                    return str(p)
            except OSError:
                continue
    return None


def detect_ffmpeg():
    cfg = _load_config()
    v = cfg.get("ffmpeg")
    if v and Path(v).is_file():
        return v
    return _find_tool(FFMPEG_NAMES, extra_dirs=[r"C:\ffmpeg\bin", r"C:\Program Files\ffmpeg\bin",
                                                str(BASE), str(BASE / "bin")])


def detect_ffprobe():
    cfg = _load_config()
    v = cfg.get("ffprobe")
    if v and Path(v).is_file():
        return v
    ff = detect_ffmpeg()
    if ff:
        cand = Path(ff).with_name("ffprobe.exe")
        if cand.is_file():
            return str(cand)
    return _find_tool(["ffprobe.exe", "ffprobe"], extra_dirs=[str(BASE), str(BASE / "bin")])


def detect_pythonw():
    """桌面快捷方式要用 pythonw（无控制台），找不到就用当前解释器。"""
    cfg = _load_config()
    v = cfg.get("pythonw")
    if v and Path(v).is_file():
        return v
    cand = Path(sys.executable).with_name("pythonw.exe")
    if cand.is_file():
        return str(cand)
    return sys.executable


POTPLAYER = detect_potplayer()
FFMPEG = detect_ffmpeg()
FFPROBE = detect_ffprobe()
PYTHONW = detect_pythonw()


# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------

_log_lock = threading.Lock()
_log_queue = queue.Queue()  # GUI 轮询用
_print_to_stdout = False
_play_done = threading.Event()  # 播放结束时置位（CLI 阻塞用）

# 最近一次播放的媒体信息（供实时翻译线程读取，不改动 play() 返回值）
_LAST_MEDIA_LOCK = threading.Lock()
_LAST_MEDIA_INFO = {}
_media_ready = threading.Event()


def _set_last_media(stream_url, proxy, platform, quality, route, is_vod_flag,
                    source_url="", headers=None):
    with _LAST_MEDIA_LOCK:
        _LAST_MEDIA_INFO.clear()
        _LAST_MEDIA_INFO.update({
            "stream_url": stream_url,
            "proxy": proxy,
            "platform": platform,
            "quality": quality,
            "route": route,
            "is_vod": bool(is_vod_flag),
            "source_url": source_url,
            "headers": dict(headers) if headers else {},
            "ts": time.time(),
        })
    _media_ready.set()


def get_last_media():
    """线程安全读取最近一次播放的媒体信息副本。"""
    with _LAST_MEDIA_LOCK:
        return dict(_LAST_MEDIA_INFO)


def _translate_cfg():
    cfg = _load_config()
    raw = cfg.get("translate") if isinstance(cfg.get("translate"), dict) else {}
    if asr_engine is not None:
        return asr_engine.merge_translate_cfg(raw)
    base = {
        "enabled": False,
        "model": "small.en",
        "device": "auto",
        "translator": "ollama",
        "ollama_url": "http://127.0.0.1:11434",
        "ollama_model": "qwen2.5:7b-instruct",
        "api_base": "",
        "api_key": "",
        "api_model": "gpt-4o-mini",
        "font_size": 28,
        "opacity": 0.85,
        "lower_quality_audio": False,
        "quality_preset": "balanced",
        "display_mode": "bilingual",
        "glossary_enabled": True,
        "glossary": {},
        "auto_export_srt": False,
        "win_x": None,
        "win_y": None,
        "win_w": None,
    }
    base.update({k: v for k, v in raw.items() if v is not None})
    return base


def _save_translate_cfg(tcfg):
    cfg = _load_config()
    cfg["translate"] = dict(tcfg)
    CFG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def _ui_cfg():
    cfg = _load_config()
    raw = cfg.get("ui") if isinstance(cfg.get("ui"), dict) else {}
    base = {
        "minimize_to_tray": False,
        "hotkey_enabled": False,
        "clipboard_hint": True,
        "danmaku_enabled": False,
    }
    base.update({k: v for k, v in raw.items() if v is not None})
    return base


def _save_ui_cfg(ucfg):
    cfg = _load_config()
    cfg["ui"] = dict(ucfg)
    CFG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_log(line):
    try:
        with _log_lock:
            with LOG_FILE.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
    except OSError:
        pass


_URL_RE = re.compile(r"https?://[^\s'\"<>]+")
_SECRET_RE = re.compile(r"(?i)\b(sessdata|bili_jct|dedeuserid|wssecret\d*|wsse|anti_code|token)=([^&\s;]+)")


def sanitize(text):
    """日志脱敏：抹掉直链的签名参数与 cookie 值，避免日志泄露可播放地址。"""
    def _url(m):
        u = m.group(0)
        parts = urllib.parse.urlsplit(u)
        q = "?<redacted>" if parts.query else ""
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")) if not q else \
            f"{parts.scheme}://{parts.netloc}{parts.path}?<redacted>"
    try:
        text = _URL_RE.sub(_url, text)
        text = _SECRET_RE.sub(r"\1=<redacted>", text)
    except Exception:
        pass
    return text


def log(msg, to_stdout=None):
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {sanitize(msg)}"
    _write_log(line)
    _log_queue.put(line)
    if (to_stdout is None and _print_to_stdout) or to_stdout:
        print(line, flush=True)


def drain_log():
    """CLI 模式：把队列里积压的日志刷到 stdout。"""
    while True:
        try:
            print(_log_queue.get_nowait(), flush=True)
        except queue.Empty:
            return


# ---------------------------------------------------------------------------
# 平台识别
# ---------------------------------------------------------------------------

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
    if win_tray is not None and (any(c.isspace() for c in url) or not url.startswith(("http://", "https://"))):
        extracted = win_tray.extract_supported_url(url)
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

    if "douyin.com" not in host:
        return url

    if host.startswith("live.douyin.com"):
        m = re.match(r"/+([0-9A-Za-z_]+)", p.path)
        return f"https://live.douyin.com/{m.group(1)}" if m else url

    if host.startswith("v.douyin.com"):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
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
        if douyin_mod is not None and hasattr(douyin_mod, "is_profile_or_collection"):
            if douyin_mod.is_profile_or_collection(url):
                return True
        return ("/video/" in path or "/share/video/" in path
                or "modal_id" in url)
    return False


def needs_proxy(url):
    host = (urllib.parse.urlparse(url).netloc or "").lower()
    return any(d in host for d in NEED_PROXY_DOMAINS)


# ---------------------------------------------------------------------------
# 本机环境探测 + 智能画质（结合硬件与实测带宽）
# ---------------------------------------------------------------------------

ENV_FILE = BASE / "env.json"
ENV_TTL = 6 * 3600          # 6 小时内复用上次探测结果
_ENV_CACHE = {"t": 0.0, "data": None}

# 没有码率信息时，按分辨率估算所需码率（kbps）
RES_KBPS = {2160: 20000, 1440: 12000, 1080: 6000, 720: 2800, 480: 1200, 360: 700}

HARDWARE_PS = (
    "$c=Get-CimInstance Win32_Processor|Select-Object -First 1 Name,NumberOfCores,"
    "NumberOfLogicalProcessors;"
    "$m=Get-CimInstance Win32_ComputerSystem|Select-Object TotalPhysicalMemory;"
    "$g=Get-CimInstance Win32_VideoController|Sort-Object AdapterRAM -Descending|"
    "Select-Object -First 1 Name,AdapterRAM;"
    "$s=Get-CimInstance Win32_VideoController|Where-Object {$_.CurrentHorizontalResolution}"
    "|Select-Object -First 1 CurrentHorizontalResolution,CurrentVerticalResolution,"
    "CurrentRefreshRate;"
    "[pscustomobject]@{cpu=$c.Name;cores=$c.NumberOfCores;"
    "threads=$c.NumberOfLogicalProcessors;"
    "mem_gb=[math]::Round($m.TotalPhysicalMemory/1GB,1);gpu=$g.Name;"
    "vram_gb=[math]::Round($g.AdapterRAM/1GB,1);width=$s.CurrentHorizontalResolution;"
    "height=$s.CurrentVerticalResolution;hz=$s.CurrentRefreshRate}"
)

SPEED_URLS = [
    ("清华镜像", "https://mirrors.tuna.tsinghua.edu.cn/anaconda/pkgs/main/win-64/repodata.json"),
    ("B站CDN", "https://upos-sz-mirrorcos.bilivideo.com/"),
    ("Cloudflare", "https://speed.cloudflare.com/__down?bytes=20000000"),
]


def _ps_json(script):
    try:
        p = subprocess.run(["powershell", "-NoProfile", "-Command",
                            script + " | ConvertTo-Json -Compress -Depth 3"],
                           capture_output=True, timeout=30, creationflags=NO_WINDOW)
        txt = p.stdout.decode("utf-8", "replace").strip()
        if not txt:
            return None
        v = json.loads(txt)
        return (v[0] if v else None) if isinstance(v, list) else v
    except Exception:
        return None


def measure_speed(budget=5.0):
    """实测下载带宽（Mbps）：直连、绕开系统代理，多源取最快。"""
    best = None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for name, url in SPEED_URLS:
        try:
            t0 = time.time()
            got = 0
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with opener.open(req, timeout=8) as resp:
                while time.time() - t0 < budget and got < 24 * 1024 * 1024:
                    chunk = resp.read(262144)
                    if not chunk:
                        break
                    got += len(chunk)
            dt = max(time.time() - t0, 0.001)
            if got < 262144:
                continue
            mbps = got * 8 / dt / 1024 / 1024
            if best is None or mbps > best["mbps"]:
                best = {"source": name, "mbps": round(mbps, 1)}
            if mbps >= 40:
                break
        except Exception:
            continue
    return best


def _limits_from(hw, speed):
    """由硬件与带宽推出：最高可用分辨率、可承受码率（留 40% 余量）。"""
    cores = hw.get("cores") or 0
    mem = hw.get("mem_gb") or 0
    scr_h = hw.get("height") or 1080
    max_h = 2160 if scr_h >= 2160 else (1440 if scr_h >= 1440 else 1080)
    if cores and cores <= 2:
        max_h = min(max_h, 1080)
    if mem and mem < 8:
        max_h = min(max_h, 1080)
    mbps = (speed or {}).get("mbps")
    return {"max_height": max_h,
            "capacity_kbps": round(mbps * 1000 * 0.6) if mbps else None,
            "measured_mbps": mbps}


def probe_env(force=False, with_speed=True):
    """探测硬件 + 带宽，缓存到 env.json（6 小时）。返回 dict。"""
    now = time.time()
    if not force and _ENV_CACHE["data"] and now - _ENV_CACHE["t"] < ENV_TTL:
        return _ENV_CACHE["data"]
    if not force and ENV_FILE.exists():
        try:
            d = json.loads(ENV_FILE.read_text(encoding="utf-8"))
            if d and now - float(d.get("_ts", 0)) < ENV_TTL:
                _ENV_CACHE.update(t=float(d.get("_ts", now)), data=d)
                return d
        except Exception:
            pass
    log("探测本机硬件与网络带宽（约 5~10 秒）…")
    hw = _ps_json(HARDWARE_PS) or {}
    speed = measure_speed() if with_speed else None
    data = {"_ts": now, "hardware": hw, "speed": speed}
    data["limits"] = _limits_from(hw, speed)
    try:
        ENV_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                            encoding="utf-8")
    except Exception:
        pass
    _ENV_CACHE.update(t=now, data=data)
    return data


def env_summary(env=None):
    env = env or probe_env()
    hw = env.get("hardware") or {}
    lim = env.get("limits") or {}
    sp = env.get("speed") or {}
    return {
        "cpu": f"{hw.get('cpu') or '未知'}（{hw.get('cores') or '?'}核"
               f"{hw.get('threads') or '?'}线程）",
        "mem_gb": hw.get("mem_gb"),
        "gpu": f"{hw.get('gpu') or '未知'}（显存 {hw.get('vram_gb') or '?'}G）",
        "screen": f"{hw.get('width')}x{hw.get('height')} @{hw.get('hz')}Hz",
        "bandwidth_mbps": sp.get("mbps"),
        "bandwidth_src": sp.get("source"),
        "max_height": lim.get("max_height"),
        "capacity_kbps": lim.get("capacity_kbps"),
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
    env = probe_env()
    lim = env.get("limits") or {}
    platform = detect_platform(url)
    mbps = lim.get("measured_mbps")

    if is_vod(url):
        hs = []
        try:
            if platform == "douyin" and douyin_mod is not None:
                # 抖音走浏览器接口，顺带能拿到真实档位；yt-dlp 那条路要 cookie，别白试
                info = douyin_mod.fetch(url)
                hs = sorted({min(i["width"], i["height"]) for i in info["items"]
                             if i.get("width") and i.get("height")}, reverse=True)
            else:
                info = _ytdlp_info(url, proxy)
                hs = sorted({int(f["height"]) for f in (info.get("formats") or [])
                             if f.get("height") and f.get("vcodec") not in (None, "none")},
                            reverse=True)
        except Exception as exc:
            log(f"点播档位探测失败：{exc}")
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
                if cap and RES_KBPS.get(h, 6000) > cap:
                    continue
                return f"{h}P", f"带宽 {mbps}Mbps、上限 {max_h}P → 选 {h}P"
            return f"{hs[-1]}P", "带宽偏低，已退到最低档"
        return "best", "信息不足，用自适应 best"

    if platform == "huya":
        try:
            quals, _ = huya.list_qualities(url)
            # HDR 档需要 HEVC 编码参数，当前签名路径（codec=264）取不到，
            # 智能选档时排除，避免选到播不了的档。
            cands = [(q["name"], (q.get("bitrate") or 0) or 8000) for q in quals
                     if "HDR" not in (q.get("name") or "").upper()]
            pick = _pick_by_kbps(cands, lim)
            if pick:
                name, kbps = pick
                return name, f"带宽 {mbps}Mbps → 选 {name}（约 {kbps}kbps）"
        except Exception as exc:
            log(f"虎牙码率探测失败：{exc}")
        return "best", "取不到码率表，用原画/最高档"

    return "best", "该平台没有码率信息，用自适应 best"


def platform_name(platform):
    return {
        "huya": "虎牙", "douyu": "斗鱼", "bilibili": "B站",
        "douyin": "抖音", "kuaishou": "快手", "twitch": "Twitch",
        "youtube": "YouTube", "other": "其他",
    }.get(platform, platform)


# ---------------------------------------------------------------------------
# 画质列表
# ---------------------------------------------------------------------------

def _cookie_cfg():
    return (_load_config().get("cookies") or {})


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
        headers={"User-Agent": UA, "Referer": "https://www.bilibili.com/",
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
    log("yt-dlp 读取视频信息 …")
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=240,
                          creationflags=NO_WINDOW)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        hint = _cookie_error_hint(err)
        if hint:
            log(hint)
        raise RuntimeError(f"yt-dlp 解析失败：{err[-600:]}")
    return json.loads(proc.stdout)


def list_qualities(url, proxy=None):
    """返回 (qualities, meta)。

    qualities: [{"name", "label"}]，name 用于播放参数，label 用于显示。
    首个元素固定为 best（自动）。"""
    url = normalize_url(url)
    platform = detect_platform(url)
    log(f"取画质：{url}")
    best = {"name": "best", "label": "自动（best）"}
    smart = {"name": "smart", "label": "智能（按本机带宽/硬件自动选）"}

    if is_vod(url):
        # 抖音视频用浏览器抓接口（不需要 cookie），支持主页/合集解析最新一条与常驻预热池
        if platform == "douyin" and douyin_mod is not None:
            try:
                if hasattr(douyin_mod, "is_profile_or_collection") and douyin_mod.is_profile_or_collection(url):
                    latest = douyin_mod.resolve_latest_video(url)
                    log(f"已从抖音主页/合集解析最新视频：{latest}")
                    url = latest
                items, meta = douyin_mod.qualities(url)
                meta["resolved_url"] = url
                return items, meta
            except Exception as exc:
                log(f"抖音直取失败（{exc}），改走 yt-dlp。")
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
        quals, info = huya.list_qualities(url)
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
    log(f"streamlink 取画质：{' '.join(cmd[:4])} …")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45,
                              creationflags=NO_WINDOW)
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
        if live_radar is not None:
            label = live_radar.friendly_quality_label(platform, n)
        else:
            label = dy_labels.get(n, n) if platform == "douyin" else n
        items.append({"name": n, "label": label})
    # 让 worst 也可见，但放到最后
    worst_lbl = live_radar.friendly_quality_label(platform, "worst") if live_radar is not None else "worst（最低）"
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


# ---------------------------------------------------------------------------
# 播放
# ---------------------------------------------------------------------------

def _play_huya(url, quality_name, proxy, on_done=None):
    """旧方案验证过的调用方式：签名取流 + ffmpeg 换封装喂 PotPlayer stdin。"""
    if proxy:
        log("提示：虎牙为国内平台，已忽略代理，走直连。")
    try:
        stream, info, quality = huya.resolve_url(url, quality_name)
    except huya.OfflineError:
        raise
    except Exception as exc:
        # 取流失败时逐档降级（HDR/特殊档常常取不到），保证「点了就能看」。
        log(f"画质「{quality_name}」取流失败（{exc}），尝试自动降级…")
        try:
            quals, _ = huya.list_qualities(url)
        except Exception:
            raise exc
        ordered = sorted(quals, key=lambda q: (q.get("bitrate") or 8000),
                         reverse=True)
        stream = None
        for q in ordered:
            if q["name"] == quality_name:
                continue
            try:
                stream, info, quality = huya.resolve_url(url, q["name"])
                log(f"已自动降级到「{q['name']}」。")
                break
            except Exception:
                continue
        if stream is None:
            raise exc
    flv_url = stream["url"]
    _set_last_media(
        stream_url=flv_url,
        proxy=None,
        platform="huya",
        quality=stream["quality"],
        route="huya-ffmpeg-pipe",
        is_vod_flag=False,
        source_url=url,
        headers={"User-Agent": UA, "Referer": url},
    )
    log(f"虎牙线路 {stream['cdn']}，画质 {stream['quality']}，开始取流…")

    def _run():
        cmd = [
            FFMPEG, "-hide_banner", "-loglevel", "warning",
            "-rw_timeout", "20000000",
            "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "3",
            "-fflags", "+genpts",
            "-user_agent", UA, "-referer", url,
            "-i", flv_url,
            "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
            "-muxdelay", "0.2", "-muxpreload", "0.2",
            "-f", "mpegts", "-mpegts_flags", "+resend_headers", "pipe:1",
        ]
        transport = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL,
                                     creationflags=NO_WINDOW)
        player = subprocess.Popen([POTPLAYER, "-"], stdin=transport.stdout,
                                  cwd=str(Path(POTPLAYER).parent),
                                  creationflags=NO_WINDOW)
        transport.stdout.close()
        log(f"已拉起 PotPlayer（pid={player.pid}），经标准输入播放（只换封装不转码）。")
        player.wait()
        if transport.poll() is None:
            transport.terminate()
            try:
                transport.wait(timeout=8)
            except subprocess.TimeoutExpired:
                transport.kill()
        log("播放结束。")
        if on_done:
            on_done()
        _play_done.set()

    threading.Thread(target=_run, daemon=True).start()
    return "huya-ffmpeg-pipe"


def _play_streamlink(url, quality_name, proxy, on_done=None, on_error=None):
    cmd = [sys.executable, "-m", "streamlink", url, quality_name,
           "--player", POTPLAYER,
           "--stream-segment-threads", "4", "--ringbuffer-size", "32M",
           "--retry-open", "3", "--retry-streams", "2"]
    cmd += _streamlink_common(proxy, url)
    if proxy:
        log(f"走代理 {proxy}。")
    log(f"streamlink 启动：{' '.join(cmd[0:4])} {quality_name} …")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace",
                            creationflags=NO_WINDOW)
    _set_last_media(
        stream_url="",
        proxy=proxy,
        platform=detect_platform(url),
        quality=quality_name,
        route="streamlink-player",
        is_vod_flag=False,
        source_url=url,
    )
    log(f"streamlink pid={proc.pid}，播放期间保持存活。")
    err_tail = []

    def _drain_out():
        try:
            for line in proc.stdout:
                s = line.strip()
                if s:
                    err_tail.append(s)
                    del err_tail[:-12]
        except Exception:
            pass

    threading.Thread(target=_drain_out, daemon=True).start()

    # 后台监控退出
    def _watch():
        proc.wait()
        rc = proc.returncode
        log(f"streamlink 退出（code={rc}）。")
        if rc not in (0, None):
            detail = "\n".join(err_tail[-5:])
            if detail:
                log(f"streamlink 错误输出：{detail[-400:]}")
            if on_error:
                msg = f"streamlink 异常退出（exit code={rc}）。"
                if detail:
                    msg += f"\n\n{detail[-400:]}"
                on_error(msg)
        if on_done:
            on_done()
        _play_done.set()
    threading.Thread(target=_watch, daemon=True).start()
    return "streamlink-player"


def _ytdlp_format(height):
    """选流格式：在管道可播的编码里取最高码率。

    mpegts 能吃 H.264 和 HEVC，唯独 AV1 会被写成私有流播不了，所以
    统一排除 av01 —— 这样大会员的「1080P 高码率 / 4K HDR」HEVC 档也能被选中，
    而不是被 H.264 优先规则挡在 2.6Mbps 的普通 1080P 上。
    音轨优先 AAC（杜比 ec-3 在管道里兼容性差）。
    """
    hv = f"[height<={height}]" if height else ""
    return (f"bv*[vcodec!^=av01]{hv}+ba[acodec^=mp4a]/"
            f"bv*[vcodec!^=av01]{hv}+ba/"
            f"b[vcodec!^=av01]{hv}")


# ---------------------------------------------------------------------------
# 点播：缓存到本地文件播放（进度条可拖、可续播）
#
# 管道（ffmpeg → stdin）永远不可寻址，进度条拖不动；PotPlayer 的命令行
# /seek 与 IPC 消息实测都无效。唯一可靠做法是让它打开一个真实文件。
# ---------------------------------------------------------------------------

CACHE_DIR = BASE / "cache"

# ---------------------------------------------------------------------------
# 本地流代理：把需要 UA/Referer 的直链包一层 http://127.0.0.1:PORT/p?u=…
# PotPlayer 直接播这个地址即可 —— 它自己会发 Range 请求，所以进度条能拖，
# 也不用先下载完整文件（抖音长视频动辄几个 G）。
# ---------------------------------------------------------------------------

_PROXY_SRV = {"srv": None, "port": 0}
_PROXY_LOCK = threading.Lock()
# 上游请求要绕开系统代理（FlClash 等），否则 127.0.0.1 的请求也会被转发出去卡住
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class _StreamProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):  # noqa: N802
        qs = urllib.parse.urlparse(self.path).query
        target = (urllib.parse.parse_qs(qs).get("u") or [""])[0]
        if not target:
            self.send_error(400, "missing u")
            return
        headers = {"User-Agent": UA, "Referer": "https://www.douyin.com/",
                   "Accept": "*/*"}
        rng = self.headers.get("Range")
        if rng:
            headers["Range"] = rng
        try:
            req = urllib.request.Request(target, headers=headers)
            resp = _NO_PROXY_OPENER.open(req, timeout=30)
        except urllib.error.HTTPError as exc:
            try:
                self.send_response(exc.code)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
            except Exception:
                pass
            return
        except Exception:
            try:
                self.send_error(502, "upstream")
            except Exception:
                pass
            return

        try:
            self.send_response(getattr(resp, "status", 200))
            for h in ("Content-Type", "Content-Length", "Content-Range"):
                v = resp.headers.get(h)
                if v:
                    self.send_header(h, v)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Connection", "close")
            self.end_headers()
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except Exception:
            pass
        finally:
            try:
                resp.close()
            except Exception:
                pass

    def log_message(self, *args):  # 静音，避免刷屏
        pass


def _stream_proxy_base():
    """启动（幂等）本地代理，返回 http://127.0.0.1:PORT。"""
    with _PROXY_LOCK:
        srv = _PROXY_SRV.get("srv")
        if srv is None:
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0),
                                                  _StreamProxyHandler)
            srv.daemon_threads = True
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            _PROXY_SRV["srv"] = srv
            _PROXY_SRV["port"] = srv.server_address[1]
            log(f"本地流代理已启动：http://127.0.0.1:{_PROXY_SRV['port']}")
        return f"http://127.0.0.1:{_PROXY_SRV['port']}"


def _proxied(url):
    return _stream_proxy_base() + "/p?" + urllib.parse.urlencode({"u": url})


def _cache_file(url, quality_name):
    key = hashlib.md5(f"{url}|{quality_name}".encode("utf-8")).hexdigest()[:12]
    plat = detect_platform(url) or "vod"
    tag = re.sub(r"[^0-9A-Za-z]+", "", quality_name or "best") or "best"
    return CACHE_DIR / f"{plat}_{tag}_{key}.mp4"


def _pot_ini_path():
    """PotPlayer 的 ini：优先程序目录，其次 %APPDATA%。"""
    if POTPLAYER:
        d = Path(POTPLAYER).parent
        for name in ("PotPlayerMini64.ini", "PotPlayerMini.ini"):
            p = d / name
            if p.exists():
                return p
    d = Path(os.environ.get("APPDATA", "")) / "PotPlayerMini64"
    for name in ("PotPlayerMini64.ini", "PotPlayerMini.ini"):
        p = d / name
        if p.exists():
            return p
    return None


def _pot_positions():
    """读 PotPlayer ini 的 [RememberFiles] 段，返回 {文件路径: 毫秒}。

    PotPlayer 记住播放位置的数据长这样（每行一条）：
        3=267290=E:\\夸克下载\\F-C.mp4
    第一段是序号，第二段是毫秒数，第三段是完整路径（路径里可能有 =）。
    """
    out = {}
    ini = _pot_ini_path()
    if not ini:
        return out
    try:
        raw = ini.read_bytes()
    except OSError:
        return out
    text = None
    for enc in ("utf-16", "utf-8", "mbcs"):
        try:
            text = raw.decode(enc)
            break
        except Exception:
            continue
    if not text:
        return out
    section = None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            section = s[1:-1].strip().lower()
            continue
        if section != "rememberfiles" or not s:
            continue
        parts = s.split("=", 2)
        if len(parts) != 3:
            continue
        try:
            ms = int(float(parts[1].strip() or 0))
        except ValueError:
            continue
        path = parts[2].strip()
        if path:
            out[path] = ms
    return out


def _pot_saved_ms(path):
    try:
        p = str(path)
        pos = _pot_positions()
        if p in pos:
            return pos[p]
        low = p.lower()
        for k, v in pos.items():
            if k.lower() == low:
                return v
    except Exception:
        pass
    return 0


def _fmt_ms(ms):
    s = max(0, int(ms // 1000))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def _download_vod(url, quality_name, proxy=None, dest=None, stall_timeout=45.0):
    """用 yt-dlp 合并下载到本地缓存文件，返回 Path（内置 45 秒无输出看门狗）。"""
    dest = dest or _cache_file(url, quality_name or "best")
    height = None
    m = re.match(r"(\d+)[pP]", quality_name or "")
    if m:
        height = int(m.group(1))
    total = None
    try:
        info = _ytdlp_info(url, proxy)
        total = info.get("duration")
    except Exception:
        pass
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-u", "-m", "yt_dlp", "--no-warnings", "--newline",
           "-S", "tbr", "-f", _ytdlp_format(height),
           "-o", str(dest), url]
    cmd += _ytdlp_cookie_args()
    if proxy:
        cmd += ["--proxy", proxy]
    log(f"缓存到本地：{dest.name}（下载完成后进度条可自由拖动）")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace",
                            creationflags=NO_WINDOW)
    last_out = [time.monotonic()]
    stalled = [False]
    done_ev = threading.Event()

    def _watchdog():
        lim = max(5.0, float(stall_timeout))
        while not done_ev.wait(timeout=1.0):
            if proc.poll() is not None:
                return
            if time.monotonic() - last_out[0] >= lim:
                stalled[0] = True
                log(f"点播下载超过 {int(lim)} 秒无进度输出，看门狗已自动中止。")
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                return

    threading.Thread(target=_watchdog, name="LivePot-VOD-Watchdog", daemon=True).start()
    last = -10.0
    tail = []
    try:
        for line in proc.stdout:
            last_out[0] = time.monotonic()
            line = line.rstrip()
            if line.startswith("PICKED:"):
                log(f"实际选流：{line[7:].strip()}")
                continue
            if line.startswith("[download]"):
                m = re.search(r"(\d+(?:\.\d+)?)%", line)
                if m:
                    pct = float(m.group(1))
                    if pct - last >= 10:
                        last = pct
                        log(f"下载中 {pct:.0f}%")
                continue
            if line:
                tail.append(line)
                del tail[:-40]
        rc = proc.wait()
    finally:
        done_ev.set()
    if stalled[0]:
        raise TimeoutError(f"点播下载超过 {int(stall_timeout)} 秒无输出，已中止（可重试或改用边下边播）。")
    if rc != 0 or not dest.exists() or dest.stat().st_size < 1024:
        err = "\n".join(tail)[-600:]
        hint = _cookie_error_hint(err)
        if hint:
            log(hint)
        raise RuntimeError(f"下载失败（code={rc}）：{err}")
    size_mb = dest.stat().st_size / 1048576
    log(f"缓存完成：{dest.name}（{size_mb:.1f} MB"
        + (f"，时长约 {_fmt_ms(total * 1000)}" if total else "") + "）")
    return dest


def _play_vod_cache(url, quality_name, proxy=None, on_done=None, force=False, on_error=None):
    """点播缓存模式：先落盘，再用 PotPlayer 打开文件（可拖可续播）。"""

    def _run():
        try:
            dest = _download_vod(url, quality_name, proxy)
        except Exception as exc:
            log(f"缓存模式失败：{exc}")
            if force:
                if on_error:
                    on_error(f"点播缓存失败：{exc}")
                if on_done:
                    on_done()
                _play_done.set()
                return
            log("改用管道直接播放（起播快，但不能拖动进度条）。")
            try:
                _play_ytdlp(url, proxy, on_done, quality_name)
            except Exception as exc2:
                log(f"管道播放也失败：{exc2}")
                if on_error:
                    on_error(f"点播缓存与管道播放均失败：\n缓存：{exc}\n管道：{exc2}")
                if on_done:
                    on_done()
                _play_done.set()
            return

        saved = _pot_saved_ms(dest)
        if saved > 5000:
            log(f"PotPlayer 记着上次看到 {_fmt_ms(saved)}，打开后会接着播。")
        # Phase 2：勾选「点播自动导出同名双语 .srt」时，播前生成同名 .srt 让 PotPlayer 自动挂载并时间轴对齐
        try:
            tcfg = _translate_cfg()
            if tcfg.get("auto_export_srt") and asr_engine is not None and FFMPEG:
                srt_target = dest.with_suffix(".srt")
                if not srt_target.exists():
                    log(f"正在生成同名双语字幕：{srt_target.name}（生成后 PotPlayer 拖动进度条 100% 同步）…")
                    res = asr_engine.export_bilingual_srt(
                        str(dest),
                        str(srt_target),
                        cfg=tcfg,
                        ffmpeg_path=FFMPEG,
                        mode=tcfg.get("display_mode", "bilingual"),
                        log_fn=log,
                    )
                    log(f"同名双语字幕已就绪：{srt_target.name}（{res.get('count', 0)} 条，ASR {res.get('asr_sec', 0):.1f}s + 翻译 {res.get('trans_sec', 0):.1f}s）")
                else:
                    log(f"复用已有同名双语字幕：{srt_target.name}")
        except Exception as exc:
            log(f"自动导出双语字幕失败（不影响播放）：{exc}")
        _set_last_media(
            stream_url=str(dest),
            proxy=None,
            platform=detect_platform(url),
            quality=quality_name,
            route="vod-cache-file",
            is_vod_flag=True,
            source_url=url,
        )
        log(f"打开本地文件播放：{dest.name}（可直接拖动进度条）")
        player = subprocess.Popen([POTPLAYER, str(dest)],
                                  cwd=str(Path(POTPLAYER).parent),
                                  creationflags=NO_WINDOW)
        player.wait()
        pos = _pot_saved_ms(dest)
        if pos > 5000:
            log(f"看到 {_fmt_ms(pos)}，已记录，下次同档重播会继续。")
            update_history_position(url, quality_name, pos)
        log("播放结束。")
        if on_done:
            on_done()
        _play_done.set()

    threading.Thread(target=_run, daemon=True).start()
    return "vod-cache-file"


def _download_douyin(play_url, dest, duration_ms=0):
    """用 ffmpeg 把抖音直链下载到本地文件（抖音 CDN 校验 UA/Referer，ffmpeg 代持）。"""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.stem + ".part" + dest.suffix)
    if tmp.exists():
        try:
            tmp.unlink()
        except OSError:
            pass
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin",
           "-rw_timeout", "20000000",
           "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
           "-user_agent", UA, "-referer", "https://www.douyin.com/",
           "-i", play_url, "-c", "copy", "-movflags", "+faststart",
           "-progress", "pipe:1", "-y", str(tmp)]
    log("开始缓存抖音视频 …")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, creationflags=NO_WINDOW)
    total = float(duration_ms) / 1000.0 if duration_ms else 0.0
    if total <= 1 or total > 3600:  # 抖音的 duration 字段单位不稳定，离谱值就只显示已缓存时长
        total = 0.0
    step = 20
    last = -step
    try:
        for line in proc.stdout:
            line = line.strip()
            if not line.startswith("out_time="):
                continue
            t = line.split("=", 1)[1]
            try:
                h, m, s = t.split(":")
                sec = int(h) * 3600 + int(m) * 60 + float(s)
            except ValueError:
                continue
            pct = (sec / total * 100) if total else 0
            if pct - last >= step:
                last = pct
                log(f"缓存中 {pct:.0f}%（已 {_fmt_ms(sec * 1000)}"
                    + (f" / {_fmt_ms(total * 1000)}" if total else "") + "）")
        proc.wait(timeout=600)
    except Exception:
        if proc.poll() is None:
            proc.terminate()
        raise
    err = ""
    try:
        err = (proc.stderr.read() or "").strip()
    except Exception:
        pass
    if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size < 50_000:
        raise RuntimeError(f"下载失败（code={proc.returncode}）：{err[-400:]}")
    if dest.exists():
        try:
            dest.unlink()
        except OSError:
            pass
    tmp.replace(dest)
    size_mb = dest.stat().st_size / 1024 / 1024
    log(f"缓存完成：{dest.name}（{size_mb:.1f} MB）")
    return dest


def _play_douyin(url, quality_name, proxy=None, on_done=None, on_error=None):
    """抖音视频：浏览器抓直链 → 本地流代理 → PotPlayer（可拖进度条、不用等下载）。"""

    def _run():
        try:
            target_url = url
            if hasattr(douyin_mod, "is_profile_or_collection") and douyin_mod.is_profile_or_collection(target_url):
                target_url = douyin_mod.resolve_latest_video(target_url)
                log(f"已从抖音主页/合集解析最新视频：{target_url}")
            play_url, meta, label = douyin_mod.resolve(target_url, quality_name or "best")
            log(f"抖音视频：{meta.get('title') or '(无标题)'}｜{meta.get('author') or ''}"
                f"｜选中 {label}")
        except Exception as exc:
            log(f"抖音解析失败：{exc}")
            if on_error:
                on_error(f"抖音视频解析失败：{exc}")
            if on_done:
                on_done()
            _play_done.set()
            return

        try:
            local = _proxied(play_url)
        except Exception as exc:
            log(f"本地流代理启动失败：{exc}，改为直接播放直链。")
            local = play_url
        _set_last_media(
            stream_url=local,
            proxy=None,
            platform="douyin",
            quality=label or quality_name or "best",
            route="douyin-proxy",
            is_vod_flag=True,
            source_url=url,
        )
        log("交给 PotPlayer 播放（本地代理转发，进度条可拖动）")
        started = time.time()
        player = subprocess.Popen([POTPLAYER, local],
                                  cwd=str(Path(POTPLAYER).parent),
                                  creationflags=NO_WINDOW)
        player.wait()
        if time.time() - started < 5:
            log("PotPlayer 很快就退出了：直链可能已过期，重新点一次播放即可（每次都会重新取链）。")
        log("播放结束。")
        if on_done:
            on_done()
        _play_done.set()

    threading.Thread(target=_run, daemon=True).start()
    return "douyin-proxy"


def _play_ytdlp(url, proxy, on_done=None, quality_name=None):
    """yt-dlp 取直链。DASH（音视频分离）时用 ffmpeg 合成 mpegts 管道喂 PotPlayer。"""
    height = None
    m = re.match(r"(\d+)[pP]", quality_name or "")
    if m:
        height = int(m.group(1))
    cmd = [sys.executable, "-m", "yt_dlp", "-g", "--no-warnings",
           "-S", "tbr",
           "--print", "PICKED:%(format_id)s %(height)sp %(vcodec)s %(tbr)skbps",
           "-f", _ytdlp_format(height), url]
    cmd += _ytdlp_cookie_args()
    if proxy:
        cmd += ["--proxy", proxy]
    log("yt-dlp 取直链 …")
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=240,
                          creationflags=NO_WINDOW)
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        hint = _cookie_error_hint(err)
        if hint:
            log(hint)
        raise RuntimeError(f"yt-dlp 失败：{err[-600:]}")
    for line in (proc.stdout or "").splitlines():
        if line.startswith("PICKED:"):
            log(f"实际选流：{line[7:].strip()}")
    urls = [l.strip() for l in proc.stdout.splitlines() if l.strip().startswith("http")]
    if not urls:
        raise RuntimeError("yt-dlp 未返回直链。")

    if len(urls) >= 2:
        v_url, a_url = urls[0], urls[1]
        origin = "{0.scheme}://{0.netloc}/".format(urllib.parse.urlparse(url))
        _set_last_media(
            stream_url=a_url,
            proxy=proxy,
            platform=detect_platform(url),
            quality=quality_name or "best",
            route="ytdlp-ffmpeg-mux",
            is_vod_flag=is_vod(url),
            source_url=url,
            headers={"User-Agent": UA, "Referer": origin},
        )
        log("音视频分离，用 ffmpeg 合成后经标准输入播放（只换封装不转码）。")

        def _run():
            cmd2 = [FFMPEG, "-hide_banner", "-loglevel", "warning",
                    "-rw_timeout", "20000000",
                    "-reconnect", "1", "-reconnect_streamed", "1",
                    "-reconnect_delay_max", "5", "-fflags", "+genpts",
                    "-user_agent", UA, "-referer", origin, "-re", "-i", v_url,
                    "-user_agent", UA, "-referer", origin, "-re", "-i", a_url,
                    "-map", "0:v:0", "-map", "1:a:0?", "-c", "copy",
                    "-f", "mpegts", "-mpegts_flags", "+resend_headers", "pipe:1"]
            transport = subprocess.Popen(cmd2, stdin=subprocess.DEVNULL,
                                         stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL,
                                         creationflags=NO_WINDOW)
            player = subprocess.Popen([POTPLAYER, "-"], stdin=transport.stdout,
                                      cwd=str(Path(POTPLAYER).parent),
                                      creationflags=NO_WINDOW)
            transport.stdout.close()
            log(f"已拉起 PotPlayer（pid={player.pid}），经标准输入播放。")
            player.wait()
            if transport.poll() is None:
                transport.terminate()
                try:
                    transport.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    transport.kill()
            log("播放结束。")
            if on_done:
                on_done()
            _play_done.set()

        threading.Thread(target=_run, daemon=True).start()
        return "ytdlp-ffmpeg-mux"

    direct = urls[0]
    _set_last_media(
        stream_url=direct,
        proxy=proxy,
        platform=detect_platform(url),
        quality=quality_name or "best",
        route="ytdlp-direct",
        is_vod_flag=is_vod(url),
        source_url=url,
    )
    log("取到直链，交给 PotPlayer 播放。")
    player = subprocess.Popen([POTPLAYER, direct], cwd=str(Path(POTPLAYER).parent),
                              creationflags=NO_WINDOW)

    def _watch():
        player.wait()
        _play_done.set()

    threading.Thread(target=_watch, daemon=True).start()
    return "ytdlp-direct"


def play(url, quality_name, proxy=None, on_done=None, on_error=None):
    """按优先级尝试播放，返回最终使用的路线字符串。失败抛异常。"""
    if not POTPLAYER:
        raise RuntimeError("未找到 PotPlayer，请确认安装路径或写入 config.json。")
    url = normalize_url(url)
    platform = detect_platform(url)
    _play_done.clear()
    _media_ready.clear()

    if quality_name in ("smart", "智能"):
        quality_name, why = pick_smart(url, proxy)
        log(f"智能选档：{why}")

    def _finish_play(route):
        try:
            pos_ms = 0
            if is_vod(url) and route == "vod-cache-file":
                pos_ms = _pot_saved_ms(_cache_file(url, quality_name or "best"))
            record_history(
                url=url,
                quality=quality_name or "best",
                platform=platform,
                route=route,
                proxy=bool(proxy),
                position_ms=pos_ms,
            )
        except Exception:
            pass
        return route

    if is_vod(url):
        if platform == "douyin" and douyin_mod is not None:
            try:
                return _finish_play(_play_douyin(url, quality_name, proxy, on_done, on_error=on_error))
            except Exception as exc:
                log(f"抖音直取失败（{exc}），改走 yt-dlp。")
        mode = str(_load_config().get("vod_mode") or "cache").lower()
        if mode == "cache":
            return _finish_play(_play_vod_cache(url, quality_name, proxy, on_done, on_error=on_error))
        try:
            return _finish_play(_play_ytdlp(url, proxy, on_done, quality_name))
        except Exception as exc:
            log(f"yt-dlp 直链失败：{exc}，改用 streamlink 重试。")
            return _finish_play(_play_streamlink(url, quality_name, proxy, on_done, on_error=on_error))

    if platform == "huya":
        try:
            return _finish_play(_play_huya(url, quality_name, proxy, on_done))
        except huya.OfflineError:
            raise
        except Exception as exc:
            log(f"虎牙旧方案失败：{exc}，改用 streamlink 重试。")
            try:
                return _finish_play(_play_streamlink(url, quality_name, proxy, on_done, on_error=on_error))
            except Exception as exc2:
                log(f"streamlink 失败：{exc2}，改用 yt-dlp 兜底。")
                return _finish_play(_play_ytdlp(url, proxy, on_done, quality_name))
    else:
        try:
            return _finish_play(_play_streamlink(url, quality_name, proxy, on_done, on_error=on_error))
        except Exception as exc:
            log(f"streamlink 失败：{exc}，改用 yt-dlp 兜底。")
            return _finish_play(_play_ytdlp(url, proxy, on_done, quality_name))


def resolve_caption_source(media_info=None, tcfg=None):
    """按平台策略解析独立第二路音频流地址（复用既有取流/代理逻辑，不动主播放链路）。

    - 抖音（直播/视频）：必须走本地流代理 _proxied()
    - 虎牙：签名直链有时效，起翻译前重新 resolve 一次
    - streamlink 路线（B站/抖音/Twitch/YouTube 直播）：通过 streamlink --json 取直链与请求头
    - 点播缓存 / yt-dlp：直接复用本地文件或音轨直链，并标记 realtime=True
    """
    info = dict(media_info) if media_info else get_last_media()
    if not info:
        raise RuntimeError("尚未获取到播放地址。")
    tcfg = tcfg or _translate_cfg()
    lower_q = bool(tcfg.get("lower_quality_audio"))
    platform = info.get("platform") or ""
    route = info.get("route") or ""
    source_url = info.get("source_url") or ""
    stream_url = info.get("stream_url") or ""
    proxy = info.get("proxy")
    quality = info.get("quality") or "best"
    headers = dict(info.get("headers") or {})
    is_vod_flag = bool(info.get("is_vod"))

    if platform == "huya" and source_url and not is_vod_flag:
        q_target = quality
        if lower_q:
            try:
                quals, _ = huya.list_qualities(source_url)
                valid = [q for q in quals if "hdr" not in (q.get("name") or "").lower()]
                if valid:
                    valid.sort(key=lambda q: q.get("bitrate") or 999999)
                    q_target = valid[0]["name"]
            except Exception:
                pass
        stream, _hi, _q = huya.resolve_url(source_url, q_target)
        return {
            "stream_url": stream["url"],
            "proxy": None,
            "headers": {"User-Agent": UA, "Referer": source_url},
            "realtime": False,
        }

    if route == "douyin-proxy":
        u = stream_url
        if u and "127.0.0.1" not in u and "localhost" not in u:
            u = _proxied(u)
        return {
            "stream_url": u,
            "proxy": None,
            "headers": {},
            "realtime": True,
        }

    if route == "vod-cache-file":
        return {
            "stream_url": stream_url,
            "proxy": None,
            "headers": {},
            "realtime": True,
        }

    if route == "streamlink-player" and source_url:
        q_target = "worst" if lower_q else (quality or "best")
        cmd = ([sys.executable, "-m", "streamlink", "--json"]
               + _streamlink_common(proxy, source_url) + [source_url])
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45,
                              creationflags=NO_WINDOW)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()[-300:]
            raise RuntimeError(f"streamlink 取字幕流失败：{err}")
        data = json.loads(proc.stdout)
        streams = data.get("streams") or {}
        if not streams:
            raise RuntimeError("streamlink 未返回可用直播流。")
        chosen = streams.get(q_target) or streams.get("best") or next(iter(streams.values()))
        direct = chosen.get("url") or ""
        if not direct:
            raise RuntimeError("streamlink 流对象中缺少 url。")
        s_headers = dict(chosen.get("headers") or {})
        use_proxy = proxy if needs_proxy(source_url) else None
        if platform == "douyin":
            direct = _proxied(direct)
            s_headers = {}
            use_proxy = None
        return {
            "stream_url": direct,
            "proxy": use_proxy,
            "headers": s_headers,
            "realtime": False,
        }

    if platform == "douyin" and stream_url and "127.0.0.1" not in stream_url:
        stream_url = _proxied(stream_url)
        proxy = None
        headers = {}

    return {
        "stream_url": stream_url,
        "proxy": proxy,
        "headers": headers,
        "realtime": is_vod_flag,
    }


def start_live_caption(on_caption=None, on_status=None, tcfg=None,
                       wait_timeout=180.0, stop_flag=None, srt_out=None,
                       subtitle_mode=None):
    """等待 _media_ready 就绪后启动 asr_engine 字幕流水线，返回 CaptionController 或 None。"""
    if asr_engine is None:
        msg = "未安装 faster-whisper，请执行：pip install faster-whisper（播放照常进行）"
        log(msg)
        if on_status:
            on_status(msg)
        return None
    if not FFMPEG:
        msg = "未找到 ffmpeg，无法开启实时翻译（播放照常进行）"
        log(msg)
        if on_status:
            on_status(msg)
        return None

    deadline = time.monotonic() + float(wait_timeout)
    while not _media_ready.is_set():
        if _play_done.is_set() or (stop_flag and stop_flag.is_set()):
            return None
        if time.monotonic() > deadline:
            log("等待播放地址超时，未启动实时字幕。")
            if on_status:
                on_status("等待播放地址超时")
            return None
        _media_ready.wait(timeout=0.3)

    if _play_done.is_set() or (stop_flag and stop_flag.is_set()):
        return None

    media = get_last_media()
    if not media:
        return None

    tcfg = dict(tcfg or _translate_cfg())
    mode = subtitle_mode or tcfg.get("display_mode") or "bilingual"

    def _resolve():
        return resolve_caption_source(media, tcfg)

    return asr_engine.start_caption(
        url=media.get("stream_url") or media.get("source_url") or "",
        proxy=media.get("proxy"),
        cfg=tcfg,
        on_caption=on_caption,
        on_status=on_status,
        log_fn=log,
        resolve_fn=_resolve,
        realtime=bool(media.get("is_vod")),
        headers=media.get("headers") or {},
        ffmpeg_path=FFMPEG,
        srt_out=srt_out,
        subtitle_mode=mode,
    )


def export_srt_for_url(url, quality_name="best", srt_out=None, proxy=None,
                       tcfg=None, mode=None, on_progress=None):
    """为点播链接或本地视频生成时间轴对齐的双语 .srt 文件，返回统计字典。"""
    if asr_engine is None:
        raise RuntimeError("未安装 faster-whisper，请执行：pip install faster-whisper")
    if not FFMPEG:
        raise RuntimeError("未找到 ffmpeg，无法提取音频导出字幕。")
    tcfg = dict(tcfg or _translate_cfg())
    mode = mode or tcfg.get("display_mode") or "bilingual"

    p_local = Path(str(url))
    if p_local.is_file():
        media_src = str(p_local)
        dest_srt = Path(srt_out) if srt_out else p_local.with_suffix(".srt")
        return asr_engine.export_bilingual_srt(
            media_src, str(dest_srt), cfg=tcfg, ffmpeg_path=FFMPEG,
            mode=mode, log_fn=log, on_progress=on_progress,
        )

    url = normalize_url(url)
    platform = detect_platform(url)
    if not is_vod(url):
        raise RuntimeError("离线导出时间轴对齐 .srt 仅适用于点播视频或本地视频；直播请配合 --translate --srt-out 边播边录。")

    if platform == "douyin" and douyin_mod is not None:
        play_url, meta, _label = douyin_mod.resolve(url, quality_name or "best")
        media_src = _proxied(play_url)
        vid = douyin_mod.video_id(url) or hashlib.md5(url.encode("utf-8")).hexdigest()[:10]
        dest_srt = Path(srt_out) if srt_out else (CACHE_DIR / f"douyin_{vid}.srt")
        dest_srt.parent.mkdir(parents=True, exist_ok=True)
        return asr_engine.export_bilingual_srt(
            media_src, str(dest_srt), cfg=tcfg, ffmpeg_path=FFMPEG,
            proxy=None, mode=mode, log_fn=log, on_progress=on_progress,
        )

    # B站 / YouTube 等点播：优先复用 cache 里的视频文件，否则先下载再导出同名 .srt
    if quality_name in ("smart", "智能"):
        quality_name, _why = pick_smart(url, proxy)
    dest_vid = _cache_file(url, quality_name or "best")
    if not dest_vid.exists() or dest_vid.stat().st_size < 1024:
        dest_vid = _download_vod(url, quality_name or "best", proxy=proxy, dest=dest_vid)
    dest_srt = Path(srt_out) if srt_out else dest_vid.with_suffix(".srt")
    dest_srt.parent.mkdir(parents=True, exist_ok=True)
    return asr_engine.export_bilingual_srt(
        str(dest_vid), str(dest_srt), cfg=tcfg, ffmpeg_path=FFMPEG,
        proxy=None, mode=mode, log_fn=log, on_progress=on_progress,
    )


# ---------------------------------------------------------------------------
# 收藏
# ---------------------------------------------------------------------------

def load_favorites():
    if FAV_FILE.exists():
        try:
            data = json.loads(FAV_FILE.read_text(encoding="utf-8"))
            return data.get("favorites", [])
        except Exception:
            return []
    return []


def save_favorites(items):
    FAV_FILE.write_text(json.dumps({"favorites": items}, ensure_ascii=False, indent=2),
                        encoding="utf-8")


# ---------------------------------------------------------------------------
# 播放历史（最近 30 条，按 url+quality 去重，支持回填点播续播位置）
# ---------------------------------------------------------------------------

_HISTORY_LOCK = threading.Lock()


def load_history():
    with _HISTORY_LOCK:
        if HISTORY_FILE.exists():
            try:
                data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
                items = data.get("history", data) if isinstance(data, dict) else data
                return list(items) if isinstance(items, list) else []
            except Exception:
                return []
        return []


def save_history(items):
    with _HISTORY_LOCK:
        clipped = list(items)[:HISTORY_LIMIT]
        HISTORY_FILE.write_text(
            json.dumps({"history": clipped}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )


def record_history(url, quality="best", platform="", route="", proxy=False,
                   title="", author="", position_ms=0):
    """记录一条成功播放的历史：按 (url, quality) 去重并置顶，最多保留 HISTORY_LIMIT 条。"""
    url = normalize_url(url)
    if not url:
        return []
    platform = platform or detect_platform(url)
    items = load_history()
    prev_title, prev_author, prev_pos = "", "", 0
    kept = []
    for it in items:
        if it.get("url") == url and (it.get("quality") or "best") == (quality or "best"):
            prev_title = prev_title or it.get("title", "")
            prev_author = prev_author or it.get("author", "")
            prev_pos = max(prev_pos, int(it.get("position_ms") or 0))
            continue
        kept.append(it)
    entry = {
        "title": title or prev_title,
        "author": author or prev_author,
        "url": url,
        "platform": platform,
        "quality": quality or "best",
        "route": route or "",
        "proxy": bool(proxy),
        "ts": time.time(),
        "position_ms": int(position_ms or prev_pos or 0),
    }
    kept.insert(0, entry)
    save_history(kept)
    return kept[:HISTORY_LIMIT]


def update_history_position(url, quality, position_ms):
    if not position_ms or position_ms <= 0:
        return
    url = normalize_url(url)
    items = load_history()
    changed = False
    for it in items:
        if it.get("url") == url and (it.get("quality") or "best") == (quality or "best"):
            it["position_ms"] = int(position_ms)
            changed = True
            break
    if changed:
        save_history(items)


# ---------------------------------------------------------------------------
# 桌面快捷方式
# ---------------------------------------------------------------------------

def _sanitize(name):
    return re.sub(r'[\\/:*?"<>|]', "_", name).strip()


def quality_display_name(q):
    if q in ("best", "自动", "auto"):
        return "自动画质"
    if q in ("smart", "智能"):
        return "智能画质"
    return q


def desktop_dir():
    import ctypes
    buf = ctypes.create_unicode_buffer(1024)
    ctypes.windll.shell32.SHGetFolderPathW(None, 0, None, 0, buf)
    return buf.value or str(Path.home() / "Desktop")


def create_shortcut(anchor_name, url, quality, proxy=False):
    """在桌面生成「看<主播名>-<画质名>.lnk」。重名返回 None，否则返回 lnk 路径。"""
    disp = quality_display_name(quality)
    lnk_name = f"看{anchor_name}-{disp}.lnk"
    desktop = Path(desktop_dir())
    target = desktop / lnk_name
    if target.exists():
        return None  # 已存在，提示改名，绝不覆盖

    args = f'-X utf8 "{BASE / "LiveToPotPlayer.pyw"}" --url "{url}" --quality "{quality}"'
    if proxy:
        args += " --proxy"

    ps = (
        f'$sh = New-Object -ComObject WScript.Shell; '
        f'$s = $sh.CreateShortcut("{target}"); '
        f'$s.TargetPath = "{PYTHONW}"; '
        f'$s.Arguments = \'{args}\'; '
        f'$s.WorkingDirectory = "{BASE}"; '
        f'$s.IconLocation = "{POTPLAYER},0"; '
        f'$s.Save()'
    )
    r = subprocess.run(["powershell.exe", "-NoProfile", "-Command", ps],
                       capture_output=True, text=True, timeout=30,
                       creationflags=NO_WINDOW)
    if r.returncode != 0 or not target.exists():
        raise RuntimeError(f"生成快捷方式失败：{(r.stderr or '')[-300:]}")
    log(f"已生成快捷方式：{target}")
    return str(target)


# ---------------------------------------------------------------------------
# 诊断报告（可直接贴 issue，全部脱敏）
# ---------------------------------------------------------------------------

def _mod_version(dist_name, module=None, attr="__version__"):
    try:
        from importlib.metadata import version as _v
        return _v(dist_name)
    except Exception:
        pass
    try:
        import importlib
        return getattr(importlib.import_module(module or dist_name), attr, "?")
    except Exception:
        return "未安装"


def build_diagnostic_report(env=None, summary=None):
    import platform

    env = env or probe_env()
    summary = summary or env_summary(env)
    rows = [
        f"# {APP_NAME} 诊断报告",
        "",
        f"- 版本：{VERSION}",
        f"- 系统：{platform.platform()}  ({platform.machine()})",
        f"- Python：{platform.python_version()}  可执行文件：{sys.executable}",
        f"- PotPlayer：{POTPLAYER or '未找到'}",
        f"- ffmpeg：{FFMPEG or '未找到'}",
        f"- ffprobe：{FFPROBE or '未找到'}",
        f"- streamlink：{_mod_version('streamlink')}",
        f"- yt-dlp：{_mod_version('yt-dlp', 'yt_dlp.version')}",
        f"- qrcode：{_mod_version('qrcode')}",
        "",
        "## 本机环境",
    ]
    for k, v in summary.items():
        rows.append(f"- {k}: {v}")
    rows += [
        "",
        f"## 建议画质上限",
        f"- 最高分辨率：{summary.get('max_height')}P",
        f"- 可承受码率：{summary.get('capacity_kbps')} kbps",
        "",
        "## B 站登录",
        f"- {bili_login_check().get('msg')}",
        "",
        "<sub>本报告不含 Cookie 原文与带签名的播放地址，可直接粘贴到 issue。</sub>",
    ]
    return sanitize("\n".join(rows))


def resolve_bili_part_url(url, part_num):
    """把 B 站多 P 视频或番剧链接解析到第 part_num 集（1-indexed），返回 (part_url, label, all_parts)。"""
    if live_radar is None:
        return url, "", []
    parts = live_radar.fetch_bili_parts(url, cookie_header=_bili_cookie_header())
    if not parts:
        return url, "", []
    idx = max(1, int(part_num or 1))
    chosen = next((p for p in parts if int(p.get("page") or 0) == idx), None)
    if chosen is None:
        chosen = parts[min(len(parts) - 1, idx - 1)]
    return chosen.get("url") or url, chosen.get("label") or "", parts


def clean_cache(keep_meta=True):
    """清理 cache\\ 下的缓存视频与字幕文件（默认保留 argos_ready.json 与 pid 文件）。"""
    deleted = 0
    freed_bytes = 0
    if not CACHE_DIR.exists():
        return {"deleted": 0, "freed_bytes": 0, "freed_mb": 0.0}
    keep_names = {"argos_ready.json", "livepot_gui.pid"} if keep_meta else set()
    for p in list(CACHE_DIR.iterdir()):
        if not p.is_file() or p.name in keep_names:
            continue
        try:
            sz = p.stat().st_size
            p.unlink()
            deleted += 1
            freed_bytes += sz
        except OSError:
            pass
    return {"deleted": deleted, "freed_bytes": freed_bytes, "freed_mb": round(freed_bytes / 1048576.0, 2)}


def run_doctor():
    """全项健康体检（PotPlayer/ffmpeg/依赖/Playwright+Edge/B站登录/Whisper/Argos/代理/缓存）。"""
    rows = []

    def _add(name, ok, detail):
        mark = "✅" if ok is True else ("⚠️" if ok is None else "❌")
        rows.append({"name": name, "ok": ok, "mark": mark, "detail": detail})

    _add("PotPlayer", bool(POTPLAYER), POTPLAYER or "未找到（请在 config.json 指定）")
    _add("ffmpeg", bool(FFMPEG), FFMPEG or "未找到")
    _add("ffprobe", bool(FFPROBE), FFPROBE or "未找到")

    for dist, mod, label in (
        ("streamlink", "streamlink", "streamlink"),
        ("yt-dlp", "yt_dlp.version", "yt-dlp"),
        ("playwright", "playwright", "playwright"),
        ("faster-whisper", "faster_whisper", "faster-whisper"),
        ("ctranslate2", "ctranslate2", "ctranslate2"),
        ("numpy", "numpy", "numpy"),
    ):
        v = _mod_version(dist, mod)
        _add(label, v != "未安装", v)

    # Edge / Chrome 探测（供 douyin.py 复用）
    edge_cands = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    ]
    browser_found = next((str(p) for p in edge_cands if p.is_file()), "")
    _add("本机 Edge/Chrome", bool(browser_found), browser_found or "未在默认目录找到（抖音视频解析依赖）")

    # B站 Cookie 登录态
    try:
        ck = bili_login_check()
        _add("B站登录态", bool(ck.get("ok")), ck.get("msg") or "未登录")
    except Exception as exc:
        _add("B站登录态", None, f"检测异常：{exc}")

    # Argos 离线翻译模型缓存状态
    argos_cache = CACHE_DIR / "argos_ready.json"
    argos_ok = False
    argos_detail = "未初始化（首次开启翻译自动准备，或点「测试后端」）"
    if argos_cache.is_file():
        try:
            d = json.loads(argos_cache.read_text(encoding="utf-8"))
            if d.get("installed") and Path(d.get("model_dir", "")).is_dir():
                argos_ok = True
                argos_detail = f"已就绪（离线零联网直载：{Path(d.get('package_dir', '')).name}）"
        except Exception:
            pass
    _add("Argos 离线英译中", True if argos_ok else None, argos_detail)

    # 本地代理端口 127.0.0.1:7890
    proxy_up = False
    try:
        with socket.create_connection(("127.0.0.1", 7890), timeout=0.6):
            proxy_up = True
    except Exception:
        pass
    _add("本地代理 127.0.0.1:7890", True if proxy_up else None, "在线（海外平台可用）" if proxy_up else "未开启（国内平台不受影响）")

    # 缓存目录统计
    c_files, c_bytes = 0, 0
    if CACHE_DIR.exists():
        for p in CACHE_DIR.iterdir():
            if p.is_file():
                c_files += 1
                try:
                    c_bytes += p.stat().st_size
                except OSError:
                    pass
    _add("缓存目录 (cache\\)", True, f"{c_files} 个文件，共 {c_bytes / 1048576.0:.1f} MB")

    lines = [f"# {APP_NAME} v{VERSION} 健康体检报告", ""]
    for r in rows:
        lines.append(f"- {r['mark']} **{r['name']}**：{r['detail']}")
    return {"rows": rows, "report": sanitize("\n".join(lines))}


# ---------------------------------------------------------------------------
# 命令行模式
# ---------------------------------------------------------------------------

def cli_main():
    global _print_to_stdout
    _print_to_stdout = True
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = argparse.ArgumentParser(description=f"{APP_NAME} — 直播间 / 视频 一键 PotPlayer")
    parser.add_argument("--url", help="直播间或视频链接")
    parser.add_argument("--quality", default="best", help="画质名（默认 best/自动）")
    parser.add_argument("--proxy", action="store_true", help="走代理 127.0.0.1:7890")
    parser.add_argument("--diagnose", action="store_true",
                        help="打印本机硬件/带宽报告并退出")
    parser.add_argument("--doctor", action="store_true",
                        help="一次性体检 PotPlayer/ffmpeg/依赖/Edge/Cookie/ASR/Argos/代理/缓存 状态")
    parser.add_argument("--clean-cache", action="store_true",
                        help="清理 cache\\ 下的缓存视频与字幕文件（保留翻译就绪缓存）")
    parser.add_argument("--part", type=int,
                        help="B站多P视频或番剧选集号（从 1 开始）")
    parser.add_argument("--out", help="配合 --diagnose，把报告（已脱敏）写到文件")
    parser.add_argument("--check-login", action="store_true",
                        help="验证 B 站 Cookie 登录状态与大会员权限")
    parser.add_argument("--vod-mode", choices=["cache", "pipe"],
                        help="点播播放方式：cache=先下载到本地（可拖进度条、可续播）；"
                             "pipe=边下边播（起播快、不能拖）")
    parser.add_argument("--translate", action="store_true",
                        help="开启实时英译中字幕（独立置顶字幕窗）")
    parser.add_argument("--danmaku", action="store_true",
                        help="开启直播弹幕置顶浮窗（支持 B站 / 抖音直播）")
    parser.add_argument("--srt-out",
                        help="导出双语 .srt 字幕路径（点播可单独导出时间轴对齐 .srt；配合 --translate 时直播边播边录）")
    parser.add_argument("--subtitle-mode", choices=["bilingual", "zh", "en"],
                        help="字幕显示/导出模式：bilingual=双语 / zh=仅中文 / en=仅英文")
    parser.add_argument("--translate-preset", choices=["fast", "balanced", "accurate"],
                        help="翻译质量档位：fast=极速 / balanced=均衡 / accurate=高精度")
    parser.add_argument("--force-new", action="store_true",
                        help="跳过单实例检查，强制启动新 GUI 窗口（调试用）")
    args = parser.parse_args()

    if getattr(args, "vod_mode", None):
        cfg = _load_config()
        cfg["vod_mode"] = args.vod_mode
        try:
            CFG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                                encoding="utf-8")
            print(f"点播模式已设为 {args.vod_mode}（写入 config.json）", flush=True)
        except OSError as exc:
            print(f"写 config.json 失败：{exc}", flush=True)

    if getattr(args, "check_login", False):
        r = bili_login_check()
        print(r["msg"], flush=True)
        sys.exit(0 if r.get("ok") else 3)

    if getattr(args, "clean_cache", False):
        r = clean_cache(keep_meta=True)
        print(f"缓存清理完成：删除 {r['deleted']} 个文件，释放 {r['freed_mb']:.2f} MB。", flush=True)
        if not args.url and not args.diagnose and not getattr(args, "doctor", False):
            return

    if getattr(args, "doctor", False):
        doc = run_doctor()
        print(doc["report"], flush=True)
        if args.out:
            try:
                Path(args.out).expanduser().write_text(doc["report"], encoding="utf-8")
                print(f"\n体检报告已写入：{args.out}", flush=True)
            except OSError as exc:
                print(f"写体检报告失败：{exc}", flush=True)
        return

    if args.diagnose:
        env = probe_env(force=True)
        s = env_summary(env)
        report = build_diagnostic_report(env, s)
        print(report, flush=True)
        if args.out:
            try:
                Path(args.out).expanduser().write_text(report, encoding="utf-8")
                print(f"\n报告已写入：{args.out}", flush=True)
            except OSError as exc:
                print(f"写报告失败：{exc}", flush=True)
        return

    if not args.url:
        print("未提供 --url，打开图形窗口…", flush=True)
        _print_to_stdout = False
        run_gui(force_new=bool(getattr(args, "force_new", False)))
        return

    proxy = DEFAULT_PROXY if args.proxy else None
    if getattr(args, "part", None) and detect_platform(normalize_url(args.url)) == "bilibili":
        p_url, p_lbl, p_all = resolve_bili_part_url(normalize_url(args.url), args.part)
        if p_lbl:
            log(f"B站选集（共 {len(p_all)} 集）：选中 {p_lbl}")
            args.url = p_url

    # 纯离线点播导出双语 .srt 模式（传了 --srt-out 且未同时传 --translate）
    if getattr(args, "srt_out", None) and not getattr(args, "translate", False):
        tcfg = _translate_cfg()
        if getattr(args, "subtitle_mode", None):
            tcfg["display_mode"] = args.subtitle_mode
        if getattr(args, "translate_preset", None):
            tcfg["quality_preset"] = args.translate_preset
        try:
            res = export_srt_for_url(
                args.url,
                quality_name=args.quality,
                srt_out=args.srt_out,
                proxy=proxy,
                tcfg=tcfg,
                mode=tcfg.get("display_mode", "bilingual"),
            )
            log(f"双语字幕导出完成：{res['srt_path']}（{res['count']} 条，时长 {res['duration_sec']:.1f}s，"
                f"ASR {res['asr_sec']:.2f}s + 翻译 {res['trans_sec']:.2f}s，后端={res['backend']}，设备={res['device']}）")
            return
        except Exception as exc:
            log(f"导出字幕失败：{exc}")
            sys.exit(1)

    platform = detect_platform(args.url)
    log(f"命令行播放：平台={platform_name(platform)}，画质={args.quality}，"
        f"代理={'开' if proxy else '关'}")
    if needs_proxy(args.url) and not args.proxy:
        log("提示：该平台为海外平台，建议加 --proxy 走代理。")

    try:
        route = play(args.url, args.quality, proxy)
        log(f"已用路线：{route}。播放结束后进程自动退出。")
    except huya.OfflineError as exc:
        log(f"未开播：{exc}")
        sys.exit(2)
    except Exception as exc:
        log(f"播放失败：{exc}")
        sys.exit(1)

    # 播放由后台线程/子进程承载；命令行阻塞直到播放结束（用户关闭播放器），Ctrl+C 可中断。
    dm_cli_ctrl = None
    if getattr(args, "danmaku", False):
        if danmaku_mod is None:
            log("未加载 danmaku 模块，跳过弹幕。")
        elif not getattr(args, "translate", False):
            # 仅开启弹幕模式：主线程承载 DanmakuOverlay 独立右侧弹幕窗
            dm_holder = {"ctrl": None, "stop": threading.Event()}

            def _cli_stop_dm():
                dm_holder["stop"].set()
                c = dm_holder.get("ctrl")
                dm_holder["ctrl"] = None
                if c is not None:
                    try:
                        c.stop()
                    except Exception:
                        pass

            dm_win = danmaku_mod.DanmakuOverlay(parent=None, on_close=_cli_stop_dm)

            def _on_dm(user, text, _meta):
                dm_win.push(user, text)
                log(f"[弹幕] {user}: {text}")

            dm_holder["ctrl"] = danmaku_mod.start_danmaku(
                normalize_url(args.url),
                on_danmaku=_on_dm,
                on_status=dm_win.set_status,
                log_fn=log,
            )

            def _poll_dm_done():
                if _play_done.is_set() or dm_holder["stop"].is_set():
                    _cli_stop_dm()
                    dm_win.close()
                    return
                dm_win.win.after(300, _poll_dm_done)

            dm_win.win.after(300, _poll_dm_done)
            try:
                dm_win.mainloop()
            except KeyboardInterrupt:
                log("用户中断，退出。")
            finally:
                _cli_stop_dm()
                dm_win.close()
            try:
                while not _play_done.is_set():
                    time.sleep(0.5)
            except KeyboardInterrupt:
                log("用户中断，退出。")
            return
        else:
            # 同时开了 --translate 与 --danmaku：弹幕在 CLI 实时输出日志，字幕窗由下方主循环承载
            dm_cli_ctrl = danmaku_mod.start_danmaku(
                normalize_url(args.url),
                on_danmaku=lambda u, t, _m: log(f"[弹幕] {u}: {t}"),
                on_status=lambda s: log(f"[弹幕状态] {s}"),
                log_fn=log,
            )

    if getattr(args, "translate", False):
        if asr_engine is None:
            log("未安装 faster-whisper，请执行：pip install faster-whisper（播放照常进行）")
        else:
            tcfg = _translate_cfg()
            if getattr(args, "subtitle_mode", None):
                tcfg["display_mode"] = args.subtitle_mode
            if getattr(args, "translate_preset", None):
                tcfg["quality_preset"] = args.translate_preset
            cap_state = {"ctrl": None, "stop": threading.Event()}

            def _cli_stop_caption():
                cap_state["stop"].set()
                ctrl = cap_state.get("ctrl")
                cap_state["ctrl"] = None
                if ctrl is not None:
                    try:
                        ctrl.stop()
                    except Exception:
                        pass

            def _cli_save_win_state(st):
                try:
                    cur = _translate_cfg()
                    cur.update(st)
                    _save_translate_cfg(cur)
                except Exception:
                    pass

            if caption_window is not None:
                win = caption_window.CaptionWindow(
                    parent=None,
                    font_size=tcfg.get("font_size", 28),
                    opacity=tcfg.get("opacity", 0.85),
                    on_close=_cli_stop_caption,
                    display_mode=tcfg.get("display_mode", "bilingual"),
                    x=tcfg.get("win_x"),
                    y=tcfg.get("win_y"),
                    width=tcfg.get("win_w"),
                    on_state_change=_cli_save_win_state,
                )

                def _on_cap(en, zh, meta):
                    win.show(en, zh)
                    log(f"[字幕#{meta['index']}] EN: {en}"
                        + (f" | ZH: {zh}" if zh else "")
                        + f" (ASR {meta['asr_ms']:.0f}ms, 翻译 {meta['trans_ms']:.0f}ms, 总 {meta['total_ms']:.0f}ms)")

                def _boot():
                    ctrl = start_live_caption(
                        on_caption=_on_cap,
                        on_status=win.set_status,
                        tcfg=tcfg,
                        stop_flag=cap_state["stop"],
                        srt_out=getattr(args, "srt_out", None),
                        subtitle_mode=tcfg.get("display_mode", "bilingual"),
                    )
                    if cap_state["stop"].is_set() and ctrl is not None:
                        ctrl.stop()
                    else:
                        cap_state["ctrl"] = ctrl

                threading.Thread(target=_boot, daemon=True).start()

                def _poll_done():
                    if _play_done.is_set() or cap_state["stop"].is_set():
                        _cli_stop_caption()
                        win.close()
                        return
                    win.win.after(300, _poll_done)

                win.win.after(300, _poll_done)
                try:
                    win.mainloop()
                except KeyboardInterrupt:
                    log("用户中断，退出。")
                finally:
                    _cli_stop_caption()
                    if dm_cli_ctrl is not None:
                        try:
                            dm_cli_ctrl.stop()
                        except Exception:
                            pass
                    win.close()
                # 若字幕窗先被关掉，继续等到主播放结束
                try:
                    while not _play_done.is_set():
                        time.sleep(0.5)
                except KeyboardInterrupt:
                    log("用户中断，退出。")
                return
            else:
                def _on_cap_cli(en, zh, meta):
                    log(f"[字幕#{meta['index']}] EN: {en}" + (f" | ZH: {zh}" if zh else ""))

                ctrl = start_live_caption(
                    on_caption=_on_cap_cli,
                    tcfg=tcfg,
                    stop_flag=cap_state["stop"],
                    srt_out=getattr(args, "srt_out", None),
                    subtitle_mode=tcfg.get("display_mode", "bilingual"),
                )
                cap_state["ctrl"] = ctrl
                try:
                    while not _play_done.is_set():
                        time.sleep(0.5)
                except KeyboardInterrupt:
                    log("用户中断，退出。")
                finally:
                    _cli_stop_caption()
                return

    try:
        while not _play_done.is_set():
            time.sleep(0.5)
    except KeyboardInterrupt:
        log("用户中断，退出。")


# ---------------------------------------------------------------------------
# 图形窗口
# ---------------------------------------------------------------------------

def refresh_paths():
    """重新探测三个外部程序（首次配置后调用）。"""
    global POTPLAYER, FFMPEG, FFPROBE, PYTHONW
    POTPLAYER = detect_potplayer()
    FFMPEG = detect_ffmpeg()
    FFPROBE = detect_ffprobe()
    PYTHONW = detect_pythonw()


def first_run_setup():
    """首次运行：缺 PotPlayer / ffmpeg 时引导用户选路径，写进 config.json。"""
    from tkinter import filedialog, messagebox

    cfg = _load_config()
    changed = False
    if not POTPLAYER:
        messagebox.showinfo(
            "首次运行 · 1/2",
            "没有找到 PotPlayer。\n\n点确定后选择 PotPlayerMini64.exe\n"
            "（一般在 C:\\Program Files\\DAUM\\PotPlayer\\ 下）。\n"
            "不确定就先跳过，装好后再点「检测本机配置」。")
        p = filedialog.askopenfilename(
            title="选择 PotPlayerMini64.exe",
            filetypes=[("PotPlayer", "PotPlayer*.exe"), ("可执行文件", "*.exe"), ("所有文件", "*.*")])
        if p:
            cfg["potplayer"] = p
            changed = True
    if not FFMPEG:
        messagebox.showinfo(
            "首次运行 · 2/2",
            "没有找到 ffmpeg。\n\n点确定后选择 ffmpeg.exe；\n"
            "也可以把 ffmpeg.exe 放进本程序的 tools\\ 目录。\n"
            "（ffmpeg 用于直播换封装，缺了虎牙直播无法播放。）")
        p = filedialog.askopenfilename(
            title="选择 ffmpeg.exe",
            filetypes=[("ffmpeg", "ffmpeg.exe"), ("可执行文件", "*.exe"), ("所有文件", "*.*")])
        if p:
            cfg["ffmpeg"] = p
            changed = True
    if changed:
        try:
            CFG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            refresh_paths()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 单实例 / 旧进程检测（消灭旧 pythonw.exe 窗口残留陷阱）
# ---------------------------------------------------------------------------

_GUI_PID_FILE = CACHE_DIR / "livepot_gui.pid"


def _pid_alive(pid):
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0 or pid == os.getpid():
        return False
    if os.name == "nt":
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                return False
            try:
                code = ctypes.c_ulong(0)
                if ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return code.value == STILL_ACTIVE
                return True
            finally:
                ctypes.windll.kernel32.CloseHandle(h)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _find_other_gui_instances():
    """查找已运行的其他 LivePot GUI 进程，返回 [{"pid", "version", "cmd"}]。"""
    found = {}
    my_pid = os.getpid()
    # 1) 读 PID 锁文件
    if _GUI_PID_FILE.exists():
        try:
            info = json.loads(_GUI_PID_FILE.read_text(encoding="utf-8"))
            pid = int(info.get("pid") or 0)
            if pid and pid != my_pid and _pid_alive(pid):
                found[pid] = {
                    "pid": pid,
                    "version": str(info.get("version") or "未知版本"),
                    "cmd": str(info.get("cmd") or "LivePot.pyw"),
                }
        except Exception:
            pass
    # 2) Windows 兜底扫描：找旧版未写 pid 文件的 pythonw.exe/python.exe GUI 进程
    if os.name == "nt":
        try:
            ps = (
                "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe' OR Name='python.exe'\" "
                "| Where-Object { $_.CommandLine -match 'LivePot\\.pyw|LiveToPotPlayer\\.pyw' "
                "-and $_.CommandLine -notmatch '--url|--diagnose|--check-login|--help' } "
                "| ForEach-Object { \"$($_.ProcessId)|$($_.CommandLine)\" }"
            )
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps],
                capture_output=True, text=True, timeout=6,
                creationflags=NO_WINDOW,
            )
            for line in (proc.stdout or "").splitlines():
                if "|" not in line:
                    continue
                p_str, cmdline = line.split("|", 1)
                try:
                    pid = int(p_str.strip())
                except ValueError:
                    continue
                if pid == my_pid or pid in found:
                    continue
                found[pid] = {
                    "pid": pid,
                    "version": "旧版本或未知",
                    "cmd": cmdline.strip()[:120],
                }
        except Exception:
            pass
    return list(found.values())


def _terminate_pid(pid):
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0 or pid == os.getpid():
        return False
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True, timeout=5, creationflags=NO_WINDOW,
            )
            return True
        except Exception:
            return False
    try:
        os.kill(pid, 15)
        return True
    except OSError:
        return False


def _write_gui_pid():
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        _GUI_PID_FILE.write_text(
            json.dumps({
                "pid": os.getpid(),
                "version": VERSION,
                "cmd": " ".join(sys.argv),
                "ts": time.time(),
            }, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass


def _clear_gui_pid():
    try:
        if _GUI_PID_FILE.exists():
            data = json.loads(_GUI_PID_FILE.read_text(encoding="utf-8"))
            if int(data.get("pid") or 0) == os.getpid():
                _GUI_PID_FILE.unlink()
    except Exception:
        pass


def run_gui(force_new=False):
    import tkinter as tk
    from tkinter import ttk, messagebox

    root = tk.Tk()
    root.title(f"{APP_TITLE}  v{VERSION}")
    root.geometry("820x740")
    root.minsize(740, 660)

    # 单实例 / 旧进程检测（避免旧版 pythonw 窗口残留导致改动不生效）
    if not force_new:
        others = _find_other_gui_instances()
        if others:
            desc = "\n".join(f"  - PID={o['pid']}（版本：{o['version']}）" for o in others[:5])
            replace = messagebox.askyesno(
                "检测到已有 LivePot 正在运行",
                f"检测到以下 LivePot 窗口仍在运行：\n{desc}\n\n"
                f"点击「是」将关闭旧进程并继续启动当前版本（v{VERSION}）；\n"
                "点击「否」将切回已有窗口并退出本次启动。",
                parent=root,
            )
            if not replace:
                if win_tray is not None:
                    win_tray.bring_window_to_front("LivePot")
                root.destroy()
                return
            for o in others:
                _terminate_pid(o["pid"])
                log(f"已关闭旧 LivePot 进程（PID={o['pid']}，版本={o['version']}）。")
    _write_gui_pid()
    atexit.register(_clear_gui_pid)

    first_run_setup()

    style = ttk.Style(root)
    try:
        style.theme_use("vista")
    except Exception:
        pass
    for kind in ("TLabel", "TRadiobutton", "TButton", "TEntry", "TCheckbutton"):
        style.configure(kind, font=("Microsoft YaHei UI", 10))

    # 状态提示
    status_var = tk.StringVar(value=f"v{VERSION} · PID={os.getpid()}　PotPlayer：{'已找到' if POTPLAYER else '未找到'}"
                                    f"　ffmpeg：{'已找到' if FFMPEG else '未找到'}")

    # --- 链接输入 ---
    top = ttk.Frame(root, padding=(12, 10))
    top.pack(fill="x")
    ttk.Label(top, text="链接/口令：").pack(side="left")
    url_var = tk.StringVar()
    url_entry = ttk.Entry(top, textvariable=url_var)
    url_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
    paste_btn = ttk.Button(top, text="粘贴")
    paste_btn.pack(side="left", padx=(0, 6))
    proxy_var = tk.BooleanVar(value=False)
    ttk.Checkbutton(top, text="走代理（海外）", variable=proxy_var).pack(side="left", padx=(0, 6))
    fetch_btn = ttk.Button(top, text="获取画质")
    fetch_btn.pack(side="left")

    # --- 登录 Cookie / 本机配置 ---
    opt = ttk.Frame(root, padding=(12, 0, 12, 6))
    opt.pack(fill="x")
    ttk.Label(opt, text="登录 Cookie（B站会员画质）：").pack(side="left")
    _ck = (_load_config().get("cookies") or {})
    _ck_init = "cookies.txt" if _ck.get("file") else (_ck.get("browser") or "不用")
    cookie_var = tk.StringVar(value=_ck_init)
    cookie_box = ttk.Combobox(opt, textvariable=cookie_var, width=12,
                              state="readonly",
                              values=["不用", "cookies.txt", "edge", "chrome",
                                      "firefox", "brave", "opera"])
    cookie_box.pack(side="left", padx=(0, 6))
    ttk.Label(opt, text="（读浏览器已有登录态，不碰密码）",
              foreground="#888", font=("Microsoft YaHei UI", 9)).pack(side="left")
    pick_ck_btn = ttk.Button(opt, text="选 cookies.txt")
    pick_ck_btn.pack(side="left", padx=(8, 0))
    check_login_btn = ttk.Button(opt, text="验证登录")
    check_login_btn.pack(side="left", padx=(6, 0))
    qr_btn = ttk.Button(opt, text="扫码登录")
    qr_btn.pack(side="left", padx=(6, 0))
    ttk.Label(opt, text="点播：").pack(side="left", padx=(10, 0))
    _vm = str(_load_config().get("vod_mode") or "cache")
    vod_var = tk.StringVar(value="先下载（可拖进度条）" if _vm == "cache" else "边下边播（省时间）")
    vod_box = ttk.Combobox(opt, textvariable=vod_var, width=20, state="readonly",
                           values=["先下载（可拖进度条）", "边下边播（省时间）"])
    vod_box.pack(side="left", padx=(0, 6))
    diag_btn = ttk.Button(opt, text="检测本机配置")
    diag_btn.pack(side="right")

    # --- 画质列表（含 B站多P/番剧选集行）---
    qual_frame = ttk.LabelFrame(root, text="画质（默认自动）", padding=8)
    qual_frame.pack(fill="x", padx=12, pady=(0, 8))
    part_row = ttk.Frame(qual_frame)
    part_row.pack(fill="x", pady=(0, 4))
    ttk.Label(part_row, text="选集/分P（B站多P或番剧自动启用）：").pack(side="left")
    part_var = tk.StringVar(value="（单集视频）")
    part_box = ttk.Combobox(part_row, textvariable=part_var, state="disabled")
    part_box.pack(side="left", fill="x", expand=True, padx=(6, 0))
    bili_parts_items = []  # [{"page","part","label","url"}]
    qual_list = tk.Listbox(qual_frame, height=5, selectmode="single",
                           font=("Microsoft YaHei UI", 10))
    qual_list.pack(fill="x")
    quality_items = []  # [{"name","label"}]

    # --- 播放与实时翻译 ---
    play_frame = ttk.Frame(root, padding=(12, 0))
    play_frame.pack(fill="x")
    play_btn = ttk.Button(play_frame, text="▶ 用 PotPlayer 播放", width=20)
    play_btn.pack(side="left", pady=(0, 8))
    _tcfg_init = _translate_cfg()
    translate_var = tk.BooleanVar(value=bool(_tcfg_init.get("enabled", False)))
    translate_chk = ttk.Checkbutton(play_frame, text="实时翻译（英→中）", variable=translate_var)
    translate_chk.pack(side="left", padx=(8, 4), pady=(0, 8))
    danmaku_var = tk.BooleanVar(value=bool(_ui_cfg().get("danmaku_enabled", False)))
    danmaku_chk = ttk.Checkbutton(play_frame, text="直播弹幕", variable=danmaku_var)
    danmaku_chk.pack(side="left", padx=(0, 4), pady=(0, 8))
    translate_cfg_btn = ttk.Button(play_frame, text="翻译设置…")
    translate_cfg_btn.pack(side="left", padx=(0, 4), pady=(0, 8))
    export_srt_btn = ttk.Button(play_frame, text="导出双语SRT")
    export_srt_btn.pack(side="left", padx=(0, 4), pady=(0, 8))
    stop_cap_btn = ttk.Button(play_frame, text="停止字幕")
    stop_cap_btn.pack(side="left", padx=(0, 4), pady=(0, 8))
    unlock_ct_btn = ttk.Button(play_frame, text="解除穿透")
    unlock_ct_btn.pack(side="left", padx=(0, 6), pady=(0, 8))
    info_var = tk.StringVar(value="")
    ttk.Label(play_frame, textvariable=info_var, foreground="#666").pack(side="left", padx=4)

    # --- 收藏 / 播放历史（Notebook 双标签页）---
    nb = ttk.Notebook(root)
    nb.pack(fill="both", expand=True, padx=12, pady=(0, 8))

    fav_frame = ttk.Frame(nb, padding=8)
    nb.add(fav_frame, text="  收藏  ")

    add_row = ttk.Frame(fav_frame)
    add_row.pack(fill="x", pady=(0, 6))
    ttk.Label(add_row, text="主播名：").pack(side="left")
    anchor_var = tk.StringVar()
    ttk.Entry(add_row, textvariable=anchor_var, width=14).pack(side="left", padx=(0, 6))
    ttk.Label(add_row, text="分组：").pack(side="left")
    fav_group_var = tk.StringVar()
    ttk.Entry(add_row, textvariable=fav_group_var, width=9).pack(side="left", padx=(0, 6))
    ttk.Label(add_row, text="首选画质：").pack(side="left")
    fav_qual_var = tk.StringVar(value="best")
    ttk.Entry(add_row, textvariable=fav_qual_var, width=10).pack(side="left", padx=(0, 6))
    add_btn = ttk.Button(add_row, text="加收藏")
    add_btn.pack(side="left", padx=(0, 10))
    ttk.Label(add_row, text="筛选：").pack(side="left")
    fav_filter_var = tk.StringVar()
    ttk.Entry(add_row, textvariable=fav_filter_var, width=14).pack(side="left", fill="x", expand=True)

    fav_list = tk.Listbox(fav_frame, selectmode="single", font=("Microsoft YaHei UI", 10))
    fav_list.pack(fill="both", expand=True, pady=(0, 6))

    fav_btns = ttk.Frame(fav_frame)
    fav_btns.pack(fill="x")
    play_fav_btn = ttk.Button(fav_btns, text="一键播")
    play_fav_btn.pack(side="left")
    radar_btn = ttk.Button(fav_btns, text="检测开播状态")
    radar_btn.pack(side="left", padx=6)
    del_fav_btn = ttk.Button(fav_btns, text="删除收藏")
    del_fav_btn.pack(side="left", padx=(0, 6))
    shortcut_btn = ttk.Button(fav_btns, text="生成桌面快捷方式")
    shortcut_btn.pack(side="left")

    # Tab 2：播放历史
    hist_frame = ttk.Frame(nb, padding=8)
    nb.add(hist_frame, text="  播放历史（最近30条）  ")
    hist_list = tk.Listbox(hist_frame, selectmode="single", font=("Microsoft YaHei UI", 10))
    hist_list.pack(fill="both", expand=True, pady=(0, 6))
    hist_btns = ttk.Frame(hist_frame)
    hist_btns.pack(fill="x")
    hist_play_btn = ttk.Button(hist_btns, text="重播选中")
    hist_play_btn.pack(side="left")
    hist_copy_btn = ttk.Button(hist_btns, text="复制链接")
    hist_copy_btn.pack(side="left", padx=6)
    hist_to_fav_btn = ttk.Button(hist_btns, text="转入收藏")
    hist_to_fav_btn.pack(side="left")
    hist_del_btn = ttk.Button(hist_btns, text="删除此条")
    hist_del_btn.pack(side="left", padx=6)
    hist_clear_btn = ttk.Button(hist_btns, text="清空历史")
    hist_clear_btn.pack(side="right")

    # --- 日志区（带实用工具栏）---
    log_frame = ttk.LabelFrame(root, text="日志", padding=6)
    log_frame.pack(fill="x", padx=12, pady=(0, 6))
    log_bar = ttk.Frame(log_frame)
    log_bar.pack(fill="x", pady=(0, 4))
    log_copy_btn = ttk.Button(log_bar, text="复制全部")
    log_copy_btn.pack(side="left", padx=(0, 4))
    log_open_btn = ttk.Button(log_bar, text="打开 run.log")
    log_open_btn.pack(side="left", padx=(0, 4))
    log_clear_btn = ttk.Button(log_bar, text="清空视图")
    log_clear_btn.pack(side="left", padx=(0, 4))
    open_cache_btn = ttk.Button(log_bar, text="打开缓存目录")
    open_cache_btn.pack(side="left", padx=(0, 4))
    clean_cache_btn = ttk.Button(log_bar, text="清理缓存")
    clean_cache_btn.pack(side="left", padx=(0, 4))
    doctor_btn = ttk.Button(log_bar, text="全项体检")
    doctor_btn.pack(side="left")
    _ucfg_init = _ui_cfg()
    tray_min_var = tk.BooleanVar(value=bool(_ucfg_init.get("minimize_to_tray", False)))
    hotkey_var = tk.BooleanVar(value=bool(_ucfg_init.get("hotkey_enabled", False)))
    hotkey_chk = ttk.Checkbutton(log_bar, text="热键 Ctrl+Alt+P 播剪贴板", variable=hotkey_var)
    hotkey_chk.pack(side="right", padx=(6, 0))
    tray_chk = ttk.Checkbutton(log_bar, text="最小化到托盘", variable=tray_min_var)
    tray_chk.pack(side="right")

    log_text = tk.Text(log_frame, height=7, state="disabled", wrap="word",
                       font=("Consolas", 9))
    log_text.pack(fill="x")

    ttk.Label(root, textvariable=status_var, foreground="#888",
              font=("Microsoft YaHei UI", 9)).pack(anchor="w", padx=12, pady=(0, 4))

    # --- 状态 ---
    favorites = load_favorites()
    filtered_favorites = []
    fav_live_status = {}  # {url: live_radar status dict}
    history_items = load_history()
    last_meta_cache = {"title": "", "author": "", "url": ""}
    last_clip_seen = {"url": ""}
    tray_holder = {"ctrl": None}
    caption_state = {"ctrl": None, "win": None, "stop": threading.Event()}
    danmaku_state = {"ctrl": None, "win": None}

    def _stop_danmaku(silent=False, sync=False):
        ctrl = danmaku_state.get("ctrl")
        win = danmaku_state.get("win")
        danmaku_state["ctrl"] = None
        danmaku_state["win"] = None
        if ctrl is not None:
            if sync:
                try:
                    ctrl.stop()
                except Exception:
                    pass
            else:
                threading.Thread(target=ctrl.stop, daemon=True).start()
        if win is not None:
            try:
                win.close()
            except Exception:
                pass
        if not silent and (ctrl is not None or win is not None):
            log("直播弹幕浮窗已关闭。")

    def _save_danmaku_toggle():
        enabled = bool(danmaku_var.get())
        ucfg = _ui_cfg()
        ucfg["danmaku_enabled"] = enabled
        try:
            _save_ui_cfg(ucfg)
        except Exception:
            pass
        if not enabled:
            _stop_danmaku()
        else:
            log("已开启直播弹幕浮窗（支持 B站 / 抖音直播，右侧半透明停靠，支持点击穿透）。")

    def _start_danmaku_for_gui(url):
        _stop_danmaku(silent=True)
        if danmaku_mod is None:
            log("未加载 danmaku 模块，无法开启弹幕。")
            return
        norm_u = normalize_url(url)
        if is_vod(norm_u):
            log("当前为点播视频，自动跳过直播弹幕浮窗。")
            return
        win = danmaku_mod.DanmakuOverlay(
            parent=root,
            on_close=lambda: _stop_danmaku(silent=False),
        )
        danmaku_state["win"] = win
        ctrl = danmaku_mod.start_danmaku(
            norm_u,
            on_danmaku=lambda user, text, _m: win.push(user, text),
            on_status=win.set_status,
            log_fn=log,
        )
        danmaku_state["ctrl"] = ctrl

    def _stop_caption(silent=False, sync=False):
        caption_state["stop"].set()
        ctrl = caption_state.get("ctrl")
        win = caption_state.get("win")
        caption_state["ctrl"] = None
        caption_state["win"] = None
        if ctrl is not None:
            if sync:
                try:
                    ctrl.stop()
                except Exception:
                    pass
            else:
                threading.Thread(target=ctrl.stop, daemon=True).start()
        if win is not None:
            try:
                win.close()
            except Exception:
                pass
        if not silent and (ctrl is not None or win is not None):
            log("实时翻译字幕已停止。")

    def _save_translate_toggle():
        enabled = bool(translate_var.get())
        tcfg = _translate_cfg()
        tcfg["enabled"] = enabled
        try:
            _save_translate_cfg(tcfg)
        except Exception as exc:
            log(f"写 config.json 失败：{exc}")
        if not enabled:
            _stop_caption()
        else:
            log("已开启实时翻译（英→中）：直播延迟约 3~6 秒，抖音视频约 4~8 秒。")

    def _open_translate_settings():
        tcfg = _translate_cfg()
        dlg = tk.Toplevel(root)
        dlg.title("实时翻译设置（英→中 · Phase 2）")
        dlg.geometry("540x655")
        dlg.resizable(False, False)
        dlg.transient(root)
        dlg.grab_set()

        frm = ttk.Frame(dlg, padding=14)
        frm.pack(fill="both", expand=True)

        row = 0
        def _add_row(label, widget_fn):
            nonlocal row
            ttk.Label(frm, text=label).grid(row=row, column=0, sticky="w", pady=3, padx=(0, 8))
            w = widget_fn(frm)
            w.grid(row=row, column=1, sticky="ew", pady=3)
            row += 1
            return w

        frm.columnconfigure(1, weight=1)

        preset_labels = {
            "fast": "fast（极速低延迟 · tiny.en）",
            "balanced": "balanced（均衡推荐 · small.en）",
            "accurate": "accurate（高精度 · beam=3）",
        }
        cur_preset = str(tcfg.get("quality_preset") or "balanced")
        preset_var = tk.StringVar(value=preset_labels.get(cur_preset, preset_labels["balanced"]))
        preset_box = _add_row("质量档位：", lambda p: ttk.Combobox(
            p, textvariable=preset_var, state="readonly",
            values=list(preset_labels.values())))

        model_var = tk.StringVar(value=str(tcfg.get("model") or "small.en"))
        _add_row("ASR 模型：", lambda p: ttk.Combobox(
            p, textvariable=model_var, state="readonly",
            values=["tiny.en", "base.en", "small.en", "medium.en"]))

        def _on_preset_pick(*_):
            key = preset_var.get().split("（", 1)[0].strip()
            if asr_engine is not None and key in getattr(asr_engine, "QUALITY_PRESETS", {}):
                model_var.set(asr_engine.QUALITY_PRESETS[key]["model"])

        preset_box.bind("<<ComboboxSelected>>", _on_preset_pick)

        mode_labels = {
            "bilingual": "bilingual（双语：上英下中）",
            "zh": "zh（仅中文）",
            "en": "en（仅英文）",
        }
        cur_mode = str(tcfg.get("display_mode") or "bilingual")
        mode_var = tk.StringVar(value=mode_labels.get(cur_mode, mode_labels["bilingual"]))
        _add_row("字幕模式：", lambda p: ttk.Combobox(
            p, textvariable=mode_var, state="readonly",
            values=list(mode_labels.values())))

        device_var = tk.StringVar(value=str(tcfg.get("device") or "auto"))
        _add_row("计算设备：", lambda p: ttk.Combobox(
            p, textvariable=device_var, state="readonly",
            values=["auto", "cpu", "cuda"]))

        backend_var = tk.StringVar(value=str(tcfg.get("translator") or "ollama"))
        _add_row("翻译后端：", lambda p: ttk.Combobox(
            p, textvariable=backend_var, state="readonly",
            values=["ollama", "http", "argos", "none"]))

        ollama_url_var = tk.StringVar(value=str(tcfg.get("ollama_url") or "http://127.0.0.1:11434"))
        _add_row("Ollama 地址：", lambda p: ttk.Entry(p, textvariable=ollama_url_var))

        ollama_model_var = tk.StringVar(value=str(tcfg.get("ollama_model") or "qwen2.5:7b-instruct"))
        _add_row("Ollama 模型：", lambda p: ttk.Entry(p, textvariable=ollama_model_var))

        api_base_var = tk.StringVar(value=str(tcfg.get("api_base") or ""))
        _add_row("API Base：", lambda p: ttk.Entry(p, textvariable=api_base_var))

        api_key_var = tk.StringVar(value=str(tcfg.get("api_key") or ""))
        _add_row("API Key：", lambda p: ttk.Entry(p, textvariable=api_key_var, show="*"))

        api_model_var = tk.StringVar(value=str(tcfg.get("api_model") or "gpt-4o-mini"))
        _add_row("API 模型：", lambda p: ttk.Entry(p, textvariable=api_model_var))

        font_var = tk.IntVar(value=int(tcfg.get("font_size") or 28))
        _add_row("中文字号（px）：", lambda p: ttk.Spinbox(p, from_=14, to=64, textvariable=font_var))

        opacity_var = tk.DoubleVar(value=float(tcfg.get("opacity") or 0.85))
        _add_row("窗体透明度（0.3~1.0）：", lambda p: ttk.Entry(p, textvariable=opacity_var))

        chk_row = ttk.Frame(frm)
        chk_row.grid(row=row, column=0, columnspan=2, sticky="w", pady=(4, 2))
        lower_q_var = tk.BooleanVar(value=bool(tcfg.get("lower_quality_audio", False)))
        ttk.Checkbutton(chk_row, text="翻译时降档拉音频", variable=lower_q_var).pack(side="left", padx=(0, 10))
        auto_srt_var = tk.BooleanVar(value=bool(tcfg.get("auto_export_srt", False)))
        ttk.Checkbutton(chk_row, text="点播缓存自动生成同名双语 .srt", variable=auto_srt_var).pack(side="left", padx=(0, 10))
        glossary_en_var = tk.BooleanVar(value=bool(tcfg.get("glossary_enabled", True)))
        ttk.Checkbutton(chk_row, text="启用术语表", variable=glossary_en_var).pack(side="left")
        row += 1

        ttk.Label(frm, text="自定义术语表（每行 英文=中文，覆盖内置电竞/科技词库）：",
                  font=("Microsoft YaHei UI", 9)).grid(row=row, column=0, columnspan=2, sticky="w", pady=(4, 2))
        row += 1
        gloss_text = tk.Text(frm, height=4, font=("Consolas", 9))
        gloss_text.grid(row=row, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        cur_gloss = tcfg.get("glossary") if isinstance(tcfg.get("glossary"), dict) else {}
        if cur_gloss:
            gloss_text.insert("1.0", "\n".join(f"{k}={v}" for k, v in cur_gloss.items()))
        row += 1

        # 当前生效后端状态行 + 「测试后端」按钮
        status_row = ttk.Frame(frm)
        status_row.grid(row=row, column=0, columnspan=2, sticky="ew", pady=(4, 4))
        active_backend_var = tk.StringVar(value="当前生效后端：检测中…")
        ttk.Label(status_row, textvariable=active_backend_var, foreground="#1E6FD9",
                  font=("Microsoft YaHei UI", 9, "bold")).pack(side="left", fill="x", expand=True)
        test_btn = ttk.Button(status_row, text="测试后端")
        test_btn.pack(side="right")
        row += 1

        ttk.Label(
            frm,
            text="回退顺序：ollama → http(API) → argos(离线) → 仅英文字幕\n"
                 "零改码接入 Ollama：装好 Ollama 并拉取模型后，填好上方地址点「测试后端」即可自动命中。",
            foreground="#777", font=("Microsoft YaHei UI", 9),
        ).grid(row=row, column=0, columnspan=2, sticky="w", pady=(0, 8))
        row += 1

        def _parse_glossary():
            out_g = {}
            for line in gloss_text.get("1.0", "end").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip()
                if k and v:
                    out_g[k] = v
            return out_g

        def _collect_cfg():
            try:
                fpx = max(14, min(64, int(font_var.get())))
            except Exception:
                fpx = 28
            try:
                op = max(0.25, min(1.0, float(opacity_var.get())))
            except Exception:
                op = 0.85
            p_key = preset_var.get().split("（", 1)[0].strip() or "balanced"
            m_key = mode_var.get().split("（", 1)[0].strip() or "bilingual"
            out = _translate_cfg()
            out.update({
                "enabled": bool(translate_var.get()),
                "quality_preset": p_key,
                "display_mode": m_key,
                "model": model_var.get().strip() or "small.en",
                "device": device_var.get().strip() or "auto",
                "translator": backend_var.get().strip() or "ollama",
                "ollama_url": ollama_url_var.get().strip() or "http://127.0.0.1:11434",
                "ollama_model": ollama_model_var.get().strip() or "qwen2.5:7b-instruct",
                "api_base": api_base_var.get().strip(),
                "api_key": api_key_var.get().strip(),
                "api_model": api_model_var.get().strip() or "gpt-4o-mini",
                "font_size": fpx,
                "opacity": round(op, 2),
                "lower_quality_audio": bool(lower_q_var.get()),
                "auto_export_srt": bool(auto_srt_var.get()),
                "glossary_enabled": bool(glossary_en_var.get()),
                "glossary": _parse_glossary(),
            })
            return out

        def _run_backend_test(show_popup=True):
            if asr_engine is None:
                active_backend_var.set("当前生效后端：未安装 faster-whisper/asr_engine")
                if show_popup:
                    messagebox.showwarning("测试后端", "未检测到 asr_engine 依赖。", parent=dlg)
                return
            probe_cfg = _collect_cfg()
            test_btn.config(state="disabled")
            active_backend_var.set("当前生效后端：正在检测…")

            def _worker():
                res = asr_engine.test_translator_backend(probe_cfg, timeout=15.0)
                def _done():
                    if not dlg.winfo_exists():
                        return
                    test_btn.config(state="normal")
                    b = res.get("backend", "none")
                    det = res.get("detail") or ""
                    active_backend_var.set(f"当前生效后端：{b}" + (f"（{det}）" if det else ""))
                    log(f"翻译后端检测：{res.get('msg')}")
                    if show_popup:
                        if res.get("ok"):
                            messagebox.showinfo("翻译后端测试成功", res.get("msg"), parent=dlg)
                        else:
                            messagebox.showwarning("翻译后端测试结果", res.get("msg"), parent=dlg)
                root.after(0, _done)

            threading.Thread(target=_worker, daemon=True).start()

        test_btn.config(command=lambda: _run_backend_test(show_popup=True))
        dlg.after(100, lambda: _run_backend_test(show_popup=False))

        btns = ttk.Frame(frm)
        btns.grid(row=row, column=0, columnspan=2, sticky="e")

        def _save():
            new_cfg = _collect_cfg()
            try:
                _save_translate_cfg(new_cfg)
                log(f"翻译设置已保存：档位={new_cfg['quality_preset']}，模型={new_cfg['model']}，"
                    f"模式={new_cfg['display_mode']}，设备={new_cfg['device']}，后端={new_cfg['translator']}")
                if caption_state.get("win") is not None:
                    caption_state["win"].set_font(new_cfg["font_size"])
                    caption_state["win"].set_opacity(new_cfg["opacity"])
                    if hasattr(caption_state["win"], "set_mode"):
                        caption_state["win"].set_mode(new_cfg["display_mode"])
            except Exception as exc:
                messagebox.showerror("保存失败", str(exc))
                return
            dlg.destroy()

        ttk.Button(btns, text="取消", command=dlg.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(btns, text="保存", command=_save).pack(side="right")

    def _persist_caption_win_state(st):
        try:
            cur = _translate_cfg()
            cur.update(st)
            _save_translate_cfg(cur)
        except Exception:
            pass

    def _unlock_caption_click_through():
        hit = False
        win = caption_state.get("win")
        if win is not None:
            win.toggle_click_through(False)
            hit = True
        dwin = danmaku_state.get("win")
        if dwin is not None:
            dwin.toggle_click_through(False)
            hit = True
        if hit:
            log("已解除字幕窗/弹幕窗点击穿透，可正常拖动或调整字号。")
        else:
            log("当前没有打开的字幕窗或弹幕窗。")

    def _do_export_srt():
        from tkinter import filedialog
        raw = url_var.get().strip()
        if not raw:
            messagebox.showwarning("提示", "请先粘贴点播视频链接（B站 / 抖音 / YouTube）。")
            return
        url = normalize_url(raw)
        if not is_vod(url) and not Path(raw).is_file():
            messagebox.showinfo("提示", "离线导出时间轴对齐的 .srt 仅适用于点播视频或本地视频；直播请勾选「实时翻译」查看实时字幕。")
            return
        srt_path = filedialog.asksaveasfilename(
            title="保存双语字幕 (.srt)",
            defaultextension=".srt",
            initialdir=str(CACHE_DIR if CACHE_DIR.exists() else BASE),
            filetypes=[("SRT 字幕", "*.srt"), ("所有文件", "*.*")],
        )
        if not srt_path:
            return
        proxy = DEFAULT_PROXY if proxy_var.get() else None
        quality = _selected_quality()
        export_srt_btn.config(state="disabled")
        info_var.set("正在导出双语 .srt（提取音频 + ASR + 翻译）…")

        def worker():
            try:
                res = export_srt_for_url(
                    raw if Path(raw).is_file() else url,
                    quality_name=quality,
                    srt_out=srt_path,
                    proxy=proxy,
                    tcfg=_translate_cfg(),
                    on_progress=lambda m: root.after(0, lambda msg=m: info_var.set(msg)),
                )
                msg = (f"双语字幕已导出：\n{res['srt_path']}\n\n"
                       f"共 {res['count']} 条，时长 {res['duration_sec']:.1f}s\n"
                       f"ASR {res['asr_sec']:.2f}s + 翻译 {res['trans_sec']:.2f}s（{res['backend']} / {res['device']}）")
                log(f"导出双语 SRT 成功：{res['srt_path']}（{res['count']} 条）")
                root.after(0, lambda: (export_srt_btn.config(state="normal"), info_var.set("导出双语 SRT 完成"), messagebox.showinfo("导出完成", msg)))
            except Exception as exc:
                log(f"导出双语 SRT 失败：{exc}")
                root.after(0, lambda err=str(exc): (export_srt_btn.config(state="normal"), info_var.set("导出 SRT 失败"), messagebox.showerror("导出失败", err)))

        threading.Thread(target=worker, daemon=True).start()

    def _start_caption_for_gui():
        _stop_caption(silent=True)
        if asr_engine is None:
            msg = "未安装 faster-whisper，请执行：pip install faster-whisper（播放照常）"
            log(msg)
            status_var.set(msg)
            return
        if caption_window is None:
            log("字幕窗口模块不可用。")
            return
        tcfg = _translate_cfg()
        stop_ev = threading.Event()
        caption_state["stop"] = stop_ev
        win = caption_window.CaptionWindow(
            parent=root,
            font_size=tcfg.get("font_size", 28),
            opacity=tcfg.get("opacity", 0.85),
            on_close=lambda: _stop_caption(silent=False),
            display_mode=tcfg.get("display_mode", "bilingual"),
            x=tcfg.get("win_x"),
            y=tcfg.get("win_y"),
            width=tcfg.get("win_w"),
            on_state_change=_persist_caption_win_state,
        )
        caption_state["win"] = win

        def _on_cap(en, zh, meta):
            win.show(en, zh)

        def _boot():
            ctrl = start_live_caption(
                on_caption=_on_cap,
                on_status=win.set_status,
                tcfg=tcfg,
                stop_flag=stop_ev,
                subtitle_mode=tcfg.get("display_mode", "bilingual"),
            )
            if stop_ev.is_set() and ctrl is not None:
                ctrl.stop()
            else:
                caption_state["ctrl"] = ctrl

        threading.Thread(target=_boot, daemon=True).start()

    def _selected_quality():
        sel = qual_list.curselection()
        if sel and 0 <= sel[0] < len(quality_items):
            return quality_items[sel[0]]["name"]
        return "best"

    def _append_log(line):
        log_text.config(state="normal")
        log_text.insert("end", line + "\n")
        log_text.see("end")
        log_text.config(state="disabled")

    def _poll_log():
        try:
            while True:
                _append_log(_log_queue.get_nowait())
        except queue.Empty:
            pass
        root.after(200, _poll_log)

    def _save_cookie(*_):
        cfg = _load_config()
        c = cfg.get("cookies") or {}
        v = cookie_var.get()
        if v == "cookies.txt":
            return  # 由「选 cookies.txt」按钮负责写 file
        c["browser"] = "" if v == "不用" else v
        c.pop("file", None)
        cfg["cookies"] = c
        try:
            CFG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                                encoding="utf-8")
        except Exception as exc:
            log(f"写 config.json 失败：{exc}")
        log(f"Cookie 来源：{v}（只读浏览器本地登录态，不接触账号密码）")

    def _save_vod_mode(*_):
        mode = "cache" if vod_var.get().startswith("先下载") else "pipe"
        cfg = _load_config()
        cfg["vod_mode"] = mode
        try:
            CFG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                                encoding="utf-8")
        except Exception as exc:
            log(f"写 config.json 失败：{exc}")
        log("点播模式：" + ("先下载到本地（进度条可拖、可续播）"
                            if mode == "cache" else "边下边播（起播快，不能拖）"))

    vod_box.bind("<<ComboboxSelected>>", _save_vod_mode)

    def _check_login():
        def worker():
            log("正在验证 B 站登录状态 …")
            r = bili_login_check()
            log(r["msg"])
            if r.get("ok"):
                log(f"大会员档位（1080P 高码率 / 4K / 杜比）已可用。")
                root.after(0, lambda: messagebox.showinfo("B 站登录", r["msg"]))
            else:
                root.after(0, lambda: messagebox.showwarning("B 站登录", r["msg"]))
        threading.Thread(target=worker, daemon=True).start()

    def _qr_login():
        if bili_login is None:
            messagebox.showwarning("扫码登录", "缺少依赖：请先装 qrcode（pip install qrcode）。")
            return

        def worker():
            log("正在生成登录二维码 …（用手机 B 站 App 扫码）")
            r = bili_login.qr_login(log=lambda s: log(s), timeout=180)
            if r.get("ok"):
                cfg = _load_config()
                c = cfg.get("cookies") or {}
                c["file"] = r.get("cookie_file") or str(BASE / "cookies.txt")
                c["browser"] = ""
                cfg["cookies"] = c
                try:
                    CFG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
                except Exception as exc:
                    log(f"写 config.json 失败：{exc}")
                root.after(0, lambda: cookie_var.set("cookies.txt"))
                chk = bili_login_check()
                log(chk["msg"])
                root.after(0, lambda: messagebox.showinfo("扫码登录", chk["msg"]))
                log("已就绪：点「获取画质」重新拉一次列表，会员档就会出现。")
            else:
                log(r.get("msg", "登录失败"))
                root.after(0, lambda: messagebox.showwarning("扫码登录", r.get("msg", "登录失败")))

        threading.Thread(target=worker, daemon=True).start()

    def _pick_cookie_file():
        from tkinter import filedialog
        p = filedialog.askopenfilename(
            title="选择导出的 cookies.txt（Netscape 格式）",
            filetypes=[("Cookie 文件", "*.txt"), ("所有文件", "*.*")])
        if not p:
            return
        cfg = _load_config()
        c = cfg.get("cookies") or {}
        c["file"] = p
        c["browser"] = ""
        cfg["cookies"] = c
        try:
            CFG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                                encoding="utf-8")
            cookie_var.set("cookies.txt")
            log(f"已使用 Cookie 文件：{p}")
        except Exception as exc:
            log(f"写 config.json 失败：{exc}")

    def _do_diagnose():
        def worker():
            try:
                refresh_paths()
                log(f"PotPlayer：{POTPLAYER or '未找到'}；ffmpeg：{FFMPEG or '未找到'}")
                env = probe_env(force=True)
                s = env_summary(env)
                for k, v in s.items():
                    log(f"  {k}: {v}")
                log(f"建议上限：{s.get('max_height')}P，可承受码率 "
                    f"{s.get('capacity_kbps')} kbps")
                missing = [n for n, ok in (("PotPlayer", bool(POTPLAYER)),
                                           ("ffmpeg", bool(FFMPEG))) if not ok]
                tail = ("\n\n缺少：" + "、".join(missing) + "\n点确定后可选择它们的位置。"
                        if missing else "")
                root.after(0, lambda: messagebox.showinfo(
                    "本机环境",
                    f"CPU：{s['cpu']}\n内存：{s['mem_gb']} GB\nGPU：{s['gpu']}\n"
                    f"屏幕：{s['screen']}\n实测带宽：{s['bandwidth_mbps']} Mbps\n"
                    f"建议最高：{s['max_height']}P{tail}"))
                if missing:
                    root.after(0, lambda: first_run_setup())
            except Exception as exc:
                log(f"检测失败：{exc}")
        threading.Thread(target=worker, daemon=True).start()

    def _do_fetch():
        raw = url_var.get().strip()
        url = normalize_url(raw)
        if url and url != raw:
            url_var.set(url)
            log(f"已把链接归一化为：{url}")
        if not url:
            messagebox.showwarning("提示", "请先粘贴直播间链接。")
            return
        proxy = DEFAULT_PROXY if proxy_var.get() else None
        fetch_btn.config(state="disabled")
        if is_vod(url) and "douyin.com" in url:
            info_var.set("正在获取画质…（首次要用浏览器打开页面，约 10~15 秒）")
        else:
            info_var.set("正在获取画质…")

        def worker():
            try:
                items, meta = list_qualities_with_timeout(url, proxy, timeout=45.0)
                parts = []
                if live_radar is not None and detect_platform(url) == "bilibili" and is_vod(url):
                    try:
                        parts = live_radar.fetch_bili_parts(url, cookie_header=_bili_cookie_header())
                    except Exception:
                        parts = []
                root.after(0, lambda: _on_qualities(items, meta, parts))
            except Exception as exc:
                root.after(0, lambda: _on_fetch_error(str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def _on_part_selected(*_):
        idx = part_box.current()
        if 0 <= idx < len(bili_parts_items):
            chosen = bili_parts_items[idx]
            if chosen.get("url"):
                url_var.set(chosen["url"])
                log(f"已切换 B站选集：{chosen['label']}")

    def _on_qualities(items, meta, parts=None):
        fetch_btn.config(state="normal")
        if meta.get("resolved_url"):
            url_var.set(meta["resolved_url"])
        bili_parts_items.clear()
        if parts and len(parts) > 1:
            bili_parts_items.extend(parts)
            part_box.config(state="readonly", values=[p["label"] for p in parts])
            cur_u = url_var.get().strip()
            sel_i = next((i for i, p in enumerate(parts) if p["url"] == cur_u), 0)
            part_box.current(sel_i)
            log(f"检测到 B站多P/番剧合集：共 {len(parts)} 集，可在上方「选集/分P」切换。")
        else:
            part_box.config(state="disabled", values=[])
            part_var.set("（单集视频）")
        quality_items.clear()
        qual_list.delete(0, "end")
        for it in items:
            quality_items.append(it)
            qual_list.insert("end", it["label"])
        qual_list.selection_set(0)
        author = meta.get("author") or ""
        title = meta.get("title") or ""
        last_meta_cache.update({"title": title, "author": author, "url": normalize_url(url_var.get().strip())})
        platform = platform_name(meta.get("platform", detect_platform(url_var.get())))
        info_var.set(f"{platform}{(' · ' + author) if author else ''}")
        log(f"获取到 {len(items) - 1} 档画质（平台={platform}，主播={author or '未知'}）。")
        if needs_proxy(url_var.get()) and not proxy_var.get():
            messagebox.showinfo("代理提醒", "检测到海外平台（Twitch/YouTube），建议勾选「走代理」。")

    def _on_fetch_error(err):
        fetch_btn.config(state="normal")
        info_var.set("获取画质失败")
        log(f"获取画质失败：{err}")
        messagebox.showerror("获取画质失败", err)

    def _do_play(url=None, quality=None):
        url = (url or url_var.get()).strip()
        quality = quality or _selected_quality()
        if not url:
            messagebox.showwarning("提示", "请先粘贴直播间链接或选择收藏。")
            return
        proxy = DEFAULT_PROXY if proxy_var.get() else None
        if needs_proxy(url) and not proxy_var.get():
            if not messagebox.askyesno("代理提醒", "该平台为海外平台，建议走代理。是否现在启用代理？"):
                pass  # 用户坚持直连
            else:
                proxy = DEFAULT_PROXY

        log(f"开始播放：{url}，画质={quality}，代理={'开' if proxy else '关'}")
        want_translate = bool(translate_var.get())
        want_danmaku = bool(danmaku_var.get())
        _stop_caption(silent=True)
        _stop_danmaku(silent=True)

        def worker():
            try:
                route = play(
                    url, quality, proxy,
                    on_done=lambda: root.after(0, lambda: (_stop_caption(silent=True), _stop_danmaku(silent=True))),
                    on_error=lambda msg: root.after(0, lambda m=msg: messagebox.showwarning("播放异常退出", m)),
                )
                log(f"已用播放路线：{route}")
                # 若有刚获取的标题/作者元信息，顺手回填到最新历史
                norm_u = normalize_url(url)
                if last_meta_cache.get("url") == norm_u and (last_meta_cache.get("title") or last_meta_cache.get("author")):
                    record_history(
                        url=norm_u, quality=quality, platform=detect_platform(norm_u),
                        route=route, proxy=bool(proxy),
                        title=last_meta_cache.get("title", ""),
                        author=last_meta_cache.get("author", ""),
                    )
                root.after(0, _refresh_history_list)
                if want_translate:
                    root.after(0, _start_caption_for_gui)
                if want_danmaku:
                    root.after(0, lambda u=norm_u: _start_danmaku_for_gui(u))
            except huya.OfflineError as exc:
                log(f"未开播：{exc}")
                root.after(0, lambda: messagebox.showinfo("未开播", str(exc)))
            except Exception as exc:
                log(f"播放失败：{exc}")
                root.after(0, lambda: messagebox.showerror("播放失败", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    # --- 剪贴板一键粘贴 / 失焦检测 ---
    def _read_clipboard_url():
        try:
            raw = root.clipboard_get()
        except Exception:
            return ""
        if not raw or not isinstance(raw, str):
            return ""
        if win_tray is not None:
            ext = win_tray.extract_supported_url(raw)
            if ext:
                return normalize_url(ext)
        norm = normalize_url(raw.strip())
        if detect_platform(norm) != "other":
            return norm
        return ""

    def _paste_and_fetch():
        u = _read_clipboard_url()
        if not u:
            try:
                raw = (root.clipboard_get() or "").strip()
            except Exception:
                raw = ""
            if raw:
                url_var.set(raw)
                _do_fetch()
            else:
                messagebox.showinfo("提示", "剪贴板为空，或未检测到受支持的直播/视频链接。")
            return
        url_var.set(u)
        if needs_proxy(u):
            proxy_var.set(True)
        log(f"从剪贴板识别链接：{u}")
        _do_fetch()

    def _on_focus_in(_event=None):
        u = _read_clipboard_url()
        if u and u != normalize_url(url_var.get().strip()) and u != last_clip_seen.get("url"):
            last_clip_seen["url"] = u
            status_var.set(f"检测到剪贴板链接（{platform_name(detect_platform(u))}），点「粘贴」即可获取画质")

    # --- 收藏操作（支持搜索过滤、分组与开播状态雷达）---
    def _refresh_fav_list(*_):
        fav_list.delete(0, "end")
        filtered_favorites.clear()
        kw = fav_filter_var.get().strip().lower()
        ordered = list(favorites)
        # 若已执行过开播雷达检测，将直播中的主播自动置顶
        if fav_live_status:
            def _rank(it):
                st = fav_live_status.get(it.get("url", "")) or {}
                if st.get("live") is True:
                    return 0
                if st.get("live") is None:
                    return 1
                return 2
            ordered.sort(key=_rank)
        for it in ordered:
            blob = f"{it.get('name','')} {it.get('group','')} {it.get('url','')} {it.get('quality','')}".lower()
            if kw and kw not in blob:
                continue
            filtered_favorites.append(it)
            st = fav_live_status.get(it.get("url", ""))
            st_prefix = f"{st['status_text']} " if st and st.get("status_text") else ""
            grp = f"[{it.get('group')}] " if it.get("group") else ""
            proxy_mark = " · 代理" if it.get("proxy") else ""
            live_title = f" — {st['title'][:22]}" if st and st.get("live") and st.get("title") else ""
            fav_list.insert(
                "end",
                f"{st_prefix}{grp}{it.get('name','')}{live_title} | {quality_display_name(it.get('quality','best'))} | {it.get('url','')}{proxy_mark}",
            )

    def _check_fav_live_status():
        if live_radar is None:
            messagebox.showinfo("提示", "未加载 live_radar 模块。")
            return
        if not favorites:
            messagebox.showinfo("提示", "当前收藏列表为空。")
            return
        radar_btn.config(state="disabled")
        status_var.set(f"正在并发检测 {len(favorites)} 个收藏的开播状态…")

        def worker():
            res = live_radar.check_many(favorites, max_workers=6, timeout=8.0)
            live_cnt = sum(1 for v in res.values() if v.get("live") is True)
            def _done():
                fav_live_status.clear()
                fav_live_status.update(res)
                _refresh_fav_list()
                radar_btn.config(state="normal")
                status_var.set(f"开播检测完成：{live_cnt} 个直播中 / 共 {len(res)} 个收藏")
                log(f"开播雷达检测完成：{live_cnt}/{len(res)} 正在直播（已置顶高亮）。")
            root.after(0, _done)

        threading.Thread(target=worker, daemon=True).start()

    def _add_favorite():
        name = anchor_var.get().strip()
        url = normalize_url(url_var.get().strip())
        quality = fav_qual_var.get().strip() or _selected_quality() or "best"
        group = fav_group_var.get().strip()
        if not name:
            messagebox.showwarning("提示", "请填主播名。")
            return
        if not url:
            messagebox.showwarning("提示", "请先粘贴直播间链接。")
            return
        item = {"name": name, "url": url, "quality": quality, "proxy": bool(proxy_var.get())}
        if group:
            item["group"] = group
        favorites.append(item)
        save_favorites(favorites)
        _refresh_fav_list()
        anchor_var.set("")
        log(f"已收藏：{name}（画质 {quality}" + (f"，分组 {group}" if group else "") + "）。")

    def _selected_favorite():
        sel = fav_list.curselection()
        if sel and 0 <= sel[0] < len(filtered_favorites):
            return filtered_favorites[sel[0]]
        return None

    def _play_favorite(_event=None):
        fav = _selected_favorite()
        if not fav:
            messagebox.showwarning("提示", "请先选中一个收藏。")
            return
        proxy_var.set(bool(fav.get("proxy")))
        url_var.set(fav["url"])
        _do_play(fav["url"], fav.get("quality", "best"))

    def _del_favorite():
        fav = _selected_favorite()
        if not fav:
            messagebox.showwarning("提示", "请先选中一个收藏。")
            return
        favorites.remove(fav)
        save_favorites(favorites)
        _refresh_fav_list()
        log(f"已删除收藏：{fav.get('name')}。")

    def _make_shortcut():
        fav = _selected_favorite()
        if not fav:
            messagebox.showwarning("提示", "请先选中一个收藏，再从该收藏生成快捷方式。")
            return
        try:
            result = create_shortcut(fav.get("name", ""), fav["url"],
                                     fav.get("quality", "best"), fav.get("proxy", False))
            if result is None:
                messagebox.showwarning("重名", "桌面已有同名快捷方式，请先改主播名或删除旧的，"
                                             "本工具不会覆盖已有快捷方式。")
            else:
                messagebox.showinfo("完成", f"已生成：\n{result}")
        except Exception as exc:
            messagebox.showerror("失败", str(exc))

    # --- 播放历史操作 ---
    def _refresh_history_list():
        nonlocal history_items
        history_items = load_history()
        hist_list.delete(0, "end")
        for it in history_items:
            t_str = time.strftime("%m-%d %H:%M", time.localtime(it.get("ts") or 0))
            plat = platform_name(it.get("platform") or detect_platform(it.get("url", "")))
            title = it.get("title") or it.get("author") or it.get("url", "")
            if len(title) > 42:
                title = title[:42] + "…"
            pos = int(it.get("position_ms") or 0)
            pos_txt = f" · 上次 {_fmt_ms(pos)}" if pos > 5000 else ""
            hist_list.insert(
                "end",
                f"[{t_str}] {plat} · {title} | {quality_display_name(it.get('quality', 'best'))}{pos_txt}",
            )

    def _selected_history():
        sel = hist_list.curselection()
        if sel and 0 <= sel[0] < len(history_items):
            return history_items[sel[0]]
        return None

    def _replay_history(_event=None):
        it = _selected_history()
        if not it:
            messagebox.showwarning("提示", "请先选中一条播放历史。")
            return
        proxy_var.set(bool(it.get("proxy")))
        url_var.set(it["url"])
        _do_play(it["url"], it.get("quality", "best"))

    def _copy_history_url():
        it = _selected_history()
        if not it:
            return
        root.clipboard_clear()
        root.clipboard_append(it["url"])
        log(f"已复制链接：{it['url']}")

    def _history_to_fav():
        it = _selected_history()
        if not it:
            return
        name = (it.get("author") or it.get("title") or platform_name(it.get("platform", "")))[:24]
        favorites.append({
            "name": name,
            "url": it["url"],
            "quality": it.get("quality", "best"),
            "proxy": bool(it.get("proxy")),
        })
        save_favorites(favorites)
        _refresh_fav_list()
        log(f"已从历史转入收藏：{name}")

    def _del_history_item():
        it = _selected_history()
        if not it:
            return
        history_items.remove(it)
        save_history(history_items)
        _refresh_history_list()

    def _clear_history():
        if not history_items:
            return
        if not messagebox.askyesno("确认清空", "确定清空全部播放历史？"):
            return
        save_history([])
        _refresh_history_list()
        log("播放历史已清空。")

    # --- 日志工具栏 ---
    def _copy_all_log():
        txt = log_text.get("1.0", "end").strip()
        if txt:
            root.clipboard_clear()
            root.clipboard_append(txt)
            status_var.set("日志已复制到剪贴板")

    def _open_log_file():
        if LOG_FILE.exists():
            try:
                os.startfile(str(LOG_FILE))
            except Exception as exc:
                messagebox.showerror("打开失败", str(exc))
        else:
            messagebox.showinfo("提示", "暂无 run.log 文件。")

    def _clear_log_view():
        log_text.config(state="normal")
        log_text.delete("1.0", "end")
        log_text.config(state="disabled")

    def _open_cache_dir():
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(CACHE_DIR))
        except Exception as exc:
            messagebox.showerror("打开失败", str(exc))

    def _do_clean_cache():
        if not messagebox.askyesno("清理缓存", "确定清理 cache\\ 下已下载的视频和临时字幕？（会保留翻译模型就绪缓存）"):
            return
        r = clean_cache(keep_meta=True)
        msg = f"清理完成：删除 {r['deleted']} 个文件，释放 {r['freed_mb']:.2f} MB。"
        log(msg)
        messagebox.showinfo("清理缓存", msg)

    def _do_doctor():
        doctor_btn.config(state="disabled")
        status_var.set("正在执行全项体检…")
        def worker():
            doc = run_doctor()
            log("全项体检完成：\n" + doc["report"])
            root.after(0, lambda: (doctor_btn.config(state="normal"), status_var.set("全项体检完成"), messagebox.showinfo("LivePot 全项体检", doc["report"])))
        threading.Thread(target=worker, daemon=True).start()

    # --- 系统托盘与全局热键（Ctrl+Alt+P）---
    def _show_main_window():
        try:
            root.deiconify()
            root.state("normal")
            root.lift()
            root.focus_force()
        except Exception:
            pass

    def _play_clipboard_direct():
        u = _read_clipboard_url()
        if not u:
            log("全局热键触发：剪贴板中未检测到受支持的直播/视频链接。")
            if tray_holder.get("ctrl"):
                tray_holder["ctrl"].notify("LivePot", "剪贴板中未识别到直播或视频链接")
            return
        url_var.set(u)
        if needs_proxy(u):
            proxy_var.set(True)
        log(f"热键 Ctrl+Alt+P 播放剪贴板链接：{u}")
        if tray_holder.get("ctrl"):
            tray_holder["ctrl"].notify("LivePot 正在打开", f"{platform_name(detect_platform(u))}：{u[:48]}")
        _do_play(u, "smart")

    def _play_latest_history():
        items = load_history()
        if not items:
            _show_main_window()
            return
        top_it = items[0]
        url_var.set(top_it["url"])
        proxy_var.set(bool(top_it.get("proxy")))
        _do_play(top_it["url"], top_it.get("quality", "best"))

    def _save_ui_toggles():
        ucfg = _ui_cfg()
        ucfg["minimize_to_tray"] = bool(tray_min_var.get())
        ucfg["hotkey_enabled"] = bool(hotkey_var.get())
        try:
            _save_ui_cfg(ucfg)
        except Exception:
            pass
        tc = tray_holder.get("ctrl")
        if tc is not None:
            ok = tc.set_hotkey(ucfg["hotkey_enabled"])
            if ucfg["hotkey_enabled"]:
                log("全局热键 Ctrl+Alt+P 已启用（一键播放剪贴板链接）。" if ok else "全局热键 Ctrl+Alt+P 注册失败（可能被其他软件占用）。")
            else:
                log("全局热键 Ctrl+Alt+P 已关闭。")

    def _on_unmap(_event=None):
        try:
            if tray_min_var.get() and tray_holder.get("ctrl") is not None and root.state() == "iconic":
                root.withdraw()
                tray_holder["ctrl"].notify("LivePot 已最小化到托盘", "左键托盘图标恢复窗口，右键可快速操作")
        except Exception:
            pass

    def _on_main_close():
        _stop_caption(silent=True, sync=True)
        _stop_danmaku(silent=True, sync=True)
        if douyin_mod is not None and hasattr(douyin_mod, "shutdown_pool"):
            try:
                douyin_mod.shutdown_pool()
            except Exception:
                pass
        tc = tray_holder.get("ctrl")
        tray_holder["ctrl"] = None
        if tc is not None:
            try:
                tc.stop(timeout=2.0)
            except Exception:
                pass
        _clear_gui_pid()
        root.destroy()

    if win_tray is not None:
        try:
            tc = win_tray.TrayController(
                tooltip=f"LivePot v{VERSION}",
                icon_exe=POTPLAYER,
                menu_items=[
                    ("显示主窗口", lambda: root.after(0, _show_main_window)),
                    ("播放最近一条", lambda: root.after(0, _play_latest_history)),
                    ("播放剪贴板链接 (Ctrl+Alt+P)", lambda: root.after(0, _play_clipboard_direct)),
                    ("---", None),
                    ("停止实时字幕", lambda: root.after(0, lambda: _stop_caption(silent=False))),
                    ("关闭直播弹幕", lambda: root.after(0, lambda: _stop_danmaku(silent=False))),
                    ("---", None),
                    ("退出 LivePot", lambda: root.after(0, _on_main_close)),
                ],
                on_left_click=lambda: root.after(0, _show_main_window),
                on_hotkey=lambda: root.after(0, _play_clipboard_direct),
                hotkey_enabled=bool(hotkey_var.get()),
                log_fn=log,
            )
            if tc.start():
                tray_holder["ctrl"] = tc
        except Exception as exc:
            log(f"系统托盘初始化跳过：{exc}")

    # 绑定
    paste_btn.config(command=_paste_and_fetch)
    fetch_btn.config(command=_do_fetch)
    play_btn.config(command=_do_play)
    translate_chk.config(command=_save_translate_toggle)
    danmaku_chk.config(command=_save_danmaku_toggle)
    translate_cfg_btn.config(command=_open_translate_settings)
    export_srt_btn.config(command=_do_export_srt)
    stop_cap_btn.config(command=lambda: _stop_caption(silent=False))
    unlock_ct_btn.config(command=_unlock_caption_click_through)
    cookie_box.bind("<<ComboboxSelected>>", _save_cookie)
    pick_ck_btn.config(command=_pick_cookie_file)
    check_login_btn.config(command=_check_login)
    qr_btn.config(command=_qr_login)
    diag_btn.config(command=_do_diagnose)
    add_btn.config(command=_add_favorite)
    play_fav_btn.config(command=_play_favorite)
    radar_btn.config(command=_check_fav_live_status)
    del_fav_btn.config(command=_del_favorite)
    shortcut_btn.config(command=_make_shortcut)
    part_box.bind("<<ComboboxSelected>>", _on_part_selected)
    fav_filter_var.trace_add("write", _refresh_fav_list)
    fav_list.bind("<Double-Button-1>", _play_favorite)
    hist_play_btn.config(command=_replay_history)
    hist_copy_btn.config(command=_copy_history_url)
    hist_to_fav_btn.config(command=_history_to_fav)
    hist_del_btn.config(command=_del_history_item)
    hist_clear_btn.config(command=_clear_history)
    hist_list.bind("<Double-Button-1>", _replay_history)
    log_copy_btn.config(command=_copy_all_log)
    log_open_btn.config(command=_open_log_file)
    log_clear_btn.config(command=_clear_log_view)
    open_cache_btn.config(command=_open_cache_dir)
    clean_cache_btn.config(command=_do_clean_cache)
    doctor_btn.config(command=_do_doctor)
    tray_chk.config(command=_save_ui_toggles)
    hotkey_chk.config(command=_save_ui_toggles)
    url_entry.bind("<Return>", lambda e: _do_fetch())
    root.bind("<FocusIn>", _on_focus_in)
    root.bind("<Unmap>", _on_unmap)
    root.protocol("WM_DELETE_WINDOW", _on_main_close)

    _refresh_fav_list()
    _refresh_history_list()
    log(f"LivePot v{VERSION} 启动（PID={os.getpid()}，{time.strftime('%Y-%m-%d %H:%M:%S')}）。"
        f"PotPlayer={'OK' if POTPLAYER else '缺失'}，ffmpeg={'OK' if FFMPEG else '缺失'}，"
        f"托盘={'OK' if tray_holder.get('ctrl') else '关闭'}。")
    root.after(200, _poll_log)
    root.mainloop()


# ---------------------------------------------------------------------------

if __name__ == "__main__":
    # 命令行带参数走 CLI；双击（无参数）走 GUI
    if len(sys.argv) > 1:
        cli_main()
    else:
        run_gui()
