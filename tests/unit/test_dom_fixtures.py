"""Offline DOM fixture tests for HTML-to-Markdown, selectors, model verification, and polling."""

from __future__ import annotations

import asyncio
import re
import sys
import types
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest

import gemdelegate.backend as be_mod
from gemdelegate.backend import PlaywrightBackend
from gemdelegate.config import Config, SelectorsConfig
from gemdelegate.dom_extract import html_to_markdown, response_fingerprint
from gemdelegate.errors import GemdelegateError
from gemdelegate.locking import BrowserMetadata
from gemdelegate.selectors import build_selectors

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures"

_VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source"})
_ATTR_SEL_RE = re.compile(r'\[([A-Za-z0-9_-]+)(?:(\*?=)"([^"]*)")?\]')
_HAS_TEXT_RE = re.compile(r':has-text\("([^"]*)"\)')


@dataclass
class _DomNode:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list[_DomNode | str] = field(default_factory=list)
    parent: _DomNode | None = None
    raw_inner_html: str = ""

    def inner_text(self) -> str:
        parts: list[str] = []
        for child in self.children:
            if isinstance(child, str):
                parts.append(child)
            else:
                parts.append(child.inner_text())
        return "".join(parts)

    def to_html(self) -> str:
        parts: list[str] = []
        for child in self.children:
            if isinstance(child, str):
                parts.append(child)
            else:
                attr_s = "".join(f' {k}="{v}"' for k, v in child.attrs.items())
                if child.tag in _VOID_TAGS:
                    parts.append(f"<{child.tag}{attr_s}>")
                else:
                    parts.append(f"<{child.tag}{attr_s}>{child.to_html()}</{child.tag}>")
        return "".join(parts)


class _DomBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.root = _DomNode(tag="#document")
        self._stack: list[_DomNode] = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        node = _DomNode(
            tag=tag,
            attrs={k.lower(): (v or "") for k, v in attrs},
            parent=self._stack[-1],
        )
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

    def handle_entityref(self, name: str) -> None:
        self._stack[-1].children.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self._stack[-1].children.append(f"&#{name};")


def _parse_dom(html: str) -> _DomNode:
    builder = _DomBuilder()
    builder.feed(html)
    builder.close()
    return builder.root


def _iter_elements(node: _DomNode) -> list[_DomNode]:
    out: list[_DomNode] = []
    for child in node.children:
        if isinstance(child, _DomNode):
            out.append(child)
            out.extend(_iter_elements(child))
    return out


def _matches_simple(node: _DomNode, part: str) -> bool:
    has_text_m = _HAS_TEXT_RE.search(part)
    if has_text_m:
        if has_text_m.group(1) not in node.inner_text():
            return False
        part = _HAS_TEXT_RE.sub("", part)

    attrs_checks = list(_ATTR_SEL_RE.finditer(part))
    base = _ATTR_SEL_RE.sub("", part)

    classes: list[str] = []
    if "." in base:
        tag_part, *classes = base.split(".")
    else:
        tag_part = base

    if tag_part and node.tag != tag_part.lower():
        return False

    node_classes = set(node.attrs.get("class", "").split())
    for cls in classes:
        if cls and cls not in node_classes:
            return False

    for m in attrs_checks:
        key, op, expected = m.group(1).lower(), m.group(2), m.group(3)
        if key not in node.attrs:
            return False
        val = node.attrs[key]
        if op == "=" and val != expected:
            return False
        if op == "*=" and expected not in val:
            return False
    return True


def _query_selector_all(root: _DomNode, selector: str) -> list[_DomNode]:
    selector = selector.strip()
    if selector.startswith("text="):
        needle = selector[5:]
        return [n for n in _iter_elements(root) if needle in n.inner_text()]

    if "," in selector:
        branches = [b.strip() for b in selector.split(",") if b.strip()]
        matched_set: set[int] = set()
        for branch in branches:
            for node in _query_selector_all(root, branch):
                matched_set.add(id(node))
        return [n for n in _iter_elements(root) if id(n) in matched_set]

    parts = selector.split()
    current = [root]
    for part in parts:
        matched: list[_DomNode] = []
        for parent in current:
            for desc in _iter_elements(parent):
                if _matches_simple(desc, part) and desc not in matched:
                    matched.append(desc)
        current = matched
    return current


class _FixtureLocator:
    def __init__(self, nodes: list[_DomNode]) -> None:
        self._nodes = nodes

    @property
    def first(self) -> _FixtureLocator:
        return _FixtureLocator(self._nodes[:1])

    def nth(self, idx: int) -> _FixtureLocator:
        return _FixtureLocator([self._nodes[idx]] if 0 <= idx < len(self._nodes) else [])

    async def count(self) -> int:
        return len(self._nodes)

    async def is_visible(self) -> bool:
        return bool(self._nodes)

    async def wait_for(self, *, state: str = "visible", timeout: int = 1000) -> None:
        if not self._nodes:
            raise TimeoutError("not visible")

    async def get_attribute(self, name: str) -> str | None:
        if not self._nodes:
            return None
        return self._nodes[0].attrs.get(name.lower())

    async def inner_text(self) -> str:
        return self._nodes[0].inner_text() if self._nodes else ""

    async def inner_html(self) -> str:
        return self._nodes[0].to_html() if self._nodes else ""


class FixturePage:
    """Lightweight offline Playwright Page adapter backed by parsed HTML fixtures."""

    def __init__(self, html: str, url: str = "https://gemini.google.com/app") -> None:
        self.url = url
        self.root = _parse_dom(html)

    def locator(self, sel: str) -> _FixtureLocator:
        return _FixtureLocator(_query_selector_all(self.root, sel))


def _load_fixture(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


def test_config_and_selectors_m4_defaults():
    cfg = Config()
    assert cfg.limits.settle_ms == 2500

    sel = build_selectors(
        SelectorsConfig(
            tool_activity_indicator=["div.custom-tool"],
            approval_card=["div.custom-card"],
        )
    )
    assert sel.tool_activity_indicator[0] == "div.custom-tool"
    assert '[data-test-id="tool-call-loading"]' in sel.tool_activity_indicator
    assert sel.approval_card[0] == "div.custom-card"
    assert '[data-test-id="mcp-approval-card"]' in sel.approval_card


def test_html_to_markdown_on_logged_in_fixture():
    page = FixturePage(_load_fixture("gemini_logged_in.html"))
    resp_html = asyncio.run(page.locator("model-response message-content").first.inner_html())
    md = html_to_markdown(resp_html)

    assert "## Summary" in md
    assert "**updated**" in md
    assert "*stdlib*" in md
    assert "`html.parser`" in md
    assert "[API docs](https://example.com/docs)" in md
    assert '```python\ndef greet(name: str) -> str:\n    return f"Hello, {name}!"\n```' in md
    assert "- Preserves fenced blocks" in md
    assert "- Strips copy buttons" in md
    assert "1. Parse HTML" in md
    assert "2. Emit Markdown" in md
    assert "> Note: synthetic fixture data only." in md
    # UI chrome stripped
    assert "Copy code" not in md
    assert "content_copy" not in md
    assert "\n\n\n" not in md


def test_html_to_markdown_edge_cases_and_fingerprint():
    assert html_to_markdown("") == ""
    assert html_to_markdown("   ") == ""
    raw = (
        "<p>Line 1<br>Line 2 with <code>a`b</code></p>"
        "<script>alert(1)</script><style>body{}</style>"
        "<pre><code>plain block</code></pre>"
    )
    md = html_to_markdown(raw)
    assert "Line 1\nLine 2 with `` a`b ``" in md
    assert "alert" not in md
    assert "body{}" not in md
    assert "```\nplain block\n```" in md

    assert response_fingerprint("hello   world\n") == response_fingerprint("  hello world ")
    assert response_fingerprint("turn 1") != response_fingerprint("turn 2")


def test_html_to_markdown_dynamic_code_fence_for_nested_backticks():
    nested_md = (
        '<pre><code class="language-markdown"># Doc\n\n\n'
        "```python\nprint('hi')\n```\n"
        "</code></pre>"
    )
    md = html_to_markdown(nested_md)
    assert md.startswith("````markdown\n# Doc\n\n\n```python\nprint('hi')\n```\n````")

    four_ticks = "<pre><code>````\ninner\n````</code></pre>"
    md4 = html_to_markdown(four_ticks)
    assert md4 == "`````\n````\ninner\n````\n`````"


def test_fixture_page_state_and_account_extraction(capsys):
    be = PlaywrightBackend()

    # 1. Logged-in fixture passes cleanly and extracts fake email
    logged_in = FixturePage(_load_fixture("gemini_logged_in.html"))
    asyncio.run(be._check_page_state(logged_in))
    assert asyncio.run(be._extract_account_emails(logged_in)) == ["side@example.com"]

    # 2. Login redirect fixture raises LOGIN_REQUIRED
    login_page = FixturePage(_load_fixture("gemini_login_redirect.html"))
    with pytest.raises(GemdelegateError) as exc_login:
        asyncio.run(be._check_page_state(login_page))
    assert exc_login.value.code == "LOGIN_REQUIRED"

    # 3. Verification fixture raises VERIFICATION_REQUIRED
    verify_page = FixturePage(_load_fixture("gemini_verification.html"))
    with pytest.raises(GemdelegateError) as exc_verify:
        asyncio.run(be._check_page_state(verify_page))
    assert exc_verify.value.code == "VERIFICATION_REQUIRED"

    # 4. Non-English fixture warns on stderr and still extracts email
    de_page = FixturePage(_load_fixture("gemini_non_english.html"))
    asyncio.run(be._check_page_state(de_page))
    captured = capsys.readouterr()
    assert "non-English" in captured.err
    assert "'de'" in captured.err
    assert asyncio.run(be._extract_account_emails(de_page)) == ["side@example.com"]

    # 5. Thinking + tool fixture triggers stop_button and tool_activity_indicator
    tool_page = FixturePage(_load_fixture("gemini_thinking_and_tool.html"))
    assert asyncio.run(be._any_visible_now(tool_page, be.selectors.stop_button)) is True
    assert asyncio.run(be._any_visible_now(tool_page, be.selectors.tool_activity_indicator)) is True
    assert asyncio.run(be._extract_account_emails(tool_page)) == ["side@example.com"]


def test_select_model_verifies_picker_label_after_click():
    be = PlaywrightBackend()

    class _FakeBtn:
        def __init__(self, state: dict[str, Any]) -> None:
            self._state = state

        async def click(self) -> None:
            return None

        async def inner_text(self) -> str:
            reads = self._state.get("reads", 0)
            self._state["reads"] = reads + 1
            delayed = self._state.get("delayed_label")
            delay_reads = self._state.get("delay_reads", 0)
            if delayed is not None and reads >= delay_reads:
                self._state["picker_label"] = delayed
            return str(self._state["picker_label"])

    class _FakeOption:
        def __init__(self, text: str, state: dict[str, Any], apply_label: str) -> None:
            self._text = text
            self._state = state
            self._apply_label = apply_label

        async def inner_text(self) -> str:
            return self._text

        async def click(self) -> None:
            if "delayed_label" not in self._state:
                self._state["picker_label"] = self._apply_label

    class _FakeOptionList:
        def __init__(self, items: list[_FakeOption]) -> None:
            self._items = items

        async def count(self) -> int:
            return len(self._items)

        def nth(self, idx: int) -> _FakeOption:
            return self._items[idx]

    class _FakePage:
        def __init__(self, state: dict[str, Any], apply_label: str) -> None:
            self.state = state
            self.btn = _FakeBtn(state)
            self.opts = [_FakeOption("Gemini 2.5 Pro", state, apply_label)]

        def locator(self, sel: str) -> _FakeOptionList:
            if sel == be.selectors.model_option[0]:
                return _FakeOptionList(self.opts)
            return _FakeOptionList([])

    async def _first_vis(page: Any, selectors: tuple[str, ...], timeout_ms: int = 3000) -> Any:
        if selectors == be.selectors.model_picker_button:
            return page.btn
        return page.opts[0]

    be._first_visible = _first_vis  # type: ignore[method-assign]

    # Case 1: picker label reflects selected model immediately -> succeeds
    ok_page = _FakePage({"picker_label": "Gemini Flash"}, apply_label="Gemini 2.5 Pro")
    asyncio.run(be._select_model(ok_page, "2.5 Pro", verify_timeout_s=0.1, verify_poll_s=0.005))

    # Case 2: picker label updates after a few poll ticks (post-click race) -> succeeds
    delayed_state: dict[str, Any] = {
        "picker_label": "Gemini Flash",
        "delayed_label": "Gemini 2.5 Pro",
        "delay_reads": 3,
    }
    delayed_page = _FakePage(delayed_state, apply_label="Gemini 2.5 Pro")
    asyncio.run(be._select_model(delayed_page, "2.5 Pro", verify_timeout_s=0.5, verify_poll_s=0.005))
    assert delayed_state["reads"] == 4

    # Case 3: picker label stays on old model -> raises GATE_MISMATCH
    bad_page = _FakePage({"picker_label": "Gemini Flash"}, apply_label="Gemini Flash")
    with pytest.raises(GemdelegateError) as exc_info:
        asyncio.run(be._select_model(bad_page, "2.5 Pro", verify_timeout_s=0.03, verify_poll_s=0.005))
    assert exc_info.value.code == "GATE_MISMATCH"
    assert "verification failed" in exc_info.value.message


def test_ask_waits_for_tool_activity_markdown_and_chat_url_continuation(monkeypatch, tmp_path):
    """Verify tool_activity_indicator delays settle, inner_html->Markdown works,
    stale prior responses are ignored, and multi-concurrency disables tab reuse."""
    page_closes: list[bool] = []
    reuse_tab_args: list[bool] = []

    class _HtmlRespLoc:
        def __init__(self, htmls: list[str]) -> None:
            self._htmls = htmls

        async def count(self) -> int:
            return len(self._htmls)

        def nth(self, idx: int) -> _HtmlRespLoc:
            return _HtmlRespLoc([self._htmls[idx]])

        async def inner_html(self) -> str:
            return self._htmls[0]

        async def inner_text(self) -> str:
            return self._htmls[0]

    class _Composer:
        def __init__(self, page: _FakePage) -> None:
            self._page = page

        async def click(self) -> None:
            return None

        async def fill(self, text: str) -> None:
            # Delay appending the new response until tick 2 to verify stale turn 1 is ignored
            self._page.prompt_sent = True

        async def press(self, key: str) -> None:
            return None

    class _FakePage:
        def __init__(self) -> None:
            self.url = "https://gemini.google.com/app/chat-existing"
            self.responses = ["<p>Stale previous turn</p>"]
            self.prompt_sent = False
            self.polls = 0
            self.tool_active = True

        async def goto(self, *a: object, **kw: object) -> None:
            return None

        def locator(self, sel: str) -> _HtmlRespLoc:
            if sel == be.selectors.response_container[0]:
                if self.prompt_sent:
                    self.polls += 1
                    if self.polls == 2 and len(self.responses) == 1:
                        self.responses.append(
                            "<p>Done with <code>tool</code>.</p>"
                            '<button>Copy code</button><pre><code class="language-python">x = 1\n</code></pre>'
                        )
                    if self.polls >= 4:
                        self.tool_active = False
                return _HtmlRespLoc(self.responses)
            return _HtmlRespLoc([])

        async def close(self) -> None:
            page_closes.append(True)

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
        reuse_tab_args.append(reuse_tab)
        return fake_page, not reuse_tab

    async def _fake_noop(*a: object, **kw: object) -> str:
        return "side@example.com"

    async def _fake_first_visible(page: Any, selectors: tuple[str, ...], timeout_ms: int = 3000) -> Any:
        if selectors == be.selectors.composer:
            return _Composer(fake_page)
        return None

    async def _fake_any_visible(page: Any, selectors: tuple[str, ...]) -> bool:
        if selectors == be.selectors.tool_activity_indicator:
            return fake_page.tool_active
        return False

    monkeypatch.setattr(be, "_acquire_page", _fake_acquire)
    monkeypatch.setattr(be, "_check_page_state", _fake_noop)
    monkeypatch.setattr(be, "_verify_page_identity", _fake_noop)
    monkeypatch.setattr(be, "_first_visible", _fake_first_visible)
    monkeypatch.setattr(be, "_any_visible_now", _fake_any_visible)

    res = asyncio.run(
        be.ask(
            prompt="follow up",
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:1",
            timezone="UTC",
            model=None,
            chat_url="https://gemini.google.com/app/chat-existing",
            timeout_s=5.0,
            poll_interval_ms=5,
            settle_ms=0,
            headed=True,
            max_concurrency=2,
            keep_alive=True,
        )
    )

    # Tool indicator prevented settling until poll >= 4
    assert fake_page.polls >= 4
    # Stale turn was ignored and new turn HTML was converted to Markdown
    assert "Stale previous turn" not in res.response
    assert "Done with `tool`." in res.response
    assert "```python\nx = 1\n```" in res.response
    assert "Copy code" not in res.response
    # max_concurrency=2 with keep_alive=True disabled tab reuse and closed page in finally
    assert reuse_tab_args == [False]
    assert page_closes == [True]


class _FakeTextareaComposer:
    async def inner_text(self) -> str:
        return ""

    async def input_value(self) -> str:
        return "  textarea draft  "


class _FakeSimpleComposer:
    def __init__(self, text: str = "") -> None:
        self.text = text

    async def inner_text(self) -> str:
        return self.text

    async def fill(self, value: str) -> None:
        self.text = value


def test_read_composer_text_textarea_and_minimal_locator() -> None:
    from gemdelegate.dom_extract import read_composer_text

    assert asyncio.run(read_composer_text(_FakeTextareaComposer())) == "textarea draft"
    assert asyncio.run(read_composer_text(object())) == ""


def test_prepare_composer_prompt_empty_reused_replaced() -> None:
    from gemdelegate.dom_extract import prepare_composer_prompt

    inserted: list[str] = []

    async def _click(_loc) -> None:
        return None

    async def _input(_page, comp, txt: str) -> None:
        comp.text = txt
        inserted.append(txt)

    assert (
        asyncio.run(
            prepare_composer_prompt(
                object(), _FakeSimpleComposer(""), "hello", click_and_pace=_click, input_prompt=_input
            )
        )
        == "inserted"
    )
    assert (
        asyncio.run(
            prepare_composer_prompt(
                object(), _FakeSimpleComposer("  hello  "), "hello", click_and_pace=_click, input_prompt=_input
            )
        )
        == "reused"
    )
    c3 = _FakeSimpleComposer("stale draft")
    assert (
        asyncio.run(
            prepare_composer_prompt(object(), c3, "new prompt", click_and_pace=_click, input_prompt=_input)
        )
        == "replaced"
    )
    assert c3.text == "new prompt"


def test_ensure_ui_mode_chat_absent_toggle_and_missing_chat_fail_closed() -> None:
    from gemdelegate.dom_extract import ensure_ui_mode

    async def _none_visible(_page, _sels: tuple[str, ...], timeout_ms: int = 1000):
        return None

    assert (
        asyncio.run(
            ensure_ui_mode(
                object(),
                "chat",
                task_selectors=("t",),
                chat_selectors=("c",),
                first_visible=_none_visible,
                required=True,
            )
        )
        is True
    )

    async def _only_task_visible(_page, sels: tuple[str, ...], timeout_ms: int = 1000):
        return object() if sels == ("t",) else None

    with pytest.raises(GemdelegateError) as exc_info:
        asyncio.run(
            ensure_ui_mode(
                object(),
                "chat",
                task_selectors=("t",),
                chat_selectors=("c",),
                first_visible=_only_task_visible,
                required=True,
            )
        )
    assert exc_info.value.code == "GATE_MISMATCH"


def test_click_locator_resilient_fallbacks_and_guards() -> None:
    from gemdelegate.dom_extract import click_locator_resilient

    class _OccludedButton:
        def __init__(self, *, visible: bool = True, enabled: bool = True, fail_force: bool = False) -> None:
            self.visible = visible
            self.enabled = enabled
            self.fail_force = fail_force
            self.calls: list[str] = []

        async def is_visible(self) -> bool:
            return self.visible

        async def is_enabled(self) -> bool:
            return self.enabled

        async def click(self, *, timeout: int = 5000, force: bool = False) -> None:
            self.calls.append(f"click(force={force},timeout={timeout})")
            if not force:
                raise TimeoutError(
                    "Locator.click: Timeout 5000ms exceeded. waiting for element to be visible, enabled and stable"
                )
            if self.fail_force:
                raise TimeoutError("force click failed")

        async def evaluate(self, script: str) -> None:
            self.calls.append(f"eval({script})")

    # 1. Occluded/Wayland rAF stall -> falls back to force=True click
    b1 = _OccludedButton()
    asyncio.run(click_locator_resilient(b1, timeout_ms=5000, force_timeout_ms=3000, allow_js_fallback=True))
    assert b1.calls == ["click(force=False,timeout=5000)", "click(force=True,timeout=3000)"]

    # 2. Both normal and force click fail -> falls back to JS el.click() when allowed
    b2 = _OccludedButton(fail_force=True)
    asyncio.run(click_locator_resilient(b2, timeout_ms=5000, force_timeout_ms=3000, allow_js_fallback=True))
    assert b2.calls == [
        "click(force=False,timeout=5000)",
        "click(force=True,timeout=3000)",
        "eval(el => el.click())",
    ]

    # 3. Hidden or disabled element -> never force-clicks; re-raises original error
    b_hidden = _OccludedButton(visible=False)
    with pytest.raises(TimeoutError):
        asyncio.run(click_locator_resilient(b_hidden, allow_js_fallback=True))
    assert b_hidden.calls == ["click(force=False,timeout=5000)"]

    b_disabled = _OccludedButton(enabled=False)
    with pytest.raises(TimeoutError):
        asyncio.run(click_locator_resilient(b_disabled, allow_js_fallback=True))
    assert b_disabled.calls == ["click(force=False,timeout=5000)"]

    # 4. Pointer-event interception by modal/overlay -> never force-clicks or JS-clicks
    class _InterceptedButton(_OccludedButton):
        async def click(self, *, timeout: int = 5000, force: bool = False) -> None:
            self.calls.append(f"click(force={force},timeout={timeout})")
            raise TimeoutError(
                "Locator.click: Timeout 5000ms exceeded. <div class='cdk-overlay-backdrop'> intercepts pointer events"
            )

    b_intercepted = _InterceptedButton()
    with pytest.raises(TimeoutError, match="intercepts pointer events"):
        asyncio.run(click_locator_resilient(b_intercepted, allow_js_fallback=True))
    assert b_intercepted.calls == ["click(force=False,timeout=5000)"]

    # 5. allow_js_fallback=False skips evaluate() and chains force error from first error
    b_no_js = _OccludedButton(fail_force=True)
    with pytest.raises(TimeoutError, match="force click failed") as exc_no_js:
        asyncio.run(click_locator_resilient(b_no_js, timeout_ms=5000, force_timeout_ms=3000, allow_js_fallback=False))
    assert b_no_js.calls == ["click(force=False,timeout=5000)", "click(force=True,timeout=3000)"]
    assert exc_no_js.value.__cause__ is not None
    assert exc_no_js.value.__cause__ is not exc_no_js.value

    # 6. Explicit timeout forwarding to is_enabled() and evaluate()
    class _TimeoutAwareButton:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def is_visible(self) -> bool:
            return True

        async def is_enabled(self, *, timeout: int | None = None) -> bool:
            self.calls.append(f"is_enabled(timeout={timeout})")
            return True

        async def click(self, *, timeout: int = 5000, force: bool = False) -> None:
            self.calls.append(f"click(force={force},timeout={timeout})")
            raise TimeoutError("click stalled")

        async def evaluate(self, script: str, *, timeout: int | None = None) -> None:
            self.calls.append(f"eval({script},timeout={timeout})")

    b_ta = _TimeoutAwareButton()
    asyncio.run(click_locator_resilient(b_ta, timeout_ms=4000, force_timeout_ms=1500, allow_js_fallback=True))
    assert b_ta.calls == [
        "click(force=False,timeout=4000)",
        "is_enabled(timeout=500)",
        "click(force=True,timeout=1500)",
        "eval(el => el.click(),timeout=1500)",
    ]

    # 7. Minimal stub without force/timeout kwargs does not self-chain exception
    class _MinimalFailingButton:
        async def click(self) -> None:
            raise RuntimeError("minimal click failed")

    with pytest.raises(RuntimeError, match="minimal click failed") as exc_min:
        asyncio.run(click_locator_resilient(_MinimalFailingButton(), allow_js_fallback=False))
    assert exc_min.value.__cause__ is None


def test_ensure_ui_mode_recovers_from_raf_stall_and_dom_replacement() -> None:
    from gemdelegate.dom_extract import ensure_ui_mode

    # 1. Occluded/Wayland stability timeout on Task mode toggle recovers via force=True
    class _StalledToggle:
        def __init__(self) -> None:
            self.active = False
            self.calls: list[str] = []

        async def is_visible(self) -> bool:
            return True

        async def is_enabled(self) -> bool:
            return True

        async def get_attribute(self, name: str, timeout: int = 250) -> str | None:
            return "true" if (name == "aria-pressed" and self.active) else "false"

        async def click(self, *, timeout: int = 5000, force: bool = False) -> None:
            self.calls.append(f"force={force}")
            if not force:
                raise TimeoutError("waiting for element to be visible, enabled and stable")
            self.active = True

    stalled = _StalledToggle()

    async def _fv_stalled(_page, _sels: tuple[str, ...], timeout_ms: int = 1000):
        return stalled

    assert (
        asyncio.run(
            ensure_ui_mode(
                object(),
                "task",
                task_selectors=("t",),
                chat_selectors=("c",),
                first_visible=_fv_stalled,
                required=True,
            )
        )
        is True
    )
    assert stalled.calls == ["force=False", "force=True"]

    # 2. Stale/detached node during Angular hydration -> re-locates fresh toggle and clicks it
    class _DetachedToggle:
        async def is_visible(self) -> bool:
            return False

        async def get_attribute(self, name: str, timeout: int = 250) -> str | None:
            return "false" if name == "aria-pressed" else None

        async def click(self, *, timeout: int = 5000, force: bool = False) -> None:
            raise RuntimeError("Element is not attached to the DOM")

    class _FreshToggle:
        def __init__(self) -> None:
            self.active = False
            self.clicks = 0

        async def get_attribute(self, name: str, timeout: int = 250) -> str | None:
            return "true" if (name == "aria-pressed" and self.active) else "false"

        async def click(self, *, timeout: int = 5000, force: bool = False) -> None:
            self.clicks += 1
            self.active = True

    fresh = _FreshToggle()
    lookups = {"n": 0}

    async def _fv_hydrated(_page, _sels: tuple[str, ...], timeout_ms: int = 1000):
        lookups["n"] += 1
        return _DetachedToggle() if lookups["n"] == 1 else fresh

    assert (
        asyncio.run(
            ensure_ui_mode(
                object(),
                "task",
                task_selectors=("t",),
                chat_selectors=("c",),
                first_visible=_fv_hydrated,
                required=True,
            )
        )
        is True
    )
    assert fresh.clicks == 1

    # 3. Retry exhaustion: refreshed toggle missing -> GATE_MISMATCH (required=True) or False (required=False)
    missing_lookups = {"n": 0}

    async def _fv_missing_after_detach(_page, _sels: tuple[str, ...], timeout_ms: int = 1000):
        missing_lookups["n"] += 1
        return _DetachedToggle() if missing_lookups["n"] == 1 else None

    with pytest.raises(GemdelegateError) as exc_missing:
        asyncio.run(
            ensure_ui_mode(
                object(),
                "task",
                task_selectors=("t",),
                chat_selectors=("c",),
                first_visible=_fv_missing_after_detach,
                required=True,
            )
        )
    assert exc_missing.value.code == "GATE_MISMATCH"

    missing_lookups["n"] = 0
    assert (
        asyncio.run(
            ensure_ui_mode(
                object(),
                "task",
                task_selectors=("t",),
                chat_selectors=("c",),
                first_visible=_fv_missing_after_detach,
                required=False,
            )
        )
        is False
    )

    # 4. Retry exhaustion: refreshed toggle also fails to click -> GATE_MISMATCH / False
    async def _fv_always_detached(_page, _sels: tuple[str, ...], timeout_ms: int = 1000):
        return _DetachedToggle()

    with pytest.raises(GemdelegateError) as exc_retry_fail:
        asyncio.run(
            ensure_ui_mode(
                object(),
                "task",
                task_selectors=("t",),
                chat_selectors=("c",),
                first_visible=_fv_always_detached,
                required=True,
            )
        )
    assert exc_retry_fail.value.code == "GATE_MISMATCH"
    assert (
        asyncio.run(
            ensure_ui_mode(
                object(),
                "task",
                task_selectors=("t",),
                chat_selectors=("c",),
                first_visible=_fv_always_detached,
                required=False,
            )
        )
        is False
    )

    # 5. Refreshed toggle is already active -> returns True without clicking again
    class _AlreadyActiveToggle:
        clicks = 0

        async def get_attribute(self, name: str, timeout: int = 250) -> str | None:
            return "true" if name == "aria-pressed" else None

        async def click(self, *, timeout: int = 5000, force: bool = False) -> None:
            self.clicks += 1

    active_refreshed = _AlreadyActiveToggle()
    active_lookups = {"n": 0}

    async def _fv_becomes_active(_page, _sels: tuple[str, ...], timeout_ms: int = 1000):
        active_lookups["n"] += 1
        return _DetachedToggle() if active_lookups["n"] == 1 else active_refreshed

    assert (
        asyncio.run(
            ensure_ui_mode(
                object(),
                "task",
                task_selectors=("t",),
                chat_selectors=("c",),
                first_visible=_fv_becomes_active,
                required=True,
            )
        )
        is True
    )
    assert active_refreshed.clicks == 0

    # 6. Occluded/Wayland force=True click returns without raising but does not activate ->
    #    recovers via DOM JS el.click() fallback when still actionable.
    class _NoOpForceToggle:
        def __init__(self, *, actionable: bool = True) -> None:
            self.active = False
            self.actionable = actionable
            self.calls: list[str] = []

        async def is_visible(self) -> bool:
            return self.actionable

        async def is_enabled(self, *, timeout: int | None = None) -> bool:
            return self.actionable

        async def get_attribute(self, name: str, timeout: int = 250) -> str | None:
            return "true" if (name == "aria-pressed" and self.active) else "false"

        async def click(self, *, timeout: int = 5000, force: bool = False) -> None:
            self.calls.append(f"force={force}")
            if not force:
                raise TimeoutError("waiting for element to be visible, enabled and stable")
            # Simulate Wayland compositor dropping CDP pointer event silently

        async def evaluate(self, script: str, *, timeout: int | None = None) -> None:
            self.calls.append(f"eval({script})")
            self.active = True

    noop_force = _NoOpForceToggle()

    async def _fv_noop_force(_page, _sels: tuple[str, ...], timeout_ms: int = 1000):
        return noop_force

    assert (
        asyncio.run(
            ensure_ui_mode(
                object(),
                "task",
                task_selectors=("t",),
                chat_selectors=("c",),
                first_visible=_fv_noop_force,
                required=True,
                verify_timeout_s=0.02,
                verify_poll_s=0.005,
            )
        )
        is True
    )
    assert noop_force.calls == ["force=False", "force=True", "eval(el => el.click())"]

    # 7. If toggle becomes disabled/hidden before JS fallback, do not JS-click -> GATE_MISMATCH
    class _BecomesDisabledToggle(_NoOpForceToggle):
        async def click(self, *, timeout: int = 5000, force: bool = False) -> None:
            self.calls.append(f"force={force}")
            self.actionable = False

    disabled_after = _BecomesDisabledToggle()

    async def _fv_disabled_after(_page, _sels: tuple[str, ...], timeout_ms: int = 1000):
        return disabled_after

    with pytest.raises(GemdelegateError) as exc_disabled:
        asyncio.run(
            ensure_ui_mode(
                object(),
                "task",
                task_selectors=("t",),
                chat_selectors=("c",),
                first_visible=_fv_disabled_after,
                required=True,
                verify_timeout_s=0.02,
                verify_poll_s=0.005,
            )
        )
    assert exc_disabled.value.code == "GATE_MISMATCH"
    assert disabled_after.calls == ["force=False"]


@pytest.mark.parametrize(
    ("page_load_timeout_s", "expected_ms"),
    [(0.5, 1000), (5.0, 5000), (20.0, 20000), (120.0, 120000)],
)
def test_playwright_backend_composer_timeout_uses_page_load_budget(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    page_load_timeout_s: float,
    expected_ms: int,
) -> None:
    import sys
    import types

    import gemdelegate.backend as be_mod
    from gemdelegate.backend import PlaywrightBackend
    from gemdelegate.browser_cdp import BrowserMetadata
    from gemdelegate.errors import GemdelegateError

    class _FakePage:
        url = "https://gemini.google.com/app"

        async def goto(self, *a: object, **kw: object) -> None:
            return None

        async def close(self) -> None:
            return None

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

    be = PlaywrightBackend(warmup_reloads=0)
    fake_page = _FakePage()
    recorded_timeouts: list[int] = []

    async def _fake_acquire(browser: Any, tz: str, *, webrtc_js_patch: bool = False, reuse_tab: bool = True) -> Any:
        return fake_page, not reuse_tab

    async def _fake_noop(*a: object, **kw: object) -> str:
        return "side@example.com"

    async def _fake_first_visible(page: Any, selectors: tuple[str, ...], timeout_ms: int = 3000) -> Any:
        if selectors == be.selectors.composer:
            recorded_timeouts.append(timeout_ms)
        return None

    monkeypatch.setattr(be, "_acquire_page", _fake_acquire)
    monkeypatch.setattr(be, "_check_page_state", _fake_noop)
    monkeypatch.setattr(be, "_verify_page_identity", _fake_noop)
    monkeypatch.setattr(be, "_handle_known_or_unknown_dialogs", _fake_noop)
    monkeypatch.setattr(be, "_first_visible", _fake_first_visible)

    with pytest.raises(GemdelegateError) as exc_info:
        asyncio.run(
            be.ask(
                prompt="hello",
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
                keep_alive=True,
                page_load_timeout_s=page_load_timeout_s,
            )
        )
    assert exc_info.value.code == "UI_SELECTOR_FAILED"
    assert len(recorded_timeouts) == 1
    assert expected_ms - 1000 <= recorded_timeouts[0] <= expected_ms
