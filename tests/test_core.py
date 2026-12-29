"""Comprehensive end-to-end tests for MuseDroid core, RFB/PNG, QMP, HTTP/WS server, and CLI."""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import zlib
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import musedroid
from core.config import PROFILES, MuseDroidConfig
from core.engine import AndroidMicroEngine, QMPClient
from core.phone_os import PhoneController
from core.probe import get_disk_summary, get_process_rss_mb, probe_host
from core.rfb_bridge import RFBClient, encode_rgbx_to_png
from core.server import MuseDroidHTTPServer, ws_encode_frame, ws_recv_frame
from core.storage import PhoneStorage
from tests.mock_rfb_server import MockRFBServer


class MockQMPServer:
    """Minimal JSON QMP server to verify QEMU freeze (stop+balloon) and wake (balloon+cont)."""

    def __init__(self) -> None:
        self.commands: list[dict] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(5)
        self._sock.settimeout(0.5)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                f = conn.makefile("rwb", buffering=0)
                f.write(b'{"QMP":{"version":{"qemu":{"major":8}}}}\n')
                for _ in range(4):
                    line = f.readline()
                    if not line:
                        break
                    obj = json.loads(line.decode("utf-8"))
                    self.commands.append(obj)
                    f.write(b'{"return":{}}\n')
            except Exception:
                pass
            finally:
                conn.close()

    def stop(self) -> None:
        self._stop.set()
        self._sock.close()


class TestMuseDroidCore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "musedroid_home"
        self.cfg = MuseDroidConfig.load(self.home)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_profiles_and_config_persistence(self) -> None:
        self.assertEqual(self.cfg.profile.name, "ultra_micro")
        self.assertEqual(self.cfg.profile.ram_mb, 512)
        self.assertEqual(self.cfg.profile.width, 360)
        self.assertEqual(self.cfg.profile.height, 640)
        self.assertLessEqual(self.cfg.profile.max_disk_mb, 600)

        self.cfg.profile_name = "compact"
        self.cfg.remote_adb_target = "10.0.0.5:5555"
        self.cfg.save()

        reloaded = MuseDroidConfig.load(self.home)
        self.assertEqual(reloaded.profile.name, "compact")
        self.assertEqual(reloaded.profile.ram_mb, 1024)
        self.assertEqual(reloaded.remote_adb_target, "10.0.0.5:5555")

    def test_probe_and_telemetry(self) -> None:
        caps = probe_host(self.home)
        self.assertIn("virtual-desktop", caps.available_backends)
        self.assertGreaterEqual(caps.cpu_count, 1)
        rss = get_process_rss_mb()
        self.assertGreaterEqual(rss, 0.0)
        disk = get_disk_summary(self.home)
        self.assertIn("total_mb", disk)

    def test_storage_crud_and_bounded_log(self) -> None:
        store = PhoneStorage(self.cfg.db_path)
        try:
            # Seeded defaults exist
            self.assertGreaterEqual(len(store.list_notes()), 1)
            self.assertGreaterEqual(len(store.list_bookmarks()), 3)

            note = store.add_note("测试笔记", "Muse 的第一条笔记", pinned=True)
            self.assertEqual(note["title"], "测试笔记")
            updated = store.update_note(note["id"], body="更新后的内容")
            self.assertEqual(updated["body"], "更新后的内容")
            self.assertTrue(store.delete_note(note["id"]))

            # Bounded activity log never grows beyond MAX_LOG_ROWS
            for i in range(store.MAX_LOG_ROWS + 30):
                store.log_activity("muse", "ping", str(i))
            all_logs = store.list_activity(limit=500)
            self.assertLessEqual(len(all_logs), store.MAX_LOG_ROWS)

            compact_res = store.compact()
            self.assertGreater(compact_res["after_bytes"], 0)
        finally:
            store.close()

    def test_png_encoder_integrity(self) -> None:
        w, h = 16, 12
        rgbx = bytearray(w * h * 4)
        for i in range(0, len(rgbx), 4):
            rgbx[i] = 250
            rgbx[i + 1] = 120
            rgbx[i + 2] = 40
            rgbx[i + 3] = 0
        png = encode_rgbx_to_png(w, h, rgbx)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        # Verify IHDR width/height and CRC
        ihdr_len = struct.unpack(">I", png[8:12])[0]
        self.assertEqual(ihdr_len, 13)
        self.assertEqual(png[12:16], b"IHDR")
        pw, ph, bit_depth, color_type = struct.unpack(">IIBB", png[16:26])
        self.assertEqual((pw, ph, bit_depth, color_type), (w, h, 8, 2))
        expected_crc = zlib.crc32(png[12:29]) & 0xFFFFFFFF
        actual_crc = struct.unpack(">I", png[29:33])[0]
        self.assertEqual(expected_crc, actual_crc)

    def test_qemu_and_redroid_compression_commands(self) -> None:
        eng = AndroidMicroEngine(self.cfg)
        tcg_cmd = eng.build_qemu_command("qemu-tcg", PROFILES["ultra_micro"])
        joined = " ".join(tcg_cmd)
        self.assertIn("-accel tcg,thread=multi,tb-size=128", joined)
        self.assertIn("-cpu Westmere", joined)
        self.assertIn("-m 512M", joined)
        self.assertIn("mem-merge=on", joined)
        self.assertIn("virtio-balloon-pci,id=balloon0,free-page-reporting=on", joined)
        self.assertIn("-device virtio-rng-pci", joined)
        self.assertIn("discard=unmap,detect-zeroes=unmap", joined)
        self.assertIn("-display none", joined)
        self.assertIn("-netdev user", joined)
        self.assertIn("usb-tablet", joined)

        kvm_cmd = eng.build_qemu_command("qemu-kvm", PROFILES["compact"])
        self.assertIn("-enable-kvm", kvm_cmd)
        self.assertIn("1024M", kvm_cmd)

        redroid_cmd = eng.build_redroid_command(PROFILES["ultra_micro"])
        r_joined = " ".join(redroid_cmd)
        self.assertIn("--memory=512m", r_joined)
        self.assertIn("androidboot.redroid_width=360", r_joined)
        self.assertIn("ro.config.low_ram=true", r_joined)

    def test_qmp_freeze_and_wake(self) -> None:
        qmp_srv = MockQMPServer()
        try:
            self.cfg.qmp_port = qmp_srv.port
            eng = AndroidMicroEngine(self.cfg)
            eng.active_backend = "qemu-tcg"
            eng.state = "running"

            res_f = eng.freeze(reason="unit-test")
            self.assertTrue(res_f["ok"])
            self.assertEqual(eng.state, "frozen")
            self.assertEqual(eng.freeze_count, 1)

            res_w = eng.wake()
            self.assertTrue(res_w["ok"])
            self.assertEqual(eng.state, "running")

            exec_names = [c.get("execute") for c in qmp_srv.commands]
            self.assertIn("stop", exec_names)
            self.assertIn("balloon", exec_names)
            self.assertIn("cont", exec_names)
        finally:
            qmp_srv.stop()

    def test_rfb_live_streaming_and_input(self) -> None:
        mock_rfb = MockRFBServer(width=120, height=200)
        mock_rfb.start()
        try:
            received = []
            client = RFBClient(host="127.0.0.1", port=mock_rfb.port, fps=20)
            client.add_listener(lambda *args: received.append(args))
            client.connect(timeout=3.0)
            self.assertEqual((client.width, client.height), (120, 200))
            client.start_loop()

            deadline = time.time() + 3.0
            while not received and time.time() < deadline:
                time.sleep(0.05)
            self.assertGreaterEqual(len(received), 1)

            png = client.get_png_bytes()
            self.assertIsNotNone(png)
            self.assertTrue(png.startswith(b"\x89PNG"))

            self.assertTrue(client.tap(42, 88, hold_sec=0.02))
            self.assertTrue(client.send_key(0xFF0D, True))
            time.sleep(0.15)
            self.assertTrue(any(ev[:2] == (42, 88) for ev in mock_rfb.pointer_events))
            self.assertTrue(any(ev == (0xFF0D, True) for ev in mock_rfb.key_events))
            client.disconnect()
        finally:
            mock_rfb.stop()

    def test_http_websocket_server_and_cli_e2e(self) -> None:
        mock_rfb = MockRFBServer(width=100, height=160)
        mock_rfb.start()
        ctrl = PhoneController(self.cfg)
        srv = MuseDroidHTTPServer(("127.0.0.1", 0), ctrl)
        port = srv.server_address[1]
        base_url = f"http://127.0.0.1:{port}"
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        t.start()

        try:
            # 1. Verify offline web UI assets load cleanly with zero CDN links
            html = urllib.request.urlopen(f"{base_url}/").read().decode("utf-8")
            self.assertIn("MuseDroid", html)
            self.assertNotIn("https://cdn", html)
            self.assertNotIn("fonts.googleapis.com", html)

            # 2. CLI status, open, note, msg, compact
            self.assertEqual(musedroid.main(["--url", base_url, "status", "--json"]), 0)
            self.assertEqual(
                musedroid.main(["--url", base_url, "open", "browser", "--target-url", "https://example.org"]),
                0,
            )
            self.assertEqual(
                musedroid.main(["--url", base_url, "note", "add", "CLI Note", "Written by Muse"]),
                0,
            )
            self.assertEqual(
                musedroid.main(["--url", base_url, "msg", "send", "Hello from Muse!", "--sender", "Muse"]),
                0,
            )
            self.assertEqual(musedroid.main(["--url", base_url, "compact"]), 0)

            # 3. Upload dummy APK & verify saved
            dummy_apk = self.home / "demo.apk"
            dummy_apk.write_bytes(b"PK\x03\x04dummy-apk-payload")
            self.assertEqual(
                musedroid.main(["--url", base_url, "apk", "install", str(dummy_apk)]), 0
            )
            state_data = json.loads(urllib.request.urlopen(f"{base_url}/api/state").read())
            self.assertEqual(state_data["active_app"], "browser")
            self.assertEqual(state_data["browser_url"], "https://example.org")
            self.assertTrue(any(a["pkg_id"] == "apk.demo" for a in state_data["installed_apps"]))

            # 4. Attach external RFB server -> verify WebSocket binary frame stream + CLI screenshot + tap
            self.assertEqual(
                musedroid.main(
                    ["--url", base_url, "engine", "attach-vnc", "--host", "127.0.0.1", "--port", str(mock_rfb.port)]
                ),
                0,
            )
            time.sleep(0.3)

            shot_path = self.home / "live_screen.png"
            self.assertEqual(musedroid.main(["--url", base_url, "screenshot", str(shot_path)]), 0)
            self.assertTrue(shot_path.read_bytes().startswith(b"\x89PNG"))

            # Verify live WebSocket upgrade + initial JSON state + binary MD frame packet
            ws_sock = socket.create_connection(("127.0.0.1", port), timeout=3.0)
            try:
                ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
                req = (
                    f"GET /ws HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    f"Upgrade: websocket\r\n"
                    f"Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {ws_key}\r\n"
                    f"Sec-WebSocket-Version: 13\r\n\r\n"
                )
                ws_sock.sendall(req.encode("ascii"))
                resp_hdr = b""
                while b"\r\n\r\n" not in resp_hdr:
                    resp_hdr += ws_sock.recv(1024)
                self.assertIn(b"101 Switching Protocols", resp_hdr)

                got_state = False
                got_binary_frame = False
                for _ in range(6):
                    frame = ws_recv_frame(ws_sock)
                    if not frame:
                        break
                    opcode, payload = frame
                    if opcode == 1:
                        msg = json.loads(payload.decode("utf-8"))
                        if msg.get("type") == "state":
                            got_state = True
                    elif opcode == 2 and payload[:2] == b"MD":
                        got_binary_frame = True
                    if got_state and got_binary_frame:
                        break
                self.assertTrue(got_state)
                self.assertTrue(got_binary_frame)
            finally:
                ws_sock.close()

            # 5. CLI tap forwarded to mock RFB
            self.assertEqual(musedroid.main(["--url", base_url, "tap", "55", "77"]), 0)
            time.sleep(0.1)
            self.assertTrue(any(ev[:2] == (55, 77) for ev in mock_rfb.pointer_events))

            # 6. Local media upload + HTTP Range partial streaming check
            media_b64 = base64.b64encode(b"0123456789abcdef").decode("ascii")
            req_m = urllib.request.Request(
                f"{base_url}/api/media",
                data=json.dumps(
                    {"title": "Clip", "kind": "video", "filename": "clip.mp4", "content_b64": media_b64}
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            m_resp = json.loads(urllib.request.urlopen(req_m).read())
            media_ref = m_resp["media"]["source_ref"]
            req_range = urllib.request.Request(
                f"{base_url}{media_ref}", headers={"Range": "bytes=4-9"}
            )
            with urllib.request.urlopen(req_range) as r_resp:
                self.assertEqual(r_resp.status, 206)
                self.assertEqual(r_resp.read(), b"456789")
        finally:
            srv.shutdown_clean()
            ctrl.close()
            mock_rfb.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
