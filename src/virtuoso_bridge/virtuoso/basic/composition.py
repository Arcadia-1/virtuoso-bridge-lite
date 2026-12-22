"""Thin composition helpers for bundling atomic SKILL operations."""

from __future__ import annotations

from typing import Iterable

def compose_skill_script(commands: Iterable[str], *, wrap_in_progn: bool = True) -> str:
    """Compose atomic SKILL commands into one executable script string."""
    normalized = [command.strip() for command in commands if command and command.strip()]
    if not normalized:
        raise ValueError("At least one SKILL command is required")
    if len(normalized) == 1 and not wrap_in_progn:
        return normalized[0]
    if len(normalized) == 1 and normalized[0].startswith("progn("):
        return normalized[0]
    body = "\n".join(normalized)
    if not wrap_in_progn:
        return body
    return f"progn(\n{body}\n)"


# Used when cleanup code has already cleared ``errset.errset``.
LOST_ERROR_MESSAGE = "SKILL error; cleanup code cleared its message, see the CIW"

_RAISE_GUARDED_ERROR = (
    "vbGuardMsg = nth(4 vbGuardErr) "
    'error("%s" if(vbGuardMsg && stringp(car(vbGuardMsg)) then '
    'strcat(if(substring(car(vbGuardMsg) 1 8) == "*Error* " '
    'then or(substring(car(vbGuardMsg) 9) "") else car(vbGuardMsg)) '
    'if(cdr(vbGuardMsg) then strcat(" - " buildString(mapcar('
    'lambda((vbGuardArg) sprintf(nil "%L" vbGuardArg)) cdr(vbGuardMsg)) " ")) else "")) '
    f'else "{LOST_ERROR_MESSAGE}"))'
)


def protected_skill(body: str, cleanup: str) -> str:
    """SKILL that runs *body*, always runs *cleanup*, and returns body's value.

    A plain ``unwindProtect(body cleanup)`` can hide body's error: ``dbClose()``
    and any other cleanup that uses ``errset`` resets ``errset.errset``, which is
    where a caller up the stack looks for the message. So the error is recorded
    before the cleanup and raised again after it.
    """
    return (
        "let((vbGuardOk vbGuardErr vbGuardMsg) "
        f"unwindProtect(progn(vbGuardOk = errset(progn({body}) nil) "
        f"vbGuardErr = unless(vbGuardOk errset.errset)) {cleanup}) "
        f"if(vbGuardOk then car(vbGuardOk) else {_RAISE_GUARDED_ERROR}))"
    )


# SKILL locals the two fragments below use.
CIW_LOG_LOCALS = "vbLog vbStart vbPort vbLine vbLines"

# Remember where CDS.log ends now.
CIW_LOG_START = (
    "when(isCallable('hiGetLogFileName) && isCallable('hiFlushLogFile) "
    "hiFlushLogFile() vbLog = hiGetLogFileName() "
    "when(vbLog && isFile(vbLog) vbStart = fileLength(vbLog))) "
)


def ciw_log_lines(test: str) -> str:
    """SKILL leaving in ``vbLines`` (newest first) the CDS.log lines written
    since :data:`CIW_LOG_START` for which *test*, a SKILL condition on
    ``vbLine``, holds."""
    return (
        "when(vbStart hiFlushLogFile() vbPort = infile(vbLog) "
        "when(vbPort fileSeek(vbPort vbStart 0) "
        f"while(gets(vbLine vbPort) when({test} "
        'vbLines = cons(car(parseString(vbLine "\\n")) vbLines))) '
        "close(vbPort))) "
    )


def reported_nil_skill(call: str) -> str:
    """SKILL that runs *call* and raises an error when it returns nil.

    Many ``mae*`` functions report a refused change only by returning nil and
    printing the reason in the CIW; that reason becomes the error's text.
    """
    name = call.split("(", 1)[0].strip()
    lines = ciw_log_lines('pcreMatchp("(ERROR|WARNING) [(]|[*]Error[*]" vbLine)')
    return (
        f"let(({CIW_LOG_LOCALS} vbValue) {CIW_LOG_START}"
        f"vbValue = {call} "
        f"unless(vbValue {lines}"
        # Each CDS.log line starts with a two-character type tag and a space.
        f'error("%s" strcat("{name} returned nil: " if(vbLines '
        'buildString(mapcar(lambda((vbText) substring(vbText 4)) reverse(vbLines)) " | ") '
        '"no reason was printed in the CIW")))) vbValue)'
    )
