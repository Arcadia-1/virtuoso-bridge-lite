# Connecting for live EDA work

Read this for first connection, a changed target or a connection failure.
Use the existing environment when it is already working. Documentation edits
and offline tests do not require this procedure.

## One-host Lite setup

Use `uv` and a project virtual environment; from a repository checkout:

```bash
uv venv .venv
uv pip install --python .venv/bin/python -e .
```

On Windows use the venv's `Scripts/python.exe`. Run commands with the venv's
interpreter/console scripts, or activate it. Avoid global Python installation.

For a requested environment rebuild, inventory this repository's actual venvs
and editable package targets first. Preserve the original Python version,
back up each selected venv, and retain any `.virtuoso-bridge-profile` binding.
Recreate from `pyproject.toml` with `uv sync` (`--extra dev` for development/tests)
rather than copying old site-packages. Verify the imported package path/version,
CLI entrypoint and dependency consistency afterward. A documentation update or
venv rebuild does not reload a daemon already running inside Virtuoso.

Reuse existing configuration. The CLI's `--env FILE` takes priority; otherwise
it searches parent directories for a bridge `.env`, then the user-level
`~/.virtuoso-bridge/.env`. A `.env` taken from above the working directory is
named once per process (the CLI's `using .env:` line, a log warning from
Python); pin one with `--env FILE` or `set_runtime_env_file()` when projects
are nested. Initialize only when configuration is absent, using the user's
actual SSH target and optional jump:

```bash
virtuoso-bridge init user@compute-host -J user@jump-host
```

For ordinary remote use, `VB_REMOTE_HOST` is where the bridge daemon runs,
not merely the bastion; `VB_JUMP_HOST` is the SSH route. SSH must work without
an interactive password prompt. Read the lab's csh/tcsh guidance before writing
site-specific remote shell commands.

For SKILL execution, confirm the intended Virtuoso process is running, then
start only the requested bridge:

```bash
virtuoso-bridge start
virtuoso-bridge status
```

If the daemon is not loaded, have the user paste the exact generated
`load("...")` line into that CIW. Optional X11 bootstrap requires an explicitly
selected CIW and user authorization; check command availability before using it.
Do not reload/stop a busy shared daemon just to switch profiles.

Commands no longer echo each SSH/scp call; add `--verbose` (or set
`VB_VERBOSE=1`) to see them while diagnosing a connection. They are always
recorded in the command log.

Verify SKILL with a harmless expression on the confirmed endpoint:

```bash
virtuoso-bridge eval '1+2'
```

Each client authenticates to the daemon with the token stored on the daemon
host. To spare an SSH round trip per command, the client keeps a copy and the
last verified daemon identity in `~/.virtuoso-bridge/remote_daemons/`
(owner-only files). A cached token the daemon rejects is fetched again over
SSH, and a restarted daemon is verified again; deleting that directory only
costs the next command those round trips.

Local use sets `VB_REMOTE_HOST=localhost`; `start` skips SSH and prints the
local setup path. Spectre-only work needs the simulator and its environment,
not a Virtuoso process or a loaded SKILL daemon. Validate only the service
the task needs; an unrelated degraded service is not a blocker.

## Cadence environment on the remote host

Spectre runs, `license`, `skill-find` and `doc-search` start tools through a
plain SSH shell, which skips the lab's interactive startup. `virtuoso-bridge
status` shows whether Spectre is found. Pick what matches how the site starts
Cadence; existing settings keep working:

- `spectre` already on the login `PATH`: nothing to set.
- A setup script the lab sources: `VB_CADENCE_CSHRC=/path/to/cadence.cshrc`
  (csh, the default).
- A POSIX sh script, for example one that runs `module load <cadence>`:
  `VB_CADENCE_CSHRC=/path/to/cadence.sh` and `VB_CADENCE_ENV_SHELL=sh`.
- Tools started only through a site wrapper command (`<ic-wrapper> spectre`):
  `VB_SPECTRE_BIN=<ic-wrapper> spectre` serves Spectre only. To also serve
  `license` and the documentation commands, take the wrapper's environment
  in an sh script and select it as above:

  ```sh
  # cadence-env.sh (VB_CADENCE_CSHRC=/path/to/cadence-env.sh, VB_CADENCE_ENV_SHELL=sh)
  eval "$(<ic-wrapper> sh -c 'export -p')"
  ```

Use the setup or wrapper of the IC version the CIW runs, and update it when
that version changes. Hosts or versions with different setups use profile
suffixes such as `VB_CADENCE_CSHRC_worker`.

## Read-only setup check

When a setup misbehaves in a way `status` does not explain, or before handing
a host to automation, run the doctor. It checks one profile per run; select it
with `-p`/`--env` as for `status`:

```bash
virtuoso-bridge doctor
virtuoso-bridge doctor --json   # [{"name", "status", "detail", "fix"}, ...]
```

Each check prints `OK`, `WARN`, `FAIL` or `SKIP` with a one-line reason and,
for WARN/FAIL, a fix; the exit status is 1 only when a check FAILs. It checks
the loaded `.env`, profile and target; the tunnel, signed daemon handshake,
daemon owner and IPC lane; a daemon listening beyond 127.0.0.1
(`VB_DAEMON_LISTEN_ALL`); that the remote deploy directories are yours, mode
0700 and free of symlinks; open dialogs (X11, out of band) and PDK first-use
forms; `<X>_UseNextLicense` values other than `"always"`, whose "Next License"
prompt blocks the CIW on the first schematic, layout or ADE edit (the names
come from the running installation's `tools/dfII/etc/tools/license/.cdsenv`,
VSEL, VLSL, VLSXL, VLSAdvOpt, VIVA, ADEL, ADEXL, ADE and Explorer in IC 6.1.8;
all default to `"prompt"`); Spectre; and the documentation that
`skill-find`/`doc-search` would use.

The doctor changes nothing: it never starts, stops, restarts or deploys, writes
no file on the remote host, sends only read-only SKILL (no `envSetVal`) and
dismisses no dialog; apply its fixes yourself. It sends no SKILL while the
daemon's lane is busy or a dialog blocks the CIW. Without a running tunnel or
daemon, the checks that need one report SKIP, while the scratch directory,
Spectre and documentation are still checked over SSH. A PDK's first-use form
otherwise blocks the first bridge request that touches its technology; see
[headless Virtuoso](#headless-virtuoso) for loading it up front.

## Headless Virtuoso

A `virtuoso -nograph` session serves `eval`, `load`, schematic and layout edits,
netlisting and GDS export without a display. Start one of your own instead of
sharing a CIW someone is working in. Windows, screenshots, forms and Maestro GUI
sessions still need a display, e.g. `xvfb-run`.

Run `virtuoso-bridge start` first; it prints the `load(...)` line. Then, in
`sh` or `bash` on the Virtuoso host, from the folder with the project's `cds.lib`:

```sh
echo 'load("/path/printed/by/start/virtuoso_setup.il")' > startup.il
mkfifo stdin.fifo
nohup virtuoso -nograph -log session.log -restore startup.il <> stdin.fifo > stdout.log 2>&1 &
```

- `<> stdin.fifo` keeps standard input open. With `/dev/null`, a startup script
  that fails leaves Virtuoso at a prompt that has already reached end-of-file: it
  neither exits nor answers.
- Load the bridge first in `startup.il`. An error stops the rest of that file,
  and with the bridge loaded you can run the remaining setup through it and see
  what failed.
- `.cdsinit` still runs. If it loads a bridge as well, add `-nocdsinit`.
- Start-up takes from twenty seconds to a few minutes. Keep the session and reuse
  it rather than starting one per script; `virtuoso-bridge status` reports when it
  is ready.
- Load a PDK's technology before using it, so that a first-use form cannot block
  a request: `virtuoso-bridge eval 'techGetTechFile(ddGetObj("<pdkLib>"))'`.

Save your work, then stop the session. The timer lets the request return before
Virtuoso exits, and the daemon stops with it:

```bash
virtuoso-bridge eval 'hiRegTimer("exit()" 10)'
```

## Existing configuration under an isolated agent home

If an agent redirects `HOME`, select the existing file by an accessible absolute
path; keep the sandbox's home unchanged. No config migration or `init` is needed:

```bash
virtuoso-bridge status --env /allowed/bridge.env
```

Pass `--env` on each CLI invocation. For Python, select it before creating clients:

```python
from virtuoso_bridge.env import set_runtime_env_file
from virtuoso_bridge import VirtuosoClient

set_runtime_env_file("/allowed/bridge.env")
client = VirtuosoClient.from_env()
```

This selects bridge configuration only; it neither grants filesystem permission
nor relocates SSH credentials or runtime files. Grant the agent access only to
the files it needs, rather than exposing or copying the entire real home:

- SSH: `VB_SSH_CONFIG=/allowed/ssh_config` selects the SSH config. Use accessible
  absolute `IdentityFile` and `UserKnownHostsFile` paths (and ensure any jump-host
  credentials or SSH agent socket are accessible). Keep host-key checking enabled.
  `~` expansion depends on the backend and environment; it is not the original home.
- Tunnel state/logs/cache: leave them in the agent's writable runtime directories.
  `VB_STATE_DIR`, `VB_LOG_DIR` and `VB_CACHE_DIR` are optional overrides for those
  paths. Reusing an existing tunnel's state requires the same local process context
  and accessible state directory; the `.env` alone does not attach to it.
- Authentication: the client token/identity cache remains under the Python
  process's `~/.virtuoso-bridge/remote_daemons/`; local-mode tokens use
  `~/.virtuoso-bridge/bridge_token`. The remote daemon's token stays on its host.
  The generic runtime-directory overrides do not move these authentication files.

`VB_HOME` is not a selector for legacy `.env` discovery.
Changing `HOME` globally also affects other tools, SSH paths and token caches;
use explicit paths instead of treating a home override as a bridge-only setting.

## Slow SSH to a local VM (Windows or other clients)

If `start` succeeds but identity checks time out, compare with a plain SSH command
using the same host, account, config and jump route. Use `ssh -v <target> whoami`
locally and inspect where the pause occurs; redact host/user details before sharing
logs. A delay before authentication can be server-side reverse DNS or GSSAPI,
not a busy Virtuoso. The displayed `tunnel.warm` time also includes deployment;
it is not a measurement or proof of DNS latency.

On VMware/VirtualBox host-only networks, an administrator can check guest name
resolution (`getent hosts <client-IP>`), correct DNS or an `/etc/hosts` mapping,
and review sshd's `UseDNS` policy. Do not change or restart system SSH services
without authorization. A daemon identity timeout is not proof of a user mismatch;
keep daemon authentication and identity checks enabled.

For a slow but healthy path, `eval/load --timeout 60` and
`VirtuosoClient.from_env(timeout=60)` / `from_tunnel(..., timeout=60)` now pass that
budget to identity probes as well as SKILL execution, without the old 10-second
cap. These are per-operation timeouts, not an overall wall-clock deadline or a
setting for every SSH setup phase. `status` keeps short diagnostic probes;
repair SSH latency before treating its timeout as a broken Virtuoso session.
Check the installed version before expecting this behavior on older clients.

## Optional advanced installations

Only configure extra roles when the user actually has a split installation.
On versions that support them, GUI/X11 uses `VB_GUI_HOST`, deployment uses
`VB_DEPLOY_HOST`, the daemon tunnel uses `VB_DAEMON_HOST`, and Spectre uses
`VB_SPECTRE_HOST`; unset roles fall back to `VB_REMOTE_HOST`.
If deployed files are not visible to CIW, choose a shared
`VB_REMOTE_SCRATCH_ROOT` instead of assuming the SSH host's `/tmp` is shared.

Named profiles use case-sensitive suffixes and `-p PROFILE`. Keep existing
one-host configuration unchanged unless the task requires these overrides.
Separate `.env` files for different hosts, users or daemon ports keep
separate tunnels and can run at the same time without profiles: each command
acts on the tunnel of the configuration it loads (`--env FILE`), `status`
names the others, and a busy local port moves to a free one written back to
that file.
Configured process/version metadata is a declaration, not verified runtime
CIW identity. Read the checkout's profile documentation for supported fields.

### Selecting a running instance

Legacy fixed-port setup remains the default, including when only a remote
working directory is set. Enable automatic sessions explicitly to use
OS-assigned ports and discover instances for the SSH account:

```dotenv
VB_AUTO_SESSIONS=1
VB_REMOTE_WORK_DIR=/projects/project-a
```

One matching instance connects automatically. Multiple matches require an exact
remote port, which must also match the configured working directory:

```bash
virtuoso-bridge sessions --json
virtuoso-bridge start --port 65123
virtuoso-bridge status --port 65123
```

`VB_REMOTE_PORT` is an exact endpoint constraint. If discovery succeeds but has
no record at that port, only that same legacy endpoint can be authenticated;
other discovered instances never replace it. Discovery errors, ambiguity and
authentication failures do not cause fallback. A saved registered identity that
disappears requires explicit reselection, even within the same project.

With no port configured, legacy mode uses the existing username-derived default
(65432 without a username), prepares/reuses its setup, establishes the tunnel,
and authenticates the endpoint when queried. In automatic mode, the loaded daemon
binds and holds an OS-assigned port before publishing a private record. The bridge
filters by working directory, selects one instance, establishes the tunnel, and
authenticates the complete record before saving the choice. Multiple instances
in one directory require `start --port PORT`.

If no endpoint is available, `start` prints a `load("...")` instruction. Load it
in the intended idle CIW, then rerun `start`. Add the load line to `.cdsinit` for
future sessions. A new setup or SKILL loader requires an explicit load in
Virtuoso; a restarted Python worker reads code from its configured path.

### Connecting on a fixed port

For legacy mode, set `VB_REMOTE_PORT`, run `start`, and load its printed setup.
For a registered daemon in automatic mode, choose an unused port from 1–65535
and use either method below before loading
the daemon. `VB_REMOTE_PORT` is a client selector, not a daemon allocation setting.

#### Persistent fixed-port token (request file)

Run the installed registry helper on the Linux daemon host, as the account that
runs Virtuoso. Use the same scratch root as the daemon and client:

```bash
/usr/bin/python3 /opt/virtuoso-bridge/v2/ramic_registry.py --scratch-root /home/user/.virtuoso-bridge --configure --work-dir /projects/project-a --port 65123
# Clear the request by omitting --port:
/usr/bin/python3 /opt/virtuoso-bridge/v2/ramic_registry.py --scratch-root /home/user/.virtuoso-bridge --configure --work-dir /projects/project-a
```

Directory requests take precedence over account-wide requests, which omit
`--work-dir`. Requests affect future starts; an occupied requested port fails.
The helper writes `fixed-port-<scope-hash>.json` under `<scratch-root>/runs/`;
this allocation token is separate from the authentication `bridge_token`.
Do not edit authentication tokens to choose a port. With `RB_PORT` unset or
`"0"`, load the normal `virtuoso_setup.il` in the intended CIW to use the request.

#### Variables before loading the daemon

With a setup generated by the current CLI, put these lines in the intended
CIW or its project `.cdsinit`, in this order:

```skill
setShellEnvVar("RB_PORT" "65123")
load("/opt/virtuoso-bridge/v2/virtuoso_setup.il")
```

The setup preserves `RB_PORT` and enables `RB_AUTO_PORT="1"` so the fixed-port
daemon still publishes an instance record. A nonzero `RB_PORT` takes precedence
over directory/account request files. Setting `RB_PORT="0"` restores request-file
lookup, then OS allocation if no request exists. Older generated setup files
overwrite `RB_PORT`; install a new bundle to use this method through the setup.
When loading `ramic_bridge.il` directly instead, set `RB_DAEMON_PATH`,
`RB_PYTHON_PATH`, `RB_PORT`, and `RB_AUTO_PORT="1"` first, plus
`RB_SCRATCH_ROOT` if using a custom root.

Alternatively, export `RB_PORT=65123` in the shell that launches Virtuoso
(`setenv RB_PORT 65123` for csh/tcsh). These are Virtuoso process variables;
putting them in the client's `.env` does not change the CIW environment.

For either method, configure the client and connect after the CIW reports the
port is listening:

```dotenv
VB_AUTO_SESSIONS=1
VB_REMOTE_PORT=65123
# Only if a custom root was used above:
VB_REMOTE_SCRATCH_ROOT=/home/user/.virtuoso-bridge
```

```bash
virtuoso-bridge start --port 65123
virtuoso-bridge status --port 65123
virtuoso-bridge eval 'getWorkingDir()'
```

Loading code or changing variables does not switch a running child in place.
`RBSetPort(N)` switches an idle instance. `RBSetPort(0)` consults saved requests
before using an OS-assigned port.

### Two projects under the same account

Use two named profiles in `.env`, substituting your existing
host/account. Keep required SSH jump or split-host settings consistent with the
existing connection. Both cases use the normal bridge setup in each project's CIW.

#### Case 1: Two remote working directories

Enable automatic sessions for each profile, set its absolute Virtuoso working
directory, and leave its remote port unset so the daemon uses an OS-assigned port:

```dotenv
VB_REMOTE_HOST_project_a=eda-host
VB_REMOTE_USER_project_a=eda-user
VB_AUTO_SESSIONS_project_a=1
VB_REMOTE_WORK_DIR_project_a=/projects/project-a
VB_REMOTE_HOST_project_b=eda-host
VB_REMOTE_USER_project_b=eda-user
VB_AUTO_SESSIONS_project_b=1
VB_REMOTE_WORK_DIR_project_b=/projects/project-b
```

1. Start Virtuoso in `/projects/project-a` and `/projects/project-b`, with the
   automatic bootstrap loaded in each CIW. No extra project-specific SKILL or port
   setup is needed.
2. Start each profile, then verify its working directory before editing:

```bash
virtuoso-bridge start -p project_a --env /path/to/bridge.env
virtuoso-bridge eval 'getWorkingDir()' -p project_a --env /path/to/bridge.env
virtuoso-bridge start -p project_b --env /path/to/bridge.env
virtuoso-bridge eval 'getWorkingDir()' -p project_b --env /path/to/bridge.env
```

Each working directory must identify one running instance. If several CIWs share
it, select the intended instance with `--port`.

#### Case 2: Two remote ports

Choose two distinct unused ports. The default legacy mode distinguishes the
projects even when their Virtuoso processes share a working directory:

```dotenv
VB_REMOTE_HOST_project_a=eda-host
VB_REMOTE_USER_project_a=eda-user
VB_REMOTE_PORT_project_a=65101
VB_REMOTE_HOST_project_b=eda-host
VB_REMOTE_USER_project_b=eda-user
VB_REMOTE_PORT_project_b=65102
```

1. Run `start -p project_a` and `start -p project_b`. In each project's idle CIW,
   paste that profile's printed `load("...")` command. Each profile has its own
   generated setup containing the configured fixed port.

2. Wait for each CIW to report its requested port is listening. If a port is
   occupied, choose another unused port, update that profile's dotenv value,
   rerun its setup and load the printed file; leave the other project running.
3. Connect to each exact port and verify the project before editing:

```bash
virtuoso-bridge start -p project_a --port 65101 --env /path/to/bridge.env
virtuoso-bridge eval 'getWorkingDir()' -p project_a --env /path/to/bridge.env
virtuoso-bridge start -p project_b --port 65102 --env /path/to/bridge.env
virtuoso-bridge eval 'getWorkingDir()' -p project_b --env /path/to/bridge.env
```

`VB_REMOTE_PORT` constrains the endpoint; changing it does not reconfigure a
running daemon. Keep `-p` and `--env` on subsequent commands. After a CIW is
relaunched, load its own generated setup again.

### Shared bootstrap

Install a new versioned bundle on the Linux Cadence host:

```bash
virtuoso-bridge install-daemon /opt/virtuoso-bridge/v2 --python /usr/bin/python3
```

The command is part of the installed Python package; no repository checkout or
separate installer script is needed. Run it on the Linux Cadence host in a
bridge virtual environment (or use `uv run virtuoso-bridge install-daemon ...`
from a checkout). It installs files locally on that host and does not start
Virtuoso or connect over SSH. For ordinary client-side deployment, `start`
prepares the account bootstrap only with `VB_AUTO_SESSIONS=1`; default legacy
deployment retains the per-client/profile setup layout.

Use the printed load line in project `.cdsinit` files and set
`VB_AUTO_SESSIONS=1` and
`VB_DAEMON_SETUP=/opt/virtuoso-bridge/v2/virtuoso_setup.il` on clients. The installer
requires a new protected destination; install upgrades into a new versioned path.

In automatic mode without `VB_DAEMON_SETUP`, `start` prepares
`/tmp/virtuoso_bridge_<user>/daemon/virtuoso_setup.il` when no endpoint is available.
Generated bundles are reused when their inventory and content match. To replace
a differing bundle, use `start --replace-setup`; the previous bundle is retained
at the printed backup path. Shared installations are never replaced by clients.
Load the new setup explicitly to update a running CIW.

The registry uses `<root>/runs`, with `/tmp/virtuoso_bridge_<user>` as its default
root. Set `VB_REMOTE_SCRATCH_ROOT` on clients and the matching `RB_SCRATCH_ROOT`
on daemons, or pass `--scratch-root` to the shared installer. Generated setup
embeds this root. Deployment, GUI and daemon hosts must see the same files;
client configuration edits do not update an already loaded CIW.

Private roots and `runs/` require the current account's ownership and mode 0700;
records require mode 0600. Existing unsafe paths are rejected, not chmodded.
Ancestors must be real directories owned by root or the current account and
not writable by other accounts. Root-owned sticky parents such as `/tmp` are
allowed above the private account directory. Do not use a shared writable root
for generated programs or registry state; the shared installer has its own
trusted-program-directory policy.

### Status and restart

`status` authenticates the selected instance without sending SKILL and checks
Spectre independently. `restart` schedules one stop/wait/start in the selected
idle CIW, then authenticates its replacement. It reuses the current SKILL loader,
settings and worker path without deploying files or reloading the setup. The new
Python worker reads files at that path, so a prior deployment can change its
code. After an uncertain result, inspect the original outcome before requesting
another restart.

To apply configuration changes or upgrade code in legacy mode:

1. Update the client configuration and run `virtuoso-bridge start` with the
   original `--env` / `-p` options to prepare the fixed-port setup. Record its
   exact path. For example, disabling `VB_DAEMON_LISTEN_ALL` generates
   `RB_LISTEN_ALL=0`; it does not change the already-loaded CIW settings.
2. In the intended idle CIW, call `RBStop()` once and wait until its tracked
   child has exited. Load the exact prepared setup path.
3. Run `start` again with the original options, then check `status`.

For automatic sessions, prepare a new protected versioned bundle with
`install-daemon` on the Cadence host, using the same registry root. Inspect its
settings before the same stop/wait/load sequence; then use `sessions` and
`start --port PORT` to explicitly select the new instance. An already connected
automatic `start --replace-setup` may only reconnect, so it is not a guaranteed
code deployment step. Reconcile any uncertain outcome before another action.
An older local generated directory with permissions other than 0700 remains
rejected by automatic publication; use a new protected versioned bundle.
New local generated directories use 0700, and differing contents still require
explicit replacement. Existing directory permissions are not changed.

Restart preserves legacy setup/identity paths. Monitor Local or daemon-log
changes at a positive port preserve the current legacy/registered mode.
`RBSetPort(0)` explicitly enables automatic registration; pinning an already
registered daemon to a positive port keeps it registered.

`RBStopAll()` stops only the current CIW's tracked child.
`bootstrap --window` requires an existing generated setup or `VB_DAEMON_SETUP`
and confirms completion against the selected CIW's record and signed reply.

### Legacy tunnel recovery

Inspect retained state and stop its remote endpoint using the original config:

```bash
virtuoso-bridge status --inspect-state --env /local/bridge.env
virtuoso-bridge stop --port 65085 --env /local/bridge.env
```

Use the reported `remote_port`, not the local forwarded `port`. Deleting a state
file does not stop its listener. See [shared-CIW protection](shared-ciw-dialogs.md)
before recovering an uncertain request.

Local discovery requires Linux (`flock` and `/proc/self/fd`); Windows/macOS
clients can use SSH to the Linux daemon host. See the
[discovery design](../../../docs/adr/0004-instance-discovery.md) for record
publication, selection and lifecycle details.
