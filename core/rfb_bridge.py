"""Pure-Python RFB (VNC) client with select-safe framing, 32px dirty-tile diffing & PNG encoder."""

from __future__ import annotations

import select
import socket
import struct
import threading
import time
import zlib
from typing import Callable, List, Optional, Tuple


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type)
    crc = zlib.crc32(data, crc) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def encode_rgbx_to_png(width: int, height: int, rgbx: bytes | bytearray) -> bytes:
    """Encode a 32bpp RGBX (R,G,B,unused) buffer into a compact RGB24 PNG using stdlib zlib."""
    if width <= 0 or height <= 0:
        return b""
    expected = width * height * 4
    if len(rgbx) < expected:
        raise ValueError(f"Buffer too small: got {len(rgbx)}, expected {expected}")

    mv = memoryview(rgbx)[:expected]
    rgb = bytearray(width * height * 3)
    rgb[0::3] = mv[0::4]
    rgb[1::3] = mv[1::4]
    rgb[2::3] = mv[2::4]

    row_stride = width * 3
    raw = bytearray(height * (row_stride + 1))
    rgb_mv = memoryview(rgb)
    for y in range(height):
        dst_start = y * (row_stride + 1)
        raw[dst_start] = 0
        src_start = y * row_stride
        raw[dst_start + 1 : dst_start + 1 + row_stride] = rgb_mv[
            src_start : src_start + row_stride
        ]

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=3)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < n:
        data = sock.recv(n - len(chunks))
        if not data:
            raise ConnectionError("RFB socket closed unexpectedly")
        chunks.extend(data)
    return bytes(chunks)


KEYSYM_MAP = {
    "Backspace": 0xFF08,
    "Tab": 0xFF09,
    "Enter": 0xFF0D,
    "Escape": 0xFF1B,
    "Home": 0xFF50,
    "ArrowLeft": 0xFF51,
    "ArrowUp": 0xFF52,
    "ArrowRight": 0xFF53,
    "ArrowDown": 0xFF54,
    "PageUp": 0xFF55,
    "PageDown": 0xFF56,
    "End": 0xFF57,
    "Delete": 0xFFFF,
    "F1": 0xFFBE,
    "F2": 0xFFBF,
    "F3": 0xFFC0,
    "F4": 0xFFC1,
    "Shift": 0xFFE1,
    "Control": 0xFFE3,
    "Alt": 0xFFE9,
}


def key_name_to_keysym(key: str) -> Optional[int]:
    if key in KEYSYM_MAP:
        return KEYSYM_MAP[key]
    if len(key) == 1:
        code = ord(key)
        if 0x20 <= code <= 0x7E:
            return code
        return 0x01000000 | code
    return None


FrameRectCallback = Callable[[int, int, int, int, int, int, bytes], None]


class RFBClient:
    """Zero-dependency RFB 3.8 client with select-safe reads, band diffing & auto-reconnect."""

    ENCODING_RAW = 0
    ENCODING_COPYRECT = 1
    ENCODING_ZLIB = 6
    ENCODING_DESKTOP_SIZE = -223
    BAND_HEIGHT = 32

    def __init__(self, host: str = "127.0.0.1", port: int = 5901, fps: int = 8) -> None:
        self.host = host
        self.port = port
        self.fps = max(1, min(30, fps))
        self.width = 0
        self.height = 0
        self.desktop_name = ""
        self.connected = False
        self.last_error = ""
        self.frame_seq = 0
        self.last_frame_ts = 0.0

        self._sock: Optional[socket.socket] = None
        self._send_lock = threading.Lock()
        self._fb_lock = threading.RLock()
        self._framebuffer = bytearray()
        self._zlib_decomp = zlib.decompressobj()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._listeners: List[FrameRectCallback] = []
        self._listeners_lock = threading.Lock()
        self._paused = False
        self._idle_throttle = False
        self._force_full_update = True
        self._has_viewers_fn: Optional[Callable[[], bool]] = None

    def set_viewers_check(self, fn: Callable[[], bool]) -> None:
        self._has_viewers_fn = fn

    def add_listener(self, cb: FrameRectCallback) -> None:
        with self._listeners_lock:
            if cb not in self._listeners:
                self._listeners.append(cb)

    def remove_listener(self, cb: FrameRectCallback) -> None:
        with self._listeners_lock:
            if cb in self._listeners:
                self._listeners.remove(cb)

    def set_paused(self, paused: bool) -> None:
        self._paused = paused

    def set_idle_throttle(self, throttled: bool) -> None:
        self._idle_throttle = throttled

    def connect(self, timeout: float = 4.0) -> None:
        self.disconnect()
        sock = socket.create_connection((self.host, self.port), timeout=timeout)
        sock.settimeout(timeout)

        try:
            server_ver = _recv_exact(sock, 12)
            if not server_ver.startswith(b"RFB "):
                raise RuntimeError(f"Invalid RFB banner: {server_ver!r}")
            minor = int(server_ver[8:11].decode("ascii", errors="ignore") or "8")
            if minor >= 8:
                sock.sendall(b"RFB 003.008\n")
                proto_minor = 8
            elif minor >= 7:
                sock.sendall(b"RFB 003.007\n")
                proto_minor = 7
            else:
                sock.sendall(b"RFB 003.003\n")
                proto_minor = 3

            if proto_minor >= 7:
                num_types = _recv_exact(sock, 1)[0]
                if num_types == 0:
                    reason_len = struct.unpack(">I", _recv_exact(sock, 4))[0]
                    reason = _recv_exact(sock, reason_len).decode("utf-8", errors="replace")
                    raise RuntimeError(f"RFB server rejected connection: {reason}")
                sec_types = list(_recv_exact(sock, num_types))
                if 1 not in sec_types:
                    raise RuntimeError(f"RFB server requires unsupported auth types: {sec_types}")
                sock.sendall(b"\x01")
                if proto_minor >= 8:
                    sec_result = struct.unpack(">I", _recv_exact(sock, 4))[0]
                    if sec_result != 0:
                        raise RuntimeError(f"RFB security handshake failed: {sec_result}")
            else:
                sec_type = struct.unpack(">I", _recv_exact(sock, 4))[0]
                if sec_type != 1:
                    raise RuntimeError(f"RFB 3.3 requires unsupported auth type: {sec_type}")

            sock.sendall(b"\x01")  # ClientInit shared=1

            init_hdr = _recv_exact(sock, 24)
            fb_w, fb_h = struct.unpack(">HH", init_hdr[:4])
            name_len = struct.unpack(">I", init_hdr[20:24])[0]
            name_bytes = _recv_exact(sock, min(name_len, 4096)) if name_len > 0 else b""

            pixfmt = struct.pack(
                ">BBBBHHHBBBBBB",
                32, 24, 0, 1,
                255, 255, 255,
                0, 8, 16,
                0, 0, 0,
            )
            sock.sendall(b"\x00\x00\x00\x00" + pixfmt)

            encodings = [
                self.ENCODING_ZLIB,
                self.ENCODING_COPYRECT,
                self.ENCODING_RAW,
                self.ENCODING_DESKTOP_SIZE,
            ]
            enc_msg = struct.pack(">BBH", 2, 0, len(encodings)) + b"".join(
                struct.pack(">i", e) for e in encodings
            )
            sock.sendall(enc_msg)
        except Exception:
            try:
                sock.close()
            except OSError:
                pass
            raise

        with self._fb_lock:
            self.width = fb_w
            self.height = fb_h
            self.desktop_name = name_bytes.decode("utf-8", errors="replace")
            self._framebuffer = bytearray(fb_w * fb_h * 4)
        self._zlib_decomp = zlib.decompressobj()
        # Generous in-message timeout (15s); boundary waiting uses select() so stream NEVER desyncs!
        sock.settimeout(15.0)
        self._sock = sock
        self.connected = True
        self._paused = False
        self._force_full_update = True
        self.last_error = ""

    def start_loop(self) -> None:
        self._stop_event.clear()
        if self._thread and self._thread.is_alive():
            return
        sock = self._sock
        self._thread = threading.Thread(
            target=self._run_loop, args=(sock,), name="musedroid-rfb", daemon=True
        )
        self._thread.start()

    def disconnect(self) -> None:
        self._stop_event.set()
        sock = self._sock
        self._sock = None
        self.connected = False
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        t = self._thread
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
        self._thread = None

    def request_update(self, incremental: bool = True, sock: Optional[socket.socket] = None) -> None:
        target = sock or self._sock
        if not self.connected or not target or self.width <= 0 or self.height <= 0:
            return
        msg = struct.pack(
            ">BBHHHH", 3, 1 if incremental else 0, 0, 0, self.width, self.height
        )
        with self._send_lock:
            if self._sock is target:
                target.sendall(msg)

    def send_pointer(self, x: int, y: int, button_mask: int) -> bool:
        if not self.connected or not self._sock:
            return False
        cx = max(0, min(max(0, self.width - 1), int(x)))
        cy = max(0, min(max(0, self.height - 1), int(y)))
        msg = struct.pack(">BBHH", 5, int(button_mask) & 0xFF, cx, cy)
        try:
            with self._send_lock:
                if self._sock:
                    self._sock.sendall(msg)
            return True
        except OSError as exc:
            self.last_error = str(exc)
            return False

    def send_key(self, keysym: int, down: bool) -> bool:
        if not self.connected or not self._sock:
            return False
        msg = struct.pack(">BBHI", 4, 1 if down else 0, 0, int(keysym) & 0xFFFFFFFF)
        try:
            with self._send_lock:
                if self._sock:
                    self._sock.sendall(msg)
            return True
        except OSError as exc:
            self.last_error = str(exc)
            return False

    def send_cut_text(self, text: str) -> bool:
        """Send RFB ClientCutText (clipboard sync, msg type 6, Latin-1 per RFB spec)."""
        if not self.connected or not self._sock:
            return False
        payload = text.encode("latin-1", errors="ignore")
        msg = struct.pack(">B3sI", 6, b"\x00\x00\x00", len(payload)) + payload
        try:
            with self._send_lock:
                if self._sock:
                    self._sock.sendall(msg)
            return True
        except OSError as exc:
            self.last_error = str(exc)
            return False

    def tap(self, x: int, y: int, hold_sec: float = 0.05) -> bool:
        ok = self.send_pointer(x, y, 1)
        if not ok:
            return False
        time.sleep(hold_sec)
        return self.send_pointer(x, y, 0)

    def swipe(
        self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 240, steps: int = 10
    ) -> bool:
        steps = max(2, min(30, steps))
        if not self.send_pointer(x1, y1, 1):
            return False
        dt = max(0.01, (duration_ms / 1000.0) / steps)
        for i in range(1, steps + 1):
            t = i / steps
            cx = int(round(x1 + (x2 - x1) * t))
            cy = int(round(y1 + (y2 - y1) * t))
            self.send_pointer(cx, cy, 1)
            time.sleep(dt)
        return self.send_pointer(x2, y2, 0)

    def get_full_frame_packet(self) -> Optional[Tuple[int, int, int, int, int, int, bytes]]:
        with self._fb_lock:
            if self.width <= 0 or self.height <= 0 or not self._framebuffer:
                return None
            compressed = zlib.compress(bytes(self._framebuffer), level=2)
            return (self.width, self.height, 0, 0, self.width, self.height, compressed)

    def get_png_bytes(self) -> Optional[bytes]:
        with self._fb_lock:
            if self.width <= 0 or self.height <= 0 or not self._framebuffer:
                return None
            return encode_rgbx_to_png(self.width, self.height, self._framebuffer)

    def _run_loop(self, sock: Optional[socket.socket]) -> None:
        while not self._stop_event.is_set() and self.connected and self._sock is sock and sock is not None:
            if self._paused:
                self._stop_event.wait(0.25)
                continue
            try:
                inc = not self._force_full_update
                self._force_full_update = False
                self.request_update(incremental=inc, sock=sock)

                # Wait ONLY on message boundaries using select() so mid-message timeouts NEVER desync stream!
                wait_deadline = time.time() + 10.0
                got_fbu = False
                while not self._stop_event.is_set() and self._sock is sock:
                    if time.time() > wait_deadline:
                        break
                    rlist, _, _ = select.select([sock], [], [], 0.25)
                    if not rlist:
                        continue
                    msg_type = self._read_one_message(sock)
                    if msg_type == 0:
                        got_fbu = True
                        break

                interval = 1.5 if self._idle_throttle else max(0.02, 1.0 / self.fps)
                if not got_fbu:
                    interval = min(interval, 0.5)
                self._stop_event.wait(interval)
            except Exception as exc:
                if self._sock is sock:
                    self.last_error = str(exc)
                    self.connected = False
                break

    def _read_one_message(self, sock: socket.socket) -> int:
        msg_type = _recv_exact(sock, 1)[0]
        if msg_type == 0:
            _padding = _recv_exact(sock, 1)
            num_rects = struct.unpack(">H", _recv_exact(sock, 2))[0]
            dirty_rects: List[Tuple[int, int, int, int, bytes]] = []
            for _ in range(num_rects):
                rx, ry, rw, rh, enc = struct.unpack(">HHHHi", _recv_exact(sock, 12))
                if enc == self.ENCODING_DESKTOP_SIZE:
                    if rw > 0 and rh > 0:
                        with self._fb_lock:
                            self.width = rw
                            self.height = rh
                            self._framebuffer = bytearray(rw * rh * 4)
                        # CRITICAL: force full non-incremental refresh after resolution switch!
                        self._force_full_update = True
                    continue
                elif enc == self.ENCODING_RAW:
                    raw = _recv_exact(sock, rw * rh * 4)
                    if rw > 0 and rh > 0:
                        dirty_rects.extend(self._blit_and_diff(rx, ry, rw, rh, raw))
                elif enc == self.ENCODING_ZLIB:
                    zlen = struct.unpack(">I", _recv_exact(sock, 4))[0]
                    zdata = _recv_exact(sock, zlen)
                    raw = self._zlib_decomp.decompress(zdata)
                    if rw > 0 and rh > 0:
                        dirty_rects.extend(self._blit_and_diff(rx, ry, rw, rh, raw))
                elif enc == self.ENCODING_COPYRECT:
                    sx, sy = struct.unpack(">HH", _recv_exact(sock, 4))
                    if rw > 0 and rh > 0:
                        raw = self._copy_rect(sx, sy, rx, ry, rw, rh)
                        dirty_rects.append((rx, ry, rw, rh, raw))
                else:
                    raise RuntimeError(f"Unsupported RFB encoding received: {enc}")

            if dirty_rects:
                self.frame_seq += 1
                self.last_frame_ts = time.time()
                self._notify_listeners(dirty_rects)
        elif msg_type == 1:
            _pad, _first, ncolors = struct.unpack(">BHH", _recv_exact(sock, 5))
            _recv_exact(sock, ncolors * 6)
        elif msg_type == 2:
            pass
        elif msg_type == 3:
            _pad = _recv_exact(sock, 3)
            length = struct.unpack(">I", _recv_exact(sock, 4))[0]
            if length > 0:
                _recv_exact(sock, length)
        else:
            raise RuntimeError(f"Unknown RFB server message type: {msg_type}")
        return msg_type

    def _blit_and_diff(
        self, rx: int, ry: int, rw: int, rh: int, raw: bytes
    ) -> List[Tuple[int, int, int, int, bytes]]:
        """Blit rect into framebuffer and emit only changed 32px bands for full-width updates."""
        with self._fb_lock:
            fb_stride = self.width * 4
            rect_stride = rw * 4
            if rx == 0 and rw == self.width and ry + rh <= self.height and len(raw) >= rh * fb_stride:
                changed: List[Tuple[int, int, int, int, bytes]] = []
                raw_mv = memoryview(raw)
                fb_mv = memoryview(self._framebuffer)
                # On the very first frame (frame_seq == 0), send full rect once so all black pixels paint
                if self.frame_seq == 0:
                    start = ry * fb_stride
                    end = start + rh * fb_stride
                    self._framebuffer[start:end] = raw[: rh * fb_stride]
                    return [(rx, ry, rw, rh, raw[: rh * fb_stride])]

                band_h = self.BAND_HEIGHT
                row = 0
                while row < rh:
                    bh = min(band_h, rh - row)
                    fb_start = (ry + row) * fb_stride
                    fb_end = fb_start + bh * fb_stride
                    r_start = row * fb_stride
                    r_end = r_start + bh * fb_stride
                    if fb_mv[fb_start:fb_end] != raw_mv[r_start:r_end]:
                        band_bytes = raw[r_start:r_end]
                        self._framebuffer[fb_start:fb_end] = band_bytes
                        changed.append((0, ry + row, rw, bh, band_bytes))
                    row += bh
                return changed

            # Sub-rectangle direct blit
            mv = memoryview(raw)
            for row in range(rh):
                dst_y = ry + row
                if dst_y >= self.height:
                    break
                dst_off = dst_y * fb_stride + rx * 4
                src_off = row * rect_stride
                copy_bytes = min(rect_stride, fb_stride - rx * 4, len(raw) - src_off)
                if copy_bytes > 0:
                    self._framebuffer[dst_off : dst_off + copy_bytes] = mv[
                        src_off : src_off + copy_bytes
                    ]
            return [(rx, ry, rw, rh, raw)]

    def _copy_rect(self, sx: int, sy: int, dx: int, dy: int, rw: int, rh: int) -> bytes:
        with self._fb_lock:
            fb_stride = self.width * 4
            rect_stride = rw * 4
            extracted = bytearray(rw * rh * 4)
            for row in range(rh):
                if sy + row >= self.height:
                    break
                src_off = (sy + row) * fb_stride + sx * 4
                dst_off = row * rect_stride
                copy_bytes = min(rect_stride, fb_stride - sx * 4)
                if copy_bytes > 0:
                    extracted[dst_off : dst_off + copy_bytes] = self._framebuffer[
                        src_off : src_off + copy_bytes
                    ]
            self._blit_and_diff(dx, dy, rw, rh, bytes(extracted))
            return bytes(extracted)

    def _notify_listeners(
        self, rects: List[Tuple[int, int, int, int, bytes]]
    ) -> None:
        # Skip expensive zlib.compress() completely when 0 browser viewers are connected!
        if self._has_viewers_fn and not self._has_viewers_fn():
            return
        with self._listeners_lock:
            listeners = list(self._listeners)
        if not listeners:
            return
        for rx, ry, rw, rh, raw in rects:
            compressed = zlib.compress(raw, level=2)
            for cb in listeners:
                try:
                    cb(self.width, self.height, rx, ry, rw, rh, compressed)
                except Exception:
                    pass
