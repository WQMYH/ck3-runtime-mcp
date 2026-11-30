"""Host-owned Windows Jobs for held roots and their ordinary descendants.

The original CLI/MCP host retains both kernel references until finish. Its death
closes the Job handle and kills members. Records contain identity, never handles.
The caller serializes durable record updates across processes.
"""
import ctypes as C
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import ntpath
import threading
import time


class Error(RuntimeError):
    pass


DWORD, HANDLE, BOOL = C.c_uint32, C.c_void_p, C.c_int
_LOCK = threading.RLock()
_POOL = {}
_KEY = 'owned_process_group'
_ROOT_KEYS = ('desktop', 'exe', 'pid', 'created_filetime', 'session')


class Accounting(C.Structure):
    _fields_ = [(n, C.c_int64) for n in ('user', 'kernel', 'period_user', 'period_kernel')] + [
        ('page_faults', DWORD), ('total', DWORD), ('active', DWORD), ('terminated', DWORD)]


class BasicLimits(C.Structure):
    _fields_ = [('process_time', C.c_int64), ('job_time', C.c_int64), ('flags', DWORD),
                ('min_working_set', C.c_size_t), ('max_working_set', C.c_size_t),
                ('process_limit', DWORD), ('affinity', C.c_size_t),
                ('priority', DWORD), ('scheduling', DWORD)]


class ExtendedLimits(C.Structure):
    _fields_ = [('basic', BasicLimits), ('io', C.c_uint64 * 6),
                ('process_memory', C.c_size_t), ('job_memory', C.c_size_t),
                ('peak_process_memory', C.c_size_t), ('peak_job_memory', C.c_size_t)]


class _Custody:
    def __init__(self, api, root, host, job, process):
        self.api, self.root, self.host = api, dict(root), dict(host)
        self.handles = {'job': job, 'root': process}
        self.closed = {'job': False, 'root': False}
        self.terminal_verified = False


def _now():
    return datetime.now(timezone.utc)


def _root(record):
    result = {key: record[key] for key in _ROOT_KEYS}
    if (not isinstance(result['desktop'], str) or not result['desktop']
            or len(result['desktop']) > 200 or any(c in result['desktop'] for c in '\\/?\0')
            or not isinstance(result['exe'], str) or not ntpath.isabs(result['exe'])
            or len(ntpath.splitdrive(result['exe'])[0]) != 2
            or type(result['pid']) is not int or not 0 < result['pid'] < 2**32
            or type(result['created_filetime']) is not int or not 0 < result['created_filetime'] < 2**64
            or type(result['session']) is not int or not 0 <= result['session'] < 2**32):
        raise Error('invalid original process-group identity')
    result['exe'] = ntpath.normcase(ntpath.normpath(result['exe']))
    return result


def _name(root):
    digest = hashlib.sha256(json.dumps(root, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return 'Local\\CK3RT_owned_' + digest


def _configure(api):
    k = api.k32
    signatures = {
        'CreateJobObjectW': ((C.c_void_p, C.c_wchar_p), HANDLE),
        'OpenJobObjectW': ((DWORD, BOOL, C.c_wchar_p), HANDLE),
        'SetInformationJobObject': ((HANDLE, C.c_int, C.c_void_p, DWORD), BOOL),
        'AssignProcessToJobObject': ((HANDLE, HANDLE), BOOL),
        'IsProcessInJob': ((HANDLE, HANDLE, C.POINTER(BOOL)), BOOL),
        'QueryInformationJobObject': ((HANDLE, C.c_int, C.c_void_p, DWORD, C.POINTER(DWORD)), BOOL),
        'TerminateJobObject': ((HANDLE, DWORD), BOOL),
        'DuplicateHandle': ((HANDLE, HANDLE, HANDLE, C.POINTER(HANDLE), DWORD, BOOL, DWORD), BOOL),
        'GetProcessId': ((HANDLE,), DWORD),
        'GetCurrentProcessId': ((), DWORD),
        'GetCurrentProcess': ((), HANDLE),
        'ProcessIdToSessionId': ((DWORD, C.POINTER(DWORD)), BOOL),
        'CloseHandle': ((HANDLE,), BOOL),
    }
    for name, (arguments, result) in signatures.items():
        function = getattr(k, name)
        function.argtypes, function.restype = arguments, result
    return k


def _checked(value, operation):
    if not value:
        error = C.WinError(C.get_last_error())
        error.add_note(operation)
        raise error
    return value


def _session(k, pid):
    result = DWORD()
    _checked(k.ProcessIdToSessionId(pid, C.byref(result)), 'ProcessIdToSessionId')
    return result.value


def _host(api):
    k = api.k32
    _, created = api.identity(k.GetCurrentProcess())
    return {'pid': int(k.GetCurrentProcessId()), 'created_filetime': created}


def _check_root(api, process, root, *, live=False):
    k = api.k32
    image, created = api.identity(process)
    if (ntpath.normcase(ntpath.normpath(str(image))) != root['exe']
            or created != root['created_filetime'] or k.GetProcessId(process) != root['pid']
            or _session(k, root['pid']) != root['session'] or (live and not api.running(process))):
        raise Error('held process differs from original process-group identity')


def _guard(record, proof, guard):
    if guard is not None:
        guard()
    if record.get(_KEY) is not proof or proof['root'] != _root(record) or proof['name'] != _name(proof['root']):
        raise Error('original process-group record/identity changed')


def _failure(proof, error):
    failure = {'at_utc': _now().isoformat(), 'type': type(error).__name__,
               'error': str(error), 'winerror': getattr(error, 'winerror', None)}
    proof.setdefault('first_failure', failure)
    proof.update(phase='UNKNOWN', failure=failure)


def _close(api, k, handle, proof, save):
    try:
        _checked(k.CloseHandle(handle), 'CloseHandle owned process-group reference')
    except Exception as error:
        proof['handle_close_error'] = str(error)
        try:
            api.retain_failed_close(handle, k.CloseHandle, error)
            proof['handle_custody'] = 'NATIVE_API'
        except Exception as custody_error:
            proof['handle_custody_error'] = str(custody_error)
        _failure(proof, error)
        save()
        raise


def _root_live(entry):
    if entry.terminal_verified:
        return False
    process = entry.handles['root']
    if not process:
        raise Error('original duplicated root reference is unavailable')
    running = bool(entry.api.running(process))
    if running:
        try:
            _check_root(entry.api, process, entry.root)
        except Exception:
            # Image queries may fail once exit starts. The retained object,
            # verified before pooling, cannot become a different process.
            if entry.api.running(process):
                raise
            running = False
    if not running:
        entry.terminal_verified = True
    return running


def _entry(record):
    proof = record[_KEY]
    root = _root(record)
    if (proof.get('v') != 1 or proof.get('assigned') is not True
            or proof.get('root') != root or proof.get('name') != _name(root)):
        raise Error('original assigned Job binding missing/changed')
    entry = _POOL.get(proof['name'])
    if (entry is None or entry.root != root or entry.host != proof.get('custodian')
            or _host(entry.api) != entry.host):
        raise Error('original process-group host custody is unavailable/foreign')
    if _session(entry.api.k32, entry.host['pid']) != root['session']:
        raise Error('original process-group Windows session changed')
    if entry.handles['root']:
        _root_live(entry)
    elif not (entry.closed['root'] and entry.terminal_verified):
        raise Error('original duplicated root reference is unresolved')
    if not entry.handles['job'] and not entry.closed['job']:
        raise Error('original Job reference is unresolved')
    return entry


def host_owns(record):
    """True only for the original live host and its actual retained binding."""
    with _LOCK:
        try:
            _entry(record)
            return True
        except Exception:
            return False


def root_running(record):
    """Wait on the held duplicate; missing/foreign custody is never terminal proof."""
    with _LOCK:
        entry = _entry(record)
        return _root_live(entry)


def bind(api, process_handle, record, save, guard):
    """Assign once before ResumeThread, retaining both references in this host."""
    if not callable(save) or not callable(guard):
        raise Error('durable save and original held-root guard required')
    with _LOCK:
        if _KEY in record:
            raise Error('process-group binding already claimed; never recreate/reassign')
        root, k = _root(record), _configure(api)
        guard()
        if _session(k, k.GetCurrentProcessId()) != root['session']:
            raise Error('Local Job namespace belongs to another Windows session')
        _check_root(api, process_handle, root, live=True)
        host = _host(api)
        proof = {'v': 1, 'phase': 'CREATE_CLAIMED', 'root': root, 'name': _name(root),
                 'custodian': host, 'assigned': False, 'created_at_utc': _now().isoformat(),
                 'policy': 'host-custody-kill-on-close-no-breakaway-v1'}
        record[_KEY] = proof
        job = duplicate = None
        try:
            save()
            _guard(record, proof, guard)
            C.set_last_error(0)
            job = k.CreateJobObjectW(None, proof['name'])
            code = C.get_last_error()
            _checked(job, 'CreateJobObjectW owned group')
            if code == 183:
                raise Error('owned Job name already exists; no assignment')
            limits = ExtendedLimits()
            limits.basic.flags = 0x2000  # KILL_ON_JOB_CLOSE; neither breakaway flag.
            _checked(k.SetInformationJobObject(job, 9, C.byref(limits), C.sizeof(limits)),
                     'SetInformationJobObject host-death containment')
            value = HANDLE()
            current = k.GetCurrentProcess()
            _checked(k.DuplicateHandle(current, process_handle, current, C.byref(value), 0, False, 2),
                     'DuplicateHandle original owned root')
            duplicate = value.value
            _check_root(api, duplicate, root, live=True)
            proof.update(phase='ASSIGN_CLAIMED', assignment_claimed_at_utc=_now().isoformat())
            save()
            _guard(record, proof, guard)
            _check_root(api, process_handle, root, live=True)
            _checked(k.AssignProcessToJobObject(job, process_handle), 'AssignProcessToJobObject')
            member = BOOL()
            _checked(k.IsProcessInJob(process_handle, job, C.byref(member)), 'IsProcessInJob exact Job')
            if not member.value:
                raise Error('original root membership not confirmed')
            _guard(record, proof, guard)
            _POOL[proof['name']] = _Custody(api, root, host, job, duplicate)
            job = duplicate = None
            proof.update(phase='BOUND', assigned=True, bound_at_utc=_now().isoformat())
            save()
        except Exception as error:
            _failure(proof, error)
            save()
            raise
        finally:
            # Only pre-custody failure locals close here. Successful bind retains.
            errors = []
            for handle in (job, duplicate):
                if handle:
                    try:
                        _close(api, k, handle, proof, save)
                    except Exception as error:
                        errors.append(error)
            if errors:
                raise errors[0]
        return proof


def _deadline(proof, deadline, save):
    if type(deadline) not in (int, float) or not math.isfinite(deadline):
        raise Error('finite original process-group deadline required')
    mono, now = time.monotonic(), _now()
    end = now + timedelta(seconds=max(0, deadline - mono))
    original = proof.get('finish')
    if original is None:
        proof['finish'] = {'started_at_utc': now.isoformat(), 'deadline_at_utc': end.isoformat(),
                           'deadline_monotonic': deadline}
        save()
        original = proof['finish']
    old_end = datetime.fromisoformat(original['deadline_at_utc'])
    started = datetime.fromisoformat(original['started_at_utc'])
    old_mono = original['deadline_monotonic']
    if (old_end.utcoffset() != timedelta(0) or started.utcoffset() != timedelta(0)
            or old_end < started or type(old_mono) not in (int, float) or not math.isfinite(old_mono)):
        raise Error('invalid retained process-group deadline')
    tighter, tighter_end = min(deadline, old_mono), min(end, old_end)
    if tighter != old_mono or tighter_end != old_end:
        original.update(deadline_monotonic=tighter, deadline_at_utc=tighter_end.isoformat())
        save()
    if now < started:
        return mono
    return min(tighter, mono + max(0, (tighter_end - now).total_seconds()))


def _close_entry(api, entry, proof, save):
    errors = []
    for key in ('job', 'root'):
        handle, entry.handles[key] = entry.handles[key], None
        if handle:
            try:
                _close(api, api.k32, handle, proof, save)
                entry.closed[key] = True
            except Exception as error:
                errors.append(error)  # Never re-close an uncertain numeric handle.
    proof['references_closed'] = dict(entry.closed)
    if errors or not all(entry.closed.values()):
        raise Error('original process-group references remain unresolved')


def finish(api, record, save, *, deadline, guard=None, sleep=time.sleep):
    """Same-host finalization after root exit; no named lookup or foreign effects."""
    with _LOCK:
        proof = record.get(_KEY)
        if not isinstance(proof, dict):
            return {'v': 1, 'phase': 'UNKNOWN', 'error': 'original process-group record missing'}
        if proof.get('phase') == 'EMPTY' and proof.get('name') not in _POOL:
            # Historical confirmation, no new custody or authority is acquired.
            try:
                if (proof.get('custodian') != _host(api) or proof.get('root') != _root(record)
                        or proof.get('name') != _name(_root(record))
                        or proof.get('v') != 1 or proof.get('assigned') is not True
                        or proof.get('references_closed') != {'job': True, 'root': True}
                        or type(proof.get('active_processes')) is not int or proof['active_processes'] != 0
                        or proof.get('empty_proof') != 'VERIFIED_ACTIVE_PROCESS_ZERO'
                        or record.get('phase') != 'EXITED'):
                    raise Error('historical group belongs to another host/root')
                return proof
            except Exception as error:
                return {**proof, 'phase': 'UNKNOWN', 'error': str(error)}
        try:
            entry = _entry(record)
        except Exception as error:
            return {**proof, 'phase': 'UNKNOWN', 'error': str(error)}  # No foreign save/OS effect.
        try:
            _guard(record, proof, guard)
            if record.get('phase') != 'EXITED' or root_running(record):
                raise Error('same original root must be verified EXITED before group termination')
            if proof.get('handle_close_error'):
                raise Error('previous process-group reference closure remains unresolved')
            limit = _deadline(proof, deadline, save)
            k = _configure(api)
            if not all(entry.closed.values()):
                while True:
                    _guard(record, proof, guard)
                    accounting, length = Accounting(), DWORD()
                    _checked(k.QueryInformationJobObject(entry.handles['job'], 1, C.byref(accounting),
                                                         C.sizeof(accounting), C.byref(length)), 'QueryInformationJobObject accounting')
                    if length.value != C.sizeof(accounting):
                        raise Error('incomplete Job accounting result')
                    proof.update(active_processes=accounting.active, last_query_at_utc=_now().isoformat())
                    if accounting.active == 0:
                        break
                    if time.monotonic() >= limit:
                        raise Error('original process-group deadline exhausted; membership still active')
                    if 'termination_claimed_at_utc' not in proof:
                        proof.update(phase='TERMINATION_CLAIMED', termination_claimed_at_utc=_now().isoformat())
                        save()
                        _guard(record, proof, guard)
                        if time.monotonic() >= limit:
                            raise Error('original deadline expired after termination claim; no call')
                        _checked(k.TerminateJobObject(entry.handles['job'], 1), 'TerminateJobObject original group')
                        proof.update(phase='WAITING', termination_returned_at_utc=_now().isoformat())
                        save()
                        continue
                    sleep(min(0.05, max(0, limit - time.monotonic())))
                _close_entry(api, entry, proof, save)
            _guard(record, proof, guard)
            proof.update(phase='EMPTY', active_processes=0, empty_proof='VERIFIED_ACTIVE_PROCESS_ZERO',
                         empty_at_utc=_now().isoformat(), references_closed=dict(entry.closed))
            save()
            _POOL.pop(proof['name'], None)
        except Exception as error:
            _failure(proof, error)
            save()
        return proof


def _fresh_root_absence(record):
    absence = record['absence']
    observed = datetime.fromisoformat(absence['observed_at_utc'])
    identity = {key: record[key] for key in _ROOT_KEYS}
    fields = {'kind', 'identity', 'observed_at_utc', 'process_count'}
    if absence['kind'] == 'native_missing_pid_no_ck3_snapshot':
        fields.add('open_process_winerror')
        valid = type(absence.get('open_process_winerror')) is int and absence['open_process_winerror'] == 87
    elif absence['kind'] == 'native_different_instance_no_ck3_snapshot':
        fields.add('observed_created_filetime')
        created = absence.get('observed_created_filetime')
        valid = type(created) is int and 0 < created < 2**64 and created != record['created_filetime']
    else:
        valid = False
    if (record.get('phase') != 'PROCESS_ABSENT' or record.get('process_created') is not True
            or type(record.get('tid')) is not int or record['tid'] <= 0
            or any(key in record for key in ('terminal', 'error'))
            or not valid or set(absence) != fields or absence['identity'] != identity
            or any(type(absence['identity'][key]) is not type(identity[key]) for key in _ROOT_KEYS)
            or type(absence['process_count']) is not int or not 0 <= absence['process_count'] < 2**32
            or observed.utcoffset() != timedelta(0) or not 0 <= (_now() - observed).total_seconds() <= 30):
        raise Error('fresh exact-root PROCESS_ABSENT witness required')
    return dict(absence, identity=dict(identity))


def _process_exit(api, identity, *, role):
    """Fresh original-object exit/absence, with no exited-process image lookup."""
    pid, expected = identity['pid'], identity['created_filetime']
    identity_key = 'custodian' if role == 'CUSTODIAN' else 'identity'
    try:
        handle = api.open_process(pid)  # Query/synchronize only; caller Native owns disposal.
    except OSError as error:
        if getattr(error, 'winerror', None) not in (2, 87, 1168):
            raise
        rows = api.processes()  # Native contract: complete fresh Toolhelp enumeration or error.
        if (not isinstance(rows, list) or any(not isinstance(row, (tuple, list)) or len(row) != 2
                or type(row[0]) is not int or not 0 <= row[0] < 2**32
                or not isinstance(row[1], str) or not row[1] for row in rows)
                or len({row[0] for row in rows}) != len(rows) or any(row[0] == pid for row in rows)):
            raise Error('original ' + role.lower() + ' PID is not absent in a complete fresh snapshot')
        return {'kind': 'ORIGINAL_' + role + '_PID_ABSENT_COMPLETE_TOOLHELP',
                identity_key: dict(identity), 'process_count': len(rows), 'observed_at_utc': _now().isoformat()}
    k = api.k32
    k.GetProcessTimes.argtypes = (HANDLE, C.c_void_p, C.c_void_p, C.c_void_p, C.c_void_p)
    k.GetProcessTimes.restype = BOOL
    k.GetProcessId.argtypes, k.GetProcessId.restype = (HANDLE,), DWORD
    values = [C.c_uint64() for _ in range(4)]
    _checked(k.GetProcessTimes(handle, *[C.byref(value) for value in values]), 'GetProcessTimes original ' + role.lower())
    created = values[0].value
    if k.GetProcessId(handle) != pid or not 0 < created < 2**64:
        raise Error(role.lower() + ' query handle/birth is ambiguous')
    if created != expected:
        kind = 'ORIGINAL_' + role + '_PID_REUSED_DIFFERENT_CREATION_TIME'
    elif api.running(handle):
        raise Error('original ' + role.lower() + ' is still running; no host-exit inference')
    else:
        kind = 'ORIGINAL_' + role + '_HANDLE_SIGNALED'
    return {'kind': kind, identity_key: dict(identity), 'observed_created_filetime': created,
            'observed_at_utc': _now().isoformat()}


def _custodian_exit(api, custodian):
    return _process_exit(api, custodian, role='CUSTODIAN')


def _fresh_root_exit(api, record, root):
    # This terminal is provenance only. Every invocation independently rechecks
    # the exact original object or a complete fresh PID absence/reuse witness.
    terminal = record.get('terminal')
    if (record.get('phase') != 'EXITED' or not isinstance(terminal, dict)
            or terminal.get('kind') != 'verified_process_handle_signaled'):
        raise Error('original verified EXITED terminal provenance required')
    return _process_exit(api, root, role='ROOT')


def verify_host_exit(api, record, save):
    """Derive exact-group recovery without modifying the original receipt.

    The caller holds the original record lock and disposes its process-query
    handles. This opens only a noninheritable JOB_OBJECT_QUERY reference, closes
    it before EMPTY, and never creates, assigns, terminates or takes custody.
    ``save`` remains in the public signature; the caller decides where to retain
    this detached derivation after checked Native disposal.
    """
    with _LOCK:
        original = record.get(_KEY)
        if not isinstance(original, dict):
            return {'v': 1, 'phase': 'UNKNOWN', 'error': 'original process-group record missing'}
        proof = json.loads(json.dumps(original))
        original_digest = hashlib.sha256(json.dumps(original, sort_keys=True,
            separators=(',', ':'), allow_nan=False).encode()).hexdigest()
        proof['derivation'] = {'v': 1, 'scope': 'exact-owned-job-host-exit-v1',
                               'original_group_sha256': original_digest}
        job = None
        k = None
        try:
            root, custodian = _root(record), proof.get('custodian')
            if (record.get('process_created') is not True or type(record.get('tid')) is not int
                    or not 0 < record['tid'] < 2**32
                    or type(proof.get('v')) is not int or proof.get('v') != 1
                    or proof.get('assigned') is not True
                    or proof.get('policy') != 'host-custody-kill-on-close-no-breakaway-v1'
                    or proof.get('root') != root or proof.get('name') != _name(root)
                    or not isinstance(custodian, dict) or set(custodian) != {'pid', 'created_filetime'}
                    or type(custodian['pid']) is not int or not 0 < custodian['pid'] < 2**32
                    or custodian['pid'] == root['pid']
                    or type(custodian['created_filetime']) is not int
                    or not 0 < custodian['created_filetime'] < 2**64):
                raise Error('exact assigned host-custody kill-on-close policy/binding required')
            session = api.session()
            if type(session) is not int or session != root['session']:
                raise Error('original Local Job namespace requires its exact recorded session')
            exited = record.get('phase') == 'EXITED'
            if exited:
                terminal = json.loads(json.dumps(record['terminal']))
                root_witness = _fresh_root_exit(api, record, root)
                witness_key = 'root_exit'
            else:
                if (record.get('phase') != 'PROCESS_ABSENT' or record.get('process_created') is not True
                        or type(record.get('tid')) is not int or record['tid'] <= 0):
                    raise Error('original created root terminal/absence provenance required')
                # A fresh exact-PID/birth query is independent of any older
                # no-other-CK3 absence certificate; that certificate stays intact.
                root_witness = _process_exit(api, root, role='ROOT')
                witness_key = 'root_absence'
            host_exit = _custodian_exit(api, custodian)
            k = _configure(api)
            C.set_last_error(0)
            job = k.OpenJobObjectW(0x0004, False, proof['name'])  # JOB_OBJECT_QUERY only.
            error = C.get_last_error()
            observed = {'name': proof['name'], 'session': session,
                        'access': 'JOB_OBJECT_QUERY', 'observed_at_utc': _now().isoformat()}
            proof['host_exit'] = {**host_exit, witness_key: root_witness, 'job_observation': observed}
            if not job:
                job = None
                if error != 2:  # Only ERROR_FILE_NOT_FOUND is an absent-name observation.
                    raise C.WinError(error)
                observed.update(status='NAME_ABSENT', open_winerror=2, query_reference_opened=False)
                proof.update(active_processes=None, empty_proof='KERNEL_POLICY_JOB_NAME_ABSENT',
                    active_count_source='KERNEL_POLICY_AND_EXACT_JOB_NAME_ABSENCE')
            else:
                accounting, length = Accounting(), DWORD()
                _checked(k.QueryInformationJobObject(job, 1, C.byref(accounting),
                    C.sizeof(accounting), C.byref(length)), 'QueryInformationJobObject exact named Job accounting')
                if length.value != C.sizeof(accounting):
                    raise Error('incomplete exact named Job accounting result')
                observed.update(status='ACCOUNTING_QUERIED', active_processes=accounting.active,
                                returned_bytes=length.value)
                proof.update(active_processes=accounting.active,
                    active_count_source='QUERY_INFORMATION_JOB_OBJECT_BASIC_ACCOUNTING')
                if accounting.active != 0:
                    raise Error('original exact named Job still has active members; no foreign termination')
                closing, job = job, None  # Transfer before CloseHandle, including uncertain failures.
                _close(api, k, closing, proof, lambda: None)
                observed['query_reference_closed'] = True
                proof['empty_proof'] = 'VERIFIED_NAMED_JOB_ACTIVE_PROCESS_ZERO'
            if (record.get(_KEY) is not original or proof['root'] != _root(record)
                    or hashlib.sha256(json.dumps(original, sort_keys=True,
                        separators=(',', ':'), allow_nan=False).encode()).hexdigest() != original_digest):
                raise Error('original root binding changed during host-exit verification')
            if exited:
                if record.get('phase') != 'EXITED' or record.get('terminal') != terminal:
                    raise Error('original EXITED terminal changed during host-exit verification')
            elif record.get('phase') != 'PROCESS_ABSENT':
                raise Error('original root absence phase changed during host-exit verification')
            proof.update(phase='EMPTY',
                references_closed={'job': True, 'root': True}, empty_at_utc=_now().isoformat(),
                reference_closure_source='ORIGINAL_CUSTODIAN_EXIT_PRIVATE_NONINHERITABLE_KEEPERS',
                host_exit={**host_exit, witness_key: root_witness, 'job_observation': observed,
                    'inference': 'original private noninheritable keeper references closed on custodian exit; '
                    + ('exact named Job active count was queried as zero' if job is None and
                       observed['status'] == 'ACCOUNTING_QUERIED' else
                       'kill-on-close/no-breakaway policy plus exact name absence; no active count was measured')})
        except Exception as error:
            _failure(proof, error)
        finally:
            if job is not None:
                closing, job = job, None
                try:
                    _close(api, k, closing, proof, lambda: None)
                except Exception as error:
                    _failure(proof, error)
        return proof
