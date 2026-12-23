"""notify.py: Worker-to-Gemini-Agent notification helper wrapping execute_ask."""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Literal, TextIO

import httpx

from .backend import GeminiBackend
from .config import Config
from .errors import GemdelegateError
from .runner import AskResult, execute_ask
from .session import is_continuable_chat_url

NotifyStatus = Literal["done", "failed", "blocked"]
NOTIFY_CHAT_URL_ENV = "GEMDELEGATE_NOTIFY_CHAT_URL"


def resolve_notify_chat_url(
    cli_chat_url: str | None,
    cfg: Config,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve target chat URL via --chat-url > GEMDELEGATE_NOTIFY_CHAT_URL > config [notify].chat_url."""
    environ = env if env is not None else os.environ
    candidates = (
        cli_chat_url,
        environ.get(NOTIFY_CHAT_URL_ENV),
        cfg.notify.chat_url,
    )
    chosen = ""
    for item in candidates:
        if item and item.strip():
            chosen = item.strip()
            break
    if not chosen:
        raise GemdelegateError(
            "INVALID_INPUT",
            "no target chat URL configured for `gmd notify`",
            f"pass --chat-url <URL>, set {NOTIFY_CHAT_URL_ENV}, or set [notify].chat_url in config.toml",
        )
    if not is_continuable_chat_url(chosen):
        raise GemdelegateError(
            "INVALID_INPUT",
            f"invalid Gemini chat URL for notify: {chosen!r}",
            "use a specific Gemini conversation URL like https://gemini.google.com/app/<id>",
        )
    return chosen


def format_notify_message(
    message: str | None,
    *,
    task_id: str | None = None,
    status: NotifyStatus | None = None,
    summary: str | None = None,
    url: str | None = None,
) -> str:
    """Render a compact worker notification from freeform text, structured flags, or both."""
    body = (message or "").strip()
    meta_lines: list[str] = []
    header_parts: list[str] = []
    if status:
        header_parts.append(f"status={status}")
    if task_id and task_id.strip():
        header_parts.append(f"task_id={task_id.strip()}")
    if header_parts:
        meta_lines.append(f"[worker notify] {' '.join(header_parts)}")
    if summary and summary.strip():
        meta_lines.append(f"Summary: {summary.strip()}")
    if url and url.strip():
        meta_lines.append(f"Link: {url.strip()}")

    if meta_lines and body:
        return "\n".join(meta_lines) + "\n\n" + body
    if meta_lines:
        return "\n".join(meta_lines)
    return body


def _load_raw_notify_text(
    message: str | None,
    *,
    prompt_file: Path | None,
    stdin: TextIO | None,
    has_structured: bool = False,
) -> str | None:
    if message is not None and prompt_file is not None:
        raise GemdelegateError(
            "INVALID_INPUT",
            "pass either a message argument or --file, not both",
            "omit the positional message when using --file",
        )
    if prompt_file is not None:
        try:
            return prompt_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise GemdelegateError("INVALID_INPUT", f"cannot read {prompt_file}: {exc}") from exc
    if message == "-":
        stream = stdin if stdin is not None else sys.stdin
        try:
            return stream.read()
        except (OSError, UnicodeDecodeError) as exc:
            raise GemdelegateError("INVALID_INPUT", f"cannot read stdin: {exc}") from exc
    if message is not None:
        return message
    if stdin is None and has_structured:
        return None
    stream = stdin if stdin is not None else sys.stdin
    if not getattr(stream, "isatty", lambda: True)():
        try:
            piped = stream.read()
        except (OSError, UnicodeDecodeError):
            return None
        if piped.strip():
            return piped
    return None


def execute_notify(
    cfg: Config,
    *,
    message: str | None = None,
    prompt_file: Path | None = None,
    task_id: str | None = None,
    status: NotifyStatus | None = None,
    summary: str | None = None,
    url: str | None = None,
    chat_url: str | None = None,
    profile_name: str | None = None,
    cli_proxy: str | None = None,
    cli_timezone: str | None = None,
    refresh_timezone: bool = False,
    timeout_s: float | None = None,
    headed: bool | None = None,
    no_input: bool = False,
    env: Mapping[str, str] | None = None,
    stdin: TextIO | None = None,
    backend: GeminiBackend | None = None,
    geoip_transport: httpx.BaseTransport | None = None,
) -> AskResult:
    """Send a direct notification to an existing Gemini chat session without forcing --mode."""
    target_url = resolve_notify_chat_url(chat_url, cfg, env=env)
    has_structured = any(bool(v and str(v).strip()) for v in (task_id, status, summary, url))
    raw_msg = _load_raw_notify_text(
        message,
        prompt_file=prompt_file,
        stdin=stdin,
        has_structured=has_structured,
    )
    formatted = format_notify_message(
        raw_msg,
        task_id=task_id,
        status=status,
        summary=summary,
        url=url,
    )
    if not formatted:
        raise GemdelegateError(
            "INVALID_INPUT",
            "notification message is empty",
            "pass a message, pipe stdin, use --file, or provide --status/--summary",
        )
    effective_timeout = timeout_s if timeout_s is not None else float(cfg.notify.timeout_s)
    use_headed = False if headed is None else headed
    return execute_ask(
        cfg,
        prompt_arg=formatted,
        no_prefix=True,
        no_input=no_input,
        profile_name=profile_name,
        chat_url=target_url,
        continue_session=True,
        cli_proxy=cli_proxy,
        cli_timezone=cli_timezone,
        refresh_timezone=refresh_timezone,
        timeout_s=effective_timeout,
        headed=use_headed,
        allow_dom_fallback=True,
        ui_mode=None,
        skip_ui_mode=True,
        no_nudge=True,
        backend=backend,
        geoip_transport=geoip_transport,
    )
