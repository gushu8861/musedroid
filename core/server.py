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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Set, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from .phone_os import PhoneController

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
WEB_DIR = Path(__file__).resolve().parent.parent / "web"
MAX_WS_FRAME_BYTES = 4 * 1024 * 1024  # 4MB safety cap for low-RAM containers
STREAM_CHUNK_BYTES = 64 * 1024        # 64KB chunked media streaming (prevents RAM spikes!)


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


def _unmask(data: bytes, mask_key: bytes) -> bytes:
    out = bytearray(data)
    k0, k1, k2, k3 = mask_key
    for i in range(0, len(out) - 3, 4):
        out[i] ^= k0
        out[i + 1] ^= k1
        out[i + 2] ^= k2
        out[i + 3] ^= k3
    rem = len(out) & 3
    base = len(out) - rem
    for j in range(rem):
        out[base + j] ^= mask_key[j]
    return bytes(out)


def ws_recv_frame(sock: socket.socket) -> Optional[Tuple[int, bytes]]:
    """Read one complete RFC 6455 message (handling fragmented frames) from socket."""
    def _exact(n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise EOFError()
            buf.extend(chunk)
        return bytes(buf)

    assembled = bytearray()
    msg_opcode = -1

    while True:
        try:
            hdr = _exact(2)
        except (EOFError, OSError, socket.timeout):
            return None

        fin = bool(hdr[0] & 0x80)
        opcode = hdr[0] & 0x0F
        masked = bool(hdr[1] & 0x80)
        length = hdr[1] & 0x7F
        if length == 126:
            try:
                length = struct.unpack("!H", _exact(2))[0]
            except (EOFError, OSError):
                return None
        elif length == 127:
            try:
                length = struct.unpack("!Q", _exact(8))[0]
            except (EOFError, OSError):
                return None

        if length > MAX_WS_FRAME_BYTES or (len(assembled) + length) > MAX_WS_FRAME_BYTES:
            return (0x8, b"")  # Close on oversized frame

        try:
            mask_key = _exact(4) if masked else b""
            raw = _exact(length) if length > 0 else b""
        except (EOFError, OSError):
            return None

        payload = _unmask(raw, mask_key) if (masked and raw) else raw

        # Control frames (Close/Ping/Pong) are never fragmented
        if opcode >= 0x8:
            return opcode, payload

        if msg_opcode == -1:
            msg_opcode = opcode
        assembled.extend(payload)
        if fin:
            return msg_opcode, bytes(assembled)


def pack_screen_rect_packet(
    fb_w: int, fb_h: int, rx: int, ry: int, rw: int, rh: int, zlib_rgbx: bytes
) -> bytes:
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
        self._shutdown_once = threading.Event()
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
            self.controller.engine.set_active_viewers(len(self._ws_clients))

    def unregister_ws(self, client: WSClient) -> None:
        with self._ws_lock:
            self._ws_clients.discard(client)
            self.controller.engine.set_active_viewers(len(self._ws_clients))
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
        if self._shutdown_once.is_set():
            return
        self._shutdown_once.set()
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
        pass

    @property
    def ctrl(self) -> PhoneController:
        return self.server.controller

    def _parse_int_tail(self, path: str) -> Optional[int]:
        tail = path.rsplit("/", 1)[-1]
        if tail.isdigit():
            return int(tail)
        return None

    def _read_json_body(self) -> Dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0") or "0"
        if not raw_len.isdigit():
            raise ValueError("Invalid Content-Length header")
        length = int(raw_len)
        if length <= 0:
            return {}
        if length > 64 * 1024 * 1024:
            raise ValueError("Request body too large (max 64MB)")
        raw = self.rfile.read(length)
        if not raw:
            return {}
        obj = json.loads(raw.decode("utf-8"))
        if not isinstance(obj, dict):
            raise ValueError("JSON body must be an object")
        return obj

    def _send_json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(
        self,
        data: bytes,
        content_type: str,
        status: int = 200,
        extra_headers: Optional[Dict[str, str]] = None,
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
        start = 0
        end = size - 1
        status = 200
        extra: Dict[str, str] = {"Accept-Ranges": "bytes"} if allow_range else {"Cache-Control": "no-cache"}

        range_hdr = self.headers.get("Range") if allow_range else None
        if range_hdr and range_hdr.startswith("bytes="):
            spec = range_hdr[6:].split(",")[0].strip()
            start_s, sep, end_s = spec.partition("-")
            if not sep:
                self._send_json({"error": "Invalid Range header"}, 400)
                return
            try:
                if start_s == "" and end_s != "":
                    # Suffix range: bytes=-500 (last 500 bytes)
                    suffix_len = int(end_s)
                    if suffix_len <= 0:
                        raise ValueError()
                    start = max(0, size - suffix_len)
                    end = size - 1
                else:
                    start = int(start_s) if start_s else 0
                    end = int(end_s) if end_s else size - 1
            except ValueError:
                self._send_json({"error": "Malformed Range values"}, 400)
                return

            end = min(end, size - 1)
            if size == 0 or start > end or start < 0:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206
            extra["Content-Range"] = f"bytes {start}-{end}/{size}"

        remaining = (end - start + 1) if size > 0 else 0
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(remaining))
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()

        # Stream in 64KB chunks so large videos NEVER spike daemon RAM!
        if remaining > 0:
            try:
                with open(fpath, "rb") as fp:
                    fp.seek(start)
                    while remaining > 0:
                        chunk = fp.read(min(STREAM_CHUNK_BYTES, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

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
        # CRITICAL: tell BaseHTTPRequestHandler not to attempt HTTP/1.1 keep-alive after WS closes!
        self.close_connection = True

        client = WSClient(self.connection)
        self.server.register_ws(client)
        try:
            client.send_json(
                {"type": "state", "payload": {"reason": "init", "state": self.ctrl.get_full_state()}}
            )
            full = self.ctrl.engine.rfb.get_full_frame_packet()
            if full:
                client.send_binary(pack_screen_rect_packet(*full))

            while client.alive:
                frame = ws_recv_frame(self.connection)
                if frame is None:
                    break
                opcode, payload = frame
                if opcode == 0x8:
                    break
                elif opcode == 0x9:
                    client.send_pong(payload)
                elif opcode == 0x1:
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
            try:
                self.ctrl.engine.send_pointer(
                    int(msg.get("x", 0)), int(msg.get("y", 0)), int(msg.get("buttons", 0))
                )
            except (TypeError, ValueError):
                pass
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
        if path == "/api/telemetry":
            self._send_json(self.ctrl.get_telemetry())
            return
        if path == "/api/muse/brief":
            self._send_json(self.ctrl.get_muse_brief())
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
        if path == "/api/engine/logs":
            self._send_json({"ok": True, "log": self.ctrl.engine.get_qemu_log_tail()})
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

        if path == "/api/shutdown":
            self._send_json({"ok": True, "message": "Shutting down MuseDroid"})
            threading.Thread(target=self.server.shutdown_clean, daemon=True).start()
            return

        if path == "/api/mode":
            res = self.ctrl.switch_mode(str(body.get("mode", "virtual")), actor=actor)
            self._send_json(res, 200 if res.get("ok") else 400)
            return
        if path == "/api/app/open":
            try:
                res = self.ctrl.open_app(
                    str(body.get("app", "home")),
                    url=body.get("url"),
                    title=body.get("title"),
                    actor=actor,
                )
                self._send_json(res)
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
            return
        if path == "/api/settings":
            self._send_json(self.ctrl.update_settings(body, actor=actor))
            return

        if path == "/api/notes":
            item = self.ctrl.add_note(
                str(body.get("title", "")),
                str(body.get("body", "")),
                bool(body.get("pinned", False)),
                actor=actor,
            )
            self._send_json({"ok": True, "note": item}, 201)
            return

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
            if count > 0:
                self.ctrl._notify_state("messages_read")
            self._send_json({"ok": True, "marked": count})
            return

        if path == "/api/bookmarks":
            try:
                item = self.ctrl.add_bookmark(
                    str(body.get("title", "")),
                    str(body.get("url", "")),
                    str(body.get("icon", "globe")),
                    str(body.get("category", "web")),
                )
                self._send_json({"ok": True, "bookmark": item}, 201)
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
            return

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

        if path == "/api/alarms":
            item = self.ctrl.add_alarm(
                str(body.get("label", "闹钟")),
                str(body.get("time_hhmm", "08:00")),
                str(body.get("days", "每天")),
            )
            self._send_json({"ok": True, "alarm": item}, 201)
            return

        if path == "/api/apps/pwa":
            try:
                app = self.ctrl.install_pwa(
                    str(body.get("name", "Web App")),
                    str(body.get("url", "")),
                    str(body.get("icon", "globe")),
                )
                self._send_json({"ok": True, "app": app}, 201)
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
            return
        if path == "/api/apps/apk":
            b64 = body.get("content_b64")
            fname = str(body.get("filename", "app.apk"))
            if not b64 or not isinstance(b64, str):
                self._send_json({"ok": False, "error": "Missing content_b64"}, 400)
                return
            try:
                raw_bytes = base64.b64decode(b64, validate=True)
            except Exception as exc:
                self._send_json({"ok": False, "error": f"Invalid base64 APK payload: {exc}"}, 400)
                return
            res = self.ctrl.upload_and_install_apk(fname, raw_bytes, actor=actor)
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
            try:
                vnc_port = int(body.get("port", self.ctrl.config.vnc_port))
            except (TypeError, ValueError):
                self._send_json({"ok": False, "error": "Invalid VNC port"}, 400)
                return
            res = self.ctrl.engine.attach_external_vnc(
                str(body.get("host", "127.0.0.1")), vnc_port
            )
            if res.get("ok"):
                self.ctrl.active_mode = "android"
                self.ctrl.active_app = "android-engine"
            self.ctrl._notify_state("engine_attach")
            self._send_json(res, 200 if res.get("ok") else 400)
            return
        if path == "/api/engine/tap":
            try:
                x, y = int(body.get("x", 0)), int(body.get("y", 0))
            except (TypeError, ValueError):
                self._send_json({"ok": False, "error": "Invalid tap coordinates"}, 400)
                return
            res = self.ctrl.engine.send_tap(x, y)
            self._send_json(res, 200 if res.get("ok") else 400)
            return
        if path == "/api/engine/swipe":
            try:
                x1, y1 = int(body.get("x1", 0)), int(body.get("y1", 0))
                x2, y2 = int(body.get("x2", 0)), int(body.get("y2", 0))
                dur = int(body.get("duration_ms", 240))
            except (TypeError, ValueError):
                self._send_json({"ok": False, "error": "Invalid swipe coordinates"}, 400)
                return
            res = self.ctrl.engine.send_swipe(x1, y1, x2, y2, dur)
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
            note_id = self._parse_int_tail(path)
            if note_id is None:
                self._send_json({"ok": False, "error": "Invalid note ID"}, 400)
                return
            item = self.ctrl.update_note(
                note_id, body.get("title"), body.get("body"), body.get("pinned")
            )
            self._send_json({"ok": bool(item), "note": item}, 200 if item else 404)
            return
        if path.startswith("/api/alarms/"):
            alarm_id = self._parse_int_tail(path)
            if alarm_id is None:
                self._send_json({"ok": False, "error": "Invalid alarm ID"}, 400)
                return
            item = self.ctrl.toggle_alarm(alarm_id, bool(body.get("enabled", True)))
            self._send_json({"ok": bool(item), "alarm": item}, 200 if item else 404)
            return

        self._send_json({"error": f"Unknown PUT endpoint: {path}"}, 404)

    def do_DELETE(self) -> None:
        path = urlparse(self.path).path
        if path.startswith("/api/notes/"):
            nid = self._parse_int_tail(path)
            if nid is None:
                self._send_json({"ok": False, "error": "Invalid note ID"}, 400)
                return
            ok = self.ctrl.delete_note(nid)
            self._send_json({"ok": ok}, 200 if ok else 404)
            return
        if path.startswith("/api/bookmarks/"):
            bid = self._parse_int_tail(path)
            if bid is None:
                self._send_json({"ok": False, "error": "Invalid bookmark ID"}, 400)
                return
            ok = self.ctrl.delete_bookmark(bid)
            self._send_json({"ok": ok}, 200 if ok else 404)
            return
        if path.startswith("/api/media/"):
            mid = self._parse_int_tail(path)
            if mid is None:
                self._send_json({"ok": False, "error": "Invalid media ID"}, 400)
                return
            ok = self.ctrl.delete_media(mid)
            self._send_json({"ok": ok}, 200 if ok else 404)
            return
        if path.startswith("/api/alarms/"):
            aid = self._parse_int_tail(path)
            if aid is None:
                self._send_json({"ok": False, "error": "Invalid alarm ID"}, 400)
                return
            ok = self.ctrl.delete_alarm(aid)
            self._send_json({"ok": ok}, 200 if ok else 404)
            return
        if path.startswith("/api/apps/"):
            pkg_id = unquote(path.split("/api/apps/", 1)[1])
            ok = self.ctrl.remove_app(pkg_id)
            self._send_json({"ok": ok}, 200 if ok else 404)
            return

        self._send_json({"error": f"Unknown DELETE endpoint: {path}"}, 404)
