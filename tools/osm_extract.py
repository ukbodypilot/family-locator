#!/usr/bin/env python3
"""Build the local place/rail lookup that the timeline uses, from an OSM extract (.osm.pbf).

    python tools/osm_extract.py socal-latest.osm.pbf data/osm/socal.sqlite

Needs pyosmium (`pip install osmium`). Run it on a spare machine if the box that hosts
family-locator is in a living space: a regional extract takes a few minutes of every core.
The output is a single SQLite file, copied to data/osm/; the timeline reads every *.sqlite there.

Tables (each with an R-tree on its bounding box):
  poi      named shops, restaurants, schools, parks... (nodes and areas; areas keep their size)
  rail     railway segments (rail, light rail, subway, tram) with the lines that use them
  station  railway stations and halts, with the lines that stop there
  addr     street addresses (house number + street), the label of last resort

Data (c) OpenStreetMap contributors, ODbL.
"""

from __future__ import annotations

import math
import sqlite3
import sys
import time
from collections import defaultdict

import osmium

POI_KEYS = ("amenity", "shop", "leisure", "tourism", "office", "craft", "healthcare", "sport",
            "historic", "man_made", "aeroway", "building")
SKIP = {  # named, but never what someone means by "where they stopped"
    "amenity": {"bench", "waste_basket", "bicycle_parking", "parking_space", "vending_machine",
                "post_box", "telephone", "drinking_water", "recycling", "shelter", "parking_entrance",
                "charging_station", "atm", "toilets", "fountain", "clock", "loading_dock"},
    "man_made": {"pole", "mast", "tower", "pipeline", "street_cabinet", "manhole", "survey_point",
                 "water_tower", "storage_tank", "antenna", "flagpole", "monitoring_station"},
    "building": {"yes", "house", "residential", "garage", "garages", "roof", "shed", "apartments",
                 "detached", "semidetached_house", "terrace", "hut", "carport", "construction"},
}
RAIL = {"rail", "light_rail", "subway", "tram", "narrow_gauge", "monorail", "funicular"}
RAIL_ROUTES = {"train", "light_rail", "subway", "tram", "railway", "monorail"}


def _name(tags) -> str | None:
    """English name where OSM has one (Japan, ...), else the local name."""
    return tags.get("name:en") or tags.get("name") or tags.get("brand:en") or tags.get("brand")


def _category(tags) -> tuple[str, str] | None:
    for k in POI_KEYS:
        v = tags.get(k)
        if v and v not in SKIP.get(k, ()) and v != "no":
            return k, v
    return None


def _addr(tags) -> str | None:
    hn, st = tags.get("addr:housenumber"), tags.get("addr:street")
    city = tags.get("addr:city")
    s = " ".join(x for x in (hn, st) if x)
    if city:
        s = f"{s}, {city}" if s else city
    return s or None


class Pass1(osmium.SimpleHandler):
    """Relations first: which rail ways belong to which named lines."""

    def __init__(self):
        super().__init__()
        self.way_lines: dict[int, set[str]] = defaultdict(set)
        self.stop_lines: dict[int, set[str]] = defaultdict(set)  # node id -> lines

    def relation(self, r):
        if r.tags.get("type") != "route" or r.tags.get("route") not in RAIL_ROUTES:
            return
        name = _name(r.tags) or r.tags.get("ref")
        if not name:
            return
        for m in r.members:
            if m.type == "w":
                self.way_lines[m.ref].add(name)
            elif m.type == "n":
                self.stop_lines[m.ref].add(name)


class Pass2(osmium.SimpleHandler):
    def __init__(self, out: sqlite3.Connection, p1: Pass1):
        super().__init__()
        self.c, self.p1 = out, p1
        self.n = defaultdict(int)

    def _poi(self, oid, tags, lat, lon, size):
        cat = _category(tags)
        name = _name(tags)
        if not cat or not name:
            return
        cur = self.c.execute("INSERT INTO poi(osm,name,cat,addr,lat,lon,size) VALUES(?,?,?,?,?,?,?)",
                             (oid, name, f"{cat[0]}={cat[1]}", _addr(tags), lat, lon, size))
        self.c.execute("INSERT INTO poi_idx VALUES(?,?,?,?,?)", (cur.lastrowid, lat, lat, lon, lon))
        self.n["poi"] += 1

    def _station(self, oid, tags, lat, lon):
        rw, pt = tags.get("railway"), tags.get("public_transport")
        if rw not in ("station", "halt", "tram_stop") and not (pt == "station" and tags.get("train") == "yes"):
            return
        name = _name(tags)
        if not name:
            return
        lines = ";".join(sorted(self.p1.stop_lines.get(oid, ()))) or None
        cur = self.c.execute("INSERT INTO station(name,kind,lat,lon,lines) VALUES(?,?,?,?,?)",
                             (name, rw or pt, lat, lon, lines))
        self.c.execute("INSERT INTO station_idx VALUES(?,?,?,?,?)", (cur.lastrowid, lat, lat, lon, lon))
        self.n["station"] += 1

    def _address(self, tags, lat, lon):
        if tags.get("addr:housenumber") and tags.get("addr:street"):
            cur = self.c.execute("INSERT INTO addr(addr,lat,lon) VALUES(?,?,?)", (_addr(tags), lat, lon))
            self.c.execute("INSERT INTO addr_idx VALUES(?,?,?,?,?)", (cur.lastrowid, lat, lat, lon, lon))
            self.n["addr"] += 1

    def node(self, n):
        if not n.tags:
            return
        lat, lon = n.location.lat, n.location.lon
        self._station(n.id, n.tags, lat, lon)
        self._poi(f"n{n.id}", n.tags, lat, lon, 0.0)
        self._address(n.tags, lat, lon)

    def way(self, w):
        rw = w.tags.get("railway")
        if rw in RAIL and w.tags.get("service") not in ("yard", "siding", "spur"):
            lines = ";".join(sorted(self.p1.way_lines.get(w.id, ()))) or None
            name = _name(w.tags)
            try:
                pts = [(nd.location.lat, nd.location.lon) for nd in w.nodes]
            except osmium.InvalidLocationError:
                return
            for (a, b), (c, d) in zip(pts, pts[1:]):
                cur = self.c.execute("INSERT INTO rail(way,kind,name,lines,lat1,lon1,lat2,lon2) "
                                     "VALUES(?,?,?,?,?,?,?,?)", (w.id, rw, name, lines, a, b, c, d))
                self.c.execute("INSERT INTO rail_idx VALUES(?,?,?,?,?)",
                               (cur.lastrowid, min(a, c), max(a, c), min(b, d), max(b, d)))
                self.n["rail_seg"] += 1

    def area(self, a):
        tags = a.tags
        named = _category(tags) and _name(tags)
        if not named and not (tags.get("addr:housenumber") and tags.get("addr:street")):
            return
        lats, lons = [], []
        try:
            for ring in a.outer_rings():
                for nd in ring:
                    lats.append(nd.lat)
                    lons.append(nd.lon)
        except osmium.InvalidLocationError:
            return
        if not lats:
            return
        la0, la1, lo0, lo1 = min(lats), max(lats), min(lons), max(lons)
        lat, lon = (la0 + la1) / 2, (lo0 + lo1) / 2
        # half the bounding-box diagonal, metres: how far inside the place a point can be
        dy = (la1 - la0) * 111_320
        dx = (lo1 - lo0) * 111_320 * math.cos(math.radians(lat))
        size = 0.5 * math.hypot(dx, dy)
        if not named:
            self._address(tags, lat, lon)
            return
        oid = f"{'w' if a.from_way() else 'r'}{a.orig_id()}"
        cur = self.c.execute("INSERT INTO poi(osm,name,cat,addr,lat,lon,size) VALUES(?,?,?,?,?,?,?)",
                             (oid, _name(tags),
                              "{}={}".format(*_category(tags)), _addr(tags), lat, lon, size))
        self.c.execute("INSERT INTO poi_idx VALUES(?,?,?,?,?)", (cur.lastrowid, la0, la1, lo0, lo1))
        self.n["poi_area"] += 1


SCHEMA = """
CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE poi(id INTEGER PRIMARY KEY, osm TEXT, name TEXT, cat TEXT, addr TEXT, lat REAL, lon REAL, size REAL);
CREATE VIRTUAL TABLE poi_idx USING rtree(id, lat0, lat1, lon0, lon1);
CREATE TABLE rail(id INTEGER PRIMARY KEY, way INTEGER, kind TEXT, name TEXT, lines TEXT,
                  lat1 REAL, lon1 REAL, lat2 REAL, lon2 REAL);
CREATE VIRTUAL TABLE rail_idx USING rtree(id, lat0, lat1, lon0, lon1);
CREATE TABLE addr(id INTEGER PRIMARY KEY, addr TEXT, lat REAL, lon REAL);
CREATE VIRTUAL TABLE addr_idx USING rtree(id, lat0, lat1, lon0, lon1);
CREATE TABLE station(id INTEGER PRIMARY KEY, name TEXT, kind TEXT, lat REAL, lon REAL, lines TEXT);
CREATE VIRTUAL TABLE station_idx USING rtree(id, lat0, lat1, lon0, lon1);
"""


def main(src: str, dst: str) -> None:
    t = time.time()
    out = sqlite3.connect(dst)
    out.executescript(SCHEMA)
    p1 = Pass1()
    p1.apply_file(src)
    print(f"relations: {len(p1.way_lines)} rail ways on named lines ({time.time() - t:.0f} s)", flush=True)
    p2 = Pass2(out, p1)
    p2.apply_file(src, locations=True, idx="flex_mem")
    hdr = osmium.io.Reader(src, osmium.osm.osm_entity_bits.NOTHING).header()
    ts = hdr.get("osmosis_replication_timestamp") or ""
    out.executemany("INSERT INTO meta VALUES(?,?)", [
        ("source", src.rsplit("/", 1)[-1]), ("osm_timestamp", ts),
        ("built", time.strftime("%Y-%m-%dT%H:%M:%S")),
        ("counts", repr(dict(p2.n)))])
    out.commit()
    out.execute("VACUUM")
    out.close()
    print(f"done in {time.time() - t:.0f} s: {dict(p2.n)}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
