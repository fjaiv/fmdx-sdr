"""Streaming DSP building blocks (numpy/scipy). All blocks keep state between calls
so they can be fed arbitrary-length chunks from the SDR."""
import ctypes
import os
import subprocess

import numpy as np
from scipy import signal

TWO_PI = 2.0 * np.pi


class StreamDecimator:
    """Polyphase FIR low-pass + decimate, stateful. Works on real or complex input.
    Only the kept output samples are computed (scipy.signal.upfirdn)."""

    def __init__(self, taps, decim):
        self.h = np.asarray(taps, dtype=np.float64)
        self.D = int(decim)
        L = len(self.h)
        self.H = max(self.D, int(np.ceil((L - 1) / self.D)) * self.D)
        self.hist = None
        self.pending = None

    def reset(self):
        self.hist = None
        self.pending = None

    def process(self, x):
        if self.pending is not None and len(self.pending):
            x = np.concatenate((self.pending, x))
        n = (len(x) // self.D) * self.D
        self.pending = x[n:].copy()
        x = x[:n]
        if self.hist is None:
            self.hist = np.zeros(self.H, dtype=x.dtype)
        if n == 0:
            return np.zeros(0, dtype=x.dtype)
        buf = np.concatenate((self.hist.astype(x.dtype, copy=False), x))
        y = signal.upfirdn(self.h, buf, up=1, down=self.D)
        start = self.H // self.D
        out = y[start:start + n // self.D]
        self.hist = buf[len(buf) - self.H:].copy()
        return out


class DecimatorChain:
    """Several StreamDecimators in a row, used like one."""

    def __init__(self, stages):
        self.stages = stages

    def reset(self):
        for s in self.stages:
            s.reset()

    def process(self, x):
        for s in self.stages:
            x = s.process(x)
        return x


class StreamResampler:
    """Stateful rational resampler (up/down, polyphase FIR). Real or complex input.
    Output sample m sits at input position m*down/up; the phase carries across calls."""

    def __init__(self, up, down, taps_per_phase=24, cutoff=None, fs_in=1.0, beta=7.0):
        g = np.gcd(int(up), int(down))
        self.L, self.M = int(up) // g, int(down) // g
        fs_out = fs_in * self.L / self.M
        if cutoff is None:
            cutoff = 0.45 * min(fs_in, fs_out)
        K = int(taps_per_phase)
        h = signal.firwin(K * self.L, cutoff, window=("kaiser", beta), fs=fs_in * self.L) * self.L
        self.poly = np.ascontiguousarray(h.reshape(K, self.L).T.astype(np.float32))   # [phase, tap]
        self.K = K
        self.reset()

    def reset(self):
        self.hist = None
        self.t = 0                 # next output position, in upsampled samples from the current block start

    def process(self, x):
        K, L, M = self.K, self.L, self.M
        if self.hist is None:
            self.hist = np.zeros(K - 1, dtype=x.dtype)
        buf = np.concatenate((self.hist.astype(x.dtype, copy=False), x))
        end = len(x) * L
        if self.t >= end:
            out = np.zeros(0, dtype=x.dtype)
        else:
            u = self.t + M * np.arange((end - self.t + M - 1) // M, dtype=np.int64)
            n, p = u // L, u % L
            idx = (n + K - 1)[:, None] - np.arange(K)[None, :]
            out = np.einsum("ij,ij->i", buf[idx], self.poly[p]).astype(x.dtype, copy=False)
            self.t = int(u[-1]) + M
        self.t -= end
        self.hist = buf[len(buf) - (K - 1):].copy() if K > 1 else buf[:0].copy()
        return out


class StreamFilter:
    """Stateful lfilter (FIR when a == [1])."""

    def __init__(self, b, a=(1.0,)):
        self.b = np.asarray(b, dtype=np.float64) if np.isrealobj(b) else np.asarray(b)
        self.a = np.asarray(a, dtype=np.float64)
        self.zi = None

    def reset(self):
        self.zi = None

    def process(self, x):
        if len(x) == 0:
            return x
        if self.zi is None or (np.iscomplexobj(x) and not np.iscomplexobj(self.zi)):
            n = max(len(self.a), len(self.b)) - 1
            dt = np.result_type(x.dtype, self.b.dtype, np.float64)
            self.zi = np.zeros(n, dtype=dt)
        y, self.zi = signal.lfilter(self.b, self.a, x, zi=self.zi)
        return y


class Mixer:
    """Phase-continuous complex NCO: shifts a signal at +freq down to 0 Hz."""

    def __init__(self, fs):
        self.fs = fs
        self.freq = 0.0
        self.phase = 0.0
        self._key = None
        self._table = None

    def process(self, x):
        n = len(x)
        if self.freq == 0:
            return x
        w = TWO_PI * self.freq / self.fs
        if self._key != (self.freq, n):          # LO table cached per (freq, block size)
            self._key = (self.freq, n)
            self._table = np.exp(-1j * w * np.arange(n)).astype(np.complex64)
        out = x * (self._table * np.complex64(np.exp(-1j * self.phase)))
        self.phase = float((self.phase + w * n) % TWO_PI)
        return out


class FMDemod:
    """Quadrature FM discriminator. Output is normalised so full deviation = 1.0."""

    def __init__(self, fs, deviation):
        self.k = fs / (TWO_PI * deviation)
        self.prev = np.complex64(0)

    def reset(self):
        self.prev = np.complex64(0)

    def process(self, x):
        if len(x) == 0:
            return np.zeros(0, np.float32)
        xx = np.concatenate(([self.prev], x))
        d = np.angle(xx[1:] * np.conj(xx[:-1]))
        self.prev = x[-1]
        return (d * self.k).astype(np.float32)


def deemph_filter(fs, tau):
    a1 = np.exp(-1.0 / (fs * tau))
    return StreamFilter([1.0 - a1], [1.0, -a1])


class WFMStereo:
    """MPX (fs_mpx) -> 48 kHz stereo audio. Pilot recovered by mixing the 19 kHz
    tone to DC and low-passing (an open-loop 'PLL'); the 38 kHz carrier is rebuilt
    from the recovered phase, so it tracks the station's own pilot."""

    PILOT = 19000.0

    # Stereo blend: the L-R channel carries far more noise than mono, so as the signal weakens it is
    # turned down (towards mono). Noise is read from the empty 62-74 kHz stretch of the MPX against
    # the pilot; that metric runs 15.6 dB above the stereo channel's audio SNR (calibrated on a
    # full-deviation tone with a settled pilot, 10-40 dB CNR; stereo SNR ~ CNR + 17 dB). When a 67 kHz SCA occupies that stretch, the
    # 78.5-80.5 kHz gap between the two SCA slots is used instead.
    BLEND_OFFSET_DB = 15.6
    SCA = (67_000, 92_000)          # the usual SCA subcarriers

    def __init__(self, fs_mpx=240000, fs_audio=48000, tau=75e-6, pilot_threshold=0.025,
                 blend=True, blend_stereo_db=45.0, blend_mono_db=0.0):
        assert fs_mpx % fs_audio == 0
        self.fs = fs_mpx
        D = fs_mpx // fs_audio
        lp = signal.firwin(255, 15000, fs=fs_mpx)
        self.mono_dec = StreamDecimator(lp, D)
        self.diff_dec = StreamDecimator(lp, D)
        b, a = signal.butter(2, 50, fs=fs_mpx)
        self.pilot_lp = StreamFilter(b, a)
        self.de_l = deemph_filter(fs_audio, tau)
        self.de_r = deemph_filter(fs_audio, tau)
        self.ph = 0.0
        self.pilot_level = 0.0
        self.threshold = pilot_threshold
        self.stereo = False
        self.blend_on = blend
        self.blend_hi, self.blend_lo = float(blend_stereo_db), float(blend_mono_db)
        self.NF = 4096
        self.win = signal.get_window("hann", self.NF).astype(np.float32)
        self.fbin = np.fft.rfftfreq(self.NF, 1 / fs_mpx)
        self.sca_score = {f: 0.0 for f in self.SCA}
        self.sca = []              # subcarriers detected (Hz)
        self.blend = 1.0           # 1 = full stereo, 0 = mono
        self.stereo_snr = None     # estimated audio SNR of the stereo (L-R) channel, dB
        self.blocks = 0            # since the last reset (retune): the pilot reading needs a few to settle

    def reset(self):
        for f in (self.mono_dec, self.diff_dec, self.pilot_lp, self.de_l, self.de_r):
            f.reset()
        self.pilot_level = 0.0
        self.stereo = False
        self.blend = 1.0
        self.stereo_snr = None
        self.blocks = 0
        self.sca_score = {f: 0.0 for f in self.SCA}
        self.sca = []

    SETTLE_BLOCKS = 4              # ~0.2 s: until then the pilot (and so the noise estimate) reads low

    def _bands(self, mpx):
        """MPX power density per band, scaled by (68 kHz / f)^2 to undo FM's rising noise slope.
        Returns a function (lo, hi) -> density, or None if the block is too short."""
        N = self.NF
        if len(mpx) < N:
            return None
        segs = [mpx[s:s + N] for s in range(0, len(mpx) - N + 1, N // 2)][:6]
        p = np.mean([np.abs(np.fft.rfft(s * self.win)) ** 2 for s in segs], axis=0)
        f = self.fbin

        def dens(lo, hi):
            m = (f >= lo) & (f < hi)
            return float(np.mean(p[m] * (68_000 / f[m]) ** 2)) + 1e-30
        return dens

    def _update_blend(self, mpx):
        dens = self._bands(mpx)
        if dens is None:
            return
        gap = dens(78_500, 80_500)                 # between the 67 and 92 kHz SCA slots
        for fc in self.SCA:                        # a subcarrier stands >10 dB above the gap's noise
            r = 10 * np.log10(dens(fc - 2_500, fc + 2_500) / gap)
            self.sca_score[fc] = 0.8 * self.sca_score[fc] + 0.2 * r
        self.sca = [fc for fc in self.SCA if self.sca_score[fc] > (4 if fc in self.sca else 8)]
        n_ref = gap if 67_000 in self.sca else dens(62_000, 74_000)
        # the calibration is against power per Hz of the 62-74 kHz band; the FFT's scale differs
        # by a constant: sum(win^2) * fs / 2 per Hz (one-sided)
        dens_hz = n_ref * 2 / (float(np.sum(self.win ** 2)) * self.fs)
        if self.blocks < self.SETTLE_BLOCKS:           # hold the blend until the pilot reading settles
            return
        snr = 10 * np.log10(max(self.pilot_level, 1e-6) ** 2 / 2 / dens_hz) - self.BLEND_OFFSET_DB
        first = self.stereo_snr is None
        self.stereo_snr = snr if first else 0.7 * self.stereo_snr + 0.3 * snr
        target = 1.0 if not self.blend_on else \
            min(1.0, max(0.0, (self.stereo_snr - self.blend_lo) / (self.blend_hi - self.blend_lo)))
        if first:                                      # just tuned: go straight to the right blend
            self.blend = target
            return
        dt = len(mpx) / self.fs                    # fast towards mono (0.3 s), slow back to stereo (3 s)
        tc = 0.3 if target < self.blend else 3.0
        self.blend += (target - self.blend) * (1 - np.exp(-dt / tc))

    def process(self, mpx, allow_stereo=True):
        n = len(mpx)
        w = TWO_PI * self.PILOT / self.fs
        ph = self.ph + w * np.arange(n)
        self.ph = float((self.ph + w * n) % TWO_PI)
        lo = np.exp(1j * ph)
        z = self.pilot_lp.process(mpx * np.conj(lo))          # ~ (A/2) e^{j phi}
        amp = np.abs(z)
        if n:
            a = 0.5 if self.blocks < self.SETTLE_BLOCKS else 0.2      # settle fast after a retune
            self.pilot_level = (1 - a) * self.pilot_level + a * float(2.0 * amp.mean())
            self.blocks += 1
        mono = self.mono_dec.process(mpx)
        # keep the diff decimator in step even when we output mono
        self.stereo = self.pilot_level > self.threshold
        k0 = self.blend
        self._update_blend(mpx)
        if allow_stereo and self.stereo:
            u = (z / (amp + 1e-12)) * lo                         # e^{j psi}, pilot = A cos(psi)
            carrier = -2.0 * np.imag(u * u)                      # sub-carrier is -sin(2 psi)
            diff = self.diff_dec.process(mpx * carrier)
            m = min(len(mono), len(diff))
            k = np.linspace(k0, self.blend, m, dtype=np.float32) if m else 0   # no zipper steps
            left = mono[:m] + k * diff[:m]
            right = mono[:m] - k * diff[:m]
        else:
            self.diff_dec.process(np.zeros(n, np.float32))
            left = right = mono
        left = self.de_l.process(left)
        right = self.de_r.process(right)
        return np.asarray(left, np.float32), np.asarray(right, np.float32)


class NoiseReducer:
    """Adaptive de-hiss for WFM audio: a gentle low-pass whose cutoff tracks the same
    pilot-referenced SNR stereo blend already computes, widening to the full audio band on a
    strong signal and narrowing on a weak one. FM noise rises ~6 dB/octave with frequency, so
    hiss is concentrated in the treble; cutting it there removes most of the perceived 'static'
    with the least effect on intelligibility. A single-pole filter is used deliberately: its
    cutoff can be swept continuously, block to block, with no discontinuity in its state --
    unlike redesigning a higher-order filter each time."""

    def __init__(self, fs=48000, on=True, full_db=45.0, floor_db=0.0,
                 min_cutoff=2500.0, max_cutoff=16000.0):
        self.fs = fs
        self.on = on
        self.full_db, self.floor_db = float(full_db), float(floor_db)
        self.min_cutoff, self.max_cutoff = float(min_cutoff), float(max_cutoff)
        self.cutoff = self.max_cutoff
        a1 = np.exp(-TWO_PI * self.cutoff / self.fs)
        self.l = StreamFilter([1.0 - a1], [1.0, -a1])
        self.r = StreamFilter([1.0 - a1], [1.0, -a1])

    def reset(self):
        self.cutoff = self.max_cutoff
        self.l.reset()
        self.r.reset()

    def process(self, left, right, snr_db):
        n = min(len(left), len(right))
        if n == 0:
            return left, right
        target = self.max_cutoff
        if self.on and snr_db is not None:
            frac = min(1.0, max(0.0, (snr_db - self.floor_db) / (self.full_db - self.floor_db)))
            target = self.min_cutoff + frac * (self.max_cutoff - self.min_cutoff)
        dt = n / self.fs
        tc = 0.3 if target < self.cutoff else 2.0      # fast to clamp down on new noise, slower to open back up
        self.cutoff += (target - self.cutoff) * (1 - np.exp(-dt / tc))
        a1 = np.exp(-TWO_PI * self.cutoff / self.fs)
        b, a = np.array([1.0 - a1]), np.array([1.0, -a1])
        self.l.b, self.l.a = b, a
        self.r.b, self.r.a = b, a
        return self.l.process(left[:n]), self.r.process(right[:n])


def _load_ccc():
    """libccc.so (built from ccc.c by install.sh); built here on first use if gcc is around.
    On Windows there's no compiler expected on the end user's machine, so the installer ships
    a prebuilt libccc.dll (cross-compiled ahead of time) instead of building one here."""
    here = os.path.dirname(os.path.abspath(__file__))
    if os.name == "nt":
        so = os.path.join(here, "libccc.dll")
    else:
        so, src = os.path.join(here, "libccc.so"), os.path.join(here, "ccc.c")
        if os.path.exists(src) and (not os.path.exists(so) or os.path.getmtime(so) < os.path.getmtime(src)):
            try:
                subprocess.run(["gcc", "-O2", "-shared", "-fPIC", "-o", so, src, "-lm"], check=True,
                               capture_output=True, timeout=60)
            except Exception:
                pass
    try:
        lib = ctypes.CDLL(so)
    except OSError:
        return None
    P = ctypes.c_void_p
    lib.ccc_track.argtypes = [P, P, P, ctypes.c_int, ctypes.c_int, ctypes.c_double, P, P, P]
    lib.ccc_track.restype = None
    return lib


_ccc = None


def ccc_available():
    global _ccc
    if _ccc is None:
        _ccc = _load_ccc() or False
    return bool(_ccc)


class CoChannelCanceller:
    """Removes the strongest of two FM carriers sharing a channel and returns the weaker one.

    The envelope's swing gives both amplitudes (|x| runs between A1+A2 and A1-A2), and then the
    phase difference of the two carriers up to its sign; ccc.c chooses the sign sequence that keeps
    both carriers' phases smooth. Subtracting the rebuilt strong carrier leaves the weak one, which
    demodulates (and decodes RDS) as usual. Works from a few dB to roughly 20 dB D/U on a clean
    signal; with no second carrier the output is just noise. Output lags the input by `lag` samples."""

    def __init__(self, fs, lag=512, win_s=0.01, bw=None):
        if not ccc_available():
            raise RuntimeError("co-channel canceller library not available")
        self.lag = int(lag)
        self.W = max(64, int(fs * win_s))
        # noise reference: the channel's edges (100-112 kHz either side), where neither FM carrier
        # has much energy; scaled to the full channel bandwidth
        self.edge = StreamFilter(signal.firwin(127, [100_000, 112_000], fs=fs, pass_zero=False))
        self.edge_scale = fs / 24_000
        # optional IF filter ahead of the canceller (the listener's Filter setting): less noise for the
        # sign tracker. The noise reference is still measured before it, then scaled to the kept band.
        self.pre = StreamFilter(signal.firwin(129, bw / 2.0, fs=fs)) if bw else None
        if bw:
            self.edge_scale *= bw / fs
        self.depth = 1.0          # share of the strong carrier removed: below 1 some of it stays in the mix
        self.reset()

    def reset(self):
        self.st = np.zeros(12)
        self.px = np.zeros(0, np.complex64)              # uncommitted samples (the lag)
        self.pa = np.zeros((2, 0))
        self.amp = None                                  # (A1, A2) at the end of the last window
        self.mom = None                                  # smoothed (E|x|^2, E|x|^4, noise power)
        self.edge.reset()
        if self.pre:
            self.pre.reset()
        self.du_db = None

    def _amps(self, x):
        """Per-sample A1, A2 from the envelope's moments, corrected for noise. Two carriers plus noise
        of power N give E|x|^2 = P + N and E|x|^4 = P^2 + 2Q + 4PN + 2N^2, with P = A1^2 + A2^2 and
        Q = A1^2 A2^2. (The envelope's extremes, A1 +- A2, are swamped by noise on weak signals.)
        Moments are smoothed over ~50 ms and ramped between 10 ms windows."""
        n = len(x)
        out = np.empty((2, n))
        p = np.abs(x).astype(np.float64) ** 2
        ne = self._ne
        for s in range(0, n, self.W):
            seg = p[s:s + self.W]
            m = np.array([seg.mean(), (seg * seg).mean(), ne[s:s + self.W].mean() * self.edge_scale])
            self.mom = m if self.mom is None else 0.8 * self.mom + 0.2 * m
            M2, E4, N = self.mom
            N = min(N, 0.5 * M2)
            P = M2 - N
            Q = min(max((E4 - M2 * M2 - 2 * P * N - N * N) / 2, 1e-9 * P * P), P * P / 4)
            d = np.sqrt(max(P * P - 4 * Q, 0.0))
            a1 = np.sqrt((P + d) / 2)
            cur = np.array([a1, max(np.sqrt(max((P - d) / 2, 0.0)), 1e-3 * a1)])
            prev = cur if self.amp is None else self.amp
            k = np.arange(1, len(seg) + 1) / len(seg)
            out[:, s:s + len(seg)] = prev[:, None] + (cur - prev)[:, None] * k[None, :]
            self.amp = cur
        if self.amp is not None:
            du = 20 * np.log10(self.amp[0] / self.amp[1])
            self.du_db = du if self.du_db is None else 0.9 * self.du_db + 0.1 * du
        return out

    def measure(self, x):
        """Update du_db only, skipping the phase tracking and subtraction process() needs to actually
        cancel anything -- for a passive "is something hiding here" read while not actually engaged,
        at a fraction of the cost (no trig arrays, no C call)."""
        if len(x) == 0:
            return
        self._ne = np.abs(self.edge.process(x)) ** 2
        self._amps(self.pre.process(x) if self.pre else x)

    def process(self, x):
        if len(x) == 0:
            return np.zeros(0, np.complex64)
        self._ne = np.abs(self.edge.process(x)) ** 2      # noise reference from the unfiltered channel
        if self.pre:
            x = self.pre.process(x)
        a = self._amps(x)
        X = np.concatenate((self.px, x))
        A = np.concatenate((self.pa, a), axis=1)
        n = len(X)
        commit = n - self.lag
        if commit <= 0:
            self.px, self.pa = X, A
            return np.zeros(0, np.complex64)
        A1, A2 = A
        c = np.clip((np.abs(X) ** 2 - A1 * A1 - A2 * A2) / (2 * A1 * A2), -1.0, 1.0)
        th = np.ascontiguousarray(np.arccos(c))
        beta = np.ascontiguousarray(np.arctan2(A2 * np.sin(th), A1 + A2 * np.cos(th)))
        ang = np.ascontiguousarray(np.angle(X), dtype=np.float64)
        sign = np.empty(commit, np.int8)
        bp = np.empty(4 * n, np.uint8)
        _ccc.ccc_track(ang.ctypes.data, th.ctypes.data, beta.ctypes.data, n, commit, 1.0,
                       self.st.ctypes.data, sign.ctypes.data, bp.ctypes.data)
        ph1 = ang[:commit] - sign * beta[:commit]
        out = X[:commit] - (self.depth * A1[:commit]) * np.exp(1j * ph1)
        self.px, self.pa = X[commit:].copy(), A[:, commit:].copy()
        return out.astype(np.complex64)


class SCADemod:
    """An SCA subcarrier (67 or 92 kHz, narrow FM) from the MPX -> 48 kHz mono audio."""

    def __init__(self, fc, fs_mpx=240000, fs_audio=48000, dev=6000, tau=150e-6):
        self.mix = Mixer(fs_mpx)
        self.mix.freq = float(fc)
        self.dec = StreamDecimator(signal.firwin(129, 11_000, fs=fs_mpx), fs_mpx // fs_audio)
        self.fm = FMDemod(fs_audio, dev)
        self.alp = StreamFilter(signal.firwin(95, 5_000, fs=fs_audio))
        self.de = deemph_filter(fs_audio, tau)
        self.hp = StreamFilter(*signal.butter(1, 40, btype="high", fs=fs_audio))

    def process(self, mpx):
        y = self.dec.process(self.mix.process(np.asarray(mpx, np.float32)))
        if not len(y):
            return np.zeros(0, np.float32)
        a = self.hp.process(self.de.process(self.alp.process(self.fm.process(y))))
        return np.asarray(0.6 * a, np.float32)


class AGC:
    def __init__(self, fs, attack=0.01, decay=0.5, target=0.3):
        self.ka = np.exp(-1.0 / (fs * attack))
        self.kd = np.exp(-1.0 / (fs * decay))
        self.env = 1e-3
        self.target = target

    def process(self, x):
        # block-level AGC: cheap and good enough for listening
        if len(x) == 0:
            return x
        peak = float(np.max(np.abs(x)))
        if peak > self.env:
            self.env = self.env * self.ka ** len(x) + peak * (1 - self.ka ** len(x))
        else:
            self.env = self.env * self.kd ** len(x) + peak * (1 - self.kd ** len(x))
        return x * (self.target / max(self.env, 1e-6))


class NarrowDemod:
    """NFM / AM / USB / LSB on a 240 kHz channel stream -> 48 kHz mono audio."""

    def __init__(self, mode, bw, fs_in=240000, fs_audio=48000):
        self.mode = mode
        self.fs_a = fs_audio
        D = fs_in // fs_audio
        if mode in ("usb", "lsb"):
            cutoff = 6000  # SSB filtering happens after decimation
        else:
            cutoff = max(1500.0, bw / 2.0)
        self.dec = StreamDecimator(signal.firwin(129, cutoff, fs=fs_in), D)
        self.fm = FMDemod(fs_audio, 5000)
        self.dc = StreamFilter(*signal.butter(1, 60, btype="high", fs=fs_audio))
        self.alp = StreamFilter(signal.firwin(63, min(bw / 2.0, 8000) if mode == "nfm" else 4500, fs=fs_audio))
        self.agc = AGC(fs_audio)
        if mode in ("usb", "lsb"):
            half = bw / 2.0
            n = np.arange(127) - 63
            lp = signal.firwin(127, half, fs=fs_audio)
            sgn = 1 if mode == "usb" else -1
            # complex band-pass covering 150 Hz .. bw on the chosen side
            shift = sgn * (half + 150)
            self.ssb = StreamFilter(lp * np.exp(1j * TWO_PI * shift * n / fs_audio))

    def process(self, x):
        y = self.dec.process(x)
        if len(y) == 0:
            return np.zeros(0, np.float32)
        if self.mode == "nfm":
            a = self.fm.process(y) * 0.5
            a = self.alp.process(a)
            return np.asarray(a, np.float32)
        if self.mode == "am":
            a = np.abs(y)
            a = self.dc.process(a)
            a = self.alp.process(a)
            return np.asarray(self.agc.process(a), np.float32)
        # ssb
        a = np.real(self.ssb.process(y))
        return np.asarray(self.agc.process(a), np.float32)


class Spectrum:
    """Averaged, windowed FFT of a block of IQ. Returns dBFS per bin (fftshifted)."""

    def __init__(self, size=2048, max_ffts=8):
        self.N = size
        self.win = signal.get_window("blackmanharris", size).astype(np.float32)
        self.norm = float(np.sum(self.win) ** 2)
        self.max_ffts = max_ffts

    def process(self, iq):
        N = self.N
        if len(iq) < N:
            return None
        count = min(self.max_ffts, len(iq) // N)
        starts = np.linspace(0, len(iq) - N, count).astype(int)
        frames = np.stack([iq[s:s + N] for s in starts]) * self.win
        p = np.mean(np.abs(np.fft.fft(frames, axis=1)) ** 2, axis=0) / self.norm
        return np.fft.fftshift(10.0 * np.log10(p + 1e-20)).astype(np.float32)


def db_to_u8(db, floor=-130.0):
    """Pack dB values into bytes: 0.5 dB steps starting at `floor`."""
    return np.clip((db - floor) * 2.0, 0, 255).astype(np.uint8)
