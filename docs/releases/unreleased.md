# Unreleased

## Fixed

- **A failing edit is reported again.** In v1.1.0 and v1.1.1 an error inside
  `client.layout`, `client.schematic` or `client.symbol` `create()`/`modify()`
  could be lost: no exception, and the cellview was not saved. Code that cleans up
  after an error had cleared the error message, and an empty message was taken for
  success. Upgrading the Python package fixes the editors, instance and pin
  placement, CDF callbacks, manifest import and check-and-save. Other SKILL with an
  `unwindProtect` cleanup needs the new daemon as well: deploy and load it again in
  an idle CIW. If you edited with these versions, check that the results exist.
- `virtuoso-bridge restart` works on a CIW that loaded the v1.0.0 bundle. It sent
  two SKILL forms in one request, which that daemon rejects, and then waited 30
  seconds to report "outcome unconfirmed". A restart the CIW rejects now fails at
  once and shows the CIW's error.

## Added

- `export_gds()` takes an optional `object_map` for processes that ship an XStream
  object map. See the
  [layout guide](../../skills/virtuoso/references/layout-python-api.md).
