#!/usr/bin/env python3
# Copyright (c) 2026 Mike Brown
# SPDX-License-Identifier: GPL-3.0-or-later
"""
hfdl-receiver: HFDL off an Airspy HF+ (or any IQ source), through dumphfdl,
into the archive the HFDL Observatory reads.

    hfdl_receiver.py --band auto --archive ~/hfdl-archive
    hfdl_receiver.py --band 13 --udp 127.0.0.1:5556 --station-id XX-HFDL
    hfdl_receiver.py --iq-file cap.cs16 --format ci16 --rate 192000 --centre 8901
    hfdl_receiver.py --list-bands

It runs two programs and owns neither's decoding:

    source (airspyhf_rx, or --source-cmd)  ->  dumphfdl  ->  this program
                                                              |-> archive/hfdl-YYYYMMDD.jsonl
                                                              |-> UDP (acarshub, aggregators)
                                                              '-> archive/receiver.json (status)

dumphfdl's JSON is archived exactly as dumphfdl writes it, one object per
line, so a capture made with dumphfdl alone can be dropped into the archive
and the Observatory reads it the same way. The receiver adds lines of its own,
{"receiver": {...}}, saying which channels it listened to and when; that is
how the Observatory can tell "the band was closed" from "we weren't there".

Band choice (--band auto): the receiver keeps, for each band and UTC hour,
an average of PDUs per minute (archive/band-history.json). At the end of
each dwell it records the dwell's rate and moves to the band with the best
average for the current hour. An hour without a score borrows one from the
nearest hours that have one (up to NEAR hours away), so a band that has been
poor all evening isn't tried again just because the hour changed; a band with
no score near this hour goes first. A band not dwelt on for RETRY hours gets
one dwell, so a band that opens (8 or 10 MHz after dawn) is found. The cost
of a wrong guess is one dwell.
"""

import argparse
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "observatory"))
import systable  # noqa: E402

RATE = 768000
DEFAULT_AUTO_BANDS = [21, 17, 13, 11, 10, 8, 6, 5]
HEARTBEAT = 60          # s between "receiver" lines in the archive
EWMA = 0.3              # weight of a new dwell in a band's average
NEAR = 3                # hours either side an unscored hour may borrow from
RETRY = 3 * 3600        # s without a dwell after which a band is tried again


def log(*a):
    print(time.strftime("%H:%M:%SZ", time.gmtime()), *a, file=sys.stderr, flush=True)


def version():
    try:
        with open(os.path.join(HERE, "VERSION")) as f:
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


def find_dumphfdl(given):
    """The dumphfdl to run, and the environment it needs. A binary in a bin/
    with a lib/ beside it (hfdl-tools' layout) gets that lib/ on its path."""
    cands = [given] if given else []
    cands += [p for p in (os.environ.get("DUMPHFDL"),) if p]
    for d in os.environ.get("PATH", "").split(os.pathsep):
        cands.append(os.path.join(d, "dumphfdl"))
    cands.append(os.path.expanduser("~/hfdl-tools/bin/dumphfdl"))
    for c in cands:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            env = dict(os.environ)
            lib = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(c))), "lib")
            if os.path.basename(os.path.dirname(os.path.abspath(c))) == "bin" and os.path.isdir(lib) \
                    and os.path.abspath(c) not in ("/usr/bin/dumphfdl", "/usr/local/bin/dumphfdl"):
                env["LD_LIBRARY_PATH"] = lib + (":" + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else "")
            return os.path.abspath(c), env
    return None, None


def dumphfdl_version(path, env=None):
    """dumphfdl's own version, from its --version line
    ("dumphfdl 1.7.0 (libacars 2.2.1)" gives "1.7.0 (libacars 2.2.1)")."""
    try:
        r = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=5, env=env)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    for line in (r.stdout + "\n" + r.stderr).splitlines():
        m = re.match(r"\s*dumphfdl\s+(\S.*?)\s*$", line)
        if m:
            return m.group(1)
    return "unknown"


class Archive:
    """hfdl-YYYYMMDD.jsonl (UTC day of the line's own time), appended and
    flushed line by line, so the rollup never sees half a line for long."""

    def __init__(self, d):
        self.dir = d
        self.day = None
        self.f = None
        os.makedirs(d, exist_ok=True)

    def write(self, line, t):
        day = time.strftime("%Y%m%d", time.gmtime(t))
        if day != self.day:
            if self.f:
                self.f.close()
            self.f = open(os.path.join(self.dir, "hfdl-%s.jsonl" % day), "a", encoding="utf-8")
            self.day = day
        self.f.write(line.rstrip("\n") + "\n")
        self.f.flush()


class Udp:
    def __init__(self, dests):
        self.dests = []
        for d in dests:
            host, _, port = d.rpartition(":")
            self.dests.append((host.strip("[]"), int(port)))
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM) if self.dests else None
        self.addr = {}
        self.retry = {}

    def send(self, line):
        for d in self.dests:
            a = self.addr.get(d)
            if a is None:
                if time.time() < self.retry.get(d, 0):
                    continue
                try:
                    a = self.addr[d] = socket.getaddrinfo(d[0], d[1], socket.AF_INET, socket.SOCK_DGRAM)[0][4]
                except OSError as e:
                    self.retry[d] = time.time() + 10
                    log("udp %s:%d: %s; trying again in 10 s" % (d[0], d[1], e))
                    continue
            try:
                self.sock.sendto(line.encode("utf-8"), a)
            except OSError:
                self.addr.pop(d, None)


class BandHistory:
    """PDUs per minute by band and UTC hour, kept across restarts:
    {"6": {"3": 11.9, ...}, ..., "tried": {"6": unix time of its last dwell}}."""

    def __init__(self, path):
        self.path = path
        self.v = {}
        self.reason = ""
        try:
            with open(path) as f:
                self.v = json.load(f)
        except (OSError, ValueError):
            pass
        # bands scored before "tried" was kept count as just tried
        tried = self.v.setdefault("tried", {})
        for b in self.v:
            if b != "tried" and b not in tried:
                tried[b] = int(time.time())

    def get(self, band, hour):
        return self.v.get(str(band), {}).get(str(hour))

    def estimate(self, band, hour):
        """This hour's average, else the mean of the nearest scored hours
        within NEAR; None when there is none."""
        if self.get(band, hour) is not None:
            return self.get(band, hour)
        for d in range(1, NEAR + 1):
            near = [v for v in (self.get(band, (hour - d) % 24), self.get(band, (hour + d) % 24)) if v is not None]
            if near:
                return sum(near) / len(near)
        return None

    def add(self, band, hour, rate, now=None):
        h = self.v.setdefault(str(band), {})
        old = h.get(str(hour))
        h[str(hour)] = round(rate if old is None else (1 - EWMA) * old + EWMA * rate, 3)
        self.v.setdefault("tried", {})[str(band)] = int(now or time.time())
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.v, f, indent=1, sort_keys=True)
        os.replace(tmp, self.path)

    def choose(self, bands, hour, now=None):
        """A band with no score near this hour first (in the given order); then
        one not dwelt on for RETRY (the longest first); else the best estimate.
        self.reason says which."""
        now = now or time.time()
        for b in bands:
            if self.estimate(b, hour) is None:
                self.reason = "not tried near this hour"
                return b
        tried = self.v.get("tried", {})
        due = [b for b in bands if now - tried.get(str(b), now) >= RETRY]
        if due:
            b = min(due, key=lambda b: tried[str(b)])
            self.reason = "not tried for %.0f h" % ((now - tried[str(b)]) / 3600)
            return b
        b = max(bands, key=lambda b: self.estimate(b, hour))
        self.reason = "best" if self.get(b, hour) is not None else "best, from nearby hours"
        return b


class Receiver:
    def __init__(self, a):
        self.a = a
        self.table = systable.parse(a.system_table)
        self.archive = Archive(a.archive)
        self.udp = Udp(a.udp)
        self.history = BandHistory(os.path.join(a.archive, "band-history.json"))
        self.dumphfdl, self.env = find_dumphfdl(a.dumphfdl)
        if not self.dumphfdl:
            sys.exit("hfdl-receiver: dumphfdl not found (give --dumphfdl PATH)")
        self.version = version()
        self.dumphfdl_version = dumphfdl_version(self.dumphfdl, self.env)
        self.stop = threading.Event()
        self.procs = []
        self.status = {"version": self.version, "started": int(time.time()), "dumphfdl": self.dumphfdl,
                       "dumphfdl_version": self.dumphfdl_version,
                       "source": "file" if a.iq_file else ("cmd" if a.source_cmd else "airspyhf"),
                       "mode": "file" if a.iq_file else ("auto" if a.band == "auto" else "fixed"),
                       "restarts": 0, "pdus_total": 0}
        self.lock = threading.Lock()

    # -- one run of source | dumphfdl on one band
    def command(self, centre, chans):
        a = self.a
        fmt = {"cf32": "CF32", "ci16": "CS16", "cs16": "CS16", "cu8": "CU8"}[a.format]
        cmd = [self.dumphfdl, "--iq-file", a.iq_file or "-", "--sample-format", fmt,
               "--sample-rate", str(a.rate), "--centerfreq", "%g" % centre,
               "--system-table", a.system_table, "--utc",
               "--output", "decoded:json:file:path=-"]
        if a.station_id:
            cmd += ["--station-id", a.station_id]
        if a.debug:
            cmd += ["--output-corrupted-pdus"]
        cmd += ["%g" % f for f in chans]
        src = None
        if not a.iq_file:
            if a.source_cmd:
                src = shlex.split(a.source_cmd.format(freq_mhz="%.6f" % (centre / 1000), freq_khz="%g" % centre,
                                                      freq_hz=int(round(centre * 1000)), rate=a.rate))
            else:
                src = ["airspyhf_rx", "-f", "%.6f" % (centre / 1000), "-a", str(a.rate), "-r", "stdout"]
                if a.serial:
                    src += ["-s", a.serial]
                if a.lna:
                    src += ["-m", "on"]
                if a.agc:
                    src += ["-g", a.agc]
                if a.attenuation is not None:
                    src += ["-t", str(a.attenuation)]
        return src, cmd

    def mark(self, kind, band, centre, chans, **extra):
        t = time.time()
        rec = {"receiver": dict({"t": round(t, 3), "event": kind, "band": band, "centre_khz": centre,
                                 "channels": chans, "rate": self.a.rate, "station_id": self.a.station_id or None,
                                 "version": self.version, "dumphfdl_version": self.dumphfdl_version}, **extra)}
        self.archive.write(json.dumps(rec, separators=(",", ":")), t)

    def run_band(self, band, centre, chans, seconds, decide=None):
        """Decode one band until stopped or the input ends, or, with `seconds`,
        in dwells of that long. At the end of each dwell decide(pdus, secs, hour)
        names the next band: the same one keeps dumphfdl running into another
        dwell, any other ends this run. Returns (PDUs decoded, the next band or
        None if the run ended any other way)."""
        src_cmd, dec_cmd = self.command(centre, chans)
        log("band %s: centre %g kHz, %d channels: %s" % (band, centre, len(chans), " ".join("%g" % c for c in chans)))
        src = None
        try:
            if src_cmd:
                src = subprocess.Popen(src_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       start_new_session=True)
            dec = subprocess.Popen(dec_cmd, stdin=src.stdout if src else subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                   env=self.env, start_new_session=True)
        except OSError as e:
            log("cannot start: %s" % e)
            if src:
                self._kill(src)
            return -1, None
        if src:
            src.stdout.close()      # dumphfdl holds it now
        self.procs = [p for p in (src, dec) if p]
        threading.Thread(target=self._drain, args=(dec.stderr, "dumphfdl"), daemon=True).start()
        if src:
            threading.Thread(target=self._drain, args=(src.stderr, os.path.basename(src_cmd[0])), daemon=True).start()
        t0 = time.time()
        with self.lock:
            self.status.update(band=band, centre_khz=centre, channels=chans, since=int(t0),
                               pdus_band=0, last_pdu=None, last_squitter={}, heard_gs={})
        self.mark("start", band, centre, chans)
        self.write_status(force=True)
        n = 0
        last_beat = t0
        dwell = {"t0": t0, "n0": 0, "hour": time.gmtime(t0).tm_hour, "next": None}

        def watchdog():
            while not self.stop.is_set() and dec.poll() is None:
                if seconds and time.time() >= dwell["t0"] + seconds:
                    now = time.time()
                    nxt = decide(n - dwell["n0"], now - dwell["t0"], dwell["hour"]) if decide else None
                    if nxt is None or nxt == band:
                        dwell.update(t0=now, n0=n, hour=time.gmtime(now).tm_hour)
                    else:
                        dwell["next"] = nxt
                        break
                self.write_status()
                time.sleep(0.5)
            # dumphfdl first: stopped by SIGTERM it shuts down cleanly, but input
            # ending under it mid-run (the source killed first) can crash it
            for p in reversed(self.procs):
                self._kill(p)
        threading.Thread(target=watchdog, daemon=True).start()

        for line in dec.stdout:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                h = json.loads(line).get("hfdl") or {}
            except ValueError:
                continue
            t = (h.get("t") or {}).get("sec") or time.time()
            self.archive.write(line, t)
            self.udp.send(line)
            n += 1
            self.note(h, t)
            if time.time() - last_beat >= HEARTBEAT and not self.a.iq_file:
                self.mark("heartbeat", band, centre, chans, pdus=n)
                last_beat = time.time()
            self.write_status()
        for p in reversed(self.procs):
            self._kill(p)
        rc = dec.wait()
        if not self.a.iq_file:
            self.mark("stop", band, centre, chans, pdus=n, seconds=round(time.time() - t0))
        asked = self.stop.is_set() or dwell["next"] is not None     # we stopped it
        if src and not asked and src.poll() not in (0, None, -signal.SIGTERM, -signal.SIGKILL):
            log("%s exited with status %s" % (src_cmd[0], src.returncode))
        if rc not in (0, -signal.SIGTERM, -signal.SIGKILL):
            log("dumphfdl %s with status %s" % ("crashed while stopping" if asked else "exited", rc))
        return n, dwell["next"]

    def note(self, h, t):
        with self.lock:
            s = self.status
            s["pdus_band"] = s.get("pdus_band", 0) + 1
            s["pdus_total"] += 1
            s["last_pdu"] = int(t)
            sp = h.get("spdu") or {}
            src = sp.get("src") or (h.get("lpdu") or {}).get("src") or {}
            if src.get("type") == "Ground station" and src.get("id") is not None:
                s["heard_gs"]["%d" % src["id"]] = {"t": int(t), "freq_khz": (h.get("freq") or 0) / 1000}
                if sp and not sp.get("err"):
                    s["last_squitter"]["%d" % src["id"]] = int(t)

    def write_status(self, force=False):
        now = time.time()
        if not force and now - self.status.get("written", 0) < 5:
            return
        p = os.path.join(self.a.archive, "receiver.json")
        with self.lock:   # two threads write it: one at a time through the .tmp
            self.status["written"] = int(now)
            body = json.dumps(self.status, separators=(",", ":"))
            try:
                with open(p + ".tmp", "w") as f:
                    f.write(body)
                os.replace(p + ".tmp", p)
            except OSError:
                pass

    def _drain(self, stream, name):
        for line in stream:
            line = line.rstrip() if isinstance(line, str) else line.decode("utf-8", "replace").rstrip()
            if line and self.a.verbose:
                log("[%s] %s" % (name, line))
            elif line and any(w in line.lower() for w in ("error", "fail", "not found", "no devices", "unable")):
                log("[%s] %s" % (name, line))

    @staticmethod
    def _kill(p):
        if p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except OSError:
                pass
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except OSError:
                    pass

    # -- the loop
    def run(self):
        a = self.a
        if a.iq_file:
            centre = a.centre
            chans = [float(x) for x in a.channels.split(",")] if a.channels else \
                systable.plan(self.table, systable.band_of(centre), centre, half_width=a.rate / 2000 * 0.86)[1]
            self.run_band(systable.band_of(centre), centre, chans, None)
            self.write_status(force=True)
            return 0

        def decide(n, secs, hour):
            """The end of a dwell: score it, and name the band for the next."""
            rate = n / (secs / 60)
            self.history.add(band, hour, rate)
            nxt = self.history.choose(bands, time.gmtime().tm_hour)
            log("band %s: %d PDUs in %.0f min (%.2f/min); %s (%s)"
                % (band, n, secs / 60, rate, "staying" if nxt == band else "next: band %s" % nxt,
                   self.history.reason))
            return nxt
        if a.band == "auto":
            bands = [int(b) for b in a.bands.split(",")] if a.bands else DEFAULT_AUTO_BANDS
        else:
            bands = [int(a.band)]
        for b in bands:
            if b not in systable.CENTRES:
                sys.exit("hfdl-receiver: no band %s (try --list-bands)" % b)
        band = bands[0] if len(bands) == 1 else self.history.choose(bands, time.gmtime().tm_hour)
        failures = 0
        while not self.stop.is_set():
            centre, chans = systable.plan(self.table, band, a.centre if len(bands) == 1 else None)
            if a.channels and len(bands) == 1:
                chans = [float(x) for x in a.channels.split(",")]
            dwell = a.dwell * 60 if len(bands) > 1 else None
            t0 = time.time()
            n, nxt = self.run_band(band, centre, chans, dwell, decide if dwell else None)
            took = time.time() - t0
            self.write_status(force=True)
            if self.stop.is_set():
                break
            if nxt is not None:
                band = nxt          # auto chose another band
                failures = 0
                continue
            # the source or the decoder ended by itself
            self.status["restarts"] += 1
            if n < 0 or took < 60:
                failures += 1       # at once: wait, longer each time
                wait = min(300, 10 * 2 ** min(failures - 1, 5))
                log("the band ran %d s; starting again in %d s" % (took, wait))
                self.stop.wait(wait)
            else:
                failures = 0
                log("the band stopped after %d s; starting again" % took)
        return 0


def main():
    ap = argparse.ArgumentParser(description="HFDL receiver for the HFDL Observatory")
    ap.add_argument("--band", default="auto", help="a band in MHz (5, 8, 11, 13, 17, 21 ...) or auto (default)")
    ap.add_argument("--bands", default="", help="the bands auto chooses among, e.g. 21,17,13,11 (default %s)"
                    % ",".join(map(str, DEFAULT_AUTO_BANDS)))
    ap.add_argument("--dwell", type=float, default=15, help="minutes on a band before auto chooses again (default 15)")
    ap.add_argument("--centre", "--center", type=float, default=None, help="centre in kHz (default: the band plan's)")
    ap.add_argument("--channels", default="", help="channels in kHz, comma-separated (default: every system-table "
                    "frequency in the window)")
    ap.add_argument("--archive", default=os.path.join(HERE, "archive"))
    ap.add_argument("--udp", action="append", default=[], help="HOST:PORT for dumphfdl JSON (repeatable)")
    ap.add_argument("--station-id", default="", help="station id in the JSON (dumphfdl --station-id)")
    ap.add_argument("--system-table", default=os.path.abspath(systable.DEFAULT_PATH))
    ap.add_argument("--dumphfdl", default="", help="path to dumphfdl (default: $DUMPHFDL, PATH, ~/hfdl-tools/bin)")
    ap.add_argument("--serial", default="", help="Airspy HF+ serial number")
    ap.add_argument("--lna", action="store_true", help="HF+ preamplifier on")
    ap.add_argument("--agc", choices=["on", "off"], default=None, help="HF+ AGC")
    ap.add_argument("--attenuation", type=int, default=None, help="HF+ attenuator 0..8 (6 dB steps)")
    ap.add_argument("--source-cmd", default="", help="another IQ source: a command writing IQ to stdout, with "
                    "{freq_mhz} {freq_khz} {freq_hz} {rate} filled in; give --rate and --format to match")
    ap.add_argument("--iq-file", default="", help="decode a recording instead (give --centre and --rate)")
    ap.add_argument("--rate", type=int, default=RATE, help="sample rate (default 768000)")
    ap.add_argument("--format", default="cf32", choices=["cf32", "ci16", "cs16", "cu8"])
    ap.add_argument("--debug", action="store_true", help="also archive PDUs that failed CRC "
                    "(the evidence that a quiet band is open but weak)")
    ap.add_argument("--list-bands", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true", help="log dumphfdl's and the source's own messages")
    ap.add_argument("--version", action="store_true")
    a = ap.parse_args()
    if a.version:
        print("hfdl-receiver", version())
        return 0
    if a.list_bands:
        t = systable.parse(a.system_table)
        print("system table version %s, %d ground stations" % (t["version"], len(t["stations"])))
        print("band  centre kHz  channels")
        for b in sorted(systable.CENTRES):
            c, ch = systable.plan(t, b)
            if ch:
                print("%4d  %10g  %s" % (b, c, " ".join("%g" % f for f in ch)))
        return 0
    if a.iq_file and a.centre is None:
        ap.error("--iq-file needs --centre (kHz)")
    r = Receiver(a)

    def bye(*_):
        r.stop.set()
        for p in reversed(r.procs):
            Receiver._kill(p)
    signal.signal(signal.SIGTERM, bye)
    signal.signal(signal.SIGINT, bye)
    log("hfdl-receiver %s: dumphfdl %s (%s), archive %s" % (r.version, r.dumphfdl_version, r.dumphfdl, a.archive))
    try:
        return r.run()
    finally:
        for p in reversed(r.procs):     # never leave the radio held
            Receiver._kill(p)


if __name__ == "__main__":
    sys.exit(main())
