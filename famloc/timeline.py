"""Narrated timeline for one device (or one person): stops with place names, and the travel between
them with mode, roads and distances.

Everything is computed from the raw fixes in `points`, which are never changed. Each result is
stored in `timeline_runs` together with the settings, the inputs it saw and the versions of the map
data it used, and each map-matcher reply is stored in `timeline_matches` (keyed by its request), so
a day can be re-processed later with other settings, compared with an older run, or told to ignore
the matched roads where the matcher got it wrong (`timeline_overrides`).

Map data is all local:
  * roads: a Valhalla server (map matching with its Meili HMM matcher), `valhalla_url`
  * places, addresses, railways and stations: SQLite files made by tools/osm_extract.py in data/osm/
No device position is ever sent to an outside service.

Every stop, label, mode and road list carries a confidence (high / medium / low) and the reasons
for it. Low-confidence items are kept and flagged, never dropped and never presented as certain.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import statistics
import threading
import time
import zlib
from datetime import datetime

import requests

from . import __version__, db
from .alerts import haversine_m
from .config import DATA_DIR

ALGO_VERSION = "23"   # bump when output changes, so stored runs are recomputed
OSM_DIR = DATA_DIR / "osm"
KMH = 3.6
MI = 1609.344

DEFAULTS: dict = {
    # cleaning
    "max_acc_m": 1000.0,          # fixes worse than this are not used at all
    "rough_acc_m": 50.0,          # worse than this = rough: used, but never on its own
    "spike_kmh": 250.0,           # an out-and-back jump this fast is dropped as a spike
    # stops
    "min_stop_seconds": 120,      # a stop this short still counts if the fixes say so
    "stop_radius_base_m": 35.0,   # fixes within base + factor x accuracy of the centre = same stop
    "stop_radius_acc_factor": 1.0,
    "stop_radius_max_m": 200.0,
    "merge_stop_m": 80.0,         # stops this close, split by GPS jitter, are one stop (150 m joined
                                  # two shops in one plaza); same saved place / same business joins later
    "potter_m": 80.0,             # slow fixes this close before/after a stop belong to it (walk to the car)
    "merge_stop_gap_s": 600,
    "hidden_stop_min_s": 240,     # unexplained time between two moving fixes = possible stop
    # moves
    "gap_s": 1800,                # no fix for this long = we don't know what happened
    "walk_max_kmh": 7.0,
    "car_min_kmh": 25.0,
    "freeway_kmh": 90.0,
    "min_walk_run_s": 180,        # a walk shorter than this between drives is traffic, not a walk
    # map matching (Valhalla Meili)
    "match": True,
    "car_search_radius_m": 35.0, "car_gps_accuracy_m": 10.0, "car_breakage_m": 10000.0,
    # a drive whose match has a "no road route" gap is matched again with this radius: 35 m left a
    # fix at a junction just short of the road being turned from (Aliso Creek Rd at Argonaut) and the
    # matcher took a parallel road and a car park. Not the default: 50 m everywhere moved good routes
    # onto side roads and turned a short train ride into a drive
    "car_retry_radius_m": 50.0,
    "walk_search_radius_m": 60.0, "walk_gps_accuracy_m": 25.0, "walk_breakage_m": 2000.0,
    "walk_max_acc_for_roads_m": 30.0,
    "road_min_m": 200.0,          # road pieces shorter than this fold into their neighbours
    # trains
    "rail_near_m": 30.0, "rail_frac": 0.75, "station_near_m": 250.0,
    "rail_fit_max_acc_m": 150.0,
    "train_stop_max_s": 480,      # a stop at a station this short between two rides on one line = the train's stop  # fixes rougher than this don't pull the train route about
    # labels
    "poi_search_m": 150.0, "addr_search_m": 60.0,
    # other
    "fuse": False,                # person: fill the phone's gaps with their other devices' fixes
}

# US route signage: odd numbers run N/S, even E/W, apart from these.
SIGN_AXIS_EXCEPTIONS = {"CA-91": "EW", "CA-1": "NS", "I-8": "EW"}
_REF = re.compile(r"^(I|US|CA|SR|State Route|Interstate)[ -]?(\d+)([A-Z]?)(?: (Toll|Business|Bypass|Express))?"
                  r"(?: (North|South|East|West|N|S|E|W))?$", re.I)
ABBR = [(r"\bNorth\b", "N"), (r"\bSouth\b", "S"), (r"\bEast\b", "E"), (r"\bWest\b", "W"),
        (r"\bStreet$", "St"), (r"\bRoad$", "Rd"), (r"\bAvenue$", "Ave"), (r"\bDrive$", "Dr"),
        (r"\bBoulevard$", "Blvd"), (r"\bParkway$", "Pkwy"), (r"\bLane$", "Ln"), (r"\bCourt$", "Ct"),
        (r"\bPlace$", "Pl"), (r"\bHighway$", "Hwy"), (r"\bFreeway$", "Fwy"), (r"\bCircle$", "Cir"),
        (r"\bTerrace$", "Ter"), (r"\bExpressway$", "Expy")]
_KEY_STRIP = re.compile(r"^(N|S|E|W|NE|NW|SE|SW) |\s+(St|Rd|Ave|Dr|Blvd|Pkwy|Ln|Ct|Pl|Hwy|Way|Cir|Ter|Expy|Fwy)$")


# ----------------------------------------------------------------------------- storage

TABLES = """
CREATE TABLE IF NOT EXISTS timeline_runs (
    id        INTEGER PRIMARY KEY,
    created   REAL NOT NULL,
    device_id TEXT NOT NULL,
    t0        REAL NOT NULL,
    t1        REAL NOT NULL,
    params    TEXT NOT NULL,      -- json: every setting the run used (defaults filled in)
    params_hash TEXT NOT NULL,
    inputs    TEXT NOT NULL,      -- json: what it saw (point count, newest point id, fused devices, overrides)
    versions  TEXT NOT NULL,      -- json: code, algorithm, OSM extract and Valhalla tiles
    summary   TEXT,
    live      INTEGER NOT NULL DEFAULT 0,  -- window ran up to "now": replaced by the next live run
    result    BLOB NOT NULL       -- zlib(json) of the whole timeline
);
CREATE TABLE IF NOT EXISTS timeline_run_matches (  -- which matcher replies a run used
    run_id    INTEGER NOT NULL,
    req_hash  TEXT NOT NULL,
    PRIMARY KEY (run_id, req_hash)
);
CREATE INDEX IF NOT EXISTS timeline_runs_key ON timeline_runs(device_id, params_hash, t0, t1);
CREATE INDEX IF NOT EXISTS timeline_runs_created ON timeline_runs(created);
CREATE TABLE IF NOT EXISTS timeline_matches (   -- every matcher reply, raw, by request
    req_hash  TEXT PRIMARY KEY,
    created   REAL NOT NULL,      -- last used
    engine    TEXT NOT NULL,
    versions  TEXT,
    request   BLOB NOT NULL,      -- zlib(json)
    response  BLOB,               -- zlib(json); NULL on error
    error     TEXT
);
CREATE TABLE IF NOT EXISTS timeline_overrides ( -- human corrections, honoured by every later run
    id        INTEGER PRIMARY KEY,
    device_id TEXT NOT NULL,
    start     REAL NOT NULL,
    end       REAL NOT NULL,
    action    TEXT NOT NULL,      -- no_match | mode | not_stop | label
    value     TEXT,
    note      TEXT,
    created   REAL NOT NULL
);
"""
OVERRIDE_ACTIONS = {"no_match", "mode", "not_stop", "label"}
KEEP_RUNS_DAYS = 180


def init() -> None:
    db.conn().executescript(TABLES)


def _z(obj) -> bytes:
    return zlib.compress(json.dumps(obj, separators=(",", ":"), default=str).encode(), 6)


def _unz(b):
    return json.loads(zlib.decompress(b)) if b else None


def _hash(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:20]


# ----------------------------------------------------------------------------- local OSM data

_osm_local = threading.local()


def _osm() -> list[sqlite3.Connection]:
    files = sorted(OSM_DIR.glob("*.sqlite")) if OSM_DIR.exists() else []
    key = tuple((str(f), f.stat().st_mtime) for f in files)
    cache = getattr(_osm_local, "cache", None)
    if cache is None or cache[0] != key:
        conns = []
        for f in files:
            c = sqlite3.connect(f"file:{f}?mode=ro", uri=True, check_same_thread=False)
            c.row_factory = sqlite3.Row
            conns.append(c)
        _osm_local.cache = cache = (key, conns)
    return cache[1]


def osm_versions() -> list[dict]:
    out = []
    for c in _osm():
        try:
            out.append({r["k"]: r["v"] for r in c.execute("SELECT k,v FROM meta")})
        except sqlite3.Error:
            pass
    return out


def _bbox(lat, lon, m):
    dlat = m / 111_320
    dlon = m / (111_320 * max(0.1, math.cos(math.radians(lat))))
    return lat - dlat, lat + dlat, lon - dlon, lon + dlon


def _near(table: str, lat: float, lon: float, m: float) -> list[dict]:
    la0, la1, lo0, lo1 = _bbox(lat, lon, m)
    out = []
    for c in _osm():
        try:
            rows = c.execute(f"SELECT t.* FROM {table} t JOIN {table}_idx i ON t.id=i.id "
                             "WHERE i.lat1>=? AND i.lat0<=? AND i.lon1>=? AND i.lon0<=?",
                             (la0, la1, lo0, lo1)).fetchall()
        except sqlite3.Error:
            continue
        out += [dict(r) for r in rows]
    return out


def _seg_dist_m(lat, lon, a_lat, a_lon, b_lat, b_lon) -> float:
    """Distance from a point to a short segment (local flat projection)."""
    k = math.cos(math.radians(lat)) * 111_320
    px, py = (lon - a_lon) * k, (lat - a_lat) * 111_320
    bx, by = (b_lon - a_lon) * k, (b_lat - a_lat) * 111_320
    L = bx * bx + by * by
    t = 0.0 if L == 0 else max(0.0, min(1.0, (px * bx + py * by) / L))
    return math.hypot(px - t * bx, py - t * by)


def nearest_rail(lat, lon, m) -> dict | None:
    best = None
    for r in _near("rail", lat, lon, m):
        d = _seg_dist_m(lat, lon, r["lat1"], r["lon1"], r["lat2"], r["lon2"])
        if d <= m and (best is None or d < best["d"]):
            best = {**r, "d": d}
    return best


def osm_has_rail_data(lat, lon) -> bool:
    """Whether an OSM extract with railways covers this spot (so 'no rail nearby' means something).
    Place-only sources (Overture) don't count: they know nothing about railways."""
    return bool(_near("rail", lat, lon, 3000) or _near("station", lat, lon, 8000))


# ----------------------------------------------------------------------------- Valhalla

class Matcher:
    def __init__(self, url: str):
        self.url = (url or "").rstrip("/")
        self._status: tuple[float, dict | None] = (0.0, None)

    def status(self) -> dict | None:
        if not self.url:
            return None
        ts, st = self._status
        if time.time() - ts < 300:
            return st
        try:
            r = requests.get(self.url + "/status", timeout=5)
            st = r.json() if r.ok else None
        except (requests.RequestException, ValueError):
            st = None
        self._status = (time.time(), st)
        return st

    def version(self) -> dict | None:
        st = self.status()
        if not st:
            return None
        return {"valhalla": st.get("version"), "tiles": st.get("tileset_last_modified")}

    def call(self, path: str, body: dict) -> tuple[dict | None, str | None, str]:
        """POST with the reply stored raw. Returns (response, error, req_hash). Same request ->
        stored reply, so re-processing does not ask the matcher again."""
        ver = self.version()
        h = _hash({"path": path, "body": body, "ver": ver})
        hit = db.q1("SELECT response, error FROM timeline_matches WHERE req_hash=?", (h,))
        if hit:  # "created" doubles as last used, so replies still in use are not pruned
            db.x("UPDATE timeline_matches SET created=? WHERE req_hash=?", (time.time(), h))
            return _unz(hit["response"]), hit["error"], h
        if not self.url or ver is None:
            return None, "map matcher not available", h
        try:
            r = requests.post(self.url + path, json=body, timeout=60)
            data = r.json()
            err = None if r.ok else f"{data.get('error_code')}: {data.get('error')}"
            resp = data if r.ok else None
        except (requests.RequestException, ValueError) as e:
            return None, f"matcher unreachable: {e}", h   # not stored: try again next time
        db.x("INSERT OR REPLACE INTO timeline_matches(req_hash,created,engine,versions,request,response,error) "
             "VALUES(?,?,?,?,?,?,?)", (h, time.time(), "valhalla" + path, json.dumps(ver), _z(body),
                                       _z(resp) if resp else None, err))
        return resp, err, h


def decode_polyline6(s: str) -> list[tuple[float, float]]:
    out, idx, lat, lon = [], 0, 0, 0
    while idx < len(s):
        for which in (0, 1):
            shift = res = 0
            while True:
                b = ord(s[idx]) - 63
                idx += 1
                res |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            d = ~(res >> 1) if res & 1 else res >> 1
            if which == 0:
                lat += d
            else:
                lon += d
        out.append((lat / 1e6, lon / 1e6))
    return out


# ----------------------------------------------------------------------------- helpers

# Times are told in the time zone of where the person was (a Tokyo evening is not a Pacific
# morning). Set per build from the fixes; timezonefinder is optional (server's zone without it).
_tz_local = threading.local()
_tf = None


def _zone_at(lat: float, lon: float):
    global _tf
    try:
        from zoneinfo import ZoneInfo
        if _tf is None:
            from timezonefinder import TimezoneFinder
            _tf = TimezoneFinder()
        name = _tf.timezone_at(lat=lat, lng=lon)
        return ZoneInfo(name) if name else None
    except Exception:  # noqa: BLE001 - no package / unknown zone: fall back to the server's zone
        return None


def _dt(ts: float) -> datetime:
    tz = getattr(_tz_local, "tz", None)
    return datetime.fromtimestamp(ts, tz) if tz else datetime.fromtimestamp(ts).astimezone()


def _fmt_t(ts: float) -> str:
    return _dt(ts).strftime("%H:%M")


def _iso(ts: float) -> str:
    return _dt(ts).isoformat(timespec="seconds")


def _dur(s: float) -> str:
    m = int(round(s / 60))
    return f"{m} min" if m < 60 else f"{m // 60} h {m % 60:02d} min"


def _mi(m: float) -> str:
    v = m / MI
    return f"{v:.1f} mi" if v >= 0.1 else f"{m:.0f} m"


def _conf(score: float) -> str:
    return "high" if score >= 0.75 else "medium" if score >= 0.45 else "low"


def _acc(p) -> float:
    return p["acc"] if p.get("acc") is not None else 50.0


def _d(a, b) -> float:
    return haversine_m(a["lat"], a["lon"], b["lat"], b["lon"])


def _wcentroid(pts) -> tuple[float, float]:
    ws = [1.0 / max(_acc(p), 5.0) ** 2 for p in pts]
    s = sum(ws)
    return (sum(p["lat"] * w for p, w in zip(pts, ws)) / s, sum(p["lon"] * w for p, w in zip(pts, ws)) / s)


def _overrides(device_id: str, t0: float, t1: float) -> list[dict]:
    return db.q("SELECT * FROM timeline_overrides WHERE device_id=? AND end>=? AND start<=? ORDER BY start",
                (device_id, t0, t1))


def _ov(ovs, action, a, b):
    for o in ovs:
        if o["action"] == action and o["start"] <= b and o["end"] >= a:
            return o
    return None


# ----------------------------------------------------------------------------- input

def resolve(device: str = "", person: str = "", allowed: list[str] | None = None,
            t0: float = 0, t1: float = 0) -> tuple[str, str | None, list[str]]:
    """-> (primary device id, owner, the owner's other devices). A person resolves to the phone
    with the most fixes in the window (any device if they have no phone)."""
    if device:
        d = db.q1("SELECT id, owner FROM devices WHERE id=?", (device,))
        if not d or (allowed is not None and device not in allowed):
            raise LookupError(f"no such device: {device}")
        owner = d["owner"]
        others = [r["id"] for r in db.q("SELECT id FROM devices WHERE owner=? AND id!=?", (owner, device))] if owner else []
        return device, owner, [o for o in others if allowed is None or o in allowed]
    if not person:
        raise LookupError("give a device or a person")
    names = db.get_setting("person_names", {}) or {}
    want = person.strip().lower()
    owners = {r["owner"] for r in db.q("SELECT DISTINCT owner FROM devices WHERE owner IS NOT NULL")}
    owner = next((o for o in owners if o.lower() == want or (names.get(o) or "").lower() == want), None)
    if owner is None:
        owner = next((o for o in owners if o.lower().split()[0] == want.split()[0]), None)
    if owner is None:
        raise LookupError(f"no such person: {person}")
    devs = db.q("SELECT d.id, d.device_class, (SELECT COUNT(*) FROM points p WHERE p.device_id=d.id "
                "AND p.ts BETWEEN ? AND ?) n FROM devices d WHERE d.owner=? AND d.hidden=0", (t0, t1, owner))
    devs = [d for d in devs if allowed is None or d["id"] in allowed]
    if not devs:
        raise LookupError(f"no devices for {person}")
    devs.sort(key=lambda d: ((d["device_class"] or "") == "iPhone", d["n"]), reverse=True)
    if devs[0]["n"] == 0:
        devs.sort(key=lambda d: d["n"], reverse=True)
    return devs[0]["id"], owner, [d["id"] for d in devs[1:]]


def load_points(device_id: str, t0: float, t1: float) -> list[dict]:
    return db.q("SELECT id, device_id AS dev, ts, lat, lon, acc, kind FROM points "
                "WHERE device_id=? AND ts BETWEEN ? AND ? AND kind IS NOT 'photo' ORDER BY ts",
                (device_id, t0, t1))


def clean(pts: list[dict], P: dict) -> tuple[list[dict], dict]:
    """Drop repeats (Find My reports one fix twice a few seconds apart), useless fixes and
    out-and-back spikes. Returns kept points and what was dropped, by reason."""
    dropped = {"repeat": 0, "too_rough": 0, "spike": 0}
    out: list[dict] = []
    for p in pts:
        if _acc(p) > P["max_acc_m"]:
            dropped["too_rough"] += 1
            continue
        if out:
            q = out[-1]
            if p["ts"] - q["ts"] < 15 and abs(p["lat"] - q["lat"]) < 1e-6 and abs(p["lon"] - q["lon"]) < 1e-6:
                dropped["repeat"] += 1
                continue
        p = dict(p)
        p["rough"] = _acc(p) > P["rough_acc_m"]
        out.append(p)
    keep = [True] * len(out)
    for i in range(1, len(out) - 1):
        a, p, b = out[i - 1], out[i], out[i + 1]
        dt1, dt2 = max(1.0, p["ts"] - a["ts"]), max(1.0, b["ts"] - p["ts"])
        d1, d2, d0 = _d(a, p), _d(p, b), _d(a, b)
        v1, v2 = d1 / dt1 * KMH, d2 / dt2 * KMH
        detour = d1 + d2 - d0
        if detour > max(500.0, 2 * _acc(p)) and min(v1, v2) > P["spike_kmh"] * (0.5 if p["rough"] else 1):
            keep[i] = False
            dropped["spike"] += 1
    return [p for p, k in zip(out, keep) if k], dropped


def fuse(primary: list[dict], others: list[list[dict]], P: dict) -> tuple[list[dict], int]:
    """Fill the primary's gaps (>3 min) with fixes from the person's other devices, but only fixes
    that fit the primary's own track (plausible speed both ways and no big detour)."""
    if not primary:
        return primary, 0
    extra = sorted((p for o in others for p in o), key=lambda p: p["ts"])
    ts = [p["ts"] for p in primary]
    import bisect
    add = []
    for p in extra:
        i = bisect.bisect_left(ts, p["ts"])
        if i == 0 or i >= len(primary):
            continue
        a, b = primary[i - 1], primary[i]
        if b["ts"] - a["ts"] < 180 or p["rough"]:
            continue
        v1 = _d(a, p) / max(1, p["ts"] - a["ts"]) * KMH
        v2 = _d(p, b) / max(1, b["ts"] - p["ts"]) * KMH
        if v1 < 160 and v2 < 160 and _d(a, p) + _d(p, b) - _d(a, b) < 1000:
            add.append({**p, "fused": True})
    return sorted(primary + add, key=lambda p: p["ts"]), len(add)


# ----------------------------------------------------------------------------- stops

def _radius(P, acc) -> float:
    return min(P["stop_radius_max_m"], P["stop_radius_base_m"] + P["stop_radius_acc_factor"] * acc)


def detect_stops(pts: list[dict], P: dict, ovs: list[dict] | None = None) -> list[dict]:
    """A stop = fixes that stay within an accuracy-scaled radius of their centre, for at least
    min_stop_seconds, however short. One stray fix that comes straight back does not end it."""
    stops: list[dict] = []
    n, i = len(pts), 0
    while i < n:
        if pts[i]["rough"]:
            i += 1
            continue
        members, outliers = [i], []
        clat, clon = pts[i]["lat"], pts[i]["lon"]
        j = i + 1
        while j < n:
            p = pts[j]
            c = {"lat": clat, "lon": clon}
            acc_c = statistics.median(_acc(pts[k]) for k in members)
            R = _radius(P, max(acc_c, min(_acc(p), P["rough_acc_m"])))
            d = _d(c, p)
            if d <= R or (p["rough"] and d <= R + _acc(p)):
                if not p["rough"]:
                    members.append(j)
                    clat, clon = _wcentroid([pts[k] for k in members])
                else:
                    outliers.append(j)
                j += 1
                continue
            # one stray fix, and the next one is back: jitter, not leaving
            if j + 1 < n and _d(c, pts[j + 1]) <= R and pts[j + 1]["ts"] - pts[members[-1]]["ts"] < 600:
                outliers.append(j)
                j += 1
                continue
            break
        # pottering about: slow fixes close by, just before or after (walking from the car, round a
        # shop, back to the car) belong to the stop
        c = {"lat": clat, "lon": clon}

        def slow_near(k, nb):
            p, q = pts[k], pts[nb]
            v = _d(p, q) / max(1.0, abs(p["ts"] - q["ts"])) * KMH
            return (not p["rough"] and _d(c, p) <= P["potter_m"] and v <= P["walk_max_kmh"]
                    and abs(p["ts"] - q["ts"]) <= P["merge_stop_gap_s"])
        k = members[-1] + 1
        while k < n and slow_near(k, k - 1):
            members.append(k)
            k += 1
        k = members[0] - 1
        lo = stops[-1]["_last_idx"] if stops else -1
        while k > lo and slow_near(k, k + 1):
            members.insert(0, k)
            k -= 1
        first, last = pts[members[0]], pts[members[-1]]
        if len(members) >= 2 and last["ts"] - first["ts"] >= P["min_stop_seconds"]:
            stops.append(_mk_stop([pts[k] for k in members], len(outliers)))
            stops[-1]["_last_idx"] = members[-1]
            i = members[-1] + 1
        else:
            i += 1
    # merge stops at the same place split by GPS jitter or a short wander (walk to the car...)
    merged: list[dict] = []
    for s in stops:
        if merged:
            m = merged[-1]
            gap = s["start"] - m["end"]
            if (gap <= P["merge_stop_gap_s"] and
                    haversine_m(m["lat"], m["lon"], s["lat"], s["lon"]) <= P["merge_stop_m"]):
                merged[-1] = _mk_stop(m["_pts"] + s["_pts"], m["outliers"] + s["outliers"], merged_from=
                                      m.get("merged_from", 1) + 1)
                continue
        merged.append(s)
    for s in merged:
        s.pop("_last_idx", None)
    if ovs:
        merged = [s for s in merged if not _ov(ovs, "not_stop", s["start"], s["end"])]
    return merged


def _mk_stop(pts: list[dict], outliers: int, merged_from: int = 1) -> dict:
    lat, lon = _wcentroid(pts)
    c = {"lat": lat, "lon": lon}
    spread = max(_d(c, p) for p in pts)
    kinds: dict[str, int] = {}
    for p in pts:
        k = (p.get("kind") or "?").split("-")[0]
        kinds[k] = kinds.get(k, 0) + 1
    return {"type": "stop", "start": pts[0]["ts"], "end": pts[-1]["ts"], "lat": lat, "lon": lon,
            "spread_m": round(spread), "acc_m": round(statistics.median(_acc(p) for p in pts), 1),
            "points": len(pts), "outliers": outliers, "sources": kinds, "merged_from": merged_from,
            "_pts": pts}


# ----------------------------------------------------------------------------- places

POI_PENALTY = {"shop": 0, "amenity": 0, "tourism": 5, "leisure": 10, "healthcare": 0, "office": 10,
               "craft": 10, "sport": 10, "historic": 20, "man_made": 30, "aeroway": 10, "building": 25}
POI_EXTRA_PENALTY = {"amenity=parking": 60, "leisure=park": 15, "amenity=place_of_worship": 5,
                     "landuse": 60, "shop=mall": 20, "amenity=university": 20, "amenity=school": 5}


def _fences(viewer_id: int | None) -> list[dict]:
    if viewer_id is None:
        return db.q("SELECT id,name,lat,lon,radius FROM geofences WHERE viewer_id IS NULL")
    return db.q("SELECT id,name,lat,lon,radius FROM geofences WHERE viewer_id=?", (viewer_id,))


def label_place(lat: float, lon: float, acc: float, fences: list[dict], P: dict,
                matcher: Matcher | None = None, stop_s: float = 0) -> dict:
    """Saved place first, then the most likely named business (OpenStreetMap and Overture Maps
    together, freshest and most confident first), then a street address. The answer says which
    method made it, which sources agree, and how sure it is."""
    inside = [(haversine_m(lat, lon, g["lat"], g["lon"]) / g["radius"], g) for g in fences]
    inside = [x for x in inside if x[0] <= 1.0]
    if inside:
        r, g = min(inside, key=lambda x: x[0])
        return {"name": g["name"], "method": "saved_place", "geofence_id": g["id"],
                "confidence": "high" if r <= 0.8 else "medium",
                "reasons": [f"inside saved place '{g['name']}' ({r * g['radius']:.0f} m from its centre, "
                            f"radius {g['radius']:.0f} m)"]}
    accept = max(40.0, 2 * acc + 15)
    cands = _place_candidates(lat, lon, P, stop_s)
    out_alts = [{k: v for k, v in c.items() if not k.startswith("_")} for c in cands[1:6]]
    if cands and cands[0]["_d_eff"] <= accept:
        best = cands[0]
        s = 0.9 if best["_d_eff"] <= max(15, acc) else 0.6
        reasons = [f"{best['name']} is {best['distance_m']} m away" +
                   (" (inside its outline)" if best["inside_area"] else "")]
        close = [c for c in cands[1:] if c["_score"] - best["_score"] < 15]
        # units of one building (same street, house numbers within 20): their map pins are only
        # approximate, so the nearest pin doesn't settle which unit it was
        for c in cands[1:]:
            if c not in close and _same_building(best.get("address"), c.get("address")) and c["_pen"] < 30:
                close.append(c)
        if close:
            s = min(s - 0.3, 0.4)    # several units fit: say "X or nearby Y", never a confident name
            reasons.append("almost as likely: " + ", ".join(f"{c['name']} ({c['distance_m']} m)" for c in close[:3]))
        elif len(cands) > 1 and cands[1]["_d_eff"] <= accept:
            s = min(s, 0.6)
            reasons.append(f"{cands[1]['name']} ({cands[1]['distance_m']} m) is also within the fix accuracy")
        reasons += best["_why"]
        if best.get("_stale"):
            s = min(s, 0.6)
        addr = best["address"] or _nearest_addr(lat, lon, P)
        res = {"name": best["name"], "category": best["category"], "address": addr, "method": "business",
               "sources": best["sources"], "confidence": _conf(s), "reasons": reasons, "alternatives": out_alts}
        if close:
            res["or_nearby"] = [c["name"] for c in close[:3]]
        return res
    addr = _nearest_addr(lat, lon, P)
    if addr:
        res = {"name": addr, "method": "address", "confidence": "medium",
               "reasons": ["no saved place or named business within the fix accuracy; nearest address"]}
        if cands:
            res["nearby"] = [{k: v for k, v in c.items() if not k.startswith("_")} for c in cands[:3]]
        return res
    street = _nearest_street(lat, lon, matcher) if matcher else None
    if street:
        return {"name": f"near {street}", "method": "street", "confidence": "low",
                "reasons": ["no saved place, business or address nearby; nearest named road"]}
    return {"name": f"{lat:.5f}, {lon:.5f}", "method": "coordinates", "confidence": "low",
            "reasons": ["no map data for this spot"]}


_NONWORD = re.compile(r"[^a-z0-9 ]")


def _norm_name(n: str) -> str:
    return _NONWORD.sub("", n.lower()).split(" ")[0] if n else ""


_ADDR = re.compile(r"^\s*(\d+)\s+(.+?)(?:,|$)")


def _same_building(a: str | None, b: str | None) -> bool:
    ma, mb = _ADDR.match(a or ""), _ADDR.match(b or "")
    if not ma or not mb:
        return False
    street = lambda m: _abbr(m.group(2).strip()).lower()
    return street(ma) == street(mb) and abs(int(ma.group(1)) - int(mb.group(1))) <= 20


def _overture_penalty(cat: str, stop_s: float) -> float:
    c = cat.split("=", 1)[-1]
    pen = 0.0
    for words, v in ((("parking",), 60), (("atm", "bitcoin"), 40), (("real_estate", "apartment", "residential",
                     "landmark", "structure", "building", "public_and_government", "bridge"), 30),
                     (("travel_service", "transportation"), 20), (("park",), 15)):
        if any(w in c for w in words):
            pen = max(pen, v)
    if stop_s >= 1200 and any(w in c for w in ("gas_station", "fuel", "atm", "convenience", "car_wash")):
        pen += 15   # nobody spends 20+ minutes at a petrol pump
    return pen


def _place_candidates(lat, lon, P, stop_s: float = 0) -> list[dict]:
    """Named places near a stop from every source in data/osm/, merged by name, best first.
    Score = distance beyond the place's outline + category penalties + a freshness penalty: Overture
    places carry a confidence (a closed or replaced business scores low), and an OSM-only name that
    Overture, the newer source, doesn't know here is treated as possibly out of date."""
    raw = _near("poi", lat, lon, P["poi_search_m"])
    have_overture = any(p.get("src") == "overture" for p in raw)
    merged: list[dict] = []
    by_name: dict[str, list[dict]] = {}     # normalised name -> merged entries (dense city: 1000+ places)
    for p in raw:
        d = haversine_m(lat, lon, p["lat"], p["lon"])
        d_eff = max(0.0, d - 0.8 * (p["size"] or 0))
        src = p.get("src") or "osm"
        if src == "overture":
            pen = _overture_penalty(p["cat"], stop_s)
        else:
            key = p["cat"].split("=")[0]
            pen = POI_PENALTY.get(key, 20) + POI_EXTRA_PENALTY.get(p["cat"], 0) + 0.03 * (p["size"] or 0)
            if stop_s >= 1200 and p["cat"] in ("amenity=fuel", "amenity=atm", "shop=convenience"):
                pen += 15
        c = {"name": p["name"], "category": p["cat"], "address": p["addr"], "distance_m": round(d),
             "inside_area": bool(p["size"]) and d_eff == 0, "sources": [src], "_d_eff": d_eff, "_pen": pen,
             "_conf": p.get("conf"), "_updated": p.get("updated"), "_lat": p["lat"], "_lon": p["lon"]}
        key = _norm_name(c["name"])
        twin = next((m for m in by_name.get(key, ()) if src not in m["sources"]
                     and haversine_m(m["_lat"], m["_lon"], c["_lat"], c["_lon"]) <= 80), None)
        if twin:   # same business in both sources: best geometry, Overture's confidence, both sources;
            # the higher category penalty (a bridge in either source is a bridge)
            twin["sources"].append(src)
            twin["_pen"] = max(twin["_pen"], c["_pen"])
            if c["_d_eff"] < twin["_d_eff"]:
                twin.update(distance_m=c["distance_m"], _d_eff=c["_d_eff"], inside_area=c["inside_area"])
            if src == "overture":
                twin.update(_conf=c["_conf"], _updated=c["_updated"], _pen=max(twin["_pen"], c["_pen"]))
                twin["address"] = twin["address"] or c["address"]
            continue
        merged.append(c)
        by_name.setdefault(key, []).append(c)
    for c in merged:
        why = []
        if c["_conf"] is not None:
            fresh = (1 - c["_conf"]) * 80     # 0.57 vs 0.99 is worth ~35 m: a strip-mall unit or two
            why.append(f"Overture confidence {c['_conf']:.2f}" + (f", updated {c['_updated']}" if c["_updated"] else ""))
            if c["_conf"] < 0.7:
                c["_stale"] = True
                why.append("low confidence in newer data: may have closed or changed")
        elif have_overture:
            fresh = 8                          # Overture doesn't list every shop: a light doubt only
            c["_stale"] = True
            why.append(f"only in OpenStreetMap{_osm_age('osm')}, not in the newer Overture data: may be out of date")
        else:
            fresh = 0
            why.append(f"from OpenStreetMap{_osm_age('osm')}: businesses change, so a name can be out of date")
        c["_score"] = c["_d_eff"] + c["_pen"] + fresh
        c["_why"] = why
    merged.sort(key=lambda c: c["_score"])
    return merged


def _osm_age(kind: str = "") -> str:
    ts = [v.get("osm_timestamp", "")[:10] for v in osm_versions() if v.get("osm_timestamp")
          and (not kind or (v.get("source") == "overture-places") == (kind == "overture"))]
    return f" as of {min(ts)}" if ts else ""


def _nearest_addr(lat, lon, P) -> str | None:
    best = None
    for a in _near("addr", lat, lon, P["addr_search_m"]):
        d = haversine_m(lat, lon, a["lat"], a["lon"])
        if best is None or d < best[0]:
            best = (d, a["addr"])
    return best[1] if best else None


def _nearest_street(lat, lon, matcher: Matcher) -> str | None:
    resp, err, _ = matcher.call("/locate", {"locations": [{"lat": lat, "lon": lon}], "verbose": True,
                                            "costing": "auto"})
    try:
        for e in resp[0]["edges"]:
            names = e.get("edge_info", {}).get("names") or []
            if names:
                return _pretty_ref(names[0])
    except (TypeError, KeyError, IndexError):
        pass
    return None


# ----------------------------------------------------------------------------- moves

def _legs(pts):
    return [(a, b, _d(a, b), max(1.0, b["ts"] - a["ts"])) for a, b in zip(pts, pts[1:])]


def split_modes(pts: list[dict], P: dict) -> list[dict]:
    """Cut a move into runs of one mode (walk / vehicle / slow / gap) from the leg speeds."""
    good = [p for p in pts if not p["rough"]] or pts
    legs = _legs(good)
    if not legs:
        return []
    cls = []
    raw_v = [d / dt * KMH for _, _, d, dt in legs]
    for k, (a, b, d, dt) in enumerate(legs):
        if dt > P["gap_s"]:
            # only rough fixes in between (cell towers on a fast train, a tunnel-ridden line): if they
            # cover the time without a real hole, they still say how fast it went
            rough = [p for p in pts if a["ts"] < p["ts"] < b["ts"]]
            chain = [a] + rough + [b]
            if rough and max(q["ts"] - p["ts"] for p, q in zip(chain, chain[1:])) <= P["gap_s"]:
                v = sum(_d(p, q) for p, q in zip(chain, chain[1:])) / dt * KMH
                v = min(v, d / dt * KMH * 1.5)          # rough fixes zigzag: don't let them inflate it
                raw_v[k] = d / dt * KMH
                cls.append("vehicle" if v >= P["car_min_kmh"] else "walk" if v <= P["walk_max_kmh"] else "slow")
                continue
            cls.append("gap")
            continue
        win = [raw_v[j] for j in range(max(0, k - 1), min(len(legs), k + 2)) if legs[j][3] <= P["gap_s"]]
        v = statistics.median(win)
        cls.append("vehicle" if v >= P["car_min_kmh"] else "walk" if v <= P["walk_max_kmh"] else "slow")
    runs: list[dict] = []
    for k, c in enumerate(cls):
        if runs and runs[-1]["cls"] == c:
            runs[-1]["legs"].append(k)
        else:
            runs.append({"cls": c, "legs": [k]})

    def dur(r):
        return legs[r["legs"][-1]][1]["ts"] - legs[r["legs"][0]][0]["ts"]

    # slow pieces next to driving are traffic; short walks between drives are traffic too
    changed = True
    while changed and len(runs) > 1:
        changed = False
        for idx, r in enumerate(runs):
            nb = [runs[j]["cls"] for j in (idx - 1, idx + 1) if 0 <= j < len(runs)]
            if r["cls"] == "slow" and "vehicle" in nb:
                r["cls"] = "vehicle"
                changed = True
            elif r["cls"] == "walk" and dur(r) < P["min_walk_run_s"] and nb and all(x == "vehicle" for x in nb):
                r["cls"] = "vehicle"
                changed = True
            elif (r["cls"] == "walk" and dur(r) < P["min_walk_run_s"] and len(nb) == 2
                  and "vehicle" in nb and set(nb) <= {"vehicle", "slow"}):
                # a short pause (a red light) between driving and slow driving (a school pickup loop):
                # traffic too, so the slow part then joins the drive instead of being left unmatched
                r["cls"] = "vehicle"
                changed = True
            elif r["cls"] == "slow" and "walk" in nb and dur(r) < P["min_walk_run_s"]:
                r["cls"] = "walk"
                changed = True
        joined: list[dict] = []
        for r in runs:
            if joined and joined[-1]["cls"] == r["cls"]:
                joined[-1]["legs"] += r["legs"]
            else:
                joined.append(r)
        runs = joined
    out = []
    for r in runs:
        a, b = legs[r["legs"][0]][0], legs[r["legs"][-1]][1]
        seg = [p for p in pts if a["ts"] <= p["ts"] <= b["ts"]]
        out.append({"cls": r["cls"], "pts": seg,
                    "speeds": [raw_v[k] for k in r["legs"] if legs[k][3] <= P["gap_s"]]})
    return out


def _pretty_ref(name: str) -> str:
    m = _REF.match(name.strip())
    if not m:
        return name
    pre = m.group(1).upper()
    pre = {"SR": "CA", "STATE ROUTE": "CA", "INTERSTATE": "I"}.get(pre, pre)
    d = (m.group(5) or "")[:1].upper()
    # "CA 73 Toll" -> "CA-73" (toll comes from the edge); "I 5 North" -> "I-5 N" (signed direction)
    return f"{pre}-{m.group(2)}{m.group(3)}" + (f" {d}" if d else "")


def _abbr(name: str) -> str:
    for rx, short in ABBR:
        name = re.sub(rx, short, name)
    return name


def _road_key(display: str) -> str:
    """S Fairview St, N Fairview St and Fairview Rd are one road for the list."""
    return _KEY_STRIP.sub("", _KEY_STRIP.sub("", display)).strip().lower()


def _cardinal(ref: str, lat0, lon0, lat1, lon1) -> str | None:
    m = re.match(r"^(I|US|CA)-(\d+)", ref)
    if not m:
        return None
    axis = SIGN_AXIS_EXCEPTIONS.get(f"{m.group(1)}-{m.group(2)}") or ("NS" if int(m.group(2)) % 2 else "EW")
    if axis == "NS":
        return "N" if lat1 > lat0 else "S"
    return "E" if lon1 > lon0 else "W"


def _road_name(e: dict) -> str | None:
    names = [n for n in (e.get("names") or []) if n]
    if not names:
        return None
    refs = [n for n in names if _REF.match(n.strip())]
    if e.get("road_class") in ("motorway", "trunk") and refs:
        return _pretty_ref(refs[0])
    return _abbr(_pretty_ref(names[0]))


UNNAMED_USE = {"parking_aisle": "car park", "driveway": "driveway", "ramp": "ramp", "turn_channel": "turn lane",
               "drive_through": "drive-through", "alley": "alley", "footway": "footpath", "sidewalk": "sidewalk",
               "path": "path", "pedestrian": "pedestrian way", "steps": "steps", "service_road": "service road",
               "cycleway": "cycle path", "track": "track"}


def collapse_roads(resp: dict, pts: list[dict], P: dict) -> dict:
    """Matched edges -> ordered list of named roads with distance on each, plus match quality."""
    edges = resp.get("edges") or []
    mps = resp.get("matched_points") or []
    shape = decode_polyline6(resp["shape"]) if resp.get("shape") else []
    if not edges:
        return {"roads": [], "distance_m": 0, "quality": {"matched_frac": 0}}
    used = [m for m in mps if m.get("type") != "unmatched" and m.get("edge_index") is not None
            and m["edge_index"] < len(edges)]
    if not used:
        return {"roads": [], "distance_m": 0, "quality": {"matched_frac": 0}}
    e0 = used[0]["edge_index"]
    e1 = used[-1]["edge_index"]
    lens = [e.get("length", 0) * 1000 for e in edges]
    # distance along the route, trimmed to where the first and last fixes matched
    eff = list(lens)
    if e0 == e1:
        eff[e0] = lens[e0] * max(0.0, used[-1].get("distance_along_edge", 1) - used[0].get("distance_along_edge", 0))
    else:
        eff[e0] = lens[e0] * (1 - used[0].get("distance_along_edge", 0))
        eff[e1] = lens[e1] * used[-1].get("distance_along_edge", 1)
    cum = [0.0]
    for L in lens:
        cum.append(cum[-1] + L)

    observed: dict[int, list[float]] = {}
    for m in used:
        if m.get("type") == "matched":
            observed.setdefault(m["edge_index"], []).append(m.get("distance_from_trace_point", 0))

    groups: list[dict] = []
    pending_link: list[int] = []
    gap_m = 0.0
    GAP = "(no road route found)"
    for k in range(e0, e1 + 1):
        e = edges[k]
        if k > e0 and shape and e.get("begin_shape_index") != edges[k - 1].get("end_shape_index"):
            i, j = edges[k - 1].get("end_shape_index", 0), e.get("begin_shape_index", 0)
            if 0 <= i < len(shape) and 0 <= j < len(shape):
                gm = haversine_m(*shape[i], *shape[j])
                groups.append({"road": GAP, "named": False, "key": None, "names": {}, "m": gm, "edges": [],
                               "class": None, "toll": False, "gap": True})
                gap_m += gm
        name = _road_name(e)
        label = name or UNNAMED_USE.get(e.get("use") or "", "unnamed road")
        key = _road_key(name) if name else None
        g = groups[-1] if groups else None
        if e.get("use") in ("ramp", "turn_channel") and not name:
            pending_link.append(k)          # a slip road belongs to the road it leads onto
            continue
        same = g and ((key and key == g["key"]) or (not name and not g["named"] and g["road"] == label))
        if not same:
            g = {"road": label, "named": bool(name), "key": key, "names": {}, "m": 0.0, "edges": [],
                 "class": e.get("road_class"), "toll": False}
            groups.append(g)
        for kk in pending_link + [k]:
            g["m"] += eff[kk]
            g["edges"].append(kk)
        pending_link.clear()
        if name:
            g["names"][name] = g["names"].get(name, 0.0) + eff[k]
            g["road"] = max(g["names"], key=g["names"].get)     # the variant driven furthest
            if e.get("road_class") in ("motorway", "trunk"):
                g["class"] = e.get("road_class")
        g["toll"] |= bool(e.get("toll"))
    if pending_link and groups:
        groups[-1]["m"] += sum(eff[kk] for kk in pending_link)
        groups[-1]["edges"] += pending_link
    total = sum(g["m"] for g in groups)

    # fold short pieces into neighbours (turning across a car park, a 50 m link road...)
    def fold(gs):
        changed = True
        while changed and len(gs) > 1:
            changed = False
            for i, g in enumerate(gs):
                short = g["m"] < P["road_min_m"] or (not g["named"] and not g.get("gap")
                                                     and g["m"] < 2 * P["road_min_m"])
                if not short:
                    continue
                nbrs = [j for j in (i - 1, i + 1) if 0 <= j < len(gs) and not gs[j].get("gap")]
                if not nbrs:
                    continue
                j = max(nbrs, key=lambda j: (gs[j]["named"], gs[j]["m"]))
                gs[j]["m"] += g["m"]
                gs[j]["edges"] = sorted(gs[j]["edges"] + g["edges"])
                gs[j]["absorbed"] = gs[j].get("absorbed", 0) + 1
                del gs[i]
                changed = True
                break
            # rejoin neighbours that now carry the same road
            out: list[dict] = []
            for g in gs:
                if out and (out[-1]["key"] or out[-1]["road"]) == (g["key"] or g["road"]):
                    out[-1]["m"] += g["m"]
                    out[-1]["edges"] = sorted(out[-1]["edges"] + g["edges"])
                    for n, v in g["names"].items():
                        out[-1]["names"][n] = out[-1]["names"].get(n, 0.0) + v
                    if out[-1]["names"]:
                        out[-1]["road"] = max(out[-1]["names"], key=out[-1]["names"].get)
                    out[-1]["toll"] |= g["toll"]
                else:
                    out.append(g)
            gs[:] = out
        return gs

    groups = fold(groups)
    roads = []
    for g in groups:
        if g.get("gap"):
            roads.append({"road": g["road"], "distance_m": round(g["m"]), "distance_mi": round(g["m"] / MI, 2),
                          "road_class": None, "fixes_on_road": 0, "confidence": "low",
                          "why": "the matcher found no road route between these fixes: straight-line distance"})
            continue
        obs = [d for k in g["edges"] for d in observed.get(k, [])]
        first, last = edges[g["edges"][0]], edges[g["edges"][-1]]
        direction = None
        if shape:
            a = shape[min(first.get("begin_shape_index", 0), len(shape) - 1)]
            b = shape[min(last.get("end_shape_index", len(shape) - 1), len(shape) - 1)]
            if not re.search(r" [NSEW]$", g["road"]):   # OSM's own signed direction wins
                direction = _cardinal(g["road"], a[0], a[1], b[0], b[1])
        if len(obs) >= 2 and statistics.median(obs) <= 20:
            conf, why = "high", f"{len(obs)} fixes on it"
        elif obs:
            conf, why = "medium", f"{len(obs)} fix{'es' if len(obs) > 1 else ''} on it"
        else:
            conf, why = "low" if g["m"] < 1000 else "medium", "no fix on it: routed between fixes"
        roads.append({"road": g["road"] + (f" {direction}" if direction else "") + (" (toll)" if g["toll"] else ""),
                      "distance_m": round(g["m"]),
                      "distance_mi": round(g["m"] / MI, 2), "road_class": g["class"],
                      "fixes_on_road": len(obs), "confidence": conf, "why": why})

    # quality: did the fixes match close by, and does the route between fixes look like a real path?
    dists = [m.get("distance_from_trace_point", 0) for m in used if m.get("type") == "matched"]
    detours = 0
    pos = []
    for m in used:
        pos.append(cum[m["edge_index"]] + m.get("distance_along_edge", 0) * lens[m["edge_index"]])
    ptsx = [p for p in pts]
    for k in range(1, min(len(pos), len(ptsx))):
        d_route = pos[k] - pos[k - 1]
        d_line = _d(ptsx[k - 1], ptsx[k])
        if d_line > 200 and (d_route > 2.5 * d_line + 300 or d_route < -50):
            detours += 1
    # stretches the matcher could not route (it then draws a straight line): a server whose
    # breakage_distance is too short for ~1-minute fixes at speed does this (docs/timeline.md)
    gaps = sum(1 for a, b in zip(edges[e0:e1], edges[e0 + 1:e1 + 1])
               if b.get("begin_shape_index") != a.get("end_shape_index"))
    q = {"route_gaps": gaps, "gap_share": round(gap_m / max(1.0, total), 2), "matched_frac": round(len(dists) / max(1, len(mps)), 2),
         "median_offset_m": round(statistics.median(dists), 1) if dists else None,
         "detour_legs": detours, "share_unnamed": round(sum(r["distance_m"] for r in roads
                                                            if r["road"] in UNNAMED_USE.values()
                                                            or r["road"] == "unnamed road") / max(1, total), 2)}
    score = (q["matched_frac"] - 0.15 * detours - 0.1 * gaps - q["gap_share"]
             - (0.2 if (q["median_offset_m"] or 0) > 25 else 0))
    return {"roads": roads, "distance_m": round(total), "quality": q, "confidence": _conf(score),
            "geometry": _trim_geometry(shape, edges, e0, e1, used[0], used[-1])}


def _trim_geometry(shape, edges, e0, e1, m0, m1) -> list[list[float]]:
    """The matched path from where the first fix matched to where the last one did (not from the start
    of the first road edge to the end of the last, which overshoots the stop)."""
    if not shape:
        return []

    def nearest(m, e):
        lo, hi = e.get("begin_shape_index", 0), min(e.get("end_shape_index", len(shape) - 1), len(shape) - 1)
        if "lat" not in m:
            return lo, None
        k = min(range(lo, hi + 1), key=lambda i: haversine_m(m["lat"], m["lon"], *shape[i]))
        return k, (m["lat"], m["lon"])
    k0, p0 = nearest(m0, edges[e0])
    k1, p1 = nearest(m1, edges[e1])
    mid = shape[k0 + 1:k1] if k1 > k0 + 1 else []
    pts = ([p0] if p0 else [shape[k0]]) + mid + ([p1] if p1 else [shape[k1]])
    return [[round(la, 6), round(lo, 6)] for la, lo in pts]


def match_run(pts: list[dict], mode: str, P: dict, matcher: Matcher) -> dict:
    """Map-match one single-mode run on the road network. A drive left with a "no road route" gap
    is tried again with a wider search radius, and the retry kept only if it has fewer gaps and
    the fixes sit no worse on it."""
    res = _match_once(pts, mode, P, matcher)
    if mode != "car" or res.get("error") or P.get("car_retry_radius_m", 0) <= P["car_search_radius_m"]:
        return res
    q = res.get("quality") or {}
    if not q.get("route_gaps"):
        return res
    alt = _match_once(pts, mode, {**P, "car_search_radius_m": P["car_retry_radius_m"]}, matcher)
    qa = alt.get("quality") or {}
    if (not alt.get("error") and qa.get("route_gaps", 99) < q["route_gaps"]
            and qa.get("matched_frac", 0) >= q.get("matched_frac", 0)
            and (qa.get("median_offset_m") or 0) <= (q.get("median_offset_m") or 0) + 5):
        alt["retried_radius_m"] = P["car_retry_radius_m"]
        return alt
    return res


def _match_once(pts: list[dict], mode: str, P: dict, matcher: Matcher) -> dict:
    car = mode == "car"
    fast = car and statistics.median([v for v in _speeds(pts)] or [0]) >= P["freeway_kmh"]
    use = [p for p in pts if not p["rough"]] or pts
    body = {
        "shape": [{"lat": round(p["lat"], 6), "lon": round(p["lon"], 6), "time": int(p["ts"]),
                   "radius": round(min(200.0, max(P["car_search_radius_m" if car else "walk_search_radius_m"],
                                                  1.5 * _acc(p))))} for p in use],
        "costing": "auto" if car else "pedestrian",
        # (not ignore_access: it opens footpaths and cycle trails to cars)
        "costing_options": {"auto": {"use_highways": 1.0 if fast else 0.5}} if car else {},
        "shape_match": "map_snap", "use_timestamps": True,
        "trace_options": {"search_radius": P["car_search_radius_m" if car else "walk_search_radius_m"],
                          "gps_accuracy": P["car_gps_accuracy_m" if car else "walk_gps_accuracy_m"],
                          "breakage_distance": P["car_breakage_m" if car else "walk_breakage_m"],
                          "interpolation_distance": 10},
        "filters": {"attributes": ["edge.names", "edge.length", "edge.road_class", "edge.use", "edge.speed",
                                   "edge.way_id", "edge.toll", "edge.begin_shape_index", "edge.end_shape_index",
                                   "matched.point", "matched.type", "matched.edge_index",
                                   "matched.distance_along_edge", "matched.distance_from_trace_point", "shape"],
                    "action": "include"},
        "units": "kilometers",
    }
    if len(use) < 2:
        return {"error": "too few fixes to match", "req": None}
    resp, err, h = matcher.call("/trace_attributes", body)
    if err or not resp:
        if err and err.split(":")[0] in ("171", "442", "443", "444"):
            err = f"the matcher couldn't put these fixes on its roads (outside the map data, or off-road) [{err[:3]}]"
        return {"error": err or "no reply", "req": h}
    res = collapse_roads(resp, use, P)
    res["req"] = h
    return res


def _speeds(pts):
    return [d / dt * KMH for _, _, d, dt in _legs(pts)]


def robust_max_kmh(pts) -> float:
    """Top speed that one bad fix can't fake: 90th percentile of legs at least 30 s long."""
    v = sorted(d / dt * KMH for _, _, d, dt in _legs([p for p in pts if not p["rough"]] or pts)
               if dt >= 30 and d / dt * KMH <= 360)      # faster than any train: a GPS jump
    if not v:
        return 0.0
    return v[min(len(v) - 1, int(0.9 * len(v)))]


def classify_vehicle(pts: list[dict], P: dict) -> dict:
    """Car or train? Trains: most fixes on a railway, stops at stations, nowhere else."""
    good = [p for p in pts if not p["rough"]] or pts
    near = [nearest_rail(p["lat"], p["lon"], P["rail_near_m"] + min(_acc(p), 50)) for p in good]
    covered = osm_has_rail_data(good[len(good) // 2]["lat"], good[len(good) // 2]["lon"])
    frac = sum(1 for r in near if r) / max(1, len(near))
    lines: dict[str, int] = {}
    for r in near:
        for ln in (r or {}).get("lines", "") and r["lines"].split(";") or []:
            lines[ln] = lines.get(ln, 0) + 1
    vmax = robust_max_kmh(good)
    # stops inside the run (consecutive slow legs) and whether they are at stations
    st_hits, st_miss, stations = 0, 0, []
    for a, b, d, dt in _legs(good):
        if d / dt * KMH < 5 and dt >= 30:
            s = _nearest_station(b["lat"], b["lon"], P["station_near_m"])
            if s:
                st_hits += 1
                if not stations or stations[-1] != s["name"]:
                    stations.append(s["name"])
            else:
                st_miss += 1
    info = {"rail_frac": round(frac, 2), "max_kmh": round(vmax), "station_stops": st_hits,
            "other_stops": st_miss, "map_data": covered}
    if not covered:
        if vmax > 200:
            return {"mode": "train", "confidence": "medium", "info": info,
                    "reasons": [f"{vmax:.0f} km/h: faster than any road; no map data here to check the line"]}
        return {"mode": "vehicle", "confidence": "low", "info": info,
                "reasons": ["no map data for this area: car or train can't be told apart"]}
    reasons = [f"{frac:.0%} of fixes within {P['rail_near_m']:.0f} m of a railway"]
    if frac >= P["rail_frac"] and (st_hits > 0 and st_miss == 0 or vmax > 160):
        line = max(lines, key=lines.get) if lines else None
        return {"mode": "train", "confidence": "high" if st_hits else "medium", "line": line,
                "stations_stopped": stations, "info": info,
                "reasons": reasons + [f"stopped at {st_hits} station(s), nowhere else" if st_hits
                                      else f"{vmax:.0f} km/h along the line"]}
    if frac >= P["rail_frac"]:
        return {"mode": "car", "confidence": "medium", "info": info, "alongside_rail": max(lines, key=lines.get) if lines else True,
                "reasons": reasons + ["but it stopped away from stations (or not at all): probably a road beside the line"]}
    return {"mode": "car", "confidence": "high" if frac < 0.3 else "medium", "info": info, "reasons": reasons}


def _nearest_station(lat, lon, m):
    best = None
    for s in _near("station", lat, lon, m):
        d = haversine_m(lat, lon, s["lat"], s["lon"])
        if d <= m and (best is None or d < best["d"]):
            best = {**s, "d": d}
    return best


def train_details(pts: list[dict], P: dict, cls: dict) -> dict:
    good = [p for p in pts if not p["rough"]] or pts
    a = _nearest_station(good[0]["lat"], good[0]["lon"], 2 * P["station_near_m"])
    b = _nearest_station(good[-1]["lat"], good[-1]["lon"], 2 * P["station_near_m"])
    out = {"line": cls.get("line"), "from_station": a["name"] if a else None, "to_station": b["name"] if b else None,
           "stations_stopped": cls.get("stations_stopped", [])}
    if not cls.get("line"):
        out["line_note"] = "no named line in the map data for this railway"
    return out


def rail_fit(pts: list[dict], line: str | None, P: dict) -> dict:
    """Fit a train leg to the railway: snap each usable fix to the nearest track (tracks of the
    identified line preferred, so the rapid tracks win over the local ones beside them) and route
    along the track network between consecutive fixes. Returns the geometry along the rails and
    the distance along them; pieces the network can't join are bridged in a straight line and
    counted as gaps."""
    import heapq
    use = [p for p in pts if _acc(p) <= P["rail_fit_max_acc_m"]] or pts
    if len(use) < 2:
        return {"error": "too few usable fixes"}
    # the corridor: a box around each pair of consecutive fixes, padded by 15% of their
    # separation (+600 m), so the line may swing away between sparse fixes (Kyoto-Nagoya runs north
    # via Sekigahara) without loading every track in the cities along the way
    seen_ids, segs = set(), []
    for ci, c in enumerate(_osm()):
        for p_, q_ in zip(use, use[1:]):
            sep = haversine_m(p_["lat"], p_["lon"], q_["lat"], q_["lon"])
            pad = (0.15 * sep + 600) / 111_320
            la0, la1 = min(p_["lat"], q_["lat"]) - pad, max(p_["lat"], q_["lat"]) + pad
            plo = pad / max(0.2, math.cos(math.radians(p_["lat"])))
            lo0, lo1 = min(p_["lon"], q_["lon"]) - plo, max(p_["lon"], q_["lon"]) + plo
            try:
                rows = c.execute("SELECT t.id,t.lat1,t.lon1,t.lat2,t.lon2,t.lines FROM rail t JOIN rail_idx i ON "
                                 "t.id=i.id WHERE i.lat1>=? AND i.lat0<=? AND i.lon1>=? AND i.lon0<=?",
                                 (la0, la1, lo0, lo1)).fetchall()
            except sqlite3.Error:
                break
            for r in rows:
                if (ci, r["id"]) not in seen_ids:
                    seen_ids.add((ci, r["id"]))
                    segs.append(dict(r))
    if not segs:
        return {"error": "no railway in the map data here"}
    key = lambda la, lo: (round(la, 6), round(lo, 6))
    graph: dict = {}
    on_line = lambda sg: bool(line) and line in (sg["lines"] or "").split(";")
    for sg in segs:
        a, b = key(sg["lat1"], sg["lon1"]), key(sg["lat2"], sg["lon2"])
        L = haversine_m(sg["lat1"], sg["lon1"], sg["lat2"], sg["lon2"])
        w = L * (1.0 if on_line(sg) or not line else 3.0)
        graph.setdefault(a, []).append((b, w, L))
        graph.setdefault(b, []).append((a, w, L))

    # stitch dead ends to a nearby track within 30 m: regional extracts cut tracks at their border,
    # and OSM track pieces don't always share a node at stations and switches
    cell = 0.0003
    buckets: dict = {}
    for n0 in graph:
        buckets.setdefault((int(n0[0] / cell), int(n0[1] / cell)), []).append(n0)
    for n0 in [n for n, e in graph.items() if len(e) == 1]:
        bx, by = int(n0[0] / cell), int(n0[1] / cell)
        linked = {m for m, _, _ in graph[n0]}
        best = None
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for m in buckets.get((bx + dx, by + dy), ()):
                    if m == n0 or m in linked:
                        continue
                    d = haversine_m(*n0, *m)
                    if d <= 30 and (best is None or d < best[0]):
                        best = (d, m)
        if best:
            d, m = best
            graph[n0].append((m, d, d))
            graph[m].append((n0, d, d))

    # connected pieces of the track network: start, end and waypoints must all sit on the same
    # piece or no route exists
    comp: dict = {}
    for n0 in graph:
        if n0 in comp:
            continue
        stack, cid = [n0], len(comp) and max(comp.values()) + 1 or 1
        comp[n0] = cid
        while stack:
            x = stack.pop()
            for y, _, _ in graph[x]:
                if y not in comp:
                    comp[y] = cid
                    stack.append(y)

    def candidates(p, line_only=False, k=12):
        """Nearest track nodes to a fix, best first: [(score, node)]. Looks only at segments near the
        fix (R-tree), not the whole corridor."""
        out = []
        lim = max(P["rail_near_m"], _acc(p)) + (400 if line_only else 60)
        for sg in _near("rail", p["lat"], p["lon"], lim):
            if line_only and line and not on_line(sg):
                continue
            d = _seg_dist_m(p["lat"], p["lon"], sg["lat1"], sg["lon1"], sg["lat2"], sg["lon2"])
            if d > lim:
                continue
            d += 0 if (on_line(sg) or not line) else 40      # the identified line's tracks first
            a, b = key(sg["lat1"], sg["lon1"]), key(sg["lat2"], sg["lon2"])
            n = a if haversine_m(p["lat"], p["lon"], *a) <= haversine_m(p["lat"], p["lon"], *b) else b
            out.append((d, n))
        out.sort()
        seen, uniq = set(), []
        for d, n in out:
            if n not in seen:
                seen.add(n)
                uniq.append((d, n))
        return uniq[:k]

    target_comp = None

    def snap(p, line_only=False):
        for d, n in candidates(p, line_only):
            if target_comp is None or comp.get(n) == target_comp:
                return n
        return None

    def sssp(a, targets, reach_m):
        """Dijkstra from a until every target is settled (or the search passes reach_m)."""
        dist, prev, real, h = {a: 0.0}, {}, {a: 0.0}, [(0.0, a)]
        left = set(targets) - {a}
        while h and left:
            d, n = heapq.heappop(h)
            if d > dist.get(n, 1e18) or d > reach_m:
                continue
            left.discard(n)
            for m, w, L in graph.get(n, ()):
                nd = d + w
                if nd < dist.get(m, 1e18):
                    dist[m], prev[m], real[m] = nd, n, real[n] + L
                    heapq.heappush(h, (nd, m))
        return dist, prev, real

    def route(a, b):
        if a == b:
            return [a], 0.0
        limit = 3 * 3 * haversine_m(*a, *b) + 50_000     # 3x straight, x3 for off-line weighting
        dist, prev, real = sssp(a, [b], limit)
        if b not in prev:
            return None, None
        path = [b]
        while path[-1] != a:
            path.append(prev[path[-1]])
        return path[::-1], real[b]

    def best_end(fixed, cands, reach_from):
        """Of the track points near a fix, the one the line reaches most directly from `fixed`:
        the nearest point can be on the other track, and reaching it means running past the
        station to a crossover and back."""
        cands = [(d, n) for d, n in cands if comp.get(n) == comp.get(fixed)]
        if not cands:
            return None
        dist, _, real = sssp(fixed, [n for _, n in cands], 3 * 3 * reach_from + 50_000)
        scored = [(real[n] + 3 * d, n) for d, n in cands if n in real]
        return min(scored)[1] if scored else cands[0][1]

    # A train follows its line between stations: route from the first fix to the last along the
    # line, then add a waypoint only where good fixes say the route went elsewhere (a branch).
    ends = (use[0], use[-1])
    pairs = []
    for line_only in (True, False):   # the line's own tracks first; any track if they don't join
        ca, cb = candidates(ends[0], line_only), candidates(ends[1], line_only)
        pairs = [(da + db, na, nb) for da, na in ca for db, nb in cb if comp.get(na) == comp.get(nb)]
        if pairs:
            break
    if not pairs:
        return {"error": "no connected railway between the first and last fixes in the map data"}
    _, a, b = min(pairs)
    target_comp = comp[a]
    span = haversine_m(*a, *b)
    lo_ = line_only if pairs else False
    b = best_end(a, candidates(ends[1], lo_) or candidates(ends[1]), span) or b
    a = best_end(b, candidates(ends[0], lo_) or candidates(ends[0]), span) or a
    good = [p for p in use if _acc(p) <= 60]

    def far_fix(path, i0, i1):
        """The good fix in this piece's own time span furthest from its route, if > 400 m. Route
        points are bucketed on a ~500 m grid, so each fix is measured only against nearby ones."""
        g5 = 0.005
        grid: dict = {}
        for n in path:
            grid.setdefault((int(n[0] / g5), int(n[1] / g5)), []).append(n)
        worst = None
        for i in range(i0 + 1, i1):
            p = good[i]
            bx, by = int(p["lat"] / g5), int(p["lon"] / g5)
            near = [n for dx in (-1, 0, 1) for dy in (-1, 0, 1) for n in grid.get((bx + dx, by + dy), ())]
            d = min((haversine_m(p["lat"], p["lon"], *n) for n in near), default=1e9)
            if d > 400 and (worst is None or d > worst[0]):
                worst = (min(d, 5000), i)
        return worst

    def best_waypoint(x, y, fix):
        """The track point near a fix that makes x -> point -> y most direct (no running past a
        station onto the other track and back)."""
        cands = [(d, n) for d, n in candidates(fix) if comp.get(n) == comp.get(x)]
        if not cands:
            return None
        reach = 3 * 3 * (haversine_m(*x, *y) + haversine_m(fix["lat"], fix["lon"], *x)) + 50_000
        _, _, rx = sssp(x, [n for _, n in cands], reach)
        _, _, ry = sssp(y, [n for _, n in cands], reach)
        scored = [(rx[n] + ry[n] + 3 * d, n) for d, n in cands if n in rx and n in ry]
        return min(scored)[1] if scored else None

    # pieces carry the range of good fixes they cover, so a waypoint always lies between its ends
    pieces, gaps, gap_m = [(a, b, -1, len(good))], 0, 0.0
    for _ in range(6):              # split where the route strays from the fixes
        out, changed = [], False
        for x, y, i0, i1 in pieces:
            path, L = route(x, y)
            w = far_fix(path, i0, i1) if path else None
            m = best_waypoint(x, y, good[w[1]]) if w else None
            if m and m not in (x, y):
                out += [(x, m, i0, w[1]), (m, y, w[1], i1)]
                changed = True
            else:
                out.append((x, y, i0, i1))
        pieces = out
        if not changed:
            break
    geom, total = [list(a)], 0.0
    for x, y, _, _ in pieces:
        path, L = route(x, y)
        straight = haversine_m(*x, *y)
        if path is None or L > 2 * straight + 1500:     # not joined, or a silly detour: bridge it
            gaps += 1
            gap_m += straight
            total += straight
            geom.append(list(y))
            continue
        total += L
        geom += [list(n) for n in path[1:]]
    # a route that still runs past the last fix and comes back (or leaves the first fix, wanders
    # and returns): cut the excursion off. For the end: the FIRST time the route passes near the
    # last fix, within its final 30%; for the start: the LAST time near the first fix, in its first 30%.
    def trim(geom_, fix, at_end):
        n_ = len(geom_)
        if n_ < 3:
            return geom_
        dl = [haversine_m(*q, fix["lat"], fix["lon"]) for q in geom_]
        best = min(dl)
        if at_end:
            idx = [i for i in range(int(0.7 * n_), n_) if dl[i] <= best + 30]
            k = idx[0] if idx else n_ - 1
            cut = sum(haversine_m(*x, *y) for x, y in zip(geom_[k:], geom_[k + 1:]))
            return geom_[:k + 1] if cut > 100 else geom_
        idx = [i for i in range(0, int(0.3 * n_) + 1) if dl[i] <= best + 30]
        k = idx[-1] if idx else 0
        cut = sum(haversine_m(*x, *y) for x, y in zip(geom_[:k], geom_[1:k + 1]))
        return geom_[k:] if cut > 100 else geom_
    def unspur(g_):
        """Cut out-and-back spurs: a reversal whose two sides come back within 25 m of each other.
        A train doesn't run down the line and back between two fixes."""
        def brg(a_, b_):
            return math.degrees(math.atan2(b_[1] - a_[1], b_[0] - a_[0]))
        i = 1
        while i < len(g_) - 1:
            t = abs((brg(g_[i], g_[i + 1]) - brg(g_[i - 1], g_[i]) + 180) % 360 - 180)
            if t > 150:
                best_jk = None
                for j in range(i - 1, max(-1, i - 400), -1):
                    for k in range(i + 1, min(len(g_), i + 400)):
                        if haversine_m(*g_[j], *g_[k]) < 25:
                            best_jk = (j, k)
                            break
                    if best_jk is None and haversine_m(*g_[j], *g_[i]) > 3000:
                        break
                if best_jk:
                    j, k = best_jk
                    g_ = g_[:j + 1] + g_[k + 1:]
                    i = max(1, j)
                    continue
            i += 1
        return g_

    before = sum(haversine_m(*x, *y) for x, y in zip(geom, geom[1:]))
    geom = trim(trim(unspur(geom), ends[0], False), ends[1], True)
    after = sum(haversine_m(*x, *y) for x, y in zip(geom, geom[1:]))
    total -= before - after

    share = gap_m / max(1.0, total)
    fix_path = sum(haversine_m(p["lat"], p["lon"], q["lat"], q["lon"]) for p, q in zip(use, use[1:]))
    if total > 1.3 * fix_path + 3000:
        return {"error": f"the railway route ({total / 1000:.0f} km) is much longer than the fixes' own path "
                         f"({fix_path / 1000:.0f} km): not trusted"}
    return {"geometry": [[round(la, 6), round(lo, 6)] for la, lo in geom], "distance_m": round(total),
            "gaps": gaps, "gap_share": round(share, 2), "fixes_used": len(use), "fixes_total": len(pts),
            "waypoints": len(pieces) - 1,
            "confidence": "high" if share < 0.05 else "medium" if share < 0.25 else "low"}


def hidden_stops(pts: list[dict], P: dict, typical_kmh: float) -> list[dict]:
    """Time between two moving fixes that travel alone can't explain: there was probably a stop."""
    out = []
    v = max(typical_kmh, 15.0) / KMH
    legs = _legs([p for p in pts if not p["rough"]] or pts)
    for a, b, d, dt in legs[1:-1]:   # first/last legs hold the departure/arrival time, not a stop
        need = 1.3 * d / v
        if dt >= P["hidden_stop_min_s"] and dt - need >= P["hidden_stop_min_s"] and dt <= P["gap_s"]:
            out.append({"between": [_iso(a["ts"]), _iso(b["ts"])], "unexplained_minutes": round((dt - need) / 60),
                        "near": [[round(a["lat"], 5), round(a["lon"], 5)], [round(b["lat"], 5), round(b["lon"], 5)]],
                        "confidence": "low",
                        "note": f"{dt / 60:.0f} min between fixes {_mi(d)} apart: probably stopped somewhere "
                                "on the way (no fixes there, so where is unknown)"})
    return out


def build_move(pts: list[dict], P: dict, matcher: Matcher, ovs: list[dict], include_route: bool) -> dict:
    a, b = pts[0], pts[-1]
    line = _d(a, b)
    out = {"type": "move", "start": a["ts"], "end": b["ts"], "points": len(pts),
           "straight_line_m": round(line), "legs": []}
    total_m, any_unknown = 0.0, False
    for run in split_modes(pts, P):
        rp = run["pts"]
        sp = sorted(run["speeds"]) or [0.0]
        leg = {"start": rp[0]["ts"], "end": rp[-1]["ts"], "points": len(rp),
               "avg_kmh": None, "max_kmh": round(robust_max_kmh(rp)) if run["speeds"] else None,
               "straight_line_m": round(_d(rp[0], rp[-1]))}
        path_m = sum(_d(x, y) for x, y in zip(rp, rp[1:]))
        forced = _ov(ovs, "mode", leg["start"], leg["end"])
        vcls = None
        if run["cls"] == "gap":
            leg.update(mode="unknown", confidence="low",
                       reasons=[f"no fixes for {_dur(leg['end'] - leg['start'])}"])
        elif run["cls"] == "walk":
            leg.update(mode="walk", confidence="high" if len(rp) >= 3 else "medium",
                       reasons=[f"median {statistics.median(sp):.1f} km/h"])
        elif run["cls"] == "slow":
            leg.update(mode="unknown", confidence="low",
                       reasons=[f"{statistics.median(sp):.0f} km/h: too fast to walk, slow for a car "
                                "(bike, run, or slow traffic)"])
        else:
            c = classify_vehicle(rp, P)
            vcls = c
            leg.update(mode=c["mode"], confidence=c["confidence"], reasons=c["reasons"], rail_check=c["info"])
            if c["mode"] == "train":
                leg["train"] = train_details(rp, P, c)
            if c.get("alongside_rail"):
                leg["alongside_rail"] = c["alongside_rail"]
        if leg["mode"] in ("car", "train", "vehicle") and path_m < 400 and len(rp) < 4:
            leg.update(mode="unknown", confidence="low",
                       reasons=[f"{len(rp)} fixes over {path_m:.0f} m: too short to tell how"])
            leg.pop("train", None)
            leg.pop("alongside_rail", None)
        if len(rp) < 3 and leg["mode"] != "unknown":
            leg["confidence"] = "low"
            leg["reasons"].append("only %d fixes" % len(rp))
        if forced:
            leg.update(mode=forced["value"], confidence="high", reasons=[f"set by hand: {forced['note'] or ''}".strip()])
        dist = path_m
        leg["distance_method"] = "fix_to_fix"
        no_match = _ov(ovs, "no_match", leg["start"], leg["end"])
        if leg["mode"] in ("car", "walk", "vehicle") and P["match"] and not no_match:
            walk_rough = leg["mode"] == "walk" and statistics.median(_acc(p) for p in rp) > P["walk_max_acc_for_roads_m"]
            m = match_run(rp, "walk" if leg["mode"] == "walk" else "car", P, matcher)
            q = m.get("quality") or {}
            road_bad = bool(m.get("error")) or q.get("matched_frac", 0) < 0.6 or q.get("gap_share", 0) > 0.25 \
                or q.get("detour_legs", 0) > 0
            if leg["mode"] == "car" and leg.get("alongside_rail") and road_bad and not forced:
                # on a railway the whole way and the roads can't explain it: a train whose station
                # stops the (rough, underground) fixes didn't show
                leg.update(mode="train", confidence="medium")
                leg["reasons"].append("the road network can't explain the route, the railway can")
                leg["train"] = train_details(rp, P, {"line": leg["alongside_rail"] if isinstance(leg["alongside_rail"], str)
                                                     else None, "stations_stopped": (vcls or {}).get("stations_stopped", [])})
                leg.pop("alongside_rail", None)
                m = {"error": "train: not matched to roads"}
                leg["distance_method"] = "fix_to_fix_along_rail"
            elif leg["mode"] == "vehicle":
                # no rail data here: a clean match on the road network says car (a train can't be ruled out)
                q = m.get("quality") or {}
                if not m.get("error") and q.get("matched_frac", 0) >= 0.8 and not q.get("detour_legs") \
                        and q.get("gap_share", 1) <= 0.25:
                    leg.update(mode="car", confidence="medium")
                    leg["reasons"].append("follows the road network closely (no rail data to rule out a train)")
                else:
                    m = {"error": "not matched: mode unknown"}
            leg["match_request"] = m.get("req")
            if m.get("error") and leg["mode"] == "train":
                pass
            elif m.get("error"):
                leg["route_note"] = f"not map-matched: {m['error']}"
            else:
                leg["route_confidence"] = m["confidence"]
                leg["route_quality"] = m["quality"]
                if m["distance_m"] and m["quality"]["gap_share"] <= 0.25 and (
                        m["quality"]["detour_legs"] == 0 or m["confidence"] != "low"):
                    dist = m["distance_m"]
                    leg["distance_method"] = "matched_route"
                if walk_rough:
                    leg["route_note"] = "fixes too rough to name the paths walked"
                    leg["roads"] = []
                else:
                    leg["roads"] = m["roads"]
                if include_route:
                    leg["geometry"] = m["geometry"]
        elif no_match:
            leg["route_note"] = "map matching switched off here by hand" + (f": {no_match['note']}" if no_match["note"] else "")
        if leg["mode"] == "train" and P["match"] and not no_match:
            rf = rail_fit(rp, (leg.get("train") or {}).get("line"), P)
            if rf.get("error"):
                leg["route_note"] = f"not fitted to the railway: {rf['error']}"
                leg["distance_method"] = "fix_to_fix"
            else:
                leg["route_confidence"] = rf["confidence"]
                leg["route_quality"] = {k: rf[k] for k in ("gaps", "gap_share", "fixes_used", "fixes_total", "waypoints")}
                if rf["gap_share"] <= 0.25:
                    dist = rf["distance_m"]
                    leg["distance_method"] = "along_railway"
                if include_route:
                    leg["geometry"] = rf["geometry"]
        if include_route:
            leg["raw"] = [[round(p["ts"]), round(p["lat"], 6), round(p["lon"], 6), round(_acc(p), 1),
                           p.get("kind")] for p in rp]
        dur_s = leg["end"] - leg["start"]
        leg["distance_m"] = round(dist)
        leg["distance_mi"] = round(dist / MI, 2)
        leg["avg_kmh"] = round(dist / dur_s * KMH, 1) if dur_s > 0 and leg["mode"] != "unknown" else None
        if leg["mode"] in ("car", "vehicle", "train") and run["speeds"]:
            hs = hidden_stops(rp, P, statistics.median(sp))
            if hs:
                leg["possible_stops"] = hs
        any_unknown |= leg["mode"] == "unknown"
        total_m += dist
        out["legs"].append(leg)
    if len(pts) >= 2:
        if pts[1]["ts"] - pts[0]["ts"] >= 180:
            out["left_between"] = [_iso(pts[0]["ts"]), _iso(pts[1]["ts"])]
        if pts[-1]["ts"] - pts[-2]["ts"] >= 180:
            out["arrived_between"] = [_iso(pts[-2]["ts"]), _iso(pts[-1]["ts"])]
    modes = [l["mode"] for l in out["legs"]]
    main = max(out["legs"], key=lambda l: l["end"] - l["start"])["mode"] if out["legs"] else "unknown"
    out.update(mode=main if len(set(modes)) == 1 else "mixed", modes=modes, distance_m=round(total_m),
               distance_mi=round(total_m / MI, 2))
    dur_s = out["end"] - out["start"]
    out["avg_kmh"] = round(total_m / dur_s * KMH, 1) if dur_s > 0 else None
    out["max_kmh"] = max((l["max_kmh"] or 0 for l in out["legs"]), default=None)
    confs = [l["confidence"] for l in out["legs"]]
    out["confidence"] = "low" if "low" in confs else "medium" if "medium" in confs else "high"
    if line > 300 and total_m > 2.5 * line and dur_s > 600:
        out["note"] = (f"travelled {_mi(total_m)} for {_mi(line)} straight-line: a loop or an unseen stop "
                       "on the way")
    return out


# ----------------------------------------------------------------------------- whole timeline

def build(device_id: str, t0: float, t1: float, params: dict | None = None, *, owner: str | None = None,
          others: list[str] | None = None, viewer_id: int | None = None, valhalla_url: str = "",
          include_route: bool = True) -> dict:
    P = {**DEFAULTS, **{k: v for k, v in (params or {}).items() if k in DEFAULTS and v is not None}}
    for k, v in DEFAULTS.items():  # keep types (query strings arrive as text)
        if isinstance(v, bool):
            P[k] = P[k] if isinstance(P[k], bool) else str(P[k]).lower() in ("1", "true", "yes")
        elif isinstance(v, (int, float)):
            P[k] = type(v)(float(P[k]))
    matcher = Matcher(valhalla_url)
    pad = 6 * 3600
    raw = load_points(device_id, t0 - pad, t1)
    pts, dropped = clean(raw, P)
    fused = 0
    if P["fuse"] and others:
        extra = [clean(load_points(o, t0 - pad, t1), P)[0] for o in others]
        pts, fused = fuse(pts, extra, P)
    ovs = _overrides(device_id, t0 - pad, t1)
    win = [p for p in pts if p["ts"] >= t0] or pts[-1:]
    if win:   # the zone where most of the window was spent
        mid = win[len(win) // 2]
        _tz_local.tz = _zone_at(mid["lat"], mid["lon"])
    else:
        _tz_local.tz = None
    dev = db.q1("SELECT name, owner, device_class FROM devices WHERE id=?", (device_id,)) or {}
    fences = _fences(viewer_id)

    stops = detect_stops(pts, P, ovs)
    # stops that end before the window are only context; keep the one we are in at the start
    stops = [s for s in stops if s["end"] >= t0]
    segments: list[dict] = []
    newest = pts[-1]["ts"] if pts else None
    in_win = [p for p in pts if p["ts"] >= t0]
    if not in_win and not stops:
        res = _result(device_id, dev, owner, t0, t1, P, segments, raw, pts, dropped, fused, ovs, matcher)
        res["summary"] = f"No location fixes for {dev.get('name') or device_id} in this window."
        return res

    cursor_ts = in_win[0]["ts"] if in_win else t0
    prev_stop = None
    for s in stops:
        if s["start"] > cursor_ts:
            mv = [p for p in pts if (prev_stop["end"] if prev_stop else cursor_ts) <= p["ts"] <= s["start"]]
            mv = [p for p in mv if p["ts"] >= t0 - (0 if prev_stop is None else pad)]
            if len(mv) >= 2:
                segments.append(build_move(mv, P, matcher, ovs, include_route))
        segments.append(s)
        cursor_ts = s["end"]
        prev_stop = s
    tail = [p for p in pts if p["ts"] >= cursor_ts]
    if len(tail) >= 2 and max(_d(tail[0], p) for p in tail) > 150:   # left the last stop
        segments.append(build_move(tail, P, matcher, ovs, include_route))
        segments[-1]["ongoing"] = True
    elif tail and segments and segments[-1]["type"] == "stop":
        segments[-1]["end"] = max(segments[-1]["end"], tail[-1]["ts"])   # still around the last stop

    for s in segments:
        if s["type"] != "stop":
            continue
        pts_s = s.pop("_pts")
        s["place"] = label_place(s["lat"], s["lon"], s["acc_m"], fences, P, matcher, s["end"] - s["start"])
        lab = _ov(ovs, "label", s["start"], s["end"])
        if lab:
            s["place"] = {"name": lab["value"], "method": "set_by_hand", "confidence": "high",
                          "reasons": [lab["note"] or "label set by hand"], "was": s["place"]}
        s["confidence"], s["reasons"] = _stop_conf(s, pts_s, segments)
        s["started_before_window"] = s["start"] < t0
        s["still_there"] = s is segments[-1] and newest is not None and s["end"] >= newest - 1
        s["centroid"] = [round(s.pop("lat"), 6), round(s.pop("lon"), 6)]
    segments = _merge_same_place(segments, P)
    segments = _join_train_rides(segments, P, matcher, include_route)
    # where each move starts and ends: the stop's centre (the phone's parked position), so the drawn
    # route meets the stop marker. Kept apart from the matched geometry, which stays as matched.
    for k, s in enumerate(segments):
        if s["type"] != "move" or not s.get("legs"):
            continue
        if k > 0 and segments[k - 1]["type"] == "stop":
            s["legs"][0]["connect_from"] = segments[k - 1]["centroid"]
        if k + 1 < len(segments) and segments[k + 1]["type"] == "stop":
            s["legs"][-1]["connect_to"] = segments[k + 1]["centroid"]
    for s in segments:
        s.pop("_pts", None)
        s["duration_s"] = round(s["end"] - s["start"])
    _notable(segments, owner, device_id)
    res = _result(device_id, dev, owner, t0, t1, P, segments, raw, pts, dropped, fused, ovs, matcher)
    res["summary"] = narrate(res)
    return res


def _join_train_rides(segs: list[dict], P: dict, matcher=None, include_route=True) -> list[dict]:
    """A train ride is not split by the train's own stops. Between two train legs on the same line,
    whatever lies in between is folded into one ride when it is only the stop at a station (a short
    stop or a few minutes' walking pace on the platform/in the carriage, up to train_stop_max_s) or a
    hole in the fixes that only that train could have covered (implied speed >= 100 km/h). The joined
    ride is fitted to the railway again in one piece."""
    def line_of(leg):
        return ((leg.get("train") or {}).get("line") or "").split(" (")[0]
    # flatten: legs and stops in time order
    items = []
    for sg in segs:
        if sg["type"] == "move":
            items += [("leg", l, sg) for l in sg.get("legs", [])]
        else:
            items.append(("stop", sg, None))
    changed = True
    while changed:
        changed = False
        for i, (kind, a, _) in enumerate(items):
            if kind != "leg" or a["mode"] != "train" or not line_of(a):
                continue
            j = i + 1
            while j < len(items) and not (items[j][0] == "leg" and items[j][1]["mode"] == "train"):
                j += 1
            if j >= len(items) or line_of(items[j][1]) != line_of(a):
                continue
            b = items[j][1]
            mid = items[i + 1:j]
            between = b["start"] - a["end"]
            mid_ok = all(m[0] == "stop" or m[1]["mode"] in ("walk", "unknown") for m in mid)
            station_stop = between <= P["train_stop_max_s"]
            hole = [m for m in mid if m[0] == "leg" and m[1]["mode"] == "unknown"]
            gap_dist = haversine_m(a["raw"][-1][1], a["raw"][-1][2], b["raw"][0][1], b["raw"][0][2]) \
                if a.get("raw") and b.get("raw") else 0
            fast_hole = hole and between > 0 and gap_dist / between * KMH >= 100
            if not mid_ok or not (station_stop or fast_hole):
                continue
            stations = [x["name"] for x in (_nearest_station(*m[1]["centroid"], 2 * P["station_near_m"])
                                            for m in mid if m[0] == "stop") if x]
            raw = (a.get("raw") or []) + [r for m in mid if m[0] == "leg" for r in (m[1].get("raw") or [])] + \
                (b.get("raw") or [])
            merged = dict(a)
            merged.update(end=b["end"], points=a["points"] + b["points"] + sum(m[1]["points"] for m in mid))
            tr = dict(a.get("train") or {})
            tr["to_station"] = (b.get("train") or {}).get("to_station")
            tr["stations_stopped"] = list(dict.fromkeys((tr.get("stations_stopped") or []) + stations +
                                                        ((b.get("train") or {}).get("stations_stopped") or [])))
            merged["train"] = tr
            merged["reasons"] = (a.get("reasons") or []) + [
                "joined across the train's stop" if station_stop and not fast_hole else
                f"joined across {between / 60:.0f} min without good fixes: {gap_dist / between * KMH:.0f} km/h, "
                "only this train"]
            if fast_hole:
                merged["confidence"] = "medium"
            merged["raw"] = raw
            merged["connect_to"] = b.get("connect_to")
            # refit the whole ride to the railway
            pts = [{"ts": r[0], "lat": r[1], "lon": r[2], "acc": r[3], "kind": r[4], "rough": (r[3] or 50) > P["rough_acc_m"]}
                   for r in raw]
            rf = rail_fit(pts, tr.get("line"), P) if P["match"] else {"error": "matching off"}
            if not rf.get("error"):
                merged.update(distance_m=rf["distance_m"], distance_method="along_railway",
                              route_confidence=rf["confidence"],
                              route_quality={k: rf[k] for k in ("gaps", "gap_share", "fixes_used", "fixes_total", "waypoints")})
                if include_route:
                    merged["geometry"] = rf["geometry"]
            else:
                merged["distance_m"] = a["distance_m"] + b["distance_m"] + round(gap_dist)
                merged["geometry"] = (a.get("geometry") or []) + (b.get("geometry") or [])
            merged["distance_mi"] = round(merged["distance_m"] / MI, 2)
            dur = merged["end"] - merged["start"]
            merged["avg_kmh"] = round(merged["distance_m"] / dur * KMH, 1) if dur > 0 else None
            merged["max_kmh"] = max(a.get("max_kmh") or 0, b.get("max_kmh") or 0) or None
            items = items[:i] + [("leg", merged, items[i][2])] + items[j + 1:]
            changed = True
            break
    # rebuild segments: runs of legs become moves, stops stay
    out: list[dict] = []
    for kind, x, parent in items:
        if kind == "stop":
            out.append(x)
            continue
        if out and out[-1]["type"] == "move" and out[-1].get("_rebuilt"):
            out[-1]["legs"].append(x)
        else:
            mv = {k: v for k, v in parent.items() if k not in ("legs",)}
            mv["legs"], mv["_rebuilt"] = [x], True
            out.append(mv)
    for mv in out:
        if mv.pop("_rebuilt", None):
            L = mv["legs"]
            mv["start"], mv["end"] = L[0]["start"], L[-1]["end"]
            mv["points"] = sum(l["points"] for l in L)
            mv["distance_m"] = sum(l["distance_m"] for l in L)
            mv["distance_mi"] = round(mv["distance_m"] / MI, 2)
            mv["modes"] = [l["mode"] for l in L]
            main = max(L, key=lambda l: l["end"] - l["start"])["mode"]
            mv["mode"] = main if len(set(mv["modes"])) == 1 else "mixed"
            mv["max_kmh"] = max((l.get("max_kmh") or 0 for l in L), default=None) or None
            dur = mv["end"] - mv["start"]
            mv["avg_kmh"] = round(mv["distance_m"] / dur * KMH, 1) if dur > 0 else None
            confs = [l["confidence"] for l in L]
            mv["confidence"] = "low" if "low" in confs else "medium" if "medium" in confs else "high"
    return out


def _merge_same_place(segs: list[dict], P: dict) -> list[dict]:
    """stop, short move, stop at the same saved place (or two stops <100 m apart with a move of under
    100 m between): one stop. Catches what jitter splits once the places are known."""
    out: list[dict] = []
    i = 0
    while i < len(segs):
        s = segs[i]
        if (s["type"] == "stop" and i + 2 < len(segs) and segs[i + 1]["type"] == "move"
                and segs[i + 2]["type"] == "stop"):
            mv, nx = segs[i + 1], segs[i + 2]
            g1, g2 = s["place"].get("geofence_id"), nx["place"].get("geofence_id")
            p1, p2 = s["place"], nx["place"]
            # same business: only when little happened between. A business can be a golf course, park
            # or campus whose outline holds two real stops with a real walk between them.
            same_poi = (p1.get("method") == p2.get("method") == "business" and p1["name"] == p2["name"]
                        and mv["distance_m"] <= 300
                        and haversine_m(*s["centroid"], *nx["centroid"]) <= 150)
            same_fence = (g1 is not None and g1 == g2 or same_poi) and mv["end"] - mv["start"] <= 1800 and \
                mv["straight_line_m"] <= 500
            tiny = (mv["distance_m"] < 100 and mv["end"] - mv["start"] <= 1800 and
                    haversine_m(*s["centroid"], *nx["centroid"]) < 100)
            if same_fence or tiny:
                merged = dict(s)
                merged.update(end=nx["end"], points=s["points"] + mv["points"] + nx["points"],
                              merged_from=s.get("merged_from", 1) + nx.get("merged_from", 1),
                              still_there=nx.get("still_there", False))
                merged["reasons"] = s["reasons"] + [f"joined with the stop at {_fmt_t(nx['start'])}: "
                                                    "same place, nothing in between"]
                for k, v in nx.get("sources", {}).items():
                    merged["sources"][k] = merged["sources"].get(k, 0) + v
                segs = segs[:i] + [merged] + segs[i + 3:]
                continue          # look again: the next pair may join too
        out.append(s)
        i += 1
    return out


def _stop_conf(s, pts, segments) -> tuple[str, list[str]]:
    dur = s["end"] - s["start"]
    score = 0.35 + min(0.4, dur / 1200 * 0.4)
    reasons = [f"{s['points']} fixes over {_dur(dur)}, all within {s['spread_m']} m"]
    wifi = s["sources"].get("Wifi", 0)
    if wifi >= 2 and s["spread_m"] <= 40:
        score += 0.2
        reasons.append(f"{wifi} tight Wi-Fi fixes: indoors")
    if s.get("place", {}).get("method") in ("saved_place", "business") and s["place"]["confidence"] != "low":
        score += 0.15
        reasons.append("at a named place")
    if dur < 300 and wifi == 0 and s["points"] <= 3:
        score -= 0.25
        reasons.append("short, few fixes, no Wi-Fi: could be traffic or a red light")
    if s["outliers"]:
        reasons.append(f"{s['outliers']} stray fix(es) ignored")
    return _conf(score), reasons


def _notable(segments: list[dict], owner: str | None, device_id: str) -> None:
    """A device of the same person whose LAST fix is at one of these stops, while the person moved
    on (AirPods left at a restaurant...)."""
    if not owner:
        return
    stops = [s for s in segments if s["type"] == "stop"]
    if not stops:
        return
    t0 = segments[0]["start"]
    for d in db.q("SELECT id, name, device_class, last_seen FROM devices WHERE owner=? AND id!=? AND hidden=0",
                  (owner, device_id)):
        last = db.q1("SELECT ts, lat, lon FROM points WHERE device_id=? ORDER BY ts DESC LIMIT 1", (d["id"],))
        if not last:
            continue
        # Find My reports AirPods (and other accessories) AT THE PAIRED PHONE: identical fixes, same
        # timestamps, even when they were left at home. Such a device says nothing on its own.
        mirror = db.q1("SELECT COUNT(*) n, SUM(EXISTS(SELECT 1 FROM points q WHERE q.device_id=? AND q.ts=p.ts "
                       "AND q.lat=p.lat AND q.lon=p.lon)) same FROM points p WHERE p.device_id=? AND p.ts BETWEEN ? AND ?",
                       (device_id, d["id"], t0, last["ts"]))
        if mirror and mirror["n"] and (mirror["same"] or 0) >= 0.8 * mirror["n"]:
            continue
        # only a device that went somewhere with them: one left at home all day is not news
        far = db.q1("SELECT MAX(ABS(lat-?)+ABS(lon-?)) m FROM points WHERE device_id=? AND ts BETWEEN ? AND ?",
                    (last["lat"], last["lon"], d["id"], t0, last["ts"]))
        if not far or (far["m"] or 0) < 0.005:   # ~500 m
            continue
        for i, s in enumerate(stops):
            if not (s["start"] - 300 <= last["ts"] <= s["end"] + 1800):
                continue
            if haversine_m(last["lat"], last["lon"], *s["centroid"]) > 150:
                continue
            if s.get("still_there"):
                break
            s.setdefault("notable", []).append(
                f"{d['name']} last reported here at {_fmt_t(last['ts'])} and not since")
            break


def _result(device_id, dev, owner, t0, t1, P, segments, raw, pts, dropped, fused, ovs, matcher) -> dict:
    in_win = [p for p in raw if t0 <= p["ts"] <= t1]
    srcs: dict[str, int] = {}
    for p in in_win:
        k = (p.get("kind") or "?").split("-")[0]
        srcs[k] = srcs.get(k, 0) + 1
    return {
        "device_id": device_id, "device": dev.get("name"), "person": db.person_display(owner) if owner else None,
        "start": _iso(t0), "end": _iso(t1), "t0": t0, "t1": t1,
        "timezone": str(getattr(_tz_local, "tz", None) or _server_zone()),
        "segments": segments,
        "input": {"points_in_window": len(in_win), "fix_sources": srcs, "dropped": dropped,
                  "fused_points": fused, "newest_point_id": max((p["id"] for p in raw), default=None),
                  "overrides": [{k: o[k] for k in ("id", "action", "value", "note")} for o in ovs]},
        "params": P,
        "versions": versions(matcher),
        "map_matching": "on" if matcher.version() and P["match"] else
                        ("off by request" if not P["match"] else "unavailable: roads not named, distances fix-to-fix"),
    }


def _server_zone() -> str:
    try:
        import os
        return os.path.realpath("/etc/localtime").split("zoneinfo/")[-1]
    except OSError:
        return str(datetime.now().astimezone().tzinfo)


def versions(matcher: Matcher) -> dict:
    return {"famloc": __version__, "algorithm": ALGO_VERSION, "osm": osm_versions(), "matcher": matcher.version()}


# ----------------------------------------------------------------------------- narration

def _road_text(roads: list[dict], limit: int = 6) -> str:
    named = [r for r in roads if r["road"] not in UNNAMED_USE.values() and r["road"] != "unnamed road"]
    if not named:
        return ""
    parts = []
    for r in named[:limit]:
        t = f"{r['road']} {_mi(r['distance_m'])}"
        if r["confidence"] == "low":
            t += " (?)"
        parts.append(t)
    more = f" +{len(named) - limit} more" if len(named) > limit else ""
    return " → ".join(parts) + more


def _place_text(p: dict) -> str:
    n = p["name"]
    if p["method"] == "business":
        cat = p.get("category", "").split("=")[-1].replace("_", " ")
        n = f"{n} ({cat}{', ' + p['address'] if p.get('address') else ''})"
        if p.get("or_nearby"):
            n += " or nearby " + " / ".join(p["or_nearby"])
    if p["confidence"] == "low":
        n += " (uncertain)"
    return n


def narrate(res: dict) -> str:
    who = res.get("person") or res.get("device") or res["device_id"]
    segs = res["segments"]
    tzname = res.get("timezone")
    a, b = _dt(res["t0"]), _dt(res["t1"])
    multi = a.date() != b.date() and res["t1"] - res["t0"] > 86400
    out = [f"{who}, {a:%a %d %b %H:%M}–" + (f"{b:%a %d %b %H:%M}" if multi else f"{b:%H:%M}")
           + (f" ({tzname} time)" if tzname and tzname != _server_zone() else "") + ":"]
    day = None
    for s in segs:
        d = _dt(max(s["start"], res["t0"])).date()
        if multi and d != day:          # a day marker whenever the date changes
            out.append(f"— {_dt(max(s['start'], res['t0'])):%a %d %b}:")
            day = d
        if s["type"] == "stop":
            place = _place_text(s["place"])
            if s.get("started_before_window") and s.get("still_there"):
                out.append(f"At {place} the whole time.")
            elif s.get("started_before_window"):
                out.append(f"At {place} until {_fmt_t(s['end'])}.")
            elif s.get("still_there"):
                out.append(f"At {place} since {_fmt_t(s['start'])}.")
            else:
                c = " (short, possibly traffic)" if s["confidence"] == "low" else ""
                out.append(f"{place} {_fmt_t(s['start'])}–{_fmt_t(s['end'])} ({_dur(s['duration_s'])}){c}.")
            for n in s.get("notable", []):
                out.append(f"Note: {n}.")
        else:
            bits = []
            for l in s["legs"]:
                verb = {"car": "Drove", "walk": "Walked", "train": "Train", "vehicle": "Travelled (car or train)",
                        "unknown": "Moved (mode unknown)"}.get(l["mode"], l["mode"])
                t = f"{verb} {_mi(l['distance_m'])}"
                if l["mode"] == "train" and l.get("train"):
                    tr = l["train"]
                    if tr.get("line"):
                        t += f" on {tr['line']}"
                    if tr.get("from_station") or tr.get("to_station"):
                        t += f" from {tr.get('from_station') or '?'} to {tr.get('to_station') or '?'}"
                rt = _road_text(l.get("roads") or [])
                if rt:
                    t += f" via {rt}"
                    if l.get("route_confidence") == "low":
                        t += " (route uncertain)"
                if l["confidence"] == "low" and l["mode"] != "unknown":
                    t += " (mode uncertain)"
                for h in l.get("possible_stops", []):
                    t += f"; probably stopped ~{h['unexplained_minutes']} min somewhere on the way"
                bits.append(t)
            line = f"{_fmt_t(s['start'])}–{_fmt_t(s['end'])} " + "; then ".join(bits)
            if s.get("max_kmh"):
                line += f" (max {s['max_kmh'] / 1.609:.0f} mph)"
            if s.get("ongoing"):
                line += ", still moving at the last fix"
            out.append(line + ".")
    if res.get("map_matching", "").startswith("unavailable"):
        out.append("(Map matching unavailable: roads not named, distances fix-to-fix.)")
    return " ".join(out)


# ----------------------------------------------------------------------------- stored runs

COMPOSE_OVER_S = 36 * 3600


def run(device_id: str, t0: float, t1: float, params: dict | None = None, *, reprocess: bool = False,
        store: bool = True, **kw) -> dict:
    """build(), but reuse a stored run when nothing it depends on has changed, and store new ones.
    Windows longer than a day and a half are put together from whole local days, each stored on its
    own: a finished day never changes, so a two-week map costs one day's work (today's)."""
    if t1 - t0 > COMPOSE_OVER_S and not kw.pop("_part", False):
        return _composed(device_id, t0, t1, params, reprocess=reprocess, store=store, **kw)
    kw.pop("_part", None)
    P = {**DEFAULTS, **{k: v for k, v in (params or {}).items() if k in DEFAULTS and v is not None}}
    ph = _hash({"P": P, "viewer": kw.get("viewer_id"), "route": kw.get("include_route", True),
                "others": kw.get("others") if P.get("fuse") else None})
    fp = db.q1("SELECT COUNT(*) n, MAX(id) mx FROM points WHERE device_id=? AND ts BETWEEN ? AND ?",
               (device_id, t0 - 6 * 3600, t1))
    ov = db.q1("SELECT COUNT(*) n, MAX(created) mx FROM timeline_overrides WHERE device_id=?", (device_id,))
    inputs = {"points": fp["n"], "max_point_id": fp["mx"], "overrides": [ov["n"], ov["mx"]]}
    vers = versions(Matcher(kw.get("valhalla_url", "")))
    if not reprocess:
        hit = db.q1("SELECT id, inputs, versions, result FROM timeline_runs WHERE device_id=? AND params_hash=? "
                    "AND t0=? AND t1=? ORDER BY id DESC LIMIT 1", (device_id, ph, t0, t1))
        if hit and json.loads(hit["inputs"]) == inputs and json.loads(hit["versions"]) == vers:
            res = _unz(hit["result"])
            res["run_id"], res["cached"] = hit["id"], True
            return res
    res = build(device_id, t0, t1, params, **kw)
    if store:
        _store(device_id, t0, t1, ph, inputs, vers, res)
    res["cached"] = False
    return res


def _composed(device_id, t0, t1, params, *, reprocess, store, **kw) -> dict:
    from datetime import timedelta
    mid = db.q1("SELECT lat, lon FROM points WHERE device_id=? AND ts<=? ORDER BY ts DESC LIMIT 1",
                (device_id, (t0 + t1) / 2)) or db.q1("SELECT lat, lon FROM points WHERE device_id=? "
                                                     "ORDER BY ts LIMIT 1", (device_id,))
    tz = _zone_at(mid["lat"], mid["lon"]) if mid else None
    start = datetime.fromtimestamp(t0, tz) if tz else datetime.fromtimestamp(t0).astimezone()
    day = start.replace(hour=0, minute=0, second=0, microsecond=0)
    pieces = []
    while day.timestamp() < t1:
        nxt = (day + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        pieces.append((day.timestamp(), min(nxt.timestamp(), t1)))
        day = nxt
    parts = [run(device_id, a, b, params, reprocess=reprocess, store=store, _part=True, **kw) for a, b in pieces]
    segs: list[dict] = []
    for part in parts:
        for sg in part["segments"]:
            if sg["end"] < t0:
                continue
            if segs and sg["type"] == "stop" and segs[-1]["type"] == "stop" and (
                    haversine_m(*segs[-1]["centroid"], *sg["centroid"]) <= 150
                    or segs[-1]["place"].get("name") == sg["place"].get("name")):
                prev = dict(segs[-1])          # one stop across midnight
                prev.update(end=sg["end"], points=prev["points"] + sg["points"],
                            duration_s=round(sg["end"] - prev["start"]), still_there=sg.get("still_there", False))
                segs[-1] = prev
                continue
            segs.append(sg)
    _tz_local.tz = tz
    res = dict(parts[-1])
    res.update(segments=segs, t0=t0, t1=t1, start=_iso(t0), end=_iso(t1),
               timezone=str(tz or _server_zone()), parts=[p.get("run_id") for p in parts],
               cached=all(p.get("cached") for p in parts), run_id=None)
    res["input"] = dict(res.get("input") or {}, points_in_window=sum((p.get("input") or {}).get("points_in_window", 0)
                                                                    for p in parts))
    res["summary"] = narrate(res)
    return res


def job(device_id: str, t0: float, t1: float, params: dict | None, kw: dict) -> dict:
    """run() in a worker process: the web server never waits on rail fitting."""
    return run(device_id, t0, t1, params, **kw)


def _store(device_id, t0, t1, ph, inputs, vers, res) -> None:
    """Keep the run. A window that reaches "now" (the live map, "last 6 hours") replaces the previous
    live run for the same device and settings, so an open page doesn't store one every refresh; the
    last one stays. Matcher replies no stored run uses are pruned after an hour."""
    now = time.time()
    live = int(t1 >= now - 600)
    c = db.conn()
    with c:
        if live:
            # only the same kind of window (similar length): a 9-day run must not wipe today's
            span = t1 - t0
            old = [r["id"] for r in db.q("SELECT id, t0, t1 FROM timeline_runs WHERE device_id=? AND params_hash=? "
                                         "AND live=1", (device_id, ph))
                   if abs((r["t1"] - r["t0"]) - span) <= 0.1 * span + 600]
            for rid in old:
                c.execute("DELETE FROM timeline_run_matches WHERE run_id=?", (rid,))
                c.execute("DELETE FROM timeline_runs WHERE id=?", (rid,))
        cur = c.execute("INSERT INTO timeline_runs(created,device_id,t0,t1,params,params_hash,inputs,versions,summary,"
                        "live,result) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (now, device_id, t0, t1, json.dumps(res["params"]), ph, json.dumps(inputs),
                         json.dumps(vers), res["summary"], live, _z(res)))
        rid = cur.lastrowid
        reqs = {l.get("match_request") for s in res["segments"] for l in s.get("legs", [])} - {None}
        c.executemany("INSERT OR IGNORE INTO timeline_run_matches VALUES(?,?)", [(rid, h) for h in reqs])
        old_cut = now - KEEP_RUNS_DAYS * 86400
        c.execute("DELETE FROM timeline_run_matches WHERE run_id IN (SELECT id FROM timeline_runs WHERE created<?)",
                  (old_cut,))
        c.execute("DELETE FROM timeline_runs WHERE created<?", (old_cut,))
        c.execute("DELETE FROM timeline_matches WHERE created<? AND req_hash NOT IN "
                  "(SELECT req_hash FROM timeline_run_matches)", (now - 3600,))
    res["run_id"] = rid


def stored_run(run_id: int) -> dict | None:
    r = db.q1("SELECT * FROM timeline_runs WHERE id=?", (run_id,))
    if not r:
        return None
    res = _unz(r["result"])
    res["run_id"] = r["id"]
    res["run_created"] = _iso(r["created"])
    return res


def list_runs(device_id: str, limit: int = 50) -> list[dict]:
    return [{**r, "created": _iso(r["created"]), "start": _iso(r["t0"]), "end": _iso(r["t1"])}
            for r in db.q("SELECT id, created, device_id, t0, t1, params_hash, inputs, versions, summary "
                          "FROM timeline_runs WHERE device_id=? ORDER BY id DESC LIMIT ?", (device_id, limit))]


def stored_match(req_hash: str) -> dict | None:
    r = db.q1("SELECT * FROM timeline_matches WHERE req_hash=?", (req_hash,))
    if not r:
        return None
    return {"req_hash": r["req_hash"], "created": _iso(r["created"]), "engine": r["engine"],
            "versions": json.loads(r["versions"] or "null"), "error": r["error"],
            "request": _unz(r["request"]), "response": _unz(r["response"])}


def strip_geometry(res: dict) -> dict:
    """Same timeline without map lines and raw fixes (for text answers)."""
    out = json.loads(json.dumps(res, default=str))
    for s in out.get("segments", []):
        for l in s.get("legs", []):
            l.pop("geometry", None)
            l.pop("raw", None)
    return out
