"""virtuoso-bridge – Python bridge for executing SKILL in Cadence Virtuoso.

The public names are imported on first use, so the CLI and code that needs only
one of them do not load every Virtuoso, SSH and Spectre module.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from virtuoso_bridge._lazy import lazy_exports

if TYPE_CHECKING:
    from virtuoso_bridge.models import (
        ExecutionStatus,
        SimulationResult,
        SkillResult,
        VirtuosoResult,
    )
    from virtuoso_bridge.profile import resolve_profile, resolve_profile_info
    from virtuoso_bridge.spectre.runner import SpectrePool, SpectreSimulator
    from virtuoso_bridge.transport.tunnel import SSHClient
    from virtuoso_bridge.virtuoso.basic.bridge import VirtuosoClient
    from virtuoso_bridge.virtuoso.skill_output import decode_skill_output
    from virtuoso_bridge.wrappers import SanitizingClient

    __version__: str

_exported = lazy_exports(__name__, {
    "models": ("ExecutionStatus", "SimulationResult", "SkillResult", "VirtuosoResult"),
    "profile": ("resolve_profile", "resolve_profile_info"),
    "spectre.runner": ("SpectrePool", "SpectreSimulator"),
    "transport.tunnel": ("SSHClient",),
    "virtuoso.basic.bridge": ("VirtuosoClient",),
    "virtuoso.skill_output": ("decode_skill_output",),
    "wrappers": ("SanitizingClient",),
})

__all__ = [
    "VirtuosoClient",
    "SSHClient",
    "SpectrePool",
    "SpectreSimulator",
    "SanitizingClient",
    "VirtuosoResult",
    "ExecutionStatus",
    "SkillResult",
    "SimulationResult",
    "resolve_profile",
    "resolve_profile_info",
    "decode_skill_output",
]


def _package_version() -> str:
    from importlib.metadata import version

    try:
        return version("virtuoso-bridge")
    except Exception:
        return "0.0.0-unknown"


def __getattr__(name: str) -> Any:
    if name == "__version__":
        globals()[name] = version = _package_version()
        return version
    return _exported(name)


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__, "__version__"})
