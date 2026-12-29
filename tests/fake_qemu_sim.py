"""Fake QEMU subprocess speaking real QMP (JSON) + real RFB 3.8 VNC for lifecycle simulation."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import socket
from core.demo_rfb import DemoAndroidRFBServer


def _parse_arg(argv: list[str], flag: str) -> str:
    for i, tok in enumerate(argv):
        if tok == flag and i + 1 < len(argv):
            return argv[i + 1]
    return ""


def main() -> int:
    argv = sys.argv[1:]
    # Check crash test env or flag
    import os

    if os.environ.get("FAKE_QEMU_CRASH") == "1":
        time.sleep(0.15)
        sys.stderr.write("qemu-system-x86_64: simulated boot failure: missing kernel\n")
        sys.stderr.flush()
        return 1

    delay = float(os.environ.get("FAKE_QEMU_BOOT_DELAY", "0.35"))
    log_qmp_path = os.environ.get("FAKE_QEMU_QMP_LOG", "")

    vnc_spec = _parse_arg(argv, "-vnc")  # e.g. 127.0.0.1:1
    qmp_spec = _parse_arg(argv, "-qmp")  # e.g. tcp:127.0.0.1:4444,server=on,wait=off

    vnc_port = 5901
    if ":" in vnc_spec:
        part = vnc_spec.split(":", 1)[1].split(",")[0]
        if part.isdigit():
            val = int(part)
            vnc_port = 5900 + val if val < 1000 else val

    qmp_port = 4444
    if "tcp:" in qmp_spec:
        host_port = qmp_spec.split("tcp:", 1)[1].split(",")[0]
        if ":" in host_port:
            qmp_port = int(host_port.rsplit(":", 1)[1])

    time.sleep(delay)

    rfb_srv = DemoAndroidRFBServer(width=180, height=320, host="127.0.0.1", port=vnc_port)
    rfb_srv.start()

    stop_evt = threading.Event()
    qmp_cmds: list[str] = []

    def _record(cmd_name: str) -> None:
        qmp_cmds.append(cmd_name)
        if log_qmp_path:
            Path(log_qmp_path).write_text(json.dumps(qmp_cmds), encoding="utf-8")

    qmp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    qmp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    qmp_sock.bind(("127.0.0.1", qmp_port))
    qmp_sock.listen(5)
    qmp_sock.settimeout(0.3)

    try:
        while not stop_evt.is_set():
            try:
                conn, _ = qmp_sock.accept()
            except socket.timeout:
                continue
            try:
                f = conn.makefile("rwb", buffering=0)
                f.write(b'{"QMP":{"version":{"qemu":{"major":8,"minor":2}}}}\n')
                for _ in range(4):
                    line = f.readline()
                    if not line:
                        break
                    obj = json.loads(line.decode("utf-8"))
                    cmd = obj.get("execute", "")
                    req_id = obj.get("id")
                    if cmd != "qmp_capabilities":
                        _record(cmd)
                    reply = {"return": {"actual": 320 * 1024 * 1024} if cmd == "query-balloon" else {}}
                    if req_id is not None:
                        reply["id"] = req_id
                    f.write((json.dumps(reply) + "\n").encode("utf-8"))
                    if cmd == "quit":
                        stop_evt.set()
                        break
            except Exception:
                pass
            finally:
                conn.close()
    finally:
        qmp_sock.close()
        rfb_srv.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
