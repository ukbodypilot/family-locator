# Timeline

The timeline turns a device's (or a person's) raw fixes into a story: **stops** with names, and the
**travel** between them with mode, roads and distances.

```
Alex, Sat 14 Nov 12:00–18:00: At Home until 13:05. 13:05–13:31 Drove 31.2 mi via Guerrero St 0.6 mi →
I-280 S 27.9 mi → Sand Hill Rd 1.9 mi (max 68 mph). Stanford Shopping Center 13:34–13:41 (7 min).
13:41–13:52 Walked 0.6 mi. Coupa Café (cafe, 538 Ramona St) 13:52–14:30 (38 min). …
```

It is computed from the stored fixes, which it never changes, and everything it uses is local: no
device position is sent to an outside service.

On the map this is the layer **Timeline: routes by mode + stops**, on by default: each person's route,
matched to the road network and coloured by mode (car blue, walk green, train orange, unknown grey,
dashed where it is uncertain or not matched), and a marker per stop. Click a line or stop for the details.

The API is `GET /api/timeline?person=<name>&start=&end=` (or `device=`, `hours=`); the radio gateway's
connector exposes it to Claude as `family_timeline`.

## What it works out

**Stops.** Not a dwell-time rule: a stop is a run of fixes that stay within a radius scaled by their
accuracy (35 m + the accuracy), for at least `min_stop_seconds` (2 min), so a 5-minute stop for a
coffee is found. One stray fix that comes straight back does not end a stop; slow fixes close by just
before or after (walking from the car, round the shop) belong to it; two stops at the same spot split
by jitter become one. Tight Wi-Fi fixes count as evidence of being indoors.

**Place names**, in this order, and the result says which method made it:

1. a saved place (geofence) the stop is inside;
2. the most likely named business from the local OpenStreetMap and Overture extracts, within the
   fix accuracy (a shop beats the mall it is in, both beat the car park, a confident current name beats
   a stale one), with the runners-up listed and "or nearby ..." when it can't tell adjacent units apart;
3. the nearest street address from the extract; then the nearest named road; then coordinates.

**Travel** is cut into runs of one mode from the speeds between fixes: walk (under 7 km/h), vehicle
(over 25 km/h), and in between "unknown" (bike, a run, or slow traffic). Slow stretches and short pauses (a red light, under
3 min) between driving count as part of the drive. A vehicle run is a **train** when
most of its fixes lie on a railway and it stops only at stations (or goes faster than any road); the line
and stations come from the extract. Without map data for the area it says "car or train", not a guess.
A train leg is then fitted to the railway: the route runs along the identified line's tracks from the
first fix to the last (a parallel local line or subway doesn't pull it sideways), with a waypoint only
where good fixes show it took another branch; its distance is measured along the rails. Track pieces
that don't share a node (at stations, or where two regional extracts meet) are joined when within 30 m.

**Roads.** Car and walk runs are map-matched with [Valhalla](https://github.com/valhalla/valhalla)'s
Meili HMM matcher, which routes between fixes on the road network (Find My fixes are about a minute
apart, 2 km at freeway speed), with tight tolerances for cars and loose ones for walking. A drive left
with a "no road route" gap is matched again with a wider search radius (`car_retry_radius_m`, 50 m
against the usual 35 m), and the retry is kept only if it has fewer gaps and fits the fixes no worse. The matched
path is collapsed into named roads with the distance on each ("CA-73 N 12.0 mi → Fairview Rd 4.1 mi");
pieces under 200 m fold into their neighbours. Numbered US highways get a signed direction.

**Honesty.** Every stop, label, mode and road carries a confidence (high / medium / low) and the
reasons. Low-confidence items are flagged, never dropped: a road with no fix on it says "routed between
fixes"; a walk with rough fixes names no paths; a long unexplained gap between moving fixes is reported
as a *possible stop* with where it might have been.

**Notable.** A device of the same person that travelled with them and was last seen at one of the stops
(AirPods left at a restaurant) is called out.

## Raw and processed data are both kept

- Raw fixes stay in `points`, unchanged.
- Each timeline is stored in `timeline_runs` with the settings it used, what it saw (point count,
  newest fix) and the versions of the code, the OSM extract and the Valhalla tiles. Asking again for the
  same window with nothing changed returns the stored run. A window that reaches "now" replaces the
  previous live run for the same settings, so an open map doesn't store one per refresh. Runs are kept
  180 days. `GET /api/timeline/runs?device=` lists them; `GET /api/timeline?run=<id>` returns one.
- Every matcher reply is stored raw in `timeline_matches`, keyed by its request
  (`GET /api/timeline/match/<hash>`; each leg names its `match_request`), so re-processing reuses it.
- **Re-process** with other settings: pass any setting as a query parameter
  (`min_stop_seconds=60`, `car_search_radius_m=50`, `match=0` to ignore map matching, ...), or
  `reprocess=1` to recompute from the raw fixes. The defaults are `DEFAULTS` in `famloc/timeline.py`.
- **Corrections** that every later run honours, in `timeline_overrides`
  (`POST /api/timeline/overrides` with `device_id`, `start`, `end` (unix seconds), `action`, `value`, `note`):
  `no_match` ignores the matched roads in that interval (when the matcher got it wrong), `mode` sets
  the mode (`car`, `walk`, `train`, `unknown`), `not_stop` drops stops, `label` names a stop.

## Setting up the map data

Two pieces, both built from a [Geofabrik](https://download.geofabrik.de/) extract of your region. Build
them on a spare machine if the one running Family Locator sits in a living room: each takes several
minutes of every core.

**Places, addresses, railways and stations** (pyosmium):

```bash
pip install osmium
python tools/osm_extract.py socal-latest.osm.pbf socal.sqlite
cp socal.sqlite <family-locator>/data/osm/        # every data/osm/*.sqlite is used; add regions as files
```

**Fresher business names: Overture Maps Places** (optional, strongly recommended). OpenStreetMap's
shop and restaurant names can lag years behind (a burger place that became a chicken place). Overture
publishes a monthly, multi-source places dataset with a confidence per place and closed places marked:

```bash
pip install duckdb                     # its wheels need a CPU with AVX2
python tools/overture_extract.py --bbox -121.0,32.5,-114.1,35.8 data/osm/overture-socal.sqlite
```

It reads only the places in the box from Overture's public bucket (about 30 s for Southern California).
Both sources are then used together: the same business in both counts once; Overture's confidence
weighs in (a low-confidence name, often a closed or replaced business, loses to a confident one a unit
away); a name only OSM knows gets a light doubt. When several units fit (adjacent shops, or units of
one building by street address, whose map pins are only approximate) the label says
"X or nearby Y / Z" at low confidence instead of picking one.

**Road tiles for Valhalla** (podman or docker; the official image builds tiles from the extract):

```bash
mkdir -p ~/valhalla/custom_files && cp socal-latest.osm.pbf ~/valhalla/custom_files/
podman run --rm -it --name valhalla-build -v ~/valhalla/custom_files:/custom_files:Z \
  -e build_admins=True -e build_time_zones=True -e build_elevation=False -e serve_tiles=False \
  ghcr.io/valhalla/valhalla-scripted:latest
```

**Then let it route between fixes far apart.** Valhalla's matcher drops any pair of fixes more than
`breakage_distance` apart (2 km by default), and Find My fixes a minute apart on a freeway are 2 km
apart: in `custom_files/valhalla.json`, under `meili`, set `default.breakage_distance` to `10000` and
add `"breakage_distance"` to `customizable`. (A timeline leg whose route has gaps says so in
`route_quality.route_gaps` and falls back to fix-to-fix distance.)

Copy `~/valhalla/custom_files` (without the `.osm.pbf`) to the Family Locator machine, install
`deploy/famloc-valhalla.service` (serves it on 127.0.0.1:8002 with about 300 MB of memory) and set
`valhalla_url = "http://127.0.0.1:8002"` in `data/config.toml`. Several regions: put all the extracts in
`custom_files` before building (Valhalla builds one tile set from every `.pbf` there, e.g.
Southern California + Japan's Kanto and Kansai: about 2.3 GB, 15 minutes on 6 threads), run
`osm_extract.py` and `overture_extract.py` once per region, and copy the `.sqlite` files to `data/osm/`.
Names come out in English where the map data has them (`name:en`), else in the local language.
Times are told in the time zone of where the person was (needs `timezonefinder`).

Without Valhalla the timeline still finds stops and modes, names places from the extract, and
measures distance fix to fix; it says roads are not named. Without the extract, places come only
from saved places.

Map data © OpenStreetMap contributors, ODbL.
