"""Maestro run guard: background-session runs, runaway logging helpers, strict one-run mode."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from virtuoso_bridge import VirtuosoClient
from virtuoso_bridge.models import ExecutionStatus, VirtuosoResult
from virtuoso_bridge.virtuoso.maestro import guard, writer
from virtuoso_bridge.virtuoso.maestro.guard import MaestroRunRefused, maestro_run_refusal


class _Client:
    ssh_runner = None
    gui_runner = None

    def __init__(self):
        self.calls: list[str] = []

    def execute_skill(self, code, timeout=None, **kwargs):
        self.calls.append(code)
        return SimpleNamespace(output="t", errors=[], metadata={})


@pytest.fixture
def host(monkeypatch):
    """Fake GUI host: no runs in progress, healthy helpers."""
    state = SimpleNamespace(busy=[], problems=[])
    monkeypatch.setattr(guard, "runs_in_progress", lambda client: state.busy)
    monkeypatch.setattr(guard, "check_logging_helpers", lambda client: state.problems)
    monkeypatch.delenv("VB_MAESTRO_GUARD", raising=False)
    return state


RUN = 'maeRunSimulation(?session "fnxSession3" ?callback "cb")'


def test_guard_sends_no_skill(host):
    client = _Client()
    assert maestro_run_refusal(client, RUN) is None
    assert maestro_run_refusal(client, 'maeOpenSetup("L" "C" "maestro")') is None
    assert client.calls == []


def test_open_and_run_in_one_request_is_refused(host):
    code = 'let((s) s=maeOpenSetup("L" "C" "maestro" ?mode "a") maeRunSimulation(?session s))'
    assert "background session" in maestro_run_refusal(_Client(), code)


def test_concurrent_runs_are_allowed_by_default(host):
    host.busy = ["777"]
    assert maestro_run_refusal(_Client(), RUN) is None


def test_strict_mode_allows_one_run_at_a_time(host, monkeypatch):
    host.busy = ["777"]
    monkeypatch.setenv("VB_MAESTRO_GUARD", "strict")
    assert "one run at a time" in maestro_run_refusal(_Client(), RUN)


def test_runaway_helper_blocks_new_runs(host):
    host.problems = ["maeLoggingservice pid 1 started without a results path: /l/LoggingService54.log"]
    assert "runaway" in maestro_run_refusal(_Client(), RUN)


def test_failed_host_check_does_not_block(host, monkeypatch):
    def broken(client):
        raise OSError("ssh down")
    monkeypatch.setattr(guard, "check_logging_helpers", broken)
    assert maestro_run_refusal(_Client(), RUN) is None


def test_guard_off(host, monkeypatch):
    monkeypatch.setenv("VB_MAESTRO_GUARD", "off")
    code = 'let((s) s=maeOpenSetup("L" "C" "m") maeRunSimulation(?session s))'
    assert maestro_run_refusal(_Client(), code) is None


def test_logging_helper_report(monkeypatch):
    lines = ("11\t5000\t0\t/l/LoggingService2.log\n"
             "12\t900\t1\t/l/LoggingService54.log\n"
             "13\t200000000\t0\t/l/LoggingService60.log\n")
    monkeypatch.setattr(guard, "_host_shell", lambda client, cmd, timeout=15: lines)
    problems = guard.check_logging_helpers(_Client())
    assert len(problems) == 2
    assert "pid 12 started without a results path" in problems[0]
    assert "pid 13 log is 200 MB" in problems[1]


def test_execute_skill_does_not_send_a_refused_run(monkeypatch):
    client = VirtuosoClient.local(port=1) if hasattr(VirtuosoClient, "local") else None
    if client is None:
        pytest.skip("no local client constructor")
    monkeypatch.setattr(guard, "maestro_run_refusal", lambda c, code: "refused for test")
    sent = []
    monkeypatch.setattr(type(client), "_execute_skill_unguarded",
                        lambda self, *a, **k: sent.append(a) or VirtuosoResult(status=ExecutionStatus.SUCCESS))
    result = client.execute_skill('maeRunSimulation(?session "x")')
    assert result.status == ExecutionStatus.ERROR
    assert result.metadata["maestro_run_guard"] and result.metadata["request_sent"] is False
    assert sent == []


def test_run_simulation_raises_maestro_run_refused():
    refused = VirtuosoResult(status=ExecutionStatus.ERROR, errors=["no background runs"],
                             metadata={"maestro_run_guard": True, "request_sent": False})
    client = SimpleNamespace(execute_skill=lambda code, **kw: refused, _timeout=5)
    with pytest.raises(MaestroRunRefused, match="no background runs"):
        writer._q(client, 'maeRunSimulation(?session "x")')
