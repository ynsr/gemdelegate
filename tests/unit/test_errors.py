import signal

from gemdelegate.errors import (
    EXIT_ERROR,
    EXIT_NEEDS_HUMAN,
    EXIT_NETWORK,
    EXIT_PARTIAL,
    EXIT_RATE_LIMITED,
    EXIT_SIGINT,
    EXIT_SIGTERM,
    EXIT_TASK_BLOCKED,
    EXIT_TASK_FAILED,
    EXIT_USAGE,
    GemdelegateError,
    SignalTerminated,
    exit_code_for,
)


def test_exit_code_mapping():
    assert exit_code_for("INVALID_INPUT") == EXIT_USAGE
    assert exit_code_for("PROXY_UNREACHABLE") == EXIT_NETWORK
    assert exit_code_for("PARTIAL_RESPONSE") == EXIT_PARTIAL
    assert exit_code_for("LOGIN_REQUIRED") == EXIT_NEEDS_HUMAN
    assert exit_code_for("VERIFICATION_REQUIRED") == EXIT_NEEDS_HUMAN
    assert exit_code_for("ACCOUNT_MISMATCH") == EXIT_NEEDS_HUMAN
    assert exit_code_for("TOS_REQUIRED") == EXIT_NEEDS_HUMAN
    assert exit_code_for("UNRECOGNIZED_CARD") == EXIT_NEEDS_HUMAN
    assert exit_code_for("PROFILE_HALTED") == EXIT_NEEDS_HUMAN
    assert exit_code_for("RATE_LIMITED") == EXIT_RATE_LIMITED
    assert exit_code_for("UNKNOWN_CODE") == EXIT_ERROR


def test_error_to_dict():
    err = GemdelegateError("ACCOUNT_MISMATCH", "wrong account", "run gmd login")
    assert err.exit_code == EXIT_NEEDS_HUMAN
    assert err.to_dict() == {
        "error": {"code": "ACCOUNT_MISMATCH", "message": "wrong account", "hint": "run gmd login"}
    }


def test_task_outcome_exit_codes_and_signal_terminated() -> None:
    assert EXIT_TASK_BLOCKED == 9
    assert EXIT_TASK_FAILED == 10
    assert EXIT_SIGINT == 130
    assert EXIT_SIGTERM == 143
    assert exit_code_for("TASK_BLOCKED") == 9
    assert exit_code_for("TASK_FAILED") == 10

    exc = SignalTerminated(signal.SIGTERM)
    assert isinstance(exc, BaseException)
    assert not isinstance(exc, Exception)
    assert exc.signum == signal.SIGTERM
    assert exc.exit_code == 128 + int(signal.SIGTERM)
