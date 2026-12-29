# -*- coding: utf-8 -*-
"""LivePot 配置、路径探测、可选模块加载与脱敏日志基础设施。"""
import json
import queue
import re
import shutil
import sys
import threading
import time
import urllib.parse
from pathlib import Path

if getattr(sys, "frozen", False):
    BASE = Path(sys.executable).resolve().parent
else:
    BASE = Path(__file__).resolve().parent.parent

if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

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

try:
    import recorder as recorder_mod
except Exception:
    recorder_mod = None

try:
    import potplayer_tuner
except Exception:
    potplayer_tuner = None

try:
    import web_sniffer
except Exception:
    web_sniffer = None

try:
    import hud_bar
except Exception:
    hud_bar = None

try:
    import updater
except Exception:
    updater = None

FAV_FILE = BASE / "favorites.json"
HISTORY_FILE = BASE / "history.json"
HISTORY_LIMIT = 30
LOG_FILE = BASE / "run.log"
CFG_FILE = BASE / "config.json"
CACHE_DIR = BASE / "cache"
RECORDINGS_DIR = BASE / "recordings"

APP_NAME = "LivePot"
APP_TITLE = "LivePot — 直播间 / 视频 一键 PotPlayer"
VERSION = "3.4.1"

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


def detect_mpv():
    """探测可选第二播放器后端 mpv.exe（config.json -> tools/ -> PATH -> 常见目录/Scoop）。"""
    cfg = _load_config()
    v = cfg.get("mpv")
    if v and Path(v).is_file():
        return v
    home = Path.home()
    extra = [
        str(home / "scoop" / "shims"),
        str(home / "scoop" / "apps" / "mpv" / "current"),
        r"C:\Program Files\mpv",
        r"C:\Program Files (x86)\mpv",
        r"C:\mpv",
        r"D:\mpv",
        str(BASE),
    ]
    return _find_tool(["mpv.exe", "mpv"], extra_dirs=extra)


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
MPV = detect_mpv()
FFMPEG = detect_ffmpeg()
FFPROBE = detect_ffprobe()
PYTHONW = detect_pythonw()


def player_backend():
    """返回当前生效的播放器后端：'potplayer'（默认）或 'mpv'。"""
    cfg = _load_config()
    want = str(cfg.get("player") or "potplayer").strip().lower()
    if want == "mpv":
        return "mpv" if MPV else ("potplayer" if POTPLAYER else "mpv")
    if not POTPLAYER and MPV:
        return "mpv"
    return "potplayer"


def refresh_paths():
    """重新探测外部程序（首次配置或自动安装 ffmpeg 后调用）。"""
    global POTPLAYER, MPV, FFMPEG, FFPROBE, PYTHONW
    POTPLAYER = detect_potplayer()
    MPV = detect_mpv()
    FFMPEG = detect_ffmpeg()
    FFPROBE = detect_ffprobe()
    PYTHONW = detect_pythonw()
    pkg = sys.modules.get("livepot")
    if pkg is not None:
        pkg.POTPLAYER = POTPLAYER
        pkg.MPV = MPV
        pkg.FFMPEG = FFMPEG
        pkg.FFPROBE = FFPROBE
        pkg.PYTHONW = PYTHONW


# ---------------------------------------------------------------------------
# 日志与配置读写
# ---------------------------------------------------------------------------

_log_lock = threading.Lock()
_log_queue = queue.Queue()  # GUI 轮询用
_print_to_stdout = False
_play_done = threading.Event()  # 播放结束时置位（CLI 阻塞用）


def _translate_cfg():
    cfg = _load_config()
    raw = cfg.get("translate") if isinstance(cfg.get("translate"), dict) else {}
    if asr_engine is not None:
        return asr_engine.merge_translate_cfg(raw)
    base = {
        "enabled": False,
        "source_lang": "en",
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
        "live_monitor_enabled": False,
        "live_monitor_interval": 120,
        "auto_record_on_live": False,
        "auto_remux_mp4": False,
        "hud_enabled": True,
        "live_low_latency": True,
        "pot_preset": "balanced",
        "theme": "light",
    }
    base.update({k: v for k, v in raw.items() if v is not None})
    return base


def _save_ui_cfg(ucfg):
    cfg = _load_config()
    cfg["ui"] = dict(ucfg)
    CFG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def _danmaku_cfg():
    cfg = _load_config()
    raw = cfg.get("danmaku") if isinstance(cfg.get("danmaku"), dict) else {}
    base = {
        "font_size": 13,
        "opacity": 0.78,
        "win_x": None,
        "win_y": None,
        "win_w": 360,
        "win_h": 440,
        "filter_enabled": True,
        "blocked_keywords": [],
        "dedupe_window_sec": 3.0,
        "max_same_text": 2,
    }
    for k, v in raw.items():
        if v is not None:
            base[k] = list(v) if k == "blocked_keywords" and isinstance(v, list) else v
    return base


def _save_danmaku_cfg(dcfg):
    cfg = _load_config()
    cfg["danmaku"] = dict(dcfg)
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
