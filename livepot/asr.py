# -*- coding: utf-8 -*-
"""实时翻译第二路音频源解析、字幕控制器启动与点播双语 SRT 导出。"""
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path

from . import config, netproxy, players, positions, quality, router


def resolve_caption_source(media_info=None, tcfg=None):
    """按平台策略解析独立第二路音频流地址（复用既有取流/代理逻辑，不动主播放链路）。

    - 抖音（直播/视频）：必须走本地流代理 _proxied()
    - 虎牙：签名直链有时效，起翻译前重新 resolve 一次
    - streamlink 路线（B站/抖音/Twitch/YouTube 直播）：通过 streamlink --json 取直链与请求头
    - 点播缓存 / yt-dlp：直接复用本地文件或音轨直链，并标记 realtime=True
    """
    info = dict(media_info) if media_info else players.get_last_media()
    if not info:
        raise RuntimeError("尚未获取到播放地址。")
    tcfg = tcfg or config._translate_cfg()
    lower_q = bool(tcfg.get("lower_quality_audio"))
    platform = info.get("platform") or ""
    route = info.get("route") or ""
    source_url = info.get("source_url") or ""
    stream_url = info.get("stream_url") or ""
    proxy = info.get("proxy")
    qual = info.get("quality") or "best"
    headers = dict(info.get("headers") or {})
    is_vod_flag = bool(info.get("is_vod"))

    if platform == "huya" and source_url and not is_vod_flag:
        q_target = qual
        if lower_q:
            try:
                quals, _ = config.huya.list_qualities(source_url)
                valid = [q for q in quals if "hdr" not in (q.get("name") or "").lower()]
                if valid:
                    valid.sort(key=lambda q: q.get("bitrate") or 999999)
                    q_target = valid[0]["name"]
            except Exception:
                pass
        stream, _hi, _q = config.huya.resolve_url(source_url, q_target)
        return {
            "stream_url": stream["url"],
            "proxy": None,
            "headers": {"User-Agent": config.UA, "Referer": source_url},
            "realtime": False,
        }

    if route == "douyin-proxy":
        u = stream_url
        if u and "127.0.0.1" not in u and "localhost" not in u:
            u = netproxy._proxied(u)
        return {
            "stream_url": u,
            "proxy": None,
            "headers": {},
            "realtime": True,
        }

    if route == "vod-cache-file":
        return {
            "stream_url": stream_url,
            "proxy": None,
            "headers": {},
            "realtime": True,
            "start_sec": float(info.get("start_sec") or 0.0),
        }

    if route in ("vod-dash-stream", "vod-http-stream"):
        return {
            "stream_url": stream_url,
            "proxy": None,
            "headers": {},
            "realtime": True,
            "start_sec": float(info.get("start_sec") or 0.0),
        }

    if route == "streamlink-player" and source_url:
        q_target = "worst" if lower_q else (qual or "best")
        cmd = ([sys.executable, "-m", "streamlink", "--json"]
               + quality._streamlink_common(proxy, source_url) + [source_url])
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45,
                              creationflags=config.NO_WINDOW)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()[-300:]
            raise RuntimeError(f"streamlink 取字幕流失败：{err}")
        data = json.loads(proc.stdout)
        streams = data.get("streams") or {}
        if not streams:
            raise RuntimeError("streamlink 未返回可用直播流。")
        chosen = streams.get(q_target) or streams.get("best") or next(iter(streams.values()))
        direct = chosen.get("url") or ""
        if not direct:
            raise RuntimeError("streamlink 流对象中缺少 url。")
        s_headers = dict(chosen.get("headers") or {})
        use_proxy = proxy if router.needs_proxy(source_url) else None
        if platform == "douyin":
            direct = netproxy._proxied(direct)
            s_headers = {}
            use_proxy = None
        return {
            "stream_url": direct,
            "proxy": use_proxy,
            "headers": s_headers,
            "realtime": False,
        }

    if platform == "douyin" and stream_url and "127.0.0.1" not in stream_url:
        stream_url = netproxy._proxied(stream_url)
        proxy = None
        headers = {}

    return {
        "stream_url": stream_url,
        "proxy": proxy,
        "headers": headers,
        "realtime": is_vod_flag,
    }


def start_live_caption(on_caption=None, on_status=None, tcfg=None,
                       wait_timeout=180.0, stop_flag=None, srt_out=None,
                       subtitle_mode=None):
    """等待 _media_ready 就绪后启动 asr_engine 字幕流水线，返回 CaptionController 或 None。"""
    if config.asr_engine is None:
        msg = "未安装 faster-whisper，请执行：pip install faster-whisper（播放照常进行）"
        config.log(msg)
        if on_status:
            on_status(msg)
        return None
    if not config.FFMPEG:
        msg = "未找到 ffmpeg，无法开启实时翻译（播放照常进行）"
        config.log(msg)
        if on_status:
            on_status(msg)
        return None

    deadline = time.monotonic() + float(wait_timeout)
    while not players._media_ready.is_set():
        if config._play_done.is_set() or (stop_flag and stop_flag.is_set()):
            return None
        if time.monotonic() > deadline:
            config.log("等待播放地址超时，未启动实时字幕。")
            if on_status:
                on_status("等待播放地址超时")
            return None
        players._media_ready.wait(timeout=0.3)

    if config._play_done.is_set() or (stop_flag and stop_flag.is_set()):
        return None

    media = players.get_last_media()
    if not media:
        return None

    tcfg = dict(tcfg or config._translate_cfg())
    mode = subtitle_mode or tcfg.get("display_mode") or "bilingual"

    def _resolve():
        return resolve_caption_source(media, tcfg)

    return config.asr_engine.start_caption(
        url=media.get("stream_url") or media.get("source_url") or "",
        proxy=media.get("proxy"),
        cfg=tcfg,
        on_caption=on_caption,
        on_status=on_status,
        log_fn=config.log,
        resolve_fn=_resolve,
        realtime=bool(media.get("is_vod")),
        headers=media.get("headers") or {},
        ffmpeg_path=config.FFMPEG,
        srt_out=srt_out,
        subtitle_mode=mode,
        start_sec=float(media.get("start_sec") or 0.0),
    )


def export_srt_for_url(url, quality_name="best", srt_out=None, proxy=None,
                       tcfg=None, mode=None, on_progress=None):
    """为点播链接或本地视频生成时间轴对齐的双语 .srt 文件，返回统计字典。"""
    if config.asr_engine is None:
        raise RuntimeError("未安装 faster-whisper，请执行：pip install faster-whisper")
    if not config.FFMPEG:
        raise RuntimeError("未找到 ffmpeg，无法提取音频导出字幕。")
    tcfg = dict(tcfg or config._translate_cfg())
    mode = mode or tcfg.get("display_mode") or "bilingual"

    p_local = Path(str(url))
    if p_local.is_file():
        media_src = str(p_local)
        dest_srt = Path(srt_out) if srt_out else p_local.with_suffix(".srt")
        return config.asr_engine.export_bilingual_srt(
            media_src, str(dest_srt), cfg=tcfg, ffmpeg_path=config.FFMPEG,
            mode=mode, log_fn=config.log, on_progress=on_progress,
        )

    url = router.normalize_url(url)
    platform = router.detect_platform(url)
    if not router.is_vod(url):
        raise RuntimeError("离线导出时间轴对齐 .srt 仅适用于点播视频或本地视频；直播请配合 --translate --srt-out 边播边录。")

    if platform == "douyin" and config.douyin_mod is not None:
        play_url, _meta, _label = config.douyin_mod.resolve(url, quality_name or "best")
        media_src = netproxy._proxied(play_url)
        vid = config.douyin_mod.video_id(url) or hashlib.md5(url.encode("utf-8")).hexdigest()[:10]
        dest_srt = Path(srt_out) if srt_out else (config.CACHE_DIR / f"douyin_{vid}.srt")
        dest_srt.parent.mkdir(parents=True, exist_ok=True)
        return config.asr_engine.export_bilingual_srt(
            media_src, str(dest_srt), cfg=tcfg, ffmpeg_path=config.FFMPEG,
            proxy=None, mode=mode, log_fn=config.log, on_progress=on_progress,
        )

    # B站 / YouTube 等点播：优先复用 cache 里的视频文件，否则先下载再导出同名 .srt
    if quality_name in ("smart", "智能"):
        quality_name, _why = quality.pick_smart(url, proxy)
    dest_vid = positions._cache_file(url, quality_name or "best")
    if not dest_vid.exists() or dest_vid.stat().st_size < 1024:
        dest_vid = players._download_vod(url, quality_name or "best", proxy=proxy, dest=dest_vid)
    dest_srt = Path(srt_out) if srt_out else dest_vid.with_suffix(".srt")
    dest_srt.parent.mkdir(parents=True, exist_ok=True)
    return config.asr_engine.export_bilingual_srt(
        str(dest_vid), str(dest_srt), cfg=tcfg, ffmpeg_path=config.FFMPEG,
        proxy=None, mode=mode, log_fn=config.log, on_progress=on_progress,
    )


def start_live_recording(out_path=None, label="", wait_timeout=180.0,
                         stop_flag=None, on_status=None, auto_remux_mp4=False):
    """等待播放就绪后，以独立零转码(-c copy) ffmpeg 进程录制当前直播到 .ts（可选停机无损转 .mp4）。"""
    if config.recorder_mod is None:
        raise RuntimeError("未加载 recorder 模块，无法录制。")
    if not config.FFMPEG:
        raise RuntimeError("未找到 ffmpeg，无法录制。")

    deadline = time.monotonic() + float(wait_timeout)
    while not players._media_ready.is_set():
        if config._play_done.is_set() or (stop_flag and stop_flag.is_set()):
            return None
        if time.monotonic() > deadline:
            raise TimeoutError("等待播放地址超时，未启动录制。")
        players._media_ready.wait(timeout=0.3)

    if config._play_done.is_set() or (stop_flag and stop_flag.is_set()):
        return None

    media = players.get_last_media()
    if not media:
        raise RuntimeError("尚未获取到播放地址，请先开始播放直播。")

    src = resolve_caption_source(media, tcfg={"lower_quality_audio": False})
    platform = media.get("platform") or "live"
    target_path = None
    if out_path and str(out_path).upper() != "AUTO":
        p = Path(str(out_path)).expanduser()
        if p.exists() and p.is_dir():
            target_path = config.recorder_mod.default_record_path(platform, label, out_dir=p)
        else:
            target_path = p
    else:
        target_path = config.recorder_mod.default_record_path(
            platform, label, out_dir=config.RECORDINGS_DIR
        )

    rec = config.recorder_mod.LiveRecorder(
        stream_url=src["stream_url"],
        out_path=target_path,
        platform=platform,
        label=label,
        ffmpeg_path=config.FFMPEG,
        proxy=src.get("proxy"),
        headers=src.get("headers") or {},
        on_status=on_status,
        log_fn=config.log,
        auto_remux_mp4=bool(auto_remux_mp4),
    )
    return rec.start()
