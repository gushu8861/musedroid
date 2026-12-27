#!/usr/bin/env bash
# Extreme Android Guest RAM & CPU Crusher via ADB
# Shrinks framebuffer to 360x640@160dpi, kills animations, caps cached apps, trims caches.
set -euo pipefail

TARGET="${1:-127.0.0.1:5555}"
WIDTH="${2:-360}"
HEIGHT="${3:-640}"
DPI="${4:-160}"

echo "[MuseDroid ADB Tuner] Connecting to ${TARGET}..."
adb connect "${TARGET}" || true

echo "[1/5] Shrinking virtual display to ${WIDTH}x${HEIGHT} @ ${DPI}dpi (saves ~60-120MB SurfaceFlinger RAM)..."
adb -s "${TARGET}" shell wm size "${WIDTH}x${HEIGHT}" || true
adb -s "${TARGET}" shell wm density "${DPI}" || true

echo "[2/5] Disabling all Android UI animations..."
adb -s "${TARGET}" shell settings put global window_animation_scale 0
adb -s "${TARGET}" shell settings put global transition_animation_scale 0
adb -s "${TARGET}" shell settings put global animator_duration_scale 0

echo "[3/5] Capping background cached processes to 2..."
adb -s "${TARGET}" shell settings put global activity_manager_constants max_cached_processes=2
adb -s "${TARGET}" shell svc power stayon true

echo "[4/5] Trimming app caches & disabling optional heavy preinstalled packages (safe list)..."
adb -s "${TARGET}" shell pm trim-caches 512M || true
for pkg in \
  com.android.wallpaper.livepicker \
  com.android.printspooler \
  com.android.dreams.basic \
  com.android.dreams.phototable \
  com.android.gallery3d \
  com.android.email \
  com.android.calendar; do
  adb -s "${TARGET}" shell pm disable-user --user 0 "${pkg}" >/dev/null 2>&1 || true
done

echo "[5/5] Guest memory snapshot:"
adb -s "${TARGET}" shell "grep -E 'MemTotal|MemAvailable|SwapTotal' /proc/meminfo" || true
echo "[MuseDroid ADB Tuner] Optimization complete!"
