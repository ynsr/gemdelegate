"""browser_cdp.py: CDP Chromium process lifecycle, recycling, and idle shutdown."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .errors import GemdelegateError
from .locking import (
    BrowserMetadata,
    active_slot_count,
    browser_lock,
    clear_browser_metadata,
    is_pid_alive,
    read_browser_metadata,
    write_browser_metadata,
)
from .proxy import redact_proxy_url

BASE_LAUNCH_ARGS = [
    "--password-store=basic",
    "--no-first-run",
    "--no-default-browser-check",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--enforce-webrtc-ip-permission-check",
]


_SYSTEM_CHROMIUM_BINS = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "brave-browser",
    "brave-browser-stable",
)
_APPARMOR_USERNS_PATH = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")


def is_apparmor_userns_restricted() -> bool:
    """Return True on Linux hosts where AppArmor blocks unprivileged user namespaces."""
    try:
        return _APPARMOR_USERNS_PATH.read_text(encoding="utf-8").strip() == "1"
    except OSError:
        return False


def find_system_chromium() -> str:
    """Locate a system-installed Chrome/Chromium binary (which typically has an AppArmor profile)."""
    for name in _SYSTEM_CHROMIUM_BINS:
        found = shutil.which(name)
        if found:
            return found
    return ""


def resolve_browser_binary(configured: str = "", playwright_executable: str = "") -> str:
    """Resolve the Chromium binary to launch, preferring system Chrome under AppArmor userns restrictions."""
    if configured:
        return configured
    env_bin = os.environ.get("GEMDELEGATE_BROWSER_BINARY", "").strip()
    if env_bin:
        return env_bin
    if is_apparmor_userns_restricted():
        sys_bin = find_system_chromium()
        if sys_bin:
            return sys_bin
    if playwright_executable:
        return playwright_executable
    return find_system_chromium()


def _tail_stderr(stderr_file: Any) -> str:
    try:
        stderr_file.flush()
        stderr_file.seek(0)
        lines = [ln.strip() for ln in stderr_file.read().decode("utf-8", errors="replace").splitlines() if ln.strip()]
        return lines[-1][:300] if lines else ""
    except Exception:
        return ""


_CDP_BACKGROUND_ARGS = [
    "--disable-extensions",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
]
_DEFAULT_HEADLESS_WINDOW_SIZE = "--window-size=1440,900"


def _headless_window_size_args(
    *,
    extra_args: list[str] | None = None,
    headed: bool = True,
) -> list[str]:
    """Use a desktop viewport in headless mode so Gemini does not render its mobile layout.

    Chromium's ``--headless=new`` defaults to 800x600, which triggers Gemini's
    ``is-mobile`` layout (removing desktop selectors like ``bard-mode-menu-button``
    and concatenating mobile mode-picker text).
    """
    if headed:
        return []
    for arg in extra_args or ():
        if arg == "--window-size" or arg.startswith("--window-size="):
            return []
    return [_DEFAULT_HEADLESS_WINDOW_SIZE]


def _default_linux_dbus_address() -> str | None:
    """Return unix:path=/run/user/<uid>/bus when the Linux user D-Bus socket exists."""
    if not sys.platform.startswith("linux"):
        return None
    uid = getattr(os, "getuid", lambda: -1)()
    if uid < 0:
        return None
    bus_path = Path(f"/run/user/{uid}/bus")
    with contextlib.suppress(OSError):
        if bus_path.is_socket():
            return f"unix:path={bus_path}"
    return None


def resolve_browser_env(
    timezone: str,
    *,
    password_store: str = "auto",
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build Chromium subprocess env, auto-defaulting Linux D-Bus user bus when present."""
    resolved = dict(os.environ if env is None else env)
    resolved["TZ"] = timezone
    if (
        sys.platform.startswith("linux")
        and password_store == "auto"
        and not resolved.get("DBUS_SESSION_BUS_ADDRESS", "").strip()
    ):
        bus_addr = _default_linux_dbus_address()
        if bus_addr:
            resolved["DBUS_SESSION_BUS_ADDRESS"] = bus_addr
    return resolved


def has_missing_keyring_env(
    password_store: str = "basic",
    *,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True on Linux when password_store='auto' lacks a D-Bus session keyring env."""
    if not sys.platform.startswith("linux") or password_store != "auto":
        return False
    source_env = os.environ if env is None else env
    return not bool(source_env.get("DBUS_SESSION_BUS_ADDRESS", "").strip())


def _wayland_x11_fallback_args(
    *,
    extra_args: list[str] | None = None,
    headed: bool = True,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Force XWayland (--ozone-platform=x11) for headed CDP Chrome on Linux Wayland.

    On native Wayland, Chromium's WaylandFrameManager suspends frame production
    when the window is occluded even with --disable-backgrounding-occluded-windows,
    freezing requestAnimationFrame/BeginMainFrame and preventing deferred Gemini
    UI components (such as the model picker) from mounting.
    """
    if not headed or not sys.platform.startswith("linux"):
        return []
    for arg in extra_args or ():
        if (
            arg in {"--ozone-platform", "--ozone-platform-hint"}
            or arg.startswith("--ozone-platform=")
            or arg.startswith("--ozone-platform-hint=")
        ):
            return []
    source_env = os.environ if env is None else env
    on_wayland = (
        bool(source_env.get("WAYLAND_DISPLAY"))
        or source_env.get("XDG_SESSION_TYPE", "").strip().lower() == "wayland"
    )
    if on_wayland and source_env.get("DISPLAY"):
        return ["--ozone-platform=x11"]
    return []


def compute_launch_flags_hash(
    *,
    extra_args: list[str] | None = None,
    password_store: str = "basic",
    headed: bool = True,
) -> str:
    """Return a short deterministic digest of the non-ephemeral CDP Chrome launch flags.

    On Linux Wayland, includes ``--ozone-platform=x11`` when ambient GUI display env vars
    (``WAYLAND_DISPLAY`` / ``XDG_SESSION_TYPE=wayland`` + ``DISPLAY``) are present; status
    probes run from non-GUI shells without those env vars may therefore report stale flags
    for a running XWayland browser.
    """
    base = [a for a in BASE_LAUNCH_ARGS if password_store == "basic" or not a.startswith("--password-store=")]
    ozone = _wayland_x11_fallback_args(extra_args=extra_args, headed=headed)
    window_size = _headless_window_size_args(extra_args=extra_args, headed=headed)
    flags = [*base, *_CDP_BACKGROUND_ARGS, *ozone, *window_size, *(extra_args or ())]
    payload = "\x00".join(flags).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def has_stale_launch_flags(
    meta: BrowserMetadata,
    *,
    extra_args: list[str] | None = None,
    password_store: str = "basic",
) -> bool:
    """Return True if a running managed browser was launched with different or older flags."""
    expected = compute_launch_flags_hash(
        extra_args=extra_args,
        password_store=password_store,
        headed=meta.headed,
    )
    return meta.launch_flags_hash != expected


def build_chromium_args(
    proxy_url: str,
    extra_args: list[str] | None = None,
    remote_debugging_port: int | None = None,
    password_store: str = "basic",
    *,
    headed: bool = True,
) -> list[str]:
    base = [a for a in BASE_LAUNCH_ARGS if password_store == "basic" or not a.startswith("--password-store=")]
    args = [f"--proxy-server={proxy_url}", *base]
    if remote_debugging_port is not None:
        args.extend(
            [
                *_CDP_BACKGROUND_ARGS,
                *_wayland_x11_fallback_args(extra_args=extra_args, headed=headed),
                *_headless_window_size_args(extra_args=extra_args, headed=headed),
                "--remote-debugging-address=127.0.0.1",
                f"--remote-debugging-port={remote_debugging_port}",
            ]
        )
    if extra_args:
        args.extend(extra_args)
    return args


def patch_webrtc_preferences(profile_dir: Path) -> Path:
    prefs_path = profile_dir / "Default" / "Preferences"
    prefs_path.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {}
    if prefs_path.exists():
        with contextlib.suppress(OSError, ValueError):
            loaded = json.loads(prefs_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
    raw_webrtc = data.get("webrtc")
    webrtc: dict[str, Any] = raw_webrtc if isinstance(raw_webrtc, dict) else {}
    webrtc["ip_handling_policy"] = "disable_non_proxied_udp"
    webrtc["multiple_routes_enabled"] = False
    webrtc["nonproxied_udp_enabled"] = False
    data["webrtc"] = webrtc
    prefs_path.write_text(json.dumps(data), encoding="utf-8")
    return prefs_path


def stop_browser_process(pid: int, *, term_timeout_s: float = 3.0, kill_timeout_s: float = 1.0) -> None:
    """Terminate a browser process with SIGTERM, polling until exit and falling back to SIGKILL."""
    with contextlib.suppress(ProcessLookupError, OSError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + max(term_timeout_s, 0.0)
    while time.monotonic() < deadline:
        if not is_pid_alive(pid):
            return
        time.sleep(0.05)
    if is_pid_alive(pid):
        with contextlib.suppress(ProcessLookupError, OSError):
            os.kill(pid, signal.SIGKILL)
        kill_deadline = time.monotonic() + max(kill_timeout_s, 0.0)
        while time.monotonic() < kill_deadline:
            if not is_pid_alive(pid):
                return
            time.sleep(0.05)


def _wait_for_other_slots_to_drain(
    profile_dir: Path,
    max_concurrency: int,
    *,
    expected_self_slots: int = 1,
    timeout_s: float = 10.0,
) -> None:
    """Poll until no other concurrent slots are active before recycling a shared browser."""
    deadline = time.monotonic() + max(timeout_s, 0.0)
    while time.monotonic() < deadline:
        if active_slot_count(profile_dir, max_concurrency) <= expected_self_slots:
            return
        time.sleep(0.05)


def probe_cdp_version_info(port: int, timeout_s: float = 1.0) -> dict[str, Any]:
    """Query loopback CDP /json/version bypassing any ambient HTTP proxy env vars."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"http://127.0.0.1:{port}/json/version", timeout=timeout_s) as resp:
        info = json.loads(resp.read().decode("utf-8"))
        return info if isinstance(info, dict) else {}


def probe_cdp_targets(port: int, timeout_s: float = 1.5) -> list[dict[str, Any]]:
    """Query loopback CDP /json/list bypassing any ambient HTTP proxy env vars (read-only)."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"http://127.0.0.1:{port}/json/list", timeout=timeout_s) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, dict)]


def probe_cdp_ws_url(port: int, timeout_s: float = 1.0) -> str:
    """Query loopback CDP /json/version bypassing any ambient HTTP proxy env vars."""
    info = probe_cdp_version_info(port, timeout_s=timeout_s)
    return str(info.get("webSocketDebuggerUrl") or "")


def probe_cdp_endpoint(ws_url: str, timeout_s: float = 1.0) -> tuple[bool, str]:
    """Query loopback CDP /json/version once; return (cdp_alive, browser_version)."""
    try:
        parsed = urlparse(ws_url)
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return False, ""
    if host not in {"127.0.0.1", "localhost", "::1"} or port is None:
        return False, ""
    try:
        info = probe_cdp_version_info(port, timeout_s=timeout_s)
    except Exception:
        return False, ""
    alive = bool(info.get("webSocketDebuggerUrl"))
    version = str(info.get("Browser") or "") if alive else ""
    return alive, version


def probe_cdp_browser_version(ws_url: str, timeout_s: float = 1.0) -> str:
    """Return the Chrome/Chromium version string from loopback CDP /json/version, or ''."""
    _, version = probe_cdp_endpoint(ws_url, timeout_s=timeout_s)
    return version


def detect_process_ozone_platform(pid: int) -> str:
    """Inspect Linux /proc/<pid>/cmdline for --ozone-platform; return platform name or ''."""
    if not sys.platform.startswith("linux") or pid <= 0:
        return ""
    try:
        args = [
            a
            for a in Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", errors="replace").split("\x00")
            if a
        ]
    except OSError:
        return ""
    platform = ""
    hint = ""
    i = 0
    while i < len(args):
        arg = args[i]
        if arg.startswith("--ozone-platform="):
            val = arg.split("=", 1)[1].strip()
            if val:
                platform = val
        elif arg == "--ozone-platform" and i + 1 < len(args):
            val = args[i + 1].strip()
            if val and not val.startswith("-"):
                platform = val
                i += 1
        elif arg.startswith("--ozone-platform-hint="):
            val = arg.split("=", 1)[1].strip()
            if val:
                hint = val
        elif arg == "--ozone-platform-hint" and i + 1 < len(args):
            val = args[i + 1].strip()
            if val and not val.startswith("-"):
                hint = val
                i += 1
        i += 1
    if platform:
        return platform
    if hint:
        return f"hint:{hint}"
    return "default"


def is_cdp_endpoint_alive(ws_url: str, timeout_s: float = 1.0) -> bool:
    """Return True if the loopback CDP endpoint referenced by ws_url responds to /json/version."""
    try:
        parsed = urlparse(ws_url)
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return False
    if host not in {"127.0.0.1", "localhost", "::1"} or port is None:
        return False
    try:
        return bool(probe_cdp_ws_url(port, timeout_s=timeout_s))
    except Exception:
        return False


def check_brave_fingerprinting_note(browser_binary: str) -> str | None:
    """Return a non-fatal advisory when Brave is used, noting Shields fingerprint randomization."""
    if browser_binary and "brave" in Path(browser_binary).name.lower():
        return (
            "Brave detected: verify Shields per-session fingerprint randomization (manual test T9); "
            "set Shields to Standard or Off for gemini.google.com if canvas hashes change across restarts"
        )
    return None


def spawn_cdp_browser(
    profile_dir: Path,
    *,
    proxy_url: str,
    timezone: str,
    headed: bool,
    browser_binary: str,
    extra_args: list[str] | None,
    password_store: str = "basic",
) -> BrowserMetadata:
    patch_webrtc_preferences(profile_dir)
    exe = browser_binary
    if not exe:
        raise GemdelegateError(
            "BROWSER_LAUNCH_FAILED",
            "Chromium executable path is empty",
            "verify Playwright Chromium is installed (`playwright install chromium`)",
        )
    devtools_file = profile_dir / "DevToolsActivePort"
    with contextlib.suppress(OSError):
        devtools_file.unlink()

    args = build_chromium_args(
        proxy_url,
        extra_args,
        remote_debugging_port=0,
        password_store=password_store,
        headed=headed,
    )
    if not headed:
        args.append("--headless=new")
    args.append(f"--user-data-dir={profile_dir}")
    env = resolve_browser_env(timezone, password_store=password_store)

    stderr_log = profile_dir / "browser-stderr.log"
    stderr_fd = os.open(stderr_log, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
    stderr_fh = os.fdopen(stderr_fd, "w+b")
    try:
        proc = subprocess.Popen(
            [exe, *args],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=stderr_fh,
            start_new_session=True,
        )
        ws_url = ""
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                detail = _tail_stderr(stderr_fh)
                msg = f"Chromium exited immediately with code {proc.returncode}"
                if detail:
                    msg = f"{msg}: {detail}"
                raise GemdelegateError(
                    "BROWSER_LAUNCH_FAILED",
                    msg,
                    "install google-chrome or set browser_binary / GEMDELEGATE_BROWSER_BINARY",
                )
            if devtools_file.exists():
                lines = devtools_file.read_text(encoding="utf-8").splitlines()
                if lines and lines[0].isdigit():
                    port = int(lines[0])
                    with contextlib.suppress(Exception):
                        ws_url = probe_cdp_ws_url(port, timeout_s=1.0)
                        if ws_url:
                            break
            time.sleep(0.1)
    finally:
        stderr_fh.close()
    if not ws_url:
        stop_browser_process(proc.pid)
        raise GemdelegateError(
            "BROWSER_LAUNCH_FAILED",
            "timed out waiting for Chromium CDP endpoint",
            "verify Playwright Chromium is installed (`playwright install chromium`)",
        )
    flags_hash = compute_launch_flags_hash(
        extra_args=extra_args,
        password_store=password_store,
        headed=headed,
    )
    meta = BrowserMetadata(
        pid=proc.pid,
        ws_url=ws_url,
        proxy_url=proxy_url,
        timezone=timezone,
        headed=headed,
        launch_flags_hash=flags_hash,
        last_used_at=time.time(),
    )
    write_browser_metadata(profile_dir, meta)
    return meta


def ensure_cdp_browser(
    profile_dir: Path,
    *,
    proxy_url: str,
    timezone: str,
    headed: bool,
    browser_binary: str,
    extra_args: list[str] | None,
    max_concurrency: int = 1,
    drain_timeout_s: float = 10.0,
    password_store: str = "basic",
    profile_name: str = "",
    expected_self_slots: int = 1,
) -> BrowserMetadata:
    redacted_proxy = redact_proxy_url(proxy_url)
    display_name = profile_name or profile_dir.name
    with browser_lock(profile_dir):
        meta = read_browser_metadata(profile_dir)
        if (
            meta is not None
            and meta.proxy_url == redacted_proxy
            and meta.timezone == timezone
            and meta.headed == headed
            and is_cdp_endpoint_alive(meta.ws_url)
        ):
            if has_stale_launch_flags(meta, extra_args=extra_args, password_store=password_store):
                other_slots = active_slot_count(profile_dir, max_concurrency)
                if other_slots <= expected_self_slots and meta.pid != os.getpid():
                    print(
                        f"notice: restarting idle managed Chrome for {display_name!r} (pid={meta.pid}) "
                        "to apply updated launch flags",
                        file=sys.stderr,
                    )
                    stop_browser_process(meta.pid)
                    clear_browser_metadata(profile_dir)
                    meta = None
                else:
                    print(
                        f"warning: managed Chrome for {display_name!r} (pid={meta.pid}) was started with "
                        f"older launch flags; run `gmd browser stop --profile {display_name}` when convenient",
                        file=sys.stderr,
                    )
                    return meta
            else:
                return meta
        if meta is not None:
            _wait_for_other_slots_to_drain(
                profile_dir,
                max_concurrency,
                expected_self_slots=expected_self_slots,
                timeout_s=drain_timeout_s,
            )
            stop_browser_process(meta.pid)
            clear_browser_metadata(profile_dir)
        active_lock_pid = singleton_lock_pid(profile_dir)
        if active_lock_pid is not None:
            raise GemdelegateError(
                "PROFILE_BUSY",
                f"profile {display_name!r} is locked by an active browser process (pid={active_lock_pid})",
                "wait for `gmd login` to finish or close the Chrome/Brave window using this profile",
            )
        resolved_env = resolve_browser_env(timezone, password_store=password_store)
        if has_missing_keyring_env(password_store, env=resolved_env):
            print(
                f"warning: profile {display_name!r} uses password_store='auto' without "
                "DBUS_SESSION_BUS_ADDRESS; Chrome may not decrypt saved cookies in non-desktop/headless shells",
                file=sys.stderr,
            )
        return spawn_cdp_browser(
            profile_dir,
            proxy_url=proxy_url,
            timezone=timezone,
            headed=headed,
            browser_binary=browser_binary,
            extra_args=extra_args,
            password_store=password_store,
        )


def _pid_owns_profile_dir(pid: int, profile_dir: Path) -> bool:
    """Return True if Linux /proc/<pid>/cmdline confirms the process is using profile_dir."""
    cmdline_path = Path(f"/proc/{pid}/cmdline")
    try:
        raw = cmdline_path.read_bytes()
    except OSError:
        return False
    args = raw.decode("utf-8", errors="replace").split("\x00")
    targets = {str(profile_dir).rstrip("/"), str(profile_dir.resolve()).rstrip("/")}
    return any(arg.rstrip("/") == f"--user-data-dir={t}" for arg in args for t in targets)


def singleton_lock_pid(profile_dir: Path) -> int | None:
    """Return the live browser PID holding Chromium's SingletonLock for profile_dir, or None."""
    lock_path = profile_dir / "SingletonLock"
    try:
        target = os.readlink(lock_path)
    except OSError:
        return None
    parts = target.rsplit("-", 1)
    if len(parts) != 2 or not parts[1].isdigit():
        return None
    host, pid_str = parts
    if host != socket.gethostname():
        return None
    pid = int(pid_str)
    if pid <= 0 or pid == os.getpid() or not is_pid_alive(pid):
        return None
    return pid if _pid_owns_profile_dir(pid, profile_dir) else None


def launch_standalone_login(
    profile_dir: Path,
    *,
    url: str,
    proxy_url: str,
    timezone: str,
    timeout_s: float,
    browser_binary: str,
    extra_args: list[str] | None = None,
    password_store: str = "basic",
) -> None:
    """Launch a standalone browser without Playwright/CDP flags so Google sign-in succeeds."""
    patch_webrtc_preferences(profile_dir)
    if not browser_binary:
        raise GemdelegateError(
            "BROWSER_LAUNCH_FAILED",
            "Chromium executable path is empty",
            "install google-chrome or brave-browser, or set browser_binary / GEMDELEGATE_BROWSER_BINARY",
        )
    with browser_lock(profile_dir):
        live_pid = singleton_lock_pid(profile_dir)
        if live_pid is not None:
            stop_browser_process(live_pid)
            remaining_pid = singleton_lock_pid(profile_dir)
            if remaining_pid is not None:
                raise GemdelegateError(
                    "BROWSER_LAUNCH_FAILED",
                    f"existing browser process (pid={remaining_pid}) still holds SingletonLock for {profile_dir}",
                    "close all Chrome/Brave windows for this profile or run `gmd browser stop`",
                )
        with contextlib.suppress(OSError):
            (profile_dir / "DevToolsActivePort").unlink()
    args = build_chromium_args(proxy_url, extra_args, remote_debugging_port=None, password_store=password_store)
    args.extend([f"--user-data-dir={profile_dir}", url])
    env = resolve_browser_env(timezone, password_store=password_store)

    stderr_tmp = tempfile.TemporaryFile()
    try:
        try:
            proc = subprocess.Popen(
                [browser_binary, *args],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=stderr_tmp,
            )
        except OSError as exc:
            raise GemdelegateError(
                "BROWSER_LAUNCH_FAILED",
                f"failed to launch login browser ({browser_binary}): {exc}",
                "install google-chrome or brave-browser, or set browser_binary / GEMDELEGATE_BROWSER_BINARY",
            ) from exc
        try:
            rc = proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired as exc:
            stop_browser_process(proc.pid)
            raise GemdelegateError(
                "BROWSER_LAUNCH_FAILED",
                f"login window timed out after {timeout_s}s",
                "close the browser window after signing in to complete login",
            ) from exc
        if rc != 0:
            detail = _tail_stderr(stderr_tmp)
            msg = f"login browser exited with code {rc}"
            if detail:
                msg = f"{msg}: {detail}"
            raise GemdelegateError(
                "BROWSER_LAUNCH_FAILED",
                msg,
                "install google-chrome or brave-browser, or set browser_binary / GEMDELEGATE_BROWSER_BINARY",
            )
    finally:
        stderr_tmp.close()


def close_profile_browser(profile_dir: Path) -> None:
    with browser_lock(profile_dir):
        meta = read_browser_metadata(profile_dir)
        if meta is not None:
            stop_browser_process(meta.pid)
            clear_browser_metadata(profile_dir)
        orphan_pid = singleton_lock_pid(profile_dir)
        if orphan_pid is not None:
            stop_browser_process(orphan_pid)
        with contextlib.suppress(OSError):
            (profile_dir / "DevToolsActivePort").unlink()
        with contextlib.suppress(OSError):
            (profile_dir / ".runner-lease.json").unlink()


def shutdown_idle_browser(profile_dir: Path, max_concurrency: int) -> bool:
    with browser_lock(profile_dir):
        if active_slot_count(profile_dir, max_concurrency) == 0:
            meta = read_browser_metadata(profile_dir)
            if meta is not None:
                stop_browser_process(meta.pid)
                clear_browser_metadata(profile_dir)
            orphan_pid = singleton_lock_pid(profile_dir)
            if orphan_pid is not None:
                stop_browser_process(orphan_pid)
            with contextlib.suppress(OSError):
                (profile_dir / "DevToolsActivePort").unlink()
            with contextlib.suppress(OSError):
                (profile_dir / ".runner-lease.json").unlink()
            return True
    return False
