"""Open, reuse, change and close a Maestro GUI session.

Shows what ``open_gui_session`` and ``close_gui_session`` do with the windows
that already exist. ``open_gui_session`` saves and closes other editable
Maestro windows, so run this only in a Virtuoso session of your own; the script
stops if any Maestro window is open.

Usage::

    python 05_gui_session_lifecycle.py <LIB> <CELL>

The cell must already have a maestro view (see ``06a_rc_create.py``).
"""

from __future__ import annotations

import sys

from virtuoso_bridge import VirtuosoClient

VARIABLE = "vb_lifecycle_demo"


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__)
        return 1
    lib, cell = sys.argv[1:]
    maestro = VirtuosoClient.from_env().maestro

    if maestro.list_session_states():
        print("A Maestro session is open. Close it first; this script does not close it for you.")
        return 1

    session = maestro.open_gui_session(lib, cell)
    print(f"opened   {session}: {maestro.get_session_state(session).access}")

    again = maestro.open_gui_session(lib, cell)
    print(f"reused   {again == session}")

    maestro.set_var(VARIABLE, "1", session=session)
    maestro.close_gui_session(session, save=True)
    print("closed   after saving the change")

    # A session opened without a window holds the edit lock as well;
    # open_gui_session closes it before it opens the window.
    background = maestro.open_session(lib, cell)
    session = maestro.open_gui_session(lib, cell)
    print(f"replaced background session {background} with {session}")

    print(f"saved    {VARIABLE}={maestro.get_var(VARIABLE, session=session)}")
    maestro.delete_var(VARIABLE, session=session)
    maestro.close_gui_session(session, save=True)
    print(f"left     {len(maestro.list_session_states())} sessions")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
