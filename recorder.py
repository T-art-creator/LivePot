# -*- coding: utf-8 -*-
"""LivePot 无损直播录制引擎（LivePot 1.3.0）。

核心约束：
- Invariant 1（零转码铁律）：全程仅使用 `ffmpeg -c copy` 无损换封装，严禁任何视频/音频重编码。
- Invariant 5（干净代理环境）：未显式指定代理或目标为本机回环地址时，剥离环境中的
  HTTP_PROXY / HTTPS_PROXY / ALL_PROXY，避免 Clash TUN / 系统代理环路卡死。
- 崩溃安全：默认录制为 `.ts`（MPEG-TS 流式封装），异常断电或强杀仍可播放；
  支持无损二次封装为 `.mp4`（`-c copy -movflags +faststart`）。
- 严格进程回收：`stop()` 具备总超时预算与三级退出（`q` 优雅刷尾 -> `terminate` -> `kill`），
  并通过 `WeakSet + atexit` 保证主进程退出时不遗留任何孤儿 `ffmpeg.exe`。
"""
from __future__ import annotations

import atexit
import collections
import os
import re
import subprocess
import threading
import time
import urllib.parse
import weakref
from pathlib import Path
from typing import Callable, Mapping

NO_WINDOW = 0x08000000 if os.name == "nt" else 0
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 Chrome/131.0 Safari/537.36"
)
DEFAULT_RECORDINGS_DIR = Path(__file__).resolve().parent / "recordings"

_ILLEGAL_FILENAME_RE = re.compile(r'[\x00-\x1f\x7f\\/:*?"<>|]+')
_WHITESPACE_RE = re.compile(r"\s+")
_WINDOWS_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})
_PROXY_ENV_KEYS = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "all_proxy",
)

_REGISTRY_LOCK = threading.Lock()
_ACTIVE_RECORDERS: "weakref.WeakSet[LiveRecorder]" = weakref.WeakSet()


def _is_local_url(url: str) -> bool:
    """判断 URL 是否指向本机回环地址（127.0.0.1 / localhost / ::1）。"""
    try:
        host = (urllib.parse.urlparse(str(url or "")).hostname or "").strip().lower()
        return host in ("127.0.0.1", "localhost", "::1") or host.startswith("127.")
    except Exception:
        return False


def _is_http_url(url: str) -> bool:
    """判断 URL 是否为 HTTP / HTTPS 协议。"""
    s = str(url or "").strip().lower()
    return s.startswith("http://") or s.startswith("https://")


def _clean_proxy_env() -> dict[str, str]:
    """返回剥离所有代理环境变量并显式绕过回环地址的子进程环境副本。"""
    env = os.environ.copy()
    for key in _PROXY_ENV_KEYS:
        env.pop(key, None)
    env["NO_PROXY"] = "127.0.0.1,localhost,::1"
    env["no_proxy"] = "127.0.0.1,localhost,::1"
    return env


def sanitize_filename(name: str) -> str:
    """清理 Windows 非法文件名字符与控制字符，并将长度截断至 60 字符以内。"""
    text = str(name or "")
    text = _ILLEGAL_FILENAME_RE.sub("", text)
    text = _WHITESPACE_RE.sub(" ", text).strip(" .")
    if len(text) > 60:
        text = text[:60].rstrip(" .")
    if text.upper() in _WINDOWS_RESERVED_NAMES:
        text = f"_{text}"
    return text


def default_record_path(
    platform: str,
    label: str = "",
    out_dir: str | os.PathLike | None = None,
    ext: str = ".ts",
) -> Path:
    """创建输出目录并生成默认录制文件路径。

    路径格式：`<out_dir>/<platform>_<sanitized_label>_<YYYYMMDD_HHMMSS><ext>`
    （若 `label` 为空或清理后为空，则省略中间标签段）。
    """
    target_dir = Path(out_dir) if out_dir is not None else DEFAULT_RECORDINGS_DIR
    target_dir.mkdir(parents=True, exist_ok=True)

    plat = sanitize_filename(platform) or "live"
    clean_label = sanitize_filename(label)
    ts = time.strftime("%Y%m%d_%H%M%S")

    norm_ext = str(ext or ".ts").strip().lower()
    if not norm_ext.startswith("."):
        norm_ext = f".{norm_ext}"

    stem = f"{plat}_{clean_label}_{ts}" if clean_label else f"{plat}_{ts}"
    candidate = target_dir / f"{stem}{norm_ext}"
    if not candidate.exists():
        return candidate

    for idx in range(1, 1000):
        alt = target_dir / f"{stem}_{idx}{norm_ext}"
        if not alt.exists():
            return alt
    return target_dir / f"{stem}_{int(time.time() * 1000) % 100000}{norm_ext}"


def _format_headers_arg(headers: Mapping[str, str] | str | None) -> tuple[str, str]:
    """解析请求头，返回 `(user_agent, raw_headers_block)`。"""
    ua = UA
    if not headers:
        return ua, ""
    if isinstance(headers, str):
        block = headers.strip()
        if block and not block.endswith("\r\n"):
            block += "\r\n"
        return ua, block

    lines: list[str] = []
    for raw_k, raw_v in headers.items():
        k = re.sub(r"[\r\n]+", "", str(raw_k or "")).strip()
        v = re.sub(r"[\r\n]+", "", str(raw_v or "")).strip()
        if not k or not v:
            continue
        if k.lower() == "user-agent":
            ua = v
            continue
        lines.append(f"{k}: {v}\r\n")
    return ua, "".join(lines)


def build_record_cmd(
    stream_url: str,
    out_path: str | os.PathLike,
    ffmpeg_path: str | os.PathLike = "ffmpeg",
    proxy: str | None = None,
    headers: Mapping[str, str] | str | None = None,
    ext: str | None = None,
) -> list[str]:
    """构建零转码（`-c copy`）直播录制 ffmpeg 命令列表。"""
    url = str(stream_url)
    out_str = str(out_path)
    ffmpeg_bin = str(ffmpeg_path or "ffmpeg")

    cmd: list[str] = [
        ffmpeg_bin,
        "-hide_banner",
        "-y",
        "-nostats",
        "-loglevel", "warning",
    ]

    is_http = _is_http_url(url)
    is_local = _is_local_url(url)

    if is_http:
        ua, extra_headers = _format_headers_arg(headers)
        cmd += [
            "-rw_timeout", "20000000",
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "5",
            "-user_agent", ua,
        ]
        if extra_headers:
            cmd += ["-headers", extra_headers]
        if proxy and not is_local:
            cmd += ["-http_proxy", str(proxy)]

    cmd += ["-i", url]

    # STRICT Invariant 1：无损直拷，永不转码
    cmd += ["-c", "copy"]

    eff_ext = (ext if ext is not None else Path(out_str).suffix) or ".ts"
    eff_ext = str(eff_ext).strip().lower()
    if eff_ext and not eff_ext.startswith("."):
        eff_ext = f".{eff_ext}"

    if eff_ext in (".ts", ".m2ts", ".mts"):
        cmd += ["-f", "mpegts"]
    elif eff_ext in (".mp4", ".m4v", ".mov"):
        cmd += ["-f", "mp4", "-movflags", "+frag_keyframe+empty_moov"]
    elif eff_ext == ".flv":
        cmd += ["-f", "flv"]
    elif eff_ext == ".mkv":
        cmd += ["-f", "matroska"]

    cmd.append(out_str)
    return cmd


def remux_ts_to_mp4(
    ts_path: str | os.PathLike,
    mp4_path: str | os.PathLike | None = None,
    ffmpeg_path: str | os.PathLike = "ffmpeg",
    timeout: float = 120.0,
) -> Path:
    """将 `.ts` 录制文件无损二次封装为 `.mp4`（`-c copy -movflags +faststart`）。"""
    src = Path(ts_path)
    if not src.is_file():
        raise FileNotFoundError(f"录制源文件不存在：{src}")
    if src.stat().st_size <= 0:
        raise ValueError(f"录制源文件为空（0 字节）：{src}")

    if mp4_path is not None:
        dst = Path(mp4_path)
    else:
        dst = src.with_suffix(".mp4")
        if dst.resolve() == src.resolve():
            dst = src.with_name(f"{src.stem}_remux.mp4")

    dst.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        str(ffmpeg_path or "ffmpeg"),
        "-hide_banner",
        "-y",
        "-nostats",
        "-loglevel", "warning",
        "-i", str(src),
        "-c", "copy",
        "-movflags", "+faststart",
        "-f", "mp4",
        str(dst),
    ]

    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=timeout,
            env=_clean_proxy_env(),
            creationflags=NO_WINDOW,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"无损封装 MP4 超时（>{timeout:.1f}s）：{src.name}") from exc
    except FileNotFoundError as exc:
        raise RuntimeError(f"未找到 ffmpeg 可执行文件：{ffmpeg_path}") from exc

    if proc.returncode != 0:
        raw_err = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        tail_lines = [ln.strip() for ln in raw_err.splitlines() if ln.strip()][-6:]
        err_msg = " | ".join(tail_lines) if tail_lines else f"exit={proc.returncode}"
        raise RuntimeError(f"无损封装 MP4 失败（exit={proc.returncode}）：{err_msg}")

    if not dst.is_file() or dst.stat().st_size <= 0:
        raise RuntimeError(f"无损封装 MP4 输出文件缺失或为空：{dst}")

    return dst


def _format_duration_mmss(elapsed_sec: float) -> str:
    total = max(0, int(elapsed_sec))
    mm, ss = divmod(total, 60)
    return f"{mm:02d}:{ss:02d}"


def _safe_file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


class LiveRecorder:
    """基于 ffmpeg `-c copy` 的无损直播录制器。

    特性：
    - 独立后台 stderr 排空线程（保留最后 20 行）+ 1 秒周期状态上报线程；
    - `stop()` 严格遵循总超时预算并支持幂等调用；
    - 通过全局 `WeakSet + atexit` 自动兜底清理，防止孤儿 `ffmpeg.exe` 残留。
    """

    def __init__(
        self,
        stream_url: str,
        out_path: str | os.PathLike | None = None,
        platform: str = "live",
        label: str = "",
        ffmpeg_path: str | os.PathLike = "ffmpeg",
        proxy: str | None = None,
        headers: Mapping[str, str] | str | None = None,
        on_status: Callable[[str], None] | None = None,
        log_fn: Callable[[str], None] | None = None,
        auto_remux_mp4: bool = False,
    ) -> None:
        self.stream_url = str(stream_url)
        self.platform = str(platform or "live")
        self.label = str(label or "")
        self.ffmpeg_path = str(ffmpeg_path or "ffmpeg")
        self.proxy = str(proxy).strip() if proxy else None
        self.headers = dict(headers) if isinstance(headers, Mapping) else headers
        self.on_status = on_status
        self.log_fn = log_fn
        self.auto_remux_mp4 = bool(auto_remux_mp4)

        if out_path is not None:
            self.out_path = Path(out_path)
        else:
            self.out_path = default_record_path(
                platform=self.platform,
                label=self.label,
                ext=".ts",
            )

        self._lock = threading.Lock()
        self._stop_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._proc: subprocess.Popen | None = None
        self._stderr_thread: threading.Thread | None = None
        self._monitor_thread: threading.Thread | None = None
        self._stderr_lines: collections.deque[str] = collections.deque(maxlen=20)
        self._started_mono: float | None = None
        self._ended_mono: float | None = None
        self._returncode: int | None = None
        self._remuxed_mp4: Path | None = None
        self._stopped = False

    def _log(self, msg: str) -> None:
        fn = self.log_fn
        if fn is None:
            return
        try:
            fn(msg)
        except Exception:
            pass

    def _emit_status(self, text: str) -> None:
        cb = self.on_status
        if cb is None:
            return
        try:
            cb(text)
        except Exception:
            pass

    @property
    def is_running(self) -> bool:
        with self._lock:
            proc = self._proc
        return proc is not None and proc.poll() is None

    def _build_env(self) -> dict[str, str] | None:
        """Invariant 5：无代理或访问本机回环地址时使用干净代理环境。"""
        if (
            not self.proxy
            or _is_local_url(self.stream_url)
            or not _is_http_url(self.stream_url)
        ):
            return _clean_proxy_env()
        return None

    def start(self) -> "LiveRecorder":
        """启动 ffmpeg 录制子进程与后台监控线程，返回自身。"""
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return self

            self.out_path.parent.mkdir(parents=True, exist_ok=True)
            cmd = build_record_cmd(
                stream_url=self.stream_url,
                out_path=self.out_path,
                ffmpeg_path=self.ffmpeg_path,
                proxy=self.proxy,
                headers=self.headers,
            )
            env = self._build_env()

            self._stderr_lines.clear()
            self._stop_event.clear()
            self._stopped = False
            self._ended_mono = None
            self._returncode = None
            self._remuxed_mp4 = None

            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                env=env,
                creationflags=NO_WINDOW,
            )
            self._proc = proc
            self._started_mono = time.monotonic()

            stderr_t = threading.Thread(
                target=self._drain_stderr_loop,
                args=(proc,),
                name=f"LiveRecorder-stderr-{proc.pid}",
                daemon=True,
            )
            monitor_t = threading.Thread(
                target=self._monitor_loop,
                args=(proc,),
                name=f"LiveRecorder-mon-{proc.pid}",
                daemon=True,
            )
            self._stderr_thread = stderr_t
            self._monitor_thread = monitor_t

        _register_recorder(self)
        stderr_t.start()
        monitor_t.start()
        self._log(f"开始无损录制（pid={proc.pid}）-> {self.out_path}")
        return self

    def _drain_stderr_loop(self, proc: subprocess.Popen) -> None:
        """持续读取并丢弃 ffmpeg stderr，防止管道缓冲区满导致阻塞，保留最后 20 行。"""
        pipe = proc.stderr
        if pipe is None:
            return
        try:
            while True:
                raw = pipe.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    with self._lock:
                        self._stderr_lines.append(line)
        except Exception:
            pass

    def _monitor_loop(self, proc: subprocess.Popen) -> None:
        """每 ~1 秒推送一次录制时长与文件大小状态，并在意外退出时及时收尾。"""
        while not self._stop_event.wait(timeout=1.0):
            rc = proc.poll()
            if rc is not None:
                with self._lock:
                    if self._returncode is None:
                        self._returncode = rc
                    if self._ended_mono is None:
                        self._ended_mono = time.monotonic()
                _unregister_recorder(self)
                snap = self.stats()
                self._log(
                    f"录制进程已结束（exit={rc}，时长={snap['elapsed_sec']:.1f}s，"
                    f"大小={snap['mb']:.2f} MB）"
                )
                return

            with self._lock:
                started = self._started_mono
            elapsed = max(0.0, time.monotonic() - started) if started is not None else 0.0
            nbytes = _safe_file_size(self.out_path)
            mb = nbytes / (1024 * 1024)
            mmss = _format_duration_mmss(elapsed)
            self._emit_status(f"录制中 {mmss} · {mb:.1f} MB")

    def stats(self) -> dict:
        """返回线程安全的录制状态快照。"""
        with self._lock:
            proc = self._proc
            started = self._started_mono
            ended = self._ended_mono
            rc = self._returncode
            err_tail = "\n".join(self._stderr_lines)
            remuxed = str(self._remuxed_mp4) if self._remuxed_mp4 is not None else None

        running = False
        if proc is not None:
            polled = proc.poll()
            if polled is None:
                running = True
            else:
                if rc is None or ended is None:
                    now = time.monotonic()
                    with self._lock:
                        if self._returncode is None:
                            self._returncode = polled
                        if self._ended_mono is None:
                            self._ended_mono = now
                        rc = self._returncode
                        ended = self._ended_mono

        if started is None:
            elapsed = 0.0
        elif running:
            elapsed = max(0.0, time.monotonic() - started)
        else:
            end_ref = ended if ended is not None else time.monotonic()
            elapsed = max(0.0, end_ref - started)

        nbytes = _safe_file_size(self.out_path)
        mb = round(nbytes / (1024 * 1024), 2)

        return {
            "running": running,
            "out_path": str(self.out_path),
            "elapsed_sec": round(elapsed, 2),
            "bytes": nbytes,
            "mb": mb,
            "returncode": rc,
            "error_tail": err_tail,
            "remuxed_mp4": remuxed,
        }

    def _stop_impl(self, timeout: float = 5.0, allow_remux: bool = True) -> dict:
        with self._stop_lock:
            with self._lock:
                if self._stopped:
                    need_stop = False
                    proc = None
                    monitor_t = None
                    stderr_t = None
                else:
                    self._stopped = True
                    need_stop = True
                    proc = self._proc
                    monitor_t = self._monitor_thread
                    stderr_t = self._stderr_thread

            if not need_stop:
                return self.stats()

            deadline = time.monotonic() + max(0.5, float(timeout))
            self._stop_event.set()

            if proc is not None:
                # Step 1: 向 stdin 写入 q\n 让 ffmpeg 优雅刷写容器尾部（最多等 2.5s）
                if proc.poll() is None:
                    stdin_pipe = proc.stdin
                    if stdin_pipe is not None:
                        try:
                            stdin_pipe.write(b"q\n")
                            stdin_pipe.flush()
                        except Exception:
                            pass
                        try:
                            stdin_pipe.close()
                        except Exception:
                            pass
                    wait1 = min(2.5, max(0.05, deadline - time.monotonic()))
                    try:
                        proc.wait(timeout=wait1)
                    except subprocess.TimeoutExpired:
                        pass

                # Step 2: 若仍存活则 terminate()（最多等 1.5s）
                if proc.poll() is None:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    wait2 = min(1.5, max(0.05, deadline - time.monotonic()))
                    try:
                        proc.wait(timeout=wait2)
                    except subprocess.TimeoutExpired:
                        pass

                # Step 3: 若仍存活则强制 kill() + wait(0.8s)
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    wait3 = min(0.8, max(0.05, deadline - time.monotonic()))
                    try:
                        proc.wait(timeout=wait3)
                    except subprocess.TimeoutExpired:
                        pass

                rc = proc.poll()
                now = time.monotonic()
                with self._lock:
                    self._returncode = rc
                    if self._ended_mono is None:
                        self._ended_mono = now

                # 关闭残留管道句柄
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except Exception:
                            pass

            _unregister_recorder(self)

            # 在剩余预算内回收后台线程
            cur = threading.current_thread()
            for th in (monitor_t, stderr_t):
                if th is not None and th.is_alive() and th is not cur:
                    rem = deadline - time.monotonic()
                    if rem > 0:
                        th.join(timeout=rem)

            # 可选：自动将 .ts 无损封装为 .mp4
            if (
                allow_remux
                and self.auto_remux_mp4
                and self.out_path.suffix.lower() == ".ts"
                and _safe_file_size(self.out_path) > 0
            ):
                try:
                    mp4 = remux_ts_to_mp4(
                        self.out_path,
                        ffmpeg_path=self.ffmpeg_path,
                    )
                    with self._lock:
                        self._remuxed_mp4 = mp4
                    self._log(f"已自动无损封装 MP4 -> {mp4}")
                except Exception as exc:
                    msg = f"自动封装 MP4 失败：{exc}"
                    with self._lock:
                        self._stderr_lines.append(msg)
                    self._log(msg)

            return self.stats()

    def stop(self, timeout: float = 5.0) -> dict:
        """幂等停止录制（含总超时预算、三级退出与可选自动封装 MP4），返回最终状态快照。"""
        return self._stop_impl(timeout=timeout, allow_remux=True)

    def __enter__(self) -> "LiveRecorder":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


def _register_recorder(recorder: LiveRecorder) -> None:
    with _REGISTRY_LOCK:
        _ACTIVE_RECORDERS.add(recorder)


def _unregister_recorder(recorder: LiveRecorder) -> None:
    with _REGISTRY_LOCK:
        _ACTIVE_RECORDERS.discard(recorder)


def stop_all_recorders(timeout: float = 3.0) -> None:
    """停止所有仍活跃的录制器（atexit 兜底，防止残留孤儿 ffmpeg.exe）。"""
    with _REGISTRY_LOCK:
        active = list(_ACTIVE_RECORDERS)
    for rec in active:
        try:
            if rec.is_running:
                rec._stop_impl(timeout=timeout, allow_remux=False)
        except Exception:
            try:
                proc = getattr(rec, "_proc", None)
                if proc is not None and proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=0.5)
            except Exception:
                pass


atexit.register(stop_all_recorders)
