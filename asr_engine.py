# -*- coding: utf-8 -*-
"""LivePot 实时语音识别与英译中引擎（Phase 1）。

架构：
  AudioTap (ffmpeg 独立第二路拉流 -> 16kHz mono s16le PCM)
      -> Segmenter (能量 VAD：静音 400ms 断句 / 最短 0.6s / 最长 12s 强制切)
      -> Transcriber (faster-whisper, language="en", 默认 small.en, CUDA 不可用自动回退 CPU int8)
      -> Translator (四级回退：ollama -> http(OpenAI兼容) -> argos(离线) -> 仅英文)
      -> on_caption(en, zh, meta)

设计约束：
- 绝不阻断主播放链路：任何依赖缺失、拉流失败、翻译异常只写日志/状态提示并安全降级。
- 绕开系统代理：访问 127.0.0.1（本地流代理 / Ollama）时强制禁用环境代理，防止 Clash TUN 环路卡死。
- 严格资源回收：stop() 时必须终止 ffmpeg 子进程并回收所有工作线程，不留僵尸进程。
"""
import collections
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import numpy as np

NO_WINDOW = 0x08000000 if os.name == "nt" else 0
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"

DEFAULT_TRANSLATE_CFG = {
    "enabled": False,
    "model": "small.en",
    "device": "auto",
    "translator": "ollama",
    "ollama_url": "http://127.0.0.1:11434",
    "ollama_model": "qwen2.5:7b-instruct",
    "api_base": "",
    "api_key": "",
    "api_model": "gpt-4o-mini",
    "font_size": 28,
    "opacity": 0.85,
    "lower_quality_audio": False,
}

# 访问 127.0.0.1 必须绕过系统代理（Clash TUN 模式下否则会环回卡死）
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# 常见 Whisper 静音幻觉短语过滤（小写比对）
_HALLUCINATION_EXACT = {
    "thank you.",
    "thank you",
    "thank you for watching.",
    "thank you for watching",
    "thank you for watching!",
    "thanks for watching.",
    "thanks for watching",
    "thanks for watching!",
    "see you next time.",
    "see you next time!",
    "please subscribe.",
    "please subscribe",
    "subscribe.",
    "you",
    "bye.",
    "bye",
    "...",
    "..",
}


def merge_translate_cfg(cfg):
    out = dict(DEFAULT_TRANSLATE_CFG)
    if isinstance(cfg, dict):
        for k, v in cfg.items():
            if v is not None:
                out[k] = v
    return out


def _is_local_url(url):
    try:
        host = (urllib.parse.urlparse(str(url)).hostname or "").lower()
        return host in ("127.0.0.1", "localhost", "::1")
    except Exception:
        return False


def _is_http_url(url):
    s = str(url or "").lower()
    return s.startswith("http://") or s.startswith("https://")


def _clean_proxy_env():
    env = os.environ.copy()
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
              "http_proxy", "https_proxy", "all_proxy"):
        env.pop(k, None)
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"
    return env


def _clean_en_text(text):
    t = re.sub(r"\s+", " ", (text or "")).strip()
    if len(t) < 2:
        return ""
    if t.lower() in _HALLUCINATION_EXACT:
        return ""
    # 去掉纯标点/符号
    if not re.search(r"[A-Za-z0-9]", t):
        return ""
    # 抑制 Whisper 在噪音/非英语段偶发的连续短语复读（如 "A B C A B C A B C"）
    t = re.sub(r"\b(\w+(?:\s+\w+){0,5})(?:\s+\1){2,}\b", r"\1", t, flags=re.IGNORECASE)
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) < 2:
        return ""
    return t


# ---------------------------------------------------------------------------
# 1. AudioTap：独立第二路 ffmpeg 拉音频 PCM (16kHz mono s16le)
# ---------------------------------------------------------------------------

class AudioTap:
    """用 ffmpeg 从独立流或本地文件拉取 16kHz 单声道 s16le PCM。"""

    def __init__(self, url, proxy=None, ffmpeg_path=None, headers=None,
                 realtime=False, log_fn=None):
        self.url = str(url)
        self.proxy = proxy
        self.ffmpeg_path = ffmpeg_path or shutil.which("ffmpeg") or "ffmpeg"
        self.headers = dict(headers) if headers else {}
        self.realtime = bool(realtime)
        self.log = log_fn or (lambda msg: None)
        self.proc = None
        self._lock = threading.Lock()
        self._stopped = False

    def build_cmd(self):
        cmd = [self.ffmpeg_path, "-hide_banner", "-loglevel", "error", "-nostdin"]
        is_http = _is_http_url(self.url)
        is_local = _is_local_url(self.url)

        if is_http:
            cmd += ["-rw_timeout", "20000000"]
            if not is_local:
                cmd += ["-reconnect", "1", "-reconnect_streamed", "1",
                        "-reconnect_delay_max", "3"]
            ua = self.headers.get("User-Agent") or UA
            cmd += ["-user_agent", ua]
            ref = self.headers.get("Referer")
            if ref:
                cmd += ["-referer", ref]
            extra = []
            for k, v in self.headers.items():
                if k.lower() in ("user-agent", "referer"):
                    continue
                extra.append(f"{k}: {v}")
            if extra:
                cmd += ["-headers", "\r\n".join(extra) + "\r\n"]
            if self.proxy and not is_local:
                cmd += ["-http_proxy", self.proxy]

        if self.realtime:
            cmd += ["-re"]

        cmd += ["-i", self.url, "-vn", "-ac", "1", "-ar", "16000",
                "-f", "s16le", "pipe:1"]
        return cmd

    def start(self):
        with self._lock:
            if self._stopped:
                return None
            cmd = self.build_cmd()
            env = _clean_proxy_env() if (_is_local_url(self.url) or not self.proxy) else None
            self.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                creationflags=NO_WINDOW,
            )
            return self.proc

    def read(self, nbytes=1600):
        proc = self.proc
        if proc is None or proc.stdout is None:
            return b""
        try:
            return proc.stdout.read(nbytes)
        except Exception:
            return b""

    def read_stderr_tail(self, limit=400):
        proc = self.proc
        if proc is None or proc.stderr is None:
            return ""
        try:
            data = proc.stderr.read()
            if isinstance(data, bytes):
                return data.decode("utf-8", errors="replace").strip()[-limit:]
            return str(data).strip()[-limit:]
        except Exception:
            return ""

    @property
    def pid(self):
        return self.proc.pid if self.proc else None

    @property
    def returncode(self):
        return self.proc.poll() if self.proc else None

    def stop(self):
        with self._lock:
            self._stopped = True
            proc = self.proc
            self.proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=2)
                    except Exception:
                        pass
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# 2. Segmenter：能量 VAD 分句（静音 400ms / 最短 0.6s / 最长 12s）
# ---------------------------------------------------------------------------

class Segmenter:
    """基于短时能量 + 自适应底噪的流式分句器。

    参数硬性指标（AGY-接手说明.md §11）：
    - silence_ms = 400ms 断句
    - min_sec = 0.6s（短于此丢弃）
    - max_sec = 12.0s 强制切分
    """

    def __init__(self, sample_rate=16000, frame_ms=50, silence_ms=400,
                 min_sec=0.6, max_sec=12.0, min_rms=0.008):
        self.sample_rate = int(sample_rate)
        self.frame_ms = int(frame_ms)
        self.frame_samples = int(self.sample_rate * self.frame_ms / 1000)
        self.frame_bytes = self.frame_samples * 2  # int16
        self.silence_frames_limit = max(1, int(round(silence_ms / self.frame_ms)))
        self.min_frames = max(1, int(round(min_sec * 1000 / self.frame_ms)))
        self.max_frames = max(self.min_frames, int(round(max_sec * 1000 / self.frame_ms)))
        self.min_rms = float(min_rms)

        self._raw_buf = bytearray()
        self._preroll = collections.deque(maxlen=4)  # 200ms 预卷，防切掉句首音节
        self._frames = []
        self._in_speech = False
        self._silence_count = 0
        self._noise_floor = self.min_rms * 0.5

    def _frame_rms(self, samples_f32):
        return float(np.sqrt(np.mean(samples_f32 * samples_f32) + 1e-12))

    def _is_speech(self, rms):
        # 动态阈值：在绝对底噪与自适应底噪之间取平衡，上限封顶避免背景乐压死人声
        thresh = max(self.min_rms, min(self._noise_floor * 2.2, 0.035))
        return rms >= thresh

    def feed(self, pcm_bytes, now=None):
        """喂入任意长度 s16le PCM 字节，返回就绪片段列表 [(audio_f32, seg_end_ts, dur_sec), ...]。"""
        if not pcm_bytes:
            return []
        now = time.monotonic() if now is None else now
        self._raw_buf.extend(pcm_bytes)
        out = []

        while len(self._raw_buf) >= self.frame_bytes:
            chunk = bytes(self._raw_buf[:self.frame_bytes])
            del self._raw_buf[:self.frame_bytes]
            f32 = np.frombuffer(chunk, dtype=np.int16).astype(np.float32) / 32768.0
            rms = self._frame_rms(f32)
            speech = self._is_speech(rms)

            if not self._in_speech:
                if speech:
                    self._in_speech = True
                    self._silence_count = 0
                    self._frames = list(self._preroll)
                    self._frames.append(f32)
                    self._preroll.clear()
                else:
                    # 缓慢追踪静音底噪
                    self._noise_floor = 0.92 * self._noise_floor + 0.08 * min(rms, 0.03)
                    self._preroll.append(f32)
            else:
                self._frames.append(f32)
                if speech:
                    self._silence_count = 0
                else:
                    self._silence_count += 1
                    self._noise_floor = 0.98 * self._noise_floor + 0.02 * min(rms, 0.03)

                # 条件 1：达到最长 12s，强制切分
                if len(self._frames) >= self.max_frames:
                    seg = np.concatenate(self._frames)
                    dur = len(seg) / self.sample_rate
                    out.append((seg, now, dur))
                    self._frames = []
                    self._in_speech = False
                    self._silence_count = 0
                # 条件 2：静音达到 400ms
                elif self._silence_count >= self.silence_frames_limit:
                    # 去掉尾端多余静音，保留 2 帧自然尾音
                    trim = max(0, self._silence_count - 2)
                    kept = self._frames[:-trim] if trim > 0 else self._frames
                    if len(kept) >= self.min_frames:
                        seg = np.concatenate(kept)
                        dur = len(seg) / self.sample_rate
                        out.append((seg, now, dur))
                    self._frames = []
                    self._in_speech = False
                    self._silence_count = 0
        return out

    def flush(self, now=None):
        """流结束时冲出尾部残余有效音频（>= min_sec）。"""
        now = time.monotonic() if now is None else now
        if self._in_speech and len(self._frames) >= self.min_frames:
            seg = np.concatenate(self._frames)
            dur = len(seg) / self.sample_rate
            self._frames = []
            self._in_speech = False
            self._silence_count = 0
            return [(seg, now, dur)]
        self._frames = []
        self._in_speech = False
        self._silence_count = 0
        return []


# ---------------------------------------------------------------------------
# 3. Transcriber：faster-whisper 懒加载 + CUDA 自动回退 CPU int8 + 防幻觉
# ---------------------------------------------------------------------------

class Transcriber:
    """faster-whisper 英文转写封装（懒加载、CUDA 失败单行警告自动回退 CPU int8）。"""

    def __init__(self, model_name="small.en", device="auto", log_fn=None):
        self.model_name = model_name or "small.en"
        self.requested_device = (device or "auto").lower()
        self.log = log_fn or (lambda msg: None)
        self._model = None
        self._lock = threading.Lock()
        self.device_used = None
        self.compute_type = None

    def _cuda_available(self):
        try:
            import ctranslate2
            return ctranslate2.get_cuda_device_count() > 0
        except Exception:
            return False

    def _load_cpu(self, WhisperModel):
        self.device_used = "cpu"
        self.compute_type = "int8"
        self.log(f"加载语音模型：{self.model_name}（device=cpu, compute_type=int8）…")
        return WhisperModel(self.model_name, device="cpu", compute_type="int8")

    def ensure_loaded(self):
        with self._lock:
            if self._model is not None:
                return self._model
            try:
                from faster_whisper import WhisperModel
            except ImportError as exc:
                raise RuntimeError(
                    "未安装 faster-whisper，请执行：pip install faster-whisper"
                ) from exc

            want_cuda = (
                self.requested_device == "cuda"
                or (self.requested_device == "auto" and self._cuda_available())
            )
            if want_cuda:
                try:
                    self.log(f"尝试加载语音模型：{self.model_name}（device=cuda, compute_type=float16）…")
                    m = WhisperModel(self.model_name, device="cuda", compute_type="float16")
                    self.device_used = "cuda"
                    self.compute_type = "float16"
                    self._model = m
                    self.log(f"语音模型已就绪：{self.model_name}（cuda / float16）")
                    return self._model
                except Exception as exc:
                    if self.requested_device == "cuda":
                        self.log(f"警告：CUDA 加载失败（{exc}），自动回退 CPU int8。")
                    else:
                        self.log(f"警告：CUDA 不可用（{exc}），自动回退 CPU int8。")

            self._model = self._load_cpu(WhisperModel)
            self.log(f"语音模型已就绪：{self.model_name}（cpu / int8）")
            return self._model

    def _run_transcribe(self, model, audio_f32):
        segments, _info = model.transcribe(
            audio_f32,
            language="en",
            beam_size=1,
            best_of=1,
            vad_filter=True,
            condition_on_previous_text=False,
            no_speech_threshold=0.6,
        )
        parts = []
        for seg in segments:
            txt = (getattr(seg, "text", "") or "").strip()
            if txt:
                parts.append(txt)
        return _clean_en_text(" ".join(parts))

    def transcribe(self, audio_f32):
        """转写 16kHz float32 单声道音频，返回 (english_text, asr_elapsed_sec)。"""
        model = self.ensure_loaded()
        t0 = time.monotonic()
        try:
            text = self._run_transcribe(model, audio_f32)
            return text, time.monotonic() - t0
        except Exception as exc:
            # ctranslate2 在缺 cublas/cudnn 时往往到第一次推理才抛 RuntimeError
            if self.device_used == "cuda":
                self.log(f"警告：CUDA 推理失败（{exc}），自动回退 CPU int8。")
                from faster_whisper import WhisperModel
                with self._lock:
                    self._model = self._load_cpu(WhisperModel)
                    model = self._model
                t1 = time.monotonic()
                text = self._run_transcribe(model, audio_f32)
                return text, time.monotonic() - t1
            raise


# ---------------------------------------------------------------------------
# 4. Translator：四级回退（ollama -> http -> argos -> 仅英文）
# ---------------------------------------------------------------------------

class Translator:
    """英→中翻译器，四级回退：ollama -> http(OpenAI兼容) -> argos(离线) -> none(仅英文)。"""

    def __init__(self, cfg=None, log_fn=None, custom_fn=None):
        self.cfg = merge_translate_cfg(cfg)
        self.log = log_fn or (lambda msg: None)
        self._custom_fn = custom_fn
        self.backend = "none"
        self.backend_detail = ""
        self._argos_translator = None
        self._initialized = False
        self._lock = threading.Lock()

    def _opener_for(self, url):
        if _is_local_url(url):
            return _NO_PROXY_OPENER
        return urllib.request.build_opener()

    def _probe_ollama(self):
        base = (self.cfg.get("ollama_url") or "http://127.0.0.1:11434").rstrip("/")
        model = (self.cfg.get("ollama_model") or "qwen2.5:7b-instruct").strip()
        try:
            req = urllib.request.Request(f"{base}/api/tags", method="GET")
            with self._opener_for(base).open(req, timeout=2.0) as resp:
                if getattr(resp, "status", 200) != 200:
                    return False
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            models = [m.get("name", "") for m in (data.get("models") or [])]
            if not models:
                self.log("Ollama 服务在线但未拉取任何模型，尝试下一级翻译后端。")
                return False
            if model not in models and not any(m.startswith(model.split(":")[0]) for m in models):
                self.log(f"Ollama 未找到模型 {model}（已有：{', '.join(models[:3])}），尝试下一级。")
                return False
            self.backend = "ollama"
            self.backend_detail = f"{base} ({model})"
            return True
        except Exception:
            return False

    def _probe_http(self):
        base = (self.cfg.get("api_base") or "").strip()
        key = (self.cfg.get("api_key") or "").strip()
        if base and key:
            self.backend = "http"
            self.backend_detail = f"{base.rstrip('/')} ({self.cfg.get('api_model') or 'gpt-4o-mini'})"
            return True
        return False

    def _probe_argos(self):
        try:
            import argostranslate.package as argos_pkg
            import argostranslate.settings as argos_st
            import argostranslate.translate as argos_tr
        except Exception as exc:
            self.log(f"argostranslate 不可用（{exc}），尝试下一级。")
            return False

        def _attach_offline_sentencizer(tr_obj):
            class _SimpleEnSentencizer:
                def split_sentences(self, text):
                    parts = [
                        p.strip()
                        for p in re.split(r"(?<=[.!?])\s+", (text or "").strip())
                        if p.strip()
                    ]
                    return parts or ([text.strip()] if (text or "").strip() else [])

            sbd = _SimpleEnSentencizer()
            for obj in (tr_obj, getattr(tr_obj, "underlying", None)):
                if obj is not None and hasattr(obj, "sentencizer"):
                    obj.sentencizer = sbd
            return tr_obj

        def _find_en_zh():
            langs = argos_tr.get_installed_languages()
            en = next((l for l in langs if l.code == "en"), None)
            zh = next((l for l in langs if l.code in ("zh", "zt")), None)
            if en and zh:
                tr = en.get_translation(zh)
                if tr is not None:
                    return _attach_offline_sentencizer(tr)
            return None

        def _fetch_bytes(url, timeout=30):
            last_err = None
            openers = [urllib.request.build_opener(), _NO_PROXY_OPENER]
            for op in openers:
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": UA})
                    with op.open(req, timeout=timeout) as resp:
                        return resp.read()
                except Exception as e:
                    last_err = e
            raise last_err

        try:
            tr = _find_en_zh()
            if tr is None:
                import tempfile
                from pathlib import Path as _Path
                self.log("argos 首次运行：正在下载离线英→中翻译包（约 50~100MB）…")
                # 绕开 argostranslate 1.11.0 索引失败时无限递归的 bug，受控拉取索引
                index_urls = [
                    "https://cdn.jsdelivr.net/gh/argosopentech/argospm-index@main/index.json",
                    str(getattr(argos_st, "remote_package_index", "")),
                ]
                raw_index = None
                for iu in index_urls:
                    if not iu:
                        continue
                    try:
                        raw_index = _fetch_bytes(iu, timeout=15)
                        break
                    except Exception:
                        continue
                if not raw_index:
                    self.log("argos 索引拉取失败，降级为仅英文字幕。")
                    return False
                items = json.loads(raw_index.decode("utf-8", errors="replace"))
                cands = [x for x in items if x.get("from_code") == "en" and x.get("to_code") == "zh"]
                if not cands:
                    self.log("argos 索引中未找到 en->zh 语言包，降级为仅英文字幕。")
                    return False
                links = cands[-1].get("links") or []
                model_bytes = None
                for link in links:
                    try:
                        model_bytes = _fetch_bytes(link, timeout=90)
                        break
                    except Exception:
                        continue
                if not model_bytes:
                    self.log("argos 语言包下载失败，降级为仅英文字幕。")
                    return False
                tmp_path = _Path(tempfile.gettempdir()) / f"livepot_argos_en_zh_{os.getpid()}.argosmodel"
                try:
                    tmp_path.write_bytes(model_bytes)
                    argos_pkg.install_from_path(tmp_path)
                finally:
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
                tr = _find_en_zh()
            if tr is None:
                return False
            self._argos_translator = tr
            self.backend = "argos"
            self.backend_detail = "argostranslate en->zh (offline)"
            return True
        except Exception as exc:
            self.log(f"argos 离线翻译初始化失败（{exc}），降级为仅英文字幕。")
            return False

    def init_backend(self):
        with self._lock:
            if self._initialized:
                return self.backend
            self._initialized = True
            if self._custom_fn is not None:
                self.backend = "custom"
                self.backend_detail = "custom"
                self.log("翻译后端：custom")
                return self.backend

            pref = (self.cfg.get("translator") or "ollama").strip().lower()
            if pref in ("none", "off", "en"):
                self.backend = "none"
                self.log("翻译后端：none（仅英文字幕）")
                return self.backend

            order_map = {
                "ollama": ("ollama", "http", "argos"),
                "auto": ("ollama", "http", "argos"),
                "http": ("http", "argos"),
                "argos": ("argos",),
            }
            order = order_map.get(pref, ("ollama", "http", "argos"))
            probes = {
                "ollama": self._probe_ollama,
                "http": self._probe_http,
                "argos": self._probe_argos,
            }
            for name in order:
                if probes[name]():
                    self.log(f"翻译后端：{self.backend}（{self.backend_detail}）")
                    return self.backend

            self.backend = "none"
            self.log("翻译后端：none（仅英文字幕；可安装 Ollama、填写 API Key 或安装 argostranslate 开启中文翻译）")
            return self.backend

    def _call_ollama(self, text):
        base = (self.cfg.get("ollama_url") or "http://127.0.0.1:11434").rstrip("/")
        model = (self.cfg.get("ollama_model") or "qwen2.5:7b-instruct").strip()
        payload = json.dumps({
            "model": model,
            "stream": False,
            "messages": [
                {"role": "system", "content": "Translate English speech to concise Simplified Chinese subtitles. Output ONLY the Chinese translation."},
                {"role": "user", "content": text},
            ],
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{base}/api/chat",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self._opener_for(base).open(req, timeout=12.0) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        msg = (data.get("message") or {}).get("content") or data.get("response") or ""
        return msg.strip()

    def _call_http(self, text):
        base = (self.cfg.get("api_base") or "").strip().rstrip("/")
        key = (self.cfg.get("api_key") or "").strip()
        model = (self.cfg.get("api_model") or "gpt-4o-mini").strip()
        endpoint = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        payload = json.dumps({
            "model": model,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": "Translate English speech to concise Simplified Chinese subtitles. Output ONLY the Chinese translation."},
                {"role": "user", "content": text},
            ],
        }).encode("utf-8")
        last_exc = None
        for attempt in range(3):  # 初次 + 重试 2 次（§11.7）
            try:
                req = urllib.request.Request(
                    endpoint,
                    data=payload,
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {key}",
                    },
                    method="POST",
                )
                with self._opener_for(endpoint).open(req, timeout=12.0) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                choices = data.get("choices") or []
                if choices:
                    content = (choices[0].get("message") or {}).get("content") or ""
                    return content.strip()
                return ""
            except Exception as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(0.6 * (attempt + 1))
        self.log(f"HTTP 翻译失败（已重试 2 次，回落原文）：{last_exc}")
        return ""

    def _call_argos(self, text):
        if self._argos_translator is None:
            return ""
        raw = self._argos_translator.translate(text) or ""
        # 过滤 argos 偶发在残缺短语尾端输出的私用区/替代字符
        cleaned = re.sub(r"[\ue000-\uf8ff\ufffd]+", "", raw)
        # 抑制 NMT 解码偶发的重复循环（同一 1~4 字片段连续重复 4 次以上）
        cleaned = re.sub(r"(.{1,4}?)\1{3,}", r"\1", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        # 极端膨胀保护（正常英译中字数通常不超过英文字符数的 2.5 倍）
        max_len = max(60, int(len(text) * 2.5))
        if len(cleaned) > max_len:
            cleaned = cleaned[:max_len].rstrip() + "…"
        return cleaned

    def translate(self, en_text):
        """翻译英文到中文，返回 (zh_text, trans_elapsed_sec)。失败回落空串（仅展示英文）。"""
        if not en_text:
            return "", 0.0
        if not self._initialized:
            self.init_backend()
        t0 = time.monotonic()
        try:
            if self._custom_fn is not None:
                zh = (self._custom_fn(en_text) or "").strip()
                return zh, time.monotonic() - t0
            if self.backend == "ollama":
                return self._call_ollama(en_text), time.monotonic() - t0
            if self.backend == "http":
                return self._call_http(en_text), time.monotonic() - t0
            if self.backend == "argos":
                return self._call_argos(en_text), time.monotonic() - t0
            return "", 0.0
        except Exception as exc:
            self.log(f"翻译异常（{self.backend}，回落原文）：{exc}")
            return "", time.monotonic() - t0


# ---------------------------------------------------------------------------
# 5. CaptionController & start_caption：总控与生命周期管理
# ---------------------------------------------------------------------------

class CaptionController:
    """管理 AudioTap + Segmenter + Transcriber + Translator 全生命周期。"""

    def __init__(self, url, proxy=None, cfg=None, on_caption=None, on_status=None,
                 log_fn=None, resolve_fn=None, realtime=False, headers=None,
                 ffmpeg_path=None, translator_override=None, retry_delay=30.0):
        self.url = url
        self.proxy = proxy
        self.cfg = merge_translate_cfg(cfg)
        self.on_caption = on_caption or (lambda en, zh, meta: None)
        self.on_status = on_status or (lambda msg: None)
        self.log = log_fn or (lambda msg: None)
        self.resolve_fn = resolve_fn
        self.realtime = bool(realtime)
        self.headers = dict(headers) if headers else {}
        self.ffmpeg_path = ffmpeg_path
        self.retry_delay = float(retry_delay)

        self._stop_event = threading.Event()
        self._model_ready = threading.Event()
        self._seg_queue = queue.Queue(maxsize=16)
        self._tap = None
        self._tap_lock = threading.Lock()
        self._threads = []
        self._started_at = time.monotonic()
        self._first_caption_ts = None

        self.transcriber = Transcriber(
            model_name=self.cfg.get("model", "small.en"),
            device=self.cfg.get("device", "auto"),
            log_fn=self.log,
        )
        self.translator = Translator(
            cfg=self.cfg,
            log_fn=self.log,
            custom_fn=translator_override,
        )
        self._stats_lock = threading.Lock()
        self._stats = {
            "count": 0,
            "asr_ms": [],
            "trans_ms": [],
            "total_ms": [],
            "first_caption_sec": None,
            "dropped_empty": 0,
            "errors": 0,
            "backend": "none",
            "device": None,
            "model": self.cfg.get("model", "small.en"),
        }

    def start(self):
        self._started_at = time.monotonic()
        t_worker = threading.Thread(target=self._worker_loop, name="LivePot-ASR-Worker", daemon=True)
        t_reader = threading.Thread(target=self._reader_loop, name="LivePot-Audio-Tap", daemon=True)
        self._threads = [t_reader, t_worker]
        t_worker.start()
        t_reader.start()
        return self

    def is_running(self):
        return not self._stop_event.is_set() and any(t.is_alive() for t in self._threads)

    def stats(self):
        with self._stats_lock:
            s = dict(self._stats)
            s["asr_ms"] = list(self._stats["asr_ms"])
            s["trans_ms"] = list(self._stats["trans_ms"])
            s["total_ms"] = list(self._stats["total_ms"])
            return s

    def _resolve_stream(self):
        if self.resolve_fn is None:
            return self.url, self.proxy, self.headers, self.realtime
        last_exc = None
        for attempt in range(3):
            if self._stop_event.is_set():
                return None, None, {}, self.realtime
            try:
                res = self.resolve_fn()
                if isinstance(res, dict):
                    return (
                        res.get("stream_url") or self.url,
                        res.get("proxy", self.proxy),
                        res.get("headers") or self.headers,
                        bool(res.get("realtime", self.realtime)),
                    )
                if isinstance(res, (tuple, list)) and len(res) >= 1:
                    u = res[0]
                    p = res[1] if len(res) > 1 else self.proxy
                    h = res[2] if len(res) > 2 else self.headers
                    rt = bool(res[3]) if len(res) > 3 else self.realtime
                    return u, p, h, rt
                return str(res), self.proxy, self.headers, self.realtime
            except Exception as exc:
                last_exc = exc
                self.log(f"翻译拉流解析失败（第 {attempt + 1}/3 次）：{exc}")
                if attempt < 2:
                    self._stop_event.wait(1.0)
        raise RuntimeError(f"无法解析翻译拉流地址：{last_exc}")

    def _enqueue_segments(self, segs):
        for item in segs:
            if self._stop_event.is_set():
                return
            try:
                self._seg_queue.put(item, timeout=0.5)
            except queue.Full:
                # 队列满说明算力跟不上：丢弃最旧一条保实时性
                try:
                    self._seg_queue.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self._seg_queue.put_nowait(item)
                except queue.Full:
                    pass

    def _reader_loop(self):
        # 直播模式下等 ASR 与翻译器加载完成后再贴着直播前沿拉流，避免首句在队列积压 5~10 秒
        if not self.realtime:
            while not self._model_ready.is_set() and not self._stop_event.is_set():
                self._model_ready.wait(timeout=0.2)
            if self._stop_event.is_set():
                return
        fail_count = 0
        try:
            while not self._stop_event.is_set():
                try:
                    stream_url, proxy, headers, realtime = self._resolve_stream()
                except Exception as exc:
                    fail_count += 1
                    self.log(f"翻译拉流失败（{fail_count}/3）：{exc}")
                    self.on_status(f"字幕拉流失败（{fail_count}/3）")
                    if fail_count >= 3:
                        self.log("翻译拉流连续失败 3 次，停止字幕。")
                        break
                    if self._stop_event.wait(self.retry_delay):
                        break
                    continue

                if not stream_url or self._stop_event.is_set():
                    break

                tap = AudioTap(
                    stream_url,
                    proxy=proxy,
                    ffmpeg_path=self.ffmpeg_path,
                    headers=headers,
                    realtime=realtime,
                    log_fn=self.log,
                )
                with self._tap_lock:
                    if self._stop_event.is_set():
                        break
                    self._tap = tap

                self.log(f"字幕音频流启动（{'点播 1x' if realtime else '直播实时'}）…")
                tap.start()
                seg = Segmenter()
                got_bytes = 0
                try:
                    while not self._stop_event.is_set():
                        chunk = tap.read(1600)
                        if not chunk:
                            break
                        got_bytes += len(chunk)
                        if fail_count > 0 and got_bytes > 32000:
                            fail_count = 0
                        ready = seg.feed(chunk)
                        if ready:
                            self._enqueue_segments(ready)
                finally:
                    tail = seg.flush()
                    if tail and not self._stop_event.is_set():
                        self._enqueue_segments(tail)
                    err_tail = tap.read_stderr_tail()
                    rc = tap.returncode
                    tap.stop()
                    with self._tap_lock:
                        if self._tap is tap:
                            self._tap = None

                if self._stop_event.is_set():
                    break

                # 点播正常读到 EOF（且已拿到有效音频）则自然结束，不再重连
                if realtime and got_bytes > 32000 and (rc in (0, None)):
                    self.log("点播音频流已播完，字幕等待最后一句完成。")
                    self.on_status("字幕已完成")
                    break

                fail_count += 1
                self.log(f"字幕音频流中断（已收 {got_bytes}B, rc={rc}, {fail_count}/3）"
                         + (f"：{err_tail}" if err_tail else ""))
                if fail_count >= 3:
                    self.log("字幕音频流连续中断 3 次，已停止实时翻译。")
                    self.on_status("字幕拉流失败，已停止")
                    break
                self.on_status(f"音频流中断，{int(self.retry_delay)} 秒后重试（{fail_count}/3）…")
                if self._stop_event.wait(self.retry_delay):
                    break
        finally:
            try:
                self._seg_queue.put(None, timeout=1.0)
            except Exception:
                pass

    def _worker_loop(self):
        try:
            self.on_status(f"正在加载语音模型 {self.transcriber.model_name} …")
            self.transcriber.ensure_loaded()
            with self._stats_lock:
                self._stats["device"] = self.transcriber.device_used
        except Exception as exc:
            self.log(f"实时翻译启动失败：{exc}")
            self.on_status(str(exc))
            self._stop_event.set()
            with self._tap_lock:
                if self._tap is not None:
                    self._tap.stop()
            return

        backend = self.translator.init_backend()
        with self._stats_lock:
            self._stats["backend"] = backend
        self._model_ready.set()
        self.on_status(
            f"实时翻译就绪（{self.transcriber.model_name}/{self.transcriber.device_used} · {backend}）"
        )

        while not self._stop_event.is_set():
            try:
                item = self._seg_queue.get(timeout=0.3)
            except queue.Empty:
                continue
            if item is None:
                break
            audio_f32, seg_end_ts, dur_sec = item
            if self._stop_event.is_set():
                break
            try:
                en_text, asr_sec = self.transcriber.transcribe(audio_f32)
                if not en_text:
                    with self._stats_lock:
                        self._stats["dropped_empty"] += 1
                    continue
                if self._stop_event.is_set():
                    break
                zh_text, trans_sec = self.translator.translate(en_text)
                now = time.monotonic()
                total_ms = (now - seg_end_ts) * 1000.0
                asr_ms = asr_sec * 1000.0
                trans_ms = trans_sec * 1000.0

                with self._stats_lock:
                    self._stats["count"] += 1
                    self._stats["asr_ms"].append(asr_ms)
                    self._stats["trans_ms"].append(trans_ms)
                    self._stats["total_ms"].append(total_ms)
                    self._stats["device"] = self.transcriber.device_used
                    if self._first_caption_ts is None:
                        self._first_caption_ts = now
                        self._stats["first_caption_sec"] = now - self._started_at
                    idx = self._stats["count"]

                meta = {
                    "index": idx,
                    "dur_sec": dur_sec,
                    "asr_ms": asr_ms,
                    "trans_ms": trans_ms,
                    "total_ms": total_ms,
                    "backend": self.translator.backend,
                    "device": self.transcriber.device_used,
                }
                self.on_caption(en_text, zh_text, meta)
            except Exception as exc:
                with self._stats_lock:
                    self._stats["errors"] += 1
                self.log(f"字幕处理出错：{exc}")

    def stop(self):
        self._stop_event.set()
        with self._tap_lock:
            tap = self._tap
            self._tap = None
        if tap is not None:
            tap.stop()
        try:
            self._seg_queue.put_nowait(None)
        except queue.Full:
            try:
                self._seg_queue.get_nowait()
                self._seg_queue.put_nowait(None)
            except Exception:
                pass
        cur = threading.current_thread()
        for t in self._threads:
            if t is not cur and t.is_alive():
                t.join(timeout=4.0)
        self._threads = []


def start_caption(url, proxy=None, cfg=None, on_caption=None, on_status=None,
                  log_fn=None, resolve_fn=None, realtime=False, headers=None,
                  ffmpeg_path=None, translator_override=None, retry_delay=30.0):
    """启动实时英译中字幕流水线，返回 CaptionController（调用 .stop() 回收全部资源）。"""
    ctrl = CaptionController(
        url=url,
        proxy=proxy,
        cfg=cfg,
        on_caption=on_caption,
        on_status=on_status,
        log_fn=log_fn,
        resolve_fn=resolve_fn,
        realtime=realtime,
        headers=headers,
        ffmpeg_path=ffmpeg_path,
        translator_override=translator_override,
        retry_delay=retry_delay,
    )
    return ctrl.start()
