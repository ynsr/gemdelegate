"""Tests for session URL streaming, watch-first resume, tab-loss recovery, and default streaming watcher."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from typing import Any

import pytest

from gemdelegate.backend import AskResponse, FakeBackend, PlaywrightBackend, _is_target_closed_error
from gemdelegate.config import Config, ProfileConfig
from gemdelegate.errors import GemdelegateError
from gemdelegate.model_match import ReplyStability
from gemdelegate.output import emit_stream_session
from gemdelegate.runner import execute_ask
from gemdelegate.task_queue import enqueue_task, fail_task, reopen_task, report_task_done


def test_reopen_task_transitions_and_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path))
    assert reopen_task("nonexistent-id") is None

    rec = enqueue_task("do work", repo_path=None, workspace_roots={}, ttl_s=100, now=1000.0)
    fail_task(rec.task_id, reason="transient UI error", now=1010.0)
    reopened = reopen_task(rec.task_id, ttl_s=7200, now=1050.0)
    assert reopened is not None
    assert reopened.status == "pending"
    assert reopened.fail_reason == ""
    assert reopened.expires_at == 1050.0 + 7200

    report_task_done(rec.task_id, summary="all done", outcome="completed", now=1060.0)
    already_done = reopen_task(rec.task_id, ttl_s=7200, now=1070.0)
    assert already_done is not None
    assert already_done.status == "reported"


def test_emit_stream_session_jsonl_and_text() -> None:
    buf = io.StringIO()
    emit_stream_session("https://gemini.google.com/app/sess123", fmt="jsonl", stdout=buf)
    ev = json.loads(buf.getvalue().strip())
    assert ev["type"] == "session"
    assert ev["chat_url"] == "https://gemini.google.com/app/sess123"
    assert "observed_at" in ev

    buf_text = io.StringIO()
    emit_stream_session("https://gemini.google.com/app/sess123", fmt="text", stdout=buf_text)
    assert buf_text.getvalue() == ""


def test_reply_stability_allow_empty_only_when_idle() -> None:
    st = ReplyStability(required_samples=2, min_interval_s=1.0)
    assert st.observe("", busy=False, now=10.0, allow_empty=False) is False
    assert st.observe("", busy=False, now=12.0, allow_empty=False) is False
    assert st.observe("", busy=True, now=13.0, allow_empty=True) is False
    assert st.observe("", busy=False, now=14.0, allow_empty=True) is False
    assert st.observe("", busy=False, now=15.5, allow_empty=True) is True


def test_is_target_closed_error() -> None:
    class TargetClosedError(Exception):
        pass

    assert _is_target_closed_error(TargetClosedError("closed")) is True
    assert _is_target_closed_error(
        RuntimeError("Locator.count: Target page, context or browser has been closed")
    ) is True
    assert _is_target_closed_error(RuntimeError("some other error")) is False
    assert _is_target_closed_error(GemdelegateError("INTERNAL_ERROR", "target closed")) is False


def test_runner_on_session_and_resume_task_id(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    cfg = Config(default_profile="work", profiles={"work": ProfileConfig(type="paid")})
    monkeypatch.setattr("gemdelegate.runner.check_gembridge_health", lambda *a, **kw: (True, "ok"))
    monkeypatch.setattr("gemdelegate.runner.verify_proxy_running", lambda *a, **kw: None)
    monkeypatch.setattr(
        "gemdelegate.runner.verify_timezone",
        lambda *a, **kw: type("Tz", (), {"active_tz": "America/New_York", "detected_tz": "America/New_York"})(),
    )
    monkeypatch.setattr("gemdelegate.runner.enforce_pacing", lambda *a, **kw: None)
    monkeypatch.setattr("gemdelegate.browser_reaper.spawn_idle_reaper", lambda *a, **kw: None)

    # 1) on_session fires early with continuable chat_url
    rec = enqueue_task("initial task", repo_path=None, workspace_roots={}, ttl_s=7200)
    fail_task(rec.task_id, reason="tab closed")

    seen_sessions: list[str] = []

    def _on_ask(_prompt: str) -> None:
        report_task_done(rec.task_id, summary="finished after resume", outcome="completed")

    be = FakeBackend(chat_url="https://gemini.google.com/app/resume-url", on_ask=_on_ask)
    res = execute_ask(
        cfg,
        prompt_arg="continue",
        chat_url="https://gemini.google.com/app/resume-url",
        continue_session=True,
        resume_task_id=rec.task_id,
        backend=be,
        on_session=seen_sessions.append,
    )
    assert res.status == "ok"
    assert res.summary == "finished after resume"
    assert seen_sessions == ["https://gemini.google.com/app/resume-url"]
    assert len(be.calls) == 1
    assert be.calls[0]["watch_existing"] is True
    assert be.calls[0]["task_id"] == rec.task_id

    # 2) Resuming an already-reported task short-circuits without touching backend
    be2 = FakeBackend(chat_url="https://gemini.google.com/app/resume-url")
    res2 = execute_ask(
        cfg,
        prompt_arg="continue",
        chat_url="https://gemini.google.com/app/resume-url",
        continue_session=True,
        resume_task_id=rec.task_id,
        backend=be2,
    )
    assert res2.status == "ok"
    assert res2.summary == "finished after resume"
    assert be2.calls == []


def _setup_fake_pw_backend(
    monkeypatch: pytest.MonkeyPatch,
    *,
    chat_url: str,
    stop_visible_seq: list[bool],
    read_resp_fn: Any,
    max_tab_recoveries: int = 2,
) -> tuple[PlaywrightBackend, list[Any], list[float]]:
    class _FakeLocator:
        def __init__(self, *, visible: bool = True, fill_log: list[str] | None = None) -> None:
            self._visible = visible
            self._fill_log = fill_log

        @property
        def first(self) -> _FakeLocator:
            return self

        async def wait_for(self, state: str = "visible", timeout: int = 1000) -> None:
            if not self._visible:
                raise RuntimeError("not visible")

        async def is_visible(self) -> bool:
            return self._visible

        async def click(self) -> None:
            return None

        async def fill(self, value: str) -> None:
            if self._fill_log is not None:
                self._fill_log.append(value)

        async def press(self, key: str) -> None:
            return None

        async def get_attribute(self, name: str) -> str | None:
            return "en" if name == "lang" else None

    pages: list[Any] = []
    stop_idx = [0]

    class _FakePage:
        def __init__(self) -> None:
            self.url = "about:blank"
            self.filled: list[str] = []
            self.gotos: list[str] = []
            self.closed = False

        async def goto(self, url: str, **kwargs: Any) -> None:
            self.gotos.append(url)
            self.url = chat_url if url == "https://gemini.google.com/app" else url

        async def close(self) -> None:
            self.closed = True

        def locator(self, sel: str) -> _FakeLocator:
            if sel == "html":
                return _FakeLocator(visible=True)
            if "composer" in sel or "contenteditable" in sel or "textbox" in sel or "rich-textarea" in sel:
                return _FakeLocator(visible=True, fill_log=self.filled)
            if "stop" in sel.lower():
                idx = min(stop_idx[0], len(stop_visible_seq) - 1)
                val = stop_visible_seq[idx]
                stop_idx[0] += 1
                return _FakeLocator(visible=val)
            return _FakeLocator(visible=False)

    class _FakeBrowser:
        contexts: list[Any] = []

        async def close(self) -> None:
            return None

    fake_browser = _FakeBrowser()

    class _FakeChromium:
        executable_path = "/usr/bin/chromium"

        async def connect_over_cdp(self, ws_url: str) -> _FakeBrowser:
            return fake_browser

    class _FakePW:
        chromium = _FakeChromium()

        async def __aenter__(self) -> _FakePW:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

    import playwright.async_api

    monkeypatch.setattr(playwright.async_api, "async_playwright", lambda: _FakePW())
    monkeypatch.setattr("gemdelegate.backend.resolve_browser_binary", lambda *a, **kw: "/usr/bin/chromium")
    monkeypatch.setattr(
        "gemdelegate.backend.ensure_cdp_browser",
        lambda *a, **kw: type("Meta", (), {"ws_url": "ws://127.0.0.1:9222/devtools/browser/1"})(),
    )
    monkeypatch.setattr("gemdelegate.backend.ensure_ui_mode", lambda *a, **kw: asyncio.sleep(0))

    async def _snap(*a: Any, **kw: Any) -> tuple[int, str]:
        return (1, "")

    async def _snap_act(*a: Any, **kw: Any) -> int:
        return 0

    async def _read_act(*a: Any, **kw: Any) -> str:
        return ""

    monkeypatch.setattr("gemdelegate.backend.snapshot_responses", _snap)
    monkeypatch.setattr("gemdelegate.backend.snapshot_activity_containers", _snap_act)
    monkeypatch.setattr("gemdelegate.backend.read_response_activity_fingerprint", _read_act)
    monkeypatch.setattr("gemdelegate.backend.read_new_response", read_resp_fn)

    be = PlaywrightBackend(
        max_tab_recoveries=max_tab_recoveries,
        resume_probe_samples=1,
        resume_probe_interval_s=0.0,
    )

    async def _acquire(*a: Any, **kw: Any) -> tuple[_FakePage, bool]:
        pg = _FakePage()
        pages.append(pg)
        return (pg, False)

    async def _noop(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(be, "_acquire_page", _acquire)
    monkeypatch.setattr(be, "_verify_page_identity", _noop)
    monkeypatch.setattr(be, "_check_page_state", _noop)

    now_box = [100.0]

    def _fake_monotonic() -> float:
        now_box[0] += 2.5
        return now_box[0]

    monkeypatch.setattr("gemdelegate.backend.time.monotonic", _fake_monotonic)
    return be, pages, now_box


def test_watch_existing_streaming_skips_prompt_and_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat_url = "https://gemini.google.com/app/watch-streaming"
    polls = [0]

    async def _read_resp(_page: Any, _sel: Any, _before: int) -> str | None:
        return "Streaming partial..."

    be, pages, _ = _setup_fake_pw_backend(
        monkeypatch,
        chat_url=chat_url,
        stop_visible_seq=[True, True, True],
        read_resp_fn=_read_resp,
    )

    def _on_poll() -> AskResponse | None:
        polls[0] += 1
        if polls[0] >= 2:
            return AskResponse(response="Reported while streaming", model=None, chat_url=chat_url)
        return None

    ans = asyncio.run(
        be.ask(
            prompt="Continue the unfinished job",
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:20170",
            timezone="America/New_York",
            model=None,
            chat_url=chat_url,
            timeout_s=60.0,
            poll_interval_ms=1,
            settle_ms=10,
            headed=True,
            max_concurrency=1,
            on_poll=_on_poll,
            nudge_prompt="Please call gmd__report_task_done",
            nudge_wait_s=30.0,
            is_continuation=True,
            watch_existing=True,
        )
    )
    assert ans.response == "Reported while streaming"
    assert pages[0].filled == []


def test_watch_existing_idle_unreported_sends_nudge_not_full_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat_url = "https://gemini.google.com/app/watch-idle"

    async def _read_resp(_page: Any, _sel: Any, _before: int) -> str | None:
        return "Already finished without calling tool."

    be, pages, _ = _setup_fake_pw_backend(
        monkeypatch,
        chat_url=chat_url,
        stop_visible_seq=[False, False, False],
        read_resp_fn=_read_resp,
    )

    def _on_poll() -> AskResponse | None:
        if pages and pages[0].filled:
            return AskResponse(response="Reported after nudge", model=None, chat_url=chat_url)
        return None

    ans = asyncio.run(
        be.ask(
            prompt="Full continuation prompt that should NOT be sent",
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:20170",
            timezone="America/New_York",
            model=None,
            chat_url=chat_url,
            timeout_s=60.0,
            poll_interval_ms=1,
            settle_ms=10,
            headed=True,
            max_concurrency=1,
            on_poll=_on_poll,
            nudge_prompt="Please call gmd__report_task_done",
            nudge_wait_s=30.0,
            is_continuation=True,
            watch_existing=True,
        )
    )
    assert ans.response == "Reported after nudge"
    assert pages[0].filled == ["Please call gmd__report_task_done"]


def test_in_process_tab_loss_recovery_reopens_tab_without_resubmitting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat_url = "https://gemini.google.com/app/tab-closed-recover"
    calls = [0]

    async def _read_resp(_page: Any, _sel: Any, _before: int) -> str | None:
        calls[0] += 1
        if calls[0] == 1:
            raise RuntimeError("Locator.count: Target page, context or browser has been closed")
        return "Still working..."

    be, pages, _ = _setup_fake_pw_backend(
        monkeypatch,
        chat_url=chat_url,
        stop_visible_seq=[True, True, True],
        read_resp_fn=_read_resp,
        max_tab_recoveries=2,
    )

    def _on_poll() -> AskResponse | None:
        if len(pages) >= 2:
            return AskResponse(response="Done after tab reopen", model=None, chat_url=chat_url)
        return None

    ans = asyncio.run(
        be.ask(
            prompt="Initial prompt",
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:20170",
            timezone="America/New_York",
            model=None,
            chat_url=None,
            timeout_s=60.0,
            poll_interval_ms=1,
            settle_ms=10,
            headed=True,
            max_concurrency=1,
            on_poll=_on_poll,
            nudge_prompt="Please call gmd__report_task_done",
            nudge_wait_s=30.0,
        )
    )
    assert ans.response == "Done after tab reopen"
    assert len(pages) == 2
    assert pages[0].filled == ["Initial prompt"]
    assert pages[1].filled == []
    assert chat_url in pages[1].gotos


def test_in_process_tab_loss_exhausted_raises_transient_ui_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat_url = "https://gemini.google.com/app/tab-closed-fail"

    async def _read_resp(_page: Any, _sel: Any, _before: int) -> str | None:
        raise RuntimeError("Locator.count: Target page, context or browser has been closed")

    be, _pages, _ = _setup_fake_pw_backend(
        monkeypatch,
        chat_url=chat_url,
        stop_visible_seq=[False],
        read_resp_fn=_read_resp,
        max_tab_recoveries=0,
    )

    with pytest.raises(GemdelegateError) as exc_info:
        asyncio.run(
            be.ask(
                prompt="Initial prompt",
                profile_dir=tmp_path,
                proxy_url="socks5://127.0.0.1:20170",
                timezone="America/New_York",
                model=None,
                chat_url=None,
                timeout_s=60.0,
                poll_interval_ms=1,
                settle_ms=10,
                headed=True,
                max_concurrency=1,
                on_poll=lambda: None,
            )
        )
    assert exc_info.value.code == "TRANSIENT_UI_ERROR"


def test_default_streaming_watcher_touches_dom_while_busy_and_nudges_on_empty_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat_url = "https://gemini.google.com/app/empty-busy-nudge"

    async def _read_resp(_page: Any, _sel: Any, _before: int) -> str | None:
        return None

    be, pages, _ = _setup_fake_pw_backend(
        monkeypatch,
        chat_url=chat_url,
        stop_visible_seq=[True, False, False, False, False],
        read_resp_fn=_read_resp,
    )
    dom_touches = [0]

    def _on_poll() -> AskResponse | None:
        if pages and len(pages[0].filled) >= 2:
            return AskResponse(response="Reported after empty-turn nudge", model=None, chat_url=chat_url)
        return None

    ans = asyncio.run(
        be.ask(
            prompt="Run tool-only task",
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:20170",
            timezone="America/New_York",
            model=None,
            chat_url=None,
            timeout_s=60.0,
            poll_interval_ms=1,
            settle_ms=10,
            headed=True,
            max_concurrency=1,
            on_poll=_on_poll,
            on_dom_activity=lambda: dom_touches.__setitem__(0, dom_touches[0] + 1),
            nudge_prompt="Please call gmd__report_task_done",
            nudge_wait_s=30.0,
        )
    )
    assert ans.response == "Reported after empty-turn nudge"
    assert dom_touches[0] >= 1
    assert pages[0].filled == ["Run tool-only task", "Please call gmd__report_task_done"]
