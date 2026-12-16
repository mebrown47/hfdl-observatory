#!/usr/bin/env python3
# Copyright (c) 2026 Mike Brown
# SPDX-License-Identifier: GPL-3.0-or-later
"""
hfdl-diagnose.py: why has the dashboard stopped counting?

Run it WHILE THE DASHBOARD IS STUCK, BEFORE RESTARTING ANYTHING, as the user who
installed hfdl-observatory (no sudo):

    python3 hfdl-diagnose.py

It takes about 4 minutes and writes hfdl-diagnose-<UTC time>.txt in the current
folder. Send that file back. If you have already restarted, run it anyway: the
logs of the earlier stall may still be there.

It watches each step between the radio and the page:
    receiver -> archive/*.jsonl -> rollup (every minute) -> observatory.db -> server -> browser
It changes no settings, restarts nothing and sends nothing anywhere. The rollup is
tried on a temporary copy of the database, which is deleted afterwards.

The report holds your settings (station ID, feed addresses), recent service logs, and
the ground stations and, if one record breaks the rollup, that one decoded record.
Your --station position and home folder name are blanked. Look it over before sending.

Options: --dir DIR (the hfdl-observatory folder)  --port N  --seconds N (watching time)
         -o FILE  --no-questions
"""
import argparse
import glob
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
from urllib.request import ProxyHandler, build_opener

UNITS = ["hfdl-receiver.service", "hfdl-rollup.timer", "hfdl-rollup.service", "hfdl-observatory.service"]
STALE = 180             # seconds: the rollup runs every 60
HOME = os.path.expanduser("~")
REPORT = []
FINDINGS = []
OPEN = build_opener(ProxyHandler({}))       # the local server, never through a proxy

# Run in a process of its own, so a hang is caught: it prints where it was stuck.
ROLLUP_TEST = r"""
import faulthandler, sys, time
faulthandler.dump_traceback_later(int(sys.argv[4]), exit=True)
sys.path.insert(0, sys.argv[1])
import rollup
t = time.time()
n = rollup.rollup(sys.argv[2], sys.argv[3])
print("ROLLUP-OK %d PDUs in %.1f s" % (n, time.time() - t))
"""
# Feeds unread records one at a time to find the one that fails or hangs.
RECORD_TEST = r"""
import faulthandler, glob, json, os, sqlite3, sys, traceback
src, archive, db, limit = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
sys.path.insert(0, src)
import rollup, systable
con = sqlite3.connect(db, timeout=5)
rollup.init_db(con)
ing = rollup.Ingest(con, systable.parse(None))
for p in sorted(glob.glob(os.path.join(archive, "*.jsonl"))):
    p = os.path.abspath(p)
    r = con.execute("SELECT offset FROM ingest_state WHERE file=?", (p,)).fetchone()
    off = r[0] if r else 0
    if os.path.getsize(p) < off:
        off = 0
    with open(p, "rb") as f:
        f.seek(off)
        for raw in f:
            at, off = off, off + len(raw)
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            faulthandler.dump_traceback_later(limit, exit=True)
            where = "%s at byte %d: %s" % (os.path.basename(p), at, raw[:3000].decode("utf-8", "replace").strip())
            with open(db + ".at", "w", encoding="utf-8") as g:
                g.write(where)
            try:
                if "hfdl" in d:
                    ing.pdu(d["hfdl"])
                elif "receiver" in d:
                    ing.receiver(d["receiver"])
            except Exception:
                print("BAD-RECORD " + where)
                traceback.print_exc(file=sys.stdout)
                sys.exit(3)
            faulthandler.cancel_dump_traceback_later()
print("RECORDS-OK")
"""


def out(text=""):
    REPORT.append(str(text))


def section(title):
    out("\n\n======== %s ========" % title)
    print("  " + title, flush=True)


def finding(text):
    FINDINGS.append(text)


def sh(cmd, timeout=30):
    """(exit status, output) of a command; never raises."""
    env = dict(os.environ, LC_ALL="C", SYSTEMD_PAGER="", SYSTEMD_COLORS="0")
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                           timeout=timeout, env=env)
        return p.returncode, p.stdout.decode("utf-8", "replace").rstrip()
    except subprocess.TimeoutExpired:
        return -1, "[no answer in %d s]" % timeout
    except OSError as e:
        return -1, "[%s]" % e


def show(cmd, timeout=30, tail=None):
    rc, text = sh(cmd, timeout)
    lines = text.splitlines()
    if tail and len(lines) > tail:
        lines = ["[... %d earlier lines]" % (len(lines) - tail)] + lines[-tail:]
    out("\n$ " + " ".join(cmd))
    out("\n".join(lines))
    if rc:
        out("[exit %s]" % rc)
    return text


def guarded(fn, *a):
    """A check that breaks is reported, and the rest still run."""
    try:
        return fn(*a)
    except Exception:
        out("[this check failed]\n" + traceback.format_exc())
        return None


def utc(t):
    return time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(t)) if t else "never"


def redact(s):
    s = re.sub(r"(--station(?:=|[ \t]+))[\"']?-?\d[\d.]*[ \t]*,[-\d., \t]*[\d.][\"']?", r"\1[position hidden]", s)
    if len(HOME) > 1:
        s = s.replace(HOME, "~")
    return s


def unit_args(unit):
    """A unit's command line with its settings filled in."""
    rc, text = sh(["systemctl", "--user", "show", "-p", "ExecStart", "--value", unit])
    m = re.search(r"argv\[\]=(.*?) ;", text)
    if rc or not m:
        return []
    try:
        return shlex.split(m[1])
    except ValueError:
        return m[1].split()


def opt(args, name, default=None):
    for i, a in enumerate(args):
        if a == name and i + 1 < len(args):
            default = args[i + 1]
        elif a.startswith(name + "="):
            default = a.split("=", 1)[1]
    return default


def settings():
    v = {}
    try:
        with open(os.path.join(HOME, ".config", "hfdl-observatory.env"), encoding="utf-8") as f:
            for line in f:
                m = re.match(r"\s*([A-Z_]+)=(.*)", line)
                if m:
                    v[m[1]] = m[2].strip().strip("\"'")
    except OSError:
        pass
    return v


def props(unit, *names):
    _, text = sh(["systemctl", "--user", "show", unit] + [x for n in names for x in ("-p", n)])
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def db_read(db):
    """What the database says now: time of the last rollup, PDUs, bytes read of each file."""
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=5)
    try:
        r = con.execute("SELECT value FROM meta WHERE key='rollup'").fetchone()
        n = con.execute("SELECT COALESCE(SUM(pdus), 0) FROM hourly").fetchone()[0]
        return {"rollup": int(r[0]) if r else None, "pdus": n,
                "offsets": dict(con.execute("SELECT file, offset FROM ingest_state"))}
    finally:
        con.close()


def api_read(port, path="/api/overview?hours=24", timeout=15):
    t = time.time()
    try:
        with OPEN.open("http://127.0.0.1:%d%s" % (port, path), timeout=timeout) as r:
            d = json.load(r)
        if d.get("error"):
            return {"error": d["error"], "ms": int(1000 * (time.time() - t))}
        return {"pdus": (d.get("totals") or {}).get("pdus"), "rollup": d.get("rollup"),
                "ms": int(1000 * (time.time() - t))}
    except Exception as e:  # noqa: the answer is the finding
        body = ""
        if hasattr(e, "read"):
            try:
                body = " " + e.read().decode("utf-8", "replace")[:300]
            except Exception:  # noqa
                pass
        return {"error": "%s: %s%s" % (type(e).__name__, e, body), "ms": int(1000 * (time.time() - t))}


def sample(c):
    s = {"t": time.time(), "size": 0, "unread": 0}
    files = {os.path.abspath(p): os.path.getsize(p) for p in glob.glob(os.path.join(c["archive"], "*.jsonl"))}
    s["size"] = sum(files.values())
    try:
        with open(os.path.join(c["archive"], "receiver.json"), encoding="utf-8") as f:
            r = json.load(f)
        s.update(rx_pdus=r.get("pdus_total"), rx_written=r.get("written"), band=r.get("band"))
    except (OSError, ValueError) as e:
        s["rx_error"] = str(e)
    try:
        d = db_read(c["db"])
        s.update(db_pdus=d["pdus"], rollup=d["rollup"])
        s["unread"] = sum(max(0, n - d["offsets"].get(p, 0)) for p, n in files.items())
    except sqlite3.Error as e:
        s["db_error"] = "%s: %s" % (type(e).__name__, e)
    s["api"] = api_read(c["port"])
    p = props("hfdl-rollup.service", "ActiveState", "MainPID")
    s["svc"], s["pid"] = p.get("ActiveState", "?"), int(p.get("MainPID") or 0)
    s["timer"] = props("hfdl-rollup.timer", "ActiveState").get("ActiveState", "?")
    return s


def proc_state(pid):
    """What a process is doing, as far as its own user may see."""
    out("\nprocess %d:" % pid)
    show(["ps", "-o", "pid,ppid,etime,time,stat,nlwp,wchan:32,args", "-p", str(pid)])
    for f in ("wchan", "syscall", "stack"):
        try:
            with open("/proc/%d/%s" % (pid, f)) as g:
                out("%s: %s" % (f, g.read().strip()))
        except OSError as e:
            out("%s: [%s]" % (f, e.strerror))
    try:
        for fd in sorted(os.listdir("/proc/%d/fd" % pid), key=int)[:60]:
            try:
                out("fd %s -> %s" % (fd, os.readlink("/proc/%d/fd/%s" % (pid, fd))))
            except OSError:
                pass
    except OSError as e:
        out("fds: [%s]" % e.strerror)


def questions():
    qs = ["When did the counts stop (date, time, and time zone)?",
          "Is the dashboard stuck right now, and has anything been restarted since it stopped?",
          "Where do you see the PDU counts still increasing (which command or window)?",
          "Which numbers stopped: the cards at the top, the live feed, the receiver panel, or all of them?",
          "What does the status text at the top of the page say (such as \"updated ... rollup ...\", or an error)?",
          "Does reloading the page fix it? Which browser, and is it on this computer or another?",
          "What exactly do you restart to clear it?"]
    print("\nA few questions first (press Enter to skip any):")
    for q in qs:
        try:
            a = input("  %s\n  > " % q)
        except EOFError:
            break
        out("Q: %s\nA: %s" % (q, a.strip() or "-"))
    print("\nCollecting (about 4 minutes, please leave it running):")


def system(c):
    out("UTC %s, local time zone %s" % (utc(time.time()), time.strftime("%Z %z")))
    for cmd in (["uname", "-srm"], ["uptime"], ["systemctl", "--version"], ["free", "-m"],
                ["df", "-h", c["dir"], tempfile.gettempdir()], ["df", "-i", c["dir"]]):
        show(cmd, tail=8)
    out("\npython %s, sqlite %s" % (sys.version.split()[0], sqlite3.sqlite_version))
    show(["git", "-C", c["dir"], "log", "-1", "--format=%h %cd %s"])
    show(["git", "-C", c["dir"], "status", "--short", "--branch"], tail=20)
    show(["loginctl", "show-user", str(os.getuid()), "-p", "Linger", "-p", "State"])
    du = shutil.disk_usage(c["dir"])
    if du.free < 200e6:
        finding("The disk holding the install is nearly full (%d MB free)." % (du.free / 1e6))


def services(c):
    for k, v in sorted(settings().items()):
        out("%s=%s" % (k, v))
    for u in UNITS:
        show(["systemctl", "--user", "status", "--no-pager", "-n", "0", u])
    show(["systemctl", "--user", "list-timers", "--all", "--no-pager"])
    show(["systemctl", "--user", "show", "hfdl-rollup.timer", "-p", "ActiveState", "-p", "SubState", "-p", "Result",
          "-p", "LastTriggerUSec", "-p", "NextElapseUSecMonotonic", "-p", "ActiveEnterTimestamp"])
    show(["systemctl", "--user", "show", "hfdl-rollup.service", "-p", "ActiveState", "-p", "SubState", "-p", "Result",
          "-p", "ExecMainStartTimestamp", "-p", "ExecMainExitTimestamp", "-p", "ExecMainStatus",
          "-p", "TimeoutStartUSec", "-p", "ExecStart"])
    _, text = sh(["ps", "-eo", "pid,user:16,lstart,etime,time,stat,args"])
    out("\nrelated processes:")
    mine = [x for x in text.splitlines()
            if re.search(r"hfdl|observatory/(server|rollup)\.py", x) and "hfdl-diagnose" not in x]
    out("\n".join(mine) or "[none]")
    if len([x for x in mine if re.search(r"python\S* \S*hfdl_receiver\.py", x)]) > 1:
        finding("More than one hfdl_receiver.py is running: one may be counting into a different archive.")
    _, text = sh(["ss", "-ltnp"])
    out("\nlistening on port %d:" % c["port"])
    out("\n".join(x for x in text.splitlines() if re.search(r":%d\s" % c["port"], x)) or "[nothing]")
    # do the three services use the same files?
    server, roll, rx = (unit_args(u) for u in ("hfdl-observatory.service", "hfdl-rollup.service",
                                               "hfdl-receiver.service"))
    paths = {"server --db": opt(server, "--db"), "rollup --db": opt(roll, "--db"),
             "server --archive": opt(server, "--archive"), "rollup --archive": opt(roll, "--archive"),
             "receiver --archive": opt(rx, "--archive")}
    out("\npaths in the installed services:")
    for k, v in paths.items():
        out("  %-19s %s" % (k, v))
    if len({v for k, v in paths.items() if k.endswith("--db") and v}) > 1:
        finding("The rollup and the server use different databases.")
    if len({v for k, v in paths.items() if k.endswith("--archive") and v}) > 1:
        finding("The services use different archive folders.")


def files(c):
    out("install %s\narchive %s\ndatabase %s" % (c["dir"], c["archive"], c["db"]))
    show(["ls", "-la", "--time-style=full-iso", c["archive"]], tail=40)
    show(["ls", "-la", "--time-style=full-iso", os.path.dirname(c["db"])])
    try:
        with open(os.path.join(c["archive"], "receiver.json"), encoding="utf-8") as f:
            r = json.load(f)
        r.pop("channel_stats", None)
        out("\nreceiver.json: " + json.dumps(r))
    except (OSError, ValueError) as e:
        out("\nreceiver.json: %s" % e)
    con = sqlite3.connect("file:%s?mode=ro" % c["db"], uri=True, timeout=5)
    try:
        out("journal mode: %s" % con.execute("PRAGMA journal_mode").fetchone()[0])
        ok = con.execute("PRAGMA quick_check").fetchone()[0]
        out("quick_check: %s" % ok)
        if ok != "ok":
            finding("The database is damaged: %s" % ok)
        for row in con.execute("SELECT key, value FROM meta"):
            out("meta %s = %s" % row)
        out("\nfile, bytes read by the rollup, size then, size now, last read")
        for p, off, size, t in con.execute("SELECT file, offset, size, updated FROM ingest_state ORDER BY file"):
            now = os.path.getsize(p) if os.path.exists(p) else "gone"
            out("  %s  %s  %s  %s  %s" % (p, off, size, now, utc(t)))
    finally:
        con.close()


def hours(c):
    """PDUs per hour, archive against database, over the last 24 hours."""
    start = int(time.time()) // 3600 * 3600 - 24 * 3600
    arch, future = {}, 0
    for p in glob.glob(os.path.join(c["archive"], "*.jsonl")):
        if os.path.getmtime(p) < start:
            continue
        with open(p, "rb") as f:
            for raw in f:
                try:
                    h = json.loads(raw)["hfdl"]
                    t = int(h["t"]["sec"])
                    if h.get("mpdu") and not h["mpdu"].get("err"):
                        continue
                except (ValueError, KeyError, TypeError):
                    continue
                if t >= start:
                    arch[t // 3600 * 3600] = arch.get(t // 3600 * 3600, 0) + 1
                future += t > time.time() + 300
    con = sqlite3.connect("file:%s?mode=ro" % c["db"], uri=True, timeout=5)
    try:
        dbh = dict(con.execute("SELECT hour, SUM(pdus) FROM hourly WHERE hour >= ? GROUP BY hour", (start,)))
    finally:
        con.close()
    out("hour                   archive  database")
    for h in sorted(set(arch) | set(dbh)):
        a, d = arch.get(h, 0), dbh.get(h, 0)
        out("%s  %7d  %8d%s" % (utc(h), a, d, "" if a == d else "   <-- differ by %d" % (a - d)))
    if future:
        finding("%d archived PDUs carry a time in the future: the clock may have jumped." % future)


def watch(c, secs):
    """Sample every step of the chain, through at least two rollups."""
    out("rx = receiver.json total; archive = bytes in archive/*.jsonl; unread = bytes the rollup has not read;")
    out("db = PDUs in the database; page = the 24 h total the server gives; rollup ages in seconds\n")
    out("UTC        rx    archive   unread       db  age     page  age    ms  rollup.service  timer")
    rows, end, pid_seen, bad = [], time.time() + secs, {}, None
    while True:
        s = sample(c)
        rows.append(s)
        a = s["api"]
        age = lambda r: "-" if not r else int(s["t"] - r)  # noqa: E731
        out("%s %5s %10s %8s %8s %4s %8s %4s %5s  %s%s  %s" % (
            time.strftime("%H:%M:%S", time.gmtime(s["t"])), s.get("rx_pdus", "-"), s["size"], s["unread"],
            s.get("db_pdus", "ERR"), age(s.get("rollup")), a.get("pdus", "ERR"), age(a.get("rollup")), a["ms"],
            s["svc"], " pid %d" % s["pid"] if s["pid"] else "", s["timer"]))
        for e in (s.get("db_error"), a.get("error"), s.get("rx_error")):
            if e and e != bad:
                out("         error: %s" % e)
                bad = e
        if s["pid"]:
            pid_seen.setdefault(s["pid"], []).append(s["t"])
        left = end - time.time()
        if left <= 0:
            break
        print("    watching: %3d s left  " % left, end="\r", flush=True)
        time.sleep(min(10, max(1, left)))
    print(" " * 40, end="\r")
    for pid, ts in pid_seen.items():
        if ts[-1] - ts[0] >= 45 and os.path.exists("/proc/%d" % pid):
            finding("A rollup (pid %d) is still running after at least %d s. Later rollups wait for it, so the "
                    "database stands still." % (pid, ts[-1] - ts[0]))
            proc_state(pid)
    return rows


def server_state(c):
    pid = int(props("hfdl-observatory.service", "MainPID").get("MainPID") or 0)
    if pid:
        proc_state(pid)
    _, text = sh(["ss", "-tnp"])
    conns = [x for x in text.splitlines() if re.search(r":%d\s" % c["port"], x)]
    states = {}
    for x in conns:
        states[x.split()[0]] = states.get(x.split()[0], 0) + 1
    out("\nconnections on port %d by state: %s" % (c["port"], states or "none"))
    for p in ("/healthz",):
        t = time.time()
        try:
            with OPEN.open("http://127.0.0.1:%d%s" % (c["port"], p), timeout=10) as r:
                out("%s: %s in %d ms" % (p, r.read(50).decode(), 1000 * (time.time() - t)))
        except Exception as e:  # noqa
            out("%s: %s" % (p, e))
    for p in ("/api/live", "/api/network", "/api/flights", "/api/propagation"):
        a = api_read(c["port"], p)
        out("%s: %s, %d ms" % (p, a.get("error") or "ok", a["ms"]))


def trial(c):
    """The rollup on a copy of the database: does it finish?"""
    tmp = tempfile.mkdtemp(prefix="hfdl-diagnose-")
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    code = os.path.join(c["dir"], "observatory")

    def copy(name):
        dst = os.path.join(tmp, name)
        src = sqlite3.connect("file:%s?mode=ro" % c["db"], uri=True, timeout=10)
        d = sqlite3.connect(dst)
        try:
            src.backup(d)
        finally:
            d.close()
            src.close()
        return dst

    def run(prog, db, limit, total):
        try:
            p = subprocess.run([sys.executable, "-c", prog, code, c["archive"], db, str(limit)], env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=total)
            return p.stdout.decode("utf-8", "replace")
        except subprocess.TimeoutExpired as e:
            return (e.stdout or b"").decode("utf-8", "replace") + "\n[stopped after %d s]" % total
    try:
        if shutil.disk_usage(tmp).free < 2 * os.path.getsize(c["db"]) + 50e6:
            out("not enough temporary space for a copy of the database: skipped")
            return
        text = run(ROLLUP_TEST, copy("a.db"), 60, 75)
        out(text.strip())
        if "ROLLUP-OK" in text:
            out("the rollup works on a copy of the database")
            return
        finding("The rollup does not finish on a copy of the database either: this is in the rollup or the data, "
                "not in the timer or a lock. See \"Trial rollup\".")
        db = copy("b.db")
        text = run(RECORD_TEST, db, 20, 120)
        out("\none record at a time:\n" + text.strip())
        if "BAD-RECORD" in text:
            finding("One archived record makes the rollup fail, so nothing after it is counted. See \"Trial rollup\".")
        elif "RECORDS-OK" not in text and os.path.exists(db + ".at"):
            with open(db + ".at", encoding="utf-8") as f:
                out("it was working on: " + f.read())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def history():
    """Every rollup the journal remembers: failures, slow runs, and gaps where none ran."""
    rc, text = sh(["journalctl", "--user", "-u", "hfdl-rollup.service", "--since", "-7 days", "--no-pager",
                   "-o", "short-unix"], timeout=90)
    starts, other, began, slow, fails, first = [], {}, None, [], [], None
    for line in text.splitlines():
        m = re.match(r"(\d+\.\d+) \S+ ([^:]+): (.*)", line)
        if not m:
            continue
        t, who, msg = float(m[1]), m[2], m[3]
        first = first or t
        if who.startswith("systemd") and msg.startswith("Starting "):
            starts.append(t)
            began = t
        elif who.startswith("systemd") and re.match(r"Finished |Failed to start ", msg):
            if began and t - began > 20:
                slow.append((began, t - began))
            if msg.startswith("Failed"):
                fails.append(t)
            began = None
        elif not re.match(r"rollup: \d+ PDUs in|.*Consumed .* CPU|.*Deactivated successfully", msg):
            k = re.sub(r"0x[0-9a-f]+", "0x..", msg)
            n, _ = other.get(k, (0, 0))
            other[k] = (n + 1, t)
    if not starts:
        out("no rollup runs in the user journal [exit %s]: %s" % (rc, text[:500]))
        return
    gaps = [(a, b - a) for a, b in zip(starts, starts[1:]) if b - a > STALE]
    if time.time() - starts[-1] > STALE:
        gaps.append((starts[-1], time.time() - starts[-1]))
    out("journal from %s: %d runs, the last at %s" % (utc(first), len(starts), utc(starts[-1])))
    out("failed runs: %d%s" % (len(fails), " (first %s, last %s)" % (utc(fails[0]), utc(fails[-1])) if fails else ""))
    for name, rows in (("runs longer than 20 s", slow), ("gaps of more than %d s between runs" % STALE, gaps)):
        out("%s: %d" % (name, len(rows)))
        for t, d in rows[-40:]:
            out("  %s  %.1f min" % (utc(t), d / 60))
    out("\nother messages (times seen, last seen):")
    for k, (n, t) in list(other.items())[-120:]:
        out("  %5d  %s  %s" % (n, utc(t), k))
    if fails:
        finding("%d rollups failed in the last 7 days, the latest at %s. See \"Rollup history\"."
                % (len(fails), utc(fails[-1])))
    if gaps:
        finding("%d gaps of more than 3 minutes without a rollup in the last 7 days; the longest %.0f min. "
                "(Sleep and shutdown make gaps too.)" % (len(gaps), max(d for _, d in gaps) / 60))


def logs():
    show(["journalctl", "--user", "-u", "hfdl-observatory.service", "--since", "-7 days", "--no-pager"], tail=100)
    show(["journalctl", "--user", "-u", "hfdl-rollup.timer", "--since", "-7 days", "--no-pager"], tail=60)
    show(["journalctl", "--user", "-u", "hfdl-receiver.service", "--since", "-3 days", "--no-pager"], timeout=60,
         tail=400)
    _, text = sh(["journalctl", "-k", "--since", "-7 days", "--no-pager"], timeout=60)
    hits = [x for x in text.splitlines()
            if re.search(r"PM: suspend|out of memory|oom-kill|I/O error|EXT4-fs error|clocksource", x, re.I)]
    out("\nkernel: sleep, memory, disk and clock messages:")
    out("\n".join(hits[-40:]) or "[none, or not readable by this user]")


def verdict(rows):
    a, z = rows[0], rows[-1]
    span = z["t"] - a["t"]
    grew = z["size"] > a["size"]
    counted = None not in (a.get("rx_pdus"), z.get("rx_pdus")) and z["rx_pdus"] > a["rx_pdus"]
    api = z["api"]
    stalled = False
    if counted and not grew:
        finding("The receiver is counting but the archive files are not growing.")
        stalled = True
    if not grew and not counted:
        finding("No new PDUs arrived while watching (%d s), so the counts had nothing to add." % span)
    if z.get("db_error"):
        finding("The database cannot be read: %s" % z["db_error"])
        stalled = True
    elif not z.get("rollup") or z["t"] - z["rollup"] > STALE:
        finding("THE ROLLUP HAS STOPPED: the last one finished at %s, with %d archived bytes still unread. "
                "The page's counts come from the rollup." % (utc(z.get("rollup")), z["unread"]))
        if z["timer"] != "active":
            finding("The rollup's timer is not running (%s)." % z["timer"])
        stalled = True
    elif min(r["unread"] for r in rows) > 0 and z["rollup"] > a["t"]:
        finding("The rollup runs but is not catching up: %d archived bytes unread at the start, %d at the end."
                % (a["unread"], z["unread"]))
        stalled = True
    if api.get("error"):
        finding("The dashboard server gives an error or no answer: %s" % api["error"])
        stalled = True
    elif z.get("rollup") and api.get("rollup") and z["rollup"] - api["rollup"] > STALE:
        finding("The server is showing older data than the database holds.")
        stalled = True
    if not stalled:
        finding("Every step up to the server was working while this ran. If the page was stuck at that moment, "
                "the problem is in the browser or between it and the server; otherwise the stall had cleared.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", default="")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--seconds", type=int, default=150)
    ap.add_argument("-o", dest="out", default="")
    ap.add_argument("--no-questions", action="store_true")
    a = ap.parse_args()
    if not sys.platform.startswith("linux"):
        sys.exit("this script is for the Linux install")
    if os.getuid() == 0:
        sys.exit("run this as the user who installed hfdl-observatory, without sudo")
    server, roll = unit_args("hfdl-observatory.service"), unit_args("hfdl-rollup.service")
    script = next((x for x in roll + server if x.endswith((".py",))), "")
    here = os.path.dirname(os.path.abspath(__file__))
    guess = [a.dir, os.path.dirname(os.path.dirname(script)) if script else "", here,
             os.path.join(HOME, "hfdl-observatory")]
    d = next((os.path.abspath(g) for g in guess if g and os.path.exists(os.path.join(g, "observatory", "rollup.py"))), "")
    if not d:
        sys.exit("hfdl-observatory not found: give its folder with --dir")
    # settings are not expanded in ExecStart, so OBSERVATORY_ARGS is read on its own; the last --port wins
    try:
        extra = shlex.split(settings().get("OBSERVATORY_ARGS", ""))
    except ValueError:
        extra = []
    use = [] if a.dir else server
    c = {"dir": d,
         "archive": os.path.abspath(opt(use, "--archive") or os.path.join(d, "archive")),
         "db": os.path.abspath(opt(use + extra if not a.dir else [], "--db")
                               or os.path.join(d, "observatory", "observatory.db")),
         "port": a.port or int(opt(server + extra, "--port", 8897))}
    path = os.path.abspath(a.out or time.strftime("hfdl-diagnose-%Y%m%d-%H%M%SZ.txt", time.gmtime()))
    try:
        open(path, "w", encoding="utf-8").close()
    except OSError as e:
        sys.exit("cannot write %s: %s" % (path, e.strerror))

    def save():
        head = ["hfdl-observatory diagnostic report, %s" % utc(time.time()), "", "======== Findings ========"]
        head += ["* " + f for f in dict.fromkeys(FINDINGS)] or ["(none)"]
        with open(path, "w", encoding="utf-8") as f:
            f.write(redact("\n".join(head + REPORT)) + "\n")
    try:
        if not a.no_questions and sys.stdin.isatty():
            out("\n\n======== Answers ========")
            questions()
        section("Watching the counts")
        rows = guarded(watch, c, a.seconds)
        if rows:
            guarded(verdict, rows)
        for title, fn, args in (("Services", services, (c,)), ("Dashboard server", server_state, (c,)),
                                ("Files and database", files, (c,)), ("PDUs per hour", hours, (c,)),
                                ("Trial rollup", trial, (c,)), ("Rollup history", history, ()),
                                ("System", system, (c,)), ("Logs", logs, ())):
            section(title)
            guarded(fn, *args)
    except KeyboardInterrupt:
        out("\n[stopped by the user]")
        print("\nstopped early")
    save()
    print("\nFindings:")
    for f in dict.fromkeys(FINDINGS):
        print("  * " + redact(f))
    print("\nPlease send back this file:\n  %s" % path)


if __name__ == "__main__":
    main()
