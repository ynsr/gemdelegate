"""Tests for live Gemini remy-confirmation-card-v2 approval card detection and parsing."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from gemdelegate.approvals import ApprovalTracker, handle_approval_card, parse_card_from_text_and_buttons
from gemdelegate.config import ApprovalsConfig
from gemdelegate.selectors import build_selectors


def test_default_approval_card_selectors_include_remy_confirmation_card_v2():
    sels = build_selectors().approval_card
    assert "remy-confirmation-card-v2" in sels
    assert "gem-banner.remy-confirmation-card-v2" in sels


def test_parse_live_remy_card_extracts_app_and_let_gemini_use_tool():
    card_text = (
        "Gembridge\n\n"
        "Let Gemini use gmd report task done?\n\n"
        "Choose to let Gemini take action on this app without asking again. Review permissions\n\n"
        "Don't allow\nAllow once\nAlways allow"
    )
    info = parse_card_from_text_and_buttons(
        card_text,
        ["Don't allow", "Allow once", "Always allow"],
        known_apps=["Gembridge"],
    )
    assert info.app_name == "Gembridge"
    assert info.tool_name == "gmd report task done"

    tracker = ApprovalTracker(ApprovalsConfig(default_mode="always_allow", allowed_apps=["Gembridge"]))
    decision = tracker.evaluate(info)
    assert decision.action == "click_always"
    assert decision.target_button == "Always allow"


def test_handle_approval_card_skips_resolved_disabled_cards_and_clicks_active(tmp_path: Path):
    clicked: list[str] = []

    class _FakeBtn:
        def __init__(self, label: str, disabled: bool) -> None:
            self._label = label
            self._disabled = disabled

        async def is_visible(self) -> bool:
            return True

        async def inner_text(self) -> str:
            return self._label

        async def get_attribute(self, name: str) -> str | None:
            if name == "disabled":
                return "" if self._disabled else None
            if name == "aria-disabled":
                return "true" if self._disabled else None
            return None

        async def click(self) -> None:
            clicked.append(self._label)

    class _FakeBtnList:
        def __init__(self, btns: list[_FakeBtn]) -> None:
            self._btns = btns

        async def count(self) -> int:
            return len(self._btns)

        def nth(self, idx: int) -> _FakeBtn:
            return self._btns[idx]

    class _FakeCard:
        def __init__(self, text: str, btns: list[_FakeBtn]) -> None:
            self._text = text
            self._btns = btns

        async def is_visible(self) -> bool:
            return True

        async def inner_text(self) -> str:
            return self._text

        def locator(self, sel: str) -> Any:
            assert sel == "button"
            return _FakeBtnList(self._btns)

    class _FakeCardList:
        def __init__(self, cards: list[_FakeCard]) -> None:
            self._cards = cards

        @property
        def first(self) -> _FakeCard:
            return self._cards[0]

        async def count(self) -> int:
            return len(self._cards)

        def nth(self, idx: int) -> _FakeCard:
            return self._cards[idx]

    card_text = "Gembridge\n\nLet Gemini use gmd report task done?"
    resolved_card = _FakeCard(
        card_text,
        [_FakeBtn("Don't allow", True), _FakeBtn("Allow once", True), _FakeBtn("Always allow", True)],
    )
    active_card = _FakeCard(
        card_text,
        [_FakeBtn("Don't allow", False), _FakeBtn("Allow once", False), _FakeBtn("Always allow", False)],
    )

    class _FakePage:
        def __init__(self, cards: list[_FakeCard]) -> None:
            self._cards = cards

        def locator(self, sel: str) -> _FakeCardList:
            return _FakeCardList(self._cards if sel == "remy-confirmation-card-v2" else [])

    tracker = ApprovalTracker(
        ApprovalsConfig(default_mode="always_allow", allowed_apps=["Gembridge"], click_delay_ms=0),
        audit_path=tmp_path / "audit.jsonl",
    )

    # Only resolved/disabled card -> returns False (not an active card)
    handled_disabled = asyncio.run(
        handle_approval_card(_FakePage([resolved_card]), ("remy-confirmation-card-v2",), tracker)
    )
    assert handled_disabled is False
    assert clicked == []

    # Resolved card followed by active card -> skips resolved, clicks Always allow on active
    handled_active = asyncio.run(
        handle_approval_card(_FakePage([resolved_card, active_card]), ("remy-confirmation-card-v2",), tracker)
    )
    assert handled_active is True
    assert clicked == ["Always allow"]


def test_handle_approval_card_ignores_zero_button_and_non_actionable_cards(tmp_path: Path):
    """Regression test for #30: zero-button historical or non-actionable cards must not halt."""
    clicked: list[str] = []

    class _FakeBtn:
        def __init__(self, label: str, disabled: bool = False) -> None:
            self._label = label
            self._disabled = disabled

        async def is_visible(self) -> bool:
            return True

        async def inner_text(self) -> str:
            return self._label

        async def get_attribute(self, name: str) -> str | None:
            if name == "disabled":
                return "" if self._disabled else None
            return None

        async def click(self) -> None:
            clicked.append(self._label)

    class _FakeBtnList:
        def __init__(self, btns: list[_FakeBtn]) -> None:
            self._btns = btns

        async def count(self) -> int:
            return len(self._btns)

        def nth(self, idx: int) -> _FakeBtn:
            return self._btns[idx]

    class _FakeCard:
        def __init__(self, text: str, btns: list[_FakeBtn]) -> None:
            self._text = text
            self._btns = btns

        async def is_visible(self) -> bool:
            return True

        async def inner_text(self) -> str:
            return self._text

        def locator(self, sel: str) -> Any:
            assert sel == "button"
            return _FakeBtnList(self._btns)

    class _FakeCardList:
        def __init__(self, cards: list[_FakeCard]) -> None:
            self._cards = cards

        @property
        def first(self) -> _FakeCard:
            return self._cards[0]

        async def count(self) -> int:
            return len(self._cards)

        def nth(self, idx: int) -> _FakeCard:
            return self._cards[idx]

    class _FakePage:
        def __init__(self, cards: list[_FakeCard]) -> None:
            self._cards = cards

        def locator(self, sel: str) -> _FakeCardList:
            return _FakeCardList(self._cards if sel == "remy-confirmation-card-v2" else [])

    audit_path = tmp_path / "audit.jsonl"
    tracker = ApprovalTracker(
        ApprovalsConfig(default_mode="always_allow", allowed_apps=["Gembridge"], click_delay_ms=0),
        audit_path=audit_path,
    )

    zero_btn_empty = _FakeCard("", [])
    zero_btn_historical = _FakeCard("Gembridge\nAllowed", [])
    non_actionable = _FakeCard("Gembridge\nReview permissions", [_FakeBtn("Review permissions")])
    active_card = _FakeCard(
        "Gembridge\n\nLet Gemini use gmd report task done?",
        [_FakeBtn("Don't allow"), _FakeBtn("Allow once"), _FakeBtn("Always allow")],
    )

    # Zero-button empty/historical and non-actionable cards alone -> ignored (False, no halt, no audit)
    for card in (zero_btn_empty, zero_btn_historical, non_actionable):
        assert (
            asyncio.run(
                handle_approval_card(_FakePage([card]), ("remy-confirmation-card-v2",), tracker)
            )
            is False
        )
    assert clicked == []
    assert not audit_path.exists()

    # Followed by an active card -> skips inactive cards and clicks active card
    handled = asyncio.run(
        handle_approval_card(
            _FakePage([zero_btn_empty, non_actionable, active_card]),
            ("remy-confirmation-card-v2",),
            tracker,
        )
    )
    assert handled is True
    assert clicked == ["Always allow"]


def test_handle_approval_card_retries_once_on_empty_text_mid_mount_and_ignores_persistent_empty(
    tmp_path: Path,
):
    """Regression test for #30: retry once on transient empty card_text; ignore if still empty."""
    clicked: list[str] = []
    sleeps: list[float] = []

    async def _fake_sleep(secs: float) -> None:
        sleeps.append(secs)

    class _FakeBtn:
        def __init__(self, label: str) -> None:
            self._label = label

        async def is_visible(self) -> bool:
            return True

        async def inner_text(self) -> str:
            return self._label

        async def get_attribute(self, name: str) -> str | None:
            return None

        async def click(self) -> None:
            clicked.append(self._label)

    class _FakeBtnList:
        def __init__(self, btns: list[_FakeBtn]) -> None:
            self._btns = btns

        async def count(self) -> int:
            return len(self._btns)

        def nth(self, idx: int) -> _FakeBtn:
            return self._btns[idx]

    class _SequencedTextCard:
        def __init__(self, texts: list[str], btns: list[_FakeBtn]) -> None:
            self._texts = list(texts)
            self._btns = btns

        async def is_visible(self) -> bool:
            return True

        async def inner_text(self) -> str:
            if len(self._texts) > 1:
                return self._texts.pop(0)
            return self._texts[0]

        def locator(self, sel: str) -> Any:
            assert sel == "button"
            return _FakeBtnList(self._btns)

    class _FakeCardList:
        def __init__(self, cards: list[Any]) -> None:
            self._cards = cards

        async def count(self) -> int:
            return len(self._cards)

        def nth(self, idx: int) -> Any:
            return self._cards[idx]

    class _FakePage:
        def __init__(self, cards: list[Any]) -> None:
            self._cards = cards

        def locator(self, sel: str) -> _FakeCardList:
            return _FakeCardList(self._cards if sel == "remy-confirmation-card-v2" else [])

    audit_path = tmp_path / "audit.jsonl"
    tracker = ApprovalTracker(
        ApprovalsConfig(default_mode="always_allow", allowed_apps=["Gembridge"], click_delay_ms=0),
        audit_path=audit_path,
    )

    # Case 1: empty on first read, populated on retry -> succeeds and clicks
    hydrating_card = _SequencedTextCard(
        ["", "Gembridge\n\nLet Gemini use gmd report task done?"],
        [_FakeBtn("Don't allow"), _FakeBtn("Allow once"), _FakeBtn("Always allow")],
    )
    handled = asyncio.run(
        handle_approval_card(
            _FakePage([hydrating_card]),
            ("remy-confirmation-card-v2",),
            tracker,
            poll_interval_ms=50,
            sleep_fn=_fake_sleep,
        )
    )
    assert handled is True
    assert clicked == ["Always allow"]
    assert len(sleeps) == 1

    # Case 2: empty on both initial read and retry -> ignored (False, no halt)
    sleeps.clear()
    empty_shell = _SequencedTextCard(
        ["", ""],
        [_FakeBtn("Allow once"), _FakeBtn("Always allow")],
    )
    handled_empty = asyncio.run(
        handle_approval_card(
            _FakePage([empty_shell]),
            ("remy-confirmation-card-v2",),
            tracker,
            poll_interval_ms=50,
            sleep_fn=_fake_sleep,
        )
    )
    assert handled_empty is False
    assert len(sleeps) == 1
