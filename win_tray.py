# -*- coding: utf-8 -*-
"""LivePot Windows 系统托盘图标、全局热键（Ctrl+Alt+P）、窗口前置与分享链接提取模块。

纯 Python 标准库 + ctypes（零第三方依赖），面向 Windows 10/11 64 位与 Python 3.12+：
- 所有 Win32 API（user32 / shell32 / kernel32）均显式声明 64 位安全的 argtypes 与 restype
- 独立后台线程运行隐藏窗口与 GetMessageW 消息循环，绝不阻塞主线程（Tkinter / CLI）
- 支持从 PotPlayerMini64.exe 等可执行文件提取托盘图标，失败自动回退系统默认图标
- 支持动态线程安全切换 Ctrl+Alt+P 全局热键（WM_APP + 2）
- 支持 Windows 托盘气泡通知（NIF_INFO）与 Explorer 重启后自动重建托盘图标
- stop() 幂等、快速退出、彻底销毁图标/窗口/热键，杜绝残留线程与幽灵托盘图标
"""
from __future__ import annotations

import atexit
import ctypes
from ctypes import wintypes
import os
import queue
import re
import sys
import threading
import time
import urllib.parse
import weakref
from typing import Any, Callable, Optional, Sequence, Tuple

__all__ = [
    "TrayController",
    "bring_window_to_front",
    "extract_supported_url",
    "SUPPORTED_DOMAINS",
]

IS_WINDOWS = sys.platform == "win32"

# ---------------------------------------------------------------------------
# 64-bit Win32 基础类型与常量
# ---------------------------------------------------------------------------

LPARAM = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LRESULT = ctypes.c_ssize_t
UINT_PTR = ctypes.c_size_t
HCURSOR = wintypes.HANDLE

# Window messages
WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_QUIT = 0x0012
WM_CANCELMODE = 0x001F
WM_CONTEXTMENU = 0x007B
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_HOTKEY = 0x0312
WM_APP = 0x8000

WM_TRAYICON = WM_APP + 1
WM_SET_HOTKEY = WM_APP + 2
WM_NOTIFY_BALLOON = WM_APP + 3
WM_UPDATE_TOOLTIP = WM_APP + 4

# Window & ShowWindow styles
WS_OVERLAPPED = 0x00000000
SW_SHOW = 5
SW_RESTORE = 9

# Standard icons
IDI_APPLICATION = 32512

# Shell_NotifyIcon constants
NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
NIF_INFO = 0x00000010

NIIF_NONE = 0x00000000
NIIF_INFO = 0x00000001
NIIF_WARNING = 0x00000002
NIIF_ERROR = 0x00000003
NIIF_NOSOUND = 0x00000010

# Popup menu constants
MF_STRING = 0x00000000
MF_GRAYED = 0x00000001
MF_SEPARATOR = 0x00000800

TPM_LEFTALIGN = 0x0000
TPM_RIGHTBUTTON = 0x0002
TPM_NONOTIFY = 0x0080
TPM_RETURNCMD = 0x0100

# Hotkey constants (Ctrl + Alt + P)
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

HOTKEY_ID = 1
HOTKEY_MODIFIERS = MOD_CONTROL | MOD_ALT | MOD_NOREPEAT
HOTKEY_VK = ord("P")

TRAY_UID = 1
MENU_ID_BASE = 1000

# ---------------------------------------------------------------------------
# Win32 结构体与回调原型（严格匹配 x64 MSVC 内存布局）
# ---------------------------------------------------------------------------

if IS_WINDOWS:
    WNDPROC = ctypes.WINFUNCTYPE(
        LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM
    )
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, LPARAM)
else:  # pragma: no cover
    WNDPROC = ctypes.CFUNCTYPE(
        LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM
    )
    WNDENUMPROC = ctypes.CFUNCTYPE(wintypes.BOOL, wintypes.HWND, LPARAM)


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", HCURSOR),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class _NOTIFYICON_TIMEOUT_OR_VERSION(ctypes.Union):
    _fields_ = [
        ("uTimeout", wintypes.UINT),
        ("uVersion", wintypes.UINT),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _anonymous_ = ("_u",)
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("_u", _NOTIFYICON_TIMEOUT_OR_VERSION),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


# ---------------------------------------------------------------------------
# Win32 DLL 绑定（独立 WinDLL 实例 + 完整 argtypes / restype 声明）
# ---------------------------------------------------------------------------

_user32: Any = None
_shell32: Any = None
_kernel32: Any = None


def _bind_win32_apis() -> None:
    global _user32, _shell32, _kernel32
    if not IS_WINDOWS or _user32 is not None:
        return

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    # kernel32
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE

    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    # user32 — 窗口类与消息循环
    user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    user32.RegisterClassExW.restype = wintypes.ATOM

    user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    user32.UnregisterClassW.restype = wintypes.BOOL

    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,      # dwExStyle
        wintypes.LPCWSTR,    # lpClassName
        wintypes.LPCWSTR,    # lpWindowName
        wintypes.DWORD,      # dwStyle
        ctypes.c_int,        # X
        ctypes.c_int,        # Y
        ctypes.c_int,        # nWidth
        ctypes.c_int,        # nHeight
        wintypes.HWND,       # hWndParent
        wintypes.HMENU,      # hMenu
        wintypes.HINSTANCE,  # hInstance
        wintypes.LPVOID,     # lpParam
    ]
    user32.CreateWindowExW.restype = wintypes.HWND

    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL

    user32.DefWindowProcW.argtypes = [
        wintypes.HWND, wintypes.UINT, WPARAM, LPARAM
    ]
    user32.DefWindowProcW.restype = LRESULT

    user32.GetMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG),
        wintypes.HWND,
        wintypes.UINT,
        wintypes.UINT,
    ]
    user32.GetMessageW.restype = ctypes.c_int

    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL

    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = LRESULT

    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostQuitMessage.restype = None

    user32.PostMessageW.argtypes = [
        wintypes.HWND, wintypes.UINT, WPARAM, LPARAM
    ]
    user32.PostMessageW.restype = wintypes.BOOL

    user32.PostThreadMessageW.argtypes = [
        wintypes.DWORD, wintypes.UINT, WPARAM, LPARAM
    ]
    user32.PostThreadMessageW.restype = wintypes.BOOL

    user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterWindowMessageW.restype = wintypes.UINT

    # user32 — 图标
    user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
    user32.LoadIconW.restype = wintypes.HICON

    user32.DestroyIcon.argtypes = [wintypes.HICON]
    user32.DestroyIcon.restype = wintypes.BOOL

    # user32 — 托盘右键菜单
    user32.CreatePopupMenu.argtypes = []
    user32.CreatePopupMenu.restype = wintypes.HMENU

    user32.AppendMenuW.argtypes = [
        wintypes.HMENU, wintypes.UINT, UINT_PTR, wintypes.LPCWSTR
    ]
    user32.AppendMenuW.restype = wintypes.BOOL

    user32.TrackPopupMenuEx.argtypes = [
        wintypes.HMENU,
        wintypes.UINT,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.LPVOID,
    ]
    user32.TrackPopupMenuEx.restype = wintypes.UINT

    user32.DestroyMenu.argtypes = [wintypes.HMENU]
    user32.DestroyMenu.restype = wintypes.BOOL

    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL

    # user32 — 全局热键
    user32.RegisterHotKey.argtypes = [
        wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT
    ]
    user32.RegisterHotKey.restype = wintypes.BOOL

    user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.UnregisterHotKey.restype = wintypes.BOOL

    # user32 — 窗口枚举与前置
    user32.EnumWindows.argtypes = [WNDENUMPROC, LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL

    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int

    user32.GetWindowTextW.argtypes = [
        wintypes.HWND, wintypes.LPWSTR, ctypes.c_int
    ]
    user32.GetWindowTextW.restype = ctypes.c_int

    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL

    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL

    user32.IsZoomed.argtypes = [wintypes.HWND]
    user32.IsZoomed.restype = wintypes.BOOL

    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL

    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL

    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL

    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND

    user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND, ctypes.POINTER(wintypes.DWORD)
    ]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD

    user32.AttachThreadInput.argtypes = [
        wintypes.DWORD, wintypes.DWORD, wintypes.BOOL
    ]
    user32.AttachThreadInput.restype = wintypes.BOOL

    # shell32 — 托盘与图标提取
    shell32.Shell_NotifyIconW.argtypes = [
        wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)
    ]
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL

    shell32.ExtractIconExW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.c_int,
        ctypes.POINTER(wintypes.HICON),
        ctypes.POINTER(wintypes.HICON),
        wintypes.UINT,
    ]
    shell32.ExtractIconExW.restype = wintypes.UINT

    _user32 = user32
    _shell32 = shell32
    _kernel32 = kernel32


_bind_win32_apis()

# ---------------------------------------------------------------------------
# 托盘控制器（独立线程 + 隐藏窗口 + 全局热键）
# ---------------------------------------------------------------------------

_CLASS_SEQ_LOCK = threading.Lock()
_CLASS_SEQ = 0


def _fit_wchar(text: str, max_wchars: int) -> str:
    """按 UTF-16 WCHAR 数量安全截断字符串，避免含 emoji（代理对）时溢出 ctypes 定长数组。"""
    s = str(text or "")
    if len(s) * 2 <= max_wchars:
        return s
    out: list[str] = []
    used = 0
    for ch in s:
        units = 2 if ord(ch) > 0xFFFF else 1
        if used + units > max_wchars:
            break
        out.append(ch)
        used += units
    return "".join(out)


def _next_class_name() -> str:
    global _CLASS_SEQ
    with _CLASS_SEQ_LOCK:
        _CLASS_SEQ += 1
        seq = _CLASS_SEQ
    return f"LivePotTrayWnd_{os.getpid()}_{seq}"


def _cleanup_weak_tray(ref: "weakref.ReferenceType[TrayController]") -> None:
    ctrl = ref()
    if ctrl is not None:
        try:
            ctrl.stop(timeout=1.5)
        except Exception:
            pass


MenuItem = Tuple[str, Optional[Callable[[], Any]]]


class TrayController:
    """Windows 系统托盘图标与 Ctrl+Alt+P 全局热键控制器。

    所有 Win32 窗口、托盘与热键操作均在专属后台线程中完成，
    提供线程安全的 start / set_hotkey / notify / stop 接口。
    """

    def __init__(
        self,
        tooltip: str = "LivePot",
        icon_exe: Optional[str] = None,
        menu_items: Optional[Sequence[MenuItem]] = None,
        on_left_click: Optional[Callable[[], Any]] = None,
        on_hotkey: Optional[Callable[[], Any]] = None,
        hotkey_enabled: bool = False,
        log_fn: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self._tooltip = str(tooltip or "LivePot")
        self._icon_exe = str(icon_exe) if icon_exe else None
        self._menu_items: list[MenuItem] = list(menu_items) if menu_items else []
        self._on_left_click = on_left_click
        self._on_hotkey = on_hotkey
        self._hotkey_enabled = bool(hotkey_enabled)
        self._log_fn = log_fn

        self._state_lock = threading.Lock()
        self._hotkey_op_lock = threading.Lock()
        self._ready_event = threading.Event()
        self._started_ok = False

        self._thread: Optional[threading.Thread] = None
        self._win32_tid: int = 0
        self._hwnd: int = 0
        self._hicon: int = 0
        self._owns_icon: bool = False
        self._tray_added: bool = False
        self._hotkey_registered: bool = False
        self._class_name: str = ""
        self._msg_taskbar_created: int = 0

        # 保持 WNDPROC 强引用，防止在窗口存活期间被 GC 回收导致崩溃
        self._wndproc: Optional[Any] = None

        self._last_lclick_ts: float = 0.0
        self._hotkey_seq: int = 0
        self._pending_hotkey_req: Optional[Tuple[int, threading.Event, list[bool]]] = None
        self._balloon_queue: "queue.SimpleQueue[Tuple[str, str, int]]" = queue.SimpleQueue()
        self._tooltip_queue: "queue.SimpleQueue[str]" = queue.SimpleQueue()

        atexit.register(_cleanup_weak_tray, weakref.ref(self))

    @property
    def hwnd(self) -> int:
        return self._hwnd

    @property
    def hotkey_registered(self) -> bool:
        return self._hotkey_registered

    def is_alive(self) -> bool:
        t = self._thread
        return bool(t is not None and t.is_alive())

    def _log(self, msg: str) -> None:
        fn = self._log_fn
        if fn is None:
            return
        try:
            fn(f"[win_tray] {msg}")
        except Exception:
            pass

    def _invoke_callback(self, cb: Optional[Callable[[], Any]], name: str = "callback") -> None:
        if cb is None:
            return

        def _runner() -> None:
            try:
                cb()
            except Exception as exc:
                self._log(f"{name} 执行异常: {exc}")

        threading.Thread(
            target=_runner,
            name=f"LivePot-TrayCB-{name}",
            daemon=True,
        ).start()

    # ------------------------------------------------------------------
    # 公共线程安全接口
    # ------------------------------------------------------------------

    def start(self) -> bool:
        """启动托盘后台线程并创建隐藏窗口、托盘图标与全局热键。"""
        if not IS_WINDOWS or _user32 is None or _shell32 is None or _kernel32 is None:
            self._log("非 Windows 平台，跳过系统托盘初始化")
            return False

        with self._state_lock:
            if self.is_alive() and self._hwnd:
                return True

            self._ready_event = threading.Event()
            self._started_ok = False
            self._hwnd = 0
            self._win32_tid = 0
            self._hotkey_registered = False
            self._tray_added = False

            t = threading.Thread(
                target=self._thread_main,
                name="LivePot-WinTray",
                daemon=True,
            )
            self._thread = t

        try:
            t.start()
        except Exception as exc:
            self._log(f"启动托盘线程失败: {exc}")
            return False

        ready = self._ready_event.wait(timeout=3.0)
        if not ready or not self._started_ok:
            self._log("托盘线程启动超时或失败，执行清理")
            self.stop(timeout=1.5)
            return False
        return True

    def set_hotkey(self, enabled: bool) -> bool:
        """线程安全动态启用/禁用 Ctrl+Alt+P 全局热键（通过 WM_APP + 2）。"""
        want = bool(enabled)
        with self._hotkey_op_lock:
            if not IS_WINDOWS or _user32 is None:
                self._hotkey_enabled = want
                return not want

            hwnd = self._hwnd
            if not hwnd or not self.is_alive():
                self._hotkey_enabled = want
                return not want

            if threading.current_thread() is self._thread:
                return self._apply_hotkey_on_thread(want)

            done = threading.Event()
            box = [False]
            self._hotkey_seq += 1
            seq = self._hotkey_seq
            self._pending_hotkey_req = (seq, done, box)

            posted = _user32.PostMessageW(hwnd, WM_SET_HOTKEY, 1 if want else 0, seq)
            if not posted:
                self._pending_hotkey_req = None
                self._log(f"PostMessageW(WM_SET_HOTKEY) 失败, err={ctypes.get_last_error()}")
                return False

            if not done.wait(timeout=2.0):
                if self._pending_hotkey_req and self._pending_hotkey_req[0] == seq:
                    self._pending_hotkey_req = None
                self._log("set_hotkey 等待消息线程响应超时")
                return False
            return box[0]

    def notify(self, title: str, msg: str, info_flags: int = NIIF_INFO) -> bool:
        """发送 Windows 托盘气泡通知（NIF_INFO，线程安全）。"""
        if not IS_WINDOWS or _user32 is None:
            return False
        hwnd = self._hwnd
        if not hwnd or not self.is_alive():
            return False
        try:
            self._balloon_queue.put((str(title or "LivePot"), str(msg or ""), int(info_flags)))
            return bool(_user32.PostMessageW(hwnd, WM_NOTIFY_BALLOON, 0, 0))
        except Exception as exc:
            self._log(f"发送托盘通知失败: {exc}")
            return False

    def update_tooltip(self, tooltip: str) -> bool:
        """线程安全更新托盘悬停提示文本。"""
        self._tooltip = str(tooltip or "LivePot")
        if not IS_WINDOWS or _user32 is None:
            return False
        hwnd = self._hwnd
        if not hwnd or not self.is_alive():
            return False
        try:
            self._tooltip_queue.put(self._tooltip)
            return bool(_user32.PostMessageW(hwnd, WM_UPDATE_TOOLTIP, 0, 0))
        except Exception:
            return False

    def set_menu_items(self, menu_items: Optional[Sequence[MenuItem]]) -> None:
        """线程安全更新右键菜单项。"""
        with self._state_lock:
            self._menu_items = list(menu_items) if menu_items else []

    def stop(self, timeout: float = 3.0) -> None:
        """幂等停止托盘线程，注销热键、删除托盘图标并销毁窗口与图标句柄。"""
        with self._state_lock:
            hwnd = self._hwnd
            thread = self._thread
            tid = self._win32_tid

        if IS_WINDOWS and _user32 is not None and hwnd:
            try:
                # 若右键菜单正处于模态循环中，先取消菜单再发 WM_CLOSE 确保立即退出
                _user32.PostMessageW(hwnd, WM_CANCELMODE, 0, 0)
                _user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            except Exception as exc:
                self._log(f"PostMessageW(WM_CLOSE) 异常: {exc}")

        if thread is not None and thread.is_alive():
            if threading.current_thread() is not thread:
                wait_s = max(0.1, float(timeout))
                thread.join(timeout=wait_s)
                if thread.is_alive() and IS_WINDOWS and _user32 is not None and tid:
                    try:
                        _user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
                    except Exception:
                        pass
                    thread.join(timeout=0.5)

        with self._state_lock:
            if thread is None or not thread.is_alive():
                self._thread = None
                self._win32_tid = 0

    def __enter__(self) -> "TrayController":
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()

    # ------------------------------------------------------------------
    # Win32 线程内部实现（仅在托盘线程调用）
    # ------------------------------------------------------------------

    def _load_icon_on_thread(self) -> Tuple[int, bool]:
        """优先从 icon_exe 提取图标，失败则回退系统 IDI_APPLICATION。"""
        exe_path = self._icon_exe
        if exe_path and os.path.isfile(exe_path):
            try:
                large = wintypes.HICON(0)
                small = wintypes.HICON(0)
                count = _shell32.ExtractIconExW(
                    exe_path, 0, ctypes.byref(large), ctypes.byref(small), 1
                )
                large_val = int(large.value or 0)
                small_val = int(small.value or 0)
                if count > 0 and (small_val or large_val):
                    if small_val:
                        if large_val and large_val != small_val:
                            _user32.DestroyIcon(large_val)
                        return small_val, True
                    return large_val, True
            except Exception as exc:
                self._log(f"ExtractIconExW({exe_path}) 失败，回退默认图标: {exc}")

        # 系统共享图标不可调用 DestroyIcon，owns=False
        default_icon = _user32.LoadIconW(None, ctypes.c_wchar_p(IDI_APPLICATION))
        return int(default_icon or 0), False

    def _make_nid(self, flags: int = 0) -> NOTIFYICONDATAW:
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = TRAY_UID
        nid.uFlags = flags
        return nid

    def _add_tray_icon_on_thread(self) -> bool:
        if not self._hwnd:
            return False
        nid = self._make_nid(NIF_MESSAGE | NIF_ICON | NIF_TIP)
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = self._hicon
        nid.szTip = _fit_wchar(self._tooltip, 127)
        ok = bool(_shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)))
        if ok:
            self._tray_added = True
        else:
            self._log(f"Shell_NotifyIconW(NIM_ADD) 失败, err={ctypes.get_last_error()}")
        return ok

    def _remove_tray_icon_on_thread(self) -> None:
        if not self._tray_added or not self._hwnd:
            return
        try:
            nid = self._make_nid(0)
            _shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
        except Exception as exc:
            self._log(f"Shell_NotifyIconW(NIM_DELETE) 异常: {exc}")
        finally:
            self._tray_added = False

    def _show_balloon_on_thread(self, title: str, msg: str, info_flags: int) -> None:
        if not self._tray_added or not self._hwnd:
            return
        nid = self._make_nid(NIF_INFO)
        nid.szInfoTitle = _fit_wchar(title, 63)
        nid.szInfo = _fit_wchar(msg, 255)
        nid.dwInfoFlags = info_flags
        nid.uTimeout = 5000
        ok = bool(_shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid)))
        if not ok:
            self._log(f"Shell_NotifyIconW(NIF_INFO) 失败, err={ctypes.get_last_error()}")

    def _update_tooltip_on_thread(self, tooltip: str) -> None:
        if not self._tray_added or not self._hwnd:
            return
        nid = self._make_nid(NIF_TIP)
        nid.szTip = _fit_wchar(tooltip, 127)
        _shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def _apply_hotkey_on_thread(self, enabled: bool) -> bool:
        self._hotkey_enabled = bool(enabled)
        if not self._hwnd:
            self._hotkey_registered = False
            return not enabled

        if enabled:
            if self._hotkey_registered:
                return True
            ok = bool(
                _user32.RegisterHotKey(
                    self._hwnd, HOTKEY_ID, HOTKEY_MODIFIERS, HOTKEY_VK
                )
            )
            if ok:
                self._hotkey_registered = True
                return True
            err = ctypes.get_last_error()
            self._hotkey_registered = False
            self._log(f"RegisterHotKey(Ctrl+Alt+P) 失败, err={err}")
            return False

        # enabled == False
        self._unregister_hotkey_on_thread()
        return True

    def _unregister_hotkey_on_thread(self) -> None:
        if not self._hotkey_registered:
            return
        try:
            if self._hwnd:
                _user32.UnregisterHotKey(self._hwnd, HOTKEY_ID)
        except Exception as exc:
            self._log(f"UnregisterHotKey 异常: {exc}")
        finally:
            self._hotkey_registered = False

    def _show_context_menu_on_thread(self, hwnd: int) -> None:
        with self._state_lock:
            items = list(self._menu_items)
        if not items:
            return

        hmenu = _user32.CreatePopupMenu()
        if not hmenu:
            return

        callbacks: dict[int, Callable[[], Any]] = {}
        try:
            for idx, (label, cb) in enumerate(items):
                text = str(label or "")
                is_sep = text == "---" or (cb is None and text.strip("-") == "")
                if is_sep:
                    _user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
                else:
                    cmd_id = MENU_ID_BASE + idx
                    flags = MF_STRING if cb is not None else (MF_STRING | MF_GRAYED)
                    _user32.AppendMenuW(hmenu, flags, cmd_id, text)
                    if cb is not None:
                        callbacks[cmd_id] = cb

            pt = wintypes.POINT()
            _user32.GetCursorPos(ctypes.byref(pt))
            # MSDN KB135788: 弹出托盘菜单前先 SetForegroundWindow，结束后发 WM_NULL
            _user32.SetForegroundWindow(hwnd)
            selected = int(
                _user32.TrackPopupMenuEx(
                    hmenu,
                    TPM_LEFTALIGN | TPM_RIGHTBUTTON | TPM_NONOTIFY | TPM_RETURNCMD,
                    pt.x,
                    pt.y,
                    hwnd,
                    None,
                )
            )
            _user32.PostMessageW(hwnd, WM_NULL, 0, 0)
        finally:
            _user32.DestroyMenu(hmenu)

        if selected and selected in callbacks:
            self._invoke_callback(callbacks[selected], name=f"menu_{selected}")

    def _fail_pending_hotkey_req(self) -> None:
        req = self._pending_hotkey_req
        if req is not None:
            self._pending_hotkey_req = None
            _seq, done, box = req
            box[0] = False
            done.set()

    def _handle_wndproc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        try:
            if self._msg_taskbar_created and msg == self._msg_taskbar_created:
                self._tray_added = False
                self._add_tray_icon_on_thread()
                return 0

            if msg == WM_TRAYICON:
                event = lparam & 0xFFFF
                if event == WM_LBUTTONUP:
                    now = time.monotonic()
                    if now - self._last_lclick_ts >= 0.2:
                        self._last_lclick_ts = now
                        self._invoke_callback(self._on_left_click, name="left_click")
                    return 0
                if event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                    self._show_context_menu_on_thread(hwnd)
                    return 0
                return 0

            if msg == WM_HOTKEY:
                if int(wparam) == HOTKEY_ID:
                    self._invoke_callback(self._on_hotkey, name="hotkey")
                return 0

            if msg == WM_SET_HOTKEY:
                ok = self._apply_hotkey_on_thread(bool(wparam))
                req = self._pending_hotkey_req
                if req is not None and req[0] == int(lparam):
                    self._pending_hotkey_req = None
                    req[2][0] = ok
                    req[1].set()
                return 0

            if msg == WM_NOTIFY_BALLOON:
                latest: Optional[Tuple[str, str, int]] = None
                while True:
                    try:
                        latest = self._balloon_queue.get_nowait()
                    except queue.Empty:
                        break
                if latest is not None:
                    self._show_balloon_on_thread(*latest)
                return 0

            if msg == WM_UPDATE_TOOLTIP:
                latest_tip: Optional[str] = None
                while True:
                    try:
                        latest_tip = self._tooltip_queue.get_nowait()
                    except queue.Empty:
                        break
                if latest_tip is not None:
                    self._update_tooltip_on_thread(latest_tip)
                return 0

            if msg == WM_CLOSE:
                self._unregister_hotkey_on_thread()
                self._remove_tray_icon_on_thread()
                _user32.DestroyWindow(hwnd)
                return 0

            if msg == WM_DESTROY:
                self._unregister_hotkey_on_thread()
                self._remove_tray_icon_on_thread()
                self._fail_pending_hotkey_req()
                self._hwnd = 0
                _user32.PostQuitMessage(0)
                return 0
        except Exception as exc:
            self._log(f"WndProc 处理消息 0x{msg:04X} 异常: {exc}")

        return int(_user32.DefWindowProcW(hwnd, msg, wparam, lparam))

    def _thread_main(self) -> None:
        hinst = int(_kernel32.GetModuleHandleW(None) or 0)
        class_registered = False
        class_name = _next_class_name()
        self._class_name = class_name
        self._win32_tid = int(_kernel32.GetCurrentThreadId())

        try:
            self._msg_taskbar_created = int(
                _user32.RegisterWindowMessageW("TaskbarCreated") or 0
            )
            self._wndproc = WNDPROC(self._handle_wndproc)

            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.style = 0
            wc.lpfnWndProc = self._wndproc
            wc.cbClsExtra = 0
            wc.cbWndExtra = 0
            wc.hInstance = hinst
            wc.hIcon = 0
            wc.hCursor = 0
            wc.hbrBackground = 0
            wc.lpszMenuName = None
            wc.lpszClassName = class_name
            wc.hIconSm = 0

            atom = _user32.RegisterClassExW(ctypes.byref(wc))
            if not atom:
                self._log(f"RegisterClassExW 失败, err={ctypes.get_last_error()}")
                self._ready_event.set()
                return
            class_registered = True

            hwnd = _user32.CreateWindowExW(
                0,
                class_name,
                "",
                WS_OVERLAPPED,
                0,
                0,
                0,
                0,
                None,
                None,
                hinst,
                None,
            )
            hwnd_val = int(hwnd or 0)
            if not hwnd_val:
                self._log(f"CreateWindowExW 失败, err={ctypes.get_last_error()}")
                self._ready_event.set()
                return
            self._hwnd = hwnd_val

            self._hicon, self._owns_icon = self._load_icon_on_thread()
            if not self._add_tray_icon_on_thread():
                self._ready_event.set()
                return

            if self._hotkey_enabled:
                self._apply_hotkey_on_thread(True)

            self._started_ok = True
            self._ready_event.set()

            msg = wintypes.MSG()
            while True:
                ret = _user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))

        except Exception as exc:
            self._log(f"托盘消息线程异常: {exc}")
        finally:
            self._fail_pending_hotkey_req()
            self._unregister_hotkey_on_thread()
            self._remove_tray_icon_on_thread()

            if self._hwnd:
                try:
                    _user32.DestroyWindow(self._hwnd)
                except Exception:
                    pass
                self._hwnd = 0

            if class_registered:
                try:
                    _user32.UnregisterClassW(class_name, hinst)
                except Exception:
                    pass

            if self._hicon and self._owns_icon:
                try:
                    _user32.DestroyIcon(self._hicon)
                except Exception:
                    pass
            self._hicon = 0
            self._owns_icon = False
            self._wndproc = None
            self._win32_tid = 0
            self._ready_event.set()


# ---------------------------------------------------------------------------
# 窗口前置：纯 ctypes EnumWindows + GetWindowTextW + IsWindowVisible
# ---------------------------------------------------------------------------


def bring_window_to_front(title_keyword: str = "LivePot") -> bool:
    """查找标题包含指定关键字的可见顶层窗口，将其恢复并置前。"""
    if not IS_WINDOWS or _user32 is None or _kernel32 is None:
        return False

    keyword = (title_keyword or "").strip()
    if not keyword:
        return False
    kw_lower = keyword.lower()

    found_hwnd = [0]

    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        try:
            if not _user32.IsWindowVisible(hwnd):
                return True
            length = _user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            _user32.GetWindowTextW(hwnd, buf, length + 1)
            if kw_lower in buf.value.lower():
                found_hwnd[0] = int(hwnd)
                return False  # 找到即停止枚举
        except Exception:
            pass
        return True

    cb = WNDENUMPROC(_enum_cb)
    _user32.EnumWindows(cb, 0)

    target = found_hwnd[0]
    if not target:
        return False

    try:
        # 最小化或普通状态用 SW_RESTORE 恢复；最大化窗口用 SW_SHOW 保留最大化
        if _user32.IsZoomed(target) and not _user32.IsIconic(target):
            _user32.ShowWindow(target, SW_SHOW)
        else:
            _user32.ShowWindow(target, SW_RESTORE)

        if not _user32.SetForegroundWindow(target):
            # Windows 11 前台锁兜底：短暂附加前台窗口线程输入队列
            fg_hwnd = int(_user32.GetForegroundWindow() or 0)
            cur_tid = int(_kernel32.GetCurrentThreadId())
            fg_tid = (
                int(_user32.GetWindowThreadProcessId(fg_hwnd, None))
                if fg_hwnd
                else 0
            )
            attached = False
            if fg_tid and fg_tid != cur_tid:
                attached = bool(_user32.AttachThreadInput(fg_tid, cur_tid, True))
            try:
                _user32.BringWindowToTop(target)
                _user32.SetForegroundWindow(target)
            finally:
                if attached:
                    _user32.AttachThreadInput(fg_tid, cur_tid, False)
    except Exception:
        return False

    return True


# ---------------------------------------------------------------------------
# 分享文案链接提取（抖音 / B 站 / 虎牙 / 斗鱼 / 快手 / Twitch / YouTube）
# ---------------------------------------------------------------------------

SUPPORTED_DOMAINS: Tuple[str, ...] = (
    "douyin.com",
    "iesdouyin.com",
    "bilibili.com",
    "b23.tv",
    "huya.com",
    "douyu.com",
    "kuaishou.com",
    "twitch.tv",
    "youtube.com",
    "youtu.be",
)

_HTTP_URL_RE = re.compile(
    r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+",
    re.IGNORECASE,
)

_DOMAIN_PATTERN = "|".join(re.escape(d) for d in SUPPORTED_DOMAINS)
_BARE_DOMAIN_URL_RE = re.compile(
    rf"(?<![A-Za-z0-9@._\-])"
    rf"(?:[A-Za-z0-9\-]+\.)*(?:{_DOMAIN_PATTERN})"
    rf"(?::\d+)?"
    rf"/[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+",
    re.IGNORECASE,
)

_DOUYIN_MODAL_ID_RE = re.compile(r"(?<![A-Za-z0-9_])modal_id=(\d{8,})(?!\d)")
_DOUYIN_ITEM_ID_RE = re.compile(r"(?<![A-Za-z0-9_])item_ids=(\d{8,})(?!\d)")
_DOUYIN_SHARE_VIDEO_RE = re.compile(
    r"(?:^|[\s/?&])(?:share/)?video/(\d{15,})(?!\d)"
)


def _is_supported_host(host: str) -> bool:
    clean = (host or "").strip().lower().split(":", 1)[0].strip(".")
    if not clean:
        return False
    return any(clean == dom or clean.endswith("." + dom) for dom in SUPPORTED_DOMAINS)


def _clean_url_trailing(url: str) -> str:
    """剔除分享文案粘在链接末尾的标点与不成对括号。"""
    while url:
        ch = url[-1]
        if ch in ".,;:!?'\"<>":
            url = url[:-1]
        elif ch == ")" and url.count(")") > url.count("("):
            url = url[:-1]
        elif ch == "]" and url.count("]") > url.count("["):
            url = url[:-1]
        else:
            break
    return url


def _has_meaningful_target(parsed: urllib.parse.ParseResult) -> bool:
    return bool((parsed.path or "").strip("/")) or bool(parsed.query)


def extract_supported_url(text: str) -> str:
    """从 App 分享文案或剪贴板文本中精准提取受支持的视频/直播间 URL。

    支持：
    - 抖音（含 v.douyin.com 短链、live/www/iesdouyin.com、以及残缺的 modal_id= 片段）
    - B 站（bilibili.com / b23.tv）
    - 虎牙（huya.com）、斗鱼（douyu.com）、快手（kuaishou.com）
    - Twitch（twitch.tv）、YouTube（youtube.com / youtu.be）

    未找到受支持的链接时返回空字符串 ""。
    """
    if not text or not isinstance(text, str):
        return ""

    raw = text.strip()
    if not raw:
        return ""

    # 1. 优先提取带 http:// 或 https:// 的受支持完整链接
    for m in _HTTP_URL_RE.finditer(raw):
        cand = _clean_url_trailing(m.group(0))
        if not cand:
            continue
        try:
            parsed = urllib.parse.urlparse(cand)
        except Exception:
            continue
        if _is_supported_host(parsed.netloc) and _has_meaningful_target(parsed):
            return cand

    # 2. 尝试提取省略了协议头的受支持域名链接（如 b23.tv/abc123、www.huya.com/660000）
    for m in _BARE_DOMAIN_URL_RE.finditer(raw):
        cand = "https://" + _clean_url_trailing(m.group(0))
        try:
            parsed = urllib.parse.urlparse(cand)
        except Exception:
            continue
        if _is_supported_host(parsed.netloc) and _has_meaningful_target(parsed):
            return cand

    # 3. 兜底：抖音网页残缺片段（如 HQ4kd?from_tab_name=main&modal_id=7716164623619181878）
    # 先移除其他非受支持域名的完整 URL，避免误匹配第三方站点的 modal_id 参数
    stripped = _HTTP_URL_RE.sub(" ", raw)
    for pat in (_DOUYIN_MODAL_ID_RE, _DOUYIN_ITEM_ID_RE, _DOUYIN_SHARE_VIDEO_RE):
        m = pat.search(stripped)
        if m:
            return f"https://www.douyin.com/video/{m.group(1)}"

    return ""
