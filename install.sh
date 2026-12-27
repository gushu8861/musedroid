#!/usr/bin/env bash
# MuseDroid One-Click Ultra-Minimal Linux Installer
# Designed for Meta Muse Secure VM (Ubuntu systemd-nspawn) & general Linux hosts.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WITH_QEMU="0"

for arg in "$@"; do
  case "$arg" in
    --with-qemu) WITH_QEMU="1" ;;
    --minimal)   WITH_QEMU="0" ;;
    -h|--help)
      echo "Usage: ./install.sh [--minimal | --with-qemu]"
      echo "  --minimal    Zero-root install (Python 3 stdlib only, <200KB disk, ~25MB RAM)"
      echo "  --with-qemu  Also install stripped qemu-system + qemu-utils + adb (no GUI bloat)"
      exit 0
      ;;
  esac
done

echo "[MuseDroid] Checking Python 3..."
if ! command -v python3 >/dev/null 2>&1; then
  echo "ERROR: python3 is required (3.8+)." >&2
  exit 1
fi
python3 --version

chmod +x "${SCRIPT_DIR}/musedroid" "${SCRIPT_DIR}/musedroid.py" \
         "${SCRIPT_DIR}/scripts/build_micro_image.sh" \
         "${SCRIPT_DIR}/scripts/optimize_android_adb.sh" 2>/dev/null || true

# Install user-local CLI symlink (requires ZERO root privileges!)
mkdir -p "${HOME}/.local/bin"
ln -sf "${SCRIPT_DIR}/musedroid" "${HOME}/.local/bin/musedroid"
echo "[MuseDroid] Linked CLI -> ${HOME}/.local/bin/musedroid"

if [[ ":${PATH}:" != *":${HOME}/.local/bin:"* ]]; then
  echo "[MuseDroid] Tip: add 'export PATH=\"\$HOME/.local/bin:\$PATH\"' to ~/.bashrc"
fi

if [[ "${WITH_QEMU}" == "1" ]]; then
  echo "[MuseDroid] Installing ultra-stripped QEMU & ADB (skipping desktop/GUI bloat)..."
  ARCH="$(uname -m)"
  if command -v apt-get >/dev/null 2>&1; then
    QEMU_PKG="qemu-system-x86"
    if [[ "${ARCH}" == "aarch64" || "${ARCH}" == "arm64" ]]; then
      QEMU_PKG="qemu-system-arm"
    fi
    SUDO=""
    [[ "$(id -u)" -ne 0 ]] && command -v sudo >/dev/null 2>&1 && SUDO="sudo"
    ${SUDO} apt-get update -qq
    ${SUDO} apt-get install -y --no-install-recommends "${QEMU_PKG}" qemu-utils adb
    ${SUDO} apt-get clean
    ${SUDO} rm -rf /var/lib/apt/lists/*
  elif command -v apk >/dev/null 2>&1; then
    apk add --no-cache qemu-system-x86_64 qemu-img android-tools
  else
    echo "[MuseDroid] Please install qemu-system, qemu-img, and adb via your distro package manager."
  fi
fi

echo ""
echo "[MuseDroid] Running host capability probe..."
python3 "${SCRIPT_DIR}/musedroid.py" probe

echo ""
echo "================================================================"
echo " MuseDroid is ready!"
echo " 1. Start phone daemon:  musedroid serve --profile ultra_micro"
echo " 2. Open in Muse Chromium: http://127.0.0.1:8765"
echo " 3. Optional real .apk image: ./scripts/build_micro_image.sh <android.img|qcow2>"
echo "================================================================"
