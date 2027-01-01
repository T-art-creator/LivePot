"""Regressions for bounded live latency, independent inference and volume repair."""
import json
from pathlib import Path
import queue
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

import numpy as np
import asr_engine as asr
from livepot import audio, config


class RealtimeImprovements(unittest.TestCase):
    def controller(self, **kw):
        return asr.CaptionController("test.wav", cfg={"translator": "none"}, **kw)

    def test_continuous_commentary_is_cut_with_boundary_preroll(self):
        segmenter = asr.Segmenter(max_sec=5)
        pcm = np.full(16000 * 11, 8000, np.int16).tobytes()
        segments = segmenter.feed(pcm)
        self.assertEqual(len(segments), 2)
        self.assertAlmostEqual(segments[0][2], 5)
        self.assertTrue(np.array_equal(segments[0][0][-3200:], segments[1][0][:3200]))

    def test_live_queue_never_waits_and_discards_oldest(self):
        controller = self.controller()
        start = time.monotonic()
        for i in range(20):
            controller._enqueue(controller._seg_queue, i)
        self.assertLess(time.monotonic() - start, 0.1)
        self.assertEqual(list(controller._seg_queue.queue), [17, 18, 19])
        self.assertEqual(controller.stats()["dropped_stale"], 17)

    def test_vod_backpressure_preserves_every_sentence(self):
        controller = self.controller(realtime=True)
        for i in range(3):
            controller._seg_queue.put(i)
        thread = threading.Thread(target=controller._enqueue, args=(controller._seg_queue, 3))
        thread.start()
        time.sleep(0.15)
        self.assertTrue(thread.is_alive())
        self.assertEqual(controller._seg_queue.get_nowait(), 0)
        thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(list(controller._seg_queue.queue), [1, 2, 3])
        self.assertEqual(controller.stats()["dropped_stale"], 0)

    def test_stale_policy_applies_to_live_only(self):
        old = time.monotonic() - 20
        self.assertTrue(self.controller()._too_old(old))
        self.assertFalse(self.controller(realtime=True)._too_old(old))

    def test_slow_translation_does_not_block_recognition_and_eof_drains(self):
        gate, translation_started = threading.Event(), threading.Event()
        calls, captions = [], []
        def translate(text):
            translation_started.set()
            gate.wait(2)
            return "中文" + text
        controller = asr.CaptionController("test", translator_override=translate,
            on_caption=lambda text, zh, meta: captions.append((text, zh)), realtime=True)
        controller.transcriber = SimpleNamespace(
            model_name="fake", device_used="cpu", source_lang="en",
            ensure_loaded=lambda: None,
            transcribe=lambda arr: (calls.append(int(arr[0])) or str(int(arr[0])), 0.01))
        now = time.monotonic()
        controller._enqueue_segments([(np.array([1]), now, 1), (np.array([2]), now, 1)])
        controller._reader_done.set()
        worker = threading.Thread(target=controller._worker_loop)
        translator = threading.Thread(target=controller._translation_loop)
        try:
            translator.start(); worker.start()
            self.assertTrue(translation_started.wait(1))
            self.assertTrue(controller._asr_done.wait(1))
            self.assertEqual(calls, [1, 2])
            self.assertEqual(captions, [])
        finally:
            gate.set(); worker.join(2); translator.join(2)
            controller.stop()
        self.assertEqual([x[0] for x in captions], ["1", "2"])

    def test_argos_uses_tokenizer_decode_and_allows_natural_repetition(self):
        engine = asr._DirectArgosEngine.__new__(asr._DirectArgosEngine)
        engine._sp = mock.Mock()
        engine._sp.encode.return_value = ["input"]
        engine._sp.decode.return_value = "不，不，不要冲。"
        engine._ct2 = mock.Mock()
        engine._ct2.translate_batch.return_value = [SimpleNamespace(hypotheses=[["tokens"]])]
        self.assertEqual(engine.translate("No, no, do not rush."), "不，不，不要冲。")
        kwargs = engine._ct2.translate_batch.call_args.kwargs
        self.assertNotIn("repetition_penalty", kwargs)
        self.assertNotIn("no_repeat_ngram_size", kwargs)

    def test_sentence_cache_for_context_free_backend(self):
        translate = mock.Mock(return_value="保持这个角度。")
        translator = asr.Translator(custom_fn=translate)
        self.assertEqual(translator.translate("Hold this angle.")[0], "保持这个角度。")
        self.assertEqual(translator.translate("Hold this angle.")[1], 0)
        translate.assert_called_once()

    def test_gaming_glossary_does_not_corrupt_general_meanings(self):
        general = asr.Translator(cfg={"glossary_domain": "general"})
        gaming = asr.Translator(cfg={"glossary_domain": "gaming"})
        self.assertEqual(general._post_glossary("The car has a clutch.", "这辆车有一个离合器。"), "这辆车有一个离合器。")
        self.assertIn("残局", gaming._post_glossary("Win this clutch.", "赢下这个离合器。"))
        fixed = gaming._post_glossary("They have twenty seconds left to plant the spike.", "他们只剩下20秒时间来种下这个钉子")
        self.assertIn("安放爆能器", fixed)
        self.assertNotIn("钉子", fixed)

    def test_llm_receives_bounded_context_but_cache_cannot_override_context(self):
        translator = asr.Translator(cfg={"context_sentences": 2})
        translator._initialized = True
        translator.backend = "ollama"
        translator._call_ollama = mock.Mock(return_value="他在这里。")
        for text in ("Alice is here.", "Bob is there.", "He is here."):
            translator.translate(text)
        prompt = translator._system_prompt_for("He won.")
        self.assertNotIn("Alice is here.", prompt)
        self.assertIn("Bob is there.", prompt)
        self.assertIn("ONLY the next user message", prompt)
        translator.translate("He is here.")
        self.assertEqual(translator._call_ollama.call_count, 4)

    def test_http_failure_makes_one_bounded_attempt(self):
        translator = asr.Translator(cfg={"api_base": "https://example.test/v1",
            "api_key": "test", "translation_timeout_sec": 3})
        opener = mock.Mock()
        opener.open.side_effect = TimeoutError()
        with mock.patch.object(translator, "_opener_for", return_value=opener):
            self.assertEqual(translator._call_http("Hello"), "")
        self.assertEqual(opener.open.call_count, 1)
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 3)

    def test_audio_ini_repair_preserves_history_and_creates_exact_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            ini = Path(directory) / "PotPlayerMini64.ini"
            original = "[Settings]\r\nAudioFreeVerb=1\r\nAudioNormalizeVideo=1\r\n[RememberFiles]\r\nvideo.mp4=1234\r\n"
            raw = original.encode("utf-16")
            ini.write_bytes(raw)
            with mock.patch.object(config.potplayer_tuner, "inspect_potplayer",
                    return_value={"ini_path": str(ini), "potplayer_running": False}), \
                 mock.patch.object(audio, "repair_runtime_volume", return_value=[]):
                result = audio.repair_player_audio("player.exe", directory)
            self.assertEqual(Path(result["backup"]).read_bytes(), raw)
            after = ini.read_bytes().decode("utf-16")
            self.assertIn("AudioFreeVerb=0", after)
            self.assertIn("AudioNormalizeVideo=0", after)
            self.assertIn("video.mp4=1234", after)

    def test_audio_does_not_overwrite_running_players_ini(self):
        with mock.patch.object(config.potplayer_tuner, "inspect_potplayer",
                return_value={"ini_path": "never-write.ini", "potplayer_running": True}), \
             mock.patch.object(audio, "repair_runtime_volume", return_value=[]):
            result = audio.repair_player_audio("player.exe", ".")
        self.assertTrue(result["restart_required"])
        self.assertEqual(result["changes"], [])


if __name__ == "__main__":
    unittest.main()
