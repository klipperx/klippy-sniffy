#!/usr/bin/env python3
"""Receive one DVB-T (Freeview) multiplex and write the MPEG
transport stream to stdout. Receive only: the flowgraph has an osmosdr *source*
and no sink that could reach the radio, and it refuses to start unless the
system libhackrf is the RX-only build (see ../rx-only).

  dvbt_rx.py --freq 490e6 [--qam 64] [--rate 2/3] [--guard 1/32] [--lna 32 --vga 30 --amp]
  dvbt_rx.py --freq 490e6 --device-args "numchan=1 soapy=0,driver=sdrplay" --gain 30

The chain is GNU Radio's own DVB-T receiver (gr-dtv), as in its dvbt_rx_8k example.
UK Freeview DVB-T multiplexes are 8k, 64-QAM, guard 1/32, code rate 2/3 or 3/4.
"""

import argparse
import os
import signal
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import radio  # noqa: E402

SAMPLE_RATE = 64e6 / 7  # the DVB-T 8 MHz channel's own sample rate (9.142857 Msps)
FFT, CARRIERS, PAYLOAD = 8192, 6817, 6048  # 8k mode


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--freq", type=float, required=True, help="channel centre in Hz")
    ap.add_argument("--qam", type=int, default=64, choices=(16, 64))
    ap.add_argument("--rate", default="2/3", choices=("1/2", "2/3", "3/4", "5/6", "7/8"))
    ap.add_argument("--guard", default="1/32", choices=("1/32", "1/16", "1/8", "1/4"))
    ap.add_argument("--lna", type=int, default=32)
    ap.add_argument("--vga", type=int, default=30)
    ap.add_argument("--amp", action="store_true")
    ap.add_argument("--device-args", default="numchan=1 hackrf=0 bias=0", help="gr-osmosdr device string")
    ap.add_argument("--gain", type=float, help="overall gain in dB, for radios other than the HackRF")
    a = ap.parse_args()

    ok, msg = radio.check_rx_only_lib()
    if not ok:
        sys.exit("refusing to open the radio: " + msg)
    try:
        kv = radio.check_osmosdr_args(a.device_args)
    except radio.TransmitRefused as e:
        sys.exit("refusing to open the radio: %s" % e)
    hackrf = "hackrf" in kv or kv.get("driver", "").lower() == "hackrf"
    if not 470e6 <= a.freq <= 862e6:
        sys.exit("DVB-T channels are between 470 and 862 MHz")

    from gnuradio import blocks, dtv, fft, gr
    from gnuradio.fft import window
    import osmosdr

    mod = {16: dtv.MOD_16QAM, 64: dtv.MOD_64QAM}[a.qam]
    rate = {"1/2": dtv.C1_2, "2/3": dtv.C2_3, "3/4": dtv.C3_4, "5/6": dtv.C5_6, "7/8": dtv.C7_8}[a.rate]
    guard = {"1/32": dtv.GI_1_32, "1/16": dtv.GI_1_16, "1/8": dtv.GI_1_8, "1/4": dtv.GI_1_4}[a.guard]
    cp = FFT // int(a.guard.split("/")[1])

    tb = gr.top_block("dvbt_rx")
    src = osmosdr.source(args=a.device_args)
    actual_rate = src.set_sample_rate(SAMPLE_RATE)
    if actual_rate and abs(actual_rate - SAMPLE_RATE) / SAMPLE_RATE > 0.005:
        print("warning: requested %.0f sps for DVB-T, radio set %.0f sps" % (SAMPLE_RATE, actual_rate),
              file=sys.stderr, flush=True)
    src.set_center_freq(a.freq)
    if hackrf:
        src.set_gain(14 if a.amp else 0, "RF")
        src.set_gain(a.lna, "IF")
        src.set_gain(a.vga, "BB")
    else:
        src.set_gain_mode(False)
        src.set_gain(a.gain if a.gain is not None else 30)
    src.set_bandwidth(8e6)

    chain = [
        src,
        dtv.dvbt_ofdm_sym_acquisition(1, FFT, CARRIERS, cp, 30),
        fft.fft_vcc(FFT, True, window.rectangular(FFT), True, 4),
        dtv.dvbt_demod_reference_signals(gr.sizeof_gr_complex, FFT, PAYLOAD, mod, dtv.NH, rate, rate,
                                         guard, dtv.T8k, 0, 0),
        dtv.dvbt_demap(PAYLOAD, mod, dtv.NH, dtv.T8k, 1),
        dtv.dvbt_symbol_deinterleaver(PAYLOAD, dtv.T8k, 0),
        dtv.dvbt_bit_inner_deinterleaver(PAYLOAD, mod, dtv.NH, dtv.T8k),
        dtv.dvbt_viterbi_decoder(mod, dtv.NH, rate, 768),
        dtv.dvbt_convolutional_deinterleaver(136, 12, 17),
        dtv.dvbt_reed_solomon_dec(2, 8, 0x11D, 255, 239, 8, 51, 8),
        dtv.dvbt_energy_descramble(8),
        blocks.file_descriptor_sink(gr.sizeof_char, sys.stdout.fileno()),
    ]
    for x, y in zip(chain, chain[1:]):
        tb.connect(x, y)

    def stop(*_):
        tb.stop()
        tb.wait()
        os._exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    tb.start()
    tb.wait()


if __name__ == "__main__":
    main()
