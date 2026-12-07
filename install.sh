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
# It does not build dumphfdl. dumphfdl needs liquid-dsp, libconfig++, fftw3f
# and libacars; see README.md. It finds dumphfdl on PATH or in
# ~/hfdl-tools/bin, or wherever --dumphfdl in HFDL_ARGS says.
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

info "Checking"
command -v python3 >/dev/null || die "python3 is needed"
ok "python3 $(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
DUMP=$(python3 -c "import sys; sys.path.insert(0, '$DIR'); import hfdl_receiver as r; print(r.find_dumphfdl('')[0] or '')")
if [ -n "$DUMP" ]; then ok "dumphfdl: $DUMP"; else warn "dumphfdl not found: install it, or put --dumphfdl PATH in HFDL_ARGS ($ENVF)"; fi
if command -v airspyhf_rx >/dev/null; then ok "airspyhf_rx: $(command -v airspyhf_rx)"
else warn "airspyhf_rx not found (the Airspy HF+ tools); another radio needs --source-cmd in HFDL_ARGS"; fi
if command -v lsusb >/dev/null && lsusb | grep -qi '03eb:800c'; then ok "an Airspy HF+ is plugged in"
else warn "no Airspy HF+ on USB right now"; fi

info "Testing"
python3 -m unittest discover -s "$DIR/tests" 2>&1 | tail -1 | grep -q '^OK' || die "the tests fail: python3 -m unittest discover -s tests"
ok "tests pass"

info "Installing the services (systemd --user)"
run mkdir -p "$UNITS" "$DIR/archive"
for s in hfdl-receiver.service hfdl-rollup.service hfdl-rollup.timer hfdl-observatory.service; do
  if [ "$DRY" = 1 ]; then printf '  would: write %s\n' "$UNITS/$s"
  else sed "s#@DIR@#$DIR#g" "$DIR/systemd/$s" > "$UNITS/$s"; fi
done
if [ ! -e "$ENVF" ]; then run cp "$DIR/systemd/hfdl-observatory.env.example" "$ENVF"; ok "settings: $ENVF (edit, then restart)"
else ok "settings kept: $ENVF"; fi
run systemctl --user daemon-reload
run systemctl --user enable --now "${SERVICES[@]}"
if ! loginctl show-user "$USER" 2>/dev/null | grep -q 'Linger=yes'; then
  warn "user services stop when you log out; to keep them running: sudo loginctl enable-linger $USER"
fi
ok "dashboard: http://$(hostname -I 2>/dev/null | awk '{print $1}'):8897/"
ok "logs: journalctl --user -u hfdl-receiver -f"
