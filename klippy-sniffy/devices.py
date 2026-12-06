"""Which radios are plugged in, what each can do, and how to drive it.

Radios are found by reading the USB bus from sysfs, which never opens them, so a
radio that's busy decoding still shows up and nothing is disturbed by polling.

Transmit lockout, device layer: a radio is usable only if it can't transmit at
all, or if klippy-sniffy has locked its transmitter out (the HackRF, via the
RX-only libhackrf in ../rx-only). Anything else that can transmit (LimeSDR,
PlutoSDR, bladeRF, USRP, ...) is listed as refused and never opened.
"""

import glob
import json
import os
import shutil
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable or "/usr/bin/python3"
SOAPY_RX = os.path.join(HERE, "soapy_rx.py")
SOAPY_SWEEP = os.path.join(HERE, "soapy_sweep.py")

# USB vendor:product -> (family, model name)
USB_IDS = {
    (0x1D50, 0x6089): ("hackrf", "HackRF One"),
    (0x1D50, 0x604B): ("hackrf", "HackRF Jawbreaker"),
    (0x1D50, 0xCC15): ("hackrf", "rad1o"),
    (0x0BDA, 0x2838): ("rtlsdr", "RTL-SDR"),
    (0x0BDA, 0x2832): ("rtlsdr", "RTL-SDR"),
    (0x0CCD, 0x00A9): ("rtlsdr", "RTL-SDR (Terratec)"),
    (0x0CCD, 0x00B3): ("rtlsdr", "RTL-SDR (Terratec)"),
    (0x185B, 0x0620): ("rtlsdr", "RTL-SDR (Compro)"),
    (0x1F4D, 0xB803): ("rtlsdr", "RTL-SDR (GTek)"),
    (0x1D50, 0x60A1): ("airspy", "Airspy R2 / Mini"),
    (0x03EB, 0x800C): ("airspyhf", "Airspy HF+"),
    (0x1DF7, 0x2500): ("sdrplay", "SDRplay RSP1"),
    (0x1DF7, 0x3000): ("sdrplay", "SDRplay RSP1A"),
    (0x1DF7, 0x3010): ("sdrplay", "SDRplay RSP2"),
    (0x1DF7, 0x3020): ("sdrplay", "SDRplay RSPduo"),
    (0x1DF7, 0x3030): ("sdrplay", "SDRplay RSPdx"),
    # Can transmit, and we have no lockout for them: listed, never used.
    (0x1D50, 0x6108): ("tx", "LimeSDR-USB"),
    (0x0403, 0x601F): ("tx", "LimeSDR Mini"),
    (0x0456, 0xB673): ("tx", "ADALM-Pluto"),
    (0x2CF0, 0x5246): ("tx", "bladeRF"),
    (0x2CF0, 0x5250): ("tx", "bladeRF 2.0"),
    (0x2500, 0x0020): ("tx", "USRP B200/B210"),
    (0x2500, 0x0021): ("tx", "USRP B200 mini"),
    (0x2500, 0x0022): ("tx", "USRP B205 mini"),
}

ALL_DECODERS = ("fm", "dab", "adsb", "sensors", "tv")

# What each family can do. Rates in samples/s; gain_max is the native gain range
# (dB) that our HackRF-style gain request is scaled onto.
PROFILES = {
    "hackrf": dict(label="HackRF", min_mhz=1, max_mhz=6000, fm_rate=2_400_000, sweep_rate=20_000_000,
                   gain_max=None, decoders=ALL_DECODERS, soapy="hackrf", readsb="hackrf"),
    "rtlsdr": dict(label="RTL-SDR", min_mhz=24, max_mhz=1766, fm_rate=2_400_000, sweep_rate=2_400_000,
                   gain_max=49.6, decoders=("fm", "dab", "adsb", "sensors"), soapy="rtlsdr", readsb="rtlsdr"),
    "airspy": dict(label="Airspy", min_mhz=24, max_mhz=1800, fm_rate=2_500_000, sweep_rate=10_000_000,
                   gain_max=21, decoders=("fm", "dab", "sensors"), soapy="airspy", readsb=None),
    "airspyhf": dict(label="Airspy HF+", min_mhz=1, max_mhz=260, fm_rate=768_000, sweep_rate=768_000,
                     gain_max=None, decoders=("fm",), soapy="airspyhf", readsb=None),
    "sdrplay": dict(label="SDRplay", min_mhz=1, max_mhz=2000, fm_rate=2_400_000, sweep_rate=8_000_000,
                    gain_max=48, decoders=("fm", "dab", "sensors", "tv"), soapy="sdrplay", readsb=None),
}
RX_DRIVERS = {p["soapy"] for p in PROFILES.values()}  # the only SoapySDR drivers our tools will open
PRIORITY = ["hackrf", "sdrplay", "airspy", "rtlsdr", "airspyhf"]

WHY_NOT = {  # shown when a decoder isn't offered for a radio
    "tv": "Freeview needs about 9 million samples a second; this radio can't go that fast.",
    "adsb": "the plane decoder (readsb) doesn't support this radio.",
    "dab": "this radio can't sample fast enough for DAB.",
    "sensors": "this radio doesn't reach 433/868 MHz.",
}

# SoapySDR module file for each driver, to say what's missing
SOAPY_MODULES = {"rtlsdr": "rtlsdr", "airspy": "airspy", "airspyhf": "airspyhf", "sdrplay": "sdrPlay",
                 "hackrf": "HackRF"}
APT_HINT = {"rtlsdr": "soapysdr-module-rtlsdr", "airspy": "soapysdr-module-airspy",
            "airspyhf": "soapysdr-module-airspyhf", "hackrf": "soapysdr-module-hackrf",
            "sdrplay": "the SDRplay API and SoapySDRPlay3"}


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def scan_usb():
    """Every known radio on the USB bus, without opening any of them."""
    found = []
    for d in sorted(glob.glob("/sys/bus/usb/devices/*")):
        vid, pid = _read(d + "/idVendor"), _read(d + "/idProduct")
        if not vid or not pid:
            continue
        try:
            key = (int(vid, 16), int(pid, 16))
        except ValueError:
            continue
        if key not in USB_IDS:
            continue
        family, model = USB_IDS[key]
        serial = _read(d + "/serial")
        product = _read(d + "/product")
        port = os.path.basename(d)
        if family == "rtlsdr" and product:
            model = "RTL-SDR (%s)" % product if "rtl" not in product.lower() else product
        dev = {"id": "%s:%s" % (family, serial or port), "family": family, "model": model,
               "serial": serial, "port": port}
        if family == "tx":
            dev.update(usable=False, reason="it can transmit, and klippy-sniffy has no transmit lockout for it")
        else:
            prof = PROFILES[family]
            dev.update(usable=True, reason="", min_mhz=prof["min_mhz"], max_mhz=prof["max_mhz"],
                       label=prof["label"])
        found.append(dev)
    # number duplicates (two RTL-SDRs with the same serial, say) so ids stay unique
    seen = {}
    for dev in found:
        n = seen.get(dev["id"], 0)
        seen[dev["id"]] = n + 1
        if n:
            dev["id"] += "#%d" % n
    return found


# ---------------------------------------------------------------------------
# Software checks
# ---------------------------------------------------------------------------

_soapy_cache = {"t": 0, "mods": None}


def soapy_modules():
    """Lower-case SoapySDR module names installed, or None if SoapySDR's Python bindings are missing."""
    if time.time() - _soapy_cache["t"] < 60:
        return _soapy_cache["mods"]
    mods = None
    try:
        import SoapySDR
        mods = " ".join(os.path.basename(m).lower() for m in SoapySDR.listModules())
    except Exception:
        mods = None
    _soapy_cache.update(t=time.time(), mods=mods)
    return mods


def missing_software(dev):
    """What has to be installed before this radio works, or ''."""
    fam = dev["family"]
    if fam == "hackrf":
        return "" if shutil.which("hackrf_sweep") else "hackrf"
    mods = soapy_modules()
    if mods is None:
        return "python3-soapysdr"
    if SOAPY_MODULES[fam].lower() not in mods:
        return APT_HINT[fam]
    return ""


def readsb_types():
    try:
        out = subprocess.run(["readsb", "--help"], capture_output=True, text=True, timeout=5)
        text = (out.stdout + out.stderr).lower()
    except (OSError, subprocess.TimeoutExpired):
        return set()
    return {t for t in ("rtlsdr", "hackrf", "soapysdr", "bladerf", "plutosdr") if t in text}


def decoders_for(dev):
    """{kind: None if it works, else a reason it doesn't}."""
    out = {}
    if not dev or not dev.get("usable"):
        return {k: "no usable radio" for k in ALL_DECODERS}
    prof = PROFILES[dev["family"]]
    mods = soapy_modules() if dev["family"] == "hackrf" else None
    need_soapy_hackrf = dev["family"] == "hackrf" and mods is not None and "hackrf" not in mods
    for k in ALL_DECODERS:
        if k not in prof["decoders"]:
            out[k] = WHY_NOT[k]
        elif need_soapy_hackrf and k in ("dab", "sensors"):
            out[k] = "soapysdr-module-hackrf is not installed."
        else:
            out[k] = None
    return out


# ---------------------------------------------------------------------------
# Gains: everything upstream speaks HackRF (LNA 0–40, VGA 0–62, amp); other radios
# get the same fraction of their own range.
# ---------------------------------------------------------------------------

def gain_db(dev, gains):
    prof = PROFILES[dev["family"]]
    if prof["gain_max"] is None:
        # HackRF uses split LNA/VGA/amp directly; Airspy HF+ uses AGC/attenuation.
        return 0.0 if dev["family"] == "airspyhf" else 40.0
    total = gains.get("lna", 16) + gains.get("vga", 20) + (14 if gains.get("amp") else 0)
    frac = max(0.0, min(1.0, total / 116.0))
    return round(frac * prof["gain_max"], 1)


def soapy_args(dev):
    prof = PROFILES[dev["family"]]
    args = "driver=%s" % prof["soapy"]
    if dev.get("serial"):
        args += ",serial=%s" % dev["serial"]
    return args


# ---------------------------------------------------------------------------
# Commands. Every one of these goes through radio.spawn().
# ---------------------------------------------------------------------------

def sweep_cmd(dev, start_mhz, stop_mhz, bin_hz, gains, one_shot=False):
    if dev["family"] == "hackrf":
        cmd = ["stdbuf", "-oL", "hackrf_sweep", "-f", "%d:%d" % (start_mhz, stop_mhz), "-w", str(int(bin_hz)),
               "-l", str(gains["lna"]), "-g", str(gains["vga"]), "-a", "1" if gains.get("amp") else "0"]
        if dev.get("serial"):
            cmd[3:3] = ["-d", dev["serial"]]
        return cmd
    prof = PROFILES[dev["family"]]
    return [SOAPY_SWEEP, "--args", soapy_args(dev), "-f", "%s:%s" % (start_mhz, stop_mhz),
            "-w", str(int(bin_hz)), "--rate", str(prof["sweep_rate"]), "--gain", str(gain_db(dev, gains))] \
        + (["-1"] if one_shot else [])


def iq_cmd(dev, freq_hz, rate, gains):
    """Raw interleaved int8 I/Q on stdout, like `hackrf_transfer -r -`."""
    if dev["family"] == "hackrf":
        cmd = ["hackrf_transfer", "-r", "-", "-f", str(int(freq_hz)), "-s", str(int(rate)),
               "-l", str(gains["lna"]), "-g", str(gains["vga"]), "-a", "1" if gains.get("amp") else "0"]
        if dev.get("serial"):
            cmd += ["-d", dev["serial"]]
        return cmd
    return [SOAPY_RX, "--args", soapy_args(dev), "--freq", str(int(freq_hz)), "--rate", str(int(rate)),
            "--gain", str(gain_db(dev, gains))]


def welle_args(dev, gains):
    g = gains["lna"] + gains["vga"] if dev["family"] == "hackrf" else gain_db(dev, gains)
    return ["-F", "soapysdr", "-s", soapy_args(dev), "-g", str(int(g))]


def readsb_args(dev, gains):
    fam = dev["family"]
    if fam == "hackrf":
        return ["--device-type=hackrf"]
    if fam == "rtlsdr":
        return ["--device-type=rtlsdr", "--gain=%s" % gain_db(dev, gains)] + \
               (["--device=%s" % dev["serial"]] if dev.get("serial") else [])
    raise ValueError("the plane decoder doesn't support the %s" % dev["model"])


RTL433_RATE = {"hackrf": "2M", "rtlsdr": "1M", "airspy": "2.5M", "sdrplay": "2M"}


def rtl433_args(dev, gains):
    fam = dev["family"]
    rate = ["-s", RTL433_RATE.get(fam, "2M")]
    if fam == "hackrf":
        return ["-d", soapy_args(dev), "-g", "LNA=%d,VGA=%d,AMP=0" % (gains["lna"], gains["vga"])] + rate
    if fam == "rtlsdr":
        return ["-d", ":%s" % dev["serial"] if dev.get("serial") else "0", "-g", str(gain_db(dev, gains))] + rate
    return ["-d", soapy_args(dev), "-g", str(gain_db(dev, gains))] + rate


def osmosdr_args(dev):
    if dev["family"] == "hackrf":
        return "numchan=1 hackrf=%s bias=0" % (dev.get("serial") or "0")
    return "numchan=1 soapy=0,%s" % soapy_args(dev)


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------

class DeviceManager:
    """Polls the USB bus, keeps the visitor's choice, and falls back sensibly
    when a radio is unplugged. on_change(dev) runs when the active radio changes."""

    def __init__(self, settings_path, on_change=None, broadcast=None, poll=3.0):
        self.path = settings_path
        self.on_change = on_change
        self.broadcast = broadcast
        self.poll = poll
        self.lock = threading.Lock()
        self.devices = []
        self.active = None
        self.preferred = self._load().get("device")

    def _load(self):
        try:
            with open(self.path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save(self):
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
            data = self._load()
            data["device"] = self.preferred
            with open(self.path + ".tmp", "w") as f:
                json.dump(data, f)
            os.replace(self.path + ".tmp", self.path)
        except OSError:
            pass

    def state(self):
        with self.lock:
            devs = [dict(d, missing=missing_software(d) if d["usable"] else "") for d in self.devices]
            act = self.active
        return {"devices": devs, "active": act["id"] if act else None,
                "radio": public(act), "decoders": decoders_for(act)}

    def current(self):
        with self.lock:
            return self.active

    def select(self, dev_id):
        with self.lock:
            dev = next((d for d in self.devices if d["id"] == dev_id), None)
            if not dev:
                raise ValueError("that radio isn't plugged in")
            if not dev["usable"]:
                raise ValueError("%s refused: %s" % (dev["model"], dev["reason"]))
            miss = missing_software(dev)
            if miss:
                raise ValueError("%s needs software first: %s" % (dev["model"], miss))
            self.preferred = dev_id
            changed = not self.active or self.active["id"] != dev_id
            self.active = dev
        self._save()
        if changed and self.on_change:
            self.on_change(dev)
        self._announce()
        return dev

    def refresh(self):
        devs = scan_usb()
        with self.lock:
            old_ids = [d["id"] for d in self.devices]
            self.devices = devs
            ids = {d["id"]: d for d in devs}
            act = self.active
            choice = act if act and act["id"] in ids else None
            pref = ids.get(self.preferred)
            if pref and pref["usable"] and not missing_software(pref) and (choice is None or choice["id"] != pref["id"]):
                choice = pref  # the visitor's favourite came back
            if choice is None:
                ok = [d for d in devs if d["usable"] and not missing_software(d)]
                ok.sort(key=lambda d: PRIORITY.index(d["family"]))
                choice = ok[0] if ok else None
            changed = (act and act["id"]) != (choice and choice["id"])
            self.active = choice
        if changed and self.on_change:
            print("radio: %s" % (("%s (%s)" % (choice["model"], choice["id"])) if choice else "none"), flush=True)
            self.on_change(choice)
        if changed or old_ids != [d["id"] for d in devs]:
            self._announce()

    def _announce(self):
        if self.broadcast:
            self.broadcast("devices", self.state())

    def run(self):
        while True:
            try:
                self.refresh()
            except Exception as e:  # never let the poller die
                print("devices:", e, flush=True)
            time.sleep(self.poll)


def public(dev):
    """The active radio, for the browser and the AI guide."""
    if not dev:
        return None
    return {"id": dev["id"], "model": dev["model"], "family": dev["family"],
            "min_mhz": dev.get("min_mhz"), "max_mhz": dev.get("max_mhz"),
            "amp": dev["family"] == "hackrf", "split_gain": dev["family"] == "hackrf"}
