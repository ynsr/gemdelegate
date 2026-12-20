"""Tests for Task 3: --continue saved chat sessions."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from gemdelegate.backend import FakeBackend
from gemdelegate.cli import app
from gemdelegate.config import Config, ProfileConfig
from gemdelegate.errors import GemdelegateError
from gemdelegate.runner import execute_ask
from gemdelegate.session import (
    ChatSession,
    is_continuable_chat_url,
    load_session,
    save_session,
    session_path_for,
)
from gemdelegate.task_queue import report_task_done


def _mock_geoip_transport() -> httpx.MockTransport:
    return httpx.MockTransport(
        lambda req: httpx.Response(200, json={"timezone": {"id": "America/New_York"}, "country_code": "US"})
    )


def _mock_hub_transport() -> httpx.MockTransport:
    return httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True}))


def _make_cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, mcp_enabled: bool = False) -> Config:
    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr("gemdelegate.runner.verify_proxy_running", lambda *a, **kw: None)
    cfg = Config(
        default_profile="work",
        profiles={"work": ProfileConfig(type="paid", default_model="Pro")},
    )
    cfg.mcp.enabled = mcp_enabled
    cfg.pacing.min_delay_s = 0.0
    return cfg


class TestContinuableUrl:
    @pytest.mark.parametrize(
        "url",
        [
            "https://gemini.google.com/app/abc123def456",
            "https://gemini.google.com/app/abc123def456/",
            "https://gemini.google.com/u/0/app/xyz_789-0",
            "https://gemini.google.com/u/2/app/chat42",
        ],
    )
    def test_valid_urls(self, url: str) -> None:
        assert is_continuable_chat_url(url) is True

    @pytest.mark.parametrize(
        "url",
        [
            "",
            "https://gemini.google.com/app",
            "https://gemini.google.com/app/",
            "https://gemini.google.com/u/0/app",
            "https://gemini.google.com/u/0/app/",
            "http://gemini.google.com/app/abc123",
            "https://example.com/app/abc123",
            "not-a-url",
        ],
    )
    def test_invalid_urls(self, url: str) -> None:
        assert is_continuable_chat_url(url) is False


class TestSessionStorage:
    def test_roundtrip_and_permissions(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
        repo = str(tmp_path / "repo-a")
        sess = ChatSession(
            chat_url="https://gemini.google.com/app/chat001",
            mentioned_app="@Gembridge",
            task_mode=True,
            model="Pro",
            updated_at="2026-12-12T00:00:00Z",
        )
        saved_path = save_session("work", repo, sess)
        assert saved_path == session_path_for("work", repo)
        assert saved_path.parent == tmp_path / "cfg" / "sessions"
        assert stat.S_IMODE(saved_path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(saved_path.stat().st_mode) == 0o600

        loaded = load_session("work", repo)
        assert loaded == sess
        assert load_session("work", str(tmp_path / "repo-b")) is None
        assert load_session("other", repo) is None

    def test_refuses_symlinked_session_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
        target = tmp_path / "outside.json"
        target.write_text('{"chat_url": "https://gemini.google.com/app/evil"}', encoding="utf-8")

        path = session_path_for("work", None)
        path.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, path)

        with pytest.raises(GemdelegateError) as exc_load:
            load_session("work", None)
        assert exc_load.value.code == "INVALID_INPUT"

        with pytest.raises(GemdelegateError) as exc_save:
            save_session(
                "work",
                None,
                ChatSession(chat_url="https://gemini.google.com/app/abc123"),
            )
        assert exc_save.value.code == "INVALID_INPUT"

    def test_refuses_symlinked_sessions_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        outside_dir = tmp_path / "outside_dir"
        outside_dir.mkdir()
        os.symlink(outside_dir, cfg_dir / "sessions")

        with pytest.raises(GemdelegateError) as exc_load:
            load_session("work", None)
        assert exc_load.value.code == "INVALID_INPUT"

        with pytest.raises(GemdelegateError) as exc_save:
            save_session(
                "work",
                None,
                ChatSession(chat_url="https://gemini.google.com/app/abc123"),
            )
        assert exc_save.value.code == "INVALID_INPUT"

    def test_corrupt_session_json_raises_invalid_input_with_hint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
        path = session_path_for("work", None)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not valid json", encoding="utf-8")

        with pytest.raises(GemdelegateError) as exc_info:
            load_session("work", None)
        assert exc_info.value.code == "INVALID_INPUT"
        assert exc_info.value.hint.strip() != ""


class TestContinueRunnerAndCli:
    def test_continue_missing_session_raises_invalid_input_with_hint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = _make_cfg(tmp_path, monkeypatch, mcp_enabled=False)
        be = FakeBackend()
        with pytest.raises(GemdelegateError) as exc_info:
            execute_ask(
                cfg,
                prompt_arg="follow up",
                no_prefix=True,
                continue_session=True,
                backend=be,
                geoip_transport=_mock_geoip_transport(),
            )
        assert exc_info.value.code == "INVALID_INPUT"
        assert exc_info.value.hint.strip() != ""

    def test_continue_and_chat_url_combined_uses_targeted_url(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = _make_cfg(tmp_path, monkeypatch, mcp_enabled=False)
        be = FakeBackend(chat_url="https://gemini.google.com/app/abc123")
        res = execute_ask(
            cfg,
            prompt_arg="hello",
            no_prefix=True,
            continue_session=True,
            chat_url="https://gemini.google.com/app/abc123",
            backend=be,
            geoip_transport=_mock_geoip_transport(),
        )
        assert res.chat_url == "https://gemini.google.com/app/abc123"
        assert be.calls[0]["is_continuation"] is True

    def test_save_then_continue_reuses_url_and_omits_mention(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = _make_cfg(tmp_path, monkeypatch, mcp_enabled=True)
        repo = tmp_path / "myrepo"
        repo.mkdir()

        def _auto_report(prompt: str) -> None:
            # Extract task_id from wakeup prompt
            marker = 'task_id="'
            idx = prompt.index(marker) + len(marker)
            tid = prompt[idx : prompt.index('"', idx)]
            report_task_done(tid, outcome="completed", summary="done")

        be1 = FakeBackend(chat_url="https://gemini.google.com/app/saved999", on_ask=_auto_report)
        res1 = execute_ask(
            cfg,
            prompt_arg="first task",
            repo_path=repo,
            backend=be1,
            geoip_transport=_mock_geoip_transport(),
            hub_transport=_mock_hub_transport(),
        )
        assert res1.chat_url == "https://gemini.google.com/app/saved999"
        assert "@Gembridge" in be1.calls[0]["prompt"]
        assert be1.calls[0]["is_continuation"] is False

        be2 = FakeBackend(chat_url="https://gemini.google.com/app/saved999", on_ask=_auto_report)
        res2 = execute_ask(
            cfg,
            prompt_arg="second task",
            repo_path=repo,
            continue_session=True,
            backend=be2,
            geoip_transport=_mock_geoip_transport(),
            hub_transport=_mock_hub_transport(),
        )
        assert res2.chat_url == "https://gemini.google.com/app/saved999"
        assert be2.calls[0]["chat_url"] == "https://gemini.google.com/app/saved999"
        assert be2.calls[0]["is_continuation"] is True
        assert "@Gembridge" not in be2.calls[0]["prompt"]
        assert "second task" in be2.calls[0]["prompt"]
        assert "@running-gembridge-tasks" in be2.calls[0]["prompt"]
        assert "gmd__get_pending_task" not in be2.calls[0]["prompt"]

    def test_cli_continue_flag_accepted_with_chat_url(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from gemdelegate.runner import AskResult

        monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
        monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
        seen: dict[str, object] = {}

        def _fake_ask(_cfg: Config, **kwargs: object) -> AskResult:
            seen.update(kwargs)
            return AskResult(
                response="ok",
                model="Neon",
                profile="work",
                profile_type="paid",
                chat_url="https://gemini.google.com/app/abc123",
                repo_path=None,
                elapsed_ms=5,
                completed_at="2026-12-12T00:00:00Z",
            )

        monkeypatch.setattr("gemdelegate.cli.execute_ask", _fake_ask)
        runner = CliRunner()
        res = runner.invoke(
            app,
            ["ask", "hello", "--continue", "--chat-url", "https://gemini.google.com/app/abc123"],
        )
        assert res.exit_code == 0
        assert seen["continue_session"] is True
        assert seen["chat_url"] == "https://gemini.google.com/app/abc123"


def test_continue_with_chat_url_skips_mention_and_does_not_require_saved_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_cfg(tmp_path, monkeypatch, mcp_enabled=True)
    captured: dict[str, object] = {}

    class _CapBackend(FakeBackend):
        async def ask(self, **kwargs):
            captured.update(kwargs)
            report_task_done(kwargs["task_id"], outcome="completed", summary="continued")
            return await super().ask(**kwargs)

    url = "https://gemini.google.com/app/thread999"
    res = execute_ask(
        cfg,
        prompt_arg="follow up",
        chat_url=url,
        continue_session=True,
        backend=_CapBackend(),
        geoip_transport=_mock_geoip_transport(),
        hub_transport=_mock_hub_transport(),
    )
    assert res.outcome == "completed"
    assert captured["chat_url"] == url
    assert captured["is_continuation"] is True
    assert "@Gembridge" not in str(captured["prompt"])


def test_continue_filters_playwright_errors_from_retry_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_cfg(tmp_path, monkeypatch, mcp_enabled=True)
    captured: dict[str, object] = {}

    class _CapBackend(FakeBackend):
        async def ask(self, **kwargs):
            captured.update(kwargs)
            report_task_done(kwargs["task_id"], outcome="completed", summary="continued")
            return await super().ask(**kwargs)

    noisy_prompt = (
        "Continue the unfinished job. The previous run exited with code 1. Stderr/output tail:\n\n"
        "INTERNAL_ERROR — Page.goto: Timeout 120000ms exceeded.\n\n"
        "Call log:\n\n"
        '- navigating to "https://gemini.google.com/app", waiting until "domcontentloaded"'
        " — re-run with -v for a traceback"
    )
    res = execute_ask(
        cfg,
        prompt_arg=noisy_prompt,
        chat_url="https://gemini.google.com/app/thread999",
        continue_session=True,
        backend=_CapBackend(),
        geoip_transport=_mock_geoip_transport(),
        hub_transport=_mock_hub_transport(),
    )
    assert res.outcome == "completed"
    sent = str(captured["prompt"])
    assert "Continue the unfinished job." in sent
    assert "Page.goto" not in sent
    assert "INTERNAL_ERROR" not in sent
    assert "Call log:" not in sent
    assert "Stderr/output tail:" not in sent


def test_initial_ask_does_not_filter_playwright_errors_from_user_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_cfg(tmp_path, monkeypatch, mcp_enabled=True)
    captured: dict[str, object] = {}

    class _CapBackend(FakeBackend):
        async def ask(self, **kwargs):
            captured.update(kwargs)
            report_task_done(kwargs["task_id"], outcome="completed", summary="fixed")
            return await super().ask(**kwargs)

    prompt = (
        "Fix this Playwright error in our test suite:\n\n"
        "Page.goto: Timeout 120000ms exceeded.\n"
        "Call log:\n"
        '- navigating to "https://gemini.google.com/app", waiting until "domcontentloaded"'
    )
    res = execute_ask(
        cfg,
        prompt_arg=prompt,
        continue_session=False,
        backend=_CapBackend(),
        geoip_transport=_mock_geoip_transport(),
        hub_transport=_mock_hub_transport(),
    )
    assert res.outcome == "completed"
    sent = str(captured["prompt"])
    assert "Page.goto: Timeout 120000ms exceeded." in sent
    assert "Call log:" in sent


def test_continue_dom_fallback_also_filters_playwright_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_cfg(tmp_path, monkeypatch, mcp_enabled=False)
    be = FakeBackend(chat_url="https://gemini.google.com/app/dom999")
    noisy_prompt = (
        "Continue the unfinished job. The previous run exited with code 1. Stderr/output tail:\n\n"
        "INTERNAL_ERROR — Page.goto: Timeout 120000ms exceeded.\n\n"
        "Call log:\n\n"
        '- navigating to "https://gemini.google.com/app", waiting until "domcontentloaded"'
    )
    execute_ask(
        cfg,
        prompt_arg=noisy_prompt,
        no_prefix=True,
        chat_url="https://gemini.google.com/app/dom999",
        continue_session=True,
        backend=be,
        geoip_transport=_mock_geoip_transport(),
    )
    assert be.calls[0]["prompt"] == "Continue the unfinished job."
