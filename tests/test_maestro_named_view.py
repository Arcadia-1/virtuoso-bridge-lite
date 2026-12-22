"""A cell may hold several Maestro setup views; the helpers address one by name."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.skill_text import without_nil_check
from virtuoso_bridge.virtuoso.maestro import lifecycle, writer


class _Client:
    ssh_runner = None

    def __init__(self, output='"fnxSession4"'):
        self.calls: list[str] = []
        self.output = output

    def execute_skill(self, code, timeout=None, **kw):
        self.calls.append(without_nil_check(code))
        return SimpleNamespace(output=self.output, errors=[], ok=True, metadata={})


def test_open_session_names_view_and_mode():
    client = _Client()
    assert lifecycle.open_session(client, "L", "TB", "r", view="maestro_tran") == "fnxSession4"
    assert 'maeOpenSetup("L" "TB" "maestro_tran" ?mode "r")' in client.calls[0]


def test_open_session_defaults_are_unchanged():
    client = _Client()
    lifecycle.open_session(client, "L", "TB")
    assert 'maeOpenSetup("L" "TB" "maestro")' in client.calls[0]


def test_open_session_rejects_unknown_mode():
    with pytest.raises(ValueError):
        lifecycle.open_session(_Client(), "L", "TB", "w")


def test_find_session_matches_the_named_view_only(monkeypatch):
    windows = [
        {"session": "s1", "lib": "L", "cell": "TB", "view": "maestro"},
        {"session": "s2", "lib": "L", "cell": "TB", "view": "maestro_tran"},
    ]
    monkeypatch.setattr(lifecycle, "_get_session_windows", lambda client: windows)
    assert lifecycle._find_session_for_cell(_Client(), "L", "TB", "maestro_tran") == "s2"
    assert lifecycle._find_session_for_cell(_Client(), "L", "TB") == "s1"


def test_save_setup_names_the_view():
    client = _Client(output="t")
    writer.save_setup(client, "L", "TB", session="s2", view="maestro_tran")
    assert client.calls[0] == 'maeSaveSetup(?lib "L" ?cell "TB" ?view "maestro_tran" ?session "s2")'


def test_open_gui_with_history_uses_the_named_view():
    client = _Client(output="t")
    writer.open_maestro_gui_with_history(client, "L", "TB", history="Interactive.2", view="maestro_tran")
    assert 'deOpenCellView("L" "TB" "maestro_tran" "maestro" nil "r")' in client.calls[1]
    assert 'maeSaveSetup(?lib "L" ?cell "TB" ?view "maestro_tran")' in client.calls[-1]


def test_open_gui_with_history_detects_history_of_a_named_view():
    client = _Client(output='"/sim/TB/maestro_tran/results/maestro/Interactive.7/1/tran/psf"')
    assert writer.open_maestro_gui_with_history(client, "L", "TB", view="maestro_tran") == "Interactive.7"


def test_purge_covers_every_maestro_setup_view():
    client = _Client(output="t")
    lifecycle._purge_maestro_cellviews(client)
    assert 'cv~>cellViewType == "maestro"' in client.calls[0]
