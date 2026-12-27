"""errors.py: Structured CLI errors and exit code mapping."""

from __future__ import annotations

from dataclasses import dataclass

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_NETWORK = 3
EXIT_PARTIAL = 4
EXIT_NEEDS_HUMAN = 5
EXIT_RATE_LIMITED = 6
EXIT_COMPLETED_UNREPORTED = 7
EXIT_ACCEPTANCE_FAILED = 8
EXIT_TASK_BLOCKED = 9
EXIT_TASK_FAILED = 10
EXIT_GATE_MISMATCH = 13
EXIT_SIGINT = 130
EXIT_SIGTERM = 143

ERROR_EXIT_CODES: dict[str, int] = {
    "MODEL_NOT_FOUND": EXIT_ERROR,
    "UI_SELECTOR_FAILED": EXIT_ERROR,
    "CHAT_URL_MISMATCH": EXIT_ERROR,
    "RESPONSE_TIMEOUT": EXIT_ERROR,
    "TRANSIENT_UI_ERROR": EXIT_ERROR,
    "BROWSER_LAUNCH_FAILED": EXIT_ERROR,
    "INVALID_INPUT": EXIT_USAGE,
    "CONFIG_ERROR": EXIT_USAGE,
    "PROFILE_NOT_FOUND": EXIT_USAGE,
    "NO_PROFILE_AVAILABLE": EXIT_USAGE,
    "PROXY_UNREACHABLE": EXIT_NETWORK,
    "TIMEZONE_MISMATCH": EXIT_NETWORK,
    "TIMEZONE_CHECK_FAILED": EXIT_NETWORK,
    "COUNTRY_MISMATCH": EXIT_NETWORK,
    "MCP_UNAVAILABLE": EXIT_NETWORK,
    "PROFILE_BUSY": EXIT_NETWORK,
    "NETWORK_ERROR": EXIT_NETWORK,
    "PARTIAL_RESPONSE": EXIT_PARTIAL,
    "LOGIN_REQUIRED": EXIT_NEEDS_HUMAN,
    "VERIFICATION_REQUIRED": EXIT_NEEDS_HUMAN,
    "ACCOUNT_MISMATCH": EXIT_NEEDS_HUMAN,
    "TOS_REQUIRED": EXIT_NEEDS_HUMAN,
    "UNRECOGNIZED_CARD": EXIT_NEEDS_HUMAN,
    "UNKNOWN_DIALOG": EXIT_NEEDS_HUMAN,
    "PROFILE_HALTED": EXIT_NEEDS_HUMAN,
    "RATE_LIMITED": EXIT_RATE_LIMITED,
    "COMPLETED_UNREPORTED": EXIT_COMPLETED_UNREPORTED,
    "ACCEPTANCE_FAILED": EXIT_ACCEPTANCE_FAILED,
    "TASK_BLOCKED": EXIT_TASK_BLOCKED,
    "TASK_FAILED": EXIT_TASK_FAILED,
    "GATE_MISMATCH": EXIT_GATE_MISMATCH,
}


def exit_code_for(code: str) -> int:
    return ERROR_EXIT_CODES.get(code, EXIT_ERROR)


@dataclass
class GemdelegateError(Exception):
    code: str
    message: str
    hint: str | None = None
    exit_code: int = -1

    def __post_init__(self) -> None:
        if self.exit_code < 0:
            self.exit_code = exit_code_for(self.code)
        super().__init__(self.message)

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {"code": self.code, "message": self.message}
        if self.hint:
            payload["hint"] = self.hint
        return {"error": payload}


class SignalTerminated(BaseException):
    """Raised by gmd's SIGTERM handler to unwind finally blocks cleanly."""

    def __init__(self, signum: int) -> None:
        self.signum = signum
        self.exit_code = 128 + int(signum)
        super().__init__(f"terminated by signal {signum}")
