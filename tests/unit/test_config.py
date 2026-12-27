"""Unit tests for gemdelegate.config: TOML load/save/validate and profile CRUD."""

import pytest

from gemdelegate.config import (
    Config,
    LimitsConfig,
    McpConfig,
    ProfileConfig,
    add_profile,
    config_path,
    load_config,
    remove_profile,
    resolve_profile_dir,
    save_config,
    state_dir,
    update_profile,
    use_profile,
    validate_profile_name,
)
from gemdelegate.errors import GemdelegateError


def test_default_config_when_missing(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    cfg = load_config()
    assert isinstance(cfg, Config)
    assert cfg.proxy.url == "socks5://localhost:20170"
    assert cfg.proxy.timezone == "America/New_York"
    assert cfg.proxy.timezone_mode == "strict"
    assert cfg.proxy.tz_check_interval_s == 900
    assert cfg.profiles == {}


def test_corrupt_toml_raises_config_error(monkeypatch, tmp_path):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    bad_file = cfg_dir / "config.toml"
    bad_file.write_text("default_profile = [unclosed\n", encoding="utf-8")
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(cfg_dir))
    with pytest.raises(GemdelegateError) as exc_info:
        load_config()
    assert exc_info.value.code == "CONFIG_ERROR"
    assert exc_info.value.exit_code == 2
    assert str(bad_file) in exc_info.value.message


@pytest.mark.parametrize("bad_name", ["../evil", "a/b", "bad name", "", ".hidden", "-dash"])
def test_invalid_profile_name_rejected(bad_name):
    with pytest.raises(GemdelegateError) as exc_info:
        validate_profile_name(bad_name)
    assert exc_info.value.code == "CONFIG_ERROR"
    assert exc_info.value.exit_code == 2


def test_profile_crud_roundtrip(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))

    cfg, prof_dir = add_profile(
        name="work-paid",
        profile_type="paid",
        default_model="Gemini 4 Neon",
        set_default=True,
    )
    assert prof_dir.exists()
    assert (prof_dir.stat().st_mode & 0o777) == 0o700
    assert cfg.default_profile == "work-paid"
    assert cfg.profiles["work-paid"].type == "paid"
    assert cfg.profiles["work-paid"].default_model == "Gemini 4 Neon"

    add_profile(name="free-1", profile_type="free", default_model=None)
    cfg2 = use_profile("free-1")
    assert cfg2.default_profile == "free-1"
    assert load_config().default_profile == "free-1"

    cfg3, removed_dir = remove_profile("work-paid", delete_data=True)
    assert "work-paid" not in cfg3.profiles
    assert removed_dir == prof_dir
    assert not prof_dir.exists()
    assert config_path().exists()


def test_unknown_keys_rejected_by_pydantic(monkeypatch, tmp_path):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.toml").write_text("bogus_key = 123\n", encoding="utf-8")
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(cfg_dir))
    with pytest.raises(GemdelegateError) as exc_info:
        load_config()
    assert exc_info.value.code == "CONFIG_ERROR"


def test_duplicate_profile_raises_config_error(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    add_profile(name="work", profile_type="free")
    with pytest.raises(GemdelegateError) as exc_info:
        add_profile(name="work", profile_type="paid")
    assert exc_info.value.code == "CONFIG_ERROR"
    assert exc_info.value.exit_code == 2


def test_use_and_remove_missing_profile_raise_not_found(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    with pytest.raises(GemdelegateError) as use_exc:
        use_profile("missing")
    assert use_exc.value.code == "PROFILE_NOT_FOUND"
    assert use_exc.value.exit_code == 2

    with pytest.raises(GemdelegateError) as rm_exc:
        remove_profile("missing")
    assert rm_exc.value.code == "PROFILE_NOT_FOUND"
    assert rm_exc.value.exit_code == 2


def test_remove_default_profile_promotes_next_and_keeps_data_when_disabled(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    _, dir_a = add_profile(name="alpha", profile_type="free")
    add_profile(name="beta", profile_type="paid")

    cfg, removed_dir = remove_profile("alpha", delete_data=False)
    assert removed_dir is None
    assert dir_a.exists()
    assert cfg.default_profile == "beta"


def test_dangling_default_profile_rejected_on_load(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    cfg = Config(default_profile="ghost")
    save_config(cfg)
    with pytest.raises(GemdelegateError) as exc_info:
        load_config()
    assert exc_info.value.code == "CONFIG_ERROR"


def test_resolve_profile_dir_custom_and_state_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    custom_dir = tmp_path / "data" / "profiles" / "custom-browser"
    assert state_dir() == tmp_path / "state"
    prof = ProfileConfig(type="free", user_data_dir=str(custom_dir))
    assert resolve_profile_dir("work", prof) == custom_dir.resolve()


@pytest.mark.parametrize(
    "toml_body",
    [
        "[proxy]\nconnect_timeout_s = 0\n",
        "[proxy]\nconnect_timeout_s = 61\n",
        "[proxy]\ntz_check_interval_s = -1\n",
        "[proxy]\nexpected_country = \"USA\"\n",
        "[proxy]\nexpected_country = \"1\"\n",
        "[proxy]\nexpected_country = \"\"\n",
        "[profiles.bad]\ntype = \"free\"\nmax_concurrency = 0\n",
        "[profiles.bad]\ntype = \"free\"\nmax_concurrency = 4\n",
        "[profiles.bad]\ntype = \"free\"\nexpected_country = \"12\"\n",
        "[browser]\nunknown_key = true\n",
        "[pacing]\nmin_delay_s = -1\n",
        "[pacing]\ndaily_cap = -5\n",
        "[pacing]\nmodel_cooldown_s = -0.1\n",
        "[pacing]\nextra_field = true\n",
    ],
)
def test_range_validators_reject_out_of_bounds(monkeypatch, tmp_path, toml_body):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.toml").write_text(toml_body, encoding="utf-8")
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(cfg_dir))
    with pytest.raises(GemdelegateError) as exc_info:
        load_config()
    assert exc_info.value.code == "CONFIG_ERROR"


def test_expected_country_normalization_and_browser_config_defaults(monkeypatch, tmp_path):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.toml").write_text(
        '[proxy]\nexpected_country = " us "\n\n'
        '[browser]\nheaded_default = false\nkeep_alive = false\nwebrtc_js_patch = true\n\n'
        '[profiles.p1]\ntype = "paid"\nexpected_country = "de"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(cfg_dir))
    cfg = load_config()
    assert cfg.proxy.expected_country == "US"
    assert cfg.profiles["p1"].expected_country == "DE"
    assert cfg.browser.headed_default is False
    assert cfg.browser.keep_alive is False
    assert cfg.browser.webrtc_js_patch is True

    default_cfg = Config()
    assert default_cfg.browser.headed_default is True
    assert default_cfg.browser.keep_alive is True
    assert default_cfg.browser.webrtc_js_patch is False
    assert default_cfg.proxy.expected_country is None
    assert default_cfg.pacing.min_delay_s == 5.0
    assert default_cfg.pacing.daily_cap == 50
    assert default_cfg.pacing.model_cooldown_s == 0.0
    assert default_cfg.pacing.wait_for_delay is True


def test_resolve_profile_dir_rejects_profiles_root_itself(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    profiles_root = tmp_path / "data" / "profiles"
    prof = ProfileConfig(type="free", user_data_dir=str(profiles_root))
    with pytest.raises(GemdelegateError) as exc_info:
        resolve_profile_dir("work", prof)
    assert exc_info.value.code == "CONFIG_ERROR"


def test_save_config_sets_0600_permissions(monkeypatch, tmp_path):
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(cfg_dir))
    saved = save_config(Config())
    assert (saved.stat().st_mode & 0o777) == 0o600


def test_mcp_default_task_ttl_is_2_hours() -> None:
    mcp = McpConfig()
    assert mcp.task_ttl_s == 7200
    assert mcp.workspace_roots == {}


def test_new_default_timeouts_delays_and_mode() -> None:
    cfg = Config()
    assert cfg.limits.timeout_s == 7200
    assert cfg.limits.page_load_timeout_s == 120
    assert cfg.limits.max_task_duration_s == 0
    assert cfg.limits.submit_delay_min_s == 1.0
    assert cfg.limits.submit_delay_max_s == 2.0
    assert cfg.limits.default_mode == "task"
    assert cfg.limits.transient_retries == 1
    assert cfg.mcp.task_ttl_s == 7200


def test_limits_submit_delay_and_page_load_validation() -> None:
    with pytest.raises(ValueError, match="submit_delay_min_s"):
        LimitsConfig(submit_delay_min_s=2.5, submit_delay_max_s=1.5)
    with pytest.raises(ValueError, match="page_load_timeout_s"):
        LimitsConfig(page_load_timeout_s=0)
    with pytest.raises(ValueError, match="max_task_duration_s"):
        LimitsConfig(max_task_duration_s=-1)
    with pytest.raises(ValueError, match="transient_retries"):
        LimitsConfig(transient_retries=-1)


@pytest.mark.parametrize(
    ("key", "line"),
    [
        ("task_delivery", 'task_delivery = "pull"'),
        ("max_prompt_bytes", "max_prompt_bytes = 44000"),
        ("worker_skill_path", 'worker_skill_path = "/tmp/skill.md"'),
    ],
)
def test_removed_mcp_keys_fail_with_config_error(monkeypatch, tmp_path, key: str, line: str) -> None:
    cfg_dir = tmp_path / f"cfg_{key}"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = cfg_dir / "config.toml"
    cfg_file.write_text(f"[mcp]\n{line}\n", encoding="utf-8")
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(cfg_dir))
    with pytest.raises(GemdelegateError) as exc_info:
        load_config()
    assert exc_info.value.code == "CONFIG_ERROR"
    assert str(cfg_file) in exc_info.value.message
    assert key in exc_info.value.message


def test_update_profile_roundtrip_and_validation(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    add_profile(name="work", profile_type="free", default_model="Flash", set_default=True)

    cfg, updated, fields = update_profile(
        "work",
        profile_type="paid",
        default_model="Pro",
        default_thinking_level="high",
        proxy="socks5://localhost:20171",
        timezone="Europe/Berlin",
        expected_country="de",
        max_concurrency=3,
        enabled=False,
        browser_binary="/usr/bin/chromium",
        password_store="basic",
        extra_args=["--lang=en-US"],
    )
    assert set(fields) == {
        "type",
        "default_model",
        "default_thinking_level",
        "proxy",
        "timezone",
        "expected_country",
        "max_concurrency",
        "enabled",
        "browser_binary",
        "password_store",
        "extra_args",
    }
    assert updated.type == "paid"
    assert updated.default_model == "Pro"
    assert updated.default_thinking_level == "high"
    assert updated.proxy == "socks5://localhost:20171"
    assert updated.timezone == "Europe/Berlin"
    assert updated.expected_country == "DE"
    assert updated.max_concurrency == 3
    assert updated.enabled is False
    assert updated.browser_binary == "/usr/bin/chromium"
    assert updated.password_store == "basic"
    assert updated.extra_args == ["--lang=en-US"]
    assert cfg.profiles["work"] == updated

    # Clearing nullable fields preserves untouched ones
    _, cleared, cleared_fields = update_profile("work", default_model=None, enabled=True)
    assert cleared_fields == ["default_model", "enabled"]
    assert cleared.default_model is None
    assert cleared.enabled is True
    assert cleared.max_concurrency == 3

    # Reloaded from disk matches
    reloaded = load_config().profiles["work"]
    assert reloaded.default_model is None
    assert reloaded.enabled is True
    assert reloaded.expected_country == "DE"

    # Error cases: missing profile, no fields, out-of-range concurrency, bad user_data_dir
    with pytest.raises(GemdelegateError) as missing_exc:
        update_profile("ghost", enabled=False)
    assert missing_exc.value.code == "PROFILE_NOT_FOUND"

    with pytest.raises(GemdelegateError) as noop_exc:
        update_profile("work")
    assert noop_exc.value.code == "INVALID_INPUT"

    with pytest.raises(GemdelegateError) as bad_conc:
        update_profile("work", max_concurrency=9)
    assert bad_conc.value.code == "INVALID_INPUT"

    with pytest.raises(GemdelegateError) as bad_dir:
        update_profile("work", user_data_dir=str(tmp_path / "outside"))
    assert bad_dir.value.code == "CONFIG_ERROR"
