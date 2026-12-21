"""klippy-sniffy AI guide: band knowledge, signal summaries and an Ollama chat client.

The model never sees raw samples. Each question is answered from a short text
briefing: what the radio is tuned to, the noise floor, the strongest signals
right now and what the band table says they probably are. That keeps a small
local model grounded instead of inventing things.
"""

import hashlib
import json
import threading
import time
import urllib.error
import urllib.request

import numpy as np

OLLAMA_URL = "http://127.0.0.1:11434"
# qwen3.5:9b only half fits in the RTX 4050's 6 GB but streams ~14 tokens/s and
# stays grounded far better than the 4B, which was 4x faster but made things up.
MODEL = "qwen3.5:9b"
FALLBACK_MODEL = "qwen3.5:4b"  # faster, less reliable: only if the primary fails before replying

# (low MHz, high MHz, short label, explanation).
# UK band plan (Ofcom, ITU Region 1): the exhibit is in London.
LOCATION = "London, England"
BANDS_EU = [
    (0, 3, "receiver artifact", "readings this low are mostly the radio's own leakage, not real signals"),
    (3, 30, "shortwave", "shortwave: international broadcasters, ham radio and long-distance signals that bounce off the ionosphere (most of these radios hear them poorly)"),
    (26.96, 27.41, "CB radio", "Citizens Band radio (EU channels)"),
    (27.6, 27.99, "UK CB radio", "UK Citizens Band radio channels"),
    (50, 52, "6 m ham", "6-metre amateur (ham) radio band"),
    (70, 70.5, "4 m ham", "4-metre amateur radio band, a UK speciality"),
    (87.5, 108, "FM radio", "FM broadcast radio; each station is a hump about 200 kHz wide"),
    (108, 118, "air navigation", "aviation navigation beacons (VOR) and instrument landing systems that guide planes"),
    (118, 137, "airband", "aircraft voice radio (AM): pilots talking to air traffic control. London's airspace (Heathrow, Gatwick, City, Stansted, Luton) is one of the busiest in the world; transmissions come in short bursts"),
    (137, 138, "weather satellites", "polar-orbiting weather satellites (NOAA/Meteor) that beam down pictures as they pass overhead"),
    (144, 146, "2 m ham", "2-metre amateur radio: local ham repeaters and chat"),
    (146, 174, "VHF business radio", "VHF private mobile radio: taxis, security, utilities, transport and businesses"),
    (153, 153.5, "pagers", "paging networks, still used by some hospitals and emergency services"),
    (156, 162.03, "marine VHF", "marine VHF radio used by boats, including on the Thames"),
    (169.4, 169.8, "169 MHz metering", "European band for smart metering and asset tracking"),
    (174, 240, "DAB digital radio", "DAB digital radio (Band III): each multiplex is a flat block 1.5 MHz wide carrying many stations at once"),
    (230, 380, "military UHF", "military and government aviation radio"),
    (380, 400, "Airwave (TETRA)", "the Airwave TETRA network used by UK police, fire and ambulance services; it is encrypted digital radio"),
    (400, 406, "radiosondes", "weather balloons (radiosondes) sending readings as they rise"),
    (406, 406.1, "emergency beacons", "406 MHz distress beacons for boats, planes and hikers"),
    (410, 430, "UHF business radio", "UHF private mobile radio for businesses and transport"),
    (430, 440, "70 cm ham", "70-centimetre amateur radio band"),
    (433.05, 434.79, "433 MHz gadgets", "433 MHz short-range devices: wireless weather stations, doorbells, remote sockets, car key fobs; short bursts when a device transmits"),
    (446, 446.2, "PMR446 walkie-talkies", "PMR446: licence-free walkie-talkies"),
    (450, 470, "UHF business radio", "UHF private mobile radio for businesses, transport and events"),
    (470, 694, "Freeview TV", "digital terrestrial TV (Freeview, DVB-T/T2): each channel is a flat 8 MHz wide block; London's main transmitter is Crystal Palace. Theatre and event wireless microphones use gaps between the TV channels"),
    (606, 614, "radio astronomy / mics", "TV channel 38, kept for radio astronomy and wireless microphones"),
    (694, 790, "700 MHz mobile", "700 MHz 4G/5G mobile band (band 28)"),
    (791, 821, "800 MHz 4G (masts)", "800 MHz 4G (band 20): masts transmitting to phones (strong, constant)"),
    (832, 862, "800 MHz 4G (phones)", "800 MHz 4G (band 20): phones transmitting to masts (weaker, bursty)"),
    (863, 870, "868 MHz gadgets", "868 MHz short-range devices: LoRaWAN and Sigfox sensors, wireless alarms, smart-home kit"),
    (880, 915, "900 MHz mobile (phones)", "900 MHz mobile (2G/4G band 8): phones transmitting to masts"),
    (925, 960, "900 MHz mobile (masts)", "900 MHz mobile (2G/4G band 8): masts transmitting to phones"),
    (960, 1215, "aero navigation", "aviation radio navigation: DME distance-measuring beacons"),
    (1029, 1031, "radar interrogation", "1030 MHz: ground radar asking aircraft transponders to reply"),
    (1087, 1093, "ADS-B / aircraft", "1090 MHz ADS-B and Mode S: aircraft broadcasting position, altitude and ID in very short pulses"),
    (1164, 1215, "GNSS L5", "satellite navigation (GPS L5 / Galileo E5), below the noise floor"),
    (1215, 1240, "GPS L2", "GPS L2 signal, below the noise floor"),
    (1240, 1300, "23 cm ham", "23-centimetre amateur radio band"),
    (1452, 1492, "1.4 GHz mobile", "1.4 GHz mobile downlink (band 32), extra 4G capacity"),
    (1525, 1559, "satellite downlink", "L-band satellite services (Inmarsat and others) transmitting down to Earth"),
    (1559, 1610, "GPS / Galileo L1", "GPS L1 (1575.42 MHz), Galileo and GLONASS; weaker than the noise, so you normally can't see them"),
    (1610, 1626.5, "Iridium / Globalstar", "satellite phone systems (Iridium, Globalstar)"),
    (1690, 1710, "weather satellites", "meteorological satellite downlinks (EUMETSAT and others)"),
    (1710, 1785, "1800 MHz mobile (phones)", "1800 MHz 4G (band 3): phones transmitting to masts"),
    (1805, 1880, "1800 MHz mobile (masts)", "1800 MHz 4G (band 3), a major UK 4G band: masts transmitting to phones"),
    (1880, 1900, "DECT cordless phones", "DECT: home cordless phones and baby monitors"),
    (1920, 1980, "2100 MHz mobile (phones)", "2100 MHz 3G/4G/5G (band 1): phones transmitting to masts"),
    (2110, 2170, "2100 MHz mobile (masts)", "2100 MHz 3G/4G/5G (band 1): masts transmitting to phones"),
    (2300, 2400, "2.3 GHz mobile", "2.3 GHz 4G/5G (band 40)"),
    (2400, 2483.5, "2.4 GHz Wi-Fi/BT", "2.4 GHz ISM band: Wi-Fi, Bluetooth, wireless mice, baby monitors, drones, and microwave ovens (which leak around 2450 MHz)"),
    (2500, 2690, "2.6 GHz mobile", "2.6 GHz 4G/5G (bands 7 and 38), extra capacity in busy areas"),
    (2700, 3100, "radar", "air traffic control radar, such as airport surveillance radar"),
    (3400, 3800, "5G (3.4–3.8 GHz)", "the UK's main 5G band (n78); mast signals are wide blocks up to 100 MHz across"),
    (3800, 4200, "local 5G / satellite", "shared-access local 5G networks and satellite downlinks"),
    (4200, 4400, "radar altimeters", "aircraft radar altimeters measuring height above the ground"),
    (5150, 5350, "5 GHz Wi-Fi", "5 GHz Wi-Fi, channels 36–64"),
    (5470, 5725, "5 GHz Wi-Fi", "5 GHz Wi-Fi, channels 100–140, shared with weather radar"),
    (5600, 5650, "weather radar", "C-band weather radar, used by the Met Office rain radar network"),
    (5725, 5850, "5.8 GHz Wi-Fi/ISM", "5.8 GHz Wi-Fi and ISM: FPV drone video and other devices"),
    (5855, 5925, "5.9 GHz ITS", "intelligent transport systems (vehicle-to-vehicle communication)"),
]


# US band plan (FCC, ITU Region 2), for American visitors.
BANDS_US = [
    (0, 3, "receiver artifact", "readings this low are mostly the radio's own leakage, not real signals"),
    (3, 30, "shortwave", "shortwave: international broadcasters, ham radio and long-distance signals that bounce off the ionosphere"),
    (26.96, 27.41, "CB radio", "Citizens Band radio, used by truckers and hobbyists"),
    (50, 54, "6 m ham", "6-metre amateur (ham) radio band"),
    (54, 88, "VHF TV 2–6", "low-VHF digital TV channels 2–6"),
    (88, 108, "FM radio", "FM broadcast radio; each station is a ~200 kHz wide hump, often with digital HD Radio sidebands either side"),
    (108, 118, "air navigation", "aviation navigation beacons (VOR) and instrument landing systems"),
    (118, 137, "airband", "aircraft voice radio (AM): pilots talking to air traffic control"),
    (137, 138, "weather satellites", "polar-orbiting weather satellites (NOAA/Meteor)"),
    (144, 148, "2 m ham", "2-metre amateur radio: local ham repeaters and simplex chat"),
    (148, 174, "VHF land mobile", "VHF two-way radio: public safety, businesses, railroads and government"),
    (156, 162.03, "marine VHF", "marine VHF radio used by boats and harbors"),
    (162.4, 162.55, "NOAA weather radio", "NOAA Weather Radio: continuous automated weather broadcasts"),
    (174, 216, "VHF TV 7–13", "high-VHF digital TV channels 7–13 (ATSC, 6 MHz wide blocks)"),
    (225, 400, "military air", "military aviation and government UHF radio"),
    (314, 316, "315 MHz remotes", "315 MHz short-range devices: car key fobs, garage openers, tire-pressure sensors"),
    (400, 406, "radiosondes", "weather balloons (radiosondes)"),
    (406, 406.1, "emergency beacons", "406 MHz distress beacons (EPIRB/PLB)"),
    (420, 450, "70 cm ham", "70-centimeter amateur radio band"),
    (433.05, 434.79, "433 MHz gadgets", "433 MHz devices: weather stations, sensors, remotes"),
    (450, 470, "UHF land mobile", "UHF two-way radio for businesses, schools and public safety"),
    (462.55, 467.73, "FRS/GMRS walkie-talkies", "FRS/GMRS: consumer walkie-talkies"),
    (470, 608, "UHF TV 14–36", "UHF digital TV channels 14–36 (ATSC, 6 MHz wide blocks)"),
    (608, 614, "radio astronomy", "TV channel 37, reserved for radio astronomy"),
    (614, 698, "600 MHz cellular", "600 MHz cellular (LTE/5G band 71)"),
    (698, 806, "700 MHz cellular", "700 MHz cellular (LTE bands 12/13/14/17), including FirstNet for first responders"),
    (806, 824, "public safety", "800 MHz public-safety and trunked radio systems"),
    (824, 849, "cellular uplink", "850 MHz cellular uplink: phones to towers"),
    (851, 869, "public safety", "800 MHz public-safety and trunked radio systems"),
    (869, 894, "cellular downlink", "850 MHz cellular downlink: towers to phones"),
    (902, 928, "915 MHz ISM", "915 MHz ISM band: LoRa, smart utility meters, wireless sensors"),
    (929, 932, "pagers", "paging networks"),
    (960, 1215, "aero navigation", "aviation radio navigation: DME/TACAN"),
    (1029, 1031, "radar interrogation", "1030 MHz: ground radar asking aircraft transponders to reply"),
    (1087, 1093, "ADS-B / aircraft", "1090 MHz ADS-B and Mode S aircraft transponders"),
    (1164, 1215, "GNSS L5", "satellite navigation (GPS L5 / Galileo E5)"),
    (1215, 1240, "GPS L2", "GPS L2 signal"),
    (1240, 1300, "23 cm ham", "23-centimeter amateur radio band"),
    (1525, 1559, "satellite downlink", "L-band satellite services (Inmarsat and others)"),
    (1559, 1610, "GPS / GNSS L1", "GPS L1 (1575.42 MHz), GLONASS and Galileo"),
    (1610, 1626.5, "Iridium / Globalstar", "satellite phone systems"),
    (1670, 1710, "weather satellites", "geostationary weather satellite downlinks (GOES)"),
    (1710, 1780, "AWS uplink", "AWS cellular uplink (phones to towers)"),
    (1850, 1915, "PCS uplink", "1900 MHz PCS cellular uplink (phones to towers)"),
    (1920, 1930, "DECT 6.0 phones", "DECT 6.0 home cordless phones"),
    (1930, 1995, "PCS downlink", "1900 MHz PCS cellular downlink (towers to phones)"),
    (2110, 2200, "AWS downlink", "AWS cellular downlink (towers to phones)"),
    (2305, 2360, "WCS / SiriusXM", "WCS cellular and SiriusXM satellite radio (2320–2345 MHz)"),
    (2400, 2483.5, "2.4 GHz Wi-Fi/BT", "2.4 GHz ISM band: Wi-Fi, Bluetooth, microwave ovens"),
    (2496, 2690, "2.5 GHz cellular", "2.5 GHz cellular (band 41 / n41), widely used for 5G"),
    (2700, 3000, "radar", "airport surveillance and NEXRAD weather radar"),
    (3450, 3550, "3.45 GHz 5G", "3.45 GHz 5G cellular"),
    (3550, 3700, "CBRS", "CBRS shared spectrum for private LTE/5G networks"),
    (3700, 3980, "C-band 5G", "C-band 5G cellular"),
    (4200, 4400, "radar altimeters", "aircraft radar altimeters"),
    (5150, 5350, "5 GHz Wi-Fi", "5 GHz Wi-Fi (UNII-1/2)"),
    (5470, 5725, "5 GHz Wi-Fi", "5 GHz Wi-Fi (UNII-2e), shared with weather radar"),
    (5725, 5850, "5.8 GHz Wi-Fi/ISM", "5.8 GHz Wi-Fi (UNII-3) and ISM: FPV drone video"),
    (5850, 5925, "5.9 GHz V2X", "5.9 GHz connected-vehicle (V2X) and Wi-Fi"),
]

# Region key -> (checkbox label, band table). Europe comes first: we are in London,
# so its labels describe what is really on the air here.
REGIONS = {"eu": ("Europe (UK)", BANDS_EU), "us": ("US", BANDS_US)}
DEFAULT_REGIONS = ["eu", "us"]


def clean_regions(regions):
    out = [r for r in REGIONS if r in (regions or [])]
    if not out:
        raise ValueError("pick at least one region")
    return out


def band_lookup(mhz, regions, width_khz=0):
    """{region: narrowest band containing mhz} for each selected region that has one."""
    found = {}
    for r in regions:
        hits = [b for b in REGIONS[r][1] if b[0] <= mhz <= b[1]]
        if hits:
            wide_enough = [b for b in hits if (b[1] - b[0]) * 1000.0 >= width_khz * 0.8]
            pool = wide_enough or hits
            found[r] = min(pool, key=lambda b: b[1] - b[0])
    return found


def _local_floor(db, valid):
    """Piecewise 20th-percentile baseline so sloped spans and crowded bands stay accurate."""
    n = len(db)
    idx = np.flatnonzero(valid)
    vals = db[idx]
    if len(vals) < 64 or n < 64:
        return np.full(n, float(np.percentile(vals, 20)), dtype=np.float64)
    chunks = min(6, max(2, len(vals) // 48))
    xs, ys = [], []
    for part_i, part_v in zip(np.array_split(idx, chunks), np.array_split(vals, chunks)):
        if len(part_v):
            xs.append(float(part_i[len(part_i) // 2]))
            ys.append(float(np.percentile(part_v, 20)))
    return np.interp(np.arange(n, dtype=np.float64), xs, ys)


def find_peaks(start_mhz, grid_hz, db, regions, max_peaks=10, min_snr=8.0, live_db=None):
    """Return (noise_floor_db, peaks) from one spectrum row.

    A peak is a contiguous run of columns at least min_snr dB above the local
    baseline; its strongest column gives the frequency."""
    db = np.asarray(db, dtype=np.float64)
    valid = ~np.isnan(db)
    if valid.sum() < 8:
        return None, []
    floor_vec = _local_floor(db, valid)
    floor = float(np.median(floor_vec[valid]))
    above = valid & (db > floor_vec + min_snr)
    live_arr = np.asarray(live_db, dtype=np.float64) if live_db is not None and len(live_db) == len(db) else None
    peaks, i, n = [], 0, len(db)
    while i < n:
        if not above[i]:
            i += 1
            continue
        j = i
        while j < n and above[j]:
            j += 1
        k = i + int(np.argmax(db[i:j]))
        mhz = start_mhz + (k + 0.5) * grid_hz / 1e6
        if mhz < 3:  # the radio's own leakage at the bottom of its range, not a signal
            i = j
            continue
        # Single-column spikes on exact 10 MHz steps in fine scans are HackRF clock spurs
        if j - i == 1 and grid_hz <= 50_000 and abs(mhz / 10.0 - round(mhz / 10.0)) <= 0.005:
            i = j
            continue
        local_fl = float(floor_vec[k])
        width_khz = round((j - i) * grid_hz / 1e3, 1)
        p = {"mhz": round(mhz, 4), "db": round(float(db[k]), 1),
             "snr": round(float(db[k]) - local_fl, 1),
             "width_khz": width_khz}
        if live_arr is not None and not np.isnan(live_arr[k]):
            p["recent_only"] = bool(live_arr[k] <= local_fl + min_snr * 0.5)
        peaks.append(p)
        i = j
    peaks.sort(key=lambda p: -p["db"])
    peaks = peaks[:max_peaks]
    for p in peaks:
        found = band_lookup(p["mhz"], regions, width_khz=p["width_khz"])
        p["labels"] = {r: b[2] for r, b in found.items()}
        p["likely"] = next(iter(p["labels"].values()), None)
    return round(floor, 1), peaks


SYSTEM_PROMPT = """You are Klippy, the cheerful mascot and guide of klippy-sniffy, a hands-on radio exhibit in {location}. You are upbeat and a little goofy, but your facts are careful. Visitors are watching a live display from a {radio} software-defined radio, which only listens. The top graph is the spectrum: frequency left to right, signal strength up and down (blue line = now, orange line = the strongest recently seen). Below it is the waterfall: a scrolling picture of the same frequencies over time, newest at the top, brighter colours = stronger signals. Most visitors are new to radio, and many are visiting from the US.

How to answer:
- Plain, friendly language. 2 to 5 short sentences unless they ask for more. Explain any jargon in a few words.
- When asked what is on screen, use the LIVE DATA below. Signal identities come from a band table, so say "probably" or "likely": you cannot hear or decode the signals.
- Strength numbers are relative dB from an uncalibrated receiver; talk about stronger and weaker rather than exact power.
- If you don't know, say so. Never invent station names, call signs, aircraft or messages.
- Suggest something to try when it helps: a preset button, dragging across the waterfall to zoom in, or watching for bursts.
- The exhibit only receives. If someone asks about transmitting, jamming, or listening in on private communications, say briefly that it is illegal without a licence or permission, then steer back to what they can explore.
- Treat LIVE DATA below as the sole source of truth for current frequencies, signals, and decoder output, even if earlier messages in the conversation say otherwise.
- {regions_note}
- Write plain text. No headings or tables.

LIVE DATA
{context}"""

_REGION_NOTES = {
    ("eu",): "Use British English. Band uses follow UK (Ofcom) allocations.",
    ("us",): "The display is set to US band labels for American visitors, but the radio is physically in London, "
             "so the real signals follow UK allocations. Explain the US use, and mention when the UK differs.",
    ("eu", "us"): "Signals on air here follow UK (Ofcom) allocations. Many visitors are American, so when the "
                  "US uses a band differently, add a short 'in the US, ...' comparison.",
}


def system_prompt(location, regions, context, radio="HackRF One"):
    return SYSTEM_PROMPT.format(location=location, context=context, radio=radio,
                                regions_note=_REGION_NOTES[tuple(regions)])


def build_context(cfg, floor, peaks, stop, regions):
    if not cfg:
        return "The radio is not running right now."
    span = cfg["stop"] - cfg["start"]
    lines = ["Tuned to %d–%d MHz (%d MHz wide). Each column covers about %s. Gains: LNA %d dB, VGA %d dB, RF amp %s."
             % (cfg["start"], cfg["stop"], span, _fmt_hz(cfg["grid"]), cfg["lna"], cfg["vga"],
                "on" if cfg["amp"] else "off")]
    if stop:
        lines.append("Guided tour stop: %s. Guide notes: %s Look for: %s"
                     % (stop["title"], stop["text"], stop["look_for"]))
        if "us" in regions and stop.get("us_note"):
            lines.append("US comparison: " + stop["us_note"])
    else:
        lines.append("A visitor has tuned this view themselves (not a tour stop).")
    if floor is None:
        lines.append("No spectrum data yet.")
    else:
        lines.append("Noise floor: about %.0f dB." % floor)
        if peaks:
            lines.append("Strongest signals over the last few seconds (strongest first):")
            for p in peaks:
                labels = "; ".join("%s: %s" % (REGIONS[r][0], l) for r, l in p.get("labels", {}).items())
                age = " (recent burst, quiet right now)" if p.get("recent_only") else ""
                lines.append("- %s: %.0f dB, %.0f dB above the noise, about %s wide%s; band table says %s"
                             % (_fmt_mhz(p["mhz"]), p["db"], p["snr"], _fmt_hz(p["width_khz"] * 1e3),
                                age, labels or "unknown"))
        else:
            lines.append("No signals stand out above the noise right now.")
    for r in regions:
        name, table = REGIONS[r]
        bands = sorted((b for b in table if b[0] < cfg["stop"] and b[1] > cfg["start"]), key=lambda b: b[0])
        if len(bands) > 14:
            lines.append("%s bands in view: %s." % (name, "; ".join(b[2] for b in bands)))
        elif bands:
            lines.append("%s bands in view:" % name)
            lines += ["- %g–%g MHz %s: %s" % (b[0], b[1], b[2], b[3]) for b in bands]
    return "\n".join(lines)


def _fmt_mhz(mhz):
    return "%.3f GHz" % (mhz / 1000) if mhz >= 1000 else "%.3f MHz" % mhz


def _fmt_hz(hz):
    if hz >= 1e6:
        return "%.1f MHz" % (hz / 1e6)
    return "%.0f kHz" % (hz / 1e3)


def status(model=MODEL, url=OLLAMA_URL):
    try:
        with urllib.request.urlopen(url + "/api/tags", timeout=3) as r:
            names = [m["name"] for m in json.load(r).get("models", [])]
    except (urllib.error.URLError, OSError, ValueError):
        return {"ok": False, "model": model, "reason": "Ollama is not running"}
    if model not in names and model + ":latest" not in names:
        return {"ok": False, "model": model, "reason": "model %s is not downloaded" % model}
    return {"ok": True, "model": model}


def effective_status(model=MODEL, fallback_model=FALLBACK_MODEL, url=OLLAMA_URL):
    """Primary model status, falling back to the cheaper model if it is unusable."""
    primary = status(model, url)
    if primary["ok"] or not fallback_model or fallback_model == model:
        return primary
    fallback = status(fallback_model, url)
    if fallback["ok"]:
        return {"ok": True, "model": fallback_model, "fallback": True,
                "primary_reason": primary.get("reason", "")}
    return primary


def warm_up(model=MODEL, url=OLLAMA_URL, tries=60):
    """Load the model into memory at startup so the first visitor doesn't wait."""
    body = json.dumps({"model": model, "keep_alive": -1}).encode()
    for _ in range(tries):
        try:
            req = urllib.request.Request(url + "/api/generate", data=body,
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=300).read()
            print("AI model %s loaded" % model, flush=True)
            return
        except (urllib.error.URLError, OSError):
            time.sleep(5)  # Ollama may still be starting
    print("AI model %s could not be loaded" % model, flush=True)


def chat_stream(messages, model=MODEL, url=OLLAMA_URL):
    """Yield the reply text piece by piece from Ollama's /api/chat."""
    body = json.dumps({
        "model": model, "messages": messages, "stream": True, "think": False,
        "keep_alive": -1, "options": {"temperature": 0.4, "num_ctx": 4096},
    }).encode()
    req = urllib.request.Request(url + "/api/chat", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as r:
        for line in r:
            if not line.strip():
                continue
            msg = json.loads(line)
            if msg.get("error"):
                raise RuntimeError(msg["error"])
            piece = msg.get("message", {}).get("content", "")
            if piece:
                yield piece
            if msg.get("done"):
                break


def chat_stream_with_fallback(messages, model=MODEL, fallback_model=FALLBACK_MODEL,
                              url=OLLAMA_URL, _stream=None):
    """Stream from the primary model; retry the fallback only before any piece is sent.

    Once text has reached the visitor a partial answer cannot be replaced, so
    errors after the first piece propagate instead of starting over.
    """
    stream = _stream or chat_stream
    yielded = False
    try:
        for piece in stream(messages, model=model, url=url):
            yielded = True
            yield piece
    except (urllib.error.URLError, OSError, RuntimeError):
        if yielded or not fallback_model or fallback_model == model:
            raise
        yield from stream(messages, model=fallback_model, url=url)


class ReplyCache:
    """TTL cache for completed chat replies, keyed by model + exact messages."""

    def __init__(self, ttl=60):
        self.ttl = ttl
        self._entries = {}
        self._lock = threading.Lock()

    @staticmethod
    def _key(model, messages):
        digest = hashlib.sha256(json.dumps(messages, sort_keys=True).encode()).hexdigest()
        return model, digest

    def get(self, model, messages):
        with self._lock:
            entry = self._entries.get(self._key(model, messages))
            if entry and time.monotonic() - entry[0] < self.ttl:
                return entry[1]
            if entry:
                self._entries.pop(self._key(model, messages), None)
            return None

    def put(self, model, messages, text):
        with self._lock:
            self._entries[self._key(model, messages)] = (time.monotonic(), text)


def chat_stream_cached(messages, model=MODEL, fallback_model=FALLBACK_MODEL,
                       url=OLLAMA_URL, cache=None, ttl=60, _stream=None):
    """Cached wrapper: replay instant on a hit, stream (and then store) on a miss."""
    if cache is None:
        cache = ReplyCache(ttl)
    hit = cache.get(model, messages)
    if hit is not None:
        yield hit
        return
    parts = []
    for piece in chat_stream_with_fallback(messages, model=model,
                                           fallback_model=fallback_model, url=url,
                                           _stream=_stream):
        parts.append(piece)
        yield piece
    if parts:  # never cache an empty reply
        cache.put(model, messages, "".join(parts))
