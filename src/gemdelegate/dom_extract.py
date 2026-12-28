"""dom_extract.py: stdlib HTML-to-Markdown conversion and response DOM helpers."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import re
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any

from .action_events import ActionStatus, ActionType, ScrapedAction

if TYPE_CHECKING:
    from .selectors import SelectorSet

_IGNORED_TAGS = frozenset({"button", "svg", "mat-icon", "script", "style"})
_LANG_RE = re.compile(r"\b(?:language|lang)-([A-Za-z0-9_+-]+)\b")
_WS_RE = re.compile(r"\s+")
_BACKTICK_RUN_RE = re.compile(r"`+")
_FENCE_OPEN_RE = re.compile(r"^(`{3,})")


class _HtmlToMarkdownParser(HTMLParser):
    """Minimal stdlib HTMLParser converting Gemini response HTML to Markdown."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._out: list[str] = []
        self._ignore_depth = 0
        self._in_pre = False
        self._pre_lang = ""
        self._pre_buf: list[str] = []
        self._in_inline_code = False
        self._inline_code_buf: list[str] = []
        self._list_stack: list[list[Any]] = []
        self._link_stack: list[tuple[str, list[str]]] = []
        self._blockquote_buffers: list[list[str]] = []

    def _target(self) -> list[str]:
        if self._link_stack:
            return self._link_stack[-1][1]
        if self._blockquote_buffers:
            return self._blockquote_buffers[-1]
        return self._out

    def _emit(self, text: str) -> None:
        if text:
            self._target().append(text)

    def _ends_with_ws(self) -> bool:
        buf = self._target()
        if not buf:
            return True
        last = buf[-1]
        return not last or last[-1].isspace()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if self._ignore_depth > 0:
            if tag in _IGNORED_TAGS:
                self._ignore_depth += 1
            return
        if tag in _IGNORED_TAGS:
            self._ignore_depth = 1
            return

        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if tag == "pre":
            self._in_pre = True
            self._pre_lang = ""
            self._pre_buf = []
            return

        if tag == "code":
            if self._in_pre:
                cls = attr_map.get("class", "")
                m = _LANG_RE.search(cls)
                if m and not self._pre_lang:
                    self._pre_lang = m.group(1)
            else:
                self._in_inline_code = True
                self._inline_code_buf = []
            return

        if self._in_pre:
            if tag == "br":
                self._pre_buf.append("\n")
            return

        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            level = int(tag[1])
            self._emit(f"\n\n{'#' * level} ")
        elif tag == "p":
            if not self._list_stack:
                self._emit("\n\n")
        elif tag == "br":
            self._emit("\n")
        elif tag in {"strong", "b"}:
            self._emit("**")
        elif tag in {"em", "i"}:
            self._emit("*")
        elif tag == "ul":
            if not self._list_stack:
                self._emit("\n\n")
            self._list_stack.append(["ul", 0])
        elif tag == "ol":
            if not self._list_stack:
                self._emit("\n\n")
            self._list_stack.append(["ol", 0])
        elif tag == "li":
            indent = "  " * max(len(self._list_stack) - 1, 0)
            if self._list_stack and self._list_stack[-1][0] == "ol":
                self._list_stack[-1][1] += 1
                prefix = f"{indent}{self._list_stack[-1][1]}. "
            else:
                prefix = f"{indent}- "
            self._emit(f"\n{prefix}")
        elif tag == "blockquote":
            self._blockquote_buffers.append([])
        elif tag == "a":
            self._link_stack.append((attr_map.get("href", "").strip(), []))

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self._ignore_depth > 0:
            if tag in _IGNORED_TAGS:
                self._ignore_depth -= 1
            return

        if tag == "pre" and self._in_pre:
            code_text = "".join(self._pre_buf).strip("\r\n")
            max_run = max((len(m.group(0)) for m in _BACKTICK_RUN_RE.finditer(code_text)), default=0)
            fence_ticks = "`" * max(3, max_run + 1)
            fence = (
                f"{fence_ticks}{self._pre_lang}\n{code_text}\n{fence_ticks}"
                if code_text
                else f"{fence_ticks}{self._pre_lang}\n{fence_ticks}"
            )
            self._in_pre = False
            self._pre_lang = ""
            self._pre_buf = []
            self._emit(f"\n\n{fence}\n\n")
            return

        if tag == "code":
            if not self._in_pre and self._in_inline_code:
                code_text = _WS_RE.sub(" ", "".join(self._inline_code_buf)).strip()
                self._in_inline_code = False
                self._inline_code_buf = []
                if code_text:
                    max_run = max((len(m.group(0)) for m in _BACKTICK_RUN_RE.finditer(code_text)), default=0)
                    if max_run > 0:
                        ticks = "`" * (max_run + 1)
                        self._emit(f"{ticks} {code_text} {ticks}")
                    else:
                        self._emit(f"`{code_text}`")
            return

        if self._in_pre:
            return

        if tag in {"h1", "h2", "h3", "h4", "h5", "h6", "p"}:
            if not self._list_stack or tag != "p":
                self._emit("\n\n")
        elif tag in {"strong", "b"}:
            self._emit("**")
        elif tag in {"em", "i"}:
            self._emit("*")
        elif tag in {"ul", "ol"}:
            if self._list_stack:
                self._list_stack.pop()
            if not self._list_stack:
                self._emit("\n\n")
        elif tag == "blockquote" and self._blockquote_buffers:
            inner = _normalize_markdown("".join(self._blockquote_buffers.pop()))
            if inner:
                quoted = "\n".join(f"> {line}" if line else ">" for line in inner.splitlines())
                self._emit(f"\n\n{quoted}\n\n")
        elif tag == "a" and self._link_stack:
            href, parts = self._link_stack.pop()
            label = "".join(parts).strip()
            if href and label:
                self._emit(f"[{label}]({href})")
            elif label:
                self._emit(label)

    def handle_data(self, data: str) -> None:
        if self._ignore_depth > 0:
            return
        if self._in_pre:
            self._pre_buf.append(data)
            return
        if self._in_inline_code:
            self._inline_code_buf.append(data)
            return
        collapsed = _WS_RE.sub(" ", data)
        if collapsed == " " and self._ends_with_ws():
            return
        if collapsed.startswith(" ") and self._ends_with_ws():
            collapsed = collapsed[1:]
        self._emit(collapsed)

    def result(self) -> str:
        return _normalize_markdown("".join(self._out))


def _normalize_markdown(text: str) -> str:
    """Clean trailing spaces and collapse excess blank lines outside fenced blocks."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    fence_len = 0
    blank_run = 0
    for line in lines:
        stripped = line.strip()
        if fence_len == 0:
            m = _FENCE_OPEN_RE.match(stripped)
            if m:
                fence_len = len(m.group(1))
                blank_run = 0
                out.append(line.rstrip())
                continue
        else:
            if len(stripped) >= fence_len and set(stripped) == {"`"}:
                fence_len = 0
                blank_run = 0
                out.append(line.rstrip())
                continue
            out.append(line)
            continue
        cleaned = line.rstrip()
        if not cleaned:
            blank_run += 1
            if blank_run <= 1:
                out.append("")
        else:
            blank_run = 0
            out.append(cleaned)
    return "\n".join(out).strip()


def html_to_markdown(html: str) -> str:
    """Convert Gemini response HTML to clean Markdown using stdlib html.parser."""
    if not html or not html.strip():
        return ""
    parser = _HtmlToMarkdownParser()
    parser.feed(html)
    parser.close()
    return parser.result()


def response_fingerprint(text: str) -> str:
    """Return deterministic SHA-256 fingerprint of whitespace-normalized text."""
    normalized = " ".join(text.split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


async def extract_response_markdown(element: Any) -> str:
    """Extract Markdown from a Playwright locator via inner_html(), falling back to inner_text()."""
    if hasattr(element, "inner_html"):
        with contextlib.suppress(Exception):
            raw_html = await element.inner_html()
            if isinstance(raw_html, str) and raw_html.strip():
                md = html_to_markdown(raw_html)
                if md:
                    return md
    with contextlib.suppress(Exception):
        raw_text = await element.inner_text()
        if isinstance(raw_text, str):
            return raw_text
    return ""


async def snapshot_responses(page: Any, response_selectors: tuple[str, ...]) -> tuple[int, str]:
    """Snapshot response count and fingerprint of the latest existing response before sending."""
    before_count = 0
    last_text = ""
    for sel in response_selectors:
        loc = page.locator(sel)
        cnt = await loc.count()
        if cnt > before_count:
            before_count = cnt
            last_text = await extract_response_markdown(loc.nth(cnt - 1))
    return before_count, response_fingerprint(last_text)


_TRANSIENT_UI_ERROR_PATTERNS = (
    re.compile(r"^gemini can['’]t respond right now\b"),
    re.compile(r"^couldn['’]t generate a response\b"),
    re.compile(r"^something went wrong\.?(?:\s+please try again\.?)?$"),
    re.compile(r"^an error occurred\.?(?:\s+please try again(?:\s+later)?\.?)?$"),
)
_TRANSIENT_UI_ERROR_MAX_CHARS = 240
_ACTIVITY_CONTAINER_SELECTORS = ("model-response", 'div[data-test-id="model-response"]')


def is_transient_ui_error(text: str) -> bool:
    """Return True when a short Gemini response matches a known transient UI error banner."""
    cleaned = " ".join(text.strip().lower().split())
    if not cleaned or len(cleaned) > _TRANSIENT_UI_ERROR_MAX_CHARS:
        return False
    return any(pat.search(cleaned) is not None for pat in _TRANSIENT_UI_ERROR_PATTERNS)


async def snapshot_activity_containers(page: Any) -> int:
    """Return the current max count of model-response activity containers before sending."""
    before_count = 0
    for sel in _ACTIVITY_CONTAINER_SELECTORS:
        with contextlib.suppress(Exception):
            cnt = await page.locator(sel).count()
            if cnt > before_count:
                before_count = cnt
    return before_count


async def read_response_activity_fingerprint(page: Any, before_count: int) -> str:
    """Fingerprint full model-response text (including thinking/tool steps) for liveness tracking."""
    for sel in _ACTIVITY_CONTAINER_SELECTORS:
        with contextlib.suppress(Exception):
            loc = page.locator(sel)
            cnt = await loc.count()
            if cnt > before_count:
                el = loc.nth(cnt - 1)
                if hasattr(el, "inner_text"):
                    raw = await el.inner_text()
                    if isinstance(raw, str) and raw.strip():
                        return response_fingerprint(raw)
    return ""


async def read_new_response(page: Any, response_selectors: tuple[str, ...], before_count: int) -> str | None:
    """Read Markdown from a newly appended response container (strictly requiring cnt > before_count)."""
    for sel in response_selectors:
        loc = page.locator(sel)
        cnt = await loc.count()
        if cnt > before_count:
            return await extract_response_markdown(loc.nth(cnt - 1))
    return None


async def _get_attr_fast(el: Any, attr: str, timeout_ms: int = 250) -> str | None:
    try:
        val = await el.get_attribute(attr, timeout=timeout_ms)
    except TypeError:
        val = await el.get_attribute(attr)
    except Exception:
        return None
    return val if isinstance(val, str) else None


async def is_mode_toggle_active(el: Any) -> bool:
    """Return True if a Gemini mode toggle button reports an active/selected ARIA or CSS state."""
    for attr in ("aria-pressed", "aria-selected", "aria-checked", "data-selected"):
        val = await _get_attr_fast(el, attr)
        if val is not None:
            norm = val.strip().lower()
            if norm == "true":
                return True
            if norm == "false":
                return False
    cls = await _get_attr_fast(el, "class")
    if cls is not None:
        tokens = {t.strip().lower() for t in cls.split() if t.strip()}
        if tokens & {"selected", "active", "is-active", "is-selected", "mdc-tab--active"}:
            return True
    return False


async def read_composer_text(composer: Any) -> str:
    """Read normalized text from a Gemini composer (contenteditable or textarea)."""
    text = ""
    if hasattr(composer, "inner_text"):
        with contextlib.suppress(Exception):
            raw = await composer.inner_text()
            if isinstance(raw, str):
                text = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text and hasattr(composer, "input_value"):
        with contextlib.suppress(Exception):
            raw = await composer.input_value()
            if isinstance(raw, str):
                text = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    return text


async def read_page_visibility_state(page: Any) -> str:
    """Return document.visibilityState if available on page, else empty string."""
    if hasattr(page, "evaluate"):
        with contextlib.suppress(Exception):
            vis_state = await page.evaluate("() => document.visibilityState")
            if isinstance(vis_state, str) and vis_state:
                return vis_state
    return ""


async def probe_raf_active(page: Any, *, timeout_ms: int = 300) -> bool | None:
    """Return True if requestAnimationFrame fires within timeout_ms, False if stalled, None if unavailable."""
    if not hasattr(page, "evaluate"):
        return None
    wait_ms = max(50, int(timeout_ms))
    script = (
        f"() => new Promise(resolve => {{"
        f" if (typeof requestAnimationFrame !== 'function') {{ resolve(null); return; }}"
        f" const t = setTimeout(() => resolve(false), {wait_ms});"
        f" requestAnimationFrame(() => {{ clearTimeout(t); resolve(true); }});"
        f" }})"
    )
    with contextlib.suppress(Exception):
        res = await asyncio.wait_for(page.evaluate(script), timeout=(wait_ms + 500) / 1000.0)
        if isinstance(res, bool):
            return res
    return None


async def read_ui_host_state(page: Any, host_tags: tuple[str, ...]) -> dict[str, Any]:
    """Check whether expected Angular host custom elements are mounted in the DOM."""
    if not host_tags or not hasattr(page, "evaluate"):
        return {}
    safe_tags = [t for t in host_tags if re.fullmatch(r"[A-Za-z0-9_-]+", t)]
    if not safe_tags:
        return {}
    tags_js = ", ".join(f'"{t}"' for t in safe_tags)
    script = (
        f"() => {{"
        f" const hosts = {{}};"
        f" for (const tag of [{tags_js}]) {{ hosts[tag] = !!document.querySelector(tag); }}"
        f" const ia = document.querySelector('input-area-v2 .input-area');"
        f" return {{ hosts, input_area_ready: ia ? ia.classList.contains('children-ready') : null }};"
        f" }}"
    )
    with contextlib.suppress(Exception):
        res = await page.evaluate(script)
        if isinstance(res, dict):
            return res
    return {}


async def prepare_composer_prompt(
    page: Any,
    composer: Any,
    prompt: str,
    *,
    click_and_pace: Any,
    input_prompt: Any,
) -> str:
    """Check existing composer text: insert if empty, reuse if identical, replace if different."""
    existing = await read_composer_text(composer)
    target = prompt.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not existing:
        await click_and_pace(composer)
        await input_prompt(page, composer, prompt)
        return "inserted"
    if existing == target:
        await click_and_pace(composer)
        return "reused"
    await click_and_pace(composer)
    cleared = False
    if hasattr(composer, "fill"):
        with contextlib.suppress(Exception):
            await composer.fill("")
            cleared = True
    if not cleared and hasattr(page, "keyboard"):
        with contextlib.suppress(Exception):
            await page.keyboard.press("ControlOrMeta+a")
            await page.keyboard.press("Backspace")
    await input_prompt(page, composer, prompt)
    return "replaced"


async def _locator_actionable_now(loc: Any, *, timeout_ms: int = 500) -> bool:
    """Return False if a locator explicitly reports hidden, disabled, or detached."""
    if hasattr(loc, "is_visible"):
        try:
            if not await loc.is_visible():
                return False
        except Exception:
            return False
    if hasattr(loc, "is_enabled"):
        try:
            try:
                enabled = await loc.is_enabled(timeout=timeout_ms)
            except TypeError:
                enabled = await loc.is_enabled()
            if not enabled:
                return False
        except Exception:
            return False
    return True


async def try_js_click_if_actionable(loc: Any, *, timeout_ms: int = 3000) -> bool:
    """Invoke DOM el.click() if locator supports evaluate() and is currently visible and enabled."""
    if not hasattr(loc, "evaluate") or not await _locator_actionable_now(loc):
        return False
    with contextlib.suppress(Exception):
        try:
            await loc.evaluate("el => el.click()", timeout=timeout_ms)
        except TypeError:
            await loc.evaluate("el => el.click()")
        return True
    return False


async def click_locator_resilient(
    loc: Any,
    *,
    timeout_ms: int = 5000,
    force_timeout_ms: int = 3000,
    allow_js_fallback: bool = False,
) -> None:
    """Click a locator, falling back to force/JS click when rAF stability checks stall on occluded windows."""
    try:
        try:
            await loc.click(timeout=timeout_ms)
            return
        except TypeError:
            await loc.click()
            return
    except Exception as first_exc:
        if "intercepts pointer events" in str(first_exc).lower():
            raise
        if not await _locator_actionable_now(loc):
            raise
        last_exc: Exception = first_exc
        with contextlib.suppress(TypeError):
            try:
                await loc.click(force=True, timeout=force_timeout_ms)
                return
            except TypeError:
                raise
            except Exception as force_exc:
                last_exc = force_exc
        if allow_js_fallback and hasattr(loc, "evaluate"):
            try:
                try:
                    await loc.evaluate("el => el.click()", timeout=force_timeout_ms)
                except TypeError:
                    await loc.evaluate("el => el.click()")
                return
            except Exception as js_exc:
                last_exc = js_exc
        if last_exc is first_exc:
            raise
        raise last_exc from first_exc


async def ensure_ui_mode(
    page: Any,
    mode: str,
    *,
    task_selectors: tuple[str, ...],
    chat_selectors: tuple[str, ...],
    first_visible: Any,
    required: bool = True,
    verify_timeout_s: float = 2.0,
    verify_poll_s: float = 0.1,
    pace_after_click_s: float = 0.0,
    sleep_fn: Any = None,
    click_timeout_ms: int = 5000,
    toggle_timeout_ms: int | None = None,
) -> bool:
    """Ensure Gemini Web is in the requested UI mode ('task' or 'chat'); fail closed when required."""
    import asyncio
    import time

    from .errors import GemdelegateError

    _sleep = sleep_fn if sleep_fn is not None else asyncio.sleep
    target_is_chat = mode == "chat"
    selectors = chat_selectors if target_is_chat else task_selectors
    label = "Chat" if target_is_chat else "Task"
    config_key = "selectors.chat_mode_button" if target_is_chat else "selectors.task_mode_button"

    if required and not target_is_chat:
        lookup_timeout_ms = max(1000, int(toggle_timeout_ms)) if toggle_timeout_ms is not None else 15000
    else:
        lookup_timeout_ms = 2000
    btn = await first_visible(page, selectors, timeout_ms=lookup_timeout_ms)
    if btn is None:
        if target_is_chat:
            # Accounts without the Task/Chat segmented toggle are already in Chat mode.
            task_btn = await first_visible(page, task_selectors, timeout_ms=1000)
            if task_btn is None:
                return True
        if required:
            raise GemdelegateError(
                "GATE_MISMATCH",
                f"could not locate Gemini {label} mode toggle",
                f"verify {label} mode is available on this account or override {config_key} in config.toml",
            )
        return False
    if await is_mode_toggle_active(btn):
        return True
    if hasattr(btn, "wait_for"):
        with contextlib.suppress(Exception):
            await btn.wait_for(state="visible", timeout=3000)
    try:
        await click_locator_resilient(
            btn,
            timeout_ms=click_timeout_ms,
            force_timeout_ms=3000,
            allow_js_fallback=True,
        )
    except Exception as first_exc:
        # Re-locate once in case Angular re-rendered/detached the toggle during page hydration.
        click_exc: Exception | None = first_exc
        refreshed_btn = await first_visible(page, selectors, timeout_ms=3000)
        if refreshed_btn is not None:
            if await is_mode_toggle_active(refreshed_btn):
                return True
            try:
                await click_locator_resilient(
                    refreshed_btn,
                    timeout_ms=click_timeout_ms,
                    force_timeout_ms=3000,
                    allow_js_fallback=True,
                )
                btn = refreshed_btn
                click_exc = None
            except Exception as retry_exc:
                click_exc = retry_exc
        if click_exc is not None:
            if required:
                raise GemdelegateError(
                    "GATE_MISMATCH",
                    f"failed to click Gemini {label} mode toggle: {click_exc}",
                    f"verify {label} mode in the headed window or override {config_key} in config.toml",
                ) from click_exc
            return False
    if pace_after_click_s > 0:
        await _sleep(pace_after_click_s)
    refresh_ms = max(400, len(selectors) * 80)

    async def _poll_active(target: Any) -> bool:
        deadline = time.monotonic() + max(verify_timeout_s, 0.0)
        while True:
            if await is_mode_toggle_active(target):
                return True
            refreshed = await first_visible(page, selectors, timeout_ms=refresh_ms)
            if refreshed is not None and await is_mode_toggle_active(refreshed):
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(verify_poll_s)

    if await _poll_active(btn):
        return True
    # Fallback for occluded/Wayland windows where Playwright force=True succeeds
    # without raising yet the browser compositor drops the pointer event.
    js_target = await first_visible(page, selectors, timeout_ms=3000) or btn
    if await is_mode_toggle_active(js_target):
        return True
    if await try_js_click_if_actionable(js_target, timeout_ms=3000):
        if pace_after_click_s > 0:
            await _sleep(pace_after_click_s)
        if await _poll_active(js_target):
            return True
    if required:
        diag_parts: list[str] = []
        aria_pressed = await _get_attr_fast(js_target, "aria-pressed")
        if aria_pressed is not None:
            diag_parts.append(f"aria-pressed={aria_pressed!r}")
        vis_state = await read_page_visibility_state(page)
        if vis_state:
            diag_parts.append(f"visibility={vis_state}")
        diag_suffix = f" ({', '.join(diag_parts)})" if diag_parts else ""
        raise GemdelegateError(
            "GATE_MISMATCH",
            f"Gemini {label} mode toggle did not activate after click{diag_suffix}",
            f"verify {label} mode in the headed window or override {config_key} in config.toml",
        )
    return False


async def ensure_task_mode(
    page: Any,
    selectors: tuple[str, ...],
    *,
    first_visible: Any,
    required: bool = True,
    verify_timeout_s: float = 2.0,
    verify_poll_s: float = 0.1,
    pace_after_click_s: float = 0.0,
    sleep_fn: Any = None,
    click_timeout_ms: int = 5000,
    toggle_timeout_ms: int | None = None,
) -> bool:
    """Ensure Gemini Web is in Task mode (not Chat mode) before sending a prompt; fail closed when required."""
    return await ensure_ui_mode(
        page,
        "task",
        task_selectors=selectors,
        chat_selectors=(),
        first_visible=first_visible,
        required=required,
        verify_timeout_s=verify_timeout_s,
        verify_poll_s=verify_poll_s,
        pace_after_click_s=pace_after_click_s,
        sleep_fn=sleep_fn,
        click_timeout_ms=click_timeout_ms,
        toggle_timeout_ms=toggle_timeout_ms,
    )


_ACTION_TITLE_MAX_CHARS = 200
_ACTION_SUBTITLE_MAX_CHARS = 300
_ACTION_DETAIL_MAX_CHARS = 2000

_HIDDEN_STYLE_RE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.IGNORECASE)
_SKILL_HINT_RE = re.compile(
    r"\b(?:using\s+skill|loaded\s+skill|skill\s*:|lookup_skills|get_skill_resources|skill\s+usage)\b",
    re.IGNORECASE,
)
_MEMORY_HINT_RE = re.compile(
    r"\b(?:memory|remembered|recalled|saved\s+to\s+memory|memory_view|memory_save|memory_search|memory_manage)\b",
    re.IGNORECASE,
)
_TOOL_HINT_RE = re.compile(
    r"\b(?:calling\s+tool|running\s+tool|used\s+tool|tool\s+call|tool\s+execution|mcp|gembridge|"
    r"files_read|files_patch|files_search|files_write|shell_exec|exec_tool|"
    r"code\s+execution|web\s+search|searching\s+the\s+web|browsing)\b",
    re.IGNORECASE,
)
_THINKING_HINT_RE = re.compile(
    r"\b(?:thinking|thought\s+for|reasoning|analyzing|planning|evaluating)\b",
    re.IGNORECASE,
)
_ERROR_HINT_RE = re.compile(
    r"\b(?:failed|error\s*:|timed\s+out|timeout|denied|rejected|exception)\b",
    re.IGNORECASE,
)
_RUNNING_TEXT_RE = re.compile(
    r"^(?:calling|running|thinking|loading|searching|reading|checking|analyzing|executing|fetching)\b",
    re.IGNORECASE,
)
_DONE_TEXT_RE = re.compile(
    r"\b(?:done|completed|finished|thought\s+for\s+\d|loaded|called|executed|found)\b",
    re.IGNORECASE,
)

_SPINNER_TAGS = frozenset({"mat-spinner", "mat-progress-spinner", "mat-progress-bar"})
_ICON_TAGS = frozenset({"mat-icon", "svg"})
_SKIP_TEXT_TAGS = frozenset({"script", "style", "button"})
_VOID_HTML_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)
_TITLE_CLASS_TOKENS = frozenset({"title", "action-title", "step-title", "tool-name", "header-title", "label"})
_SUBTITLE_CLASS_TOKENS = frozenset({"subtitle", "action-subtitle", "step-subtitle", "meta", "description"})
_DETAIL_CLASS_TOKENS = frozenset({"detail", "action-detail", "step-detail", "tool-output", "expanded-content"})
_SPINNER_CLASS_TOKENS = frozenset({"spinner", "loading", "in-progress", "pulsing", "running"})
_ERROR_ICONS = frozenset({"error", "error_outline", "cancel", "warning", "report", "close"})
_RUNNING_ICONS = frozenset({"sync", "autorenew", "hourglass_empty", "hourglass_top", "pending", "progress_activity"})
_DONE_ICONS = frozenset({"check", "check_circle", "check_circle_outline", "done", "task_alt"})
_TOOL_ICONS = frozenset({"build", "terminal", "handyman", "construction", "code", "search", "travel_explore", "api"})
_SKILL_ICONS = frozenset({"extension", "auto_awesome", "workspace_premium"})
_MEMORY_ICONS = frozenset({"memory", "bookmark", "neurology", "history"})
_THINKING_ICONS = frozenset({"psychology", "lightbulb", "spark", "tips_and_updates"})
_ACTION_ATTR_KEYS = (
    "id",
    "data-action-id",
    "data-step-id",
    "data-id",
    "data-test-id",
    "data-status",
    "data-state",
    "data-loading",
    "aria-busy",
    "aria-label",
    "aria-expanded",
    "class",
)


def _truncate_clean(text: str, max_chars: int) -> str:
    cleaned = _WS_RE.sub(" ", text).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(0, max_chars - 3)].rstrip() + "..."


def classify_action_type(
    title: str,
    *,
    subtitle: str = "",
    tag: str = "",
    attrs: dict[str, str] | None = None,
    icons: tuple[str, ...] = (),
) -> ActionType:
    """Classify a scraped DOM action into a normalized ActionType using text, tag, attrs, and icons."""
    combined = f"{title} {subtitle}".strip()
    attr_map = attrs or {}
    test_id = attr_map.get("data-test-id", "").lower()
    cls = attr_map.get("class", "").lower()
    tag_l = tag.lower()
    icon_set = {ic.strip().lower() for ic in icons if ic.strip()}

    if "skill" in test_id or "skill" in cls or _SKILL_HINT_RE.search(combined):
        return "skill"
    if "memory" in test_id or "memory" in cls or _MEMORY_HINT_RE.search(combined):
        return "memory"
    if (
        tag_l in {"tool-call-item", "mcp-tool-call-status"}
        or "tool" in test_id
        or "mcp" in test_id
        or "tool-call" in cls
        or bool(icon_set & _TOOL_ICONS)
        or _TOOL_HINT_RE.search(combined)
    ):
        return "tool_call"
    if (
        tag_l in {"model-thoughts", "thought-step", "thoughts-container"}
        or "thought" in test_id
        or "thinking" in test_id
        or "thought" in cls
        or "thinking" in cls
        or bool(icon_set & _THINKING_ICONS)
        or _THINKING_HINT_RE.search(combined)
    ):
        return "thinking"
    if bool(icon_set & _SKILL_ICONS):
        return "skill"
    if bool(icon_set & _MEMORY_ICONS):
        return "memory"
    return "status"


def infer_action_status(
    title: str,
    *,
    subtitle: str = "",
    attrs: dict[str, str] | None = None,
    icons: tuple[str, ...] = (),
    has_spinner: bool = False,
    default_status: ActionStatus = "done",
) -> ActionStatus:
    """Infer running/done/error status from element attributes, classes, icons, and text."""
    attr_map = attrs or {}
    data_status = (attr_map.get("data-status") or attr_map.get("data-state") or "").strip().lower()
    aria_busy = attr_map.get("aria-busy", "").strip().lower()
    data_loading = attr_map.get("data-loading", "").strip().lower()
    cls_tokens = {t.strip().lower() for t in attr_map.get("class", "").split() if t.strip()}
    icon_set = {ic.strip().lower() for ic in icons if ic.strip()}
    combined = f"{title} {subtitle}".strip()

    if (
        data_status in {"error", "failed", "failure"}
        or bool(cls_tokens & {"error", "failed", "is-error", "status-error"})
        or bool(icon_set & _ERROR_ICONS)
        or _ERROR_HINT_RE.search(combined) is not None
    ):
        return "error"

    if (
        aria_busy == "true"
        or data_loading == "true"
        or data_status in {"running", "pending", "loading", "in_progress", "in-progress", "active"}
        or has_spinner
        or bool(cls_tokens & _SPINNER_CLASS_TOKENS)
        or bool(icon_set & _RUNNING_ICONS)
    ):
        return "running"

    if (
        aria_busy == "false"
        or data_status in {"done", "complete", "completed", "success", "finished"}
        or bool(cls_tokens & {"done", "complete", "completed", "success", "finished"})
        or bool(icon_set & _DONE_ICONS)
    ):
        return "done"

    stripped_title = title.strip()
    if stripped_title.endswith(("...", "…")):
        return "running"
    if _DONE_TEXT_RE.search(combined) is not None:
        return "done"
    if _RUNNING_TEXT_RE.search(stripped_title) is not None:
        return "running"
    return default_status


class _ActionItemHtmlParser(HTMLParser):
    """Read-only HTML parser extracting title, subtitle, expanded detail, icons, and spinner hints."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.icons: list[str] = []
        self.has_spinner = False
        self.title_parts: list[str] = []
        self.subtitle_parts: list[str] = []
        self.detail_parts: list[str] = []
        self._visible_chunks: list[str] = []
        self._stack: list[tuple[str, str]] = []  # (tag, role)
        self._hidden_depth = 0
        self._icon_depth = 0
        self._icon_buf: list[str] = []
        self._title_depth = 0
        self._subtitle_depth = 0
        self._detail_depth = 0

    def _is_visually_hidden_attrs(self, tag: str, attr_map: dict[str, str]) -> bool:
        if "hidden" in attr_map:
            return True
        if _HIDDEN_STYLE_RE.search(attr_map.get("style", "")):
            return True
        if tag == "details" and "open" not in attr_map:
            return True
        cls_tokens = {t.strip().lower() for t in attr_map.get("class", "").split() if t.strip()}
        return bool(cls_tokens & {"hidden", "collapsed", "sr-only", "cdk-visually-hidden"})

    def _is_aria_hidden(self, attr_map: dict[str, str]) -> bool:
        return attr_map.get("aria-hidden", "").strip().lower() == "true"

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        is_void = tag in _VOID_HTML_TAGS
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        cls_tokens = {t.strip().lower() for t in attr_map.get("class", "").split() if t.strip()}
        test_id = attr_map.get("data-test-id", "").lower()

        if self._hidden_depth > 0:
            if not is_void:
                self._hidden_depth += 1
                self._stack.append((tag, "hidden"))
            return

        if tag in _SKIP_TEXT_TAGS or self._is_visually_hidden_attrs(tag, attr_map):
            if not is_void:
                self._hidden_depth = 1
                self._stack.append((tag, "hidden"))
            return

        if (
            tag in _SPINNER_TAGS
            or attr_map.get("role", "").lower() == "progressbar"
            or bool(cls_tokens & _SPINNER_CLASS_TOKENS)
            or attr_map.get("aria-busy", "").lower() == "true"
        ):
            self.has_spinner = True

        # Extract icon hints before aria-hidden filtering because Angular Material
        # automatically sets aria-hidden="true" on <mat-icon> elements.
        if tag in _ICON_TAGS:
            for k in ("data-icon", "aria-label"):
                if attr_map.get(k, "").strip():
                    self.icons.append(attr_map[k].strip())
            if not is_void:
                self._icon_depth += 1
                if self._icon_depth == 1:
                    self._icon_buf = []
                self._stack.append((tag, "icon"))
            return

        if self._is_aria_hidden(attr_map):
            if not is_void:
                self._hidden_depth = 1
                self._stack.append((tag, "hidden"))
            return

        if self._icon_depth > 0:
            if not is_void:
                self._icon_depth += 1
                self._stack.append((tag, "icon"))
            return

        if is_void:
            if tag == "br" and self._visible_chunks:
                self._visible_chunks.append("\n")
            return

        role = "text"
        if (
            tag in {"h3", "h4", "strong", "summary"}
            or "title" in test_id
            or bool(cls_tokens & _TITLE_CLASS_TOKENS)
        ):
            self._title_depth += 1
            role = "title"
        elif "subtitle" in test_id or bool(cls_tokens & _SUBTITLE_CLASS_TOKENS):
            self._subtitle_depth += 1
            role = "subtitle"
        elif (
            tag == "pre"
            or (tag == "details" and "open" in attr_map)
            or "detail" in test_id
            or "output" in test_id
            or bool(cls_tokens & _DETAIL_CLASS_TOKENS)
            or attr_map.get("aria-expanded", "").lower() == "true"
        ):
            self._detail_depth += 1
            role = "detail"

        if tag in {"div", "p", "li", "h3", "h4", "pre"} and self._visible_chunks:
            self._visible_chunks.append("\n")
        self._stack.append((tag, role))

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx][0] == tag:
                popped = self._stack[idx:]
                del self._stack[idx:]
                for _, role in reversed(popped):
                    if role == "hidden":
                        self._hidden_depth = max(0, self._hidden_depth - 1)
                    elif role == "icon":
                        self._icon_depth = max(0, self._icon_depth - 1)
                        if self._icon_depth == 0:
                            ic = _WS_RE.sub(" ", "".join(self._icon_buf)).strip()
                            if ic:
                                self.icons.append(ic)
                            self._icon_buf = []
                    elif role == "title":
                        self._title_depth = max(0, self._title_depth - 1)
                    elif role == "subtitle":
                        self._subtitle_depth = max(0, self._subtitle_depth - 1)
                    elif role == "detail":
                        self._detail_depth = max(0, self._detail_depth - 1)
                break

    def handle_data(self, data: str) -> None:
        if self._hidden_depth > 0:
            return
        if self._icon_depth > 0:
            self._icon_buf.append(data)
            return
        if self._title_depth > 0:
            self.title_parts.append(data)
        elif self._subtitle_depth > 0:
            self.subtitle_parts.append(data)
        elif self._detail_depth > 0:
            self.detail_parts.append(data)
        self._visible_chunks.append(data)

    def visible_lines(self) -> list[str]:
        raw = "".join(self._visible_chunks)
        lines: list[str] = []
        for line in raw.splitlines():
            cleaned = _WS_RE.sub(" ", line).strip()
            if cleaned:
                lines.append(cleaned)
        return lines


def parse_action_item_html(
    html: str,
    *,
    tag: str = "",
    attrs: dict[str, str] | None = None,
    index: int = 0,
    default_status: ActionStatus = "done",
    transient: bool = False,
) -> ScrapedAction | None:
    """Parse one action element's inner HTML into a normalized ScrapedAction without DOM mutation."""
    parser = _ActionItemHtmlParser()
    parser.feed(html or "")
    parser.close()

    title = _truncate_clean(" ".join(parser.title_parts), _ACTION_TITLE_MAX_CHARS)
    subtitle = _truncate_clean(" ".join(parser.subtitle_parts), _ACTION_SUBTITLE_MAX_CHARS)
    detail = _truncate_clean(" ".join(parser.detail_parts), _ACTION_DETAIL_MAX_CHARS)

    lines = parser.visible_lines()
    if not title and lines:
        title = _truncate_clean(lines[0], _ACTION_TITLE_MAX_CHARS)
        if not subtitle and len(lines) > 1:
            candidate = _truncate_clean(lines[1], _ACTION_SUBTITLE_MAX_CHARS)
            if candidate and candidate != detail:
                subtitle = candidate
    if not title:
        return None

    attr_map = attrs or {}
    icons = tuple(parser.icons)
    action_type = classify_action_type(title, subtitle=subtitle, tag=tag, attrs=attr_map, icons=icons)
    status = infer_action_status(
        title,
        subtitle=subtitle,
        attrs=attr_map,
        icons=icons,
        has_spinner=parser.has_spinner,
        default_status=default_status,
    )
    stable_id = (
        attr_map.get("data-action-id")
        or attr_map.get("data-step-id")
        or attr_map.get("data-id")
        or attr_map.get("id")
        or f"action-{index}"
    ).strip()
    return ScrapedAction(
        id=stable_id,
        type=action_type,
        title=title,
        subtitle=subtitle,
        status=status,
        detail=detail,
        transient=transient,
    )


async def _read_element_attrs(el: Any) -> dict[str, str]:
    attrs: dict[str, str] = {}
    if not hasattr(el, "get_attribute"):
        return attrs
    for key in _ACTION_ATTR_KEYS:
        val = await _get_attr_fast(el, key, timeout_ms=150)
        if val is not None:
            attrs[key] = val
    return attrs


async def _extract_action_from_locator(
    el: Any,
    *,
    tag_hint: str = "",
    index: int = 0,
    default_status: ActionStatus = "done",
    transient: bool = False,
) -> ScrapedAction | None:
    if hasattr(el, "is_visible"):
        try:
            if not await el.is_visible():
                return None
        except Exception:
            return None
    attrs = await _read_element_attrs(el)
    raw_html = ""
    if hasattr(el, "inner_html"):
        with contextlib.suppress(Exception):
            h = await el.inner_html()
            if isinstance(h, str):
                raw_html = h
    if not raw_html and hasattr(el, "inner_text"):
        with contextlib.suppress(Exception):
            t = await el.inner_text()
            if isinstance(t, str):
                raw_html = t
    if not raw_html.strip():
        return None
    return parse_action_item_html(
        raw_html,
        tag=tag_hint,
        attrs=attrs,
        index=index,
        default_status=default_status,
        transient=transient,
    )


def _selector_tag_hint(selector: str) -> str:
    token = selector.strip().split()[-1] if selector.strip() else ""
    if token.startswith(("[", ".", "#", "text=")):
        return ""
    return re.split(r"[\[.#: ]", token, maxsplit=1)[0].lower()


async def _locate_items_in_scope(page: Any, scope: Any, scope_sel: str | None, item_sel: str) -> Any | None:
    if scope is not page and hasattr(scope, "locator"):
        return scope.locator(item_sel)
    if scope_sel and not item_sel.startswith("text="):
        parts = [p.strip() for p in item_sel.split(",") if p.strip()]
        if len(parts) > 1:
            return page.locator(", ".join(f"{scope_sel} {p}" for p in parts))
        return page.locator(f"{scope_sel} {item_sel}")
    return page.locator(item_sel)


async def _scrape_item_selectors_in_scope(
    page: Any,
    scope: Any,
    scope_sel: str | None,
    item_selectors: tuple[str, ...],
    *,
    add_fn: Any,
    next_index: Any,
) -> bool:
    """Query CSS item selectors together in DOM order, falling back to per-selector iteration."""
    found = False
    css_sels = [s.strip() for s in item_selectors if s.strip() and not s.strip().startswith("text=")]
    text_sels = [s.strip() for s in item_selectors if s.strip().startswith("text=")]

    if css_sels:
        combined_css = ", ".join(css_sels)
        combined_ok = False
        with contextlib.suppress(Exception):
            items_loc = await _locate_items_in_scope(page, scope, scope_sel, combined_css)
            if items_loc is not None:
                item_cnt = await items_loc.count()
                combined_ok = True
                if item_cnt > 0:
                    found = True
                    for idx in range(item_cnt):
                        scraped = await _extract_action_from_locator(
                            items_loc.nth(idx),
                            tag_hint="",
                            index=next_index(),
                            default_status="done",
                        )
                        add_fn(scraped)
        if not combined_ok:
            for item_sel in css_sels:
                with contextlib.suppress(Exception):
                    items_loc = await _locate_items_in_scope(page, scope, scope_sel, item_sel)
                    if items_loc is None:
                        continue
                    item_cnt = await items_loc.count()
                    if item_cnt <= 0:
                        continue
                    found = True
                    tag_hint = _selector_tag_hint(item_sel)
                    for idx in range(item_cnt):
                        scraped = await _extract_action_from_locator(
                            items_loc.nth(idx),
                            tag_hint=tag_hint,
                            index=next_index(),
                            default_status="done",
                        )
                        add_fn(scraped)

    for item_sel in text_sels:
        with contextlib.suppress(Exception):
            items_loc = await _locate_items_in_scope(page, scope, scope_sel, item_sel)
            if items_loc is None:
                continue
            item_cnt = await items_loc.count()
            if item_cnt <= 0:
                continue
            found = True
            for idx in range(item_cnt):
                scraped = await _extract_action_from_locator(
                    items_loc.nth(idx),
                    tag_hint="",
                    index=next_index(),
                    default_status="done",
                )
                add_fn(scraped)
    return found


async def scrape_visible_actions(
    page: Any,
    selectors: SelectorSet,
    *,
    before_activity_count: int = 0,
) -> list[ScrapedAction]:
    """Passively scrape visible Gemini Web thinking/skill/memory/tool actions without mutating the DOM."""
    results: list[ScrapedAction] = []
    seen_explicit_ids: set[str] = set()
    seen_fingerprints: set[tuple[str, str, str]] = set()

    def _add(item: ScrapedAction | None) -> None:
        if item is None:
            return
        fp = (item.type, item.title, item.subtitle)
        if not item.id.startswith("action-"):
            if item.id in seen_explicit_ids:
                return
            seen_explicit_ids.add(item.id)
            seen_fingerprints.add(fp)
            results.append(item)
            return
        if fp in seen_fingerprints:
            return
        seen_fingerprints.add(fp)
        results.append(item)

    # 1. Identify the active model-response scope for the current turn if available.
    active_scope: Any = page
    active_scope_sel: str | None = None
    found_new_turn_scope = False
    for resp_sel in _ACTIVITY_CONTAINER_SELECTORS:
        with contextlib.suppress(Exception):
            loc = page.locator(resp_sel)
            cnt = await loc.count()
            if cnt > before_activity_count:
                active_scope = loc.nth(cnt - 1)
                active_scope_sel = resp_sel
                found_new_turn_scope = True
                break

    # In multi-turn chats (before_activity_count > 0), never fall back to whole-page
    # container/item scraping before the current turn's model-response mounts, or prior
    # turns' historical actions will be re-emitted.
    can_scrape_turn_scope = found_new_turn_scope or before_activity_count <= 0

    # 2. Try ordered action_list_container selectors within the active scope.
    container_matched = False
    if can_scrape_turn_scope:
        for cont_sel in selectors.action_list_container:
            with contextlib.suppress(Exception):
                cont_loc = await _locate_items_in_scope(page, active_scope, active_scope_sel, cont_sel)
                if cont_loc is None:
                    continue
                cont_cnt = await cont_loc.count()
                if cont_cnt <= 0:
                    continue
                container_matched = True
                for c_idx in range(cont_cnt):
                    container = cont_loc.nth(c_idx)
                    combined_sel = f"{active_scope_sel} {cont_sel}" if active_scope_sel else cont_sel
                    item_found_in_container = await _scrape_item_selectors_in_scope(
                        page,
                        container,
                        combined_sel,
                        selectors.action_item,
                        add_fn=_add,
                        next_index=lambda: len(results),
                    )
                    if not item_found_in_container:
                        for fallback_sel in ('[role="listitem"]', "li"):
                            with contextlib.suppress(Exception):
                                items_loc = await _locate_items_in_scope(page, container, combined_sel, fallback_sel)
                                if items_loc is None:
                                    continue
                                item_cnt = await items_loc.count()
                                if item_cnt <= 0:
                                    continue
                                item_found_in_container = True
                                tag_hint = _selector_tag_hint(fallback_sel)
                                for idx in range(item_cnt):
                                    scraped = await _extract_action_from_locator(
                                        items_loc.nth(idx),
                                        tag_hint=tag_hint,
                                        index=len(results),
                                        default_status="done",
                                    )
                                    _add(scraped)
                                break
                    if not item_found_in_container:
                        scraped = await _extract_action_from_locator(
                            container,
                            tag_hint=_selector_tag_hint(cont_sel),
                            index=len(results),
                            default_status="done",
                        )
                        _add(scraped)
                break

    # 3. Fallback: try ordered action_item selectors directly in the active scope.
    if can_scrape_turn_scope and not container_matched:
        await _scrape_item_selectors_in_scope(
            page,
            active_scope,
            active_scope_sel,
            selectors.action_item,
            add_fn=_add,
            next_index=lambda: len(results),
        )

    # 4. Also check top-level transient tool activity indicators (e.g. sibling of model-response).
    for tool_sel in selectors.tool_activity_indicator:
        if tool_sel.startswith("text="):
            continue
        with contextlib.suppress(Exception):
            t_loc = page.locator(tool_sel)
            t_cnt = await t_loc.count()
            if t_cnt <= 0:
                continue
            tag_hint = _selector_tag_hint(tool_sel)
            for idx in range(t_cnt):
                scraped = await _extract_action_from_locator(
                    t_loc.nth(idx),
                    tag_hint=tag_hint,
                    index=len(results),
                    default_status="running",
                    transient=True,
                )
                _add(scraped)
            break

    return results
