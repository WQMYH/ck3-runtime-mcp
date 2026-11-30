"""Official MCP SDK stdio wrapper; all work goes through cli.dispatch."""

from __future__ import annotations

from typing import Any, Literal

try:
    from mcp.server.fastmcp import FastMCP
except ImportError as exc:  # keep the CLI usable when the optional SDK is unavailable
    raise SystemExit(f"MCP SDK import failed in the selected Python environment: {exc}") from exc

import asyncio
from cli import Refused, dispatch


mcp = FastMCP("CK3 Runtime MCP")


def _call(operation: str, profile: str, **parameters: Any) -> dict:
    try:
        return dispatch(operation, profile, **parameters)
    except Refused as exc:
        value={"status": "REFUSED", "error": str(exc)}
        proof=getattr(exc,'owned_no_admission',None)
        if operation=='owned_session_run' and proof is not None:
            import owned_session
            if owned_session._operation_lock.acquire(blocking=False):
                try:
                    if owned_session._active_profile is None and owned_session._retained_custody is None:
                        value['no_admission']={**proof,'active_execution':False,'retained_custody':False}
                finally:owned_session._operation_lock.release()
        return value


@mcp.tool()
def observe(profile: str) -> dict:
    """Read fresh log increments and persist the profile cursor locally."""
    return _call("observe", profile)


@mcp.tool()
def owned_session_prepare(profile: str,mode: Literal['silent_managed'],workflow: Literal['read_only','pfa1.local-review.initialize','pfa1.local-review.qualify-report','pfa1.local-review.report-candid']='read_only') -> dict:
    """Compile one explicit normal prepared owned runtime; no Game/Native construction or old-material replacement."""
    return _call('owned_session_prepare',profile,mode=mode,workflow=workflow)


@mcp.tool()
async def owned_session_run(profile: str,mode: Literal['silent_managed'],workflow: Literal['read_only','pfa1.local-review.initialize','pfa1.local-review.qualify-report','pfa1.local-review.report-candid']='read_only',deadline_monotonic: float | None=None) -> dict:
    """One finite caller-selected lifetime and original recovery. Cancellation stops new work and awaits settlement; never replay."""
    import owned_session,threading
    stop=threading.Event();token=owned_session._rpc_stop.set(stop)
    worker=asyncio.create_task(asyncio.to_thread(_call,'owned_session_run',profile,
        mode=mode,workflow=workflow,deadline_monotonic=deadline_monotonic))
    try:
        return await owned_session._await_original(worker,stop.set)
    finally:
        owned_session._rpc_stop.reset(token)


@mcp.tool()
def owned_session_result(profile: str) -> dict:
    """Historical retained execution/resources/capture/hiding; no polling, source capture or runtime authority."""
    return _call('owned_session_result',profile)


@mcp.tool()
async def owned_session_open(profile: str,mode: Literal['silent_managed'],deadline_monotonic: float | None=None) -> dict:
    """Open one reusable owned Game session with a finite startup deadline; no automatic probe or fixture."""
    import owned_session,threading
    stop=threading.Event();token=owned_session._rpc_stop.set(stop)
    worker=asyncio.create_task(asyncio.to_thread(_call,'owned_session_open',profile,
        mode=mode,deadline_monotonic=deadline_monotonic))
    try:return await owned_session._await_original(worker,stop.set)
    finally:owned_session._rpc_stop.reset(token)


@mcp.tool()
def owned_session_status(profile: str) -> dict:
    """Inspect persistent binding and fresh original-process liveness without publishing."""
    return _call('owned_session_status',profile)


@mcp.tool()
async def owned_session_close(profile: str,expected_attempt: str) -> dict:
    """Claim original-session close once and await bounded recovery; later calls do not replay."""
    import owned_session
    worker=asyncio.create_task(asyncio.to_thread(_call,'owned_session_close',profile,expected_attempt=expected_attempt))
    return await owned_session._await_original(worker)


@mcp.tool()
def owned_session_settle(profile: str) -> dict:
    """Only guarded release of already-terminal original in-process custody. No new stop/force/finalize/window."""
    return _call('owned_session_settle',profile)


@mcp.tool()
def reconcile(profile: str) -> dict:
    """Ingest fresh same-profile telemetry into the existing T1 journal; may publish its idle pulse."""
    return _call("reconcile", profile)


@mcp.tool()
def preloaded_bridge_prepare(profile: str) -> dict:
    """Prepare the core Mod and its descriptor for an independently launched game."""
    return _call('preloaded_bridge_prepare', profile)


@mcp.tool()
def runtime_capabilities(profile: str) -> dict:
    """Read configured material, observed producers and retained operation proofs without publishing a request."""
    return _call('runtime_capabilities', profile)


@mcp.tool()
def probe(profile: str) -> dict:
    """Publish only the T1 action-0 transport probe; this writes the bound request file."""
    return _call("probe", profile)


@mcp.tool()
def actor_probe(profile: str) -> dict:
    """Publish the T1 action-3 scope probe for the fresh telemetry-bound character."""
    return _call("actor_probe", profile)


@mcp.tool()
def invite_knights_start(profile: str) -> dict:
    """Start one durable fixed decision attempt; publishes its before-probe, not gameplay proof."""
    return _call("invite_knights_start", profile)


@mcp.tool()
def invite_knights_step(profile: str) -> dict:
    """Advance the saved attempt by one bounded poll and at most one next request; never restart it."""
    return _call("invite_knights_step", profile)


@mcp.tool()
def mod_script_test_start(profile: str, test_id: str, arguments: dict[str, Any]) -> dict:
    """Start one approved preloaded Mod entry with bounded arguments and fresh actor proof."""
    return _call("mod_script_test_start", profile, test_id=test_id, arguments=arguments)


@mcp.tool()
def mod_script_test_step(profile: str) -> dict:
    """Advance the existing durable Mod test; never replay a pending or unknown effect."""
    return _call("mod_script_test_step", profile)


@mcp.tool()
async def mod_script_test_run(profile: str, test_id: str, arguments: dict[str, Any],
                              expected_previous_attempt: str | None = None) -> dict:
    """Authorize one entire bounded Mod test. RPC cancellation does not cancel admitted execution; read result, never replay."""
    from cli import _mod_run_entry
    with _mod_run_entry(profile, test_id, arguments, expected_previous_attempt):
        return await asyncio.to_thread(_call, 'mod_script_test_run', profile,
            test_id=test_id, arguments=arguments, expected_previous_attempt=expected_previous_attempt)


@mcp.tool()
def mod_script_test_result(profile: str) -> dict:
    """Read retained historical execution only; no logs, cursor initialization, publication or driver recovery."""
    return _call('mod_script_test_result', profile)


@mcp.tool()
def monitor_start(profile: str, start_at: Literal['now', 'beginning'] = 'now') -> dict:
    """Start general log monitoring in this host; no action admission, actor grant or request renewal."""
    result = _call('monitor_start', profile, start_at=start_at)
    if result.get('phase') == 'ACTIVE':
        from cli import _monitor_auto
        result['collector'] = _monitor_auto(profile, result['monitor_id'])
    return result


@mcp.tool()
def monitor_poll(profile: str, monitor_id: str) -> dict:
    """Acquire one bounded general-log batch independently of action transport."""
    return _call('monitor_poll', profile, monitor_id=monitor_id)


@mcp.tool()
def monitor_read(profile: str, monitor_id: str, after: int = 0, limit: int = 100) -> dict:
    """Read committed history with an independent reader sequence; never consume another reader's position."""
    return _call('monitor_read', profile, monitor_id=monitor_id, after=after, limit=limit)


@mcp.tool()
def monitor_status(profile: str, monitor_id: str) -> dict:
    """Read monitor progress, local collector health and passive current-player samples; no actor authority."""
    return _call('monitor_status', profile, monitor_id=monitor_id)


@mcp.tool()
def monitor_stop(profile: str, monitor_id: str) -> dict:
    """Stop automatic collection, drain a bounded final tail and retain all committed history."""
    return _call('monitor_stop', profile, monitor_id=monitor_id)


@mcp.tool()
async def debug_run(profile: str, debug_operation: str, arguments: dict[str, Any],
                    expected_previous_attempt: str | None = None) -> dict:
    """Apply one declared core control; return original effect-request before/after differences. Cancellation never authorizes replay."""
    from cli import _mod_run_entry
    import owned_session
    with _mod_run_entry(profile, debug_operation, arguments, expected_previous_attempt):
        worker = asyncio.create_task(asyncio.to_thread(_call, 'debug_run', profile,
            debug_operation=debug_operation, arguments=arguments, expected_previous_attempt=expected_previous_attempt))
        return await owned_session._await_original(worker)


@mcp.tool()
def debug_result(profile: str) -> dict:
    """Read the retained core control outcome without resuming, polling or publishing."""
    return _call('debug_result', profile)


async def _event_call(operation, profile, **parameters):
    import owned_session

    worker = asyncio.create_task(asyncio.to_thread(_call, operation, profile, **parameters))
    return await owned_session._await_original(worker)


@mcp.tool()
async def event_open(profile: str, event_id: str | None = None) -> dict:
    """Open and observe the demo, or trigger a named event registered in the prepared material."""
    parameters = {} if event_id is None else {'event_id': event_id}
    return await _event_call('event_open', profile, **parameters)


@mcp.tool()
async def event_observe(profile: str) -> dict:
    """Observe the current event's native options and any registered occurrence."""
    return await _event_call('event_observe', profile)


@mcp.tool()
async def event_select(profile: str, observation_request_id: int, option_key: str) -> dict:
    """Choose an original observed option and retain its native body result."""
    return await _event_call('event_select', profile, observation_request_id=observation_request_id, option_key=option_key)


@mcp.tool()
def event_result(profile: str, request_id: int) -> dict:
    """Read the original retained event result without submitting or polling."""
    return _call('event_result', profile, request_id=request_id)


@mcp.tool()
async def engine_clock_run(profile: str, clock_operation: Literal['pause_to','advance_days'],
                           expected_previous_attempt: str | None = None) -> dict:
    """Pause or advance exactly one native day; await the original bounded operation without replay."""
    import owned_session
    from cli import _mod_run_entry
    with _mod_run_entry(profile, 'engine.clock', {'clock_operation': clock_operation}, expected_previous_attempt):
        worker=asyncio.create_task(asyncio.to_thread(_call,'engine_clock_run',profile,
            clock_operation=clock_operation,expected_previous_attempt=expected_previous_attempt))
        return await owned_session._await_original(worker)


@mcp.tool()
def engine_clock_result(profile: str) -> dict:
    """Pure historical original clock result; never poll, resume or renew actor authority."""
    return _call('engine_clock_result',profile)


@mcp.tool()
def mod_test_list(profile: str) -> dict:
    """Static bound-catalog IDs only; no loading, eligibility, reservation or execution."""
    return _call('mod_test_list',profile)


@mcp.tool()
def mod_test_describe(profile: str, test_id: str) -> dict:
    """Static exact v1 definition and required arguments; no actor or execution authority."""
    return _call('mod_test_describe',profile,test_id=test_id)


@mcp.tool()
def mod_test_preflight(profile: str, test_id: str, arguments: dict[str, Any]) -> dict:
    """Validate exact catalog arguments/literals without reserving or publishing a request."""
    return _call('mod_test_preflight',profile,test_id=test_id,arguments=arguments)


@mcp.tool()
def state_compare(profile: str, workflow: Literal['mod_script_test','engine_clock','invite_knights'],
                  fields: list[str] | None = None) -> dict:
    """Project retained actual before/after captures; historical differences never grant actor authority."""
    return _call('state_compare',profile,workflow=workflow,fields=fields)


@mcp.tool()
def observation_summary(profile: str) -> dict:
    """Acquire one normal bounded observation and checkpoint cursor, then summarize those exact records; no engine input."""
    return _call('observation_summary',profile)


@mcp.tool()
def query_fields(profile: str, fields: list[str]) -> dict:
    """Read the retained T2 snapshot without a writer lock or polling; report its current age."""
    return _call("query_fields", profile, fields=fields)


@mcp.tool()
def yu_succession_start(profile: str) -> dict:
    """Start the fixed owned Yu normal-succession scenario; no caller actor or script is accepted."""
    return _call('yu_succession_start', profile)


@mcp.tool()
def yu_succession_step(profile: str) -> dict:
    """Resume one original phase without retrying a claimed or unknown death/GUI operation."""
    return _call('yu_succession_step', profile)


@mcp.tool()
def native_save_guard_start(profile: str) -> dict:
    """Measure owned current native Save-window guards; never Save, Load, or assert collision calibration."""
    return _call('native_save_guard_start', profile)


@mcp.tool()
def native_save_guard_step(profile: str) -> dict:
    """Resume the original native guard observation; unresolved publication is never replayed."""
    return _call('native_save_guard_step', profile)


@mcp.tool()
def snapshot(profile: str) -> dict:
    """Read the one save explicitly bound in this profile; snapshots are always stale and non-live."""
    return _call("snapshot", profile)


@mcp.tool()
def window_discover(profile: str) -> dict:
    """Read top-level windows for the explicitly bound CK3 PID and executable."""
    return _call("window_discover", profile)


@mcp.tool()
def window_status(profile: str) -> dict:
    """Read status for the explicitly bound PID, executable, creation time, and HWND."""
    return _call("window_status", profile)


@mcp.tool()
def window_mode(profile: str, mode: Literal["hide", "minimize", "show"]) -> dict:
    """Mutate the bound window mode; accepted values are hide, minimize, and show."""
    return _call("window_mode", profile, mode=mode)


@mcp.tool()
def window_close_request(profile: str) -> dict:
    """Post WM_CLOSE to the bound window; reports queueing only, never exit confirmation."""
    return _call("window_close_request", profile)


@mcp.tool()
def migrate_legacy_slot(profile: str, migration: dict[str, Any]) -> dict:
    """Explicit Count0 maintenance with exact idle, retired provenance and retained IDs; never publish/rebind or resolve UNKNOWN."""
    return _call("migrate_legacy_slot", profile, migration=migration)


@mcp.tool()
def cold_start(profile: str, observation_run: str | None = None) -> dict:
    """Create one non-input child using its fixed profile entry. Creation is not world verification."""
    return _call("cold_start", profile, **({'observation_run': observation_run} if observation_run is not None else {}))


@mcp.tool()
def cold_status(profile: str) -> dict:
    """Inspect the launch; distinguish witnessed exit from freshly enumerated absence. Never create a process or desktop."""
    return _call("cold_status", profile)


@mcp.tool()
def cold_process_status(profile: str) -> dict:
    """Inspect the exact process and recorded launch desktop; thread/window membership is not sampled."""
    return _call("cold_process_status", profile)


@mcp.tool()
def cold_session_bind(profile: str, expected_attempt: str) -> dict:
    """Bind this exact cold launch's reset logs at EOF; retain history and refuse unresolved requests. Never publish a game request."""
    return _call("cold_session_bind", profile, expected_attempt=expected_attempt)


@mcp.tool()
def cold_close_request(profile: str) -> dict:
    """Post one normal WM_CLOSE, wait up to 30s of native wait time and retain verified exit; never force exit."""
    return _call("cold_close_request", profile)


@mcp.tool()
def cold_force_terminate(profile: str, expected_attempt: str, creator_exit_receipt: str | None = None) -> dict:
    """Explicitly terminate only this owned disposable attempt once; wait for exit, never claim normal no-save or replay a force claim."""
    parameters = {'expected_attempt': expected_attempt}
    if creator_exit_receipt is not None:
        parameters['creator_exit_receipt'] = creator_exit_receipt
    return _call("cold_force_terminate", profile, **parameters)


@mcp.tool()
def cold_close_reconcile(profile: str, expected_attempt: str) -> dict:
    """Continue one classified original close-only capture failure; no WM_CLOSE replay or new window after a key claim."""
    return _call("cold_close_reconcile", profile, expected_attempt=expected_attempt)


@mcp.tool()
def cold_next_attempt(profile: str, expected_previous_attempt: str, observation_run: str | None = None) -> dict:
    """Allocate one successor to a witnessed terminal or freshly absent launch.desktop token; cached absence and old/repeated tokens never launch again."""
    return _call("cold_next_attempt", profile, expected_previous_attempt=expected_previous_attempt,
                 **({'observation_run': observation_run} if observation_run is not None else {}))


@mcp.tool()
def cold_bootstrap_finalize(profile: str, expected_attempt: str) -> dict:
    """Restore this exact Continue owner after witnessed exit, proved no-creation or freshly checked absence; never launch/replay or overwrite changed objects/bytes."""
    return _call("cold_bootstrap_finalize", profile, expected_attempt=expected_attempt)


@mcp.tool()
def owned_domain_prepare(profile: str) -> dict:
    """Allocate one optional normal userdata preparation; no native creation, replay or arbitrary root."""
    return _call('owned_domain_prepare', profile)


@mcp.tool()
def owned_domain_qualify(profile: str) -> dict:
    """Collect this original owned child/run/log/current-world qualification; no Save or Load."""
    return _call('owned_domain_qualify', profile)


@mcp.tool()
def owned_startup_handoff(profile: str, expected_attempt: str) -> dict:
    """Once retire exact startup inputs after original qualified action0; UNKNOWN never replays."""
    return _call('owned_startup_handoff', profile, expected_attempt=expected_attempt)


@mcp.tool()
def owned_checkpoint_start(profile: str, expected_previous_attempt: str | None = None) -> dict:
    """Start a dedicated owned checkpoint; core profiles save, load and commit a new branch."""
    return _call('owned_checkpoint_start', profile, expected_previous_attempt=expected_previous_attempt)


@mcp.tool()
def owned_checkpoint_step(profile: str) -> dict:
    """Advance the original checkpoint; core SAVED releases debug controls before the next Load step."""
    return _call('owned_checkpoint_step', profile)


@mcp.tool()
def owned_checkpoint_result(profile: str) -> dict:
    """Read retained checkpoint progress and artifact facts, including after Game exit."""
    return _call('owned_checkpoint_result',profile)


if __name__ == "__main__":
    mcp.run(transport="stdio")
