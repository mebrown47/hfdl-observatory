#!/usr/bin/env bash
# Copyright (c) 2026 Mike Brown
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Install hfdl-observatory as systemd user services, run from this checkout.
#
#   ./install.sh                first install asks a few questions; later runs keep the settings
#   ./install.sh --update       git pull, then rebuild, test, reinstall and restart
#   ./install.sh --reconfigure  ask the questions again (current answers are the defaults), then reinstall
#   ./install.sh --uninstall    stop and remove the services (archive, database and settings stay)
#   ./install.sh --dry-run      say what it would do, change nothing
#   ./install.sh --yes          ask nothing: keep the settings, or take the defaults
#
# Builds the clean-room C11 decoder (decoder/hfdl-rx, needs gcc, fftw3f,
# libacars-2, libairspyhf), runs the test suite, and installs the services.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNITS="$HOME/.config/systemd/user"
ENVF="$HOME/.config/hfdl-observatory.env"
MODE=install DRY=0 ASSUME_YES=0 PULLED=0
ORIG_ARGS=("$@")
B=$'\e[1m' G=$'\e[32m' Y=$'\e[33m' R=$'\e[31m' Z=$'\e[0m'
[ -t 1 ] || { B= G= Y= R= Z=; }
info() { printf '\n%s==>%s %s\n' "$B" "$Z" "$*"; }
ok()   { printf '  %sok%s   %s\n' "$G" "$Z" "$*"; }
warn() { printf '  %swarn%s %s\n' "$Y" "$Z" "$*"; }
say()  { printf '%s\n' "$*"; }
die()  { printf '  %serror%s %s\n' "$R" "$Z" "$*" >&2; exit 1; }
run()  { if [ "$DRY" = 1 ]; then printf '  would: %s\n' "$*"; else "$@"; fi; }
SERVICES=(hfdl-receiver.service hfdl-rollup.timer hfdl-observatory.service)

for arg in "$@"; do
  case "$arg" in
    --dry-run)     DRY=1 ;;
    --yes|-y)      ASSUME_YES=1 ;;
    --update)      MODE=update ;;
    --reconfigure) MODE=reconfigure ;;
    --uninstall)   MODE=uninstall ;;
    --pulled)      PULLED=1 ;;   # internal: --update re-running the pulled script
    -h|--help)     sed -n '5,12p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *)             sed -n '5,12p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
  esac
done

# A question on the terminal; the default when there is none or --yes was given.
ask() {
  local q="$1" def="$2" ans
  if [ "$ASSUME_YES" -eq 1 ] || ! { : < /dev/tty; } 2>/dev/null; then printf '%s' "$def"; return; fi
  printf '  %s [%s]: ' "$q" "$def" > /dev/tty
  read -r ans < /dev/tty || ans=""
  printf '%s' "${ans:-$def}"
}

if [ "$MODE" = uninstall ]; then
  info "Removing the services"
  for s in "${SERVICES[@]}" hfdl-rollup.service; do
    run systemctl --user disable --now "$s" 2>/dev/null || true
    run rm -f "$UNITS/$s"
  done
  run systemctl --user daemon-reload
  ok "removed; $DIR/archive, the database and $ENVF are kept"
  exit 0
fi

if [ "$MODE" = update ] && [ "$PULLED" -eq 0 ]; then
  info "Updating the checkout"
  command -v git >/dev/null || die "git is needed for --update"
  if [ "$DRY" = 1 ]; then
    printf '  would: git -C %s pull --ff-only\n' "$DIR"
  else
    git -C "$DIR" pull --ff-only || die "git pull failed (local changes or a diverged branch?): fix the checkout and run again"
    ok "now at $(git -C "$DIR" describe --always --dirty --tags 2>/dev/null || echo unknown)"
    exec "$DIR/install.sh" "${ORIG_ARGS[@]}" --pulled
  fi
fi

info "Checking prerequisites"
command -v python3 >/dev/null || die "python3 is needed"
ok "python3 $(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
command -v gcc >/dev/null || die "gcc is needed (sudo apt install gcc make pkg-config)"
command -v make >/dev/null || die "make is needed (sudo apt install gcc make pkg-config)"
pkg-config --exists fftw3f 2>/dev/null || die "fftw3f dev headers missing (sudo apt install libfftw3-dev)"
pkg-config --exists libacars-2 2>/dev/null || [ -f /usr/local/include/libacars-2/libacars/acars.h ] || \
  die "libacars-2 dev headers missing (install libacars-2 first)"
if ! pkg-config --exists libairspyhf 2>/dev/null && ! pkg-config --exists SoapySDR 2>/dev/null; then
  die "need libairspyhf-dev (Airspy HF+) or libsoapysdr-dev (SDRplay and other radios): sudo apt install libsoapysdr-dev soapysdr-tools"
fi

info "Building clean-room decoder (decoder/hfdl-rx)"
if [ "$DRY" = 1 ]; then
  printf '  would: make -C %s/decoder\n' "$DIR"
else
  make -C "$DIR/decoder" >/dev/null || die "failed to build decoder/hfdl-rx (check gcc, fftw3f, libacars-2, libsoapysdr-dev / libairspyhf-dev)"
  ok "built: $DIR/decoder/hfdl-rx ($("$DIR/decoder/hfdl-rx" --version))"
fi

info "Checking hardware"
# A radio the receiver holds is not listed (the SDRplay API hides a busy RSP), so let it go
# for the check; the receiver starts again at the end.
RX_HELD=0
if systemctl --user is-active --quiet hfdl-receiver.service 2>/dev/null; then
  if [ "$DRY" = 1 ]; then
    RX_HELD=1
    warn "hfdl-receiver is running and holds its radio, so the check below may not see that radio"
  else
    systemctl --user stop hfdl-receiver.service
    ok "stopped hfdl-receiver for the check (it starts again at the end)"
  fi
fi
DEC=$(python3 -c "import sys; sys.path.insert(0, '$DIR'); import hfdl_receiver as r; print(r.find_decoder('')[0] or '')")
if [ -n "$DEC" ]; then ok "decoder: $DEC"; else warn "decoder not found: run make -C decoder"; fi
USB=$(command -v lsusb >/dev/null && lsusb || true)
HAS_HFPLUS=0
grep -qi '03eb:800c' <<<"$USB" && HAS_HFPLUS=1
SOAPY_DEVS=""
list_soapy() {
  timeout 30 "$DEC" --list-devices 2>/dev/null | grep 'driver=' | grep -vE '(^|,)driver=(audio|remote)(,|$)' || true
}
if [ -n "$DEC" ] && [[ "$("$DEC" --version 2>/dev/null)" == *soapysdr* ]]; then
  SOAPY_DEVS=$(list_soapy)
  # The SDRplay API service lists an RSP again only a few seconds after its last user lets go.
  for _ in 1 2 3 4 5; do
    grep -qiE '1df7:30[0-9a-f]{2}' <<<"$USB" && ! grep -q 'driver=sdrplay' <<<"$SOAPY_DEVS" && [ "$RX_HELD" = 0 ] || break
    sleep 2; SOAPY_DEVS=$(list_soapy)
  done
fi
[ "$HAS_HFPLUS" = 1 ] && ok "Airspy HF+ on USB (native backend)"
if [ -n "$SOAPY_DEVS" ]; then
  while IFS= read -r d; do ok "SoapySDR device: $d"; done <<<"$SOAPY_DEVS"
fi
# An SDRplay RSP (USB 1df7:30xx; 1df7:2500 is an RSP1 or a clone) needs the SDRplay API and SoapySDRPlay3
if grep -qiE '1df7:30[0-9a-f]{2}' <<<"$USB" && ! grep -q 'driver=sdrplay' <<<"$SOAPY_DEVS" && [ "$RX_HELD" = 1 ]; then
  ok "SDRplay radio on USB (not listed while hfdl-receiver holds it)"
elif grep -qiE '1df7:30[0-9a-f]{2}' <<<"$USB" && ! grep -q 'driver=sdrplay' <<<"$SOAPY_DEVS"; then
  warn "an SDRplay radio is on USB, but SoapySDR has no driver=sdrplay device:"
  if [ ! -d /opt/sdrplay_api ]; then
    warn "  the SDRplay API v3 is not installed (/opt/sdrplay_api missing): download it from https://www.sdrplay.com/api/"
  elif ! systemctl is-active --quiet sdrplay 2>/dev/null && ! pgrep -f sdrplay_apiService >/dev/null; then
    warn "  the SDRplay API service is not running: sudo systemctl enable --now sdrplay"
  fi
  if ! command -v SoapySDRUtil >/dev/null; then
    warn "  SoapySDRUtil is missing (sudo apt install soapysdr-tools), so the SoapySDRPlay3 module was not checked"
  elif [[ "$(SoapySDRUtil --info 2>/dev/null)" != *[Ss][Dd][Rr][Pp]lay* ]]; then
    warn "  the SoapySDRPlay3 module is not installed (build it from https://github.com/pothosware/SoapySDRPlay3)"
  fi
  warn "  another program using the radio also hides it (SDRuno, SDR++, a second receiver ...)"
  warn "  see docs/SDRPLAY-SETUP.md; until then the receiver keeps retrying the SDRplay radio and uses no other"
fi
if grep -q 'driver=miri' <<<"$SOAPY_DEVS" && ! grep -qiE '1df7:30[0-9a-f]{2}' <<<"$USB" && ! grep -q 'driver=sdrplay' <<<"$SOAPY_DEVS"; then
  warn "a Mirics radio is seen only through SoapyMiri: MSi2500 clones receive no HF this way; a genuine RSP1"
  warn "works through the SDRplay API v3 + SoapySDRPlay3 (driver=sdrplay), see docs/SDRPLAY-SETUP.md"
fi
AUTO_PICK=""      # what auto-detection chooses now
AUTO_SOAPY=""     # its SoapySDR args, when it is a SoapySDR radio
if [ "$RX_HELD" = 1 ]; then
  AUTO_PICK="not checked while hfdl-receiver runs"
  ok "auto-detection: $AUTO_PICK (python3 hfdl_receiver.py --which-sdr, with the receiver stopped)"
elif [ -n "$DEC" ]; then
  while IFS= read -r line; do
    case "$line" in
      "  note: "*) warn "${line#  note: }" ;;
      *) ok "auto-detection picks: $line"; AUTO_PICK="$line"
         case "$line" in *": SoapySDR "*) AUTO_SOAPY="${line##*: SoapySDR }" ;; esac ;;
    esac
  done < <(cd "$DIR" && timeout 40 python3 hfdl_receiver.py --which-sdr 2>/dev/null)
fi

# ---------------------------------------------------------------- settings
env_get() {  # a variable's value in the settings file (systemd EnvironmentFile syntax)
  [ -f "$ENVF" ] || return 0
  sed -n "s/^[[:space:]]*$1=//p" "$ENVF" | tail -n 1 | sed 's/^"\(.*\)"$/\1/; s/^'"'"'\(.*\)'"'"'$/\1/'
}

# The parts of HFDL_ARGS the questions cover, so --reconfigure offers them as the defaults;
# CUR_KEEP holds everything else, carried over as it is.
parse_hfdl_args() {
  local -a w; read -r -a w <<<"$1"
  CUR_RADIO=auto CUR_SOAPY="" CUR_SERIAL="" CUR_ANT="" CUR_BAND=auto CUR_BANDS="" CUR_STATION="" CUR_UDP="" CUR_BS="" CUR_KEEP=""
  local i=0 n=${#w[@]} k v
  while [ "$i" -lt "$n" ]; do
    k="${w[$i]}"; v=""; i=$((i+1))
    case "$k" in --*=*) v="${k#*=}"; k="${k%%=*}" ;; esac
    if [ -z "$v" ] && [ "$i" -lt "$n" ] && [[ "${w[$i]}" != --* ]]; then
      case "$k" in
        --soapysdr|--serial|--antenna|--band|--bands|--station-id|--udp|--basestation) v="${w[$i]}"; i=$((i+1)) ;;
      esac
    fi
    case "$k" in
      --airspyhf)   CUR_RADIO=airspyhf ;;
      --soapysdr)   CUR_RADIO=soapysdr; CUR_SOAPY="$v" ;;
      --serial)     CUR_SERIAL="$v" ;;
      --antenna)    CUR_ANT="$v" ;;
      --band)       CUR_BAND="$v" ;;
      --bands)      CUR_BANDS="$v" ;;
      --station-id) CUR_STATION="$v" ;;
      --udp)        CUR_UDP+=" $v" ;;
      --basestation) CUR_BS+=" ${v:-30003}" ;;
      *)
        CUR_KEEP+=" $k${v:+ $v}"
        while [ "$i" -lt "$n" ] && [[ "${w[$i]}" != --* ]]; do CUR_KEEP+=" ${w[$i]}"; i=$((i+1)); done ;;
    esac
  done
  CUR_UDP="$(echo $CUR_UDP)"; CUR_BS="$(echo $CUR_BS)"; CUR_KEEP="$(echo $CUR_KEEP)"
}

parse_obs_args() {
  local -a w; read -r -a w <<<"$1"
  CUR_POS="" OBS_KEEP=""
  local i=0 n=${#w[@]} k
  while [ "$i" -lt "$n" ]; do
    k="${w[$i]}"; i=$((i+1))
    case "$k" in
      --station=*) CUR_POS="${k#*=}" ;;
      --station)   if [ "$i" -lt "$n" ]; then CUR_POS="${w[$i]}"; i=$((i+1)); fi ;;
      *)           OBS_KEEP+=" $k" ;;
    esac
  done
  OBS_KEEP="$(echo $OBS_KEEP)"
}

kv() {  # kv KEY "driver=x,serial=y,..." -> y
  tr ',' '\n' <<<"$2" | sed -n "s/^$1=//p" | head -n 1
}

configure() {
  local hfdl obs
  hfdl="$(env_get HFDL_ARGS)"; obs="$(env_get OBSERVATORY_ARGS)"
  parse_hfdl_args "$hfdl"; parse_obs_args "$obs"
  [ -n "$hfdl$obs" ] && say "  The current settings are the defaults: press Enter to keep each one."

  # The radio: auto, the HF+, or one of the SoapySDR devices found.
  local -a labels=("auto: choose at every start (now: ${AUTO_PICK:-nothing found})") values=(auto)
  [ "$HAS_HFPLUS" = 1 ] && { labels+=("Airspy HF+ (native)"); values+=(airspyhf); }
  local d drv ser lab
  if [ -n "$SOAPY_DEVS" ]; then
    while IFS= read -r d; do
      drv="$(kv driver "$d")"; ser="$(kv serial "$d")"; lab="$(kv label "$d")"
      [ "$drv" = airspyhf ] && [ "$HAS_HFPLUS" = 1 ] && continue   # the native backend covers it
      labels+=("${lab:-$drv} (driver=$drv${ser:+ serial=$ser})"); values+=("soapy:driver=$drv|$ser")
    done <<<"$SOAPY_DEVS"
  fi
  local cur_val=auto def=1 j
  case "$CUR_RADIO" in
    airspyhf) cur_val=airspyhf ;;
    soapysdr) cur_val="soapy:$CUR_SOAPY|$CUR_SERIAL" ;;
  esac
  def=""
  for j in "${!values[@]}"; do
    if [ "${values[$j]}" = "$cur_val" ] || { [ "$CUR_RADIO" = soapysdr ] && [ -z "$CUR_SERIAL" ] && [ "${values[$j]%%|*}" = "soapy:$CUR_SOAPY" ]; }; then
      def=$((j+1)); break
    fi
  done
  [ -z "$def" ] && { [ "$CUR_RADIO" = soapysdr ] && def="$CUR_SOAPY" || def=1; }
  say "  Radios:"
  for j in "${!labels[@]}"; do say "    $((j+1))) ${labels[$j]}"; done
  say "    or type SoapySDR device args, e.g. driver=sdrplay,serial=1234"
  local pick sel="" radio_args="" soapy="" serial="" tries=0 ant
  while :; do
    pick="$(ask "Radio" "$def")"
    if [[ "$pick" =~ ^[0-9]+$ ]] && [ "$pick" -ge 1 ] && [ "$pick" -le "${#values[@]}" ]; then
      sel="${values[$((pick-1))]}"; break
    elif [[ "$pick" == *driver=* ]] && [[ "$pick" != *" "* ]]; then
      sel="soapy:$pick|"; break
    elif [ "$pick" = auto ]; then sel=auto; break
    fi
    say "  a number from the list, auto, or driver=..."
    tries=$((tries+1)); [ "$tries" -ge 3 ] && { sel=auto; warn "taking auto"; break; }
  done
  case "$sel" in
    auto)     radio_args=""; soapy="$AUTO_SOAPY" ;;
    airspyhf) radio_args="--airspyhf" ;;
    soapy:*)  sel="${sel#soapy:}"; soapy="${sel%%|*}"; serial="${sel#*|}"
              radio_args="--soapysdr $soapy${serial:+ --serial $serial}"
              [ -n "$serial" ] && [[ "$soapy" != *serial=* ]] && soapy="$soapy,serial=$serial" ;;
  esac

  # Its antenna input, when a SoapySDR radio has more than one.
  local ant_args="" ants="" first=""
  if [ -n "$soapy" ] && [ -n "$DEC" ]; then
    ants="$(timeout 30 "$DEC" --probe "$soapy" 2>/dev/null | sed -n 's/^  antennas *//p' | head -n 1 || true)"
  fi
  if [ -n "$ants" ] && [[ "$ants" == *,* ]]; then
    first="${ants%%,*}"
    say "  Antenna inputs on this radio: $ants (give the last word, e.g. ${first##* })"
    ant="$(ask "Antenna input" "${CUR_ANT:-${first##* }}")"
    [ -n "$ant" ] && ant_args="--antenna ${ant// /_}"
  elif [ -n "$soapy" ] || [ -n "$CUR_ANT" ]; then
    [ -n "$soapy" ] && say "  Antenna inputs: the radio did not list them (busy or unplugged?); RSPdx: A, B or C; RSP2: A, B or Hi-Z"
    ant="$(ask "Antenna input (none for the radio's default)" "${CUR_ANT:-none}")"
    [ "$ant" != none ] && [ -n "$ant" ] && ant_args="--antenna ${ant// /_}"
  fi

  # Bands.
  local band bands band_args
  tries=0
  while :; do
    band="$(ask "Band: auto, or one band in MHz to stay on (5 6 8 10 11 13 15 17 21)" "$CUR_BAND")"
    [[ "$band" =~ ^(auto|[0-9]+)$ ]] && break
    say "  auto, or a number such as 8"
    tries=$((tries+1)); [ "$tries" -ge 3 ] && { band=auto; warn "taking auto"; break; }
  done
  band_args="--band $band"
  if [ "$band" = auto ]; then
    bands="$(ask "Bands auto chooses among: all, or a list such as 13,11,10,8,6,5" "${CUR_BANDS:-all}")"
    [ "$bands" != all ] && [ -n "$bands" ] && band_args+=" --bands ${bands// /}"
  fi

  # Station, position, feeds.
  local st pos feeds f extra=""; tries=0
  st="$(ask "Station ID for the records and feeds, one word (none for none)" "${CUR_STATION:-none}")"
  [ "$st" != none ] && [ -n "$st" ] && extra+=" --station-id ${st// /-}"
  while :; do
    pos="$(ask "Receiver position LAT,LON for the dashboard's maps, e.g. 51.50,-0.12 (none for none)" "${CUR_POS:-none}")"
    pos="${pos// /}"
    [ "$pos" = none ] || [[ "$pos" =~ ^-?[0-9]+(\.[0-9]+)?,-?[0-9]+(\.[0-9]+)?$ ]] && break
    say "  two numbers, latitude then longitude in degrees (west and south negative), e.g. 51.50,-0.12"
    tries=$((tries+1)); [ "$tries" -ge 3 ] && { pos=none; warn "no position set"; break; }
  done
  feeds="$(ask "Feed decoded JSON over UDP: HOST:PORT destinations, space-separated (none for none)" "${CUR_UDP:-none}")"
  if [ "$feeds" != none ]; then for f in $feeds; do extra+=" --udp $f"; done; fi
  while :; do
    bsf="$(ask "Aircraft positions as BaseStation (SBS): PORT to serve (tar1090, VRS), HOST:PORT to push to; space-separated (none for none)" "${CUR_BS:-none}")"
    bad=""; [ "$bsf" = none ] || for f in $bsf; do [[ "$f" =~ ^([^:[:space:]]+:)?[0-9]{1,5}$ ]] || bad="$f"; done
    [ -z "$bad" ] && break
    say "  not PORT or HOST:PORT: $bad"
    tries=$((tries+1)); [ "$tries" -ge 6 ] && { bsf=none; warn "no BaseStation feed set"; break; }
  done
  if [ "$bsf" != none ]; then for f in $bsf; do extra+=" --basestation $f"; done; fi

  squeeze() { printf '%s' "$*" | sed 's/^ *//; s/  */ /g; s/ *$//'; }
  NEW_HFDL="$(squeeze "$radio_args $ant_args $band_args $extra $CUR_KEEP")"
  NEW_OBS="$OBS_KEEP"; [ "$pos" != none ] && NEW_OBS="$(squeeze "$OBS_KEEP --station $pos")"
  [ -n "$CUR_KEEP" ] && ok "kept as they were (edit $ENVF to change them): $CUR_KEEP"
  ok "HFDL_ARGS=$NEW_HFDL"
  ok "OBSERVATORY_ARGS=$NEW_OBS"
  if [ "$DRY" = 1 ]; then printf '  would: write %s\n' "$ENVF"; return; fi
  mkdir -p "$(dirname "$ENVF")"
  { grep -vE '^[[:space:]]*(HFDL_ARGS|OBSERVATORY_ARGS)=' "$DIR/systemd/hfdl-observatory.env.example" \
      | sed '1s/.*/# hfdl-observatory settings: written by install.sh (--reconfigure asks again), yours to edit./'
    printf '#\n# Your settings (after editing: systemctl --user restart hfdl-receiver hfdl-observatory)\n'
    printf 'HFDL_ARGS=%s\nOBSERVATORY_ARGS=%s\n' "$NEW_HFDL" "$NEW_OBS"
  } > "$ENVF.new"
  if [ -f "$ENVF" ]; then cp "$ENVF" "$ENVF.bak"; mv "$ENVF.new" "$ENVF"; ok "wrote $ENVF (the previous one is $ENVF.bak)"
  else mv "$ENVF.new" "$ENVF"; ok "wrote $ENVF"; fi
}

info "Settings"
if [ "$MODE" = reconfigure ] || { [ ! -e "$ENVF" ] && [ "$ASSUME_YES" -eq 0 ]; }; then
  configure
elif [ ! -e "$ENVF" ]; then
  run cp "$DIR/systemd/hfdl-observatory.env.example" "$ENVF"
  ok "settings: $ENVF (defaults: the radio and band are chosen automatically)"
else
  ok "keeping $ENVF (./install.sh --reconfigure to change the radio, antenna, bands, station or position)"
fi

info "Testing"
[[ "$(python3 -m unittest discover -s "$DIR/tests" 2>&1 | tail -n 1)" == OK* ]] || die "the tests fail: python3 -m unittest discover -s tests"
ok "tests pass"

info "Installing the services (systemd --user)"
run mkdir -p "$UNITS" "$DIR/archive"
for s in hfdl-receiver.service hfdl-rollup.service hfdl-rollup.timer hfdl-observatory.service; do
  if [ "$DRY" = 1 ]; then printf '  would: write %s\n' "$UNITS/$s"
  else sed "s#@DIR@#$DIR#g" "$DIR/systemd/$s" > "$UNITS/$s"; fi
done
run systemctl --user daemon-reload
run systemctl --user enable --now "${SERVICES[@]}"
run systemctl --user restart hfdl-receiver.service hfdl-observatory.service
if [[ "$(loginctl show-user "$USER" 2>/dev/null)" != *Linger=yes* ]]; then
  warn "user services stop when you log out; to keep them running: sudo loginctl enable-linger $USER"
fi
ok "dashboard: http://$(hostname -I 2>/dev/null | awk '{print $1}'):8897/"
ok "logs: journalctl --user -u hfdl-receiver -f"
