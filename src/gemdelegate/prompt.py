"""prompt.py: prompt input resolution and @Gemdelegate prefix formatting."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import NamedTuple, TextIO

from .errors import GemdelegateError


class PreparedPrompt(NamedTuple):
    raw_prompt: str
    final_prompt: str
    repo_path: str | None


def _read_prompt_text(
    prompt_arg: str | None,
    prompt_file: Path | None,
    no_input: bool,
    stdin: TextIO,
) -> str:
    if prompt_arg is not None and prompt_file is not None:
        raise GemdelegateError(
            "INVALID_INPUT",
            "cannot pass both positional PROMPT and --prompt-file",
            "pass either PROMPT or --prompt-file",
        )
    if prompt_file is not None:
        try:
            return prompt_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError) as exc:
            raise GemdelegateError(
                "INVALID_INPUT",
                f"cannot read prompt file {prompt_file}: {exc}",
                "verify the file path and permissions",
            ) from exc
    if prompt_arg == "-":
        return stdin.read().strip()
    if prompt_arg is not None:
        return prompt_arg.strip()
    is_tty = getattr(stdin, "isatty", lambda: False)()
    if not is_tty:
        return stdin.read().strip()
    if no_input:
        raise GemdelegateError(
            "INVALID_INPUT",
            "no prompt provided under --no-input",
            "pass PROMPT, --prompt-file PATH, or pipe stdin",
        )
    raise GemdelegateError(
        "INVALID_INPUT",
        "no prompt provided",
        "pass PROMPT, --prompt-file PATH, or pipe stdin",
    )


def format_dom_prompt(raw: str, repo_path: str | None) -> str:
    """Format a raw prompt with the @Gemdelegate repo-path prefix when repo_path is set."""
    if repo_path is None:
        return raw
    return f"@Gemdelegate  Repo path is: {repo_path}\n{raw}"


def prepare_prompt(
    prompt_arg: str | None,
    *,
    prompt_file: Path | None = None,
    repo_path: Path | None = None,
    no_prefix: bool = False,
    no_input: bool = False,
    stdin: TextIO | None = None,
    cwd: Path | None = None,
) -> PreparedPrompt:
    stream = stdin if stdin is not None else sys.stdin
    raw = _read_prompt_text(prompt_arg, prompt_file, no_input, stream)
    if not raw:
        raise GemdelegateError(
            "INVALID_INPUT",
            "prompt cannot be empty or whitespace-only",
            "provide a non-empty prompt",
        )
    if no_prefix:
        return PreparedPrompt(raw_prompt=raw, final_prompt=raw, repo_path=None)
    resolved_repo = str((repo_path or cwd or Path.cwd()).expanduser().resolve())
    formatted = format_dom_prompt(raw, resolved_repo)
    return PreparedPrompt(raw_prompt=raw, final_prompt=formatted, repo_path=resolved_repo)
