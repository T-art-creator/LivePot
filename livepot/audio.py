"""Repair player attenuation, keeping source audio and Windows master volume intact.

Uses the session-volume approach documented by https://github.com/AndreMiras/pycaw.
"""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import shutil
import threading
import time

_REPAIRED = set()
_REPAIR_LOCK = threading.Lock()


def _matching_sessions(exe):
    from pycaw.pycaw import AudioUtilities
    wanted = os.path.normcase(os.path.realpath(exe))
    found = []
    for session in AudioUtilities.GetAllSessions():
        try:
            process = session.Process
            if process and os.path.normcase(os.path.realpath(process.exe())) == wanted:
                found.append(session)
        except Exception:
            continue
    return found


def _set_player_volume(pid, value=100):
    """Use pointer-safe, time-bounded PotPlayer messages, scoped to one PID."""
    user = ctypes.WinDLL("user32", use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
        wintypes.LPARAM, wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
    previous = []

    @callback_type
    def visit(hwnd, _):
        actual = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(actual))
        if actual.value == pid:
            name = ctypes.create_unicode_buffer(80)
            user.GetClassNameW(hwnd, name, 80)
            if name.value in {"PotPlayer64", "PotPlayer"}:
                result = ctypes.c_size_t()
                if user.SendMessageTimeoutW(hwnd, 0x400, 0x5000, 0, 2, 200, ctypes.byref(result)):
                    previous.append(int(result.value))
                    user.SendMessageTimeoutW(hwnd, 0x400, 0x5001, value, 2, 200, ctypes.byref(result))
                return False
        return True

    user.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user.EnumWindows(visit, 0)
    return previous[0] if previous else None


def repair_runtime_volume(exe, once=False):
    if os.name != "nt":
        return []
    import comtypes
    comtypes.CoInitialize()
    try:
        results = []
        for session in _matching_sessions(exe):
            pid = session.ProcessId
            with _REPAIR_LOCK:
                if once and pid in _REPAIRED:
                    continue
                before = float(session.SimpleAudioVolume.GetMasterVolume())
                session.SimpleAudioVolume.SetMasterVolume(1.0, None)
                # Explicit mute remains a user choice.
                player_before = _set_player_volume(pid)
                _REPAIRED.add(pid)
            results.append({"pid": pid, "session_before": round(before, 3),
                            "player_before": player_before, "session_after": 1.0})
        return results
    finally:
        comtypes.CoUninitialize()


def schedule_volume_repair(exe, stop_event, log_fn):
    """Repair once when a new player's audio session appears; never poll its slider forever."""
    def worker():
        for _ in range(20):
            if stop_event.wait(0.5):
                return
            try:
                changes = repair_runtime_volume(exe, once=True)
                if changes:
                    log_fn(f"已恢复播放器应用音量（原始音轨不变）：{changes}")
                    return
            except ImportError:
                return  # Lite builds can still repair the INI without pycaw.
            except Exception as exc:
                log_fn(f"应用音量检测未完成：{type(exc).__name__}")
                return
    threading.Thread(target=worker, name="LivePot-Audio-Repair", daemon=True).start()


def repair_player_audio(exe, backup_dir):
    from . import config
    tuner = config.potplayer_tuner
    info = tuner.inspect_potplayer(pot_exe=exe, backup_dir=backup_dir)
    changes, backup = [], ""
    if info.get("ini_path") and not info.get("potplayer_running"):
        ini = Path(info["ini_path"])
        text, encoding, newline = tuner._read_ini_raw(ini)
        updated, changes = tuner._patch_ini_settings(text,
            {"AudioFreeVerb": "0", "AudioNormalizeVideo": "0", "AudioNormalize": "0"}, newline=newline)
        if changes:
            folder = Path(backup_dir) / "audio-backups"
            folder.mkdir(parents=True, exist_ok=True)
            saved = folder / f"{ini.name}.{time.time_ns()}.bak"
            shutil.copy2(ini, saved)
            backup = str(saved)
            ini.write_bytes(updated.encode(encoding))
    try:
        runtime = repair_runtime_volume(exe) if os.name == "nt" else []
    except ImportError:
        runtime = []
    return {"changes": changes, "runtime": runtime, "backup": backup,
            "restart_required": bool(info.get("potplayer_running"))}
