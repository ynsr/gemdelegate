"""cli_profile.py: profile management subcommands for gemdelegate CLI."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Annotated, cast

import typer

from .cli_help import RichHelpGroup
from .config import (
    _UNSET,
    PasswordStore,
    ProfileType,
    ThinkingLevel,
    add_profile,
    load_config,
    remove_profile,
    resolve_profile_dir,
    state_dir,
    update_profile,
    use_profile,
)
from .errors import GemdelegateError
from .output import emit_records
from .proxy import redact_proxy_url
from .safety import (
    assert_profile_not_halted,
    clear_halt_state,
    find_recent_halt_warning,
    read_halt_state,
    read_identity_marker,
    record_rotation_event,
)

PROFILE_COLUMNS = [
    "name",
    "type",
    "default",
    "default_model",
    "max_concurrency",
    "enabled",
    "browser_binary",
    "identity",
    "halted",
    "imported",
    "user_data_dir",
]


def _profile_state_fields(pdir: Path) -> dict[str, object]:
    """Derive identity, halt, and login-provenance (imported) state from on-disk markers."""
    marker = read_identity_marker(pdir)
    halt = read_halt_state(pdir)
    return {
        "identity": marker.expected_email if marker is not None else "",
        "halted": halt.code if halt is not None else "",
        "imported": marker is None or marker.created_via != "login",
    }

profile_app = typer.Typer(
    cls=RichHelpGroup,
    context_settings={"help_option_names": ["-h", "--help"]},
    help="Manage Gemini browser profiles.",
)


def complete_profiles(incomplete: str = "") -> list[str]:
    try:
        cfg = load_config()
        return [name for name in cfg.profiles if name.startswith(incomplete)]
    except Exception:
        return []


def is_no_color() -> bool:
    return bool(os.environ.get("NO_COLOR")) or os.environ.get("TERM") == "dumb"


def set_no_color(value: bool) -> None:
    if value:
        os.environ["NO_COLOR"] = "1"


def parse_profile_type(value: str | None) -> ProfileType | None:
    if value is None:
        return None
    low = value.strip().lower()
    if low not in {"free", "paid"}:
        raise GemdelegateError("INVALID_INPUT", f"invalid profile type {value!r}", "use 'free' or 'paid'")
    return cast(ProfileType, low)


def parse_thinking_level(value: str) -> ThinkingLevel | None:
    low = value.strip().lower()
    if not low:
        return None
    if low not in {"low", "medium", "high"}:
        raise GemdelegateError(
            "INVALID_INPUT", f"invalid thinking level {value!r}", "use 'low', 'medium', 'high', or '' to clear"
        )
    return cast(ThinkingLevel, low)


def parse_password_store(value: str) -> PasswordStore:
    low = value.strip().lower()
    if low not in {"auto", "basic"}:
        raise GemdelegateError("INVALID_INPUT", f"invalid password store {value!r}", "use 'auto' or 'basic'")
    return cast(PasswordStore, low)


def _opt_str_or_clear(value: str | None) -> str | None:
    assert value is not None
    stripped = value.strip()
    return stripped or None


NoColor = Annotated[
    bool,
    typer.Option(
        "--no-color",
        callback=set_no_color,
        is_eager=True,
        help="Disable styling (honors NO_COLOR/TERM=dumb)",
    ),
]
OutputOpt = Annotated[str | None, typer.Option("--output", "-o", help="Output format", envvar="GEMDELEGATE_OUTPUT")]
JsonFlag = Annotated[bool, typer.Option("--json", help="Emit JSON output")]


@profile_app.command("list")
def profile_list(
    output: OutputOpt = None,
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """List configured browser profiles."""
    cfg = load_config()
    rows = []
    for name, prof in cfg.profiles.items():
        pdir = resolve_profile_dir(name, prof)
        state = _profile_state_fields(pdir)
        rows.append(
            {
                "name": name,
                "type": prof.type,
                "default": name == cfg.default_profile,
                "default_model": prof.default_model or "",
                "max_concurrency": prof.max_concurrency,
                "enabled": prof.enabled,
                "browser_binary": prof.browser_binary,
                "identity": state["identity"],
                "halted": state["halted"],
                "imported": state["imported"],
                "user_data_dir": str(pdir),
            }
        )
    fmt = (output or ("json" if as_json else "table")).lower()
    emit_records(rows, fmt, columns=PROFILE_COLUMNS, no_color=is_no_color())


@profile_app.command("show")
def profile_show(
    name: Annotated[str, typer.Argument(help="Profile name", autocompletion=complete_profiles)],
    output: OutputOpt = None,
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """Show details for a single profile."""
    cfg = load_config()
    if name not in cfg.profiles:
        raise GemdelegateError(
            "PROFILE_NOT_FOUND", f"profile {name!r} does not exist", "run `gemdelegate profile list`"
        )
    prof = cfg.profiles[name]
    pdir = resolve_profile_dir(name, prof)
    state = _profile_state_fields(pdir)
    record = {
        "name": name,
        "type": prof.type,
        "default_model": prof.default_model or "",
        "default_thinking_level": prof.default_thinking_level or "",
        "proxy": redact_proxy_url(prof.proxy or cfg.proxy.url),
        "timezone": prof.timezone or cfg.proxy.timezone,
        "expected_country": prof.expected_country or cfg.proxy.expected_country or "",
        "max_concurrency": prof.max_concurrency,
        "enabled": prof.enabled,
        "default": name == cfg.default_profile,
        "browser_binary": prof.browser_binary,
        "password_store": prof.password_store,
        "extra_args": prof.extra_args,
        "identity": state["identity"],
        "halted": state["halted"],
        "imported": state["imported"],
        "user_data_dir": str(pdir),
    }
    fmt = (output or ("json" if as_json else "table")).lower()
    if fmt == "json":
        print(json.dumps(record, indent=2))
    else:
        emit_records([record], fmt, no_color=is_no_color())


@profile_app.command("add")
def profile_add(
    name: Annotated[str, typer.Argument(help="Profile name")],
    profile_type: Annotated[str, typer.Option("--type", help="Profile type (free|paid)")] = "free",
    model: Annotated[
        str | None,
        typer.Option("--model", "-m", "--default-model", help="Default Gemini model"),
    ] = None,
    proxy: Annotated[str | None, typer.Option("--proxy", help="Profile proxy override")] = None,
    timezone: Annotated[str | None, typer.Option("--timezone", help="Profile timezone override")] = None,
    max_concurrency: Annotated[
        int, typer.Option("--max-concurrency", min=1, max=3, help="Max concurrent slots (1..3)")
    ] = 1,
    user_data_dir: Annotated[str, typer.Option("--user-data-dir", help="Custom browser profile directory")] = "",
    browser_binary: Annotated[str, typer.Option("--browser-binary", help="Custom browser binary path")] = "",
    set_default: Annotated[
        bool,
        typer.Option("--default", "--set-default", help="Set as default profile"),
    ] = False,
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """Add a new browser profile."""
    ptype = parse_profile_type(profile_type)
    assert ptype is not None
    cfg, prof_dir = add_profile(
        name,
        ptype,
        default_model=model,
        proxy=proxy,
        timezone=timezone,
        max_concurrency=max_concurrency,
        user_data_dir_override=user_data_dir,
        browser_binary=browser_binary,
        set_default=set_default,
    )
    if as_json:
        print(
            json.dumps(
                {"name": name, "type": ptype, "default": cfg.default_profile == name, "user_data_dir": str(prof_dir)}
            )
        )
    else:
        print(f"Added profile '{name}' ({ptype}) at {prof_dir}")


@profile_app.command("update")
def profile_update(
    name: Annotated[str, typer.Argument(help="Profile name", autocompletion=complete_profiles)],
    profile_type: Annotated[str | None, typer.Option("--type", help="Profile type (free|paid)")] = None,
    model: Annotated[
        str | None,
        typer.Option("--model", "-m", "--default-model", help="Default Gemini model (pass '' to clear)"),
    ] = None,
    thinking_level: Annotated[
        str | None,
        typer.Option(
            "--thinking-level",
            "--default-thinking-level",
            help="Default thinking level (low|medium|high; '' to clear)",
        ),
    ] = None,
    proxy: Annotated[str | None, typer.Option("--proxy", help="Profile proxy override ('' to clear)")] = None,
    timezone: Annotated[str | None, typer.Option("--timezone", help="Profile timezone override ('' to clear)")] = None,
    expected_country: Annotated[
        str | None, typer.Option("--expected-country", help="2-letter ISO country code ('' to clear)")
    ] = None,
    max_concurrency: Annotated[
        int | None, typer.Option("--max-concurrency", min=1, max=3, help="Max concurrent slots (1..3)")
    ] = None,
    enabled: Annotated[bool | None, typer.Option("--enable/--disable", help="Enable or disable profile")] = None,
    user_data_dir: Annotated[
        str | None, typer.Option("--user-data-dir", help="Custom browser profile dir ('' to reset)")
    ] = None,
    browser_binary: Annotated[
        str | None, typer.Option("--browser-binary", help="Custom browser binary path ('' to clear)")
    ] = None,
    password_store: Annotated[
        str | None, typer.Option("--password-store", help="Browser password store (auto|basic)")
    ] = None,
    extra_args: Annotated[
        list[str] | None, typer.Option("--extra-arg", help="Replace extra browser args (repeatable)")
    ] = None,
    clear_extra_args: Annotated[
        bool, typer.Option("--clear-extra-args", help="Clear extra browser args")
    ] = False,
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """Update properties of an existing browser profile."""
    if extra_args is not None and clear_extra_args:
        raise GemdelegateError(
            "INVALID_INPUT",
            "cannot combine --extra-arg with --clear-extra-args",
            "pass either --extra-arg or --clear-extra-args",
        )
    ptype = parse_profile_type(profile_type) if profile_type is not None else _UNSET
    tlevel = parse_thinking_level(thinking_level) if thinking_level is not None else _UNSET
    pstore = parse_password_store(password_store) if password_store is not None else _UNSET
    next_extra_args: list[str] | object = (
        [] if clear_extra_args else (list(extra_args) if extra_args is not None else _UNSET)
    )
    cfg, updated, updated_fields = update_profile(
        name,
        profile_type=ptype if ptype is not None else _UNSET,
        default_model=_opt_str_or_clear(model) if model is not None else _UNSET,
        default_thinking_level=tlevel,
        proxy=_opt_str_or_clear(proxy) if proxy is not None else _UNSET,
        timezone=_opt_str_or_clear(timezone) if timezone is not None else _UNSET,
        expected_country=_opt_str_or_clear(expected_country) if expected_country is not None else _UNSET,
        max_concurrency=max_concurrency if max_concurrency is not None else _UNSET,
        enabled=enabled if enabled is not None else _UNSET,
        user_data_dir=user_data_dir.strip() if user_data_dir is not None else _UNSET,
        browser_binary=browser_binary.strip() if browser_binary is not None else _UNSET,
        password_store=pstore,
        extra_args=cast(list[str], next_extra_args) if not isinstance(next_extra_args, type(_UNSET)) else _UNSET,
    )
    if enabled is False and cfg.default_profile == name:
        print(
            f"warning: disabled active default profile '{name}'; "
            f"switch with `gmd profile use <other>` or re-enable with `gmd profile update {name} --enable`",
            file=sys.stderr,
        )
    if as_json:
        pdir = resolve_profile_dir(name, updated)
        print(
            json.dumps(
                {
                    "name": name,
                    "updated_fields": updated_fields,
                    "type": updated.type,
                    "default": cfg.default_profile == name,
                    "default_model": updated.default_model or "",
                    "default_thinking_level": updated.default_thinking_level or "",
                    "proxy": redact_proxy_url(updated.proxy) if updated.proxy else "",
                    "timezone": updated.timezone or "",
                    "expected_country": updated.expected_country or "",
                    "max_concurrency": updated.max_concurrency,
                    "enabled": updated.enabled,
                    "browser_binary": updated.browser_binary,
                    "password_store": updated.password_store,
                    "extra_args": updated.extra_args,
                    "user_data_dir": str(pdir),
                }
            )
        )
    else:
        print(f"Updated profile '{name}' ({', '.join(updated_fields)}).")


def _switch_default_profile(name: str, *, action: str, as_json: bool) -> None:
    cfg = load_config()
    if name not in cfg.profiles:
        raise GemdelegateError(
            "PROFILE_NOT_FOUND",
            f"profile {name!r} does not exist",
            "run `gmd profile list` to see available profiles",
        )
    pdir = resolve_profile_dir(name, cfg.profiles[name])
    assert_profile_not_halted(pdir, name)
    profile_dirs = {n: resolve_profile_dir(n, p) for n, p in cfg.profiles.items()}
    warning = find_recent_halt_warning(profile_dirs, target_profile=name, window_s=cfg.rotation_warn_window_s)
    if warning:
        print(f"warning: {warning}", file=sys.stderr)
    prev = cfg.default_profile
    use_profile(name)
    record_rotation_event(state_dir(), from_profile=prev, to_profile=name, action=action, warning=warning or "")
    if as_json:
        payload: dict[str, object] = {"default_profile": name, "previous_profile": prev}
        if warning:
            payload["warning"] = warning
        print(json.dumps(payload))
    else:
        print(f"Default profile set to '{name}'.")


@profile_app.command("use")
def profile_use(
    name: Annotated[str, typer.Argument(help="Profile name", autocompletion=complete_profiles)],
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """Set the default profile (refuses halted profiles; writes rotation audit log)."""
    _switch_default_profile(name, action="use", as_json=as_json)


@profile_app.command("rotate")
def profile_rotate(
    name: Annotated[str, typer.Argument(help="Target profile name", autocompletion=complete_profiles)],
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """Manually rotate the default profile (audited; refuses halted profiles)."""
    _switch_default_profile(name, action="rotate", as_json=as_json)


@profile_app.command("resume")
def profile_resume(
    name: Annotated[str, typer.Argument(help="Halted profile name", autocompletion=complete_profiles)],
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """Clear a profile's persistent halt marker (.halted.json) after manual resolution."""
    cfg = load_config()
    if name not in cfg.profiles:
        raise GemdelegateError(
            "PROFILE_NOT_FOUND",
            f"profile {name!r} does not exist",
            "run `gmd profile list` to see available profiles",
        )
    pdir = resolve_profile_dir(name, cfg.profiles[name])
    cleared = clear_halt_state(pdir)
    if as_json:
        print(json.dumps({"profile": name, "resumed": cleared}))
    elif cleared:
        print(f"Resumed profile '{name}' (cleared halt marker).")
    else:
        print(f"Profile '{name}' was not halted.")


@profile_app.command("remove")
def profile_remove(
    name: Annotated[str | None, typer.Argument(help="Profile name to remove", autocompletion=complete_profiles)] = None,
    delete_data: Annotated[bool, typer.Option("--delete-data", help="Also delete browser user_data_dir")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Preview removal without making changes")] = False,
    yes: Annotated[bool, typer.Option("--yes", "--force", help="Confirm removal without prompting")] = False,
    as_json: JsonFlag = False,
    no_color: NoColor = False,
) -> None:
    """Remove a profile (--dry-run previews; --yes/--force executes)."""
    if name is None:
        raise GemdelegateError(
            "INVALID_INPUT",
            "profile name is required",
            "run `gemdelegate profile remove <name> --dry-run` (see `gemdelegate profile list`)",
        )
    if dry_run:
        cfg = load_config()
        exists = name in cfg.profiles
        prof_dir = str(resolve_profile_dir(name, cfg.profiles[name])) if exists else ""
        if as_json:
            print(
                json.dumps(
                    {
                        "action": "remove",
                        "profile": name,
                        "exists": exists,
                        "delete_data": delete_data,
                        "user_data_dir": prof_dir,
                    }
                )
            )
        else:
            status_note = f"exists: true ({prof_dir})" if exists else "exists: false (nothing to remove)"
            print(f"dry-run: would remove profile '{name}' [{status_note}]")
        return
    if not yes:
        raise GemdelegateError(
            "INVALID_INPUT",
            f"refusing to remove profile {name!r} without --yes/--force",
            "pass --dry-run to preview or --yes to confirm",
        )
    _, removed_dir = remove_profile(name, delete_data=delete_data)
    if as_json:
        print(json.dumps({"removed": name, "deleted_data_dir": str(removed_dir) if removed_dir else None}))
    else:
        print(f"Removed profile '{name}'.")
