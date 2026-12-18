#!/usr/bin/env python3
# Copyright (c) 2026 Mike Brown
# SPDX-License-Identifier: GPL-3.0-or-later
"""
WSPR spots from wspr.live: which HF bands are open right now between this
receiver's area and each HFDL ground station's, including the bands the
receiver is not listening to.

WSPR stations all over the world send and hear low-power beacons every two
minutes, on a fixed frequency in each amateur band; wspr.live collects every
report. Every 10 minutes (from the rollup's run) this asks wspr.live for the
last 30 minutes of paths of 1000 km or more with one end within 1000 km of a
ground station, counted by band and by the far end's 5-degree square. The only
coordinates in the query are the ground stations' own, which are public; the
squares near this receiver (within 1000 km) are picked out here, so nothing
about the station is sent. The answer is about 40 kB.

Each HFDL band is paired with the nearest amateur band: 80 m (HFDL 2, 3 MHz),
60 m (4, 5), 40 m (6), 30 m (8, 10, 11), 20 m (13, 15), 17 m (17), 15 m (21).

The newest answer goes to archive/wspr.json, which the dashboard reads for its
table. A line per fetch goes to archive/wspr-YYYYMMDD.jsonl, which the rollup
folds into the database: the world's paths per band (wspr_band) and, when the
settings give --station, the paths toward each ground station per band
(wspr_gs), to be set against what the receiver decoded before any of it is
used in choosing bands. HFDL_WSPR=off in the settings turns it off.

    python3 wspr.py [--archive DIR] [--station LAT,LON]   fetch once, print the table
"""

import argparse
import json
import math
import os
import shlex
import sys
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import systable  # noqa: E402

URL = "https://db1.wspr.live/"
EVERY = 600             # seconds between fetches
WINDOW = 30             # minutes of spots in each
MIN_KM = 1000           # shorter paths are ground wave or straight up and down
NEAR_KM = 1000          # one end this close to a ground station
RX_KM = 1000            # the other end's square (its centre) this close to the receiver
CELL = 5                # degrees
OPEN = 10               # paths in WINDOW minutes for "open"; fewer is "weak"
TIMEOUT = 30
USER_AGENT = "hfdl-observatory (WSPR band activity for an HFDL receiver dashboard)"
# wspr.live's band codes, the amateur band's name, and the HFDL bands it stands for
BANDS = {3: ("80 m", (2, 3)), 5: ("60 m", (4, 5)), 7: ("40 m", (6,)), 10: ("30 m", (8, 10, 11)),
         14: ("20 m", (13, 15)), 18: ("17 m", (17,)), 21: ("15 m", (21,))}
CODES = ",".join(map(str, BANDS))

WORLD = """SELECT band, count() AS paths, round(avg(snr), 1) AS snr FROM wspr.rx
WHERE time > subtractMinutes(now(), {w}) AND distance >= {d} AND band IN ({b})
GROUP BY band FORMAT JSONCompact""".format(w=WINDOW, d=MIN_KM, b=CODES)


def gs_query(stations):
    """Paths with one end near any ground station, by station, band and the far end's square."""
    gss = ",".join("(%d,%.2f,%.2f)" % (int(s["id"]), float(s["lat"]), float(s["lon"]))
                   for s in stations if s.get("lat") is not None and s.get("lon") is not None)
    near = "greatCircleDistance({lon}, {lat}, g.3, g.2) < %d" % (NEAR_KM * 1000)
    return """WITH [{gss}] AS gss
SELECT g.1 AS gs, band,
       floor(if(near_tx, rx_lat, tx_lat) / {c}) * {c} + {h} AS la,
       floor(if(near_tx, rx_lon, tx_lon) / {c}) * {c} + {h} AS lo,
       count() AS paths, round(avg(snr)) AS snr
FROM wspr.rx ARRAY JOIN gss AS g
WHERE time > subtractMinutes(now(), {w}) AND distance >= {d} AND band IN ({b})
  AND (({ntx}) AS near_tx OR {nrx})
GROUP BY gs, band, la, lo FORMAT JSONCompact""".format(
        gss=gss, c=CELL, h=CELL / 2, w=WINDOW, d=MIN_KM, b=CODES,
        ntx=near.format(lon="tx_lon", lat="tx_lat"), nrx=near.format(lon="rx_lon", lat="rx_lat"))


def enabled():
    return os.environ.get("HFDL_WSPR", "on").strip().lower() not in ("off", "0", "no", "false")


def get(query):
    req = Request(URL + "?" + urlencode({"query": query}), headers={"User-Agent": USER_AGENT})
    with urlopen(req, timeout=TIMEOUT) as r:
        return json.load(r)


def wspr_band(hfdl_band):
    for code, (_, hfdl) in BANDS.items():
        if int(hfdl_band) in hfdl:
            return code
    raise ValueError("no amateur band paired with HFDL band %r" % hfdl_band)


def km(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 2 * 6371.0 * math.asin(min(1.0, math.sqrt(a)))


def station_from_settings(args=None):
    """The receiver's --station from OBSERVATORY_ARGS (the dashboard's settings), or None."""
    try:
        words = shlex.split(os.environ.get("OBSERVATORY_ARGS", "") if args is None else args)
    except ValueError:
        return None
    for i, w in enumerate(words):
        v = w.split("=", 1)[1] if w.startswith("--station=") else (
            words[i + 1] if w == "--station" and i + 1 < len(words) else None)
        if v:
            try:
                p = [float(x) for x in v.split(",") if x.strip()]
            except ValueError:
                return None
            if len(p) >= 2 and -90 <= p[0] <= 90 and -180 <= p[1] <= 180:
                return {"lat": p[0], "lon": p[1]}
    return None


def fetch_all(stations, fetch=get):
    world = fetch(WORLD)["data"]
    rows = fetch(gs_query(stations))["data"]
    return {"t": int(time.time()), "window_min": WINDOW, "near_km": NEAR_KM, "cell": CELL,
            "bands": {str(int(b)): {"paths": int(n), "snr": s} for b, n, s in world},
            "gs": [[int(g), int(b), la, lo, int(n), s] for g, b, la, lo, n, s in rows]}


def toward(g, station):
    """{gs id: {band code: [paths, mean snr]}}: paths between the receiver's area and each station's."""
    out = {}
    for gs, band, la, lo, n, snr in g.get("gs") or []:
        if km(station["lat"], station["lon"], la, lo) <= RX_KM:
            c = out.setdefault(gs, {}).setdefault(band, [0, 0.0])
            c[0] += n
            c[1] += n * (snr or 0)
    for bands in out.values():
        for c in bands.values():
            c[1] = round(c[1] / c[0], 1)
    return out


def nearby(g):
    """Paths with an end near each ground station, any band, any direction: how many WSPR stations are about."""
    out = {}
    for gs, _, _, _, n, _ in g.get("gs") or []:
        out[gs] = out.get(gs, 0) + n
    return out


def latest_path(archive):
    return os.path.join(archive, "wspr.json")


def read_latest(archive):
    try:
        with open(latest_path(archive), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def record(g, station):
    r = {"t": g["t"], "window_min": g["window_min"], "bands": g["bands"]}
    if station:
        r["gs"] = {str(k): {str(b): v for b, v in bands.items()} for k, bands in toward(g, station).items()}
    return r


def refresh(archive, stations=None, station=None, every=EVERY, fetch=get, now=None):
    """Fetch if the last try is older than `every`; True if a new answer was written."""
    if not enabled():
        return False
    now = now or time.time()
    old = read_latest(archive) or {}
    if now - (old.get("tried") or 0) < every:
        return False
    if stations is None:
        stations = list(systable.parse(None)["stations"].values())
    try:
        g = fetch_all(stations, fetch)
        error = None
    except Exception as e:  # noqa: any failure keeps the old answer
        g, error = {k: v for k, v in old.items() if k != "error"}, "%s: %s" % (type(e).__name__, e)
    g["tried"] = int(now)
    if error:
        g["error"] = error
    os.makedirs(archive, exist_ok=True)
    tmp = latest_path(archive) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(g, f, separators=(",", ":"))
    os.replace(tmp, latest_path(archive))
    if error:
        print("wspr: wspr.live unreachable (%s); trying again in %d min" % (error[:300], every // 60), file=sys.stderr)
        return False
    day = time.strftime("%Y%m%d", time.gmtime(g["t"]))
    with open(os.path.join(archive, "wspr-%s.jsonl" % day), "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps({"wspr": record(g, station)}, separators=(",", ":")) + "\n")
    return True


def table(archive, stations, station, hfdl_band=None):
    """What the overview's table shows: for each ground station, the paths toward it per band."""
    g = read_latest(archive)
    if not g or "gs" not in g:
        return None
    out = {"t": g["t"], "age": int(time.time()) - int(g["t"]), "window_min": g.get("window_min"),
           "near_km": g.get("near_km", NEAR_KM), "rx_km": RX_KM, "open": OPEN, "error": g.get("error"),
           "bands": [{"code": c, "name": n, "hfdl": list(h)} for c, (n, h) in BANDS.items()],
           "world": g.get("bands") or {}}
    try:
        out["current"] = wspr_band(hfdl_band) if hfdl_band is not None else None
    except (TypeError, ValueError):
        out["current"] = None
    if not station:
        out["no_station"] = True
        return out
    tw, nb = toward(g, station), nearby(g)
    rows = []
    for s in stations:
        if s.get("lat") is None:
            continue
        sid = int(s["id"])
        mine = {systable.band_of(f) for f in s.get("freqs") or []}
        cells = {}
        for c, (_, hfdl) in BANDS.items():
            # None: the station has no frequency in these HFDL bands
            cells[str(c)] = tw.get(sid, {}).get(c, [0, None]) if mine & set(hfdl) else None
        rows.append({"id": sid, "name": systable.short_name(s["name"]),
                     "km": round(km(station["lat"], station["lon"], s["lat"], s["lon"])),
                     "nearby": nb.get(sid, 0), "cells": cells})
    rows.sort(key=lambda r: r["km"])
    out["rows"] = rows
    return out


def main():
    ap = argparse.ArgumentParser(description="fetch WSPR activity toward the HFDL ground stations once")
    ap.add_argument("--archive", default="", help="write it there too, as the rollup would")
    ap.add_argument("--station", default="", help="LAT,LON of the receiver (default: from OBSERVATORY_ARGS)")
    a = ap.parse_args()
    station = station_from_settings("--station " + a.station) if a.station else station_from_settings()
    stations = list(systable.parse(None)["stations"].values())
    if a.archive:
        refresh(a.archive, stations, station, every=0)
        g = read_latest(a.archive) or {}
    else:
        g = fetch_all(stations)
    if g.get("error"):
        print(g["error"], file=sys.stderr)
        return 1
    for b, w in sorted(g["bands"].items(), key=lambda x: int(x[0])):
        print("%-5s %6d paths of %d km or more worldwide, mean SNR %s dB"
              % (BANDS[int(b)][0], w["paths"], MIN_KM, w["snr"]))
    if not station:
        print("(no --station: the table toward each ground station needs the receiver's position)")
        return 0
    tw, nb = toward(g, station), nearby(g)
    for s in sorted(stations, key=lambda s: km(station["lat"], station["lon"], s["lat"], s["lon"])):
        sid = int(s["id"])
        print("%-14s %5d km  %5d nearby  " % (systable.short_name(s["name"])[:14],
                                               km(station["lat"], station["lon"], s["lat"], s["lon"]), nb.get(sid, 0))
              + "  ".join("%s %4d" % (n, tw.get(sid, {}).get(c, [0])[0]) for c, (n, _) in BANDS.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
