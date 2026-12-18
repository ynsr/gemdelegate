"""Unit tests for cli.py."""

from __future__ import annotations

import json

from typer.testing import CliRunner

from gemdelegate.cli import app

runner = CliRunner()


def test_help_and_help_json():
    res_full = runner.invoke(app, ["--help"])
    assert res_full.exit_code == 0
    assert "NAME:" in res_full.stdout
    assert "COMMANDS" in res_full.stdout
    assert "Exit codes:" in res_full.stdout

    res_json = runner.invoke(app, ["--help-json"])
    assert res_json.exit_code == 0
    data = json.loads(res_json.stdout)
    assert data["name"] == "gemdelegate"
    assert len(data["commands"]) >= 5


def test_schema_command():
    res = runner.invoke(app, ["schema"])
    assert res.exit_code == 0
    data = json.loads(res.stdout)
    assert "field_discovery" in data
    assert "profiles" in data["field_discovery"]
    assert "config_schema" in data


def test_profile_crud_and_csv_header(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))

    # Empty profile list in CSV still emits header row
    res_csv = runner.invoke(app, ["profile", "list", "-o", "csv"])
    assert res_csv.exit_code == 0
    expected_header = (
        "name,type,default,default_model,max_concurrency,enabled,"
        "browser_binary,identity,halted,imported,user_data_dir"
    )
    assert res_csv.stdout.splitlines()[0] == expected_header

    # Add, show, use, dry-run remove, remove
    res_add = runner.invoke(app, ["profile", "add", "work", "--type", "paid", "--default", "--json"])
    assert res_add.exit_code == 0
    assert json.loads(res_add.stdout)["name"] == "work"

    res_show = runner.invoke(app, ["profile", "show", "work", "--json"])
    assert res_show.exit_code == 0
    assert json.loads(res_show.stdout)["type"] == "paid"

    res_use = runner.invoke(app, ["profile", "use", "work", "--json"])
    assert res_use.exit_code == 0
    assert json.loads(res_use.stdout)["default_profile"] == "work"

    res_dry = runner.invoke(app, ["profile", "remove", "ghost", "--dry-run"])
    assert res_dry.exit_code == 0
    assert "exists: false" in res_dry.stdout

    res_rm = runner.invoke(app, ["profile", "remove", "work", "--yes", "--json"])
    assert res_rm.exit_code == 0
    assert json.loads(res_rm.stdout)["removed"] == "work"


def test_completions_show_bash():
    res = runner.invoke(app, ["completions", "show", "bash"])
    assert res.exit_code == 0
    assert "_GEMDELEGATE_COMPLETE" in res.stdout


def test_ask_command_and_spec_aliases(monkeypatch, tmp_path):
    from gemdelegate import cli as cli_mod
    from gemdelegate.runner import AskResult

    captured: dict[str, object] = {}

    def _fake_ask(cfg, **kwargs):
        captured.update(kwargs)
        return AskResult(
            response="hello world",
            model="gemini-2.5-pro",
            profile="work",
            profile_type="paid",
            chat_url="https://gemini.google.com/app/abc",
            repo_path=str(tmp_path),
            elapsed_ms=42,
            completed_at="2026-12-10T00:00:00Z",
        )

    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(cli_mod, "execute_ask", _fake_ask)
    prompt_file = tmp_path / "p.txt"
    prompt_file.write_text("hi", encoding="utf-8")

    res = runner.invoke(
        app,
        [
            "ask",
            "--prompt-file",
            str(prompt_file),
            "--repo-path",
            str(tmp_path),
            "--profile",
            "work",
            "--json",
        ],
    )
    assert res.exit_code == 0
    payload = json.loads(res.stdout)
    assert payload["response"] == "hello world"
    assert captured["prompt_file"] == prompt_file
    assert captured["repo_path"] == tmp_path
    assert captured["profile_name"] == "work"


def test_status_and_doctor_commands(monkeypatch, tmp_path):
    from gemdelegate import cli as cli_mod
    from gemdelegate.runner import StatusResult

    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    seen: dict[str, object] = {}

    def _fake_status(cfg, **kwargs):
        seen.update(kwargs)
        return StatusResult(
            profile="work",
            profile_type="paid",
            proxy_url="socks5://localhost:20170",
            timezone="America/New_York",
            detected_timezone="America/New_York",
            authenticated=True,
            active_slots=0,
            max_concurrency=3,
        )

    monkeypatch.setattr(cli_mod, "execute_status", _fake_status)
    res_status = runner.invoke(app, ["status", "--profile", "work", "-o", "json"])
    assert res_status.exit_code == 0
    assert json.loads(res_status.stdout)["profile"] == "work"
    assert seen["profile_name"] == "work"

    monkeypatch.setattr(
        cli_mod,
        "run_doctor",
        lambda cfg, **kwargs: (True, [{"name": "proxy", "ok": True, "detail": "ok"}]),
    )
    res_doc = runner.invoke(app, ["doctor", "-o", "json"])
    assert res_doc.exit_code == 0
    assert json.loads(res_doc.stdout)["status"] == "ok"


def test_profile_add_spec_aliases(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    res = runner.invoke(
        app,
        [
            "profile",
            "add",
            "aliasprof",
            "--type",
            "paid",
            "--default-model",
            "gemini-2.5-pro",
            "--set-default",
            "--json",
        ],
    )
    assert res.exit_code == 0
    data = json.loads(res.stdout)
    assert data["name"] == "aliasprof"
    assert data["default"] is True


def test_import_brave_removed_and_profile_list_flags_legacy_imported(monkeypatch, tmp_path):
    from gemdelegate.config import add_profile
    from gemdelegate.safety import write_identity_marker

    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))

    res_removed = runner.invoke(app, ["profile", "import-brave", "--list"])
    assert res_removed.exit_code != 0

    _, fresh_dir = add_profile("fresh", "paid")
    write_identity_marker(fresh_dir, "side@example.com", created_via="login")
    add_profile("legacy-brave", "paid", browser_binary="/usr/bin/brave-browser")

    res_list = runner.invoke(app, ["profile", "list", "--json"])
    assert res_list.exit_code == 0
    rows = {row["name"]: row for row in json.loads(res_list.stdout)}
    assert rows["fresh"]["imported"] is False
    assert rows["fresh"]["identity"] == "side@example.com"
    assert rows["legacy-brave"]["imported"] is True
    assert rows["legacy-brave"]["browser_binary"] == "/usr/bin/brave-browser"


def test_ask_headed_headless_flag_and_browser_commands(monkeypatch, tmp_path):
    import os

    from gemdelegate import cli as cli_mod
    from gemdelegate import cli_browser as cli_browser_mod
    from gemdelegate.config import add_profile
    from gemdelegate.locking import BrowserMetadata, write_browser_metadata
    from gemdelegate.runner import AskResult

    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))

    # Test --headed / --headless / omitted on ask
    seen_headed: list[bool | None] = []

    def _fake_ask(cfg, **kwargs):
        seen_headed.append(kwargs.get("headed"))
        return AskResult(
            response="ok",
            model=None,
            profile="work",
            profile_type="paid",
            chat_url="https://gemini.google.com/app/1",
            repo_path=None,
            elapsed_ms=1,
            completed_at="2026-12-11T00:00:00Z",
        )

    monkeypatch.setattr(cli_mod, "execute_ask", _fake_ask)
    assert runner.invoke(app, ["ask", "hi"]).exit_code == 0
    assert runner.invoke(app, ["ask", "--headed", "hi"]).exit_code == 0
    assert runner.invoke(app, ["ask", "--headless", "hi"]).exit_code == 0
    assert seen_headed == [None, True, False]

    # Test browser status & browser stop
    _, pdir = add_profile("work", "paid", set_default=True)
    add_profile("other", "free")
    write_browser_metadata(
        pdir,
        BrowserMetadata(
            pid=os.getpid(),
            ws_url="ws://127.0.0.1:9222/devtools/browser/abc",
            proxy_url="socks5://127.0.0.1:20170",
            timezone="America/New_York",
            headed=True,
        ),
    )

    monkeypatch.setattr(cli_browser_mod, "probe_cdp_endpoint", lambda ws: (True, "Chrome/159.0.0.0"))
    res_status = runner.invoke(app, ["browser", "status", "--json"])
    assert res_status.exit_code == 0
    st_rows = {r["profile"]: r for r in json.loads(res_status.stdout)}
    assert st_rows["work"]["running"] is True
    assert st_rows["work"]["headed"] is True
    assert st_rows["work"]["cdp_alive"] is True
    assert st_rows["other"]["running"] is False

    res_status_one = runner.invoke(app, ["browser", "status", "--profile", "work", "--json"])
    assert res_status_one.exit_code == 0
    assert len(json.loads(res_status_one.stdout)) == 1

    stopped_dirs: list[object] = []
    monkeypatch.setattr(cli_browser_mod, "close_profile_browser", lambda d: stopped_dirs.append(d))
    res_stop = runner.invoke(app, ["browser", "stop", "--profile", "work", "--json"])
    assert res_stop.exit_code == 0
    stop_data = json.loads(res_stop.stdout)
    assert stop_data == [{"profile": "work", "stopped": True}]
    assert stopped_dirs == [pdir]

    res_stop_all = runner.invoke(app, ["browser", "stop", "--all", "--json"])
    assert res_stop_all.exit_code == 0
    assert len(json.loads(res_stop_all.stdout)) == 2


def test_ask_allow_dom_fallback_and_mcp_stdio_command(monkeypatch, tmp_path):
    from gemdelegate import cli as cli_mod
    from gemdelegate.runner import AskResult

    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    seen_fallback: list[bool] = []

    def _fake_ask(cfg, **kwargs):
        seen_fallback.append(bool(kwargs.get("allow_dom_fallback")))
        return AskResult(
            response="ok",
            model=None,
            profile="work",
            profile_type="paid",
            chat_url="https://gemini.google.com/app/1",
            repo_path=None,
            elapsed_ms=1,
            completed_at="2026-12-11T00:00:00Z",
        )

    monkeypatch.setattr(cli_mod, "execute_ask", _fake_ask)
    assert runner.invoke(app, ["ask", "hi"]).exit_code == 0
    assert runner.invoke(app, ["ask", "--allow-dom-fallback", "hi"]).exit_code == 0
    assert seen_fallback == [False, True]

    res_mcp = runner.invoke(
        app,
        ["mcp-stdio"],
        input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n",
    )
    assert res_mcp.exit_code == 0
    assert json.loads(res_mcp.stdout.strip()) == {"jsonrpc": "2.0", "id": 1, "result": {}}


def test_ask_mode_chat_flag_and_help_budget(monkeypatch, tmp_path) -> None:
    from gemdelegate import cli as cli_mod
    from gemdelegate.runner import AskResult

    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    seen_modes: list[str | None] = []

    def _fake_ask(cfg, **kwargs):
        seen_modes.append(kwargs.get("ui_mode"))
        return AskResult(
            response="ok",
            model=None,
            profile="work",
            profile_type="paid",
            chat_url="https://gemini.google.com/app/1",
            repo_path=None,
            elapsed_ms=1,
            completed_at="2026-12-11T00:00:00Z",
        )

    monkeypatch.setattr(cli_mod, "execute_ask", _fake_ask)
    res = runner.invoke(app, ["ask", "--mode", "chat", "Hello"])
    assert res.exit_code == 0, res.output
    assert seen_modes == ["chat"]

    help_res = runner.invoke(app, ["ask", "--help"])
    assert help_res.exit_code == 0
    assert len(help_res.stdout.splitlines()) <= 55
    assert len(help_res.stdout) <= 4500


def test_cli_help_budgets():
    """Root, group, and leaf --help outputs stay within AGENTS.md budgets."""
    root_res = runner.invoke(app, ["--help"])
    assert root_res.exit_code == 0
    assert len(root_res.stdout.splitlines()) <= 120
    assert len(root_res.stdout) <= 12_000

    groups = [["profile"], ["browser"], ["task"], ["completions"]]
    for grp in groups:
        res = runner.invoke(app, [*grp, "--help"])
        assert res.exit_code == 0
        assert len(res.stdout.splitlines()) <= 80, f"{grp} exceeded 80 lines"
        assert len(res.stdout) <= 6_500, f"{grp} exceeded 6500 chars"

    leaves = [
        ["ask"],
        ["login"],
        ["status"],
        ["inspect-dom"],
        ["doctor"],
        ["schema"],
        ["mcp-stdio"],
        ["setup"],
        ["profile", "list"],
        ["profile", "show"],
        ["profile", "add"],
        ["profile", "update"],
        ["profile", "use"],
        ["profile", "rotate"],
        ["profile", "resume"],
        ["profile", "remove"],
        ["browser", "status"],
        ["browser", "stop"],
        ["task", "status"],
        ["task", "cancel"],
        ["completions", "show"],
    ]
    for leaf in leaves:
        res = runner.invoke(app, [*leaf, "--help"])
        assert res.exit_code == 0
        assert len(res.stdout.splitlines()) <= 55, f"{leaf} exceeded 55 lines"
        assert len(res.stdout) <= 4_500, f"{leaf} exceeded 4500 chars"


def test_inspect_dom_help_contract():
    """inspect-dom help reflects non-read-only safety and flag-scoped local writes."""
    res_help = runner.invoke(app, ["inspect-dom", "--help"])
    assert res_help.exit_code == 0
    assert "mutates-local" in res_help.stdout
    assert "only with --dump-dom or --write-config" in res_help.stdout

    res_json = runner.invoke(app, ["inspect-dom", "--help-json"])
    assert res_json.exit_code == 0
    meta = json.loads(res_json.stdout)
    assert meta["safety"] == ["mutates-local"]
    assert "read-only" not in meta["safety"]


def test_ask_stream_json_emits_progress_event(monkeypatch, tmp_path) -> None:
    from gemdelegate import cli as cli_mod
    from gemdelegate.runner import AskResult

    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))

    def _fake_ask(cfg, **kwargs):
        cb = kwargs.get("on_progress")
        assert cb is not None
        cb("t-prog-1", 40.0, "Running tests", 120)
        return AskResult(
            response="done",
            model=None,
            profile="work",
            profile_type="paid",
            chat_url="https://gemini.google.com/app/1",
            repo_path=None,
            elapsed_ms=5,
            completed_at="2026-12-16T00:00:00Z",
        )

    monkeypatch.setattr(cli_mod, "execute_ask", _fake_ask)
    res = runner.invoke(app, ["ask", "--stream", "--json", "Hello"])
    assert res.exit_code == 0, res.output
    events = [json.loads(line) for line in res.stdout.splitlines() if line.strip()]
    prog_events = [e for e in events if e.get("type") == "progress"]
    assert len(prog_events) == 1
    assert prog_events[0]["task_id"] == "t-prog-1"
    assert prog_events[0]["progress_percent"] == 40.0
    assert prog_events[0]["status_summary"] == "Running tests"
    assert prog_events[0]["estimated_remaining_seconds"] == 120


def test_profile_update_cli_fields_clearing_and_errors(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))

    assert runner.invoke(app, ["profile", "add", "work", "--type", "free", "--default"]).exit_code == 0

    res = runner.invoke(
        app,
        [
            "profile",
            "update",
            "work",
            "--type",
            "paid",
            "--model",
            "Pro",
            "--thinking-level",
            "high",
            "--proxy",
            "socks5://user:secret@localhost:20171",
            "--timezone",
            "Europe/Berlin",
            "--expected-country",
            "de",
            "--max-concurrency",
            "2",
            "--disable",
            "--browser-binary",
            "/usr/bin/chromium",
            "--password-store",
            "basic",
            "--extra-arg",
            "--lang=en-US",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["name"] == "work"
    assert data["type"] == "paid"
    assert data["default_model"] == "Pro"
    assert data["default_thinking_level"] == "high"
    assert "secret" not in data["proxy"]
    assert data["timezone"] == "Europe/Berlin"
    assert data["expected_country"] == "DE"
    assert data["max_concurrency"] == 2
    assert data["enabled"] is False
    assert data["browser_binary"] == "/usr/bin/chromium"
    assert data["password_store"] == "basic"
    assert data["extra_args"] == ["--lang=en-US"]

    # Clear optional fields & re-enable
    res_clear = runner.invoke(
        app,
        [
            "profile",
            "update",
            "work",
            "--default-model",
            "",
            "--thinking-level",
            "",
            "--clear-extra-args",
            "--enable",
            "--json",
        ],
    )
    assert res_clear.exit_code == 0, res_clear.output
    cleared = json.loads(res_clear.stdout)
    assert cleared["default_model"] == ""
    assert cleared["default_thinking_level"] == ""
    assert cleared["extra_args"] == []
    assert cleared["enabled"] is True
    assert cleared["max_concurrency"] == 2

    # No-op update raises INVALID_INPUT (exit_code=2)
    from gemdelegate.errors import GemdelegateError

    res_noop = runner.invoke(app, ["profile", "update", "work"])
    assert isinstance(res_noop.exception, GemdelegateError)
    assert res_noop.exception.code == "INVALID_INPUT"
    assert res_noop.exception.exit_code == 2

    # Conflicting extra-arg flags raise INVALID_INPUT (exit_code=2)
    res_conflict = runner.invoke(
        app, ["profile", "update", "work", "--extra-arg", "--foo", "--clear-extra-args"]
    )
    assert isinstance(res_conflict.exception, GemdelegateError)
    assert res_conflict.exception.code == "INVALID_INPUT"
    assert res_conflict.exception.exit_code == 2

    # Unknown profile raises PROFILE_NOT_FOUND (exit_code=2)
    res_missing = runner.invoke(app, ["profile", "update", "ghost", "--enable"])
    assert isinstance(res_missing.exception, GemdelegateError)
    assert res_missing.exception.code == "PROFILE_NOT_FOUND"
    assert res_missing.exception.exit_code == 2
