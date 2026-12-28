"""cli_catalog.py: help metadata catalog registration for gemdelegate CLI."""

from __future__ import annotations

from .cli_help import GroupMeta, HelpMeta, register_help_catalog


def register_cli_help_catalog() -> None:
    """Register workflows, panels, contract notes, and per-command help metadata."""
    register_help_catalog(
        workflows=(
            (
                "First-Time Setup",
                "gemdelegate profile add work --type paid -> gemdelegate login -p work -> gemdelegate doctor",
            ),
            ("Ask Gemini", "gemdelegate ask 'Explain this diff' --output json"),
        ),
        panel_order=("Core", "Management"),
        contract_gotchas=(
            (
                "Output:",
                "stdout carries data only; logs and errors go to stderr. Use --output json|csv|tsv|text|markdown.",
            ),
            (
                "Help mode:",
                "-h/--help prints agent-friendly plain text; -hc/--help-compact prints Rich help;"
                " --help-json emits JSON.",
            ),
            (
                "Exit codes:",
                "0=success | 1=error | 2=usage/config | 3=network/proxy | 4=partial"
                " | 5=needs_human(halt,no-rotate) | 6=rate_limited(halt,no-rotate)"
                " | 7=completed_unreported | 8=acceptance_failed | 9=task_blocked | 10=task_failed | 13=gate_mismatch.",
            ),
        ),
        group_meta={
            "profile": GroupMeta(
                "Manage Gemini browser profiles.",
                "profile add -> profile list -> profile show -> profile update"
                " -> profile use/rotate -> profile resume -> profile remove",
            ),
            "browser": GroupMeta(
                "Inspect, reap, and stop long-lived profile browser processes.",
                "browser status -> browser active-chat -> browser reap -> browser stop",
            ),
            "task": GroupMeta(
                "Inspect and cancel queued MCP tasks.",
                "task status [TASK_ID] -> task cancel <TASK_ID>",
            ),
            "queue": GroupMeta(
                "Inspect queued per-chat prompts.",
                "queue list [--chat-url URL]",
            ),
            "completions": GroupMeta(
                "Generate shell completion scripts.",
                "completions show bash|zsh|fish",
            ),
        },
        help_meta={
            "ask": HelpMeta(
                summary="Send a prompt to Gemini Web and emit the response.",
                panel="Core",
                safety=("mutates-remote",),
                key_flags=(
                    "--file/-f/--prompt-file, --repo/--repo-path, --profile/-p,"
                    " --model/-m/--web-model, --mode, --thinking-level, --chat-url, --continue,"
                    " --resume-task-id, --task-ttl, --headed/--headless,"
                    " --allow-dom-fallback, --approval-mode, --no-nudge, --acceptance,"
                    " --acceptance-retries, --acceptance-timeout, --stream, --strict-outcome,"
                    " --dump-dom, --events-file, --output/-o, --json"
                ),
                constraints=(
                    "MCP inline mode via Browser UI; --allow-dom-fallback only on MCP hub"
                    " errors. Never switch profiles on exit 5 or 6."
                ),
                examples=(
                    "gemdelegate ask 'Hello'",
                    "gemdelegate ask --prompt-file prompt.txt --output json",
                ),
            ),
            "notify": HelpMeta(
                summary="Send a worker callback message to an existing Gemini chat session.",
                panel="Core",
                safety=("mutates-remote",),
                key_flags=(
                    "--chat-url, --task-id, --status, --summary, --url,"
                    " --profile/-p, --timeout, --headed/--headless, --json"
                ),
                constraints=(
                    "Resolves --chat-url > GEMDELEGATE_NOTIFY_CHAT_URL > [notify].chat_url;"
                    " omits --mode; headless default."
                ),
                examples=("gmd notify --status done --task-id abc --summary 'PR merged' --json",),
            ),
            "models": HelpMeta(
                summary="List configured and built-in Gemini Web model choices (offline).",
                panel="Core",
                safety=("read-only",),
                key_flags="--profile/-p, --output/-o, --json",
                examples=("gmd models --json",),
            ),
            "login": HelpMeta(
                summary="Open a headed browser to authenticate a profile.",
                panel="Core",
                safety=("mutates-local", "mutates-remote"),
                key_flags="--profile/-p, --expected-email, --proxy, --timezone, --timeout",
                examples=("gmd login --profile work --expected-email side@example.com",),
            ),
            "status": HelpMeta(
                summary="Inspect proxy, timezone, auth, and slot status.",
                panel="Core",
                safety=("read-only",),
                key_flags="--profile/-p, --output/-o, --json",
                examples=("gemdelegate status --json",),
            ),
            "active-chat": HelpMeta(
                summary="Discover the active non-worker Gemini Web chat URL via read-only CDP inspection.",
                panel="Core",
                safety=("read-only",),
                key_flags="--profile/-p, --json",
                constraints=(
                    "Read-only CDP lookup (never spawns or navigates). Exits 0 on resolved, 1 on not_found/ambiguous."
                ),
                examples=("gmd active-chat --json", "gmd active-chat --profile work --json"),
            ),
            "inspect-dom": HelpMeta(
                summary="Calibrate selectors: report matches + semantic candidates (0 prompts, headed).",
                panel="Management",
                safety=("mutates-local",),
                key_flags="--profile/-p, --dump-dom, --write-config, --json",
                constraints=(
                    "Headed CDP only; verifies page state and identity before reading DOM."
                    " Read-only by default; writes files only with --dump-dom or --write-config."
                ),
                examples=("gmd inspect-dom --profile work --json", "gmd inspect-dom -p work --write-config"),
            ),
            "doctor": HelpMeta(
                summary="Run health checks (prints status: ok|missing).",
                panel="Management",
                safety=("read-only",),
                key_flags="--output/-o, --json, --refresh-timezone",
                examples=("gemdelegate doctor --json",),
            ),
            "schema": HelpMeta(
                summary="Emit JSON Schema for config and result types.",
                panel="Management",
                safety=("read-only",),
                examples=("gemdelegate schema",),
            ),
            "mcp-stdio": HelpMeta(
                summary="Run the 2-tool stdio MCP server (report_task_progress, report_task_done) for GemBridge.",
                panel="Core",
                safety=("mutates-local",),
                constraints="Stdio JSON-RPC 2.0 loop for GemBridge; logs to stderr only; 2h sliding task TTL.",
                examples=("gmd mcp-stdio",),
            ),
            "setup": HelpMeta(
                summary="Register `gmd mcp-stdio` in Antigravity mcp_config.json for GemBridge Hub.",
                panel="Management",
                safety=("mutates-local", "idempotent"),
                key_flags="--mcp-config, --command, --enable-in-antigravity, --json",
                constraints=(
                    "GemBridge Local MCP Hub requires explicit UI opt-in;"
                    " setup writes mcp_config.json and probes /health."
                ),
                examples=("gmd setup", "gmd setup --json"),
            ),
            "profile": HelpMeta(summary="Manage browser profiles.", panel="Management"),
            "browser": HelpMeta(summary="Inspect, reap, and stop long-lived profile browsers.", panel="Management"),
            "task": HelpMeta(summary="Inspect and cancel queued MCP tasks.", panel="Management"),
            "queue": HelpMeta(summary="Inspect queued per-chat prompts.", panel="Management"),
            "completions": HelpMeta(summary="Generate shell completion scripts.", panel="Management"),
            "profile list": HelpMeta(
                summary="List configured browser profiles.",
                safety=("read-only",),
                key_flags="--output/-o, --json",
                examples=("gemdelegate profile list -o csv",),
            ),
            "profile show": HelpMeta(
                summary="Show details for a profile.",
                safety=("read-only",),
                required="<name>",
                examples=("gemdelegate profile show work --json",),
            ),
            "profile add": HelpMeta(
                summary="Add a new browser profile.",
                safety=("mutates-local",),
                required="<name>",
                key_flags="--type, --model/-m/--default-model, --proxy, --default/--set-default",
                examples=("gemdelegate profile add work --type paid --default",),
            ),
            "profile update": HelpMeta(
                summary="Update properties of an existing browser profile.",
                safety=("mutates-local", "idempotent"),
                required="<name>",
                key_flags=(
                    "--model/-m/--default-model, --enable/--disable, --max-concurrency,"
                    " --type, --thinking-level, --proxy, --timezone, --expected-country"
                ),
                constraints="Pass at least one option; pass '' to clear optional string fields.",
                examples=(
                    "gmd profile update work --model Pro --max-concurrency 2 --enable",
                    "gmd profile update work --disable --json",
                ),
            ),
            "profile use": HelpMeta(
                summary="Set the default profile (audited; refuses halted profiles).",
                safety=("mutates-local",),
                required="<name>",
                examples=("gmd profile use work",),
            ),
            "profile rotate": HelpMeta(
                summary="Manually rotate the default profile (audited; refuses halted profiles).",
                safety=("mutates-local",),
                required="<name>",
                examples=("gmd profile rotate work2",),
            ),
            "profile resume": HelpMeta(
                summary="Clear a profile's .halted.json marker after manual resolution.",
                safety=("mutates-local",),
                required="<name>",
                examples=("gmd profile resume work",),
            ),
            "profile remove": HelpMeta(
                summary="Remove a profile (--dry-run previews; --yes executes).",
                safety=("destructive", "mutates-local"),
                required="<name>",
                key_flags="--dry-run, --yes/--force, --delete-data",
                examples=(
                    "gemdelegate profile remove demo --dry-run",
                    "gemdelegate profile remove demo --yes",
                ),
            ),
            "browser status": HelpMeta(
                summary="Show running CDP browser status for one or all profiles.",
                safety=("read-only",),
                key_flags="--profile/-p, --json",
                examples=("gmd browser status --json",),
            ),
            "browser active-chat": HelpMeta(
                summary="Discover the active non-worker Gemini Web chat URL via read-only CDP inspection.",
                safety=("read-only",),
                key_flags="--profile/-p, --json",
                constraints=(
                    "Read-only CDP lookup (never spawns or navigates). Exits 0 on resolved, 1 on not_found/ambiguous."
                ),
                examples=("gmd browser active-chat --json",),
            ),
            "browser stop": HelpMeta(
                summary="Stop the long-lived CDP browser process for a profile or all profiles.",
                safety=("mutates-local", "idempotent"),
                key_flags="--profile/-p, --all, --json",
                examples=(
                    "gmd browser stop --profile work",
                    "gmd browser stop --all --json",
                ),
            ),
            "browser reap": HelpMeta(
                summary="Reap orphaned, dead-CDP, or idle-expired profile browsers (safe no-op if active).",
                safety=("mutates-local", "idempotent"),
                key_flags="--profile/-p, --idle, --json",
                examples=(
                    "gmd browser reap --json",
                    "gmd browser reap --profile work --idle",
                ),
            ),
            "task status": HelpMeta(
                summary="Show status for a task or list recent queued tasks.",
                safety=("read-only",),
                key_flags="--json",
                examples=("gmd task status", "gmd task status abc12345 --json"),
            ),
            "task cancel": HelpMeta(
                summary="Cancel a pending MCP task.",
                safety=("mutates-local", "idempotent"),
                required="<task_id>",
                key_flags="--reason, --json",
                examples=("gmd task cancel abc12345", "gmd task cancel abc12345 --reason 'superseded' --json"),
            ),
            "queue list": HelpMeta(
                summary="List queued and active per-chat prompts.",
                safety=("read-only",),
                key_flags="--chat-url, --output/-o, --json",
                examples=("gmd queue list --json", "gmd queue list --chat-url https://gemini.google.com/app/abc"),
            ),
            "completions show": HelpMeta(
                summary="Print shell completion script.",
                safety=("read-only",),
                required="<shell> (bash|zsh|fish)",
                examples=("gemdelegate completions show bash",),
            ),
        },
    )
