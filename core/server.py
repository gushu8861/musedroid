"""Zero-dependency Threaded HTTP + RFC 6455 WebSocket Server for MuseDroid."""

from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import socket
import struct
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Set, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from .phone_os import PhoneController

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
WEB_DIR = Path(__file__).resolve().parent.parent / "web"


def ws_encode_frame(payload: bytes, opcode: int = 1) -> bytes:
    """Encode a server->client RFC 6455 WebSocket frame (unmasked)."""
    first_byte = 0x80 | (opcode & 0x0F)
    length = len(payload)
    if length < 126:
        header = struct.pack("!BB", first_byte, length)
    elif length < 65536:
        header = struct.pack("!BBH", first_byte, 126, length)
    else:
        header = struct.pack("!BBQ", first_byte, 127, length)
    return header + payload


def ws_recv_frame(sock: socket.socket) -> Optional[Tuple[int, bytes]]:
    """Read one RFC 6455 frame from a client socket. Returns (opcode, payload) or None on EOF."""
    def _exact(n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise EOFError()
            buf.extend(chunk)
        return bytes(buf)

    try:
        hdr = _exact(2)
    except (EOFError, OSError, socket.timeout):
        return None

    opcode = hdr[0] & 0x0F
    masked = bool(hdr[1] & 0x80)
    length = hdr[1] & 0x7F
    if length == 126:
        length = struct.unpack("!H", _exact(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _exact(8))[0]

    mask_key = _exact(4) if masked else b""
    data = bytearray(_exact(length)) if length > 0 else bytearray()
    if masked and length > 0:
        for i in range(length):
            data[i] ^= mask_key[i & 3]
    return opcode, bytes(data)


def pack_screen_rect_packet(
    fb_w: int, fb_h: int, rx: int, ry: int, rw: int, rh: int, zlib_rgbx: bytes
) -> bytes:
    """Pack a dirty-rect frame packet for the browser Canvas decoder."""
    return (
        struct.pack("!2sBBHHHHHH", b"MD", 1, 0, fb_w, fb_h, rx, ry, rw, rh) + zlib_rgbx
    )


def pack_screen_png_packet(fb_w: int, fb_h: int, png_bytes: bytes) -> bytes:
    return (
        struct.pack("!2sBBHHHHHH", b"MD", 2, 0, fb_w, fb_h, 0, 0, fb_w, fb_h) + png_bytes
    )


class WSClient:
    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self._lock = threading.Lock()
        self.alive = True

    def send_text(self, text: str) -> bool:
        return self._send_raw(ws_encode_frame(text.encode("utf-8"), opcode=1))

    def send_binary(self, data: bytes) -> bool:
        return self._send_raw(ws_encode_frame(data, opcode=2))

    def send_json(self, obj: Dict[str, Any]) -> bool:
        return self.send_text(json.dumps(obj, ensure_ascii=False))

    def send_pong(self, payload: bytes) -> bool:
        return self._send_raw(ws_encode_frame(payload, opcode=0xA))

    def _send_raw(self, frame: bytes) -> bool:
        if not self.alive:
            return False
        try:
            with self._lock:
                self.sock.sendall(frame)
            return True
        except OSError:
            self.alive = False
            return False

    def close(self) -> None:
        self.alive = False
        try:
            self.sock.close()
        except OSError:
            pass


class MuseDroidHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: Tuple[str, int], controller: PhoneController) -> None:
        self.controller = controller
        self._ws_lock = threading.Lock()
        self._ws_clients: Set[WSClient] = set()
        self._adb_stream_stop = threading.Event()
        super().__init__(server_address, MuseDroidHandler)

        controller.add_event_listener(self._on_phone_event)
        controller.engine.rfb.add_listener(self._on_rfb_rect)
        self._adb_stream_thread = threading.Thread(
            target=self._adb_poll_loop, name="musedroid-adb-stream", daemon=True
        )
        self._adb_stream_thread.start()

    def register_ws(self, client: WSClient) -> None:
        with self._ws_lock:
            self._ws_clients.add(client)
            self.controller.engine.active_viewers = len(self._ws_clients)

    def unregister_ws(self, client: WSClient) -> None:
        with self._ws_lock:
            self._ws_clients.discard(client)
            self.controller.engine.active_viewers = len(self._ws_clients)
        client.close()

    def broadcast_json(self, obj: Dict[str, Any]) -> None:
        data = json.dumps(obj, ensure_ascii=False)
        with self._ws_lock:
            clients = list(self._ws_clients)
        dead = [c for c in clients if not c.send_text(data)]
        for c in dead:
            self.unregister_ws(c)

    def broadcast_binary(self, payload: bytes) -> None:
        with self._ws_lock:
            clients = list(self._ws_clients)
        if not clients:
            return
        dead = [c for c in clients if not c.send_binary(payload)]
        for c in dead:
            self.unregister_ws(c)

    def _on_phone_event(self, event: str, payload: Dict[str, Any]) -> None:
        self.broadcast_json({"type": event, "payload": payload})

    def _on_rfb_rect(
        self, fb_w: int, fb_h: int, rx: int, ry: int, rw: int, rh: int, zdata: bytes
    ) -> None:
        pkt = pack_screen_rect_packet(fb_w, fb_h, rx, ry, rw, rh, zdata)
        self.broadcast_binary(pkt)

    def _adb_poll_loop(self) -> None:
        """Fallback streamer for Redroid / Remote-ADB backends that don't expose VNC."""
        while not self._adb_stream_stop.wait(0.8):
            with self._ws_lock:
                has_clients = bool(self._ws_clients)
            eng = self.controller.engine
            if (
                not has_clients
                or eng.state != "running"
                or eng.rfb.connected
                or eng.active_backend not in ("redroid", "remote-adb")
            ):
                continue
            png = eng.adb.screencap_png()
            if png:
                prof = self.controller.config.profile
                self.broadcast_binary(pack_screen_png_packet(prof.width, prof.height, png))

    def shutdown_clean(self) -> None:
        self._adb_stream_stop.set()
        with self._ws_lock:
            clients = list(self._ws_clients)
            self._ws_clients.clear()
        for c in clients:
            c.close()
        self.shutdown()
        self.server_close()


class MuseDroidHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: MuseDroidHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        # Keep stdout ultra-clean and prevent log spam in cloud containers
        pass

    @property
    def ctrl(self) -> PhoneController:
        return self.server.controller

    def _read_json_body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        if length > 64 * 1024 * 1024:
            raise ValueError("Request body too large (max 64MB)")
        raw = self.rfile.read(length)
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def _send_json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(
        self, data: bytes, content_type: str, status: int = 200, extra_headers: Optional[Dict[str, str]] = None
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _serve_file(self, fpath: Path, allow_range: bool = False) -> None:
        if not fpath.exists() or not fpath.is_file():
            self._send_json({"error": "Not found"}, 404)
            return
        mime, _ = mimetypes.guess_type(str(fpath))
        ctype = mime or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"

        size = fpath.stat().st_size
        range_hdr = self.headers.get("Range") if allow_range else None
        if range_hdr and range_hdr.startswith("bytes="):
            spec = range_hdr[6:].split(",")[0]
            start_s, _, end_s = spec.partition("-")
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else size - 1
            end = min(end, size - 1)
            if start > end or start < 0:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            chunk_len = end - start + 1
            with open(fpath, "rb") as fp:
                fp.seek(start)
                chunk = fp.read(chunk_len)
            self._send_bytes(
                chunk,
                ctype,
                status=206,
                extra_headers={
                    "Accept-Ranges": "bytes",
                    "Content-Range": f"bytes {start}-{end}/{size}",
                },
            )
            return

        data = fpath.read_bytes()
        extra = {"Accept-Ranges": "bytes"} if allow_range else {"Cache-Control": "no-cache"}
        self._send_bytes(data, ctype, status=200, extra_headers=extra)

    # -- WebSocket upgrade --
    def _handle_websocket(self) -> None:
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            self._send_json({"error": "Missing Sec-WebSocket-Key"}, 400)
            return
        accept = base64.b64encode(
            hashlib.sha1((key.strip() + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")

        resp = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        )
        self.connection.sendall(resp.encode("ascii"))
        self.connection.settimeout(None)

        client = WSClient(self.connection)
        self.server.register_ws(client)
        try:
            # Send initial state snapshot & full RFB frame if connected
            client.send_json({"type": "state", "payload": {"reason": "init", "state": self.ctrl.get_full_state()}})
            full = self.ctrl.engine.rfb.get_full_frame_packet()
            if full:
                client.send_binary(pack_screen_rect_packet(*full))

            while client.alive:
                frame = ws_recv_frame(self.connection)
                if frame is None:
                    break
                opcode, payload = frame
                if opcode == 0x8:  # Close
                    break
                elif opcode == 0x9:  # Ping
                    client.send_pong(payload)
                elif opcode == 0x1:  # Text JSON command
                    self._handle_ws_command(client, payload.decode("utf-8", errors="replace"))
        finally:
            self.server.unregister_ws(client)

    def _handle_ws_command(self, client: WSClient, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        mtype = msg.get("type")
        if mtype == "ping":
            client.send_json({"type": "pong", "ts": time.time()})
        elif mtype == "pointer":
            self.ctrl.engine.send_pointer(
                int(msg.get("x", 0)), int(msg.get("y", 0)), int(msg.get("buttons", 0))
            )
        elif mtype == "key":
            self.ctrl.engine.send_key(str(msg.get("key", "")), msg.get("down"))
        elif mtype == "request_full_frame":
            full = self.ctrl.engine.rfb.get_full_frame_packet()
            if full:
                client.send_binary(pack_screen_rect_packet(*full))
            else:
                png = self.ctrl.engine.get_screenshot_png()
                if png:
                    prof = self.ctrl.config.profile
                    client.send_binary(pack_screen_png_packet(prof.width, prof.height, png))

    # -- HTTP routing --
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/ws" and self.headers.get("Upgrade", "").lower() == "websocket":
            self._handle_websocket()
            return

        if path in ("/", "/index.html"):
            self._serve_file(WEB_DIR / "index.html")
            return
        if path in ("/style.css", "/app.js"):
            self._serve_file(WEB_DIR / path.lstrip("/"))
            return
        if path.startswith("/media/"):
            fname = Path(unquote(path[len("/media/"):])).name
            self._serve_file(self.ctrl.config.media_dir / fname, allow_range=True)
            return

        if path == "/api/health":
            self._send_json({"ok": True, "ts": time.time(), "mode": self.ctrl.active_mode})
            return
        if path == "/api/state":
            self._send_json(self.ctrl.get_full_state())
            return
        if path == "/api/probe":
            self._send_json(self.ctrl.engine.refresh_capabilities().to_dict())
            return
        if path == "/api/notes":
            self._send_json({"notes": self.ctrl.storage.list_notes()})
            return
        if path == "/api/messages":
            qs = parse_qs(parsed.query)
            ch = qs.get("channel", [None])[0]
            self._send_json({"messages": self.ctrl.storage.list_messages(ch)})
            return
        if path == "/api/bookmarks":
            self._send_json({"bookmarks": self.ctrl.storage.list_bookmarks()})
            return
        if path == "/api/media":
            self._send_json({"media": self.ctrl.storage.list_media()})
            return
        if path == "/api/alarms":
            self._send_json({"alarms": self.ctrl.storage.list_alarms()})
            return
        if path == "/api/apps":
            self._send_json({"apps": self.ctrl.storage.list_apps()})
            return
        if path == "/api/activity":
            self._send_json({"activity": self.ctrl.storage.list_activity()})
            return
        if path == "/api/engine/status":
            self._send_json(self.ctrl.engine.status())
            return
        if path == "/api/engine/screen.png":
            png = self.ctrl.engine.get_screenshot_png()
            if not png:
                self._send_json({"ok": False, "error": "No active Android framebuffer"}, 404)
                return
            self._send_bytes(png, "image/png", extra_headers={"Cache-Control": "no-store"})
            return

        self._send_json({"error": f"Unknown endpoint: {path}"}, 404)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json({"ok": False, "error": f"Invalid JSON: {exc}"}, 400)
            return

        actor = str(body.get("actor", "user"))

        if path == "/api/mode":
            res = self.ctrl.switch_mode(str(body.get("mode", "virtual")), actor=actor)
            self._send_json(res, 200 if res.get("ok") else 400)
            return
        if path == "/api/app/open":
            res = self.ctrl.open_app(
                str(body.get("app", "home")),
                url=body.get("url"),
                title=body.get("title"),
                actor=actor,
            )
            self._send_json(res)
            return
        if path == "/api/settings":
            self._send_json(self.ctrl.update_settings(body, actor=actor))
            return

        # Notes
        if path == "/api/notes":
            item = self.ctrl.add_note(
                str(body.get("title", "")),
                str(body.get("body", "")),
                bool(body.get("pinned", False)),
                actor=actor,
            )
            self._send_json({"ok": True, "note": item}, 201)
            return

        # Messages
        if path == "/api/messages":
            item = self.ctrl.send_message(
                str(body.get("sender", "Muse")),
                str(body.get("body", "")),
                str(body.get("channel", "inbox")),
                actor=actor,
            )
            self._send_json({"ok": True, "message": item}, 201)
            return
        if path == "/api/messages/read":
            count = self.ctrl.storage.mark_messages_read()
            self.ctrl._notify_state("messages_read")
            self._send_json({"ok": True, "marked": count})
            return

        # Bookmarks
        if path == "/api/bookmarks":
            item = self.ctrl.add_bookmark(
                str(body.get("title", "")),
                str(body.get("url", "")),
                str(body.get("icon", "globe")),
                str(body.get("category", "web")),
            )
            self._send_json({"ok": True, "bookmark": item}, 201)
            return

        # Media
        if path == "/api/media":
            try:
                item = self.ctrl.add_media(
                    title=str(body.get("title", "")),
                    kind=str(body.get("kind", "video")),
                    url=body.get("url"),
                    filename=body.get("filename"),
                    content_b64=body.get("content_b64"),
                    actor=actor,
                )
                self._send_json({"ok": True, "media": item}, 201)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
            return

        # Alarms
        if path == "/api/alarms":
            item = self.ctrl.add_alarm(
                str(body.get("label", "闹钟")),
                str(body.get("time_hhmm", "08:00")),
                str(body.get("days", "每天")),
            )
            self._send_json({"ok": True, "alarm": item}, 201)
            return

        # Apps (PWA or APK)
        if path == "/api/apps/pwa":
            app = self.ctrl.install_pwa(
                str(body.get("name", "Web App")),
                str(body.get("url", "")),
                str(body.get("icon", "globe")),
            )
            self._send_json({"ok": True, "app": app}, 201)
            return
        if path == "/api/apps/apk":
            b64 = body.get("content_b64")
            fname = str(body.get("filename", "app.apk"))
            if not b64:
                self._send_json({"ok": False, "error": "Missing content_b64"}, 400)
                return
            res = self.ctrl.upload_and_install_apk(fname, base64.b64decode(b64), actor=actor)
            self._send_json(res, 201)
            return

        # Real Android micro-engine control
        if path == "/api/engine/start":
            res = self.ctrl.engine.start(body.get("backend"))
            self.ctrl.storage.log_activity(actor, "engine_start", res.get("backend", res.get("error", "")))
            if res.get("ok"):
                self.ctrl.active_mode = "android"
                self.ctrl.active_app = "android-engine"
            self.ctrl._notify_state("engine_start")
            self._send_json(res, 200 if res.get("ok") else 400)
            return
        if path == "/api/engine/stop":
            res = self.ctrl.engine.stop()
            self.ctrl.storage.log_activity(actor, "engine_stop", "stopped")
            self.ctrl._notify_state("engine_stop")
            self._send_json(res)
            return
        if path == "/api/engine/freeze":
            res = self.ctrl.engine.freeze(reason=str(body.get("reason", actor)))
            self.ctrl.storage.log_activity(actor, "engine_freeze", res)
            self.ctrl._notify_state("engine_freeze")
            self._send_json(res, 200 if res.get("ok") else 400)
            return
        if path == "/api/engine/wake":
            res = self.ctrl.engine.wake()
            self.ctrl.storage.log_activity(actor, "engine_wake", res)
            self.ctrl._notify_state("engine_wake")
            self._send_json(res, 200 if res.get("ok") else 400)
            return
        if path == "/api/engine/attach-vnc":
            res = self.ctrl.engine.attach_external_vnc(
                str(body.get("host", "127.0.0.1")),
                int(body.get("port", self.ctrl.config.vnc_port)),
            )
            if res.get("ok"):
                self.ctrl.active_mode = "android"
                self.ctrl.active_app = "android-engine"
            self.ctrl._notify_state("engine_attach")
            self._send_json(res, 200 if res.get("ok") else 400)
            return
        if path == "/api/engine/tap":
            res = self.ctrl.engine.send_tap(int(body.get("x", 0)), int(body.get("y", 0)))
            self._send_json(res, 200 if res.get("ok") else 400)
            return
        if path == "/api/engine/swipe":
            res = self.ctrl.engine.send_swipe(
                int(body.get("x1", 0)),
                int(body.get("y1", 0)),
                int(body.get("x2", 0)),
                int(body.get("y2", 0)),
                int(body.get("duration_ms", 240)),
            )
            self._send_json(res, 200 if res.get("ok") else 400)
            return
        if path == "/api/engine/key":
            res = self.ctrl.engine.send_key(str(body.get("key", "")), body.get("down"))
            self._send_json(res, 200 if res.get("ok") else 400)
            return
        if path == "/api/engine/text":
            res = self.ctrl.engine.send_text(str(body.get("text", "")))
            self._send_json(res, 200 if res.get("ok") else 400)
            return
        if path == "/api/engine/tune":
            prof = self.ctrl.config.profile
            res = self.ctrl.engine.adb.apply_extreme_tuning(prof.width, prof.height, prof.dpi)
            self._send_json({"ok": True, "tuning": res})
            return
        if path == "/api/engine/snapshot/save":
            self._send_json(self.ctrl.engine.save_snapshot(str(body.get("name", "quick"))))
            return
        if path == "/api/engine/snapshot/load":
            self._send_json(self.ctrl.engine.load_snapshot(str(body.get("name", "quick"))))
            return

        # Storage compaction & overlay reset
        if path == "/api/storage/compact":
            self._send_json(self.ctrl.optimize_all(actor=actor))
            return
        if path == "/api/storage/reset-overlay":
            ok, msg = self.ctrl.engine.reset_overlay()
            self.ctrl._notify_state("reset_overlay")
            self._send_json({"ok": ok, "message": msg}, 200 if ok else 400)
            return

        self._send_json({"error": f"Unknown POST endpoint: {path}"}, 404)

    def do_PUT(self) -> None:
        path = urlparse(self.path).path
        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, 400)
            return

        if path.startswith("/api/notes/"):
            note_id = int(path.rsplit("/", 1)[1])
            item = self.ctrl.update_note(
                note_id, body.get("title"), body.get("body"), body.get("pinned")
            )
            self._send_json({"ok": bool(item), "note": item}, 200 if item else 404)
            return
        if path.startswith("/api/alarms/"):
            alarm_id = int(path.rsplit("/", 1)[1])
            item = self.ctrl.toggle_alarm(alarm_id, bool(body.get("enabled", True)))
            self._send_json({"ok": bool(item), "alarm": item}, 200 if item else 404)
            return

        self._send_json({"error": f"Unknown PUT endpoint: {path}"}, 404)

    def do_DELETE(self) -> None:
        path = urlparse(self.path).path
        if path.startswith("/api/notes/"):
            ok = self.ctrl.delete_note(int(path.rsplit("/", 1)[1]))
            self._send_json({"ok": ok}, 200 if ok else 404)
            return
        if path.startswith("/api/bookmarks/"):
            ok = self.ctrl.delete_bookmark(int(path.rsplit("/", 1)[1]))
            self._send_json({"ok": ok}, 200 if ok else 404)
            return
        if path.startswith("/api/media/"):
            ok = self.ctrl.delete_media(int(path.rsplit("/", 1)[1]))
            self._send_json({"ok": ok}, 200 if ok else 404)
            return
        if path.startswith("/api/alarms/"):
            ok = self.ctrl.delete_alarm(int(path.rsplit("/", 1)[1]))
            self._send_json({"ok": ok}, 200 if ok else 404)
            return
        if path.startswith("/api/apps/"):
            pkg_id = unquote(path.split("/api/apps/", 1)[1])
            ok = self.ctrl.remove_app(pkg_id)
            self._send_json({"ok": ok}, 200 if ok else 404)
            return

        self._send_json({"error": f"Unknown DELETE endpoint: {path}"}, 404)
