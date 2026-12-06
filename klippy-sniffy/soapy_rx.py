#!/usr/bin/env python3
"""Stream raw I/Q from a SoapySDR radio to stdout as interleaved int8, the same
format as `hackrf_transfer -r -`, so the decoders don't care which radio it is.

  soapy_rx.py --args driver=rtlsdr,serial=00000001 --freq 98800000 --rate 2400000 --gain 30

Receive only: it sets up an RX stream and nothing else, and refuses any driver
that isn't on klippy-sniffy's receive-only list.
"""

import argparse
import os
import signal
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import radio  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--args", required=True)
    ap.add_argument("--freq", type=float, required=True)
    ap.add_argument("--rate", type=float, required=True)
    ap.add_argument("--gain", type=float, default=30)
    a = ap.parse_args()
    radio.check_soapy_args(a.args)

    import numpy as np
    import SoapySDR
    from SoapySDR import SOAPY_SDR_CF32, SOAPY_SDR_RX

    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    dev = SoapySDR.Device(a.args)
    dev.setSampleRate(SOAPY_SDR_RX, 0, a.rate)
    dev.setFrequency(SOAPY_SDR_RX, 0, a.freq)
    try:
        dev.setGainMode(SOAPY_SDR_RX, 0, False)
    except Exception:
        pass
    try:
        dev.setGain(SOAPY_SDR_RX, 0, a.gain)
    except Exception:
        pass
    st = dev.setupStream(SOAPY_SDR_RX, SOAPY_SDR_CF32)
    dev.activateStream(st)
    buf = np.empty(65536, np.complex64)
    out = sys.stdout.buffer
    stalls = 0
    try:
        while True:
            sr = dev.readStream(st, [buf], len(buf), timeoutUs=1_000_000)
            if sr.ret <= 0:
                # SOAPY_SDR_TIMEOUT is -1; hard errors (< -1) or prolonged stalls should exit
                stalls += 1
                if (sr.ret != -1 and stalls >= 3) or stalls >= 15:
                    print("soapy_rx: stream stalled or errored (ret=%d)" % sr.ret, file=sys.stderr, flush=True)
                    break
                continue
            stalls = 0
            x = buf[:sr.ret].view(np.float32)
            out.write(np.clip(np.rint(x * 127), -127, 127).astype(np.int8).tobytes())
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
