"""locking.py: per-profile concurrency slot locks and CDP browser metadata."""

from __future__ import annotations

import contextlib
import os
import stat
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import pydantic
from filelock import FileLock, Timeout

from .errors import GemdelegateError
from .proxy import redact_proxy_url


class BrowserMetadata(pydantic.BaseModel):
    pid: int
    ws_url: str
    proxy_url: str
    timezone: str
    headed: bool = True
    launch_flags_hash: str = ""
    last_used_at: float | None = None


class SlotClaim(pydantic.BaseModel):
    """Metadata recording which worker PID and chat URL currently hold a concurrency slot."""

    pid: int
    slot_index: int
    task_id: str = ""
    chat_url: str = ""
    updated_at: float


def _slot_claim_path(profile_dir: Path, slot_index: int) -> Path:
    return profile_dir / f".slot-{slot_index}.json"


class SlotLease:
    """Held concurrency slot for a profile."""

    def __init__(self, profile_dir: Path, slot_index: int, lock: FileLock) -> None:
        self.profile_dir = profile_dir
        self.slot_index = slot_index
        self._lock = lock
        self._released = False

    def set_claim(self, *, chat_url: str = "", task_id: str = "", pid: int | None = None) -> None:
        """Atomically record the active worker PID / chat URL for this slot."""
        if self._released:
            return
        claim = SlotClaim(
            pid=os.getpid() if pid is None else pid,
            slot_index=self.slot_index,
            task_id=task_id,
            chat_url=chat_url,
            updated_at=time.time(),
        )
        path = _slot_claim_path(self.profile_dir, self.slot_index)
        content = claim.model_dump_json()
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

    def release(self) -> None:
        if not self._released:
            self._released = True
            with contextlib.suppress(OSError):
                _slot_claim_path(self.profile_dir, self.slot_index).unlink()
            with contextlib.suppress(Exception):
                self._lock.release()

    def __enter__(self) -> SlotLease:
        return self

    def __exit__(self, *_: object) -> None:
        self.release()


def ensure_profile_dir(profile_dir: Path) -> None:
    profile_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(profile_dir, 0o700)
    mode = stat.S_IMODE(profile_dir.stat().st_mode)
    if mode != 0o700:
        raise GemdelegateError(
            "CONFIG_ERROR",
            f"profile dir {profile_dir} has mode {oct(mode)}, expected 0o700",
            f"chmod 700 {profile_dir}",
        )


def _slot_lock_path(profile_dir: Path, slot_index: int) -> Path:
    return profile_dir / f".slot-{slot_index}.lock"


def try_acquire_slot(profile_dir: Path, max_concurrency: int) -> SlotLease | None:
    ensure_profile_dir(profile_dir)
    for idx in range(max_concurrency):
        lock = FileLock(str(_slot_lock_path(profile_dir, idx)), timeout=0)
        try:
            lock.acquire()
            return SlotLease(profile_dir, idx, lock)
        except Timeout:
            continue
    return None


def acquire_slot(profile_dir: Path, max_concurrency: int, wait_s: float) -> SlotLease:
    deadline = time.monotonic() + max(wait_s, 0.0)
    while True:
        lease = try_acquire_slot(profile_dir, max_concurrency)
        if lease is not None:
            return lease
        if time.monotonic() >= deadline:
            raise GemdelegateError(
                "PROFILE_BUSY",
                f"all {max_concurrency} concurrency slots for {profile_dir.name} are busy",
                "wait for active requests to finish or add another profile",
            )
        time.sleep(0.02)


@contextlib.contextmanager
def acquire_all_slots(profile_dir: Path, max_concurrency: int, wait_s: float) -> Iterator[None]:
    ensure_profile_dir(profile_dir)
    acquired: list[FileLock] = []
    deadline = time.monotonic() + max(wait_s, 0.0)
    try:
        for idx in range(max_concurrency):
            remaining = max(0.0, deadline - time.monotonic())
            lock = FileLock(str(_slot_lock_path(profile_dir, idx)), timeout=remaining)
            try:
                lock.acquire()
            except Timeout as exc:
                raise GemdelegateError(
                    "PROFILE_BUSY",
                    f"profile {profile_dir.name} has active requests; cannot acquire exclusive login lock",
                    "wait for active requests to finish before running login",
                ) from exc
            acquired.append(lock)
        yield
    finally:
        for lock in reversed(acquired):
            with contextlib.suppress(Exception):
                lock.release()


def active_slot_count(profile_dir: Path, max_concurrency: int) -> int:
    if not profile_dir.exists():
        return 0
    busy = 0
    for idx in range(max_concurrency):
        lock = FileLock(str(_slot_lock_path(profile_dir, idx)), timeout=0)
        try:
            lock.acquire()
        except Timeout:
            busy += 1
        else:
            lock.release()
    return busy


@contextlib.contextmanager
def browser_lock(profile_dir: Path, wait_s: float = 30.0) -> Iterator[FileLock]:
    ensure_profile_dir(profile_dir)
    lock = FileLock(str(profile_dir / ".browser.lock"), timeout=wait_s)
    try:
        lock.acquire()
    except Timeout as exc:
        raise GemdelegateError(
            "PROFILE_BUSY",
            f"timed out waiting for browser lock on {profile_dir.name}",
            "retry shortly",
        ) from exc
    try:
        yield lock
    finally:
        with contextlib.suppress(Exception):
            lock.release()


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _browser_meta_path(profile_dir: Path) -> Path:
    return profile_dir / ".browser.json"


def read_browser_metadata(profile_dir: Path) -> BrowserMetadata | None:
    path = _browser_meta_path(profile_dir)
    if not path.exists():
        return None
    try:
        meta = BrowserMetadata.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        clear_browser_metadata(profile_dir)
        return None
    if not is_pid_alive(meta.pid):
        clear_browser_metadata(profile_dir)
        return None
    return meta


def write_browser_metadata(profile_dir: Path, meta: BrowserMetadata) -> None:
    path = _browser_meta_path(profile_dir)
    sanitized = meta.model_copy(update={"proxy_url": redact_proxy_url(meta.proxy_url)})
    content = sanitized.model_dump_json()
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


def clear_browser_metadata(profile_dir: Path) -> None:
    with contextlib.suppress(OSError):
        _browser_meta_path(profile_dir).unlink()


def touch_browser_last_used(profile_dir: Path, *, now: float | None = None) -> None:
    """Update last_used_at in .browser.json when a running managed browser becomes idle."""
    meta = read_browser_metadata(profile_dir)
    if meta is None:
        return
    ts = time.time() if now is None else now
    with contextlib.suppress(OSError):
        write_browser_metadata(profile_dir, meta.model_copy(update={"last_used_at": ts}))
