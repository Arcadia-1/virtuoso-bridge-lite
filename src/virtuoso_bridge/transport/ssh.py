"""SSH runner for remote command execution."""

from __future__ import annotations

import atexit
import base64
import binascii
import hashlib
import io
import logging
import os
import queue
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, NamedTuple

from virtuoso_bridge.env import load_vb_env
from virtuoso_bridge.profile import resolve_profile
from virtuoso_bridge.runtime_paths import command_log_file
from virtuoso_bridge.transport.transfer import (
    TarDownloadPlan,
    TarUploadPlan,
    build_file_download_plan,
    build_tar_download_plan,
    build_tar_upload_plans,
    build_text_upload_plan,
    discard_stage,
    drain_stream,
    install_staged_item,
    install_staged_path,
)

logger = logging.getLogger(__name__)

def verbose_from_env() -> bool:
    """Whether ``VB_VERBOSE`` asks for each SSH/scp command on stderr.

    Commands are always written to the command log; the stderr echo is for
    interactive diagnosis (``virtuoso-bridge <command> --verbose``).
    """
    return os.environ.get("VB_VERBOSE", "").strip().lower() in {"1", "true", "yes", "on"}


def _setup_command_log() -> None:
    """Add a file handler to the package root logger."""
    pkg_logger = logging.getLogger("virtuoso_bridge")
    if any(getattr(h, '_vb_cmd_log', False) for h in pkg_logger.handlers):
        return
    try:
        log_file = command_log_file()
        log_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name == "posix":
            try:
                parent_stat = log_file.parent.lstat()
                if (
                    stat.S_ISDIR(parent_stat.st_mode)
                    and not log_file.parent.is_symlink()
                    and parent_stat.st_uid == os.geteuid()
                    and not (parent_stat.st_mode & stat.S_ISVTX)
                ):
                    os.chmod(log_file.parent, 0o700)
            except OSError:
                pass
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(log_file, flags, 0o600)
            os.close(fd)
            try:
                os.chmod(log_file, 0o600)
            except OSError:
                pass
        fh = logging.FileHandler(log_file, encoding="utf-8")
    except OSError as exc:
        logger.debug("Command file logging disabled: %s", exc)
        return
    fh._vb_cmd_log = True  # type: ignore[attr-defined]
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter("%(asctime)s [%(name)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    pkg_logger.addHandler(fh)
    if pkg_logger.level == logging.NOTSET or pkg_logger.level > logging.DEBUG:
        pkg_logger.setLevel(logging.DEBUG)

_INTERPRETER_SHUTTING_DOWN = False

def _mark_interpreter_shutdown() -> None:
    global _INTERPRETER_SHUTTING_DOWN
    _INTERPRETER_SHUTTING_DOWN = True

atexit.register(_mark_interpreter_shutdown)


def _pid_is_alive(pid: Any) -> bool:
    """Query process liveness without sending Windows console events."""
    try:
        parsed = int(pid)
        if parsed <= 0:
            return False
        if os.name != "nt":
            os.kill(parsed, 0)
            return True
        if parsed > 0xFFFFFFFF:
            return False

        # Windows os.kill(pid, 0) sends CTRL_C_EVENT; it is not a POSIX probe.
        # SYNCHRONIZE permits waiting on a process without termination access.
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x00100000, False, parsed)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() == 5  # Access denied: do not assume dead.
        try:
            return kernel32.WaitForSingleObject(handle, 0) == 0x00000102  # WAIT_TIMEOUT
        finally:
            kernel32.CloseHandle(handle)
    except PermissionError:
        return True
    except (TypeError, ValueError, OverflowError, OSError):
        return False


def _process_identity(pid: Any) -> dict[str, Any] | None:
    """Capture a lightweight birth/command identity for *pid* owned by this user."""
    try:
        parsed = int(pid)
    except (TypeError, ValueError):
        return None
    if parsed <= 0:
        return None

    if os.name == "nt":
        if parsed > 0xFFFFFFFF:
            return None
        try:
            import ctypes
            from ctypes import wintypes

            class _FileTime(ctypes.Structure):
                _fields_ = [
                    ("dwLowDateTime", wintypes.DWORD),
                    ("dwHighDateTime", wintypes.DWORD),
                ]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel32.WaitForSingleObject.restype = wintypes.DWORD
            kernel32.GetProcessTimes.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(_FileTime),
                ctypes.POINTER(_FileTime),
                ctypes.POINTER(_FileTime),
                ctypes.POINTER(_FileTime),
            ]
            kernel32.GetProcessTimes.restype = wintypes.BOOL
            kernel32.QueryFullProcessImageNameW.argtypes = [
                wintypes.HANDLE,
                wintypes.DWORD,
                wintypes.LPWSTR,
                ctypes.POINTER(wintypes.DWORD),
            ]
            kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
            handle = kernel32.OpenProcess(0x00101000, False, parsed)
            if not handle:
                return None
            try:
                if kernel32.WaitForSingleObject(handle, 0) != 0x00000102:  # WAIT_TIMEOUT
                    return None
                creation = _FileTime()
                exit_time = _FileTime()
                kernel_time = _FileTime()
                user_time = _FileTime()
                if not kernel32.GetProcessTimes(
                    handle,
                    ctypes.byref(creation),
                    ctypes.byref(exit_time),
                    ctypes.byref(kernel_time),
                    ctypes.byref(user_time),
                ):
                    return None
                start_ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
                size = wintypes.DWORD(32768)
                buf = ctypes.create_unicode_buffer(size.value)
                image = ""
                if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    image = buf.value
                return {
                    "platform": "nt",
                    "start_time": str(start_ticks),
                    "image": image,
                }
            finally:
                kernel32.CloseHandle(handle)
        except (OSError, ValueError, TypeError, AttributeError):
            return None

    # Linux: read /proc directly without spawning a subprocess.
    if sys.platform.startswith("linux") and Path("/proc").is_dir():
        try:
            proc_dir = Path("/proc") / str(parsed)
            if proc_dir.stat().st_uid != os.geteuid():
                return None
            stat_text = (proc_dir / "stat").read_text(encoding="utf-8", errors="replace")
            fields = stat_text.rsplit(")", 1)[1].split()
            if fields[0] in ("Z", "X"):
                return None
            start_time = fields[19]
            boot_id: str | None = None
            try:
                boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip() or None
            except OSError:
                boot_id = None
            raw_cmdline = (proc_dir / "cmdline").read_bytes()
            argv = [part.decode("utf-8", errors="replace") for part in raw_cmdline.split(b"\x00") if part]
            return {
                "platform": "linux",
                "boot_id": boot_id,
                "start_time": start_time,
                "argv0": argv[0] if argv else "",
                "command": " ".join(argv),
            }
        except (OSError, IndexError, ValueError, AttributeError):
            return None

    # macOS and other POSIX systems without /proc: query ps with deterministic locale/TZ.
    if not _pid_is_alive(parsed):
        return None
    try:
        env = {**os.environ, "LC_ALL": "C", "TZ": "UTC"}
        completed = subprocess.run(
            ["ps", "-ww", "-o", "uid=,lstart=,command=", "-p", str(parsed)],
            capture_output=True,
            text=True,
            timeout=5,
            env=env,
        )
        if completed.returncode != 0:
            return None
        line = next((row.strip() for row in completed.stdout.splitlines() if row.strip()), "")
        if not line:
            return None
        parts = line.split(None, 6)
        if len(parts) < 6:
            return None
        if int(parts[0]) != os.geteuid():
            return None
        start_time = " ".join(parts[1:6])
        command = parts[6].strip() if len(parts) > 6 else ""
        argv0 = command.split(None, 1)[0] if command else ""
        return {
            "platform": "posix",
            "start_time": start_time,
            "argv0": argv0,
            "command": command,
        }
    except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        return None


def _process_identity_matches(
    saved: dict[str, Any] | None,
    current: dict[str, Any] | None,
) -> bool:
    """Return True only when *current* matches the *saved* birth/command identity."""
    if not isinstance(saved, dict) or not isinstance(current, dict):
        return False
    if not saved.get("platform") or saved.get("platform") != current.get("platform"):
        return False
    saved_start = saved.get("start_time")
    if not saved_start or saved_start != current.get("start_time"):
        return False
    if "boot_id" in saved or "boot_id" in current:
        if saved.get("boot_id") != current.get("boot_id"):
            return False
    if "image" in saved:
        if str(saved.get("image") or "").lower() != str(current.get("image") or "").lower():
            return False
    if saved.get("command"):
        if saved.get("command") != current.get("command"):
            return False
    return True


def _identity_looks_like_ssh_tunnel(
    identity: dict[str, Any] | None,
    *,
    local_port: int | None = None,
    remote_port: int | None = None,
) -> bool:
    """Fallback check for older state files that lack a saved ``tunnel_identity``."""
    if not isinstance(identity, dict):
        return False
    if "image" in identity:
        exe = Path(str(identity.get("image") or "").replace("\\", "/")).name.lower()
        return exe in ("ssh.exe", "ssh", "vbr.exe", "vbr")
    command = str(identity.get("command") or "")
    argv0 = str(identity.get("argv0") or "")
    try:
        tokens = shlex.split(command) if command else []
    except ValueError:
        tokens = command.split()
    exe_candidates = []
    if argv0:
        exe_candidates.append(Path(argv0.lstrip("-").replace("\\", "/")).name.lower())
    if tokens:
        exe_candidates.append(Path(tokens[0].lstrip("-").replace("\\", "/")).name.lower())
    if any(exe in ("vbr", "vbr.exe") for exe in exe_candidates) and "connect" in tokens:
        return True
    if "virtuoso_bridge.transport.relay_backend" in command and "--tunnel" in tokens:
        return True
    if not any(exe in ("ssh", "ssh.exe") for exe in exe_candidates):
        return False
    has_no_cmd = "-N" in tokens
    has_forward = any(token == "-L" or token.startswith("-L") for token in tokens)
    if not (has_no_cmd and has_forward):
        return False
    if local_port is not None and remote_port is not None:
        return (
            f"{local_port}:127.0.0.1:{remote_port}" in command
            or f"{local_port}:localhost:{remote_port}" in command
        )
    return True


def _saved_tunnel_pid_matches(
    pid: Any,
    saved_identity: dict[str, Any] | None = None,
    *,
    local_port: int | None = None,
    remote_port: int | None = None,
) -> bool:
    """Verify that *pid* still belongs to the expected SSH tunnel process."""
    current = _process_identity(pid)
    if current is None:
        return False
    if saved_identity is not None:
        return _process_identity_matches(saved_identity, current)
    return _identity_looks_like_ssh_tunnel(
        current,
        local_port=local_port,
        remote_port=remote_port,
    )


def _unlink_quietly(path: str | Path | None) -> bool:
    """Best-effort unlink returning True when removed or already absent."""
    if not path:
        return True
    try:
        os.unlink(path)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _terminate_process(proc: subprocess.Popen[Any]) -> None:
    """Terminate a spawned subprocess and wait briefly for handle release."""
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=2)
    except OSError:
        pass
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            pass


def _windows_no_window_kwargs(
    *,
    detached: bool = False,
    new_process_group: bool = False,
) -> dict[str, Any]:
    """Best-effort Windows process flags for CLI tools like ssh/scp/tar."""
    if os.name != "nt":
        return {}

    startupinfo = subprocess.STARTUPINFO()  # type: ignore[attr-defined]
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW  # type: ignore[attr-defined]
    startupinfo.wShowWindow = 0  # SW_HIDE
    creationflags = subprocess.CREATE_NO_WINDOW  # type: ignore[attr-defined]
    if detached:
        creationflags |= subprocess.DETACHED_PROCESS  # type: ignore[attr-defined]
    if new_process_group:
        creationflags |= subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    return {
        "creationflags": creationflags,
        "close_fds": True,
        "startupinfo": startupinfo,
    }

class RemoteSshEnv(NamedTuple):
    """SSH settings read from environment variables."""

    remote_host: str | None
    remote_user: str | None
    jump_host: str | None
    jump_user: str | None


class SshBackendEnv(NamedTuple):
    """Profile-aware SSH command backend settings."""

    backend: str | None
    max_sessions: int | None


def _profile_or_global_ssh_setting(name: str, profile: str | None) -> str:
    suffix = f"_{profile}" if profile else ""
    if suffix:
        profiled = os.environ.get(f"{name}{suffix}", "").strip()
        if profiled:
            return profiled
    return os.environ.get(name, "").strip()


def ssh_backend_env_from_os(
    profile: str | None = None,
    *,
    load: bool = True,
    resolve: bool = True,
) -> SshBackendEnv:
    """Read profile-specific SSH backend settings with global fallback."""
    if load:
        load_vb_env()
    if resolve:
        profile = resolve_profile(profile)

    backend = _profile_or_global_ssh_setting("VB_SSH_BACKEND", profile) or None
    if not backend and _profile_or_global_ssh_setting("VB_RELAY_URL", profile):
        backend = "relay"
    raw_max_sessions = _profile_or_global_ssh_setting(
        "VB_SSH_MAX_SESSIONS",
        profile,
    )
    max_sessions: int | None = None
    if raw_max_sessions:
        try:
            max_sessions = int(raw_max_sessions)
        except ValueError as exc:
            raise ValueError("VB_SSH_MAX_SESSIONS must be a positive integer") from exc
        if max_sessions < 1:
            raise ValueError("VB_SSH_MAX_SESSIONS must be a positive integer")
    return SshBackendEnv(backend=backend, max_sessions=max_sessions)


def ssh_proxy_url_from_os(
    profile: str | None = None,
    *,
    load: bool = True,
    resolve: bool = True,
) -> str | None:
    """Read the profile-aware Paramiko SOCKS5 proxy URL."""
    if load:
        load_vb_env()
    if resolve:
        profile = resolve_profile(profile)
    return _profile_or_global_ssh_setting("VB_SSH_PROXY", profile) or None


def remote_ssh_env_from_os(profile: str | None = None) -> RemoteSshEnv:
    """Read the daemon/tunnel SSH target from environment variables.

    If *profile* is given (e.g. ``"gpu1"``), reads ``VB_REMOTE_HOST_GPU1``
    etc.  Otherwise resolves a profile binding before falling back to the
    default unsuffixed variables.
    """
    from virtuoso_bridge.transport.remote_roles import remote_host_roles_from_os

    roles = remote_host_roles_from_os(profile)
    return RemoteSshEnv(
        remote_host=roles.daemon_host,
        remote_user=roles.remote_user,
        jump_host=roles.jump_for(roles.daemon_host),
        jump_user=roles.jump_user,
    )

class CommandResult(NamedTuple):
    """Result of a remote command execution."""

    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class _TimeoutBudget:
    timeout: float
    deadline: float

    @classmethod
    def start(
        cls,
        timeout: float | None,
        default: float,
    ) -> "_TimeoutBudget":
        effective_timeout = float(default if timeout is None else timeout)
        return cls(
            timeout=effective_timeout,
            deadline=time.monotonic() + effective_timeout,
        )

    def available(self) -> float:
        return max(0.0, self.deadline - time.monotonic())

    def remaining(self, command: object) -> float:
        remaining = self.available()
        if remaining <= 0.0:
            raise subprocess.TimeoutExpired(command, self.timeout)
        return remaining


def _tool_override_from_env(var_name: str) -> str | None:
    raw = os.environ.get(var_name)
    if raw is None:
        return None
    value = os.path.expandvars(os.path.expanduser(raw.strip()))
    return value or None


def _as_text(value: bytes | str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _stop_pipeline(
    processes: list[subprocess.Popen[Any]],
    streams: list[Any],
    workers: list[threading.Thread],
) -> None:
    for process in processes:
        try:
            process.kill()
        except OSError:
            pass
    for process in processes:
        try:
            process.wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            pass
    for stream in streams:
        try:
            stream.close()
        except OSError:
            pass
    for worker in workers:
        worker.join(timeout=1)

def _derive_tool(base_cmd: str, old_name: str, new_name: str) -> str:
    """Derive a sibling tool path from a known tool (e.g. ssh -> scp).

    Handles both 'ssh' and 'ssh.exe' endings.
    """
    for suffix in (old_name + ".exe", old_name):
        if base_cmd.endswith(suffix):
            candidate = base_cmd[: -len(suffix)] + new_name + (".exe" if suffix.endswith(".exe") else "")
            if os.path.isfile(candidate):
                return candidate
    return shutil.which(new_name) or new_name


def _short_control_path(host: str, user: str | None, jump_host: str | None) -> str:
    """Build a short literal ControlPath for OpenSSH multiplexing.

    macOS has a 104-byte Unix-domain socket path limit.  Its default temp dir
    can already consume most of that budget, so keep the socket in a short
    directory and hash the connection identity into a stable filename.
    """
    base_dir = "/tmp" if os.name != "nt" and Path("/tmp").is_dir() else tempfile.gettempdir()
    local_id = str(os.getuid()) if hasattr(os, "getuid") else os.environ.get("USERNAME", "local")
    identity = f"{local_id}|{user or 'default'}@{host}|{jump_host or 'direct'}"
    token = hashlib.sha1(identity.encode("utf-8")).hexdigest()[:16]
    return str(Path(base_dir) / f"vb_ssh_{token}")


class SSHRunner:
    """Remote command and file runner backed by OpenSSH or Paramiko."""

    def __init__(
        self,
        host: str,
        user: str | None = None,
        jump_host: str | None = None,
        jump_user: str | None = None,
        ssh_key_path: Path | None = None,
        ssh_config_path: Path | None = None,
        ssh_cmd: str | None = None,
        timeout: int = 600,
        connect_timeout: int = 30,
        persistent_shell: bool = False,
        backend: str | None = None,
        max_sessions: int | None = None,
        verbose: bool = False,
        proxy_url: str | None = None,
    ) -> None:
        load_vb_env()
        _setup_command_log()
        self._host = host
        self._user = user
        self._jump_host = jump_host
        self._jump_user = jump_user or user
        self._ssh_key_path = ssh_key_path
        # VB_SSH_CONFIG lets users with non-ASCII home paths (e.g. Windows
        # with CJK usernames where ssh.exe fails to read ~/.ssh/config)
        # explicitly point at a config file.
        env_ssh_config = _tool_override_from_env("VB_SSH_CONFIG")
        self._ssh_config_path = Path(env_ssh_config) if env_ssh_config else ssh_config_path
        self._timeout = timeout
        self._connect_timeout = connect_timeout
        self._verbose = verbose

        selected_backend = (backend or os.environ.get("VB_SSH_BACKEND", "")).strip().lower()
        if not selected_backend:
            selected_backend = "relay" if os.environ.get("VB_RELAY_URL", "").strip() else "openssh"
        if selected_backend not in ("openssh", "paramiko", "relay"):
            raise ValueError(
                f"Unsupported SSH backend {selected_backend!r}; expected 'openssh', 'paramiko', or 'relay'."
            )
        self._backend = selected_backend
        if max_sessions is None:
            raw_max_sessions = os.environ.get("VB_SSH_MAX_SESSIONS", "10").strip()
            try:
                max_sessions = int(raw_max_sessions)
            except ValueError as exc:
                raise ValueError("VB_SSH_MAX_SESSIONS must be a positive integer") from exc
        if max_sessions < 1:
            raise ValueError("VB_SSH_MAX_SESSIONS must be a positive integer")
        self._max_sessions = max_sessions
        self._proxy_url = (
            proxy_url
            if proxy_url is not None
            else (os.environ.get("VB_SSH_PROXY", "").strip() or None)
        )

        env_ssh_cmd = _tool_override_from_env("VB_SSH_CMD")
        env_scp_cmd = _tool_override_from_env("VB_SCP_CMD")
        env_tar_cmd = _tool_override_from_env("VB_TAR_CMD")

        self._ssh_cmd = ssh_cmd or env_ssh_cmd or shutil.which("ssh") or "ssh"
        self._scp_cmd = env_scp_cmd or _derive_tool(self._ssh_cmd, "ssh", "scp")
        self._tar_cmd = env_tar_cmd or shutil.which("tar") or "tar"

        # ControlMaster socket path for SSH connection multiplexing.
        # All ssh/scp calls to the same host reuse one TCP connection.
        # Enabled by default on every OS; set VB_DISABLE_CONTROL_MASTER=1
        # to opt out if a specific platform trips mux errors.
        _disable_cm = os.environ.get("VB_DISABLE_CONTROL_MASTER", "").strip().lower() in ("1", "true", "yes")
        _force_cm = os.environ.get("VB_FORCE_CONTROL_MASTER", "").strip().lower() in ("1", "true", "yes")
        self._use_control_master = (
            self._backend == "openssh"
            and (_force_cm or (not _disable_cm))
        )

        self._control_path = _short_control_path(host, user, jump_host)

        # Persistent SSH shell = one long-lived ``ssh host sh -s`` subprocess
        # shared by every run_command call.  Turns N cold handshakes into 1.
        #
        # POSIX: always allowed when the caller asks for it.
        # Windows: historically disabled after stdin-pipe lifetime issues
        # with ``-J`` + ``ControlMaster=auto`` on native ssh.exe.  Re-enable
        # *only* when neither of those risk factors is present, i.e. direct
        # connection with mux off.  Users who need both features can still
        # set VB_DISABLE_CONTROL_MASTER=1 to trade mux for persistent-shell
        # on Windows.
        if self._backend in ("paramiko", "relay"):
            self._persistent_shell_enabled = False
        elif os.name == "nt":
            self._persistent_shell_enabled = (
                persistent_shell
                and not self._use_control_master
                and not jump_host
            )
        else:
            self._persistent_shell_enabled = persistent_shell

        if not self._use_control_master:
            logger.debug("ControlMaster disabled (os=%s, env_override=%s)", os.name, _disable_cm)
        if persistent_shell and not self._persistent_shell_enabled:
            logger.debug(
                "Persistent SSH shell disabled for %s (os=%s, use_cm=%s, jump=%s)",
                host, os.name, self._use_control_master, bool(jump_host),
            )

        self._shell_proc: subprocess.Popen[Any] | None = None
        self._shell_queue: queue.Queue[str | None] | None = None
        self._shell_reader: threading.Thread | None = None
        self._shell_lock = threading.RLock()

        # Port-forwarding tunnel state
        self._tunnel_proc: subprocess.Popen[Any] | None = None
        self._tunnel_pid: int | None = None
        self._tunnel_identity: dict[str, Any] | None = None
        self._tunnel_ports: tuple[int, int] | None = None
        self._tunnel_using_external = False
        self._tunnel_stderr_path: str | None = None
        self._last_tunnel_stderr: str = ""

        self._paramiko_backend: Any | None = None
        self._relay_backend: Any | None = None
        if self._backend == "paramiko":
            from virtuoso_bridge.transport.paramiko_backend import ParamikoSessionBackend

            self._paramiko_backend = ParamikoSessionBackend(
                host=host,
                user=user,
                jump_host=jump_host,
                jump_user=jump_user,
                ssh_key_path=ssh_key_path,
                ssh_config_path=self._ssh_config_path,
                ssh_cmd=self._ssh_cmd,
                connect_timeout=connect_timeout,
                max_sessions=max_sessions,
                proxy_url=self._proxy_url,
            )
        elif self._backend == "relay":
            from virtuoso_bridge.transport.relay_backend import RelaySessionBackend

            self._relay_backend = RelaySessionBackend(
                host=host,
                user=user,
                connect_timeout=connect_timeout,
                max_sessions=max_sessions,
            )
            # Reuse the identical 7-method session backend delegation path.
            self._paramiko_backend = self._relay_backend

    @property
    def host(self) -> str:
        """Target hostname."""
        return self._host

    @property
    def user(self) -> str | None:
        """SSH user name."""
        return self._user

    @property
    def backend(self) -> str:
        """Selected command/file-transfer SSH backend."""
        return self._backend

    @property
    def max_sessions(self) -> int:
        """Maximum concurrent sessions on a multiplexed Paramiko transport."""
        return self._max_sessions

    @property
    def persistent_shell_enabled(self) -> bool:
        """Whether run_command / upload_text reuse one SSH shell."""
        return self._persistent_shell_enabled

    # -- port-forwarding tunnel ----------------------------------------------

    def start_port_forward(self, port: int, settle: float = 1.5, *, remote_port: int | None = None) -> subprocess.Popen[Any] | None:
        """Start a persistent SSH port-forwarding tunnel.

        *port* is the local port to bind.  *remote_port* is the port on the
        remote side; defaults to *port* when not specified.

        Returns the Popen process on success, or None if reusing an existing
        tunnel (port already reachable).  Raises RuntimeError on failure.
        """
        if remote_port is None:
            remote_port = port

        popen_env: dict[str, str] | None = None
        if self._relay_backend is not None:
            cmd = self._relay_backend.build_port_forward_cmd(port, remote_port)
            popen_env = self._relay_backend.port_forward_env()
            logger.info("Starting VBR Relay tunnel: %s", " ".join(cmd))
        else:
            cmd = [self._ssh_cmd]
            # A long-lived forward must own its own ssh process.  Attaching it to
            # a command-session ControlMaster makes the local listener disappear
            # when that master is retired (observed with macOS + ProxyJump after a
            # successful initial health check).  Explicit ``none`` also overrides
            # multiplexing enabled in ~/.ssh/config.
            cmd += self._common_ssh_options(control_master=False)
            cmd += [
                "-o", "ControlMaster=no",
                "-o", "ControlPath=none",
                "-o", "ControlPersist=no",
            ]
            cmd += [
                "-o", "ExitOnForwardFailure=yes",
                "-N",
                "-L", f"{port}:127.0.0.1:{remote_port}",
            ]
            if self._user:
                cmd.append(f"{self._user}@{self._host}")
            else:
                cmd.append(self._host)

            logger.info("Starting SSH tunnel: %s", " ".join(cmd))
        if self._verbose:
            print(f"[cmd] {' '.join(cmd)}", file=sys.stderr, flush=True)

        self._last_tunnel_stderr = ""

        if os.name == "nt":
            # Capture stderr so we can surface "banner exchange timeout"
            # / "permission denied" etc. to the user.  Previously this
            # was DEVNULL and any failure became an opaque "rc=1".
            tunnel_stderr_file = tempfile.NamedTemporaryFile(
                prefix="vb_tunnel_stderr_", suffix=".log", delete=False
            )
            tunnel_stderr_path = tunnel_stderr_file.name
            tunnel_stderr_file.close()
            try:
                with open(tunnel_stderr_path, "wb") as stderr_fh:
                    proc = subprocess.Popen(
                        cmd,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=stderr_fh,
                        env=popen_env,
                        **_windows_no_window_kwargs(detached=True, new_process_group=True),
                    )
            except Exception:
                _unlink_quietly(tunnel_stderr_path)
                raise
            # Jump-host cold handshakes can exceed 10 s (slow PAM,
            # flaky banner exchange).  The previous 3 s budget was
            # below the P50 of observed cold handshakes and made the
            # tunnel start appear to fail when it was merely still
            # handshaking.  Align with the probe ConnectTimeout.
            jh_settle = max(settle, 30.0) if self._jump_host else max(settle, 10.0)
            deadline = time.monotonic() + jh_settle
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                if self.can_reach_port(port):
                    if proc.poll() is not None:
                        break
                    self._tunnel_proc = proc
                    self._tunnel_pid = proc.pid
                    self._tunnel_identity = _process_identity(proc.pid)
                    self._tunnel_ports = (port, remote_port)
                    self._tunnel_using_external = False
                    self._tunnel_stderr_path = (
                        None if _unlink_quietly(tunnel_stderr_path) else tunnel_stderr_path
                    )
                    return proc
                time.sleep(0.1)
            if self.can_reach_port(port):
                _terminate_process(proc)
                _unlink_quietly(tunnel_stderr_path)
                logger.info("Reusing existing tunnel at localhost:%d", port)
                self._tunnel_using_external = True
                return None
            _terminate_process(proc)
            rc = proc.poll()
            raw = ""
            stderr_tail = ""
            try:
                with open(tunnel_stderr_path, "rb") as f:
                    raw = f.read().decode("utf-8", errors="replace").strip()
                if raw:
                    stderr_tail = " | " + raw.splitlines()[-1]
            except OSError:
                pass
            self._last_tunnel_stderr = raw
            _unlink_quietly(tunnel_stderr_path)
            detail = f" (rc={rc})" if rc is not None else ""
            raise RuntimeError(
                f"SSH tunnel failed to start on Windows{detail}{stderr_tail}"
            )

        stderr_fd, tunnel_stderr_path = tempfile.mkstemp(
            prefix="vb_tunnel_stderr_", suffix=".log"
        )
        try:
            with os.fdopen(stderr_fd, "wb") as stderr_fh:
                popen_kwargs: dict[str, Any] = {
                    "stdin": subprocess.DEVNULL,
                    "stdout": subprocess.DEVNULL,
                    "start_new_session": True,
                    "stderr": stderr_fh,
                    "env": popen_env,
                }
                proc = subprocess.Popen(cmd, **popen_kwargs)
        except Exception:
            _unlink_quietly(tunnel_stderr_path)
            raise

        try:
            jh_settle = max(settle, 3.0) if self._jump_host else settle
            deadline = time.monotonic() + jh_settle
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                time.sleep(0.1)

            if proc.poll() is not None:
                err_msg = ""
                try:
                    with open(tunnel_stderr_path, "rb") as f:
                        err_msg = f.read().decode("utf-8", errors="ignore")
                except OSError:
                    pass
                if not err_msg and proc.stderr and proc.stderr.readable():
                    try:
                        err_msg = proc.stderr.read().decode("utf-8", errors="ignore")
                    except (OSError, ValueError):
                        pass
                    try:
                        proc.stderr.close()
                    except OSError:
                        pass
                self._last_tunnel_stderr = err_msg
                # A different, already-running forward may own the local port.
                if self.can_reach_port(port):
                    logger.info("Port forward active at localhost:%d (external process)", port)
                    self._tunnel_using_external = True
                    return None
                if "address already in use" in err_msg.lower():
                    logger.info("Reusing existing tunnel at localhost:%d", port)
                    self._tunnel_using_external = True
                    return None
                try:
                    proc.stderr = io.BytesIO(err_msg.encode("utf-8"))
                except (AttributeError, TypeError):
                    pass
                return proc  # failed — caller inspects poll/stderr
            self._tunnel_proc = proc
            self._tunnel_pid = proc.pid
            self._tunnel_identity = _process_identity(proc.pid)
            self._tunnel_ports = (port, remote_port)
            self._tunnel_using_external = False
            return proc  # running
        finally:
            # On POSIX, unlinking while ssh -N holds the fd removes the temp
            # path immediately without leaving an unread pipe buffer.
            _unlink_quietly(tunnel_stderr_path)

    def stop_port_forward(self) -> None:
        """Stop the standalone port-forwarding process by PID."""
        if self._tunnel_proc is not None:
            if self._tunnel_proc.poll() is None:
                logger.info("Terminating SSH tunnel (PID %d)", self._tunnel_proc.pid)
                try:
                    os.kill(self._tunnel_proc.pid, signal.SIGTERM)
                except (OSError, PermissionError):
                    pass
                try:
                    self._tunnel_proc.wait(timeout=2)
                except (AttributeError, OSError, subprocess.TimeoutExpired):
                    pass
        elif self._tunnel_pid:
            local_port, remote_port = self._tunnel_ports or (None, None)
            if _saved_tunnel_pid_matches(
                self._tunnel_pid,
                self._tunnel_identity,
                local_port=local_port,
                remote_port=remote_port,
            ):
                logger.info("Terminating SSH tunnel (PID %d)", self._tunnel_pid)
                try:
                    os.kill(self._tunnel_pid, signal.SIGTERM)
                except (OSError, PermissionError):
                    pass
            else:
                logger.warning(
                    "Refusing to terminate PID %d: process identity does not match saved SSH tunnel",
                    self._tunnel_pid,
                )
        if self._tunnel_stderr_path:
            _unlink_quietly(self._tunnel_stderr_path)
        self._tunnel_proc = None
        self._tunnel_pid = None
        self._tunnel_identity = None
        self._tunnel_ports = None
        self._tunnel_using_external = False
        self._tunnel_stderr_path = None

    @property
    def is_tunnel_alive(self) -> bool:
        if self._tunnel_proc is not None and self._tunnel_proc.poll() is None:
            return True
        if self._tunnel_using_external and self._tunnel_pid:
            return _pid_is_alive(self._tunnel_pid)
        return False

    def detach_port_forward(self) -> None:
        """Forget an attached forward without terminating its SSH process."""
        self._tunnel_proc = None
        self._tunnel_pid = None
        self._tunnel_identity = None
        self._tunnel_ports = None
        self._tunnel_using_external = False
        self._tunnel_stderr_path = None

    @property
    def tunnel_pid(self) -> int | None:
        if self._tunnel_proc is not None and self._tunnel_proc.poll() is None:
            return self._tunnel_proc.pid
        return self._tunnel_pid

    @tunnel_pid.setter
    def tunnel_pid(self, value: int | None) -> None:
        self._tunnel_pid = value
        if value is not None:
            self._tunnel_using_external = True

    @property
    def tunnel_identity(self) -> dict[str, Any] | None:
        return self._tunnel_identity

    @tunnel_identity.setter
    def tunnel_identity(self, value: dict[str, Any] | None) -> None:
        self._tunnel_identity = value

    @staticmethod
    def can_reach_port(port: int) -> bool:
        """Check if localhost:port accepts TCP connections."""
        try:
            s = socket.create_connection(("127.0.0.1", port), timeout=2)
            s.close()
            return True
        except (ConnectionRefusedError, OSError):
            return False

    # -- connection test -------------------------------------------------------

    def test_connection(self, timeout: float | None = None) -> bool:
        """Test SSH connectivity to the remote host."""
        if self._paramiko_backend is not None:
            return self._paramiko_backend.test_connection(
                self._connect_timeout if timeout is None else timeout
            )
        budget = _TimeoutBudget.start(timeout, self._connect_timeout)
        cmd = self._build_ssh_base() + ["-T", "exit", "0"]
        logger.debug("Testing SSH connection: %s", cmd)
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=budget.remaining(cmd),
                **_windows_no_window_kwargs(),
            )
            success = result.returncode == 0
            if success:
                logger.info("SSH connection to %s succeeded", self._host)
            else:
                summarized = self._summarize_ssh_transport_error(result.stderr)
                logger.warning(
                    "SSH connection to %s failed: returncode=%d stderr=%s",
                    self._host,
                    result.returncode,
                    summarized,
                )
            return success
        except subprocess.TimeoutExpired:
            logger.warning(
                "SSH connection to %s timed out after %gs",
                self._host,
                budget.timeout,
            )
            return False
        except FileNotFoundError:
            logger.error("SSH executable not found: %s", self._ssh_cmd)
            return False
        except OSError as exc:
            logger.error("SSH connection error: %s", exc)
            return False

    def run_command(self, command: str, timeout: float | None = None) -> CommandResult:
        """Execute a command on the remote host via SSH."""
        budget = _TimeoutBudget.start(timeout, self._timeout)
        if self._paramiko_backend is not None:
            logger.info("[server] %s", command)
            rc, stdout, stderr = self._paramiko_backend.run_command(
                command,
                timeout=budget.remaining(command),
            )
            return CommandResult(returncode=rc, stdout=stdout, stderr=stderr)
        if self._persistent_shell_enabled:
            try:
                return self._run_via_persistent_shell_with_retry(
                    command,
                    _budget=budget,
                )
            except subprocess.TimeoutExpired:
                raise
            except Exception as exc:  # noqa: BLE001
                self._log_persistent_shell_fallback("Persistent SSH shell failed", exc)

        return self._run_command_once(command, _budget=budget)

    def run_detached(self, command: str, log_path: str,
                     timeout: float | None = None) -> int:
        """Start *command* on the remote host so it outlives this SSH session.

        Returns the remote process ID. The job runs under ``sh`` in its own
        session (``setsid``), so a csh login shell neither rejects the
        ``> log 2>&1`` redirection ("Ambiguous output redirect") nor kills
        the job when SSH disconnects. stdout and stderr go to *log_path*.
        """
        result = self.run_command(
            f"$(command -v setsid) nohup sh -c {shlex.quote(command)} "
            f"> {shlex.quote(log_path)} 2>&1 < /dev/null & echo $!",
            timeout=timeout,
        )
        pid = result.stdout.strip().splitlines()[-1:] if result.stdout else []
        if result.returncode != 0 or not pid or not pid[0].isdigit():
            raise RuntimeError(
                self.describe_ssh_command_failure("start detached command", result))
        return int(pid[0])

    def _print_cmd(self, cmd: list[str]) -> None:
        logger.info("[local] %s", " ".join(cmd))
        if self._verbose:
            print(f"[cmd] {' '.join(cmd)}", file=sys.stderr, flush=True)

    # Transport-level SSH error patterns that indicate a flaky cold
    # handshake rather than a server-side problem.  Seeing any of these
    # once is common on shared jump hosts (slow banner, intermittent
    # TCP reset); a single retry almost always succeeds because the TCP
    # path and jump-host PAM stack are now warm.  We deliberately
    # exclude "permission denied" / "host key" / "could not resolve" —
    # those are real configuration errors and must not be masked.
    _TRANSIENT_SSH_ERROR_FRAGMENTS = (
        "connection timed out during banner exchange",
        "kex_exchange_identification",
        "connection reset by peer",
        "connection closed by",
        "no route to host",
    )

    @classmethod
    def _is_transient_ssh_error(cls, returncode: int, stderr: str) -> bool:
        if returncode == 0:
            return False
        low = stderr.lower()
        return any(fragment in low for fragment in cls._TRANSIENT_SSH_ERROR_FRAGMENTS)

    # Stderr patterns that mean ControlMaster itself is broken on this
    # platform (Windows OpenSSH variants, non-ASCII ControlPath, old WSL
    # without Unix-socket support, NTFS-illegal chars in the socket name,
    # etc.).  When we see one of these, multiplexing won't work for this
    # session — fall back to per-call handshakes.  We intentionally don't
    # treat these as transient: retrying with CM still on would just fail
    # again the same way.
    _CM_FAILURE_FRAGMENTS = (
        "mux_client_request_session",
        "mux_client_hello_exchange",
        "mux server has been disabled",
        "could not create named pipe",
        "controlpath",  # "ControlPath ... too long", "ControlPath ... not a socket"
        "controlsocket",
        "unix_listener",
        "too long for unix domain socket",
        "getsockname failed",
        "not a socket",
    )

    @classmethod
    def _is_cm_failure(cls, returncode: int, stderr: str) -> bool:
        if returncode == 0:
            return False
        low = stderr.lower()
        return any(fragment in low for fragment in cls._CM_FAILURE_FRAGMENTS)

    def _disable_cm_for_session(self, stderr_summary: str) -> None:
        """Turn off ControlMaster after a runtime failure; warn once."""
        if not self._use_control_master:
            return
        self._use_control_master = False
        logger.warning(
            "ControlMaster failed on %s (%s); disabling for this session. "
            "Set VB_DISABLE_CONTROL_MASTER=1 to silence this warning.",
            self._host,
            stderr_summary or "no detail",
        )

    def _attempt_with_cm_fallback(
        self,
        run_one: Callable[[], tuple[int, bytes, bytes]],
        *,
        budget: _TimeoutBudget,
        command: object,
        max_attempts: int = 3,
    ) -> tuple[int, bytes, bytes]:
        """Repeatedly call ``run_one`` (which builds + runs one ssh/scp/tar
        attempt and returns ``(rc, stdout, stderr)``) until success or
        ``max_attempts`` is exhausted.

        Two failure modes drive a retry:
          - **ControlMaster runtime failure** (e.g. ``mux_client_request_session``
            on Windows OpenSSH or stale socket): disable CM for the session
            via :meth:`_disable_cm_for_session` and retry; the next
            ``run_one`` call rebuilds its ssh command and will pick up the
            no-CM config.
          - **Transient transport flake** ("banner exchange timeout",
            "kex_exchange_identification"): retry without changing config.

        Mirrors the loop structure of :meth:`_run_command_once`. Used by
        upload / download / text-upload paths so they get the same
        graceful CM degradation that ``run_command`` already had.
        """
        rc: int = -1
        out: bytes = b""
        err: bytes = b""
        for attempt in range(max_attempts):
            budget.remaining(command)
            rc, out, err = run_one()
            if rc == 0:
                return rc, out, err
            err_text = err.decode("utf-8", errors="replace") if isinstance(err, bytes) else str(err)
            if self._is_cm_failure(rc, err_text):
                stderr_first = err_text.strip().splitlines()[0] if err_text.strip() else ""
                self._disable_cm_for_session(stderr_first)
                continue
            if self._is_transient_ssh_error(rc, err_text):
                if attempt + 1 < max_attempts:
                    logger.info(
                        "Transient SSH error on %s (rc=%d); retrying",
                        self._host, rc,
                    )
                continue
            break
        return rc, out, err

    def _run_command_once(
        self,
        command: str,
        timeout: float | None = None,
        *,
        _budget: _TimeoutBudget | None = None,
    ) -> CommandResult:
        budget = _budget or _TimeoutBudget.start(timeout, self._timeout)
        # Pipe the command to `ssh host sh -l` via stdin so it always runs in
        # a POSIX login shell regardless of the remote user's login shell
        # (which may be csh).  Using -l (login) sources /etc/profile and
        # ~/.profile, making tools like python3 visible via PATH.  sh -l only
        # reads sh-syntax profiles, never ~/.cshrc, so existing csh users are
        # unaffected.
        # Passing the command as an SSH argument would have the login shell
        # interpret it, breaking sh syntax (&&, ${VAR:-}, etc.) if login=csh.
        logger.info("[server] %s", command)
        # Use bytes (text=False) to bypass Windows universal-newlines translation
        # of '\n' → '\r\n' on stdin. Heredoc payloads (cat > file << EOF ...)
        # otherwise land on the remote with CRLF line endings, which csh reads
        # as part of the next token (e.g. `source /path/to/cshrc\r` → file not
        # found). On POSIX the behavior is identical to text mode.
        #
        # Retry up to 3 times.  Two failure modes deserve a retry:
        #   - Transient transport flakes ("banner exchange timeout",
        #     "kex_exchange_identification") on shared jump hosts.  A
        #     second attempt almost always succeeds because TCP/KEX state
        #     is now warm.
        #   - ControlMaster runtime failures (Windows OpenSSH variants,
        #     bad ControlPath, old WSL).  Retrying with CM still on would
        #     fail the same way; instead we disable CM for the session
        #     and rebuild cmd without the mux options, then retry.
        # 3 attempts = 1 initial + 1 transient retry + 1 post-CM-fallback retry.
        attempts = 3
        last: subprocess.CompletedProcess[bytes] | None = None
        for attempt in range(attempts):
            cmd = self._build_ssh_base() + ["sh", "-l"]
            self._print_cmd(cmd)
            last = subprocess.run(
                cmd,
                input=command.encode("utf-8"),
                capture_output=True,
                text=False,
                timeout=budget.remaining(cmd),
                **_windows_no_window_kwargs(),
            )
            stderr_text = last.stderr.decode("utf-8", errors="replace")
            if last.returncode == 0:
                break
            stderr_first = stderr_text.strip().splitlines()[0] if stderr_text.strip() else ""
            if self._is_cm_failure(last.returncode, stderr_text):
                self._disable_cm_for_session(stderr_first)
                continue
            if self._is_transient_ssh_error(last.returncode, stderr_text):
                if attempt + 1 < attempts:
                    logger.info(
                        "Transient SSH error on %s (rc=%d); retrying once: %s",
                        self._host,
                        last.returncode,
                        stderr_first,
                    )
                continue
            break
        assert last is not None
        stdout = last.stdout.decode("utf-8", errors="replace")
        stderr = last.stderr.decode("utf-8", errors="replace")
        logger.debug(
            "Remote command returned %d (stdout=%d bytes, stderr=%d bytes)",
            last.returncode,
            len(stdout),
            len(stderr),
        )
        return CommandResult(returncode=last.returncode, stdout=stdout, stderr=stderr)

    def upload(
        self,
        local_path: Path,
        remote_path: str,
        recursive: bool = False,
        timeout: float | None = None,
    ) -> CommandResult:
        """Upload a file or directory to the remote host via tar pipe."""
        budget = _TimeoutBudget.start(timeout, self._timeout)
        if not local_path.exists():
            raise FileNotFoundError(f"Local path not found: {local_path}")
        plans = build_tar_upload_plans(
            self._tar_cmd,
            [(local_path, remote_path)],
        )
        result = self._execute_tar_upload_plans(plans, budget)
        if result.returncode != 0:
            logger.warning("tar upload failed (rc=%d): %s", result.returncode, result.stderr.strip())
        else:
            logger.debug("Upload completed successfully")
        return result

    def upload_batch(
        self,
        files: list[tuple[Path, str]],
        timeout: float | None = None,
    ) -> CommandResult:
        """Upload multiple files in a single tar pipe (all to the same remote dir)."""
        if not files:
            return CommandResult(returncode=0, stdout="", stderr="")

        budget = _TimeoutBudget.start(timeout, self._timeout)
        plans = build_tar_upload_plans(self._tar_cmd, files)
        return self._execute_tar_upload_plans(plans, budget)

    def upload_text(self, text: str, remote_path: str, timeout: float | None = None) -> CommandResult:
        """Upload a UTF-8 text string as a file to the remote host via SSH."""
        budget = _TimeoutBudget.start(timeout, self._timeout)
        text_bytes = text.encode("utf-8")
        plan = build_text_upload_plan(remote_path, text_bytes)
        if self._paramiko_backend is not None:
            rc, stdout, stderr = self._paramiko_backend.upload_text(
                plan,
                text_bytes,
                timeout=budget.remaining(remote_path),
            )
            return CommandResult(returncode=rc, stdout=stdout, stderr=stderr)
        if self._persistent_shell_enabled:
            log_summary = f"upload_text ({len(text_bytes)} bytes) -> {remote_path}"
            try:
                return self._run_via_persistent_shell_with_retry(
                    plan.persistent_command(text_bytes),
                    _budget=budget,
                    log_summary=log_summary,
                )
            except subprocess.TimeoutExpired:
                raise
            except Exception as exc:  # noqa: BLE001
                self._log_persistent_shell_fallback("Persistent SSH text upload failed", exc)

        logger.debug("Uploading text payload (%d chars) -> %s:%s", len(text), self._host, remote_path)

        def _attempt() -> tuple[int, bytes, bytes]:
            # Rebuild ssh command per attempt so a CM-disable mid-loop
            # picks up the no-mux config on the next try.
            cmd = self._build_ssh_base() + [plan.remote_command]
            if self._verbose:
                print(f"[cmd] {' '.join(cmd)}  # upload -> {remote_path}", file=sys.stderr, flush=True)
            r = subprocess.run(
                cmd,
                input=text_bytes,
                capture_output=True,
                text=False,
                timeout=budget.remaining(cmd),
                **_windows_no_window_kwargs(),
            )
            return r.returncode, r.stdout or b"", r.stderr or b""

        rc, out, err = self._attempt_with_cm_fallback(
            _attempt,
            budget=budget,
            command=plan.remote_command,
        )
        if rc != 0:
            err_text = _as_text(err).strip()
            logger.warning("SSH text upload failed (rc=%d): %s", rc, err_text)
        else:
            logger.debug("Text upload completed successfully")
        return CommandResult(returncode=rc, stdout=_as_text(out), stderr=_as_text(err))

    def download(
        self,
        remote_path: str,
        local_path: Path,
        recursive: bool = False,
        timeout: float | None = None,
    ) -> CommandResult:
        """Download a file or directory from the remote host via tar pipe or scp."""
        budget = _TimeoutBudget.start(timeout, self._timeout)

        if recursive:
            return self._download_via_tar(
                remote_path,
                local_path,
                _budget=budget,
            )

        local_path.parent.mkdir(parents=True, exist_ok=True)
        plan = build_file_download_plan(remote_path, local_path)

        if self._paramiko_backend is not None:
            rc, stdout, stderr = self._paramiko_backend.download_file(
                plan,
                timeout=budget.remaining(remote_path),
            )
            return CommandResult(returncode=rc, stdout=stdout, stderr=stderr)

        logger.debug("Downloading via scp %s:%s -> %s", self._host, remote_path, local_path)

        def _attempt() -> tuple[int, bytes, bytes]:
            discard_stage(plan.stage_path)
            plan.stage_path.mkdir(parents=True)
            # Rebuild scp command per attempt so a CM-disable mid-loop
            # picks up the no-mux config on the next try.
            cmd = [self._scp_cmd] + self._common_ssh_options()
            cmd += [
                self._remote_scp_target(plan.remote_path),
                str(plan.staged_item),
            ]
            self._print_cmd(cmd)
            r = subprocess.run(
                cmd,
                capture_output=True,
                text=False,         # bytes for the helper
                timeout=budget.remaining(cmd),
                **_windows_no_window_kwargs(),
            )
            return r.returncode, r.stdout or b"", r.stderr or b""

        try:
            rc, out, err = self._attempt_with_cm_fallback(
                _attempt,
                budget=budget,
                command=remote_path,
            )
        except Exception:
            discard_stage(plan.stage_path)
            raise
        if rc != 0:
            discard_stage(plan.stage_path)
            err_text = _as_text(err).strip()
            logger.warning("download (scp) failed (rc=%d): %s", rc, err_text)
        else:
            install_staged_item(
                plan.stage_path,
                plan.staged_item,
                plan.local_path,
            )
            logger.debug("Download completed successfully")
        return CommandResult(returncode=rc, stdout=_as_text(out), stderr=_as_text(err))

    def _download_via_tar(
        self,
        remote_path: str,
        local_path: Path,
        *,
        timeout: float | None = None,
        _budget: _TimeoutBudget | None = None,
    ) -> CommandResult:
        """Download a directory recursively using tar czf piped over SSH."""
        budget = _budget or _TimeoutBudget.start(timeout, self._timeout)
        try:
            plan = build_tar_download_plan(self._tar_cmd, remote_path, local_path)
        except ValueError as exc:
            return CommandResult(returncode=1, stdout="", stderr=str(exc))
        if self._paramiko_backend is not None:
            rc, stdout, stderr = self._paramiko_backend.download_tar(
                plan,
                timeout=budget.remaining(remote_path),
            )
            return CommandResult(returncode=rc, stdout=stdout, stderr=stderr)
        return self._execute_openssh_download_plan(plan, budget)

    def _execute_tar_upload_plans(
        self,
        plans: tuple[TarUploadPlan, ...],
        budget: _TimeoutBudget,
    ) -> CommandResult:
        for plan in plans:
            if self._paramiko_backend is not None:
                rc, stdout, stderr = self._paramiko_backend.upload_tar(
                    plan,
                    timeout=budget.remaining(plan.remote_command),
                )
                result = CommandResult(rc, stdout, stderr)
            else:
                result = self._execute_openssh_upload_plan(plan, budget)
            if result.returncode != 0:
                return result
        return CommandResult(returncode=0, stdout="", stderr="")

    def _execute_openssh_upload_plan(
        self,
        plan: TarUploadPlan,
        budget: _TimeoutBudget,
    ) -> CommandResult:
        local_command = list(plan.local_command)

        def _attempt() -> tuple[int, bytes, bytes]:
            ssh_command = self._build_ssh_base() + [plan.remote_command]
            if self._verbose:
                print(
                    f"[cmd] {' '.join(local_command)} | {' '.join(ssh_command)}",
                    file=sys.stderr,
                    flush=True,
                )
            tar_process: subprocess.Popen[Any] | None = None
            ssh_process: subprocess.Popen[Any] | None = None
            streams: list[Any] = []
            workers: list[threading.Thread] = []
            failures: "queue.Queue[BaseException]" = queue.Queue()
            tar_stderr_chunks: list[bytes] = []
            try:
                budget.remaining(local_command)
                tar_process = subprocess.Popen(
                    local_command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    **_windows_no_window_kwargs(),
                )
                if tar_process.stdout is None or tar_process.stderr is None:
                    raise OSError("Failed to allocate local tar pipes")
                streams.extend([tar_process.stdout, tar_process.stderr])
                stderr_worker = threading.Thread(
                    target=drain_stream,
                    args=(tar_process.stderr, tar_stderr_chunks, failures),
                    daemon=True,
                )
                workers.append(stderr_worker)
                stderr_worker.start()

                budget.remaining(ssh_command)
                ssh_process = subprocess.Popen(
                    ssh_command,
                    stdin=tar_process.stdout,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    **_windows_no_window_kwargs(),
                )
                if ssh_process.stdout is not None:
                    streams.append(ssh_process.stdout)
                if ssh_process.stderr is not None:
                    streams.append(ssh_process.stderr)
                tar_process.stdout.close()
                ssh_stdout, ssh_stderr = ssh_process.communicate(
                    timeout=budget.remaining(ssh_command)
                )
                tar_process.wait(timeout=budget.remaining(local_command))
                stderr_worker.join(timeout=budget.remaining(local_command))
                if stderr_worker.is_alive():
                    raise subprocess.TimeoutExpired(
                        local_command,
                        budget.timeout,
                    )
                if not failures.empty():
                    raise failures.get()
            except Exception:
                _stop_pipeline(
                    [process for process in (ssh_process, tar_process) if process],
                    streams,
                    workers,
                )
                raise
            for stream in streams:
                try:
                    stream.close()
                except OSError:
                    pass
            if tar_process.returncode != 0 and ssh_process.returncode == 0:
                tar_stderr = b"".join(tar_stderr_chunks)
                return tar_process.returncode, ssh_stdout or b"", tar_stderr
            return ssh_process.returncode, ssh_stdout or b"", ssh_stderr or b""

        rc, stdout, stderr = self._attempt_with_cm_fallback(
            _attempt,
            budget=budget,
            command=plan.remote_command,
        )
        return CommandResult(rc, _as_text(stdout), _as_text(stderr))

    def _execute_openssh_download_plan(
        self,
        plan: TarDownloadPlan,
        budget: _TimeoutBudget,
    ) -> CommandResult:
        plan.local_path.parent.mkdir(parents=True, exist_ok=True)
        plan.stage_path.mkdir(parents=True)
        ssh_command = self._build_ssh_base() + [plan.remote_command]
        local_command = list(plan.local_command)
        if self._verbose:
            print(
                f"[cmd] {' '.join(ssh_command)} | {' '.join(local_command)}"
                f"  # download {plan.remote_path} -> {plan.local_path}",
                file=sys.stderr,
                flush=True,
            )
        logger.debug(
            "Downloading via tar pipe %s:%s -> %s",
            self._host,
            plan.remote_path,
            plan.local_path,
        )

        budget.remaining(ssh_command)
        ssh_process = subprocess.Popen(
            ssh_command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **_windows_no_window_kwargs(),
        )
        streams: list[Any] = []
        workers: list[threading.Thread] = []
        failures: "queue.Queue[BaseException]" = queue.Queue()
        ssh_stderr_chunks: list[bytes] = []
        if ssh_process.stdout is not None:
            streams.append(ssh_process.stdout)
        if ssh_process.stderr is not None:
            streams.append(ssh_process.stderr)
            stderr_worker = threading.Thread(
                target=drain_stream,
                args=(ssh_process.stderr, ssh_stderr_chunks, failures),
                daemon=True,
            )
            workers.append(stderr_worker)
            stderr_worker.start()
        try:
            budget.remaining(local_command)
            tar_process = subprocess.Popen(
                local_command,
                stdin=ssh_process.stdout,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=plan.stage_path,
                **_windows_no_window_kwargs(),
            )
        except Exception:
            _stop_pipeline([ssh_process], streams, workers)
            discard_stage(plan.stage_path)
            raise
        if tar_process.stdout is not None:
            streams.append(tar_process.stdout)
        if tar_process.stderr is not None:
            streams.append(tar_process.stderr)
        if ssh_process.stdout:
            ssh_process.stdout.close()

        try:
            _tar_stdout, tar_stderr = tar_process.communicate(
                timeout=budget.remaining(local_command)
            )
            ssh_process.wait(timeout=budget.remaining(ssh_command))
            for worker in workers:
                worker.join(timeout=budget.remaining(ssh_command))
                if worker.is_alive():
                    raise subprocess.TimeoutExpired(
                        ssh_command,
                        budget.timeout,
                    )
            if not failures.empty():
                raise failures.get()
        except Exception:
            _stop_pipeline(
                [ssh_process, tar_process],
                streams,
                workers,
            )
            discard_stage(plan.stage_path)
            raise

        for stream in streams:
            try:
                stream.close()
            except OSError:
                pass

        if ssh_process.returncode != 0 or tar_process.returncode != 0:
            discard_stage(plan.stage_path)
            ssh_stderr = _as_text(b"".join(ssh_stderr_chunks))
            combined = (
                f"SSH error: {ssh_stderr.strip()} | "
                f"Tar error: {_as_text(tar_stderr).strip()}"
            )
            return CommandResult(
                returncode=ssh_process.returncode or tar_process.returncode,
                stdout="",
                stderr=combined,
            )
        if not (plan.staged_item.exists() or plan.staged_item.is_symlink()):
            discard_stage(plan.stage_path)
            return CommandResult(
                returncode=1,
                stdout="",
                stderr=(
                    "Downloaded archive did not contain expected directory: "
                    f"{plan.staged_item.name}"
                ),
            )
        install_staged_path(plan)
        return CommandResult(returncode=0, stdout="", stderr="")

    def ensure_persistent_shell(
        self,
        timeout: float | None = None,
        *,
        _budget: _TimeoutBudget | None = None,
    ) -> None:
        """Start the reusable SSH shell on first use."""
        if not self._persistent_shell_enabled:
            return

        budget = _budget or _TimeoutBudget.start(timeout, self._connect_timeout)
        with self._shell_lock:
            if self._shell_proc is not None and self._shell_proc.poll() is None:
                return

            self._close_persistent_shell_locked(_budget=budget)
            cmd = self._build_ssh_base() + ["sh", "-l", "-s"]
            logger.info("Starting persistent SSH shell: %s", " ".join(cmd))
            self._print_cmd(cmd)
            budget.remaining(cmd)
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=False,
                bufsize=0,
                **_windows_no_window_kwargs(),
            )
            if proc.stdin is None or proc.stdout is None:
                proc.terminate()
                raise RuntimeError("Failed to allocate pipes for persistent SSH shell.")

            self._shell_proc = proc
            self._shell_queue = queue.Queue()
            self._shell_reader = threading.Thread(
                target=self._pump_shell_output,
                args=(proc.stdout, self._shell_queue),
                daemon=True,
                name=f"ssh-shell-{self._host}",
            )
            self._shell_reader.start()

            try:
                probe = self._run_command_via_persistent_shell_locked(
                    ":",
                    _budget=budget,
                )
            except Exception:
                self._close_persistent_shell_locked(_budget=budget)
                raise

            if probe.returncode != 0:
                self._close_persistent_shell_locked(_budget=budget)
                details = self._summarize_ssh_transport_error(probe.stderr.strip() or probe.stdout.strip())
                raise RuntimeError(
                    f"Persistent SSH shell probe failed: {details}"
                )

    def close(self) -> None:
        """Release any persistent SSH resources held by this runner."""
        if self._paramiko_backend is not None:
            self._paramiko_backend.close()
        with self._shell_lock:
            self._close_persistent_shell_locked()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:  # noqa: BLE001
            pass

    def _log_persistent_shell_fallback(self, message: str, exc: Exception) -> None:
        """Log a fallback from the persistent shell at the right severity."""
        if _INTERPRETER_SHUTTING_DOWN or "interpreter shutdown" in str(exc).lower():
            logger.debug("%s for %s; falling back to one-shot SSH: %s", message, self._host, exc)
            return
        logger.warning("%s for %s; falling back to one-shot SSH: %s", message, self._host, exc)

    def describe_ssh_command_failure(self, action: str, result: CommandResult) -> str:
        """Format an SSH/SCP failure without leaking low-level transport noise."""
        details = self._summarize_ssh_transport_error(result.stderr or result.stdout)
        if details:
            return f"Failed to {action}: {details}"
        return f"Failed to {action}: SSH command exited with code {result.returncode}."

    def _summarize_ssh_transport_error(self, raw_message: str | None) -> str:
        text = " ".join((raw_message or "").split())
        if not text:
            return f"SSH connection to {self._host} failed."

        lower = text.lower()
        if "could not resolve hostname" in lower:
            return (
                f"SSH host lookup failed for {self._host}. "
                "Check ~/.ssh/config, VB_REMOTE_HOST, and VB_JUMP_HOST."
            )
        if "permission denied" in lower:
            return (
                f"SSH authentication failed for {self._host}. "
                "Check your SSH key, username, and remote access permissions."
            )
        if "connection timed out" in lower or "operation timed out" in lower or "no route to host" in lower:
            return (
                f"SSH connection to {self._host} timed out. "
                "Check network access, VPN, and SSH reachability."
            )
        if "connection refused" in lower and "port 22" in lower:
            return f"SSH server on {self._host} refused the connection."
        if (
            "unknown port 65535" in lower
            or "kex_exchange_identification" in lower
            or "connection closed by" in lower
        ):
            if self._jump_host:
                return (
                    f"SSH connection to {self._host} was closed before login. "
                    f"Check the jump host {self._jump_host} and the target host SSH path."
                )
            return (
                f"SSH connection to {self._host} was closed before login. "
                "Check that the host is reachable and your SSH config is correct."
            )
        return text

    @staticmethod
    def _is_retryable_persistent_shell_error(exc: Exception) -> bool:
        message = str(exc).lower()
        retryable_fragments = (
            "invalid base64 payload",
            "unexpected persistent shell protocol line",
            "unexpected persistent shell return line",
            "persistent ssh shell exited unexpectedly",
            "failed to write to persistent ssh shell",
        )
        return any(fragment in message for fragment in retryable_fragments)

    def _run_via_persistent_shell_with_retry(
        self,
        command: str,
        timeout: float | None = None,
        *,
        _budget: _TimeoutBudget | None = None,
        log_summary: str | None = None,
    ) -> CommandResult:
        budget = _budget or _TimeoutBudget.start(timeout, self._timeout)
        budget_label = log_summary if log_summary is not None else command
        last_exc: Exception | None = None
        for attempt in range(2):
            budget.remaining(budget_label)
            try:
                with self._shell_lock:
                    self.ensure_persistent_shell(_budget=budget)
                    return self._run_command_via_persistent_shell_locked(
                        command,
                        _budget=budget,
                        log_summary=log_summary,
                    )
            except subprocess.TimeoutExpired:
                raise
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                with self._shell_lock:
                    self._close_persistent_shell_locked(_budget=budget)
                if attempt == 0 and self._is_retryable_persistent_shell_error(exc):
                    logger.info(
                        "Retrying persistent SSH shell for %s after recoverable protocol error: %s",
                        self._host,
                        exc,
                    )
                    continue
                raise

        if last_exc is not None:
            raise last_exc
        raise RuntimeError("Persistent SSH shell retry path failed without an exception.")

    @staticmethod
    def _pump_shell_output(stream, out_queue: queue.Queue[str | None]) -> None:
        try:
            for line in stream:
                out_queue.put(line.decode("utf-8", errors="replace"))
        finally:
            out_queue.put(None)

    def _run_command_via_persistent_shell_locked(
        self,
        command: str,
        timeout: float | None = None,
        *,
        _budget: _TimeoutBudget | None = None,
        log_summary: str | None = None,
    ) -> CommandResult:
        budget = _budget or _TimeoutBudget.start(timeout, self._timeout)
        budget_label = log_summary if log_summary is not None else command
        proc = self._shell_proc
        out_queue = self._shell_queue
        if proc is None or proc.stdin is None or proc.poll() is not None or out_queue is None:
            raise RuntimeError("Persistent SSH shell is not running.")

        logger.info("[server] %s", budget_label)
        if self._verbose:
            if log_summary is not None:
                print(f"[cmd] {self._host}: {log_summary}", file=sys.stderr, flush=True)
            else:
                # Show a compact summary: first non-empty, non-mkdir, non-probe line
                lines = [l.strip() for l in command.splitlines() if l.strip()]
                summary = next(
                    (l for l in lines if not l.startswith("mkdir ") and l not in (":", "{", "}", "(", ")")),
                    None,
                )
                if summary is None:
                    pass  # suppress pure probe/mkdir-only commands
                else:
                    # Trim heredoc payload: cat > path <<'TOKEN' → cat > path
                    if "<<'" in summary:
                        summary = summary.split("<<'")[0].rstrip()
                    print(f"[cmd] {self._host}: {summary}", file=sys.stderr, flush=True)
        token = uuid.uuid4().hex
        begin_marker = f"__vb_STDOUT_B64_BEGIN_{token}__"
        stderr_marker = f"__vb_STDERR_B64_BEGIN_{token}__"
        rc_prefix = f"__vb_RC_{token}__"
        script = (
            "__vb_stdout=$(mktemp)\n"
            "__vb_stderr=$(mktemp)\n"
            "(\n"
            ":\n"
            f"{command}\n"
            ") >\"$__vb_stdout\" 2>\"$__vb_stderr\"\n"
            "__vb_rc=$?\n"
            f"printf '%s\\n' '{begin_marker}'\n"
            "base64 <\"$__vb_stdout\" | tr -d '\\n'\n"
            f"printf '\\n%s\\n' '{stderr_marker}'\n"
            "base64 <\"$__vb_stderr\" | tr -d '\\n'\n"
            "rm -f \"$__vb_stdout\" \"$__vb_stderr\"\n"
            f"printf '\\n{rc_prefix}%s\\n' \"$__vb_rc\"\n"
        )

        budget.remaining(budget_label)
        try:
            proc.stdin.write(script.encode("utf-8"))
            proc.stdin.flush()
        except OSError as exc:
            raise RuntimeError(f"Failed to write to persistent SSH shell: {exc}") from exc

        stdout_b64 = None
        stderr_b64 = None
        rc = None
        phase = "scan"
        preamble: list[str] = []

        while True:
            remaining = budget.available()
            if remaining <= 0:
                self._close_persistent_shell_locked(_budget=budget)
                raise subprocess.TimeoutExpired(cmd=budget_label, timeout=budget.timeout)
            try:
                line = out_queue.get(timeout=remaining)
            except queue.Empty as exc:
                self._close_persistent_shell_locked(_budget=budget)
                raise subprocess.TimeoutExpired(cmd=budget_label, timeout=budget.timeout) from exc

            if line is None:
                self._close_persistent_shell_locked(_budget=budget)
                raise RuntimeError("Persistent SSH shell exited unexpectedly.")

            stripped = line.rstrip("\r\n")
            if phase == "scan":
                if stripped == begin_marker:
                    phase = "stdout_b64"
                elif stripped:
                    preamble.append(stripped)
                continue
            if phase == "stdout_b64":
                stdout_b64 = stripped
                phase = "expect_stderr_marker"
                continue
            if phase == "expect_stderr_marker":
                if stripped == "":
                    continue
                if stripped != stderr_marker:
                    raise RuntimeError(f"Unexpected persistent shell protocol line: {stripped!r}")
                phase = "stderr_b64"
                continue
            if phase == "stderr_b64":
                stderr_b64 = stripped
                phase = "expect_rc"
                continue
            if phase == "expect_rc":
                if stripped == "":
                    continue
                if stripped.startswith(rc_prefix):
                    rc = int(stripped[len(rc_prefix):])
                    break
                raise RuntimeError(f"Unexpected persistent shell return line: {stripped!r}")

        if preamble:
            logger.debug("Ignoring %d preamble line(s) from persistent SSH shell to %s", len(preamble), self._host)

        stdout = self._decode_b64_text(stdout_b64)
        stderr = self._decode_b64_text(stderr_b64)
        return CommandResult(returncode=rc, stdout=stdout, stderr=stderr)

    @staticmethod
    def _decode_b64_text(payload: str | None) -> str:
        if not payload:
            return ""
        compact = "".join(payload.split())
        padded = compact + ("=" * (-len(compact) % 4))
        try:
            return base64.b64decode(padded.encode("ascii")).decode("utf-8", errors="replace")
        except (binascii.Error, ValueError) as exc:
            raise RuntimeError(f"Persistent SSH shell returned invalid base64 payload: {exc}") from exc

    def _close_persistent_shell_locked(
        self,
        *,
        _budget: _TimeoutBudget | None = None,
    ) -> None:
        proc = self._shell_proc
        reader = self._shell_reader
        if proc is not None and proc.poll() is None:
            logger.info("Terminating persistent SSH shell for %s", self._host)
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except OSError:
                pass
            proc.terminate()
            wait_timeout = 5.0 if _budget is None else min(5.0, _budget.available())
            if wait_timeout > 0.0:
                try:
                    proc.wait(timeout=wait_timeout)
                except subprocess.TimeoutExpired:
                    proc.kill()
            else:
                proc.kill()
        if proc is not None and proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        if reader is not None and reader.is_alive():
            join_timeout = 1.0 if _budget is None else min(1.0, _budget.available())
            if join_timeout > 0.0:
                reader.join(timeout=join_timeout)
        self._shell_proc = None
        self._shell_queue = None
        self._shell_reader = None

    def _common_ssh_options(self, *, control_master: bool = True) -> list[str]:
        """SSH options shared by both ssh and scp commands."""
        opts: list[str] = [
            "-o", "BatchMode=yes",
            "-o", f"ConnectTimeout={self._connect_timeout}",
            # Skip GSSAPI/Kerberos auth.  In many EDA environments the
            # Kerberos KDC is either unreachable from the client or on
            # a separate network; when sshd advertises gssapi-* the
            # client will silently stall 15-30 s waiting for the KDC
            # before falling back to publickey.  That stall looks to
            # the caller exactly like "banner exchange timeout" because
            # ConnectTimeout covers the whole pre-session phase.
            # We never use GSSAPI here — disable it explicitly.
            "-o", "GSSAPIAuthentication=no",
            # Same treatment for hostbased (rarely configured, same
            # risk of a slow reverse-DNS / IdentityFile probe).
            "-o", "HostbasedAuthentication=no",
        ]
        if control_master and self._use_control_master:
            opts += [
                "-o", "ControlMaster=auto",
                "-o", f"ControlPath={self._control_path}",
                "-o", "ControlPersist=3600",
            ]
        if self._ssh_config_path:
            opts += ["-F", str(self._ssh_config_path)]
        if self._ssh_key_path:
            opts += ["-i", str(self._ssh_key_path)]
        if self._jump_host:
            jump_target = (
                f"{self._jump_user}@{self._jump_host}"
                if self._jump_user
                else self._jump_host
            )
            opts += ["-J", jump_target]
        return opts

    def _build_ssh_base(self) -> list[str]:
        cmd: list[str] = [self._ssh_cmd]
        cmd += self._common_ssh_options()
        if self._user:
            cmd += [f"{self._user}@{self._host}"]
        else:
            cmd += [self._host]
        return cmd

    def _remote_scp_target(self, remote_path: str) -> str:
        if any(
            ord(character) < 32 or ord(character) == 127
            for character in remote_path
        ):
            raise ValueError("remote SCP path contains unsupported control characters")
        quoted_path = "".join(
            character
            if character.isalnum() or character in "/._-~"
            else f"\\{character}"
            for character in remote_path
        )
        if self._user:
            return f"{self._user}@{self._host}:{quoted_path}"
        return f"{self._host}:{quoted_path}"

class RemoteTaskResult(NamedTuple):
    """Result of a generic remote task (upload + run + optional cleanup)."""

    success: bool
    returncode: int
    stdout: str
    stderr: str
    remote_dir: str | None
    error: str | None
    timings: dict[str, float]

def run_remote_task(
    runner: SSHRunner,
    *,
    work_dir_base: str,
    run_id: str,
    uploads: list[tuple[Path, str]],
    command: str,
    timeout: int = 600,
) -> RemoteTaskResult:
    """Run a remote task: upload files, execute command."""
    timings: dict[str, float] = {}
    remote_dir = f"{work_dir_base}/{run_id}"

    for local_path, _ in uploads:
        if not local_path.exists():
            return RemoteTaskResult(
                success=False, returncode=-1, stdout="", stderr="",
                remote_dir=remote_dir, error=f"Local file not found for upload: {local_path}",
                timings=timings,
            )

    started = time.perf_counter()
    upload_result = runner.upload_batch(uploads)
    timings["upload_total"] = time.perf_counter() - started
    if upload_result.returncode != 0:
        return RemoteTaskResult(
            success=False, returncode=-1, stdout=upload_result.stdout,
            stderr=upload_result.stderr, remote_dir=remote_dir,
            error=f"Failed to upload files: {upload_result.stderr.strip()}",
            timings=timings,
        )
    try:
        started = time.perf_counter()
        exec_result = runner.run_command(command, timeout=timeout)
        timings["remote_exec"] = time.perf_counter() - started
    except subprocess.TimeoutExpired:
        return RemoteTaskResult(
            success=False, returncode=-1, stdout="", stderr="",
            remote_dir=remote_dir, error=f"Remote command timed out after {timeout} seconds",
            timings=timings,
        )
    except (FileNotFoundError, OSError) as exc:
        return RemoteTaskResult(
            success=False, returncode=-1, stdout="", stderr="",
            remote_dir=remote_dir, error=f"SSH execution error: {exc}",
            timings=timings,
        )
    return RemoteTaskResult(
        success=True, returncode=exec_result.returncode,
        stdout=exec_result.stdout, stderr=exec_result.stderr,
        remote_dir=remote_dir, error=None,
        timings=timings,
    )
