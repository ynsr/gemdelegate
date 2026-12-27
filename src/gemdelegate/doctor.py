"""doctor.py: environment, proxy, timezone, and profile health checks."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import stat
from pathlib import Path
from typing import Any, Literal

import httpx

from .backend import GeminiBackend, PlaywrightBackend
from .browser_cdp import (
    check_brave_fingerprinting_note,
    has_missing_keyring_env,
    has_stale_launch_flags,
    resolve_browser_binary,
)
from .browser_reaper import (
    find_profile_browser_pids,
    read_proc_table,
    read_runner_lease,
    spawn_idle_reaper,
)
from .config import Config, ProfileConfig, resolve_profile_dir
from .errors import GemdelegateError
from .locking import active_slot_count, is_pid_alive, read_browser_metadata, touch_browser_last_used
from .proxy import redact_proxy_url, resolve_proxy_url, verify_proxy_running
from .setup_mcp import default_antigravity_mcp_config
from .task_queue import (
    check_gembridge_health,
    detect_workspace_roots_drift,
    fetch_gembridge_workspace_roots,
    normalize_workspace_roots,
)
from .timezone import resolve_expected_country, resolve_expected_timezone, verify_timezone

CheckStatus = Literal["pass", "warn", "fail", "skip"]

_REQUIRED_DEPS = (
    "typer",
    "httpx",
    "pydantic",
    "platformdirs",
    "rich",
    "filelock",
    "tomli_w",
    "playwright",
)


def _make_check(name: str, status: CheckStatus, detail: str, hint: str = "") -> dict[str, Any]:
    return {
        "name": name,
        "status": status,
        "ok": status != "fail",
        "detail": detail,
        "hint": hint,
    }


def _check_deps() -> dict[str, Any]:
    missing: list[str] = []
    for dep in _REQUIRED_DEPS:
        try:
            if importlib.util.find_spec(dep) is None:
                missing.append(dep)
        except (ImportError, ValueError):
            missing.append(dep)
    if missing:
        return _make_check("deps", "fail", f"missing: {', '.join(missing)}", hint="run `uv sync`")
    return _make_check("deps", "pass", f"{len(_REQUIRED_DEPS)} packages installed")


def _find_playwright_chromium() -> str:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            return str(p.chromium.executable_path or "")
    except Exception:
        return ""


def _check_chromium(picked: tuple[str, ProfileConfig] | None) -> dict[str, Any]:
    configured = picked[1].browser_binary if picked is not None else ""
    if configured:
        if Path(configured).is_file():
            return _make_check("chromium", "pass", configured)
        return _make_check(
            "chromium",
            "fail",
            f"configured browser_binary not found: {configured}",
            hint="update browser_binary in config.toml or install Chromium",
        )
    exe = resolve_browser_binary("", _find_playwright_chromium())
    if exe and Path(exe).is_file():
        return _make_check("chromium", "pass", exe)
    return _make_check(
        "chromium",
        "fail",
        "Chromium binary not found (install google-chrome or run `playwright install chromium`)",
        hint="install google-chrome or run `playwright install chromium`",
    )


def _check_browser_flags(cfg: Config) -> dict[str, Any]:
    stale: list[str] = []
    stale_names: list[str] = []
    running = 0
    for name, prof in cfg.profiles.items():
        pdir = resolve_profile_dir(name, prof)
        meta = read_browser_metadata(pdir)
        if meta is None:
            continue
        running += 1
        if has_stale_launch_flags(meta, extra_args=prof.extra_args, password_store=prof.password_store):
            stale.append(f"{name} (pid={meta.pid})")
            stale_names.append(name)
    if stale:
        stop_cmd = (
            f"gmd browser stop --profile {stale_names[0]}"
            if len(stale_names) == 1
            else "gmd browser stop --all"
        )
        return _make_check(
            "browser_flags",
            "warn",
            f"running browser(s) using outdated launch flags: {', '.join(stale)}",
            hint=f"run `{stop_cmd}` when convenient so Chrome restarts with current launch flags",
        )
    if running == 0:
        return _make_check("browser_flags", "pass", "no running managed browser")
    return _make_check("browser_flags", "pass", f"{running} running managed browser(s) up to date")


def _check_browser_idle(cfg: Config) -> dict[str, Any]:
    import time

    proc_table = read_proc_table()
    now = time.time()
    issues: list[str] = []
    for name, prof in cfg.profiles.items():
        pdir = resolve_profile_dir(name, prof)
        slots = active_slot_count(pdir, prof.max_concurrency)
        if slots > 0:
            continue
        meta = read_browser_metadata(pdir)
        pids = find_profile_browser_pids(pdir, proc_table=proc_table)
        lease = read_runner_lease(pdir)
        dead_lease = lease is not None and not is_pid_alive(lease.pid)
        if meta is None and pids:
            issues.append(f"{name} (orphaned pid={pids[0]})")
        elif meta is not None and dead_lease:
            issues.append(f"{name} (dead runner lease, pid={meta.pid})")
        elif (
            meta is not None
            and cfg.browser.idle_stop_s > 0
            and meta.last_used_at is not None
            and (now - meta.last_used_at) >= cfg.browser.idle_stop_s
        ):
            age = int(now - meta.last_used_at)
            issues.append(f"{name} (idle {age}s >= {cfg.browser.idle_stop_s}s, pid={meta.pid})")
    if issues:
        return _make_check(
            "browser_idle",
            "warn",
            f"orphaned or idle-expired browser(s): {', '.join(issues)}",
            hint="run `gmd browser reap` (or `gmd browser stop --all`) to reclaim idle/orphaned Chrome processes",
        )
    return _make_check("browser_idle", "pass", "no orphaned or idle-expired profile browsers")


def _check_profile_permissions(cfg: Config) -> dict[str, Any]:
    bad: list[str] = []
    checked = 0
    for name, prof in cfg.profiles.items():
        pdir = resolve_profile_dir(name, prof)
        if not pdir.exists():
            continue
        checked += 1
        mode = stat.S_IMODE(pdir.stat().st_mode)
        if mode != 0o700:
            bad.append(f"{name}: {oct(mode)} (expected 0o700)")
    if bad:
        return _make_check(
            "profile_perms",
            "fail",
            "; ".join(bad),
            hint="run `chmod 700 <profile_dir>` on affected profile directories",
        )
    return _make_check("profile_perms", "pass", f"{checked} existing profile dir(s) verified 0o700")


def _check_keyring_env(cfg: Config) -> dict[str, Any]:
    affected = [
        name
        for name, prof in cfg.profiles.items()
        if prof.enabled and has_missing_keyring_env(prof.password_store)
    ]
    if affected:
        joined = ", ".join(affected)
        return _make_check(
            "keyring_env",
            "warn",
            f"profile(s) use password_store='auto' without DBUS_SESSION_BUS_ADDRESS: {joined}",
            hint="run from a desktop session, set DBUS_SESSION_BUS_ADDRESS, or set password_store = 'basic'",
        )
    return _make_check("keyring_env", "pass", "keyring environment ok")


def _check_mcp_registration(mcp_config_path: Path | None = None) -> dict[str, Any]:
    if mcp_config_path is not None:
        path = mcp_config_path
    else:
        primary = default_antigravity_mcp_config()
        fallback = Path.home() / ".gembridge" / "mcp_config.json"
        path = primary if (primary.exists() or not fallback.is_file()) else fallback
    if not path.is_file():
        return _make_check(
            "mcp_registration",
            "warn",
            f"MCP config not found at {path}",
            hint="run `gmd setup` or register gemdelegate (`gmd mcp-stdio`) in your MCP config",
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return _make_check(
            "mcp_registration",
            "warn",
            f"failed to read MCP config {path}: {exc}",
            hint="fix or regenerate your MCP config JSON",
        )
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    candidates = servers if isinstance(servers, dict) else (data if isinstance(data, dict) else {})
    for key, val in candidates.items():
        k_low = str(key).lower()
        if "gemdelegate" in k_low or k_low == "gmd":
            return _make_check("mcp_registration", "pass", f"gemdelegate registered in {path}")
        if isinstance(val, dict):
            cmd = str(val.get("command", "")).lower()
            raw_args = val.get("args")
            args_list = raw_args if isinstance(raw_args, list) else []
            args_str = " ".join(str(a).lower() for a in args_list)
            if "gemdelegate" in cmd or "gmd" in cmd or "mcp-stdio" in args_str:
                return _make_check("mcp_registration", "pass", f"gemdelegate registered in {path}")
    return _make_check(
        "mcp_registration",
        "warn",
        f"gemdelegate not registered in {path}",
        hint="add gemdelegate (`gmd mcp-stdio`) to mcpServers in your MCP config",
    )


def _check_tunnel_funnel(
    tunnel_url: str,
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    url = tunnel_url.strip()
    if not url:
        return _make_check(
            "tunnel_funnel",
            "skip",
            "mcp.tunnel_url not configured",
            hint="set [mcp] tunnel_url in config.toml if using Tailscale Funnel or a reverse tunnel",
        )
    try:
        with httpx.Client(transport=transport, timeout=5.0, follow_redirects=False) as client:
            resp = client.get(url)
    except (httpx.HTTPError, OSError) as exc:
        return _make_check(
            "tunnel_funnel",
            "warn",
            f"{url} unreachable: {exc}",
            hint="verify Tailscale Funnel or tunnel service is running and reachable",
        )
    if (200 <= resp.status_code < 400) or resp.status_code in (401, 405):
        return _make_check("tunnel_funnel", "pass", f"{url} reachable (HTTP {resp.status_code})")
    return _make_check(
        "tunnel_funnel",
        "warn",
        f"{url} returned HTTP {resp.status_code}",
        hint="verify Tailscale Funnel or tunnel service is forwarding to GemBridge",
    )


def _check_gemini_language(lang: str | None) -> dict[str, Any]:
    if lang is None or not lang.strip():
        return _make_check(
            "gemini_language",
            "skip",
            "page language not detected",
            hint="authenticate a profile so doctor can inspect Gemini html[lang]",
        )
    cleaned = lang.strip()
    if cleaned.lower().startswith("en"):
        return _make_check("gemini_language", "pass", f"html[lang]={cleaned!r}")
    return _make_check(
        "gemini_language",
        "warn",
        f"non-English Gemini UI detected (html[lang]={cleaned!r})",
        hint="switch Google/Gemini account language to English (en) for reliable DOM selectors",
    )


def _pick_profile(cfg: Config) -> tuple[str, ProfileConfig] | None:
    if cfg.default_profile and cfg.default_profile in cfg.profiles:
        return cfg.default_profile, cfg.profiles[cfg.default_profile]
    for name, prof in cfg.profiles.items():
        if prof.enabled:
            return name, prof
    return None


def _check_workspace_roots(
    configured: dict[str, str],
    *,
    health_url: str,
    hub_ok: bool,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    if not hub_ok:
        return _make_check(
            "workspace_roots",
            "skip",
            "GemBridge hub unreachable; cannot verify workspace roots",
        )
    live_roots, detail = fetch_gembridge_workspace_roots(health_url, transport=transport)
    if live_roots is None:
        return _make_check(
            "workspace_roots",
            "skip",
            f"live workspace roots unavailable ({detail})",
            hint="ensure GemBridge local overview endpoint is reachable or configure [mcp.workspace_roots] explicitly",
        )
    if not normalize_workspace_roots(configured):
        roots_desc = ", ".join(f"{k or 'primary'}={v}" for k, v in sorted(live_roots.items()))
        return _make_check(
            "workspace_roots",
            "pass",
            f"auto-discovered from GemBridge ({roots_desc})",
        )
    drift = detect_workspace_roots_drift(configured, live_roots)
    if drift:
        return _make_check(
            "workspace_roots",
            "warn",
            f"drift vs GemBridge: {'; '.join(drift)}",
            hint="update [mcp.workspace_roots] in config.toml to match GemBridge or clear it to auto-discover",
        )
    return _make_check(
        "workspace_roots",
        "pass",
        "matches GemBridge workspace_root and extra_roots",
    )


def run_doctor(
    cfg: Config,
    *,
    refresh_timezone: bool = False,
    backend: GeminiBackend | None = None,
    geoip_transport: httpx.BaseTransport | None = None,
    hub_transport: httpx.BaseTransport | None = None,
    tunnel_transport: httpx.BaseTransport | None = None,
    mcp_config_path: Path | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """Run health checks and return (all_ok, checks)."""
    picked = _pick_profile(cfg)
    prof_cfg = picked[1] if picked else None

    chromium_chk = _check_chromium(picked)
    checks: list[dict[str, Any]] = [
        _check_deps(),
        chromium_chk,
    ]
    if chromium_chk["ok"]:
        brave_note = check_brave_fingerprinting_note(str(chromium_chk["detail"]))
        if brave_note:
            checks.append(_make_check("brave_fingerprint", "warn", brave_note))
    checks.extend(
        [
            _make_check("config", "pass", f"{len(cfg.profiles)} profile(s) configured"),
            _check_profile_permissions(cfg),
            _check_browser_flags(cfg),
            _check_browser_idle(cfg),
            _check_keyring_env(cfg),
        ]
    )

    if picked is None:
        checks.append(
            _make_check(
                "profile",
                "fail",
                "no enabled profile configured (run `gemdelegate profile add ...`)",
                hint="run `gmd profile add <name>`",
            )
        )

    proxy_url = ""
    proxy_ok = False
    try:
        proxy_url = resolve_proxy_url(None, prof_cfg, cfg)
        verify_proxy_running(proxy_url, timeout_s=cfg.proxy.connect_timeout_s)
        proxy_ok = True
        checks.append(_make_check("proxy", "pass", redact_proxy_url(proxy_url)))
    except GemdelegateError as exc:
        checks.append(_make_check("proxy", "fail", exc.message, hint=exc.hint or ""))

    active_tz = ""
    if proxy_ok:
        try:
            expected_tz = resolve_expected_timezone(None, prof_cfg, cfg)
            expected_country = resolve_expected_country(prof_cfg, cfg)
            tz_res = verify_timezone(
                proxy_url,
                expected_tz,
                cfg,
                expected_country=expected_country,
                refresh=refresh_timezone,
                transport=geoip_transport,
            )
            active_tz = tz_res.active_tz
            country_part = f", country={tz_res.country}" if tz_res.country else ""
            tz_detail = f"{tz_res.active_tz} (detected={tz_res.detected_tz}, source={tz_res.source}{country_part})"
            checks.append(_make_check("timezone", "pass", tz_detail))
        except GemdelegateError as exc:
            checks.append(_make_check("timezone", "fail", exc.message, hint=exc.hint or ""))

    if picked and proxy_ok and active_tz:
        prof_name, prof = picked
        try:
            pdir = resolve_profile_dir(prof_name, prof)
            be = backend or PlaywrightBackend(cfg.selectors)
            authed = asyncio.run(
                be.probe_auth(
                    profile_dir=pdir,
                    proxy_url=proxy_url,
                    timezone=active_tz,
                    max_concurrency=prof.max_concurrency,
                    browser_binary=prof.browser_binary,
                    extra_args=prof.extra_args,
                    password_store=prof.password_store,
                    headed=cfg.browser.headed_default,
                    keep_alive=cfg.browser.keep_alive,
                    webrtc_js_patch=cfg.browser.webrtc_js_patch,
                    page_load_timeout_s=float(cfg.limits.page_load_timeout_s),
                    profile_name=prof_name,
                )
            )
            if cfg.browser.keep_alive and authed:
                touch_browser_last_used(pdir)
                spawn_idle_reaper(
                    pdir,
                    max_concurrency=prof.max_concurrency,
                    idle_stop_s=cfg.browser.idle_stop_s,
                    watchdog_pct=cfg.browser.idle_cpu_watchdog_pct,
                    watchdog_s=cfg.browser.idle_cpu_watchdog_s,
                )
            checks.append(
                _make_check(
                    "auth",
                    "pass" if authed else "fail",
                    f"profile {prof_name!r} {'authenticated' if authed else 'not authenticated'}",
                    hint="" if authed else f"run `gmd login --profile {prof_name}`",
                )
            )
            checks.append(_check_gemini_language(getattr(be, "last_page_lang", None)))
        except GemdelegateError as exc:
            checks.append(_make_check("auth", "fail", exc.message, hint=exc.hint or ""))

    if cfg.mcp.enabled:
        hub_ok, hub_detail = check_gembridge_health(cfg.mcp.gembridge_health_url, transport=hub_transport)
        checks.append(
            _make_check(
                "gembridge_hub",
                "pass" if hub_ok else "fail",
                hub_detail,
                hint="" if hub_ok else "start GemBridge or disable [mcp] in config.toml",
            )
        )
        checks.append(
            _check_workspace_roots(
                cfg.mcp.workspace_roots,
                health_url=cfg.mcp.gembridge_health_url,
                hub_ok=hub_ok,
                transport=hub_transport,
            )
        )
        checks.append(_check_mcp_registration(mcp_config_path))
        checks.append(_check_tunnel_funnel(cfg.mcp.tunnel_url, transport=tunnel_transport))

    return all(bool(c["ok"]) for c in checks), checks
