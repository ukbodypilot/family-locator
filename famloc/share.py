"""Email a track: a map picture with the times on it plus a list of stops and moves.

Everything the reader needs is inside the email: pictures (one in the text, one larger to open and
zoom) and plain text. It holds no link to this server, so it works anywhere and gives nothing away
about where the server is. The only links are to Apple Maps, one per stop.
"""

from __future__ import annotations

import io
import logging
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from email.message import EmailMessage
from html import escape
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests
from PIL import Image, ImageDraw, ImageFont

from . import __version__, config

log = logging.getLogger("famloc.share")

TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
UA = f"family-locator/{__version__} (self-hosted)"
TILE_KEEP_S = 7 * 86400          # OpenStreetMap's tile policy asks for at least a week
# drawn on a light map, so darker than the page's colours for the same modes
MODE_COL = {"car": "#0b6fc2", "walk": "#2e7d32", "train": "#d84315", "vehicle": "#555555", "unknown": "#555555"}
MODE_VERB = {"car": "Drove", "walk": "Walked", "train": "Train", "vehicle": "Travelled", "unknown": "Moved"}
INK = "#1e2b3a"
AA = 2                            # lines and labels are drawn this much larger, then smoothed down


# ----------------------------------------------------------------------------- words

class Clock:
    """Times as the sender's page shows them (12/24 h), in the zone the track was made in."""

    def __init__(self, tz: str | None, hour12: bool, multi_day: bool):
        try:
            self.tz = ZoneInfo(tz) if tz else None
        except Exception:  # noqa: BLE001 - unknown zone name: the server's own zone
            self.tz = None
        self.hour12, self.multi = hour12, multi_day

    def dt(self, ts: float) -> datetime:
        return datetime.fromtimestamp(ts, self.tz) if self.tz else datetime.fromtimestamp(ts).astimezone()

    def day(self, ts: float) -> str:
        d = self.dt(ts)
        return f"{d:%a} {d.day} {d:%b}"

    def hm(self, ts: float, suffix: bool = True) -> str:
        d = self.dt(ts)
        if not self.hour12:
            return f"{d:%H:%M}"
        return f"{d.hour % 12 or 12}:{d:%M}" + (f" {d:%p}" if suffix else "")

    def at(self, ts: float) -> str:
        return (f"{self.dt(ts):%a} " if self.multi else "") + self.hm(ts)

    def span(self, a: float, b: float) -> str:
        da, db_ = self.dt(a), self.dt(b)
        if da.date() != db_.date():
            return f"{da:%a} {self.hm(a)} – {db_:%a} {self.hm(b)}"
        same = f"{da:%p}" == f"{db_:%p}"
        return (f"{da:%a} " if self.multi else "") + f"{self.hm(a, suffix=not same)}–{self.hm(b)}"


def _dur(s: float) -> str:
    m = round(s / 60)
    return f"{m} min" if m < 60 else f"{m // 60} h {m % 60} min" if m % 60 else f"{m // 60} h"


def _mi(m: float) -> str:
    return f"{m / 1609.344:.1f} mi"


def apple_maps(lat: float, lon: float, name: str) -> str:
    return "https://maps.apple.com/?" + urlencode({"ll": f"{lat:.6f},{lon:.6f}", "q": name})


# ----------------------------------------------------------------------------- what to show

def tracks(results: list[tuple[dict, dict]], a: float, b: float, hour12: bool) -> list[dict]:
    """[({display, color}, timeline result)] -> per person: numbered stops and legs inside a..b, the
    same pieces the map's timeline layer draws for that stretch of time."""
    out, n = [], 0
    for who, res in results:
        zone = res.get("timezone")
        ck = Clock(zone, hour12, False)
        ck.multi = ck.dt(a).date() != ck.dt(b).date()
        items, segs = [], res["segments"]
        for k, s in enumerate(segs):
            if s["end"] < a or s["start"] > b:
                continue
            if s["type"] == "stop":
                n += 1
                pl = s.get("place") or {}
                before = s["start"] <= a + 60 or (k == 0 and s.get("started_before_window"))
                after = s["end"] >= b - 60 or (k == len(segs) - 1 and s.get("still_there"))
                if before and after:
                    when = "the whole time"
                elif before:
                    when = f"until {ck.at(s['end'])}"
                elif after:
                    when = f"from {ck.at(s['start'])}"
                else:
                    when = ck.span(s["start"], s["end"])
                name = pl.get("name") or "Stop"
                items.append({"kind": "stop", "n": n, "name": name, "when": when, "start": max(s["start"], a),
                              "dur": "" if before or after else _dur(s["end"] - s["start"]),
                              "unsure": pl.get("confidence") == "low", "nearby": pl.get("or_nearby") or [],
                              "address": pl.get("address") or "", "ll": tuple(s["centroid"])})
                continue
            for l in s.get("legs") or []:
                if l["end"] < a or l["start"] > b:
                    continue
                raw = l.get("raw") or []
                matched = len(l.get("geometry") or []) > 1
                line = [tuple(p) for p in l["geometry"]] if matched else [(r[1], r[2]) for r in raw]
                if l.get("connect_from"):
                    line.insert(0, tuple(l["connect_from"]))
                if l.get("connect_to"):
                    line.append(tuple(l["connect_to"]))
                roads = [r["road"] for r in l.get("roads") or [] if r.get("distance_m", 0) >= 800]
                tr = l.get("train") or {}
                via = " · ".join(x for x in (tr.get("line"), tr.get("from_station") and
                                 f"{tr['from_station']} → {tr.get('to_station') or '?'}") if x) or " → ".join(roads[:6])
                items.append({"kind": "leg", "mode": l["mode"], "line": line, "start": max(l["start"], a),
                              "when": ck.span(l["start"], l["end"]), "dist": _mi(l.get("distance_m") or 0),
                              "max": round(l["max_kmh"] / 1.609344) if l.get("max_kmh") and l["mode"] != "walk" else None,
                              "via": via, "unsure": l.get("confidence") == "low" or
                              l.get("route_confidence") == "low" or not matched,
                              "fixes": [(r[0], r[1], r[2]) for r in raw if a <= r[0] <= b]})
        if items:
            out.append({"display": who["display"], "color": who["color"], "items": items, "clock": ck, "zone": zone})
    return out


# ----------------------------------------------------------------------------- map picture

FONT_FILES = ("TTF/DejaVuSans-Bold.ttf", "truetype/dejavu/DejaVuSans-Bold.ttf", "dejavu/DejaVuSans-Bold.ttf",
              "dejavu-sans-fonts/DejaVuSans-Bold.ttf")
CJK_FILES = ("noto-cjk/NotoSansCJK-Bold.ttc", "opentype/noto/NotoSansCJK-Bold.ttc",
             "google-noto-cjk/NotoSansCJK-Bold.ttc")


def _font(px: int, text: str = ""):
    files = CJK_FILES + FONT_FILES if any(ord(c) > 0x2E7F for c in text) else FONT_FILES
    for f in files:
        try:
            return ImageFont.truetype("/usr/share/fonts/" + f, px)
        except OSError:
            continue
    return ImageFont.load_default(px)


def _merc(lat: float, lon: float) -> tuple[float, float]:
    """World position, 0..1 both ways (Web Mercator)."""
    s = math.sin(math.radians(max(-85.05, min(85.05, lat))))
    return lon / 360 + 0.5, 0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)


def _tile(z: int, x: int, y: int) -> Image.Image | None:
    if not 0 <= y < 2 ** z:
        return None
    x %= 2 ** z
    f = config.DATA_DIR / "tiles" / str(z) / str(x) / f"{y}.png"
    try:
        if time.time() - f.stat().st_mtime < TILE_KEEP_S:
            return Image.open(f).convert("RGB")
    except OSError:
        pass
    try:
        r = requests.get(TILE_URL.format(z=z, x=x, y=y), headers={"User-Agent": UA}, timeout=10)
        r.raise_for_status()
        img = Image.open(io.BytesIO(r.content)).convert("RGB")
    except Exception as e:  # noqa: BLE001 - a missing tile leaves a blank square, not a failed email
        log.warning("map tile %s/%s/%s: %s", z, x, y, e)
        return None
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_bytes(r.content)
        tmp.replace(f)
    except OSError as e:
        log.warning("tile cache: %s", e)
    return img


def prune_tiles() -> None:
    """Drop cached tiles past their week."""
    root: Path = config.DATA_DIR / "tiles"
    for f in root.glob("*/*/*"):
        try:
            if time.time() - f.stat().st_mtime > TILE_KEEP_S:
                f.unlink()
        except OSError:
            pass


class Frame:
    """Fits the tracks into a picture `width` px wide, its height following the tracks' shape."""

    def __init__(self, lls: list[tuple[float, float]], width: int):
        lons = [p[1] for p in lls]
        self.wrap = max(lons) - min(lons) > 180      # across the Pacific: keep both sides together
        pts = [self._m(p) for p in lls]
        x0, x1 = min(p[0] for p in pts), max(p[0] for p in pts)
        y0, y1 = min(p[1] for p in pts), max(p[1] for p in pts)
        pad = 0.13 * width
        smallest = 1 / (256 * 2 ** 17)               # world units per px at zoom 17: no closer than that
        inner = width - 2 * pad
        self.u = max((x1 - x0) / inner, (y1 - y0) / (1.35 * width - 2 * pad), smallest * 820 / width)
        self.w = width
        self.h = int(max(0.75 * width, min(1.35 * width, (y1 - y0) / self.u + 2 * pad)))
        self.x = (x0 + x1) / 2 - self.w / 2 * self.u
        self.y = (y0 + y1) / 2 - self.h / 2 * self.u

    def _m(self, p):
        return _merc(p[0], p[1] + 360 if self.wrap and p[1] < 0 else p[1])

    def px(self, p) -> tuple[float, float]:
        x, y = self._m(p)
        return (x - self.x) / self.u, (y - self.y) / self.u

    def base(self, enlarge: float) -> tuple[Image.Image, int, int]:
        """The map under the tracks, with tiles shown about `enlarge` times their own size so street
        names can be read on a phone. -> (image, tiles missing, tiles wanted)"""
        z = max(0, min(19, round(math.log2(1 / (self.u * 256 * enlarge)))))
        t = 1 / 2 ** z                               # one tile, in world units
        xs = range(math.floor(self.x / t), math.floor((self.x + self.w * self.u) / t) + 1)
        ys = range(math.floor(self.y / t), math.floor((self.y + self.h * self.u) / t) + 1)
        want = [(z, x, y) for x in xs for y in ys]
        with ThreadPoolExecutor(2) as ex:
            got = list(ex.map(lambda k: _tile(*k), want))
        sheet = Image.new("RGB", (256 * len(xs), 256 * len(ys)), "#e8e6e0")
        for (_, x, y), im in zip(want, got):
            if im:
                sheet.paste(im, (256 * (x - xs[0]), 256 * (y - ys[0])))
        k = 256 / t                                  # sheet px per world unit
        box = ((self.x - xs[0] * t) * k, (self.y - ys[0] * t) * k)
        box += (box[0] + self.w * self.u * k, box[1] + self.h * self.u * k)
        box = (max(0, box[0]), max(0, box[1]), min(sheet.width, box[2]), min(sheet.height, box[3]))
        img = sheet.resize((self.w, self.h), Image.Resampling.BICUBIC, box=box)
        return img, sum(1 for g in got if g is None), len(want)


def _along(path, step: float, first: float):
    """Points every `step` px along a path -> (x, y, direction)."""
    nxt, done = first, 0.0
    for (x0, y0), (x1, y1) in zip(path, path[1:]):
        d = math.hypot(x1 - x0, y1 - y0)
        while d and nxt <= done + d:
            f = (nxt - done) / d
            yield x0 + (x1 - x0) * f, y0 + (y1 - y0) * f, math.atan2(y1 - y0, x1 - x0)
            nxt += step
        done += d


def _hit(r, others) -> bool:
    return any(r[0] < o[2] and o[0] < r[2] and r[1] < o[3] and o[1] < r[3] for o in others)


def draw_map(trs: list[dict], width: int, enlarge: float) -> tuple[Image.Image, int, int]:
    lls = [i["ll"] for t in trs for i in t["items"] if i["kind"] == "stop"]
    lls += [p for t in trs for i in t["items"] if i["kind"] == "leg" for p in i["line"]]
    fr = Frame(lls, width)
    img, missing, wanted = fr.base(enlarge)
    img = Image.blend(img, Image.new("RGB", img.size, "white"), 0.18)     # quieter map, clearer track
    over = Image.new("RGBA", (fr.w * AA, fr.h * AA), (0, 0, 0, 0))
    g = ImageDraw.Draw(over)
    up = lambda pts: [(x * AA, y * AA) for x, y in pts]  # noqa: E731
    several = len(trs) > 1

    # routes, then arrows showing the way travelled
    route_px, arrows = [], []
    for casing in (True, False):
        for t in trs:
            for i in t["items"]:
                if i["kind"] != "leg" or len(i["line"]) < 2:
                    continue
                path = [fr.px(p) for p in i["line"]]
                col = t["color"] if several else MODE_COL.get(i["mode"], MODE_COL["unknown"])
                if casing:
                    g.line(up(path), fill="white", width=17 * AA, joint="curve")
                    route_px += [(x, y) for x, y, _ in _along(path, 14, 0)]
                    continue
                if i["unsure"]:
                    dots = [(x, y) for x, y, _ in _along(path, 3, 0)]
                    for k in range(0, len(dots), 9):
                        if len(dots[k:k + 6]) > 1:
                            g.line(up(dots[k:k + 6]), fill=col, width=10 * AA)
                else:
                    g.line(up(path), fill=col, width=10 * AA, joint="curve")
                arrows += [(x, y, d, col) for x, y, d in _along(path, 190, 95)]
    for x, y, d, col in arrows:
        tip = [(x + 17 * math.cos(d + a), y + 17 * math.sin(d + a)) for a in (0, 2.45, -2.45)]
        g.polygon(up(tip), fill="white", outline=col, width=4 * AA)

    # stops: one badge where several share a spot on the picture (home in the morning and evening)
    f_badge, f_time, f_tick = _font(32 * AA), 34, 28

    def badge(q):
        nums = [str(s["n"]) for s in q["stops"]]
        q["text"] = "·".join(nums) if len(nums) <= 3 else f"{nums[0]}·{nums[1]}…{nums[-1]}"
        w = max(54, g.textlength(q["text"], font=f_badge) / AA + 26)
        q["box"] = (q["x"] - w / 2, q["y"] - 27, q["x"] + w / 2, q["y"] + 27)
        return q

    groups: list[dict] = []
    for t in trs:
        mine: list[dict] = []
        for i in t["items"]:
            if i["kind"] != "stop":
                continue
            x, y = fr.px(i["ll"])
            q = badge({"who": t, "x": x, "y": y, "stops": [i]})
            while near := next((o for o in mine if _hit(q["box"], [o["box"]])), None):    # touching: join
                mine.remove(near)
                q = badge({"who": t, "x": near["x"], "y": near["y"],
                           "stops": sorted(near["stops"] + q["stops"], key=lambda s: s["n"])})
            mine.append(q)
        for q in mine:                            # two people at one place: badges one above the other
            while _hit(q["box"], [o["box"] for o in groups]) and q["y"] < fr.h - 90:
                q["y"] += 20
                badge(q)
            groups.append(q)
    taken: list[tuple] = [q["box"] for q in groups]
    leaders, boxes = [], []                       # drawn at the end: lines, then badges, then text

    def label(x, y, gap, lines, border, size, must=False):
        """A box of text beside (x, y), where it covers neither another label nor (if it can) a route."""
        fonts = [_font(size * AA, s) for s in lines]
        w = max(g.textlength(s, font=f) for s, f in zip(lines, fonts)) / AA + 22
        h = len(lines) * size * 1.22 + 14
        best = None
        for far in (0, 34, 80, 140):
            for dx, dy in ((1, 0), (-1, 0), (0, -1), (0, 1), (1, -1), (-1, -1), (1, 1), (-1, 1)):
                cx, cy = x + dx * (gap[0] + far + w / 2 + 8), y + dy * (gap[1] + far + h / 2 + 8)
                r = (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)
                if r[0] < 6 or r[1] < 6 or r[2] > fr.w - 6 or r[3] > fr.h - 44 or _hit(r, taken):
                    continue
                cost = far / 6 + sum(1 for p in route_px if r[0] < p[0] < r[2] and r[1] < p[1] < r[3])
                if best is None or cost < best[0]:
                    best = (cost, r)
        if best is None or (best[0] > 14 and not must):
            return False
        r = best[1]
        ex, ey = max(r[0], min(x, r[2])), max(r[1], min(y, r[3]))
        leaders.append(((x, y), (ex, ey), border))
        boxes.append((r, lines, fonts, size, border))
        taken.append(r)
        return True

    for q in groups:
        st, cut = q["stops"], lambda n: n if len(n) <= 24 else n[:23] + "…"
        if len({s["name"] for s in st}) == 1:
            lines = [cut(st[0]["name"])] + [(f"{s['n']}: " if len(st) > 1 else "") + s["when"] for s in st[:4]]
        else:
            ck = q["who"]["clock"]
            lines = [f"{s['n']}: {ck.at(s['start'])} {cut(s['name'])}" for s in st[:4]]
        if len(st) > 4:
            lines.append(f"+{len(st) - 4} more in the list")
        gap = ((q["box"][2] - q["box"][0]) / 2, 27)
        label(q["x"], q["y"], gap, lines, q["who"]["color"], f_time, must=True)
    # the time at real fixes on the way, as many as fit with room between them
    for t in trs:
        for i in t["items"]:
            if i["kind"] != "leg" or len(i["line"]) < 2:
                continue
            path, last = [fr.px(p) for p in i["line"]], None
            dots = [(x, y) for x, y, _ in _along(path, 5, 0)] or path
            ends = [q for q in groups if q["who"] is t]
            for ts, la, lo in i["fixes"]:
                fx, fy = fr.px((la, lo))
                x, y = min(dots, key=lambda d: (d[0] - fx) ** 2 + (d[1] - fy) ** 2)
                if last and math.hypot(x - last[0], y - last[1]) < 230:
                    continue
                if any(math.hypot(x - q["x"], y - q["y"]) < 110 for q in ends):
                    continue
                if label(x, y, (10, 10), [t["clock"].at(ts)], t["color"] if several else INK, f_tick):
                    g.ellipse([(x - 9) * AA, (y - 9) * AA, (x + 9) * AA, (y + 9) * AA], fill=INK, outline="white", width=3 * AA)
                    last = (x, y)

    for p0, p1, col in leaders:
        g.line(up([p0, p1]), fill=col, width=3 * AA)
    for q in groups:
        g.rounded_rectangle([v * AA for v in q["box"]], 27 * AA, fill=q["who"]["color"], outline="white", width=5 * AA)
        g.text((q["x"] * AA, q["y"] * AA), q["text"], font=f_badge, fill="white", anchor="mm")
    for r, lines, fonts, size, border in boxes:
        g.rounded_rectangle([v * AA for v in r], 9 * AA, fill=(255, 255, 255, 240), outline=border, width=3 * AA)
        for k, (s, f) in enumerate(zip(lines, fonts)):
            g.text(((r[0] + 11) * AA, (r[1] + 7 + size * 1.22 * (k + 0.5)) * AA), s, font=f, fill=INK, anchor="lm")

    credit, f = "© OpenStreetMap contributors", _font(20 * AA)
    w = g.textlength(credit, font=f) / AA + 16
    g.rectangle([(fr.w - w) * AA, (fr.h - 32) * AA, fr.w * AA, fr.h * AA], fill=(255, 255, 255, 215))
    g.text(((fr.w - 8) * AA, (fr.h - 16) * AA), credit, font=f, fill="#333333", anchor="rm")
    over = over.resize(img.size, Image.Resampling.LANCZOS)
    img.paste(over, (0, 0), over)
    return img, missing, wanted


def _jpeg(img: Image.Image) -> bytes:
    b = io.BytesIO()
    img.save(b, "JPEG", quality=86, optimize=True)
    return b.getvalue()


# ----------------------------------------------------------------------------- the email

def _rows(t: dict) -> list[tuple[str | None, dict]]:
    """Items with a day heading in front of each new day (multi-day tracks only)."""
    out, day = [], None
    for i in t["items"]:
        d = t["clock"].day(i["start"]) if t["clock"].multi else None
        out.append((d if d != day else None, i))
        day = d
    return out


def _leg_text(i: dict) -> str:
    return f"{MODE_VERB.get(i['mode'], 'Moved')} {i['dist']}" + (f" via {i['via']}" if i["via"] else "") + \
        (f", max {i['max']} mph" if i["max"] else "") + (" (route uncertain)" if i["unsure"] else "")


def _stop_note(i: dict) -> str:
    bits = [i["dur"], i["address"] if i["address"] != i["name"] else ""]
    if i["nearby"]:
        bits.append("or nearby: " + ", ".join(i["nearby"]))
    return " · ".join(b for b in bits if b)


def _text(trs: list[dict], head: str) -> str:
    out = [head]
    for t in trs:
        out += ["", t["display"]]
        for day, i in _rows(t):
            if day:
                out.append(f"-- {day} --")
            if i["kind"] == "stop":
                out.append(f"{i['n']}. {i['when']}: {i['name']}{' (uncertain)' if i['unsure'] else ''}"
                           + (f" ({_stop_note(i)})" if _stop_note(i) else ""))
            else:
                out.append(f"   {i['when']}: {_leg_text(i)}")
    return "\n".join(out) + "\n"


def _html(trs: list[dict], head: str, several: bool, home_zone: str | None) -> str:
    muted = "color:#6b7280;font-size:14px"
    if several:
        key = [(t["color"], t["display"]) for t in trs]
    else:
        modes = dict.fromkeys(i["mode"] for t in trs for i in t["items"] if i["kind"] == "leg")
        key = [(MODE_COL.get(m, "#555"), {"car": "Driving", "walk": "Walking", "train": "Train"}.get(m, "Moving")) for m in modes]
    legend = " &nbsp; ".join(f'<span style="color:{escape(c)}">&#9632;</span> {escape(n)}' for c, n in key)
    h = [f'<div style="font:16px/1.4 -apple-system,system-ui,sans-serif;max-width:680px">'
         f'<p style="margin:0 0 8px"><b>{escape(head)}</b></p>'
         f'<img src="cid:route" alt="Map of the route with times" width="100%" style="width:100%;height:auto;border-radius:8px">'
         f'<p style="{muted};margin:6px 0 14px">{legend}{"<br>" if legend else ""}Arrows show the direction, dashed lines are uncertain. '
         f'Open the attached map for more detail when you zoom in. Tap a stop below to see it in Apple Maps.</p>']
    for t in trs:
        zone = f' <span style="{muted};font-weight:400">({escape(t["zone"])} time)</span>' if t["zone"] and t["zone"] != home_zone else ""
        h.append(f'<h3 style="margin:16px 0 4px">{escape(t["display"])}{zone}</h3>'
                 '<table cellpadding="0" cellspacing="0" style="border-collapse:collapse;width:100%">')
        for day, i in _rows(t):
            if day:
                h.append(f'<tr><td colspan="2" style="padding:12px 0 2px;font-weight:600">{escape(day)}</td></tr>')
            if i["kind"] == "stop":
                note = _stop_note(i)
                h.append(f'<tr><td style="vertical-align:top;padding:7px 10px 7px 0;width:34px"><div style="background:{escape(t["color"])};'
                         f'color:#fff;border-radius:14px;min-width:28px;line-height:28px;text-align:center;font-weight:700">{i["n"]}</div></td>'
                         f'<td style="padding:7px 0"><a href="{escape(apple_maps(*i["ll"], i["name"]))}">{escape(i["name"])}</a>'
                         f'{" (uncertain)" if i["unsure"] else ""}<br>{escape(i["when"])}'
                         + (f'<br><span style="{muted}">{escape(note)}</span>' if note else "") + "</td></tr>")
            else:
                h.append(f'<tr><td></td><td style="padding:3px 0;{muted}">{escape(i["when"])}: {escape(_leg_text(i))}</td></tr>')
        h.append("</table>")
    return "".join(h) + "</div>"


def build_email(results: list[tuple[dict, dict]], a: float, b: float, *, hour12: bool = True,
                home_zone: str | None = None) -> tuple[EmailMessage, dict]:
    """-> (message without From/To, {stops, moves, tiles_missing}). LookupError when there's nothing to show."""
    trs = tracks(results, a, b, hour12)
    if not trs:
        raise LookupError("There is no track to send for the people and time on show.")
    names = [t["display"] for t in trs]
    who = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    ck = trs[0]["clock"]
    if ck.multi:
        head = f"{who}: {ck.day(a)} {ck.hm(a)} to {ck.day(b)} {ck.hm(b)}"
    else:
        head = f"{who}: {ck.day(a)}, {ck.span(a, b)}"
    small, miss1, want1 = draw_map(trs, 1640, 2)
    large, miss2, want2 = draw_map(trs, 3000, 1.5)
    prune_tiles()
    msg = EmailMessage()
    msg["Subject"] = f"[Family Locator] {head}"
    msg.set_content(_text(trs, head))
    msg.add_alternative(_html(trs, head, len(trs) > 1, home_zone), subtype="html")
    msg.get_payload()[1].add_related(_jpeg(small), "image", "jpeg", cid="<route>", filename="route.jpg", disposition="inline")
    msg.add_attachment(_jpeg(large), "image", "jpeg", filename="route-large.jpg")
    return msg, {"stops": sum(i["kind"] == "stop" for t in trs for i in t["items"]),
                 "moves": sum(i["kind"] == "leg" for t in trs for i in t["items"]),
                 "tiles_missing": miss1 + miss2, "tiles": want1 + want2}
