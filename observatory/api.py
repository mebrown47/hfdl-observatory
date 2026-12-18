# Copyright (c) 2026 Mike Brown
# SPDX-License-Identifier: GPL-3.0-or-later
"""
HFDL Observatory: the data behind each page, read from the rollup's database
(read-only) and, for the live feed and the receiver's state, from the archive.
"""

import csv
import glob
import io
import json
import math
import os
import re
import sqlite3
import time

import spacewx
import systable
import wspr

EARTH_KM = 6371.0
# An hour counts as listened to on a channel with this much time on it: every
# ground station squitters each of its frequencies every 32 s, so two minutes
# on an open path hears it several times.
LISTENED_SECS = 120


def km(la1, lo1, la2, lo2):
    p1, p2 = math.radians(la1), math.radians(la2)
    dl, dp = math.radians(lo2 - lo1), p2 - p1
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_KM * math.asin(min(1.0, math.sqrt(h)))


def connect(db):
    if not os.path.exists(db):
        raise FileNotFoundError("no database yet: run rollup.py first")
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=5)
    # a broad query must not hold up the server for long
    deadline = time.time() + 5
    con.set_progress_handler(lambda: 1 if time.time() > deadline else 0, 20000)
    return con


def pctl(bins, ps=(10, 50, 90)):
    """Percentiles from {bin: n}."""
    tot = sum(bins.values())
    if not tot:
        return [None] * len(ps)
    out, items = [], sorted(bins.items())
    for p in ps:
        want, acc = tot * p / 100.0, 0
        for b, n in items:
            acc += n
            if acc >= want:
                out.append(b)
                break
    return out


def clamp_int(v, lo, hi, default):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


def gs_list(table, station=None):
    out = []
    for s in sorted(table["stations"].values(), key=lambda s: s["id"]):
        d = {"id": s["id"], "name": s["name"], "short": systable.short_name(s["name"]),
             "lat": s["lat"], "lon": s["lon"], "freqs": s["freqs"]}
        if station and s["lat"] is not None:
            d["km"] = round(km(station["lat"], station["lon"], s["lat"], s["lon"]))
        out.append(d)
    return out


# ------------------------------------------------------------ receiver / live
def receiver_status(archive):
    try:
        with open(os.path.join(archive, "receiver.json")) as f:
            s = json.load(f)
    except (OSError, ValueError):
        return None
    s["age"] = int(time.time()) - int(s.get("written") or 0)
    return s


def band_history(archive):
    try:
        with open(os.path.join(archive, "band-history.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _who(p, table):
    if not p:
        return "?"
    if p.get("type") == "Ground station":
        st = table["stations"].get(p.get("id"))
        return "GS " + (systable.short_name(st["name"]) if st else str(p.get("id")))
    if p.get("type") == "Aircraft":
        ic = (p.get("ac_info") or {}).get("icao")
        return "AC %s" % (ic or p.get("id"))
    return str(p.get("type") or "?")


def summarize(h, table):
    """One line for the live feed."""
    t = (h.get("t") or {}).get("sec")
    snr = None
    if h.get("sig_level") is not None and h.get("noise_level") is not None:
        snr = round(h["sig_level"] - h["noise_level"], 1)
    d = {"t": t, "freq": round((h.get("freq") or 0) / 1000, 1), "snr": snr, "bps": h.get("bit_rate"),
         "kind": "?", "who": "", "what": ""}
    sp, lp = h.get("spdu"), h.get("lpdu")
    if sp:
        if sp.get("err"):
            d.update(kind="damaged", what="squitter (CRC)")
            return d
        d["kind"] = "squitter"
        d["who"] = _who(sp.get("src"), table)
        d["what"] = "; ".join("%s %s" % (systable.short_name((table["stations"].get(gs_id) or {}).get("name", "")) or gs_id,
                                         "/".join("%g" % f["freq"] for f in s.get("freqs") or [] if f.get("freq")))
                              for s in sp.get("gs_status") or []
                              for gs_id in [(s.get("gs") or {}).get("id")])
        return d
    if not lp or lp.get("err"):
        d.update(kind="damaged", what="LPDU (CRC)")
        return d
    d["who"] = _who(lp.get("src"), table) + " → " + _who(lp.get("dst"), table)
    name = (lp.get("type") or {}).get("name") or "LPDU"
    n = lp.get("hfnpdu") or {}
    a = n.get("acars")
    if a:
        d["kind"] = "acars"
        d["what"] = " ".join(x for x in (re.sub(r"^\.+", "", a.get("reg") or ""), a.get("flight") or "",
                                          a.get("label") or "", (a.get("msg_text") or "").replace("\n", " ")[:160]) if x)
    elif n.get("pos"):
        d["kind"] = "position"
        p = n["pos"]
        d["what"] = "%s %.2f, %.2f (%s)" % (n.get("flight_id") or "", p["lat"], p["lon"], (n.get("type") or {}).get("name"))
    elif re.search("Logon|Logoff", name):
        d["kind"] = "logon"
        ic = (lp.get("ac_info") or {}).get("icao")
        d["what"] = name + (" " + ic if ic else "") + (" (%s)" % lp["reason"]["descr"] if lp.get("reason") else "")
    else:
        d["kind"] = "lpdu"
        d["what"] = name + (" / " + n["type"]["name"] if n.get("type") else "")
    return d


def live(archive, table, n=40):
    """The newest PDUs, read from the end of the newest archive file, so the
    feed is seconds behind the air rather than a rollup behind."""
    files = sorted(glob.glob(os.path.join(archive, "hfdl-*.jsonl")))
    out = []
    for p in reversed(files[-2:]):
        try:
            with open(p, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - 400000))
                lines = f.read().splitlines()
        except OSError:
            continue
        for raw in reversed(lines):
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if "hfdl" in d and not (d["hfdl"].get("mpdu") and not d["hfdl"]["mpdu"].get("err")):
                out.append(summarize(d["hfdl"], table))
                if len(out) >= n:
                    return out
    return out


def space_weather(con, archive, t0):
    """The newest reading (archive/spacewx.json), and Kp and flares over the window."""
    now = spacewx.describe(spacewx.read_latest(archive)) if archive else None
    if now and all(now.get(k) is None for k in ("kp", "xray", "noaa")):
        now = None
    if now:
        now["age"] = int(time.time()) - int(now.get("t") or 0)
    try:
        kp = con.execute("SELECT t, kp FROM kp3h WHERE t >= ? ORDER BY t", (t0 - 3 * 3600,)).fetchall()
        flares = con.execute("SELECT t / 3600 * 3600 AS h, MAX(COALESCE(xray_max6h, xray)) FROM spacewx "
                             "WHERE t >= ? GROUP BY h", (t0,)).fetchall()
    except sqlite3.OperationalError:
        kp, flares = [], []
    return {"now": now, "kp3h": [[t, k] for t, k in kp],
            # the 6-hour maximum, so an hour can show a flare that peaked before it
            "xray_hour": [[h, x] for h, x in flares if x]}


# ------------------------------------------------------------ overview
def overview(db, archive, table, hours, station):
    hours = clamp_int(hours, 1, 24 * 400, 24)
    now = int(time.time())
    t0 = (now - hours * 3600) // 3600 * 3600
    con = connect(db)
    try:
        q = lambda s, *a: con.execute(s, a).fetchall()  # noqa: E731
        hourly = q("SELECT hour, freq, pdus, errs, spdus, up, down, acars, pos, logons, b300, b600, b1200, b1800 "
                   "FROM hourly WHERE hour >= ? ORDER BY hour", t0)
        snr = q("SELECT freq, bin, SUM(n) FROM snr_bins WHERE hour >= ? GROUP BY freq, bin", t0)
        listen = dict(q("SELECT freq, SUM(secs) FROM listen WHERE hour >= ? GROUP BY freq", t0))
        heard = q("SELECT gs, freq, SUM(spdus), SUM(up), MAX(best_snr), MAX(last) FROM gs_heard "
                  "WHERE hour >= ? GROUP BY gs, freq", t0)
        net = {r[0]: {"last": r[1], "via": r[2], "freqs": json.loads(r[3] or "[]")}
               for r in q("SELECT gs, last, via, freqs FROM net_seen")}
        n_ac = q("SELECT COUNT(*) FROM aircraft WHERE last >= ?", t0)[0][0]
        pos = q("SELECT p.key, p.flight, p.lat, p.lon, p.gs, p.t, p.src, a.reg FROM positions p "
                "LEFT JOIN aircraft a ON a.key = p.key WHERE p.t >= ? ORDER BY p.t", t0)
        last_rollup = q("SELECT value FROM meta WHERE key='rollup'")
        swx = space_weather(con, archive, t0)
        try:
            noise_rows = q("SELECT freq, SUM(noise_sum)/SUM(noise_n) FROM channel_noise "
                           "WHERE hour >= ? AND noise_n > 0 GROUP BY freq", t0)
        except sqlite3.OperationalError:
            noise_rows = []
        try:
            skew_rows = q("SELECT gs, SUM(skew_sum)/SUM(skew_n), SUM(skew_n) FROM skew_stats "
                          "WHERE hour >= ? AND skew_n > 0 GROUP BY gs", t0)
        except sqlite3.OperationalError:
            skew_rows = []
    finally:
        con.close()
    noise_by_f = {r[0]: round(r[1], 1) for r in noise_rows}
    skew_by_gs = {r[0]: round(r[1], 2) for r in skew_rows}

    series, chans = {}, {}
    tot = dict(pdus=0, errs=0, spdus=0, up=0, down=0, acars=0, pos=0, logons=0)
    for hour, f, *v in hourly:
        r = dict(zip(("pdus", "errs", "spdus", "up", "down", "acars", "pos", "logons",
                      "b300", "b600", "b1200", "b1800"), v))
        b = systable.band_of(f)
        s = series.setdefault(hour, {})
        s[b] = s.get(b, 0) + r["pdus"] - r["errs"]
        c = chans.setdefault(f, {k: 0 for k in r})
        for k in r:
            c[k] += r[k]
        for k in tot:
            tot[k] += r[k]
    bins = {}
    for f, b, n in snr:
        bins.setdefault(f, {})[b] = n
    owners = systable.all_freqs(table)
    channels = []
    for f in sorted(set(chans) | set(listen)):
        c = chans.get(f) or {}
        p = pctl(bins.get(f, {}))
        channels.append(dict(c, freq=f, band=systable.band_of(f), listen_h=round((listen.get(f) or 0) / 3600, 1),
                             snr_p10=p[0], snr_p50=p[1], snr_p90=p[2], noise_dbfs=noise_by_f.get(f),
                             gs=owners.get(f, [])))
    stations = gs_list(table, station)
    by = {}
    for gs, f, sp, up, best, last in heard:
        e = by.setdefault(gs, {"spdus": 0, "up": 0, "best_snr": None, "last": 0, "freqs": []})
        e["spdus"] += sp
        e["up"] += up
        e["best_snr"] = best if e["best_snr"] is None or (best is not None and best > e["best_snr"]) else e["best_snr"]
        e["last"] = max(e["last"], last or 0)
        e["freqs"].append(f)
    for s in stations:
        s["heard"] = by.get(s["id"])
        if s["heard"] and s["id"] in skew_by_gs:
            s["heard"]["skew_hz"] = skew_by_gs[s["id"]]
        s["net"] = net.get(s["id"])
    # newest position per aircraft, and its recent track
    latest = {}
    for key, flight, la, lo, gs, t, src, reg in pos:
        latest[key or "%s,%s" % (la, lo)] = {"key": key, "flight": flight, "reg": reg, "lat": round(la, 3),
                                              "lon": round(lo, 3), "gs": gs, "t": t, "src": src}
    rows = [{"hour": h, "bands": series[h]} for h in sorted(series)]
    avail = []
    for b in sorted(systable.CENTRES):
        c, ch = systable.plan(table, b)
        if ch:
            avail.append({"band": b, "centre": c, "n_ch": len(ch)})
    return {"now": now, "hours": hours, "station": station, "totals": tot, "aircraft": n_ac,
            "gs_heard": len(by), "series": rows, "channels": channels, "stations": stations,
            "positions": sorted(latest.values(), key=lambda x: -x["t"])[:600],
            "receiver": receiver_status(archive), "available_bands": avail, "live": live(archive, table),
            "rollup": int(last_rollup[0][0]) if last_rollup else None,
            "systable_version": table["version"], "spacewx": swx,
            "wspr": wspr.table(archive, list(table["stations"].values()), station,
                               (receiver_status(archive) or {}).get("band"))}


# ------------------------------------------------------------ propagation
def propagation(db, table, days, band, station, archive=None):
    """For each ground-station frequency: in which UTC hours of the day this
    receiver heard it, against the hours it listened to it."""
    days = clamp_int(days, 1, 400, 7)
    now = int(time.time())
    t0 = (now - days * 86400) // 3600 * 3600
    con = connect(db)
    try:
        heard = con.execute("SELECT hour, gs, freq, spdus + up, best_snr FROM gs_heard WHERE hour >= ?", (t0,)).fetchall()
        listen = con.execute("SELECT hour, freq, secs FROM listen WHERE hour >= ?", (t0,)).fetchall()
        ach = con.execute("SELECT gs, freq, lat, lon, heard, t FROM ac_heard WHERE t >= ? ORDER BY t DESC LIMIT 20000",
                          (t0,)).fetchall()
        on_air = {(g, f): last for g, f, last in con.execute("SELECT gs, freq, last FROM net_freq WHERE last >= ?", (t0,))}
    finally:
        con.close()
    band = None if band in (None, "", "all") else clamp_int(band, 0, 40, None)
    owners = systable.all_freqs(table)
    lis = {}
    for hour, f, secs in listen:
        if secs >= LISTENED_SECS:
            lis.setdefault(f, set()).add(hour)
    rows = {}
    for hour, gs, f, n, best in heard:
        if band and systable.band_of(f) != band:
            continue
        r = rows.setdefault((gs, f), {"gs": gs, "freq": f, "heard": [0] * 24, "listened": [0] * 24,
                                      "n": 0, "best_snr": None, "hours_heard": 0})
        hod = (hour // 3600) % 24
        r["heard"][hod] += 1
        r["n"] += n
        r["hours_heard"] += 1
        if best is not None and (r["best_snr"] is None or best > r["best_snr"]):
            r["best_snr"] = best
    # frequencies listened to but never heard are rows too: that is a result
    for f, hrs in lis.items():
        if band and systable.band_of(f) != band:
            continue
        for gs in owners.get(f, []):
            rows.setdefault((gs, f), {"gs": gs, "freq": f, "heard": [0] * 24, "listened": [0] * 24,
                                      "n": 0, "best_snr": None, "hours_heard": 0})
    for (gs, f), r in rows.items():
        for hour in lis.get(f, ()):
            r["listened"][(hour // 3600) % 24] += 1
    st = {s["id"]: s for s in gs_list(table, station)}
    out = []
    for r in rows.values():
        s = st.get(r["gs"]) or {}
        # listed on the air by a squitter in the window: only then does "not heard" say anything
        r.update(name=s.get("short"), km=s.get("km"), band=systable.band_of(r["freq"]),
                 on_air=(r["gs"], r["freq"]) in on_air or r["hours_heard"] > 0)
        out.append(r)
    out.sort(key=lambda r: (r["band"], -r["hours_heard"], not r["on_air"], r["gs"]))
    aview = {}
    for gs, f, la, lo, h, t in ach:
        if band and systable.band_of(f) != band:
            continue
        aview.setdefault("%s/%g" % (gs, f), []).append([round(la, 2), round(lo, 2), h])
    return {"now": now, "days": days, "band": band, "rows": out, "stations": list(st.values()),
            "station": station, "listen_known": bool(listen), "aircraft_view": aview,
            "bands": systable.bands_with_channels(table),
            "band_history": band_history(archive) if archive else None}


# ------------------------------------------------------------ network
def network(db, table, hours):
    hours = clamp_int(hours, 6, 24 * 30, 48)
    now = int(time.time())
    t0 = (now - hours * 3600) // 3600 * 3600
    con = connect(db)
    try:
        seen = {r[0]: r[1:] for r in con.execute("SELECT gs, last, via, freqs FROM net_seen")}
        nf = con.execute("SELECT gs, freq, first, last, via, utc_sync FROM net_freq").fetchall()
        nh = con.execute("SELECT hour, gs, freq FROM net_hour WHERE hour >= ?", (t0,)).fetchall()
    finally:
        con.close()
    st = gs_list(table)
    timeline = {}
    for hour, gs, f in nh:
        timeline.setdefault(gs, {}).setdefault("%g" % f, []).append(hour)
    hist = {}
    for gs, f, first, last, via, sync in nf:
        hist.setdefault(gs, []).append({"freq": f, "first": first, "last": last, "via": via, "utc_sync": sync})
    for s in st:
        x = seen.get(s["id"])
        s["now"] = {"last": x[0], "via": x[1], "freqs": json.loads(x[2] or "[]")} if x else None
        s["history"] = sorted(hist.get(s["id"], []), key=lambda r: -r["last"])
        s["timeline"] = timeline.get(s["id"], {})
    band_of = {"%g" % f: systable.band_of(f) for f in systable.all_freqs(table)}
    return {"now": now, "hours": hours, "t0": t0, "stations": st, "systable_version": table["version"],
            "band_of": band_of}


# ------------------------------------------------------------ messages
def _msg_where(q):
    g = lambda k, d="": (q.get(k) or [d])[0].strip()  # noqa: E731
    where, args = ["1=1"], []
    hours = clamp_int(g("hours", "0"), 0, 24 * 3660, 0)
    if hours:
        where.append("m.t >= ?")
        args.append(int(time.time()) - hours * 3600)
    if g("ac"):
        a = "%" + g("ac").upper().replace("-", "") + "%"
        where.append("(REPLACE(UPPER(m.reg),'-','') LIKE ? OR UPPER(m.flt) LIKE ? OR UPPER(m.icao) LIKE ? OR m.key LIKE ?)")
        args += [a, a, a, a]
    if g("text"):
        where.append("m.txt LIKE ?")
        args.append("%" + g("text") + "%")
    if g("label"):
        where.append("m.lbl = ?")
        args.append(g("label").upper())
    if g("dir") in ("UL", "DL"):
        where.append("m.dir = ?")
        args.append(g("dir"))
    if g("gs"):
        where.append("m.gs = ?")
        args.append(clamp_int(g("gs"), 0, 255, -1))
    if g("key"):
        where.append("m.key = ?")
        args.append(g("key"))
    if g("hide_empty", "1") == "1" and not g("text"):
        where.append("(m.txt != '' OR m.app IS NOT NULL)")
    return " AND ".join(where), args


def messages(db, table, q):
    where, args = _msg_where(q)
    limit = clamp_int((q.get("limit") or ["200"])[0], 1, 1000, 200)
    offset = clamp_int((q.get("offset") or ["0"])[0], 0, 10 ** 7, 0)
    con = connect(db)
    try:
        total = con.execute("SELECT COUNT(*) FROM messages m WHERE " + where, args).fetchone()[0]
        rows = con.execute("SELECT m.id, m.t, m.freq, m.gs, m.dir, m.key, m.icao, COALESCE(NULLIF(m.reg,''), a.reg), "
                           "COALESCE(m.flt, a.flight), m.lbl, m.blk, m.msn, m.txt, m.app, m.snr, m.bitrate "
                           "FROM messages m LEFT JOIN aircraft a ON a.key = m.key WHERE " + where +
                           " ORDER BY m.t DESC, m.id DESC LIMIT ? OFFSET ?", args + [limit, offset]).fetchall()
        labels = con.execute("SELECT m.lbl, COUNT(*) FROM messages m WHERE " + where +
                             " GROUP BY m.lbl ORDER BY 2 DESC LIMIT 12", args).fetchall()
    finally:
        con.close()
    names = {s["id"]: systable.short_name(s["name"]) for s in table["stations"].values()}
    out = []
    for r in rows:
        app = None
        if r[13]:
            try:
                app = json.loads(r[13])
            except ValueError:
                app = None
        out.append({"id": r[0], "t": r[1], "freq": r[2], "gs": r[3], "gs_name": names.get(r[3]), "dir": r[4],
                    "key": r[5], "icao": r[6], "reg": r[7], "flight": r[8], "label": r[9], "blk": r[10],
                    "msn": r[11], "text": r[12], "app": app, "snr": r[14], "bps": r[15]})
    return {"total": total, "offset": offset, "limit": limit, "messages": out, "labels": labels,
            "stations": [{"id": k, "name": v} for k, v in sorted(names.items())]}


def messages_csv(db, table, q):
    where, args = _msg_where(q)
    con = connect(db)
    try:
        rows = con.execute("SELECT m.t, m.freq, m.gs, m.dir, m.icao, m.reg, m.flt, m.lbl, m.blk, m.msn, m.snr, m.txt "
                           "FROM messages m WHERE " + where + " ORDER BY m.t DESC LIMIT 100000", args).fetchall()
    finally:
        con.close()
    names = {s["id"]: systable.short_name(s["name"]) for s in table["stations"].values()}
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["time_utc", "freq_khz", "ground_station", "dir", "icao", "reg", "flight", "label", "block",
                "msn", "snr_db", "text"])
    for r in rows:
        w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(r[0])), r[1], names.get(r[2], r[2])] + list(r[3:]))
    return buf.getvalue()


# ------------------------------------------------------------ flights
def flights(db, table, hours, station):
    hours = clamp_int(hours, 1, 72, 6)
    now = int(time.time())
    t0 = now - hours * 3600
    con = connect(db)
    try:
        ac = con.execute("SELECT key, icao, reg, flight, first, last, pdus, msgs, positions, last_gs, last_freq, best_snr "
                         "FROM aircraft WHERE last >= ? ORDER BY last DESC LIMIT 500", (t0,)).fetchall()
        pos = con.execute("SELECT key, t, lat, lon, alt, gs, freq, src FROM positions WHERE t >= ? ORDER BY t",
                          (t0,)).fetchall()
        ev = con.execute("SELECT key, t, kind, gs, freq, detail FROM events WHERE t >= ? ORDER BY t", (t0,)).fetchall()
        nmsg = dict(con.execute("SELECT key, COUNT(*) FROM messages WHERE t >= ? GROUP BY key", (t0,)).fetchall())
    finally:
        con.close()
    tracks, events = {}, {}
    for key, t, la, lo, alt, gs, f, src in pos:
        tracks.setdefault(key, []).append([t, round(la, 4), round(lo, 4), alt, gs, f, src])
    for key, t, kind, gs, f, d in ev:
        events.setdefault(key, []).append([t, kind, gs, f, d])
    out = []
    for key, icao, reg, flight, first, last, pdus, msgs, npos, gs, f, snr in ac:
        out.append({"key": key, "icao": icao, "reg": reg, "flight": flight, "first": first, "last": last,
                    "pdus": pdus, "msgs_window": nmsg.get(key, 0), "positions_total": npos, "gs": gs, "freq": f,
                    "best_snr": snr, "track": tracks.get(key, []), "events": events.get(key, [])[-12:]})
    return {"now": now, "hours": hours, "aircraft": out, "stations": gs_list(table, station), "station": station}
