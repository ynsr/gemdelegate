"""Unit tests for doctor.py."""

from __future__ import annotations

import socket
import threading
from pathlib import Path

import httpx

from gemdelegate.backend import FakeBackend
from gemdelegate.config import Config, ProfileConfig
from gemdelegate.doctor import run_doctor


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


def test_doctor_reports_missing_when_proxy_down(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    pdir = tmp_path / "data" / "profiles" / "p1"
    cfg = Config(default_profile="p1", profiles={"p1": ProfileConfig(type="free", user_data_dir=str(pdir))})
    cfg.proxy.url = "socks5://127.0.0.1:1"
    cfg.mcp.enabled = False
    ok, checks = run_doctor(cfg, backend=FakeBackend())
    assert ok is False
    assert any(c["name"] == "proxy" and c["ok"] is False for c in checks)


def test_doctor_reports_ok_when_proxy_tz_and_auth_pass(monkeypatch, tmp_path):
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
        transport = httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"ip": "1.2.3.4", "timezone": "America/New_York"})
        )
        hub_ok = httpx.MockTransport(lambda _req: httpx.Response(200, json={"status": "ok"}))
        ok, checks = run_doctor(
            cfg,
            backend=FakeBackend(authenticated=True),
            geoip_transport=transport,
            hub_transport=hub_ok,
        )
        assert ok is True
        assert any(c["name"] == "chromium" and c["ok"] is True for c in checks)
        assert any(c["name"] == "profile_perms" and c["ok"] is True for c in checks)
        assert any(c["name"] == "proxy" and c["ok"] is True for c in checks)
        assert any(c["name"] == "timezone" and c["ok"] is True for c in checks)
        assert any(c["name"] == "auth" and c["ok"] is True for c in checks)
        assert any(c["name"] == "gembridge_hub" and c["ok"] is True for c in checks)
    finally:
        srv.close()


def test_doctor_fails_on_zero_profiles_bad_perms_and_missing_chromium(monkeypatch, tmp_path):
    import stat

    import gemdelegate.doctor as doctor_mod

    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(doctor_mod, "_find_playwright_chromium", lambda: "")
    monkeypatch.setattr(doctor_mod, "resolve_browser_binary", lambda configured="", pw="": configured or pw)

    # Zero profiles -> must fail with profile check and missing chromium
    cfg_empty = Config(default_profile="", profiles={})
    cfg_empty.proxy.url = "socks5://127.0.0.1:1"
    cfg_empty.mcp.enabled = False
    ok_empty, checks_empty = run_doctor(cfg_empty, backend=FakeBackend())
    assert ok_empty is False
    assert any(c["name"] == "profile" and c["ok"] is False for c in checks_empty)
    assert any(c["name"] == "chromium" and c["ok"] is False for c in checks_empty)

    # Profile dir with 0o755 -> fails read-only check without mutating mode
    bad_dir = tmp_path / "data" / "profiles" / "bad_profile"
    bad_dir.parent.mkdir(parents=True, exist_ok=True)
    bad_dir.mkdir()
    bad_dir.chmod(0o755)
    cfg_bad = Config(
        default_profile="p1",
        profiles={"p1": ProfileConfig(type="free", user_data_dir=str(bad_dir))},
    )
    cfg_bad.proxy.url = "socks5://127.0.0.1:1"
    cfg_bad.mcp.enabled = False
    ok_bad, checks_bad = run_doctor(cfg_bad, backend=FakeBackend())
    assert ok_bad is False
    assert any(c["name"] == "profile_perms" and c["ok"] is False for c in checks_bad)
    assert stat.S_IMODE(bad_dir.stat().st_mode) == 0o755


def test_doctor_redacts_proxy_shows_country_and_brave_advisory(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    fake_brave = tmp_path / "brave-browser"
    fake_brave.write_text("#!/bin/sh\n", encoding="utf-8")
    pdir = tmp_path / "data" / "profiles" / "p1"
    pdir.mkdir(parents=True, mode=0o700)
    srv, port = _start_socks5_stub()
    try:
        cfg = Config(
            default_profile="p1",
            profiles={
                "p1": ProfileConfig(
                    type="paid",
                    user_data_dir=str(pdir),
                    browser_binary=str(fake_brave),
                    expected_country="US",
                )
            },
        )
        cfg.proxy.url = f"socks5://alice:supersecret@127.0.0.1:{port}"
        cfg.proxy.timezone = "America/New_York"
        transport = httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                json={"ip": "1.2.3.4", "timezone": "America/New_York", "country_code": "US"},
            )
        )
        hub_ok = httpx.MockTransport(lambda _req: httpx.Response(200, json={"status": "ok"}))
        ok, checks = run_doctor(
            cfg,
            backend=FakeBackend(authenticated=True),
            geoip_transport=transport,
            hub_transport=hub_ok,
        )
        assert ok is True
        by_name = {c["name"]: c for c in checks}
        assert "alice" not in by_name["proxy"]["detail"]
        assert "supersecret" not in by_name["proxy"]["detail"]
        assert "country=US" in by_name["timezone"]["detail"]
        assert by_name["brave_fingerprint"]["ok"] is True
        assert "Brave" in by_name["brave_fingerprint"]["detail"]

        # When GemBridge hub is down and mcp.enabled=True -> gembridge_hub fails
        hub_down = httpx.MockTransport(lambda _req: httpx.Response(503, text="down"))
        ok_down, checks_down = run_doctor(
            cfg,
            backend=FakeBackend(authenticated=True),
            geoip_transport=transport,
            hub_transport=hub_down,
        )
        assert ok_down is False
        assert any(c["name"] == "gembridge_hub" and c["ok"] is False for c in checks_down)
    finally:
        srv.close()


def test_doctor_browser_flags_check_warns_on_stale_running_browser(tmp_path: Path, monkeypatch) -> None:
    import os

    from gemdelegate.browser_cdp import compute_launch_flags_hash
    from gemdelegate.config import Config, ProfileConfig, resolve_profile_dir
    from gemdelegate.doctor import _check_browser_flags
    from gemdelegate.locking import BrowserMetadata, ensure_profile_dir, write_browser_metadata

    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    cfg = Config(profiles={"work": ProfileConfig(type="paid", password_store="basic")})
    pdir = resolve_profile_dir("work", cfg.profiles["work"])
    ensure_profile_dir(pdir)

    # No running browser -> pass
    chk_none = _check_browser_flags(cfg)
    assert chk_none["status"] == "pass"

    # Running browser with legacy/empty launch_flags_hash -> warn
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
    chk_stale = _check_browser_flags(cfg)
    assert chk_stale["status"] == "warn"
    assert "work" in chk_stale["detail"]
    assert "--profile work" in chk_stale["hint"]

    # Two stale profiles -> hint suggests --all
    cfg_multi = Config(
        profiles={
            "work": ProfileConfig(type="paid", password_store="basic"),
            "personal": ProfileConfig(type="free", password_store="basic"),
        }
    )
    pdir2 = resolve_profile_dir("personal", cfg_multi.profiles["personal"])
    ensure_profile_dir(pdir2)
    write_browser_metadata(
        pdir2,
        BrowserMetadata(
            pid=os.getpid(),
            ws_url="ws://127.0.0.1:9223/devtools/browser/2",
            proxy_url="socks5://127.0.0.1:1080",
            timezone="UTC",
            headed=True,
            launch_flags_hash="",
        ),
    )
    chk_multi = _check_browser_flags(cfg_multi)
    assert chk_multi["status"] == "warn"
    assert "--all" in chk_multi["hint"]

    # Running browser with matching launch_flags_hash -> pass
    write_browser_metadata(
        pdir,
        BrowserMetadata(
            pid=os.getpid(),
            ws_url="ws://127.0.0.1:9222/devtools/browser/1",
            proxy_url="socks5://127.0.0.1:1080",
            timezone="UTC",
            headed=True,
            launch_flags_hash=compute_launch_flags_hash(extra_args=[], password_store="basic"),
        ),
    )
    chk_ok = _check_browser_flags(cfg)
    assert chk_ok["status"] == "pass"
    assert "up to date" in chk_ok["detail"]


def test_doctor_keyring_env_check_warns_without_dbus(monkeypatch) -> None:
    from gemdelegate.config import Config, ProfileConfig
    from gemdelegate.doctor import _check_keyring_env

    monkeypatch.setattr("gemdelegate.browser_cdp.sys.platform", "linux")
    cfg_auto = Config(profiles={"work": ProfileConfig(type="paid", password_store="auto")})

    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    chk_warn = _check_keyring_env(cfg_auto)
    assert chk_warn["status"] == "warn"
    assert "work" in chk_warn["detail"]

    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
    chk_ok = _check_keyring_env(cfg_auto)
    assert chk_ok["status"] == "pass"
