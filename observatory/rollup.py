#!/usr/bin/env python3
# Copyright (c) 2026 Mike Brown
# SPDX-License-Identifier: GPL-3.0-or-later
"""
HFDL Observatory: archive rollup

Folds the JSONL archive (dumphfdl's JSON, one PDU per line, plus the
receiver's own {"receiver": ...} lines) into a SQLite database the dashboard
queries. Same design as the VDL2 Observatory's rollup:

  * Incremental: per-file byte offsets in `ingest_state`; each run reads only
    what was appended. Only complete lines are consumed.
  * Hourly aggregates are UPSERT-added, so a line lands in exactly one bucket
    however the reads were chunked.
  * Delete the database for a clean full re-ingest.

Every *.jsonl in the archive is read, so a capture made with dumphfdl alone
(`--output decoded:json:file:path=X.jsonl`) can be copied in.

Times: dumphfdl stamps t as {sec, usec}; every column here is epoch SECONDS.

What HFDL gives that VDL2 doesn't, and where it goes:
  * Ground stations are fixed and published (data/systable.conf): nothing to
    estimate. Hearing one is a propagation measurement: `gs_heard`.
  * Every squitter lists which frequencies each of several ground stations is
    using: the network's state, from one receiver: `net_freq`, `net_hour`.
  * An aircraft logging on lists the ground stations and frequencies it is
    listening to and which it hears: propagation seen from the aircraft's
    position: `ac_heard`.
  * The receiver's lines say which channels were listened to, when: `listen`.
    Without it, "not heard" can't be told from "not listening".
  * Aircraft on HFDL have a per-ground-station id; logons pair it with the
    ICAO address: `ac_ids`.
"""

import argparse
import glob
import json
import os
import re
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import spacewx  # noqa: E402
import systable  # noqa: E402
import wspr  # noqa: E402

SCHEMA_VERSION = 1
SNR_MIN, SNR_MAX = -10, 30      # dB, histogram range (1 dB bins, clamped)
AC_ID_TTL = 6 * 3600            # an aircraft id's pairing with an address lasts this long
DUP_WINDOW = 600                # s: an ACARS message seen again within this is a repeat
LISTEN_GAP = 180                # s: receiver lines further apart than this are not joined


def init_db(con):
    con.executescript(
        """
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=NORMAL;
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS ingest_state (
            file TEXT PRIMARY KEY, offset INTEGER NOT NULL, size INTEGER NOT NULL,
            updated INTEGER NOT NULL);

        -- per hour and channel: everything decoded
        CREATE TABLE IF NOT EXISTS hourly (
            hour INTEGER, freq REAL,
            pdus INTEGER DEFAULT 0, errs INTEGER DEFAULT 0, spdus INTEGER DEFAULT 0,
            up INTEGER DEFAULT 0, down INTEGER DEFAULT 0, acars INTEGER DEFAULT 0,
            pos INTEGER DEFAULT 0, logons INTEGER DEFAULT 0,
            b300 INTEGER DEFAULT 0, b600 INTEGER DEFAULT 0, b1200 INTEGER DEFAULT 0, b1800 INTEGER DEFAULT 0,
            PRIMARY KEY (hour, freq));
        CREATE TABLE IF NOT EXISTS snr_bins (
            hour INTEGER, freq REAL, bin INTEGER, n INTEGER DEFAULT 0,
            PRIMARY KEY (hour, freq, bin));
        -- seconds the receiver listened to each channel, per hour
        CREATE TABLE IF NOT EXISTS listen (
            hour INTEGER, freq REAL, secs REAL DEFAULT 0, PRIMARY KEY (hour, freq));
        -- ground stations heard by this receiver (squitters and uplinks)
        CREATE TABLE IF NOT EXISTS gs_heard (
            hour INTEGER, gs INTEGER, freq REAL,
            spdus INTEGER DEFAULT 0, up INTEGER DEFAULT 0, best_snr REAL, last INTEGER,
            PRIMARY KEY (hour, gs, freq));
        -- the network's state from squitters: which frequencies each station uses
        CREATE TABLE IF NOT EXISTS net_freq (
            gs INTEGER, freq REAL, first INTEGER, last INTEGER, via INTEGER, utc_sync INTEGER,
            PRIMARY KEY (gs, freq));
        CREATE TABLE IF NOT EXISTS net_hour (
            hour INTEGER, gs INTEGER, freq REAL, n INTEGER DEFAULT 0,
            PRIMARY KEY (hour, gs, freq));
        CREATE TABLE IF NOT EXISTS net_seen (            -- last squitter listing each station
            gs INTEGER PRIMARY KEY, last INTEGER, via INTEGER, freqs TEXT);
        -- aircraft ids on a ground station, from logons
        CREATE TABLE IF NOT EXISTS ac_ids (
            gs INTEGER, ac INTEGER, icao TEXT, t INTEGER, PRIMARY KEY (gs, ac));
        CREATE TABLE IF NOT EXISTS aircraft (
            key TEXT PRIMARY KEY,                  -- icao if known, else "FLT:" + flight
            icao TEXT, reg TEXT, flight TEXT, first INTEGER, last INTEGER,
            pdus INTEGER DEFAULT 0, msgs INTEGER DEFAULT 0, positions INTEGER DEFAULT 0,
            last_gs INTEGER, last_freq REAL, best_snr REAL);
        CREATE TABLE IF NOT EXISTS positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, t INTEGER, key TEXT, icao TEXT, flight TEXT,
            lat REAL, lon REAL, alt INTEGER, gs INTEGER, freq REAL, src TEXT, snr REAL);
        CREATE INDEX IF NOT EXISTS positions_t ON positions(t);
        CREATE INDEX IF NOT EXISTS positions_key ON positions(key, t);
        -- an aircraft's view: from its position, which station frequencies it heard
        CREATE TABLE IF NOT EXISTS ac_heard (
            t INTEGER, key TEXT, lat REAL, lon REAL, gs INTEGER, freq REAL, heard INTEGER);
        CREATE INDEX IF NOT EXISTS ac_heard_t ON ac_heard(t);
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, t INTEGER, kind TEXT, key TEXT, icao TEXT,
            flight TEXT, gs INTEGER, freq REAL, detail TEXT);
        CREATE INDEX IF NOT EXISTS events_t ON events(t);
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, t INTEGER, freq REAL, gs INTEGER, dir TEXT,
            key TEXT, icao TEXT, reg TEXT, flt TEXT, lbl TEXT, blk TEXT, msn TEXT,
            txt TEXT, app TEXT, snr REAL, bitrate INTEGER);
        CREATE INDEX IF NOT EXISTS messages_t ON messages(t);
        CREATE INDEX IF NOT EXISTS messages_key ON messages(key, t);
        -- per-channel noise floor from hfdl-rx telemetry heartbeats
        CREATE TABLE IF NOT EXISTS channel_noise (
            hour INTEGER, freq REAL, noise_sum REAL DEFAULT 0, noise_n INTEGER DEFAULT 0,
            PRIMARY KEY (hour, freq));
        -- carrier frequency skew (Hz) per ground station & channel
        CREATE TABLE IF NOT EXISTS skew_stats (
            hour INTEGER, gs INTEGER, freq REAL, skew_sum REAL DEFAULT 0, skew_n INTEGER DEFAULT 0,
            PRIMARY KEY (hour, gs, freq));
        -- aircraft Performance Data (HFNPDU 209) link-health telemetry
        CREATE TABLE IF NOT EXISTS perf_stats (
            t INTEGER, key TEXT, flight TEXT, gs INTEGER, freq REAL,
            rx_ok_300 INTEGER, rx_ok_600 INTEGER, rx_ok_1200 INTEGER, rx_ok_1800 INTEGER,
            rx_err INTEGER, tx_tot INTEGER, spdus_ok INTEGER, spdus_missed INTEGER,
            search_cnt INTEGER, disabled_s INTEGER, cause TEXT);
        CREATE INDEX IF NOT EXISTS perf_stats_t ON perf_stats(t);
        -- space weather (spacewx.py): each reading, and NOAA's Kp for each 3 hours
        CREATE TABLE IF NOT EXISTS spacewx (
            t INTEGER PRIMARY KEY, kp REAL, xray REAL, xray_max6h REAL, protons REAL,
            r INTEGER, s INTEGER, g INTEGER);
        CREATE TABLE IF NOT EXISTS kp3h (t INTEGER PRIMARY KEY, kp REAL);
        -- WSPR (wspr.py), each fetch: paths of 1000 km or more worldwide in each amateur band
        -- (cells: no longer filled), and between this receiver's area and each ground station's
        CREATE TABLE IF NOT EXISTS wspr_band (
            t INTEGER, band INTEGER, paths INTEGER, cells INTEGER, snr REAL, PRIMARY KEY (t, band));
        CREATE TABLE IF NOT EXISTS wspr_gs (
            t INTEGER, gs INTEGER, band INTEGER, paths INTEGER, snr REAL, PRIMARY KEY (t, gs, band));
        """)
    con.execute("INSERT OR IGNORE INTO meta VALUES ('schema', ?)", (str(SCHEMA_VERSION),))


def bump(con, table, keys, adds, maxes=None, sets=None):
    """UPSERT: add `adds` to the row at `keys`, keep the max of `maxes`,
    overwrite `sets`."""
    maxes, sets = maxes or {}, sets or {}
    cols = list(keys) + list(adds) + list(maxes) + list(sets)
    vals = list(keys.values()) + list(adds.values()) + list(maxes.values()) + list(sets.values())
    upd = ["%s = %s + excluded.%s" % (c, c, c) for c in adds]
    upd += ["%s = CASE WHEN %s IS NULL OR excluded.%s > %s THEN excluded.%s ELSE %s END" % ((c,) * 6) for c in maxes]
    upd += ["%s = excluded.%s" % (c, c) for c in sets]
    con.execute("INSERT INTO %s (%s) VALUES (%s) ON CONFLICT(%s) DO UPDATE SET %s" % (
        table, ",".join(cols), ",".join("?" * len(cols)), ",".join(keys), ",".join(upd) or "%s=%s" % ((cols[0],) * 2)),
        vals)


def clean_reg(r):
    return re.sub(r"^\.+", "", (r or "").strip())


def gs_of(p):
    return p.get("id") if p and p.get("type") == "Ground station" else None


def ac_of(p):
    return p.get("id") if p and p.get("type") == "Aircraft" else None


def find_adsc_positions(node, out):
    """ADS-C basic reports anywhere in libacars' decoded tree."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k in ("basic_report", "basic_rpt") and isinstance(v, dict) and "lat" in v and "lon" in v:
                out.append((v["lat"], v["lon"], v.get("alt")))
            else:
                find_adsc_positions(v, out)
    elif isinstance(node, list):
        for v in node:
            find_adsc_positions(v, out)


# ACARS free-text position reports:
#   1) "N47123W122456" (DDMMm DDDMMm)
#   2) "N4712.3W12245.6" (DDMM.m DDDMM.m)
#   3) "N47.205W122.760" (decimal degrees)
#   4) "4712N12245W" (DDMM[NS] DDDMM[EW])
RE_POS = re.compile(r"\b([NS])\s?(\d{2})(\d{2})(\d)\s?,?\s?([EW])\s?(\d{3})(\d{2})(\d)\b")
RE_POS_DOT = re.compile(r"\b([NS])\s?(\d{2})(\d{2}\.\d+)\s?,?\s?([EW])\s?(\d{3})(\d{2}\.\d+)\b")
RE_POS_DEC = re.compile(r"\b([NS])\s?(\d{1,2}\.\d{2,5})\s?,?\s?([EW])\s?(\d{1,3}\.\d{2,5})\b")
RE_POS_REV = re.compile(r"\b(\d{2})(\d{2})([NS])\s?,?\s?(\d{3})(\d{2})([EW])\b")


def text_position(txt, lbl):
    """A position the aircraft gives in an ACARS downlink: only in labels
    that are position reports (H1/PR "POS", 4N, 16, 15, 5U, 10, 80)."""
    if not txt or not re.search(r"POS|^#?M?\d?PR", txt) and lbl not in ("16", "15", "4N", "5U", "10", "H1"):
        return None
    m = RE_POS.search(txt)
    if m:
        la = int(m[2]) + (int(m[3]) + int(m[4]) / 10) / 60
        lo = int(m[6]) + (int(m[7]) + int(m[8]) / 10) / 60
        if la <= 90 and lo <= 180 and int(m[3]) < 60 and int(m[7]) < 60:
            return (-la if m[1] == "S" else la, -lo if m[5] == "W" else lo)
    m = RE_POS_DOT.search(txt)
    if m:
        la_m, lo_m = float(m[3]), float(m[6])
        la, lo = int(m[2]) + la_m / 60, int(m[5]) + lo_m / 60
        if la <= 90 and lo <= 180 and la_m < 60 and lo_m < 60:
            return (-la if m[1] == "S" else la, -lo if m[4] == "W" else lo)
    m = RE_POS_DEC.search(txt)
    if m:
        la, lo = float(m[2]), float(m[4])
        if la <= 90 and lo <= 180:
            return (-la if m[1] == "S" else la, -lo if m[3] == "W" else lo)
    m = RE_POS_REV.search(txt)
    if m:
        la_m, lo_m = int(m[2]), int(m[5])
        la, lo = int(m[1]) + la_m / 60, int(m[4]) + lo_m / 60
        if la <= 90 and lo <= 180 and la_m < 60 and lo_m < 60:
            return (-la if m[3] == "S" else la, -lo if m[6] == "W" else lo)
    return None


class Ingest:
    def __init__(self, con, table):
        self.con = con
        self.table = table
        self.ac_cache = {}
        self.recent_msgs = {}
        self.listen_last = None     # (t, channels) from the newest receiver line

    def ac_key(self, gs, ac, h):
        """(key, icao, flight) for the aircraft side of a PDU."""
        lp = h.get("lpdu") or {}
        icao = ((lp.get("ac_info") or {}).get("icao")
                or (((lp.get("src") or {}).get("ac_info") or {}).get("icao"))
                or (((lp.get("dst") or {}).get("ac_info") or {}).get("icao")))
        n = lp.get("hfnpdu") or {}
        flight = (n.get("flight_id") or ((n.get("acars") or {}).get("flight")) or "").strip() or None
        if not icao and gs is not None and ac not in (None, 255):
            r = self.con.execute("SELECT icao, t FROM ac_ids WHERE gs=? AND ac=?", (gs, ac)).fetchone()
            if r and abs(h["_t"] - r[1]) < AC_ID_TTL:
                icao = r[0]
        icao = icao.upper() if icao else None
        key = icao or ("FLT:" + flight if flight else None)
        return key, icao, flight

    def aircraft(self, key, icao, flight, reg, t, gs, freq, snr, msgs=0, pos=0):
        if not key:
            return
        bump(self.con, "aircraft", {"key": key},
             {"pdus": 1, "msgs": msgs, "positions": pos},
             {"last": t, "best_snr": snr},
             {k: v for k, v in (("last_gs", gs), ("last_freq", freq)) if v is not None})
        self.con.execute("UPDATE aircraft SET first = COALESCE(MIN(first, ?), ?), "
                         "icao = COALESCE(?, icao), flight = COALESCE(?, flight), reg = COALESCE(?, reg) "
                         "WHERE key = ?", (t, t, icao, flight, reg or None, key))

    def receiver(self, r):
        """Count the seconds since the receiver's previous line as listened
        to on the previous line's channels (a dwell ends with "stop"), and
        record per-channel noise-floor telemetry if present."""
        t = r.get("t")
        if t is None:
            return
        prev = self.listen_last
        if prev and prev[2] != "stop" and 0 < t - prev[0] <= LISTEN_GAP + 30:
            self.add_listen(prev[0], t, prev[1])
        self.listen_last = (t, r.get("channels") or [], r.get("event"))
        nmap = r.get("noise_dbfs")
        if isinstance(nmap, dict):
            hour = int(t) // 3600 * 3600
            for fk, db in nmap.items():
                try:
                    bump(self.con, "channel_noise", {"hour": hour, "freq": round(float(fk), 1)},
                         {"noise_sum": float(db), "noise_n": 1})
                except (TypeError, ValueError):
                    pass

    def spacewx(self, s):
        """A reading from spacewx.py. NOAA revises the 3-hourly Kp, so the newest value wins."""
        t = int(s["t"])
        noaa = s.get("noaa") or {}
        self.con.execute("INSERT OR REPLACE INTO spacewx VALUES (?,?,?,?,?,?,?,?)",
                         (t, s.get("kp"), s.get("xray"), s.get("xray_max6h"), s.get("protons"),
                          noaa.get("R"), noaa.get("S"), noaa.get("G")))
        for kt, kp in s.get("kp3") or []:
            self.con.execute("INSERT INTO kp3h VALUES (?,?) ON CONFLICT(t) DO UPDATE SET kp = excluded.kp",
                             (int(kt), float(kp)))

    def wspr(self, w):
        t = int(w["t"])
        for b, s in (w.get("bands") or {}).items():
            self.con.execute("INSERT OR REPLACE INTO wspr_band VALUES (?,?,?,?,?)",
                             (t, int(b), s.get("paths"), s.get("cells"), s.get("snr")))
        for gs, bands in (w.get("gs") or {}).items():
            for b, (paths, snr) in bands.items():
                self.con.execute("INSERT OR REPLACE INTO wspr_gs VALUES (?,?,?,?,?)",
                                 (t, int(gs), int(b), int(paths), snr))

    def add_listen(self, t0, t1, chans):
        while t0 < t1:
            hour = int(t0) // 3600 * 3600
            end = min(t1, hour + 3600)
            for f in chans:
                bump(self.con, "listen", {"hour": hour, "freq": float(f)}, {"secs": end - t0})
            t0 = end

    def pdu(self, h):
        tt = h.get("t") or {}
        t = int(tt.get("sec") or 0)
        if not t:
            return
        h["_t"] = t
        hour = t // 3600 * 3600
        freq = round((h.get("freq") or 0) / 1000.0, 1)
        snr = None
        if h.get("sig_level") is not None and h.get("noise_level") is not None:
            snr = round(h["sig_level"] - h["noise_level"], 1)
        sp, lp, mp = h.get("spdu"), h.get("lpdu"), h.get("mpdu")
        if mp is not None and not mp.get("err"):
            return      # --output-mpdus: a good MPDU's header; its LPDUs follow as lines of their own
        err = bool((sp or lp or mp or {}).get("err", True))
        adds = {"pdus": 1, "errs": int(err)}
        br = h.get("bit_rate")
        if br in (300, 600, 1200, 1800):
            adds["b%d" % br] = 1
        if err:
            bump(self.con, "hourly", {"hour": hour, "freq": freq}, adds)
            return
        if snr is not None:
            b = max(SNR_MIN, min(SNR_MAX, int(round(snr))))
            bump(self.con, "snr_bins", {"hour": hour, "freq": freq, "bin": b}, {"n": 1})
        if sp:
            adds["spdus"] = 1
            self.squitter(sp, t, hour, freq, snr, h.get("freq_skew"))
        elif lp:
            src, dst = lp.get("src") or {}, lp.get("dst") or {}
            up = gs_of(src) is not None
            gs = gs_of(src) if up else gs_of(dst)
            ac = ac_of(dst) if up else ac_of(src)
            adds["up" if up else "down"] = 1
            if up and gs is not None:
                bump(self.con, "gs_heard", {"hour": hour, "gs": gs, "freq": freq}, {"up": 1},
                     {"best_snr": snr, "last": t})
                if h.get("freq_skew") is not None:
                    bump(self.con, "skew_stats", {"hour": hour, "gs": gs, "freq": freq},
                         {"skew_sum": float(h["freq_skew"]), "skew_n": 1})
            n_acars, n_pos, n_logon = self.lpdu(h, lp, t, freq, snr, gs, ac, up)
            adds["acars"], adds["pos"], adds["logons"] = n_acars, n_pos, n_logon
        bump(self.con, "hourly", {"hour": hour, "freq": freq}, adds)

    def squitter(self, sp, t, hour, freq, snr, skew=None):
        via = gs_of(sp.get("src") or {})
        if via is None:
            return
        bump(self.con, "gs_heard", {"hour": hour, "gs": via, "freq": freq}, {"spdus": 1},
             {"best_snr": snr, "last": t})
        if skew is not None:
            bump(self.con, "skew_stats", {"hour": hour, "gs": via, "freq": freq},
                 {"skew_sum": float(skew), "skew_n": 1})
        for s in sp.get("gs_status") or []:
            gs = gs_of(s.get("gs") or {})
            if gs is None:
                continue
            freqs = [round(float(f["freq"]), 1) for f in s.get("freqs") or [] if f.get("freq")]
            for f in freqs:
                bump(self.con, "net_hour", {"hour": hour, "gs": gs, "freq": f}, {"n": 1})
                self.con.execute(
                    "INSERT INTO net_freq (gs, freq, first, last, via, utc_sync) VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT(gs, freq) DO UPDATE SET last = MAX(last, excluded.last), "
                    "via = CASE WHEN excluded.last >= last THEN excluded.via ELSE via END, "
                    "utc_sync = CASE WHEN excluded.last >= last THEN excluded.utc_sync ELSE utc_sync END, "
                    "first = MIN(first, excluded.first)",
                    (gs, f, t, t, via, int(bool(s.get("utc_sync")))))
            self.con.execute(
                "INSERT INTO net_seen (gs, last, via, freqs) VALUES (?,?,?,?) ON CONFLICT(gs) DO UPDATE SET "
                "via = CASE WHEN excluded.last >= last THEN excluded.via ELSE via END, "
                "freqs = CASE WHEN excluded.last >= last THEN excluded.freqs ELSE freqs END, "
                "last = MAX(last, excluded.last)",
                (gs, t, via, json.dumps(freqs)))

    def lpdu(self, h, lp, t, freq, snr, gs, ac, up):
        n_acars = n_pos = n_logon = 0
        name = (lp.get("type") or {}).get("name") or ""
        n = lp.get("hfnpdu") or {}
        key, icao, flight = self.ac_key(gs, ac, h)
        # a logon confirm pairs the id it assigns with the address
        if "Logon confirm" in name and icao and lp.get("assigned_ac_id") is not None and gs is not None:
            self.con.execute("INSERT OR REPLACE INTO ac_ids VALUES (?,?,?,?)", (gs, lp["assigned_ac_id"], icao, t))
        if re.search(r"Logon|Logoff", name):
            n_logon = 1
            detail = (lp.get("reason") or {}).get("descr")
            self.con.execute("INSERT INTO events (t, kind, key, icao, flight, gs, freq, detail) VALUES (?,?,?,?,?,?,?,?)",
                             (t, name, key, icao, flight, gs, freq, detail))
        reg = None
        msgs = 0
        positions = []
        nt = (n.get("type") or {}).get("name") or ""
        if n.get("pos") and not up:
            p = n["pos"]
            if p.get("lat") is not None and abs(p["lat"]) <= 90 and abs(p["lon"]) <= 180 \
                    and (p["lat"], p["lon"]) != (0, 0):
                positions.append((p["lat"], p["lon"], None, "perf" if "Performance" in nt else "freqdata"))
                if n.get("freq_data"):
                    for fd in n["freq_data"]:
                        g = gs_of(fd.get("gs") or {})
                        # a slot our system table has no frequency for comes as {"id": N} alone
                        heard = {round(float(x["freq"]), 1) for x in fd.get("heard_on_freqs") or [] if x.get("freq")}
                        for x in fd.get("listening_on_freqs") or []:
                            if not x.get("freq"):
                                continue
                            f = round(float(x["freq"]), 1)
                            self.con.execute("INSERT INTO ac_heard VALUES (?,?,?,?,?,?,?)",
                                             (t, key, p["lat"], p["lon"], g, f, int(f in heard)))
        if "Performance" in nt and n.get("pdu_stats") and not up:
            ps = n["pdu_stats"]
            rx_ok = ps.get("mpdus_rx_ok_cnt") or {}
            rx_err = ps.get("mpdus_rx_err_cnt") or {}
            tx = ps.get("mpdus_tx_cnt") or {}
            self.con.execute(
                "INSERT INTO perf_stats VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (t, key, flight, gs, freq,
                 rx_ok.get("300bps", 0), rx_ok.get("600bps", 0),
                 rx_ok.get("1200bps", 0), rx_ok.get("1800bps", 0),
                 sum(rx_err.values()), sum(tx.values()),
                 ps.get("spdus_rx_ok_cnt", 0), ps.get("spdus_missed_cnt", 0),
                 (n.get("freq_search_cnt") or {}).get("cur_leg", 0),
                 (n.get("hfdl_disabled_duration") or {}).get("this_leg", 0),
                 (n.get("last_freq_change_cause") or {}).get("descr")))
        a = n.get("acars")
        if a and not a.get("err"):
            reg = clean_reg(a.get("reg"))
            flight = flight or (a.get("flight") or "").strip() or None
            if not key and flight:
                key = "FLT:" + flight
            txt = a.get("msg_text") or ""
            app = None
            for k in ("arinc622", "miam", "media-adv", "libacars"):
                if k in a:
                    app = k
                    break
            msn = a.get("msg_num")
            blk = a.get("blk_id")
            dk = (reg, msn, blk, txt)
            is_dup = (t - self.recent_msgs.get(dk, -1e9) <= DUP_WINDOW)
            if not is_dup:
                # Cross-run deduplication across 1-minute rollup timer invocations
                row = self.con.execute(
                    "SELECT 1 FROM messages WHERE t >= ? AND t <= ? AND reg=? AND "
                    "COALESCE(msn,'')=? AND COALESCE(blk,'')=? AND txt=? LIMIT 1",
                    (t - DUP_WINDOW, t + 5, reg or "", msn or "", blk or "", txt)).fetchone()
                is_dup = row is not None
            if not is_dup:
                self.recent_msgs[dk] = t
                self.con.execute(
                    "INSERT INTO messages (t, freq, gs, dir, key, icao, reg, flt, lbl, blk, msn, txt, app, snr, bitrate) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (t, freq, gs, "UL" if up else "DL", key, icao, reg, flight, a.get("label"), blk,
                     msn, txt, json.dumps(a.get(app))[:20000] if app else None, snr, h.get("bit_rate")))
                n_acars = msgs = 1
                if not up:
                    adsc = []
                    find_adsc_positions(a, adsc)
                    positions += [(la, lo, alt, "adsc") for la, lo, alt in adsc]
                    if not adsc:
                        q = text_position(txt, a.get("label"))
                        if q:
                            positions.append((q[0], q[1], None, "acars"))
        for la, lo, alt, src in positions:
            self.con.execute("INSERT INTO positions (t, key, icao, flight, lat, lon, alt, gs, freq, src, snr) "
                             "VALUES (?,?,?,?,?,?,?,?,?,?,?)", (t, key, icao, flight, la, lo, alt, gs, freq, src, snr))
            n_pos += 1
        self.aircraft(key, icao, flight, reg, t, gs, freq, None if up else snr, msgs, len(positions))
        return n_acars, n_pos, n_logon


# What a record of an unexpected shape raises. Trouble with the database itself (locked,
# full, damaged) is not here: that must stop the run, to be tried again.
BAD_RECORD = (ValueError, KeyError, TypeError, AttributeError, IndexError, OverflowError,
              sqlite3.ProgrammingError, sqlite3.InterfaceError, sqlite3.IntegrityError, sqlite3.DataError)


def ingest_file(con, ing, path, verbose=False):
    """Fold a file's new lines in, inside the caller's transaction. A record that cannot be
    read is undone, reported and passed over, so it never holds up the ones after it."""
    st = con.execute("SELECT offset FROM ingest_state WHERE file=?", (path,)).fetchone()
    off = st[0] if st else 0
    size = os.path.getsize(path)
    if size < off:          # replaced or truncated: read it again
        off = 0
    if size == off:
        return 0
    n = 0
    with open(path, "rb") as f:
        f.seek(off)
        data = f.read()
    end = data.rfind(b"\n") + 1
    if not con.in_transaction:
        con.execute("BEGIN")        # else releasing the first savepoint would commit it
    for raw in data[:end].splitlines():
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        con.execute("SAVEPOINT rec")
        try:
            if "hfdl" in d:
                ing.pdu(d["hfdl"])
                n += 1
            elif "receiver" in d:
                ing.receiver(d["receiver"])
            elif "spacewx" in d:
                ing.spacewx(d["spacewx"])
            elif "wspr" in d:
                ing.wspr(d["wspr"])
        except BAD_RECORD as e:
            con.execute("ROLLBACK TO rec")
            print("rollup: %s: passed over a record (%s: %s): %s" % (
                os.path.basename(path), type(e).__name__, e, raw[:300].decode("utf-8", "replace")), file=sys.stderr)
        con.execute("RELEASE rec")
    con.execute("INSERT OR REPLACE INTO ingest_state VALUES (?,?,?,?)", (path, off + end, size, int(time.time())))
    if verbose:
        print("%s: %d PDUs" % (os.path.basename(path), n))
    return n


def rollup(archive, db, verbose=False, table_path=None):
    os.makedirs(os.path.dirname(os.path.abspath(db)), exist_ok=True)
    con = sqlite3.connect(db, timeout=30)
    init_db(con)
    ing = Ingest(con, systable.parse(table_path))
    r = con.execute("SELECT value FROM meta WHERE key='listen_last'").fetchone()
    if r:
        ing.listen_last = tuple(json.loads(r[0]))
    total = 0
    files = sorted(glob.glob(os.path.join(archive, "*.jsonl")),
                   key=lambda p: (os.path.basename(p).startswith("hfdl-"), os.path.basename(p)))
    for p in files:
        with con:
            total += ingest_file(con, ing, os.path.abspath(p), verbose)
    with con:
        if ing.listen_last:
            con.execute("INSERT OR REPLACE INTO meta VALUES ('listen_last', ?)", (json.dumps(ing.listen_last),))
        con.execute("INSERT OR REPLACE INTO meta VALUES ('rollup', ?)", (str(int(time.time())),))
    con.close()
    return total


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description="HFDL Observatory rollup")
    ap.add_argument("--archive", default=os.path.join(here, "..", "archive"))
    ap.add_argument("--db", default=os.path.join(here, "observatory.db"))
    ap.add_argument("--system-table", default=None)
    ap.add_argument("--verbose", "-v", action="store_true")
    ap.add_argument("--no-spacewx", action="store_true", help="don't fetch NOAA space weather "
                    "(HFDL_SPACEWX=off in the settings does the same)")
    ap.add_argument("--no-wspr", action="store_true", help="don't fetch WSPR activity from wspr.live "
                    "(HFDL_WSPR=off in the settings does the same)")
    a = ap.parse_args()
    t0 = time.time()
    # outside data, each at most every few minutes; their lines are folded in just below
    fetches = (("spacewx", a.no_spacewx, lambda: spacewx.refresh(a.archive)),
               ("wspr", a.no_wspr, lambda: wspr.refresh(
                   a.archive, list(systable.parse(a.system_table)["stations"].values()),
                   wspr.station_from_settings())))      # the dashboard's --station, for its record
    for name, off, fetch in fetches:
        if not off:
            try:
                fetch()
            except Exception as e:  # noqa: the counts matter more than these
                print("%s: %s: %s" % (name, type(e).__name__, e), file=sys.stderr)
    n = rollup(a.archive, a.db, a.verbose, a.system_table)
    if a.verbose or n:
        print("rollup: %d PDUs in %.1f s" % (n, time.time() - t0))


if __name__ == "__main__":
    main()
