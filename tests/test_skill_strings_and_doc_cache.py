"""SKILL string decoding, and the documentation cache leaving user files alone."""

from __future__ import annotations

from pathlib import Path, PurePosixPath

import pytest

from virtuoso_bridge import VirtuosoClient, decode_skill_output
from virtuoso_bridge.transport.ssh import CommandResult

FINDER_ROOT = "/cad/ic/doc/finder/SKILL"


@pytest.mark.parametrize(("raw", "expected"), [
    (r'"C:\\new\\table"', r"C:\new\table"),
    (r'"say \"hi\""', 'say "hi"'),
    (r'"a\nb"', "a\nb"),
    ('""', ""),
    (None, ""),
    ("nil", "nil"),
    ("t", "t"),
    ("42", "42"),
    (r'("a\\n" "b")', r'("a\\n" "b")'),
])
def test_decode_skill_output_reads_one_skill_string(raw, expected) -> None:
    assert decode_skill_output(raw) == expected


class _DocsRunner:
    """Downloads like SSHRunner: a finished transfer replaces the target."""

    host = "docs-host"

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail

    def download(self, remote_path, local_path, recursive=False, timeout=None) -> CommandResult:
        if self.fail:
            return CommandResult(1, "", "network down")
        local_path = Path(local_path)
        if recursive:
            if local_path.exists():
                import shutil
                shutil.rmtree(local_path)
            local_path.mkdir(parents=True)
            (local_path / "database.fnd").write_text(
                '("dbCreateRect"\n"dbCreateRect(d_cellView)"\n"Creates a rectangle.")\n', encoding="utf-8")
        elif str(remote_path).endswith(".tgf"):
            local_path.write_text("dbCreateRect $skdfref/rect.html NULL HTML\n", encoding="utf-8")
        else:
            local_path.write_text("<html><body><p>Creates a rectangle.</p></body></html>", encoding="utf-8")
        return CommandResult(0, "", "")


@pytest.fixture
def docs_client(monkeypatch):
    def make(**options) -> VirtuosoClient:
        runner = _DocsRunner(**options)
        monkeypatch.setattr(VirtuosoClient, "docs_runner", property(lambda self: runner))
        monkeypatch.setattr(VirtuosoClient, "_skill_finder_cache_host", lambda self: runner.host)
        monkeypatch.setattr(
            VirtuosoClient, "_discover_remote_finder_root", lambda self, _runner: PurePosixPath(FINDER_ROOT))
        return VirtuosoClient()
    return make


@pytest.fixture
def own_files(tmp_path: Path) -> Path:
    folder = tmp_path / "notes"
    (folder / "more_info").mkdir(parents=True)
    (folder / "thesis.txt").write_text("keep", encoding="utf-8")
    (folder / "more_info" / "mine.txt").write_text("keep", encoding="utf-8")
    return folder


def _assert_untouched(folder: Path) -> None:
    assert (folder / "thesis.txt").read_text(encoding="utf-8") == "keep"
    assert (folder / "more_info" / "mine.txt").read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("fail", [False, True])
def test_cache_dir_keeps_files_already_there(docs_client, own_files: Path, fail: bool) -> None:
    client = docs_client(fail=fail)

    found = client.find_skill("dbCreateRect", mode="exact", cache_dir=own_files)
    more = client.get_skill_more_info("dbCreateRect", cache_dir=own_files)

    assert bool(found) is not fail
    assert (more is not None) is not fail
    _assert_untouched(own_files)


def test_failed_refresh_keeps_the_previous_database(docs_client, tmp_path: Path, monkeypatch) -> None:
    assert docs_client().find_skill("dbCreateRect", mode="exact", cache_dir=tmp_path)
    broken = docs_client(fail=True)
    monkeypatch.setattr(
        VirtuosoClient, "_discover_remote_finder_root", lambda self, _runner: PurePosixPath("/cad/new/doc/finder/SKILL"))
    assert broken.find_skill("dbCreateRect", mode="exact", cache_dir=tmp_path) == []
    assert list(tmp_path.rglob("database.fnd"))


def test_failed_download_is_not_reported_as_no_match(docs_client, tmp_path: Path) -> None:
    client = docs_client(fail=True)
    with pytest.raises(RuntimeError, match="network down"):
        client.find_skill("dbCreateRect", cache_dir=tmp_path, missing_ok=False)
    with pytest.raises(RuntimeError, match="network down"):
        client.get_skill_more_info("dbCreateRect", cache_dir=tmp_path, missing_ok=False)
