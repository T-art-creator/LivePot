# Changelog

本项目遵循 [Semantic Versioning](https://semver.org/lang/zh-CN/)。

## [0.5.1] — 2026-12-12

### 修复
- **翻译器初始化挂起修复（P0）**：`Translator` 新增 **20 秒初始化总超时**（超时自动降级至下一级/仅英文并写日志）、初始化过程实时推送 `on_status` 进度文案；引入 `cache/argos_ready.json` 本地就绪缓存并改用 `ctranslate2 + sentencepiece` 零联网直载已装模型，冷/热初始化耗时从 `8.92s`（未装包时 >2 分钟）降至 **`0.85~1.05s`**，同时避免拉起 `torch/stanza/spacy` 省下数百 MB 内存。
- **`CaptionController.stop()` / `AudioTap.stop()` 硬超时兜底**：`stop()` 全程受全局时间预算约束，先终止 `ffmpeg` 解锁读线程再按剩余预算回收工作线程，实测停机耗时 **`16.0 ms`**，杜绝关闭拖死或僵尸子进程。
- **streamlink 非零退出码可见提示**：`_play_streamlink` 统一捕获 `stdout/stderr` 尾部并在非零退出时经 `on_error` 弹出 GUI 警告，不再静默失败。

### 新增
- **45 秒双看门狗**：新增 `list_qualities_with_timeout(..., timeout=45.0)` 防止取画质无限转圈；`_download_vod()` 新增 45 秒无进度输出看门狗，卡死自动中止并回退/提示。
- **单实例与旧进程守卫**：GUI 启动时通过 `cache/livepot_gui.pid` 与 `Win32_Process` 检测残留旧窗口（如旧版 `pythonw.exe`），弹窗询问是否一键关闭旧进程并继续启动当前版本。
- **「翻译设置…」后端自检 UI**：新增「当前生效后端：…」实时状态行与「测试后端」按钮（一键试译并展示耗时与译文），并明确零改码接入 Ollama 说明。

## [0.5.0] — 2026-12-12

### 新增
- **实时翻译（英→中，Phase 1）**：直播与点播通用（B站 / 抖音 / 虎牙 / YouTube / Twitch 等），不改动既有四条播放路线，以独立第二路 `ffmpeg -vn -ac 1 -ar 16000 -f s16le pipe:1` 拉取音频，经能量 VAD 分句（静音 400ms 断句、最短 0.6s、最长 12s 强制切）→ `faster-whisper`（`language="en"`，默认 `small.en`，`device="auto"` 并在 CUDA 不可用/缺库时单行警告自动回退 `cpu/int8`）→ 四级翻译后端回退 → 独立置顶无边框字幕窗上屏。
- **四级翻译后端回退**：`ollama`（本地 `127.0.0.1:11434`，绕过系统代理）→ `http`（OpenAI 兼容 API，失败重试 2 次）→ `argos`（`argostranslate` 离线英→中，内置镜像索引拉取与本地分句器，完全脱离外网分句依赖）→ `none`（仅英文字幕），日志明确打印 `翻译后端：<实际档位>`。
- **独立双语字幕窗（`caption_window.py`）**：`overrideredirect(True)` + `-topmost` + 半透明黑底，上排英文小字灰、下排中文大字白，支持拖动、滚轮/按钮调字号、透明度设置与 Windows 点击穿透（`WS_EX_TRANSPARENT`）。
- **GUI 与 CLI 入口**：主界面新增勾选框「实时翻译（英→中）」、按钮「翻译设置…」与「停止字幕」，配置保存在 `config.json` 的 `translate` 块（默认 `enabled=false`）；CLI 新增 `--translate`。
- **媒体地址共享接口**：`LivePot.pyw` 新增带锁模块级 `_LAST_MEDIA_INFO` 与 `get_last_media()`，保留 `play()` 返回 `route` 字符串不变；抖音翻译复用 `_proxied()` 本地代理，虎牙翻译前重新 `resolve_url()` 避免签名过期。

### 变更
- `requirements.txt` 追加可选依赖 `faster-whisper>=1.0.0`、`numpy`、`argostranslate`（缺失时不阻断主播放，仅在日志/状态栏提示安装命令）。

## [0.4.1] — 2026-12-12

### 修复
- **抖音视频链接识别加固**：`is_vod()` 对抖音只要链接里出现 `modal_id=<数字>` 就按视频处理，不再依赖 `/video/` 路径，避免残缺串（如 `HQ4kd?from_tab_name=main&modal_id=…`）被误判成直播塞给 streamlink。
- **取画质日志更可查**：`list_qualities()` 开头固定打印 `取画质：<归一化后的地址>`，一眼能看出程序实际拿到的是什么链接。

### 变更
- **抖音视频等待提示**：点击「获取画质」后状态栏显示「正在获取画质…（首次要用浏览器打开页面，约 10~15 秒）」，不再让人以为卡死。

### 已知问题说明
- 若日志里只有「工具启动」和「streamlink 取画质」、没有「取画质：」这一行，说明窗口里跑的是改动前的旧进程，关掉全部 `pythonw.exe` 后重开即可。

## [0.4.0] — 2026-12-08

### 新增
- **抖音视频（点播）支持**：`douyin.py` 用 Playwright 驱动本机已装的 Edge / Chrome 打开视频页，拿到 `aweme/v1/web/aweme/detail` 的完整档位表 —— **不需要登录、不需要 cookie**（yt-dlp 那条路会直接报 `Fresh cookies (not necessarily logged in) are needed`）。
- **本地流代理（可拖进度条、不用等下载）**：直链需要 `User-Agent`/`Referer` 才能拉，而 PotPlayer 命令行传不了请求头；工具在 `127.0.0.1` 起一个支持 `Range` 的小代理，把直链包成 `http://127.0.0.1:<port>/p?u=…` 交给 PotPlayer，拖进度条时由 PotPlayer 发 `Range`、代理原样转发（实测 `206` + `Content-Range: bytes 0-1023/3060286755`）。
- **抖音画质档**：按分辨率去重显示（`1080P · 2.5Mbps` / `720P · 1.8Mbps` / `540P …`），智能画质也走同一份档位表。

### 变更
- `requirements.txt` 增加 `playwright>=1.40.0`（**不需要** `playwright install`，直接复用本机浏览器）。
- `normalize_url` 支持用户只复制到链接后半截的情况（`HQ4kd?…&modal_id=7716164623619181878` → `https://www.douyin.com/video/7716164623619181878`）。

### 修复
- 抖音视频地址以前会被当成直播交给 streamlink，报 `No playable streams found` 并卡在「正在获取画质…」。
- 本地代理的上游请求绕开系统代理（`ProxyHandler({})`），避免 FlClash 之类的 TUN/系统代理把 `127.0.0.1` 的请求也转发出去导致卡死。

## [0.3.0] — 2026-11-29

### 新增
- **点播缓存模式（默认）**：点播视频先用 `yt-dlp` 下载合并到 `cache\`，再用 PotPlayer 打开本地文件 —— **进度条可随意拖动、可暂停、可快进**。日志显示下载百分比。
- **续播**：接入 PotPlayer 自带的「记住播放位置」（读取/显示 `PotPlayerMini64.ini` 的 `[RememberFiles]` 段），同一视频重开自动接着播。
- **点播模式切换**：界面「点播：先下载（可拖进度条） / 边下边播（省时间）」，或命令行 `--vod-mode cache|pipe`。
- `.github/ISSUE_TEMPLATE/`：Bug 报告、功能请求模板与 config；`README.en.md` 英文说明。

### 变更
- 点播默认不再走管道（管道是顺序流，物理上不能回拖）。

### 修复
- `yt-dlp --print` 会隐含 `--simulate`，导致「缓存」模式下 RC=0 却没有文件（去掉 `--print`，改用 `_ytdlp_info` 的元信息）。
- 直播间没开播时报错更直白：`no playable streams` → 「主播未开播 / 已下播 / 房间号变了，请先在浏览器确认显示直播中」；取画质超时上限 60s → 90s 并给出超时说明。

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
