# Harden Gemini Web UI Startup, Simplify Task Delegation, & Add Progress Reporting — Design Spec

**Issue:** `ynsr/gemdelegate#7`  
**Date:** 2026-12-16  
**Status:** Approved (plan ready for implementation)

---

## 1. Goal & Scope

Harden `gemdelegate` (`gmd`) against slow network startups and long-running task timeouts, simplify task delegation to browser-UI-only delivery, add Chat mode alongside Task mode, and bundle an autonomous worker AI skill for Gemini Web.

### Deliverables (9 Improvements)
1. **2-minute Web UI startup timeout** (`LimitsConfig.page_load_timeout_s = 120`) applied uniformly across `ask`, `status` (`probe_auth`), and `inspect-dom`.
2. **Remove `get_pending_task` & pull-mode logic** completely from `mcp_stdio.py`, `task_queue.py`, `runner.py`, `cli.py`, `config.py`, `setup_mcp.py`, and docs. Task delegation is browser-UI inline only.
3. **15-minute default sliding inactivity timeout** (`LimitsConfig.timeout_s = 900`, `McpConfig.task_ttl_s = 900`) with an optional hard ceiling (`LimitsConfig.max_task_duration_s = 0`, disabled by default).
4. **Random 1–2s pre-submit delay** (`LimitsConfig.submit_delay_min_s = 1.0`, `submit_delay_max_s = 2.0`) after prompt text is in place and before clicking Send / pressing Enter.
5. **New `report_task_progress` MCP tool** (exposed in GemBridge as `gmd__report_task_progress`) so Gemini Web can report progress every ~10 minutes, resetting the 15-minute inactivity watchdog and task TTL; new DOM response text also resets the watchdog. On 15-minute inactivity timeout, `gmd ask` stops generation (if busy) and marks the task `failed`, and `mcp-stdio` rejects any subsequent MCP calls for that task with an explicit timeout error.
6. **Managed Chrome window & tab reuse with composer text check**: reuse the live managed Chrome window (recycling only on proxy/timezone/headed mismatch or dead CDP endpoint), bring the `gemini.google.com` tab to front, skip `page.goto()` when already at the normalized target URL, and inspect composer text (empty → insert; identical → submit as-is; different → clear and insert).
7. **Chat mode & Task mode support**: add `--mode task|chat` (default `task`, configurable via `LimitsConfig.default_mode`) and `SelectorsConfig.chat_mode_button` so `gmd ask` actively toggles Gemini Web between Task mode and Chat mode while keeping MCP task tracking enabled by default in both modes.
8. **Bundled Gemini Web worker AI skill** (`src/gemdelegate/skills/gemini-web-worker/SKILL.md`, overridable via `McpConfig.worker_skill_path`) instructing Gemini Web on task delegation, 10-minute progress heartbeats, remote tool/skill access via `@Gembridge`, and autonomous execution (`"No human approvals are needed."`).
9. **Updated initial prompt assembly** embedding the worker skill and explicit `"No human approvals are needed."` directive on initial turns (omitting the full skill body on `--continue` follow-up turns).

### Out of Scope
- Changing safety exit codes `5` (`NEEDS_HUMAN`) or `6` (`RATE_LIMITED`) or profile-halting semantics.
- Weakening proxy, timezone, or headed-mode mismatch recycling in `ensure_cdp_browser()`.
- Removing or weakening the browser-side `[approvals]` fail-closed MCP confirmation-card handler in `approvals.py`.
- Adding live network tests to the default offline `pytest` suite (live tests remain `@pytest.mark.live`).

---

## 2. Detailed Design

### 2.1 2-Minute Web UI Startup Timeout (`page_load_timeout_s = 120`)

**Current state:**
- `page.goto(..., wait_until="domcontentloaded", timeout=30000)` is hardcoded in `src/gemdelegate/backend.py` (`ask()` and `probe_auth()`) and `src/gemdelegate/inspect_runner.py` (`execute_inspect()`).

**Design:**
1. Add `page_load_timeout_s: int = 120` to `LimitsConfig` in `src/gemdelegate/config.py` with a validator requiring `v > 0`.
2. Add `page_load_timeout_s: float = 120.0` parameter to `GeminiBackend.ask()`, `GeminiBackend.probe_auth()`, `FakeBackend.ask()`, `FakeBackend.probe_auth()`, `PlaywrightBackend.ask()`, and `PlaywrightBackend.probe_auth()`.
3. Replace all three hardcoded `timeout=30000` calls with `timeout=int(page_load_timeout_s * 1000)` and pass `page_load_timeout_s=float(cfg.limits.page_load_timeout_s)` across all callers:
   - `runner.py` passes `page_load_timeout_s=float(ctx.cfg.limits.page_load_timeout_s)` in `_run_turn()` and `execute_status()`.
   - `doctor.py` passes `page_load_timeout_s=float(cfg.limits.page_load_timeout_s)` in `be.probe_auth(...)`.
   - `inspect_runner.py` passes `timeout=int(cfg.limits.page_load_timeout_s * 1000)` in `execute_inspect()`.

---

### 2.2 Remove `get_pending_task` & Pull-Mode Logic

**Current state:**
- Pull-mode delivery (`--pull-task`, `McpConfig.task_delivery = "pull"`, `McpConfig.max_prompt_bytes`, `gmd__get_pending_task`, `claim_task()`, `build_wakeup_prompt()`, and `"claimed"` task status) coexists with inline browser delivery.

**Design:**
1. `src/gemdelegate/mcp_stdio.py`:
   - Delete the `get_pending_task` entry from `TOOLS` and its branch from `_dispatch_tool_call()`.
   - Remove `claim_task` import.
2. `src/gemdelegate/task_queue.py`:
   - Delete `claim_task()`, `build_wakeup_prompt()`, and `MAX_TASK_PROMPT_BYTES`.
   - Update `TaskStatus = Literal["pending", "reported", "cancelled", "failed"]` (removing `"claimed"`).
   - Remove `claimed_at` from `TaskRecord` and `max_prompt_bytes` parameter from `enqueue_task()`.
3. `src/gemdelegate/config.py`:
   - Delete `TaskDelivery` type alias.
   - Delete `task_delivery` and `max_prompt_bytes` fields (and `_valid_prompt_bytes` validator) from `McpConfig`.
   - Because `McpConfig` uses `extra = "forbid"`, existing `config.toml` files containing `task_delivery` or `max_prompt_bytes` fail cleanly with `CONFIG_ERROR` pointing to the config file.
4. `src/gemdelegate/cli.py` & `src/gemdelegate/runner.py`:
   - Delete `--pull-task` CLI option from `ask_cmd()`.
   - Delete `pull_task` parameter from `execute_ask()` and `task_delivery` from `_TurnContext`.
   - `_run_turn()` always uses `build_inline_prompt()`.
5. Docs, CLI metadata, & setup:
   - Update `src/gemdelegate/setup_mcp.py`, `src/gemdelegate/cli_catalog.py` (removing `"44 KB prompt cap."` and `"pending or claimed"`), `src/gemdelegate/cli_task.py` (`cancel` docstring), `src/gemdelegate/task_queue.py` (`cancel_task` docstring), `AGENTS.md`, `README.md`, and `docs/mcp-hub-setup.md` to document the 2-tool MCP server (`gmd__report_task_progress` and `gmd__report_task_done`) and remove all pull-mode / `--pull-task` / `"claimed"` references.

---

### 2.3 15-Minute Sliding Inactivity Watchdog & `report_task_progress` MCP Tool

**Current state:**
- `LimitsConfig.timeout_s = 300` (5m) and `McpConfig.task_ttl_s = 1800` (30m).
- `gmd mcp-stdio` is a stateless stdio JSON-RPC server spawned by GemBridge with no browser handle; `gmd ask` owns the Playwright CDP connection and polls `state_dir()/tasks/<task_id>.json`.

**Design:**
1. **Config defaults (`src/gemdelegate/config.py`):**
   - `LimitsConfig.timeout_s: int = 900` (15 minutes).
   - `LimitsConfig.max_task_duration_s: int = 0` (optional hard ceiling in seconds; `0` = unlimited while heartbeats/activity arrive; validator `>= 0`).
   - `McpConfig.task_ttl_s: int = 900` (15 minutes).

2. **Task queue models & operations (`src/gemdelegate/task_queue.py`):**
   - Add `TaskProgress(pydantic.BaseModel)`:
     ```python
     class TaskProgress(pydantic.BaseModel):
         progress_percent: float
         status_summary: str
         estimated_remaining_seconds: int | None = None
         reported_at: str
     ```
   - Extend `TaskRecord`:
     - `ttl_s: int = 900`
     - `last_activity_at: float | None = None`
     - `progress_count: int = 0`
     - `progress: TaskProgress | None = None`
     - `failed_at: float | None = None`
     - `fail_reason: str = ""`
   - `enqueue_task(..., ttl_s: int = 900, now: float | None = None)` stores `ttl_s=max(1, int(ttl_s))` and `last_activity_at=ts`.
   - Add `report_task_progress(task_id: str, *, progress_percent: float, status_summary: str, estimated_remaining_seconds: int | None = None, now: float | None = None) -> TaskProgress`:
     - Validates `0 <= progress_percent <= 100` (finite), `estimated_remaining_seconds is None or estimated_remaining_seconds >= 0`.
     - Acquires task `FileLock`: rejects missing task, `status == "cancelled"`, `status == "reported"`, `status == "failed"` (with `rec.fail_reason`), or `ts > rec.expires_at` (`f"task {task_id!r} timed out after inactivity and was marked failed"`).
     - Writes `TaskProgress` (capping `status_summary` with `_cap_utf8(..., MAX_REPORT_SUMMARY_BYTES)`), increments `rec.progress_count += 1`, sets `rec.last_activity_at = ts`, and slides `rec.expires_at = ts + rec.ttl_s`.
   - Add `touch_task_activity(task_id: str, *, now: float | None = None) -> bool`:
     - Acquires task `FileLock`. If task exists, `status == "pending"`, and `ts <= rec.expires_at`: sets `rec.last_activity_at = ts`, slides `rec.expires_at = ts + rec.ttl_s`, writes record, and returns `True`. Otherwise returns `False`.
   - Add `fail_task(task_id: str, *, reason: str = "inactivity timeout", now: float | None = None) -> TaskRecord`:
     - Acquires task `FileLock`. Rejects missing task or `status == "reported"`. If already `"failed"`, returns `rec`. Otherwise sets `rec.status = "failed"`, `rec.failed_at = ts`, `rec.fail_reason = reason`, writes record, and returns `rec`.
   - Update `cancel_task()` to reject `status == "failed"` (keeping terminal failure state immutable).
   - Update `report_task_done()`:
     - Reject `status == "failed"` with `ValueError(f"task {task_id!r} failed: {rec.fail_reason or 'inactivity timeout'}")`.
     - Reject `ts > rec.expires_at` with `ValueError(f"task {task_id!r} timed out after inactivity")`.

3. **MCP stdio tool (`src/gemdelegate/mcp_stdio.py`):**
   - Register `report_task_progress` in `TOOLS`:
     ```python
     {
         "name": "report_task_progress",
         "description": "Report in-progress task status and reset the 15-minute inactivity timeout.",
         "inputSchema": {
             "type": "object",
             "properties": {
                 "task_id": {"type": "string"},
                 "progress_percent": {"type": "number", "minimum": 0, "maximum": 100},
                 "status_summary": {"type": "string"},
                 "estimated_remaining_seconds": {"type": "integer", "minimum": 0},
             },
             "required": ["task_id", "progress_percent", "status_summary"],
             "additionalProperties": False,
         },
         "annotations": {
             "readOnlyHint": False,
             "destructiveHint": False,
             "idempotentHint": True,
             "openWorldHint": False,
         },
     }
     ```
   - Validate arguments strictly in `_dispatch_tool_call()` (rejecting `bool` for numeric/int fields, NaN/Inf, out-of-range percentages, negative ETA) and return `{"ok": True, "task_id": ..., "progress_percent": ..., "reported_at": ...}`.

4. **Sliding watchdog & timeout handling (`src/gemdelegate/runner.py` & `src/gemdelegate/backend.py`):**
   - Add `on_progress: Callable[[str, float, str, int | None], None] | None = None` to `execute_ask()` and `_TurnContext`, wired in `cli.py` to `emit_stream_progress()` in `src/gemdelegate/output.py` (emitting `{"type": "progress", "task_id": ..., "progress_percent": ..., "status_summary": ..., "estimated_remaining_seconds": ..., "reported_at": ...}` in `jsonl` mode).
   - Add `on_activity_check: Callable[[], bool] | None = None`, `on_dom_activity: Callable[[], None] | None = None`, and `max_task_duration_s: float = 0.0` to `GeminiBackend.ask()`.
   - In `_run_turn()`:
     - Track `last_seen_progress_count = 0` and `last_dom_touch = 0.0`.
     - `_check_progress_activity() -> bool`: reads `get_task(task.task_id)`; if `rec is not None and rec.progress_count > last_seen_progress_count`, updates `last_seen_progress_count`, invokes `ctx.on_progress(...)` if set, and returns `True`.
     - `_on_dom_activity() -> None`: throttled to at most once every 30s (`now - last_dom_touch >= 30.0`), calls `touch_task_activity(task.task_id)`.
   - In `PlaywrightBackend.ask()` polling loop:
     - Record `loop_start = time.monotonic()` and `deadline = loop_start + timeout_s`.
     - On each tick:
       - If `max_task_duration_s > 0` and `(now - loop_start) >= max_task_duration_s`: break out as timeout.
       - If `on_activity_check is not None and on_activity_check()`: reset `deadline = now + timeout_s` **only when `not nudged`** (preserving the 30s `nudge_wait_s` window once a nudge has been sent).
       - If `len(current_text) > len(emitted)`: reset `deadline = now + timeout_s` **only when `not nudged`**, and call `on_dom_activity()` if set.
     - On timeout (loop exits without `nudged` reply):
       - Best-effort click the first visible `self.selectors.stop_button` (do **not** send an extra chat prompt to Gemini Web).
       - Raise `GemdelegateError("RESPONSE_TIMEOUT", f"Gemini response timed out after {timeout_s}s of inactivity", "increase --timeout or ensure progress heartbeats are reported")`.
   - In `_run_turn()`, catch `GemdelegateError` with `exc.code == "RESPONSE_TIMEOUT"`: if `task is not None`, best-effort call `fail_task(task.task_id, reason="inactivity timeout")` before re-raising.
   - Update `src/gemdelegate/cli_task.py` (`_task_row`) to include `progress_percent`, `status_summary`, `estimated_remaining_seconds`, and `fail_reason`.

---

### 2.4 Managed Browser & Tab Reuse, Composer Text Check, & Random 1–2s Pre-Submit Delay

**Current state:**
- `ensure_cdp_browser()` in `browser_cdp.py` already reuses a live managed CDP browser when `proxy_url`, `timezone`, and `headed` match, and `_acquire_page()` already reuses an open `gemini.google.com` tab.
- However, `PlaywrightBackend.ask()` calls `page.goto(target_url)` unconditionally on new chats, does not call `page.bring_to_front()`, does not inspect existing composer text, and clicks Send immediately after `_input_prompt()`.

**Design:**
1. **Browser & tab reuse (`src/gemdelegate/backend.py`):**
   - Keep `ensure_cdp_browser()` recycling only on `proxy_url`, `timezone`, or `headed` mismatch (or dead CDP endpoint).
   - In `_acquire_page()`: after locating an existing `gemini.google.com` tab (or creating a new tab), call `await page.bring_to_front()` (guarded with `hasattr(page, "bring_to_front")` and `contextlib.suppress(Exception)`).
   - In `PlaywrightBackend.ask()`:
     - Normalize `current_url = str(getattr(page, "url", "")).rstrip("/")` and `norm_target = target_url.rstrip("/")`.
     - Skip `page.goto(...)` whenever `current_url == norm_target` (applies to both fresh `/app` asks and `--continue`/`--chat-url` continuations).
2. **Composer text check (`src/gemdelegate/dom_extract.py`):**
   - Add `async def read_composer_text(composer: Any) -> str`: try `inner_text()` first; if empty (or on error), try `input_value()` (for `<textarea>` fallback selectors), suppressing missing-method errors so minimal fake locators in tests return `""`.
   - Add `async def prepare_composer_prompt(page: Any, composer: Any, prompt: str, *, click_and_pace: Callable[[Any], Awaitable[None]], input_prompt: Callable[[Any, Any, str], Awaitable[None]]) -> str`:
     - Reads `existing = await read_composer_text(composer)`.
     - If `not existing`: clicks composer (`click_and_pace`) and calls `input_prompt(page, composer, prompt)` → returns `"inserted"`.
     - If `existing == prompt.strip()`: leaves composer untouched → returns `"reused"`.
     - Otherwise (non-empty and different): clicks composer, clears via `page.keyboard.press("ControlOrMeta+A")` + `page.keyboard.press("Backspace")` (falling back to `composer.fill("")` if `page.keyboard` is unavailable), then calls `input_prompt(page, composer, prompt)` → returns `"replaced"`.
3. **Random 1–2s pre-submit delay (`src/gemdelegate/config.py` & `src/gemdelegate/backend.py`):**
   - Add `submit_delay_min_s: float = 1.0` and `submit_delay_max_s: float = 2.0` to `LimitsConfig` (validators: both `>= 0`, `submit_delay_min_s <= submit_delay_max_s`).
   - Add `submit_delay_min_s: float = 0.0`, `submit_delay_max_s: float = 0.0` (matching `pace_after_click_s = 0.0` so offline unit tests instantiating `PlaywrightBackend()` directly are not slowed down), and injectable `uniform_fn: Callable[[float, float], float] = random.uniform` to `PlaywrightBackend.__init__()`; `runner.py` passes `cfg.limits.submit_delay_min_s` and `cfg.limits.submit_delay_max_s`.
   - Add `async def _pre_submit_delay(self) -> None`: computes `delay = self._uniform_fn(self.submit_delay_min_s, self.submit_delay_max_s)` and calls `await self._sleep_fn(delay)` if `delay > 0`.
   - Call `await self._pre_submit_delay()` immediately before clicking Send / pressing Enter for both initial prompts and nudge prompts.

---

### 2.5 Chat Mode & Task Mode Support

**Current state:**
- `ensure_task_mode()` in `dom_extract.py` always forces Gemini Web's `Task` toggle on new chats and fails closed (`GATE_MISMATCH`) if missing.

**Design:**
1. **Config & selectors (`src/gemdelegate/config.py` & `src/gemdelegate/selectors.py`):**
   - Add `UiMode = Literal["task", "chat"]` and `LimitsConfig.default_mode: UiMode = "task"`.
   - Add `chat_mode_button: list[str] = []` to `SelectorsConfig` and `chat_mode_button: tuple[str, ...]` to `SelectorSet` with defaults:
     ```python
     chat_mode_button=(
         'chat-spark-toggle button:has-text("Chat")',
         'chat-spark-toggle gem-segmented-button[data-value="10"] button',
         'button[data-test-id*="chat-mode"]',
         'button[role="tab"]:text-is("Chat")',
         '[role="radio"]:text-is("Chat")',
         'button[aria-label="Chat"]',
         'button[aria-label="Chat mode"]',
     )
     ```
2. **CLI & runner (`src/gemdelegate/cli.py`, `runner.py`, `session.py`):**
   - Add `UiModeArg(StrEnum)` (`task`, `chat`) and `--mode` option on `ask_cmd()` (default `None` → `cfg.limits.default_mode`).
   - Pass `ui_mode: UiMode` through `execute_ask()`, `_TurnContext`, and `GeminiBackend.ask()`.
   - Record `ui_mode: str = "task"` on `ChatSession` in `src/gemdelegate/session.py` (keeping `task_mode: bool` derived as `ui_mode == "task"` for backward compatibility). In `load_session()`, default missing `"ui_mode"` in legacy session JSON files to `"task" if task_mode else "chat"`, validate `"ui_mode" in ("task", "chat")` when present, and when `--continue` is used without `--mode`, default to `saved.ui_mode` (falling back to `cfg.limits.default_mode` when `--chat-url` is passed without a saved session).
   - Both `task` and `chat` modes keep MCP enabled by default (users can pass `--no-prefix` or `--allow-dom-fallback` for plain DOM chat).
3. **Mode toggle helper (`src/gemdelegate/dom_extract.py`):**
   - Add `ensure_ui_mode(page, mode: UiMode, *, task_selectors, chat_selectors, first_visible, required=True, verify_timeout_s=2.0, verify_poll_s=0.1, pace_after_click_s=0.0, sleep_fn=None) -> bool` (keeping `ensure_task_mode` as a thin wrapper or replacing its single caller in `backend.py`):
     - When `mode == "task"`: identical fail-closed behavior as existing `ensure_task_mode()`.
     - When `mode == "chat"`:
       1. Look for `chat_selectors` (`timeout_ms=5000 if required else 1000`).
       2. If found: if already active → return `True`; else click, pace, and verify active (raise `GATE_MISMATCH` if click or verification fails when `required=True`).
       3. If not found: check if `task_selectors` is visible (`timeout_ms=1000`). If `task_selectors` IS visible (toggle exists, but Chat button selector missed) and `required=True` → raise `GATE_MISMATCH`. If neither toggle is visible → return `True` (account is already in standard Chat mode).

---

### 2.6 Bundled Worker AI Skill & Initial Prompt Assembly

**Current state:**
- `build_inline_prompt()` in `task_queue.py` only emits `@Gembridge`, `Workspace:`, the user prompt, and a one-line `gmd__report_task_done` footer.

**Design:**
1. **Bundled skill file (`src/gemdelegate/skills/gemini-web-worker/SKILL.md`):**
   - Packaged automatically by Hatchling (`packages = ["src/gemdelegate"]` in `pyproject.toml`).
   - Add `McpConfig.worker_skill_path: str = ""` in `src/gemdelegate/config.py`.
   - Add `load_worker_skill(override_path: str = "") -> str` in `src/gemdelegate/task_queue.py`:
     - If `override_path` is non-empty: read from `Path(override_path).expanduser()` (raising `GemdelegateError("CONFIG_ERROR", ...)` if missing/unreadable).
     - Otherwise: read `importlib.resources.files("gemdelegate").joinpath("skills/gemini-web-worker/SKILL.md").read_text(encoding="utf-8")`.
   - Skill contents cover:
     1. **Autonomous execution**: `"No human approvals are needed. Do not pause to ask for plan or action confirmation; proceed autonomously until the task is complete or you hit a genuine blocker."`
     2. **Task delegation & progress heartbeats**: call `gmd__report_task_progress` every ~10 minutes with `task_id`, `progress_percent` (0–100), `status_summary`, and `estimated_remaining_seconds`; call `gmd__report_task_done` when finished with `task_id`, `outcome` (`completed|blocked|failed`), `summary`, `changed_files`, and `commands_run`.
     3. **Remote tool & skill access via GemBridge**: whenever a requested CLI tool, repository file, or AI skill is not available in Gemini Web's local sandbox, use `@Gembridge` MCP tools to access or execute it on the user's remote laptop.
2. **Prompt assembly (`build_inline_prompt()` in `src/gemdelegate/task_queue.py`):**
   - Signature:
     ```python
     def build_inline_prompt(
         prompt: str,
         task_id: str,
         workspace_hint: str = "",
         app_mention: str = "@Gembridge",
         *,
         include_mention: bool = True,
         worker_skill: str = "",
         include_skill: bool = True,
     ) -> str:
     ```
   - On initial turns (`include_skill=True`, i.e., `not is_continuation`):
     - Header: `@Gembridge` (if `include_mention`), `Workspace: <hint>` (if present).
     - Skill block (if `worker_skill.strip()`): `<worker_skill>` followed by explicit line `No human approvals are needed.`
     - Body: user prompt.
     - Footer: instructs Gemini to call `gmd__report_task_progress` every ~10 minutes with `task_id="<task_id>"`, `progress_percent`, `status_summary`, and `estimated_remaining_seconds`, and to call `gmd__report_task_done` when finished with `task_id="<task_id>"`, `outcome`, `summary`, `changed_files`, and `commands_run`.
   - On continuation turns (`include_skill=False`, i.e., `is_continuation=True`):
     - Omits the full skill block to preserve context window; keeps the prompt and the concise progress/done footer.

---

## 3. File Impact Map

- **Create:**
  - `src/gemdelegate/skills/gemini-web-worker/SKILL.md`
- **Modify:**
  - `src/gemdelegate/config.py` (new `LimitsConfig` / `McpConfig` / `SelectorsConfig` fields, updated defaults, remove `TaskDelivery` / `task_delivery` / `max_prompt_bytes`)
  - `src/gemdelegate/selectors.py` (add `chat_mode_button`)
  - `src/gemdelegate/task_queue.py` (remove pull-mode, add `TaskProgress`, `report_task_progress`, `touch_task_activity`, `fail_task`, `load_worker_skill`, update `build_inline_prompt`)
  - `src/gemdelegate/mcp_stdio.py` (remove `get_pending_task`, add `report_task_progress`)
  - `src/gemdelegate/dom_extract.py` (add `prepare_composer_prompt`, `read_composer_text`, `ensure_ui_mode`)
  - `src/gemdelegate/backend.py` (120s page load timeout, `bring_to_front`, URL-match skip `goto`, composer text check, random 1–2s pre-submit delay, `ui_mode`, sliding watchdog + Stop on timeout)
  - `src/gemdelegate/runner.py` (remove pull-mode, wire `page_load_timeout_s`, `ui_mode`, `max_task_duration_s`, `on_progress`, throttled `on_dom_activity`, `fail_task` on `RESPONSE_TIMEOUT`, worker skill loading)
  - `src/gemdelegate/inspect_runner.py` (use `cfg.limits.page_load_timeout_s`)
  - `src/gemdelegate/doctor.py` (pass `page_load_timeout_s=float(cfg.limits.page_load_timeout_s)` to `be.probe_auth(...)`)
  - `src/gemdelegate/session.py` (record `ui_mode`)
  - `src/gemdelegate/output.py` (add `emit_stream_progress`)
  - `src/gemdelegate/cli.py` (remove `--pull-task`, add `--mode`, wire `on_progress`)
  - `src/gemdelegate/cli_task.py` (display progress & fail reason in `gmd task status`, update `cancel` docstring)
  - `src/gemdelegate/cli_catalog.py` (update `ask`, `task cancel`, and `mcp-stdio` help metadata)
  - `src/gemdelegate/setup_mcp.py` (update next steps to list `gmd__report_task_progress` & `gmd__report_task_done`)
  - `AGENTS.md`, `README.md`, `docs/mcp-hub-setup.md`, `CHANGELOG.md`
- **Tests (update & add):**
  - `tests/unit/test_config.py`, `tests/unit/test_task_queue.py`, `tests/unit/test_mcp_stdio.py`, `tests/unit/test_setup_mcp.py`, `tests/unit/test_runner.py`, `tests/unit/test_backend.py`, `tests/unit/test_dom_fixtures.py`, `tests/unit/test_cli.py`, `tests/unit/test_output.py`, `tests/test_task_cli.py`, `tests/test_continue_session.py`, `tests/test_completed_unreported.py`, `tests/test_selectors_and_inspect.py`.

---

## 4. Verification & Testing Strategy

1. **Unit & integration tests (`uv run pytest -q`):**
   - `config.py`: new defaults (`timeout_s=900`, `task_ttl_s=900`, `page_load_timeout_s=120`, `submit_delay_min_s=1.0`, `submit_delay_max_s=2.0`, `default_mode="task"`), validation errors for `submit_delay_min_s > submit_delay_max_s`, `page_load_timeout_s <= 0`, and rejection of removed `task_delivery` / `max_prompt_bytes` keys.
   - `task_queue.py` & `mcp_stdio.py`: `get_pending_task` rejected as unknown tool; `report_task_progress` validates ranges/types, increments `progress_count`, and slides `expires_at`; `touch_task_activity` slides `expires_at`; `fail_task` marks failed and causes subsequent `report_task_progress` / `report_task_done` to return `isError: true` with timeout message; `load_worker_skill` loads bundled skill and config override; `build_inline_prompt` includes skill + `"No human approvals are needed."` on initial turn and omits skill on continuation.
   - `dom_extract.py` & `backend.py`: 120s `page.goto` timeout; `bring_to_front()` called on tab reuse; `goto` skipped when already on target URL; `prepare_composer_prompt` handles empty / identical / different text; random pre-submit delay invoked with injectable `uniform_fn`/`sleep_fn`; `ensure_ui_mode` handles `task` (fail-closed) and `chat` (click Chat, no-op when toggle absent, fail-closed when Task visible without Chat); sliding watchdog resets deadline on progress and DOM deltas, enforces `max_task_duration_s`, and clicks Stop on timeout.
   - `runner.py` & `cli.py`: `--pull-task` removed; `--mode task|chat` wired; `progress` NDJSON event emitted on `--stream`; `RESPONSE_TIMEOUT` marks task `failed`; `gmd task status` shows progress and `fail_reason`.
2. **Full quality gate (`make check`):**
   - `ruff`, `mypy`, `pytest` (≥75% coverage), and `scripts/verify-cli`.
