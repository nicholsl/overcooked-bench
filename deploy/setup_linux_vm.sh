#!/usr/bin/env bash
set -euo pipefail

# Bootstrap an Ubuntu 22.04/24.04 cloud VM to run N parallel headless Overcooked! 2 workers.
# Usage:
#   STEAM_USER=your_steam_login ./deploy/setup_linux_vm.sh

OVERCOOKED2_DIR="${OVERCOOKED2_DIR:-/opt/overcooked2}"
BEPINEX_VER="5.4.23.2"
BEPINEX_URL="https://github.com/BepInEx/BepInEx/releases/download/v${BEPINEX_VER}/BepInEx_linux_x64_${BEPINEX_VER}.zip"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo "[1/5] Installing system packages (Docker, SteamCMD, Python 3, unzip)..."
sudo dpkg --add-architecture i386
sudo apt-get update
sudo apt-get install -y \
  ca-certificates curl unzip git python3 python3-pip python3-venv \
  docker.io docker-compose-v2 steamcmd

sudo systemctl enable --now docker
sudo usermod -aG docker "${USER}" || true

echo "[2/5] Downloading Overcooked! 2 Linux native build (AppID 728880) to ${OVERCOOKED2_DIR}..."
sudo mkdir -p "${OVERCOOKED2_DIR}"
sudo chown -R "${USER}:${USER}" "${OVERCOOKED2_DIR}"

if [[ ! -f "${OVERCOOKED2_DIR}/Overcooked2.x86_64" ]]; then
  if [[ -z "${STEAM_USER:-}" ]]; then
    echo "Set STEAM_USER=<your_steam_username> and re-run (Steam will prompt once for password/Guard)."
    exit 1
  fi
  steamcmd \
    +@sSteamCmdForcePlatformType linux \
    +force_install_dir "${OVERCOOKED2_DIR}" \
    +login "${STEAM_USER}" \
    +app_update 728880 validate \
    +quit
fi

echo "[3/5] Installing BepInEx ${BEPINEX_VER} (Linux x64) + OvercookedBenchBridge.dll..."
TMP_ZIP="/tmp/bepinex_linux.zip"
curl -fL "${BEPINEX_URL}" -o "${TMP_ZIP}"
unzip -qo "${TMP_ZIP}" -d "${OVERCOOKED2_DIR}"
rm -f "${TMP_ZIP}"
mkdir -p "${OVERCOOKED2_DIR}/BepInEx/plugins"

DLL_PATH="${REPO_ROOT}/bepinex_plugin/bin/Release/net35/OvercookedBenchBridge.dll"
if [[ -f "${DLL_PATH}" ]]; then
  cp "${DLL_PATH}" "${OVERCOOKED2_DIR}/BepInEx/plugins/OvercookedBenchBridge.dll"
  echo "  Copied ${DLL_PATH}"
else
  echo "  WARNING: ${DLL_PATH} not found; build or copy OvercookedBenchBridge.dll into ${OVERCOOKED2_DIR}/BepInEx/plugins/ before starting workers."
fi

echo "[4/5] Installing overcooked-bench Python package..."
cd "${REPO_ROOT}"
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -e ".[dev,video]"

echo "[5/5] Launching 6-worker Docker fleet on 127.0.0.1:17421..17426..."
OVERCOOKED2_LINUX_DIR="${OVERCOOKED2_DIR}" docker compose -f deploy/docker-compose.fleet.yml up -d --build

echo ""
echo "Waiting 25s for workers to boot StartScreen..."
sleep 25
for port in 17421 17422 17423 17424 17425 17426; do
  echo -n "  127.0.0.1:${port} -> "
  curl -sf "http://127.0.0.1:${port}/health" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('status'), 'v'+str(d.get('version')), d.get('scene'))" 2>/dev/null || echo "starting..."
done

echo ""
echo "Ready! Add your API key to ${REPO_ROOT}/.env and run:"
echo "  source .venv/bin/activate"
echo "  overcooked-bench fleet configs/fleet_sushi_1_2_6teams.json"
