#!/usr/bin/env bash
# Copyright (c) 2026 Mike Brown
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Install hfdl-observatory as systemd user services, run from this checkout.
#
#   ./install.sh              check, test, install and start the three services
#   ./install.sh --uninstall  stop and remove the services (archive, database and settings stay)
#   ./install.sh --dry-run    say what it would do, change nothing
#
# Builds the clean-room C11 decoder (decoder/hfdl-rx, needs gcc, fftw3f,
# libacars-2, libairspyhf), runs the test suite, and installs the services.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNITS="$HOME/.config/systemd/user"
ENVF="$HOME/.config/hfdl-observatory.env"
DRY=0
B=$'\e[1m' G=$'\e[32m' Y=$'\e[33m' R=$'\e[31m' Z=$'\e[0m'
[ -t 1 ] || { B= G= Y= R= Z=; }
info() { printf '\n%s==>%s %s\n' "$B" "$Z" "$*"; }
ok()   { printf '  %sok%s   %s\n' "$G" "$Z" "$*"; }
warn() { printf '  %swarn%s %s\n' "$Y" "$Z" "$*"; }
die()  { printf '  %serror%s %s\n' "$R" "$Z" "$*" >&2; exit 1; }
run()  { if [ "$DRY" = 1 ]; then printf '  would: %s\n' "$*"; else "$@"; fi; }
SERVICES=(hfdl-receiver.service hfdl-rollup.timer hfdl-observatory.service)

case "${1:-}" in
  --dry-run) DRY=1 ;;
  --uninstall)
    info "Removing the services"
    for s in "${SERVICES[@]}" hfdl-rollup.service; do
      systemctl --user disable --now "$s" 2>/dev/null || true
      rm -f "$UNITS/$s"
    done
    systemctl --user daemon-reload
    ok "removed; $DIR/archive, the database and $ENVF are kept"
    exit 0 ;;
  "") ;;
  *) sed -n '5,9p' "$0"; exit 2 ;;
esac

info "Checking prerequisites"
command -v python3 >/dev/null || die "python3 is needed"
ok "python3 $(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
command -v gcc >/dev/null || die "gcc is needed (sudo apt install gcc make pkg-config)"
command -v make >/dev/null || die "make is needed (sudo apt install gcc make pkg-config)"
pkg-config --exists fftw3f 2>/dev/null || die "fftw3f dev headers missing (sudo apt install libfftw3-dev)"
pkg-config --exists libacars-2 2>/dev/null || [ -f /usr/local/include/libacars-2/libacars/acars.h ] || \
  die "libacars-2 dev headers missing (install libacars-2 first)"
if ! pkg-config --exists libairspyhf 2>/dev/null && ! pkg-config --exists SoapySDR 2>/dev/null; then
  die "need libairspyhf-dev (Airspy HF+) or libsoapysdr-dev (SDRplay RSP1A/RSP1): sudo apt install libsoapysdr-dev soapysdr-tools"
fi

info "Building clean-room decoder (decoder/hfdl-rx)"
if [ "$DRY" = 1 ]; then
  printf '  would: make -C %s/decoder\n' "$DIR"
else
  make -C "$DIR/decoder" >/dev/null || die "failed to build decoder/hfdl-rx (check gcc, fftw3f, libacars-2, libsoapysdr-dev / libairspyhf-dev)"
  ok "built: $DIR/decoder/hfdl-rx ($("$DIR/decoder/hfdl-rx" --version))"
fi

info "Checking hardware"
DEC=$(python3 -c "import sys; sys.path.insert(0, '$DIR'); import hfdl_receiver as r; print(r.find_decoder('')[0] or '')")
if [ -n "$DEC" ]; then ok "decoder: $DEC"; else warn "decoder not found: run make -C decoder"; fi
USB=$(command -v lsusb >/dev/null && lsusb || true)
SOAPY_DEVS=""
if [ -n "$DEC" ] && "$DEC" --version 2>/dev/null | grep -q soapysdr; then
  SOAPY_DEVS=$(timeout 30 "$DEC" --list-devices 2>/dev/null | grep 'driver=' | grep -v '^driver=audio\|,driver=audio' || true)
fi
if grep -qi '03eb:800c' <<<"$USB"; then
  ok "Airspy HF+ on USB (native backend)"
fi
if [ -n "$SOAPY_DEVS" ]; then
  while IFS= read -r d; do ok "SoapySDR device: $d"; done <<<"$SOAPY_DEVS"
fi
# An SDRplay RSP (USB 1df7:30xx; 1df7:2500 is an RSP1 or a clone) needs the SDRplay API and SoapySDRPlay3
if grep -qiE '1df7:30[0-9a-f]{2}' <<<"$USB" && ! grep -q 'driver=sdrplay' <<<"$SOAPY_DEVS"; then
  warn "an SDRplay radio is on USB, but SoapySDR has no driver=sdrplay device:"
  if [ ! -d /opt/sdrplay_api ]; then
    warn "  the SDRplay API v3 is not installed (/opt/sdrplay_api missing): download it from https://www.sdrplay.com/api/"
  elif ! systemctl is-active --quiet sdrplay 2>/dev/null && ! pgrep -f sdrplay_apiService >/dev/null; then
    warn "  the SDRplay API service is not running: sudo systemctl enable --now sdrplay"
  fi
  if ! command -v SoapySDRUtil >/dev/null; then
    warn "  SoapySDRUtil is missing (sudo apt install soapysdr-tools), so the SoapySDRPlay3 module was not checked"
  elif ! SoapySDRUtil --info 2>/dev/null | grep -qi 'sdrplay'; then
    warn "  the SoapySDRPlay3 module is not installed (build it from https://github.com/pothosware/SoapySDRPlay3)"
  fi
  warn "  see docs/SDRPLAY-SETUP.md; until then the receiver keeps retrying the SDRplay radio and uses no other"
fi
if grep -q 'driver=miri' <<<"$SOAPY_DEVS" && ! grep -qiE '1df7:30[0-9a-f]{2}' <<<"$USB" && ! grep -q 'driver=sdrplay' <<<"$SOAPY_DEVS"; then
  warn "a Mirics radio is seen only through SoapyMiri: MSi2500 clones receive no HF this way; a genuine RSP1"
  warn "works through the SDRplay API v3 + SoapySDRPlay3 (driver=sdrplay), see docs/SDRPLAY-SETUP.md"
fi
if [ -n "$DEC" ]; then
  while IFS= read -r line; do
    case "$line" in
      "  note: "*) warn "${line#  note: }" ;;
      *) ok "the receiver will use: $line" ;;
    esac
  done < <(cd "$DIR" && timeout 40 python3 hfdl_receiver.py --which-sdr 2>/dev/null)
  ok "change it with --soapysdr ARGS (and --serial N) in HFDL_ARGS; details: $DEC --probe driver=... (stop hfdl-receiver first)"
fi

info "Testing"
python3 -m unittest discover -s "$DIR/tests" 2>&1 | tail -1 | grep -q '^OK' || die "the tests fail: python3 -m unittest discover -s tests"
ok "tests pass"

info "Installing the services (systemd --user)"
run mkdir -p "$UNITS" "$DIR/archive"
for s in hfdl-receiver.service hfdl-rollup.service hfdl-rollup.timer hfdl-observatory.service; do
  if [ "$DRY" = 1 ]; then printf '  would: write %s\n' "$UNITS/$s"
  else sed "s#@DIR@#$DIR#g" "$DIR/systemd/$s" > "$UNITS/$s"; fi
done
if [ ! -e "$ENVF" ]; then run cp "$DIR/systemd/hfdl-observatory.env.example" "$ENVF"; ok "settings: $ENVF (optional — auto-detects SDR out of the box)"
else ok "settings kept: $ENVF"; fi
run systemctl --user daemon-reload
run systemctl --user enable --now "${SERVICES[@]}"
run systemctl --user restart hfdl-receiver.service hfdl-observatory.service
if ! loginctl show-user "$USER" 2>/dev/null | grep -q 'Linger=yes'; then
  warn "user services stop when you log out; to keep them running: sudo loginctl enable-linger $USER"
fi
ok "dashboard: http://$(hostname -I 2>/dev/null | awk '{print $1}'):8897/"
ok "logs: journalctl --user -u hfdl-receiver -f"
