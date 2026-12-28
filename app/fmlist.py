"""Automated reception-report submission straight to fmlist.org, via its own login -- not
fmdx.org's server map, which turned out to need an approval step this project doesn't have.

fi_inslog.php is FMLIST's "special log" form: tropo, sporadic E, meteor scatter and the like, not
ordinary nearby reception ("All regular reception should be inserted into the bandscan", per the
page itself). So this only fires past a real distance threshold, classified Tropo vs Es by
distance alone (the operator's own local calibration: short of that, it's essentially always
tropo; past it, Es), since FMLIST requires one or the other to be picked before it'll submit at
all, and guessing wrong would be exactly the kind of bad data this project tries hard to avoid.

The submission itself mirrors a human filling in the form and clicking Submit: GET the page
prefilled for a given station (its hidden fields -- locationid, txloc, lfd, ... -- encode FMLIST's
own server-side identity for it and must be echoed back unchanged), override only the fields that
represent this actual catch (propagation type, distance, bearing, date/time, RDS PI/PS), and POST
the complete field set back. There is no API here, just the same form a browser would submit.
"""
import asyncio
import logging
import time
from datetime import datetime, timezone
from html.parser import HTMLParser

import aiohttp

log = logging.getLogger("fmlist")

LOGIN_URL = "https://www.fmlist.org/ul_connpost.php?goto=null"
INSLOG_URL = "https://www.fmlist.org/fi_inslog.php"
SUBMIT_URL = "https://www.fmlist.org/fi_inslog.php?country="
UA = "Mozilla/5.0 (fmdx-sdr automated reception log)"
TIMEOUT = aiohttp.ClientTimeout(total=20)


class _FormFields(HTMLParser):
    """Every <input>/<textarea> name/value inside fi_inslog.php's <form name="logform">, the way a
    browser would serialize it: an unchecked radio/checkbox simply contributes nothing."""

    def __init__(self):
        super().__init__()
        self.in_form = False
        self.fields = {}
        self._textarea = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form" and a.get("name") == "logform":
            self.in_form = True
        elif self.in_form and tag == "input" and a.get("name"):
            itype = (a.get("type") or "text").lower()
            if itype in ("radio", "checkbox") and "checked" not in a:
                return
            self.fields[a["name"]] = a.get("value", "")
        elif self.in_form and tag == "textarea" and a.get("name"):
            self._textarea = a["name"]
            self.fields[self._textarea] = ""

    def handle_endtag(self, tag):
        if tag == "form":
            self.in_form = False
        elif tag == "textarea":
            self._textarea = None

    def handle_data(self, data):
        if self._textarea:
            self.fields[self._textarea] += data


class FMListClient:
    def __init__(self, cfg, min_distance_mi, tropo_max_mi):
        self.enabled = bool(cfg.get("enabled"))
        self.email = (cfg.get("email") or "").strip()
        self.password = cfg.get("password") or ""
        self.om_id = (cfg.get("om_id") or "").strip()
        self.min_distance_km = float(min_distance_mi or 0) * 1.609344
        self.tropo_max_km = float(tropo_max_mi or 600) * 1.609344
        self.relog_s = float(cfg.get("relog_hours", 24)) * 3600
        self._session = None
        self._logged_in = False
        self._lock = asyncio.Lock()

    @property
    def active(self):
        return self.enabled and bool(self.email) and bool(self.password) and bool(self.om_id)

    def classify(self, dist_km):
        return "Tropo" if dist_km <= self.tropo_max_km else "Es"

    def eligible(self, dist_km, fmlist_id, logged_at):
        if not self.active or not fmlist_id:
            return False
        if dist_km is None or dist_km < self.min_distance_km:
            return False
        if logged_at and time.time() - logged_at < self.relog_s:
            return False
        return True

    def _get_session(self):
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(), timeout=TIMEOUT)
        return self._session

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()

    async def _login(self):
        s = self._get_session()
        async with s.post(LOGIN_URL, data={"lgn": self.email, "pwd": self.password,
                                            "set_cookie": "on", "sprache": "en"},
                           headers={"User-Agent": UA}, allow_redirects=False) as r:
            ok = r.status in (302, 303) and "ul_frameset" in (r.headers.get("Location") or "")
        self._logged_in = ok
        log.info("Logged into FMLIST.") if ok else log.warning("FMLIST login failed (check email/password).")
        return ok

    async def _get_form(self, params):
        s = self._get_session()
        async with s.get(INSLOG_URL, params=params, headers={"User-Agent": UA}) as r:
            return r.status, await r.text()

    async def submit(self, *, fmlist_id, dist_km, bearing, pi, ps):
        async with self._lock:
            qrb, qtf = round(dist_km), round(bearing or 0)
            params = {"lfd": fmlist_id, "qrb": qrb, "qtf": qtf, "omid": self.om_id}
            try:
                if not self._logged_in and not await self._login():
                    return False
                status, html = await self._get_form(params)
                if status == 403:                              # session expired
                    if not await self._login():
                        return False
                    status, html = await self._get_form(params)
            except Exception as e:
                log.warning("FMLIST: couldn't reach the log form: %s", e)
                return False
            if status != 200 or '<form name="logform"' not in html:
                log.warning("FMLIST: log form unavailable for station %s (HTTP %s)", fmlist_id, status)
                return False
            parser = _FormFields()
            parser.feed(html)
            fields = parser.fields
            if "lfd" not in fields:
                log.warning("FMLIST: unexpected log form for station %s", fmlist_id)
                return False
            now = datetime.now(timezone.utc)
            fields["propa"] = self.classify(dist_km)
            fields["QRB"], fields["QTF"] = str(qrb), str(qtf)
            fields["datum"] = now.strftime("%d.%m.%Y")
            fields["utcvon"] = now.strftime("%H%M")
            fields["bemerkungen"] = "Auto-logged by fmdx-sdr"
            if pi:
                fields["rds"] = "X"
                fields["piidlog"] = pi
            if ps:
                fields["rdsidlog"] = ps.strip()
            try:
                s = self._get_session()
                async with s.post(SUBMIT_URL, data=fields, headers={"User-Agent": UA}) as r:
                    status, result = r.status, await r.text()
            except Exception as e:
                log.warning("FMLIST submit failed: %s", e)
                return False
            # fi_inslog.php's own success response shape is unverified (first real submission should
            # be checked by hand against the FMLIST account) -- a non-200 or an explicit error is the
            # one thing treated as a hard failure here.
            ok = status == 200 and "error" not in result[:800].lower()
            if ok:
                log.info("FMLIST: logged station %s as %s, %d km, bearing %d.", fmlist_id,
                         fields["propa"], qrb, qtf)
            else:
                log.warning("FMLIST submit may have failed (HTTP %s): %s", status, result[:300])
            return ok
