"""Offline unit tests for browser idle reaper, CPU watchdog, runner leases, and orphan cleanup."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from gemdelegate.browser_cdp import build_chromium_args
from gemdelegate.browser_reaper import (
    ProcEntry,
    clear_runner_lease,
    find_profile_browser_pids,
    read_proc_table,
    read_runner_lease,
    reap_all_profiles,
    reap_profile_browser,
    run_idle_reaper_loop,
    sample_process_tree_cpu_pct,
    write_runner_lease,
)
from gemdelegate.cli import app
from gemdelegate.config import BrowserConfig, Config, ProfileConfig, add_profile, resolve_profile_dir
from gemdelegate.doctor import _check_browser_idle
from gemdelegate.locking import (
    BrowserMetadata,
    browser_lock,
    ensure_profile_dir,
    touch_browser_last_used,
    try_acquire_slot,
    write_browser_metadata,
)

runner = CliRunner()


def _make_profile_dir(tmp_path: Path, name: str = "work") -> Path:
    pdir = tmp_path / "profiles" / name
    ensure_profile_dir(pdir)
    return pdir


def test_cdp_args_disable_extensions_while_login_keeps_them() -> None:
    cdp_args = build_chromium_args("socks5://localhost:20170", remote_debugging_port=0, headed=False)
    assert "--disable-extensions" in cdp_args
    assert "--disable-background-timer-throttling" in cdp_args

    login_args = build_chromium_args("socks5://localhost:20170", remote_debugging_port=None, headed=True)
    assert "--disable-extensions" not in login_args


def test_browser_config_idle_defaults_and_validation() -> None:
    cfg = BrowserConfig()
    assert cfg.idle_stop_s == 300
    assert cfg.idle_cpu_watchdog_pct == 80.0
    assert cfg.idle_cpu_watchdog_s == 90

    # Backward compat: loading a config without the new keys uses safe defaults.
    loaded = Config.model_validate({"browser": {"keep_alive": True}})
    assert loaded.browser.idle_stop_s == 300
    assert loaded.browser.idle_cpu_watchdog_pct == 80.0

    # 0 disables idle stop / watchdog.
    disabled = BrowserConfig(idle_stop_s=0, idle_cpu_watchdog_pct=0.0, idle_cpu_watchdog_s=0)
    assert disabled.idle_stop_s == 0

    with pytest.raises(ValueError):
        BrowserConfig(idle_stop_s=-1)
    with pytest.raises(ValueError):
        BrowserConfig(idle_cpu_watchdog_pct=-5.0)
    with pytest.raises(ValueError):
        BrowserConfig(idle_cpu_watchdog_s=-10)


def test_read_proc_table_and_find_profile_browser_pids(tmp_path: Path) -> None:
    pdir = _make_profile_dir(tmp_path, "bs-90")
    fake_proc = tmp_path / "proc"
    fake_proc.mkdir()

    # Main Chrome browser process (ppid=1, utime=100, stime=50)
    (fake_proc / "1001").mkdir()
    (fake_proc / "1001" / "stat").write_text(
        "1001 (chrome) S 1 1001 1001 0 -1 0 0 0 0 0 100 50 0 0 20 0 1 0 0 0 0\n",
        encoding="utf-8",
    )
    (fake_proc / "1001" / "cmdline").write_bytes(
        f"/opt/google/chrome/chrome\x00--headless=new\x00--user-data-dir={pdir}\x00".encode()
    )

    # Child renderer process (should NOT be returned as a root browser PID)
    (fake_proc / "1002").mkdir()
    (fake_proc / "1002" / "stat").write_text(
        "1002 (chrome (child)) S 1001 1001 1001 0 -1 0 0 0 0 0 200 100 0 0 20 0 1 0 0 0 0\n",
        encoding="utf-8",
    )
    (fake_proc / "1002" / "cmdline").write_bytes(
        f"/opt/google/chrome/chrome\x00--type=renderer\x00--user-data-dir={pdir}\x00".encode()
    )

    table = read_proc_table(fake_proc)
    assert set(table.keys()) == {1001, 1002}
    assert table[1001].ticks == 150
    assert table[1002].ppid == 1001
    assert table[1002].ticks == 300
    assert find_profile_browser_pids(pdir, proc_table=table) == [1001]


def test_sample_process_tree_cpu_pct_with_fake_clock() -> None:
    now = [100.0]
    snaps = [
        {
            1001: ProcEntry(1001, 1, 100, ("/usr/bin/chrome",)),
            1002: ProcEntry(1002, 1001, 50, ("/usr/bin/chrome", "--type=renderer")),
        },
        {
            1001: ProcEntry(1001, 1, 150, ("/usr/bin/chrome",)),  # +50 ticks
            1002: ProcEntry(1002, 1001, 125, ("/usr/bin/chrome", "--type=renderer")),  # +75 ticks
        },
    ]
    idx = [0]

    def _reader() -> dict[int, ProcEntry]:
        cur = snaps[min(idx[0], len(snaps) - 1)]
        idx[0] += 1
        return cur

    def _sleep(dt: float) -> None:
        now[0] += dt

    # 125 ticks / 100 Hz = 1.25 CPU-s over 1.0s wall = 125.0%
    pct = sample_process_tree_cpu_pct(
        1001,
        window_s=1.0,
        clock=lambda: now[0],
        sleep=_sleep,
        proc_reader=_reader,
        clk_tck=100,
    )
    assert pct == 125.0


def test_idle_reaper_fires_only_with_zero_slots_and_fake_clock(tmp_path: Path) -> None:
    pdir = _make_profile_dir(tmp_path)
    write_browser_metadata(
        pdir,
        BrowserMetadata(
            pid=os.getpid(),
            ws_url="ws://127.0.0.1:9222/devtools/browser/1",
            proxy_url="socks5://127.0.0.1:20170",
            timezone="America/New_York",
            headed=False,
            last_used_at=1000.0,
        ),
    )

    wall = [1000.0]
    mono = [0.0]
    stopped: list[tuple[Path, int]] = []

    def _sleep(dt: float) -> None:
        wall[0] += dt
        mono[0] += dt

    # While a slot is active, reaper must NOT stop even after advancing past idle_stop_s.
    slot = try_acquire_slot(pdir, 1)
    assert slot is not None
    try:
        outcome_busy = run_idle_reaper_loop(
            pdir,
            max_concurrency=1,
            idle_stop_s=30,
            watchdog_pct=0.0,
            poll_interval_s=15.0,
            clock=lambda: mono[0],
            now_fn=lambda: wall[0],
            sleep=_sleep,
            pid_alive=lambda pid: pid == os.getpid(),
            shutdown_fn=lambda d, mc: stopped.append((d, mc)),
            max_ticks=4,
        )
    finally:
        slot.release()
    assert outcome_busy == "max_ticks"
    assert stopped == []

    # After slot release, advancing past idle_stop_s triggers idle_stopped.
    touch_browser_last_used(pdir, now=wall[0])
    outcome_idle = run_idle_reaper_loop(
        pdir,
        max_concurrency=1,
        idle_stop_s=30,
        watchdog_pct=0.0,
        poll_interval_s=15.0,
        clock=lambda: mono[0],
        now_fn=lambda: wall[0],
        sleep=_sleep,
        pid_alive=lambda pid: pid == os.getpid(),
        shutdown_fn=lambda d, mc: stopped.append((d, mc)),
        max_ticks=10,
    )
    assert outcome_idle == "idle_stopped"
    assert stopped == [(pdir, 1)]
    assert (pdir / "reaper.log").exists()


def test_idle_reaper_cpu_watchdog_stops_sustained_spinner(tmp_path: Path) -> None:
    pdir = _make_profile_dir(tmp_path)
    write_browser_metadata(
        pdir,
        BrowserMetadata(
            pid=os.getpid(),
            ws_url="ws://127.0.0.1:9222/devtools/browser/1",
            proxy_url="socks5://127.0.0.1:20170",
            timezone="America/New_York",
            headed=False,
            last_used_at=1000.0,
        ),
    )

    wall = [1000.0]
    mono = [0.0]
    ticks = [0]
    stopped: list[Path] = []

    def _sleep(dt: float) -> None:
        wall[0] += dt
        mono[0] += dt
        # Simulate 120% CPU burn (120 ticks per second at Hz=100).
        ticks[0] += int(dt * 120)

    def _proc_reader() -> dict[int, ProcEntry]:
        return {os.getpid(): ProcEntry(os.getpid(), 1, ticks[0], ("/usr/bin/chrome",))}

    outcome = run_idle_reaper_loop(
        pdir,
        max_concurrency=1,
        idle_stop_s=0,  # disabled so only CPU watchdog can fire
        watchdog_pct=80.0,
        watchdog_s=30,
        poll_interval_s=10.0,
        clock=lambda: mono[0],
        now_fn=lambda: wall[0],
        sleep=_sleep,
        proc_reader=_proc_reader,
        pid_alive=lambda pid: pid == os.getpid(),
        shutdown_fn=lambda d, _mc: stopped.append(d),
        clk_tck=100,
        max_ticks=15,
    )
    assert outcome == "cpu_watchdog_stopped"
    assert stopped == [pdir]
    assert "cpu_watchdog" in (pdir / "reaper.log").read_text(encoding="utf-8")


def test_reap_detects_orphans_and_is_safe_and_idempotent(tmp_path: Path) -> None:
    pdir = _make_profile_dir(tmp_path, "bs-90")
    orphan_pid = 424242
    alive = {orphan_pid}
    stopped_pids: list[int] = []

    def _stop(pid: int) -> None:
        stopped_pids.append(pid)
        alive.discard(pid)

    table = {
        orphan_pid: ProcEntry(
            orphan_pid,
            1,
            500,
            ("/opt/google/chrome/chrome", "--headless=new", f"--user-data-dir={pdir}"),
        )
    }

    # 1. Active slot protects the browser from reaping.
    slot = try_acquire_slot(pdir, 1)
    assert slot is not None
    try:
        res_busy = reap_profile_browser(
            "bs-90",
            pdir,
            max_concurrency=1,
            proc_table=table,
            pid_alive=lambda p: p in alive,
            stop_fn=_stop,
            emit_stderr=False,
        )
    finally:
        slot.release()
    assert res_busy.action == "skipped_active"
    assert stopped_pids == []

    # 2. Browser lock held also protects the browser.
    with browser_lock(pdir):
        res_locked = reap_profile_browser(
            "bs-90",
            pdir,
            max_concurrency=1,
            proc_table=table,
            pid_alive=lambda p: p in alive,
            stop_fn=_stop,
            emit_stderr=False,
        )
    assert res_locked.action == "skipped_active"

    # 3. With 0 slots and no .browser.json, orphan is detected and stopped gracefully.
    res_reaped = reap_profile_browser(
        "bs-90",
        pdir,
        max_concurrency=1,
        proc_table=table,
        pid_alive=lambda p: p in alive,
        stop_fn=_stop,
        emit_stderr=False,
    )
    assert res_reaped.action == "stopped"
    assert res_reaped.pid == orphan_pid
    assert res_reaped.reason == "orphaned_no_metadata"
    assert stopped_pids == [orphan_pid]

    # 4. Second call is idempotent (not_running).
    res_again = reap_profile_browser(
        "bs-90",
        pdir,
        max_concurrency=1,
        proc_table=table,
        pid_alive=lambda p: p in alive,
        stop_fn=_stop,
        emit_stderr=False,
    )
    assert res_again.action == "not_running"
    assert stopped_pids == [orphan_pid]


def test_reap_detects_sigkilled_runner_lease_orphan(tmp_path: Path) -> None:
    pdir = _make_profile_dir(tmp_path, "bs-90")
    chrome_pid = 515151
    dead_runner_pid = 999998
    alive = {chrome_pid}
    stopped: list[int] = []

    write_browser_metadata(
        pdir,
        BrowserMetadata(
            pid=os.getpid(),  # written with live pid first, then overwritten in json below
            ws_url="ws://127.0.0.1:9222/devtools/browser/x",
            proxy_url="socks5://127.0.0.1:20170",
            timezone="America/New_York",
            headed=False,
            last_used_at=1000.0,
        ),
    )
    # Write a dead runner lease simulating SIGKILL of the runner process.
    write_runner_lease(pdir, pid=dead_runner_pid, task_id="task-1", now=1000.0)
    assert read_runner_lease(pdir) is not None

    res = reap_profile_browser(
        "bs-90",
        pdir,
        max_concurrency=1,
        proc_table={
            chrome_pid: ProcEntry(chrome_pid, 1, 10, ("/opt/google/chrome/chrome", f"--user-data-dir={pdir}"))
        },
        pid_alive=lambda p: p in alive or p == os.getpid(),
        cdp_probe=lambda _ws: (True, "Chrome/159"),
        stop_fn=lambda p: (stopped.append(p), alive.discard(p))[0],
        emit_stderr=False,
    )
    assert res.action == "stopped"
    assert "orphaned_dead_runner" in res.reason
    assert read_runner_lease(pdir) is None
    clear_runner_lease(pdir)


def test_cli_browser_reap_status_help_and_doctor_check(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))

    _, pdir = add_profile("work", "paid", set_default=True)
    write_browser_metadata(
        pdir,
        BrowserMetadata(
            pid=os.getpid(),
            ws_url="ws://127.0.0.1:9222/devtools/browser/abc",
            proxy_url="socks5://127.0.0.1:20170",
            timezone="America/New_York",
            headed=False,
            last_used_at=1.0,  # very old -> idle expired
        ),
    )

    from gemdelegate import cli_browser as cli_browser_mod
    from gemdelegate import doctor as doctor_mod

    # Doctor check warns on idle-expired browser.
    cfg = Config(profiles={"work": ProfileConfig(type="paid", user_data_dir=str(pdir))})
    monkeypatch.setattr(doctor_mod, "read_proc_table", lambda: {})
    chk = _check_browser_idle(cfg)
    assert chk["name"] == "browser_idle"
    assert chk["status"] == "warn"
    assert "gmd browser reap" in chk["hint"]

    # `gmd browser status --json` includes idle_age_s, cpu_pct, orphaned.
    monkeypatch.setattr(cli_browser_mod, "probe_cdp_endpoint", lambda _ws: (True, "Chrome/159"))
    monkeypatch.setattr(cli_browser_mod, "read_proc_table", lambda: {})
    res_st = runner.invoke(app, ["browser", "status", "--json"])
    assert res_st.exit_code == 0
    rows = json.loads(res_st.stdout)
    assert rows[0]["orphaned"] is False
    assert rows[0]["idle_age_s"] is not None
    assert rows[0]["idle_age_s"] > 0

    # `gmd browser reap --json` stops the idle-expired browser via mocked reap_all_profiles.
    stopped_pids: list[int] = []
    monkeypatch.setattr(
        cli_browser_mod,
        "reap_all_profiles",
        lambda c, profile_name=None, force_idle=False: reap_all_profiles(
            c,
            profile_name=profile_name,
            force_idle=force_idle,
            proc_table={},
            cdp_probe=lambda _ws: (True, "Chrome/159"),
            stop_fn=lambda pid: stopped_pids.append(pid),
            emit_stderr=False,
        ),
    )
    res_reap = runner.invoke(app, ["browser", "reap", "--json"])
    assert res_reap.exit_code == 0
    reap_rows = json.loads(res_reap.stdout)
    assert reap_rows[0]["action"] == "stopped"
    assert stopped_pids == [os.getpid()]

    # `gmd browser --help-json` includes `reap`.
    res_help = runner.invoke(app, ["browser", "--help-json"])
    assert res_help.exit_code == 0
    help_data = json.loads(res_help.stdout)
    sub_names = {s["name"] for s in help_data.get("subcommands", [])}
    assert {"browser status", "browser stop", "browser reap"}.issubset(sub_names)
    assert resolve_profile_dir("work", cfg.profiles["work"]) == pdir


def test_clear_runner_lease_respects_pid_ownership(tmp_path: Path) -> None:
    pdir = _make_profile_dir(tmp_path, "multi")
    write_runner_lease(pdir, pid=22222, task_id="t2", now=1000.0)
    # A different PID must not clobber the active owner's lease.
    clear_runner_lease(pdir, pid=11111)
    lease = read_runner_lease(pdir)
    assert lease is not None
    assert lease.pid == 22222
    # Matching PID clears it.
    clear_runner_lease(pdir, pid=22222)
    assert read_runner_lease(pdir) is None


def test_reap_toctou_skips_when_slot_acquired_during_cdp_probe(tmp_path: Path) -> None:
    pdir = _make_profile_dir(tmp_path, "racy")
    write_browser_metadata(
        pdir,
        BrowserMetadata(
            pid=os.getpid(),
            ws_url="ws://127.0.0.1:9222/devtools/browser/racy",
            proxy_url="socks5://127.0.0.1:20170",
            timezone="America/New_York",
            headed=False,
            last_used_at=1.0,
        ),
    )
    acquired_slots = []
    stopped: list[int] = []

    def _racy_probe(_ws: str) -> tuple[bool, str]:
        slot = try_acquire_slot(pdir, 1)
        assert slot is not None
        acquired_slots.append(slot)
        return True, "Chrome/159"

    try:
        res = reap_profile_browser(
            "racy",
            pdir,
            max_concurrency=1,
            force_idle=True,
            proc_table={},
            cdp_probe=_racy_probe,
            stop_fn=lambda pid: stopped.append(pid),
            emit_stderr=False,
        )
    finally:
        for slot in acquired_slots:
            slot.release()

    assert res.action == "skipped_active"
    assert res.reason == "active_slots"
    assert stopped == []


def test_idle_reaper_skips_when_shutdown_declines_or_lock_held(tmp_path: Path) -> None:
    pdir = _make_profile_dir(tmp_path, "locked")
    write_browser_metadata(
        pdir,
        BrowserMetadata(
            pid=os.getpid(),
            ws_url="ws://127.0.0.1:9222/devtools/browser/locked",
            proxy_url="socks5://127.0.0.1:20170",
            timezone="America/New_York",
            headed=False,
            last_used_at=1000.0,
        ),
    )
    wall = [2000.0]
    mono = [0.0]

    def _sleep(dt: float) -> None:
        wall[0] += dt
        mono[0] += dt

    with browser_lock(pdir):
        outcome_locked = run_idle_reaper_loop(
            pdir,
            max_concurrency=1,
            idle_stop_s=30,
            watchdog_pct=0.0,
            poll_interval_s=10.0,
            clock=lambda: mono[0],
            now_fn=lambda: wall[0],
            sleep=_sleep,
            pid_alive=lambda pid: pid == os.getpid(),
            shutdown_fn=lambda _d, _mc: True,
            max_ticks=3,
        )
    assert outcome_locked == "max_ticks"

    # If shutdown_fn returns False (raced with a new slot), reaper continues rather than returning idle_stopped.
    outcome_raced = run_idle_reaper_loop(
        pdir,
        max_concurrency=1,
        idle_stop_s=30,
        watchdog_pct=0.0,
        poll_interval_s=10.0,
        clock=lambda: mono[0],
        now_fn=lambda: wall[0],
        sleep=_sleep,
        pid_alive=lambda pid: pid == os.getpid(),
        shutdown_fn=lambda _d, _mc: False,
        max_ticks=3,
    )
    assert outcome_raced == "max_ticks"


def test_reap_all_profiles_deduplicates_symlinked_profile_dirs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data_root = tmp_path / "data"
    real_pdir = data_root / "profiles" / "work"
    ensure_profile_dir(real_pdir)
    sym_pdir = tmp_path / "work-link"
    sym_pdir.symlink_to(real_pdir)
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(data_root))

    cfg = Config(profiles={"work": ProfileConfig(type="paid", user_data_dir=str(sym_pdir))})
    table = {
        77777: ProcEntry(
            77777,
            1,
            100,
            ("/opt/google/chrome/chrome", f"--user-data-dir={real_pdir}"),
        )
    }
    stopped: list[int] = []
    results = reap_all_profiles(
        cfg,
        proc_table=table,
        pid_alive=lambda p: p == 77777 and p not in stopped,
        stop_fn=lambda p: stopped.append(p),
        emit_stderr=False,
    )
    assert len(results) == 1
    assert results[0].profile == "work"
    assert results[0].action == "stopped"
