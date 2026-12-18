"""inspect_runner.py: `inspect-dom` orchestration (headed CDP, zero prompts)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import httpx
from filelock import FileLock, Timeout

from .backend import GEMINI_APP_URL, PlaywrightBackend
from .browser_cdp import ensure_cdp_browser, resolve_browser_binary
from .browser_reaper import clear_runner_lease, spawn_idle_reaper, write_runner_lease
from .config import Config, ProfileConfig
from .dom_inspect import (
    CONFIG_FIELDS,
    IDENTITY_FIELD,
    IDENTITY_SELECTORS,
    InspectReport,
    build_report,
    dump_sanitized_dom,
    proposals,
    write_selectors_config,
)
from .errors import GemdelegateError
from .locking import active_slot_count, read_browser_metadata, touch_browser_last_used, try_acquire_slot
from .pool import resolve_profile_for_status
from .proxy import redact_proxy_url, resolve_proxy_url, verify_proxy_running
from .safety import assert_profile_not_halted
from .timezone import resolve_expected_country, resolve_expected_timezone, verify_timezone

InspectFn = Callable[..., Coroutine[Any, Any, tuple[InspectReport, str]]]


def configured_selectors(be: PlaywrightBackend) -> dict[str, tuple[str, ...]]:
    conf = {name: tuple(getattr(be.selectors, name)) for name in CONFIG_FIELDS}
    conf[IDENTITY_FIELD] = IDENTITY_SELECTORS
    return conf


def _probe_browser_lock(profile_dir: Path, profile_name: str) -> None:
    lock = FileLock(str(profile_dir / ".browser.lock"), timeout=0)
    try:
        lock.acquire()
    except Timeout as exc:
        raise GemdelegateError(
            "PROFILE_BUSY",
            f"profile {profile_name!r} browser lock is busy",
            "wait for active browser operations to finish before running `gmd inspect-dom`",
        ) from exc
    lock.release()


async def browse_and_inspect(
    be: PlaywrightBackend,
    *,
    profile_name: str,
    profile_dir: Path,
    prof: ProfileConfig,
    cfg: Config,
    proxy_url: str,
    timezone: str,
) -> tuple[InspectReport, str]:
    """Headed CDP only. Acquire slot, verify halt/page state/identity BEFORE reading any DOM."""
    from playwright.async_api import async_playwright

    assert_profile_not_halted(profile_dir, profile_name)
    lease = try_acquire_slot(profile_dir, prof.max_concurrency)
    if lease is None:
        raise GemdelegateError(
            "PROFILE_BUSY",
            f"profile {profile_name!r} has active requests; cannot inspect DOM concurrently",
            "wait for active requests to finish before running `gmd inspect-dom`",
        )
    write_runner_lease(profile_dir)

    page: Any = None
    resp_handler: Callable[[Any], None] | None = None
    reuse_tab = cfg.browser.keep_alive and prof.max_concurrency <= 1
    authenticated = False
    browser_touched = False
    http_statuses: list[tuple[str, int]] = []
    try:
        _probe_browser_lock(profile_dir, profile_name)
        if (
            prof.max_concurrency > 1
            and active_slot_count(profile_dir, prof.max_concurrency) > 1
            and (active_meta := read_browser_metadata(profile_dir)) is not None
            and (
                not active_meta.headed
                or active_meta.proxy_url != redact_proxy_url(proxy_url)
                or active_meta.timezone != timezone
            )
        ):
            raise GemdelegateError(
                "PROFILE_BUSY",
                f"profile {profile_name!r} has active requests on an incompatible browser session",
                "wait for active requests to finish before running `gmd inspect-dom`",
            )
        async with async_playwright() as p:
            exe = resolve_browser_binary(prof.browser_binary, p.chromium.executable_path)
            meta = ensure_cdp_browser(
                profile_dir, proxy_url=proxy_url, timezone=timezone, headed=True,
                browser_binary=exe, extra_args=prof.extra_args,
                max_concurrency=prof.max_concurrency, password_store=prof.password_store,
            )
            browser_touched = True
            browser = await p.chromium.connect_over_cdp(meta.ws_url)
            try:
                page, _ = await be._acquire_page(
                    browser, timezone, webrtc_js_patch=cfg.browser.webrtc_js_patch, reuse_tab=reuse_tab
                )
                if hasattr(page, "on"):
                    def _on_response(resp: Any) -> None:
                        status = getattr(resp, "status", 0)
                        if status in (403, 429):
                            http_statuses.append((str(getattr(resp, "url", "")), int(status)))

                    resp_handler = _on_response
                    page.on("response", _on_response)

                inspect_deadline = time.monotonic() + max(1.0, cfg.limits.page_load_timeout_s)
                await page.goto(
                    GEMINI_APP_URL,
                    wait_until="domcontentloaded",
                    timeout=max(1000, int(cfg.limits.page_load_timeout_s * 1000)),
                )
                await be._check_page_state(page, http_statuses)
                await be._wait_for_page_identity(
                    page,
                    profile_dir,
                    cfg.forbidden_emails_sha256,
                    timeout_s=max(1.0, inspect_deadline - time.monotonic()),
                    http_statuses=http_statuses,
                )
                await be._first_visible(
                    page,
                    be.selectors.composer,
                    timeout_ms=max(1000, int(max(0.0, inspect_deadline - time.monotonic()) * 1000)),
                )
                await be._check_page_state(page, http_statuses)
                authenticated = True
                return await build_report(page, configured_selectors(be), profile=profile_name)
            finally:
                if page is not None and resp_handler is not None and hasattr(page, "remove_listener"):
                    with contextlib.suppress(Exception):
                        page.remove_listener("response", resp_handler)
                if page is not None and not reuse_tab:
                    with contextlib.suppress(Exception):
                        await page.close()
                with contextlib.suppress(Exception):
                    await browser.close()
    finally:
        clear_runner_lease(profile_dir, pid=os.getpid())
        lease.release()
        if browser_touched and (not cfg.browser.keep_alive or not authenticated):
            be.shutdown_if_idle(profile_dir, prof.max_concurrency)
        elif browser_touched and cfg.browser.keep_alive and authenticated:
            touch_browser_last_used(profile_dir)
            spawn_idle_reaper(
                profile_dir,
                max_concurrency=prof.max_concurrency,
                idle_stop_s=cfg.browser.idle_stop_s,
                watchdog_pct=cfg.browser.idle_cpu_watchdog_pct,
                watchdog_s=cfg.browser.idle_cpu_watchdog_s,
            )


def execute_inspect(
    cfg: Config,
    *,
    profile_name: str | None = None,
    cli_proxy: str | None = None,
    cli_timezone: str | None = None,
    refresh_timezone: bool = False,
    dump_dom: Path | None = None,
    write_config: bool = False,
    backend: PlaywrightBackend | None = None,
    inspector: InspectFn | None = None,
    geoip_transport: httpx.BaseTransport | None = None,
) -> InspectReport:
    name, prof, pdir = resolve_profile_for_status(cfg, profile_name=profile_name)
    if not prof.enabled:
        raise GemdelegateError(
            "NO_PROFILE_AVAILABLE",
            f"profile {name!r} is disabled",
            f"run `gmd profile update {name} --enable` or choose another profile with --profile",
        )
    assert_profile_not_halted(pdir, name)
    proxy_url = resolve_proxy_url(cli_proxy, prof, cfg)
    verify_proxy_running(proxy_url, timeout_s=cfg.proxy.connect_timeout_s)
    tz_res = verify_timezone(
        proxy_url,
        resolve_expected_timezone(cli_timezone, prof, cfg),
        cfg,
        expected_country=resolve_expected_country(prof, cfg),
        refresh=refresh_timezone,
        transport=geoip_transport,
    )
    be = backend or PlaywrightBackend(cfg.selectors)
    run = inspector or browse_and_inspect
    report, sanitized = asyncio.run(
        run(be, profile_name=name, profile_dir=pdir, prof=prof, cfg=cfg, proxy_url=proxy_url, timezone=tz_res.active_tz)
    )
    if dump_dom is not None:
        report.dump_path = str(dump_sanitized_dom(sanitized, dump_dom, "gemini-dom-inspect"))
    if write_config:
        props = proposals(report)
        if props:
            report.config_written = str(write_selectors_config(props))
    return report
