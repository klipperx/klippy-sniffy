import os
import sys
import tempfile
import unittest
from unittest import mock

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "klippy-sniffy")
sys.path.insert(0, SRC)

import devices  # noqa: E402
import tour     # noqa: E402


class DevicesTests(unittest.TestCase):
    def test_gain_db_scaling_and_airspyhf(self):
        rtlsdr = {"family": "rtlsdr", "model": "RTL-SDR", "usable": True}
        airspyhf = {"family": "airspyhf", "model": "Airspy HF+", "usable": True}
        self.assertEqual(devices.gain_db(rtlsdr, {"lna": 40, "vga": 62, "amp": True}), 49.6)
        self.assertEqual(devices.gain_db(rtlsdr, {"lna": 0, "vga": 0, "amp": False}), 0.0)
        self.assertEqual(devices.gain_db(airspyhf, {"lna": 16, "vga": 20, "amp": False}), 0.0)

    def test_hackrf_decoders_checks_soapysdr_module(self):
        hackrf = {"family": "hackrf", "model": "HackRF One", "usable": True}
        with mock.patch.object(devices, "soapy_modules", return_value="rtlsdr airspy"):
            dec = devices.decoders_for(hackrf)
            self.assertIsNone(dec["fm"])
            self.assertIsNone(dec["adsb"])
            self.assertIsNone(dec["tv"])
            self.assertIn("soapysdr-module-hackrf", dec["dab"])
            self.assertIn("soapysdr-module-hackrf", dec["sensors"])

        with mock.patch.object(devices, "soapy_modules", return_value="hackrf rtlsdr"):
            dec = devices.decoders_for(hackrf)
            self.assertTrue(all(v is None for v in dec.values()))

    def test_device_manager_select_and_fallback(self):
        fake_devs = [
            {"id": "tx:1", "family": "tx", "model": "LimeSDR", "usable": False, "reason": "can tx", "serial": "1"},
            {"id": "rtlsdr:2", "family": "rtlsdr", "model": "RTL-SDR", "usable": True, "reason": "",
             "serial": "2", "min_mhz": 24, "max_mhz": 1766},
            {"id": "hackrf:3", "family": "hackrf", "model": "HackRF One", "usable": True, "reason": "",
             "serial": "3", "min_mhz": 1, "max_mhz": 6000},
        ]
        with tempfile.TemporaryDirectory() as d:
            settings = os.path.join(d, "sub", "settings.json")
            changes = []
            dm = devices.DeviceManager(settings, on_change=changes.append)
            with mock.patch.object(devices, "scan_usb", return_value=fake_devs), \
                 mock.patch.object(devices, "missing_software", return_value=""):
                dm.refresh()
                self.assertEqual(dm.current()["id"], "hackrf:3")
                dm.select("rtlsdr:2")
                self.assertEqual(dm.current()["id"], "rtlsdr:2")
                with self.assertRaises(ValueError):
                    dm.select("tx:1")
            self.assertTrue(os.path.isfile(settings))


class _FakeSweeper:
    def __init__(self, dev):
        self.device = dev
        self.config = None
        self.peaks = {}
        self.events = []

    def configure(self, **kw):
        self.config = kw

    def broadcast(self, event, data):
        self.events.append((event, data))


class TourTests(unittest.TestCase):
    def test_tour_steps_respect_radio_range_and_release(self):
        dev = {"model": "Airspy HF+", "family": "airspyhf", "min_mhz": 1, "max_mhz": 260}
        sw = _FakeSweeper(dev)
        t = tour.Tour(sw, gains={"lna": 16, "vga": 20, "amp": False}, idle_resume=60)
        # Step forward from start: should never land on stops wholly above 260 MHz (e.g. 433 MHz, 5G)
        visited = []
        for _ in range(len(tour.STOPS)):
            t.control("next")
            stop = tour.STOPS[t.idx]
            visited.append(stop["key"])
            self.assertLess(stop["start"], 260)
        self.assertNotIn("fiveg", visited)

        # Idle release with hold=False immediately advances and requests apply without waiting idle_resume
        t.hold_for_decoder()
        self.assertTrue(t.decoding)
        idx_before = t.idx
        t.release_decoder(hold=False)
        self.assertFalse(t.decoding)
        self.assertIsNone(t.hold_until)
        self.assertTrue(t.need_apply)
        self.assertNotEqual(t.idx, idx_before)


if __name__ == "__main__":
    unittest.main()
