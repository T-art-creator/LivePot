<div align="center">

# LivePot

**Send any live stream or video straight to a finely tuned PotPlayer in one click.**

*Huya · Bilibili · Douyu · Douyin · YouTube · Twitch · Generic 3rd-Party Web Sniffer · PotPlayer / mpv Dual Engine · Auto-Hide Fullscreen HUD · Chrome/Edge Extension 2.0 · 1-Click Auto-FFmpeg & SHA-256 Self-Updater · Lossless Recording · 4-Platform Danmaku · Offline/LLM Bilingual Captions*

[![Version](https://img.shields.io/badge/version-v3.4.1-2563EB?style=flat-square)](CHANGELOG.md)
[![CI](https://github.com/T-art-creator/LivePot/actions/workflows/ci.yml/badge.svg)](https://github.com/T-art-creator/LivePot/actions/workflows/ci.yml)
[![Release](https://github.com/T-art-creator/LivePot/actions/workflows/release.yml/badge.svg)](https://github.com/T-art-creator/LivePot/releases)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-0078D6?style=flat-square&logo=windows)](README.en.md)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)](requirements.txt)
[![Tests](https://img.shields.io/badge/unit%20tests-67%20passed-16A34A?style=flat-square)](tests/test_livepot.py)
[![License](https://img.shields.io/badge/license-MIT-64748B?style=flat-square)](LICENSE)

[**中文**](README.md) · [**English**](README.en.md) · [**Changelog**](CHANGELOG.md) · [**Contributing**](CONTRIBUTING.md)

</div>

---

## Why LivePot?

Watching streams and long videos in a web browser wastes CPU/RAM on bloated web UIs, forces lower bitrates, drops frames in fullscreen, and locks you out of native GPU rendering (**LAV D3D11 hardware decode, NVIDIA RTX Video Super Resolution, madVR**).

**LivePot** combines multi-platform extraction, instant seekable streaming, PotPlayer hardware-acceleration tuning, real-time bilingual AI captions, 4-platform live danmaku overlays, and zero-transcode recording in a 100% local Windows desktop app — no cloud, no accounts, no telemetry.

| Dimension | Web Browser | Raw `streamlink` / `yt-dlp` CLI | **LivePot v3.4.1** |
|---|---|---|---|
| **Paste-to-Play Speed** | Heavy web page load & ads (3–8s) | Manual commands every time | **⚡ `Alt+Shift+P` Extension / 1-Click Paste & Play** (Bilibili `0.2s`, cookie-free Douyin `1.1s`, `1.5s` PotPlayer reuse) |
| **Player & HW Decode** | Software decode / browser throttling | Manual PotPlayer/LAV/mpv setup | **PotPlayer / `mpv` Dual-Engine** + 1-Click LAV D3D11 HW decode, 800ms probe, 4K/HDR, madVR & RTX VSR |
| **Setup & Updates** | N/A | Manual PATH & binary updates | **1-Click Auto-FFmpeg Installer** (`--install-ffmpeg`) + **SHA-256 Verified Self-Updater** + Scoop/Winget manifests |
| **Fullscreen Controls** | Popups & tab switching | Alt+Tab to terminal | **Auto-hiding top-edge Fullscreen HUD Bar** (captions/danmaku/recording/channel-surf/`📸` screenshot to clipboard) |
| **Foreign Streams & VODs** | No live translation | None | **Fullscreen-persistent bilingual overlay** (8-thread Whisper, 0ms warm start, 500-line searchable history & `.srt` export) |
| **Danmaku & Recording** | Laggy DOM / no native lossless rec | Extra scripts required | **4-platform translucent overlay + `-c copy` `.ts/.mp4` + synced scrolling `.ass` + auto-record on go-live** |
| **Obscure Sites & Co-Stream** | Stuck in web player | Fails on unknown websites | **3-tier generic web video sniffer + `/hls` anti-hotlink proxy** + 50%/50% side-by-side split-screen |

---

## Screenshots

<p align="center">
  <img src="docs/screenshots/main_dark.png" alt="LivePot v3.3.0 Dark Theme Main Window" width="92%">
</p>

<details>
<summary><b>More screenshots: Fullscreen Triple Overlays (HUD + Captions + Danmaku) / PotPlayer Tuner / Light Theme</b></summary>

#### 1. Fullscreen PotPlayer Triple Overlay Showcase (Auto-Hide Top HUD Bar + Bilingual Captions + 4-Platform Danmaku)
<p align="center">
  <img src="docs/screenshots/overlays_demo.png" alt="Fullscreen HUD Bar, Bilingual Captions and Live Danmaku Overlays" width="92%">
</p>

#### 2. PotPlayer GPU Decode, Quality & Low-Latency Tuner (0–100 Health Score + Safe Auto-Backup & 1-Click Restore)
<p align="center">
  <img src="docs/screenshots/tuner_dark.png" alt="PotPlayer Tuner Center" width="84%">
</p>

#### 3. High-DPI Light Theme (`Ctrl+D` live switch)
<p align="center">
  <img src="docs/screenshots/main_light.png" alt="LivePot Light Theme" width="92%">
</p>

</details>

---

## Architecture

```mermaid
flowchart LR
    U["Chrome/Edge Extension 2.0 (Alt+Shift+P)<br/>Paste URL / Global Hotkey Ctrl+Alt+P"] --> R["Smart Router & Local Bridge<br/>router.py + bridge.py (127.0.0.1:17866)"]
    R -->|"Huya Live"| H["Signed Huya Stream<br/>huya.py + Low-Latency -c copy Pipe"]
    R -->|"Bilibili/Douyu/Douyin/Twitch Live"| SL["In-Process Streamlink<br/>HLS Low-Latency Edge"]
    R -->|"Bilibili/YouTube VOD"| QD["Direct Bilibili API 0.2s / yt-dlp<br/>AV1 Excluded · Multi-P Embedded"]
    R -->|"Douyin Video / Profile"| DY["Pure-HTTP 1.1s Extractor<br/>Warm Edge Pool Fallback"]
    R -->|"Any 3rd-Party Website"| SN["3-Tier Generic Web Sniffer<br/>web_sniffer.py (Direct → HTTP/iframe → Headless Edge)"]
    QD -->|"Instant Stream Mode"| NP["Local Proxy 127.0.0.1<br/>MPEG-DASH .mpd · /hls Anti-Hotlink Rewrite · 1MB Pre-Buffer"]
    DY --> NP
    SN --> NP
    QD -->|"Offline Cache Mode"| DL["8-Thread Range Downloader<br/>-c copy Remux + Resume"]
    H --> POT["PotPlayer 2026<br/>1.5s Window Reuse · LAV D3D11 HW Decode · 50/50 Split-Screen"]
    SL --> POT
    NP --> POT
    DL --> POT
    POT -.-> HUD["Auto-Hide Fullscreen HUD Bar<br/>hud_bar.py · Channel-Surf / Captions / Danmaku / Record"]
    POT -.-> CAP["Bilingual Live Captions<br/>8-Thread Whisper + Ollama/API/Argos · 250ms Fullscreen Topmost"]
    POT -.-> DM["4-Platform Live Danmaku<br/>Filter/Throttle/Click-Through + Scrolling .ass Recorder"]
    POT -.-> REC["Lossless Recorder<br/>ffmpeg -c copy .ts / .mp4 · Auto-Record on Go-Live"]
```

---

## Quick Start

### Option A: Ready-to-Run Portable Bundles (Zero-Friction Setup)

Download from [Releases](../../releases) and double-click `LivePot.exe` — if `ffmpeg` is missing, LivePot offers a **1-click automatic download & verification into `tools\`** (all portable zips include `browser-extension/` and verified `SHA256SUMS.txt`):
- **`LivePot-portable-win64.zip` (~181 MB)**: Full offline edition (includes local Whisper ASR & Playwright fallback).
- **`LivePot-lite-win64.zip` (~50 MB)**: Lightweight 1-second-startup edition (full playback, PotPlayer/mpv dual engine, pure-HTTP generic web sniffer, fullscreen HUD bar, auto-ffmpeg installer, lossless recording & tray hotkey).
- **`LivePot-browser-extension.zip`**: Standalone Chrome / Edge Manifest V3 extension bundle.

### Option B: Scoop / Winget Package Managers

Ready-to-use manifests live in [packaging/](packaging/):

```powershell
scoop install https://raw.githubusercontent.com/T-art-creator/LivePot/main/packaging/scoop/livepot.json
scoop install https://raw.githubusercontent.com/T-art-creator/LivePot/main/packaging/scoop/livepot-lite.json
```

### Option C: Run from Source

Requirements: **Python 3.10+**, [PotPlayer](https://potplayer.daum.net/), and [ffmpeg](https://www.gyan.dev/ffmpeg/builds/).

```powershell
git clone https://github.com/T-art-creator/LivePot.git
# Gitee mirror: git clone https://gitee.com/Mr_Tangtang/LivePot.git
cd LivePot
pip install -r requirements.txt
python LivePot.pyw
```

---

## 1-Click PotPlayer Quality & Low-Latency Tuner

Click **🎛 播放器调优** in the GUI or run via CLI:

```powershell
python LivePot.pyw --tune-pot status       # Audit PotPlayer + LAV + Renderer (0–100 score)
python LivePot.pyw --tune-pot balanced     # D3D11 GPU decode + 800ms network analysis + 256MB buffer
python LivePot.pyw --tune-pot lowlatency   # 500ms probe + HLS live edge + disable hover seek probes
python LivePot.pyw --tune-pot quality      # 512MB 4K/HDR anti-stutter buffer + D3D11 UHD decode
python LivePot.pyw --tune-pot restore      # 1-click restore original PotPlayer INI & LAV registry
```

- Automatically preserves PotPlayer's exact `UTF-16LE BOM` encoding and never touches `[RememberFiles]` or personal history.
- Automatically creates permanent first-run backups (`PotPlayerMini64.ini.livepot.orig.bak` & `cache\lav_orig_backup.json`).
- Includes an in-app 3-step guide to enable **NVIDIA RTX Video Super Resolution (VSR)** & **D3D11 HDR** inside PotPlayer `F5`.

---

## CLI Reference

| Flag | Description |
|---|---|
| `--url URL` | Live room or video URL (handles share texts, tracking params, and fragments) |
| `--quality NAME` | Tier name (`best`, `smart`, `1080P`, `2160P`, `原画`…) |
| `--vod-mode {stream,cache,pipe}` | `stream` instant seekable MPEG-DASH with cache-first resume (default) / `cache` 8-thread download + resume / `pipe` fallback |
| `--tune-pot [mode]` | PotPlayer audit & tuning: `status` / `balanced` / `lowlatency` / `quality` / `restore` |
| `--proxy` | Route overseas platforms through `127.0.0.1:7890` |
| `--translate` | Real-time EN/JA/KO→ZH bilingual overlay (`--source-lang`, `--translate-preset`, `--subtitle-mode`) |
| `--srt-out FILE` | Export timeline-aligned UTF-8-SIG bilingual `.srt` |
| `--danmaku` | 4-platform topmost live danmaku overlay (`--danmaku-out` for scrolling `.ass` / `.txt`) |
| `--record [PATH]` | Lossless (`ffmpeg -c copy`) live `.ts` recording (`--record-mp4` for lossless `.mp4`) |
| `--part N` / `--auto-next` / `--part-end M` | Bilibili multi-P & bangumi episode selection and auto-advance |
| `--queue-file FILE` | Sequentially play a mixed cross-platform playlist |
| `--sniff URL` | Run the 3-tier generic web video sniffer on any third-party webpage and list playable streams |
| `--player {potplayer,mpv}` | Choose player backend: `potplayer` (default) or open-source `mpv` (`--hwdec=auto-safe`) |
| `--seek TIME` / `--chapter N` | Jump directly to a timestamp (`03:25`) or Bilibili/YouTube video chapter index |
| `--install-ffmpeg` / `--self-update` | Auto-download & verify `ffmpeg` into `tools\` / SHA-256 verified in-place self-upgrade |
| `--split URL1 URL2` | Side-by-side esports dual-view: launches two PotPlayer/mpv windows snapped 50%/50% across work area |
| `--check-update` | Check GitHub / Gitee for a newer LivePot release |
| `--doctor` / `--bench` / `--diagnose` / `--stats` | 17-item health check (incl. mpv) / 7-route latency bench / hardware report / storage stats |
| `--check-login` / `--clean-cache` | Verify Bilibili premium cookie / clean media cache |
| `--export-favs FILE` / `--import-favs FILE` | Backup & deduplicated batch import of favorites (JSON/TXT) |

---

## Build Portable Bundles & Run Tests

```powershell
# Run 67 zero-network offline unit tests
python -X utf8 -m unittest discover -s tests -v

# Build Windows portable zip bundles
powershell -ExecutionPolicy Bypass -File build\build_exe.ps1 -Zip         # Full ~181 MB
powershell -ExecutionPolicy Bypass -File build\build_exe.ps1 -Lite -Zip   # Lite ~50 MB
```

---

## Privacy, License & Disclaimer

- **Privacy**: `cookies.txt`, `config.json`, `favorites.json`, `history.json`, and `run.log` stay strictly local and git-ignored; logs auto-redact signed URL parameters and cookies. Zero telemetry.
- **License**: MIT — see [LICENSE](LICENSE). The Huya signing routine in `huya.py` is ported from [streamlink](https://github.com/streamlink/streamlink) (BSD-2-Clause). ffmpeg and PotPlayer are not distributed by this project.
- **Disclaimer**: For personal viewing only. LivePot provides no content and does not bypass paywalls or DRM. Please respect each platform's terms of service.
