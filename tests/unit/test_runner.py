"""Unit tests for runner.py (execute_ask, execute_status, resolve_model)."""

from __future__ import annotations

import socket
import threading

import httpx
import pytest

from gemdelegate.backend import FakeBackend
from gemdelegate.config import Config, ProfileConfig
from gemdelegate.errors import EXIT_PARTIAL, EXIT_RATE_LIMITED, GemdelegateError
from gemdelegate.locking import active_slot_count
from gemdelegate.runner import execute_ask, execute_status, resolve_model
from gemdelegate.safety import read_halt_state


def _start_socks5_ok():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]
    stop = threading.Event()

    def _run():
        srv.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                continue
            with conn:
                conn.recv(16)
                conn.sendall(b"\x05\x00")
        srv.close()

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return port, t, stop


def test_resolve_model_precedence_and_default_fallback():
    from gemdelegate.model_match import DEFAULT_FALLBACK_MODEL, DEFAULT_FREE_MODEL

    prof_with = ProfileConfig(type="paid", default_model="Gemini 4 Neon")
    prof_free = ProfileConfig(type="free", default_model=None)
    prof_paid = ProfileConfig(type="paid", default_model=None)
    assert resolve_model("Custom", prof_with, {"GEMDELEGATE_MODEL": "EnvModel"}) == "Custom"
    assert resolve_model(None, prof_with, {"GEMDELEGATE_MODEL": "EnvModel"}) == "EnvModel"
    assert resolve_model(None, prof_with, {}) == "Gemini 4 Neon"
    assert resolve_model(None, prof_free, {}) == DEFAULT_FREE_MODEL == "Hydrogen"
    assert resolve_model(None, prof_paid, {}) == DEFAULT_FALLBACK_MODEL == "Neon, Hydrogen"


def test_execute_ask_streams_and_promotes_partial_error_to_exit_4(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    port, t, stop = _start_socks5_ok()
    try:
        pdir = tmp_path / "data" / "profiles" / "p1"
        cfg = Config(
            default_profile="free-1",
            profiles={"free-1": ProfileConfig(type="free", user_data_dir=str(pdir))},
        )
        cfg.proxy.url = f"socks5://127.0.0.1:{port}"
        cfg.pacing.min_delay_s = 0.0
        cfg.mcp.enabled = False
        tz_t = httpx.MockTransport(
            lambda req: httpx.Response(200, json={"ip": "1.2.3.4", "timezone": "America/New_York"})
        )

        fb_ok = FakeBackend(chunks=["A", "B"])
        deltas: list[str] = []
        starts: list[tuple[str | None, str, str, str | None, str | None]] = []
        res = execute_ask(
            cfg,
            prompt_arg="hello",
            cwd=tmp_path,
            backend=fb_ok,
            geoip_transport=tz_t,
            on_start=lambda m, p, pt, rp, tid: starts.append((m, p, pt, rp, tid)),
            on_delta=deltas.append,
        )
        assert deltas == ["A", "B"]
        assert res.response == "AB"
        assert res.profile == "free-1"
        assert res.profile_type == "free"
        assert res.repo_path == str(tmp_path.resolve())
        assert starts == [("Hydrogen", "free-1", "free", str(tmp_path.resolve()), None)]
        assert fb_ok.calls[0]["model"] == "Hydrogen"
        assert active_slot_count(pdir, 3) == 0

        # Review Focus #5: error AFTER >=1 delta -> exit 4
        fb_partial = FakeBackend(
            chunks=["partial-chunk"],
            fail_after_chunks=GemdelegateError("RESPONSE_TIMEOUT", "stalled", "retry"),
        )
        with pytest.raises(GemdelegateError) as exc_partial:
            execute_ask(
                cfg,
                prompt_arg="hello",
                cwd=tmp_path,
                backend=fb_partial,
                geoip_transport=tz_t,
                on_delta=lambda _: None,
            )
        assert exc_partial.value.exit_code == EXIT_PARTIAL
        assert exc_partial.value.code == "PARTIAL_RESPONSE"
        assert active_slot_count(pdir, 3) == 0

        # Error BEFORE any delta -> preserve original exit code (1)
        fb_early = FakeBackend(
            chunks=["unused"],
            fail_before_stream=GemdelegateError("RESPONSE_TIMEOUT", "stalled", "retry"),
        )
        with pytest.raises(GemdelegateError) as exc_early:
            execute_ask(
                cfg,
                prompt_arg="hello",
                cwd=tmp_path,
                backend=fb_early,
                geoip_transport=tz_t,
                on_delta=lambda _: None,
            )
        assert exc_early.value.exit_code == 1
        assert active_slot_count(pdir, 3) == 0

        # Non-streaming error AFTER chunks (on_delta=None) -> preserve original exit code (1), NOT PARTIAL_RESPONSE (4)
        fb_non_stream = FakeBackend(
            chunks=["partial-chunk"],
            fail_after_chunks=GemdelegateError("RESPONSE_TIMEOUT", "stalled", "retry"),
        )
        with pytest.raises(GemdelegateError) as exc_non_stream:
            execute_ask(
                cfg,
                prompt_arg="hello",
                cwd=tmp_path,
                backend=fb_non_stream,
                geoip_transport=tz_t,
                on_delta=None,
            )
        assert exc_non_stream.value.exit_code == 1
        assert exc_non_stream.value.code == "RESPONSE_TIMEOUT"
        assert fb_non_stream.shutdown_idle_calls == 0
        assert fb_ok.calls[0]["headed"] is True
        assert fb_ok.calls[0]["webrtc_js_patch"] is False
        assert fb_ok.calls[0]["keep_alive"] is True
        assert active_slot_count(pdir, 3) == 0

        # When keep_alive=False, shutdown_if_idle IS called and headed=False overrides headed_default
        cfg.browser.keep_alive = False
        cfg.browser.webrtc_js_patch = True
        fb_nokeep = FakeBackend(chunks=["ok"])
        execute_ask(
            cfg,
            prompt_arg="hello",
            cwd=tmp_path,
            headed=False,
            backend=fb_nokeep,
            geoip_transport=tz_t,
        )
        assert fb_nokeep.shutdown_idle_calls == 1
        assert fb_nokeep.calls[0]["headed"] is False
        assert fb_nokeep.calls[0]["webrtc_js_patch"] is True
        assert fb_nokeep.calls[0]["keep_alive"] is False
    finally:
        stop.set()
        t.join(timeout=1.0)


def test_execute_status_returns_profile_state(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    port, t, stop = _start_socks5_ok()
    try:
        paid_dir = tmp_path / "data" / "profiles" / "paid"
        cfg = Config(
            default_profile="paid-1",
            profiles={"paid-1": ProfileConfig(type="paid", max_concurrency=2, user_data_dir=str(paid_dir))},
        )
        cfg.proxy.url = f"socks5://127.0.0.1:{port}"
        cfg.pacing.min_delay_s = 0.0
        cfg.mcp.enabled = False
        tz_t = httpx.MockTransport(
            lambda req: httpx.Response(200, json={"ip": "5.6.7.8", "timezone": "America/New_York"})
        )
        fb = FakeBackend(authenticated=True)
        st = execute_status(cfg, backend=fb, geoip_transport=tz_t)
        assert st.profile == "paid-1"
        assert st.profile_type == "paid"
        assert st.proxy_url == cfg.proxy.url
        assert st.timezone == "America/New_York"
        assert st.detected_timezone == "America/New_York"
        assert st.authenticated is True
        assert st.active_slots == 0
        assert st.max_concurrency == 2
    finally:
        stop.set()
        t.join(timeout=1.0)


def test_execute_ask_enforces_pacing_daily_cap_without_halting(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    port, t, stop = _start_socks5_ok()
    try:
        pdir = tmp_path / "data" / "profiles" / "paced"
        cfg = Config(
            default_profile="paced",
            profiles={"paced": ProfileConfig(type="paid", user_data_dir=str(pdir))},
        )
        cfg.proxy.url = f"socks5://127.0.0.1:{port}"
        cfg.pacing.min_delay_s = 0.0
        cfg.pacing.daily_cap = 1
        cfg.mcp.enabled = False
        tz_t = httpx.MockTransport(
            lambda req: httpx.Response(200, json={"ip": "1.2.3.4", "timezone": "America/New_York"})
        )

        fb = FakeBackend(chunks=["ok"])
        res = execute_ask(cfg, prompt_arg="first", cwd=tmp_path, backend=fb, geoip_transport=tz_t)
        assert res.response == "ok"
        assert len(fb.calls) == 1

        # Second call hits daily cap -> RATE_LIMITED (exit 6), backend not invoked, profile NOT halted
        with pytest.raises(GemdelegateError) as exc_info:
            execute_ask(cfg, prompt_arg="second", cwd=tmp_path, backend=fb, geoip_transport=tz_t)
        assert exc_info.value.code == "RATE_LIMITED"
        assert exc_info.value.exit_code == EXIT_RATE_LIMITED
        assert len(fb.calls) == 1
        assert read_halt_state(pdir) is None
    finally:
        stop.set()
        t.join(timeout=1.0)


def test_execute_ask_mcp_pull_mode_reported_and_unreported(monkeypatch, tmp_path):
    import re

    from gemdelegate.task_queue import report_task_done

    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    port, t, stop = _start_socks5_ok()
    try:
        pdir = tmp_path / "data" / "profiles" / "mcp1"
        cfg = Config(
            default_profile="mcp1",
            profiles={"mcp1": ProfileConfig(type="paid", user_data_dir=str(pdir))},
        )
        cfg.proxy.url = f"socks5://127.0.0.1:{port}"
        cfg.pacing.min_delay_s = 0.0
        tz_t = httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"ip": "1.2.3.4", "timezone": "America/New_York"})
        )
        hub_ok = httpx.MockTransport(lambda _req: httpx.Response(200, json={"status": "ok"}))

        def _simulate_gemini_report(wakeup_prompt: str) -> None:
            m = re.search(r'task_id="([^"]+)"', wakeup_prompt)
            assert m is not None
            report_task_done(
                m.group(1),
                outcome="completed",
                summary="Done via MCP",
                changed_files=["a.py"],
                commands_run=["pytest"],
            )

        fb_reported = FakeBackend(chunks=["DOM chatter"], on_ask=_simulate_gemini_report)
        res = execute_ask(
            cfg,
            prompt_arg="Implement feature",
            cwd=tmp_path,
            backend=fb_reported,
            geoip_transport=tz_t,
            hub_transport=hub_ok,
        )
        assert res.status == "ok"
        assert res.outcome == "completed"
        assert res.task_id is not None
        assert res.summary == "Done via MCP"
        assert res.response == "Done via MCP"
        assert res.changed_files == ("a.py",)
        assert res.commands_run == ("pytest",)
        assert res.untrusted is True
        sent_prompt = fb_reported.calls[0]["prompt"]
        assert "@Gembridge" in sent_prompt
        assert "Implement feature" in sent_prompt
        assert "Workspace:" in sent_prompt
        assert "@running-gembridge-tasks" in sent_prompt
        assert "gmd__get_pending_task" not in sent_prompt

        # DOM settles without calling report_task_done -> completed_unreported
        fb_unreported = FakeBackend(chunks=["Fallback DOM answer"])
        res_un = execute_ask(
            cfg,
            prompt_arg="Just explain",
            cwd=tmp_path,
            backend=fb_unreported,
            geoip_transport=tz_t,
            hub_transport=hub_ok,
        )
        assert res_un.status == "completed_unreported"
        assert res_un.outcome == "completed"
        assert res_un.task_id is not None
        assert res_un.summary == "Fallback DOM answer"
        assert res_un.untrusted is True
    finally:
        stop.set()
        t.join(timeout=1.0)


def test_execute_ask_mcp_unavailable_and_allow_dom_fallback_safety(monkeypatch, tmp_path):
    from gemdelegate.errors import EXIT_NEEDS_HUMAN, EXIT_NETWORK

    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    port, t, stop = _start_socks5_ok()
    try:
        pdir = tmp_path / "data" / "profiles" / "mcp2"
        cfg = Config(
            default_profile="mcp2",
            profiles={"mcp2": ProfileConfig(type="paid", user_data_dir=str(pdir))},
        )
        cfg.proxy.url = f"socks5://127.0.0.1:{port}"
        cfg.pacing.min_delay_s = 0.0
        tz_t = httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"ip": "1.2.3.4", "timezone": "America/New_York"})
        )
        hub_down = httpx.MockTransport(lambda _req: httpx.Response(503, text="down"))

        # Without --allow-dom-fallback -> MCP_UNAVAILABLE (exit 3)
        fb = FakeBackend(chunks=["unused"])
        with pytest.raises(GemdelegateError) as exc_unavail:
            execute_ask(
                cfg,
                prompt_arg="hello",
                cwd=tmp_path,
                backend=fb,
                geoip_transport=tz_t,
                hub_transport=hub_down,
            )
        assert exc_unavail.value.code == "MCP_UNAVAILABLE"
        assert exc_unavail.value.exit_code == EXIT_NETWORK
        assert len(fb.calls) == 0

        # With --allow-dom-fallback -> falls back to direct DOM prompt
        res_fb = execute_ask(
            cfg,
            prompt_arg="hello",
            cwd=tmp_path,
            allow_dom_fallback=True,
            backend=fb,
            geoip_transport=tz_t,
            hub_transport=hub_down,
        )
        assert res_fb.status == "ok"
        assert res_fb.task_id is None
        assert res_fb.response == "unused"
        assert "@Gemdelegate" in fb.calls[0]["prompt"]

        # --allow-dom-fallback MUST NEVER swallow NEEDS_HUMAN or RATE_LIMITED
        hub_ok = httpx.MockTransport(lambda _req: httpx.Response(200, json={"status": "ok"}))
        fb_human = FakeBackend(
            fail_before_stream=GemdelegateError("VERIFICATION_REQUIRED", "captcha", "resolve manually")
        )
        with pytest.raises(GemdelegateError) as exc_human:
            execute_ask(
                cfg,
                prompt_arg="hello",
                cwd=tmp_path,
                allow_dom_fallback=True,
                backend=fb_human,
                geoip_transport=tz_t,
                hub_transport=hub_ok,
            )
        assert exc_human.value.code == "VERIFICATION_REQUIRED"
        assert exc_human.value.exit_code == EXIT_NEEDS_HUMAN
        assert read_halt_state(pdir) is not None

        # Clear halt and verify RATE_LIMITED is never swallowed either
        (pdir / ".halted.json").unlink()
        fb_rl = FakeBackend(fail_before_stream=GemdelegateError("RATE_LIMITED", "429", "wait"))
        with pytest.raises(GemdelegateError) as exc_rl:
            execute_ask(
                cfg,
                prompt_arg="hello",
                cwd=tmp_path,
                allow_dom_fallback=True,
                backend=fb_rl,
                geoip_transport=tz_t,
                hub_transport=hub_ok,
            )
        assert exc_rl.value.code == "RATE_LIMITED"
        assert exc_rl.value.exit_code == EXIT_RATE_LIMITED
    finally:
        stop.set()
        t.join(timeout=1.0)


def test_execute_ask_inline_large_prompt(monkeypatch, tmp_path):
    import re

    from gemdelegate.task_queue import report_task_done

    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    port, t, stop = _start_socks5_ok()
    try:
        pdir = tmp_path / "data" / "profiles" / "mcp3"
        cfg = Config(
            default_profile="mcp3",
            profiles={"mcp3": ProfileConfig(type="paid", user_data_dir=str(pdir))},
        )
        cfg.proxy.url = f"socks5://127.0.0.1:{port}"
        cfg.pacing.min_delay_s = 0.0
        tz_t = httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"ip": "1.2.3.4", "timezone": "America/New_York"})
        )
        hub_ok = httpx.MockTransport(lambda _req: httpx.Response(200, json={"status": "ok"}))

        def _auto_report(sent: str) -> None:
            m = re.search(r'task_id="([^"]+)"', sent)
            assert m is not None
            report_task_done(m.group(1), outcome="completed", summary="ok")

        # Inline mode accepts >44 KB prompt without hitting any MCP pull cap
        big_prompt = "x" * 45_000
        fb_big = FakeBackend(chunks=["DOM"], on_ask=_auto_report)
        res_big = execute_ask(
            cfg,
            prompt_arg=big_prompt,
            cwd=tmp_path,
            backend=fb_big,
            geoip_transport=tz_t,
            hub_transport=hub_ok,
        )
        assert res_big.status == "ok"
        assert big_prompt in fb_big.calls[0]["prompt"]
        assert "gmd__get_pending_task" not in fb_big.calls[0]["prompt"]
    finally:
        stop.set()
        t.join(timeout=1.0)


def test_execute_ask_emits_task_id_in_on_start_and_on_task_for_retries(tmp_path, monkeypatch) -> None:
    from gemdelegate.acceptance import AcceptanceCommandResult, AcceptanceRunResult
    from gemdelegate.backend import AskResponse, FakeBackend
    from gemdelegate.config import Config, ProfileConfig
    from gemdelegate.runner import execute_ask
    from gemdelegate.task_queue import report_task_done

    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr("gemdelegate.runner.verify_proxy_running", lambda *a, **kw: None)

    cfg = Config(default_profile="work", profiles={"work": ProfileConfig(type="paid", default_model="Neon")})
    cfg.mcp.enabled = True
    cfg.pacing.min_delay_s = 0.0

    started: list[tuple[str | None, str, str, str | None, str | None]] = []
    retry_tasks: list[tuple[str, int]] = []
    acc_calls = {"n": 0}

    def _fake_acceptance(*args, **kwargs):
        acc_calls["n"] += 1
        passed = acc_calls["n"] >= 2
        return AcceptanceRunResult(
            passed=passed,
            results=[
                AcceptanceCommandResult(
                    command="pytest",
                    exit_code=0 if passed else 1,
                    stdout="",
                    stderr="" if passed else "failed",
                    timed_out=False,
                    duration_s=0.1,
                )
            ],
        )

    monkeypatch.setattr("gemdelegate.runner.run_acceptance_commands", _fake_acceptance)

    class _ReportingBackend(FakeBackend):
        async def ask(self, **kwargs):
            tid = kwargs.get("task_id")
            if tid:
                report_task_done(tid, outcome="completed", summary="ok")
            return AskResponse(response="ok", model="Neon", chat_url="https://gemini.google.com/app/c1")

    res = execute_ask(
        cfg,
        prompt_arg="do work",
        backend=_ReportingBackend(),
        geoip_transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"ip": "1.2.3.4", "timezone": "America/New_York"})
        ),
        hub_transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True})),
        acceptance=["pytest"],
        acceptance_retries=1,
        on_start=lambda m, p, pt, rp, tid: started.append((m, p, pt, rp, tid)),
        on_task=lambda tid, att: retry_tasks.append((tid, att)),
    )
    assert len(started) == 1
    assert started[0][4] is not None
    assert len(retry_tasks) == 1
    assert retry_tasks[0][1] == 1
    assert retry_tasks[0][0] != started[0][4]
    assert res.task_id == retry_tasks[0][0]


def test_signal_terminated_cancels_active_task_and_releases_slot(tmp_path, monkeypatch) -> None:
    import signal

    from gemdelegate.backend import FakeBackend
    from gemdelegate.config import Config, ProfileConfig
    from gemdelegate.errors import SignalTerminated
    from gemdelegate.locking import active_slot_count
    from gemdelegate.runner import execute_ask
    from gemdelegate.task_queue import get_task

    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr("gemdelegate.runner.verify_proxy_running", lambda *a, **kw: None)

    cfg = Config(default_profile="work", profiles={"work": ProfileConfig(type="paid", default_model="Neon")})
    cfg.mcp.enabled = True
    cfg.pacing.min_delay_s = 0.0
    captured_tid: list[str] = []

    class _InterruptBackend(FakeBackend):
        async def ask(self, **kwargs):
            captured_tid.append(kwargs["task_id"])
            raise SignalTerminated(signal.SIGTERM)

    with pytest.raises(SignalTerminated) as exc_info:
        execute_ask(
            cfg,
            prompt_arg="hello",
            backend=_InterruptBackend(),
            geoip_transport=httpx.MockTransport(
                lambda r: httpx.Response(200, json={"ip": "1.2.3.4", "timezone": "America/New_York"})
            ),
            hub_transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True})),
        )
    assert exc_info.value.exit_code == 143
    rec = get_task(captured_tid[0])
    assert rec is not None
    assert rec.status == "cancelled"
    assert rec.cancel_reason == "signal"
    assert active_slot_count(tmp_path / "data" / "profiles" / "work", 1) == 0


def test_signal_on_already_reported_task_does_not_mask_exit(tmp_path, monkeypatch) -> None:
    import signal

    from gemdelegate.backend import FakeBackend
    from gemdelegate.config import Config, ProfileConfig
    from gemdelegate.errors import SignalTerminated
    from gemdelegate.runner import execute_ask
    from gemdelegate.task_queue import report_task_done

    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr("gemdelegate.runner.verify_proxy_running", lambda *a, **kw: None)

    cfg = Config(default_profile="work", profiles={"work": ProfileConfig(type="paid", default_model="Neon")})
    cfg.mcp.enabled = True
    cfg.pacing.min_delay_s = 0.0

    class _ReportedThenKilled(FakeBackend):
        async def ask(self, **kwargs):
            report_task_done(kwargs["task_id"], outcome="completed", summary="done")
            raise SignalTerminated(signal.SIGTERM)

    with pytest.raises(SignalTerminated):
        execute_ask(
            cfg,
            prompt_arg="hello",
            backend=_ReportedThenKilled(),
            geoip_transport=httpx.MockTransport(
                lambda r: httpx.Response(200, json={"ip": "1.2.3.4", "timezone": "America/New_York"})
            ),
            hub_transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True})),
        )


def test_signal_guard_noop_in_worker_thread() -> None:
    import threading

    from gemdelegate.runner import _signal_guard

    errors: list[BaseException] = []

    def _worker() -> None:
        try:
            with _signal_guard():
                pass
        except BaseException as exc:
            errors.append(exc)

    t = threading.Thread(target=_worker)
    t.start()
    t.join()
    assert errors == []


def test_resolve_task_ttl_s_clamps_to_timeout_plus_60_and_honors_override() -> None:
    from gemdelegate.runner import resolve_task_ttl_s

    assert resolve_task_ttl_s(1800, 300.0) == 1800
    assert resolve_task_ttl_s(1800, 1800.0) == 1860
    assert resolve_task_ttl_s(1800, 2100.2) == 2161
    assert resolve_task_ttl_s(1800, 2100.0, cli_task_ttl_s=900) == 900


@pytest.mark.parametrize("bad_timeout", [0.0, -5.0, float("nan"), float("inf")])
def test_execute_ask_rejects_invalid_timeout(tmp_path, monkeypatch, bad_timeout) -> None:
    from gemdelegate.config import Config, ProfileConfig
    from gemdelegate.errors import GemdelegateError
    from gemdelegate.runner import execute_ask

    cfg = Config(default_profile="work", profiles={"work": ProfileConfig(type="paid")})
    with pytest.raises(GemdelegateError) as exc:
        execute_ask(cfg, prompt_arg="hi", timeout_s=bad_timeout)
    assert exc.value.code == "INVALID_INPUT"


def test_execute_ask_rejects_non_positive_task_ttl(tmp_path, monkeypatch) -> None:
    from gemdelegate.config import Config, ProfileConfig
    from gemdelegate.errors import GemdelegateError
    from gemdelegate.runner import execute_ask

    cfg = Config(default_profile="work", profiles={"work": ProfileConfig(type="paid")})
    with pytest.raises(GemdelegateError) as exc:
        execute_ask(cfg, prompt_arg="hi", task_ttl_s=0)
    assert exc.value.code == "INVALID_INPUT"


def test_execute_ask_skill_footer_ui_mode_and_timeout_marks_failed(monkeypatch, tmp_path) -> None:
    import re

    from gemdelegate.session import load_session
    from gemdelegate.task_queue import get_task, report_task_done

    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    port, t, stop = _start_socks5_ok()
    try:
        pdir = tmp_path / "data" / "profiles" / "mcp4"
        cfg = Config(
            default_profile="mcp4",
            profiles={"mcp4": ProfileConfig(type="paid", user_data_dir=str(pdir))},
        )
        cfg.proxy.url = f"socks5://127.0.0.1:{port}"
        cfg.pacing.min_delay_s = 0.0
        tz_t = httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"ip": "1.2.3.4", "timezone": "America/New_York"})
        )
        hub_ok = httpx.MockTransport(lambda _req: httpx.Response(200, json={"status": "ok"}))

        def _auto_report(sent: str) -> None:
            m = re.search(r'task_id="([^"]+)"', sent)
            assert m is not None
            report_task_done(m.group(1), outcome="completed", summary="ok")

        # 1. Initial turn appends @running-gembridge-tasks skill, forwards ui_mode="chat"
        fb = FakeBackend(chunks=["DOM"], on_ask=_auto_report)
        res = execute_ask(
            cfg,
            prompt_arg="Initial task",
            cwd=tmp_path,
            ui_mode="chat",
            backend=fb,
            geoip_transport=tz_t,
            hub_transport=hub_ok,
        )
        assert res.status == "ok"
        assert fb.calls[0]["ui_mode"] == "chat"
        assert "@running-gembridge-tasks" in fb.calls[0]["prompt"]
        assert "files_search_batch" not in fb.calls[0]["prompt"]
        assert "No human approvals are needed." not in fb.calls[0]["prompt"]

        saved = load_session("mcp4", str(tmp_path))
        assert saved is not None
        assert saved.ui_mode == "chat"

        # 2. --continue without ui_mode reuses saved.ui_mode="chat" and keeps @running-gembridge-tasks
        fb2 = FakeBackend(chunks=["DOM"], on_ask=_auto_report)
        execute_ask(
            cfg,
            prompt_arg="Follow up",
            cwd=tmp_path,
            continue_session=True,
            backend=fb2,
            geoip_transport=tz_t,
            hub_transport=hub_ok,
        )
        assert fb2.calls[0]["ui_mode"] == "chat"
        assert "@running-gembridge-tasks" in fb2.calls[0]["prompt"]
        assert "files_search_batch" not in fb2.calls[0]["prompt"]

        # 3. RESPONSE_TIMEOUT marks task failed
        captured_tid: list[str] = []

        def _capture_tid(sent: str) -> None:
            m = re.search(r'task_id="([^"]+)"', sent)
            assert m is not None
            captured_tid.append(m.group(1))

        fb_to = FakeBackend(
            chunks=[],
            on_ask=_capture_tid,
            fail_after_chunks=GemdelegateError("RESPONSE_TIMEOUT", "timed out", "increase --timeout"),
        )
        with pytest.raises(GemdelegateError) as exc_to:
            execute_ask(
                cfg,
                prompt_arg="Slow task",
                cwd=tmp_path,
                backend=fb_to,
                geoip_transport=tz_t,
                hub_transport=hub_ok,
            )
        assert exc_to.value.code == "RESPONSE_TIMEOUT"
        rec = get_task(captured_tid[0])
        assert rec is not None
        assert rec.status == "failed"
        assert rec.fail_reason == "inactivity timeout"

        # 4. _check_progress_activity, _on_dom_activity throttling (low monotonic clock), and timeout race
        progress_events: list[tuple[str, float, str, int | None]] = []
        touch_calls: list[str] = []
        mono_t = [5.0]  # low monotonic clock (< 30.0) to verify first delta touches immediately

        monkeypatch.setattr("gemdelegate.runner.time.monotonic", lambda: mono_t[0])
        orig_touch = __import__("gemdelegate.task_queue", fromlist=["touch_task_activity"]).touch_task_activity

        def _spy_touch(tid: str, **kw):
            touch_calls.append(tid)
            return orig_touch(tid, **kw)

        monkeypatch.setattr("gemdelegate.runner.touch_task_activity", _spy_touch)

        class _CallbackBackend(FakeBackend):
            async def ask(self, **kwargs):
                tid = kwargs["task_id"]
                assert tid is not None
                on_act = kwargs["on_activity_check"]
                on_dom = kwargs["on_dom_activity"]
                assert on_act is not None and on_dom is not None

                # First DOM delta at t=5.0 touches immediately
                on_dom()
                # Second DOM delta at t=15.0 is throttled (< 30s)
                mono_t[0] = 15.0
                on_dom()
                # Third DOM delta at t=40.0 touches again (>= 30s)
                mono_t[0] = 40.0
                on_dom()

                # Progress report triggers on_activity_check -> on_progress callback
                from gemdelegate.task_queue import report_task_progress

                assert on_act() is False
                report_task_progress(
                    tid, progress_percent=50.0, status_summary="Halfway", estimated_remaining_seconds=60
                )
                assert on_act() is True
                assert on_act() is False  # already seen

                # Simulate race: task reported done just before RESPONSE_TIMEOUT is raised
                report_task_done(tid, outcome="completed", summary="raced done")
                raise GemdelegateError("RESPONSE_TIMEOUT", "raced timeout", "retry")

        with pytest.raises(GemdelegateError) as exc_race:
            execute_ask(
                cfg,
                prompt_arg="Callback test",
                cwd=tmp_path,
                backend=_CallbackBackend(),
                geoip_transport=tz_t,
                hub_transport=hub_ok,
                on_progress=lambda tid, pct, summ, eta: progress_events.append((tid, pct, summ, eta)),
            )
        assert exc_race.value.code == "RESPONSE_TIMEOUT"
        assert len(touch_calls) == 2
        assert len(progress_events) == 1
        assert progress_events[0][1:] == (50.0, "Halfway", 60)
    finally:
        stop.set()
        t.join(timeout=1.0)


def test_resolve_model_and_thinking_level_for_chat_and_task() -> None:
    from gemdelegate.config import Config, ProfileConfig
    from gemdelegate.runner import resolve_model, resolve_thinking_level

    cfg = Config()
    free_p = ProfileConfig(type="free")
    paid_p = ProfileConfig(type="paid")
    paid_custom = ProfileConfig(type="paid", default_model="4 Hydrogen", default_thinking_level="high")

    # Free + Chat: model is fixed to Auto -> skip selection (None), no thinking level
    assert resolve_model(None, free_p, env={}, ui_mode="chat") is None
    assert resolve_model("Neon", free_p, env={}, ui_mode="chat") is None
    assert resolve_thinking_level("high", free_p, cfg, ui_mode="chat") is None

    # Free + Task: unchanged default Hydrogen, no thinking level
    assert resolve_model(None, free_p, env={}, ui_mode="task") == "Hydrogen"
    assert resolve_thinking_level("high", free_p, cfg, ui_mode="task") is None

    # Paid + Chat: default Neon + Medium thinking level, overridable by profile and CLI
    assert resolve_model(None, paid_p, env={}, ui_mode="chat") == "Neon"
    assert resolve_thinking_level(None, paid_p, cfg, ui_mode="chat") == "medium"
    assert resolve_model(None, paid_custom, env={}, ui_mode="chat") == "4 Hydrogen"
    assert resolve_thinking_level(None, paid_custom, cfg, ui_mode="chat") == "high"
    assert resolve_thinking_level("low", paid_custom, cfg, ui_mode="chat") == "low"

    # Paid + Task: unchanged default Neon, Hydrogen; no thinking level
    assert resolve_model(None, paid_p, env={}, ui_mode="task") == "Neon, Hydrogen"
    assert resolve_thinking_level("low", paid_p, cfg, ui_mode="task") is None


def test_select_thinking_level_already_selected_and_submenu() -> None:
    import asyncio

    from gemdelegate.model_match import select_thinking_level

    class _FakeBtn:
        def __init__(self, text: str, aria: str = "") -> None:
            self.text = text
            self.aria = aria
            self.clicks = 0

        async def inner_text(self) -> str:
            return self.text

        async def get_attribute(self, name: str) -> str:
            return self.aria if name == "aria-label" else ""

        async def is_visible(self) -> bool:
            return True

    class _FakeLoc:
        def __init__(self, items: list[_FakeBtn]) -> None:
            self._items = items

        async def count(self) -> int:
            return len(self._items)

        def nth(self, idx: int) -> _FakeBtn:
            return self._items[idx]

    class _FakePage:
        def __init__(self, options: list[_FakeBtn]) -> None:
            self._options = options

        def locator(self, _sel: str) -> _FakeLoc:
            return _FakeLoc(self._options)

    # 1. Already Medium -> no click
    picker_med = _FakeBtn("Neon\nMedium", "Open mode picker, currently Neon Medium")
    clicked: list[str] = []

    async def _first_vis_already(_page, sels, timeout_ms=0):
        return picker_med if "picker" in sels else None

    async def _click(el):
        clicked.append(el.text)

    async def _enabled(_el):
        return True

    asyncio.run(
        select_thinking_level(
            _FakePage([]),
            "medium",
            picker_selectors=("picker",),
            trigger_selectors=("trigger",),
            option_selectors=("opt",),
            first_visible=_first_vis_already,
            click_and_pace=_click,
            is_option_enabled=_enabled,
        )
    )
    assert clicked == []

    # 2. Currently Low -> opens picker, clicks Thinking level, clicks Medium, updates picker
    picker_low = _FakeBtn("Neon\nLow", "Open mode picker, currently Neon Low")
    trigger = _FakeBtn("Thinking level")
    opt_low = _FakeBtn("Low\nFast and efficient")
    opt_med = _FakeBtn("Medium\nBalanced depth")
    opt_high = _FakeBtn("High\nExtra thorough")

    async def _first_vis_switch(_page, sels, timeout_ms=0):
        if "picker" in sels:
            return picker_low
        if "trigger" in sels:
            return trigger
        return opt_med

    async def _click_switch(el):
        clicked.append(el.text.splitlines()[0])
        if el is opt_med:
            picker_low.text = "Neon\nMedium"
            picker_low.aria = "Open mode picker, currently Neon Medium"

    asyncio.run(
        select_thinking_level(
            _FakePage([opt_low, opt_med, opt_high]),
            "medium",
            picker_selectors=("picker",),
            trigger_selectors=("trigger",),
            option_selectors=("opt",),
            first_visible=_first_vis_switch,
            click_and_pace=_click_switch,
            is_option_enabled=_enabled,
        )
    )
    assert clicked == ["Neon", "Thinking level", "Medium"]


def test_execute_ask_persists_chat_url_and_retries_with_continue_on_transient_error(
    monkeypatch, tmp_path
) -> None:
    import re

    from gemdelegate.backend import AskResponse
    from gemdelegate.session import load_session
    from gemdelegate.task_queue import get_task, report_task_done

    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    port, t, stop = _start_socks5_ok()
    try:
        pdir = tmp_path / "data" / "profiles" / "retry1"
        cfg = Config(
            default_profile="retry1",
            profiles={"retry1": ProfileConfig(type="paid", user_data_dir=str(pdir))},
        )
        cfg.proxy.url = f"socks5://127.0.0.1:{port}"
        cfg.pacing.min_delay_s = 0.0
        tz_t = httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"ip": "1.2.3.4", "timezone": "America/New_York"})
        )
        hub_ok = httpx.MockTransport(lambda _req: httpx.Response(200, json={"status": "ok"}))

        captured_tids: list[str] = []

        class _FlakyBackend(FakeBackend):
            async def ask(self, **kwargs):
                self.calls.append(kwargs)
                if kwargs.get("on_chat_url") is not None:
                    kwargs["on_chat_url"]("https://gemini.google.com/app/persist123")
                m = re.search(r'task_id="([^"]+)"', kwargs["prompt"])
                assert m is not None
                captured_tids.append(m.group(1))
                if len(self.calls) == 1:
                    raise GemdelegateError("TRANSIENT_UI_ERROR", "Gemini can't respond right now.", "retry")
                report_task_done(m.group(1), outcome="completed", summary="recovered via continue")
                return AskResponse(
                    response="recovered via continue",
                    model=kwargs.get("model"),
                    chat_url="https://gemini.google.com/app/persist123",
                )

        fb = _FlakyBackend()
        res = execute_ask(
            cfg,
            prompt_arg="Run analysis",
            cwd=tmp_path,
            backend=fb,
            geoip_transport=tz_t,
            hub_transport=hub_ok,
        )
        assert res.status == "ok"
        assert res.summary == "recovered via continue"
        assert len(fb.calls) == 2
        # Attempt 1 was initial turn; attempt 2 retried in the SAME chat_url with --continue semantics
        assert fb.calls[0]["is_continuation"] is False
        assert "@running-gembridge-tasks" in fb.calls[0]["prompt"]
        assert fb.calls[1]["is_continuation"] is True
        assert fb.calls[1]["chat_url"] == "https://gemini.google.com/app/persist123"
        assert "@running-gembridge-tasks" in fb.calls[1]["prompt"]
        assert "@Gembridge" not in fb.calls[1]["prompt"]
        # Attempt 2 reopens and watches the same task_id instead of abandoning it as failed
        assert captured_tids[1] == captured_tids[0]
        assert fb.calls[1]["watch_existing"] is True
        rec0 = get_task(captured_tids[0])
        assert rec0 is not None and rec0.status == "reported"
        saved = load_session("retry1", str(tmp_path))
        assert saved is not None and saved.chat_url == "https://gemini.google.com/app/persist123"

        # With transient_retries=1, inactivity RESPONSE_TIMEOUT retries with --continue
        class _TimeoutOnceBackend(FakeBackend):
            async def ask(self, **kwargs):
                self.calls.append(kwargs)
                if kwargs.get("on_chat_url") is not None:
                    kwargs["on_chat_url"]("https://gemini.google.com/app/timeout_retry1")
                m = re.search(r'task_id="([^"]+)"', kwargs["prompt"])
                assert m is not None
                if len(self.calls) == 1:
                    raise GemdelegateError("RESPONSE_TIMEOUT", "Gemini response timed out after 900s", "increase")
                report_task_done(m.group(1), outcome="completed", summary="recovered after timeout")
                return AskResponse(
                    response="recovered after timeout",
                    model=kwargs.get("model"),
                    chat_url="https://gemini.google.com/app/timeout_retry1",
                )

        fb_to = _TimeoutOnceBackend()
        res_to = execute_ask(
            cfg,
            prompt_arg="Long job",
            cwd=tmp_path,
            backend=fb_to,
            geoip_transport=tz_t,
            hub_transport=hub_ok,
        )
        assert res_to.status == "ok" and res_to.summary == "recovered after timeout"
        assert len(fb_to.calls) == 2 and fb_to.calls[1]["is_continuation"] is True

        # Hard-ceiling RESPONSE_TIMEOUT (max_task_duration_s) must NOT retry even with transient_retries=1
        fb_hard = FakeBackend(
            chunks=[],
            chat_url="https://gemini.google.com/app/hard_ceiling",
            fail_after_chunks=GemdelegateError(
                "RESPONSE_TIMEOUT",
                "Gemini response exceeded hard ceiling max_task_duration_s=60.0s",
                "increase limits.max_task_duration_s",
            ),
        )
        with pytest.raises(GemdelegateError) as exc_hard:
            execute_ask(
                cfg,
                prompt_arg="Hard ceiling",
                cwd=tmp_path,
                backend=fb_hard,
                geoip_transport=tz_t,
                hub_transport=hub_ok,
            )
        assert exc_hard.value.code == "RESPONSE_TIMEOUT"
        assert len(fb_hard.calls) == 1

        # With transient_retries=0, does not retry, but chat_url is still persisted for manual --continue
        cfg.limits.transient_retries = 0
        fb_no_retry = FakeBackend(
            chunks=[],
            chat_url="https://gemini.google.com/app/saved_on_timeout",
            fail_after_chunks=GemdelegateError("RESPONSE_TIMEOUT", "timed out", "increase --timeout"),
        )
        with pytest.raises(GemdelegateError) as exc_nr:
            execute_ask(
                cfg,
                prompt_arg="Slow",
                cwd=tmp_path,
                backend=fb_no_retry,
                geoip_transport=tz_t,
                hub_transport=hub_ok,
            )
        assert exc_nr.value.code == "RESPONSE_TIMEOUT"
        assert len(fb_no_retry.calls) == 1
        saved2 = load_session("retry1", str(tmp_path))
        assert saved2 is not None and saved2.chat_url == "https://gemini.google.com/app/saved_on_timeout"
    finally:
        stop.set()
        t.join(timeout=2)
