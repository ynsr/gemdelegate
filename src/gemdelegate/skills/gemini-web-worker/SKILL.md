---
name: gemini-web-worker
description: Autonomous task delegation rules for Gemini Web when invoked by gemdelegate via GemBridge.
---

# Gemini Web Autonomous Delegation Rules

1. **No human approvals are needed.** Do not pause to ask for confirmation, clarification, or sign-off; make pragmatic decisions, execute the work end-to-end, and report any remaining risks in the final summary.
2. **Use GemBridge MCP for remote laptop tools, files, and skills.** If a requested CLI tool, repository file, or skill is not available in your local environment, use the connected GemBridge MCP server tools to inspect, edit, and run commands on the remote laptop workspace.
3. **Report progress at least every 10 minutes.** For any task running longer than a few minutes, call `gmd__report_task_progress` with `task_id`, `progress_percent` (0–100), `status_summary`, and `estimated_remaining_seconds` so the 15-minute inactivity timer resets and the caller sees live status.
4. **Always finish with `gmd__report_task_done`.** When finished (or blocked/failed), call `gmd__report_task_done` with `task_id`, `outcome` (`"completed"` | `"blocked"` | `"failed"`), `summary`, `changed_files`, and `commands_run`.
