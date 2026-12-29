# LivePot

[中文](README.md) · **English**

Paste a link, pick a quality, watch it in PotPlayer. Live rooms and videos, one tool.

Windows · Python + tkinter · no cloud, no account system, everything stays on your machine.

```
link ──┬─ Huya             → signed stream URLs + ffmpeg remux → PotPlayer pipe
       ├─ Bilibili/Douyu/Douyin/YouTube/Twitch → streamlink → PotPlayer
       └─ Bilibili videos & bangumi, YouTube videos → yt-dlp caches to cache\ → PotPlayer opens the file
```

## Features

| Capability | Notes |
|---|---|
| Live rooms | Huya, Bilibili, Douyu, Douyin, YouTube, Twitch (Kuaishou via yt-dlp fallback) |
| Videos & Queue | Bilibili videos (multi-P picker & auto-next), bangumi (`ep`/`ss`), YouTube, and cross-platform custom playlists (`--queue-file` / GUI dialog) |
| Douyin videos | Paste `www.douyin.com/video/<id>`, `?modal_id=` / `?vid=` / `/note/` URLs, or a user/collection page; Tier-1 pure-HTTP extractor resolves 1080P/720P in **~1.1s with no browser** (with warm Edge pool fallback) and plays via a RAM pre-buffered seekable proxy |
| Quality picker | Auto / Smart (picks from your bandwidth and hardware) / explicit tiers (1080P, 4K, 60fps…) |
| Bilibili premium | Scan-to-login; unlocks 1080P high-bitrate, 60fps, 4K and Dolby tiers |
| Seekable playback | 3 VOD modes: `stream` default (local MPEG-DASH `.mpd` ~2–3s instant seekable playback, automatically reuses existing local cache + resume), 8-thread `cache` (offline download + resume), and `pipe` fallback |
| Resume | Remembers where you stopped and picks up there next time |
| Favorites & History | Save rooms with groups/search, JSON/TXT batch import & export (auto URL extraction & dedupe), plus last-30 history (`history.json`) with resume position |
| Share text, tray & hotkey | Paste messy mobile share text directly; zero-dependency Win32 system tray + global `Ctrl+Alt+P` hotkey to play clipboard URL |
| Diagnostics & Bench | `--diagnose`, `--doctor` (16-item check incl. CUDA & Ollama), `--bench` (7-route millisecond latency bench), `--stats`, `--clean-cache`, live radar & background go-live tray monitor |
| Lossless Recording | Zero-transcode (`ffmpeg -c copy`) crash-safe `.ts` live recording + lossless `.mp4` remux (`--record` / GUI button), auto-pairing PotPlayer scrolling `.ass` danmaku |
| Modern UI & High-DPI | Per-Monitor DPI v2 crisp scaling on 2K/4K screens, live Dark/Light theme toggle (`Ctrl+D`) with native Windows 11 dark titlebar, plus `F5` / `Ctrl+Enter` / `Ctrl+R` shortcuts |
| Automated Tests & CI | 47 zero-network unit tests (`python -m unittest discover -s tests -v`) + Windows GitHub Actions CI & full/lite portable zip releases |
| Real-time captions (EN/JA/KO→ZH) | Works on live rooms and videos: `faster-whisper` (local-first + memory cache + prewarm + CUDA fast-skip) + 4-tier fallback + **fullscreen-persistent** topmost bilingual overlay with 500-line searchable history & `.srt`/`.txt` export |
| Live danmaku overlay | **Fullscreen-persistent** topmost right-docked translucent chat overlay for Bilibili, Douyin, Douyu (zero-dep WSS) & Huya live streams with keyword/regex filter, anti-flood throttling, persistent geometry, `.ass`/`.txt` recording, and click-through |

## Requirements

| Component | Purpose |
|---|---|
| Python 3.10+ | runs the tool |
| PotPlayer | the player |
| ffmpeg / ffprobe | remuxing, muxing |

```powershell
pip install -r requirements.txt
```

Put `ffmpeg.exe` / `ffprobe.exe` next to the program in `tools\`, or pick them in the first-run dialog.
PotPlayer is auto-detected from the usual install locations.

## Usage

```powershell
python LivePot.pyw                                     # GUI
python LivePot.pyw --url https://www.huya.com/660000 --quality 自动
python LivePot.pyw --url https://www.bilibili.com/video/BV1GJ411x7h7 --quality 1080P
python LivePot.pyw --url https://www.twitch.tv/someone --proxy
python LivePot.pyw --diagnose --out report.md
python LivePot.pyw --check-login
python LivePot.pyw --url https://live.bilibili.com/21622808 --translate
```

### Bilibili premium (大会员)

The tool never asks for your password. It uses a browser session or a QR login:

1. Click **扫码登录** in the GUI and confirm with the Bilibili mobile app — `cookies.txt` is written for you;
2. or drop an exported `cookies.txt` (Netscape format) next to the program and click **选 cookies.txt**;
3. click **验证登录** — you should see `已登录：<name>（Lv5），大会员有效`;
4. fetch the quality list again; premium tiers now appear, e.g. `1080P · 60帧 · 高码率 · 8Mbps`.

> Chromium-based browsers (Edge/Chrome 127+) encrypt cookies with app-bound keys, so direct browser
> extraction usually fails. QR login or `cookies.txt` is the reliable path.

## CLI flags

| Flag | Meaning |
|---|---|
| `--url` | live room or video URL |
| `--quality` | tier name, default `best`; accepts `smart`/`智能`, `1080P`, `蓝光4M`, `原画`… |
| `--proxy` | use `127.0.0.1:7890` (overseas platforms) |
| `--diagnose [--out FILE]` | write a redacted hardware/network report |
| `--doctor [--out FILE]` | run 16-item environment/dependency/CUDA/Ollama/Argos/cache health check |
| `--bench [--out FILE]` | concurrently benchmark latency (ms) across domestic platforms, Douyu WSS, local proxy & YouTube |
| `--stats` | print favorites count, recent platform breakdown, and `cache\` / `recordings\` disk usage |
| `--clean-cache` | remove cached media/subtitle files while keeping translation cache |
| `--part N` | select episode/part index (1-based) for Bilibili multi-P videos & bangumi |
| `--auto-next` | automatically advance through remaining parts/episodes (optionally up to `--part-end M`) |
| `--queue-file FILE` | sequentially play a mixed cross-platform list of URLs / share texts from a text file |
| `--record [PATH]` | lossless (`ffmpeg -c copy`) live recording to `.ts` (default `recordings\`; add `--record-mp4` for lossless `.mp4`) |
| `--check-login` | check the Bilibili session and premium status (exit 0/3) |
| `--vod-mode {stream,cache,pipe}` | how videos play: `stream` local MPEG-DASH instant seekable playback with cache-first resume (default) / `cache` 8-thread offline download + resume / `pipe` stdin stream fallback |
| `--translate` | enable real-time EN/JA/KO→ZH captions in a topmost borderless overlay window |
| `--danmaku` | open right-docked topmost live danmaku overlay (Bilibili, Douyin, Douyu & Huya; add `--danmaku-out` for `.ass`/`.txt`) |
| `--srt-out FILE` | export timeline-aligned bilingual `.srt` (offline for VOD so PotPlayer auto-loads with seek sync; live recorder with `--translate`) |
| `--subtitle-mode {bilingual,zh,en}` | caption display/export mode (`bilingual` / `zh` / `en`) |
| `--translate-preset {fast,balanced,accurate}` | translation quality preset (`fast` / `balanced` / `accurate`) |
| `--source-lang {en,ja,ko,auto}` | caption source language (`en` default / `ja` / `ko` / `auto`) |
| `--export-favs FILE` | export favorites to a JSON backup or TXT URL list |
| `--import-favs FILE` | batch-import favorites from JSON or TXT (auto-normalizes & deduplicates) |
| `--force-new` | bypass single-instance check and open a second GUI window |

## Videos: cache mode and resume

PotPlayer cannot seek in a pipe (stdin) stream — there is no timeline to jump around in. Since 0.3.0
LivePot lets yt-dlp merge the video into a file under `cache\` and then opens that file, so play/pause,
scrubbing and speed control all behave normally.

- Switch modes in the GUI (`极速秒开（边播可拖）` / `先下载（离线缓存+续播）` / `边下边播（管道兜底）`) or with `--vod-mode {stream,cache,pipe}`. All PotPlayer launches pass `/new` so PotPlayer 2026 single-instance mode never throws a `[-]` pipe error.
- The cache file is named `platform_quality_hash.mp4`; replaying the same link and quality reuses it.
- Resume needs no setup: PotPlayer remembers the position of each file it played
  (`RememberPosition=1`, stored in the `[RememberFiles]` section of `PotPlayerMini64.ini`).
  LivePot prints the saved position before opening and the new one after you close.
- Close the player normally (the × button). Killing the process means PotPlayer never writes the position back.
- Delete `cache\` whenever you want the disk space back.

## Real-time EN→ZH captions & zero-code Ollama setup

- Check **实时翻译（英→中）** in the GUI or pass `--translate` on the CLI to open a topmost borderless bilingual overlay window (works across live streams and videos).
- Translation uses a **4-tier automatic fallback**: `ollama` (local) → `http` (OpenAI-compatible API) → `argos` (offline CPU fallback) → `none` (English-only).
- **Zero-code Ollama integration**: Ollama is not required out of the box (offline `argos` works automatically). If you install Ollama later and pull a model (e.g. `ollama pull qwen2.5:7b-instruct`), **no code changes are needed** — simply enter your `ollama_url` (default `http://127.0.0.1:11434`) in **翻译设置…** and click **测试后端** to verify automatic detection.
- **Stability guards (0.5.1+)**: 45-second watchdogs for quality fetching and stalled VOD downloads, 20-second translator init cap with local `cache/argos_ready.json` readiness cache, and single-instance old-process detection on GUI startup.
- **Phase 2 upgrades (0.6.0+)**: offline/auto bilingual `.srt` export (UTF-8-SIG, exact Whisper timestamps for 100% PotPlayer seek sync), `fast`/`balanced`/`accurate` presets, built-in + custom glossary, persistent overlay geometry/font/mode, bilingual/zh/en toggle, copy-last-line, and 50-line history drawer.

## Architecture & Portable Build (2.3.0)

LivePot `2.3.0` is organized into the 12-submodule `livepot/` package (`config`, `router`, `env`, `quality`, `netproxy`, `positions`, `players`, `asr`, `cli`, `gui`, `theme`, `__init__`) plus dedicated feature modules (`huya.py`, `douyin.py`, `danmaku.py`, `recorder.py`, `asr_engine.py`, `caption_window.py`, `live_radar.py`, `win_tray.py`), while `LivePot.pyw` stays a thin backward-compatible entrypoint.

Build ready-to-run Windows portable bundles (full offline edition ~190 MB, or `-Lite` edition ~50 MB without local AI/Playwright):

```powershell
powershell -ExecutionPolicy Bypass -File build\build_exe.ps1 -Zip         # LivePot-portable-win64.zip
powershell -ExecutionPolicy Bypass -File build\build_exe.ps1 -Lite -Zip   # LivePot-lite-win64.zip
```

Drop `ffmpeg.exe` into the `tools\` folder next to `LivePot.exe` and double-click to launch (pass `-OneFile` if you specifically want a single-file executable).

## Privacy

- `cookies.txt` is a login credential; it stays on your machine and is git-ignored.
- `run.log` is sanitized before writing: signed URL parameters (`wsSecret`, `anti_code`…) and cookie
  values become `<redacted>`.
- Diagnostics contain neither cookies nor playable signed URLs.
- The tool reports nothing anywhere; it only talks to the platforms you ask it to play.

## License

MIT — see [LICENSE](LICENSE). The Huya signing routine in `huya.py` is ported from
[streamlink](https://github.com/streamlink/streamlink) (BSD-2-Clause); details are in the LICENSE file.
ffmpeg and PotPlayer are not distributed by this project.

## Disclaimer

For personal viewing only. This project provides no content and does not bypass paywalls or copyright
protection. Follow the terms of service of each platform.
