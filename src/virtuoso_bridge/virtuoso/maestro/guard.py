"""Maestro run guard, applied to every SKILL request that calls ``maeRunSimulation``.

``VirtuosoClient.execute_skill`` asks :func:`maestro_run_refusal` before it
sends such a request, so the rules hold for the Python helpers and for raw
``virtuoso-bridge eval`` alike. The guard sends no SKILL of its own: it reads
the request text and, on the Virtuoso GUI host, the user's processes. A
refused request is never sent; it returns an error result with
``metadata["maestro_run_guard"] = True`` and ``request_sent=False``, and
``client.maestro.run_simulation`` raises :class:`MaestroRunRefused` for it.

``VB_MAESTRO_GUARD`` selects the rules:

``on`` (default)
    * no ``maeOpenSetup`` and ``maeRunSimulation`` in one request: that runs a
      background session, and background sessions cannot run simulations
      reliably (``skills/virtuoso/references/simulation-flow.md``);
    * no run while one of the user's Maestro logging helpers is runaway.
``strict``
    as ``on``, plus one Maestro run at a time: no run while any of the user's
    Maestro runs on the GUI host is in progress (a ``spectreMonitor`` exists).
``off``
    no checks.

Runaway helper: a ``maeLoggingservice`` that starts without a results
database path (``"dbBasePath": ""`` at the top of its log) can loop on its
"Logging Service process exits" message indefinitely, writing several MB/s
until the disk fills. It was observed after background-session runs of newly
copied Maestro views, started within minutes of each other. The remedy is
``kill -9 <pid>`` (SIGTERM is ignored) and truncating the log; both touch a
live Virtuoso's processes, so they are left to the user.
"""

from __future__ import annotations

import logging
import os
import re

logger = logging.getLogger(__name__)

LOG_LIMIT_BYTES = 100_000_000

_RUN = re.compile(r"\bmaeRunSimulation\b")
_OPEN = re.compile(r"\bmaeOpenSetup\b")


class MaestroRunRefused(RuntimeError):
    """The Maestro run guard refused a ``maeRunSimulation`` request; it was not sent."""

    def __init__(self, result) -> None:
        self.result = result
        super().__init__((getattr(result, "errors", None) or ["Maestro run refused"])[0])


def guard_level() -> str:
    """``on`` (default), ``strict`` or ``off``, from ``VB_MAESTRO_GUARD``."""
    level = os.getenv("VB_MAESTRO_GUARD", "on").strip().lower() or "on"
    if level in ("0", "false", "no"):
        return "off"
    return level if level in ("on", "strict", "off") else "on"


def _host_shell(client, cmd: str, timeout: int = 15) -> str:
    """Run *cmd* on the Virtuoso GUI host (a local subprocess when there is no runner)."""
    from virtuoso_bridge.virtuoso.maestro.lifecycle import _x11_run
    runner = getattr(client, "gui_runner", None) or getattr(client, "ssh_runner", None)
    return _x11_run(runner, cmd, timeout=timeout).stdout or ""


def runs_in_progress(client) -> list[str]:
    """PIDs of the user's ``spectreMonitor`` processes, one per active Maestro run."""
    return _host_shell(client, 'pgrep -u "$(whoami)" -f "[s]pectreMonitor .*-mpssession" || true').split()


def check_logging_helpers(client) -> list[str]:
    """The user's runaway Maestro logging helpers on the GUI host; empty when healthy.

    Reported: a helper whose log starts with ``"dbBasePath": ""`` (caught
    while the log is still small) or is larger than ``LOG_LIMIT_BYTES``.
    """
    script = (
        'for p in $(pgrep -u "$(whoami)" -f "[m]aeLoggingservice .*-mpssession"); do '
        "f=$(ls -l /proc/$p/fd 2>/dev/null | grep -oE '/[^ ]*LoggingService[0-9]+\\.log' | head -1); "
        '[ -n "$f" ] || continue; '
        "printf '%s\\t%s\\t%s\\t%s\\n' \"$p\" \"$(stat -c %s \"$f\")\" "
        "\"$(head -c 400 \"$f\" | grep -c '\"dbBasePath\": \"\"')\" \"$f\"; done"
    )
    problems = []
    for line in _host_shell(client, script, timeout=30).splitlines():
        parts = line.split("\t")
        if len(parts) != 4 or not parts[1].isdigit():
            continue
        pid, size, empty_path, path = parts[0], int(parts[1]), parts[2] != "0", parts[3]
        if empty_path or size > LOG_LIMIT_BYTES:
            why = "started without a results path" if empty_path else f"log is {size // 1_000_000} MB"
            problems.append(f"maeLoggingservice pid {pid} {why}: {path}")
    return problems


def maestro_run_refusal(client, skill_code: str) -> str | None:
    """Why *skill_code* must not be sent, or ``None`` when it may be."""
    if not _RUN.search(skill_code):
        return None
    level = guard_level()
    if level == "off":
        return None
    if _OPEN.search(skill_code):
        return ("maeRunSimulation in the same request as maeOpenSetup runs a background session; "
                "background sessions cannot run simulations reliably. Open the view with "
                "client.maestro.open_gui_session() and run it with run_and_wait() "
                "(skills/virtuoso/references/simulation-flow.md).")
    try:
        if level == "strict":
            busy = runs_in_progress(client)
            if busy:
                return (f"a Maestro run is still in progress (spectreMonitor pid {', '.join(busy)}); "
                        "VB_MAESTRO_GUARD=strict allows one run at a time.")
        problems = check_logging_helpers(client)
    except Exception as exc:  # the host checks are advisory; never block on their failure
        logger.warning("Maestro run guard: host checks skipped: %s", exc)
        return None
    if problems:
        return ("runaway Maestro logging helper(s); stop them (kill -9) and truncate their "
                "logs before a new run:\n  " + "\n  ".join(problems))
    return None
