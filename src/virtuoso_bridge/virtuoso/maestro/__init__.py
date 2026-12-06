"""Maestro (ADE Assembler) session management, config reading, and writing."""

from virtuoso_bridge.virtuoso.maestro.engine import (
    MaestroEngineConfig, MaestroEngineChangeResult, MaestroEngineError,
    MaestroEngineOutcomeUnknown, get_engine, set_engine,
)

from virtuoso_bridge.virtuoso.maestro.guard import (
    MaestroRunRefused,
    check_logging_helpers,
)
from virtuoso_bridge.virtuoso.maestro.lifecycle import (
    open_session,
    close_session,
    find_open_session,
    open_gui_session,
    close_gui_session,
    _purge_maestro_cellviews as purge_maestro_cellviews,
)
from virtuoso_bridge.virtuoso.maestro.history import (
    MaestroHistory,
    MaestroHistoryError,
    MaestroHistoryLockResult,
    MaestroHistoryOutcomeUnknown,
    delete_history,
    get_history,
    list_histories,
    lock_history,
    set_history_lock,
    unlock_history,
)
from virtuoso_bridge.virtuoso.maestro.jobs import (
    MaestroJob,
    MaestroJobEndpoint,
    MaestroJobManager,
    MaestroJobStatus,
    MaestroJobSubmissionError,
    MaestroJobTransport,
)
from virtuoso_bridge.virtuoso.maestro.monte_carlo import (
    MC_RUN_MODE,
    MaestroMonteCarloError,
    MaestroMonteCarloOutcomeUnknown,
    MonteCarloConfig,
    MonteCarloConfigureResult,
    MonteCarloExportResult,
    MonteCarloModule,
    MonteCarloModuleFilter,
    MonteCarloRunResult,
    configure_monte_carlo,
    export_monte_carlo_results,
    get_monte_carlo_config,
    run_monte_carlo_and_wait,
)
from virtuoso_bridge.virtuoso.maestro.reader import (
    snapshot,
    filter_sdb_xml,
    filter_active_state_xml,
    read_results,
    NoResults,
    check_points,
    export_waveform,
    MaestroSessionState,
    MaestroStateProbeError,
    get_session_state,
    list_session_states,
)
from virtuoso_bridge.virtuoso.maestro.writer import (
    # test
    create_test,
    set_design,
    # analysis
    set_analysis,
    # outputs
    add_output,
    set_spec,
    # variables
    set_var,
    get_var,
    delete_var,
    # parameters (parametric sweep)
    get_parameter,
    set_parameter,
    # env/sim options
    set_env_option,
    set_sim_option,
    # corners
    set_corner,
    setup_corner,
    load_corners,
    # run mode / job control
    set_current_run_mode,
    set_job_control_mode,
    set_job_policy,
    # simulation
    run_simulation,
    run_and_wait,
    MaestroPointsFailed,
    # export
    create_netlist_for_corner,
    export_output_view,
    copy_point_netlist,
    check_netlist_options,
    missing_netlist_options,
    write_script,
    # migration
    migrate_adel_to_maestro,
    migrate_adexl_to_maestro,
    # save
    save_setup,
    # GUI
    open_maestro_gui_with_history,
)
from virtuoso_bridge.virtuoso.maestro.waveform_viewer import (
    close_waveform_viewer,
    maestro_close_waveform_viewer_skill,
    maestro_open_waveform_viewer_skill,
    open_waveform_viewer,
)
from virtuoso_bridge.virtuoso.maestro.ops import MaestroOps

__all__ = [
    "MaestroEngineConfig", "MaestroEngineChangeResult", "MaestroEngineError",
    "MaestroEngineOutcomeUnknown", "get_engine", "set_engine",
    "MaestroOps",
    # run guard
    "MaestroRunRefused",
    "check_logging_helpers",
    # session
    "open_session",
    "close_session",
    "find_open_session",
    "open_gui_session",
    "close_gui_session",
    "purge_maestro_cellviews",
    # result history retention
    "MaestroHistory",
    "MaestroHistoryError",
    "MaestroHistoryLockResult",
    "MaestroHistoryOutcomeUnknown",
    "list_histories",
    "delete_history",
    "get_history",
    "set_history_lock",
    "lock_history",
    "unlock_history",
    # persistent asynchronous jobs
    "MaestroJob",
    "MaestroJobEndpoint",
    "MaestroJobManager",
    "MaestroJobStatus",
    "MaestroJobSubmissionError",
    "MaestroJobTransport",
    # Monte Carlo
    "MC_RUN_MODE",
    "MaestroMonteCarloError",
    "MaestroMonteCarloOutcomeUnknown",
    "MonteCarloConfig",
    "MonteCarloConfigureResult",
    "MonteCarloExportResult",
    "MonteCarloModule",
    "MonteCarloModuleFilter",
    "MonteCarloRunResult",
    "configure_monte_carlo",
    "export_monte_carlo_results",
    "get_monte_carlo_config",
    "run_monte_carlo_and_wait",
    # read — aggregator (pass output_root to also write disk dump)
    "snapshot",
    "MaestroSessionState",
    "MaestroStateProbeError",
    "get_session_state",
    "list_session_states",
    # read — XML filters
    "filter_sdb_xml",
    "filter_active_state_xml",
    # read — runtime ops
    "read_results",
    "NoResults",
    "check_points",
    "export_waveform",
    # write - test
    "create_test",
    "set_design",
    # write - analysis
    "set_analysis",
    # write - outputs
    "add_output",
    "set_spec",
    # write - variables
    "set_var",
    "get_var",
    "delete_var",
    # write - parameters
    "get_parameter",
    "set_parameter",
    # write - env/sim options
    "set_env_option",
    "set_sim_option",
    # write - corners
    "set_corner",
    "setup_corner",
    "load_corners",
    # write - run mode / job control
    "set_current_run_mode",
    "set_job_control_mode",
    "set_job_policy",
    # write - simulation
    "run_simulation",
    "run_and_wait",
    "MaestroPointsFailed",
    # write - export
    "create_netlist_for_corner",
    "export_output_view",
    "copy_point_netlist",
    "check_netlist_options",
    "missing_netlist_options",
    "write_script",
    # write - migration
    "migrate_adel_to_maestro",
    "migrate_adexl_to_maestro",
    # write - save
    "save_setup",
    # write - GUI
    "open_maestro_gui_with_history",
    "maestro_close_waveform_viewer_skill",
    "maestro_open_waveform_viewer_skill",
    "close_waveform_viewer",
    "open_waveform_viewer",
]
