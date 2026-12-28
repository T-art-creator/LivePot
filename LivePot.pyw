# -*- coding: utf-8 -*-
"""LivePot — 把任意直播间 / 点播视频交给 PotPlayer 播放（窗口 + 命令行双模式）。

用法：
  双击 / 无参数        -> 打开图形窗口
  python LivePot.pyw --url <链接> --quality <画质名> [--proxy]
  python LivePot.pyw --diagnose [--out report.md]
  python LivePot.pyw --doctor

本文件为向后兼容的薄入口垫片，所有核心逻辑拆分于 livepot/ 包中，
并通过 _LivePotFacade 动态同步模块属性与全局状态（100% 兼容历史调用与单测）。
"""
import os
import sys
import types
from pathlib import Path


def _dispatch_frozen_module_cli():
    """在 PyInstaller 冻结版中拦截 `[sys.executable, [-u], -m, streamlink|yt_dlp, ...]` 自调度，
    让既有子进程调用无需改动即可直接复用随包内置的 streamlink 与 yt-dlp。"""
    args = sys.argv[1:]
    if args and args[0] == "-u":
        args = args[1:]
    if len(args) >= 2 and args[0] == "-m" and args[1] in ("streamlink", "yt_dlp"):
        mod_name = args[1]
        for attr in ("stdout", "stderr"):
            st = getattr(sys, attr, None)
            if st is None:
                setattr(sys, attr, open(os.devnull, "w", encoding="utf-8"))
            else:
                try:
                    st.reconfigure(encoding="utf-8", errors="replace")
                except Exception:
                    pass
        sys.argv = [mod_name] + args[2:]
        if mod_name == "streamlink":
            from streamlink_cli.main import main as _sl_main
            raise SystemExit(_sl_main())
        import yt_dlp
        raise SystemExit(yt_dlp.main())


if __name__ == "__main__":
    _dispatch_frozen_module_cli()

_ROOT = str(
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import livepot
from livepot import (
    asr,
    cli,
    config,
    env,
    gui,
    netproxy,
    players,
    positions,
    quality,
    router,
)

_SUBMODULES = (config, quality, players, positions, env, router, netproxy, asr, gui, cli, livepot)


class _LivePotFacade(types.ModuleType):
    """动态代理读写 livepot 子模块属性，保持全局配置与测试 monkeypatch 实时同步。"""

    def __getattribute__(self, name):
        if not name.startswith("__") and name != "_SUBMODULES":
            for mod in object.__getattribute__(self, "_SUBMODULES"):
                if name in mod.__dict__:
                    return mod.__dict__[name]
        return super().__getattribute__(name)

    def __getattr__(self, name):
        for mod in _SUBMODULES:
            if name in mod.__dict__:
                return mod.__dict__[name]
        raise AttributeError(f"module {self.__name__!r} has no attribute {name!r}")

    def __setattr__(self, name, value):
        if not name.startswith("__"):
            for mod in _SUBMODULES:
                if name in mod.__dict__:
                    setattr(mod, name, value)
        super().__setattr__(name, value)

    def __dir__(self):
        names = set(super().__dir__())
        for mod in _SUBMODULES:
            names.update(mod.__dict__.keys())
        return sorted(names)


_self_mod = sys.modules.get(__name__)
if _self_mod is not None:
    _self_mod.__class__ = _LivePotFacade


if __name__ == "__main__":
    # 命令行带参数走 CLI；双击（无参数）走 GUI
    if len(sys.argv) > 1:
        cli.cli_main()
    else:
        gui.run_gui()
