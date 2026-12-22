"""SKILL builders for Cadence Virtuoso schematic editing."""

from __future__ import annotations

import warnings
from pathlib import Path
from typing import Any, Literal, TYPE_CHECKING

from virtuoso_bridge._lazy import lazy_exports
from virtuoso_bridge.virtuoso.schematic.editor import SchematicEditor
from virtuoso_bridge.virtuoso.schematic.ops import (
    schematic_check,
    schematic_create_net_expression,
    schematic_create_inst,
    schematic_create_inst_by_master_name,
    schematic_create_pin,
    schematic_create_pin_at_instance_term,
    schematic_create_wire_between_instance_terms,
    schematic_wire_instance_terms_labeled,
    pin_anchored_label_placement,
    schematic_create_net_stub,
    schematic_label_instance_term,
    schematic_label_instance_term_offset,
    schematic_create_wire,
    schematic_create_wire_label,
    schematic_set_netset_property,
)
from virtuoso_bridge.virtuoso.schematic.netlist import (
    NetlistImportResult,
    SchematicNetlistExportResult,
    classify_netlist_import_log,
    export_schematic_netlist,
    import_netlist_schematic,
    parse_netlist_import_output,
    schematic_export_netlist_skill,
    schematic_import_netlist_skill,
)
from virtuoso_bridge.virtuoso.schematic.diagnostics import (
    CheckSaveStatus,
    DiagnosticSeverity,
    SchematicCheckSaveResult,
    SchematicDiagnostic,
    check_and_save_schematic,
    schematic_check_save_diagnostics_skill,
)

if TYPE_CHECKING:
    from virtuoso_bridge import VirtuosoClient
    from virtuoso_bridge.virtuoso.schematic.planner import (
        ConstraintDiagnostic,
        ConstraintLevel,
        ConstraintStrength,
        DeviceKind,
        DifferentialPairConstraint,
        GridPlacement,
        GridPositionConstraint,
        PlannedInstance,
        PlannedPin,
        ReadbackMismatch,
        SchematicInstanceSpec,
        SchematicPinSpec,
        SchematicPlan,
        SchematicPlanRequest,
        SchematicPlanner,
        SchematicPlannerConfig,
        SchematicPlanningError,
        SchematicReadbackReport,
        infer_device_kind,
    )
    from virtuoso_bridge.virtuoso.schematic.exact_geometry import (
        ExactGeometryConfig,
        orient_offset,
        pin_orientation,
        solve_exact_geometry,
        source_orientation,
    )
    from virtuoso_bridge.virtuoso.schematic.manifest import (
        apply_terminal_escape_detours,
        capture_import_result,
        capture_schematic_cell,
        import_manifest_circuit,
        import_schematic_manifest,
        load_process_map,
        load_schematic_manifest,
        plan_manifest_circuit,
        prepare_schematic_for_process,
        validate_process_master_offsets,
        verify_manifest_circuit,
    )

# Large modules most callers never touch; loaded when one of their names is used.
__getattr__ = lazy_exports(__name__, {
    "planner": (
        "ConstraintDiagnostic",
        "ConstraintLevel",
        "ConstraintStrength",
        "DeviceKind",
        "DifferentialPairConstraint",
        "GridPlacement",
        "GridPositionConstraint",
        "PlannedInstance",
        "PlannedPin",
        "ReadbackMismatch",
        "SchematicInstanceSpec",
        "SchematicPinSpec",
        "SchematicPlan",
        "SchematicPlanRequest",
        "SchematicPlanner",
        "SchematicPlannerConfig",
        "SchematicPlanningError",
        "SchematicReadbackReport",
        "infer_device_kind",
    ),
    "exact_geometry": (
        "ExactGeometryConfig",
        "orient_offset",
        "pin_orientation",
        "solve_exact_geometry",
        "source_orientation",
    ),
    "manifest": (
        "apply_terminal_escape_detours",
        "capture_import_result",
        "capture_schematic_cell",
        "import_manifest_circuit",
        "import_schematic_manifest",
        "load_process_map",
        "load_schematic_manifest",
        "plan_manifest_circuit",
        "prepare_schematic_for_process",
        "validate_process_master_offsets",
        "verify_manifest_circuit",
    ),
})


class _UseReaderDefault:
    """Sentinel type that preserves the standalone reader's default filtering."""


_USE_READER_DEFAULT = _UseReaderDefault()


class SchematicOps:
    """Attached to VirtuosoClient as ``client.schematic``."""

    def __init__(self, owner: VirtuosoClient) -> None:
        self._owner = owner

    def create(
        self,
        lib: str,
        cell: str,
        view: str = "schematic",
        timeout: int = 60,
        keep_open: bool = False,
    ) -> SchematicEditor:
        """Create a schematic editor, replacing an existing view if present.

        This is intentionally destructive: Cadence mode ``"w"`` recreates
        the target cellview. Use :meth:`modify` for an existing schematic.
        """
        return SchematicEditor(
            self._owner, lib, cell, view=view, mode="w", timeout=timeout, keep_open=keep_open,
        )

    def modify(
        self,
        lib: str,
        cell: str,
        view: str = "schematic",
        timeout: int = 60,
        keep_open: bool = False,
    ) -> SchematicEditor:
        """Open a schematic editor in append mode without clearing its view."""
        return SchematicEditor(
            self._owner, lib, cell, view=view, mode="a", timeout=timeout, keep_open=keep_open,
        )

    def edit(
        self,
        lib: str,
        cell: str,
        view: str = "schematic",
        mode: Literal["a", "w"] = "a",
        timeout: int = 60,
        keep_open: bool = False,
    ) -> SchematicEditor:
        """Deprecated compatibility wrapper for :meth:`create` / :meth:`modify`.

        ``edit()`` now defaults to safe append mode. Choose ``create()`` or
        ``modify()`` explicitly so overwrite intent is visible at the call site.
        """
        warnings.warn(
            "client.schematic.edit() is deprecated; use create() or modify() explicitly.",
            DeprecationWarning,
            stacklevel=2,
        )
        return SchematicEditor(
            self._owner, lib, cell, view=view, mode=mode, timeout=timeout, keep_open=keep_open,
        )

    def read(
        self,
        lib: str | None = None,
        cell: str | None = None,
        *,
        include_positions: bool = False,
        include_param_evidence: bool = False,
        param_filters: str | Path | None | _UseReaderDefault = _USE_READER_DEFAULT,
        timeout: int = 300,
    ) -> dict[str, Any]:
        """Read schematic topology, pins, nets, parameters, and optional geometry.

        This is the client-bound form of the legacy :func:`read_schematic`
        function and preserves its default CDF parameter filtering. Passing
        ``param_filters=None`` disables parameter-name filtering; compact
        value limits still apply.
        ``include_param_evidence=True`` also returns unfiltered explicit
        instance properties and CDF values separately, without evaluating them.
        """
        from virtuoso_bridge.virtuoso.schematic.reader import read_schematic

        kwargs: dict[str, Any] = {
            "include_positions": include_positions,
            "timeout": timeout,
        }
        if not isinstance(param_filters, _UseReaderDefault):
            kwargs["param_filters"] = param_filters
        if include_param_evidence:
            kwargs["include_param_evidence"] = True
        return read_schematic(self._owner, lib, cell, **kwargs)

    def plan(
        self,
        request: SchematicPlanRequest,
        *,
        config: SchematicPlannerConfig | None = None,
    ) -> SchematicPlan:
        """Create a deterministic, constraint-checked schematic plan."""
        from virtuoso_bridge.virtuoso.schematic.planner import SchematicPlanner

        return SchematicPlanner(config).plan(request)

    def create_from_plan(
        self,
        lib: str,
        cell: str,
        plan: SchematicPlan,
        *,
        view: str = "schematic",
        timeout: int = 60,
    ) -> None:
        """Create a cellview from a plan and run the editor's check/save path."""
        with self.create(lib, cell, view=view, timeout=timeout) as editor:
            plan.apply(editor)

    def check_and_save(
        self,
        lib: str,
        cell: str,
        *,
        view: str = "schematic",
        timeout: int = 60,
        capture_screenshot: bool = False,
        screenshot_output: str | Path | None = None,
    ) -> SchematicCheckSaveResult:
        """Check/save one cellview with operation-scoped CIW diagnostics."""

        return check_and_save_schematic(
            self._owner,
            lib,
            cell,
            view=view,
            timeout=timeout,
            capture_screenshot=capture_screenshot,
            screenshot_output=screenshot_output,
        )

    def import_manifest(
        self,
        manifest: str | Path | dict[str, Any],
        process_map: str | Path | dict[str, Any],
        *,
        processes: list[str] | tuple[str, ...] | None = None,
        cells: list[str] | tuple[str, ...] | None = None,
        verify: bool = True,
        validate_masters: bool = True,
        overwrite: bool = False,
        timeout: int = 180,
    ) -> dict[str, Any]:
        """Import exact-coordinate schematic manifests through mapped PDKs."""
        from virtuoso_bridge.virtuoso.schematic.manifest import import_schematic_manifest

        return import_schematic_manifest(
            self._owner,
            manifest,
            process_map,
            processes=processes,
            cells=cells,
            verify=verify,
            validate_masters=validate_masters,
            overwrite=overwrite,
            timeout=timeout,
        )

    def capture_import_result(
        self,
        result: dict[str, Any],
        output_dir: str | Path,
        *,
        margin: float = 0.75,
    ) -> list[Path]:
        """Capture all generated schematics named in an import result."""
        from virtuoso_bridge.virtuoso.schematic.manifest import capture_import_result

        return capture_import_result(
            self._owner,
            result,
            output_dir,
            margin=margin,
        )

    def export_netlist(
        self,
        lib: str,
        cell: str,
        output_dir: str | Path,
        *,
        view: str = "schematic",
        simulator: str = "spectre",
        recreate_all: bool = True,
        run_dir: str | Path | None = None,
        timeout: int = 120,
        refuse_unsaved: bool | None = None,
    ) -> SchematicNetlistExportResult:
        """Export a schematic netlist package through Virtuoso's netlister.

        The returned dictionary includes the Virtuoso-side ``source_file``,
        ``source_dir`` and ``run_dir``, the local ``output_dir`` and
        ``input_file``, plus the raw SKILL and download results. Existing
        ``output_dir`` contents are kept until the new package has downloaded
        and ``input.scs`` is present. Without ``run_dir`` the netlister works
        in a private ``/tmp`` directory that is removed afterwards, not in the
        user's ADE project directory; see :func:`export_schematic_netlist`.
        """
        return export_schematic_netlist(
            self._owner,
            lib,
            cell,
            output_dir,
            view=view,
            simulator=simulator,
            recreate_all=recreate_all,
            run_dir=run_dir,
            timeout=timeout,
            refuse_unsaved=refuse_unsaved,
        )

    def import_netlist(
        self,
        lib: str,
        cell: str,
        netlist_file: str | Path,
        *,
        language: str = "Spectre",
        sim_name: str = "spectre",
        output_sim_name: str = "spectre",
        ref_libs: list[str] | tuple[str, ...] = ("analogLib", "basic"),
        netlist_view: str = "netlist",
        schematic_view: str = "schematic",
        overwrite: bool = False,
        dev_map_file: str | Path | None = None,
        run_dir: str | Path | None = None,
        timeout: int = 300,
    ) -> Any:
        """Import a netlist package through ``spiceIn`` and convert to schematic."""
        from virtuoso_bridge.virtuoso.schematic import netlist as schematic_netlist_module

        return schematic_netlist_module.import_netlist_schematic(
            self._owner,
            lib,
            cell,
            netlist_file,
            language=language,
            sim_name=sim_name,
            output_sim_name=output_sim_name,
            ref_libs=ref_libs,
            netlist_view=netlist_view,
            schematic_view=schematic_view,
            overwrite=overwrite,
            dev_map_file=dev_map_file,
            run_dir=run_dir,
            timeout=timeout,
        )


__all__ = [
    "SchematicOps",
    "SchematicEditor",
    "schematic_create_inst",
    "schematic_create_inst_by_master_name",
    "schematic_create_wire",
    "schematic_create_wire_label",
    "schematic_create_net_expression",
    "schematic_set_netset_property",
    "schematic_label_instance_term",
    "schematic_label_instance_term_offset",
    "schematic_create_pin",
    "schematic_create_pin_at_instance_term",
    "schematic_create_wire_between_instance_terms",
    "schematic_wire_instance_terms_labeled",
    "pin_anchored_label_placement",
    "schematic_create_net_stub",
    "schematic_check",
    "CheckSaveStatus",
    "DiagnosticSeverity",
    "SchematicCheckSaveResult",
    "SchematicDiagnostic",
    "schematic_check_save_diagnostics_skill",
    "check_and_save_schematic",
    "SchematicNetlistExportResult",
    "schematic_export_netlist_skill",
    "export_schematic_netlist",
    "schematic_import_netlist_skill",
    "import_netlist_schematic",
    "NetlistImportResult",
    "parse_netlist_import_output",
    "classify_netlist_import_log",
    "ConstraintDiagnostic",
    "ConstraintLevel",
    "ConstraintStrength",
    "DeviceKind",
    "DifferentialPairConstraint",
    "GridPlacement",
    "GridPositionConstraint",
    "PlannedInstance",
    "PlannedPin",
    "ReadbackMismatch",
    "SchematicInstanceSpec",
    "SchematicPinSpec",
    "SchematicPlan",
    "SchematicPlanRequest",
    "SchematicPlanner",
    "SchematicPlannerConfig",
    "SchematicPlanningError",
    "SchematicReadbackReport",
    "infer_device_kind",
    "ExactGeometryConfig",
    "source_orientation",
    "orient_offset",
    "pin_orientation",
    "solve_exact_geometry",
    "load_schematic_manifest",
    "load_process_map",
    "prepare_schematic_for_process",
    "plan_manifest_circuit",
    "validate_process_master_offsets",
    "apply_terminal_escape_detours",
    "import_manifest_circuit",
    "verify_manifest_circuit",
    "import_schematic_manifest",
    "capture_schematic_cell",
    "capture_import_result",
]
