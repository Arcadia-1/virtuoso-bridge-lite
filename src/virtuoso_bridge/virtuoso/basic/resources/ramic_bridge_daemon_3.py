"""Old name of ramic_bridge_daemon.py, which now serves Python 2.7 and 3.

A CIW that loaded the bridge before the two versions were merged restarts its
daemon through this path.
"""

import os

_daemon = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ramic_bridge_daemon.py")
with open(_daemon) as _handle:
    exec(compile(_handle.read(), _daemon, "exec"))
