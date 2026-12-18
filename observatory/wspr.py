#!/usr/bin/env python3
# Copyright (c) 2026 Mike Brown
# SPDX-License-Identifier: GPL-3.0-or-later
"""
WSPR spots from wspr.live, for a faint layer on the overview map: where on the
globe the HF band nearest the receiver's is carrying signals right now.

WSPR stations all over the world send and hear low-power beacons every two
minutes, on a fixed frequency in each amateur band; wspr.live collects every
report. Each path of 1000 km or more (shorter ones are ground wave or straight
up and down) is placed at its great-circle midpoint, roughly where it was
reflected, and counted in a 2-degree cell. The counting is done by wspr.live,
so each fetch is small (under 100 kB for all bands), and it asks for the whole
world: nothing about the station is sent.

The amateur bands sit near the HFDL bands; each HFDL band is shown with the
nearest: 80 m (2, 3 MHz), 60 m (4, 5), 40 m (6), 30 m (8, 10, 11), 20 m (13, 15),
17 m (17), 15 m (21).

The rollup calls refresh() each minute; it asks wspr.live at most every 10
minutes, for the last 30. The newest grid goes to archive/wspr.json for the
page; a line of counts per band goes to archive/wspr-YYYYMMDD.jsonl, which the
rollup folds into the database (wspr_band), so they can later be set against
what the receiver decoded. HFDL_WSPR=off in the settings turns it off.

    python3 wspr.py [--archive DIR]      fetch once and print a summary
"""

import argparse
import json
import os
import sys
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

URL = "https://db1.wspr.live/"
EVERY = 600             # seconds between fetches
WINDOW = 30             # minutes of spots in each
CELL = 2                # degrees
MIN_KM = 1000
TIMEOUT = 20
USER_AGENT = "hfdl-observatory (WSPR band activity for an HFDL receiver dashboard)"
# wspr.live's band codes, with each band's WSPR frequency in MHz
BANDS = {3: 3.5686, 5: 5.2872, 7: 7.0386, 10: 10.1387, 14: 14.0956, 18: 18.1046, 21: 21.0946}
NAMES = {3: "80 m", 5: "60 m", 7: "40 m", 10: "30 m", 14: "20 m", 18: "17 m", 21: "15 m"}

# The midpoint of each path, counted in CELL-degree cells (ClickHouse SQL).
QUERY = """
WITH pi() / 180 AS d, tx_lat * d AS a1, tx_lon * d AS o1, rx_lat * d AS a2,
     (rx_lon - tx_lon) * d AS dl, cos(a2) * cos(dl) AS bx, cos(a2) * sin(dl) AS by,
     atan2(sin(a1) + sin(a2), sqrt((cos(a1) + bx) * (cos(a1) + bx) + by * by)) / d AS mlat,
     (o1 + atan2(by, cos(a1) + bx)) / d AS mlon0,
     if(mlon0 >= 180, mlon0 - 360, if(mlon0 < -180, mlon0 + 360, mlon0)) AS mlon
SELECT band, floor(mlat / {cell}) * {cell} + {half} AS la, floor(mlon / {cell}) * {cell} + {half} AS lo,
       count() AS n, round(avg(snr)) AS snr
FROM wspr.rx
WHERE time > subtractMinutes(now(), {window}) AND distance >= {min_km} AND band IN ({bands})
GROUP BY band, la, lo
FORMAT JSONCompact
""".format(cell=CELL, half=CELL / 2, window=WINDOW, min_km=MIN_KM, bands=",".join(map(str, BANDS)))


def enabled():
    return os.environ.get("HFDL_WSPR", "on").strip().lower() not in ("off", "0", "no", "false")


def get(query=QUERY):
    req = Request(URL + "?" + urlencode({"query": query}), headers={"User-Agent": USER_AGENT})
    with urlopen(req, timeout=TIMEOUT) as r:
        return json.load(r)


def wspr_band(hfdl_band):
    """The WSPR band code nearest an HFDL band (its number is MHz, roughly)."""
    import systable
    mhz = systable.CENTRES.get(int(hfdl_band), int(hfdl_band) * 1000) / 1000.0
    return min(BANDS, key=lambda b: abs(BANDS[b] - mhz))


def grid(fetch=get):
    """{"t", "window_min", "cell", "bands": {"14": [[lat, lon, paths, mean snr], ...]}}"""
    d = fetch()
    bands = {str(b): [] for b in BANDS}
    for band, la, lo, n, snr in d["data"]:
        if str(int(band)) in bands:
            bands[str(int(band))].append([la, lo, int(n), snr])
    return {"t": int(time.time()), "window_min": WINDOW, "cell": CELL, "min_km": MIN_KM, "bands": bands}


def summary(g):
    """Per band: paths, cells and mean SNR, for the record."""
    out = {}
    for b, cells in g["bands"].items():
        n = sum(c[2] for c in cells)
        out[b] = {"paths": n, "cells": len(cells),
                  "snr": round(sum(c[2] * c[3] for c in cells) / n, 1) if n else None}
    return out


def latest_path(archive):
    return os.path.join(archive, "wspr.json")


def read_latest(archive):
    try:
        with open(latest_path(archive), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def refresh(archive, every=EVERY, fetch=get, now=None):
    """Fetch if the last try is older than `every`; True if a new grid was written."""
    if not enabled():
        return False
    now = now or time.time()
    old = read_latest(archive) or {}
    if now - (old.get("tried") or 0) < every:
        return False
    try:
        g = grid(fetch)
        error = None
    except Exception as e:  # noqa: any failure keeps the old grid
        g, error = dict(old), "%s: %s" % (type(e).__name__, e)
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
        f.write(json.dumps({"wspr": {"t": g["t"], "window_min": WINDOW, "bands": summary(g)}},
                           separators=(",", ":")) + "\n")
    return True


def layer(archive, hfdl_band):
    """What the map draws for the receiver's band: the nearest WSPR band's cells."""
    g = read_latest(archive)
    if not g or "bands" not in g or hfdl_band is None:
        return None
    try:
        b = wspr_band(hfdl_band)
    except (TypeError, ValueError):
        return None
    return {"t": g["t"], "age": int(time.time()) - int(g["t"]), "window_min": g.get("window_min"),
            "cell": g.get("cell", CELL), "min_km": g.get("min_km", MIN_KM), "band": b, "name": NAMES[b],
            "for_band": hfdl_band, "cells": g["bands"].get(str(b), []), "error": g.get("error")}


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, here)
    ap = argparse.ArgumentParser(description="fetch WSPR activity once")
    ap.add_argument("--archive", default="")
    a = ap.parse_args()
    if a.archive:
        refresh(a.archive, every=0)
        g = read_latest(a.archive)
    else:
        g = grid()
    for b, s in summary(g).items():
        print("%-5s %6d paths of %d km or more in %4d cells, mean SNR %s dB"
              % (NAMES[int(b)], s["paths"], MIN_KM, s["cells"], s["snr"]))
    return 0 if g and not g.get("error") else 1


if __name__ == "__main__":
    sys.exit(main())
