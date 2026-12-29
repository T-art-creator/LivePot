# LivePot 浏览器一键扩展（Chrome / Edge Manifest V3）

在浏览器逛 B站 / 虎牙 / 斗鱼 / 抖音 / YouTube / Twitch 时，**免复制粘贴**，点一下工具栏图标或右键任意链接，直接把视频/直播间发给本机 **LivePot → PotPlayer** 秒开播放。

## 30 秒安装步骤（Edge / Chrome 通用）

1. 打开浏览器扩展管理页：
   - **Edge**：地址栏输入 `edge://extensions`
   - **Chrome**：地址栏输入 `chrome://extensions`
2. 打开右上角 **「开发人员模式」**。
3. 点击 **「加载解压缩的扩展」**，选择本项目的 `browser-extension` 文件夹即可！
4. 启动桌面端 **LivePot**（会自动在本机 `127.0.0.1:17866` 启动安全回环唤起桥）。

## 使用方法

- **当前页一键播放**：点浏览器右上角 **LivePot 图标** → 可选画质 / 实时翻译 / 直播弹幕 → 点 **「▶ 立即在 PotPlayer 播放」**。
- **任意链接右键秒播**：在视频卡片或直播间链接上点右键 → **「⚡ 用 LivePot (PotPlayer) 播放此链接」**。

## 隐私与安全

- 仅申请最小权限（`activeTab` + `contextMenus`），不读取任何网页 Cookie 或浏览历史；
- 仅与本机回环地址 `http://127.0.0.1:17866` 通信，零外部服务器、零遥测。
