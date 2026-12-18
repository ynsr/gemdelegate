"""dom_extract.py: stdlib HTML-to-Markdown conversion and response DOM helpers."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import re
from html.parser import HTMLParser
from typing import Any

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
