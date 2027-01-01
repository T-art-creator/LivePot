# Changelog

本项目遵循 [Semantic Versioning](https://semver.org/lang/zh-CN/)。

## [Unreleased] — 2027-01-01

- 修复 PotPlayer 混响/音量规格化及应用会话衰减引起的音量偏小，新增可备份的音量修复入口。
- 支持项目内 CUDA/cuDNN 运行库，恢复 RTX 4050 识别加速；识别与翻译并行，直播限制积压，点播保留尾句。
- 缩短分句、断流恢复和在线翻译超时；增加上下文、识别热词及通用/电竞术语场景，修正 VALORANT 常见误译。
- 新增 12 项回归测试。实现、实测数字、上游参考与限制见 [优化记录](docs/音量与实时翻译优化.md)。

## [3.4.1] — 2026-12-29

### 专项治理：根治抖音点播命中的家宽 PCDN 慢节点卡顿（实测提速 65~128 倍）+ 本地代理断流无感续传
- **抖音避开家宽 PCDN 慢节点 + 官方高速 CDN 优选（`douyin.py`）**：
  - 根因定位：此前纯 HTTP 极速解析默认沿用 `aweme.snssdk.com` 的 `line=0`，容易被抖音分配到高端口家宽 PCDN 限速节点（如 `n98-v-ncdncold` → `*.qtaeixd.com:18043`，实测仅 **`0.37~0.49 Mbps`** 且不到 2MB 即中途断流，远低于 1080P 3.0Mbps 码率导致严重卡顿）；
  - 修复方案：新增 `_is_pcdn_host()` 与 `_pick_best_cdn_url()`；`_fetch_http_fast()` 优先选用 **`line=1` 官方直连 CDN** 并对前 `256 KB` 做真实测速守卫（PCDN 节点低于 `8 Mbps`、普通节点低于 `5 Mbps` 立即淘汰，全慢时自动切常驻 Edge 抓官方 Web 高速 CDN `v26-web.douyinvod.com`）；
  - 同条 1080P 视频实测：首 4MB 速度由 `0.49 Mbps`（27.8s 断流）提升至 **`63.07 Mbps`（0.53s，提速 128 倍）**，中段拖动由 `0.41 Mbps` 提升至 **`26.53 Mbps`（提速 65 倍）**，TTFB 降至 `15ms`。
- **本地流代理断流无感 Range 续传 + 2MB 头部预缓冲（`livepot/netproxy.py` + `livepot/players.py`）**：
  - 上游 CDN 尚未发完 `Content-Length` 就意外 EOF/重置时，`_StreamProxyHandler` 自动带上 `Range: bytes=<offset>-` 静默重连续传（最多 3 次），杜绝播放中途闪断卡死；抖音首包内存预缓冲提升至 `2 MB`。
- **测试补齐**：离线单测扩充至 **67 项**（含 PCDN 识别排序与上游断流无感续传测试）。

## [3.4.0] — 2026-12-29

### 零门槛与极客双引擎：自动装 ffmpeg + SHA-256 在线自更新 + PotPlayer / mpv 双后端 + 章节直跳与带字幕截屏
- **一键自动安装 `ffmpeg` + SHA-256 严格校验在线自更新（`updater.py` + `livepot/gui.py` + `livepot/cli.py`）**：
  - 首次启动或运行 `--install-ffmpeg` 缺 `ffmpeg` 时，支持一键从官方静态源（`gyan.dev` / `BtbN`）自动流式下载（带进度条）、防 Zip-Slip 安全提取 `ffmpeg.exe` 与 `ffprobe.exe` 至 `tools\` 并通过 `ffmpeg -version` 自检即时生效，彻底消除新手“手找 ffmpeg”的最大门槛；
  - 点击「检查更新」发现新版本或运行 `--self-update` 时，便携版自动匹配 Full/Lite 包并拉取官方 `SHA256SUMS.txt` 做 **单字节级 SHA-256 完整性校验**，校验通过后通过延迟替换脚本原子升级并自动重启，**100% 保留** `config.json`、`cookies.txt`、`favorites.json`、`history.json`、`tools\`、`recordings\` 与 `cache\`；源码运行态提供安全 `git pull --ff-only`。
- **原生双播放器引擎：`PotPlayer` + `mpv`（`livepot/config.py` + `livepot/players.py` + `livepot/env.py` + `livepot/gui.py`）**：
  - 新增 `detect_mpv()`、`player_backend()` 与 `build_player_cmd()`：全面支持 `mpv` 极客开源后端（自动注入 `--hwdec=auto-safe`、`--force-window=immediate`、`--profile=low-latency`、原生 `--start=` 定位与双屏对齐），GUI 顶栏新增「引擎：PotPlayer / mpv」一键切换，CLI 新增 `--player {potplayer,mpv}`，`--doctor` 扩充至 17 项体检。
- **视频章节（Chapters）直跳 + 带双语字幕一键截屏 + 弹幕窗右边界防裁切**：
  - `livepot/quality.py` 新增 `extract_chapters()` 自动解析 B站/YouTube 视频章节；GUI 复用「选集/章节」下拉框选择任意章节直接跳转起播，CLI 新增 `--seek TIME` 与 `--chapter N`；
  - `hud_bar.py` 新增 `capture_annotated_screenshot()` 与全屏悬浮条 **「📸 截图」** 按钮（主界面支持 `Ctrl+Shift+S` 与托盘菜单），保存高清 PNG 与同名双语笔记至 `recordings\screenshots\` 并自动复制位图进 Windows 剪贴板（微信/QQ 直接 `Ctrl+V` 贴图）；
  - 根据实机反馈修复 `danmaku.py` `_dock_right_middle()` 宽标题栏自动扩展与右边界安全钳制，杜绝高 DPI 或旧配置下弹幕窗右侧按钮伸出屏幕外。
- **Scoop & Winget 包管理器清单 + 全量测试**：
  - 新增 `packaging/scoop/livepot.json`、`packaging/scoop/livepot-lite.json`（含 GitHub Releases + `SHA256SUMS.txt` 自动更新规则）与 `packaging/winget/LivePot.yaml`；
  - 离线单元测试扩充至 **65 项全部通过**，同步更新双语文档、三件套便携构建并推送 GitHub & Gitee。

## [3.3.0] — 2026-12-29

### 旗舰精修：全屏自动隐藏悬浮控制条 + 浏览器扩展 2.0 + 高 DPI 排布精修 + 自动化 Release 全绿灯
- **全屏智能悬浮控制条（`hud_bar.py` + `livepot/gui.py`）**：
  - 播放时自动在屏幕正上方收起为仅 `6px` 高的极细半透明胶囊把手（零画面遮挡），鼠标移至顶部中央自动丝滑展开（离开 `1.4s` 自动收起，支持 📌 固定展开）；
  - 64 位安全 Win32 `WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE` + `250ms` 非抢焦置顶心跳，在 PotPlayer 全屏下**无需 Alt+Tab** 即可直接开关实时翻译 / 直播弹幕 / 零转码无损录制（红灯实时显示录制时长与体积）、展开 **「📺 换台 ▾」** 菜单一键切收藏主播（直播中置顶高亮）或最近历史、或一键呼出主窗。
- **Chrome / Edge 浏览器扩展 2.0 与本地唤起桥升级（`browser-extension/` + `livepot/bridge.py` + `livepot/gui.py`）**：
  - `BridgeServer` 新增 `POST /sniff`（第三方网页流嗅探）、`POST /record`（远程无损录制启停）及 `GET /health` 的 `now_playing` 实时状态；
  - 扩展新增全局快捷键 **`Alt+Shift+P`** 一键直投当前标签页、右键视频/链接菜单、弹窗内 **「🔍 嗅探本页流」**（选流直进 PotPlayer）、**「📺 两步左右分屏」** 与 **「● 远程录制」**；
  - 便携打包默认内含 `browser-extension/` 并生成独立 `LivePot-browser-extension.zip` + `SHA256SUMS.txt`，主界面新增 **「🧩 浏览器扩展」** 一键安装引导弹窗与底栏唤起桥在线状态指示。
- **4 处实测隐患根治与高 DPI 视觉零裁切精修**：
  - 修复 `livepot/cli.py` 中 `--split` 帮助文本未转义 `%` 导致的 `--help` 崩溃与重复参数分支，新增永久 CLI `--help` 回归单测；
  - 修复 `.github/workflows/release.yml` 未等待 GUI 子系统 `LivePot.exe` 落盘导致 Release 自动发布失败的缺陷，现自动发布 Full + Lite + Extension 三件套与 `SHA256SUMS.txt`；
  - 修复 `livepot/env.py` `clean_cache(keep_meta=True)` 保护白名单，永久保护 `lav_orig_backup.json` 与 `*.orig.bak` 不被误清；
  - 修复 `caption_window.py` Win32 首次 `SetWindowPos` 抢先于 Tk 几何落位的问题；重构主界面操作栏与日志栏为双行高 DPI 自适应排布，刷新无隐私实机三联浮窗与深浅双主题截图。
- **测试与发布验证**：离线单测扩充至 **60 项全部通过**，同步推送 GitHub & Gitee 并验证 CI 与 Release 全程绿灯。

## [3.2.0] — 2026-12-29

### 新增：万能第三方网页视频嗅探 + HLS 防盗链重写代理 + 收藏开播自动无损录制
- **万能第三方网页视频嗅探引擎（`web_sniffer.py` + `livepot/quality.py` + `livepot/players.py` + `livepot/cli.py`）**：
  - 粘贴任意不知名的第三方影视站、动漫站、网课站、博客播放器或直接的 `.m3u8`/`.mp4`/`.flv`/`.mpd`/`.webm` 链接均可一键在 PotPlayer 播放！
  - 三层递进架构：**第 0 层**直链 `<1ms` 秒识 → **第 1 层**纯 HTTP 静态/JS/`iframe` 1 跳嗅探并探测魔数（`~0.5–1.5s`，全功能版与轻量版均可用）→ **第 2 层**无头 Edge 实时监听网络流捕获 JS 动态拼装的 `.m3u8`/`.mp4`/`.flv`；同时自动过滤广告/统计链接并保留目标站点 `Referer`。
  - 未知网页自动先试 `yt-dlp`（覆盖上千网站），不支持时透明接力 `web_sniffer`；支持 CLI `--sniff URL` 快速嗅探诊断；剪贴板与浏览器扩展现已支持全网任意 `http/https` 视频页。
- **本地代理新增 `/hls` 防盗链清单重写（`livepot/netproxy.py`）**：
  - 新增 `rewrite_hls_playlist()` 与 `GET /hls?u=...&ref=...`：自动为第三方 `.m3u8` 及其所有相对/绝对 `.ts`/`.m4s`/`URI="..."` 密钥与子清单重写回本地代理并补齐原站 `Referer` / `User-Agent`，彻底解决第三方站点防盗链 403 播不了的问题，同时保留实时翻译与无损录制接入。
- **收藏主播「开播自动无损录制」（`livepot/gui.py` + `livepot/config.py`）**：
  - 收藏区新增「开播自动录制」勾选框（联动后台开播监控）：关注的主播一上线即自动在后台执行 `ffmpeg -c copy` 零转码 `.ts` 录制并弹托盘通知，离席也不错过重要直播。
- **测试、CI、双版便携包与双远端全同步**：离线单测扩充至 **56 项**（含本地模拟第三方网页端到端嗅探与 HLS 防盗链重写测试）；CI 与双版打包纳入 `web_sniffer.py`；重打 `v3.2.0` 全功能/轻量双便携包并通过 14 项冻结冒烟验证，同步推送 GitHub 与 Gitee。

## [3.1.0] — 2026-12-29

### 新增：浏览器一键唤起扩展 + 赛事双视角分屏同看 + 自动版本检查
- **Chrome / Edge Manifest V3 一键发送扩展（`browser-extension/` + `livepot/bridge.py`）**：
  - 桌面端启动时自动监听纯本机回环安全唤起桥 `http://127.0.0.1:17866`（严守回环隔离与扩展 Origin 白名单 CORS 校验，外网不可达）；
  - 附带开箱即用的 `browser-extension/`（加载解压缩即用，零构建）：逛 B站/虎牙/斗鱼/抖音/YouTube/Twitch 时，点工具栏图标或右键任意链接「⚡ 用 LivePot 播放」，**免复制粘贴**直接发往 PotPlayer 秒开（支持弹窗选画质、一键勾选实时翻译与弹幕）。
- **赛事多视角一键左右分屏同看（`livepot/players.py` + `livepot/gui.py` + `livepot/cli.py`）**：
  - 新增 `play_split_screen()` / `compute_split_rects()`：同时拉起两个独立 PotPlayer 窗口并按主显示器工作区（`SPI_GETWORKAREA`，自动避开任务栏）精确左右 50% 贴边对齐；GUI 顶栏新增「📺 分屏」弹窗（支持直接选择收藏主播），CLI 新增 `--split URL1 URL2`。
- **非侵入式版本更新检查（`livepot/env.py` + `livepot/gui.py` + `livepot/cli.py`）**：
  - 新增 `check_for_updates()`（优先查 GitHub Releases/Tags，自动回退国内直连 Gitee Tags），GUI 日志栏新增「检查更新」按钮，CLI 新增 `--check-update`。
- **测试、CI 与双便携包同步**：离线单元测试扩充至 **53 项**；CI 编译列表纳入 `livepot/bridge.py`；同步重打 `v3.1.0` 全功能/轻量双版绿色便携包并完成 14 项冻结冒烟验证。

## [3.0.0] — 2026-12-29

### 里程碑：PotPlayer 画质/硬解/低延迟调优引擎 + 传输层降延迟 + 开源旗舰门面
- **PotPlayer 极客画质、硬解与低延迟一键调优引擎（`potplayer_tuner.py` + GUI「🎛 播放器调优」+ CLI `--tune-pot`）**：
  - 自动体检 `PotPlayerMini64.ini`（严格保留 UTF-16LE BOM 编码，外科手术式仅改 `[Settings]`，绝不触碰 `[RememberFiles]`）、`LAV Filters`（Video Decoder / Splitter Source）、`madVR` 与本机 GPU，输出 0~100 体检评分与逐项诊断；
  - 提供三套安全预设：`balanced`（均衡推荐：开启 LAV **D3D11 GPU 硬解**释放 CPU、网络探流从 10,000ms 降至 **800ms**、256MB 抗抖动缓冲）、`lowlatency`（电竞低延迟：500ms 探流 + 禁用悬浮缩略图探测 + 低延迟直播管道）与 `quality`（影院 4K/HDR：512MB 大队列防掉帧）；
  - 首次修改自动永久备份 `PotPlayerMini64.ini.livepot.orig.bak` 与 `cache/lav_orig_backup.json`，随时一键还原；内置 NVIDIA RTX Video Super Resolution / D3D11 HDR 3 步开启指南。
- **LivePot 传输层再降延迟与抗抖动（`livepot/netproxy.py` + `livepot/players.py` + `livepot/env.py`）**：
  - 本地流代理客户端 Socket 启用 `TCP_NODELAY`（消除 Windows 40ms Nagle 攒包延迟）+ `256KB SO_SNDBUF` + `128KB` 分块吞吐；
  - 虎牙管道与 `streamlink` 直播接入 `live_low_latency`（`-fflags +nobuffer+genpts -flags low_delay -probesize 524288 -analyzeduration 500000` 与 `--hls-live-edge 2`，全程恪守 `-c copy` 零转码且 `huya.py` 零改动）；
  - 后台静默刷新 `env.json` 时不再刷屏输出日志。
- **高 DPI 布局精修（`livepot/gui.py` + `caption_window.py` + `danmaku.py`）**：
  - 主窗默认尺寸升级为 `1120x780`（`minsize 960x680`）、弹幕窗默认宽 `400px`、字幕窗高度按实测 DPI 缩放因子动态适配，彻底消除 150%/200% 缩放屏下按钮与双行字幕裁切。
- **GitHub 开源旗舰包装与全量验证**：
  - 新增 4 张无隐私高 DPI 实机界面截图（`docs/screenshots/main_dark.png`、`main_light.png`、`tuner_dark.png`、`overlays_demo.png`）；
  - 全面升级双语 `README.md` / `README.en.md`（徽章、竞品对比表、Mermaid 架构图、截图画廊、调优指南与 FAQ），新增 `CONTRIBUTING.md`；
  - CI 与打包脚本纳入 `potplayer_tuner.py`（全功能版与轻量版均支持），离线单元测试扩充至 **50 项**，重打 `v3.0.0` 双版便携 zip 并通过 12 项冻结冒烟验证。

## [2.3.0] — 2026-12-29

### 粘贴播放全链路再提速（消灭 7 处实测卡顿与静默假死）
1. **根治 GUI 异常静默假死（`livepot/gui.py`）**：
   - 修复 4 处 Python 3 `except Exception as exc:` 下 `lambda` 未绑定自由变量导致的 `NameError` 静默崩溃（此前一旦取画质或播放报错，「获取画质」按钮会永久置灰、状态栏永远卡死在「正在获取画质…」）；并在单元测试加入静态 AST 守卫防止复发。
2. **抖音链接全形态归一化与纯 HTTP 秒解（`livepot/router.py` + `douyin.py`）**：
   - `normalize_url()` / `is_vod()` 全面识别抖音网页端 `?modal_id=` / `?vid=` / `?aweme_id=` / `?item_ids=` / `/jingxuan?modal_id=` / `/note/<id>`；对不含视频 ID 的抖音首页/推荐流（`https://www.douyin.com/?recommend=1` 等）在 **`<1ms`** 内直接给出中文操作引导，杜绝误入 `streamlink`。
   - `douyin.py` 新增 Tier 1 纯 HTTP 极速直解 `_fetch_http_fast()`（直连 `iesdouyin` 分享页并校验无水印 1080P/720P CDN `206` 与 MP4 魔数，**免启动 Edge 浏览器**，首次解析由 **`13.5s` 降至 `1.16s`（提速 11.7 倍）**）；回退 Edge 池时同步拦截图片/音视频/字体进一步提速。
3. **消除 `env.json` 过期 7~10 秒同步阻塞 + 进程内 `streamlink` + B 站单次解析多 P（`livepot/env.py` + `livepot/quality.py`）**：
   - `probe_env(force=False)` 升级为 Stale-While-Revalidate：过期 `env.json` 零等待秒返（`16ms` 完成 `pick_smart`）并在后台静默刷新，播放再也不会每 6 小时被测速卡住 7~10 秒。
   - 直播画质探测优先复用进程内 `streamlink.Streamlink()`（省去每次 3 秒子进程冷启）；B 站 `_bili_fast_info()` 直接内嵌全部多 P 选集列表（`0.22s` 一次到位，省去二次请求）。
4. **首包 1MB 内存预缓冲 + 已有 PotPlayer 窗口秒切复用 + 一键「⚡ 粘贴并秒播」（`livepot/netproxy.py` + `livepot/players.py` + `livepot/gui.py`）**：
   - `netproxy.register_dash_mpd()` 与 `_play_douyin()` 并行预取视频首 1MB + 音频首 256KB 到内存，掩盖 PotPlayer 窗口启动期间的 CDN 握手与首包延迟（`Range: bytes=0-` 毫秒吐出首包后无缝续流）。
   - 点播/抖音播放若检测到 PotPlayer 已在运行，直接复用现有窗口秒切（**`~1.6s`** 切播且保持全屏、省去重编译插件；stdin 管道模式仍强制 `/new` 零 `[-]` 弹窗）。
   - 顶部工具栏新增 **「⚡ 粘贴并秒播」**（快捷键 `Ctrl+Shift+V`），一步直出播放；`Ctrl+V` 同步支持 B 站与抖音视频后台静默预热。
- **测试与双便携包更新**：离线单元测试扩充至 **47 项**（含 `gui.py` AST 闭包守卫）；重打 `v2.3.0` 全功能与轻量双版绿色便携 zip 并完成 12 项冻结冒烟验证。

## [2.2.0] — 2026-12-28

### 产品体验深度打磨（极速默认策略 + 识别再提速 30% + 双版便携包刷新）
- **点播默认升级为「极速秒开（边播可拖）」+ 已缓存自动优先续播（`livepot/players.py` + `livepot/gui.py` + `livepot/cli.py`）**：
  - 默认 `vod_mode` 切换为 `stream`（界面「极速秒开（边播可拖）」）：新链接粘贴即享 `~2–3s` 本地 MPEG-DASH `.mpd` 秒开且可自由拖动进度条，彻底免除长视频 90 秒整片下载等待；
  - 若目标视频在 `cache\` 已存在完整本地缓存，`_play_vod_stream()` 自动 `<1ms` 秒开本地文件并保留 PotPlayer `[RememberFiles]` 跨次续播与 `start_sec` 字幕同步。
- **实时翻译推理再提速 30% + 热启动 `0.0ms`（`asr_engine.py`）**：
  - 新增 `_optimal_cpu_threads()` 自动按物理核配置 Whisper CPU 线程数（8 核机器由 4 线程升至 8 线程），单句 ASR 耗时由 `2.2s` 降至 **`1.41–1.48s`**（冷启就绪降至 **`2.80s`**，首条字幕 **`4.99s`** 上屏）；
  - 新增 Ollama 30 秒负缓存（`test_translator_backend()` 透传 `force_probe=True` 实时探测不受影响），同进程热启翻译由 `469ms` 降至 **`0.0ms`** 瞬开。
- **交互与全屏保活再收紧（`livepot/gui.py` + `caption_window.py` + `danmaku.py`）**：
  - 输入框绑定 `<<Paste>>`（`Ctrl+V` 粘贴自动清洗分享口令 / B 站 `spm_id_from` 追踪参数并静默后台预热 B 站 DASH 元数据，点击播放解析零等待）；
  - 字幕窗与弹幕窗全屏置顶心跳由 `400ms` 收紧至 **`250ms`**，点击全屏 PotPlayer 暂停/拖动后浮窗瞬回置顶且不抢焦点。
- **测试与双便携包更新**：离线单元测试扩充至 **46 项**；重打 `v2.2.0` 全功能版与 `-Lite` 轻量版绿色便携 zip 并通过 12 项冻结冒烟验证。

## [2.1.0] — 2026-12-28

### 修复与提速（三大实测痛点专项治理）
1. **实时翻译模型秒开与 CUDA 缺库防卡死（`asr_engine.py` + `livepot/asr.py` + `livepot/gui.py`）**：
   - 新增 `<5ms` 缓存探测 `_cuda_runtime_ready()`，启动前直接检查 `cublas64_12.dll` / `cudnn` 运行库，缺失时零延迟直走 `cpu/int8`（彻底消除旧版先耗 22 秒误载 CUDA、首句推理崩库再二次重载的 30 秒卡死与「等待语音输入…」假死）。
   - `Transcriber._instantiate_whisper()` 优先 `local_files_only=True` 加载本地已缓存模型，消除每次联网探测 HuggingFace Hub；新增进程级 Whisper/Argos 模型内存缓存（`_WHISPER_MODEL_CACHE` / `_ARGOS_ENGINE_CACHE`），二次开播 `<0.5s` 秒就绪。
   - `CaptionController` 并行初始化语音识别与翻译后端，新增 GUI 后台静默预热 `prewarm_models()`，并在点播续播时自动向 `AudioTap` 传入 `start_sec`（`ffmpeg -ss`）对齐 PotPlayer 续播进度。
2. **播放器全屏时翻译字幕窗与弹幕窗始终置顶可见（`caption_window.py` + `danmaku.py`）**：
   - 修复 64 位 Windows `GetWindowLongW` 句柄截断缺陷，统一使用 `GetWindowLongPtrW` / `SetWindowLongPtrW` 剥离 `GWLP_HWNDPARENT=0` 并施加 `WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE`。
   - 为 `CaptionWindow`（含已打开的历史抽屉）与 `DanmakuOverlay` 新增 `400ms` 非抢焦置顶保活心跳（`SetWindowPos(HWND_TOPMOST, SWP_NOMOVE|SWP_NOSIZE|SWP_NOACTIVATE|SWP_SHOWWINDOW)`），穿透全屏 PotPlayer 的 `WS_EX_TOPMOST` 遮挡且不抢占播放器键盘焦点。
3. **新版 PotPlayer 粘贴链接起播提速与 `[-]` 报错弹窗根治（`livepot/players.py` + `livepot/quality.py` + `livepot/netproxy.py` + `livepot/router.py`）**：
   - **根治「无法找到该文件 `[-]`」弹窗**：新版 PotPlayer 默认 `AllowMultiple=0` 单实例时，无 `/new` 传入管道参数 `-` 会转发给已有窗口导致报错与 1 秒闪退；现已为全部播放路线统一追加 `/new`（含 `streamlink --player-args "/new {playerinput}"`）。
   - **B 站极速直连解析与 4 分钟信息缓存**：新增直连 B 站官方接口 `_bili_fast_info()`（`~0.22s`，较旧版 `yt-dlp -J` 的 `4.5s` 提速 **20 倍**，严格 `_NO_PROXY_OPENER` 绕系统代理并排除 `av01`），配合 `_YTDLP_INFO_CACHE` 与进程内 `yt_dlp` 调用，二次选档 `pick_smart` `<0.02s` 命中；同时归一化 B 站追踪参数（`spm_id_from`/`vd_source`/尾斜杠）避免缓存误击穿。
   - **点播三模式与多线程缓存**：新增 `vod_mode="stream"`（GUI「极速秒开（边播可拖）」/ CLI `--vod-mode stream`），通过本地 ISO-BMFF MPEG-DASH `.mpd` 代理（`netproxy.register_dash_mpd()`）实现长视频 `~1–2s` 秒开且可拖进度条；默认 `cache` 模式升级为本地缓存零等待秒命中（`<1ms`）+ 按文件并发防重锁（消除 `WinError 32`）+ 8 线程 HTTP Range 并发下载与 `-c copy` 无损封装（同底层流硬链零重复下载）+ 2 秒连点防抖。
- **自动化测试扩充**：离线单元测试由 42 项扩充至 **45 项**（覆盖模型缓存/本地优先/CUDA快检/`start_sec`、全屏置顶心跳/64位样式、DASH选流/`.mpd`代理/缓存秒命中与 `/new` 参数）。

## [2.0.0] — 2026-12-28

### 里程碑汇总（终极桌面完整版）
LivePot 正式迈入 **2.0.0**：集多平台直播/点播极速路由、零转码无损录制、四平台实时弹幕与滚动 ASS 录制、多语言离线/大模型实时翻译与双语 SRT 导出、Per-Monitor 高 DPI 现代深色/浅色双主题、后台开播监控提醒、跨平台队列连播与全功能/轻量双版绿色便携包于一体。

### 本次抛光与终验
- **全模态弹窗主题统一**：为「弹幕设置…」「翻译设置…」「队列连播…」全部弹窗同步应用当前深色/浅色主题与 Windows 11 原生深色标题栏。
- **主窗高效快捷键**：新增 `F5`（获取画质）、`Ctrl+Enter`（立即播放）、`Ctrl+D`（切换深色/浅色主题）、`Ctrl+R`（开始/停止零转码录制）。
- **全套测试与 4 平台真实终验**：离线自动化单元测试扩充至 **42 项**（新增 `livepot.__all__` 全量导出与六条不变量终审、`CaptionWindow` 500 条历史搜索导出自动化测试）；通过虎牙（5s 录制 + `ffprobe`）、B站（多 P + AV1 排除）、抖音（代理 206 + MP4 魔数）、斗鱼（WSS + `.ass` BOM）、7 线路 `--bench` 及全功能/轻量双版冻结 `.exe` 全项终验。

## [1.5.0] — 2026-12-28

### 新增
- **PotPlayer 原生滚动 `.ass` / `.txt` 弹幕录制器（`danmaku.py` `DanmakuRecorder`）**：
  - 支持将过滤后的实时弹幕按精确相对时间轴写入 UTF-8-SIG `.ass`（10 轨道防重叠 `\move(...)` 滚动弹幕 + ASS 控制符转义防注入）或 `.txt` 文本记录；
  - GUI 同时开启「● 录制直播」与「直播弹幕」时自动生成同名 `.ass`（PotPlayer 播放录像自动挂载滚动弹幕）；CLI 新增 `--danmaku-out FILE`。
- **字幕历史抽屉全面升级（`caption_window.py`）**：
  - 历史缓冲由 50 条扩容至 **500 条**（双时间戳记录），内置实时关键词搜索框与匹配计数（`共 X / Y 条` + 高亮），新增「导出记录…」按钮与 `export_history()` 方法（一键导出 UTF-8-SIG `.srt` 或 `.txt`）。
- **全平台线路延迟并发测速（`livepot/env.py` `run_bench()`）**：
  - 一键并发探测虎牙 / B站 / 斗鱼 / 抖音直连（严格 `_NO_PROXY_OPENER`）、斗鱼弹幕 WSS 8506、本地代理 `127.0.0.1:7890` 与海外代理连通延迟（毫秒）；GUI 新增「线路测速」按钮，CLI 新增 `--bench`。
- **自动化测试扩充**：离线单测扩充至 **40 项**。

## [1.4.0] — 2026-12-28

### 新增
- **Windows 高 DPI 感知与深色/浅色主题引擎（`livepot/theme.py`）**：
  - 启动前自动开启 64 位安全的 `Per-Monitor DPI v2` 感知，在 2K/4K 屏下消除 Tkinter 模糊。
  - 内置 `dark` / `light` 现代双主题配色（`ttk.Style("clam")` + 全量 `Listbox`/`Text`/`Combobox` 下拉列表递归换肤 + Windows 11 原生深色标题栏 `DwmSetWindowAttribute`，自动跳过透明置顶字幕/弹幕浮窗）。
  - 主界面顶部新增「🌙 深色 / ☀️ 浅色」一键实时切换按钮，持久化至 `config.json` 的 `ui.theme`。
- **跨平台自定义播放队列连播（`livepot/positions.py` + `livepot/gui.py` + `livepot/cli.py`）**：
  - 新增 `load_queue_urls()`，支持混排 B站 / YouTube / 抖音 链接与手机分享口令，自动提链去重。
  - GUI 新增「队列连播…」弹窗（支持粘贴或导入 `.txt` 顺序连播）；CLI 新增 `--queue-file FILE`。
- **观看与存储统计仪表板**：
  - 新增 `compute_watch_stats()` 汇总收藏数、最近播放平台分布以及 `cache\` / `recordings\` 磁盘占用；GUI 日志栏新增「观看统计」按钮，CLI 新增 `--stats`。
- **自动化测试与 CI 升级**：离线单测扩充至 **38 项**，CI 编译列表纳入 `livepot/theme.py`。

## [1.3.0] — 2026-12-28

### 新增
- **直播零转码录制（`recorder.py` + `livepot/asr.py`）**：
  - 严格遵守不变量 1（全程 `ffmpeg -c copy` 换封装零转码），默认写入断电安全的 `.ts`（`recordings/<平台>_<标签>_<时间戳>.ts`，已 `.gitignore`），可选停机后无损封装 `.mp4`（`-movflags +faststart`）。
  - 复用 `resolve_caption_source()` 独立取流（虎牙重新签名、抖音走本地 `_proxied()`、绕系统代理）；支持实时计时与文件体积显示、优雅 `q\n` 冲刷 + 硬超时回收与 `atexit` 防孤儿 `ffmpeg`。
  - GUI 新增「● 录制直播」切换按钮与「录制目录」快捷按钮；CLI 新增 `--record [PATH]` 与 `--record-mp4`。
- **后台开播监控提醒（`live_radar.py` `LiveMonitor`）**：
  - 基于 `_NO_PROXY_OPENER` 并发低频轮询收藏直播间，仅在「离线 → 开播」边缘跃迁时触发一次 Windows 托盘弹窗通知与日志提醒（首次采样静默建基线，绝不刷屏）。
  - GUI 收藏区新增「后台开播提醒」勾选框，托盘右键菜单新增「播放刚开播主播」。
- **自动化测试与 CI 升级**：离线测试扩充至 **35 项**，CI 编译列表纳入 `recorder.py`，打包配置纳入 `recorder`（全功能版与轻量版均支持）。

## [1.2.0] — 2026-12-28

### 新增
- **弹幕关键词/正则屏蔽、防刷屏节流与浮窗记忆（`danmaku.py` + `livepot/config.py` + `livepot/gui.py`）**：
  - 新增 `DanmakuFilter`：支持普通子串（不区分大小写）与 `/正则/` 屏蔽规则，支持滚动时间窗重复文案刷屏节流（默认 3 秒内同文案最多放行 2 条）并统计拦截数。
  - `DanmakuOverlay` 升级：顶部控制条新增 `[过滤:开/关]` 快捷切换，拖动、改字号、改透明度与切换过滤时自动持久化写入 `config.json` 的 `danmaku` 块（`win_x`/`win_y`/`win_w`/`win_h`/`font_size`/`opacity`/`filter_enabled`），下次打开自动恢复并夹紧至屏幕边界。
  - GUI 新增「弹幕设置…」弹窗（支持逐行编辑屏蔽词、节流窗口、字号/透明度与一键「重置浮窗位置」）。
- **多语言实时翻译扩展（英 / 日 / 韩 / 自动 → 中文，`asr_engine.py`）**：
  - 新增 `SOURCE_LANGS` 与 `resolve_asr_model_and_lang()`：源语言为 `en` 时保持 `small.en` 与零性能损耗；切至 `ja`/`ko`/`auto` 时自动切换 Whisper 多语孪生模型（如 `small.en → small`），Ollama/HTTP 系统提示词按源语言动态切换；当离线回落至 `argos(en→zh)` 时自动启用 Whisper `task="translate"` 两段离线中继（日/韩语音 → 英文 → 离线中文）。
  - GUI「翻译设置…」新增「源语言」下拉与多语模型选项；CLI 新增 `--source-lang {en,ja,ko,auto}`（同时适用于 `--translate` 与 `--srt-out`）。
- **收藏批量导入与导出（`livepot/positions.py` + `livepot/gui.py` + `livepot/cli.py`）**：
  - 新增 `export_favorites()` 与 `import_favorites()`：支持 JSON 完整备份与 TXT 链接清单（含手机 App 分享口令自动提链、URL 归一化与按 URL 自动去重合并）。
  - GUI 收藏区新增「导入收藏」「导出收藏」按钮；CLI 新增 `--export-favs FILE` 与 `--import-favs FILE`。
- **自动化测试扩充（`tests/test_livepot.py`）**：由 28 项扩充至 **33 项**零网络离线单元测试。

## [1.1.0] — 2026-12-28

### 新增
- **全平台直播弹幕补齐（`danmaku.py`，B站 + 抖音 + 斗鱼 + 虎牙四大平台）**：
  - `DouyuDanmakuClient`：零第三方依赖，纯标准库 `ssl` + `socket` 实现 RFC6455 WSS 与斗鱼二进制 STT 协议直连 `danmuproxy.douyu.com:8506~8501`，支持 `40s` `mrkl` 心跳、指数退避重连与 `<1ms` 停机回收（轻量版同样开箱可用）。
  - `HuyaDanmakuClient`：独立线程无头 Edge 监听 `#chat-room__list`（`MutationObserver` + `data-cmid` 去重），自动过滤系统公告/粉丝牌前缀并提取纯净昵称与弹幕；退出 `finally` 彻底关闭浏览器确保零孤儿 `msedge`。
  - 媒体资源拦截优化（`_install_media_blocker`）：为虎牙与抖音弹幕页面统一拦截 `media`/`image`/`font` 及 `.flv`/`.m3u8`/`.ts`/`.mp4` 流，显著降低无头浏览器带宽与 CPU 占用。
- **B 站多 P / 番剧自动连播队列**：
  - `livepot/quality.py` 新增 `compute_part_sequence()`；GUI 选集行新增「自动连播」勾选框（多集自动启用，带会话令牌防误触发），CLI 新增 `--auto-next` 与 `--part-end M`。
- **GPU/CUDA 与本地 Ollama 加速自检**：
  - `asr_engine.py` 新增只读快速探测 `probe_acceleration()`（`<0.5s`，绕系统代理），检测 NVIDIA GPU、`cublas64_12` / `cudnn` 运行库以及本地 Ollama 在线状态与已装模型；`--doctor` 由 14 项升级为 **16 项**，GUI「翻译设置…」同步展示加速环境状态行。
- **轻量绿色便携版 `-Lite` 构建模式（`build/build_exe.ps1` + `.github/workflows/release.yml`）**：
  - 新增 `-Lite` 参数排除 `faster-whisper`/`ctranslate2`/`onnxruntime`/`av`/`playwright`/`numpy` 等重型可选包，输出 `LivePot-lite-win64.zip`（**`49.55 MB`**，主程序 `14.61 MB`，较全功能版 `190.08 MB` 瘦身 **74%**），完整保留多平台播放（虎牙/`streamlink`/`yt-dlp`）、B 站扫码、托盘热键、开播雷达与 B站/斗鱼弹幕。
- **自动化测试扩充（`tests/test_livepot.py`）**：由 22 项扩充至 **28 项**零网络离线单元测试（覆盖斗鱼 STT 编解码与拆包、斗鱼/虎牙路由、弹幕媒体拦截规则、多 P 连播切片、加速探测与 16 项 `--doctor`）。

## [1.0.0] — 2026-12-28

### 架构重构
- **核心代码模块化拆包（`livepot/` 11 子模块）**：将 4,109 行的单文件 `LivePot.pyw` 拆分为职责清晰的 `livepot/` 包：
  - `config.py`（路径探测/配置/可选模块/脱敏日志）、`router.py`（平台识别与 URL 归一化）、`env.py`（硬件带宽探测/`--diagnose`/`--doctor`/缓存清理）、`quality.py`（智能选档/Cookie/登录校验/多P选集/画质列表）、`netproxy.py`（绕代理本地 Range 流代理）、`positions.py`（PotPlayer `[RememberFiles]` 续播/收藏/历史/快捷方式）、`players.py`（四条播放路线 + `_LAST_MEDIA_INFO`）、`asr.py`（实时翻译与离线 SRT 桥接）、`cli.py`（CLI 入口）、`gui.py`（Tkinter 图形界面与单实例守卫）、`__init__.py`（全量聚合导出，`VERSION = "1.0.0"`）。
  - `LivePot.pyw` 收敛为薄入口垫片（`_LivePotFacade` 动态同步所有子模块读写与测试 monkeypatch），AST 静态比对确认 **83/83 顶层符号零缺失/零冗余**，六条核心不变量（`_ytdlp_format`、`_NO_PROXY_OPENER`、`huya.py`）零改动，22 项既有离线单测零修改全通过。

### 打包与发版工程化
- **冻结版自调度与空流防护**：`LivePot.pyw` 新增 `_dispatch_frozen_module_cli()` 拦截冻结版 `[sys.executable, [-u], -m, streamlink|yt_dlp, ...]` 子进程调用；`livepot/cli.py` 为 `--windowed` 模式补全 `sys.stdout`/`sys.stderr` 空流兜底。
- **绿色便携包瘦身与提速（`build/build_exe.ps1` + `.github/workflows/release.yml`）**：
  - 完整打包 `livepot/`、`streamlink`（含 `plugins/*.py`）、`yt-dlp` 与包元数据，同时自动剥离 580 MB 未使用的 `onnxruntime_providers_cuda.dll` / `onnxruntime_providers_tensorrt.dll`。
  - 默认改为秒开、零临时解压的 `--onedir` 绿色便携包打入 `LivePot-portable-win64.zip`（保留 `-OneFile` 选项）：压缩包由 `371.53 MB` 降至 **`190.08 MB`**，冻结版 `--doctor` 启动耗时由 `~114s` 降至 **`1.16s`**，实测冻结版 `-m streamlink`、`-u -m yt_dlp` 及真实 B 站视频解析全通过。
- **CI 护航升级（`.github/workflows/ci.yml`）**：`py_compile` 同步覆盖全部 11 个 `livepot/*.py` 子模块，Release 工作流增加冻结版 `--doctor` 冒烟验证。

## [0.10.0] — 2026-12-28

### 新增
- **直播弹幕置顶浮窗（`danmaku.py`，B 站 + 抖音直播）**：
  - `BiliDanmakuClient`：全国内请求走 `_NO_PROXY_OPENER` 绕开系统代理，自动解析真实房间号并读取本地 B 站 Cookie，每 1.5s 轮询 `dM/gethistory` 并有界去重，支持实时流式上屏与 `<1ms` 回收。
  - `DouyinDanmakuClient`：独立线程驱动本机 headless Edge（静音）监听抖音直播间聊天室 DOM 变化（`MutationObserver` + 轮询），异常与未开播友好提示，停机在 `finally` 彻底关闭浏览器确保零孤儿 `msedge` 进程。
  - `DanmakuOverlay`：右侧停靠半透明无边框置顶窗（与底部 `CaptionWindow` 互不遮挡），支持拖动、改字号、透明度、清空、64 位 Win32 点击穿透与 120 行上限保护。
  - GUI 新增「直播弹幕」勾选框，主窗「解除穿透」同时覆盖字幕窗与弹幕窗，托盘菜单增「关闭直播弹幕」；CLI 新增 `--danmaku`。

## [0.9.0] — 2026-12-27

### 新增
- **离线自动化测试套件（`tests/test_livepot.py`）**：21 项零网络依赖 `unittest`（兼容 `pytest`），全面覆盖核心路由归一化（含抖音残缺 `modal_id`、分享口令提链、`follow/live`）、不变量 2（`_ytdlp_format` 排除 AV1）、日志脱敏、`_LAST_MEDIA_INFO` 线程安全拷贝、45s 看门狗、智能选档、播放历史去重与上限、缓存安全清理、翻译质量预设/术语表/UTF-8-SIG SRT 导出/超时截断/Mock Ollama & HTTP、抖音档位去重与全平台中文画质映射。
- **GitHub Actions CI 工作流（`.github/workflows/ci.yml`）**：Windows + Python 3.12 自动执行全模块 `py_compile` + 离线单元测试 + CLI `--help` 冒烟守卫。

### 文档
- 全面更新 `使用说明.md`（同步 0.5.0~0.9.0 全功能章节与最新文件清单）、`README.md`、`README.en.md` 与 `验收报告.md`。

## [0.8.0] — 2026-12-27

### 新增
- **抖音解析提速（`douyin.py` 常驻预热 Edge 池）**：以单线程专属 worker 复用本机 headless Edge，5 分钟空闲自动关闭并注册 `atexit` 清理，故障自动回退冷启动；不同抖音视频连续解析从 10~15 秒降至 **`2.78~2.92 秒`**；同时支持抖音用户主页/合集链接（`/user/<sec_uid>`、`/collection/<id>`）自动解析最新一条视频。
- **收藏主播开播雷达（`live_radar.py`）**：收藏页新增「检测开播状态」按钮，多线程并发探测虎牙 / B站 / 斗鱼 / 抖音直播间实时开播状态与人气（国内请求走 `ProxyHandler({})` 绕开系统代理），直播中主播自动置顶高亮显示。
- **B 站多 P 视频与番剧选集**：自动识别 B 站多 P 视频（`pagelist`）与番剧合集（`ep`/`ss`），GUI 画质区上方自动启用「选集/分P」下拉切换，CLI 新增 `--part N`。
- **全平台画质中文统一映射**：将 streamlink 技术档名（`hls`/`httpstream`/`1080p60`/`worst` 等）统一映射为可读中文标签。
- **全项健康体检与缓存清理**：新增 `--doctor`（及 GUI「全项体检」）一次性检查 14 项核心组件/Edge/Cookie/ASR/Argos/代理/缓存状态；新增 `--clean-cache`（及 GUI「清理缓存」）安全清理媒体缓存并保留 `argos_ready.json`。

## [0.7.0] — 2026-12-27

### 新增
- **播放历史（最近 30 条）**：持久化写入 `history.json`（已 `.gitignore`），按 `(url, quality)` 自动去重并置顶，点播播放结束后自动回填 PotPlayer `[RememberFiles]` 续播位置；GUI 将收藏区升级为「收藏 / 播放历史」双标签页，支持双击重播、复制链接、一键转入收藏、删单条与清空。
- **App 分享文案提链与剪贴板智能捕获**：新增 `win_tray.extract_supported_url()` 并接入 `normalize_url()`，可直接整段粘贴抖音/B站手机 App 分享口令；GUI 新增「粘贴」一键识别并获取画质按钮，切回窗口时柔和提示剪贴板中的新链接。
- **纯 Win32 系统托盘与全局热键（`win_tray.py`，零新增第三方依赖）**：基于 64 位 `ctypes` 实现系统托盘（提取 PotPlayer 图标、右键菜单：显示主窗口/播最近一条/播剪贴板链接/停止字幕/退出）、可选「最小化到托盘」与可选全局热键 `Ctrl+Alt+P`（一键播放剪贴板链接）；退出时无残留注销热键与托盘图标。
- **收藏搜索分组 + 日志工具栏**：收藏支持分组标签、实时关键字筛选与双击一键播；日志区新增「复制全部」「打开 run.log」「清空视图」「打开缓存目录」四枚快捷按钮。
- **单实例增强**：CLI 新增 `--force-new`（跳过单实例检查）；保留旧窗口时调用 `win_tray.bring_window_to_front()` 直接将已有 LivePot 窗口提到前台；启动日志首行固定打印版本、PID 与启动时间。

## [0.6.0] — 2026-12-27

### 新增
- **点播双语 `.srt` 精确时间轴导出（Phase 2）**：新增 `asr_engine.export_bilingual_srt()` 与 `SrtRecorder`，按 `faster-whisper` 原生时间戳产出 UTF-8-SIG（带 BOM）标准 `.srt`（支持 `bilingual` 双语 / `zh` 仅中文 / `en` 仅英文）；支持 GUI 一键「导出双语SRT」、点播缓存模式「自动生成同名双语 .srt」（PotPlayer 打开本地缓存文件自动加载，进度条拖动 100% 同步）、CLI `--srt-out PATH` 与 `--subtitle-mode`。
- **三档翻译质量预设**：`fast`（极速低延迟 `tiny.en` / 300ms 断句 / 8s 强切）、`balanced`（均衡默认 `small.en` / 400ms / 12s）、`accurate`（高精度 `beam_size=3` / 500ms / 12s），支持 GUI 弹窗一键切换与 CLI `--translate-preset`。
- **内置 + 自定义术语表（Glossary）**：内置 28 条电竞/直播/科技常用英译中词条（如 `deagle→沙鹰`、`no scope→盲狙`、`clutch→残局`、`overtime→加时赛`），并在「翻译设置…」提供自定义术语编辑框（`每行 英文=中文`），同时向 Ollama/HTTP 注入提示并对 `argos` 常见直译词做定向修正。
- **字幕窗体验升级**：自动记忆窗体位置（x/y/宽）、字号、透明度与显示模式；顶部工具栏新增 `[双语|仅中|仅英]` 实时切换、`[复制]` 最近一句、`[历史]` 最近 50 条回看面板；主窗口新增「解除穿透」快捷按钮。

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
