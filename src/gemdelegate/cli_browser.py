"""cli_browser.py: `browser` subcommand group (status, stop)."""

from __future__ import annotations

import json
from typing import Annotated, Any

import typer

from .browser_cdp import (
    close_profile_browser,
    detect_process_ozone_platform,
    has_stale_launch_flags,
    is_cdp_endpoint_alive,
    probe_cdp_browser_version,
)
from .cli_help import RichHelpGroup
from .cli_profile import JsonFlag, NoColor, complete_profiles, is_no_color
from .config import load_config, resolve_profile_dir
from .errors import GemdelegateError
from .locking import active_slot_count, read_browser_metadata
from .output import emit_records

browser_app = typer.Typer(
    cls=RichHelpGroup,
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
    help="Inspect and stop long-lived profile browser processes.",
)


@browser_app.command("status")
def browser_status_cmd(
    profile: Annotated[
        str | None,
        typer.Option("--profile", "-p", help="Profile name (omit for all)", autocompletion=complete_profiles),
    ] = None,
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """Show running CDP browser status for one or all configured profiles."""
    cfg = load_config()
    if profile is not None:
        if profile not in cfg.profiles:
            raise GemdelegateError(
                "PROFILE_NOT_FOUND",
                f"profile {profile!r} does not exist",
                "run `gmd profile list` to see available profiles",
            )
        targets = [(profile, cfg.profiles[profile])]
    else:
        targets = list(cfg.profiles.items())

    rows: list[dict[str, Any]] = []
    for name, prof in targets:
        pdir = resolve_profile_dir(name, prof)
        meta = read_browser_metadata(pdir)
        cdp_alive = is_cdp_endpoint_alive(meta.ws_url) if meta is not None else False
        chrome_version = probe_cdp_browser_version(meta.ws_url) if (meta is not None and cdp_alive) else ""
        ozone_platform = detect_process_ozone_platform(meta.pid) if meta is not None else ""
        stale_flags = (
            has_stale_launch_flags(meta, extra_args=prof.extra_args, password_store=prof.password_store)
            if meta is not None
            else False
        )
        rows.append(
            {
                "profile": name,
                "running": meta is not None,
                "pid": meta.pid if meta is not None else None,
                "headed": meta.headed if meta is not None else None,
                "cdp_alive": cdp_alive,
                "chrome_version": chrome_version,
                "ozone_platform": ozone_platform,
                "stale_flags": stale_flags,
                "proxy_url": meta.proxy_url if meta is not None else "",
                "timezone": meta.timezone if meta is not None else "",
                "active_slots": active_slot_count(pdir, prof.max_concurrency),
            }
        )
    if as_json:
        print(json.dumps(rows, indent=2))
    elif not rows:
        print("No profiles configured.")
    else:
        emit_records(rows, "table", no_color=is_no_color())


@browser_app.command("stop")
def browser_stop_cmd(
    profile: Annotated[
        str | None,
        typer.Option("--profile", "-p", help="Profile name", autocompletion=complete_profiles),
    ] = None,
    stop_all: Annotated[
        bool,
        typer.Option("--all", help="Stop browsers for all configured profiles"),
    ] = False,
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """Stop the long-lived CDP browser process for a profile (or all profiles)."""
    cfg = load_config()
    if stop_all:
        targets = list(cfg.profiles.items())
    elif profile is not None:
        if profile not in cfg.profiles:
            raise GemdelegateError(
                "PROFILE_NOT_FOUND",
                f"profile {profile!r} does not exist",
                "run `gmd profile list` to see available profiles",
            )
        targets = [(profile, cfg.profiles[profile])]
    elif cfg.default_profile and cfg.default_profile in cfg.profiles:
        targets = [(cfg.default_profile, cfg.profiles[cfg.default_profile])]
    else:
        raise GemdelegateError(
            "NO_PROFILE_AVAILABLE",
            "no profile specified and no default profile configured",
            "pass --profile <name> or --all",
        )

    results: list[dict[str, Any]] = []
    for name, prof in targets:
        pdir = resolve_profile_dir(name, prof)
        was_running = read_browser_metadata(pdir) is not None
        close_profile_browser(pdir)
        results.append({"profile": name, "stopped": was_running})

    if as_json:
        print(json.dumps(results, indent=2))
    elif not results:
        print("No profiles configured.")
    else:
        for item in results:
            if item["stopped"]:
                print(f"Stopped browser for '{item['profile']}'.")
            else:
                print(f"Browser for '{item['profile']}' was not running.")
