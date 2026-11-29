# LivePot

把**任意直播间 / 点播视频**一键丢给 PotPlayer 播放的小工具。

粘贴链接 → 选画质 → PotPlayer 开播。常看的主播存成收藏，双击桌面图标直接看。
Windows / Python + tkinter，无云服务、无账号体系、数据全在本目录。

```
链接 ──┬─ 虎牙      → 自研签名取流 + ffmpeg 换封装 → PotPlayer 管道
       ├─ B站/斗鱼/抖音/YouTube/Twitch → streamlink → PotPlayer
       └─ B站点播/番剧/YouTube 视频    → yt-dlp + ffmpeg 双输入合成
```

---

## 功能

| 能力 | 说明 |
|---|---|
| 直播间播放 | 虎牙 / B站 / 斗鱼 / 抖音 / 快手(兜底) / YouTube / Twitch |
| 点播视频 | B站视频与番剧、YouTube 视频；音视频分轨自动合成 |
| 画质选择 | 自动 / 智能（按本机带宽与硬件选档）/ 指定档（蓝光、4K、60帧…） |
| B 站大会员 | 扫码登录后自动拿到「1080P 高码率 / 60帧 / 4K / 杜比」档 |
| 收藏 | 保存主播链接与首选画质，一键播放，可生成桌面快捷方式 |
| 智能画质 | 首次使用探测 CPU/内存/GPU/屏幕/带宽，写入 `env.json` 缓存 6 小时 |
| 诊断报告 | `--diagnose --out report.md` 生成脱敏报告，直接贴 issue |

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
| `--check-login` | 检查 B 站登录态与大会员，退出码 0/3 |

---

## 目录结构

```
LivePot.pyw          主程序（GUI + CLI 入口）
LivePot.py           同上（无 .pyw 的平台用这个）
LiveToPotPlayer.pyw  0.1.x 兼容入口（老快捷方式仍可用）
huya.py              虎牙签名取流（算法移植自 streamlink，BSD-2-Clause）
bili_login.py        B 站扫码登录，写 cookies.txt
env_probe.py         独立硬件/网络探测脚本
使用说明.md           中文使用手册
验收报告.md           各版本实测记录
config.json          本机路径与 Cookie 配置（不入库）
favorites.json       收藏列表（不入库）
run.log              运行日志（自动脱敏，不入库）
```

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
