"""Tests for ReplyStability, excerpt_text, deterministic nudge, and completed_unreported (exit 7)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from gemdelegate.backend import AskResponse, FakeBackend, PlaywrightBackend
from gemdelegate.cli import app
from gemdelegate.config import Config, McpConfig, ProfileConfig, save_config
from gemdelegate.errors import EXIT_COMPLETED_UNREPORTED, GemdelegateError
from gemdelegate.model_match import ReplyStability, excerpt_text
from gemdelegate.runner import execute_ask


def test_reply_stability_requires_non_busy_unchanged_samples() -> None:
    st = ReplyStability(required_samples=3, min_interval_s=2.0)

    # Empty or busy never stabilizes
    assert st.observe("", busy=False, now=0.0) is False
    assert st.observe("hello", busy=True, now=1.0) is False

    # First non-empty sample
    assert st.observe("hello", busy=False, now=10.0) is False
    # Too soon (< 2.0s)
    assert st.observe("hello", busy=False, now=11.5) is False
    # Second sample (>= 2.0s)
    assert st.observe("hello", busy=False, now=12.0) is False
    # Text changes -> resets count to 1
    assert st.observe("hello world", busy=False, now=14.0) is False
    assert st.observe("hello world", busy=False, now=16.0) is False
    # Third sample for "hello world" -> stable!
    assert st.observe("hello world", busy=False, now=18.0) is True

    # Busy resets stability
    assert st.observe("hello world", busy=True, now=19.0) is False
    assert st.observe("hello world", busy=False, now=20.0) is False

    # Explicit reset
    st.reset()
    assert st.observe("hello world", busy=False, now=25.0) is False


def test_excerpt_text_trims_and_truncates() -> None:
    assert excerpt_text("  hello\r\nworld  ", max_chars=50) == "hello\nworld"
    long_text = "a" * 2000
    out = excerpt_text(long_text, max_chars=1500)
    assert len(out) <= 1500
    assert out.endswith("...")
    assert excerpt_text("abcdef", max_chars=5) == "ab..."
    assert excerpt_text("abcdef", max_chars=0) == ""


def _make_cfg(tmp_path: Path, *, nudge_enabled: bool = True, nudge_wait_s: float = 30.0) -> Config:
    return Config(
        default_profile="work",
        mcp=McpConfig(enabled=True, nudge_enabled=nudge_enabled, nudge_wait_s=nudge_wait_s),
        profiles={"work": ProfileConfig(type="paid")},
    )


def _mock_hub_ok() -> httpx.MockTransport:
    return httpx.MockTransport(lambda req: httpx.Response(200, json={"status": "ok"}))


def _mock_geoip_ok() -> httpx.MockTransport:
    return httpx.MockTransport(
        lambda req: httpx.Response(200, json={"timezone": {"id": "America/New_York"}, "country_code": "US"})
    )


def test_runner_completed_unreported_populates_reply_excerpt_and_nudge_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr("gemdelegate.runner.verify_proxy_running", lambda *a, **kw: None)
    monkeypatch.setattr("gemdelegate.runner.enforce_pacing", lambda *a, **kw: None)

    cfg = _make_cfg(tmp_path, nudge_enabled=True, nudge_wait_s=12.0)
    backend = FakeBackend(chunks=["Final answer without calling report_task_done."])

    res = execute_ask(
        cfg,
        prompt_arg="do work",
        backend=backend,
        geoip_transport=_mock_geoip_ok(),
        hub_transport=_mock_hub_ok(),
    )
    assert res.status == "completed_unreported"
    assert res.reply_excerpt == "Final answer without calling report_task_done."
    assert backend.calls[0]["nudge_prompt"] is not None
    assert "report_task_done" in backend.calls[0]["nudge_prompt"]
    assert backend.calls[0]["nudge_wait_s"] == 12.0

    # With no_nudge=True, nudge_prompt is None
    backend2 = FakeBackend(chunks=["No nudge reply."])
    res2 = execute_ask(
        cfg,
        prompt_arg="do work",
        no_nudge=True,
        backend=backend2,
        geoip_transport=_mock_geoip_ok(),
        hub_transport=_mock_hub_ok(),
    )
    assert res2.status == "completed_unreported"
    assert res2.reply_excerpt == "No nudge reply."
    assert backend2.calls[0]["nudge_prompt"] is None
    assert backend2.calls[0]["nudge_wait_s"] == 0.0


def test_cli_ask_exits_7_on_completed_unreported_and_supports_no_nudge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    cfg = _make_cfg(tmp_path)
    save_config(cfg)

    seen: dict[str, Any] = {}

    def _fake_execute_ask(cfg_arg: Config, **kwargs: Any) -> Any:
        from gemdelegate.runner import AskResult

        seen.update(kwargs)
        return AskResult(
            response="Unreported DOM reply",
            model="pro",
            profile="work",
            profile_type="paid",
            chat_url="https://gemini.google.com/app/c1",
            repo_path=None,
            elapsed_ms=10,
            completed_at="2026-12-12T00:00:00Z",
            status="completed_unreported",
            outcome="completed",
            task_id="task1234",
            summary="Unreported DOM reply",
            reply_excerpt="Unreported DOM reply",
        )

    monkeypatch.setattr("gemdelegate.cli.execute_ask", _fake_execute_ask)

    runner = CliRunner()
    result = runner.invoke(app, ["ask", "hello", "--no-nudge", "--json"])
    assert result.exit_code == EXIT_COMPLETED_UNREPORTED
    assert seen["no_nudge"] is True
    payload = json.loads(result.stdout)
    assert payload["status"] == "completed_unreported"
    assert payload["reply_excerpt"] == "Unreported DOM reply"


def test_playwright_backend_sends_single_nudge_then_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In MCP pull mode, PlaywrightBackend sends one nudge on reply stability and accepts report_task_done."""

    class _FakeLocator:
        def __init__(self, *, visible: bool = True, text: str = "", fill_log: list[str] | None = None) -> None:
            self._visible = visible
            self._text = text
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

    class _FakePage:
        def __init__(self) -> None:
            self.url = "https://gemini.google.com/app/test"
            self.filled: list[str] = []

        async def goto(self, url: str, **kwargs: Any) -> None:
            return None

        def locator(self, sel: str) -> _FakeLocator:
            if sel == "html":
                return _FakeLocator(visible=True)
            if "composer" in sel or "contenteditable" in sel or "textbox" in sel or "rich-textarea" in sel:
                return _FakeLocator(visible=True, fill_log=self.filled)
            return _FakeLocator(visible=False)

    class _FakeBrowser:
        def __init__(self, page: _FakePage) -> None:
            self._page = page
            self.contexts: list[Any] = []

        async def close(self) -> None:
            return None

    fake_page = _FakePage()
    fake_browser = _FakeBrowser(fake_page)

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
        return (0, "")

    async def _read_resp(*a: Any, **kw: Any) -> str | None:
        return "Done with the edits!"

    monkeypatch.setattr("gemdelegate.backend.snapshot_responses", _snap)
    monkeypatch.setattr("gemdelegate.backend.read_new_response", _read_resp)

    be = PlaywrightBackend()

    async def _acquire(*a: Any, **kw: Any) -> tuple[_FakePage, bool]:
        return (fake_page, False)

    async def _noop(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(be, "_acquire_page", _acquire)
    monkeypatch.setattr(be, "_verify_page_identity", _noop)
    monkeypatch.setattr(be, "_check_page_state", _noop)

    # Advance monotonic clock quickly so ReplyStability triggers without real waiting
    now_box = [100.0]

    def _fake_monotonic() -> float:
        now_box[0] += 2.5
        return now_box[0]

    monkeypatch.setattr("gemdelegate.backend.time.monotonic", _fake_monotonic)

    def _on_poll() -> AskResponse | None:
        # Report arrives only after nudge prompt is sent
        if len(fake_page.filled) >= 2:
            return AskResponse(response="Reported after nudge", model=None, chat_url="")
        return None

    ans = asyncio.run(
        be.ask(
            prompt="initial wakeup",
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
            nudge_prompt="Please call gmd__report_task_done now.",
            nudge_wait_s=15.0,
        )
    )
    assert ans.response == "Reported after nudge"
    assert fake_page.filled == ["initial wakeup", "Please call gmd__report_task_done now."]


def test_playwright_backend_missing_nudge_composer_returns_immediately_without_sleeping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When composer disappears before MCP nudge, return pre_nudge_reply immediately without sleeping nudge_wait_s."""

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

    class _FakePage:
        def __init__(self) -> None:
            self.url = "https://gemini.google.com/app/test-no-composer"
            self.filled: list[str] = []

        async def goto(self, url: str, **kwargs: Any) -> None:
            return None

        def locator(self, sel: str) -> _FakeLocator:
            # Composer is only visible until the initial prompt has been filled
            if (
                not self.filled
                and ("composer" in sel or "contenteditable" in sel or "textbox" in sel or "rich-textarea" in sel)
            ):
                return _FakeLocator(visible=True, fill_log=self.filled)
            return _FakeLocator(visible=False)

    class _FakeBrowser:
        contexts: list[Any] = []

        async def close(self) -> None:
            return None

    fake_page = _FakePage()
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
        return (0, "")

    async def _read_resp(*a: Any, **kw: Any) -> str | None:
        return "  Pre-nudge final answer  "

    monkeypatch.setattr("gemdelegate.backend.snapshot_responses", _snap)
    monkeypatch.setattr("gemdelegate.backend.read_new_response", _read_resp)

    be = PlaywrightBackend()

    async def _acquire(*a: Any, **kw: Any) -> tuple[_FakePage, bool]:
        return (fake_page, False)

    async def _noop(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(be, "_acquire_page", _acquire)
    monkeypatch.setattr(be, "_verify_page_identity", _noop)
    monkeypatch.setattr(be, "_check_page_state", _noop)

    nudge_composer_missed = False
    orig_first_visible = be._first_visible

    async def _tracking_first_visible(page: Any, selectors: tuple[str, ...], timeout_ms: int = 3000) -> Any:
        nonlocal nudge_composer_missed
        res = await orig_first_visible(page, selectors, timeout_ms=timeout_ms)
        if selectors == be.selectors.composer and fake_page.filled and res is None:
            nudge_composer_missed = True
        return res

    monkeypatch.setattr(be, "_first_visible", _tracking_first_visible)

    now_box = [100.0]

    def _fake_monotonic() -> float:
        now_box[0] += 2.5
        return now_box[0]

    monkeypatch.setattr("gemdelegate.backend.time.monotonic", _fake_monotonic)

    polls_after_miss = 0

    def _on_poll() -> AskResponse | None:
        nonlocal polls_after_miss
        if nudge_composer_missed:
            polls_after_miss += 1
        return None

    ans = asyncio.run(
        be.ask(
            prompt="initial wakeup",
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
            nudge_prompt="Please call gmd__report_task_done now.",
            nudge_wait_s=120.0,
        )
    )
    assert nudge_composer_missed is True
    assert polls_after_miss == 0
    assert ans.response == "Pre-nudge final answer"
    assert ans.chat_url == "https://gemini.google.com/app/test-no-composer"
    assert fake_page.filled == ["initial wakeup"]


def test_build_nudge_prompt_generalizes_continuation_and_reporting() -> None:
    from gemdelegate.task_queue import build_nudge_prompt

    prompt = build_nudge_prompt("6bf2cfa97bd2b6ea", app_mention="@Gembridge")
    assert "@Gembridge" in prompt
    assert "6bf2cfa97bd2b6ea" in prompt
    assert "gmd__report_task_done" in prompt
    assert "continue and complete" in prompt
    assert "transient tool/MCP error" in prompt
    assert '"completed"|"blocked"|"failed"' in prompt


def test_playwright_backend_nudge_busy_past_nudge_wait_captures_blocked_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When Gemini is actively working/calling report_task_done after nudge past nudge_wait_s, capture the report."""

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

    class _FakePage:
        def __init__(self) -> None:
            self.url = "https://gemini.google.com/app/test-busy-nudge"
            self.filled: list[str] = []
            self.stop_visible = False

        async def goto(self, url: str, **kwargs: Any) -> None:
            return None

        def locator(self, sel: str) -> _FakeLocator:
            if sel == "html":
                return _FakeLocator(visible=True)
            if "composer" in sel or "contenteditable" in sel or "textbox" in sel or "rich-textarea" in sel:
                return _FakeLocator(visible=True, fill_log=self.filled)
            if "stop" in sel.lower():
                return _FakeLocator(visible=self.stop_visible)
            return _FakeLocator(visible=False)

    class _FakeBrowser:
        contexts: list[Any] = []

        async def close(self) -> None:
            return None

    fake_page = _FakePage()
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
        return (len(fake_page.filled), "")

    async def _read_resp(_page: Any, _sel: Any, before_count: int) -> str | None:
        if before_count == 0:
            return "MCP server timed out with DEADLINE_EXCEEDED."
        # After nudge is sent, Gemini is thinking/calling report_task_done with no text emitted yet
        fake_page.stop_visible = True
        return None

    monkeypatch.setattr("gemdelegate.backend.snapshot_responses", _snap)
    monkeypatch.setattr("gemdelegate.backend.read_new_response", _read_resp)

    be = PlaywrightBackend()

    async def _acquire(*a: Any, **kw: Any) -> tuple[_FakePage, bool]:
        return (fake_page, False)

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

    nudge_sent_at: list[float] = []
    dom_activity_touches = 0

    def _on_dom_activity() -> None:
        nonlocal dom_activity_touches
        if len(fake_page.filled) >= 2:
            dom_activity_touches += 1

    def _on_poll() -> AskResponse | None:
        if len(fake_page.filled) >= 2:
            if not nudge_sent_at:
                nudge_sent_at.append(now_box[0])
            # Report lands 55s after nudge (well past nudge_wait_s=30.0, mirroring db-4487)
            if now_box[0] - nudge_sent_at[0] >= 55.0:
                return AskResponse(response="Blocked: MCP DEADLINE_EXCEEDED", model=None, chat_url="")
        return None

    ans = asyncio.run(
        be.ask(
            prompt="initial prompt",
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:20170",
            timezone="America/New_York",
            model=None,
            chat_url=None,
            timeout_s=900.0,
            poll_interval_ms=1,
            settle_ms=10,
            headed=True,
            max_concurrency=1,
            on_poll=_on_poll,
            on_dom_activity=_on_dom_activity,
            nudge_prompt="generalized nudge",
            nudge_wait_s=30.0,
        )
    )
    assert ans.response == "Blocked: MCP DEADLINE_EXCEEDED"
    assert dom_activity_touches >= 1
    assert fake_page.filled == ["initial prompt", "generalized nudge"]


def _setup_nudge_backend_harness(
    monkeypatch: pytest.MonkeyPatch,
    *,
    chat_url: str,
    read_resp: Any,
    clock_step: float = 2.5,
) -> tuple[PlaywrightBackend, Any, list[float]]:
    """Shared deterministic PlaywrightBackend harness for post-nudge edge-case tests."""

    class _FakeLocator:
        def __init__(
            self,
            *,
            visible: bool = True,
            fill_log: list[str] | None = None,
            on_fill: Any = None,
        ) -> None:
            self._visible = visible
            self._fill_log = fill_log
            self._on_fill = on_fill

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
                if self._on_fill is not None:
                    self._on_fill()

        async def press(self, key: str) -> None:
            return None

        async def get_attribute(self, name: str) -> str | None:
            return "en" if name == "lang" else None

    class _FakePage:
        def __init__(self) -> None:
            self.url = "https://gemini.google.com/app"
            self.filled: list[str] = []
            self.stop_visible = False
            self.gotos: list[str] = []

        def _promote_url(self) -> None:
            self.url = chat_url

        async def goto(self, url: str, **kwargs: Any) -> None:
            self.gotos.append(url)
            self.url = url
            self.stop_visible = False

        def locator(self, sel: str) -> _FakeLocator:
            if sel == "html":
                return _FakeLocator(visible=True)
            if "composer" in sel or "contenteditable" in sel or "textbox" in sel or "rich-textarea" in sel:
                return _FakeLocator(visible=True, fill_log=self.filled, on_fill=self._promote_url)
            if "stop" in sel.lower():
                return _FakeLocator(visible=self.stop_visible)
            return _FakeLocator(visible=False)

    class _FakeBrowser:
        contexts: list[Any] = []

        async def close(self) -> None:
            return None

    fake_page = _FakePage()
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
        return (len(fake_page.filled), "")

    async def _snap_act(*a: Any, **kw: Any) -> int:
        return 0

    async def _act_fp(*a: Any, **kw: Any) -> str:
        return ""

    monkeypatch.setattr("gemdelegate.backend.snapshot_responses", _snap)
    monkeypatch.setattr("gemdelegate.backend.snapshot_activity_containers", _snap_act)
    monkeypatch.setattr("gemdelegate.backend.read_response_activity_fingerprint", _act_fp)
    monkeypatch.setattr("gemdelegate.backend.read_new_response", read_resp)

    be = PlaywrightBackend()

    async def _acquire(*a: Any, **kw: Any) -> tuple[Any, bool]:
        return (fake_page, False)

    async def _noop(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(be, "_acquire_page", _acquire)
    monkeypatch.setattr(be, "_verify_page_identity", _noop)
    monkeypatch.setattr(be, "_check_page_state", _noop)

    now_box = [100.0]

    def _fake_monotonic() -> float:
        now_box[0] += clock_step
        return now_box[0]

    monkeypatch.setattr("gemdelegate.backend.time.monotonic", _fake_monotonic)
    return be, fake_page, now_box


def test_playwright_backend_nudge_idle_after_busy_falls_back_to_pre_nudge_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If busy flickers briefly after nudge then goes idle with no text/report, fall back after nudge_wait_s."""
    post_nudge_reads = 0

    async def _read_resp(page: Any, _sel: Any, before_count: int) -> str | None:
        nonlocal post_nudge_reads
        if before_count == 0:
            return "Initial pre-nudge answer."
        post_nudge_reads += 1
        # Flicker stop button on first post-nudge tick only, then stay idle with no text
        page.stop_visible = post_nudge_reads == 1
        return None

    be, fake_page, now_box = _setup_nudge_backend_harness(
        monkeypatch,
        chat_url="https://gemini.google.com/app/test-idle-after-busy",
        read_resp=_read_resp,
    )
    notified_urls: list[str] = []

    ans = asyncio.run(
        be.ask(
            prompt="initial prompt",
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:20170",
            timezone="America/New_York",
            model=None,
            chat_url=None,
            timeout_s=900.0,
            poll_interval_ms=1,
            settle_ms=10,
            headed=True,
            max_concurrency=1,
            on_poll=lambda: None,
            on_chat_url=notified_urls.append,
            nudge_prompt="generalized nudge",
            nudge_wait_s=30.0,
        )
    )
    assert ans.response == "Initial pre-nudge answer."
    assert fake_page.filled == ["initial prompt", "generalized nudge"]
    assert notified_urls == ["https://gemini.google.com/app/test-idle-after-busy"]
    # Must exit shortly after nudge_wait_s (30s), nowhere near timeout_s (900s)
    assert now_box[0] < 300.0


def test_playwright_backend_hard_deadline_enforced_during_idle_post_nudge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """max_task_duration_s must raise RESPONSE_TIMEOUT even if it expires during the idle post-nudge window."""

    async def _read_resp(_page: Any, _sel: Any, before_count: int) -> str | None:
        if before_count == 0:
            return "Pre-nudge reply."
        return None

    be, _fake_page, _now_box = _setup_nudge_backend_harness(
        monkeypatch,
        chat_url="https://gemini.google.com/app/test-hard-deadline-nudge",
        read_resp=_read_resp,
    )
    notified_urls: list[str] = []

    with pytest.raises(GemdelegateError) as exc_info:
        asyncio.run(
            be.ask(
                prompt="initial prompt",
                profile_dir=tmp_path,
                proxy_url="socks5://127.0.0.1:20170",
                timezone="America/New_York",
                model=None,
                chat_url=None,
                timeout_s=900.0,
                max_task_duration_s=30.0,
                poll_interval_ms=1,
                settle_ms=10,
                headed=True,
                max_concurrency=1,
                on_poll=lambda: None,
                on_chat_url=notified_urls.append,
                nudge_prompt="generalized nudge",
                nudge_wait_s=120.0,
            )
        )
    assert exc_info.value.code == "RESPONSE_TIMEOUT"
    assert "max_task_duration_s" in exc_info.value.message
    assert notified_urls == ["https://gemini.google.com/app/test-hard-deadline-nudge"]


def test_playwright_backend_late_on_poll_captured_on_stability_settle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A report arriving right as stability settles must be captured without sending a nudge."""

    async def _read_resp(_page: Any, _sel: Any, before_count: int) -> str | None:
        return "Finished work."

    be, fake_page, _now_box = _setup_nudge_backend_harness(
        monkeypatch,
        chat_url="https://gemini.google.com/app/test-late-settle",
        read_resp=_read_resp,
    )
    # First 2 polls are top-of-loop checks during the 2 ticks needed for stability to settle;
    # the 3rd call is the stability-settle re-check right before nudging.
    poll_calls = 0

    def _on_poll() -> AskResponse | None:
        nonlocal poll_calls
        poll_calls += 1
        if poll_calls == 3:
            return AskResponse(response="Captured on settle", model=None, chat_url="")
        return None

    ans = asyncio.run(
        be.ask(
            prompt="initial prompt",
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
            nudge_prompt="generalized nudge",
            nudge_wait_s=30.0,
        )
    )
    assert ans.response == "Captured on settle"
    assert fake_page.filled == ["initial prompt"]


def test_playwright_backend_late_on_poll_captured_on_loop_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A report arriving on the final post-loop on_poll() re-check must be captured."""

    async def _read_resp(_page: Any, _sel: Any, before_count: int) -> str | None:
        if before_count == 0:
            return "Pre-nudge reply."
        return None

    be, fake_page, _now_box = _setup_nudge_backend_harness(
        monkeypatch,
        chat_url="https://gemini.google.com/app/test-late-exit",
        read_resp=_read_resp,
    )

    def _on_poll() -> AskResponse | None:
        # With nudge_wait_s=0.0, the while loop exits immediately after sending the nudge,
        # so the first post-nudge on_poll() call is guaranteed to be the post-loop re-check.
        if len(fake_page.filled) >= 2:
            return AskResponse(response="Captured on loop exit", model=None, chat_url="")
        return None

    ans = asyncio.run(
        be.ask(
            prompt="initial prompt",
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
            nudge_prompt="generalized nudge",
            nudge_wait_s=0.0,
        )
    )
    assert ans.response == "Captured on loop exit"
    assert fake_page.filled == ["initial prompt", "generalized nudge"]


def test_playwright_backend_post_nudge_reload_and_recover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After nudge activity times out, _reload_and_recover recovers a non-busy reloaded reply."""
    chat_url = "https://gemini.google.com/app/test-post-nudge-reload"

    async def _read_resp(page: Any, _sel: Any, before_count: int) -> str | None:
        if before_count == 0:
            return "Initial reply."
        if chat_url in page.gotos:
            return "Recovered post-nudge reply."
        # Stay busy after nudge until timeout_s expires so reload recovery runs
        page.stop_visible = True
        return None

    be, fake_page, _now_box = _setup_nudge_backend_harness(
        monkeypatch,
        chat_url=chat_url,
        read_resp=_read_resp,
    )

    ans = asyncio.run(
        be.ask(
            prompt="initial prompt",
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
            nudge_prompt="generalized nudge",
            nudge_wait_s=30.0,
        )
    )
    assert ans.response == "Recovered post-nudge reply."
    assert fake_page.gotos[-1] == chat_url
    assert fake_page.filled == ["initial prompt", "generalized nudge"]
