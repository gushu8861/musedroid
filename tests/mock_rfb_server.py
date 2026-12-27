"""Lightweight RFB 3.8 test server for end-to-end streaming & touch verification."""

from __future__ import annotations

import socket
import struct
import threading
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


class MockRFBServer:
    """Minimal RFB 3.8 server (None auth, Raw + Zlib encodings) recording pointer/key events."""

    def __init__(self, width: int = 180, height: int = 320, host: str = "127.0.0.1", port: int = 0) -> None:
        self.width = width
        self.height = height
        self.host = host
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((host, port))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(4)
        self._sock.settimeout(0.5)

        self.pointer_events: List[Tuple[int, int, int]] = []
        self.key_events: List[Tuple[int, bool]] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        # Prebuild a colorful test gradient framebuffer (RGBX)
        fb = bytearray(width * height * 4)
        for y in range(height):
            for x in range(width):
                off = (y * width + x) * 4
                fb[off] = (x * 255) // max(1, width - 1)       # R
                fb[off + 1] = (y * 255) // max(1, height - 1)  # G
                fb[off + 2] = 180                              # B
                fb[off + 3] = 0                                # X
        self.framebuffer = fb

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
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
            _client_ver = _recv_exact(conn, 12)
            # Security: 1 type -> None (1)
            conn.sendall(b"\x01\x01")
            _chosen = _recv_exact(conn, 1)
            conn.sendall(struct.pack(">I", 0))  # SecurityResult OK
            _shared = _recv_exact(conn, 1)

            name = b"MockAndroidRFB"
            pixfmt = struct.pack(">BBBBHHHBBBBBB", 32, 24, 0, 1, 255, 255, 255, 0, 8, 16, 0, 0, 0)
            conn.sendall(struct.pack(">HH", self.width, self.height) + pixfmt + struct.pack(">I", len(name)) + name)

            use_zlib = False
            zcomp = zlib.compressobj(level=2)

            while not self._stop.is_set():
                try:
                    msg_type = _recv_exact(conn, 1)[0]
                except socket.timeout:
                    continue
                if msg_type == 0:  # SetPixelFormat
                    _recv_exact(conn, 19)
                elif msg_type == 2:  # SetEncodings
                    _pad, count = struct.unpack(">BH", _recv_exact(conn, 3))
                    encs = [struct.unpack(">i", _recv_exact(conn, 4))[0] for _ in range(count)]
                    use_zlib = 6 in encs
                elif msg_type == 3:  # FramebufferUpdateRequest
                    _inc, x, y, w, h = struct.unpack(">BHHHH", _recv_exact(conn, 9))
                    # Send full framebuffer using Zlib (6) or Raw (0)
                    raw = bytes(self.framebuffer)
                    if use_zlib:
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
                elif msg_type == 4:  # KeyEvent
                    down, _pad, keysym = struct.unpack(">BHI", _recv_exact(conn, 7))
                    self.key_events.append((keysym, bool(down)))
                elif msg_type == 5:  # PointerEvent
                    mask, px, py = struct.unpack(">BHH", _recv_exact(conn, 5))
                    self.pointer_events.append((px, py, mask))
                    # Paint a bright green touch dot into framebuffer for visual feedback
                    if mask & 1:
                        for dy in range(-3, 4):
                            for dx in range(-3, 4):
                                tx, ty = px + dx, py + dy
                                if 0 <= tx < self.width and 0 <= ty < self.height:
                                    off = (ty * self.width + tx) * 4
                                    self.framebuffer[off] = 34
                                    self.framebuffer[off + 1] = 240
                                    self.framebuffer[off + 2] = 120
                elif msg_type == 6:  # ClientCutText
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


if __name__ == "__main__":
    srv = MockRFBServer(width=360, height=640, port=5901)
    srv.start()
    print(f"MockRFBServer running on 127.0.0.1:{srv.port} (360x640). Press Ctrl+C to stop.")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        srv.stop()
