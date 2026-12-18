"""Tests for Task 4: model candidate matching, disabled-option skipping, and mode/model gate (exit 13)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from typer.testing import CliRunner

from gemdelegate.backend import PlaywrightBackend
from gemdelegate.cli import app
from gemdelegate.dom_extract import ensure_task_mode
from gemdelegate.errors import EXIT_GATE_MISMATCH, GemdelegateError
from gemdelegate.model_match import (
    extract_picker_model_label,
    match_model_candidate,
    parse_model_candidates,
    tokenize_model_label,
)


def test_parse_model_candidates_splits_and_deduplicates():
    assert parse_model_candidates(None) == []
    assert parse_model_candidates("") == []
    assert parse_model_candidates("  , |  ") == []
    assert parse_model_candidates("Pro, Thinking|Fast, pro , FAST") == ["Pro", "Thinking", "Fast"]
    assert parse_model_candidates(["2.5 Pro, 2.5 Flash", "2.5 pro|Thinking"]) == [
        "2.5 Pro",
        "2.5 Flash",
        "Thinking",
    ]


def test_tokenize_model_label():
    assert tokenize_model_label("Gemini 2.5 Pro") == ["gemini", "2.5", "pro"]
    assert tokenize_model_label("3.1-Pro (Thinking)") == ["3.1", "pro", "thinking"]
    assert tokenize_model_label("  Fast.  ") == ["fast"]


def test_extract_picker_model_label():
    assert extract_picker_model_label("Pro\nBest for complex tasks", "Model picker") == "Pro"
    assert extract_picker_model_label("\n  \n  2.5 Pro  \nSubtitle", "Fallback") == "2.5 Pro"
    assert extract_picker_model_label("   \n  ", "  Gemini 2.5 Flash  ") == "Gemini 2.5 Flash"
    assert extract_picker_model_label("", "") == ""


def test_match_model_candidate_prefers_exact_and_skips_disabled():
    # Exact normalized match preferred over token-subset match
    available = [
        ("Gemini 2.5 Pro Preview", True),
        ("2.5 Pro", True),
    ]
    assert match_model_candidate(["2.5 Pro"], available) == 1

    # Review Focus #4: disabled option MUST be skipped in favor of next candidate
    available_disabled = [
        ("Pro", False),
        ("Thinking", True),
        ("Fast", True),
    ]
    assert match_model_candidate(["Pro", "Thinking"], available_disabled) == 1

    # All matching candidates disabled -> returns None (fail closed)
    assert match_model_candidate(["Pro"], available_disabled) is None
    assert match_model_candidate(["Pro", "Ultra"], available_disabled) is None


def test_select_model_skips_disabled_and_fails_closed_exit_13():
    be = PlaywrightBackend()

    class _FakeBtn:
        def __init__(self, state: dict[str, Any]) -> None:
            self._state = state

        async def click(self) -> None:
            return None

        async def inner_text(self) -> str:
            return str(self._state["picker_label"])

        async def get_attribute(self, name: str) -> str | None:
            return None

    class _FakeOption:
        def __init__(
            self,
            text: str,
            state: dict[str, Any],
            *,
            aria_disabled: str | None = None,
            disabled: str | None = None,
            aria_label: str | None = None,
        ) -> None:
            self._text = text
            self._state = state
            self._aria_disabled = aria_disabled
            self._disabled = disabled
            self._aria_label = aria_label
            self.clicked = False

        async def inner_text(self) -> str:
            return self._text

        async def get_attribute(self, name: str) -> str | None:
            if name == "aria-disabled":
                return self._aria_disabled
            if name == "disabled":
                return self._disabled
            if name == "aria-label":
                return self._aria_label
            return None

        async def click(self) -> None:
            self.clicked = True
            self._state["picker_label"] = self._text.splitlines()[0].strip()

    class _FakeOptionList:
        def __init__(self, items: list[_FakeOption]) -> None:
            self._items = items

        async def count(self) -> int:
            return len(self._items)

        def nth(self, idx: int) -> _FakeOption:
            return self._items[idx]

    class _FakePage:
        def __init__(self, state: dict[str, Any], opts: list[_FakeOption]) -> None:
            self.state = state
            self.btn = _FakeBtn(state)
            self.opts = opts

        def locator(self, sel: str) -> _FakeOptionList:
            if sel == be.selectors.model_option[0]:
                return _FakeOptionList(self.opts)
            return _FakeOptionList([])

    async def _first_vis(page: Any, selectors: tuple[str, ...], timeout_ms: int = 3000) -> Any:
        if selectors == be.selectors.model_picker_button:
            return page.btn
        return page.opts[0] if page.opts else None

    be._first_visible = _first_vis  # type: ignore[method-assign]

    # Review Focus #4: first candidate has aria-disabled="true", second has disabled="", third is enabled
    state1: dict[str, Any] = {"picker_label": "Fast"}
    opt_pro = _FakeOption("Pro\nQuota reached", state1, aria_disabled="true")
    opt_think = _FakeOption("Thinking\nUnavailable", state1, disabled="")
    opt_fast = _FakeOption("Fast\nQuick answers", state1)
    page1 = _FakePage(state1, [opt_pro, opt_think, opt_fast])

    asyncio.run(be._select_model(page1, "Pro, Thinking, Fast", verify_timeout_s=0.1, verify_poll_s=0.005))
    assert opt_pro.clicked is False
    assert opt_think.clicked is False
    assert opt_fast.clicked is True

    # None selectable -> raises GATE_MISMATCH (exit 13)
    state2: dict[str, Any] = {"picker_label": "Fast"}
    opt_pro2 = _FakeOption("Pro", state2, aria_disabled="true")
    opt_think2 = _FakeOption("Thinking", state2, disabled="disabled")
    page2 = _FakePage(state2, [opt_pro2, opt_think2])

    with pytest.raises(GemdelegateError) as exc_info:
        asyncio.run(be._select_model(page2, "Pro|Thinking", verify_timeout_s=0.1, verify_poll_s=0.005))
    assert exc_info.value.code == "GATE_MISMATCH"
    assert exc_info.value.exit_code == EXIT_GATE_MISMATCH == 13


def test_ensure_task_mode_required_failure_raises_gate_mismatch_exit_13():
    async def _fv_none(page: Any, sels: tuple[str, ...], timeout_ms: int = 3000) -> Any:
        return None

    with pytest.raises(GemdelegateError) as exc_info:
        asyncio.run(ensure_task_mode(object(), ("btn",), first_visible=_fv_none, required=True))
    assert exc_info.value.code == "GATE_MISMATCH"
    assert exc_info.value.exit_code == EXIT_GATE_MISMATCH == 13


def test_cli_web_model_alias():
    runner = CliRunner()
    res = runner.invoke(app, ["ask", "--help"])
    assert res.exit_code == 0
    assert "--web-model" in res.output


def test_select_model_rejects_lower_priority_candidate_still_shown():
    be = PlaywrightBackend()

    class _FakeBtn:
        def __init__(self, label: str) -> None:
            self._label = label

        async def click(self) -> None:
            return None

        async def inner_text(self) -> str:
            return self._label

        async def get_attribute(self, name: str) -> str | None:
            return None

    class _FakeOption:
        def __init__(self, text: str, *, aria_disabled: str | None = None) -> None:
            self._text = text
            self._aria_disabled = aria_disabled
            self.clicked = False

        async def inner_text(self) -> str:
            return self._text

        async def get_attribute(self, name: str) -> str | None:
            return self._aria_disabled if name == "aria-disabled" else None

        async def click(self) -> None:
            self.clicked = True
            # Intentionally do NOT update picker button label (simulates failed UI switch)

    class _FakeOptionList:
        def __init__(self, items: list[_FakeOption]) -> None:
            self._items = items

        async def count(self) -> int:
            return len(self._items)

        def nth(self, idx: int) -> _FakeOption:
            return self._items[idx]

    class _FakePage:
        def __init__(self, shown: str, opts: list[_FakeOption]) -> None:
            self.btn = _FakeBtn(shown)
            self.opts = opts

        def locator(self, sel: str) -> _FakeOptionList:
            if sel == be.selectors.model_option[0]:
                return _FakeOptionList(self.opts)
            return _FakeOptionList([])

    async def _first_vis(page: Any, selectors: tuple[str, ...], timeout_ms: int = 3000) -> Any:
        if selectors == be.selectors.model_picker_button:
            return page.btn
        return page.opts[0] if page.opts else None

    be._first_visible = _first_vis  # type: ignore[method-assign]

    # Clicking higher-priority "Pro" while picker still shows lower-priority "Fast" MUST fail closed
    opt_pro = _FakeOption("Pro")
    opt_fast = _FakeOption("Fast")
    page1 = _FakePage("Fast", [opt_pro, opt_fast])
    with pytest.raises(GemdelegateError) as exc1:
        asyncio.run(be._select_model(page1, "Pro, Fast", verify_timeout_s=0.03, verify_poll_s=0.005))
    assert opt_pro.clicked is True
    assert exc1.value.code == "GATE_MISMATCH"
    assert exc1.value.exit_code == EXIT_GATE_MISMATCH == 13

    # Clicking "Pro Thinking" while picker still shows disabled "Pro" MUST also fail closed
    opt_pro_dis = _FakeOption("Pro", aria_disabled="true")
    opt_pro_think = _FakeOption("Pro Thinking")
    page2 = _FakePage("Pro", [opt_pro_dis, opt_pro_think])
    with pytest.raises(GemdelegateError) as exc2:
        asyncio.run(be._select_model(page2, "Pro Thinking", verify_timeout_s=0.03, verify_poll_s=0.005))
    assert opt_pro_think.clicked is True
    assert exc2.value.code == "GATE_MISMATCH"
    assert exc2.value.exit_code == EXIT_GATE_MISMATCH == 13


def test_select_model_multiline_options_and_fallback_neon_to_hydrogen():
    be = PlaywrightBackend()

    class _FakeBtn:
        def __init__(self, state: dict[str, Any]) -> None:
            self._state = state

        async def click(self) -> None:
            return None

        async def inner_text(self) -> str:
            return str(self._state["picker_label"])

        async def get_attribute(self, name: str) -> str | None:
            return f"Open mode picker, currently {self._state['picker_label']}" if name == "aria-label" else None

    class _FakeOption:
        def __init__(
            self,
            text: str,
            picker_after: str,
            state: dict[str, Any],
            *,
            aria_disabled: str | None = None,
            visible: bool = True,
        ) -> None:
            self._text = text
            self._picker_after = picker_after
            self._state = state
            self._aria_disabled = aria_disabled
            self._visible = visible
            self.clicked = False

        async def is_visible(self) -> bool:
            return self._visible

        async def inner_text(self) -> str:
            return self._text

        async def get_attribute(self, name: str) -> str | None:
            return self._aria_disabled if name == "aria-disabled" else None

        async def click(self) -> None:
            self.clicked = True
            self._state["picker_label"] = self._picker_after

    class _FakeOptionList:
        def __init__(self, items: list[_FakeOption]) -> None:
            self._items = items

        async def count(self) -> int:
            return len(self._items)

        def nth(self, idx: int) -> _FakeOption:
            return self._items[idx]

    class _FakePage:
        def __init__(self, state: dict[str, Any], opts: list[_FakeOption]) -> None:
            self.state = state
            self.btn = _FakeBtn(state)
            self.opts = opts

        def locator(self, sel: str) -> _FakeOptionList:
            if sel == be.selectors.model_option[0]:
                return _FakeOptionList(self.opts)
            return _FakeOptionList([])

    async def _first_vis(page: Any, selectors: tuple[str, ...], timeout_ms: int = 3000) -> Any:
        if selectors == be.selectors.model_picker_button:
            return page.btn
        return next((o for o in page.opts if o._visible), None)

    be._first_visible = _first_vis  # type: ignore[method-assign]

    # Case 1: Neon available (2-line option) -> selects Neon, picker shows "Neon"
    state1: dict[str, Any] = {"picker_label": "Hydrogen"}
    opt_hidden = _FakeOption("Neon\nHidden item", "Neon", state1, visible=False)
    opt_hydro = _FakeOption("Everyday help\n4 Hydrogen", "Hydrogen", state1)
    opt_neon = _FakeOption("Deeper analysis\n4 Neon", "Neon", state1)
    page1 = _FakePage(state1, [opt_hidden, opt_hydro, opt_neon])
    asyncio.run(be._select_model(page1, "Neon, Hydrogen", verify_timeout_s=0.1, verify_poll_s=0.005))
    assert opt_hidden.clicked is False
    assert opt_neon.clicked is True
    assert opt_hydro.clicked is False

    # Case 2: Neon disabled on free plan -> falls back to Hydrogen
    state2: dict[str, Any] = {"picker_label": "Auto"}
    opt_hydro2 = _FakeOption("Everyday help\n4 Hydrogen", "Hydrogen", state2)
    opt_neon2 = _FakeOption("Deeper analysis\n4 Neon", "Neon", state2, aria_disabled="true")
    page2 = _FakePage(state2, [opt_hydro2, opt_neon2])
    asyncio.run(be._select_model(page2, "Neon, Hydrogen", verify_timeout_s=0.1, verify_poll_s=0.005))
    assert opt_neon2.clicked is False
    assert opt_hydro2.clicked is True

    # Case 3: Neon absent on free plan -> falls back to Hydrogen
    state3: dict[str, Any] = {"picker_label": "Auto"}
    opt_hydro3 = _FakeOption("Everyday help\n4 Hydrogen", "Hydrogen", state3)
    page3 = _FakePage(state3, [opt_hydro3])
    asyncio.run(be._select_model(page3, "Neon, Hydrogen", verify_timeout_s=0.1, verify_poll_s=0.005))
    assert opt_hydro3.clicked is True


def test_select_model_dismisses_upgrade_dialog_and_falls_back():
    be = PlaywrightBackend()

    class _FakeDismissBtn:
        def __init__(self, state: dict[str, Any]) -> None:
            self._state = state
            self.clicked = False

        async def is_visible(self) -> bool:
            return bool(self._state["dialog_visible"])

        async def inner_text(self) -> str:
            return "Not now"

        async def click(self) -> None:
            self.clicked = True
            self._state["dialog_visible"] = False

    class _FakeDialog:
        def __init__(self, state: dict[str, Any]) -> None:
            self._state = state
            self.not_now = _FakeDismissBtn(state)

        async def is_visible(self) -> bool:
            return bool(self._state["dialog_visible"])

        async def inner_text(self) -> str:
            return "Unlock 4 Neon\n$19.99/month\nUpgrade\nNot now"

        def locator(self, sel: str) -> Any:
            if "button" in sel or "Not now" in sel:
                return _FakeList([self.not_now])
            return _FakeList([])

    class _FakeList:
        def __init__(self, items: list[Any]) -> None:
            self._items = items

        async def count(self) -> int:
            return len(self._items)

        def nth(self, idx: int) -> Any:
            return self._items[idx]

    class _FakeBtn:
        def __init__(self, state: dict[str, Any]) -> None:
            self._state = state

        async def click(self) -> None:
            return None

        async def inner_text(self) -> str:
            return str(self._state["picker_label"])

        async def get_attribute(self, name: str) -> str | None:
            return f"Open mode picker, currently {self._state['picker_label']}" if name == "aria-label" else None

    class _FakeOption:
        def __init__(self, text: str, state: dict[str, Any], *, triggers_upgrade: bool = False) -> None:
            self._text = text
            self._state = state
            self._triggers_upgrade = triggers_upgrade
            self.clicked = False

        async def is_visible(self) -> bool:
            return True

        async def inner_text(self) -> str:
            return self._text

        async def get_attribute(self, name: str) -> str | None:
            return None

        async def click(self) -> None:
            self.clicked = True
            if self._triggers_upgrade:
                self._state["dialog_visible"] = True
            else:
                self._state["picker_label"] = "Hydrogen"

    class _FakePage:
        def __init__(self, state: dict[str, Any], opts: list[_FakeOption]) -> None:
            self.state = state
            self.btn = _FakeBtn(state)
            self.opts = opts
            self.dialog = _FakeDialog(state)

        def locator(self, sel: str) -> _FakeList:
            if sel == be.selectors.model_option[0]:
                return _FakeList(self.opts)
            if sel == "mat-dialog-container":
                return _FakeList([self.dialog])
            return _FakeList([])

    async def _first_vis(page: Any, selectors: tuple[str, ...], timeout_ms: int = 3000) -> Any:
        if selectors == be.selectors.model_picker_button:
            return page.btn
        return page.opts[0] if page.opts else None

    be._first_visible = _first_vis  # type: ignore[method-assign]

    # With "Neon, Hydrogen": Neon opens upgrade dialog -> dismissed -> falls back to Hydrogen
    state1: dict[str, Any] = {"picker_label": "Hydrogen", "dialog_visible": False}
    opt_hydro1 = _FakeOption("Everyday help\n4 Hydrogen", state1)
    opt_neon1 = _FakeOption("Deeper analysis\n4 Neon", state1, triggers_upgrade=True)
    page1 = _FakePage(state1, [opt_hydro1, opt_neon1])
    asyncio.run(be._select_model(page1, "Neon, Hydrogen", verify_timeout_s=0.1, verify_poll_s=0.005))
    assert opt_neon1.clicked is True
    assert page1.dialog.not_now.clicked is True
    assert state1["dialog_visible"] is False
    assert opt_hydro1.clicked is True

    # With "Neon" only: upgrade dialog dismissed -> no fallback -> fails closed with exit 13
    state2: dict[str, Any] = {"picker_label": "Hydrogen", "dialog_visible": False}
    opt_hydro2 = _FakeOption("Everyday help\n4 Hydrogen", state2)
    opt_neon2 = _FakeOption("Deeper analysis\n4 Neon", state2, triggers_upgrade=True)
    page2 = _FakePage(state2, [opt_hydro2, opt_neon2])
    with pytest.raises(GemdelegateError) as exc_info:
        asyncio.run(be._select_model(page2, "Neon", verify_timeout_s=0.1, verify_poll_s=0.005))
    assert opt_neon2.clicked is True
    assert page2.dialog.not_now.clicked is True
    assert opt_hydro2.clicked is False
    assert exc_info.value.code == "GATE_MISMATCH"
    assert exc_info.value.exit_code == EXIT_GATE_MISMATCH == 13


def test_select_model_skips_dom_interaction_when_already_selected():
    be = PlaywrightBackend(pace_after_click_s=2.0)
    sleep_calls: list[float] = []

    class _FakeBtn:
        def __init__(self, state: dict[str, Any]) -> None:
            self._state = state
            self.clicked = False

        async def click(self) -> None:
            self.clicked = True

        async def inner_text(self) -> str:
            return str(self._state["picker_label"])

        async def get_attribute(self, name: str) -> str | None:
            return f"Open mode picker, currently {self._state['picker_label']}" if name == "aria-label" else None

    class _FakeOption:
        def __init__(self, text: str, picker_after: str, state: dict[str, Any]) -> None:
            self._text = text
            self._picker_after = picker_after
            self._state = state
            self.clicked = False

        async def is_visible(self) -> bool:
            return True

        async def inner_text(self) -> str:
            return self._text

        async def get_attribute(self, name: str) -> str | None:
            return None

        async def click(self) -> None:
            self.clicked = True
            self._state["picker_label"] = self._picker_after

    class _FakeList:
        def __init__(self, items: list[_FakeOption]) -> None:
            self._items = items

        async def count(self) -> int:
            return len(self._items)

        def nth(self, idx: int) -> _FakeOption:
            return self._items[idx]

    class _FakePage:
        def __init__(self, state: dict[str, Any], opts: list[_FakeOption]) -> None:
            self.state = state
            self.btn = _FakeBtn(state)
            self.opts = opts
            self.locator_calls: list[str] = []

        def locator(self, sel: str) -> _FakeList:
            self.locator_calls.append(sel)
            if sel == be.selectors.model_option[0]:
                return _FakeList(self.opts)
            return _FakeList([])

    async def _first_vis(page: Any, selectors: tuple[str, ...], timeout_ms: int = 3000) -> Any:
        if selectors == be.selectors.model_picker_button:
            return page.btn
        return page.opts[0] if page.opts else None

    async def _fake_pace() -> None:
        sleep_calls.append(be.pace_after_click_s)

    be._first_visible = _first_vis  # type: ignore[method-assign]
    be._pace_after_action = _fake_pace  # type: ignore[method-assign]

    # Case 1a: exact pre-selected single model ("Hydrogen" == "Hydrogen") -> zero DOM clicks/queries/pacing
    state1a: dict[str, Any] = {"picker_label": "Hydrogen"}
    page1a = _FakePage(state1a, [_FakeOption("Everyday help\n4 Hydrogen", "Hydrogen", state1a)])
    asyncio.run(be._select_model(page1a, "Hydrogen", verify_timeout_s=0.1, verify_poll_s=0.005))
    assert page1a.btn.clicked is False
    assert page1a.locator_calls == []
    assert sleep_calls == []

    # Case 1b: versioned pre-selected label ("4 Hydrogen" matches "Hydrogen") -> zero DOM clicks/queries/pacing
    state1b: dict[str, Any] = {"picker_label": "4 Hydrogen"}
    page1b = _FakePage(state1b, [_FakeOption("Everyday help\n4 Hydrogen", "4 Hydrogen", state1b)])
    asyncio.run(be._select_model(page1b, "Hydrogen", verify_timeout_s=0.1, verify_poll_s=0.005))
    assert page1b.btn.clicked is False
    assert page1b.locator_calls == []
    assert sleep_calls == []

    # Case 2: fallback list where highest-priority candidate is already pre-selected ("4 Neon") -> skipped
    state2: dict[str, Any] = {"picker_label": "4 Neon"}
    page2 = _FakePage(state2, [_FakeOption("Deeper analysis\n4 Neon", "4 Neon", state2)])
    asyncio.run(be._select_model(page2, "Neon, Hydrogen", verify_timeout_s=0.1, verify_poll_s=0.005))
    assert page2.btn.clicked is False
    assert page2.locator_calls == []
    assert sleep_calls == []

    # Case 3: fallback list where lower-priority candidate is pre-selected ("Hydrogen") -> still tries "Neon"
    state3: dict[str, Any] = {"picker_label": "Hydrogen"}
    opt_neon3 = _FakeOption("Deeper analysis\n4 Neon", "Neon", state3)
    opt_hydro3 = _FakeOption("Everyday help\n4 Hydrogen", "Hydrogen", state3)
    page3 = _FakePage(state3, [opt_hydro3, opt_neon3])
    asyncio.run(be._select_model(page3, "Neon, Hydrogen", verify_timeout_s=0.1, verify_poll_s=0.005))
    assert page3.btn.clicked is True
    assert opt_neon3.clicked is True
    assert opt_hydro3.clicked is False


def test_select_model_matches_mobile_picker_aria_label():
    """Mobile/compact picker may concatenate inner_text ('GeminiNeon') while aria-label has 'currently Gemini Neon'."""
    be = PlaywrightBackend()

    class _MobilePickerBtn:
        def __init__(self, state: dict[str, str]) -> None:
            self._state = state
            self.clicked = False

        async def click(self, timeout: int = 0) -> None:
            self.clicked = True

        async def inner_text(self) -> str:
            return self._state["inner_text"]

        async def get_attribute(self, name: str) -> str | None:
            if name == "aria-label":
                return self._state["aria_label"]
            return None

    class _MobileOption:
        def __init__(self, text: str, new_inner: str, new_aria: str, state: dict[str, str]) -> None:
            self._text = text
            self._new_inner = new_inner
            self._new_aria = new_aria
            self._state = state
            self.clicked = False

        async def is_visible(self) -> bool:
            return True

        async def inner_text(self) -> str:
            return self._text

        async def get_attribute(self, name: str) -> str | None:
            return None

        async def click(self, timeout: int = 0) -> None:
            self.clicked = True
            self._state["inner_text"] = self._new_inner
            self._state["aria_label"] = self._new_aria

    class _LocatorList:
        def __init__(self, items: list[Any]) -> None:
            self._items = items

        async def count(self) -> int:
            return len(self._items)

        def nth(self, idx: int) -> Any:
            return self._items[idx]

    class _MobilePage:
        def __init__(self, state: dict[str, str], options: list[_MobileOption]) -> None:
            self.btn = _MobilePickerBtn(state)
            self._options = options

        def locator(self, sel: str) -> Any:
            if sel == be.selectors.model_option[0]:
                return _LocatorList(self._options)
            return _LocatorList([])

    async def _fake_first_visible(page: Any, selectors: Any, timeout_ms: int = 3000) -> Any:
        if selectors == be.selectors.model_picker_button:
            return page.btn
        return page._options[0] if page._options else None

    async def _fake_pace(*_args: Any, **_kwargs: Any) -> None:
        return None

    be._first_visible = _fake_first_visible  # type: ignore[method-assign]
    be._pace_after_action = _fake_pace  # type: ignore[method-assign]

    # Already selected in mobile layout -> fast path via aria-label without clicking
    state_already = {
        "inner_text": "GeminiNeon",
        "aria_label": "Open mode picker, currently Gemini Neon",
    }
    page_already = _MobilePage(state_already, [])
    asyncio.run(be._select_model(page_already, "Neon", verify_timeout_s=0.1, verify_poll_s=0.005))
    assert page_already.btn.clicked is False

    # Switching to Neon in mobile layout -> post-click verification succeeds via aria-label
    state_switch = {
        "inner_text": "GeminiHydrogen",
        "aria_label": "Open mode picker, currently Gemini Hydrogen",
    }
    opt_neon = _MobileOption(
        "Deeper analysis\n4 Neon",
        "GeminiNeon",
        "Open mode picker, currently Gemini Neon",
        state_switch,
    )
    page_switch = _MobilePage(state_switch, [opt_neon])
    asyncio.run(be._select_model(page_switch, "Neon", verify_timeout_s=0.1, verify_poll_s=0.005))
    assert page_switch.btn.clicked is True
    assert opt_neon.clicked is True
