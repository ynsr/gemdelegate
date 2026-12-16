# Harden Gemini Web UI Startup, Simplify Task Delegation, & Add Progress Reporting — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans (Native, recommended) or superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement the 9 improvements from `ynsr/gemdelegate#7`: 2-minute Web UI page-load timeout, complete removal of `get_pending_task`/pull-mode, 15-minute sliding inactivity watchdog with `report_task_progress` MCP tool, random 1–2s pre-submit delay, managed browser/tab/composer reuse, Chat vs Task mode toggle, and a bundled autonomous Gemini Web worker AI skill.

**Architecture:** Remove pull-mode atomically in Task 1 so `uv run pytest -q` stays green at every commit. Keep pure domain logic in focused modules (`config.py`, `selectors.py`, `task_queue.py`, `mcp_stdio.py`, `dom_extract.py`, `output.py`), keep browser/CDP lifecycle in `backend.py`, `inspect_runner.py`, and `doctor.py`, and wire orchestration/CLI in `runner.py`, `session.py`, `cli.py`, `cli_task.py`, and `cli_catalog.py`. All behavior is verified offline with `FakeBackend`, fake Playwright locators/pages, `CliRunner`, and `httpx.MockTransport`.

**Tech Stack:** Python 3.12+, Typer, Pydantic v2, Playwright, Rich, pytest, ruff, mypy.

**Spec:** `docs/superpowers/specs/2026-12-16-harden-startup-simplify-delegation-progress-design.md`

## Global Constraints

- stdout carries data only; logs, prompts, warnings, and errors go to stderr.
- Never alter safety exit codes `5` (`NEEDS_HUMAN`) or `6` (`RATE_LIMITED`) or profile-halting semantics.
- Keep proxy, timezone, and headed-mode mismatch recycling in `ensure_cdp_browser()` intact.
- Keep the browser-side `[approvals]` fail-closed MCP confirmation-card handler in `approvals.py` intact.
- Keep `backend.py` lean (put DOM/composer/mode helpers in `dom_extract.py` so `backend.py` stays under 900 lines).
- CLI Help Contract: update `cli_catalog.py` for every added/removed flag or tool description; stay within help line/char budgets (root ≤120L/12,000c, group ≤80L/6,500c, leaf ≤55L/4,500c) and pass `make check` (`ruff` + `mypy` + `pytest >=75% cov` + `scripts/verify-cli`).
- `CHANGELOG.md` is append-only (one line ≤150 chars ending with `[7]`).

## Review Focus

- `report_task_progress` receiving `progress_percent=True` (Python `bool` is an `int` subclass), `NaN`/`Inf`, `< 0`, `> 100`, or negative `estimated_remaining_seconds` must be rejected with `isError: true` rather than corrupting task state (pinned to Task 3).
- Existing `config.toml` files that still contain removed `[mcp] task_delivery` or `max_prompt_bytes` keys must fail cleanly with `CONFIG_ERROR` (exit `2`) pointing to the config file path (pinned to Task 1).
- On a Gemini account without the `Task`/`Chat` segmented toggle widget (`chat-spark-toggle`), `--mode chat` must succeed without error, whereas if `task_mode_button` IS visible and `chat_mode_button` is missing, `--mode chat` must fail closed with `GATE_MISMATCH` (pinned to Task 4).
- Once `nudged = True` sets `deadline = now + nudge_wait_s` (30s) in `backend.py`, DOM deltas or progress heartbeats must NOT expand `deadline` back to `now + timeout_s` (900s) (pinned to Task 5).
- When `RESPONSE_TIMEOUT` fires on a task that Gemini already reported in the final milliseconds (race condition), `runner.py` must suppress `fail_task`'s `"already reported"` `ValueError` instead of masking the original `RESPONSE_TIMEOUT`; and rapid DOM deltas must throttle `touch_task_activity()` writes to at most once every 30s (pinned to Task 5 & Task 6).

---

## File Structure

- Create: `src/gemdelegate/skills/gemini-web-worker/SKILL.md` — bundled autonomous worker AI skill for Gemini Web.
- Modify: `src/gemdelegate/config.py` — delete `TaskDelivery`, `task_delivery`, `max_prompt_bytes`; update defaults (`timeout_s=900`, `task_ttl_s=900`); add `UiMode`, `page_load_timeout_s=120`, `max_task_duration_s=0`, `submit_delay_min_s=1.0`, `submit_delay_max_s=2.0`, `default_mode="task"`, `worker_skill_path=""`, `chat_mode_button=[]`.
- Modify: `src/gemdelegate/selectors.py` — add `chat_mode_button` to `SelectorSet`, `_DEFAULTS`, and `build_selectors()`.
- Modify: `src/gemdelegate/task_queue.py` — delete pull-mode (`claim_task`, `build_wakeup_prompt`, `MAX_TASK_PROMPT_BYTES`, `"claimed"`, `claimed_at`), add `TaskProgress`, `report_task_progress`, `touch_task_activity`, `fail_task`, `load_worker_skill`, reject `"failed"` in `cancel_task`, and update `report_task_done` & `build_inline_prompt`.
- Modify: `src/gemdelegate/mcp_stdio.py` — delete `get_pending_task`, add `report_task_progress` with strict validation.
- Modify: `src/gemdelegate/setup_mcp.py` — update next steps to reference `gmd__report_task_progress` & `gmd__report_task_done`.
- Modify: `src/gemdelegate/dom_extract.py` — add `read_composer_text`, `prepare_composer_prompt`, and `ensure_ui_mode`.
- Modify: `src/gemdelegate/backend.py` — wire `page_load_timeout_s`, `bring_to_front()`, URL-match skip `goto`, `prepare_composer_prompt`, `_pre_submit_delay` (default `0.0`/`0.0` in `__init__`), `ui_mode`, sliding watchdog (`on_activity_check`, `on_dom_activity`, `max_task_duration_s`, guarded by `not nudged`), and Stop button click on timeout.
- Modify: `src/gemdelegate/inspect_runner.py` & `src/gemdelegate/doctor.py` — pass `cfg.limits.page_load_timeout_s` to `page.goto` / `be.probe_auth`.
- Modify: `src/gemdelegate/output.py` — add `emit_stream_progress`.
- Modify: `src/gemdelegate/session.py` — record `ui_mode` on `ChatSession` with legacy JSON fallback.
- Modify: `src/gemdelegate/runner.py` — remove `pull_task`/`task_delivery`, wire `ui_mode`, `page_load_timeout_s`, `max_task_duration_s`, `submit_delay_min_s`/`max_s`, `on_progress`, throttled `touch_task_activity`, `fail_task` on `RESPONSE_TIMEOUT`, and worker skill loading.
- Modify: `src/gemdelegate/cli.py`, `src/gemdelegate/cli_task.py`, `src/gemdelegate/cli_catalog.py` — remove `--pull-task`, add `--mode task|chat`, wire `on_progress`, update `gmd task status` columns and help catalog.
- Modify: `AGENTS.md`, `README.md`, `docs/mcp-hub-setup.md`, `CHANGELOG.md`.

---

### Task 1: Atomic Pull-Mode Removal (Keep Full Suite Green)

**Files:**
- Modify: `src/gemdelegate/config.py`, `src/gemdelegate/task_queue.py`, `src/gemdelegate/mcp_stdio.py`, `src/gemdelegate/runner.py`, `src/gemdelegate/cli.py`, `src/gemdelegate/cli_task.py`, `src/gemdelegate/cli_catalog.py`, `src/gemdelegate/setup_mcp.py`
- Test: `tests/unit/test_config.py`, `tests/unit/test_task_queue.py`, `tests/unit/test_mcp_stdio.py`, `tests/unit/test_runner.py`, `tests/unit/test_cli.py`, `tests/test_task_cli.py`, `tests/test_continue_session.py`, `tests/unit/test_setup_mcp.py`

**Interfaces:**
- Removes: `TaskDelivery`, `McpConfig.task_delivery`, `McpConfig.max_prompt_bytes`, `claim_task`, `build_wakeup_prompt`, `MAX_TASK_PROMPT_BYTES`, `TaskRecord.claimed_at`, `"claimed"` status, `get_pending_task` MCP tool, `--pull-task` CLI option, `execute_ask(..., pull_task=...)`.

- [ ] **Step 1: Write failing tests asserting pull-mode removal**

Add to `tests/unit/test_config.py`:
```python
from pathlib import Path
import pytest
from gemdelegate.config import Config, load_config
from gemdelegate.errors import GemdelegateError


def test_removed_mcp_keys_fail_with_config_error(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text('[mcp]\ntask_delivery = "pull"\nmax_prompt_bytes = 44000\n', encoding="utf-8")
    with pytest.raises(GemdelegateError) as exc_info:
        load_config(cfg_file)
    assert exc_info.value.code == "CONFIG_ERROR"
    assert str(cfg_file) in exc_info.value.message
```

Add to `tests/unit/test_mcp_stdio.py`:
```python
from gemdelegate.mcp_stdio import handle_jsonrpc_message


def test_get_pending_task_is_unknown_tool() -> None:
    resp = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_pending_task", "arguments": {"task_id": "abcd1234"}}}
    )
    assert resp is not None
    assert resp["result"]["isError"] is True
```

- [ ] **Step 2: Run targeted tests to verify they fail**

Run: `uv run pytest tests/unit/test_config.py tests/unit/test_mcp_stdio.py -k "removed_mcp_keys or get_pending_task_is_unknown" -v`
Expected: FAIL.

- [ ] **Step 3: Delete pull-mode code across all modules and update affected tests**

- `config.py`: delete `TaskDelivery`, `McpConfig.task_delivery`, `McpConfig.max_prompt_bytes`, `_valid_prompt_bytes`.
- `task_queue.py`: delete `MAX_TASK_PROMPT_BYTES`, `claim_task()`, `build_wakeup_prompt()`, `TaskRecord.claimed_at`, `"claimed"` from `TaskStatus`, `max_prompt_bytes` from `enqueue_task()`, and `"claimed"` from `cancel_task()` docstring.
- `mcp_stdio.py`: delete `get_pending_task` from `TOOLS` and `_dispatch_tool_call()`, remove `claim_task` import.
- `runner.py`: delete `TaskDelivery` import, `build_wakeup_prompt` import, `_TurnContext.task_delivery`, `execute_ask(..., pull_task=...)`; always call `build_inline_prompt()`.
- `cli.py`: delete `--pull-task` option and `pull_task=pull_task` forwarding.
- `cli_task.py` & `cli_catalog.py`: remove `"claimed"` and `"44 KB prompt cap."` / `--pull-task` references.
- `setup_mcp.py`: update `next_steps[1]` to remove `gmd__get_pending_task`.
- Update/remove old pull-mode tests in `test_config.py`, `test_task_queue.py`, `test_mcp_stdio.py`, `test_runner.py`, `test_cli.py`, `test_task_cli.py` (lines 15, 75, 87, 91, 102), `test_continue_session.py` (lines 25, 161–168), and `test_setup_mcp.py`.

- [ ] **Step 4: Run full test suite to verify zero broken imports/tests**

Run: `uv run pytest -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/ tests/
git commit -m "[7] Remove get_pending_task and pull-mode delivery atomically"
```

---

### Task 2: New Config Defaults/Fields & `chat_mode_button` Selectors

**Files:**
- Modify: `src/gemdelegate/config.py:20-235`
- Modify: `src/gemdelegate/selectors.py:10-116`
- Test: `tests/unit/test_config.py`
- Test: `tests/test_selectors_and_inspect.py`

**Interfaces:**
- Produces in `gemdelegate.config`:
  - `UiMode = Literal["task", "chat"]`
  - `LimitsConfig`: `timeout_s: int = 900`, `page_load_timeout_s: int = 120`, `max_task_duration_s: int = 0`, `submit_delay_min_s: float = 1.0`, `submit_delay_max_s: float = 2.0`, `default_mode: UiMode = "task"`
  - `McpConfig`: `task_ttl_s: int = 900`, `worker_skill_path: str = ""`
  - `SelectorsConfig`: `chat_mode_button: list[str] = []`
- Produces in `gemdelegate.selectors`: `SelectorSet.chat_mode_button: tuple[str, ...]`

- [ ] **Step 1: Write the failing tests**

Add to `tests/unit/test_config.py`:
```python
import pytest
from gemdelegate.config import Config, LimitsConfig


def test_new_default_timeouts_delays_and_mode() -> None:
    cfg = Config()
    assert cfg.limits.timeout_s == 900
    assert cfg.limits.page_load_timeout_s == 120
    assert cfg.limits.max_task_duration_s == 0
    assert cfg.limits.submit_delay_min_s == 1.0
    assert cfg.limits.submit_delay_max_s == 2.0
    assert cfg.limits.default_mode == "task"
    assert cfg.mcp.task_ttl_s == 900
    assert cfg.mcp.worker_skill_path == ""


def test_limits_submit_delay_and_page_load_validation() -> None:
    with pytest.raises(ValueError, match="submit_delay_min_s"):
        LimitsConfig(submit_delay_min_s=2.5, submit_delay_max_s=1.5)
    with pytest.raises(ValueError, match="page_load_timeout_s"):
        LimitsConfig(page_load_timeout_s=0)
    with pytest.raises(ValueError, match="max_task_duration_s"):
        LimitsConfig(max_task_duration_s=-1)
```

Add to `tests/test_selectors_and_inspect.py`:
```python
from gemdelegate.config import SelectorsConfig
from gemdelegate.selectors import build_selectors


def test_chat_mode_button_selectors_default_and_override() -> None:
    s = build_selectors(SelectorsConfig(chat_mode_button=['button[aria-label="Custom Chat"]']))
    assert s.chat_mode_button[0] == 'button[aria-label="Custom Chat"]'
    assert any("Chat" in sel for sel in s.chat_mode_button[1:])
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/test_config.py tests/test_selectors_and_inspect.py -k "new_default_timeouts or limits_submit_delay or chat_mode_button" -v`
Expected: FAIL.

- [ ] **Step 3: Implement config & selectors updates**

Add `UiMode`, new `LimitsConfig`/`McpConfig`/`SelectorsConfig` fields and validators in `src/gemdelegate/config.py`, and `chat_mode_button` in `src/gemdelegate/selectors.py`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/test_config.py tests/test_selectors_and_inspect.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/gemdelegate/config.py src/gemdelegate/selectors.py tests/unit/test_config.py tests/test_selectors_and_inspect.py
git commit -m "[7] Update config defaults and add chat_mode_button selectors"
```

---

### Task 3: Bundled Worker AI Skill, Progress/Activity/Fail Queue Ops, & `report_task_progress` MCP Tool

**Files:**
- Create: `src/gemdelegate/skills/gemini-web-worker/SKILL.md`
- Modify: `src/gemdelegate/task_queue.py`
- Modify: `src/gemdelegate/mcp_stdio.py`
- Modify: `src/gemdelegate/setup_mcp.py`
- Test: `tests/unit/test_task_queue.py`, `tests/unit/test_mcp_stdio.py`, `tests/unit/test_setup_mcp.py`

**Interfaces:**
- Produces in `gemdelegate.task_queue`:
  - `TaskStatus = Literal["pending", "reported", "cancelled", "failed"]`
  - `TaskProgress(progress_percent: float, status_summary: str, estimated_remaining_seconds: int | None = None, reported_at: str)`
  - `TaskRecord` with `ttl_s: int = 900`, `last_activity_at: float | None = None`, `progress_count: int = 0`, `progress: TaskProgress | None = None`, `failed_at: float | None = None`, `fail_reason: str = ""`
  - `report_task_progress(...) -> TaskProgress`, `touch_task_activity(...) -> bool`, `fail_task(...) -> TaskRecord`, `load_worker_skill(override_path: str = "") -> str`
  - `build_inline_prompt(..., worker_skill: str = "", include_skill: bool = True) -> str`
- Produces in `gemdelegate.mcp_stdio`: `TOOLS` containing `report_task_progress` and `report_task_done`.

- [ ] **Step 1: Write the failing tests**

Add to `tests/unit/test_task_queue.py`:
```python
from pathlib import Path
import pytest
from gemdelegate import task_queue as tq
from gemdelegate.errors import GemdelegateError


def test_report_task_progress_slides_ttl_and_updates_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path))
    rec = tq.enqueue_task("Do work", repo_path=None, workspace_roots={}, ttl_s=900, now=1000.0)
    prog = tq.report_task_progress(
        rec.task_id, progress_percent=40, status_summary="Running tests", estimated_remaining_seconds=300, now=1600.0
    )
    assert prog.progress_percent == 40
    updated = tq.get_task(rec.task_id)
    assert updated is not None
    assert updated.progress_count == 1
    assert updated.last_activity_at == 1600.0
    assert updated.expires_at == 2500.0


def test_touch_fail_and_cancel_failed_behavior(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path))
    rec = tq.enqueue_task("Do work", repo_path=None, workspace_roots={}, ttl_s=900, now=1000.0)
    assert tq.touch_task_activity(rec.task_id, now=1500.0) is True
    failed = tq.fail_task(rec.task_id, reason="inactivity timeout", now=2500.0)
    assert failed.status == "failed"
    assert tq.touch_task_activity(rec.task_id, now=2501.0) is False
    with pytest.raises(ValueError, match="failed"):
        tq.cancel_task(rec.task_id, now=2502.0)
    with pytest.raises(ValueError, match="inactivity timeout"):
        tq.report_task_progress(rec.task_id, progress_percent=50, status_summary="late", now=2502.0)
    with pytest.raises(ValueError, match="inactivity timeout"):
        tq.report_task_done(rec.task_id, outcome="completed", summary="late", now=2502.0)


def test_load_worker_skill_and_build_inline_prompt(tmp_path: Path) -> None:
    skill = tq.load_worker_skill()
    assert "No human approvals are needed." in skill
    assert "gmd__report_task_progress" in skill
    assert "GemBridge" in skill
    initial = tq.build_inline_prompt("Fix bug", "abc12345", workspace_hint="repo", worker_skill=skill, include_skill=True)
    assert "No human approvals are needed." in initial and "gmd__report_task_progress" in initial
    cont = tq.build_inline_prompt("Follow up", "abc12345", worker_skill=skill, include_mention=False, include_skill=False)
    assert skill not in cont and "gmd__report_task_progress" in cont
    with pytest.raises(GemdelegateError) as exc_info:
        tq.load_worker_skill(str(tmp_path / "missing.md"))
    assert exc_info.value.code == "CONFIG_ERROR"
```

Add to `tests/unit/test_mcp_stdio.py`:
```python
from pathlib import Path
import pytest
from gemdelegate.mcp_stdio import handle_jsonrpc_message
from gemdelegate.task_queue import enqueue_task


def test_tools_list_and_report_task_progress_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path))
    resp = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert resp is not None
    assert [t["name"] for t in resp["result"]["tools"]] == ["report_task_progress", "report_task_done"]

    rec = enqueue_task("Work", repo_path=None, workspace_roots={}, ttl_s=900, now=1000.0)
    for bad in (
        {"task_id": rec.task_id, "progress_percent": True, "status_summary": "x"},
        {"task_id": rec.task_id, "progress_percent": float("nan"), "status_summary": "x"},
        {"task_id": rec.task_id, "progress_percent": 101, "status_summary": "x"},
        {"task_id": rec.task_id, "progress_percent": -1, "status_summary": "x"},
        {"task_id": rec.task_id, "progress_percent": 50, "status_summary": "x", "estimated_remaining_seconds": -5},
        {"task_id": rec.task_id, "progress_percent": 50, "status_summary": "x", "estimated_remaining_seconds": True},
    ):
        r = handle_jsonrpc_message(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "report_task_progress", "arguments": bad}},
            now_fn=lambda: 1100.0,
        )
        assert r is not None and r["result"]["isError"] is True
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/test_task_queue.py tests/unit/test_mcp_stdio.py -k "report_task_progress or touch_fail or load_worker_skill or tools_list_and_report_task_progress" -v`
Expected: FAIL.

- [ ] **Step 3: Create `SKILL.md` and implement `task_queue.py`, `mcp_stdio.py`, and `setup_mcp.py`**

- Create `src/gemdelegate/skills/gemini-web-worker/SKILL.md` with the 4 autonomous delegation rules (no human approvals, GemBridge remote tools/files/skills, 10-minute `gmd__report_task_progress` heartbeats, `gmd__report_task_done`).
- Implement `TaskProgress`, `report_task_progress`, `touch_task_activity`, `fail_task`, `cancel_task` rejecting `"failed"`, `load_worker_skill`, and updated `build_inline_prompt` in `src/gemdelegate/task_queue.py`.
- Add `report_task_progress` to `TOOLS` and `_dispatch_tool_call` in `src/gemdelegate/mcp_stdio.py` with strict `bool`/NaN/Inf/range validation.
- Update `setup_mcp.py` `next_steps[1]` to list `gmd__report_task_progress & gmd__report_task_done`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/test_task_queue.py tests/unit/test_mcp_stdio.py tests/unit/test_setup_mcp.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/gemdelegate/skills/gemini-web-worker/SKILL.md src/gemdelegate/task_queue.py src/gemdelegate/mcp_stdio.py src/gemdelegate/setup_mcp.py tests/unit/test_task_queue.py tests/unit/test_mcp_stdio.py tests/unit/test_setup_mcp.py
git commit -m "[7] Add worker AI skill, sliding task progress/fail ops, and report_task_progress MCP tool"
```

---

### Task 4: DOM Helpers (`read_composer_text`, `prepare_composer_prompt`, `ensure_ui_mode`)

**Files:**
- Modify: `src/gemdelegate/dom_extract.py:320-384`
- Test: `tests/unit/test_dom_fixtures.py`

**Interfaces:**
- Produces in `gemdelegate.dom_extract`:
  - `read_composer_text(composer: Any) -> str` (tries `inner_text()`; if empty or error, tries `input_value()`, suppressing missing-method errors)
  - `prepare_composer_prompt(page: Any, composer: Any, prompt: str, *, click_and_pace: Callable[[Any], Awaitable[None]], input_prompt: Callable[[Any, Any, str], Awaitable[None]]) -> str` (`"inserted" | "reused" | "replaced"`)
  - `ensure_ui_mode(page: Any, mode: UiMode, *, task_selectors: tuple[str, ...], chat_selectors: tuple[str, ...], first_visible: Any, required: bool = True, verify_timeout_s: float = 2.0, verify_poll_s: float = 0.1, pace_after_click_s: float = 0.0, sleep_fn: Any = None) -> bool`

- [ ] **Step 1: Write the failing tests**

Add to `tests/unit/test_dom_fixtures.py`:
```python
import asyncio
from typing import Any
import pytest
from gemdelegate.dom_extract import ensure_ui_mode, prepare_composer_prompt, read_composer_text
from gemdelegate.errors import GemdelegateError


class _FakeTextareaComposer:
    async def inner_text(self) -> str:
        return ""

    async def input_value(self) -> str:
        return "  textarea draft  "


class _FakeComposer:
    def __init__(self, text: str = "") -> None:
        self.text = text

    async def inner_text(self) -> str:
        return self.text

    async def fill(self, value: str) -> None:
        self.text = value


def test_read_composer_text_textarea_and_minimal_locator() -> None:
    assert asyncio.run(read_composer_text(_FakeTextareaComposer())) == "textarea draft"
    assert asyncio.run(read_composer_text(object())) == ""


def test_prepare_composer_prompt_empty_reused_replaced() -> None:
    inserted: list[str] = []

    async def _click(_loc: Any) -> None:
        return None

    async def _input(_page: Any, comp: Any, txt: str) -> None:
        comp.text = txt
        inserted.append(txt)

    assert asyncio.run(prepare_composer_prompt(object(), _FakeComposer(""), "hello", click_and_pace=_click, input_prompt=_input)) == "inserted"
    assert asyncio.run(prepare_composer_prompt(object(), _FakeComposer("  hello  "), "hello", click_and_pace=_click, input_prompt=_input)) == "reused"
    c3 = _FakeComposer("stale draft")
    assert asyncio.run(prepare_composer_prompt(object(), c3, "new prompt", click_and_pace=_click, input_prompt=_input)) == "replaced"
    assert c3.text == "new prompt"


def test_ensure_ui_mode_chat_absent_toggle_and_missing_chat_fail_closed() -> None:
    async def _none_visible(_page: Any, _sels: tuple[str, ...], timeout_ms: int = 1000) -> Any:
        return None

    assert asyncio.run(
        ensure_ui_mode(object(), "chat", task_selectors=("t",), chat_selectors=("c",), first_visible=_none_visible, required=True)
    ) is True

    async def _only_task_visible(_page: Any, sels: tuple[str, ...], timeout_ms: int = 1000) -> Any:
        return object() if sels == ("t",) else None

    with pytest.raises(GemdelegateError) as exc_info:
        asyncio.run(
            ensure_ui_mode(object(), "chat", task_selectors=("t",), chat_selectors=("c",), first_visible=_only_task_visible, required=True)
        )
    assert exc_info.value.code == "GATE_MISMATCH"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/test_dom_fixtures.py -k "read_composer_text or prepare_composer_prompt or ensure_ui_mode_chat" -v`
Expected: FAIL.

- [ ] **Step 3: Implement helpers in `src/gemdelegate/dom_extract.py`**

Implement `read_composer_text`, `prepare_composer_prompt`, and `ensure_ui_mode` (keeping `ensure_task_mode` delegating to `ensure_ui_mode(..., "task", ...)`).

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/test_dom_fixtures.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/gemdelegate/dom_extract.py tests/unit/test_dom_fixtures.py
git commit -m "[7] Add composer text check and Chat/Task ensure_ui_mode helpers"
```

---

### Task 5: Backend, Inspect Runner, & Doctor Hardening

**Files:**
- Modify: `src/gemdelegate/backend.py`, `src/gemdelegate/inspect_runner.py`, `src/gemdelegate/doctor.py`
- Test: `tests/unit/test_backend.py`, `tests/test_completed_unreported.py`, `tests/test_selectors_and_inspect.py`, `tests/unit/test_doctor.py`

**Interfaces:**
- Produces in `gemdelegate.backend`:
  - `PlaywrightBackend.__init__(..., submit_delay_min_s: float = 0.0, submit_delay_max_s: float = 0.0, uniform_fn: Callable[[float, float], float] = random.uniform)`
  - `GeminiBackend.ask(..., page_load_timeout_s: float = 120.0, ui_mode: UiMode = "task", on_activity_check: Callable[[], bool] | None = None, on_dom_activity: Callable[[], None] | None = None, max_task_duration_s: float = 0.0)`
  - `GeminiBackend.probe_auth(..., page_load_timeout_s: float = 120.0)`

- [ ] **Step 1: Write the failing tests**

Add to `tests/unit/test_backend.py`:
- Test `page.goto` receives `timeout=120000` by default (and custom `page_load_timeout_s * 1000`).
- Test `_acquire_page` calls `page.bring_to_front()`.
- Test `ask()` skips `page.goto()` when `page.url.rstrip("/") == target_url.rstrip("/")`.
- Test `_pre_submit_delay()` sleeps the value returned by `uniform_fn(submit_delay_min_s, submit_delay_max_s)` before clicking Send (and skips sleep when defaults are `0.0, 0.0`).
- Test sliding watchdog: `on_activity_check()` returning `True` resets `deadline` when `not nudged`; new DOM text resets `deadline` and calls `on_dom_activity()` when `not nudged`; once `nudged = True`, DOM deltas / progress do NOT expand `deadline` beyond `nudge_wait_s`; on timeout, visible `stop_button` is clicked before raising `RESPONSE_TIMEOUT`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/test_backend.py -k "page_load_timeout or bring_to_front or skip_goto or pre_submit_delay or sliding_watchdog or nudge_window" -v`
Expected: FAIL.

- [ ] **Step 3: Implement updates in `backend.py`, `inspect_runner.py`, `doctor.py`, and `tests/test_completed_unreported.py`**

- In `backend.py`: add `submit_delay_min_s=0.0`, `submit_delay_max_s=0.0`, `uniform_fn=random.uniform`, `_pre_submit_delay()`; add `page_load_timeout_s=120.0`, `ui_mode="task"`, `on_activity_check`, `on_dom_activity`, `max_task_duration_s=0.0`; call `page.bring_to_front()` in `_acquire_page()`; skip `page.goto` when normalized `page.url == target_url`; use `ensure_ui_mode(...)` and `prepare_composer_prompt(...)`; guard sliding deadline resets with `if not nudged:`; click visible `stop_button` on timeout before raising `RESPONSE_TIMEOUT`.
- In `inspect_runner.py:123`: use `timeout=int(cfg.limits.page_load_timeout_s * 1000)`.
- In `doctor.py:294`: pass `page_load_timeout_s=float(cfg.limits.page_load_timeout_s)` to `be.probe_auth(...)`.
- In `tests/test_completed_unreported.py:245,385`: update monkeypatch from `"gemdelegate.backend.ensure_task_mode"` to `"gemdelegate.backend.ensure_ui_mode"`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/test_backend.py tests/test_completed_unreported.py tests/test_selectors_and_inspect.py tests/unit/test_doctor.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/gemdelegate/backend.py src/gemdelegate/inspect_runner.py src/gemdelegate/doctor.py tests/unit/test_backend.py tests/test_completed_unreported.py tests/test_selectors_and_inspect.py tests/unit/test_doctor.py
git commit -m "[7] Harden backend startup timeout, tab/composer reuse, pre-submit delay, and sliding watchdog"
```

---

### Task 6: Runner, Session, & Streaming Output Wiring

**Files:**
- Modify: `src/gemdelegate/output.py`, `src/gemdelegate/session.py`, `src/gemdelegate/runner.py`
- Test: `tests/unit/test_output.py`, `tests/unit/test_runner.py`, `tests/test_continue_session.py`

**Interfaces:**
- Produces in `gemdelegate.output`: `emit_stream_progress(*, task_id: str, progress_percent: float, status_summary: str, estimated_remaining_seconds: int | None, fmt: str, stdout: TextIO | None = None) -> None`
- Produces in `gemdelegate.session`: `ChatSession.ui_mode: str = "task"` (with legacy JSON default `"task" if task_mode else "chat"`)
- Produces in `gemdelegate.runner`: `execute_ask(..., ui_mode: UiMode | None = None, on_progress: Callable[[str, float, str, int | None], None] | None = None)`

- [ ] **Step 1: Write the failing tests**

Add to `tests/unit/test_output.py`:
```python
import io, json
from gemdelegate.output import emit_stream_progress


def test_emit_stream_progress_jsonl() -> None:
    buf = io.StringIO()
    emit_stream_progress(
        task_id="t123", progress_percent=60, status_summary="Running pytest", estimated_remaining_seconds=120, fmt="jsonl", stdout=buf
    )
    payload = json.loads(buf.getvalue().strip())
    assert payload["type"] == "progress" and payload["task_id"] == "t123" and payload["progress_percent"] == 60
```

Add to `tests/unit/test_runner.py` & `tests/test_continue_session.py`:
- Test `execute_ask` embeds worker skill + `"No human approvals are needed."` on initial turn and omits skill on `--continue`.
- Test `execute_ask` forwards `ui_mode="chat"` to backend, saves `ui_mode="chat"` in `ChatSession`, and `--continue` without `--mode` reuses `saved.ui_mode`.
- Test legacy `session.json` without `"ui_mode"` loads cleanly (`"task"` if `task_mode=True` else `"chat"`).
- Test `RESPONSE_TIMEOUT` marks active task `status == "failed"` (`fail_reason == "inactivity timeout"`), and suppresses `"already reported"` `ValueError` on timeout/report race.
- Test `on_dom_activity` throttles `touch_task_activity()` writes to at most once every 30s.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/test_output.py tests/unit/test_runner.py tests/test_continue_session.py -k "emit_stream_progress or worker_skill or ui_mode or timeout_marks_failed" -v`
Expected: FAIL.

- [ ] **Step 3: Implement `output.py`, `session.py`, and `runner.py` updates**

- Add `emit_stream_progress()` in `src/gemdelegate/output.py`.
- Add `ui_mode: str = "task"` to `ChatSession`, `load_session()` (with legacy fallback), and `save_session()` in `src/gemdelegate/session.py`.
- In `src/gemdelegate/runner.py`: load worker skill via `load_worker_skill(cfg.mcp.worker_skill_path)`; pass `include_skill=not is_continuation` to `build_inline_prompt()`; pass `submit_delay_min_s=cfg.limits.submit_delay_min_s`, `submit_delay_max_s=cfg.limits.submit_delay_max_s` into `PlaywrightBackend(...)`; wire `ui_mode` (defaulting to `saved.ui_mode` on `--continue` when omitted, else `cfg.limits.default_mode`), `page_load_timeout_s`, `max_task_duration_s`, `on_activity_check`, throttled `on_dom_activity` (30s), `on_progress`, and `fail_task(task.task_id, reason="inactivity timeout")` inside `except GemdelegateError` when `exc.code == "RESPONSE_TIMEOUT"` (suppressing `ValueError`, `OSError`).

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/test_output.py tests/unit/test_runner.py tests/test_continue_session.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/gemdelegate/output.py src/gemdelegate/session.py src/gemdelegate/runner.py tests/unit/test_output.py tests/unit/test_runner.py tests/test_continue_session.py
git commit -m "[7] Wire worker skill, Chat/Task mode, progress streaming, and timeout failure in runner"
```

---

### Task 7: CLI Surface (`--mode`, `gmd task status` Progress/Fail Columns, Help Catalog)

**Files:**
- Modify: `src/gemdelegate/cli.py`, `src/gemdelegate/cli_task.py`, `src/gemdelegate/cli_catalog.py`
- Test: `tests/unit/test_cli.py`, `tests/test_task_cli.py`

**Interfaces:**
- Produces in `gemdelegate.cli`: `ask_cmd(..., mode: UiModeArg | None = None)` wired to `emit_stream_progress`.
- Produces in `gemdelegate.cli_task`: `_task_row` includes `progress_percent`, `status_summary`, `estimated_remaining_seconds`, `fail_reason`.

- [ ] **Step 1: Write the failing tests**

Add to `tests/unit/test_cli.py`:
- Verify `gmd ask --mode chat "Hello"` passes `ui_mode="chat"` to `execute_ask()`.
- Verify `gmd ask --help` stays within leaf help budgets (≤55 lines / ≤4,500 chars).

Add to `tests/test_task_cli.py`:
- Verify `gmd task status <id>` displays `progress_percent`, `status_summary`, `estimated_remaining_seconds`, and `fail_reason` for in-progress and failed tasks.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/test_cli.py tests/test_task_cli.py -k "mode_chat or progress" -v`
Expected: FAIL.

- [ ] **Step 3: Update `cli.py`, `cli_task.py`, and `cli_catalog.py`**

- In `src/gemdelegate/cli.py`: add `UiModeArg(StrEnum)` (`task`, `chat`) and concise single-line `--mode` option, wire `_on_progress` → `emit_stream_progress()`.
- In `src/gemdelegate/cli_task.py`: update `_task_row()` with `progress_percent`, `status_summary`, `estimated_remaining_seconds`, and `fail_reason`.
- In `src/gemdelegate/cli_catalog.py`: add `--mode task|chat` to `ask` metadata and update `mcp-stdio` description to mention `report_task_progress` and `report_task_done`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/test_cli.py tests/test_task_cli.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/gemdelegate/cli.py src/gemdelegate/cli_task.py src/gemdelegate/cli_catalog.py tests/unit/test_cli.py tests/test_task_cli.py
git commit -m "[7] Add --mode flag and surface progress/fail status in task CLI"
```

---

### Task 8: Documentation, Changelog, & Full Verification

**Files:**
- Modify: `AGENTS.md`, `README.md`, `docs/mcp-hub-setup.md`, `CHANGELOG.md`

- [ ] **Step 1: Update documentation and append `CHANGELOG.md`**

- Update `AGENTS.md`: replace `get_pending_task` with `report_task_progress` in Architecture item 7, note browser-UI-only delivery and Chat/Task mode.
- Update `README.md` (lines 3, 33–34, 53–54): remove `--pull-task`, `get_pending_task`, `task_delivery`, `max_prompt_bytes`; update defaults (`timeout_s = 900`, `task_ttl_s = 900`, `page_load_timeout_s = 120`) and document `--mode task|chat` & `report_task_progress`.
- Update `docs/mcp-hub-setup.md`: remove pull-mode / `--pull-task` / `get_pending_task` instructions; document `gmd__report_task_progress` + `gmd__report_task_done`, 15-minute sliding timeout, and bundled worker skill.
- Append one line to `CHANGELOG.md` (append-only, zero `-` lines, ≤150 chars):
  `- Harden Gemini Web UI startup (2m load, tab/composer reuse, 1-2s delay), drop pull mode, add Chat mode, 15m progress watchdog, and worker skill [7]`

- [ ] **Step 2: Run full quality gate (`make check`)**

Run: `make check`
Expected: `ruff`, `mypy`, `pytest` (≥75% coverage), and `scripts/verify-cli` all PASS with exit code `0`.

- [ ] **Step 3: Commit**

```bash
git add AGENTS.md README.md docs/mcp-hub-setup.md CHANGELOG.md
git commit -m "[7] Update docs and changelog for Gemini Web UI hardening and progress reporting"
```
