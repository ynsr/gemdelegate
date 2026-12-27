"""Unit tests for retry_context.sanitize_continue_prompt."""

from __future__ import annotations

import pytest

from gemdelegate.retry_context import DEFAULT_CONTINUE_PROMPT, sanitize_continue_prompt


class TestSanitizeContinuePrompt:
    def test_issue_20_exact_sample(self) -> None:
        raw = (
            "Continue the unfinished job. The previous run exited with code 1. Stderr/output tail:\n\n"
            "INTERNAL_ERROR — Page.goto: Timeout 120000ms exceeded.\n\n"
            "Call log:\n\n"
            '- navigating to "https://gemini.google.com/app", waiting until "domcontentloaded"'
            " — re-run with -v for a traceback"
        )
        assert sanitize_continue_prompt(raw) == "Continue the unfinished job."

    def test_playwright_locator_timeout_and_indented_call_log(self) -> None:
        raw = (
            "Resume implementing the fix. Previous run failed with exit code 1.\n"
            "Stderr tail:\n"
            "playwright._impl._errors.TimeoutError: Locator.click: Timeout 30000ms exceeded.\n"
            "Call log:\n"
            '  - waiting for locator("div[contenteditable=\'true\']")\n'
            "  - locator resolved to <div contenteditable='true'></div>\n"
            "  - attempting click action\n"
        )
        assert sanitize_continue_prompt(raw) == "Resume implementing the fix."

    @pytest.mark.parametrize(
        "noise",
        [
            "TargetClosedError: Target page, context or browser has been closed",
            "Target page, context or browser has been closed",
            "Execution context was destroyed, most likely because of a navigation.",
            "Protocol error (Runtime.callFunctionOn): Target closed.",
            "BrowserType.connect_over_cdp: connect ECONNREFUSED 127.0.0.1:9222",
            "Page.goto: net::ERR_PROXY_CONNECTION_FAILED at https://gemini.google.com/app",
            "net::ERR_CONNECTION_REFUSED",
            '- navigating to "https://gemini.google.com/app", waiting until "domcontentloaded"',
            "DevTools listening on ws://127.0.0.1:9222/devtools/browser/abc123",
            "[12345:12345:1220/131949.123456:ERROR:bus.cc(407)] Failed to connect to the bus",
            "Opening in existing browser session.",
            "warning: RESPONSE_TIMEOUT; retrying with --continue on https://gemini.google.com/app/abc",
            (
                'warning: mcp.workspace_roots drifts from GemBridge '
                '(primary (""): configured=/a != GemBridge=/b); using GemBridge live roots'
            ),
            "warning: GemBridge live workspace_roots unavailable and mcp.workspace_roots is empty; using raw repo path",
            "warning: repo path /tmp/other is outside GemBridge workspace_roots",
            "warning: repo path /tmp/other is outside configured mcp.workspace_roots",
            "[profile=work model=Pro elapsed=1234ms]",
        ],
    )
    def test_strips_individual_host_and_driver_errors(self, noise: str) -> None:
        raw = f"Continue the job. The previous run exited with code 1. Stderr/output tail:\n\n{noise}"
        assert sanitize_continue_prompt(raw) == "Continue the job."

    def test_strips_gmd_bracket_error_and_rich_hint(self) -> None:
        raw = (
            "Continue working on the PR.\n\n"
            "Error [TRANSIENT_UI_ERROR]: Gemini Web showed a transient error banner\n"
            "Hint: retry with --continue"
        )
        assert sanitize_continue_prompt(raw) == "Continue working on the PR."

    def test_strips_single_line_and_multiline_json_host_errors(self) -> None:
        single = (
            "Continue the job. The previous run exited with code 3. Stderr/output tail:\n\n"
            '{"error": {"code": "PROXY_UNREACHABLE", "message": "cannot connect", "hint": "start proxy"}}'
        )
        assert sanitize_continue_prompt(single) == "Continue the job."

        multi = (
            "Continue the job.\n"
            "Stderr:\n"
            "{\n"
            '  "error": {\n'
            '    "code": "UI_SELECTOR_FAILED",\n'
            '    "message": "composer not found"\n'
            "  }\n"
            "}\n"
        )
        assert sanitize_continue_prompt(multi) == "Continue the job."

    def test_strips_fenced_playwright_error_and_removes_empty_fence(self) -> None:
        raw = (
            "Continue the unfinished job. The previous run exited with code 1. Stderr/output tail:\n\n"
            "```\n"
            "INTERNAL_ERROR — Page.goto: Timeout 120000ms exceeded.\n"
            "Call log:\n"
            '- navigating to "https://gemini.google.com/app"\n'
            "```\n"
        )
        assert sanitize_continue_prompt(raw) == "Continue the unfinished job."

    def test_strips_gemdelegate_python_traceback(self) -> None:
        raw = (
            "Continue the unfinished job. The previous run exited with code 1. Stderr/output tail:\n\n"
            "Traceback (most recent call last):\n"
            '  File "/home/bs/projects/gemdelegate/src/gemdelegate/backend.py", line 412, in ask\n'
            '    await page.goto(target_url, wait_until="domcontentloaded")\n'
            '  File "/venv/lib/python3.13/site-packages/playwright/_impl/_page.py", line 552, in goto\n'
            "    return await self._main_frame.goto(**locals_to_params(locals()))\n"
            "playwright._impl._errors.TimeoutError: Page.goto: Timeout 120000ms exceeded.\n"
            "Call log:\n"
            '  - navigating to "https://gemini.google.com/app", waiting until "domcontentloaded"\n'
        )
        assert sanitize_continue_prompt(raw) == "Continue the unfinished job."

    def test_preserves_user_project_traceback(self) -> None:
        raw = (
            "Continue the unfinished job. The previous run exited with code 1. Stderr/output tail:\n\n"
            "Traceback (most recent call last):\n"
            '  File "src/myapp/billing.py", line 42, in calculate_total\n'
            "    raise ValueError('negative amount')\n"
            "ValueError: negative amount"
        )
        assert sanitize_continue_prompt(raw) == raw

    def test_mixed_tail_preserves_project_error_and_strips_playwright_error(self) -> None:
        raw = (
            "Continue the unfinished job. The previous run exited with code 1. Stderr/output tail:\n\n"
            "FAILED tests/test_auth.py::test_login - AssertionError: expected 200\n"
            "INTERNAL_ERROR — Page.goto: Timeout 120000ms exceeded.\n"
            "Call log:\n"
            '  - navigating to "https://gemini.google.com/app", waiting until "domcontentloaded"\n'
        )
        result = sanitize_continue_prompt(raw)
        assert "FAILED tests/test_auth.py::test_login - AssertionError: expected 200" in result
        assert "Stderr/output tail:" in result
        assert "Page.goto" not in result
        assert "INTERNAL_ERROR" not in result
        assert "Call log:" not in result

    @pytest.mark.parametrize(
        "task_err",
        [
            "Error [ACCEPTANCE_FAILED]: pytest failed with exit code 1",
            "Error [TASK_BLOCKED]: waiting on credentials",
            "Error [TASK_FAILED]: build failed",
            '{"error": {"code": "ACCEPTANCE_FAILED", "message": "tests failed"}}',
        ],
    )
    def test_preserves_task_level_error_codes(self, task_err: str) -> None:
        raw = f"Continue the job. Stderr/output tail:\n\n{task_err}"
        assert sanitize_continue_prompt(raw) == raw

    def test_pure_noise_falls_back_to_default_continue_prompt(self) -> None:
        raw = (
            "INTERNAL_ERROR — Page.goto: Timeout 120000ms exceeded.\n\n"
            "Call log:\n\n"
            '- navigating to "https://gemini.google.com/app", waiting until "domcontentloaded"'
        )
        assert sanitize_continue_prompt(raw) == DEFAULT_CONTINUE_PROMPT

    def test_preserves_legitimate_prose_mentioning_playwright_or_codes(self) -> None:
        prose = "Now add a unit test covering Page.goto timeouts and INTERNAL_ERROR handling in retry_context.py."
        assert sanitize_continue_prompt(prose) == prose


def test_preserves_bare_generic_object_method_errors() -> None:
    prompt = (
        "Continue fixing the backend.\n"
        "Page.goto: Timeout 30000ms exceeded.\n"
        "TimeoutError: Response.finished: Timeout 30000ms exceeded.\n"
        "Worker.process: database connection refused\n"
        "Response.status: expected 200, got 500\n"
    )
    out = sanitize_continue_prompt(prompt)
    assert "Page.goto:" not in out
    assert "TimeoutError: Response.finished:" not in out
    assert "Worker.process: database connection refused" in out
    assert "Response.status: expected 200, got 500" in out


def test_call_log_blank_line_does_not_swallow_indented_content() -> None:
    prompt = (
        "Continue fixing the parser.\n"
        "Call log:\n"
        "\n"
        "  - waiting for locator('div')\n"
        "    some wrapped detail\n"
        "\n"
        "    def user_code():\n"
        "        return 42\n"
    )
    out = sanitize_continue_prompt(prompt)
    assert "Call log:" not in out
    assert "waiting for locator" not in out
    assert "some wrapped detail" not in out
    assert "    def user_code():" in out
    assert "        return 42" in out
