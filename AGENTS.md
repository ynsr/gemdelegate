# Commands, architecture, and module map for AI agents working on gemdelegate.

Primary audience: Humans — colorful Rich compact help and readable responses by default, with --json/--help-json for agents.

## Build / test / run

```bash
env -u http_proxy -u https_proxy -u all_proxy -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY uv sync
make check     # ruff + mypy + pytest (>=75% cov) + scripts/verify-cli (probe: "profile list"; destructive: "profile remove demo")
uv run pytest -q
```

All default tests pass offline — Playwright and HTTP are mocked; live tests are marked `@pytest.mark.live`.

## Architecture

1. `cli.py` — Typer root app (`ask`, `models`, `login`, `status`, `inspect-dom`, `doctor`, `schema`, `mcp-stdio`, `setup`, `profile`, `browser`, `task`, `completions`) and `main()` console entry with structured stderr error handling and exit codes `0/1/2/3/4/5/6/7/8/9/10/13` (`5=NEEDS_HUMAN`, `6=RATE_LIMITED`, `9=TASK_BLOCKED`, `10=TASK_FAILED`).
2. `cli_profile.py` & `cli_browser.py` — `profile` (`add`, `list`, `show`, `update`, `use`, `rotate`, `resume`, `remove`) and `browser` (`status`, `stop`) subcommand groups.
3. `cli_catalog.py` & `cli_help.py` — Command metadata catalog, plain-text `full` help, Rich `compact` help, and `--help-json` rendering.
4. `config.py` — Pydantic v2 config & profile models (`ProxyConfig`, `BrowserConfig`, `PacingConfig`, `LimitsConfig`, `McpConfig`, `ApprovalsConfig`, `SelectorsConfig`) under `GEMDELEGATE_CONFIG_DIR`.
5. `backend.py`, `browser_cdp.py`, `selectors.py` & `dom_extract.py` — Long-lived single-tab Chrome/Chromium/Brave subprocess + Playwright CDP attach (`connect_over_cdp`), DOM selectors, and stdlib HTML-to-Markdown response extraction.
6. `runner.py`, `prompt.py` & `retry_context.py` — Prompt loading/repo context assembly, `--continue` host/Playwright error sanitization, Browser-UI inline MCP delivery (Task/Chat mode) vs `--allow-dom-fallback` orchestration, and pool slot acquisition.
7. `task_queue.py` & `mcp_stdio.py` — Atomic per-task JSON queue (15m sliding TTL, workspace root mapping, inline prompt assembly, GemBridge health probe) and stdlib JSON-RPC 2.0 `stdio` MCP server (`report_task_progress`, `report_task_done`).
8. `approvals.py` & `safety.py` — Fail-closed MCP approval card policy engine + JSONL audit log, identity markers (`.identity.json`), persistent halts (`.halted.json`), and manual rotation audit log.
9. `pacing.py`, `pool.py` & `locking.py` — Deterministic fixed pacing (`min_delay_s`, `daily_cap`, `model_cooldown_s`, no jitter), profile pool selection, and file-backed concurrency/browser locks.
10. `dom_inspect.py` & `inspect_runner.py` — `gmd inspect-dom` (read-only, headed CDP, 0 prompts; identity verified before DOM read) and `ask --dump-dom`: HTML sanitizer, semantic selector ranking (reject nth-child/#id/`_ngcontent`), `[selectors]` TOML renderer, atomic `--write-config` merge, 0600/0700 dump helper.
11. `proxy.py`, `timezone.py`, `login.py`, `doctor.py`, `output.py` & `errors.py` — Proxy normalization, GeoIP timezone + `expected_country` verification, standalone headed login, health checks (`status: ok|missing`), output formatting, and exit-code mapping.

## Conventions

- stdout carries data only; logs, prompts, and errors go to stderr.
- Delete superseded code instead of deprecating; keep every command within the documented exit codes and never accept secrets in CLI flags.
- **Calling agents MUST NEVER switch profiles on `RATE_LIMITED` (exit 6) or `NEEDS_HUMAN` (exit 5).** Stop and report to the human instead.
- Dialog handling is fail-closed (`UNKNOWN_DIALOG`/`TOS_REQUIRED` → halt profile, exit 5). If a new benign Gemini modal appears, capture its exact text/buttons and add it as an explicit `KnownDismissDialog` fixture in `backend.py` with a matching unit test in `tests/test_pacing_and_dialogs.py` — never add generic dismiss heuristics.

## CLI Help Contract

- `-h` / `--help` prints the plain-text agent-friendly `full` man-page; `-hc` / `--help-compact` (or `--help --compact`) prints the user-friendly `compact` help. Also support `--help-json` at root and subcommands. Override default mode with `GEMDELEGATE_HELP=full|compact`.
- Strict `full` section order (recursive & root-deduped): root (`NAME:` + `USAGE:` → `WORKFLOWS` → `COMMANDS` → `CONTRACT & GOTCHAS` with inline recovery hints in `Exit codes:`), group at any depth (`NAME:` + `USAGE:` → `SUBCOMMANDS` with child groups as 2-line stubs), leaf at any depth (`NAME:` + `USAGE:` → `SAFETY:` [`idempotent` for safe-to-retry mutations] [+ `| CONSTRAINTS:`] → optional `INPUT:` [required on JSON/YAML/DSL inputs, plus `field_discovery` / `schema` subcommand for dynamic values] → optional `OUTPUT:` → optional `ENV:` → `ARGUMENTS`/`OPTIONS` excluding `-h/--help` and root global flags → `EXAMPLES:`). Omit duplicated root `EXIT CODES:` on groups/leaves unless command-specific.
- One block per command: every direct subcommand gets its own entry in root `COMMANDS` / group `SUBCOMMANDS`, generated from the command tree/metadata (never hand-written, never merged as `a / b`, never omitted); root `COMMANDS` enforced by `scripts/verify-cli` check `1e`, group `SUBCOMMANDS` by generation/unit tests.
- Line/char budgets: root ≤120 lines / ≤12,000 chars, group ≤80 lines / ≤6,500 chars, leaf ≤55 lines / ≤4,500 chars. Any change adding/modifying commands, flags, workflows, or constraints MUST update `cli_help` metadata with sanitized examples and pass `pytest` + `scripts/verify-cli`.

## AI Rules Architecture

- `.agents/rules/` holds relative symlinks to nested `AGENTS.md` guides (single sources of truth).
- Scoped guides carry `trigger: glob` + `globs:` frontmatter; every nested `AGENTS.md` (except root index and `vendored/`) needs a matching symlink plus ≤12,000 chars per file including root — enforced by `tests/test_ai_rules.py` (skips until the first nested scope lands).
