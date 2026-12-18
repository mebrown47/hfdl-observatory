#!/usr/bin/env python3
# Copyright (c) 2026 Mike Brown
# SPDX-License-Identifier: GPL-3.0-or-later
"""
hfdl-receiver: HFDL off an Airspy HF+ (or any IQ source), through our clean-room
C11 decoder (decoder/hfdl-rx), into the archive the HFDL Observatory reads.

    hfdl_receiver.py --band auto --archive ~/hfdl-archive
    hfdl_receiver.py --band 13 --udp 127.0.0.1:5556 --station-id XX-HFDL
    hfdl_receiver.py --iq-file cap.cs16 --format ci16 --rate 192000 --centre 8901
    hfdl_receiver.py --list-bands

Pipeline:
    Airspy HF+ (direct libairspyhf inside hfdl-rx, or --source-cmd)
        -> decoder/hfdl-rx
        -> hfdl_receiver.py
            |-> archive/hfdl-YYYYMMDD.jsonl  (HFDL PDUs + receiver heartbeats + noise floor)
            |-> UDP                          (acarshub, aggregators)
            '-> archive/receiver.json        (live status + per-channel S-meter)

Band choice (--band auto):
  * Keeps an EWMA of PDUs/min by band and UTC hour in archive/band-history.json.
  * Borrows nearby hours (within NEAR=3 h) so poor bands are not re-toured every
    hour; probes stale bands after RETRY=3 h.
  * Fast-probe scouting (--probe-mins, default 2.5 min): because active ground
    stations squitter every 32 s, a band with 0 PDUs after 2.5 min exits early
    instead of wasting a full 15-minute dwell.
  * Squitter-guided awareness: tracks which bands ground stations advertise as
    on-air in decoded SPDUs, prioritizing active bands when exploring.
"""

import argparse
import json
import os
import queue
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
import basestation  # noqa: E402

RATE = 768000
DEFAULT_AUTO_BANDS = [21, 17, 13, 11, 10, 8, 6, 5]
HEARTBEAT = 60          # s between "receiver" lines in the archive
STATS_INTERVAL = 10     # s between hfdl-rx channel noise/power telemetry updates
EWMA = 0.3              # weight of a new dwell in a band's average
NEAR = 3                # hours either side an unscored hour may borrow from
RETRY = 3 * 3600        # s without a dwell after which a band is tried again
ACTIVE_BAND_TTL = 2 * 3600  # s an SPDU-advertised band stays marked active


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


def find_decoder(given=""):
    """Locate the HFDL decoder binary (prefers clean-room decoder/hfdl-rx, falls
    back to PATH hfdl-rx, or a user-specified binary)."""
    cands = [given] if given else []
    for var in ("HFDL_DECODER", "DUMPHFDL"):
        if os.environ.get(var):
            cands.append(os.environ[var])
    cands.append(os.path.join(HERE, "decoder", "hfdl-rx"))
    for d in os.environ.get("PATH", "").split(os.pathsep):
        cands.append(os.path.join(d, "hfdl-rx"))
    for d in os.environ.get("PATH", "").split(os.pathsep):
        cands.append(os.path.join(d, "dumphfdl"))
    cands.append(os.path.expanduser("~/hfdl-tools/bin/dumphfdl"))
    for c in cands:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            env = dict(os.environ)
            lib = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(c))), "lib")
            if os.path.basename(os.path.dirname(os.path.abspath(c))) == "bin" and os.path.isdir(lib) \
                    and os.path.abspath(c) not in ("/usr/bin/dumphfdl", "/usr/local/bin/dumphfdl",
                                                   "/usr/bin/hfdl-rx", "/usr/local/bin/hfdl-rx"):
                env["LD_LIBRARY_PATH"] = lib + (":" + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else "")
            return os.path.abspath(c), env
    return None, None


# Backwards-compatible aliases
find_dumphfdl = find_decoder


def decoder_can_retune(path, env=None):
    """Whether the decoder takes --control-stdin (tune to another band without closing the radio)."""
    try:
        r = subprocess.run([path, "--help"], capture_output=True, text=True, timeout=5, env=env)
    except (OSError, subprocess.SubprocessError):
        return False
    return "--control-stdin" in r.stdout + r.stderr


def decoder_version(path, env=None):
    """Query decoder --version line ("hfdl-rx 0.2.0 (libacars 2.2.1)" -> "0.2.0 (libacars 2.2.1)")."""
    try:
        r = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=5, env=env)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    for line in (r.stdout + "\n" + r.stderr).splitlines():
        m = re.match(r"\s*(?:hfdl-rx|dumphfdl)\s+(\S.*?)\s*$", line)
        if m:
            return m.group(1)
    return "unknown"


dumphfdl_version = decoder_version


def is_clean_room(path, ver_str=""):
    return os.path.basename(path) == "hfdl-rx" or "hfdl-rx" in (ver_str or "")


def _usb_ids():
    """Return set of lower-case 'vid:pid' strings for attached USB devices."""
    ids = set()
    root = "/sys/bus/usb/devices"
    try:
        for name in os.listdir(root):
            vp = os.path.join(root, name, "idVendor")
            pp = os.path.join(root, name, "idProduct")
            if os.path.isfile(vp) and os.path.isfile(pp):
                with open(vp) as f1, open(pp) as f2:
                    ids.add("%s:%s" % (f1.read().strip().lower(), f2.read().strip().lower()))
    except OSError:
        pass
    if not ids:
        try:
            out = subprocess.run(["lsusb"], capture_output=True, text=True, timeout=3).stdout
            for m in re.finditer(r"ID\s+([0-9a-fA-F]{4}:[0-9a-fA-F]{4})", out):
                ids.add(m.group(1).lower())
        except (OSError, subprocess.SubprocessError):
            pass
    return ids


SDRPLAY_PROFILE = {
    "kind": "soapysdr", "label": "SDRplay RSP (SoapySDRPlay3)",
    "soapysdr": "driver=sdrplay", "rate": 2000000, "agc": "on",
    "gain_elements": "RFGR=0", "soapy_settings": "rfnotch_ctrl=true,dabnotch_ctrl=true",
}
MIRI_PROFILE = {
    "kind": "soapysdr", "label": "Mirics MSi2500 / RSP1 clone (SoapyMiri)",
    "soapysdr": "driver=miri", "rate": 2000000, "gain": 8.0,
}
# SoapySDR drivers never auto-selected: not radios, or radios on another machine
SOAPY_SKIP = {"audio", "remote"}
# Other SoapySDR drivers whose radios can tune HFDL's 2.9-22 MHz without an upconverter,
# and so may be picked automatically (rtlsdr: direct sampling or an RTL-SDR Blog V4).
# Anything else (airspy R2/Mini, bladerf, plutosdr, uhd, ...) is only used when named
# with --soapysdr.
SOAPY_HF = {"airspyhf", "hackrf", "lime", "redpitaya", "rtlsdr"}
SDRPLAY_HELP = "see docs/SDRPLAY-SETUP.md: SDRplay API v3 and SoapySDRPlay3"


def parse_soapy_line(line):
    """One line of `hfdl-rx --list-devices` ("key=value,key=value") -> dict."""
    d = {}
    for part in line.strip().split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            d[k.strip()] = v.strip()
    return d


def list_soapy_devices(decoder, env=None, timeout=20):
    """SoapySDR devices the decoder can see, as dicts of enumeration args ([] on any failure)."""
    try:
        r = subprocess.run([decoder, "--list-devices"], capture_output=True, text=True,
                           timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode != 0:
        return []
    return [d for d in (parse_soapy_line(l) for l in r.stdout.splitlines()) if d.get("driver")]


def _soapy_choice(devices, has_hf, serial="", notes=None):
    """Pick one enumerated SoapySDR device: the SDRplay API first, other HF-capable
    radios next, SoapyMiri last (it hears no HF on MSi2500 clones). With serial, only a
    matching device. Radios passed over for a reason are described in notes."""
    notes = [] if notes is None else notes
    cands = []
    for d in devices:
        drv = d.get("driver", "").lower()
        label = d.get("label") or drv
        if drv in SOAPY_SKIP or "remote" in d:
            continue
        if drv == "airspyhf" and has_hf:
            continue   # the native libairspyhf backend handles the HF+
        if serial and serial.lower() not in d.get("serial", "").lower():
            continue
        if drv == "sdrplay":
            rank = 0
        elif drv == "miri":
            if re.search(r"rsp(1a|1b|2|dx|duo)", label, re.I):   # genuine SDRplay, not a clone
                notes.append("%s is seen only through SoapyMiri, which cannot drive it on HF (%s)"
                             % (label, SDRPLAY_HELP))
                continue
            rank = 2
        elif drv in SOAPY_HF:
            rank = 1
        else:
            notes.append("not using %s (driver=%s): it cannot tune HF; name it with --soapysdr "
                         "if it has an upconverter" % (label, d["driver"]))
            continue
        cands.append((rank, len(cands), d))
    if not cands:
        return None
    d = min(cands, key=lambda c: (c[0], c[1]))[2]
    drv = d["driver"].lower()
    if drv == "sdrplay":
        prof = dict(SDRPLAY_PROFILE)
    elif drv == "miri":
        prof = dict(MIRI_PROFILE)
    else:
        prof = {"kind": "soapysdr", "soapysdr": "driver=%s" % d["driver"], "rate": 2000000, "agc": "on"}
    prof["label"] = d.get("label") or d["driver"]
    return prof


def detect_sdr(ver_str="", usb_ids=None, soapy_devices=None, serial=""):
    """Choose the SDR when none is given, so `--band auto` works zero-config.

    The Airspy HF+ uses the native libairspyhf backend. Everything else goes through
    SoapySDR: what it enumerates (soapy_devices, from list_soapy_devices) decides, the
    SDRplay API (driver=sdrplay: RSP1A, RSPdx, genuine RSP1, ...) first. If enumeration
    found nothing usable (or was not run: soapy_devices None), USB ids give a best guess."""
    ids = _usb_ids() if usb_ids is None else set(x.lower() for x in usb_ids)
    ver = (ver_str or "").lower()
    has_soapy = "soapysdr" in ver
    has_hf = "airspyhf" in ver or not has_soapy
    if "03eb:800c" in ids and has_hf and not serial_is_soapy(serial, soapy_devices):
        return {"kind": "airspyhf", "label": "Airspy HF+", "rate": RATE}
    sdrplay_ids = {i for i in ids if i.startswith("1df7:")}
    notes = []
    if has_soapy and soapy_devices:
        prof = _soapy_choice(soapy_devices, has_hf, serial, notes)
        rsp_on_usb = bool(sdrplay_ids - {"1df7:2500"})
        if prof and (prof["soapysdr"] == "driver=sdrplay" or not rsp_on_usb or serial):
            prof["notes"] = notes
            return prof
        if rsp_on_usb:
            # An SDRplay radio is plugged in but the SDRplay API does not see it: target it
            # anyway (hfdl-rx will report it missing) rather than another radio.
            prof = dict(SDRPLAY_PROFILE)
            prof["label"] = "SDRplay radio on USB, but the SDRplay API does not list it"
            prof["notes"] = notes + ["another program is using it (the hfdl-receiver service?), or the "
                                     "SDRplay API v3 service or SoapySDRPlay3 is missing or not running "
                                     "(%s)" % SDRPLAY_HELP]
            return prof
    if sdrplay_ids and has_soapy:
        # Not enumerated (SDRplay API service down, or the radio busy). RSPs use the
        # SDRplay API; 1df7:2500 alone (RSP1 or MSi2500 clone) falls back to SoapyMiri,
        # unless enumeration ran and found no SoapyMiri device either.
        if sdrplay_ids == {"1df7:2500"} and soapy_devices is None:
            return dict(MIRI_PROFILE)
        return dict(SDRPLAY_PROFILE)
    if not notes:
        notes = ["no radio found right now: it is chosen again whenever the receiver starts"]
    if has_hf:
        return {"kind": "airspyhf", "label": "Airspy HF+ (default)", "rate": RATE, "notes": notes}
    if has_soapy:
        prof = dict(SDRPLAY_PROFILE)
        prof["label"] = "SDRplay (SoapySDR default)"
        prof["notes"] = notes
        return prof
    return {"kind": "airspyhf", "label": "Airspy HF+", "rate": RATE}


def apply_profile(a, prof):
    """Fill receiver options left unset with a SoapySDR radio profile's defaults."""
    if getattr(a, "_rate_auto", False) or a.rate is None:
        a.rate = prof["rate"]
    if a.agc is None and prof.get("agc"):
        a.agc = prof["agc"]
    if a.gain is None and prof.get("gain") is not None:
        a.gain = prof["gain"]
    if not a.gain_elements and prof.get("gain_elements"):
        a.gain_elements = prof["gain_elements"]
    if not a.soapy_settings and prof.get("soapy_settings"):
        a.soapy_settings = prof["soapy_settings"]


def serial_is_soapy(serial, soapy_devices):
    """True when --serial names an enumerated SoapySDR device (so it is not an HF+ serial)."""
    if not serial or not soapy_devices:
        return False
    return any(serial.lower() in d.get("serial", "").lower() for d in soapy_devices)


def with_serial(args, serial):
    """SoapySDR device args with serial=... added, unless they already name one."""
    if not serial or "serial=" in args:
        return args
    return "%s,serial=%s" % (args, serial) if args else "serial=%s" % serial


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

    def choose(self, bands, hour, now=None, active_bands=None):
        """A band with no score near this hour first (preferring squitter-active
        bands, then in the given order); then one not dwelt on for RETRY
        (longest first); else the best estimate. self.reason says which."""
        now = now or time.time()
        active = set(active_bands or ())
        unscored = [b for b in bands if self.estimate(b, hour) is None]
        if unscored:
            for b in unscored:
                if b in active:
                    self.reason = "not tried near this hour (active in squitters)"
                    return b
            self.reason = "not tried near this hour"
            return unscored[0]
        tried = self.v.get("tried", {})
        due = [b for b in bands if now - tried.get(str(b), now) >= RETRY]
        if due:
            # Prefer overdue bands that squitters confirm are on-air
            due_active = [b for b in due if b in active]
            pool = due_active if due_active else due
            b = min(pool, key=lambda b: tried[str(b)])
            self.reason = "not tried for %.0f h" % ((now - tried[str(b)]) / 3600)
            if due_active:
                self.reason += " (active)"
            return b
        best_val = max(self.estimate(b, hour) for b in bands)
        if best_val <= 0:
            # All bands scored 0 near this hour: avoid spinning on bands[0] until RETRY.
            # Prefer squitter-advertised active bands, else round-robin least-recently-tried.
            act = [b for b in bands if b in active]
            pool = act if act else bands
            b = min(pool, key=lambda b: tried.get(str(b), 0))
            self.reason = "all bands quiet; trying least recent" + (" (active)" if act else "")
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
        feeds = getattr(a, "basestation", None)
        self.bs = basestation.BaseStation(feeds) if feeds else None
        self.tracker = basestation.Tracker(os.path.join(a.archive, "ac-ids.json")) if feeds else None
        self.history = BandHistory(os.path.join(a.archive, "band-history.json"))
        dec_arg = a.decoder or a.dumphfdl
        self.decoder, self.env = find_decoder(dec_arg)
        if not self.decoder:
            sys.exit("hfdl-receiver: decoder not found (build decoder/hfdl-rx via `make -C decoder`, or give --decoder PATH)")
        self.version = version()
        self.decoder_version = decoder_version(self.decoder, self.env)
        self.native = is_clean_room(self.decoder, self.decoder_version)
        # Auto-detect attached SDR (Airspy HF+, SDRplay RSP1A, RSP1/clone) when not explicitly forced
        if self.native and not a.iq_file and not a.source_cmd and not a.soapysdr and not getattr(a, "airspyhf", False):
            ids = _usb_ids()
            # Enumerate SoapySDR only when it can matter: not for a plain HF+ station
            soapy = None
            if "soapysdr" in (self.decoder_version or "").lower() and ("03eb:800c" not in ids or a.serial):
                soapy = list_soapy_devices(self.decoder, self.env)
            det = detect_sdr(self.decoder_version, usb_ids=ids, soapy_devices=soapy, serial=a.serial)
            if det["kind"] == "soapysdr":
                a.soapysdr = det["soapysdr"]
                apply_profile(a, det)
                log("auto-detected SDR: %s (%s @ %d Hz)" % (det["label"], a.soapysdr, a.rate))
            else:
                log("auto-detected SDR: %s" % det["label"])
            for note in det.get("notes", []):
                log("  note: " + note)
        elif a.soapysdr and "driver=sdrplay" in a.soapysdr.replace(" ", "").lower():
            # Named by hand: the same SDRplay defaults, unless the options set them
            apply_profile(a, SDRPLAY_PROFILE)
        if a.soapysdr and a.serial:
            a.soapysdr = with_serial(a.soapysdr, a.serial)
        if a.rate is None:
            a.rate = 2000000 if a.soapysdr else RATE
        self.stop = threading.Event()
        self.procs = []
        # Retune in place: one decoder kept across band changes, moved by "tune" lines.
        # auto: for SoapySDR radios (each restart there makes the SDRplay API service
        # release and select the RSP again); on: the HF+ too; off: a new decoder per band.
        self.retune = (self.native and not a.iq_file and not a.source_cmd
                       and getattr(a, "retune", "auto") in ("on", "auto")
                       and (getattr(a, "retune", "auto") == "on" or bool(a.soapysdr))
                       and decoder_can_retune(self.decoder, self.env))
        self.live = None         # the decoder kept across bands: {"p", "q", "src", "name"}
        self._tune_id = 0
        self.active_bands = {}   # band -> last unix time seen advertised in an SPDU
        self.channel_stats = {}  # "%.1f" % freq_khz -> {noise_dbfs, power_dbfs, peak_dbfs}
        self.auto_bands = [int(b) for b in a.bands.split(",")] if a.bands else list(DEFAULT_AUTO_BANDS)
        self.control_path = os.path.join(a.archive, "receiver_control.json")
        self._ctrl_t = self._read_control_t()
        self._pending_ctrl = None
        self.status = {
            "version": self.version,
            "started": int(time.time()),
            "decoder": os.path.basename(self.decoder),
            "decoder_path": self.decoder,
            "decoder_version": self.decoder_version,
            # legacy keys kept for compatibility
            "dumphfdl": self.decoder,
            "dumphfdl_version": self.decoder_version,
            "source": ("file" if a.iq_file else ("cmd" if a.source_cmd else
                       ("soapysdr (%s)" % a.soapysdr if a.soapysdr else
                        ("airspyhf-direct" if self.native else "airspyhf")))),
            "mode": "file" if a.iq_file else ("auto" if a.band == "auto" else "fixed"),
            "auto_bands": self.auto_bands,
            "restarts": 0,
            "pdus_total": 0,
        }
        self.lock = threading.RLock()

    def _read_control_t(self):
        try:
            with open(self.control_path) as f:
                return float(json.load(f).get("t") or 0)
        except (OSError, ValueError, TypeError):
            return 0.0

    def _poll_control(self):
        """Check archive/receiver_control.json for a newer UI band/mode command."""
        try:
            with open(self.control_path) as f:
                c = json.load(f)
        except (OSError, ValueError):
            return None
        try:
            t = float(c.get("t") or 0)
        except (TypeError, ValueError):
            return None
        if t <= self._ctrl_t:
            return None
        self._ctrl_t = t
        mode = c.get("mode")
        if mode == "manual":
            mode = "fixed"
        if mode not in ("auto", "fixed"):
            return None
        band = c.get("band")
        if mode == "fixed":
            try:
                band = int(band)
            except (TypeError, ValueError):
                return None
            if band not in systable.CENTRES:
                return None
        else:
            band = None
        return {"mode": mode, "band": band}

    def current_active_bands(self):
        now = time.time()
        with self.lock:
            return [b for b, ts in self.active_bands.items() if now - ts <= ACTIVE_BAND_TTL]

    # -- build command(s) for one band
    def command(self, centre, chans):
        a = self.a
        fmt = {"cf32": "CF32", "ci16": "CS16", "cs16": "CS16", "cu8": "CU8"}[a.format]
        src = None
        if self.native and a.soapysdr and not a.iq_file and not a.source_cmd:
            # Direct SoapySDR streaming inside hfdl-rx (SDRplay RSP1A via SoapySDRPlay3, RSP1 via SoapyMiri, etc.)
            cmd = [self.decoder, "--soapysdr", a.soapysdr,
                   "--sample-rate", str(a.rate), "--centerfreq", "%g" % centre,
                   "--system-table", a.system_table, "--utc",
                   "--stats-interval", str(STATS_INTERVAL)]
            if a.gain is not None:
                cmd += ["--gain", "%g" % a.gain]
            if a.gain_elements:
                cmd += ["--gain-elements", a.gain_elements]
            if a.bandwidth is not None:
                cmd += ["--bandwidth", "%g" % a.bandwidth]
            if a.antenna:
                cmd += ["--antenna", a.antenna]
            if a.soapy_settings:
                cmd += ["--soapy-settings", a.soapy_settings]
            if a.ppm is not None:
                cmd += ["--ppm", "%g" % a.ppm]
            if a.agc:
                cmd += ["--agc", a.agc]
        elif self.native and not a.iq_file and not a.source_cmd:
            # Direct libairspyhf streaming inside hfdl-rx (single process, zero pipe teardown race)
            cmd = [self.decoder, "--airspyhf",
                   "--sample-rate", str(a.rate), "--centerfreq", "%g" % centre,
                   "--system-table", a.system_table, "--utc",
                   "--stats-interval", str(STATS_INTERVAL)]
            if a.serial:
                cmd += ["--serial", a.serial]
            if a.lna:
                cmd += ["--lna"]
            if a.agc:
                cmd += ["--agc", a.agc]
            if a.attenuation is not None:
                cmd += ["--attenuation", str(a.attenuation)]
        else:
            cmd = [self.decoder, "--iq-file", a.iq_file or "-", "--sample-format", fmt,
                   "--sample-rate", str(a.rate), "--centerfreq", "%g" % centre,
                   "--system-table", a.system_table, "--utc",
                   "--output", "decoded:json:file:path=-"]
            if self.native and not a.iq_file:
                cmd += ["--stats-interval", str(STATS_INTERVAL)]
            if not a.iq_file:
                if a.source_cmd:
                    src = shlex.split(a.source_cmd.format(freq_mhz="%.6f" % (centre / 1000),
                                                          freq_khz="%g" % centre,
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
        if a.station_id:
            cmd += ["--station-id", a.station_id]
        if a.debug:
            cmd += ["--output-corrupted-pdus"]
        if a.verbose and self.native:
            cmd += ["--verbose"]
        if self.retune and src is None:
            cmd += ["--control-stdin"]
        cmd += ["%g" % f for f in chans]
        return src, cmd

    def mark(self, kind, band, centre, chans, **extra):
        t = time.time()
        with self.lock:
            noise_map = {k: round(v["noise_dbfs"], 1) for k, v in self.channel_stats.items()
                         if v.get("noise_dbfs") is not None}
        payload = {"t": round(t, 3), "event": kind, "band": band, "centre_khz": centre,
                   "channels": chans, "rate": self.a.rate, "station_id": self.a.station_id or None,
                   "version": self.version, "decoder": os.path.basename(self.decoder),
                   "decoder_version": self.decoder_version, "dumphfdl_version": self.decoder_version}
        if noise_map:
            payload["noise_dbfs"] = noise_map
        payload.update(extra)
        self.archive.write(json.dumps({"receiver": payload}, separators=(",", ":")), t)

    def _start_decoder(self, src_cmd, dec_cmd):
        """A new decoder (and source); its stdout lines go to a queue, then None at its end."""
        src = None
        try:
            if src_cmd:
                src = subprocess.Popen(src_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       start_new_session=True)
            stdin = src.stdout if src else (subprocess.PIPE if self.retune else subprocess.DEVNULL)
            dec = subprocess.Popen(dec_cmd, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, env=self.env, start_new_session=True)
        except OSError as e:
            log("cannot start: %s" % e)
            if src:
                self._kill(src)
            return None
        if src:
            src.stdout.close()
        self.procs = [p for p in (src, dec) if p]
        q = queue.Queue()

        def read():
            for line in dec.stdout:
                q.put(line)
            q.put(None)
        threading.Thread(target=read, daemon=True).start()
        name = os.path.basename(dec_cmd[0])
        threading.Thread(target=self._drain, args=(dec.stderr, name), daemon=True).start()
        if src:
            threading.Thread(target=self._drain, args=(src.stderr, os.path.basename(src_cmd[0])), daemon=True).start()
        return {"p": dec, "q": q, "src": src, "name": name, "src_name": src_cmd[0] if src_cmd else None}

    def _retune(self, live, centre, chans, timeout=15):
        """Move the running decoder to another band; True once it says it is there. PDUs
        still coming from the old band meanwhile are kept but not counted for the new one."""
        self._tune_id += 1
        tid = self._tune_id
        try:
            live["p"].stdin.write("tune %d %g %s\n" % (tid, centre, " ".join("%g" % c for c in chans)))
            live["p"].stdin.flush()
        except (OSError, ValueError) as e:
            log("retune: cannot reach the decoder (%s)" % e)
            return False
        end = time.time() + timeout
        while time.time() < end and not self.stop.is_set():
            try:
                line = live["q"].get(timeout=0.5)
            except queue.Empty:
                continue
            if line is None:
                live["q"].put(None)
                log("retune: the decoder ended")
                return False
            obj = self._parse(line)
            if obj is None:
                continue
            if "hfdl_tuned" in obj:
                t = obj["hfdl_tuned"]
                if t.get("id") != tid:
                    continue
                if not t.get("ok"):
                    log("retune: the radio did not take %g kHz" % centre)
                    return False
                return True
            if "hfdl" in obj:
                self._keep(line, obj["hfdl"])
        log("retune: no answer from the decoder in %d s" % timeout)
        return False

    @staticmethod
    def _parse(line):
        line = line.strip()
        if not line.startswith("{"):
            return None
        try:
            return json.loads(line)
        except ValueError:
            return None

    def _keep(self, line, h):
        """Archive and pass on one decoded PDU."""
        t = (h.get("t") or {}).get("sec") or time.time()
        line = line.strip()
        self.archive.write(line, t)
        self.udp.send(line)
        if self.bs:
            self.bs.send_positions(self.tracker.positions(h))
        return t

    @staticmethod
    def _close_pipes(p):
        """After a decoder has ended: its stderr is left to the thread still draining it."""
        for f in (p.stdin, p.stdout):
            try:
                if f:
                    f.close()
            except (OSError, ValueError):
                pass

    def _drop_live(self):
        if self.live:
            for p in reversed(self.procs):
                self._kill(p)
            self.live["p"].wait()
            self._close_pipes(self.live["p"])
            self.live = None

    def run_band(self, band, centre, chans, seconds, decide=None, probe_secs=0):
        """Decode one band until stopped or the input ends, or, with `seconds`,
        in dwells of that long. If `probe_secs` > 0 and 0 PDUs arrive by then,
        cut the dwell short so closed bands don't waste a full 15 min dwell.
        With retuning, the decoder is kept running for the next band."""
        src_cmd, dec_cmd = self.command(centre, chans)
        live = self.live if (self.live and self.live["p"].poll() is None) else None
        how = "starting the decoder"
        if live:
            if self._retune(live, centre, chans):
                how = "retuned in place"
            else:
                self._drop_live()
                live = None
                how = "starting the decoder again"
        if not live:
            self.live = None
            live = self._start_decoder(src_cmd, dec_cmd)
            if not live:
                return -1, None
            if self.retune:
                self.live = live
        log("band %s: centre %g kHz, %d channels: %s%s" % (
            band, centre, len(chans), " ".join("%g" % c for c in chans),
            " (%s)" % how if self.retune else ""))
        dec, src, q, dec_name = live["p"], live["src"], live["q"], live["name"]
        t0 = time.time()
        active_now = sorted(self.current_active_bands())
        with self.lock:
            self.channel_stats = {}
            self.status.update(band=band, centre_khz=centre, channels=chans, since=int(t0),
                               dwell_ends=int(t0 + seconds) if seconds else None,
                               band_reason=self.history.reason or None,
                               pdus_band=0, last_pdu=None, last_squitter={}, heard_gs={},
                               channel_stats={}, active_bands=active_now)
        self.mark("start", band, centre, chans)
        self.write_status(force=True)
        n = 0
        last_beat = t0
        dwell = {"t0": t0, "n0": 0, "hour": time.gmtime(t0).tm_hour, "next": None, "locked": False}
        done = threading.Event()        # the band is over (the decoder may keep running)

        def watchdog():
            nonlocal last_beat
            while not self.stop.is_set() and dec.poll() is None and not done.is_set():
                now = time.time()
                ctrl = self._poll_control() if not self.a.iq_file else None
                if ctrl:
                    if ctrl["mode"] == "fixed" and ctrl["band"] == band and seconds and not dwell["locked"]:
                        dwell["locked"] = True
                        with self.lock:
                            self.status["mode"] = "fixed"
                            self.status["dwell_ends"] = None
                            self.status["band_reason"] = "manual"
                        self.history.reason = "manual"
                        self.write_status(force=True)
                        log("control: locked on band %s (manual)" % band)
                    elif ctrl["mode"] == "fixed" and ctrl["band"] == band and not seconds:
                        with self.lock:
                            self.status["mode"] = "fixed"
                            self.status["band_reason"] = "manual"
                        self.write_status(force=True)
                    else:
                        self._pending_ctrl = ctrl
                        dwell["next"] = band
                        log("control: switching to %s" %
                            ("auto" if ctrl["mode"] == "auto" else "band %s (manual)" % ctrl["band"]))
                        break
                # Fast-probe early exit when a band produces 0 PDUs
                if seconds and not dwell["locked"] and probe_secs and probe_secs < seconds \
                        and (n - dwell["n0"]) == 0 and now >= dwell["t0"] + probe_secs:
                    nxt = decide(0, now - dwell["t0"], dwell["hour"], early=True) if decide else None
                    if nxt is None or nxt == band:
                        dwell.update(t0=now, n0=n, hour=time.gmtime(now).tm_hour)
                        with self.lock:
                            self.status["dwell_ends"] = int(now + seconds)
                    else:
                        dwell["next"] = nxt
                        break
                elif seconds and not dwell["locked"] and now >= dwell["t0"] + seconds:
                    nxt = decide(n - dwell["n0"], now - dwell["t0"], dwell["hour"], early=False) if decide else None
                    if nxt is None or nxt == band:
                        dwell.update(t0=now, n0=n, hour=time.gmtime(now).tm_hour)
                        with self.lock:
                            self.status["dwell_ends"] = int(now + seconds)
                            self.status["band_reason"] = self.history.reason or None
                    else:
                        dwell["next"] = nxt
                        break
                if now - last_beat >= HEARTBEAT and not self.a.iq_file:
                    self.mark("heartbeat", band, centre, chans, pdus=n)
                    last_beat = now
                self.write_status()
                time.sleep(0.5)
            # another band next and a decoder that can be retuned: leave it running
            if not (self.retune and dwell["next"] is not None and not self.stop.is_set()):
                for p in reversed(self.procs):
                    self._kill(p)
            done.set()
        threading.Thread(target=watchdog, daemon=True).start()

        def kept():
            """The band is over and the decoder stays for the next one."""
            return done.is_set() and self.retune and dwell["next"] is not None \
                and not self.stop.is_set() and dec.poll() is None

        ended = False                   # the decoder's output ended
        while True:
            try:
                line = q.get(timeout=0.5)
            except queue.Empty:
                if kept():
                    break               # what it still sends is read by the next band's retune
                continue                # otherwise read to the end of its output
            if line is None:
                ended = True
                break
            obj = self._parse(line)
            if obj is not None and "hfdl_stats" in obj:
                self._note_stats(obj["hfdl_stats"])
                self.write_status()
            elif obj is not None and obj.get("hfdl"):
                h = obj["hfdl"]
                t = self._keep(line, h)
                n += 1
                self.note(h, t)
                if time.time() - last_beat >= HEARTBEAT and not self.a.iq_file:
                    self.mark("heartbeat", band, centre, chans, pdus=n)
                    last_beat = time.time()
                self.write_status()
            if kept():
                break
        done.set()
        keep = not ended and kept()
        rc = None
        if keep:
            pass                        # the next run_band retunes it
        else:
            for p in reversed(self.procs):
                self._kill(p)
            rc = dec.wait()
            self._close_pipes(dec)
            self.live = None
        if not self.a.iq_file:
            self.mark("stop", band, centre, chans, pdus=n, seconds=round(time.time() - t0))
        asked = self.stop.is_set() or dwell["next"] is not None
        if src and not asked and src.poll() not in (0, None, -signal.SIGTERM, -signal.SIGKILL):
            log("%s exited with status %s" % (live["src_name"], src.returncode))
        if rc is not None and rc not in (0, -signal.SIGTERM, -signal.SIGKILL):
            log("%s %s with status %s" % (dec_name, "crashed while stopping" if asked else "exited", rc))
        return n, dwell["next"]

    def _note_stats(self, st):
        with self.lock:
            for ch in st.get("channels") or []:
                key = "%.1f" % float(ch["freq_khz"])
                self.channel_stats[key] = {
                    "noise_dbfs": round(float(ch["noise_dbfs"]), 1),
                    "power_dbfs": round(float(ch["power_dbfs"]), 1),
                    "peak_dbfs": round(float(ch["peak_dbfs"]), 1),
                }
            self.status["channel_stats"] = dict(self.channel_stats)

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
                    # Record active bands advertised across the global network by this squitter
                    for gs_entry in sp.get("gs_status") or []:
                        for f in gs_entry.get("freqs") or []:
                            fk = f.get("freq")
                            if fk:
                                self.active_bands[systable.band_of(float(fk))] = int(t)
                    s["active_bands"] = sorted(b for b, ts in self.active_bands.items()
                                               if t - ts <= ACTIVE_BAND_TTL)

    def write_status(self, force=False):
        now = time.time()
        if not force and now - self.status.get("written", 0) < 5:
            return
        p = os.path.join(self.a.archive, "receiver.json")
        with self.lock:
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

    # Seconds a decoder gets to stop by itself before it is killed. A SoapySDR radio
    # gets longer: killing a program while the SDRplay API service is releasing an
    # RSP can leave the service stuck for every program using it, other RSPs too.
    STOP_GRACE = 5
    STOP_GRACE_SOAPY = 20

    @staticmethod
    def _kill(p):
        if p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except OSError:
                try:
                    p.terminate()
                except OSError:
                    pass
            try:
                p.wait(Receiver.STOP_GRACE)
            except subprocess.TimeoutExpired:
                log("%s did not stop within %d s: killing it" % (
                    os.path.basename(str(p.args[0] if isinstance(p.args, (list, tuple)) else p.args)),
                    Receiver.STOP_GRACE))
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except OSError:
                    try:
                        p.kill()
                    except OSError:
                        pass

    # -- the loop
    def run(self):
        if self.a.soapysdr:
            Receiver.STOP_GRACE = Receiver.STOP_GRACE_SOAPY
        a = self.a
        if a.iq_file:
            centre = a.centre
            chans = [float(x) for x in a.channels.split(",")] if a.channels else \
                systable.plan(self.table, systable.band_of(centre), centre, half_width=a.rate / 2000 * 0.86)[1]
            self.run_band(systable.band_of(centre), centre, chans, None)
            self.write_status(force=True)
            return 0

        def decide(n, secs, hour, early=False):
            """The end of a dwell (or early quiet probe): score it and pick next band."""
            rate = n / max(secs / 60.0, 0.01)
            self.history.add(band, hour, rate)
            nxt = self.history.choose(auto_bands, time.gmtime().tm_hour, active_bands=self.current_active_bands())
            tag = "quiet probe" if early else "dwell"
            log("band %s (%s): %d PDUs in %.1f min (%.2f/min); %s (%s)"
                % (band, tag, n, secs / 60, rate, "staying" if nxt == band else "next: band %s" % nxt,
                   self.history.reason))
            return nxt

        auto_bands = list(self.auto_bands)
        for b in auto_bands:
            if b not in systable.CENTRES:
                sys.exit("hfdl-receiver: no band %s (try --list-bands)" % b)
        if a.band == "auto":
            mode = "auto"
            fixed_band = None
            band = auto_bands[0] if len(auto_bands) == 1 else self.history.choose(auto_bands, time.gmtime().tm_hour)
        else:
            mode = "fixed"
            fixed_band = int(a.band)
            if fixed_band not in systable.CENTRES:
                sys.exit("hfdl-receiver: no band %s (try --list-bands)" % fixed_band)
            band = fixed_band
        failures = 0
        while not self.stop.is_set():
            use_cli_custom = (mode == "fixed" and fixed_band is not None and band == fixed_band)
            hw = systable.HALF_WIDTH if a.rate == RATE else min(a.rate / 2000.0 * 0.85, 380.0)
            centre, chans = systable.plan(self.table, band, a.centre if use_cli_custom else None, half_width=hw)
            if a.channels and use_cli_custom:
                chans = [float(x) for x in a.channels.split(",")]
            is_auto = (mode == "auto" and len(auto_bands) > 1)
            with self.lock:
                self.status["mode"] = "auto" if is_auto else "fixed"
            dwell = a.dwell * 60 if is_auto else None
            probe = (a.probe_mins * 60) if (dwell and a.probe_mins > 0 and a.probe_mins * 60 < dwell) else 0
            t0 = time.time()
            n, nxt = self.run_band(band, centre, chans, dwell, decide if dwell else None, probe_secs=probe)
            took = time.time() - t0
            self.write_status(force=True)
            if self.stop.is_set():
                break
            if self.status.get("mode") == "fixed" and self._pending_ctrl is None:
                mode = "fixed"
            ctrl = self._pending_ctrl
            if ctrl is not None:
                self._pending_ctrl = None
                mode = ctrl["mode"]
                if mode == "fixed":
                    band = ctrl["band"]
                    self.history.reason = "manual"
                else:
                    band = self.history.choose(auto_bands, time.gmtime().tm_hour,
                                               active_bands=self.current_active_bands())
                failures = 0
                continue
            if nxt is not None:
                band = nxt
                failures = 0
                continue
            self.status["restarts"] += 1
            if n < 0 or took < 60:
                failures += 1
                wait = min(300, 10 * 2 ** min(failures - 1, 5))
                log("the band ran %d s; starting again in %d s" % (took, wait))
                self.stop.wait(wait)
            else:
                failures = 0
                log("the band stopped after %d s; starting again" % took)
        return 0


def which_sdr(a):
    """--which-sdr: the radio auto-detection would choose, as the receiver would log it."""
    dec, env = find_decoder(a.decoder or a.dumphfdl)
    if not dec:
        print("no decoder found: build decoder/hfdl-rx with make -C decoder")
        return 1
    if a.soapysdr:
        print("named by hand: SoapySDR %s" % with_serial(a.soapysdr, a.serial))
        return 0
    ver = decoder_version(dec, env)
    ids = _usb_ids()
    soapy = None
    if "soapysdr" in (ver or "").lower() and ("03eb:800c" not in ids or a.serial):
        soapy = list_soapy_devices(dec, env)
    det = detect_sdr(ver, usb_ids=ids, soapy_devices=soapy, serial=a.serial)
    if det["kind"] == "soapysdr":
        print("%s: SoapySDR %s" % (det["label"], with_serial(det["soapysdr"], a.serial)))
    else:
        print("%s: native libairspyhf" % det["label"])
    for note in det.get("notes", []):
        print("  note: " + note)
    return 0


def main():
    ap = argparse.ArgumentParser(description="HFDL receiver for the HFDL Observatory")
    ap.add_argument("--band", default="auto", help="a band in MHz (5, 8, 11, 13, 17, 21 ...) or auto (default)")
    ap.add_argument("--bands", default="", help="the bands auto chooses among, e.g. 21,17,13,11 (default %s)"
                    % ",".join(map(str, DEFAULT_AUTO_BANDS)))
    ap.add_argument("--dwell", type=float, default=15, help="minutes on a band before auto chooses again (default 15)")
    ap.add_argument("--probe-mins", type=float, default=2.5,
                    help="fast-probe early exit after N quiet minutes (0 = disable, default 2.5)")
    ap.add_argument("--centre", "--center", type=float, default=None, help="centre in kHz (default: the band plan's)")
    ap.add_argument("--channels", default="", help="channels in kHz, comma-separated (default: every system-table "
                    "frequency in the window)")
    ap.add_argument("--archive", default=os.path.join(HERE, "archive"))
    ap.add_argument("--udp", action="append", default=[], help="HOST:PORT for HFDL JSON (repeatable)")
    ap.add_argument("--basestation", action="append", default=[], nargs="?", const="30003", metavar="PORT|HOST:PORT",
                    help="aircraft positions as BaseStation (SBS) MSG,3 lines: a server on PORT (default 30003) "
                    "that tools such as tar1090 or Virtual Radar Server connect to, or HOST:PORT to push to "
                    "(reconnects by itself); repeatable")
    ap.add_argument("--station-id", default="", help="station id in the JSON")
    ap.add_argument("--system-table", default=os.path.abspath(systable.DEFAULT_PATH))
    ap.add_argument("--decoder", default="", help="path to HFDL decoder (default: decoder/hfdl-rx)")
    ap.add_argument("--dumphfdl", default="", help="alias for --decoder")
    ap.add_argument("--airspyhf", action="store_true", help="Force Airspy HF+ backend (otherwise auto-detected)")
    ap.add_argument("--serial", default="", help="radio serial number: the Airspy HF+'s, or a SoapySDR device's "
                    "(added to the device args as serial=...; see decoder/hfdl-rx --list-devices)")
    ap.add_argument("--lna", action="store_true", help="HF+ preamplifier on")
    ap.add_argument("--agc", choices=["on", "off"], default=None, help="AGC setting (HF+ or SoapySDR)")
    ap.add_argument("--retune", choices=["auto", "on", "off"], default="auto",
                    help="change band by retuning the running decoder instead of starting a new one: "
                         "auto (default) for SoapySDR radios such as SDRplay RSPs, on for the HF+ too, off never")
    ap.add_argument("--attenuation", type=int, default=None, help="HF+ attenuator 0..8 (6 dB steps)")
    ap.add_argument("--soapysdr", default="", help="SoapySDR device args, e.g. driver=sdrplay (default: auto-detected; "
                    "see decoder/hfdl-rx --list-devices)")
    ap.add_argument("--gain", type=float, default=None, help="SoapySDR overall RX gain in dB")
    ap.add_argument("--gain-elements", default="", help="SoapySDR per-stage gains (e.g. RFGR=0,IFGR=40)")
    ap.add_argument("--bandwidth", type=float, default=None, help="SoapySDR analog IF bandwidth in Hz")
    ap.add_argument("--antenna", default="", help="SoapySDR RX antenna port")
    ap.add_argument("--soapy-settings", default="", help="SoapySDR device settings (e.g. rfnotch_ctrl=true,dabnotch_ctrl=true)")
    ap.add_argument("--ppm", type=float, default=None, help="Frequency correction in ppm (SoapySDR)")
    ap.add_argument("--source-cmd", default="", help="another IQ source: a command writing IQ to stdout, with "
                    "{freq_mhz} {freq_khz} {freq_hz} {rate} filled in; give --rate and --format to match")
    ap.add_argument("--iq-file", default="", help="decode a recording instead (give --centre and --rate)")
    ap.add_argument("--rate", type=int, default=None, help="sample rate in Hz (default 768000 for HF+, 2000000 for SoapySDR)")
    ap.add_argument("--format", default="cf32", choices=["cf32", "ci16", "cs16", "cu8"])
    ap.add_argument("--debug", action="store_true", help="also archive PDUs that failed CRC "
                    "(the evidence that a quiet band is open but weak)")
    ap.add_argument("--list-bands", action="store_true")
    ap.add_argument("--which-sdr", action="store_true", help="say which radio would be used (and why), then exit")
    ap.add_argument("-v", "--verbose", action="store_true", help="log decoder and source messages")
    ap.add_argument("--version", action="store_true")
    a = ap.parse_args()
    for d in a.basestation:
        try:
            basestation.parse_dest(d)
        except ValueError:
            ap.error("--basestation %s: give PORT or HOST:PORT" % d)
    a._rate_auto = (a.rate is None)
    if a.rate is None:
        a.rate = 2000000 if a.soapysdr else RATE
    if a.version:
        print("hfdl-receiver", version())
        return 0
    if a.which_sdr:
        return which_sdr(a)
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
    log("hfdl-receiver %s: %s %s (%s), archive %s"
        % (r.version, os.path.basename(r.decoder), r.decoder_version, r.decoder, a.archive))
    try:
        return r.run()
    finally:
        for p in reversed(r.procs):
            Receiver._kill(p)


if __name__ == "__main__":
    sys.exit(main())
