"""CLI entry points for virtuoso-bridge."""

from __future__ import annotations

import argparse
import concurrent.futures
import os
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path

from virtuoso_bridge.env import (
    default_user_env_path,
    is_parent_directory_env,
    load_vb_env,
    mark_env_reported,
    set_runtime_env_file,
)
from virtuoso_bridge.cadence_env import CadenceEnvironment
from virtuoso_bridge.transport.remote_roles import remote_host_roles_from_os
from virtuoso_bridge.transport.ssh import (
    SSHRunner,
    remote_ssh_env_from_os,
    ssh_backend_env_from_os,
    ssh_proxy_url_from_os,
)


def _env_template_path() -> Path:
    return Path(__file__).with_name("resources") / ".env_template"


def _parse_user_host(s: str) -> tuple[str | None, str]:
    """Split ``user@host`` or ``host`` into ``(user, host)``."""
    if "@" in s:
        user, _, host = s.partition("@")
        return (user or None), host
    return None, s


def _generate_env_template(
    remote_user: str | None = None,
    remote_host: str | None = None,
    jump_user: str | None = None,
    jump_host: str | None = None,
) -> str:
    import getpass
    from virtuoso_bridge.virtuoso.basic.bridge import _default_remote_port

    # Keep a deterministic local-forward default, independent of the
    # OS-assigned daemon port. Use the remote user when supplied.
    port_user = remote_user
    if not port_user:
        try:
            port_user = getpass.getuser()
        except Exception:
            port_user = ""
    remote_port = _default_remote_port(port_user)
    local_port = remote_port + 1
    text = _env_template_path().read_text(encoding="utf-8").format(local_port=local_port)

    def _sub_line(pattern: str, replacement: str) -> str:
        return re.sub(
            pattern, lambda _m: replacement, text, count=1, flags=re.MULTILINE
        )

    if remote_host:
        text = _sub_line(r"^VB_REMOTE_HOST=$", f"VB_REMOTE_HOST={remote_host}")
    if remote_user:
        text = _sub_line(r"^VB_REMOTE_USER=$", f"VB_REMOTE_USER={remote_user}")
    if jump_host:
        text = _sub_line(r"^# VB_JUMP_HOST=$", f"VB_JUMP_HOST={jump_host}")
    if jump_user:
        text = _sub_line(r"^# VB_JUMP_USER=$", f"VB_JUMP_USER={jump_user}")
    return text


_PRINTED_ENV_PATH: Path | None = None


def _load_cli_env() -> Path | None:
    global _PRINTED_ENV_PATH
    env_path = load_vb_env(report_parent=False)
    if env_path is not None and env_path != _PRINTED_ENV_PATH:
        suffix = " (from a parent directory; --env FILE pins another)" if is_parent_directory_env(env_path) else ""
        print(f"using .env: {env_path}{suffix}", file=sys.stderr)
        _PRINTED_ENV_PATH = env_path
        mark_env_reported(env_path)
    return env_path


def cli_profile(*, action: str, profile: str | None = None, json_output: bool = False) -> int:
    """Inspect or edit profile bindings."""
    from virtuoso_bridge.profile import (
        bind_venv_profile,
        clear_venv_profile,
        read_venv_profile,
        resolve_profile_info,
    )

    if action == "list":
        import json
        from virtuoso_bridge.profile_inventory import list_profiles

        try:
            rows = list_profiles()
        except (OSError, ValueError) as exc:
            print(json.dumps({"error": str(exc)}) if json_output else f"profile list failed: {exc}")
            return 1
        if json_output:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            for row in rows:
                print(f"{row['profile'] or '(default)'}: {row['host']}:{row['port']} "
                      f"process={row['process']} version={row['process_version']} "
                      f"variant={row['process_variant']} resolved={row['resolved']}")
                for error in row["errors"]:
                    print(f"  {error}")
        return 0 if all(row["resolved"] for row in rows) else 1

    if action == "bind":
        if profile is None:
            print("profile bind requires a profile name")
            return 2
        try:
            path = bind_venv_profile(profile)
        except Exception as exc:
            print(f"profile bind failed: {exc}")
            return 1
        print(f"Bound current virtualenv to profile {profile!r}")
        print(f"  {path}")
        return 0

    if action == "clear":
        try:
            path = clear_venv_profile()
        except Exception as exc:
            print(f"profile clear failed: {exc}")
            return 1
        print("Cleared current virtualenv profile binding")
        print(f"  {path}")
        return 0

    info = resolve_profile_info()
    venv_path, venv_profile = read_venv_profile()
    print(f"resolved profile : {info.profile or '(default)'}")
    print(f"source           : {info.source}")
    if info.path:
        print(f"source path      : {info.path}")
    print(f"venv binding     : {venv_profile or '(none)'}")
    print(f"venv path        : {venv_path or '(no active virtualenv)'}")
    return 0


def _fmt(seconds: float) -> str:
    return f"{seconds:.3f}s"


# -- init -------------------------------------------------------------------

def cli_init(
    remote: str | None = None,
    jump: str | None = None,
    force: bool = False,
) -> int:
    remote_user = remote_host = None
    if remote:
        remote_user, remote_host = _parse_user_host(remote)
    jump_user = jump_host = None
    if jump:
        jump_user, jump_host = _parse_user_host(jump)

    env_path = default_user_env_path()
    env_path.parent.mkdir(parents=True, exist_ok=True)
    existed = env_path.exists()
    if existed and not force:
        print(f".env already exists at {env_path}")
        if remote or jump:
            print("  (arguments ignored; pass --force to overwrite)")
    else:
        content = _generate_env_template(
            remote_user=remote_user,
            remote_host=remote_host,
            jump_user=jump_user,
            jump_host=jump_host,
        )
        env_path.write_text(content, encoding="utf-8")
        print(f".env {'overwritten' if existed else 'created'} at {env_path}")

    if remote_host and not (existed and not force):
        print("\nNext: run `virtuoso-bridge start`")
    else:
        print("\nNext: edit .env, set VB_REMOTE_HOST, then run: virtuoso-bridge start")
    return 0


# -- start ------------------------------------------------------------------

def _format_ssh_failure(ssh_env) -> None:
    """Print a user-friendly hint after ``warm`` fails for SSH-shaped reasons."""
    print(f"SSH to {ssh_env.remote_host} failed.")
    print("  Check VB_DAEMON_HOST (or legacy VB_REMOTE_HOST) and VB_REMOTE_USER in your .env file.")
    if ssh_env.jump_host:
        jump_user = ssh_env.jump_user or ssh_env.remote_user
        print(
            f"  Verify: ssh -J {jump_user}@{ssh_env.jump_host} "
            f"{ssh_env.remote_user}@{ssh_env.remote_host}"
        )
    else:
        print(f"  Verify: ssh {ssh_env.remote_user}@{ssh_env.remote_host}")
    print("  For a local VM, use the VM's IP (run `ip addr` inside the VM).")


def _print_start_load_line(state: dict | None) -> None:
    """Print the CIW command that loads the deployed bridge setup."""
    setup_path = (state or {}).get("setup_path")
    if setup_path:
        print(f"  Load in Virtuoso CIW: load(\"{setup_path}\")")


def _print_replaced_setup_warning(ssh) -> None:
    """Warn when start rewrote a setup file that another port was using."""
    old_port = getattr(ssh, "replaced_setup_port", None)
    if old_port is None:
        return
    if getattr(ssh, "_discover_instances", False):
        print(f"  [warning] Replaced a setup for port {old_port}; {ssh.setup_path} now uses "
              "an OS-assigned port. The generated bootstrap is shared by this account.")
        return
    print(
        f"  [warning] This replaced {ssh.setup_path}, which started the daemon on port "
        f"{old_port}; anything that loads it, such as .cdsinit, now uses port {ssh.remote_port}. "
        "Give each configuration its own profile (-p) or VB_CLIENT_ID to keep both."
    )


def _start_one_profile(profile: str | None, selected_port: int | None = None, *, replace_setup: bool = False) -> int:
    """Start tunnel for a single profile (thread-safe, uses explicit profile)."""
    suffix = f"_{profile}" if profile else ""
    roles = remote_host_roles_from_os(profile, load=False)
    remote_host = roles.daemon_host or ""
    if not remote_host:
        print(
            f"No daemon host is set (VB_DAEMON_HOST{suffix} or VB_REMOTE_HOST{suffix}). "
            "Use --env FILE, create ./.env, or run `virtuoso-bridge init` to create ~/.virtuoso-bridge/.env."
        )
        return 1

    from virtuoso_bridge.transport.tunnel import SSHClient, _is_localhost

    is_local = _is_localhost(remote_host)

    label = f" [{profile}]" if profile else ""
    if is_local:
        print(f"Setting up local bridge{label}...")
    else:
        print(f"Starting tunnel{label}...")
    ssh = SSHClient.from_env(keep_remote_files=True, profile=profile, selected_port=selected_port)
    if replace_setup:
        ssh.allow_setup_replacement()
    try:
        started = time.monotonic()
        try:
            # No separate SSH precheck — ``warm()`` already performs the
            # real handshake we need.  Probing first doubled the handshake
            # count and, on jump-host setups where cold banner exchange
            # easily exceeds 5 s, made the precheck false-negative while
            # the actual tunnel would have succeeded.
            ssh.warm()
        except Exception as exc:
            from virtuoso_bridge.instance_discovery import InstanceConnectionError, InstanceSelectionError
            from virtuoso_bridge.transport.tunnel import RetainedTunnelStateError, UnsafeStateDirectoryError
            if isinstance(exc, (InstanceSelectionError, InstanceConnectionError, UnsafeStateDirectoryError)):
                print(str(exc))
                return 1
            if isinstance(exc, RetainedTunnelStateError):
                # A local state file, not SSH: say so instead of blaming the host.
                print(str(exc))
                print("  Inspect it with `virtuoso-bridge status --inspect-state`"
                      f"{' -p ' + profile if profile else ''}; a profile (-p NAME) keeps separate state.")
                return 1
            if not is_local:
                _format_ssh_failure(remote_ssh_env_from_os(profile))
                msg = str(exc).strip()
                if msg:
                    print(f"  Details: {msg.splitlines()[0]}")
            else:
                print(f"Local bridge setup failed: {exc}")
            return 1
        elapsed = time.monotonic() - started
        print(f"tunnel.warm = {_fmt(elapsed)}")
        if getattr(ssh, "daemon_compatibility", None):
            print(ssh.daemon_compatibility)
        record = getattr(ssh, "instance_record", None)
        if isinstance(record, dict):
            print("Connected to Virtuoso: port={port} pid={pid} working_dir={work_dir!r}".format(**record))
        if not is_local and elapsed >= 10:
            print(
                "  [hint] Slow setup includes deployment as well as SSH. If plain SSH "
                "also stalls before authentication, ask the server administrator to check "
                "reverse DNS, /etc/hosts and sshd UseDNS (common on local VM networks)."
            )

        if is_local:
            _print_start_load_line(SSHClient.read_state(profile))
            _print_replaced_setup_warning(ssh)
            return 0

        if not _wait_for_tunnel_running(profile):
            print("[warning] Tunnel process exited shortly after start.")
            print("For foreground SSH diagnosis (stop it before retrying `start`):")
            ssh_env = remote_ssh_env_from_os(profile)
            local_port = ssh.port
            remote_port = ssh.remote_port
            manual_cmd = (
                "ssh -o BatchMode=yes -o ExitOnForwardFailure=yes -N "
                f"-L {local_port}:127.0.0.1:{remote_port}"
            )
            if ssh_env.jump_host:
                jump = f"{ssh_env.jump_user or ssh_env.remote_user}@{ssh_env.jump_host}" if (ssh_env.jump_user or ssh_env.remote_user) else ssh_env.jump_host
                manual_cmd += f" -J {jump}"
            target = f"{ssh_env.remote_user}@{ssh_env.remote_host}" if ssh_env.remote_user else ssh_env.remote_host
            manual_cmd += f" {target}"
            print(f"  {manual_cmd}")
            return 1

        _print_start_load_line(SSHClient.read_state(profile))
        _print_replaced_setup_warning(ssh)
        return 0
    finally:
        ssh.close()


def _wait_for_tunnel_running(profile: str | None, timeout: float = 5.0) -> bool:
    """Allow a freshly detached SSH listener time to become observable."""
    from virtuoso_bridge.transport.tunnel import SSHClient

    deadline = time.monotonic() + max(timeout, 0.0)
    while True:
        if SSHClient.is_running(profile):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.25)


def cli_start(selected_port: int | None = None, *, replace_setup: bool = False) -> int:
    _load_cli_env()
    profile = _get_cli_profile()
    if profile is None:
        profiles = _discover_profiles()
        if len(profiles) > 1:
            if selected_port is not None:
                print("Select a profile with -p when using --port with multiple profiles.")
                return 1
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(profiles)) as ex:
                results = list(ex.map(lambda p: _start_one_profile(p, replace_setup=replace_setup), profiles))
            if any(results):
                return 1
            return cli_status()
    return _start_one_profile(profile, selected_port, replace_setup=replace_setup)


# -- stop -------------------------------------------------------------------

def _stop_one() -> int:
    """Stop tunnel for the current profile."""
    profile = _get_cli_profile()
    from virtuoso_bridge.transport.tunnel import SSHClient

    label = f" [{profile}]" if profile else ""
    if not SSHClient.is_running(profile):
        retained = SSHClient.inspect_states(profile)
        errors = [item for item in retained if item.get("error")]
        if errors:
            print("Cannot establish tunnel state; inspect these retained files:")
            for item in errors:
                print(f"  {item['path']!r}: {item['error']}")
            print("Use status --inspect-state and the connection guide's legacy tunnel recovery procedure.")
            return 1
        targets = SSHClient.running_targets()
        if targets:
            print("No managed tunnel matches this selection. Other tunnels are retained:")
            for other_profile, target in targets:
                print(f"  profile={other_profile!r} target={target!r}")
            print("Use the original --env/profile with stop --port PORT to target a retained tunnel.")
            return 1
        print(f"No tunnel running{label}.")
        return 0

    ssh = SSHClient.from_env(keep_remote_files=True, profile=profile)
    try:
        ssh.stop()
        print(f"Tunnel stopped{label}.")
        return 0
    finally:
        ssh.close()


def cli_stop(selected_port: int | None = None) -> int:
    _load_cli_env()
    if selected_port is not None:
        from virtuoso_bridge.transport.tunnel import SSHClient
        profile = _get_cli_profile()
        if profile is None and len(_discover_profiles()) > 1:
            print("Select a profile with -p when using --port with multiple profiles.")
            return 1
        ssh = SSHClient.from_env(keep_remote_files=True, profile=profile,
                                 selected_port=selected_port, read_selection=False)
        try:
            state = SSHClient.read_state(profile, target=ssh.target)
            if not SSHClient._state_is_live(state):
                print(f"No live managed tunnel for exact target {ssh.target!r}.")
                print("Use status --inspect-state with the original --env/profile to inspect retained or unsafe legacy files.")
                return 1
            ssh.stop()  # exact saved endpoint, no discovery or SKILL
            print(f"Tunnel stopped for {ssh.target!r}.")
            return 0
        finally:
            ssh.close()
    return _for_each_profile(_stop_one)


# -- restart ----------------------------------------------------------------

def _restart_daemon_one(profile: str | None) -> bool:
    """Restart the saved authenticated CIW, then verify its replacement child."""
    from virtuoso_bridge.transport.tunnel import SSHClient
    label = f" [{profile}]" if profile else ""
    print(f"Restarting daemon{label}...")
    ssh = SSHClient.from_env(keep_remote_files=True, profile=profile)
    try:
        ssh.restart_instance()
        print(f"Daemon restarted{label}; replacement instance authenticated at port {ssh.remote_port}.")
        print("Restart did not deploy files or reload the setup. It reused the current loader, settings "
              "and worker path; the new worker reads files at that path. To apply a prepared setup, "
              "use the explicit stop/wait/load sequence in the connection guide's Status and restart section.")
        return True
    except Exception as exc:
        print(f"[restart] {exc}")
        return False
    finally:
        ssh.close()


def _restart_one() -> int:
    """Keep the saved CIW selection throughout the complete restart."""
    return 0 if _restart_daemon_one(_get_cli_profile()) else 1


def cli_restart() -> int:
    _load_cli_env()
    return _for_each_profile(_restart_one)


# -- status -----------------------------------------------------------------

def _close_quietly(resource: object) -> None:
    """Close a client, tunnel, or SSH runner if it exposes ``close()``."""
    close = getattr(resource, "close", None)
    if callable(close):
        close()


def _describe_lane(caps: dict | None) -> str:
    """The daemon's IPC lane state from its handshake, unless it is idle."""
    lane = (caps or {}).get("lane")
    if not isinstance(lane, dict) or lane.get("state") in (None, "idle"):
        return ""
    text = str(lane.get("state"))
    since_ms, now_ms = lane.get("since_ms"), (caps or {}).get("server_time_ms")
    if isinstance(since_ms, int) and isinstance(now_ms, int) and now_ms >= since_ms:
        text += f" for {(now_ms - since_ms) // 1000} s"
    if lane.get("detail"):
        text += f" ({lane['detail']})"
    return text


def _print_load_hint(setup_path: str) -> None:
    """Print CIW load command and .cdsinit auto-load suggestion."""
    print("\n  Load in Virtuoso CIW:")
    print(f"    load(\"{setup_path}\")")
    if setup_path.startswith("/tmp/"):
        print("\n  If CIW reports `load: can't access file`, its /tmp is isolated from SSH.")
        print("  Set VB_REMOTE_SCRATCH_ROOT to a shared home/scratch directory, prepare the setup, "
              "then stop/wait/load it explicitly in the intended idle CIW.")
    print("\n  To auto-load on every Virtuoso startup, add to your .cdsinit:")
    print(f"    load(\"{setup_path}\")")


def _print_stale_daemon_hint() -> None:
    """Print recovery guidance for a CIW daemon left from another setup."""
    print("\n  If CIW says \"already running\", load() did not replace the existing daemon.")
    print("  To switch profile/port, run in CIW:")
    print("    RBStop()")
    print("    load(\".../virtuoso_setup.il\")")
    print("  If that does not clear it, use RBStopAll() before loading again.")


def _print_status(selected_port: int | None = None) -> int:
    """Discover first; probe only a saved connection to the same live instance."""
    import time

    from virtuoso_bridge import __version__
    from virtuoso_bridge.instance_discovery import INSTANCE_COLUMNS, format_instances
    from virtuoso_bridge.transport.tunnel import SSHClient
    from virtuoso_bridge.virtuoso.basic.bridge import VirtuosoClient

    _load_cli_env()
    profile = _get_cli_profile()
    label = f" [{profile}]" if profile else ""
    print(f"  Virtuoso Bridge v{__version__}{label}")
    ssh = None
    state = None
    try:
        ssh = SSHClient.from_env(keep_remote_files=True, profile=profile, selected_port=selected_port)
        state = SSHClient.read_state(profile)
        print(f"  daemon host : {ssh.daemon_host!r}; user: {ssh.remote_user!r}")
        print(f"  deploy      : {ssh.deploy_host!r}; GUI: {ssh.gui_host!r}; Spectre: {ssh.spectre_host!r}")
        print(f"  SSH backend : {ssh.ssh_backend}; jump host: {ssh.jump_host!r}")
        targets = SSHClient.running_targets()
        if targets:
            print("  managed tunnels: " + ", ".join(repr(target) for _, target in targets))
        rows = ssh.list_instances() if ssh._discover_instances else []
        saved = ssh.instance_record
        # A saved choice is valid only while its complete identity is still live
        # and still satisfies the configured directory and port selectors.
        record = ssh.select_record(rows)
        if record is None:
            if not ssh._discover_instances or ssh.use_legacy_endpoint(rows):
                state = SSHClient.read_state(profile, target=ssh.target)
                if not SSHClient._state_is_live(state):
                    print("[daemon] No saved connection to the configured legacy endpoint. Run virtuoso-bridge start.")
                    if (state or {}).get("setup_path"):
                        _print_load_hint(state["setup_path"])
                    return 1
                token = ssh.read_daemon_token()
                client = VirtuosoClient(host="127.0.0.1", port=state["port"], timeout=5,
                                        tunnel=ssh, daemon_token=token)
                client.use_current_selection()
                caps = client._ensure_daemon_capabilities(time.monotonic() + 5)
                print(f"[daemon] OK - configured legacy endpoint {ssh.daemon_host}:{ssh.remote_port}")
                print(f"  authentication: {caps.get('auth')}; Virtuoso PID: {caps.get('virtuoso_pid')}")
                identity = ssh.read_daemon_identity()
                if identity:
                    print(f"  banner host: {identity.get('host')!r}; bind: {identity.get('bind')!r}")
                _print_start_load_line(state)
                return 0
            print("\n[daemon] No matching live instance. Run virtuoso-bridge start for the load instruction.")
            if (state or {}).get("setup_path"):
                _print_load_hint(state["setup_path"])
            return 1

        print("\n[instance] " + INSTANCE_COLUMNS)
        print(format_instances([record]))
        state = SSHClient.read_state(profile)
        if (saved != record or not state or state.get("remote_port") != record["port"]
                or not SSHClient.is_running(profile)):
            print("[daemon] AVAILABLE; no current connection to this instance.")
            print(f"  Run virtuoso-bridge start --port {record['port']}")
            return 1

        ssh.instance_record = record
        print(f"  endpoint    : localhost:{state['port']} -> {ssh.daemon_host}:{record['port']}")
        token = ssh.read_daemon_token()
        if not token:
            raise RuntimeError("No readable private daemon credential; status did not provision one")
        client = VirtuosoClient(host="127.0.0.1", port=state["port"], timeout=5,
                                tunnel=ssh, daemon_token=token)
        client.use_current_selection()
        caps = client._ensure_daemon_capabilities(time.monotonic() + 5)
        print("[daemon] OK - authenticated connection")
        from virtuoso_bridge.instance_discovery import compatibility_message
        print("  " + compatibility_message(caps))
        lane = _describe_lane(caps)
        if lane:
            print(f"  lane: {lane}")
        return 0
    except Exception as exc:
        print(f"\n[status] {exc}")
        from virtuoso_bridge.instance_discovery import InstanceSelectionError
        if not isinstance(exc, InstanceSelectionError) and (state or {}).get("setup_path"):
            _print_load_hint(state["setup_path"])
            _print_stale_daemon_hint()
        return 1
    finally:
        if ssh is not None:
            ssh.close()
        try:
            _print_spectre_status(profile, f"_{profile}" if profile else "")
        except Exception as exc:
            print(f"[spectre] Cannot inspect environment: {exc}")


def cli_sessions(json_output: bool = False) -> int:
    """List sessions without selecting, provisioning or deploying."""
    import json
    from virtuoso_bridge.instance_discovery import INSTANCE_COLUMNS, format_instances
    from virtuoso_bridge.transport.tunnel import SSHClient
    _load_cli_env()
    ssh = SSHClient.from_env(keep_remote_files=True, profile=_get_cli_profile(), read_selection=False)
    try:
        rows = ssh.list_instances()
        print(json.dumps(rows) if json_output else INSTANCE_COLUMNS + "\n" + format_instances(rows))
        return 0
    finally:
        ssh.close()


def _print_spectre_status(profile: str | None, suffix: str) -> None:
    """Check and print Spectre availability.

    Probes exactly what a simulation runs: VB_SPECTRE_BIN (which may be a
    site wrapper with arguments) or spectre on PATH, inside the configured
    environment selector when there is one. Locally without a selector the
    probe runs without a shell; otherwise over SSH.
    """
    import subprocess

    from virtuoso_bridge.spectre.runner import (
        parse_spectre_probe,
        probe_spectre_locally,
        spectre_probe_script,
    )
    from virtuoso_bridge.transport.tunnel import SSHClient, _is_localhost

    configured_host = remote_host_roles_from_os(profile, load=False).spectre_host or ""
    is_local = _is_localhost(configured_host) if configured_host else False
    try:
        environment = CadenceEnvironment.from_env(profile)
    except ValueError as exc:
        print(f"\n[spectre] configuration error: {exc}")
        return
    spectre_bin = (
        os.getenv(f"VB_SPECTRE_BIN{suffix}", "").strip()
        or os.getenv("VB_SPECTRE_BIN", "").strip()
    )
    probe = spectre_probe_script(spectre_bin)

    def report(spectre_path: str | None, version: str | None) -> None:
        if spectre_path:
            print("[spectre] OK")
            print(f"  path    : {spectre_path}")
            if version:
                print(f"  version : {version}")
            else:
                print("  version : not reported by -V")
        elif spectre_bin:
            print(f"[spectre] NOT FOUND: VB_SPECTRE_BIN={spectre_bin} does not name an executable")
        else:
            print("[spectre] NOT FOUND")
            print("  Set VB_SPECTRE_BIN to the spectre command (a site wrapper with arguments")
            print("  works), or VB_CADENCE_CSHRC to a script that sets up the Cadence environment.")

    print("\n[spectre] probing...", flush=True)
    if is_local:
        try:
            if environment.script:
                result = subprocess.run(
                    ["sh", "-c", environment.wrap(probe)],
                    capture_output=True, text=True, timeout=30,
                )
                if result.returncode != 0 and result.stderr.strip():
                    print(f"[spectre] environment/probe error: {result.stderr.strip()}")
                    return
                report(*parse_spectre_probe(result.stdout))
            else:
                report(*probe_spectre_locally(spectre_bin))
        except Exception as e:
            print(f"[spectre] error: {e}")
        return

    # Remote mode — one SSH command; the selector is sourced before the probe.
    ssh = None
    try:
        ssh = SSHClient.from_env(keep_remote_files=True, profile=profile)
        runner = ssh.spectre_runner
        if runner is None:
            print("[spectre] local mode (no SSH runner)")
            return
        runner._verbose = False
        result = runner.run_command(environment.wrap(probe), timeout=60)
        if result.returncode != 0 and result.stderr.strip():
            print(f"[spectre] environment/probe error: {result.stderr.strip()}")
            return
        report(*parse_spectre_probe(result.stdout))
    except Exception as e:
        print(f"[spectre] error: {e}")
    finally:
        if ssh is not None:
            ssh.close()


def _discover_profiles() -> list[str | None]:
    """Scan environment for configured legacy, role-specific, or Relay hosts.

    Returns a list where None represents the default (unsuffixed) profile
    and strings represent named profiles.
    """
    profiles: list[str | None] = []
    seen: set[str | None] = set()
    pattern = re.compile(
        r"^VB_(?:(?:REMOTE|GUI|DEPLOY|DAEMON|SPECTRE)_HOST|RELAY_(?:URL|DEVICE))(?:_(.+))?$"
    )
    for key in sorted(os.environ):
        m = pattern.match(key)
        if m and os.environ[key].strip():
            value = m.group(1)  # None for default, name for suffixed
            if value not in seen:
                seen.add(value)
                profiles.append(value)
    if (
        os.environ.get("VB_SSH_BACKEND", "").strip().lower() == "relay"
        and None not in seen
    ):
        seen.add(None)
        profiles.insert(0, None)
    return profiles


def _for_each_profile(fn: Callable[[], int]) -> int:
    """Run *fn* for each profile. If -p was given, run only that one.

    Returns 0 if any profile succeeded (returned 0), 1 otherwise.
    """
    profile = _get_cli_profile()
    if profile is not None:
        return fn()
    profiles = _discover_profiles()
    if not profiles:
        print("No profiles found. Set VB_REMOTE_HOST or explicit VB_*_HOST roles in .env first.")
        return 1
    any_ok = False
    for i, p in enumerate(profiles):
        _CLI_PROFILE[0] = p
        ret = fn()
        if ret == 0:
            any_ok = True
        if i < len(profiles) - 1:
            print()
    return 0 if any_ok else 1


def cli_status(selected_port: int | None = None, *, inspect_state: bool = False) -> int:
    _load_cli_env()
    if inspect_state:
        import json
        from virtuoso_bridge.transport.tunnel import SSHClient
        print(json.dumps(SSHClient.inspect_states(_get_cli_profile()), indent=2))
        return 0
    return _for_each_profile(lambda: _print_status(selected_port))


# -- doctor -----------------------------------------------------------------

def cli_doctor(*, json_output: bool = False) -> int:
    """Run the read-only setup checks; exit 1 when any check FAILs."""
    import json

    from virtuoso_bridge import doctor

    env_path, env_error = None, ""
    try:
        env_path = load_vb_env()
    except FileNotFoundError as exc:
        env_error = str(exc)
    profile = _get_cli_profile()
    ctx = doctor.DoctorContext(profile, env_path=env_path, env_error=env_error)
    if not json_output:
        label = f" [{profile}]" if profile else ""
        print(f"virtuoso-bridge doctor{label}: read-only, changes nothing", flush=True)
    try:
        results = doctor.run_checks(
            ctx,
            on_result=None if json_output else (
                lambda result: print(doctor.format_result(result), flush=True)),
        )
    finally:
        ctx.close()
    if json_output:
        print(json.dumps([result.to_dict() for result in results], indent=2, ensure_ascii=False))
    else:
        print(doctor.format_summary(results))
    return doctor.exit_code(results)


# -- license ----------------------------------------------------------------

def cli_license() -> int:
    _load_cli_env()
    profile = _get_cli_profile()
    from virtuoso_bridge.transport.tunnel import SSHClient
    if not SSHClient.is_running(profile):
        hint = f"Run `virtuoso-bridge start -p {profile}` first." if profile else "Run `virtuoso-bridge start` first."
        print(f"No tunnel running. {hint}")
        return 1

    from virtuoso_bridge.transport.tunnel import _is_localhost
    from virtuoso_bridge.spectre.runner import SpectreSimulator

    configured_host = remote_host_roles_from_os(profile, load=False).spectre_host or ""

    ssh = None
    try:
        if _is_localhost(configured_host):
            sim = SpectreSimulator.from_env(profile=profile)
        else:
            # Create SSHRunner with verbose=False to suppress [cmd] output
            ssh = SSHClient.from_env(keep_remote_files=True, profile=profile)
            runner = ssh.spectre_runner
            if runner is None:
                print("No SSH runner available for remote license check.")
                return 1
            runner._verbose = False
            sim = SpectreSimulator.from_env(profile=profile, ssh_runner=runner)

        info = sim.check_license()

        print(f"[spectre] {info.get('spectre_path') or 'NOT FOUND'}")
        if info.get("version"):
            print(f"  version: {info['version']}")
        licenses = info.get("licenses", [])
        if licenses:
            print(f"\n[licenses in use] ({len(licenses)} features)")
            for line in licenses:
                print(f"  {line}")

        return 0 if info.get("ok") else 1
    finally:
        if ssh is not None:
            ssh.close()


# -- main -------------------------------------------------------------------

def _make_ssh_runner() -> tuple["SSHRunner | None", str]:
    """Create an SSHRunner from .env config (for X11 commands).

    In local mode (the resolved GUI host is this machine) return ``(None, user)`` so
    the X11 helper runs locally via subprocess instead of trying to SSH to
    localhost (which fails without passwordless key auth). Mirrors the local
    detection used by the daemon/tunnel path.
    """
    from virtuoso_bridge.transport.ssh import SSHRunner
    from virtuoso_bridge.transport.tunnel import _is_localhost

    profile = _get_cli_profile()
    roles = remote_host_roles_from_os(profile, load=False)
    remote_host = roles.gui_host or ""
    remote_user = roles.remote_user or ""
    jump_host = roles.jump_for(remote_host)
    jump_user = roles.jump_user or remote_user or None
    if not remote_host:
        raise SystemExit("Error: VB_GUI_HOST or VB_REMOTE_HOST not set")
    if _is_localhost(remote_host):
        return None, remote_user
    backend_env = ssh_backend_env_from_os(profile)
    proxy_url = ssh_proxy_url_from_os(profile)
    return SSHRunner(
        host=remote_host,
        user=remote_user,
        jump_host=jump_host,
        jump_user=jump_user,
        backend=backend_env.backend,
        max_sessions=backend_env.max_sessions,
        proxy_url=proxy_url,
    ), remote_user


def cli_load(*, file: str, timeout: int = 60, quiet: bool = False) -> int:
    """Execute a SKILL .il file in the running Virtuoso session.

    Equivalent to ``load("<file>")`` typed in the CIW: SKILL reads the
    original file directly, so error messages keep the **original file
    path + line numbers** (no temp-wrapper pollution).  In SSH mode
    the file is uploaded first; in local mode the path is forwarded
    as-is.  Both paths land in :meth:`VirtuosoClient.load_il`.

    Output: the full ``VirtuosoResult`` serialised as JSON on stdout
    (status, output, errors, warnings, execution_time, metadata).
    Designed for VS Code tasks / code-runner / wrapper scripts to
    consume without re-parsing terminal text.  ``--quiet`` suppresses
    the JSON; only the exit code remains.

    Returns: 0 on SUCCESS, 1 on SKILL-side error, 2 on missing local
    file.
    """
    import json
    import sys
    from pathlib import Path

    import virtuoso_bridge as _vb_pkg
    from virtuoso_bridge.models import ExecutionStatus

    # Missing file is a common user typo (often from VS Code tasks
    # passing an unsaved/renamed buffer).  Fail fast before loading env
    # so the error message isn't preceded by a "using .env: ..." line.
    p = Path(file)
    if not p.is_file():
        print(f"ERROR: file not found: {p}", file=sys.stderr)
        return 2

    _load_cli_env()
    client = _vb_pkg.VirtuosoClient.from_env(profile=_get_cli_profile(), timeout=timeout)
    try:
        result = client.load_il(p, timeout=timeout)
    finally:
        _close_quietly(client)

    if not quiet:
        # Stable contract: dump the VirtuosoResult exactly as the model
        # defines it.  Consumers (VS Code task output, scripts) should
        # rely on these field names rather than scraping prose.
        print(json.dumps(
            result.model_dump(mode="json"),
            indent=2, ensure_ascii=False, default=str,
        ))

    return 0 if result.status == ExecutionStatus.SUCCESS else 1


def cli_eval(*, skill: str | None, stdin: bool, timeout: int = 60,
             quiet: bool = False) -> int:
    """Execute a SKILL expression in the running Virtuoso session.

    Companion to :func:`cli_load` for one-liners and round-trip checks
    where wrapping the snippet in a temp ``.il`` file would be friction.
    Source the SKILL from argv (``virtuoso-bridge eval 'getCurrentTime()'``)
    or from stdin (``echo 'expr' | virtuoso-bridge eval --stdin``); the
    latter sidesteps shell-quoting pain for snippets full of ``"``,
    parens, and quoted symbols.

    Output: same JSON shape as :func:`cli_load` so consumers don't need
    to branch on which command produced the result.

    Returns: 0 on SUCCESS, 1 on SKILL-side error, 2 on input misuse
    (no SKILL provided, or both argv and ``--stdin`` given).
    """
    import json
    import sys

    import virtuoso_bridge as _vb_pkg
    from virtuoso_bridge.models import ExecutionStatus

    if stdin and skill is not None:
        print("ERROR: pass SKILL via argv OR --stdin, not both",
              file=sys.stderr)
        return 2
    if stdin:
        skill = sys.stdin.read()
    if skill is None or not skill.strip():
        print("ERROR: empty SKILL expression", file=sys.stderr)
        return 2

    # Wrap in progn(...) on its own lines so that:
    #   * multi-statement inputs (`printf(...) "ret"`) work without the
    #     user adding progn themselves, also against daemons started by
    #     older releases, whose single-line path takes only one form;
    #   * trailing `; comment` doesn't swallow the closing paren --
    #     the wrapping newline before `)` terminates the line comment;
    #   * embedded newlines (heredoc / multi-line input) flow through
    #     unchanged.
    # The newlines also force the daemon onto its multi-line code path
    # (temp-file + load), which handles `progn` reliably.
    wrapped = f"progn(\n{skill}\n)"

    _load_cli_env()
    client = _vb_pkg.VirtuosoClient.from_env(profile=_get_cli_profile(), timeout=timeout)
    try:
        result = client.execute_skill(wrapped, timeout=timeout)
    finally:
        _close_quietly(client)

    if not quiet:
        print(json.dumps(
            result.model_dump(mode="json"),
            indent=2, ensure_ascii=False, default=str,
        ))

    return 0 if result.status == ExecutionStatus.SUCCESS else 1


def cli_dismiss_dialog(*, legacy_bulk: bool = False) -> int:
    """Find and dismiss blocking Virtuoso GUI dialogs via X11."""
    if not legacy_bulk:
        print("Bulk dismissal is disabled. Use inspect-dialogs --pid PID, then an explicitly authorized dismiss-window action. --legacy-bulk enables unsafe legacy behavior.")
        return 1
    _load_cli_env()
    from virtuoso_bridge.virtuoso import x11
    runner, user = _make_ssh_runner()
    try:
        dialogs = x11.dismiss_dialogs(runner, user, profile=_get_cli_profile(), allow_legacy_bulk=True)
    finally:
        _close_quietly(runner)
    if not dialogs:
        print("No dialog windows found.")
        return 0

    for d in dialogs:
        if "error" in d:
            print(f"  Error: {d['error']}")
        elif "dismissed" in d:
            print(f"  Dismissed: {d['dismissed']}")
        elif "title" in d:
            print(f'  Found: "{d["title"]}" at ({d.get("x",0)},{d.get("y",0)})')
    return 1 if any("error" in d or d.get("still_mapped") for d in dialogs) else 0


def _connected_virtuoso_pid(timeout: float) -> int:
    """PID of the CIW behind the running tunnel, from its signed handshake.

    Sends no SKILL, provisions no daemon tokens, and starts nothing: without
    a running tunnel it refuses.
    """
    import virtuoso_bridge as _vb_pkg
    from virtuoso_bridge import daemon_auth
    from virtuoso_bridge.transport.tunnel import SSHClient

    profile = _get_cli_profile()
    if not SSHClient.is_running(profile):
        raise RuntimeError("no running bridge tunnel identifies the CIW; pass --pid PID")
    state = SSHClient.read_state(profile)
    if not state or "port" not in state:
        raise RuntimeError("Tunnel state file is missing or invalid.")
    port = int(state["port"])
    deadline = time.monotonic() + timeout
    ssh = SSHClient.from_env(keep_remote_files=True, profile=profile)
    client = None
    try:
        token: str | None = None
        from_cache = False
        if not getattr(ssh, "_discover_instances", False) and getattr(ssh, "ssh_runner", None) is not None:
            cache = ssh.remote_cache_path()
            cached = daemon_auth.read_remote_cache(cache).get("token") if cache else None
            if isinstance(cached, str) and daemon_auth.is_valid_token(cached):
                token = cached.lower()
                from_cache = True
        if token is None:
            token = ssh.read_daemon_token()
        if not token:
            raise RuntimeError("no readable bridge daemon token; pass --pid PID or run start")
        client = _vb_pkg.VirtuosoClient(
            host="127.0.0.1",
            port=port,
            timeout=max(1, int(timeout)),
            tunnel=ssh,
            log_to_ciw=False,
            daemon_token=token,
        )
        use_current = getattr(client, "use_current_selection", None)
        if callable(use_current):
            use_current()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("bridge handshake timed out")
        try:
            return client.dialogs.connected_pid(timeout=remaining)
        except daemon_auth.DaemonAuthError:
            if not from_cache:
                raise
            fresh = ssh.read_daemon_token()
            if not fresh or fresh == token:
                raise
            client.daemon_token = fresh
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("bridge handshake timed out")
            return client.dialogs.connected_pid(timeout=remaining)
    finally:
        if client is not None and callable(getattr(client, "close", None)):
            client.close()
        else:
            _close_quietly(ssh)


def cli_inspect_dialogs(
    *, pid: int | None = None, display: str | None = None, ciw_window: str | None = None,
    timeout: float = 15, json_output: bool = False,
) -> int:
    """Read one GUI process; never send SKILL.

    Without *pid*, the CIW is the one the running tunnel's daemon proves in
    its authenticated handshake (still no SKILL).
    """
    import json
    from virtuoso_bridge.virtuoso import x11
    from virtuoso_bridge.virtuoso.dialogs import DialogInspection, DialogTarget, parse_inspection

    if pid is None:
        started = time.monotonic()
        try:
            load_vb_env()
            pid = _connected_virtuoso_pid(timeout)
        except (Exception, SystemExit) as exc:
            message = f"Cannot identify the CIW from the bridge handshake: {exc}"
            if json_output:
                print(json.dumps({"status": "indeterminate", "target": None, "dialogs": [],
                                  "diagnostics": [message]}, indent=2, ensure_ascii=False))
            else:
                print(message, file=sys.stderr)
            return 1
        timeout = max(1.0, timeout - (time.monotonic() - started))
    try:
        target = DialogTarget(pid=pid, display=display, ciw_window=ciw_window)
    except ValueError as exc:
        print(f"Invalid inspection target: {exc}", file=sys.stderr)
        return 1
    runner = None
    try:
        load_vb_env()
        runner, user = _make_ssh_runner()
        payload = x11.inspect_dialogs(
            runner, user, pid=pid, display=display, ciw_window=ciw_window,
            profile=_get_cli_profile(), timeout=timeout,
        )
        report = parse_inspection(payload, target)
    except (Exception, SystemExit) as exc:
        report = DialogInspection(status="indeterminate", target=target, diagnostics=[str(exc)])
    finally:
        _close_quietly(runner)
    if json_output:
        print(json.dumps(report.model_dump(), indent=2, ensure_ascii=False))
    else:
        print(f"CIW {report.target.pid}: {report.status}")
        for item in report.dialogs:
            print(f"  {item.get('window_id', '?')}: {item.get('title') or '(untitled)'}")
        for message in report.diagnostics:
            print(f"  {message}")
    return {"clear": 0, "blocked": 2, "indeterminate": 1}[report.status]


def cli_list_windows(*, json_output: bool = False, top_level: bool = False) -> int:
    """List Virtuoso-related X11 windows without dismissing anything."""
    import json

    if json_output:
        load_vb_env()
    else:
        _load_cli_env()
    from virtuoso_bridge.virtuoso import x11
    runner, user = _make_ssh_runner()
    try:
        windows = x11.list_windows(
            runner,
            user,
            profile=_get_cli_profile(),
            top_level=top_level,
        )
    finally:
        _close_quietly(runner)
    if json_output:
        print(json.dumps(windows, indent=2, ensure_ascii=False, default=str))
        return 0
    if not windows:
        print("No Virtuoso X11 windows found.")
        return 0
    for w in windows:
        geo = w.get("geometry") or {}
        title = w.get("title") or "(untitled)"
        print(
            f"{w.get('dismiss_id') or w.get('window_id')} "
            f"[{w.get('kind', 'window')}] {title} "
            f"{geo.get('w', 0)}x{geo.get('h', 0)}+{geo.get('x', 0)}+{geo.get('y', 0)} "
            f"action={w.get('suggested_action') or '-'}"
        )
    return 0


def cli_gui(*, action: str, window: str | None = None, at: str | None = None,
            text: str | None = None, keys: list[str] | None = None,
            geometry: str | None = None, count: int = 1, output: str | None = None,
            region: str | None = None, scale: float | None = None,
            shot: str | None = None, display: str | None = None) -> int:
    """Last-resort X11 form driving; see skills/virtuoso/references/gui-fallback.md."""
    import json
    _load_cli_env()
    from virtuoso_bridge.virtuoso.x11_gui import GuiActionError, X11Gui, window_dict

    def ints(value: str, n: int, name: str) -> list[int]:
        parts = [int(v) for v in value.replace("x", ",").replace("+", ",").split(",") if v != ""]
        if len(parts) != n:
            raise GuiActionError(f"{name} needs {n} integers, got {value!r}")
        return parts

    runner, user = _make_ssh_runner()
    try:
        gui = X11Gui(runner, user, display=display, profile=_get_cli_profile())
        if action == "windows":
            missing = gui.missing_tools()
            if missing:
                print(f"Missing on GUI host: {', '.join(missing)}", file=sys.stderr)
            print(json.dumps([window_dict(w) for w in gui.windows(window)],
                             indent=2, ensure_ascii=False))
            return 0
        if action == "shot":
            path = gui.screenshot(output or ".", title=window,
                                  region=tuple(ints(region, 4, "--region")) if region else None,
                                  scale=scale)
            print(path)
            return 0
        if not window:
            raise GuiActionError(f"{action} needs --window TITLE_REGEX")
        if action == "pin":
            record = window_dict(gui.pin(window, *ints(geometry or "", 4, "--geometry")))
        elif action == "click":
            x, y = ints(at or "", 2, "--at")
            record = gui.click(window, x, y, count=count)
        elif action == "type":
            x, y = ints(at or "", 2, "--at")
            if text is None:
                raise GuiActionError("type needs --text")
            record = gui.set_text(window, x, y, text)
        elif action == "key":
            record = gui.key(window, *(keys or []))
        else:
            raise GuiActionError(f"unknown gui action {action!r}")
        if shot:
            record["screenshot"] = str(gui.screenshot(shot, title=window))
        print(json.dumps(record, ensure_ascii=False))
        return 0
    except GuiActionError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        _close_quietly(runner)


def cli_dismiss_window(
    *, window_id: str, action: str = "enter", display: str | None = None,
    pid: int | None = None,
) -> int:
    """Dismiss one explicit X11 window id via XTest."""
    if pid is not None and pid <= 0:
        print("Error: --pid requires a positive integer")
        return 2
    _load_cli_env()
    from virtuoso_bridge.virtuoso import x11
    runner, user = _make_ssh_runner()
    try:
        results = x11.dismiss_window(
            runner,
            user,
            window_id,
            action=action,
            display=display,
            profile=_get_cli_profile(),
            pid=pid,
        )
    finally:
        _close_quietly(runner)
    if not results:
        print("No result returned.")
        return 1
    ok = True
    for result in results:
        if "error" in result:
            ok = False
            print(f"  Error: {result['error']}")
        elif (result.get("status") == "closed" and result.get("closure_confirmed") is True
              and result.get("still_mapped") is False):
            print(
                f"  Dismissed: {result.get('dismissed', window_id)} "
                f"action={result.get('action', action)}"
            )
        else:
            ok = False
            print(f"  Requested: {result.get('window_id', window_id)} "
                  f"action={result.get('action', action)}; closure unverified")
            if result.get("still_mapped") is True:
                print("  Target remains mapped. Do not repeat input automatically; reconcile the original request.")
            if result.get("verification_error"):
                print(f"  Verification: {result['verification_error']}")
    return 0 if ok else 1


def cli_bootstrap(*, window_id: str, timeout: int = 12) -> int:
    """Load the generated setup file through one explicit X11 CIW window."""
    _load_cli_env()
    from virtuoso_bridge.daemon_guard import check_daemon_host
    from virtuoso_bridge.transport.tunnel import SSHClient
    from virtuoso_bridge.virtuoso import x11
    from virtuoso_bridge.virtuoso.basic.bridge import VirtuosoClient

    profile = _get_cli_profile()
    state = SSHClient.read_state(profile)
    setup_path = str((state or {}).get("setup_path") or "")
    if not setup_path:
        resolver = SSHClient.from_env(keep_remote_files=True, profile=profile)
        try:
            setup_path = resolver.existing_setup_path() or ""
        finally:
            resolver.close()
        if not setup_path:
            print("No existing bootstrap found. Set VB_DAEMON_SETUP to the installed shared setup, "
                  "or prepare a private setup with start when no instance is registered; "
                  "then load it in the intended CIW.")
            return 1

    runner, user = _make_ssh_runner()
    try:
        results = x11.bootstrap_ciw(
            runner,
            user,
            window_id,
            setup_path,
            profile=profile,
        )
    finally:
        _close_quietly(runner)
    if not results:
        print("No bootstrap result returned.")
        return 1
    result = results[0]
    if "error" in result:
        print(f"Bootstrap refused: {result['error']}")
        if result.get("title"):
            print(f"  selected title: {result['title']}")
        return 1
    print(f"Injected generated setup into CIW {window_id}:")
    injected_command = str(result.get("command") or f'load("{setup_path}")')
    print(f"  {injected_command}")

    bridge = SSHClient.from_env(keep_remote_files=True, profile=profile)
    try:
        if getattr(bridge, "_discover_instances", False):
            deadline = time.monotonic() + max(timeout, 0)
            while True:
                rows = bridge.list_instances()
                # X11 selected and verified this exact CIW; never authenticate a
                # different unique session as proof that injection succeeded.
                pid = result.get("pid") or result.get("virtuoso_pid")
                if pid is None:
                    print("Bootstrap input sent; CIW PID was not returned, so completion is unverified. "
                          "Use sessions and select the intended instance. Do not repeat input automatically.")
                    return 1
                rows = [row for row in rows if row["pid"] == pid]
                selected = bridge.select_record(rows)
                if selected:
                    bridge.connect_instance(selected, max(1, int(deadline - time.monotonic())), setup_path=setup_path)
                    print("[daemon] OK - bootstrap completed; exact instance authenticated.")
                    return 0
                if time.monotonic() >= deadline:
                    print("Bootstrap input sent; no matching record yet. Completion is unverified.")
                    return 1
                time.sleep(0.25)
        port = int((state or {}).get("port") or bridge.port)
        daemon_token = bridge.ensure_daemon_token()
        deadline = time.monotonic() + max(timeout, 0)
        probe_timeout = max(1, min(5, timeout or 1))
        identity: dict[str, str] = {}
        while True:
            client = None
            try:
                client = VirtuosoClient(
                    host="127.0.0.1",
                    port=port,
                    timeout=probe_timeout,
                    daemon_token=daemon_token,
                )
                if client.test_connection(timeout=probe_timeout):
                    print("[daemon] OK - bootstrap completed and the CIW is reachable.")
                    return 0
            except Exception:
                pass
            finally:
                _close_quietly(client)
            try:
                identity = bridge.read_daemon_identity()
            except Exception:
                identity = {}
            reported = identity.get("host", "")
            if reported:
                endpoint_hostname = str(
                    (state or {}).get("daemon_endpoint_hostname")
                    or bridge.probe_daemon_endpoint_hostname()
                )
                host_check = check_daemon_host(
                    daemon_hostname=reported,
                    endpoint_hostname=endpoint_hostname,
                    configured_host=bridge.daemon_host,
                )
                print(f"[daemon] banner host: {reported}")
                if not host_check.ok:
                    suffix = f"_{profile}" if profile else ""
                    print(f"[daemon host] WARNING: {host_check.error}")
                    print(
                        f"Set VB_DAEMON_HOST{suffix}={reported}, keep the GUI host in "
                        f"VB_GUI_HOST{suffix}, then restart the tunnel."
                    )
                    return 1
            if time.monotonic() >= deadline:
                break
            time.sleep(0.25)
    finally:
        bridge.close()

    print("[daemon] NO RESPONSE after bootstrap.")
    if setup_path.startswith("/tmp/") and not identity:
        print("CIW may not see the SSH host's /tmp. Set VB_REMOTE_SCRATCH_ROOT to a shared path.")
    print("Inspect the selected CIW for the exact load error or RAMIC ready banner.")
    return 1



_SCREENSHOT_TARGET: list[str] = ["ciw"]

# Mutable bag for cli_snapshot — set from argparse, read inside the handler.
# `output_root=None` is a sentinel for "user didn't pass -o" — that's what
# selects brief stdout mode.
_SNAPSHOT_OPTS: dict = {
    "output_root": None,
    "json":        False,
    "history":     None,
}

_EXPORT_VISIO_OPTS: dict = {
    "lib":               None,
    "cell":              None,
    "output":            None,
    "stencil":           None,
    "scale":             1.0,
    "exclude_nets":      [],
    "exclude_pins":      ["B"],
    "include_body_pins": False,
    "hidden":            False,
}


def _docs_client():
    """Client for documentation lookups that does not touch the CIW."""
    from virtuoso_bridge import VirtuosoClient
    from virtuoso_bridge.profile import resolve_profile
    from virtuoso_bridge.virtuoso.docs_lookup import open_docs_client

    return open_docs_client(VirtuosoClient, resolve_profile(_get_cli_profile()))


def _docs_host_label(client) -> str:
    """Name of the host whose Cadence documentation a docs client reads."""
    try:
        host = client._skill_finder_cache_host()
    except Exception:  # noqa: BLE001 - only used in a message
        return "the documentation host"
    return "this machine" if host == "local" else str(host)


def _print_docs_not_found(message: str, *, doc_root_option: bool = False) -> None:
    """Explain that no Cadence documentation was located, and how to fix it."""
    try:
        from virtuoso_bridge.profile import resolve_profile

        profile = resolve_profile(_get_cli_profile())
    except Exception:  # noqa: BLE001
        profile = None
    suffix = f"_{profile}" if profile else ""
    searched = (
        "`virtuoso` on PATH and CADENCE_DOC_ROOT/CDS_INST_DIR/CDSHOME"
        if doc_root_option
        else "`virtuoso` on PATH"
    )
    lines = [
        f"Error: {message}",
        f"  Looked for {searched} in a non-interactive shell on the documentation "
        "host, then asked an already running bridge daemon (if any) for "
        "cdsGetInstPath().",
        f"  Fix: set VB_CADENCE_CSHRC{suffix} to a script that exports the Cadence "
        f"environment (with VB_CADENCE_ENV_SHELL{suffix}=sh for a POSIX sh script), "
        "or start the bridge and load it in Virtuoso.",
    ]
    if doc_root_option:
        lines.append(
            "  --doc-root takes directories on this machine (a local install or "
            "synced copy), not paths on the remote host."
        )
    print("\n".join(lines), file=sys.stderr)


def cli_find(*, query: str | None, mode: str, limit: int, include_desc: bool, json_output: bool) -> int:
    """Search SKILL API documentation from Cadence .fnd files.

    On first run for a given server, downloads the SKILL Finder database
    (~tens of MB) to a local cache.  Subsequent runs use the cache.
    """
    import json as _json
    import sys

    _load_cli_env()
    from virtuoso_bridge.virtuoso.skill_finder import SKILLFinder, SKILLFinderNotFoundError

    if not query:
        print("Error: query argument required for 'skill-find'", file=sys.stderr)
        return 1

    client = _docs_client()
    try:
        try:
            results = client.find_skill(
                query, mode=mode, limit=limit, include_desc=include_desc, missing_ok=False,
            )
        except SKILLFinderNotFoundError as exc:
            _print_docs_not_found(f"{exc}; cannot search for {query!r}.")
            return 1
    finally:
        _close_quietly(client)

    if json_output:
        print(_json.dumps(results, indent=2, ensure_ascii=False))
    else:
        finder = SKILLFinder()
        from virtuoso_bridge.virtuoso.skill_finder.parser import SkillEntry
        entries = [SkillEntry(**r) for r in results]
        print(finder.format_results(entries, query or ""))

    return 0


def cli_skill_info(*, func_name: str, json_output: bool) -> int:
    """Get More Info documentation for a specific SKILL function."""
    import json as _json

    from virtuoso_bridge.virtuoso.skill_finder import SKILLFinderNotFoundError

    _load_cli_env()
    client = _docs_client()
    try:
        try:
            result = client.get_skill_more_info(func_name, missing_ok=False)
        except SKILLFinderNotFoundError as exc:
            _print_docs_not_found(f"{exc}; cannot look up {func_name!r}.")
            return 1
    finally:
        _close_quietly(client)

    if json_output:
        print(_json.dumps(result, indent=2, ensure_ascii=False))
    else:
        if result is None:
            print(f"No More Info found for: {func_name}")
            return 1
        print(f"More Info — {result['func_name']}")
        print(f"  Source  : {result['file_path']}")
        print(f"  Topic   : {result['topic'] or '(whole file)'}")
        print()
        print(result["plain_text"])
    return 0


_DOC_ROOT_HELP = (
    "Cadence doc directory on this machine (a local install or synced copy); "
    "may be repeated. Remote paths are not accepted: omit it to discover the "
    "docs on the remote host"
)
_MISSING_LOCAL_DOC_ROOTS = (
    "Error: no --doc-root directory exists on this machine. --doc-root takes "
    "local directories (a local install or synced copy); omit it to discover "
    "the docs on the remote host through the active profile."
)


def cli_doc_search(
    *,
    query: str | None,
    doc_roots: list[Path],
    limit: int,
    list_roots: bool,
    json_output: bool,
    rebuild_index: bool,
    cache_dir: str | None = None,
) -> int:
    """Search installed Cadence documentation locally or through the bridge."""
    import json as _json
    import sys

    from virtuoso_bridge.runtime_paths import cache_dir as runtime_cache_dir
    from virtuoso_bridge.virtuoso.docs_search import resolve_doc_roots, search_docs

    client = None
    try:
        if doc_roots:
            roots = resolve_doc_roots(doc_roots)
            payload: dict[str, object]
            if list_roots:
                payload = {"ok": True, "doc_roots": [str(root) for root in roots], "results": []}
            else:
                if not query:
                    print("Error: query argument required for 'doc-search'", file=sys.stderr)
                    return 1
                if not roots:
                    print(_MISSING_LOCAL_DOC_ROOTS, file=sys.stderr)
                    return 1
                local_cache_root = (
                    Path(cache_dir).expanduser() if cache_dir else runtime_cache_dir("docs_search") / "local"
                )
                payload = {
                    "ok": True,
                    "query": query,
                    "doc_roots": [str(root) for root in roots],
                    "results": search_docs(
                        query,
                        roots,
                        cache_root=local_cache_root,
                        limit=max(limit, 0),
                        rebuild=rebuild_index,
                        progress=_progress_to_stderr,
                    ),
                }
        else:
            _load_cli_env()
            client = _docs_client()
            if list_roots:
                client_payload = client.search_docs("", limit=0, rebuild_index=rebuild_index)
                payload = {
                    "ok": True,
                    "doc_roots": client_payload.get("doc_roots", []),
                    "results": [],
                }
            else:
                if not query:
                    print("Error: query argument required for 'doc-search'", file=sys.stderr)
                    return 1
                client_payload = client.search_docs(
                    query,
                    limit=max(limit, 0),
                    rebuild_index=rebuild_index,
                    cache_dir=cache_dir,
                    progress=_progress_to_stderr,
                )
                payload = {
                    "ok": True,
                    "query": query,
                    "doc_roots": client_payload.get("doc_roots", []),
                    "results": client_payload.get("results", []),
                }

        if not payload.get("doc_roots") and not list_roots:
            if doc_roots:
                print(_MISSING_LOCAL_DOC_ROOTS, file=sys.stderr)
            else:
                _print_docs_not_found(
                    f"no Cadence documentation found on {_docs_host_label(client)}.",
                    doc_root_option=True,
                )
            return 1
    finally:
        _close_quietly(client)

    if json_output:
        print(_json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    if list_roots:
        for root in payload["doc_roots"]:
            print(root)
        return 0

    for result in payload.get("results", []):
        if not isinstance(result, dict):
            continue
        location = result.get("target_relative_path") or result.get("relative_path")
        title = result.get("title") or location
        line = result.get("line")
        suffix = f":{line}" if line else ""
        print(f"{location}{suffix} {title}")
        snippet = result.get("snippet")
        if snippet:
            print(f"  {snippet}")
    return 0


def cli_doc_info(
    *,
    doc_roots: list[Path],
    json_output: bool,
) -> int:
    """Report Virtuoso version + documentation structure for doc roots."""
    import json as _json
    import sys

    if doc_roots:
        from virtuoso_bridge.virtuoso.docs_search import doc_root_info_local, resolve_doc_roots

        roots = resolve_doc_roots(doc_roots)
        payload: dict[str, object] = {
            "ok": True,
            "doc_roots": doc_root_info_local(roots),
        }
        if not payload["doc_roots"]:
            print(_MISSING_LOCAL_DOC_ROOTS, file=sys.stderr)
            return 1
    else:
        _load_cli_env()
        client = _docs_client()
        try:
            payload = client.doc_info()
            if not payload.get("doc_roots"):
                _print_docs_not_found(
                    f"no Cadence documentation found on {_docs_host_label(client)}.",
                    doc_root_option=True,
                )
                return 1
        finally:
            _close_quietly(client)

    if json_output:
        print(_json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    for info in payload["doc_roots"]:
        if not isinstance(info, dict):
            continue
        version = info.get("virtuoso_version") or "unknown"
        source = info.get("version_source") or "none"
        if source == "none":
            version_text = "unknown (no version evidence)"
        else:
            version_text = f"{version} (source: {source})"
        finder = info.get("skill_finder") or {}
        tgf = info.get("api_more_info") or {}
        skdfref = info.get("skdfref") or {}
        print(f"doc root      : {info.get('doc_root')}")
        print(f"install root  : {info.get('install_root')}")
        print(f"virtuoso      : {version_text}")
        sample = ", ".join(info.get("doc_sets_sample", [])[:8])
        more = "" if len(info.get("doc_sets_sample", [])) <= 8 else ", ..."
        print(f"doc sets      : {info.get('doc_set_count')} ({sample}{more})")
        finder_state = (
            f"found, {finder.get('fnd_count')} .fnd files"
            if finder.get("found")
            else "NOT FOUND"
        )
        print(f"skill finder  : {finder.get('path')} ({finder_state})")
        tgf_state = (
            f"found, {tgf.get('tgf_bytes')} bytes"
            if tgf.get("found")
            else "NOT FOUND"
        )
        print(f"more-info tgf : {tgf.get('tgf')} ({tgf_state})")
        style = (
            f"{skdfref.get('style')} ({skdfref.get('html_count')} html pages)"
            if skdfref.get("found")
            else "not present"
        )
        print(f"skdfref       : {style}")
        print()
    return 0


def cli_windows() -> int:
    """List all open Virtuoso windows.

    Annotates the focused line with its bound maestro session (when
    the focused window is an ADE Assembler) and lists all open
    sessions in a footer.  All info comes from a single SKILL round-
    trip — no scp.
    """
    _load_cli_env()
    import sys
    from virtuoso_bridge import VirtuosoClient
    from virtuoso_bridge.virtuoso.maestro.reader._parse_skill import (
        _parse_skill_str_list,
    )

    with VirtuosoClient.from_env(profile=_get_cli_profile()) as client:
        windows = client.list_windows()
        if not windows:
            print("No windows found.")
            return 1

        # One SKILL call → focused window number + focused window's bound
        # maestro session id (via davSession attribute) + all open sessions.
        focused_num = ""
        focused_session = ""
        sessions: list[str] = []
        try:
            from virtuoso_bridge.models import ExecutionStatus

            r = client.execute_skill(
                "let((w) w = hiGetCurrentWindow() list("
                'if(w && numberp(w~>windowNum) sprintf(nil "%d" w~>windowNum) "")'
                ' if(w && stringp(w->davSession) w->davSession "")'
                " if(isCallable('maeGetSessions) maeGetSessions() nil)))"
            )
            if getattr(r, "status", ExecutionStatus.SUCCESS) == ExecutionStatus.SUCCESS:
                out = (r.output or "").strip()
                if out.startswith("(") and out.endswith(")"):
                    inner = out[1:-1].strip()
                    # First token is a quoted window number; second is a quoted
                    # session string (or nil on older replies); the rest is the
                    # ``maeGetSessions()`` list literal.
                    m = re.match(r'\s*"([^"]*)"\s*(?:"([^"]*)"|nil)\s*(.*)', inner, re.DOTALL)
                    if m:
                        focused_num = m.group(1).strip()
                        focused_session = (m.group(2) or "").strip()
                        sessions = _parse_skill_str_list(m.group(3).strip())
        except Exception:
            pass

    use_color = sys.stdout.isatty()
    BOLD = "\033[1m" if use_color else ""
    RESET = "\033[0m" if use_color else ""

    focused_name = next(
        (w["name"] for w in windows if w["num"] == focused_num), "")
    if focused_num:
        label = f"{focused_num}  {focused_name}" if focused_name else focused_num
        suffix = f"  [{focused_session}]" if focused_session else ""
        print(f"Focused: {BOLD}{label}{RESET}{suffix}\n")

    for w in windows:
        is_focused = w["num"] == focused_num
        marker = "*" if is_focused else " "
        name = f"{BOLD}{w['name']}{RESET}" if is_focused else w["name"]
        print(f"{marker} {w['num']:>4}  {name}")

    if sessions:
        print()
        print(f"Maestro sessions ({len(sessions)}): {', '.join(sessions)}")
    return 0


def cli_snapshot() -> int:
    """Snapshot the currently-focused Virtuoso window.

    Three modes:
      default     : brief one-screen summary to stdout (fast —
                     brief_bundle only, ~150ms).
      ``-o ROOT`` : full ``snapshot(output_root=ROOT)`` — pure SKILL +
                     5 scp's; writes maestro.sdb + active.state (raw) +
                     state_from_sdb.xml + state_from_active_state.xml
                     (filtered) + state_from_skill.json + histories.json
                     + latest_history.json + <history>/ run artifacts.
      ``--json``  : full in-memory snapshot dict as JSON to stdout.
    """
    _load_cli_env()
    import json
    import sys
    from virtuoso_bridge import VirtuosoClient
    from virtuoso_bridge.virtuoso import snapshot as poly_snapshot
    from virtuoso_bridge.virtuoso.snapshot import _focused_window_title, classify_window

    opts = _SNAPSHOT_OPTS
    with VirtuosoClient.from_env(profile=_get_cli_profile()) as client:
        title = _focused_window_title(client)
        kind = classify_window(title)

        # Mode 1: -o ROOT — full disk snapshot (maestro only for now).
        if opts["output_root"] is not None:
            if kind != "maestro":
                print(f"[{kind}] {title}", file=sys.stderr)
                print("-o ROOT only supports maestro for now.", file=sys.stderr)
                return 1
            result = client.maestro.snapshot(
                output_root=opts["output_root"],
                history=opts.get("history"),
            )
            hist = result.get("latest_history") or ""
            if hist:
                print(f"[snapshot] history: {hist}")
            print(result.get("output_dir", ""))
            return 0

        # Mode 2: --json — full in-memory dict to stdout.
        if opts["json"]:
            result = poly_snapshot(client) if kind != "maestro" else poly_snapshot(client)
            json.dump(result, sys.stdout, indent=2, ensure_ascii=False, default=str)
            sys.stdout.write("\n")
            return 0

        # Mode 3 (default): brief stdout summary.
        if kind == "unknown":
            print(f"no Virtuoso window in focus  ({title or '(no title)'})", file=sys.stderr)
            return 1
        if kind != "maestro":
            # Other kinds: just identify, no commentary.
            print(f"[{kind}] {title}")
            return 0

        # Maestro brief: just call snapshot() (no output_root) and render
        # its sparse dict.  2 SKILL round-trips total, no scp.  ~150ms.
        snap = client.maestro.snapshot()
        _print_maestro_brief(snap)
        return 0


_BRIEF_INCLUDE_PREFIXES = (
    "ddGetObj(",                              # lib readPath
    "maeGetSetup(",                           # test name(s)
    "maeGetEnabledAnalysis(",                 # analysis names
    "maeGetAnalysis(",                        # per-analysis settings
)


def _print_maestro_brief(d: dict) -> None:
    """Dump high-signal SKILL sections to stdout, ``state_from_skill.txt``
    format (``[label]`` + verbatim value).  Whitelist of probe prefixes
    above — new probes default to disk-dump-only.  ``snapshot -o ROOT``
    keeps the full set.  No alist→dict parsing; no path lines (paths
    can't be verified without scp)."""
    from virtuoso_bridge.virtuoso.maestro.reader.snapshot import format_skill_sections
    sections = [(label, raw) for label, raw in (d.get("raw_sections") or [])
                if any(label.startswith(p) for p in _BRIEF_INCLUDE_PREFIXES)]
    text = format_skill_sections(sections)
    if text:
        print(text, end="")


def cli_export_visio() -> int:
    """Export a schematic to Microsoft Visio."""
    _load_cli_env()
    from virtuoso_bridge import VirtuosoClient
    from virtuoso_bridge.virtuoso.visio import export_schematic_to_visio

    opts = _EXPORT_VISIO_OPTS
    client = VirtuosoClient.from_env(profile=_get_cli_profile())
    try:
        lib = opts["lib"]
        cell = opts["cell"]
        if not lib or not cell:
            lib, cell, _ = client.get_current_design()
            if not lib or not cell:
                print("Usage: virtuoso-bridge export-visio LIB CELL [-o output.vsdx]")
                print("       or open a schematic in Virtuoso first.")
                return 1

        exclude_pins = [] if opts["include_body_pins"] else opts["exclude_pins"]
        output = opts["output"] or f"{lib}_{cell}.vsdx"
        try:
            model = export_schematic_to_visio(
                client,
                lib,
                cell,
                output_path=output,
                stencil_path=opts["stencil"],
                visible=not opts["hidden"],
                scale=opts["scale"],
                exclude_nets=opts["exclude_nets"],
                exclude_pins=exclude_pins,
            )
        except RuntimeError as exc:
            print(f"Error: {exc}")
            return 1
    finally:
        _close_quietly(client)

    print(
        f"Exported {lib}/{cell}/schematic: "
        f"{len(model.instances)} instances, {len(model.nets)} routed nets"
    )
    print(str(output))
    return 0


def cli_screenshot() -> int:
    """Take a screenshot of a Virtuoso window."""
    _load_cli_env()
    from virtuoso_bridge import VirtuosoClient

    raw_target = _SCREENSHOT_TARGET[0]

    # Resolve target
    target: str | int
    if raw_target.isdigit():
        target = int(raw_target)
    else:
        target = raw_target

    output = _SCREENSHOT_OUTPUT[0]

    with VirtuosoClient.from_env(profile=_get_cli_profile()) as client:
        result = client.screenshot(output=output, target=target)
    if result.status.value != "success":
        print(f"Error: {result.errors[0] if result.errors else 'screenshot failed'}")
        return 1
    print(result.output)
    return 0


def cli_sos(*, action: str, lib: str, cell: str, view: str,
            message: str | None = None, dry_run: bool = False,
            timeout: float = 60, soscmd: str | None = None,
            receipt: str | None = None, json_output: bool = False,
            yes: bool = False, force_cadence_disconnect: bool = False) -> int:
    """Run one explicit SOS cellview operation."""
    import json
    import sys
    from contextlib import redirect_stdout

    from virtuoso_bridge import VirtuosoClient

    options = {"timeout": timeout}
    if soscmd is not None:
        options["soscmd"] = soscmd
    previous = None
    reconciliation = None
    if action == "reconcile":
        if receipt is None:
            raise ValueError("SOS reconcile requires --receipt")
        previous = json.loads(Path(receipt).read_text(encoding="utf-8-sig"))
        from virtuoso_bridge.virtuoso.sos.diagnostics import validate_receipt

        reconciliation = validate_receipt(lib, cell, view, previous, timeout)

    with redirect_stdout(sys.stderr):
        try:
            client = VirtuosoClient.from_env(profile=_get_cli_profile())
        except Exception as exc:
            if action != "reconcile" or not isinstance(previous, dict):
                raise
            operation, target, _before = reconciliation
            payload = {
                "ok": False,
                "action": "reconcile",
                "outcome": "unknown",
                "operation": operation,
                "assessment": "unavailable",
                "operation_confirmed": False,
                "target": target,
                "diagnostics": [
                    f"Bridge connection unavailable: {exc}",
                    "No operation was retried; the original result remains unknown.",
                ],
            }
        else:
            try:
                if action == "status":
                    payload = client.sos.status_cellview(lib, cell, view, **options).to_dict()
                elif action == "co":
                    payload = client.sos.checkout_cellview(
                        lib, cell, view, dry_run=dry_run, **options,
                    ).to_dict()
                elif action == "cancel-co":
                    payload = client.sos.cancel_checkout_cellview(
                        lib, cell, view, dry_run=dry_run, **options,
                    ).to_dict()
                elif action in {"ci", "register"}:
                    operation = (
                        client.sos.register_cellview if action == "register"
                        else client.sos.checkin_cellview
                    )
                    payload = operation(
                        lib, cell, view, message=message or "", dry_run=dry_run, **options,
                    ).to_dict()
                elif action == "doctor":
                    payload = client.sos.diagnose_cellview(lib, cell, view, **options)
                elif action == "session-doctor":
                    payload = client.sos.diagnose_session_cellview(lib, cell, view, **options)
                elif action == "lock-info":
                    try:
                        payload = client.sos.lock_info_cellview(
                            lib, cell, view, **options,
                        ).to_dict()
                    except Exception as exc:
                        payload = {
                            "ok": False,
                            "action": "lock_info",
                            "outcome": "blocked",
                            "target": {"lib": lib, "cell": cell, "view": view},
                            "before": None,
                            "lock": None,
                            "diagnostics": [str(exc)],
                        }
                elif action == "session-restart":
                    if not dry_run and not yes:
                        raise ValueError("SOS session-restart requires --dry-run or --yes")
                    payload = client.sos.restart_session_cellview(
                        lib, cell, view, dry_run=dry_run,
                        force_cadence_disconnect=force_cadence_disconnect, **options,
                    )
                else:
                    payload = client.sos.reconcile_cellview(
                        lib, cell, view, receipt=previous, **options,
                    )
            finally:
                _close_quietly(client)

    if json_output:
        print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
    else:
        _print_sos_result(payload, fallback=(lib, cell, view))
    outcome = payload.get("outcome")
    if outcome in {"success", "noop", "dry_run"}:
        return 0
    if outcome == "unknown":
        return 3
    return 1


# What each SOS outcome means for the user; the JSON values stay unchanged.
_SOS_OUTCOME_MEANING = {
    "success": "done",
    "noop": "already in the requested state; nothing was changed",
    "dry_run": "checks passed; nothing was changed",
    "blocked": "refused before any change; see the reason below",
    "failed": "the SOS command failed; it was not retried",
    "unknown": "the result is not known; check status before retrying",
}


def _progress_to_stderr(message: str) -> None:
    """Progress lines go to stderr so --json stdout stays parseable."""
    import sys

    print(message, file=sys.stderr, flush=True)


def _print_sos_result(payload: dict, *, fallback: tuple[str, str, str] = ("", "", "")) -> None:
    target = payload.get("target") or {}
    lib, cell, view = fallback
    action = payload.get("action", "sos")
    outcome = payload.get("outcome", "unknown")
    meaning = _SOS_OUTCOME_MEANING.get(outcome)
    if action == "status" and outcome == "blocked":
        # A read-only query refuses nothing: say that no status was read.
        meaning = "no SOS status was read for this target; see the reason below"
    print(f"{action}: {outcome}" + (f" ({meaning})" if meaning else ""))
    print(f"target: {target.get('lib', lib)}/{target.get('cell', cell)}/{target.get('view', view)}")
    if target.get("workarea"):
        print(f"workarea: {target['workarea']}")
    before = payload.get("before") or {}
    if before:
        state_label = "checked out" if before.get("state") == "O" else before.get("state")
        print(
            "state: "
            f"{state_label} revision={before.get('revision')} "
            f"change={before.get('change')} lock={before.get('lock')}"
        )
    session = payload.get("session") or payload.get("session_after") or {}
    if session:
        print(
            "session: "
            f"running={session.get('running')} offline={session.get('offline_code')} "
            f"mode={session.get('nowin_code')} project={session.get('project', '')}"
        )
    lock = payload.get("lock") or {}
    if lock:
        print(
            "lock: "
            f"scope={lock.get('scope')} owner={lock.get('owner', '')} "
            f"workarea={lock.get('workarea', '')} path={lock.get('checkout_path', '')}"
        )
    for check in payload.get("checks") or []:
        print(f"check: {check.get('name')}: {'ok' if check.get('ok') else 'blocked'}: {check.get('detail')}")
    label = "reason" if outcome == "blocked" else "diagnostic"
    for diagnostic in payload.get("diagnostics") or []:
        print(f"{label}: {diagnostic}")


_print_result = _print_sos_result


def cli_exec(*, cmd: str, cwd: str = "", cadence: bool = False, timeout: int = 60) -> int:
    """Execute a shell command on the configured IC server (Relay, SSH, or local)."""
    import shlex as _shlex
    import subprocess as _sub
    from virtuoso_bridge.cadence_env import CadenceEnvironment
    from virtuoso_bridge.transport.tunnel import SSHClient

    if not cmd:
        print("Usage: virtuoso-bridge exec [--cwd DIR] [--cadence] [--timeout 60] '<command>'", file=sys.stderr)
        return 2
    _load_cli_env()
    full_cmd = f"cd {_shlex.quote(cwd)} && {cmd}" if cwd else cmd
    if cadence:
        cshrc = os.environ.get("VB_CADENCE_CSHRC", "").strip()
        shell = os.environ.get("VB_CADENCE_ENV_SHELL", "sh").strip() or "sh"
        if cshrc:
            full_cmd = CadenceEnvironment(cshrc, shell=shell).wrap(full_cmd)
    ssh = SSHClient.from_env(keep_remote_files=True, profile=_CLI_PROFILE[0])
    try:
        runner = ssh.ssh_runner
        if runner is not None:
            res = runner.run_command(full_cmd, timeout=timeout)
            if res.stdout:
                sys.stdout.write(res.stdout)
            if res.stderr:
                sys.stderr.write(res.stderr)
            return int(res.returncode)
        proc = _sub.run(["sh", "-c", full_cmd], timeout=timeout)
        return int(proc.returncode)
    finally:
        ssh.close()


def cli_shell(*, cwd: str = "", cadence: bool = False, shell: str = "") -> int:
    """Open an interactive Linux PTY terminal on the IC server over Relay (pure Python)."""
    from virtuoso_bridge.transport.relay_backend import resolve_relay_settings, run_python_pty_shell

    _load_cli_env()
    settings = resolve_relay_settings(profile=_CLI_PROFILE[0])
    return run_python_pty_shell(
        settings,
        cwd=cwd,
        shell=shell,
        source_cadence_env=cadence,
    )


def cli_devices(*, json_output: bool = False) -> int:
    """List online Relay EDA agents."""
    import json as _json
    from virtuoso_bridge.transport.relay_backend import RelaySessionBackend, resolve_relay_settings

    _load_cli_env()
    settings = resolve_relay_settings(profile=_CLI_PROFILE[0])
    backend = RelaySessionBackend(host=settings.device_id or "vbr-relay", settings=settings)
    try:
        devs = backend.list_devices()
    finally:
        backend.close()
    if json_output:
        print(_json.dumps(devs, indent=2, ensure_ascii=False))
        return 0
    if not devs:
        print("No online Relay devices.")
        return 0
    print(f"{'DEVICE_ID':<20} {'USER':<12} {'HOST':<16} {'INST':<6} {'TERM':<6} {'SPECTRE'}")
    for d in devs:
        uname = d.get("username") or d.get("user", "")
        hname = d.get("hostname") or d.get("host", "")
        spbin = d.get("spectre_bin") or d.get("spectre_path", "")
        print(
            f"{d.get('device_id',''):<20} {uname:<12} {hname:<16} "
            f"{len(d.get('instances') or []):<6} {str(d.get('allow_terminal', False)):<6} {spbin}"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="virtuoso-bridge")
    subparsers = parser.add_subparsers(dest="command", required=True)
    sp_sos = subparsers.add_parser("sos", help="Operate on one SOS-managed cellview")
    sos_actions = sp_sos.add_subparsers(dest="sos_action", required=True)
    for action in (
        "status", "co", "cancel-co", "ci", "register", "doctor", "reconcile",
        "session-doctor", "session-restart", "lock-info",
    ):
        sub = sos_actions.add_parser(action)
        sub.add_argument("lib")
        sub.add_argument("cell")
        sub.add_argument("view")
        sub.add_argument("-p", "--profile", default=None, help="Connection profile")
        sub.add_argument("--env", default=None, help="Explicit .env file path")
        sub.add_argument("--json", action="store_true", help="Output structured JSON")
        sub.add_argument("--timeout", type=float, default=60)
        sub.add_argument("--soscmd", default=None,
                         help="SOS executable or site wrapper on the GUI host")
        if action in {"co", "cancel-co", "ci", "register", "session-restart"}:
            sub.add_argument("--dry-run", action="store_true")
        if action == "session-restart":
            sub.add_argument("--yes", action="store_true",
                             help="Confirm one controlled SOS session restart")
            sub.add_argument(
                "--force-cadence-disconnect", action="store_true",
                help="Allow exitsos -F after a confirmed normal-exit refusal",
            )
        if action in {"ci", "register"}:
            sub.add_argument("-m", "--message", required=True)
        if action == "reconcile":
            sub.add_argument("--receipt", required=True,
                             help="Prior unknown SOS JSON result")
    sp_install = subparsers.add_parser(
        "install-daemon", help="Install a shared daemon bundle on this Linux Cadence host",
        description="Run on the Linux Cadence host with the bridge installed. Creates a new "
                    "protected bundle and prints its CIW load line; never overwrites or starts a daemon.",
    )
    sp_install.add_argument("destination", type=Path,
                            help="New protected directory, e.g. /opt/virtuoso-bridge/v2")
    sp_install.add_argument("--python", default="python3",
                            help="Daemon Python executable on the Cadence host (default: python3)")
    sp_install.add_argument("--scratch-root",
                            help="Registry root shared with clients; default: daemon environment, then /tmp/virtuoso_bridge_<user>")

    subparsers.add_parser(
        "mcp", help="Serve the bridge to an MCP client over stdio",
        description="Started by an MCP client, not by hand; speaks JSON-RPC on stdin/stdout. "
                    "Configure it with VB_* variables in the client's env block or a .env file.",
    )

    sp_init = subparsers.add_parser("init", help="Create a starter .env")
    sp_init.add_argument(
        "remote", nargs="?", default=None,
        help="Remote target as [user@]host (e.g. designer1@thu-wei). "
             "Port hash uses the remote username when given.",
    )
    sp_init.add_argument(
        "-J", "--jump", default=None,
        help="Jump host as [user@]host (e.g. designer1@bastion.example.com)",
    )
    sp_init.add_argument(
        "--force", action="store_true",
        help="Overwrite an existing .env",
    )
    for name, hlp in [
        ("start", "Start SSH tunnel + deploy daemon"),
        ("stop", "Stop the SSH tunnel"),
        ("restart", "Restart the selected daemon without deploying files or reloading setup"),
        ("status", "Check tunnel + daemon status"),
        ("sessions", "List discovered Virtuoso sessions without connecting"),
        ("license", "Check Spectre license availability"),
    ]:
        sp = subparsers.add_parser(name, help=hlp, description=hlp)
        sp.add_argument("-p", "--profile", default=None,
                        help="Connection profile (reads VB_*_<profile> env vars)")
        sp.add_argument("--env", default=None,
                        help="Explicit .env file path (highest priority)")
        if name in ("start", "status", "stop"):
            sp.add_argument("--port", type=int, metavar="PORT",
                            help="Select exactly this remote daemon port (stop targets its managed tunnel)")
        if name == "sessions":
            sp.add_argument("--json", action="store_true", help="Emit discovered records as JSON")
        if name == "status":
            sp.add_argument("--inspect-state", action="store_true",
                            help="Inspect retained local state paths/endpoints without contacting a daemon")
        if name == "start":
            sp.add_argument("--replace-setup", action="store_true",
                            help="Explicitly replace differing generated account bootstrap files (never a running CIW)")
            sp.add_argument("--bind-venv", action="store_true",
                            help="Bind the active virtualenv to this -p profile before starting")

    sp_doctor = subparsers.add_parser(
        "doctor",
        help="Read-only check of configuration, tunnel/daemon, dialogs, Spectre and docs",
        description=(
            "Checks what most often breaks a setup and prints OK, WARN, FAIL or SKIP per "
            "check, with a fix for each WARN/FAIL: configuration, tunnel and daemon "
            "identity, daemon listen address, remote scratch directory permissions, open "
            "dialogs and PDK popups, the license checkout policy, Spectre and Cadence "
            "documentation. Read-only: it never starts, stops or restarts the tunnel or "
            "daemon, deploys nothing, writes nothing on the remote host, changes no "
            "Virtuoso setting and dismisses no dialog. Checks that need the daemon are "
            "skipped when no tunnel or daemon answers. Exit status 1 when a check FAILs."
        ),
    )
    sp_doctor.add_argument("-p", "--profile", default=None,
                           help="Connection profile (reads VB_*_<profile> env vars)")
    sp_doctor.add_argument("--env", default=None,
                           help="Explicit .env file path (highest priority)")
    sp_doctor.add_argument("--json", action="store_true",
                           help="Output a JSON list of {name, status, detail, fix}")

    sp_profile = subparsers.add_parser("profile", help="Show or edit profile bindings")
    profile_sub = sp_profile.add_subparsers(dest="profile_action", required=True)
    sp_profile_list = profile_sub.add_parser("list", help="List resolved configuration and sources (no connections)")
    sp_profile_list.add_argument("--json", action="store_true", help="Machine-readable inventory")
    sp_profile_list.add_argument("--env", default=None, help="Explicit .env file path (highest priority)")
    sp_profile_show = profile_sub.add_parser("show", help="Show resolved profile")
    sp_profile_show.add_argument("--env", default=None,
                                 help="Explicit .env file path (highest priority)")
    sp_profile_bind = profile_sub.add_parser("bind", help="Bind current virtualenv to a profile")
    sp_profile_bind.add_argument("profile", help="Profile name to bind")
    sp_profile_bind.add_argument("--venv", action="store_true",
                                 help="Bind the current virtualenv (the only supported scope)")
    sp_profile_bind.add_argument("--env", default=None,
                                 help="Explicit .env file path (highest priority)")
    sp_profile_clear = profile_sub.add_parser("clear", help="Clear current virtualenv profile binding")
    sp_profile_clear.add_argument("--venv", action="store_true",
                                  help="Clear the current virtualenv binding (the only supported scope)")
    sp_profile_clear.add_argument("--env", default=None,
                                  help="Explicit .env file path (highest priority)")

    sp_load = subparsers.add_parser(
        "load",
        help="Execute a SKILL .il file in the running Virtuoso session",
        description=(
            "Equivalent to typing `load(\"<file>\")` in the CIW.  SKILL\n"
            "reads the original file, so any error keeps the original\n"
            "file path + line number (no temp-wrapper pollution).  In\n"
            "SSH mode the file is uploaded automatically.\n\n"
            "Output: full VirtuosoResult as JSON on stdout (status,\n"
            "output, errors, warnings, execution_time, metadata).\n\n"
            "VSCode .vscode/tasks.json snippet:\n"
            '  { "label": "Load SKILL", "type": "shell",\n'
            '    "command": "virtuoso-bridge load \\"${file}\\"" }'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sp_load.add_argument("file", help="Path to the .il file to execute")
    sp_load.add_argument("-p", "--profile", default=None,
                         help="Connection profile (reads VB_*_<profile> env vars)")
    sp_load.add_argument("--env", default=None,
                         help="Explicit .env file path (highest priority)")
    sp_load.add_argument("--timeout", type=int, default=60,
                         help="Per-operation identity-check and SKILL execution timeout in seconds (default: 60)")
    sp_load.add_argument("--quiet", action="store_true",
                         help="Suppress JSON output; only the exit code is reported")

    sp_eval = subparsers.add_parser(
        "eval",
        help="Execute a SKILL expression (one-liner) in the running Virtuoso session",
        description=(
            "Run an inline SKILL expression — companion to `load` for\n"
            "one-liners and round-trip checks.\n\n"
            "Two input modes:\n"
            "  virtuoso-bridge eval 'getCurrentTime()'\n"
            "  echo 'printf(\"hi\\n\")' | virtuoso-bridge eval --stdin\n\n"
            "--stdin sidesteps shell quoting for snippets with embedded\n"
            "quotes, parens, or quoted symbols, and is the natural way\n"
            "to feed multi-line SKILL via heredoc.\n\n"
            "Multi-statement input is supported transparently — the\n"
            "expression is wrapped in `progn(...)` before sending, and\n"
            "the value of the last form is returned.\n\n"
            "Output: full VirtuosoResult as JSON on stdout (same shape\n"
            "as `load`)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sp_eval.add_argument("skill", nargs="?", default=None,
                         help="SKILL expression to evaluate (omit when using --stdin)")
    sp_eval.add_argument("--stdin", action="store_true",
                         help="Read the SKILL expression from stdin instead of argv")
    sp_eval.add_argument("-p", "--profile", default=None,
                         help="Connection profile (reads VB_*_<profile> env vars)")
    sp_eval.add_argument("--env", default=None,
                         help="Explicit .env file path (highest priority)")
    sp_eval.add_argument("--timeout", type=int, default=60,
                         help="Per-operation identity-check and SKILL execution timeout in seconds (default: 60)")
    sp_eval.add_argument("--quiet", action="store_true",
                         help="Suppress JSON output; only the exit code is reported")

    sp_dismiss = subparsers.add_parser(
        "dismiss-dialog", help="Find and dismiss blocking Virtuoso GUI dialogs")
    sp_dismiss.add_argument("-p", "--profile", default=None,
                            help="Connection profile")
    sp_dismiss.add_argument("--env", default=None,
                            help="Explicit .env file path (highest priority)")
    sp_dismiss.add_argument("--legacy-bulk", action="store_true",
                            help="Explicitly enable unsafe legacy bulk dismissal")

    sp_inspect = subparsers.add_parser("inspect-dialogs", help="Read-only dialog inspection of one CIW process")
    sp_inspect.add_argument("--pid", type=int, default=None,
                            help="Virtuoso process PID on the GUI host (default: the PID the running "
                                 "tunnel's daemon proves in its handshake)")
    sp_inspect.add_argument("--display", default=None, help="Optional expected DISPLAY; otherwise read from that PID")
    sp_inspect.add_argument("--ciw-window", default=None, help="Optional expected CIW X11 window id")
    sp_inspect.add_argument("--timeout", type=float, default=15, help="Inspection time budget in seconds")
    sp_inspect.add_argument("--json", action="store_true", help="Output structured inspection")
    sp_inspect.add_argument("-p", "--profile", default=None, help="Connection profile")
    sp_inspect.add_argument("--env", default=None, help="Explicit .env file path")

    sp_list_windows = subparsers.add_parser(
        "list-windows", help="List Virtuoso-related X11 windows")
    sp_list_windows.add_argument("--json", action="store_true",
                                 help="Output a JSON array")
    sp_list_windows.add_argument(
        "--top-level",
        action="store_true",
        help="Return one deduplicated entry per top-level Virtuoso frame",
    )
    sp_list_windows.add_argument("-p", "--profile", default=None,
                                 help="Connection profile")
    sp_list_windows.add_argument("--env", default=None,
                                 help="Explicit .env file path (highest priority)")

    sp_gui = subparsers.add_parser(
        "gui",
        help="Last resort: click/type in a Virtuoso form over X11 (xdotool)",
        description=(
            "Drive a form only when no SKILL/mae API makes the setting reach the "
            "netlist. Coordinates are relative to the window named by --window "
            "and match the pixels of 'gui shot --window'. Screenshot after every "
            "action and verify the netlist, not the form."))
    sp_gui.add_argument("action", choices=["windows", "shot", "pin", "click", "type", "key"])
    sp_gui.add_argument("--window", default=None, help="Regex matching exactly one window title")
    sp_gui.add_argument("--at", default=None, help="X,Y relative to the window")
    sp_gui.add_argument("--text", default=None, help="Text for 'type' (replaces the field)")
    sp_gui.add_argument("--keys", nargs="+", default=None, help="xdotool key names for 'key'")
    sp_gui.add_argument("--geometry", default=None, help="X,Y,W,H for 'pin'")
    sp_gui.add_argument("--count", type=int, default=1, help="Clicks (2 = double-click)")
    sp_gui.add_argument("-o", "--output", default=None, help="PNG file or directory for 'shot'")
    sp_gui.add_argument("--region", default=None, help="X,Y,W,H crop for 'shot', window-relative")
    sp_gui.add_argument("--scale", type=float, default=None, help="Resize factor for 'shot'")
    sp_gui.add_argument("--shot", default=None, help="After the action, screenshot the window here")
    sp_gui.add_argument("--display", default=None, help="X display (default VB_DISPLAY or Virtuoso's)")
    sp_gui.add_argument("-p", "--profile", default=None, help="Connection profile")
    sp_gui.add_argument("--env", default=None, help="Explicit .env file path (highest priority)")

    sp_dismiss_window = subparsers.add_parser(
        "dismiss-window", help="Dismiss one explicit X11 window id")
    sp_dismiss_window.add_argument("window_id", help="X11 window id, e.g. 0x4203583")
    sp_dismiss_window.add_argument(
        "--display", default=None,
        help="Exact X display from inspection; required for inspection-based recovery",
    )
    sp_dismiss_window.add_argument(
        "--pid", type=int, default=None,
        help="Virtuoso process PID from inspection; uses that process's DISPLAY and Xauthority",
    )
    sp_dismiss_window.add_argument(
        "--action",
        default="enter",
        choices=["enter", "escape", "alt-o", "alt-y", "alt-n"],
        help="Key action to send (default: enter)",
    )
    sp_dismiss_window.add_argument("-p", "--profile", default=None,
                                   help="Connection profile")
    sp_dismiss_window.add_argument("--env", default=None,
                                   help="Explicit .env file path (highest priority)")

    sp_bootstrap = subparsers.add_parser(
        "bootstrap",
        help="Opt-in first load of the generated setup into one explicit CIW",
    )
    sp_bootstrap.add_argument(
        "--window",
        required=True,
        help="Explicit CIW window id from `list-windows --top-level`",
    )
    sp_bootstrap.add_argument(
        "--timeout",
        type=int,
        default=12,
        help="Seconds to wait for daemon identity/connectivity (default: 12)",
    )
    sp_bootstrap.add_argument("-p", "--profile", default=None,
                              help="Connection profile")
    sp_bootstrap.add_argument("--env", default=None,
                              help="Explicit .env file path (highest priority)")

    sp_screenshot = subparsers.add_parser(
        "screenshot", help="Take a screenshot of a Virtuoso window")
    sp_screenshot.add_argument(
        "target", nargs="?", default="ciw",
        help="ciw (default), current, a view name (schematic/layout/maestro), or window number")
    sp_screenshot.add_argument("-o", "--output", default=None,
                               help="Output file or directory (default: user artifact screenshots dir)")
    sp_screenshot.add_argument("-p", "--profile", default=None,
                               help="Connection profile")
    sp_screenshot.add_argument("--env", default=None,
                               help="Explicit .env file path (highest priority)")

    sp_skill_find = subparsers.add_parser(
        "skill-find",
        help="Search SKILL API documentation from Cadence .fnd files",
        description=(
            "Queries the Cadence SKILL Finder database (``doc/finder/SKILL/*.fnd``)"
            " on the remote server.  On first run the database is downloaded to the\n"
            "user cache directory under ``skill_finder/<host>``;\n"
            "subsequent runs use the cache without additional network traffic.\n\n"
            "Search modes:\n"
            "  fuzzy   case-insensitive substring match (default)\n"
            "  prefix  name starts with query\n"
            "  suffix  name ends with query\n"
            "  exact   exact name match\n"
            "  regex   Python regular expression match\n\n"
            "Examples:\n"
            "  virtuoso-bridge skill-find dbOpen\n"
            '  virtuoso-bridge skill-find dbOpen --mode prefix\n'
            '  virtuoso-bridge skill-find "^db.*" --mode regex\n'
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sp_skill_find.add_argument("query", nargs="?", default=None,
                          help="Search string or pattern (required unless --json is set)")
    sp_skill_find.add_argument("-m", "--mode", default="fuzzy",
                          choices=["fuzzy", "prefix", "suffix", "exact", "regex"],
                          help="Search mode (default: fuzzy)")
    sp_skill_find.add_argument("-n", "--limit", type=int, default=50,
                          help="Maximum results to return (default: 50)")
    sp_skill_find.add_argument("--include-desc", action="store_true",
                          help="Also search in the description field")
    sp_skill_find.add_argument("--json", action="store_true",
                          help="Output results as JSON")
    sp_skill_find.add_argument("-p", "--profile", default=None,
                          help="Connection profile")
    sp_skill_find.add_argument("--env", default=None,
                          help="Explicit .env file path (highest priority)")

    sp_skill_info = subparsers.add_parser(
        "skill-info",
        help="Get More Info documentation for a SKILL function",
        description=(
            "Retrieves the More Info documentation for a specific SKILL function.\n"
            "The More Info system provides detailed HTML documentation for Cadence\n"
            "SKILL functions, indexed in ``doc/api_more_info/api_more_info.tgf``."
        ),
    )
    sp_skill_info.add_argument("func_name", help="SKILL function name to look up")
    sp_skill_info.add_argument(
        "--json", action="store_true", help="Output results as JSON"
    )
    sp_skill_info.add_argument("-p", "--profile", default=None, help="Connection profile")
    sp_skill_info.add_argument("--env", default=None, help="Explicit .env file path (highest priority)")

    sp_doc_search = subparsers.add_parser(
        "doc-search",
        help="Search installed Cadence documentation",
        description=(
            "Searches Cadence documentation roots, including HTML/text content "
            "and .tgf topic maps. Pass --doc-root for explicit local/offline "
            "search, or omit it to discover docs through the active "
            "Virtuoso Bridge profile."
        ),
    )
    sp_doc_search.add_argument("query", nargs="?", default=None, help="Search query")
    sp_doc_search.add_argument(
        "--doc-root",
        type=Path,
        action="append",
        default=[],
        help=_DOC_ROOT_HELP,
    )
    sp_doc_search.add_argument("--list-roots", action="store_true", help="Print resolved doc roots and exit")
    sp_doc_search.add_argument("-n", "--limit", type=int, default=10, help="Maximum results to return")
    sp_doc_search.add_argument("--json", action="store_true", help="Output results as JSON")
    sp_doc_search.add_argument("--rebuild-index", action="store_true", help="Force rebuilding the local documentation search index")
    sp_doc_search.add_argument("--cache-dir", default=None, help="Override the local docs-search cache directory (default: user cache)")
    sp_doc_search.add_argument("-p", "--profile", default=None, help="Connection profile")
    sp_doc_search.add_argument("--env", default=None, help="Explicit .env file path (highest priority)")

    sp_doc_info = subparsers.add_parser(
        "doc-info",
        help="Report Virtuoso version + documentation structure for doc roots",
        description=(
            "Reports, for each resolved Cadence documentation root: the active "
            "Virtuoso version (parsed from install-root .sdp names or the install "
            "directory name), documentation-set count, SKILL Finder database, "
            "More Info .tgf, and skdfref page style (chapter vs per-function). "
            "Docs differ between Virtuoso versions — run this first so lookups "
            "target the correct tree. Omit --doc-root to discover docs through "
            "the active Virtuoso Bridge profile."
        ),
    )
    sp_doc_info.add_argument(
        "--doc-root",
        type=Path,
        action="append",
        default=[],
        help=_DOC_ROOT_HELP,
    )
    sp_doc_info.add_argument("--json", action="store_true", help="Output results as JSON")
    sp_doc_info.add_argument("-p", "--profile", default=None, help="Connection profile")
    sp_doc_info.add_argument("--env", default=None, help="Explicit .env file path (highest priority)")

    sp_windows = subparsers.add_parser("windows", help="List all open Virtuoso windows")
    sp_windows.add_argument("-p", "--profile", default=None,
                            help="Connection profile")
    sp_windows.add_argument("--env", default=None,
                            help="Explicit .env file path (highest priority)")

    sp_snap = subparsers.add_parser(
        "snapshot",
        help="Brief summary of the focused Virtuoso window "
             "(maestro/schematic/...).  -o ROOT for full disk dump; "
             "--json for full in-memory JSON.")
    sp_snap.add_argument("-o", "--output-root", default=None,
                         help="Full snapshot to disk under this dir "
                              "(slow: includes latest history log + spectre.out tail). "
                              "Without -o, prints a brief summary to stdout.")
    sp_snap.add_argument("--json", action="store_true",
                         help="Print full snapshot dict as JSON to stdout (overrides default brief)")
    sp_snap.add_argument("--history", default=None,
                         help="Pin to a specific maestro history (e.g. Interactive.160). "
                              "Skips the mtime/current-history auto-pick. "
                              "Only meaningful with -o.")
    sp_snap.add_argument("-p", "--profile", default=None,
                         help="Connection profile")
    sp_snap.add_argument("--env", default=None,
                         help="Explicit .env file path (highest priority)")

    sp_visio = subparsers.add_parser(
        "export-visio",
        help="Export a schematic to Microsoft Visio (Windows + pywin32)")
    sp_visio.add_argument("lib", nargs="?", default=None,
                          help="Virtuoso library name")
    sp_visio.add_argument("cell", nargs="?", default=None,
                          help="Virtuoso cell name")
    sp_visio.add_argument("-o", "--output", default=None,
                          help="Output .vsdx/.vsd file path")
    sp_visio.add_argument("--stencil", default=None,
                          help="Visio stencil (.vss/.vssx); defaults to circuit.vss")
    sp_visio.add_argument("--scale", type=float, default=1.0,
                          help="Scale factor applied to Virtuoso coordinates")
    sp_visio.add_argument("--exclude-net", dest="exclude_nets",
                          action="append", default=[],
                          help="Net name to skip while routing (repeatable)")
    sp_visio.add_argument("--exclude-pin", dest="exclude_pins",
                          action="append", default=["B"],
                          help="Pin name to skip while routing (default: B; repeatable)")
    sp_visio.add_argument("--include-body-pins", action="store_true",
                          help="Do not skip MOS body pins")
    sp_visio.add_argument("--hidden", action="store_true",
                          help="Run Visio hidden while exporting")
    sp_visio.add_argument("-p", "--profile", default=None,
                          help="Connection profile")
    sp_visio.add_argument("--env", default=None,
                          help="Explicit .env file path (highest priority)")

    sp_exec = subparsers.add_parser(
        "exec",
        help="Execute a command on the IC server terminal (SSH, Relay, or local)")
    sp_exec.add_argument("cmd", nargs="+",
                         help="Shell command to execute on the IC server")
    sp_exec.add_argument("--cwd", default="",
                         help="Working directory on the IC server")
    sp_exec.add_argument("--cadence", action="store_true",
                         help="Source VB_CADENCE_CSHRC before running the command")
    sp_exec.add_argument("--timeout", type=int, default=60,
                         help="Command timeout in seconds (default 60)")
    sp_exec.add_argument("-p", "--profile", default=None,
                         help="Connection profile")
    sp_exec.add_argument("--env", default=None,
                         help="Explicit .env file path (highest priority)")

    sp_shell = subparsers.add_parser(
        "shell",
        help="Open an interactive remote Linux PTY terminal on the IC server over Relay")
    sp_shell.add_argument("--cwd", default="",
                          help="Initial working directory on the IC server")
    sp_shell.add_argument("--cadence", action="store_true",
                          help="Source Cadence environment on login")
    sp_shell.add_argument("--shell", default="",
                          help="Remote shell binary (default /bin/bash)")
    sp_shell.add_argument("-p", "--profile", default=None,
                          help="Connection profile")
    sp_shell.add_argument("--env", default=None,
                          help="Explicit .env file path (highest priority)")

    sp_devices = subparsers.add_parser(
        "devices",
        help="List online Relay EDA agents (when VB_SSH_BACKEND=relay)")
    sp_devices.add_argument("--json", action="store_true",
                            help="Output JSON")
    sp_devices.add_argument("-p", "--profile", default=None,
                            help="Connection profile")
    sp_devices.add_argument("--env", default=None,
                            help="Explicit .env file path (highest priority)")

    sp_rserver = subparsers.add_parser(
        "relay-server",
        help="Run the built-in HTTPS/WSS Relay Server (run `-- --help` for options)")
    sp_rserver.add_argument("relay_args", nargs=argparse.REMAINDER)

    sp_ragent = subparsers.add_parser(
        "relay-agent",
        help="Run the outbound Relay Agent on an IC server (run `-- --help` for options)")
    sp_ragent.add_argument("relay_args", nargs=argparse.REMAINDER)

    # Every command accepts --verbose after its name too; SUPPRESS keeps a
    # subcommand's default from overwriting a top-level --verbose.
    verbose_help = "Print each SSH/scp command on stderr (also VB_VERBOSE=1)"
    parser.add_argument("-v", "--verbose", action="store_true", help=verbose_help)
    pending = list(subparsers.choices.values())
    seen: set[int] = set()
    while pending:
        sub = pending.pop()
        if id(sub) in seen:
            continue
        seen.add(id(sub))
        sub.add_argument("-v", "--verbose", action="store_true", default=argparse.SUPPRESS, help=verbose_help)
        for action in sub._actions:
            if isinstance(action, argparse._SubParsersAction):
                pending.extend(action.choices.values())
    return parser


def _make_stdio_safe() -> None:
    # Window/cell names may contain non-ASCII chars (e.g. '®' in Cadence
    # titles). On hosts whose locale is GBK / cp1252 / etc., the default
    # stdout encoding cannot represent them and print() raises
    # UnicodeEncodeError. Force UTF-8 (every modern terminal renders it
    # regardless of LANG) and keep errors='replace' as a last-resort
    # safety net.
    import sys
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    _make_stdio_safe()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _run_command(parser, args)
    except KeyboardInterrupt:
        print("ERROR: interrupted", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - one line for the user, traceback in the log
        return _report_command_error(exc)


def _report_command_error(exc: Exception) -> int:
    """Print a failed command's error as one line; log its traceback."""
    import logging
    import traceback

    from virtuoso_bridge.runtime_paths import command_log_file
    from virtuoso_bridge.transport.ssh import _setup_command_log

    message = str(exc).strip() or type(exc).__name__
    where = ""
    _setup_command_log()
    if any(getattr(h, "_vb_cmd_log", False) for h in logging.getLogger("virtuoso_bridge").handlers):
        logging.getLogger(__name__).debug("command failed\n%s", traceback.format_exc())
        where = f" (traceback in {command_log_file()})"
    print(f"ERROR: {message}{where}", file=sys.stderr)
    return 1


def _run_command(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    _CLI_PROFILE[0] = None
    selected_port = getattr(args, "port", None) if args.command in ("start", "status", "stop") else None
    if selected_port is not None and not 1 <= selected_port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if getattr(args, "verbose", False):
        os.environ["VB_VERBOSE"] = "1"
    if args.command == "install-daemon":
        from virtuoso_bridge.daemon_setup import cli_install_daemon
        return cli_install_daemon(args.destination, args.python, args.scratch_root)
    if args.command == "mcp":
        from virtuoso_bridge.mcp_server import main as serve_mcp
        serve_mcp()
        return 0
    if args.command == "relay-server":
        from virtuoso_bridge.transport.relay_server import main as run_relay_server
        r_args = list(getattr(args, "relay_args", []) or [])
        if r_args and r_args[0] == "--":
            r_args = r_args[1:]
        return int(run_relay_server(r_args))
    if args.command == "relay-agent":
        from virtuoso_bridge.transport.relay_agent import main as run_relay_agent
        r_args = list(getattr(args, "relay_args", []) or [])
        if r_args and r_args[0] == "--":
            r_args = r_args[1:]
        return int(run_relay_agent(r_args))
    if args.command == "sos" and getattr(args, "json", False):
        import sys
        from contextlib import redirect_stdout

        with redirect_stdout(sys.stderr):
            set_runtime_env_file(getattr(args, "env", None))
    else:
        set_runtime_env_file(getattr(args, "env", None))
    if getattr(args, "bind_venv", False):
        profile_arg = getattr(args, "profile", None)
        if not profile_arg:
            parser.error("--bind-venv requires -p/--profile")
        from virtuoso_bridge.profile import bind_venv_profile
        try:
            bind_venv_profile(profile_arg)
        except Exception as exc:
            parser.error(str(exc))
    from virtuoso_bridge.profile import resolve_profile
    profile = resolve_profile(getattr(args, "profile", None))
    if profile is not None:
        _CLI_PROFILE[0] = profile
    dispatch = {
        "init": lambda: cli_init(
            remote=getattr(args, "remote", None),
            jump=getattr(args, "jump", None),
            force=getattr(args, "force", False),
        ),
        "profile": lambda: cli_profile(
            action=getattr(args, "profile_action"),
            profile=getattr(args, "profile", None),
            json_output=getattr(args, "json", False),
        ),
        "start": lambda: (
            cli_start(selected_port, replace_setup=True)
            if getattr(args, "replace_setup", False) else cli_start(selected_port)
        ),
        "stop": lambda: cli_stop(selected_port),
        "restart": cli_restart,
        "status": lambda: (
            cli_status(selected_port, inspect_state=True)
            if getattr(args, "inspect_state", False) else cli_status(selected_port)
        ),
        "sessions": lambda: cli_sessions(getattr(args, "json", False)),
        "doctor": lambda: cli_doctor(json_output=getattr(args, "json", False)),
        "license": cli_license,
        "sos": lambda: cli_sos(
            action=getattr(args, "sos_action"),
            lib=getattr(args, "lib"),
            cell=getattr(args, "cell"),
            view=getattr(args, "view"),
            message=getattr(args, "message", None),
            dry_run=getattr(args, "dry_run", False),
            timeout=getattr(args, "timeout", 60),
            soscmd=getattr(args, "soscmd", None),
            receipt=getattr(args, "receipt", None),
            json_output=getattr(args, "json", False),
            yes=getattr(args, "yes", False),
            force_cadence_disconnect=getattr(args, "force_cadence_disconnect", False),
        ),
        "load": lambda: cli_load(
            file=getattr(args, "file"),
            timeout=getattr(args, "timeout", 60),
            quiet=getattr(args, "quiet", False),
        ),
        "eval": lambda: cli_eval(
            skill=getattr(args, "skill", None),
            stdin=getattr(args, "stdin", False),
            timeout=getattr(args, "timeout", 60),
            quiet=getattr(args, "quiet", False),
        ),
        "dismiss-dialog": lambda: cli_dismiss_dialog(legacy_bulk=getattr(args, "legacy_bulk", False)),
        "inspect-dialogs": lambda: cli_inspect_dialogs(
            pid=args.pid, display=args.display, ciw_window=args.ciw_window,
            timeout=args.timeout, json_output=getattr(args, "json", False),
        ),
        "gui": lambda: cli_gui(
            action=args.action, window=args.window, at=args.at, text=args.text,
            keys=args.keys, geometry=args.geometry, count=args.count,
            output=args.output, region=args.region, scale=args.scale,
            shot=args.shot, display=args.display,
        ),
        "list-windows": lambda: cli_list_windows(
            json_output=getattr(args, "json", False),
            top_level=getattr(args, "top_level", False),
        ),
        "dismiss-window": lambda: cli_dismiss_window(
            window_id=getattr(args, "window_id"),
            action=getattr(args, "action", "enter"),
            display=getattr(args, "display", None),
            pid=getattr(args, "pid", None),
        ),
        "bootstrap": lambda: cli_bootstrap(
            window_id=getattr(args, "window"),
            timeout=getattr(args, "timeout", 12),
        ),
        "screenshot": cli_screenshot,
        "windows": cli_windows,
        "snapshot": cli_snapshot,
        "export-visio": cli_export_visio,
        "skill-find": lambda: cli_find(
            query=getattr(args, "query", None),
            mode=getattr(args, "mode", "fuzzy"),
            limit=getattr(args, "limit", 50),
            include_desc=getattr(args, "include_desc", False),
            json_output=getattr(args, "json", False),
        ),
        "skill-info": lambda: cli_skill_info(
            func_name=getattr(args, "func_name", None) or "",
            json_output=getattr(args, "json", False),
        ),
        "doc-search": lambda: cli_doc_search(
            query=getattr(args, "query", None),
            doc_roots=getattr(args, "doc_root", []),
            limit=getattr(args, "limit", 10),
            list_roots=getattr(args, "list_roots", False),
            json_output=getattr(args, "json", False),
            rebuild_index=getattr(args, "rebuild_index", False),
            cache_dir=getattr(args, "cache_dir", None),
        ),
        "doc-info": lambda: cli_doc_info(
            doc_roots=getattr(args, "doc_root", []),
            json_output=getattr(args, "json", False),
        ),
        "exec": lambda: cli_exec(
            cmd=" ".join(getattr(args, "cmd", []) or []).strip(),
            cwd=getattr(args, "cwd", ""),
            cadence=getattr(args, "cadence", False),
            timeout=getattr(args, "timeout", 60),
        ),
        "shell": lambda: cli_shell(
            cwd=getattr(args, "cwd", ""),
            cadence=getattr(args, "cadence", False),
            shell=getattr(args, "shell", ""),
        ),
        "devices": lambda: cli_devices(
            json_output=getattr(args, "json", False),
        ),
    }
    screenshot_target = getattr(args, "target", None)
    if screenshot_target is not None:
        _SCREENSHOT_TARGET[0] = screenshot_target
    screenshot_output = getattr(args, "output", None)
    if screenshot_output is not None:
        _SCREENSHOT_OUTPUT[0] = screenshot_output
    if args.command == "snapshot":
        for k in _SNAPSHOT_OPTS:
            v = getattr(args, k, None)
            if v is not None:
                _SNAPSHOT_OPTS[k] = v
    if args.command == "export-visio":
        for k in _EXPORT_VISIO_OPTS:
            v = getattr(args, k, None)
            if v is not None:
                _EXPORT_VISIO_OPTS[k] = v
    return dispatch[args.command]()


# Global profile for CLI commands (avoids changing all function signatures)
_CLI_PROFILE: list[str | None] = [None]
_SCREENSHOT_OUTPUT: list[str | None] = [None]


def _get_cli_profile() -> str | None:
    return _CLI_PROFILE[0]


if __name__ == "__main__":
    sys.exit(main())
