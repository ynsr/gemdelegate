"""setup_mcp.py: idempotent Antigravity mcp_config.json registration for GemBridge Local MCP Hub."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .config import Config
from .errors import GemdelegateError
from .task_queue import check_gembridge_health


def default_antigravity_mcp_config() -> Path:
    """Return Antigravity's default mcp_config.json path scanned by GemBridge."""
    return Path.home() / ".gemini" / "config" / "mcp_config.json"


def resolve_gmd_command(command: str | None = None) -> str:
    """Resolve the executable path for `gmd` used in mcp_config.json."""
    if command and command.strip():
        return command.strip()
    found = shutil.which("gmd")
    if found:
        return found
    sibling = Path(sys.executable).parent / "gmd"
    if sibling.exists():
        return str(sibling)
    return "gmd"


def derive_gembridge_ui_url(health_url: str) -> str:
    """Derive the GemBridge Local UI URL from the configured health endpoint."""
    parsed = urlparse(health_url)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}/ui"
    return "http://127.0.0.1:8787/ui"


def register_antigravity_mcp(
    config_path: Path,
    *,
    command: str,
    disabled: bool | None = None,
    server_name: str = "gmd",
) -> tuple[Path, bool, dict[str, Any]]:
    """Idempotently register `gmd mcp-stdio` in Antigravity's mcp_config.json via atomic replace."""
    target = config_path.expanduser()
    if target.exists() and target.is_dir():
        raise GemdelegateError(
            "CONFIG_ERROR",
            f"MCP config path is a directory: {target}",
            "pass a JSON file path via --mcp-config",
        )

    data: dict[str, Any] = {}
    existing_mode: int | None = None
    if target.exists():
        try:
            existing_mode = target.stat().st_mode & 0o777
            loaded = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise GemdelegateError(
                "CONFIG_ERROR",
                f"failed to parse {target}: {exc}",
                f"fix invalid JSON in {target} and re-run `gmd setup`",
            ) from exc
        if not isinstance(loaded, dict):
            raise GemdelegateError(
                "CONFIG_ERROR",
                f"expected top-level JSON object in {target}",
                f"fix {target} so the root value is a JSON object",
            )
        data = loaded

    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
        data["mcpServers"] = servers
    elif not isinstance(servers, dict):
        raise GemdelegateError(
            "CONFIG_ERROR",
            f"'mcpServers' in {target} must be a JSON object",
            f"fix 'mcpServers' in {target} and re-run `gmd setup`",
        )

    existing = servers.get(server_name)
    entry: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
    existing_disabled = existing.get("disabled") if isinstance(existing, dict) else None
    effective_disabled = (
        disabled if disabled is not None else (existing_disabled if isinstance(existing_disabled, bool) else True)
    )
    entry.update({"command": command, "args": ["mcp-stdio"], "disabled": effective_disabled})
    if existing == entry:
        return target, False, entry

    servers[server_name] = entry
    serialized = json.dumps(data, indent=2) + "\n"
    tmp_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=".mcp_config.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        if existing_mode is not None:
            with contextlib.suppress(OSError):
                os.chmod(tmp_path, existing_mode)
        os.replace(tmp_path, target)
    except OSError as exc:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        raise GemdelegateError(
            "CONFIG_ERROR",
            f"failed to write {target}: {exc}",
            f"check write permissions for {target.parent}",
        ) from exc
    return target, True, entry


def run_setup(
    cfg: Config,
    *,
    mcp_config_path: Path | None = None,
    command: str | None = None,
    enable_in_antigravity: bool = False,
) -> dict[str, Any]:
    """Register `gmd mcp-stdio` for GemBridge discovery and probe GemBridge health."""
    cmd = resolve_gmd_command(command)
    path, changed, entry = register_antigravity_mcp(
        mcp_config_path or default_antigravity_mcp_config(),
        command=cmd,
        disabled=False if enable_in_antigravity else None,
    )
    hub_ok, hub_detail = check_gembridge_health(cfg.mcp.gembridge_health_url)
    ui_url = derive_gembridge_ui_url(cfg.mcp.gembridge_health_url)
    next_steps = [
        f"Open GemBridge UI ({ui_url}) -> Local MCP Hub -> click 'Scan local MCPs'",
        "Import 'gmd' in Direct mode and confirm gmd__report_task_progress & gmd__report_task_done appear",
        "In Gemini Web (@Gembridge settings), click 'Sync schema'",
    ]
    return {
        "mcp_config_path": str(path),
        "server_name": "gmd",
        "command": entry["command"],
        "args": entry["args"],
        "disabled_in_antigravity": entry["disabled"],
        "changed": changed,
        "gembridge_reachable": hub_ok,
        "gembridge_detail": hub_detail,
        "gembridge_ui_url": ui_url,
        "next_steps": next_steps,
    }
