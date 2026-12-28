"""Shared daemon HTTP client — used by thin_cli and mcp.

Uses stdlib-only path helpers. Provides daemon discovery,
auto-start, health check, and HTTP request with retry.
"""

import http.client
import json
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from .paths import resolve_config_dir, resolve_store_path
from .const import (
    DAEMON_PORT,
    DAEMON_PORT_FILE,
    DAEMON_TOKEN_FILE,
    OPS_LOG_FILE,
)

logger = logging.getLogger(__name__)

_auth_token: str = ""
_auth_token_store: str = ""


def _load_token(store_override: str | None = None, *, force: bool = False) -> str:
    """Read the daemon auth token from .daemon.token."""
    global _auth_token, _auth_token_store
    store = resolve_store_path(store_override)
    store_key = str(store)
    if _auth_token and not force and _auth_token_store == store_key:
        return _auth_token
    _auth_token = ""
    _auth_token_store = store_key
    token_file = store / DAEMON_TOKEN_FILE
    if token_file.exists():
        try:
            _auth_token = token_file.read_text().strip()
        except OSError:
            logger.debug("Failed to read daemon auth token from %s", token_file, exc_info=True)
    return _auth_token


def http_request(
    method: str, port: int, path: str,
    body: dict | None = None, timeout: int = 30,
) -> tuple[int, dict]:
    """Send once. Only the discovery layer decides when a retry is safe."""
    headers: dict[str, str] = {}
    if _auth_token:
        headers["Authorization"] = f"Bearer {_auth_token}"
    # Propagate trace context to daemon (W3C traceparent)
    try:
        from opentelemetry.propagate import inject
        inject(headers)
    except Exception:
        logger.debug("Failed to inject trace context into daemon request", exc_info=True)
    data = None
    if body is not None:
        data = json.dumps({k: v for k, v in body.items() if v is not None})
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(data))

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, data, headers)
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read())
    finally:
        conn.close()


def http_request_with_discovery_retry(
    method: str,
    port: int,
    path: str,
    body: dict | None = None,
    *,
    store_override: str | None = None,
    timeout: int = 30,
) -> tuple[int, dict]:
    """Retry a refused connection, rejected token or safe read once.

    A write may have committed before the socket closed. In particular,
    POST /v1/flow can move a note or revert its current version.
    """
    try:
        status, result = http_request(method, port, path, body, timeout=timeout)
        if status != 401:
            return status, result
        # Authentication failed before dispatch. Refresh the correct store.
        _load_token(store_override, force=True)
    except (OSError, http.client.HTTPException) as exc:
        if method.upper() not in {"GET", "HEAD", "OPTIONS"} and not isinstance(exc, ConnectionRefusedError):
            exc.add_note("The write outcome is unknown. Check the note before retrying.")
            raise
    retry_port = get_port(store_override)
    return http_request(method, retry_port, path, body, timeout=timeout)


_warnings_shown: bool = False


def check_health(port: int) -> bool:
    """Check daemon readiness + setup in a single round-trip.

    Returns True if healthy. Prints warnings to stderr (once).
    Calls sys.exit(1) if setup is needed.
    """
    global _warnings_shown
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        headers = {}
        if _auth_token:
            headers["Authorization"] = f"Bearer {_auth_token}"
        conn.request("GET", "/v1/ready", body=None, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        if resp.status == 401:
            return False  # stale token — daemon restarted
        if resp.status != 200:
            return False
        health = json.loads(raw)
        if health.get("needs_setup"):
            print("keep is not configured. Run: keep config --setup", file=sys.stderr)
            sys.exit(1)
        if not _warnings_shown:
            for warning in health.get("warnings", []):
                print(f"Warning: {warning}", file=sys.stderr)
            _warnings_shown = True
        return True
    except SystemExit:
        raise
    except Exception:
        logger.debug("Daemon health check failed for port %s", port, exc_info=True)
        return False


def stop_daemon(store_path: Path | str, *, timeout: float = 5.0, force: bool = False) -> bool:
    """Stop a running daemon for *store_path* via SIGTERM.

    No-op if no daemon is running. Waits up to *timeout* seconds for a
    graceful shutdown. If *force* is true, escalates to SIGKILL when the
    process does not exit in time. Returns True once the daemon is gone or
    no daemon was running; returns False when the process is still alive.
    """
    store_path = Path(store_path)
    pid_file = store_path / "processor.pid"
    if not pid_file.exists():
        return True
    try:
        pid = int(pid_file.read_text().strip())
    except (ValueError, OSError):
        pid_file.unlink(missing_ok=True)
        return True

    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pid_file.unlink(missing_ok=True)
        return True
    except OSError:
        return False

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            pid_file.unlink(missing_ok=True)
            return True
        except OSError:
            return False
        time.sleep(0.2)

    if force:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pid_file.unlink(missing_ok=True)
            return True
        except OSError:
            return False

        deadline = time.monotonic() + min(timeout, 2.0)
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                pid_file.unlink(missing_ok=True)
                return True
            except OSError:
                return False
            time.sleep(0.05)

    # Leave the PID file in place while the daemon is still alive so later
    # callers do not mistake an active daemon for a stale one.
    return False


def start_daemon(store_path: Path, *, config_dir: Path | None = None) -> None:
    """Spawn daemon process."""
    cmd = [sys.executable, "-m", "keep.daemon", "--store", str(store_path)]
    log_path = store_path / OPS_LOG_FILE
    store_path.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a") as log_fd:
        kwargs: dict = {"stdout": subprocess.DEVNULL, "stderr": log_fd, "stdin": subprocess.DEVNULL}
        if sys.platform != "win32":
            kwargs["start_new_session"] = True
        else:
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        if config_dir is not None:
            kwargs["env"] = dict(os.environ, KEEP_CONFIG=str(config_dir))
        subprocess.Popen(cmd, **kwargs)


def get_port(store_override: str | None = None) -> int:
    """Get daemon port, auto-starting if needed. Loads auth token."""
    store_path = resolve_store_path(store_override)
    port_file = store_path / DAEMON_PORT_FILE

    # Load auth token for subsequent HTTP requests
    _load_token(store_override)

    # Try existing daemon
    existing_port = None
    if port_file.exists():
        try:
            existing_port = int(port_file.read_text().strip())
            if check_health(existing_port):
                return existing_port
        except (ValueError, OSError):
            pass

    # Spawn a new daemon.  Do NOT delete discovery files first — the
    # existing daemon may be alive but briefly unhealthy (heavy work,
    # slow startup).  If it still holds .processor.lock the new process
    # exits harmlessly and we retry the health check below.
    global _auth_token, _auth_token_store
    _auth_token = ""  # clear stale token
    _auth_token_store = ""
    print("Starting daemon...", file=sys.stderr)
    config_dir = resolve_config_dir(store_override)
    # When a project redirects store.path, --store alone loses that project's
    # settings. An explicit KEEP_CONFIG is already inherited by the child.
    if config_dir != store_path and not os.environ.get("KEEP_CONFIG"):
        start_daemon(store_path, config_dir=config_dir)
    else:
        start_daemon(store_path)

    # Poll for readiness.  Check both the old port (daemon may recover)
    # and any new port file written by a replacement daemon.
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        # The original daemon may have recovered — try its port first
        if existing_port is not None:
            _load_token(store_override, force=True)
            if check_health(existing_port):
                return existing_port

        # A replacement daemon writes new discovery files once its query server
        # is published. Do not return that port until /v1/ready succeeds; early
        # requests can otherwise race startup migrations and create lock storms.
        _load_token(store_override, force=True)
        if port_file.exists():
            try:
                port = int(port_file.read_text().strip())
                if port != existing_port:
                    if check_health(port):
                        return port
            except (ValueError, OSError):
                pass
        time.sleep(0.3)

    print("Error: daemon did not start in time.", file=sys.stderr)
    sys.exit(1)
