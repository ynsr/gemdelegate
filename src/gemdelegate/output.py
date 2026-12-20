"""output.py: human Rich vs machine JSON/JSONL/CSV/TSV output and stderr errors."""

from __future__ import annotations

import csv
import datetime
import io
import json
import sys
from typing import Any, TextIO

from rich.console import Console
from rich.markdown import Markdown
from rich.table import Table

from .errors import GemdelegateError
from .runner import AskResult


def resolve_output_format(output: str | None, json_flag: bool, stream: bool, is_tty: bool) -> str:
    if output:
        return output.lower()
    if json_flag:
        return "jsonl" if stream else "json"
    if stream:
        return "text"
    return "markdown" if is_tty else "text"


def _utc_now() -> str:
    return datetime.datetime.now(datetime.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def emit_stream_start(
    *,
    model: str | None,
    profile: str,
    profile_type: str,
    repo_path: str | None,
    fmt: str,
    task_id: str | None = None,
    stdout: TextIO | None = None,
) -> None:
    out = stdout or sys.stdout
    if fmt == "jsonl":
        payload = {
            "type": "start",
            "model": model,
            "profile": profile,
            "profile_type": profile_type,
            "repo_path": repo_path,
            "task_id": task_id,
            "started_at": _utc_now(),
        }
        out.write(json.dumps(payload) + "\n")
        out.flush()


def emit_stream_task(
    *,
    task_id: str,
    attempt: int,
    fmt: str,
    stdout: TextIO | None = None,
) -> None:
    out = stdout or sys.stdout
    if fmt == "jsonl":
        payload = {
            "type": "task",
            "task_id": task_id,
            "attempt": attempt,
            "started_at": _utc_now(),
        }
        out.write(json.dumps(payload) + "\n")
        out.flush()


def emit_stream_session(
    chat_url: str,
    *,
    fmt: str,
    stdout: TextIO | None = None,
) -> None:
    out = stdout or sys.stdout
    if fmt == "jsonl" and chat_url:
        payload = {
            "type": "session",
            "chat_url": chat_url,
            "observed_at": _utc_now(),
        }
        out.write(json.dumps(payload) + "\n")
        out.flush()


def emit_stream_delta(delta: str, *, seq: int, fmt: str, stdout: TextIO | None = None) -> None:
    out = stdout or sys.stdout
    if fmt == "jsonl":
        out.write(json.dumps({"type": "delta", "text": delta, "seq": seq}) + "\n")
    else:
        out.write(delta)
    out.flush()


def emit_stream_progress(
    *,
    task_id: str,
    progress_percent: float,
    status_summary: str,
    estimated_remaining_seconds: int | None,
    fmt: str,
    stdout: TextIO | None = None,
) -> None:
    if fmt != "jsonl":
        return
    out = stdout or sys.stdout
    payload: dict[str, Any] = {
        "type": "progress",
        "task_id": task_id,
        "progress_percent": progress_percent,
        "status_summary": status_summary,
        "estimated_remaining_seconds": estimated_remaining_seconds,
    }
    out.write(json.dumps(payload) + "\n")
    out.flush()


def emit_stream_done(
    result: AskResult,
    *,
    fmt: str,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> None:
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    if fmt == "jsonl":
        payload = {"type": "done", **result._asdict()}
        out.write(json.dumps(payload) + "\n")
        out.flush()
    else:
        out.write("\n")
        out.flush()
        if getattr(err, "isatty", lambda: False)():
            err.write(
                f"[profile={result.profile} model={result.model or 'default'} elapsed={result.elapsed_ms}ms]\n"
            )


def emit_ask_result(
    result: AskResult,
    fmt: str,
    *,
    no_color: bool = False,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> None:
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    if fmt == "json":
        out.write(json.dumps(result._asdict(), indent=2) + "\n")
        return
    display_text = result.summary or result.response
    if fmt == "markdown" and not no_color:
        Console(file=out, no_color=no_color, highlight=False).print(Markdown(display_text))
    else:
        out.write(display_text.rstrip("\n") + "\n")
    if getattr(err, "isatty", lambda: False)():
        err.write(
            f"[profile={result.profile} model={result.model or 'default'}"
            f" chat={result.chat_url} elapsed={result.elapsed_ms}ms]\n"
        )


def emit_records(
    records: list[dict[str, Any]],
    fmt: str,
    *,
    columns: list[str] | None = None,
    no_color: bool = False,
    stdout: TextIO | None = None,
) -> None:
    out = stdout or sys.stdout
    if fmt == "json":
        out.write(json.dumps(records, indent=2) + "\n")
        return
    if fmt in {"csv", "tsv"}:
        fieldnames = list(columns) if columns is not None else (list(records[0].keys()) if records else [])
        if not fieldnames:
            return
        delim = "\t" if fmt == "tsv" else ","
        buf = io.StringIO()
        writer = csv.DictWriter(
            buf,
            fieldnames=fieldnames,
            delimiter=delim,
            lineterminator="\n",
            extrasaction="ignore",
        )
        writer.writeheader()
        if records:
            writer.writerows(records)
        out.write(buf.getvalue())
        return
    if not records:
        out.write("No items.\n")
        return
    cols = list(columns) if columns is not None else list(records[0].keys())
    table = Table(show_header=True)
    for col in cols:
        table.add_column(str(col).upper())
    for row in records:
        table.add_row(*[str(row.get(col)) if row.get(col) is not None else "" for col in cols])
    Console(file=out, no_color=no_color).print(table)


def emit_error(
    err: GemdelegateError,
    *,
    json_mode: bool,
    no_color: bool = False,
    stderr: TextIO | None = None,
) -> None:
    stream = stderr or sys.stderr
    if json_mode:
        stream.write(json.dumps(err.to_dict()) + "\n")
        return
    if no_color or not getattr(stream, "isatty", lambda: False)():
        hint_part = f" (Hint: {err.hint})" if err.hint else ""
        stream.write(f"Error [{err.code}]: {err.message}{hint_part}\n")
        return
    console = Console(file=stream, stderr=True, no_color=no_color)
    console.print(f"[bold red]Error [{err.code}]:[/] {err.message}")
    if err.hint:
        console.print(f"[dim]Hint: {err.hint}[/]")
