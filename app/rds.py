"""RDS via redsea: a subprocess fed raw 16-bit MPX, emitting one JSON object per group.
The process is restarted on every retune so no state leaks between stations."""
import json
import logging
import queue
import shutil
import subprocess
import threading
import time

import numpy as np

log = logging.getLogger("rds")


class RDSState:
    """Accumulates redsea group output for the currently tuned station."""

    def __init__(self):
        self.reset()

    def reset(self):
        log.info("ridebug: reset() pi=%s pi_hits=%s t=%.3f",
                 getattr(self, "pi", None), getattr(self, "pi_hits", None), time.monotonic())
        self.pi = None
        self.pi_hits = 0
        self.ps = ""
        self.partial_ps = ""
        self.rt = ""
        self.partial_rt = ""
        self.pty = None
        self.tp = None
        self.ta = None
        self.ms = None
        self.callsign = None
        self.af = []
        self.ecc = None
        self.country = None
        self.bler = None
        self.groups = 0
        self.first_group = None
        self.last_group = None
        # everything else redsea decodes
        self.long_ps = ""
        self.ptyn = ""
        self.clock = None
        self.di = {}
        self.rt_ab = None
        self.rtplus = {}            # content-type -> text (artist, title, ...)
        self.ert = ""
        self.pin = None
        self.language = None
        self.eon = {}               # other-network PI -> {ps, kilohertz, tp, ta, pty, af}
        self.oda = {}               # group type -> application name
        self.ews = None
        self.group_counts = {}
        self.ps_history = []        # distinct PS texts, oldest first (catches scrolling PS)
        self.rt_history = []
        self.callsign_uncertain = None
        self.tmc_info = {}          # TMC system info (provider, location table, encryption)
        self.tmc = []               # latest TMC traffic messages, newest last

    def update(self, g):
        """Merge one decoded group. Returns True if anything visible changed."""
        before = self.snapshot()
        self.groups += 1
        now = time.time()
        self.first_group = self.first_group or now
        self.last_group = now
        pi = g.get("pi")
        if pi:
            pi = pi.upper().replace("0X", "")
            if pi == self.pi:
                self.pi_hits += 1
            elif self.pi is None or self.pi_hits < 3:
                # a different PI, and we don't yet have a solid lock: switch to it
                self.pi, self.pi_hits = pi, 1
                self.ps = self.partial_ps = self.rt = self.partial_rt = ""
                self.af = []
                self.callsign = None
                self.ps_history, self.rt_history, self.rtplus, self.eon = [], [], {}, {}
                self.long_ps = self.ptyn = self.ert = ""
                self.pin = None
            else:
                # a stray group for some other station while solidly locked onto this one (e.g. a
                # co-channel/adjacent-channel bleed-through getting the odd group through with a
                # clean CRC): don't replace the lock, and don't let its PS/RT/AF/etc. below mix into
                # what we've already decoded for the real station -- that's how a few stray groups
                # used to leave garbage entries (e.g. in the AF list) that never got cleared out
                log.info("ridebug: update() got pi=%s -> self.pi=%s pi_hits=%s confirmed=%s t=%.3f (stray, ignored)",
                         pi, self.pi, self.pi_hits, self.pi_hits >= 3, time.monotonic())
                return False
            log.info("ridebug: update() got pi=%s -> self.pi=%s pi_hits=%s confirmed=%s t=%.3f",
                     pi, self.pi, self.pi_hits, self.pi_hits >= 3, time.monotonic())
        if "ps" in g:
            self.ps = g["ps"]
            _remember(self.ps_history, g["ps"], 12)
        if "partial_ps" in g:
            self.partial_ps = g["partial_ps"]
        if "radiotext" in g:
            self.rt = g["radiotext"]
            _remember(self.rt_history, g["radiotext"].strip(), 6)
        if "partial_radiotext" in g:
            self.partial_rt = g["partial_radiotext"]
        if "prog_type" in g:
            self.pty = g["prog_type"]
        if "tp" in g:
            self.tp = bool(g["tp"])
        if "ta" in g:
            self.ta = bool(g["ta"])
        if "is_music" in g:
            self.ms = bool(g["is_music"])
        if g.get("callsign"):
            self.callsign = g["callsign"]
        afs = []
        for key in ("alt_kilohertz", "partial_alt_kilohertz", "alt_frequencies_a", "partial_alt_frequencies",
                    "alt_freqs"):
            if isinstance(g.get(key), list):
                afs += g[key]
        if isinstance(g.get("alt_frequencies_b"), dict):
            b = g["alt_frequencies_b"]
            afs += (b.get("same_programme") or []) + (b.get("regional_variants") or [])
        if afs:
            vals = [float(v) / 1000.0 if float(v) > 1000 else float(v) for v in afs if isinstance(v, (int, float))]
            self.af = sorted(set(self.af) | {round(v, 2) for v in vals if 64 <= v <= 108.1})
        if "ecc" in g:
            self.ecc = g["ecc"]
        if "country" in g:
            self.country = g["country"]
        if "bler" in g:
            self.bler = g["bler"]
        if g.get("long_ps"):
            self.long_ps = g["long_ps"]
        if g.get("pty_name"):
            self.ptyn = g["pty_name"].strip()
        if g.get("clock_time"):
            self.clock = g["clock_time"]
        if isinstance(g.get("di"), dict):
            self.di.update(g["di"])
        if "rt_ab" in g:
            self.rt_ab = g["rt_ab"]
        rtp = g.get("radiotext_plus")
        if isinstance(rtp, dict):
            for tag in rtp.get("tags") or []:
                if tag.get("content-type") and tag.get("data"):
                    self.rtplus[tag["content-type"]] = tag["data"]
        if g.get("enhanced_radiotext"):
            self.ert = g["enhanced_radiotext"]
        if "prog_item_number" in g:
            self.pin = {"number": g["prog_item_number"], **(g.get("prog_item_started") or {})}
        if g.get("language"):
            self.language = g["language"]
        if "ews" in g:
            self.ews = g["ews"]
        if g.get("callsign_uncertain"):
            self.callsign_uncertain = g["callsign_uncertain"]
        on = g.get("other_network")
        if isinstance(on, dict) and on.get("pi"):
            e = self.eon.setdefault(on["pi"].upper().replace("0X", ""), {})
            for k in ("ps", "kilohertz", "tp", "ta", "prog_type"):
                if k in on:
                    e[k] = on[k]
            if isinstance(on.get("alt_frequencies"), list):
                e["af"] = sorted(set(e.get("af", [])) | set(on["alt_frequencies"]))
        oda = g.get("open_data_app")
        if isinstance(oda, dict) and oda.get("oda_group") and oda.get("app_name"):
            self.oda[oda["oda_group"]] = oda["app_name"]
        tmc = g.get("tmc")
        if isinstance(tmc, dict):
            info = tmc.get("system_info")
            if isinstance(info, dict):
                self.tmc_info.update(info)
            for k in ("encrypted", "encryption_id", "service_id", "location_table", "provider_name"):
                if k in tmc:
                    self.tmc_info[k] = tmc[k]
            msg = tmc.get("message")
            if isinstance(msg, dict) and msg not in self.tmc:
                self.tmc = (self.tmc + [msg])[-20:]
        if g.get("group"):
            self.group_counts[g["group"]] = self.group_counts.get(g["group"], 0) + 1
        return self.snapshot() != before

    @property
    def pi_confirmed(self):
        return self.pi is not None and self.pi_hits >= 3

    def snapshot(self):
        return {
            "pi": self.pi, "pi_hits": self.pi_hits, "pi_ok": self.pi_confirmed,
            "ps": self.ps, "partial_ps": self.partial_ps,
            "rt": self.rt, "partial_rt": self.partial_rt,
            "pty": self.pty, "tp": self.tp, "ta": self.ta, "ms": self.ms,
            "callsign": self.callsign, "af": self.af, "ecc": self.ecc,
            "country": self.country, "bler": self.bler, "groups": self.groups,
            "long_ps": self.long_ps, "ptyn": self.ptyn, "clock": self.clock, "di": self.di, "rt_ab": self.rt_ab,
            "rtplus": self.rtplus, "ert": self.ert, "pin": self.pin, "language": self.language,
            "eon": self.eon, "oda": self.oda, "ews": self.ews, "group_counts": self.group_counts,
            "ps_history": self.ps_history, "rt_history": self.rt_history,
            "callsign_uncertain": self.callsign_uncertain, "tmc_info": self.tmc_info, "tmc": self.tmc,
        }


def _remember(hist, text, keep):
    if text and text.strip() and (not hist or hist[-1] != text):
        if text in hist:
            hist.remove(text)
        hist.append(text)
        del hist[:-keep]


class Redsea:
    """Owns the redsea subprocess. feed() is called from the DSP thread and never
    blocks it; a writer thread drains a bounded queue into redsea's stdin."""

    def __init__(self, binary="redsea", args=None, fs=240000, on_group=None):
        self.binary = shutil.which(binary) or binary
        self.args = args if args is not None else ["-i", "mpx", "-r", str(fs), "-p", "-E", "-u"]
        self.on_group = on_group
        self.proc = None
        self.gen = 0
        self.q = queue.Queue(maxsize=40)
        self.lock = threading.Lock()
        self.available = shutil.which(binary) is not None or shutil.which(self.binary) is not None
        self.error = None if self.available else f"redsea binary '{binary}' not found; RDS disabled"
        threading.Thread(target=self._writer, daemon=True).start()

    def restart(self):
        if not self.available:
            return
        with self.lock:
            self._kill()
            self.gen += 1
            gen = self.gen
            try:
                self.proc = subprocess.Popen([self.binary, *self.args], stdin=subprocess.PIPE,
                                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
            except OSError as e:
                self.error = f"redsea failed to start: {e}"
                self.available = False
                return
            proc = self.proc
        # drop audio queued for the old station
        try:
            while True:
                self.q.get_nowait()
        except queue.Empty:
            pass
        threading.Thread(target=self._reader, args=(proc, gen), daemon=True).start()

    def _kill(self):
        p, self.proc = self.proc, None
        if p:
            try:
                p.stdin.close()
            except Exception:
                pass
            try:
                p.kill()
                p.wait(timeout=1)
            except Exception:
                pass

    def stop(self):
        with self.lock:
            self._kill()

    def feed(self, mpx):
        if not self.available or self.proc is None:
            return
        pcm = np.clip(mpx * 12000.0, -32767, 32767).astype("<i2").tobytes()
        try:
            self.q.put_nowait((self.gen, pcm))
        except queue.Full:
            pass  # redsea fell behind; dropping is better than stalling the DSP

    def _writer(self):
        while True:
            gen, pcm = self.q.get()
            p = self.proc
            if p is None or gen != self.gen:
                continue
            try:
                p.stdin.write(pcm)
            except (BrokenPipeError, ValueError, OSError):
                pass

    def _reader(self, proc, gen):
        for line in proc.stdout:
            if gen != self.gen:
                break
            try:
                g = json.loads(line)
            except ValueError:
                continue
            if self.on_group:
                self.on_group(gen, g)
