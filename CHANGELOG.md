# Changelog

## Unreleased

- Add exit codes 7 (completed unreported), 8 (acceptance failed), and 13 (gate mismatch) plus updated MCP defaults and selector config.
- Wait for reply stability and send one completion nudge when needed, or return exit code 7 instead of waiting indefinitely (`--no-nudge`).
- Add `--continue` to resume the last saved Gemini chat session per profile and repository.
- Support comma/pipe-separated `--web-model` candidates and fail with exit code 13 if the required mode or model cannot be selected.
- Add `--acceptance` host verification commands with bounded retries (`--acceptance-retries`, `--acceptance-timeout`) and exit code 8 on failure.
- Add `gmd task status` and `gmd task cancel` commands to inspect and cancel queued tasks.
- Expand `gmd doctor` to check MCP config registration, tunnel/funnel reachability, and English Gemini UI language.
- Add streaming task IDs, signal cleanup, 30-minute TTL alignment, --chat-url --continue, --strict-outcome, and offline model discovery [5]
- Harden Gemini Web UI startup (2m load, tab/composer reuse, 1-2s delay), drop pull mode, add Chat mode, 15m progress watchdog, and worker skill [7]
- Drop bundled `gemini-web-worker` skill and `mcp.worker_skill_path`; append remote GemBridge workspace & batch-mode efficiency rule to initial inline prompts, add DOM tool-activity liveness, `chat_url` reload recovery on timeout/transient UI error, early session persistence, and default `--continue` transient retry [9]
- Harden Gemini UI mode toggle and locator clicks against occluded/Wayland `requestAnimationFrame` stability stalls and Angular hydration DOM replacement, and disable background window throttling on managed CDP Chrome launches [11]
- Lock `PlaywrightBackend.ask()` to the session's assigned `chat_url` during polling, nudging, approval handling, stop-button clicks, and timeout reload recovery so switching the browser tab to an older chat never sends nudges or overwrites the saved session
- Fall back to DOM JS `el.click()` in `ensure_ui_mode()` when Playwright `force=True` returns without activating the Task/Chat mode toggle on occluded/Wayland windows, and raise initial prompt composer hydration wait up to 30s
- Track Chrome CDP launch flags hash to warn on stale running browsers (`ensure_cdp_browser`, `browser status`, `doctor`), add post-click JS `el.click()` fallback for send button, model picker, and approval cards, extend `--dump-dom` and compact diagnostics to `GATE_MISMATCH` / `UI_SELECTOR_FAILED`, and add a prompt-free `@pytest.mark.live` UI smoke test (`make live-smoke`)
- Filter Playwright, browser/CDP driver, and host-side `gemdelegate` error noise (including `Call log:` blocks, `INTERNAL_ERROR`/host error envelopes, host tracebacks, and empty `Stderr/output tail:` scaffolding) out of `--continue` retry prompts before sending to Gemini Web, while preserving user instructions, project tracebacks, and task-level error codes
- Replace the long appended workspace and reporting prompt with `@running-gembridge-tasks` and the task ID [24]
- Clarify `--no-nudge` disables only the internal post-turn completion reminder, not `gmd nudge` worker notifications [28]
- Ignore resolved, zero-button, or transient empty approval cards to prevent false-positive profile halts and log card diagnostics on halt [30]
- Replace hardcoded `mcp.workspace_roots` default with live GemBridge `/_local/api/overview` auto-discovery and config drift detection in `execute_ask` and `gmd doctor` [31]
