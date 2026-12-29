#!/usr/bin/env bash
# Build & extreme-compress a read-only Android base image (zstd qcow2) + tiny CoW overlay.
# Supports both existing raw/qcow2/vdi images AND Android-x86 .iso installation prep!
set -euo pipefail

HOME_DIR="${MUSEDROID_HOME:-${HOME}/.musedroid}"
IMG_DIR="${HOME_DIR}/images"
BASE_OUT="${IMG_DIR}/android-base.qcow2"
OVERLAY_OUT="${IMG_DIR}/android-overlay.qcow2"

if [[ $# -lt 1 ]]; then
  cat <<'EOF'
Usage:
  1) Compress an existing Android disk image (.img/.raw/.qcow2/.vdi/.vmdk):
     bash scripts/build_micro_image.sh <source_image>

  2) Prepare a thin sparse disk for installing from an Android-x86 .iso:
     bash scripts/build_micro_image.sh --from-iso <android-x86.iso> [virtual_size_gb=4]

Recommended ultra-tiny Android images:
  - 512MB RAM (ultra_micro): Android-x86 7.1/8.1 Go 32-bit or minimal AOSP (no GMS)
  - 1024MB RAM (compact, with free-page-reporting): Android-x86 9.0-r2 x86_64
EOF
  exit 1
fi

if ! command -v qemu-img >/dev/null 2>&1; then
  echo "ERROR: qemu-img not found. Run 'bash install.sh --with-qemu' first." >&2
  exit 1
fi

mkdir -p "${IMG_DIR}"

if [[ "$1" == "--from-iso" ]]; then
  ISO_PATH="${2:-}"
  SIZE_GB="${3:-4}"
  if [[ -z "${ISO_PATH}" || ! -f "${ISO_PATH}" ]]; then
    echo "ERROR: ISO file not found: ${ISO_PATH}" >&2
    exit 1
  fi
  echo "[1/2] Creating sparse ${SIZE_GB}G qcow2 disk (~196KB actual) at ${OVERLAY_OUT}..."
  rm -f "${OVERLAY_OUT}"
  qemu-img create -f qcow2 -o cluster_size=65536 "${OVERLAY_OUT}" "${SIZE_GB}G"
  echo "[2/2] Ready! Launch MuseDroid in ISO install mode:"
  echo "      musedroid serve --daemon --iso \"$(realpath "${ISO_PATH}")\" --profile compact"
  echo "      Open http://127.0.0.1:8765, click '唤醒真安卓', install Android to /dev/vda,"
  echo "      then stop engine and run: bash scripts/build_micro_image.sh \"${OVERLAY_OUT}\""
  exit 0
fi

SRC="$1"
if [[ ! -f "${SRC}" ]]; then
  echo "ERROR: Source image not found: ${SRC}" >&2
  exit 1
fi

TMP_OUT="${BASE_OUT}.tmp"
rm -f "${TMP_OUT}"

echo "[1/3] Compressing '${SRC}' -> '${BASE_OUT}' using zstd (64K clusters)..."
if qemu-img convert -p -c -O qcow2 \
     -o compression_type=zstd,cluster_size=65536,preallocation=off \
     "${SRC}" "${TMP_OUT}" 2>/dev/null; then
  echo "[1/3] Compressed with zstd successfully."
else
  echo "[1/3] zstd not supported by host qemu-img; falling back to zlib compression..."
  qemu-img convert -p -c -O qcow2 \
    -o cluster_size=65536,preallocation=off \
    "${SRC}" "${TMP_OUT}"
fi

# Atomic overwrite even if previous BASE_OUT had chmod 444!
rm -f "${BASE_OUT}"
mv -f "${TMP_OUT}" "${BASE_OUT}"
chmod 444 "${BASE_OUT}"

echo "[2/3] Creating thin Copy-on-Write overlay -> '${OVERLAY_OUT}'..."
rm -f "${OVERLAY_OUT}"
qemu-img create -f qcow2 -F qcow2 -b "${BASE_OUT}" -o cluster_size=65536 "${OVERLAY_OUT}"

echo "[3/3] Compression summary:"
ls -lh "${BASE_OUT}" "${OVERLAY_OUT}"
qemu-img info "${BASE_OUT}" | grep -E "virtual size|disk size|compression" || true
echo ""
echo "Done! Start MuseDroid and click '唤醒真安卓' to boot your compressed Android image."
