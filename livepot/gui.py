# -*- coding: utf-8 -*-
"""LivePot 图形界面、首次引导与单实例进程守卫。"""
import atexit
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import asr, bridge, config, env, players, positions, quality, router, theme


def _run_ffmpeg_auto_install_dialog(parent=None):
    """弹窗带进度条一键下载官方 ffmpeg + ffprobe 到 tools\\ 并自检生效。"""
    import tkinter as tk
    from tkinter import messagebox, ttk

    if config.updater is None:
        messagebox.showwarning("无法自动安装", "未加载 updater 模块，请手动下载 ffmpeg.exe 放进 tools\\ 目录。", parent=parent)
        return False

    cancel_ev = threading.Event()
    result = {"ok": False}

    dlg = tk.Toplevel(parent) if parent is not None else tk.Tk()
    dlg.title("自动安装 ffmpeg 到 tools\\")
    dlg.geometry("460x165")
    dlg.resizable(False, False)
    if parent is not None:
        dlg.transient(parent)
        dlg.grab_set()

    frm = ttk.Frame(dlg, padding=14)
    frm.pack(fill="both", expand=True)
    msg_var = tk.StringVar(value="正在准备从官方源下载 ffmpeg essentials（约 80 MB）…")
    ttk.Label(frm, textvariable=msg_var, wraplength=420).pack(anchor="w", pady=(0, 10))
    pb = ttk.Progressbar(frm, mode="indeterminate", length=420)
    pb.pack(fill="x", pady=(0, 12))
    pb.start(12)

    def _cancel():
        cancel_ev.set()
        msg_var.set("正在取消下载…")

    cancel_btn = ttk.Button(frm, text="取消", command=_cancel)
    cancel_btn.pack(side="right")

    def _worker():
        try:
            def _cb(got, total, stage):
                def _ui(g=got, t=total, s=stage):
                    msg_var.set(s)
                    if t > 0 and g <= t:
                        pb.stop()
                        pb.config(mode="determinate", maximum=t, value=g)
                dlg.after(0, _ui)

            res = config.updater.install_ffmpeg_auto(
                config.TOOLS_DIR,
                progress_cb=_cb,
                proxy=config.DEFAULT_PROXY,
                cancel_ev=cancel_ev,
            )
            config.refresh_paths()
            result["ok"] = True
            ver = res.get("version", "ffmpeg ok")

            def _ok(v=ver):
                pb.stop()
                dlg.destroy()
                messagebox.showinfo("ffmpeg 安装完成", f"已自动安装到 tools\\ 并自检通过：\n{v}", parent=parent)

            dlg.after(0, _ok)
        except Exception as exc:
            err_msg = str(exc)

            def _fail(m=err_msg):
                pb.stop()
                dlg.destroy()
                if "取消" not in m:
                    messagebox.showerror("自动安装失败", f"{m}\n\n也可手动把 ffmpeg.exe 放到 tools\\ 目录。", parent=parent)

            dlg.after(0, _fail)

    threading.Thread(target=_worker, daemon=True).start()
    if parent is not None:
        parent.wait_window(dlg)
    else:
        dlg.mainloop()
    return result["ok"]


def first_run_setup():
    """首次运行：缺播放器或 ffmpeg 时引导配置（ffmpeg 支持一键自动下载到 tools\\）。"""
    from tkinter import filedialog, messagebox

    cfg = config._load_config()
    changed = False
    if not config.POTPLAYER and not config.MPV:
        messagebox.showinfo(
            "首次运行 · 1/2",
            "没有找到 PotPlayer（也未检测到 mpv）。\n\n点确定后选择 PotPlayerMini64.exe\n"
            "（一般在 C:\\Program Files\\DAUM\\PotPlayer\\ 下）。\n"
            "不确定就先跳过，装好后再点「检测配置」或切换 mpv。")
        p = filedialog.askopenfilename(
            title="选择 PotPlayerMini64.exe 或 mpv.exe",
            filetypes=[("播放器", "PotPlayer*.exe;mpv.exe"), ("可执行文件", "*.exe"), ("所有文件", "*.*")])
        if p:
            if Path(p).name.lower().startswith("mpv"):
                cfg["mpv"] = p
                cfg["player"] = "mpv"
            else:
                cfg["potplayer"] = p
            changed = True
    if not config.FFMPEG:
        choice = messagebox.askyesnocancel(
            "首次运行 · 2/2（缺少 ffmpeg）",
            "没有找到 ffmpeg（用于虎牙直播换封装、点播缓存与无损录制）。\n\n"
            "• 点「是」：一键从官方源自动下载并安装到本目录 tools\\（推荐，零配置）\n"
            "• 点「否」：手动选择电脑里已有的 ffmpeg.exe\n"
            "• 点「取消」：暂时跳过")
        if choice is True:
            _run_ffmpeg_auto_install_dialog(parent=None)
        elif choice is False:
            p = filedialog.askopenfilename(
                title="选择 ffmpeg.exe",
                filetypes=[("ffmpeg", "ffmpeg.exe"), ("可执行文件", "*.exe"), ("所有文件", "*.*")])
            if p:
                cfg["ffmpeg"] = p
                changed = True
    if changed:
        try:
            config.CFG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            config.refresh_paths()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 单实例 / 旧进程检测（消灭旧 pythonw.exe 窗口残留陷阱）
# ---------------------------------------------------------------------------

_GUI_PID_FILE = config.CACHE_DIR / "livepot_gui.pid"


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
                creationflags=config.NO_WINDOW,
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
                capture_output=True, timeout=5, creationflags=config.NO_WINDOW,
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
        config.CACHE_DIR.mkdir(parents=True, exist_ok=True)
        _GUI_PID_FILE.write_text(
            json.dumps({
                "pid": os.getpid(),
                "version": config.VERSION,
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

    dpi_mode = theme.enable_high_dpi()
    root = tk.Tk()
    root.title(f"{config.APP_TITLE}  v{config.VERSION}")
    _sw = max(1024, root.winfo_screenwidth())
    _sh = max(720, root.winfo_screenheight())
    _init_w = min(1220, max(1060, _sw - 80))
    _init_h = min(880, max(740, _sh - 90))
    root.geometry(f"{_init_w}x{_init_h}")
    root.minsize(1020, 720)

    # 单实例 / 旧进程检测（避免旧版 pythonw 窗口残留导致改动不生效）
    if not force_new:
        others = _find_other_gui_instances()
        if others:
            desc = "\n".join(f"  - PID={o['pid']}（版本：{o['version']}）" for o in others[:5])
            replace = messagebox.askyesno(
                "检测到已有 LivePot 正在运行",
                f"检测到以下 LivePot 窗口仍在运行：\n{desc}\n\n"
                f"点击「是」将关闭旧进程并继续启动当前版本（v{config.VERSION}）；\n"
                "点击「否」将切回已有窗口并退出本次启动。",
                parent=root,
            )
            if not replace:
                if config.win_tray is not None:
                    config.win_tray.bring_window_to_front("LivePot")
                root.destroy()
                return
            for o in others:
                _terminate_pid(o["pid"])
                config.log(f"已关闭旧 LivePot 进程（PID={o['pid']}，版本={o['version']}）。")
    _write_gui_pid()
    atexit.register(_clear_gui_pid)

    first_run_setup()

    style = ttk.Style(root)
    cur_theme = {"name": str(config._ui_cfg().get("theme") or "light").lower()}
    if cur_theme["name"] not in theme.THEMES:
        cur_theme["name"] = "light"

    # 状态提示
    status_var = tk.StringVar(value=f"v{config.VERSION} · PID={os.getpid()}　PotPlayer：{'已找到' if config.POTPLAYER else '未找到'}"
                                    f"　ffmpeg：{'已找到' if config.FFMPEG else '未找到'}")

    # --- 链接输入 ---
    top = ttk.Frame(root, padding=(12, 10))
    top.pack(fill="x")
    ttk.Label(top, text="链接/口令：").pack(side="left")
    url_var = tk.StringVar()
    url_entry = ttk.Entry(top, textvariable=url_var)
    url_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
    paste_btn = ttk.Button(top, text="粘贴")
    paste_btn.pack(side="left", padx=(0, 4))
    paste_play_btn = ttk.Button(top, text="⚡ 粘贴并秒播")
    paste_play_btn.pack(side="left", padx=(0, 6))
    proxy_var = tk.BooleanVar(value=False)
    ttk.Checkbutton(top, text="走代理（海外）", variable=proxy_var).pack(side="left", padx=(0, 6))
    fetch_btn = ttk.Button(top, text="获取画质")
    fetch_btn.pack(side="left", padx=(0, 4))
    queue_btn = ttk.Button(top, text="队列连播…")
    queue_btn.pack(side="left", padx=(0, 4))
    split_btn = ttk.Button(top, text="📺 分屏")
    split_btn.pack(side="left", padx=(0, 4))
    theme_btn = ttk.Button(
        top,
        text=("☀️ 浅色" if cur_theme["name"] == "dark" else "🌙 深色"),
        width=7,
    )
    theme_btn.pack(side="left")

    # --- 登录 Cookie / 本机配置 ---
    opt = ttk.Frame(root, padding=(12, 0, 12, 6))
    opt.pack(fill="x")
    ttk.Label(opt, text="Cookie：").pack(side="left")
    _ck = (config._load_config().get("cookies") or {})
    _ck_init = "cookies.txt" if _ck.get("file") else (_ck.get("browser") or "不用")
    cookie_var = tk.StringVar(value=_ck_init)
    cookie_box = ttk.Combobox(opt, textvariable=cookie_var, width=10,
                              state="readonly",
                              values=["不用", "cookies.txt", "edge", "chrome",
                                      "firefox", "brave", "opera"])
    cookie_box.pack(side="left", padx=(0, 6))
    pick_ck_btn = ttk.Button(opt, text="选 cookies.txt")
    pick_ck_btn.pack(side="left", padx=(0, 4))
    check_login_btn = ttk.Button(opt, text="验证登录")
    check_login_btn.pack(side="left", padx=(0, 4))
    qr_btn = ttk.Button(opt, text="扫码登录")
    qr_btn.pack(side="left", padx=(0, 8))
    ttk.Label(opt, text="点播：").pack(side="left")
    _vm = str(config._load_config().get("vod_mode") or "stream").lower()
    _vod_mode_labels = {
        "stream": "极速秒开（边播可拖）",
        "cache": "先下载（离线缓存+续播）",
        "pipe": "边下边播（管道兜底）",
    }
    vod_var = tk.StringVar(value=_vod_mode_labels.get(_vm, _vod_mode_labels["stream"]))
    vod_box = ttk.Combobox(opt, textvariable=vod_var, width=16, state="readonly",
                           values=list(_vod_mode_labels.values()))
    vod_box.pack(side="left", padx=(0, 6))
    ttk.Label(opt, text="引擎：").pack(side="left")
    _pb_init = "mpv" if config.player_backend() == "mpv" else "PotPlayer"
    player_var = tk.StringVar(value=_pb_init)
    player_box = ttk.Combobox(opt, textvariable=player_var, width=9, state="readonly",
                              values=["PotPlayer", "mpv"])
    player_box.pack(side="left", padx=(0, 6))
    diag_btn = ttk.Button(opt, text="检测配置")
    diag_btn.pack(side="right")
    tune_pot_btn = ttk.Button(opt, text="🎛 调优")
    tune_pot_btn.pack(side="right", padx=(0, 5))

    # --- 画质列表（含 B站多P/番剧选集 与 视频章节直跳行）---
    qual_frame = ttk.LabelFrame(root, text="画质（默认自动）", padding=6)
    qual_frame.pack(fill="x", padx=12, pady=(0, 6))
    part_row = ttk.Frame(qual_frame)
    part_row.pack(fill="x", pady=(0, 4))
    part_label_var = tk.StringVar(value="选集/章节（多P、番剧或章节视频自动启用）：")
    ttk.Label(part_row, textvariable=part_label_var).pack(side="left")
    part_var = tk.StringVar(value="（单集视频）")
    part_box = ttk.Combobox(part_row, textvariable=part_var, state="disabled")
    part_box.pack(side="left", fill="x", expand=True, padx=(6, 6))
    auto_next_var = tk.BooleanVar(value=False)
    auto_next_chk = ttk.Checkbutton(part_row, text="自动连播", variable=auto_next_var, state="disabled")
    auto_next_chk.pack(side="left")
    bili_parts_items = []  # [{"page","part","label","url"}]
    chapters_items = []    # [{"index","title","start_time","end_time","hms","label"}]
    selected_seek = {"sec": 0.0}
    play_session = {"id": 0}
    qual_list = tk.Listbox(qual_frame, height=4, selectmode="single",
                           font=("Microsoft YaHei UI", 10))
    qual_list.pack(fill="x")
    quality_items = []  # [{"name","label"}]

    # --- 播放与实时覆盖层（双行精简排版，125%/150% DPI 零裁切）---
    play_frame = ttk.Frame(root, padding=(12, 0))
    play_frame.pack(fill="x")
    play_row1 = ttk.Frame(play_frame)
    play_row1.pack(fill="x", pady=(0, 4))
    play_btn = ttk.Button(play_row1, text=f"▶ 用 {_pb_init} 播放", width=20)
    play_btn.pack(side="left")
    _tcfg_init = config._translate_cfg()
    translate_var = tk.BooleanVar(value=bool(_tcfg_init.get("enabled", False)))
    translate_chk = ttk.Checkbutton(play_row1, text="实时翻译（英→中）", variable=translate_var)
    translate_chk.pack(side="left", padx=(10, 6))
    danmaku_var = tk.BooleanVar(value=bool(config._ui_cfg().get("danmaku_enabled", False)))
    danmaku_chk = ttk.Checkbutton(play_row1, text="直播弹幕", variable=danmaku_var)
    danmaku_chk.pack(side="left", padx=(0, 6))
    hud_var = tk.BooleanVar(value=bool(config._ui_cfg().get("hud_enabled", True)))
    hud_chk = ttk.Checkbutton(play_row1, text="全屏悬浮条", variable=hud_var)
    hud_chk.pack(side="left", padx=(0, 8))
    info_var = tk.StringVar(value="")
    ttk.Label(play_row1, textvariable=info_var, foreground="#666").pack(side="left", padx=4)

    play_row2 = ttk.Frame(play_frame)
    play_row2.pack(fill="x", pady=(0, 8))
    translate_cfg_btn = ttk.Button(play_row2, text="翻译设置…")
    translate_cfg_btn.pack(side="left", padx=(0, 5))
    danmaku_cfg_btn = ttk.Button(play_row2, text="弹幕设置…")
    danmaku_cfg_btn.pack(side="left", padx=(0, 5))
    export_srt_btn = ttk.Button(play_row2, text="导出双语SRT")
    export_srt_btn.pack(side="left", padx=(0, 5))
    rec_btn = ttk.Button(play_row2, text="● 录制直播")
    rec_btn.pack(side="left", padx=(0, 5))
    stop_cap_btn = ttk.Button(play_row2, text="停止字幕")
    stop_cap_btn.pack(side="left", padx=(0, 5))
    unlock_ct_btn = ttk.Button(play_row2, text="解除穿透")
    unlock_ct_btn.pack(side="left", padx=(0, 5))
    ext_btn = ttk.Button(play_row2, text="🧩 浏览器扩展")
    ext_btn.pack(side="right")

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
    monitor_var = tk.BooleanVar(value=bool(config._ui_cfg().get("live_monitor_enabled", False)))
    monitor_chk = ttk.Checkbutton(fav_btns, text="后台开播提醒", variable=monitor_var)
    monitor_chk.pack(side="left", padx=(0, 4))
    auto_rec_var = tk.BooleanVar(value=bool(config._ui_cfg().get("auto_record_on_live", False)))
    auto_rec_chk = ttk.Checkbutton(fav_btns, text="开播自动录制", variable=auto_rec_var)
    auto_rec_chk.pack(side="left", padx=(0, 6))
    del_fav_btn = ttk.Button(fav_btns, text="删除收藏")
    del_fav_btn.pack(side="left", padx=(0, 6))
    shortcut_btn = ttk.Button(fav_btns, text="生成桌面快捷方式")
    shortcut_btn.pack(side="left")
    export_fav_btn = ttk.Button(fav_btns, text="导出收藏")
    export_fav_btn.pack(side="right", padx=(6, 0))
    import_fav_btn = ttk.Button(fav_btns, text="导入收藏")
    import_fav_btn.pack(side="right")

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

    # --- 日志区（双行实用工具栏，高 DPI 零裁切）---
    log_frame = ttk.LabelFrame(root, text="日志与系统工具", padding=6)
    log_frame.pack(fill="x", padx=12, pady=(0, 4))
    log_bar = ttk.Frame(log_frame)
    log_bar.pack(fill="x", pady=(0, 4))
    log_copy_btn = ttk.Button(log_bar, text="复制日志")
    log_copy_btn.pack(side="left", padx=(0, 4))
    log_open_btn = ttk.Button(log_bar, text="run.log")
    log_open_btn.pack(side="left", padx=(0, 4))
    log_clear_btn = ttk.Button(log_bar, text="清屏")
    log_clear_btn.pack(side="left", padx=(0, 4))
    open_cache_btn = ttk.Button(log_bar, text="缓存目录")
    open_cache_btn.pack(side="left", padx=(0, 4))
    open_rec_btn = ttk.Button(log_bar, text="录制目录")
    open_rec_btn.pack(side="left", padx=(0, 4))
    clean_cache_btn = ttk.Button(log_bar, text="清缓存")
    clean_cache_btn.pack(side="left", padx=(0, 4))
    doctor_btn = ttk.Button(log_bar, text="全项体检")
    doctor_btn.pack(side="left", padx=(0, 4))
    bench_btn = ttk.Button(log_bar, text="线路测速")
    bench_btn.pack(side="left", padx=(0, 4))
    stats_btn = ttk.Button(log_bar, text="统计")
    stats_btn.pack(side="left", padx=(0, 4))
    upd_btn = ttk.Button(log_bar, text="检查更新")
    upd_btn.pack(side="left")

    log_bar2 = ttk.Frame(log_frame)
    log_bar2.pack(fill="x", pady=(0, 4))
    _ucfg_init = config._ui_cfg()
    tray_min_var = tk.BooleanVar(value=bool(_ucfg_init.get("minimize_to_tray", False)))
    hotkey_var = tk.BooleanVar(value=bool(_ucfg_init.get("hotkey_enabled", False)))
    tray_chk = ttk.Checkbutton(log_bar2, text="最小化到托盘", variable=tray_min_var)
    tray_chk.pack(side="left", padx=(0, 12))
    hotkey_chk = ttk.Checkbutton(log_bar2, text="全局热键 Ctrl+Alt+P 播剪贴板", variable=hotkey_var)
    hotkey_chk.pack(side="left", padx=(0, 12))
    bridge_pill_var = tk.StringVar(value="扩展桥：启动中…")
    ttk.Label(log_bar2, textvariable=bridge_pill_var, foreground="#64748B",
              font=("Microsoft YaHei UI", 9)).pack(side="right")

    log_text = tk.Text(log_frame, height=5, state="disabled", wrap="word",
                       font=("Consolas", 9))
    log_text.pack(fill="x")

    ttk.Label(root, textvariable=status_var, foreground="#888",
              font=("Microsoft YaHei UI", 9)).pack(anchor="w", padx=12, pady=(0, 4))

    # --- 状态 ---
    favorites = positions.load_favorites()
    filtered_favorites = []
    fav_live_status = {}  # {url: live_radar status dict}
    history_items = positions.load_history()
    last_meta_cache = {"title": "", "author": "", "url": ""}
    last_clip_seen = {"url": ""}
    tray_holder = {"ctrl": None}
    caption_state = {"ctrl": None, "win": None, "stop": threading.Event()}
    def _apply_current_theme():
        theme.apply_theme(root, cur_theme["name"], style=style)
        theme_btn.config(text=("☀️ 浅色" if cur_theme["name"] == "dark" else "🌙 深色"))

    def _toggle_theme():
        cur_theme["name"] = "light" if cur_theme["name"] == "dark" else "dark"
        _apply_current_theme()
        ucfg = config._ui_cfg()
        ucfg["theme"] = cur_theme["name"]
        try:
            config._save_ui_cfg(ucfg)
        except Exception:
            pass
        config.log(f"界面主题已切换为：{'深色模式' if cur_theme['name'] == 'dark' else '浅色模式'}（DPI={dpi_mode}）。")

    def _open_pot_tuner_dialog():
        if config.potplayer_tuner is None:
            messagebox.showwarning("播放器调优", "未加载 potplayer_tuner 模块。", parent=root)
            return
        dlg = tk.Toplevel(root)
        dlg.title("PotPlayer 画质、硬解与低延迟调优中心")
        dlg.geometry("780x620")
        dlg.transient(root)
        dlg.grab_set()
        frm = ttk.Frame(dlg, padding=12)
        frm.pack(fill="both", expand=True)

        gpu_name = ((env.probe_env(force=False, with_speed=False).get("hardware") or {}).get("gpu") or "")
        score_var = tk.StringVar(value="正在体检 PotPlayer 配置…")
        ttk.Label(frm, textvariable=score_var, font=("Microsoft YaHei UI", 11, "bold")).pack(anchor="w", pady=(0, 6))

        rep_txt = tk.Text(frm, height=16, wrap="word", font=("Microsoft YaHei UI", 9))
        rep_txt.pack(fill="both", expand=True, pady=(0, 8))

        cur_preset_var = tk.StringVar(value=str(config._ui_cfg().get("pot_preset") or "balanced"))
        preset_frame = ttk.LabelFrame(frm, text="一键安全调优预设（首次自动永久备份原版配置，随时可一键还原）", padding=8)
        preset_frame.pack(fill="x", pady=(0, 8))
        preset_btns = ttk.Frame(preset_frame)
        preset_btns.pack(fill="x")

        latest_info = {"data": None}

        def _refresh_report():
            info = config.potplayer_tuner.inspect_potplayer(
                pot_exe=config.POTPLAYER, gpu_name=gpu_name, backup_dir=config.CACHE_DIR
            )
            latest_info["data"] = info
            score_var.set(
                f"PotPlayer 性能与画质体检：{info['score']} / 100  ·  "
                f"硬解：{info['lav_hwaccel_label']}  ·  渲染器：{info['video_renderer_label']}"
            )
            rep_txt.config(state="normal")
            rep_txt.delete("1.0", "end")
            rep_txt.insert("1.0", config.potplayer_tuner.format_report(info))
            rep_txt.config(state="disabled")

        def _apply(pkey):
            info = latest_info.get("data") or {}
            if info.get("potplayer_running"):
                if not messagebox.askyesno(
                    "PotPlayer 正在运行",
                    "检测到 PotPlayer 正在运行。为了避免 PotPlayer 退出时覆盖刚写入的 INI 配置，\n"
                    "建议先关闭 PotPlayer 再应用调优。\n\n是否仍要立即写入？",
                    parent=dlg,
                ):
                    return
            try:
                res = config.potplayer_tuner.apply_preset(
                    pkey, pot_exe=config.POTPLAYER, backup_dir=config.CACHE_DIR
                )
                ucfg = config._ui_cfg()
                ucfg["live_low_latency"] = res["live_low_latency"]
                ucfg["pot_preset"] = pkey
                config._save_ui_cfg(ucfg)
                cur_preset_var.set(pkey)
                config.log(f"PotPlayer 调优已应用：{res['preset_name']}（更新 {len(res['changes'])} 项）")
                _refresh_report()
                msg = f"已应用「{res['preset_name']}」\n共更新 {len(res['changes'])} 项配置，原版配置已安全备份。"
                if res.get("potplayer_running"):
                    msg += "\n\n请重启 PotPlayer 以生效。"
                messagebox.showinfo("调优完成", msg, parent=dlg)
            except Exception as exc:
                messagebox.showerror("调优失败", str(exc), parent=dlg)

        def _restore():
            if not messagebox.askyesno("还原原版配置", "确认还原首次调优前的原版 PotPlayerMini64.ini 与 LAV 注册表配置吗？", parent=dlg):
                return
            res = config.potplayer_tuner.restore_backup(
                pot_exe=config.POTPLAYER, backup_dir=config.CACHE_DIR
            )
            config.log(res["msg"])
            _refresh_report()
            if res.get("ok"):
                messagebox.showinfo("已还原", res["msg"], parent=dlg)
            else:
                messagebox.showwarning("提示", res["msg"], parent=dlg)

        def _copy_guide():
            g = (latest_info.get("data") or {}).get("rtx_guide") or ""
            if g:
                try:
                    root.clipboard_clear()
                    root.clipboard_append(g)
                    status_var.set("已复制 PotPlayer RTX 超分辨率 3 步指南到剪贴板")
                except Exception:
                    pass

        ttk.Button(preset_btns, text="⚖️ 均衡推荐（D3D11硬解+800ms）",
                   command=lambda: _apply("balanced")).pack(side="left", padx=(0, 6))
        ttk.Button(preset_btns, text="⚡ 电竞直播低延迟（500ms）",
                   command=lambda: _apply("lowlatency")).pack(side="left", padx=(0, 6))
        ttk.Button(preset_btns, text="🎬 影院 4K 高画质（512MB缓冲）",
                   command=lambda: _apply("quality")).pack(side="left")

        bot = ttk.Frame(frm)
        bot.pack(fill="x")
        ttk.Button(bot, text="↩ 还原原版配置", command=_restore).pack(side="left")
        def _repair_audio():
            try:
                from .audio import repair_player_audio
                result = repair_player_audio(config.POTPLAYER, config.CACHE_DIR)
                config.log(f"音量修复完成：{result}")
                message = "已恢复播放器应用音量。" if result["runtime"] else "已检查音量设置。"
                if result["restart_required"]:
                    message += "\n请退出 PotPlayer 后再点击一次，以关闭混响和旧音量规格化。"
                else:
                    message += "\n已关闭混响和旧音量规格化，原配置已备份。"
                messagebox.showinfo("音量修复", message, parent=dlg)
            except Exception as exc:
                messagebox.showerror("音量修复", str(exc), parent=dlg)
        ttk.Button(bot, text="🔊 修复音量偏小", command=_repair_audio).pack(side="left", padx=(6, 0))
        ttk.Button(bot, text="📋 复制 RTX 超分 3 步指南", command=_copy_guide).pack(side="left", padx=(6, 0))
        ttk.Button(bot, text="关闭", command=dlg.destroy).pack(side="right")

        _refresh_report()
        theme.apply_theme(root, cur_theme["name"], style=style)

    def _show_watch_stats():
        st = positions.compute_watch_stats()
        config.log("观看统计：" + st["report"].replace("\n", " | "))
        messagebox.showinfo("观看与存储统计", st["report"], parent=root)

    def _start_self_update_dialog(rel_url):
        if config.updater is None:
            import webbrowser
            webbrowser.open(rel_url)
            return
        if not getattr(sys, "frozen", False):
            if messagebox.askyesno(
                "源码版一键更新",
                "当前为源码运行模式。\n\n点「是」执行安全快进拉取（git pull --ff-only）；\n点「否」打开 GitHub Releases 页面。",
                parent=root,
            ):
                def _pull_w():
                    r = config.updater.git_pull_update(config.BASE)
                    root.after(0, lambda res=r: messagebox.showinfo("源码更新结果", res["msg"], parent=root))
                threading.Thread(target=_pull_w, daemon=True).start()
            else:
                import webbrowser
                webbrowser.open(rel_url)
            return

        cancel_ev = threading.Event()
        dlg = tk.Toplevel(root)
        dlg.title("LivePot 一键安全升级（SHA-256 校验）")
        dlg.geometry("480x170")
        dlg.resizable(False, False)
        dlg.transient(root)
        dlg.grab_set()
        frm = ttk.Frame(dlg, padding=14)
        frm.pack(fill="both", expand=True)
        u_msg = tk.StringVar(value="正在获取最新 Release 资产与官方 SHA256SUMS.txt…")
        ttk.Label(frm, textvariable=u_msg, wraplength=440).pack(anchor="w", pady=(0, 10))
        pb = ttk.Progressbar(frm, mode="indeterminate", length=440)
        pb.pack(fill="x", pady=(0, 12))
        pb.start(12)
        ttk.Button(frm, text="取消", command=lambda: (cancel_ev.set(), u_msg.set("正在取消…"))).pack(side="right")

        def _upd_worker():
            try:
                rel = config.updater.fetch_latest_release(proxy=config.DEFAULT_PROXY)
                is_lite = (config.asr_engine is None)

                def _cb(got, tot, stage):
                    def _ui(g=got, t=tot, s=stage):
                        u_msg.set(s)
                        if t > 0 and g <= t:
                            pb.stop()
                            pb.config(mode="determinate", maximum=t, value=g)
                    dlg.after(0, _ui)

                st = config.updater.download_and_stage_update(
                    rel,
                    config.CACHE_DIR / "_update_stage",
                    is_lite=is_lite,
                    progress_cb=_cb,
                    proxy=config.DEFAULT_PROXY,
                    cancel_ev=cancel_ev,
                )

                def _apply_now(info=st):
                    pb.stop()
                    dlg.destroy()
                    config.log(f"新版本 v{info['version']} SHA-256 校验通过（{info['sha256'][:16]}…），即将重启升级。")
                    config.updater.launch_staged_update(info["payload_dir"], config.BASE)
                    _on_main_close()

                dlg.after(0, _apply_now)
            except Exception as exc:
                err_msg = str(exc)

                def _fail(m=err_msg):
                    pb.stop()
                    dlg.destroy()
                    if "取消" not in m:
                        if messagebox.askyesno("自动升级失败", f"{m}\n\n是否改用浏览器打开发布页手动下载？", parent=root):
                            import webbrowser
                            webbrowser.open(rel_url)

                dlg.after(0, _fail)

        threading.Thread(target=_upd_worker, daemon=True).start()
        theme.apply_theme(root, cur_theme["name"], style=style)

    def _check_updates_gui():
        upd_btn.config(state="disabled")
        status_var.set("正在检查 GitHub / Gitee 新版本…")

        def worker():
            res = env.check_for_updates(timeout=5.0)

            def _done():
                upd_btn.config(state="normal")
                status_var.set(res["msg"].splitlines()[0])
                config.log("检查更新：" + res["msg"].replace("\n", " | "))
                if res.get("has_update"):
                    ans = messagebox.askyesnocancel(
                        "发现新版本",
                        res["msg"] + "\n\n• 点「是」：⚡ 一键自动升级（SHA-256 严格校验，保留全部个人配置）\n"
                        "• 点「否」：用浏览器打开发布页查看\n• 点「取消」：暂不升级",
                        parent=root,
                    )
                    if ans is True:
                        _start_self_update_dialog(res["release_url"])
                    elif ans is False:
                        try:
                            import webbrowser
                            webbrowser.open(res["release_url"])
                        except Exception:
                            pass
                else:
                    messagebox.showinfo("版本检查", res["msg"], parent=root)

            root.after(0, _done)

        threading.Thread(target=worker, daemon=True).start()

    def _open_split_dialog():
        dlg = tk.Toplevel(root)
        dlg.title("赛事多视角 · 左右分屏同看")
        dlg.geometry("620x250")
        dlg.transient(root)
        dlg.grab_set()
        frm = ttk.Frame(dlg, padding=14)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text="同时拉起两个 PotPlayer 窗口并自动按屏幕工作区左右 50% 精确贴边（支持主舞台 + 副视角/二路解说）：").pack(anchor="w", pady=(0, 10))

        fav_opts = [f"{it.get('name','')} | {it.get('url','')}" for it in favorites if it.get("url")]
        l_var = tk.StringVar(value=url_var.get().strip())
        r_var = tk.StringVar()

        row1 = ttk.Frame(frm)
        row1.pack(fill="x", pady=(0, 8))
        ttk.Label(row1, text="左屏链接：", width=10).pack(side="left")
        cb_l = ttk.Combobox(row1, textvariable=l_var, values=fav_opts)
        cb_l.pack(side="left", fill="x", expand=True)

        row2 = ttk.Frame(frm)
        row2.pack(fill="x", pady=(0, 10))
        ttk.Label(row2, text="右屏链接：", width=10).pack(side="left")
        cb_r = ttk.Combobox(row2, textvariable=r_var, values=fav_opts)
        cb_r.pack(side="left", fill="x", expand=True)

        def _extract_val(s):
            s = (s or "").strip()
            if " | http" in s:
                return s.rsplit(" | ", 1)[-1].strip()
            return s

        def _go_split():
            u1 = _extract_val(l_var.get())
            u2 = _extract_val(r_var.get())
            if not u1 or not u2:
                messagebox.showwarning("提示", "请分别填写或选择左屏和右屏两条链接。", parent=dlg)
                return
            q = _selected_quality()
            dlg.destroy()
            config.log(f"启动左右分屏同看：左={u1} ｜ 右={u2}（画质={q}）")

            def _w():
                try:
                    players.play_split_screen(u1, u2, quality_name=q)
                except Exception as exc:
                    err_msg = str(exc)
                    config.log(f"分屏启动失败：{err_msg}")
                    root.after(0, lambda m=err_msg: messagebox.showerror("分屏启动失败", m))

            threading.Thread(target=_w, daemon=True).start()

        bar = ttk.Frame(frm)
        bar.pack(fill="x", pady=(6, 0))
        ttk.Button(bar, text="取消", command=dlg.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(bar, text="⚡ 左右分屏同看", command=_go_split).pack(side="right")
        theme.apply_theme(root, cur_theme["name"], style=style)

    def _do_bench():
        bench_btn.config(state="disabled")
        status_var.set("正在并发测速各平台线路延迟…")

        def worker():
            res = env.run_bench(timeout=4.0)

            def _done():
                bench_btn.config(state="normal")
                status_var.set(f"线路测速完成（耗时 {res['total_ms']:.0f} ms）")
                config.log("线路测速：\n" + res["report"])
                messagebox.showinfo("全平台线路延迟测速", res["report"], parent=root)

            root.after(0, _done)

        threading.Thread(target=worker, daemon=True).start()

    custom_queue_state = {"urls": [], "idx": -1, "active": False}

    def _open_queue_dialog():
        dlg = tk.Toplevel(root)
        dlg.title("跨平台自定义队列连播")
        dlg.geometry("540x360")
        dlg.transient(root)
        dlg.grab_set()
        frm = ttk.Frame(dlg, padding=12)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text="每行粘贴一个视频/直播链接（支持 B站 / YouTube / 抖音 混排及手机分享口令）：").pack(anchor="w", pady=(0, 6))
        q_txt = tk.Text(frm, height=12, font=("Consolas", 9))
        q_txt.pack(fill="both", expand=True, pady=(0, 8))
        if custom_queue_state["urls"]:
            q_txt.insert("1.0", "\n".join(custom_queue_state["urls"]))

        def _load_file():
            from tkinter import filedialog
            p = filedialog.askopenfilename(title="选择链接列表文件", filetypes=[("文本文件", "*.txt"), ("所有文件", "*.*")], parent=dlg)
            if p:
                urls = positions.load_queue_urls(p)
                if urls:
                    q_txt.delete("1.0", "end")
                    q_txt.insert("1.0", "\n".join(urls))

        def _start_queue():
            urls = positions.load_queue_urls(q_txt.get("1.0", "end").splitlines())
            if not urls:
                messagebox.showwarning("提示", "未识别到有效链接。", parent=dlg)
                return
            custom_queue_state["urls"] = urls
            custom_queue_state["idx"] = 0
            custom_queue_state["active"] = True
            dlg.destroy()
            first = urls[0]
            url_var.set(first)
            config.log(f"开始跨平台队列连播（共 {len(urls)} 条）：[1/{len(urls)}] {first}")
            _do_play(first, _selected_quality())

        bar = ttk.Frame(frm)
        bar.pack(fill="x")
        ttk.Button(bar, text="从 .txt 导入…", command=_load_file).pack(side="left")
        ttk.Button(bar, text="取消", command=dlg.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(bar, text="▶ 开始顺序连播", command=_start_queue).pack(side="right")
        theme.apply_theme(root, cur_theme["name"], style=style)

    danmaku_state = {"ctrl": None, "win": None, "rec": None}
    rec_state = {"rec": None, "stop": threading.Event()}
    live_monitor_state = {"mon": None}
    hud_state = {"bar": None, "rec_text": ""}

    def _sync_hud_state(playing=None, platform=None, quality_name=None, title=None, rec_text=None):
        if rec_text is not None:
            hud_state["rec_text"] = rec_text
        bar = hud_state.get("bar")
        if bar is None:
            return
        media = players.get_last_media() or {}
        is_play = (not config._play_done.is_set()) if playing is None else bool(playing)
        plat = platform if platform is not None else router.platform_name(media.get("platform") or "")
        qual = quality_name if quality_name is not None else (media.get("quality") or "")
        ttl = title if title is not None else (last_meta_cache.get("author") or last_meta_cache.get("title") or "")
        is_rec = bool(rec_state.get("rec") is not None and rec_state["rec"].is_running)
        bar.update_state(
            playing=is_play,
            platform=plat,
            quality=qual,
            title=ttl,
            translating=bool(caption_state.get("win") is not None),
            danmaku=bool(danmaku_state.get("win") is not None),
            recording=is_rec,
            rec_text=hud_state.get("rec_text", "") if is_rec else "",
        )

    def _hud_get_channels():
        out = []
        ordered = list(favorites)
        if fav_live_status:
            ordered.sort(key=lambda it: 0 if (fav_live_status.get(it.get("url", "")) or {}).get("live") is True else 1)
        for it in ordered[:8]:
            st = fav_live_status.get(it.get("url", "")) or {}
            is_live = st.get("live") is True
            prefix = "🟢 " if is_live else "☆ "
            ttl = f" · {st['title'][:14]}" if is_live and st.get("title") else ""
            out.append({
                "label": f"{prefix}{it.get('name', '收藏')}{ttl}",
                "url": it.get("url", ""),
                "quality": it.get("quality", "smart"),
                "proxy": bool(it.get("proxy")),
                "live": is_live,
            })
        hist = positions.load_history()[:5]
        if out and hist:
            out.append({"sep": True})
        for h in hist:
            pname = router.platform_name(h.get("platform") or "")
            ttl = (h.get("author") or h.get("title") or h.get("url", ""))[:22]
            out.append({
                "label": f"⏱ [{pname}] {ttl}",
                "url": h.get("url", ""),
                "quality": h.get("quality", "smart"),
                "proxy": bool(h.get("proxy")),
                "live": False,
            })
        return out

    def _hud_toggle_translate():
        if caption_state.get("win") is not None:
            translate_var.set(False)
            _stop_caption(silent=False)
        else:
            translate_var.set(True)
            _save_translate_toggle()
            if not config._play_done.is_set() and players.get_last_media():
                _start_caption_for_gui()
        _sync_hud_state()

    def _hud_toggle_danmaku():
        if danmaku_state.get("win") is not None:
            danmaku_var.set(False)
            _stop_danmaku(silent=False)
        else:
            danmaku_var.set(True)
            _save_danmaku_toggle()
            media = players.get_last_media() or {}
            src_u = media.get("source_url") or url_var.get().strip()
            if src_u and not config._play_done.is_set():
                _start_danmaku_for_gui(src_u)
        _sync_hud_state()

    def _hud_switch_channel(item):
        u = (item or {}).get("url") or ""
        if not u:
            return
        url_var.set(u)
        proxy_var.set(bool(item.get("proxy")))
        _do_play(u, item.get("quality") or "smart")

    def _take_bilingual_screenshot(_event=None):
        if config.hud_bar is None or not hasattr(config.hud_bar, "capture_annotated_screenshot"):
            config.log("未加载截图模块。")
            return
        cap_win = caption_state.get("win")
        en_s, zh_s = "", ""
        if cap_win is not None:
            try:
                en_s = getattr(cap_win, "_last_en", "") or ""
                zh_s = getattr(cap_win, "_last_zh", "") or ""
            except Exception:
                pass
        ttl = last_meta_cache.get("author") or last_meta_cache.get("title") or ""

        def _cap_job():
            try:
                res = config.hud_bar.capture_annotated_screenshot(
                    config.RECORDINGS_DIR / "screenshots",
                    caption_en=en_s,
                    caption_zh=zh_s,
                    title=ttl,
                    copy_clipboard=True,
                )
                clip_tip = "并已复制到剪贴板（可直接 Ctrl+V 发图）" if res.get("copied") else ""
                msg = f"📸 截屏已保存：{Path(res['path']).name} {clip_tip}".strip()
                config.log(msg + f"（路径：{res['path']}）")
                root.after(0, lambda m=msg: status_var.set(m))
                if tray_holder.get("ctrl"):
                    tray_holder["ctrl"].notify("LivePot 截屏完成", msg)
            except Exception as exc:
                err_msg = str(exc)
                config.log(f"截屏失败：{err_msg}")
                root.after(0, lambda m=err_msg: status_var.set(f"截屏失败：{m}"))

        # 稍微延后 120ms 让点击菜单收起，避免菜单残影入镜
        root.after(120, lambda: threading.Thread(target=_cap_job, daemon=True).start())

    def _ensure_hud_bar(expand_now=False):
        if config.hud_bar is None:
            return None
        bar = hud_state.get("bar")
        if bar is None or not hasattr(bar, "is_open") or getattr(bar, "_closed", False):
            bar = config.hud_bar.FullscreenHudBar(
                parent=root,
                on_toggle_translate=lambda: root.after(0, _hud_toggle_translate),
                on_toggle_danmaku=lambda: root.after(0, _hud_toggle_danmaku),
                on_toggle_record=lambda: root.after(0, _toggle_recording),
                on_screenshot=lambda: root.after(0, _take_bilingual_screenshot),
                on_switch_channel=lambda it: root.after(0, lambda x=it: _hud_switch_channel(x)),
                get_channels=_hud_get_channels,
                on_show_main=lambda: root.after(0, _show_main_window),
                on_close=lambda: root.after(0, _hide_hud_bar),
                pinned=False,
            )
            hud_state["bar"] = bar
        else:
            bar.show()
        _sync_hud_state()
        if expand_now:
            bar.expand()
        return bar

    def _hide_hud_bar():
        bar = hud_state.get("bar")
        if bar is not None:
            try:
                bar.hide()
            except Exception:
                pass

    def _close_hud_bar():
        bar = hud_state.get("bar")
        hud_state["bar"] = None
        if bar is not None:
            try:
                bar.close()
            except Exception:
                pass

    def _toggle_hud_setting():
        en = bool(hud_var.get())
        ucfg = config._ui_cfg()
        ucfg["hud_enabled"] = en
        try:
            config._save_ui_cfg(ucfg)
        except Exception:
            pass
        if not en:
            _hide_hud_bar()
            config.log("全屏悬浮控制条已关闭。")
        else:
            config.log("全屏悬浮控制条已开启（播放时自动停靠屏幕正上方，鼠标移至顶部边缘展开，支持翻译/弹幕/录制/换台）。")
            if not config._play_done.is_set() and players.get_last_media():
                _ensure_hud_bar(expand_now=True)

    def _open_extension_guide():
        ext_dir = config.BASE / "browser-extension"
        dlg = tk.Toplevel(root)
        dlg.title("Chrome / Edge 浏览器扩展 2.0 安装引导")
        dlg.geometry("560x360")
        dlg.resizable(False, False)
        dlg.transient(root)
        dlg.grab_set()
        frm = ttk.Frame(dlg, padding=14)
        frm.pack(fill="both", expand=True)

        bs = bridge_holder.get("srv")
        b_status = f"● 本机唤起桥运行中：http://127.0.0.1:{bs.actual_port}" if bs else "○ 本机唤起桥未启动（端口 17866 可能被占用）"
        ttk.Label(frm, text=b_status, font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w", pady=(0, 8))

        guide = (
            "安装后可在任意网页（含不知名第三方视频站）按 Alt+Shift+P、点图标或右键一键投进 PotPlayer，\n"
            "并支持「🔍 嗅探本页流」「📺 两步左右分屏」「● 远程无损录制」：\n\n"
            "1. 复制下方扩展页地址，粘贴到 Edge 或 Chrome 地址栏并回车；\n"
            "2. 打开页面右上角的「开发人员模式」开关；\n"
            "3. 点击「加载解压缩的扩展」，选择本机扩展目录即可：\n"
            f"   {ext_dir}"
        )
        ttk.Label(frm, text=guide, justify="left", wraplength=520).pack(anchor="w", pady=(0, 12))

        def _copy_txt(val, label):
            root.clipboard_clear()
            root.clipboard_append(val)
            status_var.set(f"已复制 {label}：{val}")
            messagebox.showinfo("已复制", f"已复制 {val}\n请粘贴到浏览器地址栏并回车。", parent=dlg)

        def _open_ext_folder():
            if ext_dir.is_dir():
                try:
                    os.startfile(str(ext_dir))
                except Exception as exc:
                    messagebox.showerror("打开失败", str(exc), parent=dlg)
            else:
                messagebox.showwarning("目录未找到", f"未找到 {ext_dir}，请从 GitHub/Gitee Releases 下载 LivePot-browser-extension.zip。", parent=dlg)

        row_b = ttk.Frame(frm)
        row_b.pack(fill="x", pady=(6, 0))
        ttk.Button(row_b, text="打开扩展目录", command=_open_ext_folder).pack(side="left", padx=(0, 6))
        ttk.Button(row_b, text="复制 edge://extensions", command=lambda: _copy_txt("edge://extensions", "Edge 扩展页")).pack(side="left", padx=(0, 6))
        ttk.Button(row_b, text="复制 chrome://extensions", command=lambda: _copy_txt("chrome://extensions", "Chrome 扩展页")).pack(side="left", padx=(0, 6))
        ttk.Button(row_b, text="关闭", command=dlg.destroy).pack(side="right")
        theme.apply_theme(root, cur_theme["name"], style=style)

    def _close_dm_recorder():
        drec = danmaku_state.get("rec")
        danmaku_state["rec"] = None
        if drec is not None:
            try:
                cnt = drec.count
                p = drec.path
                drec.close()
                if cnt > 0:
                    config.log(f"同名弹幕字幕已保存：{p}（共 {cnt} 条，PotPlayer 播放录像自动挂载）")
            except Exception:
                pass

    def _stop_recording(silent=False, sync=False):
        rec_state["stop"].set()
        _close_dm_recorder()
        rec = rec_state.get("rec")
        rec_state["rec"] = None
        try:
            rec_btn.config(text="● 录制直播")
        except Exception:
            pass
        _sync_hud_state(rec_text="")
        if rec is None:
            return
        def _do_stop():
            try:
                st = rec.stop(timeout=5.0)
                if not silent:
                    msg = f"录制已保存：{st.get('out_path')}（{st.get('mb', 0):.2f} MB，{st.get('elapsed_sec', 0):.1f}s）"
                    if st.get("remuxed_mp4"):
                        msg += f"；已无损封装 MP4：{st.get('remuxed_mp4')}"
                    config.log(msg)
                    root.after(0, lambda: status_var.set(f"录制完成：{st.get('mb', 0):.2f} MB"))
            except Exception as exc:
                if not silent:
                    config.log(f"停止录制异常：{exc}")
        if sync:
            _do_stop()
        else:
            threading.Thread(target=_do_stop, daemon=True).start()

    def _toggle_recording():
        if rec_state.get("rec") is not None and rec_state["rec"].is_running:
            _stop_recording(silent=False)
            return
        if config.recorder_mod is None:
            messagebox.showwarning("无法录制", "未加载 recorder 模块。")
            return
        media = players.get_last_media()
        if not media or config._play_done.is_set():
            messagebox.showinfo("提示", "请先点击「▶ 用 PotPlayer 播放」开始播放直播，再点击「● 录制直播」。")
            return
        rec_state["stop"].clear()
        rec_btn.config(text="■ 停止录制")
        label = last_meta_cache.get("author") or media.get("platform") or "live"
        auto_mp4 = bool(config._ui_cfg().get("auto_remux_mp4", False))

        def _on_rec_status(s):
            short = s.replace("录制中：", "").replace("录制中:", "").strip()
            root.after(0, lambda txt=s, st=short: (status_var.set(txt), _sync_hud_state(rec_text=st)))

        def _boot():
            try:
                r = asr.start_live_recording(
                    out_path="AUTO",
                    label=label,
                    wait_timeout=15.0,
                    stop_flag=rec_state["stop"],
                    on_status=_on_rec_status,
                    auto_remux_mp4=auto_mp4,
                )
                if r is None or rec_state["stop"].is_set():
                    if r is not None:
                        r.stop(timeout=3.0)
                    root.after(0, lambda: (rec_btn.config(text="● 录制直播"), _sync_hud_state(rec_text="")))
                else:
                    rec_state["rec"] = r
                    root.after(0, lambda: _sync_hud_state(rec_text="00:00"))
                    # 若同时开启了弹幕浮窗，自动生成同名 PotPlayer 滚动 .ass 弹幕字幕
                    if (
                        danmaku_state.get("win") is not None
                        and config.danmaku_mod is not None
                        and hasattr(config.danmaku_mod, "DanmakuRecorder")
                    ):
                        try:
                            ass_p = Path(r.out_path).with_suffix(".ass")
                            danmaku_state["rec"] = config.danmaku_mod.DanmakuRecorder(ass_p)
                            config.log(f"同步录制 PotPlayer 原生滚动弹幕：{ass_p}")
                        except Exception as exc_dm:
                            config.log(f"创建同名 .ass 弹幕文件失败（不影响录像）：{exc_dm}")
            except Exception as exc:
                err_msg = str(exc)
                config.log(f"启动录制失败：{err_msg}")
                root.after(0, lambda m=err_msg: (rec_btn.config(text="● 录制直播"), messagebox.showerror("录制失败", m)))

        threading.Thread(target=_boot, daemon=True).start()

    def _open_recordings_dir():
        try:
            config.RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
            os.startfile(str(config.RECORDINGS_DIR))
        except Exception as exc:
            config.log(f"打开录制目录失败：{exc}")

    def _stop_live_monitor():
        mon = live_monitor_state.get("mon")
        live_monitor_state["mon"] = None
        if mon is not None:
            try:
                mon.stop(timeout=2.0)
            except Exception:
                pass

    def _start_live_monitor():
        _stop_live_monitor()
        if config.live_radar is None or not hasattr(config.live_radar, "LiveMonitor"):
            return
        iv = float(config._ui_cfg().get("live_monitor_interval", 120) or 120)

        def _on_went_live(fav, st):
            name = fav.get("name") or fav.get("url") or "主播"
            title = st.get("title") or st.get("status_text") or "已开播"
            config.log(f"🟢 收藏主播开播啦：{name} — {title}")
            tc = tray_holder.get("ctrl")
            if tc is not None:
                try:
                    tc.notify(f"主播开播啦：{name}", str(title)[:120])
                except Exception:
                    pass
            root.after(0, lambda n=name: status_var.set(f"🟢 主播开播：{n}"))

            if (
                auto_rec_var.get()
                and config.recorder_mod is not None
                and (rec_state.get("rec") is None or not rec_state["rec"].is_running)
            ):
                fav_url = router.normalize_url(fav.get("url") or "")
                fav_qual = fav.get("quality") or "best"
                fav_px = config.DEFAULT_PROXY if fav.get("proxy") else None

                def _auto_rec_worker(u=fav_url, q=fav_qual, px=fav_px, lbl=name):
                    try:
                        media_stub = {
                            "stream_url": "",
                            "proxy": px,
                            "platform": router.detect_platform(u),
                            "quality": q,
                            "route": "auto-record",
                            "is_vod": False,
                            "source_url": u,
                            "headers": {},
                        }
                        src = asr.resolve_caption_source(media_stub, log_fn=config.log)
                        if not src or not src.get("src"):
                            config.log(f"开播自动录制跳过（{lbl}）：暂未取到可录流地址。")
                            return
                        out_p = config.recorder_mod.default_record_path(
                            config.RECORDINGS_DIR, platform=media_stub["platform"], label=lbl
                        )
                        rec = config.recorder_mod.LiveRecorder(
                            src=src["src"],
                            out_path=out_p,
                            ffmpeg_path=config.FFMPEG,
                            headers=src.get("headers") or {},
                            proxy=src.get("proxy"),
                            auto_remux_mp4=bool(config._ui_cfg().get("auto_remux_mp4", False)),
                            log_fn=config.log,
                            on_status=lambda s: root.after(0, lambda txt=s: status_var.set(txt)),
                        )
                        rec.start()
                        rec_state["rec"] = rec
                        root.after(0, lambda: rec_btn.config(text="■ 停止录制"))
                        config.log(f"● 已自动开启无损录制：{lbl} → {out_p}")
                        if tc is not None:
                            try:
                                tc.notify(f"已自动开始无损录制：{lbl}", str(out_p.name))
                            except Exception:
                                pass
                    except Exception as exc_ar:
                        config.log(f"开播自动录制失败（{lbl}）：{exc_ar}")

                threading.Thread(target=_auto_rec_worker, daemon=True).start()

        def _on_batch(results):
            if results:
                fav_live_status.update(results)
                root.after(0, _refresh_fav_list)

        mon = config.live_radar.LiveMonitor(
            get_favorites_fn=lambda: list(favorites),
            on_went_live=_on_went_live,
            on_batch_result=_on_batch,
            log_fn=config.log,
            interval_sec=iv,
        )
        mon.start()
        live_monitor_state["mon"] = mon

    def _toggle_live_monitor():
        en = bool(monitor_var.get())
        ucfg = config._ui_cfg()
        ucfg["live_monitor_enabled"] = en
        try:
            config._save_ui_cfg(ucfg)
        except Exception:
            pass
        if en:
            _start_live_monitor()
            config.log(f"已开启后台开播提醒（每 {int(ucfg.get('live_monitor_interval', 120))} 秒检测收藏直播间，开播即托盘通知）。")
        else:
            _stop_live_monitor()
            config.log("已关闭后台开播提醒。")

    def _toggle_auto_record_live():
        ucfg = config._ui_cfg()
        ucfg["auto_record_on_live"] = bool(auto_rec_var.get())
        try:
            config._save_ui_cfg(ucfg)
        except Exception:
            pass
        if auto_rec_var.get() and not monitor_var.get():
            monitor_var.set(True)
            _toggle_live_monitor()
        config.log("开播自动无损录制已" + ("开启（收藏主播上线自动后台录 .ts）" if auto_rec_var.get() else "关闭"))

    def _play_last_went_live():
        mon = live_monitor_state.get("mon")
        lw = mon.last_went_live if mon is not None else None
        if not lw or not lw.get("fav"):
            messagebox.showinfo("提示", "暂无刚开播的收藏提醒记录。")
            return
        fav = lw["fav"]
        proxy_var.set(bool(fav.get("proxy")))
        url_var.set(fav["url"])
        _do_play(fav["url"], fav.get("quality", "best"))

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
            config.log("直播弹幕浮窗已关闭。")
        _sync_hud_state()

    def _save_danmaku_toggle():
        enabled = bool(danmaku_var.get())
        ucfg = config._ui_cfg()
        ucfg["danmaku_enabled"] = enabled
        try:
            config._save_ui_cfg(ucfg)
        except Exception:
            pass
        if not enabled:
            _stop_danmaku()
        else:
            config.log("已开启直播弹幕浮窗（支持 B站 / 抖音 / 斗鱼 / 虎牙直播，右侧半透明停靠，支持点击穿透）。")

    def _save_dm_win_state(st):
        try:
            cur = config._danmaku_cfg()
            cur.update(st)
            config._save_danmaku_cfg(cur)
        except Exception:
            pass

    def _start_danmaku_for_gui(url):
        _stop_danmaku(silent=True)
        if config.danmaku_mod is None:
            config.log("未加载 danmaku 模块，无法开启弹幕。")
            return
        norm_u = router.normalize_url(url)
        if router.is_vod(norm_u):
            config.log("当前为点播视频，自动跳过直播弹幕浮窗。")
            return
        dcfg = config._danmaku_cfg()
        dm_flt = config.danmaku_mod.DanmakuFilter(
            blocked_keywords=dcfg.get("blocked_keywords", []),
            dedupe_window_sec=dcfg.get("dedupe_window_sec", 3.0),
            max_same_text=dcfg.get("max_same_text", 2),
            enabled=bool(dcfg.get("filter_enabled", True)),
        )
        win = config.danmaku_mod.DanmakuOverlay(
            parent=root,
            font_size=dcfg.get("font_size", 13),
            opacity=dcfg.get("opacity", 0.78),
            width=dcfg.get("win_w", 360),
            height=dcfg.get("win_h", 440),
            x=dcfg.get("win_x"),
            y=dcfg.get("win_y"),
            on_close=lambda: _stop_danmaku(silent=False),
            on_state_change=_save_dm_win_state,
            dm_filter=dm_flt,
        )
        danmaku_state["win"] = win
        def _on_gui_dm(user, text, _m):
            if win.push(user, text):
                drec = danmaku_state.get("rec")
                if drec is not None:
                    try:
                        drec.add(user, text)
                    except Exception:
                        pass

        ctrl = config.danmaku_mod.start_danmaku(
            norm_u,
            on_danmaku=_on_gui_dm,
            on_status=win.set_status,
            log_fn=config.log,
        )
        danmaku_state["ctrl"] = ctrl
        _sync_hud_state()

    def _open_danmaku_settings():
        dcfg = config._danmaku_cfg()
        dlg = tk.Toplevel(root)
        dlg.title("直播弹幕设置（过滤 · 记忆位置）")
        dlg.geometry("460x430")
        dlg.resizable(False, False)
        dlg.transient(root)
        dlg.grab_set()

        frm = ttk.Frame(dlg, padding=14)
        frm.pack(fill="both", expand=True)
        frm.columnconfigure(1, weight=1)

        flt_en_var = tk.BooleanVar(value=bool(dcfg.get("filter_enabled", True)))
        ttk.Checkbutton(frm, text="启用关键词屏蔽与重复刷屏节流", variable=flt_en_var).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))

        ttk.Label(frm, text="刷屏节流窗口（秒，0=关闭）：").grid(row=1, column=0, sticky="w", pady=3, padx=(0, 8))
        win_sec_var = tk.DoubleVar(value=float(dcfg.get("dedupe_window_sec", 3.0)))
        ttk.Entry(frm, textvariable=win_sec_var).grid(row=1, column=1, sticky="ew", pady=3)

        ttk.Label(frm, text="同文案窗口内最多显示条数：").grid(row=2, column=0, sticky="w", pady=3, padx=(0, 8))
        max_same_var = tk.IntVar(value=int(dcfg.get("max_same_text", 2)))
        ttk.Spinbox(frm, from_=1, to=20, textvariable=max_same_var).grid(row=2, column=1, sticky="ew", pady=3)

        ttk.Label(frm, text="弹幕字号（9~32 px）：").grid(row=3, column=0, sticky="w", pady=3, padx=(0, 8))
        dm_font_var = tk.IntVar(value=int(dcfg.get("font_size", 13)))
        ttk.Spinbox(frm, from_=9, to=32, textvariable=dm_font_var).grid(row=3, column=1, sticky="ew", pady=3)

        ttk.Label(frm, text="弹幕窗透明度（0.2~1.0）：").grid(row=4, column=0, sticky="w", pady=3, padx=(0, 8))
        dm_op_var = tk.DoubleVar(value=float(dcfg.get("opacity", 0.78)))
        ttk.Entry(frm, textvariable=dm_op_var).grid(row=4, column=1, sticky="ew", pady=3)

        ttk.Label(frm, text="屏蔽关键词（每行一条，支持 /正则/ 语法）：").grid(
            row=5, column=0, columnspan=2, sticky="w", pady=(8, 2))
        kw_text = tk.Text(frm, height=7, font=("Consolas", 9))
        kw_text.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        if dcfg.get("blocked_keywords"):
            kw_text.insert("1.0", "\n".join(str(x) for x in dcfg["blocked_keywords"]))

        def _reset_pos():
            cur = config._danmaku_cfg()
            cur["win_x"] = None
            cur["win_y"] = None
            cur["win_w"] = 360
            cur["win_h"] = 440
            config._save_danmaku_cfg(cur)
            config.log("已重置弹幕浮窗默认停靠位置（下次打开生效）。")
            messagebox.showinfo("已重置", "弹幕浮窗位置已重置为屏幕右侧中部。", parent=dlg)

        def _save_dm():
            kws = [ln.strip() for ln in kw_text.get("1.0", "end").splitlines() if ln.strip() and not ln.strip().startswith("#")]
            try:
                wsec = max(0.0, float(win_sec_var.get()))
            except Exception:
                wsec = 3.0
            try:
                msame = max(1, int(max_same_var.get()))
            except Exception:
                msame = 2
            try:
                fsz = max(9, min(32, int(dm_font_var.get())))
            except Exception:
                fsz = 13
            try:
                opa = max(0.20, min(1.0, float(dm_op_var.get())))
            except Exception:
                opa = 0.78
            new_d = config._danmaku_cfg()
            new_d.update({
                "filter_enabled": bool(flt_en_var.get()),
                "blocked_keywords": kws,
                "dedupe_window_sec": round(wsec, 2),
                "max_same_text": msame,
                "font_size": fsz,
                "opacity": round(opa, 2),
            })
            config._save_danmaku_cfg(new_d)
            dwin = danmaku_state.get("win")
            if dwin is not None:
                try:
                    dwin._filter.update_rules(
                        blocked_keywords=kws,
                        dedupe_window_sec=wsec,
                        max_same_text=msame,
                        enabled=bool(flt_en_var.get()),
                    )
                    dwin.set_font(fsz)
                    dwin.set_opacity(opa)
                except Exception:
                    pass
            config.log(f"弹幕设置已保存（过滤={'开' if new_d['filter_enabled'] else '关'}，屏蔽词 {len(kws)} 条，节流窗 {wsec}s）。")
            dlg.destroy()

        bbar = ttk.Frame(frm)
        bbar.grid(row=7, column=0, columnspan=2, sticky="ew")
        ttk.Button(bbar, text="重置浮窗位置", command=_reset_pos).pack(side="left")
        ttk.Button(bbar, text="取消", command=dlg.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(bbar, text="保存", command=_save_dm).pack(side="right")
        theme.apply_theme(root, cur_theme["name"], style=style)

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
            config.log("实时翻译字幕已停止。")
        _sync_hud_state()

    def _save_translate_toggle():
        enabled = bool(translate_var.get())
        tcfg = config._translate_cfg()
        tcfg["enabled"] = enabled
        try:
            config._save_translate_cfg(tcfg)
        except Exception as exc:
            config.log(f"写 config.json 失败：{exc}")
        if not enabled:
            _stop_caption()
        else:
            config.log("已开启实时翻译（英→中）：正在后台预热语音与翻译模型，播放时秒开…")
            if config.asr_engine is not None and hasattr(config.asr_engine, "prewarm_models"):
                config.asr_engine.prewarm_models(tcfg, log_fn=config.log)

    def _open_translate_settings():
        tcfg = config._translate_cfg()
        dlg = tk.Toplevel(root)
        dlg.title("实时翻译设置（多语→中）")
        dlg.geometry(f"570x{min(850, max(560, root.winfo_screenheight() - 100))}")
        dlg.minsize(520, 480)
        dlg.transient(root)
        dlg.grab_set()

        viewport = ttk.Frame(dlg)
        viewport.pack(fill="both", expand=True)
        canvas = tk.Canvas(viewport, highlightthickness=0, borderwidth=0)
        scrollbar = ttk.Scrollbar(viewport, orient="vertical", command=canvas.yview)
        scrollbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        canvas.configure(yscrollcommand=scrollbar.set)
        frm = ttk.Frame(canvas, padding=14)
        form_id = canvas.create_window(0, 0, window=frm, anchor="nw")
        frm.bind("<Configure>", lambda event: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(form_id, width=event.width))
        canvas.bind("<MouseWheel>", lambda event: canvas.yview_scroll(-int(event.delta / 120), "units"))

        row = 0

        def _add_row(label, widget_fn):
            nonlocal row
            ttk.Label(frm, text=label).grid(row=row, column=0, sticky="w", pady=3, padx=(0, 8))
            w = widget_fn(frm)
            w.grid(row=row, column=1, sticky="ew", pady=3)
            row += 1
            return w

        frm.columnconfigure(1, weight=1)

        lang_labels = {
            "en": "en（英语 → 中文，默认）",
            "ja": "ja（日语 → 中文，自动切多语模型）",
            "ko": "ko（韩语 → 中文，自动切多语模型）",
            "auto": "auto（自动检测语言 → 中文）",
        }
        cur_lang = str(tcfg.get("source_lang") or "en")
        lang_var = tk.StringVar(value=lang_labels.get(cur_lang, lang_labels["en"]))
        _add_row("源语言：", lambda p: ttk.Combobox(
            p, textvariable=lang_var, state="readonly",
            values=list(lang_labels.values())))
        domain_labels = {"general": "通用（访谈 / 课程 / 日常）", "gaming": "电竞（FPS / VALORANT 术语）"}
        domain_var = tk.StringVar(value=domain_labels.get(tcfg.get("glossary_domain"), domain_labels["general"]))
        _add_row("内容场景：", lambda p: ttk.Combobox(p, textvariable=domain_var,
            state="readonly", values=list(domain_labels.values())))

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
            values=["tiny.en", "base.en", "small.en", "medium.en", "large-v3-turbo", "tiny", "base", "small", "medium"]))
        hotwords_var = tk.StringVar(value=str(tcfg.get("asr_hotwords") or ""))
        _add_row("识别人名 / 术语：", lambda p: ttk.Entry(p, textvariable=hotwords_var))

        def _on_preset_pick(*_):
            key = preset_var.get().split("（", 1)[0].strip()
            if config.asr_engine is not None and key in getattr(config.asr_engine, "QUALITY_PRESETS", {}):
                model_var.set(config.asr_engine.QUALITY_PRESETS[key]["model"])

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

        ttk.Label(frm, text="自定义术语表（每行 英文=中文；电竞场景额外启用游戏词库）：",
                  font=("Microsoft YaHei UI", 9)).grid(row=row, column=0, columnspan=2, sticky="w", pady=(4, 2))
        row += 1
        gloss_text = tk.Text(frm, height=4, font=("Consolas", 9))
        gloss_text.grid(row=row, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        cur_gloss = tcfg.get("glossary") if isinstance(tcfg.get("glossary"), dict) else {}
        if cur_gloss:
            gloss_text.insert("1.0", "\n".join(f"{k}={v}" for k, v in cur_gloss.items()))
        row += 1

        # 硬件加速 / Ollama 快速自检状态行（1.1.0）
        accel_var = tk.StringVar(value="加速环境：正在探测 CUDA 与本地 Ollama…")
        ttk.Label(frm, textvariable=accel_var, foreground="#2E7D32",
                  font=("Microsoft YaHei UI", 9), wraplength=480, justify="left").grid(
            row=row, column=0, columnspan=2, sticky="w", pady=(2, 2))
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
            l_key = lang_var.get().split("（", 1)[0].strip() or "en"
            out = config._translate_cfg()
            out.update({
                "enabled": bool(translate_var.get()),
                "source_lang": l_key,
                "quality_preset": p_key,
                "display_mode": m_key,
                "model": model_var.get().strip() or "small.en",
                "asr_hotwords": hotwords_var.get().strip(),
                "glossary_domain": next((k for k, v in domain_labels.items() if v == domain_var.get()), "general"),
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
            if config.asr_engine is None:
                active_backend_var.set("当前生效后端：未安装 faster-whisper/asr_engine")
                if show_popup:
                    messagebox.showwarning("测试后端", "未检测到 asr_engine 依赖。", parent=dlg)
                return
            probe_cfg = _collect_cfg()
            test_btn.config(state="disabled")
            active_backend_var.set("当前生效后端：正在检测…")

            def _worker():
                acc_text = ""
                if hasattr(config.asr_engine, "probe_acceleration"):
                    try:
                        acc = config.asr_engine.probe_acceleration(
                            ollama_url=probe_cfg.get("ollama_url", "http://127.0.0.1:11434")
                        )
                        acc_text = f"ASR 推荐：{acc['recommended_device']}｜Ollama：{acc['ollama_detail']}"
                    except Exception:
                        pass
                res = config.asr_engine.test_translator_backend(probe_cfg, timeout=15.0)

                def _done():
                    if not dlg.winfo_exists():
                        return
                    if acc_text:
                        accel_var.set(acc_text)
                    test_btn.config(state="normal")
                    b = res.get("backend", "none")
                    det = res.get("detail") or ""
                    active_backend_var.set(f"当前生效后端：{b}" + (f"（{det}）" if det else ""))
                    config.log(f"翻译后端检测：{res.get('msg')}")
                    if show_popup:
                        if res.get("ok"):
                            messagebox.showinfo("翻译后端测试成功", res.get("msg"), parent=dlg)
                        else:
                            messagebox.showwarning("翻译后端测试结果", res.get("msg"), parent=dlg)
                root.after(0, _done)

            threading.Thread(target=_worker, daemon=True).start()

        test_btn.config(command=lambda: _run_backend_test(show_popup=True))
        dlg.after(100, lambda: _run_backend_test(show_popup=False))

        btns = ttk.Frame(dlg, padding=(14, 8))
        btns.pack(side="bottom", fill="x")

        def _save():
            new_cfg = _collect_cfg()
            try:
                config._save_translate_cfg(new_cfg)
                config.log(f"翻译设置已保存：档位={new_cfg['quality_preset']}，模型={new_cfg['model']}，"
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
        theme.apply_theme(root, cur_theme["name"], style=style)

    def _persist_caption_win_state(st):
        try:
            cur = config._translate_cfg()
            cur.update(st)
            config._save_translate_cfg(cur)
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
            config.log("已解除字幕窗/弹幕窗点击穿透，可正常拖动或调整字号。")
        else:
            config.log("当前没有打开的字幕窗或弹幕窗。")

    def _do_export_srt():
        from tkinter import filedialog
        raw = url_var.get().strip()
        if not raw:
            messagebox.showwarning("提示", "请先粘贴点播视频链接（B站 / 抖音 / YouTube）。")
            return
        url = router.normalize_url(raw)
        if not router.is_vod(url) and not Path(raw).is_file():
            messagebox.showinfo("提示", "离线导出时间轴对齐的 .srt 仅适用于点播视频或本地视频；直播请勾选「实时翻译」查看实时字幕。")
            return
        srt_path = filedialog.asksaveasfilename(
            title="保存双语字幕 (.srt)",
            defaultextension=".srt",
            initialdir=str(config.CACHE_DIR if config.CACHE_DIR.exists() else config.BASE),
            filetypes=[("SRT 字幕", "*.srt"), ("所有文件", "*.*")],
        )
        if not srt_path:
            return
        proxy = config.DEFAULT_PROXY if proxy_var.get() else None
        qual = _selected_quality()
        export_srt_btn.config(state="disabled")
        info_var.set("正在导出双语 .srt（提取音频 + ASR + 翻译）…")

        def worker():
            try:
                res = asr.export_srt_for_url(
                    raw if Path(raw).is_file() else url,
                    quality_name=qual,
                    srt_out=srt_path,
                    proxy=proxy,
                    tcfg=config._translate_cfg(),
                    on_progress=lambda m: root.after(0, lambda msg=m: info_var.set(msg)),
                )
                msg = (f"双语字幕已导出：\n{res['srt_path']}\n\n"
                       f"共 {res['count']} 条，时长 {res['duration_sec']:.1f}s\n"
                       f"ASR {res['asr_sec']:.2f}s + 翻译 {res['trans_sec']:.2f}s（{res['backend']} / {res['device']}）")
                config.log(f"导出双语 SRT 成功：{res['srt_path']}（{res['count']} 条）")
                root.after(0, lambda: (export_srt_btn.config(state="normal"), info_var.set("导出双语 SRT 完成"), messagebox.showinfo("导出完成", msg)))
            except Exception as exc:
                config.log(f"导出双语 SRT 失败：{exc}")
                root.after(0, lambda err=str(exc): (export_srt_btn.config(state="normal"), info_var.set("导出 SRT 失败"), messagebox.showerror("导出失败", err)))

        threading.Thread(target=worker, daemon=True).start()

    def _start_caption_for_gui():
        _stop_caption(silent=True)
        if config.asr_engine is None:
            msg = "未安装 faster-whisper，请执行：pip install faster-whisper（播放照常）"
            config.log(msg)
            status_var.set(msg)
            return
        if config.caption_window is None:
            config.log("字幕窗口模块不可用。")
            return
        tcfg = config._translate_cfg()
        stop_ev = threading.Event()
        caption_state["stop"] = stop_ev
        win = config.caption_window.CaptionWindow(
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
        _sync_hud_state()

        def _on_cap(en, zh, meta):
            win.show(en, zh)

        def _boot():
            ctrl = asr.start_live_caption(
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
                _append_log(config._log_queue.get_nowait())
        except queue.Empty:
            pass
        root.after(200, _poll_log)

    def _save_cookie(*_):
        cfg = config._load_config()
        c = cfg.get("cookies") or {}
        v = cookie_var.get()
        if v == "cookies.txt":
            return  # 由「选 cookies.txt」按钮负责写 file
        c["browser"] = "" if v == "不用" else v
        c.pop("file", None)
        cfg["cookies"] = c
        try:
            config.CFG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
        except Exception as exc:
            config.log(f"写 config.json 失败：{exc}")
        config.log(f"Cookie 来源：{v}（只读浏览器本地登录态，不接触账号密码）")

    def _save_vod_mode(*_):
        v = vod_var.get()
        if v.startswith("极速秒开"):
            mode = "stream"
            desc = "极速秒开（本地 DASH/Range 代理，约 1.5 秒起播且进度条可自由拖动）"
        elif v.startswith("先下载"):
            mode = "cache"
            desc = "先下载到本地（多线程极速缓存，进度条可拖、支持 PotPlayer 续播）"
        else:
            mode = "pipe"
            desc = "边下边播（ffmpeg 管道兜底，起播快、不能拖）"
        cfg = config._load_config()
        cfg["vod_mode"] = mode
        try:
            config.CFG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
        except Exception as exc:
            config.log(f"写 config.json 失败：{exc}")
        config.log("点播模式：" + desc)

    vod_box.bind("<<ComboboxSelected>>", _save_vod_mode)

    def _save_player_backend(*_):
        from tkinter import filedialog
        val = player_var.get().strip().lower()
        backend = "mpv" if val == "mpv" else "potplayer"
        cfg = config._load_config()
        if backend == "mpv" and not config.MPV:
            pick = messagebox.askyesno(
                "未检测到 mpv.exe",
                "本机未自动找到 mpv.exe（可在终端运行 `scoop install mpv` 或从 mpv.io 下载）。\n\n"
                "是否现在手动选择 mpv.exe 路径？点「否」切回 PotPlayer。",
                parent=root,
            )
            if not pick:
                player_var.set("PotPlayer")
                return
            p = filedialog.askopenfilename(
                title="选择 mpv.exe",
                filetypes=[("mpv", "mpv.exe"), ("可执行文件", "*.exe"), ("所有文件", "*.*")],
                parent=root,
            )
            if not p:
                player_var.set("PotPlayer")
                return
            cfg["mpv"] = p
        cfg["player"] = backend
        try:
            config.CFG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            config.refresh_paths()
        except Exception as exc:
            config.log(f"写 config.json 失败：{exc}")
        disp = "mpv" if backend == "mpv" else "PotPlayer"
        play_btn.config(text=f"▶ 用 {disp} 播放")
        config.log(f"播放器后端已切换为：{disp}（硬件解码自动启用）。")

    player_box.bind("<<ComboboxSelected>>", _save_player_backend)

    def _check_login():
        def worker():
            config.log("正在验证 B 站登录状态 …")
            r = quality.bili_login_check()
            config.log(r["msg"])
            if r.get("ok"):
                config.log("大会员档位（1080P 高码率 / 4K / 杜比）已可用。")
                root.after(0, lambda: messagebox.showinfo("B 站登录", r["msg"]))
            else:
                root.after(0, lambda: messagebox.showwarning("B 站登录", r["msg"]))
        threading.Thread(target=worker, daemon=True).start()

    def _qr_login():
        if config.bili_login is None:
            messagebox.showwarning("扫码登录", "缺少依赖：请先装 qrcode（pip install qrcode）。")
            return

        def worker():
            config.log("正在生成登录二维码 …（用手机 B 站 App 扫码）")
            r = config.bili_login.qr_login(log=lambda s: config.log(s), timeout=180)
            if r.get("ok"):
                cfg = config._load_config()
                c = cfg.get("cookies") or {}
                c["file"] = r.get("cookie_file") or str(config.BASE / "cookies.txt")
                c["browser"] = ""
                cfg["cookies"] = c
                try:
                    config.CFG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
                except Exception as exc:
                    config.log(f"写 config.json 失败：{exc}")
                root.after(0, lambda: cookie_var.set("cookies.txt"))
                chk = quality.bili_login_check()
                config.log(chk["msg"])
                root.after(0, lambda: messagebox.showinfo("扫码登录", chk["msg"]))
                config.log("已就绪：点「获取画质」重新拉一次列表，会员档就会出现。")
            else:
                config.log(r.get("msg", "登录失败"))
                root.after(0, lambda: messagebox.showwarning("扫码登录", r.get("msg", "登录失败")))

        threading.Thread(target=worker, daemon=True).start()

    def _pick_cookie_file():
        from tkinter import filedialog
        p = filedialog.askopenfilename(
            title="选择导出的 cookies.txt（Netscape 格式）",
            filetypes=[("Cookie 文件", "*.txt"), ("所有文件", "*.*")])
        if not p:
            return
        cfg = config._load_config()
        c = cfg.get("cookies") or {}
        c["file"] = p
        c["browser"] = ""
        cfg["cookies"] = c
        try:
            config.CFG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
            cookie_var.set("cookies.txt")
            config.log(f"已使用 Cookie 文件：{p}")
        except Exception as exc:
            config.log(f"写 config.json 失败：{exc}")

    def _do_diagnose():
        def worker():
            try:
                config.refresh_paths()
                config.log(f"PotPlayer：{config.POTPLAYER or '未找到'}；ffmpeg：{config.FFMPEG or '未找到'}")
                env_data = env.probe_env(force=True)
                s = env.env_summary(env_data)
                for k, v in s.items():
                    config.log(f"  {k}: {v}")
                config.log(f"建议上限：{s.get('max_height')}P，可承受码率 "
                           f"{s.get('capacity_kbps')} kbps")
                missing = [n for n, ok in (("PotPlayer", bool(config.POTPLAYER)),
                                           ("ffmpeg", bool(config.FFMPEG))) if not ok]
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
                config.log(f"检测失败：{exc}")
        threading.Thread(target=worker, daemon=True).start()

    def _do_fetch():
        raw = url_var.get().strip()
        url = router.normalize_url(raw)
        if url and url != raw:
            url_var.set(url)
            config.log(f"已把链接归一化为：{url}")
        if not url:
            messagebox.showwarning("提示", "请先粘贴直播间链接。")
            return
        proxy = config.DEFAULT_PROXY if proxy_var.get() else None
        fetch_btn.config(state="disabled")
        if router.is_vod(url) and "douyin.com" in url:
            info_var.set("正在极速解析抖音视频…")
        else:
            info_var.set("正在获取画质…")

        def worker():
            try:
                items, meta = quality.list_qualities_with_timeout(url, proxy, timeout=45.0)
                parts = list(meta.get("parts") or [])
                if (
                    not parts
                    and config.live_radar is not None
                    and router.detect_platform(url) == "bilibili"
                    and router.is_vod(url)
                    and "/bangumi/" in url
                ):
                    try:
                        parts = config.live_radar.fetch_bili_parts(url, cookie_header=quality._bili_cookie_header())
                    except Exception:
                        parts = []
                root.after(0, lambda it=items, mt=meta, pt=parts: _on_qualities(it, mt, pt))
            except Exception as exc:
                err_msg = str(exc)
                root.after(0, lambda m=err_msg: _on_fetch_error(m))

        threading.Thread(target=worker, daemon=True).start()

    def _on_part_selected(*_):
        idx = part_box.current()
        if 0 <= idx < len(bili_parts_items):
            chosen = bili_parts_items[idx]
            if chosen.get("url"):
                url_var.set(chosen["url"])
                selected_seek["sec"] = 0.0
                config.log(f"已切换 B站选集：{chosen['label']}")
        elif 0 <= idx < len(chapters_items):
            ch = chapters_items[idx]
            selected_seek["sec"] = float(ch.get("start_time") or 0.0)
            config.log(f"已选定章节定位：{ch['label']}（点击播放将从 {ch['hms']} 直接起播）")

    def _on_qualities(items, meta, parts=None):
        fetch_btn.config(state="normal")
        if meta.get("resolved_url"):
            url_var.set(meta["resolved_url"])
        bili_parts_items.clear()
        chapters_items.clear()
        selected_seek["sec"] = 0.0
        chs = list(meta.get("chapters") or [])
        if parts and len(parts) > 1:
            bili_parts_items.extend(parts)
            part_label_var.set("选集/分P（B站多P或番剧）：")
            part_box.config(state="readonly", values=[p["label"] for p in parts])
            auto_next_chk.config(state="normal")
            cur_u = url_var.get().strip()
            sel_i = next((i for i, p in enumerate(parts) if p["url"] == cur_u), 0)
            part_box.current(sel_i)
            config.log(f"检测到 B站多P/番剧合集：共 {len(parts)} 集，可在上方「选集/分P」切换或勾选「自动连播」。")
        elif chs:
            chapters_items.extend(chs)
            part_label_var.set("视频章节直跳（选中后点播放直达）：")
            part_box.config(state="readonly", values=[c["label"] for c in chs])
            part_box.current(0)
            auto_next_var.set(False)
            auto_next_chk.config(state="disabled")
            config.log(f"检测到 {len(chs)} 个视频章节，可在「视频章节直跳」下拉选择任意章节直接跳转起播。")
        else:
            part_label_var.set("选集/章节（多P、番剧或章节视频自动启用）：")
            part_box.config(state="disabled", values=[])
            part_var.set("（单集视频）")
            auto_next_var.set(False)
            auto_next_chk.config(state="disabled")
        quality_items.clear()
        qual_list.delete(0, "end")
        for it in items:
            quality_items.append(it)
            qual_list.insert("end", it["label"])
        qual_list.selection_set(0)
        author = meta.get("author") or ""
        title = meta.get("title") or ""
        last_meta_cache.update({"title": title, "author": author, "url": router.normalize_url(url_var.get().strip())})
        platform = router.platform_name(meta.get("platform", router.detect_platform(url_var.get())))
        info_var.set(f"{platform}{(' · ' + author) if author else ''}")
        config.log(f"获取到 {len(items) - 1} 档画质（平台={platform}，主播={author or '未知'}）。")
        if router.needs_proxy(url_var.get()) and not proxy_var.get():
            messagebox.showinfo("代理提醒", "检测到海外平台（Twitch/YouTube），建议勾选「走代理」。")

    def _on_fetch_error(err):
        fetch_btn.config(state="normal")
        info_var.set("获取画质失败")
        config.log(f"获取画质失败：{err}")
        messagebox.showerror("获取画质失败", err)

    _last_play_req = {"key": None, "ts": 0.0}

    def _do_play(url=None, qual=None):
        url = (url or url_var.get()).strip()
        qual = qual or _selected_quality()
        if not url:
            messagebox.showwarning("提示", "请先粘贴直播间链接或选择收藏。")
            return
        norm_key = (router.normalize_url(url), qual)
        now_ts = time.monotonic()
        if _last_play_req["key"] == norm_key and (now_ts - _last_play_req["ts"]) < 2.0:
            config.log("已忽略 2 秒内对同一链接的重复播放点击（正在启动/缓存中，请稍候）。")
            return
        _last_play_req["key"] = norm_key
        _last_play_req["ts"] = now_ts
        proxy = config.DEFAULT_PROXY if proxy_var.get() else None
        if router.needs_proxy(url) and not proxy_var.get():
            if not messagebox.askyesno("代理提醒", "该平台为海外平台，建议走代理。是否现在启用代理？"):
                pass  # 用户坚持直连
            else:
                proxy = config.DEFAULT_PROXY

        config.log(f"开始播放：{url}，画质={qual}，代理={'开' if proxy else '关'}")
        want_translate = bool(translate_var.get())
        want_danmaku = bool(danmaku_var.get())
        _stop_caption(silent=True)
        _stop_danmaku(silent=True)
        play_session["id"] += 1
        my_sid = play_session["id"]

        def _on_play_finished():
            _stop_caption(silent=True)
            _stop_danmaku(silent=True)
            _stop_recording(silent=False)
            _sync_hud_state(playing=False, rec_text="")
            if hud_state.get("bar") is not None and not getattr(hud_state["bar"], "_pinned", False):
                _hide_hud_bar()
            if play_session["id"] != my_sid:
                return
            if custom_queue_state["active"] and custom_queue_state["urls"]:
                nxt_i = custom_queue_state["idx"] + 1
                if nxt_i < len(custom_queue_state["urls"]):
                    custom_queue_state["idx"] = nxt_i
                    nxt_u = custom_queue_state["urls"][nxt_i]
                    url_var.set(nxt_u)
                    config.log(f"队列自动连播 [{nxt_i + 1}/{len(custom_queue_state['urls'])}]：{nxt_u}")
                    root.after(600, lambda u=nxt_u, q=qual: _do_play(u, q))
                    return
                custom_queue_state["active"] = False
                config.log("自定义播放队列已全部播完。")
                return
            if auto_next_var.get() and len(bili_parts_items) > 1:
                cur_norm = router.normalize_url(url)
                cur_idx = next(
                    (i for i, p in enumerate(bili_parts_items)
                     if router.normalize_url(p.get("url", "")) == cur_norm),
                    part_box.current(),
                )
                if 0 <= cur_idx < len(bili_parts_items) - 1:
                    nxt = bili_parts_items[cur_idx + 1]
                    nxt_url = nxt.get("url") or ""
                    if nxt_url:
                        part_box.current(cur_idx + 1)
                        url_var.set(nxt_url)
                        config.log(f"自动连播下一集：{nxt.get('label', nxt_url)}")
                        root.after(600, lambda u=nxt_url, q=qual: _do_play(u, q))

        def worker():
            try:
                seek_s = float(selected_seek.get("sec") or 0.0) if (chapters_items and router.normalize_url(url) == last_meta_cache.get("url")) else 0.0
                backend_pick = "mpv" if player_var.get().strip().lower() == "mpv" else "potplayer"
                route = players.play(
                    url, qual, proxy,
                    on_done=lambda: root.after(0, _on_play_finished),
                    on_error=lambda msg: root.after(0, lambda m=msg: messagebox.showwarning("播放异常退出", m)),
                    seek_sec=seek_s,
                    backend=backend_pick,
                )
                config.log(f"已用播放路线：{route}")
                # 若有刚获取的标题/作者元信息，顺手回填到最新历史
                norm_u = router.normalize_url(url)
                if last_meta_cache.get("url") == norm_u and (last_meta_cache.get("title") or last_meta_cache.get("author")):
                    positions.record_history(
                        url=norm_u, quality=qual, platform=router.detect_platform(norm_u),
                        route=route, proxy=bool(proxy),
                        title=last_meta_cache.get("title", ""),
                        author=last_meta_cache.get("author", ""),
                    )
                root.after(0, _refresh_history_list)
                if want_translate:
                    root.after(0, _start_caption_for_gui)
                if want_danmaku:
                    root.after(0, lambda u=norm_u: _start_danmaku_for_gui(u))
                if hud_var.get():
                    root.after(150, lambda p=router.platform_name(router.detect_platform(norm_u)), qn=qual: (
                        _ensure_hud_bar(expand_now=False),
                        _sync_hud_state(playing=True, platform=p, quality_name=qn),
                    ))
            except config.huya.OfflineError as exc:
                err_msg = str(exc)
                config.log(f"未开播：{err_msg}")
                root.after(0, lambda m=err_msg: messagebox.showinfo("未开播", m))
            except Exception as exc:
                err_msg = str(exc)
                config.log(f"播放失败：{err_msg}")
                root.after(0, lambda m=err_msg: messagebox.showerror("播放失败", m))

        threading.Thread(target=worker, daemon=True).start()

    # --- 剪贴板一键粘贴 / 失焦检测 ---
    def _read_clipboard_url():
        try:
            raw = root.clipboard_get()
        except Exception:
            return ""
        if not raw or not isinstance(raw, str):
            return ""
        if config.win_tray is not None:
            ext = config.win_tray.extract_supported_url(raw)
            if ext:
                return router.normalize_url(ext)
        norm = router.normalize_url(raw.strip())
        if router.detect_platform(norm) != "other" or router.is_direct_media(norm):
            return norm
        if norm.startswith(("http://", "https://")) and " " not in norm and len(norm) <= 1024:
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
        if router.needs_proxy(u):
            proxy_var.set(True)
        config.log(f"从剪贴板识别链接：{u}")
        _do_fetch()

    def _on_focus_in(_event=None):
        u = _read_clipboard_url()
        if u and u != router.normalize_url(url_var.get().strip()) and u != last_clip_seen.get("url"):
            last_clip_seen["url"] = u
            status_var.set(f"检测到剪贴板链接（{router.platform_name(router.detect_platform(u))}），点「粘贴」即可获取画质")

    def _paste_and_play():
        u = _read_clipboard_url()
        if not u:
            try:
                raw = (root.clipboard_get() or "").strip()
            except Exception:
                raw = ""
            if raw:
                u = router.normalize_url(raw)
        if not u:
            messagebox.showinfo("提示", "剪贴板为空，或未检测到受支持的直播/视频链接。")
            return
        url_var.set(u)
        if router.needs_proxy(u):
            proxy_var.set(True)
        config.log(f"一键粘贴并秒播：{u}")
        _do_play(u, "smart")

    def _on_url_paste(_event=None):
        def _after_paste():
            raw = url_var.get().strip()
            if not raw:
                return
            u = router.normalize_url(raw)
            if u and u != raw:
                url_var.set(u)
            if u and router.needs_proxy(u) and not proxy_var.get():
                proxy_var.set(True)
            # 对 B站 / 抖音点播链接静默后台预热元数据与直链，点击播放时 0ms 解析直出
            if u and router.detect_platform(u) == "bilibili" and "/video/BV" in u:
                def _prefetch_bili(target_u=u):
                    try:
                        quality._ytdlp_info(target_u, None)
                    except Exception:
                        pass
                threading.Thread(target=_prefetch_bili, daemon=True).start()
            elif u and router.detect_platform(u) == "douyin" and router.is_vod(u) and config.douyin_mod is not None:
                def _prefetch_dy(target_u=u):
                    try:
                        config.douyin_mod.fetch(target_u)
                    except Exception:
                        pass
                threading.Thread(target=_prefetch_dy, daemon=True).start()
        root.after(20, _after_paste)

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
                f"{st_prefix}{grp}{it.get('name','')}{live_title} | {positions.quality_display_name(it.get('quality','best'))} | {it.get('url','')}{proxy_mark}",
            )

    def _check_fav_live_status():
        if config.live_radar is None:
            messagebox.showinfo("提示", "未加载 live_radar 模块。")
            return
        if not favorites:
            messagebox.showinfo("提示", "当前收藏列表为空。")
            return
        radar_btn.config(state="disabled")
        status_var.set(f"正在并发检测 {len(favorites)} 个收藏的开播状态…")

        def worker():
            res = config.live_radar.check_many(favorites, max_workers=6, timeout=8.0)
            live_cnt = sum(1 for v in res.values() if v.get("live") is True)

            def _done():
                fav_live_status.clear()
                fav_live_status.update(res)
                _refresh_fav_list()
                radar_btn.config(state="normal")
                status_var.set(f"开播检测完成：{live_cnt} 个直播中 / 共 {len(res)} 个收藏")
                config.log(f"开播雷达检测完成：{live_cnt}/{len(res)} 正在直播（已置顶高亮）。")
            root.after(0, _done)

        threading.Thread(target=worker, daemon=True).start()

    def _add_favorite():
        name = anchor_var.get().strip()
        url = router.normalize_url(url_var.get().strip())
        qual = fav_qual_var.get().strip() or _selected_quality() or "best"
        group = fav_group_var.get().strip()
        if not name:
            messagebox.showwarning("提示", "请填主播名。")
            return
        if not url:
            messagebox.showwarning("提示", "请先粘贴直播间链接。")
            return
        item = {"name": name, "url": url, "quality": qual, "proxy": bool(proxy_var.get())}
        if group:
            item["group"] = group
        favorites.append(item)
        positions.save_favorites(favorites)
        _refresh_fav_list()
        anchor_var.set("")
        config.log(f"已收藏：{name}（画质 {qual}" + (f"，分组 {group}" if group else "") + "）。")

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
        positions.save_favorites(favorites)
        _refresh_fav_list()
        config.log(f"已删除收藏：{fav.get('name')}。")

    def _make_shortcut():
        fav = _selected_favorite()
        if not fav:
            messagebox.showwarning("提示", "请先选中一个收藏，再从该收藏生成快捷方式。")
            return
        try:
            result = positions.create_shortcut(fav.get("name", ""), fav["url"],
                                               fav.get("quality", "best"), fav.get("proxy", False))
            if result is None:
                messagebox.showwarning("重名", "桌面已有同名快捷方式，请先改主播名或删除旧的，"
                                             "本工具不会覆盖已有快捷方式。")
            else:
                messagebox.showinfo("完成", f"已生成：\n{result}")
        except Exception as exc:
            messagebox.showerror("失败", str(exc))

    def _export_favorites_gui():
        p = filedialog.asksaveasfilename(
            title="导出收藏列表",
            initialdir=str(config.BASE),
            initialfile="livepot_favorites.json",
            defaultextension=".json",
            filetypes=[("LivePot JSON 备份", "*.json"), ("纯文本链接清单", "*.txt")],
        )
        if not p:
            return
        try:
            r = positions.export_favorites(p, items=favorites)
            config.log(f"已导出 {r['count']} 条收藏：{r['path']}")
            messagebox.showinfo("导出完成", f"已导出 {r['count']} 条收藏到：\n{r['path']}")
        except Exception as exc:
            messagebox.showerror("导出失败", str(exc))

    def _import_favorites_gui():
        nonlocal favorites
        p = filedialog.askopenfilename(
            title="导入收藏（JSON 备份或 TXT 链接清单）",
            initialdir=str(config.BASE),
            filetypes=[("JSON / TXT 文件", "*.json *.txt"), ("所有文件", "*.*")],
        )
        if not p:
            return
        try:
            r = positions.import_favorites(p, existing=favorites, merge=True, save=True)
            favorites = r["favorites"]
            _refresh_fav_list()
            msg = f"新增 {r['added']} 条，跳过重复 {r['skipped']} 条，当前共 {r['total']} 条收藏。"
            config.log(f"导入收藏完成：{msg}")
            messagebox.showinfo("导入完成", msg)
        except Exception as exc:
            messagebox.showerror("导入失败", str(exc))

    # --- 播放历史操作 ---
    def _refresh_history_list():
        nonlocal history_items
        history_items = positions.load_history()
        hist_list.delete(0, "end")
        for it in history_items:
            t_str = time.strftime("%m-%d %H:%M", time.localtime(it.get("ts") or 0))
            plat = router.platform_name(it.get("platform") or router.detect_platform(it.get("url", "")))
            title = it.get("title") or it.get("author") or it.get("url", "")
            if len(title) > 42:
                title = title[:42] + "…"
            pos = int(it.get("position_ms") or 0)
            pos_txt = f" · 上次 {positions._fmt_ms(pos)}" if pos > 5000 else ""
            hist_list.insert(
                "end",
                f"[{t_str}] {plat} · {title} | {positions.quality_display_name(it.get('quality', 'best'))}{pos_txt}",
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
        config.log(f"已复制链接：{it['url']}")

    def _history_to_fav():
        it = _selected_history()
        if not it:
            return
        name = (it.get("author") or it.get("title") or router.platform_name(it.get("platform", "")))[:24]
        favorites.append({
            "name": name,
            "url": it["url"],
            "quality": it.get("quality", "best"),
            "proxy": bool(it.get("proxy")),
        })
        positions.save_favorites(favorites)
        _refresh_fav_list()
        config.log(f"已从历史转入收藏：{name}")

    def _del_history_item():
        it = _selected_history()
        if not it:
            return
        history_items.remove(it)
        positions.save_history(history_items)
        _refresh_history_list()

    def _clear_history():
        if not history_items:
            return
        if not messagebox.askyesno("确认清空", "确定清空全部播放历史？"):
            return
        positions.save_history([])
        _refresh_history_list()
        config.log("播放历史已清空。")

    # --- 日志工具栏 ---
    def _copy_all_log():
        txt = log_text.get("1.0", "end").strip()
        if txt:
            root.clipboard_clear()
            root.clipboard_append(txt)
            status_var.set("日志已复制到剪贴板")

    def _open_log_file():
        if config.LOG_FILE.exists():
            try:
                os.startfile(str(config.LOG_FILE))
            except Exception as exc:
                messagebox.showerror("打开失败", str(exc))
        else:
            messagebox.showinfo("提示", "暂无 run.log 文件。")

    def _clear_log_view():
        log_text.config(state="normal")
        log_text.delete("1.0", "end")
        log_text.config(state="disabled")

    def _open_cache_dir():
        config.CACHE_DIR.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(config.CACHE_DIR))
        except Exception as exc:
            messagebox.showerror("打开失败", str(exc))

    def _do_clean_cache():
        if not messagebox.askyesno("清理缓存", "确定清理 cache\\ 下已下载的视频和临时字幕？（会保留翻译模型就绪缓存）"):
            return
        r = env.clean_cache(keep_meta=True)
        msg = f"清理完成：删除 {r['deleted']} 个文件，释放 {r['freed_mb']:.2f} MB。"
        config.log(msg)
        messagebox.showinfo("清理缓存", msg)

    def _do_doctor():
        doctor_btn.config(state="disabled")
        status_var.set("正在执行全项体检…")

        def worker():
            doc = env.run_doctor()
            config.log("全项体检完成：\n" + doc["report"])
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
            config.log("全局热键触发：剪贴板中未检测到受支持的直播/视频链接。")
            if tray_holder.get("ctrl"):
                tray_holder["ctrl"].notify("LivePot", "剪贴板中未识别到直播或视频链接")
            return
        url_var.set(u)
        if router.needs_proxy(u):
            proxy_var.set(True)
        config.log(f"热键 Ctrl+Alt+P 播放剪贴板链接：{u}")
        if tray_holder.get("ctrl"):
            tray_holder["ctrl"].notify("LivePot 正在打开", f"{router.platform_name(router.detect_platform(u))}：{u[:48]}")
        _do_play(u, "smart")

    def _play_latest_history():
        items = positions.load_history()
        if not items:
            _show_main_window()
            return
        top_it = items[0]
        url_var.set(top_it["url"])
        proxy_var.set(bool(top_it.get("proxy")))
        _do_play(top_it["url"], top_it.get("quality", "best"))

    def _save_ui_toggles():
        ucfg = config._ui_cfg()
        ucfg["minimize_to_tray"] = bool(tray_min_var.get())
        ucfg["hotkey_enabled"] = bool(hotkey_var.get())
        try:
            config._save_ui_cfg(ucfg)
        except Exception:
            pass
        tc = tray_holder.get("ctrl")
        if tc is not None:
            ok = tc.set_hotkey(ucfg["hotkey_enabled"])
            if ucfg["hotkey_enabled"]:
                config.log("全局热键 Ctrl+Alt+P 已启用（一键播放剪贴板链接）。" if ok else "全局热键 Ctrl+Alt+P 注册失败（可能被其他软件占用）。")
            else:
                config.log("全局热键 Ctrl+Alt+P 已关闭。")

    def _on_unmap(_event=None):
        try:
            if tray_min_var.get() and tray_holder.get("ctrl") is not None and root.state() == "iconic":
                root.withdraw()
                tray_holder["ctrl"].notify("LivePot 已最小化到托盘", "左键托盘图标恢复窗口，右键可快速操作")
        except Exception:
            pass

    bridge_holder = {"srv": None}

    def _on_bridge_play(payload):
        def _dispatch():
            u = payload["url"]
            q = payload.get("quality") or "smart"
            url_var.set(u)
            if payload.get("proxy") is not None:
                proxy_var.set(bool(payload["proxy"]))
            elif router.needs_proxy(u):
                proxy_var.set(True)
            if payload.get("translate") is not None:
                translate_var.set(bool(payload["translate"]))
            if payload.get("danmaku") is not None:
                danmaku_var.set(bool(payload["danmaku"]))
            config.log(f"收到浏览器扩展一键播放请求：{u}（画质={q}）")
            _do_play(u, q)
        root.after(0, _dispatch)

    def _on_bridge_split(payload):
        urls = payload.get("urls") or []
        q = payload.get("quality") or "smart"
        if len(urls) >= 2:
            threading.Thread(
                target=lambda: players.play_split_screen(urls[0], urls[1], quality_name=q),
                daemon=True,
            ).start()

    def _bridge_get_status():
        media = players.get_last_media() or {}
        is_play = (not config._play_done.is_set()) and bool(media)
        is_rec = bool(rec_state.get("rec") is not None and rec_state["rec"].is_running)
        if not is_play and not is_rec:
            return {}
        return {
            "playing": is_play,
            "platform": router.platform_name(media.get("platform") or ""),
            "quality": media.get("quality") or "",
            "title": last_meta_cache.get("author") or last_meta_cache.get("title") or "",
            "recording": is_rec,
        }

    def _on_bridge_record(action):
        is_rec = bool(rec_state.get("rec") is not None and rec_state["rec"].is_running)
        if action == "stop" or (action == "toggle" and is_rec):
            root.after(0, lambda: _stop_recording(silent=False))
            return {"recording": False, "msg": "已停止无损录制。"}
        if config._play_done.is_set() or not players.get_last_media():
            return {"recording": False, "msg": "当前没有正在播放的直播，请先开始播放。"}
        root.after(0, _toggle_recording)
        return {"recording": True, "msg": "已启动当前直播无损录制。"}

    try:
        bsrv = bridge.BridgeServer(
            on_play=_on_bridge_play,
            on_split=_on_bridge_split,
            on_record=_on_bridge_record,
            get_status=_bridge_get_status,
        )
        if bsrv.start():
            bridge_holder["srv"] = bsrv
            bridge_pill_var.set(f"● 扩展桥 127.0.0.1:{bsrv.actual_port}")
        else:
            bridge_pill_var.set("○ 扩展桥未启动（端口占用）")
    except Exception as exc:
        bridge_pill_var.set("○ 扩展桥跳过")
        config.log(f"浏览器唤起桥初始化跳过：{exc}")

    def _on_main_close():
        bs = bridge_holder.get("srv")
        bridge_holder["srv"] = None
        if bs is not None:
            try:
                bs.stop()
            except Exception:
                pass
        _close_hud_bar()
        _stop_caption(silent=True, sync=True)
        _stop_danmaku(silent=True, sync=True)
        _stop_recording(silent=True, sync=True)
        _stop_live_monitor()
        if config.douyin_mod is not None and hasattr(config.douyin_mod, "shutdown_pool"):
            try:
                config.douyin_mod.shutdown_pool()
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

    if config.win_tray is not None:
        try:
            tc = config.win_tray.TrayController(
                tooltip=f"LivePot v{config.VERSION}",
                icon_exe=config.POTPLAYER,
                menu_items=[
                    ("显示主窗口", lambda: root.after(0, _show_main_window)),
                    ("播放最近一条", lambda: root.after(0, _play_latest_history)),
                    ("播放刚开播主播", lambda: root.after(0, _play_last_went_live)),
                    ("播放剪贴板链接 (Ctrl+Alt+P)", lambda: root.after(0, _play_clipboard_direct)),
                    ("展开全屏悬浮条", lambda: root.after(0, lambda: _ensure_hud_bar(expand_now=True))),
                    ("📸 带字幕截屏 (Ctrl+Shift+S)", lambda: root.after(0, _take_bilingual_screenshot)),
                    ("---", None),
                    ("停止实时字幕", lambda: root.after(0, lambda: _stop_caption(silent=False))),
                    ("关闭直播弹幕", lambda: root.after(0, lambda: _stop_danmaku(silent=False))),
                    ("---", None),
                    ("退出 LivePot", lambda: root.after(0, _on_main_close)),
                ],
                on_left_click=lambda: root.after(0, _show_main_window),
                on_hotkey=lambda: root.after(0, _play_clipboard_direct),
                hotkey_enabled=bool(hotkey_var.get()),
                log_fn=config.log,
            )
            if tc.start():
                tray_holder["ctrl"] = tc
        except Exception as exc:
            config.log(f"系统托盘初始化跳过：{exc}")

    # 绑定
    paste_btn.config(command=_paste_and_fetch)
    paste_play_btn.config(command=_paste_and_play)
    fetch_btn.config(command=_do_fetch)
    queue_btn.config(command=_open_queue_dialog)
    split_btn.config(command=_open_split_dialog)
    theme_btn.config(command=_toggle_theme)
    play_btn.config(command=_do_play)
    translate_chk.config(command=_save_translate_toggle)
    danmaku_chk.config(command=_save_danmaku_toggle)
    hud_chk.config(command=_toggle_hud_setting)
    danmaku_cfg_btn.config(command=_open_danmaku_settings)
    translate_cfg_btn.config(command=_open_translate_settings)
    export_srt_btn.config(command=_do_export_srt)
    rec_btn.config(command=_toggle_recording)
    stop_cap_btn.config(command=lambda: _stop_caption(silent=False))
    unlock_ct_btn.config(command=_unlock_caption_click_through)
    ext_btn.config(command=_open_extension_guide)
    cookie_box.bind("<<ComboboxSelected>>", _save_cookie)
    pick_ck_btn.config(command=_pick_cookie_file)
    check_login_btn.config(command=_check_login)
    qr_btn.config(command=_qr_login)
    diag_btn.config(command=_do_diagnose)
    tune_pot_btn.config(command=_open_pot_tuner_dialog)
    add_btn.config(command=_add_favorite)
    play_fav_btn.config(command=_play_favorite)
    radar_btn.config(command=_check_fav_live_status)
    monitor_chk.config(command=_toggle_live_monitor)
    auto_rec_chk.config(command=_toggle_auto_record_live)
    del_fav_btn.config(command=_del_favorite)
    shortcut_btn.config(command=_make_shortcut)
    export_fav_btn.config(command=_export_favorites_gui)
    import_fav_btn.config(command=_import_favorites_gui)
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
    open_rec_btn.config(command=_open_recordings_dir)
    clean_cache_btn.config(command=_do_clean_cache)
    doctor_btn.config(command=_do_doctor)
    bench_btn.config(command=_do_bench)
    stats_btn.config(command=_show_watch_stats)
    upd_btn.config(command=_check_updates_gui)
    tray_chk.config(command=_save_ui_toggles)
    hotkey_chk.config(command=_save_ui_toggles)
    url_entry.bind("<Return>", lambda e: _do_fetch())
    url_entry.bind("<<Paste>>", _on_url_paste)
    root.bind("<F5>", lambda e: _do_fetch())
    root.bind("<Control-Return>", lambda e: _do_play())
    root.bind("<Control-Shift-V>", lambda e: _paste_and_play())
    root.bind("<Control-Shift-v>", lambda e: _paste_and_play())
    root.bind("<Control-Shift-S>", _take_bilingual_screenshot)
    root.bind("<Control-Shift-s>", _take_bilingual_screenshot)
    root.bind("<Control-d>", lambda e: _toggle_theme())
    root.bind("<Control-r>", lambda e: _toggle_recording())
    root.bind("<FocusIn>", _on_focus_in)
    root.bind("<Unmap>", _on_unmap)
    root.protocol("WM_DELETE_WINDOW", _on_main_close)

    _apply_current_theme()
    if monitor_var.get():
        _start_live_monitor()
    if translate_var.get() and config.asr_engine is not None and hasattr(config.asr_engine, "prewarm_models"):
        config.asr_engine.prewarm_models(config._translate_cfg(), log_fn=config.log)

    _refresh_fav_list()
    _refresh_history_list()
    config.log(f"LivePot v{config.VERSION} 启动（PID={os.getpid()}，DPI={dpi_mode}，主题={cur_theme['name']}，{time.strftime('%Y-%m-%d %H:%M:%S')}）。"
               f"PotPlayer={'OK' if config.POTPLAYER else '缺失'}，ffmpeg={'OK' if config.FFMPEG else '缺失'}，"
               f"托盘={'OK' if tray_holder.get('ctrl') else '关闭'}。")
    root.after(200, _poll_log)
    root.mainloop()
