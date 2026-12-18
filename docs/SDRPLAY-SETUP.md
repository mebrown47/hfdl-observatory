# Running hfdl-observatory on an SDRplay radio (RSP1A and family)

The Airspy HF+ has its own built-in driver. Every other radio, SDRplay included,
goes through SoapySDR. For an SDRplay radio that means three layers, all of which
must be present:

1. **SDRplay API v3**: SDRplay's own driver, a background service (`sdrplay_apiService`).
2. **SoapySDRPlay3**: the SoapySDR module that talks to that service (`driver=sdrplay`).
3. **hfdl-rx**: this project's decoder, built with SoapySDR support.

Only one program at a time can use a radio. Close SDRuno, SDR++, CubicSDR, GQRX,
dumphfdl services or anything else that might hold it before starting.

## 1. Check what is already installed

DragonOS and some other SDR distributions ship most of this. Check before installing:

```bash
ls /opt/sdrplay_api 2>/dev/null && systemctl status sdrplay --no-pager   # SDRplay API service
SoapySDRUtil --info | grep -i sdrplay                                     # SoapySDRPlay3 module
SoapySDRUtil --find="driver=sdrplay"                                      # is the radio seen?
pkg-config --modversion SoapySDR fftw3f                                   # build headers
pkg-config --modversion libacars-2 || ls /usr/local/include/libacars-2    # libacars
```

If `SoapySDRUtil --find="driver=sdrplay"` lists your radio, skip to step 3.

## 2. Install what is missing

Build tools and libraries (Debian/Ubuntu/DragonOS):

```bash
sudo apt install gcc make pkg-config python3 libfftw3-dev libsoapysdr-dev soapysdr-tools
```

**SDRplay API v3**: download the current Linux API installer from
<https://www.sdrplay.com/api/> and run it (it installs to `/opt/sdrplay_api` and
starts the `sdrplay` service):

```bash
chmod +x SDRplay_RSP_API-Linux-3.*.run
sudo ./SDRplay_RSP_API-Linux-3.*.run
```

**SoapySDRPlay3**, if `SoapySDRUtil --info` does not list it (some distributions
package it as `soapysdr-module-sdrplay3`; otherwise build it):

```bash
sudo apt install cmake g++ git
git clone https://github.com/pothosware/SoapySDRPlay3.git
cd SoapySDRPlay3 && mkdir build && cd build && cmake .. && make -j4 && sudo make install && sudo ldconfig
```

**libacars-2**, if missing (it is installed wherever dumphfdl is):

```bash
sudo apt install cmake zlib1g-dev libxml2-dev libjansson-dev
git clone https://github.com/szpajder/libacars.git
cd libacars && mkdir build && cd build && cmake .. && make -j4 && sudo make install && sudo ldconfig
```

Unplug and replug the radio after installing the API, then check again with
`SoapySDRUtil --find="driver=sdrplay"`.

## 3. Build the decoder and look at the radio

From the unpacked hfdl-observatory folder:

```bash
make -C decoder
decoder/hfdl-rx --version              # must mention "soapysdr"
decoder/hfdl-rx --list-devices         # expect a line with driver=sdrplay
decoder/hfdl-rx --probe driver=sdrplay # gains, rates, antennas, settings
python3 hfdl_receiver.py --which-sdr   # the radio the receiver will use, and why
```

The receiver only picks radios that can tune HF by themselves. An Airspy R2/Mini,
bladeRF, Pluto and the like are listed but passed over, and while an SDRplay radio is
plugged in it keeps to that one, even before the SDRplay API can see it.

`--version` without `soapysdr` means `libsoapysdr-dev` was missing when it was
built: install it and run `make -C decoder clean all`.

## 4. Settings

The settings file is `~/.config/hfdl-observatory.env`. The first `./install.sh`
asks for the radio, its antenna input, the bands, a station ID and the position, and
writes it; `./install.sh --reconfigure` asks again, with the current answers as the
defaults. Otherwise it never overwrites an existing one. The two lines that matter:

```bash
HFDL_ARGS=--band auto --station-id YOUR-ID
OBSERVATORY_ARGS=--station LAT,LON        # decimal degrees, west and south negative
```

An RSPdx (inputs A, B, C) or RSP2 (A, B, Hi-Z) uses input A unless told otherwise:
put the HF antenna's input in `HFDL_ARGS`, for example `--antenna B`. The short
name is enough; `hfdl-rx --probe driver=sdrplay` lists the radio's own names.

Otherwise nothing radio-specific is needed: the receiver finds the SDRplay radio itself and
uses IF AGC, the top LNA state (`RFGR=0`) and the FM and DAB notch filters. If
strong broadcast stations overload it (many decoded frames failing, a high noise
floor on every channel), reduce the LNA gain by adding for example
`--gain-elements RFGR=3` to `HFDL_ARGS` (higher RFGR means less gain).

## 5. Install and run

```bash
./install.sh                     # builds, tests, installs and starts the services
sudo loginctl enable-linger $USER   # keep running after logout (optional)
```

- Dashboard: `http://localhost:8897/` (or the machine's address, port 8897)
- Receiver log: `journalctl --user -u hfdl-receiver -f`
- Restart after a settings change: `systemctl --user restart hfdl-receiver`
- Stop: `systemctl --user stop hfdl-receiver`; remove: `./install.sh --uninstall`

The first lines of the receiver log should name the radio, something like
`auto-detected SDR: SDRplay Dev0 RSP1A ... (driver=sdrplay @ 2000000 Hz)`.
In auto mode the receiver tries bands in turn and learns which work at each hour,
so the first hours visit quiet bands too.

## Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| `--list-devices` shows no `driver=sdrplay` | SDRplay API not installed or its service not running (`sudo systemctl restart sdrplay`), SoapySDRPlay3 missing, or another program holds the radio. A `driver=miri` line for the RSP1A only means SoapyMiri recognises it; it cannot drive it on HF |
| The API service gets stuck while another program uses a second RSP | the receiver retunes its RSP between bands without closing it (`--retune`, on by default for SoapySDR radios); if it still happens, note the time and look in the receiver's log for `did not stop within` or `retune:` lines just before |
| Log repeats `soapysdr sent no samples for 10 s` | the API service hung or the radio dropped off USB: `sudo systemctl restart sdrplay`, check the cable and power |
| Receiver picks an HF+ or another radio | name it: `--soapysdr driver=sdrplay` (and `--serial N` with several) in `HFDL_ARGS`; the SDRplay defaults still apply |
| `--probe` says it gave up after 30 s | that SoapySDR module stopped answering; what it printed before is still valid |
