"""Zero-dependency Hardened HTTP + Non-Blocking RFC 6455 WebSocket + MCP Server for MuseDroid."""

from __future__ import annotations

import base64
import collections
import hashlib
import json
import mimetypes
import select
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Optional, Set, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from .mcp_server import handle_mcp_request
from .phone_os import PhoneController, _safe_filename
from .reader import fetch_reader_view

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
WEB_DIR = Path(__file__).resolve().parent.parent / "web"
MAX_WS_FRAME_BYTES = 4 * 1024 * 1024
STREAM_CHUNK_BYTES = 64 * 1024
MAX_UPLOAD_BYTES = 128 * 1024 * 1024  # 128MB cap for streamed binary APK/media

# Strict safe inline MIME allowlist for /media/* (blocks Stored XSS via .svg/.html/.js!)
SAFE_MEDIA_MIMES = {
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
    "video/mp4",
    "video/webm",
    "video/ogg",
    "audio/mpeg",
    "audio/ogg",
    "audio/wav",
    "audio/webm",
    "audio/mp4",
}


def ws_encode_frame(payload: bytes, opcode: int = 1) -> bytes:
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


def ws_recv_frame(
    sock: socket.socket,
    on_control: Optional[Callable[[int, bytes], None]] = None,
) -> Optional[Tuple[int, bytes]]:
    """Read one complete RFC 6455 message, handling fragmented frames & interleaved control frames."""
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
            return (0x8, b"")

        try:
            mask_key = _exact(4) if masked else b""
            raw = _exact(length) if length > 0 else b""
        except (EOFError, OSError):
            return None

        payload = _unmask(raw, mask_key) if (masked and raw) else raw

        # Control frames (Close/Ping/Pong) may legally appear mid-fragment (RFC 6455 §5.4)
        if opcode >= 0x8:
            if opcode == 0x8:
                return 0x8, payload
            if msg_opcode != -1 and on_control is not None:
                on_control(opcode, payload)
                continue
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
    """Non-blocking WebSocket client with bounded drop-oldest binary queue so slow tabs never stall RFB."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.alive = True
        self._cond = threading.Condition()
        self._ctrl_q: Deque[bytes] = collections.deque(maxlen=32)
        self._bin_q: Deque[bytes] = collections.deque(maxlen=6)
        self._writer = threading.Thread(
            target=self._write_loop, name="musedroid-ws-tx", daemon=True
        )
        self._writer.start()

    def _enqueue(self, frame: bytes, is_binary: bool) -> bool:
        if not self.alive:
            return False
        with self._cond:
            if not self.alive:
                return False
            if is_binary:
                self._bin_q.append(frame)  # maxlen=6 automatically drops stale oldest frame!
            else:
                self._ctrl_q.append(frame)
            self._cond.notify()
        return True

    def send_text(self, text: str) -> bool:
        return self._enqueue(ws_encode_frame(text.encode("utf-8"), opcode=1), is_binary=False)

    def send_binary(self, data: bytes) -> bool:
        return self._enqueue(ws_encode_frame(data, opcode=2), is_binary=True)

    def send_json(self, obj: Dict[str, Any]) -> bool:
        return self.send_text(json.dumps(obj, ensure_ascii=False))

    def send_pong(self, payload: bytes) -> bool:
        return self._enqueue(ws_encode_frame(payload, opcode=0xA), is_binary=False)

    def send_close(self) -> None:
        self._enqueue(ws_encode_frame(b"", opcode=0x8), is_binary=False)

    def _write_loop(self) -> None:
        while True:
            with self._cond:
                while self.alive and not self._ctrl_q and not self._bin_q:
                    self._cond.wait(timeout=1.0)
                if not self.alive and not self._ctrl_q:
                    break
                frame = self._ctrl_q.popleft() if self._ctrl_q else self._bin_q.popleft()
            try:
                self.sock.settimeout(2.5)
                self.sock.sendall(frame)
            except OSError:
                self.alive = False
                break

    def close(self) -> None:
        with self._cond:
            self.alive = False
            self._cond.notify_all()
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

    # -- Localhost CSWSH / CSRF / DNS-Rebinding Guards --
    def _is_allowed_host(self) -> bool:
        host_hdr = (self.headers.get("Host") or "").strip().lower()
        if not host_hdr:
            return True
        # Strip port safely (handle IPv6 [::1]:port)
        if host_hdr.startswith("["):
            hostname = host_hdr.split("]")[0].lstrip("[")
        else:
            hostname = host_hdr.split(":", 1)[0]
        allowed = {"127.0.0.1", "localhost", "::1", self.ctrl.config.host.lower()}
        if self.ctrl.config.host in ("0.0.0.0", "::"):
            return True
        return hostname in allowed

    def _is_allowed_origin(self, require_same_origin: bool = True) -> bool:
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True  # Allow CLI / curl / MCP local calls (browsers always send Origin on cross-site/WS)
        if not require_same_origin:
            return True
        parsed = urlparse(origin)
        host = (parsed.hostname or "").lower()
        allowed = {"127.0.0.1", "localhost", "::1", self.ctrl.config.host.lower()}
        if self.ctrl.config.host in ("0.0.0.0", "::"):
            return True
        return parsed.scheme in ("http", "https") and host in allowed

    def _check_mutation_security(self) -> bool:
        if not self._is_allowed_host():
            self._send_json({"ok": False, "error": "Forbidden Host header"}, 403)
            return False
        if not self._is_allowed_origin(require_same_origin=True):
            self._send_json({"ok": False, "error": "Cross-origin mutation blocked (CSRF protection)"}, 403)
            return False
        # Require JSON or octet-stream on requests with body to block text/plain form no-cors CSRF
        length = int(self.headers.get("Content-Length", "0") or "0") if (self.headers.get("Content-Length", "0") or "0").isdigit() else 0
        if length > 0:
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype not in ("application/json", "application/octet-stream"):
                self._send_json({"ok": False, "error": f"Unsupported Content-Type: {ctype}"}, 415)
                return False
        return True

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

    def _stream_body_to_file(self, target_path: Path) -> int:
        """Stream raw binary HTTP body straight to disk in 64KB chunks (0 RAM spike!)."""
        raw_len = self.headers.get("Content-Length", "0") or "0"
        if not raw_len.isdigit():
            raise ValueError("Invalid Content-Length header")
        remaining = int(raw_len)
        if remaining <= 0:
            raise ValueError("Empty upload body")
        if remaining > MAX_UPLOAD_BYTES:
            raise ValueError(f"Upload exceeds limit ({MAX_UPLOAD_BYTES // (1024*1024)}MB)")
        written = 0
        with open(target_path, "wb") as fp:
            while remaining > 0:
                chunk = self.rfile.read(min(STREAM_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                fp.write(chunk)
                written += len(chunk)
                remaining -= len(chunk)
        return written

    def _send_json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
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
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _serve_file(self, fpath: Path, allow_range: bool = False, is_user_media: bool = False) -> None:
        if not fpath.exists() or not fpath.is_file():
            self._send_json({"error": "Not found"}, 404)
            return
        mime, _ = mimetypes.guess_type(str(fpath))
        ctype = mime or "application/octet-stream"
        extra: Dict[str, str] = {"X-Content-Type-Options": "nosniff"}

        if is_user_media:
            # NEVER serve user-uploaded .svg/.html/.js inline on localhost origin (anti-Stored-XSS!)
            extra["Content-Security-Policy"] = "sandbox"
            if ctype not in SAFE_MEDIA_MIMES:
                ctype = "application/octet-stream"
                extra["Content-Disposition"] = f'attachment; filename="{fpath.name}"'
        elif ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"

        size = fpath.stat().st_size
        start = 0
        end = size - 1
        status = 200
        if allow_range:
            extra["Accept-Ranges"] = "bytes"
        else:
            extra["Cache-Control"] = "no-cache"

        range_hdr = self.headers.get("Range") if allow_range else None
        if range_hdr and range_hdr.startswith("bytes="):
            spec = range_hdr[6:].split(",")[0].strip()
            start_s, sep, end_s = spec.partition("-")
            if not sep:
                self._send_json({"error": "Invalid Range header"}, 400)
                return
            try:
                if start_s == "" and end_s != "":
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
        if not self._is_allowed_host() or not self._is_allowed_origin(require_same_origin=True):
            self._send_json({"error": "Cross-origin WebSocket rejected (CSWSH protection)"}, 403)
            return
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

            def _on_interleaved_ctrl(op: int, pl: bytes) -> None:
                if op == 0x9:
                    client.send_pong(pl)

            while client.alive:
                try:
                    rlist, _, _ = select.select([self.connection], [], [], 1.0)
                except (OSError, ValueError):
                    break
                if not rlist:
                    continue
                frame = ws_recv_frame(self.connection, on_control=_on_interleaved_ctrl)
                if frame is None:
                    break
                opcode, payload = frame
                if opcode == 0x8:
                    client.send_close()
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
        elif mtype == "swipe":
            try:
                self.ctrl.engine.send_swipe(
                    int(msg.get("x1", 0)),
                    int(msg.get("y1", 0)),
                    int(msg.get("x2", 0)),
                    int(msg.get("y2", 0)),
                    int(msg.get("duration_ms", 200)),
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

    # -- Direct internal MCP dispatcher (used by HTTP POST /mcp) --
    def _mcp_local_call(
        self, path: str, method: str, payload: Optional[Dict[str, Any]], raw: bool
    ) -> Any:
        parsed = urlparse(path)
        p = parsed.path
        qs = parse_qs(parsed.query)
        body = payload or {}
        if p == "/api/muse/brief":
            return self.ctrl.get_muse_brief()
        if p == "/api/app/open":
            return self.ctrl.open_app(str(body.get("app", "home")), body.get("url"), body.get("title"), actor="muse-mcp")
        if p == "/api/notes" and method == "POST":
            return {"ok": True, "note": self.ctrl.add_note(str(body.get("title", "")), str(body.get("body", "")), bool(body.get("pinned", False)), actor="muse-mcp")}
        if p == "/api/messages" and method == "POST":
            return {"ok": True, "message": self.ctrl.send_message(str(body.get("sender", "Muse")), str(body.get("body", "")), actor="muse-mcp")}
        if p == "/api/engine/start":
            res = self.ctrl.engine.start(body.get("backend"))
            if res.get("ok"):
                self.ctrl.active_mode = "android"
                self.ctrl.active_app = "android-engine"
            self.ctrl._notify_state("engine_start")
            return res
        if p == "/api/engine/freeze":
            res = self.ctrl.engine.freeze(reason="muse-mcp")
            self.ctrl._notify_state("engine_freeze")
            return res
        if p == "/api/engine/stop":
            res = self.ctrl.engine.stop()
            self.ctrl._notify_state("engine_stop")
            return res
        if p == "/api/engine/ui":
            return self.ctrl.engine.get_ui_tree(include_all=(qs.get("all", ["0"])[0] == "1"))
        if p == "/api/engine/find-tap":
            return self.ctrl.engine.find_and_tap(body.get("ref"), body.get("text"), body.get("id"))
        if p == "/api/engine/tap":
            return self.ctrl.engine.send_tap(int(body.get("x", 0)), int(body.get("y", 0)))
        if p == "/api/engine/swipe":
            return self.ctrl.engine.send_swipe(int(body["x1"]), int(body["y1"]), int(body["x2"]), int(body["y2"]), int(body.get("duration_ms", 240)))
        if p == "/api/engine/text":
            return self.ctrl.engine.send_text(str(body.get("text", "")))
        if p == "/api/engine/key":
            return self.ctrl.engine.send_key(str(body.get("key", "")))
        if p == "/api/engine/screen.png":
            return self.ctrl.engine.get_screenshot_png() or {"ok": False, "error": "No active screen"}
        if p == "/api/browser/reader":
            return fetch_reader_view(qs.get("url", [""])[0])
        if p == "/api/storage/compact":
            return self.ctrl.optimize_all(actor="muse-mcp")
        return {"ok": False, "error": f"Unsupported MCP path: {p}"}

    # -- HTTP routing --
    def do_GET(self) -> None:
        if not self._is_allowed_host():
            self._send_json({"error": "Forbidden Host header"}, 403)
            return

        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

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
            self._serve_file(self.ctrl.config.media_dir / fname, allow_range=True, is_user_media=True)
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
        if path == "/api/browser/reader":
            target_url = qs.get("url", [""])[0]
            res = fetch_reader_view(target_url)
            self._send_json(res, 200 if res.get("ok") else 400)
            return
        if path == "/api/notes":
            self._send_json({"notes": self.ctrl.storage.list_notes()})
            return
        if path == "/api/messages":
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
        if path == "/api/engine/ui":
            inc_all = qs.get("all", ["0"])[0] == "1"
            res = self.ctrl.engine.get_ui_tree(include_all=inc_all)
            self._send_json(res, 200 if res.get("ok") else 400)
            return
        if path == "/api/engine/logs":
            self._send_json({"ok": True, "log": self.ctrl.engine.get_qemu_log_tail()})
            return
        if path == "/api/engine/pull":
            remote_path = qs.get("path", [""])[0]
            ok, data = self.ctrl.engine.adb.pull_file_bytes(remote_path)
            if not ok or not isinstance(data, bytes):
                self._send_json({"ok": False, "error": str(data)}, 400)
                return
            fname = Path(remote_path).name or "download.bin"
            self._send_bytes(
                data,
                "application/octet-stream",
                extra_headers={"Content-Disposition": f'attachment; filename="{fname}"'},
            )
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
        if not self._check_mutation_security():
            return

        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()

        # Streaming zero-spike binary upload endpoints (64KB chunks straight to disk!)
        if ctype == "application/octet-stream":
            if path == "/api/apps/apk":
                raw_name = unquote(qs.get("filename", ["app.apk"])[0])
                safe = _safe_filename(raw_name, "app.apk")
                if not safe.lower().endswith(".apk"):
                    safe += ".apk"
                target = self.ctrl.config.apks_dir / safe
                try:
                    nbytes = self._stream_body_to_file(target)
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                    return
                res = self.ctrl.register_saved_apk(target, nbytes, actor=qs.get("actor", ["user"])[0])
                self._send_json(res, 201)
                return

            if path == "/api/media":
                raw_name = unquote(qs.get("filename", ["media.bin"])[0])
                title = unquote(qs.get("title", [raw_name])[0])
                kind = qs.get("kind", ["video"])[0]
                safe_name = f"{int(time.time())}_{_safe_filename(raw_name, 'media.bin')}"
                target = self.ctrl.config.media_dir / safe_name
                try:
                    nbytes = self._stream_body_to_file(target)
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                    return
                item = self.ctrl.register_saved_media(title, kind, target, nbytes, actor=qs.get("actor", ["user"])[0])
                self._send_json({"ok": True, "media": item}, 201)
                return

            if path == "/api/engine/push":
                raw_name = unquote(qs.get("filename", ["file.bin"])[0])
                safe = _safe_filename(raw_name, "file.bin")
                tmp_path = self.ctrl.config.runtime_dir / safe
                try:
                    self._stream_body_to_file(tmp_path)
                    ok, msg = self.ctrl.engine.adb.push_file(tmp_path)
                finally:
                    tmp_path.unlink(missing_ok=True)
                self._send_json({"ok": ok, "remote": msg if ok else "", "error": "" if ok else msg}, 200 if ok else 400)
                return

        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json({"ok": False, "error": f"Invalid JSON: {exc}"}, 400)
            return

        # HTTP JSON-RPC 2.0 MCP endpoint
        if path == "/mcp":
            resp = handle_mcp_request(body, self._mcp_local_call)
            if resp is None:
                self._send_json({"ok": True}, 202)
            else:
                self._send_json(resp, 200)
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
        if path == "/api/engine/find-tap":
            res = self.ctrl.engine.find_and_tap(
                ref=body.get("ref"), text=body.get("text"), res_id=body.get("id")
            )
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
        if not self._check_mutation_security():
            return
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
        if not self._check_mutation_security():
            return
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
