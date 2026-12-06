import io
import os
import struct
import sys
import tempfile
import unittest

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "klippy-sniffy")
sys.path.insert(0, SRC)

try:
    import numpy as np
    HAS_NUMPY = True
except ImportError:
    HAS_NUMPY = False


@unittest.skipUnless(HAS_NUMPY, "numpy not installed")
class DspAndServerTests(unittest.TestCase):
    def test_find_peaks_local_baseline_and_wide_band_lookup(self):
        import ai
        # Sloped noise floor from -90 dB to -65 dB across 1..6000 MHz + peak at 100 MHz
        n = 600
        grid = 6000e6 / n
        db = np.linspace(-90.0, -65.0, n)
        idx_100 = int(100e6 / grid)
        db[idx_100:idx_100 + 2] = -60.0  # well above local -90 dB, would fail global median!
        floor, peaks = ai.find_peaks(1, grid, db, ["eu"])
        self.assertIsNotNone(floor)
        self.assertTrue(any(abs(p["mhz"] - 105) < 20 for p in peaks), peaks)

        # Wide 80 MHz Wi-Fi peak at 5620 MHz shouldn't be labeled 50 MHz "weather radar"
        found = ai.band_lookup(5620.0, ["eu"], width_khz=80_000)
        self.assertEqual(found["eu"][2], "5 GHz Wi-Fi")

    def test_ts_tables_and_mp4_hub_edge_cases(self):
        import decoders
        t = decoders.TSTables()
        # Short invalid section (< 8 bytes) should be discarded safely without crash
        pkt = bytearray(188)
        pkt[0] = 0x47
        pkt[1] = 0x40  # PUSI, PID 0
        pkt[2] = 0x00
        pkt[3] = 0x10  # payload only
        pkt[4] = 0x00  # pointer
        pkt[5:8] = b"\x00\xb0\x02"  # section_length=2 -> n=5 (<8)
        t.feed_packet(bytes(pkt))
        self.assertFalse(t.pat_ok)

        hub = decoders.Mp4Hub()
        # Size=0 box should return cleanly instead of spinning
        hub.feed(io.BytesIO(struct.pack(">I4s", 0, b"moov")))
        self.assertIsNone(hub.init)


if __name__ == "__main__":
    unittest.main()
