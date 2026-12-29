#!/usr/bin/env python3
"""fmdx-sdr: a multi-listener web SDR geared toward FM DXing.

    python3 server.py [config.toml]
"""
import asyncio
import csv
import hmac
import io
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

try:                                    # Python 3.11+
    import tomllib as _toml

    def _load_toml(path):
        with open(path, "rb") as f:
            return _toml.load(f)
except ImportError:                     # Debian 11 and older: python3-toml (or tomli)
    try:
        import tomli as _toml

        def _load_toml(path):
            with open(path, "rb") as f:
                return _toml.load(f)
    except ImportError:
        import toml as _toml

        def _load_toml(path):
            with open(path, "r", encoding="utf-8") as f:
                return _toml.load(f)

import numpy as np
from aiohttp import web, WSMsgType

import audio
import dxdb
import fmlist
import hdradio
import prop
import receiver as rxmod
import sources
from rds import RDSState, Redsea

log = logging.getLogger("fmdx-sdr")
HERE = Path(__file__).resolve().parent

DEFAULTS = {
    "server": {"host": "0.0.0.0", "port": 8073, "title": "FM DX SDR", "admin_password": "",
               "max_listeners": 25, "chat": True},
    "receiver": {"source": "soapy", "device": "driver=rtlsdr", "sample_rate": 2_400_000, "gain": "auto",
                 "ppm": 0, "start_freq_mhz": 101.5, "start_mode": "wfm", "fft_size": 2048, "settings": {},
                 "optimize_on_load_minutes": 30,
                 # the gain optimizer's sweep, restricted to this range inside the broadcast FM band
                 # (87-108 MHz) only -- elsewhere (e.g. the 162 MHz calibration carrier) it still
                 # sweeps the full OPTIMIZE_GAINS range, which can genuinely need much higher gain.
                 # Narrower than the full range means fewer steps, so a faster optimize; tune it to
                 # whatever this receiver/antenna's real FM stations need. Live-editable from the
                 # admin panel, which persists the change (survives a restart).
                 "fm_gain_min": 7.7, "fm_gain_max": 28.0},
    "rds": {"redsea": "redsea", "args": None},
    "location": {"lat": 0.0, "lon": 0.0, "name": ""},
    "dx": {"db_path": "data/fmdx.sqlite", "fmdx_db": True, "fcc_db": True, "fcc_radius_km": 475,
           "refresh_days": 7, "formats": True, "band": "na", "scan_threshold_db": 8.0, "scan_dwell_s": 8.0},
    "policy": {"tune": "open"},
    "propagation": {"enabled": True, "proven_mi": 100, "domain": "", "tropo_min_km": 400, "tropo_near_km": 250,
                    "tropo_local_min_km": 150},
    # automated FMLIST "special log" (tropo/Es) submission for RDS-confirmed catches past a distance
    # threshold, logged in directly as your own FMLIST account. Off by default: it needs your own
    # FMLIST email/password and OM ID below.
    "fmlist": {"enabled": False, "om_id": "", "email": "", "password": "",
               "min_distance_mi": 0, "tropo_max_mi": 600, "relog_hours": 24},
    "audio": {"opus_bitrate": 96000},
    "hd": {"enabled": True},
    # possible stations listed for the tuned channel
    "nearby": {"radius_mi": 200, "max": 30},
    # directional antenna: heading is set by an admin, or posted by a sensor to /api/antenna
    "antenna": {"beamwidth_deg": 60},
    # frequency (ppm) calibration against a carrier whose frequency is known to be exact
    "idle_scan": {"enabled": True, "idle_minutes": 5, "dwell_s": 5.0, "max_dwell_s": 10.0, "record_new": True},
    "calibration": {"enabled": True, "freq_mhz": 162.45, "every_minutes": 60, "warmup_minutes": 10,
                    "only_when_idle": True, "max_overdue_hours": 6, "min_snr_db": 10.0,
                    "max_ppm": 150},
    # disk budget for data/recordings/ (the idle scan's saved catches); a manual recording checks
    # min_free_mb too, but is never counted against max_total_mb since it isn't kept on the server.
    # Kept modest by default since this runs on everything from a Raspberry Pi SD card to a VPS.
    "recordings": {"max_total_mb": 512, "min_free_mb": 500, "manual_max_seconds": 120},
}

CALL_RE = dxdb.CALL_RE

# R820T/R828D gain steps (dB), as librtlsdr reports them. Used verbatim for an rtlsdr device; any other
# SoapySDR driver (e.g. Airspy) gets a generic step list built from its own reported gain range instead
# (see Hub.__init__), since its tuner doesn't have these particular discrete steps.
TUNER_GAINS = [0.0, 0.9, 1.4, 2.7, 3.7, 7.7, 8.7, 12.5, 14.4, 15.7, 16.6, 19.7, 20.7, 22.9, 25.4, 28.0, 29.7,
               32.8, 33.8, 36.4, 37.2, 38.6, 40.2, 42.1, 43.4, 43.9, 44.5, 48.0, 49.6]


def overload_step(prev, cur):
    """Why the step from one gain to the next overloads the tuner (None if it doesn't).
    prev, cur: (gain dB, tuned channel dBFS, strongest station dBFS, noise floor dBFS).
    A real signal moves 1:1 with the gain and with every other real signal; overload products
    (intermod) grow 2-3 dB per dB, and a saturating front end stops growing at all."""
    dg = cur[0] - prev[0]
    dc, ds, df = cur[1] - prev[1], cur[2] - prev[2], cur[3] - prev[3]
    if dc - max(ds, 0.0) >= 1.5 and dc >= 2.0:
        return "intermod on this channel"
    if df - dg >= 1.5:
        return "noise floor rising faster than the gain"
    if dg >= 1.0 and ds < 0.5 * dg:
        return "tuner saturating on the strongest station"
    return None


def pick_gain(rows):
    """(chosen gain, reason) from an ascending gain sweep [(gain, channel, strongest, floor, meter_snr)]:
    the gain with the best meter_snr seen -- the receiver's own live SNR meter (the same number shown
    in the UI), not a separate estimate computed here, since it's already tuned against what actually
    sounds good, and (confirmed against several real channels) shows a clean, well-defined peak rather
    than a flat, noisy one -- so the nominal best point really is the best one, no hedging needed.
    Gains flagged as the channel-specific "intermod on this channel" case are excluded -- there, the
    inflated "channel" reading is an overload product, not real signal, so even the meter's SNR built
    from it can't be trusted."""
    ok = [r for i, r in enumerate(rows)
          if i == 0 or overload_step(rows[i - 1], r) != "intermod on this channel"]
    best = max(ok, key=lambda r: r[4])
    return best[0], f"best measured SNR ({best[4]:.1f} dB)"


# what the optimizer steps through: denser where the best gain usually is
OPTIMIZE_GAINS = [0.0, 2.7, 7.7, 8.7, 12.5, 14.4, 15.7, 16.6, 19.7, 20.7, 22.9, 25.4, 28.0, 32.8, 36.4, 40.2, 44.5, 49.6]

BANDS = {
    "na": {"start": 87.9, "stop": 107.9, "step": 0.2},
    "eu": {"start": 87.5, "stop": 108.0, "step": 0.1},
    "jp": {"start": 76.0, "stop": 95.0, "step": 0.1},
}


def load_config(path):
    cfg = json.loads(json.dumps(DEFAULTS))
    if path and os.path.exists(path):
        user = _load_toml(path)
        for sec, vals in user.items():
            cfg.setdefault(sec, {}).update(vals)
    return cfg


class Client:
    def __init__(self, ws, ip):
        self.ws = ws
        self.ip = ip
        self.q = asyncio.Queue(maxsize=120)
        self.codec = "opus"
        self.admin = False
        self.nick = None
        self.tune_times = []
        self.last_chat = 0.0
        self.program = None             # None = analog, else HD program index (0 = HD1)
        self.fft = True
        self.connected = time.time()
        self.bytes_sent = 0
        self.dropped = 0

    def put(self, item):
        try:
            self.q.put_nowait(item)
            self.bytes_sent += len(item)
        except asyncio.QueueFull:
            self.dropped += 1                            # slow client: drop rather than stall everyone

    def send_json(self, obj):
        self.put(json.dumps(obj, separators=(",", ":")))


class Hub:
    def __init__(self, cfg, loop):
        self.cfg = cfg
        self.loop = loop
        self.clients = set()
        self.locked = cfg["policy"]["tune"] == "admin"
        self.scan_task = None
        self.scan_state = None
        self.idle_task = None           # background band scan while nobody is connected
        self.idle_known_ips = None      # IPs tolerated during the current pass (see idle_scan())
        self.idle_since = time.monotonic()
        self._rec_buf = None            # {"audio": [...], "groups": [...]} while any recording (idle-scan or manual) is active
        self._manual_rec_busy = False
        self._manual_downloads = {}     # token -> Path, for one-time manual-recording zip downloads
        self.started = time.monotonic()
        self.optimize_task = None
        self.last_optimize = 0.0
        self._stats_prev = None

        loc = cfg["location"]
        self.qth_set = bool(loc["lat"] or loc["lon"])
        dbp = Path(cfg["dx"]["db_path"])
        if not dbp.is_absolute():
            dbp = HERE / dbp
        dbp.parent.mkdir(parents=True, exist_ok=True)
        self.db = dxdb.DXDB(str(dbp), loc["lat"], loc["lon"])
        self.recordings_dir = dbp.parent / "recordings"

        self.rds_state = RDSState()
        self.redsea = Redsea(cfg["rds"]["redsea"], cfg["rds"]["args"], rxmod.CH_RATE, on_group=self._group_from_thread)
        self.tx = None
        self.tx_pi = None
        self.tx_ps = None
        self.session_logged = 0.0
        self.session_ps_logged = False
        self.hd_logged = 0.0
        self._rds_flush_pending = False
        # False: not tracking (canceller off). None: tracking, nothing was confirmed just before it
        # went on. A PI string: tracking, that was the confirmed station just before it went on.
        self._pre_ccc_pi = False
        self._cci_was_confirmed = False

        self.opus = None
        if audio.opus_available():
            try:
                self.opus = audio.OpusEncoder(48000, 2, cfg["audio"]["opus_bitrate"])
            except Exception as e:
                log.warning("opus unavailable: %s", e)
        self.want_pcm = False

        # the last calibration survives restarts; config.toml's ppm is only the starting point
        self.calib_task = None
        self.calib_info = None
        saved = self.db.meta("calib")
        if saved:
            try:
                self.calib_info = json.loads(saved)
            except ValueError:
                pass
        ppm = self.calib_info["ppm"] if self.calib_info else float(cfg["receiver"]["ppm"])
        self.last_calib = self.calib_info["time"] if self.calib_info else 0.0
        src = sources.make_source(dict(cfg["receiver"], ppm=ppm,
                                       start_center=cfg["receiver"]["start_freq_mhz"] * 1e6 + 250_000))
        cbs = {
            "state": lambda s: self._hop(self.broadcast_json, {"type": "state", **self._state(s)}),
            "retuned": lambda s: self._hop(self._on_retuned, s),
            "fft": lambda b: self._hop(self.broadcast_bin, b"\x01" + b),
            "meter": lambda m: self._hop(self._on_meter, m),
            "audio": self._on_audio_thread,
            "error": lambda e: self._hop(self.broadcast_json, {"type": "error", "msg": e}),
        }
        self.rx = rxmod.Receiver(src, self.redsea, cbs, cfg["receiver"])
        if "rtlsdr" in cfg["receiver"].get("device", "driver=rtlsdr"):
            self.gains, self.optimize_gains = TUNER_GAINS, OPTIMIZE_GAINS
        else:
            try:
                lo, hi = self.rx.src.gain_range()
            except Exception:
                lo, hi = 0.0, 40.0
            step = max(1.0, round((hi - lo) / 20.0))     # ~20 steps across whatever range the driver reports
            self.gains = [round(lo + i * step, 1) for i in range(int((hi - lo) / step) + 1)]
            self.optimize_gains = self.gains
        rc = cfg["receiver"]
        self.fm_gain_min = self._meta_override("fm_gain_min", float(rc["fm_gain_min"]))
        self.fm_gain_max = self._meta_override("fm_gain_max", float(rc["fm_gain_max"]))
        ic = cfg["idle_scan"]
        self.idle_enabled = self._meta_override("idle_enabled", bool(ic["enabled"]), bool)
        self.idle_minutes = self._meta_override("idle_minutes", float(ic["idle_minutes"]))
        self.idle_dwell_s = self._meta_override("idle_dwell_s", float(ic["dwell_s"]))
        self.idle_max_dwell_s = self._meta_override("idle_max_dwell_s", float(ic["max_dwell_s"]))
        self.idle_record_new = self._meta_override("idle_record_new", bool(ic["record_new"]), bool)
        self.meter = {}
        self.nearby = {"freq": None, "stations": []}
        self.antenna = {"heading": None, "beamwidth": float(cfg["antenna"]["beamwidth_deg"])}
        pc = cfg["propagation"]
        self.fmlist_domain = pc["domain"] or cfg["server"]["title"]
        self.prop = prop.Propagation(cfg["location"]["lat"], cfg["location"]["lon"], places=self.db,
                                     proven_mi=pc["proven_mi"], domain=self.fmlist_domain,
                                     tropo_min_km=pc["tropo_min_km"], tropo_near_km=pc["tropo_near_km"],
                                     tropo_local_min_km=pc["tropo_local_min_km"]) \
            if self.qth_set and pc["enabled"] else None
        if self.prop:
            try:
                self.prop.restore(json.loads(self.db.meta("prop_state") or "{}"))
            except Exception:
                pass
        fc = cfg["fmlist"]
        self.fmlist = fmlist.FMListClient(
            fc, min_distance_mi=fc["min_distance_mi"] or pc["proven_mi"],
            tropo_max_mi=fc["tropo_max_mi"]) if self.qth_set else None
        try:
            self.antenna.update(json.loads(self.db.meta("antenna") or "{}"))
            self.antenna["beamwidth"] = float(cfg["antenna"]["beamwidth_deg"])
        except ValueError:
            pass

        # HD Radio: decoded from the same IQ; each listener picks their own program
        self.hd = None
        self.hd_error = None
        self.hd_info = None
        self.hd_live = set()
        self.hd_wanted = frozenset()
        self.hd_enc = {}                # program -> OpusEncoder, used only from the HD pacer thread
        self.hd_call = None
        if cfg["hd"]["enabled"]:
            ok, why = hdradio.available()
            if ok:
                self.hd = hdradio.HDRadio(self.rx.fs, self._on_hd_audio_thread,
                                          lambda i: self._hop(self._on_hd_info, i))
                self.rx.hd = self.hd
            else:
                self.hd_error = why
                log.warning("HD Radio disabled: %s", why)
        else:
            self.hd_error = "HD Radio is turned off in config.toml"

    # ---------- thread hopping ----------
    def _hop(self, fn, *a):
        self.loop.call_soon_threadsafe(fn, *a)

    def _group_from_thread(self, gen, g):
        self._hop(self._on_group, gen, g)

    def _on_audio_thread(self, st):
        i16 = audio.to_i16(st)
        if self._rec_buf is not None:
            self._rec_buf["audio"].append(i16.copy())
        packets = self.opus.encode(i16) if self.opus else []
        pcm = i16.tobytes() if (self.want_pcm or not self.opus) else None
        self._hop(self._send_audio, packets, pcm)

    def _on_hd_audio_thread(self, program, st):
        if program not in self.hd_wanted:
            return                      # nobody is listening to this program: don't spend CPU encoding it
        enc = self.hd_enc.get(program)
        if enc is None and self.opus:
            try:
                enc = self.hd_enc[program] = audio.OpusEncoder(48000, 2, self.cfg["audio"]["opus_bitrate"])
            except Exception:
                enc = None
        i16 = audio.to_i16(st)
        packets = enc.encode(i16) if enc else []
        pcm = i16.tobytes() if (self.want_pcm or not enc) else None
        self._hop(self._send_hd_audio, program, packets, pcm)

    # ---------- broadcasting ----------
    def broadcast_json(self, obj):
        s = json.dumps(obj, separators=(",", ":"))
        for c in self.clients:
            c.put(s)

    def broadcast_bin(self, b):
        for c in self.clients:
            if c.fft or b[:1] != b"\x01":
                c.put(b)

    def _send_audio(self, packets, pcm):
        for c in self.clients:
            if c.program is not None and c.program in self.hd_live:
                continue                # this listener is on an HD program that's playing
            self._put_audio(c, packets, pcm)

    def _send_hd_audio(self, program, packets, pcm):
        if program not in self.hd_live:
            return
        for c in self.clients:
            if c.program == program:
                self._put_audio(c, packets, pcm)

    def _put_audio(self, c, packets, pcm):
        if c.codec == "opus" and self.opus:
            for p in packets:
                c.put(b"\x02" + p)
        elif pcm is not None:
            c.put(b"\x03" + pcm)

    def _state(self, s=None):
        s = s or self.rx.state()
        return {**s, "locked": self.locked, "scanning": self.scan_task is not None and not self.scan_task.done(),
                "optimizing": self._optimizing(), "calibrating": self._calibrating(), "cci": self._cci_confirmed()}

    def _optimizing(self):
        return self.optimize_task is not None and not self.optimize_task.done()

    def _calibrating(self):
        return self.calib_task is not None and not self.calib_task.done()

    def _busy(self):
        """Something that needs the tuner to itself is running."""
        return bool(self.scan_task and not self.scan_task.done()) or self._optimizing() or self._calibrating() \
            or self._idle_scanning()

    def _idle_scanning(self):
        return self.idle_task is not None and not self.idle_task.done()

    def _cci_confirmed(self):
        """True only once switching the co-channel canceller on has actually revealed a different,
        independently-confirmed station -- not just a fainter/degraded copy of the same one, which is
        what a multipath echo of the same transmitter looks like to it (same math, same D/U reading,
        but nothing new decodes). That comparison is the only reliable way to tell the two apart."""
        if not self.rx.ccc_on or self._pre_ccc_pi is False:
            return False
        return bool(self.rds_state.pi_confirmed and self.rds_state.pi != self._pre_ccc_pi)

    # ---------- receiver events ----------
    def _on_retuned(self, s):
        log.info("ridebug: _on_retuned() freq=%.3f redsea.gen=%s t=%.3f",
                 s.get("freq", 0) / 1e6, self.redsea.gen, time.monotonic())
        self.rds_state.reset()
        self.tx = None
        self.tx_pi = None
        self.tx_ps = None
        self.session_logged = 0.0
        self.session_ps_logged = False
        self.hd_logged = 0.0
        self.hd_call = None
        self.broadcast_json({"type": "state", **self._state(s)})
        self.broadcast_json({"type": "rds", **self.rds_state.snapshot()})
        self.broadcast_json({"type": "tx", "tx": None})
        self._update_nearby(s["freq"], s["mode"])

    def _update_nearby(self, freq=None, mode=None):
        """Stations that could be on the tuned FM channel (shown until RDS identifies one)."""
        st = self.rx.state()
        freq, mode = freq or st["freq"], mode or st["mode"]
        nb = self.cfg["nearby"]
        stations = []
        if mode == "wfm" and 76e6 <= freq <= 108.1e6 and self.qth_set:
            stations = self.db.nearby(freq, float(nb["radius_mi"]) * 1.609344,
                                      self.prop.snapshot() if self.prop else None, self.antenna)[: int(nb["max"])]
        self.nearby = {"freq": freq, "radius_mi": nb["radius_mi"], "stations": stations}
        self.broadcast_json({"type": "nearby", **self.nearby})

    def set_antenna(self, heading, by):
        self.antenna = {"heading": None if heading is None else round(float(heading)) % 360,
                        "time": time.time(), "by": by,
                        "beamwidth": float(self.cfg["antenna"]["beamwidth_deg"])}
        self.db.set_meta("antenna", json.dumps(self.antenna))
        self.broadcast_json({"type": "antenna", "antenna": self.antenna})
        self._update_nearby()                       # the ranking includes the antenna's gain

    def prop_loop(self):
        """Background thread: refresh the tropo/Es feeds while anyone is listening (every 30 min otherwise)."""
        last = 0.0
        while True:
            now = time.time()
            if self.prop.due(now) and (self.clients or now - last >= 1800):
                last = now
                changed = self.prop.poll(now)
                self.db.set_meta("prop_state", json.dumps(self.prop.state()))
                if changed or self.prop.err:
                    self._hop(self.broadcast_json, {"type": "prop", **self.prop.snapshot()})
                    self._hop(self._update_nearby)          # openings change who could be on the channel
            time.sleep(20)

    def _on_meter(self, m):
        self.meter = m
        self.broadcast_json({"type": "meter", **m})

    def _on_group(self, gen, g):
        log.info("ridebug: _on_group() gen=%s redsea.gen=%s pi=%s rec_buf_active=%s t=%.3f",
                 gen, self.redsea.gen, g.get("pi"), self._rec_buf is not None, time.monotonic())
        if gen != self.redsea.gen:
            return
        if self._rec_buf is not None:
            self._rec_buf["groups"].append({"t": round(time.time(), 2), **g})
        if self.rds_state.update(g):
            if not self._rds_flush_pending:
                self._rds_flush_pending = True
                self.loop.call_later(0.2, self._flush_rds)
        st = self.rds_state
        cci = self._cci_confirmed()
        if cci != self._cci_was_confirmed:
            self._cci_was_confirmed = cci
            self.broadcast_json({"type": "state", **self._state()})
        if st.pi_confirmed and st.pi != self.tx_pi:
            self.tx_pi = st.pi
            self._identify()
        elif st.pi_confirmed and st.ps and st.ps != self.tx_ps and not (self.tx or {}).get("found"):
            # PI didn't identify it (possibly a wrong PI): try again by PS name
            self.tx_ps = st.ps
            self._identify()
        if st.pi_confirmed:
            now = time.time()
            ps_ready = bool(st.ps) and not self.session_ps_logged
            if self.session_logged == 0 or now - self.session_logged > 60 or ps_ready:
                self.session_logged = now
                self.session_ps_logged = self.session_ps_logged or bool(st.ps)
                self._log()

    def _flush_rds(self):
        self._rds_flush_pending = False
        snap = self.rds_state.snapshot()
        if not snap.get("callsign") and snap.get("pi"):
            snap["callsign_derived"] = dxdb.pi_to_callsign(snap["pi"])
        self.broadcast_json({"type": "rds", **snap})

    def _identify(self):
        st = self.rds_state
        self.tx = self.db.identify(self.rx.freq, st.pi, st.ps or st.partial_ps, st.callsign, self.hd_call)
        self.broadcast_json({"type": "tx", "tx": self.tx})

    def _on_hd_info(self, info):
        self.hd_info = info
        self.hd_live = {p["program"] for p in info.get("programs", []) if p.get("live")}
        self.broadcast_json({"type": "hd", "hd": info})
        # HD stations announce their real call sign: the strongest evidence against a false RDS PI
        name = (info.get("name") or "").strip().upper()
        call = name if CALL_RE.match(name) else None
        if call and call != self.hd_call:
            self.hd_call = call
            self._identify()
            if self.rds_state.pi_confirmed:
                self._log()
        # no RDS (or not yet): log the station by its HD call sign, refreshed once a minute while in sync
        if self.hd_call and info.get("sync") and not self.rds_state.pi_confirmed:
            now = time.time()
            if now - self.hd_logged > 60:
                self.hd_logged = now
                self._log()

    def _update_hd_wanted(self):
        self.hd_wanted = frozenset(c.program for c in self.clients if c.program is not None)

    def _log(self):
        st = self.rds_state
        if self.tx is None:
            self._identify()
        pi = st.pi if st.pi_confirmed else None             # unconfirmed RDS: an HD-only entry
        snr = self.meter.get("snr")
        entry, new = self.db.log_hit(self.rx.freq, pi, st.ps or None if pi else None, st.rt or None if pi else None,
                                     snr, self.tx, st.callsign if pi else None)
        if entry:
            self.broadcast_json({"type": "log_entry", "entry": entry})
            # automated FMLIST logging only for RDS-confirmed catches: an HD-only entry has already
            # had its own false-positive history this session, and isn't worth risking on a shared log
            if self.fmlist and pi is not None and self.fmlist.eligible(
                    entry.get("dist_km"), entry.get("fmlist_id"), entry.get("fmlist_logged_at")):
                self.loop.create_task(self._fmlist_submit(entry))

    async def _fmlist_submit(self, entry):
        ok = await self.fmlist.submit(fmlist_id=entry["fmlist_id"], dist_km=entry["dist_km"],
                                      bearing=entry.get("bearing"), pi=entry.get("pi"), ps=entry.get("ps"))
        if ok:
            self.db.mark_fmlist_logged(entry["rowid"])
            self.broadcast_json({"type": "fmlist_logged", "call": entry.get("call"), "freq_khz": entry["freq_khz"],
                                 "dist_km": entry["dist_km"], "propa": self.fmlist.classify(entry["dist_km"])})

    # ---------- client commands ----------
    def _range_msg(self):
        lo, hi = self.rx.min_freq / 1e6, self.rx.max_freq / 1e6
        why = " (the tuner can't receive below 24 MHz without an upconverter)" if lo >= 24 else ""
        return f"This receiver tunes {lo:g} to {hi:g} MHz{why}."

    def can_tune(self, c):
        if c.admin:
            return True
        if self.locked or self._busy():
            return False
        now = time.monotonic()
        c.tune_times = [t for t in c.tune_times if now - t < 1.0]
        if len(c.tune_times) >= 15:
            return False
        c.tune_times.append(now)
        return True

    async def handle(self, c, msg):
        t = msg.get("type")
        if t == "hello":
            c.codec = "opus" if msg.get("codec") == "opus" and self.opus else "pcm"
            self.want_pcm = any(x.codec == "pcm" for x in self.clients)
            c.send_json(self.hello_payload(c))
            # re-optimize gain when someone opens the page, unless it was done recently
            every = self.cfg["receiver"]["optimize_on_load_minutes"]
            if every is not False and every is not None and float(every) >= 0 and msg.get("page_load") \
                    and time.time() - self.last_optimize >= float(every) * 60:
                self.start_optimize()
        elif t == "optimize":
            if not self.can_tune(c):
                c.send_json({"type": "error", "msg": "Tuning is locked right now."})
                return
            self.start_optimize()
        elif t in ("tune", "mode", "mono", "gain", "ccc", "sca", "hdadj", "nr", "afilt"):
            if not self.can_tune(c):
                c.send_json({"type": "error", "msg": "Tuning is locked right now."})
                return
            if t == "tune":
                f = float(msg["freq"]) * 1e6
                lo, hi = self.rx.min_freq, self.rx.max_freq
                if not (lo <= f <= hi):
                    c.send_json({"type": "error", "msg": self._range_msg()})
                    return
                self._pre_ccc_pi, self._cci_was_confirmed = False, False   # a new channel: stop tracking
                self.rx.submit("tune", freq=f)
            elif t == "mode":
                self.rx.submit("mode", mode=msg.get("mode"), bw=msg.get("bw"))
            elif t == "gain":           # shared, like tuning: it changes the tuner for everyone
                g = msg.get("gain")
                if g != "auto":
                    g = float(g)
                    if not 0 <= g <= 60:
                        return
                self.rx.submit("gain", gain=g)
            elif t == "hdadj":          # shared: the HD-adjacent filter changes everyone's audio
                self.rx.submit("hdadj_on", on=bool(msg.get("on")))
            elif t == "nr":              # shared: the de-hiss filter changes everyone's audio
                self.rx.submit("nr_on", on=bool(msg.get("on")))
            elif t == "afilt":           # shared: the adjacent-channel filter changes everyone's audio
                self.rx.submit("afilt_on", on=bool(msg.get("on")))
            elif t == "sca":            # shared: everyone hears the subcarrier
                fc = msg.get("fc")
                self.rx.submit("sca", fc=int(fc) if fc else None)
            elif t == "ccc":            # shared: everyone hears the weaker station
                d = msg.get("depth")
                on = bool(msg.get("on", self.rx.ccc_on))
                if on and not self.rx.ccc_on:
                    self._pre_ccc_pi = self.rds_state.pi if self.rds_state.pi_confirmed else None
                elif not on:
                    self._pre_ccc_pi = False
                self.rx.submit("ccc", on=on, depth=None if d is None else float(d) / 100)
            else:
                self.rx.submit("mono", mono=bool(msg.get("mono")))
        elif t == "program":            # per-listener: doesn't affect anyone else
            p = msg.get("program")
            c.program = int(p) if p is not None and 0 <= int(p) < 8 else None
            self._update_hd_wanted()
            c.send_json({"type": "program", "program": c.program})
        elif t == "fft":                # per-listener: spectrum/waterfall hidden, stop sending frames
            c.fft = bool(msg.get("on", True))
        elif t == "auth":
            pw = self.cfg["server"]["admin_password"]
            ok = bool(pw) and hmac.compare_digest(str(msg.get("password", "")), pw)
            c.admin = ok
            c.send_json({"type": "auth", "ok": ok})
        elif t == "admin":
            if not c.admin:
                c.send_json({"type": "error", "msg": "Admin only."})
                return
            await self.admin(c, msg)
        elif t == "chat" and self.cfg["server"]["chat"]:
            now = time.monotonic()
            text = str(msg.get("text", ""))[:200].strip()
            nick = str(msg.get("nick", "") or "listener")[:16].strip() or "listener"
            if not text or now - c.last_chat < 1.0:
                return
            c.last_chat = now
            item = {"nick": nick, "text": text, "ts": time.time(), "admin": c.admin}
            self.db.add_chat(nick, text, c.admin, item["ts"])
            self.broadcast_json({"type": "chat", **item})

    async def admin(self, c, msg):
        a = msg.get("action")
        if a == "lock":
            self.locked = bool(msg.get("on", True))
            self.broadcast_json({"type": "state", **self._state()})
        elif a == "gain":
            self.rx.submit("gain", gain=msg.get("gain"))
        elif a == "center":
            self.rx.submit("center", center=float(msg["center"]) * 1e6)
        elif a == "tuner_bw":           # the tuner's analog filter, Hz (0: the driver's default)
            self.rx.submit("tuner_bw", bw=float(msg.get("bw") or 0))
        elif a == "scan_start":
            if not self._busy():
                self.scan_task = asyncio.create_task(self.scan())
        elif a == "scan_stop":
            if self.scan_task:
                self.scan_task.cancel()
        elif a == "clear_log":
            self.db.clear_log()
            self.broadcast_json({"type": "log", "entries": []})
        elif a == "delete_log":
            fk = msg.get("freq_khz")
            if fk is not None and self.db.delete_log_entry(round(float(fk)), msg.get("pi")):
                self.broadcast_json({"type": "log", "entries": self.db.log_entries(300)})
        elif a == "refresh_db":
            asyncio.get_running_loop().run_in_executor(None, self.refresh_db, True)
        elif a == "antenna":
            h = msg.get("heading")
            if h is not None and not (0 <= float(h) <= 360):
                return
            aim = str(msg.get("aim") or "").strip()[:16]          # call sign, when aimed from the station list
            self.set_antenna(h, f"admin, aimed at {aim}" if aim else "admin")
        elif a == "stats":
            c.send_json({"type": "stats", **self._compute_stats()})
        elif a == "fm_gain_range":
            try:
                gmin, gmax = float(msg["min"]), float(msg["max"])
            except (KeyError, TypeError, ValueError):
                return
            if not (0 <= gmin < gmax <= 60):
                c.send_json({"type": "error", "msg": "Gain range should be two dB values, low to high."})
                return
            self.fm_gain_min, self.fm_gain_max = gmin, gmax
            self.db.set_meta("fm_gain_min", gmin)
            self.db.set_meta("fm_gain_max", gmax)
            self.broadcast_json({"type": "fm_gain_range", "min": gmin, "max": gmax})
        elif a == "idle_scan_now":
            if self._busy():
                c.send_json({"type": "error", "msg": "The tuner's already busy with something else."})
                return
            self.idle_task = asyncio.create_task(self.idle_scan(manual=True))
        elif a == "idle_scan_stop":
            if self.idle_task:
                self.idle_task.cancel()
        elif a == "idle_scan_config":
            try:
                minutes, dwell, longest = float(msg["idle_minutes"]), float(msg["dwell_s"]), float(msg["max_dwell_s"])
            except (KeyError, TypeError, ValueError):
                return
            if not (0 <= minutes <= 1440 and 0.5 <= dwell <= 120 and dwell <= longest <= 300):
                c.send_json({"type": "error", "msg": "Check the idle scan numbers: dwell must be at "
                                                       "most the max dwell, minutes/seconds in sane ranges."})
                return
            enabled, record_new = bool(msg.get("enabled", True)), bool(msg.get("record_new", True))
            self.idle_enabled, self.idle_minutes = enabled, minutes
            self.idle_dwell_s, self.idle_max_dwell_s, self.idle_record_new = dwell, longest, record_new
            for k, v in (("idle_enabled", enabled), ("idle_minutes", minutes), ("idle_dwell_s", dwell),
                         ("idle_max_dwell_s", longest), ("idle_record_new", record_new)):
                self.db.set_meta(k, v)
            self.broadcast_json({"type": "idle_scan_config", **self._idle_scan_config()})
        elif a == "idle_scan_defaults":
            for k in ("idle_enabled", "idle_minutes", "idle_dwell_s", "idle_max_dwell_s", "idle_record_new"):
                self.db.delete_meta(k)
            ic = self.cfg["idle_scan"]
            self.idle_enabled, self.idle_minutes = bool(ic["enabled"]), float(ic["idle_minutes"])
            self.idle_dwell_s, self.idle_max_dwell_s = float(ic["dwell_s"]), float(ic["max_dwell_s"])
            self.idle_record_new = bool(ic["record_new"])
            self.broadcast_json({"type": "idle_scan_config", **self._idle_scan_config()})
        elif a == "capture":
            # save a few seconds of the tuned channel's IQ (240 kHz complex float32) to data/
            secs = min(30.0, max(1.0, float(msg.get("seconds", 10))))
            st = self.rx.state()
            path = os.path.join(self.recordings_dir.parent,
                                f"capture-{st['freq'] / 1e6:.3f}MHz-{time.strftime('%Y%m%d-%H%M%S')}.cf32")

            def saved(iq):
                iq.tofile(path)
                log.info("captured %.1f s of %.3f MHz to %s", len(iq) / 240_000, st["freq"] / 1e6, path)
            self.rx.submit("capture", seconds=secs, done=saved)
        elif a == "record":
            # a fuller manual recording (IQ + audio + RDS), zipped and handed back as a one-time download
            self.loop.create_task(self.manual_record(c, msg.get("seconds", 20)))
        elif a == "calibrate":
            if self._busy():
                c.send_json({"type": "error", "msg": "The tuner is busy; try again in a moment."})
            else:
                self.start_calibrate("admin")
        elif a == "pi_override":
            # mark a PI on a frequency as belonging to another station (call=None clears it)
            freq = float(msg["freq"]) * 1e6
            pi = str(msg["pi"]).upper().replace("0X", "")[:4]
            call = (str(msg.get("call") or "").strip().upper() or None)
            if call and not CALL_RE.match(call):
                c.send_json({"type": "error", "msg": f"{call} doesn't look like a call sign"})
                return
            self.db.set_override(freq, pi, call)
            self.broadcast_json({"type": "overrides", "overrides": self.db.overrides()})
            if round(freq / 1000) == round(self.rx.freq / 1000) and pi == self.rds_state.pi:
                self._identify()
                if self.rds_state.pi_confirmed:
                    self._log()

    def _idle_scan_config(self):
        return {"enabled": self.idle_enabled, "idle_minutes": self.idle_minutes, "dwell_s": self.idle_dwell_s,
                "max_dwell_s": self.idle_max_dwell_s, "record_new": self.idle_record_new,
                "defaults": {"enabled": bool(self.cfg["idle_scan"]["enabled"]),
                            "idle_minutes": float(self.cfg["idle_scan"]["idle_minutes"]),
                            "dwell_s": float(self.cfg["idle_scan"]["dwell_s"]),
                            "max_dwell_s": float(self.cfg["idle_scan"]["max_dwell_s"]),
                            "record_new": bool(self.cfg["idle_scan"]["record_new"])}}

    def _compute_stats(self):
        """A point-in-time snapshot for the admin stats panel: error counts (SDR overflows, dropped
        slow-client messages) and rough throughput, both as totals and as a rate since the last time
        this was computed (so repeated calls -- e.g. a refresh button -- show a live-ish rate)."""
        now = time.time()
        total_bytes = sum(c.bytes_sent for c in self.clients)
        total_dropped = sum(c.dropped for c in self.clients)
        overflows = self.rx.state().get("overflows", 0)
        prev, rates = self._stats_prev, {}
        if prev:
            dt = max(now - prev[0], 0.001)
            rates = {"bytes_per_s": round((total_bytes - prev[1]) / dt),
                     "dropped_per_s": round((total_dropped - prev[2]) / dt, 3),
                     "overflows_per_s": round((overflows - prev[3]) / dt, 3)}
        self._stats_prev = (now, total_bytes, total_dropped, overflows)
        st = self.rds_state
        return {
            "uptime_s": round(time.monotonic() - self.started),
            "listeners": [{"ip": c.ip, "nick": c.nick, "codec": c.codec,
                          "connected_s": round(now - c.connected), "kb_sent": round(c.bytes_sent / 1024),
                          "dropped": c.dropped} for c in self.clients],
            "overflows_total": overflows, "dropped_total": total_dropped, "bytes_total": total_bytes, **rates,
            "rds": {"available": self.redsea.available, "error": self.redsea.error,
                   "groups": st.groups, "bler": st.bler, "pi_hits": st.pi_hits},
            "hd": {"available": self.hd is not None, "error": self.hd_error},
            "db": {"fmdx": self.db.tx_count("fmdx"), "fcc": self.db.tx_count("fcc")},
            "idle_scanning": self._idle_scanning(),
        }

    def hello_payload(self, c):
        cfg = self.cfg
        return {
            "type": "hello", "title": cfg["server"]["title"], "qth": cfg["location"]["name"], "gains": self.gains,
            "qth_set": self.qth_set,
            "qth_pos": [round(cfg["location"]["lat"], 3), round(cfg["location"]["lon"], 3)] if self.qth_set else None,
            "hd_ok": self.hd is not None, "hd_error": self.hd_error, "hd": self.hd_info, "program": c.program,
            "overrides": self.db.overrides(), "calib": self.calib_info,
            "nearby": self.nearby, "antenna": self.antenna,
            "fm_gain_range": {"min": self.fm_gain_min, "max": self.fm_gain_max},
            "idle_scan": self._idle_scan_config(), "idle_scanning": self._idle_scanning(),
            "prop": self.prop.snapshot() if self.prop else None,
            "calib_freq": self.cfg["calibration"]["freq_mhz"], "fs": self.rx.fs,
            "tune_range": [self.rx.min_freq, self.rx.max_freq], "fft_size": self.rx.spec.N, "fft_floor": -130.0,
            "band": BANDS.get(cfg["dx"]["band"], BANDS["na"]),
            "modes": {k: v[1] for k, v in rxmod.MODES.items()},
            "codec": c.codec, "rds_ok": self.redsea.available, "rds_error": self.redsea.error,
            "admin_enabled": bool(cfg["server"]["admin_password"]), "chat_enabled": cfg["server"]["chat"],
            "db": {"fmdx": self.db.tx_count("fmdx"), "fcc": self.db.tx_count("fcc")},
            "state": self._state(), "rds": self.rds_state.snapshot(), "tx": self.tx,
            "log": self.db.log_entries(300), "chat": self.db.chat_history(50), "listeners": len(self.clients),
        }

    # ---------- frequency calibration ----------
    def start_calibrate(self, why="auto"):
        if self._busy() or self.cfg["receiver"]["source"] != "soapy":
            return
        self.calib_task = asyncio.create_task(self.calibrate(why))

    def _calibration_due(self):
        cal = self.cfg["calibration"]
        return bool(cal["enabled"]) and self.cfg["receiver"]["source"] == "soapy" \
            and time.monotonic() - self.started >= float(cal["warmup_minutes"]) * 60 \
            and time.time() - self.last_calib >= float(cal["every_minutes"]) * 60

    # ---------- recording disk budget (shared by idle-scan saves and manual pre-flight checks) ----------
    def _min_free_bytes(self):
        return float(self.cfg.get("recordings", {}).get("min_free_mb", 2048)) * 1e6

    def _max_total_bytes(self):
        return float(self.cfg.get("recordings", {}).get("max_total_mb", 1024)) * 1e6

    def _enforce_recording_budget(self, need_bytes=0):
        """Delete the oldest saved idle-scan recordings (oldest first, by mtime) until the folder is
        back under its total-size budget and saving need_bytes more will still leave min_free_mb free.
        Manual recordings are never saved here, so they're never deleted by this."""
        d = self.recordings_dir
        if not d.is_dir():
            return

        def total():
            return sum(p.stat().st_size for p in d.glob("dx-*") if p.is_file())
        max_total, min_free = self._max_total_bytes(), self._min_free_bytes()
        for jf in sorted(d.glob("dx-*.json"), key=lambda p: p.stat().st_mtime):
            if total() + need_bytes <= max_total and shutil.disk_usage(d).free - need_bytes >= min_free:
                return
            for p in d.glob(jf.stem + ".*"):
                p.unlink(missing_ok=True)
            log.info("recordings: pruned %s to stay under the disk budget", jf.stem)

    # ---------- idle band scan ----------
    def _idle_rec_start(self):
        self._rec_buf = {"audio": [], "groups": []} if self.idle_record_new else None

    def _idle_rec_finish(self, freq_mhz, new_entries):
        """Stop buffering this channel's dwell and, only if it produced a brand-new log entry,
        grab the channel IQ captured alongside it and write all three (IQ, audio, RDS) to disk."""
        rec, self._rec_buf = self._rec_buf, None
        if rec is None or not new_entries:
            self.rx.submit("cap_stop", done=lambda iq: None)
            return

        def done(iq):
            try:
                self._save_idle_recording(freq_mhz, iq, rec["audio"], rec["groups"], new_entries)
            except Exception:
                log.exception("idle scan: failed to save recording for %.1f MHz", freq_mhz)
        self.rx.submit("cap_stop", done=done)

    def _save_idle_recording(self, freq_mhz, iq, audio_chunks, groups, new_entries):
        import wave
        outdir = self.recordings_dir
        outdir.mkdir(parents=True, exist_ok=True)
        need = iq.nbytes + sum(a.nbytes for a in audio_chunks)
        self._enforce_recording_budget(need)
        if shutil.disk_usage(outdir).free - need < self._min_free_bytes():
            log.warning("idle scan: skipping recording for %.1f MHz -- not enough free disk space"
                        " even after pruning older recordings", freq_mhz)
            return
        stem = f"dx-{freq_mhz:.1f}MHz-{time.strftime('%Y%m%d-%H%M%S')}"

        iq.astype(np.complex64).tofile(os.path.join(outdir, stem + ".cf32"))

        if audio_chunks:
            pcm = np.concatenate(audio_chunks)
            with wave.open(os.path.join(outdir, stem + ".wav"), "wb") as w:
                w.setnchannels(2)
                w.setsampwidth(2)
                w.setframerate(48_000)
                w.writeframes(pcm.tobytes())

        meta = {"freq_mhz": freq_mhz, "new_entries": new_entries, "rds_groups": groups,
                "rds_state": self.rds_state.snapshot(), "hd_info": self.hd_info,
                "saved": time.strftime("%Y-%m-%d %H:%M:%S")}
        with open(os.path.join(outdir, stem + ".json"), "w") as f:
            json.dump(meta, f, indent=1, default=str)

        log.info("idle scan: recorded %.1f MHz (%s) to %s.{cf32,wav,json}",
                 freq_mhz, ", ".join(f"{e['call'] or e['pi']}" for e in new_entries), stem)

    # ---------- manual recording (admin-triggered, handed to the requester as a one-time zip download) ----------
    def _cap_stop_async(self):
        fut = self.loop.create_future()

        def done(iq):
            self.loop.call_soon_threadsafe(fut.set_result, iq)
        self.rx.submit("cap_stop", done=done)
        return fut

    async def manual_record(self, c, seconds):
        if self._manual_rec_busy:
            c.send_json({"type": "error", "msg": "A recording is already in progress."})
            return
        max_s = float(self.cfg.get("recordings", {}).get("manual_max_seconds", 120))
        seconds = min(max_s, max(2.0, float(seconds)))
        self._manual_rec_busy = True
        try:
            st = self.rx.state()
            freq_mhz = st["freq"] / 1e6
            need = int(seconds * rxmod.CH_RATE * 8 * 1.15)      # complex64 IQ dominates; headroom for audio/zip/json
            self.recordings_dir.mkdir(parents=True, exist_ok=True)
            if shutil.disk_usage(self.recordings_dir).free - need < self._min_free_bytes():
                c.send_json({"type": "error", "msg": "Not enough free disk space for a recording that long."})
                return
            self.rx.submit("cap_start", max_seconds=seconds + 2)
            self._rec_buf = {"audio": [], "groups": []}
            t_start = time.time()
            await asyncio.sleep(seconds)
            rec, self._rec_buf = self._rec_buf, None
            iq = await self._cap_stop_async()
            zip_path, zip_name = await self.loop.run_in_executor(
                None, self._build_manual_zip, freq_mhz, iq, rec["audio"], rec["groups"], t_start)
            token = secrets.token_urlsafe(16)
            self._manual_downloads[token] = zip_path
            self.loop.call_later(600, self._expire_manual_download, token)   # in case the download never happens
            c.send_json({"type": "record_ready", "url": f"/recordings/download/{token}", "filename": zip_name})
        except Exception:
            log.exception("manual record failed")
            c.send_json({"type": "error", "msg": "Recording failed; see server log."})
        finally:
            self._manual_rec_busy = False

    def _build_manual_zip(self, freq_mhz, iq, audio_chunks, groups, t_start):
        """Runs off the event loop (blocking I/O + an MP3 subprocess). Bundles IQ, audio, and RDS/
        state metadata into one zip under data/recordings/_tmp, deleted once served (or after 10 min)."""
        import wave
        tmpdir = self.recordings_dir / "_tmp"
        tmpdir.mkdir(parents=True, exist_ok=True)
        stem = f"rec-{freq_mhz:.1f}MHz-{time.strftime('%Y%m%d-%H%M%S', time.localtime(t_start))}"

        audio_name, audio_bytes = None, b""
        if audio_chunks:
            pcm = np.concatenate(audio_chunks)
            wav_buf = io.BytesIO()
            with wave.open(wav_buf, "wb") as w:
                w.setnchannels(2)
                w.setsampwidth(2)
                w.setframerate(48_000)
                w.writeframes(pcm.tobytes())
            audio_name, audio_bytes = stem + ".wav", wav_buf.getvalue()
            if shutil.which("lame"):
                try:
                    p = subprocess.run(["lame", "-V2", "-", "-"], input=audio_bytes, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, timeout=60)
                    if p.returncode == 0 and p.stdout:
                        audio_name, audio_bytes = stem + ".mp3", p.stdout
                except Exception:
                    log.exception("manual record: MP3 encode failed, keeping WAV")

        meta = {"freq_mhz": freq_mhz, "rds_groups": groups, "rds_state": self.rds_state.snapshot(),
                "hd_info": self.hd_info, "recorded": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t_start))}

        zip_path = tmpdir / f"{stem}.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr(stem + ".cf32", iq.astype(np.complex64).tobytes())
            if audio_bytes:
                z.writestr(audio_name, audio_bytes)
            z.writestr(stem + ".json", json.dumps(meta, indent=1, default=str))
        log.info("manual record: built %s for %.1f MHz", zip_path.name, freq_mhz)
        return zip_path, zip_path.name

    def _expire_manual_download(self, token):
        path = self._manual_downloads.pop(token, None)
        if path:
            path.unlink(missing_ok=True)

    def _meta_override(self, key, default, cast=float):
        """A config default, unless an admin has live-overridden it (persisted in the meta table)."""
        m = self.db.meta(key)
        if m is None:
            return default
        return m in ("True", "true", "1") if cast is bool else cast(m)

    def _az_bucket(self):
        """The antenna heading, rounded to 15 degrees so small tweaks don't fragment gain tracking,
        or -1 if it's unknown -- a different heading can change what the noise floor looks like on a
        given frequency, so a gain learned at one heading isn't assumed to still fit another."""
        h = self.antenna.get("heading")
        return -1 if h is None else int(round(h / 15.0)) % 24 * 15

    async def _idle_gain(self, freq_mhz):
        """Reuse a gain already learned for this frequency and antenna heading, confirmed with one
        quick re-check, instead of a full optimizer sweep on every channel every pass -- that's what
        makes it practical to run per-channel during an idle scan. Falls back to a real sweep (and
        records its result for next time) when nothing's tracked yet, or the quick check shows this
        channel doesn't look like it did when the gain was learned -- e.g. a DX opening making it much
        stronger, which is exactly the kind of thing idle scan exists to catch, so it's worth the time."""
        """Returns True if it had to fall back to a full sweep, False/None if the cache held up."""
        if self.cfg["receiver"]["source"] != "soapy":
            return None
        freq_khz = round(freq_mhz * 1000)
        az = self._az_bucket()
        tracked = self.db.gain_track_get(freq_khz, az)
        prev_fft_every = self.rx.fft_every
        self.rx.submit("fft_every", n=1)                  # same free speedup as a full sweep, see optimize_gain
        try:
            if tracked:
                self.rx.submit("gain", gain=tracked["gain"])
                await self._fft_frames(6)                 # let the gain settle (same margin as a full sweep)
                frames = await self._fft_frames(3)
                if len(frames) >= 2:
                    chan, strong, floor = self._gain_levels(frames)
                    if abs(chan - tracked["chan"]) <= 6.0 and strong <= -6.0:
                        return False                        # still a good fit: skip the full sweep
            self.last_optimize = time.time()
            result = await self.optimize_gain()
            if result:
                gain, chan, floor = result
                self.db.gain_track_set(freq_khz, az, gain, chan, floor)
            return True
        finally:
            self.rx.submit("fft_every", n=prev_fft_every)

    async def idle_scan_loop(self):
        """While nobody is connected, sweep the band channel by channel so the log keeps filling:
        anything RDS (PI) or HD Radio (call sign) identifies is logged as usual. It stops the moment
        someone connects, and puts the receiver back where it was."""
        if not self.idle_enabled:
            return
        while True:
            await asyncio.sleep(10)
            if self.clients:
                self.idle_since = time.monotonic()
                continue
            if time.monotonic() - self.idle_since < self.idle_minutes * 60 or self._busy() \
                    or self._calibration_due():
                continue
            self.idle_task = asyncio.create_task(self.idle_scan())
            try:
                await self.idle_task
            except asyncio.CancelledError:
                pass
            self.idle_task = None

    async def _idle_dwell(self, f, dwell, longest, known_ips, seen):
        """One listen at the currently tuned frequency: run RDS/HD decode until something settles or
        time runs out, log anything new, and return the updated 'seen' set of (freq, pi, call) triples.
        Shared by idle_scan()'s normal pass and its canceller-on recovery pass over the same channel."""
        self.rx.submit("cap_start", max_seconds=longest + 2)
        self._idle_rec_start()
        t0 = time.monotonic()
        while True:
            await asyncio.sleep(0.25)
            if {c.ip for c in self.clients} - known_ips:
                break
            t = time.monotonic() - t0
            if t < dwell:
                continue
            st, hd = self.rds_state, self.hd_info or {}
            # stay a little longer if something is half-decoded
            pending = (st.groups and not st.pi_confirmed) or (st.pi_confirmed and not st.ps) \
                or (hd.get("sync") and not self.hd_call)
            if not pending or t >= longest:
                break
        after = {(e["freq_khz"], e["pi"], e["call"]) for e in self.db.log_entries(100000)}
        new_here = [{"freq_khz": fk, "pi": pi, "call": call} for (fk, pi, call) in after - seen]
        self._idle_rec_finish(f, new_here)
        return after

    async def idle_scan(self, manual=False):
        band = BANDS.get(self.cfg["dx"]["band"], BANDS["na"])
        freqs = [round(band["start"] + i * band["step"], 3)
                 for i in range(int(round((band["stop"] - band["start"]) / band["step"])) + 1)]
        home = self.rx.state()
        dwell, longest = self.idle_dwell_s, self.idle_max_dwell_s
        before = {(e["freq_khz"], e["pi"], e["call"]) for e in self.db.log_entries(100000)}
        seen = set(before)
        visited = 0
        # a manual trigger can come from a client that's already connected (an admin watching it run);
        # tolerate their continued presence, but still abort the moment anyone genuinely new shows up
        # -- same as the automatic, nobody-home case, where that's simply everyone. Tracked by IP
        # rather than by Client object: a dropped/reconnected websocket (a laptop sleeping, a flaky
        # wifi hop, the browser backgrounding the tab) is a new Client with the same admin still
        # watching, not a new listener, and used to abort the scan right back out every time
        known_ips = self.idle_known_ips = {c.ip for c in self.clients}
        log.info("idle scan: starting a pass of %d channels", len(freqs))
        # a manual run was explicitly asked for right now; defer to an overdue calibration only for
        # the automatic, nobody-home pass (calibration_loop() will still get its own turn afterward --
        # it just checks every 30s and tolerates being overdue up to max_overdue_hours)
        yield_to_calib = (lambda: False) if manual else self._calibration_due
        try:
            # plain WFM reception: no canceller or subcarrier, the full channel
            self.rx.submit("ccc", on=False)
            self.rx.submit("mode", mode="wfm", bw=200_000)
            for f in freqs:
                if ({c.ip for c in self.clients} - known_ips) or yield_to_calib():
                    break
                self.rx.submit("tune", freq=f * 1e6)
                swept = await self._idle_gain(f)
                self.broadcast_json({"type": "idle_scan_progress", "freq": f, "done": visited,
                                     "total": len(freqs), "swept": bool(swept)})
                if ({c.ip for c in self.clients} - known_ips) or yield_to_calib():
                    break
                seen = await self._idle_dwell(f, dwell, longest, known_ips, seen)
                # a moderate D/U here doesn't prove a second station -- a multipath echo of the same
                # transmitter reads the same way -- so just give the canceller a short dwell of its own
                # on any channel worth a look; the log-entry diff in _idle_dwell is what actually tells
                # a genuine second station (a new, different PI/call) from the canceller merely thinning
                # out the same one it already logged above
                ccc = self.rx.ccc
                if ccc is not None and ccc.du_db is not None and 0 < ccc.du_db <= 20 \
                        and not ({c.ip for c in self.clients} - known_ips) and not yield_to_calib():
                    self.rx.submit("ccc", on=True)
                    await self._fft_frames(4)      # let the canceller lock onto the weaker carrier
                    seen = await self._idle_dwell(f, min(dwell, 4.0), min(longest, 8.0), known_ips, seen)
                    self.rx.submit("ccc", on=False)
                visited += 1
        finally:
            self.idle_known_ips = None
            self._idle_rec_finish(None, [])        # drain any capture left running if we broke out early
            self.broadcast_json({"type": "idle_scan_done", "visited": visited, "total": len(freqs)})
            self.rx.submit("mode", mode=home["mode"], bw=home["bw"])
            self.rx.submit("ccc", on=bool(home.get("ccc")))
            self.rx.submit("tune", freq=home["freq"])
            if home.get("gain") is not None:
                self.rx.submit("gain", gain=home["gain"])
            new = [e for e in self.db.log_entries(100000) if (e["freq_khz"], e["pi"], e["call"]) not in before]
            log.info("idle scan: %d channels visited, %d new log entries%s", visited, len(new),
                     (": " + ", ".join(f"{e['freq_khz'] / 1000:.1f} {e['call'] or e['pi']}" for e in new[:20])) if new else "")

    async def calibration_loop(self):
        """Recalibrate on a schedule. The tuner keeps running whether or not anyone is connected,
        so it stays warm; waiting out the warm-up avoids calibrating against a drifting crystal."""
        cal = self.cfg["calibration"]
        if not cal["enabled"] or self.cfg["receiver"]["source"] != "soapy":
            return
        started = time.monotonic()
        while True:
            await asyncio.sleep(30)
            if time.monotonic() - started < float(cal["warmup_minutes"]) * 60 or self._busy():
                continue
            age = time.time() - self.last_calib
            if age < float(cal["every_minutes"]) * 60:
                continue
            # the tuner is shared: normally wait until nobody is listening, unless it's badly overdue
            if cal["only_when_idle"] and self.clients and age < float(cal["max_overdue_hours"]) * 3600:
                continue
            self.start_calibrate("scheduled")

    async def _measure_offset(self, seconds):
        fut = self.loop.create_future()
        done = lambda hz: self._hop(lambda: fut.done() or fut.set_result(hz))
        self.rx.submit("measure", seconds=seconds, done=done)
        return await asyncio.wait_for(fut, seconds + 10)

    async def calibrate(self, why):
        cal = self.cfg["calibration"]
        f = float(cal["freq_mhz"]) * 1e6
        prev = self.rx.state()
        self.broadcast_json({"type": "state", **self._state()})
        self.broadcast_json({"type": "calibrate", "freq": f / 1e6})
        log.info("calibration (%s): measuring %.4f MHz", why, f / 1e6)
        try:
            self.rx.submit("mode", mode="nfm", bw=12_500)
            self.rx.submit("tune", freq=f)
            t0 = time.monotonic()
            while self.rx.fft_center is None or abs(self.rx.freq - f) > 1 or self.rx.fft_center != self.rx.center:
                if time.monotonic() - t0 > 10:
                    raise RuntimeError("the receiver didn't retune")
                await asyncio.sleep(0.05)
            await self._fft_frames(2)
            # coarse: an uncalibrated tuner can be ~100 ppm off (16 kHz here), far outside a narrow
            # measurement filter, so first find the strongest carrier within +-max_ppm in the spectrum
            frames = await self._fft_frames(8)
            if len(frames) < 4:
                raise RuntimeError("no spectrum frames from the receiver")
            db = np.mean(frames, axis=0)
            N = len(db)
            bin_hz = self.rx.fs / N
            hz = self.rx.center + (np.arange(N) - N / 2) * bin_hz
            span = f * float(cal["max_ppm"]) * 1e-6
            win = np.where(np.abs(hz - f) <= span)[0]
            i = int(win[np.argmax(db[win])])
            a, b, c = db[i - 1], db[i], db[i + 1]
            fc = hz[i] + 0.5 * (a - c) / (a - 2 * b + c) * bin_hz        # interpolated peak
            snr = float(db[i] - np.median(db))
            if snr < float(cal["min_snr_db"]):
                raise RuntimeError(f"no carrier near {f / 1e6:.3f} MHz strong enough to calibrate against "
                                   f"(best {snr:.1f} dB over the noise at {fc / 1e6:.4f} MHz)")
            log.info("calibration: strongest carrier at %.4f MHz (%+.0f Hz), %.1f dB over the noise", fc / 1e6, fc - f, snr)
            old = new = float(self.rx.src.ppm)
            r1 = None
            for k in range(4):
                if k == 0:
                    # fine: measure centered on the carrier, then add back where we centered
                    self.rx.submit("tune", freq=fc)
                    await self._fft_frames(3)
                    r = (fc - f) + await self._measure_offset(3.0)
                else:
                    r = await self._measure_offset(2.0)
                r1 = r if r1 is None else r1
                # carrier appears r Hz high: the tuner is r Hz low, so the crystal is slower than assumed.
                # A big offset is slightly under-measured, so repeat until it's small.
                new -= r / f * 1e6
                if abs(new) > float(cal["max_ppm"]):
                    raise RuntimeError(f"correction would be {new:.1f} ppm, beyond max_ppm")
                self.rx.submit("ppm", ppm=new)
                if k == 0:
                    self.rx.submit("tune", freq=f)
                await self._fft_frames(3)
                if abs(r) < 20:
                    break
            r2 = await self._measure_offset(2.0)              # check: should now be near 0
            self.calib_info = {"ppm": round(new, 3), "previous_ppm": round(old, 3), "time": time.time(),
                               "freq_mhz": f / 1e6, "measured_hz": round(r1, 1), "residual_hz": round(r2, 1),
                               "snr_db": round(snr, 1), "by": why}
            self.last_calib = self.calib_info["time"]
            self.db.set_meta("calib", json.dumps(self.calib_info))
            log.info("calibration: carrier was %+.1f Hz off; ppm %.3f -> %.3f; residual %+.1f Hz",
                     r1, old, new, r2)
            self.broadcast_json({"type": "calibrate_done", "calib": self.calib_info})
        except Exception as e:
            msg = str(e) or e.__class__.__name__
            log.warning("calibration failed: %s", msg)
            self.last_calib = time.time() - max(0.0, float(cal["every_minutes"]) * 60 - 600)   # retry in ~10 min
            self.broadcast_json({"type": "calibrate_done", "error": msg, "calib": self.calib_info})
        finally:
            self.rx.submit("mode", mode=prev["mode"], bw=prev["bw"])
            self.rx.submit("tune", freq=prev["freq"])
            self.calib_task = None
            self.broadcast_json({"type": "state", **self._state()})

    # ---------- gain optimizer ----------
    def start_optimize(self):
        if self._busy():
            return
        if self.cfg["receiver"]["source"] != "soapy":
            return                       # files and the synthetic source have no gain to optimize
        self.last_optimize = time.time()
        self.optimize_task = asyncio.create_task(self.optimize_gain())

    async def _fft_frames(self, n, timeout=5.0):
        """The next n spectrum frames the receiver produces."""
        out, seq, t0 = [], self.rx.fft_seq, time.monotonic()
        while len(out) < n and time.monotonic() - t0 < timeout:
            await asyncio.sleep(0.02)
            if self.rx.fft_seq != seq:
                seq = self.rx.fft_seq
                out.append(self.rx.last_fft())
        return out

    def _gain_levels(self, frames):
        """(tuned channel dBFS, strongest station dBFS, noise floor dBFS) for one gain setting."""
        db = np.mean(frames, axis=0)
        N = len(db)
        hz = (np.arange(N) - N / 2) * self.rx.fs / N
        use = np.ones(N, bool)
        edge = int(N * 0.06)
        use[:edge] = use[N - edge:] = False
        use[np.abs(hz) < 20e3] = False
        floor = float(np.percentile(db[use], 20))
        lin = 10 ** (db / 10)
        ch = np.abs(hz - (self.rx.freq - self.rx.center)) <= 90e3
        chan = float(10 * np.log10(np.mean(lin[ch]))) if ch.any() else floor
        k = max(1, int(50e3 / (self.rx.fs / N)))
        sm = np.convolve(lin, np.ones(k) / k, "same")
        strongest = float(10 * np.log10(np.max(sm[use])))
        return chan, strongest, floor

    async def optimize_gain(self):
        """Step up through the tuner gains, measuring the tuned channel, the strongest station in view and
        the noise floor at each -- like an AGC servo's feedback loop rather than a lookup table scan:
        stop climbing the moment a step no longer helps (SNR peaked and is now clearly falling, or the
        tuner's confirmed overloaded -- see overload_step), instead of always measuring every candidate.
        Keep the gain with the best measured SNR among whatever got measured. Counting SNR alone would
        reward intermod: an overload product landing on the tuned channel looks like more signal, which
        is why pick_gain still excludes that specific case."""
        before = self.rx.state().get("gain")
        lo, hi = 0.0, 49.6
        try:
            lo, hi = self.rx.src.gain_range()
        except Exception:
            pass
        candidates = self.optimize_gains
        if rxmod.FM_BAND[0] <= self.rx.freq <= rxmod.FM_BAND[1]:
            candidates = [g for g in candidates if self.fm_gain_min - 0.1 <= g <= self.fm_gain_max + 0.1] \
                or candidates
        gains = [g for g in candidates if lo - 0.1 <= g <= hi + 0.1]
        rows = []
        self.broadcast_json({"type": "state", **self._state()})
        log.info("gain optimizer: starting on %.1f MHz (was %s)", self.rx.freq / 1e6, before)
        # emit a spectrum frame on every raw block instead of every other one, just for the sweep: each
        # frame is still a fresh, independent 50ms block (no averaging lost), so this is a free 2x. Both
        # the warmup (let the new gain reach the samples we read, past USB/driver buffering) and the
        # measurement windows are kept short (150ms each): real driver buffering latency for a plain
        # gain change is on the order of a few blocks at most, and a coarse SNR comparison between gain
        # steps doesn't need heavy averaging -- the early-exit below is what actually cuts total time.
        prev_fft_every = self.rx.fft_every
        self.rx.submit("fft_every", n=1)
        best_snr, decline = None, 0
        try:
            for g in gains:
                self.broadcast_json({"type": "optimize", "gain": g, "done": len(rows), "total": len(gains)})
                self.rx.submit("gain", gain=g)
                await self._fft_frames(3)                      # let the new gain reach the spectrum
                frames = await self._fft_frames(3)              # ...and the live SNR meter's EMA settle
                if len(frames) < 2:
                    raise RuntimeError("no spectrum frames from the receiver")
                # snr here is the receiver's own live SNR meter (self.rx.snr_db, the same number shown
                # in the UI) rather than a separately-computed estimate: it already sums power over the
                # real demodulation bandwidth against a 5th-percentile floor and smooths over several
                # seconds, so it's a sharper, better-trusted measure of what actually sounds good than
                # a quick spectral-window approximation would be. chan/strongest/floor are kept only
                # for the intermod check below, which needs their specific shapes, not a single number.
                rows.append((g, *self._gain_levels(frames), self.rx.snr_db))
                g_, chan, strong, floor, snr = rows[-1]
                why = overload_step(rows[-2], rows[-1]) if len(rows) > 1 else None
                log.info("gain optimizer: %5.1f dB  channel %6.1f  strongest %6.1f  floor %6.1f dBFS  snr %5.1f dB%s",
                         g, chan, strong, floor, snr, f"  <- {why}" if why else "")
                if best_snr is None or snr > best_snr:
                    best_snr, decline = snr, 0
                else:
                    decline += 1
                # two overloaded steps in a row, or SNR clearly past its peak: no point going higher
                if (why and len(rows) > 2 and overload_step(rows[-3], rows[-2])) \
                        or (decline >= 2 and snr < best_snr - 1.5):
                    break
            chosen, reason = pick_gain(rows)
            ch = next(r for r in rows if r[0] == chosen)
            self.rx.submit("gain", gain=chosen)
            log.info("gain optimizer: chose %.1f dB (%s)", chosen, reason)
            self.broadcast_json({"type": "optimize_done", "gain": chosen, "reason": reason,
                                 "floor": round(ch[3], 1), "snr": round(ch[4], 1),
                                 "results": [{"gain": g, "channel": round(c, 1), "strongest": round(st, 1),
                                              "floor": round(f, 1), "snr": round(s, 1)}
                                             for g, c, st, f, s in rows]})
            return (ch[0], ch[1], ch[3])            # gain, channel dBFS, floor dBFS: for callers that cache it
        except asyncio.CancelledError:
            self.rx.submit("gain", gain=before)
            raise
        except Exception as e:
            log.warning("gain optimizer failed: %s", e)
            self.rx.submit("gain", gain=before)
            self.broadcast_json({"type": "optimize_done", "error": str(e), "gain": before})
            return None
        finally:
            self.rx.submit("fft_every", n=prev_fft_every)
            self.optimize_task = None
            self.broadcast_json({"type": "state", **self._state()})

    # ---------- band scan ----------
    async def scan(self):
        band = BANDS.get(self.cfg["dx"]["band"], BANDS["na"])
        thr = float(self.cfg["dx"]["scan_threshold_db"])
        dwell = float(self.cfg["dx"]["scan_dwell_s"])
        freqs = [round(band["start"] + i * band["step"], 3)
                 for i in range(int(round((band["stop"] - band["start"]) / band["step"])) + 1)]
        home = self.rx.freq
        span = self.rx.fs * 0.75
        results = []
        self.broadcast_json({"type": "state", **self._state()})
        try:
            i = 0
            while i < len(freqs):
                chunk = [f for f in freqs[i:] if (f - freqs[i]) * 1e6 <= span]
                i += len(chunk)
                center = (chunk[0] + chunk[-1]) / 2 * 1e6 + 50_000
                self.rx.submit("center", center=center)
                # wait for spectrum frames that really come from the new window
                t0 = time.monotonic()
                while self.rx.fft_center != center and time.monotonic() - t0 < 10:
                    await asyncio.sleep(0.05)
                snrs = {}
                for _ in range(4):
                    seq = self.rx.fft_seq
                    t1 = time.monotonic()
                    while self.rx.fft_seq == seq and time.monotonic() - t1 < 2:
                        await asyncio.sleep(0.03)
                    for f in chunk:
                        v = self.rx.channel_snr(f * 1e6)
                        if v is not None:
                            snrs[f] = max(snrs.get(f, -99), v)
                active = [f for f in chunk if snrs.get(f, -99) >= thr]
                for f in active:
                    self.broadcast_json({"type": "scan", "freq": f, "done": len(results), "active": True})
                    self.rx.submit("tune", freq=f * 1e6)
                    await asyncio.sleep(0.3)
                    t0 = time.monotonic()
                    while time.monotonic() - t0 < dwell:
                        await asyncio.sleep(0.25)
                        st = self.rds_state
                        if st.pi_confirmed and st.ps:
                            break
                        if time.monotonic() - t0 > 3.0 and st.groups == 0:
                            break                       # no RDS at all: move on
                    st = self.rds_state
                    results.append({"freq": f, "snr": round(snrs.get(f, 0), 1), "pi": st.pi if st.pi_confirmed else None,
                                    "ps": st.ps or st.partial_ps or None})
            self.broadcast_json({"type": "scan_done", "results": results})
        except asyncio.CancelledError:
            self.broadcast_json({"type": "scan_done", "results": results, "cancelled": True})
        finally:
            self.rx.submit("tune", freq=home)
            self.scan_task = None
            self.broadcast_json({"type": "state", **self._state()})

    # ---------- transmitter database ----------
    def refresh_db(self, force=False):
        dx = self.cfg["dx"]
        if not self.qth_set:
            log.warning("location.lat/lon not set; skipping transmitter database download")
            return
        stale = dx["refresh_days"] * 86400
        lat, lon = self.cfg["location"]["lat"], self.cfg["location"]["lon"]
        if dx["fmdx_db"] and (force or time.time() - float(self.db.meta("fmdx_updated", 0)) > stale):
            try:
                n = self.db.import_fmdx(dxdb.fetch_fmdx(lat, lon))
                log.info("maps.fmdx.org: %d transmitters", n)
            except Exception as e:
                log.warning("maps.fmdx.org download failed: %s", e)
        if dx["fcc_db"] and (force or time.time() - float(self.db.meta("fcc_updated", 0)) > stale):
            try:
                n = self.db.import_fcc(dxdb.fetch_fcc(lat, lon, dx["fcc_radius_km"]))
                log.info("FCC FM query: %d records", n)
            except Exception as e:
                log.warning("FCC download failed: %s", e)
        if dx.get("formats", True) and (force or time.time() - float(self.db.meta("formats_updated", 0)) > stale):
            total, failed = 0, 0
            for region in self.db.regions():
                time.sleep(3)                   # one page every few seconds: Wikipedia rate-limits bursts
                try:
                    f = dxdb.fetch_formats(region)
                    if f:
                        total += self.db.import_formats(region, f)
                except Exception as e:
                    failed += 1
                    log.warning("station formats for %s: download failed: %s", region, e)
            if total and not failed:            # otherwise retry the missing ones at the next refresh
                self.db.set_meta("formats_updated", time.time())
            log.info("Wikipedia station formats: %d stations", total)
        try:                                        # for the receiver's spur avoidance (see receiver._spur)
            self.rx.strong = self.db.strong_locals()
            log.info("spur avoidance: %d strong local channels", len(self.rx.strong))
        except Exception as e:
            log.warning("strong-locals list failed: %s", e)
        self._hop(self.broadcast_json, {"type": "db", "fmdx": self.db.tx_count("fmdx"), "fcc": self.db.tx_count("fcc")})
        self._hop(self._update_nearby)


# ---------------------------------------------------------------- web


async def ws_handler(request):
    hub = request.app["hub"]
    if len(hub.clients) >= hub.cfg["server"]["max_listeners"]:
        return web.Response(status=503, text="Server full")
    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=4096)
    await ws.prepare(request)
    c = Client(ws, request.headers.get("X-Forwarded-For", request.remote))
    hub.clients.add(c)
    # someone genuinely new: stop sweeping and put the tuner back. A reconnect from an IP the scan
    # already knows about (the admin who started it, dropped and rejoined) doesn't count -- idle_scan()
    # itself tolerates that; cancelling here too would otherwise kill the scan on every such reconnect
    if hub._idle_scanning() and c.ip not in (hub.idle_known_ips or ()):
        hub.idle_task.cancel()
    hub.broadcast_json({"type": "listeners", "n": len(hub.clients)})

    async def sender():
        while True:
            item = await c.q.get()
            if isinstance(item, bytes):
                await ws.send_bytes(item)
            else:
                await ws.send_str(item)

    task = asyncio.create_task(sender())
    try:
        async for m in ws:
            if m.type == WSMsgType.TEXT:
                try:
                    await hub.handle(c, json.loads(m.data))
                except (ValueError, KeyError, TypeError) as e:
                    c.send_json({"type": "error", "msg": f"bad request: {e}"})
            elif m.type == WSMsgType.ERROR:
                break
    finally:
        task.cancel()
        hub.clients.discard(c)
        hub._update_hd_wanted()
        hub.want_pcm = any(x.codec == "pcm" for x in hub.clients)
        hub.broadcast_json({"type": "listeners", "n": len(hub.clients)})
    return ws


async def log_csv(request):
    hub = request.app["hub"]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["first_heard_utc", "last_heard_utc", "freq_mhz", "pi", "call", "ps", "station", "city", "itu",
                "dist_km", "bearing", "hits", "best_snr_db", "radiotext"])
    for e in reversed(hub.db.log_entries(100000)):
        w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(e["first_heard"])),
                    time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(e["last_heard"])),
                    f"{e['freq_khz'] / 1000:.1f}", e["pi"], e["call"], e["ps"], e["station"], e["city"], e["itu"],
                    e["dist_km"], e["bearing"], e["hits"], e["best_snr"], e["rt"]])
    return web.Response(text=buf.getvalue(), content_type="text/csv",
                        headers={"Content-Disposition": "attachment; filename=fmdx-log.csv"})


async def status(request):
    hub = request.app["hub"]
    return web.json_response({"listeners": len(hub.clients), "state": hub._state(),
                              "rds": hub.rds_state.snapshot(), "tx": hub.tx, "hd": hub.hd_info,
                              "calib": hub.calib_info})


async def antenna_api(request):
    """For a heading sensor on the mast (e.g. an ESP32 with a magnetometer):
        POST /api/antenna   heading=225&password=<admin password>      (heading=none clears it)
    GET returns the current heading."""
    hub = request.app["hub"]
    if request.method == "POST":
        data = await request.post()
        pw = hub.cfg["server"]["admin_password"]
        if not pw or not hmac.compare_digest(str(data.get("password", "")), pw):
            raise web.HTTPForbidden(text="bad password")
        h = data.get("heading", "")
        try:
            heading = None if h.lower() in ("", "none", "null") else float(h)
        except ValueError:
            raise web.HTTPBadRequest(text="heading must be degrees 0-360 or 'none'")
        if heading is not None and not 0 <= heading <= 360:
            raise web.HTTPBadRequest(text="heading must be degrees 0-360 or 'none'")
        hub.set_antenna(heading, data.get("source", "sensor")[:32])
    return web.json_response(hub.antenna)


async def hd_lot(request):
    hub = request.app["hub"]
    item = hub.hd.lot(int(request.match_info["lot"])) if hub.hd else None
    if not item:
        raise web.HTTPNotFound()
    return web.Response(body=item[1], content_type=item[0], headers={"Cache-Control": "max-age=3600"})


async def index(request):
    return web.FileResponse(HERE / "static" / "index.html")


async def about(request):
    return web.FileResponse(HERE / "static" / "about.html")


async def recordings_page(request):
    return web.FileResponse(HERE / "static" / "recordings.html")


RECORDING_NAME_RE = re.compile(r"^dx-[0-9.]+MHz-\d{8}-\d{6}\.(cf32|wav|json)$")


async def recordings_list(request):
    """The idle scan's saved catches: one entry per dwell that logged something new, each
    with whichever of its three files (.cf32 IQ, .wav audio, .json RDS/metadata) exist."""
    hub = request.app["hub"]
    d = hub.recordings_dir
    out = []
    if d.is_dir():
        jsons = sorted(d.glob("dx-*.json"), key=lambda p: p.name, reverse=True)[:500]
        for jf in jsons:
            try:
                meta = json.loads(jf.read_text())
            except Exception:
                continue
            stem = jf.stem
            entry = {"stem": stem, "freq_mhz": meta.get("freq_mhz"), "saved": meta.get("saved"),
                     "new_entries": meta.get("new_entries", []), "files": {}}
            for ext in ("cf32", "wav", "json"):
                fp = d / f"{stem}.{ext}"
                if fp.is_file():
                    entry["files"][ext] = {"name": fp.name, "size": fp.stat().st_size}
            out.append(entry)
    return web.json_response(out)


async def recordings_file(request):
    hub = request.app["hub"]
    name = request.match_info["name"]
    if not RECORDING_NAME_RE.match(name):
        raise web.HTTPNotFound()
    path = hub.recordings_dir / name
    if not path.is_file():
        raise web.HTTPNotFound()
    disp = "inline" if name.endswith(".json") or name.endswith(".wav") else "attachment"
    return web.FileResponse(path, headers={"Content-Disposition": f'{disp}; filename="{name}"'})


async def manual_download(request):
    """One-time download of a manual recording's zip; the token is the only access control (it
    isn't guessable and the file is deleted right after being served, or after 10 minutes unused)."""
    hub = request.app["hub"]
    token = request.match_info["token"]
    path = hub._manual_downloads.get(token)
    if not path or not path.is_file():
        raise web.HTTPNotFound()
    resp = web.FileResponse(path, headers={"Content-Disposition": f'attachment; filename="{path.name}"'})

    async def cleanup():
        await asyncio.sleep(5)
        hub._manual_downloads.pop(token, None)
        path.unlink(missing_ok=True)
    asyncio.get_running_loop().create_task(cleanup())
    return resp


async def no_stale_ui(request, response):
    """The page and its own script/styles must be rechecked on every load (a cheap ETag check): a browser
    that heuristically cached the old page but fetched the new script would break after an update.
    Fonts and vendored libraries never change, so those stay cacheable."""
    path = request.path
    if path in ("/", "/about", "/recordings") or (path.startswith("/static/") and not path.startswith(("/static/vendor/", "/static/fonts/"))):
        response.headers["Cache-Control"] = "no-cache"


async def no_transparent_decode(request, response):
    """Downloads under /static/downloads/ are bytes meant to be saved as-is, not a transport-compressed
    stand-in for something else. aiohttp's static handler guesses Content-Encoding: gzip for any
    .gz/.tgz filename via Python's mimetypes module (intended for pre-compressed assets like app.js.gz,
    which a browser should transparently inflate) -- for an actual .tar.gz download that header makes
    gzip-aware clients (most browsers, curl --compressed) silently unwrap it on save, corrupting it."""
    if request.path.startswith("/static/downloads/"):
        response.headers.pop("Content-Encoding", None)


async def on_startup(app):
    hub = Hub(app["cfg"], asyncio.get_running_loop())
    app["hub"] = hub
    if hub.hd:
        hub.hd.start()
    hub.rx.start()
    threading.Thread(target=hub.refresh_db, daemon=True).start()
    if hub.prop:
        threading.Thread(target=hub.prop_loop, daemon=True).start()
    app["calib_loop"] = asyncio.create_task(hub.calibration_loop())
    app["idle_loop"] = asyncio.create_task(hub.idle_scan_loop())


async def on_cleanup(app):
    hub = app["hub"]
    hub.rx.submit("stop")
    hub.redsea.stop()
    if hub.hd:
        hub.hd.stop()
    if hub.fmlist:
        await hub.fmlist.close()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg_path = sys.argv[1] if len(sys.argv) > 1 else str(HERE / "config.toml")
    cfg = load_config(cfg_path)
    if not cfg["server"]["admin_password"]:
        log.warning("no admin_password set: admin functions (scan, lock, false-PI overrides) are disabled")
    app = web.Application()
    app["cfg"] = cfg
    app.on_response_prepare.append(no_stale_ui)
    app.on_response_prepare.append(no_transparent_decode)
    app.router.add_get("/", index)
    app.router.add_get("/about", about)
    app.router.add_get("/recordings", recordings_page)
    app.router.add_get("/api/recordings", recordings_list)
    app.router.add_get(r"/recordings/files/{name}", recordings_file)
    app.router.add_get(r"/recordings/download/{token}", manual_download)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/api/log.csv", log_csv)
    app.router.add_get("/api/status", status)
    app.router.add_route("*", "/api/antenna", antenna_api)
    app.router.add_get(r"/api/hd/lot/{lot:\d+}", hd_lot)
    app.router.add_static("/static/", HERE / "static")
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    web.run_app(app, host=cfg["server"]["host"], port=int(cfg["server"]["port"]))


if __name__ == "__main__":
    main()
