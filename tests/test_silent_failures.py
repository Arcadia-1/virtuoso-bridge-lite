"""Failures that used to look like success, or to hang until a timeout.

Each case was seen on a private IC25.1 session (Rocky Linux 9).
"""

from __future__ import annotations

import importlib.util
import os
import stat
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from virtuoso_bridge import cli
from virtuoso_bridge.models import ExecutionStatus, VirtuosoResult
from virtuoso_bridge.runtime_paths import make_private_dirs
from virtuoso_bridge.transport import tunnel as tunnel_module
from virtuoso_bridge.virtuoso import ops
from virtuoso_bridge.virtuoso.basic.bridge import VirtuosoClient
from virtuoso_bridge.virtuoso.basic.composition import reported_nil_skill
from virtuoso_bridge.virtuoso.dialogs import DialogBlockedError, DialogInspection, DialogTarget
from virtuoso_bridge.virtuoso.maestro import lifecycle, monte_carlo, writer
from virtuoso_bridge.virtuoso.maestro.reader.state import MaestroSessionState
from virtuoso_bridge.virtuoso.snapshot import classify_window

ROOT = Path(__file__).resolve().parents[1]
posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")


def _balanced(code: str) -> bool:
    depth, in_string, escaped = 0, False, False
    for ch in code:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0 and not in_string


# -- Maestro calls that answer nil -----------------------------------------

def test_a_refused_maestro_change_is_an_error_with_the_ciw_reason() -> None:
    code = reported_nil_skill('maeSetParameter("gpar" "3")')
    assert _balanced(code)
    assert 'vbValue = maeSetParameter("gpar" "3")' in code
    assert 'error("%s" strcat("maeSetParameter returned nil: "' in code


@pytest.mark.parametrize("change", [
    lambda c: writer.create_test(c, "T", lib="L", cell="C"),
    lambda c: writer.set_design(c, "T", lib="L", cell="C"),
    lambda c: writer.set_analysis(c, "T", "ac"),
    lambda c: writer.set_analysis(c, "T", "ac", options='(("start" "1"))'),
    lambda c: writer.add_output(c, "O", "T", expr="1"),
    lambda c: writer.add_output(c, "O", "T", expr="1", replace=True),
    lambda c: writer.set_spec(c, "O", "T", gt="1"),
    lambda c: writer.set_var(c, "v", "1"),
    lambda c: writer.set_parameter(c, "L/C/schematic/R0/r", "1"),
    lambda c: writer.set_env_option(c, "T", "(())"),
    lambda c: writer.set_sim_option(c, "T", "(())"),
    lambda c: writer.set_corner(c, "Hot"),
    lambda c: writer.load_corners(c, "/c.csv"),
    lambda c: writer.set_current_run_mode(c, "Monte Carlo Sampling"),
    lambda c: writer.set_job_control_mode(c, "LSCS"),
    lambda c: writer.create_netlist_for_corner(c, "T", "Nominal", "/n"),
    lambda c: writer.write_script(c, "/s.il"),
    lambda c: writer.migrate_adel_to_maestro(c, "L", "C", "state1"),
    lambda c: writer.migrate_adexl_to_maestro(c, "L", "C"),
    lambda c: writer.save_setup(c, "L", "C"),
])
def test_every_maestro_setter_checks_for_nil(change) -> None:
    sent: list[str] = []

    class Client:
        def execute_skill(self, code, **kwargs):
            sent.append(code)
            return SimpleNamespace(errors=[], output="t")

    change(Client())
    assert "returned nil: " in sent[-1] and _balanced(sent[-1])


def test_maestro_values_are_plain_text_and_unset_is_none() -> None:
    def client(output):
        return SimpleNamespace(execute_skill=lambda code, **kw: SimpleNamespace(errors=[], output=output))

    assert writer.get_var(client('"1p,100f"'), "c") == "1p,100f"
    assert writer.get_parameter(client('"VAR(\\"r\\")"'), "L/C/schematic/R0/r") == 'VAR("r")'
    assert writer.get_var(client("nil"), "c") is None


# -- opening a view that does not exist ------------------------------------

def test_opening_a_window_checks_the_view_before_virtuoso_can_show_a_dialog() -> None:
    code = ops.open_window("L", "typo", view="layout")
    assert _balanced(code)
    assert code.index("cellview not found") < code.index("geOpen(")
    assert "cellview not found" not in ops.open_window("L", "new", view="layout", mode="w")


def test_open_gui_session_refuses_a_missing_view_before_closing_anything(monkeypatch) -> None:
    touched: list[str] = []
    monkeypatch.setattr(lifecycle, "_close_background_sessions", lambda client: touched.append("background"))
    client = SimpleNamespace(execute_skill=lambda code, **kw: SimpleNamespace(
        errors=["cellview not found: L/typo/maestro"], output=""))
    with pytest.raises(RuntimeError, match="cellview not found: L/typo/maestro.*open_session"):
        lifecycle.open_gui_session(client, "L", "typo")
    assert touched == []


# -- a dialog raised while a run starts ------------------------------------

class _Dialogs:
    enabled = False

    def __init__(self, *titles: str) -> None:
        self.titles = titles

    def probe(self, *, timeout):
        return DialogInspection(
            status="blocked" if self.titles else "clear",
            target=DialogTarget(pid=7, display=":1", ciw_window="0x1"),
            dialogs=[{"title": title, "window_id": "0x2"} for title in self.titles],
        )


def _start(monkeypatch, start, *titles: str, limit: float = 60.0) -> str:
    monkeypatch.setattr(writer, "_START_PROBE_INTERVAL", 0.02)
    monkeypatch.setattr(writer, "_START_BLOCKED_LIMIT", limit)
    return writer._start_watching_dialogs(start, _Dialogs(*titles), session="s1", marker="/tmp/m")


def test_an_ade_question_ends_the_wait_for_the_start(monkeypatch) -> None:
    release = threading.Event()
    began = time.monotonic()
    with pytest.raises(DialogBlockedError, match="has not started.*ADE Assembler Message 1610") as caught:
        _start(monkeypatch, lambda: release.wait(20), "ADE Assembler Message 1610")
    release.set()
    assert time.monotonic() - began < 10
    metadata = caught.value.result.metadata
    assert metadata["outcome"] == "unknown" and metadata["maestro_phase"] == "simulation_start"


def test_a_progress_box_does_not_end_the_wait_early(monkeypatch) -> None:
    def start() -> str:
        time.sleep(0.3)
        return "Interactive.0"

    assert _start(monkeypatch, start, "Netlisting") == "Interactive.0"
    with pytest.raises(DialogBlockedError, match="Netlisting"):
        _start(monkeypatch, lambda: time.sleep(1), "Netlisting", limit=0.1)


def test_the_start_error_itself_is_raised(monkeypatch) -> None:
    def start() -> str:
        raise RuntimeError("no such session")

    with pytest.raises(RuntimeError, match="no such session"):
        _start(monkeypatch, start)


# -- the "*" in an ADE title follows a save with a delay --------------------

def _dirty_then_clean(reads: int):
    states = iter([True] * reads)
    return lambda: next(states, False)


def test_close_waits_for_a_save_to_show_in_the_title(monkeypatch) -> None:
    unsaved = _dirty_then_clean(3)
    monkeypatch.setattr(lifecycle, "_get_session_windows", lambda client: [
        {"session": "s1", "modified": unsaved()}])
    assert lifecycle._windows_once_clean(object(), "s1")[0]["modified"] is False


def _closing(monkeypatch, *modified: bool) -> tuple[SimpleNamespace, list[str]]:
    reads = iter(modified)
    sent: list[str] = []
    monkeypatch.setattr(lifecycle, "CHANGED_TITLE_WAIT", 0.0)
    monkeypatch.setattr(lifecycle, "_get_session_windows", lambda client: [
        {"session": "s1", "mode": "editing", "modified": next(reads), "window_num": 3,
         "lib": "L", "cell": "C", "view": "maestro"}])
    monkeypatch.setattr(lifecycle, "_purge_maestro_cellview", lambda *args, **kwargs: None)
    monkeypatch.setattr(lifecycle, "_close_gui_window", lambda client, window, **kwargs: sent.append(
        f"close modified={window['modified']}"))
    return SimpleNamespace(execute_skill=lambda code, **kwargs: sent.append(code) or SimpleNamespace(
        errors=[], output="t")), sent


def test_close_saves_a_change_the_title_does_not_show_yet(monkeypatch) -> None:
    client, sent = _closing(monkeypatch, False, False)
    lifecycle.close_gui_session(client, "s1", save=True)
    assert sent == ['maeSaveSetup(?session "s1")', "close modified=False"]


def test_close_without_saving_rereads_a_title_that_looks_clean(monkeypatch) -> None:
    client, sent = _closing(monkeypatch, False, True)
    lifecycle.close_gui_session(client, "s1", save=False)
    assert sent == ["close modified=True"]


def test_monte_carlo_setup_accepts_a_session_saved_just_before(monkeypatch) -> None:
    unsaved = _dirty_then_clean(2)
    monkeypatch.setattr(monte_carlo, "list_session_states", lambda client, timeout: [MaestroSessionState(
        context="gui", access="editing", session="s1", unsaved=unsaved(), source="window_title")])
    assert monte_carlo._mutable_session_state(object(), "s1", timeout=5).unsaved is False


def test_unsaved_changes_are_still_refused(monkeypatch) -> None:
    monkeypatch.setattr(monte_carlo, "SAVED_TITLE_WAIT", 0.05)
    monkeypatch.setattr(monte_carlo, "list_session_states", lambda client, timeout: [MaestroSessionState(
        context="gui", access="editing", session="s1", unsaved=True, source="window_title")])
    with pytest.raises(monte_carlo.MaestroMonteCarloError, match="unsaved"):
        monte_carlo._mutable_session_state(object(), "s1", timeout=5)


# -- windows ----------------------------------------------------------------

def test_the_viva_tip_window_is_not_a_blocking_dialog() -> None:
    spec = importlib.util.spec_from_file_location(
        "x11_helper", ROOT / "src/virtuoso_bridge/resources/x11_dismiss_dialog.py")
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)

    def counts(title: str) -> bool:
        record = {"id": "0x2", "title": title, "class": ["virtuoso", "virtuoso"], "mapped": True,
                  "modal": True, "geometry": {"w": 405, "h": 425, "x": 0, "y": 0}}
        return helper._is_inspection_dialog(record, helper._inspection_classification(record))

    assert not counts("ViVA Graph Tip")
    assert counts("Not Found")


def test_symbol_windows_are_recognised() -> None:
    title = "Virtuoso® Studio Symbol Editor L Reading: analogLib res symbol"
    assert classify_window(title) == "symbol"


# -- local mode and state directories ---------------------------------------

def test_verify_tunnel_does_not_call_local_mode_a_dead_tunnel(monkeypatch) -> None:
    client = VirtuosoClient()
    client._tunnel = SimpleNamespace(_ssh_runner=None, is_tunnel_alive=False)
    monkeypatch.setattr(client, "execute_skill", lambda *a, **k: VirtuosoResult(
        status=ExecutionStatus.SUCCESS, output="2"))
    report = client.verify_tunnel()
    client._tunnel = None
    assert report["tunnel_process_alive"] is None
    assert "local mode" in report["summary"] and "DEAD" not in report["summary"]


def test_a_local_transfer_to_the_same_path_succeeds(tmp_path) -> None:
    file = tmp_path / "top.gds"
    file.write_text("data", encoding="utf-8")
    client = VirtuosoClient()
    assert client.upload_file(file, str(file)).ok
    assert client.download_file(str(file), file).ok
    assert file.read_text(encoding="utf-8") == "data"


@posix_only
def test_state_directories_stay_private_under_umask_002(tmp_path) -> None:
    previous = os.umask(0o002)
    try:
        make_private_dirs(tmp_path / ".local" / "state" / "virtuoso_bridge")
    finally:
        os.umask(previous)
    for directory in (".local", ".local/state", ".local/state/virtuoso_bridge"):
        assert stat.S_IMODE((tmp_path / directory).stat().st_mode) == 0o700


@posix_only
def test_start_names_an_unsafe_directory_instead_of_exiting_quietly(tmp_path, monkeypatch, capsys) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o775)
    monkeypatch.setenv("VB_STATE_DIR", str(shared / "state"))
    monkeypatch.setenv("VB_REMOTE_HOST", "localhost")
    monkeypatch.setenv("VB_REMOTE_PORT", "45999")
    monkeypatch.setenv("VB_LOCAL_PORT", "45999")
    monkeypatch.setattr(tunnel_module.SSHClient, "ensure_local_setup", lambda self: pytest.fail("setup ran"))
    assert cli._start_one_profile(None) == 1
    output = capsys.readouterr().out
    assert f"{shared} (mode 775)" in output and f"chmod go-w {shared}" in output


# -- Spectre example netlists -----------------------------------------------

def test_example_netlists_take_the_models_from_the_environment(monkeypatch) -> None:
    spec = importlib.util.spec_from_file_location("example_result_io", ROOT / "examples/02_spectre/_result_io.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "load_vb_env", lambda: None)
    text = 'include "/old/toplevel.scs" section=TOP_TT\nahdl_include "a.va"\n'
    monkeypatch.delenv("VB_PDK_SPECTRE_INCLUDE", raising=False)
    assert module.use_pdk_models(text) == text
    monkeypatch.setenv("VB_PDK_SPECTRE_INCLUDE", "/pdk/top.scs")
    assert module.use_pdk_models(text) == 'include "/pdk/top.scs" section=TOP_TT\nahdl_include "a.va"\n'
