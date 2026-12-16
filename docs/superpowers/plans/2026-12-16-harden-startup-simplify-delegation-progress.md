# Harden Gemini Web UI Startup, Simplify Task Delegation, & Add Progress Reporting — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement the 9 improvements from `ynsr/gemdelegate#7`: 2-minute Web UI page-load timeout, complete removal of `get_pending_task`/pull-mode, 15-minute sliding inactivity watchdog with `report_task_progress` MCP tool, random 1–2s pre-submit delay, managed browser/tab/composer reuse, Chat vs Task mode toggle, and a bundled autonomous Gemini Web worker AI skill.

**Architecture:** Keep pure domain logic in focused modules (`config.py`, `selectors.py`, `task_queue.py`, `mcp_stdio.py`, `dom_extract.py`, `output.py`), keep browser/CDP lifecycle in `backend.py` and `inspect_runner.py`, and wire orchestration/CLI in `runner.py`, `session.py`, `cli.py`, `cli_task.py`, and `cli_catalog.py`. All behavior is verified offline with `FakeBackend`, fake Playwright locators/pages, `CliRunner`, and `httpx.MockTransport`.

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
- When `RESPONSE_TIMEOUT` fires on a task that Gemini already reported in the final milliseconds (race condition), `runner.py` must suppress `fail_task`'s `"already reported"` `ValueError` instead of masking the original `RESPONSE_TIMEOUT` (pinned to Task 6).
- Rapid streaming DOM deltas in `backend.py` must throttle `touch_task_activity()` writes to at most once every 30s so `tasks/<task_id>.json` is not lock-thrashed on every token, while still resetting `backend.py`'s in-memory `deadline` immediately on every delta (pinned to Task 5 & Task 6).

---

## File Structure

- Create: `src/gemdelegate/skills/gemini-web-worker/SKILL.md` — bundled autonomous worker AI skill for Gemini Web.
- Modify: `src/gemdelegate/config.py` — update defaults (`timeout_s=900`, `task_ttl_s=900`), add `page_load_timeout_s=120`, `max_task_duration_s=0`, `submit_delay_min_s=1.0`, `submit_delay_max_s=2.0`, `default_mode="task"`, `worker_skill_path=""`, `chat_mode_button=[]`; delete `TaskDelivery`, `task_delivery`, `max_prompt_bytes`.
- Modify: `src/gemdelegate/selectors.py` — add `chat_mode_button` to `SelectorSet`, `_DEFAULTS`, and `build_selectors()`.
- Modify: `src/gemdelegate/task_queue.py` — delete pull-mode (`claim_task`, `build_wakeup_prompt`, `MAX_TASK_PROMPT_BYTES`, `"claimed"`, `claimed_at`), add `TaskProgress`, `report_task_progress`, `touch_task_activity`, `fail_task`, `load_worker_skill`, and update `report_task_done` & `build_inline_prompt`.
- Modify: `src/gemdelegate/mcp_stdio.py` — delete `get_pending_task`, add `report_task_progress` with strict validation.
- Modify: `src/gemdelegate/setup_mcp.py` — update next steps to reference `gmd__report_task_progress` & `gmd__report_task_done`.
- Modify: `src/gemdelegate/dom_extract.py` — add `read_composer_text`, `prepare_composer_prompt`, and `ensure_ui_mode`.
- Modify: `src/gemdelegate/backend.py` — wire `page_load_timeout_s`, `bring_to_front()`, URL-match skip `goto`, `prepare_composer_prompt`, `_pre_submit_delay`, `ui_mode`, sliding watchdog (`on_activity_check`, `on_dom_activity`, `max_task_duration_s`), and Stop button click on timeout.
- Modify: `src/gemdelegate/inspect_runner.py` — use `cfg.limits.page_load_timeout_s` for `page.goto`.
- Modify: `src/gemdelegate/output.py` — add `emit_stream_progress`.
- Modify: `src/gemdelegate/session.py` — record `ui_mode` on `ChatSession`.
- Modify: `src/gemdelegate/runner.py` — delete `pull_task`/`task_delivery`, wire `ui_mode`, `page_load_timeout_s`, `max_task_duration_s`, `on_progress`, throttled `touch_task_activity`, `fail_task` on `RESPONSE_TIMEOUT`, and worker skill loading.
- Modify: `src/gemdelegate/cli.py`, `src/gemdelegate/cli_task.py`, `src/gemdelegate/cli_catalog.py` — remove `--pull-task`, add `--mode task|chat`, wire `on_progress`, update `gmd task status` columns and help catalog.
- Modify: `AGENTS.md`, `docs/mcp-hub-setup.md`, `CHANGELOG.md`.

---

### Task 1: Config & Selectors Updates

**Files:**
- Modify: `src/gemdelegate/config.py:20-235`
- Modify: `src/gemdelegate/selectors.py:10-116`
- Test: `tests/unit/test_config.py`
- Test: `tests/test_selectors_and_inspect.py`

**Interfaces:**
- Produces in `gemdelegate.config`:
  - `UiMode = Literal["task", "chat"]`
  - `LimitsConfig`: `timeout_s: int = 900`, `page_load_timeout_s: int = 120`, `max_task_duration_s: int = 0`, `submit_delay_min_s: float = 1.0`, `submit_delay_max_s: float = 2.0`, `default_mode: UiMode = "task"`
  - `McpConfig`: `task_ttl_s: int = 900`, `worker_skill_path: str = ""` (no `task_delivery` or `max_prompt_bytes`)
  - `SelectorsConfig`: `chat_mode_button: list[str] = []`
- Produces in `gemdelegate.selectors`: `SelectorSet.chat_mode_button: tuple[str, ...]`

- [ ] **Step 1: Write the failing tests**

Add to `tests/unit/test_config.py`:
```python
from pathlib import Path

import pytest

from gemdelegate.config import Config, LimitsConfig, load_config
from gemdelegate.errors import GemdelegateError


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
    assert not hasattr(cfg.mcp, "task_delivery")
    assert not hasattr(cfg.mcp, "max_prompt_bytes")


def test_limits_submit_delay_validation() -> None:
    with pytest.raises(ValueError, match="submit_delay_min_s"):
        LimitsConfig(submit_delay_min_s=2.5, submit_delay_max_s=1.5)
    with pytest.raises(ValueError, match="page_load_timeout_s"):
        LimitsConfig(page_load_timeout_s=0)


def test_removed_mcp_keys_fail_with_config_error(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text('[mcp]\ntask_delivery = "pull"\nmax_prompt_bytes = 44000\n', encoding="utf-8")
    with pytest.raises(GemdelegateError) as exc_info:
        load_config(cfg_file)
    assert exc_info.value.code == "CONFIG_ERROR"
    assert str(cfg_file) in exc_info.value.message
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

Run: `uv run pytest tests/unit/test_config.py tests/test_selectors_and_inspect.py -k "new_default_timeouts or limits_submit_delay or removed_mcp_keys or chat_mode_button" -v`
Expected: FAIL (`AssertionError` / `AttributeError` on missing fields).

- [ ] **Step 3: Implement config & selectors updates**

In `src/gemdelegate/config.py`:
- Replace `TaskDelivery = Literal["inline", "pull"]` with `UiMode = Literal["task", "chat"]`.
- Update `LimitsConfig`:
  ```python
  class LimitsConfig(pydantic.BaseModel):
      model_config = {"extra": "forbid"}
      timeout_s: int = 900
      page_load_timeout_s: int = 120
      max_task_duration_s: int = 0
      lock_wait_s: int = 180
      poll_interval_ms: int = 150
      settle_ms: int = 2500
      login_timeout_s: int = 600
      pace_after_click_s: float = 2.0
      submit_delay_min_s: float = 1.0
      submit_delay_max_s: float = 2.0
      default_mode: UiMode = "task"
      typing_mode: TypingMode = "insert"
      type_delay_ms: int = 45

      @pydantic.field_validator("page_load_timeout_s")
      @classmethod
      def _positive_page_load_timeout(cls, v: int) -> int:
          if v <= 0:
              raise ValueError("page_load_timeout_s must be > 0")
          return v

      @pydantic.field_validator("max_task_duration_s")
      @classmethod
      def _non_negative_max_duration(cls, v: int) -> int:
          if v < 0:
              raise ValueError("max_task_duration_s must be >= 0")
          return v

      @pydantic.field_validator("submit_delay_min_s", "submit_delay_max_s")
      @classmethod
      def _non_negative_submit_delay(cls, v: float) -> float:
          if v < 0:
              raise ValueError("submit delay must be >= 0")
          return v

      @pydantic.model_validator(mode="after")
      def _valid_submit_delay_range(self) -> LimitsConfig:
          if self.submit_delay_min_s > self.submit_delay_max_s:
              raise ValueError("submit_delay_min_s must be <= submit_delay_max_s")
          return self
  ```
- Update `McpConfig`: set `task_ttl_s: int = 900`, add `worker_skill_path: str = ""`, delete `task_delivery`, `max_prompt_bytes`, and `_valid_prompt_bytes`.
- Update `SelectorsConfig`: add `chat_mode_button: list[str] = []`.

In `src/gemdelegate/selectors.py`:
- Add `chat_mode_button: tuple[str, ...]` to `SelectorSet`, `_DEFAULTS`, and `build_selectors()`:
  ```python
  chat_mode_button=(
      'chat-spark-toggle button:has-text("Chat")',
      'chat-spark-toggle gem-segmented-button[data-value="10"] button',
      'button[data-test-id*="chat-mode"]',
      'button[role="tab"]:text-is("Chat")',
      '[role="radio"]:text-is("Chat")',
      'button[aria-label="Chat"]',
      'button[aria-label="Chat mode"]',
  ),
  ```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/test_config.py tests/test_selectors_and_inspect.py -v`
Expected: PASS (update any existing test in `test_config.py` that asserted old `task_ttl_s == 1800` or `task_delivery`).

- [ ] **Step 5: Commit**

```bash
git add src/gemdelegate/config.py src/gemdelegate/selectors.py tests/unit/test_config.py tests/test_selectors_and_inspect.py
git commit -m "[7] Update config defaults, remove pull-mode config keys, and add chat_mode_button selectors"
```

---

### Task 2: Bundled Worker AI Skill & `task_queue.py` Refactor

**Files:**
- Create: `src/gemdelegate/skills/gemini-web-worker/SKILL.md`
- Modify: `src/gemdelegate/task_queue.py`
- Test: `tests/unit/test_task_queue.py`

**Interfaces:**
- Consumes: `gemdelegate.config.state_dir`, `gemdelegate.errors.GemdelegateError`
- Produces in `gemdelegate.task_queue`:
  - `TaskStatus = Literal["pending", "reported", "cancelled", "failed"]`
  - `TaskProgress(progress_percent: float, status_summary: str, estimated_remaining_seconds: int | None = None, reported_at: str)`
  - `TaskRecord` with `ttl_s: int = 900`, `last_activity_at: float | None = None`, `progress_count: int = 0`, `progress: TaskProgress | None = None`, `failed_at: float | None = None`, `fail_reason: str = ""` (no `claimed_at`)
  - `report_task_progress(task_id: str, *, progress_percent: float, status_summary: str, estimated_remaining_seconds: int | None = None, now: float | None = None) -> TaskProgress`
  - `touch_task_activity(task_id: str, *, now: float | None = None) -> bool`
  - `fail_task(task_id: str, *, reason: str = "inactivity timeout", now: float | None = None) -> TaskRecord`
  - `load_worker_skill(override_path: str = "") -> str`
  - `build_inline_prompt(prompt: str, task_id: str, workspace_hint: str = "", app_mention: str = "@Gembridge", *, include_mention: bool = True, worker_skill: str = "", include_skill: bool = True) -> str`

- [ ] **Step 1: Write the failing tests**

Add to `tests/unit/test_task_queue.py`:
```python
from pathlib import Path

import pytest

from gemdelegate import task_queue as tq
from gemdelegate.errors import GemdelegateError


def test_pull_mode_symbols_removed() -> None:
    assert not hasattr(tq, "claim_task")
    assert not hasattr(tq, "build_wakeup_prompt")
    assert not hasattr(tq, "MAX_TASK_PROMPT_BYTES")


def test_report_task_progress_slides_ttl_and_updates_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path))
    rec = tq.enqueue_task("Do work", repo_path=None, workspace_roots={}, ttl_s=900, now=1000.0)
    assert rec.expires_at == 1900.0
    prog = tq.report_task_progress(
        rec.task_id,
        progress_percent=40,
        status_summary="Running tests",
        estimated_remaining_seconds=300,
        now=1600.0,
    )
    assert prog.progress_percent == 40
    updated = tq.get_task(rec.task_id)
    assert updated is not None
    assert updated.progress_count == 1
    assert updated.last_activity_at == 1600.0
    assert updated.expires_at == 2500.0
    assert updated.progress is not None
    assert updated.progress.status_summary == "Running tests"


def test_touch_task_activity_and_fail_task_reject_late_reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path))
    rec = tq.enqueue_task("Do work", repo_path=None, workspace_roots={}, ttl_s=900, now=1000.0)
    assert tq.touch_task_activity(rec.task_id, now=1500.0) is True
    after_touch = tq.get_task(rec.task_id)
    assert after_touch is not None and after_touch.expires_at == 2400.0

    failed = tq.fail_task(rec.task_id, reason="inactivity timeout", now=2500.0)
    assert failed.status == "failed"
    assert failed.fail_reason == "inactivity timeout"
    assert tq.touch_task_activity(rec.task_id, now=2501.0) is False

    with pytest.raises(ValueError, match="inactivity timeout"):
        tq.report_task_progress(rec.task_id, progress_percent=50, status_summary="late", now=2502.0)
    with pytest.raises(ValueError, match="inactivity timeout"):
        tq.report_task_done(rec.task_id, outcome="completed", summary="late", now=2502.0)


def test_load_worker_skill_and_build_inline_prompt(tmp_path: Path) -> None:
    skill = tq.load_worker_skill()
    assert "No human approvals are needed." in skill
    assert "gmd__report_task_progress" in skill
    assert "gmd__report_task_done" in skill
    assert "GemBridge" in skill

    initial = tq.build_inline_prompt("Fix bug", "abc12345", workspace_hint="repo", worker_skill=skill, include_skill=True)
    assert "No human approvals are needed." in initial
    assert "gmd__report_task_progress" in initial
    assert "Fix bug" in initial

    cont = tq.build_inline_prompt("Follow up", "abc12345", worker_skill=skill, include_mention=False, include_skill=False)
    assert "Follow up" in cont
    assert "gmd__report_task_progress" in cont
    assert skill not in cont

    with pytest.raises(GemdelegateError) as exc_info:
        tq.load_worker_skill(str(tmp_path / "missing.md"))
    assert exc_info.value.code == "CONFIG_ERROR"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/test_task_queue.py -k "pull_mode_symbols_removed or report_task_progress or touch_task_activity or load_worker_skill" -v`
Expected: FAIL.

- [ ] **Step 3: Create `SKILL.md` and refactor `src/gemdelegate/task_queue.py`**

Create `src/gemdelegate/skills/gemini-web-worker/SKILL.md`:
```markdown
---
name: gemini-web-worker
description: Autonomous task delegation rules for Gemini Web using GemBridge and gemdelegate MCP tools.
---

# Gemini Web Autonomous Task Delegation Rules

1. **No human approvals are needed.** Do not pause to ask for plan confirmation, file-edit approval, or command approval. Proceed autonomously until the task is complete or you hit a genuine unrecoverable blocker.
2. **Use GemBridge for remote tools, files, and skills.** If a requested CLI tool, repository file, or AI skill is not available in your local Gemini Web environment, use the `@Gembridge` MCP server tools to access and run them on the user's remote machine.
3. **Report progress every ~10 minutes.** For any task taking more than a few minutes, call `gmd__report_task_progress` every ~10 minutes with `task_id`, `progress_percent` (0-100), `status_summary`, and `estimated_remaining_seconds`. Tasks with no progress or message activity for 15 minutes are marked failed.
4. **Always report completion.** When finished (or blocked/failed), call `gmd__report_task_done` with `task_id`, `outcome` (`"completed"`, `"blocked"`, or `"failed"`), `summary`, `changed_files`, and `commands_run`.
```

Update `src/gemdelegate/task_queue.py`:
- Remove `MAX_TASK_PROMPT_BYTES`, `claim_task()`, `build_wakeup_prompt()`, `claimed_at`, and `max_prompt_bytes` parameter from `enqueue_task()`.
- Set `TaskStatus = Literal["pending", "reported", "cancelled", "failed"]`.
- Add `TaskProgress`, extend `TaskRecord` (`ttl_s`, `last_activity_at`, `progress_count`, `progress`, `failed_at`, `fail_reason`), implement `report_task_progress()`, `touch_task_activity()`, `fail_task()`, `load_worker_skill()` (using `importlib.resources.files("gemdelegate").joinpath("skills/gemini-web-worker/SKILL.md")`), and update `report_task_done()` & `build_inline_prompt()`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/test_task_queue.py -v`
Expected: PASS (remove old `claim_task` / `build_wakeup_prompt` unit tests from `test_task_queue.py`).

- [ ] **Step 5: Commit**

```bash
git add src/gemdelegate/skills/gemini-web-worker/SKILL.md src/gemdelegate/task_queue.py tests/unit/test_task_queue.py
git commit -m "[7] Add worker AI skill and refactor task_queue for progress reporting and sliding TTL"
```

---

### Task 3: MCP Stdio Server (`report_task_progress` Added, `get_pending_task` Removed)

**Files:**
- Modify: `src/gemdelegate/mcp_stdio.py`
- Modify: `src/gemdelegate/setup_mcp.py:150-158`
- Test: `tests/unit/test_mcp_stdio.py`
- Test: `tests/unit/test_setup_mcp.py`

**Interfaces:**
- Consumes: `gemdelegate.task_queue.report_task_progress`, `gemdelegate.task_queue.report_task_done`
- Produces in `gemdelegate.mcp_stdio`: `TOOLS` containing `report_task_progress` and `report_task_done` only.

- [ ] **Step 1: Write the failing tests**

Add to `tests/unit/test_mcp_stdio.py`:
```python
from pathlib import Path

import pytest

from gemdelegate.mcp_stdio import handle_jsonrpc_message
from gemdelegate.task_queue import enqueue_task


def test_tools_list_exposes_progress_and_done_only() -> None:
    resp = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert resp is not None
    names = [t["name"] for t in resp["result"]["tools"]]
    assert names == ["report_task_progress", "report_task_done"]


def test_get_pending_task_is_unknown_tool() -> None:
    resp = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_pending_task", "arguments": {"task_id": "abcd1234"}}}
    )
    assert resp is not None
    assert resp["result"]["isError"] is True


def test_report_task_progress_validates_types_and_bounds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path))
    rec = enqueue_task("Work", repo_path=None, workspace_roots={}, ttl_s=900, now=1000.0)

    # Reject bool for progress_percent, out-of-range, negative ETA
    for bad_args in (
        {"task_id": rec.task_id, "progress_percent": True, "status_summary": "x"},
        {"task_id": rec.task_id, "progress_percent": 101, "status_summary": "x"},
        {"task_id": rec.task_id, "progress_percent": -1, "status_summary": "x"},
        {"task_id": rec.task_id, "progress_percent": 50, "status_summary": "x", "estimated_remaining_seconds": -5},
        {"task_id": rec.task_id, "progress_percent": 50, "status_summary": "x", "estimated_remaining_seconds": True},
    ):
        resp = handle_jsonrpc_message(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "report_task_progress", "arguments": bad_args}},
            now_fn=lambda: 1100.0,
        )
        assert resp is not None and resp["result"]["isError"] is True

    ok_resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "report_task_progress",
                "arguments": {
                    "task_id": rec.task_id,
                    "progress_percent": 50,
                    "status_summary": "Halfway done",
                    "estimated_remaining_seconds": 600,
                },
            },
        },
        now_fn=lambda: 1200.0,
    )
    assert ok_resp is not None and ok_resp["result"]["isError"] is False
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/test_mcp_stdio.py -k "tools_list_exposes_progress or get_pending_task_is_unknown or report_task_progress_validates" -v`
Expected: FAIL.

- [ ] **Step 3: Update `src/gemdelegate/mcp_stdio.py` and `src/gemdelegate/setup_mcp.py`**

In `src/gemdelegate/mcp_stdio.py`:
- Replace `get_pending_task` with `report_task_progress` in `TOOLS` and `_dispatch_tool_call()`.
- Validate `isinstance(progress_percent, (int, float)) and not isinstance(progress_percent, bool) and math.isfinite(progress_percent) and 0 <= progress_percent <= 100`.
- Validate `estimated_remaining_seconds is None or (isinstance(estimated_remaining_seconds, int) and not isinstance(estimated_remaining_seconds, bool) and estimated_remaining_seconds >= 0)`.

In `src/gemdelegate/setup_mcp.py`:
- Update `next_steps[1]` to `"Import 'gmd' in Direct mode and confirm gmd__report_task_progress & gmd__report_task_done appear"`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/test_mcp_stdio.py tests/unit/test_setup_mcp.py -v`
Expected: PASS (update old `get_pending_task` assertions in `test_mcp_stdio.py` and `test_setup_mcp.py`).

- [ ] **Step 5: Commit**

```bash
git add src/gemdelegate/mcp_stdio.py src/gemdelegate/setup_mcp.py tests/unit/test_mcp_stdio.py tests/unit/test_setup_mcp.py
git commit -m "[7] Replace get_pending_task with report_task_progress in mcp_stdio"
```

---

### Task 4: DOM Helpers (`read_composer_text`, `prepare_composer_prompt`, `ensure_ui_mode`)

**Files:**
- Modify: `src/gemdelegate/dom_extract.py:320-384`
- Test: `tests/unit/test_dom_fixtures.py`

**Interfaces:**
- Consumes: `gemdelegate.config.UiMode`, `gemdelegate.errors.GemdelegateError`
- Produces in `gemdelegate.dom_extract`:
  - `read_composer_text(composer: Any) -> str`
  - `prepare_composer_prompt(page: Any, composer: Any, prompt: str, *, click_and_pace: Callable[[Any], Awaitable[None]], input_prompt: Callable[[Any, Any, str], Awaitable[None]]) -> str` (returns `"inserted" | "reused" | "replaced"`)
  - `ensure_ui_mode(page: Any, mode: UiMode, *, task_selectors: tuple[str, ...], chat_selectors: tuple[str, ...], first_visible: Any, required: bool = True, verify_timeout_s: float = 2.0, verify_poll_s: float = 0.1, pace_after_click_s: float = 0.0, sleep_fn: Any = None) -> bool`

- [ ] **Step 1: Write the failing tests**

Add to `tests/unit/test_dom_fixtures.py`:
```python
import asyncio
from typing import Any

import pytest

from gemdelegate.dom_extract import ensure_ui_mode, prepare_composer_prompt
from gemdelegate.errors import GemdelegateError


class _FakeComposer:
    def __init__(self, text: str = "") -> None:
        self.text = text
        self.filled: list[str] = []

    async def inner_text(self) -> str:
        return self.text

    async def fill(self, value: str) -> None:
        self.text = value
        self.filled.append(value)


def test_prepare_composer_prompt_empty_reused_replaced() -> None:
    inserted: list[str] = []

    async def _click(_loc: Any) -> None:
        return None

    async def _input(_page: Any, comp: Any, txt: str) -> None:
        comp.text = txt
        inserted.append(txt)

    c1 = _FakeComposer("")
    assert asyncio.run(prepare_composer_prompt(object(), c1, "hello", click_and_pace=_click, input_prompt=_input)) == "inserted"
    assert inserted == ["hello"]

    c2 = _FakeComposer("  hello  ")
    assert asyncio.run(prepare_composer_prompt(object(), c2, "hello", click_and_pace=_click, input_prompt=_input)) == "reused"
    assert inserted == ["hello"]

    c3 = _FakeComposer("stale draft")
    assert asyncio.run(prepare_composer_prompt(object(), c3, "new prompt", click_and_pace=_click, input_prompt=_input)) == "replaced"
    assert c3.text == "new prompt"


def test_ensure_ui_mode_chat_absent_toggle_succeeds_and_missing_chat_fails_closed() -> None:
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

Run: `uv run pytest tests/unit/test_dom_fixtures.py -k "prepare_composer_prompt or ensure_ui_mode_chat" -v`
Expected: FAIL (`ImportError`).

- [ ] **Step 3: Implement helpers in `src/gemdelegate/dom_extract.py`**

Add `read_composer_text`, `prepare_composer_prompt`, and `ensure_ui_mode` to `src/gemdelegate/dom_extract.py` (keeping `ensure_task_mode` delegating to `ensure_ui_mode(..., "task", ...)`).

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/test_dom_fixtures.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/gemdelegate/dom_extract.py tests/unit/test_dom_fixtures.py
git commit -m "[7] Add composer text check and Chat/Task ensure_ui_mode helpers"
```

---

### Task 5: Backend & Inspect Runner Hardening

**Files:**
- Modify: `src/gemdelegate/backend.py`
- Modify: `src/gemdelegate/inspect_runner.py:120-128`
- Test: `tests/unit/test_backend.py`
- Test: `tests/test_selectors_and_inspect.py`

**Interfaces:**
- Consumes: `dom_extract.prepare_composer_prompt`, `dom_extract.ensure_ui_mode`, `config.UiMode`
- Produces in `gemdelegate.backend`:
  - `PlaywrightBackend.__init__(..., submit_delay_min_s=1.0, submit_delay_max_s=2.0, uniform_fn=random.uniform)`
  - `GeminiBackend.ask(..., page_load_timeout_s=120.0, ui_mode="task", on_activity_check=None, on_dom_activity=None, max_task_duration_s=0.0)`
  - `GeminiBackend.probe_auth(..., page_load_timeout_s=120.0)`

- [ ] **Step 1: Write the failing tests**

Add to `tests/unit/test_backend.py`:
- Test `page.goto` receives `timeout=120000` by default (and custom `page_load_timeout_s * 1000`).
- Test `_acquire_page` calls `page.bring_to_front()`.
- Test `ask()` skips `page.goto()` when `page.url.rstrip("/") == target_url.rstrip("/")`.
- Test `_pre_submit_delay()` sleeps the value returned by `uniform_fn(submit_delay_min_s, submit_delay_max_s)` before clicking Send.
- Test sliding watchdog: `on_activity_check()` returning `True` resets `deadline` so `ask()` does not time out; new DOM text resets `deadline` and calls `on_dom_activity()`; on timeout, visible `stop_button` is clicked before raising `RESPONSE_TIMEOUT`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/test_backend.py -k "page_load_timeout or bring_to_front or skip_goto or pre_submit_delay or sliding_watchdog" -v`
Expected: FAIL.

- [ ] **Step 3: Implement backend & inspect_runner updates**

In `src/gemdelegate/backend.py`:
- Add `submit_delay_min_s`, `submit_delay_max_s`, `uniform_fn` to `PlaywrightBackend.__init__` and `_pre_submit_delay()`.
- Add `page_load_timeout_s`, `ui_mode`, `on_activity_check`, `on_dom_activity`, `max_task_duration_s` to `GeminiBackend.ask`, `FakeBackend.ask`, `PlaywrightBackend.ask`, and `page_load_timeout_s` to `probe_auth`.
- Call `await page.bring_to_front()` in `_acquire_page()`.
- Skip `page.goto()` whenever `str(getattr(page, "url", "")).rstrip("/") == target_url.rstrip("/")`; otherwise pass `timeout=int(page_load_timeout_s * 1000)`.
- Use `ensure_ui_mode(page, ui_mode, task_selectors=self.selectors.task_mode_button, chat_selectors=self.selectors.chat_mode_button, ...)`.
- Use `prepare_composer_prompt(...)` + `await self._pre_submit_delay()` before Send/Enter (for both initial prompt and nudge prompt).
- In the polling loop: reset `deadline = time.monotonic() + timeout_s` on `on_activity_check()` or `len(current_text) > len(emitted)` (calling `on_dom_activity()`), check `max_task_duration_s`, and on timeout click `stop_button` if visible before raising `RESPONSE_TIMEOUT`.

In `src/gemdelegate/inspect_runner.py`:
- Replace `timeout=30000` with `timeout=int(cfg.limits.page_load_timeout_s * 1000)`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/test_backend.py tests/test_selectors_and_inspect.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/gemdelegate/backend.py src/gemdelegate/inspect_runner.py tests/unit/test_backend.py tests/test_selectors_and_inspect.py
git commit -m "[7] Harden backend startup timeout, tab/composer reuse, pre-submit delay, and sliding watchdog"
```

---

### Task 6: Runner, Session, & Streaming Output Wiring

**Files:**
- Modify: `src/gemdelegate/output.py`
- Modify: `src/gemdelegate/session.py`
- Modify: `src/gemdelegate/runner.py`
- Test: `tests/unit/test_output.py`
- Test: `tests/unit/test_runner.py`
- Test: `tests/test_continue_session.py`

**Interfaces:**
- Produces in `gemdelegate.output`: `emit_stream_progress(*, task_id: str, progress_percent: float, status_summary: str, estimated_remaining_seconds: int | None, fmt: str, stdout: TextIO | None = None) -> None`
- Produces in `gemdelegate.session`: `ChatSession.ui_mode: str = "task"`
- Produces in `gemdelegate.runner`: `execute_ask(..., ui_mode: UiMode | None = None, on_progress: Callable[[str, float, str, int | None], None] | None = None)` (no `pull_task`)

- [ ] **Step 1: Write the failing tests**

Add to `tests/unit/test_output.py`:
```python
import io
import json

from gemdelegate.output import emit_stream_progress


def test_emit_stream_progress_jsonl() -> None:
    buf = io.StringIO()
    emit_stream_progress(
        task_id="t123",
        progress_percent=60,
        status_summary="Running pytest",
        estimated_remaining_seconds=120,
        fmt="jsonl",
        stdout=buf,
    )
    payload = json.loads(buf.getvalue().strip())
    assert payload["type"] == "progress"
    assert payload["task_id"] == "t123"
    assert payload["progress_percent"] == 60
    assert payload["estimated_remaining_seconds"] == 120
```

Add to `tests/unit/test_runner.py`:
- Test `execute_ask` embeds worker skill + `"No human approvals are needed."` on initial turn and omits skill on `--continue`.
- Test `execute_ask` forwards `ui_mode="chat"` to backend and saves `ui_mode="chat"` in `ChatSession`.
- Test `RESPONSE_TIMEOUT` marks active task `status == "failed"` with `fail_reason == "inactivity timeout"`, and suppresses `"already reported"` `ValueError` if task was already reported.
- Test `on_dom_activity` throttles `touch_task_activity` writes to at most once every 30s.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/test_output.py tests/unit/test_runner.py -k "emit_stream_progress or worker_skill or ui_mode or timeout_marks_failed" -v`
Expected: FAIL.

- [ ] **Step 3: Implement `output.py`, `session.py`, and `runner.py` updates**

- Add `emit_stream_progress()` in `src/gemdelegate/output.py`.
- Add `ui_mode: str = "task"` to `ChatSession`, `load_session()`, and `save_session()` in `src/gemdelegate/session.py`.
- In `src/gemdelegate/runner.py`: remove `pull_task` / `task_delivery` / `build_wakeup_prompt`; load worker skill via `load_worker_skill(cfg.mcp.worker_skill_path)`; pass `include_skill=not is_continuation` to `build_inline_prompt()`; wire `ui_mode`, `page_load_timeout_s`, `max_task_duration_s`, `submit_delay_min_s`, `submit_delay_max_s`, `on_activity_check`, throttled `on_dom_activity` (30s), `on_progress`, and `fail_task(task.task_id, reason="inactivity timeout")` inside `except GemdelegateError` when `exc.code == "RESPONSE_TIMEOUT"` (suppressing `ValueError`, `OSError`).

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/test_output.py tests/unit/test_runner.py tests/test_continue_session.py -v`
Expected: PASS (remove old `--pull-task` / `pull_task=True` test cases in `test_runner.py`).

- [ ] **Step 5: Commit**

```bash
git add src/gemdelegate/output.py src/gemdelegate/session.py src/gemdelegate/runner.py tests/unit/test_output.py tests/unit/test_runner.py tests/test_continue_session.py
git commit -m "[7] Wire worker skill, Chat/Task mode, progress streaming, and timeout failure in runner"
```

---

### Task 7: CLI Surface (`--mode`, Remove `--pull-task`, `gmd task status`, Help Catalog)

**Files:**
- Modify: `src/gemdelegate/cli.py`
- Modify: `src/gemdelegate/cli_task.py`
- Modify: `src/gemdelegate/cli_catalog.py`
- Test: `tests/unit/test_cli.py`
- Test: `tests/test_task_cli.py`

**Interfaces:**
- Produces in `gemdelegate.cli`: `ask_cmd(..., mode: UiModeArg | None = None)` (no `pull_task`), wired to `emit_stream_progress`.
- Produces in `gemdelegate.cli_task`: `_task_row` includes `progress_percent`, `status_summary`, `estimated_remaining_seconds`, `fail_reason`.

- [ ] **Step 1: Write the failing tests**

Add to `tests/unit/test_cli.py`:
- Verify `gmd ask --pull-task` fails with usage error (exit `2`).
- Verify `gmd ask --mode chat "Hello"` passes `ui_mode="chat"` to `execute_ask()`.

Add to `tests/test_task_cli.py`:
- Verify `gmd task status <id>` displays `progress_percent`, `status_summary`, `estimated_remaining_seconds`, and `fail_reason` for in-progress and failed tasks.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/test_cli.py tests/test_task_cli.py -k "pull_task or mode_chat or progress" -v`
Expected: FAIL.

- [ ] **Step 3: Update `cli.py`, `cli_task.py`, and `cli_catalog.py`**

- In `src/gemdelegate/cli.py`: remove `pull_task`, add `UiModeArg(StrEnum)` (`task`, `chat`) and `--mode` option, wire `_on_progress` → `emit_stream_progress()`.
- In `src/gemdelegate/cli_task.py`: update `_task_row()` with `progress_percent`, `status_summary`, `estimated_remaining_seconds`, and `fail_reason`.
- In `src/gemdelegate/cli_catalog.py`: replace `--pull-task` with `--mode task|chat` in `ask` metadata, update `mcp-stdio` description to mention `report_task_progress` and `report_task_done`, and ensure all help budgets stay within limits.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/test_cli.py tests/test_task_cli.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/gemdelegate/cli.py src/gemdelegate/cli_task.py src/gemdelegate/cli_catalog.py tests/unit/test_cli.py tests/test_task_cli.py
git commit -m "[7] Add --mode flag, remove --pull-task, and surface progress in task status CLI"
```

---

### Task 8: Documentation, Changelog, & Full Verification

**Files:**
- Modify: `AGENTS.md`
- Modify: `docs/mcp-hub-setup.md`
- Modify: `CHANGELOG.md`

- [ ] **Step 1: Update documentation and append `CHANGELOG.md`**

- Update `AGENTS.md`: replace `get_pending_task` with `report_task_progress` in Architecture item 7, note browser-UI-only delivery and Chat/Task mode.
- Update `docs/mcp-hub-setup.md`: remove pull-mode / `--pull-task` / `get_pending_task` instructions; document `gmd__report_task_progress` + `gmd__report_task_done`, 15-minute sliding timeout, and bundled worker skill.
- Append one line to `CHANGELOG.md` (append-only, zero `-` lines, ≤150 chars):
  `- Harden Gemini Web UI startup (2m load, tab/composer reuse, 1-2s delay), drop pull mode, add Chat mode, 15m progress watchdog, and worker skill [7]`

- [ ] **Step 2: Run full quality gate (`make check`)**

Run: `make check`
Expected: `ruff`, `mypy`, `pytest` (≥75% coverage), and `scripts/verify-cli` all PASS with exit code `0`.

- [ ] **Step 3: Commit**

```bash
git add AGENTS.md docs/mcp-hub-setup.md CHANGELOG.md
git commit -m "[7] Update docs and changelog for Gemini Web UI hardening and progress reporting"
```
