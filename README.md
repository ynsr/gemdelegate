# gemdelegate (`gmd`)

CLI bridge to Gemini Web (`gemini.google.com`) via a headed, long-lived Chrome/Chromium/Brave browser over loopback CDP (`connect_over_cdp`), paired with [`GemBridge`](https://github.com/mingzi206-gh/GemBridge) Local MCP Hub execution (`gmd mcp-stdio`, Browser-UI inline prompt + `report_task_progress` & `report_task_done`).

> **Disclaimer:** No browser or protocol design makes Google account flags or rate limits impossible. `gemdelegate` enforces deterministic pacing, proxy/GeoIP/country pinning, identity verification, and fail-closed halts so human review is requested instead of retrying blindly.

## Install

```bash
./install.sh     # uv tool install --editable . + shell completions + cli-hub register (idempotent)
./uninstall.sh   # reverses install.sh
```

Dev setup: `uv sync`, then `make check` (`ruff`, `mypy`, `pytest --cov >= 75%`, `scripts/verify-cli`). All automated tests run offline with mocked browser and HTTP transports.

## Quick Start

```bash
gmd profile add work --type paid               # create a profile
gmd login --profile work --expected-email side@example.com  # human signs in via headed browser
gmd doctor                                     # check deps, browser, proxy, GeoIP, auth, GemBridge hub
gmd ask --repo ~/projects/app 'Explain diff'   # send inline prompt to @Gembridge, report via MCP
gmd ask --continue --repo ~/projects/app 'Next' # continue last saved chat for (profile, repo)
gmd ask --prompt-file prompt.txt --output json # read prompt from file, emit JSON (untrusted=true)
gmd task status --json                         # inspect queued and recent MCP tasks
gmd browser status --json                      # inspect running long-lived CDP browser processes (CPU%, idle age)
gmd browser reap --json                        # safely reap orphaned or idle-expired profile browsers
gmd browser stop --profile work                # stop long-lived browser for a profile
gmd browser stop --all                         # stop long-lived browsers for all profiles
gmd status --json                              # inspect proxy, timezone, auth, and slot status
```

## Commands

- `ask` — Send the full prompt inline via Browser UI to `@Gembridge` (with remote GemBridge workspace & batch-mode efficiency rule on initial turns, 1–2s pre-submit delay, 2h sliding inactivity watchdog with streaming/DOM tool-activity liveness, in-process tab-loss recovery, `chat_url` reload fallback on timeout/UI error, and `--continue` / `--resume-task-id` watch-first resume) and collect structured completion via `gmd__report_task_done` (or `--allow-dom-fallback` on MCP hub failure). Flags: `--file`/`-f`/`--prompt-file`, `--repo`/`--repo-path`, `--profile`/`-p`, `--model`/`-m`/`--web-model` (accepts comma/pipe-separated candidates and enforces mode/model gates), `--mode` (`task|chat`, default `task`), `--chat-url`, `--continue` (reuse last saved chat per profile and repo), `--resume-task-id` (resume watching an existing MCP task ID), `--headed`/`--headless`, `--allow-dom-fallback`, `--approval-mode` (`always_allow|allow_once|manual`), `--no-nudge` (disable only the internal post-turn `report_task_done` reminder, not `gmd nudge`), `--acceptance` (repeatable host command), `--acceptance-retries`, `--acceptance-timeout`, `--stream`, `--dump-dom <dir>` (on `UI_SELECTOR_FAILED`, write sanitized DOM HTML, files `0600`, dir `0700`), `--output`/`-o`, `--json`.
- `mcp-stdio` — Run the stdlib-only JSON-RPC 2.0 stdio MCP server (`report_task_progress`, `report_task_done`) for `GemBridge` Local MCP Hub.
- `task` — Inspect and cancel queued MCP tasks (`status [TASK_ID]`, `cancel <TASK_ID> --reason ...`).
- `browser` — Inspect, reap, and stop long-lived profile browser processes (`status`, `reap`, `stop`). Manual fallback to confirm a spinning Chrome PID: `gmd browser status --json` or sample fields 14–15 (`utime+stime`) of `/proc/<pid>/stat`, then run `gmd browser stop --profile <name>` or `gmd browser stop --all`.
- `login` — Open a standalone headed browser (no CDP flags) to sign in and record the profile identity marker (`--profile`/`-p`, `--expected-email`, `--proxy`, `--timezone`, `--timeout`).
- `status` — Inspect proxy, timezone, auth, and slot status (`--profile`/`-p`, `--output`/`-o`, `--json`).
- `inspect-dom` — Read-only selector calibration (headed CDP, 0 prompts): reports configured selectors, matches, ranked semantic candidates, and a proposed `[selectors]` snippet (`--profile`/`-p`, `--json`, `--dump-dom <dir>`, `--write-config` merges into `config.toml` atomically; comments in `config.toml` are not preserved).
- `doctor` — Run environment, GeoIP/country, auth, `gembridge_hub`, `workspace_roots`, `mcp_registration`, `tunnel_funnel`, and `gemini_language` health checks (`status: ok|missing`).
- `setup` — Register `gmd mcp-stdio` in Antigravity `mcp_config.json` and probe GemBridge `/health`.
- `schema` — Emit JSON Schema for config and result types.
- `profile` — Manage profiles (`add`, `list`, `show`, `update`, `use`, `rotate`, `resume`, `remove`).
- `completions` — Generate shell completion scripts (`show bash|zsh|fish`).

## Configuration & Guides

Config lives at `GEMDELEGATE_CONFIG_DIR/config.toml` (defaults to platformdirs user config dir):

- `[proxy]` — Proxy URL (`socks5://...`), `timezone`, `timezone_mode`, `expected_country` (2-letter ISO code), `geoip_urls`.
- `[browser]` — `headed_default = true`, `keep_alive = true`, `webrtc_js_patch = false`, `idle_stop_s = 300` (`0` disables idle auto-stop), `idle_cpu_watchdog_pct = 80.0`, `idle_cpu_watchdog_s = 90` (stop idle browser if CPU exceeds threshold continuously while `active_slots == 0`). CDP automation passes `--disable-extensions` (standalone `login` keeps extensions enabled).
- `[pacing]` — Deterministic fixed spacing: `min_delay_s = 5.0`, `daily_cap = 50`, `model_cooldown_s = 0.0`, `wait_for_delay = true` (no random jitter).
- `[limits]` — `timeout_s = 7200` (2h sliding inactivity watchdog), `page_load_timeout_s = 120` (2m Web UI load timeout), `max_task_duration_s = 0` (optional hard ceiling), `transient_retries = 1` (automatic `--continue` retries on transient UI error / inactivity timeout), `lock_wait_s = 180`, `poll_interval_ms = 150`, `settle_ms = 2500`, `login_timeout_s = 600`, `pace_after_click_s = 2.0`, `submit_delay_min_s = 1.0`, `submit_delay_max_s = 2.0`, `default_mode = "task"` (`"task"` | `"chat"`), `typing_mode = "insert"` (`"typed"` is optional, off by default, unverified with no ToS-safety claim, and never used in Developer/MCP mode).
- `[mcp]` — `enabled = true`, `app_mention = "@Gembridge"`, `gembridge_health_url = "http://127.0.0.1:8787/health"`, `task_ttl_s = 7200` (slides on progress/DOM activity), `nudge_enabled = true` (internal post-turn `report_task_done` reminder; unrelated to `gmd nudge`), `nudge_wait_s = 30.0`, `acceptance_timeout_s = 120.0`, `acceptance_retries = 1`, `tunnel_url = ""`, `[mcp.workspace_roots]` (defaults to `{}` and auto-discovers `workspace_root` / `extra_roots` from GemBridge's live overview endpoint, warning and syncing on drift when explicitly configured).
- `[approvals]` — `default_mode = "always_allow"`, `allowed_apps = ["Gembridge"]`, `max_auto_approvals_per_ask = 25`, `max_same_tool_always_repeats = 2`, `click_delay_ms = 2500`, `manual_timeout_s = 120.0`, `[approvals.per_tool]`.

Guides:
- [docs/tunnels.md](docs/tunnels.md) — Public HTTPS ingress options (Tailscale Funnel, Cloudflare Tunnel, ngrok, VPS reverse proxy, private VPN & port-forward caveats).
- [docs/mcp-hub-setup.md](docs/mcp-hub-setup.md) — Registering `gmd mcp-stdio` in `GemBridge` `/ui`, workspace roots, `[approvals]`, and the M7 Supervised Live Test Protocol.
- [docs/timeouts.md](docs/timeouts.md) — Complete reference table of all configurable and internal timeouts, watchdogs, TTLs, and delays across the codebase.

## Contract

- stdout carries data only; logs, prompts, and errors go to stderr.
- Output formats: `--output text|markdown|json|csv|tsv` (`--json` alias for JSON). Responses carry `untrusted: true`.
- Help modes: `-h`/`--help` prints plain-text agent help; `-hc`/`--help-compact` prints Rich compact help; `--help-json` emits JSON. Override with `GEMDELEGATE_HELP=full|compact`.
- Exit codes: `0` success · `1` error · `2` usage/config · `3` network/proxy · `4` partial · `5` `NEEDS_HUMAN` · `6` `RATE_LIMITED` · `7` `COMPLETED_UNREPORTED` · `8` `ACCEPTANCE_FAILED` · `13` `GATE_MISMATCH`. Never auto-switch profiles on exit `5` or `6`.
- `NO_COLOR`, `TERM=dumb`, and `--no-color` suppress styling.
