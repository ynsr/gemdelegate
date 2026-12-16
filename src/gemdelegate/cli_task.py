"""cli_task.py: `task` subcommand group (status, cancel)."""

from __future__ import annotations

import json
from typing import Annotated, Any

import typer

from .cli_help import RichHelpGroup
from .cli_profile import JsonFlag, NoColor, is_no_color
from .errors import GemdelegateError
from .output import emit_records
from .task_queue import TaskRecord, cancel_task, get_task, list_tasks

task_app = typer.Typer(
    cls=RichHelpGroup,
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
    help="Inspect and cancel queued MCP tasks.",
)


def _task_row(rec: TaskRecord) -> dict[str, Any]:
    prog = rec.progress
    return {
        "task_id": rec.task_id,
        "status": rec.status,
        "progress": f"{prog.progress_percent:g}%" if prog is not None else "",
        "status_summary": prog.status_summary if prog is not None else "",
        "eta_s": (
            ""
            if (prog is None or prog.estimated_remaining_seconds is None)
            else str(prog.estimated_remaining_seconds)
        ),
        "repo_path": rec.repo_path or "",
        "outcome": rec.report.outcome if rec.report is not None else "",
        "reason": rec.fail_reason or rec.cancel_reason,
    }


@task_app.command("status")
def task_status_cmd(
    task_id: Annotated[
        str | None,
        typer.Argument(help="Task ID (omit to list recent tasks)"),
    ] = None,
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """Show status for a specific task or list recent queued tasks."""
    if task_id is not None:
        rec = get_task(task_id)
        if rec is None:
            raise GemdelegateError(
                "INVALID_INPUT",
                f"task {task_id!r} not found",
                "run `gmd task status` to list recent tasks",
            )
        if as_json:
            print(json.dumps(rec.model_dump(), indent=2))
        else:
            emit_records([_task_row(rec)], "table", no_color=is_no_color())
        return

    tasks = list_tasks()
    if as_json:
        print(json.dumps([t.model_dump() for t in tasks], indent=2))
    elif not tasks:
        print("No tasks found.")
    else:
        emit_records([_task_row(t) for t in tasks], "table", no_color=is_no_color())


@task_app.command("cancel")
def task_cancel_cmd(
    task_id: Annotated[str, typer.Argument(help="Task ID to cancel")],
    reason: Annotated[
        str,
        typer.Option("--reason", help="Reason for cancellation"),
    ] = "cancelled by user",
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """Cancel a pending MCP task."""
    try:
        rec = cancel_task(task_id, reason=reason)
    except ValueError as exc:
        raise GemdelegateError(
            "INVALID_INPUT",
            str(exc),
            "run `gmd task status` to inspect tasks",
        ) from exc

    if as_json:
        print(json.dumps(rec.model_dump(), indent=2))
    else:
        print(f"Cancelled task '{rec.task_id}' ({rec.cancel_reason}).")
