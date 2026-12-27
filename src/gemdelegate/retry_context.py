"""retry_context.py: Strip host/Playwright/gmd transport errors from --continue retry prompts."""

from __future__ import annotations

import json
import re

from .errors import ERROR_EXIT_CODES

DEFAULT_CONTINUE_PROMPT = "Continue the previous task from where it stopped."

# Task-level errors carry actionable information for Gemini Web and must be preserved.
_TASK_LEVEL_ERROR_CODES: frozenset[str] = frozenset(
    {
        "ACCEPTANCE_FAILED",
        "TASK_BLOCKED",
        "TASK_FAILED",
        "COMPLETED_UNREPORTED",
    }
)

# Host/browser/Playwright/CLI errors that Gemini Web cannot observe or act upon.
HOST_ERROR_CODES: frozenset[str] = (frozenset(ERROR_EXIT_CODES) | {"INTERNAL_ERROR"}) - _TASK_LEVEL_ERROR_CODES

_HOST_CODE_ALT = "|".join(sorted(HOST_ERROR_CODES))

_GMD_ERROR_BRACKET_RE = re.compile(
    rf"^\s*(?:[-*•>]\s*)?Error\s+\[(?:{_HOST_CODE_ALT})\]:",
)
_GMD_ERROR_CODE_PREFIX_RE = re.compile(
    rf"^\s*(?:[-*•>]\s*)?(?:{_HOST_CODE_ALT})\s*(?:—|--|:|\s-\s)",
)
_GMD_WARNING_RE = re.compile(
    r"^\s*warning:\s+(?:"
    r"RESPONSE_TIMEOUT\b|"
    r"TRANSIENT_UI_ERROR\b|"
    r"GemBridge MCP hub unavailable\b|"
    r"repo path .+ is outside (?:configured mcp\.|GemBridge )workspace_roots\b|"
    r"mcp\.workspace_roots drifts from GemBridge\b|"
    r"GemBridge live workspace_roots unavailable\b|"
    r"--model .+ is ignored\b|"
    r"--thinking-level .+ is ignored\b"
    r")",
    re.IGNORECASE,
)
_GMD_HINT_LINE_RE = re.compile(r"^\s*Hint:\s+\S")
_GMD_RERUN_TRACEBACK_RE = re.compile(r"^\s*re-run with -v for a traceback\.?\s*$", re.IGNORECASE)
_GMD_TTY_FOOTER_RE = re.compile(r"^\s*\[profile=[^\]]+\s+elapsed=\d+ms\]\s*$")

_PW_SPECIFIC_OBJECTS = (
    "Page|Locator|Frame|Browser|BrowserContext|BrowserType|"
    "CDPSession|ElementHandle|JSHandle|APIRequestContext"
)
_PW_GENERIC_OBJECTS = (
    "Mouse|Keyboard|Touchscreen|Route|Request|Response|"
    "Dialog|FileChooser|Download|WebSocket|Worker"
)
_PW_ALL_OBJECTS = f"{_PW_SPECIFIC_OBJECTS}|{_PW_GENERIC_OBJECTS}"
_PW_API_ERROR_RE = re.compile(
    rf"^\s*(?:[-*•>]\s*)?(?:"
    rf"(?:playwright\.(?:_impl\.)?(?:_errors|sync_api|async_api)\.)?"
    rf"(?:TimeoutError|Error|TargetClosedError):\s*(?:{_PW_ALL_OBJECTS})\.[A-Za-z_][A-Za-z0-9_]*:\s+.+|"
    rf"(?:{_PW_SPECIFIC_OBJECTS})\.[A-Za-z_][A-Za-z0-9_]*:\s+.+"
    rf")"
)
_PW_EXCEPTION_LINE_RE = re.compile(
    r"^\s*(?:[-*•>]\s*)?(?:"
    r"playwright\.(?:_impl\.)?(?:_errors|sync_api|async_api)\.[A-Za-z0-9_]+:|"
    r"TargetClosedError(?::|$)|"
    r"Target page, context or browser has been closed\b|"
    r"Execution context was destroyed\b|"
    r"Protocol error \([^)]+\):|"
    r"Browser(?: has been)? closed\.?\s*$|"
    r"(?:Error:\s*)?net::ERR_[A-Z0-9_]+"
    r")"
)
_PW_CALL_LOG_HEADER_RE = re.compile(r"^\s*Call log:\s*$")
_PW_CALL_LOG_ENTRY_RE = re.compile(
    r"^\s*(?:[-*•]\s+)(?:"
    r"navigating to\b|"
    r"waiting for\b|"
    r"waiting until\b|"
    r"locator resolved to\b|"
    r"attempting\b|"
    r"retrying\b|"
    r"unexpected value\b|"
    r"scrolling into view\b|"
    r"element is\b|"
    r"performing\b|"
    r"strict mode violation\b|"
    r"taking\b|"
    r".*https?://gemini\.google\.com/|"
    r".*—\s*re-run with -v for a traceback\s*$"
    r")",
    re.IGNORECASE,
)
_PW_ORPHAN_CALL_LOG_RE = re.compile(
    r"^\s*(?:[-*•]\s+)(?:"
    r'navigating to "(?:https?://gemini\.google\.com/|about:blank)|'
    r"waiting for (?:locator\(|selector |navigation\b|load state\b|function\b)|"
    r'waiting until "(?:domcontentloaded|load|networkidle|commit)"|'
    r"locator resolved to\b|"
    r"attempting (?:click|fill|type|hover|tap|focus|check) action\b|"
    r"retrying (?:click|fill|type|hover|tap) action\b|"
    r".*—\s*re-run with -v for a traceback\s*$"
    r")",
    re.IGNORECASE,
)

_BROWSER_DRIVER_NOISE_RE = re.compile(
    r"^\s*(?:"
    r"DevTools listening on ws://\S+|"
    r"\[\d+:\d+:\d{4}/\d{6}\.\d+:(?:ERROR|WARNING|INFO|FATAL):[^\]]+\]|"
    r"Opening in existing browser session\.?\s*$|"
    r"(?:Failed to launch|Chrome|Chromium|Brave).*"
    r"(?:remote-debugging-port|DevToolsActivePort|user-data-dir|SingletonLock)|"
    r".*\bconnect_over_cdp\b.*(?:ECONNREFUSED|refused|timed out|failed)"
    r")",
    re.IGNORECASE,
)

_TRACEBACK_HEADER_RE = re.compile(r"^\s*Traceback \(most recent call last\):\s*$")
_TRACEBACK_FRAME_RE = re.compile(r'^\s+File "([^"]+)", line \d+')
_TRACEBACK_EXC_LINE_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Warning|Exit|Interrupt)(?::.*)?$"
)
_HOST_TRACEBACK_PATH_RE = re.compile(
    r"(?:[/\\]gemdelegate[/\\]|[/\\]playwright[/\\]|[/\\]playwright_impl[/\\])",
    re.IGNORECASE,
)

_FENCE_RE = re.compile(r"^\s*```")

_TAIL_HEADER_RE = re.compile(
    r"(?P<header>"
    r"(?:Stderr/output|Stdout/stderr|Stderr|Output|Error|Failure|Log|Diagnostic)\s+tail\s*:|"
    r"(?:Stderr|Error output|Failure output|Last error|Previous error|Diagnostic output)\s*:"
    r")",
    re.IGNORECASE,
)
_EXIT_CODE_SENTENCE_RE = re.compile(
    r"(?:\s|^)(?:The\s+)?(?:previous|last)\s+(?:run|attempt|session)\s+"
    r"(?:exited\s+with\s+(?:exit\s+)?code\s+\d+|failed(?:\s+with\s+(?:exit\s+)?code\s+\d+)?)\s*\.?\s*$",
    re.IGNORECASE,
)


def _is_host_error_json(raw: str) -> bool:
    try:
        data = json.loads(raw)
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    err = data.get("error")
    if isinstance(err, dict):
        code = err.get("code")
        return isinstance(code, str) and code in HOST_ERROR_CODES
    return False


def _match_json_error_block(lines: list[str], start: int) -> int | None:
    """If lines[start:] begins with a host error JSON envelope, return the end index (exclusive)."""
    first = lines[start].strip()
    if not first.startswith("{"):
        return None
    if first.endswith("}") and _is_host_error_json(first):
        return start + 1
    max_end = min(len(lines), start + 30)
    buf: list[str] = [lines[start]]
    for idx in range(start + 1, max_end):
        buf.append(lines[idx])
        if lines[idx].strip().endswith("}"):
            if _is_host_error_json("\n".join(buf)):
                return idx + 1
    return None


def _match_host_traceback(lines: list[str], start: int) -> int | None:
    """If lines[start:] is a Python traceback from gemdelegate/playwright, return end index (exclusive)."""
    if not _TRACEBACK_HEADER_RE.match(lines[start]):
        return None
    idx = start + 1
    has_host_frame = False
    end_idx: int | None = None
    while idx < len(lines):
        line = lines[idx]
        frame_match = _TRACEBACK_FRAME_RE.match(line)
        if frame_match:
            if _HOST_TRACEBACK_PATH_RE.search(frame_match.group(1)):
                has_host_frame = True
            idx += 1
            continue
        if line.startswith((" ", "\t")):
            idx += 1
            continue
        stripped = line.strip()
        if not stripped:
            break
        if (
            _TRACEBACK_EXC_LINE_RE.match(stripped)
            or _PW_API_ERROR_RE.match(line)
            or _PW_EXCEPTION_LINE_RE.match(line)
            or _GMD_ERROR_BRACKET_RE.match(line)
            or _GMD_ERROR_CODE_PREFIX_RE.match(line)
        ):
            if (
                _PW_API_ERROR_RE.match(line)
                or _PW_EXCEPTION_LINE_RE.match(line)
                or "GemdelegateError" in stripped
            ):
                has_host_frame = True
            end_idx = idx + 1
        break
    if not has_host_frame or end_idx is None:
        return None
    return end_idx


def _is_host_error_line(line: str) -> bool:
    return bool(
        _GMD_ERROR_BRACKET_RE.match(line)
        or _GMD_ERROR_CODE_PREFIX_RE.match(line)
        or _GMD_WARNING_RE.match(line)
        or _GMD_RERUN_TRACEBACK_RE.match(line)
        or _GMD_TTY_FOOTER_RE.match(line)
        or _PW_API_ERROR_RE.match(line)
        or _PW_EXCEPTION_LINE_RE.match(line)
        or _PW_ORPHAN_CALL_LOG_RE.match(line)
        or _BROWSER_DRIVER_NOISE_RE.match(line)
    )


def _is_call_log_continuation(line: str, *, allow_indented: bool = True) -> bool:
    if _PW_CALL_LOG_ENTRY_RE.match(line):
        return True
    if allow_indented and line.startswith(("  ", "\t")) and line.strip():
        return True
    return False


def _filter_host_error_blocks(text: str) -> tuple[str, bool]:
    """Strip host/Playwright/gmd error lines and blocks from text; return (cleaned, stripped_any)."""
    lines = text.splitlines()
    kept: list[str] = []
    stripped_any = False
    i = 0
    in_fence = False
    fence_start_out_idx: int | None = None
    fence_stripped = False
    last_dropped_gmd_error = False

    while i < len(lines):
        line = lines[i]

        if _FENCE_RE.match(line):
            if not in_fence:
                in_fence = True
                fence_start_out_idx = len(kept)
                fence_stripped = False
                kept.append(line)
            else:
                in_fence = False
                if fence_start_out_idx is not None and fence_stripped:
                    body = kept[fence_start_out_idx + 1 :]
                    if all(not b.strip() for b in body):
                        del kept[fence_start_out_idx:]
                    else:
                        kept.append(line)
                else:
                    kept.append(line)
                fence_start_out_idx = None
                fence_stripped = False
            last_dropped_gmd_error = False
            i += 1
            continue

        # 1. Host-side Python traceback
        tb_end = _match_host_traceback(lines, i)
        if tb_end is not None:
            stripped_any = True
            if in_fence:
                fence_stripped = True
            last_dropped_gmd_error = True
            i = tb_end
            continue

        # 2. JSON error envelope
        json_end = _match_json_error_block(lines, i)
        if json_end is not None:
            stripped_any = True
            if in_fence:
                fence_stripped = True
            last_dropped_gmd_error = True
            i = json_end
            continue

        # 3. Playwright Call log: block (tolerates blank lines between header and entries)
        if _PW_CALL_LOG_HEADER_RE.match(line):
            stripped_any = True
            if in_fence:
                fence_stripped = True
            i += 1
            while i < len(lines):
                j = i
                while j < len(lines) and not lines[j].strip():
                    j += 1
                if j < len(lines) and _is_call_log_continuation(lines[j], allow_indented=(j == i)):
                    i = j + 1
                else:
                    break
            last_dropped_gmd_error = False
            continue

        # 4. Rich stderr Hint: line immediately after a dropped gmd error
        if last_dropped_gmd_error and _GMD_HINT_LINE_RE.match(line):
            stripped_any = True
            if in_fence:
                fence_stripped = True
            last_dropped_gmd_error = False
            i += 1
            continue

        # 5. Single-line host/Playwright/driver errors
        if _is_host_error_line(line):
            stripped_any = True
            if in_fence:
                fence_stripped = True
            last_dropped_gmd_error = bool(
                _GMD_ERROR_BRACKET_RE.match(line) or _GMD_ERROR_CODE_PREFIX_RE.match(line)
            )
            i += 1
            continue

        if line.strip():
            last_dropped_gmd_error = False
        kept.append(line)
        i += 1

    # Collapse runs of 3+ blank lines down to 2
    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
    return cleaned, stripped_any


def sanitize_continue_prompt(prompt: str) -> str:
    """Remove Playwright, browser-driver, and gmd host error noise from --continue prompts.

    Preserves legitimate user instructions and project/test error output. If stripping
    unrelated host errors empties an attached stderr/output tail, removes the dangling
    tail header and preceding exit-code scaffolding. Falls back to DEFAULT_CONTINUE_PROMPT
    if no meaningful instruction remains.
    """
    text = prompt.strip()
    if not text:
        return DEFAULT_CONTINUE_PROMPT

    tail_match = _TAIL_HEADER_RE.search(text)
    if tail_match is not None:
        prefix = text[: tail_match.start()]
        header = tail_match.group("header")
        tail = text[tail_match.end() :]

        cleaned_tail, tail_stripped = _filter_host_error_blocks(tail)
        cleaned_prefix, _ = _filter_host_error_blocks(prefix)

        if tail_stripped and not cleaned_tail:
            # Entire tail was unrelated host/Playwright noise: drop header and exit-code boilerplate.
            cleaned_prefix = _EXIT_CODE_SENTENCE_RE.sub("", cleaned_prefix).strip()
            return cleaned_prefix or DEFAULT_CONTINUE_PROMPT

        if tail_stripped:
            rebuilt = f"{cleaned_prefix} {header}" if cleaned_prefix else header
            if cleaned_tail:
                rebuilt = f"{rebuilt}\n\n{cleaned_tail}"
            return rebuilt.strip() or DEFAULT_CONTINUE_PROMPT

        # Nothing in tail was stripped; still filter prefix in case host noise preceded the header.
        if cleaned_prefix != prefix.strip():
            rebuilt = f"{cleaned_prefix} {header}" if cleaned_prefix else header
            if tail.strip():
                rebuilt = f"{rebuilt}\n\n{tail.strip()}"
            return rebuilt.strip() or DEFAULT_CONTINUE_PROMPT
        return text

    cleaned, stripped_any = _filter_host_error_blocks(text)
    if not stripped_any:
        return text
    return cleaned or DEFAULT_CONTINUE_PROMPT
