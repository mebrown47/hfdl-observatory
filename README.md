# hfdl-observatory

An HFDL receiver with its own dashboard, in the family of vdl2-observatory,
inmarsat-observatory and iridium-observatory. HFDL (ARINC 635) is the aircraft
HF data link: 16 ground stations worldwide, 2.9 to 22 MHz, carrying ACARS,
position reports and logons, mostly from aircraft over oceans and remote land.

Two parts, joined by an archive of JSON lines:

```
Airspy HF+ / SDRplay RSP1A ─ decoder/hfdl-rx (C11, libairspyhf/SoapySDR + libacars-2) ─ hfdl_receiver.py ─┬─ archive/hfdl-YYYYMMDD.jsonl ─ rollup.py ─ observatory.db ─ server.py :8897
                                                                                                           ├─ UDP: JSON to acarshub, aggregators
                                                                                                           ├─ TCP: BaseStation (SBS) positions to tar1090, VRS, aggregators
                                                                                                           └─ archive/receiver.json (live state + per-channel S-meter)
```

**Clean-room C11 decoder (`decoder/hfdl-rx`, MIT).** Built from scratch against
ICAO Annex 10 Vol. III Ch. 11 and ARINC 635 with no `dumphfdl` code:
- Overlap-save FFT wideband channelizer (`fftw3f`) to 7.2 kHz (4× 1800 baud) with
  Root-Raised-Cosine (α=0.31) matched filtering and per-channel noise-floor/RSSI tracking.
- Doppler-grid (±12.5 Hz) M1×2 preamble sync and M2 cyclic-shift mode classification.
- Two-pass **bidirectional T/2 RLS-DFE equalizer** (plus probe-interpolated coherent
  fallback for low-SNR flat fading), fade-weighted soft-decision K=7 Viterbi, and
  clean-room SPDU/MPDU/LPDU/HFNPDU parsers linking MIT-licensed `libacars-2`.
- Direct `libairspyhf` (Airspy HF+) and `SoapySDR` (SDRplay RSP1A/RSP1B/RSPdx/RSPduo
  via the SDRplay API and `SoapySDRPlay3`, other SoapySDR radios generically) streaming,
  auto-detected at startup, plus `--iq-file` / stdin (`CF32`, `CS16`, `CU8`) support.

## Quick start

With `gcc`, `fftw3f`, `libacars-2`, and either `libairspyhf` (Airspy HF+) or `libsoapysdr-dev` (SDRplay RSP1A/RSP1) installed and your SDR plugged in:

```bash
./install.sh               # builds decoder/hfdl-rx, runs tests, asks a few questions, installs systemd user services
./install.sh --reconfigure # ask again: radio, antenna input, bands, station ID, position, UDP and BaseStation feeds
./install.sh --update      # git pull, rebuild, test, reinstall, restart (settings kept)
```

| Service | What it is |
| --- | --- |
| `hfdl-receiver` | the receiver: auto-detected SDR → `hfdl-rx` → archive, with band choice |
| `hfdl-rollup.timer` | folds the archive into the database every minute |
| `hfdl-observatory` | the dashboard on port 8897 |

Settings are in `~/.config/hfdl-observatory.env` (`HFDL_ARGS`, `OBSERVATORY_ARGS`);
the questions write them, `--reconfigure` offers the current ones as defaults and keeps
options it does not ask about. After an edit by hand, `systemctl --user restart hfdl-receiver` (or `hfdl-observatory`).
Logs: `journalctl --user -u hfdl-receiver -f`. `./install.sh --uninstall` removes
the services and keeps the archive, database and settings.

The dashboard has no login, and includes a live Auto/Manual band selector for the
receiver. Put it behind a proxy with a login before opening port 8897 to the internet.

Port 8897: the other observatories use 8888 to 8896 (iridium 8890, VDL2 8891).

## Choosing the radio

The Airspy HF+ uses its own native backend. Every other radio goes through SoapySDR:
at startup the receiver asks SoapySDR which devices exist and takes, in order, an
SDRplay radio on the SDRplay API (`driver=sdrplay`), then any other SoapySDR radio,
then SoapyMiri. Sound cards, network devices and radios that cannot tune HF by
themselves (Airspy R2/Mini, bladeRF, Pluto, ...) are never picked automatically, and
while an SDRplay radio is plugged in the receiver keeps to it.
`python3 hfdl_receiver.py --which-sdr` says which radio it will use and why. If an HF+ is
plugged in, it wins unless `--serial` names a SoapySDR radio.

```bash
decoder/hfdl-rx --list-devices          # what SoapySDR sees: one line of device args each
decoder/hfdl-rx --probe driver=sdrplay  # gains, rates, antennas, settings (stop hfdl-receiver first)
python3 hfdl_receiver.py --serial 2203012345 ...       # one radio among several, by serial
python3 hfdl_receiver.py --soapysdr driver=rtlsdr ...  # or name the device args yourself
```

An SDRplay radio needs SDRplay's API v3 service (from sdrplay.com) and the
`SoapySDRPlay3` module: see [docs/SDRPLAY-SETUP.md](docs/SDRPLAY-SETUP.md). If the radio stops sending samples for 10 s (service hung,
radio gone from USB), `hfdl-rx` exits and the receiver restarts it. MSi2500
"RSP1" clones (USB `1df7:2500`) are seen through SoapyMiri, but in tests here
received no HF at all.

## By hand

```bash
python3 hfdl_receiver.py --list-bands                 # the band plan from the system table
python3 hfdl_receiver.py --band auto                  # choose bands by experience (below)
python3 hfdl_receiver.py --band 13 --udp 127.0.0.1:5556 --station-id XX-HFDL
python3 hfdl_receiver.py --band auto --basestation feed.example.net:22033   # push SBS positions
python3 hfdl_receiver.py --band auto --basestation                        # serve SBS on port 30003
python3 hfdl_receiver.py --iq-file cap.cs16 --format ci16 --rate 192000 --centre 8901

python3 observatory/rollup.py -v                      # archive/ -> observatory/observatory.db
python3 observatory/server.py --station 29.94,-89.96  # http://HOST:8897/
```

A capture made with dumphfdl alone (`--output decoded:json:file:path=X.jsonl`)
can be copied into `archive/`; the rollup reads every `*.jsonl` there. Captures
made with `--output-mpdus` work too: a good MPDU is only a header for the LPDUs
that follow, so it is skipped, and a failed one counts as a CRC failure.

## The receiver

**Band plan.** The channels are not a fixed list: for each band they are every
system-table frequency inside a 768 kS/s window, and the centre is chosen to
keep each signal (USB, 1.44 kHz above the assigned frequency) clear of the
centre bin (LO leakage) and of the HF+'s internal spur 4.0 to 5.5 kHz above centre
(measured in hfdl-tools). All 105 frequencies in system table v52 fall in one of 12
bands. hfdl-tools' hand-picked centres put 13312 (Molokai, Bahrain, Guam) and
10060 on the spur and 5583, 5589 and 6619 on the centre bin; the derived plan
keeps them all.

**Choosing a band** (`--band auto`). HFDL ground stations squitter every 32 s,
so a band that is open gives frames within minutes whatever the traffic. The
receiver keeps PDUs per minute by band and UTC hour of day in
`archive/band-history.json`. After each dwell (`--dwell`, default 15 minutes),
it moves to the band with the best average for the current hour; if that is
the band it is on, dumphfdl keeps running into the next dwell. An hour with
no score yet borrows the average of the nearest scored hours (up to 3 hours
away), so a band that has been poor all evening is not toured again each new
hour; a band with no score within 3 hours goes first. Any band not dwelt on
for 3 hours gets one dwell, so a band that opens, such as 8 or 10 MHz after
dawn, is found. `--bands` limits the choice; at a site
with local noise below 11 MHz, `--bands 21,17,13,11` stops it spending time
there.

**Changing band without closing the radio** (`--retune`). For SoapySDR radios
(SDRplay RSPs and the like) the receiver keeps one `hfdl-rx` running and moves
it to the next band with a `tune` line on its standard input
(`--control-stdin`): the radio is retuned between sample blocks and the
channels are rebuilt, in well under a second, and the SDRplay API service
never sees the RSP released and selected again. Opening and closing an RSP at
every band change, and killing a decoder while the service was releasing it,
could leave the service stuck for every program using it. If a retune fails or
is not answered within 15 s, the receiver starts a new decoder as before.
`--retune on` does the same for the Airspy HF+, which has always been fine
with a new decoder per band; `--retune off` goes back to that for any radio.

**What it writes.** dumphfdl's JSON, unchanged, one PDU per line. The
receiver adds its own `{"receiver": ...}` lines when it starts and stops a
band and every minute: which channels it was listening to, and when. That is
how the dashboard tells "the station wasn't heard" from "we weren't
listening".

**BaseStation output** (`--basestation`, repeatable). Aircraft positions as
SBS `MSG,3` lines, as vdl2-observatory sends them and as dumphfdl's
`--output decoded:basestation:tcp:...` does:
- `--basestation` or `--basestation PORT`: a server (default port 30003) that
  tar1090, Virtual Radar Server and the like connect to;
- `--basestation HOST:PORT`: pushed to that host as a TCP client, reconnecting
  by itself every 10 s while it is unreachable.

Positions come from the same places the dashboard's map takes them: the
aircraft's HFNPDU position reports (performance and frequency data), ADS-C
basic reports (the only ones with altitude) and coordinates in ACARS position
reports. SBS names an aircraft by its ICAO address, which HFDL carries only in
logons: each PDU names the aircraft by an id its ground station assigned. So a
position goes out once the receiver has heard that aircraft's logon, which it
remembers for 6 hours in `archive/ac-ids.json`, across restarts and band
changes. At the author's station, over a week, 389 of 845 position reports had a
known address and went out. The callsign is the aircraft's latest flight id; ground
speed and track are worked out between two of its positions at least 10 s apart.

**Other radios.** `--source-cmd` takes any command that writes IQ to stdout,
with `{freq_mhz}`, `{freq_khz}`, `{freq_hz}` and `{rate}` filled in; give
`--rate` and `--format` to match. dumphfdl takes any rate and resamples.

## The dashboard

Python 3 standard library only, no external assets, so it runs on a headless
receiver with no internet (only space weather and the WSPR table need it, below). The map is Natural Earth's (from vdl2-observatory's
`data/outlines.json`), drawn equirectangular. When the frame crosses the date
line (the Pacific stations), the map is drawn across it.

- **Overview** (`/`): totals; the receiver's band, channels and the squitters
  heard on it; PDUs per hour by band; a world map of the ground stations
  (heard here, on the air, or neither) with great-circle paths from the
  receiver to each station heard and from each aircraft position to its
  station; per-station and per-channel tables (CRC failures, SNR percentiles,
  bit rates, hours listened); a live feed read straight from the archive;
  space weather, and which bands are open toward each ground station (WSPR),
  both below.
- **Propagation** (`/propagation`): for each ground-station frequency, the
  share of listened hours in which it was heard, by UTC hour of day, over 1 to 90
  days. Below that, the aircraft's view: an aircraft logging on reports which
  station frequencies it listens to and which it hears, from its own
  position, so the map shows where each frequency was heard over the whole
  network, not only at this receiver.
- **Network** (`/network`): every squitter lists the frequencies in use at its
  own station and several others, so one receiver sees the network's state.
  It shows assigned frequencies (system table) against those on the air, and a
  timeline of changes.
- **Flights** (`/flights`): aircraft heard, with the positions they reported
  (performance data, logons, ADS-C, ACARS position reports), tracks and
  logon/logoff events.
- **Messages** (`/messages`): ACARS search by aircraft, text, label, direction,
  station and time, with media advisories and decoded applications summarized,
  and CSV download.

**Aircraft identity.** On HFDL an aircraft has a small id per ground station.
A logon confirm pairs that id with the ICAO address, and the rollup keeps the
pairing for 6 hours, so later traffic under the id is attributed to the
aircraft.

**Space weather.** A line under the totals gives NOAA SWPC's planetary K index,
the storm scales (G geomagnetic, R radio blackout, S radiation), the GOES X-ray
flare level and the proton flux; a strip under the PDUs-per-hour chart gives Kp
for each 3 hours, with a mark where a flare reached M class. They explain most
quiet evenings: storms lower the highest usable frequency, flares black out the
sunlit side from the lowest frequencies up, proton events close polar paths
(Barrow). `observatory/spacewx.py` fetches NOAA's public files every 5 minutes
from the rollup's run, keeps the newest in `archive/spacewx.json` and each
reading in `archive/spacewx-YYYYMMDD.jsonl` (in the database as `spacewx` and
`kp3h`); the first reading fills in NOAA's last 7 days of Kp. Nothing about the
station is sent. Without the internet the line is left out; `HFDL_SPACEWX=off`
in the settings turns it off.

**Bands open toward each ground station (WSPR).** The receiver hears one band
at a time; WSPR, low-power amateur beacons reported to wspr.live from all over
the world every two minutes, hears all of them. A table under the map gives,
for each ground station and each HF band, the WSPR paths of the last 30
minutes between this receiver's area and the station's: one end within 1000
km of the receiver, the other within 1000 km of the station, 1000 km long or
more. Each HFDL band is paired with the nearest amateur band: 80 m (HFDL 2, 3
MHz), 60 m (4, 5), 40 m (6), 30 m (8, 10, 11), 20 m (13, 15), 17 m (17), 15 m
(21). Ten paths or more is "open", fewer "weak". WSPR stations are thick in
North America and Europe and rare near some ground stations (Agana, Santa
Cruz, Krasnoyarsk); those rows are faded, since an empty cell there says
nothing. It needs `--station`.

`observatory/wspr.py` asks wspr.live every 10 minutes, from the rollup's run,
for the paths near every ground station, counted by band and by the far end's
5-degree square (about 40 kB); the only coordinates in the query are the
ground stations' own, and the squares near this receiver are picked out
locally, so nothing about the station is sent. The newest answer is kept in
`archive/wspr.json`; each fetch's paths per band, worldwide and (with
`--station` in `OBSERVATORY_ARGS`) toward each ground station, go to
`archive/wspr-YYYYMMDD.jsonl` and the database (`wspr_band`, `wspr_gs`), to be
set against what the receiver decoded. `HFDL_WSPR=off` in the settings turns
it off.

**The receiver's position** (`--station LAT,LON`) draws its paths and the
distances to stations. With none given, the dashboard asks iridium-observatory
on the same machine (port 8890) for its position, as vdl2-observatory does.

## Tests

```bash
python3 -m unittest discover -s tests
```

They cover the band plan, band choice, the rollup and every page's data. They run
on `tests/data/sample.jsonl`: three real captures from hfdl-tools, including
the Volaris 5504 position report whose route and position cross-check.

## Files

| | |
| --- | --- |
| `decoder/` | clean-room C11 HFDL decoder (`hfdl-rx`, MIT) |
| `hfdl_receiver.py` | the receiver & auto-band controller |
| `observatory/systable.py` | the system table and band plan |
| `observatory/rollup.py` | archive → database |
| `observatory/api.py` | each page's data |
| `observatory/ui.py`, `views.py` | the pages (with solar grayline, S-meter, band heatmap) |
| `observatory/server.py` | the HTTP server |
| `data/systable.json` | clean-room JSON system table, v52 |
| `data/outlines.json` | Natural Earth map outlines |
| `systemd/`, `install.sh` | services |

See NOTICE for third-party material.
