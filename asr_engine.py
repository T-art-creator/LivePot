# -*- coding: utf-8 -*-
"""LivePot 实时语音识别与英译中引擎（Phase 2 · 质量预设 / 术语词表 / 双语 SRT 导出）。

架构：
  AudioTap (ffmpeg 独立第二路拉流 -> 16kHz mono s16le PCM)
      -> Segmenter (能量 VAD：按预设静音 300~500ms 断句 / 最短 0.6s / 最长 8~12s 强制切)
      -> Transcriber (faster-whisper, language="en", 默认 small.en, CUDA 不可用自动回退 CPU int8)
      -> Translator (四级回退：ollama -> http(OpenAI兼容) -> argos(离线) -> 仅英文；内置+自定义术语词表)
      -> on_caption(en, zh, meta) + 可选 SrtRecorder 实时录制 UTF-8-SIG 双语 .srt

设计约束：
- 绝不阻断主播放链路：任何依赖缺失、拉流失败、翻译初始化超时或异常只写日志/状态提示并安全降级。
- 绕开系统代理：访问 127.0.0.1（本地流代理 / Ollama）时强制禁用环境代理，防止 Clash TUN 环路卡死。
- 严格资源回收：AudioTap.stop() 与 CaptionController.stop() 全程带总超时兜底，不留僵尸进程。
"""
import collections
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

import numpy as np
from runtime_support import register_cuda_dlls

NO_WINDOW = 0x08000000 if os.name == "nt" else 0
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"
BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CACHE_DIR = BASE_DIR / "cache"

QUALITY_PRESETS = {
    "fast": {
        "label": "极速（低延迟）",
        "model": "tiny.en",
        "beam_size": 1,
        "silence_ms": 300,
        "max_sec": 3.5,
    },
    "balanced": {
        "label": "均衡（推荐）",
        "model": "small.en",
        "beam_size": 3,
        "silence_ms": 350,
        "max_sec": 5.0,
    },
    "accurate": {
        "label": "高精度",
        "model": "small.en",
        "beam_size": 3,
        "silence_ms": 500,
        "max_sec": 7.0,
    },
}

DEFAULT_GLOSSARY = {
    "plant the spike": "安放爆能器",
    "spike": "爆能器",
    "save the rifle": "保枪",
    "peek": "拉身位",
    "deagle": "沙鹰",
    "no scope": "盲狙",
    "noscope": "盲狙",
    "clutch": "残局",
    "defuse": "拆包",
    "ace": "五杀",
    "eco round": "经济局",
    "headshot": "爆头",
    "flashbang": "闪光弹",
    "molotov": "燃烧瓶",
    "overtime": "加时赛",
    "semifinal": "半决赛",
    "semi-final": "半决赛",
    "quarterfinal": "四分之一决赛",
    "quarter-final": "四分之一决赛",
    "grand final": "总决赛",
    "playoffs": "季后赛",
    "streamer": "主播",
    "buff": "加强",
    "nerf": "削弱",
    "cooldown": "冷却",
    "ultimate": "大招",
    "respawn": "复活",
    "leaderboard": "排行榜",
    "patch notes": "更新日志",
    "benchmark": "基准测试",
    "latency": "延迟",
    "throughput": "吞吐量",
}

# 离线翻译（argos）针对专业术语常见的字面直译修正（仅当对应英文术语确在原文中出现时生效）
_LITERAL_MISTRANSLATIONS = {
    "plant the spike": ("种下这个钉子", "种下钉子", "种植尖刺", "种植尖峰", "种下这个尖峰"),
    "spike": ("钉子", "尖峰", "尖刺"),
    "save the rifle": ("省省枪去", "省省枪", "保存步枪", "保存来复枪", "救步枪"),
    "peek": ("偷看", "窥视", "窥探"),
    "no scope": ("无瞄准镜", "没有瞄准镜", "无范围", "没有范围", "无作用域"),
    "noscope": ("无瞄准镜", "没有瞄准镜", "无范围", "没有范围", "无作用域"),
    "deagle": ("迪格尔", "迪戈尔", "德格尔", "戴格尔", "迪格勒", "迪格"),
    "clutch": ("离合器", "手拿包"),
    "defuse": ("拆除引信", "解除引信", "缓和炸弹"),
    "ace": ("王牌", "爱司"),
    "eco round": ("生态回合", "生态轮", "环保回合", "环保轮", "经济轮"),
    "headshot": ("爆头照", "大头照", "头像照", "头部射击"),
    "flashbang": ("闪光炸弹", "闪光爆炸", "闪爆"),
    "molotov": ("莫洛托夫鸡尾酒", "莫洛托夫"),
    "overtime": ("加班时间", "加班", "超时"),
    "streamer": ("流媒体播放器", "流媒体人", "流光", "飘带", "彩带"),
    "buff": ("浅黄色", "水牛皮", "抛光"),
    "nerf": ("软弹枪", "海绵枪"),
    "cooldown": ("冷静期", "降温"),
    "respawn": ("重新产卵", "重新生成"),
    "leaderboard": ("领导委员会", "领导板", "领袖榜"),
    "patch notes": ("修补程序说明", "补丁笔记", "补丁说明"),
}

SOURCE_LANGS = {
    "en": "英语 (en)",
    "ja": "日语 (ja)",
    "ko": "韩语 (ko)",
    "auto": "自动检测 (auto)",
}

_SOURCE_LANG_PROMPT_NAME = {
    "en": "English",
    "ja": "Japanese",
    "ko": "Korean",
    "auto": "foreign language",
}


def resolve_asr_model_and_lang(model_name, source_lang="en", use_pivot_translate=False):
    """根据源语言解析 Whisper 模型名、language 参数与 task（英→保持 *.en，日/韩/自动→切换多语孪生模型）。"""
    lang_key = str(source_lang or "en").strip().lower()
    if lang_key not in SOURCE_LANGS:
        lang_key = "en"
    eff_model = (model_name or "small.en").strip()
    if lang_key == "en":
        return eff_model, "en", "transcribe"
    # 日/韩/自动检测不可用纯英文 *.en 模型，自动切换对应多语模型
    if eff_model.endswith(".en"):
        eff_model = eff_model[:-3]
    whisper_lang = None if lang_key == "auto" else lang_key
    whisper_task = "translate" if use_pivot_translate else "transcribe"
    return eff_model, whisper_lang, whisper_task


DEFAULT_TRANSLATE_CFG = {
    "enabled": False,
    "source_lang": "en",           # en | ja | ko | auto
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
    "quality_preset": "balanced",
    "display_mode": "bilingual",   # bilingual | zh | en
    "glossary_enabled": True,
    "glossary_domain": "general",  # Gaming terms are ambiguous outside esports.
    "glossary": {},                # user overrides {"en term": "中文译名"}
    "auto_export_srt": False,
    "max_pending_segments": 3,
    "max_caption_age_sec": 8.0,
    "translation_timeout_sec": 5.0,
    "context_sentences": 2,
    "asr_hotwords": "",
    "win_x": None,
    "win_y": None,
    "win_w": None,
}

# 访问 127.0.0.1 必须绕过系统代理（Clash TUN 模式下否则会环回卡死）
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# 进程内模型缓存与硬件检测缓存：避免每次打开翻译重复联网/重复读盘（从 ~25s 降至 <0.1s）
_MODEL_CACHE_LOCK = threading.Lock()
_WHISPER_MODEL_CACHE = {}   # (model_name, device, compute_type) -> WhisperModel
_ARGOS_ENGINE_CACHE = {}    # (model_dir, sp_model_path) -> _DirectArgosEngine
_OLLAMA_DOWN_CACHE = {}     # base_url -> monotonic_ts (30s negative cache, bypassed by force_probe)
_OLLAMA_DOWN_TTL = 30.0
_CUDA_READY_LOCK = threading.Lock()
_CUDA_READY_CACHE = None    # None | (bool, str)
_PREWARM_LOCK = threading.Lock()
_PREWARM_IN_FLIGHT = set()


def _optimal_cpu_threads():
    """返回 CPU 推理最优线程数（物理核心近似值，避免默认 4 线程浪费多核性能，也避免超线程争抢）。"""
    cnt = os.cpu_count() or 4
    return max(4, min(8, cnt // 2 if cnt >= 8 else cnt))


def clear_model_caches():
    """清空进程内 Whisper / Argos 模型缓存、Ollama 负缓存与 CUDA 探测缓存（释放显存/内存或供测试隔离）。"""
    global _CUDA_READY_CACHE
    with _MODEL_CACHE_LOCK:
        _WHISPER_MODEL_CACHE.clear()
        _ARGOS_ENGINE_CACHE.clear()
        _OLLAMA_DOWN_CACHE.clear()
    with _CUDA_READY_LOCK:
        _CUDA_READY_CACHE = None


def _cuda_runtime_ready(force=False):
    """快速探测 CUDA 12 运行库是否真正可执行推理（<5ms，避免加载到残缺 CUDA 后首句崩溃重装）。

    返回 (ready: bool, detail: str)。
    """
    global _CUDA_READY_CACHE
    register_cuda_dlls()
    with _CUDA_READY_LOCK:
        if not force and _CUDA_READY_CACHE is not None:
            return _CUDA_READY_CACHE

    cuda_devices = 0
    try:
        import ctranslate2
        cuda_devices = int(ctranslate2.get_cuda_device_count())
    except Exception:
        cuda_devices = 0

    if cuda_devices <= 0:
        res = (False, "未检测到 CUDA GPU")
    elif os.name == "nt":
        import ctypes
        cublas_ok = False
        cudnn_ok = False
        for dll in ("cublas64_12.dll",):
            try:
                ctypes.WinDLL(dll)
                cublas_ok = True
                break
            except OSError:
                pass
        for dll in ("cudnn64_9.dll",):
            try:
                ctypes.WinDLL(dll)
                cudnn_ok = True
                break
            except OSError:
                pass
        if cublas_ok and cudnn_ok:
            res = (True, f"{cuda_devices} 块 CUDA GPU + cuBLAS/cuDNN 就绪")
        else:
            missing = []
            if not cublas_ok:
                missing.append("cublas64_12.dll")
            if not cudnn_ok:
                missing.append("cudnn")
            res = (False, f"缺少 CUDA 12 运行库（{', '.join(missing)}）")
    else:
        res = (True, f"{cuda_devices} 块 CUDA GPU 就绪")

    with _CUDA_READY_LOCK:
        _CUDA_READY_CACHE = res
    return res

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
    out["glossary"] = dict(DEFAULT_TRANSLATE_CFG["glossary"])
    if isinstance(cfg, dict):
        for k, v in cfg.items():
            if k == "glossary":
                if isinstance(v, dict):
                    out["glossary"] = dict(v)
            elif v is not None:
                out[k] = v
    return out


def apply_quality_preset(cfg=None, preset=None):
    """应用质量预设（fast / balanced / accurate），返回包含预设参数的新配置字典。"""
    if isinstance(cfg, str):
        preset = cfg
        raw = {}
    else:
        raw = cfg if isinstance(cfg, dict) else {}
    out = merge_translate_cfg(raw)
    key = str(preset if preset is not None else out.get("quality_preset", "balanced")).strip().lower()
    if key not in QUALITY_PRESETS:
        key = "balanced"
    p = QUALITY_PRESETS[key]
    out["quality_preset"] = key
    out["model"] = p["model"]
    out["beam_size"] = p["beam_size"]
    out["silence_ms"] = p["silence_ms"]
    out["max_sec"] = p["max_sec"]
    return out


def _resolve_effective_cfg(cfg):
    """合并默认值与 quality_preset，同时保持旧版显式传 model 的向后兼容。"""
    raw = cfg if isinstance(cfg, dict) else {}
    merged = merge_translate_cfg(raw)
    key = str(merged.get("quality_preset") or "balanced").strip().lower()
    if key not in QUALITY_PRESETS:
        key = "balanced"
    preset = QUALITY_PRESETS[key]
    merged["quality_preset"] = key

    explicit_model = raw.get("model")
    explicit_preset = raw.get("quality_preset")
    if explicit_model is None:
        merged["model"] = preset["model"]
    elif explicit_preset is not None and explicit_model == DEFAULT_TRANSLATE_CFG["model"]:
        merged["model"] = preset["model"]

    if raw.get("beam_size") is None:
        merged["beam_size"] = preset["beam_size"]
    if raw.get("silence_ms") is None:
        merged["silence_ms"] = preset["silence_ms"]
    if raw.get("max_sec") is None:
        merged["max_sec"] = preset["max_sec"]
    return merged


def _build_glossary_map(custom_glossary=None, enabled=True, include_builtin=True):
    if not enabled:
        return {}
    merged = {}
    lower_to_key = {}
    for k, v in (DEFAULT_GLOSSARY.items() if include_builtin else ()):
        ks = str(k).strip()
        vs = str(v).strip()
        if ks and vs:
            merged[ks] = vs
            lower_to_key[ks.lower()] = ks
    if isinstance(custom_glossary, dict):
        for k, v in custom_glossary.items():
            ks = str(k).strip()
            if not ks:
                continue
            vs = "" if v is None else str(v).strip()
            old_k = lower_to_key.get(ks.lower())
            if old_k is not None and old_k != ks:
                merged.pop(old_k, None)
            if vs:
                merged[ks] = vs
                lower_to_key[ks.lower()] = ks
            else:
                merged.pop(ks, None)
                lower_to_key.pop(ks.lower(), None)
    return merged


def _term_pattern(term):
    t = str(term).strip()
    suffix = r"(?:s|es)?" if (len(t) >= 3 and not t.lower().endswith("s") and t[-1].isascii() and t[-1].isalpha()) else ""
    return re.compile(r"(?i)(?<![A-Za-z0-9])" + re.escape(t) + suffix + r"(?![A-Za-z0-9])")


def _match_glossary_terms(en_text, glossary):
    if not en_text or not glossary:
        return []
    matches = []
    seen_lower = set()
    for term in sorted(glossary.keys(), key=len, reverse=True):
        tl = term.lower()
        if tl in seen_lower:
            continue
        zh_val = str(glossary[term] or "").strip()
        if not zh_val:
            continue
        if _term_pattern(term).search(en_text):
            matches.append((term, zh_val))
            seen_lower.add(tl)
    return matches


def _glossary_prompt_hint(en_text, custom_glossary=None, enabled=True):
    glossary = _build_glossary_map(custom_glossary=custom_glossary, enabled=enabled)
    matches = _match_glossary_terms(en_text, glossary)
    if not matches:
        return ""
    pairs = ", ".join(f"{term}={zh}" for term, zh in matches)
    return f"Glossary hints: {pairs}"


def apply_glossary_to_translation(en_text, zh_text, glossary):
    """根据 en_text 中命中的术语，对 zh_text 中残留英文词或已知字面误译做定向修正。"""
    if not zh_text:
        return ""
    if not glossary or not isinstance(glossary, dict):
        return zh_text
    matches = _match_glossary_terms(en_text, glossary) if en_text else []
    if not matches:
        return zh_text

    out = zh_text
    for term, target_zh in matches:
        # 1) 替换译文中残留未翻的英文术语（支持紧贴中文字符的边界）
        out = _term_pattern(term).sub(target_zh, out)
        # 2) 仅在目标译名尚未出现时，修正已知字面误译（避免重复叠加）
        if target_zh not in out:
            bad_list = _LITERAL_MISTRANSLATIONS.get(term.lower(), ())
            for bad_zh in sorted(bad_list, key=len, reverse=True):
                if bad_zh and bad_zh != target_zh and bad_zh in out:
                    out = out.replace(bad_zh, target_zh)
                    break
    out = re.sub(r"\s{2,}", " ", out).strip()
    return out


def apply_glossary(en_text, zh_text, custom_glossary=None, enabled=True):
    """应用内置 + 用户自定义术语词表修正译文。"""
    if not zh_text or not enabled:
        return zh_text or ""
    glossary = _build_glossary_map(custom_glossary=custom_glossary, enabled=True)
    return apply_glossary_to_translation(en_text, zh_text, glossary)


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


def _clean_zh_text(raw, en_text=""):
    cleaned = re.sub(r"[\ue000-\uf8ff\ufffd]+", "", raw or "")
    cleaned = cleaned.replace("\u2581", " ")
    # 抑制 NMT 解码偶发的重复循环（同一 1~4 字片段连续重复 4 次以上）
    cleaned = re.sub(r"(.{1,4}?)\1{3,}", r"\1", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if en_text:
        max_len = max(60, int(len(en_text) * 2.5))
        if len(cleaned) > max_len:
            cleaned = cleaned[:max_len].rstrip() + "…"
    return cleaned


# ---------------------------------------------------------------------------
# 1. AudioTap：独立第二路 ffmpeg 拉音频 PCM (16kHz mono s16le)
# ---------------------------------------------------------------------------

class AudioTap:
    """用 ffmpeg 从独立流或本地文件拉取 16kHz 单声道 s16le PCM。"""

    def __init__(self, url, proxy=None, ffmpeg_path=None, headers=None,
                 realtime=False, log_fn=None, start_sec=0.0):
        self.url = str(url)
        self.proxy = proxy
        self.ffmpeg_path = ffmpeg_path or shutil.which("ffmpeg") or "ffmpeg"
        self.headers = dict(headers) if headers else {}
        self.realtime = bool(realtime)
        self.log = log_fn or (lambda msg: None)
        try:
            self.start_sec = max(0.0, float(start_sec or 0.0))
        except (TypeError, ValueError):
            self.start_sec = 0.0
        self.proc = None
        self._lock = threading.Lock()
        self._stopped = False
        self._stderr_lines = collections.deque(maxlen=20)
        self._stderr_thread = None

    def build_cmd(self):
        cmd = [self.ffmpeg_path, "-hide_banner", "-loglevel", "error", "-nostdin"]
        is_http = _is_http_url(self.url)
        is_local = _is_local_url(self.url)

        if is_http:
            cmd += ["-rw_timeout", "8000000"]
            if not is_local:
                cmd += ["-reconnect", "1", "-reconnect_streamed", "1",
                        "-reconnect_delay_max", "3"]
                if not self.realtime:
                    cmd += ["-reconnect_at_eof", "1"]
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

        if self.start_sec > 0.5:
            cmd += ["-ss", f"{self.start_sec:.2f}"]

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
            env = _clean_proxy_env() if (
                _is_local_url(self.url) or not _is_http_url(self.url) or not self.proxy
            ) else None
            self.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                creationflags=NO_WINDOW,
            )
            self._stderr_thread = threading.Thread(target=self._drain_stderr,
                args=(self.proc,), name="LivePot-Audio-Stderr", daemon=True)
            self._stderr_thread.start()
            return self.proc

    def _drain_stderr(self, proc):
        try:
            for line in proc.stderr:
                text = line.decode("utf-8", errors="replace").strip()
                if text:
                    self._stderr_lines.append(re.sub(r"https?://\S+", "[media URL]", text))
        except (OSError, ValueError):
            pass

    def read(self, nbytes=1600):
        proc = self.proc
        if proc is None or proc.stdout is None:
            return b""
        try:
            return proc.stdout.read(nbytes)
        except Exception:
            return b""

    def read_stderr_tail(self, limit=400, timeout=0.8):
        """非阻塞上限读 stderr 尾部，避免异常子进程未关管道导致卡死。"""
        if self._stderr_thread is not None:
            return "\n".join(tuple(self._stderr_lines))[-limit:]
        proc = self.proc
        if proc is None or proc.stderr is None:
            return ""
        # 仅在进程已退出时直接读，否则跳过避免阻塞
        if proc.poll() is None:
            return ""
        out = [""]

        def _read():
            try:
                data = proc.stderr.read()
                if isinstance(data, bytes):
                    out[0] = data.decode("utf-8", errors="replace").strip()[-limit:]
                else:
                    out[0] = str(data).strip()[-limit:]
            except Exception:
                pass

        t = threading.Thread(target=_read, daemon=True)
        t.start()
        t.join(timeout=timeout)
        return out[0]

    @property
    def pid(self):
        return self.proc.pid if self.proc else None

    @property
    def returncode(self):
        return self.proc.poll() if self.proc else None

    def stop(self, timeout=3.0):
        """带硬超时回收 ffmpeg 子进程，绝不无限等待。"""
        with self._lock:
            self._stopped = True
            proc = self.proc
            self.proc = None
        if proc is None:
            return
        deadline = time.monotonic() + max(0.5, float(timeout))
        try:
            if proc.poll() is None:
                proc.terminate()
                wait1 = max(0.2, min(1.5, deadline - time.monotonic()))
                try:
                    proc.wait(timeout=wait1)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    wait2 = max(0.2, deadline - time.monotonic())
                    try:
                        proc.wait(timeout=wait2)
                    except subprocess.TimeoutExpired:
                        pass
        except Exception:
            try:
                if proc.poll() is None:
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
                    self._noise_floor = 0.92 * self._noise_floor + 0.08 * min(rms, 0.03)
                    self._preroll.append(f32)
            else:
                self._frames.append(f32)
                if speech:
                    self._silence_count = 0
                else:
                    self._silence_count += 1
                    self._noise_floor = 0.98 * self._noise_floor + 0.02 * min(rms, 0.03)

                # Bound continuous commentary latency and retain the boundary phoneme.
                if len(self._frames) >= self.max_frames:
                    seg = np.concatenate(self._frames)
                    dur = len(seg) / self.sample_rate
                    out.append((seg, now, dur))
                    self._preroll.extend(self._frames[-4:])
                    self._frames = []
                    self._in_speech = False
                    self._silence_count = 0
                # 条件 2：静音达到 400ms
                elif self._silence_count >= self.silence_frames_limit:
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
    """faster-whisper 多语语音转写封装（懒加载、CUDA 失败单行警告自动回退 CPU int8）。"""

    def __init__(self, model_name="small.en", device="auto", log_fn=None, beam_size=1,
                 source_lang="en", task="transcribe", hotwords=""):
        eff_model, whisper_lang, eff_task = resolve_asr_model_and_lang(
            model_name or "small.en",
            source_lang=source_lang,
            use_pivot_translate=(task == "translate"),
        )
        self.model_name = eff_model
        self.source_lang = str(source_lang or "en").strip().lower()
        self.language = whisper_lang
        self.task = eff_task
        self.requested_device = (device or "auto").lower()
        self.beam_size = max(1, int(beam_size or 1))
        self.log = log_fn or (lambda msg: None)
        self._model = None
        self._lock = threading.Lock()
        self.device_used = None
        self.compute_type = None
        self.hotwords = str(hotwords or "").strip()[:400]

    def _cuda_available(self):
        ready, detail = _cuda_runtime_ready()
        if not ready and self.requested_device in ("auto", "cuda"):
            self._cuda_skip_reason = detail
        return ready

    def _instantiate_whisper(self, WhisperModel, device, compute_type):
        """优先命中进程内模型缓存；其次 local_files_only=True 零联网直载；仅首次未缓存时联网下载。"""
        cache_key = (self.model_name, device, compute_type)
        with _MODEL_CACHE_LOCK:
            cached = _WHISPER_MODEL_CACHE.get(cache_key)
        if cached is not None:
            self.log(f"命中内存缓存：{self.model_name}（{device} / {compute_type}，秒开）")
            return cached

        t0 = time.monotonic()
        m = None
        extra_kw = {"cpu_threads": _optimal_cpu_threads()} if device == "cpu" else {}
        # 1) 优先零联网直载本地 HuggingFace 缓存（避免每次启动连 Hub 卡数秒到数十秒）
        try:
            try:
                m = WhisperModel(
                    self.model_name,
                    device=device,
                    compute_type=compute_type,
                    local_files_only=True,
                    **extra_kw,
                )
            except TypeError:
                try:
                    m = WhisperModel(
                        self.model_name,
                        device=device,
                        compute_type=compute_type,
                        local_files_only=True,
                    )
                except TypeError:
                    m = WhisperModel(self.model_name, device=device, compute_type=compute_type)
            dt = time.monotonic() - t0
            self.log(f"语音模型本地直载完成：{self.model_name}（{device} / {compute_type}，{dt:.2f}s）")
        except Exception as local_exc:
            # 本地尚未下载该模型时才联网拉取；若明确为 CUDA 运行库报错则直接上抛回退 CPU
            low = str(local_exc).lower()
            if device == "cuda" and any(k in low for k in ("cuda", "cublas", "cudnn", "nvrtc", "gpu")):
                raise
            self.log(f"本地未缓存 {self.model_name}，尝试联网下载（首次较慢）…")
            try:
                m = WhisperModel(self.model_name, device=device, compute_type=compute_type, **extra_kw)
            except TypeError:
                m = WhisperModel(self.model_name, device=device, compute_type=compute_type)
            dt = time.monotonic() - t0
            self.log(f"语音模型下载并加载完成：{self.model_name}（{device} / {compute_type}，{dt:.2f}s）")

        with _MODEL_CACHE_LOCK:
            _WHISPER_MODEL_CACHE[cache_key] = m
        return m

    def _load_cpu(self, WhisperModel):
        self.device_used = "cpu"
        self.compute_type = "int8"
        self.log(f"加载语音模型：{self.model_name}（device=cpu, compute_type=int8）…")
        return self._instantiate_whisper(WhisperModel, "cpu", "int8")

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

            self._cuda_skip_reason = ""
            cuda_ok = self._cuda_available()
            want_cuda = (
                (self.requested_device == "cuda" and cuda_ok)
                or (self.requested_device == "auto" and cuda_ok)
            )
            if not want_cuda and self.requested_device in ("auto", "cuda") and getattr(self, "_cuda_skip_reason", ""):
                if "缺少" in self._cuda_skip_reason:
                    self.log(f"跳过 CUDA（{self._cuda_skip_reason}），直接使用 CPU int8 极速加载。")
            if want_cuda:
                try:
                    self.log(f"加载语音模型：{self.model_name}（device=cuda, compute_type=float16）…")
                    m = self._instantiate_whisper(WhisperModel, "cuda", "float16")
                    self.device_used = "cuda"
                    self.compute_type = "float16"
                    self._model = m
                    return self._model
                except Exception as exc:
                    if self.requested_device == "cuda":
                        self.log(f"警告：CUDA 加载失败（{exc}），自动回退 CPU int8。")
                    else:
                        self.log(f"警告：CUDA 不可用（{exc}），自动回退 CPU int8。")

            self._model = self._load_cpu(WhisperModel)
            return self._model

    def _run_transcribe(self, model, audio_f32):
        segments, _info = model.transcribe(
            audio_f32,
            language=self.language,
            task=self.task,
            beam_size=self.beam_size,
            best_of=1,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 250, "speech_pad_ms": 180},
            hotwords=self.hotwords or None,
            temperature=0.0,
            condition_on_previous_text=False,
            no_speech_threshold=0.6,
        )
        parts = []
        for seg in segments:
            txt = (getattr(seg, "text", "") or "").strip()
            if txt:
                parts.append(txt)
        joined = " ".join(parts)
        return _clean_en_text(joined) if (self.language == "en" or self.task == "translate") else joined.strip()

    def _run_transcribe_segments(self, model, audio_f32):
        segments, _info = model.transcribe(
            audio_f32,
            language=self.language,
            task=self.task,
            beam_size=self.beam_size,
            best_of=1,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 250, "speech_pad_ms": 180},
            hotwords=self.hotwords or None,
            temperature=0.0,
            condition_on_previous_text=False,
            no_speech_threshold=0.6,
        )
        out = []
        is_en_out = (self.language == "en" or self.task == "translate")
        for seg in segments:
            raw_txt = (getattr(seg, "text", "") or "").strip()
            txt = _clean_en_text(raw_txt) if is_en_out else raw_txt
            if not txt or len(txt) < 2:
                continue
            start = float(getattr(seg, "start", 0.0) or 0.0)
            end = float(getattr(seg, "end", start) or start)
            out.append((start, end, txt))
        return out

    def transcribe_segments(self, audio_f32):
        """整段音频转写，保留精确 Whisper 时间戳，返回 ([(start, end, en_text), ...], asr_elapsed_sec)。"""
        model = self.ensure_loaded()
        t0 = time.monotonic()
        try:
            segs = self._run_transcribe_segments(model, audio_f32)
            return segs, time.monotonic() - t0
        except Exception as exc:
            if self.device_used == "cuda":
                self.log(f"警告：CUDA 推理失败（{exc}），自动回退 CPU int8。")
                from faster_whisper import WhisperModel
                with self._lock:
                    self._model = self._load_cpu(WhisperModel)
                    model = self._model
                t1 = time.monotonic()
                segs = self._run_transcribe_segments(model, audio_f32)
                return segs, time.monotonic() - t1
            raise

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
#    0.5.1 加固：总超时 20s + on_status 进度提示 + cache/argos_ready.json 零联网直载
# ---------------------------------------------------------------------------

class _DirectArgosEngine:
    """直接用 ctranslate2 + sentencepiece 跑已安装的 argos en->zh 模型（~0.35s 冷启动，不拉起 torch/stanza）。"""

    def __init__(self, model_dir, sp_model_path):
        import ctranslate2
        import sentencepiece as spm

        self.model_dir = str(model_dir)
        self.sp_model_path = str(sp_model_path)
        self._sp = spm.SentencePieceProcessor(model_file=self.sp_model_path)
        self._ct2 = ctranslate2.Translator(self.model_dir, device="cpu", compute_type="int8")

    def translate(self, text):
        parts = [
            p.strip()
            for p in re.split(r"(?<=[.!?])\s+", (text or "").strip())
            if p.strip()
        ]
        if not parts:
            return ""
        batch = [self._sp.encode(p, out_type=str) for p in parts]
        results = self._ct2.translate_batch(
            batch,
            beam_size=2,
            max_decoding_length=256,
        )
        out_parts = []
        for res in results:
            if res.hypotheses:
                toks = res.hypotheses[0]
                out_parts.append(self._sp.decode(toks).strip())
        return " ".join(p for p in out_parts if p).strip()


class Translator:
    """英→中翻译器，四级回退：ollama -> http(OpenAI兼容) -> argos(离线) -> none(仅英文)。"""

    def __init__(self, cfg=None, log_fn=None, status_fn=None, custom_fn=None,
                 init_timeout=20.0, cache_dir=None, force_probe=False):
        self.cfg = merge_translate_cfg(cfg)
        self.log = log_fn or (lambda msg: None)
        self.status = status_fn or (lambda msg: None)
        self._custom_fn = custom_fn
        self.init_timeout = max(2.0, float(init_timeout))
        self.cache_dir = Path(cache_dir) if cache_dir else DEFAULT_CACHE_DIR
        self.argos_ready_file = self.cache_dir / "argos_ready.json"
        self.force_probe = bool(force_probe)
        self._context = collections.deque(maxlen=max(0, min(4, int(self.cfg.get("context_sentences", 2)))))
        self._translation_cache = collections.OrderedDict()
        self._context_time = 0.0
        self.request_timeout = max(1.0, min(15.0, float(self.cfg.get("translation_timeout_sec", 5))))

        self.backend = "none"
        self.backend_detail = ""
        self._argos_engine = None
        self._initialized = False
        self._lock = threading.Lock()

    def _opener_for(self, url):
        if _is_local_url(url):
            return _NO_PROXY_OPENER
        return urllib.request.build_opener()

    def _fast_tcp_check(self, url, timeout=0.5):
        """先做短超时 TCP 连通检测，避免 Windows loopback 拒连拖慢 2 秒以上。"""
        try:
            u = urllib.parse.urlparse(url)
            host = u.hostname or "127.0.0.1"
            port = u.port or (443 if u.scheme == "https" else 80)
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except Exception:
            return False

    def _probe_ollama(self, deadline=None):
        base = (self.cfg.get("ollama_url") or "http://127.0.0.1:11434").rstrip("/")
        model = (self.cfg.get("ollama_model") or "qwen2.5:7b-instruct").strip()
        if not self.force_probe:
            with _MODEL_CACHE_LOCK:
                down_ts = _OLLAMA_DOWN_CACHE.get(base, 0.0)
            if down_ts and (time.monotonic() - down_ts) < _OLLAMA_DOWN_TTL:
                return False
        self.status("正在检测本地 Ollama 服务…")
        if _is_local_url(base) and not self._fast_tcp_check(base, timeout=0.45):
            with _MODEL_CACHE_LOCK:
                _OLLAMA_DOWN_CACHE[base] = time.monotonic()
            return False
        rem = 1.8 if deadline is None else max(0.3, min(1.8, deadline - time.monotonic()))
        try:
            req = urllib.request.Request(f"{base}/api/tags", method="GET")
            with self._opener_for(base).open(req, timeout=rem) as resp:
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
            with _MODEL_CACHE_LOCK:
                _OLLAMA_DOWN_CACHE.pop(base, None)
            self.backend = "ollama"
            self.backend_detail = f"{base} ({model})"
            return True
        except Exception:
            with _MODEL_CACHE_LOCK:
                _OLLAMA_DOWN_CACHE[base] = time.monotonic()
            return False

    def _probe_http(self, deadline=None):
        base = (self.cfg.get("api_base") or "").strip()
        key = (self.cfg.get("api_key") or "").strip()
        if base and key:
            self.backend = "http"
            self.backend_detail = f"{base.rstrip('/')} ({self.cfg.get('api_model') or 'gpt-4o-mini'})"
            return True
        return False

    def _argos_packages_dirs(self):
        dirs = [Path.home() / ".local" / "share" / "argos-translate" / "packages"]
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            dirs.append(Path(local_app) / "argos-translate" / "packages")
        env_dir = os.environ.get("ARGOS_PACKAGES_DIR")
        if env_dir:
            dirs.insert(0, Path(env_dir))
        return dirs

    def _read_argos_ready_cache(self):
        if not self.argos_ready_file.exists():
            return None
        try:
            data = json.loads(self.argos_ready_file.read_text(encoding="utf-8"))
            if not data.get("installed"):
                return None
            mdir = Path(data.get("model_dir") or "")
            sp = Path(data.get("sp_model") or "")
            if (mdir / "model.bin").is_file() and sp.is_file():
                return mdir, sp
        except Exception:
            pass
        return None

    def _write_argos_ready_cache(self, pkg_dir, model_dir, sp_model):
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            payload = {
                "installed": True,
                "package_dir": str(pkg_dir),
                "model_dir": str(model_dir),
                "sp_model": str(sp_model),
                "ts": time.time(),
            }
            self.argos_ready_file.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass

    def _find_local_argos_model(self):
        """优先读 cache/argos_ready.json，其次扫描本地 argos packages 目录（零联网）。"""
        cached = self._read_argos_ready_cache()
        if cached is not None:
            return cached

        for root in self._argos_packages_dirs():
            if not root.is_dir():
                continue
            try:
                children = sorted(root.iterdir(), reverse=True)
            except OSError:
                continue
            for child in children:
                if not child.is_dir():
                    continue
                meta_p = child / "metadata.json"
                mdir = child / "model"
                sp = child / "sentencepiece.model"
                if not ((mdir / "model.bin").is_file() and sp.is_file()):
                    continue
                is_en_zh = "en_zh" in child.name.lower()
                if meta_p.is_file():
                    try:
                        m = json.loads(meta_p.read_text(encoding="utf-8"))
                        is_en_zh = (m.get("from_code") == "en" and m.get("to_code") in ("zh", "zt"))
                    except Exception:
                        pass
                if is_en_zh:
                    self._write_argos_ready_cache(child, mdir, sp)
                    return mdir, sp
        return None

    def _download_argos_en_zh(self, deadline):
        """首次无本地包时受控下载并解压安装（严格受 deadline 约束，不递归）。"""
        def _rem(cap):
            if deadline is None:
                return cap
            left = deadline - time.monotonic()
            if left <= 0.5:
                raise TimeoutError("翻译模型初始化超时")
            return min(cap, left)

        def _fetch_bytes(url, cap):
            last_err = None
            for op in (urllib.request.build_opener(), _NO_PROXY_OPENER):
                t = _rem(cap)
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": UA})
                    with op.open(req, timeout=t) as resp:
                        return resp.read()
                except Exception as exc:
                    last_err = exc
            raise last_err

        self.status("正在准备离线翻译模型（首次约需 1 分钟）…")
        self.log("argos 首次运行：正在下载离线英→中翻译包（约 70MB）…")
        index_urls = [
            "https://cdn.jsdelivr.net/gh/argosopentech/argospm-index@main/index.json",
            "https://raw.githubusercontent.com/argosopentech/argospm-index/main/index.json",
        ]
        raw_index = None
        for iu in index_urls:
            try:
                raw_index = _fetch_bytes(iu, cap=8.0)
                break
            except Exception:
                continue
        if not raw_index:
            raise RuntimeError("argos 索引拉取失败")
        items = json.loads(raw_index.decode("utf-8", errors="replace"))
        cands = [x for x in items if x.get("from_code") == "en" and x.get("to_code") == "zh"]
        if not cands:
            raise RuntimeError("argos 索引中未找到 en->zh 语言包")
        links = cands[-1].get("links") or []
        model_bytes = None
        for link in links:
            try:
                model_bytes = _fetch_bytes(link, cap=max(5.0, _rem(15.0)))
                break
            except Exception:
                continue
        if not model_bytes:
            raise RuntimeError("argos 语言包下载失败或超时")

        pkg_root = self._argos_packages_dirs()[0]
        pkg_root.mkdir(parents=True, exist_ok=True)
        tmp_path = Path(tempfile.gettempdir()) / f"livepot_argos_en_zh_{os.getpid()}.argosmodel"
        try:
            tmp_path.write_bytes(model_bytes)
            with zipfile.ZipFile(tmp_path, "r") as zf:
                zf.extractall(pkg_root)
        finally:
            try:
                tmp_path.unlink()
            except OSError:
                pass
        return self._find_local_argos_model()

    def _probe_argos(self, deadline=None):
        self.status("正在加载离线翻译模型（argos）…")
        try:
            import ctranslate2  # noqa: F401
            import sentencepiece  # noqa: F401
        except Exception as exc:
            self.log(f"argos 所需依赖（ctranslate2/sentencepiece）不可用（{exc}），尝试下一级。")
            return False

        try:
            found = self._find_local_argos_model()
            if found is None:
                found = self._download_argos_en_zh(deadline)
            if found is None:
                return False
            mdir, sp = found
            cache_key = (str(mdir), str(sp))
            with _MODEL_CACHE_LOCK:
                eng = _ARGOS_ENGINE_CACHE.get(cache_key)
            if eng is None:
                eng = _DirectArgosEngine(mdir, sp)
                with _MODEL_CACHE_LOCK:
                    _ARGOS_ENGINE_CACHE[cache_key] = eng
            self._argos_engine = eng
            self.backend = "argos"
            self.backend_detail = "argos en->zh (offline)"
            return True
        except Exception as exc:
            self.log(f"argos 离线翻译初始化失败（{exc}），降级为仅英文字幕。")
            return False

    def _run_probe_sequence(self, deadline):
        if self._custom_fn is not None:
            self.backend = "custom"
            self.backend_detail = "custom"
            self.log("翻译后端：custom")
            return

        pref = (self.cfg.get("translator") or "ollama").strip().lower()
        if pref in ("none", "off", "en"):
            self.backend = "none"
            self.backend_detail = "仅英文字幕"
            self.log("翻译后端：none（仅英文字幕）")
            return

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
            if time.monotonic() >= deadline:
                self.log(f"警告：翻译器初始化超过 {self.init_timeout:.0f} 秒，跳过剩余后端。")
                break
            if probes[name](deadline=deadline):
                self.log(f"翻译后端：{self.backend}（{self.backend_detail}）")
                return

        self.backend = "none"
        self.backend_detail = "仅英文字幕"
        self.log("翻译后端：none（仅英文字幕；可安装 Ollama、填写 API Key 或安装 argostranslate 开启中文翻译）")

    def init_backend(self):
        with self._lock:
            if self._initialized:
                return self.backend
            self._initialized = True
            done = threading.Event()
            deadline = time.monotonic() + self.init_timeout

            def _worker():
                try:
                    self._run_probe_sequence(deadline)
                except Exception as exc:
                    self.log(f"翻译后端初始化异常（{exc}），降级为仅英文字幕。")
                    self.backend = "none"
                    self.backend_detail = "仅英文字幕"
                finally:
                    done.set()

            t = threading.Thread(target=_worker, name="LivePot-Translator-Init", daemon=True)
            t.start()
            if not done.wait(timeout=self.init_timeout):
                self.backend = "none"
                self.backend_detail = f"初始化超时（>{self.init_timeout:.0f}s），已降级仅英文"
                self.log(f"警告：翻译器初始化超时（>{self.init_timeout:.0f} 秒），自动降级为仅英文字幕。")
                self.status("翻译初始化超时，当前仅显示英文字幕")
            return self.backend

    def _system_prompt_for(self, text):
        src_key = str(self.cfg.get("source_lang") or "en").strip().lower()
        lang_en = _SOURCE_LANG_PROMPT_NAME.get(src_key, "English")
        sys_prompt = f"Translate {lang_en} speech to concise Simplified Chinese subtitles. Output ONLY the Chinese translation."
        terms = _match_glossary_terms(text, self._glossary())
        hint = "Glossary hints: " + ", ".join(f"{term}={zh}" for term, zh in terms) if terms else ""
        if hint:
            sys_prompt = f"{sys_prompt}\n{hint}"
        sys_prompt += " Preserve names, negation, numbers and repeated words. Do not invent missing speech or explain the translation."
        if self._context and time.monotonic() - self._context_time < 30:
            context = "\n".join(f"Source: {src}\nChinese: {zh}" for src, zh in self._context)
            sys_prompt += f"\nPrevious subtitles are context only; translate ONLY the next user message:\n{context}"
        return sys_prompt

    def _post_glossary(self, en_text, zh_text):
        return apply_glossary_to_translation(en_text, zh_text, self._glossary())

    def _glossary(self):
        return _build_glossary_map(self.cfg.get("glossary"),
            enabled=self.cfg.get("glossary_enabled", True),
            include_builtin=self.cfg.get("glossary_domain") == "gaming")

    def _call_ollama(self, text):
        base = (self.cfg.get("ollama_url") or "http://127.0.0.1:11434").rstrip("/")
        model = (self.cfg.get("ollama_model") or "qwen2.5:7b-instruct").strip()
        payload = json.dumps({
            "model": model,
            "stream": False,
            "keep_alive": "10m",
            "options": {"temperature": 0, "num_predict": 192, "num_ctx": 2048},
            "messages": [
                {"role": "system", "content": self._system_prompt_for(text)},
                {"role": "user", "content": text},
            ],
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{base}/api/chat",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self._opener_for(base).open(req, timeout=self.request_timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        msg = (data.get("message") or {}).get("content") or data.get("response") or ""
        return self._post_glossary(text, msg.strip())

    def _call_http(self, text):
        base = (self.cfg.get("api_base") or "").strip().rstrip("/")
        key = (self.cfg.get("api_key") or "").strip()
        model = (self.cfg.get("api_model") or "gpt-4o-mini").strip()
        endpoint = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        payload = json.dumps({
            "model": model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": self._system_prompt_for(text)},
                {"role": "user", "content": text},
            ],
        }).encode("utf-8")
        last_exc = None
        for attempt in range(1):  # Live subtitles must not wait 3 x 12 seconds per sentence.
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
                with self._opener_for(endpoint).open(req, timeout=self.request_timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                choices = data.get("choices") or []
                if choices:
                    content = (choices[0].get("message") or {}).get("content") or ""
                    return self._post_glossary(text, content.strip())
                return ""
            except Exception as exc:
                last_exc = exc
        self.log(f"HTTP 翻译失败（回落原文，继续下一句）：{type(last_exc).__name__}")
        return ""

    def _call_argos(self, text):
        if self._argos_engine is None:
            return ""
        raw = self._argos_engine.translate(text) or ""
        cleaned = _clean_zh_text(raw, en_text=text)
        return self._post_glossary(text, cleaned)

    def translate(self, en_text):
        key = " ".join(str(en_text or "").split())
        if key in self._translation_cache and self.backend in {"argos", "custom"}:
            return self._translation_cache[key], 0.0
        zh, elapsed = self._translate_uncached(en_text)
        if zh:
            self._context.append((str(en_text)[:300], zh[:300]))
            self._context_time = time.monotonic()
            # Only context-free engines can safely reuse sentence translations.
            if self.backend in {"argos", "custom"}:
                self._translation_cache[key] = zh
                self._translation_cache.move_to_end(key)
                while len(self._translation_cache) > 128:
                    self._translation_cache.popitem(last=False)
        return zh, elapsed

    def _translate_uncached(self, en_text):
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


def test_translator_backend(cfg=None, timeout=15.0, sample_en="Hello, live translation is ready."):
    """一次性探测当前配置命中的翻译后端并实测一句翻译，供 GUI「测试后端」按钮调用。"""
    logs = []
    t0 = time.monotonic()
    tr = Translator(
        cfg=cfg,
        log_fn=lambda m: logs.append(m),
        init_timeout=timeout,
        force_probe=True,
    )
    backend = tr.init_backend()
    init_ms = (time.monotonic() - t0) * 1000.0
    zh = ""
    trans_ms = 0.0
    if backend != "none":
        zh, dt = tr.translate(sample_en)
        trans_ms = dt * 1000.0
    ok = (backend != "none" and bool(zh))
    if ok:
        msg = f"命中 {backend}（{tr.backend_detail}），初始化 {init_ms:.0f}ms，试译 {trans_ms:.0f}ms：「{zh}」"
    elif backend == "none":
        msg = f"当前降级为仅英文字幕（{tr.backend_detail or '未检测到 Ollama / API Key / argos 模型'}），耗时 {init_ms:.0f}ms"
    else:
        msg = f"命中 {backend} 但试译返回空串（请检查服务地址/Key/模型名），耗时 {init_ms:.0f}ms"
    return {
        "ok": ok,
        "backend": backend,
        "detail": tr.backend_detail,
        "init_ms": round(init_ms, 1),
        "trans_ms": round(trans_ms, 1),
        "sample_zh": zh,
        "msg": msg,
        "logs": logs,
    }


# ---------------------------------------------------------------------------
# 4.5 双语 .srt 录制器与离线导出器（UTF-8-SIG，兼容 PotPlayer 中文显示）
# ---------------------------------------------------------------------------

def format_srt_time(seconds):
    """将秒数格式化为 SRT 时间戳 HH:MM:SS,mmm（小于 0 钳制为 0）。"""
    try:
        val = float(seconds)
    except (TypeError, ValueError):
        val = 0.0
    if val < 0.0 or val != val:
        val = 0.0
    total_ms = int(round(val * 1000.0))
    ms = total_ms % 1000
    total_s = total_ms // 1000
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _format_srt_body(en, zh, mode="bilingual"):
    m = (mode or "bilingual").strip().lower()
    en_s = (en or "").strip()
    zh_s = (zh or "").strip()
    if not en_s and not zh_s:
        return ""
    if m == "en":
        return en_s or zh_s
    if m == "zh":
        return zh_s or en_s
    # bilingual：中文第一行 + 英文第二行
    if zh_s and en_s:
        return f"{zh_s}\n{en_s}"
    return zh_s or en_s


class SrtRecorder:
    """线程安全的实时/离线 .srt 字幕写入器（UTF-8 with BOM，PotPlayer 零乱码）。"""

    def __init__(self, srt_path, mode="bilingual"):
        self.srt_path = Path(srt_path)
        m = (mode or "bilingual").strip().lower()
        self.mode = m if m in ("bilingual", "zh", "en") else "bilingual"
        self._lock = threading.Lock()
        self._index = 0
        self._closed = False
        self.srt_path.parent.mkdir(parents=True, exist_ok=True)
        self._fp = self.srt_path.open("w", encoding="utf-8-sig", newline="\n")

    @property
    def count(self):
        with self._lock:
            return self._index

    def add(self, start_sec, end_sec, en, zh=""):
        """追加一条字幕块并立即落盘刷新，返回写入序号（空内容或已关闭返回 0）。"""
        body = _format_srt_body(en, zh, mode=self.mode)
        if not body:
            return 0
        start = max(0.0, float(start_sec or 0.0))
        end = max(start + 0.1, float(end_sec or 0.0))
        with self._lock:
            if self._closed or self._fp is None:
                return 0
            self._index += 1
            block = (
                f"{self._index}\n"
                f"{format_srt_time(start)} --> {format_srt_time(end)}\n"
                f"{body}\n\n"
            )
            self._fp.write(block)
            self._fp.flush()
            return self._index

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            fp = self._fp
            self._fp = None
        if fp is not None:
            try:
                fp.flush()
            except Exception:
                pass
            try:
                fp.close()
            except Exception:
                pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False


def _report_progress(cb, stage, ratio, msg):
    if cb is None:
        return
    try:
        cb(stage, ratio, msg)
    except TypeError:
        try:
            cb(ratio, msg)
        except TypeError:
            try:
                cb(msg)
            except Exception:
                pass
    except Exception:
        pass


def export_bilingual_srt(media_source, srt_path, cfg=None, ffmpeg_path=None,
                         proxy=None, headers=None, mode="bilingual",
                         log_fn=None, on_progress=None):
    """离线解码整段媒体音频并生成精确时间戳的双语/单语 UTF-8-SIG .srt 字幕文件。"""
    log = log_fn or (lambda msg: None)
    eff_cfg = _resolve_effective_cfg(cfg)
    sub_mode = (mode or eff_cfg.get("display_mode") or "bilingual").strip().lower()
    if sub_mode not in ("bilingual", "zh", "en"):
        sub_mode = "bilingual"

    src_str = str(media_source)
    out_path = Path(srt_path)

    _report_progress(on_progress, "decode", 0.05, "正在用 ffmpeg 解码音频…")
    tap = AudioTap(
        src_str,
        proxy=proxy,
        ffmpeg_path=ffmpeg_path,
        headers=headers,
        realtime=False,
        log_fn=log,
    )
    cmd = tap.build_cmd()
    use_clean_env = (not _is_http_url(src_str)) or _is_local_url(src_str) or (not proxy)
    env = _clean_proxy_env() if use_clean_env else None
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            creationflags=NO_WINDOW,
        )
        pcm_bytes, err_bytes = proc.communicate()
    except Exception as exc:
        err_msg = f"ffmpeg 启动失败：{exc}"
        log(err_msg)
        return {
            "ok": False,
            "error": err_msg,
            "srt_path": str(out_path),
            "count": 0,
            "duration_sec": 0.0,
            "asr_sec": 0.0,
            "trans_sec": 0.0,
            "backend": "none",
            "device": None,
        }

    if proc.returncode != 0 and not pcm_bytes:
        err_tail = (err_bytes or b"").decode("utf-8", errors="replace").strip()[-400:]
        err_msg = f"ffmpeg 解码失败（rc={proc.returncode}）：{err_tail}"
        log(err_msg)
        return {
            "ok": False,
            "error": err_msg,
            "srt_path": str(out_path),
            "count": 0,
            "duration_sec": 0.0,
            "asr_sec": 0.0,
            "trans_sec": 0.0,
            "backend": "none",
            "device": None,
        }

    usable = len(pcm_bytes) - (len(pcm_bytes) % 2)
    audio_f32 = (
        np.frombuffer(pcm_bytes[:usable], dtype=np.int16).astype(np.float32) / 32768.0
        if usable > 0 else np.zeros(0, dtype=np.float32)
    )
    duration_sec = float(len(audio_f32)) / 16000.0
    log(f"音频解码完成：时长 {duration_sec:.2f}s（{len(audio_f32)} 采样点）")

    src_lang = str(eff_cfg.get("source_lang") or "en").strip().lower()
    backend = "none"
    trans_sec = 0.0
    translator = None
    if sub_mode != "en":
        _report_progress(on_progress, "translate_init", 0.20, "正在初始化翻译后端…")
        translator = Translator(cfg=eff_cfg, log_fn=log)
        backend = translator.init_backend()

    # 若源语言为日/韩/自动且当前离线翻译落在 argos(en→zh)，自动启用 Whisper task='translate' 两段离线中继
    use_pivot = (src_lang != "en" and backend == "argos")
    if use_pivot:
        log(f"多语言离线中继：Whisper({src_lang}→en) + Argos(en→zh)")

    transcriber = Transcriber(
        model_name=eff_cfg.get("model", "small.en"),
        device=eff_cfg.get("device", "auto"),
        log_fn=log,
        beam_size=eff_cfg.get("beam_size", 1),
        source_lang=src_lang,
        task="translate" if use_pivot else "transcribe",
    )

    asr_sec = 0.0
    raw_segments = []
    if len(audio_f32) > 0:
        _report_progress(on_progress, "asr", 0.30, f"正在语音识别（{transcriber.model_name} · {src_lang}）…")
        raw_segments, asr_sec = transcriber.transcribe_segments(audio_f32)
    else:
        transcriber.ensure_loaded()

    total = len(raw_segments)
    with SrtRecorder(out_path, mode=sub_mode) as rec:
        for i, (start, end, en_text) in enumerate(raw_segments):
            zh_text = ""
            if translator is not None and backend != "none":
                zh_text, dt = translator.translate(en_text)
                trans_sec += dt
            rec.add(start, end, en_text, zh_text)
            if total > 0:
                pct = 0.60 + 0.38 * ((i + 1) / total)
                _report_progress(on_progress, "translate", pct, f"正在写入字幕 {i + 1}/{total}…")

    _report_progress(on_progress, "done", 1.0, f"已导出 {rec.count} 条字幕：{out_path.name}")
    return {
        "ok": True,
        "srt_path": str(out_path),
        "count": rec.count,
        "duration_sec": round(duration_sec, 3),
        "asr_sec": round(asr_sec, 3),
        "trans_sec": round(trans_sec, 3),
        "backend": backend,
        "device": transcriber.device_used,
    }


# ---------------------------------------------------------------------------
# 5. CaptionController & start_caption：总控与生命周期管理
# ---------------------------------------------------------------------------

class CaptionController:
    """管理 AudioTap + Segmenter + Transcriber + Translator 全生命周期。"""

    def __init__(self, url, proxy=None, cfg=None, on_caption=None, on_status=None,
                 log_fn=None, resolve_fn=None, realtime=False, headers=None,
                 ffmpeg_path=None, translator_override=None, retry_delay=2.0,
                 translator_init_timeout=20.0, srt_out=None, subtitle_mode="bilingual",
                 start_sec=0.0):
        self.url = url
        self.proxy = proxy
        self.cfg = _resolve_effective_cfg(cfg)
        self.on_caption = on_caption or (lambda en, zh, meta: None)
        self.on_status = on_status or (lambda msg: None)
        self.log = log_fn or (lambda msg: None)
        self.resolve_fn = resolve_fn
        self.realtime = bool(realtime)
        self.headers = dict(headers) if headers else {}
        self.ffmpeg_path = ffmpeg_path
        self.retry_delay = float(retry_delay)
        self.srt_out = str(srt_out) if srt_out else None
        self.subtitle_mode = (subtitle_mode or self.cfg.get("display_mode") or "bilingual").strip().lower()
        try:
            self.start_sec = max(0.0, float(start_sec or 0.0))
        except (TypeError, ValueError):
            self.start_sec = 0.0

        self._stop_event = threading.Event()
        self._model_ready = threading.Event()
        pending = max(1, min(8, int(self.cfg.get("max_pending_segments", 3))))
        self._seg_queue = queue.Queue(maxsize=pending)
        self._translation_queue = queue.Queue(maxsize=pending)
        self._reader_done = threading.Event()
        self._asr_done = threading.Event()
        self._tap = None
        self._tap_lock = threading.Lock()
        self._threads = []
        self._started_at = time.monotonic()
        self._first_caption_ts = None
        self._srt_recorder = None
        if self.srt_out:
            try:
                self._srt_recorder = SrtRecorder(self.srt_out, mode=self.subtitle_mode)
            except Exception as exc:
                self.log(f"警告：无法创建实时字幕录制文件 {self.srt_out}（{exc}），已跳过录制。")
                self._srt_recorder = None

        src_lang = str(self.cfg.get("source_lang") or "en").strip().lower()
        self.transcriber = Transcriber(
            model_name=self.cfg.get("model", "small.en"),
            device=self.cfg.get("device", "auto"),
            log_fn=self.log,
            beam_size=self.cfg.get("beam_size", 1),
            source_lang=src_lang,
            hotwords=self.cfg.get("asr_hotwords", ""),
        )
        self.translator = Translator(
            cfg=self.cfg,
            log_fn=self.log,
            status_fn=self.on_status,
            custom_fn=translator_override,
            init_timeout=translator_init_timeout,
        )
        self._stats_lock = threading.Lock()
        self._stats = {
            "count": 0,
            "asr_ms": collections.deque(maxlen=500),
            "trans_ms": collections.deque(maxlen=500),
            "total_ms": collections.deque(maxlen=500),
            "first_caption_sec": None,
            "dropped_empty": 0,
            "dropped_stale": 0,
            "errors": 0,
            "backend": "none",
            "device": None,
            "model": self.cfg.get("model", "small.en"),
            "quality_preset": self.cfg.get("quality_preset", "balanced"),
            "beam_size": self.transcriber.beam_size,
            "srt_path": self.srt_out,
        }

    def start(self):
        self._started_at = time.monotonic()
        t_worker = threading.Thread(target=self._worker_loop, name="LivePot-ASR-Worker", daemon=True)
        t_reader = threading.Thread(target=self._reader_loop, name="LivePot-Audio-Tap", daemon=True)
        t_translate = threading.Thread(target=self._translation_loop, name="LivePot-Translate", daemon=True)
        self._threads = [t_reader, t_worker, t_translate]
        t_translate.start()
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
            return self.url, self.proxy, self.headers, self.realtime, self.start_sec
        last_exc = None
        for attempt in range(3):
            if self._stop_event.is_set():
                return None, None, {}, self.realtime, self.start_sec
            try:
                res = self.resolve_fn()
                if isinstance(res, dict):
                    return (
                        res.get("stream_url") or self.url,
                        res.get("proxy", self.proxy),
                        res.get("headers") or self.headers,
                        bool(res.get("realtime", self.realtime)),
                        float(res.get("start_sec", self.start_sec) or 0.0),
                    )
                if isinstance(res, (tuple, list)) and len(res) >= 1:
                    u = res[0]
                    p = res[1] if len(res) > 1 else self.proxy
                    h = res[2] if len(res) > 2 else self.headers
                    rt = bool(res[3]) if len(res) > 3 else self.realtime
                    ss = float(res[4]) if len(res) > 4 else self.start_sec
                    return u, p, h, rt, ss
                return str(res), self.proxy, self.headers, self.realtime, self.start_sec
            except Exception as exc:
                last_exc = exc
                self.log(f"翻译拉流解析失败（第 {attempt + 1}/3 次）：{exc}")
                if attempt < 2:
                    self._stop_event.wait(1.0)
        raise RuntimeError(f"无法解析翻译拉流地址：{last_exc}")

    def _enqueue_segments(self, segs):
        for item in segs:
            self._enqueue(self._seg_queue, item)

    def _enqueue(self, target_queue, item):
        while not self._stop_event.is_set():
            try:
                target_queue.put(item, timeout=0.1 if self.realtime else 0)
                return
            except queue.Full:
                if self.realtime:  # Paced VOD must retain all subtitles.
                    continue
                try:
                    target_queue.get_nowait()
                    with self._stats_lock:
                        self._stats["dropped_stale"] += 1
                except queue.Empty:
                    pass

    def _too_old(self, end_ts):
        return not self.realtime and time.monotonic() - end_ts > float(self.cfg.get("max_caption_age_sec", 8))

    def _reader_loop(self):
        # 直播模式下等 ASR 与翻译器加载完成后再贴着直播前沿拉流，避免首句在队列积压
        if not self.realtime:
            while not self._model_ready.is_set() and not self._stop_event.is_set():
                self._model_ready.wait(timeout=0.2)
            if self._stop_event.is_set():
                return
        fail_count = 0
        try:
            while not self._stop_event.is_set():
                try:
                    stream_url, proxy, headers, realtime, start_sec = self._resolve_stream()
                except Exception as exc:
                    fail_count += 1
                    self.log(f"翻译拉流失败（{fail_count}/3）：{exc}")
                    self.on_status(f"字幕拉流失败（{fail_count}/3）")
                    if fail_count >= 3 and self.realtime:
                        self.log("翻译拉流连续失败 3 次，停止字幕。")
                        break
                    if self._stop_event.wait(min(10, self.retry_delay * fail_count)):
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
                    start_sec=start_sec if fail_count == 0 else 0.0,
                )
                with self._tap_lock:
                    if self._stop_event.is_set():
                        break
                    self._tap = tap

                ss_note = f" @ {start_sec:.0f}s" if (start_sec > 0.5 and fail_count == 0) else ""
                self.log(f"字幕音频流启动（{'点播 1x' if realtime else '直播实时'}{ss_note}）…")
                tap.start()
                seg = Segmenter(
                    silence_ms=self.cfg.get("silence_ms", 400),
                    max_sec=self.cfg.get("max_sec", 12.0),
                )
                got_bytes = 0
                try:
                    while not self._stop_event.is_set():
                        chunk = tap.read(1600)
                        if not chunk:
                            break
                        got_bytes += len(chunk)
                        if fail_count > 0 and got_bytes > 960000:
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
                    tap.stop(timeout=2.5)
                    with self._tap_lock:
                        if self._tap is tap:
                            self._tap = None

                if self._stop_event.is_set():
                    break

                if realtime and got_bytes > 32000 and (rc in (0, None)):
                    self.log("点播音频流已播完，字幕等待最后一句完成。")
                    self.on_status("字幕已完成")
                    break

                fail_count += 1
                self.log(f"字幕音频流中断（已收 {got_bytes}B, rc={rc}, {fail_count}/3）"
                         + (f"：{err_tail}" if err_tail else ""))
                if fail_count >= 3 and realtime:
                    self.log("字幕音频流连续中断 3 次，已停止实时翻译。")
                    self.on_status("字幕拉流失败，已停止")
                    break
                delay = min(10, self.retry_delay * fail_count)
                self.on_status(f"音频流中断，{delay:g} 秒后重连（第{fail_count}次）…")
                if self._stop_event.wait(delay):
                    break
        finally:
            self._reader_done.set()

    def _worker_loop(self):
        # 并发加载语音模型 + 探测翻译后端，把串行冷启动压缩为 max(ASR, 翻译)
        self.on_status(f"正在加载语音与翻译模型 {self.transcriber.model_name} …")
        tr_box = {"backend": "none", "err": None}

        def _init_tr():
            try:
                tr_box["backend"] = self.translator.init_backend()
            except Exception as exc:
                tr_box["err"] = exc

        t_tr = threading.Thread(target=_init_tr, name="LivePot-TR-Preload", daemon=True)
        t_tr.start()
        try:
            self.transcriber.ensure_loaded()
            with self._stats_lock:
                self._stats["device"] = self.transcriber.device_used
        except Exception as exc:
            self.log(f"实时翻译启动失败：{exc}")
            self.on_status(str(exc))
            self._stop_event.set()
            self._model_ready.set()
            with self._tap_lock:
                if self._tap is not None:
                    self._tap.stop(timeout=2.0)
            return

        if self._stop_event.is_set():
            self._model_ready.set()
            return

        t_tr.join(timeout=max(1.0, self.translator.init_timeout))
        backend = tr_box["backend"] if not tr_box["err"] else "none"
        with self._stats_lock:
            self._stats["backend"] = backend
        if self.transcriber.source_lang != "en" and backend == "argos":
            self.transcriber.task = "translate"
            self.log(f"多语言离线中继：Whisper({self.transcriber.source_lang}→en) + Argos(en→zh)")
        self._model_ready.set()
        last_reported_dev = self.transcriber.device_used
        self.on_status(
            f"实时翻译就绪（{self.transcriber.model_name}/{last_reported_dev} · {self.transcriber.source_lang} · {backend}）"
        )

        while not self._stop_event.is_set():
            try:
                item = self._seg_queue.get(timeout=0.3)
            except queue.Empty:
                if self._reader_done.is_set():
                    break
                continue
            if item is None:
                break
            audio_f32, seg_end_ts, dur_sec = item
            if self._too_old(seg_end_ts):
                with self._stats_lock:
                    self._stats["dropped_stale"] += 1
                continue
            if self._stop_event.is_set():
                break
            try:
                en_text, asr_sec = self.transcriber.transcribe(audio_f32)
                # 若推理期发生了 CUDA->CPU 动态回退，立刻同步字幕窗状态栏
                if self.transcriber.device_used and self.transcriber.device_used != last_reported_dev:
                    last_reported_dev = self.transcriber.device_used
                    self.on_status(
                        f"实时翻译就绪（{self.transcriber.model_name}/{last_reported_dev} · {self.transcriber.source_lang} · {backend}）"
                    )
                if not en_text:
                    with self._stats_lock:
                        self._stats["dropped_empty"] += 1
                    continue
                if self._stop_event.is_set():
                    break
                self._enqueue(self._translation_queue, (en_text, asr_sec, seg_end_ts, dur_sec))
            except Exception as exc:
                with self._stats_lock:
                    self._stats["errors"] += 1
                self.log(f"语音识别出错：{exc}")
        self._asr_done.set()

    def _translation_loop(self):
        while not self._stop_event.is_set():
            try:
                item = self._translation_queue.get(timeout=0.2)
            except queue.Empty:
                if self._asr_done.is_set():
                    break
                continue
            en_text, asr_sec, seg_end_ts, dur_sec = item
            if self._too_old(seg_end_ts):
                with self._stats_lock:
                    self._stats["dropped_stale"] += 1
                continue
            try:
                zh_text, trans_sec = self.translator.translate(en_text)
                if self._stop_event.is_set():
                    break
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
                    "queue_ms": max(0.0, total_ms - asr_ms - trans_ms),
                    "backend": self.translator.backend,
                    "device": self.transcriber.device_used,
                }
                if self._srt_recorder is not None:
                    seg_end_rel = max(0.0, seg_end_ts - self._started_at)
                    seg_start_rel = max(0.0, seg_end_rel - max(0.1, float(dur_sec)))
                    try:
                        self._srt_recorder.add(seg_start_rel, seg_end_rel, en_text, zh_text)
                    except Exception as exc:
                        self.log(f"实时字幕写入 SRT 失败：{exc}")
                self.on_caption(en_text, zh_text, meta)
            except Exception as exc:
                with self._stats_lock:
                    self._stats["errors"] += 1
                self.log(f"字幕处理出错：{exc}")

        if self._srt_recorder is not None:
            try:
                self._srt_recorder.close()
            except Exception:
                pass

    def stop(self, timeout=5.0):
        """带全局总超时兜底的停机逻辑：先杀 ffmpeg 解锁读线程，再在预算内回收工作线程。"""
        deadline = time.monotonic() + max(1.0, float(timeout))
        self._stop_event.set()
        self._model_ready.set()
        with self._tap_lock:
            tap = self._tap
            self._tap = None
        if tap is not None:
            tap.stop(timeout=min(2.5, max(0.5, deadline - time.monotonic())))
        try:
            self._seg_queue.put_nowait(None)
        except queue.Full:
            try:
                self._seg_queue.get_nowait()
                self._seg_queue.put_nowait(None)
            except Exception:
                pass
        cur = threading.current_thread()
        for t in list(self._threads):
            if t is not cur and t.is_alive():
                rem = max(0.1, deadline - time.monotonic())
                t.join(timeout=rem)
        self._threads = []
        if self._srt_recorder is not None:
            try:
                self._srt_recorder.close()
            except Exception:
                pass


def start_caption(url, proxy=None, cfg=None, on_caption=None, on_status=None,
                  log_fn=None, resolve_fn=None, realtime=False, headers=None,
                  ffmpeg_path=None, translator_override=None, retry_delay=2.0,
                  translator_init_timeout=20.0, srt_out=None, subtitle_mode="bilingual",
                  start_sec=0.0):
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
        translator_init_timeout=translator_init_timeout,
        srt_out=srt_out,
        subtitle_mode=subtitle_mode,
        start_sec=start_sec,
    )
    return ctrl.start()


def prewarm_models(cfg=None, log_fn=None):
    """后台异步预热 Whisper + 离线翻译模型到进程内存缓存，打开播放时实现 <0.1s 秒开翻译。"""
    eff = _resolve_effective_cfg(cfg)
    src_lang = str(eff.get("source_lang") or "en").strip().lower()
    model_name, _wlang, _wtask = resolve_asr_model_and_lang(eff.get("model", "small.en"), source_lang=src_lang)
    dev_req = str(eff.get("device") or "auto").strip().lower()
    key = (model_name, dev_req, str(eff.get("translator") or "ollama").strip().lower())
    with _PREWARM_LOCK:
        if key in _PREWARM_IN_FLIGHT:
            return False
        _PREWARM_IN_FLIGHT.add(key)

    log = log_fn or (lambda _m: None)

    def _run():
        try:
            t0 = time.monotonic()
            tr_asr = Transcriber(
                model_name=eff.get("model", "small.en"),
                device=dev_req,
                log_fn=lambda _m: None,
                beam_size=eff.get("beam_size", 1),
                source_lang=src_lang,
            )
            tr_nmt = Translator(cfg=eff, log_fn=lambda _m: None, init_timeout=10.0)
            t1 = threading.Thread(target=tr_nmt.init_backend, daemon=True)
            t1.start()
            tr_asr.ensure_loaded()
            t1.join(timeout=8.0)
            dt = time.monotonic() - t0
            log(f"翻译模型后台预热就绪：{tr_asr.model_name}/{tr_asr.device_used} + {tr_nmt.backend}（{dt:.2f}s，播放时秒开）")
        except Exception:
            pass
        finally:
            with _PREWARM_LOCK:
                _PREWARM_IN_FLIGHT.discard(key)

    threading.Thread(target=_run, name="LivePot-ASR-Prewarm", daemon=True).start()
    return True


def probe_acceleration(ollama_url="http://127.0.0.1:11434", timeout=0.6):
    """快速只读探测 GPU/CUDA 运行库就绪度与本地 Ollama 服务状态（<0.5s，绕系统代理）。"""
    register_cuda_dlls()
    cuda_devices = 0
    try:
        import ctranslate2
        cuda_devices = int(ctranslate2.get_cuda_device_count())
    except Exception:
        cuda_devices = 0

    cublas_ok = False
    cudnn_ok = False
    if os.name == "nt":
        import ctypes
        for dll in ("cublas64_12.dll", "cublasLt64_12.dll"):
            try:
                ctypes.WinDLL(dll)
                cublas_ok = True
                break
            except OSError:
                pass
        for dll in ("cudnn_ops64_9.dll", "cudnn_ops_infer64_8.dll", "cudnn64_9.dll", "cudnn64_8.dll"):
            try:
                ctypes.WinDLL(dll)
                cudnn_ok = True
                break
            except OSError:
                pass

    cuda_ready = bool(cuda_devices > 0 and (cublas_ok and cudnn_ok if os.name == "nt" else True))
    if cuda_ready:
        recommended_device = "cuda (float16)"
        cuda_detail = f"已就绪（{cuda_devices} 块 CUDA GPU + cuBLAS/cuDNN 可用，推荐 cuda/float16）"
    elif cuda_devices > 0:
        missing = []
        if not cublas_ok:
            missing.append("cublas64_12")
        if not cudnn_ok:
            missing.append("cudnn")
        recommended_device = "cpu (int8)"
        cuda_detail = (
            f"检测到 {cuda_devices} 块 NVIDIA GPU，但缺少 CUDA 12 运行库（{', '.join(missing) or 'cuBLAS/cuDNN'}）；"
            "当前自动回退 CPU int8（可选安装 nvidia-cublas-cu12 nvidia-cudnn-cu12 提速）"
        )
    else:
        recommended_device = "cpu (int8)"
        cuda_detail = "未检测到 CUDA GPU，当前使用 CPU int8"

    base_url = (ollama_url or "http://127.0.0.1:11434").strip().rstrip("/")
    ollama_online = False
    ollama_models = []
    try:
        parsed = urllib.parse.urlparse(base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        with socket.create_connection((host, port), timeout=min(0.45, float(timeout))):
            pass
        req = urllib.request.Request(f"{base_url}/api/tags", headers={"User-Agent": UA})
        with _NO_PROXY_OPENER.open(req, timeout=float(timeout)) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            ollama_online = True
            ollama_models = [
                str(m.get("name")) for m in (data.get("models") or [])
                if isinstance(m, dict) and m.get("name")
            ]
    except Exception:
        ollama_online = False

    if ollama_online:
        if ollama_models:
            preview = ", ".join(ollama_models[:4]) + ("…" if len(ollama_models) > 4 else "")
            ollama_detail = f"在线（{len(ollama_models)} 个模型：{preview}）"
        else:
            ollama_detail = "在线（暂未拉取模型，可运行 ollama pull qwen2.5:7b-instruct）"
    else:
        ollama_detail = "未启动（默认由离线 argos 兜底，安装 Ollama 后零改码自动接入）"

    return {
        "cuda_devices": cuda_devices,
        "cublas_ok": cublas_ok,
        "cudnn_ok": cudnn_ok,
        "cuda_ready": cuda_ready,
        "recommended_device": recommended_device,
        "cuda_detail": cuda_detail,
        "ollama_online": ollama_online,
        "ollama_models": ollama_models,
        "ollama_detail": ollama_detail,
    }
