"""One daemon source, driven end to end on Python 3 and on Python 2.7.

A stand-in for the CIW answers over the daemon's own pipes, so the bytes each
interpreter sends to Virtuoso and returns to the client can be compared.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from tests.daemon_pythons import DAEMON_PYTHONS
from virtuoso_bridge import VirtuosoClient
from virtuoso_bridge.models import ExecutionStatus

RESOURCES = Path(__file__).resolve().parents[1] / "src/virtuoso_bridge/virtuoso/basic/resources"
TOKEN = "ab" * 32

pytestmark = pytest.mark.skipif(
    sys.platform not in ("linux", "darwin"), reason="the daemon needs POSIX pipes and fcntl",
)


class _Ciw:
    """Reads commands from the daemon and answers with the queued frames."""

    def __init__(self, daemon: subprocess.Popen, tagged: bool) -> None:
        self.daemon, self.tagged = daemon, tagged
        self.replies: list[bytes] = []
        self.commands: list[bytes] = []
        self.files: list[bytes] = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        for command in self.daemon.stdout:
            tag = b""
            if self.tagged:
                tag, command = re.fullmatch(rb"vbtag:([0-9a-f]+) (.*)", command, re.S).groups()
            loaded = re.search(rb'load\("([^"]+)"\)', command)
            self.files.append(Path(loaded.group(1).decode()).read_bytes() if loaded else b"")
            self.commands.append(command)
            reply = self.replies.pop(0)
            self.daemon.stdin.write(reply[:1] + tag + reply[1:] + b"\x1e")
            self.daemon.stdin.flush()


@pytest.fixture(params=["ramic_bridge_daemon.py", "ramic_bridge_daemon_3.py", "ramic_bridge_daemon_27.py"])
def script(request) -> str:
    return request.param


@pytest.fixture(params=DAEMON_PYTHONS)
def python(request) -> str:
    return request.param


@pytest.fixture
def start(tmp_path, python, script):
    running = []

    def launch(*, tagged: bool = False):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        token = tmp_path / "token"
        token.write_text(TOKEN)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("RB_", "PYTHON"))}
        # Cadence environments often leave no UTF-8 locale.
        env.update(RB_TOKEN_PATH=str(token), LC_ALL="C", RB_REPLY_TAGS="1" if tagged else "0")
        daemon = subprocess.Popen(
            [python, str(RESOURCES / script), "127.0.0.1", str(port)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
        running.append(daemon)
        ciw = _Ciw(daemon, tagged)
        for _ in range(200):
            assert daemon.poll() is None, daemon.stderr.read().decode()
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                time.sleep(0.05)
        client = VirtuosoClient(port=port, daemon_token=TOKEN, timeout=10, log_to_ciw=False)
        return client, ciw

    yield launch
    for daemon in running:
        daemon.kill()
        daemon.wait(timeout=5)
        for stream in (daemon.stdin, daemon.stdout, daemon.stderr):
            stream.close()


@pytest.mark.parametrize("tagged", [False, True], ids=["untagged", "tagged"])
def test_requests_and_replies_keep_their_bytes(start, tagged) -> None:
    client, ciw = start(tagged=tagged)
    ciw.replies = [b"\x023", '\x02"r\u00e9ponse \u4e2d"'.encode(), '\x15pas trouv\u00e9'.encode()]

    assert client.execute_skill("1+2").output == "3"
    assert ciw.commands[0] == b"let(((__vb_r progn(1+2))) hiFlush() __vb_r)\n"

    code = 'x = "\u00e9 \u4e2d" ; note\nx'
    assert client.execute_skill(code).output == '"r\u00e9ponse \u4e2d"'
    assert b"errset(progn(\n" + code.encode() + b"\n) t)" in ciw.files[1]

    failed = client.execute_skill("bad()")
    assert failed.status is ExecutionStatus.ERROR and failed.errors == ["pas trouv\u00e9"]


def test_recoverable_request_returns_its_text(start) -> None:
    client, ciw = start()
    ciw.replies = ['\x02"\u00e9"'.encode()]
    caps = client._ensure_daemon_capabilities(time.monotonic() + 10)
    client.dialogs._target = SimpleNamespace(pid=caps["virtuoso_pid"])
    result = client.requests._execute('"\u00e9"', time.monotonic() + 10)
    assert result.output == '"\u00e9"', result
