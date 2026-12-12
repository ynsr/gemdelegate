"""Tests for `gmd models` offline discovery and `profile list` default flag."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from gemdelegate.cli import app
from gemdelegate.config import Config, ProfileConfig, save_config


def test_models_json_empty_config_falls_back_to_builtins(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("GEMDELEGATE_MODEL", raising=False)

    res = CliRunner().invoke(app, ["models", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["profile"] is None
    assert data["default_model"] == "Neon"
    ids = [m["id"] for m in data["models"]]
    assert ids == ["Neon", "Hydrogen"]
    assert data["models"][0]["default"] is True
    assert data["models"][0]["source"] == "builtin"


def test_models_json_with_profiles_and_profile_override(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("GEMDELEGATE_MODEL", raising=False)

    cfg = Config(
        default_profile="work",
        profiles={
            "work": ProfileConfig(type="paid", default_model="Pro, Neon"),
            "free1": ProfileConfig(type="free", default_model="Flash"),
        },
    )
    save_config(cfg)

    res = CliRunner().invoke(app, ["models", "--json"])
    assert res.exit_code == 0
    data = json.loads(res.stdout)
    assert data["profile"] == "work"
    assert data["default_model"] == "Pro"
    assert [m["id"] for m in data["models"]] == ["Pro", "Neon", "Flash", "Hydrogen"]
    assert data["models"][0] == {"id": "Pro", "name": "Pro", "default": True, "source": "profile"}

    res_free = CliRunner().invoke(app, ["models", "--profile", "free1", "--json"])
    assert res_free.exit_code == 0
    data_free = json.loads(res_free.stdout)
    assert data_free["profile"] == "free1"
    assert data_free["default_model"] == "Flash"

    res_bad = CliRunner().invoke(app, ["models", "--profile", "missing", "--json"])
    from gemdelegate.errors import GemdelegateError

    assert isinstance(res_bad.exception, GemdelegateError)
    assert res_bad.exception.code == "PROFILE_NOT_FOUND"
    assert res_bad.exception.exit_code == 2


def test_profile_list_json_includes_default_boolean(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))

    cfg = Config(
        default_profile="work",
        profiles={
            "work": ProfileConfig(type="paid", default_model="Neon"),
            "side": ProfileConfig(type="free"),
        },
    )
    save_config(cfg)

    res = CliRunner().invoke(app, ["profile", "list", "--json"])
    assert res.exit_code == 0
    rows = {r["name"]: r for r in json.loads(res.stdout)}
    assert rows["work"]["default"] is True
    assert rows["side"]["default"] is False
