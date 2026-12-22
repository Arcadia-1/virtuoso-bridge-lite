"""Check built distributions, not just imports from an editable checkout."""

from importlib.metadata import version
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import zipfile

import pytest


@pytest.mark.parametrize("artifact", ["wheel", "sdist"])
def test_distribution_preserves_package_files(artifact: str) -> None:
    configured = os.environ.get("VB_TEST_DIST_DIR")
    if not configured:
        pytest.skip("set VB_TEST_DIST_DIR after uv build to check distributions")
    dist = Path(configured)
    package_version = version("virtuoso-bridge")
    source = Path(__file__).resolve().parents[1] / "src"
    expected = {
        path.relative_to(source).as_posix(): path.read_bytes()
        for path in (source / "virtuoso_bridge").rglob("*")
        if path.is_file()
        and (path.suffix in {".py", ".il", ".yaml"} or path.name == ".env_template")
    }
    assert "virtuoso_bridge/virtuoso/schematic/cdf_param_filters.yaml" in expected
    skills = {
        path.relative_to(source.parent).as_posix(): path.read_bytes()
        for path in (source.parent / "skills").rglob("*")
        if path.is_file() and path.suffix in {".md", ".py"} and "__pycache__" not in path.parts
    }
    assert "skills/virtuoso/SKILL.md" in skills
    if artifact == "wheel":
        with zipfile.ZipFile(dist / f"virtuoso_bridge-{package_version}-py3-none-any.whl") as archive:
            names = set(archive.namelist())
            expected.update({f"virtuoso_bridge/{name}": data for name, data in skills.items()})
            for name, content in expected.items():
                assert name in names, f"wheel missing package file: {name}"
                assert archive.read(name) == content, f"wheel changed package file: {name}"
    else:
        with tarfile.open(dist / f"virtuoso_bridge-{package_version}.tar.gz", "r:gz") as archive:
            names = set(archive.getnames())
            members = {**{f"src/{name}": data for name, data in expected.items()}, **skills}
            for name, content in members.items():
                member = f"virtuoso_bridge-{package_version}/{name}"
                assert member in names, f"sdist missing package file: {name}"
                stream = archive.extractfile(member)
                assert stream is not None
                with stream:
                    assert stream.read() == content, f"sdist changed package file: {name}"


def test_wheel_serves_mcp_with_its_own_skills(tmp_path: Path) -> None:
    configured = os.environ.get("VB_TEST_DIST_DIR")
    if not configured:
        pytest.skip("set VB_TEST_DIST_DIR after uv build to check distributions")
    wheel = Path(configured) / f"virtuoso_bridge-{version('virtuoso-bridge')}-py3-none-any.whl"
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(tmp_path / "site")
    netlist = tmp_path / "dut.scs"
    netlist.write_text("simulator lang=spectre\nsubckt inv in out vdd vss\nends inv\n", encoding="utf-8")
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "resources/list", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "check_netlist", "arguments": {"file": str(netlist)}}},
    ]
    done = subprocess.run(
        [sys.executable, "-c", "from virtuoso_bridge.mcp_server import main; main()"],
        input="".join(json.dumps(request) + "\n" for request in requests),
        capture_output=True, text=True, timeout=60, cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(tmp_path / "site")},
    )
    assert done.returncode == 0, done.stderr
    resources, check = (json.loads(line)["result"] for line in done.stdout.splitlines())
    assert "virtuoso/SKILL.md" in json.dumps(resources)
    assert check["structuredContent"]["file"] == str(netlist.resolve()), check
