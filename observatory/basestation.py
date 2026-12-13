#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""BaseStation (SBS) output: aircraft positions from HFDL as SBS "MSG,3" lines.

Positions come from the same places the rollup takes them (rollup.py):
  * HFNPDU performance and frequency data (the aircraft's own position report),
  * ADS-C basic reports (with altitude), and
  * coordinates in ACARS position reports.
SBS keys each line on the aircraft's 24-bit ICAO address. HFDL names an aircraft by a
per-ground-station id; logons pair that id with the address, so a position is sent only
once its aircraft's address is known: in the PDU itself, or from a logon heard earlier
(up to rollup.AC_ID_TTL ago). The callsign is the aircraft's latest flight id.

Speed and heading come from two positions of the same aircraft at least 10 s apart.

Destinations, as vdl2-observatory's --basestation:
  PORT        a server on that port that tools (tar1090, Virtual Radar Server) connect to
  HOST:PORT   pushed to that host as a TCP client, reconnecting by itself
"""
import json
import math
import os
import socket
import threading
import time

from rollup import AC_ID_TTL, ac_of, find_adsc_positions, gs_of, text_position

RETRY = 10              # seconds between connection attempts to a HOST:PORT
SEND_TIMEOUT = 5        # a destination that takes longer than this to accept a line is dropped
TRACK_MAX = 500         # aircraft remembered for speed and heading


def log(msg):
    print("%s basestation: %s" % (time.strftime("%H:%M:%SZ", time.gmtime()), msg), flush=True)


def parse_dest(d):
    """"30003" -> (None, 30003): a server; "host:22033" -> ("host", 22033): a client."""
    d = d.strip()
    host, sep, port = d.rpartition(":")
    if not sep:
        host, port = None, d
    port = int(port)
    if not 0 < port < 65536:
        raise ValueError("port out of range: %s" % d)
    return (host.strip("[]") or None) if host is not None else None, port


def distance_nm(la1, lo1, la2, lo2):
    p1, p2 = math.radians(la1), math.radians(la2)
    dp, dl = p2 - p1, math.radians(lo2 - lo1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 3440.065 * math.asin(min(1.0, math.sqrt(a)))


def bearing(la1, lo1, la2, lo2):
    p1, p2, dl = math.radians(la1), math.radians(la2), math.radians(lo2 - lo1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


class Tracker:
    """What a PDU says about aircraft positions: [(icao, flight, lat, lon, alt_ft, t)]."""

    def __init__(self, path=None):
        self.path = path        # where the pairings are kept across restarts
        self.ac_ids = {}        # (gs, ac id) -> (icao, t of the logon)
        self.flights = {}       # icao -> latest flight id
        if path:
            try:
                with open(path, encoding="utf-8") as f:
                    for k, v in json.load(f).items():
                        gs, ac = k.split(",")
                        self.ac_ids[(int(gs), int(ac))] = (v[0], int(v[1]))
            except (OSError, ValueError, IndexError):
                pass

    def _save(self, now):
        self.ac_ids = {k: v for k, v in self.ac_ids.items() if now - v[1] < AC_ID_TTL}
        if not self.path:
            return
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"%d,%d" % k: list(v) for k, v in self.ac_ids.items()}, f)
            os.replace(tmp, self.path)
        except OSError:
            pass

    @staticmethod
    def _icao(lp):
        for node in (lp, lp.get("src") or {}, lp.get("dst") or {}):
            ic = (node.get("ac_info") or {}).get("icao")
            if ic:
                return ic.upper()
        return None

    def positions(self, h):
        lp = h.get("lpdu")
        if not lp or lp.get("err"):
            return []
        t = int((h.get("t") or {}).get("sec") or time.time())
        src, dst = lp.get("src") or {}, lp.get("dst") or {}
        up = gs_of(src) is not None
        gs = gs_of(src) if up else gs_of(dst)
        ac = ac_of(dst) if up else ac_of(src)
        icao = self._icao(lp)
        name = (lp.get("type") or {}).get("name") or ""
        if "Logon confirm" in name and icao and lp.get("assigned_ac_id") is not None and gs is not None:
            self.ac_ids[(gs, lp["assigned_ac_id"])] = (icao, t)
            self._save(t)
        if not icao and gs is not None and ac not in (None, 255):
            known = self.ac_ids.get((gs, ac))
            if known and abs(t - known[1]) < AC_ID_TTL:
                icao = known[0]
        n = lp.get("hfnpdu") or {}
        a = n.get("acars") or {}
        flight = (n.get("flight_id") or a.get("flight") or "").strip()
        if icao and flight:
            self.flights[icao] = flight
        if not icao or up:
            return []           # an uplink's positions are not the aircraft's own report
        found = []
        p = n.get("pos")
        if p and p.get("lat") is not None and abs(p["lat"]) <= 90 and abs(p["lon"]) <= 180 \
                and (p["lat"], p["lon"]) != (0, 0):
            found.append((p["lat"], p["lon"], None))
        if a and not a.get("err"):
            adsc = []
            find_adsc_positions(a, adsc)
            found += [(la, lo, alt) for la, lo, alt in adsc]
            if not adsc:
                q = text_position(a.get("msg_text") or "", a.get("label"))
                if q:
                    found.append((q[0], q[1], None))
        fl = self.flights.get(icao, "")
        return [(icao, fl, la, lo, alt, t) for la, lo, alt in found]


class BaseStation:
    def __init__(self, dests):
        self.servers = []       # listening sockets
        self.clients = []       # connected sockets from tools, and pushed connections
        self.push = {}          # (host, port) -> socket or None
        self.retry = {}         # (host, port) -> time of the next attempt
        self.lock = threading.Lock()
        self.track = {}         # icao -> (lat, lon, t)
        self.sent = 0
        for d in dests:
            host, port = parse_dest(d)
            if host is None:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    s.bind(("", port))
                    s.listen(8)
                except OSError as e:
                    log("cannot serve on port %d: %s" % (port, e))
                    s.close()
                    continue
                self.servers.append(s)
                threading.Thread(target=self._accept, args=(s,), daemon=True).start()
                log("serving SBS on port %d" % port)
            else:
                self.push[(host, port)] = None
                log("pushing SBS to %s:%d" % (host, port))
        if self.push:
            threading.Thread(target=self._connect_loop, daemon=True).start()

    def _accept(self, srv):
        while True:
            try:
                c, addr = srv.accept()
            except OSError:
                return
            c.settimeout(SEND_TIMEOUT)
            with self.lock:
                self.clients.append(c)
            log("%s:%d connected" % addr[:2])

    def _connect_loop(self):
        while True:
            for d in list(self.push):
                if self.push[d] is not None or time.time() < self.retry.get(d, 0):
                    continue
                try:
                    s = socket.create_connection(d, timeout=SEND_TIMEOUT)
                    s.settimeout(SEND_TIMEOUT)
                    with self.lock:
                        self.push[d] = s
                    log("connected to %s:%d" % d)
                except OSError as e:
                    self.retry[d] = time.time() + RETRY
                    log("%s:%d: %s; trying again in %d s" % (d[0], d[1], e, RETRY))
            time.sleep(1)

    def _derive(self, icao, lat, lon, t):
        """(ground speed kt, track deg) from the aircraft's previous position, or None."""
        prev = self.track.get(icao)
        self.track[icao] = (lat, lon, t)
        if len(self.track) > TRACK_MAX:
            del self.track[min(self.track, key=lambda k: self.track[k][2])]
        if not prev:
            return None
        dt = t - prev[2]
        if not 10 <= dt < 7200:
            return None
        kt = distance_nm(prev[0], prev[1], lat, lon) / (dt / 3600.0)
        if not 0.5 < kt < 700:
            return None
        return kt, bearing(prev[0], prev[1], lat, lon)

    @staticmethod
    def line(icao, flight, lat, lon, alt, t, motion=None):
        """One SBS MSG,3 line (22 fields): MSG,3,session,aircraft,hex,flight id,
        date/time generated, date/time logged, callsign, altitude, ground speed, track,
        lat, lon, vertical rate, squawk, alert, emergency, SPI, on ground."""
        tm = time.gmtime(t)
        d, tt = time.strftime("%Y/%m/%d", tm), time.strftime("%H:%M:%S.000", tm)
        return "MSG,3,1,1,%s,1,%s,%s,%s,%s,%s,%s,%s,%s,%.6f,%.6f,,,,,,0\r\n" % (
            icao, d, tt, d, tt, flight or "",
            "%d" % alt if alt is not None else "",
            "%.0f" % motion[0] if motion else "", "%.0f" % motion[1] if motion else "",
            lat, lon)

    def send_positions(self, found):
        for icao, flight, lat, lon, alt, t in found:
            msg = self.line(icao, flight, lat, lon, alt, t, self._derive(icao, lat, lon, t)).encode("ascii")
            with self.lock:
                for c in list(self.clients):
                    try:
                        c.sendall(msg)
                    except OSError:
                        self.clients.remove(c)
                        c.close()
                for d, s in self.push.items():
                    if s is None:
                        continue
                    try:
                        s.sendall(msg)
                    except OSError as e:
                        self.push[d] = None
                        self.retry[d] = time.time() + RETRY
                        s.close()
                        log("%s:%d: %s; reconnecting" % (d[0], d[1], e))
            self.sent += 1
