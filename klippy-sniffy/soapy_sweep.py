#!/usr/bin/env python3
"""A hackrf_sweep work-alike for any SoapySDR radio: hops across a range, FFTs
each hop and prints the same CSV lines hackrf_sweep does, so the waterfall code
is shared.

  soapy_sweep.py --args driver=rtlsdr -f 87:108 -w 20000 --rate 2400000 --gain 30 [-1]

Line format: date, time, hz_low, hz_high, bin_width_hz, num_samples, dB, dB, ...
Each sweep begins with hz_low equal to the start frequency.

Receive only: it sets up an RX stream and nothing else, and refuses any driver
that isn't on klippy-sniffy's receive-only list.
"""

import argparse
import datetime
import math
import os
import signal
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import radio  # noqa: E402

USABLE = 0.75     # keep the flat middle of each hop; the edges roll off
AVERAGE = 4       # FFTs averaged per hop
SETTLE = 0.05     # seconds of samples thrown away after each retune (clears USB buffers)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--args", required=True)
    ap.add_argument("-f", dest="range", required=True, help="start:stop in MHz")
    ap.add_argument("-w", dest="bin", type=float, default=100_000)
    ap.add_argument("--rate", type=float, default=2_400_000)
    ap.add_argument("--gain", type=float, default=30)
    ap.add_argument("-1", dest="once", action="store_true", help="one sweep, then exit")
    a = ap.parse_args()
    radio.check_soapy_args(a.args)
    start, stop = (float(v) * 1e6 for v in a.range.split(":"))

    import numpy as np
    import SoapySDR
    from SoapySDR import SOAPY_SDR_CF32, SOAPY_SDR_RX

    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    dev = SoapySDR.Device(a.args)
    dev.setSampleRate(SOAPY_SDR_RX, 0, a.rate)
    rate = dev.getSampleRate(SOAPY_SDR_RX, 0)
    try:
        dev.setGainMode(SOAPY_SDR_RX, 0, False)
    except Exception:
        pass
    try:
        dev.setGain(SOAPY_SDR_RX, 0, a.gain)
    except Exception:
        pass

    n = 2 ** int(min(16, max(6, math.ceil(math.log2(rate / max(a.bin, 1))))))
    bw = rate / n
    keep = max(1, int(USABLE * n) // 2 * 2)       # bins kept per hop, centred
    step = keep * bw
    hops = [start + k * step for k in range(int(math.ceil((stop - start) / step)))]
    win = np.hanning(n).astype(np.float32)
    norm = (win.sum() ** 2)
    settle = int(rate * SETTLE)
    buf = np.empty(max(n * AVERAGE, settle, 4096), np.complex64)

    st = dev.setupStream(SOAPY_SDR_RX, SOAPY_SDR_CF32)
    dev.activateStream(st)

    def read(count):
        got = 0
        stalls = 0
        while got < count:
            sr = dev.readStream(st, [buf[got:]], count - got, timeoutUs=500_000)
            if sr.ret > 0:
                got += sr.ret
                stalls = 0
            else:
                stalls += 1
                if (sr.ret != -1 and stalls >= 3) or stalls >= 20:
                    raise RuntimeError("SoapySDR stream stalled or errored (ret=%d)" % sr.ret)
        return buf[:count]

    out = sys.stdout
    lo_i, hi_i = n // 2 - keep // 2, n // 2 + keep // 2
    try:
        while True:
            for lo in hops:
                centre = lo + step / 2
                dev.setFrequency(SOAPY_SDR_RX, 0, centre)
                read(settle)
                x = read(n * AVERAGE).reshape(AVERAGE, n)
                spec = np.fft.fftshift(np.fft.fft(x * win, axis=1), axes=1)
                p = (np.abs(spec) ** 2).mean(axis=0) / norm
                c = n // 2  # the DC spike in the middle: patch over it
                p[c - 1:c + 2] = (p[c - 3] + p[c + 3]) / 2
                db = 10 * np.log10(p[lo_i:hi_i] + 1e-20)
                now = datetime.datetime.now()
                out.write("%s, %s, %d, %d, %.2f, %d, %s\n" % (
                    now.strftime("%Y-%m-%d"), now.strftime("%H:%M:%S.%f"), int(round(lo)), int(round(lo + step)),
                    bw, n * AVERAGE, ", ".join("%.2f" % v for v in db)))
            out.flush()
            if a.once:
                break
    except (BrokenPipeError, KeyboardInterrupt):
        pass
    finally:
        try:
            dev.deactivateStream(st)
            dev.closeStream(st)
        except Exception:
            pass


if __name__ == "__main__":
    main()
