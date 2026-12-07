#!/usr/bin/env python3
# Copyright (c) 2026 Mike Brown
# SPDX-License-Identifier: GPL-3.0-or-later
"""
HFDL Observatory: the dashboard server

A small read-only HTTP server over the database rollup.py builds from the
archive. Stdlib only, no external assets. Adapted from the VDL2 Observatory.

  GET /                 Overview: receiver, stations, channels, map, live feed
  GET /propagation      when each ground station is heard here, and what aircraft hear
  GET /network          the network's frequencies, from squitters
  GET /flights          aircraft and their reported positions
  GET /messages         ACARS search; /api/messages.csv downloads
  GET /api/<page>       each page's data
  POST /api/receiver/band  switch receiver between auto and a manual band
  GET /map.json         the map's background (data/outlines.json)
  GET /healthz          ok

    server.py [--db PATH] [--archive DIR] [--port 8897] [--station LAT,LON]

It never talks to the receiver; run rollup.py on a timer to keep it current.
The live feed and the receiver panel read the archive directly.
"""

import argparse
import hashlib
import html as htmllib
import json
import os
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from urllib.request import urlopen

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import api  # noqa: E402
import systable  # noqa: E402
import views  # noqa: E402

PORT = 8897              # 8888-8896 are the other observatories' (iridium 8890, VDL2 8891, ...)
OUTLINES = os.path.join(HERE, "..", "data", "outlines.json")
IRIDIUM_PORT = 8890


def running_version():
    try:
        with open(os.path.join(HERE, "..", "VERSION")) as f:
            v = f.read().strip()
        if v:
            return v
    except OSError:
        pass
    try:
        v = subprocess.run(["git", "-C", HERE, "describe", "--tags", "--always", "--dirty"],
                           capture_output=True, text=True, timeout=5).stdout.strip()
        if v:
            return v
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


VERSION = running_version()
FOOTER = ('<footer style="color:var(--dim,#8b98a5);font-size:11.5px;text-align:center;margin:18px 0 22px">'
          'hfdl-observatory ' + htmllib.escape(VERSION) + ' · clean-room decoder: hfdl-rx (MIT) + libacars-2 (MIT) · '
          'map: Natural Earth</footer>\n')
_map_v = {}


def map_version():
    try:
        st = os.stat(OUTLINES)
    except OSError:
        return "none"
    key = (st.st_mtime_ns, st.st_size)
    if _map_v.get("key") != key:
        with open(OUTLINES, "rb") as f:
            _map_v.update(key=key, v=hashlib.md5(f.read()).hexdigest()[:10])
    return _map_v["v"]


def station_problem(text):
    parts = [x for x in (text or "").replace(" ", "").split(",") if x != ""]
    if len(parts) not in (2, 3):
        return "it needs two numbers (latitude, longitude) or three (with the antenna height in metres)"
    try:
        p = [float(x) for x in parts]
    except ValueError:
        return "it has something other than numbers in it"
    if not (-90 <= p[0] <= 90 and -180 <= p[1] <= 180):
        return "the latitude must be between -90 and 90 and the longitude between -180 and 180"
    return None


def parse_station(text):
    if not text or station_problem(text):
        return None
    p = [float(x) for x in text.replace(" ", "").split(",") if x != ""]
    return {"lat": p[0], "lon": p[1], "source": "from the settings"}


class State:
    station = None
    iridium_port = IRIDIUM_PORT
    _ir = {"t": 0, "v": None}
    table = None
    table_path = None
    table_mtime = None

    @classmethod
    def get_station(cls):
        """--station, else iridium-observatory's fix on this machine (asked every 10 min)."""
        if cls.station:
            return cls.station
        if not cls.iridium_port:
            return None
        if time.time() - cls._ir["t"] > 600:
            cls._ir["t"] = time.time()
            try:
                with urlopen("http://127.0.0.1:%d/api/sky" % cls.iridium_port, timeout=3) as r:
                    st = json.load(r).get("station") or {}
                cls._ir["v"] = ({"lat": float(st["lat"]), "lon": float(st["lon"]),
                                 "source": "from iridium-observatory on this machine"}
                                if st.get("lat") is not None else None)
            except (OSError, ValueError, KeyError, TypeError):
                cls._ir["v"] = None
        return cls._ir["v"]

    @classmethod
    def get_table(cls):
        """The system table, read again when the file changes."""
        try:
            m = os.stat(cls.table_path or systable.DEFAULT_PATH).st_mtime_ns
        except OSError:
            m = None
        if cls.table is None or m != cls.table_mtime:
            cls.table = systable.parse(cls.table_path)
            cls.table_mtime = m
        return cls.table


class Handler(BaseHTTPRequestHandler):
    db = os.path.join(HERE, "observatory.db")
    archive = os.path.join(HERE, "..", "archive")
    server_version = "hfdl-observatory"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype, cache="no-store", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", cache)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _page(self, html):
        html = html.replace("__MAP_V__", map_version())
        head, sep, tail = html.rpartition("</body>")
        self._send(200, head + FOOTER + sep + tail, "text/html; charset=utf-8")

    def _json(self, build, *a):
        try:
            self._send(200, json.dumps(build(*a), separators=(",", ":")), "application/json")
        except FileNotFoundError as e:
            self._send(200, json.dumps({"error": str(e)}), "application/json")
        except Exception as e:  # noqa: keep the server alive
            self._send(500, json.dumps({"error": "%s: %s" % (type(e).__name__, e)}), "application/json")

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        g = lambda k, d=None: (q.get(k) or [d])[0]  # noqa: E731
        T = State.get_table()
        pages = {"/": views.OVERVIEW, "/propagation": views.PROPAGATION, "/network": views.NETWORK,
                 "/flights": views.FLIGHTS, "/messages": views.MESSAGES}
        if u.path in pages:
            self._page(pages[u.path])
        elif u.path == "/api/overview":
            self._json(api.overview, self.db, self.archive, T, g("hours", 24), State.get_station())
        elif u.path == "/api/propagation":
            self._json(api.propagation, self.db, T, g("days", 7), g("band"), State.get_station(), self.archive)
        elif u.path == "/api/network":
            self._json(api.network, self.db, T, g("hours", 48))
        elif u.path == "/api/flights":
            self._json(api.flights, self.db, T, g("hours", 6), State.get_station())
        elif u.path == "/api/messages":
            self._json(api.messages, self.db, T, q)
        elif u.path == "/api/messages.csv":
            try:
                body = api.messages_csv(self.db, T, q)
            except Exception as e:  # noqa
                self._send(500, "error\n%s\n" % e, "text/csv; charset=utf-8")
                return
            self._send(200, body, "text/csv; charset=utf-8", extra={
                "Content-Disposition": 'attachment; filename="hfdl-messages-%s.csv"'
                % time.strftime("%Y%m%d-%H%M%S", time.gmtime())})
        elif u.path == "/api/live":
            self._json(lambda: {"receiver": api.receiver_status(self.archive), "live": api.live(self.archive, T)})
        elif u.path == "/map.json":
            try:
                with open(OUTLINES, "rb") as f:
                    body = f.read()
            except OSError:
                self._send(404, "no outlines", "text/plain")
                return
            self._send(200, body, "application/json", "public, max-age=86400")
        elif u.path == "/healthz":
            self._send(200, "ok", "text/plain")
        else:
            self._send(404, "not found", "text/plain")

    do_HEAD = do_GET

    def do_POST(self):
        u = urlparse(self.path)
        if u.path != "/api/receiver/band":
            self._send(404, json.dumps({"error": "not found"}), "application/json")
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > 4096:
            self._send(400, json.dumps({"error": "invalid request body"}), "application/json")
            return
        try:
            req = json.loads(self.rfile.read(n).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send(400, json.dumps({"error": "invalid JSON"}), "application/json")
            return
        mode = req.get("mode")
        if mode == "manual":
            mode = "fixed"
        if mode not in ("auto", "fixed"):
            self._send(400, json.dumps({"error": "mode must be 'auto' or 'manual'"}), "application/json")
            return
        band = None
        if mode == "fixed":
            try:
                band = int(req.get("band"))
            except (TypeError, ValueError):
                self._send(400, json.dumps({"error": "band must be an integer MHz band"}), "application/json")
                return
            T = State.get_table()
            if band not in systable.CENTRES or not systable.plan(T, band)[1]:
                self._send(400, json.dumps({"error": "unknown HFDL band: %s" % band}), "application/json")
                return
        cmd = {"mode": mode, "band": band, "t": round(time.time(), 3)}
        try:
            os.makedirs(self.archive, exist_ok=True)
            p = os.path.join(self.archive, "receiver_control.json")
            with open(p + ".tmp", "w") as f:
                json.dump(cmd, f, separators=(",", ":"))
            os.replace(p + ".tmp", p)
        except OSError as e:
            self._send(500, json.dumps({"error": str(e)}), "application/json")
            return
        self._send(200, json.dumps({"ok": True, **cmd}, separators=(",", ":")), "application/json")


def main():
    ap = argparse.ArgumentParser(description="HFDL Observatory server")
    ap.add_argument("--db", default=Handler.db)
    ap.add_argument("--archive", default=Handler.archive, help="the receiver's archive, for the live feed")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--station", default="", help="the receiver's location: LAT,LON (empty: ask iridium-observatory)")
    ap.add_argument("--iridium-port", type=int, default=IRIDIUM_PORT,
                    help="iridium-observatory on this host, for its location (0 = don't ask)")
    ap.add_argument("--system-table", default=None)
    a = ap.parse_args()
    State.station = parse_station(a.station)
    if a.station and not State.station:
        print("hfdl observatory: ignoring --station: %s" % station_problem(a.station), file=sys.stderr)
    State.iridium_port = a.iridium_port
    State.table_path = a.system_table
    Handler.db = a.db
    Handler.archive = a.archive
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print("hfdl observatory: http://%s:%d/  db=%s" % (a.host, a.port, a.db), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
