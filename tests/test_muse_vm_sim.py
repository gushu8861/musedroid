"""Meta Muse Secure VM Linux Environment Simulation & Deep Regression Test Suite."""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import subprocess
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

from core import probe
from core.adb_bridge import ADBBridge
from core.config import PROFILES, CompressionProfile, MuseDroidConfig
from core.engine import AndroidMicroEngine
from core.phone_os import PhoneController, sanitize_url
from core.server import MuseDroidHTTPServer, ws_recv_frame


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class TestMuseSecureVMSimulation(unittest.TestCase):
    """Simulates Meta Muse Secure VM (Ubuntu systemd-nspawn, 2 vCPU, 8 GiB, userns, no KVM/binder, Sentinel proxy)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "muse_home"
        self.cfg = MuseDroidConfig.load(self.home)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_simulated_muse_secure_vm_linux_probe(self) -> None:
        fake_files = {
            "/proc/meminfo": "MemTotal:       32768000 kB\nMemFree:        12000000 kB\nMemAvailable:   20000000 kB\n",
            "/sys/fs/cgroup/memory.max": str(8 * 1024 * 1024 * 1024),  # 8 GiB Muse Secure VM cgroup cap
            "/sys/fs/cgroup/memory.current": str(1 * 1024 * 1024 * 1024),  # 1 GiB currently used
            "/run/systemd/container": "systemd-nspawn",
            "/proc/self/uid_map": "         0     131072      65536\n",  # Muse userns fake-root!
            "/proc/1/cgroup": "0::/machine.slice/muse-hatch.scope",
            "/proc/swaps": "Filename Type Size Used Priority\n",
        }

        def fake_read_text(path: str) -> str:
            return fake_files.get(path, "").strip()

        def fake_which(name: str) -> str | None:
            return {
                "qemu-system-x86_64": "/usr/bin/qemu-system-x86_64",
                "qemu-img": "/usr/bin/qemu-img",
                "adb": "/usr/bin/adb",
                "docker": "/usr/bin/docker",  # Present on disk, MUST be skipped in unprivileged userns!
            }.get(name)

        orig_exists = Path.exists

        def fake_exists(p: Path) -> bool:
            s = str(p).replace("\\", "/")
            if s in ("/dev/kvm", "/dev/binderfs", "/dev/binder", "/dev/hwbinder", "/dev/ashmem", "/.dockerenv", "/run/.containerenv", "/sys/block/zram0"):
                return False
            if s == "/dev/shm":
                return True
            return orig_exists(p)

        with (
            mock.patch.object(probe.platform, "system", return_value="Linux"),
            mock.patch.object(probe.platform, "machine", return_value="x86_64"),
            mock.patch.object(probe.os, "cpu_count", return_value=2),
            mock.patch.object(probe, "_read_text", side_effect=fake_read_text),
            mock.patch.object(probe.shutil, "which", side_effect=fake_which),
            mock.patch.object(probe, "_command_works", side_effect=AssertionError("docker info must not run inside unprivileged userns")),
            mock.patch.object(Path, "exists", fake_exists),
            mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:3128"}),
        ):
            caps = probe.probe_host(self.home)

        self.assertTrue(caps.in_container)
        self.assertEqual(caps.container_runtime, "systemd-nspawn")
        self.assertTrue(caps.unprivileged_userns)
        self.assertTrue(caps.has_outbound_proxy)
        self.assertFalse(caps.has_kvm)
        self.assertFalse(caps.has_binder)
        self.assertFalse(caps.has_docker)
        self.assertEqual(caps.cgroup_ram_limit_mb, 8192)
        self.assertEqual(caps.ram_total_mb, 8192)
        self.assertEqual(caps.ram_available_mb, 7168)
        self.assertEqual(caps.recommended_backend, "qemu-tcg")
        self.assertIn("demo-rfb", caps.available_backends)
        self.assertNotIn("redroid", caps.available_backends)
        self.assertNotIn("qemu-kvm", caps.available_backends)

    def test_arm64_qemu_command_has_xhci_and_virtio_gpu(self) -> None:
        eng = AndroidMicroEngine(self.cfg)
        eng.caps.qemu_binary = "/usr/bin/qemu-system-aarch64"
        cmd = eng.build_qemu_command("qemu-tcg", PROFILES["ultra_micro"])
        joined = " ".join(cmd)
        self.assertIn("-machine virt,mem-merge=on", joined)
        self.assertIn("-device qemu-xhci -device usb-tablet", joined)
        self.assertIn("-device virtio-gpu-pci", joined)
        self.assertNotIn(" -usb ", joined)

    def test_qemu_boot_timing_balloon_before_stop_autofreeze_and_wake(self) -> None:
        """Full subprocess simulation: delayed boot -> RFB attach -> idle auto-freeze -> balloon BEFORE stop -> tap auto-wake -> quit."""
        # Create dummy base & overlay files so ensure_overlay_image succeeds without real qemu-img
        self.cfg.default_base_image.write_bytes(b"FAKE-QCOW2-BASE")
        self.cfg.overlay_image.write_bytes(b"FAKE-QCOW2-OVERLAY")

        qmp_log = self.home / "qmp_seq.json"
        events: list[str] = []

        # Use a fast idle_freeze_sec=1 profile to test real watchdog timing!
        fast_profile = CompressionProfile(
            name="ultra_micro",
            label="test",
            description="test",
            ram_mb=512,
            balloon_idle_mb=320,
            cpus=2,
            width=180,
            height=320,
            dpi=160,
            fps=12,
            audio=False,
            idle_freeze_sec=1,
            max_disk_mb=600,
        )

        # Pre-bind default ports to ALSO verify port-conflict auto-fallback!
        blocker_vnc = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker_vnc.bind(("127.0.0.1", 0))
        blocker_vnc.listen(1)
        self.cfg.vnc_port = blocker_vnc.getsockname()[1]

        blocker_qmp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker_qmp.bind(("127.0.0.1", 0))
        blocker_qmp.listen(1)
        self.cfg.qmp_port = blocker_qmp.getsockname()[1]

        eng = AndroidMicroEngine(self.cfg, on_state_change=lambda r: events.append(r))
        fake_qemu_script = str(ROOT_DIR / "tests" / "fake_qemu_sim.py")

        def fake_build_cmd(backend, profile=None, vnc_port=None, qmp_port=None, adb_port=None):
            return [
                sys.executable,
                fake_qemu_script,
                "-vnc",
                f"127.0.0.1:{vnc_port}",
                "-qmp",
                f"tcp:127.0.0.1:{qmp_port},server=on,wait=off",
            ]

        try:
            with (
                mock.patch.object(MuseDroidConfig, "profile", new_callable=mock.PropertyMock, return_value=fast_profile),
                mock.patch.object(eng, "build_qemu_command", side_effect=fake_build_cmd),
                mock.patch.dict(
                    os.environ,
                    {"FAKE_QEMU_BOOT_DELAY": "0.4", "FAKE_QEMU_QMP_LOG": str(qmp_log)},
                ),
            ):
                eng.start_watchdog(poll_sec=0.2)
                res = eng.start(backend_override="qemu-tcg")
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["state"], "starting")
                # Verify port conflict was avoided automatically!
                self.assertNotEqual(res["ports"]["vnc"], self.cfg.vnc_port)
                self.assertNotEqual(res["ports"]["qmp"], self.cfg.qmp_port)

                # Wait for async boot + RFB attach
                deadline = time.time() + 5.0
                while eng.state != "running" and time.time() < deadline:
                    time.sleep(0.05)
                self.assertEqual(eng.state, "running")
                self.assertTrue(eng.rfb.connected)
                self.assertIn("engine_rfb_ready", events)

                # Wait for idle auto-freeze watchdog (>1.0s)
                deadline = time.time() + 4.0
                while eng.state != "frozen" and time.time() < deadline:
                    time.sleep(0.1)
                self.assertEqual(eng.state, "frozen")
                self.assertEqual(eng.freeze_count, 1)
                self.assertIn("engine_auto_freeze", events)

                # Verify CRITICAL BUG FIX: `balloon` MUST execute BEFORE `stop` (with query-balloon convergence)!
                qmp_seq = json.loads(qmp_log.read_text(encoding="utf-8"))
                self.assertEqual(qmp_seq[0], "balloon")
                self.assertIn("stop", qmp_seq)
                self.assertLess(qmp_seq.index("balloon"), qmp_seq.index("stop"))

                # Sending tap while frozen must auto-wake (`cont` -> `balloon`) and deliver tap!
                tap_res = eng.send_tap(60, 120)
                self.assertTrue(tap_res["ok"])
                self.assertEqual(eng.state, "running")
                self.assertIn("engine_auto_wake", events)
                qmp_seq2 = json.loads(qmp_log.read_text(encoding="utf-8"))
                stop_idx = qmp_seq2.index("stop")
                self.assertEqual(qmp_seq2[stop_idx + 1 : stop_idx + 3], ["cont", "balloon"])

                stop_res = eng.stop()
                self.assertTrue(stop_res["ok"])
                self.assertEqual(eng.state, "stopped")
        finally:
            eng.stop_watchdog()
            eng.stop()
            blocker_vnc.close()
            blocker_qmp.close()

    def test_qemu_immediate_crash_captured_cleanly(self) -> None:
        """If QEMU crashes immediately on boot, engine transitions to error fast & records qemu.log tail."""
        self.cfg.default_base_image.write_bytes(b"BASE")
        self.cfg.overlay_image.write_bytes(b"OVL")
        events: list[str] = []
        eng = AndroidMicroEngine(self.cfg, on_state_change=lambda r: events.append(r))
        fake_qemu_script = str(ROOT_DIR / "tests" / "fake_qemu_sim.py")

        try:
            with (
                mock.patch.object(
                    eng, "build_qemu_command", return_value=[sys.executable, fake_qemu_script]
                ),
                mock.patch.dict(os.environ, {"FAKE_QEMU_CRASH": "1"}),
            ):
                res = eng.start(backend_override="qemu-tcg")
                self.assertTrue(res["ok"])
                deadline = time.time() + 3.0
                while eng.state == "starting" and time.time() < deadline:
                    time.sleep(0.05)
                self.assertEqual(eng.state, "error")
                self.assertIn("missing kernel", eng.last_error)
                self.assertIn("engine_error", events)
        finally:
            eng.stop_watchdog()
            eng.stop()

    def test_daemon_spawn_live_cli_and_clean_stop_no_deadlock(self) -> None:
        """Real subprocess test: `musedroid serve --daemon --demo` -> CLI commands -> `musedroid stop` without deadlock."""
        port = _free_port()
        url = f"http://127.0.0.1:{port}"
        cli = [sys.executable, str(ROOT_DIR / "musedroid.py"), "--home", str(self.home), "--url", url]

        # 1. Start daemon in --demo mode
        p_start = subprocess.run(
            cli + ["serve", "--daemon", "--port", str(port), "--demo"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15.0,
            check=False,
        )
        self.assertEqual(p_start.returncode, 0, p_start.stdout.decode() + p_start.stderr.decode())
        start_info = json.loads(p_start.stdout.decode("utf-8"))
        self.assertTrue(start_info["ok"])
        pid_file = self.home / "run" / "musedroid.pid"
        self.assertTrue(pid_file.exists())

        try:
            # 2. Check brief (compact Muse AI summary)
            p_brief = subprocess.run(cli + ["brief"], stdout=subprocess.PIPE, timeout=10.0, check=True)
            brief = json.loads(p_brief.stdout.decode("utf-8"))
            self.assertEqual(brief["mode"], "android")
            self.assertEqual(brief["engine"]["backend"], "demo-rfb")

            # 3. Tap demo screen & capture live PNG screenshot
            time.sleep(0.25)
            p_tap = subprocess.run(cli + ["tap", "70", "210"], stdout=subprocess.PIPE, timeout=10.0, check=True)
            self.assertTrue(json.loads(p_tap.stdout.decode())["ok"])

            shot = self.home / "demo_shot.png"
            p_shot = subprocess.run(cli + ["screenshot", str(shot)], stdout=subprocess.PIPE, timeout=10.0, check=True)
            self.assertTrue(json.loads(p_shot.stdout.decode())["ok"])
            self.assertTrue(shot.read_bytes().startswith(b"\x89PNG"))
        finally:
            # 4. Graceful stop MUST exit quickly (no SIGINT/SIGTERM/shutdown deadlock!)
            t0 = time.time()
            p_stop = subprocess.run(cli + ["stop"], stdout=subprocess.PIPE, timeout=8.0, check=False)
            elapsed = time.time() - t0
            self.assertEqual(p_stop.returncode, 0, p_stop.stdout.decode())
            self.assertLess(elapsed, 5.0)
            # Wait briefly for daemon process cleanup
            time.sleep(0.4)
            self.assertFalse(pid_file.exists())

    def test_security_edge_cases_range_streaming_apk_cleanup_and_ws_fragmentation(self) -> None:
        ctrl = PhoneController(self.cfg)
        srv = MuseDroidHTTPServer(("127.0.0.1", 0), ctrl)
        port = srv.server_address[1]
        base = f"http://127.0.0.1:{port}"
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()

        try:
            # 1. URL XSS scheme blocked cleanly with 400
            with self.assertRaises(ValueError):
                sanitize_url("javascript:alert(1)")
            req_xss = urllib.request.Request(
                f"{base}/api/app/open",
                data=json.dumps({"app": "browser", "url": "javascript:alert(1)"}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_xss)
            self.assertEqual(ctx.exception.code, 400)

            # 2. Malformed IDs return 400 (never 500)
            for method, path in [("DELETE", "/api/notes/abc"), ("PUT", "/api/alarms/xyz")]:
                req = urllib.request.Request(f"{base}{path}", data=b"{}", headers={"Content-Type": "application/json"}, method=method)
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req)
                self.assertEqual(ctx.exception.code, 400)

            # 3. APK upload & physical file cleanup on uninstall
            apk_b64 = base64.b64encode(b"PK\x03\x04test-apk-bytes").decode("ascii")
            res_up = ctrl.upload_and_install_apk("sample.apk", base64.b64decode(apk_b64))
            apk_disk_path = Path(res_up["app"]["launch_target"])
            self.assertTrue(apk_disk_path.exists())
            self.assertTrue(ctrl.remove_app("apk.sample"))
            self.assertFalse(apk_disk_path.exists())

            # 4. Suffix Range bytes=-5 & invalid Range header on chunked media stream
            media_b64 = base64.b64encode(b"ABCDEFGHIJKLMNO").decode("ascii")
            m = ctrl.add_media("StreamTest", "video", filename="vid.mp4", content_b64=media_b64)
            req_suf = urllib.request.Request(f"{base}{m['source_ref']}", headers={"Range": "bytes=-5"})
            with urllib.request.urlopen(req_suf) as r:
                self.assertEqual(r.status, 206)
                self.assertEqual(r.read(), b"KLMNO")
            req_bad = urllib.request.Request(f"{base}{m['source_ref']}", headers={"Range": "bytes=foo-bar"})
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_bad)
            self.assertEqual(ctx.exception.code, 400)

            # 5. ADB shell metacharacter escaping & keyevent validation
            adb = ADBBridge("127.0.0.1:5555")
            captured_cmds: list[str] = []
            with mock.patch.object(adb, "shell", side_effect=lambda c, timeout=8.0: (captured_cmds.append(c) or True, "ok")):
                adb.input_text("hi $USER `id`; rm -rf /")
                self.assertIn("\\$USER", captured_cmds[-1])
                self.assertIn("\\`id\\`", captured_cmds[-1])
                self.assertIn("\\;", captured_cmds[-1])
                ok_bad, _ = adb.keyevent("3;reboot")
                self.assertFalse(ok_bad)

            # 6. WebSocket fragmented client message reassembly (FIN=0 + continuation frame)
            ws_sock = socket.create_connection(("127.0.0.1", port), timeout=3.0)
            try:
                ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
                ws_sock.sendall(
                    f"GET /ws HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
                    f"Connection: Upgrade\r\nSec-WebSocket-Key: {ws_key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode()
                )
                hdr = b""
                while b"\r\n\r\n" not in hdr:
                    hdr += ws_sock.recv(1024)
                self.assertIn(b"101 Switching Protocols", hdr)
                # Drain initial state frame
                _init = ws_recv_frame(ws_sock)

                # Send fragmented JSON `{"type":"ping"}` split across 2 masked client frames
                part1, part2 = b'{"type":', b'"ping"}'
                mask = b"\x12\x34\x56\x78"
                def _mask(b: bytes) -> bytes:
                    return bytes(b[i] ^ mask[i & 3] for i in range(len(b)))
                f1 = struct.pack("!BB", 0x01, 0x80 | len(part1)) + mask + _mask(part1)  # FIN=0, opcode=1
                f2 = struct.pack("!BB", 0x80, 0x80 | len(part2)) + mask + _mask(part2)  # FIN=1, opcode=0
                ws_sock.sendall(f1 + f2)
                op, resp_data = ws_recv_frame(ws_sock)
                self.assertEqual(op, 1)
                self.assertEqual(json.loads(resp_data.decode())["type"], "pong")
            finally:
                ws_sock.close()
        finally:
            srv.shutdown_clean()
            ctrl.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
