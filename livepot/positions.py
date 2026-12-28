# -*- coding: utf-8 -*-
"""点播缓存命名、PotPlayer 续播位置读取、收藏夹、播放历史与桌面快捷方式。"""
import hashlib
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path

from . import config, router


def _cache_file(url, quality_name):
    key = hashlib.md5(f"{url}|{quality_name}".encode("utf-8")).hexdigest()[:12]
    plat = router.detect_platform(url) or "vod"
    tag = re.sub(r"[^0-9A-Za-z]+", "", quality_name or "best") or "best"
    return config.CACHE_DIR / f"{plat}_{tag}_{key}.mp4"


def _pot_ini_path():
    """PotPlayer 的 ini：优先程序目录，其次 %APPDATA%。"""
    if config.POTPLAYER:
        d = Path(config.POTPLAYER).parent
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


# ---------------------------------------------------------------------------
# 收藏
# ---------------------------------------------------------------------------

def load_favorites():
    if config.FAV_FILE.exists():
        try:
            data = json.loads(config.FAV_FILE.read_text(encoding="utf-8"))
            return data.get("favorites", [])
        except Exception:
            return []
    return []


def save_favorites(items):
    config.FAV_FILE.write_text(json.dumps({"favorites": items}, ensure_ascii=False, indent=2),
                               encoding="utf-8")


# ---------------------------------------------------------------------------
# 播放历史（最近 30 条，按 url+quality 去重，支持回填点播续播位置）
# ---------------------------------------------------------------------------

_HISTORY_LOCK = threading.Lock()


def load_history():
    with _HISTORY_LOCK:
        if config.HISTORY_FILE.exists():
            try:
                data = json.loads(config.HISTORY_FILE.read_text(encoding="utf-8"))
                items = data.get("history", data) if isinstance(data, dict) else data
                return list(items) if isinstance(items, list) else []
            except Exception:
                return []
        return []


def save_history(items):
    with _HISTORY_LOCK:
        clipped = list(items)[:config.HISTORY_LIMIT]
        config.HISTORY_FILE.write_text(
            json.dumps({"history": clipped}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )


def record_history(url, quality="best", platform="", route="", proxy=False,
                   title="", author="", position_ms=0):
    """记录一条成功播放的历史：按 (url, quality) 去重并置顶，最多保留 HISTORY_LIMIT 条。"""
    url = router.normalize_url(url)
    if not url:
        return []
    platform = platform or router.detect_platform(url)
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
    return kept[:config.HISTORY_LIMIT]


def update_history_position(url, quality, position_ms):
    if not position_ms or position_ms <= 0:
        return
    url = router.normalize_url(url)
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

    args = f'-X utf8 "{config.BASE / "LiveToPotPlayer.pyw"}" --url "{url}" --quality "{quality}"'
    if proxy:
        args += " --proxy"

    ps = (
        f'$sh = New-Object -ComObject WScript.Shell; '
        f'$s = $sh.CreateShortcut("{target}"); '
        f'$s.TargetPath = "{config.PYTHONW}"; '
        f'$s.Arguments = \'{args}\'; '
        f'$s.WorkingDirectory = "{config.BASE}"; '
        f'$s.IconLocation = "{config.POTPLAYER},0"; '
        f'$s.Save()'
    )
    r = subprocess.run(["powershell.exe", "-NoProfile", "-Command", ps],
                       capture_output=True, text=True, timeout=30,
                       creationflags=config.NO_WINDOW)
    if r.returncode != 0 or not target.exists():
        raise RuntimeError(f"生成快捷方式失败：{(r.stderr or '')[-300:]}")
    config.log(f"已生成快捷方式：{target}")
    return str(target)
