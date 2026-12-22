# Unreleased

## Fixed

- `virtuoso-bridge restart` works on a CIW that loaded the v1.0.0 bundle. It sent
  two SKILL forms in one request, which that daemon rejects, and then waited 30
  seconds to report "outcome unconfirmed". A restart the CIW rejects now fails at
  once and shows the CIW's error.

## Added

- `export_gds()` takes an optional `object_map` for processes that ship an XStream
  object map. See the
  [layout guide](../../skills/virtuoso/references/layout-python-api.md).
