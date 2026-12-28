"""cli.py: Typer CLI entrypoint, commands, schema, completions, and error envelope."""

from __future__ import annotations

import json
import os
import sys
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, cast

import typer
import typer.completion
from typer._click.core import Abort as _ClickAbort
from typer._click.core import Exit as _ClickExit
from typer._click.exceptions import ClickException, NoArgsIsHelpError, UsageError

from . import __version__
from .cli_browser import browser_app, run_active_chat_command
from .cli_catalog import register_cli_help_catalog
from .cli_help import RichHelpGroup
from .cli_profile import (
    PROFILE_COLUMNS,
    JsonFlag,
    NoColor,
    OutputOpt,
    complete_profiles,
    is_no_color,
    profile_app,
)
from .cli_queue import QUEUE_COLUMNS, queue_app
from .cli_task import task_app
from .config import ApprovalMode, Config, ThinkingLevel, UiMode, load_config
from .doctor import run_doctor
from .dom_inspect import render_text
from .errors import (
    EXIT_ACCEPTANCE_FAILED,
    EXIT_COMPLETED_UNREPORTED,
    EXIT_ERROR,
    EXIT_TASK_BLOCKED,
    EXIT_TASK_FAILED,
    GemdelegateError,
    SignalTerminated,
)
from .inspect_runner import execute_inspect
from .login import run_login
from .mcp_stdio import run_stdio_server
from .model_match import discover_models
from .notify import NotifyStatus, execute_notify
from .output import (
    emit_ask_result,
    emit_error,
    emit_records,
    emit_stream_delta,
    emit_stream_done,
    emit_stream_progress,
    emit_stream_session,
    emit_stream_start,
    emit_stream_task,
    resolve_output_format,
)
from .pool import resolve_profile_for_status
from .proxy import resolve_proxy_url, verify_proxy_running
from .runner import AskResult, StatusResult, execute_ask, execute_status
from .safety import read_identity_marker
from .setup_mcp import run_setup
from .timezone import resolve_expected_country, resolve_expected_timezone, verify_timezone


class Shell(StrEnum):
    bash = "bash"
    zsh = "zsh"
    fish = "fish"


class ApprovalModeArg(StrEnum):
    always_allow = "always_allow"
    allow_once = "allow_once"
    manual = "manual"


class UiModeArg(StrEnum):
    task = "task"
    chat = "chat"


class ThinkingLevelArg(StrEnum):
    low = "low"
    medium = "medium"
    high = "high"


class NotifyStatusArg(StrEnum):
    done = "done"
    failed = "failed"
    blocked = "blocked"


app = typer.Typer(
    name="gemdelegate",
    cls=RichHelpGroup,
    add_completion=False,
    no_args_is_help=True,
    pretty_exceptions_enable=False,
    context_settings={"help_option_names": ["-h", "--help"]},
    help=(
        "CLI bridge to Gemini Web via standalone Chrome/Chromium/Brave + loopback CDP.\n\n"
        "Exit codes: 0 success, 1 error, 2 usage/config, 3 network/proxy, 4 partial, "
        "5 needs_human, 6 rate_limited, 7 completed_unreported, 8 acceptance_failed, "
        "9 task_blocked, 10 task_failed, 13 gate_mismatch."
    ),
)
app.add_typer(profile_app, name="profile")
app.add_typer(browser_app, name="browser")
app.add_typer(task_app, name="task")
app.add_typer(queue_app, name="queue")

completions_app = typer.Typer(
    cls=RichHelpGroup,
    context_settings={"help_option_names": ["-h", "--help"]},
    help="Generate shell completion scripts.",
)
app.add_typer(completions_app, name="completions")


def _print_version(value: bool) -> None:
    if value:
        print(f"gemdelegate {__version__}")
        raise typer.Exit()


@app.callback()
def _globals(
    version: Annotated[
        bool, typer.Option("--version", callback=_print_version, is_eager=True, help="Print version and exit")
    ] = False,
    verbose: Annotated[
        bool, typer.Option("--verbose", "-v", help="Verbose stderr logs", envvar="GEMDELEGATE_VERBOSE")
    ] = False,
    quiet: Annotated[
        bool, typer.Option("--quiet", "-q", help="Suppress hints in errors", envvar="GEMDELEGATE_QUIET")
    ] = False,
    no_input: Annotated[
        bool, typer.Option("--no-input", help="Never prompt; fail instead", envvar="GEMDELEGATE_NO_INPUT")
    ] = False,
    no_color: NoColor = False,
) -> None:
    for flag, var in (
        (verbose, "GEMDELEGATE_VERBOSE"),
        (quiet, "GEMDELEGATE_QUIET"),
        (no_input, "GEMDELEGATE_NO_INPUT"),
    ):
        if flag:
            os.environ[var] = "1"


@app.command("ask")
def ask_cmd(
    prompt: Annotated[str | None, typer.Argument(help="Prompt text (or pipe via stdin / --file)")] = None,
    file: Annotated[
        Path | None,
        typer.Option("--file", "-f", "--prompt-file", help="Read prompt from file"),
    ] = None,
    repo: Annotated[
        Path | None,
        typer.Option("--repo", "--repo-path", help="Repository path for prompt prefix"),
    ] = None,
    no_prefix: Annotated[bool, typer.Option("--no-prefix", help="Disable repo context prefix")] = False,
    profile: Annotated[
        str | None,
        typer.Option("--profile", "-p", help="Profile name", autocompletion=complete_profiles),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option("--model", "-m", "--web-model", help="Gemini model name or comma/pipe-separated candidates"),
    ] = None,
    chat_url: Annotated[str | None, typer.Option("--chat-url", help="Existing Gemini chat URL")] = None,
    continue_session: Annotated[
        bool,
        typer.Option(
            "--continue",
            help=(
                "Continue the last saved chat session "
                "(or combine with --chat-url to skip re-sending the MCP app mention)"
            ),
        ),
    ] = False,
    resume_task_id: Annotated[
        str | None,
        typer.Option(
            "--resume-task-id",
            help="Resume watching an existing MCP task ID on a continued session before prompting",
        ),
    ] = None,
    proxy: Annotated[str | None, typer.Option("--proxy", help="Proxy URL override")] = None,
    timezone: Annotated[str | None, typer.Option("--timezone", help="Expected IANA timezone")] = None,
    refresh_timezone: Annotated[bool, typer.Option("--refresh-timezone", help="Bypass GeoIP timezone cache")] = False,
    timeout: Annotated[float | None, typer.Option("--timeout", help="Response timeout in seconds")] = None,
    task_ttl: Annotated[
        int | None,
        typer.Option("--task-ttl", help="Override MCP task TTL in seconds (default: max(config, timeout+60))"),
    ] = None,
    headed: Annotated[
        bool | None,
        typer.Option("--headed/--headless", help="Run visible (default) or headless browser"),
    ] = None,
    allow_dom_fallback: Annotated[
        bool,
        typer.Option("--allow-dom-fallback", help="Fall back to direct DOM mode if GemBridge MCP hub is unavailable"),
    ] = False,
    mode: Annotated[
        UiModeArg | None,
        typer.Option("--mode", help="Gemini Web UI mode (task|chat)"),
    ] = None,
    thinking_level: Annotated[
        ThinkingLevelArg | None,
        typer.Option("--thinking-level", help="Paid Chat thinking level (low|medium|high; default: medium)"),
    ] = None,
    approval_mode: Annotated[
        ApprovalModeArg | None,
        typer.Option("--approval-mode", help="MCP approval card policy (always_allow|allow_once|manual)"),
    ] = None,
    no_nudge: Annotated[
        bool,
        typer.Option(
            "--no-nudge",
            help=(
                "Disable only the internal post-turn MCP report_task_done reminder "
                "(not the gmd notify command); unreported turns still exit 7"
            ),
        ),
    ] = False,
    acceptance: Annotated[
        list[str] | None,
        typer.Option("--acceptance", help="Host-side acceptance shell command to run after completion (repeatable)"),
    ] = None,
    acceptance_retries: Annotated[
        int | None,
        typer.Option("--acceptance-retries", help="Max acceptance retry attempts"),
    ] = None,
    acceptance_timeout: Annotated[
        float | None,
        typer.Option("--acceptance-timeout", help="Timeout per acceptance command in seconds"),
    ] = None,
    stream: Annotated[bool, typer.Option("--stream", help="Stream response deltas")] = False,
    strict_outcome: Annotated[
        bool,
        typer.Option("--strict-outcome", help="Exit non-zero when MCP report outcome is blocked (9) or failed (10)"),
    ] = False,
    dump_dom: Annotated[
        Path | None,
        typer.Option("--dump-dom", help="On UI_SELECTOR_FAILED, write sanitized DOM HTML to this directory"),
    ] = None,
    events_file: Annotated[
        Path | None,
        typer.Option("--events-file", help="Write normalized NDJSON live action events to this .jsonl file"),
    ] = None,
    output: OutputOpt = None,
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """Send a prompt to Gemini Web and print the response."""
    cfg = load_config()
    fmt = resolve_output_format(output, as_json, stream, sys.stdout.isatty())
    seq = 0

    def _on_start(mdl: str | None, prof: str, pt: str, rp: str | None, tid: str | None) -> None:
        if stream:
            emit_stream_start(model=mdl, profile=prof, profile_type=pt, repo_path=rp, fmt=fmt, task_id=tid)

    def _on_task(tid: str, att: int) -> None:
        if stream:
            emit_stream_task(task_id=tid, attempt=att, fmt=fmt)

    def _on_delta(chunk: str) -> None:
        nonlocal seq
        if stream:
            seq += 1
            emit_stream_delta(chunk, seq=seq, fmt=fmt)

    def _on_progress(tid: str, pct: float, summary: str, eta: int | None) -> None:
        if stream:
            emit_stream_progress(
                task_id=tid,
                progress_percent=pct,
                status_summary=summary,
                estimated_remaining_seconds=eta,
                fmt=fmt,
            )

    def _on_session(url: str) -> None:
        if stream:
            emit_stream_session(url, fmt=fmt)

    result = execute_ask(
        cfg,
        prompt_arg=prompt,
        prompt_file=file,
        repo_path=repo,
        no_prefix=no_prefix,
        no_input=bool(os.environ.get("GEMDELEGATE_NO_INPUT")),
        profile_name=profile,
        cli_model=model,
        chat_url=chat_url,
        continue_session=continue_session,
        resume_task_id=resume_task_id,
        cli_proxy=proxy,
        cli_timezone=timezone,
        refresh_timezone=refresh_timezone,
        timeout_s=timeout,
        task_ttl_s=task_ttl,
        headed=headed,
        allow_dom_fallback=allow_dom_fallback,
        ui_mode=cast(UiMode, mode.value) if mode is not None else None,
        thinking_level=cast(ThinkingLevel, thinking_level.value) if thinking_level is not None else None,
        approval_mode=cast(ApprovalMode, approval_mode.value) if approval_mode is not None else None,
        no_nudge=no_nudge,
        acceptance=acceptance,
        acceptance_retries=acceptance_retries,
        acceptance_timeout_s=acceptance_timeout,
        dump_dom=dump_dom,
        events_file=events_file,
        on_start=_on_start if stream else None,
        on_task=_on_task if stream else None,
        on_delta=_on_delta if stream else None,
        on_progress=_on_progress if stream else None,
        on_session=_on_session if stream else None,
    )
    if stream:
        emit_stream_done(result, fmt=fmt)
    else:
        emit_ask_result(result, fmt, no_color=is_no_color())
    if result.status == "completed_unreported":
        raise typer.Exit(code=EXIT_COMPLETED_UNREPORTED)
    if result.status == "acceptance_failed":
        raise typer.Exit(code=EXIT_ACCEPTANCE_FAILED)
    if strict_outcome and result.outcome == "blocked":
        raise typer.Exit(code=EXIT_TASK_BLOCKED)
    if strict_outcome and result.outcome == "failed":
        raise typer.Exit(code=EXIT_TASK_FAILED)


@app.command("notify")
def notify_cmd(
    message: Annotated[str | None, typer.Argument(help="Notification text (or pipe via stdin / --file)")] = None,
    file: Annotated[
        Path | None,
        typer.Option("--file", "-f", help="Read notification text from file"),
    ] = None,
    chat_url: Annotated[
        str | None,
        typer.Option(
            "--chat-url",
            help="Target Gemini chat URL (overrides GEMDELEGATE_NOTIFY_CHAT_URL and config [notify].chat_url)",
        ),
    ] = None,
    task_id: Annotated[str | None, typer.Option("--task-id", help="Optional worker task ID")] = None,
    status: Annotated[
        NotifyStatusArg | None,
        typer.Option("--status", help="Optional terminal worker status (done|failed|blocked)"),
    ] = None,
    summary: Annotated[str | None, typer.Option("--summary", help="Optional short summary line")] = None,
    url: Annotated[str | None, typer.Option("--url", help="Optional link (PR, issue, or worker chat URL)")] = None,
    profile: Annotated[
        str | None,
        typer.Option("--profile", "-p", help="Profile name", autocompletion=complete_profiles),
    ] = None,
    proxy: Annotated[str | None, typer.Option("--proxy", help="Proxy URL override")] = None,
    timezone: Annotated[str | None, typer.Option("--timezone", help="Expected IANA timezone")] = None,
    refresh_timezone: Annotated[bool, typer.Option("--refresh-timezone", help="Bypass GeoIP timezone cache")] = False,
    timeout: Annotated[
        float | None,
        typer.Option("--timeout", help="Response timeout in seconds (default: 120)"),
    ] = None,
    headed: Annotated[
        bool | None,
        typer.Option("--headed/--headless", help="Run headless (default) or visible browser"),
    ] = None,
    output: OutputOpt = None,
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """Send a worker callback notification to an existing Gemini chat session."""
    cfg = load_config()
    fmt = resolve_output_format(output, as_json, False, sys.stdout.isatty())
    result = execute_notify(
        cfg,
        message=message,
        prompt_file=file,
        task_id=task_id,
        status=cast(NotifyStatus, status.value) if status is not None else None,
        summary=summary,
        url=url,
        chat_url=chat_url,
        profile_name=profile,
        cli_proxy=proxy,
        cli_timezone=timezone,
        refresh_timezone=refresh_timezone,
        timeout_s=timeout,
        headed=headed,
        no_input=bool(os.environ.get("GEMDELEGATE_NO_INPUT")),
    )
    emit_ask_result(result, fmt, no_color=is_no_color())


@app.command("models")
def models_cmd(
    profile: Annotated[
        str | None,
        typer.Option(
            "--profile",
            "-p",
            help="Profile name to resolve default model for",
            autocompletion=complete_profiles,
        ),
    ] = None,
    output: OutputOpt = None,
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """List configured and built-in Gemini Web model choices (offline)."""
    cfg = load_config()
    payload = discover_models(cfg, profile_name=profile)
    fmt = (output or ("json" if as_json else "table")).lower()
    if fmt == "json":
        print(json.dumps(payload, indent=2))
    else:
        emit_records(payload["models"], fmt, columns=["id", "default", "source"], no_color=is_no_color())


@app.command("login")
def login_cmd(
    profile: Annotated[
        str | None, typer.Option("--profile", "-p", help="Profile name", autocompletion=complete_profiles)
    ] = None,
    expected_email: Annotated[
        str | None, typer.Option("--expected-email", help="Expected Google side-account email for identity guard")
    ] = None,
    proxy: Annotated[str | None, typer.Option("--proxy", help="Proxy URL override")] = None,
    timezone: Annotated[str | None, typer.Option("--timezone", help="Expected IANA timezone")] = None,
    refresh_timezone: Annotated[bool, typer.Option("--refresh-timezone", help="Bypass GeoIP timezone cache")] = False,
    timeout: Annotated[float | None, typer.Option("--timeout", help="Login timeout in seconds")] = None,
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """Open a headed browser to sign in to Gemini for a profile."""
    cfg = load_config()
    name, prof, pdir = resolve_profile_for_status(cfg, profile_name=profile)
    email = expected_email
    if not email:
        existing = read_identity_marker(pdir)
        if existing is not None:
            email = existing.expected_email
        elif not os.environ.get("GEMDELEGATE_NO_INPUT") and sys.stdin.isatty():
            email = typer.prompt(f"Expected Google side-account email for profile '{name}'", err=True).strip()
        else:
            raise GemdelegateError(
                "INVALID_INPUT",
                "expected side-account email is required to record the profile identity marker",
                f"pass --expected-email <email> to `gmd login --profile {name}`",
            )
    proxy_url = resolve_proxy_url(proxy, prof, cfg)
    verify_proxy_running(proxy_url, timeout_s=cfg.proxy.connect_timeout_s)
    expected_tz = resolve_expected_timezone(timezone, prof, cfg)
    expected_country = resolve_expected_country(prof, cfg)
    tz_res = verify_timezone(proxy_url, expected_tz, cfg, expected_country=expected_country, refresh=refresh_timezone)
    run_login(
        name,
        pdir,
        proxy_url=proxy_url,
        timezone=tz_res.active_tz,
        max_concurrency=prof.max_concurrency,
        timeout_s=timeout if timeout is not None else float(cfg.limits.login_timeout_s),
        browser_binary=prof.browser_binary,
        extra_args=prof.extra_args,
        password_store=prof.password_store,
        expected_email=email,
    )
    if as_json:
        print(json.dumps({"profile": name, "authenticated": True, "timezone": tz_res.active_tz, "identity": email}))
    else:
        print(f"Authenticated profile '{name}' (timezone={tz_res.active_tz}, identity={email}).")


@app.command("status")
def status_cmd(
    profile: Annotated[
        str | None, typer.Option("--profile", "-p", help="Profile name", autocompletion=complete_profiles)
    ] = None,
    proxy: Annotated[str | None, typer.Option("--proxy", help="Proxy URL override")] = None,
    timezone: Annotated[str | None, typer.Option("--timezone", help="Expected IANA timezone")] = None,
    refresh_timezone: Annotated[bool, typer.Option("--refresh-timezone", help="Bypass GeoIP timezone cache")] = False,
    output: OutputOpt = None,
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """Check proxy, timezone, authentication, and active slots for a profile."""
    cfg = load_config()
    res = execute_status(
        cfg,
        profile_name=profile,
        cli_proxy=proxy,
        cli_timezone=timezone,
        refresh_timezone=refresh_timezone,
    )
    fmt = (output or ("json" if as_json else "table")).lower()
    if fmt == "json":
        print(json.dumps(res._asdict(), indent=2))
    else:
        emit_records([res._asdict()], fmt, no_color=is_no_color())


@app.command("active-chat")
def active_chat_cmd(
    profile: Annotated[
        str | None, typer.Option("--profile", "-p", help="Profile name", autocompletion=complete_profiles)
    ] = None,
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """Discover the active non-worker Gemini Web chat URL via read-only CDP inspection."""
    run_active_chat_command(profile=profile, as_json=as_json)


@app.command("inspect-dom")
def inspect_dom_cmd(
    profile: Annotated[
        str | None, typer.Option("--profile", "-p", help="Profile name", autocompletion=complete_profiles)
    ] = None,
    proxy: Annotated[str | None, typer.Option("--proxy", help="Proxy URL override")] = None,
    timezone: Annotated[str | None, typer.Option("--timezone", help="Expected IANA timezone")] = None,
    refresh_timezone: Annotated[bool, typer.Option("--refresh-timezone", help="Bypass GeoIP timezone cache")] = False,
    dump_dom: Annotated[
        Path | None, typer.Option("--dump-dom", help="Write sanitized DOM HTML to this directory")
    ] = None,
    write_config: Annotated[
        bool, typer.Option("--write-config", help="Merge proposed [selectors] into config.toml (atomic)")
    ] = False,
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """Calibrate selectors: report matches and semantic candidates (0 prompts, headed; writes only with flags)."""
    report = execute_inspect(
        load_config(),
        profile_name=profile,
        cli_proxy=proxy,
        cli_timezone=timezone,
        refresh_timezone=refresh_timezone,
        dump_dom=dump_dom,
        write_config=write_config,
    )
    print(json.dumps(report.to_dict(), indent=2) if as_json else render_text(report))


@app.command("doctor")
def doctor_cmd(
    refresh_timezone: Annotated[bool, typer.Option("--refresh-timezone", help="Bypass GeoIP timezone cache")] = False,
    output: OutputOpt = None,
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """Self-check dependencies, config, proxy, timezone, and auth (prints status: ok|missing)."""
    cfg = load_config()
    ok, checks = run_doctor(cfg, refresh_timezone=refresh_timezone)
    status = "ok" if ok else "missing"
    emit_json = as_json or (output or "").strip().lower() == "json"
    if emit_json:
        print(json.dumps({"status": status, "checks": checks}, indent=2))
    else:
        print(f"status: {status}")
        for chk in checks:
            badge = str(chk.get("status") or ("pass" if chk.get("ok") else "fail")).upper()
            print(f"  {badge} {chk['name']}: {chk['detail']}")
            if chk.get("hint"):
                print(f"      hint: {chk['hint']}")
    if not ok:
        raise typer.Exit(code=EXIT_ERROR)


@app.command("schema")
def schema_cmd(no_color: NoColor = False) -> None:
    """Output JSON Schema for config, ask/status results, and field discovery."""
    payload: dict[str, Any] = {
        "name": "gemdelegate",
        "version": __version__,
        "config_schema": Config.model_json_schema(),
        "ask_result_fields": list(AskResult._fields),
        "status_result_fields": list(StatusResult._fields),
        "field_discovery": {
            "profiles": list(PROFILE_COLUMNS),
            "ask": list(AskResult._fields),
            "status": list(StatusResult._fields),
            "queue": list(QUEUE_COLUMNS),
        },
    }
    print(json.dumps(payload, indent=2))


@app.command("mcp-stdio")
def mcp_stdio_cmd() -> None:
    """Run the 2-tool stdio MCP server for GemBridge Local MCP Hub."""
    run_stdio_server()


@app.command("setup")
def setup_cmd(
    mcp_config: Annotated[
        Path | None,
        typer.Option(
            "--mcp-config",
            help="Path to Antigravity mcp_config.json (default: ~/.gemini/config/mcp_config.json)",
        ),
    ] = None,
    command: Annotated[
        str | None,
        typer.Option("--command", help="Override `gmd` binary path written to mcp_config.json"),
    ] = None,
    enable_in_antigravity: Annotated[
        bool,
        typer.Option("--enable-in-antigravity", help="Set disabled=false so Antigravity also loads gmd mcp-stdio"),
    ] = False,
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """Register `gmd mcp-stdio` in Antigravity mcp_config.json for GemBridge MCP Hub discovery."""
    cfg = load_config()
    res = run_setup(
        cfg,
        mcp_config_path=mcp_config,
        command=command,
        enable_in_antigravity=enable_in_antigravity,
    )
    if as_json:
        print(json.dumps(res, indent=2))
        return
    state = "updated" if res["changed"] else "already configured"
    hub_tag = "reachable" if res["gembridge_reachable"] else "unreachable"
    print(
        f"Antigravity MCP config: {res['mcp_config_path']}"
        f" ({state}; server='gmd', disabled={res['disabled_in_antigravity']})"
    )
    print(f"GemBridge hub:          {hub_tag} ({res['gembridge_detail']})")
    print("Next steps (GemBridge requires explicit local opt-in via UI):")
    for idx, step in enumerate(res["next_steps"], 1):
        print(f"  {idx}. {step}")


@completions_app.command("show")
def completions_show(
    shell: Annotated[Shell, typer.Argument(help="Shell type (bash|zsh|fish)")],
) -> None:
    """Print shell completion script for bash, zsh, or fish."""
    invoked = Path(sys.argv[0]).name if sys.argv else ""
    prog_name = invoked if invoked in {"gmd", "gemdelegate"} else "gemdelegate"
    script = typer.completion.get_completion_script(
        prog_name=prog_name,
        complete_var=f"_{prog_name.upper()}_COMPLETE",
        shell=shell.value,
    )
    print(script)


register_cli_help_catalog()


def _want_json_error() -> bool:
    if not sys.stderr.isatty():
        return True
    if "--json" in sys.argv:
        return True
    if os.environ.get("GEMDELEGATE_OUTPUT", "").strip().lower() in {"json", "jsonl"}:
        return True
    for idx, arg in enumerate(sys.argv):
        if arg in {"-o", "--output"} and idx + 1 < len(sys.argv):
            if sys.argv[idx + 1].strip().lower() in {"json", "jsonl"}:
                return True
        elif arg.startswith(("-o=", "--output=")):
            if arg.split("=", 1)[1].strip().lower() in {"json", "jsonl"}:
                return True
    return False


def _fail(err: GemdelegateError) -> None:
    if os.environ.get("GEMDELEGATE_QUIET"):
        err = GemdelegateError(err.code, err.message, "", exit_code=err.exit_code)
    emit_error(err, json_mode=_want_json_error(), no_color=is_no_color())
    raise SystemExit(err.exit_code)


def main() -> None:
    """Console entrypoint with structured error handling."""
    typer.completion.completion_init()
    try:
        rv = app(standalone_mode=False)
        if isinstance(rv, int) and rv != 0:
            raise SystemExit(rv)
    except (_ClickExit, typer.Exit) as exc:
        raise SystemExit(getattr(exc, "exit_code", 0)) from exc
    except NoArgsIsHelpError:
        _fail(GemdelegateError("INVALID_INPUT", "no command given", "run `gemdelegate --help` for usage"))
    except UsageError as exc:
        _fail(
            GemdelegateError(
                "INVALID_INPUT", str(exc).strip() or "invalid usage", "run `gemdelegate --help` for usage"
            )
        )
    except ClickException as exc:
        _fail(GemdelegateError("INVALID_INPUT", str(exc).strip() or "command error", "run `gemdelegate --help`"))
    except (typer.Abort, _ClickAbort, EOFError):
        _fail(GemdelegateError("INVALID_INPUT", "aborted", "", exit_code=EXIT_ERROR))
    except GemdelegateError as exc:
        _fail(exc)
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except SignalTerminated as exc:
        raise SystemExit(exc.exit_code) from None
    except Exception as exc:
        if os.environ.get("GEMDELEGATE_VERBOSE"):
            import traceback

            traceback.print_exc(file=sys.stderr)
        _fail(
            GemdelegateError(
                "INTERNAL_ERROR", str(exc) or repr(exc), "re-run with -v for a traceback", exit_code=EXIT_ERROR
            )
        )
