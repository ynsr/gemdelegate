"""Unit tests for task_queue.py (lifecycle, replay protection, TTL, caps, path mapping, health)."""

from __future__ import annotations

import stat

import httpx
import pytest

from gemdelegate.task_queue import (
    MAX_REPORT_SUMMARY_BYTES,
    build_inline_prompt,
    check_gembridge_health,
    enqueue_task,
    map_repo_to_gembridge_path,
    read_task_report,
    report_task_done,
)


def test_enqueue_report_lifecycle_and_permissions(tmp_path):
    projects = tmp_path / "projects"
    repo = projects / "personal" / "gemdelegate"
    repo.mkdir(parents=True)

    rec = enqueue_task(
        "Fix bug #42",
        repo_path=repo,
        workspace_roots={"": str(projects), "@dev": str(tmp_path / "dev")},
        ttl_s=600,
        now=1000.0,
    )
    assert rec.status == "pending"
    assert rec.workspace_matched is True
    assert rec.workspace_hint == "personal/gemdelegate"
    assert read_task_report(rec.task_id) is None

    task_dir = tmp_path / "state" / "tasks"
    task_file = task_dir / f"{rec.task_id}.json"
    assert stat.S_IMODE(task_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(task_file.stat().st_mode) == 0o600

    rep = report_task_done(
        rec.task_id,
        outcome="completed",
        summary="Fixed bug #42",
        changed_files=["src/foo.py"],
        commands_run=["pytest -q"],
        now=1020.0,
    )
    assert rep.outcome == "completed"
    assert rep.summary == "Fixed bug #42"
    assert rep.changed_files == ["src/foo.py"]
    assert rep.commands_run == ["pytest -q"]

    polled = read_task_report(rec.task_id)
    assert polled is not None
    assert polled.summary == "Fixed bug #42"


def test_task_ttl_expiry_and_missing_task(tmp_path):
    rec = enqueue_task(
        "Short lived",
        repo_path=None,
        workspace_roots={},
        ttl_s=60,
        now=2000.0,
    )
    with pytest.raises(ValueError, match="expired"):
        report_task_done(rec.task_id, outcome="completed", summary="late", now=2061.0)

    with pytest.raises(ValueError, match="not found"):
        report_task_done("deadbeef1234", outcome="completed", summary="missing", now=2005.0)

    assert read_task_report("../etc/passwd") is None


def test_enqueue_large_prompt_and_summary_truncation(tmp_path):
    oversized = "x" * 44_001
    rec_large = enqueue_task(
        oversized,
        repo_path=None,
        workspace_roots={},
        now=2999.0,
    )
    assert len(rec_large.prompt) == 44_001

    rec = enqueue_task("ok", repo_path=None, workspace_roots={}, now=3000.0)
    huge_summary = "A" * (MAX_REPORT_SUMMARY_BYTES + 5000)
    rep = report_task_done(rec.task_id, outcome="completed", summary=huge_summary, now=3001.0)
    assert len(rep.summary.encode("utf-8")) <= MAX_REPORT_SUMMARY_BYTES
    assert rep.summary.endswith("...[truncated]")


def test_map_repo_to_gembridge_path_deepest_root_and_unmatched(tmp_path):
    projects = tmp_path / "projects"
    dev = tmp_path / "dev"
    nested = projects / "nested"
    for p in (projects / "app", dev / "svc", nested / "sub"):
        p.mkdir(parents=True)

    roots = {"": str(projects), "@dev": str(dev), "@nested": str(nested)}

    assert map_repo_to_gembridge_path(projects, roots) == (".", True)
    assert map_repo_to_gembridge_path(projects / "app", roots) == ("app", True)
    assert map_repo_to_gembridge_path(dev, roots) == ("@dev", True)
    assert map_repo_to_gembridge_path(dev / "svc", roots) == ("@dev/svc", True)
    # Deepest root wins over parent root
    assert map_repo_to_gembridge_path(nested / "sub", roots) == ("@nested/sub", True)

    outside = tmp_path / "other"
    outside.mkdir()
    mapped, matched = map_repo_to_gembridge_path(outside, roots)
    assert matched is False
    assert mapped == str(outside.resolve())


def test_gembridge_health():
    ok_t = httpx.MockTransport(lambda _req: httpx.Response(200, json={"status": "ok"}))
    ok, detail = check_gembridge_health("http://127.0.0.1:8787/health", transport=ok_t)
    assert ok is True
    assert "200" in detail

    bad_t = httpx.MockTransport(lambda _req: httpx.Response(503, text="down"))
    ok_bad, detail_bad = check_gembridge_health("http://127.0.0.1:8787/health", transport=bad_t)
    assert ok_bad is False
    assert "503" in detail_bad

    def _boom(_req):
        raise httpx.ConnectError("connection refused")

    err_ok, err_detail = check_gembridge_health(
        "http://127.0.0.1:8787/health",
        transport=httpx.MockTransport(_boom),
    )
    assert err_ok is False
    assert "unreachable" in err_detail


def test_build_inline_prompt_variants():
    full = build_inline_prompt(
        "Fix the failing test",
        "abc12345",
        workspace_hint="personal/gemdelegate",
        app_mention="@Gembridge",
        include_mention=True,
    )
    assert full.startswith("@Gembridge\nWorkspace: personal/gemdelegate\n\nFix the failing test\n\n")
    assert 'task_id="abc12345"' in full
    assert "gmd__report_task_done" in full
    assert "gmd__get_pending_task" not in full

    no_mention = build_inline_prompt(
        "Follow up",
        "abc12345",
        workspace_hint="personal/gemdelegate",
        include_mention=False,
    )
    assert "@Gembridge" not in no_mention
    assert no_mention.startswith("Workspace: personal/gemdelegate\n\nFollow up\n\n")
    assert "gmd__report_task_done" in no_mention

    bare = build_inline_prompt("Just text", "abc12345", workspace_hint="", include_mention=False)
    assert "@Gembridge" not in bare
    assert "Workspace:" not in bare
    assert bare.startswith("Just text\n\n")
    assert "gmd__report_task_done" in bare


def test_report_task_progress_slides_ttl_and_updates_record(tmp_path, monkeypatch) -> None:
    from gemdelegate import task_queue as tq

    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path))
    rec = tq.enqueue_task("Do work", repo_path=None, workspace_roots={}, ttl_s=900, now=1000.0)
    prog = tq.report_task_progress(
        rec.task_id,
        progress_percent=40,
        status_summary="Running tests",
        estimated_remaining_seconds=300,
        now=1600.0,
    )
    assert prog.progress_percent == 40
    updated = tq.get_task(rec.task_id)
    assert updated is not None
    assert updated.progress_count == 1
    assert updated.last_activity_at == 1600.0
    assert updated.expires_at == 2500.0


def test_touch_fail_and_cancel_failed_behavior(tmp_path, monkeypatch) -> None:
    from gemdelegate import task_queue as tq

    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path))
    rec = tq.enqueue_task("Do work", repo_path=None, workspace_roots={}, ttl_s=900, now=1000.0)
    assert tq.touch_task_activity(rec.task_id, now=1500.0) is True
    failed = tq.fail_task(rec.task_id, reason="inactivity timeout", now=2500.0)
    assert failed.status == "failed"
    assert tq.touch_task_activity(rec.task_id, now=2501.0) is False
    with pytest.raises(ValueError, match="failed"):
        tq.cancel_task(rec.task_id, now=2502.0)
    with pytest.raises(ValueError, match="inactivity timeout"):
        tq.report_task_progress(rec.task_id, progress_percent=50, status_summary="late", now=2502.0)
    with pytest.raises(ValueError, match="inactivity timeout"):
        tq.report_task_done(rec.task_id, outcome="completed", summary="late", now=2502.0)


def test_load_worker_skill_and_build_inline_prompt(tmp_path) -> None:
    from gemdelegate import task_queue as tq
    from gemdelegate.errors import GemdelegateError

    skill = tq.load_worker_skill()
    assert "No human approvals are needed." in skill
    assert "gmd__report_task_progress" in skill
    assert "GemBridge" in skill
    initial = tq.build_inline_prompt(
        "Fix bug", "abc12345", workspace_hint="repo", worker_skill=skill, include_skill=True
    )
    assert "No human approvals are needed." in initial
    assert "gmd__report_task_progress" in initial
    cont = tq.build_inline_prompt(
        "Follow up", "abc12345", worker_skill=skill, include_mention=False, include_skill=False
    )
    assert skill not in cont
    assert "gmd__report_task_progress" in cont
    with pytest.raises(GemdelegateError) as exc_info:
        tq.load_worker_skill(str(tmp_path / "missing.md"))
    assert exc_info.value.code == "CONFIG_ERROR"


def test_touch_task_activity_rejects_expired_task(monkeypatch, tmp_path) -> None:
    from gemdelegate.task_queue import enqueue_task, get_task, touch_task_activity

    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    rec = enqueue_task(
        prompt="hi",
        repo_path=None,
        workspace_roots={},
        ttl_s=10,
        now=1000.0,
    )
    assert touch_task_activity(rec.task_id, now=1005.0) is True
    # After expires_at (1015.0), touch_task_activity must return False and not resurrect
    assert touch_task_activity(rec.task_id, now=1020.0) is False
    after = get_task(rec.task_id)
    assert after is not None
    assert after.expires_at == 1015.0
