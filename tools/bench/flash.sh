#!/usr/bin/env bash
# Compile and flash a bench sketch to the UNO Q's MCU, then show how to watch it.
#   tools/bench/flash.sh                          # bench/ads1220_single, over USB
#   tools/bench/flash.sh bench/ads1220_all
#   tools/bench/flash.sh bench/board_test --ssh   # over the network, Q on its own power supply
#   tools/bench/flash.sh bench/board_test --ssh=192.168.1.40
# --ssh copies the build to the Q and flashes the MCU from the Q's Linux side, with the same
# openocd recipe as Arduino's network upload, but over your ssh key instead of a password.
# This replaces the MCU sketch of the deployed app; run tools/deploy.sh to put the app back.
set -euo pipefail
cd "$(dirname "$0")/../.."
SKETCH=bench/ads1220_single
HOST=""
for arg in "$@"; do
  case "${arg}" in
    --ssh) HOST=open-fp.local ;;
    --ssh=*) HOST="${arg#--ssh=}" ;;
    -*) echo "Unknown option ${arg}" >&2; exit 2 ;;
    *) SKETCH="${arg}" ;;
  esac
done
FQBN=arduino:zephyr:unoq

PORT=""
if [ -z "${HOST}" ]; then
  PORT="$(arduino-cli board list --format json | python3 -c '
import json, sys
for p in json.load(sys.stdin).get("detected_ports", []):
    boards = p.get("matching_boards") or []
    if p["port"]["protocol"] == "serial" and any(b.get("fqbn") == "arduino:zephyr:unoq" for b in boards):
        print(p["port"]["address"]); break
')"
  if [ -z "${PORT}" ]; then
    echo "No UNO Q found on USB. Plug it into this computer with a data USB-C cable and retry," >&2
    echo "or flash it over the network with --ssh." >&2
    echo "(arduino-cli board list should show 'Arduino UNO Q' on a /dev/cu.usbmodem* port.)" >&2
    exit 1
  fi
fi
# Arduino's ctags (used only to generate function prototypes) is an Intel binary; on an Apple
# Silicon Mac without Rosetta it can't run. The bench sketches define every function before use,
# so a do-nothing stand-in is safe.
EXTRA=()
CTAGS="${HOME}/Library/Arduino15/packages/builtin/tools/ctags/5.8-arduino11/ctags"
if [ -e "${CTAGS}" ] && ! "${CTAGS}" --version >/dev/null 2>&1; then
  STUB="$(mktemp -d)"
  printf '#!/bin/sh\nexit 0\n' > "${STUB}/ctags"
  chmod +x "${STUB}/ctags"
  EXTRA=(--build-property "tools.ctags.path=${STUB}" --build-property "tools.ctags.cmd.path=${STUB}/ctags")
  echo "(Arduino's ctags can't run here, e.g. no Rosetta; using a no-op stand-in.)"
fi
echo "Compiling ${SKETCH}..."
arduino-cli compile --fqbn "${FQBN}" ${EXTRA[@]+"${EXTRA[@]}"} "${SKETCH}"

if [ -n "${HOST}" ]; then
  PROPS="$(arduino-cli compile --fqbn "${FQBN}" ${EXTRA[@]+"${EXTRA[@]}"} --show-properties "${SKETCH}")"
  prop() { printf '%s\n' "${PROPS}" | sed -n "s/^$1=//p"; }
  LOADER="$(prop upload.artifacts.loader)"
  IMAGE="$(prop upload.artifacts.sketch)"
  CFG="$(prop build.variant.path)/$(prop openocd_cfg)"
  ADDRESS="$(prop upload.address)"
  for f in "${LOADER}" "${IMAGE}" "${CFG}"; do
    [ -f "${f}" ] || { echo "Missing build file ${f}" >&2; exit 1; }
  done
  echo "Uploading to ${HOST} over ssh..."
  REMOTE="$(ssh -o BatchMode=yes "arduino@${HOST}" mktemp -d)"
  scp -q -o BatchMode=yes "${LOADER}" "arduino@${HOST}:${REMOTE}/loader.elf"
  scp -q -o BatchMode=yes "${IMAGE}" "arduino@${HOST}:${REMOTE}/sketch.bin"
  scp -q -o BatchMode=yes "${CFG}" "arduino@${HOST}:${REMOTE}/flash.cfg"
  # flash.cfg rewrites the Zephyr loader only if it differs, then the sketch at upload.address.
  ssh -o BatchMode=yes "arduino@${HOST}" "
    /opt/openocd/bin/openocd -s /opt/openocd -f openocd_gpiod.cfg \
      -c 'set filename0 ${REMOTE}/loader.elf' -c 'set filename1 ${REMOTE}/sketch.bin' \
      -c 'set offset ${ADDRESS}' -f ${REMOTE}/flash.cfg
    rc=\$?; rm -rf ${REMOTE}; exit \$rc
  "
else
  echo "Uploading to ${PORT}..."
  arduino-cli upload --fqbn "${FQBN}" -p "${PORT}" "${SKETCH}"
fi
echo
echo "Flashed. Watch the output with:  ssh -t arduino@${HOST:-open-fp.local} arduino-app-cli monitor"
case "${SKETCH%/}" in
  bench/ads1220_all) echo "Or run the guided test:        .venv/bin/python tools/bench/multi_cell.py" ;;
  bench/board_test) echo "Or open the board test page:   .venv/bin/python tools/bench/board_test.py" ;;
  *) echo "Or run the guided test:        .venv/bin/python tools/bench/single_cell.py" ;;
esac
