"""model_match.py: Deterministic reply stability detector, text excerpt, and model candidate matching."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import time
from collections.abc import Mapping
from typing import Any

from .errors import GemdelegateError

_CANDIDATE_SPLIT_RE = re.compile(r"[,|]")
_TOKEN_RE = re.compile(r"[a-z0-9]+(?:\.[a-z0-9]+)*")
DEFAULT_FALLBACK_MODEL = "Neon, Hydrogen"
DEFAULT_FREE_MODEL = "Hydrogen"
DEFAULT_PAID_CHAT_MODEL = "Neon"


class ReplyStability:
    """Detects when a DOM reply has remained non-empty, non-busy, and unchanged across samples."""

    def __init__(self, required_samples: int = 3, min_interval_s: float = 2.0) -> None:
        self.required_samples = max(1, int(required_samples))
        self.min_interval_s = max(0.0, float(min_interval_s))
        self._last_text = ""
        self._stable_count = 0
        self._last_sample_at: float | None = None

    def reset(self) -> None:
        self._last_text = ""
        self._stable_count = 0
        self._last_sample_at = None

    def observe(self, text: str, *, busy: bool, now: float, allow_empty: bool = False) -> bool:
        candidate = text.strip()
        if busy or (not candidate and not allow_empty):
            self.reset()
            return False
        token = candidate if candidate else "__EMPTY__"
        if token != self._last_text:
            self._last_text = token
            self._stable_count = 1
            self._last_sample_at = now
            return self._stable_count >= self.required_samples
        if self._last_sample_at is None or (now - self._last_sample_at) >= self.min_interval_s:
            self._stable_count += 1
            self._last_sample_at = now
        return self._stable_count >= self.required_samples


def excerpt_text(text: str, max_chars: int = 1500) -> str:
    """Normalize line endings, trim whitespace, and truncate to at most max_chars."""
    if max_chars <= 0:
        return ""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(cleaned) <= max_chars:
        return cleaned
    if max_chars <= 3:
        return cleaned[:max_chars]
    return cleaned[: max_chars - 3].rstrip() + "..."


def parse_model_candidates(raw: str | list[str] | None) -> list[str]:
    """Split comma/pipe-separated model candidates, trim, drop empties, and deduplicate case-insensitively."""
    if raw is None:
        return []
    items = [raw] if isinstance(raw, str) else list(raw)
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        for part in _CANDIDATE_SPLIT_RE.split(item):
            cleaned = part.strip()
            if not cleaned:
                continue
            key = cleaned.casefold()
            if key not in seen:
                seen.add(key)
                result.append(cleaned)
    return result


def tokenize_model_label(label: str) -> list[str]:
    """Return lowercase alphanumeric/dot tokens for deterministic model label matching."""
    return _TOKEN_RE.findall(label.lower())


def extract_picker_model_label(inner_text: str, aria_label: str) -> str:
    """Return the first meaningful line from inner_text, falling back to aria_label."""
    for line in inner_text.replace("\r\n", "\n").replace("\r", "\n").splitlines():
        cleaned = " ".join(line.split())
        if cleaned:
            return cleaned
    return " ".join(aria_label.split())


def match_model_candidate(candidates: list[str], available: list[tuple[str, bool]]) -> int | None:
    """Match the highest-priority candidate against enabled available options.

    Disabled options (enabled=False) are skipped. Exact normalized matches are
    preferred over token-subset matches for each candidate in priority order.
    """
    prepared: list[tuple[int, str, set[str]]] = []
    for idx, (label, enabled) in enumerate(available):
        if not enabled:
            continue
        tokens = tokenize_model_label(label)
        if not tokens:
            continue
        prepared.append((idx, " ".join(tokens), set(tokens)))

    for candidate in candidates:
        cand_tokens = tokenize_model_label(candidate)
        if not cand_tokens:
            continue
        cand_norm = " ".join(cand_tokens)
        cand_set = set(cand_tokens)
        for idx, opt_norm, _ in prepared:
            if opt_norm == cand_norm:
                return idx
        for idx, _, opt_set in prepared:
            if cand_set.issubset(opt_set):
                return idx
    return None


def discover_models(
    cfg: Any,
    *,
    profile_name: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build offline model discovery payload from config, env, and built-in defaults."""
    from .errors import GemdelegateError

    environ = env if env is not None else os.environ
    target_name: str | None = None
    target_prof: Any = None
    if profile_name is not None:
        if profile_name not in cfg.profiles:
            raise GemdelegateError(
                "PROFILE_NOT_FOUND",
                f"profile {profile_name!r} does not exist",
                "run `gemdelegate profile list` to see available profiles",
            )
        target_name = profile_name
        target_prof = cfg.profiles[profile_name]
    elif cfg.default_profile and cfg.default_profile in cfg.profiles:
        target_name = cfg.default_profile
        target_prof = cfg.profiles[cfg.default_profile]
    else:
        for pname, prof in cfg.profiles.items():
            if prof.enabled:
                target_name = pname
                target_prof = prof
                break

    env_model = (environ.get("GEMDELEGATE_MODEL") or "").strip()
    if env_model:
        default_raw = env_model
    elif target_prof is not None and target_prof.default_model and target_prof.default_model.strip():
        default_raw = target_prof.default_model.strip()
    elif target_prof is not None and target_prof.type == "free":
        default_raw = DEFAULT_FREE_MODEL
    else:
        default_raw = DEFAULT_FALLBACK_MODEL

    default_candidates = parse_model_candidates(default_raw)
    primary_default = default_candidates[0] if default_candidates else "Neon"

    ordered: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(raw: str | None, source: str) -> None:
        for cand in parse_model_candidates(raw):
            key = cand.casefold()
            if key not in seen:
                seen.add(key)
                ordered.append((cand, source))

    _add(env_model, "env")
    if target_prof is not None:
        _add(target_prof.default_model, "profile")
    for pname, prof in cfg.profiles.items():
        if pname != target_name:
            _add(prof.default_model, "profile")
    _add(DEFAULT_FALLBACK_MODEL, "builtin")
    _add(DEFAULT_FREE_MODEL, "builtin")

    models = [
        {
            "id": mid,
            "name": mid,
            "default": mid.casefold() == primary_default.casefold(),
            "source": src,
        }
        for mid, src in ordered
    ]
    return {
        "profile": target_name,
        "profile_type": target_prof.type if target_prof is not None else None,
        "default_model": primary_default,
        "default_candidates": default_candidates,
        "models": models,
    }


async def _read_full_picker_text(btn: Any) -> str:
    parts: list[str] = []
    with contextlib.suppress(Exception):
        txt = await btn.inner_text()
        if isinstance(txt, str) and txt.strip():
            parts.append(" ".join(txt.split()))
    if hasattr(btn, "get_attribute"):
        with contextlib.suppress(Exception):
            aria = await btn.get_attribute("aria-label")
            if isinstance(aria, str) and aria.strip():
                parts.append(" ".join(aria.split()))
    return " ".join(parts)


async def select_thinking_level(
    page: Any,
    thinking_level: str,
    *,
    picker_selectors: tuple[str, ...],
    trigger_selectors: tuple[str, ...],
    option_selectors: tuple[str, ...],
    first_visible: Any,
    click_and_pace: Any,
    is_option_enabled: Any,
    verify_timeout_s: float = 2.0,
    verify_poll_s: float = 0.05,
    picker_timeout_ms: int = 5000,
) -> None:
    """Select Paid Chat thinking level (Low/Medium/High) via the mode picker submenu."""
    target = thinking_level.strip().lower()
    if not target:
        return
    btn = await first_visible(page, picker_selectors, timeout_ms=max(1000, int(picker_timeout_ms)))
    if btn is None:
        raise GemdelegateError(
            "GATE_MISMATCH",
            "could not locate Gemini mode picker for thinking level",
            "check selectors config",
        )
    current = await _read_full_picker_text(btn)
    if target in tokenize_model_label(current):
        return
    await click_and_pace(btn)
    trigger = await first_visible(page, trigger_selectors, timeout_ms=3000)
    if trigger is None:
        raise GemdelegateError(
            "GATE_MISMATCH",
            f"could not locate 'Thinking level' submenu in mode picker (requested: {target!r})",
            "ensure Paid Chat mode is active or override selectors.thinking_level_trigger",
        )
    await click_and_pace(trigger)
    await first_visible(page, option_selectors, timeout_ms=3000)
    collected: list[tuple[Any, str]] = []
    available: list[tuple[str, bool]] = []
    for sel in option_selectors:
        items = page.locator(sel)
        for i in range(await items.count()):
            item = items.nth(i)
            if hasattr(item, "is_visible"):
                with contextlib.suppress(Exception):
                    if not await item.is_visible():
                        continue
            txt = ""
            with contextlib.suppress(Exception):
                txt = await item.inner_text()
            aria = ""
            if hasattr(item, "get_attribute"):
                with contextlib.suppress(Exception):
                    aria = await item.get_attribute("aria-label") or ""
            short = extract_picker_model_label(txt, aria)
            if not short:
                continue
            enabled = await is_option_enabled(item)
            collected.append((item, short))
            available.append((short, enabled))
    matched_idx = match_model_candidate([target], available)
    if matched_idx is None:
        raise GemdelegateError(
            "GATE_MISMATCH",
            f"no selectable thinking level matched {target!r} (available: {available})",
            "pass --thinking-level low|medium|high",
        )
    chosen_item, _ = collected[matched_idx]
    await click_and_pace(chosen_item)
    deadline, seen = time.monotonic() + max(verify_timeout_s, 0.0), ""
    while True:
        rem_ms = max(50, min(500, int((deadline - time.monotonic()) * 1000)))
        verified = await first_visible(page, picker_selectors, timeout_ms=rem_ms)
        seen = await _read_full_picker_text(verified) if verified is not None else ""
        if target in tokenize_model_label(seen):
            return
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(verify_poll_s)
    raise GemdelegateError(
        "GATE_MISMATCH",
        f"thinking level verification failed: expected {target!r}, picker shows {seen!r}",
        "pass --thinking-level low|medium|high",
    )
