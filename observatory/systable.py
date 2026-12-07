# Copyright (c) 2026 Mike Brown
# SPDX-License-Identifier: GPL-3.0-or-later
"""
The HFDL system table and the band plan built from it.

The system table (data/systable.conf, dumphfdl's format, which is libconfig)
lists every ground station: id, name, position and assigned frequencies in
kHz. The receiver uses it to choose channels for a band; the Observatory uses
it to put ground stations on the map without estimating anything, because
HFDL ground stations, unlike VDL2's, are few, fixed and published.

The band plan's centres are hfdl-tools/hfdl.sh's, measured on an Airspy HF+
at 768 kS/s: each puts every HFDL channel of its band in one window and keeps
channels off the centre bin (LO leakage) and off the HF+'s internal spur
4.0-5.5 kHz above centre. The channels are not a fixed list: they are every
system-table frequency inside the window, so a new table brings new channels.

Frequencies here are HFDL *assigned* frequencies, as published and as dumphfdl
takes them; the signal is upper sideband, centred 1.44 kHz above.
"""

import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PATH = os.path.join(HERE, "..", "data", "systable.json")

# band (MHz, as people name them) -> centre in kHz, for 768 kS/s
CENTRES = {2: 2960.0, 3: 3450.0, 4: 4660.0, 5: 5585.5, 6: 6620.5, 8: 8901.0,
           10: 10057.0, 11: 11285.5, 13: 13308.5, 15: 15025.0, 17: 17943.0,
           21: 21962.5}
# Usable half-width of the window, kHz: dumphfdl's channelizer needs a margin
# at the edges; 768 kS/s gives +-384 kHz and every band needs far less.
HALF_WIDTH = 330.0
SIGNAL_OFFSET = 1.44     # kHz, centre of the HFDL signal above the assigned frequency
SIGNAL_HALF = 1.5        # kHz, half its occupied width
CENTRE_GUARD = 1.0       # kHz around the centre bin
SPUR = (4.0, 5.5)        # kHz above centre: the HF+ spur


def parse(path=None):
    """{"version": N, "stations": {id: {"id", "name", "lat", "lon", "freqs": [kHz]}}}.
    Reads clean-room JSON (data/systable.json) or legacy libconfig systable.conf."""
    path = path or DEFAULT_PATH
    with open(path, encoding="utf-8") as f:
        text = f.read()
    stripped = text.lstrip()
    if stripped.startswith("{"):
        raw = json.loads(stripped)
        out = {"version": raw.get("version"), "stations": {}}
        for s in raw.get("stations") or []:
            st = {"id": int(s["id"]), "name": s.get("name") or "",
                  "lat": float(s["lat"]) if s.get("lat") is not None else None,
                  "lon": float(s["lon"]) if s.get("lon") is not None else None,
                  "freqs": sorted(float(x) for x in (s.get("freqs") or s.get("frequencies") or []))}
            out["stations"][st["id"]] = st
        return out
    text = re.sub(r"(#|//)[^\n]*", "", text)
    m = re.search(r"version\s*=\s*(\d+)", text)
    out = {"version": int(m.group(1)) if m else None, "stations": {}}
    for block in re.findall(r"\{([^{}]*)\}", text):
        def val(key):
            mm = re.search(key + r"\s*=\s*([^;]+);", block)
            return mm.group(1).strip() if mm else None
        sid, name = val("id"), val("name")
        if sid is None:
            continue
        freqs = re.search(r"frequencies\s*=\s*\(([^)]*)\)", block)
        st = {"id": int(sid), "name": (name or "").strip('"'),
              "lat": float(val("lat")) if val("lat") else None,
              "lon": float(val("lon")) if val("lon") else None,
              "freqs": sorted(float(x) for x in freqs.group(1).split(",") if x.strip()) if freqs else []}
        out["stations"][st["id"]] = st
    return out


def short_name(name):
    """ "Riverhead, New York" -> "Riverhead" """
    return (name or "").split(",")[0].strip()


def all_freqs(table):
    """Every assigned frequency -> [station ids], kHz."""
    out = {}
    for st in table["stations"].values():
        for f in st["freqs"]:
            out.setdefault(f, []).append(st["id"])
    return out


def band_of(freq_khz):
    """The band (MHz name) a frequency belongs to: the nearest centre."""
    return min(CENTRES, key=lambda b: abs(CENTRES[b] - freq_khz))


def usable(freq_khz, centre_khz, half_width=HALF_WIDTH):
    """Whether the channel's signal sits inside the window and clear of the
    centre bin and the spur."""
    lo = freq_khz + SIGNAL_OFFSET - SIGNAL_HALF - centre_khz
    hi = freq_khz + SIGNAL_OFFSET + SIGNAL_HALF - centre_khz
    if lo < -half_width or hi > half_width:
        return False
    if lo < CENTRE_GUARD and hi > -CENTRE_GUARD:
        return False
    if lo < SPUR[1] and hi > SPUR[0]:
        return False
    return True


def _best_centre(freqs, nominal, half_width):
    """The centre, on a 0.5 kHz step, that leaves the most of `freqs` usable,
    then the one nearest the middle of those it keeps, then the nominal one."""
    lo, hi = min(freqs), max(freqs)
    best = None
    c = round((hi + SIGNAL_OFFSET - half_width) * 2) / 2
    while c <= lo + SIGNAL_OFFSET + half_width:
        kept = [f for f in freqs if usable(f, c, half_width)]
        if kept:
            mid = (min(kept) + max(kept)) / 2 + SIGNAL_OFFSET
            key = (-len(kept), round(abs(c - mid), 1), abs(c - nominal))
            if best is None or key < best[0]:
                best = (key, c)
        c += 0.5
    return best[1] if best else nominal


def plan(table, band, centre_khz=None, half_width=HALF_WIDTH):
    """(centre kHz, [channels kHz]) for a band: the given centre, or the best
    one for the band's frequencies (those nearest this band's nominal centre)."""
    if centre_khz is None:
        mine = [f for f in all_freqs(table) if band_of(f) == band]
        centre_khz = _best_centre(mine, CENTRES[band], half_width) if mine else CENTRES[band]
    chans = sorted(f for f in all_freqs(table) if usable(f, centre_khz, half_width))
    return centre_khz, chans


def bands_with_channels(table):
    return [b for b in sorted(CENTRES) if plan(table, b)[1]]
