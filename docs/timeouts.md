# Timeouts, Watchdogs & Delays Reference

This document lists every configurable and hardcoded timeout, watchdog, TTL, and delay in `gemdelegate` (`src/gemdelegate/`), along with a plain-language description of what each one controls.

## Configurable Timeouts, Watchdogs & Delays

These values live in `config.toml` (some can also be overridden per invocation via CLI flags).

| Setting / CLI Flag | Default | Source | Plain-Language Description |
| :--- | :--- | :--- | :--- |
| `[limits].timeout_s` / `gmd ask --timeout` | `7200s` (2h) | `config.py:130`, `cli.py:181`, `backend.py:1067` | Sliding inactivity watchdog while waiting for Gemini to finish a task. Resets whenever new response text, DOM activity fingerprint changes, an approval card, or an MCP progress report arrives (and on the first post-nudge busy tick). A stuck `busy`/stop indicator without progress still times out after `timeout_s`, while keeping the MCP task TTL alive via `on_dom_activity()`. |
| `[limits].page_load_timeout_s` | `120s` (2m) | `config.py:131`, `backend.py:944`, `inspect_runner.py:127` | Maximum time allowed for `gemini.google.com` page navigation (`page.goto`) and the overall pre-submit warm-up budget (identity, composer, Task mode toggle, model picker, and thinking-level hydration waits, plus any fast-failing reloads). |
| `[limits].max_task_duration_s` | `0s` (disabled) | `config.py:132`, `backend.py:1066` | Optional hard wall-clock ceiling for a single `ask` turn, regardless of ongoing activity. `0` disables the hard cap. |
| `[limits].lock_wait_s` | `180s` (3m) | `config.py:133`, `pool.py:61`, `locking.py:81` | Maximum time `gmd ask` waits to acquire a concurrency slot on a busy profile before failing with `PROFILE_BUSY`. |
| `[limits].poll_interval_ms` | `150ms` | `config.py:134`, `backend.py:1144`, `approvals.py:279` | How often the response loop checks the DOM for new output, approval cards, and MCP completion reports. |
| `[limits].settle_ms` | `2500ms` (2.5s) | `config.py:135`, `backend.py:1256` | In direct DOM mode (without MCP polling), how long the response text must remain unchanged after generation stops before being treated as final. |
| `[limits].login_timeout_s` / `gmd login --timeout` | `600s` (10m) | `config.py:136`, `cli.py:345`, `browser_cdp.py:639` | Maximum time the standalone headed login browser stays open waiting for the user to finish signing in and close the window. |
| `[limits].pace_after_click_s` | `2.0s` | `config.py:137`, `backend.py:360`, `dom_extract.py:620` | Fixed pause inserted after UI clicks (mode toggle, model picker, composer, send) to avoid rapid bot-like interaction bursts. |
| `[limits].submit_delay_min_s` / `submit_delay_max_s` | `1.0s` – `2.0s` | `config.py:138-139`, `backend.py:342` | Pause window after inserting the prompt into the composer and before clicking Send. |
| `[limits].type_delay_ms` | `45ms` | `config.py:141`, `backend.py:425` | Delay per keystroke when `typing_mode = "typed"` is explicitly enabled (unused in default `"insert"` / MCP mode). |
| `[mcp].task_ttl_s` / `gmd ask --task-ttl` | `7200s` (2h) | `config.py:200`, `cli.py:184`, `runner.py:135`, `task_queue.py:169` | Sliding expiration window for a queued MCP task; defaults to `max(config, ceil(timeout_s) + 60)` and extends on every progress or DOM activity update. |
| `gmd ask --no-nudge` | `false` (nudge enabled) | `cli.py:214`, `runner.py:289` | Disable only the internal post-turn `gmd__report_task_done` completion reminder; does not affect `gmd nudge` worker notifications. Unreported turns still end as `completed_unreported` (exit 7). |
| `[mcp].nudge_wait_s` | `30.0s` | `config.py:205`, `runner.py:236`, `backend.py:1212, 1284` | Initial idle grace window after sending the internal post-turn completion reminder prompt (asking Gemini to call `gmd__report_task_done`; disabled by `gmd ask --no-nudge` or `[mcp].nudge_enabled = false`, separate from `gmd nudge` worker notifications) when Gemini ends a turn without reporting (and post-idle fallback window if post-nudge activity stops with no text or report). If Gemini remains idle, returns `completed_unreported` after this window; while Gemini shows post-nudge activity (generating, tool/DOM activity, approval card, or progress), the normal `[limits].timeout_s` sliding inactivity watchdog applies (bounded by `max_task_duration_s`). |
| `[mcp].acceptance_timeout_s` / `gmd ask --acceptance-timeout` | `120.0s` (2m) | `config.py:206`, `cli.py:220`, `acceptance.py:64` | Maximum execution time for each host `--acceptance` verification command before it is killed with exit code `124`. |
| `[approvals].click_delay_ms` | `2500ms` (2.5s) | `config.py:251`, `approvals.py:348` | Fixed pause before auto-clicking an allowlisted MCP approval card button ("Always allow" / "Allow once"). |
| `[approvals].manual_timeout_s` | `120.0s` (2m) | `config.py:252`, `approvals.py:327` | Maximum time to wait for a human to manually approve or dismiss an MCP approval card when `approval_mode = "manual"`. |
| `[proxy].connect_timeout_s` | `3.0s` | `config.py:55`, `proxy.py:88`, `timezone.py:172` | TCP connect timeout when verifying that the local SOCKS5/HTTP proxy is reachable. Also floors the GeoIP HTTP timeout (`max(connect_timeout_s, 5.0)`). |
| `[proxy].tz_check_interval_s` | `900s` (15m) | `config.py:58`, `timezone.py:160` | Cache TTL for the proxy GeoIP timezone/country lookup before re-querying the GeoIP endpoint. |
| `[browser].idle_stop_s` | `300s` (5m) | `config.py:87`, `browser_reaper.py:318` | How long a long-lived `keep_alive` browser can sit idle with zero active slots before the background reaper automatically stops it. `0` disables idle auto-stop. |
| `[browser].idle_cpu_watchdog_s` | `90s` | `config.py:89`, `browser_reaper.py:515` | How long an idle browser must continuously stay at or above `idle_cpu_watchdog_pct` (default `80%`) before the reaper stops it as a runaway CPU spinner. |
| `[pacing].min_delay_s` | `5.0s` | `config.py:108`, `pacing.py:92` | Minimum fixed gap enforced between consecutive prompts on the same profile. |
| `[pacing].model_cooldown_s` | `0.0s` (disabled) | `config.py:110`, `pacing.py:98` | Optional minimum fixed cooldown between consecutive uses of the same model on a profile. |
| `rotation_warn_window_s` | `900s` (15m) | `config.py:326`, `safety.py:245` | Lookback window used to warn if another profile was recently halted before manually rotating to a different profile. |

---

## Internal / Hardcoded Timeouts & Waits

These are internal bounds used for DOM hydration, resilient clicking, browser process control, file locks, and diagnostics.

### Page Load, Warm-Up & Identity Hydration

| Constant / Parameter | Value | Source | Plain-Language Description |
| :--- | :--- | :--- | :--- |
| `_wait_for_page_identity` timeout | Remaining `page_load_timeout_s` budget (default up to `120s`; standalone default `15.0s`) | `backend.py:627, 972`, `inspect_runner.py:137` | How long to poll for the signed-in Google account email during cold Angular hydration before treating it as missing. Fails immediately on wrong/forbidden accounts or sign-in redirects. |
| `_wait_for_page_identity` poll interval | `0.25s` | `backend.py:628` | Sleep interval between account-email DOM checks during cold hydration. |
| `warmup_reloads` / `warmup_backoff_s` | `2` reloads / `1.0s` backoff | `backend.py:95, 327-328, 1037` | Number of automatic pre-submit page reloads (and pause before reloading) if cold hydration or `page.goto` fails early while `page_load_timeout_s` budget remains. |
| `composer_timeout_ms` | Remaining `page_load_timeout_s` budget (min `1000ms`, default up to `120s`) | `backend.py:979` | Maximum wait for the prompt composer textbox to become visible after page navigation. |
| `composer` post-mode re-locate | `5000ms` (5s) | `backend.py:1006`, `backend.py:1218` | Wait time to re-acquire the composer after switching Task/Chat mode or before sending a nudge prompt. |
| `inspect-dom` composer wait | Remaining `page_load_timeout_s` budget (min `1000ms`, default up to `120s`) | `inspect_runner.py:141` | Wait for the composer to appear before taking the read-only DOM snapshot in `gmd inspect-dom`. |
| `probe_auth` sign-in / composer waits | `1500ms` / `5000ms` | `backend.py:1378-1380` | Timeouts used by `gmd status` (`probe_auth`) to check for a sign-in prompt or a visible composer. |
| `_check_page_state` stop-indicator probes | `500ms` each | `backend.py:570, 575` | Quick visibility probes for CAPTCHA/verification and sign-in banners on page load and during polling. |
| Headless tab park (`about:blank`) | `3000ms` (3s) | `backend.py:1337, 1388` | Navigation timeout when parking a reused headless tab to `about:blank` on exit to prevent background CPU usage. |

### UI Mode, Model & Thinking-Level Selection

| Constant / Parameter | Value | Source | Plain-Language Description |
| :--- | :--- | :--- | :--- |
| `ensure_ui_mode` toggle lookup | Remaining `page_load_timeout_s` budget for required Task mode (default up to `120s`; standalone default `15000ms`) / `2000ms` (Chat or optional) | `dom_extract.py:569`, `backend.py:1004` | Maximum wait for the Task/Chat mode toggle button to mount in the DOM without prematurely reloading a slowly hydrating page. |
| `ensure_ui_mode` Chat-mode fallback probe | `1000ms` (1s) | `dom_extract.py:576` | Secondary check for the Task button when Chat is requested; if neither exists, the account is assumed to be in Chat-only mode. |
| `ensure_ui_mode` click / verify / re-locate | `5000ms` click, `3000ms` force/visible/JS, `2.0s` verify (`0.1s` poll) | `dom_extract.py:550-647` | Timeouts for clicking the mode toggle, falling back to force/JS click on Wayland/occluded windows, and verifying the active ARIA/CSS state. |
| `_select_model` picker lookup | Remaining `page_load_timeout_s` budget on initial lookup (default up to `120s`; standalone default `10000ms`) / `5000ms` retry | `backend.py:774, 818, 1009` | Maximum wait for the Gemini model picker button to appear before opening the model menu. |
| `_select_model` menu options & JS fallback | `3000ms` (3s) | `backend.py:822-825, 870` | Wait for model dropdown options to become visible after clicking the picker, and timeout for JS click fallback. |
| `_select_model` verification | `2.0s` (`0.05s` poll) | `backend.py:752` | How long to poll the picker label after clicking a model option to verify the requested model actually took effect. |
| `select_thinking_level` picker / trigger / options / verify | Remaining `page_load_timeout_s` budget for picker (standalone default `5000ms`), `3000ms` trigger/options, `2.0s` verify (`0.05s` poll) | `model_match.py:235-260`, `backend.py:1020` | Timeouts for opening the model menu, locating the "Thinking level" submenu and options, and confirming the selected level. |

### Clicks, Sending, Approvals & Response Streaming

| Constant / Parameter | Value | Source | Plain-Language Description |
| :--- | :--- | :--- | :--- |
| `_first_visible` default & per-selector probe | `3000ms` default; `50–150ms` per selector slice | `backend.py:440-444` | Default overall wait when searching ordered fallback selectors, split into short round-robin probes so later selectors aren't starved. |
| `_wait_actionable` | `3000ms` (3s) | `backend.py:348` | Maximum wait for a button/control to become both visible and enabled before clicking. |
| `click_locator_resilient` | `5000ms` normal / `3000ms` force & JS fallback | `dom_extract.py:502-503`, `backend.py:366`, `approvals.py:358` | Click timeout before falling back to `force=True` and optional DOM `el.click()` when rAF stability checks stall on occluded windows. |
| `_locator_actionable_now` / `_get_attr_fast` | `500ms` / `250ms` | `dom_extract.py:337, 465` | Short guard timeouts on `is_enabled()` and `get_attribute()` probes so detached or re-rendering elements never hang. |
| `send_button` lookup & JS fallback | `3000ms` (3s) | `backend.py:381, 1062, 1233` | Wait for the Send button before submitting (falls back to pressing `Enter` if not found). |
| `handle_approval_card` post-click settle | `1.0s` (`3000ms` JS fallback) | `approvals.py:362, 378` | How long to wait for an approval card to dismiss/disable after clicking before trying a JS click fallback. |
| `ReplyStability` | `3` samples, `2.0s` min interval | `model_match.py:25` | Requires identical non-busy response text across 3 samples spaced at least 2s apart (~4s quiet window) before treating a reply as finished in MCP mode. |
| `_on_dom_activity` task-TTL touch throttle | `30.0s` | `runner.py:273` | Minimum interval between extending the on-disk MCP task TTL when DOM activity is observed, avoiding excessive lock/disk writes. |
| `_reload_and_recover` response container wait | `3000ms` (3s) | `backend.py:1116` | Wait for response containers to render after reloading `chat_url` on timeout or transient UI error. |
| `stop_button` lookup & click on timeout | `1000ms` lookup / `2000ms` click | `backend.py:1289-1293` | Timeout for finding and clicking Gemini's Stop button when an `ask` turn times out. |

### Browser Lifecycle, CDP & Idle Reaper

| Constant / Parameter | Value | Source | Plain-Language Description |
| :--- | :--- | :--- | :--- |
| CDP startup deadline | `15.0s` (`0.1s` poll) | `browser_cdp.py:437, 457` | Maximum wait after launching Chrome/Chromium/Brave for its DevTools WebSocket endpoint to become reachable. |
| CDP HTTP version probe | `1.0s` | `browser_cdp.py:283-376, 454` | HTTP timeout when querying `http://127.0.0.1:<port>/json/version` to check if an existing browser session is alive. |
| `_wait_for_other_slots_to_drain` (`drain_timeout_s`) | `10.0s` (`0.05s` poll) | `browser_cdp.py:273, 494` | Wait for other concurrent slots to finish before restarting a profile's browser when launch flags/proxy/timezone changed. |
| `stop_browser_process` | `3.0s` `SIGTERM` / `1.0s` `SIGKILL` (`0.05s` poll) | `browser_cdp.py:249` | Graceful shutdown wait after sending `SIGTERM` before escalating to `SIGKILL`. |
| `browser_reaper` poll interval | `5.0s` (min `0.5s`) | `browser_reaper.py:516, 693` | How often the detached background idle/CPU reaper checks browser liveness, idle age, and CPU usage. |
| `browser_lock` | `30.0s` | `locking.py:137` | Maximum wait to acquire a profile's `.browser.lock` when starting, inspecting, or stopping its browser process. |
| `acquire_slot` poll sleep | `0.02s` (20ms) | `locking.py:93` | Short polling sleep between non-blocking slot lock attempts until `lock_wait_s` expires. |

### Diagnostics, File Locks & Health Checks

| Constant / Parameter | Value | Source | Plain-Language Description |
| :--- | :--- | :--- | :--- |
| `probe_raf_active` | `300ms` (+`500ms` outer `asyncio.wait_for` guard) | `dom_extract.py:391, 404`, `backend.py:404`, `dom_inspect.py:669` | Probe timeout to detect whether `requestAnimationFrame` is firing or stalled (e.g. occluded Wayland window). |
| Failure diagnostic screenshot | `5000ms` (5s) | `dom_inspect.py:744` | Timeout for capturing the PNG screenshot saved alongside failure diagnostic JSON files. |
| `pacing.py` state file lock | `30.0s` | `pacing.py:78, 140` | FileLock timeout when reading or updating per-profile pacing/daily-cap state. |
| `task_queue.py` queue file lock | `10.0s` | `task_queue.py:197-377` | FileLock timeout when enqueuing, reading, touching, failing, or reporting MCP task records. |
| `timezone.py` GeoIP cache lock & HTTP timeout | `10.0s` lock / `max(connect_timeout_s, 5.0s)` HTTP | `timezone.py:150, 172` | FileLock timeout for the GeoIP cache file and HTTP timeout for GeoIP provider requests. |
| `check_gembridge_health` | `2.0s` | `task_queue.py:427` | HTTP timeout when probing `mcp.gembridge_health_url` before enqueuing an MCP task. |
| `doctor` tunnel/funnel check | `5.0s` | `doctor.py:267` | HTTP timeout when `gmd doctor` verifies reachability of the configured public `mcp.tunnel_url`. |
