"""Opt-in held-start/observer v2 contract. No native work or resource reads on import."""
from copy import deepcopy
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
import json
import hashlib
import ntpath
import os
from pathlib import Path
import re
import time
import uuid

import bootstrap
import observation

REVISION = 'owned-observation-v2-20261015'
SURFACE_REVISION = 'owned-surface-v3-20261015'
BASELINE_REVISION = 'owned-baseline-close-v4-20261016'
FRONTIER_REVISION = 'owned-pre-create-frontier-v5-20261016'
ACCEPTED_PREFIX_POLICY = 'accepted-prefix-sync-v1'
PREPARATION_READINESS_POLICY = 'preparation-qualified-v1'
CONTINUOUS_CAPTURE_POLICY = 'continuous-capture-fresh-admission-v1'
BUSINESS_POLICY = 'owned-game-business-evidence-v1'
BUSINESS_PURPOSE = 'OWNED_NONFRONT_BUSINESS'
CREATION_POLICY = 'owned-isolated-create-v1'
CONTROL_POLICY = 'owned-control-readiness-v1'
WINDOW_SCOPE_POLICY = 'owned-window-scope-v1'
WINDOW_SCOPE_TRANSITION_POLICY = 'owned-window-scope-v2'
CAPTURE_CONTINUITY_POLICY = 'owned-window-capture-v3'
LOADING_PURPOSE = 'OWNED_LOADING_HEALTH'
CREATION_PURPOSE = 'OWNED_ISOLATED_CREATION'
CLOSING_PURPOSE = 'OBSERVATION_CLOSING_EVIDENCE'
BUSINESS_OPERATIONS = {'probe','actor_probe','observe','reconcile','query_fields','state_inspect','owned_domain_qualify',
                       'mod_script_test_start','mod_script_test_step','mod_script_test_run'}
UNSELECTED = object()
SURFACE_HOOK = (1, 0x8029, 0, 0, 0)
SURFACE_LIMITS = {'producer_closure': 'WHOLE_INPUT_SURFACE_SCOPE',
                  'terminal_delivery': 'SAME_HOOK_ORDERED_PREFIX_ONLY',
                  'receiver_qualification': 'REQUIRES_REAL_CONTROLS', 'full_hidden_acceptance': False}
IDENTITY = ('pid', 'created_filetime', 'session', 'exe')
OWNER = (*IDENTITY, 'tid', 'desktop')
HOOKS = ((3, 3), (0x8000, 0x8003), (0x20, 0x20))
LIMITS = {'producer_closure': 'UNQUALIFIED', 'terminal_delivery': 'UNQUALIFIED',
          'receiver_qualification': 'NOT_RUN', 'full_hidden_acceptance': False}


def cursor_telemetry(event):
    """Documented global cursor SHOW/LOCATIONCHANGE, never a window allowance."""
    keys = ('event_code','hwnd','object_id','child_id')
    return (all(type(event.get(key)) is int for key in keys)
            and event['event_code'] in (0x8002,0x800B)
            and tuple(event[key] for key in keys[1:]) == (0,-9,0))


def utc():
    return datetime.now(timezone.utc).isoformat()


def write_once(path, value):
    with Path(path).open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(value, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())


def identity(value):
    if (type(value) is not dict or set(value) != set(IDENTITY)
            or any(type(value.get(k)) is not int or not lo <= value[k] < hi
                   for k, lo, hi in (('pid', 1, 2**32), ('created_filetime', 1, 2**64), ('session', 0, 2**32)))
            or type(value['exe']) is not str or not ntpath.isabs(value['exe'])):
        raise ValueError('invalid immutable observer/owner process identity')
    return value


def surface_write_once(path, value):
    """Publish a complete immutable v3 record without exposing an empty final name."""
    path = Path(path)
    staged = path.with_name(path.name+'.staging-'+uuid.uuid4().hex)
    try:
        write_once(staged,value)
        os.link(staged,path)  # Atomic and refuses an existing claim on Windows and POSIX.
    finally:
        if staged.exists():
            staged.unlink()


def held_identity(api, handle, expected, *, alive=True):
    image, created = api.identity(handle)
    pid, session = api.process_binding(handle)
    if (ntpath.normcase(image) != ntpath.normcase(expected['exe'])
            or (pid, created, session) != tuple(expected[k] for k in ('pid', 'created_filetime', 'session'))
            or alive and not api.running(handle)):
        raise ValueError('held owner/channel identity or liveness changed')


def accepted_prefix(selected):
    policy = selected.get('recording_policy')
    if policy is not None and (policy != ACCEPTED_PREFIX_POLICY or selected.get('v') != 5):
        raise ValueError('unsupported immutable observer recording policy')
    if 'recording_policy' in selected and policy is None:
        raise ValueError('null observer recording policy')
    return policy is not None


def preparation_policy(selected):
    if 'readiness_policy' not in selected:
        return False
    if (selected['readiness_policy'] != PREPARATION_READINESS_POLICY or selected.get('v') != 5
            or not accepted_prefix(selected)):
        raise ValueError('unsupported immutable preparation readiness policy')
    return True


def continuous_capture(selected):
    if 'cadence_policy' not in selected:
        return False
    if (selected['cadence_policy'] != CONTINUOUS_CAPTURE_POLICY or not preparation_policy(selected)):
        raise ValueError('unsupported immutable continuous capture cadence policy')
    return True


def owned_business_policy(selected):
    if 'business_policy' not in selected:
        return False
    if selected['business_policy'] != BUSINESS_POLICY or not continuous_capture(selected):
        raise ValueError('unsupported immutable owned business evidence policy')
    return True


def isolated_creation_policy(selected):
    if 'creation_policy' not in selected:
        return False
    if selected['creation_policy'] != CREATION_POLICY or not owned_business_policy(selected):
        raise ValueError('unsupported immutable isolated creation policy')
    return True


def owned_control_policy(selected):
    if 'control_policy' not in selected:
        return False
    if selected['control_policy'] != CONTROL_POLICY or not isolated_creation_policy(selected):
        raise ValueError('unsupported immutable owned control policy')
    return True


def owned_window_scope_policy(selected):
    if 'business_scope_policy' not in selected:
        return False
    if selected['business_scope_policy'] not in (WINDOW_SCOPE_POLICY,WINDOW_SCOPE_TRANSITION_POLICY,CAPTURE_CONTINUITY_POLICY) or not owned_business_policy(selected):
        raise ValueError('unsupported immutable owned-window scope policy')
    return True


def loading_policy(selected):
    return (owned_window_scope_policy(selected) and selected['business_scope_policy'] in (WINDOW_SCOPE_TRANSITION_POLICY,CAPTURE_CONTINUITY_POLICY)
            and owned_control_policy(selected))


def window_scope_version(selected):
    if not owned_window_scope_policy(selected):raise ValueError('owned-window material is not selected')
    return 2 if selected['business_scope_policy'] in (WINDOW_SCOPE_TRANSITION_POLICY,CAPTURE_CONTINUITY_POLICY) else 1


def capture_continuity(selected):
    return (selected.get('business_scope_policy') == CAPTURE_CONTINUITY_POLICY
            and owned_window_scope_policy(selected) and owned_control_policy(selected))


def capture_recovery_binding(run,selected,channel,owner):
    """Original stream/arm identities only; never current-effect authority."""
    run=Path(run)
    if not capture_continuity(selected) or read_selection(run)!=selected:
        raise ValueError('capture-only recovery was not immutably selected')
    binding=bootstrap._read_json(run/'control-binding.json')
    arm=validate_arm(bootstrap._read_json(run/'owned-arm.json'),selected,channel)
    if (arm['owner']!=owner or binding['selection']!=selected or binding['channel']!=channel
            or bootstrap._read_json(run/'observer-channel.json')!=channel):
        raise ValueError('capture-only recovery has a different original owner/channel')
    sources={'control':binding['source'],'audit':binding['audit_anchor']['source']}
    for role,filename in (('control','control-events.jsonl'),('audit','interval-events.jsonl')):
        p=bootstrap._plain(run/filename);info=p.stat()
        if sources[role]!={'identity':[info.st_dev,info.st_ino],'generation':observation._generation(info)}:
            raise ValueError('capture-only recovery source identity/generation changed')
    return {'v':1,'policy':CAPTURE_CONTINUITY_POLICY,'selection':selected,'channel':channel,
        'owner':owner,'sources':sources}


def publish_capture_recovery(run,selected,channel,owner):
    run=Path(run)
    with bootstrap.open_file(run/'surface-live.gate',write=True) as gate:
        if bootstrap._json(gate.read())!={'selection':selected}:
            raise ValueError('original observation eligibility gate changed')
        base=capture_recovery_binding(run,selected,channel,owner)
        path=run/'capture-only-recovery.json'
        if not path.exists() and not path.is_symlink():
            assert_open(run,selected)
            surface_write_once(path,{**base,'requested_utc':utc()})
        return capture_recovery_intent(run,selected,channel,owner)


def capture_recovery_intent(run,selected,channel,owner):
    base=capture_recovery_binding(run,selected,channel,owner)
    value=bootstrap._read_json(bootstrap._plain(Path(run)/'capture-only-recovery.json'))
    if (set(value)!=set(base)|{'requested_utc'} or any(value[k]!=v for k,v in base.items())
            or datetime.fromisoformat(value['requested_utc']).tzinfo is None):
        raise ValueError('capture-only recovery intent is partial/foreign/replaced')
    return value


def point_measurement_failure(value):
    if (type(value) is not dict or set(value)!={'error','native_query','native_subject','private_point_evidence','business_scope'}
            or type(value['error']) is not str or type(value['native_query']) is not dict
            or value['native_query'].get('operation')!='GetWindowThreadProcessId'
            or value['native_query'].get('winerror')!=1400
            or type(value['native_query'].get('handle')) is not int or value['native_query']['handle']<=0
            or type(value['business_scope']) is not dict or value['business_scope'].get('phase')!='owned_window_scope'):
        raise ValueError('not a narrowly attributed incomplete point measurement')
    return value


def private_scope_no_view(query, handle):
    """An unavailable private point is never a complete empty enumeration."""
    return (type(query) is dict and set(query) == {'operation','winerror','handle','return_value',
                                                 'callback_count','callback_error'}
        and query['operation'] == 'EnumDesktopWindows' and type(query['handle']) is int and query['handle'] == handle
        and all(type(query[key]) is int and query[key] == 0 for key in
                ('winerror','return_value','callback_count')) and query['callback_error'] is None)


def window_scope_state(value, owner, *, version=1):
    if (type(value) is not dict or set(value) != {'v','status','private_handle','private_before',
            'private_after','private_unavailable','input_before','input_after','gui_threads'}
            or version not in (1,2) or type(value['v']) is not int or value['v'] != version
            or type(value['private_handle']) is not int or not 0 < value['private_handle'] < 2**64
            or value['input_before'] != [] or value['input_after'] != []):
        raise ValueError('invalid/unsafe owned-window scope version or input membership')
    def windows(rows):
        if (type(rows) is not list or any(type(row) is not dict or set(row) != {'hwnd','pid','tid'}
                or any(type(row[key]) is not int for key in row) or not 0 < row['pid'] < 2**32
                or version == 1 and row['pid'] != owner['pid']
                or not 0 < row['hwnd'] < 2**64 or not 0 < row['tid'] < 2**32 for row in rows)
                or rows != sorted(rows,key=lambda row:row['hwnd']) or len({row['hwnd'] for row in rows}) != len(rows)):
            raise ValueError('foreign/reused/malformed private window membership')
        return rows
    first, second, unavailable = value['private_before'], value['private_after'], value['private_unavailable']
    if unavailable is None:
        windows(first);windows(second)
        if first != second:
            if version == 1:raise ValueError('owned window membership changed during measurement')
            before,after = ({row['hwnd']:row for row in rows} for rows in (first,second))
            if (any(before[hwnd] != after[hwnd] for hwnd in before.keys() & after.keys())
                    or any(row['pid'] != owner['pid'] for hwnd,row in (before | after).items()
                           if hwnd in before.keys() ^ after.keys())):
                raise ValueError('private point has common HWND identity contradiction or unclassified foreign churn')
            state = 'UNSTABLE_PRIVATE_POINT'
        else:state = 'READY' if any(row['pid'] == owner['pid'] for row in first) else 'NO_VIEW'
    else:
        if (type(unavailable) is not dict or set(unavailable) != {'when','query'}
                or unavailable['when'] not in ('before','after') or second is not None
                or not private_scope_no_view(unavailable['query'],value['private_handle'])):
            raise ValueError('private no-view lacks exact live zero-return/callback evidence')
        if unavailable['when'] == 'before':
            if first is not None:raise ValueError('unavailable private point was promoted to a list')
        else:windows(first)
        state = 'NO_VIEW'
    threads = value['gui_threads']
    if (type(threads) is not list or any(type(row) is not dict or set(row) != {'tid','handle'}
            or any(type(row[key]) is not int for key in row) or not 0 < row['tid'] < 2**32
            or not 0 < row['handle'] < 2**64 for row in threads)
            or [row['tid'] for row in threads] != sorted({row['tid'] for row in
                ((first or []) + (second or []) if version == 2 else first or []) if row['pid'] == owner['pid']})
            or len({row['handle'] for row in threads}) != len(threads) or value['status'] != state):
        raise ValueError('owned GUI thread handles/state do not bind the actual window point')
    return state


def check_window_business_sample(sample, registration, request, scope, ordinal, serial, *, version=1):
    if (type(sample) is not dict or set(sample) != {'registration','request','release',
            'input_desktop','caller_desktop','private_desktop','window_scope',
            'started_at_utc','at_utc','capture_ordinal','census_serial'}
            or sample['registration'] != registration or sample['request'] != request
            or sample['private_desktop'] != request['owner']['desktop'] or sample['private_desktop'] == scope
            or sample['input_desktop'] != scope or sample['caller_desktop'] != scope
            or sample['capture_ordinal'] != ordinal or sample['census_serial'] != serial):
        raise ValueError('owned-window sample has wrong owner/source/current scope or legacy fields')
    return window_scope_state(sample['window_scope'],request['owner'],version=version)


def business_registration(armed, request, setup, source):
    value = armed.get('business_registration')
    hooks = armed.get('hooks', [])
    expected = {(low,high,request['owner']['pid'],0,0) for low,high in HOOKS[:2]}
    if (type(value) is not dict or set(value) != {'purpose','source','owner','retained','hooks'}
            or value['purpose'] != BUSINESS_PURPOSE or value['source'] != source
            or value['owner'] != request['owner'] or type(value['retained']) is not dict
            or set(value['retained']) != {'process','thread'}
            or any(type(handle) is not int or not 0 < handle < 2**64 for handle in value['retained'].values())
            or len(set(value['retained'].values())) != 2 or len(hooks) != 3 or hooks[0] != setup['hook']
            or value['hooks'] != hooks[1:] or len({h.get('handle') for h in hooks}) != 3
            or any(any(type(h.get(key)) is not int for key in ('handle','low','high','pid','tid','flags'))
                   or h['handle'] <= 0 for h in hooks)
            or {tuple(h[key] for key in ('low','high','pid','tid','flags')) for h in hooks[1:]} != expected):
        raise ValueError('owned business registration lacks exact retained owner/native filters/source')
    return value


def business_release(run, selected, channel, source):
    request = validate_arm(bootstrap._read_json(Path(run)/'owned-arm.json'),selected,channel)
    value = bootstrap._read_json(bootstrap._plain(Path(run)/'owned-business-release.json'))
    if (type(value) is not dict or set(value) != {'v','purpose','request','release'} or value['v'] != 1
            or value['purpose'] != BUSINESS_PURPOSE or value['request'] != request):
        raise ValueError('business evidence has no original public release receipt')
    release = value['release']
    if (type(release) is not dict or set(release) != {'state','release_claimed_at_utc','release_returned_at_utc',
                                                   'resume_previous_count','armed_source'}
            or release['state'] != 'RELEASED' or type(release['resume_previous_count']) is not int
            or release['resume_previous_count'] != 1 or release['armed_source']['identity'] != source['identity']
            or release['armed_source']['generation'] != source['generation']
            or type(release['armed_source']['finite_eof']) is not int
            or not 0 < release['armed_source']['finite_eof'] <= source['finite_eof']
            or any(datetime.fromisoformat(release[key]).tzinfo is None for key in
                   ('release_claimed_at_utc','release_returned_at_utc'))):
        raise ValueError('public release is held/unknown/foreign or belongs to another prefix')
    return value


class ObservationNotReady(ValueError):
    """Intact capture grants no view/authority; a caller may use only its remaining budget."""


def _historical_closing(run, selected, channel, latched=None):
    """Only the original irreversible capture latch selects historical eligibility."""
    path = Path(run) / 'capture-only-recovery.json'
    if not capture_continuity(selected):
        return False
    if not (path.exists() or path.is_symlink()):
        if latched is not None:raise ValueError('original capture-only intent disappeared')
        return False
    owner = validate_arm(bootstrap._read_json(Path(run)/'owned-arm.json'), selected, channel)['owner']
    intent = capture_recovery_intent(run, selected, channel, owner)
    if latched is not None and latched.get('intent') != intent:
        raise ValueError('original capture-only intent changed')
    return True


def _closing_moment(value):
    if type(value) is not str:
        raise ValueError('historical closing timestamp is not an ISO string')
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError('historical closing timestamp has no timezone')
    return moment


def _closing_frame_time(frame, now):
    sampled = _closing_moment(frame.get('at_utc'))
    started = _closing_moment(frame.get('current_pass_started_at_utc',frame.get('at_utc')))
    captured = _closing_moment(frame.get('captured_at_utc',frame.get('at_utc')))
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('historical closing clock has no timezone')
    if not started <= sampled <= captured <= now:
        raise ValueError('historical closing frame has future or inconsistent timestamps')


class NoPreparationFrame(ValueError):
    pass


class StalePreparationFrame(ValueError):
    pass


def sync_prefix(stream, path, *, source=None, prefix=None, end=None):
    """Flush only this validated open object; never reopen, write or truncate its payload."""
    path = bootstrap._plain(Path(path))
    position = stream.tell()
    info = os.fstat(stream.fileno())
    if source is None:
        source = {'identity': bootstrap._identity(stream), 'generation': observation._generation(path.stat())}
    if end is None:
        end = info.st_size
    if prefix is None:
        stream.seek(0)
        prefix = stream.read(min(128, end))
        stream.seek(position)
    def validate():
        current, held = path.stat(), os.fstat(stream.fileno())
        stream.seek(0)
        actual = stream.read(min(128, end))
        stream.seek(position)
        if (bootstrap._identity(stream) != source['identity']
                or [current.st_dev, current.st_ino] != source['identity']
                or observation._generation(current) != source['generation']
                or min(current.st_size, held.st_size) < end or actual != prefix):
            raise ValueError('observer source changed across prefix synchronization: '+repr({
                'expected':source, 'path_generation':observation._generation(current),
                'held_generation':observation._generation(held), 'lengths':(end,current.st_size,held.st_size),
                'prefix_matches':actual == prefix}))
    validate()
    stream.flush()
    fd=stream.fileno()
    try:os.fsync(fd)
    except OSError as error:
        if os.name=='nt' and error.errno==9:
            # CRT EBADF also aliases native flush failures; preserve the actual held-object context.
            try:
                C=bootstrap.C;native=C.c_ulong();get=C.CDLL('ucrtbase')._get_doserrno
                get.argtypes,get.restype=(C.POINTER(C.c_ulong),),C.c_int
                result=get(C.byref(native))
                detail={'doserrno':native.value if result==0 else None,'fd':fd,'mode':stream.mode,
                        'closed':stream.closed,'writable':stream.writable(),'finite_eof':end,'source':source}
                try:detail['held_identity']=bootstrap._identity(stream)
                except OSError as query_error:detail['held_identity_error']=repr(query_error)
                error.add_note('prefix_sync_io='+json.dumps(detail,sort_keys=True))
            except Exception as diagnostic_error:error.add_note('prefix_sync_io_context_unavailable='+repr(diagnostic_error))
        raise
    validate()
    return end  # Concurrent append beyond this EOF is not part of the accepted prefix.


def sync_recording(stream, run, selected, kind, data):
    """New policy only: ordinary rows flush immediately; usable milestones also commit."""
    if not accepted_prefix(selected):
        raise ValueError('prefix recording requires explicit new selection')
    qualification = preparation_policy(selected) and kind == 'readiness_phase' and data.get('phase') == 'QUALIFIED'
    if kind not in {'health', 'surface_boundary', 'owned_armed', 'end'} and not qualification:
        return
    sync_prefix(stream, Path(run)/'interval-events.jsonl')
    if owned_control_policy(selected) and kind == 'health':
        return  # Audit timing is recorded; it is not operational qualification.
    if kind == 'surface_boundary':
        deadline = bootstrap._read_json(Path(run)/('surface-'+data['role']+'-request.json'))['deadline_monotonic']
        if time.monotonic() >= deadline:
            raise ValueError('original boundary deadline expired during synchronization')
    elif kind == 'owned_armed':
        deadline = bootstrap._read_json(Path(run)/'precreate-intent.json')['deadline_monotonic']
        if time.monotonic() >= deadline:
            raise ValueError('original creation/arm deadline expired during synchronization')
    elif kind == 'health':
        if continuous_capture(selected) and data.get('preparation_gap_seconds',UNSELECTED) is None:
            return  # The prefix is committed; stale LIVE publication is diagnostic, never authority.
        age = (datetime.now(timezone.utc)-datetime.fromisoformat(data['at_utc'])).total_seconds()
        if not 0 <= age <= 1:
            raise ValueError('observer sample expired during producer synchronization')
        if preparation_policy(selected):
            age = (datetime.now(timezone.utc)-datetime.fromisoformat(data['current_pass_started_at_utc'])).total_seconds()
            if not 0 <= age <= 1:
                raise ValueError('observer current pass expired during producer synchronization')
    if qualification:
        deadline = bootstrap._read_json(Path(run)/'plan.json')['startup_deadline_monotonic']
        age = (datetime.now(timezone.utc)-datetime.fromisoformat(data['frame_at_utc'])).total_seconds()
        pass_age = (datetime.now(timezone.utc)-datetime.fromisoformat(data['pass_started_at_utc'])).total_seconds()
        if (data['deadline_monotonic'] != deadline or time.monotonic() >= deadline
                or not 0 <= age <= 1 or not 0 <= pass_age <= 1):
            raise ValueError('original preparation qualification expired during synchronization')


def selection_for(profile, domain, binding, *, surface=False, revision=None, recording_policy=None,
                  readiness_policy=UNSELECTED, cadence_policy=UNSELECTED, business_policy=UNSELECTED,
                  creation_policy=UNSELECTED, control_policy=UNSELECTED, business_scope_policy=UNSELECTED,
                  game_hiding_policy=UNSELECTED):
    version = revision if revision is not None else (4 if surface else 2)
    value = {'v': version, 'revision': {2:REVISION,3:SURFACE_REVISION,4:BASELINE_REVISION,5:FRONTIER_REVISION}[version], 'profile': profile,
            'intent': domain.entry_spec['intent'], 'domain': domain.record['id'],
            'root': str(domain.root), 'root_identity': domain.record['directories'][''],
            'binding': deepcopy(binding), 'entry': deepcopy(domain.entry_spec)}
    if recording_policy is not None:
        value['recording_policy'] = recording_policy
        accepted_prefix(value)
    if readiness_policy is not UNSELECTED:
        value['readiness_policy'] = readiness_policy
        preparation_policy(value)
    if cadence_policy is not UNSELECTED:
        value['cadence_policy'] = cadence_policy
        continuous_capture(value)
    if business_policy is not UNSELECTED:
        value['business_policy'] = business_policy
        owned_business_policy(value)
    if creation_policy is not UNSELECTED:
        value['creation_policy'] = creation_policy
        isolated_creation_policy(value)
    if control_policy is not UNSELECTED:
        value['control_policy'] = control_policy
        owned_control_policy(value)
    if business_scope_policy is not UNSELECTED:
        value['business_scope_policy'] = business_scope_policy
        owned_window_scope_policy(value)
    if game_hiding_policy is not UNSELECTED:
        if game_hiding_policy not in ('configured-game-output-v1','configured-local-output-containment-v2') or not owned_control_policy(value):
            raise ValueError('configured Game hiding requires explicit new owned-control material')
        checked_windowed_material(domain.record.get('rendering_contract'),domain.entry_spec)
        value['game_hiding']={'v':2 if game_hiding_policy=='configured-local-output-containment-v2' else 1,'policy':game_hiding_policy,'binding':deepcopy(binding),
            'entry':deepcopy(domain.entry_spec),'rendering':deepcopy(domain.record.get('rendering_contract')),
            'selected_local_receivers':[]}
    return value


def read_selection(run):
    run = bootstrap._plain(Path(run), directory=True)
    value = bootstrap._read_json(run / 'owned-observation.json')
    if (type(value) is not dict or set(value) - {'recording_policy','readiness_policy','cadence_policy','business_policy','creation_policy','control_policy','business_scope_policy','game_hiding'} != {'v','revision','profile','intent','domain','root','root_identity','binding','entry'}
            or (value['v'], value['revision']) not in ((2, REVISION), (3, SURFACE_REVISION), (4, BASELINE_REVISION), (5, FRONTIER_REVISION))
            or not re.fullmatch(r'ck3rt_[0-9a-f]{32}', str(value['intent']))
            or run.name != 'run-' + value['intent'] or value['entry'].get('intent') != value['intent']
            or value['binding'].get('profile_id') != value['profile']):
        raise ValueError('unsupported/foreign owned observation selection; no v1 conversion')
    accepted_prefix(value)
    preparation_policy(value)
    continuous_capture(value)
    owned_business_policy(value)
    isolated_creation_policy(value)
    owned_control_policy(value)
    owned_window_scope_policy(value)
    if 'game_hiding' in value:
        config=value['game_hiding']
        if (not owned_control_policy(value) or type(config) is not dict
                or set(config)!={'v','policy','binding','entry','rendering','selected_local_receivers'}
                or type(config['v']) is not int or (config['v'],config['policy']) not in
                    ((1,'configured-game-output-v1'),(2,'configured-local-output-containment-v2'))
                or config['binding']!=value['binding'] or config['entry']!=value['entry']
                or type(config['rendering']) is not dict or config['selected_local_receivers']!=[]):
            raise ValueError('unsupported/foreign configured Game selection; no old-material migration')
        checked_windowed_material(config['rendering'],value['entry'])
    return value


def prepare(run, profile, domain, binding, *, surface=False, revision=None, recording_policy=None,
            readiness_policy=UNSELECTED, cadence_policy=UNSELECTED, business_policy=UNSELECTED,
            creation_policy=UNSELECTED, control_policy=UNSELECTED, business_scope_policy=UNSELECTED,
            game_hiding_policy=UNSELECTED):
    """Operator preparation only, before starting the existing real collector entry."""
    run = bootstrap._plain(Path(run), directory=True)
    domain.verify()
    value = selection_for(profile, domain, binding, surface=surface, revision=revision,
                          recording_policy=recording_policy, readiness_policy=readiness_policy,
                          cadence_policy=cadence_policy,business_policy=business_policy,
                          creation_policy=creation_policy,control_policy=control_policy,business_scope_policy=business_scope_policy,
                          game_hiding_policy=game_hiding_policy)
    if run.name != 'run-' + value['intent']:
        raise ValueError('observer directory must belong to the original prepared intent')
    if any((run / name).exists() for name in ('interval-events.jsonl','owned-arm.json','interval-stop.json')):
        raise ValueError('observation interval already consumed; no rearm')
    write_once(run / 'owned-observation.json', value)
    if value['v'] in (4,5):
        surface_write_once(run/'surface-live.gate', {'selection':value})
    return value


def validate_arm(value, selected, channel):
    if (type(value) is not dict or set(value) != {'v','selection','channel','owner','claimed_utc'}
            or value['v'] != selected.get('v', 2) or value['selection'] != selected or value['channel'] != channel
            or set(value['owner']) != set(OWNER)):
        raise ValueError('observer arm does not bind original selection/channel/owner')
    owner = value['owner']
    identity({k: owner[k] for k in IDENTITY})
    if (type(owner['tid']) is not int or not 0 < owner['tid'] < 2**32
            or not re.fullmatch(r'ck3rt_[0-9a-f]{32}', str(owner['desktop']))
            or datetime.fromisoformat(value['claimed_utc']).tzinfo is None):
        raise ValueError('observer arm has invalid thread/desktop/time')
    return value


class Reader:
    """Consume a finite prefix in bounded chunks; never skip unread fault rows."""
    SOURCE_NAME = 'interval-events.jsonl'
    def __new__(cls, run, channel, selected):
        if cls is Reader and owned_control_policy(selected):
            return object.__new__(ControlReader)
        if cls is Reader and selected.get('v') == 5:
            return object.__new__(FrontierReader)
        if cls is Reader and selected.get('v') == 4:
            return object.__new__(BaselineReader)
        if cls is Reader and selected.get('v') == 3:
            return object.__new__(SurfaceReader)
        return object.__new__(cls)
    def __init__(self, run, channel, selected):
        self.run, self.channel, self.selection = Path(run), identity(channel), selected
        self.preparation_enabled = preparation_policy(selected)
        self.continuous_enabled = continuous_capture(selected)
        if self.preparation_enabled:
            self.selection = deepcopy(selected)
            self.startup_plan = bootstrap._read_json(self.run/'plan.json')
            self.startup_deadline = self.startup_plan.get('startup_deadline_monotonic')
            if type(self.startup_deadline) not in (int,float) or not 0 < self.startup_deadline < float('inf'):
                raise ValueError('original preparation startup deadline unavailable')
        self.offset = 0
        self.source = None
        self.frame = None
        self.facts = []
        self.sequence = 0
        self.scope = None
        self.closing_time_error = None
        self.closing_max_utc = None
        self.closing_max_monotonic = None
        self.classification_evidence = None
        self.prefix_sync = accepted_prefix(selected)
        self.capture_failure = None

    def read(self, *, now=None, _limit=None, _historical=False, _closing=False):
        if _closing and not _historical_closing(self.run, self.selection, self.channel,getattr(self,'capture_recovery',None)):
            raise ValueError('historical closing requires its original capture-only latch')
        if _closing and self.closing_time_error is not None:
            raise ValueError(self.closing_time_error)
        if self.preparation_enabled:
            self.preparation_binding()
        path = bootstrap._plain(self.run / self.SOURCE_NAME)
        if self.capture_failure is not None:
            raise ValueError('observer prefix capture previously failed; no cached authority') from self.capture_failure
        capture_started = time.monotonic()
        with path.open('r+b' if self.prefix_sync else 'rb') as stream:
            info = os.fstat(stream.fileno())
            current = path.stat()
            source = {'identity': bootstrap._identity(stream), 'generation': observation._generation(current)}
            prefix = stream.read(min(128, info.st_size))
            if (source['identity'] != [current.st_dev, current.st_ino]
                    or self.source and (source != self.source or info.st_size < self.offset
                                        or not prefix.startswith(self.prefix))):
                raise ValueError('observer source object/generation/prefix changed')
            end = info.st_size
            if _limit is not None:
                if type(_limit) is not int or not self.offset <= _limit <= end:
                    raise ValueError('invalid finite audit anchor/end')
                end = _limit
            if self.prefix_sync:
                self.source, self.prefix = source, prefix
            try:
                stream.seek(self.offset)
                pending = b''
                window_scope = owned_window_scope_policy(self.selection)
                while stream.tell() < end:
                    chunk = stream.read(min(16384, end - stream.tell()))
                    if not chunk:
                        raise ValueError('short observer prefix read')
                    pending += chunk
                    if not window_scope and len(pending) > 32768:
                        raise ValueError('observer row exceeds bounded reader')
                    while b'\n' in pending:
                        raw, pending = pending.split(b'\n', 1)
                        if window_scope and len(raw) + 1 > 32768:
                            raise ValueError('observer row exceeds bounded reader')
                        row = bootstrap._json(raw)
                        if capture_continuity(self.selection):
                            self.remember_closing_time(row)
                            if _closing and self.closing_time_error is not None:
                                raise ValueError(self.closing_time_error)
                        self.consume(row)
                        self.offset += len(raw) + 1
                        if isinstance(self, SurfaceReader):
                            self.after_row()
                    if window_scope and len(pending) > 32768:
                        raise ValueError('observer row exceeds bounded reader')
                after = path.stat()
                if (bootstrap._identity(stream) != source['identity']
                        or [after.st_dev, after.st_ino] != source['identity']
                        or observation._generation(after) != source['generation'] or after.st_size < end):
                    raise ValueError('observer source changed during finite capture')
                if pending:
                    raise ValueError('partial observer row; no armed release')
                if self.prefix_sync:
                    sync_prefix(stream, path, source=source, prefix=prefix, end=end)
                    self.after_sync()
            except BaseException as error:
                if self.prefix_sync:
                    self.capture_failure = error
                raise
        self.source, self.prefix = source, prefix
        if self.preparation_enabled:
            self.preparation_binding()
        if self.frame is None:
            raise (NoPreparationFrame if self.preparation_enabled else ValueError)('no completed v2 observer sample')
        captured_now = now or datetime.now(timezone.utc)
        if now is not None and self.prefix_sync:
            captured_now += timedelta(seconds=time.monotonic()-capture_started)
        if self.closing_max_utc is not None and self.closing_max_utc > captured_now:
            self.closing_time_error = self.closing_time_error or 'historical closing contains a future timestamp'
        if self.closing_max_monotonic is not None and self.closing_max_monotonic > time.monotonic():
            self.closing_time_error = self.closing_time_error or 'historical closing contains a future monotonic timestamp'
        if _closing:
            if self.closing_time_error is not None:
                raise ValueError(self.closing_time_error)
            _closing_frame_time(self.frame, captured_now)
        age = (captured_now - datetime.fromisoformat(self.frame['at_utc'])).total_seconds()
        if not (_historical or _closing) and not 0 <= age <= 1:
            raise (StalePreparationFrame if self.preparation_enabled else ValueError)('observer completed sample is stale/future')
        return {'frame': deepcopy(self.frame), 'facts': deepcopy(self.facts),
                'source': {**source, 'finite_eof': end}, 'scope_desktop': self.frame['scope_desktop'],
                'limits': dict(LIMITS)}

    def remember_closing_time(self, row):
        if self.closing_time_error is not None:
            return
        try:
            moment = row.get('monotonic')
            if type(moment) not in (int,float) or not 0 <= moment < float('inf'):
                raise ValueError('historical closing row lacks finite monotonic time')
            self.closing_max_monotonic = (moment if self.closing_max_monotonic is None
                                          else max(self.closing_max_monotonic,moment))
            values = {key:_closing_moment(row[key]) for key in
                ('at_utc','captured_at_utc','current_pass_started_at_utc') if key in row}
            for first,last in (('current_pass_started_at_utc','at_utc'),('at_utc','captured_at_utc')):
                if first in values and last in values and values[first] > values[last]:
                    raise ValueError('historical closing row timestamps are inconsistent')
            if row.get('kind') == 'control_health':
                if not {'at_utc','captured_at_utc','current_pass_started_at_utc'} <= values.keys():
                    raise ValueError('historical closing frame timestamps are incomplete')
                sample = getattr(self,'control_sample',None)
                if sample is not None and moment < sample['monotonic']:
                    raise ValueError('historical control health precedes its native sample')
            if values:
                latest = max(values.values())
                self.closing_max_utc = latest if self.closing_max_utc is None else max(self.closing_max_utc,latest)
        except (ValueError,TypeError,OverflowError) as error:
            self.closing_time_error = 'historical closing time integrity: '+str(error)

    def classification_fact(self, row):
        fact = {'category':'control' if row['verdict']=='GAME' else 'unavailable',
                'reason':'surface '+str(row['verdict']),'ordinal':row.get('ordinal')}
        if capture_continuity(self.selection) and self.classification_evidence is None:
            current,event,life = (row.get(key) for key in ('current','event','lifetime'))
            life = life if type(life) is dict else {}
            evidence = {'source':deepcopy(row['source']),
                'sequence':row.get('sequence'),'ordinal':row.get('ordinal'),'verdict':row['verdict'],
                'reason':row.get('reason',row.get('error')),
                'current':({key:deepcopy(current.get(key)) for key in ('hwnd','pid','tid','class')}
                           if type(current) is dict else None),
                'event':({key:deepcopy(event.get(key)) for key in
                          ('event_code','hwnd','object_id','child_id','thread_id','event_tick_ms')}
                         if type(event) is dict else None),
                'lifetime_identity':deepcopy(life.get('identity')),
                'certificate_token':deepcopy(life.get('certificate')),
                'current_owner':deepcopy(row.get('current_owner')),
                'event_owner':deepcopy(row.get('owner',event.get('owner') if type(event) is dict else None))}
            if len(json.dumps(evidence,ensure_ascii=False).encode('utf-8')) > 4096:
                evidence = {key:evidence[key] for key in ('source','sequence','ordinal','verdict')}
                evidence.update(current=None,event=None,lifetime_identity=None,certificate_token=None,current_owner=None,event_owner=None,
                                reason=None,omitted='bounded attribution projection')
            self.classification_evidence = evidence
            fact['attribution'] = deepcopy(evidence)
        return fact

    def after_sync(self):
        pass

    def preparation_binding(self):
        try:
            if (read_selection(self.run) != self.selection
                    or bootstrap._read_json(self.run/'observer-channel.json') != self.channel
                    or bootstrap._read_json(self.run/'plan.json') != self.startup_plan):
                raise ValueError('original preparation selection/channel/startup plan changed')
        except Exception as error:
            self.capture_failure = error
            raise

    def consume(self, row):
        if (row.get('collector_v') != 2 or row.get('revision') != REVISION
                or row.get('selection') != self.selection or row.get('producer_channel') != self.channel
                or type(row.get('sequence')) is not int or row['sequence'] != self.sequence + 1
                or type(row.get('scope_desktop')) is not str):
            raise ValueError('v2 observer producer/selection/revision/sequence mismatch')
        self.sequence = row['sequence']
        if self.scope is not None and self.scope != row['scope_desktop']:
            raise ValueError('observer desktop scope changed')
        self.scope = row['scope_desktop']
        classified = row.get('classified')
        if (type(classified) is not dict or classified.get('v') != 1
                or type(classified.get('facts')) is not list):
            raise ValueError('missing cumulative classified facts')
        for fact in classified['facts']:
            if (type(fact) is not dict or fact.get('category') not in {'coverage','scope','control','unavailable'}
                    or type(fact.get('reason')) is not str):
                raise ValueError('invalid classified fact')
            if fact not in self.facts:
                self.facts.append(fact)
        if row['kind'] == 'game_event':
            hook, owner = row.get('hook'), row.get('owner')
            if (type(row.get('event_code')) is not int or row['event_code'] not in (3,0x8000,0x8001,0x8002,0x8003)
                    or any(type(row.get(k)) is not int for k in ('hwnd','event_tick_ms','object_id','child_id','thread_id'))
                    or type(hook) is not dict or type(owner) is not dict
                    or hook.get('pid') != owner.get('pid') or type(hook.get('pid')) is not int
                    or not 0 < hook['pid'] < 2**32 or hook.get('tid') != 0 or hook.get('flags') != 0
                    or type(hook.get('low')) is not int or type(hook.get('high')) is not int
                    or not hook['low'] <= row['event_code'] <= hook['high']):
                raise ValueError('unattributed/malformed filtered event; no negative certificate')
        if row['kind'] == 'game_window_sample' and type(row.get('visible')) is not bool:
            raise ValueError('unreadable current visibility sample')
        if row['kind'] in {'fault','end','desktop_event','game_foreground_sample'}:
            self.facts.append({'category': 'unavailable', 'reason': row['kind']})
        elif row['kind'] == 'game_event' and row.get('event_code') in (3, 0x8002):
            self.facts.append({'category': 'control', 'reason': 'owned show/foreground'})
        elif row['kind'] == 'game_window_sample' and row.get('visible') is True:
            self.facts.append({'category': 'control', 'reason': 'owned visible'})
        elif row['kind'] == 'health':
            self.frame = row
        elif row['kind'] not in {'start','original_owner_binding','owned_armed','owner_terminal','game_event',
                                 'game_window_sample','retirement_drain','hook_cleanup'}:
            raise ValueError('unknown v2 observer row')


def check_frame(view, request):
    if view.get('kind') == 'LOADING_OBSERVATION' or view.get('purpose') == LOADING_PURPOSE or 'loading_phase' in view:
        raise ValueError('loading health is not action authority')
    if request.get('v') in (3,4,5):
        return check_surface_frame(view, request)
    frame = view['frame']
    armed = frame.get('armed')
    if (view['facts'] or frame.get('healthy') is not True or frame.get('pump', {}).get('empty') is not True
            or type(frame.get('counts', {}).get('samples')) is not int or frame['counts']['samples'] < 2
            or type(armed) is not dict or armed.get('request') != request or armed.get('terminal') is not None
            or armed.get('desktop') != frame['scope_desktop']
            or armed['desktop'] == request['owner']['desktop']):
        raise ValueError('observer is not healthy and armed for this held launch')
    hooks = armed.get('hooks', [])
    expected = {(lo, hi, 0 if lo == 0x20 else request['owner']['pid'], 0, 0) for lo, hi in HOOKS}
    if (len(hooks) != 3 or len({h.get('handle') for h in hooks}) != 3
            or any(any(type(h.get(k)) is not int for k in ('handle','low','high','pid','tid','flags'))
                   or h['handle'] <= 0 for h in hooks)
            or {(h.get('low'),h.get('high'),h.get('pid'),h.get('tid'),h.get('flags')) for h in hooks} != expected):
        raise ValueError('actual process-filtered hook registrations differ')


class Association:
    """One canonical create call owns arming and one release; no recovery resume API."""
    def __init__(self, run, profile, preparation):
        self.run = bootstrap._plain(Path(run), directory=True)
        self.selected = read_selection(self.run)
        domain = preparation.domain
        if self.selected != selection_for(profile, domain, preparation.binding, revision=self.selected['v'],
                                           recording_policy=self.selected.get('recording_policy'),
                                           readiness_policy=self.selected.get('readiness_policy',UNSELECTED),
                                           cadence_policy=self.selected.get('cadence_policy',UNSELECTED),
                                           business_policy=self.selected.get('business_policy',UNSELECTED),
                                           creation_policy=self.selected.get('creation_policy',UNSELECTED),
                                           control_policy=self.selected.get('control_policy',UNSELECTED),
                                           business_scope_policy=self.selected.get('business_scope_policy',UNSELECTED),
                                           game_hiding_policy=self.selected.get('game_hiding',{}).get('policy',UNSELECTED)):
            raise ValueError('observation selection differs from original owned preparation')
        self.channel = identity(bootstrap._read_json(self.run / 'observer-channel.json'))
        self.reader = Reader(self.run, self.channel, self.selected)
        self.preparation = preparation
        if 'game_hiding' in self.selected:
            preparation.bind_rendering_association(self)

    def ready_view(self, deadline, guard=None):
        purpose = CREATION_PURPOSE if isolated_creation_policy(self.selected) else None
        return (self.reader.wait_ready(deadline,guard=guard,purpose=purpose) if self.reader.continuous_enabled
                else self.reader.read())

    def start_guard(self, api):
        self.retain_eligibility(api)
        if any((self.run/name).exists() for name in ('owned-arm.json','interval-stop.json','interval-result.json')):
            raise ValueError('observer stopped or already armed before original creation')
        held_identity(api,self.channel_handle,self.channel)
        if (api.session() != self.channel['session'] or time.monotonic() >= self.creation_deadline
                or any(ntpath.basename(name).casefold() == 'ck3.exe' for _,name in api.processes())):
            raise ValueError('original creation eligibility/deadline changed while waiting')

    def start(self, api, record):
        if self.selected['v'] == 5:
            self.creation_deadline = time.monotonic() + 10
        self.retain_eligibility(api)
        if any((self.run/name).exists() for name in ('owned-arm.json','interval-stop.json','interval-result.json')):
            raise ValueError('observation channel stopped or already armed; no replay')
        self.channel_handle = api.open_process(self.channel['pid'])
        held_identity(api, self.channel_handle, self.channel)
        if api.session() != self.channel['session']:
            raise ValueError('observer belongs to another session')
        if any(ntpath.basename(name).casefold() == 'ck3.exe' for _,name in api.processes()):
            raise ValueError('CK3 already present; no held creation')
        while True:
            view = self.ready_view(getattr(self,'creation_deadline',None),lambda:self.start_guard(api))
            if accepted_prefix(self.selected) and not self.reader.continuous_enabled:
                self.retain_eligibility(api)
                held_identity(api, self.channel_handle, self.channel)
                if (api.session() != self.channel['session'] or time.monotonic() >= self.creation_deadline
                        or any(ntpath.basename(name).casefold() == 'ck3.exe' for _,name in api.processes())):
                    raise ValueError('original creation eligibility expired/changed during prefix synchronization')
            if (view['facts'] and not isolated_creation_policy(self.selected)) or view['frame'].get('armed') is not None:
                raise ValueError('observer has faults or a prior owner; no creation')
            self.scope = view['scope_desktop']
            if api.input_desktop_name() != self.scope:
                raise ValueError('observer/current desktop differs before creation')
            try:
                if self.selected['v'] in (3,4,5):
                    (check_preparation_start if self.selected['v'] == 5 else check_surface_start)(view)
            except ObservationNotReady:
                if self.selected['v']!=5 or not isolated_creation_policy(self.selected):raise
                # Only a new fully checked cut may recover, before the first durable claim.
                self.start_guard(api)
                continue
            break
        if self.selected['v']==5 and time.monotonic()>=self.creation_deadline:
            raise ValueError('original creation deadline exhausted after final preparation cut')
        record['owned_observation'] = {'v': self.selected['v'], 'revision': self.selected['revision'], 'run': str(self.run),
                                      'state': 'CREATE_CLAIMED',
                                      'limits': dict(SURFACE_LIMITS if self.selected['v'] in (3,4,5) else LIMITS)}

    def precreate(self, api, record, desktop, save):
        """Called by Native after desktop/argv preparation, before its first Game effect."""
        if self.selected['v'] != 5 or hasattr(self, 'precreate_request'):
            raise ValueError('pre-create frontier unsupported or consumed; no retry')
        def guard():
            self.retain_eligibility(api)
            if any((self.run/name).exists() for name in ('interval-stop.json','interval-result.json','owned-arm.json')):
                raise ValueError('observer stopped/armed before creation')
            if (read_selection(self.run) != self.selected
                    or bootstrap._read_json(self.run/'observer-channel.json') != self.channel
                    or api.input_desktop_name() != self.scope or api.session() != self.channel['session']
                    or api.object_name(desktop) != record['desktop']):
                raise ValueError('pre-create original selection/channel/session/desktop changed')
            held_identity(api,self.channel_handle,self.channel)
            api.non_input(desktop)
            if any(ntpath.basename(name).casefold() == 'ck3.exe' for _,name in api.processes()):
                raise ValueError('Game appeared before original creation')
            self.preparation.domain.verify()
            if time.monotonic() >= self.creation_deadline:
                raise ValueError('original creation/arm budget expired')
        guard()
        view = self.ready_view(self.creation_deadline,guard)
        if accepted_prefix(self.selected) and not self.reader.continuous_enabled:
            guard()
        check_preparation_start(view)
        intent = {'v':5,'selection':self.selected,'channel':self.channel,
                  'source':{k:view['source'][k] for k in ('identity','generation')},
                  'desktop':record['desktop'],'deadline_monotonic':self.creation_deadline,'requested_utc':utc()}
        surface_write_once(self.run/'precreate-intent.json',intent)
        self.precreate_request = request_boundary(self.run,'frontier',view)
        while True:
            guard()
            view = self.ready_view(self.creation_deadline,guard)
            if accepted_prefix(self.selected) and not self.reader.continuous_enabled:
                guard()
            check_preparation_start(view)
            if frontier_ready(view):
                break
            if time.monotonic() >= self.creation_deadline:
                raise ValueError('original frontier acknowledgement deadline expired')
            time.sleep(.02)
        record['owned_observation']['precreate'] = {
            'source':view['source'],'boundary':view['boundaries']['frontier'],
            'sample':view['frontier_sample'],'deadline_monotonic':self.creation_deadline}
        save()
        guard()
        view = self.ready_view(self.creation_deadline,guard)
        if accepted_prefix(self.selected) and not self.reader.continuous_enabled:
            guard()
        check_surface_start(view)
        if time.monotonic() >= self.creation_deadline:
            raise ValueError('original deadline expired immediately before Game effect')
        self.precreate_completed = True

    def retain_eligibility(self, api):
        if self.selected['v'] not in (4,5):
            return
        if not hasattr(self, 'eligibility'):
            context = live_eligibility(self.run,self.selected)
            context.__enter__()
            self.eligibility = context
            def release_lease(_):
                context.__exit__(None,None,None)
                return 1
            api.own(0,release_lease)  # Normal Native.dispose releases the lease even on failed creation.
        assert_open(self.run,self.selected)

    def arm(self, api, handle, record, desktop, save):
        self.retain_eligibility(api)
        proof = record['owned_observation']
        proof['state'] = 'HELD'
        save()
        if self.selected['v'] == 5 and not getattr(self, 'precreate_completed', False):
            raise ValueError('creation bypassed acknowledged pre-effect frontier; held owner UNKNOWN')
        self.request = {'v': self.selected['v'], 'selection': self.selected, 'channel': self.channel,
                        'owner': {k: record[k] for k in OWNER}, 'claimed_utc': utc()}
        (surface_write_once if self.selected['v'] in (4,5) else write_once)(self.run / 'owned-arm.json', self.request)
        deadline = self.creation_deadline if self.selected['v'] == 5 else time.monotonic() + 10
        while True:
            self.guard(api, handle, record, desktop)
            view = self.ready_view(deadline,lambda:self.guard(api,handle,record,desktop))
            if accepted_prefix(self.selected) and not self.reader.continuous_enabled:
                self.guard(api, handle, record, desktop)
            if time.monotonic() >= deadline:
                raise ValueError('original arm interval expired; held owner retained')
            if view['facts'] and not isolated_creation_policy(self.selected):
                raise ValueError('sticky observer fault before release')
            if view['frame'].get('armed'):
                check_frame(view, self.request)
                break
            if time.monotonic() >= deadline:
                raise ValueError('original arm interval expired; held owner retained')
            time.sleep(.05)
        proof.update(state='ARMED', armed_source=view['source'], armed_at_utc=utc())
        self.deadline = deadline
        save()

    def guard(self, api, handle, record, desktop):
        if self.selected['v'] in (4,5):
            assert_open(self.run,self.selected)
        if (self.run/'interval-stop.json').exists() or (self.run/'interval-result.json').exists():
            raise ValueError('observer ended/stopped before release')
        if read_selection(self.run) != self.selected:
            raise ValueError('original observation selection changed')
        if bootstrap._read_json(self.run/'observer-channel.json') != self.channel:
            raise ValueError('observer channel association changed')
        if hasattr(self, 'request') and bootstrap._read_json(self.run/'owned-arm.json') != self.request:
            raise ValueError('original arm request changed')
        held_identity(api, self.channel_handle, self.channel)
        held_identity(api, handle, record)
        api.non_input(desktop)
        active = api.input_desktop_name()
        if hasattr(self, 'scope') and active != self.scope:
            raise ValueError('input desktop changed before release')
        self.scope = active
        if any(pid != record['pid'] and ntpath.basename(name).casefold() == 'ck3.exe' for pid,name in api.processes()):
            raise ValueError('foreign CK3 appeared before release')
        self.preparation.verify_owner(record)

    def release(self, api, handle, thread, record, desktop, save):
        proof = record['owned_observation']
        if proof['state'] != 'ARMED' or 'release_claimed_at_utc' in proof:
            raise ValueError('release is consumed or uncertain; never replay')
        def guard():
            self.guard(api, handle, record, desktop)
            if isolated_creation_policy(self.selected) and (api.thread_binding(thread) != (record['tid'],record['pid'])
                    or not api.running(thread)):
                raise ValueError('original returned primary thread identity/liveness changed; no release')
        self.retain_eligibility(api)
        guard()
        view = self.ready_view(self.deadline,guard)
        if accepted_prefix(self.selected) and not self.reader.continuous_enabled:
            guard()
            if time.monotonic() >= self.deadline:
                raise ValueError('original arm interval expired before release claim')
        check_frame(view, self.request)
        if view['scope_desktop'] != self.scope:
            raise ValueError('armed desktop differs from current input scope')
        proof.update(state='RELEASE_CLAIMED', release_claimed_at_utc=utc())
        save()  # A crash from this point cannot authorize another ResumeThread.
        if 'game_hiding' in self.selected:
            self.preparation.handoff_rendering(record,save)
        guard()
        check_frame(self.ready_view(self.deadline,guard), self.request)
        if accepted_prefix(self.selected) and not self.reader.continuous_enabled:
            guard()
        if time.monotonic() >= self.deadline:
            raise ValueError('original arm interval expired before release; claim retained')
        previous = api.resume_primary(thread)
        proof['resume_previous_count'] = previous
        if previous != 1:
            raise ValueError('unexpected ResumeThread previous count; no retry')
        proof.update(state='RELEASED', release_returned_at_utc=utc())
        save()
        if owned_business_policy(self.selected):
            surface_write_once(self.run/'owned-business-release.json', {'v':1,'purpose':BUSINESS_PURPOSE,
                'request':deepcopy(self.request),'release':{key:deepcopy(proof[key]) for key in
                    ('state','release_claimed_at_utc','release_returned_at_utc','resume_previous_count','armed_source')}})


def validate_record(record):
    proof = record.get('owned_observation')
    if proof is None:
        return
    if (type(proof) is not dict or (proof.get('v'), proof.get('revision')) not in ((2, REVISION), (3, SURFACE_REVISION), (4, BASELINE_REVISION), (5, FRONTIER_REVISION))
            or proof.get('state') not in {'CREATE_CLAIMED','HELD','ARMED','RELEASE_CLAIMED','RELEASED','UNKNOWN'}
            or proof.get('limits') != (SURFACE_LIMITS if proof.get('v') in (3,4,5) else LIMITS) or type(proof.get('run')) is not str
            or proof['state'] in {'RELEASE_CLAIMED','RELEASED'} and not proof.get('release_claimed_at_utc')
            or proof['state'] == 'RELEASED' and (type(proof.get('resume_previous_count')) is not int
                                                or proof['resume_previous_count'] != 1)):
        raise ValueError('invalid owned observation record; preserve UNKNOWN, never resume')


def marker_helper(run):
    value = bootstrap._read_json(Path(run) / 'surface-helper.json')
    if (type(value) is not dict or set(value) != {'v','selection','identity','tid','desktop','nonce','windows'}
            or value['v'] != value['selection']['v'] or value['selection'] != read_selection(run)
            or type(value['tid']) is not int or value['tid'] <= 0
            or type(value['nonce']) is not str or not re.fullmatch('[0-9a-f]{32}', value['nonce'])
            or set(value['windows']) != ({'start','frontier','end'} if value['v'] == 5 else {'start','end'})
            or len(set(value['windows'].values())) != len(value['windows'])
            or any(type(h) is not int or h <= 0 for h in value['windows'].values())):
        raise ValueError('invalid immutable surface marker helper')
    identity(value['identity'])
    return value


def request_boundary(run, role, view, *, deadline=None):
    """One durable request per pre-created HWND; never retry an uncertain emission."""
    run = Path(run)
    if role not in ({'start','frontier','end'} if read_selection(run)['v'] == 5 else {'start','end'}):
        raise ValueError('unsupported surface boundary role')
    selected = read_selection(run)
    if preparation_policy(selected):
        require_qualification(view, closing=role=='end' and view.get('kind')=='HISTORICAL_CLOSING_OBSERVATION')
        if view['frame'].get('selection') != selected:
            raise ValueError('qualified view belongs to another immutable selection')
    if continuous_capture(selected):
        if isolated_creation_policy(selected):
            check_operational_cut(view,closing=role=='end')
        else:
            check_admission_cut(view)
    surface = view['frame']['surface']
    request = {'v':selected['v'], 'role':role, 'selection':selected,
               'channel':view['frame']['producer_channel'], 'helper':marker_helper(run),
               'hook':surface['hook'], 'source':{k:view['source'][k] for k in ('identity','generation')},
               'requested_utc':utc(), 'deadline_monotonic':time.monotonic()+10}
    if deadline is not None:
        if not continuous_capture(selected) or type(deadline) not in (int,float) or not 0 < deadline-time.monotonic() <= 10:
            raise ValueError('original boundary deadline unavailable/exhausted')
        request['deadline_monotonic'] = deadline
    if role == 'frontier':
        intent = precreate_intent(run,selected,request['channel'],request['source'])
        if 'start' not in view.get('boundaries', {}) or 'frontier' in view.get('boundaries', {}):
            raise ValueError('pre-create frontier cannot precede start or replay')
        request['deadline_monotonic'] = intent['deadline_monotonic']
    if role == 'end' and 'start' not in view.get('boundaries', {}):
        raise ValueError('end cannot precede acknowledged start')
    if role == 'end' and selected['v'] in (4,5):
        with bootstrap.open_file(run/'surface-live.gate',write=True):
            assert_open(run,selected)
            surface_write_once(run/'surface-closing.json',{'request':request})
            surface_write_once(run/('surface-'+role+'-request.json'),request)
    else:
        surface_write_once(run/('surface-'+role+'-request.json'), request)
    return request


def boundary_receipt(run, role, selected, channel, helper, hook, source):
    request = bootstrap._read_json(Path(run)/('surface-'+role+'-request.json'))
    receipt = bootstrap._read_json(Path(run)/('surface-'+role+'-receipt.json'))
    if owned_control_policy(selected) and (hook != request['hook'] or source != request['source']):
        binding = bootstrap._read_json(Path(run)/'control-binding.json')
        anchor = binding['audit_anchor']
        if (binding['selection'] != selected or binding['channel'] != channel
                or anchor['hook'] != hook or anchor['source'] != source
                or binding['marker_hook'] != request['hook'] or binding['source'] != request['source']):
            raise ValueError('audit marker has no exact independent control request binding')
        hook,source = request['hook'],request['source']
    if (set(request) != {'v','role','selection','channel','helper','hook','source','requested_utc','deadline_monotonic'}
            or request['v'] != selected['v'] or request['role'] != role or request['selection'] != selected
            or request['channel'] != channel or request['helper'] != helper
            or request['hook'] != hook or request['source'] != source
            or type(request['deadline_monotonic']) not in (int,float)
            or set(receipt) != {'request','hwnd','tid','identity','destroy_returned','returned_utc','returned_monotonic'}
            or receipt['request'] != request or receipt['hwnd'] != helper['windows'][role]
            or receipt['tid'] != helper['tid'] or receipt['identity'] != helper['identity']
            or receipt['destroy_returned'] is not True
            or type(receipt['returned_monotonic']) not in (int,float)
            or receipt['returned_monotonic'] > request['deadline_monotonic']):
        raise ValueError('missing/ambiguous/late actual marker emission receipt')
    if role == 'frontier':
        intent = precreate_intent(run,selected,channel,source)
        if request['deadline_monotonic'] != intent['deadline_monotonic']:
            raise ValueError('frontier renewed original creation budget')
    return receipt


class SurfaceReader(Reader):
    """v3 only: one all-process hook and serialized real marker prefix."""
    VERSION, REVISION = 3, SURFACE_REVISION
    BOUNDARY_ROLES = {'start','end'}
    def __init__(self, run, channel, selected):
        super().__init__(run, channel, selected)
        self.setup = None
        self.ordinal = 0
        self.raw_events = {}
        self.boundaries = {}
        self.baseline = False
        self.closed_facts = None
        self.end_offset = None
        self.lifetimes = {}
        self.last_event = None
        self.synced_boundaries = set()
        self.boundary_successors = {}
        self.boundary_receipts = {}

    def after_sync(self):
        for role, value in self.boundaries.items():
            receipt = boundary_receipt(self.run, role, self.selection, self.channel,
                self.setup['helper'], self.setup['hook'], value['source'])
            if receipt != self.boundary_receipts[role]:
                raise ValueError('original boundary receipt changed across synchronization')
            if role in self.synced_boundaries:
                continue
            deadline = receipt['request']['deadline_monotonic']
            # A following row proves record() returned from its producer barrier in time.
            if (time.monotonic() >= deadline
                    and self.boundary_successors.get(role, float('inf')) >= deadline):
                raise ValueError('original boundary deadline has no synchronized timely handoff')
        self.synced_boundaries.update(self.boundaries)

    def read(self, *, now=None):
        view = super().read(now=now)
        for value in self.boundaries.values():
            if value['source'] != {k:view['source'][k] for k in ('identity','generation')}:
                raise ValueError('surface boundary belongs to another source generation')
        view.update(limits=dict(SURFACE_LIMITS), boundaries=deepcopy(self.boundaries),
                    baseline=self.baseline, surface_setup=deepcopy(self.setup))
        return view

    def consume_header(self, row):
        if (row.get('collector_v') != self.VERSION or row.get('revision') != self.REVISION
                or row.get('selection') != self.selection or row.get('producer_channel') != self.channel
                or type(row.get('sequence')) is not int or row['sequence'] != self.sequence+1
                or type(row.get('scope_desktop')) is not str):
            raise ValueError('surface stream producer/sequence/revision mismatch')
        self.sequence = row['sequence']
        if self.prefix_sync:
            moment = row.get('monotonic')
            if type(moment) not in (int,float) or not 0 <= moment < float('inf'):
                raise ValueError('prefix row lacks finite producer monotonic time')
            for role, boundary in self.boundaries.items():
                if self.sequence == boundary['sequence']+1:
                    self.boundary_successors[role] = moment
        if self.scope is not None and row['scope_desktop'] != self.scope:
            raise ValueError('surface stream desktop changed')
        self.scope = row['scope_desktop']
        classified = row.get('classified')
        if type(classified) is not dict or classified.get('v') != 1 or type(classified.get('facts')) is not list:
            raise ValueError('surface stream lacks cumulative facts')
        for fact in classified['facts']:
            if type(fact) is not dict or fact.get('category') not in {'coverage','scope','control','unavailable'}:
                raise ValueError('invalid surface fact')
            if fact not in self.facts:
                self.facts.append(deepcopy(fact))

    def consume(self, row):
        self.consume_header(row)
        kind = row['kind']
        if kind == 'surface_setup':
            if self.setup is not None or row['helper'] != marker_helper(self.run):
                raise ValueError('surface helper/setup replaced')
            hook = row['hook']
            if (tuple(hook[k] for k in ('low','high','pid','tid','flags')) != SURFACE_HOOK
                    or type(hook.get('handle')) is not int or hook['handle'] <= 0
                    or row['helper']['desktop'] != self.scope):
                raise ValueError('surface hook/helper desktop/filter mismatch')
            self.setup = {'helper':row['helper'], 'hook':hook}
        elif kind == 'surface_event':
            if self.setup is None or row['hook'] != self.setup['hook']:
                raise ValueError('surface callback from wrong hook')
            if (row.get('ordinal') != self.ordinal+1 or row.get('callback_depth') != 1
                    or any(type(row.get(k)) is not int for k in
                           ('event_code','hwnd','object_id','child_id','thread_id','event_tick_ms'))
                    or not SURFACE_HOOK[0] <= row['event_code'] <= SURFACE_HOOK[1]):
                raise ValueError('surface callback loss/reentrancy/raw attribution ambiguity')
            self.ordinal = row['ordinal']
            self.last_event = row
            if row['event_code'] in (0x8000,0x8001) and row['object_id'] == 0 and row['child_id'] == 0:
                self.lifetimes.pop(row['hwnd'],None)
            if row['event_code'] == 0x20:
                self.facts.append({'category':'scope','reason':'desktop excursion'})
            if row['event_code'] == 0x8001 and row['object_id'] == 0 and row['child_id'] == 0:
                self.raw_events[self.ordinal] = deepcopy(row)
        elif kind == 'surface_lifetime':
            life = row.get('lifetime')
            if (type(life) is not dict or type(life.get('hwnd')) is not int
                    or life.get('origin') not in {'baseline','create','current'}
                    or life['origin'] == 'baseline' and self.baseline
                    or life['origin'] == 'create' and (not self.last_event
                        or self.last_event['event_code'] != 0x8000 or self.last_event['hwnd'] != life['hwnd']
                        or self.last_event['thread_id'] != life.get('tid'))):
                raise ValueError('surface lifetime has no baseline/create provenance')
            self.lifetimes[life['hwnd']] = deepcopy(life)
        elif kind == 'surface_classification':
            if row.get('ordinal') != self.ordinal or row.get('verdict') not in {'GAME','ALLOWED','UNRESOLVED'}:
                raise ValueError('surface classification is not adjacent to its raw event')
            if row['verdict'] == 'ALLOWED':
                life = row.get('lifetime')
                if (type(life) is not dict or life.get('origin') not in {'baseline','create'}
                        or life.get('affirmation') != 'SYSTEM_SHELL_SURFACE'
                        or life.get('class') not in {'Shell_TrayWnd','Shell_SecondaryTrayWnd','Progman','WorkerW'}
                        or type(life.get('identity')) is not dict or not life.get('native_verified')
                        or not life.get('token') or self.lifetimes.get(row.get('hwnd')) != life):
                    raise ValueError('permitted UI has no affirmative lifetime evidence')
                identity(life['identity'])
            else:
                self.facts.append(self.classification_fact(row))
        elif kind == 'surface_baseline':
            if row.get('complete') is not True or self.baseline:
                raise ValueError('surface baseline incomplete/replaced')
            self.baseline = True
        elif kind == 'surface_boundary':
            role, ordinal = row.get('role'), row.get('ordinal')
            if role not in self.BOUNDARY_ROLES or role in self.boundaries or self.setup is None or not self.baseline:
                raise ValueError('surface boundary missing baseline/replayed/invalid')
            raw = self.raw_events.get(ordinal)
            helper, hook = self.setup['helper'], self.setup['hook']
            if (not raw or raw['hwnd'] != helper['windows'][role] or raw['thread_id'] != helper['tid']
                    or row.get('hook') != hook or role == 'end' and 'start' not in self.boundaries):
                raise ValueError('surface boundary is not the bound helper destroy event')
            receipt = boundary_receipt(self.run,role,self.selection,self.channel,helper,hook,row['source'])
            if self.prefix_sync:
                self.boundary_receipts[role] = deepcopy(receipt)
            self.boundaries[role] = {'ordinal':ordinal, 'source':row['source'], 'sequence':self.sequence}
            if role == 'end':
                self.closed_facts = deepcopy(self.facts)
        elif kind == 'health':
            self.frame = row
        elif kind in {'fault','desktop_event'}:
            self.facts.append({'category':'unavailable','reason':kind})
        elif kind == 'end':
            self.facts.append({'category':'unavailable','reason':'observer ended'})
        elif kind not in {'start','owned_armed','owner_terminal','hook_cleanup','retirement_drain',
                          'surface_baseline_window'}:
            raise ValueError('unknown surface stream row')

    def after_row(self):
        if self.closed_facts is not None and self.end_offset is None:
            self.end_offset = self.offset

    def finish(self):
        # This is a historical closed prefix, never a new live-admission frame.
        stale = None
        try:
            self.read()
        except ValueError as error:
            if str(error) != 'observer completed sample is stale/future':
                raise
            stale = repr(error)
        if (self.closed_facts is None or self.end_offset is None or self.closed_facts
                or set(self.boundaries) != self.BOUNDARY_ROLES or not self.baseline):
            raise ValueError('surface finite prefix INCOMPLETE or contains exposure')
        for boundary in self.boundaries.values():
            if boundary['source'] != self.source:
                raise ValueError('closed surface prefix source generation differs')
        return {'status':'QUALIFIED_FINITE_SURFACE_PREFIX','through_offset':self.end_offset,
                'source':deepcopy(self.source),'boundaries':deepcopy(self.boundaries),
                'current_frame_refusal':stale,'full_hidden_acceptance':False}


def check_surface_start(view):
    if view.get('purpose') not in (None,CREATION_PURPOSE):
        raise ValueError('business evidence cannot authorize strict hidden/start predicates')
    check_preparation_start(view)
    if view['frame'].get('collector_v') == 5:
        check_frontier(view)


def check_preparation_start(view):
    isolated = isolated_creation_policy(view['frame'].get('selection',{}))
    if isolated:
        check_operational_cut(view)
    elif continuous_capture(view['frame'].get('selection',{})):
        check_admission_cut(view)
    if preparation_policy(view['frame'].get('selection',{})):
        require_qualification(view)
    if view['frame'].get('collector_v') == 5 and view['frame'].get('counts',{}).get('samples',0) < 2:
        raise ValueError('two completed current frames required before v5 eligibility')
    if view['frame'].get('collector_v') in (4,5):
        if view.get('closing') != 'OPEN' or 'end' in view.get('boundaries',{}):
            raise ValueError('observation closing/closed; no fresh eligibility')
    if (not view.get('baseline') or 'start' not in view.get('boundaries', {})
            or not isolated and (view['facts'] or view['frame'].get('healthy') is not True)):
        raise ValueError('surface start/baseline not qualified before creation')
    if view.get('surface_setup') is None:
        raise ValueError('surface helper/hook setup missing')


def check_surface_frame(view, request):
    check_surface_start(view)
    frame, setup = view['frame'], view['surface_setup']
    armed = frame.get('armed')
    if (type(armed) is not dict or armed.get('request') != request or armed.get('terminal') is not None
            or armed.get('desktop') != frame['scope_desktop']
            or frame['scope_desktop'] == request['owner']['desktop']
            or not owned_business_policy(request['selection']) and armed.get('hooks') != [setup['hook']]
            or frame.get('counts',{}).get('samples',0) < 2
            or frame.get('pump',{}).get('empty') is not True):
        raise ValueError('surface observer is not freshly armed for original held owner')
    if owned_business_policy(request['selection']):
        business_registration(armed,request,setup,{key:view['source'][key] for key in ('identity','generation')})


def closing_state(run, selected):
    """An immutable close latch survives missing/failed emission and blocks fresh work."""
    run = Path(run)
    paths = [run/name for name in ('surface-closing.json','surface-end-request.json',
                                   'surface-end-claim.json','surface-end-receipt.json')]
    for path in paths:
        try:path.lstat()  # One non-following lookup also detects dangling close latches.
        except FileNotFoundError:continue
        break
    else:
        return 'OPEN'
    latch = bootstrap._read_json(paths[0])
    request = bootstrap._read_json(paths[1]) if paths[1].exists() else latch.get('request')
    if (latch != {'request':request} or request.get('v') != selected['v'] or request.get('role') != 'end'
            or request.get('selection') != selected or request.get('helper') != marker_helper(run)
            or request.get('channel') != bootstrap._read_json(run/'observer-channel.json')
            or set(request) != {'v','role','selection','channel','helper','hook','source','requested_utc','deadline_monotonic'}):
        raise ValueError('closing record is malformed/foreign/unavailable; never fresh eligibility')
    return 'CLOSING'


def assert_open(run, selected):
    if closing_state(run,selected) != 'OPEN':
        raise ValueError('observation closing/closed; fresh work permanently consumed')


@contextmanager
def live_eligibility(run, selected):
    """Existing sharing lease serializes a real effect against end publication."""
    with bootstrap.open_file(Path(run)/'surface-live.gate') as stream:
        if bootstrap._json(stream.read()) != {'selection':selected}:
            raise ValueError('original observation eligibility gate changed')
        assert_open(run,selected)
        path=Path(run)/'capture-only-recovery.json'
        if capture_continuity(selected) and (path.exists() or path.is_symlink()):
            channel=bootstrap._read_json(Path(run)/'observer-channel.json')
            owner=validate_arm(bootstrap._read_json(Path(run)/'owned-arm.json'),selected,channel)['owner']
            capture_recovery_intent(run,selected,channel,owner)
            raise ValueError('capture-only recovery has no new-effect authority')
        yield


def canonical_baseline_gate(api, selected):
    """Normal executable/predecessor lock plus a complete Native no-Game snapshot."""
    import cli, cold_start
    profile = json.loads(selected['binding']['profile'])
    exe = cold_start.executable(profile['cold_start']['exe'])
    path = cold_start.record_path(cli.SESSIONS,exe)
    lease = cli._profile_lock(path.stem)
    lease.__enter__()
    try:
        _, previous = cold_start._latest(path,exe)
        if previous:
            if not (cold_start._terminal(previous) or previous.get('phase') == 'PROCESS_ABSENT'):
                raise ValueError('canonical predecessor is not terminal/absent')
            if previous.get('cleanup_pending') or previous.get('cleanup_errors'):
                raise ValueError('canonical predecessor cleanup unresolved')
            if previous.get('bootstrap_owner'):
                owner_path = Path(previous['bootstrap_owner'])
                if owner_path.parent != cli.SESSIONS or not re.fullmatch('cold-bootstrap-user-[0-9a-f]{64}.json',owner_path.name):
                    raise ValueError('canonical predecessor owner reference differs')
                reference = bootstrap._read_json(owner_path)
                restored = bootstrap.Continue(cli.SESSIONS,reference['user_dir'],exe)
                if restored.owner_path != owner_path:
                    raise ValueError('canonical predecessor owner reference changed')
                restored.verify_owner(previous,historical=True)
                if restored.transaction['phase'] != 'RESTORED':
                    raise ValueError('canonical predecessor restoration not complete')
        games = [pid for pid,name in api.processes() if ntpath.basename(name).casefold() == 'ck3.exe']
        if games:
            raise ValueError('existing Game prevents a pre-Game window baseline')
        return lease, {'exe':exe,'canonical_lock':path.stem,'predecessor':None if not previous else
                       {'desktop':previous['desktop'],'phase':previous['phase']},
                       'query_complete':True,'CK3_count':0,'session':api.session(),'captured_utc':utc()}
    except BaseException:
        lease.__exit__(*__import__('sys').exc_info())
        raise


class BaselineReader(SurfaceReader):
    VERSION, REVISION = 4, BASELINE_REVISION

    def __init__(self, run, channel, selected):
        super().__init__(run,channel,selected)
        self.gate = None
        self.pending_exposures = {}
        self.close_seen = False
        self.ui_threads = {}
        self.ui_thread_ids = set()
        self.proof_source = None
        self.proof_serial = 0

    @staticmethod
    def window_descriptor(value):
        if (type(value) is not dict or set(value) != {'hwnd','pid','tid','class'}
                or any(type(value.get(key)) is not int or not 0 < value[key] < limit
                       for key,limit in (('hwnd',2**64),('pid',2**32),('tid',2**32)))
                or type(value['class']) is not str or not value['class']):
            raise ValueError('invalid exact UI window descriptor')
        return value

    def ui_certificate(self, certificate, row):
        if (self.baseline or 'start' in self.boundaries or self.gate is None
                or type(certificate) is not dict or set(certificate) != {'affirmation','thread','identity','window',
                    'gate','source','channel','ordinal','retained','token'}
                or certificate.get('affirmation') != 'PRE_GAME_UI_THREAD'
                or certificate.get('gate') != self.gate or certificate.get('source') != self.proof_source
                or certificate.get('source') != row.get('source') or certificate.get('channel') != self.channel
                or type(self.proof_source) is not dict or type(self.proof_source.get('generation')) is not str
                or type(certificate.get('ordinal')) is not int or not 0 <= certificate['ordinal'] <= self.ordinal):
            raise ValueError('UI thread certificate is not immutable pre-Game/source/channel evidence')
        actual = identity(certificate['identity'])
        descriptor = self.window_descriptor(certificate['window'])
        thread,retained = certificate['thread'],certificate['retained']
        game = json.loads(self.selection['binding']['profile'])['cold_start']['exe']
        if (type(thread) is not dict or set(thread) != {'tid','pid'}
                or type(thread['tid']) is not int or not 0 < thread['tid'] < 2**32
                or type(thread['pid']) is not int or thread['pid'] != actual['pid']
                or descriptor['pid'] != actual['pid'] or descriptor['tid'] != thread['tid']
                or type(retained) is not dict or set(retained) != {'thread','process'}
                or any(type(handle) is not int or not 0 < handle < 2**64 for handle in retained.values())
                or retained['thread'] == retained['process']
                or actual['pid'] in {5588,self.channel['pid'],self.setup['helper']['identity']['pid']}
                or actual['session'] != self.channel['session'] or ntpath.normcase(actual['exe']) == ntpath.normcase(game)
                or certificate['token'] != self.proof_source['generation']+':ui:'+str(thread['tid'])
                or certificate['token'] in self.ui_threads or thread['tid'] in self.ui_thread_ids):
            raise ValueError('UI thread certificate has no exact original process/thread/window relation')
        self.ui_threads[certificate['token']] = deepcopy(certificate)
        self.ui_thread_ids.add(thread['tid'])

    def certified_window(self, token, descriptor, actual):
        certificate = self.ui_threads.get(token)
        if (certificate is None or certificate['identity'] != actual
                or certificate['thread'] != {'tid':descriptor['tid'],'pid':descriptor['pid']}):
            raise ValueError('window has no matching retained pre-Game UI-thread certificate')
        return certificate

    def read(self, *, now=None):
        view = super().read(now=now)
        state = closing_state(self.run,self.selection)
        if self.close_seen and state == 'OPEN':
            raise ValueError('consumed observation close disappeared')
        if state != 'OPEN':
            self.close_seen = True
        view['closing'] = 'CLOSED' if 'end' in self.boundaries else state
        view['baseline_gate'] = deepcopy(self.gate)
        if self.pending_exposures:
            view['facts'].append({'category':'coverage','reason':'raw exposure classification still pending'})
        return view

    def consume(self, row):
        kind = row.get('kind')
        if kind not in {'baseline_gate','surface_classification','surface_closing','surface_baseline',
                        'surface_ui_thread','surface_optional_capture'}:
            super().consume(row)
            if kind == 'surface_setup':
                self.proof_source = deepcopy(row.get('source'))
            if kind == 'surface_lifetime' and 'ui_thread' in row['lifetime']:
                life = row['lifetime']
                descriptor = self.window_descriptor({key:life[key] for key in ('hwnd','pid','tid','class')})
                self.certified_window(life['ui_thread'],descriptor,identity(life['identity']))
            if (kind == 'surface_event' and row['event_code'] in {3,0x17,0x8002,0x8005,0x800B,0x800F,0x8018,0x8027}
                    and not (self.VERSION == 5 and cursor_telemetry(row))):
                self.pending_exposures[row['ordinal']] = {key:row[key] for key in
                    ('ordinal','event_code','hwnd','object_id','child_id','thread_id','event_tick_ms')}
            if kind == 'surface_boundary' and row.get('role') == 'end' and self.pending_exposures:
                self.closed_facts.append({'category':'coverage','reason':'unresolved raw exposure before end'})
            return
        self.consume_header(row)
        if kind == 'surface_ui_thread':
            self.ui_certificate(row.get('certificate'),row)
        elif kind == 'surface_optional_capture':
            if (type(row.get('hwnd')) is not int or row['hwnd'] <= 0 or type(row.get('error')) is not str
                    or row.get('source') != self.proof_source or self.baseline):
                raise ValueError('invalid optional pre-Game capture record')
            self.lifetimes.pop(row['hwnd'],None)
        elif kind == 'baseline_gate':
            gate = row.get('gate')
            if (self.gate is not None or type(gate) is not dict or gate.get('CK3_count') != 0
                    or gate.get('query_complete') is not True or not gate.get('canonical_lock')
                    or gate.get('session') != self.channel['session']):
                raise ValueError('no actual canonical pre-Game gate')
            self.gate = gate
        elif kind == 'surface_closing':
            self.close_seen = True
        elif kind == 'surface_baseline':
            if self.baseline or self.gate is None or row.get('complete') is not True or self.pending_exposures:
                raise ValueError('baseline sealed before foreground/history/gate were accounted')
            self.baseline = True
        else:
            life, verdict = row.get('lifetime'), row.get('verdict')
            ordinal = row.get('ordinal')
            if type(ordinal) is not int or not 0 <= ordinal <= self.ordinal:
                raise ValueError('classification has no exact raw/sample ordinal')
            pending = self.pending_exposures.get(ordinal)
            event = row.get('event')
            if event is not None and (event != pending or event.get('hwnd') != row.get('hwnd')):
                raise ValueError('classification does not refer to its exact pending raw event/thread')
            if verdict not in {'ALLOWED','GAME','UNRESOLVED'}:
                raise ValueError('invalid baseline classification')
            if verdict == 'ALLOWED':
                if type(life) is not dict:
                    raise ValueError('allowed window has no exact proof')
                descriptor = self.window_descriptor({key:life.get(key) for key in ('hwnd','pid','tid','class')})
                actual = identity(life.get('identity'))
                if (descriptor['hwnd'] != row.get('hwnd') or life.get('gate') != self.gate
                        or life.get('source') != row.get('source') or life.get('source') != self.proof_source
                        or not life.get('token') or descriptor['pid'] != actual['pid']
                        or event is not None and descriptor['tid'] != event['thread_id']
                        or 'current' in row and row['current'] != descriptor):
                    raise ValueError('allowed exact window/source/raw thread relation differs')
                if life.get('affirmation') == 'PRE_GAME_WINDOW_LIFETIME':
                    if life.get('origin') != 'baseline' or self.lifetimes.get(row['hwnd']) != life:
                        raise ValueError('allowed window has no exact pre-Game lifetime provenance')
                    if 'ui_thread' in life:
                        self.certified_window(life['ui_thread'],descriptor,actual)
                elif life.get('affirmation') == 'PRE_GAME_UI_THREAD_WINDOW':
                    certificate = self.certified_window(life.get('certificate'),descriptor,actual)
                    if (not self.baseline or 'event' not in row or life.get('channel') != self.channel
                            or life.get('ordinal') != ordinal or life.get('event') != event
                            or life.get('origin') != ('event' if event else 'sample')
                            or life.get('before') != descriptor or life.get('after') != descriptor
                            or life.get('verification') != {'thread_binding':[descriptor['tid'],descriptor['pid']],
                                'process_binding':[actual['pid'],actual['session']],
                                'created_filetime':actual['created_filetime'],'retained':certificate['retained']}
                            or life['token'] != self.proof_source['generation']+':verified:'+str(self.proof_serial+1)):
                        raise ValueError('new window/event lacks fresh exact retained-object verification')
                    self.proof_serial += 1
                else:
                    raise ValueError('unknown positive UI proof kind')
            else:
                self.lifetimes.pop(row.get('hwnd'),None)
                self.facts.append(self.classification_fact(row))
            if (pending is not None and (event == pending or 'event' not in row
                    and pending['hwnd'] == row.get('hwnd')
                    and (verdict != 'ALLOWED' or life['tid'] == pending['thread_id']))):
                self.pending_exposures.pop(ordinal)



def precreate_intent(run, selected, channel, source):
    value = bootstrap._read_json(Path(run)/'precreate-intent.json')
    if (type(value) is not dict or set(value) != {'v','selection','channel','source','desktop',
            'deadline_monotonic','requested_utc'} or value['v'] != 5 or selected['v'] != 5
            or value['selection'] != selected or value['channel'] != channel or value['source'] != source
            or not re.fullmatch(r'ck3rt_[0-9a-f]{32}',str(value['desktop']))
            or type(value['deadline_monotonic']) not in (int,float)
            or datetime.fromisoformat(value['requested_utc']).tzinfo is None):
        raise ValueError('invalid original pre-create intent/source/budget')
    return value


def frontier_ready(view):
    boundary, sample = view.get('boundaries',{}).get('frontier'), view.get('frontier_sample')
    return (boundary is not None and sample is not None
            and sample['begin_sequence'] > boundary['sequence']
            and sample['end_sequence'] < view['frame']['sequence']
            and sample['frontier_ordinal'] == boundary['ordinal']
            and (view.get('sample_pending') is False or owned_control_policy(view['frame']['selection'])))


def check_frontier(view):
    if not frontier_ready(view):
        raise ValueError('no acknowledged same-hook pre-create frontier and fresh complete census')


class FrontierReader(BaselineReader):
    VERSION, REVISION = 5, FRONTIER_REVISION
    BOUNDARY_ROLES = {'start','frontier','end'}

    def __init__(self, run, channel, selected):
        super().__init__(run,channel,selected)
        self.ambient_unknowns = []
        self.business_enabled = owned_business_policy(selected)
        self.business_registration = None
        self.business_sample_row = self.business_sample_at_health = None
        self.business_release_seen = None
        self.business_fault_rows = []
        self.business_typed_facts = []
        self.business_faults = []
        self.hidden_tags = []
        self.creation_enabled = isolated_creation_policy(selected)
        self.presentation_rows = []
        self.owned_dangers = []
        self.sample_begin = self.sample_complete = None
        self.sample_at_health = None
        self.sample_serial = 0
        self.initialization = None
        self.readiness_phase = None
        self.qualification = None
        self.preparation_passes = []
        self.observer_ended = False

    def consume(self, row):
        kind = row.get('kind')
        if self.business_enabled:
            if kind in {'owned_game_event','owned_business_sample'}:
                self.consume_header(row)
                self.consume_business(row)
                return
            self.consume_business(row)
        if self.preparation_enabled:
            if kind == 'readiness_phase':
                self.consume_header(row)
                if row.get('deadline_monotonic') != self.startup_deadline:
                    raise ValueError('preparation transition changed original deadline')
                phase = row.get('phase')
                if phase == 'PREPARING' and self.readiness_phase is None and self.frame is None:
                    self.readiness_phase = phase
                elif phase == 'QUALIFIED' and self.readiness_phase == 'PREPARING':
                    self.clean_preparation()
                    anchor = row.get('qualified_monotonic')
                    age = (datetime.fromisoformat(row['at_utc'])-datetime.fromisoformat(self.frame['at_utc'])).total_seconds()
                    if (type(anchor) not in (int,float) or not self.frame['monotonic'] <= anchor <= row['monotonic'] < self.startup_deadline
                            or not 0 <= age <= 1 or row.get('frame_sequence') != self.frame['sequence']
                            or row.get('frame_at_utc') != self.frame['at_utc'] or row.get('sample') != self.sample_at_health
                            or row.get('source') != self.proof_source):
                        raise ValueError('qualification lacks the actual fresh completed census/health')
                    self.readiness_phase = phase
                    self.qualification = deepcopy(row)
                else:
                    raise ValueError('preparation qualification repeated/reset/out of order')
                return
            if kind in {'surface_boundary','owned_armed'} and self.qualification is None:
                raise ValueError('preparation cannot authorize a boundary or arm')
            if kind == 'end':
                self.observer_ended = True
        if kind == 'frontier_initialization':
            self.consume_header(row)
            phase = row.get('phase')
            if phase == 'BEGIN' and self.initialization is None:
                if (type(row.get('deadline_monotonic')) not in (int,float)
                        or row['monotonic'] >= row['deadline_monotonic']):
                    raise ValueError('invalid original initialization deadline')
                self.initialization = {'phase':phase,'deadline_monotonic':row['deadline_monotonic']}
            elif (phase == 'SEALED' and self.initialization is not None
                    and self.initialization['phase'] == 'BEGIN' and self.baseline
                    and row.get('deadline_monotonic') == self.initialization['deadline_monotonic']
                    and row['monotonic'] < self.initialization['deadline_monotonic']):
                self.initialization['phase'] = phase
            else:
                raise ValueError('initialization transition repeated/late/out of order')
            return
        if kind == 'health' and self.initialization is not None and self.initialization['phase'] != 'SEALED':
            raise ValueError('initialization cannot publish live eligibility')
        if kind not in {'ambient_show_unknown','frontier_sample_begin','frontier_sample_complete'}:
            super().consume(row)
            if kind == 'health':
                self.sample_at_health = deepcopy(self.sample_complete) if self.sample_begin is None else None
                if self.preparation_enabled and self.qualification is None:
                    started = row.get('current_pass_started_monotonic')
                    duration = (datetime.fromisoformat(row['at_utc'])-
                                datetime.fromisoformat(row['current_pass_started_at_utc'])).total_seconds()
                    if (self.readiness_phase != 'PREPARING' or self.sample_at_health is None
                            or type(started) not in (int,float) or not 0 <= row['monotonic']-started <= 1
                            or not 0 <= duration <= 1
                            or row.get('counts',{}).get('samples') != len(self.preparation_passes)+1
                            or self.preparation_passes and self.sample_at_health['serial'] <= self.preparation_passes[-1]):
                        raise ValueError('preparation health has no distinct actual current pass')
                    self.preparation_passes.append(self.sample_at_health['serial'])
            if kind == 'surface_boundary' and row.get('role') == 'frontier':
                if 'start' not in self.boundaries or self.boundaries['start']['ordinal'] >= row['ordinal']:
                    raise ValueError('frontier does not follow original start')
                if any(item['event']['ordinal'] >= row['ordinal'] for item in self.ambient_unknowns):
                    raise ValueError('unresolved SHOW is not strictly before original frontier')
            return
        self.consume_header(row)
        if row.get('source') != self.proof_source:
            raise ValueError('frontier diagnostic/sample source changed')
        if kind == 'ambient_show_unknown':
            event = row.get('event')
            boundary = self.boundaries.get('frontier')
            # No allowlist: this remains unknown producer evidence until its later causal cut.
            if (type(event) is not dict or event != self.pending_exposures.get(event.get('ordinal'))
                    or event['event_code'] != 0x8002 or event['hwnd'] <= 0 or event['object_id'] != 0 or event['child_id'] != 0
                    or event['hwnd'] in self.setup['helper']['windows'].values()
                    or row.get('current') is not None or row.get('producer') != 'UNKNOWN'
                    or type(row.get('error')) is not str
                    or boundary is not None and event['ordinal'] >= boundary['ordinal']):
                raise ValueError('ambient diagnostic cannot discharge this raw exposure')
            self.ambient_unknowns.append(deepcopy(row))
            self.pending_exposures.pop(event['ordinal'])
        elif kind == 'frontier_sample_begin':
            if self.sample_begin is not None or row.get('serial') != self.sample_serial+1:
                raise ValueError('fresh census began twice or changed serial')
            self.sample_serial += 1
            self.sample_begin = {'serial':self.sample_serial,'begin_sequence':self.sequence,
                                 'frontier_ordinal':row.get('frontier_ordinal')}
        else:
            if (self.sample_begin is None or row.get('serial') != self.sample_begin['serial']
                    or row.get('frontier_ordinal') != self.sample_begin['frontier_ordinal']):
                raise ValueError('census completion has no same-pass visible/foreground start')
            self.sample_complete = {**self.sample_begin,'end_sequence':self.sequence}
            self.sample_begin = None

    def read(self, *, now=None):
        view = super().read(now=now)
        view.update(ambient_unknowns=deepcopy(self.ambient_unknowns),
                    frontier_sample=deepcopy(self.sample_at_health),
                    latest_frontier_sample=deepcopy(self.sample_complete),sample_pending=self.sample_begin is not None)
        if self.preparation_enabled:
            view['readiness_qualification'] = deepcopy(self.qualification)
        if self.continuous_enabled:
            view['capture_ordinal'] = self.ordinal
        if self.ambient_unknowns and 'frontier' not in self.boundaries:
            view['preparation_only'] = True
        return view

    def intact_capture(self):
        self.preparation_binding()
        if (self.capture_failure is not None or self.facts or self.observer_ended
                or self.qualification is None or self.pending_exposures
                or closing_state(self.run,self.selection) != 'OPEN'
                or any((self.run/name).exists() for name in
                    ('interval-stop.json','interval-result.json','abort.json','controller-stop.json'))):
            raise ValueError('capture is not intact/qualified; faults or unresolved history cannot wait')

    def consume_business(self, row):
        kind = row.get('kind')
        for fact in row.get('classified',{}).get('facts',[]):
            if fact not in self.business_typed_facts:self.business_typed_facts.append(deepcopy(fact))
        if kind == 'owned_armed':
            armed = row['armed']
            request = validate_arm(bootstrap._read_json(self.run/'owned-arm.json'),self.selection,self.channel)
            if armed.get('request') != request or self.business_registration is not None:
                raise ValueError('business arm was replaced or belongs to another held owner')
            self.business_registration = deepcopy(business_registration(armed,request,self.setup,self.proof_source))
        elif kind == 'fault':
            self.business_fault_rows.append(deepcopy(row))
        elif kind == 'surface_classification':
            tag = row.get('hidden_attribution')
            if tag is not None:
                if (type(tag) is not dict or set(tag) != {'v','serial','ordinal','hwnd','event','source'}
                        or tag['v'] != 1 or tag['serial'] != len(self.hidden_tags)+1
                        or tag['ordinal'] != row.get('ordinal') or tag['hwnd'] != row.get('hwnd')
                        or tag['event'] != row.get('event') or tag['source'] != self.proof_source
                        or row.get('verdict') != 'UNRESOLVED'
                        or row.get('event') is not None and row['event'] != self.pending_exposures.get(tag['ordinal'])
                        or self.business_registration is not None and row.get('current') is not None
                           and row['current'].get('pid') == self.business_registration['owner']['pid']):
                    raise ValueError('hidden attribution tag has no exact source/raw classification')
                self.hidden_tags.append(deepcopy(tag))
            if row.get('verdict') == 'GAME':
                self.presentation_rows.append(deepcopy(row))
                self.business_faults.append('known Game presentation')
            elif row.get('verdict') == 'UNRESOLVED' and tag is None:
                self.business_faults.append('untyped surface classification')
        elif kind == 'owned_game_event':
            registration = self.business_registration
            if (registration is None or row.get('source') != self.proof_source
                    or row.get('owner') != registration['owner'] or row.get('hook') not in registration['hooks']
                    or row.get('ordinal') != self.ordinal+1 or row.get('callback_depth') != 1
                    or any(type(row.get(key)) is not int for key in
                           ('event_code','hwnd','object_id','child_id','thread_id','event_tick_ms'))
                    or not row['hook']['low'] <= row['event_code'] <= row['hook']['high']):
                raise ValueError('owned Game raw event has wrong owner/hook/source/order')
            self.ordinal = row['ordinal']
            if (row['event_code'] in (3,0x8002) or row['event_code'] == 0x8000
                    and row['hwnd'] and row['object_id'] == 0 and row['child_id'] == 0):
                self.owned_dangers.append(deepcopy(row))
                self.business_faults.append('owned Game SHOW/foreground/input-desktop window escape')
        elif kind == 'surface_event' and row.get('event_code') == 0x20:
            self.business_faults.append('input desktop excursion')
        elif kind in {'owner_terminal','desktop_event','hook_cleanup','surface_closing','end'}:
            self.business_faults.append(kind)
        elif kind == 'owned_business_sample':
            sample = row.get('sample')
            if owned_window_scope_policy(self.selection):
                self.consume_window_business(row)
            elif (self.business_registration is None or row.get('source') != self.proof_source
                    or type(sample) is not dict or set(sample) != {'registration','request','release',
                        'input_desktop','caller_desktop','private_desktop','primary_desktop',
                        'started_at_utc','at_utc','capture_ordinal','census_serial'}
                    or sample['registration'] != self.business_registration
                    or sample['request'] != bootstrap._read_json(self.run/'owned-arm.json')
                    or sample['capture_ordinal'] != self.ordinal or self.sample_complete is None
                    or sample['census_serial'] != self.sample_complete['serial']
                    or sample['private_desktop'] != self.business_registration['owner']['desktop']
                    or sample['primary_desktop'] != sample['private_desktop']
                    or sample['private_desktop'] == self.scope
                    or sample['input_desktop'] != self.scope or sample['caller_desktop'] != self.scope):
                raise ValueError('business sample lacks exact original owner/private/current scope')
            self.business_sample_row = deepcopy(row)
        elif kind == 'health':
            candidate = self.business_sample_row
            self.business_sample_at_health = (deepcopy(candidate) if candidate is not None
                and candidate['sequence']+1 == row.get('sequence') else None)

    def consume_window_business(self,row):
        request = validate_arm(bootstrap._read_json(self.run/'owned-arm.json'),self.selection,self.channel)
        if (self.business_registration is None or row.get('source') != self.proof_source
                or self.sample_complete is None):
            raise ValueError('owned-window sample precedes exact arm/source/current sample')
        check_window_business_sample(row.get('sample'),self.business_registration,request,self.scope,
                                     self.ordinal,self.sample_complete['serial'],version=window_scope_version(self.selection))
        release = business_release(self.run,self.selection,self.channel,{**self.proof_source,'finite_eof':self.offset})
        if row['sample']['release'] != release:raise ValueError('owned-window sample has foreign/changed public release')
        # Even an intact NO_VIEW invalidates the prior paired proof before the next health row.
        self.business_sample_at_health = None

    def intact_business(self):
        self.preparation_binding()
        if (not self.business_enabled or self.capture_failure is not None or self.observer_ended
                or self.source is None or {key:self.source[key] for key in ('identity','generation')} != self.proof_source
                or self.qualification is None or self.pending_exposures or self.business_registration is None
                or self.business_faults or closing_state(self.run,self.selection) != 'OPEN'
                or any((self.run/name).exists() for name in
                       ('interval-stop.json','interval-result.json','abort.json','controller-stop.json'))):
            raise ValueError('owned business capture/identity/lifetime is incomplete or unsafe')
        validate_operational_history(self.history(),source=self.proof_source)
        release = business_release(self.run,self.selection,self.channel,{**self.proof_source,'finite_eof':self.offset})
        if self.business_release_seen is not None and release != self.business_release_seen:
            raise ValueError('original public release proof changed')
        self.business_release_seen = deepcopy(release)
        if (self.business_sample_at_health is not None
                and self.business_sample_at_health['sample']['release'] != release):
            raise ValueError('current owned sample has no matching public release proof')

    def history(self):
        return {'fault_rows':deepcopy(self.business_fault_rows),'typed_facts':deepcopy(self.business_typed_facts),
                'hidden_tags':deepcopy(self.hidden_tags),'presentations':deepcopy(self.presentation_rows),
                'owned_dangers':deepcopy(self.owned_dangers)}

    def intact_operational(self, *, preparing=False, closing=False):
        self.preparation_binding()
        if (not self.creation_enabled or self.capture_failure is not None or self.pending_exposures
                or self.source is not None and {k:self.source[k] for k in ('identity','generation')} != self.proof_source
                or not preparing and self.qualification is None
                or not closing and (self.observer_ended or closing_state(self.run,self.selection) != 'OPEN'
                    or any((self.run/name).exists() for name in
                        ('interval-stop.json','interval-result.json','abort.json','controller-stop.json')))):
            raise ValueError('isolated operational capture/source/lifetime is incomplete')
        permitted = {'known Game presentation','owned Game SHOW/foreground/input-desktop window escape',
                     'owner_terminal','hook_cleanup','surface_closing','end'} if closing else set()
        if set(self.business_faults)-permitted:
            raise ValueError('Game danger, scope damage or untyped history blocks this stage')
        validate_operational_history(self.history(),source=self.proof_source,closing=closing)

    def operational_view(self, view, *, closing=False):
        self.intact_operational(closing=closing)
        view.update(purpose=CLOSING_PURPOSE if closing else CREATION_PURPOSE,
            operational_history=self.history(),hidden_assessment={'status':'NOT_PROVED','strict_global_facts_retained':True})
        return view

    def operational_readiness(self, *, closing=False):
        try:view = self.read()
        except StalePreparationFrame:
            self.intact_operational(closing=closing)
            if (datetime.now(timezone.utc)-datetime.fromisoformat(self.frame['at_utc'])).total_seconds() <= 1:
                raise
            return {'status':'NOT_READY','reason':'OPERATIONAL_CURRENT_FRAME_STALE'}
        except BaseException as error:
            self.capture_failure = error
            raise
        view = self.operational_view(view,closing=closing)
        try:check_operational_cut(view,closing=closing)
        except ObservationNotReady as error:return {'status':'NOT_READY','reason':str(error)}
        return {'status':'READY','view':view}

    def finish_closing(self):
        """A synchronized historical cut, never creation/release/business authority."""
        try:self.read()
        except StalePreparationFrame:pass
        self.intact_operational(closing=True)
        required = {'start','end'} | ({'frontier'} if (self.run/'precreate-intent.json').exists() else set())
        if (self.closed_facts is None or self.end_offset is None or not required <= self.synced_boundaries
                or not self.baseline or any(boundary['source'] != self.source for boundary in self.boundaries.values())):
            raise ValueError('closing cut INCOMPLETE: original boundaries/source/baseline missing')
        return {'status':'SYNCHRONIZED_CLOSING_EVIDENCE','purpose':CLOSING_PURPOSE,'authority':False,
            'through_offset':self.end_offset,'source':deepcopy(self.source),'boundaries':deepcopy(self.boundaries),
            'facts':deepcopy(self.facts),'hidden_assessment':'FAILED' if self.presentation_rows or self.owned_dangers else 'NOT_PROVED',
            'full_hidden_acceptance':False}

    def business_readiness(self):
        try:view = self.read()
        except StalePreparationFrame:
            self.intact_business()
            if (datetime.now(timezone.utc)-datetime.fromisoformat(self.frame['at_utc'])).total_seconds() <= 1:
                raise  # Future/otherwise-invalid frames are not a waitable stale frame.
            return {'status':'NOT_READY','reason':'OWNED_CURRENT_FRAME_STALE'}
        except BaseException as error:
            self.capture_failure = error  # Includes subclass source/boundary checks after the shared finite read.
            raise
        self.intact_business()
        view.update(purpose=BUSINESS_PURPOSE,owned_business=deepcopy(self.business_sample_at_health),
                    hidden_assessment={'status':'NOT_PROVED','strict_global_facts_retained':True})
        try:check_business_cut(view)
        except ObservationNotReady as error:return {'status':'NOT_READY','reason':str(error)}
        return {'status':'READY','view':view}

    def confirm_business(self, view):
        self.intact_business()
        if (view.get('owned_business') != self.business_sample_at_health or view['frame'] != self.frame
                or view['source'] != {**self.proof_source,'finite_eof':self.offset}):
            raise ValueError('business view is cached/foreign to the current validated prefix')
        check_business_cut(view)

    def readiness(self):
        if not self.continuous_enabled:
            raise ValueError('readiness requires explicit continuous capture policy')
        try:
            view = self.read()
        except StalePreparationFrame:
            self.intact_capture()
            age = (datetime.now(timezone.utc)-datetime.fromisoformat(self.frame['at_utc'])).total_seconds()
            if age <= 1:
                raise
            reason = 'CURRENT_FRAME_STALE'
        else:
            self.intact_capture()
            try:
                check_admission_cut(view)
            except ObservationNotReady as error:
                reason = str(error)
            else:
                return {'kind':'CAPTURE_READINESS','status':'READY','view':view}
        return {'kind':'CAPTURE_READINESS','status':'NOT_READY','reason':reason,
                'cursor':self.offset,'source':deepcopy(self.source)}

    def wait_ready(self, deadline=None, *, guard=None, clock=None, sleep=None, purpose=None):
        if not self.continuous_enabled:
            return self.read()
        clock, sleep = clock or time.monotonic, sleep or time.sleep
        if (purpose not in (None,BUSINESS_PURPOSE,CREATION_PURPOSE,CLOSING_PURPOSE,LOADING_PURPOSE)
                or purpose == BUSINESS_PURPOSE and not self.business_enabled
                or purpose == LOADING_PURPOSE and not loading_policy(self.selection)
                or purpose in (CREATION_PURPOSE,CLOSING_PURPOSE) and not self.creation_enabled):
            raise ValueError('purpose not supported by immutable observation material')
        if purpose in (CREATION_PURPOSE,CLOSING_PURPOSE):
            closing = purpose == CLOSING_PURPOSE
            readiness = lambda:self.operational_readiness(closing=closing)
            intact = lambda:self.intact_operational(closing=closing)
            check = lambda view:check_operational_cut(view,closing=closing)
        elif purpose == LOADING_PURPOSE:
            readiness = self.loading_readiness
            intact = self.intact_business
            check = check_loading_cut
        else:
            readiness = self.business_readiness if purpose else self.readiness
            intact = self.intact_business if purpose else self.intact_capture
            check = check_business_cut if purpose else check_admission_cut
        if deadline is not None and (type(deadline) not in (int,float) or not 0 < deadline < float('inf')):
            raise ValueError('original caller deadline is invalid')
        outcome = None;last_check_refusal = None
        try:
            while True:
                if guard is not None:guard()
                if deadline is not None and clock() >= deadline:
                    raise ObservationNotReady('original caller deadline exhausted; no authority or replay')
                outcome = readiness()
                if guard is not None:guard()
                if deadline is not None and clock() >= deadline:
                    raise ObservationNotReady('original caller deadline exhausted during capture/guards')
                if outcome['status'] == 'READY':
                    intact()
                    if deadline is not None and clock() >= deadline:
                        raise ObservationNotReady('original caller deadline exhausted during final binding check')
                    try:
                        check(outcome['view'])
                    except ObservationNotReady as error:
                        last_check_refusal = str(error)
                    else:
                        return outcome['view']
                if deadline is None:
                    raise ObservationNotReady('NOT_READY: no applicable original remaining deadline')
                sleep(min(.01,max(0,deadline-clock())))
        except BaseException as error:
            try:
                error.reader_wait_ready = {'authority':False,'purpose':purpose,'deadline_monotonic':deadline,
                    'last_outcome':None if outcome is None else deepcopy({key:outcome[key]
                        for key in ('kind','status','reason','cursor','source') if key in outcome}),
                    'last_check_refusal':last_check_refusal,'cursor':self.offset,
                    'source':deepcopy(self.source),'error':repr(error)}
            except BaseException:
                pass  # Diagnostic retention must not replace the original Reader refusal.
            raise

    def preparing_guard(self):
        self.preparation_binding()
        if self.creation_enabled:
            self.preparing_capture()
        if (self.capture_failure is not None or self.facts and not self.creation_enabled or self.observer_ended
                or self.boundaries or self.close_seen or closing_state(self.run,self.selection) != 'OPEN'
                or any((self.run/name).exists() for name in ('owned-arm.json','interval-result.json',
                    'interval-stop.json','abort.json','controller-stop.json',
                    'surface-start-request.json','surface-frontier-request.json'))):
            raise ValueError('preparation is faulted/ended/started/armed/closing')
        if self.qualification is None and time.monotonic() >= self.startup_deadline:
            raise ValueError('original preparation startup deadline expired')
        if self.frame is not None and self.frame.get('healthy') is not True and not self.creation_enabled:
            raise ValueError('unhealthy preliminary frame is not pending authority')

    def preparation_state(self):
        """Existing readiness/error projection only; no authority or per-event diagnostic log."""
        return {'cursor':self.offset,'sequence':self.sequence,'source':deepcopy(self.source),
            'setup_source':deepcopy(self.proof_source),'setup_established':self.setup is not None,
            'pending_count':len(self.pending_exposures),'phase':self.readiness_phase,
            'initialization':None if self.initialization is None else self.initialization['phase'],
            'frame_sequence':None if self.frame is None else self.frame['sequence'],
            'facts_count':len(self.facts),'capture_failure':self.capture_failure is not None,
            'qualified':self.qualification is not None,'startup_deadline_monotonic':self.startup_deadline}

    def preparing_capture(self):
        if self.qualification is not None:
            return self.intact_operational(preparing=True)
        if self.capture_failure is not None or self.observer_ended or self.business_faults:
            raise ValueError('preparation capture failed/ended or contains action-danger history')
        if self.proof_source is None:
            if self.setup is not None or self.sequence > 1 or self.sequence == 1 and self.gate is None:
                raise ValueError('initial source/setup order is invalid')
        elif (self.source is None
                or {key:self.source[key] for key in ('identity','generation')} != self.proof_source):
            raise ValueError('established preparation source/setup generation differs')
        validate_operational_history(self.history(),source=self.proof_source,
            preparing={'events':self.pending_exposures,'sample':self.sample_begin,'ordinal':self.ordinal})
        if self.frame is not None and self.frame.get('pump',{}).get('empty') is True:
            check_global_health(self.frame,self.facts)

    def clean_preparation(self):
        if self.creation_enabled:
            self.intact_operational(preparing=True)
            check_global_health(self.frame,self.facts)
        if (len(self.preparation_passes) < 2 or self.initialization is None
                or self.initialization['phase'] != 'SEALED' or not self.baseline or self.facts and not self.creation_enabled
                or self.pending_exposures or self.sample_begin is not None or self.sample_at_health is None
                or self.sample_at_health != self.sample_complete or self.frame is None
                or self.frame.get('healthy') is not True and not self.creation_enabled or self.frame.get('pump',{}).get('empty') is not True
                or self.sample_at_health['end_sequence'] >= self.frame['sequence']):
            raise ValueError('preparation requires two clean complete current passes and drained history')

    def preparation_candidate(self):
        if not self.preparation_enabled or self.qualification is not None:
            raise ValueError('preparation qualification is absent/already consumed')
        self.preparing_guard()
        view = self.read()
        self.preparing_guard()
        self.clean_preparation()
        age = (datetime.now(timezone.utc)-datetime.fromisoformat(self.frame['current_pass_started_at_utc'])).total_seconds()
        if not 0 <= age <= 1:
            raise ValueError('latest qualifying current pass expired after synchronization')
        return view

    def preparation(self):
        if not self.preparation_enabled:
            raise ValueError('preparation-only reader requires its explicit immutable policy')
        self.preparing_guard()
        reason = 'WAIT_QUALIFICATION'
        if self.source is None and not (self.run/'interval-events.jsonl').exists():
            reason = 'NO_SOURCE_YET'
        else:
            try:
                view = self.read()
            except NoPreparationFrame:
                reason = 'NO_FRAME'
            except StalePreparationFrame:
                age = (datetime.now(timezone.utc)-datetime.fromisoformat(self.frame['at_utc'])).total_seconds()
                if self.qualification is not None or self.frame.get('counts',{}).get('samples') != 1 or age <= 1:
                    raise
                reason = 'SOLE_PRELIMINARY_FRAME_STALE'
            except (ValueError,OSError) as error:
                if self.creation_enabled:self.capture_failure = error
                raise
            else:
                if self.qualification is not None:
                    self.preparing_guard()
                    age = (datetime.now(timezone.utc)-datetime.fromisoformat(view['frame']['current_pass_started_at_utc'])).total_seconds()
                    if not 0 <= age <= 1:
                        raise ValueError('latest qualifying current pass expired after synchronization')
                    if self.creation_enabled:view = self.operational_view(view)
                    return {'kind':'PREPARATION_READINESS','status':'QUALIFIED','view':view}
        self.preparing_guard()
        if self.creation_enabled:
            if self.source is not None and self.proof_source is None:reason = 'SOURCE_SETUP_PENDING'
            elif self.pending_exposures:reason = 'INITIAL_RAW_CLASSIFICATION_PENDING'
        return {'kind':'PREPARATION_READINESS','status':'PENDING','reason':reason,
                'startup_deadline_monotonic':self.startup_deadline,'cursor':self.offset,'source':deepcopy(self.source),
                'preparation_state':self.preparation_state()}


def require_qualification(view, *, loading=False, closing=False):
    historical = view.get('kind') == 'HISTORICAL_CLOSING_OBSERVATION'
    if closing:
        if (not historical or loading or view.get('purpose') != CLOSING_PURPOSE or view.get('authority') is not False
                or not _historical_closing(view['control']['run'], view['frame']['selection'], view['frame']['producer_channel'])):
            raise ValueError('historical closing requires its original no-authority purpose/binding')
        _closing_frame_time(view['frame'], datetime.now(timezone.utc))
    elif historical:
        raise ValueError('historical closing observation has no action authority')
    tagged = view.get('kind') == 'LOADING_OBSERVATION' or view.get('purpose') == LOADING_PURPOSE
    if loading:
        if (not tagged or view.get('kind') != 'LOADING_OBSERVATION' or view.get('purpose') != LOADING_PURPOSE
                or view.get('authority') is not False or not loading_policy(view.get('frame',{}).get('selection',{}))):
            raise ValueError('loading health requires explicit new no-authority material/purpose')
    elif tagged or 'loading_phase' in view:
        raise ValueError('loading observation has no creation/release/publication/dispatch authority')
    qualified = view.get('readiness_qualification')
    if (type(view.get('frame')) is not dict or type(view.get('source')) is not dict
            or type(qualified) is not dict or qualified.get('phase') != 'QUALIFIED'
            or qualified.get('selection') != view['frame'].get('selection')
            or qualified.get('producer_channel') != view['frame'].get('producer_channel')
            or qualified.get('source') != {k:view['source'][k] for k in ('identity','generation')}):
        raise ValueError('preparing has no start/frontier/Game/business authority')


def validate_operational_history(history, *, source, closing=False, preparing=None):
    """Reuse exact producer/classification pairing; a reason or caller Boolean is no waiver."""
    if type(history) is not dict or set(history) != {'fault_rows','typed_facts','hidden_tags','presentations','owned_dangers'}:
        raise ValueError('operational history payload is incomplete')
    rows, facts, tags = (history[key] for key in ('fault_rows','typed_facts','hidden_tags'))
    if any(type(history[key]) is not list for key in history):
        raise ValueError('operational history lists are malformed')
    reasons = {'exact baseline lifetime unavailable','surface exposure UNRESOLVED'}
    for serial,tag in enumerate(tags,1):
        if (type(tag) is not dict or set(tag) != {'v','serial','ordinal','hwnd','event','source'}
                or tag.get('v') != 1 or tag.get('serial') != serial or tag.get('source') != source
                or preparing is None and (not any(row.get('error') == 'surface exposure UNRESOLVED'
                    and row.get('details',{}).get('hidden_attribution') == tag for row in rows)
                or not any(fact.get('category') == 'unavailable' and fact.get('reason') == 'surface exposure UNRESOLVED'
                    and fact.get('context',{}).get('hidden_attribution') == tag for fact in facts))):
            raise ValueError('visual tag has no complete same-source classification/fault association')
    def visual_tag(tag):
        if tag in tags:return True  # Already validated against its exact raw/sample classification.
        if (preparing is None or type(tag) is not dict
                or set(tag) != {'v','serial','ordinal','hwnd','event','source'}
                or tag.get('v') != 1 or tag.get('serial') != len(tags)+1 or tag.get('source') != source
                or type(tag.get('ordinal')) is not int or type(tag.get('hwnd')) is not int or tag['hwnd'] <= 0):
            return False
        event=tag['event']
        if event is not None:
            return (event == preparing['events'].get(tag['ordinal'])
                and event.get('hwnd') == tag['hwnd'] and event.get('ordinal') == tag['ordinal'])
        return preparing['sample'] is not None and tag['ordinal'] == preparing['ordinal']
    def presentation_fault(row):
        if not closing:return False
        details = row.get('details',{})
        if row.get('error') == 'surface exposure GAME':
            return any(item.get('source') == source and item.get('verdict') == 'GAME'
                and (item.get('ordinal'),item.get('hwnd')) == (details.get('ordinal'),details.get('hwnd'))
                for item in history['presentations'])
        if row.get('error') == 'CK3 foreground/show event occurred on the observed input desktop':
            return any(item.get('source') == source and item.get('event_code') in (3,0x8002)
                and item.get('sequence',-2)+1 == row.get('sequence') for item in history['owned_dangers'])
        return False
    for row in rows:
        if not (row.get('error') in reasons and visual_tag(row.get('details',{}).get('hidden_attribution'))
                or presentation_fault(row)):
            raise ValueError('non-visual capture fault blocks operational history')
    for fact in facts:
        if not (fact.get('category') == 'unavailable' and fact.get('reason') in reasons
                and visual_tag(fact.get('context',{}).get('hidden_attribution'))
                or fact.get('category') == 'control' and any(presentation_fault(row)
                    and row.get('error') == fact.get('reason')
                    and fact in row.get('classified',{}).get('facts',[])
                    and fact.get('context',{}).get('scope_desktop') == row.get('scope_desktop')
                    and all(fact.get('context',{}).get(key) == value for key,value in row.get('details',{}).items())
                    for row in rows)):
            raise ValueError('unclassified/global integrity or Game fault blocks this history')


def check_global_health(frame, facts):
    if (type(frame) is not dict or type(frame.get('healthy')) is not bool
            or frame['healthy'] and facts or not frame['healthy'] and not facts):
        raise ValueError('global presentation health was forged or is unclassified')


def check_operational_cut(view, *, closing=False):
    if owned_control_policy(view['frame'].get('selection',{})):
        return check_control_cut(view,closing=closing)
    require_qualification(view)
    frame, source = view['frame'], {key:view['source'][key] for key in ('identity','generation')}
    if (not isolated_creation_policy(frame['selection'])
            or view.get('purpose') != (CLOSING_PURPOSE if closing else CREATION_PURPOSE)):
        raise ValueError('this view has no isolated creation/closing purpose')
    if not closing and (view.get('closing') != 'OPEN' or 'end' in view.get('boundaries',{})):
        raise ValueError('closing evidence cannot authorize an action')
    validate_operational_history(view.get('operational_history'),source=source,closing=closing)
    if not closing and (view['operational_history']['presentations'] or view['operational_history']['owned_dangers']):
        raise ValueError('known Game presentation forbids action authority')
    current_cut(view)
    check_global_health(frame,view['facts'])


def check_admission_cut(view):
    """Point-of-action freshness; continuous history is still required through final cut."""
    frame = view['frame']
    require_qualification(view)
    if (view.get('purpose') is not None or view['facts']
            or frame.get('healthy') is not True and frame.get('pump',{}).get('empty') is not False):
        raise ValueError('real capture fault/unhealthy frame cannot become pending')
    current_cut(view)


def check_business_cut(view):
    return _check_owned_cut(view,loading=False)


def check_loading_cut(view):
    return _check_owned_cut(view,loading=True)


def _check_owned_cut(view, *, loading):
    require_qualification(view,loading=loading)
    frame = view['frame']
    if view.get('purpose') != (LOADING_PURPOSE if loading else BUSINESS_PURPOSE) or not owned_business_policy(frame['selection']):
        raise ValueError('business purpose requires explicit immutable material')
    window_selected = owned_window_scope_policy(frame['selection'])
    if window_selected:current_cut(view,loading=loading)  # Pending cannot mask a later danger/capture fault.
    proof = view.get('owned_business')
    if proof is None:
        raise ObservationNotReady('NO_SYNCHRONIZED_CURRENT_OWNED_SAMPLE')
    armed = frame.get('armed')
    source = {key:view['source'][key] for key in ('identity','generation')}
    if (type(armed) is not dict or armed.get('terminal') is not None
            or armed.get('request') != proof['sample']['request'] or proof.get('kind') != 'owned_business_sample'
            or proof.get('sequence') != frame['sequence']-1 or proof.get('source') != source
            or proof.get('selection') != frame['selection'] or proof.get('producer_channel') != frame['producer_channel']
            or proof.get('scope_desktop') != frame['scope_desktop']):
        raise ValueError('business proof is not the current exact armed scope/channel/prefix')
    request = validate_arm(armed['request'],frame['selection'],frame['producer_channel'])
    registration = business_registration(armed,request,view['surface_setup'],source)
    sample = proof['sample']
    if window_selected:
        state = check_window_business_sample(sample,registration,request,frame['scope_desktop'],
            view['capture_ordinal'],(view.get('frontier_sample') or {}).get('serial'),
            version=window_scope_version(frame['selection']))
    elif (sample['registration'] != registration or sample['private_desktop'] != request['owner']['desktop']
            or sample['primary_desktop'] != sample['private_desktop'] or sample['private_desktop'] == frame['scope_desktop']
            or sample['input_desktop'] != frame['scope_desktop'] or sample['caller_desktop'] != frame['scope_desktop']
            or sample['capture_ordinal'] != view['capture_ordinal']
            or view.get('frontier_sample') is None or sample['census_serial'] != view['frontier_sample']['serial']):
        raise ValueError('independent owned Game sample is foreign or no longer noninput/private')
    for key in ('started_at_utc','at_utc'):
        age = (datetime.now(timezone.utc)-datetime.fromisoformat(sample[key])).total_seconds()
        if age < 0:raise ValueError('future owned Game sample')
        if age > 1:raise ObservationNotReady('OWNED_SAMPLE_EXPIRED_AFTER_WORK')
    moments = [datetime.fromisoformat(value) for value in
               (sample['started_at_utc'],sample['at_utc'],proof['captured_at_utc'],frame['captured_at_utc'])]
    if any(value.tzinfo is None for value in moments) or moments != sorted(moments):
        raise ValueError('owned sample/native checks and captured records have uncertain clock order')
    current_cut(view,loading=loading)
    if not owned_control_policy(frame['selection']) and (type(frame.get('healthy')) is not bool or frame['healthy'] and view['facts']
            or not frame['healthy'] and not view['facts']):
        raise ValueError('global hidden health is unclassified or was forged; independent proof cannot erase it')
    if not loading and window_selected and state != 'READY':raise ObservationNotReady('OWNED_WINDOW_SCOPE_'+state)


def current_cut(view, *, loading=False):
    if owned_control_policy(view['frame'].get('selection',{})):
        return check_control_cut(view,loading=loading)
    frame = view['frame']
    if (view.get('sample_pending') is not False or frame.get('pump',{}).get('empty') is not True
            or view.get('frontier_sample') is None or view['frontier_sample'] != view.get('latest_frontier_sample')
            or frame.get('counts',{}).get('event_callbacks') != view.get('capture_ordinal')):
        raise ObservationNotReady('CURRENT_CUT_NOT_CAUGHT_UP')
    for key in ('at_utc','current_pass_started_at_utc'):
        age = (datetime.now(timezone.utc)-datetime.fromisoformat(frame[key])).total_seconds()
        if age < 0:raise ValueError('future current cut is not pending')
        if age > 1:raise ObservationNotReady('CURRENT_CUT_EXPIRED_AFTER_WORK')


class BroadAuditReader(FrontierReader):
    """The selected audit keeps its grammar, not the control qualification clock."""
    def __init__(self,run,channel,selected):
        super().__init__(run,channel,selected)
        self.preparation_enabled = False
        self.final_drain = None
        self.capture_recovery = None

    def consume(self,row):
        if row.get('kind')=='capture_only_recovery' and capture_continuity(self.selection):
            self.consume_header(row)
            owner=validate_arm(bootstrap._read_json(self.run/'owned-arm.json'),self.selection,self.channel)['owner']
            intent=capture_recovery_intent(self.run,self.selection,self.channel,owner)
            if self.capture_recovery is not None or row.get('intent')!=intent or row.get('source')!=intent['sources']['audit']:
                raise ValueError('audit recovery acknowledgement changed/duplicated')
            self.capture_recovery=deepcopy(row);return
        super().consume(row)
        if row['kind']=='retirement_drain':
            receipt = boundary_receipt(self.run,'end',self.selection,self.channel,self.setup['helper'],self.setup['hook'],self.source)
            end = {'ordinal':self.boundaries.get('end',{}).get('ordinal'),
                'requested_utc':receipt['request']['requested_utc'],'deadline_monotonic':receipt['request']['deadline_monotonic']}
            if (row.get('native_queue_empty_observed') is not True or row.get('capture_ordinal') != self.ordinal
                    or row.get('end') != end or 'end' not in self.boundaries
                    or row['sequence'] <= self.boundaries['end']['sequence']
                    or row['monotonic'] >= receipt['request']['deadline_monotonic']):
                raise ValueError('audit final drain has no preceding same-hook end/current ordinal')
            self.final_drain = deepcopy(row)

    def read(self,*,_limit=None,_historical=False,_closing=False):
        return Reader.read(self,_limit=_limit,_historical=_historical,_closing=_closing)


def normal_control_stop(receiver,manager):
    """Existing normal stop, correlated to actual control-hook end delivery; no action right."""
    run,selected = receiver.surface_run,receiver.selection
    entered=time.monotonic();returned=False;receipt=None
    try:
        if (not owned_control_policy(selected) or manager.selection != selected or manager.channel != receiver.channel
                or manager.watch.control_manager is not manager or manager.control_receiver.manager is not manager
                or any((run/name).exists() for name in ('abort.json','controller-stop.json'))):
            raise ValueError('normal retirement has no exact selected observer/control binding')
        stop = bootstrap._read_json(run/'interval-stop.json')
        if (set(stop) != {'at_utc','reason'} or stop['reason'] != 'normal control stop'
                or datetime.fromisoformat(stop['at_utc']).tzinfo is None or closing_state(run,selected) != 'CLOSING'):
            raise ValueError('unexpected stop is not a correlated normal retirement')
        control = manager.control_receiver
        binding = bootstrap._read_json(run/'control-binding.json')
        boundary = control.boundaries.get('end')
        if (binding['selection'] != selected or binding['channel'] != receiver.channel
                or binding['thread'] != manager.control_identity or binding['source'] != control.source
                or binding['helper'] != control.helper or boundary is None
                or boundary['source'] != control.source or boundary['hook'] != control.hooks[0]
                or boundary['ordinal'] != control.destroyed_markers.get('end')):
            raise ValueError('normal stop precedes actual matching control end boundary')
        receipt = boundary_receipt(run,'end',selected,receiver.channel,control.helper,control.hooks[0],control.source)
        if time.monotonic() >= receipt['request']['deadline_monotonic']:
            raise ValueError('original end/drain deadline expired')
        returned=True
        return {'request':deepcopy(receipt['request']),'receipt':deepcopy(receipt),'boundary':deepcopy(boundary)}
    finally:
        # Diagnostic storage cannot replace the original guard result or error.
        try:
            finished=time.monotonic();previous=getattr(receiver,'end_stop_timing',{})
            receiver.end_stop_timing={'v':1,'authority':False,'inclusive':True,
                'calls':previous.get('calls',0)+1,'total_seconds':previous.get('total_seconds',0.)+finished-entered,
                'first_entered_monotonic':previous.get('first_entered_monotonic',entered),
                'last':{'entered_monotonic':entered,'returned_monotonic':finished,'seconds':finished-entered,
                    'returned':returned,'deadline_monotonic':None if receipt is None else receipt['request']['deadline_monotonic']}}
        except Exception:
            pass


def control_audit_guard(run,selected,channel,anchor,*,closing=False,capture=False,_qualification=None,_context=None):
    run = Path(run)
    try:
        cached=False
        if _qualification is not None:
            if type(_qualification) is not dict:raise ValueError('internal qualification state required; no success Boolean')
            def stamp():
                root=run.lstat()
                rows=[(root.st_dev,root.st_ino,root.st_mode,getattr(root,'st_file_attributes',0),getattr(root,'st_reparse_tag',0))]
                for name in ('owned-observation.json','observer-channel.json','audit-anchor.json'):
                    info=(run/name).lstat()
                    rows.append((info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns,
                        info.st_mode,getattr(info,'st_file_attributes',0),getattr(info,'st_reparse_tag',0)))
                return tuple(rows)
            inputs=stamp()
            loaded=tuple((id(fn),id(getattr(fn,'__code__',None))) for fn in
                (control_audit_guard,read_selection,bootstrap._read_json,bootstrap._plain))
            key=(datetime.now().date(),str(run),selected,channel,anchor,_context,loaded,inputs)
            cached=_qualification.get('key')==key
        if not cached:
            if (read_selection(run) != selected or bootstrap._read_json(run/'observer-channel.json') != channel
                    or bootstrap._read_json(run/'audit-anchor.json') != anchor):
                raise ValueError('control audit/selection/channel anchor changed')
            path = bootstrap._plain(run/'interval-events.jsonl')
        else:path=run/'interval-events.jsonl'
        # Daily reuse covers immutable qualification only; source integrity and failure latches stay live.
        with path.open('rb') as stream:
            info,current = os.fstat(stream.fileno()),path.stat()
            if (bootstrap._identity(stream) != anchor['source']['identity']
                    or [current.st_dev,current.st_ino] != anchor['source']['identity']
                    or observation._generation(current) != anchor['source']['generation']
                    or min(info.st_size,current.st_size) < anchor['offset']
                    or stream.read(128).hex() != anchor['prefix']):
                raise ValueError('original audit source/finite anchor damaged')
        failure = run/'audit-failure.json'
        if failure.exists():
            value = bootstrap._read_json(failure)
            if (value.get('selection') != selected or value.get('channel') != channel
                    or value.get('audit_thread') != anchor['thread'] or value.get('source') != anchor['source']):
                raise ValueError('foreign/malformed audit failure channel')
            if not (closing or capture and capture_continuity(selected)) or value.get('kind') != 'DANGER':
                raise ValueError('sticky audit failure: '+str(value.get('reason')))
        if (run/'audit-completion.json').exists() and not closing:
            raise ValueError('audit thread completed; no action authority')
        if _qualification is not None and not cached:
            if stamp()!=inputs:raise ValueError('qualification inputs changed during their original check')
            _qualification.clear()
            if datetime.now().date()==key[0]:_qualification['key']=deepcopy(key)
    except BaseException:
        if type(_qualification) is dict:_qualification.clear()
        raise


def control_anchor_reference(anchor):
    return {key:anchor[key] for key in ('source','offset','sequence')}


def control_binding_reference(binding):
    return {'source':binding['source'],'thread':binding['thread'],
            'audit_anchor':control_anchor_reference(binding['audit_anchor'])}


def check_control_cut(view,*,closing=False,loading=False):
    historical = closing and view.get('kind') == 'HISTORICAL_CLOSING_OBSERVATION'
    if capture_continuity(view['frame']['selection']) and not closing:
        proof=view.get('control',{})
        if proof.get('capture_recovery') or (Path(proof['run'])/'capture-only-recovery.json').exists():
            raise ValueError('capture-only recovery permanently revokes new-effect authority')
        if proof.get('point_failures') and proof.get('point_recovered') is not True:
            raise ObservationNotReady('point failure requires a new coherent current point')
    require_qualification(view,loading=loading,closing=historical)
    frame,proof = view['frame'],view.get('control')
    if (not owned_control_policy(frame['selection']) or type(proof) is not dict
            or proof.get('binding') != frame.get('control_binding')
            or proof.get('sample_sequence') != frame.get('sample_sequence')
            or not historical and (frame['pump'].get('empty') is not True
                or frame['counts']['event_callbacks'] != view.get('capture_ordinal')
                or view['frontier_sample'] != view['latest_frontier_sample'])):
        raise ObservationNotReady('independent control cut is not complete/current')
    binding = proof['binding']
    if (binding['selection'] != frame['selection'] or binding['channel'] != frame['producer_channel']
            or binding['source'] != {k:view['source'][k] for k in ('identity','generation')}
            or proof.get('faults') and not closing or proof.get('ended') and not closing):
        raise ValueError('control source/channel/fault/completion refuses action')
    control_audit_guard(proof['run'],frame['selection'],frame['producer_channel'],binding['audit_anchor'],closing=closing)
    if not closing and (view['closing'] != 'OPEN' or 'end' in view['boundaries']):
        raise ValueError('closing control evidence has no action authority')
    for key in ('at_utc','current_pass_started_at_utc'):
        age = (datetime.now(timezone.utc)-datetime.fromisoformat(frame[key])).total_seconds()
        if age < 0:raise ValueError('future control sample')
        if age > 1 and not historical:raise ObservationNotReady('independent control sample expired after work')


def checked_windowed_material(material,entry):
    """Normalized preparation metadata; raw CK3 setting syntax belongs to the checked specimen."""
    if (type(material) is not dict or set(material)!={'v','selection','domain','root','root_identity','game_version','mode','renderer','files','consumer_contract'}
            or type(material.get('v')) is not int or material['v']!=1 or material['mode']!='windowed' or material['renderer']!='DX11'
            or entry.get('game_version') not in bootstrap.WINDOWED_DX11_SELECTIONS
            or material['selection']!=bootstrap.WINDOWED_DX11_SELECTIONS.get(entry.get('game_version'))
            or material['game_version']!=entry['game_version'] or type(material['files']) is not dict
            or set(material['files'])!={'pdx_settings.txt'} or not re.fullmatch('[0-9a-f]{32}',str(material['domain']))
            or Path(material['root']).name!=material['domain'] or type(material['root_identity']) is not list
            or len(material['root_identity'])!=2 or material['consumer_contract']!={
                'game_version':entry['game_version'],'source':'OWNED_PDX_SETTINGS_INPUT_V1','path':'pdx_settings.txt',
                'precedence':'NOT_VERIFIED','effective_mode':'NOT_OBSERVED','effective_renderer':'NOT_OBSERVED'}):
        raise ValueError('UNSUPPORTED_RENDER_MATERIAL: checked windowed specimen/path/precedence required')
    for name,value in material['files'].items():
        if (not isinstance(name,str) or type(value) is not dict or type(value.get('bytes')) is not int
                or value['bytes']!=len(bootstrap.WINDOWED_DX11_BYTES)
                or value.get('sha256')!=hashlib.sha256(bootstrap.WINDOWED_DX11_BYTES).hexdigest()
                or type(value.get('identity')) is not list or len(value['identity'])!=2):
            raise ValueError('UNSUPPORTED_RENDER_MATERIAL: original file/object/content binding missing')
    return material


def _configured_row_source(row,source,*,control):
    """Mirror required row-source obligations; optional audit headers remain bound by their file."""
    required=(control or row.get('kind') in {'surface_setup','surface_boundary','surface_ui_thread','surface_optional_capture',
        'ambient_show_unknown','frontier_sample_begin','frontier_sample_complete','owned_game_event','owned_business_sample','capture_only_recovery'}
        or row.get('kind')=='readiness_phase' and row.get('phase')=='QUALIFIED'
        or row.get('kind')=='surface_classification' and row.get('verdict')=='ALLOWED')
    if (required or 'source' in row) and row.get('source')!=source:
        raise ValueError('configured prefix explicit/required row source changed')


def _configured_prefix(reader):
    """Read only the original consumed, closed prefix; retain raw attribution, never move its cursor."""
    path=bootstrap._plain(reader.run/reader.SOURCE_NAME);records=[];sequence=0
    with path.open('rb') as stream:
        info=os.fstat(stream.fileno());current=path.stat()
        source={'identity':bootstrap._identity(stream),'generation':observation._generation(current)}
        if (source!=reader.source or source['identity']!=[current.st_dev,current.st_ino] or info.st_size!=reader.offset or reader.capture_failure is not None
                or stream.read(min(128,info.st_size))!=reader.prefix):
            raise ValueError('configured prefix source/cursor/unread tail changed')
        stream.seek(0)
        while stream.tell()<reader.offset:
            offset=stream.tell();raw=stream.readline(min(32769,reader.offset-offset))
            if not raw.endswith(b'\n') or len(raw)>32768:raise ValueError('configured prefix partial/oversized row')
            row=bootstrap._json(raw);sequence+=1
            _configured_row_source(row,source,control=isinstance(reader,ControlReader))
            if (row.get('selection')!=reader.selection
                    or row.get('producer_channel')!=reader.channel or row.get('sequence')!=sequence
                    or row.get('scope_desktop')!=reader.scope):
                raise ValueError('configured prefix original source/selection/channel/order changed')
            if row.get('kind') in ('owned_business_sample','surface_classification','capture_only_recovery','owner_terminal'):
                records.append({'byte_offset':offset,'bytes':len(raw),'source':deepcopy(source),'record':row})
        after=path.stat()
        if (bootstrap._identity(stream)!=source['identity'] or [after.st_dev,after.st_ino]!=source['identity']
                or observation._generation(after)!=source['generation'] or after.st_size!=reader.offset
                or sequence!=reader.sequence):raise ValueError('configured prefix changed during finite projection')
    return {'source':source,'through_offset':reader.offset,'sequence':sequence,'records':records,'scope_desktop':reader.scope}


def _configured_expected_terminal(reader,history,launch,coverage,settlement,resources):
    """Final classification only, from original consumed recovery/terminal and normal API receipts."""
    result={'status':'UNPROVED','authority':False};owner={key:launch.get(key) for key in OWNER}
    try:
        selected=reader.selection;streams=coverage['streams'];settlement=settlement or {};resources=resources or {}
        if (set(streams)!={'control','audit'} or coverage.get('complete') is not True
                or history.get('status')!='CONTROL_AND_AUDIT_FINITE_CUT' or history.get('capture_complete') is not True
                or settlement.get('restoration')!='RESTORED' or settlement.get('force_calls')!=1 or settlement.get('finalize_calls')!=1
                or settlement.get('end',{}).get('status')!='COMPLETE_HISTORICAL_CLOSING' or settlement['end'].get('prefix')!=history
                or resources.get('cleanup_errors')!=[] or resources.get('retained_handles')!=0):
            raise ValueError('original complete recovery/settlement is missing')
        retired=settlement.get('retirement') or {}
        if (retired.get('ordered_normal') is not True or retired.get('errors')
                or set(retired.get('roles',{}))!={'helper','observer'}
                or any(value.get('terminal') is not True for value in retired['roles'].values())
                or settlement['end'].get('retirement')!=retired):raise ValueError('original ordered retirement is missing')
        def moment(value):
            value=datetime.fromisoformat(value)
            if value.tzinfo is None:raise ValueError('unbound lifecycle clock')
            return value
        claims={};terminals=[];drains={}
        for name,active in (('control',reader),('audit',reader.audit)):
            stream=streams[name];rows=stream['records'];claim=[item for item in rows if item['record']['kind']=='capture_only_recovery']
            drain=coverage[name+'_drain'];end=coverage['boundaries' if name=='control' else 'audit_boundaries']['end']
            if (len(claim)!=1 or active.capture_recovery!=claim[0]['record'] or stream['source']!=history.get(name+'_source')
                    or drain is None or drain.get('source')!=stream['source'] or end.get('source')!=stream['source']
                    or not claim[0]['record']['sequence']<end['sequence']<drain['sequence']<=stream['sequence']):
                raise ValueError('original recovery acknowledgement/end/drain order is missing')
            claims[name]=claim[0];drains[name]=drain
            for item in rows:
                row=item['record']
                if row['kind']!='owner_terminal':continue
                terminal=row.get('terminal') or {}
                if (row.get('owner')!=owner or terminal.get('kind')!='retained_handle_signaled'
                        or terminal.get('delivery_complete') is not False or terminal.get('identity_query_error')
                        or not claim[0]['record']['sequence']<row['sequence']<drain['sequence']):
                    raise ValueError('early/foreign/unqualified original terminal')
                terminals.append({'stream':name,**deepcopy(item)})
        intent=claims['control']['record']['intent']
        if (claims['audit']['record']['intent']!=intent or intent.get('owner')!=owner or intent.get('selection')!=selected
                or intent.get('channel')!=reader.channel or intent.get('sources')!=coverage['sources']):raise ValueError('foreign original recovery claim')
        count=sum(item['stream']=='control' for item in terminals)
        if (not count or reader.control_faults.count('owner_terminal')!=count
                or any(row.get('error')=='owner_terminal' for row in reader.control_fault_rows)):
            raise ValueError('terminal annotation lacks its exact original raw event')
        receipts={}
        for label,operation in (('force','cold_force_terminate'),('finalize','cold_bootstrap_finalize')):
            paths=list(reader.run.glob(label+'-result-*.json'))
            if len(paths)!=1 or not re.fullmatch(label+'-result-[0-9a-f]{32}\\.json',paths[0].name):raise ValueError('unique original API receipt missing')
            receipt=bootstrap._read_json(bootstrap._plain(paths[0]));value=receipt.get('value') or {};record=value.get('launch') or {}
            if (receipt.get('operation')!=operation or receipt.get('parameters')!={'expected_attempt':owner['desktop']}
                    or value.get('status')!='EXITED' or record.get('phase')!='EXITED'
                    or any(record.get(key)!=owner[key] for key in OWNER) or any(key in record for key in ('cleanup_pending','cleanup_errors'))
                    or record.get('native_world')!={'spec':selected['entry'],'binding':selected['binding']}
                    or record.get('userdata')!={'id':selected['domain'],'root':selected['root'],'identity':selected['root_identity']}
                    or not launch.get('bootstrap_owner') or record.get('bootstrap_owner')!=launch['bootstrap_owner']):
                raise ValueError('terminal API receipt has a different original owner/material')
            receipts[label]=receipt
        force=receipts['force'];finalize=receipts['finalize'];proof=force['value']['launch'].get('force_exit') or {};boot=finalize['value'].get('bootstrap') or {}
        if (proof.get('v')!=1 or proof.get('phase')!='exit_observed' or proof.get('terminate_returned') is not True or proof.get('wait_signaled') is not True
                or proof.get('wait_ms')!=30000 or proof.get('identity')!={key:owner[key] for key in OWNER if key!='tid'}
                or boot.get('phase')!='RESTORED' or boot.get('restoration')!='RESTORED' or boot.get('read_lease_held') is not False
                or boot.get('binding')!=selected['binding'] or boot.get('input')!=selected['entry']
                or boot.get('owner',{}).get('attempt')!=owner['desktop'] or boot['owner'].get('user_dir')!=selected['root']
                or boot['owner'].get('exe')!=owner['exe']):raise ValueError('native terminal/restoration proof is incomplete')
        end_request=reader.boundary_receipts['end']['request']
        if (end_request.get('source')!=reader.source or end_request.get('selection')!=selected or end_request.get('channel')!=reader.channel):
            raise ValueError('foreign original end receipt')
        times=[moment(value) for value in (intent['requested_utc'],force['started_utc'],proof['claimed_at_utc'],proof['observed_at_utc'],
            force['returned_utc'],finalize['started_utc'],finalize['returned_utc'],end_request['requested_utc'])]
        if times!=sorted(times):raise ValueError('original native recovery/end clock order is incomplete')
        for item in terminals:
            row=item['record'];observed=moment(row['terminal']['observed_utc']);captured=moment(row['captured_at_utc'])
            if not times[2]<=observed<=captured<=moment(drains[item['stream']]['captured_at_utc']):
                raise ValueError('terminal is outside the original verified recovery cut')
        result.update(status='EXPECTED_TERMINAL_DURING_NORMAL_RECOVERY',terminal_records=terminals,
            recovery_claims=deepcopy(claims),native_exit=deepcopy(proof),end_requested_utc=end_request['requested_utc'],control_annotations=count)
    except (KeyError,TypeError,ValueError,OSError) as error:result['reason']=str(error)
    return result


def _configured_containment(selected,history,launch,outputs,coverage):
    result={'policy':'configured-local-output-containment-v2','status':'UNKNOWN','full_hidden_acceptance':False,'reasons':[],
        'scope':'FINITE_SUPPORTED_WINDOWS_DESKTOP_OUTPUT_CONTAINMENT','effective_renderer':'NOT_OBSERVED',
        'effective_display_mode':'NOT_OBSERVED','global_limits_unchanged':True,'remote_export_absence_required':False,
        'ordinary_desktop_path':False}
    reasons=result['reasons'];config=selected.get('game_hiding') or {};owner={key:launch.get(key) for key in OWNER}
    if (config.get('v')!=2 or config.get('policy')!=result['policy'] or config.get('binding')!=selected.get('binding')
            or config.get('entry')!=selected.get('entry') or coverage.get('selection')!=selected):
        reasons.append('CONFIGURATION_NOT_SELECTED_OR_CHANGED');return result
    streams=coverage.get('streams') or {};sources=coverage.get('sources') or {};adverse=[]
    if (coverage.get('owner')!=owner or set(sources)!={'control','audit'}
            or any(not source or history.get(name+'_source')!=source for name,source in sources.items())):
        reasons.append('ORIGINAL_CONSUMED_SOURCE_BINDING_MISSING');return result
    for witness in coverage.get('adverse',[]):
        name='control' if witness.get('stream')=='control' else 'audit';row=witness.get('record') or {}
        if (witness.get('source')!=sources[name] or type(row.get('sequence')) is not int
                or not 0<row['sequence']<=coverage.get('sequences',{}).get(name,0)):
            reasons.append('UNBOUND_ADVERSE_EVIDENCE');continue
        try:_configured_row_source(row,sources[name],control=name=='control')
        except ValueError:reasons.append('UNBOUND_ADVERSE_EVIDENCE');continue
        if (row.get('kind')=='owned_game_event' and row.get('owner')==owner
                or witness.get('stream')=='audit-presentation' and row.get('kind')=='surface_classification' and row.get('verdict')=='GAME'):
            adverse.append(witness)
        else:reasons.append('UNRESOLVED_ADVERSE_OWNER_OR_PRODUCER')
    if adverse or any((row.get('owner')==owner or row.get('game_owner')==owner)
            and row.get('exposure') in ('VISIBLE','FOREGROUND','FOCUS') for row in outputs.get('dangers',[])):
        result.update(status='FAILED',evidence=deepcopy(adverse or outputs['dangers']));reasons.append('OBSERVED_APPLICABLE_LOCAL_GAME_EXPOSURE');return result
    if (set(streams)!={'control','audit'} or any(stream['source']!=sources[name] for name,stream in streams.items())):
        reasons.append('ORIGINAL_CONSUMED_SOURCE_INTERVAL_MISSING');result['capture_errors']=deepcopy(coverage.get('capture_errors',[]));return result
    if history.get('hidden_assessment')=='FAILED':reasons.append('FAILED_HISTORY_WITHOUT_ATTRIBUTABLE_RAW_EVIDENCE')
    try:
        material=checked_windowed_material(config.get('rendering'),selected.get('entry') or {})
        if any(material.get(key)!=selected.get(key) for key in ('domain','root','root_identity')):
            raise ValueError('original render material domain/root changed')
        handoff=launch.get('rendering_input') or {};original=material['files']['pdx_settings.txt'];proof=launch.get('owned_observation') or {}
        if (handoff.get('state')!='HANDED_OFF_BEFORE_RESUME' or handoff.get('input_lease_closed') is not True
                or handoff.get('selection')!=material['selection'] or handoff.get('material')!=material
                or any(handoff.get(key)!=original[key] for key in ('identity','bytes','sha256'))):
            raise ValueError('original typed rendering handoff is missing/changed/spent before handoff')
        moments=[datetime.fromisoformat(value) for value in (handoff['validated_at_utc'],proof['release_claimed_at_utc'],
            handoff['claimed_at_utc'],handoff['handed_off_at_utc'],proof['release_returned_at_utc'])]
        if any(value.tzinfo is None for value in moments) or moments!=sorted(moments):raise ValueError('original handoff/release clock order changed')
        if (proof.get('state')!='RELEASED' or proof.get('resume_previous_count')!=1
                or launch.get('native_world')!={'spec':selected.get('entry'),'binding':selected.get('binding')}
                or proof.get('precreate',{}).get('boundary')!=coverage.get('boundaries',{}).get('frontier')
                or {key:proof.get('precreate',{}).get('source',{}).get(key) for key in ('identity','generation')}!=streams['control']['source']
                or {key:proof.get('armed_source',{}).get(key) for key in ('identity','generation')}!=streams['control']['source']):
            raise ValueError('original pre-effect frontier/arm/release binding missing')
    except (KeyError,TypeError,ValueError) as error:reasons.append('ORIGINAL_MATERIAL_HANDOFF_OR_RELEASE: '+str(error))
    activation=coverage.get('activation') or {};scope=activation.get('scope') or {}
    if (scope.get('entry_spec')!=selected.get('entry') or scope.get('profile')!=selected.get('binding')
            or scope.get('launch')!={key:launch.get(key) for key in OWNER}
            or activation.get('source')!=str(Path(selected.get('root',''))/'logs/debug.log')
            or not activation.get('generation') or not activation.get('record')):
        reasons.append('ORIGINAL_ENGINE_ACTIVATION_SOURCE_NOT_QUALIFIED')
    if (history.get('status')!='CONTROL_AND_AUDIT_FINITE_CUT' or history.get('capture_complete') is not True
            or coverage.get('complete') is not True or coverage.get('capture_errors')
            or history.get('through_offset')!=streams['audit']['through_offset']):reasons.append('INCOMPLETE_RELEVANT_HISTORY_OR_CAPTURE')
    for name in ('control','audit'):
        stream=streams[name];bounds=coverage.get('boundaries' if name=='control' else 'audit_boundaries') or {};drain=coverage.get(name+'_drain') or {}
        if (set(bounds)!={'start','frontier','end'} or any(row.get('source')!=stream['source'] for row in bounds.values())
                or not 0<bounds.get('start',{}).get('sequence',0)<bounds.get('frontier',{}).get('sequence',0)<bounds.get('end',{}).get('sequence',0)
                    <drain.get('sequence',0)<=stream['sequence'] or drain.get('source')!=stream['source']):
            reasons.append('ORIGINAL_'+name.upper()+'_INTERVAL_END_OR_DRAIN_MISSING')
        for reference in stream['records']:
            row=reference['record']
            if row['kind']!='owned_business_sample':continue
            sample=row.get('sample') or {};request=sample.get('request') or {};release=sample.get('release') or {}
            if (request.get('selection')!=selected or request.get('channel')!=coverage.get('channel') or request.get('owner')!=owner
                    or release.get('request')!=request or release.get('release')!={key:(launch.get('owned_observation') or {}).get(key) for key in
                        ('state','release_claimed_at_utc','release_returned_at_utc','resume_previous_count','armed_source')}):continue
            try:
                state=check_window_business_sample(sample,sample['registration'],request,stream['scope_desktop'],
                    sample['capture_ordinal'],sample['census_serial'],version=window_scope_version(selected))
            except (KeyError,TypeError,ValueError):continue
            if state=='READY' and bounds.get('frontier',{}).get('sequence',0)<row['sequence']<bounds.get('end',{}).get('sequence',0):
                result['ordinary_desktop_path']=True;result['route_evidence']=deepcopy(reference)
    if not result['ordinary_desktop_path']:reasons.append('ACTUAL_ORDINARY_DESKTOP_OUTPUT_PATH_NOT_ESTABLISHED')
    settlement=coverage.get('settlement') or {};endpoint=settlement.get('endpoint') or {};retirement=settlement.get('retirement') or {};resources=coverage.get('resources') or {}
    if (settlement.get('endpoint_complete') is not True or settlement.get('restoration')!='RESTORED'
            or any(settlement.get(key) for key in ('recovery_error','end_error','retirement_error'))
            or settlement.get('end',{}).get('status')!='COMPLETE_HISTORICAL_CLOSING' or settlement['end'].get('prefix')!=history
            or endpoint.get('launch')!=owner or endpoint.get('domain')!=selected.get('domain')
            or endpoint.get('profile')!=selected.get('profile') or endpoint.get('restoration')!='RESTORED'
            or endpoint.get('owner',{}).get('attempt')!=owner.get('desktop') or endpoint.get('owner',{}).get('user_dir')!=selected.get('root')
            or endpoint.get('owner',{}).get('exe')!=owner.get('exe') or endpoint.get('pending') is not None or endpoint.get('slot_owner') is not None
            or endpoint.get('history_retained_unchanged') is not True or endpoint.get('semantic_endpoint_complete') is not True
            or retirement.get('ordered_normal') is not True or retirement.get('errors')
            or set(retirement.get('roles',{}))!={'helper','observer'} or any(row.get('terminal') is not True for row in retirement.get('roles',{}).values())
            or resources.get('cleanup_errors')!=[] or resources.get('retained_handles')!=0):reasons.append('ORIGINAL_SETTLEMENT_RETIREMENT_OR_LOCAL_TAIL_UNRESOLVED')
    if config.get('selected_local_receivers')!=[] or outputs.get('unresolved_receivers'):reasons.append('UNSUPPORTED_OR_UNSETTLED_LOCAL_GAME_RECEIVER')
    if 'closed' in outputs:reasons.append('CALLER_CLOSURE_FLAG_IS_NOT_EVIDENCE')
    ambient=[]
    for fact in coverage.get('facts',[]):
        attribution=fact.get('attribution') or {};current=attribution.get('current') or {};other=attribution.get('current_owner') or attribution.get('lifetime_identity');event=attribution.get('event') or {}
        if (type(other) is dict and set(other)==set(IDENTITY) and other.get('pid')==current.get('pid')
                and other.get('session')==owner.get('session') and type(current.get('hwnd')) is int
                and event.get('event_code')==0x800B and event.get('hwnd')==current['hwnd']
                and attribution.get('source')==streams['audit']['source'] and type(attribution.get('sequence')) is int
                and ntpath.normcase(other.get('exe',''))!=ntpath.normcase(owner.get('exe',''))
                and config.get('selected_local_receivers')==[] and not outputs.get('unresolved_receivers')):ambient.append(fact)
        else:reasons.append('UNRESOLVED_RELEVANT_LOCAL_EVENT')
    result['ambient_geometry_only']=deepcopy(ambient)
    result['expected_lifecycle']=deepcopy(coverage.get('expected_lifecycle'))
    if not reasons:result.update(status='PASS',full_hidden_acceptance=True)
    return result


def configured_game_hiding(selected,history,launch,local_outputs=None,*,coverage=None):
    """Finite configured local-display claim; old global diagnostics retain their meaning."""
    config=selected.get('game_hiding');coverage=coverage or {}
    if type(config) is dict and config.get('policy')=='configured-local-output-containment-v2':
        return _configured_containment(selected,history,launch,local_outputs or {},coverage)
    result={'policy':'configured-game-output-v1','status':'UNKNOWN','full_hidden_acceptance':False,
        'reasons':[],'global_limits_unchanged':True}
    if (type(config) is not dict or config.get('v')!=1 or config.get('policy')!=result['policy']
            or config.get('binding')!=selected.get('binding') or config.get('entry')!=selected.get('entry')):
        result['reasons']=['CONFIGURATION_NOT_SELECTED_OR_CHANGED'];return result
    owner={key:launch.get(key) for key in OWNER};outputs=local_outputs or {}
    dangers=coverage.get('dangers',[])+outputs.get('dangers',[])
    for danger in dangers:
        if (danger.get('owner')==owner or danger.get('game_owner')==owner) and danger.get('exposure') in ('VISIBLE','FOREGROUND','FOCUS'):
            result.update(status='FAILED',reasons=['OBSERVED_APPLICABLE_LOCAL_GAME_EXPOSURE'],evidence=deepcopy(danger));return result
    try:checked_windowed_material(config.get('rendering'),selected.get('entry') or {})
    except ValueError as error:result['reasons'].append(str(error))
    material=config.get('rendering') or {}
    if any(material.get(k)!=selected.get(k) for k in ('root','root_identity','domain')):
        result['reasons'].append('ORIGINAL_RENDER_MATERIAL_DOMAIN_CHANGED')
    if (history.get('status')!='CONTROL_AND_AUDIT_FINITE_CUT' or history.get('capture_complete') is not True
            or coverage.get('complete') is not True or coverage.get('capture_errors')):
        result['reasons'].append('INCOMPLETE_RELEVANT_HISTORY_OR_CAPTURE')
    if (launch.get('owned_observation',{}).get('state')!='RELEASED'
            or launch.get('native_world')!={'spec':selected.get('entry'),'binding':selected.get('binding')}
            or set(coverage.get('boundaries',{}))!={'start','frontier','end'} or coverage.get('owner')!=owner):
        result['reasons'].append('ORIGINAL_CREATION_RELEASE_IDENTITY_OR_FRONTIER_MISSING')
    activation=coverage.get('activation') or {};scope=activation.get('scope') or {}
    if (scope.get('entry_spec')!=selected.get('entry') or scope.get('profile')!=selected.get('binding')
            or scope.get('launch')!={key:launch.get(key) for key in ('desktop','pid','tid','created_filetime','session','exe')}
            or activation.get('source')!=str(Path(selected.get('root',''))/'logs/debug.log')
            or not activation.get('generation') or not activation.get('record')):
        result['reasons'].append('ORIGINAL_RENDER_CONSUMER_ENTRY_NOT_QUALIFIED')
    effective=coverage.get('effective_rendering') or {};evidence=effective.get('record') or {}
    if (effective.get('kind')!='NORMAL_ENGINE_RENDER_DIAGNOSTIC' or effective.get('owner')!=owner
            or effective.get('renderer')!='DX11' or effective.get('display_mode')!='windowed'
            or effective.get('material_selection')!=(config.get('rendering') or {}).get('selection')
            or effective.get('source')!=coverage.get('effective_rendering_source')
            or type(evidence.get('byte_offset')) is not int or evidence.get('source')!='debug'
            or evidence.get('generation')!=activation.get('generation') or not evidence.get('raw')):
        result['reasons'].append('ACTUAL_EFFECTIVE_RENDERER_AND_DISPLAY_MODE_NOT_OBSERVED')
    receivers=config.get('selected_local_receivers',[])
    if receivers or outputs.get('unresolved_receivers'):
        result['reasons'].append('UNSUPPORTED_OR_UNSETTLED_LOCAL_GAME_RECEIVER')
    if 'closed' in outputs:result['reasons'].append('CALLER_CLOSURE_FLAG_IS_NOT_EVIDENCE')
    facts=deepcopy(coverage.get('facts',[]));ignored=[]
    for fact in facts:
        attribution=fact.get('attribution') or {};descriptor=attribution.get('current') or {}
        identity=attribution.get('current_owner') or attribution.get('lifetime_identity')
        event=attribution.get('event') or {}
        # A bound unrelated geometry diagnostic is not evidence of picture/focus.
        unrelated=(type(identity) is dict and set(identity)==set(IDENTITY)
            and identity.get('pid')==descriptor.get('pid') and type(descriptor.get('hwnd')) is int
            and event.get('event_code')==0x800B and event.get('hwnd')==descriptor.get('hwnd')
            and attribution.get('source')==history.get('audit_source')
            and ntpath.normcase(identity.get('exe',''))!=ntpath.normcase(launch.get('exe',''))
            and not receivers and not outputs.get('unresolved_receivers'))
        if unrelated:ignored.append(deepcopy(fact))
        else:result['reasons'].append('UNRESOLVED_RELEVANT_LOCAL_EVENT');break
    if not result['reasons']:result.update(status='PASS',full_hidden_acceptance=True)
    result.update(facts=facts,ambient_geometry_only=ignored,
        scope='SUPPORTED_OWNED_LOCAL_WINDOWED_OUTPUT',remote_export_absence_required=False)
    return result


class ControlReader(FrontierReader):
    """One control writer/cursor; the independently growing audit is never an action cut."""
    SOURCE_NAME = 'control-events.jsonl'

    def __init__(self,run,channel,selected):
        super().__init__(run,channel,selected)
        self.control_binding = self.control_sample = self.control_begin = None
        self.business_candidate = None
        self.control_passes = []
        self.control_faults = []
        self.control_fault_rows = []
        self.control_danger_rows = []
        self.control_drain = None
        self.markers = {}
        self.audit = BroadAuditReader(run,channel,selected)
        self.point_failures=[];self.capture_recovery=None;self.point_barrier=None

    def audit_guard(self,*,closing=False):
        if self.control_binding is None:raise NoPreparationFrame('control binding pending')
        if bootstrap._read_json(self.run/'control-binding.json') != self.control_binding:
            raise ValueError('original control source/thread registration changed')
        control_audit_guard(self.run,self.selection,self.channel,self.control_binding['audit_anchor'],closing=closing)

    def configured_coverage(self,history,launch,*,activation=None,settlement=None,resources=None):
        """Project already-consumed raw facts; no additional Native/global query or cursor advance."""
        owner={key:launch.get(key) for key in OWNER}
        dangers=[]
        for row in self.control_danger_rows:
            dangers.append({'owner':deepcopy(row.get('owner')),'exposure':'FOREGROUND' if row.get('event_code')==3 else 'VISIBLE',
                'source':deepcopy(row.get('source')),'sequence':row.get('sequence')})
        errors=list(self.control_faults)
        if self.capture_failure is not None:errors.append(repr(self.capture_failure))
        value={'complete':history.get('capture_complete') is True and self.qualification is not None
                and self.control_drain is not None and self.audit.final_drain is not None,
            'owner':owner,'boundaries':deepcopy(self.boundaries),'capture_errors':errors,
            'facts':deepcopy(self.audit.facts),'dangers':dangers,
            'attribution':deepcopy(self.audit.classification_evidence),'activation':deepcopy(activation),
            'effective_rendering':deepcopy((self.audit.frame or {}).get('effective_rendering')),
            'effective_rendering_source':deepcopy((self.audit.frame or {}).get('effective_rendering_source'))}
        if self.selection.get('game_hiding',{}).get('policy')!='configured-local-output-containment-v2':return value
        value.update(selection=deepcopy(self.selection),channel=deepcopy(self.channel),streams={},adverse=[],
            sources={'control':deepcopy(self.source),'audit':deepcopy(self.audit.source)},sequences={'control':self.sequence,'audit':self.audit.sequence},
            audit_boundaries=deepcopy(self.audit.boundaries),control_drain=deepcopy(self.control_drain),audit_drain=deepcopy(self.audit.final_drain),
            settlement=deepcopy(settlement),resources=deepcopy(resources))
        for name,reader in (('control',self),('audit',self.audit)):
            try:value['streams'][name]=_configured_prefix(reader)
            except (OSError,TypeError,ValueError) as error:value['capture_errors'].append(str(error))
        if 'owner_terminal' in self.control_faults:
            lifecycle=_configured_expected_terminal(self,history,launch,value,settlement,resources)
            value['expected_lifecycle']=lifecycle
            if lifecycle['status']=='EXPECTED_TERMINAL_DURING_NORMAL_RECOVERY':
                remaining=lifecycle['control_annotations'];kept=[]
                for error in value['capture_errors']:
                    if error=='owner_terminal' and remaining:remaining-=1
                    else:kept.append(error)
                value['capture_errors']=kept
        if self.pending_exposures or self.audit.pending_exposures or not self.observer_ended or not self.audit.observer_ended:
            value['capture_errors'].append('unresolved original exposure or recording tail')
        for name,rows in (('control',self.control_danger_rows),('audit-owned',self.audit.owned_dangers),('audit-presentation',self.audit.presentation_rows)):
            for row in rows:value['adverse'].append({'stream':name,'source':deepcopy(self.source if name=='control' else self.audit.source),'record':deepcopy(row)})
        value['facts']=[deepcopy(fact) for fact in self.audit.facts if fact.get('reason') not in ('observer ended','surface UNRESOLVED','surface GAME')]
        for reference in value['streams'].get('audit',{}).get('records',[]):
            row=reference['record']
            if row['kind']=='surface_classification' and row.get('verdict')=='UNRESOLVED':
                value['facts'].append({'category':'unavailable','reason':'surface UNRESOLVED','attribution':{
                    'source':deepcopy(reference['source']),'sequence':row['sequence'],'current':deepcopy(row.get('current')),
                    'event':deepcopy(row.get('event')),'current_owner':deepcopy(row.get('current_owner')),
                    'lifetime_identity':deepcopy((row.get('lifetime') or {}).get('identity'))}})
        return value

    def consume(self,row):
        if (row.get('control_v') != 1 or row.get('collector_v') != 5
                or row.get('selection') != self.selection or row.get('producer_channel') != self.channel
                or row.get('sequence') != self.sequence+1 or row.get('source') != self.source
                or type(row.get('scope_desktop')) is not str
                or self.scope is not None and row['scope_desktop'] != self.scope):
            raise ValueError('independent control source/sequence/channel/scope changed')
        self.scope,self.sequence = row['scope_desktop'],row['sequence']
        kind = row['kind']
        if kind == 'control_setup':
            binding = bootstrap._read_json(self.run/'control-binding.json')
            anchor = binding['audit_anchor']
            if (self.control_binding is not None or row.get('binding') != control_binding_reference(binding)
                    or binding['selection'] != self.selection or binding['channel'] != self.channel
                    or binding['source'] != self.source or binding['helper'] != marker_helper(self.run)
                    or binding['thread']['tid'] <= 0 or binding['audit_anchor']['thread'] == binding['thread']
                    or binding['desktop_hook']['pid'] != 0
                    or (binding['desktop_hook']['low'],binding['desktop_hook']['high']) != (0x20,0x20)
                    or binding['marker_hook']['pid'] != binding['helper']['identity']['pid']
                    or (binding['marker_hook']['low'],binding['marker_hook']['high']) != (0x8001,0x8001)):
                raise ValueError('control registration/thread/helper binding differs')
            try:self.audit.read(_limit=anchor['offset'],_historical=True)
            except ValueError as error:
                if str(error) != 'no completed v2 observer sample':raise
            if (self.audit.sequence != anchor['sequence'] or self.audit.offset != anchor['offset']
                    or self.audit.source != anchor['source'] or self.audit.setup['hook'] != anchor['hook']
                    or self.audit.initialization['phase'] != 'SEALED' or self.audit.gate is None):
                raise ValueError('control has no actual finite setup/SEALED pre-Game anchor')
            self.control_binding = deepcopy(binding)
            self.setup = {'helper':binding['helper'],'hook':binding['marker_hook'],'source':self.source}
            self.proof_source,self.baseline,self.gate = self.source,True,self.audit.gate
            self.initialization,self.readiness_phase = self.audit.initialization,'PREPARING'
        elif self.control_binding is None:
            raise ValueError('control row precedes actual registration/anchor')
        elif kind=='point_measurement_failure' and capture_continuity(self.selection):
            failure=point_measurement_failure(row.get('failure'))
            scope=failure['business_scope']
            owner=validate_arm(bootstrap._read_json(self.run/'owned-arm.json'),self.selection,self.channel)['owner']
            if (scope.get('source')!=self.source or scope.get('owner')!=owner
                    or failure['business_scope'].get('channel')!=self.channel
                    or scope.get('capture_ordinal')!=self.ordinal or self.control_sample is None
                    or scope.get('census_serial')!=self.control_sample['serial']):
                raise ValueError('point failure has a different original source/ordinal/channel')
            self.point_failures.append(deepcopy(row));self.business_candidate=self.business_sample_at_health=None
            self.point_barrier={'sequence':row['sequence'],'offset':self.offset,'serial':scope['census_serial']}
        elif kind=='capture_only_recovery' and capture_continuity(self.selection):
            owner=validate_arm(bootstrap._read_json(self.run/'owned-arm.json'),self.selection,self.channel)['owner']
            intent=capture_recovery_intent(self.run,self.selection,self.channel,owner)
            if self.capture_recovery is not None or row.get('intent')!=intent or row.get('source')!=intent['sources']['control']:
                raise ValueError('control recovery acknowledgement changed/duplicated')
            self.capture_recovery=deepcopy(row);self.business_candidate=self.business_sample_at_health=None
        elif kind in ('control_marker','helper_nonmarker','owned_game_event','desktop_event'):
            hook = row.get('hook')
            if (row.get('ordinal') != self.ordinal+1 or row.get('callback_depth') != 1
                    or type(hook) is not dict or not hook['low'] <= row['event_code'] <= hook['high']):
                raise ValueError('control raw event lost/reentered or has wrong native hook')
            self.ordinal += 1
            if kind == 'helper_nonmarker':
                if (hook != self.control_binding['marker_hook'] or row['event_code'] != 0x8001
                        or any(type(row.get(key)) is not int for key in
                            ('hwnd','thread_id','object_id','child_id','event_tick_ms','event_code'))
                        or row['hwnd'] in self.control_binding['helper']['windows'].values()):
                    raise ValueError('invalid/nonmarker downgrade of actual helper event')
            elif kind == 'control_marker':
                helper = self.control_binding['helper']
                roles = [role for role,hwnd in helper['windows'].items() if hwnd == row['hwnd']]
                if (hook != self.control_binding['marker_hook'] or row['event_code'] != 0x8001
                        or row['thread_id'] != helper['tid'] or len(roles) != 1 or roles[0] in self.markers
                        or row['object_id'] != 0 or row['child_id'] != 0):
                    raise ValueError('wrong/duplicate actual helper marker')
                self.markers[roles[0]] = deepcopy(row)
            else:
                if kind == 'desktop_event':
                    if hook != self.control_binding['desktop_hook']:raise ValueError('wrong input hook')
                    self.control_faults.append('input desktop transition')
                else:
                    if (self.business_registration is None or hook not in self.business_registration['hooks']
                            or row.get('owner') != self.business_registration['owner']):
                        raise ValueError('foreign owner/native event filter')
                    if row['event_code'] in (3,0x8002) or row['event_code']==0x8000 and row['object_id']==row['child_id']==0:
                        self.control_faults.append('owned Game presentation/escape')
                        self.control_danger_rows.append(deepcopy(row))
        elif kind == 'control_boundary':
            role = row['role']
            marker = self.markers.get(role)
            if (marker is None or role in self.boundaries or row['ordinal'] != marker['ordinal']
                    or row['hook'] != self.setup['hook']):raise ValueError('control boundary has no exact raw marker')
            receipt = boundary_receipt(self.run,role,self.selection,self.channel,self.setup['helper'],self.setup['hook'],self.source)
            self.boundaries[role],self.boundary_receipts[role] = deepcopy(row),receipt
        elif kind == 'owned_armed':
            request = validate_arm(bootstrap._read_json(self.run/'owned-arm.json'),self.selection,self.channel)
            self.business_registration = deepcopy(business_registration(row['armed'],request,self.setup,self.source))
        elif kind == 'control_pass_begin':
            if self.control_begin is not None or row['serial'] != len(self.control_passes)+1:
                raise ValueError('lost/nested control pass')
            self.control_begin = deepcopy(row)
        elif kind == 'control_sample':
            begin = self.control_begin
            if (begin is None or row['serial'] != begin['serial'] or row['capture_ordinal'] != self.ordinal
                    or row['thread'] != self.control_binding['thread'] or row['input_desktop'] != self.scope
                    or row['caller_desktop'] != self.scope or row['audit']['anchor'] != control_anchor_reference(self.control_binding['audit_anchor'])
                    or row['audit']['thread'] != self.control_binding['audit_anchor']['thread']
                    or row['audit'].get('thread_alive') is not True
                    or not 0 <= row['monotonic']-begin['monotonic'] < float('inf')
                    or row['monotonic']-begin['monotonic'] > 1
                        and not (continuous_capture(self.selection) and self.qualification is not None)):
                raise ValueError('control sample lacks actual independent current thread/audit pass')
            self.control_sample = deepcopy(row)
            self.sample_complete = {'serial':row['serial'],'begin_sequence':begin['sequence'],
                'end_sequence':row['sequence'],'frontier_ordinal':self.boundaries.get('frontier',{}).get('ordinal')}
            self.control_begin = None
            self.control_passes.append(deepcopy(row))
        elif kind == 'owned_business_sample':
            if owned_window_scope_policy(self.selection):self.consume_window_business(row)
            self.business_candidate = deepcopy(row)
        elif kind == 'control_health':
            if (self.control_sample is None or row['sample_sequence'] != self.control_sample['sequence']
                    or row['counts']['samples'] != len(self.control_passes)
                    or row['counts']['event_callbacks'] != self.ordinal or row['pump']['empty'] is not True
                    or row['control_binding'] != control_binding_reference(self.control_binding)):
                raise ValueError('control health was not produced by the completed current native pass')
            self.frame = deepcopy(row)
            self.frame['control_binding'] = deepcopy(self.control_binding)
            self.sample_at_health = deepcopy(self.sample_complete)
            self.business_sample_at_health = (deepcopy(self.business_candidate)
                if self.business_candidate is not None and self.business_candidate['sequence']==row['sequence']-1 else None)
        elif kind == 'control_qualified':
            if (self.qualification is not None or len(self.control_passes) != 2 or self.frame is None
                    or row['frame_sequence'] != self.frame['sequence'] or row['deadline_monotonic'] != self.startup_deadline
                    or row['monotonic'] >= self.startup_deadline or self.control_faults
                    or any(not 0 <= row['monotonic']-sample['monotonic'] <= 1 for sample in self.control_passes)):
                raise ValueError('control qualification lacks two actual fresh original-deadline passes')
            self.qualification = {**deepcopy(row),'phase':'QUALIFIED'}
            self.readiness_phase = 'QUALIFIED'
        elif kind in ('fault','owner_terminal'):
            self.control_faults.append(row.get('error',kind))
            if kind=='fault':self.control_fault_rows.append(deepcopy(row))
        elif kind == 'control_drain':
            receipt = boundary_receipt(self.run,'end',self.selection,self.channel,self.setup['helper'],self.setup['hook'],self.source)
            end = {'ordinal':self.boundaries.get('end',{}).get('ordinal'),
                'requested_utc':receipt['request']['requested_utc'],'deadline_monotonic':receipt['request']['deadline_monotonic']}
            if (row.get('end') != end or 'end' not in self.boundaries
                    or row['sequence'] <= self.boundaries['end']['sequence']
                    or row.get('capture_ordinal') != self.ordinal or row.get('thread') != self.control_binding['thread']
                    or row.get('pump',{}).get('empty') is not True
                    or row['monotonic'] >= receipt['request']['deadline_monotonic']):
                raise ValueError('control final drain lacks the actual same-hook end/native cut')
            self.control_drain = deepcopy(row)
        elif kind == 'control_end':self.observer_ended = True;self.end_offset = self.offset
        elif kind != 'hook_cleanup':raise ValueError('unknown control record kind: '+str(kind))

    def after_sync(self):
        for role in self.boundaries:self.synced_boundaries.add(role)

    def read(self,*,now=None,_closing=False):
        historical = _closing and _historical_closing(self.run,self.selection,self.channel,self.capture_recovery)
        view = Reader.read(self,now=now,_closing=historical)
        closing = closing_state(self.run,self.selection)
        self.audit_guard(closing=closing!='OPEN' or _closing and capture_continuity(self.selection))
        current=self.business_sample_at_health;barrier=self.point_barrier
        recovered=(current is not None and self.frame.get('healthy') is True
            and (barrier is None or current['sequence']>barrier['sequence']
                and current['sample']['census_serial']>barrier['serial'])
            and current['sample'].get('window_scope',{}).get('private_unavailable') is None)
        view.update(surface_setup=deepcopy(self.setup),baseline=self.baseline,baseline_gate=deepcopy(self.gate),
            boundaries=deepcopy(self.boundaries),closing=closing,capture_ordinal=self.ordinal,
            frontier_sample=deepcopy(self.sample_at_health),latest_frontier_sample=deepcopy(self.sample_at_health),
            pending_control_pass=deepcopy(self.control_begin),
            sample_pending=self.control_begin is not None,readiness_qualification=deepcopy(self.qualification),
            facts=deepcopy(self.audit.facts),purpose=CREATION_PURPOSE,
            owned_business=deepcopy(self.business_sample_at_health),
            hidden_assessment={'status':'UNKNOWN' if self.point_failures else 'NOT_PROVED','audit_attribution_pending':True},
            control={'run':str(self.run),'binding':deepcopy(self.control_binding),
                'sample_sequence':self.frame['sample_sequence'],'faults':list(self.control_faults),'ended':self.observer_ended,
                'point_failures':deepcopy(self.point_failures[:1]),'point_failure_count':len(self.point_failures),
                'point_barrier':deepcopy(barrier),'point_recovered':recovered,'capture_recovery':deepcopy(self.capture_recovery)})
        if historical:
            view.update(kind='HISTORICAL_CLOSING_OBSERVATION',purpose=CLOSING_PURPOSE,authority=False)
        return view

    def preparing_guard(self):
        self.preparation_binding()
        if self.capture_failure is not None:raise ValueError('control capture failed')
        if self.qualification is None and time.monotonic() >= self.startup_deadline:
            raise ValueError('original control startup deadline expired')
        if self.control_binding is not None:self.audit_guard()
        if (self.control_faults or self.observer_ended or self.boundaries
                or any((self.run/name).exists() for name in ('interval-stop.json','interval-result.json','owned-arm.json','controller-stop.json','abort.json'))):
            raise ValueError('control preparation faulted/stopped/started')

    def preparation(self):
        self.preparing_guard()
        reason = 'INDEPENDENT_CONTROL_SETUP_PENDING'
        if (self.run/self.SOURCE_NAME).exists() and (self.run/'control-binding.json').exists():
            try:view = self.read()
            except NoPreparationFrame:pass
            else:
                self.preparing_guard()
                if self.qualification is not None:
                    try:check_control_cut(view)
                    except ObservationNotReady as error:reason=str(error)
                    else:return {'kind':'PREPARATION_READINESS','status':'QUALIFIED','view':view}
        return {'kind':'PREPARATION_READINESS','status':'PENDING','reason':reason,'preparation_state':self.preparation_state()}

    def intact_operational(self,*,closing=False,preparing=False):
        self.preparation_binding();self.audit_guard(closing=closing)
        if capture_continuity(self.selection):
            path=self.run/'capture-only-recovery.json'
            if path.exists() or self.capture_recovery is not None:
                owner=validate_arm(bootstrap._read_json(self.run/'owned-arm.json'),self.selection,self.channel)['owner']
                value=capture_recovery_intent(self.run,self.selection,self.channel,owner)
                if self.capture_recovery is not None and self.capture_recovery['intent']!=value:
                    raise ValueError('original capture-only intent changed/disappeared')
                if not closing:raise ValueError('capture-only recovery has no new-effect authority')
        if self.capture_failure is not None or self.control_faults and not closing or self.observer_ended and not closing:
            raise ValueError('control history/fault/completion refuses authority')

    def operational_readiness(self,*,closing=False):
        try:view = self.read(_closing=closing) if capture_continuity(self.selection) else self.read()
        except (NoPreparationFrame,StalePreparationFrame):
            self.intact_operational(closing=closing)
            return {'status':'NOT_READY','reason':'CURRENT_CONTROL_FRAME_PENDING'}
        self.intact_operational(closing=closing)
        view['purpose'] = CLOSING_PURPOSE if closing else CREATION_PURPOSE
        try:check_control_cut(view,closing=closing)
        except ObservationNotReady as error:return {'status':'NOT_READY','reason':str(error)}
        return {'status':'READY','view':view}

    def business_readiness(self):
        outcome = self.operational_readiness()
        if outcome['status']=='READY':
            outcome['view']['purpose'] = BUSINESS_PURPOSE
            try:check_business_cut(outcome['view'])
            except ObservationNotReady as error:return {'status':'NOT_READY','reason':str(error)}
        return outcome

    def loading_readiness(self):
        if not loading_policy(self.selection):raise ValueError('loading purpose was not selected')
        outcome = self.operational_readiness()
        if outcome['status']=='READY':
            view=outcome['view'];view.update(kind='LOADING_OBSERVATION',purpose=LOADING_PURPOSE,authority=False)
            try:check_loading_cut(view)
            except ObservationNotReady as error:return {'status':'NOT_READY','reason':str(error)}
        return outcome

    def confirm_loading(self,view):
        outcome=self.loading_readiness()
        if outcome['status']!='READY':raise ObservationNotReady(outcome['reason'])
        current=outcome['view']
        if (any(current['source'][key] != view['source'][key] for key in ('identity','generation'))
                or current['source']['finite_eof'] < view['source']['finite_eof']
                or current['control']['binding'] != view['control']['binding']):
            raise ValueError('loading reread has different source/registration')
        self.confirm_point_barrier(view,current)
        check_loading_cut(view);check_loading_cut(current)

    def intact_business(self):self.intact_operational()

    def confirm_business(self,view):
        current = self.read();current['purpose'] = BUSINESS_PURPOSE
        if (any(current['source'][key] != view['source'][key] for key in ('identity','generation'))
                or current['source']['finite_eof'] < view['source']['finite_eof']
                or current['control']['binding'] != view['control']['binding']):
            raise ValueError('business reread has a different control source/registration')
        self.confirm_point_barrier(view,current)
        check_business_cut(view)
        check_business_cut(current)

    def confirm_point_barrier(self,view,current):
        if not capture_continuity(self.selection):return
        barrier=current['control'].get('point_barrier')
        if barrier is not None:
            point=view.get('owned_business')
            if (point is None or view['source']['finite_eof']<=barrier['offset']
                    or view['frame']['sequence']<=barrier['sequence'] or point['sequence']<=barrier['sequence']
                    or point['sample']['census_serial']<=barrier['serial']):
                raise ObservationNotReady('pre-failure point cannot be relabelled or reused')

    def closing_boundary(self):
        self.preparation_binding();self.audit_guard(closing=True)
        if self.capture_failure is not None or 'end' not in self.synced_boundaries:
            raise ObservationNotReady('actual correlated end boundary has not been consumed')
        boundary = self.boundaries['end']
        receipt = boundary_receipt(self.run,'end',self.selection,self.channel,self.setup['helper'],self.setup['hook'],self.source)
        if boundary['source'] != self.source or boundary['monotonic'] >= receipt['request']['deadline_monotonic']:
            raise ValueError('historical end boundary is foreign/late')
        return {'status':'CORRELATED_END_BOUNDARY','authority':False,'source':deepcopy(self.source),
            'boundary':deepcopy(boundary),'receipt':deepcopy(receipt),'through_offset':self.offset}

    def finish_closing(self,*,boundary=None,retirement=None):
        if (boundary is None or boundary.get('status')!='CORRELATED_END_BOUNDARY'
                or retirement is None or retirement.get('ordered_normal') is not True or retirement.get('errors')
                or any(retirement.get('roles',{}).get(role,{}).get('terminal') is not True for role in ('observer','helper'))):
            raise ValueError('historical final validation requires original end and actual normal retirement')
        for name in ('audit-completion.json','control-completion.json','control-thread-joined.json'):
            if not (self.run/name).exists():raise ObservationNotReady('both real observer threads have not completed')
        historical = _historical_closing(self.run,self.selection,self.channel,self.capture_recovery)
        Reader.read(self,_historical=True,_closing=historical)
        control = bootstrap._read_json(self.run/'control-completion.json')
        audit = bootstrap._read_json(self.run/'audit-completion.json')
        joined = bootstrap._read_json(self.run/'control-thread-joined.json')
        if (control['source'] != self.source or control['thread'] != self.control_binding['thread']
                or control['errors'] or audit['errors'] or audit['source'] != self.control_binding['audit_anchor']['source']
                or control['offset'] != self.offset or control['sequence'] != self.sequence or not self.observer_ended
                or joined != {'thread':self.control_binding['thread'],'source':self.source,'joined':True}
                or self.control_drain is None or control.get('drain_sequence') != self.control_drain['sequence']
                or boundary['source'] != self.source or boundary['boundary'] != self.boundaries['end']):
            raise ValueError('independent thread cleanup/source incomplete')
        danger_sequences={row['sequence'] for row in self.control_danger_rows if row['event_code'] in (3,0x8002)}
        if any(row.get('error')!='CK3 foreground/show event occurred on the observed input desktop'
               or row.get('category')!='DANGER' or row.get('event_sequence') not in danger_sequences for row in self.control_fault_rows):
            raise ValueError('real control capture failure remains in the final prefix')
        self.audit.read(_limit=audit['offset'],_historical=True,_closing=historical)
        if (self.audit.sequence != audit['sequence'] or self.audit.end_offset is None
                or self.audit.final_drain is None or set(self.audit.boundaries) != self.BOUNDARY_ROLES
                or self.audit.final_drain['monotonic'] >= boundary['receipt']['request']['deadline_monotonic']):
            raise ValueError('missing whole-audit final cut; no hidden acceptance')
        self.audit_guard(closing=True)
        continuity=capture_continuity(self.selection)
        if continuity and (self.capture_recovery is None or self.audit.capture_recovery is None
                or self.capture_recovery['intent']!=self.audit.capture_recovery['intent']):
            raise ValueError('capture-only recovery lacks both original stream acknowledgements')
        result={'status':'CONTROL_AND_AUDIT_FINITE_CUT','authority':False,'control_source':deepcopy(self.source),
            'audit_source':deepcopy(self.audit.source),'through_offset':audit['offset'],
            'facts':deepcopy(self.audit.facts),'hidden_assessment':'FAILED' if self.audit.presentation_rows or self.audit.owned_dangers or self.control_danger_rows else 'UNKNOWN' if continuity else 'NOT_PROVED',
            'full_hidden_acceptance':False}
        if continuity:result.update(point_failures=deepcopy(self.point_failures),capture_complete=True,
            presentation_coverage='CONFIGURED_PRESENTERS_AND_PENDING_WORK_NOT_PROVED')
        return result
