"""approvals.py: MCP approval card parsing, policy engine, JSONL audit log, and async handler."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, NamedTuple

from .config import ApprovalMode, ApprovalsConfig, state_dir
from .dom_extract import click_locator_resilient, try_js_click_if_actionable
from .dom_inspect import _redact
from .errors import GemdelegateError

APPROVALS_AUDIT_FILENAME = "approvals_audit.jsonl"

ApprovalAction = Literal["click_always", "click_once", "wait_manual", "halt"]

_APP_LABEL_RE = re.compile(r"(?im)^[ \t]*app[ \t]*:[ \t]*([A-Za-z0-9_.-]+(?:[ \t]+[A-Za-z0-9_.-]+)?)[ \t]*$")
_ALLOW_APP_RE = re.compile(
    r"(?im)^[ \t]*allow[ \t]+([A-Za-z0-9_.-]+(?:[ \t]+(?!to\b)[A-Za-z0-9_.-]+)?)[ \t]+to[ \t]+[A-Za-z][A-Za-z0-9_-]*\b"
)
_WANTS_APP_RE = re.compile(
    r"(?im)^[ \t]*([A-Za-z0-9_.-]+(?:[ \t]+(?!wants\b)[A-Za-z0-9_.-]+)?)"
    r"[ \t]+wants[ \t]+to[ \t]+[A-Za-z][A-Za-z0-9_-]*\b"
)
_HEADER_COLON_RE = re.compile(r"^[ \t]*([A-Za-z0-9_.-]+(?:[ \t]+[A-Za-z0-9_.-]+)?)[ \t]*:")

_TOOL_LABEL_RE = re.compile(r"(?im)^\s*tool\s*:\s*([A-Za-z0-9_.:/-]+)")
_VERB_TOOL_RE = re.compile(
    r"(?i)\b(?:to|wants\s+to)\s+(?:run|use|call|execute)\s+(?:tool\s+)?[`'\"]?([A-Za-z0-9_.:/-]+)[`'\"]?"
)
_LET_USE_TOOL_RE = re.compile(r"(?i)\blet\s+gemini\s+use\s+([^?\n]+?)(?:\?|$)")
_MCP_TOOL_RE = re.compile(r"\b([A-Za-z0-9_-]+__[A-Za-z0-9_-]+)\b")

_ALLOW_WORD_RE = re.compile(r"\ballow\b", re.IGNORECASE)
_NEGATIVE_ALLOW_RE = re.compile(r"(?i)\b(?:don['’]?t|do\s+not|disallow|not\s+allow|never)\b")
# English-only assumption, consistent with card app/tool regexes above.
_ACTIONABLE_APPROVAL_BUTTON_RE = re.compile(
    r"\b(?:allow|deny|disallow|approve|reject|decline|confirm|accept|authorize|permit|grant)\b",
    re.IGNORECASE,
)
_AUDIT_CARD_TEXT_MAX_CHARS = 240


class CardInfo(NamedTuple):
    app_name: str
    tool_name: str
    buttons: tuple[str, ...]


class ApprovalDecision(NamedTuple):
    action: ApprovalAction
    target_button: str | None
    reason: str


def _normalize_space(text: str) -> str:
    return " ".join(text.split())


def _card_text_snippet(text: str | None, max_chars: int = _AUDIT_CARD_TEXT_MAX_CHARS) -> str:
    normalized = _normalize_space(_redact(text or ""))
    if len(normalized) <= max_chars:
        return normalized
    return normalized[:max_chars].rstrip() + "..."


def _is_actionable_approval_label(label: str) -> bool:
    return bool(_ACTIONABLE_APPROVAL_BUTTON_RE.search(label))


def _earliest_match(text: str, patterns: tuple[re.Pattern[str], ...]) -> re.Match[str] | None:
    """Return the match appearing earliest in text across patterns, breaking ties by pattern order."""
    best: tuple[int, int, re.Match[str]] | None = None
    for idx, pattern in enumerate(patterns):
        match = pattern.search(text)
        if match is not None and (best is None or (match.start(), idx) < (best[0], best[1])):
            best = (match.start(), idx, match)
    return best[2] if best is not None else None


def parse_card_from_text_and_buttons(
    card_text: str,
    button_labels: list[str],
    known_apps: list[str],
) -> CardInfo:
    """Extract normalized app_name, tool_name, and button labels from approval card DOM text."""
    buttons = tuple(lbl for raw in button_labels if (lbl := _normalize_space(raw)))

    lines = [ln.strip() for ln in card_text.splitlines() if ln.strip()]
    first_line = lines[0] if lines else ""

    app_name = ""
    app_match = _earliest_match(card_text, (_APP_LABEL_RE, _ALLOW_APP_RE, _WANTS_APP_RE))
    if app_match is not None:
        app_name = _normalize_space(app_match.group(1))
    if not app_name and first_line:
        colon_match = _HEADER_COLON_RE.match(first_line)
        if colon_match:
            candidate_hdr = _normalize_space(colon_match.group(1))
            if candidate_hdr.lower() not in {"app", "tool"}:
                app_name = candidate_hdr
    if not app_name and first_line:
        for known in sorted(known_apps, key=lambda s: len(s.strip()), reverse=True):
            candidate = known.strip()
            if candidate and re.match(
                rf"^{re.escape(candidate)}(?=$|\s|[,:;(\[])",
                first_line,
                re.IGNORECASE,
            ):
                app_name = candidate
                break

    tool_name = ""
    tool_match = _earliest_match(card_text, (_TOOL_LABEL_RE, _VERB_TOOL_RE, _LET_USE_TOOL_RE, _MCP_TOOL_RE))
    if tool_match is not None:
        tool_name = _normalize_space(tool_match.group(1)).rstrip("?.!,;:")

    return CardInfo(app_name=app_name, tool_name=tool_name, buttons=buttons)


class ApprovalTracker:
    """Per-ask stateful policy evaluator and JSONL auditor for MCP approval cards."""

    def __init__(
        self,
        cfg: ApprovalsConfig,
        *,
        cli_override: ApprovalMode | None = None,
        audit_path: Path | None = None,
    ) -> None:
        self.cfg = cfg
        self.cli_override = cli_override
        self.total_auto_clicks = 0
        self.always_clicks_per_tool: dict[str, int] = {}
        self._audit_path = audit_path

    def resolve_mode(self, tool_name: str) -> ApprovalMode:
        if self.cli_override is not None:
            return self.cli_override
        if tool_name in self.cfg.per_tool:
            return self.cfg.per_tool[tool_name]
        return self.cfg.default_mode

    def evaluate(self, card: CardInfo) -> ApprovalDecision:
        allowed = {a.strip().lower() for a in self.cfg.allowed_apps if a.strip()}
        app_norm = card.app_name.strip().lower()
        if not app_norm or app_norm not in allowed:
            return ApprovalDecision("halt", None, f"foreign or unrecognized app: {card.app_name!r}")

        mode = self.resolve_mode(card.tool_name)
        if mode == "manual":
            return ApprovalDecision("wait_manual", None, "manual approval mode configured")

        if self.total_auto_clicks >= self.cfg.max_auto_approvals_per_ask:
            return ApprovalDecision(
                "halt",
                None,
                f"max_auto_approvals_per_ask exceeded ({self.cfg.max_auto_approvals_per_ask})",
            )

        if mode == "always_allow":
            repeats = self.always_clicks_per_tool.get(card.tool_name, 0)
            if repeats >= self.cfg.max_same_tool_always_repeats:
                return ApprovalDecision(
                    "halt",
                    None,
                    f"repeated always_allow loop detected for tool {card.tool_name!r}",
                )
            matches = [b for b in card.buttons if "always allow" in b.lower() and not _NEGATIVE_ALLOW_RE.search(b)]
            if len(matches) != 1:
                reason = (
                    "missing 'Always allow' button"
                    if not matches
                    else f"ambiguous 'Always allow' buttons: {matches}"
                )
                return ApprovalDecision("halt", None, reason)
            self.total_auto_clicks += 1
            self.always_clicks_per_tool[card.tool_name] = repeats + 1
            return ApprovalDecision("click_always", matches[0], "auto-approved (always_allow)")

        # mode == "allow_once"
        once_matches = [
            b
            for b in card.buttons
            if "allow once" in b.lower() and not _NEGATIVE_ALLOW_RE.search(b)
        ]
        matches = once_matches or [
            b
            for b in card.buttons
            if _ALLOW_WORD_RE.search(b)
            and "always" not in b.lower()
            and not _NEGATIVE_ALLOW_RE.search(b)
        ]
        if len(matches) != 1:
            reason = (
                "missing 'Allow once' button"
                if not matches
                else f"ambiguous 'Allow once' buttons: {matches}"
            )
            return ApprovalDecision("halt", None, reason)
        self.total_auto_clicks += 1
        return ApprovalDecision("click_once", matches[0], "auto-approved (allow_once)")

    def log_audit(
        self,
        profile: str,
        task_id: str | None,
        card: CardInfo,
        decision: ApprovalDecision,
        *,
        matched_selector: str | None = None,
        card_text: str | None = None,
    ) -> Path:
        path = self._audit_path or (state_dir() / APPROVALS_AUDIT_FILENAME)
        path.parent.mkdir(parents=True, exist_ok=True)
        entry: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "profile": profile,
            "task_id": task_id,
            "app_name": card.app_name,
            "tool_name": card.tool_name,
            "buttons": list(card.buttons),
            "mode": self.resolve_mode(card.tool_name),
            "action": decision.action,
            "target_button": decision.target_button,
            "reason": decision.reason,
        }
        if matched_selector is not None:
            entry["matched_selector"] = matched_selector
        if decision.action == "halt":
            entry["card_text_snippet"] = _card_text_snippet(card_text)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")
        return path


async def _is_button_disabled(btn: Any) -> bool:
    with contextlib.suppress(Exception):
        if hasattr(btn, "is_disabled") and callable(btn.is_disabled):
            if await btn.is_disabled():
                return True
    with contextlib.suppress(Exception):
        if hasattr(btn, "get_attribute") and callable(btn.get_attribute):
            if await btn.get_attribute("disabled") is not None:
                return True
            aria = await btn.get_attribute("aria-disabled")
            if isinstance(aria, str) and aria.strip().lower() == "true":
                return True
    return False


async def _collect_enabled_buttons(card_loc: Any) -> list[tuple[str, Any]]:
    """Return visible, enabled buttons with non-empty normalized labels inside card_loc."""
    btn_elements: list[tuple[str, Any]] = []
    with contextlib.suppress(Exception):
        btns = card_loc.locator("button")
        count = await btns.count()
        for idx in range(count):
            btn = btns.nth(idx)
            visible = True
            with contextlib.suppress(Exception):
                visible = bool(await btn.is_visible())
            if not visible or await _is_button_disabled(btn):
                continue
            label = ""
            with contextlib.suppress(Exception):
                label = _normalize_space(str(await btn.inner_text()))
            if label:
                btn_elements.append((label, btn))
    return btn_elements


def _has_actionable_approval_button(btn_elements: list[tuple[str, Any]]) -> bool:
    return any(_is_actionable_approval_label(lbl) for lbl, _ in btn_elements)


async def _is_card_resolved_or_inactive(card_loc: Any) -> bool:
    """Return True if a visible card has no enabled actionable approval buttons."""
    return not _has_actionable_approval_button(await _collect_enabled_buttons(card_loc))


async def _find_visible_cards(
    page: Any,
    selectors: tuple[str, ...],
    *,
    stop_after_first: bool = False,
) -> list[tuple[Any, str, list[tuple[str, Any]]]]:
    matches: list[tuple[Any, str, list[tuple[str, Any]]]] = []
    for sel in selectors:
        with contextlib.suppress(Exception):
            group = page.locator(sel)
            if hasattr(group, "count") and callable(group.count) and hasattr(group, "nth"):
                count = await group.count()
                for idx in range(count):
                    loc = group.nth(idx)
                    if not await loc.is_visible():
                        continue
                    btns = await _collect_enabled_buttons(loc)
                    if _has_actionable_approval_button(btns):
                        matches.append((loc, sel, btns))
                        if stop_after_first:
                            return matches
                continue
            loc = group.first
            if await loc.is_visible():
                btns = await _collect_enabled_buttons(loc)
                if _has_actionable_approval_button(btns):
                    matches.append((loc, sel, btns))
                    if stop_after_first:
                        return matches
    return matches


async def _find_visible_card(page: Any, selectors: tuple[str, ...]) -> tuple[Any, str] | None:
    matches = await _find_visible_cards(page, selectors, stop_after_first=True)
    if not matches:
        return None
    loc, sel, _btns = matches[0]
    return loc, sel


async def handle_approval_card(
    page: Any,
    approval_card_selectors: tuple[str, ...],
    tracker: ApprovalTracker,
    *,
    profile: str = "",
    task_id: str | None = None,
    poll_interval_ms: int = 150,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> bool:
    """Detect, evaluate, audit, and act on a visible MCP approval card.

    Returns True if a card was visible and handled (clicked or manually resolved),
    False if no card is currently visible. Raises GemdelegateError("UNRECOGNIZED_CARD")
    on any fail-closed halt or manual timeout.
    """
    candidates = await _find_visible_cards(page, approval_card_selectors)
    if not candidates:
        return False

    card_loc: Any = None
    matched_selector = ""
    card_text = ""
    btn_elements: list[tuple[str, Any]] = []
    for cand_loc, cand_sel, cand_btns in candidates:
        cand_text = ""
        with contextlib.suppress(Exception):
            cand_text = str(await cand_loc.inner_text()).strip()
        cand_btn_elements = cand_btns
        if not cand_text:
            retry_s = min(max(poll_interval_ms, 10), 150) / 1000.0
            await sleep_fn(retry_s)
            still_visible = False
            with contextlib.suppress(Exception):
                still_visible = bool(await cand_loc.is_visible())
            if not still_visible:
                continue
            with contextlib.suppress(Exception):
                cand_text = str(await cand_loc.inner_text()).strip()
            cand_btn_elements = await _collect_enabled_buttons(cand_loc)
        if not cand_text or not _has_actionable_approval_button(cand_btn_elements):
            continue
        card_loc = cand_loc
        matched_selector = cand_sel
        card_text = cand_text
        btn_elements = cand_btn_elements
        break

    if card_loc is None:
        return False

    card = parse_card_from_text_and_buttons(
        card_text,
        [lbl for lbl, _ in btn_elements],
        tracker.cfg.allowed_apps,
    )
    decision = tracker.evaluate(card)
    tracker.log_audit(
        profile,
        task_id,
        card,
        decision,
        matched_selector=matched_selector,
        card_text=card_text,
    )

    if decision.action == "halt":
        raise GemdelegateError(
            "UNRECOGNIZED_CARD",
            decision.reason,
            "inspect headed browser and run `gmd profile resume <name>`",
        )

    if decision.action == "wait_manual":
        deadline = time.monotonic() + tracker.cfg.manual_timeout_s
        step_s = max(poll_interval_ms, 10) / 1000.0
        while True:
            if await _find_visible_card(page, approval_card_selectors) is None:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                tracker.log_audit(
                    profile,
                    task_id,
                    card,
                    ApprovalDecision("halt", None, "manual approval timed out"),
                    matched_selector=matched_selector,
                    card_text=card_text,
                )
                raise GemdelegateError(
                    "UNRECOGNIZED_CARD",
                    f"manual approval timed out after {tracker.cfg.manual_timeout_s}s",
                    "inspect headed browser and run `gmd profile resume <name>`",
                )
            await sleep_fn(min(step_s, remaining))

    # click_always or click_once: fixed deterministic delay, zero jitter
    if tracker.cfg.click_delay_ms > 0:
        await sleep_fn(tracker.cfg.click_delay_ms / 1000.0)

    target_btn = next((el for lbl, el in btn_elements if lbl == decision.target_button), None)
    if target_btn is None:
        raise GemdelegateError(
            "UNRECOGNIZED_CARD",
            f"matched approval button {decision.target_button!r} unavailable",
            "inspect headed browser and run `gmd profile resume <name>`",
        )
    await click_locator_resilient(target_btn, timeout_ms=5000, force_timeout_ms=3000)
    if hasattr(target_btn, "evaluate"):
        step_s = max(poll_interval_ms, 10) / 1000.0
        waited_s = 0.0
        fallback_wait_s = 1.0
        card_still_unresolved = False
        while True:
            wait_step = min(step_s, max(0.0, fallback_wait_s - waited_s))
            if wait_step <= 0.0:
                break
            await sleep_fn(wait_step)
            waited_s += wait_step
            card_still_visible = False
            with contextlib.suppress(Exception):
                card_still_visible = bool(await card_loc.is_visible())
            if not card_still_visible or await _is_card_resolved_or_inactive(card_loc):
                card_still_unresolved = False
                break
            card_still_unresolved = True
        if card_still_unresolved:
            await try_js_click_if_actionable(target_btn, timeout_ms=3000)
    return True
