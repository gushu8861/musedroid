"""Dual-Mode Phone Controller: Ultra-Light Virtual Android OS + On-Demand Real Android Engine."""

from __future__ import annotations

import base64
import re
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse

from . import __version__
from .config import (
    PROFILES,
    VALID_BACKENDS,
    VALID_DISK_BUSES,
    VALID_VGA_MODES,
    MuseDroidConfig,
)
from .engine import AndroidMicroEngine
from .probe import get_disk_summary, get_process_rss_mb
from .storage import PhoneStorage

EventCallback = Callable[[str, Dict[str, Any]], None]

BUILTIN_APPS = [
    {"id": "android-engine", "name": "真安卓引擎", "icon": "android", "color": "#22c55e", "badge": "APK"},
    {"id": "browser", "name": "浏览器", "icon": "globe", "color": "#38bdf8"},
    {"id": "video", "name": "影院观看", "icon": "play", "color": "#f43f5e"},
    {"id": "notes", "name": "备忘录", "icon": "note", "color": "#f59e0b"},
    {"id": "messages", "name": "消息/日记", "icon": "chat", "color": "#8b5cf6"},
    {"id": "gallery", "name": "相册媒体", "icon": "image", "color": "#ec4899"},
    {"id": "apps", "name": "应用管理", "icon": "grid", "color": "#14b8a6"},
    {"id": "clock", "name": "时钟闹钟", "icon": "clock", "color": "#6366f1"},
    {"id": "calculator", "name": "计算器", "icon": "calc", "color": "#64748b"},
    {"id": "settings", "name": "手机设置", "icon": "gear", "color": "#475569"},
]


def _safe_filename(name: str, fallback: str = "file.bin") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._\-\u4e00-\u9fff]+", "_", name.strip())
    return cleaned[:96] or fallback


def sanitize_url(url: str, allow_relative_media: bool = False) -> str:
    """Strictly allow only safe http(s) URLs (and optionally /media/*), preventing XSS/CRLF."""
    raw = (url or "").strip()
    if not raw:
        return ""
    if any(c in raw for c in ("\r", "\n", "\x00")):
        raise ValueError("URL contains forbidden control characters")
    if allow_relative_media and raw.startswith("/media/") and ".." not in raw:
        return raw
    if raw.startswith("//"):
        raise ValueError("Protocol-relative URLs are not allowed")
    parsed = urlparse(raw)
    if parsed.scheme:
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"Unsupported or invalid URL: {raw[:50]}")
        return raw
    candidate = "https://" + raw
    p2 = urlparse(candidate)
    if not p2.netloc or "." not in p2.hostname if p2.hostname else True:
        # Still permit localhost or hostname without dot if explicit http:// was given above
        if not p2.hostname:
            raise ValueError(f"Invalid URL host: {raw[:50]}")
    return candidate


class PhoneController:
    """Unified state machine coordinating the Virtual Phone OS and Real Android Micro-Engine."""

    def __init__(self, config: MuseDroidConfig) -> None:
        self.config = config
        self.storage = PhoneStorage(config.db_path)
        self.engine = AndroidMicroEngine(
            config, on_state_change=lambda reason: self._notify_state(reason)
        )
        self._lock = threading.RLock()
        self._event_listeners: List[EventCallback] = []
        self._started_at = time.time()
        self._state_rev = 1
        self._disk_cache: Tuple[float, Dict[str, float]] = (0.0, {})

        settings = self.storage.get_settings()
        self.active_mode: str = settings.get("active_mode", "virtual")
        self.active_app: str = settings.get("active_app", "home")
        self.browser_url: str = "https://en.m.wikipedia.org"
        self.video_url: str = ""
        self.video_title: str = ""
        self.toast_message: Optional[Dict[str, Any]] = None

    def close(self) -> None:
        self.engine.stop_watchdog()
        self.engine.stop()
        self.storage.close()

    def invalidate_disk_cache(self) -> None:
        self._disk_cache = (0.0, {})

    def _get_disk_summary_cached(self) -> Dict[str, float]:
        now = time.time()
        if self._disk_cache[1] and (now - self._disk_cache[0]) < 5.0:
            return dict(self._disk_cache[1])
        summary = get_disk_summary(self.config.home_dir)
        self._disk_cache = (now, summary)
        return dict(summary)

    def add_event_listener(self, cb: EventCallback) -> None:
        with self._lock:
            if cb not in self._event_listeners:
                self._event_listeners.append(cb)

    def remove_event_listener(self, cb: EventCallback) -> None:
        with self._lock:
            if cb in self._event_listeners:
                self._event_listeners.remove(cb)

    def emit(self, event: str, payload: Dict[str, Any]) -> None:
        with self._lock:
            listeners = list(self._event_listeners)
        for cb in listeners:
            try:
                cb(event, payload)
            except Exception:
                pass

    def _notify_state(self, reason: str = "update") -> None:
        with self._lock:
            self._state_rev += 1
        self.emit("state", {"reason": reason, "state": self.get_full_state()})

    def push_toast(self, text: str, level: str = "info") -> None:
        self.toast_message = {"text": text, "level": level, "ts": time.time()}
        self.emit("toast", self.toast_message)

    # -- Telemetry & snapshots --
    def get_telemetry(self, eng_status: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        daemon_rss = get_process_rss_mb()
        eng = eng_status if eng_status is not None else self.engine.status()
        disk = self._get_disk_summary_cached()
        return {
            "daemon_rss_mb": daemon_rss,
            "guest_rss_mb": eng["guest_rss_mb"],
            "total_rss_mb": round(daemon_rss + eng["guest_rss_mb"], 2),
            "disk": disk,
            "uptime_sec": round(time.time() - self._started_at, 1),
            "host_ram_total_mb": self.engine.caps.ram_total_mb,
            "host_ram_available_mb": self.engine.caps.ram_available_mb,
            "cgroup_ram_limit_mb": self.engine.caps.cgroup_ram_limit_mb,
            "host_disk_free_mb": self.engine.caps.disk_free_mb,
            "engine_state": eng["state"],
            "engine_idle_sec": eng["idle_sec"],
            "engine_idle_freeze_sec": eng["idle_freeze_sec"],
            "engine_freeze_count": eng["freeze_count"],
            "state_rev": self._state_rev,
        }

    def get_muse_brief(self) -> Dict[str, Any]:
        """Compact, low-token summary crafted specifically for Meta Muse AI agent context."""
        eng = self.engine.status()
        tel = self.get_telemetry(eng_status=eng)
        notes = self.storage.list_notes()
        msgs = self.storage.list_messages()
        unread = [m for m in msgs if not m["is_read"]]
        return {
            "mode": self.active_mode,
            "active_app": self.active_app,
            "browser_url": self.browser_url if self.active_app == "browser" else "",
            "video_url": self.video_url if self.active_app == "video" else "",
            "ram_mb": tel["total_rss_mb"],
            "disk_mb": tel["disk"]["total_mb"],
            "engine": {
                "state": eng["state"],
                "backend": eng["active_backend"] or eng["resolved_backend"],
                "rfb_connected": eng["rfb_connected"],
                "size": eng["rfb_size"],
            },
            "unread_count": len(unread),
            "latest_messages": [
                {"sender": m["sender"], "body": m["body"][:120]} for m in msgs[-3:]
            ],
            "notes_count": len(notes),
            "recent_notes": [
                {"id": n["id"], "title": n["title"]} for n in notes[:3]
            ],
        }

    def get_full_state(self) -> Dict[str, Any]:
        settings = self.storage.get_settings()
        messages = self.storage.list_messages()
        unread = sum(1 for m in messages if not m["is_read"])
        eng = self.engine.status()  # Single call (no duplicate qemu-img overhead!)
        return {
            "version": __version__,
            "state_rev": self._state_rev,
            "mode": self.active_mode,
            "active_app": self.active_app,
            "browser_url": self.browser_url,
            "video_url": self.video_url,
            "video_title": self.video_title,
            "settings": settings,
            "unread_messages": unread,
            "builtin_apps": BUILTIN_APPS,
            "installed_apps": self.storage.list_apps(),
            "notes": self.storage.list_notes(),
            "messages": messages[-50:],
            "bookmarks": self.storage.list_bookmarks(),
            "media": self.storage.list_media(),
            "alarms": self.storage.list_alarms(),
            "activity": self.storage.list_activity(25),
            "engine": eng,
            "capabilities": self.engine.caps.to_dict(),
            "telemetry": self.get_telemetry(eng_status=eng),
            "config": self.config.to_dict(),
            "profiles": {k: asdict(v) for k, v in PROFILES.items()},
        }

    # -- Navigation & mode --
    def switch_mode(self, mode: str, actor: str = "user") -> Dict[str, Any]:
        if mode not in ("virtual", "android"):
            return {"ok": False, "error": "mode must be 'virtual' or 'android'"}
        with self._lock:
            self.active_mode = mode
            if mode == "android":
                self.active_app = "android-engine"
                self.engine.touch_activity(auto_wake=True)
            elif self.active_app == "android-engine":
                self.active_app = "home"
            self.storage.set_setting("active_mode", self.active_mode)
            self.storage.set_setting("active_app", self.active_app)
            self.storage.log_activity(actor, "switch_mode", mode)
        self._notify_state("mode")
        return {"ok": True, "mode": self.active_mode, "active_app": self.active_app}

    def open_app(
        self,
        app_id: str,
        url: Optional[str] = None,
        title: Optional[str] = None,
        actor: str = "user",
    ) -> Dict[str, Any]:
        safe_url = ""
        if url:
            safe_url = sanitize_url(url, allow_relative_media=(app_id == "video"))
        with self._lock:
            self.active_app = app_id or "home"
            if app_id == "android-engine":
                self.active_mode = "android"
                self.engine.touch_activity(auto_wake=True)
            else:
                self.active_mode = "virtual"
            if app_id == "browser" and safe_url:
                self.browser_url = safe_url
            if app_id == "video" and safe_url:
                self.video_url = safe_url
                self.video_title = (title or safe_url).strip()
            self.storage.set_setting("active_mode", self.active_mode)
            self.storage.set_setting("active_app", self.active_app)
            self.storage.log_activity(
                actor, "open_app", {"app": self.active_app, "url": safe_url}
            )
        self._notify_state("open_app")
        return {
            "ok": True,
            "mode": self.active_mode,
            "active_app": self.active_app,
            "browser_url": self.browser_url,
            "video_url": self.video_url,
        }

    def update_settings(self, updates: Dict[str, Any], actor: str = "user") -> Dict[str, Any]:
        changed_config = False
        if "profile_name" in updates and updates["profile_name"] in PROFILES:
            self.config.profile_name = updates["profile_name"]
            self.engine.rfb.fps = self.config.profile.fps
            changed_config = True
        if "preferred_backend" in updates and str(updates["preferred_backend"]) in VALID_BACKENDS:
            self.config.preferred_backend = str(updates["preferred_backend"])
            changed_config = True
        if "vga_mode" in updates and str(updates["vga_mode"]) in VALID_VGA_MODES:
            self.config.vga_mode = str(updates["vga_mode"])
            changed_config = True
        if "disk_bus" in updates and str(updates["disk_bus"]) in VALID_DISK_BUSES:
            self.config.disk_bus = str(updates["disk_bus"])
            changed_config = True
        if "remote_adb_target" in updates:
            self.config.remote_adb_target = str(updates["remote_adb_target"]).strip()
            if self.config.remote_adb_target:
                self.engine.adb.target = self.config.remote_adb_target
            changed_config = True
        if "base_image_path" in updates:
            self.config.base_image_path = str(updates["base_image_path"]).strip()
            changed_config = True
        if "iso_path" in updates:
            self.config.iso_path = str(updates["iso_path"]).strip()
            changed_config = True
        if "guest_proxy_relay" in updates:
            self.config.guest_proxy_relay = bool(updates["guest_proxy_relay"])
            changed_config = True
        if changed_config:
            self.config.save()

        allowed_phone_keys = {
            "device_name",
            "wallpaper",
            "brightness",
            "volume",
            "wifi",
            "dnd",
            "screen_on",
        }
        for k, v in updates.items():
            if k in allowed_phone_keys:
                self.storage.set_setting(k, v)

        self.storage.log_activity(actor, "update_settings", list(updates.keys()))
        self._notify_state("settings")
        return {"ok": True, "config": self.config.to_dict(), "settings": self.storage.get_settings()}

    # -- Virtual apps operations --
    def add_note(self, title: str, body: str, pinned: bool = False, actor: str = "user") -> Dict[str, Any]:
        item = self.storage.add_note(title, body, pinned)
        self.storage.log_activity(actor, "add_note", item["title"])
        self._notify_state("notes")
        return item

    def update_note(
        self, note_id: int, title: Optional[str] = None, body: Optional[str] = None, pinned: Optional[bool] = None
    ) -> Optional[Dict[str, Any]]:
        item = self.storage.update_note(note_id, title, body, pinned)
        if item:
            self._notify_state("notes")
        return item

    def delete_note(self, note_id: int) -> bool:
        ok = self.storage.delete_note(note_id)
        if ok:
            self._notify_state("notes")
        return ok

    def send_message(self, sender: str, body: str, channel: str = "inbox", actor: str = "user") -> Dict[str, Any]:
        item = self.storage.add_message(sender, body, channel)
        self.storage.log_activity(actor, "send_message", f"{sender}: {body[:40]}")
        self._notify_state("messages")
        return item

    def add_bookmark(self, title: str, url: str, icon: str = "globe", category: str = "web") -> Dict[str, Any]:
        safe_url = sanitize_url(url)
        item = self.storage.add_bookmark(title, safe_url, icon, category)
        self._notify_state("bookmarks")
        return item

    def delete_bookmark(self, bookmark_id: int) -> bool:
        ok = self.storage.delete_bookmark(bookmark_id)
        if ok:
            self._notify_state("bookmarks")
        return ok

    def register_saved_media(
        self, title: str, kind: str, saved_path: Path, size_bytes: int, actor: str = "user"
    ) -> Dict[str, Any]:
        item = self.storage.add_media(
            title or saved_path.name, kind, "local", f"/media/{saved_path.name}", size_bytes
        )
        self.invalidate_disk_cache()
        self.storage.log_activity(actor, "add_media", item["title"])
        self._notify_state("media")
        return item

    def add_media(
        self,
        title: str,
        kind: str,
        url: Optional[str] = None,
        filename: Optional[str] = None,
        content_b64: Optional[str] = None,
        actor: str = "user",
    ) -> Dict[str, Any]:
        if content_b64 and filename:
            raw = base64.b64decode(content_b64, validate=True)
            safe_name = f"{int(time.time())}_{_safe_filename(filename, 'media.bin')}"
            target = self.config.media_dir / safe_name
            target.write_bytes(raw)
            return self.register_saved_media(title or filename, kind, target, len(raw), actor=actor)
        elif url:
            safe_url = sanitize_url(url, allow_relative_media=True)
            item = self.storage.add_media(title or safe_url, kind, "url", safe_url, 0)
            self.storage.log_activity(actor, "add_media", item["title"])
            self._notify_state("media")
            return item
        else:
            raise ValueError("Provide either url or (filename + content_b64)")

    def delete_media(self, media_id: int) -> bool:
        removed = self.storage.delete_media(media_id)
        if not removed:
            return False
        if removed["source_type"] == "local" and removed["source_ref"].startswith("/media/"):
            fname = removed["source_ref"].split("/media/", 1)[1]
            fpath = self.config.media_dir / Path(fname).name
            if fpath.exists():
                try:
                    fpath.unlink()
                except OSError:
                    pass
        self.invalidate_disk_cache()
        self._notify_state("media")
        return True

    def add_alarm(self, label: str, time_hhmm: str, days: str = "每天") -> Dict[str, Any]:
        item = self.storage.add_alarm(label, time_hhmm, days)
        self._notify_state("alarms")
        return item

    def toggle_alarm(self, alarm_id: int, enabled: bool) -> Optional[Dict[str, Any]]:
        item = self.storage.toggle_alarm(alarm_id, enabled)
        if item:
            self._notify_state("alarms")
        return item

    def delete_alarm(self, alarm_id: int) -> bool:
        ok = self.storage.delete_alarm(alarm_id)
        if ok:
            self._notify_state("alarms")
        return ok

    def install_pwa(self, name: str, url: str, icon: str = "app") -> Dict[str, Any]:
        safe_url = sanitize_url(url)
        slug = re.sub(r"[^a-z0-9]+", ".", name.lower()).strip(".") or str(int(time.time()))
        pkg_id = f"pwa.{slug}"
        app = self.storage.register_app(pkg_id, name, "pwa", safe_url, icon, 0)
        self._notify_state("apps")
        return app

    def register_saved_apk(self, apk_path: Path, size_bytes: int, actor: str = "user") -> Dict[str, Any]:
        safe = apk_path.name
        pkg_id = f"apk.{safe[:-4]}" if safe.lower().endswith(".apk") else f"apk.{safe}"
        app = self.storage.register_app(
            pkg_id, safe[:-4] if safe.lower().endswith(".apk") else safe, "apk", str(apk_path), "android", size_bytes
        )
        adb_result = {"installed": False, "message": "已保存至 APK 仓库；启动真安卓引擎连接 ADB 后可一键推送安装。"}
        # Never stall attempting ADB push during demo-rfb mode or when ADB isn't actually connected!
        if (
            self.engine.state in ("running", "frozen")
            and self.engine.active_backend not in ("demo-rfb", "virtual-desktop", "")
            and self.engine.adb.available
            and self.engine.adb.is_connected()
        ):
            self.engine.touch_activity(auto_wake=True)
            ok, msg = self.engine.adb.install_apk(apk_path)
            adb_result = {"installed": ok, "message": msg}
        self.invalidate_disk_cache()
        self.storage.log_activity(actor, "install_apk", safe)
        self._notify_state("apps")
        return {"ok": True, "app": app, "adb": adb_result}

    def upload_and_install_apk(
        self, filename: str, raw_bytes: bytes, actor: str = "user"
    ) -> Dict[str, Any]:
        safe = _safe_filename(filename, "app.apk")
        if not safe.lower().endswith(".apk"):
            safe += ".apk"
        apk_path = self.config.apks_dir / safe
        apk_path.write_bytes(raw_bytes)
        return self.register_saved_apk(apk_path, len(raw_bytes), actor=actor)

    def remove_app(self, pkg_id: str) -> bool:
        removed = self.storage.remove_app(pkg_id)
        if not removed:
            return False
        if removed.get("kind") == "apk" and removed.get("launch_target"):
            try:
                apk_path = Path(removed["launch_target"]).resolve()
                if apk_path.parent == self.config.apks_dir.resolve() and apk_path.exists():
                    apk_path.unlink()
            except OSError:
                pass
        self.invalidate_disk_cache()
        self._notify_state("apps")
        return True

    def optimize_all(self, actor: str = "user") -> Dict[str, Any]:
        db_res = self.storage.compact()
        img_res: Dict[str, Any] = {"skipped": True, "reason": "engine running or no overlay"}
        if self.engine.state == "stopped" and self.config.overlay_image.exists():
            img_res = self.engine.compact_images()
        adb_res: Dict[str, Any] = {}
        if (
            self.engine.state == "running"
            and self.engine.active_backend != "demo-rfb"
            and self.engine.adb.available
            and self.engine.adb.is_connected()
        ):
            prof = self.config.profile
            adb_res = self.engine.adb.apply_extreme_tuning(prof.width, prof.height, prof.dpi)
        self.invalidate_disk_cache()
        self.storage.log_activity(actor, "optimize_all", {"db": db_res, "img": img_res})
        self._notify_state("optimize")
        return {
            "ok": True,
            "sqlite": db_res,
            "qcow2": img_res,
            "adb_tuning": adb_res,
            "telemetry": self.get_telemetry(),
        }
