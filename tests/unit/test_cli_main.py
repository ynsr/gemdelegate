from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from gemdelegate import cli
from gemdelegate.config import Config, ProfileConfig, save_config
from gemdelegate.errors import GemdelegateError
from gemdelegate.timezone import TimezoneResult

runner = CliRunner()


def test_want_json_error_variants(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_stderr = MagicMock()
    fake_stderr.isatty.return_value = True
    monkeypatch.setattr(cli.sys, "stderr", fake_stderr)
    monkeypatch.delenv("GEMDELEGATE_OUTPUT", raising=False)

    monkeypatch.setattr(cli.sys, "argv", ["gemdelegate", "status"])
    assert cli._want_json_error() is False

    monkeypatch.setattr(cli.sys, "argv", ["gemdelegate", "status", "--json"])
    assert cli._want_json_error() is True

    monkeypatch.setattr(cli.sys, "argv", ["gemdelegate", "status", "-o", "json"])
    assert cli._want_json_error() is True

    monkeypatch.setattr(cli.sys, "argv", ["gemdelegate", "status", "--output=json"])
    assert cli._want_json_error() is True

    monkeypatch.setattr(cli.sys, "argv", ["gemdelegate", "status"])
    monkeypatch.setenv("GEMDELEGATE_OUTPUT", "json")
    assert cli._want_json_error() is True


def test_main_handles_errors(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(cli, "_want_json_error", lambda: True)
    monkeypatch.delenv("GEMDELEGATE_QUIET", raising=False)

    def raise_gemdelegate(*_args: object, **_kwargs: object) -> None:
        raise GemdelegateError("PROXY_UNREACHABLE", "proxy unreachable", "start proxy")

    monkeypatch.setattr(cli, "app", raise_gemdelegate)
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 3
    err_payload = json.loads(capsys.readouterr().err)
    assert err_payload["error"]["code"] == "PROXY_UNREACHABLE"

    def raise_usage(*_args: object, **_kwargs: object) -> None:
        raise cli.UsageError("bad flag")

    monkeypatch.setattr(cli, "app", raise_usage)
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2

    def raise_unexpected(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(cli, "app", raise_unexpected)
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1

    def raise_kbd(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt()

    monkeypatch.setattr(cli, "app", raise_kbd)
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 130


def test_doctor_text_output_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        cli,
        "run_doctor",
        lambda _cfg, refresh_timezone=False: (False, [{"name": "proxy", "ok": False, "detail": "unreachable"}]),
    )
    result = runner.invoke(cli.app, ["doctor"])
    assert result.exit_code == 1
    assert "status: missing" in result.stdout
    assert "FAIL proxy: unreachable" in result.stdout


def test_login_cmd_json_and_text(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cfg = Config(profiles={"work": ProfileConfig(type="paid")}, default_profile="work")
    save_config(cfg)
    monkeypatch.setattr(cli, "verify_proxy_running", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        cli,
        "verify_timezone",
        lambda *_a, **_kw: TimezoneResult(
            active_tz="UTC", detected_tz="UTC", expected_tz="UTC", source="cache", ip="1.2.3.4"
        ),
    )
    monkeypatch.setattr(cli, "run_login", lambda *_a, **_kw: None)

    res_json = runner.invoke(cli.app, ["login", "--profile", "work", "--expected-email", "side@example.com", "--json"])
    assert res_json.exit_code == 0
    assert json.loads(res_json.stdout)["authenticated"] is True

    res_text = runner.invoke(cli.app, ["login", "--profile", "work", "--expected-email", "side@example.com"])
    assert res_text.exit_code == 0
    assert "Authenticated profile 'work'" in res_text.stdout


def test_main_exits_143_on_signal_terminated(monkeypatch: pytest.MonkeyPatch) -> None:
    import signal

    from gemdelegate.errors import SignalTerminated

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise SignalTerminated(signal.SIGTERM)

    monkeypatch.setattr(cli, "app", _boom)
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 143


@pytest.mark.parametrize(
    ("outcome", "strict", "expected_code"),
    [
        ("completed", False, 0),
        ("blocked", False, 0),
        ("failed", False, 0),
        ("completed", True, 0),
        ("blocked", True, 9),
        ("failed", True, 10),
    ],
)
def test_ask_strict_outcome_exit_codes(
    monkeypatch: pytest.MonkeyPatch, outcome: str, strict: bool, expected_code: int
) -> None:
    from gemdelegate.runner import AskResult

    monkeypatch.setattr(cli, "load_config", lambda: Config())
    monkeypatch.setattr(
        cli,
        "execute_ask",
        lambda *_a, **_kw: AskResult(
            response="summary",
            model="Neon",
            profile="work",
            profile_type="paid",
            chat_url="https://gemini.google.com/app/c1",
            repo_path=None,
            elapsed_ms=10,
            completed_at="2026-12-12T00:00:00Z",
            status="ok",
            outcome=outcome,
            task_id="t1234",
            summary="summary",
        ),
    )
    args = ["ask", "hello", "--json"]
    if strict:
        args.append("--strict-outcome")
    res = runner.invoke(cli.app, args)
    assert res.exit_code == expected_code
    payload = json.loads(res.stdout)
    assert payload["outcome"] == outcome
