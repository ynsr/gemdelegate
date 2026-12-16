"""mcp_stdio.py: Stdlib-only MCP JSON-RPC 2.0 stdio server exposing 2 task-queue tools."""

from __future__ import annotations

import json
import math
import sys
from collections.abc import Callable
from typing import Any, TextIO, cast

from filelock import Timeout

from . import __version__
from .task_queue import TaskOutcome, report_task_done, report_task_progress

PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "report_task_progress",
        "description": (
            "Report in-flight task progress every ~10 minutes to reset the 15-minute inactivity timeout."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "progress_percent": {"type": "number", "minimum": 0, "maximum": 100},
                "status_summary": {"type": "string"},
                "estimated_remaining_seconds": {"type": "integer", "minimum": 0},
            },
            "required": ["task_id", "progress_percent", "status_summary"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "report_task_done",
        "description": "Report task completion, summary, and modified files back to gemdelegate.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "outcome": {"type": "string", "enum": ["completed", "blocked", "failed"]},
                "summary": {"type": "string"},
                "changed_files": {"type": "array", "items": {"type": "string"}},
                "commands_run": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["task_id", "outcome", "summary"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
]


def _tool_result(payload: Any, *, is_error: bool = False) -> dict[str, Any]:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _dispatch_tool_call(
    tool_name: Any,
    arguments: Any,
    *,
    now_fn: Callable[[], float] | None = None,
) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        return _tool_result("tool arguments must be a JSON object", is_error=True)

    now = now_fn() if now_fn is not None else None

    if tool_name == "report_task_progress":
        task_id = arguments.get("task_id")
        progress_percent = arguments.get("progress_percent")
        status_summary = arguments.get("status_summary")
        estimated_remaining_seconds = arguments.get("estimated_remaining_seconds")
        if not isinstance(task_id, str) or not task_id.strip():
            return _tool_result("missing required string argument: task_id", is_error=True)
        if (
            isinstance(progress_percent, bool)
            or not isinstance(progress_percent, (int, float))
            or not math.isfinite(float(progress_percent))
            or float(progress_percent) < 0.0
            or float(progress_percent) > 100.0
        ):
            return _tool_result("progress_percent must be a finite number between 0 and 100", is_error=True)
        if not isinstance(status_summary, str):
            return _tool_result("missing required string argument: status_summary", is_error=True)
        if estimated_remaining_seconds is not None and (
            isinstance(estimated_remaining_seconds, bool)
            or not isinstance(estimated_remaining_seconds, int)
            or estimated_remaining_seconds < 0
        ):
            return _tool_result("estimated_remaining_seconds must be an integer >= 0", is_error=True)
        try:
            prog = report_task_progress(
                task_id.strip(),
                progress_percent=float(progress_percent),
                status_summary=status_summary,
                estimated_remaining_seconds=estimated_remaining_seconds,
                now=now,
            )
        except (ValueError, OSError, Timeout) as exc:
            return _tool_result(str(exc), is_error=True)
        return _tool_result(
            {
                "ok": True,
                "task_id": task_id.strip(),
                "progress_percent": prog.progress_percent,
                "reported_at": prog.reported_at,
            }
        )

    if tool_name == "report_task_done":
        task_id = arguments.get("task_id")
        outcome = arguments.get("outcome")
        summary = arguments.get("summary")
        changed_files = arguments.get("changed_files")
        commands_run = arguments.get("commands_run")
        if not isinstance(task_id, str) or not task_id.strip():
            return _tool_result("missing required string argument: task_id", is_error=True)
        if outcome not in ("completed", "blocked", "failed"):
            return _tool_result("outcome must be one of: completed, blocked, failed", is_error=True)
        if not isinstance(summary, str):
            return _tool_result("missing required string argument: summary", is_error=True)
        if changed_files is not None and (
            not isinstance(changed_files, list) or not all(isinstance(x, str) for x in changed_files)
        ):
            return _tool_result("changed_files must be a list of strings", is_error=True)
        if commands_run is not None and (
            not isinstance(commands_run, list) or not all(isinstance(x, str) for x in commands_run)
        ):
            return _tool_result("commands_run must be a list of strings", is_error=True)
        try:
            rep = report_task_done(
                task_id.strip(),
                outcome=cast(TaskOutcome, outcome),
                summary=summary,
                changed_files=changed_files,
                commands_run=commands_run,
                now=now,
            )
        except (ValueError, OSError, Timeout) as exc:
            return _tool_result(str(exc), is_error=True)
        return _tool_result(
            {
                "ok": True,
                "task_id": task_id.strip(),
                "outcome": rep.outcome,
                "reported_at": rep.reported_at,
            }
        )

    return _tool_result(f"unknown tool: {tool_name!r}", is_error=True)


def handle_jsonrpc_message(
    msg: dict[str, Any],
    *,
    now_fn: Callable[[], float] | None = None,
) -> dict[str, Any] | None:
    """Process a single JSON-RPC 2.0 request/notification dict; return response dict or None."""
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}

    has_id = "id" in msg
    req_id = msg.get("id")
    method = msg.get("method")
    params = {} if msg.get("params") is None else msg["params"]

    if not isinstance(method, str):
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "Invalid Request"}}

    if method == "notifications/initialized" or (method.startswith("notifications/") and not has_id):
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "gemdelegate", "version": __version__},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        if not isinstance(params, dict):
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Invalid params"}}
        result = _dispatch_tool_call(params.get("name"), params.get("arguments", {}), now_fn=now_fn)
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    if not has_id:
        return None
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def run_stdio_server(
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    *,
    now_fn: Callable[[], float] | None = None,
) -> None:
    """Run newline-delimited JSON-RPC 2.0 MCP server on stdin/stdout (logs to stderr only)."""
    inp = stdin if stdin is not None else sys.stdin
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr

    for raw_line in inp:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            err.write(f"mcp-stdio parse error: {exc}\n")
            err.flush()
            resp: dict[str, Any] | None = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            }
        else:
            try:
                resp = handle_jsonrpc_message(msg, now_fn=now_fn)
            except Exception as exc:
                err.write(f"mcp-stdio internal error: {exc}\n")
                err.flush()
                if isinstance(msg, dict) and "id" in msg:
                    resp = {
                        "jsonrpc": "2.0",
                        "id": msg.get("id"),
                        "error": {"code": -32603, "message": f"Internal error: {exc}"},
                    }
                else:
                    resp = None
        if resp is not None:
            out.write(json.dumps(resp, ensure_ascii=False) + "\n")
            out.flush()
