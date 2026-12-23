"""cli_queue.py: `queue` subcommand group (list)."""

from __future__ import annotations

import json
from typing import Annotated, Any

import typer

from .cli_help import RichHelpGroup
from .cli_profile import JsonFlag, NoColor, OutputOpt, is_no_color
from .output import emit_records
from .prompt_queue import QueueEntry, list_queued_prompts

QUEUE_COLUMNS = ("entry_id", "status", "chat_url", "profile", "delivery_mode", "enqueued_at", "prompt_preview")

queue_app = typer.Typer(
    cls=RichHelpGroup,
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
    help="Inspect queued per-chat prompts.",
)


def _preview(text: str, max_chars: int = 80) -> str:
    single = " ".join(text.split())
    if len(single) <= max_chars:
        return single
    return single[: max_chars - 3].rstrip() + "..."


def _queue_row(entry: QueueEntry) -> dict[str, Any]:
    return {
        "entry_id": entry.entry_id,
        "status": entry.status,
        "chat_url": entry.chat_url,
        "profile": entry.profile,
        "delivery_mode": entry.delivery_mode,
        "enqueued_at": entry.enqueued_at,
        "prompt_preview": _preview(entry.prompt),
    }


@queue_app.command("list")
def queue_list_cmd(
    chat_url: Annotated[
        str | None,
        typer.Option("--chat-url", help="Filter queued prompts by Gemini chat URL"),
    ] = None,
    output: OutputOpt = None,
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """List queued and active per-chat prompts (optionally filtered by --chat-url)."""
    entries = list_queued_prompts(chat_url=chat_url)
    fmt = (output or ("json" if as_json else "table")).lower()
    if fmt == "json":
        print(json.dumps([e.model_dump() for e in entries], indent=2))
        return
    if not entries and fmt == "table":
        print("No queued prompts.")
        return
    emit_records(
        [_queue_row(e) for e in entries],
        fmt,
        columns=list(QUEUE_COLUMNS),
        no_color=is_no_color(),
    )
