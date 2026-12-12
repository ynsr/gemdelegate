"""model_match.py: Deterministic reply stability detector, text excerpt, and model candidate matching."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Any

_CANDIDATE_SPLIT_RE = re.compile(r"[,|]")
_TOKEN_RE = re.compile(r"[a-z0-9]+(?:\.[a-z0-9]+)*")
DEFAULT_FALLBACK_MODEL = "Neon, Hydrogen"
DEFAULT_FREE_MODEL = "Hydrogen"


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

    def observe(self, text: str, *, busy: bool, now: float) -> bool:
        candidate = text.strip()
        if busy or not candidate:
            self.reset()
            return False
        if candidate != self._last_text:
            self._last_text = candidate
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
