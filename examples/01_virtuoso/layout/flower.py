#!/usr/bin/env python3
"""Draw a flower in Virtuoso layout using polygons.

Usage::

    python flower.py <LIB>

    <LIB> is required — the Virtuoso library where the cell "flower"
    will be created.  Example::

        python flower.py testlib

    Running this script from VSCode without passing <LIB> will NOT work:
    the script will exit with a clear error, and Virtuoso will show nothing.

Prerequisites:
  - virtuoso-bridge service running (virtuoso-bridge start)

Customize the LAYER constants below to match your PDK metal stack.
"""

from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from _pdk import add_layer_map_argument, parse_layer_map, rename_layer, require_layers
from virtuoso_bridge import VirtuosoClient
from virtuoso_bridge.virtuoso.layout.ops import (
    layout_create_polygon as polygon,
    layout_create_path as path,
    layout_create_label as label,
    layout_fit_view as fit_view,
)

CELL = "flower"

N_PETALS = 8
PETAL_A = 3.5    # semi-major axis (petal length), um
PETAL_B = 1.2    # semi-minor axis (petal width), um
PETAL_D = 3.2    # petal center distance from origin, um
CENTER_R = 1.8   # center circle radius, um

# ----------------------------------------------------------------------
# Customize to match your PDK metal stack
# ----------------------------------------------------------------------
# Alternate two layers for petals so adjacent ones contrast in color.
# All layers listed here must be defined in your PDK techfile.
PETAL_LAYERS = [("M3", "drawing"), ("M4", "drawing")]
CENTER_LAYER = ("M5", "drawing")
STEM_LAYER   = ("M1", "drawing")
LEAF_LAYER   = ("M2", "drawing")
LABEL_LAYER  = ("M1", "pin")

# Available font names: "roman", "default", "times", "courier",
# "helvetica", "symbol", etc.  "roman" is the safest cross-PDK choice.
FONT = "roman"
# ----------------------------------------------------------------------


def _die(message: str) -> None:
    print(f"[ERROR] {message}", file=sys.stderr)
    raise SystemExit(1)


def ellipse_pts(
    cx: float, cy: float, a: float, b: float, angle: float, n: int = 28
) -> list[tuple[float, float]]:
    """Polygon approximation of an ellipse centred at (cx,cy), rotated by angle."""
    pts = []
    for i in range(n):
        phi = 2 * math.pi * i / n
        x = cx + a * math.cos(phi) * math.cos(angle) - b * math.sin(phi) * math.sin(angle)
        y = cy + a * math.cos(phi) * math.sin(angle) + b * math.sin(phi) * math.cos(angle)
        pts.append((round(x, 3), round(y, 3)))
    return pts


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Draw a flower in a new layout cell 'flower'.",
        epilog="Example for Metal-named PDKs: --layer-map M1=Metal1,M2=Metal2,M3=Metal3,M4=Metal4,M5=Metal5",
    )
    parser.add_argument("lib", help="existing library where the cell 'flower' is created")
    add_layer_map_argument(parser)
    args = parser.parse_args()
    mapping = parse_layer_map(args.layer_map)

    def mapped(pair: tuple[str, str]) -> tuple[str, str]:
        return rename_layer(pair[0], mapping), pair[1]

    petal_layers = [mapped(pair) for pair in PETAL_LAYERS]
    center_layer, stem_layer, leaf_layer, label_layer = (
        mapped(pair) for pair in (CENTER_LAYER, STEM_LAYER, LEAF_LAYER, LABEL_LAYER)
    )

    lib = args.lib

    client = VirtuosoClient.from_env()
    require_layers(client, lib, petal_layers + [center_layer, stem_layer, leaf_layer, label_layer])
    print(f"[Flower] Creating '{CELL}' in '{lib}' ...")
    print(f"  Layer (petals) : {[p[0] for p in petal_layers]}")
    print(f"  Layer (stem)   : {stem_layer[0]}")
    print(f"  Layer (label)  : {label_layer[0]}")
    print(f"  Font           : {FONT}")
    print()

    with client.layout.create(lib, CELL) as layout:

        # -- Petals ----------------------------------------------------------------
        for i in range(N_PETALS):
            angle = math.pi * 2 * i / N_PETALS
            cx = PETAL_D * math.cos(angle)
            cy = PETAL_D * math.sin(angle)
            pts = ellipse_pts(cx, cy, PETAL_A, PETAL_B, angle)
            layer, purpose = petal_layers[i % 2]
            layout.add(polygon(layer, purpose, pts))

        # -- Center circle ---------------------------------------------------------
        center_pts = ellipse_pts(0.0, 0.0, CENTER_R, CENTER_R, 0.0, n=32)
        layout.add(polygon(*center_layer, center_pts))

        # -- Stem ------------------------------------------------------------------
        layout.add(path(*stem_layer, [(0.0, -4.8), (0.0, -14.5)], width=0.6))

        # -- Leaves (one left, one right, staggered vertically) --------------------
        # Left leaf tilted upper-left
        leaf_l = ellipse_pts(-2.2, -8.5, 2.6, 0.85, math.radians(135), n=24)
        layout.add(polygon(*leaf_layer, leaf_l))
        # Right leaf tilted lower-right
        leaf_r = ellipse_pts(2.2, -11.5, 2.6, 0.85, math.radians(45), n=24)
        layout.add(polygon(*leaf_layer, leaf_r))

        # -- Label -----------------------------------------------------------------
        layout.add(label(*label_layer, 0.0, -16.2, "FLOWER", "centerLeft", "R0", FONT, 0.6))

        layout.add(fit_view())

    client.open_window(lib, CELL, view="layout")
    print("[Done] Flower layout created — check the Virtuoso window.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
