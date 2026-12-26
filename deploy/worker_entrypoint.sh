#!/usr/bin/env bash
set -euo pipefail

# Expected read-only mount of Overcooked! 2 Linux install + BepInEx 5 Linux x64 at /game-ro
GAME_RO="${GAME_RO:-/game-ro}"
WORK_DIR="/tmp/oc2_worker"

if [[ ! -f "${GAME_RO}/Overcooked2.x86_64" ]]; then
  echo "[worker] ERROR: ${GAME_RO}/Overcooked2.x86_64 not found. Mount your Overcooked! 2 Linux install to /game-ro." >&2
  exit 1
fi

rm -rf "${WORK_DIR}"
mkdir -p "${WORK_DIR}/BepInEx/plugins" "${WORK_DIR}/BepInEx/config"

# Symlink heavy read-only game files so N containers share 1 disk copy with isolated logs/saves
for item in "${GAME_RO}"/*; do
  base="$(basename "${item}")"
  if [[ "${base}" == "BepInEx" ]]; then
    continue
  fi
  ln -s "${item}" "${WORK_DIR}/${base}"
done

# Link BepInEx core/patchers/plugins read-only, while keeping LogOutput.log & cache writable per container
for sub in core patchers plugins; do
  if [[ -d "${GAME_RO}/BepInEx/${sub}" ]]; then
    rm -rf "${WORK_DIR}/BepInEx/${sub}"
    ln -s "${GAME_RO}/BepInEx/${sub}" "${WORK_DIR}/BepInEx/${sub}"
  fi
done
if [[ -d "${GAME_RO}/BepInEx/config" ]]; then
  cp -a "${GAME_RO}/BepInEx/config/." "${WORK_DIR}/BepInEx/config/" || true
fi

# Start virtual X11 display (1280x720x24)
rm -f /tmp/.X99-lock
Xvfb :99 -screen 0 1280x720x24 -ac +extension GLX +render -noreset &
XVFB_PID=$!
sleep 1

cleanup() {
  kill "${XVFB_PID}" 2>/dev/null || true
}
trap cleanup EXIT

cd "${WORK_DIR}"
echo "[worker] Launching Overcooked! 2 with OvercookedBenchBridge on ${OVERCOOKED_BRIDGE_HOST}:${OVERCOOKED_BRIDGE_PORT}..."

# BepInEx 5 Linux doorstop environment
export DOORSTOP_ENABLE=TRUE
export DOORSTOP_INVOKE_DLL_PATH="${WORK_DIR}/BepInEx/core/BepInEx.Preloader.dll"
export DOORSTOP_CORLIB_OVERRIDE_PATH=""
export LD_LIBRARY_PATH="${WORK_DIR}:${WORK_DIR}/doorstop_libs:${LD_LIBRARY_PATH:-}"
export LD_PRELOAD="libdoorstop_x64.so:${LD_PRELOAD:-}"

exec "${WORK_DIR}/Overcooked2.x86_64" \
  -screen-fullscreen 0 \
  -screen-width 1280 \
  -screen-height 720 \
  -force-glcore
