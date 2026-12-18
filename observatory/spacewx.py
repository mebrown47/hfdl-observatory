#!/usr/bin/env python3
# Copyright (c) 2026 Mike Brown
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Space weather from NOAA's Space Weather Prediction Center, for the dashboard.

What bears on HF, and so on HFDL:
  * geomagnetic storms (Kp, NOAA G scale) lower the highest usable frequency
    for a day or more, worst on high-latitude paths;
  * X-ray flares (GOES 0.1-0.8 nm flux, R scale) black out HF on the sunlit
    side for minutes to hours, the lowest frequencies first;
  * solar proton events (>=10 MeV flux, S scale) close polar paths for days.

The rollup calls refresh() each minute; it asks NOAA at most every 5 minutes.
Each answer goes to archive/spacewx.json (the newest, for the page) and as a
{"spacewx": ...} line to archive/spacewx-YYYYMMDD.jsonl, which the rollup folds
into the database like the receiver's lines. Nothing about the station is sent:
these are plain downloads of NOAA's public files. HFDL_SPACEWX=off in the
settings turns it off. Without the internet the page just leaves it out.

    python3 spacewx.py [--archive DIR]      fetch once and print the result
"""

import argparse
import calendar
import json
import os
import sys
import time
from urllib.request import Request, urlopen

BASE = "https://services.swpc.noaa.gov/"
FEEDS = {
    "kp1m": "json/planetary_k_index_1m.json",           # estimated Kp, each minute
    "kp3h": "products/noaa-planetary-k-index.json",      # Kp for each 3 hours, 7 days
    "xray": "json/goes/primary/xrays-6-hour.json",
    "protons": "json/goes/primary/integral-protons-6-hour.json",
    "scales": "products/noaa-scales.json",               # NOAA's own R, S, G now
}
EVERY = 300             # seconds between fetches
TIMEOUT = 8
KEEP_KP3 = 9            # 3-hour values carried in each line: 27 h, so revisions get in
USER_AGENT = "hfdl-observatory (space weather for an HFDL receiver dashboard)"


def enabled():
    return os.environ.get("HFDL_SPACEWX", "on").strip().lower() not in ("off", "0", "no", "false")


def get(path):
    req = Request(BASE + path, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urlopen(req, timeout=TIMEOUT) as r:
        return json.load(r)


def unix(tag):
    """NOAA's time tags ("2026-12-18T00:20:00Z" or without the Z) as unix seconds."""
    return calendar.timegm(time.strptime(tag.rstrip("Z")[:19], "%Y-%m-%dT%H:%M:%S"))


# ---------------------------------------------------------------- the scales
def flare_class(flux):
    """GOES 0.1-0.8 nm flux (W/m2) as a flare class: 1.8e-7 -> "B1.8"."""
    if flux is None or flux <= 0:
        return None
    for letter, base in (("X", 1e-4), ("M", 1e-5), ("C", 1e-6), ("B", 1e-7), ("A", 1e-8)):
        if flux >= base or letter == "A":
            return "%s%.1f" % (letter, flux / base)


def r_scale(flux):
    """Radio blackout: R1 at M1, R2 M5, R3 X1, R4 X10, R5 X20."""
    return sum(flux is not None and flux >= x for x in (1e-5, 5e-5, 1e-4, 1e-3, 2e-3))


def s_scale(pfu):
    """Solar radiation storm: S1 at 10 pfu (>=10 MeV), then each tenfold."""
    return sum(pfu is not None and pfu >= x for x in (10, 1e2, 1e3, 1e4, 1e5))


def g_scale(kp):
    """Geomagnetic storm: G1 at Kp 5 ... G5 at Kp 9."""
    return max(0, min(5, int(kp) - 4)) if kp is not None else 0


def kp_word(kp):
    if kp is None:
        return None
    return "quiet" if kp < 4 else "active" if kp < 5 else "storm"


# ---------------------------------------------------------------- reading NOAA
def snapshot(fetch=get, keep=KEEP_KP3):
    """One reading of everything; a feed that fails is left out and named in "errors".
    keep: how many of the 3-hourly Kp values to carry (None: all 7 days, for a first reading)."""
    s, errors = {"t": int(time.time())}, []

    def feed(name, read):
        try:
            read(fetch(FEEDS[name]))
        except Exception as e:  # noqa: any failure of one feed leaves the others
            errors.append("%s: %s" % (name, e))

    def kp1m(d):
        last = d[-1]
        kp = last.get("estimated_kp", last.get("kp_index"))
        s["kp"], s["kp_t"] = round(float(kp), 2), unix(last["time_tag"])

    def kp3h(d):
        rows = []
        for r in d:
            if isinstance(r, dict):
                rows.append((r["time_tag"], r.get("Kp", r.get("kp"))))
            elif isinstance(r, list) and r and r[0] != "time_tag":       # the older table form
                rows.append((r[0], r[1]))
        s["kp3"] = [[unix(t), round(float(k), 2)] for t, k in rows[-keep if keep else 0:] if k is not None]

    def newest(d, energy):
        rows = [r for r in d if r.get("energy") == energy and r.get("flux") is not None]
        return float(rows[-1]["flux"]), unix(rows[-1]["time_tag"])

    def xray(d):
        s["xray"], s["xray_t"] = newest(d, "0.1-0.8nm")
        s["xray_max6h"] = max(float(r["flux"]) for r in d if r.get("energy") == "0.1-0.8nm" and r.get("flux"))

    def protons(d):
        s["protons"], s["protons_t"] = newest(d, ">=10 MeV")

    def scales(d):
        now = d.get("0") or {}
        s["noaa"] = {k: int((now.get(k) or {}).get("Scale") or 0) for k in ("R", "S", "G")}

    feed("kp1m", kp1m)
    feed("kp3h", kp3h)
    feed("xray", xray)
    feed("protons", protons)
    feed("scales", scales)
    if errors:
        s["errors"] = errors
    return s


def describe(s):
    """What the page shows: the levels, and the scales worked out here when NOAA's are missing."""
    if not s:
        return None
    noaa = s.get("noaa") or {}
    out = dict(s)
    # The minute estimate starts again from 0 at each 3-hour boundary, so show the newest
    # 3-hour Kp, or the estimate when it is higher: a storm still shows within minutes.
    kp = s.get("kp")
    last3 = (s.get("kp3") or [None])[-1]
    ref = s.get("kp_t") or s.get("t")      # NOAA's time for the minute estimate, not the clock
    if last3 and ref and ref - last3[0] < 6 * 3600:
        kp = last3[1] if kp is None else max(kp, last3[1])
    out.update(kp=kp, kp_minute=s.get("kp"), kp_word=kp_word(kp), flare=flare_class(s.get("xray")),
               flare_max6h=flare_class(s.get("xray_max6h")),
               G=max(noaa.get("G", 0), g_scale(kp)),
               R=max(noaa.get("R", 0), r_scale(s.get("xray"))),
               S=max(noaa.get("S", 0), s_scale(s.get("protons"))))
    return out


# ---------------------------------------------------------------- the archive
def latest_path(archive):
    return os.path.join(archive, "spacewx.json")


def read_latest(archive):
    try:
        with open(latest_path(archive), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def refresh(archive, every=EVERY, fetch=get, now=None):
    """Fetch if the last try is older than `every`; True if something new was written."""
    if not enabled():
        return False
    now = now or time.time()
    old = read_latest(archive) or {}
    if now - (old.get("tried") or 0) < every:
        return False
    s = snapshot(fetch, KEEP_KP3 if old.get("kp3") else None)       # the first one fills in 7 days
    got = any(k in s for k in ("kp", "kp3", "xray", "protons", "noaa"))
    new = dict(s) if got else dict(old, errors=s.get("errors"))
    new["tried"] = int(now)
    os.makedirs(archive, exist_ok=True)
    tmp = latest_path(archive) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(new, f, separators=(",", ":"))
    os.replace(tmp, latest_path(archive))
    if not got:
        print("spacewx: NOAA unreachable (%s); trying again in %d min" % ("; ".join(s.get("errors") or [])[:300],
                                                                       every // 60), file=sys.stderr)
        return False
    s.pop("errors", None)
    day = time.strftime("%Y%m%d", time.gmtime(s["t"]))
    with open(os.path.join(archive, "spacewx-%s.jsonl" % day), "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps({"spacewx": s}, separators=(",", ":")) + "\n")
    return True


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description="fetch NOAA space weather once")
    ap.add_argument("--archive", default="")
    a = ap.parse_args()
    if a.archive:
        refresh(a.archive, every=0)
        s = read_latest(a.archive)
    else:
        s = snapshot()
    print(json.dumps(describe(s), indent=1))
    return 0 if s and "errors" not in s else 1


if __name__ == "__main__":
    sys.exit(main())
