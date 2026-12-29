"""Regression tests verifying all v1.2 audit fixes, security hardening, MCP, UI-tree & Reader Mode."""

from __future__ import annotations

import base64
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import musedroid
from core.adb_bridge import ADBBridge, parse_uiautomator_xml
from core.config import PROFILES, MuseDroidConfig
from core.engine import AndroidMicroEngine, QMPClient, _find_free_vnc_port
from core.phone_os import PhoneController
from core.proxy_relay import GuestProxyRelay
from core.reader import _MobileArticleParser, fetch_reader_view
from core.rfb_bridge import RFBClient
from core.server import MuseDroidHTTPServer


class TestV12AuditFixesAndFeatures(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "v12_home"
        self.cfg = MuseDroidConfig.load(self.home)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_sentinel_proxy_bypass_for_localhost_cli(self) -> None:
        """P0-1: CLI localhost calls MUST bypass HTTP_PROXY/HTTPS_PROXY (Sentinel firewall)."""
        ctrl = PhoneController(self.cfg)
        srv = MuseDroidHTTPServer(("127.0.0.1", 0), ctrl)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
        try:
            with mock.patch.dict(
                os.environ,
                {"HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1", "NO_PROXY": ""},
            ):
                res = musedroid._api_call(f"http://127.0.0.1:{port}", "/api/health")
                self.assertTrue(res.get("ok"))
        finally:
            srv.shutdown_clean()
            ctrl.close()

    def test_vnc_port_range_and_real_boot_qemu_flags(self) -> None:
        """P0-2 & P0-6: VNC port strictly >=5901; QEMU supports Westmere, ahci/q35, direct kernel & ISO."""
        self.assertGreaterEqual(_find_free_vnc_port(4000), 5901)

        iso = self.home / "android.iso"
        iso.write_bytes(b"ISO")
        kern = self.home / "images" / "kernel"
        initrd = self.home / "images" / "initrd.img"
        kern.write_bytes(b"K")
        initrd.write_bytes(b"I")

        self.cfg.disk_bus = "ahci"
        self.cfg.iso_path = str(iso)
        eng = AndroidMicroEngine(self.cfg)
        cmd = eng.build_qemu_command("qemu-tcg", PROFILES["compact"], vnc_port=5905)
        joined = " ".join(cmd)
        self.assertIn("-machine q35,mem-merge=on", joined)
        self.assertIn("-cpu Westmere", joined)
        self.assertIn("-accel tcg,thread=multi,tb-size=256", joined)
        self.assertIn("-device virtio-rng-pci", joined)
        self.assertIn("free-page-reporting=on", joined)
        self.assertIn("-device virtio-vga", joined)
        self.assertIn("-vnc 127.0.0.1:5", joined)
        self.assertIn("-cdrom", joined)
        self.assertIn("-kernel", joined)
        self.assertIn("-initrd", joined)

    def test_qmp_skips_async_events_and_matches_ids(self) -> None:
        """P1-5: QMPClient ignores interleaved async QEMU events during capabilities & commands."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.listen(2)

        def _fake_qmp() -> None:
            conn, _ = sock.accept()
            f = conn.makefile("rwb", buffering=0)
            f.write(b'{"QMP":{"version":{"qemu":{"major":8}}}}\n')
            # Read capabilities, emit async event FIRST, then reply with id
            cap = json.loads(f.readline().decode())
            f.write(b'{"event":"BALLOON_CHANGE","data":{"actual":536870912}}\n')
            f.write((json.dumps({"return": {}, "id": cap["id"]}) + "\n").encode())
            cmd = json.loads(f.readline().decode())
            f.write(b'{"event":"STOP"}\n')
            f.write((json.dumps({"return": {"ok": True}, "id": cmd["id"]}) + "\n").encode())
            conn.close()
            sock.close()

        threading.Thread(target=_fake_qmp, daemon=True).start()
        qmp = QMPClient("127.0.0.1", port)
        ok, res = qmp.execute("stop")
        self.assertTrue(ok, res)
        self.assertEqual(res["return"], {"ok": True})

    def test_rfb_band_dirty_tile_diffing(self) -> None:
        """Tier 2: 32px band diffing emits ONLY changed bands instead of full framebuffer."""
        rfb = RFBClient()
        rfb.width, rfb.height = 64, 128  # 4 bands of 32px
        rfb._framebuffer = bytearray(64 * 128 * 4)

        frame1 = bytes([10, 20, 30, 0] * (64 * 128))
        r1 = rfb._blit_and_diff(0, 0, 64, 128, frame1)
        rfb.frame_seq = 1
        self.assertEqual(len(r1), 1)  # First frame sends full rect

        # Identical frame -> 0 dirty bands!
        r2 = rfb._blit_and_diff(0, 0, 64, 128, frame1)
        self.assertEqual(len(r2), 0)

        # Modify 1 pixel in band #2 (row 70) -> ONLY 1 band (y=64, h=32) emitted!
        frame2 = bytearray(frame1)
        frame2[(70 * 64 + 5) * 4] = 255
        r3 = rfb._blit_and_diff(0, 0, 64, 128, bytes(frame2))
        self.assertEqual(len(r3), 1)
        self.assertEqual((r3[0][1], r3[0][3]), (64, 32))

    def test_security_triad_cswsh_csrf_and_media_xss(self) -> None:
        """P0-9: Block cross-origin WS, cross-origin POST, text/plain CSRF, and inline SVG XSS."""
        ctrl = PhoneController(self.cfg)
        srv = MuseDroidHTTPServer(("127.0.0.1", 0), ctrl)
        port = srv.server_address[1]
        base = f"http://127.0.0.1:{port}"
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
        try:
            # 1. Cross-origin POST blocked with 403
            req_csrf = urllib.request.Request(
                f"{base}/api/notes",
                data=b'{"title":"x","body":"y"}',
                headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_csrf)
            self.assertEqual(ctx.exception.code, 403)

            # 2. text/plain no-cors CSRF blocked with 415
            req_plain = urllib.request.Request(
                f"{base}/api/notes",
                data=b'{"title":"x","body":"y"}',
                headers={"Content-Type": "text/plain"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_plain)
            self.assertEqual(ctx.exception.code, 415)

            # 3. Cross-origin WebSocket hijack (CSWSH) blocked with 403
            ws_sock = socket.create_connection(("127.0.0.1", port), timeout=3.0)
            try:
                ws_sock.sendall(
                    f"GET /ws HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                    f"Origin: https://evil.example\r\nUpgrade: websocket\r\n"
                    f"Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                    f"Sec-WebSocket-Version: 13\r\n\r\n".encode()
                )
                resp = ws_sock.recv(1024)
                self.assertIn(b"403", resp)
            finally:
                ws_sock.close()

            # 4. Uploaded SVG is forced to application/octet-stream + CSP sandbox (no Stored XSS!)
            svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
            req_up = urllib.request.Request(
                f"{base}/api/media?filename=xss.svg&title=xss&kind=image",
                data=svg_bytes,
                headers={"Content-Type": "application/octet-stream"},
                method="POST",
            )
            up_res = json.loads(urllib.request.urlopen(req_up).read())
            self.assertTrue(up_res["ok"])
            with urllib.request.urlopen(f"{base}{up_res['media']['source_ref']}") as r:
                self.assertEqual(r.headers.get("Content-Type"), "application/octet-stream")
                self.assertEqual(r.headers.get("Content-Security-Policy"), "sandbox")
                self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
                self.assertIn("attachment", r.headers.get("Content-Disposition", ""))
        finally:
            srv.shutdown_clean()
            ctrl.close()

    def test_accessibility_ui_tree_mcp_and_reader_ssrf(self) -> None:
        """Tier 1: XML uiautomator parser, Demo UI tree + find-tap, MCP JSON-RPC & Reader SSRF guard."""
        sample_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<hierarchy rotation="0">'
            '<node class="android.widget.FrameLayout" clickable="false" bounds="[0,0][360,640]">'
            '<node text="Wi-Fi" resource-id="android:id/title" class="android.widget.TextView" clickable="true" bounds="[20,100][340,160]"/>'
            '<node text="" content-desc="Search" resource-id="com.app:id/search_btn" class="android.widget.ImageButton" clickable="true" bounds="[300,20][350,70]"/>'
            '</node></hierarchy>'
        )
        nodes = parse_uiautomator_xml(sample_xml)
        self.assertEqual(len(nodes), 2)
        self.assertEqual((nodes[0]["ref"], nodes[0]["text"], nodes[0]["cx"], nodes[0]["cy"]), ("@e1", "Wi-Fi", 180, 130))
        self.assertEqual((nodes[1]["ref"], nodes[1]["desc"], nodes[1]["id"]), ("@e2", "Search", "search_btn"))

        # ADB exact serial match & package injection guard
        adb = ADBBridge("127.0.0.1:555")
        with mock.patch.object(adb, "_run", return_value=(True, "List of devices attached\n127.0.0.1:5555\tdevice\n")):
            self.assertFalse(adb.is_connected())  # Must NOT match substring!
        ok_pkg, _ = adb.launch_package("com.bad;rm -rf /")
        self.assertFalse(ok_pkg)

        # SSRF protection on Mobile Reader Mode
        self.assertFalse(fetch_reader_view("http://127.0.0.1:8765")["ok"])
        self.assertFalse(fetch_reader_view("http://169.254.169.254/latest/meta-data/")["ok"])
        p = _MobileArticleParser("https://example.org/news")
        p.feed("<html><head><title>Hello</title></head><body><h1>Headline</h1><p>Body text.</p><a href='/p2'>Next</a></body></html>")
        p._flush_block()
        self.assertEqual(p.title, "Hello")
        self.assertEqual(p.links[0]["url"], "https://example.org/p2")

        # Live HTTP MCP endpoint + Demo RFB semantic UI tree + find-tap
        ctrl = PhoneController(self.cfg)
        srv = MuseDroidHTTPServer(("127.0.0.1", 0), ctrl)
        port = srv.server_address[1]
        base = f"http://127.0.0.1:{port}"
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
        try:
            def _mcp(method: str, params: dict | None = None, req_id: int = 1) -> dict:
                req = urllib.request.Request(
                    f"{base}/mcp",
                    data=json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                return json.loads(urllib.request.urlopen(req).read())

            init = _mcp("initialize")
            self.assertEqual(init["result"]["serverInfo"]["name"], "musedroid")
            tools = _mcp("tools/list")["result"]["tools"]
            self.assertGreaterEqual(len(tools), 14)

            start_r = _mcp("tools/call", {"name": "android_start", "arguments": {"backend": "demo-rfb"}})
            self.assertFalse(start_r["result"]["isError"])
            time.sleep(0.25)

            ui_r = _mcp("tools/call", {"name": "android_ui_tree", "arguments": {}})
            ui_data = json.loads(ui_r["result"]["content"][0]["text"])
            self.assertEqual(ui_data["count"], 9)

            tap_r = _mcp("tools/call", {"name": "android_tap", "arguments": {"text": "Chrome"}})
            tap_data = json.loads(tap_r["result"]["content"][0]["text"])
            self.assertTrue(tap_data["ok"])
            self.assertEqual(tap_data["node"]["ref"], "@e2")

            shot_r = _mcp("tools/call", {"name": "android_screenshot", "arguments": {}})
            img_block = shot_r["result"]["content"][0]
            self.assertEqual(img_block["type"], "image")
            self.assertEqual(img_block["mimeType"], "image/png")
            self.assertTrue(base64.b64decode(img_block["data"]).startswith(b"\x89PNG"))
        finally:
            srv.shutdown_clean()
            ctrl.close()

    def test_guest_proxy_relay_forwarding(self) -> None:
        """Verify GuestProxyRelay forwards TCP traffic transparently to upstream host proxy."""
        upstream = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        upstream.bind(("127.0.0.1", 0))
        up_port = upstream.getsockname()[1]
        upstream.listen(2)

        def _echo() -> None:
            conn, _ = upstream.accept()
            data = conn.recv(64)
            conn.sendall(b"SENTINEL:" + data)
            conn.close()
            upstream.close()

        threading.Thread(target=_echo, daemon=True).start()
        relay = GuestProxyRelay("127.0.0.1", up_port)
        relay_port = relay.start()
        try:
            c = socket.create_connection(("127.0.0.1", relay_port), timeout=3.0)
            c.sendall(b"PING")
            self.assertEqual(c.recv(64), b"SENTINEL:PING")
            c.close()
        finally:
            relay.stop()

    def test_ws_stays_alive_past_write_socket_timeout(self) -> None:
        """Regression test: WSClient write timeout (2.5s) MUST NOT disconnect idle WS readers!"""
        ctrl = PhoneController(self.cfg)
        srv = MuseDroidHTTPServer(("127.0.0.1", 0), ctrl)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
        try:
            ws_sock = socket.create_connection(("127.0.0.1", port), timeout=5.0)
            try:
                ws_sock.sendall(
                    f"GET /ws HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
                    f"Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                    f"Sec-WebSocket-Version: 13\r\n\r\n".encode()
                )
                hdr = b""
                while b"\r\n\r\n" not in hdr:
                    hdr += ws_sock.recv(1024)
                self.assertIn(b"101", hdr)
                from core.server import ws_recv_frame
                # Drain initial state push (triggers WSClient writer setting 2.5s socket timeout!)
                init_frame = ws_recv_frame(ws_sock)
                self.assertIsNotNone(init_frame)
                # Stay completely idle > 3.0s (past the 2.5s write timeout)
                time.sleep(3.1)
                # Trigger a server push -> connection MUST still be alive and deliver the event!
                ctrl.add_note("AfterIdle", "StillConnected")
                next_frame = ws_recv_frame(ws_sock)
                self.assertIsNotNone(next_frame)
                self.assertEqual(next_frame[0], 1)
                self.assertIn("AfterIdle", next_frame[1].decode("utf-8"))
            finally:
                ws_sock.close()
        finally:
            srv.shutdown_clean()
            ctrl.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
