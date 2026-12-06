"""Opt-in refusal of in-process netlisting while cellviews have unsaved edits."""
from __future__ import annotations

import pytest

from virtuoso_bridge.virtuoso.maestro import writer
from virtuoso_bridge.virtuoso.schematic import netlist


class _Client:
    """Answers the unsaved-cellview probe; fails the test on any netlist request."""

    def __init__(self, unsaved: str):
        self.unsaved = unsaved
        self.calls: list[str] = []

    def execute_skill(self, skill, *, timeout=None, **kwargs):
        self.calls.append(skill)
        if "modifiedButNotSaved" in skill:
            return {"status": "success", "output": self.unsaved}
        raise AssertionError("a refused netlist request must not be sent")


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    monkeypatch.delenv("VB_REFUSE_UNSAVED_NETLIST", raising=False)


def test_off_by_default():
    assert netlist.unsaved_check_enabled() is False
    assert netlist.unsaved_check_enabled(None) is False


@pytest.mark.parametrize("value", ["1", "true", "YES", "on"])
def test_env_turns_it_on(monkeypatch, value):
    monkeypatch.setenv("VB_REFUSE_UNSAVED_NETLIST", value)
    assert netlist.unsaved_check_enabled() is True


def test_explicit_argument_beats_env(monkeypatch):
    monkeypatch.setenv("VB_REFUSE_UNSAVED_NETLIST", "1")
    assert netlist.unsaved_check_enabled(False) is False
    monkeypatch.setenv("VB_REFUSE_UNSAVED_NETLIST", "0")
    assert netlist.unsaved_check_enabled(True) is True


def test_export_refuses_when_asked(tmp_path):
    client = _Client('"lib/TB/schematic lib/SUB/layout"')
    with pytest.raises(netlist.UnsavedEditsError, match="lib/TB/schematic"):
        netlist.export_schematic_netlist(client, "lib", "TB", tmp_path / "out", refuse_unsaved=True)
    assert len(client.calls) == 1


def test_export_refuses_with_env(tmp_path, monkeypatch):
    monkeypatch.setenv("VB_REFUSE_UNSAVED_NETLIST", "1")
    with pytest.raises(netlist.UnsavedEditsError):
        netlist.export_schematic_netlist(_Client('"lib/TB/schematic"'), "lib", "TB", tmp_path / "out")


def test_corner_netlist_refuses_when_asked():
    client = _Client('"lib/TB/config"')
    with pytest.raises(netlist.UnsavedEditsError, match="Maestro test tran / c0"):
        writer.create_netlist_for_corner(client, "tran", "c0", "/tmp/n", refuse_unsaved=True)
    assert len(client.calls) == 1


@pytest.mark.parametrize("output", ['""', "nil"])
def test_nothing_unsaved_passes(output):
    netlist.refuse_unsaved_edits(_Client(output))
