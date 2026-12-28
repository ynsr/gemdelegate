"""active_chat.py: Read-only CDP discovery of the user's active Gemini Web chat URL."""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import json
import os
import socket
import struct
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from .browser_cdp import probe_cdp_targets, singleton_lock_pid
from .browser_reaper import RunnerLease
from .config import Config, state_dir
from .locking import BrowserMetadata, SlotClaim, is_pid_alive
from .pool import resolve_profile_for_status
from .prompt_queue import QueueEntry
from .session import canonical_chat_url

ActiveChatStatus = Literal["resolved", "ambiguous", "not_found"]
GMD_CHAT_URI_PREFIX = "gmd://chat/"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_MAX_WS_FRAME_BYTES = 1024 * 1024
_FOCUS_EVAL_EXPR = "({visibilityState: document.visibilityState, hasFocus: document.hasFocus()})"


@dataclasses.dataclass(frozen=True)
class ActiveChatCandidate:
    """A candidate non-worker Gemini Web chat tab."""

    url: str
    uri: str
    title: str
    focused: bool | None = None
    visible: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "url": self.url,
            "uri": self.uri,
            "title": self.title,
        }
        if self.focused is not None:
            payload["focused"] = self.focused
        if self.visible is not None:
            payload["visible"] = self.visible
        return payload


@dataclasses.dataclass(frozen=True)
class ActiveChatResult:
    """Structured result for `gmd active-chat`."""

    status: ActiveChatStatus
    profile: str
    url: str | None = None
    uri: str | None = None
    title: str | None = None
    reason: str | None = None
    candidates: tuple[ActiveChatCandidate, ...] = ()
    excluded_worker_urls: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": self.status,
            "profile": self.profile,
        }
        if self.status == "resolved":
            payload["url"] = self.url
            payload["uri"] = self.uri
            payload["title"] = self.title or ""
        if self.reason:
            payload["reason"] = self.reason
        payload["candidates"] = [c.to_dict() for c in self.candidates]
        if self.excluded_worker_urls:
            payload["excluded_worker_urls"] = list(self.excluded_worker_urls)
        return payload


def chat_uri_for_url(url: str) -> str:
    """Build a ``gmd://chat/<url>`` URI from a canonical Gemini chat URL."""
    return f"{GMD_CHAT_URI_PREFIX}{url}"


def _read_browser_metadata_readonly(
    profile_dir: Path,
    *,
    pid_alive: Callable[[int], bool] = is_pid_alive,
) -> BrowserMetadata | None:
    """Read .browser.json strictly read-only without deleting stale or corrupt files."""
    path = profile_dir / ".browser.json"
    if not path.exists():
        return None
    try:
        meta = BrowserMetadata.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not pid_alive(meta.pid):
        return None
    return meta


def _loopback_port_from_ws_url(ws_url: str) -> int | None:
    try:
        parsed = urlparse(ws_url)
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return None
    if host not in _LOOPBACK_HOSTS or port is None or not (1 <= port <= 65535):
        return None
    return port


def discover_cdp_port_readonly(
    profile_dir: Path,
    *,
    pid_alive: Callable[[int], bool] = is_pid_alive,
) -> int | None:
    """Return the loopback CDP port for a running profile browser, or None (strictly read-only)."""
    meta = _read_browser_metadata_readonly(profile_dir, pid_alive=pid_alive)
    if meta is not None:
        port = _loopback_port_from_ws_url(meta.ws_url)
        if port is not None:
            return port

    devtools_file = profile_dir / "DevToolsActivePort"
    singleton_pid = singleton_lock_pid(profile_dir) if devtools_file.exists() else None
    if singleton_pid is not None and pid_alive(singleton_pid):
        try:
            lines = devtools_file.read_text(encoding="utf-8").splitlines()
        except OSError:
            return None
        if lines and lines[0].strip().isdigit():
            port = int(lines[0].strip())
            if 1 <= port <= 65535:
                return port
    return None


def collect_active_worker_chat_urls(
    profile_name: str,
    profile_dir: Path,
    *,
    pid_alive: Callable[[int], bool] = is_pid_alive,
    queue_dir: Path | None = None,
) -> set[str]:
    """Collect canonical chat URLs currently claimed by live gemdelegate workers (strictly read-only)."""
    claimed: set[str] = set()

    def _add_if_valid(raw_url: str | None) -> None:
        if not raw_url:
            return
        canon = canonical_chat_url(raw_url)
        if canon is not None:
            claimed.add(canon)

    if profile_dir.exists():
        # 1. Per-slot worker claims (.slot-<idx>.json)
        with contextlib.suppress(OSError):
            for slot_path in profile_dir.glob(".slot-*.json"):
                try:
                    slot = SlotClaim.model_validate_json(slot_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if pid_alive(slot.pid):
                    _add_if_valid(slot.chat_url)

        # 2. Profile runner lease (.runner-lease.json)
        lease_path = profile_dir / ".runner-lease.json"
        if lease_path.exists():
            try:
                lease = RunnerLease.model_validate_json(lease_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                lease = None
            if lease is not None and pid_alive(lease.pid):
                _add_if_valid(lease.chat_url)

    # 3. Active per-chat prompt queue entries (state_dir()/queue/entry-*.json)
    qdir = queue_dir if queue_dir is not None else (state_dir() / "queue")
    if qdir.exists():
        with contextlib.suppress(OSError):
            for entry_path in qdir.glob("entry-*.json"):
                try:
                    entry = QueueEntry.model_validate_json(entry_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if entry.status not in {"queued", "running"}:
                    continue
                if entry.profile and entry.profile != profile_name:
                    continue
                if pid_alive(entry.pid):
                    _add_if_valid(entry.chat_url)

    return claimed


def _recv_exact(sock: socket.socket, buf: bytearray, n: int, *, deadline: float | None = None) -> bytes:
    while len(buf) < n:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("CDP websocket read timed out")
            sock.settimeout(remaining)
        chunk = sock.recv(max(4096, n - len(buf)))
        if not chunk:
            raise EOFError("unexpected EOF from CDP websocket")
        buf.extend(chunk)
    out = bytes(buf[:n])
    del buf[:n]
    return out


def _send_ws_text(sock: socket.socket, payload_text: str) -> None:
    payload = payload_text.encode("utf-8")
    mask = os.urandom(4)
    length = len(payload)
    header = bytearray([0x81])
    if length < 126:
        header.append(0x80 | length)
    elif length <= 65535:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask)
    masked_payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked_payload)


def _cdp_eval_readonly(ws_url: str, expression: str, *, timeout_s: float = 1.0) -> dict[str, Any] | None:
    """Evaluate a read-only JS expression on a loopback CDP page target via RFC 6455 WebSocket."""
    try:
        parsed = urlparse(ws_url)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    port = parsed.port
    if parsed.scheme.lower() != "ws" or host not in _LOOPBACK_HOSTS or port is None:
        return None
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    if "\r" in path or "\n" in path:
        return None

    host_header = f"[{host}]" if ":" in host else host
    ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
    request = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host_header}:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {ws_key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    ).encode("ascii")

    deadline = time.monotonic() + max(timeout_s, 0.01)
    try:
        with socket.create_connection((host, port), timeout=max(timeout_s, 0.01)) as sock:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            sock.settimeout(remaining)
            sock.sendall(request)

            buf = bytearray()
            while b"\r\n\r\n" not in buf:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                sock.settimeout(remaining)
                chunk = sock.recv(4096)
                if not chunk:
                    return None
                buf.extend(chunk)
                if len(buf) > 16384:
                    return None
            header_end = buf.index(b"\r\n\r\n")
            header_bytes = bytes(buf[:header_end])
            del buf[: header_end + 4]
            status_line = header_bytes.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
            if " 101 " not in status_line:
                return None

            msg = json.dumps(
                {
                    "id": 1,
                    "method": "Runtime.evaluate",
                    "params": {"expression": expression, "returnByValue": True},
                }
            )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            sock.settimeout(remaining)
            _send_ws_text(sock, msg)

            fragments: list[bytes] = []
            fragment_bytes = 0
            for _ in range(32):
                hdr = _recv_exact(sock, buf, 2, deadline=deadline)
                fin = bool(hdr[0] & 0x80)
                opcode = hdr[0] & 0x0F
                masked = bool(hdr[1] & 0x80)
                length = hdr[1] & 0x7F
                if length == 126:
                    length = struct.unpack("!H", _recv_exact(sock, buf, 2, deadline=deadline))[0]
                elif length == 127:
                    length = struct.unpack("!Q", _recv_exact(sock, buf, 8, deadline=deadline))[0]
                if length > _MAX_WS_FRAME_BYTES:
                    return None
                mask_key = _recv_exact(sock, buf, 4, deadline=deadline) if masked else b""
                payload = _recv_exact(sock, buf, length, deadline=deadline)
                if masked:
                    payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))

                if opcode == 0x8:  # close
                    return None
                if opcode in {0x9, 0xA}:  # ping / pong
                    continue
                if opcode in {0x0, 0x1}:
                    fragment_bytes += len(payload)
                    if fragment_bytes > _MAX_WS_FRAME_BYTES:
                        return None
                    fragments.append(payload)
                    if fin:
                        raw = b"".join(fragments).decode("utf-8", errors="replace")
                        fragments.clear()
                        fragment_bytes = 0
                        try:
                            data = json.loads(raw)
                        except ValueError:
                            continue
                        if isinstance(data, dict) and data.get("id") == 1:
                            return data
    except (OSError, EOFError, ValueError):
        return None
    return None


def probe_target_focus_state(target: dict[str, Any], *, timeout_s: float = 1.0) -> tuple[bool | None, bool | None]:
    """Return ``(has_focus, visible)`` for a CDP page target without focusing or mutating it."""
    ws_url = str(target.get("webSocketDebuggerUrl") or "").strip()
    if not ws_url:
        return None, None
    resp = _cdp_eval_readonly(ws_url, _FOCUS_EVAL_EXPR, timeout_s=timeout_s)
    if not isinstance(resp, dict):
        return None, None
    result_outer = resp.get("result")
    if not isinstance(result_outer, dict):
        return None, None
    result_inner = result_outer.get("result")
    if not isinstance(result_inner, dict):
        return None, None
    val = result_inner.get("value")
    if not isinstance(val, dict):
        return None, None
    raw_focus = val.get("hasFocus")
    raw_vis = val.get("visibilityState")
    has_focus = raw_focus if isinstance(raw_focus, bool) else None
    visible = (raw_vis == "visible") if isinstance(raw_vis, str) else None
    return has_focus, visible


def discover_active_chat(
    cfg: Config,
    *,
    profile_name: str | None = None,
    timeout_s: float = 1.5,
    pid_alive: Callable[[int], bool] = is_pid_alive,
    targets_fetcher: Callable[[int, float], list[dict[str, Any]]] = probe_cdp_targets,
    focus_probe: Callable[[dict[str, Any]], tuple[bool | None, bool | None]] | None = None,
    queue_dir: Path | None = None,
) -> ActiveChatResult:
    """Inspect a profile's running Chrome/CDP tabs read-only to find the user's active Gemini chat."""
    resolved_name, _prof, pdir = resolve_profile_for_status(cfg, profile_name=profile_name)

    port = discover_cdp_port_readonly(pdir, pid_alive=pid_alive)
    if port is None:
        return ActiveChatResult(
            status="not_found",
            profile=resolved_name,
            reason=f"no running CDP browser found for profile '{resolved_name}'",
        )

    try:
        targets = targets_fetcher(port, timeout_s)
    except Exception as exc:
        return ActiveChatResult(
            status="not_found",
            profile=resolved_name,
            reason=f"CDP endpoint on port {port} is unreachable: {exc}",
        )

    worker_urls = collect_active_worker_chat_urls(
        resolved_name,
        pdir,
        pid_alive=pid_alive,
        queue_dir=queue_dir,
    )

    # Group non-worker page targets by canonical Gemini chat URL (preserving tab order).
    grouped_targets: dict[str, list[dict[str, Any]]] = {}
    excluded_seen: list[str] = []
    for target in targets:
        if not isinstance(target, dict):
            continue
        if target.get("type") != "page":
            continue
        canon_url = canonical_chat_url(str(target.get("url") or ""))
        if canon_url is None:
            continue
        if canon_url in worker_urls:
            if canon_url not in excluded_seen:
                excluded_seen.append(canon_url)
            continue
        grouped_targets.setdefault(canon_url, []).append(target)

    if not grouped_targets:
        if excluded_seen:
            reason = "all open Gemini chat tabs are claimed by active gemdelegate workers"
        else:
            reason = "no matching Gemini chat tabs (https://gemini.google.com/app/<id>) found"
        return ActiveChatResult(
            status="not_found",
            profile=resolved_name,
            reason=reason,
            candidates=(),
            excluded_worker_urls=tuple(excluded_seen),
        )

    def _title_for(group: list[dict[str, Any]]) -> str:
        for t in group:
            title = str(t.get("title") or "").strip()
            if title:
                return title
        return ""

    if len(grouped_targets) == 1:
        only_url, group = next(iter(grouped_targets.items()))
        cand = ActiveChatCandidate(
            url=only_url,
            uri=chat_uri_for_url(only_url),
            title=_title_for(group),
        )
        return ActiveChatResult(
            status="resolved",
            profile=resolved_name,
            url=cand.url,
            uri=cand.uri,
            title=cand.title,
            candidates=(cand,),
            excluded_worker_urls=tuple(excluded_seen),
        )

    # Multiple non-worker tabs exist: probe focus/visibility state read-only.
    probe_fn = (
        focus_probe
        if focus_probe is not None
        else (lambda target: probe_target_focus_state(target, timeout_s=timeout_s))
    )
    candidates: list[ActiveChatCandidate] = []
    for url, group in grouped_targets.items():
        focused_any: bool | None = None
        visible_any: bool | None = None
        for target in group:
            f_state, v_state = probe_fn(target)
            if f_state is True:
                focused_any = True
            elif f_state is False and focused_any is None:
                focused_any = False
            if v_state is True:
                visible_any = True
            elif v_state is False and visible_any is None:
                visible_any = False
        candidates.append(
            ActiveChatCandidate(
                url=url,
                uri=chat_uri_for_url(url),
                title=_title_for(group),
                focused=focused_any,
                visible=visible_any,
            )
        )

    focused_matches = [c for c in candidates if c.focused is True]
    if len(focused_matches) == 1:
        chosen = focused_matches[0]
        return ActiveChatResult(
            status="resolved",
            profile=resolved_name,
            url=chosen.url,
            uri=chosen.uri,
            title=chosen.title,
            candidates=tuple(candidates),
            excluded_worker_urls=tuple(excluded_seen),
        )

    visible_matches = [c for c in candidates if c.visible is True]
    if len(visible_matches) == 1:
        chosen = visible_matches[0]
        return ActiveChatResult(
            status="resolved",
            profile=resolved_name,
            url=chosen.url,
            uri=chosen.uri,
            title=chosen.title,
            candidates=tuple(candidates),
            excluded_worker_urls=tuple(excluded_seen),
        )

    return ActiveChatResult(
        status="ambiguous",
        profile=resolved_name,
        reason="multiple matching Gemini chat tabs are open and none is uniquely focused",
        candidates=tuple(candidates),
        excluded_worker_urls=tuple(excluded_seen),
    )
