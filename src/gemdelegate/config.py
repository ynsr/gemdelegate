"""config.py: TOML load/save/validate and profile CRUD."""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import tempfile
import tomllib
from pathlib import Path
from typing import Literal

import pydantic
import tomli_w
from platformdirs import user_config_dir, user_data_dir, user_state_dir

from .errors import GemdelegateError

ProfileType = Literal["free", "paid"]
TimezoneMode = Literal["strict", "auto"]
PasswordStore = Literal["basic", "auto"]
ApprovalMode = Literal["always_allow", "allow_once", "manual"]
TypingMode = Literal["insert", "typed"]
UiMode = Literal["task", "chat"]
ThinkingLevel = Literal["low", "medium", "high"]

_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


class _UnsetType:
    """Sentinel type for omitted optional update fields."""


_UNSET = _UnsetType()

DEFAULT_GEOIP_URLS = [
    "https://ipwho.is/",
    "https://ipapi.co/json/",
]


def _validate_country_code(v: str | None) -> str | None:
    if v is None:
        return None
    s = v.strip()
    if len(s) != 2 or not s.isascii() or not s.isalpha():
        raise ValueError("expected_country must be a 2-letter ISO country code")
    return s.upper()


class ProxyConfig(pydantic.BaseModel):
    model_config = {"extra": "forbid"}
    url: str = "socks5://localhost:20170"
    connect_timeout_s: float = 3.0
    timezone: str = "America/New_York"
    timezone_mode: TimezoneMode = "strict"
    tz_check_interval_s: int = 900
    expected_country: str | None = None
    geoip_urls: list[str] = list(DEFAULT_GEOIP_URLS)

    @pydantic.field_validator("expected_country")
    @classmethod
    def _valid_country(cls, v: str | None) -> str | None:
        return _validate_country_code(v)

    @pydantic.field_validator("connect_timeout_s")
    @classmethod
    def _positive_timeout(cls, v: float) -> float:
        if v <= 0 or v > 60:
            raise ValueError("connect_timeout_s must be between 0 and 60")
        return v

    @pydantic.field_validator("tz_check_interval_s")
    @classmethod
    def _valid_interval(cls, v: int) -> int:
        if v < 0:
            raise ValueError("tz_check_interval_s must be >= 0")
        return v


class BrowserConfig(pydantic.BaseModel):
    model_config = {"extra": "forbid"}
    headed_default: bool = True
    keep_alive: bool = True
    webrtc_js_patch: bool = False
    idle_stop_s: int = 300
    idle_cpu_watchdog_pct: float = 80.0
    idle_cpu_watchdog_s: int = 90

    @pydantic.field_validator("idle_stop_s", "idle_cpu_watchdog_s")
    @classmethod
    def _non_negative_idle_int(cls, v: int) -> int:
        if v < 0:
            raise ValueError("idle browser timeout must be >= 0")
        return v

    @pydantic.field_validator("idle_cpu_watchdog_pct")
    @classmethod
    def _non_negative_watchdog_pct(cls, v: float) -> float:
        if v < 0:
            raise ValueError("idle_cpu_watchdog_pct must be >= 0")
        return v


class PacingConfig(pydantic.BaseModel):
    model_config = {"extra": "forbid"}
    min_delay_s: float = 5.0
    daily_cap: int = 50
    model_cooldown_s: float = 0.0
    wait_for_delay: bool = True

    @pydantic.field_validator("min_delay_s", "model_cooldown_s")
    @classmethod
    def _non_negative_delay(cls, v: float) -> float:
        if v < 0:
            raise ValueError("pacing delay must be >= 0")
        return v

    @pydantic.field_validator("daily_cap")
    @classmethod
    def _non_negative_cap(cls, v: int) -> int:
        if v < 0:
            raise ValueError("daily_cap must be >= 0")
        return v


class LimitsConfig(pydantic.BaseModel):
    model_config = {"extra": "forbid"}
    timeout_s: int = 7200
    page_load_timeout_s: int = 120
    max_task_duration_s: int = 0
    lock_wait_s: int = 180
    poll_interval_ms: int = 150
    settle_ms: int = 2500
    login_timeout_s: int = 600
    pace_after_click_s: float = 2.0
    submit_delay_min_s: float = 1.0
    submit_delay_max_s: float = 2.0
    typing_mode: TypingMode = "insert"
    type_delay_ms: int = 45
    default_mode: UiMode = "task"
    default_thinking_level: ThinkingLevel = "medium"
    transient_retries: int = 1

    @pydantic.field_validator("transient_retries")
    @classmethod
    def _non_negative_transient_retries(cls, v: int) -> int:
        if v < 0:
            raise ValueError("transient_retries must be >= 0")
        return v

    @pydantic.field_validator("page_load_timeout_s")
    @classmethod
    def _positive_page_load_timeout(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("page_load_timeout_s must be > 0")
        return v

    @pydantic.field_validator("max_task_duration_s")
    @classmethod
    def _non_negative_max_task_duration(cls, v: int) -> int:
        if v < 0:
            raise ValueError("max_task_duration_s must be >= 0")
        return v

    @pydantic.field_validator("submit_delay_min_s", "submit_delay_max_s")
    @classmethod
    def _non_negative_submit_delay(cls, v: float) -> float:
        if v < 0:
            raise ValueError("submit_delay must be >= 0")
        return v

    @pydantic.model_validator(mode="after")
    def _valid_submit_delay_range(self) -> LimitsConfig:
        if self.submit_delay_min_s > self.submit_delay_max_s:
            raise ValueError("submit_delay_min_s must be <= submit_delay_max_s")
        return self

    @pydantic.field_validator("pace_after_click_s")
    @classmethod
    def _non_negative_pace_after_click(cls, v: float) -> float:
        if v < 0:
            raise ValueError("pace_after_click_s must be >= 0")
        return v

    @pydantic.field_validator("type_delay_ms")
    @classmethod
    def _non_negative_type_delay(cls, v: int) -> int:
        if v < 0:
            raise ValueError("type_delay_ms must be >= 0")
        return v


class McpConfig(pydantic.BaseModel):
    model_config = {"extra": "forbid"}
    enabled: bool = True
    app_mention: str = "@Gembridge"
    gembridge_health_url: str = "http://127.0.0.1:8787/health"
    task_ttl_s: int = 7200
    workspace_roots: dict[str, str] = pydantic.Field(default_factory=dict)
    nudge_enabled: bool = True
    nudge_wait_s: float = 30.0
    acceptance_timeout_s: float = 120.0
    acceptance_retries: int = 1
    tunnel_url: str = ""

    @pydantic.field_validator("task_ttl_s")
    @classmethod
    def _positive_ttl(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("task_ttl_s must be > 0")
        return v

    @pydantic.field_validator("nudge_wait_s")
    @classmethod
    def _non_negative_nudge_wait(cls, v: float) -> float:
        if v < 0:
            raise ValueError("nudge_wait_s must be >= 0")
        return v

    @pydantic.field_validator("acceptance_timeout_s")
    @classmethod
    def _positive_acceptance_timeout(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("acceptance_timeout_s must be > 0")
        return v

    @pydantic.field_validator("acceptance_retries")
    @classmethod
    def _non_negative_acceptance_retries(cls, v: int) -> int:
        if v < 0:
            raise ValueError("acceptance_retries must be >= 0")
        return v

    @pydantic.field_validator("tunnel_url")
    @classmethod
    def _strip_tunnel_url(cls, v: str) -> str:
        return v.strip()


class ApprovalsConfig(pydantic.BaseModel):
    model_config = {"extra": "forbid"}
    default_mode: ApprovalMode = "always_allow"
    per_tool: dict[str, ApprovalMode] = pydantic.Field(default_factory=dict)
    allowed_apps: list[str] = pydantic.Field(default_factory=lambda: ["Gembridge"])
    max_auto_approvals_per_ask: int = 25
    max_same_tool_always_repeats: int = 2
    click_delay_ms: int = 2500
    manual_timeout_s: float = 120.0

    @pydantic.field_validator("max_auto_approvals_per_ask", "click_delay_ms")
    @classmethod
    def _non_negative_int(cls, v: int) -> int:
        if v < 0:
            raise ValueError("value must be >= 0")
        return v

    @pydantic.field_validator("max_same_tool_always_repeats")
    @classmethod
    def _at_least_one(cls, v: int) -> int:
        if v < 1:
            raise ValueError("max_same_tool_always_repeats must be >= 1")
        return v

    @pydantic.field_validator("manual_timeout_s")
    @classmethod
    def _positive_timeout(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("manual_timeout_s must be > 0")
        return v


class NotifyConfig(pydantic.BaseModel):
    model_config = {"extra": "forbid"}
    chat_url: str = ""
    timeout_s: int = 120

    @pydantic.field_validator("chat_url")
    @classmethod
    def _strip_chat_url(cls, v: str) -> str:
        return v.strip()

    @pydantic.field_validator("timeout_s")
    @classmethod
    def _positive_timeout(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("timeout_s must be > 0")
        return v


class SelectorsConfig(pydantic.BaseModel):
    model_config = {"extra": "forbid"}
    composer: list[str] = []
    send_button: list[str] = []
    model_picker_button: list[str] = []
    model_option: list[str] = []
    response_container: list[str] = []
    stop_button: list[str] = []
    sign_in_indicator: list[str] = []
    verification_indicator: list[str] = []
    tool_activity_indicator: list[str] = []
    approval_card: list[str] = []
    task_mode_button: list[str] = []
    chat_mode_button: list[str] = []
    thinking_level_trigger: list[str] = []
    thinking_level_option: list[str] = []
    action_list_container: list[str] = []
    action_item: list[str] = []


class ProfileConfig(pydantic.BaseModel):
    model_config = {"extra": "forbid"}
    type: ProfileType
    default_model: str | None = None
    default_thinking_level: ThinkingLevel | None = None
    proxy: str | None = None
    timezone: str | None = None
    expected_country: str | None = None
    max_concurrency: int = 1
    enabled: bool = True
    user_data_dir: str = ""
    browser_binary: str = ""
    password_store: PasswordStore = "auto"
    extra_args: list[str] = []

    @pydantic.field_validator("expected_country")
    @classmethod
    def _valid_country(cls, v: str | None) -> str | None:
        return _validate_country_code(v)

    @pydantic.field_validator("max_concurrency")
    @classmethod
    def _concurrency_range(cls, v: int) -> int:
        if v < 1 or v > 3:
            raise ValueError("max_concurrency must be between 1 and 3")
        return v


class Config(pydantic.BaseModel):
    model_config = {"extra": "forbid"}
    default_profile: str = ""
    forbidden_emails_sha256: list[str] = []
    rotation_warn_window_s: int = 900
    proxy: ProxyConfig = ProxyConfig()
    browser: BrowserConfig = BrowserConfig()
    pacing: PacingConfig = PacingConfig()
    limits: LimitsConfig = LimitsConfig()
    mcp: McpConfig = pydantic.Field(default_factory=McpConfig)
    notify: NotifyConfig = pydantic.Field(default_factory=NotifyConfig)
    approvals: ApprovalsConfig = pydantic.Field(default_factory=ApprovalsConfig)
    selectors: SelectorsConfig = SelectorsConfig()
    profiles: dict[str, ProfileConfig] = {}


def config_dir() -> Path:
    return Path(os.environ.get("GEMDELEGATE_CONFIG_DIR") or user_config_dir("gemdelegate"))


def data_dir() -> Path:
    return Path(os.environ.get("GEMDELEGATE_DATA_DIR") or user_data_dir("gemdelegate"))


def state_dir() -> Path:
    return Path(os.environ.get("GEMDELEGATE_STATE_DIR") or user_state_dir("gemdelegate"))


def config_path() -> Path:
    return config_dir() / "config.toml"


def validate_profile_name(name: str) -> str:
    if not _PROFILE_NAME_RE.fullmatch(name):
        raise GemdelegateError(
            "CONFIG_ERROR",
            f"invalid profile name {name!r}",
            "use 1-64 characters starting with letter/digit, containing only letters, digits, '-' or '_'",
        )
    return name


_SYSTEM_BROWSER_DIR_PREFIXES = (
    ".config/google-chrome",
    ".config/chromium",
    ".config/BraveSoftware",
    ".cache/google-chrome",
    ".cache/chromium",
    ".cache/BraveSoftware",
)


def _validate_profile_dir_path(resolved: Path) -> Path:
    home = Path.home().resolve()
    for rel in _SYSTEM_BROWSER_DIR_PREFIXES:
        denied = (home / rel).resolve()
        if resolved == denied or denied in resolved.parents:
            raise GemdelegateError(
                "CONFIG_ERROR",
                f"refusing to use system browser directory as profile dir: {resolved}",
                "profiles must live under the gemdelegate data directory",
            )
    allowed_root = (data_dir() / "profiles").resolve()
    if allowed_root not in resolved.parents:
        raise GemdelegateError(
            "CONFIG_ERROR",
            f"profile user_data_dir {resolved} must be inside {allowed_root}",
            "leave user_data_dir empty to use the managed gemdelegate profile directory",
        )
    return resolved


def resolve_profile_dir(name: str, profile: ProfileConfig) -> Path:
    validate_profile_name(name)
    if profile.user_data_dir:
        return _validate_profile_dir_path(Path(profile.user_data_dir).expanduser().resolve())
    return _validate_profile_dir_path((data_dir() / "profiles" / name).resolve())


def load_config(path: Path | None = None) -> Config:
    target = path or config_path()
    if not target.exists():
        return Config()
    try:
        raw_bytes = target.read_bytes()
        data = tomllib.loads(raw_bytes.decode("utf-8"))
        cfg = Config.model_validate(data)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, pydantic.ValidationError) as exc:
        raise GemdelegateError(
            "CONFIG_ERROR",
            f"failed to load config file {target}: {exc}",
            f"fix or remove {target}",
        ) from exc
    for pname in cfg.profiles:
        validate_profile_name(pname)
    if cfg.default_profile and cfg.default_profile not in cfg.profiles:
        raise GemdelegateError(
            "CONFIG_ERROR",
            f"default_profile {cfg.default_profile!r} not found in {target}",
            "run `gemdelegate profile use <name>` or fix default_profile",
        )
    return cfg


def save_config(cfg: Config, path: Path | None = None) -> Path:
    target = path or config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = cfg.model_dump(exclude_none=True)
    content = tomli_w.dumps(payload)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return target


def add_profile(
    name: str,
    profile_type: ProfileType,
    *,
    default_model: str | None = None,
    proxy: str | None = None,
    timezone: str | None = None,
    max_concurrency: int = 1,
    user_data_dir_override: str = "",
    browser_binary: str = "",
    password_store: PasswordStore = "auto",
    set_default: bool = False,
) -> tuple[Config, Path]:
    validate_profile_name(name)
    cfg = load_config()
    if name in cfg.profiles:
        raise GemdelegateError(
            "CONFIG_ERROR",
            f"profile {name!r} already exists",
            "choose another name or remove the existing profile first",
        )
    entry = ProfileConfig(
        type=profile_type,
        default_model=default_model,
        proxy=proxy,
        timezone=timezone,
        max_concurrency=max_concurrency,
        user_data_dir=user_data_dir_override,
        browser_binary=browser_binary,
        password_store=password_store,
    )
    prof_dir = resolve_profile_dir(name, entry)
    prof_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(prof_dir, 0o700)
    cfg.profiles[name] = entry
    if set_default or not cfg.default_profile:
        cfg.default_profile = name
    save_config(cfg)
    return cfg, prof_dir


def update_profile(
    name: str,
    *,
    profile_type: ProfileType | _UnsetType = _UNSET,
    default_model: str | None | _UnsetType = _UNSET,
    default_thinking_level: ThinkingLevel | None | _UnsetType = _UNSET,
    proxy: str | None | _UnsetType = _UNSET,
    timezone: str | None | _UnsetType = _UNSET,
    expected_country: str | None | _UnsetType = _UNSET,
    max_concurrency: int | _UnsetType = _UNSET,
    enabled: bool | _UnsetType = _UNSET,
    user_data_dir: str | _UnsetType = _UNSET,
    browser_binary: str | _UnsetType = _UNSET,
    password_store: PasswordStore | _UnsetType = _UNSET,
    extra_args: list[str] | _UnsetType = _UNSET,
) -> tuple[Config, ProfileConfig, list[str]]:
    validate_profile_name(name)
    cfg = load_config()
    if name not in cfg.profiles:
        raise GemdelegateError(
            "PROFILE_NOT_FOUND",
            f"profile {name!r} does not exist",
            "run `gemdelegate profile list` to see available profiles",
        )
    candidate_updates: dict[str, object] = {
        "type": profile_type,
        "default_model": default_model,
        "default_thinking_level": default_thinking_level,
        "proxy": proxy,
        "timezone": timezone,
        "expected_country": expected_country,
        "max_concurrency": max_concurrency,
        "enabled": enabled,
        "user_data_dir": user_data_dir,
        "browser_binary": browser_binary,
        "password_store": password_store,
        "extra_args": extra_args,
    }
    updates = {k: v for k, v in candidate_updates.items() if not isinstance(v, _UnsetType)}
    if not updates:
        raise GemdelegateError(
            "INVALID_INPUT",
            "no profile fields specified to update",
            "pass at least one option to update (see `gmd profile update --help`)",
        )
    merged = cfg.profiles[name].model_dump()
    merged.update(updates)
    try:
        updated = ProfileConfig.model_validate(merged)
    except pydantic.ValidationError as exc:
        raise GemdelegateError(
            "INVALID_INPUT",
            f"invalid profile update for {name!r}: {exc}",
            "check option values with `gmd profile update --help`",
        ) from exc
    if "user_data_dir" in updates:
        prof_dir = resolve_profile_dir(name, updated)
        prof_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(prof_dir, 0o700)
    cfg.profiles[name] = updated
    save_config(cfg)
    return cfg, updated, list(updates.keys())


def use_profile(name: str) -> Config:
    validate_profile_name(name)
    cfg = load_config()
    if name not in cfg.profiles:
        raise GemdelegateError(
            "PROFILE_NOT_FOUND",
            f"profile {name!r} does not exist",
            "run `gemdelegate profile list` to see available profiles",
        )
    cfg.default_profile = name
    save_config(cfg)
    return cfg


def remove_profile(name: str, delete_data: bool = False) -> tuple[Config, Path | None]:
    validate_profile_name(name)
    cfg = load_config()
    if name not in cfg.profiles:
        raise GemdelegateError(
            "PROFILE_NOT_FOUND",
            f"profile {name!r} does not exist",
            "run `gemdelegate profile list` to see available profiles",
        )
    entry = cfg.profiles.pop(name)
    prof_dir = resolve_profile_dir(name, entry)
    from .browser_cdp import close_profile_browser

    close_profile_browser(prof_dir)
    if cfg.default_profile == name:
        cfg.default_profile = next(iter(cfg.profiles), "")
    save_config(cfg)
    removed_dir: Path | None = None
    if delete_data and prof_dir.exists():
        shutil.rmtree(prof_dir)
        removed_dir = prof_dir
    return cfg, removed_dir
