"""backend.py: GeminiBackend ABC, PlaywrightBackend (CDP multi-tab + WebRTC/TZ hardening), and FakeBackend."""

from __future__ import annotations

import asyncio
import contextlib
import random
import re
import sys
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlparse

from .action_events import ActionEvent, ActionEventTracker
from .approvals import ApprovalTracker, handle_approval_card
from .browser_cdp import BASE_LAUNCH_ARGS as BASE_LAUNCH_ARGS
from .browser_cdp import build_chromium_args as build_chromium_args
from .browser_cdp import close_profile_browser as _close_profile_browser
from .browser_cdp import (
    ensure_cdp_browser,
    has_stale_launch_flags,
    launch_standalone_login,
    resolve_browser_binary,
    shutdown_idle_browser,
)
from .browser_cdp import patch_webrtc_preferences as patch_webrtc_preferences
from .config import SelectorsConfig, TypingMode, UiMode
from .dom_extract import (
    click_locator_resilient,
    ensure_ui_mode,
    is_transient_ui_error,
    prepare_composer_prompt,
    probe_raf_active,
    read_composer_text,
    read_new_response,
    read_page_visibility_state,
    read_response_activity_fingerprint,
    read_ui_host_state,
    scrape_visible_actions,
    snapshot_activity_containers,
    snapshot_responses,
    try_js_click_if_actionable,
)
from .dom_inspect import IDENTITY_SELECTORS, dump_page_dom, write_failure_diagnostic
from .errors import GemdelegateError
from .model_match import (
    ReplyStability,
    extract_picker_model_label,
    match_model_candidate,
    parse_model_candidates,
    select_thinking_level,
)
from .safety import read_identity_marker, verify_account_identity
from .selectors import SelectorSet, build_selectors
from .session import canonical_chat_url, is_continuable_chat_url

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

GEMINI_APP_URL = "https://gemini.google.com/app"

_CONSENT_TERMS_MARKERS: tuple[str, ...] = (
    "terms of service",
    "privacy policy",
    "i agree",
    "accept all",
    "consent",
)
_PURCHASE_MARKERS: tuple[str, ...] = (
    "checkout",
    "payment method",
    "credit card",
    "billing address",
    "complete purchase",
    "confirm purchase",
)


@dataclass(frozen=True)
class KnownDismissDialog:
    name: str
    required_markers: tuple[str, ...]
    dismiss_button_text: str


KNOWN_DISMISS_DIALOGS: tuple[KnownDismissDialog, ...] = (
    KnownDismissDialog(
        name="gemini_unlock_4_neon",
        required_markers=("unlock 4 neon", "not now"),
        dismiss_button_text="Not now",
    ),
)

_WARMUP_MAX_RELOADS = 2
_WARMUP_IDENTITY_MISSING_MARKER = "could not detect signed-in google account"
_WARMUP_RECOVERABLE_GATE_MARKERS: tuple[str, ...] = (
    "could not locate gemini task mode toggle",
    "could not locate gemini chat mode toggle",
    "could not locate gemini model picker",
)
_TRANSIENT_GOTO_MARKERS: tuple[str, ...] = (
    "net::err_",
    "timeout",
    "timed out",
    "connection reset",
    "connection closed",
    "ssl",
    "handshake",
)
_TARGET_CLOSED_MARKERS: tuple[str, ...] = (
    "target page, context or browser has been closed",
    "target closed",
    "browser has been closed",
    "context or browser has been closed",
    "page closed",
    "connection closed while reading from the driver",
)
_DEFAULT_MAX_TAB_RECOVERIES = 2
_DEFAULT_RESUME_PROBE_SAMPLES = 2
_DEFAULT_RESUME_PROBE_INTERVAL_S = 0.25


def _is_target_closed_error(exc: Exception) -> bool:
    """Return True if Playwright raised a closed-target/page/browser error."""
    if isinstance(exc, (GemdelegateError, KeyboardInterrupt, asyncio.CancelledError)):
        return False
    if type(exc).__name__ == "TargetClosedError":
        return True
    msg = str(exc).lower()
    return any(marker in msg for marker in _TARGET_CLOSED_MARKERS)


def _is_recoverable_warmup_error(exc: GemdelegateError) -> bool:
    """Return True if a pre-submit startup error reflects incomplete cold-page hydration."""
    msg = exc.message.lower()
    if exc.code in ("UI_SELECTOR_FAILED", "CHAT_URL_MISMATCH"):
        return True
    if exc.code == "ACCOUNT_MISMATCH":
        return _WARMUP_IDENTITY_MISSING_MARKER in msg
    if exc.code == "GATE_MISMATCH":
        return any(marker in msg for marker in _WARMUP_RECOVERABLE_GATE_MARKERS)
    return False


def _is_transient_goto_error(exc: Exception) -> bool:
    """Return True if page.goto failed with a transient network/TLS/timeout error."""
    if isinstance(exc, (GemdelegateError, KeyboardInterrupt, asyncio.CancelledError)):
        return False
    if isinstance(exc, TimeoutError):
        return True
    msg = str(exc).lower()
    return any(marker in msg for marker in _TRANSIENT_GOTO_MARKERS)


class _TransientGotoRetry(Exception):
    """Internal signal that page.goto failed with a retryable transient error."""

    def __init__(self, cause: Exception) -> None:
        super().__init__(str(cause))
        self.cause = cause

WEBRTC_DISABLE_INIT_SCRIPT = """
(() => {
  const blocked = function() {
    throw new DOMException("WebRTC is disabled by gemdelegate", "NotSupportedError");
  };
  try {
    Object.defineProperty(window, "RTCPeerConnection", { value: blocked, writable: false });
    Object.defineProperty(window, "webkitRTCPeerConnection", { value: blocked, writable: false });
  } catch (_) {}
})();
"""


class StreamChunk(NamedTuple):
    delta: str
    full_text: str


class AskResponse(NamedTuple):
    response: str
    model: str | None
    chat_url: str


class GeminiBackend(ABC):
    @abstractmethod
    async def ask(
        self, *, prompt: str, profile_dir: Path, proxy_url: str, timezone: str, model: str | None,
        thinking_level: str | None = None,
        chat_url: str | None, timeout_s: float, poll_interval_ms: int, settle_ms: int, headed: bool,
        max_concurrency: int, browser_binary: str = "", extra_args: list[str] | None = None,
        password_store: str = "auto", forbidden_emails_sha256: list[str] | None = None,
        webrtc_js_patch: bool = False, keep_alive: bool = True,
        approval_tracker: ApprovalTracker | None = None, profile_name: str = "", task_id: str | None = None,
        on_delta: Callable[[str], None] | None = None, on_poll: Callable[[], AskResponse | None] | None = None,
        dump_dom_dir: Path | None = None,
        nudge_prompt: str | None = None, nudge_wait_s: float = 0.0,
        is_continuation: bool = False,
        page_load_timeout_s: float = 120.0,
        ui_mode: UiMode | None = "task",
        on_activity_check: Callable[[], bool] | None = None,
        on_dom_activity: Callable[[], None] | None = None,
        on_chat_url: Callable[[str], None] | None = None,
        on_action_event: Callable[[ActionEvent], None] | None = None,
        max_task_duration_s: float = 0.0,
        watch_existing: bool = False,
        wait_for_idle_s: float = 0.0,
    ) -> AskResponse: ...

    @abstractmethod
    async def probe_auth(
        self, *, profile_dir: Path, proxy_url: str, timezone: str, max_concurrency: int,
        browser_binary: str = "", extra_args: list[str] | None = None,
        password_store: str = "basic", headed: bool = True, keep_alive: bool = True,
        webrtc_js_patch: bool = False,
        page_load_timeout_s: float = 120.0,
        profile_name: str = "",
    ) -> bool: ...

    last_page_lang: str | None = None

    @abstractmethod
    async def headed_login(
        self, *, profile_dir: Path, proxy_url: str, timezone: str, timeout_s: float,
        browser_binary: str = "", extra_args: list[str] | None = None,
        password_store: str = "basic",
    ) -> None: ...

    @abstractmethod
    def close_profile_browser(self, profile_dir: Path) -> None: ...

    @abstractmethod
    def shutdown_if_idle(self, profile_dir: Path, max_concurrency: int) -> None: ...


class FakeBackend(GeminiBackend):
    """Offline deterministic backend for unit and integration tests."""

    def __init__(
        self, *, chunks: list[str] | None = None, chat_url: str = "https://gemini.google.com/app/fake123",
        authenticated: bool = True, fail_after_chunks: GemdelegateError | None = None,
        fail_before_stream: GemdelegateError | None = None, on_ask: Callable[[str], None] | None = None,
        page_lang: str | None = None,
        actions: list[ActionEvent] | None = None,
    ) -> None:
        self.chunks = chunks if chunks is not None else ["Test response."]
        self.chat_url, self.authenticated = chat_url, authenticated
        self.fail_after_chunks, self.fail_before_stream = fail_after_chunks, fail_before_stream
        self.on_ask = on_ask
        self.page_lang = page_lang
        self.actions = actions
        self.last_page_lang: str | None = None
        self.closed_browser_calls = self.shutdown_idle_calls = 0
        self.calls: list[dict[str, Any]] = []

    async def ask(
        self, *, prompt: str, profile_dir: Path, proxy_url: str, timezone: str, model: str | None,
        thinking_level: str | None = None,
        chat_url: str | None, timeout_s: float, poll_interval_ms: int, settle_ms: int, headed: bool,
        max_concurrency: int, browser_binary: str = "", extra_args: list[str] | None = None,
        password_store: str = "auto", forbidden_emails_sha256: list[str] | None = None,
        webrtc_js_patch: bool = False, keep_alive: bool = True,
        approval_tracker: ApprovalTracker | None = None, profile_name: str = "", task_id: str | None = None,
        on_delta: Callable[[str], None] | None = None, on_poll: Callable[[], AskResponse | None] | None = None,
        dump_dom_dir: Path | None = None,
        nudge_prompt: str | None = None, nudge_wait_s: float = 0.0,
        is_continuation: bool = False,
        page_load_timeout_s: float = 120.0,
        ui_mode: UiMode | None = "task",
        on_activity_check: Callable[[], bool] | None = None,
        on_dom_activity: Callable[[], None] | None = None,
        on_chat_url: Callable[[str], None] | None = None,
        on_action_event: Callable[[ActionEvent], None] | None = None,
        max_task_duration_s: float = 0.0,
        watch_existing: bool = False,
        wait_for_idle_s: float = 0.0,
    ) -> AskResponse:
        self.calls.append({
            "prompt": prompt,
            "model": model,
            "thinking_level": thinking_level,
            "chat_url": chat_url,
            "proxy_url": proxy_url,
            "timezone": timezone,
            "headed": headed, "webrtc_js_patch": webrtc_js_patch, "keep_alive": keep_alive,
            "approval_tracker": approval_tracker, "profile_name": profile_name, "task_id": task_id,
            "nudge_prompt": nudge_prompt, "nudge_wait_s": nudge_wait_s, "is_continuation": is_continuation,
            "page_load_timeout_s": page_load_timeout_s, "ui_mode": ui_mode,
            "max_task_duration_s": max_task_duration_s,
            "watch_existing": watch_existing,
            "wait_for_idle_s": wait_for_idle_s,
            "on_activity_check": on_activity_check, "on_dom_activity": on_dom_activity,
            "on_chat_url": on_chat_url, "on_action_event": on_action_event,
        })
        if self.fail_before_stream is not None:
            raise self.fail_before_stream
        if not self.authenticated:
            raise GemdelegateError("LOGIN_REQUIRED", "session is not authenticated", "run `gemdelegate login`")
        observed_url = chat_url or self.chat_url
        if on_chat_url is not None and observed_url:
            on_chat_url(observed_url)
        if self.on_ask is not None:
            self.on_ask(prompt)
        if on_action_event is not None and self.actions is not None:
            for ev in self.actions:
                on_action_event(ev)
        if on_poll is not None:
            if (early := on_poll()) is not None:
                c_url = early.chat_url or chat_url or self.chat_url
                return AskResponse(response=early.response, model=early.model or model, chat_url=c_url)
        full: list[str] = []
        for chunk in self.chunks:
            full.append(chunk)
            if on_delta is not None:
                on_delta(chunk)
        if self.fail_after_chunks is not None:
            raise self.fail_after_chunks
        full_text = "".join(full)
        if on_action_event is not None and self.actions is None and full_text:
            tracker = ActionEventTracker()
            for ev in tracker.ingest([], response_text=full_text, busy=False):
                on_action_event(ev)
        return AskResponse(response=full_text, model=model, chat_url=chat_url or self.chat_url)

    async def probe_auth(
        self, *, profile_dir: Path, proxy_url: str, timezone: str, max_concurrency: int,
        browser_binary: str = "", extra_args: list[str] | None = None,
        password_store: str = "basic", headed: bool = True, keep_alive: bool = True,
        webrtc_js_patch: bool = False,
        page_load_timeout_s: float = 120.0,
        profile_name: str = "",
    ) -> bool:
        self.last_page_lang = self.page_lang
        return self.authenticated

    async def headed_login(
        self, *, profile_dir: Path, proxy_url: str, timezone: str, timeout_s: float,
        browser_binary: str = "", extra_args: list[str] | None = None,
        password_store: str = "basic",
    ) -> None:
        return None

    def close_profile_browser(self, profile_dir: Path) -> None:
        self.closed_browser_calls += 1

    def shutdown_if_idle(self, profile_dir: Path, max_concurrency: int) -> None:
        self.shutdown_idle_calls += 1


class PlaywrightBackend(GeminiBackend):
    """Real Playwright Chromium backend with CDP multi-tab sharing and hardening."""

    def __init__(
        self,
        selector_overrides: SelectorsConfig | None = None,
        *,
        pace_after_click_s: float = 0.0,
        typing_mode: TypingMode = "insert",
        type_delay_ms: int = 45,
        submit_delay_min_s: float = 0.0,
        submit_delay_max_s: float = 0.0,
        uniform_fn: Callable[[float, float], float] = random.uniform,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        warmup_reloads: int = _WARMUP_MAX_RELOADS,
        warmup_backoff_s: float = 1.0,
        max_tab_recoveries: int = _DEFAULT_MAX_TAB_RECOVERIES,
        resume_probe_samples: int = _DEFAULT_RESUME_PROBE_SAMPLES,
        resume_probe_interval_s: float = _DEFAULT_RESUME_PROBE_INTERVAL_S,
    ) -> None:
        self.selectors: SelectorSet = build_selectors(selector_overrides)
        self.pace_after_click_s = max(0.0, float(pace_after_click_s))
        self.typing_mode: TypingMode = typing_mode
        self.type_delay_ms = max(0, int(type_delay_ms))
        self.submit_delay_min_s = max(0.0, float(submit_delay_min_s))
        self.submit_delay_max_s = max(self.submit_delay_min_s, float(submit_delay_max_s))
        self._uniform_fn = uniform_fn
        self._sleep_fn = sleep_fn
        self.warmup_reloads = max(0, int(warmup_reloads))
        self.warmup_backoff_s = max(0.0, float(warmup_backoff_s))
        self.max_tab_recoveries = max(0, int(max_tab_recoveries))
        self.resume_probe_samples = max(1, int(resume_probe_samples))
        self.resume_probe_interval_s = max(0.0, float(resume_probe_interval_s))
        self._last_seen_picker: dict[str, str] | None = None

    async def _probe_session_streaming(
        self,
        page: Any,
        *,
        approval_tracker: ApprovalTracker | None,
        profile_name: str,
        task_id: str | None,
        poll_interval_ms: int,
    ) -> tuple[bool, int, str, str]:
        """Probe whether an already-open Gemini session is currently streaming or active.

        Returns ``(is_streaming, response_count, latest_text, activity_fp)``.
        """
        async def _check_card() -> bool:
            if approval_tracker is not None:
                return await handle_approval_card(
                    page,
                    self.selectors.approval_card,
                    approval_tracker,
                    profile=profile_name,
                    task_id=task_id,
                    poll_interval_ms=poll_interval_ms,
                )
            return await self._any_visible_now(page, self.selectors.approval_card)

        await self._first_visible(page, self.selectors.response_container, timeout_ms=2000)
        count1, _ = await snapshot_responses(page, self.selectors.response_container)
        text1 = await read_new_response(page, self.selectors.response_container, max(0, count1 - 1)) or ""
        act1 = await read_response_activity_fingerprint(page, 0)
        generating = await self._any_visible_now(page, self.selectors.stop_button)
        tool_active = await self._any_visible_now(page, self.selectors.tool_activity_indicator)
        card_visible = await _check_card()
        if generating or tool_active or card_visible:
            return True, count1, text1, act1
        extra_samples = max(0, int(self.resume_probe_samples) - 1)
        if extra_samples > 0 and self.resume_probe_interval_s > 0.0:
            prev_count, prev_text, prev_act = count1, text1, act1
            for _ in range(extra_samples):
                await self._sleep_fn(self.resume_probe_interval_s)
                count_n, _ = await snapshot_responses(page, self.selectors.response_container)
                text_n = await read_new_response(page, self.selectors.response_container, max(0, count_n - 1)) or ""
                act_n = await read_response_activity_fingerprint(page, 0)
                generating_n = await self._any_visible_now(page, self.selectors.stop_button)
                tool_active_n = await self._any_visible_now(page, self.selectors.tool_activity_indicator)
                card_visible_n = await _check_card()
                changed = (
                    (count_n > prev_count)
                    or (len(text_n) > len(prev_text))
                    or (bool(act_n) and act_n != prev_act)
                )
                if generating_n or tool_active_n or card_visible_n or changed:
                    return True, count_n, text_n, act_n
                prev_count, prev_text, prev_act = count_n, text_n, act_n
            return False, prev_count, prev_text, prev_act
        return False, count1, text1, act1

    async def _pre_submit_delay(self) -> None:
        if self.submit_delay_max_s > 0.0:
            delay = max(0.0, float(self._uniform_fn(self.submit_delay_min_s, self.submit_delay_max_s)))
            if delay > 0.0:
                await self._sleep_fn(delay)

    async def _wait_actionable(self, loc: Any, timeout_ms: int = 3000) -> None:
        if hasattr(loc, "wait_for"):
            with contextlib.suppress(Exception):
                await loc.wait_for(state="visible", timeout=timeout_ms)
        if hasattr(loc, "is_enabled"):
            deadline = time.monotonic() + max(timeout_ms, 0) / 1000.0
            while time.monotonic() < deadline:
                with contextlib.suppress(Exception):
                    if await loc.is_enabled():
                        return
                await asyncio.sleep(0.05)

    async def _pace_after_click(self) -> None:
        if self.pace_after_click_s > 0:
            await self._sleep_fn(self.pace_after_click_s)

    async def _click_and_pace(self, loc: Any) -> None:
        await self._wait_actionable(loc)
        await click_locator_resilient(loc, timeout_ms=5000, force_timeout_ms=3000)
        await self._pace_after_click()

    async def _submit_prompt(self, composer: Any, send_btn: Any | None, expected_text: str) -> None:
        if send_btn is None:
            await composer.press("Enter")
            await self._pace_after_click()
            return
        await self._click_and_pace(send_btn)
        target = expected_text.replace("\r\n", "\n").replace("\r", "\n").strip()
        if not target:
            return
        if await read_composer_text(composer) != target:
            return
        # Occluded/Wayland force=True click can return without submitting; retry via JS click or Enter.
        if await try_js_click_if_actionable(send_btn, timeout_ms=3000):
            await self._pace_after_click()
            if await read_composer_text(composer) != target:
                return
        await composer.press("Enter")
        await self._pace_after_click()

    async def _collect_ui_diagnostics(
        self,
        page: Any,
        *,
        waited_s: float | None = None,
        host_tags: tuple[str, ...] = (),
    ) -> str:
        parts: list[str] = []
        raw_url = str(getattr(page, "url", "") or "")
        if raw_url:
            parts.append(f"url={self._redact_url(raw_url)}")
        if waited_s is not None:
            parts.append(f"waited={waited_s:.1f}s")
        vis_state = await read_page_visibility_state(page)
        if vis_state:
            parts.append(f"visibility={vis_state}")
        raf_active = await probe_raf_active(page, timeout_ms=300)
        if raf_active is not None:
            parts.append(f"raf={'ok' if raf_active else 'stalled'}")
        if host_tags:
            host_state = await read_ui_host_state(page, host_tags)
            hosts = host_state.get("hosts")
            if isinstance(hosts, dict) and hosts:
                host_summary = ",".join(
                    f"{tag}:{'present' if present else 'missing'}" for tag, present in hosts.items()
                )
                parts.append(f"hosts={host_summary}")
            ia_ready = host_state.get("input_area_ready")
            if isinstance(ia_ready, bool):
                parts.append(f"input_area_ready={str(ia_ready).lower()}")
        return f" ({', '.join(parts)})" if parts else ""

    async def _input_prompt(self, page: Any, composer: Any, text: str) -> None:
        if self.typing_mode == "typed" and self.type_delay_ms > 0 and hasattr(composer, "press_sequentially"):
            lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
            for idx, line in enumerate(lines):
                if line:
                    await composer.press_sequentially(line, delay=self.type_delay_ms)
                if idx < len(lines) - 1:
                    await composer.press("Shift+Enter")
            return
        if hasattr(page, "keyboard") and hasattr(page.keyboard, "insert_text"):
            await page.keyboard.insert_text(text)
            return
        await composer.fill(text)

    def close_profile_browser(self, profile_dir: Path) -> None:
        _close_profile_browser(profile_dir)

    def shutdown_if_idle(self, profile_dir: Path, max_concurrency: int) -> None:
        shutdown_idle_browser(profile_dir, max_concurrency)

    async def _first_visible(self, page: Any, selectors: tuple[str, ...], timeout_ms: int = 3000) -> Any | None:
        if not selectors:
            return None
        deadline = time.monotonic() + max(timeout_ms, 0) / 1000.0
        probe_ms = min(150, max(50, timeout_ms // max(len(selectors), 1)))
        while True:
            for sel in selectors:
                remaining_ms = max(50, int((deadline - time.monotonic()) * 1000))
                loc = page.locator(sel).first
                with contextlib.suppress(Exception):
                    await loc.wait_for(state="visible", timeout=min(probe_ms, remaining_ms))
                    return loc
                if time.monotonic() >= deadline:
                    return None
            if time.monotonic() >= deadline:
                return None

    async def _any_visible_now(self, page: Any, selectors: tuple[str, ...]) -> bool:
        for sel in selectors:
            with contextlib.suppress(Exception):
                if await page.locator(sel).first.is_visible():
                    return True
        return False

    @staticmethod
    async def _ensure_headless_desktop_viewport(page: Any, *, headed: bool) -> None:
        if not headed and hasattr(page, "set_viewport_size"):
            with contextlib.suppress(Exception):
                cur_vp = page.viewport_size if hasattr(page, "viewport_size") else None
                if isinstance(cur_vp, dict):
                    cur_width = int(cur_vp.get("width", 0))
                elif hasattr(page, "evaluate"):
                    cur_width = int(await page.evaluate("() => window.innerWidth || 0") or 0)
                else:
                    cur_width = 0
                if cur_width < 1024:
                    await page.set_viewport_size({"width": 1440, "height": 900})

    async def _acquire_page(
        self,
        browser: Any,
        timezone: str,
        *,
        webrtc_js_patch: bool = False,
        reuse_tab: bool = True,
    ) -> tuple[Any, bool]:
        ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
        page: Any = None
        created_new = False
        if reuse_tab:
            pages = [p for p in getattr(ctx, "pages", []) if not (hasattr(p, "is_closed") and p.is_closed())]
            page = next((p for p in pages if str(getattr(p, "url", "")).startswith("https://gemini.google.com/")), None)
            if page is None:
                page = next((p for p in pages if str(getattr(p, "url", "")).startswith("about:blank")), None)
        if page is None:
            page = await ctx.new_page()
            created_new = True
        if hasattr(page, "bring_to_front"):
            with contextlib.suppress(Exception):
                await page.bring_to_front()
        if webrtc_js_patch and not getattr(page, "_gmd_webrtc_patched", False):
            await page.add_init_script(WEBRTC_DISABLE_INIT_SCRIPT)
            with contextlib.suppress(Exception):
                page._gmd_webrtc_patched = True
        if getattr(page, "_gmd_tz_override", None) != timezone:
            cdp = await ctx.new_cdp_session(page)
            try:
                await cdp.send("Emulation.setTimezoneOverride", {"timezoneId": timezone})
            finally:
                with contextlib.suppress(Exception):
                    await cdp.detach()
            with contextlib.suppress(Exception):
                page._gmd_tz_override = timezone
        return page, created_new

    @staticmethod
    def _redact_url(raw_url: str) -> str:
        parsed = urlparse(raw_url)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        return parsed.path or raw_url

    def _check_http_and_url_state(self, page: Any, http_statuses: list[tuple[str, int]] | None = None) -> None:
        # 1. Language-independent HTTP response status checks (429 / 403)
        for resp_url, status in list(http_statuses or ()):
            if status == 429:
                safe_resp_url = self._redact_url(resp_url)
                raise GemdelegateError(
                    "RATE_LIMITED",
                    f"Gemini returned HTTP 429 ({safe_resp_url})",
                    "wait for rate limit cooldown; do not switch profiles to bypass limits",
                )
            if status == 403 and "gemini.google.com" in resp_url:
                safe_resp_url = self._redact_url(resp_url)
                raise GemdelegateError(
                    "VERIFICATION_REQUIRED",
                    f"Gemini returned HTTP 403 ({safe_resp_url})",
                    "inspect the profile in a headed browser and run `gmd profile resume <name>`",
                )

        # 2. Language-independent URL redirect checks
        url = str(getattr(page, "url", "") or "")
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "").lower()
        safe_url = self._redact_url(url)
        if host == "accounts.google.com" or host.endswith(".accounts.google.com"):
            raise GemdelegateError(
                "LOGIN_REQUIRED", f"redirected to Google sign-in ({safe_url})", "run `gmd login --profile <name>`"
            )
        if "/sorry/" in path or path == "/sorry":
            raise GemdelegateError(
                "VERIFICATION_REQUIRED",
                f"redirected to Google unusual-traffic/CAPTCHA page ({safe_url})",
                "resolve manually in a headed browser, then run `gmd profile resume <name>`",
            )

    async def _check_page_state(self, page: Any, http_statuses: list[tuple[str, int]] | None = None) -> None:
        self._check_http_and_url_state(page, http_statuses)

        # 3. Language-independent html[lang] check (warn if non-English)
        with contextlib.suppress(Exception):
            lang = await page.locator("html").first.get_attribute("lang")
            if lang and not str(lang).lower().startswith("en"):
                print(
                    f"warning: Gemini UI language is {lang!r} (non-English); text selectors may be unreliable",
                    file=sys.stderr,
                )

        # 4. DOM stop-condition indicators
        if await self._first_visible(page, self.selectors.verification_indicator, timeout_ms=500) is not None:
            raise GemdelegateError(
                "VERIFICATION_REQUIRED", "Gemini requested human verification",
                "resolve manually in a headed browser, then run `gmd profile resume <name>`",
            )
        if await self._first_visible(page, self.selectors.sign_in_indicator, timeout_ms=500) is not None:
            raise GemdelegateError(
                "LOGIN_REQUIRED", "Gemini session is not logged in", "run `gmd login --profile <name>`"
            )

    async def _extract_account_emails(self, page: Any) -> list[str]:
        """Extract signed-in Google account email(s) using language-independent DOM signals."""
        found: set[str] = set()
        for sel in IDENTITY_SELECTORS:
            with contextlib.suppress(Exception):
                loc = page.locator(sel)
                count = await loc.count()
                for i in range(min(count, 10)):
                    el = loc.nth(i)
                    for attr in ("data-email", "aria-label", "title"):
                        val = await el.get_attribute(attr)
                        if val:
                            for match in _EMAIL_RE.findall(str(val)):
                                found.add(match.lower())
        return sorted(found)

    async def _verify_page_identity(
        self, page: Any, profile_dir: Path, forbidden_emails_sha256: list[str] | None = None
    ) -> str:
        observed = await self._extract_account_emails(page)
        marker = read_identity_marker(profile_dir)
        return verify_account_identity(observed, marker, forbidden_emails_sha256)

    async def _check_page_state_fast(
        self, page: Any, http_statuses: list[tuple[str, int]] | None = None
    ) -> None:
        """Fast non-blocking check for fatal HTTP/URL/DOM stop conditions during hydration polling."""
        self._check_http_and_url_state(page, http_statuses)
        if await self._any_visible_now(page, self.selectors.verification_indicator):
            raise GemdelegateError(
                "VERIFICATION_REQUIRED",
                "Gemini requested human verification",
                "resolve manually in a headed browser, then run `gmd profile resume <name>`",
            )
        if await self._any_visible_now(page, self.selectors.sign_in_indicator):
            raise GemdelegateError(
                "LOGIN_REQUIRED",
                "Gemini session is not logged in",
                "run `gmd login --profile <name>`",
            )

    async def _wait_for_page_identity(
        self,
        page: Any,
        profile_dir: Path,
        forbidden_emails_sha256: list[str] | None = None,
        *,
        timeout_s: float = 15.0,
        poll_interval_s: float = 0.25,
        http_statuses: list[tuple[str, int]] | None = None,
    ) -> str:
        """Poll for signed-in Google account email during cold page hydration; fail closed on mismatch."""
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            try:
                return await self._verify_page_identity(page, profile_dir, forbidden_emails_sha256)
            except GemdelegateError as exc:
                if (
                    exc.code != "ACCOUNT_MISMATCH"
                    or _WARMUP_IDENTITY_MISSING_MARKER not in exc.message.lower()
                ):
                    raise
                await self._check_page_state_fast(page, http_statuses)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                await self._sleep_fn(min(poll_interval_s, remaining))

    async def _is_option_enabled(self, item: Any) -> bool:
        if not hasattr(item, "get_attribute"):
            return True
        with contextlib.suppress(Exception):
            aria_disabled = await item.get_attribute("aria-disabled")
            if isinstance(aria_disabled, str) and aria_disabled.strip().lower() == "true":
                return False
        with contextlib.suppress(Exception):
            disabled = await item.get_attribute("disabled")
            if disabled is not None and str(disabled).strip().lower() != "false":
                return False
        return True

    async def _handle_known_or_unknown_dialogs(self, page: Any) -> bool:
        """Dismiss only known fixtures; halt (NEEDS_HUMAN) without clicking on unknown/consent/purchase dialogs."""
        dialog_selectors = ("mat-dialog-container", '[role="dialog"]')
        for sel in dialog_selectors:
            dialogs = page.locator(sel)
            if not (hasattr(dialogs, "count") and hasattr(dialogs, "nth")):
                continue
            try:
                count = await dialogs.count()
            except Exception:
                continue
            for i in range(count):
                dlg = dialogs.nth(i)
                if not hasattr(dlg, "is_visible"):
                    continue
                with contextlib.suppress(Exception):
                    if not await dlg.is_visible():
                        continue
                text = ""
                with contextlib.suppress(Exception):
                    text = str(await dlg.inner_text())
                lower = " ".join(text.lower().split())
                if not lower:
                    continue
                # Skip MCP approval cards — handled by approvals.py
                if "let gemini use" in lower or ("always allow" in lower and "allow once" in lower):
                    continue
                if any(marker in lower for marker in _CONSENT_TERMS_MARKERS):
                    raise GemdelegateError(
                        "TOS_REQUIRED",
                        f"consent or terms dialog detected; refusing to click: {text.strip()[:160]!r}",
                        "inspect headed browser and run `gmd profile resume <name>`",
                    )
                if any(marker in lower for marker in _PURCHASE_MARKERS):
                    raise GemdelegateError(
                        "UNKNOWN_DIALOG",
                        f"purchase or checkout dialog detected; refusing to click: {text.strip()[:160]!r}",
                        "inspect headed browser and run `gmd profile resume <name>`",
                    )
                for fixture in KNOWN_DISMISS_DIALOGS:
                    if not all(marker in lower for marker in fixture.required_markers):
                        continue
                    btns = dlg.locator("button")
                    with contextlib.suppress(Exception):
                        btn_count = await btns.count()
                        for j in range(btn_count):
                            btn = btns.nth(j)
                            if hasattr(btn, "is_visible") and not await btn.is_visible():
                                continue
                            lbl = ""
                            with contextlib.suppress(Exception):
                                lbl = " ".join(str(await btn.inner_text()).split())
                            if lbl.lower() == fixture.dismiss_button_text.lower():
                                await self._click_and_pace(btn)
                                return True
                raise GemdelegateError(
                    "UNKNOWN_DIALOG",
                    f"unknown dialog detected; refusing to click: {text.strip()[:160]!r}",
                    "inspect headed browser and run `gmd profile resume <name>`",
                )
        return False

    async def _read_picker_labels(self, btn: Any) -> list[str]:
        inner_text = ""
        aria_label = ""
        with contextlib.suppress(Exception):
            inner_text = await btn.inner_text()
        if hasattr(btn, "get_attribute"):
            with contextlib.suppress(Exception):
                aria_label = await btn.get_attribute("aria-label") or ""
        primary = extract_picker_model_label(inner_text, aria_label)
        aria_norm = " ".join(aria_label.split())
        if primary or aria_norm:
            self._last_seen_picker = {"inner_text": primary, "aria_label": aria_norm}
        labels: list[str] = []
        if primary:
            labels.append(primary)
        if aria_norm and aria_norm not in labels:
            labels.append(aria_norm)
        return labels

    async def _read_picker_label(self, btn: Any) -> str:
        labels = await self._read_picker_labels(btn)
        return labels[0] if labels else ""

    async def _select_model(
        self,
        page: Any,
        model: str,
        *,
        verify_timeout_s: float = 2.0,
        verify_poll_s: float = 0.05,
        picker_timeout_ms: int = 10000,
    ) -> None:
        self._last_seen_picker = None
        candidates = parse_model_candidates(model)
        if not candidates:
            return
        async def _missing_picker_error(started: float) -> GemdelegateError:
            diag = await self._collect_ui_diagnostics(
                page,
                waited_s=time.monotonic() - started,
                host_tags=("bard-mode-switcher",),
            )
            return GemdelegateError(
                "GATE_MISMATCH",
                f"could not locate Gemini model picker{diag}",
                "check selectors config or run `gmd browser stop` if Chrome was occluded on Wayland",
            )

        picker_started = time.monotonic()
        btn = await self._first_visible(
            page, self.selectors.model_picker_button, timeout_ms=max(1000, int(picker_timeout_ms))
        )
        if btn is None:
            raise await _missing_picker_error(picker_started)
        current_labels = await self._read_picker_labels(btn)
        if any(match_model_candidate([candidates[0]], [(lbl, True)]) is not None for lbl in current_labels):
            return
        excluded_labels: set[str] = set()

        async def _poll_model_verified(
            target_short: str, target_full: str, target_candidate: str = ""
        ) -> tuple[bool, bool, str]:
            deadline, last_label = time.monotonic() + max(verify_timeout_s, 0.0), ""
            min_probe_ms = max(50, len(self.selectors.model_picker_button) * 60)
            while True:
                if await self._handle_known_or_unknown_dialogs(page):
                    excluded_labels.add(target_full)
                    return False, True, last_label
                rem_ms = max(min_probe_ms, min(500, int((deadline - time.monotonic()) * 1000)))
                verified = await self._first_visible(
                    page, self.selectors.model_picker_button, timeout_ms=rem_ms
                )
                cur_labels = await self._read_picker_labels(verified) if verified is not None else []
                if cur_labels:
                    last_label = cur_labels[0]
                for lbl in cur_labels:
                    if (
                        match_model_candidate([target_short], [(lbl, True)]) is not None
                        or (
                            target_full != target_short
                            and match_model_candidate([lbl], [(target_full, True)]) is not None
                        )
                        or (
                            target_candidate
                            and match_model_candidate([target_candidate], [(lbl, True)]) is not None
                        )
                    ):
                        return True, False, lbl
                if time.monotonic() >= deadline:
                    return False, False, last_label
                await asyncio.sleep(verify_poll_s)

        for attempt in range(len(candidates)):
            if attempt > 0:
                retry_started = time.monotonic()
                btn = await self._first_visible(page, self.selectors.model_picker_button, timeout_ms=5000)
                if btn is None:
                    raise await _missing_picker_error(retry_started)
            await self._click_and_pace(btn)
            first_opt = await self._first_visible(page, self.selectors.model_option, timeout_ms=3000)
            if first_opt is None and await try_js_click_if_actionable(btn, timeout_ms=3000):
                await self._pace_after_click()
                await self._first_visible(page, self.selectors.model_option, timeout_ms=3000)
            collected: list[tuple[Any, str, str, bool]] = []
            available: list[tuple[str, bool]] = []
            for sel in self.selectors.model_option:
                items = page.locator(sel)
                for i in range(await items.count()):
                    item = items.nth(i)
                    if hasattr(item, "is_visible"):
                        with contextlib.suppress(Exception):
                            if not await item.is_visible():
                                continue
                    inner_text = ""
                    with contextlib.suppress(Exception):
                        inner_text = await item.inner_text()
                    aria_label = ""
                    if hasattr(item, "get_attribute"):
                        with contextlib.suppress(Exception):
                            aria_label = await item.get_attribute("aria-label") or ""
                    full_label = " ".join(inner_text.split()) or " ".join(aria_label.split())
                    short_label = extract_picker_model_label(inner_text, aria_label)
                    if not full_label or full_label in excluded_labels:
                        continue
                    enabled = await self._is_option_enabled(item)
                    collected.append((item, short_label, full_label, enabled))
                    available.append((full_label, enabled))
            matched_idx = match_model_candidate(candidates, available)
            if matched_idx is None:
                raise GemdelegateError(
                    "GATE_MISMATCH",
                    f"no selectable model matched {candidates!r} (available: {available})",
                    "pass a valid --model/--web-model or omit to use Gemini's default",
                )
            chosen_item, chosen_short, chosen_full, _ = collected[matched_idx]
            matched_cand = next(
                (c for c in candidates if match_model_candidate([c], [(chosen_full, True)]) is not None),
                "",
            )
            await self._click_and_pace(chosen_item)
            verified_ok, upgraded_gated, label = await _poll_model_verified(
                chosen_short, chosen_full, matched_cand
            )
            if verified_ok:
                return
            if upgraded_gated:
                continue
            if await try_js_click_if_actionable(chosen_item, timeout_ms=3000):
                await self._pace_after_click()
                verified_ok, upgraded_gated, label = await _poll_model_verified(
                    chosen_short, chosen_full, matched_cand
                )
                if verified_ok:
                    return
                if upgraded_gated:
                    continue
            raise GemdelegateError(
                "GATE_MISMATCH",
                f"model selection verification failed: expected {chosen_full!r}, picker shows {label!r}",
                "pass a valid --model/--web-model or omit to use Gemini's default",
            )
        raise GemdelegateError(
            "GATE_MISMATCH",
            f"all matched models were upgrade-gated for {candidates!r} (excluded: {sorted(excluded_labels)})",
            "pass a valid --model/--web-model or omit to use Gemini's default",
        )

    async def ask(
        self, *, prompt: str, profile_dir: Path, proxy_url: str, timezone: str, model: str | None,
        thinking_level: str | None = None,
        chat_url: str | None, timeout_s: float, poll_interval_ms: int, settle_ms: int, headed: bool,
        max_concurrency: int, browser_binary: str = "", extra_args: list[str] | None = None,
        password_store: str = "auto", forbidden_emails_sha256: list[str] | None = None,
        webrtc_js_patch: bool = False, keep_alive: bool = True,
        approval_tracker: ApprovalTracker | None = None, profile_name: str = "", task_id: str | None = None,
        on_delta: Callable[[str], None] | None = None, on_poll: Callable[[], AskResponse | None] | None = None,
        dump_dom_dir: Path | None = None,
        nudge_prompt: str | None = None, nudge_wait_s: float = 0.0,
        is_continuation: bool = False,
        page_load_timeout_s: float = 120.0,
        ui_mode: UiMode | None = "task",
        on_activity_check: Callable[[], bool] | None = None,
        on_dom_activity: Callable[[], None] | None = None,
        on_chat_url: Callable[[str], None] | None = None,
        on_action_event: Callable[[ActionEvent], None] | None = None,
        max_task_duration_s: float = 0.0,
        watch_existing: bool = False,
        wait_for_idle_s: float = 0.0,
    ) -> AskResponse:
        from playwright.async_api import async_playwright

        self._last_seen_picker = None
        page = None
        http_statuses: list[tuple[str, int]] = []
        action_tracker = ActionEventTracker() if on_action_event is not None else None
        action_turn_error = ""
        async with async_playwright() as p:
            exe = resolve_browser_binary(browser_binary, p.chromium.executable_path)
            meta = ensure_cdp_browser(
                profile_dir, proxy_url=proxy_url, timezone=timezone, headed=headed,
                browser_binary=exe, extra_args=extra_args,
                max_concurrency=max_concurrency, password_store=password_store,
                profile_name=profile_name,
            )
            browser = await p.chromium.connect_over_cdp(meta.ws_url)
            resp_handler: Callable[[Any], None] | None = None
            reuse_tab = keep_alive and max_concurrency <= 1
            try:
                page, _ = await self._acquire_page(
                    browser, timezone, webrtc_js_patch=webrtc_js_patch, reuse_tab=reuse_tab
                )
                await self._ensure_headless_desktop_viewport(page, headed=headed)
                if hasattr(page, "on"):
                    def _on_response(resp: Any) -> None:
                        status = getattr(resp, "status", 0)
                        if status in (403, 429):
                            http_statuses.append((str(getattr(resp, "url", "")), int(status)))

                    resp_handler = _on_response
                    page.on("response", _on_response)

                target_url = chat_url.strip() if chat_url else GEMINI_APP_URL
                locked_chat_url: str | None = (
                    target_url if (chat_url and is_continuable_chat_url(target_url)) else None
                )

                def _norm_url(raw_u: str) -> str:
                    return canonical_chat_url(raw_u) or raw_u.strip().rstrip("/")

                def _on_expected_chat() -> bool:
                    if locked_chat_url is None:
                        return True
                    return _norm_url(str(getattr(page, "url", ""))) == _norm_url(locked_chat_url)

                def _require_expected_chat_url(stage: str) -> None:
                    if locked_chat_url is None or _on_expected_chat():
                        return
                    actual_url = str(getattr(page, "url", "")).strip() or "<empty>"
                    raise GemdelegateError(
                        "CHAT_URL_MISMATCH",
                        f"expected target chat_url {locked_chat_url!r} {stage}, "
                        f"but page.url is {actual_url!r}",
                        "verify the Gemini chat still exists or retry without --chat-url to start a new session",
                    )

                initial_page_url = _norm_url(str(getattr(page, "url", "")))
                max_warmup_reloads = self.warmup_reloads
                warmup_deadline = time.monotonic() + max(1.0, page_load_timeout_s)
                composer: Any = None

                def _remaining_warmup_s() -> float:
                    return max(1.0, warmup_deadline - time.monotonic())

                def _remaining_warmup_ms() -> int:
                    return max(1000, int(max(0.0, warmup_deadline - time.monotonic()) * 1000))

                for warmup_attempt in range(max_warmup_reloads + 1):
                    try:
                        if warmup_attempt > 0:
                            http_statuses.clear()
                        remaining_budget_s = _remaining_warmup_s()
                        goto_timeout_s = page_load_timeout_s if warmup_attempt == 0 else min(
                            page_load_timeout_s, remaining_budget_s
                        )
                        if warmup_attempt > 0 or initial_page_url != _norm_url(target_url):
                            try:
                                await page.goto(
                                    target_url,
                                    wait_until="domcontentloaded",
                                    timeout=max(1000, int(goto_timeout_s * 1000)),
                                )
                            except Exception as goto_exc:
                                if _is_transient_goto_error(goto_exc):
                                    raise _TransientGotoRetry(goto_exc) from goto_exc
                                raise
                        await self._check_page_state(page, http_statuses)
                        await self._wait_for_page_identity(
                            page,
                            profile_dir,
                            forbidden_emails_sha256,
                            timeout_s=_remaining_warmup_s(),
                            http_statuses=http_statuses,
                        )
                        await self._handle_known_or_unknown_dialogs(page)
                        _require_expected_chat_url("after page hydration")

                        composer_started = time.monotonic()
                        if watch_existing and (
                            await self._any_visible_now(page, self.selectors.stop_button)
                            or await self._any_visible_now(page, self.selectors.tool_activity_indicator)
                            or await self._any_visible_now(page, self.selectors.approval_card)
                        ):
                            composer = await self._first_visible(page, self.selectors.composer, timeout_ms=250)
                            _require_expected_chat_url("after composer warm-up")
                            break
                        composer = await self._first_visible(
                            page, self.selectors.composer, timeout_ms=_remaining_warmup_ms()
                        )
                        if composer is None:
                            if watch_existing and (
                                await self._any_visible_now(page, self.selectors.stop_button)
                                or await self._any_visible_now(page, self.selectors.tool_activity_indicator)
                                or await self._any_visible_now(page, self.selectors.approval_card)
                            ):
                                _require_expected_chat_url("after composer warm-up")
                                break
                            await self._check_page_state(page, http_statuses)
                            diag = await self._collect_ui_diagnostics(
                                page,
                                waited_s=time.monotonic() - composer_started,
                                host_tags=("input-area-v2",),
                            )
                            raise GemdelegateError(
                                "UI_SELECTOR_FAILED",
                                f"prompt composer not found{diag}",
                                "verify session with `gmd status`",
                            )

                        if not watch_existing:
                            if ui_mode is not None:
                                await ensure_ui_mode(
                                    page,
                                    ui_mode,
                                    task_selectors=self.selectors.task_mode_button,
                                    chat_selectors=self.selectors.chat_mode_button,
                                    first_visible=self._first_visible,
                                    required=chat_url is None and not is_continuation,
                                    pace_after_click_s=self.pace_after_click_s,
                                    sleep_fn=self._sleep_fn,
                                    toggle_timeout_ms=_remaining_warmup_ms(),
                                )
                            composer = (
                                await self._first_visible(page, self.selectors.composer, timeout_ms=5000) or composer
                            )
                            if model is not None:
                                await self._select_model(
                                    page, model, picker_timeout_ms=_remaining_warmup_ms()
                                )
                            if thinking_level is not None:
                                await select_thinking_level(
                                    page,
                                    thinking_level,
                                    picker_selectors=self.selectors.model_picker_button,
                                    trigger_selectors=self.selectors.thinking_level_trigger,
                                    option_selectors=self.selectors.thinking_level_option,
                                    first_visible=self._first_visible,
                                    click_and_pace=self._click_and_pace,
                                    is_option_enabled=self._is_option_enabled,
                                    picker_timeout_ms=_remaining_warmup_ms(),
                                )
                        _require_expected_chat_url("after composer warm-up")
                        break
                    except GemdelegateError as exc:
                        if (
                            warmup_attempt < max_warmup_reloads
                            and _is_recoverable_warmup_error(exc)
                            and time.monotonic() < warmup_deadline
                        ):
                            print(
                                f"warning: Gemini page warm-up incomplete ({exc.code}: {exc.message}); "
                                f"reloading (attempt {warmup_attempt + 1}/{max_warmup_reloads})",
                                file=sys.stderr,
                            )
                            if self.warmup_backoff_s > 0.0:
                                await self._sleep_fn(
                                    min(self.warmup_backoff_s, max(0.0, warmup_deadline - time.monotonic()))
                                )
                            continue
                        raise
                    except _TransientGotoRetry as retry_exc:
                        if warmup_attempt < max_warmup_reloads and time.monotonic() < warmup_deadline:
                            print(
                                f"warning: Gemini page load hit transient error ({retry_exc.cause}); "
                                f"reloading (attempt {warmup_attempt + 1}/{max_warmup_reloads})",
                                file=sys.stderr,
                            )
                            if self.warmup_backoff_s > 0.0:
                                await self._sleep_fn(
                                    min(self.warmup_backoff_s, max(0.0, warmup_deadline - time.monotonic()))
                                )
                            continue
                        raise retry_exc.cause from None

                before_count, _before_last_fp = await snapshot_responses(page, self.selectors.response_container)
                before_activity_count = await snapshot_activity_containers(page)

                emitted = ""
                pre_nudge_reply = ""
                last_activity_fp = ""
                saw_response = False
                saw_busy = False
                nudged = False
                nudge_activity_seen = False
                post_nudge_idle_deadline: float | None = None
                skip_submit = False
                submit_text = prompt

                if watch_existing and chat_url is not None:
                    is_streaming, probe_count, probe_text, probe_act = await self._probe_session_streaming(
                        page,
                        approval_tracker=approval_tracker,
                        profile_name=profile_name,
                        task_id=task_id,
                        poll_interval_ms=poll_interval_ms,
                    )
                    if is_streaming:
                        skip_submit = True
                        before_count = max(0, probe_count - 1)
                        before_activity_count = 0
                        emitted = probe_text
                        last_activity_fp = probe_act
                        saw_response = bool(probe_text)
                        saw_busy = True
                    else:
                        if on_poll is not None and (early := on_poll()) is not None:
                            return AskResponse(
                                response=early.response,
                                model=early.model or model,
                                chat_url=early.chat_url or chat_url.strip(),
                            )
                        if nudge_prompt:
                            pre_nudge_reply = probe_text
                            submit_text = nudge_prompt
                            nudged = True
                        else:
                            return AskResponse(
                                response=probe_text.strip(),
                                model=model,
                                chat_url=chat_url.strip(),
                            )

                if not skip_submit:
                    if wait_for_idle_s > 0.0 and chat_url is not None and not watch_existing:
                        idle_deadline = time.monotonic() + wait_for_idle_s
                        idle_poll_s = max(poll_interval_ms, 250) / 1000.0
                        while True:
                            _require_expected_chat_url("while waiting for chat idle")
                            is_streaming, _, _, _ = await self._probe_session_streaming(
                                page,
                                approval_tracker=None,
                                profile_name=profile_name,
                                task_id=task_id,
                                poll_interval_ms=poll_interval_ms,
                            )
                            if not is_streaming:
                                break
                            remaining_idle = idle_deadline - time.monotonic()
                            if remaining_idle <= 0.0:
                                raise GemdelegateError(
                                    "PROFILE_BUSY",
                                    f"chat {chat_url} is still streaming after {wait_for_idle_s:.0f}s",
                                    "retry once the active Gemini reply finishes",
                                )
                            await self._sleep_fn(min(idle_poll_s, remaining_idle))
                        before_count, _before_last_fp = await snapshot_responses(
                            page, self.selectors.response_container
                        )
                        before_activity_count = await snapshot_activity_containers(page)
                    if composer is None:
                        composer = await self._first_visible(page, self.selectors.composer, timeout_ms=5000)
                    if composer is None:
                        raise GemdelegateError(
                            "UI_SELECTOR_FAILED",
                            "prompt composer not found",
                            "verify session with `gmd status`",
                        )
                    _require_expected_chat_url("before preparing prompt")
                    await prepare_composer_prompt(
                        page,
                        composer,
                        submit_text,
                        click_and_pace=self._click_and_pace,
                        input_prompt=self._input_prompt,
                    )
                    await self._pre_submit_delay()
                    send_btn = await self._first_visible(page, self.selectors.send_button, timeout_ms=3000)
                    _require_expected_chat_url("before submitting prompt")
                    await self._submit_prompt(composer, send_btn, submit_text)

                started_at = time.monotonic()
                hard_deadline = started_at + max_task_duration_s if max_task_duration_s > 0.0 else None
                deadline = started_at + (max(nudge_wait_s, 0.0) if nudged else timeout_s)
                last_change = started_at
                last_notified_url = ""
                reloaded_once = False
                tab_recoveries = 0
                stability = ReplyStability()

                def _continuable_url() -> str | None:
                    if locked_chat_url is not None:
                        return locked_chat_url
                    raw_u = str(getattr(page, "url", ""))
                    if is_continuable_chat_url(raw_u) and (
                        chat_url is not None or _norm_url(raw_u) != initial_page_url
                    ):
                        return raw_u
                    return None

                def _notify_chat_url() -> None:
                    nonlocal last_notified_url, locked_chat_url
                    cur_u = _continuable_url()
                    if cur_u and locked_chat_url is None:
                        locked_chat_url = cur_u
                    if cur_u and cur_u != last_notified_url:
                        last_notified_url = cur_u
                        if on_chat_url is not None:
                            on_chat_url(cur_u)

                async def _reload_and_recover(reload_url: str) -> tuple[AskResponse | None, str | None]:
                    assert page is not None
                    with contextlib.suppress(Exception):
                        await page.goto(
                            reload_url,
                            wait_until="domcontentloaded",
                            timeout=max(1000, int(page_load_timeout_s * 1000)),
                        )
                    await self._first_visible(page, self.selectors.response_container, timeout_ms=3000)
                    if on_poll is not None and (early_after := on_poll()) is not None:
                        return (
                            AskResponse(
                                response=early_after.response,
                                model=early_after.model or model,
                                chat_url=early_after.chat_url or reload_url,
                            ),
                            None,
                        )
                    if not _on_expected_chat():
                        return None, None
                    reloaded_latest = await read_new_response(page, self.selectors.response_container, before_count)
                    return None, reloaded_latest

                def _record_activity(
                    now: float,
                    *,
                    touch_dom: bool = True,
                    update_last_change: bool = True,
                ) -> None:
                    nonlocal deadline, last_change, nudge_activity_seen, post_nudge_idle_deadline
                    if update_last_change:
                        last_change = now
                    if nudged:
                        nudge_activity_seen = True
                        post_nudge_idle_deadline = None
                    deadline = max(deadline, now + timeout_s)
                    if touch_dom and on_dom_activity is not None:
                        on_dom_activity()

                async def _reopen_session_tab(recover_url: str) -> AskResponse | None:
                    nonlocal page, browser, resp_handler, tab_recoveries
                    nonlocal before_count, before_activity_count, emitted, last_activity_fp
                    nonlocal saw_response, saw_busy, deadline
                    tab_recoveries += 1
                    print(
                        f"warning: Gemini browser tab closed during polling; reopening {recover_url} "
                        f"in a new tab (attempt {tab_recoveries}/{self.max_tab_recoveries})",
                        file=sys.stderr,
                    )
                    if page is not None and resp_handler is not None and hasattr(page, "remove_listener"):
                        with contextlib.suppress(Exception):
                            page.remove_listener("response", resp_handler)
                    if page is not None:
                        with contextlib.suppress(Exception):
                            await page.close()
                    page = None
                    try:
                        page, _ = await self._acquire_page(
                            browser, timezone, webrtc_js_patch=webrtc_js_patch, reuse_tab=False
                        )
                    except Exception as acq_exc:
                        if not _is_target_closed_error(acq_exc):
                            raise
                        with contextlib.suppress(Exception):
                            await browser.close()
                        reconnected_meta = ensure_cdp_browser(
                            profile_dir,
                            proxy_url=proxy_url,
                            timezone=timezone,
                            headed=headed,
                            browser_binary=exe,
                            extra_args=extra_args,
                            max_concurrency=max_concurrency,
                            password_store=password_store,
                            profile_name=profile_name,
                        )
                        browser = await p.chromium.connect_over_cdp(reconnected_meta.ws_url)
                        page, _ = await self._acquire_page(
                            browser, timezone, webrtc_js_patch=webrtc_js_patch, reuse_tab=False
                        )
                    assert page is not None
                    await self._ensure_headless_desktop_viewport(page, headed=headed)
                    if hasattr(page, "on") and resp_handler is not None:
                        with contextlib.suppress(Exception):
                            page.on("response", resp_handler)
                    assert page is not None
                    http_statuses.clear()
                    await page.goto(
                        recover_url,
                        wait_until="domcontentloaded",
                        timeout=max(1000, int(page_load_timeout_s * 1000)),
                    )
                    await self._check_page_state(page, http_statuses)
                    await self._wait_for_page_identity(
                        page,
                        profile_dir,
                        forbidden_emails_sha256,
                        timeout_s=min(page_load_timeout_s, 30.0),
                        http_statuses=http_statuses,
                    )
                    await self._handle_known_or_unknown_dialogs(page)
                    if on_poll is not None and (early_after := on_poll()) is not None:
                        return AskResponse(
                            response=early_after.response,
                            model=early_after.model or model,
                            chat_url=early_after.chat_url or recover_url,
                        )
                    if not _on_expected_chat():
                        stability.reset()
                        return None
                    rec_streaming, rec_count, rec_text, rec_act = await self._probe_session_streaming(
                        page,
                        approval_tracker=approval_tracker,
                        profile_name=profile_name,
                        task_id=task_id,
                        poll_interval_ms=poll_interval_ms,
                    )
                    before_count = max(0, rec_count - 1)
                    before_activity_count = 0
                    emitted = rec_text
                    last_activity_fp = rec_act
                    saw_response = bool(rec_text)
                    saw_busy = rec_streaming
                    stability.reset()
                    if rec_streaming:
                        _record_activity(time.monotonic(), update_last_change=False)
                    elif not nudged:
                        deadline = max(deadline, time.monotonic() + timeout_s)
                    return None

                while time.monotonic() < deadline and (hard_deadline is None or time.monotonic() < hard_deadline):
                    try:
                        activity_this_tick = False
                        await self._check_page_state(page, http_statuses)
                        _notify_chat_url()
                        if on_poll is not None and (early := on_poll()) is not None:
                            return AskResponse(
                                response=early.response,
                                model=early.model or model,
                                chat_url=early.chat_url or locked_chat_url or page.url,
                            )
                        if on_activity_check is not None and on_activity_check():
                            activity_this_tick = True
                            _record_activity(time.monotonic(), touch_dom=False, update_last_change=False)
                        if not _on_expected_chat():
                            stability.reset()
                            await asyncio.sleep(poll_interval_ms / 1000.0)
                            continue
                        latest = await read_new_response(page, self.selectors.response_container, before_count)
                        current_text = ""
                        if latest is not None:
                            current_text = latest
                            saw_response = True
                        if len(current_text) > len(emitted):
                            delta = current_text[len(emitted) :]
                            emitted = current_text
                            activity_this_tick = True
                            _record_activity(time.monotonic())
                            if on_delta is not None and not is_transient_ui_error(current_text):
                                on_delta(delta)
                        else:
                            act_fp = await read_response_activity_fingerprint(page, before_activity_count)
                            if act_fp and act_fp != last_activity_fp:
                                last_activity_fp = act_fp
                                activity_this_tick = True
                                _record_activity(time.monotonic())

                        generating = await self._any_visible_now(page, self.selectors.stop_button)
                        tool_active = await self._any_visible_now(page, self.selectors.tool_activity_indicator)
                        if approval_tracker is not None:
                            card_visible = await handle_approval_card(
                                page, self.selectors.approval_card, approval_tracker,
                                profile=profile_name, task_id=task_id, poll_interval_ms=poll_interval_ms,
                            )
                        else:
                            card_visible = await self._any_visible_now(page, self.selectors.approval_card)
                        if card_visible and approval_tracker is not None:
                            activity_this_tick = True
                            _record_activity(time.monotonic())
                        busy = generating or tool_active or card_visible
                        if action_tracker is not None and on_action_event is not None:
                            with contextlib.suppress(Exception):
                                scraped = await scrape_visible_actions(
                                    page,
                                    self.selectors,
                                    before_activity_count=before_activity_count,
                                )
                                for ev in action_tracker.ingest(scraped, response_text=emitted, busy=busy):
                                    on_action_event(ev)
                                if card_visible:
                                    approval_ev = action_tracker.emit_status(
                                        "Waiting for tool approval",
                                        status="running",
                                        event_id="approval",
                                    )
                                    if approval_ev is not None:
                                        on_action_event(approval_ev)
                                elif action_tracker.is_running("approval"):
                                    approval_done = action_tracker.emit_status(
                                        "Tool approval resolved",
                                        status="done",
                                        event_id="approval",
                                    )
                                    if approval_done is not None:
                                        on_action_event(approval_done)
                        if busy:
                            saw_busy = True
                            if on_dom_activity is not None:
                                on_dom_activity()
                            if nudged:
                                post_nudge_idle_deadline = None
                                if not nudge_activity_seen:
                                    activity_this_tick = True
                                    _record_activity(time.monotonic())
                        elif nudged and nudge_activity_seen and not emitted and not activity_this_tick:
                            now_idle = time.monotonic()
                            if post_nudge_idle_deadline is None:
                                post_nudge_idle_deadline = now_idle + max(nudge_wait_s, 0.0)
                            if now_idle >= post_nudge_idle_deadline:
                                break
                        if not busy and is_transient_ui_error(emitted):
                            if stability.observe(emitted, busy=False, now=time.monotonic()):
                                if not reloaded_once and (reload_u := _continuable_url()) is not None:
                                    reloaded_once = True
                                    early_r, reloaded_txt = await _reload_and_recover(reload_u)
                                    if early_r is not None:
                                        return early_r
                                    if reloaded_txt and not is_transient_ui_error(reloaded_txt):
                                        emitted = reloaded_txt
                                        saw_response = True
                                        stability.reset()
                                        _record_activity(time.monotonic(), touch_dom=False)
                                        if on_delta is not None:
                                            on_delta(reloaded_txt)
                                        continue
                                raise GemdelegateError(
                                    "TRANSIENT_UI_ERROR",
                                    f"Gemini Web UI returned transient error: {emitted.strip()}",
                                    "retry with `gmd ask --continue`",
                                )
                        elif on_poll is not None:
                            if stability.observe(emitted, busy=busy, now=time.monotonic(), allow_empty=saw_busy):
                                if (late := on_poll()) is not None:
                                    return AskResponse(
                                        response=late.response,
                                        model=late.model or model,
                                        chat_url=late.chat_url or locked_chat_url or page.url,
                                    )
                                if nudge_prompt and not nudged:
                                    pre_nudge_reply = emitted
                                    nudge_composer = await self._first_visible(
                                        page, self.selectors.composer, timeout_ms=5000
                                    )
                                    if not _on_expected_chat():
                                        stability.reset()
                                        await asyncio.sleep(poll_interval_ms / 1000.0)
                                        continue
                                    if nudge_composer is None:
                                        return AskResponse(
                                            response=pre_nudge_reply.strip(),
                                            model=model,
                                            chat_url=locked_chat_url or page.url,
                                        )
                                    next_before_count, _ = await snapshot_responses(
                                        page, self.selectors.response_container
                                    )
                                    next_before_activity_count = await snapshot_activity_containers(page)
                                    await self._click_and_pace(nudge_composer)
                                    if not _on_expected_chat():
                                        stability.reset()
                                        await asyncio.sleep(poll_interval_ms / 1000.0)
                                        continue
                                    await self._input_prompt(page, nudge_composer, nudge_prompt)
                                    nudge_send = await self._first_visible(
                                        page, self.selectors.send_button, timeout_ms=3000
                                    )
                                    if not _on_expected_chat():
                                        stability.reset()
                                        await asyncio.sleep(poll_interval_ms / 1000.0)
                                        continue
                                    await self._submit_prompt(nudge_composer, nudge_send, nudge_prompt)
                                    before_count = next_before_count
                                    before_activity_count = next_before_activity_count
                                    last_activity_fp = ""
                                    nudged = True
                                    nudge_activity_seen = False
                                    post_nudge_idle_deadline = None
                                    stability.reset()
                                    emitted = ""
                                    if action_tracker is not None:
                                        action_tracker.reset_response_progress()
                                    saw_response = False
                                    saw_busy = False
                                    last_change = time.monotonic()
                                    deadline = time.monotonic() + max(nudge_wait_s, 0.0)
                                else:
                                    reply_text = (emitted or pre_nudge_reply).strip()
                                    return AskResponse(
                                        response=reply_text, model=model, chat_url=locked_chat_url or page.url
                                    )
                        elif busy:
                            last_change = time.monotonic()
                        elif saw_response and (time.monotonic() - last_change) * 1000 >= settle_ms:
                            return AskResponse(
                                response=emitted.strip(), model=model, chat_url=locked_chat_url or page.url
                            )
                    except Exception as poll_exc:
                        if not _is_target_closed_error(poll_exc):
                            raise
                        if on_poll is not None and (early_closed := on_poll()) is not None:
                            return AskResponse(
                                response=early_closed.response,
                                model=early_closed.model or model,
                                chat_url=early_closed.chat_url or locked_chat_url or "",
                            )
                        recover_url = _continuable_url()
                        last_closed_exc: Exception = poll_exc
                        if recover_url is not None and tab_recoveries < self.max_tab_recoveries:
                            recovered = False
                            while tab_recoveries < self.max_tab_recoveries:
                                try:
                                    early_rec = await _reopen_session_tab(recover_url)
                                    if early_rec is not None:
                                        return early_rec
                                    recovered = True
                                    break
                                except GemdelegateError:
                                    raise
                                except Exception as rec_exc:
                                    if not _is_target_closed_error(rec_exc) and not _is_transient_goto_error(rec_exc):
                                        raise GemdelegateError(
                                            "TRANSIENT_UI_ERROR",
                                            f"Gemini browser tab recovery failed: {rec_exc}",
                                            "retry with `gmd ask --continue`",
                                        ) from rec_exc
                                    last_closed_exc = rec_exc
                            if recovered:
                                continue
                        raise GemdelegateError(
                            "TRANSIENT_UI_ERROR",
                            f"Gemini browser tab/page closed during polling: {last_closed_exc}",
                            "retry with `gmd ask --continue`",
                        ) from last_closed_exc
                    await asyncio.sleep(poll_interval_ms / 1000.0)

                if on_poll is not None and (late := on_poll()) is not None:
                    return AskResponse(
                        response=late.response,
                        model=late.model or model,
                        chat_url=late.chat_url or locked_chat_url or page.url,
                    )

                _notify_chat_url()
                now_exit = time.monotonic()
                hard_exceeded = hard_deadline is not None and now_exit >= hard_deadline
                post_nudge_idle_expired = (
                    post_nudge_idle_deadline is not None and now_exit >= post_nudge_idle_deadline
                )
                if nudged and (not nudge_activity_seen or post_nudge_idle_expired) and not hard_exceeded:
                    reply_text = (emitted or pre_nudge_reply).strip()
                    return AskResponse(response=reply_text, model=model, chat_url=locked_chat_url or page.url)
                if not hard_exceeded and not reloaded_once and (reload_u := _continuable_url()) is not None:
                    reloaded_once = True
                    early_r, reloaded_txt = await _reload_and_recover(reload_u)
                    if early_r is not None:
                        return early_r
                    still_busy = (
                        await self._any_visible_now(page, self.selectors.stop_button)
                        or await self._any_visible_now(page, self.selectors.tool_activity_indicator)
                        or await self._any_visible_now(page, self.selectors.approval_card)
                    )
                    if (
                        reloaded_txt
                        and not is_transient_ui_error(reloaded_txt)
                        and not still_busy
                        and not (on_poll is not None and nudge_prompt and not nudged)
                    ):
                        if on_delta is not None and len(reloaded_txt) > len(emitted):
                            on_delta(reloaded_txt[len(emitted) :])
                        return AskResponse(response=reloaded_txt.strip(), model=model, chat_url=reload_u)

                if _on_expected_chat():
                    stop_btn = await self._first_visible(page, self.selectors.stop_button, timeout_ms=1000)
                    if stop_btn is not None:
                        with contextlib.suppress(Exception):
                            await click_locator_resilient(
                                stop_btn, timeout_ms=2000, force_timeout_ms=2000, allow_js_fallback=True
                            )

                if hard_exceeded:
                    raise GemdelegateError(
                        "RESPONSE_TIMEOUT",
                        f"Gemini response exceeded hard ceiling max_task_duration_s={max_task_duration_s}s",
                        "increase limits.max_task_duration_s",
                    )
                raise GemdelegateError(
                    "RESPONSE_TIMEOUT", f"Gemini response timed out after {timeout_s}s", "increase --timeout"
                )
            except GemdelegateError as exc:
                action_turn_error = exc.message
                if (
                    exc.code in {"UI_SELECTOR_FAILED", "GATE_MISMATCH", "ACCOUNT_MISMATCH", "CHAT_URL_MISMATCH"}
                    and page is not None
                ):
                    await write_failure_diagnostic(
                        page,
                        error_code=exc.code,
                        error_message=exc.message,
                        profile_dir=profile_dir,
                        probe_selectors={
                            "composer": self.selectors.composer,
                            "model_picker_button": self.selectors.model_picker_button,
                            "task_mode_button": self.selectors.task_mode_button,
                        },
                        extra={
                            "headed": headed,
                            "stale_flags": has_stale_launch_flags(
                                meta, extra_args=extra_args, password_store=password_store
                            ),
                            "last_seen_picker": getattr(self, "_last_seen_picker", None),
                        },
                    )
                    if dump_dom_dir is not None:
                        await dump_page_dom(page, dump_dom_dir)
                raise
            except BaseException as exc:
                action_turn_error = str(exc) or type(exc).__name__
                raise
            finally:
                if action_tracker is not None and on_action_event is not None:
                    with contextlib.suppress(Exception):
                        for ev in action_tracker.finalize(ok=not action_turn_error, error_detail=action_turn_error):
                            on_action_event(ev)
                if page is not None and resp_handler is not None and hasattr(page, "remove_listener"):
                    with contextlib.suppress(Exception):
                        page.remove_listener("response", resp_handler)
                if page is not None and not reuse_tab:
                    with contextlib.suppress(Exception):
                        await page.close()
                elif page is not None and reuse_tab and not headed:
                    with contextlib.suppress(Exception):
                        await page.goto("about:blank", wait_until="domcontentloaded", timeout=3000)
                with contextlib.suppress(Exception):
                    await browser.close()

    async def probe_auth(
        self, *, profile_dir: Path, proxy_url: str, timezone: str, max_concurrency: int,
        browser_binary: str = "", extra_args: list[str] | None = None,
        password_store: str = "basic", headed: bool = True, keep_alive: bool = True,
        webrtc_js_patch: bool = False,
        page_load_timeout_s: float = 120.0,
        profile_name: str = "",
    ) -> bool:
        from playwright.async_api import async_playwright

        page = None
        async with async_playwright() as p:
            exe = resolve_browser_binary(browser_binary, p.chromium.executable_path)
            meta = ensure_cdp_browser(
                profile_dir, proxy_url=proxy_url, timezone=timezone, headed=headed,
                browser_binary=exe, extra_args=extra_args,
                max_concurrency=max_concurrency, password_store=password_store,
                profile_name=profile_name, expected_self_slots=0,
            )
            browser = await p.chromium.connect_over_cdp(meta.ws_url)
            reuse_tab = keep_alive and max_concurrency <= 1
            authenticated = False
            try:
                page, _ = await self._acquire_page(
                    browser, timezone, webrtc_js_patch=webrtc_js_patch, reuse_tab=reuse_tab
                )
                await self._ensure_headless_desktop_viewport(page, headed=headed)
                await page.goto(
                    GEMINI_APP_URL,
                    wait_until="domcontentloaded",
                    timeout=max(1000, int(page_load_timeout_s * 1000)),
                )
                self.last_page_lang = None
                with contextlib.suppress(Exception):
                    lang_val = await page.evaluate("() => document.documentElement.lang || ''")
                    if isinstance(lang_val, str) and lang_val.strip():
                        self.last_page_lang = lang_val.strip()
                if await self._first_visible(page, self.selectors.sign_in_indicator, timeout_ms=1500) is not None:
                    return False
                authenticated = await self._first_visible(page, self.selectors.composer, timeout_ms=5000) is not None
                return authenticated
            finally:
                if page is not None and not reuse_tab:
                    with contextlib.suppress(Exception):
                        await page.close()
                elif page is not None and reuse_tab and not headed:
                    with contextlib.suppress(Exception):
                        await page.goto("about:blank", wait_until="domcontentloaded", timeout=3000)
                with contextlib.suppress(Exception):
                    await browser.close()
                if not keep_alive or not authenticated:
                    self.shutdown_if_idle(profile_dir, max_concurrency)

    async def headed_login(
        self, *, profile_dir: Path, proxy_url: str, timezone: str, timeout_s: float,
        browser_binary: str = "", extra_args: list[str] | None = None, password_store: str = "basic",
    ) -> None:
        exe = resolve_browser_binary(browser_binary, "")
        if not exe:
            from playwright.async_api import async_playwright
            async with async_playwright() as p:
                exe = resolve_browser_binary(browser_binary, p.chromium.executable_path)
        await asyncio.to_thread(
            launch_standalone_login, profile_dir, url=GEMINI_APP_URL, proxy_url=proxy_url, timezone=timezone,
            timeout_s=timeout_s, browser_binary=exe, extra_args=extra_args, password_store=password_store,
        )
