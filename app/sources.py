"""IQ sources: SoapySDR hardware, recorded IQ files, and a synthetic band for testing."""
import time
import numpy as np


class SoapySource:
    def __init__(self, cfg):
        import SoapySDR
        from SoapySDR import SOAPY_SDR_RX, SOAPY_SDR_CF32
        self._S = SoapySDR
        self._RX = SOAPY_SDR_RX
        self.rate = float(cfg.get("sample_rate", 2_400_000))
        args = cfg.get("device", "driver=rtlsdr")
        self.dev = SoapySDR.Device(args)
        self.dev.setSampleRate(SOAPY_SDR_RX, 0, self.rate)
        self.bandwidth = 0.0
        self.set_bandwidth(cfg.get("tuner_bandwidth_hz", 0))
        # Frequency correction is applied here, in software, rather than with the driver's
        # setFrequencyCorrection(): librtlsdr only accepts whole ppm.
        self.ppm = float(cfg.get("ppm", 0))
        for k, v in (cfg.get("settings") or {}).items():
            self.dev.writeSetting(str(k), str(v))
        self.center = float(cfg.get("start_center", 101.5e6))
        # Tune first, then set gain: the driver opens below 24 MHz in direct-sampling mode, and the
        # first tune above 24 MHz re-initialises the tuner, which resets it to AGC (see set_center).
        self.dev.setFrequency(SOAPY_SDR_RX, 0, self._hw(self.center))
        self.set_gain(cfg.get("gain", "auto"))
        self.stream = self.dev.setupStream(SOAPY_SDR_RX, SOAPY_SDR_CF32)
        self.dev.activateStream(self.stream)
        self.set_gain(self.gain)              # and once more now the stream is live, to be sure
        self.chunk = 1 << 16
        self.buf = np.empty(self.chunk, np.complex64)

    def gain_range(self):
        r = self.dev.getGainRange(self._RX, 0)
        return r.minimum(), r.maximum()

    def set_gain(self, gain):
        if gain in (None, "auto", "agc"):
            self.dev.setGainMode(self._RX, 0, True)
            self.gain = "auto"
        else:
            self.dev.setGainMode(self._RX, 0, False)
            self.dev.setGain(self._RX, 0, float(gain))
            self.gain = float(gain)

    def set_bandwidth(self, bw):
        """The tuner's analog IF filter, Hz; 0 lets the driver match it to the sample rate. Narrower
        cuts strong stations just outside the window before the ADC (they alias in, shifted by the
        sample rate). On an R820T it also moves the IF, so the centre is set again afterwards."""
        bw = float(bw or 0)
        self.dev.setBandwidth(self._RX, 0, bw)
        self.bandwidth = bw
        if hasattr(self, "center"):
            self.dev.setFrequency(self._RX, 0, self._hw(self.center))

    def _hw(self, f):
        # a crystal running fast by e makes the tuner land at f*(1+e): ask for f/(1+e) instead
        return f / (1.0 + self.ppm * 1e-6)

    DS_BELOW = 24e6     # librtlsdr (RTL-SDR Blog) switches R820T dongles to direct sampling below this

    def set_center(self, f):
        crossed = (float(f) < self.DS_BELOW) != (self.center < self.DS_BELOW)
        self.center = float(f)
        self.dev.setFrequency(self._RX, 0, self._hw(self.center))
        if crossed:
            # entering or leaving direct sampling re-initialises the tuner, which drops a manual
            # gain back to AGC without telling anyone: put ours back
            self.set_gain(self.gain)

    def set_ppm(self, ppm):
        self.ppm = float(ppm)
        self.dev.setFrequency(self._RX, 0, self._hw(self.center))

    def read(self, n):
        out = []
        got = 0
        timeouts = 0
        while got < n:
            sr = self.dev.readStream(self.stream, [self.buf], min(self.chunk, n - got), timeoutUs=1_000_000)
            if sr.ret > 0:
                timeouts = 0
                out.append(self.buf[:sr.ret].copy())
                got += sr.ret
            elif sr.ret == -4:  # overflow: samples were lost (we fell behind); keep going, but count it
                self.overflows = getattr(self, "overflows", 0) + 1
                continue
            elif sr.ret == -1:  # timeout: a brief USB stall, not necessarily fatal; give it a few seconds
                timeouts += 1
                if timeouts > 5:
                    raise IOError(f"readStream error {sr.ret} (no samples for {timeouts} seconds)")
                continue
            elif sr.ret < 0:
                raise IOError(f"readStream error {sr.ret}")
        return np.concatenate(out)

    def close(self):
        try:
            self.dev.deactivateStream(self.stream)
            self.dev.closeStream(self.stream)
        except Exception:
            pass


class _Paced:
    """Helper that sleeps so non-hardware sources run at real-time rate."""

    def __init__(self, rate):
        self.rate = rate
        self.t0 = None
        self.sent = 0

    def pace(self, n):
        if self.t0 is None:
            self.t0 = time.monotonic()
        self.sent += n
        ahead = self.sent / self.rate - (time.monotonic() - self.t0)
        if ahead > 0:
            time.sleep(ahead)
        elif ahead < -1.0:  # fell far behind; resync
            self.t0 = time.monotonic()
            self.sent = 0


class FileSource:
    """Loops a raw IQ recording. Formats: cu8 (rtl_sdr), cs16, cf32. Retuning only
    moves the virtual centre label; the recording itself can't change."""

    def __init__(self, cfg):
        self.rate = float(cfg.get("sample_rate", 2_400_000))
        self.path = cfg["file"]
        self.fmt = cfg.get("file_format", "cu8")
        self.center = float(cfg.get("file_center", cfg.get("start_center", 101.5e6)))
        raw = np.fromfile(self.path, dtype={"cu8": np.uint8, "cs16": np.int16, "cf32": np.float32}[self.fmt])
        if self.fmt == "cu8":
            f = (raw.astype(np.float32) - 127.5) / 127.5
        elif self.fmt == "cs16":
            f = raw.astype(np.float32) / 32768.0
        else:
            f = raw
        self.data = (f[0::2] + 1j * f[1::2]).astype(np.complex64)
        self.pos = 0
        self.pacer = _Paced(self.rate)
        self.gain = "file"

    def gain_range(self):
        return (0, 0)

    def set_gain(self, g):
        pass

    def set_center(self, f):
        pass  # fixed recording

    def read(self, n):
        out = np.empty(n, np.complex64)
        i = 0
        while i < n:
            take = min(n - i, len(self.data) - self.pos)
            out[i:i + take] = self.data[self.pos:self.pos + take]
            i += take
            self.pos = (self.pos + take) % len(self.data)
        self.pacer.pace(n)
        return out

    def close(self):
        pass


class SyntheticSource:
    """Generates a fake FM band: a handful of stereo FM stations (tones) plus noise,
    an NFM carrier near 162.55 MHz and an AM carrier near 1 MHz. Lets the whole
    stack be exercised with no hardware attached."""

    STATIONS = [  # MHz, left tone, right tone, level (linear), kind, RDS (pi, ps, rt) or None
        (100.3, 440.0, 660.0, 0.30, True, (0x8A4D, "TEST FM", "Test FM: stereo 440 / 660 Hz")),
        # a weaker station 14 dB under TEST FM, 1 Hz off: try the co-channel canceller on 100.3
        (100.300001, 520.0, 520.0, 0.06, True, (0x6C21, "COCHAN", "Co-channel DX under TEST FM")),
        (100.7, 1000.0, 1000.0, 0.05, False, None),
        (101.5, 300.0, 1200.0, 0.20, True, (0xC1A5, "CANADA", "Canadian-style PI, no call")),
        (102.1, 800.0, 400.0, 0.01, True, (0x2B6E, "WEAK DX", "Weak DX near the noise floor")),
        (162.55, 1000.0, 1000.0, 0.10, "nfm", None),
        (1.000, 600.0, 600.0, 0.20, "am", None),
    ]

    def __init__(self, cfg):
        self.rate = float(cfg.get("sample_rate", 2_400_000))
        self.center = float(cfg.get("start_center", 101.5e6))
        self.n = 0
        self.pacer = _Paced(self.rate)
        self.gain = "synthetic"
        self.rng = np.random.default_rng(1)
        self.buf = None

    def gain_range(self):
        return (0, 0)

    def set_gain(self, g):
        pass

    def set_center(self, f):
        self.center = float(f)
        self.buf = None

    # SCA subcarriers on synthetic stations: MHz -> (subcarrier Hz, tone Hz). 10% injection, +-6 kHz
    SCA = {101.5: (67_000, 700.0)}

    def _mpx(self, t, lt, rt, stereo):
        L = np.sin(2 * np.pi * lt * t)
        R = np.sin(2 * np.pi * rt * t)
        if stereo:
            pil = np.sin(2 * np.pi * 19000 * t)
            sub = np.sin(2 * np.pi * 38000 * t)
            return 0.9 * ((L + R) / 2 + (L - R) / 2 * sub) + 0.1 * pil
        return 0.9 * (L + R) / 2

    def _render(self):
        """Render one second of the band for the current centre. Every tone and
        offset is a whole number of Hz, so the second loops seamlessly."""
        fs = int(self.rate)
        n = 2 * fs                                   # 2 s: tones and RDS bit clock both loop cleanly
        t = np.arange(n) / fs
        out = (self.rng.standard_normal(n) + 1j * self.rng.standard_normal(n)).astype(np.complex64) * 0.002
        for f_mhz, lt, rt, lvl, kind, rds in self.STATIONS:
            off = round(f_mhz * 1e6 - self.center)
            if abs(off) > fs / 2 - 100e3:
                continue
            if kind == "am":
                env = 1.0 + 0.7 * np.sin(2 * np.pi * lt * t)
                out += (lvl * env * np.exp(2j * np.pi * off * t)).astype(np.complex64)
                continue
            dev = 5000.0 if kind == "nfm" else 75000.0
            m = np.sin(2 * np.pi * lt * t) if kind == "nfm" else self._mpx(t, lt, rt, kind is True)
            if rds:
                m = m + 0.045 * rds_waveform(t, fs, *rds)
            if f_mhz in self.SCA:
                fc, tone = self.SCA[f_mhz]
                m = 0.9 * m + 0.1 * np.cos(2 * np.pi * fc * t + 6000 / tone * np.sin(2 * np.pi * tone * t))
            phase = 2 * np.pi * dev * np.cumsum(m) / fs
            out += (lvl * np.exp(1j * (2 * np.pi * off * t + phase))).astype(np.complex64)
        self.buf = out
        self.pos = 0

    def read(self, n):
        if self.buf is None:
            self._render()
        out = np.empty(n, np.complex64)
        i = 0
        L = len(self.buf)
        while i < n:
            take = min(n - i, L - self.pos)
            out[i:i + take] = self.buf[self.pos:self.pos + take]
            i += take
            self.pos = (self.pos + take) % L
        self.pacer.pace(n)
        return out

    def close(self):
        pass


def make_source(cfg):
    kind = cfg.get("source", "soapy")
    if kind == "soapy":
        return SoapySource(cfg)
    if kind == "file":
        return FileSource(cfg)
    if kind == "synthetic":
        return SyntheticSource(cfg)
    raise ValueError(f"unknown source {kind!r}")


# ---------------------------------------------------------------- RDS encoder (synthetic source)
_OFFSETS = {"A": 0x0FC, "B": 0x198, "C": 0x168, "D": 0x1B4}


def _crc10(data16):
    reg = data16 << 10
    poly = 0x5B9 << 15
    for i in range(25, 9, -1):
        if reg & (1 << i):
            reg ^= poly >> (25 - i)
    return reg & 0x3FF


def _block(word, off):
    chk = _crc10(word) ^ _OFFSETS[off]
    v = (word << 10) | chk
    return [(v >> (25 - i)) & 1 for i in range(26)]


def rds_bits(pi, ps, rt, pty=10, tp=True, ms=True):
    """Bit sequence for one PS cycle (4 x 0A) interleaved with RadioText (2A)."""
    ps = (ps + " " * 8)[:8]
    nseg = min(16, (len(rt) + 1 + 3) // 4)
    rt = (rt + "\r" + " " * 64)[:64]
    bits = []
    rt_seg = 0
    for seg in range(4):
        b = (0 << 12) | (0 << 11) | (int(tp) << 10) | (pty << 5) | (int(ms) << 3) | seg
        if seg == 3:
            b |= 1 << 2                             # DI: stereo
        d = (ord(ps[2 * seg]) << 8) | ord(ps[2 * seg + 1])
        for w, o in ((pi, "A"), (b, "B"), (0xE0CD, "C"), (d, "D")):
            bits += _block(w, o)
        for _ in range(2):
            b2 = (2 << 12) | (int(tp) << 10) | (pty << 5) | rt_seg
            c = (ord(rt[4 * rt_seg]) << 8) | ord(rt[4 * rt_seg + 1])
            d2 = (ord(rt[4 * rt_seg + 2]) << 8) | ord(rt[4 * rt_seg + 3])
            for w, o in ((pi, "A"), (b2, "B"), (c, "C"), (d2, "D")):
                bits += _block(w, o)
            rt_seg = (rt_seg + 1) % nseg
    return bits


def rds_waveform(t, fs, pi, ps, rt):
    """57 kHz RDS sub-carrier for times t (seconds), BPSK of biphase-coded differential bits."""
    from scipy import signal as _sg
    cycle = rds_bits(pi, ps, rt)
    nbits = int(np.ceil(len(t) / fs * 1187.5)) + 2
    data = np.array([cycle[i % len(cycle)] for i in range(nbits)], np.int8)
    diff = np.bitwise_xor.accumulate(data)
    sym_idx = np.floor(t * 2375.0).astype(np.int64)           # two half-symbols per bit
    bit = diff[sym_idx // 2]
    first_half = (sym_idx % 2) == 0
    level = np.where(bit == 1, np.where(first_half, 1.0, -1.0), np.where(first_half, -1.0, 1.0))
    sos = _sg.butter(4, 2400, fs=fs, output="sos")
    shaped = _sg.sosfiltfilt(sos, level)
    return shaped * np.sin(2 * np.pi * 57000 * t)
