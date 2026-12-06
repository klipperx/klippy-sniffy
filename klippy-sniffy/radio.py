"""The only way klippy-sniffy starts anything that touches the HackRF.

Transmit lockout, app layer:
  * spawn() refuses any program that isn't a known receive-only tool, refuses
    hackrf_transfer unless it is plainly receiving (-r, no -t/-c/-R), refuses
    disallowed readsb --device-type values, and validates SoapySDR / gr-osmosdr
    device arguments against receive-only drivers.
  * Our own helpers (soapy_rx.py, soapy_sweep.py, dvbt_rx.py) only set up
    receive streams, may only run from this directory, and only open SoapySDR /
    osmosdr drivers for radios that can't transmit or whose transmitter we lock
    out (check_soapy_args / check_osmosdr_args).
  * check_rx_only_lib() confirms libhackrf found on system library paths (and
    LD_LIBRARY_PATH) is the RX-only build (see ../rx-only). Note: this cannot
    detect statically linked binaries or direct libusb callers.
"""

import glob
import os
import re
import subprocess

RX_ONLY_MARKER = b"transmit is disabled in this RX-only build"
LIB_GLOBS = ["/usr/lib/x86_64-linux-gnu/libhackrf.so.0", "/usr/lib/*/libhackrf.so.0",
             "/lib/*/libhackrf.so.0", "/usr/local/lib/libhackrf.so*", "/usr/local/lib/*/libhackrf.so*"]

# Receive-only programs we are willing to run.
RX_TOOLS = {"hackrf_sweep", "hackrf_transfer", "hackrf_info", "readsb", "welle-cli", "rtl_433",
            "dvbt_rx.py", "soapy_rx.py", "soapy_sweep.py"}
HERE = os.path.dirname(os.path.abspath(__file__))
# Our own receive-only helpers; allowed only from this directory.
DVBT_RX = os.path.join(HERE, "dvbt_rx.py")
OWN_TOOLS = {n: os.path.join(HERE, n) for n in ("dvbt_rx.py", "soapy_rx.py", "soapy_sweep.py")}
# SoapySDR drivers for radios that can't transmit, or (hackrf) whose transmit is locked out.
RX_DRIVERS = {"rtlsdr", "airspy", "airspyhf", "sdrplay", "hackrf"}
# gr-osmosdr device keys permitted by dvbt_rx.py.
OSMOSDR_RX_KEYS = {"hackrf", "rtl", "airspy", "airspyhf", "sdrplay"}
OSMOSDR_ALLOWED_KEYS = OSMOSDR_RX_KEYS | {"numchan", "bias", "soapy", "driver", "serial", "buffers", "buflen"}
READSB_TYPES = {"rtlsdr", "hackrf"}
# hackrf_transfer flags that make it transmit: -t file, -c CW tone, -R repeat TX.
TX_FLAGS = {"-t", "-c", "-R"}


class TransmitRefused(RuntimeError):
    pass


def _libhackrf_paths():
    globs = list(LIB_GLOBS)
    for d in os.environ.get("LD_LIBRARY_PATH", "").split(os.pathsep):
        if d:
            globs.append(os.path.join(d, "libhackrf.so*"))
    return sorted({os.path.realpath(p) for g in globs for p in glob.glob(g)})


def check_rx_only_lib():
    """(ok, message). ok only if every libhackrf on the library paths is the RX-only build."""
    libs = _libhackrf_paths()
    if not libs:
        return False, "libhackrf not found"
    bad = []
    for lib in libs:
        try:
            with open(lib, "rb") as f:
                if RX_ONLY_MARKER not in f.read():
                    bad.append(lib)
        except OSError as e:
            return False, "could not verify libhackrf %s: %s" % (lib, e)
    if bad:
        return False, "stock (transmit-capable) libhackrf in use: %s" % ", ".join(bad)
    return True, "RX-only libhackrf: %s" % ", ".join(libs)


def _iter_opt_vals(args, opts):
    """Yield values for options in opts, supporting both '--opt val' and '--opt=val' (and '-oval')."""
    i = 0
    while i < len(args):
        a = args[i]
        if a in opts:
            if i + 1 >= len(args):
                raise TransmitRefused("missing value for %s" % a)
            yield a, args[i + 1]
            i += 2
            continue
        matched = False
        for opt in opts:
            if opt.startswith("--") and a.startswith(opt + "="):
                yield opt, a.split("=", 1)[1]
                matched = True
                break
            if not opt.startswith("--") and len(opt) == 2 and a.startswith(opt) and len(a) > 2:
                yield opt, a[2:]
                matched = True
                break
        i += 1


def check_argv(argv):
    if not argv:
        raise TransmitRefused("empty command")
    i = 0
    if os.path.basename(argv[0]) == "stdbuf":  # stdbuf -oL <tool> ...
        i = 1
        while i < len(argv) and argv[i].startswith("-"):
            i += 1
    tool = os.path.basename(argv[i]) if i < len(argv) else ""
    if tool not in RX_TOOLS:
        raise TransmitRefused("not a known receive-only radio tool: %r" % tool)
    args = argv[i + 1:]
    if tool in OWN_TOOLS and os.path.realpath(argv[i]) != os.path.realpath(OWN_TOOLS[tool]):
        raise TransmitRefused("only klippy-sniffy's own %s may run" % tool)
    if tool in ("soapy_rx.py", "soapy_sweep.py", "welle-cli"):
        for _, val in _iter_opt_vals(args, {"-s", "--args"}):
            check_soapy_args(val)
    elif tool == "dvbt_rx.py":
        for _, val in _iter_opt_vals(args, {"--device-args"}):
            check_osmosdr_args(val)
    elif tool == "rtl_433":
        for _, val in _iter_opt_vals(args, {"-d"}):
            # -d 0 or -d :serial uses librtlsdr directly; anything else (e.g. driver=... or "") is SoapySDR
            if "=" in val or not re.fullmatch(r":?[0-9A-Za-z_-]+", val):
                check_soapy_args(val)
    elif tool == "readsb":
        for _, val in _iter_opt_vals(args, {"--device-type"}):
            if val.lower() not in READSB_TYPES:
                raise TransmitRefused("readsb device type %r is not allowed" % val)
    if tool == "hackrf_transfer":
        flags = {a[:2] for a in args if a.startswith("-")}
        if flags & TX_FLAGS or "-r" not in flags:
            raise TransmitRefused("hackrf_transfer is only allowed in receive mode (-r)")


def _parse_kv(args):
    parts = [p.strip() for p in re.split(r"[\s,]+", str(args).strip()) if p.strip()]
    kv = {}
    for p in parts:
        if "=" not in p:
            raise TransmitRefused("invalid device argument token %r" % p)
        k, v = p.split("=", 1)
        kv[k.strip().lower()] = v.strip()
    return kv


def check_soapy_args(args):
    """Refuse SoapySDR device arguments unless they name a receive-only driver."""
    kv = _parse_kv(args)
    driver = kv.get("driver", "").lower()
    if driver not in RX_DRIVERS:
        raise TransmitRefused("SoapySDR driver %r is not on the receive-only list" % driver)
    if driver == "hackrf":
        ok, msg = check_rx_only_lib()
        if not ok:
            raise TransmitRefused(msg)


def check_osmosdr_args(args):
    """Refuse gr-osmosdr device strings unless every driver/device key is receive-only."""
    kv = _parse_kv(args)
    unknown = set(kv) - OSMOSDR_ALLOWED_KEYS
    if unknown:
        raise TransmitRefused("disallowed osmosdr argument(s): %s" % ", ".join(sorted(unknown)))
    if kv.get("bias", "0") not in ("0", "false", "off"):
        raise TransmitRefused("antenna bias-tee power is disabled")
    has_rx = bool(set(kv) & OSMOSDR_RX_KEYS)
    if "driver" in kv or "soapy" in kv:
        driver = kv.get("driver", "").lower()
        if driver not in RX_DRIVERS:
            raise TransmitRefused("SoapySDR driver %r is not on the receive-only list" % driver)
        has_rx = True
    if not has_rx:
        raise TransmitRefused("osmosdr string must name a receive-only device")
    if "hackrf" in kv or kv.get("driver", "").lower() == "hackrf":
        ok, msg = check_rx_only_lib()
        if not ok:
            raise TransmitRefused(msg)
    return kv


def spawn(argv, **kw):
    """Popen for radio tools, after the receive-only checks."""
    check_argv(argv)
    ok, msg = check_rx_only_lib()
    if not ok:
        raise TransmitRefused(msg)
    return subprocess.Popen(argv, **kw)
