"""Minimal stdlib TCP proxy relay bridging QEMU SLIRP guest (10.0.2.2) to host Sentinel HTTP_PROXY."""

from __future__ import annotations

import os
import socket
import threading
from typing import Optional, Tuple
from urllib.parse import urlparse


def detect_host_proxy() -> Optional[Tuple[str, int]]:
    """Parse host HTTP_PROXY / HTTPS_PROXY env var into (host, port)."""
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        raw = os.environ.get(key, "").strip()
        if not raw:
            continue
        parsed = urlparse(raw if "://" in raw else f"http://{raw}")
        if parsed.hostname and parsed.port:
            return parsed.hostname, int(parsed.port)
    return None


class GuestProxyRelay:
    """Tiny localhost TCP tunnel so QEMU SLIRP guest can reach Sentinel proxy via 10.0.2.2:<port>."""

    def __init__(self, upstream_host: str, upstream_port: int) -> None:
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        self._sock: Optional[socket.socket] = None
        self.listen_port: int = 0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> int:
        if self._sock:
            return self.listen_port
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(16)
        sock.settimeout(0.5)
        self._sock = sock
        self.listen_port = int(sock.getsockname()[1])
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._accept_loop, name="musedroid-proxy-relay", daemon=True
        )
        self._thread.start()
        return self.listen_port

    def stop(self) -> None:
        self._stop.set()
        sock = self._sock
        self._sock = None
        self.listen_port = 0
        if sock:
            try:
                sock.close()
            except OSError:
                pass

    def _accept_loop(self) -> None:
        while not self._stop.is_set() and self._sock:
            try:
                client, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(
                target=self._bridge_connection, args=(client,), daemon=True
            ).start()

    def _bridge_connection(self, client: socket.socket) -> None:
        upstream: Optional[socket.socket] = None
        try:
            upstream = socket.create_connection(
                (self.upstream_host, self.upstream_port), timeout=5.0
            )
            client.settimeout(30.0)
            upstream.settimeout(30.0)

            def _pipe(src: socket.socket, dst: socket.socket) -> None:
                try:
                    while not self._stop.is_set():
                        chunk = src.recv(16384)
                        if not chunk:
                            break
                        dst.sendall(chunk)
                except OSError:
                    pass
                finally:
                    try:
                        dst.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass

            t1 = threading.Thread(target=_pipe, args=(client, upstream), daemon=True)
            t2 = threading.Thread(target=_pipe, args=(upstream, client), daemon=True)
            t1.start()
            t2.start()
            t1.join(timeout=35.0)
            t2.join(timeout=35.0)
        except OSError:
            pass
        finally:
            for s in (client, upstream):
                if s:
                    try:
                        s.close()
                    except OSError:
                        pass
