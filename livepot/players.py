# -*- coding: utf-8 -*-
"""播放后端：虎牙管道、streamlink、yt-dlp 直链/合成、点播缓存与抖音流代理。"""
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

from . import config, netproxy, positions, quality, router

# 最近一次播放的媒体信息（供实时翻译线程读取，不改动 play() 返回值）
_LAST_MEDIA_LOCK = threading.Lock()
_LAST_MEDIA_INFO = {}
_media_ready = threading.Event()


def _set_last_media(stream_url, proxy, platform, quality, route, is_vod_flag,
                    source_url="", headers=None):
    with _LAST_MEDIA_LOCK:
        _LAST_MEDIA_INFO.clear()
        _LAST_MEDIA_INFO.update({
            "stream_url": stream_url,
            "proxy": proxy,
            "platform": platform,
            "quality": quality,
            "route": route,
            "is_vod": bool(is_vod_flag),
            "source_url": source_url,
            "headers": dict(headers) if headers else {},
            "ts": time.time(),
        })
    _media_ready.set()


def get_last_media():
    """线程安全读取最近一次播放的媒体信息副本。"""
    with _LAST_MEDIA_LOCK:
        return dict(_LAST_MEDIA_INFO)


def _ytdlp_format(height):
    """选流格式：在管道可播的编码里取最高码率。

    mpegts 能吃 H.264 和 HEVC，唯独 AV1 会被写成私有流播不了，所以
    统一排除 av01 —— 这样大会员的「1080P 高码率 / 4K HDR」HEVC 档也能被选中，
    而不是被 H.264 优先规则挡在 2.6Mbps 的普通 1080P 上。
    音轨优先 AAC（杜比 ec-3 在管道里兼容性差）。
    """
    hv = f"[height<={height}]" if height else ""
    return (f"bv*[vcodec!^=av01]{hv}+ba[acodec^=mp4a]/"
            f"bv*[vcodec!^=av01]{hv}+ba/"
            f"b[vcodec!^=av01]{hv}")


def _play_huya(url, quality_name, proxy, on_done=None):
    """旧方案验证过的调用方式：签名取流 + ffmpeg 换封装喂 PotPlayer stdin。"""
    if proxy:
        config.log("提示：虎牙为国内平台，已忽略代理，走直连。")
    try:
        stream, info, _q = config.huya.resolve_url(url, quality_name)
    except config.huya.OfflineError:
        raise
    except Exception as exc:
        # 取流失败时逐档降级（HDR/特殊档常常取不到），保证「点了就能看」。
        config.log(f"画质「{quality_name}」取流失败（{exc}），尝试自动降级…")
        try:
            quals, _ = config.huya.list_qualities(url)
        except Exception:
            raise exc
        ordered = sorted(quals, key=lambda q: (q.get("bitrate") or 8000),
                         reverse=True)
        stream = None
        for q in ordered:
            if q["name"] == quality_name:
                continue
            try:
                stream, info, _q = config.huya.resolve_url(url, q["name"])
                config.log(f"已自动降级到「{q['name']}」。")
                break
            except Exception:
                continue
        if stream is None:
            raise exc
    flv_url = stream["url"]
    _set_last_media(
        stream_url=flv_url,
        proxy=None,
        platform="huya",
        quality=stream["quality"],
        route="huya-ffmpeg-pipe",
        is_vod_flag=False,
        source_url=url,
        headers={"User-Agent": config.UA, "Referer": url},
    )
    config.log(f"虎牙线路 {stream['cdn']}，画质 {stream['quality']}，开始取流…")

    def _run():
        cmd = [
            config.FFMPEG, "-hide_banner", "-loglevel", "warning",
            "-rw_timeout", "20000000",
            "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "3",
            "-fflags", "+genpts",
            "-user_agent", config.UA, "-referer", url,
            "-i", flv_url,
            "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
            "-muxdelay", "0.2", "-muxpreload", "0.2",
            "-f", "mpegts", "-mpegts_flags", "+resend_headers", "pipe:1",
        ]
        transport = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL,
                                     creationflags=config.NO_WINDOW)
        player = subprocess.Popen([config.POTPLAYER, "-"], stdin=transport.stdout,
                                  cwd=str(Path(config.POTPLAYER).parent),
                                  creationflags=config.NO_WINDOW)
        transport.stdout.close()
        config.log(f"已拉起 PotPlayer（pid={player.pid}），经标准输入播放（只换封装不转码）。")
        player.wait()
        if transport.poll() is None:
            transport.terminate()
            try:
                transport.wait(timeout=8)
            except subprocess.TimeoutExpired:
                transport.kill()
        config.log("播放结束。")
        if on_done:
            on_done()
        config._play_done.set()

    threading.Thread(target=_run, daemon=True).start()
    return "huya-ffmpeg-pipe"


def _play_streamlink(url, quality_name, proxy, on_done=None, on_error=None):
    cmd = [sys.executable, "-m", "streamlink", url, quality_name,
           "--player", config.POTPLAYER,
           "--stream-segment-threads", "4", "--ringbuffer-size", "32M",
           "--retry-open", "3", "--retry-streams", "2"]
    cmd += quality._streamlink_common(proxy, url)
    if proxy:
        config.log(f"走代理 {proxy}。")
    config.log(f"streamlink 启动：{' '.join(cmd[0:4])} {quality_name} …")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace",
                            creationflags=config.NO_WINDOW)
    _set_last_media(
        stream_url="",
        proxy=proxy,
        platform=router.detect_platform(url),
        quality=quality_name,
        route="streamlink-player",
        is_vod_flag=False,
        source_url=url,
    )
    config.log(f"streamlink pid={proc.pid}，播放期间保持存活。")
    err_tail = []

    def _drain_out():
        try:
            for line in proc.stdout:
                s = line.strip()
                if s:
                    err_tail.append(s)
                    del err_tail[:-12]
        except Exception:
            pass

    threading.Thread(target=_drain_out, daemon=True).start()

    # 后台监控退出
    def _watch():
        proc.wait()
        rc = proc.returncode
        config.log(f"streamlink 退出（code={rc}）。")
        if rc not in (0, None):
            detail = "\n".join(err_tail[-5:])
            if detail:
                config.log(f"streamlink 错误输出：{detail[-400:]}")
            if on_error:
                msg = f"streamlink 异常退出（exit code={rc}）。"
                if detail:
                    msg += f"\n\n{detail[-400:]}"
                on_error(msg)
        if on_done:
            on_done()
        config._play_done.set()
    threading.Thread(target=_watch, daemon=True).start()
    return "streamlink-player"


def _download_vod(url, quality_name, proxy=None, dest=None, stall_timeout=45.0):
    """用 yt-dlp 合并下载到本地缓存文件，返回 Path（内置 45 秒无输出看门狗）。"""
    dest = dest or positions._cache_file(url, quality_name or "best")
    height = None
    m = re.match(r"(\d+)[pP]", quality_name or "")
    if m:
        height = int(m.group(1))
    total = None
    try:
        info = quality._ytdlp_info(url, proxy)
        total = info.get("duration")
    except Exception:
        pass
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-u", "-m", "yt_dlp", "--no-warnings", "--newline",
           "-S", "tbr", "-f", _ytdlp_format(height),
           "-o", str(dest), url]
    cmd += quality._ytdlp_cookie_args()
    if proxy:
        cmd += ["--proxy", proxy]
    config.log(f"缓存到本地：{dest.name}（下载完成后进度条可自由拖动）")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace",
                            creationflags=config.NO_WINDOW)
    last_out = [time.monotonic()]
    stalled = [False]
    done_ev = threading.Event()

    def _watchdog():
        lim = max(5.0, float(stall_timeout))
        while not done_ev.wait(timeout=1.0):
            if proc.poll() is not None:
                return
            if time.monotonic() - last_out[0] >= lim:
                stalled[0] = True
                config.log(f"点播下载超过 {int(lim)} 秒无进度输出，看门狗已自动中止。")
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                return

    threading.Thread(target=_watchdog, name="LivePot-VOD-Watchdog", daemon=True).start()
    last = -10.0
    tail = []
    try:
        for line in proc.stdout:
            last_out[0] = time.monotonic()
            line = line.rstrip()
            if line.startswith("PICKED:"):
                config.log(f"实际选流：{line[7:].strip()}")
                continue
            if line.startswith("[download]"):
                m = re.search(r"(\d+(?:\.\d+)?)%", line)
                if m:
                    pct = float(m.group(1))
                    if pct - last >= 10:
                        last = pct
                        config.log(f"下载中 {pct:.0f}%")
                continue
            if line:
                tail.append(line)
                del tail[:-40]
        rc = proc.wait()
    finally:
        done_ev.set()
    if stalled[0]:
        raise TimeoutError(f"点播下载超过 {int(stall_timeout)} 秒无输出，已中止（可重试或改用边下边播）。")
    if rc != 0 or not dest.exists() or dest.stat().st_size < 1024:
        err = "\n".join(tail)[-600:]
        hint = quality._cookie_error_hint(err)
        if hint:
            config.log(hint)
        raise RuntimeError(f"下载失败（code={rc}）：{err}")
    size_mb = dest.stat().st_size / 1048576
    config.log(f"缓存完成：{dest.name}（{size_mb:.1f} MB"
               + (f"，时长约 {positions._fmt_ms(total * 1000)}" if total else "") + "）")
    return dest


def _play_vod_cache(url, quality_name, proxy=None, on_done=None, force=False, on_error=None):
    """点播缓存模式：先落盘，再用 PotPlayer 打开文件（可拖可续播）。"""

    def _run():
        try:
            dest = _download_vod(url, quality_name, proxy)
        except Exception as exc:
            config.log(f"缓存模式失败：{exc}")
            if force:
                if on_error:
                    on_error(f"点播缓存失败：{exc}")
                if on_done:
                    on_done()
                config._play_done.set()
                return
            config.log("改用管道直接播放（起播快，但不能拖动进度条）。")
            try:
                _play_ytdlp(url, proxy, on_done, quality_name)
            except Exception as exc2:
                config.log(f"管道播放也失败：{exc2}")
                if on_error:
                    on_error(f"点播缓存与管道播放均失败：\n缓存：{exc}\n管道：{exc2}")
                if on_done:
                    on_done()
                config._play_done.set()
            return

        saved = positions._pot_saved_ms(dest)
        if saved > 5000:
            config.log(f"PotPlayer 记着上次看到 {positions._fmt_ms(saved)}，打开后会接着播。")
        # Phase 2：勾选「点播自动导出同名双语 .srt」时，播前生成同名 .srt 让 PotPlayer 自动挂载并时间轴对齐
        try:
            tcfg = config._translate_cfg()
            if tcfg.get("auto_export_srt") and config.asr_engine is not None and config.FFMPEG:
                srt_target = dest.with_suffix(".srt")
                if not srt_target.exists():
                    config.log(f"正在生成同名双语字幕：{srt_target.name}（生成后 PotPlayer 拖动进度条 100% 同步）…")
                    res = config.asr_engine.export_bilingual_srt(
                        str(dest),
                        str(srt_target),
                        cfg=tcfg,
                        ffmpeg_path=config.FFMPEG,
                        mode=tcfg.get("display_mode", "bilingual"),
                        log_fn=config.log,
                    )
                    config.log(f"同名双语字幕已就绪：{srt_target.name}（{res.get('count', 0)} 条，ASR {res.get('asr_sec', 0):.1f}s + 翻译 {res.get('trans_sec', 0):.1f}s）")
                else:
                    config.log(f"复用已有同名双语字幕：{srt_target.name}")
        except Exception as exc:
            config.log(f"自动导出双语字幕失败（不影响播放）：{exc}")
        _set_last_media(
            stream_url=str(dest),
            proxy=None,
            platform=router.detect_platform(url),
            quality=quality_name,
            route="vod-cache-file",
            is_vod_flag=True,
            source_url=url,
        )
        config.log(f"打开本地文件播放：{dest.name}（可直接拖动进度条）")
        player = subprocess.Popen([config.POTPLAYER, str(dest)],
                                  cwd=str(Path(config.POTPLAYER).parent),
                                  creationflags=config.NO_WINDOW)
        player.wait()
        pos = positions._pot_saved_ms(dest)
        if pos > 5000:
            config.log(f"看到 {positions._fmt_ms(pos)}，已记录，下次同档重播会继续。")
            positions.update_history_position(url, quality_name, pos)
        config.log("播放结束。")
        if on_done:
            on_done()
        config._play_done.set()

    threading.Thread(target=_run, daemon=True).start()
    return "vod-cache-file"


def _download_douyin(play_url, dest, duration_ms=0):
    """用 ffmpeg 把抖音直链下载到本地文件（抖音 CDN 校验 UA/Referer，ffmpeg 代持）。"""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.stem + ".part" + dest.suffix)
    if tmp.exists():
        try:
            tmp.unlink()
        except OSError:
            pass
    cmd = [config.FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin",
           "-rw_timeout", "20000000",
           "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
           "-user_agent", config.UA, "-referer", "https://www.douyin.com/",
           "-i", play_url, "-c", "copy", "-movflags", "+faststart",
           "-progress", "pipe:1", "-y", str(tmp)]
    config.log("开始缓存抖音视频 …")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, creationflags=config.NO_WINDOW)
    total = float(duration_ms) / 1000.0 if duration_ms else 0.0
    if total <= 1 or total > 3600:  # 抖音的 duration 字段单位不稳定，离谱值就只显示已缓存时长
        total = 0.0
    step = 20
    last = -step
    try:
        for line in proc.stdout:
            line = line.strip()
            if not line.startswith("out_time="):
                continue
            t = line.split("=", 1)[1]
            try:
                h, m, s = t.split(":")
                sec = int(h) * 3600 + int(m) * 60 + float(s)
            except ValueError:
                continue
            pct = (sec / total * 100) if total else 0
            if pct - last >= step:
                last = pct
                config.log(f"缓存中 {pct:.0f}%（已 {positions._fmt_ms(sec * 1000)}"
                           + (f" / {positions._fmt_ms(total * 1000)}" if total else "") + "）")
        proc.wait(timeout=600)
    except Exception:
        if proc.poll() is None:
            proc.terminate()
        raise
    err = ""
    try:
        err = (proc.stderr.read() or "").strip()
    except Exception:
        pass
    if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size < 50_000:
        raise RuntimeError(f"下载失败（code={proc.returncode}）：{err[-400:]}")
    if dest.exists():
        try:
            dest.unlink()
        except OSError:
            pass
    tmp.replace(dest)
    size_mb = dest.stat().st_size / 1024 / 1024
    config.log(f"缓存完成：{dest.name}（{size_mb:.1f} MB）")
    return dest


def _play_douyin(url, quality_name, proxy=None, on_done=None, on_error=None):
    """抖音视频：浏览器抓直链 → 本地流代理 → PotPlayer（可拖进度条、不用等下载）。"""

    def _run():
        try:
            target_url = url
            if hasattr(config.douyin_mod, "is_profile_or_collection") and config.douyin_mod.is_profile_or_collection(target_url):
                target_url = config.douyin_mod.resolve_latest_video(target_url)
                config.log(f"已从抖音主页/合集解析最新视频：{target_url}")
            play_url, meta, label = config.douyin_mod.resolve(target_url, quality_name or "best")
            config.log(f"抖音视频：{meta.get('title') or '(无标题)'}｜{meta.get('author') or ''}"
                       f"｜选中 {label}")
        except Exception as exc:
            config.log(f"抖音解析失败：{exc}")
            if on_error:
                on_error(f"抖音视频解析失败：{exc}")
            if on_done:
                on_done()
            config._play_done.set()
            return

        try:
            local = netproxy._proxied(play_url)
        except Exception as exc:
            config.log(f"本地流代理启动失败：{exc}，改为直接播放直链。")
            local = play_url
        _set_last_media(
            stream_url=local,
            proxy=None,
            platform="douyin",
            quality=label or quality_name or "best",
            route="douyin-proxy",
            is_vod_flag=True,
            source_url=url,
        )
        config.log("交给 PotPlayer 播放（本地代理转发，进度条可拖动）")
        started = time.time()
        player = subprocess.Popen([config.POTPLAYER, local],
                                  cwd=str(Path(config.POTPLAYER).parent),
                                  creationflags=config.NO_WINDOW)
        player.wait()
        if time.time() - started < 5:
            config.log("PotPlayer 很快就退出了：直链可能已过期，重新点一次播放即可（每次都会重新取链）。")
        config.log("播放结束。")
        if on_done:
            on_done()
        config._play_done.set()

    threading.Thread(target=_run, daemon=True).start()
    return "douyin-proxy"


def _play_ytdlp(url, proxy, on_done=None, quality_name=None):
    """yt-dlp 取直链。DASH（音视频分离）时用 ffmpeg 合成 mpegts 管道喂 PotPlayer。"""
    height = None
    m = re.match(r"(\d+)[pP]", quality_name or "")
    if m:
        height = int(m.group(1))
    cmd = [sys.executable, "-m", "yt_dlp", "-g", "--no-warnings",
           "-S", "tbr",
           "--print", "PICKED:%(format_id)s %(height)sp %(vcodec)s %(tbr)skbps",
           "-f", _ytdlp_format(height), url]
    cmd += quality._ytdlp_cookie_args()
    if proxy:
        cmd += ["--proxy", proxy]
    config.log("yt-dlp 取直链 …")
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=240,
                          creationflags=config.NO_WINDOW)
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        hint = quality._cookie_error_hint(err)
        if hint:
            config.log(hint)
        raise RuntimeError(f"yt-dlp 失败：{err[-600:]}")
    for line in (proc.stdout or "").splitlines():
        if line.startswith("PICKED:"):
            config.log(f"实际选流：{line[7:].strip()}")
    urls = [l.strip() for l in proc.stdout.splitlines() if l.strip().startswith("http")]
    if not urls:
        raise RuntimeError("yt-dlp 未返回直链。")

    if len(urls) >= 2:
        v_url, a_url = urls[0], urls[1]
        origin = "{0.scheme}://{0.netloc}/".format(urllib.parse.urlparse(url))
        _set_last_media(
            stream_url=a_url,
            proxy=proxy,
            platform=router.detect_platform(url),
            quality=quality_name or "best",
            route="ytdlp-ffmpeg-mux",
            is_vod_flag=router.is_vod(url),
            source_url=url,
            headers={"User-Agent": config.UA, "Referer": origin},
        )
        config.log("音视频分离，用 ffmpeg 合成后经标准输入播放（只换封装不转码）。")

        def _run():
            cmd2 = [config.FFMPEG, "-hide_banner", "-loglevel", "warning",
                    "-rw_timeout", "20000000",
                    "-reconnect", "1", "-reconnect_streamed", "1",
                    "-reconnect_delay_max", "5", "-fflags", "+genpts",
                    "-user_agent", config.UA, "-referer", origin, "-re", "-i", v_url,
                    "-user_agent", config.UA, "-referer", origin, "-re", "-i", a_url,
                    "-map", "0:v:0", "-map", "1:a:0?", "-c", "copy",
                    "-f", "mpegts", "-mpegts_flags", "+resend_headers", "pipe:1"]
            transport = subprocess.Popen(cmd2, stdin=subprocess.DEVNULL,
                                         stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL,
                                         creationflags=config.NO_WINDOW)
            player = subprocess.Popen([config.POTPLAYER, "-"], stdin=transport.stdout,
                                      cwd=str(Path(config.POTPLAYER).parent),
                                      creationflags=config.NO_WINDOW)
            transport.stdout.close()
            config.log(f"已拉起 PotPlayer（pid={player.pid}），经标准输入播放。")
            player.wait()
            if transport.poll() is None:
                transport.terminate()
                try:
                    transport.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    transport.kill()
            config.log("播放结束。")
            if on_done:
                on_done()
            config._play_done.set()

        threading.Thread(target=_run, daemon=True).start()
        return "ytdlp-ffmpeg-mux"

    direct = urls[0]
    _set_last_media(
        stream_url=direct,
        proxy=proxy,
        platform=router.detect_platform(url),
        quality_name=quality_name or "best",
        route="ytdlp-direct",
        is_vod_flag=router.is_vod(url),
        source_url=url,
    )
    config.log("取到直链，交给 PotPlayer 播放。")
    player = subprocess.Popen([config.POTPLAYER, direct], cwd=str(Path(config.POTPLAYER).parent),
                              creationflags=config.NO_WINDOW)

    def _watch():
        player.wait()
        config._play_done.set()

    threading.Thread(target=_watch, daemon=True).start()
    return "ytdlp-direct"


def play(url, quality_name, proxy=None, on_done=None, on_error=None):
    """按优先级尝试播放，返回最终使用的路线字符串。失败抛异常。"""
    if not config.POTPLAYER:
        raise RuntimeError("未找到 PotPlayer，请确认安装路径或写入 config.json。")
    url = router.normalize_url(url)
    platform = router.detect_platform(url)
    config._play_done.clear()
    _media_ready.clear()

    if quality_name in ("smart", "智能"):
        quality_name, why = quality.pick_smart(url, proxy)
        config.log(f"智能选档：{why}")

    def _finish_play(route):
        try:
            pos_ms = 0
            if router.is_vod(url) and route == "vod-cache-file":
                pos_ms = positions._pot_saved_ms(positions._cache_file(url, quality_name or "best"))
            positions.record_history(
                url=url,
                quality=quality_name or "best",
                platform=platform,
                route=route,
                proxy=bool(proxy),
                position_ms=pos_ms,
            )
        except Exception:
            pass
        return route

    if router.is_vod(url):
        if platform == "douyin" and config.douyin_mod is not None:
            try:
                return _finish_play(_play_douyin(url, quality_name, proxy, on_done, on_error=on_error))
            except Exception as exc:
                config.log(f"抖音直取失败（{exc}），改走 yt-dlp。")
        mode = str(config._load_config().get("vod_mode") or "cache").lower()
        if mode == "cache":
            return _finish_play(_play_vod_cache(url, quality_name, proxy, on_done, on_error=on_error))
        try:
            return _finish_play(_play_ytdlp(url, proxy, on_done, quality_name))
        except Exception as exc:
            config.log(f"yt-dlp 直链失败：{exc}，改用 streamlink 重试。")
            return _finish_play(_play_streamlink(url, quality_name, proxy, on_done, on_error=on_error))

    if platform == "huya":
        try:
            return _finish_play(_play_huya(url, quality_name, proxy, on_done))
        except config.huya.OfflineError:
            raise
        except Exception as exc:
            config.log(f"虎牙旧方案失败：{exc}，改用 streamlink 重试。")
            try:
                return _finish_play(_play_streamlink(url, quality_name, proxy, on_done, on_error=on_error))
            except Exception as exc2:
                config.log(f"streamlink 失败：{exc2}，改用 yt-dlp 兜底。")
                return _finish_play(_play_ytdlp(url, proxy, on_done, quality_name))
    else:
        try:
            return _finish_play(_play_streamlink(url, quality_name, proxy, on_done, on_error=on_error))
        except Exception as exc:
            config.log(f"streamlink 失败：{exc}，改用 yt-dlp 兜底。")
            return _finish_play(_play_ytdlp(url, proxy, on_done, quality_name))
