# Unreleased

## Fixed

- `find_skill()` and `get_skill_more_info()` no longer empty the folder passed as
  `cache_dir`. Downloads go to `skill_finder/<host>` inside it, and a failed
  refresh keeps the previous data. With `missing_ok=False`, a failed download is
  an error instead of "no match". A cache made by an earlier version in a custom
  `cache_dir` is downloaded once more; the old files can be deleted.
- `decode_skill_output()` decodes escaped backslashes and quotes correctly. It
  returned `C:\` plus a line break for `C:\new`, and broke strings ending in a
  quote. Values that are not a single SKILL string are now returned as printed.
- A closed `VirtuosoClient` no longer closes its tunnel a second time later.

## Changed

- `virtuoso-bridge` and `import virtuoso_bridge` start faster: parts of the
  package load on first use.
- The daemon is one file, `ramic_bridge_daemon.py`, for Python 3 and Python 2.7.
  The two old file names still start it, so a CIW that loaded an earlier bundle
  can restart its daemon. In automatic-session mode an existing generated bundle
  differs and needs `start --replace-setup`, as after any daemon change.
- `virtuoso-bridge mcp` starts the MCP adapter, which is now part of the installed
  package together with the skills it serves. Client configurations that run
  `mcp_server.py` from a checkout keep working. See the
  [MCP guide](../../mcp/README.md) for its settings.
- Unused internal helpers are gone. Public methods are unchanged.

## Documentation

- [Running a headless Virtuoso](../../skills/virtuoso/references/connection.md#headless-virtuoso).
