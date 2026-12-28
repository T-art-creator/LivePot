# -*- coding: utf-8 -*-
"""LivePot Windows High-DPI 与深浅色主题引擎（零外部依赖，Tkinter + ttk + Win32 ctypes）。"""

from __future__ import annotations

import ctypes
import os
import tkinter as tk
from tkinter import ttk
from typing import Any, Dict, Optional

__all__ = [
    "DEFAULT_THEME",
    "THEMES",
    "enable_high_dpi",
    "set_win11_dark_titlebar",
    "normalize_theme_name",
    "get_theme",
    "apply_theme",
]

DEFAULT_THEME = "light"

THEMES: Dict[str, Dict[str, str]] = {
    "dark": {
        "name": "dark",
        "label": "深色",
        "bg": "#181A1F",
        "panel": "#20232A",
        "input_bg": "#262A34",
        "fg": "#E8ECF2",
        "muted": "#9AA3B2",
        "accent": "#3B82F6",
        "accent_hover": "#2563EB",
        "border": "#343A46",
        "select_bg": "#2B4B7C",
        "select_fg": "#FFFFFF",
        "btn_bg": "#2C313C",
        "btn_hover": "#39404F",
        "tab_bg": "#20232A",
        "tab_active": "#2D3340",
    },
    "light": {
        "name": "light",
        "label": "浅色",
        "bg": "#F5F7FA",
        "panel": "#FFFFFF",
        "input_bg": "#FFFFFF",
        "fg": "#1E2430",
        "muted": "#64748B",
        "accent": "#2563EB",
        "accent_hover": "#1D4ED8",
        "border": "#D5DCE6",
        "select_bg": "#DBEAFE",
        "select_fg": "#1E3A8A",
        "btn_bg": "#E9EEF5",
        "btn_hover": "#DCE4F0",
        "tab_bg": "#E9EEF5",
        "tab_active": "#FFFFFF",
    },
}

_DPI_STATUS: Optional[str] = None

# Win32 constants
_DPI_AWARENESS_CONTEXT_SYSTEM_AWARE = -2
_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE = -3
_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
_PROCESS_PER_MONITOR_DPI_AWARE = 2
_ERROR_ACCESS_DENIED = 5
_E_ACCESSDENIED = -2147024891  # 0x80070005 as signed 32-bit HRESULT
_DWMWA_USE_IMMERSIVE_DARK_MODE = 20
_DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1 = 19
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_SWP_FRAMECHANGED = 0x0020


def _detect_current_dpi_context(user32: Any) -> Optional[str]:
    """当进程 DPI 感知已被提前设置时，安全探测当前感知级别。"""
    try:
        get_ctx = user32.GetThreadDpiAwarenessContext
        get_ctx.argtypes = []
        get_ctx.restype = ctypes.c_void_p

        are_equal = user32.AreDpiAwarenessContextsEqual
        are_equal.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        are_equal.restype = ctypes.c_int

        current = get_ctx()
        if not current:
            return None
        for ctx_val, label in (
            (_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2, "per-monitor-v2"),
            (_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE, "per-monitor"),
            (_DPI_AWARENESS_CONTEXT_SYSTEM_AWARE, "system"),
        ):
            if are_equal(current, ctypes.c_void_p(ctx_val)):
                return label
    except Exception:
        pass
    return None


def enable_high_dpi() -> str:
    """在 Windows 上启用高分屏 DPI 感知（应在创建 Tk() 之前调用）。

    依次尝试：
      1) user32.SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
      2) shcore.SetProcessDpiAwareness(PROCESS_PER_MONITOR_DPI_AWARE)
      3) user32.SetProcessDPIAware()

    在非 Windows 平台或已设置过 DPI 感知时不会抛异常，返回状态字符串：
    ``"per-monitor-v2"`` / ``"per-monitor"`` / ``"system"`` / ``"none"``。
    """
    global _DPI_STATUS
    if _DPI_STATUS is not None:
        return _DPI_STATUS

    if os.name != "nt":
        _DPI_STATUS = "none"
        return _DPI_STATUS

    # 1) Windows 10 1703+ / Windows 11: Per-Monitor V2
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        set_ctx = user32.SetProcessDpiAwarenessContext
        set_ctx.argtypes = [ctypes.c_void_p]
        set_ctx.restype = ctypes.c_int

        if set_ctx(ctypes.c_void_p(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)):
            _DPI_STATUS = "per-monitor-v2"
            return _DPI_STATUS

        if ctypes.get_last_error() == _ERROR_ACCESS_DENIED:
            detected = _detect_current_dpi_context(user32)
            if detected:
                _DPI_STATUS = detected
                return _DPI_STATUS
    except Exception:
        pass

    # 2) Windows 8.1+: Per-Monitor V1
    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        set_aware = shcore.SetProcessDpiAwareness
        set_aware.argtypes = [ctypes.c_int]
        set_aware.restype = ctypes.c_long

        hr = set_aware(_PROCESS_PER_MONITOR_DPI_AWARE)
        if hr == 0:
            _DPI_STATUS = "per-monitor"
            return _DPI_STATUS

        if hr == _E_ACCESSDENIED:
            try:
                get_aware = shcore.GetProcessDpiAwareness
                get_aware.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
                get_aware.restype = ctypes.c_long
                val = ctypes.c_int(0)
                if get_aware(None, ctypes.byref(val)) == 0:
                    mapping = {2: "per-monitor", 1: "system", 0: "none"}
                    _DPI_STATUS = mapping.get(val.value, "none")
                    return _DPI_STATUS
            except Exception:
                pass
    except Exception:
        pass

    # 3) Windows Vista / 7+: System DPI Aware
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        set_sys = user32.SetProcessDPIAware
        set_sys.argtypes = []
        set_sys.restype = ctypes.c_int

        if set_sys():
            _DPI_STATUS = "system"
            return _DPI_STATUS
    except Exception:
        pass

    _DPI_STATUS = "none"
    return _DPI_STATUS


def _resolve_hwnd(win: Any) -> int:
    """从 Tk/Toplevel 控件或整型句柄安全解析 Win32 顶层窗口 HWND。"""
    if isinstance(win, bool):
        return 0
    if isinstance(win, int):
        return win if win > 0 else 0
    if win is None or not hasattr(win, "winfo_id"):
        return 0

    try:
        if hasattr(win, "winfo_exists") and not win.winfo_exists():
            return 0
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        get_parent = user32.GetParent
        get_parent.argtypes = [wintypes.HWND]
        get_parent.restype = wintypes.HWND

        child_hwnd = int(win.winfo_id())
        if child_hwnd <= 0:
            return 0
        parent_hwnd = int(get_parent(child_hwnd) or 0)
        if not parent_hwnd and hasattr(win, "update_idletasks"):
            win.update_idletasks()
            child_hwnd = int(win.winfo_id())
            parent_hwnd = int(get_parent(child_hwnd) or 0)
        return parent_hwnd or child_hwnd
    except Exception:
        return 0


def set_win11_dark_titlebar(win: Any, dark: bool) -> bool:
    """为 Windows 10/11 顶层窗口设置沉浸式深/浅色标题栏。

    参数 ``win`` 可为 ``tk.Tk`` / ``tk.Toplevel`` 或整型 HWND。
    始终不抛出异常，``DwmSetWindowAttribute`` 返回 ``S_OK (0)`` 时返回 ``True``，否则返回 ``False``。
    """
    if os.name != "nt":
        return False

    try:
        hwnd = _resolve_hwnd(win)
        if hwnd <= 0:
            return False

        from ctypes import wintypes

        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        dwm_set = dwmapi.DwmSetWindowAttribute
        dwm_set.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dwm_set.restype = ctypes.c_long

        value = ctypes.c_int(1 if dark else 0)
        for attr in (
            _DWMWA_USE_IMMERSIVE_DARK_MODE,
            _DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1,
        ):
            hr = dwm_set(hwnd, attr, ctypes.byref(value), ctypes.sizeof(value))
            if hr == 0:
                # 触发非客户区框架重绘，确保已显示窗口即时切换标题栏颜色
                try:
                    user32 = ctypes.WinDLL("user32", use_last_error=True)
                    set_pos = user32.SetWindowPos
                    set_pos.argtypes = [
                        wintypes.HWND,
                        wintypes.HWND,
                        ctypes.c_int,
                        ctypes.c_int,
                        ctypes.c_int,
                        ctypes.c_int,
                        wintypes.UINT,
                    ]
                    set_pos.restype = ctypes.c_int
                    set_pos(
                        hwnd,
                        None,
                        0,
                        0,
                        0,
                        0,
                        _SWP_NOMOVE
                        | _SWP_NOSIZE
                        | _SWP_NOZORDER
                        | _SWP_NOACTIVATE
                        | _SWP_FRAMECHANGED,
                    )
                except Exception:
                    pass
                return True
    except Exception:
        return False

    return False


def normalize_theme_name(theme_name: Any) -> str:
    """规范化主题名称，非法或空值回退为 ``"light"``。"""
    if isinstance(theme_name, str):
        key = theme_name.strip().lower()
        if key in THEMES:
            return key
    return DEFAULT_THEME


def get_theme(theme_name: Any = DEFAULT_THEME) -> Dict[str, str]:
    """返回规范化主题的调色板副本。"""
    return dict(THEMES[normalize_theme_name(theme_name)])


def _is_overlay_window(widget: Any) -> bool:
    """判断是否为无边框覆盖浮窗（overrideredirect=True，如字幕/弹幕浮窗）。"""
    if not isinstance(widget, tk.Toplevel):
        return False
    try:
        val = widget.overrideredirect()
    except Exception:
        return False
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return bool(val)


def _safe_configure(widget: Any, **kwargs: Any) -> None:
    try:
        widget.configure(**kwargs)
    except Exception:
        pass


def _style_existing_combobox_popdown(widget: ttk.Combobox, palette: Dict[str, str]) -> None:
    """若 Combobox 下拉列表窗口已创建，实时同步其配色。"""
    try:
        lb_path = f"{widget}.popdown.f.l"
        exists = widget.tk.call("winfo", "exists", lb_path)
        if str(exists) == "1":
            widget.tk.call(
                lb_path,
                "configure",
                "-background",
                palette["input_bg"],
                "-foreground",
                palette["fg"],
                "-selectbackground",
                palette["select_bg"],
                "-selectforeground",
                palette["select_fg"],
            )
    except Exception:
        pass


def _configure_ttk_styles(style: ttk.Style, palette: Dict[str, str]) -> None:
    """基于 clam 主题配置全部 ttk 控件的现代深浅色外观。"""
    try:
        if style.theme_use() != "clam":
            style.theme_use("clam")
    except Exception:
        try:
            style.theme_use("clam")
        except Exception:
            pass

    bg = palette["bg"]
    panel = palette["panel"]
    input_bg = palette["input_bg"]
    fg = palette["fg"]
    muted = palette["muted"]
    accent = palette["accent"]
    accent_hover = palette["accent_hover"]
    border = palette["border"]
    select_bg = palette["select_bg"]
    select_fg = palette["select_fg"]
    btn_bg = palette["btn_bg"]
    btn_hover = palette["btn_hover"]
    tab_bg = palette["tab_bg"]
    tab_active = palette["tab_active"]

    root_opts: Dict[str, Any] = {
        "background": bg,
        "foreground": fg,
        "fieldbackground": input_bg,
        "bordercolor": border,
        "darkcolor": border,
        "lightcolor": border,
        "troughcolor": panel,
        "focuscolor": accent,
        "selectbackground": select_bg,
        "selectforeground": select_fg,
        "insertcolor": fg,
    }
    if os.name == "nt":
        root_opts["font"] = ("Microsoft YaHei UI", 10)
    style.configure(".", **root_opts)

    # Containers & Labels
    style.configure("TFrame", background=bg)
    style.configure(
        "TLabelframe",
        background=bg,
        bordercolor=border,
        lightcolor=border,
        darkcolor=border,
        borderwidth=1,
        relief="solid",
    )
    style.configure(
        "TLabelframe.Label",
        background=bg,
        foreground=fg,
    )
    style.configure("TLabel", background=bg, foreground=fg)
    style.map("TLabel", foreground=[("disabled", muted)])
    style.configure("Muted.TLabel", background=bg, foreground=muted)

    # Buttons
    style.configure(
        "TButton",
        background=btn_bg,
        foreground=fg,
        bordercolor=border,
        lightcolor=btn_bg,
        darkcolor=border,
        focuscolor=accent,
        borderwidth=1,
        relief="flat",
        padding=(10, 5),
    )
    style.map(
        "TButton",
        background=[
            ("disabled", panel),
            ("pressed", accent),
            ("active", btn_hover),
        ],
        foreground=[
            ("disabled", muted),
            ("pressed", "#FFFFFF"),
        ],
        bordercolor=[
            ("disabled", border),
            ("pressed", accent),
            ("focus", accent),
            ("active", accent),
        ],
        lightcolor=[
            ("disabled", panel),
            ("pressed", accent),
            ("active", btn_hover),
        ],
    )

    style.configure(
        "Accent.TButton",
        background=accent,
        foreground="#FFFFFF",
        bordercolor=accent,
        lightcolor=accent,
        darkcolor=accent_hover,
        focuscolor="#FFFFFF",
        borderwidth=1,
        relief="flat",
        padding=(10, 5),
    )
    style.map(
        "Accent.TButton",
        background=[
            ("disabled", panel),
            ("pressed", accent_hover),
            ("active", accent_hover),
        ],
        foreground=[("disabled", muted)],
        bordercolor=[
            ("disabled", border),
            ("active", accent_hover),
        ],
        lightcolor=[
            ("disabled", panel),
            ("active", accent_hover),
        ],
    )

    # Checkbutton & Radiobutton
    for kind in ("TCheckbutton", "TRadiobutton"):
        style.configure(
            kind,
            background=bg,
            foreground=fg,
            focuscolor=accent,
            indicatorbackground=input_bg,
            indicatorforeground="#FFFFFF",
            upperbordercolor=border,
            lowerbordercolor=border,
        )
        style.map(
            kind,
            background=[("active", bg), ("disabled", bg)],
            foreground=[("disabled", muted)],
            indicatorbackground=[
                ("disabled", panel),
                ("selected", accent),
                ("active", btn_hover),
            ],
            indicatorforeground=[
                ("disabled", muted),
                ("selected", "#FFFFFF"),
            ],
            upperbordercolor=[("selected", accent), ("active", accent)],
            lowerbordercolor=[("selected", accent), ("active", accent)],
        )

    # Entry
    style.configure(
        "TEntry",
        fieldbackground=input_bg,
        foreground=fg,
        insertcolor=fg,
        bordercolor=border,
        lightcolor=border,
        darkcolor=border,
        selectbackground=select_bg,
        selectforeground=select_fg,
        padding=(6, 4),
    )
    style.map(
        "TEntry",
        fieldbackground=[("disabled", panel), ("readonly", panel)],
        foreground=[("disabled", muted)],
        bordercolor=[("disabled", border), ("focus", accent)],
        lightcolor=[("disabled", border), ("focus", accent)],
    )

    # Combobox
    style.configure(
        "TCombobox",
        fieldbackground=input_bg,
        background=btn_bg,
        foreground=fg,
        arrowcolor=fg,
        insertcolor=fg,
        bordercolor=border,
        lightcolor=border,
        darkcolor=border,
        selectbackground=select_bg,
        selectforeground=select_fg,
        padding=(6, 4),
    )
    style.map(
        "TCombobox",
        fieldbackground=[("disabled", panel), ("readonly", input_bg)],
        foreground=[("disabled", muted), ("readonly", fg)],
        background=[
            ("disabled", panel),
            ("pressed", btn_hover),
            ("active", btn_hover),
        ],
        arrowcolor=[("disabled", muted), ("active", fg)],
        bordercolor=[("disabled", border), ("focus", accent)],
        lightcolor=[("disabled", border), ("focus", accent)],
    )

    # Spinbox
    style.configure(
        "TSpinbox",
        fieldbackground=input_bg,
        background=btn_bg,
        foreground=fg,
        arrowcolor=fg,
        insertcolor=fg,
        bordercolor=border,
        lightcolor=border,
        darkcolor=border,
        selectbackground=select_bg,
        selectforeground=select_fg,
        padding=(6, 4),
    )
    style.map(
        "TSpinbox",
        fieldbackground=[("disabled", panel), ("readonly", input_bg)],
        foreground=[("disabled", muted)],
        background=[
            ("disabled", panel),
            ("pressed", btn_hover),
            ("active", btn_hover),
        ],
        arrowcolor=[("disabled", muted), ("active", fg)],
        bordercolor=[("disabled", border), ("focus", accent)],
        lightcolor=[("disabled", border), ("focus", accent)],
    )

    # Notebook & Tabs
    style.configure(
        "TNotebook",
        background=bg,
        bordercolor=border,
        lightcolor=border,
        darkcolor=border,
        tabmargins=(2, 4, 2, 0),
    )
    style.configure(
        "TNotebook.Tab",
        background=tab_bg,
        foreground=muted,
        bordercolor=border,
        lightcolor=tab_bg,
        darkcolor=border,
        focuscolor=accent,
        padding=(12, 6),
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", tab_active), ("active", btn_hover)],
        foreground=[
            ("disabled", muted),
            ("selected", fg),
            ("active", fg),
        ],
        lightcolor=[("selected", tab_active), ("active", btn_hover)],
        expand=[("selected", (1, 1, 1, 0))],
    )

    # Scrollbars
    for sb in ("Vertical.TScrollbar", "Horizontal.TScrollbar"):
        style.configure(
            sb,
            background=btn_bg,
            troughcolor=panel,
            bordercolor=border,
            lightcolor=btn_bg,
            darkcolor=border,
            arrowcolor=muted,
            gripcount=0,
        )
        style.map(
            sb,
            background=[
                ("disabled", panel),
                ("pressed", accent),
                ("active", btn_hover),
            ],
            arrowcolor=[("disabled", border), ("active", fg)],
        )

    # Auxiliary ttk styles
    style.configure("TSeparator", background=border)
    style.configure(
        "TProgressbar",
        background=accent,
        troughcolor=panel,
        bordercolor=border,
        lightcolor=accent,
        darkcolor=accent,
    )
    style.configure(
        "Treeview",
        background=input_bg,
        fieldbackground=input_bg,
        foreground=fg,
        bordercolor=border,
    )
    style.map(
        "Treeview",
        background=[("selected", select_bg)],
        foreground=[("selected", select_fg)],
    )
    style.configure(
        "Treeview.Heading",
        background=panel,
        foreground=fg,
        bordercolor=border,
        lightcolor=panel,
        darkcolor=border,
    )
    style.map("Treeview.Heading", background=[("active", btn_hover)])


def _apply_widget_tree(
    widget: Any,
    palette: Dict[str, str],
    is_dark: bool,
    visited: set,
) -> None:
    """递归为窗口与原生 Tk 控件应用主题配色，跳过 overrideredirect 浮窗。"""
    if widget is None:
        return
    wid = id(widget)
    if wid in visited:
        return
    visited.add(wid)

    try:
        if hasattr(widget, "winfo_exists") and not widget.winfo_exists():
            return
    except Exception:
        return

    # 跳过自管理透明样式的浮窗（如 CaptionWindow / DanmakuOverlay）及其全部子控件
    if _is_overlay_window(widget):
        return

    bg = palette["bg"]
    panel = palette["panel"]
    input_bg = palette["input_bg"]
    fg = palette["fg"]
    muted = palette["muted"]
    accent = palette["accent"]
    border = palette["border"]
    select_bg = palette["select_bg"]
    select_fg = palette["select_fg"]

    if isinstance(widget, (tk.Tk, tk.Toplevel)):
        _safe_configure(widget, bg=bg)
        set_win11_dark_titlebar(widget, is_dark)
    elif isinstance(widget, tk.Listbox):
        _safe_configure(
            widget,
            bg=input_bg,
            fg=fg,
            selectbackground=select_bg,
            selectforeground=select_fg,
            highlightbackground=border,
            highlightcolor=accent,
            disabledforeground=muted,
        )
    elif isinstance(widget, tk.Text):
        _safe_configure(
            widget,
            bg=input_bg,
            fg=fg,
            insertbackground=fg,
            selectbackground=select_bg,
            selectforeground=select_fg,
            highlightbackground=border,
            highlightcolor=accent,
        )
        _safe_configure(widget, inactiveselectbackground=select_bg)
    elif isinstance(widget, ttk.Combobox):
        _style_existing_combobox_popdown(widget, palette)
    elif not isinstance(widget, ttk.Widget):
        if isinstance(widget, tk.Entry):
            _safe_configure(
                widget,
                bg=input_bg,
                fg=fg,
                insertbackground=fg,
                selectbackground=select_bg,
                selectforeground=select_fg,
                highlightbackground=border,
                highlightcolor=accent,
                disabledbackground=panel,
                disabledforeground=muted,
                readonlybackground=panel,
            )
        elif isinstance(widget, tk.Menu):
            _safe_configure(
                widget,
                bg=panel,
                fg=fg,
                activebackground=select_bg,
                activeforeground=select_fg,
                disabledforeground=muted,
            )

    try:
        children = widget.winfo_children()
    except Exception:
        children = ()

    for child in children:
        _apply_widget_tree(child, palette, is_dark, visited)


def apply_theme(
    root: Any,
    theme_name: str = DEFAULT_THEME,
    style: Optional[ttk.Style] = None,
) -> Dict[str, str]:
    """将深色或浅色主题实时应用到 Tk 根窗口、全部 ttk 控件及所有打开的对话框。

    - 自动规范化 ``theme_name``（``"dark"`` / ``"light"``，默认 ``"light"``）。
    - 使用 ``clam`` ttk 主题，确保 Windows 下深色/浅色自定义色值完整生效。
    - 配置 Combobox 下拉 Listbox 配色，并递归更新 ``tk.Tk`` / ``tk.Toplevel`` /
      ``tk.Listbox`` / ``tk.Text`` 以及 Win11 深浅色标题栏。
    - 自动跳过 ``overrideredirect(True)`` 覆盖浮窗（如字幕窗与弹幕窗）。
    - 返回已应用的主题调色板字典。
    """
    name = normalize_theme_name(theme_name)
    palette = dict(THEMES[name])
    is_dark = name == "dark"

    ttk_style = style if style is not None else ttk.Style(root)
    _configure_ttk_styles(ttk_style, palette)

    try:
        root.option_add("*TCombobox*Listbox.background", palette["input_bg"])
        root.option_add("*TCombobox*Listbox.foreground", palette["fg"])
        root.option_add("*TCombobox*Listbox.selectBackground", palette["select_bg"])
        root.option_add("*TCombobox*Listbox.selectForeground", palette["select_fg"])
    except Exception:
        pass

    _apply_widget_tree(root, palette, is_dark, set())
    return palette
