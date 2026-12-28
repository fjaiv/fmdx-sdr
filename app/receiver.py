"""The receiver thread: reads IQ, produces the FFT, channelises the tuned signal,
demodulates audio and feeds MPX to redsea. Talks to the asyncio side only through
the callbacks passed in (which hop threads with call_soon_threadsafe)."""
import queue
import threading
import time
import traceback

import numpy as np
from scipy import signal

import dsp
import hdcancel
import sources

CH_RATE = 240_000      # channel / MPX rate
FM_BAND = (87.0e6, 108.0e6)   # broadcast FM: always WFM here
AUDIO_RATE = 48_000

MODES = {
    # mode: (default bw Hz, choices)
    "wfm": (200_000, [225_000, 200_000, 175_000, 150_000, 110_000, 84_000, 56_000]),
    "nfm": (12_500, [25_000, 12_500, 8_000]),
    "am": (10_000, [15_000, 10_000, 6_000]),
    "usb": (2_800, [3_500, 2_800, 2_400]),
    "lsb": (2_800, [3_500, 2_800, 2_400]),
}


class Receiver(threading.Thread):
    def __init__(self, source, rds, callbacks, cfg):
        super().__init__(daemon=True)
        self.src = source
        self.rds = rds
        self.cb = callbacks
        self.fs = int(source.rate)
        if self.fs % CH_RATE:
            raise ValueError(f"sample_rate must be a multiple of {CH_RATE} (e.g. 2400000, 1920000, 960000)")
        self.D1 = self.fs // CH_RATE
        self.block = int(self.fs * 0.05)                 # 50 ms blocks
        self.spec = dsp.Spectrum(int(cfg.get("fft_size", 2048)))
        self.fft_every = max(1, int(cfg.get("fft_divider", 2)))   # 20 blocks/s / 2 = 10 fps
        self.edge_margin = 0.06 * self.fs
        self.dc_guard = float(cfg.get("dc_guard_hz", 60_000))
        self.offset_default = float(cfg.get("tune_offset_hz", 250_000))
        self.cfg = cfg
        # the tuner's range. An R820T can't receive below 24 MHz: there the driver switches to direct
        # sampling, which only works on dongles wired for it (RTL-SDR Blog V3) or with an upconverter
        hw = cfg.get("source", "soapy") == "soapy"
        self.min_freq = float(cfg.get("min_freq_mhz", 24.0 if hw else 0.1)) * 1e6
        self.max_freq = float(cfg.get("max_freq_mhz", 1766.0 if hw else 2000.0)) * 1e6
        # RTL-SDR (R820T, 3.57 MHz IF) spur: a strong station a little more than half the sample rate
        # below the centre folds back mirrored about centre + spur_axis_hz (measured: WRVF 101.5 heard
        # on 103.5 with the centre at 103.75). Tuning picks a centre whose mirror misses the channel.
        # Other tuners don't share this IF, so the default only applies when device is an rtlsdr.
        is_rtlsdr = "rtlsdr" in cfg.get("device", "driver=rtlsdr")
        self.spur_axis = float(cfg.get("spur_axis_hz", -1_230_000 if is_rtlsdr else 0))
        self.strong = []           # [(freq_hz, strength)] strong locals, set by the server from the transmitter data
        self.cmds = queue.Queue()
        self.running = True

        self.center = float(self.src.center)
        self.freq = float(cfg.get("start_freq_mhz", 101.5)) * 1e6
        self.mode = cfg.get("start_mode", "wfm")
        self.bw = MODES[self.mode][0]
        self.force_mono = False
        self.ccc_on = False        # co-channel canceller (WFM): demodulate the weaker of two carriers
        self.ccc = None
        self.ccc_depth = 1.0
        self.nr_on = bool(cfg.get("noise_reduction", True))   # adaptive de-hiss (WFM): see dsp.NoiseReducer
        self.nr = None
        # HD-adjacent avoidance: an HD station 200 kHz away puts a digital sideband over half of this
        # channel (2-71 kHz to one side). When the spectrum shows one, filter to the clean half instead.
        self.hdadj_on = bool(cfg.get("hd_adjacent_filter", True))
        self.hdadj = 0             # -1: sideband below the tuned frequency, +1: above, 0: none
        self._hdadj_votes = 0
        self.adjf = None
        self.hdc = None            # hdcancel.SidebandCanceller: removes the sideband once locked to it
        self.hdc_prefer = True     # cancelling beats filtering here (see _hdc_choose)
        self.hdc_on = bool(cfg.get("hd_sideband_cancel", True))
        # adaptive IF bandwidth (WFM): narrow from the chosen default when a first-adjacent-channel
        # station is bleeding far enough into our own channel to actually hurt, the way a car radio's
        # selectivity varies with conditions. See _adjacent_detect.
        self.afilt_on = bool(cfg.get("adjacent_filter", False))
        self.afilt = 0                      # 0: not narrowed, else the bw currently in effect
        self._afilt_votes = 0
        self._afilt_pending = None
        self._afedge_own = None
        self._afedge_prof = None
        self.sca = None            # SCA subcarrier being listened to (Hz), or None for the main programme
        self.scad = None
        self.hd = None             # hdradio.HDRadio, attached by the server when available
        self._meas = None
        self._cap = None           # channel IQ capture in progress: {"left", "chunks", "done"}
        self._build_chain()
        self._retune_needed = True

        self.level_db = -120.0
        self.snr_db = 0.0
        self.noise_db = None       # noise floor across the tuned bandwidth, dBFS (level minus this = SNR)
        self._noise_hist = []      # (monotonic, floor) about once a second, for the usual floor at this gain
        self._fft_count = 0
        self._last_fft = None
        self.fft_seq = 0           # increments per FFT; fft_center says which window it shows
        self.fft_center = None
        self._skip_blocks = 0

    # ---- public (thread-safe) ----
    def submit(self, cmd, **kw):
        self.cmds.put((cmd, kw))

    def state(self):
        return {
            "center": self.center, "freq": self.freq, "mode": self.mode, "bw": self.bw,
            "bw_choices": MODES[self.mode][1], "mono": self.force_mono,
            "gain": getattr(self.src, "gain", None), "fs": self.fs, "ppm": getattr(self.src, "ppm", None),
            "ccc": self.ccc_on, "ccc_ok": dsp.ccc_available(), "ccc_depth": self.ccc_depth, "sca": self.sca,
            "hdadj": self.hdadj, "hdadj_on": self.hdadj_on, "nr_on": self.nr_on,
            "afilt_on": self.afilt_on, "afilt": self.afilt,
            "hdc": bool(self._cancelling()),
            "hdc_weak": bool(self.hdc and self.hdc.locked and getattr(self, "_hdc_decided", False) and not self.hdc_prefer),
            "overflows": getattr(self.src, "overflows", 0),
        }

    def last_fft(self):
        return self._last_fft

    # ---- internals ----
    # widest filter: the channel stage passes +-112.5 kHz flat and is >55 dB down by 127.5 kHz,
    # so nothing folds into the passband at the 240 kHz channel rate (Nyquist +-120 kHz)
    CH_PASS = 112_500

    def _build_chain(self):
        # stage 1: fs -> 240 kHz. Done in two steps when possible (a short /2 filter, then the sharp
        # one at half the rate): same response as one 601-tap filter for ~25% less CPU.
        sharp = dict(window=("kaiser", 6.0))
        if self.D1 % 2 == 0 and self.D1 >= 4:
            ha = signal.firwin(21, min(300_000, self.fs / 4 - 20_000), fs=self.fs)
            hb = signal.firwin(301, 120_000, fs=self.fs / 2, **sharp)
            self.dec1 = dsp.DecimatorChain([dsp.StreamDecimator(ha, 2), dsp.StreamDecimator(hb, self.D1 // 2)])
        else:
            h1 = signal.firwin(int(self.D1 * 60) | 1, 120_000, fs=self.fs, **sharp)
            self.dec1 = dsp.StreamDecimator(h1, self.D1)
        self.mixer = dsp.Mixer(self.fs)
        self._build_demod()

    def _build_demod(self):
        if self.mode == "wfm":
            # 225 kHz is the channel stage itself; narrower filters add their own
            narrow = self.bw < 2 * self.CH_PASS
            self.iff = dsp.StreamFilter(signal.firwin(129, self.bw / 2.0, fs=CH_RATE)) if narrow else None
            self.fmdemod = dsp.FMDemod(CH_RATE, 75_000)
            self.stereo = dsp.WFMStereo(CH_RATE, AUDIO_RATE, blend=bool(self.cfg.get("stereo_blend", True)),
                                        blend_stereo_db=float(self.cfg.get("blend_stereo_db", 45)),
                                        blend_mono_db=float(self.cfg.get("blend_mono_db", 0)))
            self.nr = dsp.NoiseReducer(AUDIO_RATE, on=self.nr_on,
                                       full_db=float(self.cfg.get("nr_full_db", 45)),
                                       floor_db=float(self.cfg.get("nr_floor_db", 0)),
                                       min_cutoff=float(self.cfg.get("nr_min_cutoff_hz", 2500)),
                                       max_cutoff=float(self.cfg.get("nr_max_cutoff_hz", 16000)))
            self.narrow = None
            self.ccc = None
            if dsp.ccc_available():
                # built whenever available, not just when engaged: its D/U estimate (see du_db) is
                # cheap enough to run continuously and drives a live "another station is hiding here"
                # indicator even with the canceller itself switched off; only substituted into the
                # signal chain below when ccc_on actually wants the weaker carrier demodulated
                self.ccc = dsp.CoChannelCanceller(CH_RATE, bw=self.bw if narrow else None)
                self.ccc.depth = self.ccc_depth
                if self.ccc_on:
                    self.iff = None     # the canceller applies the Filter itself, ahead of cancelling
        else:
            self.iff = None
            self.narrow = dsp.NarrowDemod(self.mode, self.bw, CH_RATE, AUDIO_RATE)
            self.stereo = None
            self.nr = None
            self.ccc = None

    def _apply(self, cmd, kw):
        if cmd == "tune":
            f = float(kw["freq"])
            self.hdadj, self.adjf, self.hdc, self._hdadj_votes = 0, None, None, 0     # don't report the old station's state
            self._afilt_votes, self._afilt_pending = 0, None
            self._afedge_own, self._afedge_prof = None, None
            if self.afilt:
                self.bw, self.afilt = MODES["wfm"][0], 0    # a new station: stop assuming the old one's narrow decision
                self._build_demod()
            if FM_BAND[0] <= f <= FM_BAND[1] and self.mode != "wfm":    # the FM band is WFM only
                self.mode, self.bw = "wfm", MODES["wfm"][0]
                self._build_demod()
            step = f - self.freq                    # a step (not a jump) says which way the listener is going
            heading = (1 if step > 0 else -1) if 0 < abs(step) <= 1e6 else 0
            self._set_sca(None)                 # a new station: back to its main programme
            self.freq = f
            if not self._center_ok(self.center, f) or self._spur(self.center, f) > 0:
                c = self._best_center(f, heading)
                if c != self.center:
                    self._set_center(c)
            self._retune_needed = True
        elif cmd == "tuner_bw":
            if hasattr(self.src, "set_bandwidth"):
                self.src.set_bandwidth(kw["bw"])
                self._skip_blocks = 2
        elif cmd == "center":
            self._set_center(min(max(float(kw["center"]), self.min_freq), self.max_freq))
            off = self.freq - self.center
            if abs(off) > self.fs / 2 - self.edge_margin - self.bw / 2:
                self.freq = self.center - self.offset_default
            self._retune_needed = True
        elif cmd == "mode":
            mode = kw.get("mode", self.mode)
            if mode not in MODES or (mode != "wfm" and FM_BAND[0] <= self.freq <= FM_BAND[1]):
                return
            changed = mode != self.mode
            self.mode = mode
            bw = kw.get("bw")
            choices = MODES[mode][1]
            if bw is None or int(bw) not in choices:
                bw = MODES[mode][0] if changed or self.bw not in choices else self.bw
            self.bw = int(bw)
            if mode == "wfm":
                self.afilt, self._afilt_votes, self._afilt_pending = 0, 0, None   # a manual choice: any previous narrow decision no longer applies
            self._build_demod()
            if changed:
                self._retune_needed = True
        elif cmd == "sca":
            self._set_sca(kw.get("fc"))
        elif cmd == "mono":
            self.force_mono = bool(kw["mono"])
        elif cmd == "hdadj_on":
            self.hdadj_on = bool(kw["on"])
            if not self.hdadj_on:
                self.hdadj, self.adjf, self.hdc, self._hdadj_votes = 0, None, None, 0
        elif cmd == "nr_on":
            self.nr_on = bool(kw["on"])
            if self.nr:
                self.nr.on = self.nr_on
        elif cmd == "afilt_on":
            self.afilt_on = bool(kw["on"])
            if not self.afilt_on and self.afilt:
                self.bw, self.afilt = MODES["wfm"][0], 0
                self._build_demod()
        elif cmd == "ccc":
            if kw.get("depth") is not None:
                self.ccc_depth = min(1.25, max(0.0, float(kw["depth"])))
                if self.ccc:
                    self.ccc.depth = self.ccc_depth
            on = bool(kw.get("on", self.ccc_on)) and dsp.ccc_available()
            if on != self.ccc_on:
                self.ccc_on = on
                self._build_demod()
                self._retune_needed = True      # a different station: fresh RDS and stereo state
        elif cmd == "gain":
            self.src.set_gain(kw["gain"])
        elif cmd == "fft_every":
            self.fft_every = max(1, int(kw["n"]))
        elif cmd == "ppm":
            if hasattr(self.src, "set_ppm"):
                self.src.set_ppm(kw["ppm"])
                self._skip_blocks = 2
        elif cmd == "measure":
            # mean frequency of the tuned carrier over a few seconds (see _measure_feed)
            self._meas = {"left": int(kw["seconds"] / 0.05), "skip": 4, "acc": 0j, "pwr": 0.0, "n": 0,
                          "prev": None, "filt": dsp.StreamFilter(signal.firwin(255, kw.get("bw", 15000), fs=CH_RATE)),
                          "done": kw["done"]}
        elif cmd == "capture":
            # the tuned channel at 240 kHz, before the co-channel canceller: for testing DSP offline
            self._cap = {"left": int(kw["seconds"] * CH_RATE), "chunks": [], "done": kw["done"]}
        elif cmd == "cap_start":
            # open-ended version of "capture" for a dwell of unknown length (the idle scan): runs
            # until cap_stop, with a hard cap so a missed stop can't grow this without bound
            self._cap = {"left": int(kw.get("max_seconds", 20) * CH_RATE), "chunks": [], "done": None}
        elif cmd == "cap_stop":
            cap, self._cap = self._cap, None
            kw["done"](np.concatenate(cap["chunks"]) if cap and cap["chunks"] else np.empty(0, np.complex64))
        elif cmd == "stop":
            self.running = False
        self.cb["state"](self.state())

    def _set_sca(self, fc):
        fc = int(fc) if fc in dsp.WFMStereo.SCA else None
        if fc != self.sca:
            self.sca = fc
            self.scad = dsp.SCADemod(fc, CH_RATE, AUDIO_RATE) if fc else None

    def _hdadj_detect(self, db):
        """Look for an adjacent HD station's sideband inside the tuned channel: a flat block 8-66 kHz to
        one side, a clear edge just past it (80-95 kHz), and well above the same stretch on the other side.
        An FM signal tapers off smoothly instead. Needs ~0.5 s to switch on and ~2 s to switch off."""
        if not self.hdadj_on or self.mode != "wfm" or self.ccc_on:
            side = 0
        else:
            N = len(db); bin_hz = self.fs / N
            i0 = int(round((self.freq - self.center) / bin_hz + N / 2))
            def band(lo, hi):
                a, b = sorted((i0 + int(lo / bin_hz), i0 + int(hi / bin_hz)))
                return db[max(a, 0):min(b + 1, N)]
            side = 0
            for s in (-1, 1):
                inner, outer, other = band(s * 8e3, s * 66e3), band(s * 80e3, s * 95e3), band(-s * 8e3, -s * 66e3)
                # the HD station itself, 200 kHz away: its analog FM is well above its own sidebands, so a
                # "sideband" stronger than that channel is really the tuned station leaning to one side
                host = band(s * 180e3, s * 220e3)
                if len(inner) and len(outer) and len(other) and np.std(inner) < 2.5 \
                        and np.mean(inner) - np.mean(outer) > 4 and np.mean(inner) - np.mean(other) > 4 \
                        and (not len(host) or np.mean(host) > np.mean(inner) + 3):
                    side = s
                    # power above the noise: the sideband's half, and the station's clean half
                    nf = 10 ** (self.noise_floor(db) / 10)
                    sb = max(np.mean(10 ** (inner / 10)) - nf, 1e-20)
                    st = max(np.mean(10 ** (other / 10)) - nf, 1e-20)
                    self._hd_levels = (0.8 * self._hd_levels[0] + 0.2 * sb, 0.8 * self._hd_levels[1] + 0.2 * st) \
                        if getattr(self, "_hd_levels", None) else (sb, st)
        self._hdc_choose()
        if side == self.hdadj:
            self._hdadj_votes = 0
            return
        self._hdadj_votes += 1
        if self._hdadj_votes >= (5 if side else 20):          # at 10 FFTs/s: 0.5 s on, 2 s off
            self._hdadj_votes = 0
            self.hdadj = side
            if side:
                # keep the clean half: -2..+80 kHz when the sideband is below, -80..+2 kHz when above
                fc = -side * 39_000
                n = np.arange(129)
                self.adjf = dsp.StreamFilter((signal.firwin(129, 41_000, fs=CH_RATE) *
                                              np.exp(2j * np.pi * fc * (n - 64) / CH_RATE)).astype(np.complex64))
                # and try to remove the sideband outright; until it locks (or if it can't), the filter stands in
                self.hdc = hdcancel.SidebandCanceller(side, CH_RATE, ppm=float(getattr(self.src, "ppm", 0) or 0)) \
                    if self.hdc_on else None
            else:
                self.adjf, self.hdc = None, None
            self.cb["state"](self.state())

    def _adjacent_detect(self, db):
        """A first-adjacent-channel station's skirt can matter even while sitting well outside our
        own channel, if it actually reaches in far enough -- measure that directly: how the
        neighbor's power compares with our own channel's at a range of distances out from center,
        through the edge of a full 200 kHz channel. Not how strong the neighbor looks at its own
        center 200 kHz away, which reads the same (strong) regardless of whether any of that energy
        actually gets here: a weak, DX-grade desired signal makes almost any real regional neighbor
        look overwhelming that way, with nothing in the comparison able to say whether it reaches
        in. This one does, by comparing each distance against what our own signal measures at that
        same distance rather than against the neighbor's own peak -- confirmed live against three
        real stations: 93.1/WUFL and 105.1/WMGC (should not narrow) both drop well *below* their own
        level by 80-100 kHz out, while 92.3/WMXD (audibly needs ~150 kHz) *exceeds* its own level
        there. Narrows to just inside the point the neighbor catches up; picks among the filter's
        existing bw choices rather than a fixed ladder, so there's a usable step in between."""
        if not self.afilt_on or self.mode != "wfm" or self.ccc_on:
            self._afilt_votes, self._afilt_pending = 0, None
            return
        N = len(db); bin_hz = self.fs / N
        i0 = int(round((self.freq - self.center) / bin_hz + N / 2))
        nf = self.noise_floor(db)

        def seg(lo, hi):
            a, b = sorted((i0 + int(lo / bin_hz), i0 + int(hi / bin_hz)))
            s = db[max(a, 0):min(b + 1, N)]
            return float(np.mean(s)) - nf if len(s) else -99.0

        # 80 kHz and in is still close enough to center that a loud, heavily-modulated passage spreads
        # our own station's skirt out that far with no neighbor involved at all -- not a reliable place
        # to look. 80-100 kHz, just inside a full 200 kHz channel's edge, is: a real signal that still
        # reaches that far is big enough, and close enough, to actually matter.
        offsets = (80_000, 90_000, 100_000)
        own = seg(-40_000, 40_000)
        prof = [max(seg(-k, -k + 10_000), seg(k - 10_000, k)) for k in offsets]
        a = 0.15
        # seed directly on the first sample after a reset rather than EMA-ing in from a sentinel:
        # own and prof would otherwise climb together from the same degenerate starting point for
        # about the same ~1s the narrow vote needs, and that shared transient can look like a
        # crossing that isn't really there once both have actually settled
        self._afedge_own = own if self._afedge_own is None else a * own + (1 - a) * self._afedge_own
        self._afedge_prof = prof if self._afedge_prof is None else \
            [a * v + (1 - a) * p for v, p in zip(prof, self._afedge_prof)]
        # the nearest point the neighbor has caught up to (within 3 dB of) our own level -- past that
        # its energy is no longer negligible next to ours, and narrowing to just inside it is worth
        # the lost treble
        knee = next((k for k, p in zip(offsets, self._afedge_prof) if p >= self._afedge_own - 3.0), None)
        want_raw = 200_000 if knee is None else max(110_000, min(200_000, 2 * (knee - 10_000)))
        if self._fft_count % 50 == 0:
            print(f"afiltdebug: freq={self.freq/1e6:.1f} own={self._afedge_own:.1f} "
                  f"prof={[round(v,1) for v in self._afedge_prof]} knee={knee} afilt={self.afilt}", flush=True)
        choices = [c for c in MODES["wfm"][1] if 110_000 <= c <= 200_000]
        want = min(choices, key=lambda c: abs(c - want_raw))
        current = self.afilt or 200_000
        if want == current:
            self._afilt_votes, self._afilt_pending = 0, None
            return
        if want != self._afilt_pending:               # a fluctuating target shouldn't accumulate votes
            self._afilt_pending, self._afilt_votes = want, 0
        self._afilt_votes += 1
        if self._afilt_votes >= (10 if want < current else 30):   # ~1 s / ~3 s
            self._afilt_votes, self._afilt_pending = 0, None
            self.afilt = 0 if want == 200_000 else want
            self.bw = want
            self._build_demod()
            self.cb["state"](self.state())

    def _cancelling(self):
        """Use the canceller's output: locked, and judged better than the filter (not before that's decided)."""
        return self.hdc is not None and self.hdc.locked and getattr(self, "_hdc_decided", False) and self.hdc_prefer

    def _hdc_choose(self):
        """Cancel or filter? The canceller removes about as much of the sideband as its decision SNR (the
        sideband arrives only so clean: transmitter distortion, multipath). When what it would leave behind
        is still well above the station (a weak station under a strong sideband), the clean-half filter
        sounds better, so use that; the canceller keeps running either way."""
        if self.hdc is None or self.hdc.snr_db is None or not getattr(self, "_hd_levels", None):
            return
        sb, st = self._hd_levels
        left = sb * 10 ** (-max(self.hdc.snr_db, 0) / 10)
        want = left <= st * 10 ** (0.3 if not self.hdc_prefer else 0.6)     # 3 dB, 6 dB to stay (hysteresis)
        if not self.hdc.locked:
            self._hdc_decided = False
            return
        if not getattr(self, "_hdc_decided", False):                         # first call after locking: decide now
            self._hdc_decided, self._prefer_votes = True, 0
            self.hdc_prefer = want
            self.cb["state"](self.state())                                   # always: the page shows the outcome
            return
        if want != self.hdc_prefer:
            self._prefer_votes = getattr(self, "_prefer_votes", 0) + 1
            if self._prefer_votes >= 30:                                     # ~3 s of agreement
                self.hdc_prefer, self._prefer_votes = want, 0
                self.cb["state"](self.state())
        else:
            self._prefer_votes = 0

    def _center_ok(self, c, f):
        off = f - c
        return self.dc_guard <= abs(off) <= self.fs / 2 - self.edge_margin - self.bw / 2 \
            and self.min_freq <= c <= self.max_freq

    def _spur(self, c, f):
        """Strength of the strongest local whose folded mirror lands within 200 kHz of f (0: none): the mirror
        is a whole FM signal (+-100 kHz), so one 140 kHz away still spills over the channel and can capture it
        (WWWW 102.9 heard on 104.9 with the centre at 105.2, its mirror at 105.04)."""
        if not self.spur_axis or not self.strong:
            return 0.0
        axis = c + self.spur_axis
        worst = 0.0
        for s, w in self.strong:
            # only stations below the window fold this way (in-window ones are the real thing)
            if s < c - self.fs / 2 and abs(2 * axis - s - f) < 200_000:
                worst = max(worst, w)
        return worst

    def _neighbours_ok(self, c, f, heading=0):
        """How well this centre also serves the channels within +-1 MHz of f, so stepping or
        flipping between nearby channels needn't move the tuner (each move drops ~100 ms of audio)."""
        weight = {1: 8, 2: 4, 3: 2, 4: 1, 5: 1}    # the next channel over matters most,
        return sum(weight[abs(k)] * (1.25 if k * heading > 0 else 1)   # a little more the way we're stepping
                   for k in (-5, -4, -3, -2, -1, 1, 2, 3, 4, 5)
                   if self._center_ok(c, f + k * 200e3) and self._spur(c, f + k * 200e3) == 0)

    def _best_center(self, f, heading=0):
        """A spur-free centre for f that also covers as many neighbouring channels as it can;
        among equals, the smallest offset (the default +250 kHz first)."""
        d0 = self.offset_default
        offs = sorted({d0, -d0} | {s * k * 50e3 for k in range(2, 19) for s in (1, -1)},
                      key=lambda d: (abs(d) != d0, abs(d), d < 0))      # +250 kHz first, then nearest out
        cands = [c for c in (f + d for d in offs) if self._center_ok(c, f)] or [f + d0]
        return min(cands, key=lambda c: (self._spur(c, f), -self._neighbours_ok(c, f, heading), cands.index(c)))

    def _set_center(self, c):
        self.center = c
        self.src.set_center(c)
        self.dec1.reset()
        self._skip_blocks = 2          # let the tuner PLL settle

    def run(self):
        reconnects = 0
        while self.running:
            try:
                self._loop()
                return
            except Exception:
                traceback.print_exc()
                if not self.running:
                    return
                reconnects += 1
                if reconnects > 10:
                    self.cb["error"]("receiver thread crashed repeatedly: see server log")
                    return
                self.cb["error"](f"lost the SDR stream, reconnecting (attempt {reconnects})...")
                if not self._reopen_source():
                    self.cb["error"]("receiver thread crashed: could not reconnect to the SDR, see server log")
                    return
                self.cb["error"]("reconnected to the SDR")

    def _reopen_source(self):
        """The device dropped out from under us (USB stall, transient driver error). Close it,
        wait a bit for it to come back, and reopen with the same tuning/gain/ppm as before."""
        try:
            self.src.close()
        except Exception:
            pass
        cfg = dict(self.cfg, ppm=self.src.ppm, gain=self.src.gain,
                   start_center=self.center, tuner_bandwidth_hz=self.src.bandwidth)
        for delay in (1, 2, 4, 8, 16):
            if not self.running:
                return False
            time.sleep(delay)
            try:
                self.src = sources.make_source(cfg)
                self.dec1.reset()
                self._retune_needed = True
                self._skip_blocks = 2          # let the tuner PLL settle
                return True
            except Exception:
                traceback.print_exc()
        return False

    def _loop(self):
        while self.running:
            try:
                while True:
                    cmd, kw = self.cmds.get_nowait()
                    self._apply(cmd, kw)
            except queue.Empty:
                pass

            if self._retune_needed:
                self._retune_needed = False
                self.hdadj, self.adjf, self.hdc, self._hdadj_votes = 0, None, None, 0     # a new channel: look again
                self.hdc_prefer, self._hd_levels, self._hdc_decided = True, None, False
                if self.stereo:
                    self.stereo.reset()
                    self.fmdemod.reset()
                if self.nr:
                    self.nr.reset()
                if self.ccc:
                    self.ccc.reset()
                if self.mode == "wfm":
                    self.rds.restart()
                else:
                    self.rds.stop()
                if self.hd is not None:
                    self.hd.retune()
                self.cb["retuned"](self.state())

            t_read = time.monotonic()
            iq = self.src.read(self.block)
            self._t_proc = getattr(self, "_t_proc", [])
            ov = getattr(self.src, "overflows", 0)
            if ov != getattr(self, "_ov_seen", 0):
                print(f"receiver: {ov - getattr(self, '_ov_seen', 0)} overflow(s) (samples lost); "
                      f"slowest block lately {max(self._t_proc or [0]) * 1000:.0f} ms of 50, "
                      f"canceller {'locked' if self.hdc and self.hdc.locked else 'not locked'}", flush=True)
                self._ov_seen = ov
            self._t_read_done = time.monotonic()
            if self._skip_blocks:
                self._skip_blocks -= 1
                # the tuner is settling: send silence rather than nothing, so listeners' audio
                # stays continuous instead of running dry and stuttering
                self.cb["audio"](np.zeros(2 * int(AUDIO_RATE * len(iq) / self.fs), np.float32))
                continue

            # spectrum
            self._fft_count += 1
            if self._fft_count % self.fft_every == 0:
                db = self.spec.process(iq)
                if db is not None:
                    self._last_fft = db
                    self.fft_center = self.center
                    self.fft_seq += 1
                    self._measure(db)
                    self._hdadj_detect(db)
                    self._adjacent_detect(db)
                    self.cb["fft"](dsp.db_to_u8(db).tobytes())
                    nr = self.noise_rel()
                    self.cb["meter"]({"level": round(float(self.level_db), 1), "snr": round(float(self.snr_db), 1),
                                      "noise": round(float(self.noise_db), 1) if self.noise_db is not None else None,
                                      "noise_rel": round(nr, 1) if nr is not None else None,
                                      "stereo": bool(self.stereo and self.stereo.stereo),
                                      "pilot": round(float(self.stereo.pilot_level) * 100, 1) if self.stereo else None,
                                      "blend": round(float(self.stereo.blend) * 100) if self.stereo and self.stereo.stereo else None,
                                      "sca": [f // 1000 for f in self.stereo.sca] if self.stereo else [],
                                      "stereo_snr": round(float(self.stereo.stereo_snr), 1)
                                      if self.stereo and self.stereo.stereo_snr is not None else None,
                                      "du": round(float(self.ccc.du_db), 1) if self.ccc and self.ccc.du_db is not None else None,
                                      # a moderate D/U alone doesn't prove a second station -- a multipath
                                      # echo of the SAME transmitter looks just like this to the amplitude
                                      # math, and engaging the canceller on one just thins out that same
                                      # station rather than decoding anything new. It's only a hint; the
                                      # confirmed "another station is really here" signal is server-side
                                      # (comparing what actually decodes before/after engaging the canceller).
                                      "multipath": bool(self.ccc and self.ccc.du_db is not None and 0 < self.ccc.du_db <= 20),
                                      "hdc_snr": round(float(self.hdc.snr_db), 1) if self.hdc and self.hdc.snr_db is not None else None})

            # channel
            self.mixer.freq = self.freq - self.center
            bb = self.mixer.process(iq)                      # tuned station at 0 Hz
            if self.hd is not None and self.mode == "wfm":
                self.hd.feed(bb)
            ch = self.dec1.process(bb)
            if self._meas is not None:
                self._measure_feed(ch)
            if self._cap is not None:
                cap = self._cap
                cap["chunks"].append(ch[:cap["left"]].astype(np.complex64))
                cap["left"] -= len(cap["chunks"][-1])
                if cap["left"] <= 0:
                    self._cap = None
                    if cap["done"] is not None:        # None: cap_start's safety cap, not a real finish
                        cap["done"](np.concatenate(cap["chunks"]))
            if self.ccc is not None:
                if self.ccc_on:
                    ch = self.ccc.process(ch)              # before the IF filter: it needs both carriers
                else:
                    self.ccc.measure(ch)                   # cheap: du_db only, for the live indicator
            if self.adjf is not None and self.mode == "wfm" and not self.ccc_on:
                if self.hdc is not None:
                    was = self.hdc.locked
                    ch = self.hdc.process(ch)               # sideband subtracted once locked (else passed through)
                    if self.hdc.locked != was:
                        print(f"receiver: sideband canceller {'locked' if self.hdc.locked else 'lost lock'} "
                              f"(decision SNR {self.hdc.snr_db:.1f} dB, cfo {self.hdc.cfo:.1f} Hz, clock {self.hdc.e*1e6:.1f} ppm, "
                              f"last recheck {getattr(self.hdc, 'last_recheck', None)})" if self.hdc.snr_db is not None else
                              "receiver: sideband canceller lost lock (restarting)", flush=True)
                        self.cb["state"](self.state())
                if not self._cancelling():
                    ch = self.adjf.process(ch)          # HD-adjacent: the clean half only
                elif self.iff is not None:
                    ch = self.iff.process(ch)
            elif self.iff is not None:
                ch = self.iff.process(ch)
            if self.mode == "wfm":
                mpx = self.fmdemod.process(ch)
                self.rds.feed(mpx)
                left, right = self.stereo.process(mpx, allow_stereo=not self.force_mono)
                if self.scad is not None and self.mode == "wfm":
                    left = right = self.scad.process(mpx)
                if self.nr is not None:
                    left, right = self.nr.process(left, right, self.stereo.stereo_snr)
            else:
                a = self.narrow.process(ch)
                left = right = a
            n = min(len(left), len(right))
            st = np.empty(2 * n, np.float32)
            st[0::2] = left[:n]
            st[1::2] = right[:n]
            self.cb["audio"](st)
            self._t_proc = (getattr(self, "_t_proc", []) + [time.monotonic() - getattr(self, "_t_read_done", time.monotonic())])[-100:]

    def _measure_feed(self, ch):
        """Accumulate x[n]*conj(x[n-1]) over the narrow-filtered channel. Its angle is the
        power-weighted mean phase step, i.e. the carrier's average frequency offset; FM audio
        averages out because it has no DC."""
        m = self._meas
        y = m["filt"].process(ch)
        if m["skip"]:
            m["skip"] -= 1                       # filter and tuner settling
            m["prev"] = y[-1] if len(y) else None
            return
        if len(y):
            if m["prev"] is not None:
                m["acc"] += y[0] * np.conj(m["prev"])
            m["acc"] += np.sum(y[1:] * np.conj(y[:-1]))
            m["pwr"] += float(np.sum(np.abs(y) ** 2))
            m["n"] += len(y)
            m["prev"] = y[-1]
        m["left"] -= 1
        if m["left"] <= 0:
            self._meas = None
            hz = float(np.angle(m["acc"]) * CH_RATE / (2 * np.pi))
            m["done"](hz)

    def _measure(self, db):
        N = len(db)
        bin_hz = self.fs / N
        idx = int(round((self.freq - self.center) / bin_hz + N / 2))
        half = max(1, int(self.bw / 2 / bin_hz))
        lo, hi = max(0, idx - half), min(N, idx + half + 1)
        if hi <= lo:
            return
        p = 10 ** (db[lo:hi] / 10)
        ch_db = 10 * np.log10(np.sum(p) + 1e-20)
        floor = self.noise_floor(db)
        noise_in_bw = floor + 10 * np.log10(hi - lo)
        a = 0.5
        self.level_db = float(a * self.level_db + (1 - a) * ch_db)
        self.snr_db = float(a * self.snr_db + (1 - a) * (ch_db - noise_in_bw))
        self.noise_db = noise_in_bw if self.noise_db is None else float(a * self.noise_db + (1 - a) * noise_in_bw)
        self.floor_db = floor if getattr(self, "floor_db", None) is None else float(a * self.floor_db + (1 - a) * floor)
        # the usual floor: 10th percentile of the last 15 minutes, per FFT bin (so the Filter width doesn't
        # move it) and less the tuner gain (so the gain optimizer re-picking the gain on each tune doesn't)
        now = time.monotonic()
        if not self._noise_hist or now - self._noise_hist[-1][0] >= 1.0:
            self._noise_hist = [x for x in self._noise_hist if now - x[0] < 900] + [(now, floor - self._gain_db())]

    def _gain_db(self):
        try:
            return float(getattr(self.src, "gain", 0) or 0)
        except (TypeError, ValueError):
            return 0.0

    def noise_rel(self):
        """How far the noise floor is above (+) or below (-) its usual level lately, dB; None until there's a minute of it."""
        h = self._noise_hist
        if len(h) < 60 or getattr(self, "floor_db", None) is None:
            return None
        return self.floor_db - self._gain_db() - float(np.percentile([v for _, v in h], 10))

    def noise_floor(self, db):
        """Noise floor of one spectrum frame: the 5th percentile, i.e. the gaps between stations.
        The median would do in an empty window, but in a crowded stretch of the FM band most bins
        hold station energy and the median sits ~10 dB above the real floor, which made audible
        stations read negative SNR. The window's filtered edges and the DC spike are left out."""
        N = len(db)
        if getattr(self, "_floor_mask", None) is None or len(self._floor_mask) != N:
            hz = (np.arange(N) - N / 2) * self.fs / N
            m = np.abs(hz) < self.fs * 0.44
            m &= np.abs(hz) > 20_000
            self._floor_mask = m
        return float(np.percentile(db[self._floor_mask], 5))

    def channel_snr(self, freq_hz, bw=150_000):
        """SNR estimate for any frequency inside the current window (used by the scanner)."""
        db = self._last_fft
        if db is None or self.fft_center != self.center:
            return None
        N = len(db)
        bin_hz = self.fs / N
        idx = int(round((freq_hz - self.center) / bin_hz + N / 2))
        half = max(1, int(bw / 2 / bin_hz))
        lo, hi = idx - half, idx + half + 1
        if lo < 0 or hi > N:
            return None
        floor = self.noise_floor(db)
        return float(np.mean(db[lo:hi]) - floor)
