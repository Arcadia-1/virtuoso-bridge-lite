#!/usr/bin/env python3
"""Capture a screenshot of the current Virtuoso window (layout or schematic).

Usage::

    python 06_screenshot.py

Prerequisites:
  - virtuoso-bridge service running (virtuoso-bridge start)
  - A cellview open in Virtuoso
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from virtuoso_bridge import VirtuosoClient

OUTPUT_DIR = Path(__file__).resolve().parent / "output"


def main() -> int:
    client = VirtuosoClient.from_env()

    lib, cell, view = client.get_current_design()
    if not lib or not cell:
        print("No active design in Virtuoso. Open a cellview first.")
        return 1
    print(f"Design: {lib}/{cell}/{view}")

    result = client.screenshot(
        OUTPUT_DIR / f"{cell}_{datetime.now():%Y%m%d_%H%M%S}.png", target="current",
    )
    if not result.ok:
        print(f"Screenshot failed: {result.errors[0] if result.errors else 'request failed'}")
        return 1
    print(f"Local screenshot: {result.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
