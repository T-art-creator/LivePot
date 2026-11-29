# Changelog

本项目遵循 [Semantic Versioning](https://semver.org/lang/zh-CN/)。

## [0.2.0] — 2026-11-29

### 新增
- **扫码登录 B 站**：图形界面「扫码登录」按钮 / `bili_login.py`，手机扫码即可写入 `cookies.txt`，不再需要手动导出。
- **B 站大会员档位**：选流改为按码率排序（`-S tbr`）并保留 HEVC，登录后可拿到 1080P 高码率 / 60 帧 / 4K / 杜比档；画质列表显示码率、帧率与会员标记。
- **点播视频**：B 站视频与番剧、YouTube 视频，`yt-dlp` 取流 + `ffmpeg` 音视频合成后管道给 PotPlayer。
- **智能画质**：探测 CPU/内存/GPU/屏幕/带宽（`env.json` 缓存 6 小时），按硬件与网络自动选档。
- **诊断报告**：`--diagnose --out report.md`，输出脱敏报告，可直接贴 issue。
- **首次运行向导**：找不到 PotPlayer / ffmpeg 时引导选择路径并写入 `config.json`。

### 变更
- 主程序更名为 **LivePot**（`LivePot.pyw`），窗口标题同步；旧文件名保留为兼容入口。
- 移除全部硬编码个人路径，改为 `config.json` → `tools/` → `PATH` → 常见安装位置四级探测。

### 修复
- 日志重复打印；画质标签在低码率档显示为 `0M`。
- 命令行播放后进程立即退出导致后台 ffmpeg 管道被杀（改为阻塞至播放结束）。
- 抖音 `www.douyin.com/follow/live/...` 链接无法解析（归一化为 `live.douyin.com/<web_rid>`）。
- 智能画质在虎牙选中 HDR 档导致取流失败（排除 HDR 并支持逐档降级重试）。

### 安全
- `run.log` 写入前脱敏：签名直链参数与 cookie 值替换为 `<redacted>`。
- 新增 `.gitignore`，屏蔽 `cookies.txt`、`config.json`、`run.log` 等隐私文件。

## [0.1.0] — 2026-11-27

### 新增
- 直播间播放：虎牙签名取流 + ffmpeg 换封装管道；其他平台走 streamlink；yt-dlp 直链兜底。
- 画质列表、收藏、一键播、桌面快捷方式生成。
- 命令行模式与 `--diagnose`。
