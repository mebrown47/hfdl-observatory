#!/usr/bin/env python3
# Copyright (c) 2026 Mike Brown
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Tests for the band plan, the rollup and the page data, on real dumphfdl
output: tests/data/sample.jsonl is three captures from hfdl-tools (13 MHz at
22:37Z and 23:28Z, 11 MHz at 01:02Z, 2026-08-23/24, Riverhead), as dumphfdl 1.7.0
wrote them with --output-mpdus --output-corrupted-pdus.

    python3 -m unittest discover -s tests
"""

import glob
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "observatory"))
sys.path.insert(0, os.path.join(HERE, ".."))
import api  # noqa: E402
import basestation  # noqa: E402
import spacewx  # noqa: E402
import wspr  # noqa: E402
import rollup  # noqa: E402
import systable  # noqa: E402
import hfdl_receiver  # noqa: E402

SAMPLE = os.path.join(HERE, "data", "sample.jsonl")


class BandPlan(unittest.TestCase):
    def setUp(self):
        self.t = systable.parse()

    def test_table(self):
        self.assertEqual(self.t["version"], 52)
        self.assertEqual(len(self.t["stations"]), 16)
        rh = self.t["stations"][4]
        self.assertEqual(rh["name"], "Riverhead, New York")
        self.assertIn(13276.0, rh["freqs"])
        self.assertAlmostEqual(rh["lat"], 40.881922)

    def test_every_frequency_in_some_band(self):
        covered = set()
        for b in systable.CENTRES:
            covered |= set(systable.plan(self.t, b)[1])
        self.assertEqual(covered, set(systable.all_freqs(self.t)))

    def test_channels_clear_of_centre_and_spur(self):
        for b in systable.CENTRES:
            c, chans = systable.plan(self.t, b)
            for f in chans:
                lo = f + systable.SIGNAL_OFFSET - systable.SIGNAL_HALF - c
                hi = f + systable.SIGNAL_OFFSET + systable.SIGNAL_HALF - c
                self.assertFalse(lo < systable.CENTRE_GUARD and hi > -systable.CENTRE_GUARD, (b, f))
                self.assertFalse(lo < systable.SPUR[1] and hi > systable.SPUR[0], (b, f))
                self.assertLess(abs(f - c), 384)

    def test_13mhz_keeps_13312(self):
        # hfdl.sh's 13308.5 put 13312 (Molokai, Bahrain, Guam) on the HF+ spur
        c, chans = systable.plan(self.t, 13)
        self.assertIn(13312.0, chans)
        self.assertIn(13276.0, chans)

    def test_given_centre(self):
        c, chans = systable.plan(self.t, 8, 8901.0, half_width=192 * 0.86)
        self.assertEqual(c, 8901.0)
        self.assertIn(8912.0, chans)


class Receiver(unittest.TestCase):
    def test_dumphfdl_version(self):
        fake = os.path.join(HERE, "fake", "dumphfdl")
        self.assertEqual(hfdl_receiver.dumphfdl_version(fake), "9.9.9-test (libacars 2.2.1)")
        self.assertEqual(hfdl_receiver.dumphfdl_version("/nonexistent/dumphfdl"), "unknown")

    def test_clean_room_decoder_found(self):
        path, env = hfdl_receiver.find_decoder("")
        self.assertIsNotNone(path)
        self.assertTrue(os.path.basename(path) == "hfdl-rx", path)
        ver = hfdl_receiver.decoder_version(path, env)
        self.assertIn("0.2.0", ver)
        self.assertTrue(hfdl_receiver.is_clean_room(path, ver))

    def test_soapysdr_command_generation(self):
        d = tempfile.mkdtemp()
        try:
            class Args:
                band = "13"
                bands = ""
                dwell = 15
                probe_mins = 2.5
                centre = None
                channels = ""
                archive = d
                udp = []
                station_id = "TEST-RSP1A"
                system_table = os.path.abspath(systable.DEFAULT_PATH)
                decoder = ""
                dumphfdl = ""
                serial = ""
                lna = False
                agc = "on"
                attenuation = None
                soapysdr = "driver=sdrplay"
                gain = None
                gain_elements = "RFGR=0"
                bandwidth = 1536000.0
                antenna = ""
                soapy_settings = "rfnotch_ctrl=true,dabnotch_ctrl=true"
                ppm = None
                source_cmd = ""
                iq_file = ""
                rate = 2000000
                format = "cf32"
                debug = False
                verbose = False
            r = hfdl_receiver.Receiver(Args())
            src, cmd = r.command(13297.0, [13276.0, 13312.0])
            self.assertIsNone(src)
            self.assertIn("--soapysdr", cmd)
            self.assertIn("driver=sdrplay", cmd)
            self.assertIn("2000000", cmd)
            self.assertIn("--gain-elements", cmd)
            self.assertIn("RFGR=0", cmd)
            self.assertIn("--soapy-settings", cmd)
            self.assertIn("rfnotch_ctrl=true,dabnotch_ctrl=true", cmd)
            self.assertEqual(r.status["source"], "soapysdr (driver=sdrplay)")
            Args.serial = "2203012345"
            r2 = hfdl_receiver.Receiver(Args())
            src, cmd = r2.command(13297.0, [13276.0, 13312.0])
            self.assertIn("driver=sdrplay,serial=2203012345", cmd)
            self.assertNotIn("--serial", cmd)
            # Named by hand with no gain options: the SDRplay defaults still apply
            Args.serial = ""
            Args.agc = None
            Args.gain_elements = ""
            Args.soapy_settings = ""
            src, cmd = hfdl_receiver.Receiver(Args()).command(13297.0, [13276.0, 13312.0])
            self.assertEqual(cmd[cmd.index("--agc") + 1], "on")
            self.assertEqual(cmd[cmd.index("--gain-elements") + 1], "RFGR=0")
            self.assertEqual(cmd[cmd.index("--soapy-settings") + 1], "rfnotch_ctrl=true,dabnotch_ctrl=true")
        finally:
            shutil.rmtree(d)

    def test_auto_detect_sdr(self):
        v = "0.2.0 (libacars 2.2.1, airspyhf, soapysdr)"
        hf = hfdl_receiver.detect_sdr(v, usb_ids={"03eb:800c"})
        self.assertEqual((hf["kind"], hf["rate"]), ("airspyhf", 768000))
        # Not enumerated: USB ids guess. RSP1A -> SDRplay API
        rsp1a = hfdl_receiver.detect_sdr(v, usb_ids={"1df7:3000"})
        self.assertEqual((rsp1a["kind"], rsp1a["soapysdr"], rsp1a["rate"]), ("soapysdr", "driver=sdrplay", 2000000))
        self.assertEqual(rsp1a["gain_elements"], "RFGR=0")
        self.assertEqual(rsp1a["agc"], "on")
        # 1df7:2500 not enumerated at all -> SoapyMiri; enumerated with nothing found -> SDRplay API
        rsp1 = hfdl_receiver.detect_sdr(v, usb_ids={"1df7:2500"})
        self.assertEqual((rsp1["kind"], rsp1["soapysdr"], rsp1["gain"]), ("soapysdr", "driver=miri", 8.0))
        rsp1_api = hfdl_receiver.detect_sdr(v, usb_ids={"1df7:2500"}, soapy_devices=[])
        self.assertEqual(rsp1_api["soapysdr"], "driver=sdrplay")
        # Soapy-only build (no libairspyhf, e.g. RSP1A-only machine) defaults to sdrplay
        soapy_only = hfdl_receiver.detect_sdr("0.2.0 (libacars 2.2.1, soapysdr)", usb_ids=set())
        self.assertEqual((soapy_only["kind"], soapy_only["soapysdr"]), ("soapysdr", "driver=sdrplay"))

    def test_auto_detect_from_soapy_enumeration(self):
        v = "0.2.0 (libacars 2.2.1, airspyhf, soapysdr)"
        audio = {"driver": "audio", "label": "Built-in Audio"}
        miri = {"driver": "miri", "label": "Mirics MSi2500"}
        rsp1a = {"driver": "sdrplay", "label": "SDRplay Dev0 RSP1A 2203012345", "serial": "2203012345"}
        rsp1a_b = {"driver": "sdrplay", "label": "SDRplay Dev1 RSP1A 2203099999", "serial": "2203099999"}
        rtl = {"driver": "rtlsdr", "label": "Generic RTL2832U", "serial": "00000001"}
        remote = {"driver": "sdrplay", "remote": "tcp://10.0.0.2:55132", "serial": "1"}
        det = lambda devs, ids=(), serial="": hfdl_receiver.detect_sdr(v, usb_ids=set(ids), soapy_devices=devs, serial=serial)
        # The SDRplay API wins over SoapyMiri for the same radio, and over sound cards
        d = det([audio, miri, rsp1a], ids={"1df7:3000"})
        self.assertEqual((d["soapysdr"], d["agc"], d["gain_elements"]), ("driver=sdrplay", "on", "RFGR=0"))
        self.assertIn("RSP1A", d["label"])
        # A clone seen only by SoapyMiri still works (FM-only hardware, but selected)
        self.assertEqual(det([audio, miri], ids={"1df7:2500"})["soapysdr"], "driver=miri")
        # Any other SoapySDR radio is used generically, before SoapyMiri
        d = det([miri, rtl])
        self.assertEqual((d["soapysdr"], d["agc"], d["rate"]), ("driver=rtlsdr", "on", 2000000))
        # Sound cards and radios on other machines are never auto-selected
        self.assertEqual(det([audio, remote], ids=set())["label"], "Airspy HF+ (default)")
        # The HF+ keeps its native backend even when SoapySDR sees radios too
        self.assertEqual(det([rsp1a], ids={"03eb:800c", "1df7:3000"})["kind"], "airspyhf")
        # ... unless --serial names the SoapySDR radio
        self.assertEqual(det([rsp1a], ids={"03eb:800c", "1df7:3000"}, serial="2203012345")["kind"], "soapysdr")
        # --serial picks among several radios; an unknown serial falls back to the USB guess
        self.assertIn("2203099999", det([rsp1a, rsp1a_b], serial="2203099999")["label"])
        self.assertEqual(det([rtl], ids={"1df7:3000"}, serial="nope")["soapysdr"], "driver=sdrplay")

    def test_auto_detect_skips_radios_without_hf(self):
        """A field install with no SDRplay API yet: SoapySDR saw an Airspy R2/Mini and the
        RSP1A only through SoapyMiri. Neither may be picked; aim at the SDRplay API and say why."""
        v = "0.2.0 (libacars 2.2.3, soapysdr)"
        airspy = {"driver": "airspy", "label": "AirSpy One [0123456789abcdef]", "serial": "0123456789abcdef"}
        miri_rsp1a = {"driver": "miri", "label": "SDRplay RSP1A", "miri": "0"}
        rsp1a = {"driver": "sdrplay", "label": "SDRplay Dev0 RSP1A 2203012345", "serial": "2203012345"}
        d = hfdl_receiver.detect_sdr(v, usb_ids={"1df7:3000", "1d50:60a1"}, soapy_devices=[airspy, miri_rsp1a])
        self.assertEqual(d["soapysdr"], "driver=sdrplay")
        self.assertIn("does not list it", d["label"])
        notes = " | ".join(d["notes"])
        self.assertIn("AirSpy One", notes)
        self.assertIn("cannot tune HF", notes)
        self.assertIn("only through SoapyMiri", notes)
        self.assertIn("SDRPLAY-SETUP", notes)
        # Once the SDRplay API is installed, it is chosen, with the others noted
        d = hfdl_receiver.detect_sdr(v, usb_ids={"1df7:3000", "1d50:60a1"},
                                     soapy_devices=[airspy, miri_rsp1a, rsp1a])
        self.assertEqual((d["soapysdr"], d["label"]), ("driver=sdrplay", "SDRplay Dev0 RSP1A 2203012345"))
        # A VHF-only radio alone is never auto-picked
        d = hfdl_receiver.detect_sdr(v, usb_ids={"1d50:60a1"}, soapy_devices=[airspy])
        self.assertEqual(d["label"], "SDRplay (SoapySDR default)")
        self.assertIn("cannot tune HF", " ".join(d["notes"]))
        # An MSi2500 clone (generic label) is still usable through SoapyMiri
        clone = {"driver": "miri", "label": "Mirics MSi2500 default (e.g. VTX3D card)", "miri": "0"}
        self.assertEqual(hfdl_receiver.detect_sdr(v, usb_ids={"1df7:2500"}, soapy_devices=[clone])["soapysdr"],
                         "driver=miri")

    def test_soapy_device_list_and_serial_args(self):
        self.assertEqual(hfdl_receiver.parse_soapy_line("driver=sdrplay,label=SDRplay Dev0 RSP1A 22,serial=22\n"),
                         {"driver": "sdrplay", "label": "SDRplay Dev0 RSP1A 22", "serial": "22"})
        self.assertEqual(hfdl_receiver.with_serial("driver=sdrplay", "22"), "driver=sdrplay,serial=22")
        self.assertEqual(hfdl_receiver.with_serial("driver=sdrplay,serial=7", "22"), "driver=sdrplay,serial=7")
        self.assertEqual(hfdl_receiver.with_serial("driver=sdrplay", ""), "driver=sdrplay")
        d = tempfile.mkdtemp()
        try:
            fake = os.path.join(d, "hfdl-rx")
            with open(fake, "w") as f:
                f.write("#!/bin/sh\n[ \"$1\" = --list-devices ] || exit 2\n"
                        "echo '[INFO] noise on stdout from a module'\n"
                        "echo 'default_input=True,driver=audio,label=Built-in Audio'\n"
                        "echo 'driver=sdrplay,label=SDRplay Dev0 RSP1A 22,serial=22'\n")
            os.chmod(fake, 0o755)
            devs = hfdl_receiver.list_soapy_devices(fake)
            self.assertEqual([x["driver"] for x in devs], ["audio", "sdrplay"])
            self.assertEqual(hfdl_receiver.list_soapy_devices(os.path.join(d, "missing")), [])
        finally:
            shutil.rmtree(d)

    def test_band_history_prefers_squitter_active_bands(self):
        d = tempfile.mkdtemp()
        try:
            h = hfdl_receiver.BandHistory(os.path.join(d, "bh.json"))
            self.assertEqual(h.choose([21, 17, 13, 8, 6], 11, active_bands=[8, 6]), 8)
            self.assertIn("active", h.reason)
        finally:
            shutil.rmtree(d)

    def test_band_history_rotates_when_all_zero(self):
        """When every band scored 0 near this hour, rotate least-recently-tried instead of spinning on bands[0]."""
        d = tempfile.mkdtemp()
        try:
            h = hfdl_receiver.BandHistory(os.path.join(d, "bh.json"))
            t = 1796650000
            h.add(17, 13, 0.0, now=t)
            h.add(13, 13, 0.0, now=t + 150)
            h.add(10, 13, 0.0, now=t + 300)
            # 17 was tried oldest -> try 17, then 13, then 10 (no spinning on 17)
            self.assertEqual(h.choose([17, 13, 10], 13, now=t + 450), 17)
            h.add(17, 13, 0.0, now=t + 600)
            self.assertEqual(h.choose([17, 13, 10], 13, now=t + 600), 13)
            self.assertIn("least recent", h.reason)
            # If squitters report 10 is active, prefer 10 over older quiet bands
            self.assertEqual(h.choose([17, 13, 10], 13, now=t + 600, active_bands=[10]), 10)
            self.assertIn("active", h.reason)
        finally:
            shutil.rmtree(d)

    def test_band_history_tries_each_band_then_the_best(self):
        d = tempfile.mkdtemp()
        try:
            h = hfdl_receiver.BandHistory(os.path.join(d, "bh.json"))
            self.assertEqual(h.choose([13, 11, 8], 3), 13)
            h.add(13, 3, 0.5)
            self.assertEqual(h.choose([13, 11, 8], 3), 11)
            h.add(11, 3, 4.0)
            h.add(8, 3, 1.0)
            self.assertEqual(h.choose([13, 11, 8], 3), 11)
            h2 = hfdl_receiver.BandHistory(os.path.join(d, "bh.json"))
            self.assertEqual(h2.get(11, 3), 4.0)
        finally:
            shutil.rmtree(d)

    def test_band_history_borrows_nearby_hours_and_retries(self):
        d = tempfile.mkdtemp()
        try:
            h = hfdl_receiver.BandHistory(os.path.join(d, "bh.json"))
            t = 1796600000
            h.add(6, 3, 11.9, now=t)
            h.add(8, 3, 3.5, now=t)
            h.add(10, 3, 0.1, now=t)
            # the next hours borrow hour 3: stay on 6, no tour of 8 and 10
            self.assertEqual(h.choose([6, 8, 10], 4, now=t + 3600), 6)
            self.assertEqual(h.reason, "best, from nearby hours")
            self.assertEqual(h.choose([6, 8, 10], 6, now=t + 3600), 6)
            h.add(10, 22, 0.5, now=t)
            self.assertAlmostEqual(h.estimate(10, 0), 0.5)      # across midnight: 22 is 2 h from 0, 3 is 3 h
            # more than NEAR hours away: nothing to borrow, so try each band
            self.assertIsNone(h.estimate(6, 7))
            self.assertEqual(h.choose([6, 8, 10], 7, now=t + 3600), 6)
            self.assertEqual(h.reason, "not tried near this hour")
            # two scored hours equally near: their mean
            h.add(6, 5, 2.1, now=t)
            self.assertAlmostEqual(h.estimate(6, 4), 7.0)
            # 6 is dwelt on all along; 8 and 10 come due after RETRY, the longest first
            later = t + hfdl_receiver.RETRY
            h.add(6, 4, 5.0, now=later)
            h.v["tried"]["10"] = t - 60
            self.assertEqual(h.choose([6, 8, 10], 4, now=later), 10)
            self.assertTrue(h.reason.startswith("not tried for"), h.reason)
            h.add(10, 4, 0.2, now=later)
            self.assertEqual(h.choose([6, 8, 10], 4, now=later), 8)
            h.add(8, 4, 1.0, now=later)
            self.assertEqual(h.choose([6, 8, 10], 4, now=later), 6)
            # an old history without "tried" times: nothing falls due at once
            with open(os.path.join(d, "old.json"), "w") as f:
                json.dump({"6": {"3": 11.9}, "8": {"3": 3.5}}, f)
            old = hfdl_receiver.BandHistory(os.path.join(d, "old.json"))
            self.assertEqual(old.choose([6, 8], 3), 6)
        finally:
            shutil.rmtree(d)


class AutoBands(unittest.TestCase):
    def test_stays_on_a_band_without_restarting(self):
        """Try 13 then 11 (both untried), back to 13 (the better), then stay:
        three starts of the decoder in five dwells, not five."""
        d = tempfile.mkdtemp()
        try:
            fake = os.path.join(HERE, "fake", "dumphfdl")
            proc = subprocess.Popen([sys.executable, os.path.join(HERE, "..", "hfdl_receiver.py"), "--band", "auto",
                                     "--bands", "13,11", "--dwell", "0.05", "--archive", d, "--dumphfdl", fake,
                                     "--source-cmd", "sleep 60"], stderr=subprocess.PIPE, text=True)
            time.sleep(16.5)
            proc.terminate()
            err = proc.communicate(timeout=20)[1]
            starts = []
            for name in os.listdir(d):
                if name.startswith("hfdl-"):
                    with open(os.path.join(d, name)) as f:
                        starts += [json.loads(l)["receiver"]["band"] for l in f
                                   if '"receiver"' in l and '"start"' in l]
            self.assertEqual(starts, [13, 11, 13], err)
            self.assertGreaterEqual(err.count("staying"), 1, err)
            with open(os.path.join(d, "receiver.json")) as f:
                self.assertEqual(json.load(f)["dumphfdl_version"], "9.9.9-test (libacars 2.2.1)")
        finally:
            shutil.rmtree(d)

    def test_status_on_a_quiet_band(self):
        """receiver.json is written when a band starts, not only when a PDU comes."""
        d = tempfile.mkdtemp()
        try:
            quiet = os.path.join(d, "dumphfdl")
            with open(quiet, "w") as f:
                f.write("#!/bin/sh\n[ \"$1\" = --version ] && { echo 'dumphfdl 1.0'; exit 0; }\nexec sleep 60\n")
            os.chmod(quiet, 0o755)
            arch = os.path.join(d, "archive")
            proc = subprocess.Popen([sys.executable, os.path.join(HERE, "..", "hfdl_receiver.py"), "--band", "6",
                                     "--archive", arch, "--dumphfdl", quiet, "--source-cmd", "sleep 60"],
                                    stderr=subprocess.PIPE, text=True)
            p = os.path.join(arch, "receiver.json")
            for _ in range(50):
                if os.path.exists(p):
                    break
                time.sleep(0.1)
            proc.terminate()
            err = proc.communicate(timeout=20)[1]
            with open(p) as f:
                st = json.load(f)
            self.assertEqual((st["band"], st["pdus_band"], st["dumphfdl_version"]), (6, 0, "1.0"), err)
        finally:
            shutil.rmtree(d)

    def test_live_band_control_auto_and_manual(self):
        """Writing archive/receiver_control.json switches between auto and manual bands cleanly."""
        d = tempfile.mkdtemp()
        try:
            quiet = os.path.join(d, "dumphfdl")
            with open(quiet, "w") as f:
                f.write("#!/bin/sh\n[ \"$1\" = --version ] && { echo 'dumphfdl 1.0'; exit 0; }\nexec sleep 60\n")
            os.chmod(quiet, 0o755)
            arch = os.path.join(d, "archive")
            os.makedirs(arch)
            proc = subprocess.Popen([sys.executable, os.path.join(HERE, "..", "hfdl_receiver.py"),
                                     "--band", "auto", "--bands", "13,11", "--dwell", "15",
                                     "--archive", arch, "--dumphfdl", quiet, "--source-cmd", "sleep 60"],
                                    stderr=subprocess.PIPE, text=True)
            p = os.path.join(arch, "receiver.json")
            ctrl = os.path.join(arch, "receiver_control.json")

            def wait_for(pred, timeout=8.0):
                end = time.time() + timeout
                st = None
                while time.time() < end:
                    if os.path.exists(p):
                        try:
                            with open(p) as f:
                                st = json.load(f)
                            if pred(st):
                                return st
                        except ValueError:
                            pass
                    time.sleep(0.15)
                return st

            st = wait_for(lambda s: s.get("mode") == "auto" and s.get("band") == 13)
            self.assertIsNotNone(st)
            self.assertEqual((st["mode"], st["band"]), ("auto", 13))

            # Switch to manual band 10
            with open(ctrl, "w") as f:
                json.dump({"mode": "manual", "band": 10, "t": time.time()}, f)
            st = wait_for(lambda s: s.get("mode") == "fixed" and s.get("band") == 10)
            self.assertEqual((st["mode"], st["band"], st["restarts"]), ("fixed", 10, 0))

            # Switch back to auto
            with open(ctrl, "w") as f:
                json.dump({"mode": "auto", "band": None, "t": time.time() + 1}, f)
            st = wait_for(lambda s: s.get("mode") == "auto" and s.get("band") in (13, 11))
            self.assertEqual((st["mode"], st["restarts"]), ("auto", 0))
            self.assertIn(st["band"], (13, 11))

            proc.terminate()
            proc.communicate(timeout=20)
        finally:
            shutil.rmtree(d)


class Rollup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.arch = os.path.join(cls.dir, "archive")
        os.makedirs(cls.arch)
        shutil.copy(SAMPLE, os.path.join(cls.arch, "capture.jsonl"))
        # receiver lines: listened to 13276 for 10 minutes on either side of an hour, with noise floor
        with open(os.path.join(cls.arch, "hfdl-20260823.jsonl"), "w") as f:
            t0 = 1787526000 - 600
            for i in range(21):
                ev = "start" if i == 0 else "stop" if i == 20 else "heartbeat"
                f.write(json.dumps({"receiver": {"t": t0 + 60 * i, "event": ev, "band": 13,
                                                 "channels": [13276.0], "noise_dbfs": {"13276.0": -96.5}}}) + "\n")
        cls.db = os.path.join(cls.dir, "obs.db")
        cls.n = rollup.rollup(cls.arch, cls.db)
        cls.con = sqlite3.connect(cls.db)

    @classmethod
    def tearDownClass(cls):
        cls.con.close()
        shutil.rmtree(cls.dir)

    def q(self, sql, *a):
        return self.con.execute(sql, a).fetchall()

    def test_counts(self):
        with open(SAMPLE) as f:
            lines = f.readlines()
        self.assertEqual(self.n, len(lines))
        pdus, errs = self.q("SELECT SUM(pdus), SUM(errs) FROM hourly")[0]
        # good MPDU headers are skipped, not counted
        good_mpdus = sum(1 for l in lines if '"mpdu":{"err":false' in l)
        self.assertEqual(pdus, len(lines) - good_mpdus)
        self.assertGreater(errs, 0)

    def test_rerun_reads_nothing(self):
        self.assertEqual(rollup.rollup(self.arch, self.db), 0)

    def test_squitters_and_network(self):
        with open(SAMPLE) as f:
            n = sum(1 for l in f if '"spdu":{"err":false' in l)
        self.assertEqual(self.q("SELECT SUM(spdus) FROM gs_heard WHERE gs=4")[0][0], n)
        # Riverhead's squitters list other stations' frequencies
        rows = dict(self.q("SELECT gs, freqs FROM net_seen"))
        self.assertIn(4, rows)
        self.assertIn(13276.0, json.loads(rows[4]))
        self.assertGreater(len(rows), 3)

    def test_identity_from_logon(self):
        # 13 MHz: CX0876 B-LXQ, an ACARS message with its registration
        r = self.q("SELECT reg, flt, dir, lbl FROM messages WHERE reg='B-LXQ'")
        self.assertEqual(r[0][:3], ("B-LXQ", "CX0876", "DL"))
        self.assertGreater(self.q("SELECT COUNT(*) FROM ac_ids")[0][0], 0)

    def test_positions(self):
        src = dict(self.q("SELECT src, COUNT(*) FROM positions GROUP BY src"))
        self.assertGreater(src.get("perf", 0), 0)
        self.assertGreater(src.get("freqdata", 0), 0)
        # Volaris 5504's position report, N21306W091291 (the cross-check in hfdl-tools' README)
        r = self.q("SELECT lat, lon FROM positions WHERE src='acars'")
        self.assertTrue(any(abs(la - 21.51) < 0.01 and abs(lo + 91.485) < 0.01 for la, lo in r), r)

    def test_aircraft_view(self):
        heard, total = self.q("SELECT SUM(heard), COUNT(*) FROM ac_heard")[0]
        self.assertGreater(total, heard)
        self.assertGreater(heard, 0)

    def test_listen(self):
        rows = self.q("SELECT hour, freq, secs FROM listen ORDER BY hour")
        self.assertEqual([(r[0], r[1]) for r in rows], [(1787522400, 13276.0), (1787526000, 13276.0)])
        self.assertEqual([r[2] for r in rows], [600, 600])

    def test_noise_skew_perf_and_cross_run_dedup(self):
        n_rows = self.q("SELECT freq, SUM(noise_sum)/SUM(noise_n) FROM channel_noise GROUP BY freq")
        self.assertEqual(len(n_rows), 1)
        self.assertAlmostEqual(n_rows[0][1], -96.5, places=1)
        self.assertGreater(self.q("SELECT COUNT(*) FROM skew_stats")[0][0], 0)
        self.assertGreater(self.q("SELECT COUNT(*) FROM perf_stats")[0][0], 0)
        # Cross-run ACARS deduplication: append a repeat ACARS message in a new rollup() call
        d = tempfile.mkdtemp()
        try:
            arch = os.path.join(d, "arch")
            os.makedirs(arch)
            db = os.path.join(d, "db.sqlite")
            msg = {"hfdl": {"t": {"sec": 1787525000, "usec": 0}, "freq": 13276000, "bit_rate": 300,
                            "sig_level": -90.0, "noise_level": -95.0,
                            "lpdu": {"err": False, "src": {"type": "Aircraft", "id": 5},
                                     "dst": {"type": "Ground station", "id": 4},
                                     "type": {"id": 29, "name": "Unnumbered ack'ed data"},
                                     "hfnpdu": {"err": False, "type": {"id": 255, "name": "Enveloped data"},
                                                "acars": {"err": False, "reg": ".N12345", "label": "H1",
                                                          "blk_id": "1", "msg_num": "M01", "msg_text": "HELLO"}}}}}
            p1 = os.path.join(arch, "hfdl-20260823.jsonl")
            with open(p1, "w") as f:
                f.write(json.dumps(msg) + "\n")
            rollup.rollup(arch, db)
            # Append duplicate 60 s later and run a fresh rollup process/call
            msg["hfdl"]["t"]["sec"] = 1787525060
            with open(p1, "a") as f:
                f.write(json.dumps(msg) + "\n")
            rollup.rollup(arch, db)
            con = sqlite3.connect(db)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 1)
            con.close()
        finally:
            shutil.rmtree(d)

    def test_page_data(self):
        t = systable.parse()
        st = {"lat": 29.94, "lon": -89.96}
        o = api.overview(self.db, self.arch, t, 24 * 3650, st)
        rh = next(s for s in o["stations"] if s["id"] == 4)
        self.assertTrue(rh["heard"])
        self.assertGreater(rh["km"], 1500)
        self.assertTrue(any(b["band"] == 10 for b in o["available_bands"]))
        o1 = api.overview(self.db, self.arch, t, 1, st)
        self.assertEqual(o1["hours"], 1)
        p = api.propagation(self.db, t, 3650, None, st)
        row = next(r for r in p["rows"] if r["gs"] == 4 and r["freq"] == 13276.0)
        # 600 s in each of two hours: both count as listened (the threshold is 120 s)
        self.assertEqual(sum(row["listened"]), 2)
        n = api.network(self.db, t, 24 * 30)
        self.assertEqual(len(n["stations"]), 16)
        m = api.messages(self.db, t, {"ac": ["lxq"]})
        self.assertEqual(m["total"], 1)
        self.assertIn("B-LXQ", api.messages_csv(self.db, t, {"ac": ["B-LXQ"]}))
        f = api.flights(self.db, t, 72, st)
        self.assertIsInstance(f["aircraft"], list)


class OddRecords(unittest.TestCase):
    """Records that once stopped the rollup for good (a field report, December 2026)."""

    @staticmethod
    def freq_data(t, **slots):
        gs = {"type": "Ground station", "id": 4, "name": "Riverhead, New York"}
        return {"hfdl": {"t": {"sec": t}, "freq": 13276000, "bit_rate": 300, "lpdu": {
            "err": False, "src": {"type": "Aircraft", "id": 9}, "dst": gs, "type": {"id": 13, "name": "Unnumbered data"},
            "hfnpdu": {"err": False, "type": {"id": 213, "name": "Frequency data"}, "flight_id": "TST123",
                       "pos": {"lat": 40.0, "lon": -60.0}, "freq_data": [dict({"gs": gs}, **slots)]}}}}

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.db = os.path.join(self.d, "o.db")
        self.file = os.path.join(self.d, "hfdl-20261214.jsonl")

    def tearDown(self):
        shutil.rmtree(self.d)

    def write(self, *records):
        with open(self.file, "a") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")

    def ask(self, sql):
        con = sqlite3.connect(self.db)
        try:
            return con.execute(sql).fetchall()
        finally:
            con.close()

    def test_slot_without_a_frequency(self):
        self.write(self.freq_data(1797291847, listening_on_freqs=[{"id": 2, "freq": 13276.0}, {"id": 7}],
                                  heard_on_freqs=[{"id": 2, "freq": 13276.0}, {"id": 8}]))
        self.assertEqual(rollup.rollup(self.d, self.db), 1)
        self.assertEqual(self.ask("SELECT freq, heard FROM ac_heard"), [(13276.0, 1)])
        self.assertEqual(self.ask("SELECT COUNT(*) FROM positions"), [(1,)])

    def test_bad_record_does_not_hold_up_the_rest(self):
        import contextlib
        import io
        good = self.freq_data(1797291847, listening_on_freqs=[{"id": 2, "freq": 13276.0}])
        bad = self.freq_data(1797291848, listening_on_freqs=[{"id": 2, "freq": 11387.0}, {"id": 3, "freq": "?"}])
        self.write(good, bad, {"hfdl": "nonsense"}, good)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(rollup.rollup(self.d, self.db), 2)
        self.assertEqual(err.getvalue().count("passed over a record"), 2)
        self.assertEqual(self.ask("SELECT SUM(pdus) FROM hourly"), [(2,)])
        # nothing half-written from the bad one, and it is not read again
        self.assertEqual(self.ask("SELECT COUNT(*) FROM ac_heard WHERE freq = 11387.0"), [(0,)])
        self.assertEqual(rollup.rollup(self.d, self.db), 0)

    def test_database_trouble_still_stops_the_run(self):
        """and leaves everything for the next run to count once"""
        good = self.freq_data(1797291847, listening_on_freqs=[])
        self.write(good, good)
        real, calls = rollup.Ingest.pdu, []

        def pdu(ing, h):
            calls.append(1)
            if len(calls) == 2:
                raise sqlite3.OperationalError("database or disk is full")
            real(ing, h)
        rollup.Ingest.pdu = pdu
        try:
            with self.assertRaises(sqlite3.OperationalError):
                rollup.rollup(self.d, self.db)
        finally:
            rollup.Ingest.pdu = real
        self.assertEqual(rollup.rollup(self.d, self.db), 2)
        self.assertEqual(self.ask("SELECT SUM(pdus) FROM hourly"), [(2,)])

    def test_live_feed_squitter_slot_without_a_frequency(self):
        sp = {"err": False, "src": {"type": "Ground station", "id": 4},
              "gs_status": [{"gs": {"type": "Ground station", "id": 4}, "freqs": [{"id": 2, "freq": 13276.0}, {"id": 7}]}]}
        line = api.summarize({"t": {"sec": 1}, "freq": 13276000, "spdu": sp}, systable.parse(None))
        self.assertTrue(line["what"].endswith("13276"))


class SpaceWeather(unittest.TestCase):
    """spacewx.py on canned NOAA answers: nothing here goes to the internet."""
    FEEDS = {
        "json/planetary_k_index_1m.json": [{"time_tag": "2026-12-18T00:19:00", "kp_index": 5, "estimated_kp": 5.33}],
        "products/noaa-planetary-k-index.json": [
            {"time_tag": "2026-12-17T18:00:00", "Kp": 2.33, "a_running": 9, "station_count": 7},
            {"time_tag": "2026-12-17T21:00:00", "Kp": 5.67, "a_running": 9, "station_count": 7}],
        "json/goes/primary/xrays-6-hour.json": [
            {"time_tag": "2026-12-17T22:00:00Z", "flux": 2.5e-5, "energy": "0.1-0.8nm"},
            {"time_tag": "2026-12-17T22:00:00Z", "flux": 3e-6, "energy": "0.05-0.4nm"},
            {"time_tag": "2026-12-18T00:20:00Z", "flux": 1.8e-7, "energy": "0.1-0.8nm"}],
        "json/goes/primary/integral-protons-6-hour.json": [
            {"time_tag": "2026-12-18T00:20:00Z", "flux": 0.29, "energy": ">=10 MeV"}],
        "products/noaa-scales.json": {"0": {"R": {"Scale": "0"}, "S": {"Scale": "0"}, "G": {"Scale": "1"}}},
    }

    def fetch(self, path):
        return json.loads(json.dumps(self.FEEDS[path]))

    def test_scales(self):
        self.assertEqual(spacewx.flare_class(1.8e-7), "B1.8")
        self.assertEqual(spacewx.flare_class(2.5e-5), "M2.5")
        self.assertEqual(spacewx.flare_class(1.2e-4), "X1.2")
        self.assertEqual([spacewx.r_scale(x) for x in (9e-6, 1e-5, 5e-5, 1e-4, 1e-3, 2e-3)], [0, 1, 2, 3, 4, 5])
        self.assertEqual([spacewx.g_scale(k) for k in (4.67, 5.0, 5.67, 9.0)], [0, 1, 1, 5])
        self.assertEqual([spacewx.s_scale(p) for p in (0.3, 10, 150)], [0, 1, 2])

    def test_snapshot_archive_and_rollup(self):
        d = tempfile.mkdtemp()
        try:
            archive, db = os.path.join(d, "archive"), os.path.join(d, "o.db")
            self.assertTrue(spacewx.refresh(archive, fetch=self.fetch, now=1797553700))
            self.assertFalse(spacewx.refresh(archive, fetch=self.fetch, now=1797553800))    # 5 min apart
            now = spacewx.describe(spacewx.read_latest(archive))
            self.assertEqual((now["kp"], now["kp_word"], now["G"], now["R"], now["S"]), (5.67, "storm", 1, 0, 0))
            self.assertEqual(now["kp_minute"], 5.33)
            self.assertEqual((now["flare"], now["flare_max6h"]), ("B1.8", "M2.5"))
            rollup.rollup(archive, db)
            con = sqlite3.connect(db)
            self.assertEqual(con.execute("SELECT t, kp FROM kp3h ORDER BY t").fetchall(),
                             [(1797530400, 2.33), (1797541200, 5.67)])
            con.close()
            # NOAA revises a 3-hour value: the newer one stands
            self.FEEDS = dict(self.FEEDS)
            self.FEEDS["products/noaa-planetary-k-index.json"] = [
                {"time_tag": "2026-12-17T21:00:00", "Kp": 5.33, "a_running": 9, "station_count": 8}]
            self.assertTrue(spacewx.refresh(archive, fetch=self.fetch, now=1797554100))
            rollup.rollup(archive, db)
            sw = api.space_weather(api.connect(db), archive, 1797530400)
            self.assertEqual(sw["kp3h"], [[1797530400, 2.33], [1797541200, 5.33]])
            self.assertEqual(sw["xray_hour"][0][1], 2.5e-5)
        finally:
            shutil.rmtree(d)

    def test_minute_estimate_after_a_boundary(self):
        """just after 00Z the minute estimate is 0: the 3-hour value is shown"""
        s = {"t": 1797553700, "kp": 0.0, "kp3": [[1797541200, 2.33]]}
        self.assertEqual(spacewx.describe(s)["kp"], 2.33)
        s["kp"] = 6.0
        self.assertEqual((spacewx.describe(s)["kp"], spacewx.describe(s)["G"]), (6.0, 2))

    def test_first_reading_fills_in_the_week(self):
        week = [{"time_tag": "2026-12-%02dT%02d:00:00" % (11 + i // 8, 3 * (i % 8)), "Kp": 1.0} for i in range(56)]
        feeds = dict(self.FEEDS, **{"products/noaa-planetary-k-index.json": week})
        self.assertEqual(len(spacewx.snapshot(lambda p: feeds[p], None)["kp3"]), 56)
        self.assertEqual(len(spacewx.snapshot(lambda p: feeds[p])["kp3"]), spacewx.KEEP_KP3)

    def test_offline_and_switched_off(self):
        d = tempfile.mkdtemp()
        old = os.environ.get("HFDL_SPACEWX")
        try:
            def down(path):
                raise OSError("network is unreachable")
            import contextlib
            import io
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertFalse(spacewx.refresh(d, fetch=down, now=1797553700))
            self.assertIsNone(api.space_weather(sqlite3.connect(":memory:"), d, 0)["now"])
            self.assertEqual(glob.glob(os.path.join(d, "*.jsonl")), [])
            os.environ["HFDL_SPACEWX"] = "off"
            self.assertFalse(spacewx.refresh(d, fetch=self.fetch, now=1797560000))
        finally:
            if old is None:
                os.environ.pop("HFDL_SPACEWX", None)
            else:
                os.environ["HFDL_SPACEWX"] = old
            shutil.rmtree(d)


FAKE_DECODER = r"""#!/usr/bin/env python3
# A stand-in hfdl-rx for the retune tests: acknowledges "tune" lines on stdin
import json, os, sys, time
if "--help" in sys.argv:
    print("  --control-stdin   take commands on stdin"); sys.exit(0)
if "--version" in sys.argv:
    print("hfdl-rx 0.2.0-test (libacars 2.2.1)"); sys.exit(0)
a = sys.argv
centre = float(a[a.index("--centerfreq") + 1])
def pdu(khz):
    print(json.dumps({"hfdl": {"t": {"sec": time.time()}, "freq": khz * 1000}}), flush=True)
pdu(centre)
for line in sys.stdin:
    w = line.split()
    if w and w[0] == "tune":
        ok = not os.environ.get("FAKE_TUNE_FAIL")
        print(json.dumps({"hfdl_tuned": {"t": time.time(), "id": int(w[1]), "ok": ok,
                                          "centre_khz": float(w[2]), "channels": [float(x) for x in w[3:]]}}), flush=True)
        if ok:
            pdu(float(w[2]))
"""


class Retune(unittest.TestCase):
    """Band changes by retuning the running decoder (--control-stdin) instead of a new one."""

    def args(self, d, decoder, retune="auto"):
        class Args:
            band = "auto"
            bands = "6,8"
            dwell = 15
            probe_mins = 0
            centre = None
            channels = ""
            archive = d
            udp = []
            station_id = ""
            system_table = os.path.abspath(systable.DEFAULT_PATH)
            dumphfdl = ""
            serial = ""
            lna = False
            agc = None
            attenuation = None
            soapysdr = "driver=sdrplay"
            gain = None
            gain_elements = ""
            bandwidth = None
            antenna = ""
            soapy_settings = ""
            ppm = None
            source_cmd = ""
            iq_file = ""
            rate = 2000000
            format = "cf32"
            debug = False
            verbose = False
        Args.decoder = decoder
        Args.retune = retune
        return Args()

    def fake(self, d):
        path = os.path.join(d, "hfdl-rx")
        with open(path, "w") as f:
            f.write(FAKE_DECODER)
        os.chmod(path, 0o755)
        return path

    def two_bands(self, r):
        nxt = lambda *a, **k: 8  # noqa: E731
        n1, b1 = r.run_band(6, 6613.0, [6559.0, 6661.0], 1, nxt)
        pid1 = r.live["p"].pid if r.live else None
        n2, b2 = r.run_band(8, 8902.5, [8912.0, 8927.0], 1, lambda *a, **k: 6)
        pid2 = r.live["p"].pid if r.live else None
        r.stop.set()
        r._drop_live()
        return (n1, b1, pid1), (n2, b2, pid2)

    def test_soapysdr_keeps_one_decoder(self):
        d = tempfile.mkdtemp()
        try:
            r = hfdl_receiver.Receiver(self.args(d, self.fake(d)))
            self.assertTrue(r.retune)
            self.assertIn("--control-stdin", r.command(6613.0, [6661.0])[1])
            (n1, b1, pid1), (n2, b2, pid2) = self.two_bands(r)
            self.assertEqual((n1, b1, n2, b2), (1, 8, 1, 6))     # one PDU from each band's start
            self.assertIsNotNone(pid1)
            self.assertEqual(pid1, pid2)
        finally:
            shutil.rmtree(d)

    def test_failed_retune_starts_a_new_decoder(self):
        d = tempfile.mkdtemp()
        os.environ["FAKE_TUNE_FAIL"] = "1"
        try:
            r = hfdl_receiver.Receiver(self.args(d, self.fake(d)))
            (n1, _, pid1), (n2, _, pid2) = self.two_bands(r)
            self.assertEqual((n1, n2), (1, 1))
            self.assertNotEqual(pid1, pid2)
        finally:
            os.environ.pop("FAKE_TUNE_FAIL", None)
            shutil.rmtree(d)

    def test_off_and_hf_plus_restart_per_band(self):
        d = tempfile.mkdtemp()
        try:
            r = hfdl_receiver.Receiver(self.args(d, self.fake(d), retune="off"))
            self.assertFalse(r.retune)
            self.assertNotIn("--control-stdin", r.command(6613.0, [6661.0])[1])
            (n1, _, pid1), (n2, _, _) = self.two_bands(r)
            self.assertEqual((n1, n2, pid1), (1, 1, None))      # nothing kept between bands
            a = self.args(d, self.fake(d))
            a.soapysdr = ""
            self.assertFalse(hfdl_receiver.Receiver(a).retune)  # auto: SoapySDR radios only
        finally:
            shutil.rmtree(d)

    @unittest.skipUnless(os.path.exists(os.path.join(HERE, "..", "decoder", "hfdl-rx")), "decoder not built")
    def test_decoder_tunes_a_running_input(self):
        """hfdl-rx --control-stdin: a tune between two halves of a recording takes effect, then EOF ends it"""
        import struct
        import random
        d = tempfile.mkdtemp()
        try:
            fifo = os.path.join(d, "iq")
            os.mkfifo(fifo)
            rnd = random.Random(1)
            half = struct.pack("<%df" % (2 * 96000), *[rnd.gauss(0, 0.01) for _ in range(2 * 96000)])
            p = subprocess.Popen([os.path.join(HERE, "..", "decoder", "hfdl-rx"), "--control-stdin",
                                  "--iq-file", fifo, "--sample-format", "CF32", "--sample-rate", "192000",
                                  "--centerfreq", "8901", "--stats-interval", "0.1", "8957"],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            out = open(fifo, "wb")
            out.write(half)
            out.flush()
            chans = []
            for line in p.stdout:                       # stats from the first half
                d1 = json.loads(line)
                if "hfdl_stats" in d1:
                    chans.append([c["freq_khz"] for c in d1["hfdl_stats"]["channels"]])
                    break
            p.stdin.write("tune 3 8901 8912 8927\n")
            p.stdin.flush()
            time.sleep(0.3)
            out.write(half)
            out.close()
            acks = []
            for line in p.stdout:
                d1 = json.loads(line)
                if "hfdl_tuned" in d1:
                    acks.append(d1["hfdl_tuned"])
                elif "hfdl_stats" in d1:
                    chans.append([c["freq_khz"] for c in d1["hfdl_stats"]["channels"]])
            p.stdin.close()
            self.assertEqual(p.wait(timeout=10), 0)
            p.stdout.close()
            self.assertEqual([(a["id"], a["ok"], a["channels"]) for a in acks], [(3, True, [8912.0, 8927.0])])
            self.assertEqual(chans[0], [8957.0])
            self.assertEqual(chans[-1], [8912.0, 8927.0])
        finally:
            shutil.rmtree(d)


class WsprTable(unittest.TestCase):
    """wspr.py on canned wspr.live answers: nothing here goes to the internet."""
    WORLD = {"data": [[7, 30000, -16.2], [10, 9000, -19.0], [14, 7000, -19.2]]}
    # ground station 4 (Riverhead): paths from the square around 37.5,-82.5 and from Europe
    GS = {"data": [[4, 10, 37.5, -82.5, 40, -18.0], [4, 10, 37.5, -77.5, 8, -20.0], [4, 7, 52.5, 2.5, 300, -15.0],
                   [4, 14, 37.5, -82.5, 3, -22.0], [2, 18, 37.5, -82.5, 2, -24.0], [2, 7, 22.5, -157.5, 40, -10.0]]}
    HERE = {"lat": 37.0, "lon": -81.0}

    def fetch(self, q):
        return self.GS if "ARRAY JOIN" in q else self.WORLD

    def test_band_pairs(self):
        self.assertEqual({b: wspr.wspr_band(b) for b in (2, 3, 4, 5, 6, 8, 10, 11, 13, 15, 17, 21)},
                         {2: 3, 3: 3, 4: 5, 5: 5, 6: 7, 8: 10, 10: 10, 11: 10, 13: 14, 15: 14, 17: 18, 21: 21})

    def test_query_carries_only_ground_stations(self):
        stations = list(systable.parse(None)["stations"].values())
        q = wspr.gs_query(stations)
        self.assertIn("(4,40.88,-72.64)", q)                  # Riverhead, public
        self.assertEqual(q.count("),("), len(stations) - 1)
        # everything refresh() sends, with the receiver somewhere unmistakable
        sent, d = [], tempfile.mkdtemp()
        try:
            wspr.refresh(d, stations, {"lat": 12.3456, "lon": -98.7654},
                         fetch=lambda q: (sent.append(q), self.fetch(q))[1], now=1797554000)
        finally:
            shutil.rmtree(d)
        self.assertEqual(len(sent), 2)
        self.assertFalse([q for q in sent if "12.3" in q or "98.7" in q])

    def test_station_from_settings(self):
        self.assertEqual(wspr.station_from_settings("--port 8898 --station 37.0,-81.0"), self.HERE)
        self.assertEqual(wspr.station_from_settings("--station=37.0,-81.0,300"), self.HERE)
        self.assertIsNone(wspr.station_from_settings("--port 8898"))
        self.assertIsNone(wspr.station_from_settings("--station 99,0"))

    def test_fetch_table_and_rollup(self):
        d = tempfile.mkdtemp()
        try:
            archive, db = os.path.join(d, "archive"), os.path.join(d, "o.db")
            stations = list(systable.parse(None)["stations"].values())
            self.assertTrue(wspr.refresh(archive, stations, self.HERE, fetch=self.fetch, now=1797554000))
            self.assertFalse(wspr.refresh(archive, stations, self.HERE, fetch=self.fetch, now=1797554300))
            t = wspr.table(archive, stations, self.HERE, 8)
            self.assertEqual(t["current"], 10)
            rows = {r["name"]: r for r in t["rows"]}
            # Riverhead: 40 + 8 paths on 30 m from squares near here (SNR weighted), 3 on 20 m; Europe's are not ours
            self.assertEqual(rows["Riverhead"]["cells"]["10"], [48, -18.3])
            self.assertEqual(rows["Riverhead"]["cells"]["14"], [3, -22.0])
            self.assertEqual(rows["Riverhead"]["cells"]["7"], [0, None])
            self.assertEqual(rows["Riverhead"]["nearby"], 351)
            self.assertEqual(rows["Molokai"]["cells"]["18"], [2, -24.0])
            self.assertIsNone(rows["Riverhead"]["cells"]["5"] if 5 not in {systable.band_of(f)
                              for f in systable.parse(None)["stations"][4]["freqs"]} else None)
            self.assertTrue(wspr.table(archive, stations, None)["no_station"])
            rollup.rollup(archive, db)
            con = sqlite3.connect(db)
            self.assertEqual(con.execute("SELECT band, paths FROM wspr_band ORDER BY band").fetchall(),
                             [(7, 30000), (10, 9000), (14, 7000)])
            self.assertEqual(con.execute("SELECT gs, band, paths, snr FROM wspr_gs ORDER BY gs, band").fetchall(),
                             [(2, 18, 2, -24.0), (4, 10, 48, -18.3), (4, 14, 3, -22.0)])
            con.close()
            with open(os.path.join(archive, "receiver.json"), "w") as f:
                json.dump({"band": 13, "written": int(time.time())}, f)
            ov = api.overview(db, archive, systable.parse(None), 24, self.HERE)
            self.assertEqual(ov["wspr"]["current"], 14)
            self.assertEqual(ov["wspr"]["rows"][0]["name"], "Riverhead")
        finally:
            shutil.rmtree(d)

    def test_offline_keeps_the_last_answer(self):
        d = tempfile.mkdtemp()
        old = os.environ.get("HFDL_WSPR")
        try:
            import contextlib
            import io

            def down(q):
                raise OSError("network is unreachable")
            stations = list(systable.parse(None)["stations"].values())
            self.assertTrue(wspr.refresh(d, stations, self.HERE, fetch=self.fetch, now=1797554000))
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertFalse(wspr.refresh(d, stations, self.HERE, fetch=down, now=1797555000))
            t = wspr.table(d, stations, self.HERE)
            self.assertEqual({r["name"]: r for r in t["rows"]}["Riverhead"]["cells"]["10"][0], 48)
            self.assertIn("unreachable", t["error"])
            os.environ["HFDL_WSPR"] = "off"
            self.assertFalse(wspr.refresh(d, stations, self.HERE, fetch=self.fetch, now=1797560000))
        finally:
            if old is None:
                os.environ.pop("HFDL_WSPR", None)
            else:
                os.environ["HFDL_WSPR"] = old
            shutil.rmtree(d)


class TextPosition(unittest.TestCase):
    def test_forms(self):
        self.assertEqual(rollup.text_position("/POS N21306W091291/ALT", "80"), (21.51, -91.485))
        self.assertEqual(rollup.text_position("POS N4712.0W12230.0", "H1"), (47.2, -122.5))
        self.assertEqual(rollup.text_position("POS N47.25W122.50", "H1"), (47.25, -122.5))
        self.assertEqual(rollup.text_position("POS 4730N12215W", "H1"), (47.5, -122.25))
        self.assertIsNone(rollup.text_position("WX N21306W091291", "C1"))
        self.assertIsNone(rollup.text_position("POS N21996W091291", "H1"))



class BaseStationFeed(unittest.TestCase):
    """--basestation: positions from the sample as SBS MSG,3 lines, over TCP both ways."""

    def lines(self, tracker):
        bs = basestation.BaseStation([])
        out = []
        with open(os.path.join(HERE, "data", "sample.jsonl"), encoding="utf-8") as f:
            for l in f:
                h = json.loads(l).get("hfdl")
                for x in tracker.positions(h) if h else []:
                    out.append(bs.line(*x, bs._derive(x[0], x[2], x[3], x[5])))
        return out

    def test_positions_need_an_address(self):
        out = self.lines(basestation.Tracker())
        self.assertTrue(out)
        for l in out:
            f = l.rstrip("\r\n").split(",")
            self.assertEqual(len(f), 22)
            self.assertEqual(f[:2], ["MSG", "3"])
            self.assertRegex(f[4], r"^[0-9A-F]{6}$")
            self.assertTrue(-90 <= float(f[14]) <= 90 and -180 <= float(f[15]) <= 180)
            if f[12]:
                self.assertTrue(0.5 < float(f[12]) < 700)
            self.assertTrue(l.endswith("\r\n"))

    def test_pairings_kept_across_restarts(self):
        d = tempfile.mkdtemp()
        try:
            path = os.path.join(d, "ac-ids.json")
            first = basestation.Tracker(path)
            n = len(self.lines(first))
            self.assertTrue(first.ac_ids and os.path.exists(path))
            again = basestation.Tracker(path)
            self.assertEqual(again.ac_ids, first.ac_ids)
            self.assertGreaterEqual(len(self.lines(again)), n)
        finally:
            shutil.rmtree(d)

    def test_destinations(self):
        self.assertEqual(basestation.parse_dest("30003"), (None, 30003))
        self.assertEqual(basestation.parse_dest("feed.example.net:22033"), ("feed.example.net", 22033))
        for bad in ("host:0", "host:x", "70000"):
            with self.assertRaises(ValueError):
                basestation.parse_dest(bad)

    def test_server_and_client_over_tcp(self):
        import socket
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        push_port = sock.getsockname()[1]
        free = socket.socket()
        free.bind(("", 0))
        serve_port = free.getsockname()[1]
        free.close()
        bs = basestation.BaseStation([str(serve_port), "127.0.0.1:%d" % push_port])
        pushed, _ = sock.accept()
        tool = socket.create_connection(("127.0.0.1", serve_port))
        for _ in range(50):
            if bs.clients:
                break
            time.sleep(0.05)
        bs.send_positions([("A1B2C3", "TST123", 47.5, -122.25, 35000, 1797128000)])
        want = b"MSG,3,1,1,A1B2C3,1,2026/12/13,02:13:20.000,2026/12/13,02:13:20.000,TST123,35000,,,47.500000,-122.250000,,,,,,0\r\n"
        for c in (pushed, tool):
            c.settimeout(5)
            self.assertEqual(c.recv(200), want)
            c.close()
        sock.close()
        for s in bs.servers:
            s.close()


if __name__ == "__main__":
    unittest.main()
