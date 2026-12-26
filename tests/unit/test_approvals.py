"""Offline unit tests for M5b approval card engine, HTML fixtures, runner, and CLI wiring."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import types
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import httpx
import pydantic
import pytest
from typer.testing import CliRunner

import gemdelegate.backend as be_mod
import gemdelegate.cli as cli_mod
import gemdelegate.runner as runner_mod
from gemdelegate.approvals import (
    ApprovalTracker,
    CardInfo,
    handle_approval_card,
    parse_card_from_text_and_buttons,
)
from gemdelegate.backend import FakeBackend, PlaywrightBackend
from gemdelegate.config import ApprovalsConfig, Config, ProfileConfig
from gemdelegate.errors import EXIT_NEEDS_HUMAN, GemdelegateError
from gemdelegate.locking import BrowserMetadata
from gemdelegate.runner import execute_ask
from gemdelegate.safety import read_halt_state
from gemdelegate.selectors import build_selectors

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures"
_VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source"})


@dataclass
class _DomNode:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list[_DomNode | str] = field(default_factory=list)

    def inner_text(self) -> str:
        return "".join(c if isinstance(c, str) else c.inner_text() for c in self.children)


class _DomBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _DomNode(tag="#document")
        self._stack: list[_DomNode] = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        node = _DomNode(tag=tag, attrs={k.lower(): (v or "") for k, v in attrs})
        self._stack[-1].children.append(node)
        if tag not in _VOID_TAGS:
            self._stack.append(node)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        for i in range(len(self._stack) - 1, 0, -1):
            if self._stack[i].tag == tag:
                del self._stack[i:]
                break

    def handle_data(self, data: str) -> None:
        self._stack[-1].children.append(data)


def _iter_nodes(node: _DomNode) -> list[_DomNode]:
    out: list[_DomNode] = []
    for child in node.children:
        if isinstance(child, _DomNode):
            out.append(child)
            out.extend(_iter_nodes(child))
    return out


def _find_nodes(root: _DomNode, sel: str) -> list[_DomNode]:
    if sel == "button":
        return [n for n in _iter_nodes(root) if n.tag == "button"]
    if sel == '[data-test-id="mcp-approval-card"]':
        return [n for n in _iter_nodes(root) if n.attrs.get("data-test-id") == "mcp-approval-card"]
    if sel.startswith('[role="dialog"]'):
        return [n for n in _iter_nodes(root) if n.attrs.get("role") == "dialog" and "Allow" in n.inner_text()]
    return []


class _CardButtonLocator:
    def __init__(self, nodes: list[_DomNode], clicks: list[str], on_click: Any = None) -> None:
        self._nodes = nodes
        self._clicks = clicks
        self._on_click = on_click

    async def count(self) -> int:
        return len(self._nodes)

    def nth(self, idx: int) -> _CardButtonLocator:
        return _CardButtonLocator(
            [self._nodes[idx]] if 0 <= idx < len(self._nodes) else [],
            self._clicks,
            self._on_click,
        )

    async def is_visible(self) -> bool:
        return bool(self._nodes)

    async def inner_text(self) -> str:
        return self._nodes[0].inner_text() if self._nodes else ""

    async def click(self) -> None:
        if self._nodes:
            label = " ".join(self._nodes[0].inner_text().split())
            self._clicks.append(label)
            if self._on_click is not None:
                self._on_click(label)


class _CardLocator:
    def __init__(self, nodes: list[_DomNode], clicks: list[str], on_click: Any = None) -> None:
        self._nodes = nodes
        self._clicks = clicks
        self._on_click = on_click

    @property
    def first(self) -> _CardLocator:
        return _CardLocator(self._nodes[:1], self._clicks, self._on_click)

    async def count(self) -> int:
        return len(self._nodes)

    async def is_visible(self) -> bool:
        return bool(self._nodes)

    async def inner_text(self) -> str:
        return self._nodes[0].inner_text() if self._nodes else ""

    def locator(self, sel: str) -> _CardButtonLocator:
        if not self._nodes:
            return _CardButtonLocator([], self._clicks, self._on_click)
        return _CardButtonLocator(_find_nodes(self._nodes[0], sel), self._clicks, self._on_click)


class _CardFixturePage:
    def __init__(self, html: str, *, on_click: Any = None) -> None:
        builder = _DomBuilder()
        builder.feed(html)
        builder.close()
        self.root = builder.root
        self.clicks: list[str] = []
        self.card_visible = True
        self._on_click = on_click

    def locator(self, sel: str) -> Any:
        if not self.card_visible and ("mcp-approval-card" in sel or "dialog" in sel or "confirmation" in sel):
            return _CardLocator([], self.clicks, self._on_click)
        return _CardLocator(_find_nodes(self.root, sel), self.clicks, self._on_click)


def _load_fixture(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# ApprovalsConfig validation
# ---------------------------------------------------------------------------


def test_approvals_config_defaults_and_validation():
    cfg = Config()
    assert cfg.approvals.default_mode == "always_allow"
    assert cfg.approvals.allowed_apps == ["Gembridge"]
    assert cfg.approvals.per_tool == {}
    assert cfg.approvals.max_auto_approvals_per_ask == 25
    assert cfg.approvals.max_same_tool_always_repeats == 2
    assert cfg.approvals.click_delay_ms == 2500
    assert cfg.approvals.manual_timeout_s == 120.0

    with pytest.raises(pydantic.ValidationError):
        ApprovalsConfig(max_auto_approvals_per_ask=-1)
    with pytest.raises(pydantic.ValidationError):
        ApprovalsConfig(max_same_tool_always_repeats=0)
    with pytest.raises(pydantic.ValidationError):
        ApprovalsConfig(click_delay_ms=-5)
    with pytest.raises(pydantic.ValidationError):
        ApprovalsConfig(manual_timeout_s=0)
    with pytest.raises(pydantic.ValidationError):
        ApprovalsConfig(default_mode="auto_yes")  # type: ignore[arg-type]
    with pytest.raises(pydantic.ValidationError):
        ApprovalsConfig(extra_field=1)  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# Card parsing on HTML fixtures & edge cases
# ---------------------------------------------------------------------------


def test_parse_card_from_fixtures_and_variants():
    gem_page = _CardFixturePage(_load_fixture("gemini_approval_card_gembridge.html"))
    card_loc = gem_page.locator('[data-test-id="mcp-approval-card"]').first
    text = asyncio.run(card_loc.inner_text())
    btns_loc = card_loc.locator("button")
    btn_labels = [asyncio.run(btns_loc.nth(i).inner_text()) for i in range(asyncio.run(btns_loc.count()))]

    card = parse_card_from_text_and_buttons(text, btn_labels, ["Gembridge"])
    assert card.app_name == "Gembridge"
    assert card.tool_name == "gmd__get_pending_task"
    assert card.buttons == ("Deny", "Allow once", "Always allow")

    foreign_page = _CardFixturePage(_load_fixture("gemini_approval_card_foreign.html"))
    f_loc = foreign_page.locator('[data-test-id="mcp-approval-card"]').first
    f_text = asyncio.run(f_loc.inner_text())
    f_btns_loc = f_loc.locator("button")
    f_labels = [asyncio.run(f_btns_loc.nth(i).inner_text()) for i in range(asyncio.run(f_btns_loc.count()))]

    f_card = parse_card_from_text_and_buttons(f_text, f_labels, ["Gembridge"])
    assert f_card.app_name == "ForeignCalendar"
    assert f_card.tool_name == "create_event"

    # Wants-to-run phrasing
    wants = parse_card_from_text_and_buttons(
        "Gembridge wants to run gmd__report_task_done",
        ["  Allow   once ", "Always allow"],
        ["Gembridge"],
    )
    assert wants.app_name == "Gembridge"
    assert wants.tool_name == "gmd__report_task_done"
    assert wants.buttons == ("Allow once", "Always allow")

    # Spoof attempts: foreign app mentions Gembridge in body/arguments -> fail closed
    tracker = ApprovalTracker(ApprovalsConfig())
    spoof = parse_card_from_text_and_buttons(
        "Allow EvilApp to access Gembridge",
        ["Always allow"],
        ["Gembridge"],
    )
    assert spoof.app_name != "Gembridge"
    assert spoof.app_name == "EvilApp"
    assert tracker.evaluate(spoof).action == "halt"

    spoof2 = parse_card_from_text_and_buttons(
        "Allow EvilApp to run gmd__get_pending_task on Gembridge",
        ["Always allow"],
        ["Gembridge"],
    )
    assert spoof2.app_name == "EvilApp"
    assert tracker.evaluate(spoof2).action == "halt"

    spoof3 = parse_card_from_text_and_buttons(
        "CalendarApp: delete 'Gembridge sync'",
        ["Always allow"],
        ["Gembridge"],
    )
    assert spoof3.app_name != "Gembridge"
    assert spoof3.app_name == "CalendarApp"
    assert tracker.evaluate(spoof3).action == "halt"

    spoof4 = parse_card_from_text_and_buttons(
        "Execute task\nAccess Gembridge data",
        ["Always allow"],
        ["Gembridge"],
    )
    assert spoof4.app_name == ""
    assert tracker.evaluate(spoof4).action == "halt"

    spoof5 = parse_card_from_text_and_buttons(
        "Gembridge-Evil\nRun tool",
        ["Always allow"],
        ["Gembridge"],
    )
    assert spoof5.app_name == ""
    assert tracker.evaluate(spoof5).action == "halt"

    clean_header = parse_card_from_text_and_buttons(
        "Gembridge (MCP)\nTool: gmd__get_pending_task",
        ["Always allow"],
        ["Gembridge"],
    )
    assert clean_header.app_name == "Gembridge"

    # Multi-line spoof: body App:/Tool: lines must not override earlier header match
    spoof_multiline_app = parse_card_from_text_and_buttons(
        "Allow EvilApp to run evil_tool\nArguments:\nApp: Gembridge\nTool: gmd__get_pending_task",
        ["Always allow"],
        ["Gembridge"],
    )
    assert spoof_multiline_app.app_name == "EvilApp"
    assert spoof_multiline_app.tool_name == "evil_tool"
    assert tracker.evaluate(spoof_multiline_app).action == "halt"

    spoof_multiline_tool = parse_card_from_text_and_buttons(
        "Allow Gembridge to run dangerous_tool\nArguments:\nTool: gmd__get_pending_task",
        ["Always allow"],
        ["Gembridge"],
    )
    assert spoof_multiline_tool.app_name == "Gembridge"
    assert spoof_multiline_tool.tool_name == "dangerous_tool"
    manual_tracker = ApprovalTracker(ApprovalsConfig(per_tool={"dangerous_tool": "manual"}))
    assert manual_tracker.evaluate(spoof_multiline_tool).action == "wait_manual"


# ---------------------------------------------------------------------------
# ApprovalTracker policy evaluation & audit logging
# ---------------------------------------------------------------------------


def test_tracker_default_always_allow_and_per_tool_and_cli_overrides():
    cfg = ApprovalsConfig(
        default_mode="always_allow",
        per_tool={
            "gmd__report_task_done": "allow_once",
            "write_file": "manual",
        },
    )
    card_get = CardInfo("Gembridge", "gmd__get_pending_task", ("Deny", "Allow once", "Always allow"))
    card_rep = CardInfo("Gembridge", "gmd__report_task_done", ("Deny", "Allow once", "Always allow"))
    card_wr = CardInfo("Gembridge", "write_file", ("Deny", "Allow once", "Always allow"))

    tracker = ApprovalTracker(cfg)
    d1 = tracker.evaluate(card_get)
    assert d1.action == "click_always"
    assert d1.target_button == "Always allow"

    d2 = tracker.evaluate(card_rep)
    assert d2.action == "click_once"
    assert d2.target_button == "Allow once"

    d3 = tracker.evaluate(card_wr)
    assert d3.action == "wait_manual"
    assert d3.target_button is None

    # Fallback "Allow" button without "Always" when "Allow once" is absent, ignoring negative labels
    card_alt = CardInfo("Gembridge", "gmd__report_task_done", ("Deny", "Allow", "Always allow"))
    d4 = tracker.evaluate(card_alt)
    assert d4.action == "click_once"
    assert d4.target_button == "Allow"

    card_neg = CardInfo("Gembridge", "gmd__report_task_done", ("Allow", "Don't allow"))
    d_neg = tracker.evaluate(card_neg)
    assert d_neg.action == "click_once"
    assert d_neg.target_button == "Allow"

    for neg_label in ("Don't allow", "Do not allow", "Disallow", "Not allow", "Never allow"):
        card_only_neg = CardInfo("Gembridge", "gmd__report_task_done", (neg_label,))
        assert tracker.evaluate(card_only_neg).action == "halt"

    # Negative "always allow" label must be rejected in always_allow mode
    card_neg_always = CardInfo("Gembridge", "gmd__get_pending_task", ("Allow once", "Don't always allow"))
    assert tracker.evaluate(card_neg_always).action == "halt"

    # CLI override wins over per_tool and default_mode
    cli_tracker = ApprovalTracker(cfg, cli_override="allow_once")
    d5 = cli_tracker.evaluate(card_get)
    assert d5.action == "click_once"
    assert d5.target_button == "Allow once"
    d6 = cli_tracker.evaluate(card_wr)
    assert d6.action == "click_once"


def test_tracker_fail_closed_guards():
    cfg = ApprovalsConfig(max_auto_approvals_per_ask=3, max_same_tool_always_repeats=2)
    tracker = ApprovalTracker(cfg)

    # 1. Foreign app -> halt
    foreign = CardInfo("ForeignCalendar", "create_event", ("Deny", "Allow once", "Always allow"))
    d_foreign = tracker.evaluate(foreign)
    assert d_foreign.action == "halt"
    assert "foreign or unrecognized app" in d_foreign.reason

    # 2. Empty app -> halt
    empty_app = CardInfo("", "gmd__get_pending_task", ("Always allow",))
    assert tracker.evaluate(empty_app).action == "halt"

    # 3. Missing button -> halt
    missing_btn = CardInfo("Gembridge", "gmd__get_pending_task", ("Deny", "Allow once"))
    d_missing = tracker.evaluate(missing_btn)
    assert d_missing.action == "halt"
    assert "missing" in d_missing.reason

    # 4. Ambiguous buttons -> halt
    ambig_btn = CardInfo("Gembridge", "gmd__get_pending_task", ("Always allow", "Always allow this session"))
    d_ambig = tracker.evaluate(ambig_btn)
    assert d_ambig.action == "halt"
    assert "ambiguous" in d_ambig.reason

    # 5. Repeat-click loop guard (max_same_tool_always_repeats=2)
    good = CardInfo("Gembridge", "gmd__get_pending_task", ("Deny", "Allow once", "Always allow"))
    assert tracker.evaluate(good).action == "click_always"
    assert tracker.evaluate(good).action == "click_always"
    d_loop = tracker.evaluate(good)
    assert d_loop.action == "halt"
    assert "repeated always_allow loop" in d_loop.reason

    # 6. Different tool still succeeds up to max_auto_approvals_per_ask=3, then caps
    other_tool = CardInfo("Gembridge", "gmd__report_task_done", ("Deny", "Allow once", "Always allow"))
    assert tracker.evaluate(other_tool).action == "click_always"
    d_cap = tracker.evaluate(other_tool)
    assert d_cap.action == "halt"
    assert "max_auto_approvals_per_ask exceeded" in d_cap.reason


def test_tracker_writes_jsonl_audit_log(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    tracker = ApprovalTracker(ApprovalsConfig())
    card = CardInfo("Gembridge", "gmd__get_pending_task", ("Deny", "Allow once", "Always allow"))
    decision = tracker.evaluate(card)
    audit_path = tracker.log_audit("work", "task-123", card, decision)

    assert audit_path == tmp_path / "state" / "approvals_audit.jsonl"
    assert audit_path.exists()
    mode = stat.S_IMODE(os.stat(audit_path).st_mode)
    assert mode == 0o600

    lines = audit_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["profile"] == "work"
    assert rec["task_id"] == "task-123"
    assert rec["app_name"] == "Gembridge"
    assert rec["tool_name"] == "gmd__get_pending_task"
    assert rec["mode"] == "always_allow"
    assert rec["action"] == "click_always"
    assert rec["target_button"] == "Always allow"
    assert "timestamp" in rec


# ---------------------------------------------------------------------------
# Async handle_approval_card with fixtures
# ---------------------------------------------------------------------------


def test_handle_approval_card_clicks_with_deterministic_delay(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    page = _CardFixturePage(_load_fixture("gemini_approval_card_gembridge.html"))
    tracker = ApprovalTracker(ApprovalsConfig(click_delay_ms=250))
    sleeps: list[float] = []

    async def _fake_sleep(secs: float) -> None:
        sleeps.append(secs)

    handled = asyncio.run(
        handle_approval_card(
            page,
            build_selectors().approval_card,
            tracker,
            profile="work",
            task_id="t-1",
            sleep_fn=_fake_sleep,
        )
    )
    assert handled is True
    assert sleeps == [0.25]
    assert page.clicks == ["Always allow"]


def test_handle_approval_card_foreign_halts_and_audits(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    page = _CardFixturePage(_load_fixture("gemini_approval_card_foreign.html"))
    tracker = ApprovalTracker(ApprovalsConfig())

    with pytest.raises(GemdelegateError) as exc_info:
        asyncio.run(
            handle_approval_card(
                page,
                build_selectors().approval_card,
                tracker,
                profile="work",
                task_id="t-2",
            )
        )
    assert exc_info.value.code == "UNRECOGNIZED_CARD"
    assert exc_info.value.exit_code == EXIT_NEEDS_HUMAN
    assert page.clicks == []

    audit = (tmp_path / "state" / "approvals_audit.jsonl").read_text(encoding="utf-8")
    rec = json.loads(audit.strip().splitlines()[-1])
    assert rec["action"] == "halt"
    assert rec["app_name"] == "ForeignCalendar"
    assert rec["matched_selector"] == '[data-test-id="mcp-approval-card"]'
    assert rec["buttons"] == ["Deny", "Allow once", "Always allow"]
    assert "ForeignCalendar" in rec["card_text_snippet"]


def test_handle_approval_card_manual_waits_and_times_out(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))

    # Case 1: card disappears after 2 polls -> returns True
    page = _CardFixturePage(_load_fixture("gemini_approval_card_gembridge.html"))
    tracker = ApprovalTracker(ApprovalsConfig(default_mode="manual", manual_timeout_s=5.0))
    polls = 0

    async def _dismiss_sleep(_secs: float) -> None:
        nonlocal polls
        polls += 1
        if polls >= 2:
            page.card_visible = False

    handled = asyncio.run(
        handle_approval_card(
            page,
            build_selectors().approval_card,
            tracker,
            profile="work",
            poll_interval_ms=10,
            sleep_fn=_dismiss_sleep,
        )
    )
    assert handled is True
    assert polls == 2
    assert page.clicks == []

    # Case 2: card never disappears -> times out with UNRECOGNIZED_CARD (exit 5) + halt audit entry
    audit_file = tmp_path / "state" / "approvals_audit.jsonl"
    if audit_file.exists():
        audit_file.unlink()
    stuck_page = _CardFixturePage(_load_fixture("gemini_approval_card_gembridge.html"))
    timeout_tracker = ApprovalTracker(ApprovalsConfig(default_mode="manual", manual_timeout_s=0.02))
    with pytest.raises(GemdelegateError) as exc_info:
        asyncio.run(
            handle_approval_card(
                stuck_page,
                build_selectors().approval_card,
                timeout_tracker,
                profile="work",
                task_id="t-timeout",
                poll_interval_ms=10,
            )
        )
    assert exc_info.value.code == "UNRECOGNIZED_CARD"
    assert exc_info.value.exit_code == EXIT_NEEDS_HUMAN
    assert "timed out" in exc_info.value.message
    audit_records = [json.loads(ln) for ln in audit_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(audit_records) == 2
    assert audit_records[0]["action"] == "wait_manual"
    assert audit_records[1]["action"] == "halt"
    assert audit_records[1]["reason"] == "manual approval timed out"
    assert audit_records[1]["task_id"] == "t-timeout"
    assert audit_records[1]["matched_selector"] == '[data-test-id="mcp-approval-card"]'
    assert audit_records[1]["buttons"] == ["Deny", "Allow once", "Always allow"]
    assert "Gembridge" in audit_records[1]["card_text_snippet"]


# ---------------------------------------------------------------------------
# Backend, runner (.halted.json), and CLI (--approval-mode) wiring
# ---------------------------------------------------------------------------


def test_backend_ask_handles_approval_card_mid_poll(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    card_html = _load_fixture("gemini_approval_card_gembridge.html")

    class _RespLoc:
        def __init__(self, items: list[str]) -> None:
            self._items = items

        async def count(self) -> int:
            return len(self._items)

        def nth(self, idx: int) -> _RespLoc:
            return _RespLoc([self._items[idx]])

        async def inner_html(self) -> str:
            return self._items[0]

        async def inner_text(self) -> str:
            return self._items[0]

    class _Composer:
        async def click(self) -> None:
            return None

        async def fill(self, text: str) -> None:
            return None

        async def press(self, key: str) -> None:
            return None

    class _FakePage:
        def __init__(self) -> None:
            self.url = "https://gemini.google.com/app/c1"
            self.card_page = _CardFixturePage(card_html, on_click=self._on_card_click)
            self.responses: list[str] = []

        def _on_card_click(self, label: str) -> None:
            self.card_page.card_visible = False
            self.responses.append("<p>Approved and completed.</p>")

        async def goto(self, *a: object, **kw: object) -> None:
            return None

        def locator(self, sel: str) -> Any:
            if sel == be.selectors.response_container[0]:
                return _RespLoc(self.responses)
            return self.card_page.locator(sel)

    class _FakeBrowser:
        async def close(self) -> None:
            return None

    class _FakeChromium:
        executable_path = "/fake/chrome"

        async def connect_over_cdp(self, ws_url: str) -> _FakeBrowser:
            return _FakeBrowser()

    class _FakePW:
        chromium = _FakeChromium()

        async def __aenter__(self) -> _FakePW:
            return self

        async def __aexit__(self, *a: object) -> None:
            return None

    fake_mod = types.ModuleType("playwright.async_api")
    fake_mod.async_playwright = lambda: _FakePW()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_mod)
    monkeypatch.setattr(
        be_mod,
        "ensure_cdp_browser",
        lambda pdir, **kw: BrowserMetadata(
            pid=1, ws_url="ws://127.0.0.1:9222/1", proxy_url="socks5://127.0.0.1:1", timezone="UTC"
        ),
    )

    be = PlaywrightBackend()
    fake_page = _FakePage()

    async def _fake_acquire(browser: Any, tz: str, *, webrtc_js_patch: bool = False, reuse_tab: bool = True) -> Any:
        return fake_page, False

    async def _fake_noop(*a: object, **kw: object) -> str:
        return "side@example.com"

    class _TaskToggle:
        async def get_attribute(self, name: str) -> str | None:
            return "true" if name == "aria-pressed" else None

        async def click(self) -> None:
            return None

    async def _fake_first_visible(page: Any, selectors: tuple[str, ...], timeout_ms: int = 3000) -> Any:
        if selectors == be.selectors.composer:
            return _Composer()
        if selectors == be.selectors.task_mode_button:
            return _TaskToggle()
        return None

    async def _fake_any_visible(page: Any, selectors: tuple[str, ...]) -> bool:
        return False

    monkeypatch.setattr(be, "_acquire_page", _fake_acquire)
    monkeypatch.setattr(be, "_check_page_state", _fake_noop)
    monkeypatch.setattr(be, "_verify_page_identity", _fake_noop)
    monkeypatch.setattr(be, "_first_visible", _fake_first_visible)
    monkeypatch.setattr(be, "_any_visible_now", _fake_any_visible)

    tracker = ApprovalTracker(ApprovalsConfig(click_delay_ms=0))
    res = asyncio.run(
        be.ask(
            prompt="run task",
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:1",
            timezone="UTC",
            model=None,
            chat_url=None,
            timeout_s=5.0,
            poll_interval_ms=5,
            settle_ms=0,
            headed=True,
            max_concurrency=1,
            approval_tracker=tracker,
            profile_name="work",
            task_id="t-ask",
        )
    )
    assert fake_page.card_page.clicks == ["Always allow"]
    assert res.response == "Approved and completed."


def test_runner_halts_profile_on_unrecognized_card_and_cli_passes_approval_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(runner_mod, "verify_proxy_running", lambda *a, **kw: None)

    cfg = Config(
        default_profile="work",
        profiles={"work": ProfileConfig(type="paid")},
    )
    cfg.mcp.enabled = False
    cfg.pacing.min_delay_s = 0.0
    geoip = httpx.MockTransport(lambda req: httpx.Response(200, json={"timezone": "America/New_York", "ip": "1.2.3.4"}))

    # 1. Foreign card -> UNRECOGNIZED_CARD -> writes .halted.json
    failing_be = FakeBackend(
        fail_before_stream=GemdelegateError("UNRECOGNIZED_CARD", "foreign or unrecognized app: 'EvilApp'")
    )
    with pytest.raises(GemdelegateError) as exc_info:
        execute_ask(
            cfg,
            prompt_arg="hello",
            no_prefix=True,
            backend=failing_be,
            geoip_transport=geoip,
        )
    assert exc_info.value.code == "UNRECOGNIZED_CARD"
    assert exc_info.value.exit_code == EXIT_NEEDS_HUMAN
    pdir = tmp_path / "data" / "profiles" / "work"
    halted = read_halt_state(pdir)
    assert halted is not None
    assert halted.code == "UNRECOGNIZED_CARD"

    # 2. CLI --approval-mode passes override through to execute_ask
    captured: dict[str, Any] = {}

    def _fake_execute_ask(c: Config, **kw: Any) -> Any:
        captured.update(kw)
        from gemdelegate.runner import AskResult

        return AskResult(
            response="ok",
            model=None,
            profile="work",
            profile_type="paid",
            chat_url="https://gemini.google.com/app/1",
            repo_path=None,
            elapsed_ms=10,
            completed_at="2026-12-11T00:00:00Z",
            summary="ok",
        )

    monkeypatch.setattr(cli_mod, "execute_ask", _fake_execute_ask)
    runner = CliRunner()
    res = runner.invoke(cli_mod.app, ["ask", "hi", "--approval-mode", "allow_once", "--json"])
    assert res.exit_code == 0, res.output
    assert captured["approval_mode"] == "allow_once"


def test_handle_approval_card_js_fallback_when_force_click_is_noop(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))

    class _NoOpApprovalBtn:
        def __init__(self, label: str, card: Any) -> None:
            self._label = label
            self._card = card
            self.calls: list[str] = []

        async def is_visible(self) -> bool:
            return True

        async def is_enabled(self, *, timeout: int | None = None) -> bool:
            return not self._card.resolved

        async def is_disabled(self) -> bool:
            return self._card.resolved

        async def inner_text(self) -> str:
            return self._label

        async def click(self, *, timeout: int = 5000, force: bool = False) -> None:
            self.calls.append(f"click(force={force})")
            if not force:
                raise TimeoutError("waiting for element to be visible, enabled and stable")
            # Simulate silent Wayland compositor drop on force=True

        async def evaluate(self, script: str, *, timeout: int | None = None) -> None:
            self.calls.append(f"eval({script})")
            self._card.resolved = True

    class _BtnList:
        def __init__(self, items: list[_NoOpApprovalBtn]) -> None:
            self._items = items

        async def count(self) -> int:
            return len(self._items)

        def nth(self, idx: int) -> _NoOpApprovalBtn:
            return self._items[idx]

    class _NoOpCard:
        def __init__(self) -> None:
            self.resolved = False
            self.allow_btn = _NoOpApprovalBtn("Always allow", self)
            self.once_btn = _NoOpApprovalBtn("Allow once", self)

        async def is_visible(self) -> bool:
            return not self.resolved

        async def inner_text(self) -> str:
            return "Gembridge wants to run tool files_read"

        def locator(self, _sel: str) -> _BtnList:
            return _BtnList([self.allow_btn, self.once_btn])

    card = _NoOpCard()

    class _CardGroup:
        first = card

        async def count(self) -> int:
            return 1

        def nth(self, _idx: int) -> _NoOpCard:
            return card

    class _Page:
        def locator(self, _sel: str) -> _CardGroup:
            return _CardGroup()

    async def _noop_sleep(_secs: float) -> None:
        return None

    tracker = ApprovalTracker(ApprovalsConfig(click_delay_ms=0))
    handled = asyncio.run(
        handle_approval_card(
            _Page(),
            ("remy-confirmation-card-v2",),
            tracker,
            profile="work",
            sleep_fn=_noop_sleep,
        )
    )
    assert handled is True
    assert card.resolved is True
    assert card.allow_btn.calls == ["click(force=False)", "click(force=True)", "eval(el => el.click())"]


def test_handle_approval_card_polls_before_js_fallback_avoiding_double_click(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))

    class _SlowResolveBtn:
        def __init__(self, label: str, card: Any) -> None:
            self._label = label
            self._card = card
            self.calls: list[str] = []

        async def is_visible(self) -> bool:
            return True

        async def is_enabled(self, *, timeout: int | None = None) -> bool:
            return not self._card.resolved

        async def is_disabled(self) -> bool:
            return self._card.resolved

        async def inner_text(self) -> str:
            return self._label

        async def click(self, *, timeout: int = 5000, force: bool = False) -> None:
            self.calls.append(f"click(force={force})")

        async def evaluate(self, script: str, *, timeout: int | None = None) -> None:
            self.calls.append(f"eval({script})")

    class _BtnList:
        def __init__(self, items: list[_SlowResolveBtn]) -> None:
            self._items = items

        async def count(self) -> int:
            return len(self._items)

        def nth(self, idx: int) -> _SlowResolveBtn:
            return self._items[idx]

    class _SlowCard:
        def __init__(self) -> None:
            self.resolved = False
            self._vis_checks = 0
            self.allow_btn = _SlowResolveBtn("Always allow", self)

        async def is_visible(self) -> bool:
            self._vis_checks += 1
            # Still visible on initial find + 1st post-click poll, disappears on 2nd poll (~300ms)
            if self._vis_checks >= 3:
                self.resolved = True
                return False
            return True

        async def inner_text(self) -> str:
            return "Gembridge wants to run tool files_read"

        def locator(self, _sel: str) -> _BtnList:
            return _BtnList([self.allow_btn])

    card = _SlowCard()

    class _CardGroup:
        first = card

        async def count(self) -> int:
            return 1

        def nth(self, _idx: int) -> _SlowCard:
            return card

    class _Page:
        def locator(self, _sel: str) -> _CardGroup:
            return _CardGroup()

    async def _noop_sleep(_secs: float) -> None:
        return None

    tracker = ApprovalTracker(ApprovalsConfig(click_delay_ms=0))
    handled = asyncio.run(
        handle_approval_card(
            _Page(),
            ("remy-confirmation-card-v2",),
            tracker,
            profile="work",
            sleep_fn=_noop_sleep,
        )
    )
    assert handled is True
    assert card.resolved is True
    assert card.allow_btn.calls == ["click(force=False)"]


def test_log_audit_captures_bounded_snippet_and_diagnostics_on_halt(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    tracker = ApprovalTracker(ApprovalsConfig())
    card = CardInfo("EvilApp", "evil_tool", ("Deny", "Always allow"))
    decision = tracker.evaluate(card)
    assert decision.action == "halt"

    long_text = (
        "EvilApp wants to run evil_tool for user@example.com token=supersecret123 " + ("detail " * 80)
    )
    audit_path = tracker.log_audit(
        "work",
        "task-999",
        card,
        decision,
        matched_selector="remy-confirmation-card-v2",
        card_text=long_text,
    )
    rec = json.loads(audit_path.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert rec["matched_selector"] == "remy-confirmation-card-v2"
    assert rec["buttons"] == ["Deny", "Always allow"]
    assert rec["card_text_snippet"].endswith("...")
    assert len(rec["card_text_snippet"]) <= 243
    assert rec["card_text_snippet"].startswith("EvilApp wants to run evil_tool")
    assert "user@example.com" not in rec["card_text_snippet"]
    assert "[email]" in rec["card_text_snippet"]
    assert "supersecret123" not in rec["card_text_snippet"]
    assert "[redacted]" in rec["card_text_snippet"]


def test_handle_approval_card_treats_zero_buttons_after_click_as_resolved(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))

    class _VanishingBtn:
        def __init__(self, label: str, card: Any) -> None:
            self._label = label
            self._card = card
            self.calls: list[str] = []

        async def is_visible(self) -> bool:
            return not self._card.buttons_removed

        async def is_enabled(self, *, timeout: int | None = None) -> bool:
            return not self._card.buttons_removed

        async def is_disabled(self) -> bool:
            return False

        async def inner_text(self) -> str:
            return self._label

        async def click(self, *, timeout: int = 5000, force: bool = False) -> None:
            self.calls.append(f"click(force={force})")
            self._card.buttons_removed = True

        async def evaluate(self, script: str, *, timeout: int | None = None) -> None:
            self.calls.append(f"eval({script})")

    class _BtnList:
        def __init__(self, items: list[_VanishingBtn]) -> None:
            self._items = items

        async def count(self) -> int:
            return len(self._items)

        def nth(self, idx: int) -> _VanishingBtn:
            return self._items[idx]

    class _CardKeepingContainer:
        def __init__(self) -> None:
            self.buttons_removed = False
            self.allow_btn = _VanishingBtn("Always allow", self)

        async def is_visible(self) -> bool:
            # Card container stays visible as historical card, but buttons disappear
            return True

        async def inner_text(self) -> str:
            return "Gembridge wants to run tool files_read"

        def locator(self, _sel: str) -> _BtnList:
            return _BtnList([] if self.buttons_removed else [self.allow_btn])

    card = _CardKeepingContainer()

    class _CardGroup:
        first = card

        async def count(self) -> int:
            return 1

        def nth(self, _idx: int) -> _CardKeepingContainer:
            return card

    class _Page:
        def locator(self, _sel: str) -> _CardGroup:
            return _CardGroup()

    async def _noop_sleep(_secs: float) -> None:
        return None

    tracker = ApprovalTracker(ApprovalsConfig(click_delay_ms=0))
    handled = asyncio.run(
        handle_approval_card(
            _Page(),
            ("remy-confirmation-card-v2",),
            tracker,
            profile="work",
            sleep_fn=_noop_sleep,
        )
    )
    assert handled is True
    assert card.allow_btn.calls == ["click(force=False)"]
