#!/usr/bin/env python3
"""MuseDroid CLI & Daemon: Ultra-Lightweight Hybrid Linux Android Phone for Meta Muse."""

from __future__ import annotations

import argparse
import base64
import json
import os
import signal
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core import __version__
from core.config import PROFILES, MuseDroidConfig
from core.phone_os import PhoneController
from core.probe import probe_host
from core.server import MuseDroidHTTPServer


def _api_call(
    base_url: str,
    path: str,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    raw: bool = False,
) -> Any:
    url = base_url.rstrip("/") + path
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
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
            "error": f"无法连接 MuseDroid 服务 ({base_url}): {exc.reason}。请先运行 `musedroid serve`。",
        }


def _print(obj: Any, as_json: bool = False) -> None:
    if as_json or isinstance(obj, (dict, list)):
        print(json.dumps(obj, indent=2, ensure_ascii=False))
    else:
        print(obj)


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
    cfg.save()

    ctrl = PhoneController(cfg)
    server = MuseDroidHTTPServer((cfg.host, cfg.port), ctrl)

    def _handle_sig(_signum: int, _frame: Any) -> None:
        server.shutdown_clean()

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
    print(f"  Home Dir      : {cfg.home_dir}")
    print(f"  Profile       : {cfg.profile.name} ({cfg.profile.ram_mb}MB RAM, {cfg.profile.width}x{cfg.profile.height})")
    print(f"  Host Env      : {caps.os_name}/{caps.arch} ({caps.container_runtime})")
    print(f"  Best Backend  : {caps.recommended_backend} (available: {', '.join(caps.available_backends)})")
    print(f"  Daemon Memory : {tel['daemon_rss_mb']} MB RSS | Disk: {tel['disk']['total_mb']} MB")
    print("  Open the URL above in Muse's Chromium browser to view & use the Android phone.")
    sys.stdout.flush()

    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        ctrl.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--url", default=argparse.SUPPRESS)
    common.add_argument("--home", default=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p = argparse.ArgumentParser(
        prog="musedroid",
        description="MuseDroid: Ultra-Lightweight Hybrid Linux Android Phone & Micro-Emulator",
    )
    p.add_argument("--url", default=os.environ.get("MUSEDROID_URL", "http://127.0.0.1:8765"))
    p.add_argument("--home", default=None, help="MuseDroid data directory (default ~/.musedroid)")
    p.add_argument("--json", action="store_true", help="Output raw JSON")

    sub = p.add_subparsers(dest="command", required=True)

    # serve
    sp = sub.add_parser("serve", parents=[common], help="Start MuseDroid web/API/engine server")
    sp.add_argument("--host", default=None)
    sp.add_argument("--port", type=int, default=None)
    sp.add_argument("--profile", choices=list(PROFILES.keys()), default=None)
    sp.add_argument("--backend", default=None)
    sp.add_argument("--remote-adb", default=None)
    sp.add_argument("--base-image", default=None)

    # probe & status
    sub.add_parser("probe", parents=[common], help="Probe Linux host virtualization & container capabilities")
    sub.add_parser("status", parents=[common], help="Show live phone, engine, memory & disk telemetry")

    # mode & open
    mp = sub.add_parser("mode", parents=[common], help="Switch phone mode (virtual | android)")
    mp.add_argument("target", choices=["virtual", "android"])

    op = sub.add_parser("open", parents=[common], help="Open a virtual phone app (home/browser/video/notes/messages/gallery/apps/clock/calculator/settings/android-engine)")
    op.add_argument("app")
    op.add_argument("--target-url", dest="target_url", default=None)
    op.add_argument("--title", default=None)

    # notes
    np = sub.add_parser("note", parents=[common], help="Manage phone notes")
    nsub = np.add_subparsers(dest="note_cmd", required=True)
    nsub.add_parser("list", parents=[common])
    na = nsub.add_parser("add", parents=[common])
    na.add_argument("title")
    na.add_argument("body")
    na.add_argument("--pin", action="store_true")
    nd = nsub.add_parser("delete", parents=[common])
    nd.add_argument("id", type=int)

    # messages
    msgp = sub.add_parser("msg", parents=[common], help="Send or list phone messages / Muse diary")
    msub = msgp.add_subparsers(dest="msg_cmd", required=True)
    msub.add_parser("list", parents=[common])
    ms = msub.add_parser("send", parents=[common])
    ms.add_argument("body")
    ms.add_argument("--sender", default="Muse")

    # engine lifecycle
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

    # touch / input / screenshot
    tp = sub.add_parser("tap", parents=[common], help="Tap coordinates on Real Android screen")
    tp.add_argument("x", type=int)
    tp.add_argument("y", type=int)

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

    # apk
    ap = sub.add_parser("apk", parents=[common], help="Install an .apk file into MuseDroid")
    asub = ap.add_subparsers(dest="apk_cmd", required=True)
    ai = asub.add_parser("install", parents=[common])
    ai.add_argument("path")

    # compact
    sub.add_parser("compact", parents=[common], help="Compact SQLite DB & zstd-recompress offline qcow2 image")

    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "serve":
        return cmd_serve(args)

    if args.command == "probe":
        cfg = MuseDroidConfig.load(args.home)
        caps = probe_host(cfg.home_dir).to_dict()
        _print(caps, as_json=True)
        return 0

    base = args.url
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
        return 0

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
        return 0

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

    if args.command == "tap":
        res = _api_call(base, "/api/engine/tap", "POST", {"x": args.x, "y": args.y})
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
        b64 = base64.b64encode(fpath.read_bytes()).decode("ascii")
        res = _api_call(
            base,
            "/api/apps/apk",
            "POST",
            {"filename": fpath.name, "content_b64": b64, "actor": "muse"},
        )
        _print(res, as_json=True)
        return 0 if res.get("ok") else 1

    if args.command == "compact":
        res = _api_call(base, "/api/storage/compact", "POST", {"actor": "muse"})
        _print(res, as_json=True)
        return 0 if res.get("ok") else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
