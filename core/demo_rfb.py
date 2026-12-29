"""Built-in ultra-light interactive RFB 3.8 Demo Android Screen (zero QEMU/image required)."""

from __future__ import annotations

import socket
import struct
import threading
import time
import zlib
from typing import List, Tuple


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError()
        buf.extend(chunk)
    return bytes(buf)


class DemoAndroidRFBServer:
    """Tiny pure-Python RFB 3.8 server rendering an interactive Android-like demo screen."""

    def __init__(self, width: int = 360, height: int = 640, host: str = "127.0.0.1", port: int = 0) -> None:
        self.width = width
        self.height = height
        self.host = host
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((host, port))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(4)
        self._sock.settimeout(0.5)

        self._lock = threading.Lock()
        self._dirty = True
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.touch_history: List[Tuple[int, int, int]] = []
        self.key_history: List[Tuple[int, bool]] = []
        self.active_tile = -1

        self.framebuffer = bytearray(width * height * 4)
        self._render_base_screen()

    def _fill_rect(self, x0: int, y0: int, w: int, h: int, r: int, g: int, b: int) -> None:
        x1 = min(self.width, x0 + w)
        y1 = min(self.height, y0 + h)
        x0 = max(0, x0)
        y0 = max(0, y0)
        if x1 <= x0 or y1 <= y0:
            return
        row_bytes = bytes([r, g, b, 0]) * (x1 - x0)
        stride = self.width * 4
        for y in range(y0, y1):
            off = y * stride + x0 * 4
            self.framebuffer[off : off + len(row_bytes)] = row_bytes

    def _render_base_screen(self) -> None:
        # Smooth dark Android Material gradient background
        stride = self.width * 4
        for y in range(self.height):
            t = y / max(1, self.height - 1)
            r = int(12 + 16 * t)
            g = int(18 + 24 * (1 - abs(t - 0.4)))
            b = int(38 + 48 * t)
            row = bytes([r, g, b, 0]) * self.width
            self.framebuffer[y * stride : (y + 1) * stride] = row

        # Status bar
        self._fill_rect(0, 0, self.width, 28, 8, 12, 22)
        # Top Android status pill
        self._fill_rect(24, 52, self.width - 48, 86, 26, 38, 64)
        self._fill_rect(38, 68, 120, 14, 56, 189, 248)
        self._fill_rect(38, 94, 210, 10, 148, 163, 184)
        self._fill_rect(38, 112, 160, 10, 34, 197, 94)

        # 3x3 interactive Android demo app tiles
        palette = [
            (34, 197, 94),
            (56, 189, 248),
            (244, 63, 94),
            (245, 158, 11),
            (139, 92, 246),
            (236, 72, 153),
            (20, 184, 166),
            (99, 102, 241),
            (100, 116, 139),
        ]
        self._tiles: List[Tuple[int, int, int, int, Tuple[int, int, int]]] = []
        margin_x = 34
        start_y = 175
        gap = 26
        size = 80
        for idx in range(9):
            col = idx % 3
            row = idx // 3
            tx = margin_x + col * (size + gap)
            ty = start_y + row * (size + 36)
            color = palette[idx]
            self._tiles.append((tx, ty, size, size, color))
            self._fill_rect(tx, ty, size, size, *color)
            # Inner highlight icon bar
            self._fill_rect(tx + 18, ty + 32, size - 36, 16, 245, 248, 255)

        # Bottom Android dock bar
        self._fill_rect(20, self.height - 86, self.width - 40, 62, 18, 26, 44)
        for i, c in enumerate([(34, 197, 94), (56, 189, 248), (244, 63, 94), (245, 158, 11)]):
            self._fill_rect(42 + i * 74, self.height - 74, 46, 38, *c)

        self._dirty = True

    def get_ui_nodes(self) -> List[dict]:
        """Expose the 9 interactive demo tiles as semantic @e1..@e9 accessibility nodes."""
        labels = [
            "Play Store", "Chrome", "YouTube",
            "Notes", "Messages", "Gallery",
            "Files", "Clock", "Settings",
        ]
        nodes = []
        for idx, (tx, ty, tw, th, _color) in enumerate(self._tiles):
            nodes.append(
                {
                    "ref": f"@e{idx + 1}",
                    "text": labels[idx] if idx < len(labels) else f"App {idx + 1}",
                    "desc": f"Demo Android App {idx + 1}",
                    "id": f"tile_{idx + 1}",
                    "cls": "DemoAppTile",
                    "bounds": [tx, ty, tx + tw, ty + th],
                    "cx": tx + tw // 2,
                    "cy": ty + th // 2,
                    "clickable": True,
                    "scrollable": False,
                    "editable": False,
                }
            )
        return nodes

    def _draw_touch_ripple(self, px: int, py: int) -> None:
        # Check if an app tile was tapped and highlight it
        for idx, (tx, ty, tw, th, color) in enumerate(self._tiles):
            if tx <= px <= tx + tw and ty <= py <= ty + th:
                self.active_tile = idx
                self._render_base_screen()
                # Draw bright active frame around tapped tile & banner preview
                self._fill_rect(tx - 4, ty - 4, tw + 8, 4, 255, 255, 255)
                self._fill_rect(tx - 4, ty + th, tw + 8, 4, 255, 255, 255)
                self._fill_rect(tx - 4, ty, 4, th, 255, 255, 255)
                self._fill_rect(tx + tw, ty, 4, th, 255, 255, 255)
                self._fill_rect(24, 52, self.width - 48, 86, color[0] // 2, color[1] // 2, color[2] // 2)
                self._fill_rect(38, 72, 180, 16, 255, 255, 255)
                break
        # Touch point dot
        self._fill_rect(px - 6, py - 6, 12, 12, 255, 255, 255)
        self._fill_rect(px - 4, py - 4, 8, 8, 56, 189, 248)
        self._dirty = True

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._accept_loop, name="musedroid-demo-rfb", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()

    def _handle_client(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(2.0)
            conn.sendall(b"RFB 003.008\n")
            _recv_exact(conn, 12)
            conn.sendall(b"\x01\x01")
            _recv_exact(conn, 1)
            conn.sendall(struct.pack(">I", 0))
            _recv_exact(conn, 1)

            name = b"MuseDroid-DemoAndroid"
            pixfmt = struct.pack(">BBBBHHHBBBBBB", 32, 24, 0, 1, 255, 255, 255, 0, 8, 16, 0, 0, 0)
            conn.sendall(
                struct.pack(">HH", self.width, self.height)
                + pixfmt
                + struct.pack(">I", len(name))
                + name
            )

            use_zlib = False
            zcomp = zlib.compressobj(level=2)
            sent_first = False

            while not self._stop.is_set():
                try:
                    msg_type = _recv_exact(conn, 1)[0]
                except socket.timeout:
                    continue
                if msg_type == 0:
                    _recv_exact(conn, 19)
                elif msg_type == 2:
                    _pad, count = struct.unpack(">BH", _recv_exact(conn, 3))
                    encs = [struct.unpack(">i", _recv_exact(conn, 4))[0] for _ in range(count)]
                    use_zlib = 6 in encs
                elif msg_type == 3:
                    inc, _x, _y, _w, _h = struct.unpack(">BHHHH", _recv_exact(conn, 9))
                    with self._lock:
                        should_send = (not inc) or (not sent_first) or self._dirty
                        raw = bytes(self.framebuffer) if should_send else b""
                        if should_send:
                            self._dirty = False
                            sent_first = True
                    if not should_send:
                        # Empty FramebufferUpdate (0 rects) -> zero bandwidth when screen static!
                        conn.sendall(struct.pack(">BBH", 0, 0, 0))
                    elif use_zlib:
                        zdata = zcomp.compress(raw) + zcomp.flush(zlib.Z_SYNC_FLUSH)
                        hdr = struct.pack(">BBH", 0, 0, 1) + struct.pack(
                            ">HHHHiI", 0, 0, self.width, self.height, 6, len(zdata)
                        )
                        conn.sendall(hdr + zdata)
                    else:
                        hdr = struct.pack(">BBH", 0, 0, 1) + struct.pack(
                            ">HHHHi", 0, 0, self.width, self.height, 0
                        )
                        conn.sendall(hdr + raw)
                elif msg_type == 4:
                    down, _pad, keysym = struct.unpack(">BHI", _recv_exact(conn, 7))
                    with self._lock:
                        self.key_history.append((keysym, bool(down)))
                        if down and keysym in (0xFF50, 0xFF1B):  # Home / Escape resets screen
                            self._render_base_screen()
                elif msg_type == 5:
                    mask, px, py = struct.unpack(">BHH", _recv_exact(conn, 5))
                    with self._lock:
                        self.touch_history.append((px, py, mask))
                        if mask & 1:
                            self._draw_touch_ripple(px, py)
                elif msg_type == 6:
                    _pad, length = struct.unpack(">3sI", _recv_exact(conn, 7))
                    if length:
                        _recv_exact(conn, length)
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass
