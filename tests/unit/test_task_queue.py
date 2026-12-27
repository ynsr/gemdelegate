"""Unit tests for task_queue.py (lifecycle, replay protection, TTL, caps, path mapping, health)."""

from __future__ import annotations

import stat

import httpx
import pytest

from gemdelegate.task_queue import (
    MAX_REPORT_SUMMARY_BYTES,
    build_inline_prompt,
    check_gembridge_health,
    derive_gembridge_overview_url,
    detect_workspace_roots_drift,
    enqueue_task,
    fetch_gembridge_workspace_roots,
    map_repo_to_gembridge_path,
    parse_gembridge_workspace_roots,
    read_task_report,
    report_task_done,
    resolve_workspace_roots,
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
    assert full == (
        "@Gembridge\nWorkspace: personal/gemdelegate\n\n"
        "Fix the failing test\n\n"
        '@running-gembridge-tasks task_id="abc12345"'
    )
    assert "gmd__get_pending_task" not in full
    assert "files_search_batch" not in full

    no_mention = build_inline_prompt(
        "Follow up",
        "abc12345",
        workspace_hint="personal/gemdelegate",
        include_mention=False,
    )
    assert "@Gembridge" not in no_mention
    assert no_mention == (
        "Workspace: personal/gemdelegate\n\n"
        "Follow up\n\n"
        '@running-gembridge-tasks task_id="abc12345"'
    )

    bare = build_inline_prompt("Just text", "abc12345", workspace_hint="", include_mention=False)
    assert "@Gembridge" not in bare
    assert "Workspace:" not in bare
    assert bare == 'Just text\n\n@running-gembridge-tasks task_id="abc12345"'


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


def test_derive_overview_url_and_parse_workspace_roots(tmp_path) -> None:
    assert derive_gembridge_overview_url("http://127.0.0.1:8787/health") == "http://127.0.0.1:8787/_local/api/overview"
    assert derive_gembridge_overview_url("http://127.0.0.1:9999/custom/health") == "http://127.0.0.1:9999/_local/api/overview"
    assert derive_gembridge_overview_url("not-a-url") == "http://127.0.0.1:8787/_local/api/overview"

    home = tmp_path / "home"
    win10 = tmp_path / "win10"
    docs = tmp_path / "docs"
    parsed = parse_gembridge_workspace_roots(
        {
            "workspace_root": str(home),
            "extra_roots": {"win10": str(win10), "@already": str(docs)},
            "extra_mounts": [{"alias": "fallback_only", "path": str(tmp_path / "fb"), "mode": "ro"}],
        }
    )
    assert parsed == {
        "": str(home),
        "@win10": str(win10),
        "@already": str(docs),
        "@fallback_only": str(tmp_path / "fb"),
    }
    assert parse_gembridge_workspace_roots({"status": "ok"}) is None
    assert parse_gembridge_workspace_roots({"workspace_root": "   "}) is None
    assert parse_gembridge_workspace_roots(["not", "a", "dict"]) is None


def test_fetch_and_resolve_workspace_roots_and_drift_detection(tmp_path) -> None:
    home = tmp_path / "home"
    dev_repo = home / "dev" / "agents" / "hermes"
    proj_repo = home / "projects" / "personal" / "gemdelegate"
    win10 = tmp_path / "win10"
    win_repo = win10 / "repo"
    for p in (dev_repo, proj_repo, win_repo):
        p.mkdir(parents=True)

    overview_payload = {
        "ok": True,
        "workspace_root": str(home),
        "extra_roots": {"win10": str(win10)},
    }
    live_transport = httpx.MockTransport(lambda _req: httpx.Response(200, json=overview_payload))

    roots, detail = fetch_gembridge_workspace_roots("http://127.0.0.1:8787/health", transport=live_transport)
    assert roots == {"": str(home), "@win10": str(win10)}
    assert "200" in detail

    # Mapping against non-default live roots preserves dev/ and projects/ prefixes and maps @win10
    assert map_repo_to_gembridge_path(dev_repo, roots) == ("dev/agents/hermes", True)
    assert map_repo_to_gembridge_path(proj_repo, roots) == ("projects/personal/gemdelegate", True)
    assert map_repo_to_gembridge_path(win_repo, roots) == ("@win10/repo", True)

    # Equal-depth tie-break prefers primary ("") over @alias, and ignores whitespace-only root_dir
    tied_roots = {"@dup": str(home), "": str(home), "@blank": "   "}
    assert map_repo_to_gembridge_path(dev_repo, tied_roots) == ("dev/agents/hermes", True)

    # Empty or blank-only configured roots auto-discover live roots with zero drift
    eff_auto, drift_auto, from_live = resolve_workspace_roots(
        {},
        health_url="http://127.0.0.1:8787/health",
        transport=live_transport,
    )
    assert from_live is True
    assert drift_auto == []
    assert eff_auto == {"": str(home), "@win10": str(win10)}

    eff_blank, drift_blank, from_live_blank = resolve_workspace_roots(
        {"": "   ", "@dev": ""},
        health_url="http://127.0.0.1:8787/health",
        transport=live_transport,
    )
    assert from_live_blank is True
    assert drift_blank == []
    assert eff_blank == {"": str(home), "@win10": str(win10)}

    # Matching configured roots produce zero drift
    assert detect_workspace_roots_drift({"": str(home), "@win10": str(win10)}, roots) == []

    # Stale hardcoded config drifts vs GemBridge live mounts; resolve_workspace_roots prefers live roots
    stale_cfg = {"": str(home / "projects"), "@dev": str(home / "dev")}
    eff_drift, drift_msgs, from_live_drift = resolve_workspace_roots(
        stale_cfg,
        health_url="http://127.0.0.1:8787/health",
        transport=live_transport,
    )
    assert from_live_drift is True
    assert eff_drift == {"": str(home), "@win10": str(win10)}
    assert any('primary ("")' in m and "!=" in m for m in drift_msgs)
    assert any("@dev" in m and "not mounted in GemBridge" in m for m in drift_msgs)
    assert any("@win10" in m and "missing from config" in m for m in drift_msgs)

    # Unreachable or non-overview response gracefully falls back to configured roots
    health_only = httpx.MockTransport(lambda _req: httpx.Response(200, json={"status": "ok"}))
    eff_fb, drift_fb, from_live_fb = resolve_workspace_roots(
        stale_cfg,
        health_url="http://127.0.0.1:8787/health",
        transport=health_only,
    )
    assert from_live_fb is False
    assert drift_fb == []
    assert eff_fb == stale_cfg

    def _boom(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    roots_err, err_detail = fetch_gembridge_workspace_roots(
        "http://127.0.0.1:8787/health",
        transport=httpx.MockTransport(_boom),
    )
    assert roots_err is None
    assert "unreachable" in err_detail

    # Non-2xx and invalid JSON responses report distinct diagnostics (not unreachable)
    roots_500, detail_500 = fetch_gembridge_workspace_roots(
        "http://127.0.0.1:8787/health",
        transport=httpx.MockTransport(lambda _req: httpx.Response(500, text="internal error")),
    )
    assert roots_500 is None
    assert "HTTP 500" in detail_500

    roots_bad_json, detail_bad_json = fetch_gembridge_workspace_roots(
        "http://127.0.0.1:8787/health",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, text="<html>not json</html>")),
    )
    assert roots_bad_json is None
    assert "invalid JSON response" in detail_bad_json
    assert "unreachable" not in detail_bad_json


def test_runner_auto_discovers_and_warns_on_workspace_roots_drift(tmp_path, monkeypatch, capsys) -> None:
    from gemdelegate.backend import AskResponse
    from gemdelegate.config import Config, ProfileConfig
    from gemdelegate.runner import execute_ask
    from gemdelegate.task_queue import list_tasks, report_task_done

    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr("gemdelegate.runner.verify_proxy_running", lambda *a, **kw: None)
    monkeypatch.setattr("gemdelegate.runner.enforce_pacing", lambda *a, **kw: None)

    home = tmp_path / "home"
    repo = home / "dev" / "agents" / "hermes"
    repo.mkdir(parents=True)

    seen_prompts: list[str] = []

    class _StubBackend:
        async def ask(self, prompt: str, **kwargs) -> AskResponse:
            seen_prompts.append(prompt)
            pending = [t for t in list_tasks(limit=10) if t.status == "pending"]
            assert pending
            report_task_done(pending[0].task_id, outcome="completed", summary="done")
            return AskResponse(response="done", model="Pro", chat_url="https://gemini.google.com/app/test1")

        async def probe_auth(self, **kwargs) -> bool:
            return True

        async def headed_login(self, **kwargs) -> None:
            return None

        def close_profile_browser(self, profile_dir) -> bool:
            return False

        def shutdown_if_idle(self, profile_dir, max_concurrency: int) -> bool:
            return False

    def _hub_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200, json={"ok": True})
        if req.url.path == "/_local/api/overview":
            return httpx.Response(200, json={"ok": True, "workspace_root": str(home), "extra_roots": {}})
        return httpx.Response(404)

    geo = httpx.MockTransport(
        lambda _req: httpx.Response(200, json={"timezone": "America/New_York", "countryCode": "US"})
    )
    hub = httpx.MockTransport(_hub_handler)

    # Case 1: default empty workspace_roots auto-discovers live root without warning
    cfg = Config(default_profile="work", profiles={"work": ProfileConfig(type="paid", default_model="Pro")})
    assert cfg.mcp.workspace_roots == {}
    execute_ask(
        cfg,
        prompt_arg="Check status",
        repo_path=repo,
        backend=_StubBackend(),
        geoip_transport=geo,
        hub_transport=hub,
    )
    err1 = capsys.readouterr().err
    assert "drifts from GemBridge" not in err1
    assert "Workspace: dev/agents/hermes" in seen_prompts[-1]

    # Case 2: stale configured roots emit drift warning and use live GemBridge roots instead of @dev
    cfg.mcp.workspace_roots = {"": str(home / "projects"), "@dev": str(home / "dev")}
    execute_ask(
        cfg,
        prompt_arg="Check status again",
        repo_path=repo,
        backend=_StubBackend(),
        geoip_transport=geo,
        hub_transport=hub,
    )
    err2 = capsys.readouterr().err
    assert "warning: mcp.workspace_roots drifts from GemBridge" in err2
    assert "@dev" in err2
    assert "Workspace: dev/agents/hermes" in seen_prompts[-1]
    assert "Workspace: @dev/" not in seen_prompts[-1]

    # Case 3: repo outside live GemBridge roots emits accurate GemBridge warning
    outside_repo = tmp_path / "outside"
    outside_repo.mkdir()
    cfg.mcp.workspace_roots = {}
    execute_ask(
        cfg,
        prompt_arg="Check outside repo",
        repo_path=outside_repo,
        backend=_StubBackend(),
        geoip_transport=geo,
        hub_transport=hub,
    )
    err3 = capsys.readouterr().err
    assert "outside GemBridge workspace_roots" in err3

    # Case 4: overview unavailable with empty config warns about missing live roots
    def _no_overview(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    execute_ask(
        cfg,
        prompt_arg="Check without overview",
        repo_path=repo,
        backend=_StubBackend(),
        geoip_transport=geo,
        hub_transport=httpx.MockTransport(_no_overview),
    )
    err4 = capsys.readouterr().err
    assert "GemBridge live workspace_roots unavailable" in err4
