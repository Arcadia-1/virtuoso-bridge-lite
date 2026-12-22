"""The package loads its parts on first use, and every part still loads alone."""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

import virtuoso_bridge

SRC = Path(__file__).resolve().parents[1] / "src"


def _run(code: str, cwd: Path) -> str:
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=cwd, env={**os.environ, "PYTHONPATH": str(SRC)},
        capture_output=True, text=True, timeout=60,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_cli_starts_without_loading_the_client(tmp_path: Path) -> None:
    loaded = _run(
        "import sys, virtuoso_bridge.cli as cli; cli.build_parser(); "
        "print([m for m in ('pydantic', 'virtuoso_bridge.virtuoso.basic.bridge', "
        "'virtuoso_bridge.spectre.runner') if m in sys.modules])",
        tmp_path,
    )
    assert loaded == "[]"


# Each of these once pulled in the client while it was itself half imported.
@pytest.mark.parametrize("module", ["editor", "layout.ops", "schematic.ops", "symbol.editor", "maestro"])
def test_module_imports_on_its_own(module: str, tmp_path: Path) -> None:
    _run(f"import virtuoso_bridge.virtuoso.{module}", tmp_path)


@pytest.mark.parametrize("package", [
    "virtuoso_bridge",
    "virtuoso_bridge.virtuoso.basic",
    "virtuoso_bridge.virtuoso.layout",
    "virtuoso_bridge.virtuoso.schematic",
])
def test_every_public_name_resolves(package: str) -> None:
    module = importlib.import_module(package)
    assert [name for name in module.__all__ if getattr(module, name, None) is None] == []


def test_submodules_stay_reachable_as_attributes(tmp_path: Path) -> None:
    assert _run(
        "import virtuoso_bridge as v; print(v.spectre.runner.SpectrePool is v.SpectrePool, "
        "v.virtuoso.schematic.manifest.__name__)",
        tmp_path,
    ) == "True virtuoso_bridge.virtuoso.schematic.manifest"


def test_unknown_attribute_is_an_attribute_error() -> None:
    with pytest.raises(AttributeError, match="no_such_name"):
        virtuoso_bridge.no_such_name  # noqa: B018
