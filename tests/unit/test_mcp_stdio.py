"""Unit tests for mcp_stdio.py (JSON-RPC 2.0 MCP stdio 2-tool server)."""

from __future__ import annotations

import io
import json

from gemdelegate.mcp_stdio import PROTOCOL_VERSION, handle_jsonrpc_message, run_stdio_server
from gemdelegate.task_queue import enqueue_task, read_task_report


def test_initialize_ping_notification_and_tools_list():
    init = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init is not None
    assert init["id"] == 1
    assert init["result"]["protocolVersion"] == PROTOCOL_VERSION
    assert init["result"]["serverInfo"]["name"] == "gemdelegate"
    assert "tools" in init["result"]["capabilities"]

    assert handle_jsonrpc_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None

    ping = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 2, "method": "ping"})
    assert ping == {"jsonrpc": "2.0", "id": 2, "result": {}}

    listed = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    assert listed is not None
    tools = {t["name"]: t for t in listed["result"]["tools"]}
    assert set(tools.keys()) == {"report_task_progress", "report_task_done"}
    assert tools["report_task_progress"]["annotations"]["readOnlyHint"] is False
    assert tools["report_task_progress"]["annotations"]["idempotentHint"] is True
    assert tools["report_task_done"]["annotations"]["readOnlyHint"] is False
    assert tools["report_task_done"]["annotations"]["destructiveHint"] is False
    assert tools["report_task_done"]["annotations"]["idempotentHint"] is True


def test_tools_call_full_lifecycle_and_errors(tmp_path):
    rec = enqueue_task(
        "Refactor foo.py",
        repo_path=tmp_path,
        workspace_roots={"": str(tmp_path.parent)},
        ttl_s=600,
        now=5000.0,
    )

    # 1. report_task_done persists report
    rep_resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "report_task_done",
                "arguments": {
                    "task_id": rec.task_id,
                    "outcome": "completed",
                    "summary": "Refactored cleanly",
                    "changed_files": ["foo.py"],
                    "commands_run": ["pytest"],
                },
            },
        },
        now_fn=lambda: 5010.0,
    )
    assert rep_resp is not None
    assert rep_resp["result"]["isError"] is False
    rep_payload = json.loads(rep_resp["result"]["content"][0]["text"])
    assert rep_payload["ok"] is True
    saved = read_task_report(rec.task_id)
    assert saved is not None
    assert saved.summary == "Refactored cleanly"

    # 4. Unknown tool -> isError=True
    unknown = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 13,
            "method": "tools/call",
            "params": {"name": "delete_everything", "arguments": {}},
        }
    )
    assert unknown is not None
    assert unknown["result"]["isError"] is True
    assert "unknown tool" in unknown["result"]["content"][0]["text"]

    # 5. Unknown method -> JSON-RPC -32601
    bad_method = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 14, "method": "resources/list"})
    assert bad_method is not None
    assert bad_method["error"]["code"] == -32601


def test_run_stdio_server_stdout_purity_and_parse_error():
    stdin = io.StringIO(
        "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                "{not valid json",
            ]
        )
        + "\n"
    )
    stdout = io.StringIO()
    stderr = io.StringIO()

    run_stdio_server(stdin=stdin, stdout=stdout, stderr=stderr)

    out_lines = stdout.getvalue().splitlines()
    assert len(out_lines) == 2
    first = json.loads(out_lines[0])
    second = json.loads(out_lines[1])
    assert first == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert second["error"]["code"] == -32700
    assert "parse error" in stderr.getvalue()


def test_tools_call_rejects_falsy_non_dict_params():
    for bad_params in ([], "", 0, False):
        resp = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": bad_params})
        assert resp is not None
        assert resp["error"]["code"] == -32602


def test_dispatch_tool_call_handles_oserror_and_timeout(monkeypatch):
    from filelock import Timeout

    def _raise_oserror(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("gemdelegate.mcp_stdio.report_task_done", _raise_oserror)
    res_os = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "report_task_done",
                "arguments": {"task_id": "t-1234", "outcome": "completed", "summary": "ok"},
            },
        }
    )
    assert res_os is not None
    assert res_os["result"]["isError"] is True
    assert "disk full" in res_os["result"]["content"][0]["text"]

    def _raise_timeout(*args, **kwargs):
        raise Timeout("t.lock")

    monkeypatch.setattr("gemdelegate.mcp_stdio.report_task_done", _raise_timeout)
    res_to = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "report_task_done",
                "arguments": {"task_id": "t-1234", "outcome": "completed", "summary": "ok"},
            },
        }
    )
    assert res_to is not None
    assert res_to["result"]["isError"] is True


def test_run_stdio_server_catches_internal_error(monkeypatch):
    def _boom(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr("gemdelegate.mcp_stdio.handle_jsonrpc_message", _boom)
    stdin = io.StringIO(json.dumps({"jsonrpc": "2.0", "id": 42, "method": "ping"}) + "\n")
    stdout = io.StringIO()
    stderr = io.StringIO()
    run_stdio_server(stdin=stdin, stdout=stdout, stderr=stderr)
    out = json.loads(stdout.getvalue().strip())
    assert out["id"] == 42
    assert out["error"]["code"] == -32603
    assert "unexpected" in stderr.getvalue()


def test_get_pending_task_is_unknown_tool() -> None:
    resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "get_pending_task", "arguments": {"task_id": "abcd1234"}},
        }
    )
    assert resp is not None
    assert resp["result"]["isError"] is True
    assert "unknown tool" in resp["result"]["content"][0]["text"]


def test_tools_list_and_report_task_progress_validation(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path))
    resp = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert resp is not None
    assert [t["name"] for t in resp["result"]["tools"]] == ["report_task_progress", "report_task_done"]

    rec = enqueue_task("Work", repo_path=None, workspace_roots={}, ttl_s=900, now=1000.0)
    ok_resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "report_task_progress",
                "arguments": {
                    "task_id": rec.task_id,
                    "progress_percent": 35,
                    "status_summary": "Running unit tests",
                    "estimated_remaining_seconds": 120,
                },
            },
        },
        now_fn=lambda: 1100.0,
    )
    assert ok_resp is not None
    assert ok_resp["result"]["isError"] is False

    for bad in (
        {"task_id": rec.task_id, "progress_percent": True, "status_summary": "x"},
        {"task_id": rec.task_id, "progress_percent": float("nan"), "status_summary": "x"},
        {"task_id": rec.task_id, "progress_percent": float("inf"), "status_summary": "x"},
        {"task_id": rec.task_id, "progress_percent": 101, "status_summary": "x"},
        {"task_id": rec.task_id, "progress_percent": -1, "status_summary": "x"},
        {"task_id": rec.task_id, "progress_percent": 50, "status_summary": "x", "estimated_remaining_seconds": -5},
        {"task_id": rec.task_id, "progress_percent": 50, "status_summary": "x", "estimated_remaining_seconds": True},
    ):
        r = handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "report_task_progress", "arguments": bad},
            },
            now_fn=lambda: 1100.0,
        )
        assert r is not None and r["result"]["isError"] is True
