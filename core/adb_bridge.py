"""Lightweight ADB bridge for controlling real Android (QEMU, Redroid, or Remote)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Tuple


KEYEVENT_ALIASES = {
    "home": 3,
    "back": 4,
    "call": 5,
    "endcall": 6,
    "up": 19,
    "down": 20,
    "left": 21,
    "right": 22,
    "center": 23,
    "volume_up": 24,
    "volume_down": 25,
    "power": 26,
    "camera": 27,
    "enter": 66,
    "backspace": 67,
    "menu": 82,
    "search": 84,
    "recent": 187,
    "app_switch": 187,
    "sleep": 223,
    "wakeup": 224,
}


class ADBBridge:
    """Zero-dependency ADB subprocess controller with RAM-crushing helpers."""

    def __init__(self, target: str = "127.0.0.1:5555") -> None:
        self.target = target
        self.adb_bin = shutil.which("adb")

    @property
    def available(self) -> bool:
        self.adb_bin = self.adb_bin or shutil.which("adb")
        return bool(self.adb_bin)

    def _run(
        self, args: List[str], timeout: float = 10.0, binary: bool = False
    ) -> Tuple[bool, bytes | str]:
        if not self.available or not self.adb_bin:
            return False, (b"" if binary else "adb binary not found")
        cmd = [self.adb_bin]
        if self.target and args and args[0] not in ("connect", "disconnect", "devices", "start-server"):
            cmd.extend(["-s", self.target])
        cmd.extend(args)
        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                check=False,
            )
            if binary:
                return proc.returncode == 0, proc.stdout
            out = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
            err = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
            return proc.returncode == 0, out if out else err
        except (OSError, subprocess.SubprocessError) as exc:
            return False, (b"" if binary else str(exc))

    def connect(self, target: Optional[str] = None) -> Tuple[bool, str]:
        if target:
            self.target = target
        ok, out = self._run(["connect", self.target], timeout=6.0)
        text = str(out)
        connected = ok and ("connected" in text.lower())
        return connected, text

    def disconnect(self) -> Tuple[bool, str]:
        ok, out = self._run(["disconnect", self.target], timeout=4.0)
        return ok, str(out)

    def is_connected(self) -> bool:
        ok, out = self._run(["devices"], timeout=4.0)
        if not ok:
            return False
        for line in str(out).splitlines():
            if self.target in line and "\tdevice" in line:
                return True
        return False

    def shell(self, command: str, timeout: float = 8.0) -> Tuple[bool, str]:
        ok, out = self._run(["shell", command], timeout=timeout)
        return ok, str(out)

    def tap(self, x: int, y: int) -> Tuple[bool, str]:
        return self.shell(f"input tap {int(x)} {int(y)}")

    def swipe(
        self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 240
    ) -> Tuple[bool, str]:
        return self.shell(
            f"input swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int(duration_ms)}"
        )

    def input_text(self, text: str) -> Tuple[bool, str]:
        # Escape spaces and ALL POSIX sh metacharacters safely for `adb shell input text`
        out_chars: List[str] = []
        meta = set("\\&;|'\"()$`!*?<>[]{}~#")
        for ch in text:
            if ch == " ":
                out_chars.append("%s")
            elif ch in ("\n", "\r", "\t"):
                continue
            elif ch in meta:
                out_chars.append("\\" + ch)
            else:
                out_chars.append(ch)
        escaped = "".join(out_chars)
        if not escaped:
            return True, "empty"
        return self.shell(f"input text {escaped}")

    def keyevent(self, key: str | int) -> Tuple[bool, str]:
        if isinstance(key, str):
            raw = key.strip()
            code = KEYEVENT_ALIASES.get(raw.lower(), raw)
            # Only allow integer keycodes or KEYCODE_* identifiers to prevent shell injection
            s_code = str(code)
            if not (s_code.isdigit() or s_code.upper().startswith("KEYCODE_")):
                return False, f"Unsupported Android keyevent: {key}"
            code = s_code.upper() if not s_code.isdigit() else s_code
        else:
            code = int(key)
        return self.shell(f"input keyevent {code}")

    def screencap_png(self) -> Optional[bytes]:
        ok, data = self._run(["exec-out", "screencap", "-p"], timeout=8.0, binary=True)
        if ok and isinstance(data, bytes) and data.startswith(b"\x89PNG"):
            return data
        return None

    def install_apk(self, apk_path: Path) -> Tuple[bool, str]:
        ok, out = self._run(["install", "-r", "-g", str(apk_path)], timeout=90.0)
        return ok, str(out)

    def list_packages(self, third_party_only: bool = True) -> List[str]:
        flag = "-3" if third_party_only else ""
        ok, out = self.shell(f"pm list packages {flag}".strip())
        if not ok:
            return []
        pkgs = []
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("package:"):
                pkgs.append(line.split("package:", 1)[1].strip())
        return sorted(pkgs)

    def launch_package(self, pkg: str) -> Tuple[bool, str]:
        return self.shell(
            f"monkey -p {pkg} -c android.intent.category.LAUNCHER 1"
        )

    def force_stop(self, pkg: str) -> Tuple[bool, str]:
        return self.shell(f"am force-stop {pkg}")

    def apply_extreme_tuning(
        self, width: int = 360, height: int = 640, dpi: int = 160
    ) -> Dict[str, str]:
        """Shrink Android display resolution, disable animations, cap background RAM."""
        commands = {
            "wm_size": f"wm size {int(width)}x{int(height)}",
            "wm_density": f"wm density {int(dpi)}",
            "anim_window": "settings put global window_animation_scale 0",
            "anim_transition": "settings put global transition_animation_scale 0",
            "anim_duration": "settings put global animator_duration_scale 0",
            "bg_limit": "settings put global activity_manager_constants max_cached_processes=2",
            "trim_caches": "pm trim-caches 512M",
            "screen_stay_on": "svc power stayon true",
        }
        results: Dict[str, str] = {}
        for name, cmd in commands.items():
            ok, out = self.shell(cmd, timeout=6.0)
            results[name] = "ok" if ok else f"err: {out}"
        return results

    def get_guest_memory_stats(self) -> Dict[str, int]:
        ok, out = self.shell("cat /proc/meminfo", timeout=4.0)
        if not ok:
            return {}
        stats: Dict[str, int] = {}
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                key = parts[0].rstrip(":")
                if key in ("MemTotal", "MemFree", "MemAvailable", "SwapTotal", "SwapFree"):
                    stats[key + "_mb"] = int(parts[1]) // 1024
        return stats
