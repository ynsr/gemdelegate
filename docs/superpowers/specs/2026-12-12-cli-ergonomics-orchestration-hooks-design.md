# CLI Ergonomics & Orchestration Hooks for External Harness Callers — Design Spec

**Issue:** `ynsr/gemdelegate#5`  
**Counterpart Issue:** `ynsr/workagent#269` (parent: `ynsr/workagent#267`)  
**Date:** 2026-12-12  
**Status:** Approved (plan ready for implementation)

---

## 1. Goal & Scope

Harden `gemdelegate` (`gmd`) as a first-class backend for external harness orchestrators (specifically `workagent`'s `GmdHarness`) while keeping human CLI UX clean and preserving backwards compatibility for existing callers.

### Deliverables (6 Improvements)
1. **Early `task_id` in NDJSON streaming** (`start` event + `task` event on acceptance-retry turns).
2. **Graceful `SIGTERM` / `SIGINT` task cleanup** in `gmd ask` (cancel active pending/claimed MCP task + release slot lease + clean exit `143`/`130`).
3. **30-minute default task TTL & automatic `--timeout` alignment** (`McpConfig.task_ttl_s = 1800`, auto-clamp `max(cfg.mcp.task_ttl_s, ceil(effective_timeout_s) + 60)`, plus explicit `--task-ttl <seconds>` override).
4. **Continuation mode for `--chat-url`** by allowing `--continue --chat-url <url>` together (`is_continuation=True`, `include_mention=False`).
5. **Opt-in `--strict-outcome` exit codes** (`9` `TASK_BLOCKED` for `outcome="blocked"`, `10` `TASK_FAILED` for `outcome="failed"`, preserving exit `0` by default).
6. **Offline model discovery CLI (`gmd models --json`)** + `"default": bool` field in `gmd profile list --json`.

### Out of Scope
- Live CDP scraping of Gemini Web's model picker inside `gmd models` (too slow/fragile for external UI picker probes; can be added later as an opt-in `--live` flag if ever needed).
- Changing default exit codes for `outcome="blocked"|"failed"` without `--strict-outcome`.
- Altering safety exit codes `5` (`NEEDS_HUMAN`) or `6` (`RATE_LIMITED`) or profile-halting semantics.

---

## 2. Detailed Design

### 2.1 Emit `task_id` in `start` and `task` NDJSON Stream Events

**Current state (`src/gemdelegate/runner.py` & `src/gemdelegate/output.py`):**
- `execute_ask()` calls `on_start(model, acquired.name, acquired.profile.type, prepared.repo_path)` at line 370, *before* `_run_turn()` calls `enqueue_task()` at line 143.
- `emit_stream_start()` emits `{"type": "start", "model": ..., "profile": ..., "profile_type": ..., "repo_path": ..., "started_at": ...}` without `task_id`.
- When `--acceptance` retries run, subsequent `_run_turn()` calls enqueue new tasks, which are never announced until the final `done` event.

**Design:**
1. Extend `emit_stream_start()` in `src/gemdelegate/output.py`:
   - Add keyword parameter `task_id: str | None = None`.
   - Include `"task_id": task_id` in the `start` JSONL payload (string task ID in MCP mode; `null` in DOM fallback / `--no-prefix` mode).
2. Add `emit_stream_task()` in `src/gemdelegate/output.py`:
   ```python
   def emit_stream_task(
       *,
       task_id: str,
       attempt: int,
       fmt: str,
       stdout: TextIO | None = None,
   ) -> None:
       out = stdout or sys.stdout
       if fmt == "jsonl":
           payload = {
               "type": "task",
               "task_id": task_id,
               "attempt": attempt,
               "started_at": _utc_now(),
           }
           out.write(json.dumps(payload) + "\n")
           out.flush()
   ```
3. Update `execute_ask()` and `_run_turn()` in `src/gemdelegate/runner.py`:
   - Update `on_start` callback signature to `Callable[[str | None, str, str, str | None, str | None], None]` (5th argument: `task_id: str | None`) and add `on_task: Callable[[str, int], None] | None = None`.
   - Defer invoking `on_start(...)` until immediately after `enqueue_task()` (or immediately before `enforce_pacing()` when `use_mcp=False`) on the **first** turn (`attempt == 0`), passing `task.task_id if task is not None else None`.
   - On any acceptance-retry turn (`attempt >= 1`), if `task is not None` and `on_task is not None`, invoke `on_task(task.task_id, attempt)` immediately after `enqueue_task()`.
   - If `execute_ask()` fails *before* the first turn begins (e.g., proxy unreachable, timezone mismatch, invalid `--continue` with no saved session), `start` is not emitted and the structured error envelope goes to stderr as before.
4. Update `ask_cmd()` in `src/gemdelegate/cli.py` to wire `_on_start` (forwarding `task_id`) and `_on_task` (calling `emit_stream_task`).

---

### 2.2 Graceful `SIGTERM` / `SIGINT` Task Cleanup in `gmd ask`

**Current state:**
- `SIGTERM` uses Python's default disposition (immediate termination), bypassing `try/finally` in `execute_ask()` and leaving any pending/claimed MCP task active until `expires_at`.
- `SIGINT` raises `KeyboardInterrupt` (exit `130`), which runs `execute_ask`'s `finally:` to release the slot lease, but does **not** cancel the active MCP task.

**Design:**
1. Define an internal `BaseException` subclass in `src/gemdelegate/errors.py`:
   ```python
   EXIT_SIGINT = 130
   EXIT_SIGTERM = 143

   class SignalTerminated(BaseException):
       """Raised by gmd's SIGTERM handler to unwind finally blocks cleanly."""

       def __init__(self, signum: int) -> None:
           self.signum = signum
           self.exit_code = 128 + signum
           super().__init__(f"terminated by signal {signum}")
   ```
2. Install a scoped `SIGTERM` handler context manager `_signal_guard()` in `src/gemdelegate/runner.py`:
   - Only registers `signal.signal(signal.SIGTERM, ...)` when `threading.current_thread() is threading.main_thread()` and `hasattr(signal, "SIGTERM")`.
   - Handler raises `SignalTerminated(signum)`.
   - Restores the previous handler in `finally:`.
3. In `_run_turn()`, wrap the `enforce_pacing(...)` + `asyncio.run(ctx.be.ask(...))` section in a `try ... except (KeyboardInterrupt, SignalTerminated):`:
   - If `task is not None`, best-effort cancel the task via `cancel_task(task.task_id, reason="signal")`, suppressing `ValueError` (e.g., if Gemini already reported the task in the final milliseconds) and `OSError`.
   - Re-raise the exception so `execute_ask()`'s `finally:` releases `acquired.lease` (and shuts down the browser if `not cfg.browser.keep_alive`).
4. In `main()` (`src/gemdelegate/cli.py`):
   - Catch `SignalTerminated as exc:` and `raise SystemExit(exc.exit_code) from None` (exits `143` on `SIGTERM`, matching `KeyboardInterrupt` -> `130`).
   - Do not emit a JSON error envelope on `SIGINT`/`SIGTERM` (matches existing `KeyboardInterrupt` behavior).

---

### 2.3 Default 30-Minute Task TTL & `--timeout` Alignment / `--task-ttl`

**Current state:**
- `McpConfig.task_ttl_s: int = 600` (10 minutes) in `src/gemdelegate/config.py`.
- `runner.py:147` passes `ttl_s=ctx.cfg.mcp.task_ttl_s` unconditionally, ignoring `--timeout`.

**Design:**
1. Raise default `McpConfig.task_ttl_s` from `600` to `1800` (30 minutes) in `src/gemdelegate/config.py`.
2. Add CLI option `--task-ttl` (`int | None = None`) on `gmd ask` in `src/gemdelegate/cli.py` and parameter `task_ttl_s: int | None = None` on `execute_ask()` in `src/gemdelegate/runner.py`:
   - Validation: if `task_ttl_s is not None` and `task_ttl_s <= 0`, raise `GemdelegateError("INVALID_INPUT", "task_ttl_s must be > 0", "pass a positive number of seconds to --task-ttl")`.
   - Also validate `timeout_s`: if `timeout_s is not None` and (`math.isnan(timeout_s)` or `timeout_s <= 0`), raise `GemdelegateError("INVALID_INPUT", ...)`.
3. Compute `effective_task_ttl_s` via a dedicated helper `resolve_task_ttl_s(cfg_ttl_s: int, effective_timeout_s: float, cli_task_ttl_s: int | None) -> int`:
   - If `cli_task_ttl_s is not None`: return `int(cli_task_ttl_s)` (explicit caller override wins).
   - Otherwise: return `max(cfg_ttl_s, math.ceil(effective_timeout_s) + 60)`.
   - Example: default `cfg_ttl_s = 1800`, `--timeout 1800` -> `effective_task_ttl_s = 1860`; `--timeout 300` -> `1800`; `--task-ttl 2400` -> `2400`.
4. Pass `effective_task_ttl_s` into `enqueue_task(..., ttl_s=effective_task_ttl_s)` in `_run_turn()`.

---

### 2.4 Continuation Mode for `--chat-url` (`--continue --chat-url <url>`)

**Current state:**
- `runner.py:314-319` rejects `continue_session and chat_url` with `INVALID_INPUT`.
- Passing `--chat-url <url>` alone sets `is_continuation = False` and `include_mention = True`, re-sending `@Gembridge` on every follow-up turn.

**Design:**
1. Remove the mutual-exclusion error for `continue_session and chat_url` in `execute_ask()` (`src/gemdelegate/runner.py`).
2. Resolution matrix:
   - `chat_url is None and not continue_session`: new chat (`effective_chat_url=None`, `is_continuation=False`, `include_mention=True`).
   - `chat_url is None and continue_session`: load saved session via `load_session(acquired.name, prepared.repo_path)` (errors if none found), `effective_chat_url=saved.chat_url`, `is_continuation=True`, `include_mention=False` if `saved.mentioned_app` matches `cfg.mcp.app_mention` (existing behavior).
   - `chat_url is not None and not continue_session`: open targeted chat URL without assuming prior mention (`effective_chat_url=chat_url`, `is_continuation=False`, `include_mention=True` — preserves existing behavior).
   - `chat_url is not None and continue_session`: continue targeted chat URL (`effective_chat_url=chat_url`, `is_continuation=True`, `include_mention=False`, does **not** require a local saved session file).
3. Update `--continue` help text in `src/gemdelegate/cli.py` and `cli_catalog.py`:
   - `"Continue the last saved chat session (or combine with --chat-url to skip re-sending the MCP app mention)"`.

---

### 2.5 Opt-In `--strict-outcome` Exit Codes (`9` / `10`)

**Current state:**
- `gmd ask` exits `0` for any `status == "ok"` reported task, regardless of `result.outcome` (`"completed"`, `"blocked"`, `"failed"`).

**Design:**
1. Add exit code constants and error mappings in `src/gemdelegate/errors.py`:
   ```python
   EXIT_TASK_BLOCKED = 9
   EXIT_TASK_FAILED = 10
   ```
   and in `ERROR_EXIT_CODES`:
   ```python
   "TASK_BLOCKED": EXIT_TASK_BLOCKED,
   "TASK_FAILED": EXIT_TASK_FAILED,
   ```
2. Add `--strict-outcome` flag (`bool = False`) to `gmd ask` in `src/gemdelegate/cli.py`:
   - Help text: `"Exit non-zero when MCP report outcome is blocked (9) or failed (10)"`.
   - After emitting the result (`emit_stream_done` or `emit_ask_result`), check in order:
     1. `if result.status == "completed_unreported": raise typer.Exit(code=EXIT_COMPLETED_UNREPORTED)` (`7`)
     2. `if result.status == "acceptance_failed": raise typer.Exit(code=EXIT_ACCEPTANCE_FAILED)` (`8`)
     3. `if strict_outcome and result.outcome == "blocked": raise typer.Exit(code=EXIT_TASK_BLOCKED)` (`9`)
     4. `if strict_outcome and result.outcome == "failed": raise typer.Exit(code=EXIT_TASK_FAILED)` (`10`)
   - Note: `done` JSONL event and `--json` output are always emitted **before** exiting `9`/`10`, matching existing `7`/`8` behavior.
3. Update exit-code summary in `app` docstring (`src/gemdelegate/cli.py`), `cli_catalog.py` (`CONTRACT & GOTCHAS` and `ask` `key_flags`), and `AGENTS.md`.

---

### 2.6 Offline Model Discovery CLI (`gmd models --json`) & `profile list --json` `"default"` Flag

**Current state:**
- `gmd profile list --json` returns `PROFILE_COLUMNS` without a `"default"` boolean (whereas `gmd profile show --json` includes `"default": name == cfg.default_profile`).
- There is no `gmd models` command; external callers hardcode `("Hydrogen", "Neon")` and parse `profile list --json`.

**Design:**
1. **Add `"default"` to `gmd profile list` (`src/gemdelegate/cli_profile.py`):**
   - Add `"default"` to `PROFILE_COLUMNS` immediately after `"type"`: `["name", "type", "default", "default_model", "max_concurrency", "enabled", "browser_binary", "identity", "halted", "imported", "user_data_dir"]`.
   - Populate `"default": name == cfg.default_profile` for each row in `profile_list()`.
2. **Add `gmd models` command (`src/gemdelegate/cli.py` + helper in `src/gemdelegate/model_match.py`):**
   - Signature:
     ```python
     @app.command("models")
     def models_cmd(
         profile: Annotated[str | None, typer.Option("--profile", "-p", help="Profile name to resolve default model for", autocompletion=complete_profiles)] = None,
         output: OutputOpt = None,
         as_json: JsonFlag = False,
         no_color: NoColor = False,
     ) -> None:
     ```
   - Purely offline & fast (<50ms; never launches Chrome/CDP).
   - Pure helper `discover_models(cfg: Config, *, profile_name: str | None = None, env: Mapping[str, str] | None = None) -> dict[str, Any]`:
     - Resolves target profile: explicit `profile_name` (raises `PROFILE_NOT_FOUND` if unknown), else `cfg.default_profile` if set and present, else first enabled profile, else `None`.
     - Computes `default_model` for the target profile via `resolve_model(None, prof, env=env)` (or `DEFAULT_FALLBACK_MODEL` if no profile exists).
     - Collects deduplicated model entries in priority order:
       1. `GEMDELEGATE_MODEL` env tokens (if set),
       2. Target profile's `default_model` tokens (if configured),
       3. Other configured profiles' `default_model` tokens,
       4. Built-in defaults (`parse_model_candidates(DEFAULT_FALLBACK_MODEL)` + `parse_model_candidates(DEFAULT_FREE_MODEL)` -> `["Neon", "Hydrogen"]`).
     - JSON payload (`--json` / `-o json`):
       ```json
       {
         "profile": "work",
         "profile_type": "paid",
         "default_model": "Neon",
         "default_candidates": ["Neon", "Hydrogen"],
         "models": [
           {
             "id": "Neon",
             "name": "Neon",
             "default": true,
             "source": "profile"
           },
           {
             "id": "Hydrogen",
             "name": "Hydrogen",
             "default": false,
             "source": "builtin"
           }
         ]
       }
       ```
       where `source` is `"env"`, `"profile"`, or `"builtin"`, and `"default": true` marks the first candidate of `default_model` (`default_candidates[0]`).
     - Table / CSV / TSV output (`emit_records`): renders `models` with columns `["id", "default", "source"]`.
3. Register `models` in `src/gemdelegate/cli_catalog.py` (`panel="Core"`, `safety=("read-only",)`, concise `HelpMeta` within CLI help line/char budgets) and update `schema` (`field_discovery`) if applicable.

---

## 3. CLI Help & Contract Updates

Per `AGENTS.md`:
- Update `src/gemdelegate/cli_catalog.py`:
  - Add `"models"` entry under `Core` panel (`read-only`, `--profile/-p, --output/-o, --json`).
  - Update `"ask"` `key_flags` to include `--task-ttl`, `--strict-outcome`, and `--chat-url`.
  - Update `Exit codes:` in `CONTRACT & GOTCHAS` to include `9=task_blocked | 10=task_failed`.
- Verify all help budgets (root <=120 lines / <=12,000 chars, group <=80 lines / <=6,500 chars, leaf <=55 lines / <=4,500 chars) and `scripts/verify-cli` pass.
- Update `CHANGELOG.md` (append-only, one line <=150 chars ending with `[5]`).

---

## 4. Verification & Testing Strategy

All unit tests run offline (no live Chrome/network):
1. **Stream `task_id` & `task` events (`tests/unit/test_output.py` / `tests/unit/test_runner.py`):**
   - MCP inline/pull mode emits `start` with non-empty `task_id` matching the enqueued task and `done.task_id`.
   - DOM fallback (`--no-prefix` / `--allow-dom-fallback` when hub down) emits `start` with `"task_id": null`.
   - Acceptance retry emits a `{"type": "task", "task_id": "<new_id>", "attempt": 1, ...}` event with the retry task's ID.
2. **Signal cleanup (`tests/unit/test_runner.py` & `tests/unit/test_cli_main.py`):**
   - Raising `SignalTerminated(signal.SIGTERM)` or `KeyboardInterrupt` during `backend.ask` cancels the active MCP task (`status == "cancelled"`, `cancel_reason == "signal"`), releases the slot lease, and exits `143` / `130`.
   - Cancelling an already-reported task on signal does not mask the signal exit code.
   - Calling `execute_ask` from a worker thread skips `signal.signal` installation cleanly.
3. **TTL alignment & `--task-ttl` (`tests/unit/test_runner.py` & `tests/unit/test_config.py`):**
   - Default `McpConfig().task_ttl_s == 1800`.
   - `--timeout 2100` auto-clamps task TTL to `2160`.
   - `--timeout 300` keeps `1800`.
   - `--task-ttl 2400` overrides auto-clamping; `--task-ttl 0` fails with exit `2` (`INVALID_INPUT`).
4. **`--continue --chat-url` (`tests/test_continue_session.py`):**
   - `--continue --chat-url https://gemini.google.com/app/abc` succeeds without a saved session, passes `is_continuation=True`, and omits `@Gembridge` from the prompt.
   - `--chat-url https://gemini.google.com/app/abc` without `--continue` still passes `is_continuation=False` and includes `@Gembridge`.
5. **`--strict-outcome` (`tests/unit/test_cli_main.py`):**
   - Default (no flag): `outcome="blocked"` and `outcome="failed"` exit `0`.
   - With `--strict-outcome`: `outcome="completed"` -> `0`, `outcome="blocked"` -> `9`, `outcome="failed"` -> `10`, and `done` JSON/JSONL is still written to stdout.
6. **`gmd models` & `gmd profile list --json` (`tests/test_models_cli.py`):**
   - `gmd profile list --json` includes `"default": true` for `cfg.default_profile` and `false` for others.
   - `gmd models --json` returns expected structure with profile override, env override, unknown profile error (`PROFILE_NOT_FOUND`, exit `2`), and empty-config fallback (`Neon`, `Hydrogen`).
7. **Full gate:** `make check` (`ruff` + `mypy` + `pytest` >=75% cov + `scripts/verify-cli`).
