"""Prompt-free live UI smoke test against a running managed Chrome CDP session.

Run with:
    make live-smoke
or:
    GEMDELEGATE_LIVE_PROFILE=bs-90 uv run pytest -o addopts="-q -s" -m live tests/test_live_smoke.py
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time

import pytest

from gemdelegate.backend import GEMINI_APP_URL, PlaywrightBackend
from gemdelegate.browser_cdp import has_stale_launch_flags, is_cdp_endpoint_alive
from gemdelegate.config import ProfileConfig, load_config, resolve_profile_dir
from gemdelegate.dom_extract import ensure_ui_mode, probe_raf_active
from gemdelegate.locking import read_browser_metadata


def _pick_live_profile() -> tuple[str, ProfileConfig]:
    cfg = load_config()
    override = os.environ.get("GEMDELEGATE_LIVE_PROFILE", "").strip()
    if override:
        if override not in cfg.profiles:
            pytest.skip(f"GEMDELEGATE_LIVE_PROFILE={override!r} not found in config")
        return override, cfg.profiles[override]
    if cfg.default_profile and cfg.default_profile in cfg.profiles:
        return cfg.default_profile, cfg.profiles[cfg.default_profile]
    for name, prof in cfg.profiles.items():
        if prof.enabled:
            return name, prof
    pytest.skip("no enabled profile configured for live UI smoke test")


@pytest.mark.live
def test_live_gemini_ui_smoke() -> None:
    """Verify composer hydration, Task/Chat mode toggling, and CDP flags without sending any prompt."""
    from playwright.async_api import async_playwright

    cfg = load_config()
    prof_name, prof = _pick_live_profile()
    pdir = resolve_profile_dir(prof_name, prof)
    meta = read_browser_metadata(pdir)
    if meta is None or not is_cdp_endpoint_alive(meta.ws_url):
        pytest.skip(f"no live managed CDP browser running for profile {prof_name!r}")

    stale = has_stale_launch_flags(
        meta,
        extra_args=prof.extra_args,
        password_store=prof.password_store,
    )
    if stale:
        print(
            f"\n[live-smoke] warning: profile {prof_name!r} (pid={meta.pid}) is running with older launch flags; "
            f"run `gmd browser stop --profile {prof_name}` when convenient"
        )

    be = PlaywrightBackend(cfg.selectors)

    async def _run() -> None:
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(meta.ws_url)
            ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
            page = await ctx.new_page()
            try:
                t0 = time.monotonic()
                with contextlib.suppress(Exception):
                    await page.bring_to_front()
                await page.goto(GEMINI_APP_URL, wait_until="domcontentloaded", timeout=30000)
                await be._check_page_state(page)
                raf_active = await probe_raf_active(page, timeout_ms=500)
                assert raf_active is not False, (
                    "requestAnimationFrame is stalled (0 fps); on Wayland, run `gmd browser stop` "
                    "so Chrome restarts with XWayland (--ozone-platform=x11)"
                )
                composer = await be._first_visible(page, be.selectors.composer, timeout_ms=30000)
                composer_s = time.monotonic() - t0
                assert composer is not None, f"prompt composer did not hydrate within 30s (url={page.url})"

                task_ok = await ensure_ui_mode(
                    page,
                    "task",
                    task_selectors=be.selectors.task_mode_button,
                    chat_selectors=be.selectors.chat_mode_button,
                    first_visible=be._first_visible,
                    required=True,
                )
                assert task_ok is True
                task_s = time.monotonic() - t0

                picker = await be._first_visible(page, be.selectors.model_picker_button, timeout_ms=5000)
                picker_s = time.monotonic() - t0
                assert picker is not None, (
                    f"model picker did not hydrate within 5s after Task toggle (url={page.url}); "
                    "on Wayland, run `gmd browser stop` so Chrome restarts with XWayland (--ozone-platform=x11)"
                )

                chat_ok = await ensure_ui_mode(
                    page,
                    "chat",
                    task_selectors=be.selectors.task_mode_button,
                    chat_selectors=be.selectors.chat_mode_button,
                    first_visible=be._first_visible,
                    required=True,
                )
                assert chat_ok is True
                total_s = time.monotonic() - t0
                print(
                    f"\n[live-smoke] profile={prof_name!r} raf={raf_active} composer={composer_s:.2f}s "
                    f"task_toggle={task_s:.2f}s picker={picker_s:.2f}s chat_toggle={total_s:.2f}s stale_flags={stale}"
                )
            finally:
                with contextlib.suppress(Exception):
                    await page.close()
                with contextlib.suppress(Exception):
                    await browser.close()

    asyncio.run(_run())
