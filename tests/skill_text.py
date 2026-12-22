"""Helpers for assertions on generated SKILL."""

from __future__ import annotations

import re

_REPORTED_NIL_RE = re.compile(
    r"let\(\(vbLog vbStart vbPort vbLine vbLines vbValue\) .*?"
    r"vbValue = (?P<call>.*?) unless\(vbValue when\(vbStart .*?\)\) vbValue\)", re.S)


def without_nil_check(code: str) -> str:
    """*code* with each ``reported_nil_skill(call)`` replaced by ``call``."""
    return _REPORTED_NIL_RE.sub(lambda m: m["call"], code)
