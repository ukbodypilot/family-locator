#!/usr/bin/env python3
"""Build a local place lookup from Overture Maps Places, a second, fresher source of business names
for the timeline (OpenStreetMap's shop and restaurant names can lag years behind).

    python tools/overture_extract.py --bbox -121.0,32.5,-114.1,35.8 data/osm/overture-socal.sqlite

Needs duckdb (`pip install duckdb`; its wheels need a CPU with AVX2). Reads only the places in the
box straight from Overture's public S3 bucket: no account, nothing about you is sent. The output goes
in data/osm/ next to the OSM extract; the timeline uses every *.sqlite there.

Places Overture marks as closed are left out. Each place keeps Overture's confidence and the newest
update time of its sources, which the timeline uses to prefer a fresh name over a stale one.

Data: Overture Maps Foundation, CDLA-Permissive-2.0 / ODbL (per source; see overturemaps.org).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import time
import urllib.request

STAC = "https://stac.overturemaps.org/catalog.json"
SCHEMA = """
CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE poi(id INTEGER PRIMARY KEY, osm TEXT, name TEXT, cat TEXT, addr TEXT, lat REAL, lon REAL, size REAL,
                 src TEXT, conf REAL, updated TEXT);
CREATE VIRTUAL TABLE poi_idx USING rtree(id, lat0, lat1, lon0, lon1);
"""


def latest_release() -> str:
    with urllib.request.urlopen(STAC, timeout=30) as r:
        return json.load(r)["latest"]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bbox", required=True, help="xmin,ymin,xmax,ymax (lon,lat,lon,lat)")
    ap.add_argument("--release", default="", help="Overture release (default: the latest)")
    ap.add_argument("--min-confidence", type=float, default=0.4)
    ap.add_argument("out")
    a = ap.parse_args()
    import duckdb

    x0, y0, x1, y1 = (float(v) for v in a.bbox.split(","))
    rel = a.release or latest_release()
    src = f"s3://overturemaps-us-west-2/release/{rel}/theme=places/type=place/*.parquet"
    t = time.time()
    c = duckdb.connect()
    c.execute("INSTALL httpfs; LOAD httpfs; SET s3_region='us-west-2';")
    rows = c.execute(f"""
        SELECT id, COALESCE(names.common['en'], names."primary") AS name,
               COALESCE(basic_category, taxonomy."primary") AS cat,
               addresses[1].freeform AS street, addresses[1].locality AS town,
               (bbox.ymin + bbox.ymax) / 2 AS lat, (bbox.xmin + bbox.xmax) / 2 AS lon,
               confidence, operating_status,
               list_max(list_transform(sources, lambda s: s.update_time)) AS updated
        FROM read_parquet('{src}')
        WHERE bbox.xmin <= ? AND bbox.xmax >= ? AND bbox.ymin <= ? AND bbox.ymax >= ?
          AND names."primary" IS NOT NULL AND confidence >= ?
          AND COALESCE(operating_status, 'open') NOT IN ('permanently_closed', 'closed')
    """, [x1, x0, y1, y0, a.min_confidence]).fetchall()
    print(f"{len(rows)} places from Overture {rel} in {time.time() - t:.0f} s", flush=True)

    out = sqlite3.connect(a.out)
    out.executescript(SCHEMA)
    for pid, name, cat, street, town, lat, lon, conf, status, updated in rows:
        addr = ", ".join(x for x in (street, town) if x) or None
        cur = out.execute("INSERT INTO poi(osm,name,cat,addr,lat,lon,size,src,conf,updated) VALUES(?,?,?,?,?,?,?,?,?,?)",
                          (pid, name, f"overture={cat or 'place'}", addr, lat, lon, 0.0, "overture", conf,
                           (updated or "")[:10] or None))
        out.execute("INSERT INTO poi_idx VALUES(?,?,?,?,?)", (cur.lastrowid, lat, lat, lon, lon))
    out.executemany("INSERT INTO meta VALUES(?,?)", [
        ("source", "overture-places"), ("release", rel), ("osm_timestamp", rel[:10]),
        ("bbox", a.bbox), ("built", time.strftime("%Y-%m-%dT%H:%M:%S")), ("counts", repr({"poi": len(rows)}))])
    out.commit()
    out.execute("VACUUM")
    out.close()
    print(f"done in {time.time() - t:.0f} s -> {a.out}")


if __name__ == "__main__":
    main()
