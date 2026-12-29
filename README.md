# LivePot

把**任意直播间 / 点播视频**一键丢给 PotPlayer 播放的小工具。

粘贴链接 → 选画质 → PotPlayer 开播。常看的主播存成收藏，双击桌面图标直接看。
Windows / Python + tkinter，无云服务、无账号体系、数据全在本目录。

```
链接 ──┬─ 虎牙      → 自研签名取流 + ffmpeg 换封装 → PotPlayer 管道
       ├─ B站/斗鱼/抖音/YouTube/Twitch → streamlink → PotPlayer
       └─ B站点播/番剧/YouTube 视频    → yt-dlp 先缓存到 cache\ → PotPlayer 打开本地文件
```

---

## 功能

| 能力 | 说明 |
|---|---|
| 直播间播放 | 虎牙 / B站 / 斗鱼 / 抖音 / 快手(兜底) / YouTube / Twitch |
| 点播视频 | B站视频（含多P选集与自动连播）与番剧（`ep`/`ss` 选集连播）、YouTube 视频；支持跨平台自定义队列连播（`--queue-file` / GUI「队列连播…」）；默认「极速秒开（本地 MPEG-DASH 边播可拖，已缓存自动走本地续播）」，可选「先下载（8线程离线缓存+续播）」与「边下边播（管道）」，**进度条可随意拖动** |
| 抖音视频 | 直接粘 `www.douyin.com/video/<id>`、`?modal_id=`/`?vid=`/`/jingxuan?modal_id=` 或主页/合集链接；优先纯 HTTP 秒解（**~1.1 秒、免启浏览器、无水印 1080P/720P**），失败自动回退本机常驻 Edge 预热池，本地首包预缓冲代理可拖进度条 |
| 续播 | 记住每个视频上次看到哪（读 PotPlayer 自己的播放记录），下次同档重播自动接着看 |
| 画质选择 | 自动 / 智能（按本机带宽与硬件选档）/ 指定档（蓝光、4K、60帧…） |
| B 站大会员 | 扫码登录后自动拿到「1080P 高码率 / 60帧 / 4K / 杜比」档 |
| 收藏 | 保存主播链接、分组与首选画质，支持搜索筛选、双击一键播、生成桌面快捷方式，以及 JSON/TXT 批量导入导出（自动提链去重） |
| 播放历史 | 记录最近 30 条播放（`history.json` 自动去重并回填点播续播位置），支持双击重播与转入收藏 |
| 分享文案 & 托盘热键 | 支持整段粘贴手机 App 分享口令自动提链；纯 Win32 零依赖系统托盘（最小化到托盘）+ 全局热键 `Ctrl+Alt+P` 一键播剪贴板链接 |
| 智能画质 | 首次使用探测 CPU/内存/GPU/屏幕/带宽，写入 `env.json` 缓存 6 小时 |
| 诊断与测速 | `--diagnose` 硬件带宽脱敏报告、`--doctor` 16 项体检（含 GPU/CUDA 与 Ollama）、`--bench` 7 线路毫秒测速、`--stats` 观看与存储统计、`--clean-cache` 清理缓存 |
| 收藏开播雷达与提醒 | 一键并发检测虎牙 / B站 / 斗鱼 / 抖音开播状态与人气；可选「后台开播提醒」仅在离线→开播跃迁时弹托盘通知，支持托盘一键播刚开播主播 |
| 直播零转码录制 | 一键无损录制直播（`ffmpeg -c copy` 断电安全 `.ts` + 可选无损封装 `.mp4`，`--record`），同时开启弹幕时自动生成同名 PotPlayer 原生滚动 `.ass` |
| 实时翻译（多语→中） | 直播与点播通用：支持英/日/韩/自动检测源语 + `faster-whisper` 本地优先秒开与内存缓存/后台预热 + 四级翻译回退 + **全屏不遮挡**置顶双语字幕窗（500 条历史实时搜索与 `.srt`/`.txt` 一键导出） |
| 直播弹幕浮窗 | B站 / 抖音 / 斗鱼 / 虎牙 四平台直播通用：右侧半透明**全屏不遮挡**置顶弹幕窗，支持关键词/正则屏蔽、防刷屏节流、位置记忆、`.ass`/`.txt` 录制与 64 位点击穿透 |
| 高 DPI 与深色主题 | Windows 11 Per-Monitor DPI v2 清晰缩放 + 原生深色标题栏，支持一键实时切换深色/浅色现代主题（`Ctrl+D`） |

> 截图 / 演示 GIF 待补：`docs/screenshots/main.png`、`docs/screenshots/demo.gif`

---

## 安装

### 1. 依赖（必须）

| 组件 | 用途 | 获取 |
|---|---|---|
| **Python 3.10+** | 运行 | https://www.python.org/downloads/ |
| **PotPlayer** | 播放器 | https://potplayer.daum.net/ |
| **ffmpeg / ffprobe** | 换封装、音视频合成 | https://www.gyan.dev/ffmpeg/builds/ （essentials 即可） |

### 2. Python 包

```powershell
pip install -r requirements.txt
```

### 3. 放好外部程序

两种方式，任选：

- **自动**：把 `ffmpeg.exe` / `ffprobe.exe` 放进程序目录下的 `tools\`；PotPlayer 装在默认位置即可自动找到。
- **手动**：首次运行会弹窗让你选择 `PotPlayerMini64.exe` 和 `ffmpeg.exe`，选择结果写进 `config.json`。

---

## 使用

```powershell
# 图形界面
python LivePot.pyw

# 直接播一个直播间
python LivePot.pyw --url https://www.huya.com/660000 --quality 自动

# 播一个 B 站视频（1080P）
python LivePot.pyw --url https://www.bilibili.com/video/BV1GJ411x7h7 --quality 1080P

# 海外平台走代理
python LivePot.pyw --url https://www.twitch.tv/xxx --quality best --proxy

# 本机诊断（生成可贴 issue 的脱敏报告）
python LivePot.pyw --diagnose --out report.md

# 检查 B 站登录态 / 大会员
python LivePot.pyw --check-login

# 点播模式：stream（默认，本地 DASH 极速秒开且可拖，已缓存自动走本地续播）/ cache（8线程离线缓存+续播）/ pipe（管道兜底）
python LivePot.pyw --vod-mode stream

# 开启实时翻译（英→中）独立双语字幕窗
python LivePot.pyw --url https://live.bilibili.com/21622808 --translate
```

### B 站大会员

程序不碰账号密码，只接受**浏览器登录态**：

1. 图形界面点 **「扫码登录」**，用手机 B 站 App 扫码确认 → 自动写 `cookies.txt`；
2. 或把浏览器导出的 `cookies.txt`（Netscape 格式）放到程序目录，点「选 cookies.txt」；
3. 点「验证登录」，显示 `已登录：<昵称>（Lv5），大会员有效` 即成功；
4. 重新点「获取画质」，列表里会出现 `1080P · 60帧 · 高码率 · 8Mbps` 这类会员档。

> Chromium 系浏览器（Edge/Chrome 127+）的 cookie 有 app-bound 加密，直接读取多数会失败，推荐扫码或 `cookies.txt`。

---

## 命令行参数

| 参数 | 说明 |
|---|---|
| `--url` | 直播间或视频链接 |
| `--quality` | 画质名，默认 `best`；支持 `smart`/`智能`、`1080P`、`蓝光4M`、`原画`… |
| `--proxy` | 走 `127.0.0.1:7890`（海外平台） |
| `--diagnose [--out 文件]` | 输出本机硬件/带宽诊断报告（脱敏） |
| `--doctor [--out 文件]` | 一次性 16 项全项体检（PotPlayer / ffmpeg / 依赖 / Edge / B站登录 / GPU CUDA / Ollama / Argos / 代理 / 缓存） |
| `--bench [--out 文件]` | 并发测速虎牙 / B站 / 斗鱼 / 抖音直连、斗鱼弹幕 WSS、本地代理与海外线路毫秒延迟 |
| `--stats` | 输出收藏总数、最近播放平台分布及 `cache\` / `recordings\` 磁盘占用统计 |
| `--clean-cache` | 清理 `cache\` 下的缓存视频与字幕（保留翻译模型就绪缓存） |
| `--part N` | B 站多 P 视频或番剧选集号（从 1 开始） |
| `--auto-next` | B 站多 P 视频或番剧播完当前集后自动连播下一集（可配合 `--part-end M` 指定结束集号） |
| `--queue-file 文件` | 读取跨平台链接清单文件（支持分享口令与注释）按顺序依次连播 |
| `--check-login` | 检查 B 站登录态与大会员，退出码 0/3 |
| `--vod-mode {stream,cache,pipe}` | 点播播放方式：`stream` 本地 MPEG-DASH 极速秒开（默认，已缓存自动走本地续播，未缓存 ~2–3s 可拖起播）/ `cache` 8线程离线缓存+续播 / `pipe` 管道兜底 |
| `--record [路径]` | 零转码（`-c copy`）同步录制当前直播到 `.ts`（默认保存到 `recordings\`；配 `--record-mp4` 自动无损封 `.mp4`） |
| `--translate` | 开启实时多语译中字幕（独立置顶无边框字幕窗；支持 500 条历史搜索与导出） |
| `--danmaku` | 开启右侧置顶半透明直播弹幕浮窗（支持 B站 / 抖音 / 斗鱼 / 虎牙直播；配 `--danmaku-out` 导出 `.ass`/`.txt`） |
| `--srt-out 文件` | 导出时间轴对齐的双语 `.srt`（点播可单独离线导出，PotPlayer 同名自动挂载；配合 `--translate` 时边播边录） |
| `--subtitle-mode {bilingual,zh,en}` | 字幕显示/导出模式：`bilingual` 双语 / `zh` 仅中文 / `en` 仅英文 |
| `--translate-preset {fast,balanced,accurate}` | 翻译质量预设：`fast` 极速 / `balanced` 均衡 / `accurate` 高精度 |
| `--source-lang {en,ja,ko,auto}` | 实时翻译源语言：`en` 英语（默认）/ `ja` 日语 / `ko` 韩语 / `auto` 自动检测 |
| `--export-favs 文件` | 导出收藏列表为 JSON 备份或 TXT 链接清单 |
| `--import-favs 文件` | 从 JSON 或 TXT（含分享口令）批量导入收藏并自动去重 |
| `--force-new` | 跳过单实例检测，强制新开一个 GUI 窗口（调试用） |

---

## 点播与续播

**为什么要先缓存**：PotPlayer 从管道（stdin）读的流是"无头无尾"的，拖动进度条没有意义。LivePot 0.3.0 起，点播默认先由 yt-dlp 把音视频合并下载到 `cache\`，再让 PotPlayer 打开这个本地文件 —— 于是**进度条、暂停、快进、倍速全都正常**。

- 界面右上「点播：极速秒开（边播可拖）／先下载（离线缓存+续播）／边下边播（管道兜底）」可切换，等价于 `--vod-mode {stream,cache,pipe}`。
- 2.3.0 起：顶部新增 **「⚡ 粘贴并秒播」**（`Ctrl+Shift+V`）；默认 `stream` 模式内置视频首 1MB / 音频首 256KB 内存预缓冲与已有 PotPlayer 窗口复用秒切（`~1.6s` 切播保持全屏），已存在完整缓存时 `<1ms` 自动走本地续播；抖音视频纯 HTTP 秒解 `~1.1s`、B 站官方接口单次 `~0.22s` 出全部分 P、环境探测后台无阻塞刷新。
- 缓存文件名 = `平台_画质_哈希.mp4`，同一链接+画质重复播放会复用同一个文件。
- 续播不需要额外设置：PotPlayer 自己会记住每个文件播放到哪（`RememberPosition=1`，记录在 PotPlayer 目录的 `PotPlayerMini64.ini` 的 `[RememberFiles]`）。LivePot 每次播放前后都会读到并打印「上次看到 2:10」「看到 2:38，已记录」。
- 注意：**要用播放器的正常关闭**（点 × 或退出）。强杀进程 / 直接关机，PotPlayer 来不及写回位置。
- 缓存会占磁盘，想清理直接删 `cache\` 目录即可；删了之后续播记录里的缓存文件路径就失效了。

---

## 实时翻译（英→中）与零改码接入 Ollama

- 勾选主界面 **「实时翻译（英→中）」** 或命令行追加 `--translate` 即可在直播与点播时弹出独立置顶双语字幕窗。
- 翻译后端按 **四级自动回退**：`ollama`（本地）→ `http`（OpenAI 兼容 API）→ `argos`（离线免配置兜底）→ `none`（仅英文字幕）。
- **零改码接入 Ollama**：默认无需安装 Ollama（直接由离线 `argos` 兜底出中文）；若后续在本机装好 Ollama 并拉取模型（如 `ollama pull qwen2.5:7b-instruct`），**无需修改任何代码**，打开界面 **「翻译设置…」** 确认 `Ollama 地址`（默认 `http://127.0.0.1:11434`）与模型名后点 **「测试后端」** 即可自动命中。
- **稳定性守卫（0.5.1+）**：取画质与点播下载均内置 45 秒看门狗；翻译器初始化受 20 秒总超时保护且本地 `cache/argos_ready.json` 就绪后不再联网；重复打开窗口会自动检测并提示关闭旧进程。
- **Phase 2 进阶能力（0.6.0+）**：点播支持一键导出/缓存自动生成同名双语 `.srt`（UTF-8-SIG，PotPlayer 拖动进度条 100% 同步）；内置 `fast/balanced/accurate` 三档质量预设与可自定义电竞/科技术语表；字幕窗自动记忆位置/字号/模式，支持双语/仅中/仅英切换、复制最近一句与回看最近 50 条历史。

---

## 目录结构

```
LivePot.pyw          薄入口垫片（GUI + CLI + 冻结版自调度，100% 兼容历史调用）
LiveToPotPlayer.pyw  0.1.x 兼容入口（老快捷方式仍可用）
livepot\             核心功能包（12 个子模块：config/router/env/quality/netproxy/positions/players/asr/cli/gui/theme）
huya.py              虎牙签名取流（算法移植自 streamlink，BSD-2-Clause）
douyin.py            抖音视频解析（常驻预热 Edge 池 + 主页最新一条解析）
live_radar.py        收藏主播并发开播雷达、后台开播监控提醒、B站多P/番剧选集与中文档位映射
danmaku.py           B站 / 抖音 / 斗鱼 / 虎牙 直播弹幕采集、过滤节流、滚动 ASS 录制与右侧弹幕浮窗
recorder.py          直播零转码(-c copy) .ts 录制与无损 .mp4 封装引擎
asr_engine.py        多语语音转写与四级译中引擎（faster-whisper + Ollama/API/Argos + GPU/Ollama 探测）
caption_window.py    独立置顶双语字幕窗（拖动/改字号/穿透/模式切换/500条历史搜索与导出）
win_tray.py          纯 Win32 系统托盘、Ctrl+Alt+P 全局热键与分享文案提链（零外部依赖）
bili_login.py        B 站扫码登录，写 cookies.txt
env_probe.py         独立硬件/网络探测脚本
build\build_exe.ps1  Windows 绿色便携包打包脚本（支持全功能版与 -Lite 轻量版 zip，可选 -OneFile）
使用说明.md           中文使用手册
验收报告.md           各版本实测记录
config.json          本机路径与 Cookie 配置（不入库）
favorites.json       收藏列表（不入库）
history.json         最近 30 条播放历史（不入库）
run.log              运行日志（自动脱敏，不入库）
cache\               点播缓存文件（不入库，可随时删）
recordings\          直播无损录制文件与同名 .ass 弹幕（不入库）
.github\             Issue 模板、CI 自动测试与双版 Release 工作流
tests\               47 项零网络离线自动化测试套件（python -m unittest discover -s tests -v）
```

### 构建 Windows 绿色便携版（1.0.0+ / 1.1.0 轻量版）

```powershell
# 全功能离线便携版（含实时英译中 ASR 与抖音 Playwright 解析，约 190 MB）
powershell -ExecutionPolicy Bypass -File build\build_exe.ps1 -Zip

# 轻量绿色便携版（不含本地 AI 翻译与 Playwright，约 50 MB，保留全平台播放 + B站/斗鱼弹幕 + 托盘热键 + 开播雷达）
powershell -ExecutionPolicy Bypass -File build\build_exe.ps1 -Lite -Zip
```

产物位于 `build\dist\LivePot-portable-win64.zip` 与 `build\dist\LivePot-lite-win64.zip`（均采用默认 `--onedir` 1 秒内启动、零临时解压；如需单文件 exe 可追加 `-OneFile`）。把 `ffmpeg.exe` 放进同级 `tools\` 目录即可零配置使用。

---

## 隐私

- `cookies.txt` 等同账号登录态，**只存在本机**，已在 `.gitignore` 中屏蔽。
- `run.log` 写入前会**脱敏**：直链的签名参数（`wsSecret`、`anti_code` 等）与 cookie 值统一替换为 `<redacted>`。
- 诊断报告不含 Cookie 原文与可播放地址，可安全贴到 issue。
- 程序不联网上报任何数据；除播放请求外只访问平台接口。

---

## 许可证

MIT（见 `LICENSE`）。第三方组件与算法来源见 `LICENSE` 末尾「第三方组件与算法来源」：
`huya.py` 的签名算法移植自 [streamlink](https://github.com/streamlink/streamlink)（BSD-2-Clause）。
ffmpeg / PotPlayer 不由本项目分发。

---

## 免责声明

本工具仅用于**个人观看**，不提供任何内容源，也不绕过平台的付费与版权限制。
请遵守各平台服务条款与当地法律；因使用本工具产生的任何后果由使用者自行承担。
