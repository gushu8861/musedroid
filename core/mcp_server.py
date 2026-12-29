"""Zero-dependency Model Context Protocol (MCP) JSON-RPC 2.0 Server for MuseDroid.

Supports both stdio (`musedroid mcp`) and HTTP (`POST /mcp`) so Meta Muse, Claude,
Cursor, or any MCP-compatible AI agent can natively operate the Android phone.
"""

from __future__ import annotations

import base64
import json
import sys
from typing import Any, Callable, Dict, List, Optional

from . import __version__

MCP_PROTOCOL_VERSION = "2024-11-05"

MCP_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "phone_brief",
        "description": "Get a compact low-token summary of Muse's Android phone (mode, active app, RAM/disk, engine state, unread messages, recent notes).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "phone_open_app",
        "description": "Open a virtual Android app (home, browser, video, notes, messages, gallery, apps, clock, calculator, settings, android-engine) with optional URL.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app": {"type": "string"},
                "url": {"type": "string"},
                "title": {"type": "string"},
            },
            "required": ["app"],
        },
    },
    {
        "name": "phone_note_add",
        "description": "Create a persistent note on Muse's phone.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "body": {"type": "string"},
                "pinned": {"type": "boolean"},
            },
            "required": ["title", "body"],
        },
    },
    {
        "name": "phone_msg_send",
        "description": "Send a message or diary entry inside Muse's phone inbox.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "body": {"type": "string"},
                "sender": {"type": "string"},
            },
            "required": ["body"],
        },
    },
    {
        "name": "android_start",
        "description": "Start or wake the Real Android micro-engine (auto-detects KVM/Redroid/QEMU-TCG/Remote-ADB, or pass backend='demo-rfb' for built-in interactive demo).",
        "inputSchema": {
            "type": "object",
            "properties": {"backend": {"type": "string"}},
        },
    },
    {
        "name": "android_freeze",
        "description": "Freeze the Real Android engine (reclaims RAM via VirtIO balloon then pauses vCPU to 0% CPU).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "android_stop",
        "description": "Stop the Real Android engine completely to reclaim all guest RAM.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "android_ui_tree",
        "description": "Extract compact interactive Accessibility UI elements (@e1..@eN with text, id, bounds, center coords) to avoid blind pixel guessing.",
        "inputSchema": {
            "type": "object",
            "properties": {"include_all": {"type": "boolean"}},
        },
    },
    {
        "name": "android_tap",
        "description": "Tap on Android screen either by semantic target (ref='@e1', text='Settings', or id='btn_ok') OR raw pixel coordinates (x, y).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "text": {"type": "string"},
                "id": {"type": "string"},
                "x": {"type": "integer"},
                "y": {"type": "integer"},
            },
        },
    },
    {
        "name": "android_swipe",
        "description": "Swipe gesture on the Android screen from (x1, y1) to (x2, y2).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x1": {"type": "integer"},
                "y1": {"type": "integer"},
                "x2": {"type": "integer"},
                "y2": {"type": "integer"},
                "duration_ms": {"type": "integer"},
            },
            "required": ["x1", "y1", "x2", "y2"],
        },
    },
    {
        "name": "android_type",
        "description": "Type text into the focused Android input field (UTF-8 supported via clipboard paste on Android 10+).",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "android_key",
        "description": "Send an Android hardware/navigation key (home, back, recent, enter, backspace, power, volume_up, volume_down).",
        "inputSchema": {
            "type": "object",
            "properties": {"key": {"type": "string"}},
            "required": ["key"],
        },
    },
    {
        "name": "android_screenshot",
        "description": "Capture the live Android screen as a PNG image block.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "phone_browser_reader",
        "description": "Fetch a public webpage in clean mobile Reader Mode (useful when sites block iframes).",
        "inputSchema": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    },
    {
        "name": "phone_compact",
        "description": "Compact SQLite storage and offline qcow2 CoW disk images to free space.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def handle_mcp_request(
    req: Dict[str, Any],
    call_api: Callable[[str, str, Optional[Dict[str, Any]], bool], Any],
) -> Optional[Dict[str, Any]]:
    """Process one JSON-RPC 2.0 MCP message and return response dict (or None for notifications)."""
    req_id = req.get("id")
    method = req.get("method", "")
    params = req.get("params") or {}

    if method == "notifications/initialized" or (req_id is None and method.startswith("notifications/")):
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "musedroid", "version": __version__},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}

    if method == "tools/call":
        name = str(params.get("name", ""))
        args = params.get("arguments") or {}
        try:
            content = _dispatch_tool(name, args, call_api)
            return {"jsonrpc": "2.0", "id": req_id, "result": {"content": content, "isError": False}}
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error: {exc}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def _dispatch_tool(
    name: str,
    args: Dict[str, Any],
    call_api: Callable[[str, str, Optional[Dict[str, Any]], bool], Any],
) -> List[Dict[str, Any]]:
    def _json_res(obj: Any) -> List[Dict[str, Any]]:
        return [{"type": "text", "text": json.dumps(obj, ensure_ascii=False, indent=2)}]

    if name == "phone_brief":
        return _json_res(call_api("/api/muse/brief", "GET", None, False))
    if name == "phone_open_app":
        return _json_res(
            call_api(
                "/api/app/open",
                "POST",
                {"app": args["app"], "url": args.get("url"), "title": args.get("title"), "actor": "muse-mcp"},
                False,
            )
        )
    if name == "phone_note_add":
        return _json_res(
            call_api(
                "/api/notes",
                "POST",
                {"title": args["title"], "body": args["body"], "pinned": bool(args.get("pinned", False)), "actor": "muse-mcp"},
                False,
            )
        )
    if name == "phone_msg_send":
        return _json_res(
            call_api(
                "/api/messages",
                "POST",
                {"sender": args.get("sender", "Muse"), "body": args["body"], "actor": "muse-mcp"},
                False,
            )
        )
    if name == "android_start":
        return _json_res(
            call_api("/api/engine/start", "POST", {"backend": args.get("backend"), "actor": "muse-mcp"}, False)
        )
    if name == "android_freeze":
        return _json_res(call_api("/api/engine/freeze", "POST", {"actor": "muse-mcp"}, False))
    if name == "android_stop":
        return _json_res(call_api("/api/engine/stop", "POST", {"actor": "muse-mcp"}, False))
    if name == "android_ui_tree":
        qs = "?all=1" if args.get("include_all") else ""
        return _json_res(call_api(f"/api/engine/ui{qs}", "GET", None, False))
    if name == "android_tap":
        if args.get("ref") or args.get("text") or args.get("id"):
            return _json_res(
                call_api(
                    "/api/engine/find-tap",
                    "POST",
                    {"ref": args.get("ref"), "text": args.get("text"), "id": args.get("id")},
                    False,
                )
            )
        return _json_res(
            call_api("/api/engine/tap", "POST", {"x": int(args.get("x", 0)), "y": int(args.get("y", 0))}, False)
        )
    if name == "android_swipe":
        return _json_res(
            call_api(
                "/api/engine/swipe",
                "POST",
                {
                    "x1": int(args["x1"]),
                    "y1": int(args["y1"]),
                    "x2": int(args["x2"]),
                    "y2": int(args["y2"]),
                    "duration_ms": int(args.get("duration_ms", 240)),
                },
                False,
            )
        )
    if name == "android_type":
        return _json_res(call_api("/api/engine/text", "POST", {"text": str(args["text"])}, False))
    if name == "android_key":
        return _json_res(call_api("/api/engine/key", "POST", {"key": str(args["key"])}, False))
    if name == "android_screenshot":
        data = call_api("/api/engine/screen.png", "GET", None, True)
        if isinstance(data, bytes) and data.startswith(b"\x89PNG"):
            return [
                {
                    "type": "image",
                    "data": base64.b64encode(data).decode("ascii"),
                    "mimeType": "image/png",
                }
            ]
        return _json_res(data)
    if name == "phone_browser_reader":
        from urllib.parse import quote

        return _json_res(call_api(f"/api/browser/reader?url={quote(str(args['url']), safe='')}", "GET", None, False))
    if name == "phone_compact":
        return _json_res(call_api("/api/storage/compact", "POST", {"actor": "muse-mcp"}, False))
    raise ValueError(f"Unknown tool: {name}")


def run_stdio_mcp(call_api: Callable[[str, str, Optional[Dict[str, Any]], bool], Any]) -> int:
    """Serve newline-delimited JSON-RPC 2.0 MCP messages on stdin/stdout."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError as exc:
            resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        resp = handle_mcp_request(req, call_api)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0
