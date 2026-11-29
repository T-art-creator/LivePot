# -*- coding: utf-8 -*-
"""兼容入口：老桌面快捷方式仍指向本文件，转发到 LivePot.pyw。

保留原因：0.x 版本生成的桌面快捷方式 TargetPath 写的是本文件名，
重命名主程序后旧快捷方式不能失效。
"""
import os
import runpy

_MAIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "LivePot.pyw")
runpy.run_path(_MAIN, run_name="__main__")
