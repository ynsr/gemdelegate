"""Tests for task lifecycle (`cancelled`) and `gmd task status` / `gmd task cancel`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from gemdelegate.cli import app
from gemdelegate.errors import GemdelegateError
from gemdelegate.task_queue import (
    cancel_task,
    enqueue_task,
    get_task,
    list_tasks,
    report_task_done,
)


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cfg_dir = tmp_path / "config"
    state_dir = tmp_path / "state"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(state_dir))
    return state_dir


def test_get_task_and_list_tasks_ordering_and_expiry(isolated_env: Path) -> None:
    t1 = enqueue_task("first", repo_path=None, workspace_roots={}, ttl_s=60, now=1000.0)
    t2 = enqueue_task("second", repo_path=None, workspace_roots={}, ttl_s=600, now=1010.0)
    t3 = enqueue_task("third", repo_path=None, workspace_roots={}, ttl_s=600, now=1020.0)

    fetched = get_task(t2.task_id)
    assert fetched is not None
    assert fetched.task_id == t2.task_id
    assert fetched.prompt == "second"
    assert get_task("nonexistent_id") is None
    assert get_task("bad/id") is None

    all_tasks = list_tasks(include_expired=True, limit=20)
    assert [t.task_id for t in all_tasks] == [t3.task_id, t2.task_id, t1.task_id]

    limited = list_tasks(include_expired=True, limit=2)
    assert [t.task_id for t in limited] == [t3.task_id, t2.task_id]

    active_only = list_tasks(include_expired=False, limit=20, now=1100.0)
    assert [t.task_id for t in active_only] == [t3.task_id, t2.task_id]


def test_cancel_task_transitions_and_errors(isolated_env: Path) -> None:
    t_pending = enqueue_task("p1", repo_path=None, workspace_roots={}, ttl_s=600, now=1000.0)
    cancelled = cancel_task(t_pending.task_id, reason="no longer needed", now=1050.0)
    assert cancelled.status == "cancelled"
    assert cancelled.cancelled_at == 1050.0
    assert cancelled.cancel_reason == "no longer needed"

    # Idempotent on already-cancelled task
    again = cancel_task(t_pending.task_id, reason="second reason", now=1060.0)
    assert again.status == "cancelled"
    assert again.cancelled_at == 1050.0
    assert again.cancel_reason == "no longer needed"

    # Missing task raises ValueError
    with pytest.raises(ValueError, match="not found"):
        cancel_task("missing1234", now=1060.0)

    # Already reported task raises ValueError
    t_rep = enqueue_task("p2", repo_path=None, workspace_roots={}, ttl_s=600, now=1000.0)
    report_task_done(t_rep.task_id, outcome="completed", summary="done", now=1010.0)
    with pytest.raises(ValueError, match="reported"):
        cancel_task(t_rep.task_id, now=1015.0)


def test_cancelled_task_rejects_report(isolated_env: Path) -> None:
    """report_task_done after cancel_task must raise and stay cancelled."""
    t_pending = enqueue_task("cancel before report", repo_path=None, workspace_roots={}, ttl_s=600, now=2000.0)
    cancel_task(t_pending.task_id, reason="user abort", now=2005.0)

    with pytest.raises(ValueError, match="cancelled"):
        report_task_done(t_pending.task_id, outcome="completed", summary="late", now=2015.0)
    rec = get_task(t_pending.task_id)
    assert rec is not None
    assert rec.status == "cancelled"
    assert rec.report is None


def test_cli_task_status_and_cancel(isolated_env: Path) -> None:
    runner = CliRunner()

    # Empty list
    res_empty = runner.invoke(app, ["task", "status", "--json"])
    assert res_empty.exit_code == 0, res_empty.output
    assert json.loads(res_empty.output) == []

    t1 = enqueue_task("task one", repo_path=None, workspace_roots={}, ttl_s=600, now=3000.0)
    t2 = enqueue_task("task two", repo_path=None, workspace_roots={}, ttl_s=600, now=3010.0)

    # List all tasks
    res_list = runner.invoke(app, ["task", "status", "--json"])
    assert res_list.exit_code == 0, res_list.output
    rows = json.loads(res_list.output)
    assert [r["task_id"] for r in rows] == [t2.task_id, t1.task_id]

    # Single task status
    res_one = runner.invoke(app, ["task", "status", t1.task_id, "--json"])
    assert res_one.exit_code == 0, res_one.output
    data = json.loads(res_one.output)
    assert data["task_id"] == t1.task_id
    assert data["status"] == "pending"

    # Cancel task via CLI
    res_cancel = runner.invoke(app, ["task", "cancel", t1.task_id, "--reason", "superseded", "--json"])
    assert res_cancel.exit_code == 0, res_cancel.output
    cdata = json.loads(res_cancel.output)
    assert cdata["task_id"] == t1.task_id
    assert cdata["status"] == "cancelled"
    assert cdata["cancel_reason"] == "superseded"

    # Missing task status -> GemdelegateError(INVALID_INPUT)
    res_missing = runner.invoke(app, ["task", "status", "missing9999"])
    assert res_missing.exit_code != 0
    assert isinstance(res_missing.exception, GemdelegateError)
    assert res_missing.exception.code == "INVALID_INPUT"

    # Cancel missing task -> GemdelegateError(INVALID_INPUT)
    res_cancel_missing = runner.invoke(app, ["task", "cancel", "missing9999"])
    assert res_cancel_missing.exit_code != 0
    assert isinstance(res_cancel_missing.exception, GemdelegateError)
    assert res_cancel_missing.exception.code == "INVALID_INPUT"


def test_cli_task_status_displays_progress_and_fail_reason(isolated_env: Path) -> None:
    from gemdelegate.task_queue import fail_task, report_task_progress

    runner = CliRunner()
    t_prog = enqueue_task("in progress", repo_path=None, workspace_roots={}, ttl_s=900, now=1000.0)
    report_task_progress(
        t_prog.task_id,
        progress_percent=45,
        status_summary="Running unit tests",
        estimated_remaining_seconds=180,
        now=1100.0,
    )
    res_prog = runner.invoke(app, ["task", "status", t_prog.task_id])
    assert res_prog.exit_code == 0, res_prog.output
    assert "45%" in res_prog.output
    assert "Running" in res_prog.output

    res_prog_json = runner.invoke(app, ["task", "status", t_prog.task_id, "--json"])
    assert res_prog_json.exit_code == 0, res_prog_json.output
    pdata = json.loads(res_prog_json.output)
    assert pdata["progress"]["progress_percent"] == 45.0
    assert pdata["progress"]["status_summary"] == "Running unit tests"
    assert pdata["progress"]["estimated_remaining_seconds"] == 180

    t_fail = enqueue_task("timed out", repo_path=None, workspace_roots={}, ttl_s=900, now=1000.0)
    fail_task(t_fail.task_id, reason="inactivity timeout", now=2000.0)
    res_fail = runner.invoke(app, ["task", "status", t_fail.task_id, "--json"])
    assert res_fail.exit_code == 0, res_fail.output
    fdata = json.loads(res_fail.output)
    assert fdata["status"] == "failed"
    assert fdata["fail_reason"] == "inactivity timeout"
