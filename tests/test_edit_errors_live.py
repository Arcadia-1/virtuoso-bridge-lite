"""Failing edits on a real CIW; opt in with VB_RUN_LIFECYCLE_TESTS=1 and VB_TEST_VIRTUOSO."""

import pytest

from tests.test_daemon_lifecycle_live import pytestmark, sessions  # noqa: F401
from virtuoso_bridge.models import ExecutionStatus


def test_failing_edits_raise_their_own_message(sessions, tmp_path):
    session = sessions("edits")
    client = session["client"]
    assert session["evaluate"](f'ddCreateLib("VBERR" "{tmp_path / "library"}")') != "nil"

    for kind in ("schematic", "symbol", "layout"):
        editor = getattr(client, kind)
        with pytest.raises(RuntimeError, match=f"{kind} edit failed: broken 7"):
            with editor.create("VBERR", kind) as edit:
                edit.add('error("broken %d" 7)')

    with client.schematic.create("VBERR", "good") as edit:
        edit.add('dbCreateProp(cv "vbMark" "string" "kept")')
    # The cellview exists and is unchanged when the edit starts, so cleanup closes it.
    with pytest.raises(RuntimeError, match="car: argument #1 should be a list"):
        with client.schematic.modify("VBERR", "good") as edit:
            edit.add("car(5)")
    read = ('let((v) v=dbOpenCellViewByType("VBERR" "good" "schematic" "schematic" "r") '
            "unwindProtect(v~>vbMark dbClose(v)))")
    assert session["evaluate"](read) == '"kept"'


def test_cleanup_that_clears_the_message_still_reports_an_error(sessions):
    client = sessions("cleanup")["client"]
    for code in ('unwindProtect(error("lost") errset(t))', 'unwindProtect(\nerror("lost") errset(t))'):
        result = client.execute_skill(code)
        assert result.status is ExecutionStatus.ERROR
        assert "cleanup code cleared its message" in result.errors[0]
