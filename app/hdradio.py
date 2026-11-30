"""HD Radio (NRSC-5 FM) decoding with libnrsc5, fed from the same IQ as the analog chain.

The receiver hands over IQ already mixed so the tuned station sits at 0 Hz. A worker
thread resamples it to nrsc5's native 744187.5 S/s and pipes it in. nrsc5 decodes every
audio program at once, so each listener can pick their own (HD1, HD2, ...) without
retuning. HD audio arrives in ~1.5 s bursts, so a pacer thread re-times it into a steady
48 kHz stream per program.
"""
import collections
import logging
import os
import queue
import re
import sys
import threading
import time
from fractions import Fraction

import numpy as np

import dsp

log = logging.getLogger("fmdx-sdr.hd")

_HERE = os.path.dirname(os.path.abspath(__file__))
# vendor/ sits next to this file on Linux (flat install) but next to its PARENT on Windows
# (app/ and vendor/ are siblings there) -- try both so this file stays identical on both.
for _root in (_HERE, os.path.dirname(_HERE)):
    _nrsc5_dir = os.path.join(_root, "vendor", "lib", "python")
    if os.path.isdir(_nrsc5_dir):
        sys.path.insert(0, _nrsc5_dir)
        break
try:
    import nrsc5
    IMPORT_ERROR = None
except Exception as e:                      # binding missing
    nrsc5 = None
    IMPORT_ERROR = str(e)

NATIVE_RATE = 744187.5
AUDIO_IN = 44100
AUDIO_OUT = 48000
TICK = 0.05                                 # pacer step: 50 ms = 2400 frames
PREFILL_S = 2.0                             # buffer this much before a program goes live
MAX_BUF_S = 6.0
MAX_LOTS = 160                              # album art, logos, and traffic/weather map pieces


def available():
    """(ok, reason). Loads the library once to be sure it's really usable."""
    if nrsc5 is None:
        return False, f"nrsc5 Python binding not found ({IMPORT_ERROR})"
    try:
        nrsc5.NRSC5(lambda *a: None)._load_library()
    except Exception as e:
        return False, f"libnrsc5 not loadable ({e})"
    return True, None


def _name(e):
    return e.name.replace("_", " ").title() if e is not None and hasattr(e, "name") else None


class _Program:
    def __init__(self):
        self.rs = (dsp.StreamResampler(160, 147, 24, 20_000, fs_in=AUDIO_IN),
                   dsp.StreamResampler(160, 147, 24, 20_000, fs_in=AUDIO_IN))
        self.buf = collections.deque()      # float32 interleaved stereo chunks
        self.frames = 0
        self.live = False
        self.last_in = 0.0


class HDRadio:
    def __init__(self, fs_in, on_audio, on_info):
        """on_audio(program, interleaved float32 stereo @48k) and on_info(dict) are called
        from this object's threads."""
        self.fs_in = fs_in
        self.on_audio = on_audio
        self.on_info = on_info
        fr = Fraction(int(NATIVE_RATE * 2), int(fs_in) * 2)
        self.iq_rs = dsp.StreamResampler(fr.numerator, fr.denominator, 32, 360_000, fs_in=fs_in)
        self.q = queue.Queue(maxsize=40)
        self.lock = threading.Lock()
        self.radio = None
        self.gen = 0
        self.running = False
        self._reset_state()

    # ---- lifecycle ----
    def start(self):
        self.running = True
        self._open()
        threading.Thread(target=self._worker, daemon=True, name="hd-decode").start()
        threading.Thread(target=self._pacer, daemon=True, name="hd-pacer").start()

    def stop(self):
        self.running = False
        try:
            self.q.put_nowait(None)
        except queue.Full:
            pass

    def retune(self):
        """New station: drop everything and start a fresh decoder session."""
        with self.lock:
            self.gen += 1
            self._reset_state()
        try:
            while True:
                self.q.get_nowait()
        except queue.Empty:
            pass
        self.q.put(("reset", self.gen))
        self._emit_info(force=True)

    def feed(self, iq_baseband):
        """Called from the receiver thread with IQ at fs_in, station at 0 Hz."""
        try:
            self.q.put_nowait(("iq", self.gen, iq_baseband))
        except queue.Full:
            self.dropped += 1                # decoder can't keep up: skip a block

    def live_programs(self):
        with self.lock:
            return {p for p, st in self.progs.items() if st.live}

    def lot(self, lot_id):
        with self.lock:
            return self.lots.get(int(lot_id))

    # ---- internals ----
    def _reset_state(self):
        self.progs = {}
        self.lots = collections.OrderedDict()
        self.info = {"sync": False, "mer": None, "ber": None, "name": None, "slogan": None, "message": None,
                     "alert": None, "facility_id": None, "country": None, "location": None,
                     "programs": {}, "logo": None, "maps": {}, "data_services": []}
        self._here_parts = {}           # (type, seq) -> {"n2", "time", "tiles": {n1: tile}}
        self._ttn = {"tiles": {}, "grid": None, "dwri": None, "dwro": None}   # TTN traffic/weather pieces
        self._next_id = 1 << 20         # ids for map images, kept apart from nrsc5's LOT numbers
        self.dropped = 0
        self._info_dirty = True
        self._last_info = 0.0

    def _open(self, gen=0):
        if self.radio is not None:
            try:
                self.radio.stop()
                self.radio.close()
            except Exception:
                pass
        self.radio = nrsc5.NRSC5(self._event, (gen,))
        self.radio.open_pipe()
        self.radio.set_mode(nrsc5.Mode.FM)
        self.radio.start()
        self.iq_rs.reset()

    def _worker(self):
        while self.running:
            item = self.q.get()
            if item is None:
                break
            if item[0] == "reset":
                if item[1] == self.gen:
                    self._open(item[1])
                continue
            _, gen, iq = item
            if gen != self.gen:
                continue
            y = self.iq_rs.process(iq.astype(np.complex64, copy=False))
            if len(y):
                try:
                    self.radio.pipe_samples_cf32(y.tobytes())
                except Exception as e:
                    log.warning("nrsc5 pipe failed: %s", e)
            if self._info_dirty and time.monotonic() - self._last_info > 0.5:
                self._emit_info()
        try:
            self.radio.stop()
            self.radio.close()
        except Exception:
            pass

    def _prog_info(self, p):
        return self.info["programs"].setdefault(p, {"program": p, "type": None, "name": None, "title": None,
                                                    "artist": None, "album": None, "genre": None, "art": None,
                                                    "live": False})

    def _event(self, evt_type, evt, gen):
        T = nrsc5.EventType
        if gen != self.gen:                          # still draining the previous station
            return
        try:
            if evt_type == T.AUDIO:
                self._audio(evt.program, evt.data)
                return
            with self.lock:
                i = self.info
                if evt_type == T.SYNC:
                    i["sync"] = True
                elif evt_type == T.LOST_SYNC:
                    i["sync"] = False
                elif evt_type == T.MER:
                    i["mer"] = round((evt.lower + evt.upper) / 2, 1)
                elif evt_type == T.BER:
                    i["ber"] = round(evt.cber * 100, 2)
                elif evt_type == T.ID3:
                    pi = self._prog_info(evt.program)
                    pi.update(title=evt.title or pi["title"], artist=evt.artist or pi["artist"],
                              album=evt.album or pi["album"], genre=evt.genre or pi["genre"])
                    if evt.xhdr and evt.xhdr.lot is not None and evt.xhdr.param in (None, 0):
                        pi["art"] = evt.xhdr.lot
                elif evt_type == T.SIG:
                    for svc in evt:
                        if svc.type == nrsc5.ServiceType.AUDIO and svc.audio_component:
                            pi = self._prog_info(svc.number - 1)
                            pi["name"] = svc.name or pi["name"]
                elif evt_type == T.SIS:
                    i.update(name=evt.name or i["name"], slogan=evt.slogan or i["slogan"],
                             message=evt.message or i["message"], alert=evt.alert or i["alert"],
                             facility_id=evt.fcc_facility_id or i["facility_id"],
                             country=evt.country_code or i["country"])
                    if evt.latitude is not None:
                        i["location"] = [round(evt.latitude, 4), round(evt.longitude, 4)]
                    for a in evt.audio_services:
                        self._prog_info(a.program)["type"] = _name(a.type)
                    for d in getattr(evt, "data_services", None) or []:
                        self._data_service(_name(d.type), d.mime_type)
                elif evt_type == T.STATION_NAME:
                    i["name"] = evt.name
                elif evt_type == T.STATION_SLOGAN:
                    i["slogan"] = evt.slogan
                elif evt_type == T.STATION_MESSAGE:
                    i["message"] = evt.message
                elif evt_type == T.STATION_ID:
                    i["facility_id"], i["country"] = evt.fcc_facility_id, evt.country_code
                elif evt_type == T.STATION_LOCATION:
                    i["location"] = [round(evt.latitude, 4), round(evt.longitude, 4)]
                elif evt_type == T.DATA_SERVICE_DESCRIPTOR:
                    self._data_service(_name(evt.type), evt.mime_type)
                elif evt_type == T.AUDIO_SERVICE_DESCRIPTOR:
                    self._prog_info(evt.program)["type"] = _name(evt.type)
                elif evt_type == T.EMERGENCY_ALERT:
                    i["alert"] = evt.message
                elif evt_type == T.HERE_IMAGE:
                    log.info("HD HERE image: %s seq %s %s/%s %s bounds %s,%s %s,%s name %r %d bytes",
                             evt.image_type, evt.seq, evt.n1, evt.n2, evt.time_utc, evt.latitude1, evt.longitude1,
                             evt.latitude2, evt.longitude2, evt.name, len(evt.data))
                    self._here(evt)
                elif evt_type == T.LOT:
                    mime = evt.component.data.mime if evt.component and evt.component.data else None
                    log.info("HD LOT: port %s lot %s mime %s component-mime %s name %r %d bytes", evt.port, evt.lot,
                             evt.mime, mime, evt.name, len(evt.data))
                    if mime in (nrsc5.MIMEType.TTN_STM_TRAFFIC, nrsc5.MIMEType.TTN_STM_WEATHER):
                        self._ttn_lot(evt)
                    kind = "image/png" if evt.mime == nrsc5.MIMEType.PNG else "image/jpeg"
                    if evt.mime in (nrsc5.MIMEType.PNG, nrsc5.MIMEType.JPEG):
                        self.lots[evt.lot] = (kind, bytes(evt.data))
                        while len(self.lots) > MAX_LOTS:
                            self.lots.popitem(last=False)
                        if mime == nrsc5.MIMEType.STATION_LOGO:
                            i["logo"] = evt.lot
                else:
                    return
                self._info_dirty = True
        except Exception as e:                       # never let a decode quirk kill the C callback
            log.warning("hd event %s: %r", evt_type, e)

    def _data_service(self, kind, mime):
        """Data services the station lists (SIS): traffic, weather, navigation..."""
        try:
            mname = nrsc5.MIMEType(mime).name.replace("_", " ") if mime is not None else None
        except ValueError:
            mname = f"{mime:08X}" if isinstance(mime, int) else str(mime)
        entry = {"type": kind, "mime": mname}
        if entry not in self.info["data_services"]:
            self.info["data_services"].append(entry)

    def _here(self, evt):
        """HERE traffic / weather images (iHeart and others): a map in n2 numbered pieces, each with its
        own lat/lon box. Once every piece of a sequence is in, it becomes the current map of that type."""
        kind = "traffic" if evt.image_type == nrsc5.HEREImageType.TRAFFIC else "weather"
        img_id = self._store("image/png", evt.data)
        key = (kind, evt.seq)
        part = self._here_parts.setdefault(key, {"n2": max(int(evt.n2 or 1), 1), "tiles": {},
                                                 "time": evt.time_utc.isoformat() if evt.time_utc else None})
        part["tiles"][int(evt.n1 or 1)] = {"id": img_id, "bounds": [evt.latitude1, evt.longitude1,
                                                                   evt.latitude2, evt.longitude2]}
        if len(part["tiles"]) >= part["n2"]:
            self.info["maps"][kind] = {"time": part["time"], "seq": evt.seq,
                                       "tiles": [part["tiles"][k] for k in sorted(part["tiles"])]}
            for k in [k for k in self._here_parts if k[0] == kind and k[1] != evt.seq]:
                del self._here_parts[k]

    def _store(self, kind, data):
        img_id = self._next_id
        self._next_id += 1
        self.lots[img_id] = (kind, bytes(data))
        while len(self.lots) > MAX_LOTS:
            self.lots.popitem(last=False)
        return img_id

    @staticmethod
    def _ttn_fields(text):
        """key="value" lines of a TTN info file -> dict"""
        # values keep their quotes; files arrive with CRLF line endings
        return {k: v.strip() for k, v in re.findall(r'^(\w+)=(.*)$', text.replace("\r", ""), re.M)}

    @staticmethod
    def _coords(v):
        return [(float(a), float(b)) for a, b in re.findall(r"\(\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*\)", v or "")]

    def _ttn_lot(self, evt):
        """TTN (iHeart) traffic and weather maps, sent as LOT files:
          TMI_<area>_rev<n>.txt     traffic grid: NumRows/NumColumns, CoordinatesRow<r> (tile corners)
          TMT_<area>_<r>_<c>_<YYYYMMDD>_<HHMM>_<id>.png   traffic tiles (drawn maps, opaque background)
          DWRI_<area>_rev<n>.txt    radar: Coordinates="(N,W)";"(S,E)", Legend_*
          DWRO_<area>_rev<n>_<YYYYMMDD>_<HHMM>_<id>.png   radar overlay (transparent)
        A traffic map is published once every tile of one timestamp is in."""
        name, t, m = evt.name or "", self._ttn, self.info["maps"]
        if name.startswith("TMI_"):
            f = self._ttn_fields(bytes(evt.data).decode("latin-1", "replace"))
            rows, cols = int(f.get("NumRows", "3").strip('" ')), int(f.get("NumColumns", "3").strip('" '))
            pts = [p for r in range(1, rows + 1) for p in self._coords(f.get(f"CoordinatesRow{r}"))]
            bg = [int(x) for x in re.findall(r"\d+", f.get("BackgroundRGBColor", ""))][:3]
            if pts:
                t["grid"] = {"rows": rows, "cols": cols, "bg": bg or None,
                             "bounds": [max(p[0] for p in pts), min(p[1] for p in pts),
                                        min(p[0] for p in pts), max(p[1] for p in pts)]}
        elif name.startswith("TMT_"):
            mt = re.match(r"TMT_\w+?_(\d+)_(\d+)_(\d{8}_\d{4})", name)
            if mt:
                r, c, ts = int(mt.group(1)), int(mt.group(2)), mt.group(3)
                t["tiles"].setdefault(ts, {})[(r, c)] = self._store("image/png", evt.data)
                for old in sorted(t["tiles"])[:-2]:              # keep the two newest sets
                    del t["tiles"][old]
        elif name.startswith("DWRI_"):
            f = self._ttn_fields(bytes(evt.data).decode("latin-1", "replace"))
            pts = self._coords(f.get("Coordinates"))
            legend = {k[7:].lower(): [[int(x) for x in re.findall(r"\d+", rgb)][1:4]
                                      for rgb in re.findall(r"\(\d+,\(\d+,\d+,\d+\)\)", v)]
                      for k, v in f.items() if k.startswith("Legend_")}
            if len(pts) >= 2:
                t["dwri"] = {"bounds": [max(pts[0][0], pts[1][0]), min(pts[0][1], pts[1][1]),
                                        min(pts[0][0], pts[1][0]), max(pts[0][1], pts[1][1])], "legend": legend}
        elif name.startswith("DWRO_"):
            mt = re.search(r"_(\d{8}_\d{4})_", name)
            t["dwro"] = {"id": self._store("image/png", evt.data), "time": mt.group(1) if mt else None}
        # publish whatever is complete
        g = t["grid"]
        if g:
            for ts in sorted(t["tiles"], reverse=True):
                tiles = t["tiles"][ts]
                if len(tiles) >= g["rows"] * g["cols"]:
                    m["traffic"] = {"source": "TTN", "time": ts, "rows": g["rows"], "cols": g["cols"],
                                    "bounds": g["bounds"], "bg": g["bg"],
                                    "grid": [[tiles.get((r, c)) for c in range(1, g["cols"] + 1)]
                                             for r in range(1, g["rows"] + 1)]}
                    break
        if t["dwri"] and t["dwro"]:
            m["weather"] = {"source": "TTN", "time": t["dwro"]["time"], "id": t["dwro"]["id"], **t["dwri"]}

    def _audio(self, program, data):
        raw = np.frombuffer(data, np.int16) if isinstance(data, (bytes, bytearray)) else np.asarray(data, np.int16)
        a = raw.astype(np.float32) * (1.0 / 32768.0)
        with self.lock:
            st = self.progs.get(program)
            if st is None:
                st = self.progs[program] = _Program()
            left = st.rs[0].process(a[0::2])
            right = st.rs[1].process(a[1::2])
            n = min(len(left), len(right))
            out = np.empty(2 * n, np.float32)
            out[0::2], out[1::2] = left[:n], right[:n]
            st.buf.append(out)
            st.frames += n
            st.last_in = time.monotonic()
            while st.frames > MAX_BUF_S * AUDIO_OUT:          # clock drift / stall: drop the oldest
                st.frames -= len(st.buf.popleft()) // 2

    def _pacer(self):
        step = int(AUDIO_OUT * TICK)
        nxt = time.monotonic()
        while self.running:
            nxt += TICK
            delay = nxt - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            elif delay < -1.0:
                nxt = time.monotonic()
            emit, changed = [], False
            with self.lock:
                for p, st in self.progs.items():
                    if not st.live and st.frames >= PREFILL_S * AUDIO_OUT:
                        st.live, changed = True, True
                    if not st.live:
                        continue
                    if st.frames < step:
                        st.live, changed = False, True        # ran dry: listeners fall back to analog
                        continue
                    need, parts = step * 2, []
                    while need:
                        c = st.buf[0]
                        if len(c) <= need:
                            parts.append(st.buf.popleft())
                            need -= len(c)
                        else:
                            parts.append(c[:need])
                            st.buf[0] = c[need:]
                            need = 0
                    st.frames -= step
                    emit.append((p, np.concatenate(parts)))
                for p, st in self.progs.items():
                    self._prog_info(p)["live"] = st.live
                if changed:
                    self._info_dirty = True
            for p, chunk in emit:
                self.on_audio(p, chunk)
            if changed:
                self._emit_info(force=True)

    def _emit_info(self, force=False):
        with self.lock:
            if not (self._info_dirty or force):
                return
            self._info_dirty = False
            self._last_info = time.monotonic()
            snap = dict(self.info)
            snap["programs"] = [dict(v) for _, v in sorted(self.info["programs"].items())]
        self.on_info(snap)
