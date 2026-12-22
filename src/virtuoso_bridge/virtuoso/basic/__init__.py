"""Basic Virtuoso connectivity."""

from typing import TYPE_CHECKING

from virtuoso_bridge._lazy import lazy_exports

if TYPE_CHECKING:
    from virtuoso_bridge.virtuoso.basic.bridge import VirtuosoClient

__getattr__ = lazy_exports(__name__, {"bridge": ("VirtuosoClient",)})

__all__ = ["VirtuosoClient"]
