# Contributing to LivePot

感谢你对 **LivePot** 的兴趣！欢迎通过 Issue、PR、平台适配或文档改进参与共建。

## 架构导览

| 模块 | 职责 |
|---|---|
| `LivePot.pyw` | 薄入口垫片（GUI + CLI + PyInstaller 冻结版 `-m streamlink`/`-m yt_dlp` 自调度） |
| `livepot/config.py` | 路径自动探测、`config.json` 读写、可选依赖探测与日志脱敏 |
| `livepot/router.py` | 平台识别、分享口令/残缺链接/追踪参数归一化、点播判定与代理路由 |
| `livepot/quality.py` | B 站直连极速解析（排除 AV1）、进程内 `streamlink`、Cookie 解析与智能选档 |
| `livepot/netproxy.py` | 本地 `127.0.0.1` 流代理（`TCP_NODELAY` + 首包 1MB 内存预缓冲 + MPEG-DASH `.mpd`） |
| `livepot/players.py` | 四条播放路线、8 线程 Range 缓存、已有 PotPlayer 窗口复用秒切与 `/new` 管道隔离 |
| `livepot/env.py` | Stale-While-Revalidate 硬件/带宽探测、`--doctor` 16 项体检与 `--bench` 测速 |
| `livepot/theme.py` | Windows Per-Monitor DPI v2 与深色/浅色现代主题引擎 |
| `potplayer_tuner.py` | PotPlayer INI（UTF-16LE BOM 安全）与 LAV Filters 注册表体检、调优与一键还原 |
| `douyin.py` | 抖音纯 HTTP 1.1s 极速直解 + 常驻无头 Edge 池兜底 |
| `asr_engine.py` / `caption_window.py` | 多语实时语音转写、四级翻译回退、双语 `.srt` 导出与全屏常显双语字幕窗 |
| `danmaku.py` / `recorder.py` / `live_radar.py` / `win_tray.py` | 四平台弹幕与滚动 `.ass` 录制、`-c copy` 无损录像、开播监控与纯 Win32 托盘热键 |

## 六条工程不变量（PR 必守）

1. **零转码底线**：涉及 `ffmpeg` 的管道、封装与录制一律使用 `-c copy`，禁止引入软件重编码。
2. **严格排除 AV1**：B 站/点播选流与 DASH 匹配必须排除 `av01`，防止旧设备/管道花屏或兼容失败。
3. **默认可拖动点播**：默认点播路线必须可拖动进度条（`stream` 本地 DASH + 缓存优先续播；`cache` 离线缓存；`pipe` 仅作兜底）。
4. **续播兼容**：续播基于 PotPlayer 原生 `[RememberFiles]`，不破坏 `PotPlayerMini64.ini` 编码与个人段落。
5. **严格代理边界**：国内平台直连与 `127.0.0.1` 本地代理/Ollama 请求必须走 `_NO_PROXY_OPENER` 绕开系统代理，仅海外平台在用户勾选代理时走代理。
6. **隐私零入库**：严禁提交 `config.json`、`cookies.txt`、`favorites.json`、`history.json`、`run.log`、`cache/`、`recordings/` 或任何个人 Token/截图隐私。

## 本地验证流程

提交 PR 前请确认以下命令全部通过（零网络依赖，约 4 秒）：

```powershell
# 1. 全模块语法检查
python -X utf8 -m py_compile LivePot.pyw LiveToPotPlayer.pyw huya.py douyin.py bili_login.py env_probe.py asr_engine.py caption_window.py win_tray.py live_radar.py danmaku.py recorder.py potplayer_tuner.py tests/test_livepot.py livepot/*.py

# 2. 离线自动化单元测试（含 livepot/gui.py Python 3 异常闭包静态 AST 守卫）
python -X utf8 -m unittest discover -s tests -v

# 3. CLI 冒烟检查
python -X utf8 LivePot.pyw --help
```

## 开发规范

- GUI 后台线程向主线程 `root.after(0, ...)` 传递 `except Exception as exc:` 的错误信息时，**必须通过默认参数绑定值**（如 `err = str(exc); root.after(0, lambda m=err: ...)`），否则会触发 `NameError` 并被单元测试中的 AST 守卫拦截。
- 新增面向用户的功能时，请在 `tests/test_livepot.py` 中补充对应零网络单元测试，并同步更新 `CHANGELOG.md`。
