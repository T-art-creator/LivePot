# -*- coding: utf-8 -*-
"""LivePot 独立置顶无边框字幕窗（Tkinter，1.5.0 历史增强版）。

特性：
- overrideredirect(True) + -topmost + 半透明黑底
- 上排英文小字灰色，下排中文大字白色，支持 [双语] / [仅中] / [仅英] 一键切换
- 支持鼠标拖动与位置/字号/透明度/模式持久化回调（on_state_change），初始坐标自动钳制到屏幕可见区
- 支持一键复制最新字幕（copy_last）、最近 500 条双语历史回看/实时关键词搜索/全部复制/UTF-8-SIG (.txt/.srt) 导出面板（toggle_history / export_history）
- 支持 Windows 点击穿透（WS_EX_TRANSPARENT）
- 线程安全：show() / set_status() / set_mode() / close() 均可从后台线程安全调用
"""
import collections
import ctypes
import os
import threading
import time
import tkinter as tk
from tkinter import filedialog


GWL_EXSTYLE = -20
GWLP_HWNDPARENT = -8
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040

TOPMOST_HEARTBEAT_MS = 250
HISTORY_MAXLEN = 500


def _resolve_win32_hwnd(user32, hwnd_val):
    get_parent = user32.GetParent
    get_parent.argtypes = [ctypes.c_void_p]
    get_parent.restype = ctypes.c_void_p
    parent_hwnd = get_parent(ctypes.c_void_p(hwnd_val))
    return ctypes.c_void_p(parent_hwnd if parent_hwnd else hwnd_val)


def _win32_long_ptr_funcs(user32):
    is_64bit = ctypes.sizeof(ctypes.c_void_p) == 8
    long_ptr = ctypes.c_ssize_t
    if is_64bit and hasattr(user32, "GetWindowLongPtrW") and hasattr(user32, "SetWindowLongPtrW"):
        get_long = user32.GetWindowLongPtrW
        set_long = user32.SetWindowLongPtrW
    else:
        get_long = user32.GetWindowLongW
        set_long = user32.SetWindowLongW
    get_long.argtypes = [ctypes.c_void_p, ctypes.c_int]
    get_long.restype = long_ptr
    set_long.argtypes = [ctypes.c_void_p, ctypes.c_int, long_ptr]
    set_long.restype = long_ptr
    return get_long, set_long


def _apply_win32_overlay_styles(hwnd_val, click_through=False, detach_owner=True):
    """64 位安全设置浮窗扩展样式（置顶、不抢焦点、不占任务栏、可选点击穿透），兼容全屏播放器覆盖。"""
    if os.name != "nt" or not hwnd_val:
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        get_long, set_long = _win32_long_ptr_funcs(user32)
        target_hwnd = _resolve_win32_hwnd(user32, hwnd_val)

        if detach_owner:
            # 解除与主窗口的 owner 绑定，防止主窗口被全屏播放器覆盖或最小化时连带隐藏字幕窗
            set_long(target_hwnd, GWLP_HWNDPARENT, 0)

        style = int(get_long(target_hwnd, GWL_EXSTYLE))
        new_style = style | WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        if click_through:
            new_style |= WS_EX_TRANSPARENT
        else:
            new_style &= ~WS_EX_TRANSPARENT
        set_long(target_hwnd, GWL_EXSTYLE, new_style)

        set_window_pos = user32.SetWindowPos
        set_window_pos.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
        ]
        set_window_pos.restype = ctypes.c_int
        set_window_pos(
            target_hwnd,
            ctypes.c_void_p(HWND_TOPMOST),
            0, 0, 0, 0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW | SWP_FRAMECHANGED,
        )
        return True
    except Exception:
        return False


def _assert_win32_topmost(hwnd_val):
    """非激活重申 HWND_TOPMOST Z 序，保证在 PotPlayer 全屏/点击后仍保持浮于最前且不抢焦点。"""
    if os.name != "nt" or not hwnd_val:
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        target_hwnd = _resolve_win32_hwnd(user32, hwnd_val)
        set_window_pos = user32.SetWindowPos
        set_window_pos.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
        ]
        set_window_pos.restype = ctypes.c_int
        set_window_pos(
            target_hwnd,
            ctypes.c_void_p(HWND_TOPMOST),
            0, 0, 0, 0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
        )
        return True
    except Exception:
        return False

DISPLAY_MODES = ("bilingual", "zh", "en")
DISPLAY_MODE_LABELS = {
    "bilingual": "双语",
    "zh": "仅中",
    "en": "仅英",
}


def _format_srt_time(seconds):
    """将秒数格式化为 SRT 时间戳 HH:MM:SS,mmm（小于 0 钳制为 0）。"""
    try:
        val = float(seconds)
    except (TypeError, ValueError):
        val = 0.0
    if val < 0.0 or val != val:
        val = 0.0
    total_ms = int(round(val * 1000.0))
    ms = total_ms % 1000
    total_s = total_ms // 1000
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _format_rel_time(seconds):
    """将相对秒数格式化为 HH:MM:SS。"""
    try:
        val = float(seconds)
    except (TypeError, ValueError):
        val = 0.0
    if val < 0.0 or val != val:
        val = 0.0
    total_s = int(val)
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def _unpack_history_item(item):
    """兼容解包历史记录条目，统一返回 (ts_str, rel_sec, en, zh)。"""
    if len(item) >= 4:
        return item[0], float(item[1]), item[2], item[3]
    ts_str, en_s, zh_s = item
    return ts_str, 0.0, en_s, zh_s


def _match_history_item(item, query_lower):
    """大小写不敏感子串匹配英文或中文字幕。"""
    if not query_lower:
        return True
    _, _, en_s, zh_s = _unpack_history_item(item)
    return (query_lower in (en_s or "").lower()) or (query_lower in (zh_s or "").lower())


class CaptionWindow:
    """独立置顶无边框双语字幕窗。"""

    def __init__(self, parent=None, font_size=28, opacity=0.85, on_close=None,
                 display_mode="bilingual", x=None, y=None, width=None,
                 on_state_change=None):
        self._owns_root = parent is None
        self.win = tk.Tk() if self._owns_root else tk.Toplevel(parent)
        self._on_close = on_close
        self._on_state_change = on_state_change
        self._closed = False
        self._font_size = max(14, min(64, int(font_size or 28)))
        self._opacity = max(0.25, min(1.0, float(opacity if opacity is not None else 0.85)))
        mode = (display_mode or "bilingual").strip().lower()
        self._display_mode = mode if mode in DISPLAY_MODES else "bilingual"
        self._click_through = False
        self._drag_x = 0
        self._drag_y = 0
        self._dragging = False
        self._drag_moved = False
        self._win_x = None
        self._win_y = None
        self._win_w = None

        self._started_at = time.monotonic()
        self._data_lock = threading.Lock()
        self._history = collections.deque(maxlen=HISTORY_MAXLEN)  # (ts_str, rel_sec, en, zh)
        self._last_en = ""
        self._last_zh = ""
        self._last_status = "LivePot 实时翻译准备中…（可拖动；点 × 关闭）"
        self._status_flash_after = None
        self._topmost_after = None
        self._win32_styled = False
        self._history_win = None
        self._history_text = None
        self._history_search_var = None
        self._history_search_entry = None
        self._history_search_placeholder = None
        self._history_count_lbl = None
        self._history_query = ""
        self._history_match_count = 0
        self._history_total_count = 0

        self.win.title("LivePot 实时字幕")
        self.win.overrideredirect(True)
        self.win.configure(bg="#111111")
        try:
            self.win.wm_attributes("-topmost", True)
            self.win.wm_attributes("-alpha", self._opacity)
        except Exception:
            pass

        self._container = tk.Frame(self.win, bg="#111111", padx=18, pady=10)
        self._container.pack(fill="both", expand=True)

        # 顶部极简控制条（状态提示 + 模式/复制/历史/字号/穿透/关闭）
        bar = tk.Frame(self._container, bg="#111111")
        bar.pack(fill="x", pady=(0, 4))

        self._status_lbl = tk.Label(
            bar,
            text=self._last_status,
            fg="#7E7E7E",
            bg="#111111",
            font=("Microsoft YaHei UI", 9),
            anchor="w",
        )
        self._status_lbl.pack(side="left", fill="x", expand=True)

        btn_style = dict(
            bg="#222222",
            fg="#CCCCCC",
            activebackground="#3A3A3A",
            activeforeground="#FFFFFF",
            bd=0,
            padx=6,
            pady=1,
            font=("Microsoft YaHei UI", 9),
            cursor="hand2",
        )
        self._mode_btn = tk.Button(
            bar,
            text=DISPLAY_MODE_LABELS[self._display_mode],
            command=self.cycle_mode,
            **btn_style,
        )
        self._mode_btn.pack(side="left", padx=2)
        self._copy_btn = tk.Button(bar, text="复制", command=self.copy_last, **btn_style)
        self._copy_btn.pack(side="left", padx=2)
        self._hist_btn = tk.Button(bar, text="历史", command=self.toggle_history, **btn_style)
        self._hist_btn.pack(side="left", padx=2)
        tk.Button(bar, text="A-", command=lambda: self.set_font(self._font_size - 2), **btn_style).pack(side="left", padx=2)
        tk.Button(bar, text="A+", command=lambda: self.set_font(self._font_size + 2), **btn_style).pack(side="left", padx=2)
        self._ct_btn = tk.Button(bar, text="穿透:关", command=self.toggle_click_through, **btn_style)
        self._ct_btn.pack(side="left", padx=2)
        tk.Button(bar, text="×", command=self.close, **btn_style).pack(side="left", padx=(2, 0))

        # 上排英文小字灰
        self._en_lbl = tk.Label(
            self._container,
            text="",
            fg="#B8B8B8",
            bg="#111111",
            font=("Microsoft YaHei UI", self._en_font_px()),
            justify="center",
            wraplength=980,
        )
        self._en_lbl.pack(fill="x", pady=(0, 4))

        # 下排中文大字白
        self._zh_lbl = tk.Label(
            self._container,
            text="等待语音输入…",
            fg="#FFFFFF",
            bg="#111111",
            font=("Microsoft YaHei UI", self._font_size, "bold"),
            justify="center",
            wraplength=980,
        )
        self._zh_lbl.pack(fill="x")

        # 绑定拖动（含松开持久化）与滚轮调字号
        for widget in (self.win, self._container, bar, self._status_lbl, self._en_lbl, self._zh_lbl):
            widget.bind("<ButtonPress-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._on_drag)
            widget.bind("<ButtonRelease-1>", self._end_drag)
            widget.bind("<MouseWheel>", self._on_wheel)

        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.reposition(x=x, y=y, width=width)
        self._render_caption()
        self._schedule_topmost_heartbeat()

    def _en_font_px(self):
        return max(12, int(round(self._font_size * 0.58)))

    def get_state(self):
        """返回当前窗口持久化状态字典。"""
        x = self._win_x
        y = self._win_y
        w = self._win_w
        try:
            if not self._closed:
                ww = self.win.winfo_width()
                if ww > 10:
                    x = self.win.winfo_x()
                    y = self.win.winfo_y()
                    w = ww
        except Exception:
            pass
        return {
            "win_x": x,
            "win_y": y,
            "win_w": w,
            "font_size": self._font_size,
            "opacity": round(self._opacity, 3),
            "display_mode": self._display_mode,
        }

    def _notify_state_change(self):
        cb = self._on_state_change
        if cb is None or self._closed:
            return
        try:
            cb(self.get_state())
        except Exception:
            pass

    def _start_drag(self, event):
        self._dragging = True
        self._drag_moved = False
        self._drag_x = event.x_root - self.win.winfo_x()
        self._drag_y = event.y_root - self.win.winfo_y()

    def _on_drag(self, event):
        if not self._dragging:
            return
        x = event.x_root - self._drag_x
        y = event.y_root - self._drag_y
        try:
            sw = max(320, self.win.winfo_screenwidth())
            sh = max(240, self.win.winfo_screenheight())
            ww = self.win.winfo_width()
            if ww <= 10:
                ww = self._win_w or 640
            x = max(-ww + 80, min(x, sw - 80))
            y = max(0, min(y, sh - 40))
        except Exception:
            pass
        self._drag_moved = True
        self._win_x = int(x)
        self._win_y = int(y)
        self.win.geometry(f"+{int(x)}+{int(y)}")

    def _end_drag(self, event=None):
        was_moved = self._drag_moved
        self._dragging = False
        self._drag_moved = False
        if not was_moved or self._closed:
            return
        try:
            self.win.update_idletasks()
            if self.win.winfo_width() > 10:
                self._win_x = self.win.winfo_x()
                self._win_y = self.win.winfo_y()
                self._win_w = self.win.winfo_width()
        except Exception:
            pass
        self._notify_state_change()

    def _on_wheel(self, event):
        delta = 2 if getattr(event, "delta", 0) > 0 else -2
        self.set_font(self._font_size + delta)

    def _run_ui(self, fn):
        if self._closed:
            return
        try:
            self.win.after(0, fn)
        except Exception:
            pass

    def _is_main_thread(self):
        return threading.current_thread() is threading.main_thread()

    def _format_caption_text(self, en, zh):
        en_s = (en or "").strip()
        zh_s = (zh or "").strip()
        if not en_s and not zh_s:
            return ""
        if self._display_mode == "zh":
            return zh_s or en_s
        if self._display_mode == "en":
            return en_s or zh_s
        if zh_s and en_s:
            return f"{zh_s}\n{en_s}"
        return zh_s or en_s

    def _ensure_en_packed(self):
        if not self._en_lbl.winfo_manager():
            self._en_lbl.pack(fill="x", pady=(0, 4), before=self._zh_lbl)

    def _render_caption(self):
        if self._closed:
            return
        with self._data_lock:
            en_s = self._last_en
            zh_s = self._last_zh
        mode = self._display_mode
        if not en_s and not zh_s:
            if mode == "bilingual":
                self._ensure_en_packed()
                self._en_lbl.config(text="")
            else:
                self._en_lbl.config(text="")
                self._en_lbl.pack_forget()
            self._zh_lbl.config(text="等待语音输入…")
            return

        if mode == "en":
            self._en_lbl.config(text="")
            self._en_lbl.pack_forget()
            self._zh_lbl.config(text=en_s or zh_s)
        elif mode == "zh":
            if zh_s:
                self._en_lbl.config(text="")
                self._en_lbl.pack_forget()
                self._zh_lbl.config(text=zh_s)
            else:
                self._ensure_en_packed()
                self._en_lbl.config(text="（暂无译文，显示英文）")
                self._zh_lbl.config(text=en_s)
        else:
            self._ensure_en_packed()
            if zh_s:
                self._en_lbl.config(text=en_s)
                self._zh_lbl.config(text=zh_s)
            else:
                # 无翻译后端时，把英文放大到主排方便阅读
                self._en_lbl.config(text="（仅英文字幕）")
                self._zh_lbl.config(text=en_s)

    def _flash_status(self, msg, duration_ms=1800):
        if self._closed:
            return
        if self._status_flash_after is not None:
            try:
                self.win.after_cancel(self._status_flash_after)
            except Exception:
                pass
            self._status_flash_after = None
        self._status_lbl.config(text=msg)

        def _restore():
            self._status_flash_after = None
            if not self._closed:
                self._status_lbl.config(text=self._last_status)

        try:
            self._status_flash_after = self.win.after(duration_ms, _restore)
        except Exception:
            pass

    def show(self, en, zh):
        """线程安全：更新上排英文 + 下排中文并写入历史队列。"""
        en_s = (en or "").strip()
        zh_s = (zh or "").strip()
        ts_str = time.strftime("%H:%M:%S")
        rel_sec = round(max(0.0, time.monotonic() - self._started_at), 3)
        with self._data_lock:
            self._last_en = en_s
            self._last_zh = zh_s
            if en_s or zh_s:
                self._history.append((ts_str, rel_sec, en_s, zh_s))

        def _apply():
            if self._closed:
                return
            self._render_caption()
            self._refresh_history_view()
            self._keep_topmost()

        self._run_ui(_apply)

    def set_status(self, text):
        """线程安全：更新顶部状态行。"""
        msg = (text or "").strip()
        self._last_status = msg

        def _apply():
            if self._closed:
                return
            if self._status_flash_after is not None:
                try:
                    self.win.after_cancel(self._status_flash_after)
                except Exception:
                    pass
                self._status_flash_after = None
            self._status_lbl.config(text=msg)

        self._run_ui(_apply)

    def set_mode(self, mode):
        """切换字幕显示模式（bilingual / zh / en）并立即重绘最后一条字幕。"""
        m = (mode or "bilingual").strip().lower()
        if m not in DISPLAY_MODES:
            m = "bilingual"
        self._display_mode = m

        def _apply():
            if self._closed:
                return
            self._mode_btn.config(text=DISPLAY_MODE_LABELS[self._display_mode])
            self._render_caption()

        if self._is_main_thread():
            _apply()
        else:
            self._run_ui(_apply)
        self._notify_state_change()
        return self._display_mode

    def cycle_mode(self):
        """循环切换显示模式：bilingual -> zh -> en -> bilingual。"""
        idx = DISPLAY_MODES.index(self._display_mode)
        return self.set_mode(DISPLAY_MODES[(idx + 1) % len(DISPLAY_MODES)])

    def copy_last(self):
        """复制最新一条字幕（按当前显示模式格式化）到剪贴板并短暂提示。"""
        with self._data_lock:
            text = self._format_caption_text(self._last_en, self._last_zh)

        def _apply():
            if self._closed:
                return
            if not text:
                self._flash_status("暂无可复制的字幕")
                return
            try:
                self.win.clipboard_clear()
                self.win.clipboard_append(text)
                self.win.update_idletasks()
            except Exception:
                pass
            self._flash_status("已复制最新字幕")

        if self._is_main_thread():
            _apply()
        else:
            self._run_ui(_apply)
        return text

    def get_history(self, limit=None, query=""):
        """返回字幕历史 [(ts_str, rel_sec, en, zh), ...]，支持可选关键词过滤与条数上限。"""
        with self._data_lock:
            items = list(self._history)
        q = (query or "").strip().lower()
        if q:
            items = [item for item in items if _match_history_item(item, q)]
        if limit is None or limit <= 0:
            return items
        return items[-int(limit):]

    def copy_history(self, limit=None, query=None):
        """复制双语字幕历史到剪贴板（默认复制全部缓冲历史，可按条数或关键词过滤）。"""
        q = (query or "").strip()
        items = self.get_history(limit=limit, query=q)
        lines = []
        for item in items:
            ts_str, rel_sec, en_s, zh_s = _unpack_history_item(item)
            parts = [f"[{ts_str} | {_format_rel_time(rel_sec)}]"]
            if zh_s:
                parts.append(zh_s)
            if en_s:
                parts.append(en_s)
            lines.append("\n".join(parts))
        text = "\n\n".join(lines)

        def _apply():
            if self._closed:
                return
            if not text:
                self._flash_status("暂无匹配的字幕记录" if q else "暂无历史字幕")
                return
            try:
                self.win.clipboard_clear()
                self.win.clipboard_append(text)
                self.win.update_idletasks()
            except Exception:
                pass
            self._flash_status(f"已复制 {len(items)} 条字幕")

        if self._is_main_thread():
            _apply()
        else:
            self._run_ui(_apply)
        return text

    def export_history(self, path, fmt=None, query=None):
        """将字幕历史导出为 UTF-8-SIG 格式的 .txt 或 .srt 文件，返回导出条数。

        - fmt=None 时根据 path 扩展名自动判断（.srt -> 'srt'，其余默认 'txt'）。
        - .srt 使用相对耗时 rel_sec 生成标准 HH:MM:SS,mmm --> HH:MM:SS,mmm 时间轴。
        - .txt 保留墙钟时间与相对耗时双时间戳 [HH:MM:SS | HH:MM:SS]。
        """
        out_path = os.fspath(path)
        if fmt is None or not str(fmt).strip():
            ext = os.path.splitext(out_path)[1].lower().lstrip(".")
            resolved_fmt = "srt" if ext == "srt" else "txt"
        else:
            resolved_fmt = str(fmt).strip().lower().lstrip(".")
        if resolved_fmt not in ("txt", "srt"):
            raise ValueError(f"不支持的导出格式: {fmt!r}（仅支持 'txt' 或 'srt'）")

        raw_items = self.get_history(limit=None, query=query or "")
        entries = []
        for item in raw_items:
            ts_str, rel_sec, en_s, zh_s = _unpack_history_item(item)
            en_clean = (en_s or "").strip()
            zh_clean = (zh_s or "").strip()
            if en_clean or zh_clean:
                entries.append((ts_str, max(0.0, float(rel_sec)), en_clean, zh_clean))

        parent_dir = os.path.dirname(os.path.abspath(out_path))
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)

        if resolved_fmt == "srt":
            blocks = []
            total = len(entries)
            for idx, (_ts_str, rel_sec, en_s, zh_s) in enumerate(entries):
                start = rel_sec
                if idx + 1 < total:
                    next_start = entries[idx + 1][1]
                    if next_start > start + 0.5:
                        end = min(next_start, start + 5.0)
                    else:
                        end = start + 3.0
                else:
                    end = start + 3.0
                if zh_s and en_s:
                    body = f"{zh_s}\n{en_s}"
                else:
                    body = zh_s or en_s
                blocks.append(
                    f"{idx + 1}\n"
                    f"{_format_srt_time(start)} --> {_format_srt_time(end)}\n"
                    f"{body}\n"
                )
            content = "\n".join(blocks)
            if content and not content.endswith("\n"):
                content += "\n"
        else:
            blocks = []
            for ts_str, rel_sec, en_s, zh_s in entries:
                parts = [f"[{ts_str} | {_format_rel_time(rel_sec)}]"]
                if zh_s:
                    parts.append(zh_s)
                if en_s:
                    parts.append(en_s)
                blocks.append("\n".join(parts))
            content = "\n\n".join(blocks)
            if content:
                content += "\n"

        with open(out_path, "w", encoding="utf-8-sig", newline="\n") as fp:
            fp.write(content)
        return len(entries)

    def set_history_filter(self, query):
        """设置历史抽屉搜索关键词并即时刷新过滤结果，返回 (匹配条数, 总条数)。"""
        q = "" if query is None else str(query)
        self._history_query = q
        if self._history_search_var is not None:
            try:
                if self._history_search_var.get() != q:
                    self._history_search_var.set(q)
                else:
                    self._on_history_search_change()
                return self._history_match_count, self._history_total_count
            except Exception:
                pass
        all_items = self.get_history(limit=None)
        q_low = q.strip().lower()
        matched = [it for it in all_items if _match_history_item(it, q_low)] if q_low else all_items
        self._history_match_count = len(matched)
        self._history_total_count = len(all_items)
        return self._history_match_count, self._history_total_count

    def _on_history_search_change(self, *_args):
        if self._closed or self._history_win is None:
            return
        q = ""
        if self._history_search_var is not None:
            try:
                q = self._history_search_var.get()
            except Exception:
                q = ""
        self._history_query = q
        ph = self._history_search_placeholder
        if ph is not None:
            try:
                if q:
                    ph.place_forget()
                else:
                    ph.place(x=1, rely=0.5, anchor="w")
            except Exception:
                pass
        self._refresh_history_view()

    def _copy_drawer_history(self):
        return self.copy_history(limit=None, query=self._history_query)

    def _export_history_dialog(self):
        if self._closed:
            return
        q = self._history_query
        if not self.get_history(limit=None, query=q):
            self._flash_status("暂无可导出的字幕记录")
            return
        parent_win = self.win
        if self._history_win is not None:
            try:
                if self._history_win.winfo_exists():
                    parent_win = self._history_win
            except Exception:
                pass
        default_name = time.strftime("LivePot_captions_%Y%m%d_%H%M%S.srt")
        try:
            path = filedialog.asksaveasfilename(
                parent=parent_win,
                title="导出双语字幕历史",
                initialfile=default_name,
                defaultextension=".srt",
                filetypes=[
                    ("SRT 双语字幕 (*.srt)", "*.srt"),
                    ("纯文本记录 (*.txt)", "*.txt"),
                    ("所有文件 (*.*)", "*.*"),
                ],
            )
        except Exception as exc:
            self._flash_status(f"打开导出对话框失败：{exc}")
            return
        if not path:
            return
        try:
            count = self.export_history(path, query=q)
            self._flash_status(f"已导出 {count} 条字幕：{os.path.basename(path)}")
        except Exception as exc:
            self._flash_status(f"导出失败：{exc}")

    def _insert_highlighted_line(self, txt, text, base_tag, query_lower):
        if not query_lower:
            txt.insert("end", text, base_tag)
            return
        low = text.lower()
        if len(low) != len(text):
            txt.insert("end", text, base_tag)
            return
        qlen = len(query_lower)
        pos = 0
        while True:
            idx = low.find(query_lower, pos)
            if idx < 0:
                if pos < len(text):
                    txt.insert("end", text[pos:], base_tag)
                break
            if idx > pos:
                txt.insert("end", text[pos:idx], base_tag)
            txt.insert("end", text[idx:idx + qlen], (base_tag, "match"))
            pos = idx + qlen

    def _clear_history_refs(self):
        self._history_win = None
        self._history_text = None
        self._history_search_var = None
        self._history_search_entry = None
        self._history_search_placeholder = None
        self._history_count_lbl = None
        self._history_query = ""

    def _refresh_history_view(self):
        if self._closed or self._history_win is None or self._history_text is None:
            return
        try:
            if not self._history_win.winfo_exists():
                self._clear_history_refs()
                return
            all_items = self.get_history(limit=None)
            q_low = (self._history_query or "").strip().lower()
            items = [it for it in all_items if _match_history_item(it, q_low)] if q_low else all_items
            self._history_match_count = len(items)
            self._history_total_count = len(all_items)
            if self._history_count_lbl is not None:
                self._history_count_lbl.config(text=f"共 {len(items)} / {len(all_items)} 条")

            txt = self._history_text
            txt.config(state="normal")
            txt.delete("1.0", "end")
            if not all_items:
                txt.insert("end", "暂无字幕记录…\n", "meta")
            elif not items:
                txt.insert("end", "未找到匹配的字幕记录…\n", "meta")
            else:
                for item in items:
                    ts_str, rel_sec, en_s, zh_s = _unpack_history_item(item)
                    txt.insert("end", f"[{ts_str} · {_format_rel_time(rel_sec)}] ", "meta")
                    if zh_s:
                        self._insert_highlighted_line(txt, f"{zh_s}\n", "zh", q_low)
                    if en_s:
                        self._insert_highlighted_line(txt, f"  {en_s}\n", "en", q_low)
                    txt.insert("end", "\n")
            txt.see("end")
            txt.config(state="disabled")
        except Exception:
            pass

    def toggle_history(self, show=None):
        """切换双语字幕历史抽屉（支持 500 条缓冲、关键词搜索与导出），返回当前是否打开。"""
        is_open = False
        if self._history_win is not None:
            try:
                is_open = bool(self._history_win.winfo_exists())
            except Exception:
                is_open = False

        target = (not is_open) if show is None else bool(show)

        def _close_panel():
            hw = self._history_win
            self._clear_history_refs()
            if hw is not None:
                try:
                    hw.destroy()
                except Exception:
                    pass

        def _open_panel():
            if self._closed:
                return
            if self._history_win is not None:
                try:
                    if self._history_win.winfo_exists():
                        self._refresh_history_view()
                        self._history_win.lift()
                        return
                except Exception:
                    pass
            hw = tk.Toplevel(self.win)
            hw.title(f"LivePot 字幕历史（最多 {HISTORY_MAXLEN} 条）")
            hw.configure(bg="#181818")
            try:
                hw.wm_attributes("-topmost", True)
                hw.minsize(420, 240)
            except Exception:
                pass
            top = tk.Frame(hw, bg="#181818", padx=10, pady=6)
            top.pack(fill="x")
            tk.Label(
                top,
                text=f"双语字幕历史（上限 {HISTORY_MAXLEN} 条）",
                fg="#CCCCCC",
                bg="#181818",
                font=("Microsoft YaHei UI", 10, "bold"),
            ).pack(side="left")
            hbtn = dict(
                bg="#2A2A2A",
                fg="#E0E0E0",
                activebackground="#444444",
                activeforeground="#FFFFFF",
                bd=0,
                padx=8,
                pady=2,
                font=("Microsoft YaHei UI", 9),
                cursor="hand2",
            )
            tk.Button(top, text="关闭", command=lambda: self.toggle_history(False), **hbtn).pack(side="right", padx=(4, 0))
            tk.Button(top, text="复制全部", command=self._copy_drawer_history, **hbtn).pack(side="right", padx=4)
            tk.Button(top, text="导出记录…", command=self._export_history_dialog, **hbtn).pack(side="right", padx=4)

            # 实时关键词过滤栏（搜索… + 清空 + 匹配条数）
            search_bar = tk.Frame(hw, bg="#181818")
            search_bar.pack(fill="x", padx=10, pady=(0, 6))
            search_box = tk.Frame(
                search_bar,
                bg="#222222",
                highlightthickness=1,
                highlightbackground="#333333",
                highlightcolor="#5A8DEE",
            )
            search_box.pack(side="left", fill="x", expand=True)

            search_var = tk.StringVar(master=hw, value="")
            search_entry = tk.Entry(
                search_box,
                textvariable=search_var,
                bg="#222222",
                fg="#F0F0F0",
                insertbackground="#FFFFFF",
                bd=0,
                highlightthickness=0,
                font=("Microsoft YaHei UI", 9),
            )
            search_entry.pack(side="left", fill="x", expand=True, padx=(8, 4), pady=4)

            placeholder_lbl = tk.Label(
                search_entry,
                text="搜索…",
                fg="#7A7A7A",
                bg="#222222",
                font=("Microsoft YaHei UI", 9),
                cursor="xterm",
            )
            placeholder_lbl.place(x=1, rely=0.5, anchor="w")
            placeholder_lbl.bind("<Button-1>", lambda _e: search_entry.focus_set())
            search_entry.bind("<Escape>", lambda _e: search_var.set(""))

            tk.Button(
                search_box,
                text="×",
                command=lambda: search_var.set(""),
                bg="#222222",
                fg="#888888",
                activebackground="#333333",
                activeforeground="#FFFFFF",
                bd=0,
                padx=6,
                pady=0,
                font=("Microsoft YaHei UI", 9),
                cursor="hand2",
            ).pack(side="right", padx=(0, 2))

            count_lbl = tk.Label(
                search_bar,
                text="共 0 / 0 条",
                fg="#9A9A9A",
                bg="#181818",
                font=("Microsoft YaHei UI", 9),
            )
            count_lbl.pack(side="right", padx=(10, 0))

            body = tk.Frame(hw, bg="#141414")
            body.pack(fill="both", expand=True, padx=8, pady=(0, 8))
            sb = tk.Scrollbar(body)
            sb.pack(side="right", fill="y")
            txt = tk.Text(
                body,
                bg="#141414",
                fg="#EAEAEA",
                insertbackground="#FFFFFF",
                bd=0,
                highlightthickness=0,
                wrap="word",
                font=("Microsoft YaHei UI", 10),
                yscrollcommand=sb.set,
            )
            txt.pack(side="left", fill="both", expand=True)
            sb.config(command=txt.yview)
            txt.tag_configure("meta", foreground="#808080", font=("Microsoft YaHei UI", 9))
            txt.tag_configure("zh", foreground="#FFFFFF", font=("Microsoft YaHei UI", 11, "bold"))
            txt.tag_configure("en", foreground="#B0B0B0", font=("Microsoft YaHei UI", 9))
            txt.tag_configure("match", background="#4A3B00", foreground="#FFE082")
            txt.tag_raise("match")

            hw.protocol("WM_DELETE_WINDOW", lambda: self.toggle_history(False))
            self._history_win = hw
            self._history_text = txt
            self._history_search_var = search_var
            self._history_search_entry = search_entry
            self._history_search_placeholder = placeholder_lbl
            self._history_count_lbl = count_lbl
            self._history_query = ""
            search_var.trace_add("write", self._on_history_search_change)

            try:
                hw.update_idletasks()
                sw = max(320, self.win.winfo_screenwidth())
                sh = max(240, self.win.winfo_screenheight())
                pw, ph = min(680, max(440, sw - 40)), min(420, max(240, sh - 80))
                base_x = self._win_x if self._win_x is not None else (sw - pw) // 2
                base_y = (self._win_y - ph - 12) if self._win_y is not None else (sh - ph) // 2
                px = max(0, min(int(base_x), max(0, sw - pw)))
                py = max(0, min(int(base_y), max(0, sh - ph)))
                hw.geometry(f"{pw}x{ph}+{px}+{py}")
            except Exception:
                pass
            self._refresh_history_view()

        fn = _open_panel if target else _close_panel
        if self._is_main_thread():
            fn()
        else:
            self._run_ui(fn)
        return target

    def set_font(self, px):
        px = max(14, min(64, int(px)))
        self._font_size = px

        def _apply():
            if self._closed:
                return
            self._en_lbl.config(font=("Microsoft YaHei UI", self._en_font_px()))
            self._zh_lbl.config(font=("Microsoft YaHei UI", self._font_size, "bold"))

        if self._is_main_thread():
            _apply()
        else:
            self._run_ui(_apply)
        self._notify_state_change()

    def set_opacity(self, alpha):
        a = max(0.25, min(1.0, float(alpha)))
        self._opacity = a

        def _apply():
            if self._closed:
                return
            try:
                self.win.wm_attributes("-alpha", self._opacity)
            except Exception:
                pass

        if self._is_main_thread():
            _apply()
        else:
            self._run_ui(_apply)
        self._notify_state_change()

    def toggle_click_through(self, enabled=None):
        """切换 Windows 点击穿透（WS_EX_TRANSPARENT）。"""
        target = (not self._click_through) if enabled is None else bool(enabled)
        self._click_through = target

        def _apply():
            if self._closed:
                return
            self._ct_btn.config(text=f"穿透:{'开' if self._click_through else '关'}")
            if os.name == "nt":
                try:
                    self.win.update_idletasks()
                    _apply_win32_overlay_styles(int(self.win.winfo_id()), click_through=self._click_through)
                    self._win32_styled = True
                except Exception:
                    pass

        self._run_ui(_apply)
        return self._click_through

    def reposition(self, x=None, y=None, width=None):
        """定位到底部居中（或恢复指定位置/宽度，并安全钳制到当前屏幕边界内）。"""
        def _apply():
            if self._closed:
                return
            self.win.update_idletasks()
            sw = max(320, self.win.winfo_screenwidth())
            sh = max(240, self.win.winfo_screenheight())
            if width is not None:
                try:
                    w = int(width)
                except (TypeError, ValueError):
                    w = min(1160, max(640, int(sw * 0.72)))
            else:
                w = min(1160, max(640, int(sw * 0.72)))
            w = max(360, min(w, sw))
            try:
                dpi_scale = max(1.0, float(self.win.winfo_fpixels("1i")) / 96.0)
            except Exception:
                dpi_scale = 1.0
            h = min(sh, max(int(140 * dpi_scale), int((self._font_size * 4.8 + 48) * dpi_scale)))
            try:
                px = int(x) if x is not None else max(0, (sw - w) // 2)
            except (TypeError, ValueError):
                px = max(0, (sw - w) // 2)
            try:
                py = int(y) if y is not None else max(0, sh - h - 76)
            except (TypeError, ValueError):
                py = max(0, sh - h - 76)
            px = max(0, min(px, max(0, sw - w)))
            py = max(0, min(py, max(0, sh - h)))

            self._win_x = px
            self._win_y = py
            self._win_w = w
            wrap = max(320, w - 48)
            self._en_lbl.config(wraplength=wrap)
            self._zh_lbl.config(wraplength=wrap)
            self.win.geometry(f"{w}x{h}+{px}+{py}")
            self.win.update_idletasks()
            self._keep_topmost()
            self.win.geometry(f"{w}x{h}+{px}+{py}")

        _apply()

    def _keep_topmost(self):
        if self._closed:
            return
        try:
            self.win.wm_attributes("-topmost", True)
            if os.name == "nt":
                hwnd_val = int(self.win.winfo_id())
                if not self._win32_styled:
                    self._win32_styled = _apply_win32_overlay_styles(
                        hwnd_val, click_through=self._click_through, detach_owner=True
                    )
                else:
                    _assert_win32_topmost(hwnd_val)
                # 若字幕历史抽屉已打开，同步保持其在全屏播放器与字幕栏之上（且不抢搜索框焦点）
                if self._history_win is not None:
                    try:
                        if self._history_win.winfo_exists():
                            _assert_win32_topmost(int(self._history_win.winfo_id()))
                    except Exception:
                        pass
            else:
                self.win.lift()
        except Exception:
            pass

    def _schedule_topmost_heartbeat(self):
        if self._closed:
            return
        try:
            self._topmost_after = self.win.after(TOPMOST_HEARTBEAT_MS, self._topmost_tick)
        except Exception:
            self._topmost_after = None

    def _topmost_tick(self):
        self._topmost_after = None
        if self._closed:
            return
        if not self._dragging:
            self._keep_topmost()
        self._schedule_topmost_heartbeat()

    def close(self):
        if self._closed:
            return
        self._closed = True
        cb = self._on_close
        self._on_close = None
        if cb:
            try:
                cb()
            except Exception:
                pass
        if self._is_main_thread():
            self._destroy_now()
        else:
            try:
                self.win.after(0, self._destroy_now)
            except Exception:
                self._destroy_now()

    def _destroy_now(self):
        if self._topmost_after is not None:
            try:
                self.win.after_cancel(self._topmost_after)
            except Exception:
                pass
            self._topmost_after = None
        if self._status_flash_after is not None:
            try:
                self.win.after_cancel(self._status_flash_after)
            except Exception:
                pass
            self._status_flash_after = None
        if self._history_win is not None:
            hw = self._history_win
            self._clear_history_refs()
            try:
                hw.destroy()
            except Exception:
                pass
        try:
            if self._owns_root:
                self.win.quit()
            self.win.destroy()
        except Exception:
            pass

    def mainloop(self):
        if self._owns_root:
            self.win.mainloop()
