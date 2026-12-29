"""Compact SQLite-backed persistent storage for MuseDroid virtual phone."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional


class PhoneStorage:
    """Ultra-compact persistent state store using SQLite incremental auto-vacuum."""

    MAX_LOG_ROWS = 200

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path), check_same_thread=False, timeout=10.0
        )
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        self._seed_defaults()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA page_size = 4096")
            cur.execute("PRAGMA auto_vacuum = INCREMENTAL")
            cur.execute("PRAGMA journal_mode = WAL")
            cur.execute("PRAGMA synchronous = NORMAL")
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS kv_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS notes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    pinned INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sender TEXT NOT NULL,
                    channel TEXT NOT NULL DEFAULT 'inbox',
                    body TEXT NOT NULL,
                    is_read INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS bookmarks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    url TEXT NOT NULL,
                    icon TEXT NOT NULL DEFAULT 'globe',
                    category TEXT NOT NULL DEFAULT 'web',
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS media_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    source_ref TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS alarms (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    label TEXT NOT NULL,
                    time_hhmm TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    days TEXT NOT NULL DEFAULT '每天'
                );

                CREATE TABLE IF NOT EXISTS installed_apps (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    pkg_id TEXT UNIQUE NOT NULL,
                    name TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    launch_target TEXT NOT NULL,
                    icon TEXT NOT NULL DEFAULT 'app',
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    installed_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS activity_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor TEXT NOT NULL,
                    action TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
                """
            )
            self._conn.commit()

    def _seed_defaults(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("SELECT value FROM kv_settings WHERE key = 'seeded'")
            if cur.fetchone():
                return

            now = time.time()
            defaults = {
                "seeded": "1",
                "device_name": "Muse Phone",
                "wallpaper": "aurora-night",
                "active_mode": "virtual",
                "active_app": "home",
                "brightness": "92",
                "volume": "70",
                "wifi": "1",
                "dnd": "0",
                "battery_level": "98",
                "screen_on": "1",
            }
            cur.executemany(
                "INSERT OR REPLACE INTO kv_settings(key, value) VALUES (?, ?)",
                defaults.items(),
            )

            cur.execute(
                """
                INSERT INTO notes(title, body, pinned, created_at, updated_at)
                VALUES (?, ?, 1, ?, ?)
                """,
                (
                    "欢迎使用 MuseDroid",
                    "这是为 Muse 云端电脑打造的双模轻量安卓手机：\n"
                    "1. 日常使用「轻量虚拟手机」模式，仅占 ~25MB 内存、流畅浏览与影音。\n"
                    "2. 需要安装原生 .apk 时，在右侧控制面板或桌面点击「真安卓引擎」按需唤醒，"
                    "闲置后自动冻结以释放 CPU 与运存。",
                    now,
                    now,
                ),
            )

            cur.execute(
                """
                INSERT INTO messages(sender, channel, body, is_read, created_at)
                VALUES (?, 'inbox', ?, 0, ?)
                """,
                (
                    "系统助手",
                    "你好 Muse！你的专属云端安卓手机已就绪。你可以通过浏览器直接点击屏幕，也可以用 musedroid CLI 或 HTTP API 控制我。",
                    now,
                ),
            )

            starter_bookmarks = [
                ("Wikipedia 移动版", "https://en.m.wikipedia.org", "book", "知识"),
                ("Bilibili 移动版", "https://m.bilibili.com", "play", "影音"),
                ("YouTube 移动版", "https://m.youtube.com", "play", "影音"),
                ("Hacker News", "https://news.ycombinator.com", "news", "资讯"),
                ("OpenStreetMap", "https://www.openstreetmap.org", "map", "工具"),
            ]
            cur.executemany(
                """
                INSERT INTO bookmarks(title, url, icon, category, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                [(t, u, i, c, now) for t, u, i, c in starter_bookmarks],
            )

            cur.execute(
                """
                INSERT INTO alarms(label, time_hhmm, enabled, days)
                VALUES ('每日巡检提醒', '09:00', 1, '每天')
                """
            )

            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- Settings --
    def get_settings(self) -> Dict[str, str]:
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM kv_settings").fetchall()
            return {r["key"]: r["value"] for r in rows}

    def set_setting(self, key: str, value: Any) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO kv_settings(key, value) VALUES (?, ?)",
                (str(key), str(value)),
            )
            self._conn.commit()

    # -- Notes --
    def list_notes(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM notes ORDER BY pinned DESC, updated_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def add_note(self, title: str, body: str, pinned: bool = False) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO notes(title, body, pinned, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (title.strip() or "未命名笔记", body, int(bool(pinned)), now, now),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM notes WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            return dict(row)

    def update_note(
        self, note_id: int, title: Optional[str] = None, body: Optional[str] = None, pinned: Optional[bool] = None
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM notes WHERE id = ?", (note_id,)
            ).fetchone()
            if not existing:
                return None
            new_title = title if title is not None else existing["title"]
            new_body = body if body is not None else existing["body"]
            new_pinned = int(bool(pinned)) if pinned is not None else existing["pinned"]
            self._conn.execute(
                "UPDATE notes SET title=?, body=?, pinned=?, updated_at=? WHERE id=?",
                (new_title, new_body, new_pinned, time.time(), note_id),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM notes WHERE id = ?", (note_id,)
            ).fetchone()
            return dict(row)

    def delete_note(self, note_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM notes WHERE id = ?", (note_id,))
            self._conn.commit()
            return cur.rowcount > 0

    # -- Messages / Diary --
    def list_messages(self, channel: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            if channel:
                rows = self._conn.execute(
                    "SELECT * FROM messages WHERE channel = ? ORDER BY created_at ASC",
                    (channel,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM messages ORDER BY created_at ASC"
                ).fetchall()
            return [dict(r) for r in rows]

    def add_message(
        self, sender: str, body: str, channel: str = "inbox"
    ) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO messages(sender, channel, body, is_read, created_at)
                VALUES (?, ?, ?, 0, ?)
                """,
                (sender.strip() or "Muse", channel.strip() or "inbox", body, now),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM messages WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            return dict(row)

    def mark_messages_read(self) -> int:
        with self._lock:
            cur = self._conn.execute("UPDATE messages SET is_read = 1 WHERE is_read = 0")
            self._conn.commit()
            return cur.rowcount

    # -- Bookmarks / PWA shortcuts --
    def list_bookmarks(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM bookmarks ORDER BY id ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def add_bookmark(
        self, title: str, url: str, icon: str = "globe", category: str = "web"
    ) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO bookmarks(title, url, icon, category, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (title.strip() or url, url.strip(), icon, category, now),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM bookmarks WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            return dict(row)

    def delete_bookmark(self, bookmark_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM bookmarks WHERE id = ?", (bookmark_id,)
            )
            self._conn.commit()
            return cur.rowcount > 0

    # -- Media / Gallery --
    def list_media(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM media_items ORDER BY created_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def add_media(
        self,
        title: str,
        kind: str,
        source_type: str,
        source_ref: str,
        size_bytes: int = 0,
    ) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO media_items(title, kind, source_type, source_ref, size_bytes, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (title, kind, source_type, source_ref, int(size_bytes), now),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM media_items WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            return dict(row)

    def delete_media(self, media_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM media_items WHERE id = ?", (media_id,)
            ).fetchone()
            if not row:
                return None
            self._conn.execute("DELETE FROM media_items WHERE id = ?", (media_id,))
            self._conn.commit()
            return dict(row)

    # -- Alarms --
    def list_alarms(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM alarms ORDER BY time_hhmm ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def add_alarm(self, label: str, time_hhmm: str, days: str = "每天") -> Dict[str, Any]:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO alarms(label, time_hhmm, enabled, days) VALUES (?, ?, 1, ?)",
                (label.strip() or "闹钟", time_hhmm.strip(), days),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM alarms WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            return dict(row)

    def toggle_alarm(self, alarm_id: int, enabled: bool) -> Optional[Dict[str, Any]]:
        with self._lock:
            self._conn.execute(
                "UPDATE alarms SET enabled = ? WHERE id = ?", (int(bool(enabled)), alarm_id)
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM alarms WHERE id = ?", (alarm_id,)
            ).fetchone()
            return dict(row) if row else None

    def delete_alarm(self, alarm_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM alarms WHERE id = ?", (alarm_id,))
            self._conn.commit()
            return cur.rowcount > 0

    # -- Installed Apps (PWA / APK records) --
    def list_apps(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM installed_apps ORDER BY installed_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def register_app(
        self,
        pkg_id: str,
        name: str,
        kind: str,
        launch_target: str,
        icon: str = "app",
        size_bytes: int = 0,
    ) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO installed_apps(pkg_id, name, kind, launch_target, icon, size_bytes, installed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (pkg_id, name, kind, launch_target, icon, int(size_bytes), now),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM installed_apps WHERE pkg_id = ?", (pkg_id,)
            ).fetchone()
            return dict(row)

    def remove_app(self, pkg_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM installed_apps WHERE pkg_id = ?", (pkg_id,)
            ).fetchone()
            if not row:
                return None
            self._conn.execute(
                "DELETE FROM installed_apps WHERE pkg_id = ?", (pkg_id,)
            )
            self._conn.commit()
            return dict(row)

    # -- Bounded activity log --
    def log_activity(self, actor: str, action: str, detail: Any = "") -> None:
        text_detail = (
            detail
            if isinstance(detail, str)
            else json.dumps(detail, ensure_ascii=False)[:300]
        )
        with self._lock:
            self._conn.execute(
                "INSERT INTO activity_log(actor, action, detail, created_at) VALUES (?, ?, ?, ?)",
                (actor, action, text_detail, time.time()),
            )
            # Keep log tightly bounded so SQLite stays tiny
            self._conn.execute(
                """
                DELETE FROM activity_log WHERE id NOT IN (
                    SELECT id FROM activity_log ORDER BY id DESC LIMIT ?
                )
                """,
                (self.MAX_LOG_ROWS,),
            )
            self._conn.commit()

    def list_activity(self, limit: int = 40) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM activity_log ORDER BY id DESC LIMIT ?",
                (min(limit, self.MAX_LOG_ROWS),),
            ).fetchall()
            return [dict(r) for r in rows]

    def _db_total_bytes(self) -> int:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.db_path) + suffix)
            if p.exists():
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
        return total

    def compact(self) -> Dict[str, int]:
        before = self._db_total_bytes()
        with self._lock:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self._conn.execute("PRAGMA incremental_vacuum")
            self._conn.execute("VACUUM")
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        after = self._db_total_bytes()
        return {
            "before_bytes": before,
            "after_bytes": after,
            "saved_bytes": max(0, before - after),
        }
