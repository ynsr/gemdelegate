"""Unit tests for gmd notify, per-chat prompt queue/coalescing, queue list, D-Bus auto-default, and login lock."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from gemdelegate.backend import FakeBackend, PlaywrightBackend
from gemdelegate.browser_cdp import ensure_cdp_browser, resolve_browser_env
from gemdelegate.cli import app
from gemdelegate.config import Config, NotifyConfig, add_profile, load_config, save_config
from gemdelegate.errors import EXIT_NETWORK, EXIT_USAGE, GemdelegateError
from gemdelegate.notify import NOTIFY_CHAT_URL_ENV, execute_notify, format_notify_message, resolve_notify_chat_url
from gemdelegate.prompt_queue import (
    QueueEntry,
    _entry_path,
    _exec_lock,
    _utc_iso,
    _write_entry,
    acquire_chat_turn,
    chat_url_key,
    complete_chat_turn,
    fail_chat_turn,
    format_coalesced_prompt,
    list_queued_prompts,
)
from gemdelegate.runner import execute_ask

runner = CliRunner()

CHAT_A = "https://gemini.google.com/app/aaa111222"
CHAT_B = "https://gemini.google.com/app/bbb333444"


def _make_cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    cfg, _ = add_profile("work", "paid", set_default=True)
    cfg.mcp.enabled = False
    save_config(cfg)
    return load_config()


def _patch_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("gemdelegate.runner.verify_proxy_running", lambda *a, **kw: None)
    monkeypatch.setattr(
        "gemdelegate.runner.verify_timezone",
        lambda *a, **kw: type("TZ", (), {"active_tz": "America/New_York", "detected_tz": "America/New_York"})(),
    )


def test_resolve_notify_chat_url_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _make_cfg(tmp_path, monkeypatch)
    cfg.notify = NotifyConfig(chat_url=CHAT_B, timeout_s=90)

    # 1) CLI overrides env and config
    assert (
        resolve_notify_chat_url(CHAT_A, cfg, env={NOTIFY_CHAT_URL_ENV: "https://gemini.google.com/app/env999"})
        == CHAT_A
    )
    # 2) Env overrides config
    assert resolve_notify_chat_url(None, cfg, env={NOTIFY_CHAT_URL_ENV: CHAT_A}) == CHAT_A
    # 3) Config fallback
    assert resolve_notify_chat_url(None, cfg, env={}) == CHAT_B

    # Missing URL fails with INVALID_INPUT
    cfg.notify.chat_url = ""
    with pytest.raises(GemdelegateError) as exc_info:
        resolve_notify_chat_url(None, cfg, env={})
    assert exc_info.value.code == "INVALID_INPUT"
    assert exc_info.value.exit_code == EXIT_USAGE

    # Non-continuable URL fails with INVALID_INPUT
    with pytest.raises(GemdelegateError) as exc_info2:
        resolve_notify_chat_url("https://gemini.google.com/app", cfg, env={})
    assert exc_info2.value.code == "INVALID_INPUT"


def test_format_notify_message_variants() -> None:
    assert format_notify_message("Simple update") == "Simple update"
    structured = format_notify_message(
        None,
        task_id="abc123",
        status="done",
        summary="Tests passed",
        url="https://github.com/ynsr/gemdelegate/pull/29",
    )
    assert "[worker notify] status=done task_id=abc123" in structured
    assert "Summary: Tests passed" in structured
    assert "Link: https://github.com/ynsr/gemdelegate/pull/29" in structured

    combined = format_notify_message("Details here", status="blocked", task_id="t9")
    assert combined.startswith("[worker notify] status=blocked task_id=t9\n\nDetails here")


def test_execute_notify_defaults_and_omits_ui_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _make_cfg(tmp_path, monkeypatch)
    _patch_network(monkeypatch)
    be = FakeBackend(chunks=["Acknowledged."], chat_url=CHAT_A)

    res = execute_notify(
        cfg,
        status="done",
        task_id="task42",
        summary="Built feature",
        chat_url=CHAT_A,
        backend=be,
    )
    assert res.response == "Acknowledged."
    assert res.chat_url == CHAT_A
    assert len(be.calls) == 1
    call = be.calls[0]
    assert call["headed"] is False
    assert call["ui_mode"] is None
    assert call["model"] is None
    assert call["is_continuation"] is True
    assert call["nudge_prompt"] is None
    assert call["wait_for_idle_s"] > 0.0
    assert "[worker notify] status=done task_id=task42" in call["prompt"]


def test_format_coalesced_prompt() -> None:
    assert format_coalesced_prompt(["Only one"]) == "Only one"
    merged = format_coalesced_prompt(["First update", "Second update", "Third update"])
    assert "Multiple queued messages for this chat (3 total):" in merged
    assert "[Queued Message 1/3]\nFirst update" in merged
    assert "[Queued Message 2/3]\nSecond update" in merged
    assert "[Queued Message 3/3]\nThird update" in merged
    assert "\n\n---\n\n" in merged


def test_unlimited_queue_coalesces_concurrent_dom_callers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_cfg(tmp_path, monkeypatch)
    key = chat_url_key(CHAT_A)
    # Hold exec lock to simulate an active turn on CHAT_A while 3 DOM callers enqueue
    blocker = _exec_lock(key)
    blocker.acquire()

    claims: dict[str, Any] = {}
    errors: list[BaseException] = []

    def _worker(name: str, text: str) -> None:
        try:
            claim = acquire_chat_turn(
                chat_url=CHAT_A,
                profile="work",
                delivery_mode="dom",
                prompt=text,
                wait_s=5.0,
                poll_s=0.02,
            )
            claims[name] = claim
            if claim.role == "leader":
                complete_chat_turn(
                    claim,
                    {
                        "response": "Combined reply",
                        "profile": "work",
                        "profile_type": "paid",
                        "chat_url": CHAT_A,
                    },
                )
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=_worker, args=("w1", "Msg 1")),
        threading.Thread(target=_worker, args=("w2", "Msg 2")),
        threading.Thread(target=_worker, args=("w3", "Msg 3")),
    ]
    for t in threads:
        t.start()

    # Wait until all 3 entries are visible in the queue
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and len(list_queued_prompts(chat_url=CHAT_A)) < 3:
        time.sleep(0.02)
    queued_snapshot = list_queued_prompts(chat_url=CHAT_A)
    assert len(queued_snapshot) == 3

    blocker.release()
    for t in threads:
        t.join(timeout=5.0)

    assert not errors
    leaders = [c for c in claims.values() if c.role == "leader"]
    followers = [c for c in claims.values() if c.role == "follower"]
    assert len(leaders) == 1
    assert len(followers) == 2
    leader = leaders[0]
    assert leader.coalesced is True
    assert leader.coalesced_count == 3
    assert "Msg 1" in leader.combined_prompt
    assert "Msg 2" in leader.combined_prompt
    assert "Msg 3" in leader.combined_prompt
    for flw in followers:
        assert flw.coalesced is True
        assert flw.coalesced_count == 3
        assert flw.result is not None
        assert flw.result["response"] == "Combined reply"
    # Queue is clean after completion
    assert list_queued_prompts(chat_url=CHAT_A) == []


def test_mcp_prompts_stay_serialized_one_by_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_cfg(tmp_path, monkeypatch)
    key = chat_url_key(CHAT_A)
    blocker = _exec_lock(key)
    blocker.acquire()

    seen_roles: list[tuple[str, bool, int]] = []

    def _mcp_worker(text: str) -> None:
        claim = acquire_chat_turn(
            chat_url=CHAT_A,
            profile="work",
            delivery_mode="mcp",
            prompt=text,
            wait_s=5.0,
            poll_s=0.02,
        )
        seen_roles.append((claim.role, claim.coalesced, claim.coalesced_count))
        complete_chat_turn(claim, {"response": f"ok:{text}"})

    t1 = threading.Thread(target=_mcp_worker, args=("Task 1",))
    t2 = threading.Thread(target=_mcp_worker, args=("Task 2",))
    t1.start()
    t2.start()

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and len(list_queued_prompts(chat_url=CHAT_A)) < 2:
        time.sleep(0.02)
    blocker.release()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert seen_roles == [("leader", False, 1), ("leader", False, 1)]


def test_leader_failure_propagates_to_followers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_cfg(tmp_path, monkeypatch)
    key = chat_url_key(CHAT_A)
    blocker = _exec_lock(key)
    blocker.acquire()

    follower_err: list[GemdelegateError] = []

    def _worker(text: str) -> None:
        try:
            claim = acquire_chat_turn(
                chat_url=CHAT_A,
                profile="work",
                delivery_mode="dom",
                prompt=text,
                wait_s=5.0,
                poll_s=0.02,
            )
            if claim.role == "leader":
                fail_chat_turn(claim, GemdelegateError("LOGIN_REQUIRED", "expired cookies"))
        except GemdelegateError as exc:
            follower_err.append(exc)

    t1 = threading.Thread(target=_worker, args=("A",))
    t2 = threading.Thread(target=_worker, args=("B",))
    t1.start()
    t2.start()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and len(list_queued_prompts(chat_url=CHAT_A)) < 2:
        time.sleep(0.02)
    blocker.release()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert len(follower_err) == 1
    assert follower_err[0].code == "LOGIN_REQUIRED"


def test_queue_list_cli_filters_by_chat_url_and_prunes_dead_pids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_cfg(tmp_path, monkeypatch)
    now = time.time()
    live_a = QueueEntry(
        entry_id="aaaa1111bbbb",
        chat_url=CHAT_A,
        chat_key=chat_url_key(CHAT_A),
        profile="work",
        delivery_mode="dom",
        prompt="Live prompt A",
        pid=os.getpid(),
        created_at=now,
        enqueued_at=_utc_iso(now),
        status="queued",
    )
    live_b = QueueEntry(
        entry_id="cccc2222dddd",
        chat_url=CHAT_B,
        chat_key=chat_url_key(CHAT_B),
        profile="work",
        delivery_mode="mcp",
        prompt="Live prompt B",
        pid=os.getpid(),
        created_at=now + 1,
        enqueued_at=_utc_iso(now + 1),
        status="queued",
    )
    dead_a = QueueEntry(
        entry_id="eeee3333ffff",
        chat_url=CHAT_A,
        chat_key=chat_url_key(CHAT_A),
        profile="work",
        delivery_mode="dom",
        prompt="Stale dead prompt",
        pid=999999999,
        created_at=now - 5,
        enqueued_at=_utc_iso(now - 5),
        status="queued",
    )
    for e in (live_a, live_b, dead_a):
        _write_entry(e)

    res_all = runner.invoke(app, ["queue", "list", "--json"])
    assert res_all.exit_code == 0, res_all.output
    data_all = json.loads(res_all.stdout)
    assert [row["entry_id"] for row in data_all] == ["aaaa1111bbbb", "cccc2222dddd"]
    assert not _entry_path("eeee3333ffff").exists()

    res_filtered = runner.invoke(app, ["queue", "list", "--chat-url", CHAT_A, "--json"])
    assert res_filtered.exit_code == 0, res_filtered.output
    data_a = json.loads(res_filtered.stdout)
    assert [row["entry_id"] for row in data_a] == ["aaaa1111bbbb"]


def test_ask_coalescing_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _make_cfg(tmp_path, monkeypatch)
    _patch_network(monkeypatch)
    be = FakeBackend(chunks=["Batch reply."], chat_url=CHAT_A)

    key = chat_url_key(CHAT_A)
    blocker = _exec_lock(key)
    blocker.acquire()

    results: list[Any] = []

    def _run(msg: str) -> None:
        res = execute_ask(
            cfg,
            prompt_arg=msg,
            no_prefix=True,
            chat_url=CHAT_A,
            continue_session=True,
            backend=be,
        )
        results.append(res)

    t1 = threading.Thread(target=_run, args=("Note one",))
    t2 = threading.Thread(target=_run, args=("Note two",))
    t1.start()
    t2.start()

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and len(list_queued_prompts(chat_url=CHAT_A)) < 2:
        time.sleep(0.02)
    blocker.release()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert len(results) == 2
    assert len(be.calls) == 1
    assert "Note one" in be.calls[0]["prompt"]
    assert "Note two" in be.calls[0]["prompt"]
    assert all(r.coalesced is True and r.coalesced_count == 2 for r in results)
    assert all(r.response == "Batch reply." for r in results)


def test_resolve_browser_env_defaults_linux_dbus(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("gemdelegate.browser_cdp.sys.platform", "linux")
    monkeypatch.setattr("gemdelegate.browser_cdp.os.getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(Path, "is_socket", lambda self: str(self) == "/run/user/1000/bus")

    env = resolve_browser_env("America/New_York", password_store="auto", env={"HOME": "/home/bs"})
    assert env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/1000/bus"
    assert env["TZ"] == "America/New_York"

    # Explicit env var is preserved
    env_explicit = resolve_browser_env(
        "UTC",
        password_store="auto",
        env={"DBUS_SESSION_BUS_ADDRESS": "unix:path=/custom/bus"},
    )
    assert env_explicit["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/custom/bus"

    # basic password_store does not inject D-Bus
    env_basic = resolve_browser_env("UTC", password_store="basic", env={"HOME": "/home/bs"})
    assert "DBUS_SESSION_BUS_ADDRESS" not in env_basic


def test_ensure_cdp_browser_raises_profile_busy_on_active_singleton_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdir = tmp_path / "profile"
    pdir.mkdir(mode=0o700)
    monkeypatch.setattr("gemdelegate.browser_cdp.read_browser_metadata", lambda _d: None)
    monkeypatch.setattr("gemdelegate.browser_cdp.singleton_lock_pid", lambda _d: 42424)

    with pytest.raises(GemdelegateError) as exc_info:
        ensure_cdp_browser(
            pdir,
            proxy_url="socks5://localhost:20170",
            timezone="America/New_York",
            headed=False,
            browser_binary="/usr/bin/chromium",
            extra_args=None,
            profile_name="work",
        )
    assert exc_info.value.code == "PROFILE_BUSY"
    assert exc_info.value.exit_code == EXIT_NETWORK
    assert "42424" in exc_info.value.message


def test_ask_no_nudge_help_mentions_gmd_notify() -> None:
    res = runner.invoke(app, ["ask", "--help"])
    assert res.exit_code == 0
    assert "gmd notify" in res.stdout
    assert "gmd nudge" not in res.stdout


def test_notify_cli_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_cfg(tmp_path, monkeypatch)
    _patch_network(monkeypatch)
    be = FakeBackend(chunks=["Got it!"], chat_url=CHAT_A)
    monkeypatch.setattr("gemdelegate.runner.PlaywrightBackend", lambda *a, **kw: be)

    res = runner.invoke(
        app,
        [
            "notify",
            "--chat-url",
            CHAT_A,
            "--status",
            "done",
            "--task-id",
            "t123",
            "--summary",
            "All green",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["response"] == "Got it!"
    assert payload["chat_url"] == CHAT_A
    assert payload["coalesced"] is False


def test_backend_wait_for_idle_raises_profile_busy_when_streaming_never_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify wait_for_idle_s polls _probe_session_streaming and raises PROFILE_BUSY on timeout."""
    pdir = tmp_path / "profile"
    pdir.mkdir(mode=0o700)
    be = PlaywrightBackend()

    class _FakePage:
        url = CHAT_A

        async def goto(self, *a: Any, **kw: Any) -> None:
            return None

    class _FakeBrowser:
        pass

    class _FakePlaywrightCtx:
        class _Chromium:
            executable_path = "/usr/bin/chromium"

            async def connect_over_cdp(self, _ws: str) -> _FakeBrowser:
                return _FakeBrowser()

        chromium = _Chromium()

        async def __aenter__(self) -> _FakePlaywrightCtx:
            return self

        async def __aexit__(self, *a: Any) -> None:
            return None

    import playwright.async_api

    monkeypatch.setattr(playwright.async_api, "async_playwright", lambda: _FakePlaywrightCtx())
    monkeypatch.setattr(
        "gemdelegate.backend.ensure_cdp_browser",
        lambda *a, **kw: type("Meta", (), {"ws_url": "ws://127.0.0.1:9222/devtools/browser/1"})(),
    )
    monkeypatch.setattr("gemdelegate.backend.resolve_browser_binary", lambda *a, **kw: "/usr/bin/chromium")

    async def _acquire_page(*a: Any, **kw: Any) -> tuple[_FakePage, bool]:
        return _FakePage(), True

    async def _noop(*a: Any, **kw: Any) -> None:
        return None

    async def _composer(*a: Any, **kw: Any) -> object:
        return object()

    seen_approval_trackers: list[Any] = []

    async def _always_streaming(*a: Any, **kw: Any) -> tuple[bool, int, str, str]:
        seen_approval_trackers.append(kw.get("approval_tracker"))
        return True, 1, "still typing...", "fp1"

    async def _snap(*a: Any, **kw: Any) -> tuple[int, str]:
        return 1, "fp1"

    async def _snap_act(*a: Any, **kw: Any) -> int:
        return 0

    monkeypatch.setattr(be, "_acquire_page", _acquire_page)
    monkeypatch.setattr(be, "_ensure_headless_desktop_viewport", _noop)
    monkeypatch.setattr(be, "_check_page_state", _noop)
    monkeypatch.setattr(be, "_wait_for_page_identity", _noop)
    monkeypatch.setattr(be, "_handle_known_or_unknown_dialogs", _noop)
    monkeypatch.setattr(be, "_first_visible", _composer)
    monkeypatch.setattr(be, "_probe_session_streaming", _always_streaming)
    monkeypatch.setattr(be, "_sleep_fn", _noop)
    monkeypatch.setattr("gemdelegate.backend.snapshot_responses", _snap)
    monkeypatch.setattr("gemdelegate.backend.snapshot_activity_containers", _snap_act)

    with pytest.raises(GemdelegateError) as exc_info:
        asyncio.run(
            be.ask(
                prompt="hello",
                profile_dir=pdir,
                proxy_url="socks5://localhost:20170",
                timezone="UTC",
                model=None,
                chat_url=CHAT_A,
                timeout_s=5.0,
                poll_interval_ms=10,
                settle_ms=10,
                headed=False,
                max_concurrency=1,
                ui_mode=None,
                approval_tracker=object(),  # type: ignore[arg-type]
                wait_for_idle_s=0.05,
            )
        )
    assert exc_info.value.code == "PROFILE_BUSY"
    assert exc_info.value.exit_code == EXIT_NETWORK
    assert seen_approval_trackers and all(t is None for t in seen_approval_trackers)


def test_dead_running_entry_pruned_and_missing_leader_unblocks_follower(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_cfg(tmp_path, monkeypatch)
    now = time.time()
    dead_running = QueueEntry(
        entry_id="deadrun11111",
        chat_url=CHAT_A,
        chat_key=chat_url_key(CHAT_A),
        profile="work",
        delivery_mode="dom",
        prompt="Crashed leader",
        pid=999999999,
        created_at=now - 10,
        enqueued_at=_utc_iso(now - 10),
        status="running",
        batch_leader_id="deadrun11111",
    )
    _write_entry(dead_running)
    assert list_queued_prompts(chat_url=CHAT_A) == []
    assert not _entry_path("deadrun11111").exists()

    # Follower whose batch_leader_id points to a missing leader entry unblocks immediately
    key = chat_url_key(CHAT_A)
    blocker = _exec_lock(key)
    blocker.acquire()
    err_box: list[GemdelegateError] = []

    def _follower() -> None:
        try:
            acquire_chat_turn(
                chat_url=CHAT_A,
                profile="work",
                delivery_mode="dom",
                prompt="Orphaned follower",
                wait_s=5.0,
                poll_s=0.02,
            )
        except GemdelegateError as exc:
            err_box.append(exc)

    t = threading.Thread(target=_follower)
    t.start()
    deadline = time.monotonic() + 2.0
    entries: list[QueueEntry] = []
    while time.monotonic() < deadline and not entries:
        entries = list_queued_prompts(chat_url=CHAT_A)
        time.sleep(0.02)
    assert len(entries) == 1
    claimed = entries[0].model_copy(update={"status": "running", "batch_leader_id": "missing12345"})
    _write_entry(claimed)
    t.join(timeout=3.0)
    blocker.release()

    assert not t.is_alive()
    assert len(err_box) == 1
    assert err_box[0].code == "TRANSIENT_UI_ERROR"


def test_acquire_chat_turn_releases_exec_lock_on_post_acquire_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_cfg(tmp_path, monkeypatch)
    orig_write = _write_entry
    calls = 0

    def _flaky_write(entry: QueueEntry) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("disk full")
        orig_write(entry)

    monkeypatch.setattr("gemdelegate.prompt_queue._write_entry", _flaky_write)
    with pytest.raises(OSError, match="disk full"):
        acquire_chat_turn(
            chat_url=CHAT_A,
            profile="work",
            delivery_mode="dom",
            prompt="Fail after exec_lock",
            wait_s=1.0,
            poll_s=0.02,
        )

    # exec_lock must be released and immediately acquirable
    lock = _exec_lock(chat_url_key(CHAT_A))
    lock.acquire()
    lock.release()


def test_dom_coalescing_isolates_distinct_profiles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_cfg(tmp_path, monkeypatch)
    key = chat_url_key(CHAT_A)
    blocker = _exec_lock(key)
    blocker.acquire()

    seen: list[tuple[str, str, bool, int]] = []

    def _worker(prof: str, text: str) -> None:
        claim = acquire_chat_turn(
            chat_url=CHAT_A,
            profile=prof,
            delivery_mode="dom",
            prompt=text,
            wait_s=5.0,
            poll_s=0.02,
        )
        seen.append((prof, claim.role, claim.coalesced, claim.coalesced_count))
        if claim.role == "leader":
            complete_chat_turn(claim, {"response": f"ok:{prof}"})

    t1 = threading.Thread(target=_worker, args=("work", "From work"))
    t2 = threading.Thread(target=_worker, args=("personal", "From personal"))
    t1.start()
    t2.start()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and len(list_queued_prompts(chat_url=CHAT_A)) < 2:
        time.sleep(0.02)
    blocker.release()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert len(seen) == 2
    assert all(role == "leader" and coalesced is False and count == 1 for _, role, coalesced, count in seen)


def test_notify_file_unicode_error_and_explicit_dash_stdin_with_structured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io

    cfg = _make_cfg(tmp_path, monkeypatch)
    _patch_network(monkeypatch)
    bad_file = tmp_path / "binary.bin"
    bad_file.write_bytes(b"\xff\xfe\x00\x80")

    with pytest.raises(GemdelegateError) as exc_info:
        execute_notify(cfg, prompt_file=bad_file, chat_url=CHAT_A, backend=FakeBackend(chunks=["ok"]))
    assert exc_info.value.code == "INVALID_INPUT"

    be = FakeBackend(chunks=["Ack"], chat_url=CHAT_A)
    res = execute_notify(
        cfg,
        message="-",
        status="failed",
        task_id="t55",
        chat_url=CHAT_A,
        stdin=io.StringIO("Detailed failure output\n"),
        backend=be,
    )
    assert res.response == "Ack"
    assert "[worker notify] status=failed task_id=t55" in be.calls[0]["prompt"]
    assert "Detailed failure output" in be.calls[0]["prompt"]
