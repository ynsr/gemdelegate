from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from gemdelegate.backend import (
    WEBRTC_DISABLE_INIT_SCRIPT,
    FakeBackend,
    build_chromium_args,
    patch_webrtc_preferences,
)
from gemdelegate.config import SelectorsConfig
from gemdelegate.errors import GemdelegateError
from gemdelegate.selectors import build_selectors


def test_chromium_args_include_proxy_and_webrtc_disable():
    args = build_chromium_args("socks5://localhost:20170", ["--lang=en-US"], remote_debugging_port=0)
    assert "--proxy-server=socks5://localhost:20170" in args
    assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" in args
    assert "--enforce-webrtc-ip-permission-check" in args
    assert "--disable-background-timer-throttling" in args
    assert "--disable-backgrounding-occluded-windows" in args
    assert "--disable-renderer-backgrounding" in args
    assert "--remote-debugging-port=0" in args
    assert "--remote-debugging-address=127.0.0.1" in args
    assert "--lang=en-US" in args
    assert "RTCPeerConnection" in WEBRTC_DISABLE_INIT_SCRIPT

    login_args = build_chromium_args("socks5://localhost:20170", remote_debugging_port=None)
    assert "--disable-backgrounding-occluded-windows" not in login_args


def test_patch_webrtc_preferences_preserves_existing_keys(tmp_path):
    prefs_path = tmp_path / "Default" / "Preferences"
    prefs_path.parent.mkdir(parents=True)
    prefs_path.write_text(json.dumps({"browser": {"show_home_button": True}}), encoding="utf-8")

    out = patch_webrtc_preferences(tmp_path)
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["browser"]["show_home_button"] is True
    assert data["webrtc"]["ip_handling_policy"] == "disable_non_proxied_udp"
    assert data["webrtc"]["multiple_routes_enabled"] is False
    assert data["webrtc"]["nonproxied_udp_enabled"] is False


def test_selectors_prepend_user_overrides():
    sel = build_selectors(SelectorsConfig(composer=["div.custom-composer"]))
    assert sel.composer[0] == "div.custom-composer"
    assert len(sel.composer) > 1


def test_fake_backend_streaming_and_error():
    fb = FakeBackend(chunks=["Hello ", "world!"])
    seen: list[str] = []
    res = asyncio.run(
        fb.ask(
            prompt="hi",
            profile_dir=None,  # type: ignore[arg-type]
            proxy_url="socks5://localhost:20170",
            timezone="America/New_York",
            model=None,
            chat_url=None,
            timeout_s=10,
            poll_interval_ms=10,
            settle_ms=10,
            headed=False,
            max_concurrency=3,
            on_delta=lambda d: seen.append(d),
        )
    )
    assert seen == ["Hello ", "world!"]
    assert res.response == "Hello world!"
    assert res.model is None

    fb_err = FakeBackend(chunks=["part1"], fail_after_chunks=GemdelegateError("RESPONSE_TIMEOUT", "timed out", "retry"))
    with pytest.raises(GemdelegateError) as exc_info:
        asyncio.run(
            fb_err.ask(
                prompt="hi",
                profile_dir=None,  # type: ignore[arg-type]
                proxy_url="socks5://localhost:20170",
                timezone="America/New_York",
                model="Gemini 4 Neon",
                chat_url=None,
                timeout_s=10,
                poll_interval_ms=10,
                settle_ms=10,
                headed=False,
                max_concurrency=3,
                on_delta=lambda _: None,
            )
        )
    assert exc_info.value.code == "RESPONSE_TIMEOUT"


def test_verification_selectors_use_unquoted_substring_match():
    sel = build_selectors()
    assert "text=Verify it's you" in sel.verification_indicator
    assert "text=unusual traffic" in sel.verification_indicator
    assert sel.task_mode_button[0] == 'chat-spark-toggle button:has-text("Task")'
    assert sel.task_mode_button[1] == 'chat-spark-toggle gem-segmented-button[data-value="40"] button'


def test_first_visible_uses_wait_for_and_falls_back():
    from gemdelegate.backend import PlaywrightBackend

    calls: list[tuple[str, str, int]] = []

    class _FakeLoc:
        def __init__(self, sel: str, ok: bool) -> None:
            self._sel = sel
            self._ok = ok

        @property
        def first(self) -> _FakeLoc:
            return self

        async def wait_for(self, *, state: str, timeout: int) -> None:
            calls.append((self._sel, state, timeout))
            if not self._ok:
                raise TimeoutError("not visible")

    class _FakePage:
        def locator(self, sel: str) -> _FakeLoc:
            return _FakeLoc(sel, ok=(sel == "sel-b"))

    be = PlaywrightBackend()
    be.pace_after_click_s = 0.0
    found = asyncio.run(be._first_visible(_FakePage(), ("sel-a", "sel-b"), timeout_ms=400))
    assert found is not None
    assert [c[0] for c in calls] == ["sel-a", "sel-b"]
    assert all(c[1] == "visible" for c in calls)


def test_first_visible_retries_early_selector_when_it_appears_late():
    from gemdelegate.backend import PlaywrightBackend

    attempts: dict[str, int] = {}

    class _FakeLoc:
        def __init__(self, sel: str) -> None:
            self._sel = sel

        @property
        def first(self) -> _FakeLoc:
            return self

        async def wait_for(self, *, state: str, timeout: int) -> None:
            attempts[self._sel] = attempts.get(self._sel, 0) + 1
            if self._sel == "sel-a" and attempts["sel-a"] >= 2:
                return
            await asyncio.sleep(0.01)
            raise TimeoutError("not visible yet")

    class _FakePage:
        def locator(self, sel: str) -> _FakeLoc:
            return _FakeLoc(sel)

    be = PlaywrightBackend()
    be.pace_after_click_s = 0.0
    found = asyncio.run(
        be._first_visible(_FakePage(), ("sel-a", "sel-b", "sel-c", "sel-d"), timeout_ms=500)
    )
    assert found is not None
    assert attempts["sel-a"] == 2


def test_stop_browser_process_escalates_to_sigkill(monkeypatch):
    import signal

    import gemdelegate.browser_cdp as cdp_mod

    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(cdp_mod.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(cdp_mod, "is_pid_alive", lambda pid: True)
    cdp_mod.stop_browser_process(99999, term_timeout_s=0.05, kill_timeout_s=0.05)
    assert sent == [(99999, signal.SIGTERM), (99999, signal.SIGKILL)]


def test_probe_cdp_ws_url_bypasses_ambient_http_proxy(monkeypatch):
    import http.server
    import threading

    import gemdelegate.browser_cdp as cdp_mod

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps({"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/abc"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
        monkeypatch.setenv("all_proxy", "socks5://127.0.0.1:1")
        ws = cdp_mod.probe_cdp_ws_url(port, timeout_s=2.0)
        assert ws == "ws://127.0.0.1:9222/devtools/browser/abc"
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=1.0)


def test_resolve_browser_binary_precedence_and_apparmor(monkeypatch):
    import gemdelegate.browser_cdp as cdp_mod

    monkeypatch.delenv("GEMDELEGATE_BROWSER_BINARY", raising=False)
    monkeypatch.setattr(cdp_mod, "is_apparmor_userns_restricted", lambda: True)
    monkeypatch.setattr(cdp_mod, "find_system_chromium", lambda: "/usr/bin/google-chrome")

    assert cdp_mod.resolve_browser_binary("/custom/chrome", "/pw/chrome") == "/custom/chrome"
    monkeypatch.setenv("GEMDELEGATE_BROWSER_BINARY", "/env/chrome")
    assert cdp_mod.resolve_browser_binary("", "/pw/chrome") == "/env/chrome"
    monkeypatch.delenv("GEMDELEGATE_BROWSER_BINARY")
    # Under AppArmor userns restriction, system Chrome is preferred over Playwright's Chromium
    assert cdp_mod.resolve_browser_binary("", "/pw/chrome") == "/usr/bin/google-chrome"
    # Without AppArmor restriction, Playwright's Chromium is used
    monkeypatch.setattr(cdp_mod, "is_apparmor_userns_restricted", lambda: False)
    assert cdp_mod.resolve_browser_binary("", "/pw/chrome") == "/pw/chrome"
    assert cdp_mod.resolve_browser_binary("", "") == "/usr/bin/google-chrome"


def test_chromium_args_password_store_toggle():
    basic_args = build_chromium_args("socks5://localhost:20170", password_store="basic")
    assert "--password-store=basic" in basic_args
    auto_args = build_chromium_args("socks5://localhost:20170", password_store="auto")
    assert "--password-store=basic" not in auto_args


def test_launch_standalone_login_has_no_cdp_or_automation_flags(monkeypatch, tmp_path):
    import gemdelegate.browser_cdp as cdp_mod

    captured: dict[str, object] = {}

    class _FakeProc:
        pid = 12345

        def wait(self, timeout: float | None = None) -> int:
            captured["timeout"] = timeout
            return 0

    def _fake_popen(cmd: list[str], *, env: dict[str, str], **kwargs: object) -> _FakeProc:
        captured["cmd"] = cmd
        captured["tz"] = env.get("TZ")
        return _FakeProc()

    monkeypatch.setattr(cdp_mod.subprocess, "Popen", _fake_popen)
    cdp_mod.launch_standalone_login(
        tmp_path,
        url="https://gemini.google.com/app",
        proxy_url="socks5://localhost:20170",
        timezone="America/New_York",
        timeout_s=30.0,
        browser_binary="/usr/bin/google-chrome",
        password_store="auto",
    )
    cmd = captured["cmd"]
    assert isinstance(cmd, list)
    assert cmd[0] == "/usr/bin/google-chrome"
    assert "--proxy-server=socks5://localhost:20170" in cmd
    assert f"--user-data-dir={tmp_path}" in cmd
    assert "https://gemini.google.com/app" in cmd
    assert "--password-store=basic" not in cmd
    assert not any(a.startswith("--remote-debugging-") for a in cmd)
    assert "--enable-automation" not in cmd
    assert captured["tz"] == "America/New_York"


def test_launch_standalone_login_timeout_and_nonzero_exit(monkeypatch, tmp_path):
    import subprocess

    import gemdelegate.browser_cdp as cdp_mod

    stopped: list[int] = []
    monkeypatch.setattr(cdp_mod, "stop_browser_process", lambda pid: stopped.append(pid))

    class _TimeoutProc:
        pid = 777

        def wait(self, timeout: float | None = None) -> int:
            raise subprocess.TimeoutExpired(cmd=["chrome"], timeout=1.0)

    monkeypatch.setattr(cdp_mod.subprocess, "Popen", lambda *a, **kw: _TimeoutProc())
    with pytest.raises(GemdelegateError) as exc_info:
        cdp_mod.launch_standalone_login(
            tmp_path,
            url="https://gemini.google.com/app",
            proxy_url="socks5://localhost:20170",
            timezone="America/New_York",
            timeout_s=1.0,
            browser_binary="/usr/bin/google-chrome",
        )
    assert exc_info.value.code == "BROWSER_LAUNCH_FAILED"
    assert stopped == [777]

    class _CrashProc:
        pid = 888

        def wait(self, timeout: float | None = None) -> int:
            return 1

    monkeypatch.setattr(cdp_mod.subprocess, "Popen", lambda *a, **kw: _CrashProc())
    with pytest.raises(GemdelegateError) as exc_info2:
        cdp_mod.launch_standalone_login(
            tmp_path,
            url="https://gemini.google.com/app",
            proxy_url="socks5://localhost:20170",
            timezone="America/New_York",
            timeout_s=5.0,
            browser_binary="/usr/bin/google-chrome",
        )
    assert exc_info2.value.code == "BROWSER_LAUNCH_FAILED"
    assert "code 1" in exc_info2.value.message


def test_headed_login_wraps_launch_failure_as_browser_launch_failed(monkeypatch, tmp_path):
    import gemdelegate.browser_cdp as cdp_mod
    from gemdelegate.backend import PlaywrightBackend

    def _boom(*args: object, **kwargs: object) -> object:
        raise OSError("No usable sandbox!")

    monkeypatch.setattr(cdp_mod.subprocess, "Popen", _boom)

    be = PlaywrightBackend()
    be.pace_after_click_s = 0.0
    with pytest.raises(GemdelegateError) as exc_info:
        asyncio.run(
            be.headed_login(
                profile_dir=tmp_path,
                proxy_url="socks5://localhost:20170",
                timezone="America/New_York",
                timeout_s=5.0,
                browser_binary="/fake/chrome",
            )
        )
    assert exc_info.value.code == "BROWSER_LAUNCH_FAILED"
    assert "No usable sandbox!" in exc_info.value.message


def test_is_cdp_endpoint_alive_and_brave_advisory(monkeypatch):
    import gemdelegate.browser_cdp as cdp_mod

    assert cdp_mod.is_cdp_endpoint_alive("ws://example.com:9222/devtools/browser/1") is False
    assert cdp_mod.is_cdp_endpoint_alive("not-a-url") is False

    monkeypatch.setattr(cdp_mod, "probe_cdp_ws_url", lambda port, timeout_s=1.0: f"ws://127.0.0.1:{port}/ok")
    assert cdp_mod.is_cdp_endpoint_alive("ws://127.0.0.1:9222/devtools/browser/1") is True

    def _fail_probe(port: int, timeout_s: float = 1.0) -> str:
        raise OSError("connection refused")

    monkeypatch.setattr(cdp_mod, "probe_cdp_ws_url", _fail_probe)
    assert cdp_mod.is_cdp_endpoint_alive("ws://127.0.0.1:9222/devtools/browser/1") is False

    note = cdp_mod.check_brave_fingerprinting_note("/usr/bin/brave-browser")
    assert note is not None and "Brave" in note and "T9" in note
    assert cdp_mod.check_brave_fingerprinting_note("/usr/bin/google-chrome") is None
    assert cdp_mod.check_brave_fingerprinting_note("") is None


def test_ensure_cdp_browser_redacted_reuse_and_dead_endpoint_respawn(monkeypatch, tmp_path):
    import os

    import gemdelegate.browser_cdp as cdp_mod
    from gemdelegate.locking import BrowserMetadata, write_browser_metadata

    pdir = tmp_path / "prof"
    pdir.mkdir(mode=0o700)
    raw_proxy = "socks5://alice:secret@127.0.0.1:20170"
    write_browser_metadata(
        pdir,
        BrowserMetadata(
            pid=os.getpid(),
            ws_url="ws://127.0.0.1:9333/devtools/browser/1",
            proxy_url=raw_proxy,
            timezone="America/New_York",
            headed=True,
        ),
    )

    spawn_calls: list[dict[str, object]] = []
    stopped_pids: list[int] = []

    def _fake_spawn(profile_dir, **kwargs):
        spawn_calls.append(kwargs)
        return BrowserMetadata(
            pid=os.getpid(),
            ws_url="ws://127.0.0.1:9444/devtools/browser/2",
            proxy_url="socks5://127.0.0.1:20170",
            timezone=kwargs["timezone"],
            headed=kwargs["headed"],
        )

    monkeypatch.setattr(cdp_mod, "spawn_cdp_browser", _fake_spawn)
    monkeypatch.setattr(cdp_mod, "stop_browser_process", lambda pid: stopped_pids.append(pid))

    # 1. Credential-redacted reuse when CDP endpoint is alive and headed matches
    monkeypatch.setattr(cdp_mod, "is_cdp_endpoint_alive", lambda ws, timeout_s=1.0: True)
    reused = cdp_mod.ensure_cdp_browser(
        pdir,
        proxy_url=raw_proxy,
        timezone="America/New_York",
        headed=True,
        browser_binary="/usr/bin/google-chrome",
        extra_args=None,
    )
    assert reused.ws_url == "ws://127.0.0.1:9333/devtools/browser/1"
    assert spawn_calls == []
    assert stopped_pids == []

    # 2. Dead CDP endpoint triggers stop + respawn
    monkeypatch.setattr(cdp_mod, "is_cdp_endpoint_alive", lambda ws, timeout_s=1.0: False)
    respawned = cdp_mod.ensure_cdp_browser(
        pdir,
        proxy_url=raw_proxy,
        timezone="America/New_York",
        headed=True,
        browser_binary="/usr/bin/google-chrome",
        extra_args=None,
    )
    assert respawned.ws_url == "ws://127.0.0.1:9444/devtools/browser/2"
    assert len(spawn_calls) == 1
    assert stopped_pids == [os.getpid()]

    # 3. Headed mismatch also triggers stop + respawn
    write_browser_metadata(pdir, respawned)
    monkeypatch.setattr(cdp_mod, "is_cdp_endpoint_alive", lambda ws, timeout_s=1.0: True)
    respawned_headless = cdp_mod.ensure_cdp_browser(
        pdir,
        proxy_url=raw_proxy,
        timezone="America/New_York",
        headed=False,
        browser_binary="/usr/bin/google-chrome",
        extra_args=None,
    )
    assert respawned_headless.headed is False
    assert len(spawn_calls) == 2


def test_acquire_page_single_tab_reuse_and_webrtc_toggle():
    from gemdelegate.backend import PlaywrightBackend

    cdp_calls: list[tuple[str, dict[str, str]]] = []
    new_page_calls = 0

    class _FakeCDP:
        async def send(self, method: str, params: dict[str, str]) -> None:
            cdp_calls.append((method, params))

    class _FakePage:
        def __init__(self, url: str = "about:blank", *, closed: bool = False) -> None:
            self.url = url
            self._closed = closed
            self.init_scripts: list[str] = []

        def is_closed(self) -> bool:
            return self._closed

        async def add_init_script(self, script: str) -> None:
            self.init_scripts.append(script)

    class _FakeCtx:
        def __init__(self, pages: list[_FakePage]) -> None:
            self.pages = pages

        async def new_page(self) -> _FakePage:
            nonlocal new_page_calls
            new_page_calls += 1
            p = _FakePage("about:blank")
            self.pages.append(p)
            return p

        async def new_cdp_session(self, page: object) -> _FakeCDP:
            return _FakeCDP()

    class _FakeBrowser:
        def __init__(self, pages: list[_FakePage]) -> None:
            self.contexts = [_FakeCtx(pages)]

    be = PlaywrightBackend()
    be.pace_after_click_s = 0.0

    # 1. Existing Gemini tab is preferred over about:blank and other tabs
    other = _FakePage("https://example.com/")
    blank = _FakePage("about:blank")
    gemini = _FakePage("https://gemini.google.com/app/abc")
    browser = _FakeBrowser([other, blank, gemini])

    page, created = asyncio.run(
        be._acquire_page(browser, "America/New_York", webrtc_js_patch=True, reuse_tab=True)
    )
    assert page is gemini
    assert created is False
    assert new_page_calls == 0
    assert gemini.init_scripts == [WEBRTC_DISABLE_INIT_SCRIPT]
    assert cdp_calls == [("Emulation.setTimezoneOverride", {"timezoneId": "America/New_York"})]

    # 2. Re-acquiring the same page does NOT duplicate add_init_script or TZ override
    page2, created2 = asyncio.run(
        be._acquire_page(browser, "America/New_York", webrtc_js_patch=True, reuse_tab=True)
    )
    assert page2 is gemini
    assert created2 is False
    assert len(gemini.init_scripts) == 1
    assert len(cdp_calls) == 1

    # 3. Falls back to about:blank when no open Gemini tab exists (ignoring closed tabs)
    closed_gemini = _FakePage("https://gemini.google.com/app/old", closed=True)
    blank2 = _FakePage("about:blank")
    browser2 = _FakeBrowser([closed_gemini, blank2])
    page3, created3 = asyncio.run(be._acquire_page(browser2, "UTC", webrtc_js_patch=False, reuse_tab=True))
    assert page3 is blank2
    assert created3 is False
    assert blank2.init_scripts == []

    # 4. Creates a new page when reuse_tab=False
    page4, created4 = asyncio.run(be._acquire_page(browser, "UTC", webrtc_js_patch=False, reuse_tab=False))
    assert created4 is True
    assert page4 is not gemini
    assert new_page_calls == 1


def test_probe_auth_respects_keep_alive(monkeypatch, tmp_path):
    import sys
    import types

    import gemdelegate.backend as be_mod
    from gemdelegate.locking import BrowserMetadata

    shutdown_calls: list[tuple[object, int]] = []
    ensure_headed: list[bool] = []
    page_closes: list[bool] = []

    class _FakePage:
        async def goto(self, *a: object, **kw: object) -> None:
            return None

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

    def _fake_ensure(pdir, **kwargs):
        ensure_headed.append(bool(kwargs["headed"]))
        return BrowserMetadata(pid=1, ws_url="ws://127.0.0.1:9222/1", proxy_url="socks5://127.0.0.1:1", timezone="UTC")

    monkeypatch.setattr(be_mod, "ensure_cdp_browser", _fake_ensure)

    be = be_mod.PlaywrightBackend()

    async def _fake_acquire(browser, tz, *, webrtc_js_patch=False, reuse_tab=True):
        return _FakePage(), False

    async def _fake_first_visible(page, selectors, timeout_ms=3000):
        return None if selectors == be.selectors.sign_in_indicator else object()

    monkeypatch.setattr(be, "_acquire_page", _fake_acquire)
    monkeypatch.setattr(be, "_first_visible", _fake_first_visible)
    monkeypatch.setattr(be, "shutdown_if_idle", lambda pdir, mc: shutdown_calls.append((pdir, mc)))

    ok_keep = asyncio.run(
        be.probe_auth(
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:1",
            timezone="UTC",
            max_concurrency=1,
            keep_alive=True,
            headed=True,
        )
    )
    assert ok_keep is True
    assert shutdown_calls == []
    assert page_closes == []
    assert ensure_headed == [True]

    ok_stop = asyncio.run(
        be.probe_auth(
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:1",
            timezone="UTC",
            max_concurrency=1,
            keep_alive=False,
            headed=False,
        )
    )
    assert ok_stop is True
    assert len(shutdown_calls) == 1
    assert len(page_closes) == 1
    assert ensure_headed == [True, False]


def test_ask_keeps_reused_tab_open_when_keep_alive(monkeypatch, tmp_path):
    import sys
    import types

    import gemdelegate.backend as be_mod
    from gemdelegate.locking import BrowserMetadata

    page_closes: list[bool] = []
    browser_closes: list[bool] = []

    class _FakeRespLoc:
        def __init__(self, texts: list[str]) -> None:
            self._texts = texts

        async def count(self) -> int:
            return len(self._texts)

        def nth(self, idx: int) -> _FakeRespLoc:
            return self

        async def inner_text(self) -> str:
            return self._texts[-1]

    class _FakeComposer:
        def __init__(self, responses: list[str]) -> None:
            self._responses = responses

        async def click(self) -> None:
            return None

        async def fill(self, text: str) -> None:
            self._responses.append("Gemini reply")

        async def press(self, key: str) -> None:
            return None

    class _FakePage:
        def __init__(self) -> None:
            self.url = "https://gemini.google.com/app/tab1"
            self.responses: list[str] = []

        async def goto(self, *a: object, **kw: object) -> None:
            return None

        def locator(self, sel: str) -> _FakeRespLoc:
            return _FakeRespLoc(self.responses)

        async def close(self) -> None:
            page_closes.append(True)

    class _FakeBrowser:
        async def close(self) -> None:
            browser_closes.append(True)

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

    be = be_mod.PlaywrightBackend()
    shared_page = _FakePage()

    async def _fake_acquire(browser, tz, *, webrtc_js_patch=False, reuse_tab=True):
        return shared_page, False

    async def _fake_noop(*a: object, **kw: object) -> str:
        return "side@example.com"

    class _FakeTaskBtn:
        async def get_attribute(self, name: str) -> str | None:
            return "true" if name == "aria-pressed" else None

        async def click(self) -> None:
            return None

    async def _fake_first_visible(page, selectors, timeout_ms=3000):
        if selectors == be.selectors.composer:
            return _FakeComposer(shared_page.responses)
        if selectors == be.selectors.task_mode_button:
            return _FakeTaskBtn()
        return None

    async def _fake_any_visible(page, selectors):
        return False

    monkeypatch.setattr(be, "_acquire_page", _fake_acquire)
    monkeypatch.setattr(be, "_check_page_state", _fake_noop)
    monkeypatch.setattr(be, "_verify_page_identity", _fake_noop)
    monkeypatch.setattr(be, "_first_visible", _fake_first_visible)
    monkeypatch.setattr(be, "_any_visible_now", _fake_any_visible)

    # keep_alive=True -> tab is NOT closed, CDP connection IS closed
    res = asyncio.run(
        be.ask(
            prompt="hello",
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:1",
            timezone="UTC",
            model=None,
            chat_url=None,
            timeout_s=5.0,
            poll_interval_ms=10,
            settle_ms=0,
            headed=True,
            max_concurrency=1,
            keep_alive=True,
        )
    )
    assert res.response == "Gemini reply"
    assert page_closes == []
    assert len(browser_closes) == 1

    # keep_alive=False -> tab IS closed
    res2 = asyncio.run(
        be.ask(
            prompt="hello again",
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:1",
            timezone="UTC",
            model=None,
            chat_url=None,
            timeout_s=5.0,
            poll_interval_ms=10,
            settle_ms=0,
            headed=True,
            max_concurrency=1,
            keep_alive=False,
        )
    )
    assert res2.response == "Gemini reply"
    assert len(page_closes) == 1
    assert len(browser_closes) == 2


def test_close_profile_browser_stops_orphan_singleton_lock(tmp_path, monkeypatch):
    import socket

    from gemdelegate import browser_cdp

    host = socket.gethostname()
    (tmp_path / "SingletonLock").symlink_to(f"{host}-42424")
    devtools = tmp_path / "DevToolsActivePort"
    devtools.write_text("9222\n/devtools/browser/abc\n", encoding="utf-8")

    stopped: list[int] = []
    monkeypatch.setattr(browser_cdp, "is_pid_alive", lambda pid: pid == 42424)
    monkeypatch.setattr(browser_cdp, "_pid_owns_profile_dir", lambda pid, pdir: pid == 42424 and pdir == tmp_path)
    monkeypatch.setattr(browser_cdp, "stop_browser_process", lambda pid, **kw: stopped.append(pid))

    assert browser_cdp.singleton_lock_pid(tmp_path) == 42424
    browser_cdp.close_profile_browser(tmp_path)
    assert stopped == [42424]
    assert not devtools.exists()


def test_singleton_lock_pid_ignores_foreign_host_self_and_unrelated_process(tmp_path, monkeypatch):
    import os
    import socket

    from gemdelegate import browser_cdp

    lock = tmp_path / "SingletonLock"
    host = socket.gethostname()

    # Foreign hostname -> ignored
    lock.symlink_to("other-host-42424")
    monkeypatch.setattr(browser_cdp, "is_pid_alive", lambda pid: True)
    monkeypatch.setattr(browser_cdp, "_pid_owns_profile_dir", lambda pid, pdir: True)
    assert browser_cdp.singleton_lock_pid(tmp_path) is None

    # Own PID -> ignored
    lock.unlink()
    lock.symlink_to(f"{host}-{os.getpid()}")
    assert browser_cdp.singleton_lock_pid(tmp_path) is None

    # Recycled PID owned by an unrelated process -> ignored
    lock.unlink()
    lock.symlink_to(f"{host}-42425")
    monkeypatch.setattr(browser_cdp, "_pid_owns_profile_dir", lambda pid, pdir: False)
    assert browser_cdp.singleton_lock_pid(tmp_path) is None


def test_launch_standalone_login_cleans_devtools_and_fails_on_stuck_singleton(tmp_path, monkeypatch):
    import socket

    from gemdelegate import browser_cdp

    host = socket.gethostname()
    (tmp_path / "SingletonLock").symlink_to(f"{host}-55555")
    devtools = tmp_path / "DevToolsActivePort"
    devtools.write_text("9222\n/devtools/browser/abc\n", encoding="utf-8")

    # Case 1: orphan PID refuses to die -> fail closed
    monkeypatch.setattr(browser_cdp, "is_pid_alive", lambda pid: pid == 55555)
    monkeypatch.setattr(browser_cdp, "_pid_owns_profile_dir", lambda pid, pdir: pid == 55555)
    monkeypatch.setattr(browser_cdp, "stop_browser_process", lambda pid, **kw: None)
    with pytest.raises(GemdelegateError) as exc_info:
        browser_cdp.launch_standalone_login(
            tmp_path,
            url="https://gemini.google.com/app",
            proxy_url="socks5://127.0.0.1:20170",
            timezone="UTC",
            timeout_s=5.0,
            browser_binary="/usr/bin/google-chrome",
        )
    assert exc_info.value.code == "BROWSER_LAUNCH_FAILED"
    assert "SingletonLock" in exc_info.value.message

    # Case 2: orphan PID stops cleanly -> DevToolsActivePort unlinked before Popen
    alive = {"flag": True}
    monkeypatch.setattr(browser_cdp, "is_pid_alive", lambda pid: pid == 55555 and alive["flag"])
    monkeypatch.setattr(browser_cdp, "stop_browser_process", lambda pid, **kw: alive.__setitem__("flag", False))

    class _DoneProc:
        pid = 99999

        def wait(self, timeout=None) -> int:
            return 0

    def _fake_popen(cmd, **kw):
        assert not devtools.exists()
        assert not any("--remote-debugging-port" in a for a in cmd)
        return _DoneProc()

    monkeypatch.setattr(browser_cdp.subprocess, "Popen", _fake_popen)
    browser_cdp.launch_standalone_login(
        tmp_path,
        url="https://gemini.google.com/app",
        proxy_url="socks5://127.0.0.1:20170",
        timezone="UTC",
        timeout_s=5.0,
        browser_binary="/usr/bin/google-chrome",
    )


def test_probe_auth_closes_browser_when_unauthenticated(tmp_path, monkeypatch):
    import sys
    import types

    from gemdelegate import backend as be_mod
    from gemdelegate.locking import BrowserMetadata

    class _FakePage:
        async def goto(self, *a: object, **kw: object) -> None:
            return None

        async def close(self) -> None:
            return None

    class _FakeBrowser:
        async def close(self) -> None:
            return None

    class _FakeChromium:
        executable_path = "/usr/bin/google-chrome"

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

    be = be_mod.PlaywrightBackend()
    shutdown_calls: list[object] = []
    monkeypatch.setattr(be, "shutdown_if_idle", lambda pdir, mc: shutdown_calls.append(pdir))

    async def _fake_acquire(browser, tz, *, webrtc_js_patch=False, reuse_tab=True):
        return _FakePage(), False

    async def _sign_in_visible(page, selectors, timeout_ms=3000):
        return object() if selectors == be.selectors.sign_in_indicator else None

    monkeypatch.setattr(be, "_acquire_page", _fake_acquire)
    monkeypatch.setattr(be, "_first_visible", _sign_in_visible)

    ok = asyncio.run(
        be.probe_auth(
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:1",
            timezone="UTC",
            max_concurrency=1,
            headed=True,
            keep_alive=True,
        )
    )
    assert ok is False
    assert shutdown_calls == [tmp_path]


def test_ensure_task_mode_switches_and_fails_closed():
    from gemdelegate.dom_extract import ensure_task_mode

    class _Toggle:
        def __init__(self, active: bool, activates_on_click: bool = True) -> None:
            self.active = active
            self.activates_on_click = activates_on_click
            self.clicks = 0

        async def get_attribute(self, name: str) -> str | None:
            if name == "aria-pressed":
                return "true" if self.active else "false"
            return None

        async def click(self) -> None:
            self.clicks += 1
            if self.activates_on_click:
                self.active = True

    # Already active -> no click
    t_active = _Toggle(active=True)

    async def _fv_active(page, sels, timeout_ms=3000):
        return t_active

    assert asyncio.run(ensure_task_mode(object(), ("btn",), first_visible=_fv_active, required=True)) is True
    assert t_active.clicks == 0

    # Inactive -> clicks and confirms active
    t_off = _Toggle(active=False, activates_on_click=True)

    async def _fv_off(page, sels, timeout_ms=3000):
        return t_off

    assert asyncio.run(ensure_task_mode(object(), ("btn",), first_visible=_fv_off, required=True)) is True
    assert t_off.clicks == 1

    # Click does not activate -> fail closed when required=True
    t_stuck = _Toggle(active=False, activates_on_click=False)

    async def _fv_stuck(page, sels, timeout_ms=3000):
        return t_stuck

    with pytest.raises(GemdelegateError) as exc_info:
        asyncio.run(
            ensure_task_mode(
                object(), ("btn",), first_visible=_fv_stuck, required=True, verify_timeout_s=0.05, verify_poll_s=0.01
            )
        )
    assert exc_info.value.code == "GATE_MISMATCH"

    # Missing toggle -> fail closed when required=True, False when required=False (chat_url continuation)
    async def _fv_none(page, sels, timeout_ms=3000):
        return None

    with pytest.raises(GemdelegateError) as exc_missing:
        asyncio.run(ensure_task_mode(object(), ("btn",), first_visible=_fv_none, required=True))
    assert exc_missing.value.code == "GATE_MISMATCH"
    assert asyncio.run(ensure_task_mode(object(), ("btn",), first_visible=_fv_none, required=False)) is False

    # Explicit aria-pressed="false" wins over CSS class="active"
    from gemdelegate.dom_extract import is_mode_toggle_active

    class _AriaFalseCssActive:
        async def get_attribute(self, name: str, timeout: int = 250) -> str | None:
            if name == "aria-pressed":
                return "false"
            if name == "class":
                return "btn active selected"
            return None

    assert asyncio.run(is_mode_toggle_active(_AriaFalseCssActive())) is False

    # DOM replacement after click (old node detaches, refreshed node is active)
    class _DetachedAfterClick:
        def __init__(self) -> None:
            self.clicked = False

        async def get_attribute(self, name: str, timeout: int = 250) -> str | None:
            if self.clicked:
                raise RuntimeError("detached")
            return "false" if name == "aria-pressed" else None

        async def click(self, timeout: int = 2000) -> None:
            self.clicked = True

    old_node = _DetachedAfterClick()
    new_node = _Toggle(active=True)

    async def _fv_replaced(page, sels, timeout_ms=3000):
        return new_node if old_node.clicked else old_node

    assert asyncio.run(ensure_task_mode(object(), ("btn",), first_visible=_fv_replaced, required=True)) is True

    # Click raises -> converted to GemdelegateError("UI_SELECTOR_FAILED")
    class _BrokenClick:
        async def get_attribute(self, name: str, timeout: int = 250) -> str | None:
            return "false" if name == "aria-pressed" else None

        async def click(self, timeout: int = 2000) -> None:
            raise RuntimeError("element detached")

    async def _fv_broken(page, sels, timeout_ms=3000):
        return _BrokenClick()

    with pytest.raises(GemdelegateError) as exc_click:
        asyncio.run(ensure_task_mode(object(), ("btn",), first_visible=_fv_broken, required=True))
    assert exc_click.value.code == "GATE_MISMATCH"


def test_pre_submit_delay_uses_uniform_fn_and_skips_when_zero() -> None:
    from gemdelegate.backend import PlaywrightBackend

    slept: list[float] = []

    async def _fake_sleep(secs: float) -> None:
        slept.append(secs)

    be_default = PlaywrightBackend(sleep_fn=_fake_sleep)
    asyncio.run(be_default._pre_submit_delay())
    assert slept == []

    be_delayed = PlaywrightBackend(
        submit_delay_min_s=1.0,
        submit_delay_max_s=2.0,
        uniform_fn=lambda a, b: 1.42,
        sleep_fn=_fake_sleep,
    )
    asyncio.run(be_delayed._pre_submit_delay())
    assert slept == [1.42]


def test_acquire_page_calls_bring_to_front() -> None:
    from gemdelegate.backend import PlaywrightBackend

    brought: list[bool] = []

    class _FakePage:
        url = "https://gemini.google.com/app"
        _gmd_tz_override = "UTC"

        def is_closed(self) -> bool:
            return False

        async def bring_to_front(self) -> None:
            brought.append(True)

    class _FakeCtx:
        pages = [_FakePage()]

    class _FakeBrowser:
        contexts = [_FakeCtx()]

    be = PlaywrightBackend()
    be.pace_after_click_s = 0.0
    page, created = asyncio.run(be._acquire_page(_FakeBrowser(), "UTC", reuse_tab=True))
    assert created is False
    assert page is _FakeCtx.pages[0]
    assert brought == [True]


def test_ask_page_load_timeout_skip_goto_and_stop_on_timeout(monkeypatch, tmp_path) -> None:
    import types

    import gemdelegate.backend as backend_mod
    from gemdelegate.backend import PlaywrightBackend

    goto_calls: list[tuple[str, int]] = []
    stop_clicks: list[bool] = []

    class _FakeLoc:
        def __init__(self, visible: bool = False, is_stop: bool = False) -> None:
            self._visible = visible
            self._is_stop = is_stop

        @property
        def first(self):
            return self

        async def wait_for(self, **kwargs) -> None:
            if not self._visible:
                raise RuntimeError("not visible")

        async def is_visible(self) -> bool:
            return self._visible

        async def click(self, **kwargs) -> None:
            if self._is_stop:
                stop_clicks.append(True)

        async def inner_text(self) -> str:
            return ""

        async def fill(self, _val: str) -> None:
            return None

        async def press(self, _key: str) -> None:
            return None

        async def count(self) -> int:
            return 0

    class _FakePage:
        _gmd_tz_override = "UTC"

        def __init__(self, url: str) -> None:
            self.url = url

        def is_closed(self) -> bool:
            return False

        async def bring_to_front(self) -> None:
            return None

        async def goto(self, url: str, *, wait_until: str = "", timeout: int = 0) -> None:
            goto_calls.append((url, timeout))
            self.url = url

        def locator(self, sel: str) -> _FakeLoc:
            if "rich-textarea" in sel or "Send message" in sel:
                return _FakeLoc(visible=True)
            if "Stop response" in sel:
                return _FakeLoc(visible=True, is_stop=True)
            return _FakeLoc(visible=False)

    fake_page = _FakePage("https://gemini.google.com/app")

    class _FakeCtx:
        pages = [fake_page]

    class _FakeBrowser:
        contexts = [_FakeCtx()]

        async def close(self) -> None:
            return None

    class _FakeChromium:
        executable_path = "/usr/bin/chrome"

        async def connect_over_cdp(self, _ws: str) -> _FakeBrowser:
            return _FakeBrowser()

    class _FakePW:
        chromium = _FakeChromium()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(backend_mod, "ensure_cdp_browser", lambda *a, **kw: types.SimpleNamespace(ws_url="ws://1"))
    monkeypatch.setattr(backend_mod, "resolve_browser_binary", lambda *a, **kw: "/usr/bin/chrome")
    async def _noop(*a, **kw):
        return True
    monkeypatch.setattr(backend_mod, "ensure_ui_mode", _noop)
    monkeypatch.setitem(
        __import__("sys").modules,
        "playwright.async_api",
        types.SimpleNamespace(async_playwright=lambda: _FakePW()),
    )

    be = PlaywrightBackend()
    be.pace_after_click_s = 0.0
    monkeypatch.setattr(be, "_check_page_state", _noop)
    monkeypatch.setattr(be, "_verify_page_identity", _noop)
    monkeypatch.setattr(be, "_handle_known_or_unknown_dialogs", lambda *a, **kw: asyncio.sleep(0))

    # Already on https://gemini.google.com/app -> skips page.goto, times out and clicks Stop
    with pytest.raises(GemdelegateError) as exc_info:
        asyncio.run(
            be.ask(
                prompt="hi",
                profile_dir=tmp_path,
                proxy_url="socks5://127.0.0.1:1080",
                timezone="UTC",
                model=None,
                chat_url=None,
                timeout_s=0.05,
                poll_interval_ms=10,
                settle_ms=10,
                headed=True,
                max_concurrency=1,
                page_load_timeout_s=120.0,
                ui_mode="task",
            )
        )
    assert exc_info.value.code == "RESPONSE_TIMEOUT"
    assert goto_calls == []
    assert stop_clicks == [True]

    # Different URL -> calls page.goto with timeout=120000
    fake_page.url = "https://gemini.google.com/app/other"
    with pytest.raises(GemdelegateError):
        asyncio.run(
            be.ask(
                prompt="hi",
                profile_dir=tmp_path,
                proxy_url="socks5://127.0.0.1:1080",
                timezone="UTC",
                model=None,
                chat_url=None,
                timeout_s=0.02,
                poll_interval_ms=10,
                settle_ms=10,
                headed=True,
                max_concurrency=1,
                page_load_timeout_s=120.0,
            )
        )
    assert goto_calls == [("https://gemini.google.com/app", 120000)]


def test_backend_sliding_watchdog_and_nudge_cap(monkeypatch, tmp_path):
    """on_activity_check slides deadline before/after nudge; idle post-nudge exits at nudge_wait_s."""
    import time
    import types

    import gemdelegate.backend as backend_mod
    from gemdelegate.backend import AskResponse, PlaywrightBackend

    monkeypatch.setattr(backend_mod, "ensure_cdp_browser", lambda *a, **kw: types.SimpleNamespace(ws_url="ws://1"))
    monkeypatch.setattr(backend_mod, "resolve_browser_binary", lambda *a, **kw: "/usr/bin/chrome")
    monkeypatch.setattr(backend_mod.random, "uniform", lambda a, b: 0.0)

    async def _noop(*a, **kw):
        return True

    monkeypatch.setattr(backend_mod, "ensure_ui_mode", _noop)

    class _FakeLoc:
        def __init__(self, count: int = 0) -> None:
            self._count = count

        @property
        def first(self):
            return self

        async def count(self) -> int:
            return self._count

        async def is_visible(self) -> bool:
            return self._count > 0

        async def wait_for(self, state: str = "visible", timeout: int = 0) -> None:
            if self._count == 0:
                raise RuntimeError("not visible")

        async def click(self, timeout: int = 0) -> None:
            return None

        async def press(self, _key: str) -> None:
            return None

        async def fill(self, _text: str) -> None:
            return None

    class _FakePage:
        url = "https://gemini.google.com/app"
        _gmd_tz_override = "UTC"

        def on(self, _evt: str, _fn) -> None:
            return None

        def remove_listener(self, _evt: str, _fn) -> None:
            return None

        def locator(self, sel: str):
            if "contenteditable" in sel or "textarea" in sel or "send" in sel.lower():
                return _FakeLoc(1)
            return _FakeLoc(0)

        async def bring_to_front(self) -> None:
            return None

        async def evaluate(self, _script: str, _arg=None):
            return "static response"

    class _FakeBrowser:
        contexts = [types.SimpleNamespace(pages=[_FakePage()])]

        async def close(self) -> None:
            return None

    class _FakePW:
        chromium = types.SimpleNamespace(
            executable_path="/usr/bin/chrome",
            connect_over_cdp=lambda _ws: asyncio.sleep(0, result=_FakeBrowser()),
        )

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    monkeypatch.setitem(
        __import__("sys").modules,
        "playwright.async_api",
        types.SimpleNamespace(async_playwright=lambda: _FakePW()),
    )
    monkeypatch.setattr(backend_mod, "prepare_composer_prompt", _noop)
    monkeypatch.setattr(backend_mod, "snapshot_responses", lambda *a, **kw: asyncio.sleep(0, result=(0, "")))
    monkeypatch.setattr(backend_mod, "read_new_response", lambda *a, **kw: asyncio.sleep(0, result="static response"))

    be = PlaywrightBackend()
    be.pace_after_click_s = 0.0
    monkeypatch.setattr(be, "_check_page_state", _noop)
    monkeypatch.setattr(be, "_verify_page_identity", _noop)
    monkeypatch.setattr(be, "_handle_known_or_unknown_dialogs", lambda *a, **kw: asyncio.sleep(0))

    # 1. on_activity_check slides deadline when not nudged, allowing on_poll to succeed after timeout_s
    polls = {"n": 0}

    def _on_activity() -> bool:
        return polls["n"] < 3

    def _on_poll() -> AskResponse | None:
        polls["n"] += 1
        if polls["n"] >= 4:
            return AskResponse(response="ok", model=None, chat_url="https://gemini.google.com/app")
        return None

    res = asyncio.run(
        be.ask(
            prompt="hi",
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:1080",
            timezone="UTC",
            model=None,
            chat_url=None,
            timeout_s=0.06,
            poll_interval_ms=15,
            settle_ms=10,
            headed=True,
            max_concurrency=1,
            on_poll=_on_poll,
            on_activity_check=_on_activity,
        )
    )
    assert res.response == "ok"
    assert polls["n"] == 4

    # 2. Once nudged=True and Gemini stays completely idle (no new reply, not busy, no activity),
    # the loop exits promptly at nudge_wait_s and returns the pre-nudge reply.
    read_calls = {"n": 0}
    monkeypatch.setattr(
        backend_mod,
        "snapshot_responses",
        lambda *a, **kw: asyncio.sleep(0, result=(1 if read_calls["n"] > 0 else 0, "")),
    )

    async def _read_idle_after_nudge(_page, _sel, before_cnt: int):
        read_calls["n"] += 1
        return "static response" if before_cnt == 0 else None

    monkeypatch.setattr(backend_mod, "read_new_response", _read_idle_after_nudge)
    t0 = time.monotonic()
    res2 = asyncio.run(
        be.ask(
            prompt="hi",
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:1080",
            timezone="UTC",
            model=None,
            chat_url=None,
            timeout_s=6.0,
            poll_interval_ms=10,
            settle_ms=10,
            headed=True,
            max_concurrency=1,
            on_poll=lambda: None,
            on_activity_check=lambda: False,
            nudge_prompt="please report",
            nudge_wait_s=0.05,
        )
    )
    elapsed = time.monotonic() - t0
    assert res2.response == "static response"
    assert elapsed < 5.0

    # 3. Once nudged=True and Gemini reports activity (e.g. progress heartbeat), deadline extends
    # past nudge_wait_s so a delayed report_task_done is captured instead of returning unreported.
    read_calls["n"] = 0
    post_polls = {"n": 0}
    nudged_flag = {"sent": False}

    async def _read_track_nudge(_page, _sel, before_cnt: int):
        read_calls["n"] += 1
        if before_cnt > 0:
            nudged_flag["sent"] = True
            return None
        return "static response"

    monkeypatch.setattr(backend_mod, "read_new_response", _read_track_nudge)

    def _on_poll_delayed() -> AskResponse | None:
        if nudged_flag["sent"]:
            post_polls["n"] += 1
            if post_polls["n"] >= 6:
                return AskResponse(response="blocked after nudge", model=None, chat_url="https://gemini.google.com/app")
        return None

    res3 = asyncio.run(
        be.ask(
            prompt="hi",
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:1080",
            timezone="UTC",
            model=None,
            chat_url=None,
            timeout_s=6.0,
            poll_interval_ms=15,
            settle_ms=10,
            headed=True,
            max_concurrency=1,
            on_poll=_on_poll_delayed,
            on_activity_check=lambda: nudged_flag["sent"],
            nudge_prompt="please report",
            nudge_wait_s=0.05,
        )
    )
    assert res3.response == "blocked after nudge"
    assert post_polls["n"] >= 6


def test_is_transient_ui_error_classifier() -> None:
    from gemdelegate.dom_extract import is_transient_ui_error

    assert is_transient_ui_error("Gemini can't respond right now. Try again later.") is True
    assert is_transient_ui_error("  Something went wrong. Please try again. ") is True
    assert is_transient_ui_error("An error occurred. Please try again later.") is True
    assert is_transient_ui_error("Couldn't generate a response. Please try again.") is True
    assert is_transient_ui_error("") is False
    # Short legitimate replies mentioning generic phrases must NOT trigger transient error detection
    assert is_transient_ui_error("The test failed because an error occurred in parse_config().") is False
    assert is_transient_ui_error("Something went wrong in the migration script on line 42.") is False
    # Long legitimate response quoting the phrase must NOT trigger transient error detection
    assert is_transient_ui_error("Detailed review: " + ("x" * 260) + " Gemini can't respond right now.") is False


def test_snapshot_and_read_response_activity_fingerprint() -> None:
    from gemdelegate.dom_extract import read_response_activity_fingerprint, snapshot_activity_containers

    class _Item:
        def __init__(self, text: str) -> None:
            self._text = text

        async def inner_text(self) -> str:
            return self._text

    class _Loc:
        def __init__(self, items: list[_Item]) -> None:
            self._items = items

        async def count(self) -> int:
            return len(self._items)

        def nth(self, idx: int) -> _Item:
            return self._items[idx]

    class _Page:
        def __init__(self) -> None:
            self.items: list[_Item] = [_Item("turn 1 thinking")]

        def locator(self, sel: str) -> _Loc:
            if sel == "model-response":
                return _Loc(self.items)
            return _Loc([])

    page = _Page()
    before = asyncio.run(snapshot_activity_containers(page))
    assert before == 1
    # No new container yet -> empty fingerprint even though prior turn exists
    assert asyncio.run(read_response_activity_fingerprint(page, before)) == ""
    # New turn appends container -> distinct non-empty fingerprint that updates as tool text grows
    page.items.append(_Item("Calling files_read_batch"))
    fp1 = asyncio.run(read_response_activity_fingerprint(page, before))
    assert fp1 != ""
    page.items[-1] = _Item("Calling files_read_batch\nRunning pytest")
    fp2 = asyncio.run(read_response_activity_fingerprint(page, before))
    assert fp2 != "" and fp2 != fp1


def test_backend_reload_recovery_and_dom_activity_liveness(monkeypatch, tmp_path) -> None:
    import types

    import gemdelegate.backend as backend_mod
    from gemdelegate.backend import PlaywrightBackend
    from gemdelegate.errors import GemdelegateError

    monkeypatch.setattr(backend_mod, "ensure_cdp_browser", lambda *a, **kw: types.SimpleNamespace(ws_url="ws://1"))
    monkeypatch.setattr(backend_mod, "resolve_browser_binary", lambda *a, **kw: "/usr/bin/chrome")
    monkeypatch.setattr(backend_mod.random, "uniform", lambda a, b: 0.0)

    async def _noop(*a, **kw):
        return True

    monkeypatch.setattr(backend_mod, "ensure_ui_mode", _noop)
    monkeypatch.setattr(backend_mod, "prepare_composer_prompt", _noop)
    monkeypatch.setattr(backend_mod, "snapshot_responses", lambda *a, **kw: asyncio.sleep(0, result=(0, "")))

    class _FakeLoc:
        def __init__(self, count: int = 0) -> None:
            self._count = count

        @property
        def first(self):
            return self

        async def count(self) -> int:
            return self._count

        async def is_visible(self) -> bool:
            return self._count > 0

        async def wait_for(self, state: str = "visible", timeout: int = 0) -> None:
            if self._count == 0:
                raise RuntimeError("not visible")

        async def click(self, timeout: int = 0) -> None:
            return None

        async def press(self, _key: str) -> None:
            return None

        async def fill(self, _text: str) -> None:
            return None

    goto_urls: list[str] = []
    state = {"reloaded": False, "mode": "timeout_recover", "activity_step": 0}

    class _FakePage:
        url = "https://gemini.google.com/app"
        _gmd_tz_override = "UTC"

        def on(self, _evt: str, _fn) -> None:
            return None

        def remove_listener(self, _evt: str, _fn) -> None:
            return None

        async def goto(self, url: str, **_kw) -> None:
            goto_urls.append(url)
            if url == "https://gemini.google.com/app/chat99":
                state["reloaded"] = True
            self.url = url

        def locator(self, sel: str):
            if "contenteditable" in sel or "textarea" in sel or "send" in sel.lower():
                return _FakeLoc(1)
            return _FakeLoc(0)

        async def bring_to_front(self) -> None:
            return None

        async def evaluate(self, _script: str, _arg=None):
            return ""

    page = _FakePage()

    class _FakeBrowser:
        contexts = [types.SimpleNamespace(pages=[page])]

        async def close(self) -> None:
            return None

    class _FakePW:
        chromium = types.SimpleNamespace(
            executable_path="/usr/bin/chrome",
            connect_over_cdp=lambda _ws: asyncio.sleep(0, result=_FakeBrowser()),
        )

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    monkeypatch.setitem(
        __import__("sys").modules,
        "playwright.async_api",
        types.SimpleNamespace(async_playwright=lambda: _FakePW()),
    )

    async def _fake_read_new(_p, _sels, _before):
        page.url = "https://gemini.google.com/app/chat99"
        if state["mode"] == "timeout_recover":
            return "Recovered after reload" if state["reloaded"] else None
        if state["mode"] == "transient_error":
            return "Gemini can't respond right now. Try again later."
        return None

    async def _fake_act_fp(_p, _before):
        if state["mode"] == "dom_activity" and state["activity_step"] < 2:
            state["activity_step"] += 1
            return f"fp-{state['activity_step']}"
        return ""

    monkeypatch.setattr(backend_mod, "read_new_response", _fake_read_new)
    monkeypatch.setattr(backend_mod, "read_response_activity_fingerprint", _fake_act_fp)

    be = PlaywrightBackend()
    be.pace_after_click_s = 0.0
    monkeypatch.setattr(be, "_check_page_state", _noop)
    monkeypatch.setattr(be, "_verify_page_identity", _noop)
    monkeypatch.setattr(be, "_handle_known_or_unknown_dialogs", lambda *a, **kw: asyncio.sleep(0))

    # 1. Timeout triggers reload of continuable chat_url and recovers completed response
    notified: list[str] = []
    res = asyncio.run(
        be.ask(
            prompt="hi",
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:1080",
            timezone="UTC",
            model=None,
            chat_url=None,
            timeout_s=0.04,
            poll_interval_ms=10,
            settle_ms=10,
            headed=True,
            max_concurrency=1,
            on_chat_url=notified.append,
        )
    )
    assert res.response == "Recovered after reload"
    assert res.chat_url == "https://gemini.google.com/app/chat99"
    assert notified == ["https://gemini.google.com/app/chat99"]
    assert "https://gemini.google.com/app/chat99" in goto_urls

    # 2. Persistent transient UI error reloads once, suppresses on_delta, then raises TRANSIENT_UI_ERROR
    goto_urls.clear()
    state["reloaded"] = False
    state["mode"] = "transient_error"
    page.url = "https://gemini.google.com/app"
    streamed_on_err: list[str] = []
    orig_rs = backend_mod.ReplyStability
    monkeypatch.setattr(
        backend_mod,
        "ReplyStability",
        lambda: orig_rs(required_samples=1, min_interval_s=0.0),
    )
    with pytest.raises(GemdelegateError) as exc_err:
        asyncio.run(
            be.ask(
                prompt="hi",
                profile_dir=tmp_path,
                proxy_url="socks5://127.0.0.1:1080",
                timezone="UTC",
                model=None,
                chat_url=None,
                timeout_s=0.2,
                poll_interval_ms=10,
                settle_ms=10,
                headed=True,
                max_concurrency=1,
                on_delta=streamed_on_err.append,
            )
        )
    assert exc_err.value.code == "TRANSIENT_UI_ERROR"
    assert "https://gemini.google.com/app/chat99" in goto_urls
    assert streamed_on_err == []

    # 2b. Timeout reload recovery with on_poll + nudge_prompt does NOT bypass nudge/report_task_done
    goto_urls.clear()
    state["reloaded"] = False
    state["mode"] = "timeout_recover"
    page.url = "https://gemini.google.com/app"
    with pytest.raises(GemdelegateError) as exc_nudge:
        asyncio.run(
            be.ask(
                prompt="hi",
                profile_dir=tmp_path,
                proxy_url="socks5://127.0.0.1:1080",
                timezone="UTC",
                model=None,
                chat_url=None,
                timeout_s=0.04,
                poll_interval_ms=10,
                settle_ms=10,
                headed=True,
                max_concurrency=1,
                on_poll=lambda: None,
                nudge_prompt="Please call gmd__report_task_done",
                nudge_wait_s=0.05,
            )
        )
    assert exc_nudge.value.code == "RESPONSE_TIMEOUT"
    assert "https://gemini.google.com/app/chat99" in goto_urls

    # 3. DOM activity fingerprint slides watchdog and invokes on_dom_activity while message-content is empty
    state["reloaded"] = False
    state["mode"] = "dom_activity"
    state["activity_step"] = 0
    page.url = "https://gemini.google.com/app"
    dom_touches: list[bool] = []
    polls = {"n": 0}

    def _on_poll_act():
        polls["n"] += 1
        if polls["n"] >= 3:
            return backend_mod.AskResponse(response="done", model=None, chat_url="https://gemini.google.com/app/chat99")
        return None

    res3 = asyncio.run(
        be.ask(
            prompt="hi",
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:1080",
            timezone="UTC",
            model=None,
            chat_url=None,
            timeout_s=0.08,
            poll_interval_ms=15,
            settle_ms=10,
            headed=True,
            max_concurrency=1,
            on_poll=_on_poll_act,
            on_dom_activity=lambda: dom_touches.append(True),
        )
    )
    assert res3.response == "done"
    assert len(dom_touches) >= 2


def test_ask_locks_chat_url_and_never_nudges_wrong_session(monkeypatch, tmp_path):
    """Switching the monitored tab to an older chat must never nudge it, overwrite chat_url, or stop it."""
    import types

    import gemdelegate.backend as backend_mod
    from gemdelegate.locking import BrowserMetadata

    be = backend_mod.PlaywrightBackend()
    monkeypatch.setattr(backend_mod, "resolve_browser_binary", lambda *_a, **_kw: "/usr/bin/chrome")
    monkeypatch.setattr(
        backend_mod,
        "ensure_cdp_browser",
        lambda *_a, **_kw: BrowserMetadata(
            pid=9999,
            ws_url="ws://127.0.0.1:9222/devtools/browser/1",
            proxy_url="socks5://127.0.0.1:1080",
            timezone="UTC",
            headed=True,
        ),
    )

    async def _noop(*_a, **_kw):
        return None

    async def _snap(*_a, **_kw):
        return 0, ""

    async def _snap_act(*_a, **_kw):
        return 0

    async def _ensure_mode(*_a, **_kw):
        return True

    async def _false(*_a, **_kw):
        return False

    monkeypatch.setattr(be, "_check_page_state", _noop)
    monkeypatch.setattr(be, "_verify_page_identity", _noop)
    monkeypatch.setattr(be, "_handle_known_or_unknown_dialogs", _false)
    monkeypatch.setattr(backend_mod, "ensure_ui_mode", _ensure_mode)
    monkeypatch.setattr(backend_mod, "snapshot_responses", _snap)
    monkeypatch.setattr(backend_mod, "snapshot_activity_containers", _snap_act)
    monkeypatch.setattr(
        backend_mod,
        "read_response_activity_fingerprint",
        lambda *_a, **_kw: asyncio.sleep(0, result=""),
    )

    typed_prompts: list[tuple[str, str]] = []
    stop_clicks: list[str] = []
    goto_urls: list[str] = []
    notified_urls: list[str] = []

    class _FakeLoc:
        def __init__(self, sel: str, visible: bool = True) -> None:
            self._sel = sel
            self._visible = visible
            self.first = self

        async def wait_for(self, **_kw) -> None:
            if not self._visible:
                raise RuntimeError("hidden")

        async def is_visible(self) -> bool:
            return self._visible

        async def is_enabled(self) -> bool:
            return True

        async def click(self, **_kw) -> None:
            if "stop" in self._sel.lower():
                stop_clicks.append(page.url)
            elif "send" in self._sel.lower() and page.url == "https://gemini.google.com/app":
                page.url = "https://gemini.google.com/app/new-session-1"

        async def fill(self, text: str) -> None:
            typed_prompts.append((page.url, text))

        async def press(self, _key: str) -> None:
            return None

        async def inner_text(self) -> str:
            return ""

        async def count(self) -> int:
            return 1 if self._visible else 0

        def nth(self, _i: int):
            return self

    class _FakeKeyboard:
        async def insert_text(self, text: str) -> None:
            typed_prompts.append((page.url, text))

    class _FakePage:
        url = "https://gemini.google.com/app"
        _gmd_tz_override = "UTC"
        keyboard = _FakeKeyboard()

        def on(self, _evt: str, _fn) -> None:
            return None

        def remove_listener(self, _evt: str, _fn) -> None:
            return None

        async def goto(self, url: str, **_kw) -> None:
            goto_urls.append(url)
            self.url = url

        def locator(self, sel: str):
            is_ctrl = "contenteditable" in sel or "textarea" in sel or "send" in sel.lower() or "stop" in sel.lower()
            return _FakeLoc(sel, visible=is_ctrl)

        async def bring_to_front(self) -> None:
            return None

    page = _FakePage()

    class _FakeBrowser:
        contexts = [types.SimpleNamespace(pages=[page])]

        async def close(self) -> None:
            return None

    class _FakePW:
        chromium = types.SimpleNamespace(
            executable_path="/usr/bin/chrome",
            connect_over_cdp=lambda _ws: asyncio.sleep(0, result=_FakeBrowser()),
        )

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    monkeypatch.setitem(
        __import__("sys").modules,
        "playwright.async_api",
        types.SimpleNamespace(async_playwright=lambda: _FakePW()),
    )

    async def _fake_read_new(p, _sels, _before):
        if p.url == "https://gemini.google.com/app/old-session-99":
            return "Older completed response from another session"
        return None

    monkeypatch.setattr(backend_mod, "read_new_response", _fake_read_new)

    # 1. User switches tab to older idle session while new session is running; MCP finishes cleanly.
    polls = {"n": 0}

    def _on_poll():
        polls["n"] += 1
        if polls["n"] == 2:
            # User switches to an older session right after new-session-1 is locked
            page.url = "https://gemini.google.com/app/old-session-99"
        if polls["n"] >= 6:
            return backend_mod.AskResponse(response="MCP done", model=None, chat_url="")
        return None

    res = asyncio.run(
        be.ask(
            prompt="initial task prompt",
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:1080",
            timezone="UTC",
            model=None,
            chat_url=None,
            timeout_s=0.5,
            poll_interval_ms=10,
            settle_ms=10,
            headed=True,
            max_concurrency=1,
            on_poll=_on_poll,
            on_chat_url=notified_urls.append,
            nudge_prompt="Please call @Gembridge gmd__report_task_done for task_id '19e55f8b44ce56cd' now.",
            nudge_wait_s=0.2,
        )
    )
    assert res.response == "MCP done"
    assert res.chat_url == "https://gemini.google.com/app/new-session-1"
    assert notified_urls == ["https://gemini.google.com/app/new-session-1"]
    assert all("report_task_done" not in txt for _, txt in typed_prompts)

    # 2. If the task times out while the user is still viewing the older session,
    #    reload recovery targets the locked new session (never the older session),
    #    and stop_button is not clicked on the older session.
    typed_prompts.clear()
    stop_clicks.clear()
    goto_urls.clear()
    page.url = "https://gemini.google.com/app"

    async def _stay_on_old(url: str, **_kw) -> None:
        goto_urls.append(url)
        # Simulate reload failing to switch away from the older session
        page.url = "https://gemini.google.com/app/old-session-99"

    monkeypatch.setattr(page, "goto", _stay_on_old)
    t_polls = {"n": 0}

    def _on_poll_timeout():
        t_polls["n"] += 1
        if t_polls["n"] == 2:
            page.url = "https://gemini.google.com/app/old-session-99"
        return None

    with pytest.raises(GemdelegateError) as exc_to:
        asyncio.run(
            be.ask(
                prompt="initial task prompt",
                profile_dir=tmp_path,
                proxy_url="socks5://127.0.0.1:1080",
                timezone="UTC",
                model=None,
                chat_url=None,
                timeout_s=0.06,
                poll_interval_ms=10,
                settle_ms=10,
                headed=True,
                max_concurrency=1,
                on_poll=_on_poll_timeout,
                nudge_prompt="Please call @Gembridge gmd__report_task_done",
                nudge_wait_s=0.05,
            )
        )
    assert exc_to.value.code == "RESPONSE_TIMEOUT"
    assert goto_urls == ["https://gemini.google.com/app/new-session-1"]
    assert stop_clicks == []
    assert all("report_task_done" not in txt for _, txt in typed_prompts)


def test_submit_prompt_js_and_enter_fallback_on_noop_send_click() -> None:
    import gemdelegate.backend as backend_mod

    be = backend_mod.PlaywrightBackend()

    class _Composer:
        def __init__(self, text: str) -> None:
            self.text = text
            self.pressed: list[str] = []

        async def inner_text(self) -> str:
            return self.text

        async def press(self, key: str) -> None:
            self.pressed.append(key)
            self.text = ""

    class _SendBtn:
        def __init__(self, comp: _Composer, *, clear_on_js: bool) -> None:
            self.comp = comp
            self.clear_on_js = clear_on_js
            self.calls: list[str] = []

        async def is_visible(self) -> bool:
            return True

        async def is_enabled(self, *, timeout: int | None = None) -> bool:
            return True

        async def click(self, *, timeout: int = 5000, force: bool = False) -> None:
            self.calls.append(f"click(force={force})")

        async def evaluate(self, script: str, *, timeout: int | None = None) -> None:
            self.calls.append(f"eval({script})")
            if self.clear_on_js:
                self.comp.text = ""

    # 1. No-op click -> JS el.click() clears composer (no Enter needed)
    comp1 = _Composer("hello world")
    btn1 = _SendBtn(comp1, clear_on_js=True)
    asyncio.run(be._submit_prompt(comp1, btn1, "hello world"))
    assert btn1.calls == ["click(force=False)", "eval(el => el.click())"]
    assert comp1.pressed == []

    # 2. Both click and JS click leave text -> falls back to Enter
    comp2 = _Composer("hello world")
    btn2 = _SendBtn(comp2, clear_on_js=False)
    asyncio.run(be._submit_prompt(comp2, btn2, "hello world"))
    assert btn2.calls == ["click(force=False)", "eval(el => el.click())"]
    assert comp2.pressed == ["Enter"]

    # 3. CRLF in expected_text still matches Chromium LF-normalized inner_text()
    comp3 = _Composer("line1\nline2")
    btn3 = _SendBtn(comp3, clear_on_js=True)
    asyncio.run(be._submit_prompt(comp3, btn3, "line1\r\nline2\r\n"))
    assert btn3.calls == ["click(force=False)", "eval(el => el.click())"]
    assert comp3.pressed == []


def test_select_model_js_fallback_and_dump_dom_on_gate_mismatch(monkeypatch, tmp_path: Path, capsys) -> None:
    import os
    import types

    import gemdelegate.backend as backend_mod
    from gemdelegate.browser_cdp import compute_launch_flags_hash, ensure_cdp_browser
    from gemdelegate.locking import BrowserMetadata, ensure_profile_dir, write_browser_metadata

    # 1. ensure_cdp_browser warns on stderr when reusing a live browser with stale launch flags
    pdir = tmp_path / "stale_prof"
    ensure_profile_dir(pdir)
    write_browser_metadata(
        pdir,
        BrowserMetadata(
            pid=os.getpid(),
            ws_url="ws://127.0.0.1:9222/devtools/browser/1",
            proxy_url="socks5://127.0.0.1:1080",
            timezone="UTC",
            headed=True,
            launch_flags_hash="",
        ),
    )
    monkeypatch.setattr("gemdelegate.browser_cdp.is_cdp_endpoint_alive", lambda _ws: True)
    reused = ensure_cdp_browser(
        pdir,
        proxy_url="socks5://127.0.0.1:1080",
        timezone="UTC",
        headed=True,
        browser_binary="/usr/bin/chrome",
        extra_args=[],
        profile_name="work",
    )
    assert reused.pid == os.getpid()
    err_out = capsys.readouterr().err
    assert "older launch flags" in err_out
    assert "--profile work" in err_out
    assert compute_launch_flags_hash(extra_args=["--foo"]) != compute_launch_flags_hash(extra_args=[])

    # 2. _select_model retries picker button and chosen item with JS el.click() when click is a no-op
    be = backend_mod.PlaywrightBackend()
    state = {"menu_open": False, "label": "Gemini Flash"}

    class _PickerBtn:
        def __init__(self) -> None:
            self.evals = 0

        async def is_visible(self) -> bool:
            return True

        async def is_enabled(self, *, timeout: int | None = None) -> bool:
            return True

        async def inner_text(self) -> str:
            return str(state["label"])

        async def click(self, **_kw: Any) -> None:
            return None  # no-op

        async def evaluate(self, _script: str, *, timeout: int | None = None) -> None:
            self.evals += 1
            state["menu_open"] = True

    class _OptionItem:
        def __init__(self) -> None:
            self.evals = 0

        async def is_visible(self) -> bool:
            return bool(state["menu_open"])

        async def is_enabled(self, *, timeout: int | None = None) -> bool:
            return True

        async def inner_text(self) -> str:
            return "Gemini 2.5 Pro"

        async def click(self, **_kw: Any) -> None:
            return None  # no-op

        async def evaluate(self, _script: str, *, timeout: int | None = None) -> None:
            self.evals += 1
            state["label"] = "Gemini 2.5 Pro"

    picker_btn = _PickerBtn()
    opt_item = _OptionItem()

    class _OptList:
        def __init__(self, items: list[_OptionItem]) -> None:
            self._items = items

        async def count(self) -> int:
            return len(self._items) if state["menu_open"] else 0

        def nth(self, idx: int) -> _OptionItem:
            return self._items[idx]

    class _ModelPage:
        def locator(self, sel: str) -> _OptList:
            return _OptList([opt_item] if sel == be.selectors.model_option[0] else [])

    async def _fv_model(_page: Any, sels: tuple[str, ...], timeout_ms: int = 3000) -> Any:
        if sels == be.selectors.model_picker_button:
            return picker_btn
        if sels == be.selectors.model_option:
            return opt_item if state["menu_open"] else None
        return None

    monkeypatch.setattr(be, "_first_visible", _fv_model)
    asyncio.run(be._select_model(_ModelPage(), "2.5 Pro", verify_timeout_s=0.02, verify_poll_s=0.005))
    assert picker_btn.evals == 1
    assert opt_item.evals == 1

    # 3. GATE_MISMATCH triggers --dump-dom in PlaywrightBackend.ask()
    be2 = backend_mod.PlaywrightBackend()
    dumped: list[Path] = []

    async def _fake_dump(_page: Any, dest: Path) -> Path:
        dumped.append(dest)
        return dest / "dom.html"

    class _GatePage:
        url = "https://gemini.google.com/app"
        _gmd_tz_override = "UTC"

        async def evaluate(self, _script: str) -> str:
            return "hidden"

        async def goto(self, *_a: Any, **_kw: Any) -> None:
            return None

    gate_page = _GatePage()

    class _FakeBrowser:
        contexts = [types.SimpleNamespace(pages=[gate_page])]

        async def close(self) -> None:
            return None

    class _FakePW:
        chromium = types.SimpleNamespace(
            executable_path="/usr/bin/chrome",
            connect_over_cdp=lambda _ws: asyncio.sleep(0, result=_FakeBrowser()),
        )

        async def __aenter__(self) -> _FakePW:
            return self

        async def __aexit__(self, *args: object) -> bool:
            return False

    monkeypatch.setitem(
        __import__("sys").modules,
        "playwright.async_api",
        types.SimpleNamespace(async_playwright=lambda: _FakePW()),
    )
    monkeypatch.setattr(backend_mod, "resolve_browser_binary", lambda *_a, **_kw: "/usr/bin/chrome")
    monkeypatch.setattr(
        backend_mod,
        "ensure_cdp_browser",
        lambda *_a, **_kw: BrowserMetadata(
            pid=9999,
            ws_url="ws://127.0.0.1:9222/devtools/browser/1",
            proxy_url="socks5://127.0.0.1:1080",
            timezone="UTC",
            headed=True,
        ),
    )

    async def _noop(*_a: Any, **_kw: Any) -> None:
        return None

    async def _false(*_a: Any, **_kw: Any) -> bool:
        return False

    async def _raise_gate(*_a: Any, **_kw: Any) -> bool:
        raise GemdelegateError("GATE_MISMATCH", "toggle failed", "")

    monkeypatch.setattr(be2, "_check_page_state", _noop)
    monkeypatch.setattr(be2, "_verify_page_identity", _noop)
    monkeypatch.setattr(be2, "_handle_known_or_unknown_dialogs", _false)
    monkeypatch.setattr(be2, "_first_visible", lambda *_a, **_kw: asyncio.sleep(0, result=object()))
    monkeypatch.setattr(backend_mod, "ensure_ui_mode", _raise_gate)
    monkeypatch.setattr(backend_mod, "dump_page_dom", _fake_dump)

    dump_dir = tmp_path / "gate_dump"
    with pytest.raises(GemdelegateError) as exc_gate:
        asyncio.run(
            be2.ask(
                prompt="hi",
                profile_dir=tmp_path,
                proxy_url="socks5://127.0.0.1:1080",
                timezone="UTC",
                model=None,
                chat_url=None,
                timeout_s=1.0,
                poll_interval_ms=10,
                settle_ms=10,
                headed=True,
                max_concurrency=1,
                dump_dom_dir=dump_dir,
            )
        )
    assert exc_gate.value.code == "GATE_MISMATCH"
    assert dumped == [dump_dir]


def test_wayland_x11_fallback_args_and_stale_flag_detection(monkeypatch) -> None:
    from gemdelegate.browser_cdp import compute_launch_flags_hash, has_stale_launch_flags
    from gemdelegate.locking import BrowserMetadata

    monkeypatch.setattr("gemdelegate.browser_cdp.sys.platform", "linux")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")

    cdp_args = build_chromium_args("socks5://localhost:20170", remote_debugging_port=0, headed=True)
    assert "--ozone-platform=x11" in cdp_args

    # Headless, standalone login, and explicit user ozone override do not inject --ozone-platform=x11.
    assert "--ozone-platform=x11" not in build_chromium_args(
        "socks5://localhost:20170", remote_debugging_port=0, headed=False
    )
    assert "--ozone-platform=x11" not in build_chromium_args(
        "socks5://localhost:20170", remote_debugging_port=None, headed=True
    )
    override_args = build_chromium_args(
        "socks5://localhost:20170",
        extra_args=["--ozone-platform=wayland"],
        remote_debugging_port=0,
        headed=True,
    )
    assert "--ozone-platform=x11" not in override_args
    assert "--ozone-platform=wayland" in override_args

    # Hash includes the XWayland flag for headed browsers, so pre-fix native-Wayland Chrome is flagged stale.
    old_hash = compute_launch_flags_hash(headed=False)
    new_hash = compute_launch_flags_hash(headed=True)
    assert old_hash != new_hash
    stale_meta = BrowserMetadata(
        pid=1234,
        ws_url="ws://127.0.0.1:9222/devtools/browser/1",
        proxy_url="socks5://localhost:20170",
        timezone="UTC",
        headed=True,
        launch_flags_hash=old_hash,
    )
    assert has_stale_launch_flags(stale_meta) is True

    # Pure Wayland without DISPLAY (no XWayland) or native X11 without WAYLAND_DISPLAY omits the flag.
    monkeypatch.delenv("DISPLAY", raising=False)
    assert "--ozone-platform=x11" not in build_chromium_args(
        "socks5://localhost:20170", remote_debugging_port=0, headed=True
    )
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    assert "--ozone-platform=x11" not in build_chromium_args(
        "socks5://localhost:20170", remote_debugging_port=0, headed=True
    )


def test_headless_window_size_args_and_stale_flag_detection() -> None:
    from gemdelegate.browser_cdp import compute_launch_flags_hash, has_stale_launch_flags
    from gemdelegate.locking import BrowserMetadata

    headless_args = build_chromium_args("socks5://localhost:20170", remote_debugging_port=0, headed=False)
    assert "--window-size=1440,900" in headless_args

    headed_args = build_chromium_args("socks5://localhost:20170", remote_debugging_port=0, headed=True)
    assert "--window-size=1440,900" not in headed_args

    override_args = build_chromium_args(
        "socks5://localhost:20170",
        extra_args=["--window-size=1280,800"],
        remote_debugging_port=0,
        headed=False,
    )
    assert "--window-size=1440,900" not in override_args
    assert "--window-size=1280,800" in override_args

    headless_hash = compute_launch_flags_hash(headed=False)
    override_hash = compute_launch_flags_hash(extra_args=["--window-size=1280,800"], headed=False)
    assert headless_hash != override_hash

    stale_meta = BrowserMetadata(
        pid=1234,
        ws_url="ws://127.0.0.1:9222/devtools/browser/1",
        proxy_url="socks5://localhost:20170",
        timezone="UTC",
        headed=False,
        launch_flags_hash="",
    )
    assert has_stale_launch_flags(stale_meta) is True


def test_select_model_missing_picker_includes_ui_diagnostics(monkeypatch, tmp_path: Path) -> None:
    import json

    from gemdelegate.backend import PlaywrightBackend
    from gemdelegate.dom_inspect import write_failure_diagnostic

    be = PlaywrightBackend()

    class _DiagPage:
        url = "https://gemini.google.com/app?foo=secret"

        async def evaluate(self, script: str) -> Any:
            if "visibilityState" in script:
                return "visible"
            if "requestAnimationFrame" in script:
                return False
            if "bard-mode-switcher" in script:
                return {"hosts": {"bard-mode-switcher": False}, "input_area_ready": True}
            return {
                "custom_tags": ["INPUT-AREA-V2", "CHAT-SPARK-TOGGLE"],
                "input_area_class": "input-area is-zero-state children-ready",
                "visible_buttons": [
                    {
                        "data_test_id": "",
                        "aria_label": "Google Account: Jane Doe (jane@example.com)",
                        "text": "Task",
                    }
                ],
            }

    async def _never_found(_page: Any, _sels: tuple[str, ...], timeout_ms: int = 3000) -> None:
        return None

    monkeypatch.setattr(be, "_first_visible", _never_found)
    page = _DiagPage()
    with pytest.raises(GemdelegateError) as exc_info:
        asyncio.run(be._select_model(page, "Neon"))
    assert exc_info.value.code == "GATE_MISMATCH"
    assert "url=https://gemini.google.com/app" in exc_info.value.message
    assert "secret" not in exc_info.value.message
    assert "visibility=visible" in exc_info.value.message
    assert "raf=stalled" in exc_info.value.message
    assert "hosts=bard-mode-switcher:missing" in exc_info.value.message
    assert "input_area_ready=true" in exc_info.value.message
    assert "gmd browser stop" in exc_info.value.hint

    # Ring-buffered failure diagnostic redacts emails/account labels and prunes older files.
    diag_dir = tmp_path / "diagnostics"
    paths = [
        asyncio.run(
            write_failure_diagnostic(
                page,
                error_code="GATE_MISMATCH",
                error_message="failed for jane@example.com",
                directory=diag_dir,
                keep_last=2,
            )
        )
        for _ in range(3)
    ]
    assert all(p is not None and p.exists() for p in paths[-2:])
    assert len(list(diag_dir.glob("diag-*.json"))) == 2
    latest = paths[-1]
    assert latest is not None
    payload = json.loads(latest.read_text(encoding="utf-8"))
    assert payload["raf_active"] is False
    assert payload["url"] == "https://gemini.google.com/app"
    assert "jane@example.com" not in json.dumps(payload)
    assert payload["custom_tags"] == ["INPUT-AREA-V2", "CHAT-SPARK-TOGGLE"]


def test_probe_cdp_endpoint_and_detect_ozone_platform(monkeypatch, tmp_path: Path) -> None:
    from gemdelegate.browser_cdp import (
        detect_process_ozone_platform,
        probe_cdp_browser_version,
        probe_cdp_endpoint,
    )

    calls: list[int] = []

    def _fake_version_info(port: int, timeout_s: float = 1.0) -> dict[str, Any]:
        calls.append(port)
        return {
            "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/abc",
            "Browser": "Chrome/159.0.0.0",
        }

    monkeypatch.setattr("gemdelegate.browser_cdp.probe_cdp_version_info", _fake_version_info)
    alive, version = probe_cdp_endpoint("ws://127.0.0.1:9222/devtools/browser/abc")
    assert (alive, version) == (True, "Chrome/159.0.0.0")
    assert probe_cdp_browser_version("ws://localhost:9222/devtools/browser/abc") == "Chrome/159.0.0.0"
    assert calls == [9222, 9222]

    # Non-loopback, missing port, or malformed URLs are rejected without network calls.
    assert probe_cdp_endpoint("ws://example.com:9222/devtools/browser/abc") == (False, "")
    assert probe_cdp_endpoint("ws://127.0.0.1/devtools/browser/abc") == (False, "")
    assert probe_cdp_endpoint("http://[::1:9222") == (False, "")

    def _boom(_port: int, timeout_s: float = 1.0) -> dict[str, Any]:
        raise OSError("connection refused")

    monkeypatch.setattr("gemdelegate.browser_cdp.probe_cdp_version_info", _boom)
    assert probe_cdp_endpoint("ws://127.0.0.1:9222/devtools/browser/abc") == (False, "")

    # detect_process_ozone_platform parses equals/space forms, last-flag-wins, hints, and trailing NULs.
    cmdline_file = tmp_path / "cmdline"
    real_path = Path

    def _fake_path(arg: str) -> Path:
        if arg == "/proc/4242/cmdline":
            return cmdline_file
        return real_path(arg)

    monkeypatch.setattr("gemdelegate.browser_cdp.sys.platform", "linux")
    monkeypatch.setattr("gemdelegate.browser_cdp.Path", _fake_path)

    cmdline_file.write_bytes(b"/usr/bin/chrome\x00--ozone-platform=wayland\x00--ozone-platform=x11\x00")
    assert detect_process_ozone_platform(4242) == "x11"

    cmdline_file.write_bytes(b"/usr/bin/chrome\x00--ozone-platform\x00wayland\x00")
    assert detect_process_ozone_platform(4242) == "wayland"

    cmdline_file.write_bytes(b"/usr/bin/chrome\x00--ozone-platform-hint=auto\x00")
    assert detect_process_ozone_platform(4242) == "hint:auto"

    cmdline_file.write_bytes(b"/usr/bin/chrome\x00--ozone-platform\x00")
    assert detect_process_ozone_platform(4242) == "default"

    cmdline_file.write_bytes(b"/usr/bin/chrome\x00--no-first-run\x00")
    assert detect_process_ozone_platform(4242) == "default"

    cmdline_file.unlink()
    assert detect_process_ozone_platform(4242) == ""
    assert detect_process_ozone_platform(0) == ""

    monkeypatch.setattr("gemdelegate.browser_cdp.sys.platform", "darwin")
    assert detect_process_ozone_platform(4242) == ""


def test_browser_status_json_includes_runtime_info_and_guards_dead_cdp(monkeypatch, make_profile) -> None:
    import json
    import os

    from typer.testing import CliRunner

    from gemdelegate.cli import app
    from gemdelegate.locking import BrowserMetadata, write_browser_metadata

    _, pdir = make_profile("work")
    pdir.mkdir(parents=True, exist_ok=True)
    os.chmod(pdir, 0o700)
    write_browser_metadata(
        pdir,
        BrowserMetadata(
            pid=os.getpid(),
            ws_url="ws://127.0.0.1:9222/devtools/browser/1",
            proxy_url="socks5://localhost:20170",
            timezone="UTC",
            headed=True,
            launch_flags_hash="abc",
        ),
    )

    probe_calls = 0

    def _alive_probe(_ws: str) -> tuple[bool, str]:
        nonlocal probe_calls
        probe_calls += 1
        return True, "Chrome/159.0.0.0"

    monkeypatch.setattr("gemdelegate.cli_browser.probe_cdp_endpoint", _alive_probe)
    monkeypatch.setattr("gemdelegate.cli_browser.detect_process_ozone_platform", lambda _pid: "x11")

    runner = CliRunner()
    res = runner.invoke(app, ["browser", "status", "--json"])
    assert res.exit_code == 0, res.output
    rows = json.loads(res.output)
    assert probe_calls == 1
    assert rows[0]["cdp_alive"] is True
    assert rows[0]["chrome_version"] == "Chrome/159.0.0.0"
    assert rows[0]["ozone_platform"] == "x11"

    # When CDP is not alive, ozone_platform must not inspect a potentially reused PID.
    ozone_called = False

    def _unexpected_ozone(_pid: int) -> str:
        nonlocal ozone_called
        ozone_called = True
        return "default"

    monkeypatch.setattr("gemdelegate.cli_browser.probe_cdp_endpoint", lambda _ws: (False, ""))
    monkeypatch.setattr("gemdelegate.cli_browser.detect_process_ozone_platform", _unexpected_ozone)

    res_dead = runner.invoke(app, ["browser", "status", "--json"])
    assert res_dead.exit_code == 0, res_dead.output
    rows_dead = json.loads(res_dead.output)
    assert ozone_called is False
    assert rows_dead[0]["cdp_alive"] is False
    assert rows_dead[0]["chrome_version"] == ""
    assert rows_dead[0]["ozone_platform"] == ""


def test_diagnostic_redaction_and_raf_timeout_guard() -> None:
    from gemdelegate.dom_extract import probe_raf_active
    from gemdelegate.dom_inspect import _redact_diagnostic_text, _redact_diagnostic_url

    assert "Jean Dupont" not in _redact_diagnostic_text("Compte Google: Jean Dupont (jean@example.com)")
    assert "secret_token" not in _redact_diagnostic_text("Authorization: Bearer secret_token")
    redacted_url = _redact_diagnostic_url(
        "https://alice:pw123@gemini.google.com/app/tok_1234567890abcdef1234567890abcdef?k=v"
    )
    assert "alice" not in redacted_url
    assert "pw123" not in redacted_url
    assert "k=v" not in redacted_url
    assert "tok_1234567890abcdef1234567890abcdef" not in redacted_url

    class _HungPage:
        async def evaluate(self, _script: str) -> Any:
            await asyncio.sleep(5.0)
            return True

    assert asyncio.run(probe_raf_active(_HungPage(), timeout_ms=50)) is None


def test_ensure_cdp_browser_auto_restarts_idle_stale_and_warns_keyring(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    from gemdelegate.browser_cdp import ensure_cdp_browser, has_missing_keyring_env
    from gemdelegate.locking import BrowserMetadata, ensure_profile_dir, write_browser_metadata

    monkeypatch.setattr("gemdelegate.browser_cdp.sys.platform", "linux")
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    assert has_missing_keyring_env("auto") is True
    assert has_missing_keyring_env("basic") is False
    assert has_missing_keyring_env("auto", env={"DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus"}) is False

    pdir = tmp_path / "stale_idle"
    ensure_profile_dir(pdir)
    stale_pid = 999999
    write_browser_metadata(
        pdir,
        BrowserMetadata(
            pid=stale_pid,
            ws_url="ws://127.0.0.1:9222/devtools/browser/1",
            proxy_url="socks5://127.0.0.1:1080",
            timezone="UTC",
            headed=False,
            launch_flags_hash="",
        ),
    )
    stopped: list[int] = []
    spawned: list[bool] = []

    def _fake_spawn(*_args: Any, **_kwargs: Any) -> BrowserMetadata:
        spawned.append(True)
        return BrowserMetadata(
            pid=888888,
            ws_url="ws://127.0.0.1:9223/devtools/browser/2",
            proxy_url="socks5://127.0.0.1:1080",
            timezone="UTC",
            headed=False,
            launch_flags_hash="fresh",
        )

    monkeypatch.setattr("gemdelegate.locking.is_pid_alive", lambda _pid: True)
    monkeypatch.setattr("gemdelegate.browser_cdp.is_cdp_endpoint_alive", lambda _ws: True)
    monkeypatch.setattr("gemdelegate.browser_cdp.active_slot_count", lambda _p, _m: 1)
    monkeypatch.setattr("gemdelegate.browser_cdp.stop_browser_process", lambda pid: stopped.append(pid))
    monkeypatch.setattr("gemdelegate.browser_cdp.spawn_cdp_browser", _fake_spawn)
    monkeypatch.setattr("gemdelegate.browser_cdp._default_linux_dbus_address", lambda: None)

    meta = ensure_cdp_browser(
        pdir,
        proxy_url="socks5://127.0.0.1:1080",
        timezone="UTC",
        headed=False,
        browser_binary="/usr/bin/chrome",
        extra_args=[],
        password_store="auto",
        profile_name="work",
    )
    assert meta.pid == 888888
    assert stopped == [stale_pid]
    assert spawned == [True]
    err = capsys.readouterr().err
    assert "restarting idle managed Chrome" in err
    assert "DBUS_SESSION_BUS_ADDRESS" in err

    # Non-slot-holding caller (expected_self_slots=0, e.g. `gmd doctor`) must NOT kill an active task's browser
    write_browser_metadata(
        pdir,
        BrowserMetadata(
            pid=stale_pid,
            ws_url="ws://127.0.0.1:9222/devtools/browser/1",
            proxy_url="socks5://127.0.0.1:1080",
            timezone="UTC",
            headed=False,
            launch_flags_hash="",
        ),
    )
    stopped.clear()
    spawned.clear()
    meta_busy = ensure_cdp_browser(
        pdir,
        proxy_url="socks5://127.0.0.1:1080",
        timezone="UTC",
        headed=False,
        browser_binary="/usr/bin/chrome",
        extra_args=[],
        password_store="auto",
        profile_name="work",
        expected_self_slots=0,
    )
    assert meta_busy.pid == stale_pid
    assert stopped == []
    assert spawned == []


def test_ensure_headless_desktop_viewport() -> None:
    from gemdelegate.backend import PlaywrightBackend

    be = PlaywrightBackend()

    class _FakePage:
        def __init__(self, viewport_size: dict[str, int] | None, inner_width: int = 800) -> None:
            self.url = "about:blank"
            self.viewport_size = viewport_size
            self._inner_width = inner_width
            self.set_calls: list[dict[str, int]] = []

        async def evaluate(self, _script: str) -> int:
            return self._inner_width

        async def set_viewport_size(self, size: dict[str, int]) -> None:
            self.set_calls.append(size)
            self.viewport_size = size

    narrow = _FakePage({"width": 800, "height": 600})
    asyncio.run(be._ensure_headless_desktop_viewport(narrow, headed=False))
    assert narrow.set_calls == [{"width": 1440, "height": 900}]

    headed_narrow = _FakePage({"width": 800, "height": 600})
    asyncio.run(be._ensure_headless_desktop_viewport(headed_narrow, headed=True))
    assert headed_narrow.set_calls == []

    # CDP-connected pages have viewport_size=None; respect custom --window-size when innerWidth >= 1024
    cdp_wide = _FakePage(None, inner_width=1280)
    asyncio.run(be._ensure_headless_desktop_viewport(cdp_wide, headed=False))
    assert cdp_wide.set_calls == []

    cdp_narrow = _FakePage(None, inner_width=800)
    asyncio.run(be._ensure_headless_desktop_viewport(cdp_narrow, headed=False))
    assert cdp_narrow.set_calls == [{"width": 1440, "height": 900}]


def test_write_failure_diagnostic_enriches_viewport_probes_stderr_and_screenshot(tmp_path: Path) -> None:
    import json

    from gemdelegate.dom_inspect import write_failure_diagnostic

    pdir = tmp_path / "profile"
    pdir.mkdir()
    (pdir / "browser-stderr.log").write_text(
        "line 1\nERROR: cookie decrypt failed for user@example.com\n", encoding="utf-8"
    )

    class _FakeLoc:
        def __init__(self, cnt: int, vis: bool) -> None:
            self._cnt = cnt
            self._vis = vis
            self.first = self

        async def count(self) -> int:
            return self._cnt

        async def is_visible(self) -> bool:
            return self._vis

    class _RichPage:
        url = "https://gemini.google.com/app?secret=1"

        async def evaluate(self, script: str) -> Any:
            if "visibilityState" in script:
                return "visible"
            if "requestAnimationFrame" in script:
                return True
            return {
                "title": "Google Gemini",
                "viewport": {
                    "inner_width": 800,
                    "inner_height": 600,
                    "outer_width": 800,
                    "outer_height": 600,
                    "dpr": 1,
                },
                "sign_in_link_visible": True,
                "custom_tags": ["INPUT-AREA-V2"],
                "input_area_class": "input-area is-mobile",
                "visible_buttons": [],
            }

        def locator(self, sel: str) -> _FakeLoc:
            return _FakeLoc(1, True) if "mode" in sel else _FakeLoc(0, False)

        async def screenshot(self, *, full_page: bool = False, timeout: int = 5000) -> bytes:
            return b"\x89PNG\r\n\x1a\n"

    diag_dir = tmp_path / "diag"
    out = asyncio.run(
        write_failure_diagnostic(
            _RichPage(),
            error_code="ACCOUNT_MISMATCH",
            error_message="could not detect signed-in account",
            directory=diag_dir,
            profile_dir=pdir,
            probe_selectors={"picker": ("button[data-test-id='none']", "button[aria-label*='mode']")},
            extra={
                "headed": False,
                "stale_flags": True,
                "last_seen_picker": {
                    "inner_text": "GeminiNeon",
                    "aria_label": "Open mode picker, currently Gemini Neon",
                    "bad_obj": object(),
                    "nested_pii": ["secret@example.com"],
                },
            },
        )
    )
    assert out is not None and out.exists()
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["viewport"]["inner_width"] == 800
    assert data["sign_in_link_visible"] is True
    assert data["selector_probes"]["picker"][0] == {
        "selector": "button[data-test-id='none']",
        "count": 0,
        "visible": False,
    }
    assert data["selector_probes"]["picker"][1] == {
        "selector": "button[aria-label*='mode']",
        "count": 1,
        "visible": True,
    }
    assert len(data["browser_stderr_tail"]) == 2
    assert all("user@example.com" not in ln for ln in data["browser_stderr_tail"])
    assert data["screenshot_path"].endswith(".png") and Path(data["screenshot_path"]).exists()
    assert data["context"]["headed"] is False
    assert data["context"]["last_seen_picker"]["inner_text"] == "GeminiNeon"
    assert "bad_obj" not in data["context"]["last_seen_picker"]
    assert data["context"]["last_seen_picker"]["nested_pii"] == ["[email]"]


def test_wait_for_page_identity_polls_cold_hydration_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from gemdelegate.backend import PlaywrightBackend
    from gemdelegate.safety import hash_email, write_identity_marker

    write_identity_marker(tmp_path, "side@example.com")
    sleeps: list[float] = []

    async def _fast_sleep(delay: float) -> None:
        sleeps.append(delay)

    be = PlaywrightBackend(sleep_fn=_fast_sleep)

    class _HydratingPage:
        url = "https://gemini.google.com/app"

        def locator(self, _sel: str) -> Any:
            class _Loc:
                first = property(lambda self: self)

                async def is_visible(self) -> bool:
                    return False

            return _Loc()

    # 1. Account email appears on 3rd poll -> succeeds without raising ACCOUNT_MISMATCH
    calls = 0

    async def _extract_delayed(_page: Any) -> list[str]:
        nonlocal calls
        calls += 1
        return [] if calls < 3 else ["side@example.com"]

    monkeypatch.setattr(be, "_extract_account_emails", _extract_delayed)
    assert (
        asyncio.run(be._wait_for_page_identity(_HydratingPage(), tmp_path, timeout_s=2.0, poll_interval_s=0.05))
        == "side@example.com"
    )
    assert calls == 3 and len(sleeps) == 2

    # 2. Wrong account detected -> fails closed immediately with 0 sleeps
    sleeps.clear()

    async def _extract_wrong(_page: Any) -> list[str]:
        return ["other@example.com"]

    monkeypatch.setattr(be, "_extract_account_emails", _extract_wrong)
    with pytest.raises(GemdelegateError) as exc_wrong:
        asyncio.run(be._wait_for_page_identity(_HydratingPage(), tmp_path, timeout_s=2.0, poll_interval_s=0.05))
    assert exc_wrong.value.code == "ACCOUNT_MISMATCH"
    assert "does not match" in exc_wrong.value.message
    assert sleeps == []

    # 3. Forbidden account detected -> fails closed immediately
    forbidden = [hash_email("side@example.com")]

    async def _extract_side(_page: Any) -> list[str]:
        return ["side@example.com"]

    monkeypatch.setattr(be, "_extract_account_emails", _extract_side)
    with pytest.raises(GemdelegateError) as exc_forb:
        asyncio.run(
            be._wait_for_page_identity(_HydratingPage(), tmp_path, forbidden, timeout_s=2.0, poll_interval_s=0.05)
        )
    assert exc_forb.value.code == "ACCOUNT_MISMATCH"
    assert "forbidden" in exc_forb.value.message
    assert sleeps == []

    # 4. Missing identity marker -> fails closed immediately
    empty_dir = tmp_path / "no_marker"
    empty_dir.mkdir()
    with pytest.raises(GemdelegateError) as exc_nomarker:
        asyncio.run(be._wait_for_page_identity(_HydratingPage(), empty_dir, timeout_s=2.0, poll_interval_s=0.05))
    assert exc_nomarker.value.code == "ACCOUNT_MISMATCH"
    assert "no identity marker" in exc_nomarker.value.message
    assert sleeps == []

    # 5. Redirect to accounts.google.com while waiting -> fails fast with LOGIN_REQUIRED
    async def _extract_empty(_page: Any) -> list[str]:
        return []

    monkeypatch.setattr(be, "_extract_account_emails", _extract_empty)
    sign_in_page = _HydratingPage()
    sign_in_page.url = "https://accounts.google.com/v3/signin"
    with pytest.raises(GemdelegateError) as exc_login:
        asyncio.run(be._wait_for_page_identity(sign_in_page, tmp_path, timeout_s=2.0, poll_interval_s=0.05))
    assert exc_login.value.code == "LOGIN_REQUIRED"
    assert sleeps == []

    # 6. HTTP 429 during polling -> fails fast with RATE_LIMITED
    with pytest.raises(GemdelegateError) as exc_429:
        asyncio.run(
            be._wait_for_page_identity(
                _HydratingPage(),
                tmp_path,
                timeout_s=2.0,
                poll_interval_s=0.05,
                http_statuses=[("https://gemini.google.com/app", 429)],
            )
        )
    assert exc_429.value.code == "RATE_LIMITED"
    assert sleeps == []


@pytest.mark.parametrize(
    "failure_kind",
    ["missing_identity", "missing_task_toggle", "missing_model_picker", "goto_ssl_error"],
)
def test_ask_warmup_reloads_and_recovers_from_cold_page_hydration_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure_kind: str
) -> None:
    import sys
    import types

    import gemdelegate.backend as backend_mod
    from gemdelegate.backend import PlaywrightBackend
    from gemdelegate.browser_cdp import BrowserMetadata

    goto_calls: list[str] = []
    responses: list[str] = []

    class _FakeRespLoc:
        def __init__(self, items: list[str]) -> None:
            self._items = items

        async def count(self) -> int:
            return len(self._items)

        def nth(self, idx: int) -> Any:
            text = self._items[idx]

            class _Item:
                async def inner_text(self) -> str:
                    return text

            return _Item()

    class _FakeComposer:
        async def click(self) -> None:
            return None

        async def fill(self, _text: str) -> None:
            return None

        async def press(self, _key: str) -> None:
            responses.append("Recovered reply")

    class _FakePage:
        def __init__(self) -> None:
            self.url = "https://gemini.google.com/app"

        async def goto(self, url: str, **_kw: object) -> None:
            goto_calls.append(url)
            if failure_kind == "goto_ssl_error" and len(goto_calls) == 1:
                raise RuntimeError("Page.goto: net::ERR_CONNECTION_CLOSED")
            self.url = url

        def locator(self, sel: str) -> Any:
            if "message-content" in sel or "model-response" in sel:
                return _FakeRespLoc(responses)
            return _FakeRespLoc([])

        async def close(self) -> None:
            return None

    fake_page = _FakePage()
    if failure_kind == "goto_ssl_error":
        fake_page.url = "about:blank"

    class _FakeBrowser:
        async def close(self) -> None:
            return None

    class _FakeChromium:
        executable_path = "/fake/chrome"

        async def connect_over_cdp(self, _ws: str) -> _FakeBrowser:
            return _FakeBrowser()

    class _FakePW:
        chromium = _FakeChromium()

        async def __aenter__(self) -> _FakePW:
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

    fake_mod = types.ModuleType("playwright.async_api")
    fake_mod.async_playwright = lambda: _FakePW()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_mod)
    monkeypatch.setattr(
        backend_mod,
        "ensure_cdp_browser",
        lambda *_a, **_kw: BrowserMetadata(
            pid=1, ws_url="ws://127.0.0.1:9222/1", proxy_url="socks5://127.0.0.1:1", timezone="UTC"
        ),
    )

    async def _fast_sleep(_d: float) -> None:
        return None

    be = PlaywrightBackend(sleep_fn=_fast_sleep, warmup_reloads=2, warmup_backoff_s=0.0)
    composer = _FakeComposer()
    ident_attempts = 0
    mode_attempts = 0
    model_attempts = 0

    async def _acq(*_a: object, **_kw: object) -> tuple[Any, bool]:
        return fake_page, False

    async def _noop(*_a: object, **_kw: object) -> None:
        return None

    async def _wait_ident(*_a: object, **_kw: object) -> str:
        nonlocal ident_attempts
        ident_attempts += 1
        if failure_kind == "missing_identity" and ident_attempts == 1:
            raise GemdelegateError(
                "ACCOUNT_MISMATCH",
                "could not detect signed-in Google account on the Gemini page",
                "verify login",
            )
        return "side@example.com"

    async def _ensure_mode(*_a: object, **_kw: object) -> bool:
        nonlocal mode_attempts
        mode_attempts += 1
        if failure_kind == "missing_task_toggle" and mode_attempts == 1:
            raise GemdelegateError(
                "GATE_MISMATCH",
                "could not locate Gemini Task mode toggle",
                "verify Task mode",
            )
        return True

    async def _sel_model(*_a: object, **_kw: object) -> None:
        nonlocal model_attempts
        model_attempts += 1
        if failure_kind == "missing_model_picker" and model_attempts == 1:
            raise GemdelegateError(
                "GATE_MISMATCH",
                "could not locate Gemini model picker (url=https://gemini.google.com/app)",
                "check selectors",
            )

    async def _fv(_page: Any, sels: tuple[str, ...], timeout_ms: int = 3000) -> Any:
        if sels == be.selectors.composer:
            return composer
        return None

    async def _any_vis(_page: Any, _sels: tuple[str, ...]) -> bool:
        return False

    monkeypatch.setattr(be, "_acquire_page", _acq)
    monkeypatch.setattr(be, "_check_page_state", _noop)
    monkeypatch.setattr(be, "_wait_for_page_identity", _wait_ident)
    monkeypatch.setattr(be, "_handle_known_or_unknown_dialogs", _noop)
    monkeypatch.setattr(be, "_first_visible", _fv)
    monkeypatch.setattr(be, "_any_visible_now", _any_vis)
    monkeypatch.setattr(be, "_select_model", _sel_model)
    monkeypatch.setattr(backend_mod, "ensure_ui_mode", _ensure_mode)

    ans = asyncio.run(
        be.ask(
            prompt="hello",
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:1",
            timezone="UTC",
            model="Neon" if failure_kind == "missing_model_picker" else None,
            chat_url=None,
            timeout_s=5.0,
            poll_interval_ms=5,
            settle_ms=0,
            headed=True,
            max_concurrency=1,
            page_load_timeout_s=30.0,
        )
    )
    assert ans.response == "Recovered reply"
    expected_gotos = 2 if failure_kind == "goto_ssl_error" else 1
    assert len(goto_calls) == expected_gotos


@pytest.mark.parametrize(
    ("code", "message"),
    [
        ("LOGIN_REQUIRED", "Gemini session is not logged in"),
        ("VERIFICATION_REQUIRED", "Gemini requested human verification"),
        ("RATE_LIMITED", "Gemini returned HTTP 429"),
        ("ACCOUNT_MISMATCH", "signed-in Google account does not match the profile identity marker"),
        ("GATE_MISMATCH", "no selectable model matched ['Pro']"),
    ],
)
def test_ask_warmup_does_not_retry_fatal_or_non_hydration_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, code: str, message: str
) -> None:
    import sys
    import types

    import gemdelegate.backend as backend_mod
    from gemdelegate.backend import PlaywrightBackend
    from gemdelegate.browser_cdp import BrowserMetadata

    goto_calls: list[str] = []

    class _FakePage:
        url = "https://gemini.google.com/app"

        async def goto(self, url: str, **_kw: object) -> None:
            goto_calls.append(url)

        async def close(self) -> None:
            return None

    class _FakeBrowser:
        async def close(self) -> None:
            return None

    class _FakeChromium:
        executable_path = "/fake/chrome"

        async def connect_over_cdp(self, _ws: str) -> _FakeBrowser:
            return _FakeBrowser()

    class _FakePW:
        chromium = _FakeChromium()

        async def __aenter__(self) -> _FakePW:
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

    fake_mod = types.ModuleType("playwright.async_api")
    fake_mod.async_playwright = lambda: _FakePW()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_mod)
    monkeypatch.setattr(
        backend_mod,
        "ensure_cdp_browser",
        lambda *_a, **_kw: BrowserMetadata(
            pid=1, ws_url="ws://127.0.0.1:9222/1", proxy_url="socks5://127.0.0.1:1", timezone="UTC"
        ),
    )

    async def _fast_sleep(_d: float) -> None:
        return None

    be = PlaywrightBackend(sleep_fn=_fast_sleep, warmup_reloads=2, warmup_backoff_s=0.0)
    fake_page = _FakePage()
    attempts = 0

    async def _acq(*_a: object, **_kw: object) -> tuple[Any, bool]:
        return fake_page, False

    async def _fail(*_a: object, **_kw: object) -> None:
        nonlocal attempts
        attempts += 1
        raise GemdelegateError(code, message, "")

    monkeypatch.setattr(be, "_acquire_page", _acq)
    monkeypatch.setattr(be, "_check_page_state", _fail)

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
            )
        )
    assert exc_info.value.code == code
    assert attempts == 1
    assert goto_calls == []


def test_ask_warmup_exhaustion_bare_timeout_and_non_goto_isolation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sys
    import types

    import gemdelegate.backend as backend_mod
    from gemdelegate.backend import PlaywrightBackend, _is_transient_goto_error
    from gemdelegate.browser_cdp import BrowserMetadata

    assert _is_transient_goto_error(TimeoutError()) is True

    goto_timeouts: list[int] = []

    class _FakePage:
        url = "about:blank"

        async def goto(self, _url: str, **kw: object) -> None:
            goto_timeouts.append(int(kw.get("timeout", 0)))  # type: ignore[arg-type]
            raise TimeoutError()

        async def close(self) -> None:
            return None

    class _FakeBrowser:
        async def close(self) -> None:
            return None

    class _FakeChromium:
        executable_path = "/fake/chrome"

        async def connect_over_cdp(self, _ws: str) -> _FakeBrowser:
            return _FakeBrowser()

    class _FakePW:
        chromium = _FakeChromium()

        async def __aenter__(self) -> _FakePW:
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

    fake_mod = types.ModuleType("playwright.async_api")
    fake_mod.async_playwright = lambda: _FakePW()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_mod)
    monkeypatch.setattr(
        backend_mod,
        "ensure_cdp_browser",
        lambda *_a, **_kw: BrowserMetadata(
            pid=1, ws_url="ws://127.0.0.1:9222/1", proxy_url="socks5://127.0.0.1:1", timezone="UTC"
        ),
    )

    async def _fast_sleep(_d: float) -> None:
        return None

    # 1. Bare TimeoutError on page.goto retries up to warmup_reloads then re-raises TimeoutError
    be = PlaywrightBackend(sleep_fn=_fast_sleep, warmup_reloads=2, warmup_backoff_s=0.0)
    fake_page = _FakePage()

    async def _acq(*_a: object, **_kw: object) -> tuple[Any, bool]:
        return fake_page, False

    monkeypatch.setattr(be, "_acquire_page", _acq)

    with pytest.raises(TimeoutError):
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
                page_load_timeout_s=10.0,
            )
        )
    assert len(goto_timeouts) == 3  # initial attempt + 2 reloads

    # 2. Non-goto TimeoutError (e.g. inside _handle_known_or_unknown_dialogs) is NOT misclassified as goto reload
    goto_timeouts.clear()
    fake_page.url = "https://gemini.google.com/app"

    async def _noop(*_a: object, **_kw: object) -> str:
        return "side@example.com"

    async def _boom_dialog(_page: Any) -> bool:
        raise RuntimeError("dialog timeout waiting for inner_text")

    monkeypatch.setattr(be, "_check_page_state", _noop)
    monkeypatch.setattr(be, "_wait_for_page_identity", _noop)
    monkeypatch.setattr(be, "_handle_known_or_unknown_dialogs", _boom_dialog)

    with pytest.raises(RuntimeError, match="dialog timeout"):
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
                page_load_timeout_s=10.0,
            )
        )
    assert goto_timeouts == []


def test_ask_warmup_hydration_steps_honor_full_page_load_timeout_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sys
    import types

    import gemdelegate.backend as backend_mod
    from gemdelegate.backend import PlaywrightBackend
    from gemdelegate.browser_cdp import BrowserMetadata
    from gemdelegate.dom_extract import ensure_ui_mode

    # 1. ensure_ui_mode honors toggle_timeout_ms only for required Task mode (Chat/optional stays 2000ms)
    seen_mode_timeouts: list[int] = []

    async def _rec_first_visible(_page: Any, _sels: tuple[str, ...], timeout_ms: int = 3000) -> Any:
        seen_mode_timeouts.append(timeout_ms)
        return None

    with pytest.raises(GemdelegateError) as exc_task:
        asyncio.run(
            ensure_ui_mode(
                object(),
                "task",
                task_selectors=("btn-task",),
                chat_selectors=("btn-chat",),
                first_visible=_rec_first_visible,
                required=True,
                toggle_timeout_ms=118_000,
            )
        )
    assert exc_task.value.code == "GATE_MISMATCH"
    assert seen_mode_timeouts == [118_000]

    seen_mode_timeouts.clear()
    assert (
        asyncio.run(
            ensure_ui_mode(
                object(),
                "chat",
                task_selectors=("btn-task",),
                chat_selectors=("btn-chat",),
                first_visible=_rec_first_visible,
                required=True,
                toggle_timeout_ms=118_000,
            )
        )
        is True
    )
    assert seen_mode_timeouts == [2000, 1000]

    seen_mode_timeouts.clear()
    assert (
        asyncio.run(
            ensure_ui_mode(
                object(),
                "task",
                task_selectors=("btn-task",),
                chat_selectors=("btn-chat",),
                first_visible=_rec_first_visible,
                required=False,
                toggle_timeout_ms=118_000,
            )
        )
        is False
    )
    assert seen_mode_timeouts == [2000]

    # 2. PlaywrightBackend.ask passes full remaining page_load_timeout_s (120s) to all hydration waits
    responses: list[str] = []

    class _FakeRespLoc:
        def __init__(self, items: list[str]) -> None:
            self._items = items

        async def count(self) -> int:
            return len(self._items)

        def nth(self, idx: int) -> Any:
            text = self._items[idx]

            class _Item:
                async def inner_text(self) -> str:
                    return text

            return _Item()

    class _FakeComposer:
        async def click(self) -> None:
            return None

        async def fill(self, _text: str) -> None:
            return None

        async def press(self, _key: str) -> None:
            responses.append("Done")

    class _FakePage:
        url = "https://gemini.google.com/app"

        async def goto(self, _url: str, **_kw: object) -> None:
            return None

        def locator(self, sel: str) -> Any:
            if "message-content" in sel or "model-response" in sel:
                return _FakeRespLoc(responses)
            return _FakeRespLoc([])

        async def close(self) -> None:
            return None

    class _FakeBrowser:
        async def close(self) -> None:
            return None

    class _FakeChromium:
        executable_path = "/fake/chrome"

        async def connect_over_cdp(self, _ws: str) -> _FakeBrowser:
            return _FakeBrowser()

    class _FakePW:
        chromium = _FakeChromium()

        async def __aenter__(self) -> _FakePW:
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

    fake_mod = types.ModuleType("playwright.async_api")
    fake_mod.async_playwright = lambda: _FakePW()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_mod)
    monkeypatch.setattr(
        backend_mod,
        "ensure_cdp_browser",
        lambda *_a, **_kw: BrowserMetadata(
            pid=1, ws_url="ws://127.0.0.1:9222/1", proxy_url="socks5://127.0.0.1:1", timezone="UTC"
        ),
    )

    recorded: dict[str, float] = {}
    composer = _FakeComposer()
    fake_page = _FakePage()

    async def _fast_sleep(_d: float) -> None:
        return None

    be = PlaywrightBackend(sleep_fn=_fast_sleep, warmup_reloads=2, warmup_backoff_s=0.0)

    async def _acq(*_a: object, **_kw: object) -> tuple[Any, bool]:
        return fake_page, False

    async def _noop(*_a: object, **_kw: object) -> None:
        return None

    async def _wait_ident(*_a: object, **kw: object) -> str:
        recorded["identity_s"] = float(kw["timeout_s"])  # type: ignore[arg-type]
        return "side@example.com"

    async def _fv(_page: Any, sels: tuple[str, ...], timeout_ms: int = 3000) -> Any:
        if sels == be.selectors.composer and "composer_ms" not in recorded:
            recorded["composer_ms"] = float(timeout_ms)
            return composer
        if sels == be.selectors.composer:
            return composer
        return None

    async def _ensure_mode(*_a: object, **kw: object) -> bool:
        recorded["toggle_ms"] = float(kw["toggle_timeout_ms"])  # type: ignore[arg-type]
        return True

    async def _sel_model(*_a: object, **kw: object) -> None:
        recorded["model_ms"] = float(kw["picker_timeout_ms"])  # type: ignore[arg-type]

    async def _sel_thinking(*_a: object, **kw: object) -> None:
        recorded["thinking_ms"] = float(kw["picker_timeout_ms"])  # type: ignore[arg-type]

    async def _any_vis(_page: Any, _sels: tuple[str, ...]) -> bool:
        return False

    monkeypatch.setattr(be, "_acquire_page", _acq)
    monkeypatch.setattr(be, "_check_page_state", _noop)
    monkeypatch.setattr(be, "_wait_for_page_identity", _wait_ident)
    monkeypatch.setattr(be, "_handle_known_or_unknown_dialogs", _noop)
    monkeypatch.setattr(be, "_first_visible", _fv)
    monkeypatch.setattr(be, "_any_visible_now", _any_vis)
    monkeypatch.setattr(be, "_select_model", _sel_model)
    monkeypatch.setattr(backend_mod, "ensure_ui_mode", _ensure_mode)
    monkeypatch.setattr(backend_mod, "select_thinking_level", _sel_thinking)

    ans = asyncio.run(
        be.ask(
            prompt="hello",
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:1",
            timezone="UTC",
            model="Pro",
            thinking_level="medium",
            chat_url=None,
            timeout_s=5.0,
            poll_interval_ms=5,
            settle_ms=0,
            headed=True,
            max_concurrency=1,
            page_load_timeout_s=120.0,
        )
    )
    assert ans.response == "Done"
    assert 115.0 <= recorded["identity_s"] <= 120.0
    assert 115_000 <= recorded["composer_ms"] <= 120_000
    assert 115_000 <= recorded["toggle_ms"] <= 120_000
    assert 115_000 <= recorded["model_ms"] <= 120_000
    assert 115_000 <= recorded["thinking_ms"] <= 120_000


def test_ask_warmup_does_not_reload_after_exhausting_page_load_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sys
    import types

    import gemdelegate.backend as backend_mod
    from gemdelegate.backend import PlaywrightBackend
    from gemdelegate.browser_cdp import BrowserMetadata

    clock = [1000.0]
    monkeypatch.setattr(backend_mod.time, "monotonic", lambda: clock[0])

    goto_calls: list[str] = []

    class _FakePage:
        url = "https://gemini.google.com/app"

        async def goto(self, url: str, **_kw: object) -> None:
            goto_calls.append(url)

        async def close(self) -> None:
            return None

    class _FakeBrowser:
        async def close(self) -> None:
            return None

    class _FakeChromium:
        executable_path = "/fake/chrome"

        async def connect_over_cdp(self, _ws: str) -> _FakeBrowser:
            return _FakeBrowser()

    class _FakePW:
        chromium = _FakeChromium()

        async def __aenter__(self) -> _FakePW:
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

    fake_mod = types.ModuleType("playwright.async_api")
    fake_mod.async_playwright = lambda: _FakePW()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_mod)
    monkeypatch.setattr(
        backend_mod,
        "ensure_cdp_browser",
        lambda *_a, **_kw: BrowserMetadata(
            pid=1, ws_url="ws://127.0.0.1:9222/1", proxy_url="socks5://127.0.0.1:1", timezone="UTC"
        ),
    )

    be = PlaywrightBackend(warmup_reloads=2, warmup_backoff_s=0.0)
    fake_page = _FakePage()
    mode_calls = 0

    async def _acq(*_a: object, **_kw: object) -> tuple[Any, bool]:
        return fake_page, False

    async def _noop(*_a: object, **_kw: object) -> str:
        return "side@example.com"

    async def _fv(_page: Any, sels: tuple[str, ...], timeout_ms: int = 3000) -> Any:
        return object() if sels == be.selectors.composer else None

    async def _slow_missing_toggle(*_a: object, **kw: object) -> bool:
        nonlocal mode_calls
        mode_calls += 1
        assert kw["toggle_timeout_ms"] == 120_000
        clock[0] += 120.0
        raise GemdelegateError("GATE_MISMATCH", "could not locate Gemini Task mode toggle", "verify Task mode")

    monkeypatch.setattr(be, "_acquire_page", _acq)
    monkeypatch.setattr(be, "_check_page_state", _noop)
    monkeypatch.setattr(be, "_wait_for_page_identity", _noop)
    monkeypatch.setattr(be, "_handle_known_or_unknown_dialogs", _noop)
    monkeypatch.setattr(be, "_first_visible", _fv)
    monkeypatch.setattr(backend_mod, "ensure_ui_mode", _slow_missing_toggle)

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
                page_load_timeout_s=120.0,
            )
        )
    assert exc_info.value.code == "GATE_MISMATCH"
    assert mode_calls == 1
    assert goto_calls == []


def test_ask_chat_url_redirect_during_warmup_reloads_and_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sys
    import types

    import gemdelegate.backend as backend_mod
    from gemdelegate.backend import PlaywrightBackend
    from gemdelegate.browser_cdp import BrowserMetadata

    target_url = "https://gemini.google.com/app/cbd009cb7e6ce0de"
    goto_calls: list[str] = []
    submit_calls: list[str] = []
    responses: list[str] = []

    class _FakeRespLoc:
        def __init__(self, items: list[str]) -> None:
            self._items = items

        async def count(self) -> int:
            return len(self._items)

        def nth(self, idx: int) -> Any:
            text = self._items[idx]

            class _Item:
                async def inner_text(self) -> str:
                    return text

            return _Item()

    class _FakeComposer:
        async def click(self) -> None:
            return None

        async def fill(self, _text: str) -> None:
            return None

        async def press(self, _key: str) -> None:
            return None

    class _FakePage:
        def __init__(self) -> None:
            self.url = "about:blank"

        async def goto(self, url: str, **_kw: object) -> None:
            goto_calls.append(url)
            if len(goto_calls) == 1:
                self.url = "https://gemini.google.com/app"
            else:
                self.url = f"{target_url}/"

        def locator(self, sel: str) -> Any:
            if "message-content" in sel or "model-response" in sel:
                return _FakeRespLoc(responses)
            return _FakeRespLoc([])

        async def close(self) -> None:
            return None

    class _FakeBrowser:
        async def close(self) -> None:
            return None

    class _FakeChromium:
        executable_path = "/fake/chrome"

        async def connect_over_cdp(self, _ws: str) -> _FakeBrowser:
            return _FakeBrowser()

    class _FakePW:
        chromium = _FakeChromium()

        async def __aenter__(self) -> _FakePW:
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

    fake_mod = types.ModuleType("playwright.async_api")
    fake_mod.async_playwright = lambda: _FakePW()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_mod)
    monkeypatch.setattr(
        backend_mod,
        "ensure_cdp_browser",
        lambda *_a, **_kw: BrowserMetadata(
            pid=1, ws_url="ws://127.0.0.1:9222/1", proxy_url="socks5://127.0.0.1:1", timezone="UTC"
        ),
    )

    fake_page = _FakePage()
    composer = _FakeComposer()

    async def _fast_sleep(_d: float) -> None:
        return None

    be = PlaywrightBackend(sleep_fn=_fast_sleep, warmup_reloads=2, warmup_backoff_s=0.0)

    async def _acq(*_a: object, **_kw: object) -> tuple[Any, bool]:
        return fake_page, False

    async def _noop(*_a: object, **_kw: object) -> None:
        return None

    async def _wait_ident(*_a: object, **_kw: object) -> str:
        return "side@example.com"

    async def _fv(_page: Any, sels: tuple[str, ...], timeout_ms: int = 3000) -> Any:
        return composer if sels == be.selectors.composer else None

    async def _any_vis(_page: Any, _sels: tuple[str, ...]) -> bool:
        return False

    async def _submit(_comp: Any, _send: Any, text: str) -> None:
        submit_calls.append(text)
        responses.append("Recovered reply")

    monkeypatch.setattr(be, "_acquire_page", _acq)
    monkeypatch.setattr(be, "_check_page_state", _noop)
    monkeypatch.setattr(be, "_wait_for_page_identity", _wait_ident)
    monkeypatch.setattr(be, "_handle_known_or_unknown_dialogs", _noop)
    monkeypatch.setattr(be, "_first_visible", _fv)
    monkeypatch.setattr(be, "_any_visible_now", _any_vis)
    monkeypatch.setattr(be, "_submit_prompt", _submit)
    monkeypatch.setattr(backend_mod, "prepare_composer_prompt", _noop)
    monkeypatch.setattr(backend_mod, "ensure_ui_mode", _noop)

    ans = asyncio.run(
        be.ask(
            prompt="[worker notify] hello",
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:1",
            timezone="UTC",
            model=None,
            chat_url=target_url,
            timeout_s=5.0,
            poll_interval_ms=5,
            settle_ms=0,
            headed=True,
            max_concurrency=1,
            page_load_timeout_s=30.0,
        )
    )
    assert ans.response == "Recovered reply"
    assert ans.chat_url == target_url
    assert goto_calls == [target_url, target_url]
    assert submit_calls == ["[worker notify] hello"]


@pytest.mark.parametrize(
    "drifted_url",
    [
        "https://gemini.google.com/app",
        "https://gemini.google.com/app/otherchat999",
    ],
)
def test_ask_chat_url_persistent_mismatch_fails_closed_before_submit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, drifted_url: str
) -> None:
    import sys
    import types

    import gemdelegate.backend as backend_mod
    from gemdelegate.backend import PlaywrightBackend
    from gemdelegate.browser_cdp import BrowserMetadata

    target_url = "https://gemini.google.com/app/cbd009cb7e6ce0de"
    goto_calls: list[str] = []
    prepare_calls: list[str] = []
    submit_calls: list[str] = []

    class _FakePage:
        def __init__(self) -> None:
            self.url = "about:blank"

        async def goto(self, url: str, **_kw: object) -> None:
            goto_calls.append(url)
            self.url = drifted_url

        async def close(self) -> None:
            return None

    class _FakeBrowser:
        async def close(self) -> None:
            return None

    class _FakeChromium:
        executable_path = "/fake/chrome"

        async def connect_over_cdp(self, _ws: str) -> _FakeBrowser:
            return _FakeBrowser()

    class _FakePW:
        chromium = _FakeChromium()

        async def __aenter__(self) -> _FakePW:
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

    fake_mod = types.ModuleType("playwright.async_api")
    fake_mod.async_playwright = lambda: _FakePW()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_mod)
    monkeypatch.setattr(
        backend_mod,
        "ensure_cdp_browser",
        lambda *_a, **_kw: BrowserMetadata(
            pid=1, ws_url="ws://127.0.0.1:9222/1", proxy_url="socks5://127.0.0.1:1", timezone="UTC"
        ),
    )

    fake_page = _FakePage()

    async def _fast_sleep(_d: float) -> None:
        return None

    be = PlaywrightBackend(sleep_fn=_fast_sleep, warmup_reloads=2, warmup_backoff_s=0.0)

    async def _acq(*_a: object, **_kw: object) -> tuple[Any, bool]:
        return fake_page, False

    async def _noop(*_a: object, **_kw: object) -> None:
        return None

    async def _wait_ident(*_a: object, **_kw: object) -> str:
        return "side@example.com"

    async def _fv(_page: Any, sels: tuple[str, ...], timeout_ms: int = 3000) -> Any:
        return object() if sels == be.selectors.composer else None

    async def _prepare(_page: Any, _comp: Any, text: str, **_kw: object) -> None:
        prepare_calls.append(text)

    async def _submit(_comp: Any, _send: Any, text: str) -> None:
        submit_calls.append(text)

    monkeypatch.setattr(be, "_acquire_page", _acq)
    monkeypatch.setattr(be, "_check_page_state", _noop)
    monkeypatch.setattr(be, "_wait_for_page_identity", _wait_ident)
    monkeypatch.setattr(be, "_handle_known_or_unknown_dialogs", _noop)
    monkeypatch.setattr(be, "_first_visible", _fv)
    monkeypatch.setattr(be, "_submit_prompt", _submit)
    monkeypatch.setattr(backend_mod, "prepare_composer_prompt", _prepare)
    monkeypatch.setattr(backend_mod, "write_failure_diagnostic", _noop)

    with pytest.raises(GemdelegateError) as exc_info:
        asyncio.run(
            be.ask(
                prompt="[worker notify] hello",
                profile_dir=tmp_path,
                proxy_url="socks5://127.0.0.1:1",
                timezone="UTC",
                model=None,
                chat_url=target_url,
                timeout_s=5.0,
                poll_interval_ms=5,
                settle_ms=0,
                headed=True,
                max_concurrency=1,
                page_load_timeout_s=30.0,
            )
        )
    assert exc_info.value.code == "CHAT_URL_MISMATCH"
    assert drifted_url in exc_info.value.message
    assert target_url in exc_info.value.message
    assert goto_calls == [target_url, target_url, target_url]
    assert prepare_calls == []
    assert submit_calls == []


def test_ask_chat_url_late_drift_before_submit_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sys
    import types

    import gemdelegate.backend as backend_mod
    from gemdelegate.backend import PlaywrightBackend
    from gemdelegate.browser_cdp import BrowserMetadata

    target_url = "https://gemini.google.com/app/cbd009cb7e6ce0de"
    submit_calls: list[str] = []

    class _FakeRespLoc:
        async def count(self) -> int:
            return 0

    class _FakePage:
        def __init__(self) -> None:
            self.url = "about:blank"

        async def goto(self, url: str, **_kw: object) -> None:
            self.url = url

        def locator(self, _sel: str) -> Any:
            return _FakeRespLoc()

        async def close(self) -> None:
            return None

    class _FakeBrowser:
        async def close(self) -> None:
            return None

    class _FakeChromium:
        executable_path = "/fake/chrome"

        async def connect_over_cdp(self, _ws: str) -> _FakeBrowser:
            return _FakeBrowser()

    class _FakePW:
        chromium = _FakeChromium()

        async def __aenter__(self) -> _FakePW:
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

    fake_mod = types.ModuleType("playwright.async_api")
    fake_mod.async_playwright = lambda: _FakePW()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_mod)
    monkeypatch.setattr(
        backend_mod,
        "ensure_cdp_browser",
        lambda *_a, **_kw: BrowserMetadata(
            pid=1, ws_url="ws://127.0.0.1:9222/1", proxy_url="socks5://127.0.0.1:1", timezone="UTC"
        ),
    )

    fake_page = _FakePage()

    async def _fast_sleep(_d: float) -> None:
        return None

    be = PlaywrightBackend(sleep_fn=_fast_sleep, warmup_reloads=2, warmup_backoff_s=0.0)

    async def _acq(*_a: object, **_kw: object) -> tuple[Any, bool]:
        return fake_page, False

    async def _noop(*_a: object, **_kw: object) -> None:
        return None

    async def _wait_ident(*_a: object, **_kw: object) -> str:
        return "side@example.com"

    async def _fv(_page: Any, sels: tuple[str, ...], timeout_ms: int = 3000) -> Any:
        return object() if sels == be.selectors.composer else None

    async def _drift_before_submit() -> None:
        fake_page.url = "https://gemini.google.com/app"

    async def _submit(_comp: Any, _send: Any, text: str) -> None:
        submit_calls.append(text)

    monkeypatch.setattr(be, "_acquire_page", _acq)
    monkeypatch.setattr(be, "_check_page_state", _noop)
    monkeypatch.setattr(be, "_wait_for_page_identity", _wait_ident)
    monkeypatch.setattr(be, "_handle_known_or_unknown_dialogs", _noop)
    monkeypatch.setattr(be, "_first_visible", _fv)
    monkeypatch.setattr(be, "_pre_submit_delay", _drift_before_submit)
    monkeypatch.setattr(be, "_submit_prompt", _submit)
    monkeypatch.setattr(backend_mod, "prepare_composer_prompt", _noop)
    monkeypatch.setattr(backend_mod, "ensure_ui_mode", _noop)
    monkeypatch.setattr(backend_mod, "write_failure_diagnostic", _noop)

    with pytest.raises(GemdelegateError) as exc_info:
        asyncio.run(
            be.ask(
                prompt="[worker notify] hello",
                profile_dir=tmp_path,
                proxy_url="socks5://127.0.0.1:1",
                timezone="UTC",
                model=None,
                chat_url=target_url,
                timeout_s=5.0,
                poll_interval_ms=5,
                settle_ms=0,
                headed=True,
                max_concurrency=1,
                page_load_timeout_s=30.0,
            )
        )
    assert exc_info.value.code == "CHAT_URL_MISMATCH"
    assert submit_calls == []


@pytest.mark.parametrize(
    "normalized_page_url",
    [
        "https://gemini.google.com/u/0/app/cbd009cb7e6ce0de",
        "https://gemini.google.com/app/cbd009cb7e6ce0de?hl=en",
        "https://GEMINI.GOOGLE.COM/u/1/app/cbd009cb7e6ce0de/?hl=en#top",
    ],
)
def test_ask_chat_url_matches_canonical_url_variants(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, normalized_page_url: str
) -> None:
    import sys
    import types

    import gemdelegate.backend as backend_mod
    from gemdelegate.backend import PlaywrightBackend
    from gemdelegate.browser_cdp import BrowserMetadata
    from gemdelegate.session import canonical_chat_url

    target_url = "https://gemini.google.com/app/cbd009cb7e6ce0de"
    assert canonical_chat_url(normalized_page_url) == target_url
    assert canonical_chat_url("https://gemini.google.com/app") is None
    assert canonical_chat_url("http://gemini.google.com/app/cbd009cb7e6ce0de") is None

    goto_calls: list[str] = []
    submit_calls: list[str] = []
    responses: list[str] = []

    class _FakeRespLoc:
        def __init__(self, items: list[str]) -> None:
            self._items = items

        async def count(self) -> int:
            return len(self._items)

        def nth(self, idx: int) -> Any:
            text = self._items[idx]

            class _Item:
                async def inner_text(self) -> str:
                    return text

            return _Item()

    class _FakePage:
        def __init__(self) -> None:
            self.url = "about:blank"

        async def goto(self, url: str, **_kw: object) -> None:
            goto_calls.append(url)
            self.url = normalized_page_url

        def locator(self, sel: str) -> Any:
            if "message-content" in sel or "model-response" in sel:
                return _FakeRespLoc(responses)
            return _FakeRespLoc([])

        async def close(self) -> None:
            return None

    class _FakeBrowser:
        async def close(self) -> None:
            return None

    class _FakeChromium:
        executable_path = "/fake/chrome"

        async def connect_over_cdp(self, _ws: str) -> _FakeBrowser:
            return _FakeBrowser()

    class _FakePW:
        chromium = _FakeChromium()

        async def __aenter__(self) -> _FakePW:
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

    fake_mod = types.ModuleType("playwright.async_api")
    fake_mod.async_playwright = lambda: _FakePW()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_mod)
    monkeypatch.setattr(
        backend_mod,
        "ensure_cdp_browser",
        lambda *_a, **_kw: BrowserMetadata(
            pid=1, ws_url="ws://127.0.0.1:9222/1", proxy_url="socks5://127.0.0.1:1", timezone="UTC"
        ),
    )

    fake_page = _FakePage()

    async def _fast_sleep(_d: float) -> None:
        return None

    be = PlaywrightBackend(sleep_fn=_fast_sleep, warmup_reloads=2, warmup_backoff_s=0.0)

    async def _acq(*_a: object, **_kw: object) -> tuple[Any, bool]:
        return fake_page, False

    async def _noop(*_a: object, **_kw: object) -> None:
        return None

    async def _wait_ident(*_a: object, **_kw: object) -> str:
        return "side@example.com"

    async def _fv(_page: Any, sels: tuple[str, ...], timeout_ms: int = 3000) -> Any:
        return object() if sels == be.selectors.composer else None

    async def _any_vis(_page: Any, _sels: tuple[str, ...]) -> bool:
        return False

    async def _submit(_comp: Any, _send: Any, text: str) -> None:
        submit_calls.append(text)
        responses.append("Canonical reply")

    monkeypatch.setattr(be, "_acquire_page", _acq)
    monkeypatch.setattr(be, "_check_page_state", _noop)
    monkeypatch.setattr(be, "_wait_for_page_identity", _wait_ident)
    monkeypatch.setattr(be, "_handle_known_or_unknown_dialogs", _noop)
    monkeypatch.setattr(be, "_first_visible", _fv)
    monkeypatch.setattr(be, "_any_visible_now", _any_vis)
    monkeypatch.setattr(be, "_submit_prompt", _submit)
    monkeypatch.setattr(backend_mod, "prepare_composer_prompt", _noop)
    monkeypatch.setattr(backend_mod, "ensure_ui_mode", _noop)

    ans = asyncio.run(
        be.ask(
            prompt="[worker notify] hello",
            profile_dir=tmp_path,
            proxy_url="socks5://127.0.0.1:1",
            timezone="UTC",
            model=None,
            chat_url=target_url,
            timeout_s=5.0,
            poll_interval_ms=5,
            settle_ms=0,
            headed=True,
            max_concurrency=1,
            page_load_timeout_s=30.0,
        )
    )
    assert ans.response == "Canonical reply"
    assert ans.chat_url == target_url
    assert goto_calls == [target_url]
    assert submit_calls == ["[worker notify] hello"]


def test_ask_watch_existing_drift_during_warmup_composer_wait_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sys
    import types

    import gemdelegate.backend as backend_mod
    from gemdelegate.backend import PlaywrightBackend
    from gemdelegate.browser_cdp import BrowserMetadata

    target_url = "https://gemini.google.com/app/cbd009cb7e6ce0de"
    goto_calls: list[str] = []
    probe_calls: list[str] = []

    class _FakePage:
        def __init__(self) -> None:
            self.url = "about:blank"

        async def goto(self, url: str, **_kw: object) -> None:
            goto_calls.append(url)
            self.url = url

        async def close(self) -> None:
            return None

    class _FakeBrowser:
        async def close(self) -> None:
            return None

    class _FakeChromium:
        executable_path = "/fake/chrome"

        async def connect_over_cdp(self, _ws: str) -> _FakeBrowser:
            return _FakeBrowser()

    class _FakePW:
        chromium = _FakeChromium()

        async def __aenter__(self) -> _FakePW:
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

    fake_mod = types.ModuleType("playwright.async_api")
    fake_mod.async_playwright = lambda: _FakePW()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_mod)
    monkeypatch.setattr(
        backend_mod,
        "ensure_cdp_browser",
        lambda *_a, **_kw: BrowserMetadata(
            pid=1, ws_url="ws://127.0.0.1:9222/1", proxy_url="socks5://127.0.0.1:1", timezone="UTC"
        ),
    )

    fake_page = _FakePage()

    async def _fast_sleep(_d: float) -> None:
        return None

    be = PlaywrightBackend(sleep_fn=_fast_sleep, warmup_reloads=1, warmup_backoff_s=0.0)

    async def _acq(*_a: object, **_kw: object) -> tuple[Any, bool]:
        return fake_page, False

    async def _noop(*_a: object, **_kw: object) -> None:
        return None

    async def _wait_ident(*_a: object, **_kw: object) -> str:
        return "side@example.com"

    vis_checks = 0

    async def _any_vis(_page: Any, sels: tuple[str, ...]) -> bool:
        nonlocal vis_checks
        if sels == be.selectors.stop_button:
            vis_checks += 1
            # Not busy on initial check, then busy after composer wait (when URL drifted).
            return vis_checks % 2 == 0
        return False

    async def _fv(_page: Any, _sels: tuple[str, ...], timeout_ms: int = 3000) -> Any:
        # Simulate SPA redirecting away during the composer wait.
        fake_page.url = "https://gemini.google.com/app"
        return None

    async def _probe(*_a: object, **_kw: object) -> tuple[bool, int, str, str]:
        probe_calls.append(fake_page.url)
        return False, 1, "wrong chat text", ""

    monkeypatch.setattr(be, "_acquire_page", _acq)
    monkeypatch.setattr(be, "_check_page_state", _noop)
    monkeypatch.setattr(be, "_wait_for_page_identity", _wait_ident)
    monkeypatch.setattr(be, "_handle_known_or_unknown_dialogs", _noop)
    monkeypatch.setattr(be, "_any_visible_now", _any_vis)
    monkeypatch.setattr(be, "_first_visible", _fv)
    monkeypatch.setattr(be, "_probe_session_streaming", _probe)
    monkeypatch.setattr(backend_mod, "write_failure_diagnostic", _noop)

    with pytest.raises(GemdelegateError) as exc_info:
        asyncio.run(
            be.ask(
                prompt="[worker notify] hello",
                profile_dir=tmp_path,
                proxy_url="socks5://127.0.0.1:1",
                timezone="UTC",
                model=None,
                chat_url=target_url,
                watch_existing=True,
                timeout_s=5.0,
                poll_interval_ms=5,
                settle_ms=0,
                headed=True,
                max_concurrency=1,
                page_load_timeout_s=30.0,
            )
        )
    assert exc_info.value.code == "CHAT_URL_MISMATCH"
    assert goto_calls == [target_url, target_url]
    assert probe_calls == []


def test_ask_wait_for_idle_drift_fails_closed_before_profile_busy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sys
    import types

    import gemdelegate.backend as backend_mod
    from gemdelegate.backend import PlaywrightBackend
    from gemdelegate.browser_cdp import BrowserMetadata

    target_url = "https://gemini.google.com/app/cbd009cb7e6ce0de"
    submit_calls: list[str] = []

    class _FakeRespLoc:
        async def count(self) -> int:
            return 0

    class _FakePage:
        def __init__(self) -> None:
            self.url = "about:blank"

        async def goto(self, url: str, **_kw: object) -> None:
            self.url = url

        def locator(self, _sel: str) -> Any:
            return _FakeRespLoc()

        async def close(self) -> None:
            return None

    class _FakeBrowser:
        async def close(self) -> None:
            return None

    class _FakeChromium:
        executable_path = "/fake/chrome"

        async def connect_over_cdp(self, _ws: str) -> _FakeBrowser:
            return _FakeBrowser()

    class _FakePW:
        chromium = _FakeChromium()

        async def __aenter__(self) -> _FakePW:
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

    fake_mod = types.ModuleType("playwright.async_api")
    fake_mod.async_playwright = lambda: _FakePW()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_mod)
    monkeypatch.setattr(
        backend_mod,
        "ensure_cdp_browser",
        lambda *_a, **_kw: BrowserMetadata(
            pid=1, ws_url="ws://127.0.0.1:9222/1", proxy_url="socks5://127.0.0.1:1", timezone="UTC"
        ),
    )

    fake_page = _FakePage()

    async def _fast_sleep(_d: float) -> None:
        return None

    be = PlaywrightBackend(sleep_fn=_fast_sleep, warmup_reloads=1, warmup_backoff_s=0.0)

    async def _acq(*_a: object, **_kw: object) -> tuple[Any, bool]:
        return fake_page, False

    async def _noop(*_a: object, **_kw: object) -> None:
        return None

    async def _wait_ident(*_a: object, **_kw: object) -> str:
        return "side@example.com"

    async def _fv(_page: Any, sels: tuple[str, ...], timeout_ms: int = 3000) -> Any:
        return object() if sels == be.selectors.composer else None

    async def _probe_streaming_then_drift(*_a: object, **_kw: object) -> tuple[bool, int, str, str]:
        fake_page.url = "https://gemini.google.com/app/otherchat999"
        return True, 1, "streaming...", ""

    async def _submit(_comp: Any, _send: Any, text: str) -> None:
        submit_calls.append(text)

    monkeypatch.setattr(be, "_acquire_page", _acq)
    monkeypatch.setattr(be, "_check_page_state", _noop)
    monkeypatch.setattr(be, "_wait_for_page_identity", _wait_ident)
    monkeypatch.setattr(be, "_handle_known_or_unknown_dialogs", _noop)
    monkeypatch.setattr(be, "_first_visible", _fv)
    monkeypatch.setattr(be, "_probe_session_streaming", _probe_streaming_then_drift)
    monkeypatch.setattr(be, "_submit_prompt", _submit)
    monkeypatch.setattr(backend_mod, "prepare_composer_prompt", _noop)
    monkeypatch.setattr(backend_mod, "ensure_ui_mode", _noop)
    monkeypatch.setattr(backend_mod, "write_failure_diagnostic", _noop)

    with pytest.raises(GemdelegateError) as exc_info:
        asyncio.run(
            be.ask(
                prompt="[worker notify] hello",
                profile_dir=tmp_path,
                proxy_url="socks5://127.0.0.1:1",
                timezone="UTC",
                model=None,
                chat_url=target_url,
                wait_for_idle_s=5.0,
                timeout_s=5.0,
                poll_interval_ms=5,
                settle_ms=0,
                headed=True,
                max_concurrency=1,
                page_load_timeout_s=30.0,
            )
        )
    assert exc_info.value.code == "CHAT_URL_MISMATCH"
    assert submit_calls == []
