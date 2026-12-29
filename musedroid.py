#!/usr/bin/env python3
"""MuseDroid CLI, Daemon & MCP Server: Ultra-Lightweight Hybrid Linux Android Phone for Meta Muse."""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import quote, urlparse

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core import __version__
from core.config import PROFILES, MuseDroidConfig
from core.mcp_server import run_stdio_mcp
from core.phone_os import PhoneController
from core.probe import probe_host
from core.server import MuseDroidHTTPServer

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _open_url(req: urllib.request.Request, timeout: float = 30.0) -> Any:
    """Bypass HTTP_PROXY/Sentinel for localhost calls so Meta Muse CLI never breaks!"""
    host = (urlparse(req.full_url).hostname or "").lower()
    if host in ("127.0.0.1", "localhost", "::1"):
        return _NO_PROXY_OPENER.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def _api_call(
    base_url: str,
    path: str,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    raw: bool = False,
    timeout: float = 30.0,
    binary_body: Optional[bytes] = None,
) -> Any:
    url = base_url.rstrip("/") + path
    data = None
    headers: Dict[str, str] = {}
    if binary_body is not None:
        data = binary_body
        headers["Content-Type"] = "application/octet-stream"
    elif payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _open_url(req, timeout=timeout) as resp:
            body = resp.read()
            if raw:
                return body
            return json.loads(body.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        try:
            return json.loads(err_body)
        except ValueError:
            return {"ok": False, "error": f"HTTP {exc.code}: {err_body}"}
    except urllib.error.URLError as exc:
        return {
            "ok": False,
            "error": f"无法连接 MuseDroid 服务 ({base_url}): {exc.reason}。请先运行 `musedroid serve --daemon`。",
        }


def _print(obj: Any, as_json: bool = False) -> None:
    if as_json or isinstance(obj, (dict, list)):
        print(json.dumps(obj, indent=2, ensure_ascii=False))
    else:
        print(obj)


def _spawn_daemon(args: argparse.Namespace, cfg: MuseDroidConfig) -> int:
    """Launch MuseDroid cleanly in background (idempotent & safe for Meta Muse ephemeral shells)."""
    probe_host_ip = "127.0.0.1" if cfg.host in ("0.0.0.0", "::", "") else cfg.host
    target_url = f"http://{probe_host_ip}:{cfg.port}"

    # Idempotency check: if already healthy on this port, do NOT spawn a colliding duplicate!
    existing = _api_call(target_url, "/api/health", timeout=1.0)
    if isinstance(existing, dict) and existing.get("ok"):
        pid_file = cfg.runtime_dir / "musedroid.pid"
        pid = int(pid_file.read_text().strip()) if pid_file.exists() and pid_file.read_text().strip().isdigit() else None
        _print(
            {
                "ok": True,
                "already_running": True,
                "pid": pid,
                "url": target_url,
                "home_dir": str(cfg.home_dir),
            },
            as_json=True,
        )
        return 0

    log_path = cfg.runtime_dir / "daemon.log"
    cmd = [sys.executable, str(Path(__file__).resolve()), "--home", str(cfg.home_dir), "serve"]
    if args.host:
        cmd.extend(["--host", args.host])
    if args.port:
        cmd.extend(["--port", str(args.port)])
    if args.profile:
        cmd.extend(["--profile", args.profile])
    if args.backend:
        cmd.extend(["--backend", args.backend])
    if args.remote_adb:
        cmd.extend(["--remote-adb", args.remote_adb])
    if args.base_image:
        cmd.extend(["--base-image", args.base_image])
    if getattr(args, "iso", None):
        cmd.extend(["--iso", args.iso])
    if getattr(args, "demo", False):
        cmd.append("--demo")

    popen_kwargs: Dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        popen_kwargs["start_new_session"] = True

    with open(log_path, "wb") as log_fp:
        popen_kwargs["stdout"] = log_fp
        popen_kwargs["stderr"] = subprocess.STDOUT
        proc = subprocess.Popen(cmd, **popen_kwargs)

    deadline = time.time() + 8.0
    healthy = False
    while time.time() < deadline:
        if proc.poll() is not None:
            break
        res = _api_call(target_url, "/api/health", timeout=1.0)
        if isinstance(res, dict) and res.get("ok") and proc.poll() is None:
            healthy = True
            break
        time.sleep(0.2)

    if healthy:
        _print(
            {
                "ok": True,
                "pid": proc.pid,
                "url": target_url,
                "home_dir": str(cfg.home_dir),
                "log_file": str(log_path),
            },
            as_json=True,
        )
        return 0

    tail = log_path.read_text(encoding="utf-8", errors="replace")[-500:] if log_path.exists() else ""
    _print(
        {"ok": False, "error": "Daemon failed to become healthy", "pid": proc.pid, "log": tail},
        as_json=True,
    )
    return 1


def cmd_serve(args: argparse.Namespace) -> int:
    cfg = MuseDroidConfig.load(args.home)
    if args.host:
        cfg.host = args.host
    if args.port:
        cfg.port = args.port
    if args.profile and args.profile in PROFILES:
        cfg.profile_name = args.profile
    if args.backend:
        cfg.preferred_backend = args.backend
    if args.remote_adb:
        cfg.remote_adb_target = args.remote_adb
    if args.base_image:
        cfg.base_image_path = args.base_image
    if getattr(args, "iso", None):
        cfg.iso_path = args.iso
    cfg.save()

    if getattr(args, "daemon", False):
        return _spawn_daemon(args, cfg)

    ctrl = PhoneController(cfg)
    if getattr(args, "demo", False):
        ctrl.engine.start("demo-rfb")
        ctrl.active_mode = "android"
        ctrl.active_app = "android-engine"

    server = MuseDroidHTTPServer((cfg.host, cfg.port), ctrl)
    pid_file = cfg.runtime_dir / "musedroid.pid"
    pid_file.write_text(str(os.getpid()), encoding="utf-8")

    shutting_down = threading.Event()

    def _handle_sig(_signum: int, _frame: Any) -> None:
        if not shutting_down.is_set():
            shutting_down.set()
            threading.Thread(target=server.shutdown_clean, daemon=True).start()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_sig)
            except (ValueError, OSError):
                pass

    caps = ctrl.engine.caps
    tel = ctrl.get_telemetry()
    print(f"MuseDroid v{__version__} running at http://{cfg.host}:{cfg.port}")
    print(f"  PID           : {os.getpid()}")
    print(f"  Home Dir      : {cfg.home_dir}")
    print(f"  Profile       : {cfg.profile.name} ({cfg.profile.ram_mb}MB RAM, {cfg.profile.width}x{cfg.profile.height})")
    print(f"  Host Env      : {caps.os_name}/{caps.arch} ({caps.container_runtime})")
    print(f"  Best Backend  : {caps.recommended_backend} (available: {', '.join(caps.available_backends)})")
    print(f"  Daemon Memory : {tel['daemon_rss_mb']} MB RSS | Disk: {tel['disk']['total_mb']} MB")
    print("  Open the URL above in Muse's Chromium browser to view & use the Android phone.")
    sys.stdout.flush()

    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.shutdown_clean()
        ctrl.close()
        try:
            if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_file.unlink()
        except OSError:
            pass
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    cfg = MuseDroidConfig.load(args.home)
    res = _api_call(args.url, "/api/shutdown", "POST", {}, timeout=3.0)
    if isinstance(res, dict) and res.get("ok"):
        _print(res, as_json=True)
        return 0
    pid_file = cfg.runtime_dir / "musedroid.pid"
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
            os.kill(pid, signal.SIGTERM)
            pid_file.unlink(missing_ok=True)
            _print({"ok": True, "stopped_pid": pid}, as_json=True)
            return 0
        except Exception as exc:
            _print({"ok": False, "error": str(exc)}, as_json=True)
            return 1
    _print({"ok": False, "error": "MuseDroid daemon does not appear to be running."}, as_json=True)
    return 1


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--url", default=argparse.SUPPRESS)
    common.add_argument("--home", default=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p = argparse.ArgumentParser(
        prog="musedroid",
        description="MuseDroid: Ultra-Lightweight Hybrid Linux Android Phone, Micro-Emulator & MCP Server",
    )
    p.add_argument("--url", default=os.environ.get("MUSEDROID_URL", "http://127.0.0.1:8765"))
    p.add_argument("--home", default=None, help="MuseDroid data directory (default ~/.musedroid)")
    p.add_argument("--json", action="store_true", help="Output raw JSON")

    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("serve", parents=[common], help="Start MuseDroid web/API/engine server")
    sp.add_argument("--host", default=None)
    sp.add_argument("--port", type=int, default=None)
    sp.add_argument("--profile", choices=list(PROFILES.keys()), default=None)
    sp.add_argument("--backend", default=None)
    sp.add_argument("--remote-adb", default=None)
    sp.add_argument("--base-image", default=None)
    sp.add_argument("--iso", default=None, help="Attach Android-x86 ISO for installation")
    sp.add_argument("--daemon", action="store_true", help="Detach and run in background (recommended for Muse)")
    sp.add_argument("--demo", action="store_true", help="Auto-start interactive Demo Android RFB screen")

    sub.add_parser("stop", parents=[common], help="Gracefully stop running MuseDroid daemon")
    sub.add_parser("logs", parents=[common], help="Show QEMU / daemon recent logs")
    sub.add_parser("mcp", parents=[common], help="Run zero-dependency JSON-RPC 2.0 MCP server on stdio")

    sub.add_parser("probe", parents=[common], help="Probe Linux host virtualization & container capabilities")
    sub.add_parser("status", parents=[common], help="Show live phone, engine, memory & disk telemetry")
    sub.add_parser("brief", parents=[common], help="Ultra-compact low-token summary for Meta Muse AI")

    mp = sub.add_parser("mode", parents=[common], help="Switch phone mode (virtual | android)")
    mp.add_argument("target", choices=["virtual", "android"])

    op = sub.add_parser("open", parents=[common], help="Open a virtual phone app")
    op.add_argument("app")
    op.add_argument("--target-url", dest="target_url", default=None)
    op.add_argument("--title", default=None)

    rp = sub.add_parser("reader", parents=[common], help="Fetch a public webpage in clean Mobile Reader Mode")
    rp.add_argument("target_url")

    np = sub.add_parser("note", parents=[common], help="Manage phone notes")
    nsub = np.add_subparsers(dest="note_cmd", required=True)
    nsub.add_parser("list", parents=[common])
    na = nsub.add_parser("add", parents=[common])
    na.add_argument("title")
    na.add_argument("body")
    na.add_argument("--pin", action="store_true")
    nd = nsub.add_parser("delete", parents=[common])
    nd.add_argument("id", type=int)

    msgp = sub.add_parser("msg", parents=[common], help="Send or list phone messages / Muse diary")
    msub = msgp.add_subparsers(dest="msg_cmd", required=True)
    msub.add_parser("list", parents=[common])
    ms = msub.add_parser("send", parents=[common])
    ms.add_argument("body")
    ms.add_argument("--sender", default="Muse")

    ep = sub.add_parser("engine", parents=[common], help="Control Real Android micro-emulator engine")
    esub = ep.add_subparsers(dest="eng_cmd", required=True)
    es = esub.add_parser("start", parents=[common])
    es.add_argument("--backend", default=None)
    esub.add_parser("stop", parents=[common])
    esub.add_parser("freeze", parents=[common])
    esub.add_parser("wake", parents=[common])
    esub.add_parser("tune", parents=[common])
    esub.add_parser("status", parents=[common])
    ea = esub.add_parser("attach-vnc", parents=[common])
    ea.add_argument("--host", default="127.0.0.1")
    ea.add_argument("--port", type=int, default=5901)

    uip = sub.add_parser("ui", parents=[common], help="Dump compact Accessibility UI tree (@e1..@eN)")
    uip.add_argument("--all", dest="include_all", action="store_true")

    tp = sub.add_parser("tap", parents=[common], help="Tap by coordinates (x y) OR semantic --text / --ref / --id")
    tp.add_argument("x", nargs="?", type=int, default=None)
    tp.add_argument("y", nargs="?", type=int, default=None)
    tp.add_argument("--text", default=None)
    tp.add_argument("--ref", default=None)
    tp.add_argument("--id", dest="res_id", default=None)

    sw = sub.add_parser("swipe", parents=[common], help="Swipe on Real Android screen")
    sw.add_argument("x1", type=int)
    sw.add_argument("y1", type=int)
    sw.add_argument("x2", type=int)
    sw.add_argument("y2", type=int)
    sw.add_argument("--duration", type=int, default=240)

    kp = sub.add_parser("key", parents=[common], help="Send Android key (home/back/recent/enter/power/...)")
    kp.add_argument("key")

    tx = sub.add_parser("text", parents=[common], help="Type text into Real Android")
    tx.add_argument("value")

    sc = sub.add_parser("screenshot", parents=[common], help="Save live Real Android PNG screenshot")
    sc.add_argument("output", help="Output PNG file path")

    ap = sub.add_parser("apk", parents=[common], help="Install an .apk file into MuseDroid (streamed upload)")
    asub = ap.add_subparsers(dest="apk_cmd", required=True)
    ai = asub.add_parser("install", parents=[common])
    ai.add_argument("path")

    pu = sub.add_parser("push", parents=[common], help="Push local file to Android /sdcard/Download/")
    pu.add_argument("local_path")

    pl = sub.add_parser("pull", parents=[common], help="Pull file from Android /sdcard/ to local disk")
    pl.add_argument("remote_path")
    pl.add_argument("local_path")

    sub.add_parser("compact", parents=[common], help="Compact SQLite DB & zstd-recompress offline qcow2 image")

    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "serve":
        return cmd_serve(args)
    if args.command == "stop":
        return cmd_stop(args)

    if args.command == "probe":
        cfg = MuseDroidConfig.load(args.home)
        caps = probe_host(cfg.home_dir).to_dict()
        _print(caps, as_json=True)
        return 0

    base = args.url
    if args.command == "mcp":
        return run_stdio_mcp(lambda path, method, payload, raw: _api_call(base, path, method, payload, raw))

    if args.command == "logs":
        res = _api_call(base, "/api/engine/logs")
        _print(res, as_json=True)
        return 0 if res.get("ok") else 1

    if args.command == "brief":
        res = _api_call(base, "/api/muse/brief")
        _print(res, as_json=True)
        return 0 if res.get("ok", True) is not False else 1

    if args.command == "reader":
        res = _api_call(base, f"/api/browser/reader?url={quote(args.target_url, safe='')}")
        _print(res, as_json=True)
        return 0 if res.get("ok") else 1

    if args.command == "status":
        res = _api_call(base, "/api/state")
        if args.json:
            _print(res, as_json=True)
        elif res.get("telemetry"):
            summary = {
                "mode": res.get("mode"),
                "active_app": res.get("active_app"),
                "engine_state": res.get("engine", {}).get("state"),
                "backend": res.get("engine", {}).get("active_backend")
                or res.get("capabilities", {}).get("recommended_backend"),
                "telemetry": res.get("telemetry"),
            }
            _print(summary, as_json=True)
        else:
            _print(res, as_json=True)
        return 0 if res.get("ok", True) is not False else 1

    if args.command == "mode":
        res = _api_call(base, "/api/mode", "POST", {"mode": args.target, "actor": "muse"})
        _print(res, as_json=True)
        return 0 if res.get("ok") else 1

    if args.command == "open":
        res = _api_call(
            base,
            "/api/app/open",
            "POST",
            {"app": args.app, "url": args.target_url, "title": args.title, "actor": "muse"},
        )
        _print(res, as_json=True)
        return 0 if res.get("ok") else 1

    if args.command == "note":
        if args.note_cmd == "list":
            res = _api_call(base, "/api/notes")
        elif args.note_cmd == "add":
            res = _api_call(
                base,
                "/api/notes",
                "POST",
                {"title": args.title, "body": args.body, "pinned": args.pin, "actor": "muse"},
            )
        else:
            res = _api_call(base, f"/api/notes/{args.id}", "DELETE")
        _print(res, as_json=True)
        return 0 if res.get("ok", True) is not False else 1

    if args.command == "msg":
        if args.msg_cmd == "list":
            res = _api_call(base, "/api/messages")
        else:
            res = _api_call(
                base,
                "/api/messages",
                "POST",
                {"sender": args.sender, "body": args.body, "actor": "muse"},
            )
        _print(res, as_json=True)
        return 0 if res.get("ok", True) is not False else 1

    if args.command == "engine":
        if args.eng_cmd == "status":
            res = _api_call(base, "/api/engine/status")
        elif args.eng_cmd == "start":
            res = _api_call(base, "/api/engine/start", "POST", {"backend": args.backend, "actor": "muse"})
        elif args.eng_cmd == "attach-vnc":
            res = _api_call(base, "/api/engine/attach-vnc", "POST", {"host": args.host, "port": args.port})
        else:
            res = _api_call(base, f"/api/engine/{args.eng_cmd}", "POST", {"actor": "muse"})
        _print(res, as_json=True)
        return 0 if res.get("ok", True) is not False else 1

    if args.command == "ui":
        qs = "?all=1" if args.include_all else ""
        res = _api_call(base, f"/api/engine/ui{qs}")
        _print(res, as_json=True)
        return 0 if res.get("ok") else 1

    if args.command == "tap":
        if args.text or args.ref or args.res_id:
            res = _api_call(
                base,
                "/api/engine/find-tap",
                "POST",
                {"text": args.text, "ref": args.ref, "id": args.res_id},
            )
        elif args.x is not None and args.y is not None:
            res = _api_call(base, "/api/engine/tap", "POST", {"x": args.x, "y": args.y})
        else:
            _print({"ok": False, "error": "Provide either `x y` or `--text` / `--ref` / `--id`"}, as_json=True)
            return 1
        _print(res, as_json=True)
        return 0 if res.get("ok") else 1

    if args.command == "swipe":
        res = _api_call(
            base,
            "/api/engine/swipe",
            "POST",
            {"x1": args.x1, "y1": args.y1, "x2": args.x2, "y2": args.y2, "duration_ms": args.duration},
        )
        _print(res, as_json=True)
        return 0 if res.get("ok") else 1

    if args.command == "key":
        res = _api_call(base, "/api/engine/key", "POST", {"key": args.key})
        _print(res, as_json=True)
        return 0 if res.get("ok") else 1

    if args.command == "text":
        res = _api_call(base, "/api/engine/text", "POST", {"text": args.value})
        _print(res, as_json=True)
        return 0 if res.get("ok") else 1

    if args.command == "screenshot":
        data = _api_call(base, "/api/engine/screen.png", raw=True)
        if isinstance(data, bytes) and data.startswith(b"\x89PNG"):
            out_path = Path(args.output)
            out_path.write_bytes(data)
            _print({"ok": True, "path": str(out_path.resolve()), "bytes": len(data)}, as_json=True)
            return 0
        _print(data, as_json=True)
        return 1

    if args.command == "apk":
        fpath = Path(args.path).expanduser()
        if not fpath.exists():
            _print({"ok": False, "error": f"APK file not found: {fpath}"}, as_json=True)
            return 1
        res = _api_call(
            base,
            f"/api/apps/apk?filename={quote(fpath.name)}&actor=muse",
            "POST",
            binary_body=fpath.read_bytes(),
        )
        _print(res, as_json=True)
        return 0 if res.get("ok") else 1

    if args.command == "push":
        fpath = Path(args.local_path).expanduser()
        if not fpath.exists():
            _print({"ok": False, "error": f"File not found: {fpath}"}, as_json=True)
            return 1
        res = _api_call(
            base,
            f"/api/engine/push?filename={quote(fpath.name)}",
            "POST",
            binary_body=fpath.read_bytes(),
        )
        _print(res, as_json=True)
        return 0 if res.get("ok") else 1

    if args.command == "pull":
        data = _api_call(base, f"/api/engine/pull?path={quote(args.remote_path, safe='/')}", raw=True)
        if isinstance(data, bytes):
            out = Path(args.local_path)
            out.write_bytes(data)
            _print({"ok": True, "path": str(out.resolve()), "bytes": len(data)}, as_json=True)
            return 0
        _print(data, as_json=True)
        return 1

    if args.command == "compact":
        res = _api_call(base, "/api/storage/compact", "POST", {"actor": "muse"})
        _print(res, as_json=True)
        return 0 if res.get("ok") else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
