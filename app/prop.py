"""Propagation indicator: where VHF is open right now, as directions around the receiver.

Tropo: vhf.dxview.org's text view of long 2 m APRS paths (APRS-IS), the data behind its tropo map.
Paths of 250-400 km between high digipeaters happen every day, and a duct 600 miles off says little about
here, so two kinds count:
  - enhanced: long paths (400+ km) passing close by (within 250 km). A duct running past carries DX from
    both its ends, so each counts as a direction, out to that end.
  - local: shorter paths (150+ km) with an end in this area (proven_mi): direct evidence of conditions
    here, pointing toward the far end.

Sporadic E, from the sources FM DXers use (PSKReporter's automatic FT8 decodes proved too loose):
  - FMLIST's ES ticker: live FM broadcast Es logs. A log heard within ~50 mi of here is *proven* FM Es,
    with the transmitter's direction and distance. Every other log marks an FM-capable cloud.
  - DXHeat (DX cluster) spots on 6 m, 4 m and 2 m whose comment gives both grid squares and an Es
    (or no) mode tag, the way DXMaps reads the cluster; MS, tropo, EME... are skipped.
  - The North American MUF is estimated from those same paths (both ends in North America), the way
    DXMaps does. (fmdx.org's "north_america" figure was tried and dropped: it includes South America.)
A log or Es path with an end within proven_mi of here makes FM Es *proven* (FM) or *potential* (other bands).
A single-hop Es path
(about 700-2400 km) reflects off the Es cloud at its midpoint. The path length also bounds the
cloud's critical frequency: a signal at f reflecting over distance d needs foEs >= f / k(d), where
k is the secant factor for a layer 110 km up. From the receiver, the same cloud at distance D gives
a 2D-long path, so its MUF here is about foEs * k(2D). When that reaches the FM band, FM Es from
that direction (at about 2D) is likely. Rule of thumb it reproduces: 6 m skip under ~700 km means FM.
"""
import logging
import math
import json
import re
import time
import urllib.parse
import urllib.request

from dxdb import dist_bearing

log = logging.getLogger("prop")

UA = "fmdx-sdr/0.1 (propagation indicator)"
R_EARTH = 6371.0
ES_HEIGHT = 110.0


def grid_to_latlon(g):
    """Centre of a 4- or 6-character Maidenhead locator."""
    g = g.strip()
    if not re.match(r"^[A-Ra-r]{2}\d{2}([A-Xa-x]{2})?", g):
        return None
    g = g[:6] if len(g) >= 6 and g[4:6].isalpha() else g[:4]
    lon = (ord(g[0].upper()) - 65) * 20 - 180 + int(g[2]) * 2
    lat = (ord(g[1].upper()) - 65) * 10 - 90 + int(g[3])
    if len(g) == 6:
        lon += (ord(g[4].lower()) - 97) * (2 / 24) + 1 / 24
        lat += (ord(g[5].lower()) - 97) * (1 / 24) + 1 / 48
    else:
        lon += 1
        lat += 0.5
    return lat, lon


def midpoint(lat1, lon1, lat2, lon2):
    p1, p2, l1 = math.radians(lat1), math.radians(lat2), math.radians(lon1)
    dl = math.radians(lon2 - lon1)
    bx, by = math.cos(p2) * math.cos(dl), math.cos(p2) * math.sin(dl)
    p = math.atan2(math.sin(p1) + math.sin(p2), math.sqrt((math.cos(p1) + bx) ** 2 + by ** 2))
    return math.degrees(p), math.degrees(l1 + math.atan2(by, math.cos(p1) + bx))


def secant(d_km, h=ES_HEIGHT):
    """Obliquity factor (MUF / critical frequency) for a one-hop path of d_km via a layer h km up."""
    th = d_km / (2 * R_EARTH)
    rr = R_EARTH / (R_EARTH + h)
    elev = math.atan2(math.cos(th) - rr, math.sin(th))
    sin_i = rr * math.cos(elev)
    return 1 / math.sqrt(max(1 - sin_i * sin_i, 1e-6))


def fetch_tropo(timeout=30):
    """[(grid_a, grid_b, km)] from the North America text view (paths of 150 km or more)."""
    url = "https://vhf.dxview.org/text_display?reg=North-America&dist=150"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        html = r.read().decode("utf-8", "replace")
    return [(a, b, float(km)) for a, km, b in
            re.findall(r"<div>([A-R]{2}\d{2})\s+[NSEW]{1,3}\s+(\d+)\s*km to ([A-R]{2}\d{2})</div>", html)]


UA_FM = "fmdx-sdr (personal FM DX receiver; Es indicator)"


def fetch_esticker(domain, timeout=30):
    """FMLIST ES ticker: one line per log, '|'-separated:
    freq | programme | tx city | tx continent | tx country | receiver | date (YYYY-MM-DD) | time (HHMM, UTC) | ... | id"""
    url = "https://www.fmlist.org/esticker.php?" + urllib.parse.urlencode({"cb": int(time.time()), "domain": domain})
    req = urllib.request.Request(url, headers={"User-Agent": UA_FM})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def parse_esticker(text):
    out = []
    for line in (text or "").splitlines():
        f = [x.strip() for x in line.split("|")]
        if len(f) < 9:
            continue
        try:
            freq = float(f[0].replace(",", "."))
            d, hm = f[6], f[7].replace(":", "")
            ts = time.mktime(time.strptime(f"{d} {hm[:4]}", "%Y-%m-%d %H%M")) - time.timezone
        except ValueError:
            continue
        lid = next((x for x in f[8:] if x.isdigit()), "")
        rx = f[5]
        mc = re.search(r"\[([A-Za-z0-9]{1,4})\]\s*$", rx)
        out.append({"freq": freq, "program": f[1], "city": f[2], "cont": f[3].upper(), "country": f[4].upper(),
                    "rx": rx, "rx_country": mc.group(1).upper() if mc else None, "ts": ts, "id": lid})
    return out


DXHEAT_BANDS = {"6": "6 m", "4": "4 m", "2": "2 m"}


def fetch_dxheat(band_id, timeout=30):
    q = ("a=50&b=" + band_id + "".join(f"&cdx={c}" for c in ("NA", "EU", "SA", "AS", "AF", "OC")) +
         "".join(f"&cde={c}" for c in ("NA", "EU", "SA", "AS", "AF", "OC")) + "&m=CW&m=PHONE&m=DIGI&spam=0")
    req = urllib.request.Request("https://dxheat.com/source/spots/?" + q, headers={"User-Agent": UA_FM})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


# VHF cluster comments carry the path: "EL99IA<ES>EM75EC", "FN20<>EN61", "IO80XS(TR)IO70OJ"...
_PATH = re.compile(r"\b([A-R]{2}\d{2}(?:[A-X]{2})?)\s*(?:<|&lt;|\()\s*([A-Z0-9]{0,4})\s*(?:>|&gt;|\))\s*([A-R]{2}\d{2}(?:[A-X]{2})?)\b", re.I)


def parse_dxheat(spots):
    """[(grid_a, grid_b, freq_hz, ts)] for spots whose comment gives both ends and an Es (or no) mode tag."""
    out = []
    for x in spots or []:
        m = _PATH.search(x.get("Comment") or "")
        if not m or m.group(2).upper() not in ("", "ES", "E", "SPE", "SPOR"):
            continue
        try:
            f = float(x["Frequency"]) * 1e3
            d, hm = x["Date"], x["Time"]                     # "04/10/26", "13:59" (UTC)
            ts = time.mktime(time.strptime(f"{d} {hm}", "%d/%m/%y %H:%M")) - time.timezone
        except (KeyError, ValueError):
            continue
        out.append((m.group(1), m.group(3), f, ts))
    return out


# shortest path counted as Es per band: below this it's more likely tropo (2 m ducts easily reach
# 1000 km) or scatter. The longest is one hop, ~2300 km.
ES_MIN_KM = {"6 m": 700, "4 m": 800, "2 m": 1300}


def band_of(f):
    return "6 m" if f < 54e6 else "4 m" if f < 72e6 else "2 m" if 144e6 <= f <= 148e6 else None


class Propagation:
    """Polls both feeds and keeps the blips near the receiver. Not thread-safe: one poller."""

    TROPO_MIN_KM = 400         # shorter 2 m APRS paths are everyday line-of-sight between high sites
    TROPO_NEAR_KM = 250        # ...and the path must pass this close to the receiver
    ES_RANGE_KM = 1200         # half the longest one-hop Es path: clouds beyond can't reach here
    TROPO_EVERY = 600          # be gentle with a hobbyist's site
    ES_EVERY = 120             # FMLIST ticker
    SPOTS_EVERY = 300          # DXHeat (three bands) and the fmdx.org MUF
    MAX_AGE = 1800             # Es moves fast: only the last half hour counts

    def __init__(self, lat, lon, places=None, proven_mi=50, domain="fmdx-sdr", tropo_min_km=400, tropo_near_km=250,
                 tropo_local_min_km=150):
        """places: dxdb.DXDB (tx_candidates / place_candidates) to put FM logs on the map."""
        self.lat, self.lon = float(lat), float(lon)
        self.places, self.proven_km, self.domain = places, float(proven_mi) * 1.609344, domain
        self.TROPO_MIN_KM, self.TROPO_NEAR_KM = float(tropo_min_km), float(tropo_near_km)
        self.TROPO_LOCAL_MIN_KM = float(tropo_local_min_km)
        self.tropo, self.es, self.es_proven, self.es_potential, self.na_muf = [], [], [], [], None
        self.fm_logs, self.spot_paths = [], []
        self.t_tropo = self.t_es = self.t_spots = 0.0
        self.err = {}
        self.unplaced = set()      # ticker lines we couldn't locate (logged once each, to improve the parser)

    def due(self, now=None):
        now = now or time.time()
        return now - self.t_tropo >= self.TROPO_EVERY or now - self.t_es >= self.ES_EVERY \
            or now - self.t_spots >= self.SPOTS_EVERY

    def poll(self, now=None):
        """Fetch whatever is due. Returns True if anything changed."""
        now = now or time.time()
        changed = False
        if now - self.t_tropo >= self.TROPO_EVERY:
            self.t_tropo = now
            try:
                self.tropo = self._tropo_blips(fetch_tropo())
                self.err.pop("tropo", None)
                changed = True
            except Exception as e:
                self.err["tropo"] = str(e)
                log.warning("tropo feed (vhf.dxview.org) failed: %s", e)
        if now - self.t_es >= self.ES_EVERY:
            self.t_es = now
            try:
                self.fm_logs = self._place_logs(parse_esticker(fetch_esticker(self.domain)), now)
                self.err.pop("es", None)
            except Exception as e:
                self.err["es"] = "rate-limited" if "429" in str(e) else str(e)
                log.warning("Es feed (FMLIST ticker) failed: %s", e)
            changed = True
        if now - self.t_spots >= self.SPOTS_EVERY:
            self.t_spots = now
            spots, ok = [], False
            for bid in DXHEAT_BANDS:
                try:
                    spots += parse_dxheat(fetch_dxheat(bid))
                    ok = True
                except Exception as e:
                    log.warning("Es feed (DXHeat %s) failed: %s", DXHEAT_BANDS[bid], e)
            if ok:
                self.spot_paths = [s for s in spots if now - s[3] <= self.MAX_AGE]
                self.err.pop("spots", None)
            else:
                self.err["spots"] = "unavailable"
            changed = True
        if changed:
            self._es_summary(now)
        return changed

    # ---------- FM logs (FMLIST) ----------
    def _pair(self, txs, rxs):
        """The transmitter/receiver reading that makes a single-hop Es path (600-2600 km), nearest 1600 km."""
        best = None
        for t in txs:
            for r in rxs:
                d, _ = dist_bearing(t["lat"], t["lon"], r["lat"], r["lon"])
                if 600 <= d <= 2600 and (best is None or abs(d - 1600) < abs(best[2] - 1600)):
                    best = (t, r, d)
        return best

    def _place_logs(self, entries, now):
        out = []
        for e in entries:
            if now - e["ts"] > self.MAX_AGE or not self.places:
                continue
            txs = self.places.tx_candidates(e["freq"], e["city"], e["country"])
            rxs = self.places.place_candidates(re.sub(r"\[[^\]]*\]\s*$", "", e["rx"]), e["rx_country"])
            # proven: either end is local (a far listener hearing a station from here proves the path
            # too), whichever same-named place the log means
            isnear = lambda p: dist_bearing(self.lat, self.lon, p["lat"], p["lon"])[0] <= self.proven_km
            near_rx, near_tx = [r for r in rxs if isnear(r)], [t for t in txs if isnear(t)]
            local = "rx" if near_rx and self._pair(txs, near_rx) else "tx" if near_tx and self._pair(near_tx, rxs) else None
            pair = self._pair(txs, near_rx) if local == "rx" else self._pair(near_tx, rxs) if local == "tx" \
                else self._pair(txs, rxs)
            if not pair:
                key = (e["city"], e["rx"])
                if key not in self.unplaced:
                    self.unplaced.add(key)
                    log.info("Es ticker: couldn't place %.1f %s (%s) heard by %r (%d tx, %d rx candidates)",
                             e["freq"], e["program"], e["city"], e["rx"], len(txs), len(rxs))
                continue
            t, r, path_km = pair
            out.append({**e, "tx": [t["lat"], t["lon"]], "call": t.get("call"), "rxpos": [r["lat"], r["lon"]],
                        "path_km": round(path_km), "local": local})
        return out

    # ---------- summary: proven / potential / possible, and the North American MUF ----------
    NA_BOX = (14.0, 72.0, -170.0, -50.0)       # lat, lat, lon, lon: Canada, US, Mexico, Caribbean

    def _in_na(self, lat, lon):
        a, b, c, d = self.NA_BOX
        return a <= lat <= b and c <= lon <= d

    def _es_summary(self, now):
        proven, potential, clouds, na = [], [], [], []
        # FM logs (FMLIST)
        for g in self.fm_logs:
            age = now - g["ts"]
            if g["local"]:                                    # an end within proven_mi of here: proven FM Es
                far = g["tx"] if g["local"] == "rx" else g["rxpos"]
                d, brg = dist_bearing(self.lat, self.lon, *far)
                proven.append({"brg": round(brg), "km": round(d), "freq": g["freq"], "program": g["program"],
                               "city": g["city"], "call": g.get("call"), "rx": g["rx"], "end": g["local"],
                               "age": round(age)})
            mlat, mlon = midpoint(*g["tx"], *g["rxpos"])     # every FM log marks an FM-capable cloud
            clouds.append(self._cloud(mlat, mlon, g["freq"] * 1e6, g["path_km"], "FM", age,
                                      f"{g['freq']:.1f} {g['program']}"))
            if self._in_na(*g["tx"]) and self._in_na(*g["rxpos"]):
                na.append(g["freq"] * 1e6 / secant(g["path_km"]))
        # cluster spots (DXHeat)
        for pa, pb, f, path_km, band, t in self._spot_es_paths():
            fo = f / secant(path_km)
            if self._in_na(*pa) and self._in_na(*pb):
                na.append(fo)
            for here, far in ((pa, pb), (pb, pa)):            # an end within proven_mi: potential
                if dist_bearing(self.lat, self.lon, *here)[0] <= self.proven_km:
                    d, brg = dist_bearing(self.lat, self.lon, *far)
                    potential.append({"brg": round(brg), "km": round(d), "band": band, "freq": round(f / 1e6, 3),
                                      "muf": round(min(fo * secant(2300) / 1e6, 250)), "age": round(now - t)})
                    break
            clouds.append(self._cloud(*midpoint(*pa, *pb), f, path_km, band, now - t, f"{band} path"))
        self.es_proven = sorted(proven, key=lambda p: p["age"])[:20]
        self.es_potential = sorted(potential, key=lambda p: -p["muf"])[:20]
        self.es = sorted([c for c in clouds if c], key=lambda x: -x["muf"])[:150]
        for c in self.es:
            c.pop("_mid", None)
        # the North American MUF: the best cloud's MUF on a long (~2000 km) hop, as DXMaps estimates it
        self.na_muf = {"mhz": round(min(max(na) * secant(2000) / 1e6, 250)), "paths": len(na)} if na else None

    def _cloud(self, mlat, mlon, f_hz, path_km, band, age, label):
        if mlat < 15:                                         # TEP and other low-latitude modes, not Es
            return None
        d, brg = dist_bearing(self.lat, self.lon, mlat, mlon)
        if d > self.ES_RANGE_KM:
            return None
        fo = f_hz / secant(path_km)                           # lower bound on the cloud's critical frequency
        muf = min(fo * secant(min(max(2 * d, 300), 2300)) / 1e6, 250)
        return {"brg": round(brg), "km": round(d), "path_km": round(path_km), "band": band, "muf": round(muf),
                "age": round(age), "label": label, "_mid": (mlat, mlon)}

    def _spot_es_paths(self):
        """Cluster spots that are plausibly single-hop Es: [(a_latlon, b_latlon, f_hz, path_km, band, ts)]."""
        out, seen = [], set()
        for a, b, f, t in self.spot_paths:
            band = band_of(f)
            pa, pb = grid_to_latlon(a), grid_to_latlon(b)
            if not band or not pa or not pb or (a[:4], b[:4], band) in seen:
                continue
            path_km, _ = dist_bearing(*pa, *pb)
            if not ES_MIN_KM[band] <= path_km <= 2400 or midpoint(*pa, *pb)[0] < 15:   # tropo/scatter, multi-hop, TEP
                continue
            seen.add((a[:4], b[:4], band))
            out.append((pa, pb, f, path_km, band, t))
        # 2 m Es never comes without strong 6 m / 4 m Es under it; 2 m tropo ducts can run 1500 km
        low = [midpoint(*o[0], *o[1]) for o in out if o[4] in ("6 m", "4 m")]
        return [o for o in out if o[4] != "2 m" or any(dist_bearing(*midpoint(*o[0], *o[1]), *m)[0] <= 500 for m in low)]

    def _closest_km(self, a, b):
        """Closest approach (km) of the great-circle path a-b to the receiver."""
        R = 6371.0
        d13, b13 = dist_bearing(a[0], a[1], self.lat, self.lon)
        d12, b12 = dist_bearing(a[0], a[1], b[0], b[1])
        if math.cos(math.radians(b13 - b12)) < 0:              # behind the start
            return d13
        xt = math.asin(math.sin(d13 / R) * math.sin(math.radians(b13 - b12))) * R
        along = math.acos(max(-1.0, min(1.0, math.cos(d13 / R) / max(math.cos(xt / R), 1e-9)))) * R
        return abs(xt) if along <= d12 else dist_bearing(b[0], b[1], self.lat, self.lon)[0]

    def _tropo_blips(self, paths):
        out = []
        for a, b, km in paths:
            pa, pb = grid_to_latlon(a), grid_to_latlon(b)
            if not pa or not pb:
                continue
            near = self._closest_km(pa, pb)
            if km >= self.TROPO_MIN_KM and near <= self.TROPO_NEAR_KM:
                for end_ in (pa, pb):                          # DX comes from both ends of a duct
                    d, brg = dist_bearing(self.lat, self.lon, *end_)
                    if d >= 150:
                        out.append({"brg": round(brg), "km": round(d), "reach": round(d), "path_km": round(km),
                                    "near_km": round(near), "label": f"{a}\u2013{b}", "kind": "enhanced"})
                continue
            if km >= self.TROPO_LOCAL_MIN_KM:                  # a path from this area: toward its far end
                da, db_ = (dist_bearing(self.lat, self.lon, *e)[0] for e in (pa, pb))
                if min(da, db_) <= self.proven_km:
                    far = pb if da <= db_ else pa
                    d, brg = dist_bearing(self.lat, self.lon, *far)
                    if d >= 50:
                        out.append({"brg": round(brg), "km": round(d), "reach": round(d), "path_km": round(km),
                                    "near_km": round(near), "label": f"{a}\u2013{b}", "kind": "local"})
        out.sort(key=lambda x: -x["path_km"])
        return out[:40]

    def snapshot(self):
        for c in self.es:
            c.pop("_mid", None)
        return {"tropo": self.tropo, "es": self.es, "es_proven": self.es_proven, "es_potential": self.es_potential,
                "na_muf": self.na_muf, "es_state": self.es_state(),
                "updated": max(self.t_tropo, self.t_es, self.t_spots) or None,
                "range_km": self.ES_RANGE_KM, "proven_mi": round(self.proven_km / 1.609344), "errors": self.err,
                "next": {"tropo": self.t_tropo + self.TROPO_EVERY, "es": self.t_es + self.ES_EVERY}}

    def es_state(self):
        """'proven' (FM Es logged with an end near here) > 'potential' (an Es path with an end near here)
        > 'possible' (an FM-capable cloud in reach) > 'below' (Es in reach, below FM) > 'dead'"""
        if self.es_proven:
            return "proven"
        if self.es_potential:
            return "potential"
        if any(c["muf"] >= 88 for c in self.es):
            return "possible"
        return "below" if self.es else "dead"

    def state(self):
        """What to keep across restarts, so a restart doesn't re-query (PSKReporter rate-limits)."""
        return {"tropo": self.tropo, "t_tropo": self.t_tropo, "fm_logs": self.fm_logs, "t_es": self.t_es,
                "spot_paths": self.spot_paths, "t_spots": self.t_spots}

    def restore(self, st):
        now = time.time()
        for t_key, fields in (("t_tropo", ("tropo",)), ("t_es", ("fm_logs",)), ("t_spots", ("spot_paths",))):
            t = float(st.get(t_key) or 0)
            if 0 < now - t < 1800:                    # recent enough to show; poll again when due
                for k in fields:
                    if k in st:
                        setattr(self, k, st[k] if st[k] is not None else getattr(self, k))
                setattr(self, t_key, t)
        self._es_summary(now)
