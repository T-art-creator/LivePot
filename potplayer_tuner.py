# -*- coding: utf-8 -*-
"""PotPlayer 画质、硬件解码、抗卡顿与低延迟一键调优引擎（安全备份、精准修改、一键还原）。

核心能力：
1. 自动探测 PotPlayerMini64.ini 路径与编码（完整保留 UTF-16LE BOM），识别已装的
   LAV Filters（Video Decoder / Splitter Source）与 madVR，评估本机 GPU（含 RTX VSR 超分支持）。
2. 仅修改经源码/官方标准验证的安全键值：
   - LAV Video Decoder（HKCU\\Software\\LAV\\Video）：开启 D3D11 硬件解码（HWAccel=5），
     解放 CPU（避免与 Whisper 实时翻译争抢），消除 1080P60/4K 卡顿；启用防色带随机抖动。
   - LAV Splitter Source（HKCU\\Software\\LAV\\Splitter）：将过高的 NetworkAnalysisDuration
     （常见预装包高达 10,000ms）调优至 500~1200ms，合理配置网络流缓冲队列（QueueMaxSize / QueueMaxPackets）。
   - PotPlayerMini64.ini [Settings]：仅外科手术式更新 D3DFullScreenUi=0（保证无边框全屏下
     LivePot 字幕与弹幕浮窗 100% 置顶可见）、RememberPosition=1（保证点播续播）、PreviewThumbnail 等，
     绝不触碰 [RememberFiles] 或其他个人记录段。
3. 首次修改前自动永久备份原版 PotPlayerMini64.ini.livepot.orig.bak 与 lav_orig_backup.json，
   支持随时一键完整还原。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"

# LAV Filters 官方 HWAccel 枚举（LAVVideoSettings.h）
LAV_HWACCEL_LABELS = {
    0: "未开启（纯 CPU 软解）",
    1: "NVIDIA CUVID",
    2: "Intel QuickSync",
    3: "DXVA2 Copy-Back",
    4: "DXVA2 Native",
    5: "D3D11 硬件加速（推荐）",
}

POT_RENDERER_LABELS = {
    0: "自动选择",
    10: "madVR（发烧级画质渲染器）",
    11: "内置 Direct3D 9 视频渲染器",
    12: "内置 OpenGL 视频渲染器",
    16: "内置 Direct3D 11 视频渲染器",
}

PRESETS = {
    "balanced": {
        "name": "均衡推荐（D3D11 硬解 + 极速起播 + 防卡顿）",
        "short": "均衡推荐",
        "desc": "开启 LAV D3D11 GPU 硬件解码（彻底释放 CPU）、将网络分析超时从 10s 降至 800ms、"
                "保留 256MB 流缓冲抗抖动，同时锁定无边框全屏兼容双语字幕与弹幕浮窗。",
        "lav_video": {
            "HWAccel": 5,                  # D3D11
            "HWAccelDeviceIndex": 0xFFFFFFFF,  # Auto GPU
            "HWAccelResFlags": 7,          # SD + HD + UHD (4K)
            "DitherMode": 1,               # Random dithering (抗色带)
            "NumThreads": 0,               # Auto
        },
        "lav_splitter": {
            "NetworkAnalysisDuration": 800,
            "QueueMaxPackets": 250,
            "QueueMaxSize": 256,
            "PreferHighQualityAudio": 1,
        },
        "pot_ini": {
            "D3DFullScreenUi": "0",
            "RememberPosition": "1",
            "CheckAutoUpdate": "0",
        },
        "live_low_latency": True,
    },
    "lowlatency": {
        "name": "电竞直播低延迟（500ms 极速探流 + 最小缓冲）",
        "short": "电竞低延迟",
        "desc": "专为虎牙/B站/斗鱼/Twitch 赛事直播优化：开启 D3D11 硬解、LAV 网络探流压至 500ms、"
                "关闭进度条悬浮缩略图探测、LivePot 启用低延迟直播管道与 HLS 边缘追帧。",
        "lav_video": {
            "HWAccel": 5,
            "HWAccelDeviceIndex": 0xFFFFFFFF,
            "HWAccelResFlags": 7,
            "DitherMode": 1,
            "NumThreads": 0,
        },
        "lav_splitter": {
            "NetworkAnalysisDuration": 500,
            "QueueMaxPackets": 150,
            "QueueMaxSize": 128,
            "PreferHighQualityAudio": 1,
        },
        "pot_ini": {
            "D3DFullScreenUi": "0",
            "RememberPosition": "1",
            "PreviewThumbnail": "0",
            "CheckAutoUpdate": "0",
        },
        "live_low_latency": True,
    },
    "quality": {
        "name": "影院高画质抗卡顿（4K/HDR 大缓冲 + 防掉帧）",
        "short": "影院高画质",
        "desc": "适合 B站大会员 4K/60帧/HDR 与长视频：开启 D3D11 4K 硬解 + 随机抖动抗色带、"
                "512MB 大队列防高码率卡顿、保留缩略图预览与 madVR/D3D11 超分兼容。",
        "lav_video": {
            "HWAccel": 5,
            "HWAccelDeviceIndex": 0xFFFFFFFF,
            "HWAccelResFlags": 7,
            "DitherMode": 1,
            "NumThreads": 0,
        },
        "lav_splitter": {
            "NetworkAnalysisDuration": 1200,
            "QueueMaxPackets": 400,
            "QueueMaxSize": 512,
            "PreferHighQualityAudio": 1,
        },
        "pot_ini": {
            "D3DFullScreenUi": "0",
            "RememberPosition": "1",
            "PreviewThumbnail": "1",
            "CheckAutoUpdate": "0",
        },
        "live_low_latency": False,
    },
}


def find_potplayer_ini(pot_exe=None):
    """定位 PotPlayerMini64.ini（优先 PotPlayer 同目录，其次 %APPDATA%）。"""
    cands = []
    if pot_exe:
        d = Path(pot_exe).resolve().parent
        cands.extend([d / "PotPlayerMini64.ini", d / "PotPlayerMini.ini"])
    appdata = os.environ.get("APPDATA", "")
    if appdata:
        d2 = Path(appdata) / "PotPlayerMini64"
        cands.extend([d2 / "PotPlayerMini64.ini", d2 / "PotPlayerMini.ini"])
    for p in cands:
        if p.is_file():
            return p
    return None


def _read_ini_raw(ini_path: Path):
    """读取 INI 原文并精准识别编码与换行符，避免破坏 PotPlayer 的 UTF-16LE BOM。"""
    raw = ini_path.read_bytes()
    if raw.startswith(b"\xff\xfe"):
        enc = "utf-16"
    elif raw.startswith(b"\xfe\xff"):
        enc = "utf-16"
    elif raw.startswith(b"\xef\xbb\xbf"):
        enc = "utf-8-sig"
    else:
        enc = "utf-8"
    try:
        text = raw.decode(enc)
    except Exception:
        enc = "mbcs"
        text = raw.decode(enc, errors="replace")
    newline = "\r\n" if "\r\n" in text else "\n"
    return text, enc, newline


def _parse_ini_settings(text: str):
    """解析 [Settings] 键值以及是否检测到 LAV / madVR 滤镜。"""
    settings = {}
    has_lav_video = False
    has_lav_splitter = False
    has_madvr = False
    cur = None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            cur = s[1:-1].strip()
            continue
        low = s.lower()
        if "lav video decoder" in low or "{ee30215d-164f-4a92-a4eb-9d4c13390f9f}" in low:
            has_lav_video = True
        if "lav splitter" in low or "{b98d13e7-55db-4385-a33d-09fd1ba26338}" in low:
            has_lav_splitter = True
        if "{e1a8b82a-32ce-4b0d-be0d-aa68c772e423}" in low or "madvr" in low:
            has_madvr = True
        if cur and cur.lower() == "settings" and "=" in s:
            k, v = s.split("=", 1)
            settings[k.strip()] = v.strip()
    return settings, has_lav_video, has_lav_splitter, has_madvr


def _patch_ini_settings(text: str, updates: dict, newline: str = "\r\n"):
    """外科手术式修改 [Settings] 段内的指定键值，完整保留其他所有段落与行序。"""
    lines = text.splitlines()
    remaining = {k: str(v) for k, v in updates.items()}
    changes = []
    out = []
    in_settings = False
    settings_found = False

    def _flush_missing():
        for k, new_v in list(remaining.items()):
            out.append(f"{k}={new_v}")
            changes.append(("PotPlayer.ini", k, None, new_v))
            remaining.pop(k, None)

    for line in lines:
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            if in_settings:
                _flush_missing()
            sec = s[1:-1].strip()
            in_settings = (sec.lower() == "settings")
            if in_settings:
                settings_found = True
            out.append(line)
            continue
        if in_settings and "=" in s:
            k, old_v = s.split("=", 1)
            k_s = k.strip()
            if k_s in remaining:
                new_v = remaining.pop(k_s)
                if old_v.strip() != new_v:
                    changes.append(("PotPlayer.ini", k_s, old_v.strip(), new_v))
                out.append(f"{k_s}={new_v}")
                continue
        out.append(line)

    if in_settings:
        _flush_missing()
    elif not settings_found and remaining:
        out.append("[Settings]")
        _flush_missing()

    return newline.join(out) + newline, changes


def _read_lav_reg(subkey: str):
    if not IS_WINDOWS:
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as k:
            out = {}
            i = 0
            while True:
                try:
                    n, v, _ = winreg.EnumValue(k, i)
                    out[n] = v
                    i += 1
                except OSError:
                    break
            return out
    except OSError:
        return None


def _write_lav_reg(subkey: str, updates: dict):
    if not IS_WINDOWS:
        return []
    import winreg
    changes = []
    existing = _read_lav_reg(subkey) or {}
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, subkey) as k:
        for name, val in updates.items():
            old = existing.get(name)
            iv = int(val) & 0xFFFFFFFF
            if old != iv:
                winreg.SetValueEx(k, name, 0, winreg.REG_DWORD, iv)
                changes.append((subkey, name, old, iv))
    return changes


def _restore_lav_reg(snapshot: dict):
    if not IS_WINDOWS or not isinstance(snapshot, dict):
        return 0
    import winreg
    restored = 0
    for subkey, entry in snapshot.items():
        if not isinstance(entry, dict):
            continue
        existed = bool(entry.get("existed", False))
        orig_vals = entry.get("values") or {}
        touched_keys = entry.get("touched") or []
        if not existed:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) as k:
                    for tk in touched_keys:
                        try:
                            winreg.DeleteValue(k, tk)
                            restored += 1
                        except OSError:
                            pass
            except OSError:
                pass
            continue
        try:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, subkey) as k:
                for tk in touched_keys:
                    if tk in orig_vals:
                        val = orig_vals[tk]
                        if isinstance(val, int):
                            winreg.SetValueEx(k, tk, 0, winreg.REG_DWORD, val & 0xFFFFFFFF)
                        else:
                            winreg.SetValueEx(k, tk, 0, winreg.REG_SZ, str(val))
                        restored += 1
                    else:
                        try:
                            winreg.DeleteValue(k, tk)
                            restored += 1
                        except OSError:
                            pass
        except OSError:
            pass
    return restored


def _is_potplayer_running():
    if not IS_WINDOWS:
        return False
    try:
        import ctypes
        user32 = ctypes.windll.user32
        found = [False]
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _cb(hwnd, _):
            if user32.IsWindowVisible(hwnd):
                cls = ctypes.create_unicode_buffer(64)
                user32.GetClassNameW(hwnd, cls, 64)
                if "PotPlayer" in cls.value:
                    found[0] = True
                    return False
            return True

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
        return found[0]
    except Exception:
        return False


def _detect_rtx_vsr(gpu_name: str = ""):
    g = (gpu_name or "").upper()
    if not g:
        return False
    return bool(re.search(r"RTX\s*(20|30|40|50)\d\d", g))


def _backup_paths(ini_path: Path | None, backup_dir: Path | None):
    ini_bak = ini_path.with_name(ini_path.name + ".livepot.orig.bak") if ini_path else None
    bdir = Path(backup_dir) if backup_dir else (ini_path.parent if ini_path else Path.cwd())
    lav_bak = bdir / "lav_orig_backup.json"
    return ini_bak, lav_bak


def inspect_potplayer(pot_exe=None, gpu_name="", backup_dir=None):
    """全面体检 PotPlayer + LAV + 渲染器状态，输出 0~100 评分与可执行调优建议。"""
    ini_path = find_potplayer_ini(pot_exe)
    settings = {}
    ini_enc = ""
    has_lav_video = False
    has_lav_splitter = False
    has_madvr = False

    if ini_path and ini_path.is_file():
        text, ini_enc, _ = _read_ini_raw(ini_path)
        settings, has_lav_video, has_lav_splitter, has_madvr = _parse_ini_settings(text)
        if not has_madvr and (ini_path.parent / "madVR").is_dir():
            has_madvr = True

    lav_v_reg = _read_lav_reg(r"Software\LAV\Video")
    lav_s_reg = _read_lav_reg(r"Software\LAV\Splitter")
    if lav_v_reg is not None:
        has_lav_video = True
    if lav_s_reg is not None:
        has_lav_splitter = True

    lav_hwaccel = int((lav_v_reg or {}).get("HWAccel", 0)) if has_lav_video else None
    lav_net_ms = int((lav_s_reg or {}).get("NetworkAnalysisDuration", 1000)) if has_lav_splitter else None
    lav_q_mb = int((lav_s_reg or {}).get("QueueMaxSize", 256)) if has_lav_splitter else None
    lav_q_pkts = int((lav_s_reg or {}).get("QueueMaxPackets", 350)) if has_lav_splitter else None

    vren_raw = settings.get("VideoRen2")
    vren_code = int(vren_raw) if (vren_raw and vren_raw.lstrip("-").isdigit()) else 0
    vren_label = POT_RENDERER_LABELS.get(vren_code, f"渲染器代码 {vren_code}")
    d3d_fs_ui = settings.get("D3DFullScreenUi", "0")
    remember_pos = settings.get("RememberPosition", "0")
    preview_thumb = settings.get("PreviewThumbnail", "1")
    rtx_vsr = _detect_rtx_vsr(gpu_name)

    ini_bak, lav_bak = _backup_paths(ini_path, backup_dir)
    has_backup = bool((ini_bak and ini_bak.is_file()) or (lav_bak and lav_bak.is_file()))

    score = 100
    findings = []

    if not ini_path:
        score -= 20
        findings.append(("warn", "未找到 PotPlayerMini64.ini", "首次正常运行并退出 PotPlayer 后会自动生成配置文件。"))

    if has_lav_video:
        if lav_hwaccel == 0:
            score -= 30
            findings.append((
                "bad",
                "LAV 视频解码器未开启硬件加速（当前为纯 CPU 软解）",
                "检测到 PotPlayer 使用 LAV Video Decoder，但 HWAccel=0。开启 D3D11 GPU 硬解可立降 CPU 占用、"
                "消除 1080P60/4K 卡顿，并避免与实时语音翻译争抢 CPU。",
            ))
        elif lav_hwaccel == 5:
            findings.append(("ok", "LAV 视频解码器已开启 D3D11 硬件加速", "由 GPU 硬解视频流，CPU 占用极低。"))
        else:
            findings.append(("info", f"LAV 硬件解码当前为：{LAV_HWACCEL_LABELS.get(lav_hwaccel, lav_hwaccel)}",
                             "建议切至 D3D11（5）获得 Windows 10/11 最佳延迟与 4K 兼容性。"))

    if has_lav_splitter and lav_net_ms is not None:
        if lav_net_ms >= 3000:
            score -= 20
            findings.append((
                "bad",
                f"LAV 分离器网络分析超时偏高（{lav_net_ms} ms）",
                "过高的 NetworkAnalysisDuration 会拖慢直播流与本地代理流的首帧解析与跳转，建议调优至 500~1200 ms。",
            ))
        else:
            findings.append(("ok", f"LAV 网络流分析延迟合理（{lav_net_ms} ms）",
                             f"当前缓冲队列 {lav_q_mb} MB / {lav_q_pkts} 包。"))

    if ini_path:
        if d3d_fs_ui != "0":
            score -= 15
            findings.append((
                "bad",
                "PotPlayer 启用了 D3D 独占全屏（D3DFullScreenUi!=0）",
                "独占全屏会绕过 Windows 合成器，导致全屏时翻译字幕窗与弹幕窗无法显示，建议设为 0。",
            ))
        else:
            findings.append(("ok", "全屏模式兼容字幕/弹幕浮窗（D3DFullScreenUi=0）",
                             "支持全屏常显双语字幕与直播弹幕，且切屏无黑屏闪烁。"))

        if remember_pos != "1":
            score -= 10
            findings.append(("warn", "未开启记住播放位置（RememberPosition=0）",
                             "开启后点播缓存模式可自动记住上次看到的时间并续播。"))
        else:
            findings.append(("ok", "已开启播放位置记忆（RememberPosition=1）", "支持点播自动续播。"))

    if vren_code == 10:
        findings.append((
            "info",
            "当前渲染器：madVR（发烧级画质）",
            "madVR 电影观感极佳；若看 60 帧直播或笔记本续航时感到风扇响/略延迟，可在 PotPlayer 按 F5 → 视频 → 视频渲染器 "
            "切到「内置 Direct3D 11 视频渲染器」并勾选「D3D11 GPU 超分辨率」开启硬件超分。",
        ))
    elif rtx_vsr:
        findings.append((
            "info",
            f"检测到 {gpu_name}（支持 NVIDIA RTX 超分辨率 & RTX Video HDR）",
            "在 PotPlayer 按 F5 → 视频 → 视频渲染器选「内置 Direct3D 11 视频渲染器」，"
            "并勾选「D3D11 GPU 超分辨率」与「D3D11 GPU RTX Video HDR」，可把 720P/1080P 直播实时 AI 超分至 2K/4K。",
        ))

    rtx_guide = (
        "PotPlayer 进阶画质 3 步（在 PotPlayer 内按 F5 设置，无需第三方插件）：\n"
        "  1. 视频 → 视频渲染器：选「内置 Direct3D 11 视频渲染器」（追求极致电影质感可保持 madVR）；\n"
        "  2. 同页勾选「D3D11 GPU 超分辨率」（RTX 显卡开启 NVIDIA VSR，720P/1080P 直播秒变锐利 2K/4K）与「H/W 处理 D3D11 HDR 输出」；\n"
        "  3. 音频 → 音频渲染器：选「内置 WASAPI 音频渲染器」并勾选「使用共享模式时启用低延迟」减少音画偏移。"
    )

    return {
        "ini_path": str(ini_path) if ini_path else "",
        "ini_encoding": ini_enc,
        "has_lav_video": has_lav_video,
        "has_lav_splitter": has_lav_splitter,
        "has_madvr": has_madvr,
        "video_renderer_code": vren_code,
        "video_renderer_label": vren_label,
        "d3d_fullscreen_ui": d3d_fs_ui,
        "remember_position": remember_pos,
        "preview_thumbnail": preview_thumb,
        "lav_hwaccel": lav_hwaccel,
        "lav_hwaccel_label": LAV_HWACCEL_LABELS.get(lav_hwaccel, str(lav_hwaccel)) if lav_hwaccel is not None else "未使用 LAV",
        "lav_net_analysis_ms": lav_net_ms,
        "lav_queue_mb": lav_q_mb,
        "lav_queue_packets": lav_q_pkts,
        "gpu_name": gpu_name,
        "rtx_vsr_capable": rtx_vsr,
        "potplayer_running": _is_potplayer_running(),
        "has_backup": has_backup,
        "score": max(0, min(100, score)),
        "findings": findings,
        "rtx_guide": rtx_guide,
    }


def apply_preset(preset_key="balanced", pot_exe=None, backup_dir=None, dry_run=False):
    """应用指定调优预设（自动首备原版文件与注册表快照，支持随时还原）。"""
    key = (preset_key or "balanced").strip().lower()
    if key not in PRESETS:
        raise ValueError(f"未知调优预设：{preset_key}（可选：{', '.join(PRESETS)}）")
    preset = PRESETS[key]
    info = inspect_potplayer(pot_exe=pot_exe, backup_dir=backup_dir)
    ini_path = Path(info["ini_path"]) if info["ini_path"] else None
    ini_bak, lav_bak = _backup_paths(ini_path, backup_dir)

    all_changes = []
    if ini_path and ini_path.is_file():
        text, enc, nl = _read_ini_raw(ini_path)
        new_text, ini_changes = _patch_ini_settings(text, preset["pot_ini"], newline=nl)
        all_changes.extend(ini_changes)
        if not dry_run and ini_changes:
            if ini_bak and not ini_bak.exists():
                shutil.copy2(ini_path, ini_bak)
            ini_path.write_bytes(new_text.encode(enc))

    # 仅在系统/PotPlayer 确实安装了 LAV 时写入 LAV 注册表优化
    lav_targets = []
    if info["has_lav_video"]:
        lav_targets.append((r"Software\LAV\Video", preset["lav_video"]))
    if info["has_lav_splitter"]:
        lav_targets.append((r"Software\LAV\Splitter", preset["lav_splitter"]))

    if lav_targets and IS_WINDOWS:
        if not dry_run and lav_bak and not lav_bak.exists():
            lav_bak.parent.mkdir(parents=True, exist_ok=True)
            snap = {}
            for sub, upd in lav_targets:
                cur = _read_lav_reg(sub)
                snap[sub] = {
                    "existed": cur is not None,
                    "values": cur or {},
                    "touched": list(upd.keys()),
                }
            lav_bak.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
        for sub, upd in lav_targets:
            if dry_run:
                cur = _read_lav_reg(sub) or {}
                for k, v in upd.items():
                    iv = int(v) & 0xFFFFFFFF
                    if cur.get(k) != iv:
                        all_changes.append((sub, k, cur.get(k), iv))
            else:
                all_changes.extend(_write_lav_reg(sub, upd))

    return {
        "ok": True,
        "preset": key,
        "preset_name": preset["name"],
        "live_low_latency": bool(preset["live_low_latency"]),
        "changes": all_changes,
        "potplayer_running": info["potplayer_running"],
        "backup_ini": str(ini_bak) if (ini_bak and ini_bak.exists()) else "",
        "backup_lav": str(lav_bak) if (lav_bak and lav_bak.exists()) else "",
    }


def restore_backup(pot_exe=None, backup_dir=None):
    """一键还原首次调优前的原版 PotPlayerMini64.ini 与 LAV 注册表配置。"""
    ini_path = find_potplayer_ini(pot_exe)
    ini_bak, lav_bak = _backup_paths(ini_path, backup_dir)
    restored_ini = False
    restored_lav = 0

    if ini_path and ini_bak and ini_bak.is_file():
        shutil.copy2(ini_bak, ini_path)
        restored_ini = True
    if lav_bak and lav_bak.is_file():
        snap = json.loads(lav_bak.read_text(encoding="utf-8"))
        restored_lav = _restore_lav_reg(snap)

    if not restored_ini and restored_lav == 0:
        return {"ok": False, "msg": "未找到原版备份文件（尚未执行过一键调优）。"}
    return {
        "ok": True,
        "restored_ini": restored_ini,
        "restored_lav_keys": restored_lav,
        "msg": f"已还原原版配置（INI={'已还原' if restored_ini else '未改动'}，LAV 注册表恢复 {restored_lav} 项）。",
    }


def format_report(info: dict) -> str:
    """将体检结果格式化为清晰易读的中文报告（供 CLI 与 GUI 展示）。"""
    lines = [
        f"PotPlayer 性能与画质体检评分：{info['score']} / 100",
        f"配置文件：{info['ini_path'] or '未找到'}" + (f"（编码 {info['ini_encoding']}）" if info.get("ini_encoding") else ""),
        f"当前视频渲染器：{info['video_renderer_label']}",
        f"LAV 视频解码器：{info['lav_hwaccel_label']}"
        + (f"｜LAV 分离器：探流 {info['lav_net_analysis_ms']}ms / 缓冲 {info['lav_queue_mb']}MB"
           if info.get("has_lav_splitter") else ""),
        f"原版安全备份：{'已就绪（可一键还原）' if info.get('has_backup') else '首次应用调优时自动创建'}",
        "",
        "诊断详情：",
    ]
    icon = {"ok": "[OK]", "bad": "[需优化]", "warn": "[注意]", "info": "[提示]"}
    for lv, title, detail in info.get("findings") or []:
        lines.append(f"  {icon.get(lv, '[*]')} {title}")
        lines.append(f"      {detail}")
    lines.append("")
    lines.append(info.get("rtx_guide", ""))
    return "\n".join(lines)
