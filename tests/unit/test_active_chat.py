"""Unit tests for read-only `gmd active-chat` CDP tab discovery."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from gemdelegate import active_chat as ac_mod
from gemdelegate import cli_browser as cli_browser_mod
from gemdelegate.active_chat import (
    ActiveChatCandidate,
    ActiveChatResult,
    collect_active_worker_chat_urls,
    discover_active_chat,
    probe_target_focus_state,
)
from gemdelegate.browser_reaper import write_runner_lease
from gemdelegate.cli import app
from gemdelegate.config import Config, ProfileConfig, resolve_profile_dir, save_config
from gemdelegate.locking import BrowserMetadata, acquire_slot, write_browser_metadata
from gemdelegate.prompt_queue import QueueEntry, chat_url_key

runner = CliRunner()


def _setup_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "work") -> tuple[Config, Path]:
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    cfg = Config(profiles={name: ProfileConfig(type="paid", max_concurrency=2)}, default_profile=name)
    save_config(cfg)
    pdir = resolve_profile_dir(name, cfg.profiles[name])
    pdir.mkdir(parents=True, exist_ok=True)
    os.chmod(pdir, 0o700)
    return cfg, pdir


def _write_meta(pdir: Path, *, pid: int, port: int = 9222) -> None:
    write_browser_metadata(
        pdir,
        BrowserMetadata(
            pid=pid,
            ws_url=f"ws://127.0.0.1:{port}/devtools/browser/fake-id",
            proxy_url="socks5://127.0.0.1:1080",
            timezone="UTC",
            headed=True,
        ),
    )


def _page_target(url: str, title: str = "Gemini", target_id: str = "t1", target_type: str = "page") -> dict[str, Any]:
    return {
        "id": target_id,
        "type": target_type,
        "title": title,
        "url": url,
        "webSocketDebuggerUrl": f"ws://127.0.0.1:9222/devtools/page/{target_id}",
    }


def test_no_running_browser_returns_not_found_without_mutating_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, pdir = _setup_profile(tmp_path, monkeypatch)

    # Case 1: no .browser.json at all
    res = discover_active_chat(cfg, profile_name="work")
    assert res.status == "not_found"
    assert res.candidates == ()
    assert "no running CDP browser" in (res.reason or "")

    # Case 2: stale .browser.json with dead PID must NOT be deleted (strictly read-only)
    _write_meta(pdir, pid=999999, port=9222)
    meta_path = pdir / ".browser.json"
    assert meta_path.exists()

    res_dead = discover_active_chat(cfg, profile_name="work", pid_alive=lambda _pid: False)
    assert res_dead.status == "not_found"
    assert res_dead.candidates == ()
    assert meta_path.exists()  # strictly read-only: did not unlink stale metadata


def test_unreachable_cdp_returns_not_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, pdir = _setup_profile(tmp_path, monkeypatch)
    _write_meta(pdir, pid=os.getpid(), port=9222)

    def _fail_fetch(_port: int, _timeout: float) -> list[dict[str, Any]]:
        raise ConnectionRefusedError("connection refused")

    res = discover_active_chat(cfg, profile_name="work", targets_fetcher=_fail_fetch)
    assert res.status == "not_found"
    assert "unreachable" in (res.reason or "")
    assert res.candidates == ()


def test_single_tab_resolved_and_non_chat_targets_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, pdir = _setup_profile(tmp_path, monkeypatch)
    _write_meta(pdir, pid=os.getpid(), port=9222)

    targets = [
        _page_target("https://gemini.google.com/app", title="Gemini", target_id="landing"),
        _page_target("https://gemini.google.com/app/", title="Gemini", target_id="landing2"),
        _page_target("https://gemini.google.com/settings", title="Settings", target_id="settings"),
        _page_target("https://example.com/", title="Example", target_id="other"),
        _page_target("https://gemini.google.com/app/sw123", title="SW", target_id="sw", target_type="service_worker"),
        _page_target(
            "https://gemini.google.com/u/0/app/abc123XYZ?hl=en#top",
            title="Orchestrator Chat",
            target_id="chat1",
        ),
        # Duplicate tab for the same canonical chat URL
        _page_target("https://gemini.google.com/app/abc123XYZ", title="Orchestrator Chat", target_id="chat1_dup"),
    ]

    probe_called = False

    def _no_probe(_target: dict[str, Any]) -> tuple[bool | None, bool | None]:
        nonlocal probe_called
        probe_called = True
        return None, None

    res = discover_active_chat(
        cfg,
        profile_name="work",
        targets_fetcher=lambda _port, _t: targets,
        focus_probe=_no_probe,
    )
    assert res.status == "resolved"
    assert res.url == "https://gemini.google.com/app/abc123XYZ"
    assert res.uri == "gmd://chat/https://gemini.google.com/app/abc123XYZ"
    assert res.title == "Orchestrator Chat"
    assert len(res.candidates) == 1
    assert probe_called is False


def test_devtools_active_port_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, pdir = _setup_profile(tmp_path, monkeypatch)
    (pdir / "DevToolsActivePort").write_text("9333\n/devtools/browser/abc\n", encoding="utf-8")
    monkeypatch.setattr(ac_mod, "singleton_lock_pid", lambda _d: os.getpid())

    seen_ports: list[int] = []

    def _fetch(port: int, _timeout: float) -> list[dict[str, Any]]:
        seen_ports.append(port)
        return [_page_target("https://gemini.google.com/app/portfallback", title="Fallback Chat")]

    res = discover_active_chat(cfg, profile_name="work", targets_fetcher=_fetch)
    assert seen_ports == [9333]
    assert res.status == "resolved"
    assert res.url == "https://gemini.google.com/app/portfallback"


def test_worker_tab_exclusion_slot_lease_and_queue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, pdir = _setup_profile(tmp_path, monkeypatch)
    _write_meta(pdir, pid=os.getpid(), port=9222)

    live_pid = 42424
    dead_pid = 99999

    # 1. Live per-slot claim
    lease = acquire_slot(pdir, max_concurrency=2, wait_s=1.0)
    try:
        lease.set_claim(chat_url="https://gemini.google.com/app/worker_slot", task_id="t1", pid=live_pid)
        # 2. Live runner lease
        write_runner_lease(pdir, pid=live_pid, task_id="t2", chat_url="https://gemini.google.com/app/worker_lease")
        # 3. Live queue entry & dead queue entry
        qdir = tmp_path / "state" / "queue"
        qdir.mkdir(parents=True, exist_ok=True)
        for entry_id, url, pid, status in [
            ("e_live", "https://gemini.google.com/app/worker_queue", live_pid, "running"),
            ("e_dead", "https://gemini.google.com/app/dead_worker", dead_pid, "running"),
            ("e_done", "https://gemini.google.com/app/done_worker", live_pid, "done"),
        ]:
            entry = QueueEntry(
                entry_id=entry_id,
                chat_url=url,
                chat_key=chat_url_key(url),
                profile="work",
                delivery_mode="mcp",
                prompt="hi",
                pid=pid,
                created_at=time.time(),
                enqueued_at="2026-12-27T00:00:00Z",
                status=status,  # type: ignore[arg-type]
            )
            (qdir / f"entry-{entry_id}.json").write_text(entry.model_dump_json(), encoding="utf-8")

        claimed = collect_active_worker_chat_urls(
            "work",
            pdir,
            pid_alive=lambda p: p == live_pid,
            queue_dir=qdir,
        )
        assert claimed == {
            "https://gemini.google.com/app/worker_slot",
            "https://gemini.google.com/app/worker_lease",
            "https://gemini.google.com/app/worker_queue",
        }

        targets = [
            _page_target("https://gemini.google.com/app/worker_slot", title="Worker Slot", target_id="w1"),
            _page_target("https://gemini.google.com/app/worker_lease", title="Worker Lease", target_id="w2"),
            _page_target("https://gemini.google.com/app/worker_queue", title="Worker Queue", target_id="w3"),
            _page_target("https://gemini.google.com/app/manual_orch", title="My Manual Chat", target_id="u1"),
        ]
        res = discover_active_chat(
            cfg,
            profile_name="work",
            pid_alive=lambda p: p in {os.getpid(), live_pid},
            targets_fetcher=lambda _port, _t: targets,
            queue_dir=qdir,
        )
        assert res.status == "resolved"
        assert res.url == "https://gemini.google.com/app/manual_orch"
        assert res.uri == "gmd://chat/https://gemini.google.com/app/manual_orch"
        assert res.title == "My Manual Chat"
        assert set(res.excluded_worker_urls) == {
            "https://gemini.google.com/app/worker_slot",
            "https://gemini.google.com/app/worker_lease",
            "https://gemini.google.com/app/worker_queue",
        }

        # When ONLY worker tabs are open -> not_found with worker reason
        res_only_workers = discover_active_chat(
            cfg,
            profile_name="work",
            pid_alive=lambda p: p in {os.getpid(), live_pid},
            targets_fetcher=lambda _port, _t: targets[:3],
            queue_dir=qdir,
        )
        assert res_only_workers.status == "not_found"
        assert "claimed by active gemdelegate workers" in (res_only_workers.reason or "")
        assert res_only_workers.candidates == ()
    finally:
        lease.release()

    # Releasing the slot removes .slot-0.json
    assert not (pdir / ".slot-0.json").exists()


def test_focused_and_visible_tab_selection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, pdir = _setup_profile(tmp_path, monkeypatch)
    _write_meta(pdir, pid=os.getpid(), port=9222)

    targets = [
        _page_target("https://gemini.google.com/app/tab_a", title="Tab A", target_id="a"),
        _page_target("https://gemini.google.com/app/tab_b", title="Tab B", target_id="b"),
    ]

    # Case 1: Tab B is uniquely focused (both visible, e.g. side-by-side windows)
    res_focus = discover_active_chat(
        cfg,
        profile_name="work",
        targets_fetcher=lambda _p, _t: targets,
        focus_probe=lambda t: (True, True) if t["id"] == "b" else (False, True),
    )
    assert res_focus.status == "resolved"
    assert res_focus.url == "https://gemini.google.com/app/tab_b"
    assert res_focus.uri == "gmd://chat/https://gemini.google.com/app/tab_b"
    assert res_focus.title == "Tab B"
    assert len(res_focus.candidates) == 2

    # Case 2: Neither window has OS focus, but Tab A is the uniquely visible active tab
    res_visible = discover_active_chat(
        cfg,
        profile_name="work",
        targets_fetcher=lambda _p, _t: targets,
        focus_probe=lambda t: (False, True) if t["id"] == "a" else (False, False),
    )
    assert res_visible.status == "resolved"
    assert res_visible.url == "https://gemini.google.com/app/tab_a"
    assert res_visible.title == "Tab A"


def test_multiple_ambiguous_tabs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, pdir = _setup_profile(tmp_path, monkeypatch)
    _write_meta(pdir, pid=os.getpid(), port=9222)

    targets = [
        _page_target("https://gemini.google.com/app/chat_one", title="Chat One", target_id="c1"),
        _page_target("https://gemini.google.com/app/chat_two", title="Chat Two", target_id="c2"),
    ]

    # Both visible, neither focused -> ambiguous
    res = discover_active_chat(
        cfg,
        profile_name="work",
        targets_fetcher=lambda _p, _t: targets,
        focus_probe=lambda _t: (False, True),
    )
    assert res.status == "ambiguous"
    assert res.url is None
    assert res.uri is None
    assert len(res.candidates) == 2
    payload = res.to_dict()
    assert payload["status"] == "ambiguous"
    assert [c["url"] for c in payload["candidates"]] == [
        "https://gemini.google.com/app/chat_one",
        "https://gemini.google.com/app/chat_two",
    ]
    assert [c["uri"] for c in payload["candidates"]] == [
        "gmd://chat/https://gemini.google.com/app/chat_one",
        "gmd://chat/https://gemini.google.com/app/chat_two",
    ]
    assert [c["title"] for c in payload["candidates"]] == ["Chat One", "Chat Two"]


def test_probe_target_focus_state_over_loopback_websocket() -> None:
    """Verify RFC 6455 loopback WebSocket Runtime.evaluate roundtrip without external deps."""
    server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server_sock.bind(("127.0.0.1", 0))
    port = server_sock.getsockname()[1]
    server_sock.listen(1)

    received_methods: list[str] = []

    def _serve() -> None:
        conn, _ = server_sock.accept()
        with conn:
            req = conn.recv(4096).decode("latin-1")
            key = ""
            for line in req.splitlines():
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            accept = base64.b64encode(
                hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
            ).decode("ascii")
            conn.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("ascii")
            )
            hdr = conn.recv(2)
            length = hdr[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", conn.recv(2))[0]
            mask = conn.recv(4)
            raw = conn.recv(length)
            unmasked = bytes(b ^ mask[i % 4] for i, b in enumerate(raw))
            msg = json.loads(unmasked.decode("utf-8"))
            received_methods.append(msg["method"])

            reply = json.dumps(
                {
                    "id": msg["id"],
                    "result": {
                        "result": {
                            "type": "object",
                            "value": {"visibilityState": "visible", "hasFocus": True},
                        }
                    },
                }
            ).encode("utf-8")
            frame = bytearray([0x81])
            if len(reply) < 126:
                frame.append(len(reply))
            else:
                frame.append(126)
                frame.extend(struct.pack("!H", len(reply)))
            frame.extend(reply)
            conn.sendall(bytes(frame))
        server_sock.close()

    t = threading.Thread(target=_serve, daemon=True)
    t.start()

    has_focus, visible = probe_target_focus_state(
        {"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/page/test-1"},
        timeout_s=2.0,
    )
    t.join(timeout=2.0)
    assert received_methods == ["Runtime.evaluate"]
    assert has_focus is True
    assert visible is True


def test_cli_active_chat_and_browser_alias(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_profile(tmp_path, monkeypatch)

    # 1. Resolved -> exit 0
    resolved = ActiveChatResult(
        status="resolved",
        profile="work",
        url="https://gemini.google.com/app/abc123",
        uri="gmd://chat/https://gemini.google.com/app/abc123",
        title="Main Chat",
        candidates=(
            ActiveChatCandidate(
                url="https://gemini.google.com/app/abc123",
                uri="gmd://chat/https://gemini.google.com/app/abc123",
                title="Main Chat",
            ),
        ),
    )
    monkeypatch.setattr(cli_browser_mod, "discover_active_chat", lambda _cfg, profile_name=None: resolved)

    res_top = runner.invoke(app, ["active-chat", "--json"])
    assert res_top.exit_code == 0
    data = json.loads(res_top.stdout)
    assert data["status"] == "resolved"
    assert data["uri"] == "gmd://chat/https://gemini.google.com/app/abc123"

    res_text = runner.invoke(app, ["active-chat"])
    assert res_text.exit_code == 0
    assert "uri: gmd://chat/https://gemini.google.com/app/abc123" in res_text.stdout

    res_sub = runner.invoke(app, ["browser", "active-chat", "--json"])
    assert res_sub.exit_code == 0
    assert json.loads(res_sub.stdout)["url"] == "https://gemini.google.com/app/abc123"

    # 2. Ambiguous -> exit 1 + structured JSON
    ambiguous = ActiveChatResult(
        status="ambiguous",
        profile="work",
        reason="multiple matching Gemini chat tabs are open and none is uniquely focused",
        candidates=(
            ActiveChatCandidate(
                url="https://gemini.google.com/app/c1",
                uri="gmd://chat/https://gemini.google.com/app/c1",
                title="One",
            ),
            ActiveChatCandidate(
                url="https://gemini.google.com/app/c2",
                uri="gmd://chat/https://gemini.google.com/app/c2",
                title="Two",
            ),
        ),
    )
    monkeypatch.setattr(cli_browser_mod, "discover_active_chat", lambda _cfg, profile_name=None: ambiguous)
    res_amb = runner.invoke(app, ["active-chat", "--json"])
    assert res_amb.exit_code == 1
    amb_data = json.loads(res_amb.stdout)
    assert amb_data["status"] == "ambiguous"
    assert len(amb_data["candidates"]) == 2

    res_amb_txt = runner.invoke(app, ["active-chat"])
    assert res_amb_txt.exit_code == 1
    assert "status: ambiguous" in res_amb_txt.stdout
    assert "gmd://chat/https://gemini.google.com/app/c1 (One)" in res_amb_txt.stdout

    # 3. Not found -> exit 1 + structured JSON
    not_found = ActiveChatResult(
        status="not_found",
        profile="work",
        reason="no running CDP browser found for profile 'work'",
    )
    monkeypatch.setattr(cli_browser_mod, "discover_active_chat", lambda _cfg, profile_name=None: not_found)
    res_nf = runner.invoke(app, ["active-chat", "--json"])
    assert res_nf.exit_code == 1
    nf_data = json.loads(res_nf.stdout)
    assert nf_data["status"] == "not_found"
    assert nf_data["candidates"] == []

    res_nf_txt = runner.invoke(app, ["active-chat"])
    assert res_nf_txt.exit_code == 1
    assert "status: not_found" in res_nf_txt.stdout


def test_devtools_active_port_fallback_respects_pid_alive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, pdir = _setup_profile(tmp_path, monkeypatch)
    (pdir / "DevToolsActivePort").write_text("9333\n/devtools/browser/abc\n", encoding="utf-8")
    monkeypatch.setattr(ac_mod, "singleton_lock_pid", lambda _d: 43210)

    res = discover_active_chat(cfg, profile_name="work", pid_alive=lambda _pid: False)
    assert res.status == "not_found"


def test_discover_active_chat_forwards_timeout_to_default_focus_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg, pdir = _setup_profile(tmp_path, monkeypatch)
    _write_meta(pdir, pid=os.getpid(), port=9222)
    targets = [
        _page_target("https://gemini.google.com/app/tab_1", title="Tab 1", target_id="t1"),
        _page_target("https://gemini.google.com/app/tab_2", title="Tab 2", target_id="t2"),
    ]
    seen_timeouts: list[float] = []

    def _fake_probe(target: dict[str, Any], *, timeout_s: float = 1.0) -> tuple[bool | None, bool | None]:
        seen_timeouts.append(timeout_s)
        return (target["id"] == "t2", True)

    monkeypatch.setattr(ac_mod, "probe_target_focus_state", _fake_probe)
    res = discover_active_chat(
        cfg,
        profile_name="work",
        timeout_s=2.75,
        targets_fetcher=lambda _port, _t: targets,
    )
    assert res.status == "resolved"
    assert res.url == "https://gemini.google.com/app/tab_2"
    assert seen_timeouts == [2.75, 2.75]


def test_cdp_eval_readonly_rejects_crlf_and_brackets_ipv6_host(monkeypatch: pytest.MonkeyPatch) -> None:
    # CRLF in request path must be rejected before opening a socket
    assert ac_mod._cdp_eval_readonly("ws://127.0.0.1:9222/devtools/page/1\r\nX-Injected: 1", "1+1") is None

    captured_requests: list[bytes] = []

    class _FakeSock:
        def __enter__(self) -> _FakeSock:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def settimeout(self, _timeout: float) -> None:
            return None

        def sendall(self, data: bytes) -> None:
            captured_requests.append(data)

        def recv(self, _n: int) -> bytes:
            return b""

    monkeypatch.setattr(ac_mod.socket, "create_connection", lambda _addr, timeout=None: _FakeSock())
    assert ac_mod._cdp_eval_readonly("ws://[::1]:9222/devtools/page/ipv6", "1+1", timeout_s=0.5) is None
    assert captured_requests
    assert b"Host: [::1]:9222\r\n" in captured_requests[0]
