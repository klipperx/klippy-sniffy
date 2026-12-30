#!/usr/bin/env python3
"""klippy-sniffy: SDR waterfall + guided tour + local AI guide.

Finds the radio plugged into this machine (HackRF, RTL-SDR, Airspy, SDRplay;
see devices.py), sweeps it, and streams every completed sweep to any browser
that opens the page (Server-Sent Events).

    python3 server.py --port 8080 --model qwen3.5:9b
"""

import argparse
import hashlib
import json
import math
import os
import queue
import signal
import subprocess
import threading
import time
import traceback
import urllib.request
import zlib
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np

import ai
import decoders
import devices
import radio
from tour import Tour

HERE = os.path.dirname(os.path.abspath(__file__))
MAX_BINS = 4096  # columns sent to the browser; finer sweeps are max-pooled down
STARTED = time.monotonic()  # server start; /api/health reports uptime from here

# name: (start MHz, stop MHz, bin width Hz, button label)
PRESETS = {
    "full": (1, 6000, 1_000_000, "All 1–6000 MHz"),
    "fm": (87, 108, 20_000, "FM radio"),
    "airband": (118, 137, 12_500, "Airband"),
    "ham2m": (144, 146, 5_000, "2 m ham"),
    "dab": (174, 240, 25_000, "DAB radio"),
    "ism433": (430, 440, 10_000, "433 MHz gadgets"),
    "tv": (470, 694, 100_000, "Freeview TV"),
    "ism868": (863, 870, 10_000, "868 MHz gadgets"),
    "adsb": (1080, 1100, 50_000, "ADS-B planes"),
    "cell": (690, 2700, 1_000_000, "Mobile phones"),
    "fiveg": (3400, 3800, 1_000_000, "5G"),
    "wifi24": (2400, 2500, 100_000, "2.4 GHz"),
    "wifi5": (5150, 5900, 1_000_000, "5 GHz Wi-Fi"),
}


def sse(event, data):
    return ("event: %s\ndata: %s\n\n" % (event, json.dumps(data, separators=(",", ":")))).encode()


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def max_hold(row, idx, vals):
    """Fold vals into row, keeping the strongest reading per column (max-hold).

    Out-of-range indices are ignored; a NaN never overwrites a reading
    (fmax semantics). Returns True if anything was folded in.

    np.fmax.at looks like the slow option but isn't for this workload: the
    bin centres of a sweep line rise with frequency, so idx arrives sorted
    and near-contiguous, and .at beats the sort/reduceat alternatives 2-6x
    on numpy 1.26/2.2/2.6 (bench: tests/bench_sweep_fold.py). np.maximum.at
    is a touch faster but would poison a column on a stray NaN.
    """
    ok = (idx >= 0) & (idx < len(row))
    if ok.any():
        np.fmax.at(row, idx[ok], vals[ok])
        return True
    return False


class Sweeper:
    """Owns the sweep process (hackrf_sweep or soapy_sweep.py) and fans its sweeps out to subscribers."""

    def __init__(self, max_rows=15):
        self.max_rows = max_rows
        self._clients = set()
        self._clients_lock = threading.Lock()
        self._cfg_lock = threading.Lock()
        self.proc = None
        self.config = None
        self.gen = 0
        self.error = None
        self.rate = 0.0  # completed sweeps per second over the last second (/api/health)
        # Recent spectrum for the AI guide: a max-hold that fades by DECAY dB/s,
        # so bursts (key fobs, planes) stay visible for a while.
        self._data_lock = threading.Lock()
        self._live = None
        self._recent = None
        self._recent_gen = None
        self._recent_t = 0.0
        self.peaks = {"g": 0, "floor": None, "peaks": []}
        self.regions = list(ai.DEFAULT_REGIONS)  # which band plans label the signals
        self.paused = False  # True while a decoder owns the radio
        self.knowledge = None
        self.device = None   # the radio to sweep with (devices.scan_usb entry)

    DECAY = 1.5  # dB per second

    def _remember(self, gen, db, now):
        with self._data_lock:
            self._live = db.copy()
            if self._recent_gen != gen or self._recent is None:
                self._recent = db.copy()
            else:
                faded = self._recent - self.DECAY * (now - self._recent_t)
                self._recent = np.fmax(faded, db)
            self._recent_gen, self._recent_t = gen, now

    def update_peaks(self):
        """Find the standout signals in the recent spectrum and tell the browsers."""
        cfg = self.config
        with self._data_lock:
            if not cfg or self._recent is None or self._recent_gen != cfg["gen"]:
                return
            recent = self._recent.copy()
            live = self._live.copy() if self._live is not None else None
        floor, peaks = ai.find_peaks(cfg["start"], cfg["grid"], recent, self.regions, live_db=live)
        if self.knowledge:
            for p in peaks:
                p["decoded"] = self.knowledge.annotate(p["mhz"], p["width_khz"])
        self.peaks = {"g": cfg["gen"], "floor": floor, "peaks": peaks}
        self.broadcast("peaks", self.peaks)

    # ---- subscribers -------------------------------------------------------
    def subscribe(self):
        q = queue.Queue(maxsize=32)
        with self._clients_lock:
            self._clients.add(q)
        return q

    def unsubscribe(self, q):
        with self._clients_lock:
            self._clients.discard(q)

    def broadcast(self, event, data):
        msg = sse(event, data)
        with self._clients_lock:
            clients = list(self._clients)
        for q in clients:
            try:
                q.put_nowait(msg)
            except queue.Full:
                pass  # a slow browser just misses some rows

    # ---- radio -------------------------------------------------------------
    def configure(self, preset=None, **req):
        with self._cfg_lock:
            cur = dict(self.config or {"lna": 16, "vga": 20, "amp": False})
            if preset is not None:
                if preset not in PRESETS:
                    raise ValueError("unknown preset %r" % preset)
                s, e, b, _ = PRESETS[preset]
                cur.update(start=s, stop=e, bin=b)
            for k in ("start", "stop", "bin", "lna", "vga", "amp"):
                if req.get(k) is not None:
                    cur[k] = req[k]
            if "start" not in cur or "stop" not in cur:
                raise ValueError("need a preset or start/stop")

            start = int(math.floor(float(cur["start"])))
            stop = int(math.ceil(float(cur["stop"])))
            if not 1 <= start < stop <= 6000:
                raise ValueError("range must be inside 1–6000 MHz with start < stop")
            dev = self.device
            if dev:  # only what this radio can tune
                lo, hi = dev["min_mhz"], dev["max_mhz"]
                if stop <= lo or start >= hi:
                    raise ValueError("The %s tunes %s–%s MHz, so it can't show %d–%d MHz."
                                     % (dev["model"], lo, hi, start, stop))
                start, stop = max(start, lo), min(stop, hi)
            bin_hz = int(clamp(float(cur.get("bin", 100_000)), 2445, 5_000_000))
            lna = int(clamp(int(cur["lna"]) // 8 * 8, 0, 40))
            vga = int(clamp(int(cur["vga"]) // 2 * 2, 0, 62))
            amp = cur["amp"] not in (False, 0, "0", "false", None)

            span_hz = (stop - start) * 1e6
            grid = max(float(bin_hz), span_hz / MAX_BINS)
            nbins = int(math.ceil(span_hz / grid))

            self._stop_proc()
            self.gen += 1
            cfg = dict(start=start, stop=stop, bin=bin_hz, lna=lna, vga=vga, amp=amp,
                       grid=grid, nbins=nbins, gen=self.gen)
            self.config = cfg
            self.error = None
            if self.paused:  # a decoder owns the radio; remember the view for later
                return cfg
            if not dev:
                self.error = "No usable radio is plugged in. Plug one in and it will appear here."
                self.broadcast("config", cfg)
                self.broadcast("status", {"error": self.error})
                return cfg
            self.peaks = {"g": self.gen, "floor": None, "peaks": []}
            cmd = devices.sweep_cmd(dev, start, stop, bin_hz, {"lna": lna, "vga": vga, "amp": amp})
            try:
                self.proc = radio.spawn(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True, bufsize=1)
            except radio.TransmitRefused as e:
                self.error = "Radio locked: %s" % e
                print(self.error, flush=True)
                self.broadcast("config", cfg)
                self.broadcast("status", {"error": self.error})
                return cfg
            errtail = deque(maxlen=6)
            err_t = threading.Thread(target=self._drain_err, args=(self.proc, errtail), daemon=True)
            err_t.start()
            threading.Thread(target=self._read, args=(self.proc, cfg, errtail, err_t),
                             daemon=True).start()
        print("sweeping %d–%d MHz with the %s, bin %d Hz, LNA %d, VGA %d, amp %s"
              % (start, stop, dev["model"], bin_hz, lna, vga, amp), flush=True)
        self.broadcast("config", cfg)
        return cfg

    def set_device(self, dev):
        """Switch radios: restart the sweep on the new one (clamped to its range)."""
        with self._cfg_lock:
            self.device = dev
            self.gen += 1
            self._stop_proc()
            c = self.config
        if c and not self.paused:
            try:
                self.configure(start=c["start"], stop=c["stop"], bin=c["bin"], lna=c["lna"], vga=c["vga"], amp=c["amp"])
            except ValueError:  # the old view is outside this radio's range: show all it can do
                self.configure(start=1, stop=6000, bin=1_000_000)

    def pause(self):
        """Release the radio for a decoder."""
        with self._cfg_lock:
            self.paused = True
            self.gen += 1
            self._stop_proc()

    def resume(self):
        with self._cfg_lock:
            self.paused = False
            c = self.config
        if c:
            self.configure(start=c["start"], stop=c["stop"], bin=c["bin"], lna=c["lna"], vga=c["vga"], amp=c["amp"])

    def close(self):
        with self._cfg_lock:
            self.gen += 1
            self._stop_proc()

    def _stop_proc(self):
        self.rate = 0.0
        p, self.proc = self.proc, None
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
            time.sleep(0.5)  # let libusb let go of the device before reopening

    @staticmethod
    def _drain_err(proc, tail):
        for line in proc.stderr:
            line = line.strip()
            if line and "sweeps completed" not in line and not line.startswith("call "):
                tail.append(line)

    def _read(self, proc, cfg, errtail, err_t):
        gen, n, grid = cfg["gen"], cfg["nbins"], cfg["grid"]
        start_hz = cfg["start"] * 1_000_000
        row = np.full(n, np.nan, dtype=np.float32)
        have = False
        # Narrow spans finish hundreds of sweeps a second; average them in linear
        # power and send at most self.max_rows rows/s to the browsers.
        acc = np.zeros(n)
        cnt = np.zeros(n)
        sweeps, t_rate, rate = 0, time.monotonic(), 0.0
        t_emit = 0.0
        for line in proc.stdout:
            if gen != self.gen:
                return
            parts = line.split(",")
            if len(parts) < 7:
                continue
            try:
                hz_low = int(parts[2])
                bw = float(parts[4])
                vals = np.array(parts[6:], dtype=np.float32)
            except ValueError:
                continue
            if hz_low == start_hz and have:  # a new sweep begins: fold in the finished one
                ok_bins = ~np.isnan(row)
                acc[ok_bins] += 10.0 ** (row[ok_bins] / 10.0)
                cnt[ok_bins] += 1
                sweeps += 1
                row = np.full(n, np.nan, dtype=np.float32)
                have = False
                now = time.monotonic()
                if now - t_rate >= 1.0:
                    rate, sweeps, t_rate = sweeps / (now - t_rate), 0, now
                    self.rate = rate
                if now - t_emit >= 1.0 / self.max_rows:
                    t_emit = now
                    with np.errstate(divide="ignore", invalid="ignore"):
                        db = np.round(10.0 * np.log10(acc / cnt), 1)
                    self.broadcast("row", {"g": gen, "r": round(rate, 1),
                                           "v": [None if v != v else v for v in db.tolist()]})
                    self._remember(gen, db, now)
                    acc[:] = 0
                    cnt[:] = 0
            centers = hz_low + (np.arange(len(vals)) + 0.5) * bw
            idx = ((centers - start_hz) // grid).astype(np.int64)
            if max_hold(row, idx, vals):
                have = True
        if gen == self.gen:  # died on its own, not because we restarted it
            err_t.join(timeout=1)
            msg = "; ".join(errtail) or "the radio's sweep stopped (code %s)" % proc.poll()
            self.error = msg
            self.rate = 0.0
            print("sweep stopped:", msg, flush=True)
            self.broadcast("status", {"error": msg})


class Handler(BaseHTTPRequestHandler):
    sweeper = None
    tour = None
    decoders = None
    model = ai.MODEL
    ai_lock = threading.Lock()  # one answer at a time: the GPU is shared

    def log_message(self, *args):
        pass

    def send_response(self, code, *args, **kw):
        self._response_started = True  # once headers are out we can only log, not answer with JSON
        super().send_response(code, *args, **kw)

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length < 0 or length > 64_000:
            raise ValueError("invalid request size")
        req = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(req, dict):
            raise ValueError("expected a JSON object")
        return req

    # ---- GET ------------------------------------------------------------------
    def do_GET(self):
        """Route the request; anything unexpected becomes a JSON 500, not an HTML error page."""
        self._response_started = False
        try:
            self._route()
        except (BrokenPipeError, ConnectionResetError):
            pass  # the browser hung up mid-response
        except Exception as e:
            traceback.print_exc()
            if not self._response_started:
                try:
                    self._json(500, {"error": str(e)})
                except OSError:
                    pass

    def _route(self):
        path = self.path.split("?", 1)[0]
        sw = self.sweeper
        if path in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), "rb") as f:
                body = f.read()
            # The page changes when the exhibit is redeployed, so browsers must
            # revalidate; the ETag turns that into a cheap 304 when unchanged.
            etag = '"%s"' % hashlib.sha1(body).hexdigest()[:20]
            inm = self.headers.get("If-None-Match") or ""
            if inm.strip() == "*" or any(t.strip().removeprefix("W/") == etag for t in inm.split(",")):
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                return
            gzipped = "gzip" in (self.headers.get("Accept-Encoding") or "") and len(body) > 512
            if gzipped:
                co = zlib.compressobj(6, zlib.DEFLATED, zlib.MAX_WBITS | 16)  # gzip wrapper
                body = co.compress(body) + co.flush()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.send_header("ETag", etag)
            if gzipped:
                self.send_header("Content-Encoding", "gzip")
            self.end_headers()
            self.wfile.write(body)
        elif path.startswith("/static/"):
            self._static(path[len("/static/"):])
        elif path == "/api/config":
            self._json(200, {
                "config": sw.config,
                "error": sw.error,
                "regions": sw.regions,
                "region_names": {k: v[0] for k, v in ai.REGIONS.items()},
                "presets": {k: {"start": s, "stop": e, "bin": b, "label": l}
                            for k, (s, e, b, l) in PRESETS.items()},
            })
        elif path == "/api/health":  # one-shot snapshot for monitoring; no auth, like the rest
            dev = self.devices.current()
            self._json(200, {
                "uptime_s": round(time.monotonic() - STARTED, 1),
                "sweep_rate": sw.rate,
                "config": sw.config,
                "error": sw.error,
                "device_model": dev["model"] if dev else None,
                "decoder": self.decoders.state(),
                "ollama": ai.status(self.model),
            })
        elif path == "/api/devices":
            self._json(200, self.devices.state())
        elif path == "/api/ai/status":
            self._json(200, ai.status(self.model))
        elif path == "/api/context":  # what the AI guide is told; handy for debugging
            self._json(200, {"context": self._context()})
        elif path == "/events":
            self._events()
        elif path == "/stream/audio.mp3":
            self._stream_hub(self.decoders.audio)
        elif path == "/stream/tv.mp4":
            self._stream_mp4(self.decoders.video)
        elif path.startswith("/stream/dab/") and path.endswith(".mp3"):
            self._dab_proxy("mp3", path[len("/stream/dab/"):-4], "audio/mpeg", stream=True)
        elif path.startswith("/dab/slide/"):
            self._dab_proxy("slide", path[len("/dab/slide/"):], None, stream=False)
        else:
            self._json(404, {"error": "not found"})

    STATIC_TYPES = {".png": "image/png", ".svg": "image/svg+xml", ".ico": "image/x-icon", ".css": "text/css",
                    ".js": "text/javascript"}

    def _static(self, name):
        """Serve a file from ./static, by plain file name only (no sub-paths)."""
        ext = os.path.splitext(name)[1].lower()
        fpath = os.path.join(HERE, "static", name)
        if "/" in name or "\\" in name or name.startswith(".") or ext not in self.STATIC_TYPES \
                or not os.path.isfile(fpath):
            return self._json(404, {"error": "not found"})
        with open(fpath, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", self.STATIC_TYPES[ext])
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=3600")
        self.end_headers()
        self.wfile.write(body)

    def _stream_hub(self, hub):
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        q = hub.subscribe()
        try:
            while True:
                try:
                    self.wfile.write(q.get(timeout=20))
                except queue.Empty:
                    return  # decoder stopped
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            hub.unsubscribe(q)

    def _stream_mp4(self, hub):
        """Live fragmented MP4: the init segment, then whole fragments as they come."""
        q, init, gen = hub.subscribe()
        try:
            t_end = time.monotonic() + 20
            while init is None and time.monotonic() < t_end:  # video still starting
                time.sleep(0.5)
                init, gen = hub.init, hub.gen
            if init is None:
                return self._json(503, {"error": "no TV picture yet"})
            while not q.empty():  # drop fragments queued before we had the init segment
                q.get_nowait()
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(init)
            while hub.gen == gen:
                try:
                    frag = q.get(timeout=20)
                except queue.Empty:
                    return
                if frag is None:
                    return  # the video restarted (new channel); the browser reconnects
                self.wfile.write(frag)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            hub.unsubscribe(q)

    def _dab_proxy(self, kind, sid, ctype, stream):
        d = self.decoders.active
        if not d or d.kind != "dab":
            return self._json(404, {"error": "DAB decoder is not running"})
        try:
            url = d.proxy_url(kind, sid)
        except ValueError:
            return self._json(400, {"error": "bad station id"})
        try:
            up = urllib.request.urlopen(url, timeout=10)
        except (OSError, ValueError):
            return self._json(502, {"error": "no data from the DAB decoder yet"})
        with up:
            self.send_response(200)
            self.send_header("Content-Type", ctype or up.headers.get("Content-Type", "application/octet-stream"))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            try:
                while True:
                    b = up.read1(4096) if stream else up.read(4096)
                    if not b:
                        return
                    self.wfile.write(b)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def _events(self):
        sw = self.sweeper
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        q = sw.subscribe()
        try:
            self.wfile.write(sse("config", sw.config))
            self.wfile.write(sse("tour", self.tour.state()))
            self.wfile.write(sse("regions", {"regions": sw.regions}))
            self.wfile.write(sse("devices", self.devices.state()))
            self.wfile.write(sse("decode", self.decoders.state()))
            self.wfile.write(sse("peaks", sw.peaks))
            if sw.error:
                self.wfile.write(sse("status", {"error": sw.error}))
            self.wfile.flush()
            while True:
                try:
                    msg = q.get(timeout=15)
                except queue.Empty:
                    msg = b": ping\n\n"
                self.wfile.write(msg)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            sw.unsubscribe(q)

    # ---- POST -----------------------------------------------------------------
    def do_POST(self):
        self._response_started = False
        path = self.path.split("?", 1)[0]
        try:
            req = self._body()
            if path == "/api/config":
                self.decoders.stop()  # picking a band ends any decoding
                cfg = self.sweeper.configure(**{k: req.get(k) for k in
                                                ("preset", "start", "stop", "bin", "lna", "vga", "amp")})
                self.tour.user_retuned()
                self._json(200, {"config": cfg})
            elif path == "/api/device":
                dev = self.devices.select(str(req.get("id")))
                self._json(200, {"active": dev["id"]})
            elif path == "/api/regions":
                sw = self.sweeper
                sw.regions = ai.clean_regions(req.get("regions"))
                sw.broadcast("regions", {"regions": sw.regions})
                sw.update_peaks()
                self._json(200, {"regions": sw.regions})
            elif path == "/api/tour":
                self.decoders.stop()
                self.tour.control(str(req.get("action")))
                self._json(200, {"tour": self.tour.state()})
            elif path == "/api/decode":
                self._decode(req)
            elif path == "/api/ask":
                self._ask(req)
            else:
                self._json(404, {"error": "not found"})
        except (ValueError, TypeError, radio.TransmitRefused) as e:
            self._json(400, {"error": str(e)})
        except Exception as e:  # anything else: a JSON 500, not an HTML error page
            traceback.print_exc()
            if not self._response_started:
                try:
                    self._json(500, {"error": str(e)})
                except OSError:
                    pass

    def _decode(self, req):
        action = req.get("action")
        dec = self.decoders
        if action == "start":
            params = {}
            if req.get("kind") == "fm" and req.get("freq"):
                params["freq_mhz"] = float(req["freq"])
            if req.get("kind") == "tv" and req.get("channel"):
                params["channel"] = int(req["channel"])
            if req.get("kind") == "dab" and req.get("channel"):
                params["channel"] = str(req["channel"])
            region = (self.sweeper.regions or ["eu"])[0]
            state = dec.start(str(req.get("kind")), None, region, **params)
            self._json(200, {"decode": state})
        elif action == "stop":
            dec.stop()
            self._json(200, {"decode": {"kind": None}})
        elif action == "touch":
            dec.touch()
            self._json(200, {"ok": True})
        else:
            dec.action(req)
            self._json(200, {"decode": dec.state()})

    def _context(self):
        sw = self.sweeper
        self.sweeper.update_peaks()
        p = sw.peaks
        ctx = ai.build_context(sw.config, p["floor"], p["peaks"], self.tour.current_stop(), sw.regions)
        dev = self.devices.current()
        if dev:
            ctx = "Radio in use: %s, which tunes %s–%s MHz.\n" % (dev["model"], dev["min_mhz"], dev["max_mhz"]) + ctx
        else:
            ctx = "No radio is plugged in right now, so there is no live data.\n" + ctx
        if self.decoders.active:
            ctx = ("A decoder is running right now, so the spectrum display is paused and the visitor is "
                   "looking at decoded data instead.\n" + self.decoders.summary() +
                   "\n\nLast spectrum view before decoding:\n" + ctx)
        known = self.decoders.knowledge.summary()
        if known:
            ctx += "\n\nDecoded earlier at this exhibit:\n" + known
        return ctx

    def _ask(self, req):
        question = str(req.get("question") or "").strip()
        if not 1 <= len(question) <= 500:
            raise ValueError("question must be 1–500 characters")
        history = []
        for m in (req.get("history") or [])[-6:]:
            if isinstance(m, dict) and m.get("role") in ("user", "assistant"):
                history.append({"role": m["role"], "content": str(m.get("content", ""))[:2000]})
        self.tour.user_asked()  # keep this view on screen while they read the answer

        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        def say(text):
            self.wfile.write(text.encode())
            self.wfile.flush()

        try:
            if not self.ai_lock.acquire(timeout=90):
                return say("The guide is busy answering someone else. Try again in a moment.")
            try:
                dev = self.devices.current()
                messages = [{"role": "system", "content": ai.system_prompt(
                    ai.LOCATION, self.sweeper.regions, self._context(), radio=dev["model"] if dev else "software-defined")}]
                messages += history + [{"role": "user", "content": question}]
                for piece in ai.chat_stream(messages, model=self.model):
                    say(piece)
            finally:
                self.ai_lock.release()
        except (BrokenPipeError, ConnectionResetError):
            pass  # visitor walked away mid-answer
        except Exception as e:
            print("ai error:", e, flush=True)
            try:
                say("\n(The AI guide isn't available right now: %s)" % ai.status(self.model).get("reason", e))
            except OSError:
                pass


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--lna", type=int, default=16, help="LNA (IF) gain 0–40 dB, steps of 8")
    ap.add_argument("--vga", type=int, default=20, help="VGA (baseband) gain 0–62 dB, steps of 2")
    ap.add_argument("--rows-per-sec", type=float, default=15,
                    help="max waterfall rows sent per second (sweeps in between are averaged)")
    ap.add_argument("--model", default=ai.MODEL, help="Ollama model for the AI guide")
    ap.add_argument("--no-auto-decode", action="store_true",
                    help="don't decode automatically at tour stops")
    ap.add_argument("--decode-idle", type=int, default=300,
                    help="seconds without interaction before a decoder stops and the tour resumes")
    ap.add_argument("--idle-resume", type=int, default=120,
                    help="seconds after a visitor retunes before the tour carries on")
    ap.add_argument("--state-dir", default=os.path.dirname(HERE),
                    help="directory for klippy-settings.json and klippy-knowledge.json")
    args = ap.parse_args()

    sw = Sweeper(max_rows=args.rows_per_sec)
    tour = Tour(sw, gains={"lna": args.lna, "vga": args.vga, "amp": False}, idle_resume=args.idle_resume)
    know = decoders.Knowledge(os.path.join(args.state_dir, "klippy-knowledge.json"))
    sw.knowledge = know
    dec = decoders.Decoders(sw, tour, know, idle_stop=args.decode_idle)
    tour.decoders = dec
    tour.auto_decode = not args.no_auto_decode

    def radio_changed(dev):
        dec.stop(resume_sweep=False)
        sw.set_device(dev)
        tour.radio_changed()
    devs = devices.DeviceManager(os.path.join(args.state_dir, "klippy-settings.json"),
                                 on_change=radio_changed, broadcast=sw.broadcast)
    dec.devices = devs
    devs.refresh()  # pick a radio before the tour starts
    threading.Thread(target=devs.run, daemon=True).start()
    Handler.sweeper, Handler.tour, Handler.decoders, Handler.model = sw, tour, dec, args.model
    Handler.devices = devs
    ok, msg = radio.check_rx_only_lib()
    print(("transmit lockout OK: " if ok else "TRANSMIT LOCKOUT MISSING, radio disabled: ") + msg, flush=True)
    threading.Thread(target=tour.run, daemon=True).start()
    threading.Thread(target=ai.warm_up, args=(args.model,), daemon=True).start()

    def peaks_loop():
        while True:
            time.sleep(2)
            try:
                sw.update_peaks()
            except Exception as e:
                print("peaks:", e, flush=True)
    threading.Thread(target=peaks_loop, daemon=True).start()

    srv = ThreadingHTTPServer((args.bind, args.port), Handler)
    srv.daemon_threads = True
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=srv.shutdown).start())
    print("klippy-sniffy at http://%s:%d/ (AI model %s)" % (args.bind, args.port, args.model), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        dec.stop(resume_sweep=False)
        sw.close()


if __name__ == "__main__":
    main()
