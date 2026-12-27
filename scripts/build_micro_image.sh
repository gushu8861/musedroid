#!/usr/bin/env bash
# Build & extreme-compress a read-only Android base image (zstd qcow2) + tiny CoW overlay.
# Target disk budget: ~350-600 MB base + ~0.2 MB initial CoW overlay.
set -euo pipefail

HOME_DIR="${MUSEDROID_HOME:-${HOME}/.musedroid}"
IMG_DIR="${HOME_DIR}/images"
BASE_OUT="${IMG_DIR}/android-base.qcow2"
OVERLAY_OUT="${IMG_DIR}/android-overlay.qcow2"

if [[ $# -lt 1 ]]; then
  cat <<'EOF'
Usage: ./scripts/build_micro_image.sh <source_image.(img|raw|qcow2|vdi|vmdk)>

What this script does:
  1. Converts any minimal Android-x86 / LineageOS-x86 / AOSP image into a
     zstd-compressed, read-only qcow2 base image (typically shrinking 2GB+ raw
     images down to ~350-550 MB!).
  2. Creates a thin Copy-on-Write (CoW) overlay (~196 KB initial size!) so
     Android writes never bloat the base image and factory reset takes <0.1s.

Recommended ultra-tiny Android base images for 512MB-768MB RAM:
  - Android-x86 8.1-r6 / 9.0-r2 (32-bit x86 or minimal x86_64, no GMS)
  - Minimal AOSP / LineageOS-x86 headless image
EOF
  exit 1
fi

SRC="$1"
if [[ ! -f "${SRC}" ]]; then
  echo "ERROR: Source image not found: ${SRC}" >&2
  exit 1
fi

if ! command -v qemu-img >/dev/null 2>&1; then
  echo "ERROR: qemu-img not found. Run './install.sh --with-qemu' first." >&2
  exit 1
fi

mkdir -p "${IMG_DIR}"

echo "[1/3] Compressing '${SRC}' -> '${BASE_OUT}' using zstd (64K clusters)..."
# Try zstd first (QEMU 5.1+); fallback to zlib if host qemu-img lacks zstd
if qemu-img convert -p -c -O qcow2 \
     -o compression_type=zstd,cluster_size=65536,preallocation=off \
     "${SRC}" "${BASE_OUT}" 2>/dev/null; then
  echo "[1/3] Compressed with zstd successfully."
else
  echo "[1/3] zstd not supported by host qemu-img; falling back to zlib compression..."
  qemu-img convert -p -c -O qcow2 \
    -o cluster_size=65536,preallocation=off \
    "${SRC}" "${BASE_OUT}"
fi

chmod 444 "${BASE_OUT}"

echo "[2/3] Creating thin Copy-on-Write overlay -> '${OVERLAY_OUT}'..."
rm -f "${OVERLAY_OUT}"
qemu-img create -f qcow2 -F qcow2 -b "${BASE_OUT}" -o cluster_size=65536 "${OVERLAY_OUT}"

echo "[3/3] Compression summary:"
ls -lh "${BASE_OUT}" "${OVERLAY_OUT}"
qemu-img info "${BASE_OUT}" | grep -E "virtual size|disk size|compression" || true
echo ""
echo "Done! Start MuseDroid and click '唤醒真安卓' to boot your compressed Android image."
