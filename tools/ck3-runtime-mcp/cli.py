"""Thin CLI and shared dispatcher for the existing CK3 runtime functions."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
from copy import deepcopy
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import actions
import bootstrap
import cold_start
import lifecycle
from mod_test_catalog import bind_arguments, load_catalog
from mod_test_dispatch import SUPPORTED_TEST_FIELDS
from observation import SUPPORTED_FIELDS, fold_observation, poll_logs, query_observed_fields, seed_cursor, transport_records
from snapshots import inspect_snapshot
from transport import Binding, LocalActor, Transport, TransportError, REQUEST_FILENAME, MIGRATION_IDLE_BYTES, _slot_lock, _migration_bytes, _migration_json


ROOT = Path(__file__).resolve().parents[2]
T6 = ROOT / "_local" / "runtime-mcp" / "background-control" / "T6"
PROFILES = T6 / "profiles"
SESSIONS = T6 / "sessions"
PROFILE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
MAX_PROFILE_BYTES = 16_384
MAX_STATE_BYTES = 2_000_000
MAX_BACKLOG = 4096
OPERATIONS = {
    'owned_session_prepare','owned_session_run','owned_session_result','owned_session_settle',
    'owned_session_open','owned_session_status','owned_session_close',
    "observe", "reconcile", "probe", "actor_probe", "query_fields", "snapshot",
    "preloaded_bridge_prepare", "runtime_capabilities",
    "event_open", "event_observe", "event_select", "event_result",
    "window_discover", "window_status", "window_mode", "window_close_request",
    "invite_knights_start", "invite_knights_step",
    "mod_script_test_start", "mod_script_test_step",
    "mod_script_test_run", "mod_script_test_result", "engine_clock_run", "engine_clock_result",
    'debug_run', 'debug_result',
    'monitor_start', 'monitor_poll', 'monitor_read', 'monitor_status', 'monitor_stop', 'monitor_watch',
    "mod_test_list", "mod_test_describe", "mod_test_preflight", "state_compare", "observation_summary",
    "yu_succession_start", "yu_succession_step",
    "native_save_guard_start", "native_save_guard_step",
    "owned_domain_prepare", "owned_domain_qualify", "owned_startup_handoff", "owned_checkpoint_start", "owned_checkpoint_step", "owned_checkpoint_result",
    "cold_start", "cold_status", "cold_process_status", "cold_close_request", "cold_close_reconcile", "cold_next_attempt",
    "cold_bootstrap_finalize", "cold_session_bind", "cold_force_terminate",
    "migrate_legacy_slot",
}


class Refused(Exception):
    """A rejected profile, parameter, or unavailable runtime capability."""


class _ProfileBusy(Refused):
    """A retryable marker contention/race; never clear an unproved owner."""


_record_transaction = ContextVar('ck3_runtime_record_transaction', default=None)
_driver_execution_context = ContextVar('ck3_runtime_driver_execution', default=None)


def _execution_owner():
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    return threading.get_ident(), task


@dataclass
class _DriverLease:
    name: str
    owner: tuple
    active: bool = True

    def owns_current(self):
        return self.active and self.owner == _execution_owner()


@dataclass(frozen=True)
class _ModRunEntry:
    profile: str
    request: str
    at_utc: datetime
    monotonic: float


@dataclass(frozen=True)
class _ModRunClock:
    entry: _ModRunEntry
    selection: str

    @property
    def deadline(self):
        lifetime=_owned_invocation()
        original=self.entry.monotonic+120
        return original if lifetime is None else min(original,lifetime.deadline)

    @property
    def deadline_utc(self):
        return self.entry.at_utc + timedelta(seconds=self.deadline-self.entry.monotonic)

    def check(self, profile=None):
        if (_mod_run_context.get() is not self
                or profile is not None and profile != self.entry.profile):
            raise Refused('foreign original Mod run clock; no substitution or renewal')
        lifetime=_owned_invocation()
        if lifetime is not None:lifetime.check()
        now, tick = datetime.now(timezone.utc), time.monotonic()
        if (type(self.entry.monotonic) not in (int, float)
                or not -float('inf') < self.entry.monotonic < float('inf') or not self.entry.at_utc.tzinfo
                or tick < self.entry.monotonic or now < self.entry.at_utc):
            raise ValueError('original Mod run clock is invalid or moved backwards')
        if tick >= self.deadline or now >= self.deadline_utc:
            raise ValueError('original 120-second Mod run operation budget exhausted; preserve pending work, never resume')


_mod_run_context = ContextVar('ck3_mod_run_origin', default=None)


def _owned_invocation():
    context=getattr(sys.modules.get('owned_session'),'_operation_lifetime',None)
    return None if context is None else context.get()


def _mod_run_signature(test_id, arguments, previous):
    return json.dumps([test_id, arguments, previous], sort_keys=True, ensure_ascii=False,
                      separators=(',', ':'), allow_nan=False)


@contextmanager
def _mod_run_entry(profile, test_id, arguments, previous):
    # Capture actual callback entry; retained-only lookups never activate a clock.
    if _mod_run_context.get() is not None:
        raise Refused('original Mod run entry already exists; never renew it')
    entry = _ModRunEntry(profile, _mod_run_signature(test_id, arguments, previous),
                         datetime.now(timezone.utc), time.monotonic())
    token = _mod_run_context.set(entry)
    try:
        yield
    finally:
        _mod_run_context.reset(token)  # Cancellation leaves the running worker's captured context intact.


def _check_mod_run_entry(profile, parameters):
    value = _mod_run_context.get()
    entry = value.entry if type(value) is _ModRunClock else value
    if (type(entry) is not _ModRunEntry or entry.profile != profile
            or entry.request != _mod_run_signature(parameters.get('test_id'), parameters.get('arguments'),
                                                   parameters.get('expected_previous_attempt'))):
        raise Refused('missing or foreign original Mod run entry')
    return entry


@contextmanager
def _mod_run_budget(profile, selection, previous):
    current = _mod_run_context.get()
    bound = json.dumps([selection, previous], sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    if type(current) is _ModRunClock:
        if current.selection != bound:
            raise Refused('original Mod run selection/predecessor differs; no renewed clock')
        current.check(profile)
        yield current
        return
    if type(current) is not _ModRunEntry or current.profile != profile:
        raise Refused('new Mod run has no original entry; no substitute deadline')
    clock = _ModRunClock(current, bound)
    token = _mod_run_context.set(clock)
    try:
        clock.check(profile)
        yield clock
    finally:
        _mod_run_context.reset(token)


def _mod_run_deadline(profile=None):
    clock = _mod_run_context.get()
    if type(clock) is not _ModRunClock:
        return None
    clock.check(profile)
    return clock.deadline


def _atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", newline="\n", dir=path.parent,
            prefix=path.name + ".", suffix=".tmp", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(json.dumps(value, ensure_ascii=False, sort_keys=True))
            stream.write("\n")
        replace_deadline = time.monotonic() + .25
        while True:
            try:
                os.replace(temporary, path)
                break
            except PermissionError as exc:
                if (os.name != 'nt' or getattr(exc, 'winerror', None) not in {5, 32, 33}
                        or time.monotonic() >= replace_deadline):
                    raise
                time.sleep(min(.01, max(0, replace_deadline-time.monotonic())))
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def _path(value: Any, label: str) -> Path:
    if not isinstance(value, str) or not value:
        raise Refused(f"{label} must be an explicit absolute path in the selected profile")
    result = Path(value)
    if not result.is_absolute():
        raise Refused(f"{label} must be absolute")
    return result.resolve()


def _profile_document(profile_id: str) -> dict:
    if not isinstance(profile_id, str) or not PROFILE_ID.fullmatch(profile_id):
        raise Refused("profile must be a named profile ID, not a path")
    path = PROFILES / f"{profile_id}.json"
    if path.resolve().parent != PROFILES.resolve() or not path.is_file():
        raise Refused(f"profile not found: {profile_id}")
    if path.stat().st_size > MAX_PROFILE_BYTES:
        raise Refused("profile exceeds the 16 KiB input limit")
    try:
        profile = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise Refused(f"cannot read profile: {exc}") from exc
    allowed = {"version", "run_id", "branch_id", "observation_id", "epoch", "logs", "ck3_user_dir",
               "snapshot", "window", "cold_start", "mod_tests", "stock_event_source", "event_source_root",
               "debug_event_ids"}
    if not isinstance(profile, dict) or set(profile) - allowed or profile.get("version") != 1:
        raise Refused("profile must be a version 1 object with only documented keys")
    return profile


def _load_profile(profile_id: str) -> dict:
    profile = _profile_document(profile_id)
    try:
        binding = Binding(
            profile["run_id"], profile["branch_id"], profile["observation_id"], profile["epoch"]
        )
        logs = profile["logs"]
        if not isinstance(logs, dict) or not 1 <= len(logs) <= 8:
            raise Refused("profile logs must name 1 to 8 explicit log files")
        sources = {}
        for name, value in logs.items():
            if not isinstance(name, str) or not NAME.fullmatch(name):
                raise Refused("log source names must be simple identifiers")
            sources[name] = _path(value, f"logs.{name}")
        user_dir = _path(profile["ck3_user_dir"], "ck3_user_dir")
        snapshot = profile.get("snapshot")
        if snapshot is not None:
            if not isinstance(snapshot, dict) or set(snapshot) - {"path", "sha256"}:
                raise Refused("snapshot must contain only path and optional sha256")
            snapshot = {"path": _path(snapshot.get("path"), "snapshot.path")}
            digest = profile.get("snapshot", {}).get("sha256")
            if digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", digest)):
                raise Refused("snapshot.sha256 must be 64 hexadecimal characters")
            snapshot["sha256"] = digest
        window = profile.get("window")
        mod_tests = profile.get("mod_tests")
        if mod_tests is not None:
            if (type(mod_tests) is not dict or set(mod_tests) != {"path", "sha256", "dispatch_id"}
                    or type(mod_tests["sha256"]) is not str or not re.fullmatch("[a-f0-9]{64}", mod_tests["sha256"])
                    or type(mod_tests["dispatch_id"]) is not int or not 0 < mod_tests["dispatch_id"] < 2**31):
                raise Refused("mod_tests requires prepared path, sha256 and positive dispatch_id")
            mod_tests = {**mod_tests, "path": _path(mod_tests["path"], "mod_tests.path")}
        launch = profile.get("cold_start")
        if launch is not None:
            if (not isinstance(launch, dict) or "exe" not in launch or set(launch) - {"exe", "bootstrap", "initial_world", "saved_entry", "native_world", "owned_userdata"}
                    or sum(key in launch for key in ("bootstrap", "initial_world", "saved_entry", "native_world")) > 1):
                raise Refused("cold_start requires exe and optional bound bootstrap; no shell or arbitrary arguments")
            cold_start.executable(launch["exe"])
            if "bootstrap" in launch:
                bootstrap.validate_spec(launch["bootstrap"])
            if "initial_world" in launch:
                bootstrap.validate_initial_world(launch["initial_world"])
            if "saved_entry" in launch:
                bootstrap.validate_saved_entry(launch["saved_entry"])
                if launch.get("owned_userdata") is not True:
                    raise Refused("saved_entry requires the internally allocated owned userdata route")
            if "native_world" in launch:
                bootstrap.validate_native_world(launch["native_world"])
                if launch.get("owned_userdata") is not True:
                    raise Refused("native_world requires the internally allocated owned userdata route")
            if "owned_userdata" in launch and (launch["owned_userdata"] is not True or not ({"initial_world", "saved_entry", "native_world"} & set(launch))):
                raise Refused("owned_userdata requires one explicit owned entry, not an arbitrary root/argv")
        if window is not None:
            if not isinstance(window, dict) or set(window) - {"pid", "exe", "created_filetime", "hwnd"}:
                raise Refused("window must contain only pid, exe, created_filetime, and hwnd")
            if "pid" not in window or not isinstance(window.get("pid"), int) or isinstance(window.get("pid"), bool):
                raise Refused("window.pid is required for lifecycle calls")
            _path(window.get("exe"), "window.exe")
            if ("created_filetime" in window) != ("hwnd" in window):
                raise Refused("window status and mutations require both created_filetime and hwnd")
        profile = dict(profile, logs={key: str(value) for key, value in sources.items()}, ck3_user_dir=str(user_dir))
        profile["_binding"] = binding
        profile["_sources"] = sources
        profile["_snapshot"] = snapshot
        profile["_window"] = window
        profile["_mod_tests"] = mod_tests
        if launch and launch.get("owned_userdata"):
            domain_path = SESSIONS / (profile_id + ".userdata.json")
            if domain_path.exists() or domain_path.is_symlink():
                domain = bootstrap.OwnedDomain(domain_path)
                if (domain.record["profile_id"] != profile_id or domain.record["profile"] != _fingerprint(profile)
                        or domain.entry_spec != _entry_spec(profile)):
                    raise Refused("owned preparation differs from its original immutable profile")
                profile["_domain"] = domain
                if mod_tests is None and domain.record.get('material_selection') == 'runtime_core':
                    # Bind the catalog actually mounted by this immutable domain,
                    # not a newly rendered generation or the world's business preset.
                    source = domain.record['runtime_sources']['ck3rt_runtime']
                    catalog = source['files']['mod_tests.json']
                    profile['_mod_tests'] = {'path': Path(source['path']) / 'mod_tests.json',
                                             'sha256': catalog['sha256'], 'dispatch_id': 1}
                profile["ck3_user_dir"] = str(domain.root)
                if set(sources) - {"debug", "game", "error", "system"}:
                    raise Refused("owned preparation supports the four normal engine logs only")
                profile["_sources"] = {n: domain.root / "logs" / (n + ".log") for n in sources}
                profile["logs"] = {n: str(p) for n, p in profile["_sources"].items()}
        return profile
    except KeyError as exc:
        raise Refused(f"profile is missing required key {exc.args[0]}") from exc
    except (TypeError, ValueError) as exc:
        raise Refused(f"invalid profile binding: {exc}") from exc


def _passive_profile(profile_id: str) -> dict:
    """Select log provenance without acquiring launch or material authority."""
    from monitor_profile import monitor_config
    config = monitor_config(profile_id, profiles=PROFILES, sessions=SESSIONS,
                            owned_base=ROOT / '_local/runtime_mcp/owned_userdata')
    profile = json.loads(config['binding']['profile'])
    profile['_binding'] = Binding(*(profile[key] for key in ('run_id', 'branch_id', 'observation_id', 'epoch')))
    profile['_sources'] = config['sources']
    return profile


def _fingerprint(profile: dict) -> str:
    stable = {key: value for key, value in profile.items() if not key.startswith("_")}
    return json.dumps(stable, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@contextmanager
def _profile_lock(profile_id: str):
    SESSIONS.mkdir(parents=True, exist_ok=True)
    lock = SESSIONS / f"{profile_id}.lock"
    if os.name=='nt':
        with ExitStack() as stack:
            try:stream=stack.enter_context(bootstrap.profile_lock_file(lock))
            except OSError as error:
                if getattr(error, 'winerror', None) in (32, 33):
                    raise _ProfileBusy(f'profile record is held at {lock}') from error
                if getattr(error,'winerror',None) not in (80,183):
                    raise Refused(f'profile is busy or its lock is unavailable at {lock}') from error
                _retire_profile_lock(lock)
                try:stream=stack.enter_context(bootstrap.profile_lock_file(lock))
                except OSError as error:
                    if getattr(error, 'winerror', None) in (32, 33, 80, 183):
                        raise _ProfileBusy(f'profile record changed during acquisition at {lock}') from error
                    raise Refused(f'profile lock changed after original owner retirement at {lock}') from error
            stream.write(json.dumps({'pid':os.getpid(),'created_at_utc':datetime.now(timezone.utc).isoformat()}).encode('utf-8'))
            stream.flush()
            yield
        return
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise _ProfileBusy(f"profile is busy or has a stale lock at {lock}; verify its owner before clearing it") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(json.dumps({"pid": os.getpid(), "created_at_utc": datetime.now(timezone.utc).isoformat()}))
        yield
    finally:
        lock.unlink(missing_ok=True)


def _profile_owner_kernel():return bootstrap.C.WinDLL('kernel32',use_last_error=True)


def _profile_owner_absent(pid):
    """Complete snapshot plus a fresh absent/signaled owner; error87 alone is not proof."""
    from types import SimpleNamespace
    C=bootstrap.C;kernel=_profile_owner_kernel()
    for name,args,result in (
        ('CreateToolhelp32Snapshot',(cold_start.DWORD,cold_start.DWORD),cold_start.HANDLE),
        ('Process32FirstW',(cold_start.HANDLE,C.POINTER(cold_start.PROCESSENTRY32W)),cold_start.BOOL),
        ('Process32NextW',(cold_start.HANDLE,C.POINTER(cold_start.PROCESSENTRY32W)),cold_start.BOOL),
        ('OpenProcess',(cold_start.DWORD,cold_start.BOOL,cold_start.DWORD),cold_start.HANDLE),
        ('WaitForSingleObject',(cold_start.HANDLE,cold_start.DWORD),cold_start.DWORD),
        ('CloseHandle',(cold_start.HANDLE,),cold_start.BOOL)):
        function=getattr(kernel,name);function.argtypes,function.restype=args,result
    def checked(value,label):
        if not value:raise C.WinError(C.get_last_error())
        return value
    # Reuse the complete canonical enumeration, without constructing Runtime Native or any UI API.
    rows=cold_start.Native.processes(SimpleNamespace(k32=kernel,checked=checked))
    if any(found==pid for found,name in rows):raise Refused('profile lock owner PID is present or reused; preserve it')
    C.set_last_error(0);handle=kernel.OpenProcess(0x101000,False,pid);error=C.get_last_error()
    if handle:
        try:
            signal=kernel.WaitForSingleObject(handle,0)
            if signal==0xFFFFFFFF:raise C.WinError(C.get_last_error())
            if signal!=0:raise Refused('profile lock owner PID appeared after snapshot; preserve it')
        finally:checked(kernel.CloseHandle(handle),'CloseHandle profile owner query')
    elif error!=87:raise C.WinError(error)
    return {'query_complete':True,'owner_pid_absent':pid,'open_error':None if handle else error,
            'exit_signaled':bool(handle),'at_utc':datetime.now(timezone.utc).isoformat()}


def _retire_profile_lock(lock):
    """Legacy marker only: verify its owner while holding the exact object against replacement."""
    try:
        with bootstrap.open_file(lock,delete=True) as stream:
            identity=bootstrap._identity(stream);raw=stream.read(1025);owner=json.loads(raw)
            if (len(raw)>1024 or type(owner) is not dict or set(owner)!={'pid','created_at_utc'}
                    or type(owner['pid']) is not int or not 0<owner['pid']<2**32
                    or type(owner['created_at_utc']) is not str
                    or datetime.fromisoformat(owner['created_at_utc']).utcoffset()!=timedelta(0)
                    or json.dumps(owner).encode('utf-8')!=raw):
                raise Refused('foreign or unverifiable profile lock metadata; preserve it')
            proof=_profile_owner_absent(owner['pid'])
            stream.seek(0)
            if (stream.read(1025)!=raw or bootstrap._identity(stream)!=identity
                    or bootstrap.directory_file_identity(lock)!=identity):
                raise Refused('profile lock object/bytes changed; preserve it')
            bootstrap._dispose_file(stream)  # DELETE on this held object, never unlink a possibly replaced path.
        print(json.dumps({'profile_lock_retired':str(lock),'identity':identity,'owner':owner,'proof':proof}),file=sys.stderr,flush=True)
    except Refused:raise
    except (OSError,ValueError,UnicodeError) as error:
        if isinstance(error, FileNotFoundError) and lock.parent.is_dir():
            raise _ProfileBusy(f'profile marker retired during acquisition at {lock}') from error
        if isinstance(error, OSError) and getattr(error, 'winerror', None) in (32, 33):
            raise _ProfileBusy(f'profile lock is held by its original transaction at {lock}') from error
        raise Refused(f'profile lock owner/object could not be proved at {lock}') from error


class _RecordTransaction:
    """An exact dispatch transaction may yield its marker during driver waits."""
    def __init__(self, profile_id):
        self.profile_id, self.held, self.token = profile_id, None, None
        self.owner = _execution_owner()
        self.active = False

    def owns_current(self):
        return self.active and self.owner == _execution_owner()

    def acquire(self):
        if self.owner != _execution_owner():
            raise Refused('record transaction belongs to another execution owner')
        manager = _profile_lock(self.profile_id)
        manager.__enter__()
        self.held = manager

    def release(self, *exc):
        if self.owner != _execution_owner():
            raise Refused('cannot release another execution owner\'s record transaction')
        manager, self.held = self.held, None
        if manager is not None:
            manager.__exit__(*(exc or (None, None, None)))

    def __enter__(self):
        self.acquire()
        self.active = True
        self.token = _record_transaction.set(self)
        return self

    def __exit__(self, *exc):
        try:
            self.release(*exc)
        finally:
            self.active = False
            _record_transaction.reset(self.token)

    def pause(self, delay, budget):
        if not self.owns_current():
            raise Refused('record transaction is no longer owned by this execution')
        self.release()
        time.sleep(delay)
        while True:
            try:
                self.acquire()
                return
            except _ProfileBusy:
                budget()  # Waiting consumes the original drive/request windows.
                time.sleep(0.01)


def _driver_lock_id(profile):
    # Aliases of the same resolved user directory share one effect lease. The
    # internal name exceeds the public profile-ID limit, so it cannot alias one.
    target = os.path.normcase(str(Path(profile['ck3_user_dir']).resolve()))
    return 'driver-' + hashlib.sha256(target.encode('utf-8')).hexdigest()


@contextmanager
def _driver_execution(profile):
    name = _driver_lock_id(profile)
    lease = _driver_execution_context.get()
    if isinstance(lease, _DriverLease) and lease.name == name and lease.owns_current():
        yield
        return
    with _profile_lock(name):
        lease = _DriverLease(name, _execution_owner())
        token = _driver_execution_context.set(lease)
        try:
            yield
        finally:
            lease.active = False
            _driver_execution_context.reset(token)


def _resume_driver_state(profile_id, profile, state):
    if _fingerprint(_load_profile(profile_id)) != state['profile']:
        raise Refused('original driver profile changed while waiting; no further publication')
    latest = _load_state(profile_id, profile, retained_only=True)
    passive = {'cursor', 'observation', 'transport_backlog', 'transport_batches',
               'transport_poll', 'rebind_required', 'latest_basic_observation'}
    if ({k: v for k, v in latest.items() if k not in passive}
            != {k: v for k, v in state.items() if k not in passive}):
        raise Refused('original driver control state changed while waiting; preserve newer record')
    state.clear()
    state.update(latest)  # Keep the shared capture callback attached to this dict.
    if latest.get('rebind_required'):
        raise Refused('source generation requires recovery; original driver cannot publish')


def _state_path(profile_id: str) -> Path:
    return SESSIONS / f"{profile_id}.json"


def _read_retained_state(profile_id: str) -> dict:
    """Read the recorded binding without opening current logs, userdata or material."""
    path = _state_path(profile_id)
    try:
        with path.open('rb') as stream:
            raw = stream.read(MAX_STATE_BYTES + 1)
        if len(raw) > MAX_STATE_BYTES:
            raise Refused('profile state exceeds its 2 MiB safety limit')
        state = json.loads(raw.decode('utf-8'))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise Refused(f'cannot read retained profile state: {error}') from error
    if (not isinstance(state, dict) or state.get('v') != 1
            or not isinstance(state.get('profile'), str) or not isinstance(state.get('cursor'), dict)):
        raise Refused('unsupported retained profile state; preserve original evidence')
    return state


def _world_keys(profile):
    return {key:getattr(profile['_binding'], key) for key in ('run_id','branch_id','observation_id','epoch')}


def _project_committed_world(state, branch, pending=None):
    """Retire B without retagging its history; C starts without actor authority."""
    from runtime_checkpoint import CommittedBranch
    branch = CommittedBranch.from_dict(branch).to_dict()
    current = state.get('active_branch')
    if current is not None and current.get('transition_id') == branch['transition_id']:
        if current != branch:
            raise Refused('same committed branch changed its original evidence')
        return False
    old_cursor = state['cursor']
    previous = branch['previous_binding']
    if any(old_cursor.get(key) != previous[key] for key in ('run_id','branch_id','epoch')):
        raise Refused('current CLI cursor does not belong to the retired branch')
    captured = branch['rebind_result']['terminal_evidence']['next_cursor']
    if any(captured.get(key) != branch['binding'][key] for key in ('run_id','branch_id','epoch')):
        raise Refused('branch commit has no matching new-world capture boundary')
    before, after = old_cursor['sources']['debug'], captured['sources']['debug']
    if (before['generation'] != after['generation'] or before['blocked'] or after['blocked']
            or type(before['offset']) is not int or type(after['offset']) is not int):
        raise Refused('branch commit cannot cross an unknown debug source boundary')
    keys = ('cursor','observation','request_binding','transport_backlog','transport_batches','transport_poll',
            'latest_basic_observation','invite_knights','mod_script_test','mod_script_execution',
            'engine_clock','engine_clock_execution','native_save_guard','native_checkpoint',
            'clock_continuation','runtime_clock_continuation','yu_succession','owned_checkpoint')
    archived = {key:deepcopy(state[key]) for key in keys if key in state}
    state.setdefault('world_history', []).append({'binding':deepcopy(previous),
        'retired_by_transition':branch['transition_id'], 'projection':archived,
        'active_branch':deepcopy(current)})
    cursor = deepcopy(old_cursor)
    cursor.update({key:branch['binding'][key] for key in ('run_id','branch_id','epoch')})
    cursor['sources']['debug'] = deepcopy(after if after['offset'] >= before['offset'] else before)
    for key in keys:
        state.pop(key, None)
    state.update(cursor=cursor, observation=None, latest_basic_observation=None,
                 request_binding=deepcopy(pending), transport_backlog=[], transport_batches=[],
                 active_branch=branch)
    coordinator = archived.get('owned_checkpoint')
    if (isinstance(coordinator, dict) and coordinator.get('v') == 2
            and coordinator.get('load_context') == branch['intent']['load_context']):
        coordinator = deepcopy(coordinator)
        coordinator.update(stage='done', active=False, branch=deepcopy(branch), error=None)
        state['owned_checkpoint'] = coordinator
    return True


def _load_state(profile_id: str, profile: dict, *, allow_rebind: bool = False, retained_only: bool = False,
                source_scope='debug-only-action-v1') -> dict:
    state_path = _state_path(profile_id)
    fingerprint = _fingerprint(profile)
    if state_path.exists():
        if state_path.stat().st_size > MAX_STATE_BYTES:
            raise Refused("profile state exceeds its 2 MiB safety limit")
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise Refused(f"cannot read durable profile state: {exc}") from exc
        if state.get("v") != 1 or state.get("profile") != fingerprint:
            raise Refused("profile binding changed or state is unsupported; explicit recovery required, preserve its cursor and slot owner")
        branch = state.get('active_branch')
        if branch is not None:
            from runtime_checkpoint import CommittedBranch
            binding = CommittedBranch.from_dict(branch).to_dict()['binding']
            profile['_binding'] = Binding(*(binding[key] for key in ('run_id','branch_id','observation_id','epoch')))
        if not retained_only and not allow_rebind and state.get('cold_session') is not None:
            journal = SESSIONS / (profile_id + '.transport.json')
            if journal.is_file():
                bus = _transport(profile_id, profile)
                committed = bus.state.get('active_branch')
                if committed is not None:
                    profile['_binding'] = bus.active_world_binding(profile['_binding'])
                    if _project_committed_world(state, committed, bus.state.get('pending')):
                        _save_state(profile_id, state)
        if not allow_rebind and not retained_only and state.get("rebind_required"):
            raise Refused("log generation changed; explicit recovery required, a profile alias cannot bypass the slot owner")
        if not allow_rebind and not retained_only and state.get("cold_session") is not None:
            _check_cold_session(profile_id, profile, state, source_scope=source_scope)
        return state
    if retained_only:
        raise Refused("observe or reconcile this profile before querying fields")
    if allow_rebind:
        raise Refused("cold_session_bind needs this profile's existing retained observation state")
    if not profile['_sources']['debug'].is_file():
        raise Refused('logs.debug must exist before the first action cursor seed')
    state = {
        "v": 1,
        "profile": fingerprint,
        "cursor": seed_cursor(
            profile["run_id"], profile["branch_id"], profile["_sources"],
            epoch=profile["epoch"], at_end=True,
        ),
        "observation": None,
        "request_binding": None,
        "transport_backlog": [],
    }
    _atomic_json(state_path, state)
    return state


def _save_state(profile_id: str, state: dict) -> None:
    _atomic_json(_state_path(profile_id), state)


def _bind_request(profile_id: str, state: dict, request: dict) -> None:
    state["request_binding"] = request
    _save_state(profile_id, state)


def _transport(profile_id: str, profile: dict) -> Transport:
    return Transport(Path(profile["ck3_user_dir"]), SESSIONS / f"{profile_id}.transport.json")


def _transport_context(profile: dict, state: dict) -> dict:
    """Validate the captured envelope without replacing or consuming its records."""
    try:
        context = state["transport_poll"]
        backlog = state["transport_backlog"]
        captured = context["next_cursor"]
        current = state["cursor"]
        debug = captured["sources"]["debug"]
        generation = debug["generation"]
        from observation import action_poll_scope
        scoped = action_poll_scope(context) is not None
        compared_sources = {'debug'} if scoped else set(captured['sources'])
        valid = (
            isinstance(context, dict) and isinstance(backlog, list)
            and context["records"] == [] and isinstance(context["source_status"], dict)
            and all(type(part["epoch"]) is int
                    and all(part[key] == _world_keys(profile)[key] for key in ("run_id", "branch_id", "epoch"))
                    for part in (context, captured, current))
            and all(context[key] is False for key in ("generation_changed", "gap"))
            and type(context["truncated"]) is bool
            and context["live_eligible"] is (not context["truncated"])
            and captured["historical"] is False and current["historical"] is False
            and debug["blocked"] is False and current["sources"]["debug"]["blocked"] is False
            and isinstance(generation, str) and bool(generation)
            and generation == current["sources"]["debug"]["generation"]
            and (scoped or set(captured["sources"]) == set(current["sources"]))
            and all(type(part["offset"]) is type(current["sources"][name]["offset"]) is int
                    and 0 <= part["offset"] <= current["sources"][name]["offset"]
                    and part["generation"] == current["sources"][name]["generation"]
                    for name, part in captured["sources"].items() if name in compared_sources)
            and all(isinstance(record, dict) and record.get("generation") == generation
                    and (not scoped or record.get('source') == 'debug')
                    and type(record["byte_offset"]) is int
                    and 0 <= record["byte_offset"] < captured["sources"][record["source"]]["offset"]
                    for record in backlog)
        )
    except (KeyError, TypeError, ValueError):
        valid = False
    if not valid:
        raise Refused("transport backlog lacks continuous captured provenance; explicit inspection required, preserve the owner")
    return context


def _transport_batches(profile: dict, state: dict) -> list[dict]:
    """Partition the original queue; eligibility stays with each captured envelope."""
    try:
        backlog = state["transport_backlog"]
        batches = state.get("transport_batches", [{"count": len(backlog), "poll": state["transport_poll"]}])
        if batches == [] and backlog == []:
            batches = [{"count": 0, "poll": state["transport_poll"]}]
        if not isinstance(batches, list) or not batches or batches[0]["poll"] != state["transport_poll"]:
            raise ValueError
        offset = 0
        previous = None
        for batch in batches:
            count = batch["count"]
            if (set(batch) != {"count", "poll"} or type(count) is not int
                    or count < (1 if backlog else 0) or offset + count > len(backlog)):
                raise ValueError
            _transport_context(profile, {"transport_poll": batch["poll"],
                "transport_backlog": backlog[offset:offset + count], "cursor": state["cursor"]})
            if previous and any(record["byte_offset"] < previous["sources"][record["source"]]["offset"]
                                for record in backlog[offset:offset + count]):
                raise ValueError  # A count edit cannot move older records into a later eligible capture.
            previous = batch["poll"]["next_cursor"]
            offset += count
        if offset != len(backlog) or (not backlog and len(batches) != 1):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise Refused("transport batch partition is missing or malformed; preserve the original queue and owner") from None
    return list(batches)


def _refresh(profile_id: str, profile: dict, state: dict, *, action_scope=True, include_diagnostics=False,
             persist=True) -> dict:
    """Capture into the working state; source failures always persist their rebind barrier."""
    backlog = state["transport_backlog"]
    if not isinstance(backlog, list):
        raise Refused("transport backlog is malformed; preserve its captured provenance and owner")
    batches = _transport_batches(profile, state) if backlog else []
    from observation import poll_action_logs
    reader = poll_action_logs if action_scope else poll_logs
    world = _world_keys(profile)
    poll = reader(
        world["run_id"], world["branch_id"], profile["_sources"], state["cursor"],
        max_records=200, max_bytes_per_source=1_048_576,
        transport_capture=True,
    )
    diagnostics = []
    if action_scope and include_diagnostics:
        for name, path in profile['_sources'].items():
            if name == 'debug':
                continue
            auxiliary_cursor = {**state['cursor'], 'sources': {name: state['cursor']['sources'][name]}}
            try:
                auxiliary = poll_logs(world['run_id'], world['branch_id'], {name:path}, auxiliary_cursor,
                                      max_records=200, max_bytes_per_source=1_048_576)
                poll['next_cursor']['sources'][name] = auxiliary['next_cursor']['sources'][name]
            except (OSError, ValueError) as diagnostic:
                auxiliary = {'records': [], 'source_status': {name:{'status':'UNAVAILABLE', 'error':str(diagnostic)}},
                             'gap':True, 'truncated':False, 'live_eligible':False}
            diagnostics.append(auxiliary)
    try:
        records = transport_records(poll)
    except ValueError as exc:
        state["rebind_required"] = True
        _save_state(profile_id, state)
        raise Refused(f"T2 rejected this log segment; explicit rebind required: {exc}") from exc
    if poll.get("gap"):
        state["rebind_required"] = True
        _save_state(profile_id, state)
        raise Refused("T2 detected a log gap; explicit rebind required")
    fresh_context = {**poll, "records": []}
    if records:
        _transport_context(profile, {
            "transport_poll": fresh_context, "transport_backlog": records, "cursor": poll["next_cursor"],
        })
    if len(backlog) + len(records) > MAX_BACKLOG:
        raise Refused("unreconciled transport backlog is full; reconcile before reading more")
    state["cursor"] = poll["next_cursor"]
    state["transport_backlog"] = backlog + records
    if records:
        batches.append({"count": len(records), "poll": fresh_context})
    state["transport_batches"] = batches
    state["transport_poll"] = batches[0]["poll"] if batches else fresh_context
    prior = state.get("observation")
    if prior is not None:
        current_binding = (poll["run_id"], poll["branch_id"], poll.get("epoch"))
        prior_binding = (
            prior.get("run_id"), prior.get("branch_id"), prior.get("epoch"),
        ) if isinstance(prior, dict) else None
        generation = poll["next_cursor"]["sources"].get("debug", {}).get("generation")
        if prior_binding != current_binding:
            state["rebind_required"] = True
            _save_state(profile_id, state)
            raise Refused("saved observation belongs to another run, branch, or epoch; explicit recovery required")
        if prior.get("log_generation") != generation:
            state["rebind_required"] = True
            _save_state(profile_id, state)
            raise Refused("saved observation belongs to another log generation; explicit recovery required")
    request = state.get('request_binding') or {}
    evidence_binding = (prior or {}).get('evidence_binding') if request.get('channel') == 'gui' else request
    state["observation"] = fold_observation(poll, prior=prior, request_binding=evidence_binding)
    view=state['observation']
    if ((view.get('evidence_binding') or {}).get('action')==0
            and view.get('terminal_verified') is True and view.get('identity_verified') is True
            and view.get('capture_eligible') is True and view.get('typed_fields',{}).get('game_date')):
        state['latest_basic_observation']=deepcopy(view)
    if persist:
        if len(json.dumps(state, ensure_ascii=False).encode("utf-8")) > MAX_STATE_BYTES:
            raise Refused("captured batches exceed the profile state limit; preserve the cursor and queue for inspection")
        _save_state(profile_id, state)
    if diagnostics:
        presentation = {**poll,
            'records': poll['records'] + [record for item in diagnostics for record in item['records']],
            'source_status': {**poll['source_status'], **{name:status for item in diagnostics
                              for name,status in item['source_status'].items()}},
            'gap': bool(poll['gap'] or any(item['gap'] for item in diagnostics)),
            'truncated': bool(poll['truncated'] or any(item['truncated'] for item in diagnostics)),
            'live_eligible': bool(poll['live_eligible'] and all(item['live_eligible'] for item in diagnostics)),
            'action_live_eligible': poll['live_eligible']}
        presentation.pop('action_source_scope', None)
        return presentation
    return poll


def _ingest(profile_id: str, profile: dict, state: dict, transport: Transport, *,
            refresh_committed=False) -> dict:
    batches = _transport_batches(profile, state)
    world = _world_keys(profile)
    result = None
    for index, batch in enumerate(batches):
        outcome = transport.ingest(
            state["transport_backlog"][:batch["count"]], poll=batch["poll"],
            run_id=world["run_id"], branch_id=world["branch_id"],
        )
        if result is None or outcome["phase"] != "idle":
            result = outcome
        if refresh_committed and batch["count"] == 0 and state.get("transport_batches") == []:
            # _refresh already committed the cursor and metadata. A synthetic
            # empty batch can advance T1, but it removes no queued T6 record.
            continue
        state["transport_backlog"] = state["transport_backlog"][batch["count"]:]
        state["transport_batches"] = batches[index + 1:]
        if state["transport_batches"]:
            state["transport_poll"] = state["transport_batches"][0]["poll"]
        _save_state(profile_id, state)  # Only a successfully folded batch leaves the queue.
    submitted = state.get("request_binding")
    if submitted and isinstance(result, dict) and result.get("request_id") == submitted.get("request_id"):
        result["submitted_at_utc"] = submitted["submitted_at_utc"]
    return result


def _window(profile: dict, require_binding: bool) -> Any:
    config = profile.get("_window")
    if not config:
        raise Refused("profile has no explicit window binding")
    if os.name != "nt":
        raise Refused("T5 Win32 lifecycle operations are available only on Windows")
    if not require_binding:
        return config, lifecycle.Win32()
    if "created_filetime" not in config:
        raise Refused("profile requires a fresh created_filetime and hwnd from window_discover")
    try:
        hwnd = int(config["hwnd"], 0) if isinstance(config["hwnd"], str) else int(config["hwnd"])
        binding = lifecycle.Binding(int(config["pid"]), str(config["exe"]), int(config["created_filetime"]), hwnd)
    except (KeyError, TypeError, ValueError) as exc:
        raise Refused(f"invalid explicit window binding: {exc}") from exc
    return binding, lifecycle.Win32()


def _only(parameters: dict, allowed: set[str]) -> None:
    extra = set(parameters) - allowed
    if extra:
        raise Refused(f"unsupported parameters: {', '.join(sorted(extra))}")


def _cold_observation_path(token: str) -> Path:
    if not isinstance(token, str) or not re.fullmatch(r"ck3rt_[0-9a-f]{32}", token):
        raise Refused("cold-session binding requires the exact launch.desktop token")
    return SESSIONS / f"{token}.observation.json"


def _check_cold_session(profile_id: str, profile: dict, state: dict, *, current: bool = True,
                        source_scope=None) -> dict:
    """A restart consumes only a committed handoff, with its original lower boundary."""
    if source_scope not in (None, 'debug-only-action-v1'):
        raise Refused('unsupported cold action source scope; preserve original capture semantics')
    session = state.get("cold_session")
    if session is None:
        raise Refused("cold observation is UNBOUND; use normal cold_session_bind with the exact expected_attempt before close")
    try:
        receipt = bootstrap._read_json(_cold_observation_path(session["launch"]["desktop"]))
        initial, cursor = session["initial_cursor"], state["cursor"]
        valid = (receipt.get("phase") == "BOUND" and receipt.get("session") == session
                 and state.get("previous_observation") == receipt.get("previous_observation")
                 and session["profile_id"] == profile_id and session["profile"] == _fingerprint(profile)
                 and type(initial['epoch']) is int and type(cursor['epoch']) is int
                 and all(initial[key] == profile[key] for key in ('run_id','branch_id','epoch'))
                 and all(cursor[key] == _world_keys(profile)[key] for key in ('run_id','branch_id','epoch'))
                 and initial["historical"] is False and cursor["historical"] is False
                 and set(initial["sources"]) == set(cursor["sources"]) == set(profile["_sources"])
                 and all(part["generation"] == initial["sources"][name]["generation"]
                         and part["prefix"] == initial["sources"][name]["prefix"]
                         and part["blocked"] is False and type(part["offset"]) is int
                         and part["offset"] >= initial["sources"][name]["offset"]
                         for name, part in cursor["sources"].items()
                         if source_scope is None or name == 'debug')
                 and (source_scope is None or 'debug' in cursor['sources']))
    except (KeyError, TypeError, AttributeError) as exc:
        raise Refused("cold observation session is malformed; preserve its original history and owner; no automatic binding") from exc
    if current:
        exe = cold_start.executable(profile["cold_start"]["exe"])
        _, latest = cold_start._latest(cold_start.record_path(SESSIONS, exe), exe)
        valid = (valid and latest is not None and latest.get("phase") == "PROCESS_CREATED"
                 and not any(key in latest for key in ("terminal", "error", "cleanup_pending", "cleanup_errors"))
                 and all(latest.get(key) == value for key, value in session["launch"].items()))
        initial = _entry_spec(profile)
        saved = "saved_entry" in profile.get("cold_start", {})
        native = "native_world" in profile.get("cold_start", {})
        if initial is not None or "initial_world" in session:
            valid = (valid and initial == session.get("initial_world")
                     and latest.get("native_world" if native else "saved_entry" if saved else "initial_world") == {"spec": initial, "binding": _initial_binding(profile_id, profile)}
                     and session.get("entry_mode") == ("owned_native" if native else "owned_saved" if saved else None))
    if not valid:
        raise Refused("cold observation handoff is partial, foreign or changed; preserve its history and owner")
    if current and "previous_transport" in receipt:
        transport = _transport(profile_id, profile)
        if (transport._check_cold_context(profile["_binding"]) != receipt
                or transport.state.get("cold_handoff", {}).get("attempt") != session["launch"]["desktop"]):
            raise Refused("cold observation and authoritative transport context differ")
    return receipt


def _cold_state(receipt: dict) -> dict:
    session = receipt["session"]
    return {"v": 1, "profile": session["profile"], "cursor": session["initial_cursor"],
            "observation": None, "request_binding": None, "transport_backlog": [],
            "cold_session": session, "previous_observation": receipt["previous_observation"]}


def _initial_binding(profile_id, profile):
    return {**{key: profile[key] for key in ("run_id", "branch_id", "observation_id", "epoch")},
            "profile_id": profile_id, "profile": _fingerprint(profile)}


def _entry_spec(profile):
    cold = profile.get("cold_start", {})
    return cold.get("initial_world", cold.get("saved_entry", cold.get("native_world")))


def _require_startup_handoff(profile_id, profile):
    if "saved_entry" in profile.get("cold_start", {}):
        prep = bootstrap.OwnedContinue(SESSIONS, profile["_domain"], profile["cold_start"]["exe"],
                                      binding=_initial_binding(profile_id, profile))
        if prep.transaction is None or prep.transaction.get("startup_handoff", {}).get("phase") != "COMPLETE":
            raise Refused("original saved-entry startup handoff is incomplete/UNKNOWN; no business effect or namespace clear")


def _check_initial_world(state):
    initial = (state.get("cold_session") or {}).get("initial_world")
    continuation = _clock_world(state)
    if initial is not None and continuation is not None:
        initial = dict(initial, game_date=continuation['game_date'])
    if initial is not None or continuation is not None:
        observation = state.get("observation")
        if not isinstance(observation, dict) or observation.get("live_available") is not True:
            raise Refused("initial world needs a fresh real target sample; no menu-preview actor or mismatched-world action")
        selected = {'game_date', 'player_character', 'root_character'}
        if initial is not None:
            selected |= bootstrap.entry_world_fields(initial)
        fields = query_observed_fields(observation, sorted(selected), allowed_fields=SUPPORTED_FIELDS)
        try:
            if fields['stale'] or fields['errors'] or fields['missing_fields']:
                raise ValueError('target sample is stale or incomplete')
            if initial is not None:
                bootstrap.validate_entry_world(initial, fields['typed_values'])
            elif fields['typed_values']['game_date'] != continuation['game_date']:
                raise ValueError('actual date differs from validated clock continuation')
            if continuation is not None and fields['typed_values']['player_character'] != continuation['player']:
                raise ValueError('current ROOT differs from validated clock continuation')
        except ValueError as exc:
            raise Refused(str(exc)) from exc


def _cold_session_bind(profile_id: str, profile: dict, path: Path, latest: dict,
                       transaction: bootstrap.Continue, token: str) -> dict:
    """One launch-owned EOF handoff; old evidence is retained, never re-ingested."""
    receipt_path = _cold_observation_path(token)
    if not latest or latest["desktop"] != token or "bootstrap_owner" not in latest:
        raise Refused("cold_session_bind requires the latest exact launch and Continue owner")
    transaction.verify_owner(latest)
    if (transaction.transaction["phase"] != "PREPARED" or transaction.spec != transaction.transaction["spec"]
            or any(item.exists() or item.is_symlink() for item in (
                transaction.owner_path.with_name(transaction.owner_path.name + ".tmp"),
                transaction.transaction_path.with_name(transaction.transaction_path.name + ".tmp")))
            or list(SESSIONS.glob(receipt_path.name + ".*.tmp"))
            or list(SESSIONS.glob(_state_path(profile_id).name + ".*.tmp"))):
        raise Refused("Continue or observation preparation is unresolved; preserve its files")
    state = _load_state(profile_id, profile, allow_rebind=True)
    receipt = bootstrap._read_json(receipt_path) if receipt_path.exists() or receipt_path.is_symlink() else None
    identity = {key: latest[key] for key in ("exe", "desktop", "pid", "tid", "created_filetime", "session")}
    if receipt is not None and (receipt.get("phase") not in {"PREPARING", "BOUND"}
            or receipt["session"]["profile_id"] != profile_id
            or receipt["session"]["profile"] != _fingerprint(profile)
            or receipt["session"]["launch"] != identity):
        raise Refused("this launch's observation boundary already belongs to another or unknown handoff")
    if receipt is not None and receipt["phase"] == "BOUND":
        _load_state(profile_id, profile)
        if poll_logs(profile["run_id"], profile["branch_id"], profile["_sources"], state["cursor"])["gap"]:
            raise Refused("committed cold-session logs changed; an idempotent call cannot reseed them")
        return {"status": "ALREADY_BOUND", "cold_session": state["cold_session"],
                "request_published": False, "runtime_verified": False}
    transport = _transport(profile_id, profile)
    with _slot_lock(transport.slot_path):
        transport.state = transport._load(locked=True)
        journal = transport.state
        if (not transport.slot_path.is_file() or transport.slot["owner"] is not None
                or journal["pending"] is not None or journal["requires_rebind"] or journal["sealed_unknown"]
                or _migration_bytes(transport.request_path) not in MIGRATION_IDLE_BYTES):
            raise Refused("cold observation handoff needs a settled idle journal; preserve pending/UNKNOWN and shared owners")
        previous_transport = (receipt["previous_transport"] if receipt and "previous_transport" in receipt
                              else transport.cold_history(profile["_binding"]))
        if any(item.with_name(item.name + ".tmp").exists() for item in (
                transport.slot_path, transport.journal_path, transport.request_path)):
            raise Refused("shared request preparation is partial; preserve its files")
        if receipt is None:
            _refuse_active_workflow(profile_id, profile, state, except_key="invite_knights", transport=transport)
            if state.get("invite_knights") is not None or (previous_transport is None and state.get("request_binding") is not None):
                raise Refused("cold observation handoff cannot replace an existing request or workflow")
            if previous_transport is not None:
                result, submitted = previous_transport["last_result"], state.get("request_binding")
                if (not isinstance(submitted, dict)
                        or any(key not in submitted for key in ("run_id", "branch_id", "observation_id", "epoch",
                                                               "request_id", "action", "channel", "operation", "submitted_at_utc"))
                        or any(result.get(key) != value for key, value in submitted.items()
                        if key not in {"phase", "ack_seen"})
                        or previous_transport["transport_observation"]["log_generation"] != state["cursor"]["sources"]["debug"]["generation"]):
                    raise Refused("used journal and retained CLI request/capture context differ")
            if (not isinstance(state["transport_backlog"], list)
                    or type(state["cursor"]["epoch"]) is not int
                    or any(state["cursor"][key] != profile[key] for key in ("run_id", "branch_id", "epoch"))
                    or state["cursor"]["historical"] is not False
                    or set(state["cursor"]["sources"]) != set(profile["_sources"])):
                raise Refused("retained observation binding or queue is malformed; preserve it for inspection")
            if state.get("cold_session") is not None:
                _check_cold_session(profile_id, profile, state, current=False)
            if state["transport_backlog"]:
                _transport_batches(profile, state)
        else:
            if state != receipt["previous_observation"] and state != _cold_state(receipt):
                raise Refused("interrupted handoff state changed; preserve it instead of replaying")
        with transaction.binding_lease() as (lease, planned):
            status = cold_start.operate("cold_status", latest["exe"], path, _atomic_json)
            if (status.get("status") != "RUNNING" or status.get("non_input_at_sample") is not True
                    or status.get("cleanup_errors") or any(status["launch"].get(key) != value for key, value in identity.items())):
                raise Refused("cold-session handoff needs a fresh exact RUNNING non-input owner")
            if receipt is None:
                for source in profile["_sources"].values():
                    bootstrap._plain(source)
                cursor = seed_cursor(profile["run_id"], profile["branch_id"], profile["_sources"],
                    epoch=profile["epoch"], at_end=True,
                    min_mtime_ns=(identity["created_filetime"] - 116444736000000000) * 100,
                    min_mtime_source="debug")
                old, debug = state["cursor"]["sources"]["debug"], cursor["sources"]["debug"]
                prefix_changed = debug["prefix"][:len(old["prefix"])] != old["prefix"]
                first_owned_content = (transaction.transaction.get("mode") in {"owned_initial", "owned_saved", "owned_native"}
                    and previous_transport is None and old["offset"] == 0 and old["prefix"] == "")
                if (not debug["prefix"] or not (debug["generation"] != old["generation"]
                        or debug["offset"] < old["offset"] or prefix_changed or first_owned_content)):
                    raise Refused("debug log has no justified reset after this cold creation")
                receipt = {"phase": "PREPARING", "previous_observation": state,
                           "session": {"profile_id": profile_id, "profile": _fingerprint(profile),
                                       "launch": identity, "initial_cursor": cursor}}
                if transaction.transaction.get("mode") in {"initial_world", "owned_initial", "owned_saved", "owned_native"}:
                    receipt["session"]["initial_world"] = transaction.transaction["spec"]
                if transaction.transaction.get("mode") in {"owned_saved", "owned_native"}:
                    receipt["session"]["entry_mode"] = transaction.transaction["mode"]
                if previous_transport is not None:
                    receipt.update(previous_transport=previous_transport, transport_journal=transport.owner_key,
                                   transport_binding={key: profile[key] for key in ("run_id", "branch_id", "observation_id", "epoch")})
                if (len(json.dumps(_cold_state(receipt), ensure_ascii=False).encode("utf-8")) > MAX_STATE_BYTES
                        or len(json.dumps(receipt, ensure_ascii=False).encode("utf-8")) > bootstrap.MAX_JOURNAL):
                    raise Refused("preserved cold observation history exceeds the profile state bound")
            if poll_logs(profile["run_id"], profile["branch_id"], profile["_sources"], receipt["session"]["initial_cursor"])["gap"]:
                raise Refused("cold boundary changed during handoff; preserve the original history")
            transaction.verify_owner(latest)
            if (bootstrap._read_json(transaction.transaction_path) != transaction.transaction
                    or lease is not None and bootstrap._bytes(lease) != planned):
                raise Refused("Continue ownership changed during handoff")
            if not receipt_path.exists():
                with receipt_path.open("x", encoding="utf-8", newline="\n") as stream:
                    json.dump(receipt, stream, ensure_ascii=False, sort_keys=True)
                    stream.flush()
                    os.fsync(stream.fileno())
            if "previous_transport" in receipt:
                transport.commit_cold_handoff(receipt_path, receipt)
            _save_state(profile_id, _cold_state(receipt))
            _atomic_json(receipt_path, {**receipt, "phase": "BOUND"})
    return {"status": "BOUND", "cold_session": receipt["session"],
            "captured_history_preserved": True, "request_published": False, "runtime_verified": False}


def _close_header_case_path(token):
    return _cold_observation_path(token).with_name(token + ".close-header-case.json")


def _register_close_header_case(profile_id, expected_attempt, draft_path):
    """Private trusted-operator import, never a CLI/MCP operation or caller success flag.

    The operator's explicit adoption supplies authority; local hashes bind frozen bytes,
    not provenance. This function does not sample the OS, post input or edit a protocol.
    """
    base = ROOT / "_local/runtime-mcp/background-control"
    draft_path = bootstrap._plain(Path(draft_path))
    if not draft_path.is_relative_to(base):
        raise Refused("close-header draft must be a local controlled review artifact")
    with _profile_lock(profile_id), ExitStack() as leases:
        profile = _load_profile(profile_id)
        exe = cold_start.executable(profile["cold_start"]["exe"])
        path = cold_start.record_path(SESSIONS, exe)
        owner_path = bootstrap.owner_path(SESSIONS, profile["ck3_user_dir"])
        leases.enter_context(_profile_lock(path.stem))
        leases.enter_context(_profile_lock(owner_path.stem))
        _, latest = cold_start._latest(path, exe)
        domain = profile.get("_domain")
        if (domain is None or not latest or latest.get("desktop") != expected_attempt
                or latest.get("bootstrap_owner") != str(owner_path)):
            raise Refused("close-header import needs the exact original domain/Continue owner")
        transaction = bootstrap.OwnedContinue(SESSIONS, domain, exe, binding=_initial_binding(profile_id, profile))
        transaction.verify_owner(latest)
        state = _load_state(profile_id, profile)
        session = _check_cold_session(profile_id, profile, state)["session"]
        domain.native_material_leases(leases)
        def frozen(path):
            stream = leases.enter_context(bootstrap.open_file(path))
            raw = stream.read(MAX_STATE_BYTES + 1)
            if len(raw) > MAX_STATE_BYTES:
                raise Refused("close-header frozen evidence exceeds its existing state bound")
            return raw
        draft = bootstrap._json(frozen(draft_path))
        if (set(draft) != {"v", "profile_id", "expected_attempt", "files"} or type(draft["v"]) is not int
                or draft["v"] != 1 or draft["profile_id"] != profile_id or draft["expected_attempt"] != expected_attempt
                or set(draft["files"]) != {"command", "exit", "stdout", "stderr", "witness", "review"}):
            raise Refused("close-header draft is incomplete or foreign")
        data, paths = {}, {}
        for key, reference in draft["files"].items():
            relative = Path(reference["path"])
            resolved = bootstrap._plain(ROOT / relative)
            if relative.is_absolute() or not resolved.is_relative_to(base / "review"):
                raise Refused("close-header inputs must be frozen local review files")
            data[key], paths[key] = frozen(resolved), resolved
            if hashlib.sha256(data[key]).hexdigest() != reference["sha256"]:
                raise Refused("close-header frozen input changed")
        stem = paths["command"].name.removesuffix(".command.json")
        if (paths["command"].name != stem + ".command.json" or any(paths[key] != paths["command"].with_name(stem + suffix)
                for key, suffix in (("exit", ".exit.json"), ("stdout", ".stdout.txt"), ("stderr", ".stderr.txt")))):
            raise Refused("close-header receipt is not one original command bundle")
        command, receipt, response, witness = (bootstrap._json(data[key]) for key in ("command", "exit", "stdout", "witness"))
        proof = latest["native_exit"]
        started, finished = (datetime.fromisoformat(receipt[key]) for key in ("started_at_utc", "ended_at_utc"))
        original = datetime.fromisoformat(proof["started_at_utc"])
        if (type(command.get("attempts")) is not int or command["attempts"] != 1
                or command.get("argv", [])[-3:] != ["cold_close_request", "--profile", profile_id]
                or len(command["argv"]) < 4 or Path(command["argv"][-4]).resolve() != (ROOT / "tools/ck3-runtime-mcp/cli.py").resolve()
                or Path(command["cwd"]).resolve() != ROOT.resolve()
                or command["started_at_utc"] != receipt["started_at_utc"]
                or any(value.tzinfo is None for value in (started, finished, original)) or not started <= original <= finished
                or type(receipt.get("actual_child_exit")) is not int or receipt["actual_child_exit"] != 0
                or receipt.get("stdout_bytes") != len(data["stdout"]) or receipt.get("stderr_bytes") != 0 or data["stderr"]
                or response.get("operation") != "cold_close_request" or response.get("status") != "UNKNOWN"
                or response.get("error") != "LifecycleError: unqualified or foreign owned exit record"
                or response.get("consumer") != "OWNED_GUI_SHORTCUT" or response.get("request_enqueued") is not True
                or response.get("normal_no_save_exit") is not False or response.get("non_input_at_sample") is not True
                or response.get("launch") != latest or proof.get("failure") is not None
                or response.get("bootstrap", {}).get("binding") != _initial_binding(profile_id, profile)
                or response["bootstrap"].get("owner") != transaction.owner
                or response["bootstrap"].get("phase") != "PREPARED"
                or witness.get("original_cursor") != proof["log"]
                or type(witness.get("bounded_bytes")) is not int or not 0 < witness["bounded_bytes"] <= 65536
                or not isinstance(witness.get("rows"), list) or len(witness["rows"]) != 1):
            raise Refused("frozen normal-API header failure does not bind this retained original case")
        admission = {"kind": "registered_header_failure", "witness": {"raw": witness["rows"][0]},
                     "files": draft["files"]}
        cold_start._close_capture_admission(latest, domain, admission)
        if cold_start._exit_files(domain) != proof["before"]:
            raise Refused("close-header import cannot replace the original Save/Continue snapshot")
        case = {"v": 1, "binding": _initial_binding(profile_id, profile), "launch": latest,
                "session_sha256": hashlib.sha256(json.dumps(session, sort_keys=True).encode()).hexdigest(),
                "admission": admission, "registered_at_utc": datetime.now(timezone.utc).isoformat()}
        target = _close_header_case_path(expected_attempt)
        with target.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(case, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        return {"status": "REGISTERED", "case_path": str(target), "input_posted": False}


def _read_close_header_case(profile_id, profile, latest, session, leases):
    path = _close_header_case_path(latest["desktop"])
    if not path.exists() and not path.is_symlink():
        return None
    stream = leases.enter_context(bootstrap.open_file(path))
    raw = stream.read(MAX_STATE_BYTES + 1)
    if len(raw) > MAX_STATE_BYTES:
        raise Refused("registered close-header case exceeds its bound")
    case = bootstrap._json(raw)
    if (type(case.get("v")) is not int or case["v"] != 1 or case.get("binding") != _initial_binding(profile_id, profile)
            or case.get("launch") != latest or case.get("session_sha256") != hashlib.sha256(json.dumps(session, sort_keys=True).encode()).hexdigest()
            or case.get("admission", {}).get("kind") != "registered_header_failure"):
        raise Refused("registered close-header association is stale, changed or foreign")
    return {**case["admission"], "case_sha256": hashlib.sha256(raw).hexdigest(), "case_name": path.name}


def _prepare_owned_domain(profile_id, profile, *, rendering_selection=None, business_catalog_required=True,
                          material_selection=None, exit_carrier=None):
    """Shared allocation contract; the ordinary public operation keeps its original default."""
    if not profile.get("cold_start", {}).get("owned_userdata"):
        raise Refused("selected profile does not opt into owned userdata")
    if profile.get("_domain"):
        domain=profile['_domain']
        if exit_carrier is not None and domain.record.get('native_exit',{}).get('carrier',{}).get('name') != exit_carrier:
            raise Refused('existing exit material keeps its original explicit selection')
        if material_selection is not None and domain.record.get('material_selection') != material_selection:
            raise Refused('existing material keeps its original explicit selection')
        if rendering_selection is not None:
            if domain.record.get('rendering_contract',{}).get('selection')!=rendering_selection:
                raise Refused('existing material cannot migrate to selected rendering')
            with domain.rendering_input_lease():pass
        return {"operation":"owned_domain_prepare","status":"ALREADY_PREPARED","userdata":domain.record}
    if _state_path(profile_id).exists() or (SESSIONS / (profile_id + ".transport.json")).exists():
        raise Refused("existing profile history cannot be redirected to a new domain")
    if ("native_world" in profile["cold_start"]
            and cold_start.installed_game_version(profile["cold_start"]["exe"]) != profile["cold_start"]["native_world"]["game_version"]):
        raise Refused("native-world preparation requires the exact bound installed release")
    if business_catalog_required and bootstrap.is_pfa1_world(profile['cold_start'].get('native_world')):
        config = profile.get('_mod_tests')
        if config is None:
            raise Refused('selected business preparation requires its bound Mod catalog')
        catalog = ROOT / '_local/runtime-mcp/materials/pfa1-current/mod_tests.json'
        if config != {'path': catalog.resolve(),
                'sha256': hashlib.sha256(catalog.read_bytes()).hexdigest(), 'dispatch_id': 3}:
            raise Refused('new pfa1 policy requires the actual current fixed dispatch/catalog binding')
    SESSIONS.mkdir(parents=True, exist_ok=True)
    # The selected world is provenance; an optional business catalog selects its own material.
    config = profile.get('_mod_tests')
    if material_selection is None:
        material_selection = ('runtime_core' if bootstrap.is_runtime_world(profile['cold_start'].get('native_world'))
            or not business_catalog_required and (config is None or config.get('dispatch_id') == 1) else None)
    domain = bootstrap.OwnedDomain.prepare(SESSIONS / (profile_id + ".userdata.json"),
        ROOT / "_local/runtime_mcp/owned_userdata", profile_id=profile_id, profile=_fingerprint(profile),
        initial_world=profile["cold_start"].get("initial_world"), saved_entry=profile["cold_start"].get("saved_entry"),
        native_world=profile["cold_start"].get("native_world"), repo=ROOT,rendering_selection=rendering_selection,
        material_selection=material_selection,exit_carrier=exit_carrier)
    return {"operation":"owned_domain_prepare","status":"PREPARED","userdata":domain.record,"runtime_verified":False}


def _monitor_store(profile_id):
    from runtime_monitor import Store
    return Store(SESSIONS / (profile_id + '.monitor'))


def _monitor_auto(profile_id, monitor_id):
    import monitor_host
    try:
        return monitor_host.start(_monitor_store(profile_id), monitor_id)
    except (OSError, ValueError) as error:
        return {'mode': 'AUTOMATIC_UNAVAILABLE', 'local_alive': False, 'error': repr(error)}


def _monitor_operation(operation, profile_id, parameters):
    import monitor_host
    import runtime_monitor
    store = _monitor_store(profile_id)
    try:
        if operation == 'monitor_start':
            _only(parameters, {'start_at'})
            from monitor_profile import monitor_config
            config = monitor_config(profile_id, profiles=PROFILES, sessions=SESSIONS,
                                    owned_base=ROOT / '_local/runtime_mcp/owned_userdata')
            result = store.start(config['binding'], config['sources'], start=parameters.get('start_at', 'now'))
        else:
            _only(parameters, {'monitor_id', 'after', 'limit'} if operation == 'monitor_read' else {'monitor_id'})
            monitor_id = parameters.get('monitor_id')
            if operation == 'monitor_read':
                requested_limit = parameters.get('limit', 100)
                if type(requested_limit) is not int or requested_limit < 1:
                    raise Refused('limit must be a positive integer; history is available through pagination')
                effective_limit = min(requested_limit, runtime_monitor.MAX_READ_RECORDS)
                result = store.read(monitor_id, after=parameters.get('after', 0), limit=effective_limit)
                result.update(requested_limit=requested_limit, effective_limit=effective_limit)
            elif operation == 'monitor_status':
                result = store.status(monitor_id)
                from monitor_state import latest
                cached = result.get('latest_passive_state')
                result['latest_state'] = latest([cached] if cached else [], result['binding'])
                if result['phase'] == 'STOPPED':
                    result['latest_state'].update(historical=True, current_world='NOT_CHECKED')
                    if result['latest_state']['typed_values']:
                        result['latest_state']['status'] = 'HISTORICAL'
            elif operation == 'monitor_stop':
                result = monitor_host.stop(store, monitor_id)
            else:
                result = store.collect(monitor_id)
        result['collector'] = monitor_host.status(store, result['monitor_id'])
        return dict(result, operation=operation, actor_authority=False, transport_mutated=False)
    except runtime_monitor.Busy:
        return {'operation': operation, 'status': 'BUSY', 'reason': 'another bounded monitor collector holds the store',
                'monitor_id': parameters.get('monitor_id'), 'actor_authority': False, 'transport_mutated': False}
    except (runtime_monitor.Error, OSError, ValueError, KeyError, TypeError) as error:
        raise Refused('monitor: ' + str(error)) from error


def _query_fields(profile_id: str, profile: dict, parameters: dict) -> dict:
    """Project one atomically replaced snapshot without taking a writer's lock."""
    _only(parameters, {"fields"})
    fields = parameters.get("fields")
    if (not isinstance(fields, list) or not 1 <= len(fields) <= len(SUPPORTED_FIELDS) or
            any(not isinstance(field, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", field) for field in fields)):
        raise Refused(f"fields must contain 1 to {len(SUPPORTED_FIELDS)} simple field names")
    state = (_read_retained_state(profile_id) if profile is None else
             _load_state(profile_id, profile, retained_only=True))
    if state.get("observation") is None and state.get('latest_basic_observation') is None:
        raise Refused("observe or reconcile this profile before querying fields")
    view=state.get('observation');selection='retained_observation'
    if not (view or {}).get('typed_fields',{}).get('game_date') and state.get('latest_basic_observation') is not None:
        view=state['latest_basic_observation'];selection='retained_basic_state'
        cursor=state['cursor']
        if (any(view.get(key)!=cursor.get(key) for key in ('run_id','branch_id','epoch'))
                or view.get('log_generation')!=cursor['sources']['debug']['generation']):
            raise Refused('retained basic state belongs to another branch or source generation')
    view = deepcopy(view)
    now = datetime.now(timezone.utc)
    submitted = (view.get("sampled_interval_utc") or {}).get("after")
    age = (now - datetime.fromisoformat(submitted)).total_seconds() if submitted else None
    view["age_seconds"] = age
    view["stale"] = bool(view.get("stale", True) or age is None or not 0 <= age <= 5
                         or state.get("rebind_required"))
    view["live_available"] = bool(view.get("live_available") and not view["stale"])
    return {
        "operation": "query_fields",
        "runtime_verification": "NOT_VERIFIED",
        "historical": True, "current_world": "NOT_CHECKED", "read_at_utc": now.isoformat(),
        "retained_profile":state['profile'], "current_profile_binding":"NOT_CHECKED",
        "snapshot_selection":selection,
        "source_request":{key:(view.get('evidence_binding') or {}).get(key) for key in ('epoch','request_id','action','submitted_at_utc')},
        "fields": query_observed_fields(view, fields, allowed_fields=SUPPORTED_FIELDS,live_required=False),
    }


_IDENTITY_READS = frozenset({'snapshot', 'window_discover', 'window_status',
                             'cold_status', 'cold_process_status'})


def _read_operation_profile(profile_id: str, operation: str) -> dict:
    """Select only the input consumed by a read; no launch/world/material authority."""
    profile = _profile_document(profile_id)
    try:
        if operation == 'snapshot':
            # The selected file remains explicitly attributed to this run and branch.
            from transport import IDENTITY
            if any(not isinstance(profile.get(key), str) or not IDENTITY.fullmatch(profile[key])
                   for key in ('run_id', 'branch_id')):
                raise Refused('snapshot run_id and branch_id must be 1-128 safe ASCII characters')
            selected = profile.get('snapshot')
            if not isinstance(selected, dict) or set(selected) - {'path', 'sha256'}:
                raise Refused('snapshot must contain only path and optional sha256')
            path = _path(selected.get('path'), 'snapshot.path')
            digest = selected.get('sha256')
            if digest is not None and (not isinstance(digest, str) or not re.fullmatch(r'[a-fA-F0-9]{64}', digest)):
                raise Refused('snapshot.sha256 must be 64 hexadecimal characters')
            return dict(profile, _snapshot={'path': path, 'sha256': digest})
        if operation in {'window_discover', 'window_status'}:
            window = profile.get('window')
            if not isinstance(window, dict) or set(window) - {'pid', 'exe', 'created_filetime', 'hwnd'}:
                raise Refused('window must contain only pid, exe, created_filetime, and hwnd')
            if 'pid' not in window or not isinstance(window['pid'], int) or isinstance(window['pid'], bool):
                raise Refused('window.pid is required for lifecycle calls')
            _path(window.get('exe'), 'window.exe')
            if operation == 'window_status' and ('created_filetime' in window) != ('hwnd' in window):
                raise Refused('window status and mutations require both created_filetime and hwnd')
            return dict(profile, _window=window)
        if operation not in {'cold_status', 'cold_process_status'}:
            raise Refused('unsupported identity read operation')
        launch = profile.get('cold_start')
        entries = {'bootstrap', 'initial_world', 'saved_entry', 'native_world'}
        if (not isinstance(launch, dict) or 'exe' not in launch
                or set(launch) - (entries | {'exe', 'owned_userdata'})
                or len(entries & set(launch)) > 1):
            raise Refused('cold_start requires exe and one optional explicit entry')
        cold_start.executable(launch['exe'])
        # Normalize original provenance exactly as the full loader does. No world
        # validator, OwnedDomain, directory lease, or current material is opened.
        from monitor_profile import _normalized
        normalized, _ = _normalized(profile)
        return normalized
    except Refused:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise Refused(f'invalid selected read binding: {exc}') from exc


def _cold_read_bootstrap(record: dict | None) -> dict:
    """Project the original receipt's journal, never a new caller's preparation."""
    result = {'phase': 'NOT_PREPARED', 'read_lease_held': False, 'runtime_verified': False,
              'metadata_only': True, 'authority': False}
    if not record or not record.get('bootstrap_owner'):
        return result
    reference = record['bootstrap_owner']
    result['owner_reference'] = reference
    try:
        owner_path = Path(reference)
        if (owner_path.parent != SESSIONS or not re.fullmatch(r'cold-bootstrap-user-[0-9a-f]{64}\.json', owner_path.name)
                or owner_path.resolve().parent != SESSIONS.resolve()):
            raise ValueError('original bootstrap owner reference is outside the session registry')
        owner = bootstrap._read_json(owner_path)
        if (not isinstance(owner, dict) or set(owner) != {'v', 'user_dir', 'exe', 'attempt'}
                or owner['v'] != 1 or not isinstance(owner['user_dir'], str)
                or owner['exe'] != record['exe'] or owner['attempt'] != record['desktop']
                or not re.fullmatch(r'ck3rt_[0-9a-f]{32}', str(owner['attempt']))
                or (isinstance(record.get('userdata'), dict)
                    and record['userdata'].get('root') != owner['user_dir'])):
            raise ValueError('original bootstrap owner differs from the launch receipt')
        journal_path = SESSIONS / ('cold-bootstrap-' + owner['attempt'] + '.json')
        if journal_path.resolve().parent != SESSIONS.resolve():
            raise ValueError('original bootstrap journal is outside the session registry')
        journal = bootstrap._read_json(journal_path)
        if (not isinstance(journal, dict) or journal.get('owner') != owner
                or journal.get('phase') not in {'ORIGINAL_SAVED', 'PREPARED', 'RESTORED'}
                or journal.get('mode', 'continue') not in
                    {'continue', 'initial_world', 'owned_initial', 'owned_saved', 'owned_native'}):
            raise ValueError('original bootstrap journal owner or phase is unknown')
        phase, mode = journal['phase'], journal.get('mode', 'continue')
        result.update(phase=phase, owner=deepcopy(owner), input=deepcopy(journal['spec']),
            binding=deepcopy(journal['binding']), fixture_game_date=journal.get('fixture_game_date'),
            restoration='RESTORED' if phase == 'RESTORED' else 'PENDING',
            journal_reference=str(journal_path))
        if mode in {'initial_world', 'owned_initial', 'owned_native'}:
            result.update(mode=mode, continue_mutation='none', world_verified=False)
        elif mode == 'owned_saved':
            result.update(mode=mode, startup_handoff=deepcopy(journal.get('startup_handoff')),
                startup_retirement=deepcopy(journal.get('startup_retirement')), world_verified=False)
        if 'rendering_input' in journal or 'rendering_input' in record:
            result.update(rendering_input=deepcopy(journal.get('rendering_input')),
                rendering_observation=deepcopy(journal.get('rendering_observation')),
                effective_renderer='NOT_OBSERVED', effective_display_mode='NOT_OBSERVED')
    except (OSError, TypeError, ValueError, KeyError) as error:
        result.update(phase='OWNERSHIP_UNKNOWN', error=repr(error))
    return result


def _identity_read(operation: str, profile_id: str, parameters: dict) -> dict:
    """Read an artifact/window, or observe only the original cold process metadata."""
    _only(parameters, set())
    try:
        profile = _read_operation_profile(profile_id, operation)
        if operation == 'snapshot':
            selected = profile['_snapshot']
            return {'operation': operation, 'runtime_verification': 'NOT_VERIFIED',
                'snapshot': inspect_snapshot(selected['path'], profile['run_id'], profile['branch_id'],
                                             expected_sha256=selected['sha256'])}
        if operation in {'window_discover', 'window_status'}:
            binding, api = _window(profile, require_binding=operation == 'window_status')
            result = (lifecycle.discover(binding['pid'], binding['exe'], api)
                      if operation == 'window_discover' else lifecycle.status(binding, api))
            return {'operation': operation, 'read_only': True, **result}
        exe = cold_start.executable(profile['cold_start']['exe'])
        path = cold_start.record_path(SESSIONS, exe)
        # Native status can append an original terminal observation; serialize only
        # that receipt, never the unrelated userdata/Continue restoration resource.
        with _profile_lock(path.stem):
            _, record = cold_start._latest(path, exe)
            result = cold_start.operate(operation, exe, path, _atomic_json)
        launch = result.get('launch') or record or {}
        relations = []
        for key in ('initial_world', 'saved_entry', 'native_world'):
            if isinstance(launch.get(key), dict):
                entry = launch[key]
                binding = entry.get('binding') if isinstance(entry.get('binding'), dict) else {}
                relations.append({'entry': key, 'recorded_profile_id': binding.get('profile_id'),
                    'requested_profile_matches': binding == _initial_binding(profile_id, profile),
                    'requested_entry_matches': entry.get('spec') == profile['cold_start'].get(key)})
        return {'operation': operation, **result,
            'metadata_observing_read': True,
            'read_binding': {'selection': 'EXPLICIT_EXE_ORIGINAL_RECEIPT', 'authority': False,
                'recorded_attempt': launch.get('desktop'), 'requested_profile_id': profile_id,
                'entry_relations': relations},
            'bootstrap': _cold_read_bootstrap(launch)}
    except Refused:
        raise
    except (OSError, TypeError, ValueError, KeyError, TransportError, lifecycle.LifecycleError) as exc:
        raise Refused(f'{type(exc).__name__}: {exc}') from exc


def _dispatch(operation: str, profile_id: str, parameters: dict) -> dict:
    if operation not in OPERATIONS:
        raise Refused(f"unsupported operation: {operation}")
    passive = operation in {'observe', 'observation_summary'}
    profile = _passive_profile(profile_id) if passive else _load_profile(profile_id)
    if operation == "owned_domain_prepare":
        _only(parameters, set())
        return _prepare_owned_domain(profile_id,profile)
    if not passive and profile.get("cold_start", {}).get("owned_userdata") and not profile.get("_domain"):
        raise Refused("normal owned_domain_prepare is required before this profile is used")
    if operation in {'event_open', 'event_observe', 'event_select'}:
        return _run_event(operation, profile_id, profile, parameters)
    if operation == "owned_domain_qualify":
        _only(parameters, set())
        state = _load_state(profile_id, profile)
        domain, proof = _qualify_owned(profile_id, profile, state, entry=True)
        return {"operation": operation, "eligibility": proof, "runtime_verified": False}
    if operation in {"owned_checkpoint_start", "owned_checkpoint_step"}:
        _only(parameters, {'expected_previous_attempt'} if operation.endswith('_start') else set())
        return _owned_checkpoint(operation, profile_id, profile, **parameters)
    if operation == "migrate_legacy_slot":
        _only(parameters, {"migration"})
        migration = parameters.get("migration")
        if not isinstance(migration, dict):
            raise Refused("migrate_legacy_slot requires an explicit migration object")
        raw = _migration_bytes(PROFILES / f"{profile_id}.json")
        if hashlib.sha256(raw).hexdigest() != migration.get("profile_sha256"):
            raise Refused("migration does not bind the exact immutable selected profile bytes")
        original = _migration_json(raw)
        logical = Path(original["ck3_user_dir"]) / "run" / REQUEST_FILENAME
        if os.path.normcase(str(logical)) != os.path.normcase(migration["target"]["path"]):
            raise Refused("selected profile has a request-target alias or drift")
        return {"operation": operation, **Transport.migrate_legacy_slot(
            Path(profile["ck3_user_dir"]), SESSIONS / f"{profile_id}.transport.json", migration)}
    if operation in {"cold_start", "cold_status", "cold_process_status", "cold_close_request", "cold_close_reconcile", "cold_next_attempt", "cold_bootstrap_finalize", "cold_session_bind", "owned_startup_handoff", "cold_force_terminate"}:
        allowed = {"expected_previous_attempt"} if operation == "cold_next_attempt" else ({"expected_attempt"} if operation in {"cold_bootstrap_finalize", "cold_session_bind", "owned_startup_handoff", "cold_close_reconcile", "cold_force_terminate"} else set())
        if operation == 'cold_force_terminate':
            allowed.add('creator_exit_receipt')
        if operation in {'cold_start', 'cold_next_attempt'}:
            allowed.add('observation_run')
        _only(parameters, allowed)
        if not profile.get("cold_start"):
            raise Refused("profile has no explicit cold_start executable")
        if operation == "cold_force_terminate" and not profile.get("_domain"):
            raise Refused("force termination requires an existing Runtime-owned disposable userdata profile")
        exe = cold_start.executable(profile["cold_start"]["exe"])
        path = cold_start.record_path(SESSIONS, exe)
        # This derived name cannot be a public profile ID (>64 characters), so locks cannot alias.
        owner_path = bootstrap.owner_path(SESSIONS, profile["ck3_user_dir"])
        with _profile_lock(path.stem), ExitStack() as owner_locks:
            latest_path, latest = cold_start._latest(path, exe)
            previous_owner = Path(latest['bootstrap_owner']) if latest and 'bootstrap_owner' in latest else owner_path
            if (previous_owner.parent != SESSIONS
                    or not re.fullmatch(r'cold-bootstrap-user-[0-9a-f]{64}\.json', previous_owner.name)):
                raise Refused('launch Continue owner is not a canonical session reference')
            for owner_reference in sorted({owner_path, previous_owner}):
                owner_locks.enter_context(_profile_lock(owner_reference.stem))
            transaction = (bootstrap.OwnedContinue(SESSIONS, profile["_domain"], exe, binding=_initial_binding(profile_id, profile))
                if profile.get("_domain") else bootstrap.Continue(SESSIONS, profile["ck3_user_dir"], exe,
                spec=profile["cold_start"].get("bootstrap"),
                initial_world=profile["cold_start"].get("initial_world"),
                binding=(_initial_binding(profile_id, profile) if "initial_world" in profile["cold_start"] else
                         {key: profile[key] for key in ("run_id", "branch_id", "observation_id", "epoch")})))
            if latest and "bootstrap_owner" in latest:
                if previous_owner != owner_path:
                    if operation != 'cold_next_attempt' or parameters.get('expected_previous_attempt') != latest['desktop']:
                        raise Refused('different userdata requires cold_next_attempt with the exact previous token')
                    bootstrap.retired_predecessor(SESSIONS, latest, successor_user_dir=profile['ck3_user_dir'])
                else:
                    historical = (operation == "cold_next_attempt" and (transaction.initial_world is not None or transaction.saved_entry is not None or transaction.native_world is not None)
                                  and transaction.transaction is not None and transaction.transaction["phase"] == "RESTORED"
                                  and (cold_start._terminal(latest) or latest["phase"] == "PROCESS_ABSENT"))
                    transaction.verify_owner(latest, historical=historical)
            if operation == "cold_force_terminate":
                token = parameters.get("expected_attempt")
                if (not latest or not transaction.owner or token != latest["desktop"]
                        or token != transaction.owner["attempt"] or not isinstance(transaction, bootstrap.OwnedContinue)):
                    raise Refused("force termination requires the exact current owned expected_attempt")
                if parameters.get('creator_exit_receipt') is not None:
                    cold_start.reconcile_creator_cleanup(path, exe, _atomic_json, profile=profile_id,
                        expected_attempt=token, receipt_path=parameters['creator_exit_receipt'])
                return {"operation": operation, **cold_start.operate(operation, exe, path, _atomic_json,
                    expected_attempt=token, exit_domain=profile["_domain"]), "bootstrap": transaction.summary()}
            if operation == "cold_session_bind":
                return {"operation": operation, **_cold_session_bind(
                    profile_id, profile, path, latest, transaction, parameters.get("expected_attempt"))}
            if operation == "owned_startup_handoff":
                token = parameters.get("expected_attempt")
                if (not isinstance(transaction, bootstrap.OwnedContinue) or transaction.saved_entry is None
                        or not latest or not transaction.owner or token != latest["desktop"] or token != transaction.owner["attempt"]):
                    raise Refused("startup handoff requires this exact explicit owned saved-entry attempt")
                previous = transaction.transaction.get("startup_handoff")
                if previous is not None:
                    return {"operation": operation, "status": "COMPLETE" if previous.get("phase") == "COMPLETE" else "UNKNOWN",
                            "startup_handoff": previous, "mutation_replayed": False, "runtime_verified": False}
                if transaction.transaction["phase"] != "PREPARED":
                    raise Refused("startup handoff cannot create a new effect from restored/partial history")
                state = _load_state(profile_id, profile)
                _check_cold_session(profile_id, profile, state)
                _check_initial_world(state)
                bus = _transport(profile_id, profile)
                with _slot_lock(bus.slot_path):
                    bus.state = bus._load(locked=True)
                    _refuse_active_workflow(profile_id, profile, state, transport=bus)
                    if (bus.state["pending"] or bus.slot["owner"] or bus.state["requires_rebind"] or bus.state["sealed_unknown"]
                            or _migration_bytes(bus.request_path) not in MIGRATION_IDLE_BYTES):
                        raise Refused("startup handoff cannot clear pending/UNKNOWN/foreign request history")
                    status = cold_start.operate("cold_status", exe, path, _atomic_json)
                    if (status.get("status") != "RUNNING" or status.get("non_input_at_sample") is not True
                            or status.get("cleanup_errors") or status.get("launch") != latest):
                        raise Refused("startup handoff needs this exact RUNNING non-input owner")
                    _, qualification = _qualify_owned(profile_id, profile, state, bus=bus, entry=True)
                    result = transaction.retire_startup("startup_handoff", qualification)
                return {"operation": operation, "status": result["phase"], "startup_handoff": result,
                        "mutation_replayed": False, "runtime_verified": False}
            if operation == "cold_bootstrap_finalize":
                token = parameters.get("expected_attempt")
                if not transaction.owner or transaction.owner["exe"] != exe or token != transaction.owner["attempt"]:
                    raise Refused("finalize requires the exact Continue owner's expected_attempt and executable")
                if not latest or latest["desktop"] != token:
                    raise Refused("finalize cannot select another or unknown attempt")
                group = cold_start.finalize_process_group(latest_path, latest, _atomic_json)
                return {"operation": operation, **transaction.finalize(latest), 'owned_process_group': group}
            launching = operation in {"cold_start", "cold_next_attempt"}
            if launching:
                replay = operation == "cold_next_attempt" and latest and latest.get("previous_attempt") == parameters.get("expected_previous_attempt")
                if not replay:
                    transaction.guard_launch()
                    if transaction.spec is not None:
                        transport = _transport(profile_id, profile)
                        if transport.slot["owner"] is not None or transport.slot_path.with_name(transport.slot_path.name + ".lock").exists():
                            raise Refused("shared request slot is owned or busy; bootstrap cannot clear it")
            exit_domain = None
            reconcile_context = None
            if operation == "cold_close_reconcile":
                token = parameters.get("expected_attempt")
                _cold_observation_path(token)
                exit_domain = profile.get("_domain")
                if (not latest or latest.get("desktop") != token or not transaction.owner or transaction.owner["attempt"] != token
                        or exit_domain is None or exit_domain.record.get("native_exit", {}).get("version") != 2):
                    raise Refused("reconciliation requires this exact original owned v2 attempt")
                state = _load_state(profile_id, profile, allow_rebind=True)
                if state.get("rebind_required"):
                    raise Refused("reconciliation cannot clear an unresolved observation rebind")
                receipt = _check_cold_session(profile_id, profile, state, current=latest.get("phase") == "PROCESS_CREATED")
                session = receipt["session"]
                if (any(latest.get(key) != value for key, value in session["launch"].items())
                        or session.get("initial_world") != _entry_spec(profile)
                        or session.get("entry_mode") != "owned_native"
                        or latest.get("native_world") != {"spec": _entry_spec(profile), "binding": _initial_binding(profile_id, profile)}):
                    raise Refused("reconciliation cannot change the original launch/profile/session binding")
                exit_domain.native_material_leases(owner_locks)
                proof = latest.get("native_exit", {})
                association = (_read_close_header_case(profile_id, profile, latest, session, owner_locks)
                    if proof.get("failure") is None and proof.get("reconciliation") is None else None)
                reconcile_context = {"source": session["initial_cursor"]["sources"]["debug"], "association": association}
            if (operation == "cold_close_request" and profile.get("_domain")
                    and profile["_domain"].record.get("native_exit", {}).get("version") in {2, 3, 4, 5, 6}):
                exit_domain = profile["_domain"]
                if latest and latest.get("native_exit") is None and latest.get("phase") == "PROCESS_CREATED":
                    if exit_domain.record['native_exit']['version'] == 2:
                        state = _load_state(profile_id, profile)
                        _check_cold_session(profile_id, profile, state)
                    elif latest.get('native_world') != {'spec':_entry_spec(profile),'binding':_initial_binding(profile_id,profile)}:
                        raise Refused('state exit belongs to another original physical launch/profile')
                    exit_domain.native_material_leases(owner_locks)
            result = cold_start.operate(operation, exe, path, _atomic_json,
                preparation=transaction if launching and transaction.spec is not None else None,
                **({'observation_profile': profile_id} if 'observation_run' in parameters else {}),
                **({"exit_domain": exit_domain} if exit_domain is not None else {}),
                **({"reconcile_context": reconcile_context} if reconcile_context is not None else {}), **parameters)
            return {"operation": operation, **result, "bootstrap": transaction.summary()}
    if operation in {"invite_knights_start", "invite_knights_step"}:
        _only(parameters, set())
        return _invite_knights(operation, profile_id, profile)
    if operation in {"native_save_guard_start", "native_save_guard_step"}:
        _only(parameters, set())
        return _character_workflow(operation, profile_id, profile, "native_save_guard")
    if operation in {"mod_script_test_start", "mod_script_test_step"}:
        _refuse_unsettled_yu(_load_state(profile_id, profile))
        _only(parameters, {"test_id", "arguments"} if operation.endswith("_start") else set())
        payload = _load_mod_test(profile, parameters.get("test_id"), parameters.get("arguments")) if operation.endswith("_start") else None
        from yu_succession import refuse_unready_death
        selected = payload or (_load_state(profile_id, profile).get('mod_script_test') or {}).get('mod_test')
        if selected:
            refuse_unready_death(selected)
        return _character_workflow(operation, profile_id, profile, "mod_script_test", payload)
    if operation == 'mod_script_test_run':
        _only(parameters, {'test_id', 'arguments', 'expected_previous_attempt'})
        payload = _load_mod_test(profile, parameters.get('test_id'), parameters.get('arguments'))
        from yu_succession import refuse_unready_death
        refuse_unready_death(payload)
        return _mod_script_run(profile_id, profile, payload, parameters.get('expected_previous_attempt'))
    if operation == 'engine_clock_run':
        _only(parameters, {'clock_operation', 'expected_previous_attempt'})
        return _engine_clock_run(profile_id, profile, parameters.get('clock_operation'), parameters.get('expected_previous_attempt'))
    if operation == 'observation_summary':
        _only(parameters, set())
        from state_views import summarize_observation_records
        state = _load_state(profile_id, profile, retained_only=_state_path(profile_id).exists())
        poll = _refresh(profile_id, profile, state, include_diagnostics=True)
        return {'operation':operation, 'summary':summarize_observation_records(poll),
                'local_cursor_persisted':True, 'runtime_verified':False}
    if operation in {'yu_succession_start', 'yu_succession_step'}:
        _only(parameters, set())
        return _yu_succession(operation, profile_id, profile)
    if operation in {"reconcile", "probe", "actor_probe"}:
        _refuse_active_workflow(profile_id, profile, _load_state(profile_id, profile))
    if operation.startswith("window_"):
        if operation == "window_discover":
            _only(parameters, set())
            config, api = _window(profile, require_binding=False)
            return {"operation": operation, "read_only": True, **lifecycle.discover(config["pid"], config["exe"], api)}
        binding, api = _window(profile, require_binding=operation != "window_discover")
        if operation == "window_status":
            _only(parameters, set())
            return {"operation": operation, "read_only": True, **lifecycle.status(binding, api)}
        if operation == "window_mode":
            _only(parameters, {"mode"})
            mode = parameters.get("mode")
            if mode not in {"hide", "minimize", "show"}:
                raise Refused("mode must be hide, minimize, or show")
            return {"operation": operation, "mutation": "window_mode", **lifecycle.set_mode(binding, mode, api)}
        _only(parameters, set())
        return {"operation": operation, "mutation": "WM_CLOSE request only", **lifecycle.request_close(binding, api)}

    if operation == "snapshot":
        _only(parameters, set())
        config = profile.get("_snapshot")
        if not config:
            raise Refused("profile has no explicit snapshot path")
        result = inspect_snapshot(config["path"], profile["run_id"], profile["branch_id"], expected_sha256=config["sha256"])
        return {"operation": operation, "runtime_verification": "NOT_VERIFIED", "snapshot": result}

    if operation == "query_fields":
        return _query_fields(profile_id, profile, parameters)

    _only(parameters, set())
    state = _load_state(profile_id, profile, retained_only=passive and _state_path(profile_id).exists())
    transport = _transport(profile_id, profile) if operation in {"probe", "actor_probe", "reconcile"} else None
    if operation == "observe":
        poll = _refresh(profile_id, profile, state, include_diagnostics=True)
        return {
            "operation": operation, "read_only": True,
            "local_cursor_persisted": True,
            "live_eligible": poll["live_eligible"],
            "transport_lines_queued": len(state["transport_backlog"]),
            "observation": state["observation"],
            "records": poll["records"], "source_status": poll["source_status"],
        }
    if operation == "reconcile":
        poll = _refresh(profile_id, profile, state)
        result = _ingest(profile_id, profile, state, transport, refresh_committed=True)
        return {
            "operation": operation, "mutation": "T1 journal and possibly request pulse",
            "transport": result, "observation": state["observation"],
            "live_eligible": poll["live_eligible"],
            "source_status": poll["source_status"], "runtime_verification": "NOT_VERIFIED",
        }
    if operation == "actor_probe":
        poll = _refresh(profile_id, profile, state)
        # One normal reconciliation at most, bracketed by the same full preflight.
        # dispatch holds the profile lock throughout; do not poll for a quiet log window.
        for after_ingest in (False, True):
            if (transport.state.get("pending") is not None or transport.state.get("requires_rebind")
                    or transport.state.get("sealed_unknown")):
                raise Refused("T1 has a pending or UNKNOWN request/rebind barrier")

            source = state.get("request_binding")
            result = transport.state.get("last_result")
            binding = tuple(_world_keys(profile)[key] for key in ('run_id','branch_id','observation_id','epoch'))
            if (not isinstance(source, dict) or type(source.get("action")) is not int or source["action"] != 0
                    or type(source.get("request_id")) is not int or source["request_id"] <= 0
                    or type(source.get("epoch")) is not int
                    or (source.get("run_id"), source.get("branch_id"), source.get("observation_id"),
                        source.get("epoch")) != binding
                    or not isinstance(result, dict) or result.get("phase") != "complete"
                    or type(result.get("action")) is not int or result["action"] != 0
                    or type(result.get("epoch")) is not int
                    or result.get("execution_status") != "transport_probe_complete"
                    or result.get("request_id") != source["request_id"]
                    or (result.get("run_id"), result.get("branch_id"), result.get("observation_id"),
                        result.get("epoch")) != binding):
                raise Refused("actor_probe requires this profile's last completed action-0 probe")

            observation = state["observation"]
            identity = observation.get("identity_probe")
            generation = state["cursor"].get("sources", {}).get("debug", {}).get("generation")
            interval = observation.get("sampled_interval_utc")
            try:
                lower = datetime.fromisoformat(interval["after"])
                upper = datetime.fromisoformat(interval["before"])
                now = datetime.now(timezone.utc)
                fresh = (lower.tzinfo and upper.tzinfo and lower <= upper <= now
                         and 0 <= (now - lower).total_seconds() <= 5)
            except (KeyError, TypeError, ValueError):
                fresh = False
            if (not fresh or observation.get("stale") is not False or observation.get("live_available") is not True
                    or observation.get("identity_conflicts")
                    or not isinstance(interval, dict) or interval.get("after") != source.get("submitted_at_utc")):
                raise Refused("action-0 telemetry identity is stale or unavailable")
            if (not isinstance(identity, dict)
                    or (identity.get("run_id"), identity.get("branch_id"), identity.get("observation_id"),
                        identity.get("epoch")) != binding
                    or type(identity.get("epoch")) is not int
                    or identity.get("request_id") != source["request_id"]
                    or identity.get("source") != "debug"
                    or not generation or identity.get("log_generation") != generation
                    or observation.get("log_generation") != generation):
                raise Refused("action-0 telemetry identity does not match the current run, branch, epoch, or log generation")

            typed = observation.get("typed_fields", {})
            player = typed.get("player_character") if isinstance(typed, dict) else None
            root = typed.get("root_character") if isinstance(typed, dict) else None
            if (not isinstance(player, dict) or not isinstance(root, dict)
                    or player.get("kind") != "character" or root.get("kind") != "character"
                    or type(player.get("id")) is not int or not 0 < player["id"] < 2**32
                    or type(root.get("id")) is not int or not 0 < root["id"] < 2**32
                    or player != root or identity.get("same_character") is not True
                    or identity.get("player") != player or identity.get("root") != root):
                raise Refused("action-0 telemetry must identify the same typed player and ROOT character")
            if after_ingest or not state["transport_backlog"]:
                break
            _ingest(profile_id, profile, state, transport)

        if (profile.get('_domain') is None
                or profile['_domain'].record.get('material_selection') != 'runtime_core'):
            _check_initial_world(state)
        actor = LocalActor(profile["_binding"], "character", player["id"], source["request_id"], "telemetry")
        submitted_at = datetime.now(timezone.utc).isoformat()
        request = transport.submit_actor_probe(profile["_binding"], actor,
            submitted_at_utc=submitted_at,
            before_publish=lambda pending: _bind_request(profile_id, state, pending))
        return {
            "operation": operation, "probe_submitted": True, "action": 3,
            "gameplay_effect": "none", "mutation": "writes the run request file, shared slot ledger and profile journals",
            "source_probe_request_id": actor.probe_request_id,
            "submitted_at_utc": submitted_at, "request": request,
            "source_status": poll["source_status"], "runtime_verification": "NOT_VERIFIED",
        }
    if operation == "probe":
        poll = _refresh(profile_id, profile, state)
        current = transport.state.get("pending")
        if state["transport_backlog"]:
            reconciled = _ingest(profile_id, profile, state, transport)
            if current is not None:
                return {
                    "operation": operation, "probe_submitted": False,
                    "reason": "existing request was reconciled; call probe again to submit a new request",
                    "transport": reconciled, "observation": state["observation"],
                }
        if transport.state.get("pending") is not None:
            raise Refused("previous request remains unresolved; reconcile it before another probe")
        if poll["live_eligible"] is not True:
            raise Refused("finish bounded log catch-up before publishing a new request")
        submitted_at = datetime.now(timezone.utc).isoformat()
        request = transport.submit_probe(profile["_binding"], submitted_at_utc=submitted_at,
            before_publish=lambda pending: _bind_request(profile_id, state, pending))
        return {
            "operation": operation, "probe_submitted": True, "action": 0,
            "gameplay_effect": "none", "mutation": "writes the run request file, shared slot ledger and profile journals",
            "submitted_at_utc": submitted_at, "request": request,
            "source_status": poll["source_status"],
        }
    raise Refused(f"unsupported operation: {operation}")


def _invite_knights(operation: str, profile_id: str, profile: dict) -> dict:
    return _character_workflow(operation, profile_id, profile, "invite_knights")


def _read_mod_catalog(profile):
    config = profile.get("_mod_tests")
    if config is None:
        raise Refused("profile has no prepared Mod test catalog; do not edit a used profile")
    if config["path"].stat().st_size > 65536:
        raise ValueError("catalog exceeds 64 KiB")
    raw = config["path"].read_bytes()
    if hashlib.sha256(raw).hexdigest() != config["sha256"]:
        raise ValueError("prepared Mod catalog changed")
    return config, load_catalog(raw, supported_fields=set(SUPPORTED_TEST_FIELDS))


def _load_mod_test(profile, test_id, arguments):
    try:
        if isinstance(test_id, str) and test_id.startswith('runtime.event.'):
            raise ValueError('use the dedicated event entry and original observation reference')
        config, catalog = _read_mod_catalog(profile)
        if type(test_id) is not str or test_id not in catalog:
            raise ValueError("unknown prepared Mod test id")
        definition = catalog[test_id]
        values = bind_arguments(definition, arguments)["values"]
        return {"dispatch_id": config["dispatch_id"], "catalog_sha256": config["sha256"],
                "definition": definition, "arguments": values}
    except (OSError, ValueError, TypeError) as exc:
        raise Refused(f"invalid Mod test selection/arguments: {exc}") from exc


def _event_result(profile_id, request_id, *, operation='event_result'):
    if type(request_id) is not int or request_id <= 0:
        raise Refused('event_result requires the original positive request ID')
    state = _transport(profile_id, _load_profile(profile_id)).state
    receipt = state.get('event_receipts', {}).get(str(request_id))
    if receipt:
        projection = receipt['event_result']
        application = receipt['application_evidence']['records'][0]['raw']
        return {'operation': operation, 'status': projection['status'], 'phase': receipt['phase'],
                'request': receipt['request'], 'event': projection, 'application_source_line': application}
    pending = state['pending']
    if pending and pending.get('event_context') and pending['request_id'] == request_id:
        from runtime_event import project

        deadline = datetime.fromisoformat(pending['deadline_at_utc'])
        status = 'UNKNOWN' if pending['phase'] == 'unknown' or datetime.now(timezone.utc) >= deadline else 'PENDING'
        dispatch_receipt = pending.get('event_application_terminal') or {}
        return {'operation': operation, 'status': status, 'phase': pending['phase'],
                'request_id': request_id, 'deadline_at_utc': pending['deadline_at_utc'],
                'reason': pending.get('reason'), 'pending': True,
                'event_evidence': project(pending['event_captures'], pending),
                'application_source_line': dispatch_receipt.get('source_line')}
    return {'operation': operation, 'status': 'NOT_FOUND', 'request_id': request_id}


def _await_event_request(profile_id, request, monotonic_deadline):
    """Poll the already published request under the original driver's lock."""
    cutoff = datetime.fromisoformat(request.get('deadline_at_utc') or (
        datetime.fromisoformat(request['submitted_at_utc']) + timedelta(seconds=30)).isoformat())

    def check_deadline():
        if time.monotonic() >= monotonic_deadline or datetime.now(timezone.utc) >= cutoff:
            raise TimeoutError('original event operation request deadline exhausted')

    def same_request(value):
        return all(value.get(key) == request[key] for key in ('request_id', 'run_id', 'branch_id', 'epoch'))

    transaction = _record_transaction.get()
    try:
        while True:
            check_deadline()
            reply = _dispatch('reconcile', profile_id, {})['transport'] or {}
            if reply.get('phase') == 'idle':
                reply = reply.get('last_result') or {}
            if same_request(reply) and reply['phase'] in {'complete', 'rejected', 'unknown'}:
                return reply
            transaction.pause(.05, check_deadline)
    except (TimeoutError, Refused, TransportError) as exc:
        transport = _transport(profile_id, _load_profile(profile_id))
        pending = transport.state['pending']
        if pending and same_request(pending):
            return transport.mark_timeout(request_id=request['request_id'], reason=str(exc))
        raise


def _run_event(operation, profile_id, profile, parameters):
    import runtime_event
    import runtime_generic_event
    import runtime_native_event
    import runtime_registered_open
    import runtime_stock_event

    selecting = operation == 'event_select'
    _only(parameters, {'observation_request_id', 'option_key'} if selecting else
          {'event_id'} if operation == 'event_open' else set())
    event_id = parameters.get('event_id')
    if event_id is not None and type(event_id) is not str:
        raise Refused('event_id must name a prepared debug trigger')
    state = _load_state(profile_id, profile)
    _refuse_active_workflow(profile_id, profile, state)
    transport = _transport(profile_id, profile)
    if transport.state['pending'] is not None or transport.state['requires_rebind'] or transport.state['sealed_unknown']:
        raise Refused('the original request or rebind still owns this event target')
    binding = profile['_binding']
    config, catalog = _read_mod_catalog(profile)
    registered_available = runtime_registered_open.OPERATION in catalog
    registered_open = event_id == runtime_registered_open.EVENT_ID and registered_available
    trigger_definition_id = trigger_source = None
    if registered_open:
        adapter = runtime_registered_open.prepared_adapter(config['path'])
    elif event_id is not None:
        if runtime_registered_open.PREPARED_OPERATION not in catalog:
            raise Refused('prepared catalog does not declare the named debug trigger')
        adapter, trigger_definition_id, trigger_source = runtime_registered_open.prepared_trigger(
            config['path'], event_id, profile.get('debug_event_ids'), registered=registered_available)
    else:
        adapter = runtime_event.prepared_adapter(config['path'])
    context = {'operation': operation, 'adapter_sha256': adapter}
    observation_id = parameters.get('observation_request_id')
    option_key = parameters.get('option_key')
    receipts = transport.state.get('event_receipts', {})
    observed = receipts.get(str(observation_id), {}).get('event_result', {}) if selecting else {}
    needs_registration = (registered_open or operation == 'event_observe'
                          or observed.get('adapter_id') == runtime_stock_event.ADAPTER_ID)
    selecting_generic = observed.get('adapter_id') == runtime_generic_event.ADAPTER_ID
    stock = runtime_stock_event.SELECT_OPERATION in catalog
    generic_named = registered_open and not stock
    native_adapter = registered_adapter = base_window = None
    generic_adapter = stock_events = None
    if runtime_generic_event.SELECT_OPERATION in catalog and (
            needs_registration or selecting_generic or trigger_definition_id is not None):
        generic_adapter, base_window, stock_events = runtime_generic_event.prepared_adapter(
            config['path'], stock=stock, restore_stock=stock and needs_registration,
            require_registered_source=generic_named)
    if needs_registration and stock:
        registered_adapter, base_window = runtime_stock_event.prepared_adapter(
            config['path'], window=base_window, events=stock_events)
    if operation == 'event_observe' and runtime_native_event.OPERATION in catalog:
        native_adapter = runtime_native_event.prepared_adapter(config['path'], base_window=base_window)
        context['native_adapter_sha256'] = native_adapter
    if trigger_definition_id is not None:
        if generic_adapter != trigger_source:
            raise Refused('named debug trigger differs from the prepared event source')
        context['trigger_definition_id'] = trigger_definition_id
    if generic_adapter is not None and (
            selecting_generic or native_adapter is not None or generic_named or trigger_definition_id is not None):
        context['generic_adapter_sha256'] = generic_adapter
    arguments = {'definition': trigger_definition_id} if trigger_definition_id is not None else {}
    if selecting:
        selection, _ = runtime_event.select_retained(
            receipts, observation_id, option_key,
            binding=vars(binding), adapter=adapter, registered_adapter=registered_adapter,
            generic_adapter=generic_adapter)
        arguments = runtime_event.selection_arguments(selection)
    if registered_adapter is not None:
        context['registered_adapter_sha256'] = registered_adapter
    if event_id is not None:
        context['event_id'] = event_id
    name = runtime_event.operation_id(context)
    if catalog.get(name) != runtime_event.definition(name):
        raise Refused('prepared bundle does not declare this native event operation')
    payload = runtime_event.bind_operation(name, arguments, dispatch_id=config['dispatch_id'],
                                           catalog_sha256=config['sha256'])
    for probe in ('probe', 'actor_probe'):
        deadline = time.monotonic() + 30
        submitted = _dispatch(probe, profile_id, {})
        if not submitted.get('probe_submitted'):
            raise Refused('original event actor probe was not published')
        proof = _await_event_request(profile_id, submitted['request'], deadline)
        if proof['phase'] != 'complete':
            return {'operation': operation, 'status': proof['phase'].upper(), 'stage': probe,
                    'request_id': proof['request_id'], 'reason': proof.get('reason')}
    actor = proof['actor']
    actor = LocalActor(binding, actor['kind'], actor['id'], actor['source_probe_request_id'], actor['source_kind'])
    current = _load_state(profile_id, profile)
    deadline = time.monotonic() + 30
    request = _transport(profile_id, profile).submit_event(
        binding, actor, operation, payload, adapter, observation_request_id=observation_id, option_key=option_key,
        native_adapter=native_adapter, registered_adapter=registered_adapter, event_id=event_id,
        generic_adapter=context.get('generic_adapter_sha256'),
        trigger_definition_id=trigger_definition_id,
        before_publish=lambda pending: _bind_request(profile_id, current, pending))
    _await_event_request(profile_id, request, deadline)
    return _event_result(profile_id, request['request_id'], operation=operation)


def _catalog_surface(operation, profile_id, parameters):
    from mod_test_catalog import list_tests, describe_test, preflight_arguments
    from monitor_profile import read_catalog
    _only(parameters, {'test_id','arguments'} if operation == 'mod_test_preflight' else
          {'test_id'} if operation == 'mod_test_describe' else set())
    try:
        selected = read_catalog(profile_id, profiles=PROFILES, sessions=SESSIONS,
                                owned_base=ROOT / '_local/runtime_mcp/owned_userdata')
        raw, config = selected['raw'], selected['binding']
        options = {'supported_fields':set(SUPPORTED_TEST_FIELDS)}
        if operation == 'mod_test_list':
            result = list_tests(raw,**options)
        elif operation == 'mod_test_describe':
            result = describe_test(raw,parameters.get('test_id'),**options)
        else:
            result = preflight_arguments(raw,parameters.get('test_id'),parameters.get('arguments'),**options)
        return dict(result,operation=operation,catalog_binding={'sha256':config['sha256'],'dispatch_id':config['dispatch_id']},
                    game_loaded='NOT_CHECKED',eligibility='NOT_CHECKED',execution='NOT_RUN')
    except (OSError,ValueError,TypeError) as exc:
        raise Refused(str(exc)) from exc


class _WorkflowCapture:
    """Transfer one shared capture into the original durable workflow inbox.

    Acquisition may run ahead of delivery. The global cursor never regresses;
    queued records leave it only in the same write that saves their new inbox.
    """
    def __init__(self, profile_id, profile, state, *, action_scope=True):
        self.profile_id, self.profile, self.state = profile_id, profile, state
        self.action_scope = action_scope
        self.pending = None

    def __call__(self, cursor):
        if self.pending is not None:
            raise Refused('original shared capture has not reached its durable inbox')
        state = self.state
        if not state['transport_backlog']:
            # The workflow commits this working state together with its inbox
            # before T1 ingests it. A separate capture write duplicates that commit.
            poll = _refresh(self.profile_id, self.profile, state, action_scope=self.action_scope, persist=False)
            if not state['transport_backlog']:
                return poll
        batch = _transport_batches(self.profile, state)[0]
        records = deepcopy(state['transport_backlog'][:batch['count']])
        if any(record['byte_offset'] < cursor['sources'][record['source']]['offset']
               for record in records):
            raise Refused('queued shared capture precedes the workflow delivery cursor; preserve original evidence')
        # The queue contains original telemetry/encoding records, not every
        # diagnostic line in the original poll. Keep its original eligibility.
        poll = {**deepcopy(batch['poll']), 'records': records,
                'capture_scope': 'transport_records'}
        self.pending = {'batch': deepcopy(batch), 'poll': deepcopy(poll), 'records': records}
        return poll

    def apply(self, candidate, workflow):
        candidate['cursor'] = deepcopy(self.state['cursor'])
        candidate['observation'] = deepcopy(self.state.get('observation'))
        if self.pending is None:
            return
        pending = self.pending
        batches = _transport_batches(self.profile, self.state)
        if (workflow.inbox != pending['poll'] or batches[0] != pending['batch']
                or self.state['transport_backlog'][:pending['batch']['count']] != pending['records']):
            raise Refused('shared capture changed before durable workflow handoff')
        candidate['transport_backlog'] = deepcopy(self.state['transport_backlog'][pending['batch']['count']:])
        candidate['transport_batches'] = deepcopy(batches[1:])
        candidate['transport_poll'] = deepcopy(
            batches[1]['poll'] if len(batches) > 1 else pending['batch']['poll'])

    def committed(self):
        self.pending = None

    def publication_ready(self):
        # Capture eligibility belongs to the original batch. This separate
        # barrier prevents acting before an already-acquired tail is folded.
        return self.pending is None and not self.state['transport_backlog']


def _workflow_capture_checkpoint(candidate, workflow):
    capture = getattr(workflow, 'capture', None)
    if isinstance(capture, _WorkflowCapture):
        capture.apply(candidate, workflow)


def _workflow_capture_committed(workflow):
    capture = getattr(workflow, 'capture', None)
    if isinstance(capture, _WorkflowCapture):
        capture.committed()


def _saved_workflow(key, saved, profile, transport, *, profile_id, state, **parameters):
    expected = {'mod_script_test': 2, 'engine_clock': 3, 'native_save_guard': 4, 'native_checkpoint': 5}.get(key, 1)
    payload = (saved or {}).get('mod_test') if saved is not None else parameters.get('mod_test')
    generic_debug = bool(key == 'mod_script_test' and isinstance(payload, dict)
                         and payload.get('definition', {}).get('id', '').startswith('runtime.debug.'))
    generic_clock = key == 'engine_clock' and (saved is None or saved.get('v') == 6)
    checkpoint_context = (saved or {}).get('checkpoint_context', parameters.get('checkpoint_context'))
    generic_checkpoint = (key == 'native_checkpoint' and isinstance(checkpoint_context, dict)
                          and checkpoint_context.get('recipe') == 'runtime-owned-native-v2')
    generic = generic_debug or generic_clock or generic_checkpoint
    versions = ({7} if generic_debug else {3, 6} if key == 'engine_clock' else
                {5, 8} if key == 'native_checkpoint' else {expected})
    if saved is not None and saved.get("v") not in versions:
        raise Refused("workflow mode/version changed; preserve its original state")
    action_scope = saved is None or saved.get('action_source_scope') == 'debug-only-action-v1'
    initial_world = None
    initial = _entry_spec(profile)
    if initial is not None:
        _require_startup_handoff(profile_id, profile)
        if state.get("cold_session") is None:
            raise Refused("initial-world workflow requires this profile's committed owned handoff")
        session = _check_cold_session(profile_id, profile, state,
            source_scope='debug-only-action-v1' if action_scope else None)["session"]
        initial_world = {"profile_id": session["profile_id"], "profile": session["profile"],
                         "launch": session["launch"], "spec": initial}
        continued = None if generic else _clock_world(state)
        if continued is not None:
            date = (saved or {}).get('initial_world', {}).get('spec', {}).get('game_date', continued['game_date'])
            if date not in continued['admission_dates']:
                raise Refused('saved workflow date is outside validated clock history')
            initial_world = {**initial_world, 'spec': dict(initial, game_date=date)}
    parameters["initial_world"] = initial_world
    parameters['capture'] = _WorkflowCapture(profile_id, profile, state, action_scope=action_scope)
    scenario = state.get('yu_succession')
    acquisition = (key in {'native_save_guard', 'native_checkpoint'} and scenario and scenario.get('stage') == 'blocked'
                   and scenario.get('save_load') == scenario.get('completed_load_handoff') == 'NOT_IMPLEMENTED')
    if not generic and scenario and (scenario.get('stage') not in {'done', 'blocked', 'unknown'} or acquisition):
        # An unfinished stable actor attempt must match the current witness; completed history keeps its own.
        stable_actor = (key in {'native_save_guard', 'native_checkpoint'}
                        and (saved is None or saved.get('stage') not in {'done', 'refused'}))
        parameters['scenario_world'] = (scenario['world'] if stable_actor else
            saved.get('scenario_world', scenario['world']) if saved else scenario['world'])
    if key == 'engine_clock':
        if saved is not None and saved.get('v') == 3:
            return actions.EngineClock(transport, profile['_binding'], profile['_sources'], saved=saved, **parameters)
        parameters.pop('initial_world', None)
        parameters.pop('scenario_world', None)
        return actions.RuntimeClock(transport, profile['_binding'], profile['_sources'], saved=saved,
                                    world_provenance=_clock_origin(state), **parameters)
    if key == 'native_save_guard':
        return actions.NativeSaveGuard(transport, profile['_binding'], profile['_sources'], saved=saved, **parameters)
    if key == 'native_checkpoint':
        if generic_checkpoint:
            parameters.pop('initial_world', None)
            parameters.pop('scenario_world', None)
            return actions.RuntimeCheckpoint(transport, profile['_binding'], profile['_sources'], saved=saved,
                world_provenance=_clock_origin(state), **parameters)
        return actions.NativeCheckpoint(transport, profile['_binding'], profile['_sources'], saved=saved, **parameters)
    if key == "mod_script_test":
        config = profile.get("_mod_tests")
        payload = saved.get("mod_test") if saved is not None else parameters.get("mod_test")
        if (config is None or payload is None or payload.get("dispatch_id") != config["dispatch_id"]
                or payload.get("catalog_sha256") != config["sha256"]):
            raise Refused("Mod workflow differs from the prepared profile binding")
        if generic_debug:
            parameters.pop('initial_world', None)
            parameters.pop('scenario_world', None)
            return actions.RuntimeDebug(transport, profile['_binding'], profile['_sources'], saved=saved,
                                        world_provenance=_clock_origin(state), **parameters)
        return actions.ModScriptTest(transport, profile["_binding"], profile["_sources"], saved=saved, **parameters)
    return actions.InviteKnights(transport, profile["_binding"], profile["_sources"], saved=saved, **parameters)


def _refuse_active_workflow(profile_id, profile, state, *, except_key=None, transport=None):
    from workflow_history import is_settled
    scenario = state.get('yu_succession', {})
    acquisition = (except_key in {'native_save_guard', 'native_checkpoint'} and scenario.get('stage') == 'blocked'
                   and scenario.get('save_load') == scenario.get('completed_load_handoff') == 'NOT_IMPLEMENTED')
    if scenario.get('stage') not in {None, 'done'} and except_key not in {'mod_script_test', 'engine_clock', 'native_checkpoint'} and not acquisition:
        raise Refused('Yu scenario owns this profile; use yu_succession_step without replaying stimuli')
    owned = state.get('owned_checkpoint')
    saved_checkpoint = owned and owned.get('v') == 2 and owned.get('stage') == 'saved'
    if owned and owned.get('stage') != 'done' and not saved_checkpoint and except_key != 'native_checkpoint':
        raise Refused('owned checkpoint transaction owns this profile; resume the original step')
    for key in ("invite_knights", "mod_script_test", 'engine_clock', 'native_save_guard', 'native_checkpoint'):
        if key == except_key or state.get(key) is None:
            continue
        if not is_settled(key, state[key], profile['_binding']):
            raise Refused(f"{key} owns this profile; use its step and preserve unresolved state")


def _execution_view(profile_id, state, key):
    execution_key = 'mod_script_execution' if key == 'mod_script_test' else 'engine_clock_execution'
    """Project retained bytes only; never restore a workflow or reevaluate its proofs."""
    if not isinstance(state, dict) or state.get('v') != 1:
        raise Refused('unsupported retained profile state')
    execution, saved = state.get(execution_key), state.get(key)
    if execution is None:
        return {'operation': key + '_result', 'status': 'MISSING',
                'reason': 'NO_EXECUTION_METADATA', 'legacy_attempt_id': (saved or {}).get('attempt_id')}
    if (not isinstance(execution, dict) or execution.get('v') not in (1, 2)
            or execution.get('profile_id') != profile_id or execution.get('profile') != state.get('profile')
            or not isinstance(saved, dict) or saved.get('v') not in ({2, 7} if key == 'mod_script_test' else {3, 6})
            or execution.get('attempt_id') != saved.get('attempt_id')):
        raise Refused('execution metadata is partial, foreign or displaced; preserve original evidence')
    selected, context = execution['selection'], execution['context']
    payload = saved.get('mod_test')
    expected_selection = ({'test_id': payload['definition']['id'], 'arguments': payload['arguments'],
                           'dispatch_id': payload['dispatch_id'], 'catalog_sha256': payload['catalog_sha256']}
                          if key == 'mod_script_test' else {'clock_operation': saved['clock_operation']})
    if (selected != expected_selection
            or any(context.get(k) != saved.get(k) for k in
                   ('binding', 'generation', 'base_request_id', 'initial_world', 'scenario_world', 'world_provenance'))
            or execution['phase'] not in {'ADMITTED', 'DONE', 'REFUSED', 'BLOCKED', 'UNKNOWN', 'INCOMPLETE'}
            or (execution['phase'] == 'DONE' and saved['stage'] != 'done')):
        raise Refused('execution selection/context/outcome differs from its retained workflow')
    admitted = datetime.fromisoformat(execution['admitted_at_utc'])
    deadline = datetime.fromisoformat(execution['drive_deadline_utc'])
    started = (datetime.fromisoformat(execution['started_at_utc']) if execution['v'] == 2 else admitted)
    if (not admitted.tzinfo or not started.tzinfo or deadline - started != timedelta(seconds=120)
            or not started <= admitted < deadline
            or execution['v'] == 1 and 'started_at_utc' in execution):
        raise Refused('invalid fixed execution window; no renewed driver is allowed')
    now = datetime.now(timezone.utc)
    ages = {}
    for stage, validation in execution['validation'].items():
        lower = datetime.fromisoformat(validation['sampled_interval_utc']['after'])
        age = (now - lower).total_seconds()
        ages[stage] = {'age_seconds': age, 'stale': not 0 <= age <= 5}
    return deepcopy({'operation': key + '_result',
        'status': 'UNKNOWN' if execution['phase'] == 'ADMITTED' else execution['phase'],
        'execution': execution, 'stage': saved['stage'], 'requests': saved['requests'],
        'check': saved['check'], 'decision_result': saved['decision'], 'error': saved['error'],
        'historical': True, 'read_at_utc': now.isoformat(), 'present_sample_age': ages,
        'current_world': 'NOT_CHECKED', 'runtime_verification': 'NOT_VERIFIED'})


def _mod_execution_view(profile_id, state):
    return _execution_view(profile_id, state, 'mod_script_test')


def _clock_origin(state):
    session = state.get('cold_session')
    if session is None or session.get('initial_world') is None:
        return None
    return {'profile_id': session['profile_id'], 'profile': session['profile'],
            'launch': session['launch'], 'spec': session['initial_world']}


def _clock_world(state):
    continuation = state.get('clock_continuation')
    if continuation is None:
        return None
    from clock_and_saves import validate_clock_continuation
    cursor = state['cursor']
    configured = json.loads(state['profile'])
    binding = {key: configured[key] for key in ('run_id','branch_id','observation_id','epoch')}
    if any(cursor[key] != binding[key] for key in ('run_id','branch_id','epoch')):
        raise Refused('clock continuation binding differs from retained cursor')
    return validate_clock_continuation(continuation, binding=binding,
        generation=cursor['sources']['debug']['generation'], initial_world=_clock_origin(state))


def _check_clock_actor(state, workflow):
    if type(workflow) in (actions.RuntimeClock, actions.RuntimeDebug, actions.RuntimeCheckpoint):
        return  # Its original before/actor/GUI/after proofs establish the current ROOT/date.
    if workflow.before is None or state.get('clock_continuation') is None:
        return
    current = _clock_world(state)
    fields = workflow.before['typed_fields']
    if fields['player_character'] != current['player'] or fields['game_date'] != current['game_date']:
        raise Refused('new before-probe differs from validated clock world; no stale actor authority')


def _extend_clock_continuation(state, workflow, execution):
    from clock_and_saves import validate_clock_continuation
    snapshot = workflow.snapshot()
    generic = type(workflow) is actions.RuntimeClock
    prior = (state.get('runtime_clock_continuation') if generic else state.get('clock_continuation'))
    if generic and prior is None and isinstance(state.get('clock_continuation'),dict) and state['clock_continuation'].get('v') == 2:
        prior = state['clock_continuation']
    if prior is None:
        prior = {'v':2 if generic else 1, 'binding':snapshot['binding'],
            'generation':snapshot['generation'], 'initial_world':_clock_origin(state), 'transitions':[]}
    if prior['v'] != (2 if generic else 1):
        raise Refused('legacy fixture clock history cannot be reinterpreted as generic clock history')
    proof = {'attempt_id':workflow.attempt_id, 'clock_operation':workflow.clock_operation,
        'request':deepcopy(workflow.requests['decision']),
        'gui_evidence':deepcopy(workflow.decision['terminal_evidence']),
        'after_result':deepcopy(workflow.terminal),
        'validated_at_utc':execution['validation']['after']['validated_at_utc']}
    candidate = {**prior, 'transitions':prior['transitions'] + [proof]}
    validate_clock_continuation(candidate, binding=snapshot['binding'], generation=snapshot['generation'],
                                initial_world=_clock_origin(state))
    return candidate


def _engine_clock_run(profile_id, profile, operation, previous):
    """Run one native pause/day operation under the original callback deadline."""
    if operation not in {'pause_to','advance_days'}:
        raise Refused('clock_operation must be pause_to or exactly-one-day advance_days')
    state = _load_state(profile_id, profile, retained_only=_state_path(profile_id).exists())
    if previous is not None and (not isinstance(previous,str) or not re.fullmatch('[0-9a-f]{32}',previous)):
        raise Refused('expected_previous_attempt must be the exact settled clock attempt, not a desktop owner')
    selection = {'clock_operation':operation}
    saved, retained = state.get('engine_clock'), state.get('engine_clock_execution')
    if retained is not None:
        view = _execution_view(profile_id,state,'engine_clock')
        if previous == retained['expected_previous_attempt']:
            if selection != retained['selection']:
                raise Refused('same predecessor names a different clock operation; never replay')
            return dict(view,operation='engine_clock_run')
        if previous != retained['attempt_id'] or retained['phase'] not in {'DONE','REFUSED'}:
            raise Refused('old, active or unknown clock predecessor; inspect the original result')
    elif saved is not None or previous is not None:
        raise Refused('legacy clock history cannot acquire a new bounded driver')
    state = _load_state(profile_id, profile)  # New effects still require the current live binding.
    with _mod_run_budget(profile_id,selection,previous) as origin, _driver_execution(profile):
        import owned_session
        owned_session.persistent_admit(profile_id)
        transport = _transport(profile_id,profile)
        _refuse_active_workflow(profile_id,profile,state,except_key='engine_clock',transport=transport)
        if saved is not None:
            from workflow_history import is_settled
            if not is_settled('engine_clock', saved, profile['_binding']):
                raise Refused('original clock workflow is unresolved')
        _admit_character_workflow(profile_id,profile,state,transport)
        origin.check(profile_id)
        workflow = _saved_workflow('engine_clock',None,profile,transport,profile_id=profile_id,state=state,
                                    cursor=state['cursor'],clock_operation=operation)
        return _drive_bounded_workflow(profile_id,profile,state,workflow,selection,previous,'engine_clock',_origin=origin)


def _execution_result(profile_id, key):
    # A single atomic snapshot is historical; a reader never takes or clears a writer's lock.
    path = _state_path(profile_id)
    if not path.exists():
        return {'operation': key + '_result', 'status': 'MISSING', 'reason': 'NO_PROFILE_STATE'}
    try:
        state = _read_retained_state(profile_id)
        return _execution_view(profile_id, state, key)
    except (OSError, ValueError, TypeError, KeyError, Refused) as exc:
        return {'operation': key + '_result', 'status': 'UNAVAILABLE', 'reason': str(exc)}


def _mod_script_result(profile_id):
    return _execution_result(profile_id, 'mod_script_test')


def _state_compare(profile_id, key, fields):
    from state_views import compare_observations
    if key not in {'mod_script_test','engine_clock','invite_knights'}:
        raise Refused('workflow must name an existing retained four-stage family')
    if fields is not None and (not isinstance(fields,list) or any(not isinstance(v,str) for v in fields)
            or len(json.dumps(fields, ensure_ascii=False).encode('utf-8')) > MAX_PROFILE_BYTES):
        raise Refused('fields must be supported field names within the 16 KiB input bound')
    path = _state_path(profile_id)
    if not path.exists():
        return {'operation':'state_compare','status':'MISSING','reason':'NO_PROFILE_STATE'}
    try:
        state = _read_retained_state(profile_id)
        saved = state.get(key)
        if saved is None or not all(saved.get('samples',{}).get(stage) for stage in ('before','after')):
            return {'operation':'state_compare','status':'MISSING','reason':'NO_RETAINED_BEFORE_AFTER_CAPTURES'}
        configured = json.loads(state['profile'])
        versions = {'mod_script_test': {2,7}, 'engine_clock': {3,6}, 'invite_knights': {1}}[key]
        if (saved.get('v') not in versions
                or saved['binding']!={k:configured[k] for k in ('run_id','branch_id','observation_id','epoch')}):
            raise ValueError('foreign or legacy retained workflow')
        views = {}
        for stage in ('before','after'):
            view = None
            for poll in saved['samples'][stage]:
                view = fold_observation(poll,prior=view,request_binding=saved['requests'][stage])
            views[stage] = view
        return {'operation':'state_compare','status':'PROJECTED','historical':True,
                'workflow':key,'attempt_id':saved['attempt_id'],
                'comparison':compare_observations(views['before'],views['after'],fields)}
    except (OSError,ValueError,TypeError,KeyError) as exc:
        return {'operation':'state_compare','status':'UNAVAILABLE','reason':str(exc)}


def _refuse_unsettled_yu(state):
    scenario = state.get('yu_succession')
    if scenario is not None and not (isinstance(scenario, dict) and scenario.get('v') == 1
            and scenario.get('stage') == 'done' and scenario.get('active_step') is None):
        raise Refused('unfinished Yu scenario owns its transitions; preserve its original attempt')


def _mod_run_history(profile_id, state, payload, previous):
    _refuse_unsettled_yu(state)
    if previous is not None and (not isinstance(previous, str) or not re.fullmatch('[0-9a-f]{32}', previous)):
        raise Refused('expected_previous_attempt must be the exact settled Mod workflow attempt, not a desktop owner')
    selection = {'test_id': payload['definition']['id'], 'arguments': payload['arguments'],
                 'dispatch_id': payload['dispatch_id'], 'catalog_sha256': payload['catalog_sha256']}
    saved, retained = state.get('mod_script_test'), state.get('mod_script_execution')
    if retained is not None:
        view = _mod_execution_view(profile_id, state)
        if previous == retained['expected_previous_attempt']:
            if selection != retained['selection']:
                raise Refused('same predecessor names a different selection; never repeat the original execution')
            return selection, dict(view, operation='mod_script_test_run')
        if previous != retained['attempt_id'] or retained['phase'] not in {'DONE', 'REFUSED'}:
            raise Refused('old, active or unknown execution predecessor; inspect the original result')
    elif saved is None:
        if previous is not None:
            raise Refused('no previous Mod workflow exists for this predecessor')
    elif previous != saved.get('attempt_id'):
        raise Refused('legacy history requires its exact settled Mod workflow predecessor')
    return selection, None


def _mod_run_before_admission(profile_id, parameters, admit):
    """Retained-only preflight; normal Admission reacquires its own profile/owner locks."""
    _only(parameters, {'test_id', 'arguments', 'expected_previous_attempt'})
    _check_mod_run_entry(profile_id, parameters)
    previous = parameters.get('expected_previous_attempt')
    with _profile_lock(profile_id):
        profile = _load_profile(profile_id)
        payload = _load_mod_test(profile, parameters.get('test_id'), parameters.get('arguments'))
        from yu_succession import refuse_unready_death
        refuse_unready_death(payload)
        selection, retained = _mod_run_history(profile_id,
            _load_state(profile_id, profile, retained_only=_state_path(profile_id).exists()), payload, previous)
    if retained is not None:
        return retained
    with _mod_run_budget(profile_id, selection, previous):
        return admit()  # The canonical dispatcher rechecks the predecessor under its normal claim lock.


def _mod_script_run(profile_id, profile, payload, previous):
    state = _load_state(profile_id, profile, retained_only=_state_path(profile_id).exists())
    selection, retained = _mod_run_history(profile_id, state, payload, previous)
    if retained is not None:
        return retained
    state = _load_state(profile_id, profile)  # Historical retry never becomes a fresh driver.
    with _driver_execution(profile):
        return _admit_mod_script_run(profile_id, profile, state, payload, previous, selection)


def _admit_mod_script_run(profile_id, profile, state, payload, previous, selection):
    with _mod_run_budget(profile_id, selection, previous) as clock:
        transport = _transport(profile_id, profile)
        _refuse_active_workflow(profile_id, profile, state, except_key='mod_script_test', transport=transport)
        saved = state.get('mod_script_test')
        if saved is not None:
            from workflow_history import is_settled
            if not is_settled('mod_script_test', saved, profile['_binding']):
                raise Refused('previous Mod workflow is active or unresolved; missing metadata cannot restart it')
        from yu_succession import refuse_unready_death
        refuse_unready_death(payload, transport.state.get('checkpoint_readiness'))
        _admit_character_workflow(profile_id, profile, state, transport)
        clock.check(profile_id)
        workflow = _saved_workflow('mod_script_test', None, profile, transport,
            profile_id=profile_id, state=state, cursor=state['cursor'], mod_test=payload)
        return _drive_bounded_workflow(profile_id, profile, state, workflow, selection, previous,
                                       'mod_script_test', _origin=clock)


def _drive_bounded_workflow(profile_id, profile, state, workflow, selection, previous, key, *, _origin=None):
    with _driver_execution(profile):
        return _drive_original_workflow(profile_id, profile, state, workflow,
                                        selection, previous, key, _origin=_origin)


def _drive_original_workflow(profile_id, profile, state, workflow, selection, previous, key, *, _origin=None):
    """One original 120s driver for the two explicit four-stage families."""
    execution_key = 'mod_script_execution' if key == 'mod_script_test' else 'engine_clock_execution'
    admitted = datetime.now(timezone.utc)
    if (key == 'mod_script_test' and _mod_run_context.get() is not None
            and (type(_origin) is not _ModRunClock or _origin is not _mod_run_context.get())):
        raise Refused('original Mod run driver handoff is missing/foreign; never restart its clock')
    if _origin is not None:
        if (key not in {'mod_script_test', 'engine_clock'} or type(_origin) is not _ModRunClock
                or _origin.selection != json.dumps([selection, previous], sort_keys=True, ensure_ascii=False, separators=(',', ':'))):
            raise Refused('foreign driver clock/selection; no replacement window')
        _origin.check(profile_id)
    deadline = _origin.deadline_utc if _origin is not None else admitted + timedelta(seconds=120)
    monotonic_deadline = _origin.deadline if _origin is not None else time.monotonic() + 120
    execution = {'v': 2 if _origin is not None else 1, 'profile_id': profile_id, 'profile': state['profile'],
        'attempt_id': workflow.attempt_id, 'expected_previous_attempt': previous, 'selection': selection,
        'context': {**{k: workflow.snapshot().get(k) for k in
            ('binding', 'generation', 'base_request_id', 'initial_world', 'scenario_world', 'world_provenance')},
            'sources': {k: str(v) for k, v in profile['_sources'].items()}},
        'admitted_at_utc': admitted.isoformat(), 'drive_deadline_utc': deadline.isoformat(),
        'phase': 'ADMITTED', 'finished_at_utc': None, 'validation': {}}
    if _origin is not None:
        execution['started_at_utc'] = _origin.entry.at_utc.isoformat()
    step_request = None
    terminal_expiry = None

    def budget():
        if _origin is not None:
            _origin.check(profile_id)
        now = datetime.now(timezone.utc)
        if time.monotonic() >= monotonic_deadline or now >= deadline:
            raise ValueError('original 120-second Mod run drive budget exhausted; preserve pending work, never resume')
        for request in (step_request, workflow.request):
            if request is not None:
                end = datetime.fromisoformat(request['submitted_at_utc']) + timedelta(seconds=30)
                if not end.tzinfo or now >= end:
                    raise ValueError(f"original request {request['request_id']} 30-second wait budget exhausted; preserve its claim, never resume")

    def terminal_budget(current):
        nonlocal terminal_expiry
        if (current.stage not in actions.STOPPED
                or state.get(execution_key, {}).get('bounded_completion', {}).get('status') == 'EXPIRED'):
            return
        try:
            budget()
        except ValueError as exc:
            terminal_expiry = {'status': 'EXPIRED', 'workflow_outcome': current.stage.upper(),
                               'checked_at_utc': datetime.now(timezone.utc).isoformat(), 'error': str(exc)}
            candidate = deepcopy(state)
            candidate[execution_key].update(phase='INCOMPLETE', drive_error=str(exc),
                                             bounded_completion=deepcopy(terminal_expiry))
            _save_state(profile_id, candidate)  # Persist disposition once; do not checkpoint the terminal stage again.
            state.update(candidate)

    def checkpoint(current):
        transaction = _record_transaction.get()
        if (transaction is not None and transaction.profile_id == profile_id
                and (not transaction.owns_current() or transaction.held is None)):
            raise Refused('original driver no longer holds its record transaction; no stale checkpoint')
        candidate_execution = deepcopy(state.get(execution_key, execution))
        if candidate_execution['attempt_id'] != current.attempt_id:
            candidate_execution = deepcopy(execution)
        now = datetime.now(timezone.utc).isoformat()
        for name in ('before', 'after'):
            sample = getattr(current, name)
            if sample is not None and name not in candidate_execution['validation']:
                candidate_execution['validation'][name] = {
                    'validated_at_utc': now, 'sampled_interval_utc': sample['sampled_interval_utc'],
                    'identity_probe': sample['identity_probe'], 'log_generation': sample['log_generation'],
                    'typed_fields': sample['typed_fields']}
        if (current.stage in actions.STOPPED
                and candidate_execution.get('bounded_completion', {}).get('status') != 'EXPIRED'):
            candidate_execution.update(phase=current.stage.upper(), finished_at_utc=now)
        _check_clock_actor(state, current)
        continuation = None
        continuation_error = None
        if key == 'engine_clock' and current.stage == 'done':
            try:
                continuation = _extend_clock_continuation(state, current, candidate_execution)
            except (ValueError, KeyError, TypeError, TransportError) as exc:
                if type(current) is actions.RuntimeClock:
                    # A proven independent native effect is not undone by an
                    # optional historical clock projection failing to extend.
                    continuation_error = {'status':'UNAVAILABLE','error':str(exc),'effect_blocked':False}
                else:
                    current.stage, current.error = 'blocked', str(exc)
                    current.check = {'status': 'FAILED', 'reason': str(exc)}
                    candidate_execution.update(phase='BLOCKED', finished_at_utc=now)
        candidate = dict(state, **{execution_key: candidate_execution, key: current.snapshot()}, cursor=current.cursor,
            request_binding=current.request, observation=current.observation)
        _workflow_capture_checkpoint(candidate, current)
        if continuation is not None:
            original_history = state.get('clock_continuation')
            history_key = ('runtime_clock_continuation' if type(current) is actions.RuntimeClock
                           and original_history is not None
                           and (not isinstance(original_history,dict) or original_history.get('v') != 2)
                           else 'clock_continuation')
            candidate[history_key] = continuation
        if continuation_error is not None:
            candidate_execution['clock_history_extension'] = continuation_error
        if len(json.dumps(candidate, ensure_ascii=False).encode('utf-8')) > MAX_STATE_BYTES:
            raise ValueError('workflow evidence exceeds profile state limit; preserve original execution')
        _save_state(profile_id, candidate)
        state.update(candidate)
        _workflow_capture_committed(current)
        if current.stage not in actions.STOPPED and candidate_execution['phase'] == 'ADMITTED':
            budget()  # Check AFTER checkpoint I/O, including allocation, before wire publication.
        terminal_budget(current)

    workflow.checkpoint = checkpoint
    try:
        checkpoint(workflow)  # One atomic admission of the execution and strict-v2 workflow.
        while workflow.stage not in actions.STOPPED:
            step_request = deepcopy(workflow.request)  # Keep the predecessor's deadline across intent/allocation checkpoints.
            try:
                budget()
            except ValueError as exc:
                state[execution_key].update(phase='INCOMPLETE', finished_at_utc=datetime.now(timezone.utc).isoformat(),
                                                     drive_error=str(exc))
                checkpoint(workflow)
                break
            workflow.step()
            if workflow.stage not in actions.STOPPED:
                transaction = _record_transaction.get()
                if transaction is None or transaction.profile_id != profile_id:
                    time.sleep(0.05)  # Direct library callers retain their own transaction contract.
                else:
                    if not transaction.owns_current():
                        raise Refused('copied record context cannot resume the original driver')
                    transaction.pause(0.05, budget)
                    _resume_driver_state(profile_id, profile, state)
        result = dict(_execution_view(profile_id, state, key), operation=key + '_run')
        terminal_budget(workflow)  # Final work/result projection also consumes the original window.
        if terminal_expiry is not None:
            result = dict(_execution_view(profile_id, state, key), operation=key + '_run')
    except (OSError, ValueError, KeyError, TypeError, Refused, TransportError) as exc:
        # Publication/effects may already exist; a failed save is never a clean no-effect refusal.
        result = {'operation': key + '_run', 'status': 'UNKNOWN',
                  'execution': deepcopy(state.get(execution_key, execution)),
                  'error': str(exc), 'durability': 'UNCONFIRMED', 'recovery': 'read the original historical result; never rerun effects'}
        if terminal_expiry is not None:
            result['bounded_completion'] = dict(terminal_expiry, persistence='UNCONFIRMED')
    return result


def _admit_character_workflow(profile_id, profile, state, transport):
    if (transport.state['pending'] is not None or transport.slot['owner'] is not None
            or transport.state['requires_rebind'] or transport.state['sealed_unknown']):
        raise Refused('existing request or UNKNOWN/rebind barrier prevents a new attempt')
    while True:
        previous_offset = state['cursor']['sources']['debug']['offset']
        poll = _refresh(profile_id, profile, state)
        if poll['live_eligible'] is True:
            break
        deadline = _mod_run_deadline(profile_id)
        if state['transport_backlog'] or deadline is None:
            raise Refused('original action capture still has unread complete records; preserve and reconcile it')
        if state['cursor']['sources']['debug']['offset'] == previous_offset:
            time.sleep(min(.01, max(0, deadline-time.monotonic())))
    if any(batch['poll']['live_eligible'] is not True for batch in _transport_batches(profile, state)):
        raise Refused('ineligible retained capture prevents a new invite-knights attempt')
    _ingest(profile_id, profile, state, transport)
    transport.state = transport._load()
    view = transport.state['transport_observation'] or {}
    if view.get('evidence_blocked') or any(item.get('scope') != 'request'
                                           for item in view.get('identity_conflicts', [])):
        raise Refused('captured telemetry has unresolved source or identity conflicts')
    if (transport.state['pending'] is not None or transport.slot['owner'] is not None
            or transport.state['requires_rebind'] or transport.state['sealed_unknown']
            or state['transport_backlog'] or state['transport_batches']):
        raise Refused('request, ownership, UNKNOWN/rebind barrier or backlog changed during reconciliation')
    _transport_batches(profile, state)


def _character_workflow(operation, profile_id, profile, key, mod_test=None, clock_operation=None, checkpoint_mode=None, checkpoint_context=None):
    state = _load_state(profile_id, profile)
    if key == 'mod_script_test':
        from yu_succession import refuse_unready_death
        selected = mod_test or (state.get(key) or {}).get('mod_test')
        if selected:
            refuse_unready_death(selected, _transport(profile_id, profile).state.get('checkpoint_readiness'))
    transport = _transport(profile_id, profile)
    _refuse_active_workflow(profile_id, profile, state, except_key=key, transport=transport)

    def checkpoint(workflow):
        _check_clock_actor(state, workflow)
        candidate = dict(state, **{key: workflow.snapshot()}, cursor=workflow.cursor,
                         request_binding=workflow.request, observation=workflow.observation)
        _workflow_capture_checkpoint(candidate, workflow)
        if len(json.dumps(candidate, ensure_ascii=False).encode("utf-8")) > MAX_STATE_BYTES:
            raise Refused("workflow evidence exceeds profile state limit; preserve owner and inspect, never restart implicitly")
        _save_state(profile_id, candidate)
        state.update(candidate)
        _workflow_capture_committed(workflow)

    saved = state.get(key)
    if operation.endswith('_start'):
        from workflow_history import is_settled
        if saved is not None and not is_settled(key, saved, profile['_binding']):
            raise Refused('previous character workflow owns an unresolved original request')
        workflow = None
    else:
        workflow = None if saved is None else _saved_workflow(key, saved, profile, transport,
                                                            profile_id=profile_id, state=state, checkpoint=checkpoint)
    execution = state.get({'mod_script_test':'mod_script_execution','engine_clock':'engine_clock_execution'}.get(key))
    if execution and workflow and execution.get('attempt_id') == workflow.attempt_id and workflow.stage not in {'done', 'refused'}:
        raise Refused('bounded run owns this unresolved attempt; read mod_script_test_result, never resurrect its driver')
    if operation.endswith("_start"):
        if workflow is not None and workflow.stage not in {"done", "refused"}:
            raise Refused("previous invite-knights attempt is active or unresolved; explicit inspection is required")
        _admit_character_workflow(profile_id, profile, state, transport)
        generic_checkpoint = (key == 'native_checkpoint' and
                              (checkpoint_context or {}).get('recipe') == 'runtime-owned-native-v2')
        if generic_checkpoint:
            pass  # Current before/actor/owned-domain proofs establish this operation's world.
        elif state.get('yu_succession'):
            from yu_succession import qualify_world
            qualify_world(state['yu_succession']['world'], state['observation'])
        else:
            _check_initial_world(state)
        workflow = _saved_workflow(key, None, profile, transport, profile_id=profile_id, state=state,
                                   cursor=state["cursor"], checkpoint=checkpoint,
                                   **({'mod_test': mod_test} if key == 'mod_script_test' else
                                      {'clock_operation': clock_operation} if key == 'engine_clock' else
                                      {'checkpoint_mode': checkpoint_mode, 'checkpoint_context': checkpoint_context} if key == 'native_checkpoint' else {}))
        checkpoint(workflow)
    elif workflow is None:
        raise Refused("no durable invite-knights attempt; explicit invite_knights_start required")
    result = workflow.step()
    return {**result, "operation": operation, "workflow": {'mod_script_test': 'mod.script_test',
            'engine_clock': 'engine.clock', 'native_save_guard': 'native.save_guard', 'native_checkpoint': 'native.owned_checkpoint'}.get(key, 'decision.invite_knights'),
            "runtime_verification": "NOT_VERIFIED"}


def _qualify_owned(profile_id, profile, state, *, bus=None, entry=False):
    from transport import _qualified_actor_source
    domain = profile.get('_domain')
    if not domain or state.get('cold_session') is None:
        raise Refused('fixed Text destination needs the actual owned normal-entry child/run/log binding; mixed personal roots remain unqualified')
    _check_cold_session(profile_id, profile, state)
    bus = bus if bus is not None else _transport(profile_id, profile)
    request = bus.state['last_result'] or {}
    identity = (state.get('observation') or {}).get('identity_probe') or {}
    if request.get('action') != 0 or not identity.get('player'):
        raise Refused('owned root adoption needs an original completed current-world action0')
    actor = LocalActor(profile['_binding'], 'character', identity['player']['id'], request['request_id'], 'telemetry')
    source = _qualified_actor_source(request, actor)
    exe = cold_start.executable(profile['cold_start']['exe'])
    _, launch = cold_start._latest(cold_start.record_path(SESSIONS, exe), exe)
    return domain, domain.qualify(request, launch, source, entry=entry)


def _checkpoint_origin(profile_id, profile, state):
    """Physical ownership is not actor authority; the workflow obtains fresh probes."""
    domain = profile.get('_domain')
    if domain is None or state.get('cold_session') is None:
        raise Refused('checkpoint operations require the selected dedicated owned game')
    _check_cold_session(profile_id, profile, state, source_scope='debug-only-action-v1')
    domain.verify()
    exe = cold_start.executable(profile['cold_start']['exe'])
    _, launch = cold_start._latest(cold_start.record_path(SESSIONS, exe), exe)
    identity = {key:launch[key] for key in ('desktop','exe','pid','created_filetime','session')}
    reservation = domain.native_namespace(recipe='runtime-owned-native-v2')
    origin = {'profile_id':profile_id, 'profile_sha256':hashlib.sha256(_fingerprint(profile).encode()).hexdigest(),
        'domain_id':domain.record['id'], 'domain_path':str(domain.path), 'root':str(domain.root),
        'root_identity':domain.record['directories'][''], 'save_directory':reservation['directory'],
        'save_directory_identity':reservation['identity'], 'game_version':domain.entry_spec['game_version'],
        'launch':identity}
    qualification = {'domain':domain.record['id'], 'root_identity':origin['root_identity'],
                     'launch':deepcopy(launch), 'actor_authority':False}
    return domain, origin, qualification, reservation


def _checkpoint_view(operation, transaction):
    if transaction is None:
        return {'operation':operation,'stage':'missing','runtime_verified':False}
    if transaction.get('v') != 2:
        return {'operation':operation, **deepcopy(transaction), 'runtime_verified':False}
    reference = transaction.get('checkpoint_ref')
    branch = transaction.get('branch')
    return {'operation':operation,'v':2,'transaction_id':transaction['transaction_id'],
        'expected_previous_attempt':transaction.get('expected_previous_attempt'), 'stage':transaction['stage'],
        'checkpoint_id':transaction['transaction_id'],
        'artifact':deepcopy(reference['artifact']) if reference else None,
        'binding':deepcopy(branch['binding']) if branch else None,
        'requires_fresh_probe':bool(branch), 'error':transaction.get('error'),
        'resource_bookkeeping':deepcopy(transaction.get('continue_adoption')),
        'native_evidence':deepcopy(transaction.get('native_evidence')), 'runtime_verified':False}


def _owned_checkpoint_v2(operation, profile_id, profile, state, previous):
    from runtime_checkpoint import RECIPE, save_context, saved_checkpoint, load_context
    transaction = state.get('owned_checkpoint')
    if operation.endswith('_start'):
        if transaction is not None:
            if previous == transaction.get('expected_previous_attempt'):
                return _checkpoint_view(operation, transaction)
            if previous != transaction.get('transaction_id') or transaction.get('stage') != 'done':
                raise Refused('checkpoint predecessor is active, unknown or foreign; inspect the original')
            state.setdefault('checkpoint_transactions', []).append(deepcopy(transaction))
        elif previous is not None:
            raise Refused('no checkpoint transaction exists for this predecessor')
        bus = _transport(profile_id, profile)
        _refuse_active_workflow(profile_id, profile, state, except_key='native_checkpoint', transport=bus)
        _admit_character_workflow(profile_id, profile, state, bus)
        domain, origin, qualification, namespace = _checkpoint_origin(profile_id, profile, state)
        context = save_context(origin, _world_keys(profile), namespace, domain.continue_state(), qualification,
            (datetime.now(timezone.utc)+timedelta(seconds=120)).isoformat()).to_dict()
        transaction = {'v':2,'transaction_id':context['checkpoint_id'],'expected_previous_attempt':previous,
            'stage':'saving','active':False,'save_context':context,'checkpoint_ref':None,'load_context':None,
            'branch':None,'error':None}
        state['owned_checkpoint'] = transaction
        _save_state(profile_id, state)
    if transaction is None:
        raise Refused('explicit owned_checkpoint_start is required')
    if transaction['stage'] in {'done','unknown'}:
        return _checkpoint_view(operation, transaction)
    try:
        if transaction['stage'] == 'saved':
            _, origin, qualification, _ = _checkpoint_origin(profile_id, profile, state)
            bus = _transport(profile_id, profile)
            used = {profile['_binding'].epoch}
            for branch in [*bus.state.get('branch_history', []), bus.state.get('active_branch')]:
                if branch:used.update((branch['binding']['epoch'],branch['previous_binding']['epoch']))
            nonce = uuid4().hex
            epoch = max(used)+1
            if epoch >= 2**31:
                epoch = next(candidate for candidate in range(1,2**31) if candidate not in used)
            target = dict(_world_keys(profile), branch_id='branch_'+nonce, observation_id='obs_'+nonce, epoch=epoch)
            transaction['load_context'] = load_context(transaction['checkpoint_ref'], origin,
                _world_keys(profile), target, qualification,
                (datetime.now(timezone.utc)+timedelta(seconds=120)).isoformat()).to_dict()
            transaction.update(stage='loading',active=False)
            _save_state(profile_id, state)
        if transaction['stage'] in {'saving','loading'}:
            mode = 'owned_save' if transaction['stage']=='saving' else 'owned_load'
            context = transaction['save_context' if mode=='owned_save' else 'load_context']
            if datetime.now(timezone.utc) >= datetime.fromisoformat(context['deadline_at_utc']):
                raise ValueError('original checkpoint operation deadline expired; no renewal')
            starting = not transaction['active']
            transaction['active'] = True
            _save_state(profile_id, state)
            result = _character_workflow('native_checkpoint_'+('start' if starting else 'step'),
                profile_id, profile, 'native_checkpoint', checkpoint_mode=mode if starting else None,
                checkpoint_context=context if starting else None)
            state = _load_state(profile_id, profile)
            transaction = state['owned_checkpoint']
            if transaction['stage'] == 'done':
                return _checkpoint_view(operation, transaction)
            if result['stage'] in {'unknown','blocked','refused'}:
                native = result.get('decision_result') or _transport(profile_id,profile).state.get('pending') or {}
                transaction['native_evidence'] = {'request_id':native.get('request_id'),
                    'operation':native.get('operation'), 'frames':len(native.get('checkpoint_frames', [])),
                    'native_save_claimed':native.get('native_save_claimed') is True}
                _save_state(profile_id,state)
                raise ValueError(result.get('error') or native.get('reason')
                                 or native.get('acquisition_error') or str(result.get('check')))
            if result['stage'] != 'done':
                return _checkpoint_view(operation, transaction)
            decision = result['decision_result']
            request = state['native_checkpoint']['requests']['decision']
            if mode == 'owned_save':
                if result['check']['status'] != 'PASSED':
                    raise ValueError('native Save did not establish its original completion')
                reference = saved_checkpoint(context,request,decision['artifact'],decision['continue_effect']).to_dict()
                transaction.update(checkpoint_ref=reference,stage='saved',active=False)
                state.setdefault('runtime_checkpoints', {})[transaction['transaction_id']] = reference
                _save_state(profile_id, state)  # Actual Save facts survive optional resource bookkeeping failure.
                try:
                    domain = profile['_domain']
                    exe = request['checkpoint_context']['owned_origin']['launch']['exe']
                    prep = bootstrap.OwnedContinue(SESSIONS,domain,exe,
                                                  binding=_initial_binding(profile_id,profile))
                    prep.accept_continue(decision['continue_effect'],request=request,artifact=decision['artifact'])
                except (OSError,ValueError) as error:
                    transaction['continue_adoption'] = {'status':'UNAVAILABLE','error':str(error)}
                    _save_state(profile_id,state)
                return _checkpoint_view(operation, transaction)
            transaction.update(stage='rebind',active=False,branch_intent=deepcopy(result['branch_intent']))
            _save_state(profile_id,state)
        if transaction['stage'] == 'rebind':
            context = transaction['load_context']
            bus = _transport(profile_id, profile)
            if (bus.state.get('active_branch') or {}).get('transition_id') == context['load_id']:
                state = _load_state(profile_id,profile)
                return _checkpoint_view(operation,state['owned_checkpoint'])
            if datetime.now(timezone.utc) >= datetime.fromisoformat(context['deadline_at_utc']):
                raise ValueError('original Load deadline expired before branch completion')
            cursor = transaction.get('rebind_cursor')
            if cursor is None:
                cursor = deepcopy(state['cursor'])
                cursor.update({key:context['target_binding'][key] for key in ('run_id','branch_id','epoch')})
                transaction['rebind_cursor'] = cursor
                _save_state(profile_id,state)
            bus.prepare_branch(transaction['branch_intent'])
            bus.submit_branch_rebind()  # Original claim is returned on every later observation.
            poll = transaction.get('rebind_capture')
            if poll is None:
                from observation import poll_action_logs
                target = context['target_binding']
                poll = poll_action_logs(target['run_id'],target['branch_id'],profile['_sources'],cursor,
                                        max_records=200,max_bytes_per_source=1_048_576,transport_capture=True)
                transaction.update(rebind_capture=deepcopy(poll),rebind_cursor=deepcopy(poll['next_cursor']))
                _save_state(profile_id,state)
            target = context['target_binding']
            outcome = bus.ingest(transport_records(poll),poll=poll,run_id=target['run_id'],branch_id=target['branch_id'])
            transaction.pop('rebind_capture',None)
            if outcome.get('phase') == 'unknown' and outcome.get('reason'):
                raise ValueError(outcome['reason'])
            _save_state(profile_id,state)
            if (bus.state.get('active_branch') or {}).get('transition_id') == context['load_id']:
                state = _load_state(profile_id,profile)
                transaction = state['owned_checkpoint']
            return _checkpoint_view(operation,transaction)
        return _checkpoint_view(operation,transaction)
    except (OSError,ValueError,KeyError,TypeError,Refused,TransportError) as error:
        latest = _load_state(profile_id,profile,retained_only=True)
        retained = latest.get('owned_checkpoint')
        if not retained or retained.get('transaction_id') != transaction['transaction_id']:
            raise Refused('checkpoint control state changed; preserve its newer record') from error
        if retained.get('stage') != 'done':
            retained.update(stage='unknown',error=str(error))
            _save_state(profile_id,latest)
        return _checkpoint_view(operation,retained)


def _owned_checkpoint(operation, profile_id, profile, expected_previous_attempt=None):
    from copy import deepcopy
    from clock_and_saves import NATIVE_CHECKPOINT_RECIPE
    state = _load_state(profile_id, profile)
    transaction = state.get('owned_checkpoint')
    if ((transaction or {}).get('v') == 2 or transaction is None and
            profile.get('_domain') is not None and profile['_domain'].record.get('material_selection') == 'runtime_core'):
        return _owned_checkpoint_v2(operation,profile_id,profile,state,expected_previous_attempt)
    if expected_previous_attempt is not None:
        raise Refused('legacy checkpoint owner cannot be replaced by a new generic predecessor')
    if operation.endswith('_start'):
        if transaction is not None:
            raise Refused('this original fixed checkpoint already has an owner; resume without allocating another')
        _require_startup_handoff(profile_id, profile)
        bus = _transport(profile_id, profile)
        _refuse_active_workflow(profile_id, profile, state, except_key='native_checkpoint', transport=bus)
        if bus.state['pending'] or bus.slot['owner'] or bus.state['requires_rebind'] or bus.state['sealed_unknown']:
            raise Refused('existing request/UNKNOWN prevents checkpoint acquisition')
        domain, qualification = _qualify_owned(profile_id, profile, state)
        if domain.entry_spec['game_version'] != '1.20.0.4':
            raise Refused('native-default-local-v1 requires the current .4 Save/Load preparation')
        if domain.continue_state() != domain.record['continue_original']:
            raise Refused('original Continue preimage changed before native checkpoint allocation')
        transaction = {'v': 1, 'stage': 'allocating', 'index': 0, 'active': False, 'results': [],
                       'context': {'recipe': NATIVE_CHECKPOINT_RECIPE, 'domain_path': str(domain.path), 'qualification': qualification,
                                   'continue_original': domain.continue_state()}, 'error': None}
        state['owned_checkpoint'] = transaction
        _save_state(profile_id, state)  # A lost reservation return is a barrier, never a new allocation.
        transaction['context']['reservation'] = domain.native_namespace()
        transaction['stage'] = 'active'
        _save_state(profile_id, state)
    if transaction is None:
        raise Refused('explicit owned_checkpoint_start is required')
    if transaction['stage'] != 'active':
        return {'operation': operation, **deepcopy(transaction), 'runtime_verified': False}
    modes = ['owned_save', 'owned_mark_b', 'owned_load']
    index = transaction['index']
    if index >= len(modes):
        transaction['stage'] = 'done'
        _save_state(profile_id, state)
        return {'operation': operation, **deepcopy(transaction), 'runtime_verified': False}
    try:
        starting = not transaction['active']
        if starting:
            transaction['active'] = True
            transaction['publication'] = 'intent'
            _save_state(profile_id, state)
        result = _character_workflow('native_checkpoint_'+('_start' if starting else '_step'), profile_id, profile, 'native_checkpoint',
            checkpoint_mode=modes[index] if starting else None, checkpoint_context=transaction['context'] if starting else None)
        state = _load_state(profile_id, profile)
        transaction = state['owned_checkpoint']
        transaction['publication'] = 'bound'
        if result['stage'] in {'unknown', 'blocked', 'refused'}:
            transaction.update(stage='unknown', error=result.get('error') or result['check'])
        elif result['stage'] == 'done':
            if result['check']['status'] != 'PASSED':
                raise ValueError('original checkpoint constituent did not establish same-world completion')
            decision = result['decision_result']
            if index == 0:
                actual_request = state['native_checkpoint']['requests']['decision']
                transaction['context'].update(save_request={k: deepcopy(actual_request[k]) for k in
                    ('run_id', 'branch_id', 'observation_id', 'epoch', 'request_id', 'actor', 'source_game_date')},
                    artifact=deepcopy(decision['artifact']), continue_effect=deepcopy(decision['continue_effect']))
                domain = profile['_domain']
                exe = cold_start.executable(profile['cold_start']['exe'])
                prep = bootstrap.OwnedContinue(SESSIONS, domain, exe, binding=_initial_binding(profile_id, profile))
                prep.accept_continue(decision['continue_effect'])
            elif index == 1:
                transaction['context']['b_result'] = {'marker': decision['marker'], 'request': deepcopy(state['native_checkpoint']['requests']['decision']),
                                                    'frames': deepcopy(decision['checkpoint_frames'])}
            else:
                transaction['completed_load'] = {'request': deepcopy(state['native_checkpoint']['requests']['decision']),
                                                'result': deepcopy(decision), 'after_probe': deepcopy(_transport(profile_id, profile).state['last_result'])}
            transaction['results'].append({'mode': modes[index], 'attempt_id': result['attempt_id'], 'check': result['check']})
            transaction.update(index=index+1, active=False)
            if index == 2:
                transaction['stage'] = 'done'
                bus = _transport(profile_id, profile)
                from yu_succession import verify_checkpoint_readiness
                verify_checkpoint_readiness(transaction['completed_load'])
                with _slot_lock(bus.slot_path):
                    bus.state = bus._load(locked=True)
                    if bus.state['pending'] or bus.slot['owner']:
                        raise Refused('shared request changed before the Load readiness commit')
                    bus.state['checkpoint_readiness'] = deepcopy(transaction['completed_load'])
                    bus._save()
        _save_state(profile_id, state)
        return {'operation': operation, 'stage': transaction['stage'], 'index': transaction['index'],
                'constituent': result, 'error': transaction['error'], 'runtime_verified': False}
    except (OSError, KeyError, ValueError, TypeError, Refused) as exc:
        transaction.update(stage='unknown', error=str(exc))
        state['owned_checkpoint'] = transaction
        _save_state(profile_id, state)
        return {'operation': operation, **deepcopy(transaction), 'runtime_verified': False}


def _yu_succession(operation, profile_id, profile):
    """One resumable fixed scenario. Every constituent action uses the existing shared actor workflow."""
    from copy import deepcopy
    from yu_succession import (initial_witness, qualify_world, verify_frame, compare_round, compare_retained,
                               entry_witness, expected_frames, census_frame, validate_witness, WORLD_KEYS, SAVE_GAP, LEGACY_SAVE_GAP)
    from transport import _qualified_actor_source
    route = [('pause', 'engine_clock', 'pause_to'),
        ('baseline', 'mod_script_test', 'yu.succession.census'),
        ('cheng_schedule', 'mod_script_test', 'yu.succession.cheng'),
        ('cheng_day', 'engine_clock', 'advance_days'), ('cheng_audit', 'engine_clock', 'advance_days'),
        ('crown_schedule', 'mod_script_test', 'yu.succession.crown'),
        ('crown_day', 'engine_clock', 'advance_days'), ('crown_audit', 'engine_clock', 'advance_days'),
        ('settlement', 'engine_clock', 'advance_days'),
        ('settlement_census', 'mod_script_test', 'yu.succession.census'),
        ('next_schedule', 'mod_script_test', 'yu.succession.cheng'),
        ('next_day', 'engine_clock', 'advance_days'), ('next_audit', 'engine_clock', 'advance_days'),
        ('final_census', 'mod_script_test', 'yu.succession.census')]
    state = _load_state(profile_id, profile)
    bus = _transport(profile_id, profile)
    scenario = state.get('yu_succession')
    if operation.endswith('_start'):
        if scenario is not None:
            raise Refused('existing Yu scenario must be resumed or inspected; never restart its death stimuli')
        _refuse_active_workflow(profile_id, profile, state, transport=bus)
        _check_initial_world(state)
        _require_startup_handoff(profile_id, profile)
        view = state['observation']
        identity = view['identity_probe']
        actor = LocalActor(profile['_binding'], 'character', identity['player']['id'], identity['request_id'], 'telemetry')
        source = _qualified_actor_source(bus.state['last_result'], actor)
        initial = _entry_spec(profile)
        scenario = {'v': 1, 'stage': 'active', 'index': 0, 'active_step': None,
            'world': initial_witness(initial, state.get('cold_session'), source, bus.state['last_result']),
            'frames': [], 'stimuli': {}, 'rounds': {}, 'results': [],
            'settlement_month': None, 'error': None}
        state['yu_succession'] = scenario
        _save_state(profile_id, state)
    if scenario is None:
        raise Refused('explicit yu_succession_start is required')
    if scenario['stage'] == 'blocked' and scenario.get('error') in (SAVE_GAP, LEGACY_SAVE_GAP) and profile.get('_domain'):
        scenario['stage'] = 'active'
        _save_state(profile_id, state)
    if scenario['stage'] in {'blocked', 'unknown', 'done'}:
        return {'operation': operation, **deepcopy(scenario), 'runtime_verified': False}
    index = scenario['index']
    if index >= 2:
        from yu_succession import verify_checkpoint_readiness
        ready = bus.state.get('checkpoint_readiness')
        if not ready:
            if not profile.get('_domain'):
                scenario.update(stage='blocked', error=SAVE_GAP, blocked_before=route[index][0] if index < len(route) else 'checkpoint',
                                save_load='UNQUALIFIED_DOMAIN', completed_load_handoff='NOT_ESTABLISHED', engine_acceptance='INCOMPLETE')
                _save_state(profile_id, state)
                return {'operation': operation, **deepcopy(scenario), 'runtime_verified': False}
            result = _owned_checkpoint('owned_checkpoint_step' if state.get('owned_checkpoint') else 'owned_checkpoint_start', profile_id, profile)
            return {'operation': operation, 'stage': 'checkpoint', 'constituent': result, 'runtime_verified': False}
        verify_checkpoint_readiness(ready)
        scenario.update(save_load='SOURCE_CONNECTED', completed_load_handoff='ORIGINAL_EVIDENCE', error=None)
    if index == len(route):
        scenario['stage'] = 'done'
        _save_state(profile_id, state)
        return {'operation': operation, **deepcopy(scenario), 'runtime_verified': False}
    name, key, target = route[index]
    try:
        starting = scenario['active_step'] is None
        # Persist the phase before invoking its sole constituent; a lost return is not a new attempt.
        if starting:
            scenario['active_step'] = {'name': name, 'key': key, 'intent': True}
            _save_state(profile_id, state)
        subop = key + ('_start' if starting else '_step')
        result = _character_workflow(subop, profile_id, profile, key,
            mod_test=_load_mod_test(profile, target, {}) if key == 'mod_script_test' and starting else None,
            clock_operation=target if key == 'engine_clock' and starting else None)
        state = _load_state(profile_id, profile)
        scenario = state['yu_succession']
        scenario['active_step']['intent'] = False
        if result['stage'] in {'blocked', 'unknown', 'refused'}:
            scenario.update(stage='unknown', error=result.get('error') or result['check'])
        elif result['stage'] == 'done':
            if result['check']['status'] != 'PASSED':
                raise ValueError('constituent failed its real scheduling/clock assertions')
            frames = result.get('yu_frames') or result.get('current_observation', {}).get('yu_frames') or {}
            if frames.get('errors') or frames.get('open'):
                raise ValueError('incomplete or invalid scenario frame coverage')
            available = frames.get('complete', [])
            if name in {'baseline', 'settlement_census', 'final_census'} and not available:
                raise ValueError('both designated current-request census frames are required')
            validate_witness(scenario['world'])
            identity = scenario['world']['identity']
            if any(verify_frame(f) is not True or any(f.get(k) != identity[k] for k in WORLD_KEYS) for f in available):
                raise ValueError('scenario frame is not owned original evidence')
            if key == 'mod_script_test':
                execution = result['decision_result']
                terminal = entry_witness(execution, scenario['world'], target)
                coverage = ((1, 0), (2, 0)) if target == 'yu.succession.census' else ((1 if target.endswith('crown') else 2, 0),)
                censuses = expected_frames(available, identity, execution['request_id'], coverage,
                    start=execution['submitted_at_utc'], end=terminal['terminal_observed_at_utc'],
                    date=scenario['world']['date'], player=scenario['world']['player'])
                for frame in censuses:
                    census_frame(frame, initial=name == 'baseline')
            for frame in frames.get('complete', []):
                if not any(f['key'] == frame['key'] for f in scenario['frames']):
                    scenario['frames'].append(frame)
            if any(verify_frame(f) is not True for f in scenario['frames']):
                raise ValueError('stored scenario frame differs from its original captured wire evidence')
            if name.endswith('_schedule'):
                scenario['stimuli'][name] = deepcopy(execution)
                # The scheduling chain must discharge while the engine is still paused on the same day.
                if result['after']['typed_fields'].get('paused') is not True:
                    raise ValueError('death scheduling did not discharge while measured paused')
            if name in {'cheng_day', 'crown_day', 'next_day'}:
                scheduled = name.replace('_day', '_schedule')
                stimulus = scenario['stimuli'][scheduled]
                req = stimulus['request_id']
                sc = 1 if name == 'crown_day' else 2
                completed = entry_witness(stimulus, scenario['world'], 'yu.succession.crown' if sc == 1 else 'yu.succession.cheng')
                baseline, = expected_frames(scenario['frames'], identity, req, ((sc, 0),),
                    start=stimulus['submitted_at_utc'], end=completed['terminal_observed_at_utc'],
                    date=scenario['world']['date'], player=scenario['world']['player'])
                census_frame(baseline, initial=baseline['state']['serial'] == 0)
                native = result['decision_result']
                draw, inherited = expected_frames(available, identity, req, ((sc, 1), (sc, 2)),
                    start=state[key]['requests']['decision']['submitted_at_utc'],
                    end=native['terminal_evidence']['records'][-1]['observed_at_utc'], date=native['game_date'])
                verdict = compare_round(baseline, draw, inherited,
                    previous=scenario['rounds'].get('cheng') if name == 'next_day' else None)
                if verdict['status'] != 'PASSED':
                    raise ValueError(str(verdict))
                scenario['rounds']['crown' if sc == 1 else 'cheng'] = inherited
                result['round_comparison'] = verdict
            if name in {'cheng_audit', 'crown_audit', 'next_audit'}:
                sc = 1 if name == 'crown_audit' else 2
                stimulus = scenario['stimuli'][name.replace('_audit', '_schedule')]
                native = result['decision_result']
                delayed, = expected_frames(available, identity, stimulus['request_id'], ((sc, 3),),
                    start=state[key]['requests']['decision']['submitted_at_utc'],
                    end=native['terminal_evidence']['records'][-1]['observed_at_utc'], date=native['game_date'], player=native['player'])
                verdict = compare_retained(scenario['rounds']['crown' if sc == 1 else 'cheng'], delayed)
                if verdict['status'] != 'PASSED':
                    raise ValueError('delayed normal audit changed the retained draw or inheritance')
                result['delayed_audit'] = verdict
            if key == 'engine_clock':
                # Re-derive the new actual current player from the new completed after-probe.
                bus = _transport(profile_id, profile)
                after = result['after']
                ident = after['identity_probe']
                actor = LocalActor(profile['_binding'], 'character', ident['player']['id'], ident['request_id'], 'telemetry')
                current = _qualified_actor_source(bus.state['last_result'], actor)
                before = scenario['world']['player']
                if current['typed_fields']['player_character'] != before:
                    crown = scenario['rounds'].get('crown')
                    if name != 'crown_day' or not crown or current['typed_fields']['player_character'] != crown['state']['chosen']:
                        raise ValueError('player changed outside the witnessed crown inheritance')
                scenario['world']['transitions'].append({'name': name,
                    'request': deepcopy(state[key]['requests']['decision']), 'result': deepcopy(result['decision_result']),
                    'after_probe': deepcopy(bus.state['last_result']),
                    **({'round_frames': deepcopy([baseline, draw, inherited]), 'stimulus': deepcopy(stimulus)} if name == 'crown_day' else {})})
                scenario['world'].update(date=current['typed_fields']['game_date'], player=current['typed_fields']['player_character'])
                qualify_world(scenario['world'], current)
            if name in {'settlement_census', 'final_census'}:
                for old in scenario['rounds'].values():
                    new = next(f for f in censuses if f['scenario'] == old['scenario'])
                    if compare_retained(old, new)['status'] != 'PASSED':
                        raise ValueError('settlement/census changed the retained round or bindings')
            scenario['results'].append({'name': name, 'attempt_id': result['attempt_id'], 'check': result['check']})
            if name == 'crown_audit':
                scenario['settlement_month'] = scenario['world']['date'].rsplit('.', 1)[0]
            repeat_day = name == 'settlement' and scenario['world']['date'].rsplit('.', 1)[0] == scenario['settlement_month']
            scenario['index'] += 0 if repeat_day else 1
            scenario['active_step'] = None
        _save_state(profile_id, state)
        return {'operation': operation, 'stage': scenario['stage'], 'scenario_step': name,
                'next_index': scenario['index'], 'constituent': result, 'error': scenario['error'],
                'runtime_verified': False, 'engine_acceptance': 'INCOMPLETE'}
    except (KeyError, IndexError, TypeError, ValueError, Refused) as exc:
        scenario.update(stage='unknown', error=str(exc))
        state['yu_succession'] = scenario
        _save_state(profile_id, state)
        return {'operation': operation, **deepcopy(scenario), 'runtime_verified': False}


def _runtime_capabilities(profile_id, profile):
    import runtime_capabilities
    import runtime_monitor
    from observation import _generation

    def request_view(request):
        if request is None:
            return None
        return {key: request[key] for key in ('request_id', 'operation', 'phase', 'epoch') if key in request}

    binding = profile['_binding']
    binding_status = 'PROFILE_DECLARED'
    committed_branch = None
    retained_transport = {}
    try:
        bus = _transport(profile_id, profile)
        state = bus.state
        transport = {'status': 'RETAINED' if state['pending'] or state['last_result'] else 'UNCONFIRMED',
                     'pending': request_view(state['pending']), 'last_result': request_view(state['last_result'])}
        if state.get('active_branch') is not None:
            binding = bus.active_world_binding(binding)
            committed_branch = state['active_branch']
            binding_status = 'COMMITTED_BRANCH'
        retained_transport = state
    except (OSError, TransportError) as exc:
        transport = {'status': 'UNAVAILABLE', 'error': str(exc)}
    catalog = {'status': 'NOT_CONFIGURED'}
    config = profile.get('_mod_tests')
    if config is not None:
        try:
            catalog = _catalog_surface('mod_test_list', profile_id, {})
        except Refused as exc:
            catalog = {'status': 'UNAVAILABLE', 'error': str(exc)}
    owned = profile.get('cold_start', {}).get('owned_userdata') is True
    fingerprint = _fingerprint(profile)
    retained = {}
    try:
        record = _read_retained_state(profile_id)
        if record['profile'] == fingerprint:
            retained = record
    except Refused:
        pass
    try:
        monitor = _monitor_store(profile_id).current_status()
    except (runtime_monitor.Error, OSError, KeyError, TypeError, AttributeError):
        monitor = None
    debug_source = profile['_sources'].get('debug')
    try:
        generation = _generation(debug_source.stat()) if debug_source is not None else None
    except OSError:
        generation = None
    process = {'status': 'NOT_CHECKED'}
    if owned:
        from owned_session import persistent_status
        try:
            status = persistent_status(profile_id)
            process = {'status': status['status']}
            if status['status'] == 'OPEN':
                sample = status.get('process', {})
                process = {'status': sample.get('status', 'UNKNOWN') if sample.get('same_owner') is True else 'UNKNOWN',
                           'owned_session': 'OPEN', 'sampled_utc': sample.get('sampled_utc')}
            elif status['status'] == 'CLOSED':
                process['resources_released'] = status['resources'].get('resources_released') is True
        except (Refused, OSError, ValueError, KeyError, TypeError):
            process = {'status': 'UNCONFIRMED'}
    material = runtime_capabilities.configured_material(config['path'] if config else None,
        catalog.get('catalog_binding'), profile.get('_domain'))
    binding = asdict(binding)
    evidence = runtime_capabilities.project(state=retained, transport=retained_transport,
        monitor=monitor, binding=binding, fingerprint=fingerprint, generation=generation,
        material=material, tests=catalog.get('tests', ()), process=process,
        committed_branch=committed_branch, managed=owned, debug_configured=debug_source is not None)
    return {'operation': 'runtime_capabilities', 'profile': profile_id,
            'entry': 'silent_managed' if owned else 'preloaded',
            'binding': binding, 'binding_status': binding_status, 'monitor_sources': sorted(profile['logs']),
            'transport': transport, 'catalog': catalog, 'evidence': evidence, 'actor_authority': False}


def dispatch(operation: str, profile: str, **parameters: Any) -> dict:
    """Single business path used by both the CLI and MCP tools."""
    if not isinstance(profile, str) or not PROFILE_ID.fullmatch(profile):
        raise Refused("profile must be a named profile ID, not a path")
    if operation in _IDENTITY_READS:
        return _identity_read(operation, profile, parameters)
    if operation in {'preloaded_bridge_prepare', 'runtime_capabilities'}:
        _only(parameters, set())
        selected = _load_profile(profile)
        if operation == 'preloaded_bridge_prepare':
            try:
                result = bootstrap.prepare_preloaded_material(
                    ROOT, passive_epoch=selected['_binding'].epoch, stock_event_source=selected.get('stock_event_source'),
                    event_source_root=selected.get('event_source_root'), debug_event_ids=selected.get('debug_event_ids'))
            except (OSError, ValueError) as exc:
                raise Refused(str(exc)) from exc
            return dict(result, operation=operation, profile=profile)
        return _runtime_capabilities(profile, selected)
    if operation in {'monitor_start', 'monitor_poll', 'monitor_read', 'monitor_status', 'monitor_stop'}:
        return _monitor_operation(operation, profile, parameters)
    if operation == 'event_result':
        _only(parameters, {'request_id'})
        return _event_result(profile, parameters.get('request_id'))
    if operation == 'debug_run':
        _only(parameters, {'debug_operation', 'arguments', 'expected_previous_attempt'})
        from runtime_debug import catalog
        name = parameters.get('debug_operation')
        if type(name) is not str or name not in catalog():
            raise Refused('debug_operation must name a declared core runtime control')
        result = dispatch('mod_script_test_run', profile, test_id=name,
            arguments=parameters.get('arguments'), expected_previous_attempt=parameters.get('expected_previous_attempt'))
        return dict(result, operation='debug_run')
    if operation == 'debug_result':
        _only(parameters, set())
        return dict(_mod_script_result(profile), operation='debug_result')
    if operation == 'owned_checkpoint_result':
        _only(parameters,set())
        state = _read_retained_state(profile)
        return dict(_checkpoint_view(operation,state.get('owned_checkpoint')),historical=True,current_world='NOT_CHECKED')
    if operation in {'owned_session_open','owned_session_status','owned_session_close'}:
        import owned_session
        if operation=='owned_session_status':
            _only(parameters,set());return owned_session.persistent_status(profile)
        if operation=='owned_session_close':
            _only(parameters,{'expected_attempt'})
            return owned_session.persistent_close(profile,expected_attempt=parameters.get('expected_attempt'))
        _only(parameters,{'mode','deadline_monotonic'})
        if 'mode' not in parameters:raise Refused('owned open requires explicit mode=silent_managed')
        return owned_session.persistent_open(profile,**parameters)
    if operation == 'query_fields':
        return _query_fields(profile, None, parameters)
    if operation in {'owned_session_prepare','owned_session_run','owned_session_result','owned_session_settle'}:
        import owned_session
        if operation in {'owned_session_result','owned_session_settle'}:
            _only(parameters,set())
            return (owned_session.historical if operation=='owned_session_result' else owned_session.settle)(profile)
        _only(parameters,{'mode','workflow'} | ({'deadline_monotonic'} if operation=='owned_session_run' else set()))
        if 'mode' not in parameters:raise Refused('owned session requires explicit mode=silent_managed')
        return (owned_session.prepare_runtime if operation=='owned_session_prepare' else owned_session.run)(profile,**parameters)
    if operation == 'mod_script_test_run':
        _only(parameters, {'test_id', 'arguments', 'expected_previous_attempt'})
        if _mod_run_context.get() is None:
            with _mod_run_entry(profile, parameters.get('test_id'), parameters.get('arguments'),
                                parameters.get('expected_previous_attempt')):
                return dispatch(operation, profile, **parameters)
        _check_mod_run_entry(profile, parameters)
    if operation == 'engine_clock_run':
        _only(parameters, {'clock_operation','expected_previous_attempt'})
        entry = {'test_id': 'engine.clock', 'arguments': {'clock_operation': parameters.get('clock_operation')},
                 'expected_previous_attempt': parameters.get('expected_previous_attempt')}
        if _mod_run_context.get() is None:
            with _mod_run_entry(profile, entry['test_id'], entry['arguments'], entry['expected_previous_attempt']):
                return dispatch(operation, profile, **parameters)
        _check_mod_run_entry(profile, entry)
    if operation == 'mod_script_test_result':
        _only(parameters, set())
        return _mod_script_result(profile)
    if operation == 'engine_clock_result':
        _only(parameters, set())
        return _execution_result(profile,'engine_clock')
    if operation in {'mod_test_list','mod_test_describe','mod_test_preflight'}:
        return _catalog_surface(operation,profile,parameters)
    if operation == 'state_compare':
        _only(parameters, {'workflow','fields'})
        return _state_compare(profile,parameters.get('workflow'),parameters.get('fields'))
    with _RecordTransaction(profile):
        try:
            if operation in {
                'probe', 'actor_probe', 'reconcile',
                'event_open', 'event_observe', 'event_select',
                'invite_knights_start', 'invite_knights_step',
                'mod_script_test_start', 'mod_script_test_step',
                'native_save_guard_start', 'native_save_guard_step',
                'owned_checkpoint_start', 'owned_checkpoint_step',
                'yu_succession_start', 'yu_succession_step',
                'window_mode', 'window_close_request', 'cold_start', 'cold_next_attempt',
                'cold_close_request', 'cold_close_reconcile', 'cold_force_terminate',
                'cold_bootstrap_finalize', 'cold_session_bind', 'owned_startup_handoff',
                'owned_domain_prepare', 'owned_domain_qualify', 'migrate_legacy_slot',
            }:
                with _profile_lock(_driver_lock_id(_load_profile(profile))):
                    if operation in {'probe','actor_probe','reconcile','invite_knights_start','invite_knights_step',
                            'event_open','event_observe','event_select',
                            'mod_script_test_start','mod_script_test_step','native_save_guard_start','native_save_guard_step',
                            'owned_checkpoint_start','owned_checkpoint_step','yu_succession_start','yu_succession_step'}:
                        import owned_session
                        owned_session.persistent_admit(profile)
                    return _dispatch(operation, profile, parameters)
            return _dispatch(operation, profile, parameters)
        except Refused:
            raise
        except (OSError, TypeError, ValueError, KeyError, TransportError, lifecycle.LifecycleError) as exc:
            raise Refused(f"{type(exc).__name__}: {exc}") from exc


def self_check() -> dict:
    """Offline integration check using a synthetic log and isolated T6 files."""
    profile_id = "self-check-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    fixture = T6 / "fixtures" / profile_id
    fixture.mkdir(parents=True, exist_ok=False)
    log = fixture / "debug.log"
    log.write_text("# synthetic T6 cursor baseline\n", encoding="utf-8")
    profile = {
        "version": 1, "run_id": profile_id, "branch_id": "branch-1",
        "observation_id": "obs-1", "epoch": 41001,
        "logs": {"debug": str(log.resolve())},
        "ck3_user_dir": str((fixture / "user").resolve()),
    }
    _atomic_json(PROFILES / f"{profile_id}.json", profile)
    initial = dispatch("observe", profile_id)
    assert initial["records"] == [] and initial["local_cursor_persisted"]
    probe = dispatch("probe", profile_id)
    assert probe["probe_submitted"] and probe["action"] == 0 and probe["submitted_at_utc"]
    with log.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(
            "ck3rt> v=1 kind=hb epoch=41001 seq=1 req_last=1\n"
            "ck3rt> v=1 kind=ack epoch=41001 req=1 action=0\n"
            "ck3rt> v=1 kind=state epoch=41001 req=1 gold=8 prestige=2 player_id=7 root_id=7 game_date=1066.9.15 invite_knights_decision_active=1 number_of_invite_knights_countdown_present=0\n"
        )
    split = dispatch("observe", profile_id)
    assert split["observation"]["sampled_interval_utc"] is None
    with log.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write("ck3rt> v=1 kind=complete epoch=41001 req=1 action=0 status=probe\n")
    receipt = dispatch("reconcile", profile_id)
    assert receipt["transport"]["phase"] == "complete"
    assert receipt["transport"]["submitted_at_utc"] == probe["submitted_at_utc"]
    assert receipt["observation"]["sampled_interval_utc"] is not None
    values = dispatch("query_fields", profile_id, fields=sorted(SUPPORTED_FIELDS))["fields"]
    assert values["unsupported_fields"] == [] and values["runtime_verified"] is False
    assert values["values"]["gold"] == "8"
    assert values["typed_values"]["player_character"] == {"kind": "character", "id": 7}
    assert values["typed_values"]["root_character"] == {"kind": "character", "id": 7}
    assert values["typed_values"]["game_date"] == "1066.9.15"
    assert values["typed_values"]["invite_knights_decision_active"] is True
    assert values["missing_reasons"]["number_of_invite_knights_countdown"] == "VARIABLE_NOT_SET"
    assert "paused" in values["missing_fields"]
    unsupported = dispatch("query_fields", profile_id, fields=["character_id"])
    assert unsupported["fields"]["unsupported_fields"] == ["character_id"]
    try:
        dispatch("query_fields", profile_id, fields=[f"field_{i}" for i in range(len(SUPPORTED_FIELDS) + 1)])
    except Refused as exc:
        assert f"1 to {len(SUPPORTED_FIELDS)}" in str(exc)
    else:
        raise AssertionError("query accepted more fields than T2 supports")

    saved = _load_state(profile_id, _load_profile(profile_id))
    saved["request_binding"]["submitted_at_utc"] = (
        datetime.now(timezone.utc) - timedelta(seconds=10)
    ).isoformat()
    _save_state(profile_id, saved)
    stale_query = dispatch("query_fields", profile_id, fields=["gold"])["fields"]
    assert stale_query["stale"] and stale_query["values"] == {}
    assert stale_query["errors"] == ["LIVE_SOURCE_UNAVAILABLE"]

    empty_id = profile_id + "-empty"
    empty_dir = fixture / "empty-source"
    empty_dir.mkdir()
    empty_log = empty_dir / "debug.log"
    empty_log.write_text("", encoding="utf-8")
    empty_profile = {
        **profile, "run_id": empty_id,
        "logs": {"debug": str(empty_log.resolve())},
        "ck3_user_dir": str((empty_dir / "user").resolve()),
    }
    _atomic_json(PROFILES / f"{empty_id}.json", empty_profile)
    empty_seed = dispatch("observe", empty_id)
    assert empty_seed["records"] == [] and _state_path(empty_id).exists()
    first_line = "# 首条完整 UTF-8 行"
    with empty_log.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(first_line + "\n")
    first_poll = dispatch("observe", empty_id)
    assert [record["raw"] for record in first_poll["records"]] == [first_line]

    missing_id = profile_id + "-missing"
    missing_profile = {
        **profile, "run_id": missing_id,
        "logs": {"debug": str((empty_dir / "missing.log").resolve())},
    }
    _atomic_json(PROFILES / f"{missing_id}.json", missing_profile)
    try:
        dispatch("observe", missing_id)
    except Refused as exc:
        assert "must exist" in str(exc)
    else:
        raise AssertionError("missing log path was bound")
    assert not _state_path(missing_id).exists()

    def expect_bad_prior(suffix: str, key: str, value: Any) -> None:
        test_id = profile_id + suffix
        test_profile = {**profile, "run_id": test_id}
        _atomic_json(PROFILES / f"{test_id}.json", test_profile)
        dispatch("observe", test_id)
        test_state = _load_state(test_id, _load_profile(test_id))
        test_state["observation"][key] = value
        _save_state(test_id, test_state)
        try:
            dispatch("observe", test_id)
        except Refused as exc:
            assert "saved observation" in str(exc)
        else:
            raise AssertionError(f"mismatched prior {key} was accepted")

    expect_bad_prior("-wrong-branch", "branch_id", "another-branch")
    expect_bad_prior("-wrong-generation", "log_generation", "another-generation")

    refusals = 0
    for operation, params in (("clock_advance", {}), ("observe", {"path": str(log)}), ("observe", {})):
        target = "../outside" if operation == "observe" and not params else profile_id
        try:
            dispatch(operation, target, **params)
        except Refused:
            refusals += 1
    assert refusals == 3
    return {
        "self_check": "PASS", "profile": profile_id,
        "cases": ["durable_cursor", "empty_log_first_utf8_line", "missing_log_refused", "split_state_complete_prior", "branch_generation_mismatch_refused", "supported_fields_and_unverified_typed_values", "query_age_without_observe", "action_0_probe", "submitted_at_before_publish", "T1_receipt", "field_count_bound", "T3_T4_unsupported", "path_parameter_refused"],
        "game": "NOT_RUN", "windows": "NOT_RUN",
    }


def _monitor_watch(profile_id, *, monitor_id=None, start_at='now', after=None, limit=100, seconds=None):
    """Foreground CLI carrier for the same retained monitor APIs used by MCP."""
    import monitor_host
    if seconds is not None and (type(seconds) not in (int, float) or not 0 <= seconds < float('inf')):
        raise Refused('watch_seconds must be finite and nonnegative')
    if type(limit) is not int or limit < 1 or (after is not None and (type(after) is not int or after < 0)):
        raise Refused('monitor watch requires a valid independent cursor and a positive page size')
    value = (dispatch('monitor_status', profile_id, monitor_id=monitor_id) if monitor_id else
             dispatch('monitor_start', profile_id, start_at=start_at))
    if not value.get('monitor_id'):
        raise Refused('monitor watch did not acquire a retained identity: ' + str(value))
    monitor_id = value['monitor_id']
    collector = _monitor_auto(profile_id, monitor_id) if value['phase'] == 'ACTIVE' else value['collector']
    owned = collector.get('local_alive') is True
    cursor = value['high_water'] if after is None else after
    end = None if seconds is None else time.monotonic() + seconds
    print(json.dumps({'type': 'monitor_ready', 'monitor_id': monitor_id, 'phase': value['phase'],
                      'after': cursor, 'collector': collector}), flush=True)
    try:
        while True:
            page = dispatch('monitor_read', profile_id, monitor_id=monitor_id, after=cursor, limit=limit)
            if page['records']:
                print(json.dumps({'type': 'monitor_records', **{key: page[key] for key in
                    ('monitor_id', 'phase', 'records', 'next_after', 'high_water', 'has_more', 'source_status')}}, ensure_ascii=False), flush=True)
                cursor = page['next_after']
            if page['phase'] == 'STOPPED' and not page['has_more']:
                break
            if end is not None and time.monotonic() >= end:
                break
            time.sleep(.25)
    except KeyboardInterrupt:
        pass
    finally:
        stopped = monitor_host.stop(_monitor_store(profile_id), monitor_id) if owned else None
        stopped_summary = ({key: stopped.get(key) for key in ('phase', 'high_water', 'final_tail_complete',
                            'remaining_sources', 'collector_released')} if stopped else None)
        print(json.dumps({'type': 'monitor_watch_stopped', 'monitor_id': monitor_id,
                          'next_after': cursor, 'owned_collector_stopped': stopped_summary,
                          'stopped_only_local_reader': not owned}, ensure_ascii=False), flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    operations = sorted(OPERATIONS) + ["self-check"]
    parser = argparse.ArgumentParser(description="CK3 Runtime MCP thin adapter")
    parser.add_argument("operation", choices=operations)
    parser.add_argument("--profile", help="named JSON profile under the T6 profiles directory")
    parser.add_argument("--fields", nargs="+", help="query selected observation fields")
    parser.add_argument("--test-id", help="prepared Mod test id; start/run only")
    parser.add_argument('--debug-operation', help='declared runtime.debug operation; debug_run only')
    parser.add_argument('--observation-request-id', type=int, help='original retained event observation for event_select')
    parser.add_argument('--event-id', help='named registered debug trigger for event_open')
    parser.add_argument('--option-key', help='source-declared observed option for event_select')
    parser.add_argument('--request-id', type=int, help='original event request for event_result')
    parser.add_argument('--monitor-id', help='exact retained monitor identity')
    parser.add_argument('--start-at', choices=('now', 'beginning'), help='monitor_start source boundary')
    parser.add_argument('--after-sequence', type=int, help='monitor_read independent reader cursor')
    parser.add_argument('--limit', type=int, help='monitor_read maximum returned records')
    parser.add_argument('--watch-seconds', type=float, help='optional foreground monitor_watch lifetime; default until stopped')
    parser.add_argument("--arguments-json", help="bounded Mod test argument object; start/run only")
    parser.add_argument('--clock-operation', choices=('pause_to','advance_days'), help='explicit pause or exactly one actual day then paused')
    parser.add_argument('--workflow', choices=('mod_script_test','engine_clock','invite_knights','read_only','pfa1.local-review.initialize','pfa1.local-review.qualify-report','pfa1.local-review.report-candid'), help='retained projection or explicit fixed managed workflow')
    parser.add_argument('--timeout-seconds', type=float, help='owned_session_run: original finite caller execution lifetime; recovery remains separately bounded')
    parser.add_argument("--mode", choices=("hide", "minimize", "show", "silent_managed"), help="explicit window mutation or managed owned mode")
    parser.add_argument("--expected-previous-attempt", help="cold_next_attempt: launch.desktop; mod_script_test_run: settled Mod workflow attempt")
    parser.add_argument('--observation-run', help='new owned creation only: explicitly prepared v2 observer run directory')
    parser.add_argument("--expected-attempt", help="cold_force_terminate/cold_close_reconcile/cold_bootstrap_finalize/cold_session_bind/owned_startup_handoff: exact Continue owner launch.desktop")
    parser.add_argument('--creator-exit-receipt', help='cold_force_terminate only: original retained creator-process wait receipt for pending cleanup')
    parser.add_argument("--migration-json", help="migrate_legacy_slot only: absolute UTF-8 JSON input file")
    args = parser.parse_args(argv)
    try:
        if args.operation == "self-check":
            result = self_check()
        else:
            if not args.profile:
                parser.error("--profile is required")
            if args.operation == 'monitor_watch':
                return _monitor_watch(args.profile, monitor_id=args.monitor_id,
                    start_at=args.start_at or 'now', after=args.after_sequence,
                    limit=args.limit if args.limit is not None else 100, seconds=args.watch_seconds)
            if args.watch_seconds is not None:
                raise Refused('watch_seconds is only valid for the foreground monitor_watch carrier')
            params = {}
            if args.monitor_id is not None:
                params['monitor_id'] = args.monitor_id
            if args.start_at is not None:
                params['start_at'] = args.start_at
            if args.after_sequence is not None:
                params['after'] = args.after_sequence
            if args.limit is not None:
                params['limit'] = args.limit
            if args.debug_operation is not None:
                params['debug_operation'] = args.debug_operation
            for key in ('observation_request_id', 'option_key', 'request_id', 'event_id'):
                if getattr(args, key) is not None:
                    params[key] = getattr(args, key)
            if args.clock_operation is not None:
                params['clock_operation'] = args.clock_operation
            if args.workflow is not None:
                params['workflow'] = args.workflow
            if args.timeout_seconds is not None:
                if not 0 < args.timeout_seconds < float('inf'):raise Refused('finite positive owned caller lifetime required')
                params['deadline_monotonic'] = time.monotonic()+args.timeout_seconds
            if args.test_id is not None:
                params["test_id"] = args.test_id
            if args.arguments_json is not None:
                try:
                    params["arguments"] = _migration_json(args.arguments_json.encode("utf-8"))
                except (ValueError, TransportError) as exc:
                    raise Refused(f"invalid Mod test argument JSON: {exc}") from exc
            if args.fields is not None:
                params["fields"] = args.fields
            if args.mode is not None:
                params["mode"] = args.mode
            if args.expected_previous_attempt is not None:
                params["expected_previous_attempt"] = args.expected_previous_attempt
            if args.observation_run is not None:
                params['observation_run'] = args.observation_run
            if args.expected_attempt is not None:
                params["expected_attempt"] = args.expected_attempt
            if args.creator_exit_receipt is not None:
                params['creator_exit_receipt'] = args.creator_exit_receipt
            if args.migration_json is not None:
                try:
                    params["migration"] = _migration_json(_migration_bytes(_path(args.migration_json, "migration-json")))
                except (OSError, TypeError, ValueError, TransportError) as exc:
                    raise Refused(f"invalid migration input: {exc}") from exc
            result = dispatch(args.operation, args.profile, **params)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True),flush=True)
        if args.operation=='owned_session_open' and result.get('status')=='OPEN':
            import owned_session
            owned_session.wait_cli_session(args.profile)
        return 0
    except Refused as exc:
        print(json.dumps({"status": "REFUSED", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
