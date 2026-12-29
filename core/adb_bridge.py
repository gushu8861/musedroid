"""Lightweight ADB bridge with Accessibility UI-Tree (@ref) extraction, file transfer & RAM tuning."""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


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

_PKG_RE = re.compile(r"^[a-zA-Z0-9._-]+$")
_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


def parse_uiautomator_xml(xml_text: str, include_all: bool = False) -> List[Dict[str, Any]]:
    """Prune raw Android uiautomator XML into compact AI-ready interactive @ref nodes."""
    if not xml_text or "<hierarchy" not in xml_text:
        return []
    start = xml_text.find("<hierarchy")
    try:
        root = ET.fromstring(xml_text[start:])
    except ET.ParseError:
        return []

    nodes: List[Dict[str, Any]] = []
    idx = 0
    for elem in root.iter("node"):
        bounds_str = elem.attrib.get("bounds", "")
        m = _BOUNDS_RE.match(bounds_str)
        if not m:
            continue
        x1, y1, x2, y2 = map(int, m.groups())
        if x2 <= x1 or y2 <= y1:
            continue

        text = elem.attrib.get("text", "").strip()
        desc = elem.attrib.get("content-desc", "").strip()
        res_id = elem.attrib.get("resource-id", "").strip()
        short_id = res_id.split("/")[-1] if "/" in res_id else res_id
        cls = elem.attrib.get("class", "").split(".")[-1]
        clickable = elem.attrib.get("clickable") == "true"
        long_clickable = elem.attrib.get("long-clickable") == "true"
        scrollable = elem.attrib.get("scrollable") == "true"
        editable = "EditText" in cls or elem.attrib.get("focusable") == "true" and "Edit" in cls

        interesting = clickable or long_clickable or scrollable or editable or bool(text) or bool(desc)
        if not include_all and not interesting:
            continue

        idx += 1
        nodes.append(
            {
                "ref": f"@e{idx}",
                "text": text[:120],
                "desc": desc[:120],
                "id": short_id[:64],
                "cls": cls[:40],
                "bounds": [x1, y1, x2, y2],
                "cx": (x1 + x2) // 2,
                "cy": (y1 + y2) // 2,
                "clickable": clickable,
                "scrollable": scrollable,
                "editable": editable,
            }
        )
    return nodes


class ADBBridge:
    """Zero-dependency ADB subprocess controller with UI-tree & RAM-crushing helpers."""

    def __init__(self, target: str = "127.0.0.1:5555") -> None:
        self.target = target
        self.adb_bin = shutil.which("adb")
        self._last_ui_nodes: List[Dict[str, Any]] = []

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

    def ensure_connected(self) -> bool:
        if not self.available:
            return False
        if self.is_connected():
            return True
        ok, _ = self.connect()
        return ok and self.is_connected()

    def disconnect(self) -> Tuple[bool, str]:
        ok, out = self._run(["disconnect", self.target], timeout=4.0)
        return ok, str(out)

    def is_connected(self) -> bool:
        ok, out = self._run(["devices"], timeout=4.0)
        if not ok:
            return False
        for line in str(out).splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[0].strip() == self.target and parts[1].strip() == "device":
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

    def set_clipboard(self, text: str) -> Tuple[bool, str]:
        """Attempt to copy UTF-8 text into Android clipboard (Android 10+ `cmd clipboard`)."""
        quoted = shlex.quote(text)
        return self.shell(f"cmd clipboard set-text {quoted}", timeout=5.0)

    def input_text(self, text: str) -> Tuple[bool, str]:
        # Handle non-ASCII / Chinese text gracefully via Android clipboard + Ctrl+V paste
        if any(ord(ch) > 127 for ch in text):
            ok_cb, _ = self.set_clipboard(text)
            if ok_cb:
                self.shell("input keyevent 279")  # KEYCODE_PASTE
                return True, "pasted via clipboard (UTF-8)"
            return False, "Android `input text` 不支持中文/非ASCII，且当前系统不支持 `cmd clipboard`"

        out_chars: List[str] = []
        meta = set("\\&;|'\"()$`!*?<>[]{}~#")
        for ch in text:
            if ch == " ":
                out_chars.append("%s")
            elif ch == "%":
                out_chars.append("\\%")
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
            s_code = str(code)
            if not (s_code.isdigit() or (s_code.upper().startswith("KEYCODE_") and _PKG_RE.match(s_code))):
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

    # -- Accessibility UI Tree (@ref) for AI Agents --
    def dump_ui_tree(self, include_all: bool = False) -> Dict[str, Any]:
        if not self.ensure_connected():
            return {"ok": False, "error": "ADB 未连接", "nodes": []}

        dump_path = "/sdcard/musedroid_ui.xml"
        ok, out = self.shell(f"uiautomator dump --compressed {dump_path}", timeout=12.0)
        if (not ok) or ("could not get idle state" in out.lower()) or ("ERROR" in out):
            # Collapse notification shade & disable animations before one retry
            self.shell("cmd statusbar collapse", timeout=4.0)
            self.shell("settings put global animator_duration_scale 0", timeout=4.0)
            ok, out = self.shell(f"uiautomator dump --compressed {dump_path}", timeout=12.0)

        if not ok or "ERROR" in out:
            return {"ok": False, "error": f"uiautomator dump 失败: {out}", "nodes": []}

        ok_cat, raw_xml = self._run(["exec-out", "cat", dump_path], timeout=8.0, binary=True)
        if not ok_cat or not isinstance(raw_xml, bytes):
            return {"ok": False, "error": "无法读取 UI XML", "nodes": []}

        nodes = parse_uiautomator_xml(
            raw_xml.decode("utf-8", errors="replace"), include_all=include_all
        )
        self._last_ui_nodes = nodes
        return {"ok": True, "count": len(nodes), "nodes": nodes}

    def find_ui_node(
        self,
        ref: Optional[str] = None,
        text: Optional[str] = None,
        res_id: Optional[str] = None,
        refresh: bool = True,
    ) -> Optional[Dict[str, Any]]:
        nodes = self._last_ui_nodes
        if refresh or not nodes:
            dumped = self.dump_ui_tree()
            if dumped.get("ok"):
                nodes = dumped["nodes"]
        if not nodes:
            return None
        if ref:
            target_ref = ref if ref.startswith("@") else f"@{ref}"
            for n in nodes:
                if n["ref"] == target_ref:
                    return n
        if res_id:
            q = res_id.lower()
            for n in nodes:
                if q in (n.get("id") or "").lower():
                    return n
        if text:
            q = text.lower()
            # Exact match first, then substring match
            for n in nodes:
                if (n.get("text") or "").lower() == q or (n.get("desc") or "").lower() == q:
                    return n
            for n in nodes:
                if q in (n.get("text") or "").lower() or q in (n.get("desc") or "").lower():
                    return n
        return None

    # -- APK & Package management --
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
        if not _PKG_RE.match(pkg):
            return False, f"Invalid package name: {pkg}"
        return self.shell(f"monkey -p {pkg} -c android.intent.category.LAUNCHER 1")

    def force_stop(self, pkg: str) -> Tuple[bool, str]:
        if not _PKG_RE.match(pkg):
            return False, f"Invalid package name: {pkg}"
        return self.shell(f"am force-stop {pkg}")

    # -- File transfer & Guest proxy --
    def push_file(self, local_path: Path, remote_dir: str = "/sdcard/Download") -> Tuple[bool, str]:
        remote_target = f"{remote_dir.rstrip('/')}/{local_path.name}"
        ok, out = self._run(["push", str(local_path), remote_target], timeout=60.0)
        return ok, (remote_target if ok else str(out))

    def pull_file_bytes(self, remote_path: str) -> Tuple[bool, bytes | str]:
        # Restrict to safe paths on /sdcard/ or /data/local/tmp/
        if not remote_path.startswith(("/sdcard/", "/storage/emulated/0/", "/data/local/tmp/")):
            return False, "仅允许从 /sdcard/ 或 /data/local/tmp/ 拉取文件"
        return self._run(["exec-out", "cat", remote_path], timeout=30.0, binary=True)

    def set_http_proxy(self, host_port: Optional[str]) -> Tuple[bool, str]:
        if host_port:
            return self.shell(f"settings put global http_proxy {shlex.quote(host_port)}")
        return self.shell("settings put global http_proxy :0")

    def apply_extreme_tuning(
        self, width: int = 360, height: int = 640, dpi: int = 160
    ) -> Dict[str, str]:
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
