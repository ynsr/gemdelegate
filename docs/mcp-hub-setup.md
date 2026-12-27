# GemBridge Local MCP Hub Setup & M7 Supervised Live Test Protocol

`gemdelegate` (`gmd`) integrates with [`GemBridge`](https://github.com/mingzi206-gh/GemBridge) using Browser-UI inline prompt delivery:

1. `gmd ask` registers a task in the local task queue (`state_dir()/tasks/<task_id>.json`) and sends the full prompt (plus `@Gembridge`, optional mapped `Workspace:` hint, and `@running-gembridge-tasks task_id="<task_id>"` footer) directly in Gemini Web.
2. Gemini Web invokes `GemBridge` over OAuth 2.1 + public HTTPS (see [tunnels.md](tunnels.md)).
3. `GemBridge`'s Local MCP Hub (**Direct** mode) bridges `gmd mcp-stdio` as server `gmd`, exposing `gmd__report_task_progress` and `gmd__report_task_done`.
4. `gmd` handles `@Gembridge` approval cards (M5b), slides the 15-minute inactivity timeout on `report_task_progress` heartbeats or DOM activity, receives the structured completion report from `report_task_done` (or falls back to DOM settle if unreported), and emits the result (`untrusted=true`).

---

## 1. Register `gmd mcp-stdio` in GemBridge (`/ui`)

1. Register `"gmd"` in Antigravity's `~/.gemini/config/mcp_config.json` (also run automatically by `./install.sh`):
   ```bash
   gmd setup
   ```
   *(Idempotent: preserves existing servers and sets `"disabled": true` by default so Antigravity does not spawn `gmd mcp-stdio`, while GemBridge's **Scan local MCPs** still discovers it. Pass `--enable-in-antigravity` to set `"disabled": false`.)*
2. Start `GemBridge` locally and confirm its health endpoint responds:
   ```bash
   curl -fsS http://127.0.0.1:8787/health
   ```
3. Open the `GemBridge` Web UI in your browser:
   ```text
   http://127.0.0.1:8787/ui
   ```
4. Navigate to **Local MCP Hub** → click **Scan local MCPs** → import `gmd` in **Direct** mode (so Gemini sees tools directly as `gmd__report_task_progress` and `gmd__report_task_done`).
5. Save/reload the hub and verify the two tools appear:
   - `gmd__report_task_progress` (`readOnlyHint=false`, `destructiveHint=false`, `idempotentHint=true`, `openWorldHint=false`)
   - `gmd__report_task_done` (`readOnlyHint=false`, `destructiveHint=false`, `idempotentHint=true`, `openWorldHint=false`)
6. In Gemini Web (`@Gembridge` connected app settings), click **Sync schema**.
7. Ensure the `@running-gembridge-tasks` skill is installed and available in Gemini Web. Because `gmd ask` no longer inlines verbose reporting instructions, every prompt relies on `@running-gembridge-tasks task_id="<task_id>"` to read the `task_id` parameter and report progress/completion via `gmd__report_task_progress` and `gmd__report_task_done`.

---

## 2. Workspace Root Mapping

By default, `[mcp.workspace_roots]` is empty (`{}`), and `gemdelegate` auto-discovers `workspace_root` and `extra_roots` from GemBridge's local overview endpoint (`/_local/api/overview`, derived from `gembridge_health_url`).

If you also configure `[mcp.workspace_roots]` explicitly in `config.toml` (for example, as an offline fallback), `gmd doctor` and `gmd ask` validate it against GemBridge's live mounts and warn on drift (using GemBridge's live roots when available):

```toml
[mcp]
enabled = true
app_mention = "@Gembridge"
gembridge_health_url = "http://127.0.0.1:8787/health"
task_ttl_s = 7200

# Optional explicit fallback (leave empty to auto-discover from GemBridge):
[mcp.workspace_roots]
"" = "~"
"@extra" = "/path/to/extra-mount"
```

When you run `gmd ask --repo <path> "..."`, `map_repo_to_gembridge_path()` matches the deepest root first:
- `~/projects/my-repo` (with primary root `~`) -> `projects/my-repo`
- `/path/to/extra-mount/sandbox` (with extra mount `@extra`) -> `@extra/sandbox`
- Paths outside known roots fall back to the resolved path string.

---

## 3. Approval Card Policy (`[approvals]`)

Gemini Web displays confirmation cards before calling MCP tools. `gemdelegate` parses the card app name, tool name, and buttons (`approvals.py`) and enforces a fail-closed policy:

```toml
[approvals]
default_mode = "always_allow"
allowed_apps = ["Gembridge"]
max_auto_approvals_per_ask = 25
max_same_tool_always_repeats = 2
click_delay_ms = 2500
manual_timeout_s = 120.0

[approvals.per_tool]
# Optional per-tool overrides: "always_allow" | "allow_once" | "manual"
# "gmd__report_task_done" = "always_allow"
```

Per-invocation override via CLI:

```bash
gmd ask --repo ~/projects/demo --approval-mode manual "Inspect README.md"
```

Fail-closed guarantees:
- Cards from any app not in `allowed_apps` (e.g., foreign/spoofed app names) halt immediately with `UNRECOGNIZED_CARD` (exit `5`).
- Negative/ambiguous button labels (e.g., `Don't allow`, missing or duplicate target buttons) halt immediately with `UNRECOGNIZED_CARD` (exit `5`).
- More than `max_same_tool_always_repeats` (default `2`) `Always allow` clicks for the same tool in one `ask` halts as a UI loop (`UNRECOGNIZED_CARD`, exit `5`).
- Every decision is appended to `state_dir()/approvals_audit.jsonl`.
- `--allow-dom-fallback` ONLY falls back to direct DOM mode when `GemBridge` is unreachable (`MCP_UNAVAILABLE`). It NEVER triggers on `NEEDS_HUMAN`, `RATE_LIMITED`, `ACCOUNT_MISMATCH`, `UNRECOGNIZED_CARD`, or `PROFILE_HALTED`.

---

## 4. M7 Supervised Live Test Protocol

The M7 live protocol validates end-to-end behavior against real `gemini.google.com` + `GemBridge` under strict human supervision.

### Mandatory Guardrails

- **Daily live-prompt budget:** **10 prompts maximum per UTC day** across all M7 tests (set `[pacing] daily_cap = 10` during M7).
- **Dev side account only:** Use a dedicated side account, never a personal/primary Google account. Add your primary account's SHA-256 email hash to `forbidden_emails_sha256` in `config.toml`.
- **Human performs all logins:** Run `gmd login --profile <name> --expected-email <side-email>` manually and sign in interactively in the headed browser window.
- **Stop on exit `5` or `6`:** On `NEEDS_HUMAN` (exit `5`) or `RATE_LIMITED` (exit `6`), STOP immediately. Never auto-switch profiles (`gmd profile rotate` is manual-only after resolving the cause, and halted profiles require `gmd profile resume <name>`).

### Pre-Flight (Offline / Local Checks)

1. Confirm `GemBridge` health and public HTTPS tunnel (see [tunnels.md](tunnels.md)).
2. Verify local diagnostics pass:
   ```bash
   gmd doctor --json
   gmd status --profile <dev-profile> --json
   ```
   Confirm `proxy`, `timezone`, `auth`, and `gembridge_hub` all report `ok: true`; `gmd doctor --json` surfaces the pinned `expected_country` in the `timezone` check detail (`country=<CC>`) and fails with `COUNTRY_MISMATCH` on drift.

### Selector Calibration (when Gemini UI changes)

If `gmd ask` fails with `UI_SELECTOR_FAILED`, calibrate without sending any prompt:

```bash
gmd inspect-dom --profile <dev-profile> --dump-dom ~/gmd-dumps   # read-only, headed, 0 prompts
gmd inspect-dom --profile <dev-profile> --write-config           # merge proposed [selectors] into config.toml
```

Review the per-field report (`task_mode_button`, `composer`, `send_button`, `model_picker_button`, `account_identity`) before using `--write-config`. Dumps are sanitized (emails, tokens, `jslog`, `_ngcontent-*`, chat titles removed) but still review before sharing. Use `gmd ask --dump-dom <dir>` to capture the DOM automatically on selector failure.

### Test Cases

#### T3 — Approval Cards (`always_allow`, `manual`, fail-closed)
1. Run a read-only prompt with `--approval-mode manual`:
   ```bash
   gmd ask --profile <dev-profile> --repo ~/projects/gemdelegate --approval-mode manual "List top-level files using Gembridge."
   ```
   - **Pass criteria:** Browser stays visible and waits on the approval card; human clicks allow; task completes; `state_dir()/approvals_audit.jsonl` logs `wait_manual`.
2. Run a second prompt with default `--approval-mode always_allow`:
   ```bash
   gmd ask --profile <dev-profile> --repo ~/projects/gemdelegate --approval-mode always_allow --json "Read pyproject.toml version using Gembridge."
   ```
   - **Pass criteria:** Card is clicked automatically after `click_delay_ms`, `approvals_audit.jsonl` records `click_always` for `Gembridge`, and `result.status == "ok"`.

#### T6 — Workspace Mapping & `report_task_done`
1. Run a normal workspace task under `~/dev` (`@dev`) to verify workspace mapping and `report_task_done`:
   ```bash
   gmd ask --profile <dev-profile> --repo ~/dev/<test-repo> --json "Summarize the README in 2 bullets and report via report_task_done."
   ```
   - **Pass criteria:** JSON output contains `status: "ok"`, `outcome: "completed"`, non-empty `task_id`, `summary`, and `untrusted: true`. Re-reporting the same `task_id` via `report_task_done` is rejected (single-use completion).

#### T7 — Signed-In Account DOM Verification
1. Verify normal signed-in run passes `verify_account_identity` (`.identity.json` matches DOM email).
2. Sign out or switch accounts manually in the headed browser, then run `gmd ask --profile <dev-profile> "Ping"`.
   - **Pass criteria:** Fails closed with `ACCOUNT_MISMATCH` (exit `5`), creates `.halted.json`, and stops browser execution. Re-authenticate manually with `gmd login` and clear halt with `gmd profile resume <dev-profile>`.

#### T8 — WebRTC Leak Test
1. Keep `[browser] headed_default = true` and `webrtc_js_patch = false` (relying on `--force-webrtc-ip-handling-policy=disable_non_proxied_udp`, `--enforce-webrtc-ip-permission-check`, and `Default/Preferences` `webrtc.*`).
2. With the headed CDP browser open over the configured proxy, open a WebRTC leak check page in a separate tab (or inspect `RTCPeerConnection` candidates via DevTools) while keeping Gemini prompts within budget.
   - **Pass criteria:** Zero non-proxied local LAN or real public IP candidates are exposed.
   - If any local/real IP candidate leaks, set `[browser] webrtc_js_patch = true` in `config.toml`, restart with `gmd browser stop --profile <dev-profile>`, and re-verify.

#### T9 — Brave Fingerprint Stability (If Using Brave)
1. If `browser_binary` resolves to Brave (`gmd doctor` emits `brave_fingerprint` advisory):
   - Launch via `gmd ask` (or `gmd status`), record canvas/WebGL fingerprint hash in the headed browser, then run `gmd browser stop --profile <dev-profile>` and relaunch.
   - **Pass criteria:** Fingerprint remains consistent across browser restarts (no per-session randomization). If hashes change between runs, set Brave Shields fingerprinting protection to **Standard** or **Off** specifically for `gemini.google.com`.
