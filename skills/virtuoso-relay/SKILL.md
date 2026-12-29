---
name: virtuoso-relay
description: "Operate remote Cadence Virtuoso, ADE Maestro, Spectre, and an authorized IC Linux server terminal over a public HTTPS/WSS Relay (`VB_SSH_BACKEND=relay`) with zero SSH, zero public IP, zero inbound ports, and zero root privilege on the EDA server."
---

# Virtuoso Bridge Lite — Relay Mode (`virtuoso-relay`)

Use Relay Mode when the target Linux IC server (e.g., CentOS 7.9+, RHEL, Rocky) has **no SSH access, no public IP, no inbound firewall ports, and no root privilege**, yet can make outbound HTTPS/WSS connections on TCP 443 to a Relay host you control.

> **Isolation guarantee:** Keep remote Relay profiles in dedicated `.env` files (e.g., `~/.virtuoso-bridge/relay-lab.env`) and pass `--env` or `VB_ENV_FILE` so your existing local/SSH `~/.virtuoso-bridge/.env` stays untouched.

## Architecture (Pure Python Standard Library)

```text
Local AI Agent (MCP / CLI / Python SDK)
  ↕  VB_SSH_BACKEND=relay (pure-Python WSS tunnel + PTY)
Public Relay Server (`virtuoso-bridge relay-server`, TCP 443, TLS + SHA-256 cert pinning)
  ↕  Outbound-only persistent WSS from IC server (10s heartbeat, auto-reconnect)
IC Linux Server (`relay_agent.py`, single file, Python 2.7.5 & 3.6–3.13)
  ↕  Localhost Virtuoso RAMIC Daemon (127.0.0.1:65432) + Spectre + Linux PTY
Cadence Virtuoso (Headed GUI or Headless) & Spectre
```

## Quick Start for Fresh Agent Sessions

1. **Verify connection via MCP** (when configured with `VB_ENV_FILE`):
   - Call `status` to confirm tunnel, Virtuoso PID, and Spectre availability.
   - If the local Relay tunnel is down (`Connection refused`), call `startup` once, then `status`.
   - If Virtuoso restarted on the IC server (e.g., after switching PDK) and returns `AuthError: daemon_instance mismatch`, call `status` once to re-bind to the new Virtuoso PID.
2. **Manage the remote IC server without SSH**:
   - Use MCP `terminal_exec(command=..., cwd=..., timeout=...)` or CLI `virtuoso-bridge exec --env <profile.env> "..."`.
   - For jobs longer than ~2 minutes (MCP clients often enforce a ~180 s hard timeout per synchronous tool call), launch detached (`nohup ... > run.log 2>&1 < /dev/null & echo $!`) and poll PID/logs with short `terminal_exec` calls.
   - Prefer multi-line heredocs (`python3 - <<'PY' ... PY`) over one-line `python3 -c "..."` on servers where `python3` may be an EDA vendor shell wrapper.
   - For an interactive terminal, use `virtuoso-bridge shell --env <profile.env>`.
   - To launch or switch PDK in Virtuoso remotely (default headed GUI on active X11/Xvnc desktop, auto-fallback to headless):
     `~/.virtuoso-bridge/relay/start_virtuoso.sh --pdk <pdk_dir_name>` (or `--headless`), then call `status`.
3. **29 MCP Tools Available**:
   - Lifecycle, Terminal & File Transfer: `startup`, `status`, `terminal_exec`, `download_file`, `upload_file`
   - SKILL & Libraries: `evaluate`, `load_file`, `list_libraries`, `list_cells`
   - Schematic: `new_schematic`, `add_part`, `add_wire`, `add_pin`, `build_schematic`, `check_schematic`, `screenshot`
   - Spectre & Maestro: `simulate`, `simulate_many`, `read_waveform`, `check_netlist`, `run_test`, `test_results`, `capture_session`
   - PDK & Docs: `list_pdk`, `describe_pdk`, `search_pdk`, `lookup_skill`, `describe_skill`, `search_docs`

> Set `VB_WORK_DIR` and `VB_SAFE_ROOTS` in your Relay `.env` profile so `screenshot` writes to `VB_WORK_DIR/shots` by default and `download_file` / `upload_file` / `simulate` / `load_file` can access your project workspace cleanly.

## CLI & Python SDK Reference

```bash
virtuoso-bridge devices --env <profile.env>
virtuoso-bridge start   --env <profile.env>
virtuoso-bridge status  --env <profile.env>
virtuoso-bridge eval    --env <profile.env> "1+2"
virtuoso-bridge exec    --env <profile.env> --cadence "spectre -W"
virtuoso-bridge shell   --env <profile.env>
virtuoso-bridge stop    --env <profile.env>
```

```python
import os
from virtuoso_bridge.env import set_runtime_env_file
from virtuoso_bridge import VirtuosoClient, SpectreSimulator

os.environ["VB_ENV_FILE"] = "/path/to/profile.env"
set_runtime_env_file("/path/to/profile.env")

with VirtuosoClient.from_env(timeout=30) as vc:
    print(vc.execute_skill("(getVersion)").output)
    print(vc.library.list())
    print(vc.run_shell_command("hostname && uname -a").output)

sim = SpectreSimulator.from_env(timeout=120)
res = sim.run_simulation("tb.scs", {})
```

See `docs/relay-mode.md` and `scripts/relay/` for full Public Relay, CentOS 7 IC Server, crontab watchdog, and MCP deployment instructions.
