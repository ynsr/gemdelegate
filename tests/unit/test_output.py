"""Unit tests for output.py (formats, streaming events, records, error envelopes)."""

from __future__ import annotations

import io
import json

from gemdelegate.errors import GemdelegateError
from gemdelegate.output import (
    emit_ask_result,
    emit_error,
    emit_records,
    emit_stream_delta,
    emit_stream_done,
    emit_stream_start,
    emit_stream_task,
    resolve_output_format,
)
from gemdelegate.runner import AskResult


def test_output_format_resolution():
    assert resolve_output_format(None, json_flag=False, stream=False, is_tty=True) == "markdown"
    assert resolve_output_format(None, json_flag=False, stream=False, is_tty=False) == "text"
    assert resolve_output_format(None, json_flag=True, stream=False, is_tty=True) == "json"
    assert resolve_output_format(None, json_flag=True, stream=True, is_tty=True) == "jsonl"
    assert resolve_output_format(None, json_flag=False, stream=True, is_tty=True) == "text"
    assert resolve_output_format("CSV", json_flag=False, stream=False, is_tty=True) == "csv"


def test_emit_json_and_jsonl():
    out = io.StringIO()
    err = io.StringIO()
    res = AskResult(
        response="hi",
        model="Gemini 4 Neon",
        profile="p1",
        profile_type="paid",
        chat_url="https://gemini.google.com/app/1",
        repo_path="/repo",
        elapsed_ms=10,
        completed_at="2026-12-10T00:00:00Z",
    )
    emit_ask_result(res, "json", stdout=out, stderr=err)
    parsed = json.loads(out.getvalue())
    assert parsed["response"] == "hi"
    assert parsed["untrusted"] is True
    assert parsed["status"] == "ok"
    assert parsed["changed_files"] == []
    assert err.getvalue() == ""

    sout = io.StringIO()
    emit_stream_start(
        model="Gemini 4 Neon",
        profile="p1",
        profile_type="paid",
        repo_path="/repo",
        fmt="jsonl",
        stdout=sout,
    )
    emit_stream_delta("hi", seq=1, fmt="jsonl", stdout=sout)
    emit_stream_done(res, fmt="jsonl", stdout=sout)
    lines = [json.loads(line) for line in sout.getvalue().splitlines()]
    assert [line["type"] for line in lines] == ["start", "delta", "done"]

    text_out = io.StringIO()
    emit_stream_start(model=None, profile="p1", profile_type="free", repo_path=None, fmt="text", stdout=text_out)
    emit_stream_delta("hi", seq=1, fmt="text", stdout=text_out)
    emit_stream_done(res, fmt="text", stdout=text_out, stderr=err)
    assert text_out.getvalue() == "hi\n"


def test_emit_ask_result_text_and_markdown():
    res = AskResult(
        response="**hello**",
        model=None,
        profile="p1",
        profile_type="free",
        chat_url="https://gemini.google.com/app/1",
        repo_path=None,
        elapsed_ms=5,
        completed_at="2026-12-10T00:00:00Z",
    )
    text_out = io.StringIO()
    emit_ask_result(res, "text", stdout=text_out, stderr=io.StringIO())
    assert text_out.getvalue() == "**hello**\n"

    md_out = io.StringIO()
    emit_ask_result(res, "markdown", no_color=False, stdout=md_out, stderr=io.StringIO())
    assert "hello" in md_out.getvalue()


def test_emit_records_formats_and_empty_csv_tsv_headers():
    rows = [{"name": "p1", "type": "free"}, {"name": "p2", "type": "paid"}]

    j_out = io.StringIO()
    emit_records(rows, "json", stdout=j_out)
    assert json.loads(j_out.getvalue()) == rows

    c_out = io.StringIO()
    emit_records(rows, "csv", stdout=c_out)
    assert c_out.getvalue() == "name,type\np1,free\np2,paid\n"

    t_out = io.StringIO()
    emit_records(rows, "tsv", stdout=t_out)
    assert t_out.getvalue() == "name\ttype\np1\tfree\np2\tpaid\n"

    empty_csv = io.StringIO()
    emit_records([], "csv", columns=["name", "type"], stdout=empty_csv)
    assert empty_csv.getvalue() == "name,type\n"

    empty_tsv = io.StringIO()
    emit_records([], "tsv", columns=["name", "type"], stdout=empty_tsv)
    assert empty_tsv.getvalue() == "name\ttype\n"

    empty_csv_no_cols = io.StringIO()
    emit_records([], "csv", stdout=empty_csv_no_cols)
    assert empty_csv_no_cols.getvalue() == ""

    empty_table = io.StringIO()
    emit_records([], "table", stdout=empty_table)
    assert empty_table.getvalue() == "No items.\n"

    table_out = io.StringIO()
    emit_records(rows, "table", no_color=True, stdout=table_out)
    assert "NAME" in table_out.getvalue() and "p1" in table_out.getvalue()


def test_emit_error_json_vs_human():
    err_json = io.StringIO()
    emit_error(GemdelegateError("PROXY_UNREACHABLE", "down", "start proxy"), json_mode=True, stderr=err_json)
    assert json.loads(err_json.getvalue())["error"]["code"] == "PROXY_UNREACHABLE"

    err_human = io.StringIO()
    emit_error(
        GemdelegateError("PROXY_UNREACHABLE", "down", "start proxy"),
        json_mode=False,
        no_color=True,
        stderr=err_human,
    )
    assert "down" in err_human.getvalue()
    assert "start proxy" in err_human.getvalue()


def test_emit_stream_start_includes_task_id() -> None:
    buf = io.StringIO()
    emit_stream_start(
        model="Neon",
        profile="work",
        profile_type="paid",
        repo_path="/tmp/repo",
        fmt="jsonl",
        task_id="abc12345",
        stdout=buf,
    )
    ev = json.loads(buf.getvalue().strip())
    assert ev["type"] == "start"
    assert ev["task_id"] == "abc12345"

    buf_none = io.StringIO()
    emit_stream_start(
        model="Neon",
        profile="work",
        profile_type="paid",
        repo_path=None,
        fmt="jsonl",
        stdout=buf_none,
    )
    ev_none = json.loads(buf_none.getvalue().strip())
    assert ev_none["task_id"] is None


def test_emit_stream_task_emits_jsonl_event() -> None:
    buf = io.StringIO()
    emit_stream_task(task_id="retry999", attempt=1, fmt="jsonl", stdout=buf)
    ev = json.loads(buf.getvalue().strip())
    assert ev["type"] == "task"
    assert ev["task_id"] == "retry999"
    assert ev["attempt"] == 1
    assert ev["started_at"].endswith("Z")


def test_emit_stream_progress_jsonl() -> None:
    from gemdelegate.output import emit_stream_progress

    buf = io.StringIO()
    emit_stream_progress(
        task_id="t123",
        progress_percent=60,
        status_summary="Running pytest",
        estimated_remaining_seconds=120,
        fmt="jsonl",
        stdout=buf,
    )
    payload = json.loads(buf.getvalue().strip())
    assert payload["type"] == "progress"
    assert payload["task_id"] == "t123"
    assert payload["progress_percent"] == 60
    assert payload["status_summary"] == "Running pytest"
    assert payload["estimated_remaining_seconds"] == 120
