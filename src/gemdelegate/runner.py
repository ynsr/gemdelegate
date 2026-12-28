"""runner.py: end-to-end ask and status orchestration."""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import math
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple, TextIO

import httpx
from filelock import Timeout

from .acceptance import build_acceptance_retry_prompt, run_acceptance_commands
from .action_events import ActionEvent, NdjsonEventWriter
from .approvals import ApprovalTracker
from .backend import AskResponse, GeminiBackend, PlaywrightBackend
from .config import ApprovalMode, Config, ProfileConfig, ThinkingLevel, TypingMode, UiMode
from .errors import GemdelegateError, SignalTerminated
from .locking import active_slot_count
from .model_match import DEFAULT_FALLBACK_MODEL, DEFAULT_FREE_MODEL, DEFAULT_PAID_CHAT_MODEL, excerpt_text
from .pacing import enforce_pacing
from .pool import AcquiredProfile, resolve_and_acquire_profile, resolve_profile_for_status
from .prompt import format_dom_prompt, prepare_prompt
from .prompt_queue import (
    ChatTurnClaim,
    abort_chat_turn,
    acquire_chat_turn,
    complete_chat_turn,
    fail_chat_turn,
)
from .proxy import redact_proxy_url, resolve_proxy_url, verify_proxy_running
from .retry_context import DEFAULT_CONTINUE_PROMPT, sanitize_continue_prompt
from .safety import HALT_ERROR_CODES, halt_profile
from .session import ChatSession, is_continuable_chat_url, load_session, save_session
from .task_queue import (
    TaskRecord,
    TaskReport,
    build_inline_prompt,
    build_nudge_prompt,
    cancel_task,
    check_gembridge_health,
    enqueue_task,
    fail_task,
    get_task,
    normalize_workspace_roots,
    read_task_report,
    reopen_task,
    resolve_workspace_roots,
    touch_task_activity,
)
from .timezone import resolve_expected_country, resolve_expected_timezone, verify_timezone


class AskResult(NamedTuple):
    response: str
    model: str | None
    profile: str
    profile_type: str
    chat_url: str
    repo_path: str | None
    elapsed_ms: int
    completed_at: str
    status: str = "ok"
    outcome: str = "completed"
    task_id: str | None = None
    summary: str = ""
    changed_files: tuple[str, ...] = ()
    commands_run: tuple[str, ...] = ()
    untrusted: bool = True
    reply_excerpt: str = ""
    acceptance_passed: bool | None = None
    acceptance_attempts: int = 0
    coalesced: bool = False
    coalesced_count: int = 1


class StatusResult(NamedTuple):
    profile: str
    profile_type: str
    proxy_url: str
    timezone: str
    detected_timezone: str
    authenticated: bool
    active_slots: int
    max_concurrency: int


def resolve_model(
    cli_model: str | None,
    profile: ProfileConfig,
    env: Mapping[str, str] | None = None,
    *,
    ui_mode: UiMode = "task",
) -> str | None:
    if ui_mode == "chat" and profile.type == "free":
        if cli_model and cli_model.strip():
            print(f"Warning: --model {cli_model.strip()!r} is ignored in free Chat mode", file=sys.stderr)
        return None
    environ = env if env is not None else os.environ
    for item in (cli_model, environ.get("GEMDELEGATE_MODEL"), profile.default_model):
        if item and item.strip():
            return item.strip()
    if ui_mode == "chat":
        return DEFAULT_PAID_CHAT_MODEL
    return DEFAULT_FREE_MODEL if profile.type == "free" else DEFAULT_FALLBACK_MODEL


def resolve_thinking_level(
    cli_thinking_level: ThinkingLevel | None,
    profile: ProfileConfig,
    cfg: Config,
    *,
    ui_mode: UiMode = "task",
) -> ThinkingLevel | None:
    if ui_mode != "chat" or profile.type != "paid":
        if cli_thinking_level is not None:
            print(
                f"Warning: --thinking-level {cli_thinking_level!r} is ignored "
                f"in {ui_mode} mode on {profile.type} profile",
                file=sys.stderr,
            )
        return None
    if cli_thinking_level is not None:
        return cli_thinking_level
    if profile.default_thinking_level is not None:
        return profile.default_thinking_level
    return cfg.limits.default_thinking_level


def _utc_iso() -> str:
    return datetime.datetime.now(datetime.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def resolve_task_ttl_s(
    cfg_ttl_s: int,
    effective_timeout_s: float,
    cli_task_ttl_s: int | None = None,
) -> int:
    if cli_task_ttl_s is not None:
        return int(cli_task_ttl_s)
    return max(int(cfg_ttl_s), math.ceil(effective_timeout_s) + 60)


@contextlib.contextmanager
def _signal_guard() -> Iterator[None]:
    if threading.current_thread() is not threading.main_thread() or not hasattr(signal, "SIGTERM"):
        yield
        return

    def _handler(signum: int, _frame: object) -> None:
        raise SignalTerminated(signum)

    prev = signal.signal(signal.SIGTERM, _handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, prev)


@dataclass(frozen=True)
class _TurnContext:
    cfg: Config
    be: GeminiBackend
    acquired: AcquiredProfile
    proxy_url: str
    active_tz: str
    model: str | None
    thinking_level: ThinkingLevel | None
    timeout_s: float | None
    task_ttl_s: int
    use_headed: bool
    tracker: ApprovalTracker
    use_mcp: bool
    ui_mode: UiMode | None
    save_session_state: bool
    no_nudge: bool
    repo_path: str | None
    workspace_roots: dict[str, str]
    workspace_roots_from_live: bool
    dump_dom: Path | None
    on_start: Callable[[str | None, str, str, str | None, str | None], None] | None
    on_task: Callable[[str, int], None] | None
    on_delta: Callable[[str], None] | None
    on_progress: Callable[[str, float, str, int | None], None] | None
    on_session: Callable[[str], None] | None
    on_action_event: Callable[[ActionEvent], None] | None
    t0: float


def _run_turn(
    ctx: _TurnContext,
    *,
    raw_prompt: str,
    dom_prompt: str,
    turn_chat_url: str | None,
    fallback_chat_url: str = "",
    is_continuation: bool = False,
    include_mention: bool = True,
    warn_workspace: bool = False,
    attempt: int = 0,
    captured_chat_url: list[str] | None = None,
    captured_task_id: list[str] | None = None,
    resume_task_id: str | None = None,
) -> AskResult:
    """Execute one Gemini turn (MCP task enqueue/poll/nudge or DOM fallback) with halt & partial-stream handling."""
    emitted_any = False

    def _delta_wrapper(chunk: str) -> None:
        nonlocal emitted_any
        if chunk:
            emitted_any = True
            assert ctx.on_delta is not None
            ctx.on_delta(chunk)

    delta_cb: Callable[[str], None] | None = _delta_wrapper if ctx.on_delta is not None else None
    task: TaskRecord | None = None
    reported: TaskReport | None = None
    prompt_to_send = dom_prompt
    on_poll_cb: Callable[[], AskResponse | None] | None = None
    on_activity_check_cb: Callable[[], bool] | None = None
    on_dom_activity_cb: Callable[[], None] | None = None
    nudge_prompt: str | None = None
    nudge_wait_s = 0.0
    watch_existing = False

    if ctx.use_mcp:
        repo_p = Path(ctx.repo_path) if ctx.repo_path else None
        if resume_task_id:
            reopened = reopen_task(resume_task_id, ttl_s=ctx.task_ttl_s)
            if reopened is None:
                print(
                    f"warning: task '{resume_task_id}' could not be reopened; creating a new task",
                    file=sys.stderr,
                )
            elif reopened.status == "reported":
                rep = read_task_report(reopened.task_id)
                if rep is not None:
                    elapsed_ms = int((time.monotonic() - ctx.t0) * 1000)
                    effective_url = turn_chat_url or fallback_chat_url
                    if attempt == 0 and ctx.on_start is not None:
                        ctx.on_start(
                            ctx.model,
                            ctx.acquired.name,
                            ctx.acquired.profile.type,
                            ctx.repo_path,
                            reopened.task_id,
                        )
                    if ctx.on_session is not None and effective_url and is_continuable_chat_url(effective_url):
                        ctx.on_session(effective_url)
                    if captured_task_id is not None and not captured_task_id:
                        captured_task_id.append(reopened.task_id)
                    return AskResult(
                        response=rep.summary,
                        model=ctx.model,
                        profile=ctx.acquired.name,
                        profile_type=ctx.acquired.profile.type,
                        chat_url=effective_url,
                        repo_path=ctx.repo_path,
                        elapsed_ms=elapsed_ms,
                        completed_at=_utc_iso(),
                        outcome=rep.outcome,
                        task_id=reopened.task_id,
                        summary=rep.summary,
                        changed_files=tuple(rep.changed_files),
                        commands_run=tuple(rep.commands_run),
                    )
                print(
                    f"warning: task '{reopened.task_id}' is marked reported but its report is missing; "
                    "creating a new task",
                    file=sys.stderr,
                )
            else:
                task = reopened
                watch_existing = True
        if task is None:
            task = enqueue_task(
                raw_prompt,
                repo_path=repo_p,
                workspace_roots=ctx.workspace_roots,
                ttl_s=ctx.task_ttl_s,
            )
        if captured_task_id is not None and (not captured_task_id or captured_task_id[-1] != task.task_id):
            captured_task_id.append(task.task_id)
        if warn_workspace and repo_p is not None and not task.workspace_matched:
            roots_src = (
                "GemBridge workspace_roots" if ctx.workspace_roots_from_live else "configured mcp.workspace_roots"
            )
            print(
                f"warning: repo path {repo_p} is outside {roots_src}",
                file=sys.stderr,
            )
        prompt_to_send = build_inline_prompt(
            raw_prompt,
            task.task_id,
            workspace_hint=task.workspace_hint,
            app_mention=ctx.cfg.mcp.app_mention,
            include_mention=include_mention,
        )
        if ctx.cfg.mcp.nudge_enabled and not ctx.no_nudge:
            nudge_prompt = build_nudge_prompt(task.task_id, app_mention=ctx.cfg.mcp.app_mention)
            nudge_wait_s = ctx.cfg.mcp.nudge_wait_s

        last_seen_progress_count = 0
        last_dom_touch: float | None = None

        def _poll_task() -> AskResponse | None:
            nonlocal reported
            assert task is not None
            rep = read_task_report(task.task_id)
            if rep is not None:
                reported = rep
                return AskResponse(response=rep.summary, model=ctx.model, chat_url=turn_chat_url or "")
            return None

        def _check_progress_activity() -> bool:
            nonlocal last_seen_progress_count
            assert task is not None
            rec = get_task(task.task_id)
            if rec is None or rec.progress_count <= last_seen_progress_count:
                return False
            last_seen_progress_count = rec.progress_count
            if rec.progress is not None and ctx.on_progress is not None:
                ctx.on_progress(
                    task.task_id,
                    rec.progress.progress_percent,
                    rec.progress.status_summary,
                    rec.progress.estimated_remaining_seconds,
                )
            return True

        def _on_dom_activity() -> None:
            nonlocal last_dom_touch
            assert task is not None
            now_mono = time.monotonic()
            if last_dom_touch is not None and now_mono - last_dom_touch < 30.0:
                return
            last_dom_touch = now_mono
            with contextlib.suppress(ValueError, OSError, Timeout):
                touch_task_activity(task.task_id)

        on_poll_cb = _poll_task
        on_activity_check_cb = _check_progress_activity
        on_dom_activity_cb = _on_dom_activity

    emitted_session_url = ""

    def _record_worker_claim(url: str) -> None:
        if not is_continuable_chat_url(url):
            return
        tid = task.task_id if task is not None else ""
        with contextlib.suppress(OSError):
            ctx.acquired.lease.set_claim(chat_url=url, task_id=tid)
        from .browser_reaper import write_runner_lease

        with contextlib.suppress(OSError, GemdelegateError):
            write_runner_lease(ctx.acquired.profile_dir, task_id=tid, chat_url=url)

    if turn_chat_url:
        _record_worker_claim(turn_chat_url)

    def _on_chat_url(url: str) -> None:
        nonlocal emitted_session_url
        if not is_continuable_chat_url(url):
            return
        _record_worker_claim(url)
        if captured_chat_url is not None and (not captured_chat_url or captured_chat_url[-1] != url):
            captured_chat_url.append(url)
        if ctx.on_session is not None and url != emitted_session_url:
            emitted_session_url = url
            ctx.on_session(url)
        if ctx.save_session_state:
            with contextlib.suppress(OSError):
                save_session(
                    ctx.acquired.name,
                    ctx.repo_path,
                    ChatSession(
                        chat_url=url,
                        mentioned_app=(ctx.cfg.mcp.app_mention.strip() or "@Gembridge") if ctx.use_mcp else "",
                        task_mode=(ctx.ui_mode != "chat"),
                        ui_mode=ctx.ui_mode or "task",
                        model=ctx.model,
                        updated_at=_utc_iso(),
                    ),
                )

    if attempt == 0 and ctx.on_start is not None:
        ctx.on_start(
            ctx.model,
            ctx.acquired.name,
            ctx.acquired.profile.type,
            ctx.repo_path,
            task.task_id if task is not None else None,
        )
    elif attempt > 0 and task is not None and ctx.on_task is not None:
        ctx.on_task(task.task_id, attempt)

    try:
        enforce_pacing(ctx.acquired.name, ctx.model, ctx.cfg.pacing, reserve=True)
    except (KeyboardInterrupt, SignalTerminated):
        if task is not None:
            with contextlib.suppress(ValueError, OSError):
                cancel_task(task.task_id, reason="signal")
        raise
    effective_turn_timeout = ctx.timeout_s if ctx.timeout_s is not None else float(ctx.cfg.limits.timeout_s)
    wait_for_idle_s = (
        min(float(ctx.cfg.limits.lock_wait_s), effective_turn_timeout)
        if (turn_chat_url is not None and not watch_existing)
        else 0.0
    )
    try:
        ans = asyncio.run(
            ctx.be.ask(
                prompt=prompt_to_send,
                profile_dir=ctx.acquired.profile_dir,
                proxy_url=ctx.proxy_url,
                timezone=ctx.active_tz,
                model=ctx.model,
                thinking_level=ctx.thinking_level,
                chat_url=turn_chat_url,
                timeout_s=effective_turn_timeout,
                poll_interval_ms=ctx.cfg.limits.poll_interval_ms,
                settle_ms=ctx.cfg.limits.settle_ms,
                headed=ctx.use_headed,
                max_concurrency=ctx.acquired.profile.max_concurrency,
                browser_binary=ctx.acquired.profile.browser_binary,
                extra_args=ctx.acquired.profile.extra_args,
                password_store=ctx.acquired.profile.password_store,
                forbidden_emails_sha256=ctx.cfg.forbidden_emails_sha256,
                webrtc_js_patch=ctx.cfg.browser.webrtc_js_patch,
                keep_alive=ctx.cfg.browser.keep_alive,
                approval_tracker=ctx.tracker,
                profile_name=ctx.acquired.name,
                task_id=task.task_id if task is not None else None,
                on_delta=delta_cb,
                on_poll=on_poll_cb,
                nudge_prompt=nudge_prompt,
                nudge_wait_s=nudge_wait_s,
                is_continuation=is_continuation,
                page_load_timeout_s=float(ctx.cfg.limits.page_load_timeout_s),
                ui_mode=ctx.ui_mode,
                on_activity_check=on_activity_check_cb,
                on_dom_activity=on_dom_activity_cb,
                on_chat_url=_on_chat_url,
                on_action_event=ctx.on_action_event,
                max_task_duration_s=float(ctx.cfg.limits.max_task_duration_s),
                watch_existing=watch_existing,
                wait_for_idle_s=wait_for_idle_s,
                **({"dump_dom_dir": ctx.dump_dom} if ctx.dump_dom is not None else {}),
            )
        )
    except (KeyboardInterrupt, SignalTerminated):
        if task is not None:
            with contextlib.suppress(ValueError, OSError):
                cancel_task(task.task_id, reason="signal")
        raise
    except GemdelegateError as exc:
        if exc.code in ("RESPONSE_TIMEOUT", "TRANSIENT_UI_ERROR") and task is not None:
            if exc.code == "TRANSIENT_UI_ERROR":
                reason = "transient UI error"
            else:
                reason = "hard duration ceiling" if "max_task_duration_s" in exc.message else "inactivity timeout"
            with contextlib.suppress(ValueError, OSError, Timeout):
                fail_task(task.task_id, reason=reason)
        if exc.code in HALT_ERROR_CODES:
            halt_profile(
                ctx.acquired.profile_dir,
                profile=ctx.acquired.name,
                code=exc.code,
                reason=exc.message,
                close_browser=True,
            )
        if emitted_any:
            raise GemdelegateError(
                "PARTIAL_RESPONSE",
                f"{exc.message} (partial stream emitted)",
                exc.hint,
            ) from exc
        raise

    elapsed_ms = int((time.monotonic() - ctx.t0) * 1000)
    effective_url = ans.chat_url or fallback_chat_url
    if ctx.save_session_state and is_continuable_chat_url(effective_url):
        save_session(
            ctx.acquired.name,
            ctx.repo_path,
            ChatSession(
                chat_url=effective_url,
                mentioned_app=(ctx.cfg.mcp.app_mention.strip() or "@Gembridge") if ctx.use_mcp else "",
                task_mode=(ctx.ui_mode != "chat"),
                ui_mode=ctx.ui_mode or "task",
                model=ans.model or ctx.model,
                updated_at=_utc_iso(),
            ),
        )
    base = AskResult(
        response=ans.response,
        model=ans.model,
        profile=ctx.acquired.name,
        profile_type=ctx.acquired.profile.type,
        chat_url=effective_url,
        repo_path=ctx.repo_path,
        elapsed_ms=elapsed_ms,
        completed_at=_utc_iso(),
        summary=ans.response,
    )
    if task is None:
        return base
    if reported is None:
        reported = read_task_report(task.task_id)
    if reported is None:
        return base._replace(
            status="completed_unreported",
            task_id=task.task_id,
            reply_excerpt=excerpt_text(ans.response),
        )
    return base._replace(
        response=reported.summary,
        outcome=reported.outcome,
        task_id=task.task_id,
        summary=reported.summary,
        changed_files=tuple(reported.changed_files),
        commands_run=tuple(reported.commands_run),
    )


def execute_ask(
    cfg: Config,
    *,
    prompt_arg: str | None = None,
    prompt_file: Path | None = None,
    repo_path: Path | None = None,
    no_prefix: bool = False,
    no_input: bool = False,
    profile_name: str | None = None,
    cli_model: str | None = None,
    thinking_level: ThinkingLevel | None = None,
    chat_url: str | None = None,
    continue_session: bool = False,
    resume_task_id: str | None = None,
    cli_proxy: str | None = None,
    cli_timezone: str | None = None,
    refresh_timezone: bool = False,
    timeout_s: float | None = None,
    task_ttl_s: int | None = None,
    headed: bool | None = None,
    allow_dom_fallback: bool = False,
    ui_mode: UiMode | None = None,
    skip_ui_mode: bool = False,
    approval_mode: ApprovalMode | None = None,
    no_nudge: bool = False,
    acceptance: list[str] | None = None,
    acceptance_retries: int | None = None,
    acceptance_timeout_s: float | None = None,
    dump_dom: Path | None = None,
    events_file: Path | None = None,
    cwd: Path | None = None,
    stdin: TextIO | None = None,
    backend: GeminiBackend | None = None,
    geoip_transport: httpx.BaseTransport | None = None,
    hub_transport: httpx.BaseTransport | None = None,
    on_start: Callable[[str | None, str, str, str | None, str | None], None] | None = None,
    on_task: Callable[[str, int], None] | None = None,
    on_delta: Callable[[str], None] | None = None,
    on_progress: Callable[[str, float, str, int | None], None] | None = None,
    on_session: Callable[[str], None] | None = None,
) -> AskResult:
    t0 = time.monotonic()
    if timeout_s is not None and (not math.isfinite(timeout_s) or timeout_s <= 0):
        raise GemdelegateError(
            "INVALID_INPUT",
            "timeout_s must be > 0",
            "pass a positive number of seconds to --timeout",
        )
    if task_ttl_s is not None and task_ttl_s <= 0:
        raise GemdelegateError(
            "INVALID_INPUT",
            "task_ttl_s must be > 0",
            "pass a positive number of seconds to --task-ttl",
        )
    if acceptance_timeout_s is not None and (math.isnan(acceptance_timeout_s) or acceptance_timeout_s <= 0):
        raise GemdelegateError(
            "INVALID_INPUT",
            "acceptance_timeout_s must be > 0",
            "pass a positive number of seconds to --acceptance-timeout",
        )
    prepared = prepare_prompt(
        prompt_arg,
        prompt_file=prompt_file,
        repo_path=repo_path,
        no_prefix=no_prefix,
        no_input=no_input,
        stdin=stdin,
        cwd=cwd,
    )
    use_mcp = cfg.mcp.enabled and not no_prefix
    effective_workspace_roots: dict[str, str] = dict(cfg.mcp.workspace_roots)
    workspace_roots_from_live = False
    if use_mcp:
        hub_ok, hub_detail = check_gembridge_health(cfg.mcp.gembridge_health_url, transport=hub_transport)
        if not hub_ok:
            if allow_dom_fallback:
                print(
                    f"warning: GemBridge MCP hub unavailable ({hub_detail}); falling back to direct DOM mode",
                    file=sys.stderr,
                )
                use_mcp = False
            else:
                raise GemdelegateError(
                    "MCP_UNAVAILABLE",
                    f"GemBridge MCP hub unavailable: {hub_detail}",
                    "start GemBridge or pass --allow-dom-fallback",
                )
        else:
            effective_workspace_roots, drift, workspace_roots_from_live = resolve_workspace_roots(
                cfg.mcp.workspace_roots,
                health_url=cfg.mcp.gembridge_health_url,
                transport=hub_transport,
            )
            if drift:
                print(
                    "warning: mcp.workspace_roots drifts from GemBridge "
                    f"({'; '.join(drift)}); using GemBridge live roots",
                    file=sys.stderr,
                )
            elif (
                not workspace_roots_from_live
                and not normalize_workspace_roots(cfg.mcp.workspace_roots)
                and prepared.repo_path is not None
            ):
                print(
                    "warning: GemBridge live workspace_roots unavailable and mcp.workspace_roots is empty; "
                    "using raw repo path",
                    file=sys.stderr,
                )

    queue_chat_url: str | None = None
    if chat_url and is_continuable_chat_url(chat_url):
        queue_chat_url = chat_url
    elif continue_session or resume_task_id:
        hint_profile = profile_name or cfg.default_profile
        if hint_profile:
            with contextlib.suppress(GemdelegateError):
                pre_saved = load_session(hint_profile, prepared.repo_path)
                if pre_saved is not None and is_continuable_chat_url(pre_saved.chat_url):
                    queue_chat_url = pre_saved.chat_url

    chat_claim: ChatTurnClaim | None = None
    effective_timeout_pre = timeout_s if timeout_s is not None else float(cfg.limits.timeout_s)
    if queue_chat_url is not None:
        queue_wait_s = min(float(cfg.limits.lock_wait_s), effective_timeout_pre)
        chat_claim = acquire_chat_turn(
            chat_url=queue_chat_url,
            profile=profile_name or cfg.default_profile or "",
            delivery_mode="mcp" if use_mcp else "dom",
            prompt=prepared.raw_prompt,
            wait_s=queue_wait_s,
        )
        if chat_claim.role == "follower":
            shared = chat_claim.result or {}
            return AskResult(
                response=str(shared.get("response", "")),
                model=shared.get("model"),
                profile=str(shared.get("profile", profile_name or cfg.default_profile or "")),
                profile_type=str(shared.get("profile_type", "")),
                chat_url=str(shared.get("chat_url", queue_chat_url)),
                repo_path=shared.get("repo_path"),
                elapsed_ms=int((time.monotonic() - t0) * 1000),
                completed_at=str(shared.get("completed_at", _utc_iso())),
                status=str(shared.get("status", "ok")),
                outcome=str(shared.get("outcome", "completed")),
                task_id=shared.get("task_id"),
                summary=str(shared.get("summary", "")),
                changed_files=tuple(shared.get("changed_files") or ()),
                commands_run=tuple(shared.get("commands_run") or ()),
                untrusted=bool(shared.get("untrusted", True)),
                reply_excerpt=str(shared.get("reply_excerpt", "")),
                acceptance_passed=shared.get("acceptance_passed"),
                acceptance_attempts=int(shared.get("acceptance_attempts", 0)),
                coalesced=chat_claim.coalesced,
                coalesced_count=chat_claim.coalesced_count,
            )

    acquired: AcquiredProfile | None = None
    be: GeminiBackend | None = None
    event_writer = NdjsonEventWriter(events_file) if events_file is not None else None
    with _signal_guard():
        try:
            acquired = resolve_and_acquire_profile(cfg, profile_name=profile_name)
            from .browser_reaper import clear_runner_lease, spawn_idle_reaper, write_runner_lease
            from .locking import touch_browser_last_used

            write_runner_lease(acquired.profile_dir)
            proxy_url = resolve_proxy_url(cli_proxy, acquired.profile, cfg)
            verify_proxy_running(proxy_url, timeout_s=cfg.proxy.connect_timeout_s)
            expected_tz = resolve_expected_timezone(cli_timezone, acquired.profile, cfg)
            expected_country = resolve_expected_country(acquired.profile, cfg)
            tz_res = verify_timezone(
                proxy_url,
                expected_tz,
                cfg,
                expected_country=expected_country,
                refresh=refresh_timezone,
                transport=geoip_transport,
            )
            use_headed = cfg.browser.headed_default if headed is None else headed

            effective_chat_url = chat_url
            is_continuation = False
            include_mention = True
            saved: ChatSession | None = None

            if (continue_session or resume_task_id) and chat_url:
                effective_chat_url = chat_url
                is_continuation = True
                include_mention = False
            elif continue_session or resume_task_id:
                saved = load_session(acquired.name, prepared.repo_path)
                if saved is None:
                    raise GemdelegateError(
                        "INVALID_INPUT",
                        f"no saved chat session found for profile '{acquired.name}'",
                        "run without --continue first to create a saved chat session",
                    )
                effective_chat_url = saved.chat_url
                is_continuation = True
                expected_mention = cfg.mcp.app_mention.strip() or "@Gembridge"
                if saved.mentioned_app and saved.mentioned_app.strip().lower() == expected_mention.lower():
                    include_mention = False

            effective_ui_mode: UiMode | None = (
                None if skip_ui_mode else (ui_mode if ui_mode is not None else cfg.limits.default_mode)
            )
            if (
                not skip_ui_mode
                and is_continuation
                and ui_mode is None
                and saved is not None
                and saved.ui_mode in ("task", "chat")
            ):
                effective_ui_mode = "chat" if saved.ui_mode == "chat" else "task"

            mode_for_resolve: UiMode = effective_ui_mode or "task"
            model = None if skip_ui_mode else resolve_model(cli_model, acquired.profile, ui_mode=mode_for_resolve)
            effective_thinking_level = (
                None
                if skip_ui_mode
                else resolve_thinking_level(thinking_level, acquired.profile, cfg, ui_mode=mode_for_resolve)
            )

            effective_timeout = timeout_s if timeout_s is not None else float(cfg.limits.timeout_s)
            effective_ttl = resolve_task_ttl_s(cfg.mcp.task_ttl_s, effective_timeout, task_ttl_s)

            effective_typing_mode: TypingMode = "insert" if use_mcp else cfg.limits.typing_mode
            be = backend or PlaywrightBackend(
                cfg.selectors,
                pace_after_click_s=cfg.limits.pace_after_click_s,
                typing_mode=effective_typing_mode,
                type_delay_ms=cfg.limits.type_delay_ms,
                submit_delay_min_s=cfg.limits.submit_delay_min_s,
                submit_delay_max_s=cfg.limits.submit_delay_max_s,
            )
            tracker = ApprovalTracker(cfg.approvals, cli_override=approval_mode)
            turn_ctx = _TurnContext(
                cfg=cfg,
                be=be,
                acquired=acquired,
                proxy_url=proxy_url,
                active_tz=tz_res.active_tz,
                model=model,
                thinking_level=effective_thinking_level,
                timeout_s=timeout_s,
                task_ttl_s=effective_ttl,
                use_headed=use_headed,
                tracker=tracker,
                use_mcp=use_mcp,
                ui_mode=effective_ui_mode,
                save_session_state=not skip_ui_mode,
                no_nudge=no_nudge,
                repo_path=prepared.repo_path,
                workspace_roots=effective_workspace_roots,
                workspace_roots_from_live=workspace_roots_from_live,
                dump_dom=dump_dom,
                on_start=on_start,
                on_task=on_task,
                on_delta=on_delta,
                on_progress=on_progress,
                on_session=on_session,
                on_action_event=event_writer.write_event if event_writer is not None else None,
                t0=t0,
            )
            captured_urls: list[str] = []
            captured_task_ids: list[str] = []
            max_transient_retries = max(0, int(cfg.limits.transient_retries))
            transient_attempt = 0
            turn_raw_prompt = (
                chat_claim.combined_prompt
                if (chat_claim is not None and chat_claim.coalesced)
                else prepared.raw_prompt
            )
            turn_dom_prompt = (
                format_dom_prompt(turn_raw_prompt, prepared.repo_path)
                if (chat_claim is not None and chat_claim.coalesced)
                else prepared.final_prompt
            )
            if is_continuation:
                turn_raw_prompt = sanitize_continue_prompt(turn_raw_prompt)
                turn_dom_prompt = format_dom_prompt(turn_raw_prompt, prepared.repo_path)
            turn_url = effective_chat_url
            turn_is_cont = is_continuation
            turn_include_mention = include_mention
            while True:
                try:
                    attempt_resume_task_id = (
                        resume_task_id
                        if transient_attempt == 0
                        else (captured_task_ids[-1] if captured_task_ids else resume_task_id)
                    )
                    result = _run_turn(
                        turn_ctx,
                        raw_prompt=turn_raw_prompt,
                        dom_prompt=turn_dom_prompt,
                        turn_chat_url=turn_url,
                        fallback_chat_url=turn_url or "",
                        is_continuation=turn_is_cont,
                        include_mention=turn_include_mention,
                        warn_workspace=(transient_attempt == 0),
                        attempt=transient_attempt,
                        captured_chat_url=captured_urls,
                        captured_task_id=captured_task_ids,
                        resume_task_id=attempt_resume_task_id,
                    )
                    break
                except GemdelegateError as exc:
                    retryable = (
                        exc.code in ("RESPONSE_TIMEOUT", "TRANSIENT_UI_ERROR")
                        and "max_task_duration_s" not in exc.message
                        and transient_attempt < max_transient_retries
                    )
                    resume_url = (captured_urls[-1] if captured_urls else "") or (turn_url or "")
                    if not (retryable and is_continuable_chat_url(resume_url)):
                        raise
                    transient_attempt += 1
                    print(
                        f"warning: {exc.code}; retrying with --continue on {resume_url} "
                        f"(attempt {transient_attempt}/{max_transient_retries})",
                        file=sys.stderr,
                    )
                    turn_url = resume_url
                    turn_is_cont = True
                    turn_include_mention = False
                    turn_raw_prompt = DEFAULT_CONTINUE_PROMPT
                    turn_dom_prompt = turn_raw_prompt

            if chat_claim is not None and chat_claim.coalesced:
                result = result._replace(
                    coalesced=True,
                    coalesced_count=chat_claim.coalesced_count,
                )

            if not acceptance or result.status != "ok":
                if chat_claim is not None:
                    complete_chat_turn(chat_claim, result._asdict())
                return result

            accept_cwd = Path(prepared.repo_path) if prepared.repo_path else (cwd or Path.cwd())
            max_retries = cfg.mcp.acceptance_retries if acceptance_retries is None else max(0, acceptance_retries)
            acc_timeout = cfg.mcp.acceptance_timeout_s if acceptance_timeout_s is None else acceptance_timeout_s
            attempts = 0
            while True:
                attempts += 1
                acc_res = run_acceptance_commands(acceptance, cwd=accept_cwd, timeout_s=acc_timeout)
                if acc_res.passed:
                    final_res = result._replace(
                        elapsed_ms=int((time.monotonic() - t0) * 1000),
                        completed_at=_utc_iso(),
                        acceptance_passed=True,
                        acceptance_attempts=attempts,
                    )
                    if chat_claim is not None:
                        complete_chat_turn(chat_claim, final_res._asdict())
                    return final_res
                if attempts > max_retries:
                    final_res = result._replace(
                        elapsed_ms=int((time.monotonic() - t0) * 1000),
                        completed_at=_utc_iso(),
                        status="acceptance_failed",
                        acceptance_passed=False,
                        acceptance_attempts=attempts,
                    )
                    if chat_claim is not None:
                        complete_chat_turn(chat_claim, final_res._asdict())
                    return final_res
                retry_prompt = build_acceptance_retry_prompt(
                    prepared.raw_prompt,
                    acc_res,
                    attempt=attempts,
                    max_attempts=max_retries,
                )
                result = _run_turn(
                    turn_ctx,
                    raw_prompt=retry_prompt,
                    dom_prompt=retry_prompt,
                    turn_chat_url=result.chat_url or effective_chat_url,
                    fallback_chat_url=result.chat_url,
                    is_continuation=True,
                    include_mention=False,
                    attempt=attempts,
                )
                if result.status == "completed_unreported":
                    final_res = result._replace(
                        acceptance_passed=False,
                        acceptance_attempts=attempts,
                    )
                    if chat_claim is not None:
                        complete_chat_turn(chat_claim, final_res._asdict())
                    return final_res
        except GemdelegateError as exc:
            if chat_claim is not None:
                fail_chat_turn(chat_claim, exc)
            raise
        finally:
            if event_writer is not None:
                event_writer.close()
            if chat_claim is not None:
                abort_chat_turn(chat_claim)
            if acquired is not None:
                from .browser_reaper import clear_runner_lease, spawn_idle_reaper
                from .locking import touch_browser_last_used

                clear_runner_lease(acquired.profile_dir, pid=os.getpid())
                acquired.lease.release()
                if be is not None and not cfg.browser.keep_alive:
                    be.shutdown_if_idle(acquired.profile_dir, acquired.profile.max_concurrency)
                elif cfg.browser.keep_alive:
                    touch_browser_last_used(acquired.profile_dir)
                    spawn_idle_reaper(
                        acquired.profile_dir,
                        max_concurrency=acquired.profile.max_concurrency,
                        idle_stop_s=cfg.browser.idle_stop_s,
                        watchdog_pct=cfg.browser.idle_cpu_watchdog_pct,
                        watchdog_s=cfg.browser.idle_cpu_watchdog_s,
                    )


def execute_status(
    cfg: Config,
    *,
    profile_name: str | None = None,
    cli_proxy: str | None = None,
    cli_timezone: str | None = None,
    refresh_timezone: bool = False,
    backend: GeminiBackend | None = None,
    geoip_transport: httpx.BaseTransport | None = None,
) -> StatusResult:
    name, prof, pdir = resolve_profile_for_status(cfg, profile_name=profile_name)
    proxy_url = resolve_proxy_url(cli_proxy, prof, cfg)
    verify_proxy_running(proxy_url, timeout_s=cfg.proxy.connect_timeout_s)
    expected_tz = resolve_expected_timezone(cli_timezone, prof, cfg)
    expected_country = resolve_expected_country(prof, cfg)
    tz_res = verify_timezone(
        proxy_url,
        expected_tz,
        cfg,
        expected_country=expected_country,
        refresh=refresh_timezone,
        transport=geoip_transport,
    )
    be = backend or PlaywrightBackend(cfg.selectors)
    auth = asyncio.run(
        be.probe_auth(
            profile_dir=pdir,
            proxy_url=proxy_url,
            timezone=tz_res.active_tz,
            max_concurrency=prof.max_concurrency,
            browser_binary=prof.browser_binary,
            extra_args=prof.extra_args,
            password_store=prof.password_store,
            headed=cfg.browser.headed_default,
            keep_alive=cfg.browser.keep_alive,
            webrtc_js_patch=cfg.browser.webrtc_js_patch,
            page_load_timeout_s=float(cfg.limits.page_load_timeout_s),
        )
    )
    if cfg.browser.keep_alive and auth:
        from .browser_reaper import spawn_idle_reaper
        from .locking import touch_browser_last_used

        touch_browser_last_used(pdir)
        spawn_idle_reaper(
            pdir,
            max_concurrency=prof.max_concurrency,
            idle_stop_s=cfg.browser.idle_stop_s,
            watchdog_pct=cfg.browser.idle_cpu_watchdog_pct,
            watchdog_s=cfg.browser.idle_cpu_watchdog_s,
        )
    slots = active_slot_count(pdir, prof.max_concurrency)
    return StatusResult(
        profile=name,
        profile_type=prof.type,
        proxy_url=redact_proxy_url(proxy_url),
        timezone=tz_res.active_tz,
        detected_timezone=tz_res.detected_tz,
        authenticated=auth,
        active_slots=slots,
        max_concurrency=prof.max_concurrency,
    )
