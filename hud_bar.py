# -*- coding: utf-8 -*-
"""LivePot 全屏智能悬浮控制条（Fullscreen HUD Bar）。

设计目标：
- 在 PotPlayer 全屏播放期间，无需 Alt+Tab 切出全屏即可一键控制：
  实时翻译开关 / 直播弹幕开关 / 零转码无损录制 / 收藏与历史速切「换台」/ 呼出主窗口；
- 平时自动收起为屏幕正上方仅 6px 高的超淡半透明胶囊把手，绝不遮挡视频画面；
- 鼠标移至屏幕顶部中央（或悬停把手）立即丝滑展开，离开 1.4 秒后自动收起（可点 📌 固定）；
- 64 位安全 Win32 WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE + 250ms 置顶心跳，
  永不抢占 PotPlayer 键盘焦点，绝不打断全屏。
"""
from __future__ import annotations

import ctypes
import io
import os
import queue
import re
import threading
import time
import tkinter as tk
from pathlib import Path

GWL_EXSTYLE = -20
GWLP_HWNDPARENT = -8
WS_EX_TOPMOST = 0x00000008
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
CURSOR_POLL_MS = 140
AUTO_HIDE_DELAY_SEC = 1.4

HANDLE_W = 120
HANDLE_H = 6
BAR_Y_OFFSET = 8

# 深色磨砂视觉色板
BG_BAR = "#14171F"
BORDER_BAR = "#2D3648"
FG_TEXT = "#E8EDF5"
FG_MUTED = "#94A3B8"
BTN_BG = "#222836"
BTN_HOVER = "#2F374A"
ACCENT_BLUE = "#2563EB"
ACCENT_GREEN = "#16A34A"
ACCENT_RED = "#DC2626"
ACCENT_AMBER = "#D97706"


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def get_cursor_pos():
    """读取屏幕坐标下的当前鼠标位置（仅 Windows 有效，非 Windows 返回 None）。"""
    if os.name != "nt":
        return None
    try:
        pt = _POINT()
        if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
            return int(pt.x), int(pt.y)
    except Exception:
        pass
    return None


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


def _apply_win32_hud_styles(hwnd_val):
    """64 位安全设置 HUD 浮窗样式：置顶、不占任务栏、永不抢焦点、解除 owner 绑定。"""
    if os.name != "nt" or not hwnd_val:
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        get_long, set_long = _win32_long_ptr_funcs(user32)
        target = _resolve_win32_hwnd(user32, hwnd_val)
        set_long(target, GWLP_HWNDPARENT, 0)
        style = int(get_long(target, GWL_EXSTYLE))
        new_style = style | WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        set_long(target, GWL_EXSTYLE, new_style)
        swp = user32.SetWindowPos
        swp.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
        ]
        swp.restype = ctypes.c_int
        swp(
            target, ctypes.c_void_p(HWND_TOPMOST), 0, 0, 0, 0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW | SWP_FRAMECHANGED,
        )
        return True
    except Exception:
        return False


def _assert_win32_topmost(hwnd_val):
    if os.name != "nt" or not hwnd_val:
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        target = _resolve_win32_hwnd(user32, hwnd_val)
        swp = user32.SetWindowPos
        swp.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
        ]
        swp.restype = ctypes.c_int
        swp(
            target, ctypes.c_void_p(HWND_TOPMOST), 0, 0, 0, 0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
        )
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 纯逻辑几何与触发区计算（无 GUI 依赖，方便单元测试）
# ---------------------------------------------------------------------------

def compute_hud_geometry(screen_w, screen_h, bar_w, bar_h, collapsed=True, y_offset=BAR_Y_OFFSET):
    """计算居中停靠于屏幕顶部的几何矩形 (x, y, w, h)，自动防止越界。"""
    sw = max(640, int(screen_w or 1920))
    sh = max(480, int(screen_h or 1080))
    if collapsed:
        w = min(sw - 16, HANDLE_W)
        h = HANDLE_H
        x = max(0, (sw - w) // 2)
        y = 0
        return x, y, w, h
    w = min(sw - 24, max(360, int(bar_w or 680)))
    h = min(sh // 4, max(36, int(bar_h or 44)))
    x = max(8, (sw - w) // 2)
    y = max(0, min(sh - h - 8, int(y_offset)))
    return x, y, w, h


def should_expand_for_cursor(
    cx, cy, screen_w, bar_x, bar_y, bar_w, bar_h,
    expanded=False, trigger_half_w=240, edge_px=8, margin_px=18,
):
    """根据当前鼠标坐标判断是否处于 HUD 顶部唤醒区或展开后的交互区内。"""
    if cx is None or cy is None:
        return False
    sw = max(640, int(screen_w or 1920))
    center_x = sw // 2
    in_top_trigger = (0 <= cy <= edge_px) and (center_x - trigger_half_w <= cx <= center_x + trigger_half_w)
    if not expanded:
        return in_top_trigger
    in_bar = (
        (bar_x - margin_px) <= cx <= (bar_x + bar_w + margin_px)
        and 0 <= cy <= (bar_y + bar_h + margin_px)
    )
    return in_top_trigger or in_bar


def format_hud_status(platform="", quality="", title="", recording=False, rec_text=""):
    """格式化 HUD 左侧状态胶囊文本（紧凑防溢出）。"""
    parts = []
    if platform:
        parts.append(str(platform))
    if quality and str(quality).lower() not in ("", "best", "smart"):
        parts.append(str(quality))
    if title:
        clean_t = str(title).strip()
        if len(clean_t) > 16:
            clean_t = clean_t[:15] + "…"
        parts.append(clean_t)
    label = " · ".join(parts) if parts else "LivePot 就绪"
    if recording:
        r_info = f" {rec_text}" if rec_text else ""
        return f"● 录制中{r_info} ｜ {label}"
    return f"⚡ {label}"


def _copy_image_to_win32_clipboard(pil_img):
    """把 PIL Image 写入 Windows 剪贴板（CF_DIB），可在微信/QQ 直接 Ctrl+V 粘贴发图。"""
    if os.name != "nt":
        return False
    try:
        buf = io.BytesIO()
        pil_img.convert("RGB").save(buf, "BMP")
        dib = buf.getvalue()[14:]  # 去掉 14 字节 BMP 文件头即标准 CF_DIB
        CF_DIB = 8
        GMEM_MOVEABLE = 0x0002
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
        user32.SetClipboardData.restype = ctypes.c_void_p

        if not user32.OpenClipboard(None):
            return False
        try:
            user32.EmptyClipboard()
            h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(dib))
            if not h_mem:
                return False
            ptr = kernel32.GlobalLock(h_mem)
            if not ptr:
                return False
            try:
                ctypes.memmove(ptr, dib, len(dib))
            finally:
                kernel32.GlobalUnlock(h_mem)
            user32.SetClipboardData(CF_DIB, h_mem)
            return True
        finally:
            user32.CloseClipboard()
    except Exception:
        return False


def capture_annotated_screenshot(out_dir, caption_en="", caption_zh="", title="", copy_clipboard=True, img_override=None):
    """一键抓屏（含置顶双语字幕/弹幕）保存无损 PNG，并在有译文时同步写同名双语笔记且复制位图到剪贴板。"""
    from PIL import ImageDraw, ImageFont, ImageGrab

    save_dir = Path(out_dir)
    save_dir.mkdir(parents=True, exist_ok=True)
    img = img_override.copy() if img_override is not None else ImageGrab.grab()
    en_s = (caption_en or "").strip()
    zh_s = (caption_zh or "").strip()

    # 若外部传入了独立字幕文本且图像由测试/离线提供，叠加半透明底部双语字幕条（实屏抓图若已显示字幕窗仍保留原样）
    if (en_s or zh_s) and img_override is not None:
        w, h = img.size
        overlay = img.convert("RGBA")
        band_h = 92 if (en_s and zh_s) else 56
        draw = ImageDraw.Draw(overlay)
        draw.rectangle([0, h - band_h, w, h], fill=(12, 16, 24, 210))
        try:
            font_zh = ImageFont.truetype(r"C:\Windows\Fonts\msyhbd.ttc", 22)
            font_en = ImageFont.truetype(r"C:\Windows\Fonts\msyh.ttc", 15)
        except Exception:
            font_zh = ImageFont.load_default()
            font_en = font_zh
        y_cur = h - band_h + 10
        if en_s:
            draw.text((20, y_cur), en_s[:110], fill=(186, 198, 214, 255), font=font_en)
            y_cur += 28
        if zh_s:
            draw.text((20, y_cur), zh_s[:90], fill=(255, 255, 255, 255), font=font_zh)
        img = overlay.convert("RGB")

    safe_t = re.sub(r'[\\/:*?"<>|\s]+', "_", (title or "").strip())[:24].strip("_")
    stamp = time.strftime("%Y%m%d_%H%M%S")
    fname = f"LivePot_{stamp}_{safe_t}.png" if safe_t else f"LivePot_{stamp}.png"
    out_path = save_dir / fname
    img.save(out_path, "PNG", optimize=True)

    txt_path = ""
    if en_s or zh_s:
        tp = out_path.with_suffix(".txt")
        lines = []
        if zh_s:
            lines.append(zh_s)
        if en_s:
            lines.append(en_s)
        tp.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
        txt_path = str(tp)

    copied = _copy_image_to_win32_clipboard(img) if copy_clipboard else False
    return {"ok": True, "path": str(out_path), "txt_path": txt_path, "copied": copied, "size": img.size}


# ---------------------------------------------------------------------------
# 全屏智能悬浮控制条窗口
# ---------------------------------------------------------------------------

class FullscreenHudBar:
    """全屏边缘自动隐藏悬浮控制条（支持翻译/弹幕/录制/换台/呼出主窗）。"""

    def __init__(
        self,
        parent=None,
        on_toggle_translate=None,
        on_toggle_danmaku=None,
        on_toggle_record=None,
        on_screenshot=None,
        on_switch_channel=None,
        get_channels=None,
        on_show_main=None,
        on_close=None,
        pinned=False,
    ):
        self._parent = parent
        self._on_toggle_translate = on_toggle_translate
        self._on_toggle_danmaku = on_toggle_danmaku
        self._on_toggle_record = on_toggle_record
        self._on_screenshot = on_screenshot
        self._on_switch_channel = on_switch_channel
        self._get_channels = get_channels
        self._on_show_main = on_show_main
        self._on_close = on_close

        self._pinned = bool(pinned)
        self._expanded = bool(pinned)
        self._closed = False
        self._hidden = False
        self._menu_open = False
        self._last_inside_ts = time.monotonic()
        self._q = queue.Queue()

        self._state = {
            "playing": False,
            "platform": "",
            "quality": "",
            "title": "",
            "translating": False,
            "danmaku": False,
            "recording": False,
            "rec_text": "",
        }

        if parent is not None:
            self._win = tk.Toplevel(parent)
            self._owns_root = False
        else:
            self._win = tk.Tk()
            self._owns_root = True

        self._win.withdraw()
        self._win.overrideredirect(True)
        self._win.attributes("-topmost", True)
        self._win.configure(bg=BORDER_BAR)

        self._screen_w = max(640, self._win.winfo_screenwidth())
        self._screen_h = max(480, self._win.winfo_screenheight())
        self._bar_geom = (0, 0, 740, 44)
        self._menu_win = None

        self._build_ui()
        self._apply_layout(expanded=self._expanded)
        self._win.deiconify()
        self._win.update_idletasks()
        self._apply_win32_styles()

        self._win.after(120, self._poll_queue)
        self._win.after(CURSOR_POLL_MS, self._poll_cursor)
        self._win.after(TOPMOST_HEARTBEAT_MS, self._heartbeat_topmost)

    def _build_ui(self):
        # 1) 收起态：6px 极细半透明顶边把手
        self._handle_frame = tk.Frame(self._win, bg="#1E293B", cursor="hand2")
        self._handle_pill = tk.Frame(self._handle_frame, bg="#60A5FA", height=2, width=48)
        self._handle_pill.place(relx=0.5, rely=0.5, anchor="center")
        for w in (self._handle_frame, self._handle_pill):
            w.bind("<Enter>", lambda _e: self.expand())
            w.bind("<Button-1>", lambda _e: self.expand())

        # 2) 展开态：深色磨砂紧凑工具栏
        self._bar_outer = tk.Frame(self._win, bg=BORDER_BAR, padx=1, pady=1)
        self._bar_inner = tk.Frame(self._bar_outer, bg=BG_BAR, padx=10, pady=6)
        self._bar_inner.pack(fill="both", expand=True)

        self._status_lbl = tk.Label(
            self._bar_inner,
            text="⚡ LivePot 就绪",
            bg=BG_BAR,
            fg=FG_TEXT,
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=4,
        )
        self._status_lbl.pack(side="left", padx=(0, 8))

        def _mk_btn(text, cmd, fg=FG_TEXT):
            b = tk.Label(
                self._bar_inner,
                text=text,
                bg=BTN_BG,
                fg=fg,
                font=("Microsoft YaHei UI", 9),
                padx=9,
                pady=3,
                cursor="hand2",
            )
            b.bind("<Button-1>", lambda _e, fn=cmd: self._safe_call(fn))
            b.bind("<Enter>", lambda _e, w=b: self._on_btn_hover(w, True))
            b.bind("<Leave>", lambda _e, w=b: self._on_btn_hover(w, False))
            b.pack(side="left", padx=3)
            return b

        self._btn_trans = _mk_btn("🌐 翻译", self._handle_toggle_translate)
        self._btn_dm = _mk_btn("💬 弹幕", self._handle_toggle_danmaku)
        self._btn_rec = _mk_btn("● 录制", self._handle_toggle_record)
        self._btn_shot = _mk_btn("📸 截图", self._handle_screenshot)
        self._btn_chan = _mk_btn("📺 换台 ▾", self._toggle_channel_menu)

        sep = tk.Frame(self._bar_inner, bg="#334155", width=1, height=18)
        sep.pack(side="left", padx=6)

        self._btn_pin = _mk_btn("📌", self._toggle_pin)
        self._btn_main = _mk_btn("主窗", self._handle_show_main)
        self._btn_close = _mk_btn("×", self._handle_close, fg=FG_MUTED)

        self._active_bg = {}
        self._refresh_visuals()

    def _on_btn_hover(self, widget, entered):
        base = self._active_bg.get(widget, BTN_BG)
        if entered:
            widget.configure(bg=BTN_HOVER if base == BTN_BG else base)
        else:
            widget.configure(bg=base)

    def _safe_call(self, fn):
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

    def _handle_toggle_translate(self):
        self._safe_call(self._on_toggle_translate)

    def _handle_toggle_danmaku(self):
        self._safe_call(self._on_toggle_danmaku)

    def _handle_toggle_record(self):
        self._safe_call(self._on_toggle_record)

    def _handle_screenshot(self):
        self._close_channel_menu()
        self._safe_call(self._on_screenshot)

    def _handle_show_main(self):
        self._close_channel_menu()
        self._safe_call(self._on_show_main)

    def _handle_close(self):
        self._close_channel_menu()
        if callable(self._on_close):
            self._safe_call(self._on_close)
        else:
            self.hide()

    def _toggle_pin(self):
        self._pinned = not self._pinned
        if self._pinned:
            self.expand()
        self._refresh_visuals()

    def _apply_win32_styles(self):
        try:
            _apply_win32_hud_styles(self._win.winfo_id())
        except Exception:
            pass

    def _apply_layout(self, expanded):
        if self._closed:
            return
        self._expanded = bool(expanded)
        self._handle_frame.pack_forget()
        self._bar_outer.pack_forget()

        if self._expanded:
            self._bar_outer.pack(fill="both", expand=True)
            self._win.update_idletasks()
            req_w = max(560, self._bar_outer.winfo_reqwidth() + 4)
            req_h = max(38, self._bar_outer.winfo_reqheight() + 2)
            x, y, w, h = compute_hud_geometry(
                self._screen_w, self._screen_h, req_w, req_h, collapsed=False
            )
            self._bar_geom = (x, y, w, h)
            self._win.geometry(f"{w}x{h}+{x}+{y}")
            try:
                self._win.attributes("-alpha", 0.93)
            except Exception:
                pass
        else:
            self._close_channel_menu()
            self._handle_frame.pack(fill="both", expand=True)
            x, y, w, h = compute_hud_geometry(
                self._screen_w, self._screen_h, HANDLE_W, HANDLE_H, collapsed=True
            )
            self._bar_geom = (x, y, w, h)
            self._win.geometry(f"{w}x{h}+{x}+{y}")
            try:
                self._win.attributes("-alpha", 0.52)
            except Exception:
                pass

    def _refresh_visuals(self):
        if self._closed:
            return
        st = self._state
        txt = format_hud_status(
            platform=st["platform"],
            quality=st["quality"],
            title=st["title"],
            recording=st["recording"],
            rec_text=st["rec_text"],
        )
        self._status_lbl.configure(
            text=txt,
            fg="#FCA5A5" if st["recording"] else FG_TEXT,
        )

        # 翻译按钮高亮
        t_bg = ACCENT_GREEN if st["translating"] else BTN_BG
        self._btn_trans.configure(text=("🌐 翻译:开" if st["translating"] else "🌐 翻译"), bg=t_bg, fg="#FFFFFF" if st["translating"] else FG_TEXT)
        self._active_bg[self._btn_trans] = t_bg

        # 弹幕按钮高亮
        d_bg = ACCENT_BLUE if st["danmaku"] else BTN_BG
        self._btn_dm.configure(text=("💬 弹幕:开" if st["danmaku"] else "💬 弹幕"), bg=d_bg, fg="#FFFFFF" if st["danmaku"] else FG_TEXT)
        self._active_bg[self._btn_dm] = d_bg

        # 录制按钮高亮
        r_bg = ACCENT_RED if st["recording"] else BTN_BG
        self._btn_rec.configure(text=("■ 停录" if st["recording"] else "● 录制"), bg=r_bg, fg="#FFFFFF" if st["recording"] else FG_TEXT)
        self._active_bg[self._btn_rec] = r_bg

        # 固定图钉高亮
        p_bg = ACCENT_AMBER if self._pinned else BTN_BG
        self._btn_pin.configure(bg=p_bg, fg="#FFFFFF" if self._pinned else FG_MUTED)
        self._active_bg[self._btn_pin] = p_bg

        # 收起把手颜色随录制状态微调
        self._handle_pill.configure(bg=ACCENT_RED if st["recording"] else "#60A5FA")

        if self._expanded:
            self._win.update_idletasks()
            req_w = max(560, self._bar_outer.winfo_reqwidth() + 4)
            req_h = max(38, self._bar_outer.winfo_reqheight() + 2)
            x, y, w, h = compute_hud_geometry(
                self._screen_w, self._screen_h, req_w, req_h, collapsed=False
            )
            if abs(w - self._bar_geom[2]) > 8 or abs(h - self._bar_geom[3]) > 4:
                self._bar_geom = (x, y, w, h)
                self._win.geometry(f"{w}x{h}+{x}+{y}")

    def _close_channel_menu(self):
        self._menu_open = False
        mw = self._menu_win
        self._menu_win = None
        if mw is not None:
            try:
                mw.destroy()
            except Exception:
                pass

    def _toggle_channel_menu(self):
        if self._menu_open:
            self._close_channel_menu()
            return
        items = []
        if callable(self._get_channels):
            try:
                items = list(self._get_channels() or [])
            except Exception:
                items = []

        self._close_channel_menu()
        mw = tk.Toplevel(self._win)
        mw.overrideredirect(True)
        mw.attributes("-topmost", True)
        mw.configure(bg=BORDER_BAR)
        try:
            mw.attributes("-alpha", 0.96)
        except Exception:
            pass

        inner = tk.Frame(mw, bg=BG_BAR, padx=6, pady=6)
        inner.pack(fill="both", expand=True, padx=1, pady=1)

        if not items:
            tk.Label(
                inner, text="暂无收藏或最近播放记录", bg=BG_BAR, fg=FG_MUTED,
                font=("Microsoft YaHei UI", 9), padx=12, pady=8,
            ).pack(fill="x")
        else:
            for ch in items[:14]:
                if ch.get("sep"):
                    tk.Frame(inner, bg="#334155", height=1).pack(fill="x", pady=4)
                    continue
                lbl_txt = str(ch.get("label") or ch.get("name") or ch.get("url") or "")[:44]
                is_live = bool(ch.get("live"))
                row = tk.Label(
                    inner,
                    text=lbl_txt,
                    anchor="w",
                    bg=BG_BAR,
                    fg="#86EFAC" if is_live else FG_TEXT,
                    font=("Microsoft YaHei UI", 9, "bold" if is_live else "normal"),
                    padx=10,
                    pady=5,
                    cursor="hand2",
                )
                row.bind("<Enter>", lambda _e, w=row: w.configure(bg=BTN_HOVER))
                row.bind("<Leave>", lambda _e, w=row: w.configure(bg=BG_BAR))
                row.bind("<Button-1>", lambda _e, item=ch: self._pick_channel(item))
                row.pack(fill="x")

        mw.update_idletasks()
        bx, by, bw, bh = self._bar_geom
        mw_w = min(380, max(240, mw.winfo_reqwidth() + 8))
        mw_h = min(440, mw.winfo_reqheight() + 4)
        mx = max(8, min(self._screen_w - mw_w - 8, bx + bw // 2 - mw_w // 2))
        my = by + bh + 4
        mw.geometry(f"{mw_w}x{mw_h}+{mx}+{my}")
        try:
            _apply_win32_hud_styles(mw.winfo_id())
        except Exception:
            pass
        self._menu_win = mw
        self._menu_open = True
        self._last_inside_ts = time.monotonic()

    def _pick_channel(self, item):
        self._close_channel_menu()
        if callable(self._on_switch_channel):
            try:
                self._on_switch_channel(item)
            except Exception:
                pass
        if not self._pinned:
            self.collapse()

    def _poll_cursor(self):
        if self._closed:
            return
        if not self._hidden:
            pos = get_cursor_pos()
            if pos is not None:
                cx, cy = pos
                bx, by, bw, bh = self._bar_geom
                inside = should_expand_for_cursor(
                    cx, cy, self._screen_w, bx, by, bw, bh, expanded=self._expanded
                )
                if self._menu_open and self._menu_win is not None:
                    try:
                        mx = self._menu_win.winfo_rootx()
                        my = self._menu_win.winfo_rooty()
                        mw = self._menu_win.winfo_width()
                        mh = self._menu_win.winfo_height()
                        if (mx - 12) <= cx <= (mx + mw + 12) and (my - 12) <= cy <= (my + mh + 12):
                            inside = True
                    except Exception:
                        pass
                now = time.monotonic()
                if inside:
                    self._last_inside_ts = now
                    if not self._expanded:
                        self._apply_layout(expanded=True)
                elif self._expanded and not self._pinned:
                    if (now - self._last_inside_ts) >= AUTO_HIDE_DELAY_SEC:
                        self._apply_layout(expanded=False)
        self._win.after(CURSOR_POLL_MS, self._poll_cursor)

    def _heartbeat_topmost(self):
        if self._closed:
            return
        if not self._hidden:
            try:
                _assert_win32_topmost(self._win.winfo_id())
                if self._menu_open and self._menu_win is not None:
                    _assert_win32_topmost(self._menu_win.winfo_id())
            except Exception:
                pass
        self._win.after(TOPMOST_HEARTBEAT_MS, self._heartbeat_topmost)

    def _poll_queue(self):
        if self._closed:
            return
        changed = False
        try:
            while True:
                op, payload = self._q.get_nowait()
                if op == "state":
                    for k, v in payload.items():
                        if v is not None and k in self._state:
                            self._state[k] = v
                            changed = True
                elif op == "expand":
                    self._last_inside_ts = time.monotonic()
                    if not self._expanded:
                        self._apply_layout(expanded=True)
                elif op == "collapse":
                    if self._expanded and not self._pinned:
                        self._apply_layout(expanded=False)
                elif op == "show":
                    self._hidden = False
                    self._win.deiconify()
                    self._apply_win32_styles()
                elif op == "hide":
                    self._hidden = True
                    self._close_channel_menu()
                    self._win.withdraw()
                elif op == "close":
                    self._do_close()
                    return
        except queue.Empty:
            pass
        if changed:
            self._refresh_visuals()
        self._win.after(120, self._poll_queue)

    # --- 线程安全公开 API ---

    def update_state(
        self,
        playing=None,
        platform=None,
        quality=None,
        title=None,
        translating=None,
        danmaku=None,
        recording=None,
        rec_text=None,
    ):
        if self._closed:
            return
        self._q.put(("state", {
            "playing": playing,
            "platform": platform,
            "quality": quality,
            "title": title,
            "translating": translating,
            "danmaku": danmaku,
            "recording": recording,
            "rec_text": rec_text,
        }))

    def expand(self):
        if not self._closed:
            self._q.put(("expand", None))

    def collapse(self):
        if not self._closed:
            self._q.put(("collapse", None))

    def show(self):
        if not self._closed:
            self._q.put(("show", None))

    def hide(self):
        if not self._closed:
            self._q.put(("hide", None))

    def is_open(self):
        return not self._closed and not self._hidden

    def _do_close(self):
        if self._closed:
            return
        self._closed = True
        self._close_channel_menu()
        try:
            self._win.destroy()
        except Exception:
            pass

    def close(self):
        if self._closed:
            return
        if threading.current_thread() is threading.main_thread():
            self._do_close()
        else:
            self._q.put(("close", None))
