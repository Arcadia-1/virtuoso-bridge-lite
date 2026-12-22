"""A failing edit must reach the caller although cleanup code runs after it.

``dbClose()`` in a cleanup resets ``errset.errset``, so a batch that only wrapped
its commands in ``unwindProtect`` was reported as a success returning nil.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.test_recoverable_daemon import _import_daemon
from virtuoso_bridge.models import ExecutionStatus, VirtuosoResult
from virtuoso_bridge.virtuoso.basic.bridge import VirtuosoClient
from virtuoso_bridge.virtuoso.basic.composition import LOST_ERROR_MESSAGE, protected_skill
from virtuoso_bridge.virtuoso.layout.editor import LayoutEditor
from virtuoso_bridge.virtuoso.schematic import diagnostics, manifest, ops, params
from virtuoso_bridge.virtuoso.schematic.editor import SchematicEditor
from virtuoso_bridge.virtuoso.skill_output import is_single_complete_skill_list
from virtuoso_bridge.virtuoso.symbol.editor import SymbolEditor


def _is_one_balanced_form(skill: str) -> bool:
    text = skill.strip()
    return is_single_complete_skill_list(text[text.index("("):])


def _editor_script(editor_type) -> str:
    sent = []
    client = SimpleNamespace(execute_operations=lambda commands, **_: sent.extend(commands)
                             or VirtuosoResult(status=ExecutionStatus.SUCCESS))
    with editor_type(client, "L", "C", mode="w") as editor:
        editor.add("userEdit()")
    return sent[0]


SCRIPTS = {
    "layout": lambda: _editor_script(LayoutEditor),
    "schematic": lambda: _editor_script(SchematicEditor),
    "symbol": lambda: _editor_script(SymbolEditor),
    "instance": lambda: ops.schematic_create_inst_by_master_name("L", "C", "symbol", "I0", 0, 0, "R0"),
    "pin": lambda: ops.schematic_create_pin("A", 0, 0, "R0"),
    "pin at terminal": lambda: ops.schematic_create_pin_at_instance_term("I0", "A", "A"),
    "manifest pin": lambda: manifest._create_pin("A", (0, 0), "R0"),
    "check and save": lambda: diagnostics.schematic_check_save_diagnostics_skill("L", "C"),
    "CDF callbacks": lambda: params._RUN_CALLBACKS_ON_CV.format(slib="L", scell="C", inst="I0", params='"w"'),
}


@pytest.mark.parametrize("name", SCRIPTS)
def test_write_operations_record_the_error_before_cleanup(name: str) -> None:
    skill = SCRIPTS[name]()
    assert _is_one_balanced_form(skill)
    attempt = skill.index("vbGuardOk = errset(")
    recorded = skill.index("vbGuardErr = unless(vbGuardOk errset.errset)")
    assert attempt < recorded < skill.rindex("dbClose(") < skill.rindex("if(vbGuardOk then")


def test_protected_skill_is_one_form_and_nests() -> None:
    inner = protected_skill('error("a ) b")', "dbClose(x)")
    assert _is_one_balanced_form(inner)
    assert _is_one_balanced_form(protected_skill(inner, "dbClose(y)"))


def test_daemon_judges_a_file_by_errset_not_by_its_message(monkeypatch, tmp_path) -> None:
    daemon = _import_daemon(monkeypatch, tmp_path)
    assert daemon._MULTILINE_RESULT.startswith("if(_vb_eval_ok then car(_vb_eval_ok) else ")
    assert LOST_ERROR_MESSAGE in daemon._MULTILINE_RESULT
    assert _is_one_balanced_form(daemon._MULTILINE_RESULT)


def test_error_reply_without_a_message_is_still_an_explained_error() -> None:
    result = VirtuosoClient._parse_response("\x15nil", 0.0)
    assert result.status is ExecutionStatus.ERROR
    assert result.errors == [LOST_ERROR_MESSAGE]
    assert result.metadata["skill_error"] == "nil"
