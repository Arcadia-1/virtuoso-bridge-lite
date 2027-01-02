#!/usr/bin/env python3
"""digital_import — one-shot Virtuoso import of a PnR digital block.

Composes the 4-step pipeline (strmin → ihdl → PG labels → restyle) that
was previously manual:

  python digital_import.py --top FIFO_4096x24b --target-lib DIG_OUTPUT \\
         --tech-lib my_tech_lib --stdcell-lib my_stdcell_lib \\
         --sram-cell MY_SRAM_MACRO

What it does automatically:
  • Optionally auto-detects an SRAM cell name from the Verilog netlist using
    ``VB_SRAM_CELL_REGEX`` (pass ``--sram-cell`` to specify explicitly).
  • Pre-imports the SRAM into the ``sram`` lib (if cell isn't already there)
  • Derives GDS/Verilog paths from ``<top>`` under ``VB_DIG_SYN_ROOT``
  • Derives SRAM GDS path from ``<sram_cell>`` under ``VB_SRAM_ROOT``
  • Uses ihdl power/ground nets VDDD/VSSS (no collision with RTL port names)
  • Skips SRAM pre-import if the cell already exists in ``sram`` lib

Configure site paths and library names via environment variables or CLI flags:

  VB_TECH_LIB        - OA tech library supplying design rules / layer table
  VB_STDCELL_LIB     - standard-cell reference library
  VB_DIG_SYN_ROOT    - directory containing <top>/apr/PNR_SIGNOFF/RESULTS/...
  VB_SRAM_ROOT       - directory containing <sram_cell>/GDSII/...
  VB_SRAM_CELL_REGEX - optional regex for auto-detecting SRAM macro names in Verilog
"""

import argparse
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Git-Bash on Windows rewrites POSIX paths like /home/user/... that we
# pass to remote tools, turning them into "C:/Program Files/Git/home/...".
# Disable that translation for any child process this script spawns.
os.environ.setdefault("MSYS_NO_PATHCONV", "1")

from virtuoso_bridge.virtuoso.ops import q as _q

SRAM_CELL_PATTERN = os.environ.get("VB_SRAM_CELL_REGEX", "").strip()
SRAM_CELL_REGEX = re.compile(SRAM_CELL_PATTERN) if SRAM_CELL_PATTERN else None

SCRIPT_DIR = Path(__file__).resolve().parent
TMP_DIR = Path(tempfile.gettempdir())

# Site defaults — configure via env vars or CLI flags for your PDK/workspace.
TECH_LIB     = os.environ.get("VB_TECH_LIB", "my_tech_lib")
STDCELL_LIB  = os.environ.get("VB_STDCELL_LIB", "my_stdcell_lib")
SRAM_LIB     = os.environ.get("VB_SRAM_LIB", "sram")
POWER_NET    = "VDDD"   # ihdl iron rule: must NOT collide with RTL VDD/VSS
GROUND_NET   = "VSSS"
DIG_SYN_ROOT = os.environ.get("VB_DIG_SYN_ROOT", "/path/to/dig_syn")
SRAM_ROOT    = os.environ.get("VB_SRAM_ROOT",    "/path/to/sram_macros")


def run(name: str, argv: list[str]) -> None:
    print(f"\n=== {name} ===", flush=True)
    t0 = time.time()
    rc = subprocess.run([sys.executable, *argv], cwd=SCRIPT_DIR).returncode
    dt = time.time() - t0
    if rc != 0:
        print(f"[digital-import] {name} FAILED (rc={rc}, {dt:.0f}s)", file=sys.stderr)
        sys.exit(rc)
    print(f"[digital-import] {name} done ({dt:.0f}s)")


def sram_exists(client, lib: str, cell: str) -> bool:
    r = client.execute_skill(f'when(ddGetObj("{lib}" "{cell}") "exists")')
    return "exists" in (r.output or "")


def detect_sram_cells(client, verilog_path: str) -> list[str]:
    """Return the unique sorted list of SRAM macro names matching
    ``VB_SRAM_CELL_REGEX`` in *verilog_path*.

    Reads the file locally when the path exists on the caller's filesystem
    (handles user-supplied --verilog pointing at a Windows path); otherwise
    greps the file on the remote Virtuoso host via SKILL ``system()`` and
    reads the grep output back through SKILL ``infile``.
    """
    if SRAM_CELL_REGEX is None:
        return []
    p = Path(verilog_path)
    if p.exists():
        return sorted(set(SRAM_CELL_REGEX.findall(p.read_text(errors="replace"))))

    remote_tmp = f"/tmp/vb_sram_detect_{os.getpid()}.out"
    cmd = (
        f"grep -hoE {shlex.quote(SRAM_CELL_PATTERN)} {shlex.quote(verilog_path)} "
        f"| sort -u > {shlex.quote(remote_tmp)}"
    )
    client.execute_skill(f"system({_q(cmd)})")

    read_skill = (
        f"let((p line body) "
        f"  p = infile({_q(remote_tmp)}) "
        f"  body = \"\" "
        f"  when(p "
        f"    while(gets(line p) body = strcat(body line)) "
        f"    close(p)) "
        f"  body)"
    )
    r = client.execute_skill(read_skill)
    body = (r.output or "").strip()
    if body.startswith('"') and body.endswith('"'):
        body = body[1:-1]
    body = body.replace('\\"', '"').replace('\\n', '\n').replace('\\\\', '\\')
    return sorted({
        line.strip()
        for line in body.splitlines()
        if line.strip() and SRAM_CELL_REGEX.fullmatch(line.strip())
    })


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--top", required=True,
                    help="Top cell name (e.g. FIFO_4096x24b).  Drives path auto-detect.")
    ap.add_argument("--target-lib", required=True,
                    help="Target Virtuoso lib for the design (e.g. DIG_OUTPUT)")
    ap.add_argument("--tech-lib", default=TECH_LIB,
                    help=f"OA tech library name (default: $VB_TECH_LIB or {TECH_LIB})")
    ap.add_argument("--stdcell-lib", default=STDCELL_LIB,
                    help=f"Standard-cell reference library (default: $VB_STDCELL_LIB or {STDCELL_LIB})")
    ap.add_argument("--sram-cell", default=None,
                    help="SRAM macro cell name (e.g. MY_SRAM_MACRO).  When omitted, "
                         "Verilog is scanned using VB_SRAM_CELL_REGEX if set; otherwise "
                         "SRAM pre-import is skipped.")
    ap.add_argument("--gds", default=None,
                    help="Override design GDS path (default: PNR_SIGNOFF/RESULTS/<top>.route_tapeout.gds)")
    ap.add_argument("--verilog", default=None,
                    help="Override design Verilog path (default: probe _import.v then .ipg_import_elc.v)")
    args = ap.parse_args()

    pnr_dir = f"{DIG_SYN_ROOT}/{args.top}/apr/PNR_SIGNOFF/RESULTS"
    if args.gds is None:
        args.gds = f"{pnr_dir}/{args.top}.route_tapeout.gds"
    # Probe the bridge for the verilog path or use later for sram detect.
    # Canonical signoff.tcl writes `${top}_import.v`; legacy projects use
    # `${top}.ipg_import_elc.v`.  SKILL isFileReadable() answers directly,
    # without a shell round trip.
    client = None
    if args.verilog is None:
        from virtuoso_bridge import VirtuosoClient
        client = VirtuosoClient.from_env()
        for cand in (f"{pnr_dir}/{args.top}_import.v",
                     f"{pnr_dir}/{args.top}.ipg_import_elc.v"):
            out = client.execute_skill(f'isFileReadable("{cand}")').output.strip()
            if out == "t":
                args.verilog = cand
                break
        else:
            sys.exit(f"ERROR: neither {args.top}_import.v nor "
                     f"{args.top}.ipg_import_elc.v found in {pnr_dir}.")

    # Auto-detect SRAM cell from the Verilog when not specified.
    if args.sram_cell is None:
        if client is None:
            from virtuoso_bridge import VirtuosoClient
            client = VirtuosoClient.from_env()
        detected = detect_sram_cells(client, args.verilog)
        if len(detected) == 1:
            args.sram_cell = detected[0]
            print(f"[digital-import] auto-detected SRAM cell: {args.sram_cell}")
        elif len(detected) > 1:
            sys.exit(
                f"ERROR: Verilog references multiple SRAM cells {detected}; "
                f"pass --sram-cell <name> to pick one."
            )
        else:
            print("[digital-import] no SRAM cell matched — plain-digital flow")

    # ref-libs: file format (one per line) for strmin, comma-separated for ihdl.
    ref_libs = [args.stdcell_lib]
    if args.sram_cell:
        ref_libs.append(SRAM_LIB)
    ihdl_ref_libs = ",".join(ref_libs)
    strmin_ref_file = TMP_DIR / "_digital_import_reflibs.txt"
    strmin_ref_file.write_text("\n".join(ref_libs) + "\n")

    # Pre-import SRAM if needed.
    if args.sram_cell:
        if client is None:
            from virtuoso_bridge import VirtuosoClient
            client = VirtuosoClient.from_env()
        if sram_exists(client, SRAM_LIB, args.sram_cell):
            print(f"[digital-import] SRAM {args.sram_cell} already in {SRAM_LIB}, skipping pre-import")
        else:
            stem = args.sram_cell.lower()
            sram_gds = f"{SRAM_ROOT}/{stem}/GDSII/{stem}.gds"
            empty_ref = TMP_DIR / "_digital_import_empty_ref.txt"
            empty_ref.write_text("")
            run("strmin SRAM macro", [
                "import_gds.py", sram_gds,
                "--target-lib", SRAM_LIB, "--tech-lib", args.tech_lib,
                "--ref-libs", str(empty_ref), "--cell", args.sram_cell,
            ])

    run("strmin design GDS", [
        "import_gds.py", args.gds,
        "--target-lib", args.target_lib, "--tech-lib", args.tech_lib,
        "--ref-libs", str(strmin_ref_file),
    ])

    run("ihdl design Verilog", [
        "import_verilog.py", args.verilog,
        "--target-lib", args.target_lib, "--ref-libs", ihdl_ref_libs,
        "--power-net", POWER_NET, "--ground-net", GROUND_NET,
    ])

    run("add power labels", [
        "add_power_labels.py", "--target-lib", args.target_lib, "--cell", args.top,
        "--fallback-lib", args.stdcell_lib,
    ])

    run("restyle labels", [
        "restyle_labels.py", "--target-lib", args.target_lib, "--cell", args.top,
    ])

    print(f"\n[digital-import] {args.target_lib}/{args.top} fully imported.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
