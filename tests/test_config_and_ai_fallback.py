"""Config loading, model fallback, reply cache, and peak history."""

import json
import os
import sys
import tempfile
import unittest
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "klippy-sniffy"))

import ai
import config
import server


class TestConfig(unittest.TestCase):
    def test_defaults_are_localhost(self):
        cfg = config.load_config(environ={})
        self.assertEqual(cfg["host"], "127.0.0.1")
        self.assertTrue(cfg["ai_enabled"])

    def test_file_then_env_then_cli(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"port": 9000, "location": "Paris"}, f)
            path = f.name
        try:
            cfg = config.load_config(path, environ={"KLIPPY_PORT": "9001"})
            self.assertEqual(cfg["port"], 9001)
            self.assertEqual(cfg["location"], "Paris")
            cfg = config.apply_cli(cfg, port=None, location="Lyon")
            self.assertEqual((cfg["port"], cfg["location"]), (9001, "Lyon"))
            cfg = config.apply_cli(cfg, port=9002)
            self.assertEqual(cfg["port"], 9002)
        finally:
            os.unlink(path)

    def test_unknown_key_and_bad_bool_rejected(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"nope": 1}, f)
            path = f.name
        try:
            with self.assertRaises(ValueError):
                config.load_config(path, environ={})
        finally:
            os.unlink(path)
        with self.assertRaises(ValueError):
            config.load_config(environ={"KLIPPY_AI_ENABLED": "maybe"})

    def test_is_loopback(self):
        self.assertTrue(all(config.is_loopback(h) for h in ("127.0.0.1", "::1", "localhost")))
        self.assertFalse(config.is_loopback("0.0.0.0"))


class TestFallback(unittest.TestCase):
    def test_fallback_before_any_piece(self):
        calls = []

        def fake(messages, model, url):
            calls.append(model)
            if model == "primary":
                raise urllib.error.URLError("down")
            yield "ok"

        out = list(ai.chat_stream_with_fallback([], model="primary", fallback_model="fb",
                                                _stream=fake))
        self.assertEqual(out, ["ok"])
        self.assertEqual(calls, ["primary", "fb"])

    def test_no_fallback_after_first_piece(self):
        def fake(messages, model, url):
            yield "part"
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            list(ai.chat_stream_with_fallback([], model="primary", fallback_model="fb",
                                              _stream=fake))

    def test_cache_replays_and_stores_once(self):
        calls = []

        def fake(messages, model, url):
            calls.append(model)
            yield "hello"

        cache = ai.ReplyCache(ttl=60)
        msgs = [{"role": "user", "content": "hi"}]
        self.assertEqual(list(ai.chat_stream_cached(msgs, model="m", cache=cache, _stream=fake)),
                         ["hello"])
        self.assertEqual(list(ai.chat_stream_cached(msgs, model="m", cache=cache, _stream=fake)),
                         ["hello"])
        self.assertEqual(calls, ["m"])  # second call served from cache


class TestPeakHistory(unittest.TestCase):
    def test_snapshot_newest_first_and_clamped(self):
        sw = server.Sweeper(peak_history=3)
        for i in range(5):
            sw.peak_history.append({"g": i, "floor": -90.0, "peaks": []})
        self.assertEqual([s["g"] for s in sw.peak_history_snapshot(2)], [4, 3])
        self.assertEqual([s["g"] for s in sw.peak_history_snapshot(99)], [4, 3, 2])
        self.assertEqual([s["g"] for s in sw.peak_history_snapshot("bad")], [4, 3, 2])


if __name__ == "__main__":
    unittest.main()
