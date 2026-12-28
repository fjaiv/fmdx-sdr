"""DX layer: PI -> call letters, transmitter database (maps.fmdx.org + FCC),
transmitter identification with distance/bearing, and the first-heard log."""
import json
import math
import re
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from html.parser import HTMLParser

# ---------------------------------------------------------------- call signs
# US full-power (WRVF), US translators/boosters (W235BH), Canada (CIHR, CBEF), Mexico (XHMIX)
CALL_CORE = r"(?:[KW][A-Z]{2,3}|[KW]\d{3}[A-Z]{2}|C[BFHIJKY][A-Z]{1,2}|X[EH][A-Z]{1,4})"
CALL_RE = re.compile(rf"^{CALL_CORE}(?:-(?:FM|LP|HD\d?))?$")

# ---------------------------------------------------------------- PI / RBDS


def pi_to_callsign(pi):
    """Back-calculate a US call sign from an RBDS PI code (NRSC-4).
    Returns None for codes that don't map (Canadian, Mexican, TMC, 3-letter calls)."""
    if isinstance(pi, str):
        try:
            pi = int(pi, 16)
        except ValueError:
            return None
    if (pi >> 8) == 0xAF:                       # AFxy -> xy00
        pi = (pi & 0xFF) << 8
    elif (pi >> 12) == 0xA:                     # Axyz -> x0yz
        pi = ((pi & 0x0F00) << 4) | (pi & 0xFF)
    if 0x1000 <= pi <= 0x54A7:
        prefix, n = "K", pi - 0x1000
    elif 0x54A8 <= pi <= 0x994F:
        prefix, n = "W", pi - 0x54A8
    else:
        return None
    a, rem = divmod(n, 676)
    b, c = divmod(rem, 26)
    return prefix + chr(65 + a) + chr(65 + b) + chr(65 + c)


def pi_region(pi):
    """Rough origin of a North American PI code."""
    try:
        v = int(pi, 16)
    except (TypeError, ValueError):
        return None
    if pi_to_callsign(v):
        return "USA"
    if (v >> 12) == 0xC:
        return "CAN?"
    if (v >> 12) == 0xB:
        return "national/regional"
    return None


# ---------------------------------------------------------------- geometry


def dist_bearing(lat1, lon1, lat2, lon2):
    R = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    d = 2 * R * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return d, (math.degrees(math.atan2(y, x)) + 360) % 360


def _ang(a, b):
    d = abs(a - b) % 360
    return 360 - d if d > 180 else d


NO_PI = {"0000"}           # PI codes that identify nobody


def ps_matches(rds_ps, db_ps):
    """Loose PS comparison: at least 3 matching non-blank positions in any 8-char token."""
    if not rds_ps or not db_ps:
        return False
    r = rds_ps.replace(" ", "_").lower().ljust(8, "_")[:8]
    for tok in re.split(r"\s+", db_ps.lower()):
        tok = tok.ljust(8, "_")[:8]
        hits = sum(1 for i in range(8) if r[i] != "_" and r[i] == tok[i])
        need = min(3, len(tok.replace("_", "")))
        if need and hits >= need:
            return True
    return False


# ---------------------------------------------------------------- database

SCHEMA = """
CREATE TABLE IF NOT EXISTS tx (
  id INTEGER PRIMARY KEY, src TEXT, call TEXT, station TEXT, freq_khz INTEGER,
  pi TEXT, pireg TEXT, ps TEXT, city TEXT, state TEXT, itu TEXT,
  erp_kw REAL, pol TEXT, lat REAL, lon REAL, fmlist_id INTEGER);
CREATE INDEX IF NOT EXISTS tx_freq_pi ON tx(freq_khz, pi);
CREATE INDEX IF NOT EXISTS tx_call ON tx(call);
CREATE TABLE IF NOT EXISTS log (
  freq_khz INTEGER, pi TEXT, call TEXT, ps TEXT, station TEXT, city TEXT, itu TEXT,
  dist_km REAL, bearing REAL, first_heard REAL, last_heard REAL, hits INTEGER,
  best_snr REAL, rt TEXT, PRIMARY KEY (freq_khz, pi));
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS chat (ts REAL, nick TEXT, text TEXT, admin INTEGER);
CREATE INDEX IF NOT EXISTS chat_ts ON chat(ts);
CREATE TABLE IF NOT EXISTS fmt (call TEXT PRIMARY KEY, format TEXT, region TEXT);
CREATE TABLE IF NOT EXISTS pi_override (
  freq_khz INTEGER, pi TEXT, call TEXT, created REAL, PRIMARY KEY (freq_khz, pi));
CREATE TABLE IF NOT EXISTS gain_track (
  freq_khz INTEGER, az INTEGER, gain REAL, chan REAL, floor REAL, ts REAL, PRIMARY KEY (freq_khz, az));
"""


class DXDB:
    def __init__(self, path, qth_lat, qth_lon):
        self.path = path
        self.lat = float(qth_lat)
        self.lon = float(qth_lon)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(log)")}
        if "pi_call" not in cols:           # PI-derived call, kept when it isn't the station's own
            self.db.execute("ALTER TABLE log ADD COLUMN pi_call TEXT")
        if "fmlist_id" not in cols:         # maps.fmdx.org's own station id, reused as FMLIST's "lfd"
            self.db.execute("ALTER TABLE log ADD COLUMN fmlist_id INTEGER")
        if "fmlist_logged_at" not in cols:  # when this catch was last auto-submitted to FMLIST
            self.db.execute("ALTER TABLE log ADD COLUMN fmlist_logged_at REAL")
        txcols = {r[1] for r in self.db.execute("PRAGMA table_info(tx)")}
        if "haat" not in txcols:
            self.db.execute("ALTER TABLE tx ADD COLUMN haat REAL")     # metres; FCC data only
        if "fmlist_id" not in txcols:
            self.db.execute("ALTER TABLE tx ADD COLUMN fmlist_id INTEGER")
        self.db.commit()

    # ---------- import ----------
    def tx_count(self, src=None):
        with self.lock:
            if src:
                return self.db.execute("SELECT COUNT(*) FROM tx WHERE src=?", (src,)).fetchone()[0]
            return self.db.execute("SELECT COUNT(*) FROM tx").fetchone()[0]

    def meta(self, k, default=None):
        with self.lock:
            r = self.db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return r[0] if r else default

    def set_meta(self, k, v):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, str(v)))
            self.db.commit()

    def delete_meta(self, k):
        with self.lock:
            self.db.execute("DELETE FROM meta WHERE k=?", (k,))
            self.db.commit()

    def add_chat(self, nick, text, admin, ts=None):
        with self.lock:
            self.db.execute("INSERT INTO chat VALUES (?,?,?,?)", (ts or time.time(), nick, text, int(admin)))
            self.db.commit()

    def chat_history(self, limit=50):
        with self.lock:
            rows = self.db.execute("SELECT ts, nick, text, admin FROM chat ORDER BY ts DESC LIMIT ?",
                                   (limit,)).fetchall()
        return [{"ts": r["ts"], "nick": r["nick"], "text": r["text"], "admin": bool(r["admin"])} for r in rows[::-1]]

    def gain_track_get(self, freq_khz, az):
        with self.lock:
            r = self.db.execute("SELECT gain, chan, floor, ts FROM gain_track WHERE freq_khz=? AND az=?",
                                (freq_khz, az)).fetchone()
        return {"gain": r[0], "chan": r[1], "floor": r[2], "ts": r[3]} if r else None

    def gain_track_set(self, freq_khz, az, gain, chan, floor, ts=None):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO gain_track VALUES (?,?,?,?,?,?)",
                            (freq_khz, az, gain, chan, floor, ts or time.time()))
            self.db.commit()

    def regions(self):
        """States/provinces with licensed stations in the FCC data, e.g. ['MI', 'OH', 'ON']."""
        with self.lock:
            return [r[0] for r in self.db.execute(
                "SELECT state FROM tx WHERE src='fcc' AND state IS NOT NULL GROUP BY state ORDER BY COUNT(*) DESC")]

    def import_formats(self, region, formats):
        """formats: call -> format, from one state's or province's station list."""
        with self.lock:
            self.db.execute("DELETE FROM fmt WHERE region=?", (region,))
            self.db.executemany("INSERT OR REPLACE INTO fmt VALUES (?,?,?)",
                                [(c, f, region) for c, f in formats.items()])
            self.db.commit()
        return len(formats)

    def import_fmdx(self, data):
        """Load the JSON returned by https://maps.fmdx.org/api?qth=lat,lon"""
        rows = []
        for loc in (data.get("locations") or {}).values():
            for st in loc.get("stations") or []:
                try:
                    f = float(st.get("freq"))
                except (TypeError, ValueError):
                    continue
                name = st.get("station") or ""
                m = re.match(rf"^({CALL_CORE}(?:-FM|-LP)?)\b", name)
                try:
                    fmlist_id = int(st["id"]) if st.get("id") is not None else None
                except (TypeError, ValueError):
                    fmlist_id = None
                rows.append(("fmdx", m.group(1).split("-")[0] if m else None, name, round(f * 1000),
                             (st.get("pi") or "").upper() or None, (st.get("pireg") or "").upper() or None,
                             st.get("ps"), loc.get("name"), None, loc.get("itu"),
                             _f(st.get("erp")), st.get("pol"), _f(loc.get("lat")), _f(loc.get("lon")), fmlist_id))
        with self.lock:
            self.db.execute("DELETE FROM tx WHERE src='fmdx'")
            self.db.executemany("INSERT INTO tx (src,call,station,freq_khz,pi,pireg,ps,city,state,itu,erp_kw,pol,lat,lon,fmlist_id)"
                                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            self.db.commit()
        self.set_meta("fmdx_updated", time.time())
        return len(rows)

    def import_fcc(self, text):
        """Load FCC FM Query output (list=4, pipe-delimited)."""
        rows = []
        for line in text.splitlines():
            if "|" not in line:
                continue
            f = [x.strip() for x in line.strip().strip("|").split("|")]
            if len(f) < 26:
                continue
            # coordinates: find the N/S ... W/E pattern rather than trusting offsets
            k = next((i for i in range(10, len(f) - 8)
                      if f[i] in ("N", "S") and f[i + 4] in ("W", "E")), None)
            if k is None:
                continue
            try:
                lat = (float(f[k + 1]) + float(f[k + 2]) / 60 + float(f[k + 3]) / 3600) * (1 if f[k] == "N" else -1)
                lon = (float(f[k + 5]) + float(f[k + 6]) / 60 + float(f[k + 7]) / 3600) * (-1 if f[k + 4] == "W" else 1)
                freq = float(re.sub(r"[^\d.]", "", f[1]))
            except ValueError:
                continue
            call = f[0].split("-")[0] if f[0] and f[0] != "-" else None
            erp = _f(re.sub(r"[^\d.]", "", f[13])) if len(f) > 13 else None
            erp_v = _f(re.sub(r"[^\d.]", "", f[14])) if len(f) > 14 else None
            erp = max(erp or 0, erp_v or 0) or None
            status = f[8] if len(f) > 8 else ""
            if status not in ("LIC", "STA", "CP", ""):
                continue
            # antenna height above average terrain, horizontal / vertical (m)
            haat = max(_f(f[15]) or -1e9, _f(f[16]) or -1e9) if len(f) > 16 else -1e9
            rows.append(("fcc", call, f[0], round(freq * 1000), None, None, None,
                         f[9].title() if len(f) > 9 else None, f[10] if len(f) > 10 else None,
                         f[11] if len(f) > 11 else None, erp, None, lat, lon,
                         haat if haat > -1e8 else None, status))
        with self.lock:
            self.db.execute("DELETE FROM tx WHERE src='fcc'")
            self.db.executemany("INSERT INTO tx (src,call,station,freq_khz,pi,pireg,ps,city,state,itu,erp_kw,pol,lat,lon,haat)"
                                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [r[:15] for r in rows])
            self.db.commit()
        self.set_meta("fcc_updated", time.time())
        return len(rows)

    # ---------- identification ----------
    def _decorate(self, r, how):
        d = dict(r)
        if d.get("lat") is not None and d.get("lon") is not None:
            d["dist_km"], d["bearing"] = dist_bearing(self.lat, self.lon, d["lat"], d["lon"])
        else:
            d["dist_km"] = d["bearing"] = None
        d["matched_by"] = how
        return d

    @staticmethod
    def _score(d):
        erp_w = max((d.get("erp_kw") or 0.001) * 1000, 1)
        dist = max(d.get("dist_km") or 1, 1)
        return 10 * math.log10(erp_w) / dist

    def identify(self, freq_hz, pi=None, ps=None, callsign=None, hd_call=None):
        """Work out which transmitter is on the air. Evidence, strongest first: a manual
        override for this PI on this channel, the call sign the HD Radio signal announces,
        the PI code, the PS name, then just the frequency."""
        fk = round(freq_hz / 1000)
        lo, hi = fk - 40, fk + 40
        # PI 0000 means "not set" (WXUT, WMTR-FM...): it's no evidence of who's on the air, and matching it
        # picks whichever far-off station is also listed with 0000 here. A manual override still applies.
        pi_id = None if pi in NO_PI else pi
        call = callsign or (pi_to_callsign(pi_id) if pi_id else None)      # what the PI decodes to
        with self.lock:
            cands, how, real_call = [], None, None
            ov = self.db.execute("SELECT call FROM pi_override WHERE freq_khz=? AND pi=?", (fk, pi)).fetchone() if pi else None
            for c, src in ((ov["call"] if ov else None, "override"), (hd_call, "hd")):
                if c and not cands:
                    real_call = real_call or _base_call(c)
                    cands = self.db.execute("SELECT * FROM tx WHERE freq_khz BETWEEN ? AND ? AND call=?",
                                            (lo, hi, _base_call(c))).fetchall()
                    how = src
            if not cands and real_call and not ov:
                # the HD call didn't match any station near this frequency: the real station under
                # that call may just be a strong/nearby one bleeding its announced name onto this
                # channel (sidebands or intermod), not an actual broadcaster here
                img = self._call_image_source(fk, real_call)
                if img:
                    return {"found": False, "best": None, "candidates": [], "derived_call": call, "real_call": None,
                            "matched_by": None, "pi_mismatch": False, "image_of": img}
            if not cands and pi_id and not real_call:
                img = self._image_source(fk, pi_id)
                if img:                     # a strong station's RDS copied onto this channel: nobody is really here
                    return {"found": False, "best": None, "candidates": [], "derived_call": call, "real_call": None,
                            "matched_by": None, "pi_mismatch": False, "image_of": img}
            if not cands and pi_id and not real_call:
                cands = self.db.execute("SELECT * FROM tx WHERE freq_khz BETWEEN ? AND ? AND (pi=? OR pireg=?)",
                                        (lo, hi, pi_id, pi_id)).fetchall()
                how = "pi"
            if not cands and call and not real_call:
                cands = self.db.execute("SELECT * FROM tx WHERE freq_khz BETWEEN ? AND ? AND call=?",
                                        (lo, hi, call)).fetchall()
                how = "call"
            freq_only = []
            if not cands:
                freq_only = self.db.execute("SELECT * FROM tx WHERE freq_khz BETWEEN ? AND ?", (lo, hi)).fetchall()
                # a station sending someone else's PI (common after call changes) can still be found by its PS
                if ps and not real_call:
                    cands = [r for r in freq_only if ps_matches(ps, r["ps"])]
                    how = "ps"
        if cands:
            ds = [self._decorate(r, how) for r in cands]
            if len(ds) > 1 and ps:
                narrowed = [d for d in ds if ps_matches(ps, d.get("ps"))]
                ds = narrowed or ds
            # merge duplicate FCC/fmdx rows for the same facility: prefer fmdx (has PS/PI)
            ds.sort(key=self._score, reverse=True)
            best = ds[0]
            # PI matches come from maps.fmdx.org rows, which lack the state and HAAT: take those
            # from the same station's FCC record
            if best.get("call") and (best.get("state") is None or best.get("haat") is None):
                with self.lock:
                    f = self.db.execute("SELECT state, haat FROM tx WHERE src='fcc' AND call=? AND freq_khz BETWEEN ? AND ?",
                                        (_base_call(best["call"]), lo, hi)).fetchone()
                if f:
                    best["state"] = best.get("state") or f["state"]
                    best["haat"] = best.get("haat") if best.get("haat") is not None else f["haat"]
            real_call = real_call or _base_call(best.get("call")) or None
            # the PI decodes to a different call than the station actually on the air (e.g. WRVF sending KBKL's PI)
            mismatch = bool(call and real_call and _base_call(call) != real_call)
            return {"found": True, "best": _public(best), "others": [_public(d) for d in ds[1:6]],
                    "derived_call": call, "real_call": real_call, "matched_by": how, "pi_mismatch": mismatch}
        ds = [self._decorate(r, "freq") for r in freq_only]
        ds.sort(key=self._score, reverse=True)
        if real_call:                       # overridden / HD-announced call that isn't in the transmitter data
            mismatch = bool(call and _base_call(call) != real_call)
        else:                               # the decoded call isn't licensed on this channel: PI probably not its own
            mismatch = bool(call and ds and not any(_base_call(d.get("call")) == _base_call(call) for d in ds))
        return {"found": False, "best": None, "candidates": [_public(d) for d in ds[:6]], "derived_call": call,
                "real_call": real_call, "matched_by": how if real_call else None, "pi_mismatch": mismatch}

    IMAGE_KM = 250          # a PI from a station this close, on another channel, is an image of it
    IMAGE_SNR = 30          # ...as is a PI the log already has on another channel at this SNR or better

    def _image_source(self, fk, pi):
        """If this PI belongs to a nearby or strongly received station on a different channel and to no
        station listed on this one, the receiver is hearing an image of it. Returns {call, freq_khz} or None.
        Called with self.lock held."""
        lo, hi = fk - 40, fk + 40
        if self.db.execute("SELECT 1 FROM tx WHERE freq_khz BETWEEN ? AND ? AND (pi=? OR pireg=?) LIMIT 1",
                           (lo, hi, pi, pi)).fetchone():
            return None
        src = None
        for r in self.db.execute("SELECT call, freq_khz, lat, lon FROM tx WHERE (pi=? OR pireg=?)"
                                 " AND (freq_khz < ? OR freq_khz > ?)", (pi, pi, lo, hi)):
            if r["lat"] is not None and r["lon"] is not None \
                    and dist_bearing(self.lat, self.lon, r["lat"], r["lon"])[0] <= self.IMAGE_KM:
                src = {"call": r["call"], "freq_khz": r["freq_khz"]}
                break
        if src is None:
            r = self.db.execute("SELECT call, freq_khz FROM log WHERE pi=? AND (freq_khz < ? OR freq_khz > ?)"
                                " AND best_snr >= ? ORDER BY best_snr DESC LIMIT 1", (pi, lo, hi, self.IMAGE_SNR)).fetchone()
            src = {"call": r["call"], "freq_khz": r["freq_khz"]} if r else None
        # a translator relaying that station on this channel carries its PI legitimately
        if src and src["call"] and self.db.execute(
                "SELECT 1 FROM tx WHERE freq_khz BETWEEN ? AND ? AND station LIKE ? LIMIT 1",
                (lo, hi, "%r:" + _base_call(src["call"]) + "%")).fetchone():
            return None
        return src

    def _call_image_source(self, fk, call):
        """Same idea as _image_source, but for an HD-announced call sign instead of a PI: if the
        station actually licensed under this call is nearby/strong and not on this channel, its HD
        sidebands (or an intermod product) are bleeding its name onto an unrelated frequency.
        Returns {call, freq_khz} or None. Called with self.lock held."""
        lo, hi = fk - 40, fk + 40
        if self.db.execute("SELECT 1 FROM tx WHERE freq_khz BETWEEN ? AND ? AND call=? LIMIT 1",
                           (lo, hi, call)).fetchone():
            return None
        src = None
        for r in self.db.execute("SELECT call, freq_khz, lat, lon FROM tx WHERE call=?"
                                 " AND (freq_khz < ? OR freq_khz > ?)", (call, lo, hi)):
            if r["lat"] is not None and r["lon"] is not None \
                    and dist_bearing(self.lat, self.lon, r["lat"], r["lon"])[0] <= self.IMAGE_KM:
                src = {"call": r["call"], "freq_khz": r["freq_khz"]}
                break
        if src is None:
            r = self.db.execute("SELECT call, freq_khz FROM log WHERE call=? AND (freq_khz < ? OR freq_khz > ?)"
                                " AND best_snr >= ? ORDER BY best_snr DESC LIMIT 1", (call, lo, hi, self.IMAGE_SNR)).fetchone()
            src = {"call": r["call"], "freq_khz": r["freq_khz"]} if r else None
        # a translator relaying that station on this channel carries its call legitimately
        if src and self.db.execute(
                "SELECT 1 FROM tx WHERE freq_khz BETWEEN ? AND ? AND station LIKE ? LIMIT 1",
                (lo, hi, "%r:" + _base_call(call) + "%")).fetchone():
            return None
        return src

    def strong_locals(self, max_km=160, min_score=0.0):
        """[(freq_hz, score)] for the strongest expected station on each FM channel, if strong."""
        out = []
        for k in range(879, 1080, 2):
            st = self.nearby(k * 1e5, max_km)
            if st and st[0]["score"] >= min_score:
                out.append((k * 1e5, st[0]["score"]))
        return out

    # ---------- places (for propagation reports that name cities, not coordinates) ----------
    _COUNTRY = {"US": "USA", "USA": "USA", "CA": "CAN", "CAN": "CAN", "MX": "MEX", "MEX": "MEX"}
    _REGIONS = set("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ "
                   "NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY PR ON QC BC AB MB SK NS NB NL PE".split())

    @staticmethod
    def _norm_city(c):
        return " ".join((c or "").lower().replace(",", " ").split())

    def _country(self, c):
        c = (c or "").upper()
        return self._COUNTRY.get(c, c)

    def _city_index(self):
        """{country: {city: [{"lat", "lon", "state"}]}}: one entry per distinct place of that name (same-named
        cities in different states stay apart), each the average of the transmitters listed there."""
        if getattr(self, "_cities", None) is None:
            acc = {}
            with self.lock:
                rows = self.db.execute("SELECT city, state, itu, lat, lon FROM tx WHERE city IS NOT NULL AND lat IS NOT NULL").fetchall()
            for city, state, itu, lat, lon in rows:
                key = self._norm_city(city)
                if len(key) < 3:
                    continue
                places = acc.setdefault(self._country(itu), {}).setdefault(key, [])
                for p in places:                     # same place if within ~60 km
                    if dist_bearing(lat, lon, p["lat"] / p["n"], p["lon"] / p["n"])[0] < 60:
                        p["lat"] += lat; p["lon"] += lon; p["n"] += 1
                        p["state"] = p["state"] or state
                        break
                else:
                    places.append({"lat": lat, "lon": lon, "n": 1, "state": state})
            self._cities = {c: {k: [{"lat": p["lat"] / p["n"], "lon": p["lon"] / p["n"], "state": p["state"]} for p in v]
                                for k, v in d.items()} for c, d in acc.items()}
        return self._cities

    def place_candidates(self, text, country=None):
        """Every known place a free-text location could mean (longest city name found in the text;
        a state/province abbreviation in the text narrows it)."""
        idx = self._city_index()
        c = self._country(country)
        if c and c not in idx:      # a country we hold no places for (Europe...): "Novi Sad" isn't Novi, MI
            return []
        raw = "".join(ch if ch.isalnum() or ch in " -'" else " " for ch in (text or ""))
        regions = {w for w in raw.split() if w in self._REGIONS}
        words = raw.lower().split()
        for n in (3, 2, 1):
            names = [" ".join(words[i:i + n]) for i in range(len(words) - n + 1)]
            found = [(k, p) for k in names for cc in ([c] if c else list(idx)) for p in idx.get(cc, {}).get(k, [])]
            if found:
                if regions:
                    found = [f for f in found if f[1]["state"] in regions] or found
                return [{"lat": p["lat"], "lon": p["lon"], "city": k, "state": p["state"]} for k, p in found]
        return []

    def tx_candidates(self, freq_mhz, city, country=None):
        """Where a logged transmitter could be: stations on that frequency in a city of that name;
        failing that, the places of that name."""
        fk = round(float(freq_mhz) * 1000)
        c, name = self._country(country), self._norm_city(city)
        if not name:
            return []
        with self.lock:
            rows = self.db.execute("SELECT call, city, state, itu, lat, lon FROM tx WHERE freq_khz BETWEEN ? AND ? AND lat IS NOT NULL",
                                   (fk - 50, fk + 50)).fetchall()
        out = []
        for call, rcity, state, itu, lat, lon in rows:
            if self._norm_city(rcity).startswith(name[:12]) and (not c or self._country(itu) == c):
                if not any(dist_bearing(lat, lon, o["lat"], o["lon"])[0] < 30 for o in out):
                    out.append({"lat": lat, "lon": lon, "call": call, "city": rcity, "state": state})
        if out:
            return out
        return [{**p, "call": None} for p in self.place_candidates(city, country)]

    # ---------- possible stations on a channel ----------
    def nearby(self, freq_hz, max_km=322, prop=None, antenna=None):
        """Everything licensed on this channel within max_km (default 200 mi), strongest
        expected first. FCC rows give ERP, HAAT and site; maps.fmdx.org rows add the PI/PS a
        station is known to send. The ranking is a rough path-loss estimate: free space out to the
        radio horizon (from HAAT and a 10 m receive antenna), then ~0.3 dB/km beyond it, about the
        slope of the FCC F(50,50) curves at these ranges. Good enough to order candidates, not a
        coverage prediction.

        prop (prop.Propagation.snapshot()) widens the net while the band is open: stations out to
        1000 km lined up with a tropo duct (ranked with a duct's lower loss), and stations about twice
        as far away as an FM-capable Es cloud, in its direction. Those are tagged "via". A duct also
        lifts stations inside the usual range that it lines up with.

        antenna ({"heading", "beamwidth"}) adds a directional antenna's gain to the ranking: -3 dB at
        the beam edge, falling off as the square of the angle, down to a 20 dB front-to-back floor."""
        tropo = [b for b in (prop or {}).get("tropo") or []]
        es_fm = [b for b in (prop or {}).get("es") or [] if b.get("muf", 0) >= 88]

        def via(d):
            dist, brg = d.get("dist_km"), d.get("bearing")
            if dist is None or brg is None:
                return None
            if dist <= max_km:
                return "local"
            if dist <= 1000 and any(_ang(brg, b["brg"]) <= 20 for b in tropo):
                return "tropo"
            if any(_ang(brg, b["brg"]) <= 12 and 1.5 * b["km"] <= dist <= 2.5 * b["km"] for b in es_fm):
                return "es"
            return None

        fk = round(freq_hz / 1000)
        with self.lock:
            rows = self.db.execute("SELECT * FROM tx WHERE freq_khz BETWEEN ? AND ?", (fk - 10, fk + 10)).fetchall()
        by_call, nameless = {}, []
        for r in rows:
            d = self._decorate(r, "freq")
            d["via"] = via(d)
            if not d["via"]:
                continue
            call = _base_call(d.get("call"))
            if not call or call == "NEW":
                if d["src"] == "fmdx":
                    nameless.append(d)
                continue
            m = by_call.setdefault(call, {"call": call})
            if d["src"] == "fcc":
                # several FCC records per call (licence, permits, aux): keep the strongest
                if m.get("_fcc") is None or (d.get("erp_kw") or 0) > (m["_fcc"].get("erp_kw") or 0):
                    m["_fcc"] = d
            else:
                m["_fmdx"] = d
        out = []
        for call, m in by_call.items():
            fcc, fx = m.get("_fcc"), m.get("_fmdx")
            base = fcc or fx
            out.append({"call": call, "city": base.get("city"), "state": base.get("state"), "itu": base.get("itu"),
                        "erp_kw": (fcc or {}).get("erp_kw") or (fx or {}).get("erp_kw"),
                        "haat_m": (fcc or {}).get("haat"), "dist_km": round(base["dist_km"], 1),
                        "bearing": round(base["bearing"]) if base.get("bearing") is not None else None,
                        "pi": (fx or {}).get("pi"), "ps": (fx or {}).get("ps"), "via": base["via"]})
        with self.lock:
            fmts = dict(self.db.execute("SELECT call, format FROM fmt").fetchall()) if out else {}
        for o in out:
            o["format"] = fmts.get(o["call"])
        for d in nameless:
            out.append({"call": None, "station": d.get("station"), "city": d.get("city"), "itu": d.get("itu"),
                        "erp_kw": d.get("erp_kw"), "haat_m": None, "dist_km": round(d["dist_km"], 1),
                        "bearing": round(d["bearing"]) if d.get("bearing") is not None else None,
                        "pi": d.get("pi"), "ps": d.get("ps"), "via": d["via"]})
        for s in out:
            erp_w = max((s["erp_kw"] or 0.001) * 1000, 1)
            h = max(s["haat_m"] or 60, 3)                      # unknown HAAT: assume a typical 60 m
            d = max(s["dist_km"], 1)
            horizon = 4.12 * (math.sqrt(h) + math.sqrt(10))     # km
            if s["via"] == "es":                                 # one hop off the E layer: a flat ~20 dB extra
                s["score"] = round(10 * math.log10(erp_w) - 20 * math.log10(d) - 20, 1)
            else:                                                # a duct cuts the loss past the horizon
                ducted = s["bearing"] is not None and any(_ang(s["bearing"], b["brg"]) <= 20 for b in tropo)
                slope = 0.1 if s["via"] == "tropo" or ducted else 0.3
                s["score"] = round(10 * math.log10(erp_w) - 20 * math.log10(d) - slope * max(0.0, d - horizon), 1)
            heading = (antenna or {}).get("heading")
            if heading is not None and s["bearing"] is not None:
                half = max(float(antenna.get("beamwidth") or 60) / 2, 1.0)
                s["ant_db"] = round(max(-20.0, -3.0 * (_ang(s["bearing"], heading) / half) ** 2), 1)
                s["score"] = round(s["score"] + s["ant_db"], 1)
        out.sort(key=lambda s: s["score"], reverse=True)
        return out

    # ---------- false-PI overrides ----------
    def set_override(self, freq_hz, pi, call):
        fk = round(freq_hz / 1000)
        with self.lock:
            if call:
                self.db.execute("INSERT OR REPLACE INTO pi_override VALUES (?,?,?,?)",
                                (fk, pi.upper(), _base_call(call), time.time()))
            else:
                self.db.execute("DELETE FROM pi_override WHERE freq_khz=? AND pi=?", (fk, pi.upper()))
            self.db.commit()

    def overrides(self):
        with self.lock:
            return [dict(r) for r in self.db.execute("SELECT * FROM pi_override ORDER BY freq_khz")]

    # ---------- log ----------
    def log_hit(self, freq_hz, pi, ps, rt, snr, tx, callsign=None):
        """Upsert into the first-heard log. Returns (entry, is_new).
        pi None: a station identified only by the call sign its HD Radio signal announces (no RDS);
        such a row is keyed by its call, and takes the PI if RDS later confirms one for the same call."""
        if (tx or {}).get("image_of"):          # images are never logged
            return None, False
        fk = round(freq_hz / 1000)
        now = time.time()
        b = (tx or {}).get("best") or {}
        # log the station actually identified; the PI-derived call is only a fallback since PIs can be wrong
        real = (tx or {}).get("real_call") or b.get("call")
        call = real or callsign or (tx or {}).get("derived_call")
        pi_call = (tx or {}).get("derived_call") if (tx or {}).get("pi_mismatch") else None
        if pi is None and not call:
            return None, False
        was_hd = False
        with self.lock:
            if pi is not None:
                row = self.db.execute("SELECT rowid, * FROM log WHERE freq_khz=? AND pi=?", (fk, pi)).fetchone()
                if row is None and call:                       # heard on HD first: give that row its PI
                    hd = self.db.execute("SELECT rowid FROM log WHERE freq_khz=? AND pi IS NULL AND call=?",
                                         (fk, call)).fetchone()
                    if hd:
                        self.db.execute("UPDATE log SET pi=? WHERE rowid=?", (pi, hd["rowid"]))
                        row = self.db.execute("SELECT rowid, * FROM log WHERE rowid=?", (hd["rowid"],)).fetchone()
                        was_hd = True
                if row is None and call:
                    # same call, same channel, already RDS-confirmed under a different PI: a settling
                    # transient right after retune can occasionally decode a consistent-but-wrong PI
                    # for the first few groups and get "confirmed" before the real one ever arrives --
                    # that's a bad read of a station we already know, not a new one on this channel
                    known = self.db.execute("SELECT rowid FROM log WHERE freq_khz=? AND call=? AND pi IS NOT NULL AND pi!=?",
                                            (fk, call, pi)).fetchone()
                    if known:
                        row = self.db.execute("SELECT rowid, * FROM log WHERE rowid=?", (known["rowid"],)).fetchone()
            else:
                row = self.db.execute("SELECT rowid, * FROM log WHERE freq_khz=? AND pi IS NULL AND call=?",
                                      (fk, call)).fetchone()
                if row is None and call:
                    # the same station may already be RDS-confirmed on this channel: an HD-only hit
                    # (RDS dipped below the 3-group confirmation threshold) is that station, not a new one
                    pirow = self.db.execute("SELECT rowid FROM log WHERE freq_khz=? AND pi IS NOT NULL AND call=?",
                                            (fk, call)).fetchone()
                    if pirow:
                        row = self.db.execute("SELECT rowid, * FROM log WHERE rowid=?", (pirow["rowid"],)).fetchone()
            # Final gate before writing a brand-new row: re-check for an image independently of
            # how tx/identify() got here. identify() only runs this check on the plain PI-match
            # path; an override/HD-announced-call/PS match that reaches log_hit with a PI set can
            # skip it entirely (e.g. a strong nearby station's HD sideband leaking into the next
            # channel and getting its call announced there). A PI this close/strong elsewhere is
            # still an image no matter which evidence path found it.
            if row is None and pi is not None and self._image_source(fk, pi):
                return None, False
            # A PI that matches no known station at all (no call, no station record) carries nothing
            # worth logging: it's indistinguishable from a bad RDS decode and clutters the log with
            # entries nobody can ever verify.
            if row is None and not call and not b.get("station"):
                return None, False
            if row is None:
                self.db.execute("INSERT INTO log (freq_khz, pi, call, ps, station, city, itu, dist_km, bearing,"
                                " first_heard, last_heard, hits, best_snr, rt, pi_call, fmlist_id)"
                                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (fk, pi, call, ps or None, b.get("station"), b.get("city"), b.get("itu"),
                                 b.get("dist_km"), b.get("bearing"), now, now, 1, snr, rt or None, pi_call,
                                 b.get("fmlist_id")))
                rowid = self.db.execute("SELECT last_insert_rowid()").fetchone()[0]
                is_new = True
            else:
                self.db.execute("""UPDATE log SET last_heard=?, hits=hits+1,
                        best_snr=MAX(COALESCE(best_snr,-99), ?),
                        ps=COALESCE(?, ps), rt=COALESCE(?, rt), call=COALESCE(?, call, ?), pi_call=CASE WHEN ? THEN ? ELSE pi_call END,
                        station=COALESCE(?, station), city=COALESCE(?, city), itu=COALESCE(?, itu),
                        dist_km=COALESCE(?, dist_km), bearing=COALESCE(?, bearing), fmlist_id=COALESCE(?, fmlist_id)
                        WHERE rowid=?""",
                                (now, snr if snr is not None else -99, ps or None, rt or None, real, call, real is not None, pi_call,
                                 b.get("station"), b.get("city"), b.get("itu"), b.get("dist_km"),
                                 b.get("bearing"), b.get("fmlist_id"), row["rowid"]))
                rowid = row["rowid"]
                is_new = False
            self.db.commit()
            entry = dict(self.db.execute("SELECT rowid, * FROM log WHERE rowid=?", (rowid,)).fetchone())
        entry["new"] = is_new
        entry["was_hd"] = was_hd
        return entry, is_new

    def mark_fmlist_logged(self, rowid, when=None):
        with self.lock:
            self.db.execute("UPDATE log SET fmlist_logged_at=? WHERE rowid=?", (when or time.time(), rowid))
            self.db.commit()

    def log_entries(self, limit=500):
        with self.lock:
            rows = self.db.execute("SELECT * FROM log ORDER BY first_heard DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def clear_log(self):
        with self.lock:
            self.db.execute("DELETE FROM log")
            self.db.commit()

    def delete_log_entry(self, freq_khz, pi):
        """Remove one row (freq_khz, pi): the log table's primary key. pi is None for an
        HD-only entry (no RDS). Returns True if a row was actually removed."""
        with self.lock:
            if pi is None:
                cur = self.db.execute("DELETE FROM log WHERE freq_khz=? AND pi IS NULL", (freq_khz,))
            else:
                cur = self.db.execute("DELETE FROM log WHERE freq_khz=? AND pi=?", (freq_khz, pi))
            self.db.commit()
            return cur.rowcount > 0


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _base_call(c):
    return (c or "").split("-")[0].strip().upper()


def _public(d):
    keys = ("src", "call", "station", "freq_khz", "pi", "ps", "city", "state", "itu",
            "erp_kw", "pol", "lat", "lon", "dist_km", "bearing", "matched_by", "fmlist_id")
    out = {k: d.get(k) for k in keys}
    for k in ("dist_km", "bearing"):
        if out[k] is not None:
            out[k] = round(out[k], 1)
    return out


# ---------------------------------------------------------------- downloads

UA = "curl/8.5.0"   # the FCC's CDN rejects browser-like user agents


def fetch_fmdx(lat, lon, timeout=60):
    url = f"https://maps.fmdx.org/api?qth={lat},{lon}"
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "fmdx-sdr/0.1"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _dms(v):
    v = abs(v)
    d = int(v)
    m = int((v - d) * 60)
    s = round(((v - d) * 60 - m) * 60)
    return d, m, s


FCC_MAX_RADIUS_KM = 475             # the FM Query rejects anything larger


def fetch_fcc(lat, lon, radius_km=FCC_MAX_RADIUS_KM, timeout=120):
    radius_km = min(int(radius_km), FCC_MAX_RADIUS_KM)
    dlat, mlat, slat = _dms(lat)
    dlon, mlon, slon = _dms(lon)
    q = {
        "call": "", "arn": "", "state": "", "city": "", "freq": "87.7", "fre2": "108.0",
        "serv": "", "vac": "", "facid": "", "asrn": "", "class": "", "list": "4",
        "NextTab": "Results to Next Page/Tab", "dist": str(radius_km),
        "dlat2": dlat, "mlat2": mlat, "slat2": slat, "NS": "N" if lat >= 0 else "S",
        "dlon2": dlon, "mlon2": mlon, "slon2": slon, "EW": "W" if lon < 0 else "E", "size": "9",
    }
    url = "https://transition.fcc.gov/fcc-bin/fmq?" + urllib.parse.urlencode(q)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        text = r.read().decode("latin-1")
    if "|" not in text:                 # an error message instead of pipe-delimited records
        raise IOError("FCC query refused: " + " ".join(text.split())[:200])
    return text


# ---------------------------------------------------------------- station formats (Wikipedia)

REGION_PAGES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
    "CT": "Connecticut", "DE": "Delaware", "DC": "Washington, D.C.", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts",
    "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
    "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico",
    "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming", "PR": "Puerto Rico",
    "ON": "Ontario", "QC": "Quebec", "BC": "British Columbia", "AB": "Alberta", "MB": "Manitoba",
    "SK": "Saskatchewan", "NS": "Nova Scotia", "NB": "New Brunswick", "NL": "Newfoundland and Labrador",
    "PE": "Prince Edward Island",
}


class _Tables(HTMLParser):
    """Every <table> in a page as rows of cell text (footnote markers dropped)."""

    def __init__(self):
        super().__init__()
        self.tables, self.stack, self.cell, self.skip = [], [], None, 0

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.stack.append([])
        elif tag == "tr" and self.stack:
            self.stack[-1].append([])
        elif tag in ("td", "th") and self.stack and self.stack[-1]:
            self.cell = []
        elif tag in ("sup", "style"):
            self.skip += 1
        elif tag == "br" and self.cell is not None:
            self.cell.append(" ")

    def handle_endtag(self, tag):
        if tag == "table" and self.stack:
            self.tables.append(self.stack.pop())
        elif tag in ("td", "th") and self.cell is not None and self.stack and self.stack[-1]:
            self.stack[-1][-1].append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag in ("sup", "style") and self.skip:
            self.skip -= 1

    def handle_data(self, d):
        if self.cell is not None and not self.skip:
            self.cell.append(d)


def parse_formats(html):
    """call -> format from the tables of a Wikipedia 'List of radio stations in ...' page.
    FM only where the table says which band; Canadian lists use lower case, so it's capitalised."""
    p = _Tables()
    p.feed(html)
    out = {}
    for t in p.tables:
        if not t:
            continue
        hdr = [h.lower() for h in t[0]]
        ci = next((i for i, h in enumerate(hdr) if h.startswith("call")), None)
        fi = next((i for i, h in enumerate(hdr) if "format" in h), None)
        qi = next((i for i, h in enumerate(hdr) if h.startswith("freq")), None)
        if ci is None or fi is None:
            continue
        for r in t[1:]:
            if len(r) <= max(ci, fi) or not r[fi]:
                continue
            if qi is not None and len(r) > qi and "AM" in r[qi] and "FM" not in r[qi]:
                continue
            m = re.match(r"[CKWX][A-Z]{2,3}", r[ci])
            if m:
                out.setdefault(m.group(0), r[fi][:1].upper() + r[fi][1:])
    return out


def fetch_formats(region, timeout=60):
    page = REGION_PAGES.get(region)
    if not page:
        return None
    q = urllib.parse.urlencode({"action": "parse", "page": f"List of radio stations in {page}", "prop": "text",
                                "format": "json", "formatversion": "2", "redirects": "1"})
    req = urllib.request.Request("https://en.wikipedia.org/w/api.php?" + q,
                                 headers={"User-Agent": "fmdx-sdr/0.1 (station format lookup)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read())
    return parse_formats(data["parse"]["text"])
