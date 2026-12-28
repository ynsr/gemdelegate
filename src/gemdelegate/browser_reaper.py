"""browser_reaper.py: idle browser reaper, CPU watchdog, runner leases, and orphan cleanup."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal

import pydantic
from filelock import FileLock, Timeout

from .browser_cdp import (
    probe_cdp_endpoint,
    shutdown_idle_browser,
    singleton_lock_pid,
    stop_browser_process,
)
from .config import Config, data_dir, resolve_profile_dir
from .locking import (
    active_slot_count,
    clear_browser_metadata,
    ensure_profile_dir,
    is_pid_alive,
    read_browser_metadata,
)

ReapAction = Literal["stopped", "skipped_active", "not_running", "kept_warm"]
ReaperOutcome = Literal[
    "already_running",
    "browser_exited",
    "idle_stopped",
    "cpu_watchdog_stopped",
    "max_ticks",
]


@dataclasses.dataclass(frozen=True)
class ProcEntry:
    pid: int
    ppid: int
    ticks: int
    cmdline: tuple[str, ...]


class RunnerLease(pydantic.BaseModel):
    pid: int
    task_id: str = ""
    chat_url: str = ""
    started_at: float
    updated_at: float


@dataclasses.dataclass(frozen=True)
class ReapResult:
    profile: str
    pid: int | None
    action: ReapAction
    reason: str
    idle_age_s: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "pid": self.pid,
            "action": self.action,
            "reason": self.reason,
            "idle_age_s": round(self.idle_age_s, 1) if self.idle_age_s is not None else None,
        }


def _clk_tck() -> int:
    try:
        return int(os.sysconf("SC_CLK_TCK"))
    except (AttributeError, ValueError, OSError):
        return 100


def _runner_lease_path(profile_dir: Path) -> Path:
    return profile_dir / ".runner-lease.json"


def _reaper_lock_path(profile_dir: Path) -> Path:
    return profile_dir / ".reaper.lock"


def write_runner_lease(
    profile_dir: Path,
    *,
    pid: int | None = None,
    task_id: str = "",
    chat_url: str = "",
    now: float | None = None,
) -> RunnerLease:
    ensure_profile_dir(profile_dir)
    ts = time.time() if now is None else now
    lease = RunnerLease(
        pid=os.getpid() if pid is None else pid,
        task_id=task_id,
        chat_url=chat_url,
        started_at=ts,
        updated_at=ts,
    )
    path = _runner_lease_path(profile_dir)
    content = lease.model_dump_json()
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
    return lease


def read_runner_lease(profile_dir: Path) -> RunnerLease | None:
    path = _runner_lease_path(profile_dir)
    if not path.exists():
        return None
    try:
        return RunnerLease.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        clear_runner_lease(profile_dir)
        return None


def clear_runner_lease(profile_dir: Path, *, pid: int | None = None) -> None:
    if pid is not None:
        lease = read_runner_lease(profile_dir)
        if lease is None or lease.pid != pid:
            return
    with contextlib.suppress(OSError):
        _runner_lease_path(profile_dir).unlink()


def has_live_runner_lease(
    profile_dir: Path,
    *,
    pid_alive: Callable[[int], bool] = is_pid_alive,
) -> bool:
    lease = read_runner_lease(profile_dir)
    if lease is None:
        return False
    return bool(pid_alive(lease.pid))


def is_browser_lock_held(profile_dir: Path) -> bool:
    if not profile_dir.exists():
        return False
    lock = FileLock(str(profile_dir / ".browser.lock"), timeout=0)
    try:
        lock.acquire()
    except Timeout:
        return True
    else:
        with contextlib.suppress(Exception):
            lock.release()
        return False


def is_reaper_running(profile_dir: Path) -> bool:
    if not profile_dir.exists():
        return False
    lock = FileLock(str(_reaper_lock_path(profile_dir)), timeout=0)
    try:
        lock.acquire()
    except Timeout:
        return True
    else:
        with contextlib.suppress(Exception):
            lock.release()
        return False


def read_proc_table(proc_root: Path = Path("/proc")) -> dict[int, ProcEntry]:
    """Read Linux /proc/<pid>/{stat,cmdline} into a map of pid -> ProcEntry."""
    if not proc_root.is_dir():
        return {}
    table: dict[int, ProcEntry] = {}
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return {}
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            stat_text = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            rparen = stat_text.rfind(")")
            if rparen < 0:
                continue
            fields = stat_text[rparen + 2 :].split()
            if len(fields) < 13:
                continue
            ppid = int(fields[1])
            ticks = int(fields[11]) + int(fields[12])
            raw_cmd = (entry / "cmdline").read_bytes()
            cmdline = tuple(a for a in raw_cmd.decode("utf-8", errors="replace").split("\x00") if a)
        except (OSError, ValueError):
            continue
        table[pid] = ProcEntry(pid=pid, ppid=ppid, ticks=ticks, cmdline=cmdline)
    return table


def process_tree_ticks(root_pid: int, table: Mapping[int, ProcEntry]) -> tuple[int, list[int]]:
    """Sum utime+stime ticks for root_pid and all its descendants in table."""
    if root_pid not in table:
        return 0, []
    children: dict[int, list[int]] = {}
    for pid, entry in table.items():
        children.setdefault(entry.ppid, []).append(pid)
    total = 0
    pids: list[int] = []
    stack = [root_pid]
    seen: set[int] = set()
    while stack:
        cur = stack.pop()
        if cur in seen or cur not in table:
            continue
        seen.add(cur)
        pids.append(cur)
        total += table[cur].ticks
        stack.extend(children.get(cur, ()))
    return total, pids


def sample_process_tree_cpu_pct(
    root_pid: int,
    *,
    window_s: float = 0.25,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    proc_reader: Callable[[], Mapping[int, ProcEntry]] = read_proc_table,
    clk_tck: int | None = None,
) -> float | None:
    """Sample total CPU% of root_pid and its descendants over window_s (100.0 = 1 full core)."""
    if root_pid <= 0:
        return None
    hz = _clk_tck() if clk_tck is None else max(1, clk_tck)
    t0 = clock()
    snap0 = proc_reader()
    if root_pid not in snap0:
        return None
    ticks0, _ = process_tree_ticks(root_pid, snap0)
    if window_s > 0:
        sleep(window_s)
    t1 = clock()
    snap1 = proc_reader()
    if root_pid not in snap1:
        return None
    ticks1, _ = process_tree_ticks(root_pid, snap1)
    dt = t1 - t0
    if dt <= 0:
        return 0.0
    delta_ticks = max(0, ticks1 - ticks0)
    return round(((delta_ticks / hz) / dt) * 100.0, 1)


def _cmdline_matches_profile_dir(cmdline: tuple[str, ...], profile_dir: Path) -> bool:
    targets = {str(profile_dir).rstrip("/")}
    with contextlib.suppress(OSError):
        targets.add(str(profile_dir.resolve()).rstrip("/"))
    for arg in cmdline:
        if arg.startswith("--user-data-dir="):
            val = arg.split("=", 1)[1].rstrip("/")
            if val in targets:
                return True
    return False


def find_profile_browser_pids(
    profile_dir: Path,
    *,
    proc_table: Mapping[int, ProcEntry] | None = None,
) -> list[int]:
    """Return root browser PIDs running with --user-data-dir=<profile_dir> (excluding child processes)."""
    table = read_proc_table() if proc_table is None else proc_table
    found: list[int] = []
    for pid, entry in table.items():
        if not entry.cmdline:
            continue
        if any(a.startswith("--type=") for a in entry.cmdline):
            continue
        if _cmdline_matches_profile_dir(entry.cmdline, profile_dir):
            found.append(pid)
    return sorted(found)


def _append_reaper_log(profile_dir: Path, message: str, *, now: float | None = None) -> None:
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if now is None else now))
    log_path = profile_dir / "reaper.log"
    with contextlib.suppress(OSError), log_path.open("a", encoding="utf-8") as fh:
        fh.write(f"{ts} {message}\n")


def _cleanup_profile_browser_files(profile_dir: Path) -> None:
    clear_browser_metadata(profile_dir)
    clear_runner_lease(profile_dir)
    with contextlib.suppress(OSError):
        (profile_dir / "DevToolsActivePort").unlink()


def reap_profile_browser(
    profile_name: str,
    profile_dir: Path,
    *,
    max_concurrency: int = 1,
    idle_stop_s: int = 300,
    force_idle: bool = False,
    now_fn: Callable[[], float] = time.time,
    proc_table: Mapping[int, ProcEntry] | None = None,
    pid_alive: Callable[[int], bool] = is_pid_alive,
    cdp_probe: Callable[[str], tuple[bool, str]] = probe_cdp_endpoint,
    stop_fn: Callable[[int], None] = stop_browser_process,
    emit_stderr: bool = True,
) -> ReapResult:
    """Safely detect and stop an orphaned, dead-CDP, or idle-expired browser for one profile."""
    if active_slot_count(profile_dir, max_concurrency) > 0:
        return ReapResult(profile=profile_name, pid=None, action="skipped_active", reason="active_slots")
    if is_browser_lock_held(profile_dir):
        return ReapResult(profile=profile_name, pid=None, action="skipped_active", reason="browser_lock_held")
    lease = read_runner_lease(profile_dir)
    lease_dead = False
    if lease is not None:
        if pid_alive(lease.pid):
            return ReapResult(
                profile=profile_name,
                pid=None,
                action="skipped_active",
                reason=f"live_runner_lease(pid={lease.pid})",
            )
        lease_dead = True

    meta = read_browser_metadata(profile_dir)
    table = read_proc_table() if proc_table is None else proc_table
    proc_pids = find_profile_browser_pids(profile_dir, proc_table=table)
    singleton_pid = singleton_lock_pid(profile_dir) if proc_table is None else None

    target_pids: list[int] = []
    if meta is not None and pid_alive(meta.pid):
        target_pids.append(meta.pid)
    for pid in (*proc_pids, *([singleton_pid] if singleton_pid is not None else [])):
        if pid is not None and pid not in target_pids and pid_alive(pid):
            target_pids.append(pid)

    if not target_pids:
        if lease_dead:
            clear_runner_lease(profile_dir)
        return ReapResult(profile=profile_name, pid=None, action="not_running", reason="not_running")

    primary_pid = target_pids[0]
    now = now_fn()
    idle_age_s: float | None = None
    if meta is not None and meta.last_used_at is not None:
        idle_age_s = max(0.0, now - meta.last_used_at)

    reason = ""
    if meta is None:
        reason = "orphaned_no_metadata"
    elif lease_dead:
        reason = f"orphaned_dead_runner(pid={lease.pid})" if lease is not None else "orphaned_dead_runner"
    else:
        cdp_alive, _ = cdp_probe(meta.ws_url)
        if not cdp_alive:
            reason = "cdp_unresponsive"
        elif force_idle:
            reason = "idle_reap_requested"
        elif idle_stop_s > 0 and idle_age_s is not None and idle_age_s >= idle_stop_s:
            reason = f"idle_timeout({int(idle_age_s)}s>={idle_stop_s}s)"

    if not reason:
        return ReapResult(
            profile=profile_name,
            pid=primary_pid,
            action="kept_warm",
            reason="within_idle_window",
            idle_age_s=idle_age_s,
        )

    lock: FileLock | None = None
    if profile_dir.exists():
        lock = FileLock(str(profile_dir / ".browser.lock"), timeout=0)
        try:
            lock.acquire()
        except Timeout:
            return ReapResult(
                profile=profile_name,
                pid=None,
                action="skipped_active",
                reason="browser_lock_held",
            )
    try:
        if active_slot_count(profile_dir, max_concurrency) > 0:
            return ReapResult(profile=profile_name, pid=None, action="skipped_active", reason="active_slots")
        if has_live_runner_lease(profile_dir, pid_alive=pid_alive):
            live_lease = read_runner_lease(profile_dir)
            live_pid = live_lease.pid if live_lease is not None else "?"
            return ReapResult(
                profile=profile_name,
                pid=None,
                action="skipped_active",
                reason=f"live_runner_lease(pid={live_pid})",
            )
        for pid in target_pids:
            stop_fn(pid)
        _cleanup_profile_browser_files(profile_dir)
    finally:
        if lock is not None:
            with contextlib.suppress(Exception):
                lock.release()
    _append_reaper_log(profile_dir, f"reaped profile={profile_name} pids={target_pids} reason={reason}", now=now)
    if emit_stderr:
        print(
            f"notice: reaped browser for {profile_name!r} (pid={primary_pid}, reason={reason})",
            file=sys.stderr,
        )
    return ReapResult(
        profile=profile_name,
        pid=primary_pid,
        action="stopped",
        reason=reason,
        idle_age_s=idle_age_s,
    )


def _norm_dir(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


def reap_all_profiles(
    cfg: Config,
    *,
    profile_name: str | None = None,
    force_idle: bool = False,
    now_fn: Callable[[], float] = time.time,
    proc_table: Mapping[int, ProcEntry] | None = None,
    pid_alive: Callable[[int], bool] = is_pid_alive,
    cdp_probe: Callable[[str], tuple[bool, str]] = probe_cdp_endpoint,
    stop_fn: Callable[[int], None] = stop_browser_process,
    emit_stderr: bool = True,
) -> list[ReapResult]:
    """Reap orphaned or idle-expired browsers across configured profiles (and untracked profile dirs)."""
    table = read_proc_table() if proc_table is None else proc_table
    results: list[ReapResult] = []
    seen_dirs: set[Path] = set()

    if profile_name is not None:
        targets = [(profile_name, cfg.profiles[profile_name])]
    else:
        targets = list(cfg.profiles.items())

    for name, prof in targets:
        pdir = resolve_profile_dir(name, prof)
        seen_dirs.add(_norm_dir(pdir))
        results.append(
            reap_profile_browser(
                name,
                pdir,
                max_concurrency=prof.max_concurrency,
                idle_stop_s=cfg.browser.idle_stop_s,
                force_idle=force_idle,
                now_fn=now_fn,
                proc_table=table,
                pid_alive=pid_alive,
                cdp_probe=cdp_probe,
                stop_fn=stop_fn,
                emit_stderr=emit_stderr,
            )
        )

    if profile_name is None:
        profiles_root = data_dir() / "profiles"
        if profiles_root.is_dir():
            for child in sorted(profiles_root.iterdir()):
                if not child.is_dir() or _norm_dir(child) in seen_dirs:
                    continue
                if find_profile_browser_pids(child, proc_table=table):
                    results.append(
                        reap_profile_browser(
                            child.name,
                            child,
                            max_concurrency=1,
                            idle_stop_s=cfg.browser.idle_stop_s,
                            force_idle=force_idle,
                            now_fn=now_fn,
                            proc_table=table,
                            pid_alive=pid_alive,
                            cdp_probe=cdp_probe,
                            stop_fn=stop_fn,
                            emit_stderr=emit_stderr,
                        )
                    )
    return results


def run_idle_reaper_loop(
    profile_dir: Path,
    *,
    max_concurrency: int = 1,
    idle_stop_s: int = 300,
    watchdog_pct: float = 80.0,
    watchdog_s: int = 90,
    poll_interval_s: float = 5.0,
    clock: Callable[[], float] = time.monotonic,
    now_fn: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    proc_reader: Callable[[], Mapping[int, ProcEntry]] = read_proc_table,
    pid_alive: Callable[[int], bool] = is_pid_alive,
    shutdown_fn: Callable[[Path, int], Any] = shutdown_idle_browser,
    clk_tck: int | None = None,
    max_ticks: int | None = None,
) -> ReaperOutcome:
    """Monitor a single profile's long-lived browser and stop it on idle timeout or idle CPU spin."""
    ensure_profile_dir(profile_dir)
    lock = FileLock(str(_reaper_lock_path(profile_dir)), timeout=0)
    try:
        lock.acquire()
    except Timeout:
        return "already_running"

    hz = _clk_tck() if clk_tck is None else max(1, clk_tck)
    idle_since: float | None = None
    high_cpu_since: float | None = None
    prev_pid: int | None = None
    prev_ticks: int | None = None
    prev_mono: float | None = None
    ticks = 0

    try:
        while max_ticks is None or ticks < max_ticks:
            ticks += 1
            meta = read_browser_metadata(profile_dir)
            if meta is None or not pid_alive(meta.pid):
                return "browser_exited"

            busy = (
                active_slot_count(profile_dir, max_concurrency) > 0
                or is_browser_lock_held(profile_dir)
                or has_live_runner_lease(profile_dir, pid_alive=pid_alive)
            )
            now_mono = clock()
            now_wall = now_fn()

            if busy:
                idle_since = None
                high_cpu_since = None
                prev_pid = None
                prev_ticks = None
                prev_mono = None
                sleep(poll_interval_s)
                continue

            if idle_since is None:
                idle_since = meta.last_used_at if meta.last_used_at is not None else now_wall
            elif meta.last_used_at is not None and meta.last_used_at > idle_since:
                idle_since = meta.last_used_at

            if idle_stop_s > 0 and (now_wall - idle_since) >= idle_stop_s:
                if (
                    active_slot_count(profile_dir, max_concurrency) == 0
                    and not is_browser_lock_held(profile_dir)
                    and not has_live_runner_lease(profile_dir, pid_alive=pid_alive)
                ):
                    stopped = shutdown_fn(profile_dir, max_concurrency)
                    if stopped is False:
                        idle_since = None
                        high_cpu_since = None
                        sleep(poll_interval_s)
                        continue
                    _append_reaper_log(
                        profile_dir,
                        f"idle_stop pid={meta.pid} idle_s={int(now_wall - idle_since)} threshold_s={idle_stop_s}",
                        now=now_wall,
                    )
                    return "idle_stopped"

            if watchdog_pct > 0 and watchdog_s > 0:
                table = proc_reader()
                if meta.pid in table:
                    cur_ticks, _ = process_tree_ticks(meta.pid, table)
                    if prev_pid == meta.pid and prev_ticks is not None and prev_mono is not None:
                        dt = now_mono - prev_mono
                        if dt > 0:
                            cpu_pct = ((max(0, cur_ticks - prev_ticks) / hz) / dt) * 100.0
                            if cpu_pct >= watchdog_pct:
                                if high_cpu_since is None:
                                    high_cpu_since = now_mono
                                elif (now_mono - high_cpu_since) >= watchdog_s:
                                    if (
                                        active_slot_count(profile_dir, max_concurrency) == 0
                                        and not is_browser_lock_held(profile_dir)
                                        and not has_live_runner_lease(profile_dir, pid_alive=pid_alive)
                                    ):
                                        stopped = shutdown_fn(profile_dir, max_concurrency)
                                        if stopped is False:
                                            idle_since = None
                                            high_cpu_since = None
                                            sleep(poll_interval_s)
                                            continue
                                        sustained = int(now_mono - high_cpu_since)
                                        _append_reaper_log(
                                            profile_dir,
                                            f"cpu_watchdog pid={meta.pid} cpu_pct={cpu_pct:.1f} "
                                            f"threshold_pct={watchdog_pct:.1f} sustained_s={sustained}",
                                            now=now_wall,
                                        )
                                        return "cpu_watchdog_stopped"
                            else:
                                high_cpu_since = None
                    prev_pid = meta.pid
                    prev_ticks = cur_ticks
                    prev_mono = now_mono

            sleep(poll_interval_s)
        return "max_ticks"
    finally:
        with contextlib.suppress(Exception):
            lock.release()


def spawn_idle_reaper(
    profile_dir: Path,
    *,
    max_concurrency: int = 1,
    idle_stop_s: int = 300,
    watchdog_pct: float = 80.0,
    watchdog_s: int = 90,
) -> bool:
    """Spawn a detached per-profile idle reaper subprocess if not already running."""
    if os.environ.get("GEMDELEGATE_DISABLE_REAPER", "").strip() == "1":
        return False
    if idle_stop_s <= 0 and (watchdog_pct <= 0 or watchdog_s <= 0):
        return False
    if read_browser_metadata(profile_dir) is None:
        return False
    if is_reaper_running(profile_dir):
        return False
    cmd = [
        sys.executable,
        "-m",
        "gemdelegate.browser_reaper",
        "--profile-dir",
        str(profile_dir),
        "--max-concurrency",
        str(max(1, max_concurrency)),
        "--idle-stop-s",
        str(max(0, idle_stop_s)),
        "--watchdog-pct",
        str(max(0.0, watchdog_pct)),
        "--watchdog-s",
        str(max(0, watchdog_s)),
    ]
    with contextlib.suppress(OSError):
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    return False


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="gemdelegate detached browser idle reaper")
    parser.add_argument("--profile-dir", required=True)
    parser.add_argument("--max-concurrency", type=int, default=1)
    parser.add_argument("--idle-stop-s", type=int, default=300)
    parser.add_argument("--watchdog-pct", type=float, default=80.0)
    parser.add_argument("--watchdog-s", type=int, default=90)
    parser.add_argument("--poll-interval-s", type=float, default=5.0)
    ns = parser.parse_args(argv)
    run_idle_reaper_loop(
        Path(ns.profile_dir),
        max_concurrency=max(1, ns.max_concurrency),
        idle_stop_s=max(0, ns.idle_stop_s),
        watchdog_pct=max(0.0, ns.watchdog_pct),
        watchdog_s=max(0, ns.watchdog_s),
        poll_interval_s=max(0.5, ns.poll_interval_s),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
