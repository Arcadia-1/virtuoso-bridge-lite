"""SKILL builders for Cadence Virtuoso layout editing."""

from __future__ import annotations

import warnings
from pathlib import Path
from typing import Callable, Literal, TYPE_CHECKING

from virtuoso_bridge._lazy import lazy_exports
from virtuoso_bridge.virtuoso.layout.editor import LayoutEditor
from virtuoso_bridge.virtuoso.layout.reader import parse_layout_geometry_output
from virtuoso_bridge.virtuoso.layout.groups import (
    layout_create_fig_group, layout_create_group, layout_add_to_group,
    layout_remove_from_group, layout_transform_fig_group, layout_ungroup,
    layout_read_groups, parse_layout_groups_output,
)
from virtuoso_bridge.virtuoso.layout.ops import (
    layout_bind_current_or_open_cell_view,
    close_current_cellview,
    clear_current_layout,
    layout_clear_routing,
    layout_create_polygon,
    layout_delete_selected,
    layout_delete_cell,
    layout_delete_shapes_on_layer,
    layout_fit_view,
    layout_hide_layers,
    layout_highlight_net,
    layout_create_label,
    layout_create_simple_mosaic,
    layout_select_box,
    layout_set_active_lpp,
    layout_show_layers,
    layout_show_only_layers,
    layout_create_via_by_name,
    layout_find_via_def,
    layout_create_param_inst,
    layout_create_path,
    layout_create_rect,
    layout_list_shapes,
    layout_read_geometry,
    layout_read_summary,
    layout_create_via,
    layout_via_def_expr_from_name,
)
from virtuoso_bridge.virtuoso.layout.xstream import (
    XStreamExportRequest,
    XStreamLogResult,
    XStreamTranslatedStructure,
    parse_xstream_log,
    xstream_export_gds_skill,
)
from virtuoso_bridge.virtuoso.layout.bbox import (
    layout_diagnose_bbox, layout_recompute_bbox,
    parse_layout_bbox_output, parse_layout_bbox_recompute_output,
)

if TYPE_CHECKING:
    from virtuoso_bridge import VirtuosoClient
    from virtuoso_bridge.virtuoso.layout.streamout import (
        GdsExportReason,
        GdsExportResult,
        export_gds,
    )

# Large modules most callers never touch; loaded when one of their names is used.
__getattr__ = lazy_exports(__name__, {
    "streamout": (
        "GdsExportReason",
        "GdsExportResult",
        "export_gds",
    ),
})


class LayoutOps:
    """Attached to VirtuosoClient as ``client.layout``."""

    def __init__(self, owner: VirtuosoClient) -> None:
        self._owner = owner

    def create(
        self,
        lib: str,
        cell: str,
        view: str = "layout",
        timeout: int = 60,
        keep_open: bool = False,
    ) -> LayoutEditor:
        """Create a layout editor, replacing an existing view if present."""
        return LayoutEditor(
            self._owner, lib, cell, view=view, mode="w", timeout=timeout, keep_open=keep_open,
        )

    def modify(
        self,
        lib: str,
        cell: str,
        view: str = "layout",
        timeout: int = 60,
        keep_open: bool = False,
    ) -> LayoutEditor:
        """Open a layout editor in append mode without clearing its view."""
        return LayoutEditor(
            self._owner, lib, cell, view=view, mode="a", timeout=timeout, keep_open=keep_open,
        )

    def edit(
        self,
        lib: str,
        cell: str,
        view: str = "layout",
        mode: Literal["a", "w"] = "a",
        timeout: int = 60,
        keep_open: bool = False,
    ) -> LayoutEditor:
        """Deprecated compatibility wrapper for :meth:`create` / :meth:`modify`."""
        warnings.warn(
            "client.layout.edit() is deprecated; use create() or modify() explicitly.",
            DeprecationWarning,
            stacklevel=2,
        )
        return LayoutEditor(
            self._owner, lib, cell, view=view, mode=mode, timeout=timeout, keep_open=keep_open,
        )

    def export_gds(
        self,
        library: str,
        cell: str,
        output_path: str | Path,
        *,
        stream_map: str | Path,
        view: str = "layout",
        log_path: str | Path | None = None,
        timeout: float = 300.0,
        poll_interval: float = 0.5,
        skill_timeout: float = 30.0,
        finalization_reserve: float = 30.0,
        cleanup_policy: Literal["success", "always", "never"] = "success",
        recovery_hook: Callable[[], object] | None = None,
        object_map: str | Path | None = None,
    ) -> GdsExportResult:
        """Export one layout to GDS using XStream Out."""
        from virtuoso_bridge.virtuoso.layout.streamout import export_gds

        return export_gds(
            self._owner,
            library,
            cell,
            output_path,
            stream_map=stream_map,
            view=view,
            log_path=log_path,
            timeout=timeout,
            poll_interval=poll_interval,
            skill_timeout=skill_timeout,
            finalization_reserve=finalization_reserve,
            cleanup_policy=cleanup_policy,
            recovery_hook=recovery_hook,
            object_map=object_map,
        )


__all__ = [
    "layout_create_fig_group", "layout_create_group", "layout_add_to_group",
    "layout_remove_from_group", "layout_transform_fig_group", "layout_ungroup",
    "layout_read_groups", "parse_layout_groups_output",
    "LayoutOps",
    "LayoutEditor",
    "XStreamExportRequest",
    "XStreamTranslatedStructure",
    "XStreamLogResult",
    "GdsExportReason",
    "GdsExportResult",
    "xstream_export_gds_skill",
    "parse_xstream_log",
    "export_gds",
    "parse_layout_geometry_output",
    "layout_bind_current_or_open_cell_view",
    "close_current_cellview",
    "clear_current_layout",
    "layout_clear_routing",
    "layout_create_polygon",
    "layout_delete_selected",
    "layout_delete_cell",
    "layout_delete_shapes_on_layer",
    "layout_fit_view",
    "layout_hide_layers",
    "layout_highlight_net",
    "layout_create_param_inst",
    "layout_create_path",
    "layout_create_rect",
    "layout_create_label",
    "layout_create_simple_mosaic",
    "layout_select_box",
    "layout_set_active_lpp",
    "layout_show_layers",
    "layout_show_only_layers",
    "layout_create_via",
    "layout_list_shapes",
    "layout_read_geometry",
    "layout_read_summary",
    "layout_find_via_def",
    "layout_create_via_by_name",
    "layout_via_def_expr_from_name",
    "layout_diagnose_bbox", "layout_recompute_bbox",
    "parse_layout_bbox_output", "parse_layout_bbox_recompute_output",
]
