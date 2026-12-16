"""Tests for Task 1: error codes, McpConfig extensions, gemlatch selector defaults, and dom_inspect updates."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pydantic
import pytest

from gemdelegate import dom_inspect as di
from gemdelegate.config import Config, McpConfig, SelectorsConfig, load_config
from gemdelegate.errors import (
    EXIT_ACCEPTANCE_FAILED,
    EXIT_COMPLETED_UNREPORTED,
    EXIT_GATE_MISMATCH,
    GemdelegateError,
    exit_code_for,
)
from gemdelegate.selectors import _DEFAULTS, build_selectors

FIXTURES = Path(__file__).parent / "fixtures"


class _FakeLoc:
    def __init__(self, count_val: int) -> None:
        self._count = count_val

    async def count(self) -> int:
        return self._count

    def nth(self, idx: int) -> _FakeLoc:
        return self

    async def is_visible(self) -> bool:
        return True


class _FakePage:
    def __init__(
        self, html: str, counts: dict[str, int] | None = None, url: str = "https://gemini.google.com/app"
    ) -> None:
        self._html = html
        self._counts = counts or {}
        self.url = url

    async def content(self) -> str:
        return self._html

    def locator(self, selector: str) -> _FakeLoc:
        return _FakeLoc(self._counts.get(selector, 0))


def test_new_exit_codes_and_error_mappings() -> None:
    assert EXIT_COMPLETED_UNREPORTED == 7
    assert EXIT_ACCEPTANCE_FAILED == 8
    assert EXIT_GATE_MISMATCH == 13

    assert exit_code_for("COMPLETED_UNREPORTED") == 7
    assert exit_code_for("ACCEPTANCE_FAILED") == 8
    assert exit_code_for("GATE_MISMATCH") == 13

    assert GemdelegateError("COMPLETED_UNREPORTED", "done without report").exit_code == 7
    assert GemdelegateError("ACCEPTANCE_FAILED", "checks failed").exit_code == 8
    assert GemdelegateError("GATE_MISMATCH", "wrong mode/model").exit_code == 13


def test_mcp_config_defaults_and_backwards_compatibility(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mcp = McpConfig()
    assert mcp.nudge_enabled is True
    assert mcp.nudge_wait_s == 30.0
    assert mcp.acceptance_timeout_s == 120.0
    assert mcp.acceptance_retries == 1
    assert mcp.tunnel_url == ""

    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.toml").write_text(
        '[mcp]\nenabled = true\napp_mention = "@Gembridge"\ntask_ttl_s = 600\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(cfg_dir))
    loaded = load_config()
    assert isinstance(loaded, Config)
    assert loaded.mcp.nudge_enabled is True
    assert loaded.mcp.nudge_wait_s == 30.0
    assert loaded.mcp.acceptance_timeout_s == 120.0
    assert loaded.mcp.acceptance_retries == 1
    assert loaded.mcp.tunnel_url == ""

    (cfg_dir / "config.toml").write_text('[mcp]\nunknown_new_field = "nope"\n', encoding="utf-8")
    with pytest.raises(GemdelegateError) as exc_info:
        load_config()
    assert exc_info.value.code == "CONFIG_ERROR"


def test_mcp_config_validators() -> None:
    assert McpConfig(nudge_wait_s=0.0).nudge_wait_s == 0.0
    assert McpConfig(acceptance_retries=0).acceptance_retries == 0
    assert McpConfig(tunnel_url="  https://my-host.ts.net/mcp  ").tunnel_url == "https://my-host.ts.net/mcp"
    assert McpConfig(tunnel_url="   ").tunnel_url == ""

    with pytest.raises(pydantic.ValidationError):
        McpConfig(nudge_wait_s=-0.1)

    with pytest.raises(pydantic.ValidationError):
        McpConfig(acceptance_timeout_s=0.0)

    with pytest.raises(pydantic.ValidationError):
        McpConfig(acceptance_timeout_s=-5.0)

    with pytest.raises(pydantic.ValidationError):
        McpConfig(acceptance_retries=-1)


def test_selector_defaults_preserve_order_and_append_gemlatch_fallbacks() -> None:
    assert _DEFAULTS.composer[:3] == (
        'rich-textarea div[contenteditable="true"]',
        'div[contenteditable="true"][role="textbox"]',
        'textarea[aria-label*="Enter a prompt"]',
    )
    assert _DEFAULTS.composer[3:] == (
        'div.ql-editor[contenteditable="true"]',
        "rich-textarea .ql-editor",
    )

    assert _DEFAULTS.send_button[:3] == (
        'button[aria-label*="Send message"]',
        'button[aria-label*="Send"]',
        'button[data-test-id="send-button"]',
    )
    assert _DEFAULTS.send_button[3:] == (
        "button.send-button",
        'button[aria-label*="Submit"]',
    )

    assert _DEFAULTS.model_picker_button[:3] == (
        'button[data-test-id="bard-mode-menu-button"]',
        'button[aria-label*="model"]',
        "bard-mode-switcher button",
    )
    assert _DEFAULTS.model_picker_button[3:] == (
        'button[aria-label*="mode"]',
        'button[data-test-id*="model"]',
    )

    assert _DEFAULTS.model_option[:3] == (
        '[role="menuitemradio"]',
        '[role="menuitem"]',
        "mat-option",
    )
    assert _DEFAULTS.model_option[3:] == (
        '[role="option"]',
        'button[role="menuitemradio"]',
    )

    assert _DEFAULTS.stop_button[:3] == (
        'button[aria-label*="Stop response"]',
        'button[aria-label*="Stop generating"]',
        'button[data-test-id="stop-button"]',
    )
    assert _DEFAULTS.stop_button[3:] == ('button[aria-label*="Stop"]',)

    overridden = build_selectors(SelectorsConfig(stop_button=["button.my-stop"]))
    assert overridden.stop_button[0] == "button.my-stop"
    assert overridden.stop_button[-1] == 'button[aria-label*="Stop"]'


def test_dom_inspect_identity_selectors_and_stop_button_field() -> None:
    assert di.IDENTITY_SELECTORS[:3] == (
        'a[href*="accounts.google.com"]',
        'button[aria-label*="@"]',
        "[data-email]",
    )
    assert di.IDENTITY_SELECTORS[3:] == (
        'a[aria-label*="Google Account"]',
        'button[aria-label*="Google Account"]',
    )
    assert di.CONFIG_FIELDS == (
        "task_mode_button",
        "composer",
        "send_button",
        "model_picker_button",
        "stop_button",
    )
    assert "stop_button" in di.ALL_FIELDS

    html = (FIXTURES / "gemini_thinking_and_tool.html").read_text(encoding="utf-8")
    nodes = di.parse_tree(di.sanitize_html(html))
    cands = di.generate_candidates("stop_button", nodes)
    sels = [c.selector for c in cands]
    assert 'button[data-test-id="stop-button"]' in sels
    assert 'button[aria-label="Stop response"]' in sels

    # Non-clickable element with "stop" in attribute must not be selected
    bad_nodes = di.parse_tree('<div data-test-id="stop-wrapper">Stop</div>')
    assert di.generate_candidates("stop_button", bad_nodes) == []

    # build_report proposes stop_button when configured selectors miss
    page = _FakePage(html, counts={'button[data-test-id="stop-button"]': 1})
    report, _ = asyncio.run(
        di.build_report(page, {"stop_button": ('button[aria-label="Missing"]',)}, profile="work")
    )
    stop_report = next(f for f in report.fields if f.name == "stop_button")
    assert stop_report.matched is False
    props = di.proposals(report)
    assert props["stop_button"] == ['button[data-test-id="stop-button"]']


def test_chat_mode_button_selectors_default_and_override() -> None:
    from gemdelegate.config import SelectorsConfig
    from gemdelegate.selectors import build_selectors

    s = build_selectors(SelectorsConfig(chat_mode_button=['button[aria-label="Custom Chat"]']))
    assert s.chat_mode_button[0] == 'button[aria-label="Custom Chat"]'
    assert any("Chat" in sel for sel in s.chat_mode_button[1:])
