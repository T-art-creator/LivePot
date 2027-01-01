# -*- coding: utf-8 -*-
"""播放后端：虎牙管道、streamlink、yt-dlp 直链/合成、点播极速缓存/DASH 秒开与抖音流代理。"""
import concurrent.futures
import ctypes
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

from . import config, netproxy, positions, quality, router

# 最近一次播放的媒体信息（供实时翻译线程读取，不改动 play() 返回值）
_LAST_MEDIA_LOCK = threading.Lock()
_LAST_MEDIA_INFO = {}
_media_ready = threading.Event()
_POT_GEN_LOCK = threading.Lock()
_POT_PLAY_GEN = 0


def _find_running_potplayer_pid():
    """<1ms 查找当前正在运行的可见 PotPlayer 窗口 PID（仅 Windows）。"""
    if os.name != "nt":
        return 0
    found = [0]
    try:
        user32 = ctypes.windll.user32
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _cb(hwnd, _):
            if user32.IsWindowVisible(hwnd):
                cls = ctypes.create_unicode_buffer(64)
                user32.GetClassNameW(hwnd, cls, 64)
                if "PotPlayer" in cls.value:
                    pid = ctypes.c_ulong()
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    if pid.value:
                        found[0] = int(pid.value)
                        return False
            return True

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
    except Exception:
        return 0
    return found[0]


def _pid_is_alive(pid):
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        try:
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(0x00100000, False, int(pid))  # SYNCHRONIZE
            if not h:
                return False
            try:
                return k32.WaitForSingleObject(h, 0) == 0x00000102  # WAIT_TIMEOUT
            finally:
                k32.CloseHandle(h)
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def active_player_backend(backend=None):
    """解析当前播放器后端：'potplayer' 或 'mpv'。"""
    b = str(backend or "").strip().lower()
    if b in ("potplayer", "mpv"):
        return b
    return config.player_backend()


def active_player_exe(backend=None):
    """返回当前生效播放器的可执行文件路径。"""
    b = active_player_backend(backend)
    if b == "mpv":
        return config.MPV
    return config.POTPLAYER


def parse_seek_seconds(val):
    """解析秒数或 HH:MM:SS / MM:SS 时间戳为浮点秒数。"""
    if val is None or val == "":
        return 0.0
    if isinstance(val, (int, float)):
        return max(0.0, float(val))
    s = str(val).strip()
    if not s:
        return 0.0
    if ":" in s:
        parts = s.split(":")
        try:
            nums = [float(x) for x in parts]
            if len(nums) == 3:
                return max(0.0, nums[0] * 3600 + nums[1] * 60 + nums[2])
            if len(nums) == 2:
                return max(0.0, nums[0] * 60 + nums[1])
        except ValueError:
            return 0.0
    try:
        return max(0.0, float(s))
    except ValueError:
        return 0.0


def build_player_cmd(play_target, is_pipe=False, allow_reuse=True, seek_sec=0.0,
                     low_latency=True, title=None, backend=None, geometry=None):
    """构造 PotPlayer 或 mpv 播放命令行（严守不变量：PotPlayer 管道强制 /new，mpv 原生硬解与定位）。"""
    b = active_player_backend(backend)
    exe = active_player_exe(b)
    if not exe:
        label = "mpv" if b == "mpv" else "PotPlayer"
        raise RuntimeError(f"未找到 {label}，请确认安装路径或写入 config.json。")
    sk = parse_seek_seconds(seek_sec)
    if b == "mpv":
        cmd = [exe, "--hwdec=auto-safe", "--force-window=immediate"]
        if low_latency and is_pipe:
            cmd += ["--profile=low-latency", "--cache=yes"]
        if sk > 0.5:
            cmd.append(f"--start={sk:.2f}")
        if title:
            cmd.append(f"--force-media-title={str(title)[:80]}")
        if geometry:
            cmd.append(f"--geometry={geometry}")
        cmd.append("-" if is_pipe else play_target)
        return cmd

    # PotPlayer 路线
    cmd = [exe]
    if is_pipe or not allow_reuse:
        cmd.append("/new")
    if sk > 0.5:
        cmd.append(f"/seek={quality.format_seek_hms(sk)}")
    cmd.append("-" if is_pipe else play_target)
    return cmd


def _launch_and_wait_potplayer(play_target, allow_reuse=True, seek_sec=0.0, backend=None, title=None):
    """拉起当前选定播放器（PotPlayer / mpv）并等待播放结束；PotPlayer 已有窗口时复用秒切（~1.6s）。

    返回 superseded(bool)：若等待期间用户切播了新视频，返回 True 以免旧线程误触发 on_done。
    """
    global _POT_PLAY_GEN
    with _POT_GEN_LOCK:
        _POT_PLAY_GEN += 1
        my_gen = _POT_PLAY_GEN

    b = active_player_backend(backend)
    exe = active_player_exe(b)
    if not exe:
        raise RuntimeError(f"未找到 {'mpv' if b == 'mpv' else 'PotPlayer'}。")
    cwd = str(Path(exe).parent)

    if b == "mpv":
        cmd = build_player_cmd(play_target, is_pipe=False, allow_reuse=False, seek_sec=seek_sec, title=title, backend="mpv")
        proc = subprocess.Popen(cmd, cwd=cwd, creationflags=config.NO_WINDOW)
        proc.wait()
        return _POT_PLAY_GEN != my_gen

    existing_pid = _find_running_potplayer_pid() if allow_reuse else 0
    if existing_pid:
        cmd = build_player_cmd(play_target, is_pipe=False, allow_reuse=True, seek_sec=seek_sec, backend="potplayer")
        t0 = time.monotonic()
        proc = subprocess.Popen(cmd, cwd=cwd, creationflags=config.NO_WINDOW)
        proc.wait()
        if (time.monotonic() - t0) < 4.5 and _pid_is_alive(existing_pid):
            # 已成功转发至现有 PotPlayer 窗口，继续监视该主窗口直至关闭或被新播取代
            while _pid_is_alive(existing_pid):
                if _POT_PLAY_GEN != my_gen:
                    return True
                time.sleep(0.3)
            return _POT_PLAY_GEN != my_gen
        return _POT_PLAY_GEN != my_gen

    cmd = build_player_cmd(play_target, is_pipe=False, allow_reuse=False, seek_sec=seek_sec, backend="potplayer")
    proc = subprocess.Popen(cmd, cwd=cwd, creationflags=config.NO_WINDOW)
    proc.wait()
    return _POT_PLAY_GEN != my_gen

# 点播缓存防并发冲突锁与同流跨档硬链复用表（消灭重复点播导致 WinError 32 .part 冲突）
_DL_LOCKS_GUARD = threading.Lock()
_DL_LOCKS = {}          # str(dest).lower() -> threading.Lock
_FORMAT_FILE_MAP = {}   # (norm_url, fmt_sig) -> Path


def _dest_lock(dest):
    key = str(dest).lower()
    with _DL_LOCKS_GUARD:
        lk = _DL_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _DL_LOCKS[key] = lk
        return lk


def _set_last_media(stream_url, proxy, platform, quality, route, is_vod_flag,
                    source_url="", headers=None, start_sec=0.0):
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
            "start_sec": max(0.0, float(start_sec or 0.0)),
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


def _play_huya(url, quality_name, proxy, on_done=None, backend=None):
    """旧方案验证过的调用方式：签名取流 + ffmpeg 换封装喂播放器 stdin（支持 PotPlayer / mpv）。"""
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
        low_lat = bool(config._ui_cfg().get("live_low_latency", True))
        ff_flags = "+nobuffer+genpts" if low_lat else "+genpts"
        cmd = [
            config.FFMPEG, "-hide_banner", "-loglevel", "warning",
            "-rw_timeout", "20000000",
            "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "3",
            "-fflags", ff_flags,
        ]
        if low_lat:
            cmd += ["-flags", "low_delay", "-probesize", "524288", "-analyzeduration", "500000"]
        cmd += [
            "-user_agent", config.UA, "-referer", url,
            "-i", flv_url,
            "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
            "-muxdelay", "0.1" if low_lat else "0.2",
            "-muxpreload", "0.1" if low_lat else "0.2",
            "-f", "mpegts", "-mpegts_flags", "+resend_headers", "pipe:1",
        ]
        transport = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL,
                                     creationflags=config.NO_WINDOW)
        p_cmd = build_player_cmd("-", is_pipe=True, low_latency=low_lat, backend=backend, title=info.get("nick") or "虎牙直播")
        player = subprocess.Popen(p_cmd, stdin=transport.stdout,
                                  cwd=str(Path(p_cmd[0]).parent),
                                  creationflags=config.NO_WINDOW)
        transport.stdout.close()
        p_name = "mpv" if active_player_backend(backend) == "mpv" else "PotPlayer"
        config.log(f"已拉起 {p_name}（pid={player.pid}），经标准输入播放（只换封装不转码）。")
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


def _play_streamlink(url, quality_name, proxy, on_done=None, on_error=None, backend=None):
    # PotPlayer 传 "/new {playerinput}" 防单实例 [-] 报错；mpv 传硬件解码与低延迟参数
    low_lat = bool(config._ui_cfg().get("live_low_latency", True))
    b = active_player_backend(backend)
    p_exe = active_player_exe(b)
    p_args = (
        "--hwdec=auto-safe --force-window=immediate --profile=low-latency {playerinput}"
        if b == "mpv" else "/new {playerinput}"
    )
    cmd = [sys.executable, "-m", "streamlink", url, quality_name,
           "--player", p_exe,
           "--player-args", p_args,
           "--stream-segment-threads", "4", "--ringbuffer-size", "32M",
           "--retry-open", "3", "--retry-streams", "2"]
    if low_lat:
        cmd += ["--hls-live-edge", "2"]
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


def _http_range_download(url, out_path, headers, proxy=None, workers=8,
                         progress_cb=None, timeout=25.0):
    """多线程 HTTP Range 分片下载单个媒体轨（不变量 5：国内走 _NO_PROXY_OPENER）。"""
    opener = netproxy._opener_for_proxy(proxy)
    base_hdrs = dict(headers or {})
    base_hdrs.setdefault("User-Agent", config.UA)
    base_hdrs.setdefault("Accept", "*/*")

    # 探测文件总大小与 Range 支持
    probe_h = dict(base_hdrs)
    probe_h["Range"] = "bytes=0-0"
    req = urllib.request.Request(url, headers=probe_h)
    with opener.open(req, timeout=timeout) as resp:
        cr = resp.headers.get("Content-Range") or ""
        m = re.search(r"/(\d+)$", cr)
        if not m:
            cl = resp.headers.get("Content-Length")
            total = int(cl) if (cl and cl.isdigit()) else 0
            supports_range = False
        else:
            total = int(m.group(1))
            supports_range = True
        resp.read(1)

    if total <= 0 or not supports_range or total < 4 * 1024 * 1024:
        # 小文件或不支持 Range 时单连接直下
        req_all = urllib.request.Request(url, headers=base_hdrs)
        got = 0
        with opener.open(req_all, timeout=timeout) as resp, open(out_path, "wb") as fp:
            while True:
                buf = resp.read(131072)
                if not buf:
                    break
                fp.write(buf)
                got += len(buf)
                if progress_cb and total > 0:
                    progress_cb(got, total)
        return got

    # 预分配目标文件并按 2MB 分片并发下载，兼顾速度与进度平滑
    chunk_sz = max(2 * 1024 * 1024, min(8 * 1024 * 1024, total // (workers * 3) or 2 * 1024 * 1024))
    ranges = []
    pos = 0
    while pos < total:
        end = min(total - 1, pos + chunk_sz - 1)
        ranges.append((pos, end))
        pos = end + 1

    with open(out_path, "wb") as fp:
        fp.truncate(total)

    done_bytes = [0]
    done_lock = threading.Lock()

    def _fetch_chunk(start, end):
        last_exc = None
        for attempt in range(3):
            try:
                h = dict(base_hdrs)
                h["Range"] = f"bytes={start}-{end}"
                req_c = urllib.request.Request(url, headers=h)
                with opener.open(req_c, timeout=timeout) as r:
                    data = r.read()
                if len(data) != (end - start + 1):
                    raise IOError(f"分片长度不匹配：{len(data)} != {end - start + 1}")
                with open(out_path, "r+b") as fp:
                    fp.seek(start)
                    fp.write(data)
                with done_lock:
                    done_bytes[0] += len(data)
                    cur = done_bytes[0]
                if progress_cb:
                    progress_cb(cur, total)
                return len(data)
            except Exception as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(0.4 * (attempt + 1))
        raise last_exc

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(workers, len(ranges))) as ex:
        futs = [ex.submit(_fetch_chunk, s, e) for s, e in ranges]
        for f in futs:
            f.result()
    return total


def _fast_download_dash(url, quality_name, proxy, dest, height):
    """利用已解析/极速获取的 DASH 音视频轨进行 8 线程并发下载 + ffmpeg 无损封装（提速 3~5 倍）。

    成功返回 (dest, total_duration)；不适用或失败返回 (None, None) 由 yt-dlp 兜底。
    """
    if not config.FFMPEG:
        return None, None
    info = quality.get_cached_ytdlp_info(url, proxy)
    if info is None and not proxy and router.detect_platform(url) == "bilibili" and "/video/BV" in url:
        try:
            info = quality._ytdlp_info(url, proxy)
        except Exception:
            info = None
    if not info:
        return None, None
    v_fmt, a_fmt = quality.select_dash_pair(info, height=height)
    if not v_fmt or not a_fmt:
        return None, None
    # 仅对常规 HTTPS 单文件 DASH 流启用多线程 Range 下载（HLS/m3u8 交由 yt-dlp -N 8）
    if any(k in (v_fmt.get("url") or "").lower() for k in (".m3u8", ".mpd")):
        return None, None

    norm_u = router.normalize_url(url)
    fmt_sig = f"{v_fmt.get('format_id')}+{a_fmt.get('format_id')}"
    # 若相同视频+相同底层 format_id 已在本地其他档位名下缓存（如 best 与 1080p 实际相同），直接硬链秒复用
    with _DL_LOCKS_GUARD:
        existing = _FORMAT_FILE_MAP.get((norm_u, fmt_sig))
    if existing and existing.exists() and existing.stat().st_size >= 1024 and existing != dest:
        try:
            if not dest.exists():
                os.link(existing, dest)
            config.log(f"复用同画质已缓存文件：{existing.name} → {dest.name}（零重复下载）")
            return dest, info.get("duration")
        except OSError:
            pass

    tag = f"{os.getpid()}_{threading.get_ident()}"
    v_tmp = dest.with_name(f"{dest.stem}.{tag}.v.tmp")
    a_tmp = dest.with_name(f"{dest.stem}.{tag}.a.tmp")
    m_tmp = dest.with_name(f"{dest.stem}.{tag}.mux.mp4")
    origin = "{0.scheme}://{0.netloc}/".format(urllib.parse.urlparse(url))
    v_hdrs = dict(v_fmt.get("http_headers") or {"User-Agent": config.UA, "Referer": origin})
    a_hdrs = dict(a_fmt.get("http_headers") or {"User-Agent": config.UA, "Referer": origin})
    t0 = time.monotonic()
    last_pct = [-15.0]
    v_note = f"{v_fmt.get('height') or '?'}p {v_fmt.get('vcodec') or ''}"
    config.log(f"极速多线程缓存：{dest.name}（8 线程并发，选流 {v_note}）")

    def _on_v_prog(cur, tot):
        pct = (cur / tot) * 90.0 if tot > 0 else 0.0
        if pct - last_pct[0] >= 15.0:
            last_pct[0] = pct
            config.log(f"极速下载中 {pct:.0f}%")

    try:
        # 音轨较小与视频轨并行下载，省去串行等待
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pair_ex:
            fv = pair_ex.submit(_http_range_download, v_fmt["url"], v_tmp, v_hdrs, proxy, 8, _on_v_prog)
            fa = pair_ex.submit(_http_range_download, a_fmt["url"], a_tmp, a_hdrs, proxy, 4, None)
            fv.result()
            fa.result()

        # 严格遵守不变量 1：只换封装不转码（-c copy）
        mux_cmd = [
            config.FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-i", str(v_tmp), "-i", str(a_tmp),
            "-map", "0:v:0", "-map", "1:a:0",
            "-c", "copy", "-movflags", "+faststart",
            str(m_tmp),
        ]
        pr = subprocess.run(mux_cmd, capture_output=True, text=True, timeout=180,
                            creationflags=config.NO_WINDOW)
        if pr.returncode != 0 or not m_tmp.exists() or m_tmp.stat().st_size < 1024:
            raise RuntimeError((pr.stderr or "").strip()[-300:] or f"ffmpeg remux rc={pr.returncode}")
        if dest.exists():
            try:
                dest.unlink()
            except OSError:
                pass
        m_tmp.replace(dest)
        with _DL_LOCKS_GUARD:
            _FORMAT_FILE_MAP[(norm_u, fmt_sig)] = dest
        dt = max(0.01, time.monotonic() - t0)
        size_mb = dest.stat().st_size / 1048576
        total = info.get("duration")
        config.log(
            f"极速缓存完成：{dest.name}（{size_mb:.1f} MB，耗时 {dt:.1f}s，均速 {size_mb / dt:.1f} MB/s"
            + (f"，时长约 {positions._fmt_ms(total * 1000)}" if total else "") + "）"
        )
        return dest, total
    except Exception as exc:
        config.log(f"多线程直下回退 yt-dlp：{exc}")
        return None, None
    finally:
        for tmp_f in (v_tmp, a_tmp, m_tmp):
            try:
                if tmp_f.exists():
                    tmp_f.unlink()
            except OSError:
                pass


def _download_vod(url, quality_name, proxy=None, dest=None, stall_timeout=45.0):
    """合并下载到本地缓存文件，返回 Path（秒级命中缓存 + 并发防重锁 + 8 线程极速下载 + 45 秒看门狗）。"""
    dest = dest or positions._cache_file(url, quality_name or "best")
    dest.parent.mkdir(parents=True, exist_ok=True)
    height = None
    m = re.match(r"(\d+)[pP]", quality_name or "")
    if m:
        height = int(m.group(1))

    with _dest_lock(dest):
        # 1) 本地已完整缓存：零网络开销秒开（消灭原先重复跑 yt-dlp -J + yt-dlp 浪费 9 秒）
        has_part = any(dest.parent.glob(f"{dest.stem}*.part"))
        if dest.exists() and dest.stat().st_size >= 1024 and not has_part:
            size_mb = dest.stat().st_size / 1048576
            config.log(f"命中本地缓存：{dest.name}（{size_mb:.1f} MB，零等待秒开）")
            return dest

        # 2) 优先走 8 线程并发 HTTP Range 下载 + ffmpeg -c copy 封装（提速 3~5 倍）
        fast_dest, _fast_dur = _fast_download_dash(url, quality_name, proxy, dest, height)
        if fast_dest is not None:
            return fast_dest

        # 3) 兜底走 yt-dlp（附带 -N 8 并发分片，不再额外跑阻塞的 yt-dlp -J）
        cached_info = quality.get_cached_ytdlp_info(url, proxy)
        total = cached_info.get("duration") if isinstance(cached_info, dict) else None
        cmd = [sys.executable, "-u", "-m", "yt_dlp", "--no-warnings", "--newline",
               "-N", "8", "-S", "tbr", "-f", _ytdlp_format(height),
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
                    m_pct = re.search(r"(\d+(?:\.\d+)?)%", line)
                    if m_pct:
                        pct = float(m_pct.group(1))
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
            raise TimeoutError(f"点播下载超过 {int(stall_timeout)} 秒无输出，已中止（可重试或改用极速秒开/边下边播）。")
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


def get_monitor_work_area():
    """读取主显示器可用工作区 (left, top, right, bottom)（自动避开任务栏）。"""
    if os.name == "nt":
        try:
            from ctypes import wintypes
            rect = wintypes.RECT()
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):  # SPI_GETWORKAREA
                if (rect.right - rect.left) >= 640 and (rect.bottom - rect.top) >= 400:
                    return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
        except Exception:
            pass
    return (0, 0, 1920, 1040)


def compute_split_rects(work_area):
    """按工作区 (left, top, right, bottom) 精确切出左/右各 50% 的 (x, y, w, h) 坐标。"""
    left, top, right, bottom = [int(v) for v in work_area]
    total_w = max(640, right - left)
    total_h = max(400, bottom - top)
    half_w = total_w // 2
    return [
        (left, top, half_w, total_h),
        (left + half_w, top, total_w - half_w, total_h),
    ]


def _list_potplayer_hwnds():
    """枚举当前所有可见 PotPlayer / mpv 顶层窗口句柄集合（供双屏贴边对齐）。"""
    if os.name != "nt":
        return []
    out = []
    try:
        user32 = ctypes.windll.user32
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _cb(hwnd, _):
            if user32.IsWindowVisible(hwnd):
                cls = ctypes.create_unicode_buffer(64)
                user32.GetClassNameW(hwnd, cls, 64)
                if "PotPlayer" in cls.value or cls.value.lower() == "mpv":
                    out.append(int(hwnd))
            return True

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
    except Exception:
        pass
    return out


def _snap_window_rect(hwnd, x, y, w, h):
    if os.name != "nt" or not hwnd:
        return False
    try:
        user32 = ctypes.windll.user32
        user32.ShowWindow(int(hwnd), 9)  # SW_RESTORE
        # SWP_NOZORDER(0x0004) | SWP_SHOWWINDOW(0x0040)
        return bool(user32.SetWindowPos(int(hwnd), 0, int(x), int(y), int(w), int(h), 0x0044))
    except Exception:
        return False


def _play_vod_stream(url, quality_name, proxy=None, on_done=None, on_error=None,
                     allow_reuse=True, seek_sec=0.0, backend=None):
    """点播极速秒开模式：已缓存优先零等待本地续播，未缓存走本地 MPEG-DASH .mpd / HTTP Range 代理（~2~3s 秒开且可拖动）。"""
    dest = positions._cache_file(url, quality_name or "best")
    has_part = any(dest.parent.glob(f"{dest.stem}*.part")) if dest.parent.exists() else False
    if dest.exists() and dest.stat().st_size >= 1024 and not has_part:
        config.log(f"命中本地完整缓存：{dest.name}，秒开本地文件并启用续播。")
        return _play_vod_cache(url, quality_name, proxy, on_done, force=True, on_error=on_error,
                               allow_reuse=allow_reuse, seek_sec=seek_sec, backend=backend)

    def _run():
        try:
            height = None
            m = re.match(r"(\d+)[pP]", quality_name or "")
            if m:
                height = int(m.group(1))
            t0 = time.monotonic()
            info = quality._ytdlp_info(url, proxy)
            v_fmt, a_fmt = quality.select_dash_pair(info, height=height)
            if not v_fmt:
                raise RuntimeError("未找到可直连代理的视频轨")
            origin = "{0.scheme}://{0.netloc}/".format(urllib.parse.urlparse(url))
            ref = (v_fmt.get("http_headers") or {}).get("Referer") or origin
            if a_fmt is not None:
                play_target, audio_url = netproxy.register_dash_mpd(
                    v_fmt,
                    a_fmt,
                    duration_sec=info.get("duration") or 0.0,
                    referer=ref,
                    proxy=proxy,
                )
                route_tag = "vod-dash-stream"
            else:
                play_target = netproxy._proxied(v_fmt["url"], referer=ref, proxy=proxy)
                audio_url = play_target
                route_tag = "vod-http-stream"
        except Exception as exc:
            config.log(f"极速秒开解析失败（{exc}），自动回退管道播放。")
            try:
                _play_ytdlp(url, proxy, on_done, quality_name)
            except Exception as exc2:
                config.log(f"管道播放也失败：{exc2}")
                if on_error:
                    on_error(f"极速秒开与管道播放均失败：\n秒开：{exc}\n管道：{exc2}")
                if on_done:
                    on_done()
                config._play_done.set()
            return

        sk = parse_seek_seconds(seek_sec)
        _set_last_media(
            stream_url=audio_url,
            proxy=None,
            platform=router.detect_platform(url),
            quality=quality_name or "best",
            route=route_tag,
            is_vod_flag=True,
            source_url=url,
            headers={},
            start_sec=sk,
        )
        v_desc = f"{v_fmt.get('height') or '?'}P {v_fmt.get('vcodec') or ''}".strip()
        p_name = "mpv" if active_player_backend(backend) == "mpv" else "PotPlayer"
        seek_tip = f"，跳至 {quality.format_seek_hms(sk)}" if sk > 0.5 else ""
        config.log(f"极速秒开就绪（{time.monotonic() - t0:.2f}s，{v_desc}{seek_tip}），交给 {p_name} 播放（进度条可拖动）")
        superseded = _launch_and_wait_potplayer(play_target, allow_reuse=allow_reuse, seek_sec=sk, backend=backend, title=info.get("title") or "")
        if not superseded:
            config.log("播放结束。")
            if on_done:
                on_done()
            config._play_done.set()

    threading.Thread(target=_run, daemon=True).start()
    return "vod-dash-stream"


def _play_vod_cache(url, quality_name, proxy=None, on_done=None, force=False, on_error=None,
                    allow_reuse=True, seek_sec=0.0, backend=None):
    """点播缓存模式：先落盘，再用播放器打开文件（可拖可续播）。"""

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
        sk = parse_seek_seconds(seek_sec)
        start_s = sk if sk > 0.5 else ((saved / 1000.0) if saved > 5000 else 0.0)
        _set_last_media(
            stream_url=str(dest),
            proxy=None,
            platform=router.detect_platform(url),
            quality=quality_name,
            route="vod-cache-file",
            is_vod_flag=True,
            source_url=url,
            start_sec=start_s,
        )
        config.log(f"打开本地文件播放：{dest.name}（可直接拖动进度条）")
        superseded = _launch_and_wait_potplayer(str(dest), allow_reuse=allow_reuse, seek_sec=sk, backend=backend)
        pos = positions._pot_saved_ms(dest)
        if pos > 5000:
            config.log(f"看到 {positions._fmt_ms(pos)}，已记录，下次同档重播会继续。")
            positions.update_history_position(url, quality_name, pos)
        if not superseded:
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


def _play_web_sniff(url, quality_name, proxy=None, on_done=None, on_error=None,
                    allow_reuse=True, seek_sec=0.0, backend=None):
    """万能第三方网页视频 / 直链流播放：三层嗅探 → 本地防盗链代理（/hls 或 /p+首包预缓冲）→ PotPlayer / mpv。"""
    if config.web_sniffer is None:
        raise RuntimeError("未加载 web_sniffer 模块，无法嗅探第三方网页视频。")

    def _run():
        try:
            t0 = time.monotonic()
            sn = config.web_sniffer.sniff(url, proxy=proxy)
            streams = sn.get("streams") or []
            if not streams:
                raise RuntimeError("未找到可播放的视频流。")
            idx = 0
            if quality_name and str(quality_name).startswith("sniff:"):
                try:
                    idx = max(0, min(len(streams) - 1, int(str(quality_name).split(":", 1)[1])))
                except ValueError:
                    idx = 0
            chosen = streams[idx]
            raw_stream = chosen["url"]
            kind = chosen.get("kind") or config.web_sniffer.media_kind(raw_stream)
            ref = chosen.get("referer") or url
            if kind == "hls":
                play_target = netproxy._proxied_hls(raw_stream, referer=ref, proxy=proxy)
                route_tag = "web-sniff-hls"
            else:
                play_target = netproxy._proxied(raw_stream, referer=ref, proxy=proxy)
                netproxy.prefetch_stream_head(raw_stream, referer=ref, proxy=proxy, max_bytes=1048576)
                route_tag = "web-sniff-proxy"
            config.log(
                f"第三方网页嗅探就绪（{time.monotonic() - t0:.2f}s，{sn.get('source')}，{chosen.get('label', kind.upper())}），"
                "已挂载防盗链本地代理交给 PotPlayer 播放"
            )
        except Exception as exc:
            config.log(f"第三方网页嗅探播放失败：{exc}")
            if on_error:
                on_error(f"第三方网页视频嗅探失败：\n{exc}")
            if on_done:
                on_done()
            config._play_done.set()
            return

        _set_last_media(
            stream_url=play_target,
            proxy=None,
            platform="other",
            quality=chosen.get("label") or quality_name or "best",
            route=route_tag,
            is_vod_flag=(kind != "flv"),
            source_url=url,
            headers=chosen.get("headers") or {},
        )
        superseded = _launch_and_wait_potplayer(play_target, allow_reuse=allow_reuse, seek_sec=seek_sec, backend=backend)
        if not superseded:
            config.log("播放结束。")
            if on_done:
                on_done()
            config._play_done.set()

    threading.Thread(target=_run, daemon=True).start()
    return "web-sniff-proxy"


def _play_douyin(url, quality_name, proxy=None, on_done=None, on_error=None,
                 allow_reuse=True, seek_sec=0.0, backend=None):
    """抖音视频：纯 HTTP / 浏览器抓直链 → 本地流代理 → PotPlayer / mpv（可拖进度条、不用等下载）。"""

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
            netproxy.prefetch_stream_head(play_url, referer="https://www.douyin.com/", max_bytes=2097152)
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
        superseded = _launch_and_wait_potplayer(local, allow_reuse=allow_reuse, seek_sec=seek_sec, backend=backend, title=meta.get("title") or "")
        if not superseded:
            if time.time() - started < 5:
                config.log("PotPlayer 很快就退出了：直链可能已过期，重新点一次播放即可（每次都会重新取链）。")
            config.log("播放结束。")
            if on_done:
                on_done()
            config._play_done.set()

    threading.Thread(target=_run, daemon=True).start()
    return "douyin-proxy"


def _play_ytdlp(url, proxy, on_done=None, quality_name=None, backend=None):
    """yt-dlp 取直链。DASH（音视频分离）时用 ffmpeg 合成 mpegts 管道喂播放器。"""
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
            p_cmd = build_player_cmd("-", is_pipe=True, low_latency=False, backend=backend)
            player = subprocess.Popen(p_cmd, stdin=transport.stdout,
                                      cwd=str(Path(p_cmd[0]).parent),
                                      creationflags=config.NO_WINDOW)
            transport.stdout.close()
            p_name = "mpv" if active_player_backend(backend) == "mpv" else "PotPlayer"
            config.log(f"已拉起 {p_name}（pid={player.pid}），经标准输入播放。")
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
        quality=quality_name or "best",
        route="ytdlp-direct",
        is_vod_flag=router.is_vod(url),
        source_url=url,
    )
    config.log("取到直链，交给 PotPlayer 播放。")
    p_cmd = build_player_cmd(direct, is_pipe=False, allow_reuse=False, backend=backend)
    player = subprocess.Popen(p_cmd, cwd=str(Path(p_cmd[0]).parent),
                              creationflags=config.NO_WINDOW)

    def _watch():
        player.wait()
        config._play_done.set()

    threading.Thread(target=_watch, daemon=True).start()
    return "ytdlp-direct"


def play(url, quality_name, proxy=None, on_done=None, on_error=None,
         allow_reuse=True, seek_sec=0.0, backend=None):
    """按优先级尝试播放（支持 PotPlayer / mpv 双引擎与章节起播定位），返回最终路线字符串。"""
    b = active_player_backend(backend)
    if not active_player_exe(b):
        raise RuntimeError(
            "未找到可用的播放器（PotPlayer / mpv），请确认安装路径或写入 config.json。"
        )
    url = router.normalize_url(url)
    if router.is_douyin_non_playable_page(url):
        raise RuntimeError(
            "这是抖音首页或推荐流地址（不含具体视频 ID，也不是直播间）。\n"
            "请在抖音页面点「分享 → 复制链接」，或点开视频详情页复制带 /video/ 或 modal_id= 的链接后再粘贴。"
        )
    platform = router.detect_platform(url)
    config._play_done.clear()
    _media_ready.clear()

    if quality_name in ("smart", "智能"):
        quality_name, why = quality.pick_smart(url, proxy)
        config.log(f"智能选档：{why}")

    def _finish_play(route):
        if (config._load_config().get("audio") or {}).get("repair_on_play", True):
            from .audio import schedule_volume_repair
            schedule_volume_repair(active_player_exe(b), config._play_done, config.log)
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

    if router.is_direct_media(url) or str(quality_name or "").startswith("sniff:"):
        return _finish_play(_play_web_sniff(url, quality_name, proxy, on_done, on_error=on_error,
                                            allow_reuse=allow_reuse, seek_sec=seek_sec, backend=b))

    if router.is_vod(url):
        if platform == "douyin" and config.douyin_mod is not None:
            try:
                return _finish_play(_play_douyin(url, quality_name, proxy, on_done, on_error=on_error,
                                                 allow_reuse=allow_reuse, seek_sec=seek_sec, backend=b))
            except Exception as exc:
                config.log(f"抖音直取失败（{exc}），改走 yt-dlp。")
        mode = str(config._load_config().get("vod_mode") or "stream").lower()
        if mode == "stream":
            return _finish_play(_play_vod_stream(url, quality_name, proxy, on_done, on_error=on_error,
                                                 allow_reuse=allow_reuse, seek_sec=seek_sec, backend=b))
        if mode == "cache":
            return _finish_play(_play_vod_cache(url, quality_name, proxy, on_done, on_error=on_error,
                                                allow_reuse=allow_reuse, seek_sec=seek_sec, backend=b))
        try:
            return _finish_play(_play_ytdlp(url, proxy, on_done, quality_name, backend=b))
        except Exception as exc:
            config.log(f"yt-dlp 直链失败：{exc}，改用 streamlink 重试。")
            return _finish_play(_play_streamlink(url, quality_name, proxy, on_done, on_error=on_error, backend=b))

    if platform == "huya":
        try:
            return _finish_play(_play_huya(url, quality_name, proxy, on_done, backend=b))
        except config.huya.OfflineError:
            raise
        except Exception as exc:
            config.log(f"虎牙旧方案失败：{exc}，改用 streamlink 重试。")
            try:
                return _finish_play(_play_streamlink(url, quality_name, proxy, on_done, on_error=on_error, backend=b))
            except Exception as exc2:
                config.log(f"streamlink 失败：{exc2}，改用 yt-dlp 兜底。")
                return _finish_play(_play_ytdlp(url, proxy, on_done, quality_name, backend=b))
    elif platform == "other":
        # 不知名第三方网页：先尝试 yt-dlp（支持上千知名网站），不支持时自动接力万能网页视频嗅探！
        try:
            mode = str(config._load_config().get("vod_mode") or "stream").lower()
            info = quality._ytdlp_info(url, proxy)
            if info and (info.get("formats") or info.get("url")):
                if mode == "cache":
                    return _finish_play(_play_vod_cache(url, quality_name, proxy, on_done, on_error=on_error,
                                                        allow_reuse=allow_reuse, seek_sec=seek_sec, backend=b))
                return _finish_play(_play_vod_stream(url, quality_name, proxy, on_done, on_error=on_error,
                                                     allow_reuse=allow_reuse, seek_sec=seek_sec, backend=b))
        except Exception as exc_y:
            config.log(f"第三方网页 yt-dlp 未命中（{str(exc_y)[:80]}），切换万能网页视频嗅探…")
        if config.web_sniffer is not None:
            return _finish_play(_play_web_sniff(url, quality_name, proxy, on_done, on_error=on_error,
                                                allow_reuse=allow_reuse, seek_sec=seek_sec, backend=b))
        return _finish_play(_play_ytdlp(url, proxy, on_done, quality_name, backend=b))
    else:
        try:
            return _finish_play(_play_streamlink(url, quality_name, proxy, on_done, on_error=on_error, backend=b))
        except Exception as exc:
            config.log(f"streamlink 失败：{exc}，改用 yt-dlp 兜底。")
            return _finish_play(_play_ytdlp(url, proxy, on_done, quality_name, backend=b))


def play_split_screen(url_left, url_right, quality_name="smart",
                      proxy_left=None, proxy_right=None, wait_snap_sec=7.0):
    """赛事双视角左右分屏同看：拉起两个独立 PotPlayer 窗口并自动精确左右 50% 贴边对齐。"""
    u1 = router.normalize_url((url_left or "").strip())
    u2 = router.normalize_url((url_right or "").strip())
    if not u1 or not u2:
        raise ValueError("左右分屏需要提供两条有效链接。")
    work_area = get_monitor_work_area()
    rects = compute_split_rects(work_area)
    known = set(_list_potplayer_hwnds())
    routes = []

    def _wait_new_hwnd(timeout_sec):
        deadline = time.monotonic() + float(timeout_sec)
        while time.monotonic() < deadline:
            cur = _list_potplayer_hwnds()
            for hw in cur:
                if hw not in known:
                    known.add(hw)
                    return hw
            time.sleep(0.15)
        return 0

    for idx, (u, px, rect) in enumerate(((u1, proxy_left, rects[0]), (u2, proxy_right, rects[1]))):
        side = "左屏" if idx == 0 else "右屏"
        if px is None and router.needs_proxy(u):
            px = config.DEFAULT_PROXY
        r = play(u, quality_name, px, allow_reuse=False)
        routes.append(r)
        hw = _wait_new_hwnd(wait_snap_sec)
        if hw:
            _snap_window_rect(hw, *rect)
            config.log(f"分屏对齐完成（{side}）：{rect[2]}x{rect[3]} @ ({rect[0]}, {rect[1]})")
        else:
            config.log(f"分屏已启动（{side}，等待窗口就绪超时，可手动 Win+方向键贴边）。")
    return {"routes": routes, "rects": rects, "work_area": work_area}
