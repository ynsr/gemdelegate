"""Tests for Task 7: gmd doctor upgrades (MCP registration, tunnel/funnel, page language)."""

from __future__ import annotations

import json
import socket
import threading

import httpx
from typer.testing import CliRunner

from gemdelegate.backend import FakeBackend
from gemdelegate.cli import app
from gemdelegate.config import Config, ProfileConfig
from gemdelegate.doctor import (
    _check_gemini_language,
    _check_mcp_registration,
    _check_tunnel_funnel,
    _check_workspace_roots,
    run_doctor,
)

runner = CliRunner()


def _start_socks5_stub() -> tuple[socket.socket, int]:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]

    def _serve() -> None:
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                break
            with conn:
                data = conn.recv(16)
                if data.startswith(b"\x05"):
                    conn.sendall(b"\x05\x00")

    threading.Thread(target=_serve, daemon=True).start()
    return srv, port


def test_check_gemini_language_en_pass():
    chk = _check_gemini_language("en-US")
    assert chk["name"] == "gemini_language"
    assert chk["status"] == "pass"
    assert chk["ok"] is True
    assert chk["hint"] == ""


def test_check_gemini_language_non_en_warns_with_hint():
    # Review Focus #5: non-English html[lang] -> warn + ok=True + hint
    chk = _check_gemini_language("fa")
    assert chk["name"] == "gemini_language"
    assert chk["status"] == "warn"
    assert chk["ok"] is True
    assert chk["hint"]


def test_check_gemini_language_none_skips():
    chk = _check_gemini_language(None)
    assert chk["name"] == "gemini_language"
    assert chk["status"] == "skip"
    assert chk["ok"] is True


def test_check_tunnel_funnel_empty_skips_with_hint():
    # Review Focus #5: unconfigured Funnel -> skip + ok=True + hint
    chk = _check_tunnel_funnel("")
    assert chk["name"] == "tunnel_funnel"
    assert chk["status"] == "skip"
    assert chk["ok"] is True
    assert chk["hint"]


def test_check_tunnel_funnel_reachable_passes():
    transport = httpx.MockTransport(lambda _req: httpx.Response(200, text="ok"))
    chk = _check_tunnel_funnel("https://example.ts.net/mcp", transport=transport)
    assert chk["name"] == "tunnel_funnel"
    assert chk["status"] == "pass"
    assert chk["ok"] is True


def test_check_tunnel_funnel_unreachable_warns_with_hint():
    def _fail(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    transport = httpx.MockTransport(_fail)
    chk = _check_tunnel_funnel("https://example.ts.net/mcp", transport=transport)
    assert chk["name"] == "tunnel_funnel"
    assert chk["status"] == "warn"
    assert chk["ok"] is True
    assert chk["hint"]


def test_check_mcp_registration_found(tmp_path):
    cfg_file = tmp_path / "mcp_config.json"
    cfg_file.write_text(
        json.dumps({"mcpServers": {"gemdelegate": {"command": "gmd", "args": ["mcp-stdio"]}}}),
        encoding="utf-8",
    )
    chk = _check_mcp_registration(cfg_file)
    assert chk["name"] == "mcp_registration"
    assert chk["status"] == "pass"
    assert chk["ok"] is True


def test_check_mcp_registration_missing_file_warns_with_hint(tmp_path):
    chk = _check_mcp_registration(tmp_path / "does_not_exist.json")
    assert chk["name"] == "mcp_registration"
    assert chk["status"] == "warn"
    assert chk["ok"] is True
    assert chk["hint"]


def test_check_mcp_registration_missing_entry_warns_with_hint(tmp_path):
    cfg_file = tmp_path / "mcp_config.json"
    cfg_file.write_text(json.dumps({"mcpServers": {"other": {"command": "other"}}}), encoding="utf-8")
    chk = _check_mcp_registration(cfg_file)
    assert chk["name"] == "mcp_registration"
    assert chk["status"] == "warn"
    assert chk["ok"] is True
    assert chk["hint"]


def test_check_mcp_registration_defaults_to_antigravity_and_falls_back_to_gembridge(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))

    # Neither exists -> warns referencing default Antigravity path (~/.gemini/config/mcp_config.json)
    missing_chk = _check_mcp_registration()
    expected_primary = tmp_path / ".gemini" / "config" / "mcp_config.json"
    assert missing_chk["status"] == "warn"
    assert missing_chk["ok"] is True
    assert str(expected_primary) in missing_chk["detail"]

    # Fallback ~/.gembridge/mcp_config.json used when primary does not exist
    fallback = tmp_path / ".gembridge" / "mcp_config.json"
    fallback.parent.mkdir(parents=True, exist_ok=True)
    fallback.write_text(
        json.dumps({"mcpServers": {"custom": {"command": "/usr/bin/python", "args": ["mcp-stdio"]}}}),
        encoding="utf-8",
    )
    fb_chk = _check_mcp_registration()
    assert fb_chk["status"] == "pass"
    assert str(fallback) in fb_chk["detail"]

    # Primary ~/.gemini/config/mcp_config.json takes precedence over fallback
    expected_primary.parent.mkdir(parents=True, exist_ok=True)
    expected_primary.write_text(
        json.dumps({"mcpServers": {"gmd": {"command": "/usr/bin/gmd", "args": ["mcp-stdio"]}}}),
        encoding="utf-8",
    )
    primary_chk = _check_mcp_registration()
    assert primary_chk["status"] == "pass"
    assert str(expected_primary) in primary_chk["detail"]


def test_check_mcp_registration_handles_non_list_args(tmp_path):
    cfg_file = tmp_path / "mcp_config.json"
    cfg_file.write_text(
        json.dumps({"mcpServers": {"other": {"command": "python", "args": "mcp-stdio"}}}),
        encoding="utf-8",
    )
    chk = _check_mcp_registration(cfg_file)
    assert chk["status"] == "warn"
    assert chk["ok"] is True


def test_run_doctor_normalized_checks_and_non_english_ok(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    fake_chrome = tmp_path / "chrome"
    fake_chrome.write_text("#!/bin/sh\n", encoding="utf-8")
    pdir = tmp_path / "data" / "profiles" / "p1"
    pdir.mkdir(parents=True, mode=0o700)
    srv, port = _start_socks5_stub()
    try:
        cfg = Config(
            default_profile="p1",
            profiles={
                "p1": ProfileConfig(
                    type="free",
                    user_data_dir=str(pdir),
                    browser_binary=str(fake_chrome),
                )
            },
        )
        cfg.proxy.url = f"socks5://127.0.0.1:{port}"
        cfg.proxy.timezone = "America/New_York"
        cfg.mcp.tunnel_url = ""
        transport = httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"ip": "1.2.3.4", "timezone": "America/New_York"})
        )
        hub_ok = httpx.MockTransport(lambda _req: httpx.Response(200, json={"status": "ok"}))
        ok, checks = run_doctor(
            cfg,
            backend=FakeBackend(authenticated=True, page_lang="de"),
            geoip_transport=transport,
            hub_transport=hub_ok,
            mcp_config_path=tmp_path / "missing_mcp.json",
        )
        assert ok is True
        for chk in checks:
            assert set(chk.keys()) >= {"name", "status", "ok", "detail", "hint"}
            assert chk["status"] in ("pass", "warn", "fail", "skip")
            assert chk["ok"] is (chk["status"] != "fail")
        by_name = {c["name"]: c for c in checks}
        assert by_name["gemini_language"]["status"] == "warn"
        assert by_name["gemini_language"]["ok"] is True
        assert by_name["gemini_language"]["hint"]
        assert by_name["tunnel_funnel"]["status"] == "skip"
        assert by_name["tunnel_funnel"]["ok"] is True
        assert by_name["tunnel_funnel"]["hint"]
        assert by_name["mcp_registration"]["status"] == "warn"
        assert by_name["mcp_registration"]["ok"] is True
    finally:
        srv.close()


def test_cli_doctor_exits_0_with_warn_and_skip(monkeypatch):
    import gemdelegate.cli as cli_mod

    fake_checks = [
        {"name": "deps", "status": "pass", "ok": True, "detail": "8 packages installed", "hint": ""},
        {
            "name": "gemini_language",
            "status": "warn",
            "ok": True,
            "detail": "non-English UI (fa)",
            "hint": "switch Gemini UI to English",
        },
        {
            "name": "tunnel_funnel",
            "status": "skip",
            "ok": True,
            "detail": "mcp.tunnel_url not configured",
            "hint": "set [mcp] tunnel_url",
        },
    ]
    monkeypatch.setattr(cli_mod, "load_config", lambda: Config())
    monkeypatch.setattr(cli_mod, "run_doctor", lambda *a, **kw: (True, fake_checks))

    res = runner.invoke(app, ["doctor"])
    assert res.exit_code == 0
    assert "PASS" in res.stdout
    assert "WARN" in res.stdout
    assert "SKIP" in res.stdout
    assert "switch Gemini UI to English" in res.stdout


def test_cli_doctor_exits_1_on_fail(monkeypatch):
    import gemdelegate.cli as cli_mod

    fake_checks = [
        {"name": "proxy", "status": "fail", "ok": False, "detail": "proxy unreachable", "hint": "start proxy"},
    ]
    monkeypatch.setattr(cli_mod, "load_config", lambda: Config())
    monkeypatch.setattr(cli_mod, "run_doctor", lambda *a, **kw: (False, fake_checks))

    res = runner.invoke(app, ["doctor"])
    assert res.exit_code == 1
    assert "FAIL" in res.stdout
    assert "start proxy" in res.stdout


def test_check_workspace_roots_states(tmp_path):
    home = tmp_path / "home"
    win10 = tmp_path / "win10"
    home.mkdir()
    win10.mkdir()
    overview = httpx.MockTransport(
        lambda _req: httpx.Response(
            200,
            json={"ok": True, "workspace_root": str(home), "extra_roots": {"win10": str(win10)}},
        )
    )

    # Hub unreachable -> skip
    chk_down = _check_workspace_roots({}, health_url="http://127.0.0.1:8787/health", hub_ok=False)
    assert chk_down["name"] == "workspace_roots"
    assert chk_down["status"] == "skip"
    assert chk_down["ok"] is True

    # Overview unavailable -> skip with hint
    no_ov = httpx.MockTransport(lambda _req: httpx.Response(200, json={"status": "ok"}))
    chk_no_ov = _check_workspace_roots({}, health_url="http://127.0.0.1:8787/health", hub_ok=True, transport=no_ov)
    assert chk_no_ov["status"] == "skip"
    assert chk_no_ov["ok"] is True
    assert chk_no_ov["hint"]

    # Empty config -> auto-discovered pass
    chk_auto = _check_workspace_roots({}, health_url="http://127.0.0.1:8787/health", hub_ok=True, transport=overview)
    assert chk_auto["status"] == "pass"
    assert chk_auto["ok"] is True
    assert "auto-discovered" in chk_auto["detail"]

    # Whitespace-only config entries -> treated as empty (auto-discovered pass, no false drift)
    chk_blank = _check_workspace_roots(
        {"": "   ", "@dev": ""},
        health_url="http://127.0.0.1:8787/health",
        hub_ok=True,
        transport=overview,
    )
    assert chk_blank["status"] == "pass"
    assert chk_blank["ok"] is True
    assert "auto-discovered" in chk_blank["detail"]

    # Matching explicit config -> pass
    chk_match = _check_workspace_roots(
        {"": str(home), "@win10": str(win10)},
        health_url="http://127.0.0.1:8787/health",
        hub_ok=True,
        transport=overview,
    )
    assert chk_match["status"] == "pass"
    assert chk_match["ok"] is True

    # Drifting explicit config -> warn with ok=True and hint
    chk_drift = _check_workspace_roots(
        {"": str(home / "projects"), "@dev": str(home / "dev")},
        health_url="http://127.0.0.1:8787/health",
        hub_ok=True,
        transport=overview,
    )
    assert chk_drift["status"] == "warn"
    assert chk_drift["ok"] is True
    assert "@dev" in chk_drift["detail"]
    assert chk_drift["hint"]
