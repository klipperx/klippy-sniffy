"""Data extraction: turn signals back into what they carry.

One radio, so one decoder at a time. While a decoder runs, the spectrum sweep
and the guided tour pause; when nobody has touched the screen for a while the
decoder stops and the tour carries on.

  fm      FM broadcast: demodulated here in numpy, audio as MP3 via ffmpeg,
          station name and text via redsea (RDS)
  dab     DAB digital radio via welle-cli: station list, audio, text, slides
  adsb    aircraft via readsb: positions, flight numbers, altitude, speed
  sensors 433/868 MHz gadgets via rtl_433, with device IDs hidden
  tv      Freeview DVB-T via our GNU Radio receiver (dvbt_rx.py), video as fragmented MP4
"""

import hashlib
import io
import json
import os
import queue
import random
import shutil
import struct
import subprocess
import threading
import time
import urllib.request
from collections import deque

import numpy as np

import devices
import radio

try:
    from scipy.signal import firwin, lfilter, oaconvolve
except ImportError:  # the FM decoder needs scipy; the others don't
    firwin = None

RUN_DIR = os.environ.get("XDG_RUNTIME_DIR", "/tmp")
LOCAL_BIN = os.path.expanduser("~/.local/bin")


def which(name):
    return shutil.which(name) or shutil.which(name, path=LOCAL_BIN)


def _start_err_tail(proc, maxlen=6):
    tail = deque(maxlen=maxlen)

    def drain():
        if not proc.stderr:
            return
        for line in io.TextIOWrapper(proc.stderr, encoding="utf-8", errors="replace"):
            s = line.strip()
            if s:
                tail.append(s)

    t = threading.Thread(target=drain, daemon=True)
    t.start()
    return tail, t


def _err_msg(tail, t, default):
    t.join(timeout=0.5)
    return "; ".join(tail) or default


# ---------------------------------------------------------------------------
# Shared plumbing
# ---------------------------------------------------------------------------

class StreamHub:
    """Fan a byte stream (e.g. MP3 audio) out to any number of HTTP listeners."""

    def __init__(self):
        self._subs = set()
        self._lock = threading.Lock()

    def subscribe(self):
        q = queue.Queue(maxsize=200)
        with self._lock:
            self._subs.add(q)
        return q

    def unsubscribe(self, q):
        with self._lock:
            self._subs.discard(q)

    def publish(self, data):
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(data)
            except queue.Full:
                pass


def quick_sweep(dev, start_mhz, stop_mhz, bin_hz, gains, seconds=2.5):
    """Sweep briefly with radio dev; return (freqs_mhz, power_db) averaged over the sweeps seen.
    Runs for `seconds`, or until one whole sweep is in for slow radios (at most 30 s)."""
    cmd = devices.sweep_cmd(dev, start_mhz, stop_mhz, bin_hz, gains)
    p = radio.spawn(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
    acc = {}
    t0 = time.monotonic()
    top = 0
    try:
        for line in p.stdout:
            parts = line.split(",")
            if len(parts) < 7:
                continue
            try:
                lo, hi, bw = int(parts[2]), int(parts[3]), float(parts[4])
                vals = [float(v) for v in parts[6:]]
            except ValueError:
                continue
            top = max(top, hi)
            for k, v in enumerate(vals):
                f = round((lo + (k + 0.5) * bw) / 1e3)  # kHz key
                acc.setdefault(f, []).append(10 ** (v / 10))
            took = time.monotonic() - t0
            if (took > seconds and top >= stop_mhz * 1e6) or took > 30:
                break
    finally:
        p.terminate()
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            p.kill()
        time.sleep(0.5)
    keys = sorted(k for k in acc if start_mhz * 1e3 <= k <= stop_mhz * 1e3)
    freqs = np.array(keys, dtype=np.float64) / 1e3
    power = np.array([10 * np.log10(np.mean(acc[k])) for k in keys])
    return freqs, power


class Decoder:
    kind = "?"
    title = "?"

    def __init__(self, hub, gains, region, knowledge=None):
        self.knowledge = knowledge
        self.hub = hub            # hub(event, data): broadcast to browsers
        self.gains = gains
        self.region = region      # "eu" or "us": affects FM de-emphasis etc.
        self.procs = []
        self.running = False
        self.error = None
        self.status = "starting"
        self.auto = False       # started by the tour, not a visitor
        self.dev = None         # the radio (devices.scan_usb entry); set before start()
        self.pick = ""          # how the target was chosen, for the UI

    def sweep(self, start_mhz, stop_mhz, bin_hz, seconds=3):
        return quick_sweep(self.dev, start_mhz, stop_mhz, bin_hz, self.gains, seconds=seconds)

    def start(self):
        self.running = True
        threading.Thread(target=self._run_safe, daemon=True).start()

    def _run_safe(self):
        try:
            self.run()
        except Exception as e:  # report, don't crash the server
            if not self.running:
                return  # stopped on purpose; whatever broke on the way out doesn't matter
            self.error = str(e)
            print("%s decoder: %s" % (self.kind, e), flush=True)
            self.push()

    def run(self):
        raise NotImplementedError

    def stop(self):
        self.running = False
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
        for p in self.procs:
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()
        self.procs = []
        time.sleep(0.5)  # let libusb release the HackRF

    def action(self, req):
        raise ValueError("this decoder has no actions")

    def state(self):
        return {"kind": self.kind, "title": self.title, "status": self.status, "error": self.error,
                "auto": self.auto, "pick": self.pick}

    def push(self):
        self.hub("decode", self.state())

    def summary(self):
        """Plain-text description of the decoded data, for the AI guide."""
        return ""


# ---------------------------------------------------------------------------
# FM broadcast radio
# ---------------------------------------------------------------------------

class FirDecimator:
    """Stateful FIR low-pass + decimate by M, using overlap-save so chunk edges are seamless."""

    def __init__(self, taps, m):
        self.taps = taps
        self.m = m
        self.tail = None
        self.phase = 0

    def __call__(self, x):
        if self.tail is None:
            self.tail = np.zeros(len(self.taps) - 1, dtype=x.dtype)
        buf = np.concatenate([self.tail, x])
        y = oaconvolve(buf, self.taps, mode="valid")
        self.tail = buf[-(len(self.taps) - 1):]
        out = y[self.phase::self.m]
        self.phase = (self.phase - len(y)) % self.m
        return out


class FMDecoder(Decoder):
    kind, title = "fm", "FM radio"
    OFFSET = 250_000      # tune this far above the station to dodge the radio's DC spike

    def __init__(self, hub, gains, region, audio, freq_mhz=None, knowledge=None, pick="", pick_random=False):
        super().__init__(hub, gains, region, knowledge)
        self.pick = pick
        self.pick_random = pick_random
        self.audio = audio
        self.freq = freq_mhz
        self.stations = []
        self.rds = {}
        self.level = None
        self._restart = threading.Event()

    def state(self):
        s = super().state()
        s.update(freq=self.freq, stations=self.stations, rds=self.rds, level=self.level,
                 audio="stream/audio.mp3")
        return s

    def summary(self):
        if not self.freq:
            return "FM decoder: scanning for stations."
        r = self.rds
        bits = ["FM decoder tuned to %.1f MHz, playing audio." % self.freq]
        if r.get("ps"):
            bits.append("RDS station name: %s." % r["ps"])
        if r.get("radiotext"):
            bits.append("RDS text: %s." % r["radiotext"])
        if r.get("prog_type"):
            bits.append("Programme type: %s." % r["prog_type"])
        if self.stations:
            bits.append("Stations found in the scan: %s MHz." % ", ".join("%.1f" % s["mhz"] for s in self.stations))
        return " ".join(bits)

    def action(self, req):
        if req.get("action") == "tune":
            f = float(req.get("freq"))
            if not 87 <= f <= 108.5:
                raise ValueError("FM stations are between 87.5 and 108 MHz")
            self.freq = round(f, 2)
            self.rds = {}
            self._restart.set()
            self.push()
        else:
            raise ValueError("unknown FM action")

    def scan(self):
        self.status = "scanning for stations…"
        self.push()
        freqs, power = self.sweep(87, 108, 20_000)
        sel = (freqs >= 87.5) & (freqs <= 108)
        freqs, power = freqs[sel], power[sel]
        floor = float(np.percentile(power, 20))  # the band is crowded: the median is often a station

        def level(f):  # strongest bin within 20 kHz of f
            near = np.abs(freqs - f) <= 0.02
            return float(power[near].max()) if near.any() else -200.0

        found = []
        for i in np.argsort(-power):
            if power[i] < floor + 8 or len(found) >= 40:
                break
            f = round(float(freqs[i]), 1)
            if any(abs(f - s["mhz"]) < 0.25 for s in found):
                continue
            # A real FM station is ~200 kHz wide; the HackRF's own spurs (at every
            # 10 MHz, e.g. 100.0) are a single narrow spike. Require shoulders.
            if min(level(f - 0.06), level(f + 0.06)) < floor + 4:
                continue
            found.append({"mhz": f, "db": round(float(power[i]), 1)})
        found.sort(key=lambda s: s["mhz"])
        if self.knowledge:
            for st in found:
                known = self.knowledge.data["fm"].get("%.1f" % st["mhz"])
                if known:
                    st["ps"] = known["ps"]
        self.stations = found
        if not self.freq and found:
            clean = [s for s in found if abs(s["mhz"] / 10 - round(s["mhz"] / 10)) > 0.005] or found
            if self.pick_random:
                self.freq = random.choice(clean)["mhz"]
                self.pick = "picked at random from %d stations found" % len(found)
            else:
                self.freq = max(clean, key=lambda s: s["db"])["mhz"]

    def run(self):
        if firwin is None:
            raise RuntimeError("python3-scipy is not installed")
        if not which("ffmpeg"):
            raise RuntimeError("ffmpeg is not installed")
        if not self.freq:
            self.scan()
        if not self.freq:
            raise RuntimeError("No FM stations found. The antenna may need to be longer or nearer a window.")
        while self.running and self.freq:
            self._restart.clear()
            self._play()

    def _play(self):
        lo = int(round(self.freq * 1e6)) + self.OFFSET
        # The radio's rate decides the steps: rate -> ~240 kHz (MPX, holds RDS) -> ~48 kHz audio.
        rate = devices.PROFILES[self.dev["family"]]["fm_rate"]
        m1 = max(1, round(rate / 240e3))
        mpx_rate = rate / m1
        m2 = max(1, round(mpx_rate / 48e3))
        aud_rate = int(round(mpx_rate / m2))
        chunk = m1 * m2 * max(1, int(rate * 0.05) // (m1 * m2))  # ~50 ms, whole output samples
        src = radio.spawn(devices.iq_cmd(self.dev, lo, rate, self.gains),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        src_err = _start_err_tail(src)
        enc = subprocess.Popen(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "s16le", "-ar", str(aud_rate),
                                "-ac", "1", "-i", "-", "-f", "mp3", "-b:a", "128k", "-flush_packets", "1", "-"],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        enc_err = _start_err_tail(enc)
        procs = [src, enc]
        rds = None
        redsea = which("redsea")
        if redsea:
            # binary stdin (raw samples in), text stdout (JSON lines out)
            rds = subprocess.Popen([redsea, "-r", str(int(round(mpx_rate)))], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            procs.append(rds)
            threading.Thread(target=self._rds_reader, args=(rds,), daemon=True).start()
        self.procs = procs
        threading.Thread(target=self._mp3_pump, args=(enc,), daemon=True).start()
        self.status = "playing %.1f MHz%s" % (self.freq, "" if redsea else " (RDS decoder not installed)")
        self.push()

        rds_q = queue.Queue(maxsize=50)
        if rds:
            def rds_writer():
                while True:
                    b = rds_q.get()
                    if b is None:
                        return
                    try:
                        rds.stdin.write(b)
                        rds.stdin.flush()
                    except (BrokenPipeError, ValueError, OSError):
                        return
            threading.Thread(target=rds_writer, daemon=True).start()

        chan = FirDecimator(firwin(129, 110e3, fs=rate).astype(np.float32), m1)      # e.g. 2.4 MHz -> 240 kHz
        aud = FirDecimator(firwin(101, 15e3, fs=mpx_rate).astype(np.float32), m2)   # e.g. 240 kHz -> 48 kHz
        tau = 75e-6 if self.region == "us" else 50e-6
        a = np.exp(-1 / (aud_rate * tau))
        de_zi = np.zeros(1)
        w = 2 * np.pi * self.OFFSET / rate
        n = np.arange(chunk)
        phase = 0.0
        prev = np.complex64(0)
        last_level = 0.0
        try:
            while self.running and not self._restart.is_set():
                raw = src.stdout.read(chunk * 2)
                if len(raw) < chunk * 2:
                    if not self.running or self._restart.is_set():
                        break
                    raise RuntimeError(_err_msg(*src_err, "the radio stopped streaming"))
                x = np.frombuffer(raw, dtype=np.int8).astype(np.float32).view(np.complex64) / 128
                x = x * np.exp(1j * (phase + w * n)).astype(np.complex64)
                phase = (phase + w * chunk) % (2 * np.pi)
                bb = chan(x)                                         # 240 kHz complex baseband
                mpx = np.angle(bb * np.conj(np.concatenate([[prev], bb[:-1]])))
                prev = bb[-1]
                audio = aud(mpx.astype(np.float32))                  # 48 kHz
                audio, de_zi = lfilter([1 - a], [1, -a], audio, zi=de_zi)
                pcm = np.clip(audio / 1.96 * 0.9, -1, 1)
                try:
                    enc.stdin.write((pcm * 32767).astype("<i2").tobytes())
                except (BrokenPipeError, OSError):
                    raise RuntimeError(_err_msg(*enc_err, "the audio encoder stopped"))
                if rds:
                    try:
                        rds_q.put_nowait((np.clip(mpx / np.pi, -1, 1) * 32767).astype("<i2").tobytes())
                    except queue.Full:
                        pass
                now = time.monotonic()
                if now - last_level > 1:
                    last_level = now
                    self.level = round(float(10 * np.log10(np.mean(np.abs(bb) ** 2) + 1e-12)), 1)
                    self.hub("decode_level", {"level": self.level})
        finally:
            if rds:  # never block here: the writer may already be gone
                while True:
                    try:
                        rds_q.get_nowait()
                    except queue.Empty:
                        break
                rds_q.put_nowait(None)
            for p in procs:
                if p.poll() is None:
                    p.terminate()
            for p in procs:
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
                for pipe in (p.stdin, p.stdout, p.stderr):
                    if pipe:
                        try:
                            pipe.close()
                        except OSError:
                            pass
            time.sleep(0.5)

    def _mp3_pump(self, enc):
        while True:
            b = enc.stdout.read1(4096) if hasattr(enc.stdout, "read1") else enc.stdout.read(4096)
            if not b:
                return
            self.audio.publish(b)

    def _rds_reader(self, proc):
        for line in io.TextIOWrapper(proc.stdout, encoding="utf-8", errors="replace"):
            try:
                m = json.loads(line)
            except ValueError:
                continue
            changed = False
            for key in ("ps", "radiotext", "prog_type", "pi", "callsign"):
                if key in m and m[key] != self.rds.get(key):
                    self.rds[key] = m[key]
                    changed = True
            if changed:
                if self.knowledge and self.freq:
                    self.knowledge.note_fm(self.freq, self.rds)
                self.push()


# ---------------------------------------------------------------------------
# DAB digital radio
# ---------------------------------------------------------------------------

DAB_CHANNELS = [
    ("5A", 174.928), ("5B", 176.640), ("5C", 178.352), ("5D", 180.064), ("6A", 181.936), ("6B", 183.648),
    ("6C", 185.360), ("6D", 187.072), ("7A", 188.928), ("7B", 190.640), ("7C", 192.352), ("7D", 194.064),
    ("8A", 195.936), ("8B", 197.648), ("8C", 199.360), ("8D", 201.072), ("9A", 202.928), ("9B", 204.640),
    ("9C", 206.352), ("9D", 208.064), ("10A", 209.936), ("10B", 211.648), ("10C", 213.360), ("10D", 215.072),
    ("11A", 216.928), ("11B", 218.640), ("11C", 220.352), ("11D", 222.064), ("12A", 223.936), ("12B", 225.648),
    ("12C", 227.360), ("12D", 229.072), ("13A", 230.784), ("13B", 232.496), ("13C", 234.208), ("13D", 235.776),
    ("13E", 237.488), ("13F", 239.200),
]


class DABDecoder(Decoder):
    kind, title = "dab", "DAB digital radio"
    PORT = 7979

    def __init__(self, hub, gains, region, channel=None, knowledge=None, pick="", pick_random=False):
        super().__init__(hub, gains, region, knowledge)
        self.pick = pick
        self.pick_random = pick_random
        self.autoplay = None   # station id chosen to play automatically
        self.channel = channel
        self.blocks = []
        self.mux = {}
        self._restart = threading.Event()

    def state(self):
        s = super().state()
        s.update(channel=self.channel, blocks=self.blocks, mux=self._mux_public(), autoplay=self.autoplay)
        return s

    def _mux_public(self):
        m = self.mux or {}
        services = []
        for sv in m.get("services", []):
            sid = sv.get("sid")
            label = (sv.get("label") or {}).get("label", "").strip()
            if not sid or not label:
                continue
            dls = (sv.get("dls") or {}).get("label", "")
            services.append({"sid": sid, "label": label, "dls": dls,
                             "pty": sv.get("ptystring", ""), "has_slide": bool((sv.get("mot") or {}).get("time"))})
        services.sort(key=lambda s: s["label"].lower())
        ens = (m.get("ensemble") or {}).get("label") or {}
        return {"ensemble": ens.get("label", "").strip(), "services": services,
                "snr": (m.get("demodulator") or {}).get("snr")}

    def summary(self):
        if not self.channel:
            return "DAB decoder: scanning for multiplexes."
        m = self._mux_public()
        bits = ["DAB decoder on block %s." % self.channel]
        if m["ensemble"]:
            bits.append("Multiplex name: %s." % m["ensemble"])
        if m["services"]:
            bits.append("Stations in this multiplex: %s." % "; ".join(
                s["label"] + (" (now: %s)" % s["dls"] if s["dls"] else "") for s in m["services"][:25]))
        if self.blocks:
            bits.append("Active DAB blocks found in the scan: %s." % ", ".join(b["block"] for b in self.blocks))
        return " ".join(bits)

    def action(self, req):
        if req.get("action") == "tune":
            ch = str(req.get("channel"))
            if ch not in dict(DAB_CHANNELS):
                raise ValueError("unknown DAB block")
            self.channel = ch
            self.mux = {}
            self.autoplay = None
            self._restart.set()
            self.push()
        elif req.get("action") == "select":
            sid = str(req.get("sid") or "")
            services = self._mux_public()["services"]
            if not sid or (services and not any(str(sv["sid"]) == sid for sv in services)):
                raise ValueError("unknown DAB station")
            self.autoplay = sid
            self.push()
        else:
            raise ValueError("unknown DAB action")

    def scan(self):
        self.status = "scanning for DAB multiplexes…"
        self.push()
        freqs, power = self.sweep(174, 240, 25_000)
        floor = float(np.median(power))
        lin = 10 ** (power / 10)
        found = []
        for name, f in DAB_CHANNELS:
            sel = np.abs(freqs - f) <= 0.7
            if sel.sum() < 10:
                continue
            p = 10 * np.log10(np.mean(lin[sel]))
            if p > floor + 6:
                found.append({"block": name, "mhz": f, "db": round(float(p), 1)})
        self.blocks = found
        if not self.channel and found:
            if self.pick_random:
                self.channel = random.choice(found)["block"]
                self.pick = "picked at random from %d multiplexes found" % len(found)
            else:
                self.channel = max(found, key=lambda b: b["db"])["block"]

    def run(self):
        exe = which("welle-cli")
        if not exe:
            raise RuntimeError("welle-cli is not installed (apt package welle.io)")
        if not self.channel:
            self.scan()
        if not self.channel:
            self.status = "no DAB multiplexes found"
            self.push()
            return
        while self.running and self.channel:
            self._restart.clear()
            p = radio.spawn([exe, "-c", self.channel] + devices.welle_args(self.dev, self.gains) +
                            ["-T", "-w", str(self.PORT)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            err = _start_err_tail(p)
            self.procs = [p]
            self.status = "receiving block %s" % self.channel
            self.push()
            last = 0
            while self.running and not self._restart.is_set() and p.poll() is None:
                time.sleep(0.5)
                if time.monotonic() - last >= 2:
                    last = time.monotonic()
                    try:
                        with urllib.request.urlopen("http://127.0.0.1:%d/mux.json" % self.PORT, timeout=2) as r:
                            self.mux = json.load(r)
                        services = self._mux_public()["services"]
                        if services and not any(str(sv["sid"]) == str(self.autoplay) for sv in services):
                            self.autoplay = random.choice(services)["sid"]
                        if self.knowledge:
                            m = self._mux_public()
                            self.knowledge.note_dab(self.channel, dict(DAB_CHANNELS)[self.channel],
                                                    m["ensemble"], [x["label"] for x in m["services"]])
                        self.push()
                    except (OSError, ValueError):
                        pass
            if p.poll() is not None and self.running and not self._restart.is_set():
                raise RuntimeError(_err_msg(*err, "welle-cli stopped"))
            p.terminate()
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()
            time.sleep(0.5)

    def proxy_url(self, kind, sid):
        """welle-cli URL for a station's audio ('mp3') or slideshow image ('slide')."""
        sid = str(sid)
        if not sid.startswith("0x"):
            sid = hex(int(sid))
        int(sid, 16)  # validate
        return "http://127.0.0.1:%d/%s/%s" % (self.PORT, kind, sid)


# ---------------------------------------------------------------------------
# ADS-B aircraft
# ---------------------------------------------------------------------------

class ADSBDecoder(Decoder):
    kind, title = "adsb", "Planes overhead"
    HOME = (float(os.environ.get("KLIPPY_LAT", 51.5074)),
            float(os.environ.get("KLIPPY_LON", -0.1278)))  # central London default

    def __init__(self, hub, gains, region, knowledge=None):
        super().__init__(hub, gains, region)
        self.knowledge = knowledge
        self.dir = os.path.join(RUN_DIR, "klippy-adsb")
        self.aircraft = []
        self.messages = 0

    def state(self):
        s = super().state()
        s.update(aircraft=self.aircraft, home=self.HOME, messages=self.messages)
        return s

    def summary(self):
        if not self.aircraft:
            return "ADS-B decoder running; no aircraft decoded yet."
        with_pos = [a for a in self.aircraft if a.get("lat") is not None]
        top = sorted(self.aircraft, key=lambda a: a.get("dist_km") or 1e9)[:12]
        lines = ["ADS-B decoder: %d aircraft heard, %d with positions. Closest ones:" % (len(self.aircraft), len(with_pos))]
        for a in top:
            lines.append("- %s: altitude %s ft, speed %s kt, heading %s°, %s km away"
                         % (a.get("flight") or a["hex"], a.get("alt", "?"), a.get("gs", "?"),
                            a.get("track", "?"), a.get("dist_km", "?")))
        return "\n".join(lines)

    def run(self):
        exe = which("readsb")
        if not exe:
            raise RuntimeError("readsb is not installed")
        os.makedirs(self.dir, exist_ok=True)
        p = radio.spawn([exe] + devices.readsb_args(self.dev, self.gains) + ["--write-json=" + self.dir, "--write-json-every=1",
                         "--lat=%s" % self.HOME[0], "--lon=%s" % self.HOME[1], "--quiet"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        err = _start_err_tail(p)
        self.procs = [p]
        self.status = "listening on 1090 MHz"
        self.push()
        path = os.path.join(self.dir, "aircraft.json")
        while self.running and p.poll() is None:
            time.sleep(1)
            try:
                with open(path) as f:
                    data = json.load(f)
            except (OSError, ValueError):
                continue
            self.messages = data.get("messages", 0)
            out = []
            for a in data.get("aircraft", []):
                if a.get("seen", 99) > 60:
                    continue
                lat, lon = a.get("lat"), a.get("lon")
                item = {"hex": a.get("hex"), "flight": (a.get("flight") or "").strip(),
                        "alt": a.get("alt_baro"), "gs": a.get("gs"), "track": a.get("track"),
                        "squawk": a.get("squawk"), "category": a.get("category"),
                        "lat": lat, "lon": lon, "seen": a.get("seen"), "rssi": a.get("rssi")}
                if lat is not None and lon is not None:
                    item["dist_km"] = round(_km(self.HOME, (lat, lon)), 1)
                out.append(item)
            out.sort(key=lambda a: (a.get("dist_km") is None, a.get("dist_km") or 0))
            self.aircraft = out
            if self.knowledge:
                self.knowledge.note_adsb(len(out), [a["flight"] for a in out if a["flight"]])
            self.push()
        if self.running and p.poll() is not None:
            raise RuntimeError(_err_msg(*err, "readsb stopped"))


def _km(a, b):
    lat1, lon1, lat2, lon2 = map(np.radians, (a[0], a[1], b[0], b[1]))
    h = np.sin((lat2 - lat1) / 2) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin((lon2 - lon1) / 2) ** 2
    return float(6371 * 2 * np.arcsin(np.sqrt(h)))


# ---------------------------------------------------------------------------
# 433 / 868 MHz sensors and gadgets
# ---------------------------------------------------------------------------

class SensorsDecoder(Decoder):
    kind, title = "sensors", "Gadgets & sensors"
    HIDDEN = {"id", "channel", "subtype", "mic", "mod", "freq", "freq1", "freq2", "rssi", "snr", "noise",
              "time", "protocol", "code", "raw", "rows", "codes", "len", "data", "house_code", "unit"}

    def __init__(self, hub, gains, region, knowledge=None, freqs=None):
        super().__init__(hub, gains, region, knowledge)
        self.freqs = [f for f in (freqs or ["433.92M", "868.3M"]) if f in ("433.92M", "868.3M")] or ["433.92M"]
        self.devices = {}   # private key -> public card
        self._names = {}
        self.band = "433.92 MHz"

    def state(self):
        s = super().state()
        s.update(band=self.band, devices=sorted(self.devices.values(), key=lambda d: -d["last"])[:40])
        return s

    def summary(self):
        if not self.devices:
            return "Sensor decoder listening on 433.92 and 868.3 MHz; nothing decoded yet."
        lines = ["Sensor decoder: %d devices decoded (IDs hidden for privacy):" % len(self.devices)]
        for d in sorted(self.devices.values(), key=lambda d: -d["last"])[:15]:
            vals = ", ".join("%s %s" % (k, v) for k, v in d["readings"].items())
            lines.append("- %s (%s): %s; heard %d times" % (d["name"], d["model"], vals or "no readings", d["count"]))
        return "\n".join(lines)

    def _label(self, key):
        if key not in self._names:
            n = len(self._names)
            self._names[key] = "Device " + (chr(65 + n) if n < 26 else str(n + 1))
        return self._names[key]

    def run(self):
        exe = which("rtl_433")
        if not exe:
            raise RuntimeError("rtl_433 is not installed")
        fargs = [a for f in self.freqs for a in ("-f", f)] + (["-H", "60"] if len(self.freqs) > 1 else [])
        p = radio.spawn([exe] + devices.rtl433_args(self.dev, self.gains) + fargs +
                        ["-F", "json", "-M", "level", "-M", "time:unix"],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        self.procs = [p]
        self.status = ("listening on " + " and ".join(f.replace("M", " MHz") for f in self.freqs) +
                       (" (switching every minute)" if len(self.freqs) > 1 else ""))
        self.push()
        for line in p.stdout:
            if not self.running:
                break
            try:
                m = json.loads(line)
            except ValueError:
                continue
            model = m.get("model", "unknown")
            key = hashlib.sha256(("%s|%s|%s" % (model, m.get("id"), m.get("channel"))).encode()).hexdigest()
            readings = {k: v for k, v in m.items()
                        if k not in self.HIDDEN and k != "model" and isinstance(v, (int, float, str))}
            d = self.devices.get(key) or {"name": self._label(key), "model": model, "count": 0, "first": time.time()}
            d.update(readings=readings, last=time.time(), count=d["count"] + 1,
                     freq=round(float(m.get("freq", 0) or 0), 2), snr=m.get("snr"))
            self.devices[key] = d
            if self.knowledge:
                self.knowledge.note_sensor(d["freq"], model)
            self.push()
        if self.running and p.poll() is not None:
            raise RuntimeError("rtl_433 stopped: %s" % (p.stderr.read()[-300:] if p.stderr else ""))


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Freeview television (DVB-T)
# ---------------------------------------------------------------------------

class Mp4Hub:
    """Fan a live fragmented-MP4 stream out to browsers. A late joiner gets the
    init segment (ftyp+moov) and then starts at the next fragment; with
    frag_keyframe every fragment begins on a keyframe, so it plays at once."""

    def __init__(self):
        self.init = None
        self.gen = 0
        self._subs = set()
        self._lock = threading.Lock()

    def subscribe(self):
        q = queue.Queue(maxsize=50)
        with self._lock:
            self._subs.add(q)
            return q, self.init, self.gen

    def unsubscribe(self, q):
        with self._lock:
            self._subs.discard(q)

    def _publish(self, data):
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(data)
            except queue.Full:
                pass

    def feed(self, f):
        """Read MP4 boxes from ffmpeg's stdout until it ends."""
        with self._lock:
            self.init, self.gen = None, self.gen + 1
        self._publish(None)  # end streams of the previous video; browsers reconnect
        head, frag = b"", b""
        while True:
            h = f.read(8)
            if len(h) < 8:
                return
            size, typ = struct.unpack(">I4s", h)
            if size == 0:
                return
            if size == 1:
                ext = f.read(8)
                if len(ext) < 8:
                    return
                h += ext
                size = struct.unpack(">Q", ext)[0]
            if size < len(h):
                return
            need = size - len(h)
            body = f.read(need)
            if len(body) < need:
                return
            box = h + body
            if typ in (b"ftyp", b"moov"):
                head += box
                if typ == b"moov":
                    with self._lock:
                        self.init = head
            elif typ == b"mdat":
                self._publish(frag + box)
                frag = b""
            else:  # moof, and anything else that belongs to the next fragment
                frag += box


def _mpeg_crc32(data):
    crc = 0xFFFFFFFF
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) if crc & 0x80000000 else (crc << 1)
            crc &= 0xFFFFFFFF
    return crc


class TSTables:
    """Just enough MPEG-TS parsing to know we have locked and what is on the
    multiplex: the PAT (PID 0) lists services, the SDT (PID 0x11) names them."""

    TV_TYPES = {0x01, 0x11, 0x16, 0x19, 0x1F}

    def __init__(self):
        self.pat_ok = False
        self.sids = []
        self.services = {}   # sid -> {"name", "provider", "type"}
        self._buf = {}
        self._seen = set()

    def feed_packet(self, pkt):
        pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
        if pid not in (0x00, 0x11) or pkt[1] & 0x80:  # transport error indicator
            return
        afc = (pkt[3] >> 4) & 3
        i = 4
        if afc & 2:
            i += 1 + pkt[4]
        if not afc & 1 or i >= 188:
            return
        payload = pkt[i:]
        if pkt[1] & 0x40:  # a section starts here, after the pointer field
            payload = payload[1 + payload[0]:]
            self._buf[pid] = bytearray(payload)
        elif pid in self._buf:
            self._buf[pid] += payload
        else:
            return
        buf = self._buf[pid]
        if len(buf) < 3:
            return
        n = 3 + (((buf[1] & 0x0F) << 8) | buf[2])
        if n < 8:
            del self._buf[pid]
            return
        if len(buf) < n:
            return
        sec = bytes(buf[:n])
        del self._buf[pid]
        key = (pid, sec[0], sec[3:7])  # table, id, version, section number
        if key in self._seen or _mpeg_crc32(sec) != 0:
            return
        self._seen.add(key)
        if pid == 0 and sec[0] == 0x00:
            self.pat_ok = True
            for j in range(8, n - 4, 4):
                sid = (sec[j] << 8) | sec[j + 1]
                if sid and sid not in self.sids:
                    self.sids.append(sid)
        elif pid == 0x11 and sec[0] == 0x42:
            j = 11
            while j + 5 <= n - 4:
                sid = (sec[j] << 8) | sec[j + 1]
                dlen = ((sec[j + 3] & 0x0F) << 8) | sec[j + 4]
                k, end = j + 5, min(j + 5 + dlen, n - 4)
                while k + 2 <= end:
                    tag, ln = sec[k], sec[k + 1]
                    if k + 2 + ln > end:
                        break
                    d = sec[k + 2:k + 2 + ln]
                    if tag == 0x48 and len(d) >= 3:
                        plen = d[1]
                        prov = d[2:2 + plen]
                        name = d[3 + plen:3 + plen + d[2 + plen]] if len(d) > 2 + plen else b""
                        self.services[sid] = {"name": _dvb_text(name), "provider": _dvb_text(prov), "type": d[0]}
                    k += 2 + ln
                j = end

    def tv_services(self):
        return [{"sid": s, **self.services[s]} for s in self.sids
                if s in self.services and self.services[s]["type"] in self.TV_TYPES]


def _dvb_text(b):
    if b and b[0] < 0x20:  # character-table selector
        b = b[1:]
    return b.decode("latin-1", "replace").strip()


UK_UHF = [(ch, 306 + 8 * ch) for ch in range(21, 49)]  # channel, centre MHz (470–694 MHz)


class TVDecoder(Decoder):
    kind, title = "tv", "Freeview TV"
    RATES = ("2/3", "3/4")       # UK DVB-T multiplexes: 8k, 64-QAM, guard 1/32, one of these
    LOCK_SECONDS = 14

    def __init__(self, hub, gains, region, knowledge=None, video=None, channel=None, pick="", pick_random=False):
        super().__init__(hub, gains, region, knowledge)
        self.video = video
        self.channel = int(channel) if channel else None
        self.chosen = bool(channel)  # a visitor picked this multiplex: stay on it
        self.pick, self.pick_random = pick, pick_random
        self.muxes = []          # [{"ch", "mhz", "db"}]
        self.tables = None
        self.sid = None
        self.rate = None
        self.kbps = 0
        self.ff = None
        self.ff_lock = threading.Lock()
        self._restart = threading.Event()
        self._switch = threading.Event()
        self._rx_err = None

    def stop(self):
        self.running = False
        self._restart.set()
        self._switch.set()
        super().stop()

    def state(self):
        s = super().state()
        t = self.tables
        s.update(channel=self.channel, mhz=306 + 8 * self.channel if self.channel else None,
                 muxes=self.muxes, programs=t.tv_services() if t else [], sid=self.sid,
                 locked=bool(t and t.pat_ok), kbps=self.kbps, video="stream/tv.mp4",
                 gen=self.video.gen if self.video else 0)
        return s

    def summary(self):
        bits = ["Freeview TV decoder (DVB-T)."]
        if self.channel:
            bits.append("Tuned to UHF channel %d (%d MHz)." % (self.channel, 306 + 8 * self.channel))
        t = self.tables
        if t and t.pat_ok:
            names = [p["name"] for p in t.tv_services()]
            bits.append("Locked; TV channels on this multiplex: %s." % (", ".join(names) or "names not received yet"))
            if self.sid and self.sid in t.services:
                bits.append("Now showing: %s." % t.services[self.sid]["name"])
        elif self.channel:
            bits.append("Not locked yet.")
        return " ".join(bits)

    def action(self, req):
        if req.get("action") == "tune":
            ch = int(req.get("channel"))
            if ch not in dict(UK_UHF):
                raise ValueError("UK TV channels are 21 to 48")
            self.channel, self.rate, self.sid, self.chosen = ch, None, None, True
            self._restart.set()
        elif req.get("action") == "program":
            sid = int(req.get("sid"))
            if not self.tables or sid not in self.tables.sids:
                raise ValueError("that channel isn't on this multiplex")
            self.sid = sid
            self._switch.set()
        else:
            raise ValueError("unknown TV action")
        self.push()

    def scan(self):
        self.status = "looking for TV multiplexes…"
        self.push()
        freqs, power = self.sweep(470, 694, 100_000)
        floor = float(np.percentile(power, 20))
        found = []
        for ch, mhz in UK_UHF:
            sel = np.abs(freqs - mhz) <= 3.6
            if sel.sum() < 10:
                continue
            db = 10 * np.log10(np.mean(10 ** (power[sel] / 10))) - floor
            if db >= 5:
                found.append({"ch": ch, "mhz": mhz, "db": round(float(db), 1)})
        found.sort(key=lambda m: -m["db"])
        self.muxes = found[:12]

    def run(self):
        if not os.access(radio.DVBT_RX, os.X_OK):
            raise RuntimeError("dvbt_rx.py is missing or not executable")
        try:
            import importlib.util
            if not importlib.util.find_spec("gnuradio") or not importlib.util.find_spec("osmosdr"):
                raise ImportError
        except ImportError:
            raise RuntimeError("GNU Radio is not installed (sudo apt install gnuradio gr-osmosdr)")
        if not which("ffmpeg"):
            raise RuntimeError("ffmpeg is not installed")
        if not self.channel:
            self.scan()
            if not self.muxes:
                raise RuntimeError("No TV multiplexes found. The antenna may need to be nearer a window.")
        tried = []
        while self.running:
            self._restart.clear()
            if self.channel:
                order = [self.channel]
            else:  # strongest first; random among the strong ones when the tour picks
                order = [m["ch"] for m in self.muxes if m["ch"] not in tried]
                if self.pick_random and len(order) > 1:
                    top = order[:3]
                    random.shuffle(top)
                    order = top + order[3:]
                if not order:
                    raise RuntimeError("Couldn't lock onto any TV multiplex: the signal is too weak, "
                                       "or they're DVB-T2 (HD), which this decoder can't read.")
            ch = order[0]
            self.channel = ch
            if self._watch(ch):
                return
            if not self.running:
                return
            if self._restart.is_set():
                continue
            tried.append(ch)
            if not self.chosen:
                self.channel = None  # move on to the next multiplex
            else:
                self.error = self._rx_err or ("No lock on channel %d (too weak, or DVB-T2). Try another multiplex." % ch)
                self.push()
                self._restart.wait()
                self.error = None
                if not self.running or not self._restart.is_set():
                    return

    def _watch(self, ch):
        """Try to lock onto channel ch and play it. True when stopped while playing."""
        mhz = 306 + 8 * ch
        self._rx_err = None
        for rate in ([self.rate] if self.rate else self.RATES):
            self.tables = TSTables()
            self.status = "tuning to channel %d (%d MHz), code rate %s…" % (ch, mhz, rate)
            self.push()
            g = self.gains
            argv = [radio.DVBT_RX, "--freq", "%d" % (mhz * 1e6), "--rate", rate,
                    "--device-args", devices.osmosdr_args(self.dev),
                    "--lna", str(g["lna"]), "--vga", str(g["vga"]), "--gain", str(devices.gain_db(self.dev, g))] \
                + (["--amp"] if g.get("amp") else [])
            rx = radio.spawn(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            rx_err = _start_err_tail(rx)
            self.procs = [rx]
            pump = threading.Thread(target=self._pump, args=(rx,), daemon=True)
            pump.start()
            t_end = time.monotonic() + self.LOCK_SECONDS
            while self.running and not self._restart.is_set() and time.monotonic() < t_end \
                    and rx.poll() is None and not self.tables.pat_ok:
                time.sleep(0.3)
            if self.tables.pat_ok:
                self.rate = rate
                return self._play(ch, rx, rx_err)
            exited = rx.poll() is not None
            self._kill(rx)
            if exited:
                self._rx_err = _err_msg(*rx_err, "the TV receiver stopped")
            if not self.running or self._restart.is_set():
                return False
        return False

    def _play(self, ch, rx, rx_err=None):
        mhz = 306 + 8 * ch
        self.status = "locked on channel %d (%d MHz); reading the channel list…" % (ch, mhz)
        self.push()
        t_end = time.monotonic() + 10
        while self.running and time.monotonic() < t_end and not self.tables.tv_services():
            time.sleep(0.3)
        tv = self.tables.tv_services()
        if self.knowledge:
            self.knowledge.note_tv(ch, mhz, [p["name"] for p in tv])
        if self.sid is None:
            if tv:
                pref = [p for p in tv if p["name"].upper().startswith("BBC ONE")]
                self.sid = (random.choice(tv) if self.pick_random else (pref or tv)[0])["sid"]
            elif self.tables.sids:
                self.sid = self.tables.sids[0]
        while self.running and not self._restart.is_set() and rx.poll() is None:
            self._switch.clear()
            name = self.tables.services.get(self.sid, {}).get("name") or "service %s" % self.sid
            self.status = "showing %s · channel %d (%d MHz)" % (name, ch, mhz)
            self._start_ffmpeg()
            self.push()
            last = 0
            while self.running and not self._restart.is_set() and not self._switch.is_set() and rx.poll() is None:
                time.sleep(1)
                if time.monotonic() - last > 5:  # names may arrive late; keep the UI current
                    last = time.monotonic()
                    self.push()
            self._stop_ffmpeg()
        self._kill(rx)
        if self.running and not self._restart.is_set():
            raise RuntimeError(_err_msg(*rx_err, "the TV receiver stopped") if rx_err else "the TV receiver stopped")
        return not self.running

    def _pump(self, rx):
        """TS from the receiver: count it, sync on 0x47, parse the tables, hand it to ffmpeg."""
        f = rx.stdout
        buf = b""
        n, t0 = 0, time.monotonic()
        while True:
            data = f.read1(188 * 32) if hasattr(f, "read1") else f.read(188 * 32)
            if not data:
                return
            n += len(data)
            now = time.monotonic()
            if now - t0 >= 2:
                self.kbps, n, t0 = int(n * 8 / 1000 / (now - t0)), 0, now
            buf += data
            synced = bytearray()
            i = 0
            while i + 188 <= len(buf):
                if buf[i] != 0x47 or (i + 376 < len(buf) and (buf[i + 188] != 0x47 or buf[i + 376] != 0x47)):
                    nxt = buf.find(b"\x47", i + 1)
                    if nxt < 0:
                        i = len(buf)
                        break
                    i = nxt
                    continue
                pkt = buf[i:i + 188]
                self.tables.feed_packet(pkt)
                synced += pkt
                i += 188
            buf = buf[i:]
            if not synced:
                continue
            with self.ff_lock:
                ff = self.ff
            if ff and ff.poll() is None:
                try:
                    ff.stdin.write(synced)
                except (BrokenPipeError, ValueError, OSError):
                    pass

    def _start_ffmpeg(self):
        sid = self.sid
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-fflags", "+genpts+discardcorrupt",
               "-f", "mpegts", "-i", "pipe:0",
               "-map", "0:p:%d:v:0" % sid, "-map", "0:p:%d:a:0?" % sid,
               "-vf", "yadif,scale=-2:432", "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
               "-g", "50", "-b:v", "1500k", "-maxrate", "2000k", "-bufsize", "2000k",
               "-c:a", "aac", "-b:a", "128k", "-ac", "2",
               "-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof", "pipe:1"]
        ff = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        _start_err_tail(ff)
        with self.ff_lock:
            self.ff = ff
        self.procs = [p for p in self.procs if p.poll() is None] + [ff]
        threading.Thread(target=self.video.feed, args=(ff.stdout,), daemon=True).start()

    def _stop_ffmpeg(self):
        with self.ff_lock:
            ff, self.ff = self.ff, None
        if ff:
            self._kill(ff)

    @staticmethod
    def _kill(p):
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()


KINDS = {"fm": FMDecoder, "dab": DABDecoder, "adsb": ADSBDecoder, "sensors": SensorsDecoder, "tv": TVDecoder}
# Measured on runner3: LNA 32 / VGA 30 gives clean FM without overloading the 8-bit samples.
DECODER_GAINS = {"lna": 32, "vga": 30, "amp": False}


class Decoders:
    def __init__(self, sweeper, tour, knowledge, idle_stop=300):
        self.devices = None  # devices.DeviceManager, set by the server
        self.knowledge = knowledge
        self.sw = sweeper
        self.tour = tour
        self.idle_stop = idle_stop
        self.active = None
        self.audio = StreamHub()
        self.video = Mp4Hub()
        self.lock = threading.Lock()
        self.last_touch = 0.0
        threading.Thread(target=self._watchdog, daemon=True).start()

    def state(self):
        d = self.active
        return d.state() if d else {"kind": None}

    def summary(self):
        d = self.active
        return d.summary() if d else ""

    def touch(self):
        self.last_touch = time.monotonic()

    def start(self, kind, gains=None, region="eu", auto=False, **params):
        """Start a decoder. auto=True: the tour started it for this stop only, so the
        tour keeps running and stops it when it moves on."""
        if kind not in KINDS:
            raise ValueError("unknown decoder %r" % kind)
        ok, msg = radio.check_rx_only_lib()
        if not ok:
            raise ValueError("Radio locked: " + msg)
        dev = self.devices.current() if self.devices else None
        if not dev:
            raise ValueError("No usable radio is plugged in.")
        why = devices.decoders_for(dev).get(kind)
        if why:
            raise ValueError("The %s can't do that: %s" % (dev["model"], why))
        with self.lock:
            self._stop_active()
            if not auto:
                self.tour.hold_for_decoder()
            self.sw.pause()
            if gains is None:
                gains = dict(DECODER_GAINS)
                if kind == "fm":
                    gains["amp"] = True  # FM is weak indoors here; the RF amp brings stations up
            else:
                gains = dict(gains)
            if kind == "fm":
                d = FMDecoder(self.sw.broadcast, gains, region, self.audio, knowledge=self.knowledge, **params)
            elif kind == "tv":
                d = TVDecoder(self.sw.broadcast, gains, region, knowledge=self.knowledge, video=self.video, **params)
            else:
                d = KINDS[kind](self.sw.broadcast, gains, region, knowledge=self.knowledge, **params)
            d.auto = auto
            d.dev = dev
            self.active = d
            self.touch()
            d.start()
        d.push()
        return d.state()

    def stop(self, resume_sweep=True, idle_hold=True):
        with self.lock:
            if not self.active:
                return False
            was_auto = self.active.auto
            self._stop_active()
        self.sw.broadcast("decode", {"kind": None})
        if resume_sweep:
            self.sw.resume()
        else:
            self.sw.paused = False   # the tour retunes next anyway
        if not was_auto:
            self.tour.release_decoder(hold=idle_hold)
        return True

    def stop_auto(self):
        """End a tour-started decoder (called when the tour moves to the next stop)."""
        with self.lock:
            d = self.active
            is_auto = bool(d and d.auto)
        if is_auto:
            self.stop(resume_sweep=False)

    def _stop_active(self):
        if self.active:
            self.active.stop()
            self.active = None

    def action(self, req):
        with self.lock:
            d = self.active
        if not d:
            raise ValueError("no decoder running")
        self.touch()
        d.action(req)

    def _watchdog(self):
        while True:
            time.sleep(5)
            with self.lock:
                d = self.active
                idle = bool(d and not d.auto and time.monotonic() - self.last_touch > self.idle_stop)
            if idle:
                print("decoder idle for %ds, back to the tour" % self.idle_stop, flush=True)
                self.stop(idle_hold=False)


# ---------------------------------------------------------------------------
# What the decoders have learned, by frequency, so the waterfall labels can say
# "RDS: BBC R2" or "DAB: BBC National DAB" long after the decoder has stopped.
# ---------------------------------------------------------------------------

class Knowledge:
    SENSOR_BANDS = {"433.92": 433.92, "868.3": 868.3}

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.data = {"fm": {}, "dab": {}, "sensors": {}, "adsb": {}, "tv": {}}
        self._dirty = False
        try:
            with open(path) as f:
                saved = json.load(f)
            for k in self.data:
                if isinstance(saved.get(k), dict):
                    self.data[k] = saved[k]
        except (OSError, ValueError):
            pass
        threading.Thread(target=self._saver, daemon=True).start()

    def _saver(self):
        while True:
            time.sleep(10)
            if self._dirty:
                with self.lock:
                    blob = json.dumps(self.data)
                    self._dirty = False
                try:
                    os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
                    tmp = self.path + ".tmp"
                    with open(tmp, "w") as f:
                        f.write(blob)
                    os.replace(tmp, self.path)
                except OSError as e:
                    print("knowledge save:", e, flush=True)

    def _set(self, kind, key, value):
        with self.lock:
            value["t"] = int(time.time())
            self.data[kind][key] = value
            self._dirty = True

    def note_fm(self, mhz, rds):
        if rds.get("ps"):
            self._set("fm", "%.1f" % mhz, {"ps": rds["ps"].strip(), "rt": (rds.get("radiotext") or "").strip()})

    def note_dab(self, block, mhz, ensemble, services):
        if ensemble or services:
            self._set("dab", block, {"mhz": mhz, "ensemble": ensemble, "services": services[:40]})

    def note_sensor(self, mhz, model):
        band = min(self.SENSOR_BANDS, key=lambda b: abs(self.SENSOR_BANDS[b] - mhz)) if mhz else "433.92"
        with self.lock:
            entry = self.data["sensors"].setdefault(band, {"models": {}})
            entry["models"][model] = entry["models"].get(model, 0) + 1
            entry["t"] = int(time.time())
            self._dirty = True

    def note_adsb(self, count, flights):
        if count:
            self._set("adsb", "1090", {"count": count, "flights": flights[:8]})

    def note_tv(self, ch, mhz, names):
        if names:
            self._set("tv", str(ch), {"mhz": mhz, "names": names[:12]})

    def annotate(self, mhz, width_khz=0):
        """Short text about what has been decoded at this frequency, or None."""
        half = max(width_khz / 2000, 0.1)
        with self.lock:
            d = self.data
            if 87 <= mhz <= 108.5:
                best = min(d["fm"].items(), key=lambda kv: abs(float(kv[0]) - mhz), default=None)
                if best and abs(float(best[0]) - mhz) <= max(half, 0.15):
                    return "RDS: " + best[1]["ps"]
            if 174 <= mhz <= 240:
                for block, v in d["dab"].items():
                    if abs(v["mhz"] - mhz) <= 0.8:
                        name = v.get("ensemble") or "block " + block
                        n = len(v.get("services", []))
                        return "DAB: %s%s" % (name, " (%d stations)" % n if n else "")
            for band, f in self.SENSOR_BANDS.items():
                e = d["sensors"].get(band)
                if e and abs(f - mhz) <= max(half, 0.3):
                    top = sorted(e["models"].items(), key=lambda kv: -kv[1])[:2]
                    return "decoded: " + ", ".join(m for m, _ in top)
            if 470 <= mhz <= 694:
                for ch, v in d["tv"].items():
                    if abs(v["mhz"] - mhz) <= 4:
                        return "TV ch %s: %s" % (ch, ", ".join(v["names"][:3]))
            e = d["adsb"].get("1090")
            if e and abs(1090 - mhz) <= max(half, 1.0):
                return "decoded: %d aircraft" % e["count"]
        return None

    def summary(self):
        """For the AI guide: everything decoded so far."""
        with self.lock:
            d = json.loads(json.dumps(self.data))
        lines = []
        if d["fm"]:
            lines.append("FM stations identified by RDS: " + "; ".join(
                "%s MHz %s" % (k, v["ps"]) for k, v in sorted(d["fm"].items(), key=lambda kv: float(kv[0]))))
        for block, v in sorted(d["dab"].items()):
            lines.append("DAB block %s (%.3f MHz): %s, stations: %s" % (
                block, v["mhz"], v.get("ensemble") or "?", ", ".join(v.get("services", [])[:20])))
        for band, e in d["sensors"].items():
            lines.append("Gadgets decoded on %s MHz: %s" % (band, ", ".join(
                "%s x%d" % kv for kv in sorted(e["models"].items(), key=lambda kv: -kv[1])[:8])))
        for ch, v in sorted(d["tv"].items()):
            lines.append("Freeview TV channel %s (%d MHz) carries: %s" % (ch, v["mhz"], ", ".join(v["names"])))
        if d["adsb"].get("1090"):
            lines.append("ADS-B: %d aircraft decoded last time." % d["adsb"]["1090"]["count"])
        return "\n".join(lines)
