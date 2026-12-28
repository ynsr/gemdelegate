"""cli_browser.py: `browser` subcommand group (status, stop, reap)."""

from __future__ import annotations

import json
import time
from typing import Annotated, Any

import typer

from .active_chat import discover_active_chat
from .browser_cdp import (
    close_profile_browser,
    detect_process_ozone_platform,
    has_stale_launch_flags,
    probe_cdp_endpoint,
)
from .browser_reaper import (
    find_profile_browser_pids,
    read_proc_table,
    read_runner_lease,
    reap_all_profiles,
    sample_process_tree_cpu_pct,
)
from .cli_help import RichHelpGroup
from .cli_profile import JsonFlag, NoColor, complete_profiles, is_no_color
from .config import load_config, resolve_profile_dir
from .errors import EXIT_ERROR, GemdelegateError
from .locking import active_slot_count, is_pid_alive, read_browser_metadata
from .output import emit_records

browser_app = typer.Typer(
    cls=RichHelpGroup,
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
    help="Inspect, reap, and stop long-lived profile browser processes.",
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

    proc_table = read_proc_table()
    now = time.time()
    rows: list[dict[str, Any]] = []
    for name, prof in targets:
        pdir = resolve_profile_dir(name, prof)
        meta = read_browser_metadata(pdir)
        slots = active_slot_count(pdir, prof.max_concurrency)
        orphan_pids = find_profile_browser_pids(pdir, proc_table=proc_table)
        lease = read_runner_lease(pdir)
        dead_lease = lease is not None and not is_pid_alive(lease.pid)
        effective_pid = meta.pid if meta is not None else (orphan_pids[0] if orphan_pids else None)
        orphaned = bool((meta is None and orphan_pids) or (effective_pid is not None and dead_lease and slots == 0))
        cdp_alive, chrome_version = probe_cdp_endpoint(meta.ws_url) if meta is not None else (False, "")
        ozone_platform = detect_process_ozone_platform(meta.pid) if (meta is not None and cdp_alive) else ""
        stale_flags = (
            has_stale_launch_flags(meta, extra_args=prof.extra_args, password_store=prof.password_store)
            if meta is not None
            else False
        )
        idle_age_s = (
            round(max(0.0, now - meta.last_used_at), 1)
            if (meta is not None and meta.last_used_at is not None and slots == 0)
            else None
        )
        cpu_pct = (
            sample_process_tree_cpu_pct(effective_pid, window_s=0.15)
            if effective_pid is not None and effective_pid in proc_table
            else None
        )
        rows.append(
            {
                "profile": name,
                "running": effective_pid is not None,
                "pid": effective_pid,
                "headed": meta.headed if meta is not None else None,
                "cdp_alive": cdp_alive,
                "chrome_version": chrome_version,
                "ozone_platform": ozone_platform,
                "stale_flags": stale_flags,
                "orphaned": orphaned,
                "idle_age_s": idle_age_s,
                "cpu_pct": cpu_pct,
                "proxy_url": meta.proxy_url if meta is not None else "",
                "timezone": meta.timezone if meta is not None else "",
                "active_slots": slots,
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


@browser_app.command("reap")
def browser_reap_cmd(
    profile: Annotated[
        str | None,
        typer.Option("--profile", "-p", help="Profile name (omit for all)", autocompletion=complete_profiles),
    ] = None,
    force_idle: Annotated[
        bool,
        typer.Option("--idle", help="Stop all idle profile browsers even within browser.idle_stop_s"),
    ] = False,
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """Detect and stop orphaned, dead-CDP, or idle-expired profile browsers (safe no-op if active)."""
    cfg = load_config()
    if profile is not None and profile not in cfg.profiles:
        raise GemdelegateError(
            "PROFILE_NOT_FOUND",
            f"profile {profile!r} does not exist",
            "run `gmd profile list` to see available profiles",
        )
    results = reap_all_profiles(cfg, profile_name=profile, force_idle=force_idle)
    rows = [r.to_dict() for r in results]
    if as_json:
        print(json.dumps(rows, indent=2))
    elif not rows:
        print("No profiles configured.")
    else:
        emit_records(rows, "table", no_color=is_no_color())


def run_active_chat_command(*, profile: str | None = None, as_json: bool = False) -> None:
    """Shared handler for `gmd active-chat` and `gmd browser active-chat`."""
    cfg = load_config()
    result = discover_active_chat(cfg, profile_name=profile)
    if as_json:
        print(json.dumps(result.to_dict(), indent=2))
    elif result.status == "resolved":
        print(f"status: {result.status}")
        print(f"uri: {result.uri}")
        print(f"url: {result.url}")
        if result.title:
            print(f"title: {result.title}")
    elif result.status == "ambiguous":
        print(f"status: {result.status}")
        if result.reason:
            print(f"reason: {result.reason}")
        print("candidates:")
        for cand in result.candidates:
            suffix = f" ({cand.title})" if cand.title else ""
            print(f"  - {cand.uri}{suffix}")
    else:
        print(f"status: {result.status}")
        if result.reason:
            print(f"reason: {result.reason}")
    if result.status != "resolved":
        raise typer.Exit(code=EXIT_ERROR)


@browser_app.command("active-chat")
def browser_active_chat_cmd(
    profile: Annotated[
        str | None,
        typer.Option("--profile", "-p", help="Profile name", autocompletion=complete_profiles),
    ] = None,
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """Discover the active non-worker Gemini Web chat URL via read-only CDP inspection."""
    run_active_chat_command(profile=profile, as_json=as_json)
