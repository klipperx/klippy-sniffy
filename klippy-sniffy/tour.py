"""klippy-sniffy guided tour: walks the radio through a series of interesting bands.

The tour runs on the server because there is one radio: every screen shows the
same stop. When a visitor retunes by hand or asks the guide a question, the
tour holds still for a while, then carries on to the next stop.
"""

import math
import random
import threading
import time

import devices

SWEEP_FIRST = 12  # seconds of live waterfall at a stop before auto-decoding starts

# Each stop: where to tune, how long to stay, and what to tell a beginner.
# Written for London (UK / Ofcom band plan).
STOPS = [
    dict(key="full", title="The whole radio dial", start=1, stop=6000, bin=1_000_000, dwell=45,
         text="This is everything this radio ({radio}) can hear, from {lo} on the left to {hi} on the right. "
              "Radio, TV, phones, Wi-Fi, planes and satellites all share this one invisible dial, each in its own slice.",
         look_for="Bright vertical stripes are transmitters that never stop, like TV and mobile masts. "
                  "Flickering speckles are things that talk in bursts.",
         questions=["What are the brightest stripes?", "Why does the radio dial need to be shared?",
                    "What is a megahertz?"],
         us_note='The US divides the dial up differently in places: US TV channels are 6 MHz wide, phones use 600 and 850 MHz, and 915 MHz is the gadget band instead of 868.'),
    dict(key="fm", title="FM radio", start=87, stop=108, bin=20_000, dwell=60, decode="fm",
         text="This is the FM band your kitchen or car radio tunes. Each tall hump is a radio station on its own "
              "frequency, like 98.8 MHz. London has dozens of them packed in side by side.",
         look_for="Humps about 200 kHz wide. The strongest ones come from big transmitters such as "
                  "Wrotham in Kent and Crystal Palace in south London.",
         questions=["Which station is strongest?", "Why is FM clearer than AM?",
                    "Why do stations need their own frequency?"],
         us_note='US FM runs 88–108 MHz with stations on odd decimals like 98.7, and many add HD Radio digital sidebands either side.'),
    dict(key="airband", title="Pilots and air traffic control", start=118, stop=137, bin=12_500, dwell=40,
         text="Pilots and controllers talk here using AM radio. London's skies, with Heathrow, Gatwick, City, "
              "Stansted and Luton, are some of the busiest in the world, but each voice only appears while "
              "someone is speaking.",
         look_for="Short dashes that appear and vanish in the waterfall: each one is someone pressing the "
                  "talk button. The orange line remembers the recent ones.",
         questions=["Why do planes still use AM?", "Is anyone talking right now?",
                    "How far away can we hear a plane?"],
         us_note='The same band is used worldwide: pilots everywhere talk on 118–137 MHz AM, and English is the international language of aviation.'),
    dict(key="vhf", title="Hams, boats and business radio", start=144, stop=174, bin=10_000, dwell=40,
         text="A busy neighbourhood: amateur (ham) radio operators at 144–146 MHz, then two-way radios for "
              "taxis, security and transport, pagers, and marine radio used by boats on the Thames.",
         look_for="Short bursts are two-way radio conversations. Steady thin lines are often repeaters or "
                  "data links that never stop.",
         questions=["What is ham radio?", "Can we hear boats on the Thames?", "What are the short bursts?"],
         us_note='In the US, hams get 144–148 MHz, and NOAA Weather Radio broadcasts round the clock near 162.5 MHz. The UK has no equivalent.'),
    dict(key="dab", title="DAB digital radio", start=174, stop=240, bin=25_000, dwell=60, decode="dab",
         text="DAB radio doesn't give each station its own hump. Instead, a dozen or more stations are bundled "
              "together into one 'multiplex', a flat block 1.5 MHz wide.",
         look_for="Flat-topped blocks, mostly between about 210 and 230 MHz. The BBC's national multiplex "
                  "sits at 225.648 MHz (block 12B).",
         questions=["Why does DAB look like flat blocks?", "How many DAB blocks can we see?",
                    "Is DAB better than FM?"],
         us_note="The US doesn't use DAB. American digital radio is HD Radio, tucked in beside normal FM stations; this part of the dial carries VHF TV channels 7–13 there."),
    dict(key="ism433", title="433 MHz gadgets", start=430, stop=440, bin=10_000, dwell=60, decode="sensors", decode_freqs=["433.92M"],
         text="Lots of small gadgets use 433.92 MHz: wireless weather stations, doorbells, remote-control "
              "sockets and car key fobs. They wake up, send a short burst of data, and go quiet again.",
         look_for="Brief flashes near 433.9 MHz. Many weather stations report every 30–60 seconds.",
         questions=["What kinds of devices use 433 MHz?", "Did anything just transmit?",
                    "Why do gadgets only send short bursts?"],
         us_note='In the US, many car key fobs and garage openers use 315 MHz instead, though 433 MHz gadgets exist there too.'),
    dict(key="tv", title="Freeview television", start=470, stop=694, bin=100_000, dwell=60, decode="tv",
         text="Freeview TV is digital. Each channel is a block exactly 8 MHz wide, packed with several TV "
              "channels' worth of data, so it looks like a flat-topped brick rather than a peak. Most of "
              "London's comes from the Crystal Palace mast.",
         look_for="Flat plateaus 8 MHz wide. Gaps between them are used by wireless microphones in "
                  "West End theatres and at events.",
         questions=["Why do TV channels look like flat blocks?", "How many TV multiplexes can we see?",
                    "How do theatre microphones share with TV?"],
         us_note='US TV channels are 6 MHz wide rather than 8 (the ATSC standard), and the top of this range was sold to mobile networks in 2017.'),
    dict(key="celllow", title="Mobile phone masts", start=690, stop=960, bin=250_000, dwell=40,
         text="Mobile networks own big chunks of this range: 700, 800 and 900 MHz. Masts transmit all the "
              "time on wide channels, so you see broad, steady blocks. Phones reply on separate frequencies.",
         look_for="Wide bright blocks that never stop (791–821 MHz and 925–960 MHz): those are masts. "
                  "Phones talking back are much weaker and bursty.",
         questions=["Which blocks are phone masts?", "Why do masts and phones use different frequencies?",
                    "What is the difference between 4G and 5G?"],
         us_note="US networks use 600, 700 and 850 MHz here; 900 MHz isn't a mobile band in the US."),
    dict(key="ism868", title="868 MHz: sensors and smart homes", start=863, stop=870, bin=10_000, dwell=60, decode="sensors", decode_freqs=["868.3M"],
         text="A licence-free band for low-power devices: wireless burglar alarms, smart-home kit, and "
              "LoRaWAN and Sigfox sensors that can send tiny messages for kilometres on a coin-cell battery.",
         look_for="Short dots appearing at random. Some devices hop between frequencies each time.",
         questions=["What is LoRa?", "Did a sensor just transmit?", "How can a sensor last years on a battery?"],
         us_note='Americans use 902–928 MHz for the same kinds of devices: LoRa sensors and smart utility meters.'),
    dict(key="adsb", title="Aeroplanes saying where they are", start=1080, stop=1100, bin=50_000, dwell=60, decode="adsb",
         text="Aircraft broadcast their position, altitude and ID on 1090 MHz many times a second (ADS-B). "
              "Over London there are usually dozens of planes in range at once.",
         look_for="A peak at 1090 MHz that flickers. Each message lasts only 120 microseconds, far shorter "
                  "than one sweep, so we catch them in passing.",
         questions=["How do flight-tracking websites work?", "Is there a plane nearby?",
                    "Why are the messages so short?"],
         us_note='Identical worldwide: aircraft everywhere broadcast ADS-B on 1090 MHz.'),
    dict(key="gps", title="GPS: hiding under the noise", start=1560, stop=1590, bin=50_000, dwell=35,
         text="GPS and Galileo satellites transmit at 1575.42 MHz from over 20,000 km away. By the time the "
              "signal arrives it is weaker than the background noise, so you can't see it at all.",
         look_for="Nothing! That is the point. Satnav receivers dig the signal out of the noise using clever "
                  "maths and a known code from each satellite.",
         questions=["How can GPS work if we can't see it?", "How far away are the satellites?",
                    "Why is the screen empty here?"],
         us_note="Same satellites, same frequency, everywhere on Earth. GPS is run by the US Space Force; Galileo is Europe's own system."),
    dict(key="cellhigh", title="More mobile bands", start=1710, stop=2200, bin=500_000, dwell=35,
         text="Higher-frequency mobile bands carry more data but don't reach as far, so London has masts on "
              "rooftops everywhere. The 1800 MHz band is one of the UK's main 4G bands.",
         look_for="Steady wide blocks at 1805–1880 MHz and 2110–2170 MHz are masts. DECT home cordless "
                  "phones sit in between, at 1880–1900 MHz.",
         questions=["Why do higher frequencies carry more data?", "Which of these blocks are strongest?",
                    "What are DECT phones?"],
         us_note='US carriers use 1900 MHz PCS (1930–1995 MHz) and AWS (2110–2200 MHz) here, and US DECT 6.0 cordless phones sit at 1920–1930 MHz.'),
    dict(key="fiveg", title="5G", start=3400, stop=3800, bin=1_000_000, dwell=35,
         text="This is the UK's main 5G band. Each network gets a wide slice of up to 100 MHz, which is why "
              "5G can be so fast, but these frequencies don't travel as far or go through walls as well.",
         look_for="Very wide blocks of activity, each belonging to a different mobile network.",
         questions=["Why is 5G faster?", "Which networks are using this band?", "Is 5G dangerous?"],
         us_note='US mid-band 5G is spread across 2.5 GHz, 3.45 GHz, CBRS (3.55–3.7 GHz) and C-band (3.7–3.98 GHz).'),
    dict(key="wifi24", title="Wi-Fi, Bluetooth and microwave ovens", start=2400, stop=2500, bin=100_000, dwell=45,
         text="The 2.4 GHz band is a free-for-all: Wi-Fi, Bluetooth, wireless mice, drones, and even microwave "
              "ovens, which leak a little energy at about 2.45 GHz.",
         look_for="Wi-Fi shows up as bursts about 20 MHz wide. Bluetooth is lots of narrow dots hopping "
                  "everywhere. A running microwave makes a big messy smear.",
         questions=["Which bursts are Wi-Fi?", "Why does a microwave oven show up here?",
                    "How does Bluetooth avoid crashing into Wi-Fi?"],
         us_note='Works the same in the US, except the US uses Wi-Fi channels 1–11 while Europe allows 1–13.'),
    dict(key="wifi5", title="5 GHz Wi-Fi", start=5150, stop=5900, bin=1_000_000, dwell=40,
         text="Newer Wi-Fi uses the 5 GHz band, which has more room and less clutter but doesn't pass "
              "through walls as well. It shares space with the Met Office's rain radar.",
         look_for="Wide bursts of activity where nearby routers and laptops are busy.",
         questions=["Why is 5 GHz Wi-Fi faster?", "Why doesn't 5 GHz go through walls as well?",
                    "Are there Wi-Fi networks near us?"],
         us_note='Very similar in the US, which opened the 5.8 GHz channels to Wi-Fi earlier than the UK did.'),
]

PUBLIC_FIELDS = ("key", "title", "text", "look_for", "us_note", "questions", "start", "stop")


def _mhz_words(mhz):
    if mhz >= 1000:
        return "%s GHz (%s MHz)" % (("%.1f" % (mhz / 1000)).rstrip("0").rstrip("."), format(int(mhz), ","))
    return "%s MHz" % format(mhz, ",") if mhz == int(mhz) else "%g MHz" % mhz


class Tour:
    def __init__(self, sweeper, gains, idle_resume=120, ask_hold=90):
        self.sw = sweeper
        self.gains = gains  # lna/vga/amp to restore at every stop
        self.idle_resume = idle_resume
        self.ask_hold = ask_hold
        self.cond = threading.Condition()
        self.idx = 0
        self.need_apply = True
        self.on_stop = False      # is the radio showing the tour's stop right now?
        self.hold_until = None    # None = running, math.inf = paused by hand, else a timestamp
        self.decoding = False     # a visitor started a decoder by hand
        self.decoders = None      # set by the server
        self.auto_decode = True   # decode something at stops that have a decoder
        self.decode_at = None     # when this stop's auto-decode starts
        self.ends_at = 0.0

    # ---- state for the browser and the AI ---------------------------------
    def state(self):
        with self.cond:
            now = time.time()
            stop = STOPS[self.idx]
            if self.hold_until is None:
                held = None
            elif self.hold_until == math.inf:
                held = "manual"
            else:
                held = max(0, round(self.hold_until - now))
            pub = {k: stop[k] for k in PUBLIC_FIELDS}
            pub["text"] = self._fill(pub["text"])
            return {
                "index": self.idx, "total": len(STOPS), "on_stop": self.on_stop,
                "stop": pub, "dwell": stop["dwell"],
                "remaining": max(0, round(self.ends_at - now)) if held is None else None,
                "held": held, "decoding": self.decoding,
            }

    def current_stop(self):
        """The stop being shown, or None if a visitor has retuned."""
        with self.cond:
            if not self.on_stop:
                return None
            stop = dict(STOPS[self.idx])
            stop["text"] = self._fill(stop["text"])
            return stop

    # ---- which radio ---------------------------------------------------------
    def _fill(self, text):
        dev = self.sw.device
        lo, hi = (dev["min_mhz"], dev["max_mhz"]) if dev else (1, 6000)
        return text.format(radio=dev["model"] if dev else "no radio plugged in", lo=_mhz_words(lo), hi=_mhz_words(hi))

    def _fits(self, stop):
        dev = self.sw.device
        return not dev or (stop["start"] < dev["max_mhz"] and stop["stop"] > dev["min_mhz"])

    def _step(self, d):
        """Move to the next (d=1) or previous (d=-1) stop this radio can tune."""
        n = len(STOPS)
        for _ in range(n):
            self.idx = (self.idx + d) % n
            if self._fits(STOPS[self.idx]):
                return

    def radio_changed(self):
        with self.cond:
            if not self._fits(STOPS[self.idx]):
                self._step(1)
            self.need_apply = True
            self.decode_at = None
            self.cond.notify_all()
        self._announce()

    # ---- events -------------------------------------------------------------
    def user_retuned(self):
        with self.cond:
            self.on_stop = False
            self._hold(self.idle_resume)
        self._announce()

    def user_asked(self):
        with self.cond:
            self._hold(self.ask_hold)
        self._announce()

    def hold_for_decoder(self):
        with self.cond:
            self.decoding = True
            self.on_stop = False
            self.hold_until = math.inf
            self.cond.notify_all()
        self._announce()

    def release_decoder(self, hold=True):
        with self.cond:
            self.decoding = False
            self.hold_until = None
            if hold:
                self._hold(self.idle_resume)
            else:
                self._step(1)
                self.need_apply = True
                self.cond.notify_all()
        self._announce()

    def control(self, action):
        with self.cond:
            n = len(STOPS)
            if action in ("next", "prev"):
                self._step(1 if action == "next" else -1)
                self.hold_until = None
                self.need_apply = True
            elif action == "pause":
                self.hold_until = math.inf
            elif action == "resume":
                if not self.on_stop:
                    self._step(1)
                    self.need_apply = True
                else:  # stay here, but restart this stop's timer
                    self.ends_at = time.time() + STOPS[self.idx]["dwell"]
                self.hold_until = None
            else:
                raise ValueError("unknown tour action %r" % action)
            self.cond.notify_all()
        self._announce()

    def _hold(self, secs):
        if self.hold_until != math.inf:
            self.hold_until = max(self.hold_until or 0, time.time() + secs)
        self.cond.notify_all()

    def _announce(self):
        self.sw.broadcast("tour", self.state())

    # ---- main loop ----------------------------------------------------------
    def run(self):
        while True:
            auto = None
            with self.cond:
                now = time.time()
                if self.hold_until is not None:
                    if now < self.hold_until:
                        self.cond.wait(timeout=min(self.hold_until - now, 5))
                        continue
                    self.hold_until = None  # hold ran out: carry on with the next stop
                    self._step(1)
                    self.need_apply = True
                if not self.need_apply:
                    if self.decode_at is not None and now >= self.decode_at and self.on_stop:
                        self.decode_at = None
                        auto = STOPS[self.idx]
                    elif now >= self.ends_at:
                        self._step(1)
                        self.need_apply = True
                    else:
                        wake = self.ends_at if self.decode_at is None else min(self.ends_at, self.decode_at)
                        self.cond.wait(timeout=max(0.05, wake - now))
                        continue
                if auto is None:
                    self.need_apply = False
                    self.decode_at = None
                    stop = STOPS[self.idx]
            if auto is not None:
                self._start_auto(auto)
                continue
            if self.decoders:
                self.decoders.stop_auto()  # this stop's decoding is over
            try:
                self.sw.configure(start=stop["start"], stop=stop["stop"], bin=stop["bin"], **self.gains)
            except Exception as e:  # keep the tour alive whatever happens
                print("tour: could not tune to %s: %s" % (stop["key"], e), flush=True)
            with self.cond:
                # configure() takes a moment; only start the clock if nothing changed meanwhile
                if STOPS[self.idx] is stop and not self.need_apply and self.hold_until is None:
                    self.on_stop = True
                    self.ends_at = time.time() + stop["dwell"]
                    dev = self.sw.device
                    can = dev and not devices.decoders_for(dev).get(stop.get("decode") or "")
                    if stop.get("decode") and can and self.auto_decode and self.decoders:
                        self.decode_at = time.time() + SWEEP_FIRST
            self._announce()

    # ---- auto-decoding --------------------------------------------------------
    def _start_auto(self, stop):
        """Pick something on screen at random and decode it for the rest of this stop."""
        try:
            self.decoders.start(stop["decode"], auto=True, **self._pick(stop))
        except Exception as e:
            print("tour: auto-decode at %s failed: %s" % (stop["key"], e), flush=True)

    def _pick(self, stop):
        kind = stop["decode"]
        cfg, pk = self.sw.config, self.sw.peaks
        fresh = cfg and pk.get("g") == cfg.get("gen")
        peaks = (pk.get("peaks") or []) if fresh else []
        if kind == "fm":
            # real stations are wide; single narrow spikes are the radio's own spurs
            # weak ones are just hiss, so choose among the strongest few
            best = {}
            for p in peaks:
                if 87.5 <= p["mhz"] <= 108 and p["width_khz"] >= 60:
                    f = round(p["mhz"], 1)
                    best[f] = max(best.get(f, -99), p["snr"])
            cands = sorted(best, key=lambda f: -best[f])[:3]
            if cands:
                f = random.choice(cands)
                return {"freq_mhz": f, "pick": "picked at random from the %d strongest stations" % len(cands)}
            return {"pick_random": True}
        if kind == "dab":
            from decoders import DAB_CHANNELS
            blocks = sorted({name for name, f in DAB_CHANNELS for p in peaks
                             if abs(p["mhz"] - f) <= 0.8 and p["width_khz"] >= 400})
            if blocks:
                b = random.choice(blocks)
                return {"channel": b, "pick": "picked at random from %d multiplexes on screen" % len(blocks)}
            return {"pick_random": True}
        if kind == "tv":
            return {"pick_random": True}
        if kind == "sensors":
            return {"freqs": stop.get("decode_freqs")}
        return {}
