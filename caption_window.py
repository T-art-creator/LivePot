# -*- coding: utf-8 -*-
"""LivePot 独立置顶无边框字幕窗（Tkinter）。

特性：
- overrideredirect(True) + -topmost + 半透明黑底
- 上排英文小字灰色，下排中文大字白色
- 支持鼠标拖动、字号调整、透明度设置、Windows 点击穿透（WS_EX_TRANSPARENT）
- 线程安全：show() / set_status() / close() 均可从后台线程安全调用
"""
import ctypes
import os
import tkinter as tk


GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020


class CaptionWindow:
    """独立置顶无边框双语字幕窗。"""

    def __init__(self, parent=None, font_size=28, opacity=0.85, on_close=None):
        self._owns_root = parent is None
        self.win = tk.Tk() if self._owns_root else tk.Toplevel(parent)
        self._on_close = on_close
        self._closed = False
        self._font_size = max(14, min(64, int(font_size or 28)))
        self._opacity = max(0.25, min(1.0, float(opacity if opacity is not None else 0.85)))
        self._click_through = False
        self._drag_x = 0
        self._drag_y = 0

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

        # 顶部极简控制条（状态提示 + 字号/穿透/关闭）
        bar = tk.Frame(self._container, bg="#111111")
        bar.pack(fill="x", pady=(0, 4))

        self._status_lbl = tk.Label(
            bar,
            text="LivePot 实时翻译准备中…（可拖动；双击或点 × 关闭）",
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

        # 绑定拖动与滚轮调字号
        for widget in (self.win, self._container, bar, self._status_lbl, self._en_lbl, self._zh_lbl):
            widget.bind("<ButtonPress-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._on_drag)
            widget.bind("<MouseWheel>", self._on_wheel)

        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.reposition()

    def _en_font_px(self):
        return max(12, int(round(self._font_size * 0.58)))

    def _start_drag(self, event):
        self._drag_x = event.x_root - self.win.winfo_x()
        self._drag_y = event.y_root - self.win.winfo_y()

    def _on_drag(self, event):
        x = event.x_root - self._drag_x
        y = event.y_root - self._drag_y
        self.win.geometry(f"+{x}+{y}")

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

    def show(self, en, zh):
        """线程安全：更新上排英文 + 下排中文。"""
        en_s = (en or "").strip()
        zh_s = (zh or "").strip()

        def _apply():
            if self._closed:
                return
            if zh_s:
                self._en_lbl.config(text=en_s)
                self._zh_lbl.config(text=zh_s)
            else:
                # 无翻译后端时，把英文放大到主排方便阅读
                self._en_lbl.config(text="（仅英文字幕）")
                self._zh_lbl.config(text=en_s)
            self._keep_topmost()

        self._run_ui(_apply)

    def set_status(self, text):
        """线程安全：更新顶部状态行。"""
        msg = (text or "").strip()

        def _apply():
            if self._closed:
                return
            self._status_lbl.config(text=msg)

        self._run_ui(_apply)

    def set_font(self, px):
        px = max(14, min(64, int(px)))
        self._font_size = px

        def _apply():
            if self._closed:
                return
            self._en_lbl.config(font=("Microsoft YaHei UI", self._en_font_px()))
            self._zh_lbl.config(font=("Microsoft YaHei UI", self._font_size, "bold"))

        self._run_ui(_apply)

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

        self._run_ui(_apply)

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
                    hwnd = ctypes.windll.user32.GetParent(self.win.winfo_id()) or self.win.winfo_id()
                    style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
                    if self._click_through:
                        style = style | WS_EX_LAYERED | WS_EX_TRANSPARENT
                    else:
                        style = (style | WS_EX_LAYERED) & ~WS_EX_TRANSPARENT
                    ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
                except Exception:
                    pass

        self._run_ui(_apply)
        return self._click_through

    def reposition(self, x=None, y=None, width=None):
        """定位到底部居中（或指定位置/宽度）。"""
        def _apply():
            if self._closed:
                return
            self.win.update_idletasks()
            sw = self.win.winfo_screenwidth()
            sh = self.win.winfo_screenheight()
            w = int(width) if width else min(1160, max(640, int(sw * 0.72)))
            h = max(130, self._font_size * 4 + 36)
            px = int(x) if x is not None else max(0, (sw - w) // 2)
            py = int(y) if y is not None else max(0, sh - h - 76)
            wrap = max(480, w - 48)
            self._en_lbl.config(wraplength=wrap)
            self._zh_lbl.config(wraplength=wrap)
            self.win.geometry(f"{w}x{h}+{px}+{py}")
            self._keep_topmost()

        _apply()

    def _keep_topmost(self):
        try:
            self.win.wm_attributes("-topmost", True)
            self.win.lift()
        except Exception:
            pass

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
        try:
            self.win.after(0, self._destroy_now)
        except Exception:
            self._destroy_now()

    def _destroy_now(self):
        try:
            if self._owns_root:
                self.win.quit()
            self.win.destroy()
        except Exception:
            pass

    def mainloop(self):
        if self._owns_root:
            self.win.mainloop()
