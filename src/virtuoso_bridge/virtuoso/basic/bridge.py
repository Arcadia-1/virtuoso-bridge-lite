"""VirtuosoClient – Python client for Virtuoso SKILL execution."""

from __future__ import annotations

from collections.abc import Mapping

import errno
import json
import logging
import math
import os
import re
import secrets
import shlex
import socket
import hashlib
import time
from pathlib import Path
from typing import Any, Optional

from virtuoso_bridge.env import load_vb_env
from virtuoso_bridge import daemon_auth
from virtuoso_bridge.profile import resolve_profile
from virtuoso_bridge.virtuoso.basic.composition import (
    CIW_LOG_LOCALS,
    CIW_LOG_START,
    LOST_ERROR_MESSAGE,
    ciw_log_lines,
    compose_skill_script,
)
from virtuoso_bridge.models import ExecutionStatus, VirtuosoInterface, VirtuosoResult
from virtuoso_bridge.virtuoso.docs_lookup import DocsLookup
from virtuoso_bridge.virtuoso.ops import (
    close_current_cellview as op_close_current_cellview,
    close_windows as op_close_windows,
    default_view_type_for,
    escape_skill_string,
    open_cell_view as op_open_cell_view,
    open_window as op_open_window,
    request_exit as op_request_exit,
    save_current_cellview as op_save_current_cellview,
)
from virtuoso_bridge.virtuoso.layout import LayoutOps
from virtuoso_bridge.virtuoso.library import LibraryOps
from virtuoso_bridge.virtuoso.schematic import SchematicOps
from virtuoso_bridge.virtuoso.symbol import SymbolOps

logger = logging.getLogger(__name__)

_STX = "\x02"
_NAK = "\x15"
_RECV_BUF_SIZE = 1024 * 1024
_TUNNEL_CONNECT_RETRY_DELAY = 0.2
# The daemon refuses these before transmitting anything, so resending is
# safe: another request holds the single IPC lane, or too many clients are
# connected. A poisoned/resyncing lane means the CIW is stuck and is not
# retried; waiting would only use up the caller's timeout.
_RETRYABLE_BUSY_ERRORS = (
    "BusyError: IPC lane is busy",
    "BusyError: daemon connection limit reached",
)
_BUSY_RETRY_FIRST_DELAY = 0.1
_BUSY_RETRY_MAX_DELAY = 1.0
_TUNNEL_CONNECT_GRACE_SECONDS = 3.0


class _DaemonBusyError(RuntimeError):
    """Internal signal for a verified retryable BusyError during handshake."""


def _default_remote_port(
    username: str | None = None, *, environ: Mapping[str, str] | None = None,
) -> int:
    """Stable legacy/local-forward default; automatic daemons use bind(0).

    SHA-1 provides a deterministic username mapping across Python processes,
    unlike hash(). The small range reduces accidental account collisions;
    it is neither a reservation nor an authentication boundary.
    """
    values = os.environ if environ is None else environ
    user = username or values.get("VB_REMOTE_USER", "").strip()
    if not user:
        return 65432
    digest = hashlib.sha1(user.encode("utf-8")).hexdigest()
    return 65000 + (int(digest[:8], 16) % 500)


def _path_to_posix(path: str | Path) -> str:
    return Path(path).as_posix()


def _acquire_daemon_token(ssh: Any) -> str | None:
    """Token for the daemon behind *ssh* (SSH-fetched) or the local machine.

    The token is the SSH-bootstrapped shared secret gating the daemon
    (see :mod:`virtuoso_bridge.daemon_auth`).  Fails FATAL by default: an
    unavailable token raises :class:`daemon_auth.DaemonTokenError` instead of
    silently degrading to unauthenticated legacy mode — that insecure mode
    requires the explicit ``VB_ALLOW_UNAUTHENTICATED_DAEMON=1`` opt-in (then
    None is returned).
    """
    if ssh is not None and (
        getattr(ssh, "ssh_runner", None) is not None
        or getattr(ssh, "_ssh_runner", None) is not None
    ):
        return ssh.ensure_daemon_token()
    return daemon_auth.local_token_or_raise()


def _same_verified_daemon(verified: Any, caps: dict[str, Any]) -> bool:
    """Whether signed capabilities name the daemon instance verified before.

    ``daemon_instance`` is random per daemon start, so a restarted or
    different daemon never matches and is checked again.
    """
    return (
        isinstance(verified, dict)
        and bool(caps.get("daemon_instance"))
        and verified.get("daemon_instance") == caps.get("daemon_instance")
        and verified.get("virtuoso_pid") == caps.get("virtuoso_pid")
        and bool(verified.get("daemon_user"))
    )


def _escape_skill_string(s: str) -> str:
    return escape_skill_string(s)


def _escape_for_skill_evalstring_source(s: str) -> str:
    return (
        s.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", "")
        .replace("\n", "\\n")
    )


def _load_il_skill(path: str) -> str:
    """SKILL that load()s *path* and reports the error raised inside it.

    An error inside a loaded file reaches the caller only as load's own
    "error while loading file ... at line N"; the real message goes to the
    CIW. On failure, the ``*Error*`` lines CDS.log gained during the load are
    appended to the error.
    """
    file = _escape_for_skill_evalstring_source(path)
    return (
        f"let(({CIW_LOG_LOCALS} vbRun vbErr) {CIW_LOG_START}"
        f'vbRun = errset(load("{file}") t) '
        "unless(vbRun "
        "vbErr = errset.errset "
        f"""{ciw_log_lines('rexMatchp("[*]Error[*]" vbLine)')}"""
        'error("%s%s" if(and(nth(4 vbErr) stringp(car(nth(4 vbErr)))) '
        'car(nth(4 vbErr)) sprintf(nil "%L" vbErr)) '
        'if(vbLines strcat(" | " buildString(reverse(vbLines) " | ")) ""))) '
        "car(vbRun))"
    )


# ---------------------------------------------------------------------------
# VirtuosoClient — pure SKILL execution client
# ---------------------------------------------------------------------------


def _skill_error_text(payload: str) -> str:
    """Cadence's error message from the daemon's ``errset.errset`` reply.

    The CIW handler reports a failed request as ``errset.errset`` printed
    with ``%L``, e.g. ``("car" 0 t nil ("*Error* car: argument #1 should be
    a list ..." 1))``. Its fifth element holds the message and the offending
    arguments; the result reads like the CIW: ``car: argument #1 should be a
    list ... - 1``. Other replies are returned unchanged.
    """
    from virtuoso_bridge.virtuoso.skill_output import is_single_complete_skill_list, parse_sexpr

    if not is_single_complete_skill_list(payload):
        return payload
    try:
        parsed = parse_sexpr(payload)
    except ValueError:
        return payload
    if not isinstance(parsed, list) or len(parsed) != 5:
        return payload
    detail = parsed[4]
    if not isinstance(detail, list) or not detail or not isinstance(detail[0], str):
        return payload
    message = detail[0]
    if message.startswith("*Error* "):
        message = message[len("*Error* "):]
    arguments = " ".join(_skill_value_text(value) for value in detail[1:])
    return f"{message} - {arguments}" if arguments else message


def _skill_value_text(value: Any) -> str:
    if value is None:
        return "nil"
    if value is True:
        return "t"
    if isinstance(value, list):
        return "(" + " ".join(_skill_value_text(item) for item in value) + ")"
    return str(value)

class VirtuosoClient(DocsLookup, VirtuosoInterface):
    """Virtuoso SKILL bridge using the RAMIC daemon over TCP.

    This class only handles TCP communication with the daemon.
    SSH tunnel management is handled separately by SSHClient.
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 65432,
        timeout: int = 30,
        tunnel: Any = None,
        log_to_ciw: bool = True,
        daemon_token: str | None = None,
    ) -> None:
        self._host = host
        self._port = port
        self._timeout = timeout
        self._tunnel = tunnel  # SSHClient, if provided
        self._closed = False
        self._log_to_ciw = log_to_ciw
        self._daemon_token = daemon_token
        self._daemon_caps: dict[str, Any] | None = None
        self._handshake_busy_retries = 0
        self._remote_virtuoso_pid: int | None = None
        self.layout = LayoutOps(self)
        self.library = LibraryOps(self)
        self.schematic = SchematicOps(self)
        self.symbol = SymbolOps(self)
        # Maestro imports the public client type, so defer its facade import
        # until this client instance is constructed and module initialization
        # is complete.
        from virtuoso_bridge.virtuoso.maestro.ops import MaestroOps
        from virtuoso_bridge.virtuoso.sos import SOSOps

        self.maestro = MaestroOps(self)
        self.sos = SOSOps(self)
        from virtuoso_bridge.virtuoso.dialogs import DialogOps

        self.dialogs = DialogOps(self)
        from virtuoso_bridge.virtuoso.requests import RequestOps

        self.requests = RequestOps(self)
        self._il_upload_cache: dict[str, tuple[str, str]] = {}
        # For connect retry when jump host adds latency
        self._has_jump_host = (
            bool(os.getenv("VB_JUMP_HOST", "").strip())
            or (tunnel is not None and getattr(tunnel, '_jump_host', None))
        )

    # -- factory methods ----------------------------------------------------

    @classmethod
    def from_env(
        cls,
        *,
        timeout: int = 30,
        log_to_ciw: bool = True,
        profile: str | None = None,
    ) -> "VirtuosoClient":
        """Create a VirtuosoClient from environment variables.

        If *profile* is given (e.g. ``"gpu1"``), reads ``VB_REMOTE_HOST_gpu1``
        etc.  Otherwise resolves a profile binding before falling back to the
        default unsuffixed variables.  If an SSH tunnel is already running (via
        ``virtuoso-bridge start``), connects to its port.  Otherwise creates a
        new SSHClient.
        """
        profile = resolve_profile(profile)
        load_vb_env()
        from virtuoso_bridge.transport.tunnel import SSHClient

        # Check if tunnel is already running
        if SSHClient.is_running(profile):
            state = SSHClient.read_state(profile)
            if not state:
                raise RuntimeError("Tunnel state file is missing or invalid.")
            port = state["port"]
            ssh = SSHClient.from_env(keep_remote_files=True, profile=profile)
            # Resolve discovery before choosing a credential mode. Historical
            # state contains only metadata and must not force registered auth.
            unresolved = getattr(ssh, "_discover_instances", False) and not getattr(ssh, "instance_record", None)
            token = None if unresolved else _acquire_daemon_token(ssh)
            client = cls(host="127.0.0.1", port=port, timeout=timeout, tunnel=ssh,
                         log_to_ciw=log_to_ciw, daemon_token=token)
            client._reject_cross_user_daemon_if_reachable(profile=profile, timeout=timeout)
            return client

        # No tunnel running: construct the role-aware transports, but defer
        # daemon token provisioning and identity probing until warm()/start.
        # Documentation commands use only the GUI runner and must not require
        # a reachable daemon host or create a daemon token as a side effect.
        ssh = SSHClient.from_env(keep_remote_files=True, profile=profile)
        return cls(
            host="127.0.0.1",
            port=ssh.port,
            timeout=timeout,
            tunnel=ssh,
            log_to_ciw=log_to_ciw,
        )

    @classmethod
    def local(
        cls,
        host: str = "127.0.0.1",
        port: int = 65432,
        timeout: int = 30,
    ) -> "VirtuosoClient":
        """Create a bridge for a locally running daemon.

        The daemon token is read (or created atomically, mode 0600 under a
        0700 directory) from the local ``~/.virtuoso-bridge/bridge_token`` so
        local-mode sessions get the same cross-user protection as SSH mode.
        An unusable token file raises :class:`daemon_auth.DaemonTokenError`
        unless ``VB_ALLOW_UNAUTHENTICATED_DAEMON=1`` is explicitly set.
        """
        return cls(
            host=host,
            port=port,
            timeout=timeout,
            daemon_token=daemon_auth.local_token_or_raise(),
        )

    @classmethod
    def from_tunnel(
        cls,
        tunnel: Any,
        timeout: int = 30,
        log_to_ciw: bool = True,
    ) -> "VirtuosoClient":
        """Create a bridge connected through a SSHClient."""
        token = None
        if hasattr(tunnel, "ensure_daemon_token"):
            token = tunnel.ensure_daemon_token()
        client = cls(
            host="127.0.0.1",
            port=tunnel.port,
            timeout=timeout,
            tunnel=tunnel,
            log_to_ciw=log_to_ciw,
            daemon_token=token,
        )
        # Remote tunnels only: a local SSHClient has no runner, and local
        # mode has no cross-user exposure over loopback.
        has_runner = (
            getattr(tunnel, "ssh_runner", None) is not None
            or getattr(tunnel, "_ssh_runner", None) is not None
        )
        if has_runner:
            client._reject_cross_user_daemon_if_reachable(
                profile=getattr(tunnel, "_profile", None),
                timeout=timeout,
            )
        return client

    # -- context manager ----------------------------------------------------

    def __enter__(self) -> "VirtuosoClient":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    # -- properties ---------------------------------------------------------

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        return self._port

    @property
    def remote_host(self) -> str | None:
        return getattr(self._tunnel, 'remote_host', None) if self._tunnel else None

    @property
    def is_remote(self) -> bool:
        return self._tunnel is not None

    @property
    def is_tunnel_alive(self) -> bool:
        return self._tunnel is not None and getattr(self._tunnel, 'is_tunnel_alive', False)

    @property
    def ssh_runner(self):
        """The underlying SSHRunner, for sharing with SpectreSimulator."""
        if self._tunnel is None:
            return None
        return getattr(self._tunnel, '_ssh_runner', None)

    @property
    def docs_runner(self):
        """SSH runner for documentation access (GUI/documentation host)."""
        if self._tunnel is None:
            return None
        if hasattr(self._tunnel, "gui_runner"):
            return self._tunnel.gui_runner
        return getattr(self._tunnel, '_ssh_runner', None)

    @property
    def gui_runner(self):
        """SSH runner for files and tools located on the Virtuoso GUI host."""
        return self.docs_runner

    @staticmethod
    def _is_local_host_name(host: str | None) -> bool:
        return (host or "").strip().lower() in ("localhost", "127.0.0.1", "::1")

    def _skill_finder_cache_host(self) -> str:
        """Stable cache segment for SKILL Finder / docs-search data."""
        if self._tunnel is None:
            return "local"
        gui_host = (
            getattr(self._tunnel, "gui_host", None)
            or getattr(self._tunnel, "_gui_host", None)
        )
        if gui_host is not None:
            return gui_host if not self._is_local_host_name(gui_host) else "local"
        remote_host = (
            getattr(self._tunnel, "remote_host", None)
            or getattr(self._tunnel, "_remote_host", None)
        )
        if remote_host and not self._is_local_host_name(remote_host):
            return remote_host
        return "local"

    @property
    def log_to_ciw(self) -> bool:
        return self._log_to_ciw

    @log_to_ciw.setter
    def log_to_ciw(self, value: bool) -> None:
        self._log_to_ciw = bool(value)

    @property
    def daemon_token(self) -> str | None:
        """Shared secret authenticating this client to the bridge daemon."""
        return self._daemon_token

    @daemon_token.setter
    def daemon_token(self, value: str | None) -> None:
        if value != self._daemon_token:
            # A different secret invalidates any cached handshake result.
            self._daemon_caps = None
        self._daemon_token = value

    # -- VirtuosoInterface --------------------------------------------------

    def ensure_ready(self, timeout: int = 10) -> VirtuosoResult:
        """Ensure the daemon is reachable via TCP."""
        metadata: dict[str, Any] = {}
        logger.info("ensure_ready: checking daemon at %s:%d", self._host, self._port)

        # If we have a tunnel, make sure it's up
        if self._tunnel is not None:
            try:
                self._tunnel.warm()
                if self._daemon_token is None and hasattr(self._tunnel, "daemon_token"):
                    self._daemon_token = self._tunnel.daemon_token
                metadata["tunnel_alive"] = self.is_tunnel_alive
                self._port = self._tunnel.port  # may have changed due to port auto-retry
                logger.info("ensure_ready: tunnel alive=%s, port=%d",
                            metadata["tunnel_alive"], self._port)
            except Exception as e:
                logger.warning("ensure_ready: tunnel setup failed: %s", e)
                return VirtuosoResult(
                    status=ExecutionStatus.ERROR,
                    errors=[f"Tunnel setup failed: {e}"],
                    metadata=metadata,
                )

        report = self.verify_tunnel(timeout=timeout)
        metadata["diagnostics"] = report
        errors: list[str] = []
        if not report["tcp_reachable"]:
            errors.append("TCP connection to daemon host:port failed")
        if not report["daemon_responsive"]:
            errors.append("Daemon did not respond to ping (ensure load() in CIW)")

        if errors:
            logger.warning("ensure_ready: %s", report["summary"])
            if self._tunnel and self._tunnel.setup_path and not report.get("daemon_responsive"):
                print(f'\nPlease execute in Virtuoso CIW: load("{self._tunnel.setup_path}")\n')
            return VirtuosoResult(status=ExecutionStatus.ERROR, errors=errors, metadata=metadata)
        logger.info("ensure_ready: %s", report["summary"])
        return VirtuosoResult(status=ExecutionStatus.SUCCESS, metadata=metadata)

    def warm_remote_session(self, timeout: int = 10) -> VirtuosoResult:
        """Warm up remote transports without requiring the daemon to answer."""
        if self._tunnel is None:
            return VirtuosoResult(status=ExecutionStatus.SUCCESS)
        try:
            self._tunnel.warm(timeout=timeout)
            if self._daemon_token is None and hasattr(self._tunnel, "daemon_token"):
                self._daemon_token = self._tunnel.daemon_token
            self._port = self._tunnel.port
            return VirtuosoResult(
                status=ExecutionStatus.SUCCESS,
                metadata={"tunnel_alive": self.is_tunnel_alive},
            )
        except Exception as e:
            return VirtuosoResult(
                status=ExecutionStatus.ERROR,
                errors=[str(e)],
            )

    def _reject_cross_user_daemon_if_reachable(
        self,
        *,
        profile: str | None,
        timeout: int = 5,
    ) -> None:
        """Refuse to hand out a client whose daemon belongs to someone else.

        check_daemon_user never raises: an unreachable daemon skips the check
        (normal pre-load state), while a reachable daemon that cannot prove
        its owner — or that belongs to a different user — comes back with
        ok=False and we hard-fail here.
        """
        from virtuoso_bridge.daemon_guard import OVERRIDE_ENV, check_daemon_user

        remote_cache_path = getattr(self._tunnel, "remote_cache_path", None)
        cache = remote_cache_path() if callable(remote_cache_path) else None
        caps = self._signed_handshake(timeout)
        if cache is not None and caps is not None and _same_verified_daemon(
            daemon_auth.read_remote_cache(cache).get("verified"), caps,
        ):
            # This exact daemon instance, signed with our token, was verified
            # before: skip the SSH owner lookup.
            return

        check = check_daemon_user(self, profile=profile, timeout=timeout)
        if (
            check.ok and not check.skipped and cache is not None and caps is not None
            and check.daemon_user and check.daemon_user == check.expected_user
        ):
            daemon_auth.update_remote_cache(cache, verified={
                "daemon_instance": caps.get("daemon_instance"),
                "virtuoso_pid": caps.get("virtuoso_pid"),
                "daemon_user": check.daemon_user,
            })
        if not check.ok and check.busy:
            raise RuntimeError(
                f"Virtuoso daemon is busy: {check.error}. Retry once the CIW is "
                "idle or its dialog is closed; `virtuoso-bridge status` shows the lane."
            )
        if not check.ok:
            if not check.expected_user or not check.daemon_user:
                raise RuntimeError(
                    f"Virtuoso daemon identity check failed: {check.error}. "
                    "Identity is unconfirmed, not a confirmed user mismatch. "
                    "Check plain SSH latency/authentication (including server reverse DNS) "
                    "and the CIW state; increase the client timeout or eval/load --timeout "
                    "for a slow healthy connection. Keep identity checks enabled."
                )
            raise RuntimeError(
                f"Virtuoso daemon identity check failed: {check.error}. "
                f"If the daemon is genuinely busy, retry once the CIW is idle; "
                f"set {OVERRIDE_ENV}=1 only if this cross-user connection is "
                f"intentional."
            )

    def _signed_handshake(self, timeout: float) -> dict[str, Any] | None:
        """The daemon's signed capabilities, or None.

        A token from the local cache that the daemon rejects, or that could
        not be checked because the daemon did not answer, is replaced by one
        fetched over SSH.
        """
        from_cache = getattr(self._tunnel, "daemon_token_from_cache", False)
        try:
            caps = self._ensure_daemon_capabilities(time.monotonic() + timeout)
        except daemon_auth.DaemonAuthError:
            if not from_cache:
                return None
            self.daemon_token = self._tunnel.refresh_daemon_token()
            try:
                caps = self._ensure_daemon_capabilities(time.monotonic() + timeout)
            except (daemon_auth.DaemonAuthError, _DaemonBusyError, OSError):
                return None
        except _DaemonBusyError:
            return None
        except OSError:
            if from_cache:
                self.daemon_token = self._tunnel.refresh_daemon_token()
            return None
        return caps if caps.get("auth") == "on" else None

    def handshake_virtuoso_pid(self, timeout: float = 5) -> int | None:
        """Virtuoso PID from the daemon's signed capability handshake.

        The handshake is answered by the daemon itself, not through the CIW,
        so it works while a request runs or a dialog blocks the CIW. Returns
        None when the handshake is not signed (auth off) or carries no PID.
        Authentication failures propagate.
        """
        caps = self._ensure_daemon_capabilities(time.monotonic() + timeout)
        pid = caps.get("virtuoso_pid")
        if caps.get("auth") != "on" or not isinstance(pid, int):
            return None
        return pid

    @property
    def remote_virtuoso_pid(self) -> int | None:
        """PID of the remote Virtuoso instance, once :meth:`get_virtuoso_pid`
        has run (None before that)."""
        return self._remote_virtuoso_pid

    def get_virtuoso_pid(self, timeout: int | None = None) -> int | None:
        """PID of the Virtuoso process executing this client's SKILL.

        Asked via ``ipcGetPid()`` through the token-authenticated channel, so
        once authentication has succeeded the answer belongs to the daemon
        that proved it holds your bridge token — a squatted port cannot
        produce one.  The value is cached for the client's lifetime and is
        what ``daemon_guard`` cross-checks over SSH (``ps -o user=``).
        """
        if self._remote_virtuoso_pid is not None:
            return self._remote_virtuoso_pid
        result = self.execute_skill("ipcGetPid()", timeout=timeout if timeout is not None else 10)
        if result.status != ExecutionStatus.SUCCESS:
            return None
        raw = (result.output or "").strip().strip('"')
        if raw.isdigit():
            self._remote_virtuoso_pid = int(raw)
        return self._remote_virtuoso_pid

    # -- SKILL execution ----------------------------------------------------

    def execute_skill(
        self,
        skill_code: str,
        timeout: Optional[float] = None,
        *,
        retry_connect: bool = True,
    ) -> VirtuosoResult:
        """Execute once, optionally protected by a read-only shared-CIW guard.

        Enable protection with ``client.dialogs.enable_guard()``. A preexisting
        or unidentifiable dialog prevents transmission. Human actions can race
        the preflight; failed in-flight operations are never replayed by the
        guard. ``enable_guard(protect_inflight=True)`` uses recoverable requests
        with no daemon SIGINT timer; preflight-only/legacy mode is unchanged.

        A request that calls ``maeRunSimulation`` is first checked by the
        Maestro run guard (``VB_MAESTRO_GUARD``); a refused request is not
        sent and returns an error with ``metadata["maestro_run_guard"]``.
        """
        if "maeRunSimulation" in skill_code:
            from virtuoso_bridge.virtuoso.maestro.guard import maestro_run_refusal
            started = time.monotonic()
            reason = maestro_run_refusal(self, skill_code)
            if reason:
                return VirtuosoResult(
                    status=ExecutionStatus.ERROR, errors=[reason],
                    metadata={"maestro_run_guard": True, "request_sent": False,
                              "outcome": "not_started"},
                    execution_time=time.monotonic() - started)
        if not self.dialogs.enabled:
            return self._execute_skill_unguarded(skill_code, timeout, retry_connect=retry_connect)
        started = time.monotonic()
        budget = timeout if timeout is not None else self._timeout
        if isinstance(budget, bool) or budget <= 0 or not math.isfinite(budget):
            raise ValueError("timeout must be positive and finite")
        blocked = self.dialogs.preflight(timeout=budget)
        if blocked is not None:
            blocked.execution_time = time.monotonic() - started
            return blocked
        remaining = budget - (time.monotonic() - started)
        if remaining <= 0:
            return VirtuosoResult(status=ExecutionStatus.ERROR,
                                  errors=["Dialog preflight exhausted the request budget"],
                                  metadata={"request_sent": False, "outcome": "not_started"},
                                  execution_time=time.monotonic() - started)
        if self.dialogs.protect_inflight:
            result = self.requests._execute(skill_code, started + budget)
            result.execution_time = time.monotonic() - started
            return result
        # The legacy connect retry includes ECONNRESET after transmission.
        # Shared mode must not replay a possibly accepted write request.
        result = self._execute_skill_unguarded(skill_code, remaining, retry_connect=False)
        result = self.dialogs.annotate_failure(
            result, timeout=max(0, budget - (time.monotonic() - started)),
        )
        result.execution_time = time.monotonic() - started
        return result

    def _execute_skill_unguarded(
        self, skill_code: str, timeout: Optional[float] = None, *, retry_connect: bool = True,
    ) -> VirtuosoResult:
        """Execute SKILL code in Virtuoso via the RAMIC Bridge daemon.

        Set ``retry_connect=False`` for non-idempotent operations that must
        never be resent after a connection failure.
        """
        effective_timeout = timeout if timeout is not None else self._timeout

        start_time = time.monotonic()
        deadline = start_time + effective_timeout
        connect_deadline = start_time
        if retry_connect and self._has_jump_host:
            connect_deadline = min(
                deadline,
                start_time + _TUNNEL_CONNECT_GRACE_SECONDS,
            )

        logger.debug("execute_skill %s:%d timeout=%g skill=%s",
                      self._host, self._port, effective_timeout, skill_code[:120])

        busy_retries = 0
        busy_delay = _BUSY_RETRY_FIRST_DELAY
        try:
            while True:
                if time.monotonic() >= deadline:
                    raise socket.timeout
                try:
                    self._handshake_busy_retries = 0
                    raw_response = self._execute_skill_once(
                        skill_code,
                        effective_timeout,
                        deadline,
                    )
                    busy_retries += self._handshake_busy_retries
                    self._handshake_busy_retries = 0
                    elapsed = time.monotonic() - start_time
                    result = self._parse_response(raw_response, elapsed)
                    if (
                        result.status == ExecutionStatus.ERROR
                        and result.errors
                        and result.errors[0] in _RETRYABLE_BUSY_ERRORS
                        and time.monotonic() + busy_delay < deadline
                    ):
                        busy_retries += 1
                        time.sleep(busy_delay)
                        busy_delay = min(busy_delay * 2, _BUSY_RETRY_MAX_DELAY)
                        continue
                    if busy_retries:
                        result.metadata["busy_retries"] = busy_retries
                    logger.debug("execute_skill OK (%.3fs)", elapsed)
                    return result
                except ConnectionRefusedError:
                    now = time.monotonic()
                    if now >= deadline:
                        raise socket.timeout
                    if now >= connect_deadline:
                        raise
                    logger.debug("Connection refused, retrying (deadline in %.1fs)",
                                 connect_deadline - now)
                    time.sleep(min(_TUNNEL_CONNECT_RETRY_DELAY, connect_deadline - now))
                except OSError as exc:
                    now = time.monotonic()
                    if now >= deadline:
                        raise socket.timeout from exc
                    if not self._should_retry_tunnel_connect(exc, now, connect_deadline):
                        raise
                    logger.debug("OSError %s, retrying (deadline in %.1fs)",
                                 exc, connect_deadline - now)
                    time.sleep(min(_TUNNEL_CONNECT_RETRY_DELAY, connect_deadline - now))

        except daemon_auth.DaemonAuthError as exc:
            elapsed = time.monotonic() - start_time
            logger.warning("Daemon authentication failed: %s", exc)
            return VirtuosoResult(
                status=ExecutionStatus.ERROR,
                errors=[f"Bridge authentication failed: {exc}"],
                execution_time=elapsed,
            )
        except socket.timeout:
            elapsed = time.monotonic() - start_time
            logger.warning("Socket timeout connecting to %s:%d after %gs",
                           self._host, self._port, effective_timeout)
            return VirtuosoResult(
                status=ExecutionStatus.ERROR,
                errors=[f"Socket timeout after {effective_timeout}s"],
                execution_time=elapsed,
            )
        except ConnectionRefusedError:
            elapsed = time.monotonic() - start_time
            logger.warning("Connection refused to %s:%d (no daemon?)",
                           self._host, self._port)
            hint = "Ensure the RAMIC Bridge daemon is running in Virtuoso."
            if self._host in ("127.0.0.1", "localhost", "::1"):
                hint += (" For a remote Virtuoso, the local SSH tunnel may be down: "
                         "check with `virtuoso-bridge status`, restore it with "
                         "`virtuoso-bridge start`.")
            return VirtuosoResult(
                status=ExecutionStatus.ERROR,
                errors=[f"Connection refused to {self._host}:{self._port}. {hint}"],
                execution_time=elapsed,
            )
        except OSError as exc:
            elapsed = time.monotonic() - start_time
            logger.warning("Socket error connecting to %s:%d: %s",
                           self._host, self._port, exc)
            return VirtuosoResult(
                status=ExecutionStatus.ERROR,
                errors=[f"Socket error: {exc}"],
                execution_time=elapsed,
            )

    def test_connection(self, timeout: int = 10) -> bool:
        """Test whether the daemon is reachable."""
        result = self.execute_skill("1+1", timeout=timeout)
        return result.status == ExecutionStatus.SUCCESS

    def verify_tunnel(self, timeout: int = 5) -> dict[str, Any]:
        """Diagnose connectivity."""
        logger.info("verify_tunnel: probing %s:%d (timeout=%ds)", self._host, self._port, timeout)
        report: dict[str, Any] = {
            "tunnel_process_alive": None,
            "tcp_reachable": False,
            "daemon_responsive": False,
            "daemon_output": "",
            "summary": "",
        }

        if self._tunnel is not None and self.ssh_runner is not None:
            report["tunnel_process_alive"] = self.is_tunnel_alive

        result = self.execute_skill("1+1", timeout=timeout)
        report["daemon_responsive"] = result.status == ExecutionStatus.SUCCESS
        report["daemon_output"] = result.output
        report["tcp_reachable"] = not any(
            err.startswith("Connection refused to ") or err.startswith("Socket error:")
            for err in result.errors
        )

        parts: list[str] = []
        if report["tunnel_process_alive"] is True:
            parts.append("tunnel: alive")
        elif report["tunnel_process_alive"] is False:
            parts.append("tunnel: DEAD")
        else:
            parts.append("tunnel: none (no SSH in local mode)" if self._tunnel is not None
                         else "tunnel: not managed by this client")
        parts.append(
            f"tcp {self._host}:{self._port}: "
            + ("OK" if report["tcp_reachable"] else "UNREACHABLE")
        )
        parts.append("daemon: " + ("OK" if report["daemon_responsive"] else "NO RESPONSE"))
        report["summary"] = " | ".join(parts)
        if result.errors:
            logger.warning("verify_tunnel: %s errors=%s", report["summary"], result.errors)
        else:
            logger.info("verify_tunnel: %s", report["summary"])
        return report

    # -- cellview operations ------------------------------------------------

    def open_cell_view(self, lib: str, cell: str, *, view: str | None = None,
                       view_type: str | None = None, mode: str = "a",
                       timeout: int | None = None) -> VirtuosoResult:
        effective_timeout = timeout if timeout is not None else self._timeout
        actual_view = view or "layout"
        actual_view_type = view_type or default_view_type_for(actual_view)
        skill = op_open_cell_view(
            lib,
            cell,
            view=actual_view,
            view_type=actual_view_type,
            mode=mode,
        )
        return self.execute_skill(skill, timeout=effective_timeout)

    def open_window(self, lib: str, cell: str, *, view: str = "schematic",
                    view_type: str | None = None, timeout: int | None = None,
                    show_hierarchy: bool = True) -> VirtuosoResult:
        """Open (or raise) a window; a new layout window shows all levels.

        ``show_hierarchy=False`` keeps Virtuoso's own stop level for a layout
        window this call opens. A window already open is never changed.
        """
        effective_timeout = timeout if timeout is not None else self._timeout
        skill = op_open_window(lib, cell, view=view, view_type=view_type,
                               show_hierarchy=show_hierarchy)
        return self.execute_skill(skill, timeout=effective_timeout)

    def close_windows(self, lib: str | None = None, cell: str | None = None,
                      view: str | None = None, *, unsaved: str = "refuse",
                      timeout: int | None = None) -> VirtuosoResult:
        """Close matching cellview windows without raising a Save Changes dialog.

        ``unsaved="refuse"`` (default) closes nothing if a matching cellview
        has unsaved changes and reports them; ``unsaved="save"`` saves them
        first. ``unsaved="discard"`` purges the modified matching cellviews,
        invalidating their database handles and clearing undo checkpoints for
        earlier edits, including other cellviews.
        The output is the number of windows closed.
        """
        effective_timeout = timeout if timeout is not None else self._timeout
        skill = op_close_windows(lib, cell, view, unsaved=unsaved)
        return self.execute_skill(skill, timeout=effective_timeout, retry_connect=False)

    def request_exit(self, *, display_resources: str, unsaved: str = "refuse",
                     display_path: str | Path | None = None,
                     timeout: int | None = None) -> VirtuosoResult:
        """Request exit of this Virtuoso, retaining ordinary exit hooks.

        Display resources must explicitly be saved to ``display_path`` or
        discarded. Cellviews default to refusing unsaved edits; ``save`` and
        ``discard`` apply to all open cellviews, including non-window handles.
        A successful reply has ``metadata.exit_state="requested"``: a hook
        may still cancel or block exit. Do not retry an uncertain request.
        """
        skill = op_request_exit(
            display_resources=display_resources, unsaved=unsaved,
            display_path=os.fspath(display_path) if display_path is not None else None,
        )
        effective_timeout = timeout if timeout is not None else self._timeout
        result = self.execute_skill(skill, timeout=effective_timeout, retry_connect=False)
        result.metadata["exit_state"] = (
            "requested" if result.status == ExecutionStatus.SUCCESS else
            "not_started" if result.metadata.get("request_sent") is False else "unknown"
        )
        return result

    def save_current_cellview(self, timeout: int | None = None) -> VirtuosoResult:
        effective_timeout = timeout if timeout is not None else self._timeout
        return self.execute_skill(op_save_current_cellview(), timeout=effective_timeout)

    def close_current_cellview(self, timeout: int | None = None) -> VirtuosoResult:
        effective_timeout = timeout if timeout is not None else self._timeout
        return self.execute_skill(op_close_current_cellview(), timeout=effective_timeout)

    def get_current_design(self, timeout: int | None = None) -> tuple[str | None, str | None, str | None]:
        from virtuoso_bridge.virtuoso.skill_output import parse_sexpr

        effective_timeout = timeout if timeout is not None else self._timeout
        skill = (
            "let((cv) cv = geGetEditCellView() "
            "if(cv list(cv~>libName cv~>cellName cv~>viewName) nil))"
        )
        result = self.execute_skill(skill, timeout=effective_timeout)
        if result.status != ExecutionStatus.SUCCESS:
            return None, None, None
        output = (result.output or "").strip()
        if not output or output.lower() == "nil":
            return None, None, None
        try:
            parsed = parse_sexpr(output)
        except ValueError:
            return None, None, None
        if not isinstance(parsed, list) or len(parsed) != 3:
            return None, None, None
        lib = parsed[0] if isinstance(parsed[0], str) and parsed[0] else None
        cell = parsed[1] if isinstance(parsed[1], str) and parsed[1] else None
        view = parsed[2] if isinstance(parsed[2], str) and parsed[2] else None
        return lib, cell, view

    # -- screenshot -------------------------------------------------------------

    def list_windows(self, timeout: int | None = None) -> list[dict[str, str]]:
        """Return a list of all open Virtuoso windows.

        Each entry has keys: ``num`` and ``name`` (raw from ``hiGetWindowName``).
        """
        effective_timeout = timeout if timeout is not None else self._timeout
        # Use "|" as delimiter — tab/newline get escaped in the SKILL→Python path.
        # Guard against windows whose hiGetWindowName returns nil (e.g. some
        # transient sub-forms).  Previously we wrapped with errset() but that
        # only catches actual errors, not a nil-valued success — sprintf %s
        # on nil then raised and blew away the entire accumulated result.
        skill = r'''
let((result winName ciwNum)
  result = ""
  ciwNum = -1
  let((ciw)
    ciw = hiGetCIWindow()
    when(ciw
      ciwNum = ciw~>windowNum
      winName = hiGetWindowName(ciw)
      when(stringp(winName)
        result = strcat(result sprintf(nil "%d|%s;" ciwNum winName)))))
  foreach(w hiGetWindowList()
    when(w~>windowNum != ciwNum
      let((nm) nm = hiGetWindowName(w)
        when(stringp(nm)
          result = strcat(result sprintf(nil "%d|%s;" w~>windowNum nm))))))
  result)
'''
        r = self.execute_skill(skill, timeout=effective_timeout)
        windows: list[dict[str, str]] = []
        if r.status != ExecutionStatus.SUCCESS or not r.output:
            return windows
        raw = r.output.strip().strip('"')
        # Decode SKILL octal escapes like \256 → ®
        raw = re.sub(r'\\(\d{3})', lambda m: chr(int(m.group(1), 8)), raw)
        for entry in raw.split(";"):
            entry = entry.strip()
            if not entry:
                continue
            parts = entry.split("|", 1)
            if len(parts) < 2:
                continue
            windows.append({
                "num": parts[0],
                "name": parts[1],
            })
        return windows

    def screenshot(
        self,
        output: str | Path | None = None,
        *,
        target: str | int = "ciw",
        timeout: int | None = None,
    ) -> VirtuosoResult:
        """Take a screenshot of a Virtuoso window and download it locally.

        Args:
            output: Local path for the screenshot. Uses the user artifact
                screenshots directory if *None*.
            target: ``"ciw"`` (default), ``"current"``, a view name like
                ``"schematic"``/``"layout"``/``"maestro"``, or an integer
                window number.
        """
        from virtuoso_bridge.transport.remote_paths import (
            default_virtuoso_bridge_dir,
            resolve_client_id,
            resolve_remote_scratch_root,
            resolve_remote_username,
        )

        if isinstance(target, bool):
            raise ValueError("target must be a window name or integer window number, not bool")

        effective_timeout = timeout if timeout is not None else self._timeout

        # Build SKILL expression that resolves the target window
        if target == "ciw":
            win_expr = "hiGetCIWindow()"
        elif target == "current":
            win_expr = "hiGetCurrentWindow()"
        elif isinstance(target, int):
            win_expr = (
                f"let((ciw found) ciw=hiGetCIWindow() "
                f"if(ciw && ciw~>windowNum=={target} found=ciw "
                f"foreach(w hiGetWindowList() when(w~>windowNum=={target} found=w))) found)"
            )
        else:
            escaped_view = _escape_skill_string(str(target))
            win_expr = (
                f'let((found) foreach(w hiGetWindowList() '
                f'when(w~>cellView && w~>cellView~>viewName=="{escaped_view}" found=w)) found)'
            )

        # Remote path on the GUI host (where Virtuoso renders and writes the image)
        runner = self.gui_runner
        configured_user: str | None = None
        for candidate in (
            getattr(runner, "user", None) if runner is not None else None,
            getattr(self._tunnel, "remote_user", None) if self._tunnel else None,
            getattr(self._tunnel, "_remote_user", None) if self._tunnel else None,
        ):
            if isinstance(candidate, str) and candidate.strip():
                configured_user = candidate.strip()
                break
        username = resolve_remote_username(
            configured_user=configured_user,
            runner=runner,
        )
        scratch_root = resolve_remote_scratch_root(
            runner, error_context="screenshot capture"
        )
        client_id = resolve_client_id(getattr(self._tunnel, "_profile", None)) if self._tunnel else None
        screenshot_dir = default_virtuoso_bridge_dir(
            username, "screenshots", client_id, root=scratch_root
        )
        if runner is not None:
            runner.run_command(f"mkdir -p {shlex.quote(screenshot_dir)}")
        else:
            local_dir = Path(screenshot_dir).expanduser().resolve()
            local_dir.mkdir(parents=True, exist_ok=True)
            screenshot_dir = local_dir.as_posix()

        from datetime import datetime
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        label = re.sub(r"[^A-Za-z0-9._-]+", "_", str(target))
        label = re.sub(r"\.{2,}", "_", label).strip("._") or "window"
        remote_path = f"{screenshot_dir}/{label}_{stamp}.png"
        escaped_path = _escape_skill_string(remote_path)

        skill = (
            f'let((w) w={win_expr} '
            f'if(w '
            f'if(hiWindowSaveImage(?target w ?path "{escaped_path}" ?format "png" ?toplevel t) '
            f'"ok" "error: image save failed") '
            f'"error: window not found"))'
        )
        r = self.execute_skill(skill, timeout=effective_timeout)
        if r.status != ExecutionStatus.SUCCESS:
            return r
        save_output = (r.output or "").strip().strip('"')
        if save_output == "error: window not found":
            return VirtuosoResult(
                status=ExecutionStatus.ERROR,
                errors=[f"Window not found: {target}"],
                execution_time=r.execution_time,
            )
        if save_output in ("error: image save failed", "nil", ""):
            return VirtuosoResult(
                status=ExecutionStatus.ERROR,
                errors=[f"hiWindowSaveImage failed for target {target!r}: {remote_path}"],
                execution_time=r.execution_time,
            )

        # Download from the GUI host where Virtuoso wrote the image
        filename = f"{label}_{stamp}.png"
        if output is None:
            from virtuoso_bridge.runtime_paths import artifact_dir
            output = artifact_dir("screenshots") / filename
        else:
            output = Path(output)
            if output.is_dir():
                output = output / filename
        if runner is not None:
            tunnel_download_runner = (
                getattr(self._tunnel, "deployment_runner", None)
                if self._tunnel is not None and getattr(self._tunnel, "ssh_runner", None) is not None
                else None
            )
            if tunnel_download_runner is not None and runner is tunnel_download_runner:
                return self.download_file(remote_path, output, timeout=effective_timeout)
            if hasattr(runner, "download"):
                started = time.perf_counter()
                output.parent.mkdir(parents=True, exist_ok=True)
                dl = runner.download(
                    remote_path,
                    output,
                    recursive=False,
                    timeout=effective_timeout,
                )
                elapsed = time.perf_counter() - started
                if dl.returncode != 0:
                    return VirtuosoResult(
                        status=ExecutionStatus.ERROR,
                        errors=[dl.stderr.strip() or f"Failed to download {remote_path}"],
                        execution_time=elapsed,
                        metadata={"remote_path": remote_path, "local_path": str(output)},
                    )
                return VirtuosoResult(
                    status=ExecutionStatus.SUCCESS,
                    output=str(output),
                    execution_time=elapsed,
                    metadata={"remote_path": remote_path, "local_path": str(output)},
                )
        return self.download_file(remote_path, output, timeout=effective_timeout)

    def ciw_print(self, message: str, timeout: int | None = None) -> VirtuosoResult:
        effective_timeout = timeout if timeout is not None else self._timeout
        escaped = _escape_skill_string(message)
        return self.execute_skill(f'printf("%s\\n" "{escaped}")', timeout=effective_timeout)

    def ciw_log(self, skill_code: str, timeout: int | None = None) -> VirtuosoResult:
        effective_timeout = timeout if timeout is not None else self._timeout
        return self.execute_skill(skill_code, timeout=effective_timeout)

    def fetch(self, expr: str, fields: list[str], *,
              timeout: int | None = None) -> list[dict]:
        """Run a SKILL expression that returns a **list of objects** and
        extract the given ``~>slot`` names from each element, all in a
        single round-trip.

        This is the batch alternative to per-attribute access.  Instead
        of N round-trips::

            # Slow — each attribute access is one network call.
            sel = client.execute_skill("geGetSelSet()")   # "db:0x..."
            for o in each_inst:                           # N × 3 calls
                name     = client.execute_skill(f"{o}~>name")
                cellName = client.execute_skill(f"{o}~>cellName")
                objType  = client.execute_skill(f"{o}~>objType")

        do a single call that pulls every field for every element::

            objs = client.fetch("geGetSelSet()",
                                ["objType", "cellName", "name"])
            # [{"objType": "inst", "cellName": "nch_mac", "name": "M1"},
            #  {"objType": "inst", "cellName": "pch_mac", "name": "M2"},
            #  ...]
            print(objs[0]["name"])

        Values are decoded with SKILL s-expression rules: quoted
        strings are unquoted/unescaped, ``nil`` → ``None``, ``t`` →
        ``True``, nested lists → nested Python lists, and bare atoms
        (numbers / symbols) are returned as their original string so
        the caller can coerce as needed.

        Use :meth:`fetch_one` for single-object expressions.
        """
        # Late import: the parser lives under maestro/reader but is
        # pure and general.  Keeping the import local avoids
        # constructing the wider maestro package at module load.
        from virtuoso_bridge.virtuoso.maestro.reader._parse_skill import (
            _parse_sexpr,
        )
        slots = " ".join(f"o~>{f}" for f in fields)
        sk = f"mapcar(lambda((o) list({slots})) {expr})"
        raw = self.execute_skill(sk, timeout=timeout).output or ""
        parsed = _parse_sexpr(raw.strip())
        if not isinstance(parsed, list):
            return []
        return [
            dict(zip(fields, row))
            for row in parsed
            if isinstance(row, list)
        ]

    def fetch_one(self, expr: str, fields: list[str], *,
                  timeout: int | None = None) -> dict:
        """Single-object variant of :meth:`fetch`.  Wraps ``expr`` in
        a one-element ``list(...)`` and returns the first dict (or an
        empty dict if the expression yielded nothing).

        Example::

            cv = client.fetch_one("geGetEditCellView()",
                                  ["libName", "cellName", "viewName"])
            # {"libName": "PLAYGROUND", "cellName": "AMP", "viewName": "schematic"}
        """
        rows = self.fetch(f"list({expr})", fields, timeout=timeout)
        return rows[0] if rows else {}

    def run_shell_command(self, cmd: str, timeout: int | None = None) -> VirtuosoResult:
        """Run a csh command in the Virtuoso process's environment.

        ``output`` is the command's stdout and stderr; a non-zero exit status
        is an ERROR result. The command is written verbatim to a temp script
        that a csh subshell sources, so quoting reaches csh unchanged, and its
        output goes through a private temp file because SKILL's ``csh()`` only
        returns t/nil.
        """
        from virtuoso_bridge.virtuoso.skill_output import parse_sexpr

        effective_timeout = timeout if timeout is not None else self._timeout
        escaped = _escape_for_skill_evalstring_source(cmd)
        vb_dir = f"/tmp/vb_shell_{secrets.token_hex(12)}"
        skill = (
            "let((vbDir vbScript vbOut vbOk vbPort vbLine vbText) "
            f'vbDir = "{vb_dir}" '
            'if(csh(strcat("umask 077; mkdir -m 700 " vbDir)) then '
            'vbScript = strcat(vbDir "/cmd") '
            'vbOut = strcat(vbDir "/out") '
            "vbPort = outfile(vbScript) "
            "if(vbPort then "
            f'fprintf(vbPort "%s\\n" "{escaped}") '
            "close(vbPort) "
            'vbOk = csh(strcat("umask 077; ( source " vbScript " ) >& " vbOut)) '
            'vbText = "" '
            "when(vbPort = infile(vbOut) "
            "while(gets(vbLine vbPort) vbText = strcat(vbText vbLine)) "
            "close(vbPort)) "
            "else "
            'vbOk = nil vbText = "failed to open private shell command script") '
            "when(isFile(vbScript) deleteFile(vbScript)) "
            "when(isFile(vbOut) deleteFile(vbOut)) "
            "deleteDir(vbDir) "
            "list(if(vbOk t nil) vbText) "
            'else list(nil "failed to create private temp directory")))'
        )
        result = self.execute_skill(skill, timeout=effective_timeout)
        if result.status != ExecutionStatus.SUCCESS:
            return result
        try:
            parsed = parse_sexpr((result.output or "").strip())
        except ValueError:
            parsed = None
        if not isinstance(parsed, list) or len(parsed) != 2:
            return VirtuosoResult(
                status=ExecutionStatus.ERROR,
                errors=[f"Shell command returned malformed output: {result.output!r}"],
                metadata={"cmd": cmd},
                execution_time=result.execution_time,
            )
        succeeded, text = parsed[0] is True, parsed[1] if isinstance(parsed[1], str) else ""
        if not succeeded:
            last = text.strip().splitlines()[-1] if text.strip() else ""
            return VirtuosoResult(
                status=ExecutionStatus.ERROR,
                output=text,
                errors=[f"Shell command failed: {cmd}" + (f" ({last})" if last else "")],
                metadata={"cmd": cmd},
                execution_time=result.execution_time,
            )
        return VirtuosoResult(
            status=ExecutionStatus.SUCCESS,
            output=text,
            metadata={"cmd": cmd},
            execution_time=result.execution_time,
        )

    # -- X11 dialog recovery (bypasses SKILL channel) ----------------------

    def dismiss_dialog(self, display: str | None = None, *, allow_legacy_bulk: bool = False) -> list[dict]:
        """Explicit opt-in legacy bulk dismissal, refused in shared mode.

        Prefer read-only ``dialogs.inspect()``. This legacy action can affect
        human/unrelated dialogs and must not be used as implicit recovery.
        """
        if self.dialogs.enabled:
            return [{"error": "Bulk dismissal is refused while the shared CIW guard is enabled; user dialogs must be preserved."}]
        if not allow_legacy_bulk:
            return [{"error": "Bulk dismissal requires explicit allow_legacy_bulk=True. Prefer dialogs.inspect() and an authorized explicit window/action."}]
        load_vb_env()
        from virtuoso_bridge.virtuoso import x11
        runner = self.gui_runner
        if runner is None:
            # Local mode: x11.dismiss_dialogs accepts runner=None and runs
            # the helper as a local subprocess.  user is only used to
            # namespace the remote /tmp helper copy; in local mode it is
            # unused but kept for API symmetry.
            user = os.getenv("USER", "") or os.getenv("USERNAME", "") or "local"
        else:
            user = runner.user or os.getenv("VB_REMOTE_USER", "")
        profile = getattr(self._tunnel, "_profile", None) if self._tunnel else None
        return x11.dismiss_dialogs(runner, user, display, profile=profile, allow_legacy_bulk=True)

    # -- file transfer (delegates to tunnel) --------------------------------

    def download_file(self, remote_path: str | Path, local_path: str | Path,
                      *, timeout: int | None = None,
                      recursive: bool = False) -> VirtuosoResult:
        started = time.perf_counter()
        source = _path_to_posix(remote_path)
        destination = Path(local_path)

        if self._tunnel is not None and getattr(self._tunnel, "ssh_runner", None) is not None:
            destination.parent.mkdir(parents=True, exist_ok=True)
            result = self._tunnel.download_file(
                source,
                destination,
                timeout=timeout,
                recursive=recursive,
            )
            elapsed = time.perf_counter() - started
            if result.returncode != 0:
                return VirtuosoResult(
                    status=ExecutionStatus.ERROR,
                    errors=[result.stderr.strip() or f"Failed to download {source}"],
                    execution_time=elapsed,
                    metadata={"remote_path": source, "local_path": str(destination)},
                )
            return VirtuosoResult(
                status=ExecutionStatus.SUCCESS,
                output=str(destination),
                execution_time=elapsed,
                metadata={"remote_path": source, "local_path": str(destination)},
            )

        # Local mode: just copy
        import shutil
        try:
            if recursive:
                source_path = Path(source).resolve()
                destination_path = destination.resolve(strict=False)
                if (
                    source_path == destination_path
                    or source_path.is_relative_to(destination_path)
                    or destination_path.is_relative_to(source_path)
                ):
                    return VirtuosoResult(
                        status=ExecutionStatus.ERROR,
                        errors=[
                            "Refusing recursive copy with overlapping "
                            f"source and destination: {source} -> {destination}"
                        ],
                        execution_time=time.perf_counter() - started,
                    )
                destination.parent.mkdir(parents=True, exist_ok=True)
                if destination.exists():
                    if destination.is_dir():
                        shutil.rmtree(destination)
                    else:
                        destination.unlink()
                shutil.copytree(Path(source), destination)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(Path(source), destination)
        except shutil.SameFileError:
            pass  # already there: both paths name one file in local mode
        except OSError as exc:
            return VirtuosoResult(
                status=ExecutionStatus.ERROR,
                errors=[f"Failed to copy {source}: {exc}"],
                execution_time=time.perf_counter() - started,
            )
        return VirtuosoResult(
            status=ExecutionStatus.SUCCESS,
            output=str(destination),
            execution_time=time.perf_counter() - started,
        )

    def upload_file(self, local_path: str | Path, remote_path: str | Path,
                    *, timeout: int | None = None) -> VirtuosoResult:
        started = time.perf_counter()
        source = Path(local_path)
        destination = _path_to_posix(remote_path)

        if not source.exists():
            return VirtuosoResult(
                status=ExecutionStatus.ERROR,
                errors=[f"Local file not found: {source}"],
                execution_time=time.perf_counter() - started,
            )

        if self._tunnel is not None and getattr(self._tunnel, "ssh_runner", None) is not None:
            result = self._tunnel.upload_file(source, destination, timeout=timeout)
            elapsed = time.perf_counter() - started
            if result.returncode != 0:
                return VirtuosoResult(
                    status=ExecutionStatus.ERROR,
                    errors=[result.stderr.strip() or f"Failed to upload {source}"],
                    execution_time=elapsed,
                )
            return VirtuosoResult(
                status=ExecutionStatus.SUCCESS,
                output=destination,
                execution_time=elapsed,
            )

        # Local mode
        import shutil
        try:
            target = Path(destination)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        except shutil.SameFileError:
            pass  # already there: both paths name one file in local mode
        except OSError as exc:
            return VirtuosoResult(
                status=ExecutionStatus.ERROR,
                errors=[f"Failed to copy {source}: {exc}"],
                execution_time=time.perf_counter() - started,
            )
        return VirtuosoResult(
            status=ExecutionStatus.SUCCESS,
            output=str(destination),
            execution_time=time.perf_counter() - started,
        )

    # -- IL loading ---------------------------------------------------------

    def load_il(self, path: str | Path, timeout: int | None = None) -> VirtuosoResult:
        """Load an IL file in Virtuoso."""
        try:
            prepared, uploaded = self._prepare_il_path(path)
        except Exception as e:
            return VirtuosoResult(
                status=ExecutionStatus.ERROR,
                errors=[f"Failed to prepare IL path: {e}"],
            )

        effective_timeout = timeout if timeout is not None else self._timeout
        skill_command = _load_il_skill(prepared)
        result = self.execute_skill(skill_command, timeout=effective_timeout)

        if self._log_to_ciw and result.status == ExecutionStatus.SUCCESS:
            self.ciw_log(
                f'printf("%s\\n" "[RAMIC] loaded {_escape_skill_string(prepared)}")',
                timeout=5,
            )

        result.metadata["uploaded"] = uploaded
        result.metadata["skill_command"] = skill_command
        return result

    def run_il_file(self, path: str | Path, lib: str, cell: str, *,
                    view: str = "layout", view_type: str | None = None,
                    mode: str = "a", open_window: bool = True,
                    save: bool = False, timeout: int | None = None) -> VirtuosoResult:
        effective_timeout = timeout if timeout is not None else self._timeout
        opened = self.open_cell_view(lib, cell, view=view, view_type=view_type, mode=mode, timeout=effective_timeout)
        if opened.status != ExecutionStatus.SUCCESS:
            return opened
        if open_window:
            window_result = self.open_window(lib, cell, view=view, view_type=view_type, timeout=effective_timeout)
            if window_result.status != ExecutionStatus.SUCCESS:
                return window_result
        sync_result = self.execute_skill("cv = geGetEditCellView()", timeout=effective_timeout)
        if sync_result.status != ExecutionStatus.SUCCESS:
            return sync_result
        load_result = self.load_il(path, timeout=effective_timeout)
        if load_result.status != ExecutionStatus.SUCCESS or not save:
            return load_result
        save_result = self.save_current_cellview(timeout=effective_timeout)
        save_result.metadata["load_result"] = load_result.model_dump(mode="json")
        return save_result

    def execute_operations(self, commands: list[str], *, timeout: int | None = None,
                           wrap_in_progn: bool = True) -> VirtuosoResult:
        effective_timeout = timeout if timeout is not None else self._timeout
        try:
            script = compose_skill_script(commands, wrap_in_progn=wrap_in_progn)
        except ValueError as exc:
            return VirtuosoResult(status=ExecutionStatus.ERROR, errors=[str(exc)])
        result = self.execute_skill(script, timeout=effective_timeout)
        result.metadata.setdefault("operation_count", len([c for c in commands if c and c.strip()]))
        return result

    # -- private helpers ----------------------------------------------------

    def _prepare_il_path(self, path: str | Path) -> tuple[str, bool]:
        """Return (remote_path, uploaded) where uploaded=False means cache hit."""
        p = Path(path)
        if (self._tunnel is not None
                and getattr(self._tunnel, "ssh_runner", None) is not None
                and p.is_file()):
            from virtuoso_bridge.transport.remote_paths import (
                default_virtuoso_bridge_dir,
                resolve_client_id,
                resolve_remote_scratch_root,
                resolve_remote_username,
            )
            from virtuoso_bridge.transport.tunnel import _profiled_bridge_leaf
            work_dir = self._tunnel.remote_work_dir
            if not work_dir:
                upload_runner = (
                    getattr(self._tunnel, "deployment_runner", None)
                    or self._tunnel.ssh_runner
                )
                remote_username = resolve_remote_username(
                    configured_user=getattr(self._tunnel, '_remote_user', None),
                    runner=upload_runner,
                )
                scratch_root = resolve_remote_scratch_root(
                    upload_runner, error_context="IL file upload"
                )
                work_dir = default_virtuoso_bridge_dir(
                    remote_username,
                    _profiled_bridge_leaf(getattr(self._tunnel, '_profile', None)),
                    resolve_client_id(getattr(self._tunnel, '_profile', None)),
                    root=scratch_root,
                )
            resolved_key = str(p.resolve())
            path_tag = hashlib.sha256(resolved_key.encode("utf-8")).hexdigest()[:12]
            remote_dir = work_dir.rstrip("/")
            remote_path = f"{remote_dir}/{path_tag}_{p.name}"
            content = p.read_bytes()
            md5 = hashlib.md5(content).hexdigest()
            cached = self._il_upload_cache.get(resolved_key)
            if cached and cached[0] == md5 and cached[1] == _path_to_posix(remote_path):
                return cached[1], False
            up = self._tunnel.upload_text(content.decode("utf-8"), remote_path)
            if up.returncode != 0:
                raise RuntimeError(f"Failed to upload IL file {p.name}: {up.stderr.strip()}")
            remote_posix = _path_to_posix(remote_path)
            self._il_upload_cache[resolved_key] = (md5, remote_posix)
            return remote_posix, True
        return _path_to_posix(p), False

    def _exchange_payload(
        self, payload: dict[str, Any], deadline: float, *, max_response_bytes: int | None = None,
    ) -> bytes:
        """Send one JSON request and collect the raw response bytes."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(self._remaining_timeout(deadline))
            logger.debug("TCP connect %s:%d", self._host, self._port)
            s.connect((self._host, self._port))
            logger.debug("TCP connected, sending %d-byte payload",
                         len(json.dumps(payload)))
            s.settimeout(self._remaining_timeout(deadline))
            s.sendall(json.dumps(payload).encode("utf-8"))
            s.shutdown(socket.SHUT_WR)
            chunks: list[bytes] = []
            received = 0
            while True:
                s.settimeout(self._remaining_timeout(deadline))
                chunk = s.recv(_RECV_BUF_SIZE)
                if not chunk:
                    break
                received += len(chunk)
                if max_response_bytes is not None and received > max_response_bytes:
                    raise OSError("Daemon response exceeds the recoverable receipt size bound")
                chunks.append(chunk)
            raw = b"".join(chunks)
            logger.debug("TCP received %d bytes", len(raw))
            return raw

    def use_current_selection(self) -> None:
        """Keep the caller's freshly selected record; still authenticate hello.

        Read-only diagnostics and explicit lifecycle operations must not
        reconcile a vanished selection by silently connecting to another CIW.
        """
        self._selection_reconciled = True

    def _build_hello_payload(self) -> dict[str, Any]:
        nonce = secrets.token_hex(16)
        payload: dict[str, Any] = {
            "proto": daemon_auth.PROTOCOL_VERSION,
            "nonce": nonce,
            "op": "hello",
        }
        if self._daemon_token:
            payload["mac"] = daemon_auth.hello_mac(self._daemon_token, nonce=nonce)
        return payload

    @staticmethod
    def _parse_caps(body: bytes) -> dict[str, Any]:
        """Parse and strictly type-check a capability payload.

        Malformed payloads (non-JSON, non-object, wrong field types) are
        refused as authentication failures — never trusted, never crashed on.
        """
        try:
            caps = json.loads(body.decode("utf-8", errors="ignore"))
        except json.JSONDecodeError:
            raise daemon_auth.DaemonAuthError(
                "daemon sent an unparseable capability payload — it predates "
                "bridge token auth; prepare updated code, then explicitly stop/wait/load "
                "the setup in the intended idle CIW. A plain restart does not deploy files or reload the setup"
            )
        if not isinstance(caps, dict):
            raise daemon_auth.DaemonAuthError(
                "daemon sent a malformed capability payload (expected a JSON "
                "object)"
            )
        proto = caps.get("proto")
        if not isinstance(proto, int) or isinstance(proto, bool) \
                or proto != daemon_auth.PROTOCOL_VERSION:
            raise daemon_auth.DaemonAuthError(
                f"bridge protocol version mismatch: daemon speaks "
                f"v{proto!r}, client speaks v{daemon_auth.PROTOCOL_VERSION}"
            )
        if caps.get("auth") not in ("on", "off"):
            raise daemon_auth.DaemonAuthError(
                "daemon sent a malformed capability payload (bad auth flag)"
            )
        pid = caps.get("virtuoso_pid")
        if pid is not None and (
            not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0
        ):
            raise daemon_auth.DaemonAuthError(
                "daemon sent a malformed capability payload (bad virtuoso_pid)"
            )
        return caps

    def _ensure_daemon_capabilities(self, deadline: float, *, refresh: bool = False) -> dict[str, Any]:
        """Perform the side-effect-free capability handshake exactly once.

        The hello request carries NO ``skill`` field, so nothing can execute
        on the far end before authentication is settled: an up-to-date daemon
        answers with signed capabilities, a pre-token daemon fails on the
        missing key, and any listener that cannot prove token possession is
        rejected here — before the first real SKILL command is ever sent.

        Raises :class:`daemon_auth.DaemonAuthError` on any mismatch;
        ``ConnectionRefusedError``/``OSError`` propagate so callers can apply
        their normal connect-retry policy.
        """
        expected = getattr(self._tunnel, "instance_record", None)
        if getattr(self._tunnel, "_discover_instances", False):
            if expected is None and not getattr(self, "_selection_reconciled", False):
                # An existing legacy tunnel is not a reason to skip discovery.
                # Resolve before transmitting anything, then use the credential
                # appropriate to the selected registered or legacy endpoint.
                self._tunnel.discover_instance(provision=False)
                self._tunnel.ensure_tunnel()
                self._port = self._tunnel.port
                self.daemon_token = self._tunnel.ensure_daemon_token()
                expected = self._tunnel.instance_record
                self._selection_reconciled = True
            from virtuoso_bridge.instance_discovery import validate_record
            try:
                if not getattr(self._tunnel, "_legacy_fallback", False):
                    validate_record(expected)
            except ValueError as exc:
                raise daemon_auth.DaemonAuthError(
                    "No valid Virtuoso instance selected. Run virtuoso-bridge start first: " + str(exc)
                ) from exc
            if expected and not getattr(self, "_selection_reconciled", False) and hasattr(self._tunnel, "reconcile_instance"):
                changed = self._tunnel.reconcile_instance(max(1, int(deadline - time.monotonic())))
                if changed:
                    self._port = self._tunnel.port
                    self.daemon_token = self._tunnel.daemon_token
                    self._daemon_caps = None
                expected = self._tunnel.instance_record
                self._selection_reconciled = True
        elif expected is not None and not isinstance(expected, dict):
            raise daemon_auth.DaemonAuthError("Invalid expected instance record")
        if (self._daemon_caps is not None and not refresh
                and (not expected or self._daemon_caps.get("instance_record") == expected)):
            return self._daemon_caps
        busy_delay = _BUSY_RETRY_FIRST_DELAY
        while True:
            payload = self._build_hello_payload()
            nonce = payload["nonce"]
            raw = self._exchange_payload(payload, deadline)

            if raw[:1] != b"\x15":
                break
            retryable_busy: str | None = None
            if self._daemon_token and daemon_auth.looks_like_hex_mac(raw[1:]):
                verified = daemon_auth.verify_response_bytes(raw, self._daemon_token, nonce)
                message = verified[1:].decode("utf-8", errors="ignore").strip()
                if message in _RETRYABLE_BUSY_ERRORS:
                    retryable_busy = message
            else:
                message = raw[1:].decode("utf-8", errors="ignore").strip()
                if (
                    not self._daemon_token
                    and daemon_auth.allow_unauthenticated()
                    and message in _RETRYABLE_BUSY_ERRORS
                ):
                    retryable_busy = message
            if retryable_busy is not None:
                if time.monotonic() + busy_delay < deadline:
                    self._handshake_busy_retries += 1
                    time.sleep(busy_delay)
                    busy_delay = min(busy_delay * 2, _BUSY_RETRY_MAX_DELAY)
                    continue
                raise _DaemonBusyError(retryable_busy)
            if message.startswith("AuthError"):
                # Authenticated daemon refused our token: it belongs to a
                # different user (or the token was rotated).
                raise daemon_auth.DaemonAuthError(message)
            raise daemon_auth.DaemonAuthError(
                "daemon did not answer the bridge capability handshake — it "
                "predates bridge token auth or runs with auth disabled; prepare an updated "
                "setup, then explicitly stop/wait/load it in the intended idle CIW. "
                "A plain restart does not deploy files or reload the setup"
            )
        if raw[:1] != b"\x02":
            raise daemon_auth.DaemonAuthError(
                "the service behind the port did not answer the bridge "
                "capability handshake — it is not a bridge daemon"
            )

        body = raw[1:]
        if self._daemon_token and daemon_auth.looks_like_hex_mac(body):
            # Signed capabilities from an auth-enabled daemon: verify, then
            # strictly type-check.
            caps = self._parse_caps(
                daemon_auth.verify_response_bytes(raw, self._daemon_token, nonce)[1:]
            )
        elif self._daemon_token:
            # Unsigned hello reply while we hold a token: either an
            # explicitly auth-disabled daemon (which cannot sign anything we
            # could verify) or a pre-token/stale daemon.
            caps = self._parse_caps(body)
            if caps.get("auth") != "off":
                raise daemon_auth.DaemonAuthError(
                    "daemon did not authenticate its handshake response — "
                    "prepare an updated setup, then explicitly stop/wait/load it in the "
                    "intended idle CIW. A plain restart does not deploy files or reload the setup"
                )
            if not daemon_auth.allow_unauthenticated():
                raise daemon_auth.DaemonAuthError(
                    "daemon runs with token authentication DISABLED (explicit "
                    f"{daemon_auth.DAEMON_UNAUTH_OPTIN_ENV}=1 opt-in on the "
                    "daemon host); refusing an unverifiable channel — set "
                    f"{daemon_auth.UNAUTH_OPTIN_ENV}=1 to accept"
                )
        else:
            # No token: an authed daemon cannot be talked to at all, and an
            # auth-disabled daemon is acceptable ONLY when this client was
            # itself explicitly opted in — a bare constructor is not a
            # license to run unauthenticated.
            if daemon_auth.looks_like_hex_mac(body):
                raise daemon_auth.DaemonAuthError(
                    "daemon requires bridge token authentication but this "
                    "client has none"
                )
            caps = self._parse_caps(body)
            if caps["auth"] == "on":
                raise daemon_auth.DaemonAuthError(
                    "daemon requires bridge token authentication but this "
                    "client has none"
                )
            if not daemon_auth.allow_unauthenticated():
                raise daemon_auth.DaemonAuthError(
                    "daemon runs with token authentication DISABLED; refusing "
                    "an unauthenticated channel — set "
                    f"{daemon_auth.UNAUTH_OPTIN_ENV}=1 to explicitly accept "
                    "insecure legacy mode"
                )

        expected = getattr(self._tunnel, "instance_record", None)
        if getattr(self._tunnel, "_legacy_fallback", False) and caps.get("instance_record"):
            raise daemon_auth.DaemonAuthError(
                "Registered daemon is absent from discovery; inspect the registry root before connecting"
            )
        if isinstance(expected, dict) and (
            caps.get("auth") != "on" or caps.get("instance_record") != expected
        ):
            raise daemon_auth.DaemonAuthError(
                "Authenticated daemon does not match the discovered instance; run start again"
            )

        # Free identity data from the (signed, when auth is on) handshake.
        pid = caps.get("virtuoso_pid")
        if isinstance(pid, int) and pid > 0:
            self._remote_virtuoso_pid = pid
        self._daemon_caps = caps
        return caps

    def _execute_skill_once(
        self,
        skill_code: str,
        timeout: float,
        deadline: float,
    ) -> str:
        # Handshake first: authentication failures must never cost an
        # execution on a foreign or outdated daemon.
        try:
            caps = self._ensure_daemon_capabilities(deadline)
        except _DaemonBusyError as exc:
            return f"{_NAK}{exc}"
        binding = caps.get("instance_bound_requests")
        if binding is not None and (type(binding) is not int or binding not in (0, 1)):
            raise daemon_auth.DaemonAuthError("Invalid instance-bound execution capabilities")
        bound = type(binding) is int and binding == 1
        if caps.get("instance_record") and not bound:
            raise daemon_auth.DaemonAuthError(
                "Registered daemon lacks instance-bound execution; load an updated "
                "bridge bundle in the intended idle CIW before executing"
            )
        if bound and (caps.get("auth") != "on" or not self._daemon_token
                      or not isinstance(caps.get("daemon_instance"), str)
                      or not re.fullmatch(r"[0-9a-f]{32}", caps["daemon_instance"])):
            raise daemon_auth.DaemonAuthError("Invalid instance-bound execution capabilities")
        request_timeout = min(timeout, self._remaining_timeout(deadline))
        payload: dict[str, Any] = {
            "proto": daemon_auth.PROTOCOL_VERSION,
            "skill": skill_code,
            "timeout": request_timeout,
        }
        nonce: str | None = None
        if self._daemon_token:
            nonce = secrets.token_hex(16)
            payload["nonce"] = nonce
            binding_fields = {}
            if bound:
                payload.update(op="execute", daemon_instance=caps["daemon_instance"])
                binding_fields["daemon_instance"] = caps["daemon_instance"]
            sign = daemon_auth.bound_request_mac if bound else daemon_auth.request_mac
            payload["mac"] = sign(
                self._daemon_token,
                nonce=nonce,
                skill=skill_code,
                timeout=request_timeout,
                **binding_fields,
            )
        raw = self._exchange_payload(payload, deadline)
        if self._daemon_token and nonce:
            if raw[:1] == b"\x15" and raw[1:].startswith(b"AuthError"):
                # Authenticated daemon refused our token: it belongs to a
                # different user (or the token was rotated).  Drop the cached
                # handshake so a later retry re-negotiates.
                self._daemon_caps = None
                raise daemon_auth.DaemonAuthError(
                    raw[1:].decode("utf-8", errors="ignore").strip()
                )
            raw = daemon_auth.verify_response_bytes(raw, self._daemon_token, nonce)
        return raw.decode("utf-8", errors="ignore")

    @staticmethod
    def _remaining_timeout(deadline: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            raise socket.timeout
        return remaining

    @staticmethod
    def _should_retry_tunnel_connect(exc: OSError, now: float, connect_deadline: float) -> bool:
        if now >= connect_deadline:
            return False
        retryable_errno = {
            getattr(errno, "ECONNREFUSED", 111),
            getattr(errno, "ECONNRESET", 104),
            getattr(errno, "ENOTCONN", 57),
        }
        return getattr(exc, "errno", None) in retryable_errno or "Connection refused" in str(exc)

    @staticmethod
    def _parse_response(raw: str, elapsed: float) -> VirtuosoResult:
        if not raw:
            return VirtuosoResult(status=ExecutionStatus.ERROR, errors=["Empty response from daemon"], execution_time=elapsed)
        # The daemon reports a timeout only as NAK + "TimeoutError"; the same
        # word inside a successful result or a SKILL error is just text.
        if raw.startswith(_NAK + "TimeoutError"):
            return VirtuosoResult(status=ExecutionStatus.ERROR, errors=["SKILL execution timeout in Virtuoso"], execution_time=elapsed)
        if raw.startswith(_STX):
            return VirtuosoResult(status=ExecutionStatus.SUCCESS, output=raw[1:], execution_time=elapsed)
        if raw.startswith(_NAK):
            payload = raw[1:]
            # errset.errset was reset by cleanup code before the CIW read it.
            message = (
                LOST_ERROR_MESSAGE if payload.strip() == "nil" else _skill_error_text(payload)
            )
            return VirtuosoResult(
                status=ExecutionStatus.ERROR,
                errors=[message],
                execution_time=elapsed,
                metadata={"skill_error": payload} if message != payload else {},
            )
        return VirtuosoResult(status=ExecutionStatus.SUCCESS, output=raw, execution_time=elapsed,
                              warnings=["Response did not contain a standard status marker"])

    # -- cleanup ------------------------------------------------------------

    def close(self) -> None:
        """Close the bridge. Tunnel cleanup is handled by SSHClient."""
        self._closed = True
        if self._tunnel is not None:
            try:
                self._tunnel.close()
            except Exception:
                pass

    def __del__(self) -> None:
        try:
            if not self._closed:
                self.close()
        except Exception:
            pass
