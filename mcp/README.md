# Optional MCP adapter

The stdio server exposes the existing Virtuoso and Spectre Python APIs to MCP clients.
It uses the same bridge environment and local/SSH configuration as the CLI.

## Install

The adapter is part of the package. Install `virtuoso-bridge` in the Python
environment the client will use, then point the client at the command:

```json
{"mcpServers": {"vb": {"command": "/path/to/.venv/bin/virtuoso-bridge", "args": ["mcp"]}}}
```

[mcp.example.json](mcp.example.json) shows the optional `env` block. On Windows
the command is `.venv/Scripts/virtuoso-bridge.exe`. The client starts the server
itself; stdout is JSON-RPC only and logs go to stderr. Configurations that run
`mcp_server.py` from a checkout keep working.

For waveform images with axis labels and a legend, install the `mcp-visuals`
extra. Without it, the PNG and its numeric axis/legend description still appear
in the tool result.

## Configuration

The server reads the same `.env` file and `VB_*` connection variables as the CLI.
These variables apply to the MCP server only:

| Variable | Meaning | Default |
|---|---|---|
| `VB_WORK_DIR` | Folder for files the agent writes | `$XDG_STATE_HOME/virtuoso-bridge/work`, else `~/.local/state/virtuoso-bridge/work` |
| `VB_PDK_ROOTS` | PDK folders the PDK tools inspect | `~/pdks` |
| `VB_CDS_LIB` | Extra `cds.lib` files, read after the one in the current folder | none |
| `VB_SAFE_ROOTS` | Extra folders that file-taking tools may read and write | none |
| `VB_MCP_UNLIMITED` | `1` removes the per-minute limits on simulations, screenshots, edits and `startup` | limits on |

Separate several paths with `:` (`;` on Windows).

Tools that take a file path accept only paths inside the current folder, the
source checkout, `VB_WORK_DIR`, `VB_PDK_ROOTS`, `VB_SAFE_ROOTS`, `CDS_INST_DIR`,
`CDSHOME` and `/opt/cadence`. Symlinks are resolved first. Add a folder to
`VB_SAFE_ROOTS` only if the agent may also write there. `evaluate` is not
limited this way: SKILL runs with your account's file access on the Virtuoso
host.

## Operations

Tools cover bridge status/setup, raw SKILL, library/cell inspection, PDK
inspection, schematic editing, Maestro, standalone Spectre, waveform reading,
screenshots and existing documentation/SKILL lookup APIs. `search_docs` delegates
to the bridge's local/remote documentation search. `read_waveform` uses the
existing PSF parser, with nearest timestamp selection (ties choose the earlier sample).
`screenshot` returns an MCP PNG image block and its saved file path in the same
tool result. `simulate` and `read_waveform` return a PNG waveform preview with
the color legend, real time range, numeric stats and source path alongside it.
The preview keeps per-pixel extrema so a brief event is not silently discarded.
Clients decide whether to display image blocks inline; the saved file and
structured values remain available when a client collapses tool output.

Use `check_schematic` for scoped `schCheck`/`dbSave` counts and diagnostics,
`screenshot` for visual context, and Spectre/PSF results for electrical data.
An image or a successful tool call alone does not establish electrical signoff.
If a check or Maestro run has an unknown outcome, retain the returned request
metadata, history and completion marker before any retry.

`list_pdk`, `search_pdk` and `describe_pdk` inspect this MCP server's local
filesystem. They do not enumerate remote-only libraries. `list_libraries`
queries the active Virtuoso session.

`startup` invokes the registered `virtuoso-bridge start` command and returns its
CIW load instructions. Setup completion does not establish live readiness.
No automatic launch, lock deletion or process termination is performed.

`new_schematic` and `build_schematic` require explicit `replace=true` to replace
an existing view. Use `fresh=false` to modify through the existing schematic
builder. Maestro `run_test` requires a session; `test_results` requires both a
session and an acknowledged history. A run is read only after confirmed completion.

For clients that expose `structuredContent` to the agent, `test_results` supports
`compact: true` (default: false). This keeps every point, output value and spec
field once, without the legacy flattened duplicate, and replaces duplicated text
with a short description. Text-only clients must keep the default. Results over
the structured size limit are explicitly refused, not silently truncated; export
that history through Python instead. `run_test` is unchanged; never rerun a
simulation merely to change its result presentation.

An offline comparison against a clean checkout of the chosen upstream base is
available with `python tools/benchmark_compact_results.py --baseline-root PATH`.
That base must be an ancestor of the modified checkout's HEAD; the feature may
already be committed. The synthetic client matches supported SKILL operations,
not their ordering, and rejects unrecognized operations instead of inventing data.
Install optional `tiktoken` only in that benchmark environment. It checks full
measurement equality and unchanged default responses, and reports estimates with
the fixed `o200k_base` tokenizer for structured-only clients, clients exposing
both response forms, and the latter including the updated tool definition once.
These are serialized tool-payload estimates, not billed usage or whole-agent
session savings. No Cadence/SSH/PDK is contacted by the benchmark.

SKILL operations are never automatically replayed after a timeout. The client
and original request diagnostics are retained for reconciliation. Use the
bridge's documented recovery API before deciding whether a new request is safe.

Unified search, the optional fast parser and signoff previews are separate
contributions. This adapter neither imports nor requires those implementations.

## Protocol and verification

Supports modern `server/discover` (2026-07-28) and legacy `initialize`
(2025-11-25, 2024-11-05). Tools run synchronously with bounded timeouts.
No independent task/recovery engine is advertised. Existing repository skills
are exposed through the skills extension and resources.

```sh
uv run --extra dev pytest tests/test_mcp_adapter.py
PYTHON=.venv/bin/python bash mcp/mcp_smoke.sh
```

These are offline checks; they do not establish Cadence/PDK electrical correctness.
