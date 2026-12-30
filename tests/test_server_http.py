import http.client
import json
import os
import sys
import threading
import unittest
import zlib
from http.server import ThreadingHTTPServer

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "klippy-sniffy")
sys.path.insert(0, SRC)

try:
    import numpy as np  # noqa: F401  (server.py needs numpy at import time)
    HAS_NUMPY = True
except ImportError:
    HAS_NUMPY = False


class StubSweeper:
    config = {"start": 87, "stop": 108, "bin": 20000, "gen": 1}
    error = None
    rate = 12.5
    regions = ["eu"]
    peaks = {"g": 1, "floor": None, "peaks": []}

    def configure(self, **kw):
        if kw.get("preset") == "boom":
            raise RuntimeError("sweep exploded")
        raise ValueError("unknown preset %r" % kw.get("preset"))


class StubDecoders:
    def state(self):
        return {"kind": None}

    def stop(self):
        pass


class StubDevices:
    active = None

    def current(self):
        return self.active


@unittest.skipUnless(HAS_NUMPY, "numpy not installed")
class IndexCacheTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import server
        cls.server = server
        server.Handler.sweeper = StubSweeper()
        server.Handler.decoders = StubDecoders()
        server.Handler.devices = StubDevices()
        server.Handler.model = "test-model"
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.port = cls.httpd.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def get(self, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", path, headers=headers or {})
        r = conn.getresponse()
        body = r.read()
        conn.close()
        return r, body

    def test_etag_and_304(self):
        r, body = self.get("/")
        self.assertEqual(r.status, 200)
        etag = r.getheader("ETag")
        self.assertTrue(etag and etag.startswith('"') and etag.endswith('"'))
        self.assertEqual(r.getheader("Cache-Control"), "no-cache")
        with open(os.path.join(SRC, "index.html"), "rb") as f:
            self.assertEqual(body, f.read())

        # the browser's copy is current -> 304, no body
        r, body = self.get("/", {"If-None-Match": etag})
        self.assertEqual(r.status, 304)
        self.assertEqual(body, b"")
        self.assertEqual(r.getheader("ETag"), etag)

        # weak etags from proxies must match too
        r, _ = self.get("/", {"If-None-Match": 'W/' + etag})
        self.assertEqual(r.status, 304)

        # a stale etag gets the full page
        r, body = self.get("/", {"If-None-Match": '"stale"'})
        self.assertEqual(r.status, 200)
        self.assertTrue(body)

    def test_gzip_when_accepted(self):
        r, body = self.get("/", {"Accept-Encoding": "gzip"})
        self.assertEqual(r.status, 200)
        self.assertEqual(r.getheader("Content-Encoding"), "gzip")
        plain = zlib.decompress(body, 16 + zlib.MAX_WBITS)  # gzip wrapper
        with open(os.path.join(SRC, "index.html"), "rb") as f:
            self.assertEqual(plain, f.read())

        # no Accept-Encoding -> plain body
        r, body = self.get("/")
        self.assertIsNone(r.getheader("Content-Encoding"))
        with open(os.path.join(SRC, "index.html"), "rb") as f:
            self.assertEqual(body, f.read())


if __name__ == "__main__":
    unittest.main()