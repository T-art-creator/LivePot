<div align="center">

# LivePot

**把任意直播间与点播视频，一键送进调优到极致的 PotPlayer。**

*虎牙 · B站 · 斗鱼 · 抖音 · YouTube · Twitch · 万能第三方网页嗅探 · PotPlayer / mpv 双引擎 · 全屏悬浮控制条 · Chrome/Edge 扩展 2.0 · 一键装 ffmpeg & SHA-256 自更新 · 零转码无损录制 · 四平台弹幕 · 双语翻译*

[![Version](https://img.shields.io/badge/version-v3.4.1-2563EB?style=flat-square)](CHANGELOG.md)
[![CI](https://github.com/T-art-creator/LivePot/actions/workflows/ci.yml/badge.svg)](https://github.com/T-art-creator/LivePot/actions/workflows/ci.yml)
[![Release](https://github.com/T-art-creator/LivePot/actions/workflows/release.yml/badge.svg)](https://github.com/T-art-creator/LivePot/releases)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-0078D6?style=flat-square&logo=windows)](README.md)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)](requirements.txt)
[![Tests](https://img.shields.io/badge/unit%20tests-67%20passed-16A34A?style=flat-square)](tests/test_livepot.py)
[![License](https://img.shields.io/badge/license-MIT-64748B?style=flat-square)](LICENSE)

[**中文**](README.md) · [**English**](README.en.md) · [**使用手册**](使用说明.md) · [**更新日志**](CHANGELOG.md) · [**参与贡献**](CONTRIBUTING.md)

</div>

---

## 为什么做 LivePot？

2027-01-01 本地优化：音量修复、RTX GPU 识别加速、翻译并行与电竞术语修正，见[实测与使用说明](docs/音量与实时翻译优化.md)；尚未发布新版本。

网页看直播和视频往往伴随着**浏览器高 CPU/内存占用、广告与弹窗干扰、强制降码率、切全屏掉帧、没有硬件超分（RTX VSR / madVR）**。
**LivePot** 把各平台的「取流、画质选择、Cookie 登录、弹幕、实时字幕翻译、无损录制、PotPlayer 硬件加速调优」融进一个纯本地 Windows 桌面工具——无云服务、无账号体系、数据与 Cookie 100% 留在你本机。

| 对比维度 | 浏览器网页观看 | 纯命令行 `streamlink`/`yt-dlp` | **LivePot v3.4.1** |
|---|---|---|---|
| **粘贴到出画速度** | 加载整页脚本/广告 3~8s | 每次手敲命令与参数 | **⚡ 扩展 `Alt+Shift+P` /「粘贴并秒播」**（B站 `0.2s`、抖音纯 HTTP `1.1s`、复用窗口 `1.5s` 秒切） |
| **画质与硬件渲染** | 受限于浏览器软解/降码率 | 需自行配 PotPlayer/LAV/madVR | **一键开启 LAV D3D11 硬解 + 800ms 探流**，原生支持 4K/60帧/HDR/madVR/RTX VSR |
| **全屏控制体验** | 网页广告弹窗干扰 | 切画质/录制需切回终端 | **全屏边缘自动隐藏悬浮控制条**（不切屏直接开关翻译/弹幕/录制/一键换台） |
| **外语直播/生肉视频** | 无实时字幕 | 无 | **多语→中双语置顶浮窗**（8线程速译、全屏常显、500条检索、一键导 `.srt`） |
| **弹幕与无损录播** | 网页卡顿、无原生录制 | 需另搭脚本 | **四平台弹幕浮窗 + `-c copy` 零转码 `.ts/.mp4` + 同名滚动 `.ass` + 开播自动录制** |
| **小众网页 & 分屏** | 无第三方统一收口 | 不知名小站直接报错 | **三层万能网页视频嗅探 + `/hls` 防盗链反代**、抖音免 Cookie 秒开、一键左右 50% 双屏同看 |

---

## 界面预览

<p align="center">
  <img src="docs/screenshots/main_dark.png" alt="LivePot v3.3.0 深色主题主界面" width="92%">
</p>

<details>
<summary><b>点击展开更多截图：全屏三联浮窗（顶部悬浮条 + 字幕 + 弹幕）/ PotPlayer 调优中心 / 浅色主题</b></summary>

#### 1. 全屏 PotPlayer 三联实景浮窗（顶部自动隐藏悬浮控制条 + 底部双语实时翻译 + 右侧四平台实时弹幕）
<p align="center">
  <img src="docs/screenshots/overlays_demo.png" alt="全屏悬浮控制条、双语字幕与实时弹幕浮窗" width="92%">
</p>

#### 2. PotPlayer 画质、硬解与低延迟调优中心（0~100 体检评分 + 自动永久备份 + 一键还原）
<p align="center">
  <img src="docs/screenshots/tuner_dark.png" alt="PotPlayer 调优中心" width="84%">
</p>

#### 3. 浅色高 DPI 主题（`Ctrl+D` 一键无重启切换）
<p align="center">
  <img src="docs/screenshots/main_light.png" alt="LivePot 浅色主题主界面" width="92%">
</p>

</details>

---

## 系统架构

```mermaid
flowchart LR
    U["Chrome/Edge 扩展 2.0 (Alt+Shift+P)<br/>粘贴口令 / 全局热键 Ctrl+Alt+P"] --> R["智能路由与回环唤起桥<br/>router.py + bridge.py (127.0.0.1:17866)"]
    R -->|"虎牙直播"| H["自研签名取流<br/>huya.py + 低延迟 -c copy 管道"]
    R -->|"B站/斗鱼/抖音/Twitch 直播"| SL["进程内 Streamlink<br/>HLS 边缘低延迟"]
    R -->|"B站/YouTube 点播"| QD["B站直连 0.2s / yt-dlp<br/>排除 AV1 · 内嵌多P"]
    R -->|"抖音视频/主页"| DY["纯 HTTP 1.1s 秒解<br/>失败回退常驻 Edge 池"]
    R -->|"不知名第三方网页"| SN["三层万能网页视频嗅探<br/>web_sniffer.py (直链→HTTP/iframe→无头Edge)"]
    QD -->|"极速秒开 stream"| NP["本地代理 127.0.0.1<br/>MPEG-DASH .mpd · /hls 防盗链重写 · 首包 1MB 预缓冲"]
    DY --> NP
    SN --> NP
    QD -->|"离线缓存 cache"| DL["8 线程 Range 下载<br/>-c copy 无损封装 + 续播"]
    H --> POT["PotPlayer 2026<br/>复用窗口 1.5s 秒切 · LAV D3D11 硬解 · 左右 50% 分屏"]
    SL --> POT
    NP --> POT
    DL --> POT
    POT -.-> HUD["全屏自动隐藏悬浮控制条<br/>hud_bar.py · 不切屏换台/翻译/弹幕/录制"]
    POT -.-> CAP["双语实时翻译浮窗<br/>Whisper 8线程 + Ollama/API/Argos · 全屏 250ms 置顶"]
    POT -.-> DM["四平台直播弹幕浮窗<br/>屏蔽/节流/点击穿透 + 滚动 .ass 录制"]
    POT -.-> REC["零转码无损录制<br/>ffmpeg -c copy .ts / .mp4 · 开播自动录制"]
```

---

## 核心功能一览

| 模块 | 核心能力 |
|---|---|
| **⚡ 极速起播与秒切** | 顶部 **「⚡ 粘贴并秒播」**（`Ctrl+Shift+V`）一步直出；`Ctrl+V` 自动清洗分享口令与 B站追踪参数并后台预热；已有 PotPlayer 窗口自动复用 **`~1.5s`** 秒切保持全屏；本地代理内置 **1MB 首包内存预缓冲 + `TCP_NODELAY`** |
| **🎛 PotPlayer 一键调优** | 内置 `potplayer_tuner.py`（GUI「🎛 播放器调优」/ CLI `--tune-pot`）：体检评分（0~100）、一键开启 **LAV D3D11 GPU 硬解**、把过高的网络分析超时（10s→500~800ms）压到极致、自动锁定无边框全屏兼容字幕/弹幕，**首次自动永久备份原版 INI 与注册表，随时一键还原** |
| **📺 全平台 + 万能第三方网页嗅探** | 直播：虎牙 / B站 / 斗鱼 / 抖音 / 快手 / YouTube / Twitch；点播：B站（多P/番剧/大会员4K）、抖音（纯 HTTP **~1.1s** 无水印）、YouTube；**任意不知名第三方网页与 `.m3u8`/`.mp4`/`.flv` 直链**：三层万能嗅探（直链→纯 HTTP/iframe→无头 Edge 抓流）+ 本地 `/hls` 防盗链重写代理直接进 PotPlayer！ |
| **🎬 点播三模式 + 续播 & 章节直跳** | 默认 `stream`（本地 MPEG-DASH `.mpd` 极速秒开且可拖进度条；若本地已有缓存 `<1ms` 自动走本地文件并启用续播）；自动解析 B站/YouTube 视频章节并支持选章节 / `--seek` / `--chapter` 直达；可选 `cache`（8线程离线缓存 + 自动导 `.srt`）与 `pipe` 兜底 |
| **🚀 零门槛安装、自更新与双引擎** | 首次缺 `ffmpeg` 支持 **一键从官方源自动下载校验安装到 `tools\`**（`--install-ffmpeg`）；「检查更新」支持 **SHA-256 严格校验原地自动升级**（`--self-update`，完整保留配置/Cookie/收藏/录制）；原生支持 **PotPlayer / `mpv` 双播放器后端**切换（`--player mpv`）并附带 Scoop / Winget 包管理器清单（`packaging/`） |
| **🌐 多语实时翻译字幕** | 支持英 / 日 / 韩 / 自动源语；启动前 `<5ms` 探测 CUDA 12 缺库防崩、优先离线直载本地 Whisper 模型（CPU 自动 8 线程提速 ~32%）+ 内存缓存与后台预热（热启 **`0.0ms`**）+ 四级翻译回退（Ollama→API→Argos离线→仅英文）；500 条历史搜索与 `.srt`/`.txt` 一键导出 |
| **💬 四平台弹幕与自动无损录播** | B站 / 抖音 / 斗鱼（零依赖 WSS）/ 虎牙 直播弹幕右侧浮窗（屏蔽/防刷屏/点击穿透/全屏 250ms 置顶）；一键 `ffmpeg -c copy` 零转码录制 `.ts`/`.mp4` + 同名滚动 `.ass`，支持收藏主播 **「开播自动无损录制」** |
| **浏览器扩展 2.0 & 分屏同看** | 附带 Chrome/Edge Manifest V3 扩展 2.0（`browser-extension/`，便携包内已自带，主界面「🧩 浏览器扩展」一键引导安装）：支持 **`Alt+Shift+P` 快捷键直投**、右键视频/链接秒播、弹窗内 **「🔍 嗅探本页流」**、**两步左右分屏** 与 **远程一键录制**；内置「📺 分屏」（`--split URL1 URL2`）一键双开自动左右 50% 贴边对齐 |
| **🕹️ 全屏智能悬浮控制条 & 带字幕截屏** | 全新 `hud_bar.py`：播放时自动收起为屏幕正上方仅 `6px` 极细半透明把手，鼠标移至顶部边缘自动展开——在全屏下**不用 Alt+Tab** 即可开关翻译/弹幕/录制、点 **「📸 截图」**（或 `Ctrl+Shift+S`）保存高清截图+双语笔记并自动复制进剪贴板直接贴微信/QQ、或展开 **「📺 换台」** 秒切频道 |
| **🖥️ 现代桌面体验与工具链** | Windows 11 Per-Monitor DPI v2 + 原生深色标题栏 + 深色/浅色一键瞬切（`Ctrl+D`）；系统托盘 + 全局热键 `Ctrl+Alt+P`；收藏开播雷达与后台上线弹窗提醒；`--doctor`（16项体检）、`--bench`（7线路测速）、`--stats` 统计、`--check-update` 双源检查更新 |

---

## 1 分钟快速开始

### 方式 A：绿色便携版（推荐，免装 Python，1 秒启动）

下载 [Releases](../../releases) 中任意版本解压，双击 `LivePot.exe` 即可——首次若本机未装 `ffmpeg`，弹窗点一下 **「是」即可自动从官方源下载并校验安装到 `tools\`**（便携包内已附带 `browser-extension/`，且所有包均附 `SHA256SUMS.txt` 供校验）：
- **`LivePot-portable-win64.zip`（约 181 MB）**：全功能离线版（含本地 Whisper 实时翻译与 Playwright 兜底）。
- **`LivePot-lite-win64.zip`（约 50 MB）**：轻量极速版（不含本地 AI 与 Playwright，保留全平台播放、纯 HTTP 第三方网页嗅探、全屏悬浮控制条、PotPlayer/mpv 双引擎、一键装 ffmpeg、无损录制、B站/斗鱼弹幕、开播雷达与托盘热键）。
- **`LivePot-browser-extension.zip`**：独立 Chrome / Edge Manifest V3 扩展包（加载解压缩即用）。

### 方式 B：Scoop / Winget 包管理器安装（极客推荐）

本仓库 [packaging/](packaging/) 已内置标准 Scoop 清单（带 `autoupdate` 与 `SHA256SUMS.txt` 自动校验）与 Winget Manifest v1.6 模板：

```powershell
# 使用 Scoop 直接通过本仓库清单安装（全功能版 / 轻量版任选）
scoop install https://raw.githubusercontent.com/T-art-creator/LivePot/main/packaging/scoop/livepot.json
scoop install https://raw.githubusercontent.com/T-art-creator/LivePot/main/packaging/scoop/livepot-lite.json
```

### 方式 C：源码运行

1. 准备 **Python 3.10+**、[PotPlayer](https://potplayer.daum.net/)、[ffmpeg](https://www.gyan.dev/ffmpeg/builds/)（essentials 即可）。
2. 安装依赖并启动：

```powershell
git clone https://github.com/T-art-creator/LivePot.git
# 国内镜像（Gitee）：git clone https://gitee.com/Mr_Tangtang/LivePot.git
cd LivePot
pip install -r requirements.txt
python LivePot.pyw
```

> 首次启动若未在默认路径检测到 PotPlayer / ffmpeg，会弹窗引导选择并保存至 `config.json`。

---

## PotPlayer 画质、硬解与低延迟调优

点击主界面 **「🎛 播放器调优」**（或命令行运行 `python LivePot.pyw --tune-pot status`）即可一键体检并应用预设：

```powershell
# 查看当前 PotPlayer + LAV 体检评分与优化建议
python LivePot.pyw --tune-pot status

# 一键应用均衡推荐（D3D11 GPU 硬解 + 800ms 探流 + 256MB 抗抖动缓冲 + 全屏字幕保护）
python LivePot.pyw --tune-pot balanced

# 电竞直播极限低延迟（500ms 探流 + 禁用悬浮缩略图探测 + HLS 低延迟边缘追帧）
python LivePot.pyw --tune-pot lowlatency

# 影院 4K/HDR 高画质抗卡顿（512MB 大队列 + D3D11 4K 硬解 + 防色带抖动）
python LivePot.pyw --tune-pot quality

# 随时一键还原首次调优前的原版 PotPlayerMini64.ini 与 LAV 注册表
python LivePot.pyw --tune-pot restore
```

> **RTX 显卡进阶 2K/4K 实时超分（3 步）**：在 PotPlayer 内按 `F5` → `视频 → 视频渲染器` 选「**内置 Direct3D 11 视频渲染器**」（追求极致电影质感可保留 `madVR`）→ 勾选「**D3D11 GPU 超分辨率**」与「**H/W 处理 D3D11 HDR 输出**」→ 在 `音频 → 音频渲染器` 选「**内置 WASAPI 音频渲染器**」并勾选共享模式低延迟。720P/1080P 直播画面即可由 RTX Tensor Core 实时锐化超分至 2K/4K。

---

## 常用命令行参数

| 参数 | 说明 |
|---|---|
| `--url URL` | 直播间或视频链接（自动归一化分享文案、追踪参数与残缺链接） |
| `--quality NAME` | 画质名，默认 `best`；支持 `smart`/`智能`、`1080P`、`2160P`、`蓝光4M`、`原画`… |
| `--vod-mode {stream,cache,pipe}` | `stream` 极速秒开（默认，已缓存自动走本地续播）/ `cache` 8线程离线缓存+续播 / `pipe` 管道兜底 |
| `--tune-pot [mode]` | PotPlayer 画质/硬解/低延迟调优：`status` / `balanced` / `lowlatency` / `quality` / `restore` |
| `--proxy` | 启用代理 `127.0.0.1:7890`（海外平台 Twitch / YouTube） |
| `--translate` | 开启实时多语译中置顶浮窗（支持 `--source-lang {en,ja,ko,auto}` / `--translate-preset` / `--subtitle-mode`） |
| `--srt-out FILE` | 导出时间轴对齐的双语 `.srt`（点播离线精确导出，PotPlayer 同名自动挂载） |
| `--danmaku` | 开启四平台直播弹幕置顶浮窗（配 `--danmaku-out FILE` 同步录制原生滚动 `.ass` / `.txt`） |
| `--record [PATH]` | 零转码（`-c copy`）录制当前直播到 `.ts`（配 `--record-mp4` 自动无损封 `.mp4`） |
| `--part N` / `--auto-next` / `--part-end M` | B 站多 P 视频与番剧选集及自动连播 |
| `--queue-file FILE` | 跨平台链接清单顺序连播 |
| `--sniff URL` | 对任意不知名第三方网页执行三层视频流嗅探并列出发现的媒体地址 |
| `--player {potplayer,mpv}` | 指定播放器后端：`potplayer`（默认）或开源极客后端 `mpv`（自动启用 `--hwdec=auto-safe`） |
| `--seek TIME` / `--chapter N` | 起播时间点直跳（如 `03:25`）或按编号直跳 B站/YouTube 视频章节 |
| `--install-ffmpeg` / `--self-update` | 一键官方源自动安装 `ffmpeg` 到 `tools\` / SHA-256 严格校验原地自动升级 |
| `--split URL1 URL2` | 赛事双视角左右分屏同看：同时拉起两个 PotPlayer/mpv 并自动按工作区左右 50% 对齐 |
| `--check-update` | 检查 GitHub / Gitee 是否有新版本发布 |
| `--doctor` / `--bench` / `--diagnose` / `--stats` | 17 项环境体检（含 mpv）/ 7 线路毫秒测速 / 硬件带宽脱敏诊断 / 观看与磁盘统计 |
| `--check-login` / `--clean-cache` | 验证 B 站大会员 Cookie / 清理点播缓存 |
| `--export-favs FILE` / `--import-favs FILE` | 收藏 JSON/TXT 批量备份与导入去重 |

---

## 常见问题（FAQ）

<details>
<summary><b>1. 怎么解锁 B 站大会员 4K / 60帧 / 1080P 高码率 / 杜比档？</b></summary>

程序绝不接触账号密码，仅读取浏览器登录态：点界面 **「扫码登录」** 用手机 B 站 App 扫码确认（自动生成本地 `cookies.txt`），再点 **「验证登录」** 确认「大会员有效」后重新获取画质即可。（Edge/Chrome 127+ 启用了 app-bound 加密，直接读浏览器数据库容易失败，推荐使用扫码登录或导出 `cookies.txt`。）

</details>

<details>
<summary><b>2. PotPlayer 全屏时翻译字幕或弹幕被挡住了怎么办？</b></summary>

LivePot v2.1+ 已内置 64 位 Win32 样式与 `250ms` 非抢焦置顶保活，并在「🎛 播放器调优」中自动确保 `D3DFullScreenUi=0`（无边框 DWM 全屏）。如果你曾手动打开过 PotPlayer 的「Direct3D 独占全屏」，请点一下 **「🎛 播放器调优」** 或在 PotPlayer 设置里关闭 D3D 独占全屏即可恢复。

</details>

<details>
<summary><b>3. 为什么点播默认用「极速秒开」，什么时候切「先下载」？</b></summary>

`stream`（极速秒开）通过本地 MPEG-DASH `.mpd` + 首包 1MB 内存预缓冲实现长视频 ~2–3 秒可拖开播，不占几百 MB 磁盘，且若本地已缓存会自动 `<1ms` 秒开本地文件续播。如果你需要离线永久留存 `.mp4`、跨天续播长视频或自动生成同名 `.srt` 字幕，切换到「先下载（离线缓存+续播）」即可。

</details>

<details>
<summary><b>4. 实时翻译怎样零改码接入本机 Ollama 大模型？</b></summary>

开箱即用无需安装 Ollama（默认自动回退离线 `argos`，单句译速 ~50ms）。若你本机安装了 Ollama 并拉取了 `qwen2.5:7b-instruct` 等模型，直接打开「翻译设置…」点 **「测试后端」** 即可自动命中并切换为大模型高质量译文。

</details>

<details>
<summary><b>5. 如何自己打包全功能 / 轻量绿色便携包？</b></summary>

```powershell
powershell -ExecutionPolicy Bypass -File build\build_exe.ps1 -Zip         # 全功能版 ~181 MB
powershell -ExecutionPolicy Bypass -File build\build_exe.ps1 -Lite -Zip   # 轻量极速版 ~50 MB
```

</details>

---

## 本地测试与隐私承诺

- **自动化测试**：`python -X utf8 -m unittest discover -s tests -v`（67 项零网络依赖离线单测 + GitHub Actions Windows CI & 自动 Release 打包）。
- **隐私与安全**：`cookies.txt` / `config.json` / `favorites.json` / `history.json` / `run.log` 全部被 `.gitignore` 屏蔽，日志自动脱敏签名与 Cookie；软件无任何遥测、无云端上报。
- **许可证**：MIT（见 [LICENSE](LICENSE)）。`huya.py` 签名算法移植自 [streamlink](https://github.com/streamlink/streamlink)（BSD-2-Clause）。ffmpeg 与 PotPlayer 不由本项目分发。
- **免责声明**：本工具仅用于个人本地观影体验优化，不提供任何内容源，也不绕过平台付费或版权限制，请遵守各平台服务条款与当地法律法规。
