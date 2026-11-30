"""Adjacent-channel HD Radio sideband canceller.

An HD station 200 kHz away puts one of its digital sidebands over half of the tuned channel (2-71 kHz to
one side), usually far stronger than the station you want. Filtering to the clean half works but distorts
the FM badly (half the signal is gone). This removes the sideband instead: demodulate its OFDM subcarriers
symbol by symbol, rebuild the waveform, and subtract it, leaving the whole channel to the wanted station.

NRSC-5 FM hybrid primary sideband: subcarrier spacing DF = 1488375/4096 Hz, useful symbol 1/DF, cyclic
extension 7/128 of that, subcarriers 356..546 from the station's carrier (references every 19th), QPSK.
Everything here runs at the receiver's 240 kHz channel rate: the subcarriers are read and rebuilt with
precomputed matrices at their exact frequencies, so fractional symbol timing and the dongle's sample-clock
error need no resampling.

Measured on a 106.7 capture under WTOD's sideband: ~14 dB of the sideband removed, and 106.7's stereo pilot
~4 dB further above the noise than with the clean-half filter (and without its distortion).
"""
import numpy as np

DF = 1488375 / 4096              # subcarrier spacing, Hz
TU = 1 / DF                      # useful symbol duration
TCP = TU * 7 / 128               # cyclic extension
TSYM = TU + TCP
KS = np.arange(356, 547)         # one sideband's subcarriers (offsets from the station's carrier)


# the sample clock's settled estimate, carried to the next canceller (retune, reacquire): it converges slowly
# from the calibrated value, and the best cancelling needs it right
_LAST_E = {}


def _slice(v):
    return (np.sign(v.real) + 1j * np.sign(v.imag)) * 0.7071067811865476


class SidebandCanceller:
    """side -1: the HD station is 200 kHz below the tuned frequency (its upper sideband is here);
    side +1: 200 kHz above (its lower sideband). process() takes and returns 240 kHz complex channel
    samples; the output lags the input by a few milliseconds and is the input itself until locked."""

    ACQ_S = 1.5                  # signal used to find the symbol timing
    LOCK_DB, UNLOCK_DB = 4.5, 3.0   # decision SNR: lock at, and let go below (hysteresis)
    HOLD_SYMBOLS, DEEP_DB = 1700, 2.0   # after a switch, stay put ~5 s, unless it drops below DEEP_DB
    LOST_SYMBOLS = 350              # unlocked this long (~1 s) after having locked: start over
    CONVERGE_SYMBOLS = 1000         # ...or never locked within ~3 s of acquiring (decisions improve for a while)

    def __init__(self, side, fs=240_000, ppm=0.0):
        self.side, self.fs = side, float(fs)
        self.k = -side * KS                                  # subcarrier indices relative to that station
        self.f0 = side * 200e3 + self.k * DF                 # their nominal frequencies in this channel, Hz
        self.cfo = 0.0                                       # carrier offset: our tuning error + their drift
        self.f = self.f0.copy()
        self.e0 = ppm * 1e-6                                 # the dongle's calibrated correction
        last = _LAST_E.get(round(ppm, 1))
        self.e = last if last is not None and abs(last - self.e0) <= 15e-6 else self.e0   # sample-clock error (tracked)
        self.buf = np.zeros(0, np.complex64)
        self.base = 0                                        # absolute index of buf[0]
        self.reg = np.zeros(0, np.complex64)                 # rebuilt sideband, aligned with buf
        self.out_next = 0                                    # next absolute index to output
        self.tau = None                                      # next symbol's start (absolute, fractional samples)
        self.H = None                                        # per-subcarrier channel
        self.snr_db = None
        self.locked = False
        self._bad = 0
        self._held = self.HOLD_SYMBOLS
        self._mats()

    # ---------- matrices at the current clock estimate ----------
    def _mats(self):
        fse = self.fs * (1 + self.e)
        self.f = self.f0 + self.cfo
        self._cfo_mats = self.cfo
        self.M = int(round(TU * fse))                        # DFT length (useful part)
        self.span = int(np.ceil(TSYM * fse)) + 2             # samples a rebuilt symbol may touch
        n = np.arange(max(self.M, self.span))
        self.E = np.exp(-2j * np.pi * np.outer(n[:self.M], self.f) / fse).astype(np.complex64)   # analysis
        self.G = np.exp(2j * np.pi * np.outer(n[:self.span], self.f) / fse).astype(np.complex64)  # synthesis
        self.Gc = np.conj(self.G)                            # analysis over the whole symbol (see _dft)
        self._e_mats = self.e

    def _window(self, t):
        """NRSC-5 pulse shape over one symbol (t in seconds from its start): sine-tapered edges of TCP."""
        w = np.ones_like(t)
        a = t < TCP
        w[a] = np.sin(np.pi / 2 * t[a] / TCP)
        b = t >= TU
        w[b] = np.cos(np.pi / 2 * np.clip(t[b] - TU, 0, TCP) / TCP)
        w[(t < 0) | (t >= TSYM)] = 0
        return w

    # ---------- acquisition ----------
    def _acquire(self):
        fse = self.fs * (1 + self.e)
        lag = int(round(TU * fse)); ncp = int(round(TCP * fse))
        x = self.buf
        p = x[:-lag] * np.conj(x[lag:])
        c = np.convolve(p, np.ones(ncp), "valid")
        per = TSYM * fse
        # fold onto the (fractional) symbol period in 1-sample bins
        ph = (np.arange(len(c)) % per).astype(int)
        acc = np.zeros(int(np.ceil(per)) + 1, complex)
        np.add.at(acc, ph, c)
        peak = int(np.argmax(np.abs(acc)))
        if np.abs(acc[peak]) < 4 * np.median(np.abs(acc)):
            return False                                     # no sideband structure here
        self.cfo = self._cfo_from(acc[peak], lag, fse)
        self.acq_mag = float(np.abs(acc[peak])) / max(1.0, len(c) / per)   # correlation per symbol at lock
        self._jumps = 0
        self._mats()
        # the next whole symbol after the buffer start, then estimate the channel over the buffer
        self.tau = self.base + float(peak)
        S = int((len(x) - self.span - peak) / per) - 1
        Y = np.array([self._dft(self.tau + s * per) for s in range(S)])
        dif = Y[1:] * np.conj(Y[:-1])
        phi = np.concatenate(([0.0], np.cumsum(np.angle(np.sum(dif ** 4, axis=1)) / 4)))
        Yd = Y * np.exp(-1j * phi)[:, None]
        H = np.median(np.abs(Yd), axis=0) * np.exp(1j * (np.angle(np.sum(Yd ** 4, axis=0)) / 4 + np.pi / 4))
        for _ in range(2):                                   # decision-directed refinement
            H = np.mean(Yd * np.conj(_slice(Yd / H)), axis=0)
        self.H = H * np.exp(1j * phi[-1])                    # at the last symbol's phase
        self.H0 = self.H.copy()                              # reference: the channel's tilt at lock
        self.tau += S * per                                  # resume at the symbol after those
        self.reg = np.zeros(len(self.buf), np.complex64)
        self.out_next = max(self.out_next, int(self.tau))    # earlier samples: no estimate, pass through
        return True

    def _cfo_from(self, a, lag, fse):
        """Carrier offset (within +-DF/2) from the cyclic-extension correlation a = sum x[n] x*[n+lag]: each
        subcarrier turns by -2 pi f lag/fse; compare with what the nominal ones alone would give."""
        ref = np.sum(np.exp(-2j * np.pi * self.f0 * lag / fse))
        return float(np.angle(np.conj(a) * ref)) / (2 * np.pi) * fse / lag

    SEARCH = 40                  # +- samples the timing check looks around the tracked position
    E_RANGE = 15e-6              # the clock stays within this of the dongle's calibrated correction

    def _recheck(self):
        """Once a second: measure the symbol timing and the carrier offset directly, from the cyclic-extension
        correlation over the last ~1 s (the same measurement acquisition uses, independent of the channel
        estimate). The timing correction it finds, over the time since the last check, is the clock error."""
        fse = self.fs * (1 + self.e)
        lag, ncp, per = int(round(TU * fse)), int(round(TCP * fse)), TSYM * fse
        end = int(np.floor(self.tau)) - self.base - 1
        n_sym = int(min(end, 0.9 * self.fs) / per) - 2
        if n_sym < 50:
            return
        # window sums of x[n] x*[n+lag] over the extension length, for every start in the region
        lo = int(round(self.tau - n_sym * per)) - self.base - self.SEARCH
        lo = max(lo, 0)
        hi = min(end + self.SEARCH + ncp, len(self.buf) - lag)
        seg = self.buf[lo:hi + lag]
        p = seg[:hi - lo] * np.conj(seg[lag:lag + hi - lo])
        cs = np.concatenate(([0], np.cumsum(p)))
        win = cs[ncp:] - cs[:-ncp]                       # win[j] = sum over [lo+j, lo+j+ncp)
        starts = np.array([int(round(self.tau - s_ * per)) - self.base for s_ in range(1, n_sym)]) - lo
        offs = np.arange(-self.SEARCH, self.SEARCH + 1)
        idx = starts[None, :] + offs[:, None]
        ok = (idx >= 0) & (idx < len(win))
        a = np.where(ok, win[np.clip(idx, 0, len(win) - 1)], 0).sum(axis=1)
        k = int(np.argmax(np.abs(a)))
        mag = float(np.abs(a[k])) / max(n_sym, 1)
        # the correlation has a broad, flat top (as wide as the extension): its highest point jitters with
        # noise, so take the centre of the top; and real drift is at most ~3.6 samples/s within E_RANGE
        top = np.abs(a) >= 0.6 * np.abs(a[k])
        centre = float(np.sum(offs[top] * np.abs(a[top])) / np.sum(np.abs(a[top])))
        # a safety net for large wander only: within +-4 samples the per-symbol loop aligns more finely than
        # this broad peak can (and the best cancelling needs ~1-sample alignment); beyond, step back in
        shift = 0 if abs(centre) <= 4 else int(np.clip(round(centre - np.sign(centre) * 2), -6, 6))
        new = self._cfo_from(a[k], lag, fse)
        d = (new - self.cfo + DF / 2) % DF - DF / 2                # the frequency estimate wraps at +-DF/2
        self.last_recheck = (round(new, 1), round(d, 1), round(mag / max(self.acq_mag, 1e-12), 2), shift)
        if mag < 0.4 * self.acq_mag:                               # too weak to trust (deep fade, noise)
            return
        # timing: snap to the measured symbol start; the move over the time since the last check is clock error
        if shift:
            self.tau += shift
            rot = np.exp(2j * np.pi * self.f * shift / fse)
            self.H = self.H * rot
            self.H0 = self.H0 * rot          # the fine-timing loop's reference must move too, or it steers back
            self.e += 0.3 * shift / (TSYM * self.fs * 350)          # a step since the last check: the clock lags
            self.e = min(max(self.e, self.e0 - self.E_RANGE), self.e0 + self.E_RANGE)
        # frequency: the dongle's crystal drifts (seen: several Hz/s), so follow it; a real drift can't
        # jump 50 Hz in a second, so a lone reading like that is ignored (three in a row are believed)
        if abs(d) > 50:
            self._jumps = getattr(self, "_jumps", 0) + 1
            if self._jumps < 3:
                return
        self._jumps = 0
        self.cfo += 0.6 * d

    def _dft(self, tau):
        """Subcarrier values of the symbol starting at absolute sample position tau.

        Matched to the transmitter's pulse shape: the whole symbol, cyclic extension included, is weighted by
        the same tapered window and read at the exact subcarrier frequencies (which folds the extension onto
        the start, as a 2048-point FFT receiver does). The tapers then add up so the subcarriers stay
        orthogonal; reading a plain TU-long window instead cut through the tapered edges and let each
        subcarrier pick up its neighbours, which capped both the decisions and the cancelling at ~-9 dB."""
        fse = self.fs * (1 + self.e)
        m0 = int(np.floor(tau)) - self.base
        if m0 < 0:
            return None
        seg = self.buf[m0:m0 + self.span]
        if len(seg) < self.span:
            return None
        frac = (m0 + self.base) - tau                        # samples from the symbol start (<= 0)
        t = (np.arange(self.span) + frac) / fse
        return ((seg * self._window(t).astype(np.float32)) @ self.Gc) * np.exp(-2j * np.pi * self.f * frac / fse) / self.M

    # ---------- per symbol ----------
    def _symbol(self):
        fse = self.fs * (1 + self.e)
        Y = self._dft(self.tau)
        if Y is None:
            return False
        H = self.H
        X = _slice(Y / H)
        r = Y * np.conj(X)                                   # ~ H, per subcarrier
        cphase = np.angle(np.sum(r * np.conj(H)))            # common phase step (carrier drift)
        H = H * np.exp(1j * cphase)
        # (slow carrier drift: H's rotation follows it symbol to symbol; the offset itself is re-measured
        # every second by the same cyclic-extension correlation used to acquire, see _recheck)
        X = _slice(Y / H)
        r = Y * np.conj(X)
        H = 0.94 * H + 0.06 * r                              # channel: decision-directed, ~16 symbols
        # timing: a delay d tilts the channel's phase across the subcarriers by -2 pi DF dk d / fse per step.
        # Measure the tilt against the one at lock, then take it out of both the timing and the channel,
        # so the adapting channel can't quietly absorb a drifting timing.
        # 4th power: a single subcarrier's estimate can slip a quarter turn (QPSK looks the same rotated by
        # 90 deg); harmless to the cancelling, but it reads as a timing jump and made this loop run away
        dd = H[1:] * np.conj(H[:-1]) * np.conj(self.H0[1:] * np.conj(self.H0[:-1]))
        tilt = np.angle(np.sum((dd / (np.abs(dd) + 1e-12)) ** 4)) / 4
        dk = float(self.k[1] - self.k[0])
        err = -tilt * fse / (2 * np.pi * DF * dk)            # samples; + = the symbol starts later than tau
        # real drift is a tiny fraction of a sample per symbol; a wild reading must not move the window far
        corr = float(np.clip(0.05 * err, -0.05, 0.05))
        H = H * np.exp(2j * np.pi * self.f * corr / fse)     # the window moves by corr: undo its tilt in H
        self.H = H
        ev = np.mean(np.abs(Y / H - X) ** 2)
        snr = -10 * np.log10(max(ev, 1e-6))
        self.snr_db = snr if self.snr_db is None else 0.99 * self.snr_db + 0.01 * snr   # ~0.3 s: ride out short fades
        # cancel or filter: hysteresis on a ~0.3 s average, then hold each switch ~5 s (short fades would
        # otherwise flip it back and forth every few seconds); only a deep drop overrides the hold
        want = self.snr_db >= (self.UNLOCK_DB if self.locked else self.LOCK_DB)
        self._held = getattr(self, "_held", 0) + 1
        if want != self.locked and (self._held >= self.HOLD_SYMBOLS or (self.locked and self.snr_db < self.DEEP_DB)):
            self.locked, self._held = want, 0
        self._bad = 0 if self.locked else self._bad + 1
        self._was_locked = getattr(self, "_was_locked", False) or self.locked
        if self._bad > (self.LOST_SYMBOLS if self._was_locked else self.CONVERGE_SYMBOLS):   # lost it: reacquire
            self._restart()
            return False
        # rebuild this symbol over its whole span and add it into the regeneration buffer
        m0 = int(np.floor(self.tau)) - self.base
        if self.locked and m0 >= 0:
            tt = (np.arange(self.span) + (m0 + self.base) - self.tau) / fse
            A = H * X * np.exp(2j * np.pi * self.f * ((m0 + self.base) - self.tau) / fse)
            seg = (self.G @ A.astype(np.complex64)) * self._window(tt)
            end = min(m0 + self.span, len(self.reg))
            self.reg[m0:end] += seg[:end - m0].astype(np.complex64)
        self._nsym = getattr(self, "_nsym", 0) + 1
        if self.locked and self._nsym > 3000:                # ~10 s locked: remember where the clock settled
            _LAST_E[round(self.e0 * 1e6, 1)] = self.e
        if self._nsym % 350 == 0:                            # every ~1 s
            self._recheck()
        # next symbol, with a gentle timing/clock loop
        self.tau += TSYM * fse + corr
        # the fine loop's steady corrections are clock error: integrate very gently, bounded near the
        # calibrated value (so it can't run away); the 1 s checks catch anything larger
        self.e += 0.0002 * corr / (TSYM * self.fs)
        self.e = min(max(self.e, self.e0 - self.E_RANGE), self.e0 + self.E_RANGE)
        if abs(self.e - self._e_mats) > 5e-6 or abs(self.cfo - self._cfo_mats) > 2.0:
            self._mats()
        return True

    def _restart(self):
        self.H, self.tau, self.snr_db, self.locked, self._bad, self._was_locked = None, None, None, False, 0, False
        self._held = self.HOLD_SYMBOLS                       # a fresh start may lock straight away
        self.cfo = 0.0
        self._mats()
        keep = len(self.buf) - max(0, self.out_next - self.base)    # nothing already output is needed again
        self.base += len(self.buf) - keep
        self.buf, self.reg = self.buf[-keep:] if keep else self.buf[:0], self.reg[-keep:] if keep else self.reg[:0]

    # ---------- streaming ----------
    def process(self, x):
        x = np.asarray(x, np.complex64)
        self.buf = np.concatenate((self.buf, x))
        self.reg = np.concatenate((self.reg, np.zeros(len(x), np.complex64)))
        if self.H is None:
            if len(self.buf) >= self.ACQ_S * self.fs:
                if not self._acquire():                      # nothing to lock to: drop most of the buffer
                    keep = int(0.5 * self.fs)
                    self.base += len(self.buf) - keep
                    self.buf, self.reg = self.buf[-keep:], self.reg[-keep:]
                    self.out_next = max(self.out_next, self.base)
        else:
            while self._symbol():
                pass
        # output everything no later symbol can still touch
        done = self.base + len(self.buf) if self.H is None else int(np.floor(self.tau))
        done = min(done, self.base + len(self.buf))
        if self.H is None:
            done = self.out_next + len(x)                    # pass through (delayed) until locked
        a, b = self.out_next - self.base, done - self.base
        out = (self.buf[a:b] - self.reg[a:b]) if b > a else np.zeros(0, np.complex64)
        self.out_next = max(self.out_next, done)
        # trim what's been output, keeping enough history for the next symbol
        keep_from = min(self.out_next, int(np.floor(self.tau)) if self.tau is not None else self.out_next) - self.base - 4
        keep_from -= int(1.0 * self.fs)                      # ~1 s of history for _recheck
        if self.H is not None and keep_from > 0:
            self.buf, self.reg = self.buf[keep_from:], self.reg[keep_from:]
            self.base += keep_from
        return out
