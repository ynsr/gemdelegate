"""prompt_queue.py: Unlimited per-chat_url prompt queue, locking, and leader/follower coalescing."""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import hashlib
import os
import secrets
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

import pydantic
from filelock import FileLock, Timeout

from .config import state_dir
from .errors import GemdelegateError
from .locking import is_pid_alive

DeliveryMode = Literal["dom", "mcp"]
QueueEntryStatus = Literal["queued", "running", "done", "failed"]

_FINISHED_ENTRY_TTL_S = 300.0
_META_LOCK_TIMEOUT_S = 10.0


class QueueEntry(pydantic.BaseModel):
    entry_id: str
    chat_url: str
    chat_key: str
    profile: str
    delivery_mode: DeliveryMode
    prompt: str
    pid: int
    created_at: float
    enqueued_at: str
    status: QueueEntryStatus = "queued"
    batch_leader_id: str | None = None
    coalesced: bool = False
    coalesced_count: int = 1
    finished_at: float | None = None
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None


@dataclasses.dataclass
class ChatTurnClaim:
    role: Literal["leader", "follower"]
    chat_url: str
    chat_key: str
    entry: QueueEntry
    combined_prompt: str = ""
    coalesced: bool = False
    coalesced_count: int = 1
    follower_entries: list[QueueEntry] = dataclasses.field(default_factory=list)
    exec_lock: FileLock | None = None
    result: dict[str, Any] | None = None
    _closed: bool = False


def normalize_chat_url(url: str) -> str:
    return url.strip().rstrip("/")


def chat_url_key(url: str) -> str:
    return hashlib.sha256(normalize_chat_url(url).encode("utf-8")).hexdigest()[:16]


def _utc_iso(ts: float) -> str:
    return (
        datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _queue_dir() -> Path:
    base = state_dir() / "queue"
    base.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(base, 0o700)
    return base


def _meta_lock(chat_key: str) -> FileLock:
    return FileLock(str(_queue_dir() / f"chat-{chat_key}.meta.lock"), timeout=_META_LOCK_TIMEOUT_S)


def _exec_lock(chat_key: str) -> FileLock:
    return FileLock(str(_queue_dir() / f"chat-{chat_key}.exec.lock"), timeout=0)


def _entry_path(entry_id: str) -> Path:
    return _queue_dir() / f"entry-{entry_id}.json"


def _write_entry(entry: QueueEntry) -> None:
    path = _entry_path(entry.entry_id)
    content = entry.model_dump_json(indent=2) + "\n"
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


def _read_entry(path: Path) -> QueueEntry | None:
    if not path.exists():
        return None
    try:
        return QueueEntry.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _remove_entry(entry_id: str) -> None:
    with contextlib.suppress(OSError):
        _entry_path(entry_id).unlink()


def _prune_stale_entries(entries: list[QueueEntry], *, now: float) -> list[QueueEntry]:
    alive: list[QueueEntry] = []
    for entry in entries:
        if entry.status in {"queued", "running"} and not is_pid_alive(entry.pid):
            _remove_entry(entry.entry_id)
            continue
        if entry.status in {"done", "failed"}:
            finished_at = entry.finished_at or entry.created_at
            if (now - finished_at) > _FINISHED_ENTRY_TTL_S or not is_pid_alive(entry.pid):
                _remove_entry(entry.entry_id)
            continue
        alive.append(entry)
    return alive


def _scan_entries(chat_key: str | None = None) -> list[QueueEntry]:
    base = _queue_dir()
    found: list[QueueEntry] = []
    for path in base.glob("entry-*.json"):
        entry = _read_entry(path)
        if entry is None:
            continue
        if chat_key is not None and entry.chat_key != chat_key:
            continue
        found.append(entry)
    found.sort(key=lambda e: (e.created_at, e.entry_id))
    return found


def format_coalesced_prompt(prompts: Sequence[str]) -> str:
    """Combine one or more queued prompts with clear separators and numbering."""
    cleaned = [p.strip() for p in prompts if p.strip()]
    if not cleaned:
        return ""
    if len(cleaned) == 1:
        return cleaned[0]
    total = len(cleaned)
    sections = [f"[Queued Message {idx}/{total}]\n{text}" for idx, text in enumerate(cleaned, 1)]
    header = f"Multiple queued messages for this chat ({total} total):"
    return header + "\n\n" + "\n\n---\n\n".join(sections)


def list_queued_prompts(
    *,
    chat_url: str | None = None,
    include_running: bool = True,
) -> list[QueueEntry]:
    """List currently queued (and optionally running) prompts, pruning dead queued PIDs."""
    key = chat_url_key(chat_url) if chat_url and chat_url.strip() else None
    now = time.time()
    entries = _prune_stale_entries(_scan_entries(chat_key=key), now=now)
    allowed: set[str] = {"queued", "running"} if include_running else {"queued"}
    return [e for e in entries if e.status in allowed]


def _error_from_entry(entry: QueueEntry) -> GemdelegateError:
    err = entry.error or {}
    code = str(err.get("code") or "TRANSIENT_UI_ERROR")
    message = str(err.get("message") or "coalesced batch execution failed")
    hint = str(err.get("hint") or "") or None
    exit_code = int(err.get("exit_code", -1))
    return GemdelegateError(code, message, hint, exit_code=exit_code)


def acquire_chat_turn(
    *,
    chat_url: str,
    profile: str,
    delivery_mode: DeliveryMode,
    prompt: str,
    wait_s: float,
    poll_s: float = 0.05,
) -> ChatTurnClaim:
    """Enqueue prompt for *chat_url* and either become the batch leader or await leader result."""
    norm_url = normalize_chat_url(chat_url)
    key = chat_url_key(norm_url)
    now = time.time()
    entry = QueueEntry(
        entry_id=secrets.token_hex(6),
        chat_url=norm_url,
        chat_key=key,
        profile=profile,
        delivery_mode=delivery_mode,
        prompt=prompt,
        pid=os.getpid(),
        created_at=now,
        enqueued_at=_utc_iso(now),
        status="queued",
    )
    with _meta_lock(key):
        _write_entry(entry)

    deadline = time.monotonic() + max(wait_s, 0.0)
    exec_lock = _exec_lock(key)
    try:
        while True:
            with _meta_lock(key):
                current = _read_entry(_entry_path(entry.entry_id))
                if current is None:
                    raise GemdelegateError(
                        "TRANSIENT_UI_ERROR",
                        f"queued prompt {entry.entry_id} disappeared before execution",
                        "retry the command",
                    )
                if current.status == "done":
                    _remove_entry(entry.entry_id)
                    return ChatTurnClaim(
                        role="follower",
                        chat_url=norm_url,
                        chat_key=key,
                        entry=current,
                        coalesced=current.coalesced,
                        coalesced_count=current.coalesced_count,
                        result=current.result,
                    )
                if current.status == "failed":
                    _remove_entry(entry.entry_id)
                    raise _error_from_entry(current)
                claimed_by_other = current.status == "running" and current.batch_leader_id != entry.entry_id
                if claimed_by_other and current.batch_leader_id:
                    leader_rec = _read_entry(_entry_path(current.batch_leader_id))
                    if leader_rec is None or not is_pid_alive(leader_rec.pid):
                        _remove_entry(entry.entry_id)
                        raise GemdelegateError(
                            "TRANSIENT_UI_ERROR",
                            f"coalesced batch leader {current.batch_leader_id} exited unexpectedly",
                            "retry the command",
                        )

            if not claimed_by_other:
                acquired_exec = False
                try:
                    exec_lock.acquire()
                    acquired_exec = True
                except Timeout:
                    acquired_exec = False

                if acquired_exec:
                    try:
                        with _meta_lock(key):
                            current = _read_entry(_entry_path(entry.entry_id))
                            if current is None or current.status != "queued":
                                with contextlib.suppress(Exception):
                                    exec_lock.release()
                                continue

                            candidates = _prune_stale_entries(_scan_entries(chat_key=key), now=time.time())
                            queued = [e for e in candidates if e.status == "queued"]
                            if delivery_mode == "dom":
                                batch = [
                                    e
                                    for e in queued
                                    if e.delivery_mode == "dom"
                                    and (not e.profile or e.profile == current.profile)
                                ]
                                if not any(e.entry_id == entry.entry_id for e in batch):
                                    batch.append(current)
                                batch.sort(key=lambda e: (e.created_at, e.entry_id))
                            else:
                                batch = [current]

                            coalesced = len(batch) > 1
                            coalesced_count = len(batch)
                            followers: list[QueueEntry] = []
                            updated_leader = current.model_copy(
                                update={
                                    "status": "running",
                                    "batch_leader_id": entry.entry_id,
                                    "coalesced": coalesced,
                                    "coalesced_count": coalesced_count,
                                }
                            )
                            _write_entry(updated_leader)
                            for item in batch:
                                if item.entry_id == entry.entry_id:
                                    continue
                                upd = item.model_copy(
                                    update={
                                        "status": "running",
                                        "batch_leader_id": entry.entry_id,
                                        "coalesced": coalesced,
                                        "coalesced_count": coalesced_count,
                                    }
                                )
                                _write_entry(upd)
                                followers.append(upd)

                            combined = format_coalesced_prompt([item.prompt for item in batch])
                            return ChatTurnClaim(
                                role="leader",
                                chat_url=norm_url,
                                chat_key=key,
                                entry=updated_leader,
                                combined_prompt=combined,
                                coalesced=coalesced,
                                coalesced_count=coalesced_count,
                                follower_entries=followers,
                                exec_lock=exec_lock,
                            )
                    except BaseException:
                        with contextlib.suppress(Exception), _meta_lock(key):
                            _remove_entry(entry.entry_id)
                        with contextlib.suppress(Exception):
                            exec_lock.release()
                        raise

            if not claimed_by_other and time.monotonic() >= deadline:
                with _meta_lock(key):
                    latest = _read_entry(_entry_path(entry.entry_id))
                    if latest is not None and latest.status == "queued":
                        _remove_entry(entry.entry_id)
                        raise GemdelegateError(
                            "PROFILE_BUSY",
                            f"timed out waiting for chat {norm_url} after {wait_s:.0f}s",
                            "wait for active requests on this chat to finish or increase limits.lock_wait_s",
                        )
            time.sleep(poll_s)
    except BaseException:
        with contextlib.suppress(Exception), _meta_lock(key):
            latest = _read_entry(_entry_path(entry.entry_id))
            if latest is not None and latest.status == "queued":
                _remove_entry(entry.entry_id)
        raise


def complete_chat_turn(claim: ChatTurnClaim, result_dict: dict[str, Any]) -> None:
    """Publish a leader's completed result to followers and release the per-chat lock."""
    if claim.role != "leader" or claim._closed:
        return
    claim._closed = True
    now = time.time()
    try:
        with _meta_lock(claim.chat_key):
            for follower in claim.follower_entries:
                latest = _read_entry(_entry_path(follower.entry_id))
                if latest is None:
                    continue
                done = latest.model_copy(
                    update={
                        "status": "done",
                        "finished_at": now,
                        "result": result_dict,
                    }
                )
                _write_entry(done)
            _remove_entry(claim.entry.entry_id)
    finally:
        if claim.exec_lock is not None:
            with contextlib.suppress(Exception):
                claim.exec_lock.release()


def fail_chat_turn(claim: ChatTurnClaim, err: GemdelegateError) -> None:
    """Publish a leader's failure to followers and release the per-chat lock."""
    if claim.role != "leader" or claim._closed:
        return
    claim._closed = True
    now = time.time()
    err_payload: dict[str, Any] = {
        "code": err.code,
        "message": err.message,
        "hint": err.hint or "",
        "exit_code": err.exit_code,
    }
    try:
        with _meta_lock(claim.chat_key):
            for follower in claim.follower_entries:
                latest = _read_entry(_entry_path(follower.entry_id))
                if latest is None:
                    continue
                failed = latest.model_copy(
                    update={
                        "status": "failed",
                        "finished_at": now,
                        "error": err_payload,
                    }
                )
                _write_entry(failed)
            _remove_entry(claim.entry.entry_id)
    finally:
        if claim.exec_lock is not None:
            with contextlib.suppress(Exception):
                claim.exec_lock.release()


def abort_chat_turn(claim: ChatTurnClaim, reason: str = "queued batch leader terminated") -> None:
    """Ensure followers are unblocked and lock is released if leader exits unexpectedly."""
    if claim.role != "leader" or claim._closed:
        return
    fail_chat_turn(claim, GemdelegateError("TRANSIENT_UI_ERROR", reason, "retry the command"))
