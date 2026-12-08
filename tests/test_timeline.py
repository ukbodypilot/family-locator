"""Timeline: stops, modes, labels, road collapsing, stored runs. Synthetic San Francisco demo coords;
no Valhalla needed (the matcher is faked where a test needs one)."""
import os, sqlite3, sys, tempfile, time
os.environ.setdefault("FAMLOC_DATA", tempfile.mkdtemp())
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from famloc import db, timeline as tl
from famloc.alerts import haversine_m

db.init()
HOME = (37.7600, -122.4400)
SHOP = (37.7800, -122.4400)   # ~2.2 km north
T0 = 1_700_000_000.0


def _move(dev, t, a, b, minutes, step=60, acc=5, kind="GPS"):
    n = int(minutes * 60 / step)
    for k in range(1, n + 1):
        f = k / n
        db.add_point(dev, t + k * step, a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f, acc=acc, kind=kind)
    return t + n * step


def _stay(dev, t, at, minutes, step=60, acc=8, kind="Wifi", jitter=0.00004):
    n = int(minutes * 60 / step)
    for k in range(n):
        j = jitter if k % 2 else -jitter
        db.add_point(dev, t + k * step, at[0] + j, at[1] - j, acc=acc, kind=kind)
    return t + (n - 1) * step


def _day(dev, short_stop_min=6):
    """home 30 min -> drive 5 min -> shop (short) -> drive back -> home 30 min"""
    db.upsert_device(dev, "icloud", "Phone " + dev, owner="Owner " + dev, device_class="iPhone")
    t = _stay(dev, T0, HOME, 30)
    t = _move(dev, t, HOME, SHOP, 5)
    t = _stay(dev, t + 60, SHOP, short_stop_min)
    t = _move(dev, t, SHOP, HOME, 5)
    _stay(dev, t + 60, HOME, 30)
    return T0, t + 60 + 30 * 60


def test_short_stop_found_and_home_labelled():
    a, b = _day("icloud:tl1", short_stop_min=6)
    gid = db.x("INSERT INTO geofences(name,lat,lon,radius) VALUES('Home',?,?,100)", HOME).lastrowid
    res = tl.build("icloud:tl1", a, b)
    kinds = [s["type"] for s in res["segments"]]
    assert kinds == ["stop", "move", "stop", "move", "stop"], kinds
    st = [s for s in res["segments"] if s["type"] == "stop"]
    assert st[0]["place"]["method"] == "saved_place" and st[0]["place"]["geofence_id"] == gid
    mid = st[1]
    assert 4 * 60 <= mid["duration_s"] <= 6 * 60 and haversine_m(*mid["centroid"], *SHOP) < 30
    assert mid["confidence"] in ("high", "medium")          # tight Wi-Fi fixes = indoors
    mv = res["segments"][1]
    assert mv["mode"] == "car" or mv["legs"][0]["mode"] in ("car", "vehicle")
    assert res["map_matching"].startswith("unavailable")
    assert "Home" in res["summary"]
    db.x("DELETE FROM geofences WHERE id=?", (gid,))


def test_two_minute_stop_still_counts_and_min_stop_setting():
    a, b = _day("icloud:tl2", short_stop_min=3)
    stops = [s for s in tl.build("icloud:tl2", a, b)["segments"] if s["type"] == "stop"]
    assert len(stops) == 3
    stops = [s for s in tl.build("icloud:tl2", a, b, {"min_stop_seconds": 600})["segments"] if s["type"] == "stop"]
    assert len(stops) == 2                                   # the 3-min stop is below 10 min now


def test_spike_dropped_and_jitter_does_not_split_a_stop():
    dev = "icloud:tl3"
    db.upsert_device(dev, "icloud", "P3", owner="O3")
    t = _stay(dev, T0, HOME, 20)
    db.add_point(dev, T0 + 10 * 60 + 30, HOME[0] + 0.03, HOME[1], acc=40, kind="Cell")   # 3 km out and back in 30 s
    res = tl.build(dev, T0, t)
    assert res["input"]["dropped"]["spike"] == 1
    assert [s["type"] for s in res["segments"]] == ["stop"]


def test_repeated_fix_is_one_fix():
    pts = [{"id": 1, "ts": 0, "lat": 1, "lon": 1, "acc": 5, "kind": "GPS"},
           {"id": 2, "ts": 3, "lat": 1, "lon": 1, "acc": 5, "kind": "GPS"}]
    kept, dropped = tl.clean(pts, tl.DEFAULTS)
    assert len(kept) == 1 and dropped["repeat"] == 1


def test_walk_mode():
    dev = "icloud:tl4"
    db.upsert_device(dev, "icloud", "P4", owner="O4")
    t = _stay(dev, T0, HOME, 15)
    far = (HOME[0] + 0.009, HOME[1])                        # 1 km in 12 min = 5 km/h
    t = _move(dev, t, HOME, far, 12)
    t = _stay(dev, t + 60, far, 15)
    mv = [s for s in tl.build(dev, T0, t)["segments"] if s["type"] == "move"][0]
    assert mv["legs"][0]["mode"] == "walk", mv["legs"]


def test_overrides_not_stop_and_label():
    a, b = _day("icloud:tl5", short_stop_min=6)
    res = tl.build("icloud:tl5", a, b)
    mid = [s for s in res["segments"] if s["type"] == "stop"][1]
    db.x("INSERT INTO timeline_overrides(device_id,start,end,action,value,note,created) VALUES(?,?,?,?,?,?,?)",
         ("icloud:tl5", mid["start"], mid["end"], "label", "Grandma's", "", time.time()))
    mid2 = [s for s in tl.build("icloud:tl5", a, b)["segments"] if s["type"] == "stop"][1]
    assert mid2["place"]["name"] == "Grandma's" and mid2["place"]["method"] == "set_by_hand"
    db.x("INSERT INTO timeline_overrides(device_id,start,end,action,value,note,created) VALUES(?,?,?,?,?,?,?)",
         ("icloud:tl5", mid["start"], mid["end"], "not_stop", None, "", time.time()))
    assert len([s for s in tl.build("icloud:tl5", a, b)["segments"] if s["type"] == "stop"]) == 2


def test_runs_stored_cached_and_recomputed_when_points_change():
    a, b = _day("icloud:tl6")
    r1 = tl.run("icloud:tl6", a, b)
    r2 = tl.run("icloud:tl6", a, b)
    assert not r1["cached"] and r2["cached"] and r2["run_id"] == r1["run_id"]
    assert tl.stored_run(r1["run_id"])["summary"] == r1["summary"]
    db.add_point("icloud:tl6", b - 5, HOME[0], HOME[1], acc=5, kind="GPS")
    r3 = tl.run("icloud:tl6", a, b)
    assert not r3["cached"] and r3["run_id"] != r1["run_id"]
    r4 = tl.run("icloud:tl6", a, b, {"min_stop_seconds": 300})   # other settings = another run
    assert r4["run_id"] not in (r1["run_id"], r3["run_id"])
    assert len(tl.list_runs("icloud:tl6")) == 3                   # all kept


def test_live_runs_replace_each_other():
    dev = "icloud:tl7"
    db.upsert_device(dev, "icloud", "P7", owner="O7")
    now = time.time()
    _stay(dev, now - 3600, HOME, 55)
    tl.run(dev, now - 7200, now)
    tl.run(dev, now - 7100, now + 1)
    rows = db.q("SELECT live FROM timeline_runs WHERE device_id=?", (dev,))
    assert rows == [{"live": 1}]
    long = tl.run(dev, now - 9 * 86400, now + 2)   # a long window is made of stored whole days...
    assert len(long["parts"]) >= 9
    days = db.q("SELECT t0, t1, live FROM timeline_runs WHERE device_id=? ORDER BY t0", (dev,))
    assert sum(1 for d in days if not d["live"]) >= 8 and any(d["t1"] - d["t0"] < 4 * 3600 for d in days)
    again = tl.run(dev, now - 9 * 86400 + 60, now + 3)   # ...so a slid window reuses the finished days
    assert sum(1 for x in again["parts"] if x in long["parts"]) >= 8


def test_collapse_roads_names_distances_and_direction():
    # three edges: a car-park aisle, then CA 73 northbound (2 edges), then a short link, then Fairview Rd
    import math
    shape_pts = [(33.60, -117.80), (33.601, -117.80), (33.63, -117.84), (33.66, -117.87), (33.661, -117.871),
                 (33.68, -117.88)]

    def enc(pts):
        out, plat, plon = [], 0, 0
        for la, lo in pts:
            for v, prev in ((round(la * 1e6), plat), (round(lo * 1e6), plon)):
                d = v - prev
                d = ~(d << 1) if d < 0 else d << 1
                while d >= 0x20:
                    out.append(chr((0x20 | (d & 0x1F)) + 63))
                    d >>= 5
                out.append(chr(d + 63))
            plat, plon = round(la * 1e6), round(lo * 1e6)
        return "".join(out)
    assert all(math.isclose(a[0], b[0]) for a, b in zip(tl.decode_polyline6(enc(shape_pts)), shape_pts))
    resp = {"shape": enc(shape_pts), "edges": [
        {"names": [], "use": "parking_aisle", "length": 0.05, "road_class": "service_other", "begin_shape_index": 0, "end_shape_index": 1},
        {"names": ["CA 73", "San Joaquin Hills Toll Road"], "length": 5.0, "road_class": "motorway", "begin_shape_index": 1, "end_shape_index": 2},
        {"names": ["CA 73"], "length": 4.5, "road_class": "motorway", "begin_shape_index": 2, "end_shape_index": 3},
        {"names": ["Link"], "length": 0.1, "road_class": "secondary", "begin_shape_index": 3, "end_shape_index": 4},
        {"names": ["Fairview Road"], "length": 2.0, "road_class": "primary", "begin_shape_index": 4, "end_shape_index": 5}],
        "matched_points": [
            {"type": "matched", "edge_index": 0, "distance_along_edge": 0.2, "distance_from_trace_point": 3},
            {"type": "matched", "edge_index": 1, "distance_along_edge": 0.5, "distance_from_trace_point": 4},
            {"type": "matched", "edge_index": 1, "distance_along_edge": 0.9, "distance_from_trace_point": 6},
            {"type": "matched", "edge_index": 2, "distance_along_edge": 0.5, "distance_from_trace_point": 5},
            {"type": "matched", "edge_index": 4, "distance_along_edge": 0.5, "distance_from_trace_point": 5}]}
    pts = [{"lat": la, "lon": lo, "acc": 5} for la, lo in shape_pts[:5]]
    out = tl.collapse_roads(resp, pts, tl.DEFAULTS)
    names = [r["road"] for r in out["roads"]]
    assert names == ["CA-73 N", "Fairview Rd"], names
    assert 9_000 < out["roads"][0]["distance_m"] < 10_000
    assert out["roads"][0]["confidence"] == "high"
    assert out["roads"][1]["confidence"] == "medium"        # one fix on it


def test_ramps_fold_toll_and_name_variants_merge():
    E = lambda names, km, cls="primary", use="road", toll=False: {"names": names, "length": km, "road_class": cls,
                                                                  "use": use, "toll": toll}
    edges = [E(["La Paz Road"], 1.0), E([], 0.8, "motorway", "ramp"), E(["CA 73 Toll"], 5.0, "motorway", toll=True),
             E([], 0.7, "motorway", "ramp"), E(["CA 73"], 4.0, "motorway"), E(["Fairview Road"], 0.5),
             E(["South Fairview Street"], 3.5)]
    for i, e in enumerate(edges):
        e["begin_shape_index"], e["end_shape_index"] = 0, 0
    mps = [{"type": "matched", "edge_index": i, "distance_along_edge": 0.5, "distance_from_trace_point": 3}
           for i in (0, 0, 2, 2, 4, 4, 6, 6)]
    mps[0]["distance_along_edge"], mps[-1]["distance_along_edge"] = 0.0, 1.0
    out = tl.collapse_roads({"edges": edges, "matched_points": mps}, [{"lat": 0, "lon": 0, "acc": 5}] * 8, tl.DEFAULTS)
    assert [r["road"] for r in out["roads"]] == ["La Paz Rd", "CA-73 (toll)", "S Fairview St"], out["roads"]
    assert abs(out["roads"][1]["distance_m"] - 10_500) < 10     # both ramps + both CA-73 pieces
    assert abs(out["roads"][2]["distance_m"] - 4_000) < 10


def _osm_fixture():
    tl.OSM_DIR.mkdir(parents=True, exist_ok=True)
    f = tl.OSM_DIR / "test.sqlite"
    if f.exists():
        f.unlink()
    c = sqlite3.connect(f)
    c.executescript("""
CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE poi(id INTEGER PRIMARY KEY, osm TEXT, name TEXT, cat TEXT, addr TEXT, lat REAL, lon REAL, size REAL);
CREATE VIRTUAL TABLE poi_idx USING rtree(id, lat0, lat1, lon0, lon1);
CREATE TABLE addr(id INTEGER PRIMARY KEY, addr TEXT, lat REAL, lon REAL);
CREATE VIRTUAL TABLE addr_idx USING rtree(id, lat0, lat1, lon0, lon1);
CREATE TABLE rail(id INTEGER PRIMARY KEY, way INTEGER, kind TEXT, name TEXT, lines TEXT, lat1 REAL, lon1 REAL, lat2 REAL, lon2 REAL);
CREATE VIRTUAL TABLE rail_idx USING rtree(id, lat0, lat1, lon0, lon1);
CREATE TABLE station(id INTEGER PRIMARY KEY, name TEXT, kind TEXT, lat REAL, lon REAL, lines TEXT);
CREATE VIRTUAL TABLE station_idx USING rtree(id, lat0, lat1, lon0, lon1);
INSERT INTO meta VALUES('source','test');
""")
    rows = [(1, "Chicken Place", "amenity=fast_food", "1 Main St", SHOP[0] + 0.0002, SHOP[1], 0),
            (2, "Big Mall", "shop=mall", None, SHOP[0], SHOP[1], 300),
            (3, "Car Park", "amenity=parking", None, SHOP[0], SHOP[1] + 0.0001, 40)]
    for r in rows:
        c.execute("INSERT INTO poi VALUES(?,?,?,?,?,?,?,?)", (r[0], "n%d" % r[0], *r[1:]))
        c.execute("INSERT INTO poi_idx VALUES(?,?,?,?,?)", (r[0], r[4] - r[6] / 1e5, r[4] + r[6] / 1e5,
                                                           r[5] - r[6] / 1e5, r[5] + r[6] / 1e5))
    c.execute("INSERT INTO addr VALUES(1,'9 Side St',?,?)", (HOME[0] + 0.01, HOME[1]))
    c.execute("INSERT INTO addr_idx VALUES(1,?,?,?,?)", (HOME[0] + 0.01,) * 2 + (HOME[1],) * 2)
    c.commit()
    c.close()
    return f


def test_poi_beats_mall_and_parking_then_address_fallback():
    f = _osm_fixture()
    try:
        lab = tl.label_place(SHOP[0], SHOP[1], 8, [], tl.DEFAULTS)
        assert lab["method"] == "business" and lab["name"] == "Chicken Place", lab
        assert {a["name"] for a in lab["alternatives"]} >= {"Big Mall"}
        lab = tl.label_place(HOME[0] + 0.0101, HOME[1], 8, [], tl.DEFAULTS)
        assert lab["method"] == "address" and lab["name"] == "9 Side St"
        lab = tl.label_place(0.5, 0.5, 8, [], tl.DEFAULTS)
        assert lab["method"] == "coordinates" and lab["confidence"] == "low"
    finally:
        f.unlink()


def test_fresher_overture_name_beats_stale_osm():
    f = _osm_fixture()
    o = tl.OSM_DIR / "overture-test.sqlite"
    c = sqlite3.connect(o)
    c.executescript("""CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT); INSERT INTO meta VALUES('source','overture-places');
CREATE TABLE poi(id INTEGER PRIMARY KEY, osm TEXT, name TEXT, cat TEXT, addr TEXT, lat REAL, lon REAL, size REAL,
                 src TEXT, conf REAL, updated TEXT);
CREATE VIRTUAL TABLE poi_idx USING rtree(id, lat0, lat1, lon0, lon1);""")
    # the OSM 'Chicken Place' is still listed but weakly (it closed); a new shop took the unit
    for i, (name, conf, dlat) in enumerate((("Chicken Place", 0.5, 0.0002), ("Fresh Wings", 0.99, 0.00025)), 1):
        la = SHOP[0] + dlat
        c.execute("INSERT INTO poi VALUES(?,?,?,?,?,?,?,?,?,?,?)", (i, "o%d" % i, name, "overture=fast_food_restaurant",
                                                                  "1 Main St", la, SHOP[1], 0, "overture", conf, "2026-11-01"))
        c.execute("INSERT INTO poi_idx VALUES(?,?,?,?,?)", (i, la, la, SHOP[1], SHOP[1]))
    c.commit(); c.close()
    try:
        lab = tl.label_place(SHOP[0], SHOP[1], 8, [], tl.DEFAULTS, stop_s=600)
        assert lab["name"] == "Fresh Wings", lab
        chicken = next(a for a in lab["alternatives"] if a["name"] == "Chicken Place")
        assert sorted(chicken["sources"]) == ["osm", "overture"]      # one business, two sources
    finally:
        f.unlink(); o.unlink()


def test_rail_fit_follows_the_identified_line():
    f = _osm_fixture()
    c = sqlite3.connect(f)
    # two parallel east-west lines 60 m apart, 5 km long, in 50 m segments; the fixes wobble between
    rid = 0
    for name, dlat in (("Rapid", 0.0), ("Local", 0.00054)):
        for k in range(100):
            lo1, lo2 = -122.40 + k * 0.00057, -122.40 + (k + 1) * 0.00057
            rid += 1
            c.execute("INSERT INTO rail VALUES(?,?,?,?,?,?,?,?,?)", (rid, rid, "rail", name, name, 37.80 + dlat, lo1,
                                                                   37.80 + dlat, lo2))
            c.execute("INSERT INTO rail_idx VALUES(?,?,?,?,?)", (rid, 37.80 + dlat, 37.80 + dlat, lo1, lo2))
    c.commit(); c.close()
    try:
        pts = [{"lat": 37.80 + (0.0004 if k % 2 else -0.0001), "lon": -122.40 + k * 0.0057, "acc": 40, "rough": False}
               for k in range(11)]
        r = tl.rail_fit(pts, "Rapid", tl.DEFAULTS)
        assert not r.get("error"), r
        assert r["gaps"] == 0 and 4800 < r["distance_m"] < 5200, r            # along the line, no zigzag
        assert all(abs(la - 37.80) < 1e-6 for la, lo in r["geometry"]), "stayed on the Rapid tracks"
    finally:
        f.unlink()


def test_rail_fit_never_runs_past_the_last_fix_and_back():
    f = _osm_fixture()
    c = sqlite3.connect(f)
    # one line, two tracks 20 m apart, joined only by a crossover 1 km beyond where the ride ends;
    # the last fix sits nearer the far track, so 'nearest track' alone would run on and come back
    rid = 0
    def seg(la1, lo1, la2, lo2):
        nonlocal rid
        rid += 1
        c.execute("INSERT INTO rail VALUES(?,?,?,?,?,?,?,?,?)", (rid, rid, "rail", "L", "L", la1, lo1, la2, lo2))
        c.execute("INSERT INTO rail_idx VALUES(?,?,?,?,?)", (rid, min(la1, la2), max(la1, la2), min(lo1, lo2), max(lo1, lo2)))
    for dlat in (0.0, 0.00018):
        for k in range(80):
            seg(37.80 + dlat, -122.40 + k * 0.00057, 37.80 + dlat, -122.40 + (k + 1) * 0.00057)
    seg(37.80, -122.40 + 80 * 0.00057, 37.80018, -122.40 + 80 * 0.00057)     # crossover at the far end
    c.commit(); c.close()
    try:
        pts = [{"lat": 37.80, "lon": -122.40 + k * 0.0004, "acc": 10, "rough": False} for k in range(9)]
        pts.append({"lat": 37.80014, "lon": -122.40 + 9 * 0.0004, "acc": 10, "rough": False})   # leans to track 2
        r = tl.rail_fit(pts, "L", tl.DEFAULTS)
        assert not r.get("error"), r
        end_lon = max(lo for la, lo in r["geometry"])
        assert end_lon < -122.40 + 10 * 0.0004 + 0.0002, "ran past the last fix"
        assert r["distance_m"] < 450, r["distance_m"]
    finally:
        f.unlink()


def test_resolve_person_prefers_phone():
    db.upsert_device("icloud:rp-pad", "icloud", "Pad", owner="Res Person", device_class="iPad")
    db.upsert_device("icloud:rp-phone", "icloud", "Phone", owner="Res Person", device_class="iPhone")
    for k in range(5):
        db.add_point("icloud:rp-pad", T0 + k, 1, 1 + k * 1e-3)
    db.add_point("icloud:rp-phone", T0, 1, 1)
    dev, owner, others = tl.resolve(person="res person", t0=T0 - 10, t1=T0 + 10)
    assert dev == "icloud:rp-phone" and owner == "Res Person" and others == ["icloud:rp-pad"]


def test_accessory_mirroring_the_phone_is_not_notable():
    a, b = _day("icloud:mir", short_stop_min=6)
    db.upsert_device("icloud:mir-pods", "icloud", "Pods", owner="Owner icloud:mir", device_class="Accessory")
    # Find My reports the pods at the phone: copy the phone's fixes up to the short stop
    stop_end = T0 + 30 * 60 + 5 * 60 + 6 * 60
    for r in db.q("SELECT ts,lat,lon,acc FROM points WHERE device_id='icloud:mir' AND ts<=?", (stop_end,)):
        db.add_point("icloud:mir-pods", r["ts"], r["lat"], r["lon"], acc=r["acc"])
    res = tl.build("icloud:mir", a, b, owner="Owner icloud:mir")
    assert not any(s.get("notable") for s in res["segments"])


def test_cardinal_rules():
    assert tl._cardinal("CA-73", 33.6, -117.8, 33.7, -117.9) == "N"
    assert tl._cardinal("I-10", 34, -118, 34, -117) == "E"
    assert tl._cardinal("CA-91", 33.9, -117.5, 33.85, -117.9) == "W"   # odd but signed E/W
    assert tl._cardinal("Fairview Road", 0, 0, 1, 1) is None
    assert tl._pretty_ref("SR 73") == "CA-73" and tl._pretty_ref("I 405") == "I-405"


def test_same_business_with_a_real_walk_between_stays_two_stops():
    """Two stops inside one big outline (a golf course) with a 0.8 mi walk between: not one visit."""
    course = {"name": "Golf Course", "method": "business", "confidence": "high"}

    def stop(t0, t1, c):
        return {"type": "stop", "start": t0, "end": t1, "points": 5, "centroid": c, "place": dict(course),
                "reasons": [], "sources": {"GPS": 5}}

    def move(t0, t1, dist, straight):
        return {"type": "move", "start": t0, "end": t1, "points": 17, "distance_m": dist,
                "straight_line_m": straight}
    a, b = (33.59861, -117.73056), (33.5993, -117.7281)          # ~240 m apart
    walked = [stop(0, 240, a), move(240, 1260, 1290, 240), stop(1260, 1680, b)]
    assert [s["type"] for s in tl._merge_same_place(walked, tl.DEFAULTS)] == ["stop", "move", "stop"]
    near = (33.59870, -117.73050)                                   # ~12 m: split by jitter
    jitter = [stop(0, 240, a), move(240, 400, 40, 12), stop(400, 900, near)]
    out = tl._merge_same_place(jitter, tl.DEFAULTS)
    assert len(out) == 1 and out[0]["end"] == 900



def test_red_light_between_driving_and_slow_driving_stays_one_drive():
    """Drive, sit 80 s at a light, then crawl round a pickup loop: one drive, not car/walk/unknown
    (the slow part was left unmatched and drawn as straight lines)."""
    pts, t, lat = [], T0, 33.59
    def fix(dlat, dt_):
        nonlocal t, lat
        t += dt_; lat += dlat
        pts.append({"ts": t, "lat": lat, "lon": -117.72, "acc": 8, "rough": False})
    fix(0, 0)
    for _ in range(5):
        fix(-0.006, 60)          # ~670 m/min, 40 km/h
    for _ in range(2):
        fix(0.00001, 40)         # stopped at the light
    for _ in range(5):
        fix(0.0019, 60)          # ~210 m/min, 13 km/h: slow for a car, fast for a walk
    runs = tl.split_modes(pts, tl.DEFAULTS)
    assert [r["cls"] for r in runs] == ["vehicle"], [r["cls"] for r in runs]
    # a real walk after parking (longer than min_walk_run_s) still splits
    pts2 = pts[:6] + [{**pts[5], "ts": pts[5]["ts"] + 60 * k, "lat": pts[5]["lat"] + 0.0007 * k} for k in range(1, 6)]
    assert [r["cls"] for r in tl.split_modes(pts2, tl.DEFAULTS)] == ["vehicle", "walk"]


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
            print("ok", k)
