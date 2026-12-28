"""action_events.py: normalized NDJSON action event schema, deduplication tracker, and incremental writer."""

from __future__ import annotations

import contextlib
import datetime
import json
import os
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TextIO

ActionType = Literal["thinking", "tool_call", "skill", "memory", "response", "status"]
ActionStatus = Literal["running", "done", "error"]

_VALID_ACTION_TYPES: frozenset[str] = frozenset({"thinking", "tool_call", "skill", "memory", "response", "status"})
_VALID_ACTION_STATUSES: frozenset[str] = frozenset({"running", "done", "error"})


def utc_now_iso() -> str:
    """Return UTC ISO-8601 timestamp with millisecond precision and trailing 'Z'."""
    now = datetime.datetime.now(datetime.UTC)
    return now.isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class ScrapedAction:
    """Raw action item scraped read-only from Gemini Web DOM on a single poll tick."""

    id: str
    type: ActionType
    title: str
    subtitle: str = ""
    status: ActionStatus = "running"
    detail: str = ""
    transient: bool = False


@dataclass(frozen=True)
class ActionEvent:
    """Normalized NDJSON action event written to the live events stream."""

    ts: str
    id: str
    type: ActionType
    title: str
    subtitle: str = ""
    status: ActionStatus = "running"
    detail: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "ts": self.ts,
            "id": self.id,
            "type": self.type,
            "title": self.title,
            "subtitle": self.subtitle,
            "status": self.status,
            "detail": self.detail,
        }

    def to_json_line(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, separators=(",", ":"))


_StateTuple = tuple[ActionType, str, str, ActionStatus, str]


class ActionEventTracker:
    """Deduplicates scraped DOM actions across poll ticks and emits ordered state transitions."""

    def __init__(self, *, response_min_step_chars: int = 128) -> None:
        self._seen: dict[str, _StateTuple] = {}
        self._transient_ids: set[str] = set()
        self._response_min_step_chars = max(1, int(response_min_step_chars))
        self._last_response_len = 0

    def _maybe_emit(
        self,
        *,
        event_id: str,
        action_type: ActionType,
        title: str,
        subtitle: str,
        status: ActionStatus,
        detail: str,
        ts: str,
    ) -> ActionEvent | None:
        state: _StateTuple = (action_type, title, subtitle, status, detail)
        if self._seen.get(event_id) == state:
            return None
        self._seen[event_id] = state
        return ActionEvent(
            ts=ts,
            id=event_id,
            type=action_type,
            title=title,
            subtitle=subtitle,
            status=status,
            detail=detail,
        )

    def ingest(
        self,
        actions: Sequence[ScrapedAction],
        *,
        response_text: str = "",
        busy: bool = False,
        now_ts: str | None = None,
    ) -> list[ActionEvent]:
        """Process one poll tick's scraped actions and response text, returning only new/changed events."""
        ts = now_ts or utc_now_iso()
        emitted: list[ActionEvent] = []
        current_ids: set[str] = set()

        for item in actions:
            if not item.title.strip():
                continue
            current_ids.add(item.id)
            if item.transient:
                self._transient_ids.add(item.id)
            ev = self._maybe_emit(
                event_id=item.id,
                action_type=item.type,
                title=item.title,
                subtitle=item.subtitle,
                status=item.status,
                detail=item.detail,
                ts=ts,
            )
            if ev is not None:
                emitted.append(ev)

        # Transient running indicators (e.g. tool-call-loading banners) disappear once complete.
        for tid in list(self._transient_ids):
            if tid in current_ids:
                continue
            prev = self._seen.get(tid)
            if prev is not None and prev[3] == "running":
                ev = self._maybe_emit(
                    event_id=tid,
                    action_type=prev[0],
                    title=prev[1],
                    subtitle=prev[2],
                    status="done",
                    detail=prev[4],
                    ts=ts,
                )
                if ev is not None:
                    emitted.append(ev)
            self._transient_ids.discard(tid)

        # Track response progress incrementally without spamming every tiny token delta.
        resp_len = len(response_text)
        if resp_len > 0:
            resp_status: ActionStatus = "running" if busy else "done"
            resp_title = "Generating response" if busy else "Response ready"
            prev_resp = self._seen.get("response")
            if resp_len < self._last_response_len:
                self._last_response_len = 0
            should_update = (
                prev_resp is None
                or prev_resp[3] != resp_status
                or (resp_len - self._last_response_len) >= self._response_min_step_chars
                or (not busy and resp_len != self._last_response_len)
            )
            if should_update:
                self._last_response_len = resp_len
                ev = self._maybe_emit(
                    event_id="response",
                    action_type="response",
                    title=resp_title,
                    subtitle=f"{resp_len} chars",
                    status=resp_status,
                    detail="",
                    ts=ts,
                )
                if ev is not None:
                    emitted.append(ev)

        return emitted

    def reset_response_progress(self) -> None:
        """Reset tracked response length (e.g. when a nudge begins a fresh reply)."""
        self._last_response_len = 0

    def is_running(self, event_id: str) -> bool:
        """Return True when event_id was last emitted with status 'running'."""
        prev = self._seen.get(event_id)
        return prev is not None and prev[3] == "running"

    def emit_status(
        self,
        title: str,
        *,
        subtitle: str = "",
        status: ActionStatus = "running",
        detail: str = "",
        event_id: str = "status",
        now_ts: str | None = None,
    ) -> ActionEvent | None:
        """Emit a deduplicated status event (e.g. approval card wait or lifecycle state)."""
        if not title.strip():
            return None
        ts = now_ts or utc_now_iso()
        return self._maybe_emit(
            event_id=event_id,
            action_type="status",
            title=title,
            subtitle=subtitle,
            status=status,
            detail=detail,
            ts=ts,
        )

    def finalize(
        self,
        *,
        ok: bool = True,
        error_detail: str = "",
        now_ts: str | None = None,
    ) -> list[ActionEvent]:
        """Transition any still-running actions to 'done' or 'error' when a turn ends."""
        ts = now_ts or utc_now_iso()
        target_status: ActionStatus = "done" if ok else "error"
        emitted: list[ActionEvent] = []
        for event_id, prev in list(self._seen.items()):
            if prev[3] != "running":
                continue
            title = "Response ready" if (event_id == "response" and ok) else prev[1]
            detail = prev[4] or (error_detail if not ok else "")
            ev = self._maybe_emit(
                event_id=event_id,
                action_type=prev[0],
                title=title,
                subtitle=prev[2],
                status=target_status,
                detail=detail,
                ts=ts,
            )
            if ev is not None:
                emitted.append(ev)
        self._transient_ids.clear()
        return emitted


class NdjsonEventWriter:
    """Append-only, line-flushed NDJSON writer for live action events."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._fp: TextIO | None = None

    def _ensure_open(self) -> TextIO:
        if self._fp is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                self._fp = os.fdopen(fd, "a", encoding="utf-8")
            except Exception:
                os.close(fd)
                raise
        return self._fp

    def write_event(self, event: ActionEvent) -> None:
        with self._lock:
            fp = self._ensure_open()
            fp.write(event.to_json_line() + "\n")
            fp.flush()

    def write_events(self, events: Sequence[ActionEvent]) -> None:
        if not events:
            return
        with self._lock:
            fp = self._ensure_open()
            for ev in events:
                fp.write(ev.to_json_line() + "\n")
            fp.flush()

    def close(self) -> None:
        with self._lock:
            if self._fp is not None:
                with contextlib.suppress(OSError):
                    self._fp.close()
                self._fp = None

    def __enter__(self) -> NdjsonEventWriter:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()
