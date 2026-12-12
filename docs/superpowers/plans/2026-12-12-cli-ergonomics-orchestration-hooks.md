# CLI Ergonomics & Orchestration Hooks Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement the 6 external-harness orchestration hooks and CLI ergonomics improvements for `gemdelegate` (`gmd`): early `task_id` NDJSON streaming, graceful `SIGTERM`/`SIGINT` task cancellation, 30-minute default task TTL with `--timeout` alignment & `--task-ttl`, `--continue --chat-url` continuation mode, opt-in `--strict-outcome` exit codes (`9`/`10`), and offline `gmd models --json` + `"default"` in `gmd profile list --json`.

**Architecture:** Keep pure logic in focused modules (`errors.py`, `config.py`, `model_match.py`, `output.py`, `runner.py`) and wire CLI flags/commands in `cli.py`, `cli_profile.py`, and `cli_catalog.py`. All behavior is verified offline with `FakeBackend`, `CliRunner`, and `httpx.MockTransport`.

**Tech Stack:** Python 3.11+, Typer, Pydantic v2, Rich, pytest, ruff, mypy.

**Spec:** `docs/superpowers/specs/2026-12-12-cli-ergonomics-orchestration-hooks-design.md`

## Global Constraints

- stdout carries data only; logs, warnings, and errors go to stderr.
- Never alter safety exit codes `5` (`NEEDS_HUMAN`) or `6` (`RATE_LIMITED`) or profile-halting semantics.
- Preserve exit `0` by default for `outcome="blocked"|"failed"` unless `--strict-outcome` is passed.
- Keep `gmd models --json` purely offline (<50ms, never launches Chrome/CDP).
- Keep all source files <=~500 lines (`cli.py` and `runner.py` are near 525L; keep new helpers in `model_match.py` or a small focused helper module so `cli.py`/`runner.py` do not bloat).
- CLI Help Contract: update `cli_catalog.py` for every added/changed command, flag, or exit code; stay within help line/char budgets (root <=120L/12,000c, group <=80L/6,500c, leaf <=55L/4,500c) and pass `make check` (`ruff` + `mypy` + `pytest >=75% cov` + `scripts/verify-cli`).
- `CHANGELOG.md` is append-only (one line <=150 chars ending with `[5]`).

## Review Focus

- Calling `execute_ask` from a non-main thread (e.g., pytest worker or embedded caller) must skip `signal.signal(SIGTERM, ...)` installation cleanly instead of raising `ValueError: signal only works in main thread`.
- Receiving `SIGTERM` or `SIGINT` after Gemini has already called `report_task_done` must suppress `cancel_task`'s `"already reported"` `ValueError` and still unwind cleanly with exit code `143`/`130` and release the slot lease.
- Passing `--timeout 0`, `--timeout -5`, `--timeout NaN`, or `--task-ttl 0` must fail fast with `INVALID_INPUT` (exit `2`) before acquiring a profile slot or enqueuing a task.
- Passing `--continue --chat-url <url>` when no local saved session file exists must succeed (targeting `<url>` with `is_continuation=True, include_mention=False`), whereas `--chat-url <url>` alone must still include `@Gembridge`.
- Running `gmd models --json` with an empty `config.toml` (no configured profiles) must still succeed and return built-in defaults (`Neon`, `Hydrogen`) with `profile: null` instead of crashing.

---

## File Structure

- Modify: `src/gemdelegate/errors.py` — add `EXIT_TASK_BLOCKED = 9`, `EXIT_TASK_FAILED = 10`, `EXIT_SIGINT = 130`, `EXIT_SIGTERM = 143`, `TASK_BLOCKED`/`TASK_FAILED` mappings, and `SignalTerminated(BaseException)`.
- Modify: `src/gemdelegate/config.py` — raise `McpConfig.task_ttl_s` default from `600` to `1800`.
- Modify: `src/gemdelegate/output.py` — add `task_id: str | None = None` to `emit_stream_start()`, add `emit_stream_task()`.
- Modify: `src/gemdelegate/runner.py` — add `resolve_task_ttl_s()`, `_signal_guard()`, defer `on_start` until after first `enqueue_task()`, emit `on_task` on acceptance retries, cancel active task on `KeyboardInterrupt`/`SignalTerminated`, allow `--continue --chat-url`, validate `timeout_s`/`task_ttl_s`.
- Modify: `src/gemdelegate/model_match.py` — add `discover_models()` offline model discovery helper.
- Modify: `src/gemdelegate/cli_profile.py` — add `"default"` column and boolean field to `profile_list()`.
- Modify: `src/gemdelegate/cli.py` — add `--task-ttl` and `--strict-outcome` to `ask_cmd()`, wire `task_id` / `on_task` streaming, catch `SignalTerminated` in `main()`, add `models_cmd()`, update `app` exit code docstring and `--continue` help text.
- Modify: `src/gemdelegate/cli_catalog.py` — register `models`, update `ask` `key_flags`, update `Exit codes:` contract string.
- Modify: `AGENTS.md`, `CHANGELOG.md` — document new exit codes and changelog entry.
- Tests: `tests/unit/test_errors.py`, `tests/unit/test_config.py`, `tests/unit/test_output.py`, `tests/unit/test_runner.py`, `tests/test_continue_session.py`, `tests/unit/test_cli_main.py`, `tests/test_models_cli.py`.

---

### Task 1: Error Constants, `SignalTerminated`, and 30-Minute Default Task TTL

**Files:**
- Modify: `src/gemdelegate/errors.py:7-48`
- Modify: `src/gemdelegate/config.py:129-145`
- Test: `tests/unit/test_errors.py`
- Test: `tests/unit/test_config.py`

**Interfaces:**
- Produces in `gemdelegate.errors`: `EXIT_TASK_BLOCKED = 9`, `EXIT_TASK_FAILED = 10`, `EXIT_SIGINT = 130`, `EXIT_SIGTERM = 143`, `SignalTerminated(signum: int)` with `.signum` and `.exit_code == 128 + signum`, `ERROR_EXIT_CODES["TASK_BLOCKED"] == 9`, `ERROR_EXIT_CODES["TASK_FAILED"] == 10`.
- Produces in `gemdelegate.config`: `McpConfig.task_ttl_s: int = 1800`.

- [ ] **Step 1: Write the failing tests**

Add to `tests/unit/test_errors.py`:
```python
import signal

from gemdelegate.errors import (
    EXIT_SIGINT,
    EXIT_SIGTERM,
    EXIT_TASK_BLOCKED,
    EXIT_TASK_FAILED,
    SignalTerminated,
    exit_code_for,
)


def test_task_outcome_exit_codes_and_signal_terminated() -> None:
    assert EXIT_TASK_BLOCKED == 9
    assert EXIT_TASK_FAILED == 10
    assert EXIT_SIGINT == 130
    assert EXIT_SIGTERM == 143
    assert exit_code_for("TASK_BLOCKED") == 9
    assert exit_code_for("TASK_FAILED") == 10

    exc = SignalTerminated(signal.SIGTERM)
    assert isinstance(exc, BaseException)
    assert not isinstance(exc, Exception)
    assert exc.signum == signal.SIGTERM
    assert exc.exit_code == 128 + int(signal.SIGTERM)
```

Add to `tests/unit/test_config.py`:
```python
from gemdelegate.config import McpConfig


def test_mcp_default_task_ttl_is_30_minutes() -> None:
    assert McpConfig().task_ttl_s == 1800
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/test_errors.py tests/unit/test_config.py -q`
Expected: FAIL (`ImportError` for `EXIT_TASK_BLOCKED` / `SignalTerminated`, and `AssertionError: 600 == 1800`).

- [ ] **Step 3: Implement minimal changes in `errors.py` and `config.py`**

In `src/gemdelegate/errors.py`:
```python
EXIT_COMPLETED_UNREPORTED = 7
EXIT_ACCEPTANCE_FAILED = 8
EXIT_TASK_BLOCKED = 9
EXIT_TASK_FAILED = 10
EXIT_GATE_MISMATCH = 13
EXIT_SIGINT = 130
EXIT_SIGTERM = 143
```
Add to `ERROR_EXIT_CODES`:
```python
    "TASK_BLOCKED": EXIT_TASK_BLOCKED,
    "TASK_FAILED": EXIT_TASK_FAILED,
```
Append class to `src/gemdelegate/errors.py`:
```python
class SignalTerminated(BaseException):
    """Raised by gmd's SIGTERM handler to unwind finally blocks cleanly."""

    def __init__(self, signum: int) -> None:
        self.signum = signum
        self.exit_code = 128 + int(signum)
        super().__init__(f"terminated by signal {signum}")
```

In `src/gemdelegate/config.py`, update `McpConfig.task_ttl_s`:
```python
    task_ttl_s: int = 1800
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/test_errors.py tests/unit/test_config.py -q`
Expected: PASS. (If any existing test in `tests/unit/test_config.py` asserts `task_ttl_s == 600`, update that expectation to `1800`.)

- [ ] **Step 5: Commit**

```bash
git add src/gemdelegate/errors.py src/gemdelegate/config.py tests/unit/test_errors.py tests/unit/test_config.py
git commit -m "[5] Add task outcome exit codes, SignalTerminated, and 1800s default task_ttl_s"
```

---

### Task 2: Early `task_id` in `start` and `task` NDJSON Stream Events

**Files:**
- Modify: `src/gemdelegate/output.py:34-65`
- Modify: `src/gemdelegate/runner.py:91-218, 280-470`
- Test: `tests/unit/test_output.py`
- Test: `tests/unit/test_runner.py`

**Interfaces:**
- Consumes: `enqueue_task()` returning `TaskRecord(task_id=...)`.
- Produces in `gemdelegate.output`:
  - `emit_stream_start(*, model: str | None, profile: str, profile_type: str, repo_path: str | None, fmt: str, task_id: str | None = None, stdout: TextIO | None = None) -> None`
  - `emit_stream_task(*, task_id: str, attempt: int, fmt: str, stdout: TextIO | None = None) -> None`
- Produces in `gemdelegate.runner.execute_ask`:
  - `on_start: Callable[[str | None, str, str, str | None, str | None], None] | None = None`
  - `on_task: Callable[[str, int], None] | None = None`

- [ ] **Step 1: Write the failing tests**

Add to `tests/unit/test_output.py`:
```python
import io
import json

from gemdelegate.output import emit_stream_start, emit_stream_task


def test_emit_stream_start_includes_task_id() -> None:
    buf = io.StringIO()
    emit_stream_start(
        model="Neon",
        profile="work",
        profile_type="paid",
        repo_path="/tmp/repo",
        fmt="jsonl",
        task_id="abc12345",
        stdout=buf,
    )
    ev = json.loads(buf.getvalue().strip())
    assert ev["type"] == "start"
    assert ev["task_id"] == "abc12345"

    buf_none = io.StringIO()
    emit_stream_start(
        model="Neon",
        profile="work",
        profile_type="paid",
        repo_path=None,
        fmt="jsonl",
        stdout=buf_none,
    )
    ev_none = json.loads(buf_none.getvalue().strip())
    assert ev_none["task_id"] is None


def test_emit_stream_task_emits_jsonl_event() -> None:
    buf = io.StringIO()
    emit_stream_task(task_id="retry999", attempt=1, fmt="jsonl", stdout=buf)
    ev = json.loads(buf.getvalue().strip())
    assert ev["type"] == "task"
    assert ev["task_id"] == "retry999"
    assert ev["attempt"] == 1
    assert ev["started_at"].endswith("Z")
```

Add to `tests/unit/test_runner.py`:
```python
def test_execute_ask_emits_task_id_in_on_start_and_on_task_for_retries(tmp_path, monkeypatch) -> None:
    from gemdelegate.acceptance import AcceptanceResult
    from gemdelegate.backend import AskResponse, FakeBackend
    from gemdelegate.config import Config, ProfileConfig
    from gemdelegate.runner import execute_ask
    from gemdelegate.task_queue import report_task_done
    import httpx

    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr("gemdelegate.runner.verify_proxy_running", lambda *a, **kw: None)

    cfg = Config(default_profile="work", profiles={"work": ProfileConfig(type="paid", default_model="Neon")})
    cfg.mcp.enabled = True
    cfg.pacing.min_delay_s = 0.0

    started: list[tuple[str | None, str, str, str | None, str | None]] = []
    retry_tasks: list[tuple[str, int]] = []
    acc_calls = {"n": 0}

    def _fake_acceptance(*args, **kwargs):
        acc_calls["n"] += 1
        return AcceptanceResult(passed=(acc_calls["n"] >= 2), commands_run=("pytest",), failure_output="failed")

    monkeypatch.setattr("gemdelegate.runner.run_acceptance_commands", _fake_acceptance)

    class _ReportingBackend(FakeBackend):
        async def ask(self, **kwargs):
            tid = kwargs.get("task_id")
            if tid:
                report_task_done(tid, outcome="completed", summary="ok")
            return AskResponse(response="ok", model="Neon", chat_url="https://gemini.google.com/app/c1")

    res = execute_ask(
        cfg,
        prompt_arg="do work",
        backend=_ReportingBackend(),
        geoip_transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"timezone": {"id": "America/New_York"}, "country_code": "US"})
        ),
        hub_transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True})),
        acceptance=["pytest"],
        acceptance_retries=1,
        on_start=lambda m, p, pt, rp, tid: started.append((m, p, pt, rp, tid)),
        on_task=lambda tid, att: retry_tasks.append((tid, att)),
    )
    assert len(started) == 1
    assert started[0][4] is not None
    assert len(retry_tasks) == 1
    assert retry_tasks[0][1] == 1
    assert retry_tasks[0][0] != started[0][4]
    assert res.task_id == retry_tasks[0][0]
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/test_output.py tests/unit/test_runner.py -k "task_id or stream_task" -q`
Expected: FAIL (`ImportError: cannot import name 'emit_stream_task'` and `TypeError` on `task_id` / `on_task`).

- [ ] **Step 3: Implement changes in `output.py` and `runner.py`**

In `src/gemdelegate/output.py`:
```python
def emit_stream_start(
    *,
    model: str | None,
    profile: str,
    profile_type: str,
    repo_path: str | None,
    fmt: str,
    task_id: str | None = None,
    stdout: TextIO | None = None,
) -> None:
    out = stdout or sys.stdout
    if fmt == "jsonl":
        payload = {
            "type": "start",
            "model": model,
            "profile": profile,
            "profile_type": profile_type,
            "repo_path": repo_path,
            "task_id": task_id,
            "started_at": _utc_now(),
        }
        out.write(json.dumps(payload) + "\n")
        out.flush()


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

In `src/gemdelegate/runner.py`:
- Add `on_start: Callable[[str | None, str, str, str | None, str | None], None] | None` and `on_task: Callable[[str, int], None] | None` to `_TurnContext`.
- Add `attempt: int = 0` parameter to `_run_turn()`.
- Inside `_run_turn()`, immediately after the `if ctx.use_mcp:` block (right before `enforce_pacing(...)`):
  ```python
  if attempt == 0 and ctx.on_start is not None:
      ctx.on_start(
          ctx.model,
          ctx.acquired.name,
          ctx.acquired.profile.type,
          ctx.repo_path,
          task.task_id if task is not None else None,
      )
  elif attempt > 0 and task is not None and ctx.on_task is not None:
      ctx.on_task(task.task_id, attempt)
  ```
- Remove the earlier `if on_start is not None: on_start(...)` call from `execute_ask()`.
- Pass `attempt=attempts` to the retry `_run_turn(...)` call inside the acceptance retry loop.
- Update `cli.py` `_on_start` to accept 5th arg `tid: str | None` and pass `task_id=tid`, and add `_on_task` calling `emit_stream_task(task_id=tid, attempt=att, fmt=fmt)` and pass `on_task=_on_task if stream else None` to `execute_ask()`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/test_output.py tests/unit/test_runner.py tests/unit/test_cli_main.py -q`
Expected: PASS (update any existing test lambdas in `test_runner.py` that passed a 4-arg `on_start` to accept 5 args).

- [ ] **Step 5: Commit**

```bash
git add src/gemdelegate/output.py src/gemdelegate/runner.py src/gemdelegate/cli.py tests/unit/test_output.py tests/unit/test_runner.py
git commit -m "[5] Emit task_id in start NDJSON event and task event on retries"
```

---

### Task 3: Graceful `SIGTERM` / `SIGINT` Task Cleanup in `gmd ask`

**Files:**
- Modify: `src/gemdelegate/runner.py`
- Modify: `src/gemdelegate/cli.py:493-527`
- Test: `tests/unit/test_runner.py`
- Test: `tests/unit/test_cli_main.py`

**Interfaces:**
- Consumes: `SignalTerminated` from `gemdelegate.errors`, `cancel_task` from `gemdelegate.task_queue`.
- Produces: `_signal_guard()` context manager in `gemdelegate.runner`; `main()` exits `143` on `SignalTerminated(SIGTERM)`.

- [ ] **Step 1: Write the failing tests**

Add to `tests/unit/test_runner.py`:
```python
import signal
import threading


def test_signal_terminated_cancels_active_task_and_releases_slot(tmp_path, monkeypatch) -> None:
    from gemdelegate.backend import FakeBackend
    from gemdelegate.config import Config, ProfileConfig
    from gemdelegate.errors import SignalTerminated
    from gemdelegate.locking import active_slot_count
    from gemdelegate.runner import execute_ask
    from gemdelegate.task_queue import get_task
    import httpx

    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr("gemdelegate.runner.verify_proxy_running", lambda *a, **kw: None)

    cfg = Config(default_profile="work", profiles={"work": ProfileConfig(type="paid", default_model="Neon")})
    cfg.mcp.enabled = True
    cfg.pacing.min_delay_s = 0.0
    captured_tid: list[str] = []

    class _InterruptBackend(FakeBackend):
        async def ask(self, **kwargs):
            captured_tid.append(kwargs["task_id"])
            raise SignalTerminated(signal.SIGTERM)

    with pytest.raises(SignalTerminated) as exc_info:
        execute_ask(
            cfg,
            prompt_arg="hello",
            backend=_InterruptBackend(),
            geoip_transport=httpx.MockTransport(
                lambda r: httpx.Response(200, json={"timezone": {"id": "America/New_York"}, "country_code": "US"})
            ),
            hub_transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True})),
        )
    assert exc_info.value.exit_code == 143
    rec = get_task(captured_tid[0])
    assert rec is not None
    assert rec.status == "cancelled"
    assert rec.cancel_reason == "signal"
    assert active_slot_count(tmp_path / "data" / "profiles" / "work", 1) == 0


def test_signal_on_already_reported_task_does_not_mask_exit(tmp_path, monkeypatch) -> None:
    from gemdelegate.backend import FakeBackend
    from gemdelegate.config import Config, ProfileConfig
    from gemdelegate.errors import SignalTerminated
    from gemdelegate.runner import execute_ask
    from gemdelegate.task_queue import report_task_done
    import httpx

    monkeypatch.setenv("GEMDELEGATE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("GEMDELEGATE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GEMDELEGATE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr("gemdelegate.runner.verify_proxy_running", lambda *a, **kw: None)

    cfg = Config(default_profile="work", profiles={"work": ProfileConfig(type="paid", default_model="Neon")})
    cfg.mcp.enabled = True
    cfg.pacing.min_delay_s = 0.0

    class _ReportedThenKilled(FakeBackend):
        async def ask(self, **kwargs):
            report_task_done(kwargs["task_id"], outcome="completed", summary="done")
            raise SignalTerminated(signal.SIGTERM)

    with pytest.raises(SignalTerminated):
        execute_ask(
            cfg,
            prompt_arg="hello",
            backend=_ReportedThenKilled(),
            geoip_transport=httpx.MockTransport(
                lambda r: httpx.Response(200, json={"timezone": {"id": "America/New_York"}, "country_code": "US"})
            ),
            hub_transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True})),
        )


def test_signal_guard_noop_in_worker_thread() -> None:
    from gemdelegate.runner import _signal_guard

    errors: list[BaseException] = []

    def _worker() -> None:
        try:
            with _signal_guard():
                pass
        except BaseException as exc:
            errors.append(exc)

    t = threading.Thread(target=_worker)
    t.start()
    t.join()
    assert errors == []
```

Add to `tests/unit/test_cli_main.py`:
```python
def test_main_exits_143_on_signal_terminated(monkeypatch) -> None:
    import signal
    from gemdelegate import cli
    from gemdelegate.errors import SignalTerminated

    def _boom(*args, **kwargs):
        raise SignalTerminated(signal.SIGTERM)

    monkeypatch.setattr(cli, "app", _boom)
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 143
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/test_runner.py tests/unit/test_cli_main.py -k "signal" -q`
Expected: FAIL (`_signal_guard` missing, task status still `pending`, `main()` doesn't catch `SignalTerminated`).

- [ ] **Step 3: Implement `_signal_guard()`, `_run_turn` cleanup, and `main()` handler**

In `src/gemdelegate/runner.py`:
- Import `contextlib`, `signal`, `threading`, `SignalTerminated` (from `.errors`), `cancel_task` (from `.task_queue`).
- Add `_signal_guard()`:
  ```python
  @contextlib.contextmanager
  def _signal_guard() -> Iterator[None]:
      if threading.current_thread() is not threading.main_thread() or not hasattr(signal, "SIGTERM"):
          yield
          return

      def _handler(signum: int, _frame: object) -> None:
          raise SignalTerminated(signum)

      prev = signal.signal(signal.SIGTERM, _handler)
      try:
          yield
      finally:
          signal.signal(signal.SIGTERM, prev)
  ```
- In `_run_turn()`, wrap `enforce_pacing(...)` + `asyncio.run(...)` with:
  ```python
  try:
      enforce_pacing(ctx.acquired.name, ctx.model, ctx.cfg.pacing, reserve=True)
      ans = asyncio.run(...)
  except (KeyboardInterrupt, SignalTerminated):
      if task is not None:
          with contextlib.suppress(ValueError, OSError):
              cancel_task(task.task_id, reason="signal")
      raise
  except GemdelegateError as exc:
      ...
  ```
- In `execute_ask()`, wrap the `try:` block after `acquired = resolve_and_acquire_profile(...)` in `with _signal_guard():`.
- In `src/gemdelegate/cli.py` `main()`:
  ```python
  except SignalTerminated as exc:
      raise SystemExit(exc.exit_code) from None
  ```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/test_runner.py tests/unit/test_cli_main.py -k "signal" -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/gemdelegate/runner.py src/gemdelegate/cli.py tests/unit/test_runner.py tests/unit/test_cli_main.py
git commit -m "[5] Cancel active MCP task and release lock on SIGTERM/SIGINT"
```

---

### Task 4: Auto-Align Task TTL with `--timeout`, Add `--task-ttl`, and Allow `--continue --chat-url`

**Files:**
- Modify: `src/gemdelegate/runner.py`
- Modify: `src/gemdelegate/cli.py:125-245`
- Test: `tests/unit/test_runner.py`
- Test: `tests/test_continue_session.py`

**Interfaces:**
- Produces in `gemdelegate.runner`:
  - `resolve_task_ttl_s(cfg_ttl_s: int, effective_timeout_s: float, cli_task_ttl_s: int | None = None) -> int`
  - `execute_ask(..., task_ttl_s: int | None = None, ...)`
- Produces in `gemdelegate.cli`: `--task-ttl` option on `gmd ask`; `--continue --chat-url <url>` accepted together.

- [ ] **Step 1: Write the failing tests**

Add to `tests/unit/test_runner.py`:
```python
def test_resolve_task_ttl_s_clamps_to_timeout_plus_60_and_honors_override() -> None:
    from gemdelegate.runner import resolve_task_ttl_s

    assert resolve_task_ttl_s(1800, 300.0) == 1800
    assert resolve_task_ttl_s(1800, 1800.0) == 1860
    assert resolve_task_ttl_s(1800, 2100.2) == 2161
    assert resolve_task_ttl_s(1800, 2100.0, cli_task_ttl_s=900) == 900


@pytest.mark.parametrize("bad_timeout", [0.0, -5.0, float("nan")])
def test_execute_ask_rejects_invalid_timeout(tmp_path, monkeypatch, bad_timeout) -> None:
    from gemdelegate.config import Config, ProfileConfig
    from gemdelegate.errors import GemdelegateError
    from gemdelegate.runner import execute_ask

    cfg = Config(default_profile="work", profiles={"work": ProfileConfig(type="paid")})
    with pytest.raises(GemdelegateError) as exc:
        execute_ask(cfg, prompt_arg="hi", timeout_s=bad_timeout)
    assert exc.value.code == "INVALID_INPUT"


def test_execute_ask_rejects_non_positive_task_ttl(tmp_path, monkeypatch) -> None:
    from gemdelegate.config import Config, ProfileConfig
    from gemdelegate.errors import GemdelegateError
    from gemdelegate.runner import execute_ask

    cfg = Config(default_profile="work", profiles={"work": ProfileConfig(type="paid")})
    with pytest.raises(GemdelegateError) as exc:
        execute_ask(cfg, prompt_arg="hi", task_ttl_s=0)
    assert exc.value.code == "INVALID_INPUT"
```

Add to `tests/test_continue_session.py`:
```python
def test_continue_with_chat_url_skips_mention_and_does_not_require_saved_session(tmp_path, monkeypatch) -> None:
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
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/test_runner.py tests/test_continue_session.py -k "task_ttl or invalid_timeout or continue_with_chat_url" -q`
Expected: FAIL.

- [ ] **Step 3: Implement TTL alignment, validation, `--task-ttl`, and `--continue --chat-url`**

In `src/gemdelegate/runner.py`:
- Add helper:
  ```python
  def resolve_task_ttl_s(
      cfg_ttl_s: int,
      effective_timeout_s: float,
      cli_task_ttl_s: int | None = None,
  ) -> int:
      if cli_task_ttl_s is not None:
          return int(cli_task_ttl_s)
      return max(int(cfg_ttl_s), math.ceil(effective_timeout_s) + 60)
  ```
- Add `task_ttl_s: int` field to `_TurnContext` and pass `ttl_s=ctx.task_ttl_s` to `enqueue_task()`.
- In `execute_ask()`:
  - Add `task_ttl_s: int | None = None`.
  - Remove the `if continue_session and chat_url:` mutual-exclusion error.
  - Validate `timeout_s` (`math.isnan(timeout_s) or timeout_s <= 0`) and `task_ttl_s` (`task_ttl_s <= 0`) raising `GemdelegateError("INVALID_INPUT", ...)`.
  - Compute `effective_timeout = timeout_s if timeout_s is not None else float(cfg.limits.timeout_s)` and `effective_ttl = resolve_task_ttl_s(cfg.mcp.task_ttl_s, effective_timeout, task_ttl_s)`.
  - Update continuation resolution:
    ```python
    if continue_session and chat_url:
        effective_chat_url = chat_url
        is_continuation = True
        include_mention = False
    elif continue_session:
        saved = load_session(acquired.name, prepared.repo_path)
        if saved is None:
            raise GemdelegateError(
                "INVALID_INPUT",
                f"no saved chat session found for profile '{acquired.name}'",
                "run without --continue first to create a saved chat session",
            )
        effective_chat_url = saved.chat_url
        is_continuation = True
        expected_mention = cfg.mcp.app_mention.strip() or "@Gembridge"
        if saved.mentioned_app and saved.mentioned_app.strip().lower() == expected_mention.lower():
            include_mention = False
    ```
- In `src/gemdelegate/cli.py`:
  - Add `task_ttl: Annotated[int | None, typer.Option("--task-ttl", help="Override MCP task TTL in seconds (default: max(config, timeout+60))")] = None` and pass `task_ttl_s=task_ttl` to `execute_ask()`.
  - Update `--continue` help text: `"Continue the last saved chat session (or combine with --chat-url to skip re-sending the MCP app mention)"`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/test_runner.py tests/test_continue_session.py -q`
Expected: PASS. (Update any existing test in `tests/test_continue_session.py` that explicitly asserted `--continue` and `--chat-url` were mutually exclusive.)

- [ ] **Step 5: Commit**

```bash
git add src/gemdelegate/runner.py src/gemdelegate/cli.py tests/unit/test_runner.py tests/test_continue_session.py
git commit -m "[5] Align task TTL with --timeout, add --task-ttl, and allow --continue --chat-url"
```

---

### Task 5: Opt-In `--strict-outcome` Exit Codes (`9` / `10`)

**Files:**
- Modify: `src/gemdelegate/cli.py:35, 68-81, 185-245`
- Test: `tests/unit/test_cli_main.py`

**Interfaces:**
- Consumes: `EXIT_TASK_BLOCKED`, `EXIT_TASK_FAILED` from `gemdelegate.errors`.
- Produces: `--strict-outcome` flag on `gmd ask` exiting `9` on `outcome == "blocked"` and `10` on `outcome == "failed"` after emitting output.

- [ ] **Step 1: Write the failing tests**

Add to `tests/unit/test_cli_main.py`:
```python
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
def test_ask_strict_outcome_exit_codes(monkeypatch, outcome, strict, expected_code) -> None:
    import json
    from typer.testing import CliRunner
    from gemdelegate import cli
    from gemdelegate.config import Config
    from gemdelegate.runner import AskResult

    monkeypatch.setattr(cli, "load_config", lambda: Config())
    monkeypatch.setattr(
        cli,
        "execute_ask",
        lambda *a, **kw: AskResult(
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
    res = CliRunner().invoke(cli.app, args)
    assert res.exit_code == expected_code
    payload = json.loads(res.stdout)
    assert payload["outcome"] == outcome
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/test_cli_main.py -k "strict_outcome" -q`
Expected: FAIL (unrecognized option `--strict-outcome`).

- [ ] **Step 3: Implement `--strict-outcome` in `cli.py`**

In `src/gemdelegate/cli.py`:
- Import `EXIT_TASK_BLOCKED`, `EXIT_TASK_FAILED` from `.errors`.
- Add option to `ask_cmd`:
  ```python
  strict_outcome: Annotated[
      bool,
      typer.Option("--strict-outcome", help="Exit non-zero when MCP report outcome is blocked (9) or failed (10)"),
  ] = False,
  ```
- After `if result.status == "acceptance_failed": raise typer.Exit(code=EXIT_ACCEPTANCE_FAILED)`:
  ```python
  if strict_outcome and result.outcome == "blocked":
      raise typer.Exit(code=EXIT_TASK_BLOCKED)
  if strict_outcome and result.outcome == "failed":
      raise typer.Exit(code=EXIT_TASK_FAILED)
  ```
- Update `app` `help=` string to include `9 task_blocked, 10 task_failed`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/test_cli_main.py -k "strict_outcome" -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/gemdelegate/cli.py tests/unit/test_cli_main.py
git commit -m "[5] Add --strict-outcome exit codes 9 (blocked) and 10 (failed)"
```

---

### Task 6: Offline `gmd models --json` and `"default"` in `gmd profile list --json`

**Files:**
- Modify: `src/gemdelegate/model_match.py`
- Modify: `src/gemdelegate/cli_profile.py:35-47, 105-133`
- Modify: `src/gemdelegate/cli.py`
- Create: `tests/test_models_cli.py`

**Interfaces:**
- Produces in `gemdelegate.model_match`:
  - `discover_models(cfg: Config, *, profile_name: str | None = None, env: Mapping[str, str] | None = None) -> dict[str, Any]`
- Produces in `gemdelegate.cli_profile`: `"default"` column in `PROFILE_COLUMNS` and `"default": name == cfg.default_profile` in `profile_list()`.
- Produces in `gemdelegate.cli`: `gmd models [--profile/-p NAME] [--output/-o FMT] [--json]`.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_models_cli.py`:
```python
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
    assert res_bad.exit_code == 2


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
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_models_cli.py -q`
Expected: FAIL (`No such command 'models'` and `KeyError: 'default'`).

- [ ] **Step 3: Implement `discover_models()`, `models_cmd()`, and `profile_list()` `"default"` field**

In `src/gemdelegate/model_match.py`, import `os`, `from collections.abc import Mapping`, and `from typing import Any`, then add:
```python
def discover_models(
    cfg: Any,
    *,
    profile_name: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build offline model discovery payload from config, env, and built-in defaults."""
    from .errors import GemdelegateError

    environ = env if env is not None else os.environ
    target_name: str | None = None
    target_prof: Any = None
    if profile_name is not None:
        if profile_name not in cfg.profiles:
            raise GemdelegateError(
                "PROFILE_NOT_FOUND",
                f"profile {profile_name!r} does not exist",
                "run `gemdelegate profile list` to see available profiles",
            )
        target_name = profile_name
        target_prof = cfg.profiles[profile_name]
    elif cfg.default_profile and cfg.default_profile in cfg.profiles:
        target_name = cfg.default_profile
        target_prof = cfg.profiles[cfg.default_profile]
    else:
        for pname, prof in cfg.profiles.items():
            if prof.enabled:
                target_name = pname
                target_prof = prof
                break

    env_model = (environ.get("GEMDELEGATE_MODEL") or "").strip()
    if env_model:
        default_raw = env_model
    elif target_prof is not None and target_prof.default_model and target_prof.default_model.strip():
        default_raw = target_prof.default_model.strip()
    elif target_prof is not None and target_prof.type == "free":
        default_raw = DEFAULT_FREE_MODEL
    else:
        default_raw = DEFAULT_FALLBACK_MODEL

    default_candidates = parse_model_candidates(default_raw)
    primary_default = default_candidates[0] if default_candidates else "Neon"

    ordered: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(raw: str | None, source: str) -> None:
        for cand in parse_model_candidates(raw):
            key = cand.casefold()
            if key not in seen:
                seen.add(key)
                ordered.append((cand, source))

    _add(env_model, "env")
    if target_prof is not None:
        _add(target_prof.default_model, "profile")
    for pname, prof in cfg.profiles.items():
        if pname != target_name:
            _add(prof.default_model, "profile")
    _add(DEFAULT_FALLBACK_MODEL, "builtin")
    _add(DEFAULT_FREE_MODEL, "builtin")

    models = [
        {
            "id": mid,
            "name": mid,
            "default": mid.casefold() == primary_default.casefold(),
            "source": src,
        }
        for mid, src in ordered
    ]
    return {
        "profile": target_name,
        "profile_type": target_prof.type if target_prof is not None else None,
        "default_model": primary_default,
        "default_candidates": default_candidates,
        "models": models,
    }
```

In `src/gemdelegate/cli_profile.py`:
- Update `PROFILE_COLUMNS` to insert `"default"` immediately after `"type"`.
- In `profile_list()`, add `"default": name == cfg.default_profile` to each row dict.

In `src/gemdelegate/cli.py`:
- Add `models_cmd`:
  ```python
  @app.command("models")
  def models_cmd(
      profile: Annotated[
          str | None,
          typer.Option("--profile", "-p", help="Profile name to resolve default model for", autocompletion=complete_profiles),
      ] = None,
      output: OutputOpt = None,
      as_json: JsonFlag = False,
      no_color: NoColor = False,
  ) -> None:
      """List configured and built-in Gemini Web model choices (offline)."""
      cfg = load_config()
      payload = discover_models(cfg, profile_name=profile)
      fmt = (output or ("json" if as_json else "table")).lower()
      if fmt == "json":
          print(json.dumps(payload, indent=2))
      else:
          emit_records(payload["models"], fmt, columns=["id", "default", "source"], no_color=is_no_color())
  ```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/test_models_cli.py tests/unit/test_cli.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/gemdelegate/model_match.py src/gemdelegate/cli_profile.py src/gemdelegate/cli.py tests/test_models_cli.py
git commit -m "[5] Add offline `gmd models` command and default flag in `profile list`"
```

---

### Task 7: CLI Help Catalog, Docs, Changelog, and Full Verification Gate

**Files:**
- Modify: `src/gemdelegate/cli_catalog.py`
- Modify: `AGENTS.md`
- Modify: `CHANGELOG.md`

- [ ] **Step 1: Update `src/gemdelegate/cli_catalog.py`**
  - Add `"models"` `HelpMeta` under `panel="Core"`, `safety=("read-only",)`, `key_flags="--profile/-p, --output/-o, --json"`, `examples=("gmd models --json",)`.
  - Update `"ask"` `key_flags` to include `--chat-url`, `--task-ttl`, `--strict-outcome`.
  - Update `Exit codes:` in `contract_gotchas` to include `9=task_blocked | 10=task_failed`.

- [ ] **Step 2: Update `AGENTS.md` and `CHANGELOG.md`**
  - In `AGENTS.md`, mention `models` in the `cli.py` command list and `9/10` in exit codes.
  - Append one line to `CHANGELOG.md` (<=150 chars, non-technical wording, ending with `[5]`):
    `- Add streaming task IDs, signal cleanup, 30-minute TTL alignment, --chat-url --continue, --strict-outcome, and offline model discovery [5]`

- [ ] **Step 3: Run full verification suite**

Run: `make check`
Expected: PASS (`ruff`, `mypy`, `pytest` >=75% cov, and `scripts/verify-cli` including root/group/leaf help budgets).

- [ ] **Step 4: Commit**

```bash
git add src/gemdelegate/cli_catalog.py AGENTS.md CHANGELOG.md
git commit -m "[5] Update CLI help catalog, AGENTS.md, and CHANGELOG.md"
```
