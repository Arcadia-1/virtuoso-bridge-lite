"""Interpreters the shipped daemon must run on."""

import os
import shutil
import sys

import pytest

PYTHON27 = os.environ.get("VB_TEST_WORKER_PYTHON") or shutil.which("python2.7")

DAEMON_PYTHONS = [
    pytest.param(sys.executable, id="py3"),
    pytest.param(PYTHON27, id="py27", marks=pytest.mark.skipif(
        PYTHON27 is None, reason="Python 2.7 is unavailable")),
]
