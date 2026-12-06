import os
import sys
import tempfile
import unittest
from unittest import mock

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "klippy-sniffy")
sys.path.insert(0, SRC)

import radio  # noqa: E402


class RadioGuardTests(unittest.TestCase):
    def test_rejects_unknown_tool_and_empty(self):
        with self.assertRaises(radio.TransmitRefused):
            radio.check_argv([])
        with self.assertRaises(radio.TransmitRefused):
            radio.check_argv(["hackrf_spiflash", "-w", "fw.bin"])
        with self.assertRaises(radio.TransmitRefused):
            radio.check_argv(["/tmp/soapy_rx.py", "--args", "driver=rtlsdr"])

    def test_hackrf_transfer_requires_rx_and_refuses_tx(self):
        radio.check_argv(["hackrf_transfer", "-r", "-", "-f", "100000000"])
        for bad in (
            ["hackrf_transfer", "-t", "tx.iq", "-f", "100000000"],
            ["hackrf_transfer", "-c", "-f", "100000000"],
            ["hackrf_transfer", "-r", "-", "-R"],
            ["hackrf_transfer", "-f", "100000000"],
        ):
            with self.assertRaises(radio.TransmitRefused):
                radio.check_argv(bad)

    def test_soapy_args_checks_equals_and_missing_driver(self):
        for bad in (
            [radio.OWN_TOOLS["soapy_rx.py"], "--args=driver=bladerf"],
            [radio.OWN_TOOLS["soapy_rx.py"], "--args", "serial=12345"],
            [radio.OWN_TOOLS["soapy_rx.py"], "--args", ""],
            ["welle-cli", "-c", "12B", "-F", "soapysdr", "-sdriver=plutosdr"],
            ["rtl_433", "-d", "driver=limesdr"],
            ["rtl_433", "-d", ""],
        ):
            with self.assertRaises(radio.TransmitRefused):
                radio.check_argv(bad)

        radio.check_argv([radio.OWN_TOOLS["soapy_rx.py"], "--args=driver=rtlsdr,serial=0001"])
        radio.check_argv(["rtl_433", "-d", "0", "-f", "433.92M"])
        radio.check_argv(["rtl_433", "-d", ":00000001", "-f", "433.92M"])

    def test_osmosdr_args_blocks_mixed_and_bias(self):
        for bad in (
            "hackrf=0 bladerf=0",
            "hackrf=0,uhd=0",
            "hackrf=0 bias=1",
            "soapy=0,driver=bladerf",
            "numchan=1",
            "bladerf=0",
        ):
            with self.assertRaises(radio.TransmitRefused):
                radio.check_osmosdr_args(bad)
            with self.assertRaises(radio.TransmitRefused):
                radio.check_argv([radio.DVBT_RX, "--device-args=" + bad])

        with mock.patch.object(radio, "check_rx_only_lib", return_value=(True, "ok")):
            radio.check_osmosdr_args("numchan=1 hackrf=0 bias=0")
            radio.check_argv([radio.DVBT_RX, "--device-args", "numchan=1 soapy=0,driver=rtlsdr"])

    def test_readsb_rejects_disallowed_device_type(self):
        radio.check_argv(["readsb", "--device-type=rtlsdr"])
        radio.check_argv(["readsb", "--device-type", "hackrf"])
        for bad in (
            ["readsb", "--device-type=bladerf"],
            ["readsb", "--device-type", "plutosdr"],
        ):
            with self.assertRaises(radio.TransmitRefused):
                radio.check_argv(bad)

    def test_check_rx_only_lib_uses_ld_library_path(self):
        with tempfile.TemporaryDirectory() as d:
            lib = os.path.join(d, "libhackrf.so.0")
            with open(lib, "wb") as f:
                f.write(b"header " + radio.RX_ONLY_MARKER + b" tail")
            with mock.patch.object(radio, "LIB_GLOBS", []), \
                 mock.patch.dict(os.environ, {"LD_LIBRARY_PATH": d}):
                ok, msg = radio.check_rx_only_lib()
                self.assertTrue(ok, msg)

            with open(lib, "wb") as f:
                f.write(b"stock unpatched libhackrf")
            with mock.patch.object(radio, "LIB_GLOBS", []), \
                 mock.patch.dict(os.environ, {"LD_LIBRARY_PATH": d}):
                ok, msg = radio.check_rx_only_lib()
                self.assertFalse(ok)
                self.assertIn("stock", msg)


if __name__ == "__main__":
    unittest.main()
