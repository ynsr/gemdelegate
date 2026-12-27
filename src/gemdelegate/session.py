"""session.py: Atomic per-(profile, repo) saved Gemini chat sessions for --continue."""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlparse

from .config import config_dir
from .errors import GemdelegateError

_CHAT_PATH_RE = re.compile(r"^/(?:u/\d+/)?app/([A-Za-z0-9_-]+)/?$")
_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9_-]+")


@dataclasses.dataclass
class ChatSession:
    chat_url: str
    mentioned_app: str = ""
    task_mode: bool = False
    ui_mode: str = "task"
    model: str | None = None
    updated_at: str = ""


def _utc_iso() -> str:
    return (
        datetime.datetime.now(datetime.UTC)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def canonical_chat_url(url: str) -> str | None:
    """Return canonical ``https://gemini.google.com/app/<id>`` for a continuable chat URL, else None."""
    if not isinstance(url, str):
        return None
    stripped = url.strip()
    if not stripped:
        return None
    parsed = urlparse(stripped)
    if parsed.scheme.lower() != "https" or parsed.netloc.lower() != "gemini.google.com":
        return None
    match = _CHAT_PATH_RE.fullmatch(parsed.path)
    if not match:
        return None
    return f"https://gemini.google.com/app/{match.group(1)}"


def is_continuable_chat_url(url: str) -> bool:
    """Return True if *url* points to a specific Gemini conversation (not bare /app)."""
    return canonical_chat_url(url) is not None


def _normalize_repo_key(repo_path: str | None) -> str:
    if not repo_path:
        return ""
    return str(Path(repo_path).expanduser().resolve())


def session_path_for(profile: str, repo_path: str | None) -> Path:
    """Deterministic safe session file path under config_dir() / 'sessions'."""
    norm_repo = _normalize_repo_key(repo_path)
    digest = hashlib.sha256(f"{profile}\0{norm_repo}".encode()).hexdigest()[:16]
    slug = _SAFE_SLUG_RE.sub("_", profile).strip("_") or "default"
    return config_dir() / "sessions" / f"{slug}-{digest}.json"


def _reject_symlinks(path: Path, stop_at: Path) -> None:
    """Fail closed if *path* or any parent up to *stop_at* is a symlink."""
    cur = path
    while True:
        if cur.is_symlink():
            raise GemdelegateError(
                "INVALID_INPUT",
                f"refusing symlinked session path: {cur}",
                "remove the symlink and use a regular directory/file under config_dir",
            )
        if cur == stop_at or cur.parent == cur:
            break
        cur = cur.parent


def load_session(profile: str, repo_path: str | None) -> ChatSession | None:
    """Load a saved ChatSession for (profile, repo_path), or None if absent.

    Refuses symlinks and raises INVALID_INPUT with a hint on corrupt session JSON.
    """
    base_cfg = config_dir()
    path = session_path_for(profile, repo_path)
    _reject_symlinks(path, base_cfg)
    if not path.exists():
        return None
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GemdelegateError(
            "INVALID_INPUT",
            f"corrupt saved session at {path}: {exc}",
            f"remove {path} or run without --continue to start a fresh chat",
        ) from exc

    if not isinstance(data, dict):
        raise GemdelegateError(
            "INVALID_INPUT",
            f"corrupt saved session at {path}: expected JSON object",
            f"remove {path} or run without --continue to start a fresh chat",
        )

    chat_url = data.get("chat_url")
    if not isinstance(chat_url, str) or not is_continuable_chat_url(chat_url):
        raise GemdelegateError(
            "INVALID_INPUT",
            f"corrupt saved session at {path}: invalid chat_url {chat_url!r}",
            f"remove {path} or run without --continue to start a fresh chat",
        )

    mentioned_app = data.get("mentioned_app", "")
    task_mode = data.get("task_mode", False)
    ui_mode = data.get("ui_mode")
    if ui_mode is None:
        ui_mode = "task" if task_mode else "chat"
    model = data.get("model", None)
    updated_at = data.get("updated_at", "")
    if (
        not isinstance(mentioned_app, str)
        or not isinstance(task_mode, bool)
        or ui_mode not in ("task", "chat")
        or (model is not None and not isinstance(model, str))
        or not isinstance(updated_at, str)
    ):
        raise GemdelegateError(
            "INVALID_INPUT",
            f"corrupt saved session at {path}: invalid field types",
            f"remove {path} or run without --continue to start a fresh chat",
        )

    return ChatSession(
        chat_url=chat_url,
        mentioned_app=mentioned_app,
        task_mode=task_mode,
        ui_mode=ui_mode,
        model=model,
        updated_at=updated_at,
    )


def save_session(profile: str, repo_path: str | None, session: ChatSession) -> Path:
    """Atomically persist *session* with 0700 dir perms and 0600 file perms.

    Refuses symlinks on the target file and parent directories up to config_dir().
    """
    if not is_continuable_chat_url(session.chat_url):
        raise GemdelegateError(
            "INVALID_INPUT",
            f"cannot save non-continuable chat_url: {session.chat_url!r}",
            "use a specific Gemini conversation URL (https://gemini.google.com/app/<id>)",
        )
    base_cfg = config_dir()
    path = session_path_for(profile, repo_path)
    _reject_symlinks(path, base_cfg)

    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(path.parent, 0o700)
    _reject_symlinks(path, base_cfg)

    payload = {
        "chat_url": session.chat_url,
        "mentioned_app": session.mentioned_app,
        "task_mode": session.task_mode,
        "ui_mode": session.ui_mode,
        "model": session.model,
        "updated_at": session.updated_at or _utc_iso(),
    }
    encoded = json.dumps(payload, indent=2) + "\n"

    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(encoded)
        with contextlib.suppress(OSError):
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return path
