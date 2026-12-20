"""task_queue.py: Atomic per-task JSON queue, workspace path mapping, and GemBridge health check."""

from __future__ import annotations

import contextlib
import datetime
import math
import os
import re
import secrets
import tempfile
import time
from pathlib import Path
from typing import Literal

import httpx
import pydantic
from filelock import FileLock

from .config import state_dir

MAX_REPORT_SUMMARY_BYTES = 64 * 1024
MAX_PROGRESS_SUMMARY_BYTES = 4 * 1024
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")

TaskOutcome = Literal["completed", "blocked", "failed"]
TaskStatus = Literal["pending", "reported", "cancelled", "failed"]


class TaskProgress(pydantic.BaseModel):
    progress_percent: float
    status_summary: str
    estimated_remaining_seconds: int | None = None
    reported_at: str


class TaskReport(pydantic.BaseModel):
    outcome: TaskOutcome
    summary: str
    changed_files: list[str] = pydantic.Field(default_factory=list)
    commands_run: list[str] = pydantic.Field(default_factory=list)
    reported_at: str


class TaskRecord(pydantic.BaseModel):
    task_id: str
    prompt: str
    repo_path: str | None = None
    workspace_hint: str = ""
    workspace_matched: bool = False
    created_at: float
    ttl_s: int = 7200
    expires_at: float
    last_activity_at: float | None = None
    status: TaskStatus = "pending"
    progress_count: int = 0
    progress: TaskProgress | None = None
    failed_at: float | None = None
    fail_reason: str = ""
    cancelled_at: float | None = None
    cancel_reason: str = ""
    report: TaskReport | None = None


def _utc_iso(ts: float) -> str:
    return (
        datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _validate_task_id(task_id: str) -> str:
    if not isinstance(task_id, str) or not _TASK_ID_RE.fullmatch(task_id):
        raise ValueError(f"invalid task_id: {task_id!r}")
    return task_id


def _tasks_dir() -> Path:
    base = state_dir() / "tasks"
    base.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(base, 0o700)
    return base


def _task_paths(task_id: str) -> tuple[Path, Path]:
    tid = _validate_task_id(task_id)
    base = _tasks_dir()
    return base / f"{tid}.json", base / f"{tid}.lock"


def _write_record(path: Path, record: TaskRecord) -> None:
    content = record.model_dump_json(indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        with contextlib.suppress(OSError):
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _read_record(path: Path) -> TaskRecord | None:
    if not path.exists():
        return None
    try:
        return TaskRecord.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _cap_utf8(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    suffix = "\n...[truncated]"
    budget = max(0, max_bytes - len(suffix.encode("utf-8")))
    clipped = raw[:budget].decode("utf-8", errors="ignore")
    return clipped + suffix


def map_repo_to_gembridge_path(
    repo_path: Path,
    workspace_roots: dict[str, str],
) -> tuple[str, bool]:
    """Map a local repo path to a GemBridge workspace hint, matching deepest root first."""
    resolved_repo = repo_path.expanduser().resolve()
    candidates: list[tuple[int, str, Path]] = []
    for prefix, root_dir in workspace_roots.items():
        if not root_dir:
            continue
        resolved_root = Path(root_dir).expanduser().resolve()
        candidates.append((len(resolved_root.parts), prefix, resolved_root))
    candidates.sort(key=lambda item: item[0], reverse=True)

    for _, prefix, resolved_root in candidates:
        if resolved_repo == resolved_root or resolved_root in resolved_repo.parents:
            rel = resolved_repo.relative_to(resolved_root).as_posix()
            if not prefix:
                return (rel if rel != "." else "."), True
            clean_prefix = prefix.rstrip("/")
            return (f"{clean_prefix}/{rel}" if rel != "." else clean_prefix), True

    return str(resolved_repo), False


def enqueue_task(
    prompt: str,
    *,
    repo_path: Path | None,
    workspace_roots: dict[str, str],
    ttl_s: int = 7200,
    now: float | None = None,
) -> TaskRecord:
    """Create and persist a pending task under state_dir()/tasks."""
    ts = time.time() if now is None else float(now)
    task_id = secrets.token_hex(8)
    workspace_hint = ""
    workspace_matched = False
    repo_str: str | None = None
    if repo_path is not None:
        resolved = repo_path.expanduser().resolve()
        repo_str = str(resolved)
        workspace_hint, workspace_matched = map_repo_to_gembridge_path(resolved, workspace_roots)

    effective_ttl = max(1, int(ttl_s))
    record = TaskRecord(
        task_id=task_id,
        prompt=prompt,
        repo_path=repo_str,
        workspace_hint=workspace_hint,
        workspace_matched=workspace_matched,
        created_at=ts,
        ttl_s=effective_ttl,
        expires_at=ts + effective_ttl,
        last_activity_at=ts,
        status="pending",
    )
    task_path, lock_path = _task_paths(task_id)
    with FileLock(str(lock_path), timeout=10.0):
        _write_record(task_path, record)
    return record


def report_task_progress(
    task_id: str,
    *,
    progress_percent: float,
    status_summary: str,
    estimated_remaining_seconds: int | None = None,
    now: float | None = None,
) -> TaskProgress:
    """Record a task progress heartbeat atomically and slide the task expiry TTL."""
    if isinstance(progress_percent, bool) or not isinstance(progress_percent, (int, float)):
        raise ValueError("progress_percent must be a finite number between 0 and 100")
    pct = float(progress_percent)
    if not math.isfinite(pct) or pct < 0.0 or pct > 100.0:
        raise ValueError("progress_percent must be a finite number between 0 and 100")
    if estimated_remaining_seconds is not None:
        if isinstance(estimated_remaining_seconds, bool) or not isinstance(estimated_remaining_seconds, int):
            raise ValueError("estimated_remaining_seconds must be an integer >= 0")
        if estimated_remaining_seconds < 0:
            raise ValueError("estimated_remaining_seconds must be >= 0")

    task_path, lock_path = _task_paths(task_id)
    ts = time.time() if now is None else float(now)
    with FileLock(str(lock_path), timeout=10.0):
        rec = _read_record(task_path)
        if rec is None:
            raise ValueError(f"task {task_id!r} not found")
        if rec.status == "cancelled":
            raise ValueError(f"task {task_id!r} was cancelled")
        if rec.status == "failed":
            reason = rec.fail_reason or "failed"
            raise ValueError(f"task {task_id!r} failed: {reason}")
        if rec.status == "reported":
            raise ValueError(f"task {task_id!r} was already reported")
        if ts > rec.expires_at:
            raise ValueError(f"task {task_id!r} has expired")
        prog = TaskProgress(
            progress_percent=pct,
            status_summary=_cap_utf8(status_summary, MAX_PROGRESS_SUMMARY_BYTES),
            estimated_remaining_seconds=estimated_remaining_seconds,
            reported_at=_utc_iso(ts),
        )
        rec.progress = prog
        rec.progress_count += 1
        rec.last_activity_at = ts
        rec.expires_at = max(rec.expires_at, ts + max(1, int(rec.ttl_s)))
        _write_record(task_path, rec)
        return prog


def touch_task_activity(task_id: str, *, now: float | None = None) -> bool:
    """Slide last_activity_at and expires_at for an active pending task (DOM activity)."""
    task_path, lock_path = _task_paths(task_id)
    ts = time.time() if now is None else float(now)
    with FileLock(str(lock_path), timeout=10.0):
        rec = _read_record(task_path)
        if rec is None or rec.status != "pending" or ts > rec.expires_at:
            return False
        rec.last_activity_at = ts
        rec.expires_at = max(rec.expires_at, ts + max(1, int(rec.ttl_s)))
        _write_record(task_path, rec)
        return True


def reopen_task(
    task_id: str,
    *,
    ttl_s: int = 7200,
    now: float | None = None,
) -> TaskRecord | None:
    """Re-activate a pending/failed task for watch-first recovery, or return already-reported record.

    Returns None if task_id is invalid, missing, or cancelled.
    """
    try:
        task_path, lock_path = _task_paths(task_id)
    except ValueError:
        return None
    ts = time.time() if now is None else float(now)
    effective_ttl = max(1, int(ttl_s))
    with FileLock(str(lock_path), timeout=10.0):
        rec = _read_record(task_path)
        if rec is None or rec.status == "cancelled":
            return None
        if rec.status == "reported":
            return rec
        new_ttl = max(int(rec.ttl_s), effective_ttl)
        rec.status = "pending"
        rec.failed_at = None
        rec.fail_reason = ""
        rec.ttl_s = new_ttl
        rec.last_activity_at = ts
        rec.expires_at = max(rec.expires_at, ts + new_ttl)
        _write_record(task_path, rec)
        return rec


def fail_task(
    task_id: str,
    *,
    reason: str = "inactivity timeout",
    now: float | None = None,
) -> TaskRecord:
    """Atomically mark a pending task as failed under its file lock."""
    task_path, lock_path = _task_paths(task_id)
    ts = time.time() if now is None else float(now)
    with FileLock(str(lock_path), timeout=10.0):
        rec = _read_record(task_path)
        if rec is None:
            raise ValueError(f"task {task_id!r} not found")
        if rec.status == "reported":
            raise ValueError(f"task {task_id!r} was already reported")
        if rec.status == "cancelled":
            raise ValueError(f"task {task_id!r} was cancelled")
        if rec.status == "failed":
            return rec
        rec.status = "failed"
        rec.failed_at = ts
        rec.fail_reason = reason
        _write_record(task_path, rec)
        return rec


def report_task_done(
    task_id: str,
    *,
    outcome: TaskOutcome,
    summary: str,
    changed_files: list[str] | None = None,
    commands_run: list[str] | None = None,
    now: float | None = None,
) -> TaskReport:
    """Record a task completion report atomically after verifying existence and TTL."""
    if outcome not in ("completed", "blocked", "failed"):
        raise ValueError(f"invalid outcome {outcome!r}; expected completed|blocked|failed")
    task_path, lock_path = _task_paths(task_id)
    ts = time.time() if now is None else float(now)
    with FileLock(str(lock_path), timeout=10.0):
        rec = _read_record(task_path)
        if rec is None:
            raise ValueError(f"task {task_id!r} not found")
        if rec.status == "cancelled":
            raise ValueError(f"task {task_id!r} was cancelled")
        if rec.status == "failed":
            reason = rec.fail_reason or "failed"
            raise ValueError(f"task {task_id!r} failed: {reason}")
        if ts > rec.expires_at:
            raise ValueError(f"task {task_id!r} has expired")
        report = TaskReport(
            outcome=outcome,
            summary=_cap_utf8(summary, MAX_REPORT_SUMMARY_BYTES),
            changed_files=[str(f) for f in (changed_files or [])],
            commands_run=[str(c) for c in (commands_run or [])],
            reported_at=_utc_iso(ts),
        )
        rec.status = "reported"
        rec.last_activity_at = ts
        rec.report = report
        _write_record(task_path, rec)
        return report


def read_task_report(task_id: str) -> TaskReport | None:
    """Fast non-destructive poll helper returning the TaskReport once reported."""
    rec = get_task(task_id)
    if rec is None:
        return None
    return rec.report


def get_task(task_id: str) -> TaskRecord | None:
    """Return a TaskRecord by task_id, or None if missing or invalid."""
    try:
        task_path, _ = _task_paths(task_id)
    except ValueError:
        return None
    return _read_record(task_path)


def list_tasks(
    *,
    include_expired: bool = True,
    limit: int = 20,
    now: float | None = None,
) -> list[TaskRecord]:
    """List persisted tasks sorted newest-first by created_at."""
    base = _tasks_dir()
    ts = time.time() if now is None else float(now)
    records: list[TaskRecord] = []
    for path in base.glob("*.json"):
        rec = _read_record(path)
        if rec is None:
            continue
        if not include_expired and ts > rec.expires_at:
            continue
        records.append(rec)
    records.sort(key=lambda r: r.created_at, reverse=True)
    return records[: max(0, int(limit))]


def cancel_task(
    task_id: str,
    *,
    reason: str = "cancelled by user",
    now: float | None = None,
) -> TaskRecord:
    """Atomically cancel a pending task under its file lock."""
    task_path, lock_path = _task_paths(task_id)
    ts = time.time() if now is None else float(now)
    with FileLock(str(lock_path), timeout=10.0):
        rec = _read_record(task_path)
        if rec is None:
            raise ValueError(f"task {task_id!r} not found")
        if rec.status == "reported":
            raise ValueError(f"task {task_id!r} was already reported")
        if rec.status == "failed":
            raise ValueError(f"task {task_id!r} already failed")
        if rec.status == "cancelled":
            return rec
        rec.status = "cancelled"
        rec.cancelled_at = ts
        rec.cancel_reason = reason
        _write_record(task_path, rec)
        return rec


def build_inline_prompt(
    prompt: str,
    task_id: str,
    workspace_hint: str = "",
    app_mention: str = "@Gembridge",
    *,
    include_mention: bool = True,
) -> str:
    """Build the inline MCP prompt with request, @running-gembridge-tasks skill, and task_id."""
    header_lines: list[str] = []
    if include_mention:
        header_lines.append(app_mention.strip() or "@Gembridge")
    if workspace_hint.strip():
        header_lines.append(f"Workspace: {workspace_hint.strip()}")

    sections: list[str] = []
    if header_lines:
        sections.append("\n".join(header_lines))
    sections.append(prompt.strip())
    sections.append(f'@running-gembridge-tasks task_id="{task_id}"')
    return "\n\n".join(sections)


def build_nudge_prompt(task_id: str, app_mention: str = "@Gembridge") -> str:
    """Build the generalized follow-up nudge prompt when a turn ends without report_task_done."""
    mention = app_mention.strip() or "@Gembridge"
    return (
        f"Your turn ended without calling {mention} gmd__report_task_done for task_id '{task_id}'. "
        "If the task is not finished yet (for example, you paused early, asked for confirmation, "
        "or hit a transient tool/MCP error that may have recovered), continue and complete the remaining work now; "
        f"otherwise—or once finished, blocked, or failed—call {mention} gmd__report_task_done "
        f"for task_id '{task_id}' with outcome (\"completed\"|\"blocked\"|\"failed\"), "
        "summary, changed_files, and commands_run."
    )


def check_gembridge_health(
    url: str,
    timeout_s: float = 2.0,
    transport: httpx.BaseTransport | None = None,
) -> tuple[bool, str]:
    """Probe the local GemBridge health endpoint without routing through ambient proxies."""
    try:
        with httpx.Client(timeout=timeout_s, transport=transport, trust_env=False) as client:
            resp = client.get(url)
        if 200 <= resp.status_code < 300:
            return True, f"HTTP {resp.status_code} ({url})"
        return False, f"HTTP {resp.status_code} ({url})"
    except (httpx.HTTPError, OSError) as exc:
        return False, f"unreachable ({url}): {exc}"
