"""pool.py: Explicit single-profile resolution and slot acquisition (no automatic rotation)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .config import Config, ProfileConfig, resolve_profile_dir
from .errors import GemdelegateError
from .locking import SlotLease, acquire_slot
from .safety import assert_profile_not_halted


@dataclass
class AcquiredProfile:
    name: str
    profile: ProfileConfig
    profile_dir: Path
    lease: SlotLease


def resolve_profile_for_status(
    cfg: Config,
    *,
    profile_name: str | None = None,
) -> tuple[str, ProfileConfig, Path]:
    """Resolve a profile explicitly (--profile -> GEMDELEGATE_PROFILE -> default_profile)."""
    chosen = profile_name or os.environ.get("GEMDELEGATE_PROFILE") or cfg.default_profile
    if not chosen:
        raise GemdelegateError(
            "NO_PROFILE_AVAILABLE",
            "no profile specified and no default_profile configured",
            "pass --profile <name> or run `gmd profile add <name> --type paid`",
        )
    if chosen not in cfg.profiles:
        raise GemdelegateError(
            "PROFILE_NOT_FOUND",
            f"profile {chosen!r} does not exist",
            "run `gmd profile list` to see available profiles",
        )
    prof = cfg.profiles[chosen]
    return chosen, prof, resolve_profile_dir(chosen, prof)


def resolve_and_acquire_profile(
    cfg: Config,
    *,
    profile_name: str | None = None,
    wait_s: float | None = None,
) -> AcquiredProfile:
    """Resolve explicit/default profile, verify it is enabled and not halted, and acquire a slot."""
    name, profile, pdir = resolve_profile_for_status(cfg, profile_name=profile_name)
    if not profile.enabled:
        raise GemdelegateError(
            "NO_PROFILE_AVAILABLE",
            f"profile {name!r} is disabled",
            f"run `gmd profile update {name} --enable` or choose another profile with --profile",
        )
    assert_profile_not_halted(pdir, name)
    wait = float(cfg.limits.lock_wait_s) if wait_s is None else wait_s
    lease = acquire_slot(pdir, profile.max_concurrency, wait_s=wait)
    try:
        assert_profile_not_halted(pdir, name)
    except BaseException:
        lease.release()
        raise
    return AcquiredProfile(name=name, profile=profile, profile_dir=pdir, lease=lease)
