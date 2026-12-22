"""Shared helpers for Virtuoso edit context managers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from virtuoso_bridge.models import ExecutionStatus, VirtuosoResult
from virtuoso_bridge.virtuoso.basic.composition import compose_skill_script, protected_skill
from virtuoso_bridge.virtuoso.ops import escape_skill_string

if TYPE_CHECKING:
    from virtuoso_bridge import VirtuosoClient

# The editor's own cellview handle, and whether the editor opened it (rather
# than binding to a cellview a window already holds). Commands in the batch
# may rebind ``cv``, so the close uses this handle.
EDITOR_CV = "vbEditorCv"
EDITOR_OPENED = "vbEditorOpenedCv"


def require_editor_cellview(lib: str, cell: str, view: str) -> str:
    """SKILL failing fast when the target cellview could not be opened."""
    target = escape_skill_string(f"{lib}/{cell}/{view}")
    return f'unless(cv && dbValidP(cv) error("failed to open target cellview: {target}"))'


def remember_editor_cellview(*, opened: bool) -> str:
    """SKILL recording the editor's cellview right after it was bound."""
    flag = "t" if opened else EDITOR_OPENED
    return f"{EDITOR_CV} = cv {EDITOR_OPENED} = {flag}"


def save_editor_cellview() -> str:
    """SKILL saving the editor's own cellview and failing if ``dbSave`` returns nil."""
    return (
        f"progn(unless({EDITOR_CV} && dbValidP({EDITOR_CV}) "
        'error("editor cellview is not open")) '
        f'unless(dbSave({EDITOR_CV}) error("dbSave failed")) t)'
    )


def close_editor_cellview() -> str:
    """SKILL closing the cellview the editor opened, once it is saved.

    One dbClose balances the editor's one dbOpenCellViewByType: the edit
    lock is released, while a window that also holds the cellview keeps it.
    A cellview with unsaved changes is left open so nothing is discarded.
    """
    return (
        f"when({EDITOR_OPENED} && {EDITOR_CV} && dbValidP({EDITOR_CV}) "
        f"&& !{EDITOR_CV}~>modifiedButNotSaved dbClose({EDITOR_CV})) "
        f"{EDITOR_OPENED} = nil"
    )


def wrap_editor_batch(
    commands: list[str],
    *,
    keep_open: bool,
    extra_init: tuple[str, ...] = (),
    extra_cleanup: tuple[str, ...] = (),
) -> str:
    """Wrap an editor batch so the handle is closed, globals are reset, and errors are kept."""
    init_cmds = [f"{EDITOR_CV} = nil", f"{EDITOR_OPENED} = nil", *extra_init]
    body = compose_skill_script([*init_cmds, *commands])
    cleanup_cmds: list[str] = []
    if not keep_open:
        cleanup_cmds.append(close_editor_cellview())
    else:
        cleanup_cmds.append(f"{EDITOR_OPENED} = nil")
    cleanup_cmds.append(f"{EDITOR_CV} = nil")
    cleanup_cmds.extend(extra_cleanup)
    cleanup = f"progn({' '.join(cleanup_cmds)})"
    return protected_skill(body, cleanup)


def redraw_editor_windows() -> str:
    """SKILL repainting the windows that show the editor's cellview.

    Database edits do not repaint an open window: placed instances, wires
    and shapes stay invisible until something redraws it. Only windows of
    the edited cellview are touched, and only their drawing.
    """
    return (
        f"when({EDITOR_CV} && dbValidP({EDITOR_CV}) && isCallable('hiGetWindowList) "
        # w~>cellView, unlike geGetWindowCellView, prints no GE-2067 warning
        # into the CIW for windows that are not graphic editors.
        "foreach(vbWin hiGetWindowList() "
        f"when(vbWin~>cellView == {EDITOR_CV} "
        "errset(hiRedraw(vbWin) nil))))"
    )


def ensure_operation_response(response: Any, *, context: str) -> None:
    """Raise a consistent error when an edit batch fails.

    Under the shared-CIW guard, a failure carrying a request handle raises
    :class:`RequestRecoveryError` (so the caller can query the original
    request's receipt) and a dialog-blocked one :class:`DialogBlockedError`;
    both are RuntimeErrors, like the plain error otherwise raised.
    """
    if isinstance(response, VirtuosoResult):
        if response.status != ExecutionStatus.SUCCESS:
            errors = response.errors or ["unknown failure"]
            message = f"{context} failed: {errors[0]}"
            metadata = response.metadata or {}
            if metadata.get("request_handle"):
                from virtuoso_bridge.virtuoso.requests import RequestRecoveryError

                error: RuntimeError = RequestRecoveryError(response)
            elif metadata.get("dialog_guard"):
                from virtuoso_bridge.virtuoso.dialogs import DialogBlockedError

                error = DialogBlockedError(response)
            else:
                raise RuntimeError(message)
            error.args = (message,)
            raise error
        return

    if not response.get("ok", False):
        raise RuntimeError(f"{context} failed: {response.get('error', 'request failed')}")

    result = response.get("result", {})
    if result.get("status") != "success":
        errors = result.get("errors") or [result.get("status", "unknown failure")]
        raise RuntimeError(f"{context} failed: {errors[0]}")


class CellviewEditor:
    """State shared by the schematic, layout and symbol edit context managers."""

    default_view = ""

    def __init__(
        self,
        client: VirtuosoClient,
        lib: str,
        cell: str,
        view: str | None = None,
        mode: str = "a",
        timeout: int = 60,
        keep_open: bool = False,
    ) -> None:
        self.client = client
        self.keep_open = keep_open
        self.lib = lib
        self.cell = cell
        self.view = self.default_view if view is None else view
        self.mode = mode
        self.timeout = timeout
        self.commands: list[str] = []

    def add(self, skill_cmd: str) -> None:
        """Append a SKILL command to the batch."""
        self.commands.append(skill_cmd)
