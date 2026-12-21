# klippy-sniffy

A receive-only software-defined radio (SDR) spectrum waterfall, guided radio tour, live signal decoders, and local AI guide (`Klippy`, backed by Ollama).

## Repository layout

- `klippy-sniffy/server.py` — HTTP + Server-Sent Events (SSE) server, sweep aggregator, and Ollama chat endpoint.
- `klippy-sniffy/index.html` — Single-page web UI (spectrum, waterfall, guided tour, decoder views, and Klippy chat).
- `klippy-sniffy/devices.py` — Linux sysfs USB SDR discovery, capabilities, gain scaling, and command builders (`HackRF`, `RTL-SDR`, `Airspy`, `Airspy HF+`, `SDRplay`; refuses TX-only/unprotected TX radios).
- `klippy-sniffy/radio.py` — Application-layer receive-only guardrails (`check_rx_only_lib`, `check_argv`, `check_soapy_args`, `check_osmosdr_args`).
- `klippy-sniffy/decoders.py` — Decoders for FM/RDS (`ffmpeg` + `redsea`), DAB (`welle-cli`), ADS-B (`readsb`), 433/868 MHz sensors (`rtl_433`), and Freeview DVB-T (`dvbt_rx.py` + `ffmpeg`).
- `klippy-sniffy/dvbt_rx.py` — GNU Radio `gr-dtv` DVB-T (8k, 64-QAM) transport stream receiver.
- `klippy-sniffy/soapy_rx.py`, `klippy-sniffy/soapy_sweep.py` — SoapySDR raw I/Q and `hackrf_sweep`-compatible sweep helpers.
- `klippy-sniffy/tour.py` — Server-driven guided tour state machine.
- `klippy-sniffy/ai.py` — UK/US band tables, local-baseline peak finder, and Ollama streaming client.
- `rx-only/` — Build/install scripts and patch (`libhackrf-rx-only.patch`) to replace system `libhackrf` with a receive-only build.

## Setup (Ubuntu / Debian)

1. Run the one-time setup script on the target machine:

   ```sh
   sudo sh rx-only/setup-runner3.sh
   ```

2. Pull the local Ollama model and enable the systemd user services (`klippy-sniffy/ollama.service` and `klippy-sniffy/klippy-sniffy.service`):

   ```sh
   ollama pull qwen3.5:9b
   ```

3. Or run the server directly:

   ```sh
   python3 klippy-sniffy/server.py --port 8080 --model qwen3.5:9b
   ```

## Quick start without Ollama

The waterfall, tour and decoders do not need the AI guide:

```sh
python3 klippy-sniffy/server.py --no-ai
```

Configuration is a JSON file (`--config`, see `klippy-sniffy/config.example.json`), `KLIPPY_*`
environment variables, or CLI flags — in that order of increasing priority. The server binds
`127.0.0.1` by default and has no authentication; use `--bind` only on a trusted network. If the
primary model fails before replying, the cheaper fallback model is tried automatically.
Recent peak snapshots are available at `GET /api/peaks/history?limit=20`.

## Transmit lockout scope and limitations

- **Library layer (`rx-only/libhackrf-rx-only.patch`)**: Refuses `hackrf_set_transceiver_mode` for non-RX modes, `hackrf_start_tx`, and `hackrf_set_clkout_enable`. `rx-only/install-libhackrf.sh` diverts the packaged `libhackrf.so.*` with `dpkg-divert` and holds `hackrf` packages.
- **App layer (`klippy-sniffy/radio.py`)**: Refuses unknown tools, TX flags on `hackrf_transfer`, unapproved `readsb --device-type` values, and non-RX SoapySDR / `gr-osmosdr` device strings, and checks `libhackrf` files on system library paths (`LD_LIBRARY_PATH`, `/lib/*`, `/usr/lib/*`, `/usr/local/lib/*`).
- **Known boundaries**: `check_rx_only_lib()` inspects shared libraries on disk; it cannot guard against statically linked binaries, direct `libusb` access, or non-RF DC bias-tee configuration outside `dvbt_rx.py`. `devices.scan_usb()` relies on Linux `/sys/bus/usb/devices/*` and lists TX-capable radios not locked out by `rx-only` as refused.

## Testing

```sh
python3 -m unittest discover -s tests -v
```
