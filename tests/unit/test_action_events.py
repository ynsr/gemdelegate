"""Unit tests for DOM action scraping, selector fallbacks, NDJSON deduplication, and --events-file."""

from __future__ import annotations

import asyncio
import json
import stat
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import gemdelegate.backend as be_mod
import gemdelegate.cli as cli_mod
from gemdelegate.action_events import ActionEvent, ActionEventTracker, NdjsonEventWriter, ScrapedAction
from gemdelegate.backend import FakeBackend, PlaywrightBackend
from gemdelegate.config import Config, ProfileConfig, SelectorsConfig, save_config
from gemdelegate.dom_extract import (
    classify_action_type,
    infer_action_status,
    parse_action_item_html,
    scrape_visible_actions,
)
from gemdelegate.locking import BrowserMetadata
from gemdelegate.safety import write_identity_marker
from gemdelegate.selectors import build_selectors

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dom_fixtures import (  # noqa: E402
    FIXTURES_DIR,
    FixturePage,
    _FixtureLocator,
    _parse_dom,
    _query_selector_all,
)

REQUIRED_SCHEMA_KEYS = {"ts", "id", "type", "title", "subtitle", "status", "detail"}


class _ReadOnlyGuardLocator(_FixtureLocator):
    """Fixture locator that supports scoped .locator() and fails on any DOM mutation."""

    def locator(self, selector: str) -> _ReadOnlyGuardLocator:
        matched = []
        for node in self._nodes:
            for found in _query_selector_all(node, selector):
                if found not in matched:
                    matched.append(found)
        return _ReadOnlyGuardLocator(matched)

    @property
    def first(self) -> _ReadOnlyGuardLocator:
        return _ReadOnlyGuardLocator(self._nodes[:1])

    def nth(self, idx: int) -> _ReadOnlyGuardLocator:
        return _ReadOnlyGuardLocator([self._nodes[idx]] if 0 <= idx < len(self._nodes) else [])

    async def click(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("scrape_visible_actions must never click DOM elements")

    async def fill(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("scrape_visible_actions must never fill DOM elements")

    async def press(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("scrape_visible_actions must never send key presses")

    async def dispatch_event(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("scrape_visible_actions must never dispatch events")

    async def evaluate(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("scrape_visible_actions must never evaluate mutating JS")


class _ReadOnlyGuardPage(FixturePage):
    def locator(self, selector: str) -> _ReadOnlyGuardLocator:
        return _ReadOnlyGuardLocator(_query_selector_all(self.root, selector))

    async def evaluate(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("scrape_visible_actions must never call page.evaluate")


def test_selector_fallbacks_and_overrides() -> None:
    defaults = build_selectors()
    assert "model-thoughts" in defaults.action_list_container
    assert '[data-test-id="action-item"]' in defaults.action_item
    assert "mcp-tool-call-status" in defaults.action_item

    overridden = build_selectors(
        SelectorsConfig(
            action_list_container=["custom-thoughts"],
            action_item=["custom-step"],
        )
    )
    assert overridden.action_list_container[0] == "custom-thoughts"
    assert "model-thoughts" in overridden.action_list_container
    assert overridden.action_item[0] == "custom-step"
    assert "tool-call-item" in overridden.action_item


def test_classify_action_type_and_status() -> None:
    assert classify_action_type("Loaded skill: workagent-start", icons=("extension",)) == "skill"
    assert classify_action_type("Reviewed memory: Profile", icons=("memory",)) == "memory"
    assert classify_action_type("Calling tool: files_read", tag="tool-call-item") == "tool_call"
    assert classify_action_type("Thinking it through", tag="thought-step") == "thinking"
    assert classify_action_type("Waiting for approval") == "status"

    assert infer_action_status("Running tests", attrs={"aria-busy": "true"}) == "running"
    assert infer_action_status("Running tests", has_spinner=True) == "running"
    assert infer_action_status("Tool failed: exit 1") == "error"
    assert infer_action_status("Checked files", attrs={"data-status": "done"}) == "done"
    assert infer_action_status("Step complete", icons=("check_circle",)) == "done"


def test_parse_action_item_html_respects_expanded_vs_collapsed_detail() -> None:
    html = """
    <mat-icon>build</mat-icon>
    <span class="action-title">Calling tool: shell_exec</span>
    <span class="action-subtitle">Running pytest</span>
    <pre class="tool-output">12 passed in 0.4s</pre>
    <details><summary>Raw</summary><p>Should stay hidden</p></details>
    <div class="action-detail" style="display: none">Also hidden</div>
    """
    action = parse_action_item_html(
        html,
        tag="tool-call-item",
        attrs={"data-action-id": "tc-1", "data-status": "done"},
        index=0,
    )
    assert action is not None
    assert action.id == "tc-1"
    assert action.type == "tool_call"
    assert action.title == "Calling tool: shell_exec"
    assert action.subtitle == "Running pytest"
    assert action.status == "done"
    assert action.detail == "12 passed in 0.4s"
    assert "Should stay hidden" not in action.detail
    assert "Also hidden" not in action.detail


def test_scrape_visible_actions_from_timeline_fixture_read_only() -> None:
    page = _ReadOnlyGuardPage((FIXTURES_DIR / "gemini_thinking_timeline.html").read_text(encoding="utf-8"))
    selectors = build_selectors()
    actions = asyncio.run(scrape_visible_actions(page, selectors, before_activity_count=0))

    by_id = {a.id: a for a in actions}
    assert [a.id for a in actions] == ["step-think-1", "step-skill-2", "step-mem-3", "step-tool-4"]
    assert by_id["step-think-1"].type == "thinking"
    assert by_id["step-think-1"].status == "done"
    assert by_id["step-think-1"].detail == ""

    assert by_id["step-skill-2"].type == "skill"
    assert by_id["step-skill-2"].status == "done"

    assert by_id["step-mem-3"].type == "memory"
    assert by_id["step-mem-3"].status == "done"

    assert by_id["step-tool-4"].type == "tool_call"
    assert by_id["step-tool-4"].status == "running"
    assert '{"files": ["backend.py"]}' in by_id["step-tool-4"].detail
    assert "Hidden output" not in by_id["step-tool-4"].detail


def test_scrape_visible_actions_fallback_selectors() -> None:
    # 1. Existing thinking + standalone tool-call-loading fixture
    tool_page = _ReadOnlyGuardPage((FIXTURES_DIR / "gemini_thinking_and_tool.html").read_text(encoding="utf-8"))
    tool_actions = asyncio.run(scrape_visible_actions(tool_page, build_selectors(), before_activity_count=0))
    assert len(tool_actions) == 1
    assert tool_actions[0].type == "tool_call"
    assert tool_actions[0].status == "running"
    assert "read_file" in tool_actions[0].title
    assert tool_actions[0].transient is True

    # 2. Fallback container ([data-test-id="thought-process"]) with generic [role="listitem"] children
    fallback_html = """
    <html><body><main><model-response>
      <div data-test-id="thought-process">
        <div role="listitem" data-state="done">Thought for 2 seconds</div>
        <div role="listitem" data-state="error">Tool execution failed: timeout</div>
      </div>
    </model-response></main></body></html>
    """
    fb_page = _ReadOnlyGuardPage(fallback_html)
    fb_actions = asyncio.run(scrape_visible_actions(fb_page, build_selectors(), before_activity_count=0))
    assert len(fb_actions) == 2
    assert fb_actions[0].type == "thinking"
    assert fb_actions[0].status == "done"
    assert fb_actions[1].type == "tool_call"
    assert fb_actions[1].status == "error"

    # 3. Container with only plain text (no child action items)
    plain_html = """
    <html><body><main><model-response>
      <div class="thoughts-container" aria-busy="true">Thinking about edge cases...</div>
    </model-response></main></body></html>
    """
    plain_page = _ReadOnlyGuardPage(plain_html)
    plain_actions = asyncio.run(scrape_visible_actions(plain_page, build_selectors(), before_activity_count=0))
    assert len(plain_actions) == 1
    assert plain_actions[0].type == "thinking"
    assert plain_actions[0].status == "running"


def test_action_event_tracker_dedup_ordering_and_transitions() -> None:
    tracker = ActionEventTracker(response_min_step_chars=20)
    a1_running = ScrapedAction(id="step-1", type="tool_call", title="Calling files_read", status="running")
    a_transient = ScrapedAction(
        id="tool-live", type="tool_call", title="Calling tool: rg", status="running", transient=True
    )

    # Tick 1: initial actions + streaming response
    e1 = tracker.ingest([a1_running, a_transient], response_text="Hello", busy=True, now_ts="2026-12-27T10:00:00.000Z")
    assert [(e.id, e.type, e.status) for e in e1] == [
        ("step-1", "tool_call", "running"),
        ("tool-live", "tool_call", "running"),
        ("response", "response", "running"),
    ]
    for ev in e1:
        assert set(ev.to_dict().keys()) == REQUIRED_SCHEMA_KEYS

    # Tick 2: exact same DOM state -> fully deduplicated
    e2 = tracker.ingest([a1_running, a_transient], response_text="Hello", busy=True, now_ts="2026-12-27T10:00:01.000Z")
    assert e2 == []

    # Tick 3: step-1 transitions running->done, transient disappears->done, new skill appears, response settles
    a1_done = ScrapedAction(id="step-1", type="tool_call", title="Calling files_read", status="done")
    a2_skill = ScrapedAction(id="step-2", type="skill", title="Using skill: test", status="done")
    e3 = tracker.ingest(
        [a1_done, a2_skill],
        response_text="Hello world!",
        busy=False,
        now_ts="2026-12-27T10:00:02.000Z",
    )
    assert [(e.id, e.type, e.status) for e in e3] == [
        ("step-1", "tool_call", "done"),
        ("step-2", "skill", "done"),
        ("tool-live", "tool_call", "done"),
        ("response", "response", "done"),
    ]

    # Tick 4: finalize with an open running status -> error transition
    st = tracker.emit_status("Waiting for approval", status="running", event_id="approval")
    assert st is not None and st.status == "running"
    fin = tracker.finalize(ok=False, error_detail="timed out", now_ts="2026-12-27T10:00:05.000Z")
    assert len(fin) == 1
    assert fin[0].id == "approval"
    assert fin[0].status == "error"
    assert fin[0].detail == "timed out"


def test_ndjson_event_writer_incremental_flush(tmp_path: Path) -> None:
    events_path = tmp_path / "nested" / "actions.jsonl"
    ev1 = ActionEvent(
        ts="2026-12-27T10:00:00.000Z",
        id="step-0",
        type="thinking",
        title="Thinking",
        subtitle="Planning",
        status="running",
        detail="",
    )
    ev2 = ActionEvent(
        ts="2026-12-27T10:00:01.000Z",
        id="step-0",
        type="thinking",
        title="Thinking",
        subtitle="Planning",
        status="done",
        detail="",
    )
    with NdjsonEventWriter(events_path) as writer:
        writer.write_event(ev1)
        # Readable immediately before closing
        lines = events_path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        assert json.loads(lines[0]) == ev1.to_dict()

        writer.write_events([ev2])
        lines2 = events_path.read_text(encoding="utf-8").splitlines()
        assert len(lines2) == 2
        assert json.loads(lines2[1]) == ev2.to_dict()

    mode = stat.S_IMODE(events_path.stat().st_mode)
    assert mode == 0o600


def test_playwright_backend_poll_loop_emits_deduplicated_action_events(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify live poll loop scrapes actions across ticks without clicking action elements."""
    tick_htmls = [
        # Tick 1: thinking done, tool running, stop button visible
        """<html><body>
          <button aria-label="Google Account: User (u@example.com)" data-email="u@example.com">U</button>
          <rich-textarea><div contenteditable="true" role="textbox"></div></rich-textarea>
          <button aria-label="Send message">Send</button>
          <model-response>
            <model-thoughts>
              <thought-step data-action-id="t1" data-status="done">Thinking it through</thought-step>
              <tool-call-item data-action-id="tc1" aria-busy="true">Calling tool: files_read</tool-call-item>
            </model-thoughts>
            <message-content class="model-response-text"><p>Checking...</p></message-content>
          </model-response>
          <button aria-label="Stop response">Stop</button>
        </body></html>""",
        # Tick 2: identical DOM (must deduplicate)
        """<html><body>
          <button aria-label="Google Account: User (u@example.com)" data-email="u@example.com">U</button>
          <rich-textarea><div contenteditable="true" role="textbox"></div></rich-textarea>
          <button aria-label="Send message">Send</button>
          <model-response>
            <model-thoughts>
              <thought-step data-action-id="t1" data-status="done">Thinking it through</thought-step>
              <tool-call-item data-action-id="tc1" aria-busy="true">Calling tool: files_read</tool-call-item>
            </model-thoughts>
            <message-content class="model-response-text"><p>Checking...</p></message-content>
          </model-response>
          <button aria-label="Stop response">Stop</button>
        </body></html>""",
        # Tick 3+: tool done, response complete, stop button gone
        """<html><body>
          <button aria-label="Google Account: User (u@example.com)" data-email="u@example.com">U</button>
          <rich-textarea><div contenteditable="true" role="textbox"></div></rich-textarea>
          <button aria-label="Send message">Send</button>
          <model-response>
            <model-thoughts>
              <thought-step data-action-id="t1" data-status="done">Thinking it through</thought-step>
              <tool-call-item data-action-id="tc1" data-status="done">Used tool: files_read</tool-call-item>
            </model-thoughts>
            <message-content class="model-response-text"><p>Done! All checks pass.</p></message-content>
          </model-response>
        </body></html>""",
    ]

    initial_html = """<html><body>
      <button aria-label="Google Account: User (u@example.com)" data-email="u@example.com">U</button>
      <rich-textarea><div contenteditable="true" role="textbox"></div></rich-textarea>
      <button aria-label="Send message">Send</button>
    </body></html>"""

    class _DynamicPollPage:
        def __init__(self) -> None:
            self.url = "https://gemini.google.com/app/chat-actions-1"
            self._submitted = False
            self._tick = -1
            self._root = _parse_dom(initial_html)
            self.action_clicks = 0
            self.keyboard = types.SimpleNamespace(insert_text=self._insert_text)

        async def _insert_text(self, _text: str) -> None:
            return None

        async def goto(self, url: str, **_kwargs: Any) -> None:
            self.url = url

        async def set_viewport_size(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        async def close(self) -> None:
            return None

        def locator(self, selector: str) -> Any:
            if self._submitted and selector == "model-response message-content":
                self._tick += 1
                idx = min(self._tick, len(tick_htmls) - 1)
                self._root = _parse_dom(tick_htmls[idx])

            nodes = _query_selector_all(self._root, selector)
            page_ref = self

            class _Loc(_FixtureLocator):
                def locator(self, child_sel: str) -> _Loc:
                    matched = []
                    for n in self._nodes:
                        for found in _query_selector_all(n, child_sel):
                            if found not in matched:
                                matched.append(found)
                    return _Loc(matched)

                @property
                def first(self) -> _Loc:
                    return _Loc(self._nodes[:1])

                def nth(self, idx: int) -> _Loc:
                    return _Loc([self._nodes[idx]] if 0 <= idx < len(self._nodes) else [])

                async def click(self, *_args: Any, **_kwargs: Any) -> None:
                    if "thought" in selector or "tool-call" in selector or "action" in selector:
                        page_ref.action_clicks += 1
                        raise AssertionError(f"clicked action selector {selector}")
                    if "Send" in selector:
                        page_ref._submitted = True

                async def press(self, key: str) -> None:
                    if key == "Enter":
                        page_ref._submitted = True

                async def fill(self, _text: str) -> None:
                    return None

            return _Loc(nodes)

    fake_page = _DynamicPollPage()

    class _FakeCdp:
        async def send(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        async def detach(self) -> None:
            return None

    class _FakeContext:
        pages = [fake_page]

        async def new_page(self) -> Any:
            return fake_page

        async def new_cdp_session(self, _page: Any) -> _FakeCdp:
            return _FakeCdp()

    class _FakeBrowser:
        contexts = [_FakeContext()]

        async def close(self) -> None:
            return None

    class _FakePlaywrightCM:
        async def __aenter__(self) -> Any:
            return types.SimpleNamespace(
                chromium=types.SimpleNamespace(
                    executable_path="/usr/bin/chromium",
                    connect_over_cdp=self._connect,
                )
            )

        async def _connect(self, _ws: str) -> _FakeBrowser:
            return _FakeBrowser()

        async def __aexit__(self, *_args: Any) -> None:
            return None

    fake_pw_mod = types.ModuleType("playwright.async_api")
    fake_pw_mod.async_playwright = lambda: _FakePlaywrightCM()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_pw_mod)
    monkeypatch.setattr(be_mod, "resolve_browser_binary", lambda *_a, **_kw: "/usr/bin/chromium")
    monkeypatch.setattr(
        be_mod,
        "ensure_cdp_browser",
        lambda *_a, **_kw: BrowserMetadata(
            pid=1,
            port=9222,
            ws_url="ws://127.0.0.1:9222",
            proxy_url="socks5://127.0.0.1:1080",
            timezone="UTC",
            browser_binary="/usr/bin/chromium",
        ),
    )

    write_identity_marker(tmp_path, "u@example.com")
    be = PlaywrightBackend()
    collected: list[ActionEvent] = []
    ans = asyncio.run(
        be.ask(
            prompt="Check repo",
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:1080",
            timezone="UTC",
            model=None,
            chat_url=None,
            timeout_s=5.0,
            poll_interval_ms=10,
            settle_ms=20,
            headed=False,
            max_concurrency=1,
            ui_mode=None,
            on_action_event=collected.append,
        )
    )

    assert "Done! All checks pass." in ans.response
    assert fake_page.action_clicks == 0

    seq = [(e.id, e.type, e.status) for e in collected]
    assert ("t1", "thinking", "done") in seq
    assert ("tc1", "tool_call", "running") in seq
    assert ("tc1", "tool_call", "done") in seq
    assert ("response", "response", "running") in seq
    assert ("response", "response", "done") in seq
    # Deduplicated: t1 emitted once, tc1 emitted twice (running -> done)
    assert seq.count(("t1", "thinking", "done")) == 1
    assert seq.count(("tc1", "tool_call", "running")) == 1
    assert seq.count(("tc1", "tool_call", "done")) == 1


def test_cli_ask_events_file_preserves_json_stdout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    data_dir = tmp_path / "data"
    state_dir = tmp_path / "state"
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(data_dir))
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(state_dir))

    cfg = Config(
        default_profile="main",
        profiles={"main": ProfileConfig(type="free")},
    )
    cfg.mcp.enabled = False
    save_config(cfg)

    sample_events = [
        ActionEvent(
            ts="2026-12-27T10:00:00.000Z",
            id="step-0",
            type="thinking",
            title="Thinking it through",
            subtitle="",
            status="done",
            detail="",
        ),
        ActionEvent(
            ts="2026-12-27T10:00:01.000Z",
            id="step-1",
            type="tool_call",
            title="Calling tool: files_read",
            subtitle="README.md",
            status="done",
            detail="",
        ),
    ]
    fake_be = FakeBackend(chunks=["All good."], actions=sample_events)
    monkeypatch.setattr("gemdelegate.runner.verify_proxy_running", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        "gemdelegate.runner.verify_timezone",
        lambda *_a, **_kw: types.SimpleNamespace(active_tz="UTC", detected_tz="UTC"),
    )
    monkeypatch.setattr("gemdelegate.runner.enforce_pacing", lambda *_a, **_kw: None)
    monkeypatch.setattr("gemdelegate.runner.PlaywrightBackend", lambda *_a, **_kw: fake_be)

    events_path = tmp_path / "live_events.jsonl"
    runner = CliRunner()
    res = runner.invoke(
        cli_mod.app,
        ["ask", "hello", "--no-prefix", "--json", "--events-file", str(events_path)],
    )
    assert res.exit_code == 0, res.output

    # Stdout must remain clean single-object JSON
    payload = json.loads(res.stdout)
    assert payload["response"] == "All good."
    assert payload["status"] == "ok"

    # Sidecar NDJSON file must contain the normalized events
    lines = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 2
    assert [ln["type"] for ln in lines] == ["thinking", "tool_call"]
    for ln in lines:
        assert set(ln.keys()) == REQUIRED_SCHEMA_KEYS


def test_parse_action_item_html_void_tags_and_aria_hidden_mat_icon() -> None:
    html = """
    <img aria-hidden="true" src="icon.png">
    <input type="hidden" value="x">
    <mat-icon aria-hidden="true">extension</mat-icon>
    <span class="action-title">Applied helper</span>
    <span class="action-subtitle">Line one<br>Line two</span>
    <span aria-hidden="true">Decorative badge text</span>
    """
    action = parse_action_item_html(html, attrs={"data-action-id": "skill-1", "data-status": "done"})
    assert action is not None
    assert action.id == "skill-1"
    assert action.type == "skill"
    assert action.title == "Applied helper"
    assert "Line one" in action.subtitle and "Line two" in action.subtitle
    assert "Decorative badge text" not in action.title
    assert "Decorative badge text" not in action.subtitle


def test_scrape_visible_actions_skips_prior_turns_until_new_turn_mounts() -> None:
    prior_turn_html = """
    <html><body><main>
      <model-response>
        <model-thoughts>
          <thought-step data-action-id="old-1" data-status="done">Thinking about old turn</thought-step>
        </model-thoughts>
        <message-content class="model-response-text"><p>Old reply</p></message-content>
      </model-response>
    </main></body></html>
    """
    page = _ReadOnlyGuardPage(prior_turn_html)
    # before_activity_count=1 means 1 model-response already existed before sending.
    # Until a 2nd model-response mounts, no prior-turn actions may be scraped.
    actions = asyncio.run(scrape_visible_actions(page, build_selectors(), before_activity_count=1))
    assert actions == []


def test_scrape_visible_actions_preserves_distinct_explicit_ids_with_same_text() -> None:
    html = """
    <html><body><main><model-response>
      <model-thoughts>
        <tool-call-item data-action-id="tc-1" data-status="done">Calling tool: files_read</tool-call-item>
        <tool-call-item data-action-id="tc-2" data-status="done">Calling tool: files_read</tool-call-item>
      </model-thoughts>
    </model-response></main></body></html>
    """
    page = _ReadOnlyGuardPage(html)
    actions = asyncio.run(scrape_visible_actions(page, build_selectors(), before_activity_count=0))
    assert [a.id for a in actions] == ["tc-1", "tc-2"]


def test_action_event_tracker_resets_response_progress_when_text_shrinks() -> None:
    tracker = ActionEventTracker(response_min_step_chars=100)
    e1 = tracker.ingest([], response_text="x" * 200, busy=True, now_ts="2026-12-27T10:00:00.000Z")
    assert len(e1) == 1 and e1[0].subtitle == "200 chars"

    # Simulate nudge resetting response text to a shorter reply
    tracker.reset_response_progress()
    e2 = tracker.ingest([], response_text="y" * 105, busy=True, now_ts="2026-12-27T10:00:01.000Z")
    assert len(e2) == 1 and e2[0].subtitle == "105 chars"

    # Also handle implicit shrink without explicit reset_response_progress()
    e3 = tracker.ingest([], response_text="z" * 101, busy=True, now_ts="2026-12-27T10:00:02.000Z")
    assert len(e3) == 1 and e3[0].subtitle == "101 chars"


def test_ndjson_event_writer_closes_fd_if_fdopen_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import os

    closed_fds: list[int] = []
    real_close = os.close

    def _spy_close(fd: int) -> None:
        closed_fds.append(fd)
        real_close(fd)

    def _boom_fdopen(_fd: int, *_args: Any, **_kwargs: Any) -> Any:
        raise OSError("fdopen failed")

    monkeypatch.setattr(os, "fdopen", _boom_fdopen)
    monkeypatch.setattr(os, "close", _spy_close)

    writer = NdjsonEventWriter(tmp_path / "fail.jsonl")
    ev = ActionEvent(ts="2026-12-27T10:00:00.000Z", id="s1", type="status", title="Test")
    with pytest.raises(OSError, match="fdopen failed"):
        writer.write_event(ev)
    assert len(closed_fds) == 1


def test_playwright_backend_finalizes_running_actions_as_error_on_unexpected_exception(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    initial_html = """<html><body>
      <button aria-label="Google Account: User (u@example.com)" data-email="u@example.com">U</button>
      <rich-textarea><div contenteditable="true" role="textbox"></div></rich-textarea>
      <button aria-label="Send message">Send</button>
    </body></html>"""
    tick1_html = """<html><body>
      <button aria-label="Google Account: User (u@example.com)" data-email="u@example.com">U</button>
      <rich-textarea><div contenteditable="true" role="textbox"></div></rich-textarea>
      <button aria-label="Send message">Send</button>
      <model-response>
        <model-thoughts>
          <tool-call-item data-action-id="tc-crash" aria-busy="true">Calling tool: shell_exec</tool-call-item>
        </model-thoughts>
      </model-response>
      <button aria-label="Stop response">Stop</button>
    </body></html>"""

    class _CrashingPage:
        def __init__(self) -> None:
            self.url = "https://gemini.google.com/app/chat-crash"
            self._submitted = False
            self._polls = 0
            self._root = _parse_dom(initial_html)
            self.keyboard = types.SimpleNamespace(insert_text=self._noop)

        async def _noop(self, *_a: Any, **_kw: Any) -> None:
            return None

        async def goto(self, url: str, **_kw: Any) -> None:
            self.url = url

        async def set_viewport_size(self, *_a: Any, **_kw: Any) -> None:
            return None

        async def close(self) -> None:
            return None

        def locator(self, selector: str) -> Any:
            if self._submitted and selector == "model-response message-content":
                self._polls += 1
                if self._polls == 1:
                    self._root = _parse_dom(tick1_html)
                else:
                    raise RuntimeError("unexpected browser crash")
            nodes = _query_selector_all(self._root, selector)
            page_ref = self

            class _Loc(_FixtureLocator):
                def locator(self, child_sel: str) -> _Loc:
                    matched = []
                    for n in self._nodes:
                        for found in _query_selector_all(n, child_sel):
                            if found not in matched:
                                matched.append(found)
                    return _Loc(matched)

                @property
                def first(self) -> _Loc:
                    return _Loc(self._nodes[:1])

                def nth(self, idx: int) -> _Loc:
                    return _Loc([self._nodes[idx]] if 0 <= idx < len(self._nodes) else [])

                async def click(self, *_a: Any, **_kw: Any) -> None:
                    if "Send" in selector:
                        page_ref._submitted = True

                async def press(self, key: str) -> None:
                    if key == "Enter":
                        page_ref._submitted = True

                async def fill(self, _text: str) -> None:
                    return None

            return _Loc(nodes)

    fake_page = _CrashingPage()

    class _FakeCdp:
        async def send(self, *_a: Any, **_kw: Any) -> None:
            return None

        async def detach(self) -> None:
            return None

    class _FakeContext:
        pages = [fake_page]

        async def new_page(self) -> Any:
            return fake_page

        async def new_cdp_session(self, _page: Any) -> _FakeCdp:
            return _FakeCdp()

    class _FakeBrowser:
        contexts = [_FakeContext()]

        async def close(self) -> None:
            return None

    class _FakePlaywrightCM:
        async def __aenter__(self) -> Any:
            return types.SimpleNamespace(
                chromium=types.SimpleNamespace(
                    executable_path="/usr/bin/chromium",
                    connect_over_cdp=self._connect,
                )
            )

        async def _connect(self, _ws: str) -> _FakeBrowser:
            return _FakeBrowser()

        async def __aexit__(self, *_a: Any) -> None:
            return None

    fake_pw_mod = types.ModuleType("playwright.async_api")
    fake_pw_mod.async_playwright = lambda: _FakePlaywrightCM()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_pw_mod)
    monkeypatch.setattr(be_mod, "resolve_browser_binary", lambda *_a, **_kw: "/usr/bin/chromium")
    monkeypatch.setattr(
        be_mod,
        "ensure_cdp_browser",
        lambda *_a, **_kw: BrowserMetadata(
            pid=1,
            port=9222,
            ws_url="ws://127.0.0.1:9222",
            proxy_url="socks5://127.0.0.1:1080",
            timezone="UTC",
            browser_binary="/usr/bin/chromium",
        ),
    )

    write_identity_marker(tmp_path, "u@example.com")
    be = PlaywrightBackend()
    collected: list[ActionEvent] = []
    with pytest.raises(RuntimeError, match="unexpected browser crash"):
        asyncio.run(
            be.ask(
                prompt="Crash test",
                profile_dir=tmp_path,
                proxy_url="socks5://127.0.0.1:1080",
                timezone="UTC",
                model=None,
                chat_url=None,
                timeout_s=5.0,
                poll_interval_ms=10,
                settle_ms=20,
                headed=False,
                max_concurrency=1,
                ui_mode=None,
                on_action_event=collected.append,
            )
        )

    assert [(e.id, e.status) for e in collected if e.id == "tc-crash"] == [
        ("tc-crash", "running"),
        ("tc-crash", "error"),
    ]
    assert "unexpected browser crash" in collected[-1].detail
