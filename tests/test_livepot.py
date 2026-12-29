# -*- coding: utf-8 -*-
"""LivePot 离线自动化单元测试套件（零网络依赖，unittest / pytest 通用）。

覆盖核心纯函数、六条不变量防回退、实时翻译 Phase 1/2、桌面历史/提链、
抖音解析工具函数与全平台中文画质映射。
"""
import http.server
import importlib.util
import json
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import numpy as np

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import asr_engine
import caption_window
import danmaku
import douyin
import live_radar
import potplayer_tuner
import recorder
import web_sniffer
import win_tray


def _load_livepot():
    mod_name = "_livepot_under_test"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    p = ROOT / "LivePot.pyw"
    spec = importlib.util.spec_from_file_location(mod_name, p)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


LP = _load_livepot()


class TestCoreRoutingAndInvariants(unittest.TestCase):
    """核心路由归一化、平台识别与六条不变量防回退测试。"""

    def test_douyin_fragment_modal_id(self):
        raw = "HQ4kd?from_tab_name=main&modal_id=7716164623619181878"
        norm = LP.normalize_url(raw)
        self.assertEqual(norm, "https://www.douyin.com/video/7716164623619181878")
        self.assertEqual(LP.detect_platform(norm), "douyin")
        self.assertTrue(LP.is_vod(norm))
        self.assertTrue(LP.is_vod("https://www.douyin.com/?modal_id=7716164623619181878"))

    def test_douyin_follow_live_normalization(self):
        raw = "https://www.douyin.com/follow/live/960132806969?anchor_id=9271743883767"
        norm = LP.normalize_url(raw)
        self.assertEqual(norm, "https://live.douyin.com/960132806969")
        self.assertEqual(LP.detect_platform(norm), "douyin")
        self.assertFalse(LP.is_vod(norm))

    def test_mobile_share_text_extraction(self):
        s1 = "4.15 f@o.qR 【TED演讲】 https://www.douyin.com/video/7716142592136566387 复制此链接打开抖音"
        self.assertEqual(LP.normalize_url(s1), "https://www.douyin.com/video/7716142592136566387")
        s2 = "【推荐视频】 https://www.bilibili.com/video/BV1GJ411x7h7 快来看"
        self.assertEqual(LP.normalize_url(s2), "https://www.bilibili.com/video/BV1GJ411x7h7")
        s3 = "https://www.bilibili.com/video/BV1GJ411x7h7/?spm_id_from=333.1007&vd_source=abc&p=1"
        self.assertEqual(LP.normalize_url(s3), "https://www.bilibili.com/video/BV1GJ411x7h7")
        s4 = "https://www.bilibili.com/video/BV1GJ411x7h7/?p=3&spm_id_from=333.788"
        self.assertEqual(LP.normalize_url(s4), "https://www.bilibili.com/video/BV1GJ411x7h7?p=3")
        self.assertEqual(win_tray.extract_supported_url("纯文本没有任何网址 1234567890123456789"), "")

    def test_platform_and_vod_detection(self):
        self.assertEqual(LP.detect_platform("https://www.huya.com/660000"), "huya")
        self.assertFalse(LP.is_vod("https://www.huya.com/660000"))
        self.assertEqual(LP.detect_platform("https://live.bilibili.com/21622808"), "bilibili")
        self.assertFalse(LP.is_vod("https://live.bilibili.com/21622808"))
        self.assertTrue(LP.is_vod("https://www.bilibili.com/video/BV1GJ411x7h7"))
        self.assertTrue(LP.is_vod("https://www.bilibili.com/bangumi/play/ss33802"))
        self.assertTrue(LP.is_vod("https://www.youtube.com/watch?v=dQw4w9WgXcQ"))
        self.assertTrue(LP.needs_proxy("https://www.youtube.com/watch?v=dQw4w9WgXcQ"))
        self.assertTrue(LP.needs_proxy("https://www.twitch.tv/shroud"))
        self.assertFalse(LP.needs_proxy("https://live.bilibili.com/21622808"))
        self.assertFalse(LP.needs_proxy("https://www.huya.com/660000"))

    def test_invariant2_ytdlp_format_excludes_av1(self):
        for h in (None, 1080, 2160, 720):
            fmt = LP._ytdlp_format(h)
            self.assertIn("vcodec!^=av01", fmt)
            self.assertIn("acodec^=mp4a", fmt)
            if h is not None:
                self.assertIn(f"height<={h}", fmt)

    def test_log_sanitize_redacts_secrets(self):
        raw = "GET https://cdn.example.com/live.flv?wsSecret=abc123&t=999 SESSDATA=secret_val"
        cleaned = LP.sanitize(raw)
        self.assertNotIn("abc123", cleaned)
        self.assertNotIn("secret_val", cleaned)
        self.assertIn("<redacted>", cleaned)

    def test_last_media_info_thread_safe_copy(self):
        LP._set_last_media("http://127.0.0.1:9999/p?u=1", None, "douyin", "1080P", "douyin-proxy", True, "https://www.douyin.com/video/1")
        snap = LP.get_last_media()
        self.assertEqual(snap["route"], "douyin-proxy")
        self.assertTrue(snap["is_vod"])
        snap["route"] = "mutated"
        self.assertEqual(LP.get_last_media()["route"], "douyin-proxy")

    def test_list_qualities_watchdog_timeout(self):
        orig = LP.list_qualities
        LP.list_qualities = lambda u, p=None: (time.sleep(3.0), ([], {}))[1]
        t0 = time.monotonic()
        try:
            with self.assertRaises(TimeoutError):
                LP.list_qualities_with_timeout("https://example.com", timeout=0.6)
            self.assertLess(time.monotonic() - t0, 1.8)
        finally:
            LP.list_qualities = orig


class TestSmartQualityAndHistory(unittest.TestCase):
    """智能画质选档与播放历史持久化测试。"""

    def test_vod_label_formatting(self):
        lbl = LP._vod_label(1080, {"fps": 60, "tbr": 6400, "vcodec": "avc1"})
        self.assertIn("1080P", lbl)
        self.assertIn("60帧", lbl)
        self.assertIn("Mbps", lbl)

    def test_limits_from_low_and_high_spec(self):
        low = LP._limits_from({"cores": 2, "mem_gb": 4, "height": 1440}, {"mbps": 15})
        self.assertEqual(low["max_height"], 1080)
        self.assertEqual(low["capacity_kbps"], 9000)
        high = LP._limits_from({"cores": 8, "mem_gb": 16, "height": 1440}, {"mbps": 120})
        self.assertEqual(high["max_height"], 1440)
        self.assertEqual(high["capacity_kbps"], 72000)
        uhd = LP._limits_from({"cores": 8, "mem_gb": 32, "height": 2160}, {"mbps": 200})
        self.assertEqual(uhd["max_height"], 2160)

    def test_clean_cache_keeps_meta_files(self):
        with tempfile.TemporaryDirectory() as td:
            orig_dir = LP.CACHE_DIR
            LP.CACHE_DIR = pathlib.Path(td)
            try:
                (LP.CACHE_DIR / "argos_ready.json").write_text("{}", encoding="utf-8")
                (LP.CACHE_DIR / "livepot_gui.pid").write_text("{}", encoding="utf-8")
                (LP.CACHE_DIR / "bilibili_1080p_abc.mp4").write_bytes(b"0" * 4096)
                (LP.CACHE_DIR / "bilibili_1080p_abc.srt").write_text("1\n", encoding="utf-8")
                r = LP.clean_cache(keep_meta=True)
                self.assertEqual(r["deleted"], 2)
                self.assertTrue((LP.CACHE_DIR / "argos_ready.json").exists())
                self.assertTrue((LP.CACHE_DIR / "livepot_gui.pid").exists())
                self.assertFalse((LP.CACHE_DIR / "bilibili_1080p_abc.mp4").exists())
            finally:
                LP.CACHE_DIR = orig_dir

    def test_history_dedup_cap_and_position_update(self):
        with tempfile.TemporaryDirectory() as td:
            orig_f = LP.HISTORY_FILE
            LP.HISTORY_FILE = pathlib.Path(td) / "history.json"
            try:
                for i in range(35):
                    LP.record_history(f"https://www.huya.com/{1000+i}", "best", title=f"R{i}")
                LP.record_history("https://www.huya.com/1005", "best")
                LP.update_history_position("https://www.huya.com/1005", "best", 98765)
                items = LP.load_history()
                self.assertEqual(len(items), LP.HISTORY_LIMIT)
                self.assertEqual(items[0]["url"], "https://www.huya.com/1005")
                self.assertEqual(items[0]["title"], "R5")
                self.assertEqual(items[0]["position_ms"], 98765)
            finally:
                LP.HISTORY_FILE = orig_f


class TestAsrEngineAndPhase2(unittest.TestCase):
    """实时翻译 Segmenter、预设、术语表、SRT 导出器与四级回退测试。"""

    def test_segmenter_cut_rules(self):
        seg = asr_engine.Segmenter(silence_ms=400, min_sec=0.6, max_sec=12.0)
        sr = 16000
        short = (np.sin(2 * np.pi * 440 * np.arange(int(sr * 0.25)) / sr) * 0.25 * 32767).astype(np.int16).tobytes()
        speech = (np.sin(2 * np.pi * 440 * np.arange(int(sr * 2.0)) / sr) * 0.25 * 32767).astype(np.int16).tobytes()
        sil = np.zeros(int(sr * 0.5), dtype=np.int16).tobytes()
        long_sp = (np.sin(2 * np.pi * 440 * np.arange(int(sr * 13.0)) / sr) * 0.25 * 32767).astype(np.int16).tobytes()

        self.assertEqual(len(seg.feed(short + sil)), 0)
        out2 = seg.feed(speech + sil)
        self.assertEqual(len(out2), 1)
        self.assertGreaterEqual(out2[0][2], 1.8)
        out3 = seg.feed(long_sp)
        self.assertEqual(len(out3), 1)
        self.assertAlmostEqual(out3[0][2], 12.0, delta=0.25)

    def test_quality_presets(self):
        self.assertIn("fast", asr_engine.QUALITY_PRESETS)
        self.assertIn("balanced", asr_engine.QUALITY_PRESETS)
        self.assertIn("accurate", asr_engine.QUALITY_PRESETS)
        c_fast = asr_engine.apply_quality_preset({}, "fast")
        self.assertEqual(c_fast["model"], "tiny.en")
        self.assertEqual(c_fast["silence_ms"], 300)
        c_acc = asr_engine.apply_quality_preset({}, "accurate")
        self.assertEqual(c_acc["beam_size"], 3)

    def test_glossary_builtin_and_custom(self):
        zh = asr_engine.apply_glossary(
            "What a crazy no scope clutch with the deagle!",
            "迪格尔用离合器打出一个无瞄准镜!",
            custom_glossary={"Furia": "黑豹队"},
            enabled=True,
        )
        self.assertIn("沙鹰", zh)
        self.assertIn("残局", zh)
        self.assertIn("盲狙", zh)

        zh2 = asr_engine.apply_glossary("Furia wins", "Furia 赢了", custom_glossary={"Furia": "黑豹队"}, enabled=True)
        self.assertIn("黑豹队", zh2)

        zh_off = asr_engine.apply_glossary("Furia wins", "Furia 赢了", custom_glossary={"Furia": "黑豹队"}, enabled=False)
        self.assertEqual(zh_off, "Furia 赢了")

    def test_srt_time_and_recorder_utf8_bom(self):
        self.assertEqual(asr_engine.format_srt_time(0.0), "00:00:00,000")
        self.assertEqual(asr_engine.format_srt_time(3661.25), "01:01:01,250")
        self.assertEqual(asr_engine.format_srt_time(-5.0), "00:00:00,000")

        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "out.srt"
            rec = asr_engine.SrtRecorder(str(p), mode="bilingual")
            rec.add(0.5, 2.75, "Hello world", "你好世界")
            rec.add(3.0, 5.1, "Second line", "第二行")
            rec.close()
            raw = p.read_bytes()
            self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
            txt = raw.decode("utf-8-sig")
            self.assertIn("00:00:00,500 --> 00:00:02,750", txt)
            self.assertIn("你好世界\nHello world", txt)

    def test_translator_timeout_and_mock_backends(self):
        # Timeout cap
        tr = asr_engine.Translator(cfg={"translator": "argos"}, init_timeout=2.0)
        tr._probe_argos = lambda deadline=None: (time.sleep(5.0), False)[1]
        t0 = time.monotonic()
        self.assertEqual(tr.init_backend(), "none")
        self.assertLess(time.monotonic() - t0, 3.0)

        # Mock Ollama + Mock OpenAI HTTP
        class _H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/api/tags":
                    b = json.dumps({"models": [{"name": "qwen2.5:7b-instruct"}]}).encode()
                    self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b)
                else:
                    self.send_response(404); self.end_headers()
            def do_POST(self):
                _ = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == "/api/chat":
                    b = json.dumps({"message": {"content": "模拟Ollama译文"}}).encode()
                else:
                    b = json.dumps({"choices": [{"message": {"content": "模拟HTTP译文"}}]}).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b)
            def log_message(self, *a): pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            r1 = asr_engine.test_translator_backend({"translator": "ollama", "ollama_url": f"http://127.0.0.1:{port}", "ollama_model": "qwen2.5:7b-instruct"})
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["backend"], "ollama")
            r2 = asr_engine.test_translator_backend({"translator": "http", "api_base": f"http://127.0.0.1:{port}/v1", "api_key": "sk-mock"})
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["backend"], "http")
        finally:
            srv.shutdown()
            srv.server_close()


class TestDouyinAndLiveRadarOffline(unittest.TestCase):
    """抖音解析工具函数与全平台中文画质映射离线测试。"""

    def test_douyin_id_and_profile_detection(self):
        self.assertEqual(douyin.video_id("https://www.douyin.com/video/7716142592136566387"), "7716142592136566387")
        self.assertEqual(douyin.video_id("HQ4kd?modal_id=7716164623619181878"), "7716164623619181878")
        self.assertTrue(douyin.is_profile_or_collection("https://www.douyin.com/user/MS4wLjABAAAAxxx"))
        self.assertTrue(douyin.is_profile_or_collection("https://www.douyin.com/collection/7123456789012345678"))
        self.assertFalse(douyin.is_profile_or_collection("https://www.douyin.com/video/7716142592136566387"))
        self.assertEqual(douyin.video_id("https://www.douyin.com/collection/7123456789012345678"), "")

    def test_douyin_pick_gear_dedup_and_sort(self):
        detail = {
            "video": {
                "bit_rate": [
                    {"bit_rate": 1500000, "play_addr": {"url_list": ["https://a/720_low.mp4"], "width": 1280, "height": 720}},
                    {"bit_rate": 2100000, "play_addr": {"url_list": ["https://a/720_hi.mp4"], "width": 1280, "height": 720}},
                    {"bit_rate": 4500000, "play_addr": {"url_list": ["https://a/1080.mp4"], "width": 1920, "height": 1080}},
                ]
            }
        }
        gears = douyin._pick_gear(detail)
        self.assertEqual(len(gears), 2)
        self.assertTrue(gears[0]["label"].startswith("1080P"))
        self.assertEqual(gears[1]["url"], "https://a/720_hi.mp4")

    def test_friendly_quality_labels(self):
        self.assertEqual(live_radar.friendly_quality_label("bilibili", "hls"), "原画 (HLS)")
        self.assertEqual(live_radar.friendly_quality_label("bilibili", "httpstream"), "原画 (FLV)")
        self.assertEqual(live_radar.friendly_quality_label("douyin", "full_hd1"), "原画（full_hd1）")
        self.assertEqual(live_radar.friendly_quality_label("twitch", "1080p60"), "1080P 60帧")
        self.assertEqual(live_radar.friendly_quality_label("other", "worst"), "流畅（最低档）")
        self.assertEqual(live_radar.friendly_quality_label("other", "audio_only"), "仅音频")

    def test_live_radar_vod_classification_offline(self):
        st = live_radar.check_live_status("https://www.bilibili.com/video/BV1GJ411x7h7")
        self.assertIsNone(st["live"])
        self.assertEqual(st["status_text"], "🎬 点播")

    def test_danmaku_unsupported_and_dedupe_offline(self):
        statuses = []
        c = danmaku.start_danmaku("https://www.twitch.tv/shroud", on_danmaku=lambda *a: None, on_status=statuses.append)
        self.assertFalse(c.is_running)
        c.stop()
        self.assertTrue(any("暂不支持" in s for s in statuses))
        d = danmaku._BoundedDedupe(maxlen=3)
        self.assertTrue(d.add("a"))
        self.assertFalse(d.add("a"))
        self.assertTrue(d.add("b"))
        self.assertTrue(d.add("c"))
        self.assertTrue(d.add("d"))
        self.assertTrue(d.add("a"))  # evicted after maxlen=3

    def test_douyu_stt_pack_unescape_and_extract(self):
        body = "type@=chatmsg/nn@=测试@A用户/txt@=hello@Sworld/cid@=999/uid@=42/"
        packed = danmaku._douyu_pack(body) + danmaku._douyu_pack("type@=uenter/nn@=foo/")
        frames = danmaku._douyu_extract_frames(packed)
        self.assertEqual(len(frames), 2)
        self.assertEqual(frames[0]["type"], "chatmsg")
        self.assertEqual(frames[0]["nn"], "测试@用户")
        self.assertEqual(frames[0]["txt"], "hello/world")
        self.assertEqual(frames[1]["type"], "uenter")

    def test_douyu_and_huya_room_parsing_and_routing(self):
        self.assertEqual(danmaku._parse_douyu_room_id("https://www.douyu.com/9999", resolve_online=False), "9999")
        self.assertEqual(danmaku._parse_douyu_room_id("https://www.douyu.com/topic/lpl?rid=288016", resolve_online=False), "288016")
        self.assertEqual(danmaku._parse_huya_room_id("https://www.huya.com/257085"), "257085")
        self.assertEqual(danmaku._parse_huya_room_id("https://www.huya.com/baozha?from=1"), "baozha")
        with mock.patch.object(danmaku.DouyuDanmakuClient, "start", lambda self: self), \
             mock.patch.object(danmaku.HuyaDanmakuClient, "start", lambda self: self):
            c_dy = danmaku.start_danmaku("https://www.douyu.com/9999", on_danmaku=lambda *a: None)
            c_hy = danmaku.start_danmaku("https://www.huya.com/257085", on_danmaku=lambda *a: None)
            self.assertIsInstance(c_dy, danmaku.DouyuDanmakuClient)
            self.assertIsInstance(c_hy, danmaku.HuyaDanmakuClient)

    def test_danmaku_media_blocker_rules(self):
        self.assertTrue(danmaku._should_block_danmaku_resource("media", "https://cdn/live.flv"))
        self.assertTrue(danmaku._should_block_danmaku_resource("image", "https://cdn/a.png"))
        self.assertTrue(danmaku._should_block_danmaku_resource("xhr", "https://cdn/stream.m3u8?token=1"))
        self.assertFalse(danmaku._should_block_danmaku_resource("websocket", "wss://cdnws.api.huya.com/"))
        self.assertFalse(danmaku._should_block_danmaku_resource("script", "https://cdn/app.js"))

    def test_compute_part_sequence_clamping_and_range(self):
        parts = [{"page": i, "label": f"P{i}", "url": f"https://www.bilibili.com/video/BV1x?p={i}"} for i in range(1, 6)]
        seq = LP.compute_part_sequence(parts, start_part=2, end_part=4)
        self.assertEqual([p["page"] for p in seq], [2, 3, 4])
        seq_tail = LP.compute_part_sequence(parts, start_part=4, end_part=None)
        self.assertEqual([p["page"] for p in seq_tail], [4, 5])
        seq_clamp = LP.compute_part_sequence(parts, start_part=99, end_part=100)
        self.assertEqual([p["page"] for p in seq_clamp], [5])
        self.assertEqual(LP.compute_part_sequence([], 1, 3), [])

    def test_asr_probe_acceleration_offline_structure(self):
        res = asr_engine.probe_acceleration(ollama_url="http://127.0.0.1:19999", timeout=0.2)
        for key in ("cuda_devices", "cublas_ok", "cudnn_ok", "cuda_ready",
                    "recommended_device", "cuda_detail", "ollama_online",
                    "ollama_models", "ollama_detail"):
            self.assertIn(key, res)
        self.assertFalse(res["ollama_online"])
        self.assertIn("int8", res["recommended_device"]) if not res["cuda_ready"] else self.assertIn("cuda", res["recommended_device"])

    def test_livepot_facade_version_and_doctor_16_items(self):
        self.assertEqual(LP.VERSION, "3.4.1")
        with mock.patch.object(LP.quality, "bili_login_check", return_value={"ok": False, "msg": "mock"}), \
             mock.patch.object(asr_engine, "probe_acceleration", return_value={
                 "cuda_devices": 1, "cublas_ok": False, "cudnn_ok": False, "cuda_ready": False,
                 "recommended_device": "cpu (int8)", "cuda_detail": "mock cuda",
                 "ollama_online": False, "ollama_models": [], "ollama_detail": "mock ollama",
             }):
            doc = LP.run_doctor()
            names = [r["name"] for r in doc["rows"]]
            self.assertEqual(len(names), 17)
            self.assertIn("mpv（可选播放器）", names)
            self.assertIn("GPU/CUDA 加速(ASR)", names)
            self.assertIn("本地 Ollama 服务", names)

    def test_danmaku_filter_keywords_regex_and_antiflood(self):
        flt = danmaku.DanmakuFilter(
            blocked_keywords=["加微", "/vx[:：]?\\d+/"],
            dedupe_window_sec=3.0,
            max_same_text=2,
            enabled=True,
        )
        self.assertFalse(flt.allow("u1", "扫码加微领皮肤", now=10.0))
        self.assertFalse(flt.allow("u2", "联系VX:12345", now=10.1))
        self.assertTrue(flt.allow("u3", "666666", now=10.2))
        self.assertTrue(flt.allow("u4", "666666！", now=10.5))
        # 第 3 条同文案在 3s 窗口内被刷屏节流拦截
        self.assertFalse(flt.allow("u5", "666666", now=11.0))
        # 超过 3s 窗口后恢复放行
        self.assertTrue(flt.allow("u6", "666666", now=14.0))
        self.assertEqual(flt.dropped_count, 3)
        # 关闭过滤后全部放行
        flt.set_enabled(False)
        self.assertTrue(flt.allow("u7", "扫码加微领皮肤", now=14.1))

    def test_danmaku_cfg_defaults_and_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            old_cfg = LP.CFG_FILE
            try:
                LP.CFG_FILE = pathlib.Path(td) / "config.json"
                d0 = LP._danmaku_cfg()
                self.assertTrue(d0["filter_enabled"])
                self.assertEqual(d0["font_size"], 13)
                d0["win_x"] = 1200
                d0["win_y"] = 220
                d0["blocked_keywords"] = ["广告", "/test\\d+/"]
                LP._save_danmaku_cfg(d0)
                d1 = LP._danmaku_cfg()
                self.assertEqual(d1["win_x"], 1200)
                self.assertEqual(d1["win_y"], 220)
                self.assertEqual(d1["blocked_keywords"], ["广告", "/test\\d+/"])
            finally:
                LP.CFG_FILE = old_cfg

    def test_multilingual_resolve_asr_model_and_lang(self):
        self.assertEqual(asr_engine.resolve_asr_model_and_lang("small.en", "en"), ("small.en", "en", "transcribe"))
        self.assertEqual(asr_engine.resolve_asr_model_and_lang("small.en", "ja"), ("small", "ja", "transcribe"))
        self.assertEqual(asr_engine.resolve_asr_model_and_lang("tiny.en", "ko", use_pivot_translate=True), ("tiny", "ko", "translate"))
        self.assertEqual(asr_engine.resolve_asr_model_and_lang("base.en", "auto"), ("base", None, "transcribe"))

    def test_multilingual_translator_prompt(self):
        tr_ja = asr_engine.Translator(cfg={"source_lang": "ja", "translator": "none"})
        self.assertIn("Japanese", tr_ja._system_prompt_for("こんにちは"))
        tr_ko = asr_engine.Translator(cfg={"source_lang": "ko", "translator": "none"})
        self.assertIn("Korean", tr_ko._system_prompt_for("안녕하세요"))
        tr_en = asr_engine.Translator(cfg={"source_lang": "en", "translator": "none"})
        self.assertIn("English", tr_en._system_prompt_for("hello"))

    def test_favorites_export_import_json_and_txt_dedupe(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            old_fav = LP.FAV_FILE
            try:
                LP.FAV_FILE = td_p / "favorites.json"
                sample = [
                    {"name": "虎牙赛事", "url": "https://www.huya.com/660000", "quality": "蓝光10M", "proxy": False, "group": "赛事"},
                    {"name": "B站MV", "url": "https://www.bilibili.com/video/BV1GJ411x7h7", "quality": "1080P", "proxy": False, "group": "音乐"},
                ]
                j_out = td_p / "backup.json"
                t_out = td_p / "backup.txt"
                r_j = LP.export_favorites(j_out, items=sample)
                r_t = LP.export_favorites(t_out, items=sample)
                self.assertEqual(r_j["count"], 2)
                self.assertEqual(r_t["count"], 2)

                # JSON 导入到空库
                imp1 = LP.import_favorites(j_out, existing=[], merge=True, save=True)
                self.assertEqual(imp1["added"], 2)
                self.assertEqual(imp1["skipped"], 0)
                self.assertEqual(len(LP.load_favorites()), 2)

                # TXT 混合导入（含重复项 + 抖音分享口令新项）
                messy = td_p / "messy.txt"
                messy.write_text(
                    "# 注释\n"
                    "虎牙赛事 | https://www.huya.com/660000 | best | 赛事\n"
                    "7.56 复制打开抖音，看看【TED】 https://www.douyin.com/video/7716142592136566387\n",
                    encoding="utf-8",
                )
                imp2 = LP.import_favorites(messy, existing=None, merge=True, save=True)
                self.assertEqual(imp2["added"], 1)
                self.assertEqual(imp2["skipped"], 1)
                self.assertEqual(imp2["total"], 3)
            finally:
                LP.FAV_FILE = old_fav

    def test_recorder_cmd_invariants_and_paths(self):
        cmd_ts = recorder.build_record_cmd(
            "https://example.com/live.flv", "out.ts",
            ffmpeg_path="ffmpeg", proxy="http://127.0.0.1:7890",
            headers={"Referer": "https://example.com/"},
        )
        self.assertIn("-c", cmd_ts)
        self.assertEqual(cmd_ts[cmd_ts.index("-c") + 1], "copy")
        self.assertIn("mpegts", cmd_ts)
        self.assertIn("-http_proxy", cmd_ts)
        # 本地代理地址必须绕开 http_proxy（不变量 5）
        cmd_local = recorder.build_record_cmd(
            "http://127.0.0.1:18080/p?u=x", "out.mp4",
            ffmpeg_path="ffmpeg", proxy="http://127.0.0.1:7890",
        )
        self.assertNotIn("-http_proxy", cmd_local)
        self.assertIn("mp4", cmd_local)
        san = recorder.sanitize_filename('a:b/c*?"<>|')
        self.assertTrue(san and not any(ch in san for ch in '\\/:*?"<>|'))

    def test_live_monitor_edge_transitions_and_fast_stop(self):
        favs = [{"name": "A", "url": "https://www.huya.com/1"}, {"name": "B", "url": "https://www.huya.com/2"}]
        seq = [
            {"https://www.huya.com/1": {"live": True, "title": "A1"}, "https://www.huya.com/2": {"live": False, "title": ""}},
            {"https://www.huya.com/1": {"live": True, "title": "A2"}, "https://www.huya.com/2": {"live": True, "title": "B2"}},
            {"https://www.huya.com/1": {"live": True, "title": "A3"}, "https://www.huya.com/2": {"live": True, "title": "B3"}},
            {"https://www.huya.com/1": {"live": True, "title": "A4"}, "https://www.huya.com/2": {"live": False, "title": ""}},
            {"https://www.huya.com/1": {"live": True, "title": "A5"}, "https://www.huya.com/2": {"live": True, "title": "B5"}},
        ]
        idx = {"i": 0}
        alerts = []
        def _fake_check(items):
            cur = seq[min(idx["i"], len(seq) - 1)]
            idx["i"] += 1
            out = {}
            for it in items:
                u = it["url"] if isinstance(it, dict) else it
                if u in cur:
                    out[u] = cur[u]
            return out
        mon = live_radar.LiveMonitor(
            get_favorites_fn=lambda: favs,
            on_went_live=lambda f, s: alerts.append((f["name"], s["title"])),
            interval_sec=60.0,
            check_fn=_fake_check,
        )
        self.assertEqual(len(mon.poll_once()), 0)  # seed
        self.assertEqual(len(mon.poll_once()), 1)  # B went live
        self.assertEqual(len(mon.poll_once()), 0)  # still live
        self.assertEqual(len(mon.poll_once()), 0)  # went offline
        self.assertEqual(len(mon.poll_once()), 1)  # came back live
        self.assertEqual(alerts, [("B", "B2"), ("B", "B5")])
        self.assertEqual(mon.last_went_live["fav"]["name"], "B")
        mon.start()
        t0 = time.monotonic()
        mon.stop()
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertFalse(mon.is_running)

    def test_load_queue_urls_mixed_share_and_dedupe(self):
        lines = [
            "# comment",
            "B站MV | https://www.bilibili.com/video/BV1GJ411x7h7 | 1080P",
            "复制打开抖音 https://www.douyin.com/video/7716142592136566387",
            "https://www.bilibili.com/video/BV1GJ411x7h7",  # dup
            "https://www.huya.com/660000",
        ]
        urls = LP.load_queue_urls(lines)
        self.assertEqual(urls, [
            "https://www.bilibili.com/video/BV1GJ411x7h7",
            "https://www.douyin.com/video/7716142592136566387",
            "https://www.huya.com/660000",
        ])

    def test_compute_watch_stats_offline(self):
        with tempfile.TemporaryDirectory() as td:
            c_dir = pathlib.Path(td) / "cache"
            r_dir = pathlib.Path(td) / "recordings"
            c_dir.mkdir()
            r_dir.mkdir()
            (c_dir / "a.mp4").write_bytes(b"0" * 1048576)
            (r_dir / "b.ts").write_bytes(b"1" * 2097152)
            st = LP.compute_watch_stats(
                history=[
                    {"url": "https://www.huya.com/660000", "platform": "huya"},
                    {"url": "https://www.bilibili.com/video/BV1GJ411x7h7", "platform": "bilibili"},
                    {"url": "https://www.huya.com/998", "platform": "huya"},
                ],
                favorites=[{"name": "A", "url": "https://www.huya.com/660000"}],
                cache_dir=c_dir,
                recordings_dir=r_dir,
            )
            self.assertEqual(st["favorites_count"], 1)
            self.assertEqual(st["history_count"], 3)
            self.assertEqual(st["cache_files"], 1)
            self.assertAlmostEqual(st["cache_mb"], 1.0, places=2)
            self.assertAlmostEqual(st["rec_mb"], 2.0, places=2)
            self.assertIn("虎牙 2次", st["report"])

    def test_theme_palettes_and_dpi_api(self):
        self.assertIn("dark", LP.THEMES)
        self.assertIn("light", LP.THEMES)
        for k in ("bg", "panel", "input_bg", "fg", "muted", "accent", "select_bg"):
            self.assertIn(k, LP.THEMES["dark"])
            self.assertIn(k, LP.THEMES["light"])
        mode = LP.enable_high_dpi()
        self.assertIn(mode, ("per-monitor-v2", "per-monitor", "system", "none"))

    def test_danmaku_recorder_ass_and_txt_export(self):
        self.assertEqual(danmaku.format_ass_time(65.43), "0:01:05.43")
        self.assertEqual(danmaku.format_ass_time(-5.0), "0:00:00.00")
        esc = danmaku.escape_ass_text("{hack}\\N\nhello")
        self.assertNotIn("{", esc)
        self.assertNotIn("\\", esc)
        with tempfile.TemporaryDirectory() as td:
            ass_p = pathlib.Path(td) / "live.ass"
            txt_p = pathlib.Path(td) / "live.txt"
            with danmaku.DanmakuRecorder(ass_p) as r_ass:
                r_ass.add("Alice", "666666", rel_sec=1.25)
                r_ass.add("Bob", "{tag}test", rel_sec=3.5)
                self.assertEqual(r_ass.count, 2)
            raw_ass = ass_p.read_bytes()
            self.assertTrue(raw_ass.startswith(b"\xef\xbb\xbf"))
            txt_ass = raw_ass.decode("utf-8-sig")
            self.assertIn("[Script Info]", txt_ass)
            self.assertIn("[Events]", txt_ass)
            self.assertIn(r"\move(", txt_ass)
            with danmaku.DanmakuRecorder(txt_p) as r_txt:
                r_txt.add("Alice", "hello", rel_sec=12.3)
                self.assertEqual(r_txt.count, 1)
            self.assertIn("[00:12.3] Alice: hello", txt_p.read_text(encoding="utf-8-sig"))

    def test_env_run_bench_mocked_structure(self):
        class _FakeResp:
            status = 200
            def read(self, n=-1): return b"ok"
            def __enter__(self): return self
            def __exit__(self, *a): return False
        class _FakeOpener:
            def open(self, req, timeout=4.0): return _FakeResp()
        with mock.patch("urllib.request.build_opener", return_value=_FakeOpener()), \
             mock.patch("socket.create_connection", return_value=_FakeResp()):
            res = LP.run_bench(timeout=1.0)
            self.assertEqual(len(res["rows"]), 7)
            self.assertIn("全平台线路延迟测速", res["report"])
            self.assertTrue(all(r["ok"] for r in res["rows"]))

    def test_v200_complete_exports_and_invariants(self):
        import livepot as pkg
        self.assertEqual(LP.VERSION, "3.4.1")
        for sym in pkg.__all__:
            self.assertTrue(hasattr(LP, sym), f"Missing facade export: {sym}")
        # 不变量 2：各档均严禁 av01
        for h in (2160, 1440, 1080, 720, 480):
            fmt = LP._ytdlp_format(h)
            self.assertIn("vcodec!^=av01", fmt)
        # 不变量 5：_NO_PROXY_OPENER 不含任何启用的系统代理处理器
        import urllib.request
        active_proxy_handlers = [
            h for h in LP._NO_PROXY_OPENER.handlers
            if isinstance(h, urllib.request.ProxyHandler) and getattr(h, "proxies", None)
        ]
        self.assertEqual(active_proxy_handlers, [])

    def test_caption_window_500_history_search_and_export(self):
        self.assertEqual(caption_window.HISTORY_MAXLEN, 500)
        win = caption_window.CaptionWindow(parent=None)
        try:
            self.assertEqual(win._history.maxlen, 500)
            win.show("Welcome to LivePot 2.0", "欢迎使用 LivePot 2.0")
            win.show("Lossless recording enabled", "无损录制已开启")
            win.show("GPU check ready", "GPU 检测就绪")
            win.win.update()
            self.assertEqual(len(win.get_history()), 3)
            self.assertEqual(len(win.get_history(query="livepot")), 1)
            self.assertEqual(len(win.get_history(query="无损")), 1)
            with tempfile.TemporaryDirectory() as td:
                srt_p = pathlib.Path(td) / "hist.srt"
                txt_p = pathlib.Path(td) / "hist.txt"
                self.assertEqual(win.export_history(srt_p), 3)
                self.assertEqual(win.export_history(txt_p), 3)
                self.assertTrue(srt_p.read_bytes().startswith(b"\xef\xbb\xbf"))
                self.assertIn("-->", srt_p.read_text(encoding="utf-8-sig"))
                self.assertIn("欢迎使用 LivePot 2.0", txt_p.read_text(encoding="utf-8-sig"))
        finally:
            win.close()

    def test_v210_asr_cache_local_first_cuda_skip_and_start_sec(self):
        # 1) AudioTap start_sec 应把 -ss 放在 -i 之前实现续播字幕同步
        tap = asr_engine.AudioTap("demo.mp4", ffmpeg_path="ffmpeg", realtime=True, start_sec=21.5)
        cmd = tap.build_cmd()
        self.assertIn("-ss", cmd)
        self.assertLess(cmd.index("-ss"), cmd.index("-i"))
        self.assertEqual(cmd[cmd.index("-ss") + 1], "21.50")

        # 2) Transcriber 跳过残缺 CUDA、优先 local_files_only=True 并命中进程内模型缓存
        asr_engine.clear_model_caches()
        calls = []

        class _FakeWhisper:
            def __init__(self, model_name, device="cpu", compute_type="int8", local_files_only=False):
                calls.append((model_name, device, compute_type, local_files_only))

        fake_fw = type(sys)("faster_whisper")
        fake_fw.WhisperModel = _FakeWhisper
        try:
            with mock.patch.dict(sys.modules, {"faster_whisper": fake_fw}), \
                 mock.patch.object(asr_engine, "_cuda_runtime_ready", return_value=(False, "缺少 CUDA 12 运行库（cublas64_12.dll）")):
                tr1 = asr_engine.Transcriber(model_name="small.en", device="auto")
                m1 = tr1.ensure_loaded()
                self.assertEqual(tr1.device_used, "cpu")
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0], ("small.en", "cpu", "int8", True))

                # 第二次构造同配置 Transcriber 应直接命中内存缓存，不再实例化 WhisperModel
                tr2 = asr_engine.Transcriber(model_name="small.en", device="auto")
                m2 = tr2.ensure_loaded()
                self.assertIs(m1, m2)
                self.assertEqual(len(calls), 1)
        finally:
            asr_engine.clear_model_caches()

    def test_v210_fullscreen_topmost_heartbeat_and_styles(self):
        import os
        cwin = caption_window.CaptionWindow(parent=None)
        dwin = danmaku.DanmakuOverlay(parent=None)
        try:
            cwin.win.update()
            dwin.win.update()
            self.assertIsNotNone(cwin._topmost_after)
            self.assertIsNotNone(dwin._topmost_after_id)
            if os.name == "nt":
                self.assertTrue(cwin._win32_styled)
                self.assertTrue(dwin._win32_styled)
        finally:
            cwin.close()
            dwin.close()
        self.assertIsNone(cwin._topmost_after)
        self.assertIsNone(dwin._topmost_after_id)

    def test_v210_dash_select_mpd_proxy_cache_hit_and_pot_new_args(self):
        # 1) select_dash_pair 严禁 av01，遵循不变量 2
        fake_info = {
            "duration": 120.0,
            "formats": [
                {"format_id": "av1", "height": 2160, "width": 3840, "vcodec": "av01.0.08M.08", "acodec": "none", "tbr": 9000, "url": "https://cdn/av1.m4s"},
                {"format_id": "h264_1080", "height": 1080, "width": 1920, "vcodec": "avc1.640033", "acodec": "none", "tbr": 3200, "url": "https://cdn/v1080.m4s", "_bili_dash_init": "0-900", "_bili_dash_index": "901-2000"},
                {"format_id": "h264_720", "height": 720, "width": 1280, "vcodec": "avc1.64001f", "acodec": "none", "tbr": 1500, "url": "https://cdn/v720.m4s"},
                {"format_id": "aac", "vcodec": "none", "acodec": "mp4a.40.2", "abr": 128, "url": "https://cdn/a.m4s", "_bili_dash_init": "0-700", "_bili_dash_index": "701-1500"},
            ],
        }
        v_best, a_best = LP.select_dash_pair(fake_info, height=None)
        self.assertEqual(v_best["format_id"], "h264_1080")
        self.assertEqual(a_best["format_id"], "aac")
        v_720, _ = LP.select_dash_pair(fake_info, height=720)
        self.assertEqual(v_720["format_id"], "h264_720")

        # 2) 本地 MPD 注册与 HTTP 响应校验
        mpd_url, audio_url = LP.register_dash_mpd(v_best, a_best, duration_sec=120.0)
        self.assertIn("/dash/", mpd_url)
        self.assertIn("/p?", audio_url)
        with LP._NO_PROXY_OPENER.open(mpd_url, timeout=5) as resp:
            body = resp.read().decode("utf-8")
            self.assertEqual(resp.headers.get("Content-Type"), "application/dash+xml")
            self.assertIn("<SegmentBase", body)
            self.assertIn("avc1.640033", body)
            self.assertIn("mp4a.40.2", body)

        # 3) _download_vod 命中已有本地缓存时零子进程秒返回
        with tempfile.TemporaryDirectory() as td:
            dest = pathlib.Path(td) / "bilibili_best_hit.mp4"
            dest.write_bytes(b"X" * 4096)
            with mock.patch("subprocess.Popen", side_effect=AssertionError("不应触发下载子进程")):
                got = LP._download_vod("https://www.bilibili.com/video/BV1test", "best", dest=dest)
            self.assertEqual(got, dest)

        # 4) _play_streamlink 必传 --player-args "/new {playerinput}"（消灭 AllowMultiple=0 [-] 弹窗）
        captured_cmds = []

        class _FakeProc:
            pid = 12345
            stdout = iter([])
            returncode = 0
            def wait(self): return 0

        with mock.patch("subprocess.Popen", side_effect=lambda cmd, **kw: (captured_cmds.append(cmd), _FakeProc())[1]):
            LP._play_streamlink("https://live.bilibili.com/6", "best", None)
        self.assertEqual(len(captured_cmds), 1)
        self.assertIn("--player-args", captured_cmds[0])
        self.assertEqual(captured_cmds[0][captured_cmds[0].index("--player-args") + 1], "/new {playerinput}")

    def test_v220_stream_default_cache_first_cpu_threads_and_ollama_neg_cache(self):
        # 1) _optimal_cpu_threads 返回合理物理核区间 [4, 8]，且传给 WhisperModel
        th = asr_engine._optimal_cpu_threads()
        self.assertGreaterEqual(th, 4)
        self.assertLessEqual(th, 8)
        asr_engine.clear_model_caches()
        seen_kw = []

        class _FakeWhisperWithThreads:
            def __init__(self, model_name, device="cpu", compute_type="int8",
                         local_files_only=False, cpu_threads=0):
                seen_kw.append((device, local_files_only, cpu_threads))

        fake_fw = type(sys)("faster_whisper")
        fake_fw.WhisperModel = _FakeWhisperWithThreads
        try:
            with mock.patch.dict(sys.modules, {"faster_whisper": fake_fw}), \
                 mock.patch.object(asr_engine, "_cuda_runtime_ready", return_value=(False, "missing")):
                asr_engine.Transcriber(model_name="small.en", device="auto").ensure_loaded()
                self.assertEqual(seen_kw, [("cpu", True, th)])

            # 2) Ollama 30s 负缓存：首次 TCP 失败后，第二次普通初始化直接跳过 TCP；force_probe=True 必重探
            tcp_calls = [0]

            def _fake_tcp(self_tr, url, timeout=0.5):
                tcp_calls[0] += 1
                return False

            with mock.patch.object(asr_engine.Translator, "_fast_tcp_check", _fake_tcp):
                t1 = asr_engine.Translator(cfg={"translator": "ollama"})
                self.assertFalse(t1._probe_ollama())
                self.assertEqual(tcp_calls[0], 1)

                t2 = asr_engine.Translator(cfg={"translator": "ollama"})
                self.assertFalse(t2._probe_ollama())
                self.assertEqual(tcp_calls[0], 1)  # 命中 30s 负缓存，零等待

                t3 = asr_engine.Translator(cfg={"translator": "ollama"}, force_probe=True)
                self.assertFalse(t3._probe_ollama())
                self.assertEqual(tcp_calls[0], 2)  # force_probe 强制实时重探
        finally:
            asr_engine.clear_model_caches()

        # 3) _play_vod_stream 若命中本地完整缓存，优先委托 _play_vod_cache 秒开并支持 PotPlayer 续播
        with tempfile.TemporaryDirectory() as td:
            fake_cache = pathlib.Path(td) / "bilibili_best_cached.mp4"
            fake_cache.write_bytes(b"M" * 4096)
            with mock.patch.object(LP.positions, "_cache_file", return_value=fake_cache), \
                 mock.patch.object(LP.players, "_play_vod_cache", return_value="vod-cache-file") as m_cache:
                route = LP.players._play_vod_stream("https://www.bilibili.com/video/BV1test", "best", None)
            self.assertEqual(route, "vod-cache-file")
            self.assertEqual(m_cache.call_count, 1)

        # 4) 默认 vod_mode 为 stream（极速秒开），且心跳收紧至 250ms
        with mock.patch.object(LP.config, "_load_config", return_value={}), \
             mock.patch.object(LP.config, "POTPLAYER", "PotPlayerMini64.exe"), \
             mock.patch.object(LP.players, "_play_vod_stream", return_value="vod-dash-stream") as m_stream, \
             mock.patch.object(LP.positions, "record_history"):
            r_def = LP.play("https://www.bilibili.com/video/BV1GJ411x7h7", "1080P")
        self.assertEqual(r_def, "vod-dash-stream")
        self.assertEqual(m_stream.call_count, 1)
        self.assertEqual(caption_window.TOPMOST_HEARTBEAT_MS, 250)
        self.assertEqual(danmaku.TOPMOST_HEARTBEAT_MS, 250)

    def test_v230_douyin_routing_nonblocking_env_prefetch_and_pot_reuse(self):
        import ast
        import time as _t
        import urllib.request as _ureq

        # 1) 抖音各类网页视频链接归一化（?modal_id= / ?vid= / ?aweme_id= / /jingxuan?modal_id= / /note/）
        for raw in (
            "https://www.douyin.com/?modal_id=7716142592136566387",
            "https://www.douyin.com/jingxuan?modal_id=7716142592136566387&recommend=1",
            "https://www.douyin.com/?vid=7716142592136566387",
            "https://www.douyin.com/?aweme_id=7716142592136566387",
            "https://www.douyin.com/note/7716142592136566387",
        ):
            self.assertEqual(LP.normalize_url(raw), "https://www.douyin.com/video/7716142592136566387")
            self.assertTrue(LP.is_vod(raw))
            self.assertFalse(LP.is_douyin_non_playable_page(raw))

        # 2) 抖音首页/推荐流（无视频 ID）应 <50ms 秒拒并给出中文引导，绝不误入 streamlink
        for bad in ("https://www.douyin.com/", "https://www.douyin.com/?recommend=1"):
            self.assertTrue(LP.is_douyin_non_playable_page(bad))
            t0 = _t.monotonic()
            with mock.patch("subprocess.run", side_effect=AssertionError("不应调用 streamlink")):
                with self.assertRaises(RuntimeError) as ctx:
                    LP.list_qualities(bad)
            self.assertLess(_t.monotonic() - t0, 0.2)
            self.assertIn("分享", str(ctx.exception))

        # 3) env.probe_env(force=False) 过期时走 stale-while-revalidate 零阻塞秒返
        stale_env = {"_ts": 1.0, "hardware": {"cores": 8}, "speed": {"mbps": 100.0},
                     "limits": {"max_height": 1440, "capacity_kbps": 60000, "measured_mbps": 100.0}}
        with tempfile.TemporaryDirectory() as td:
            ef = pathlib.Path(td) / "env.json"
            ef.write_text(json.dumps(stale_env), encoding="utf-8")
            with mock.patch.object(LP.env, "ENV_FILE", ef), \
                 mock.patch.dict(LP.env._ENV_CACHE, {"t": 0.0, "data": None}), \
                 mock.patch.object(LP.env, "_refresh_env_async") as m_bg, \
                 mock.patch.object(LP.env, "_ps_json", side_effect=AssertionError("不应同步阻塞探测")):
                res = LP.env.probe_env(force=False)
            self.assertEqual(res["limits"]["max_height"], 1440)
            self.assertEqual(m_bg.call_count, 1)

        # 4) netproxy 内存首包预缓冲命中 Range: bytes=0-63 时零上游请求秒回 206
        fake_url = "https://cdn.example.invalid/prefetch_test.m4s"
        pf_key = (fake_url, "https://www.bilibili.com/", "")
        ev = __import__("threading").Event()
        ev.set()
        payload = b"ftypmp42" + b"A" * 200
        with LP.netproxy._PREFETCH_LOCK:
            LP.netproxy._PREFETCH_CACHE[pf_key] = {
                "event": ev, "data": payload, "total": 10000, "ctype": "video/mp4", "ts": _t.monotonic(),
            }
        try:
            prox = LP.netproxy._proxied(fake_url, referer="https://www.bilibili.com/")
            req = _ureq.Request(prox, headers={"Range": "bytes=0-63"})
            with mock.patch.object(LP.netproxy, "_opener_for_proxy", side_effect=AssertionError("命中内存首包不应访问上游")):
                with LP._NO_PROXY_OPENER.open(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 206)
                    self.assertEqual(resp.headers.get("Content-Range"), "bytes 0-63/10000")
                    body = resp.read()
                    self.assertEqual(body, payload[:64])
        finally:
            with LP.netproxy._PREFETCH_LOCK:
                LP.netproxy._PREFETCH_CACHE.pop(pf_key, None)

        # 5) _launch_and_wait_potplayer 复用已有 PotPlayer 时不传 /new，无运行实例时必传 /new
        seen_cmds = []

        class _FastProc:
            returncode = 0
            def wait(self): return 0

        with mock.patch.object(LP.config, "POTPLAYER", r"C:\Pot\PotPlayerMini64.exe"), \
             mock.patch("subprocess.Popen", side_effect=lambda cmd, **kw: (seen_cmds.append(cmd), _FastProc())[1]), \
             mock.patch.object(LP.players, "_find_running_potplayer_pid", return_value=99999), \
             mock.patch.object(LP.players, "_pid_is_alive", side_effect=[True, False]):
            LP.players._launch_and_wait_potplayer("http://127.0.0.1:9999/dash/a.mpd", allow_reuse=True)
        self.assertEqual(seen_cmds[-1], [r"C:\Pot\PotPlayerMini64.exe", "http://127.0.0.1:9999/dash/a.mpd"])

        with mock.patch.object(LP.config, "POTPLAYER", r"C:\Pot\PotPlayerMini64.exe"), \
             mock.patch("subprocess.Popen", side_effect=lambda cmd, **kw: (seen_cmds.append(cmd), _FastProc())[1]), \
             mock.patch.object(LP.players, "_find_running_potplayer_pid", return_value=0):
            LP.players._launch_and_wait_potplayer("http://127.0.0.1:9999/dash/a.mpd", allow_reuse=True)
        self.assertEqual(seen_cmds[-1], [r"C:\Pot\PotPlayerMini64.exe", "/new", "http://127.0.0.1:9999/dash/a.mpd"])

        # 6) 静态 AST 回归守卫：livepot/gui.py 内 except ... as exc 下的 lambda 禁止直接捕获未绑定自由变量 exc
        gui_src = (ROOT / "livepot" / "gui.py").read_text(encoding="utf-8")
        tree = ast.parse(gui_src)
        bad_lambdas = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and node.name:
                ex_name = node.name
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Lambda):
                        bound_args = {a.arg for a in (sub.args.args + sub.args.kwonlyargs)}
                        for ref in ast.walk(sub.body):
                            if isinstance(ref, ast.Name) and ref.id == ex_name and ex_name not in bound_args:
                                bad_lambdas.append((sub.lineno, ex_name))
        self.assertEqual(bad_lambdas, [], f"发现 Python 3 异常自由变量闭包隐患：{bad_lambdas}")

    def test_v300_potplayer_tuner_ini_utf16_patch_backup_and_restore(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = pathlib.Path(td)
            fake_exe = pdir / "PotPlayerMini64.exe"
            fake_exe.write_bytes(b"MZ")
            ini = pdir / "PotPlayerMini64.ini"
            orig_text = (
                "[RememberFiles]\r\n"
                "0=12345=E:\\Videos\\keep_me.mp4\r\n"
                "[Settings]\r\n"
                "D3DFullScreenUi=1\r\n"
                "RememberPosition=0\r\n"
                "VideoRen2=10\r\n"
                "PreviewThumbnail=1\r\n"
                "[ExtCodec\\0000]\r\n"
                "Name=LAV Video Decoder\r\n"
            )
            ini.write_bytes(orig_text.encode("utf-16"))
            bdir = pdir / "bak"
            bdir.mkdir()

            with mock.patch.object(potplayer_tuner, "_read_lav_reg", return_value=None), \
                 mock.patch.object(potplayer_tuner, "_write_lav_reg", return_value=[]), \
                 mock.patch.object(potplayer_tuner, "_is_potplayer_running", return_value=False):
                res = potplayer_tuner.apply_preset("lowlatency", pot_exe=str(fake_exe), backup_dir=bdir)
            self.assertTrue(res["ok"])
            self.assertTrue(res["live_low_latency"])
            self.assertTrue((pdir / "PotPlayerMini64.ini.livepot.orig.bak").is_file())

            # 必须完整保留 UTF-16LE BOM 与 [RememberFiles] 段落
            new_raw = ini.read_bytes()
            self.assertTrue(new_raw.startswith(b"\xff\xfe"))
            new_txt = new_raw.decode("utf-16")
            self.assertIn("0=12345=E:\\Videos\\keep_me.mp4", new_txt)
            self.assertIn("D3DFullScreenUi=0", new_txt)
            self.assertIn("RememberPosition=1", new_txt)
            self.assertIn("PreviewThumbnail=0", new_txt)
            self.assertIn("VideoRen2=10", new_txt)  # 未触碰用户渲染器

            # 一键还原应完整恢复原始 INI 内容（mock 注册表避免单测触碰宿主机真实 HKCU\Software\LAV）
            with mock.patch.object(potplayer_tuner, "_restore_lav_reg", return_value=0) as m_rest_reg:
                rest = potplayer_tuner.restore_backup(pot_exe=str(fake_exe), backup_dir=bdir)
            self.assertTrue(rest["ok"])
            self.assertTrue(rest["restored_ini"])
            self.assertGreaterEqual(m_rest_reg.call_count, 1)
            self.assertEqual(ini.read_bytes().decode("utf-16"), orig_text)

    def test_v300_potplayer_tuner_scoring_rtx_and_presets(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = pathlib.Path(td)
            fake_exe = pdir / "PotPlayerMini64.exe"
            fake_exe.write_bytes(b"MZ")
            ini = pdir / "PotPlayerMini64.ini"
            ini.write_bytes("[Settings]\r\nD3DFullScreenUi=0\r\nRememberPosition=1\r\nVideoRen2=16\r\n".encode("utf-16"))

            def _fake_reg_bad(sub):
                if "Video" in sub:
                    return {}  # HWAccel=0 (CPU 软解)
                if "Splitter" in sub:
                    return {"NetworkAnalysisDuration": 10000, "QueueMaxSize": 500, "QueueMaxPackets": 350}
                return None

            with mock.patch.object(potplayer_tuner, "_read_lav_reg", side_effect=_fake_reg_bad), \
                 mock.patch.object(potplayer_tuner, "_is_potplayer_running", return_value=False):
                bad_info = potplayer_tuner.inspect_potplayer(
                    pot_exe=str(fake_exe), gpu_name="NVIDIA GeForce RTX 4050 Laptop GPU", backup_dir=pdir
                )
            self.assertEqual(bad_info["score"], 50)
            self.assertTrue(bad_info["rtx_vsr_capable"])
            self.assertIn("50 / 100", potplayer_tuner.format_report(bad_info))

            def _fake_reg_good(sub):
                if "Video" in sub:
                    return {"HWAccel": 5}
                if "Splitter" in sub:
                    return {"NetworkAnalysisDuration": 800, "QueueMaxSize": 256, "QueueMaxPackets": 250}
                return None

            with mock.patch.object(potplayer_tuner, "_read_lav_reg", side_effect=_fake_reg_good), \
                 mock.patch.object(potplayer_tuner, "_is_potplayer_running", return_value=False):
                good_info = potplayer_tuner.inspect_potplayer(
                    pot_exe=str(fake_exe), gpu_name="NVIDIA GeForce RTX 4050 Laptop GPU", backup_dir=pdir
                )
            self.assertEqual(good_info["score"], 100)
            self.assertEqual(set(potplayer_tuner.PRESETS.keys()), {"balanced", "lowlatency", "quality"})

    def test_v300_low_latency_streamlink_and_netproxy_nodelay(self):
        # 1) potplayer_tuner 已导出在 livepot.__all__
        self.assertIn("potplayer_tuner", LP.__all__)
        self.assertIsNotNone(LP.potplayer_tuner)

        # 2) _play_streamlink 在 live_low_latency=True 时注入 --hls-live-edge 2，关闭时不注入
        cmds = []

        class _DummyProc:
            pid = 54321
            stdout = iter([])
            returncode = 0
            def wait(self): return 0

        with mock.patch("subprocess.Popen", side_effect=lambda cmd, **kw: (cmds.append(cmd), _DummyProc())[1]), \
             mock.patch.object(LP.config, "_ui_cfg", return_value={"live_low_latency": True}):
            LP._play_streamlink("https://live.bilibili.com/6", "best", None)
        self.assertIn("--hls-live-edge", cmds[-1])
        self.assertEqual(cmds[-1][cmds[-1].index("--hls-live-edge") + 1], "2")

        with mock.patch("subprocess.Popen", side_effect=lambda cmd, **kw: (cmds.append(cmd), _DummyProc())[1]), \
             mock.patch.object(LP.config, "_ui_cfg", return_value={"live_low_latency": False}):
            LP._play_streamlink("https://live.bilibili.com/6", "best", None)
        self.assertNotIn("--hls-live-edge", cmds[-1])

        # 3) _StreamProxyHandler.setup 覆盖存在（用于启用 TCP_NODELAY + 256KB 缓冲）
        self.assertIsNot(LP.netproxy._StreamProxyHandler.setup, __import__("http.server").server.BaseHTTPRequestHandler.setup)

    def test_v310_bridge_server_health_play_cors_and_security(self):
        import urllib.error as _uerr
        import urllib.request as _ureq

        received = []
        srv = LP.BridgeServer(on_play=lambda p: received.append(p), port=0)
        self.assertTrue(srv.start())
        try:
            base = f"http://127.0.0.1:{srv.actual_port}"
            # 1) GET /health 返回正确版本与 CORS 头
            req_h = _ureq.Request(f"{base}/health", headers={"Origin": "chrome-extension://abcdef123456"})
            with LP._NO_PROXY_OPENER.open(req_h, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "chrome-extension://abcdef123456")
                body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(body["ok"])
                self.assertEqual(body["version"], LP.VERSION)

            # 2) POST /play 归一化 B站追踪链接并回调 on_play
            payload = json.dumps({
                "url": "https://www.bilibili.com/video/BV1GJ411x7h7/?spm_id_from=333.1007",
                "quality": "1080P",
                "translate": True,
            }).encode("utf-8")
            req_p = _ureq.Request(
                f"{base}/play",
                data=payload,
                headers={"Content-Type": "application/json", "Origin": "chrome-extension://abcdef123456"},
                method="POST",
            )
            with LP._NO_PROXY_OPENER.open(req_p, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(res["url"], "https://www.bilibili.com/video/BV1GJ411x7h7")
                self.assertEqual(res["platform"], "bilibili")
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0]["url"], "https://www.bilibili.com/video/BV1GJ411x7h7")
            self.assertTrue(received[0]["translate"])

            # 3) 安全边界：拒绝陌生外部网页 Origin (403)
            req_evil = _ureq.Request(
                f"{base}/play",
                data=payload,
                headers={"Content-Type": "application/json", "Origin": "https://evil.example.com"},
                method="POST",
            )
            with self.assertRaises(_uerr.HTTPError) as ctx:
                LP._NO_PROXY_OPENER.open(req_evil, timeout=5)
            self.assertEqual(ctx.exception.code, 403)
        finally:
            srv.stop()

    def test_v310_split_screen_geometry_and_dispatch(self):
        rects = LP.compute_split_rects((0, 0, 2560, 1392))
        self.assertEqual(rects, [(0, 0, 1280, 1392), (1280, 0, 1280, 1392)])
        rects_odd = LP.compute_split_rects((100, 40, 1921, 1080))
        self.assertEqual(rects_odd[0][2] + rects_odd[1][2], 1821)
        self.assertEqual(rects_odd[0][0], 100)
        self.assertEqual(rects_odd[1][0], 100 + rects_odd[0][2])

        snapped = []
        with mock.patch.object(LP.players, "get_monitor_work_area", return_value=(0, 0, 1920, 1040)), \
             mock.patch.object(LP.players, "_list_potplayer_hwnds", side_effect=[[], [101], [101, 202]]), \
             mock.patch.object(LP.players, "play", side_effect=["huya-ffmpeg-pipe", "vod-dash-stream"]) as m_play, \
             mock.patch.object(LP.players, "_snap_window_rect", side_effect=lambda hw, x, y, w, h: (snapped.append((hw, x, y, w, h)), True)[1]):
            res = LP.play_split_screen("https://www.huya.com/660000", "https://www.bilibili.com/video/BV1GJ411x7h7", quality_name="1080P")
        self.assertEqual(res["routes"], ["huya-ffmpeg-pipe", "vod-dash-stream"])
        self.assertEqual(m_play.call_count, 2)
        self.assertEqual(snapped, [(101, 0, 0, 960, 1040), (202, 960, 0, 960, 1040)])

    def test_v310_semver_update_checker_and_extension_manifest(self):
        self.assertEqual(LP._parse_semver("v3.1.0"), (3, 1, 0))
        self.assertGreater(LP._parse_semver("v3.2.0"), LP._parse_semver("3.1.0"))

        class _FakeResp:
            def __init__(self, body): self._b = body
            def read(self): return self._b
            def __enter__(self): return self
            def __exit__(self, *a): return False

        class _FakeOpener:
            def open(self, req, timeout=5):
                return _FakeResp(json.dumps({"tag_name": "v3.2.0", "html_url": "https://github.com/T-art-creator/LivePot/releases/tag/v3.2.0"}).encode("utf-8"))

        with mock.patch("urllib.request.build_opener", return_value=_FakeOpener()):
            r = LP.check_for_updates(current_version="3.1.0", timeout=2.0)
        self.assertTrue(r["ok"])
        self.assertTrue(r["has_update"])
        self.assertEqual(r["latest"], "3.2.0")

        # 校验 Chrome/Edge Manifest V3 扩展清单与图标完整
        ext_dir = ROOT / "browser-extension"
        mf = json.loads((ext_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(mf["manifest_version"], 3)
        self.assertIn("http://127.0.0.1:17866/*", mf["host_permissions"])
        for fn in ("background.js", "popup.html", "popup.js", "icon16.png", "icon48.png", "icon128.png"):
            self.assertTrue((ext_dir / fn).is_file(), f"缺少扩展文件：{fn}")

    def test_v320_web_sniffer_html_extraction_scoring_and_direct_urls(self):
        self.assertTrue(web_sniffer.is_direct_media_url("https://cdn.site.example/live/stream.m3u8?token=abc"))
        self.assertTrue(web_sniffer.is_direct_media_url("https://cdn.site.example/movies/ep01.mp4"))
        self.assertFalse(web_sniffer.is_direct_media_url("https://example.com/watch/123"))

        sample_html = r'''
        <html><head><title>某小众影视站 - 第1集</title>
        <meta property="og:video" content="https://media.example.org/videos/ep1_720p.mp4"/>
        </head><body>
        <script>
          var playerCfg = {"url":"https:\/\/hls.example.org\/play\/master.m3u8?sign=xyz", "ad":"https://ads.example.org/doubleclick/ad.mp4"};
        </script>
        <video src="/local/preview.webm"></video>
        <iframe src="https://embed.example.org/player?id=99"></iframe>
        </body></html>
        '''
        cands, iframes, title = web_sniffer.extract_media_candidates_from_html(sample_html, "https://indie.example.org/watch/1")
        self.assertEqual(title, "某小众影视站 - 第1集")
        self.assertEqual(cands[0], "https://hls.example.org/play/master.m3u8?sign=xyz")  # HLS 主清单得分最高
        self.assertIn("https://media.example.org/videos/ep1_720p.mp4", cands)
        self.assertIn("https://indie.example.org/local/preview.webm", cands)
        self.assertFalse(any("doubleclick" in u for u in cands))  # 广告流被自动过滤
        self.assertEqual(iframes, ["https://embed.example.org/player?id=99"])

    def test_v320_netproxy_hls_playlist_rewrite_anti_hotlink(self):
        m3u8 = (
            "#EXTM3U\n"
            "#EXT-X-VERSION:3\n"
            '#EXT-X-KEY:METHOD=AES-128,URI="keys/enc.key"\n'
            "#EXTINF:6.0,\n"
            "seg_0001.ts\n"
            "#EXTINF:6.0,\n"
            "https://cdn2.example.org/sub/variant.m3u8\n"
        )
        out = LP.rewrite_hls_playlist(
            m3u8,
            base_url="https://hls.example.org/v1/index.m3u8",
            referer="https://indie.example.org/",
        )
        self.assertIn('/p?', out)
        self.assertIn('keys%2Fenc.key', out)
        self.assertIn('seg_0001.ts', out)
        self.assertIn('/hls?', out)
        self.assertIn('variant.m3u8', out)
        self.assertIn('ref=https%3A%2F%2Findie.example.org%2F', out)

    def test_v320_third_party_routing_and_local_http_sniff_e2e(self):
        import http.server as _hs
        import threading as _th

        # 启动一个本地模拟「不知名的第三方视频网页」（内嵌 <video> + 真实 MP4 ftyp 字节）做零外网端到端实测！
        class _FakeIndieSite(_hs.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/watch/demo":
                    body = (
                        '<html><head><title>小众自建站演示视频</title></head>'
                        '<body><video src="/media/demo_1080p.mp4"></video></body></html>'
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/media/demo_1080p.mp4":
                    mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"0" * 2048
                    self.send_response(206)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Range", f"bytes 0-{len(mp4)-1}/{len(mp4)}")
                    self.send_header("Content-Length", str(len(mp4)))
                    self.end_headers()
                    self.wfile.write(mp4)
                else:
                    self.send_error(404)
            def log_message(self, *a): pass

        srv = _hs.ThreadingHTTPServer(("127.0.0.1", 0), _FakeIndieSite)
        port = srv.server_address[1]
        t = _th.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        web_sniffer.clear_sniff_cache()
        try:
            page_url = f"http://127.0.0.1:{port}/watch/demo"
            sn = web_sniffer.sniff(page_url, allow_browser=False)
            self.assertEqual(sn["title"], "小众自建站演示视频")
            self.assertEqual(sn["source"], "http-html-sniff")
            self.assertEqual(sn["streams"][0]["kind"], "mp4")
            self.assertTrue(sn["streams"][0]["url"].endswith("/media/demo_1080p.mp4"))

            # list_qualities 在 yt-dlp 不支持时应自动接力 web_sniffer 返回嗅探流
            with mock.patch.object(LP.quality, "_ytdlp_info", side_effect=RuntimeError("Unsupported URL")):
                items, meta = LP.list_qualities(page_url)
            self.assertEqual(meta["title"], "小众自建站演示视频")
            self.assertTrue(any(it["name"] == "sniff:0" for it in items))
        finally:
            srv.shutdown()
            srv.server_close()
            web_sniffer.clear_sniff_cache()

    def test_v330_cli_help_exits_zero_and_no_argparse_format_crash(self):
        import subprocess as _sp
        proc = _sp.run(
            [sys.executable, "-X", "utf8", str(ROOT / "LivePot.pyw"), "--help"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}")
        self.assertIn("--split", proc.stdout)
        self.assertIn("--sniff", proc.stdout)
        self.assertIn("--tune-pot", proc.stdout)

    def test_v330_clean_cache_preserves_tuner_backups(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            (td_p / "video_demo.mp4").write_bytes(b"123456")
            (td_p / "argos_ready.json").write_text("{}", encoding="utf-8")
            (td_p / "lav_orig_backup.json").write_text('{"backup":1}', encoding="utf-8")
            (td_p / "PotPlayerMini64.ini.livepot.orig.bak").write_text("bak", encoding="utf-8")
            with mock.patch.object(LP.config, "CACHE_DIR", td_p):
                res = LP.clean_cache(keep_meta=True)
            self.assertEqual(res["deleted"], 1)
            self.assertFalse((td_p / "video_demo.mp4").exists())
            self.assertTrue((td_p / "argos_ready.json").exists())
            self.assertTrue((td_p / "lav_orig_backup.json").exists())
            self.assertTrue((td_p / "PotPlayerMini64.ini.livepot.orig.bak").exists())

    def test_v330_hud_bar_geometry_cursor_trigger_and_status(self):
        import hud_bar as _hb

        x, y, w, h = _hb.compute_hud_geometry(1920, 1080, 680, 44, collapsed=True)
        self.assertEqual((y, h), (0, _hb.HANDLE_H))
        self.assertEqual(x, (1920 - w) // 2)

        ex, ey, ew, eh = _hb.compute_hud_geometry(1920, 1080, 720, 44, collapsed=False)
        self.assertEqual((ew, eh, ey), (720, 44, _hb.BAR_Y_OFFSET))
        self.assertEqual(ex, (1920 - 720) // 2)

        # 未展开时：移到顶部正中触发，角落不触发
        self.assertTrue(_hb.should_expand_for_cursor(960, 2, 1920, ex, ey, ew, eh, expanded=False))
        self.assertFalse(_hb.should_expand_for_cursor(100, 2, 1920, ex, ey, ew, eh, expanded=False))
        self.assertFalse(_hb.should_expand_for_cursor(960, 120, 1920, ex, ey, ew, eh, expanded=False))
        # 已展开时：在条内保持展开，远离则收起
        self.assertTrue(_hb.should_expand_for_cursor(960, 35, 1920, ex, ey, ew, eh, expanded=True))
        self.assertFalse(_hb.should_expand_for_cursor(960, 300, 1920, ex, ey, ew, eh, expanded=True))

        s_norm = _hb.format_hud_status(platform="虎牙", quality="蓝光4M", title="这是一个非常长的直播间测试标题内容")
        self.assertIn("虎牙", s_norm)
        self.assertIn("蓝光4M", s_norm)
        self.assertIn("…", s_norm)
        s_rec = _hb.format_hud_status(platform="B站", quality="1080P", recording=True, rec_text="02:15")
        self.assertIn("● 录制中 02:15", s_rec)

    def test_v330_bridge_v2_health_now_playing_sniff_and_record(self):
        import http.server as _hs
        import threading as _th
        import urllib.request as _ur

        rec_calls = []

        class _MockPage(_hs.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/p":
                    b = b"<html><title>BridgeSniff</title><video src='/v.mp4'></video></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(b)))
                    self.end_headers()
                    self.wfile.write(b)
                elif self.path == "/v.mp4":
                    mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"0" * 1024
                    self.send_response(206)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Range", f"bytes 0-{len(mp4)-1}/{len(mp4)}")
                    self.send_header("Content-Length", str(len(mp4)))
                    self.end_headers()
                    self.wfile.write(mp4)
                else:
                    self.send_error(404)
            def log_message(self, *a): pass

        page_srv = _hs.ThreadingHTTPServer(("127.0.0.1", 0), _MockPage)
        page_port = page_srv.server_address[1]
        _th.Thread(target=page_srv.serve_forever, daemon=True).start()

        srv = LP.BridgeServer(
            on_record=lambda act: (rec_calls.append(act), {"recording": True})[1],
            get_status=lambda: {"playing": True, "platform": "虎牙", "quality": "蓝光4M", "recording": False},
            port=0,
        )
        self.assertTrue(srv.start())
        opener = _ur.build_opener(_ur.ProxyHandler({}))
        web_sniffer.clear_sniff_cache()
        try:
            base = f"http://127.0.0.1:{srv.actual_port}"
            with opener.open(f"{base}/health", timeout=5) as r:
                hd = json.loads(r.read().decode("utf-8"))
                self.assertEqual(hd["version"], LP.VERSION)
                self.assertEqual(hd["now_playing"]["platform"], "虎牙")

            # POST /sniff
            req_sn = _ur.Request(
                f"{base}/sniff",
                data=json.dumps({"url": f"http://127.0.0.1:{page_port}/p"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Origin": "chrome-extension://testext"},
                method="POST",
            )
            with opener.open(req_sn, timeout=10) as r:
                sd = json.loads(r.read().decode("utf-8"))
                self.assertTrue(sd["ok"])
                self.assertEqual(sd["title"], "BridgeSniff")
                self.assertGreaterEqual(len(sd["streams"]), 1)

            # POST /record
            req_rc = _ur.Request(
                f"{base}/record",
                data=json.dumps({"action": "toggle"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Origin": "chrome-extension://testext"},
                method="POST",
            )
            with opener.open(req_rc, timeout=5) as r:
                rd = json.loads(r.read().decode("utf-8"))
                self.assertTrue(rd["ok"])
                self.assertTrue(rd["recording"])
                self.assertEqual(rec_calls, ["toggle"])
        finally:
            srv.stop()
            page_srv.shutdown()
            page_srv.server_close()
            web_sniffer.clear_sniff_cache()

    def test_v340_updater_sha256_parse_verify_and_zipslip_guard(self):
        import zipfile as _zf
        import updater as _upd

        sums = _upd.parse_sha256sums(
            "a" * 64 + "  LivePot-portable-win64.zip\n"
            + "b" * 64 + "  *LivePot-lite-win64.zip\n"
        )
        self.assertEqual(sums["LivePot-portable-win64.zip"], "a" * 64)
        self.assertEqual(sums["LivePot-lite-win64.zip"], "b" * 64)

        assets = [
            {"name": "LivePot-portable-win64.zip", "browser_download_url": "https://ex/full.zip"},
            {"name": "LivePot-lite-win64.zip", "browser_download_url": "https://ex/lite.zip"},
            {"name": "SHA256SUMS.txt", "browser_download_url": "https://ex/sums.txt"},
        ]
        za, sa = _upd.select_release_asset(assets, is_lite=True)
        self.assertEqual(za["name"], "LivePot-lite-win64.zip")
        self.assertEqual(sa["name"], "SHA256SUMS.txt")

        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            bad_zip = td_p / "evil.zip"
            with _zf.ZipFile(bad_zip, "w") as zf:
                zf.writestr("../escape.txt", "evil")
            with self.assertRaises(ValueError):
                _upd._safe_extract_zip(bad_zip, td_p / "out")

            ff_zip = td_p / "ffmpeg.zip"
            with _zf.ZipFile(ff_zip, "w") as zf:
                zf.writestr("ffmpeg-8.0-essentials/bin/ffmpeg.exe", b"MZ_FAKE_FFMPEG")
                zf.writestr("ffmpeg-8.0-essentials/bin/ffprobe.exe", b"MZ_FAKE_FFPROBE")
                zf.writestr("ffmpeg-8.0-essentials/README.txt", b"readme")
            bins = _upd.extract_ffmpeg_binaries_from_zip(ff_zip, td_p / "tools")
            self.assertTrue((td_p / "tools" / "ffmpeg.exe").is_file())
            self.assertTrue((td_p / "tools" / "ffprobe.exe").is_file())
            self.assertEqual(len(bins), 2)

            script = _upd.build_apply_update_script(td_p / "payload", td_p / "app", wait_pid=12345)
            self.assertIn("WAIT_PID=12345", script)
            self.assertIn('"config.json"', script)
            self.assertIn('"cookies.txt"', script)
            self.assertIn('"tools"', script)
            self.assertIn('"recordings"', script)

    def test_v340_updater_download_and_stage_e2e_mock_http(self):
        import http.server as _hs
        import threading as _th
        import zipfile as _zf
        import updater as _upd

        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            pkg_zip = td_p / "LivePot-lite-win64.zip"
            with _zf.ZipFile(pkg_zip, "w") as zf:
                zf.writestr("LivePot.exe", b"MZ_DEMO_EXE_V340")
                zf.writestr("README.md", b"# LivePot 3.4.0")
            good_hash = _upd.compute_file_sha256(pkg_zip)
            zip_bytes = pkg_zip.read_bytes()
            state = {"sums": f"{good_hash}  LivePot-lite-win64.zip\n".encode("utf-8")}

            class _RelSrv(_hs.BaseHTTPRequestHandler):
                def do_GET(self):
                    if self.path == "/LivePot-lite-win64.zip":
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(zip_bytes)))
                        self.end_headers()
                        self.wfile.write(zip_bytes)
                    elif self.path == "/SHA256SUMS.txt":
                        b = state["sums"]
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(b)))
                        self.end_headers()
                        self.wfile.write(b)
                    else:
                        self.send_error(404)
                def log_message(self, *a): pass

            srv = _hs.ThreadingHTTPServer(("127.0.0.1", 0), _RelSrv)
            port = srv.server_address[1]
            _th.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                rel = {
                    "version": "3.4.0",
                    "assets": [
                        {"name": "LivePot-lite-win64.zip", "browser_download_url": f"http://127.0.0.1:{port}/LivePot-lite-win64.zip"},
                        {"name": "SHA256SUMS.txt", "browser_download_url": f"http://127.0.0.1:{port}/SHA256SUMS.txt"},
                    ],
                }
                res = _upd.download_and_stage_update(rel, td_p / "stage_ok", is_lite=True)
                self.assertTrue(res["ok"])
                self.assertEqual(res["sha256"], good_hash)
                self.assertTrue((pathlib.Path(res["payload_dir"]) / "LivePot.exe").is_file())

                bad_hash = ("0" if good_hash[0] != "0" else "1") + good_hash[1:]
                state["sums"] = f"{bad_hash}  LivePot-lite-win64.zip\n".encode("utf-8")
                with self.assertRaises(RuntimeError) as ctx:
                    _upd.download_and_stage_update(rel, td_p / "stage_bad", is_lite=True)
                self.assertIn("SHA-256", str(ctx.exception))
            finally:
                srv.shutdown()
                srv.server_close()

    def test_v340_mpv_dual_engine_cmd_and_potplayer_invariants(self):
        self.assertEqual(LP.parse_seek_seconds("01:02:03"), 3723.0)
        self.assertEqual(LP.parse_seek_seconds("03:25"), 205.0)
        self.assertEqual(LP.parse_seek_seconds(120), 120.0)

        with mock.patch.object(LP.config, "POTPLAYER", r"C:\Pot\PotPlayerMini64.exe"), \
             mock.patch.object(LP.config, "MPV", r"C:\mpv\mpv.exe"):
            pot_pipe = LP.build_player_cmd("-", is_pipe=True, backend="potplayer")
            self.assertEqual(pot_pipe, [r"C:\Pot\PotPlayerMini64.exe", "/new", "-"])

            pot_seek = LP.build_player_cmd("http://127.0.0.1/a.mpd", allow_reuse=True, seek_sec=205, backend="potplayer")
            self.assertIn("/seek=00:03:25", pot_seek)
            self.assertNotIn("/new", pot_seek)

            mpv_pipe = LP.build_player_cmd("-", is_pipe=True, low_latency=True, title="TestLive", backend="mpv")
            self.assertEqual(mpv_pipe[0], r"C:\mpv\mpv.exe")
            self.assertIn("--hwdec=auto-safe", mpv_pipe)
            self.assertIn("--profile=low-latency", mpv_pipe)
            self.assertEqual(mpv_pipe[-1], "-")

            mpv_vod = LP.build_player_cmd("http://127.0.0.1/v.mp4", seek_sec=205, geometry="960x1040+0+0", backend="mpv")
            self.assertIn("--start=205.00", mpv_vod)
            self.assertIn("--geometry=960x1040+0+0", mpv_vod)

    def test_v340_chapters_extraction_and_cli_flags(self):
        import subprocess as _sp

        chs = LP.extract_chapters({
            "chapters": [
                {"title": "开场导览", "start_time": 0, "end_time": 205},
                {"title": "核心画质对比", "start_time": 205, "end_time": 540},
            ]
        })
        self.assertEqual(len(chs), 2)
        self.assertEqual(chs[0]["hms"], "00:00:00")
        self.assertEqual(chs[1]["hms"], "00:03:25")
        self.assertIn("核心画质对比", chs[1]["label"])

        proc = _sp.run(
            [sys.executable, "-X", "utf8", str(ROOT / "LivePot.pyw"), "--help"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        for flag in ("--player", "--seek", "--chapter", "--install-ffmpeg", "--self-update"):
            self.assertIn(flag, proc.stdout)

    def test_v340_annotated_screenshot_and_packaging_manifests(self):
        from PIL import Image
        import hud_bar as _hb

        with tempfile.TemporaryDirectory() as td:
            demo_img = Image.new("RGB", (640, 360), (20, 30, 48))
            res = _hb.capture_annotated_screenshot(
                td,
                caption_en="What a clutch play!",
                caption_zh="不可思议的残局翻盘！",
                title="VCT Finals",
                copy_clipboard=False,
                img_override=demo_img,
            )
            self.assertTrue(res["ok"])
            self.assertTrue(pathlib.Path(res["path"]).is_file())
            self.assertTrue(pathlib.Path(res["txt_path"]).is_file())
            txt_c = pathlib.Path(res["txt_path"]).read_text(encoding="utf-8-sig")
            self.assertIn("不可思议的残局翻盘", txt_c)
            self.assertIn("What a clutch play!", txt_c)

        for sp in ("packaging/scoop/livepot.json", "packaging/scoop/livepot-lite.json"):
            d = json.loads((ROOT / sp).read_text(encoding="utf-8"))
            self.assertEqual(d["version"], LP.VERSION)
            self.assertIn("autoupdate", d)
            self.assertIn("SHA256SUMS.txt", json.dumps(d))
        wy = (ROOT / "packaging/winget/LivePot.yaml").read_text(encoding="utf-8")
        self.assertIn(f"PackageVersion: {LP.VERSION}", wy)
        self.assertIn("PortableCommandAlias: livepot", wy)

    def test_v341_douyin_pcdn_detection_and_cdn_ranking(self):
        self.assertTrue(douyin._is_pcdn_host("https://24d57791.qtaeixd.com:18043/v.mp4"))
        self.assertTrue(douyin._is_pcdn_host("https://n98-v-ncdncold.douyinvod.com/v.mp4"))
        self.assertTrue(douyin._is_pcdn_host("https://abc.jspcdn.cn:20443/v.mp4"))
        self.assertFalse(douyin._is_pcdn_host("https://v26-web.douyinvod.com/v.mp4"))
        self.assertFalse(douyin._is_pcdn_host("https://v81-cold.douyinvod.com/v.mp4"))

        picked = douyin._pick_best_cdn_url([
            "https://n98-v-ncdncold.douyinvod.com/a.mp4",
            "https://www.douyin.com/aweme/v1/play/?video_id=1",
            "https://v26-web.douyinvod.com/fast.mp4",
        ])
        self.assertEqual(picked, "https://v26-web.douyinvod.com/fast.mp4")

    def test_v341_netproxy_midstream_eof_transparent_resume(self):
        import http.server as _hs
        import threading as _th
        import urllib.request as _ur

        full_blob = bytes(range(256)) * 200  # 51,200 字节
        hits = {"count": 0}

        class _FlakyCDN(_hs.BaseHTTPRequestHandler):
            def do_GET(self):
                hits["count"] += 1
                rng = self.headers.get("Range") or ""
                start = 0
                if rng.startswith("bytes="):
                    start = int(rng[6:].split("-", 1)[0])
                rem = full_blob[start:]
                # 首次故意只发前一半就断开，验证 netproxy 自动 Range 无感续传！
                send_now = rem[: len(rem) // 2] if hits["count"] == 1 else rem
                self.send_response(206 if rng else 200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(rem)))
                if rng:
                    self.send_header("Content-Range", f"bytes {start}-{len(full_blob)-1}/{len(full_blob)}")
                self.end_headers()
                self.wfile.write(send_now)
                self.wfile.flush()
            def log_message(self, *a): pass

        srv = _hs.ThreadingHTTPServer(("127.0.0.1", 0), _FlakyCDN)
        port = srv.server_address[1]
        _th.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            upstream = f"http://127.0.0.1:{port}/video.mp4"
            proxied = LP.netproxy._proxied(upstream, referer="https://www.douyin.com/")
            with LP.netproxy._NO_PROXY_OPENER.open(proxied, timeout=10) as r:
                got = r.read()
            self.assertEqual(got, full_blob)
            self.assertGreaterEqual(hits["count"], 2)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
