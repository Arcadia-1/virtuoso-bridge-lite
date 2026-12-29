# Relay Mode (`VB_SSH_BACKEND=relay`) — Zero-SSH Public Relay Transport

Relay Mode adds a 100% self-contained, zero-dependency transport backend (**`relay`**) alongside `openssh` and `paramiko` inside `virtuoso-bridge-lite`.

When `VB_SSH_BACKEND=relay` (or `VB_RELAY_URL` is configured), **all `virtuoso-bridge-lite` features** — CLI (`start`, `stop`, `status`, `sessions`, `doctor`, `license`, `eval`, `load`, `windows`, `screenshot`, `snapshot`, `sos`, `skill-find`, `doc-search`, `mcp`), Python API (`VirtuosoClient.from_env()`, `SpectreSimulator.from_env()`, `LibraryOps`, `SchematicOps`, `SymbolOps`, `LayoutOps`, `MaestroOps`, `SOSOps`, `DialogOps`), and authorized IC server terminal access (`exec`, `shell`, `devices`, MCP `terminal_exec`) — operate over a public HTTPS/WSS Relay with:

- **No SSH service required** on the target Linux IC server
- **No public IP or inbound firewall ports** on the target Linux IC server
- **No root privilege or system package installation** on the target Linux IC server
- **CentOS 7.9+ / Python 2.7.5 & Python 3.6–3.13** compatibility (pure Python standard library)

---

## Architecture

```text
Local AI Agent (Antigravity / Codex / Claude Code) / CLI / Python SDK / MCP
  ↕  HTTPS + WSS over TLS 1.2/1.3 (SHA-256 cert pinning + separate client/worker Bearer tokens)
Public Server: `virtuoso-bridge relay-server` (`relay_server.py`, TCP 443, Python 3.6+)
  ↕  Outbound-only persistent WSS from IC server (10s heartbeat, 60s watchdog, auto-reconnect)
Linux IC Server (CentOS 7+ / RHEL / Rocky): single-file `relay_agent.py` (Python 2.7.5 or 3.6+)
  ↕  Localhost Cadence Virtuoso RAMIC Daemon (127.0.0.1:65432) + Spectre + Linux PTY + Workspace FS
Cadence Virtuoso (Headed GUI or Headless) & Spectre
```

All components ship inside `virtuoso-bridge-lite` with zero third-party dependencies:

- **Public Relay Server**: `src/virtuoso_bridge/transport/relay_server.py` (`virtuoso-bridge relay-server`)
- **Outbound IC Server Agent**: `src/virtuoso_bridge/transport/relay_agent.py` (`virtuoso-bridge relay-agent`, runnable standalone as a single file on stock CentOS 7 Python 2.7.5)
- **Client Backend + Pure-Python WSS Tunnel + Pure-Python PTY**: `src/virtuoso_bridge/transport/relay_backend.py`
- **Production Lifecycle Scripts**: `scripts/relay/` (`start_agent.sh`, `stop_agent.sh`, `restart_agent.sh`, `start_virtuoso.sh`, `stop_virtuoso.sh`, `agent.json.example`, `virtuoso-bridge-relay.service.example`)
- **Agent Skill**: `skills/virtuoso-relay/SKILL.md`

---

## Step 1: Deploy the Public Relay Server (Python 3.6+)

On any Linux/Windows host with a public IP and TCP 443 open (e.g., 1–2 vCPU cloud VM):

```bash
mkdir -p /opt/virtuoso-bridge-lite-relay/app
cp src/virtuoso_bridge/transport/relay_server.py /opt/virtuoso-bridge-lite-relay/app/

# Generate relay.json, random client/worker Bearer tokens, and self-signed ECDSA P-256 TLS cert
python3 /opt/virtuoso-bridge-lite-relay/app/relay_server.py \
  --init-config /opt/virtuoso-bridge-lite-relay/relay.json \
  --listen 0.0.0.0:443 \
  --tls-hosts <YOUR_PUBLIC_IP_OR_DOMAIN>
```

Record the printed `client_token`, `worker_token`, and `tls_fingerprint` (`sha256:...`).

### Run persistently with `systemd` (recommended)

Copy `scripts/relay/virtuoso-bridge-relay.service.example` to `/etc/systemd/system/virtuoso-bridge-relay.service`, then enable and verify:

```bash
systemctl daemon-reload
systemctl enable --now virtuoso-bridge-relay.service
curl -sk https://<YOUR_PUBLIC_IP>:443/health
# Expected: {"ok": true, "relay_id": "virtuoso-bridge-relay-01", "version": "0.2.0"}
```

---

## Step 2: Deploy the Outbound Agent on the Linux IC Server (CentOS 7+, Non-Root)

On the restricted Linux EDA server (works with stock CentOS 7 `/bin/python` 2.7.5 or Python 3.6+ — no root, no `pip`, no `venv` required):

1. Copy the single file `src/virtuoso_bridge/transport/relay_agent.py` and helper scripts from `scripts/relay/` into `~/.virtuoso-bridge/relay/`:

   ```bash
   mkdir -p ~/.virtuoso-bridge/relay
   chmod 755 ~/.virtuoso-bridge/relay/*.sh ~/.virtuoso-bridge/relay/relay_agent.py
   ```

2. Create `~/.virtuoso-bridge/relay/agent.json` from `scripts/relay/agent.json.example` and lock permissions (`chmod 600`):

   ```json
   {
     "relay_url": "https://<YOUR_PUBLIC_IP>:443",
     "worker_token": "<WORKER_TOKEN>",
     "device_id": "ic-server-01",
     "tags": ["centos7", "eda"],
     "tls_fingerprint": "sha256:<RELAY_CERT_SHA256_HEX>",
     "default_virtuoso_port": 65432,
     "cadence_cshrc": "/path/to/cadence-env.sh",
     "cadence_env_shell": "sh",
     "spectre_bin": "/path/to/spectre",
     "workspace_roots": ["/home/<ic_user>", "/tmp"],
     "allow_terminal": true,
     "heartbeat_sec": 10
   }
   ```

   > Tip: `relay_agent.py` accepts either `"worker_token"` or `"token"` in `agent.json`, and automatically loads `~/.virtuoso-bridge/relay/agent.json` when launched without `--config`.

3. Start the agent and install a non-root `crontab` watchdog (auto-starts on reboot and self-heals within 5 minutes):

   ```bash
   ~/.virtuoso-bridge/relay/start_agent.sh
   tail -n 20 ~/.virtuoso-bridge/relay/agent.log
   # Expected: registered with relay: {"device_id": "ic-server-01", "ok": true, ...}

   (crontab -l 2>/dev/null | grep -v 'virtuoso-bridge/relay/start_agent.sh' || true; \
     echo '@reboot ~/.virtuoso-bridge/relay/start_agent.sh >/dev/null 2>&1'; \
     echo '*/5 * * * * ~/.virtuoso-bridge/relay/start_agent.sh >/dev/null 2>&1') | crontab -
   ```

### Optional: Headed GUI / Headless Multi-PDK Virtuoso Launcher (`scripts/relay/start_virtuoso.sh`)

When `VB_REMOTE_SCRATCH_ROOT` is set to a persistent home directory (e.g., `/home/<ic_user>/.virtuoso-bridge`), `virtuoso_setup.il` persists across `/tmp` cleanups and `start_virtuoso.sh` can launch or hot-switch Virtuoso across PDKs:

```bash
~/.virtuoso-bridge/relay/start_virtuoso.sh --list                  # List PDK dirs under ~/work
~/.virtuoso-bridge/relay/start_virtuoso.sh --pdk <pdk_name>        # Default: headed GUI on active Xvnc/X11
~/.virtuoso-bridge/relay/start_virtuoso.sh --headless --pdk <pdk>  # Force headless (-nograph)
~/.virtuoso-bridge/relay/stop_virtuoso.sh                          # Stop managed Virtuoso
```

- Automatically detects the user's running `Xvnc`/`gnome-session`/`Xorg` `DISPLAY` and `XAUTHORITY` so AI and engineer collaborate on the same GUI screen; falls back to `-nograph` only if no X11 socket exists.
- Automatically sources `$WORKDIR/bashrc` for the selected PDK and uses strict TCP `LISTEN` (`0A`) port checks to avoid `TIME_WAIT` false positives during PDK hot-switches.

---

## Step 3: Configure the Local Client (`.env` & MCP)

Create an isolated profile such as `~/.virtuoso-bridge/relay-lab.env` (never overwriting your local `~/.virtuoso-bridge/.env`):

```dotenv
VB_SSH_BACKEND=relay
VB_RELAY_URL=https://<YOUR_PUBLIC_IP>:443
VB_RELAY_TOKEN=<CLIENT_TOKEN>
VB_RELAY_TLS_FINGERPRINT=sha256:<RELAY_CERT_SHA256_HEX>
VB_RELAY_DEVICE=ic-server-01

VB_REMOTE_USER=<ic_username>
VB_REMOTE_SCRATCH_ROOT=/home/<ic_username>/.virtuoso-bridge
VB_REMOTE_PORT=65432
VB_LOCAL_PORT=16560
VB_SPECTRE_BIN=/path/to/spectre
VB_CADENCE_CSHRC=/path/to/spectre-env.sh
VB_CADENCE_ENV_SHELL=sh
# Recommended for MCP servers: keeps screenshots under VB_WORK_DIR/shots (instead of
# the IDE install dir) and authorizes your local workspaces for upload_file/download_file.
VB_WORK_DIR=/path/to/local/virtuoso-bridge/work
VB_SAFE_ROOTS=/path/to/your/project/workspace
```

### Registering as an MCP Server (Antigravity / Codex / Claude Desktop)

Set `VB_ENV_FILE` in the MCP server's `env` block (`resolve_env_path()` honors `VB_ENV_FILE` automatically):

```json
{
  "mcpServers": {
    "virtuoso-relay": {
      "command": "python",
      "args": ["-m", "virtuoso_bridge.mcp_server"],
      "env": {
        "VB_ENV_FILE": "/path/to/relay-lab.env"
      }
    }
  }
}
```

The MCP server exposes all 26 upstream Virtuoso/Spectre/Maestro/PDK/Docs tools plus `terminal_exec`, `download_file`, and `upload_file` (29 tools total). When `VB_WORK_DIR` is set, `screenshot` saves PNGs under `VB_WORK_DIR/shots` by default.

---

## Step 4: Daily Usage (CLI, IC Terminal, Python SDK)

```bash
ENV_FILE=~/.virtuoso-bridge/relay-lab.env

virtuoso-bridge devices --env "$ENV_FILE"
virtuoso-bridge start   --env "$ENV_FILE"
virtuoso-bridge status  --env "$ENV_FILE"
virtuoso-bridge doctor  --env "$ENV_FILE"
virtuoso-bridge eval    --env "$ENV_FILE" "1+2"
virtuoso-bridge windows --env "$ENV_FILE"

# Run commands or open an interactive Linux PTY on the IC server (zero SSH)
virtuoso-bridge exec  --env "$ENV_FILE" "whoami && uname -a"
virtuoso-bridge exec  --env "$ENV_FILE" --cadence "spectre -W"
virtuoso-bridge shell --env "$ENV_FILE" --cadence

virtuoso-bridge stop  --env "$ENV_FILE"
```

### Python SDK (100% Upstream-Compatible)

```python
import os
from virtuoso_bridge.env import set_runtime_env_file
from virtuoso_bridge import VirtuosoClient, SpectreSimulator

os.environ["VB_ENV_FILE"] = "/path/to/relay-lab.env"
set_runtime_env_file("/path/to/relay-lab.env")

with VirtuosoClient.from_env(timeout=30) as vc:
    print(vc.execute_skill("(getVersion)").output)
    print(vc.library.list())
    print(vc.run_shell_command("hostname && whoami").output)

sim = SpectreSimulator.from_env(timeout=120)
print(sim.check_license())
res = sim.run_simulation("tb_ac.scs", {})
```

---

## Security Model

- **Split tokens**: `client_token` (local workstation) and `worker_token` (IC server) are distinct random Bearer tokens verified with constant-time comparison (`hmac.compare_digest`).
- **Certificate pinning**: Both client and agent verify the Relay server's leaf certificate SHA-256 fingerprint (`tls_fingerprint`) even when using self-signed certificates.
- **Loopback-only stream forwarding**: `relay_agent.py` only opens TCP stream tunnels to `127.0.0.1` / `localhost` / `::1` (Virtuoso RAMIC daemon).
- **Workspace sandboxing**: File RPCs (`fs.*`) enforce `os.path.realpath` containment within `workspace_roots`; `allow_terminal` can be set to `false` for Virtuoso/Spectre-only deployments.
- **No secrets in git**: Never commit `.env`, `agent.json`, `relay.json`, private keys, or real public server IPs.

---

## Troubleshooting

| Symptom | Cause & Fix |
| --- | --- |
| `ERROR: --relay-url and --token (or --config) are required.` | `agent.json` is missing `relay_url` or `worker_token` (or `token`). Verify `agent.json` fields and `chmod 600`. |
| `AuthError: daemon_instance mismatch` | Remote Virtuoso restarted with a new PID (e.g., after switching PDK). Run `virtuoso-bridge status` (or MCP `status` tool) once to re-bind to the new PID. |
| `Connection refused to 127.0.0.1:<local_port>` | Local Relay tunnel is not running. Run `virtuoso-bridge start --env <file>` (or MCP `startup`). |
| `device '<id>' is offline` | Remote `relay_agent.py` stopped or cannot reach TCP 443. Check `~/.virtuoso-bridge/relay/agent.log` and `curl -sk https://<relay>:443/health`. |
| `TLS fingerprint mismatch` | Relay certificate changed. Update `VB_RELAY_TLS_FINGERPRINT` in `.env` and `tls_fingerprint` in `agent.json`. |
