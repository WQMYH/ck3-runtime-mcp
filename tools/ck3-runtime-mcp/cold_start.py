"""One durable CK3 launch attempt on a never-switched WinSta0 desktop.

No native calls occur on import. Native work runs on a disposable thread;
owned desktop handles are closed only after that thread has terminated.
"""

import ctypes as C
import asyncio
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import hashlib
from copy import deepcopy
import json
import ntpath
import os
import re
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import lifecycle
import owned_observation

Error = lifecycle.LifecycleError
DWORD, HANDLE, BOOL = C.c_uint32, C.c_void_p, C.c_int
DESKTOP_ACCESS = 0x00CF  # read/write objects, windows, menus, hooks, enumeration; no switch/ACL rights
ABSENCE_IDENTITY = ("desktop", "exe", "pid", "created_filetime", "session")
MAX_RECORD_BYTES = 16_384
MAX_DIAGNOSTIC_BYTES = 1024
_canonical_launch = ContextVar('ck3rt_canonical_launch', default=None)


def _managed_task():
    try:return asyncio.current_task()
    except RuntimeError:return None


@contextmanager
def canonical_launch(deadline, guard):
    """Internal finite authority for one public cold launch; never a resume API."""
    if (_canonical_launch.get() is not None or not callable(guard)
            or type(deadline) not in (int, float) or not time.monotonic() < deadline < float('inf')):
        raise Error('original finite canonical launch authority required')
    authority = {'deadline': deadline, 'guard': guard, 'consumed': False,'active':True,
        'owner_thread':threading.get_ident(),'owner_task':_managed_task()}
    token = _canonical_launch.set(authority)
    try:
        yield
    finally:
        authority['active']=False
        _canonical_launch.reset(token)


class ManagedLaunch:
    """Actual held create/settings/release boundary, without capture-worker claims."""
    def __init__(self, preparation, authority):
        import bootstrap
        if (type(preparation) is not bootstrap.OwnedContinue or _canonical_launch.get() is not authority
                or authority.get('active') is not True or authority.get('consumed') is not False
                or authority.get('owner_thread')!=threading.get_ident() or authority.get('owner_task') is not _managed_task()
                or preparation.native_world is None or preparation.domain.record.get('rendering_contract') is None):
            raise Error('canonical managed launch needs a fresh original native owned preparation')
        authority['consumed'] = True
        self.preparation, self.authority = preparation, authority
        self.deadline = authority['deadline']
        self.record = None
        preparation.bind_managed_launch(self)

    def check(self, api=None, desktop=None):
        if self.authority.get('active') is not True:
            raise Error('original canonical launch scope ended; no copied authority')
        if hasattr(self,'worker_thread') and self.worker_thread!=threading.get_ident():
            raise Error('canonical launch boundary belongs to its original worker')
        self.authority['guard']()
        if time.monotonic() >= self.deadline:
            raise Error('original managed creation/release deadline expired; no renewed window')
        if api is not None:
            if api.session() != self.record['session']:
                raise Error('original managed Windows session changed')
            if desktop is not None:
                api.non_input(desktop)
            self.preparation.verify_owner(self.record)

    def start(self, api, record):
        if hasattr(self,'worker_thread'):
            raise Error('canonical launch worker was already entered')
        self.worker_thread=threading.get_ident()
        self.record = record
        self.check(api)
        record['managed_launch'] = {'v': 2, 'policy': 'canonical-held-private-desktop-v2',
            'state': 'PLANNED', 'deadline_monotonic': self.deadline,
            'desktop': record['desktop'], 'session': record['session'],
            'non_input_method': 'GetUserObjectInformationW(UOI_IO=6)'}

    def precreate(self, api, record, desktop, save):
        if record is not self.record or record['managed_launch']['state'] != 'PLANNED':
            raise Error('managed creation boundary already consumed or changed')
        self.check(api, desktop)
        self.preparation.domain.verify_rendering_stream(self.preparation._rendering_stream)
        record['managed_launch']['state'] = 'CREATE_ADMITTED'
        save()
        self.check(api, desktop)

    def admit_private_creation(self, api, exe, name, desktop, userdata, native_world):
        """Use the original held preparation, never a caller's managed assertion."""
        record, preparation = self.record, self.preparation
        self.check(api, desktop)
        expected_userdata = {'root': str(preparation.domain.root), 'id': preparation.domain.record['id'],
                             'identity': preparation.domain.record['directories']['']}
        # The disposable native worker does not inherit ContextVars. Construction
        # validated the authority; check() retains its active guard and exact worker.
        if (self.authority.get('consumed') is not True
                or getattr(self, '_native_creation_claimed', False)
                or preparation._rendering_association is not self
                or preparation._rendering_record is not record
                or record.get('phase') != 'CREATING' or record.get('process_created') is not None
                or any(key in record for key in ('pid', 'tid', 'created_filetime', 'owned_process_group'))
                or record.get('process_group_required') != 1
                or record.get('managed_launch', {}).get('v') != 2
                or record.get('managed_launch', {}).get('state') != 'CREATE_ADMITTED'
                or record.get('managed_launch', {}).get('policy') != 'canonical-held-private-desktop-v2'
                or record['managed_launch'].get('desktop') != name
                or record['managed_launch'].get('session') != record.get('session')
                or executable(exe) != record.get('exe') or name != record.get('desktop')
                or api.object_name(desktop) != name
                or userdata != expected_userdata or record.get('userdata') != expected_userdata
                or native_world != preparation.native_world
                or record.get('native_world', {}).get('spec') != native_world):
            raise Error('new private creation differs from its original managed owner/resources')
        preparation.domain.verify()
        self._native_creation_claimed = True  # An interrupted OS call cannot reuse this live boundary.

    def arm(self, api, handle, record, desktop, save):
        if (record is not self.record or record['managed_launch']['state'] != 'CREATE_ADMITTED'
                or record.get('process_created') is not True):
            raise Error('managed held creation has no original admitted boundary')
        self.check(api, desktop)
        _identity(api, handle, record)
        record['managed_launch']['state'] = 'ARMED'
        save()

    def release(self, api, handle, thread, record, desktop, save):
        proof = record['managed_launch']
        if record is not self.record or proof['state'] != 'ARMED' or 'release_claimed_at_utc' in proof:
            raise Error('managed release consumed or uncertain; never replay')
        def guard():
            self.check(api, desktop)
            _identity(api, handle, record)
            if (api.process_binding(handle) != (record['pid'], record['session'])
                    or api.thread_binding(thread) != (record['tid'], record['pid'])
                    or not api.running(handle) or not api.running(thread)):
                raise Error('original managed process/thread identity or liveness changed')
        guard()
        proof.update(state='RELEASE_CLAIMED', release_claimed_at_utc=datetime.now(timezone.utc).isoformat())
        save()  # This durable claim precedes settings transfer and the sole ResumeThread.
        self.preparation.handoff_managed_rendering(record, save)
        guard()
        previous = api.resume_primary(thread)
        proof['resume_previous_count'] = previous
        if previous != 1:
            raise Error('unexpected managed ResumeThread count; no retry')
        proof.update(state='RELEASED', release_returned_at_utc=datetime.now(timezone.utc).isoformat())
        save()


def _desktop_query_error(operation, error, *, handle=None, **details):
    value = handle.value if isinstance(handle, HANDLE) else handle
    failure = Error(f"{operation}: {C.WinError(error)}")
    failure.native_query = {'operation':operation, 'winerror':error,
                            'handle':int(value or 0), **details}
    return failure


def _thread_desktop_name(api, tid):
    C.set_last_error(0)
    handle = api.u32.GetThreadDesktop(tid)
    error = C.get_last_error()
    if not handle:
        raise _desktop_query_error('GetThreadDesktop', error, thread_id=tid,
                                   handle_kind='borrowed_thread_desktop')
    try:
        return api.object_name(handle)
    except BaseException as failure:
        if hasattr(failure, 'native_query'):
            failure.native_query.update(thread_id=tid, handle_kind='borrowed_thread_desktop')
        raise  # GetThreadDesktop returns a borrowed handle; never close it.


def _record_bytes(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")


def _omitted_diagnostic(value):
    raw = value.encode("utf-8") if isinstance(value, str) else _record_bytes(value)
    return {"reason": "record_budget", "utf8_bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def _reader_wait_ready_diagnostic(error):
    """Retain existing non-authority evidence; a diagnostic must never replace the cold failure."""
    try:
        value = getattr(error, 'reader_wait_ready', None)
        if value is None:
            return {}
        if type(value) is not dict or value.get('authority') is not False:
            return {'reader_wait_ready_omitted': {'reason': 'invalid'}}
        value = deepcopy(value)
        json.dumps(value, allow_nan=False)
        if len(_record_bytes(value)) > MAX_DIAGNOSTIC_BYTES:
            return {'reader_wait_ready_omitted': _omitted_diagnostic(value)}
        return {'reader_wait_ready': value}
    except BaseException as failure:
        return {'reader_wait_ready_omitted': {'reason': 'unavailable', 'error_type': type(failure).__name__}}


def _compact_diagnostics(record):
    proof = record.get("native_exit", {})
    for owner in (proof, proof.get("reconciliation", {})):
        failure = owner.get("failure", {})
        witness = failure.get("witness")
        if isinstance(witness, dict) and isinstance(witness.get("raw"), str) and len(_record_bytes(witness)) > MAX_DIAGNOSTIC_BYTES:
            witness["raw_omitted"] = _omitted_diagnostic(witness.pop("raw"))
        if isinstance(failure.get("error"), str) and len(_record_bytes(failure["error"])) > MAX_DIAGNOSTIC_BYTES:
            failure["error"] = "omitted diagnostic: " + json.dumps(_omitted_diagnostic(failure["error"]))
    for owner, key in ((record, "error"), (proof, "terminal_capture_failure")):
        if isinstance(owner.get(key), str) and len(_record_bytes(owner[key])) > MAX_DIAGNOSTIC_BYTES:
            owner[key] = "omitted diagnostic: " + json.dumps(_omitted_diagnostic(owner[key]))
    if len(_record_bytes(record.get("cleanup_errors", []))) > MAX_DIAGNOSTIC_BYTES:
        record["cleanup_errors"] = ["omitted diagnostics: " + json.dumps(_omitted_diagnostic(record["cleanup_errors"]))]


def _record_capacity(record):
    """Reserve the normal terminal envelope and one bounded failure before accepting work."""
    future = {**record, "terminal": {"kind": "verified_process_handle_signaled",
                                    "observed_at_utc": datetime.now(timezone.utc).isoformat()}}
    if isinstance(record.get("native_exit"), dict):
        proof = {**record["native_exit"], "phase": "observed_terminal", "sent": ["close", "unsave", "exit"],
                 "exit_code": 0, "after": record["native_exit"]["before"]}
        if isinstance(proof.get("reconciliation"), dict):
            proof["reconciliation"] = {**proof["reconciliation"], "finished_at_utc": datetime.now(timezone.utc).isoformat(),
                                       "captured_bytes": (1 << 63) - 1}
        future["native_exit"] = proof
    return len(_record_bytes(future)) + MAX_DIAGNOSTIC_BYTES <= MAX_RECORD_BYTES


def _save_launch(path, record, checkpoint):
    _compact_diagnostics(record)
    proof = record.get("native_exit", {})
    working = proof.get("phase") in {"intent", "waiting"} or proof.get("reconciliation", {}).get("phase") in {"admitted", "waiting"}
    refused = working and not _record_capacity(record)
    if refused:
        proof["phase"] = "unknown"
        owner = proof.get("reconciliation", proof)
        owner["phase"] = "unknown"
        owner["failure"] = {"kind": "record_budget", "error": "retained record has no room for the final outcome", "witness": None}
    if len(_record_bytes(record)) > MAX_RECORD_BYTES:
        raise Error("essential launch record exceeds its retained budget; no write or input")
    checkpoint(path, record)
    if refused:
        raise Error("retained record has no room for the final outcome; compact refusal saved")


def executable_version(value):
    """Read the bound image's fixed ProductVersion; never enumerate or start a process."""
    path = executable(value)
    before = Path(path).stat()
    api = C.WinDLL("version", use_last_error=True)
    for name, arguments, result in (
        ("GetFileVersionInfoSizeW", (C.c_wchar_p, C.POINTER(DWORD)), DWORD),
        ("GetFileVersionInfoW", (C.c_wchar_p, DWORD, DWORD, HANDLE), BOOL),
        ("VerQueryValueW", (HANDLE, C.c_wchar_p, C.POINTER(HANDLE), C.POINTER(DWORD)), BOOL),
    ):
        function = getattr(api, name)
        function.argtypes, function.restype = arguments, result
    size = api.GetFileVersionInfoSizeW(path, None)
    if not 52 <= size <= 1 << 20:
        raise Error("bound executable has missing or oversized version information")
    buffer = C.create_string_buffer(size)
    pointer, length = HANDLE(), DWORD()
    if (not api.GetFileVersionInfoW(path, 0, size, buffer)
            or not api.VerQueryValueW(buffer, "\\", C.byref(pointer), C.byref(length))
            or length.value < 52 or not pointer.value
            or not C.addressof(buffer) <= pointer.value <= C.addressof(buffer) + size - 52):
        raise Error("bound executable fixed version is unreadable")
    fixed = C.cast(pointer, C.POINTER(DWORD * 13)).contents
    after = Path(path).stat()
    if fixed[0] != 0xFEEF04BD or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
        raise Error("bound executable/version object changed")
    return ".".join(str(part) for part in (fixed[4] >> 16, fixed[4] & 65535, fixed[5] >> 16, fixed[5] & 65535))


def installed_game_version(value):
    """Read release metadata bound to the canonical same-install CK3 image, not PE ProductVersion."""
    from bootstrap import _plain, open_file, _json

    image = _plain(Path(executable(value)))
    if image.parent.name.casefold() != "binaries":
        raise Error("CK3 release metadata requires the configured same-install binaries/ck3.exe")
    settings = _plain(image.parent.parent / "launcher/launcher-settings.json")
    with open_file(image) as executable_input, open_file(settings) as metadata_input:
        inputs = ((image, executable_input), (settings, metadata_input))
        # Windows handle/path ctime can differ; preserve a preimage for each API.
        before = [(os.fstat(stream.fileno()), _plain(path).stat()) for path, stream in inputs]
        raw = metadata_input.read(65_537)
        if len(raw) > 65_536:
            raise Error("bound CK3 release metadata exceeds its size limit")
        document = _json(raw)
        if (type(document) is not dict or document.get("gameId") != "ck3"
                or not isinstance(document.get("exePath"), str)
                or not isinstance(document.get("rawVersion"), str)
                or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){2,3}", document["rawVersion"])
                or _plain(settings.parent / document["exePath"]) != image):
            raise Error("CK3 release metadata does not identify the configured installation")
        for (path, stream), original in zip(inputs, before):
            for actual, prior in zip((os.fstat(stream.fileno()), _plain(path).stat()), original):
                if any(getattr(actual, key) != getattr(prior, key) for key in
                       ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")):
                    raise Error("bound CK3 executable/release metadata changed while reading")
        return document["rawVersion"]


class RECT(C.Structure):
    _fields_ = [(name, C.c_int32) for name in ('left', 'top', 'right', 'bottom')]


def _mouse_point(frame, action):
    points = {'probe': (10, 10), 'geometry_unsave': (40, 10), 'geometry_exit': (80, 10),
              'arm': (10, 40), 'unsave': (40, 10), 'exit': (80, 10)}
    if (action not in points or not isinstance(frame, dict)
            or set(frame) != {'layout', 'width', 'height', 'dpi', 'dpi_context'}
            or frame['layout'] != 'viewport-percent-v1'
            or any(type(frame[k]) is not int for k in ('width', 'height', 'dpi', 'dpi_context'))
            or not all(100 <= frame[k] <= 32767 for k in ('width', 'height'))
            or not 96 <= frame['dpi'] <= 768 or not 0 < frame['dpi_context'] < 2**64):
        raise Error('unsupported fixed mouse geometry; no coordinate search or fallback')
    x, y = points[action]
    return frame['width'] * x // 100, frame['height'] * y // 100


class SECURITY_ATTRIBUTES(C.Structure):
    _fields_ = [("length", DWORD), ("descriptor", HANDLE), ("inherit", BOOL)]


class STARTUPINFOW(C.Structure):
    _fields_ = [("cb", DWORD), ("reserved", C.c_wchar_p), ("desktop", C.c_wchar_p),
               ("title", C.c_wchar_p)] + [(name, DWORD) for name in
               ("x", "y", "x_size", "y_size", "x_chars", "y_chars", "fill", "flags")] + [
               ("show", C.c_uint16), ("reserved_size", C.c_uint16), ("reserved_bytes", HANDLE),
               ("stdin", HANDLE), ("stdout", HANDLE), ("stderr", HANDLE)]


class STARTUPINFOEXW(C.Structure):
    _fields_ = [("startup", STARTUPINFOW), ("attributes", HANDLE)]


class PROCESS_INFORMATION(C.Structure):
    _fields_ = [("process", HANDLE), ("thread", HANDLE), ("pid", DWORD), ("tid", DWORD)]


class PROCESSENTRY32W(C.Structure):
    _fields_ = [("dwSize", DWORD), ("cntUsage", DWORD), ("th32ProcessID", DWORD),
               ("th32DefaultHeapID", C.c_size_t), ("th32ModuleID", DWORD), ("cntThreads", DWORD),
               ("th32ParentProcessID", DWORD), ("pcPriClassBase", C.c_int32), ("dwFlags", DWORD),
               ("szExeFile", C.c_wchar * 260)]


class NotCreated(Error):
    """CreateProcessW returned FALSE, not an ambiguous interrupted call."""


class Native(lifecycle.Win32):
    def __init__(self):
        super().__init__()
        self.owned = []
        self.original_desktop = None
        signatures = [
            (self.u32, "GetProcessWindowStation", (), HANDLE),
            (self.u32, "GetUserObjectInformationW", (HANDLE, C.c_int, HANDLE, DWORD, C.POINTER(DWORD)), BOOL),
            (self.u32, "CreateDesktopW", (C.c_wchar_p, HANDLE, HANDLE, DWORD, DWORD, C.POINTER(SECURITY_ATTRIBUTES)), HANDLE),
            (self.u32, "OpenDesktopW", (C.c_wchar_p, DWORD, BOOL, DWORD), HANDLE),
            (self.u32, "OpenInputDesktop", (DWORD, BOOL, DWORD), HANDLE),
            (self.u32, "SetThreadDesktop", (HANDLE,), BOOL),
            (self.u32, "GetThreadDesktop", (DWORD,), HANDLE),
            (self.u32, "CloseDesktop", (HANDLE,), BOOL),
            (self.u32, "IsWindowEnabled", (HANDLE,), BOOL),
            (self.u32, "EnumDesktopWindows", (HANDLE, self.callback_type, C.c_ssize_t), BOOL),
            (self.k32, "GetCurrentProcessId", (), DWORD),
            (self.k32, "GetProcessId", (HANDLE,), DWORD),
            (self.k32, "TerminateProcess", (HANDLE, DWORD), BOOL),
            (self.k32, "GetCurrentThreadId", (), DWORD),
            (self.k32, "ProcessIdToSessionId", (DWORD, C.POINTER(DWORD)), BOOL),
            (self.k32, "WaitForSingleObject", (HANDLE, DWORD), DWORD),
            (self.k32, "GetExitCodeProcess", (HANDLE, C.POINTER(DWORD)), BOOL),
            (self.u32, "MapVirtualKeyW", (DWORD, DWORD), DWORD),
            (self.k32, "CreateToolhelp32Snapshot", (DWORD, DWORD), HANDLE),
            (self.k32, "Process32FirstW", (HANDLE, C.POINTER(PROCESSENTRY32W)), BOOL),
            (self.k32, "Process32NextW", (HANDLE, C.POINTER(PROCESSENTRY32W)), BOOL),
            (self.k32, "InitializeProcThreadAttributeList", (HANDLE, DWORD, DWORD, C.POINTER(C.c_size_t)), BOOL),
            (self.k32, "UpdateProcThreadAttribute", (HANDLE, DWORD, C.c_size_t, HANDLE, C.c_size_t, HANDLE, HANDLE), BOOL),
            (self.k32, "DeleteProcThreadAttributeList", (HANDLE,), None),
            (self.k32, "CreateProcessW", (C.c_wchar_p, C.c_wchar_p, HANDLE, HANDLE, BOOL, DWORD,
                                         HANDLE, C.c_wchar_p, C.POINTER(STARTUPINFOEXW), C.POINTER(PROCESS_INFORMATION)), BOOL),
            (self.k32, "ResumeThread", (HANDLE,), DWORD),
        ]
        for library, name, arguments, result in signatures:
            function = getattr(library, name)
            function.argtypes, function.restype = arguments, result

    def checked(self, value, label):
        if not value:
            raise Error(f"{label}: {C.WinError(C.get_last_error())}")
        return value

    def post_exit_key(self, hwnd, action):
        """Only the two domain-isolated confirmation shortcuts; no activation or global input."""
        if action not in {"unsave", "exit"} or type(hwnd) is not int or not 0 < hwnd < 0xffffffffffffffff or hwnd == 0xffff:
            raise Error("invalid owned confirmation input")
        key = {"unsave": 0x86, "exit": 0x87}[action]  # VK_F23 / VK_F24
        scan = self.u32.MapVirtualKeyW(key, 0)
        if not 0 < scan < 256:
            raise Error("owned confirmation key has no normal scan-code mapping")
        flags = 1 | (scan << 16)
        self.checked(self.u32.PostMessageW(hwnd, 0x100, key, flags), "PostMessageW owned exit key down")
        self.checked(self.u32.PostMessageW(hwnd, 0x101, key, flags | 0xc0000000), "PostMessageW owned exit key up")

    def client_geometry(self, hwnd):
        """Measure in the target's DPI context, restoring only this worker's context."""
        if type(hwnd) is not int or not 0 < hwnd < 2**64 or hwnd == 0xffff:
            raise Error('invalid owned mouse HWND')
        for name, args, result in [
                ('GetWindowDpiAwarenessContext', (HANDLE,), HANDLE),
                ('SetThreadDpiAwarenessContext', (HANDLE,), HANDLE),
                ('GetClientRect', (HANDLE, C.POINTER(RECT)), BOOL),
                ('GetDpiForWindow', (HANDLE,), DWORD)]:
            function = getattr(self.u32, name)
            function.argtypes, function.restype = args, result
        target = self.checked(self.u32.GetWindowDpiAwarenessContext(hwnd), 'GetWindowDpiAwarenessContext')
        previous = self.checked(self.u32.SetThreadDpiAwarenessContext(target), 'SetThreadDpiAwarenessContext')
        try:
            rect = RECT()
            self.checked(self.u32.GetClientRect(hwnd, C.byref(rect)), 'GetClientRect owned mouse')
            if (rect.left, rect.top) != (0, 0):
                raise Error('unsupported nonzero client origin')
            frame = {'layout': 'viewport-percent-v1', 'width': rect.right, 'height': rect.bottom,
                     'dpi': self.checked(self.u32.GetDpiForWindow(hwnd), 'GetDpiForWindow'), 'dpi_context': int(target)}
            _mouse_point(frame, 'probe')
            return frame
        finally:
            self.checked(self.u32.SetThreadDpiAwarenessContext(previous), 'restore worker DPI context')

    def post_exit_mouse(self, hwnd, action, frame, *, deadline, mouse):
        """Four material-defined regions; no public coordinates, cursor motion or activation."""
        if type(hwnd) is not int or not 0 < hwnd < 2**64 or hwnd == 0xffff:
            raise Error('invalid owned mouse HWND')
        x, y = _mouse_point(frame, action)
        point = x | (y << 16)
        for message, flags in ((0x200, 0), (0x201, 1), (0x202, 0)):
            if self.client_geometry(hwnd) != frame:
                raise Error('owned mouse client/DPI geometry changed; partial claim remains spent')
            _mouse_fresh(mouse)
            if time.monotonic() >= deadline:
                raise Error('original mouse deadline reached before post; partial claim remains spent')
            self.checked(self.u32.PostMessageW(hwnd, message, flags, point), 'PostMessageW owned mouse')

    def exit_code(self, handle):
        value = DWORD()
        self.checked(self.k32.GetExitCodeProcess(handle, C.byref(value)), "GetExitCodeProcess owned terminal")
        return value.value

    def own(self, handle, close):
        item=(close,handle);self.owned.append(item)
        if hasattr(self,'_close_records'):
            self._close_records.append({'item':item,'state':'CONFIRMED_NOT_CLOSED','attempts':0,'error':None})
        return handle

    def retain_failed_close(self, handle, close, error):
        """Retain the original failed close without granting numeric-handle replay."""
        self.own(handle, close)
        row = self._disposal_records()[-1]
        row.update(state='UNKNOWN' if getattr(error, 'winerror', None) in (None, 0, 6)
                   else 'CONFIRMED_NOT_CLOSED', attempts=1, error=str(error))

    def _disposal_records(self):
        if not hasattr(self,'_close_records'):
            self._close_records=[{'item':item,'state':'CONFIRMED_NOT_CLOSED','attempts':0,'error':None} for item in self.owned]
        expected=[row['item'] for row in self._close_records if row['state']!='CLOSED']
        if len(expected)!=len(self.owned) or any(a is not b for a,b in zip(expected,self.owned)):
            raise Error('original owned handle references changed; no numeric-handle replay')
        return self._close_records

    def disposal_state(self, original):
        rows=Native._disposal_records(self)
        if len(rows)!=len(original) or any(row['item'] is not item for row,item in zip(rows,original)):
            raise Error('original disposal generation changed')
        return [{'index':index,'handle':row['item'][1],'closer':getattr(row['item'][0],'__name__','close'),
                 'state':row['state'],'attempts':row['attempts'],'error':row['error']} for index,row in enumerate(rows)]

    def dispose(self):
        errors = []
        for row in reversed(Native._disposal_records(self)):
            close,handle=row['item']
            if row['state']=='CLOSED':continue
            if row['state']=='UNKNOWN':
                errors.append(row['error']);continue
            row.update(state='UNKNOWN',attempts=row['attempts']+1,error='original close outcome unknown')
            try:
                C.set_last_error(0);returned=close(handle);error=C.get_last_error()
                if returned:
                    row.update(state='CLOSED',error=None)
                    self.owned[:]=[item for item in self.owned if item is not row['item']]
                else:
                    # Invalid/unspecified handles cannot prove the original object remains open.
                    row.update(state='UNKNOWN' if error in (0,6) else 'CONFIRMED_NOT_CLOSED',
                        error=f"{getattr(close,'__name__','close')}({handle:#x}): {C.WinError(error)}")
                    errors.append(row['error'])
            except Exception as exc:
                row['error']=str(exc);errors.append(row['error'])
        return errors

    def object_name(self, handle):
        value, needed = C.create_unicode_buffer(256), DWORD()
        C.set_last_error(0)
        result = self.u32.GetUserObjectInformationW(handle, 2, value, C.sizeof(value), C.byref(needed))
        error = C.get_last_error()
        if not result:
            raise _desktop_query_error('GetUserObjectInformationW', error, handle=handle,
                information='UOI_NAME', index=2, buffer_bytes=C.sizeof(value), needed_bytes=needed.value)
        return value.value

    def session(self):
        station = self.checked(self.u32.GetProcessWindowStation(), "GetProcessWindowStation")
        if self.object_name(station).casefold() != "winsta0":
            raise Error("caller must already belong to WinSta0; no window-station switching")
        session = DWORD()
        self.checked(self.k32.ProcessIdToSessionId(self.k32.GetCurrentProcessId(), C.byref(session)), "ProcessIdToSessionId")
        return session.value

    def desktop(self, name, create):
        original = self.checked(self.u32.GetThreadDesktop(self.k32.GetCurrentThreadId()), "GetThreadDesktop")
        if create:
            security = SECURITY_ATTRIBUTES(C.sizeof(SECURITY_ATTRIBUTES), None, True)
            handle = self.u32.CreateDesktopW(name, None, None, 0, DESKTOP_ACCESS, C.byref(security))
        else:
            handle = self.u32.OpenDesktopW(name, 0, False, DESKTOP_ACCESS)
        handle = self.own(self.checked(handle, "CreateDesktopW" if create else "OpenDesktopW"), self.u32.CloseDesktop)
        if create:  # CreateDesktopW already assigns this thread, including before later checks fail.
            self.original_desktop = original
        self.non_input(handle)
        self.checked(self.u32.SetThreadDesktop(handle), "SetThreadDesktop")
        self.original_desktop = original  # borrowed; never add it to owned handles
        return handle

    def restore_desktop(self):
        if self.original_desktop is not None:
            self.checked(self.u32.SetThreadDesktop(self.original_desktop),
                         f"SetThreadDesktop restore({self.original_desktop:#x})")
            self.original_desktop = None

    def window_tid(self, hwnd):
        return self.u32.GetWindowThreadProcessId(hwnd, None)  # zero cannot identify a live UI thread

    def window_description(self, hwnd):
        """Read only this bound process window's application/style identity."""
        getlong=self.u32.GetWindowLongPtrW
        getlong.argtypes=[C.c_void_p,C.c_int];getlong.restype=C.c_ssize_t
        values={}
        for key,index in (('style',-16),('ex_style',-20)):
            C.set_last_error(0);value=getlong(hwnd,index)
            if value==0 and C.get_last_error():raise C.WinError(C.get_last_error())
            values[key]=int(value)&0xffffffff
        for key,function in (('class',self.u32.GetClassNameW),('title',self.u32.GetWindowTextW)):
            function.argtypes=[C.c_void_p,C.c_wchar_p,C.c_int];function.restype=C.c_int
            buffer=C.create_unicode_buffer(512);C.set_last_error(0)
            count=function(hwnd,buffer,len(buffer))
            if count==0 and C.get_last_error():raise C.WinError(C.get_last_error())
            values[key]=buffer.value
        return {'hwnd':hwnd,'tid':self.window_tid(hwnd),'visible':self.visible(hwnd),
                'enabled':self.enabled(hwnd),**values}

    def enabled(self, hwnd):
        return bool(self.u32.IsWindowEnabled(hwnd))

    def non_input(self, desktop):
        active, needed = BOOL(), DWORD()
        self.checked(self.u32.GetUserObjectInformationW(desktop, 6, C.byref(active), C.sizeof(active), C.byref(needed)), "UOI_IO")
        if active.value:
            raise Error("target desktop is receiving input; no launch or close")

    def create(self, exe, name, desktop, *, continue_game=False, userdata=None, native_world=None, held=False, before_game_effect=None, record_environment=None, creation_guard=None):
        if type(held) is not bool:
            raise Error('held creation requires the explicit owned observation route')
        if type(continue_game) is not bool:
            raise Error("only the internally fixed Continue argument is supported")
        if native_world is not None:
            from bootstrap import validate_native_world
            validate_native_world(native_world)
            if continue_game or userdata is None or installed_game_version(exe) != native_world["game_version"]:
                raise Error("native-world entry requires current .4, owned userdata and no Continue flag")
        size = C.c_size_t()
        self.k32.InitializeProcThreadAttributeList(None, 1, 0, C.byref(size))
        if not size.value or C.get_last_error() != 122:  # documented sizing failure
            raise Error("cannot size process attribute list")
        attributes = C.create_string_buffer(size.value)
        self.checked(self.k32.InitializeProcThreadAttributeList(attributes, 1, 0, C.byref(size)), "InitializeProcThreadAttributeList")
        try:
            handles = (HANDLE * 1)(desktop)
            self.checked(self.k32.UpdateProcThreadAttribute(attributes, 0, 0x00020002, handles,
                                                            C.sizeof(handles), None, None), "HANDLE_LIST")
            startup, process = STARTUPINFOEXW(), PROCESS_INFORMATION()
            startup.startup.cb = C.sizeof(startup)
            startup.startup.desktop = "WinSta0\\" + name
            startup.attributes = C.cast(attributes, HANDLE)
            argv = [exe] + (["--continuelastsave"] if continue_game else [])
            if native_world is not None:
                from bootstrap import native_entry_arguments
                argv += native_entry_arguments(native_world)
            if userdata is not None:
                from bootstrap import _launch_root_compatible, directory_identity
                if (not isinstance(userdata, dict) or set(userdata) != {"root", "id", "identity"}
                        or not re.fullmatch(r"[0-9a-f]{32}", userdata["id"])
                        or Path(userdata["root"]).name != userdata["id"]
                        or not _launch_root_compatible(Path(userdata["root"]))
                        or directory_identity(Path(userdata["root"])) != userdata["identity"]):
                    raise Error("only the actual internally owned userdata object may supply the fixed argument")
                argv += ["-userdir=" + userdata["root"], "-debug_mode"]
            command = C.create_unicode_buffer(subprocess.list2cmdline(argv))
            environment = None
            if userdata is not None:
                import child_environment
                try:
                    environment = child_environment.prepare(self.k32, userdata, name, record_environment)
                    environment.verify()
                except BaseException as error:
                    raise NotCreated('owned child environment refused before CreateProcessW') from error
            self.non_input(desktop)
            if before_game_effect is not None:
                if not held or not callable(before_game_effect):
                    raise NotCreated('pre-create guard requires the internal held route')
                try:
                    before_game_effect()
                except BaseException as error:
                    raise NotCreated('pre-create frontier refused before CreateProcessW: ' + repr(error)) from error
            if environment is not None:
                try:
                    environment.verify()
                except BaseException as error:
                    raise NotCreated('owned child environment changed before CreateProcessW') from error
            if creation_guard is not None:
                try:
                    if not held or not callable(creation_guard):
                        raise Error('final creation guard requires the original held route')
                    creation_guard()
                except BaseException as error:
                    raise NotCreated('original creation boundary expired or changed before CreateProcessW') from error
            try:
                boundary = getattr(creation_guard, '__self__', None)
                if (type(boundary) is ManagedLaunch
                        and getattr(creation_guard, '__func__', None) is ManagedLaunch.check):
                    if not held or before_game_effect is None or userdata is None or native_world is None:
                        raise Error('private admission requires the actual held owned native route')
                    boundary.admit_private_creation(self, exe, name, desktop, userdata, native_world)
                else:
                    self.require_game_absent(exe)
            except BaseException as error:
                raise NotCreated('original creation resource admission refused before CreateProcessW') from error
            # Only the HDESK is inherited; entry arguments come from the fixed prepared route.
            if not self.k32.CreateProcessW(exe, command, None, None, True,
                                          0x00080000 | (0x4 if held else 0) | (0x400 if environment is not None else 0),
                                          environment.pointer if environment is not None else None,
                                          ntpath.dirname(exe), C.byref(startup), C.byref(process)):
                raise NotCreated(f"CreateProcessW: {C.WinError(C.get_last_error())}")
            self.own(process.process, self.k32.CloseHandle)
            self.own(process.thread, self.k32.CloseHandle)
            result = (process.process, process.pid, process.tid)
            return (*result, process.thread) if held else result
        finally:
            self.k32.DeleteProcThreadAttributeList(attributes)

    def require_game_absent(self, exe):
        """A fresh owned launch excludes the Game and its installed crash reporter."""
        reporter = ntpath.normcase(ntpath.normpath(ntpath.join(ntpath.dirname(exe),
            'crash_reporter', 'binaries', 'CrashReporter.exe')))
        for pid, name in self.processes():
            if name.casefold() == 'ck3.exe':
                raise Error('a CK3 process is still present; preserve its current owner')
            if name.casefold() != 'crashreporter.exe':
                continue
            process = self.open_process(pid)
            image, _ = self.identity(process)
            if ntpath.normcase(ntpath.normpath(str(image))) == reporter:
                raise Error('a CK3 crash reporter is still present; settle its original owner')

    def resume_primary(self, thread):
        previous = self.k32.ResumeThread(thread)
        if previous == 0xffffffff:
            raise Error(f'ResumeThread: {C.WinError(C.get_last_error())}; release remains UNKNOWN')
        return previous

    def input_desktop_name(self):
        C.set_last_error(0)
        handle = self.u32.OpenInputDesktop(0, False, 0x41)
        error = C.get_last_error()
        if not handle:
            raise _desktop_query_error('OpenInputDesktop', error, handle_kind='owned_input_desktop',
                                       flags=0, inherit=False, desired_access=0x41)
        failure = None
        try:
            return self.object_name(handle)
        except BaseException as caught:
            failure = caught
            if hasattr(caught, 'native_query'):
                caught.native_query['handle_kind'] = 'owned_input_desktop'
            raise
        finally:
            C.set_last_error(0)
            closed = self.u32.CloseDesktop(handle)
            error = C.get_last_error()
            if not closed:
                cleanup = _desktop_query_error('CloseDesktop', error, handle=handle,
                                               handle_kind='owned_input_desktop')
                if failure is None:
                    raise cleanup
                failure.desktop_cleanup = cleanup.native_query
                failure.add_note(str(cleanup))

    def open_process(self, pid, *, terminate=False):
        C.set_last_error(0)
        rights = 0x00101000 | (0x401 if terminate else 0)  # force also needs TERMINATE + QUERY_INFORMATION for session
        handle = self.k32.OpenProcess(rights, False, pid)
        if not handle:
            raise C.WinError(C.get_last_error())  # preserve the native code, never parse localized text
        return self.own(handle, self.k32.CloseHandle)

    def open_thread(self, tid):
        if type(tid) is not int or not 0 < tid < 2**32:
            raise Error('invalid pre-Game UI thread identifier')
        function = self.k32.OpenThread
        function.argtypes, function.restype = (DWORD, BOOL, DWORD), HANDLE
        C.set_last_error(0)
        handle = function(0x00100800, False, tid)  # SYNCHRONIZE | THREAD_QUERY_LIMITED_INFORMATION
        if not handle:
            raise C.WinError(C.get_last_error())
        return self.own(handle, self.k32.CloseHandle)

    def thread_binding(self, handle):
        for name in ('GetThreadId', 'GetProcessIdOfThread'):
            function = getattr(self.k32, name)
            function.argtypes, function.restype = (HANDLE,), DWORD
        return (self.checked(self.k32.GetThreadId(handle), 'GetThreadId retained UI thread'),
                self.checked(self.k32.GetProcessIdOfThread(handle), 'GetProcessIdOfThread retained UI thread'))

    def process_binding(self, handle):
        pid = self.checked(self.k32.GetProcessId(handle), "GetProcessId owned force handle")
        session = DWORD()
        self.checked(self.k32.ProcessIdToSessionId(pid, C.byref(session)), "ProcessIdToSessionId owned force handle")
        return pid, session.value

    def terminate_process(self, handle):
        self.checked(self.k32.TerminateProcess(handle, 1), "TerminateProcess owned test launch")

    def processes(self):
        """One complete global Toolhelp snapshot; partial enumeration is never an empty list."""
        C.set_last_error(0)
        handle = self.k32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
        if not handle or handle == HANDLE(-1).value:
            raise C.WinError(C.get_last_error())
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = C.sizeof(entry)
            processes, seen = [], set()
            function = self.k32.Process32FirstW
            while True:
                C.set_last_error(0)
                if not function(handle, C.byref(entry)):
                    error = C.get_last_error()
                    if error != 18:  # ERROR_NO_MORE_FILES alone is successful completion
                        raise C.WinError(error)
                    return processes
                pid, name = entry.th32ProcessID, entry.szExeFile
                name.encode("utf-16-le", errors="strict")
                name_units = (C.c_uint16 * 260).from_buffer(entry, PROCESSENTRY32W.szExeFile.offset)
                if (entry.dwSize != C.sizeof(entry) or pid in seen or not name
                        or 0 not in name_units or ntpath.basename(name) != name):
                    raise Error("invalid process snapshot entry; enumeration is not complete")
                seen.add(pid)
                processes.append((pid, name))
                function = self.k32.Process32NextW
        finally:
            self.checked(self.k32.CloseHandle(handle), "CloseHandle(process snapshot)")

    def running(self, process, timeout_ms=0):
        state = self.k32.WaitForSingleObject(process, timeout_ms)
        if state not in (0, 258):
            raise Error(f"WaitForSingleObject: {state}, winerror {C.get_last_error()}")
        return state == 258

    def desktop_windows(self, desktop):
        windows = []
        callback_count, callback_error = 0, None

        @self.callback_type
        def collect(hwnd, unused):
            nonlocal callback_count, callback_error
            callback_count += 1
            try:
                if not hwnd:
                    raise Error('desktop enumeration callback returned NULL HWND')
                windows.append(int(hwnd))
                return True
            except BaseException as error:
                callback_error = repr(error)
                return False

        C.set_last_error(0)
        returned = self.u32.EnumDesktopWindows(desktop, collect, 0)
        error = C.get_last_error()
        if not returned or callback_error is not None:
            raise _desktop_query_error('EnumDesktopWindows', error, handle=desktop,
                return_value=int(returned), callback_count=callback_count, callback_error=callback_error)
        return windows


def executable(value):
    """Validate configuration without sampling the OS or starting anything."""
    normalized = lifecycle._ck3_path(value)
    if (not re.fullmatch(r"[a-z]:", ntpath.splitdrive(normalized)[0])
            or any(character in value for character in ('\x00', '"'))):
        raise Error("cold_start.exe must be a local drive-qualified CK3 executable path")
    return normalized


def record_path(directory, exe):
    # One canonical executable path, even across profile aliases; not a host-wide singleton.
    key = hashlib.sha256(executable(exe).encode("utf-8")).hexdigest()
    return directory / f"cold-start-{key}.json"


def _record(path, exe):
    if not path.exists():
        return None
    if path.stat().st_size > MAX_RECORD_BYTES:
        raise Error("launch record too large; preserve it for inspection")
    record = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(record, dict) or record.get("v") != 1 or record.get("exe") != exe
            or record.get("phase") not in {"INTENT", "CREATING", "PROCESS_CREATED_UNVERIFIED",
                                           "PROCESS_CREATED", "PROCESS_ABSENT", "FAILED_NO_PROCESS", "UNKNOWN", "EXITED"}
            or record.get("runtime_verified") is not False
            or not re.fullmatch(r"ck3rt_[0-9a-f]{32}", str(record.get("desktop", "")))):
        raise Error("invalid launch record; preserve it, never retry creation")
    for key, lower, upper in (("pid", 1, 2**32), ("tid", 1, 2**32),
                              ("created_filetime", 1, 2**64), ("session", 0, 2**32)):
        if key in record and (type(record[key]) is not int or not lower <= record[key] < upper):
            raise Error(f"invalid launch {key}; preserve record, never rebind")
    if record["phase"] == "FAILED_NO_PROCESS" and "terminal" in record:
        raise Error("contradictory no-process exit evidence; preserve record, never retry creation")
    if record["phase"] == "EXITED":
        terminal = record.get("terminal", {})
        if (record.get("process_created") is not True or not isinstance(terminal, dict)
                or terminal.get("kind") != "verified_process_handle_signaled"
                or not all(key in record for key in ("pid", "created_filetime", "session"))
                or not isinstance(terminal.get("observed_at_utc"), str)
                or datetime.fromisoformat(terminal["observed_at_utc"]).utcoffset() != timezone.utc.utcoffset(None)):
            raise Error("invalid exit evidence; preserve record, never infer termination")
    if record["phase"] == "PROCESS_ABSENT":
        absence = record.get("absence")
        try:
            observed = datetime.fromisoformat(absence["observed_at_utc"])
            fields = {"kind", "identity", "observed_at_utc", "process_count"}
            if absence["kind"] == "native_missing_pid_no_ck3_snapshot":
                fields.add("open_process_winerror")
                valid_source = type(absence["open_process_winerror"]) is int and absence["open_process_winerror"] == 87
            elif absence["kind"] == "native_different_instance_no_ck3_snapshot":
                fields.add("observed_created_filetime")
                created = absence["observed_created_filetime"]
                valid_source = (type(created) is int and 0 < created < 2**64
                                and created != record["created_filetime"])
            else:
                valid_source = False
            valid = (isinstance(absence, dict)
                     and set(absence) == fields and valid_source
                     and absence["identity"] == {key: record[key] for key in ABSENCE_IDENTITY}
                     and all(type(absence["identity"][key]) is type(record[key]) for key in ABSENCE_IDENTITY)
                     and type(absence["process_count"]) is int and 0 <= absence["process_count"] < 2**32
                     and observed.utcoffset() == timezone.utc.utcoffset(None)
                     and observed <= datetime.now(timezone.utc)
                     and record.get("process_created") is True and "tid" in record
                     and not any(key in record for key in ("terminal", "error"))
                     and ("cleanup_errors" not in record or record.get("cleanup_pending") is True))
        except (KeyError, TypeError, ValueError):
            valid = False
        if not valid:
            raise Error("invalid absence observation; preserve record, never infer exit")
    elif "absence" in record:
        raise Error("contradictory absence observation; preserve record")
    if 'managed_launch' in record:
        proof=record['managed_launch']
        legacy = (isinstance(proof,dict) and proof.get('v')==1
            and proof.get('policy')=='canonical-held-private-desktop-v1'
            and isinstance(proof.get('input_desktop'),str))
        owned_scope = (isinstance(proof,dict) and type(proof.get('v')) is int and proof['v']==2
            and proof.get('policy')=='canonical-held-private-desktop-v2'
            and proof.get('desktop')==record.get('desktop')
            and type(proof.get('session')) is int and proof['session']==record.get('session')
            and proof.get('non_input_method')=='GetUserObjectInformationW(UOI_IO=6)')
        if (not (legacy or owned_scope)
                or proof.get('state') not in {'PLANNED','CREATE_ADMITTED','ARMED','RELEASE_CLAIMED','RELEASED','UNKNOWN'}
                or type(proof.get('deadline_monotonic')) not in (int,float)
                or not 0<proof['deadline_monotonic']<float('inf')
                or proof.get('state')=='RELEASED' and (proof.get('resume_previous_count')!=1
                    or not isinstance(proof.get('release_claimed_at_utc'),str)
                    or not isinstance(proof.get('release_returned_at_utc'),str))):
            raise Error('invalid canonical managed release evidence; preserve owner')
    if 'child_environment' in record:
        import child_environment
        try:
            child_environment.validate_receipt(record['child_environment'], record['userdata'], record['desktop'])
        except (KeyError, TypeError, ValueError) as exc:
            raise Error('invalid owned child environment evidence; preserve owner') from exc
    owned_observation.validate_record(record)
    return record


def reconcile_creator_cleanup(origin, exe, checkpoint, *, profile, expected_attempt, receipt_path):
    """Settle only creator-local handles after its original retained process wait.

    Caller holds the normal profile/executable/Continue-owner locks. This is not
    evidence of Game exit, a new launch admission, or permission to replay work.
    """
    import bootstrap
    path, record = _latest(origin, exe)
    if (not record or record.get('desktop') != expected_attempt
            or record.get('phase') != 'PROCESS_CREATED' or record.get('process_created') is not True
            or not all(key in record for key in ('pid', 'tid', 'created_filetime', 'session', 'userdata', 'bootstrap_owner'))
            or record.get('managed_launch', {}).get('policy') not in {
                'canonical-held-private-desktop-v1', 'canonical-held-private-desktop-v2'}
            or 'owned_observation' in record or 'error' in record or 'terminal' in record
            or 'cleanup_errors' in record):
        raise Error('creator cleanup recovery requires the original known canonical managed child')
    project = Path(__file__).resolve().parents[2]
    evidence = Path(receipt_path)
    if (not evidence.is_absolute() or not evidence.resolve().is_relative_to(project / '_local')
            or evidence.suffix != '.json'):
        raise Error('creator terminal receipt must be an explicit project-local JSON record')
    bootstrap._plain(evidence)
    with bootstrap.open_file(evidence) as stream:
        identity = bootstrap._identity(stream)
        raw = stream.read(32769)
        if len(raw) > 32768 or bootstrap._identity(stream) != identity:
            raise Error('creator terminal receipt changed or exceeds its bound')
    try:
        proof = json.loads(raw.decode('utf-8'))
        argv = proof['argv']
        if (not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv)
                or not 11 <= len(argv) <= 19 or argv[1:3] != ['-s', '-B']
                or Path(argv[3]).resolve() != project / 'tools/ck3-runtime-mcp/cli.py'
                or argv[4] != 'owned_session_run' or len(argv[5:]) % 2):
            raise ValueError('unsupported original creator invocation')
        pairs = list(zip(argv[5::2], argv[6::2])); options = dict(pairs)
        if (len(options) != len(pairs) or set(options) - {'--profile', '--mode', '--workflow', '--timeout-seconds'}
                or options.get('--profile') != profile or options.get('--mode') != 'silent_managed'
                or options.get('--workflow') not in {'read_only', 'pfa1.local-review.initialize',
                    'pfa1.local-review.qualify-report', 'pfa1.local-review.report-candid'}
                or Path(proof['cwd']).resolve() != project or proof['state'] != 'TERMINAL'
                or type(proof['cli_pid']) is not int or not 0 < proof['cli_pid'] < 2**32
                or proof['cli_pid'] == record['pid'] or type(proof['exit_code']) is not int):
            raise ValueError('creator wait is not bound to the original profile invocation')
        started = datetime.fromisoformat(proof['started_at_utc'])
        finished = datetime.fromisoformat(proof['finished_at_utc'])
        created = datetime.fromtimestamp((record['created_filetime'] - 116444736000000000) / 10_000_000, timezone.utc)
        if (started.tzinfo is None or finished.tzinfo is None
                or not started <= created <= finished <= datetime.now(timezone.utc)):
            raise ValueError('original child creation is outside the creator wait interval')
        source_hash = proof['source_sha256']['tools/ck3-runtime-mcp/cold_start.py']
        if not re.fullmatch('[0-9a-fA-F]{64}', source_hash):
            raise ValueError('original creator source identity missing')
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise Error('unqualified original creator terminal receipt; preserve cleanup uncertainty') from exc
    digest = hashlib.sha256(raw).hexdigest()
    existing = record.get('creator_cleanup')
    if existing is not None:
        if existing.get('receipt', {}).get('sha256') != digest:
            raise Error('original cleanup reconciliation already consumed by another receipt')
        return {'status': 'ALREADY_RECONCILED', 'launch': record, 'mutation_replayed': False}
    if record.get('cleanup_pending') is not True:
        raise Error('no original pending creator cleanup to reconcile')
    original = path.read_bytes()
    if json.loads(original.decode('utf-8')) != record:
        raise Error('launch changed before creator cleanup reconciliation')
    archive = path.with_name(path.name + '.creator-preimage-' + uuid.uuid4().hex + '.json')
    with archive.open('xb') as stream:
        stream.write(original); stream.flush(); os.fsync(stream.fileno())
    candidate = {**record, 'creator_cleanup': {
        'v': 1, 'scope': 'CREATOR_THREAD_DESKTOP_AND_PROCESS_OWNED_HANDLES_ONLY',
        'basis': 'ORIGINAL_LAUNCHER_RETAINED_PROCESS_WAIT', 'profile': profile,
        'attempt': expected_attempt, 'creator_pid': proof['cli_pid'], 'creator_exit_code': proof['exit_code'],
        'launch_identity': {key: record[key] for key in (*ABSENCE_IDENTITY, 'tid')},
        'userdata': deepcopy(record['userdata']),
        'started_at_utc': proof['started_at_utc'], 'finished_at_utc': proof['finished_at_utc'],
        'receipt': {'path': str(evidence), 'identity': identity, 'sha256': digest},
        'preimage': {'path': str(archive), 'sha256': hashlib.sha256(original).hexdigest()},
        'prior_cleanup_pending': True, 'target_exit': 'NOT_PROVED', 'business': 'UNCHANGED_NO_REPLAY',
        'reconciled_at_utc': datetime.now(timezone.utc).isoformat()}}
    candidate.pop('cleanup_pending')
    # Process exit settles creator-owned resources only; prior failures remain in the preimage.
    if len(_record_bytes(candidate)) + 4096 > MAX_RECORD_BYTES:
        raise Error('creator cleanup proof cannot fit original recovery record')
    _save_launch(path, candidate, checkpoint)
    return {'status': 'CREATOR_CLEANUP_RECONCILED', 'launch': candidate,
            'game_exit_proved': False, 'mutation_replayed': False}


_process_group_custody = {}
_process_group_custody_lock = threading.Lock()


def _group_digest(proof):
    return hashlib.sha256(json.dumps(proof, sort_keys=True, separators=(',', ':'),
        allow_nan=False).encode()).hexdigest()


def _host_exit_empty(original, derived):
    """Keep queried zero and kernel/name-absence inference as distinct proofs."""
    try:
        if (not isinstance(original, dict) or not isinstance(derived, dict)
                or derived.get('phase') != 'EMPTY' or derived.get('assigned') is not True
                or any(derived.get(key) != original.get(key) for key in ('v','name','root','custodian','policy','assigned'))
                or derived.get('references_closed') != {'job': True, 'root': True}
                or derived.get('reference_closure_source') != 'ORIGINAL_CUSTODIAN_EXIT_PRIVATE_NONINHERITABLE_KEEPERS'
                or derived.get('derivation') != {'v': 1, 'scope': 'exact-owned-job-host-exit-v1',
                    'original_group_sha256': _group_digest(original)}):
            return False
        observed = derived['host_exit']['job_observation']
        if (observed.get('name') != original['name'] or observed.get('session') != original['root']['session']
                or observed.get('access') != 'JOB_OBJECT_QUERY'):
            return False
        if derived.get('empty_proof') == 'VERIFIED_NAMED_JOB_ACTIVE_PROCESS_ZERO':
            return (type(derived.get('active_processes')) is int and derived['active_processes'] == 0
                and derived.get('active_count_source') == 'QUERY_INFORMATION_JOB_OBJECT_BASIC_ACCOUNTING'
                and observed.get('status') == 'ACCOUNTING_QUERIED'
                and observed.get('query_reference_closed') is True)
        return (derived.get('empty_proof') == 'KERNEL_POLICY_JOB_NAME_ABSENT'
            and derived.get('active_processes') is None
            and derived.get('policy') == 'host-custody-kill-on-close-no-breakaway-v1'
            and derived.get('active_count_source') == 'KERNEL_POLICY_AND_EXACT_JOB_NAME_ABSENCE'
            and observed.get('status') == 'NAME_ABSENT' and observed.get('open_winerror') == 2)
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def _archived_host_exit_empty(record):
    archive = record.get('owned_process_group_host_exit_recovery')
    if not isinstance(archive, dict):
        return False
    try:
        return (archive.get('original_sha256') == _group_digest(archive['original'])
            and archive.get('derived') == record.get('owned_process_group')
            and _host_exit_empty(archive['original'], archive['derived']))
    except (KeyError, TypeError, ValueError):
        return False


def _settled_owned_group(record):
    with _process_group_custody_lock:
        if record.get('desktop') in _process_group_custody:
            return False
    group = record.get('owned_process_group') or {}
    if (group.get('phase') != 'EMPTY' or group.get('assigned') is not True
            or group.get('references_closed') != {'job': True, 'root': True}
            or group.get('root') != {key: record.get(key) for key in ABSENCE_IDENTITY}):
        return False
    if 'derivation' in group:
        return _archived_host_exit_empty(record)
    return type(group.get('active_processes')) is int and group['active_processes'] == 0


def finalize_process_group(path, record, checkpoint=None, *, deadline=None, api_factory=None):
    """Settle this owned launch's descendants before restoring its userdata."""
    import owned_process_group
    if not callable(checkpoint):
        raise Error('original durable launch checkpoint required for descendant closeout')
    if record.get('owned_process_group') is None:
        if (record.get('phase') == 'FAILED_NO_PROCESS' and record.get('process_created') is False
                and _terminal(record)):
            return {'phase': 'NOT_CREATED', 'active_processes': 0, 'resources_verified': True}
        if record.get('process_group_required') == 1:
            raise Error('owned launch is missing its original required process group')
        return {'phase': 'LEGACY_UNTRACKED', 'resources_verified': False}
    host_exit_recovery = (record.get('phase') == 'PROCESS_ABSENT'
        or record.get('phase') == 'EXITED' and not owned_process_group.host_owns(record)) and not any(
            key in record for key in ('cleanup_pending', 'cleanup_errors'))
    if not host_exit_recovery and (not _terminal(record) or record['phase'] != 'EXITED'):
        raise Error('descendant closeout requires the original verified Game terminal')
    group = record['owned_process_group']
    if (_terminal(record) and record['phase'] == 'EXITED' and _settled_owned_group(record)
            and group.get('empty_proof') == 'VERIFIED_ACTIVE_PROCESS_ZERO'):
        # The original custodian already queried the Job and closed both references.
        # Host death adds no stronger evidence to this measured terminal.
        return deepcopy(group)
    name = record['desktop']
    with _process_group_custody_lock:
        if name in _process_group_custody:
            raise Error('original descendant cleanup still holds unresolved native resources')
    end = time.monotonic() + 30 if deadline is None else deadline
    if type(end) not in (int, float) or not -float('inf') < end < float('inf'):
        raise Error('finite original descendant closeout deadline required')
    original_reference = record['owned_process_group']
    original_group = deepcopy(original_reference)
    archived = host_exit_recovery and _archived_host_exit_empty(record)
    if host_exit_recovery and 'owned_process_group_host_exit_recovery' in record and not archived:
        raise Error('original host-exit recovery archive differs from retained group')
    api = (api_factory or Native)()
    error = None
    result = None
    try:
        if api.session() != record['session']:
            raise Error('descendant closeout belongs to another Windows session')
        save = lambda: _save_launch(path, record, checkpoint)
        result = (original_group if archived else owned_process_group.verify_host_exit(api, record, save)
                  if host_exit_recovery else owned_process_group.finish(api, record, save, deadline=end))
    except BaseException as exc:
        error = exc
    try:
        errors = api.dispose()
    except BaseException as exc:
        errors = [repr(exc)]
    if errors:
        with _process_group_custody_lock:
            _process_group_custody[name] = api
        if host_exit_recovery:
            record['owned_process_group_host_exit_cleanup_errors'] = errors
        else:
            record['owned_process_group'].update(phase='UNKNOWN', cleanup_errors=errors)
        _save_launch(path, record, checkpoint)
        raise Error('original descendant handles remain unresolved: ' + '; '.join(errors)) from error
    if error is not None:
        raise error
    if not isinstance(result, dict) or result.get('phase') != 'EMPTY':
        raise Error('owned descendants are not confirmed empty')
    if host_exit_recovery and not archived:
        if (record.get('owned_process_group') is not original_reference
                or record['owned_process_group'] != original_group
                or original_group.get('root') != {key: record.get(key) for key in ABSENCE_IDENTITY}
                or not _host_exit_empty(original_group, result)):
            raise Error('detached host-exit proof differs from its original group; no installation')
        record['owned_process_group_host_exit_recovery'] = {'v': 1,
            'original': original_group, 'original_sha256': _group_digest(original_group), 'derived': deepcopy(result)}
        record['owned_process_group'] = deepcopy(result)
        _save_launch(path, record, checkpoint)  # Only checked disposal permits this single durable installation.
    return result


def _terminal(record):
    # A witnessed terminal remains evidence; unresolved cleanup prevents recovery authority.
    return not any(key in record for key in ("cleanup_pending", "cleanup_errors")) and (record["phase"] == "EXITED" or (
        record["phase"] == "FAILED_NO_PROCESS" and record.get("process_created") is False
        and not any(key in record for key in ("pid", "tid", "created_filetime"))))


def _latest(path, exe):
    # One small receipt per actual attempt, preserving prior evidence in place.
    # ponytail: O(attempts) lookup; add an index only if real history size warrants it.
    record, seen = _record(path, exe), set()
    while record is not None:
        attempt = record["desktop"]
        if attempt in seen:
            raise Error("cyclic attempt history; preserve all receipts")
        seen.add(attempt)
        following = path.with_name(attempt + ".next.json")
        successor = _record(following, exe)
        if successor is None:
            break
        # A saved absence can describe history; it never authorizes a new operation without resampling.
        # An error-bearing legacy exit can locate an existing owner without settling its cleanup.
        errors = record.get("cleanup_errors")
        historical_exit = (record["phase"] == "EXITED" and "cleanup_pending" not in record
                           and isinstance(errors, list) and bool(errors)
                           and all(isinstance(error, str) and bool(error) for error in errors))
        if (not _terminal(record) and record["phase"] != "PROCESS_ABSENT" and not historical_exit) or successor.get("previous_attempt") != attempt:
            raise Error("invalid successor or nonterminal predecessor; preserve history")
        path, record = following, successor
    return path, record


def _identity(api, handle, record):
    image, created = api.identity(handle)
    observed_image = executable(image)
    image_equal = observed_image == record["exe"]
    created_equal = created == record["created_filetime"]
    if not image_equal or not created_equal:
        detail = {"pid": record["pid"], "attempt": record["desktop"], "raw_image": image,
                  "expected_image": record["exe"], "observed_image": observed_image, "image_equal": image_equal,
                  "expected_created_filetime": str(record["created_filetime"]),
                  "observed_created_filetime": str(created),
                  "expected_created_filetime_type": type(record["created_filetime"]).__name__,
                  "observed_created_filetime_type": type(created).__name__, "created_filetime_equal": created_equal}
        raise Error("process identity changed; no PID rebinding or close; identity=" +
                    json.dumps(detail, ensure_ascii=False, sort_keys=True))


def _exit_files(domain):
    """Observe only this owned Save/Continue namespace; never inhibit engine writes."""
    from bootstrap import _plain, open_file, _identity
    from snapshots import MAX_CONTAINER_BYTES
    names = list((domain.root / "save games").iterdir())
    if (domain.root / "continue_game.json").exists():
        names.append(domain.root / "continue_game.json")
    result = {}
    for path in sorted(names):
        _plain(path)
        with open_file(path) as stream:
            before = os.fstat(stream.fileno())
            digest, size = hashlib.sha256(), 0
            while raw := stream.read(1024 * 1024):
                size += len(raw)
                if size > MAX_CONTAINER_BYTES:
                    raise Error("owned exit artifact exceeds its bound")
                digest.update(raw)
            after = os.fstat(stream.fileno())
            if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
                raise Error("owned exit artifact is still changing")
            result[str(path.relative_to(domain.root))] = {
                "identity": _identity(stream), "bytes": size, "mtime_ns": after.st_mtime_ns,
                "sha256": digest.hexdigest()}
    return result


@contextmanager
def _exit_log(path):
    """Use the ordinary append-compatible reader, not an immutable material lease."""
    from bootstrap import _plain, _identity
    path = _plain(path)
    with path.open("rb") as stream:  # Same read sharing as observation.poll_logs; no write access.
        current = _plain(path).stat()
        if (_identity(stream) != [current.st_dev, current.st_ino]
                or os.get_inheritable(stream.fileno())):
            raise Error("owned exit log object changed or its reader is inheritable")
        yield stream


def _exit_pattern(domain):
    return re.compile(
        r"file: common/scripted_guis/ck3rt_owned_exit\.txt line: [0-9]+ "
        r"\(ck3rt_exit_" + re.escape(domain) + r"_(?P<entry>[a-z_]+):effect\): "
        r"ck3exit> v=2 domain=" + re.escape(domain) + r" phase=(?P<phase>(?P=entry))$")


class ExitCaptureError(Error):
    def __init__(self, kind, witness):
        super().__init__("owned exit capture refused: " + kind)
        self.kind, self.witness = kind, witness


def _exit_source(stream, cursor, source=None):
    from bootstrap import _identity, _plain
    stat = os.fstat(stream.fileno())
    current = _plain(Path(stream.name)).stat()
    if (_identity(stream) != cursor["identity"] or [current.st_dev, current.st_ino] != cursor["identity"]
            or min(stat.st_size, current.st_size) < cursor["offset"]):
        raise Error("owned exit log generation changed")
    if source is not None:
        from observation import _generation
        prefix = bytes.fromhex(source["prefix"])
        if (source["blocked"] is not False or len(prefix) > 128
                or type(source["offset"]) is not int or not 0 <= source["offset"] <= cursor["start"]
                or _generation(current) != source["generation"]):
            raise Error("owned exit differs from its original cold-session generation")
        stream.seek(0)
        if stream.read(len(prefix)) != prefix:
            raise Error("owned exit cold-session prefix changed")
        if cursor["start"]:
            stream.seek(cursor["start"] - 1)
            if stream.read(1) != b"\n":
                raise Error("original close cursor is not a complete-line boundary")
    return min(stat.st_size, current.st_size)


def _exit_bound(domain, protocol, source):
    with _exit_log(domain.root / "logs/debug.log") as stream:
        return _exit_source(stream, protocol["log"], source)


def _exit_phases(domain, protocol, *, end=None, source=None):
    cursor = protocol["log"]
    with _exit_log(domain.root / "logs/debug.log") as stream:
        size = _exit_source(stream, cursor, source)
        if end is not None and size < end:
            raise Error("owned exit log truncated during bounded catch-up")
        stream.seek(cursor["offset"])
        size = 65537 if end is None else min(65536, max(0, end - cursor["offset"]))
        raw = stream.read(size)
        if end is not None and len(raw) != size:
            raise Error("owned exit fixed-prefix read was short")
        _exit_source(stream, cursor, source)
    if len(raw) > 65536:
        raise Error("owned exit capture exceeded its original bounded interval")
    pattern = _exit_pattern(domain.record["id"])
    records = []
    offset = cursor["offset"]
    for line in raw.splitlines(keepends=True):
        if not line.endswith(b"\n"):
            break  # The next capture must see the complete original line.
        value = line.decode("utf-8").rstrip("\r\n")
        match = pattern.search(value)
        if match:
            if match["entry"] != match["phase"]:
                raise Error("owned exit producer/header differs")
            records.append({"phase": match["phase"], "offset": offset, "end": offset + len(line), "raw": value,
                            "captured_at_utc": datetime.now(timezone.utc).isoformat()})
        elif "ck3exit>" in value:
            raise ExitCaptureError("producer_header", {"offset": offset, "raw": value,
                                   "identity": list(cursor["identity"]), "line_bytes": len(line),
                                   "line_sha256": hashlib.sha256(line).hexdigest()})
        offset += len(line)
    cursor["offset"] = offset
    return records


def _exit_catchup(domain, proof, source, deadline, path, record, checkpoint):
    """Qualify a fixed prefix plus at most one observed append; never chase a moving EOF."""
    end = _exit_bound(domain, proof, source)
    for interval in range(2):
        while proof["log"]["offset"] < end:
            if time.monotonic() >= deadline:
                return False
            before = proof["log"]["offset"]
            staged = {**proof, "log": dict(proof["log"]), "records": list(proof["records"])}
            staged["records"].extend(_exit_phases(domain, staged, end=end, source=source))
            _exit_next(staged)
            if staged["log"]["offset"] == before:
                if end - before >= 65536:
                    raise Error("owned exit line exceeds the original 65536-byte capture bound")
                return False
            if not _record_capacity({**record, "native_exit": staged}):
                raise Error("owned exit receipts exceed the retained record bound")
            proof["log"]["offset"], proof["records"] = staged["log"]["offset"], staged["records"]
            _save_launch(path, record, checkpoint)
        if time.monotonic() >= deadline:
            return False
        current = _exit_bound(domain, proof, source)
        if current == end:
            if proof.get("reconciliation", {}).get("v") == 2:
                proof["reconciliation"]["qualified_end"] = end
            return True
        if interval:
            raise Error("owned exit source kept growing during finite-prefix qualification")
        end = current
    return False


def _close_capture_admission(record, domain, association=None):
    proof = record.get("native_exit")
    if isinstance(proof, dict) and 'window_thread_id' in proof:
        _exit_window_thread(record)
    if (not isinstance(proof, dict) or type(proof.get("v")) is not int or proof["v"] != 2
            or proof.get("phase") != "unknown" or proof.get("sent") != ["close"]
            or proof.get("request_enqueued") is not True or proof.get("records") != []
            or any(key in proof for key in ("reconciliation", "after", "exit_code"))
            or proof.get("identity") != {k: record[k] for k in (*ABSENCE_IDENTITY, "tid")}
            or proof.get("domain") != domain.record["id"]
            or domain.record.get("native_exit", {}).get("version") != 2
            or record.get("userdata") != {"root": str(domain.root), "id": domain.record["id"],
                                          "identity": domain.record["directories"][""]}
            or type(proof.get("hwnd")) is not int or not 0 < proof["hwnd"] < 0xffffffffffffffff
            or type(proof.get("before")) is not dict):
        raise Error("reconciliation needs an original unclaimed v2 close-only capture failure")
    cursor = proof["log"]
    if (type(cursor.get("start")) is not int or cursor.get("offset") != cursor["start"] or cursor["start"] < 0
            or not isinstance(cursor.get("identity"), list) or len(cursor["identity"]) != 2
            or any(type(n) is not int or n <= 0 for n in cursor["identity"])):
        raise Error("reconciliation cannot replace or advance the original failed cursor")
    failure = proof.get("failure")
    if isinstance(failure, dict) and failure.get("kind") == "producer_header":
        witness = failure.get("witness", {})
        if (witness.get("identity") != cursor["identity"] or type(witness.get("offset")) is not int
                or not cursor["start"] <= witness["offset"] < cursor["start"] + 65536):
            raise Error("capture-failure witness is foreign to the original interval")
        admission = {"kind": "structured_producer_header", "witness": witness}
    elif failure is None and association is not None:
        admission = association
        witness = association["witness"]
    else:
        raise Error("generic UNKNOWN is not a classified parser-only failure; preserve it")
    if "raw_omitted" in witness:
        raise Error("an omitted diagnostic is not a complete readiness witness")
    match = _exit_pattern(proof["domain"]).search(witness.get("raw", ""))
    if not match or match["phase"] not in {"ready_save", "ready_nosave"}:
        raise Error("original failure witness is not the corrected strict readiness producer")
    return admission


def _mouse_material(domain):
    from bootstrap import _mouse_carrier, NATIVE_EXIT_MOUSE_SHA256
    material = domain.record.get('native_exit', {})
    carrier = material.get('carrier')
    if carrier is None:
        return None
    _mouse_carrier(domain.record['profile'], carrier)
    if material.get('version') != 2 or material.get('template', {}).get('sha256') != NATIVE_EXIT_MOUSE_SHA256:
        raise Error('mouse carrier does not match its prepared material')
    return carrier


def _mouse_pattern(domain, material):
    return re.compile(r'file: common/scripted_guis/ck3rt_owned_exit\.txt line: [0-9]+ '
        r'\(ck3rt_mouse_' + re.escape(domain) + '_' + re.escape(material['nonce'])
        + r'_(?P<entry>probe_ready|qualified|geometry_unsave|geometry_exit|arm_ready|armed):effect\): '
        + r'ck3mouse> v=1 domain=' + re.escape(domain) + ' nonce=' + re.escape(material['nonce'])
        + ' context=' + re.escape(material['context']) + r' layout=viewport-percent-v1 phase=(?P=entry) '
        + r'player=(?P<player>[1-9][0-9]*) root=(?P<root>[1-9][0-9]*)$')


def _mouse_order(domain_id, mouse):
    expected = ['probe_ready', 'qualified', 'geometry_unsave', 'geometry_exit', 'arm_ready', 'armed']
    phases = [r['phase'] for r in mouse['records']]
    actions = ['probe', 'geometry_unsave', 'geometry_exit', 'arm']
    if phases != expected[:len(phases)] or len(phases) > 6 or mouse['sent'] != actions[:len(mouse['sent'])]:
        raise Error('ambiguous mouse callback/claim order')
    pattern = _mouse_pattern(domain_id, mouse['material'])
    lower = datetime.fromisoformat(mouse['started_at_utc'])
    deadline = datetime.fromisoformat(mouse['deadline_at_utc'])
    if lower.tzinfo is None or deadline - lower != timedelta(seconds=30):
        raise Error('mouse qualification window is invalid or renewed')
    offset = mouse['log']['start']; actor = None
    for row in mouse['records']:
        match = pattern.search(row['raw'])
        captured = datetime.fromisoformat(row['captured_at_utc'])
        if (not match or match['entry'] != row['phase'] or match['player'] != match['root']
                or not offset <= row['offset'] < row['end'] <= mouse['log']['offset']
                or not lower <= captured <= deadline):
            raise Error('mouse callback is stale, foreign or outside its original cursor/window')
        if actor is None: actor = match['player']
        if actor != match['player']:
            raise Error('mouse callback actor context changed')
        claim = ('probe' if row['phase'] == 'qualified' else 'arm' if row['phase'] == 'armed'
                 else row['phase'] if row['phase'].startswith('geometry_') else None)
        if claim is not None:
            if claim not in mouse['sent'] or not mouse['claims'][claim]['cursor'] <= row['offset']:
                raise Error('mouse callback predates its durable original input claim')
            if not datetime.fromisoformat(mouse['claims'][claim]['at_utc']) <= captured:
                raise Error('mouse callback predates input admission')
        offset = row['end']
    return phases


def _mouse_rows(domain, mouse, end):
    cursor = mouse['log']
    with _exit_log(domain.root / 'logs/debug.log') as stream:
        if _exit_source(stream, cursor, mouse['source']) < end:
            raise Error('mouse qualification source was truncated')
        stream.seek(cursor['offset'])
        count = min(65536, end - cursor['offset'])
        raw = stream.read(count)
        if len(raw) != count: raise Error('short fixed-prefix mouse read')
        _exit_source(stream, cursor, mouse['source'])
    rows = []; offset = cursor['offset']; pattern = _mouse_pattern(domain.record['id'], mouse['material'])
    for line in raw.splitlines(keepends=True):
        if not line.endswith(b'\n'): break
        value = line.decode('utf-8').rstrip('\r\n')
        if 'ck3mouse>' in value:
            match = pattern.search(value)
            if len(line) > 2048 or not match:
                raise Error('unqualified mouse producer at byte ' + str(offset) + '; sha256=' + hashlib.sha256(line).hexdigest())
            rows.append({'phase': match['entry'], 'offset': offset, 'end': offset + len(line), 'raw': value,
                         'captured_at_utc': datetime.now(timezone.utc).isoformat()})
        elif 'ck3exit>' in value and len(mouse['records']) + len(rows) < 6:
            raise Error('probe-mode/stale exit readiness cannot authorize production')
        offset += len(line)
    return rows, offset


def _mouse_capture(domain, record, path, checkpoint, deadline):
    mouse = record['native_exit']['mouse']
    end = _exit_bound(domain, mouse, mouse['source'])
    for append in range(2):
        while mouse['log']['offset'] < end:
            if time.monotonic() >= deadline: return False
            rows, offset = _mouse_rows(domain, mouse, end)
            if offset == mouse['log']['offset']:
                if end - offset >= 65536: raise Error('mouse qualification line exceeds read bound')
                return False
            staged = deepcopy(mouse)
            staged['records'].extend(rows); staged['log']['offset'] = offset
            _mouse_order(domain.record['id'], staged)
            candidate = {**record, 'native_exit': {**record['native_exit'], 'mouse': staged}}
            if not _record_capacity(candidate): raise Error('mouse qualification exceeds retained record budget')
            mouse.update(staged)
            _save_launch(path, record, checkpoint)
        current = _exit_bound(domain, mouse, mouse['source'])
        if current == end: return time.monotonic() < deadline
        if append: raise Error('mouse source kept growing during finite-prefix qualification')
        end = current
    return False


def _mouse_fresh(mouse):
    if datetime.now(timezone.utc) >= datetime.fromisoformat(mouse['deadline_at_utc']):
        raise Error('original mouse qualification window is spent; no renewal')
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(mouse['records'][-1]['captured_at_utc'])).total_seconds()
    if not 0 <= age <= 5: raise Error('mouse callback is not fresh within five seconds')


def _mouse_guard(domain, record, api, hwnd):
    proof = record['native_exit']; mouse = proof.get('mouse')
    material = _mouse_material(domain)
    if (not isinstance(mouse, dict) or material is None or mouse['material'] != material
            or mouse['phase'] != 'production' or _mouse_order(domain.record['id'], mouse) != ['probe_ready', 'qualified', 'geometry_unsave', 'geometry_exit', 'arm_ready', 'armed']
            or mouse['sent'] != ['probe', 'geometry_unsave', 'geometry_exit', 'arm'] or mouse['log']['identity'] != proof['log']['identity']
            or mouse['log']['start'] != proof['log']['start']):
        raise Error('fresh engine qualification is required before any mouse semantic stage')
    _mouse_fresh(mouse)
    # Re-read bound bytes; a cached success flag or caller-edited row is not qualification.
    reread = {**mouse, 'log': {**mouse['log'], 'offset': mouse['log']['start']}, 'records': []}
    actual = []
    while reread['log']['offset'] < mouse['log']['offset']:
        rows, offset = _mouse_rows(domain, reread, mouse['log']['offset'])
        if offset == reread['log']['offset']: raise Error('mouse receipt prefix is incomplete')
        actual.extend(rows); reread['records'].extend(rows); reread['log']['offset'] = offset
    keys = ('phase', 'offset', 'end', 'raw')
    if [{k:r[k] for k in keys} for r in actual] != [{k:r[k] for k in keys} for r in mouse['records']]:
        raise Error('stored mouse qualification differs from the actual original source')
    if api.client_geometry(hwnd) != mouse['geometry']:
        raise Error('qualified client/DPI geometry changed')
    if any(r['offset'] < mouse['records'][-1]['end'] for r in proof['records']):
        raise Error('production readiness predates the harmless arming transition')
    _mouse_fresh(mouse)  # Actual source reread and geometry measurement can consume eligibility.


def _mouse_probe(api, handle, desktop, hwnd, record, path, checkpoint, domain, deadline):
    mouse = record['native_exit']['mouse']
    while time.monotonic() < deadline:
        if not api.running(handle): raise Error('owner became terminal before harmless qualification')
        caught_up = _mouse_capture(domain, record, path, checkpoint, deadline)
        phases = _mouse_order(domain.record['id'], mouse)
        if caught_up and phases == ['probe_ready'] and mouse['sent'] == []:
            action = 'probe'
        elif caught_up and phases == ['probe_ready', 'qualified'] and mouse['sent'] == ['probe']:
            action = 'geometry_unsave'
        elif caught_up and phases == ['probe_ready', 'qualified', 'geometry_unsave'] and mouse['sent'] == ['probe', 'geometry_unsave']:
            action = 'geometry_exit'
        elif caught_up and phases == ['probe_ready', 'qualified', 'geometry_unsave', 'geometry_exit', 'arm_ready'] and mouse['sent'] == ['probe', 'geometry_unsave', 'geometry_exit']:
            action = 'arm'
        elif caught_up and len(phases) == 6 and mouse['sent'] == ['probe', 'geometry_unsave', 'geometry_exit', 'arm']:
            mouse['phase'] = 'production'; _save_launch(path, record, checkpoint); return
        else:
            api.running(handle, 100); continue
        _mouse_fresh(mouse)
        _exit_input_guard(api, handle, desktop, hwnd, record)
        if api.client_geometry(hwnd) != mouse['geometry']: raise Error('mouse geometry changed before harmless input')
        if _exit_bound(domain, mouse, mouse['source']) != mouse['log']['offset']: raise Error('mouse source changed after qualification')
        mouse['sent'].append(action)
        mouse['claims'][action] = {'at_utc': datetime.now(timezone.utc).isoformat(), 'cursor': mouse['log']['offset']}
        _save_launch(path, record, checkpoint)  # Harmless claims are durable, distinct from the six exit phases.
        _exit_input_guard(api, handle, desktop, hwnd, record)
        if time.monotonic() >= deadline: raise Error('mouse deadline reached after claim; no input')
        api.post_exit_mouse(hwnd, action, mouse['geometry'], deadline=deadline, mouse=mouse)
    raise Error('harmless mouse qualification incomplete; no retry or semantic input')


def _exit_window_thread(record):
    """A pending legacy proof keeps its primary-TID contract; never upgrade it."""
    proof = record['native_exit']
    value = proof['window_thread_id'] if 'window_thread_id' in proof else record['tid']
    if type(value) is not int or not 0 < value < 2**32:
        raise Error('invalid original exit GUI thread identity')
    return value


def _state_window_candidates(api, candidates):
    """Identify the application window without treating visibility as authority."""
    if len(candidates)<=1:return candidates,[]
    descriptions=[]
    for hwnd in candidates:
        try:descriptions.append(api.window_description(hwnd))
        except Exception as error:descriptions.append({'hwnd':hwnd,'error':repr(error)})
    for flag in ('application','system_menu'):
        selected=[row['hwnd'] for row in descriptions
            if type(row.get('style')) is int and type(row.get('ex_style')) is int
            and not row['ex_style']&0x80
            and (row['ex_style']&0x40000 if flag=='application' else row['style']&0x80000)]
        if len(selected)==1:return selected,descriptions
    return candidates,descriptions


def _exit_input_guard(api, handle, desktop, hwnd, record):
    _identity(api, handle, record)
    api.non_input(desktop)
    proof = record['native_exit']
    expected_thread = _exit_window_thread(record)
    state_close = proof.get('v') in {3,4}
    if (not api.running(handle) or hwnd not in api.desktop_windows(desktop)
            or not api.is_window(hwnd) or api.window_pid(hwnd) != record['pid']
            or api.window_tid(hwnd) != expected_thread
            or 'window_thread_id' in proof and proof.get('hwnd') != hwnd
            or api.owner(hwnd) or not state_close and (not api.visible(hwnd) or not api.enabled(hwnd))):
        raise Error('owned exit window/process changed')


def _exit_send(api, handle, desktop, hwnd, record, path, checkpoint, action, *, deadline=None, domain=None):
    _exit_input_guard(api, handle, desktop, hwnd, record)
    proof = record["native_exit"]
    mouse = domain is not None and _mouse_material(domain) is not None and action != 'close'
    if mouse:
        _mouse_guard(domain, record, api, hwnd)
    proof["sent"].append(action)
    proof["phase"] = "waiting"
    _save_launch(path, record, checkpoint)  # Claim BEFORE enqueue; rejection/interruption cannot authorize replay.
    _exit_input_guard(api, handle, desktop, hwnd, record)  # Checkpoint is not a fresh sample.
    if deadline is not None and time.monotonic() >= deadline:
        raise Error("owned exit reconciliation deadline reached after claim; no input")
    if action == "close":
        api.post_close(hwnd)
        proof["request_enqueued"] = True
        _save_launch(path, record, checkpoint)
    elif mouse:
        _mouse_guard(domain, record, api, hwnd)
        if _exit_bound(domain, proof, proof['mouse']['source']) != proof['log']['offset']:
            raise Error('native exit source changed after bounded readiness; no mouse input')
        api.post_exit_mouse(hwnd, action, proof['mouse']['geometry'], deadline=deadline, mouse=proof['mouse'])
    else:
        api.post_exit_key(hwnd, action)


def _exit_next(protocol):
    """Select a new stage only from the original, ordered engine receipts."""
    phases = [r["phase"] for r in protocol["records"]]
    allowed = {"ready_save", "ready_nosave", "unsave_issued", "unsave_returned", "exit_issued", "exit_returned"}
    if len(phases) != len(set(phases)) or set(phases) - allowed:
        raise Error("ambiguous/repeated owned exit receipt")
    sent = protocol["sent"]
    if sent not in (["close"], ["close", "unsave"], ["close", "exit"], ["close", "unsave", "exit"]):
        raise Error("invalid owned exit effect history")
    for action in ("unsave", "exit"):
        issued, returned = action + "_issued", action + "_returned"
        if issued in phases and action not in sent or returned in phases and (
                issued not in phases or phases.index(returned) <= phases.index(issued)):
            raise Error("owned exit receipt has no original ordered effect")
    if "unsave" in sent and "ready_nosave" in phases and (
            "unsave_returned" not in phases or phases.index("ready_nosave") < phases.index("unsave_returned")):
        raise Error("save choice changed before the original unsave completed")
    if sent == ["close"]:
        if "ready_save" in phases and "ready_nosave" in phases:
            raise Error("confirmation choice changed during admission")
        if phases == ["ready_save"]:
            return "unsave"
        if phases == ["ready_nosave"]:
            return "exit"
    if sent == ["close", "unsave"] and phases == [
            "ready_save", "unsave_issued", "unsave_returned", "ready_nosave"]:
        return "exit"
    return None


def normal_no_save_exit(record):
    """A cached OS exit alone never satisfies the owned GUI-consumer contract."""
    if "force_exit" in record:
        return False
    if isinstance(record.get('native_exit'),dict) and record['native_exit'].get('v') in {3, 4, 5, 6}:
        from native_exit_host import normal
        return normal(record)
    try:
        proof = record["native_exit"]
        _exit_window_thread(record)
        phases = [r["phase"] for r in proof["records"]]
        expected = (["ready_nosave"] if proof["sent"] == ["close", "exit"] else
                    ["ready_save", "unsave_issued", "unsave_returned", "ready_nosave"])
        pattern = _exit_pattern(proof["domain"])
        lower = datetime.fromisoformat(proof["started_at_utc"])
        upper = datetime.fromisoformat(record["terminal"]["observed_at_utc"])
        offset = proof["log"]["start"]
        valid_capture = (isinstance(proof["log"]["identity"], list) and len(proof["log"]["identity"]) == 2
                         and all(type(n) is int and n > 0 for n in proof["log"]["identity"])
                         and type(offset) is int and offset >= 0 and lower.tzinfo is not None and upper.tzinfo is not None)
        for row in proof["records"]:
            match = pattern.search(row["raw"])
            captured = datetime.fromisoformat(row["captured_at_utc"])
            valid_capture = (valid_capture and match is not None and match["entry"] == match["phase"] == row["phase"]
                             and type(row["offset"]) is int and type(row["end"]) is int
                             and offset <= row["offset"] < row["end"] <= proof["log"]["offset"]
                             and lower <= captured <= upper)
            offset = row["end"]
        reconciliation = proof.get("reconciliation")
        if 'mouse' in proof:
            from bootstrap import _mouse_context, _mouse_carrier
            mouse = proof['mouse']
            _mouse_point(mouse['geometry'], 'probe')
            _mouse_carrier(record['native_world']['binding']['profile'], mouse['material'])
            valid_capture = (valid_capture and mouse['v'] == 1 and mouse['phase'] == 'production'
                and _mouse_order(proof['domain'], mouse) == ['probe_ready', 'qualified', 'geometry_unsave', 'geometry_exit', 'arm_ready', 'armed']
                and mouse['sent'] == ['probe', 'geometry_unsave', 'geometry_exit', 'arm'] and mouse['log']['identity'] == proof['log']['identity']
                and mouse['log']['start'] == proof['log']['start']
                and mouse['material']['context'] == _mouse_context(record['native_world']['binding']['profile'])
                and all(r['offset'] >= mouse['records'][-1]['end'] for r in proof['records'])
                and all(lower <= datetime.fromisoformat(r['captured_at_utc']) <= upper for r in mouse['records']))
        if reconciliation is not None:
            start = datetime.fromisoformat(reconciliation["started_at_utc"])
            deadline = datetime.fromisoformat(reconciliation["deadline_at_utc"])
            finished = datetime.fromisoformat(reconciliation["finished_at_utc"])
            version = reconciliation["v"]
            accounting = (type(version) is int and type(reconciliation["captured_bytes"]) is int
                and reconciliation["captured_bytes"] == proof["log"]["offset"] - proof["log"]["start"] >= 0)
            if version == 1:
                accounting = (accounting and reconciliation["byte_limit"] == 1 << 20
                              and reconciliation["captured_bytes"] <= 1 << 20)
            elif version == 2:
                accounting = (accounting and reconciliation["capture"] == "finite_prefixes"
                    and type(reconciliation["read_limit"]) is int and reconciliation["read_limit"] == 65536
                    and type(reconciliation["qualified_end"]) is int and reconciliation["qualified_end"] == proof["log"]["offset"]
                    and "byte_limit" not in reconciliation)
            else:
                accounting = False
            valid_capture = (valid_capture and accounting
                and reconciliation["phase"] == "observed_terminal" and "failure" not in reconciliation
                and reconciliation["original_phase"] == "unknown"
                and deadline - start == timedelta(seconds=30) and lower <= start <= finished <= deadline
                and all(start <= datetime.fromisoformat(row["captured_at_utc"]) <= finished for row in proof["records"]))
        return (valid_capture and proof["v"] == 2 and type(proof["v"]) is int and proof["phase"] == "complete"
                and re.fullmatch(r"[0-9a-f]{32}", proof["domain"]) is not None
                and proof["sent"] in (["close", "exit"], ["close", "unsave", "exit"])
                and proof["identity"] == {k: record[k] for k in (*ABSENCE_IDENTITY, "tid")}
                and proof["domain"] == record["userdata"]["id"]
                and phases == expected + ["exit_issued", "exit_returned"]
                and proof["exit_code"] == 0 and type(proof["exit_code"]) is int
                and proof["before"] == proof["after"]
                and record["phase"] == "EXITED"
                and record["terminal"]["kind"] == "verified_process_handle_signaled"
                and not any(k in record for k in ("cleanup_pending", "cleanup_errors", "error")))
    except (KeyError, TypeError, ValueError, Error):
        return False


def _exit_start_cursor(domain,deadline,*,clock=None,sleep=None):
    """Admit only a complete fresh boundary, before any close input; never renew the deadline."""
    from bootstrap import _identity as file_identity
    clock=clock or time.monotonic;sleep=sleep or time.sleep
    identity=None;lower=0
    while clock()<deadline:
        with _exit_log(domain.root/'logs/debug.log') as stream:
            current=file_identity(stream);size=os.fstat(stream.fileno()).st_size
            if identity is not None and (current!=identity or size<lower):
                raise Error('exit source changed during original pre-input boundary admission')
            identity=current;lower=size
            if size:stream.seek(size-1)
            if not size or stream.read(1)==b'\n':
                return {'identity':current,'offset':size,'start':size}
        sleep(min(.01,max(0,deadline-clock())))
    raise Error('original close deadline spent before complete-line admission; no close input')


def _owned_close(api, handle, desktop, hwnd, record, path, checkpoint, domain):
    """One normal close and at most two normal button inputs. Never replay a lost effect."""
    if "native_exit" in record:
        return  # An uncertain original attempt is preserved, including after process restart.
    if domain.record.get('native_exit',{}).get('version') in {3, 4, 5, 6}:
        from native_exit_host import close
        return close(api,handle,desktop,hwnd,record,path,checkpoint,domain)
    domain.verify()
    if (domain.record.get("native_exit", {}).get("version") != 2
            or record.get("userdata") != {"root": str(domain.root), "id": domain.record["id"],
                                          "identity": domain.record["directories"][""]}):
        raise Error("owned normal exit requires its original version-2 material")
    window_thread_id = api.window_tid(hwnd)
    if type(window_thread_id) is not int or not 0 < window_thread_id < 2**32:
        raise Error('owned normal exit needs the actual selected GUI thread')
    admission_started=datetime.now(timezone.utc);deadline=time.monotonic()+30
    log=_exit_start_cursor(domain,deadline)
    proof = {"v": 2, "domain": domain.record["id"], "phase": "intent",
             "identity": {k: record[k] for k in (*ABSENCE_IDENTITY, "tid")}, "hwnd": hwnd,
             "window_thread_id": window_thread_id,
             "started_at_utc": admission_started.isoformat(), "log": log,
             "sent": [], "records": [], "before": _exit_files(domain)}
    record["native_exit"] = proof

    try:
        mouse = _mouse_material(domain)
        if mouse is not None:
            from observation import _generation
            with _exit_log(domain.root / 'logs/debug.log') as stream:
                stat = (domain.root / 'logs/debug.log').stat(); stream.seek(0)
                source = {'generation': _generation(stat), 'prefix': stream.read(128).hex(),
                          'offset': log['start'], 'blocked': False, 'skip_fragment': False}
            started = admission_started
            proof['mouse'] = {'v': 1, 'phase': 'observing', 'material': deepcopy(mouse), 'claims': {},
                              'geometry': api.client_geometry(hwnd), 'source': source, 'log': dict(log),
                              'records': [], 'sent': [], 'started_at_utc': started.isoformat(),
                              'deadline_at_utc': (started + timedelta(seconds=30)).isoformat()}
        if time.monotonic()>=deadline:raise Error('original close deadline spent before first input')
        _exit_send(api, handle, desktop, hwnd, record, path, checkpoint, "close")
        if mouse is not None:
            _mouse_probe(api, handle, desktop, hwnd, record, path, checkpoint, domain, deadline)
        while True:
            if mouse is not None:
                if not _exit_catchup(domain, proof, proof['mouse']['source'], deadline, path, record, checkpoint):
                    proof['phase'] = 'incomplete'
                    break
            else:
                fresh = _exit_phases(domain, proof)
                proof["records"].extend(fresh)
                if fresh:
                    _save_launch(path, record, checkpoint)
            action = _exit_next(proof)
            if not api.running(handle):
                if mouse is not None:
                    if not _exit_catchup(domain, proof, proof['mouse']['source'], deadline, path, record, checkpoint):
                        raise Error('original mouse terminal prefix remains unqualified')
                else:
                    proof["records"].extend(_exit_phases(domain, proof))
                _exit_next(proof)  # Validate one terminal drain; never dispatch its next action.
                proof.update(exit_code=api.exit_code(handle), after=_exit_files(domain), phase="observed_terminal")
                break
            if action:
                _exit_send(api, handle, desktop, hwnd, record, path, checkpoint, action,
                           **({'domain': domain, 'deadline': deadline} if mouse is not None else {}))
            if time.monotonic() >= deadline:
                proof["phase"] = "incomplete"
                break
            api.running(handle, 100)  # A bounded observation wait; no message is retried.
    except Exception as exc:
        proof["phase"] = "unknown"
        proof["failure"] = {"kind": exc.kind if isinstance(exc, ExitCaptureError) else "non_capture",
                            "error": str(exc),
                            "witness": exc.witness if isinstance(exc, ExitCaptureError) else None,
                            "observed_at_utc": datetime.now(timezone.utc).isoformat()}
        _save_launch(path, record, checkpoint)
        raise
    _save_launch(path, record, checkpoint)


def _owned_reconcile(api, handle, desktop, hwnd, record, path, checkpoint, domain, context):
    proof = record["native_exit"]
    if "reconciliation" in proof:
        return  # No second window, including interruption before or after a key claim.
    mouse = _mouse_material(domain)
    if mouse is not None:
        _mouse_guard(domain, record, api, hwnd)  # No probe fallback or new qualification window.
    elif 'mouse' in proof:
        raise Error('old keyboard material cannot adopt a mouse proof')
    admission = _close_capture_admission(record, domain, context.get("association"))
    now = datetime.now(timezone.utc)
    deadline = time.monotonic() + 30
    reconciliation = {"v": 2, "phase": "admitted", "started_at_utc": now.isoformat(),
                      "deadline_at_utc": (now + timedelta(seconds=30)).isoformat(),
                      "capture": "finite_prefixes", "read_limit": 65536,
                      "qualified_end": proof["log"]["offset"], "admission": admission,
                      "original_phase": proof["phase"], "source": context["source"]}
    proof["reconciliation"] = reconciliation
    source = context["source"]
    try:
        _save_launch(path, record, checkpoint)
        if _exit_files(domain) != proof["before"]:
            raise Error("Save/Continue changed since the original close")
        while time.monotonic() < deadline:
            caught_up = _exit_catchup(domain, proof, source, deadline, path, record, checkpoint)
            action = _exit_next(proof)
            if proof["records"] and proof["records"][0]["raw"] != admission["witness"]["raw"]:
                raise Error("original readiness differs from the admitted capture-failure witness")
            if not api.running(handle):
                if not _exit_catchup(domain, proof, source, deadline, path, record, checkpoint):
                    raise Error("terminal suffix is not fully captured within the reconciliation window")
                _exit_next(proof)  # One terminal drain; never dispatch its next stage.
                proof.update(exit_code=api.exit_code(handle), after=_exit_files(domain), phase="observed_terminal")
                reconciliation["phase"] = "observed_terminal"
                break
            if caught_up and action and time.monotonic() < deadline:
                if _exit_bound(domain, proof, source) != proof["log"]["offset"]:
                    raise Error("owned exit source changed after full-prefix qualification; no input")
                if _exit_files(domain) != proof["before"]:
                    raise Error("Save/Continue changed before the next unclaimed exit stage")
                reconciliation["phase"] = "waiting"
                _exit_send(api, handle, desktop, hwnd, record, path, checkpoint, action, deadline=deadline,
                           **({'domain': domain} if mouse is not None else {}))
            api.running(handle, 100)
        else:
            proof["phase"] = reconciliation["phase"] = "incomplete"
    except Exception as exc:
        proof["phase"] = reconciliation["phase"] = "unknown"
        reconciliation["failure"] = {"kind": exc.kind if isinstance(exc, ExitCaptureError) else "non_capture",
                                     "error": str(exc),
                                     "witness": exc.witness if isinstance(exc, ExitCaptureError) else None}
        _save_launch(path, record, checkpoint)
        raise
    finally:
        reconciliation["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
        reconciliation["captured_bytes"] = proof["log"]["offset"] - proof["log"]["start"]
        _save_launch(path, record, checkpoint)


def operate(operation, exe, path, checkpoint, api_factory=None, *, expected_previous_attempt=None,
            expected_attempt=None, preparation=None, exit_domain=None, reconcile_context=None,
            observation_run=None, observation_profile=None):
    """Shared operation; caller holds the executable lock across read/checkpoint/use.

    A next-attempt token authorizes exactly one successor, never resuming creation.
    """
    exe = executable(exe)
    origin = path
    path, record = _latest(path, exe)
    launching = operation in {"cold_start", "cold_next_attempt"}
    association = None
    managed = None
    if observation_run is not None:
        if not launching or not hasattr(preparation, 'domain'):
            raise Error('owned observation is selectable only for a new normal owned launch')
        association = owned_observation.Association(observation_run, observation_profile, preparation)
    authority = _canonical_launch.get()
    if launching and authority is not None:
        if association is not None:
            raise Error('canonical managed and observer launch boundaries are mutually exclusive')
        managed = ManagedLaunch(preparation, authority)
    if operation in {"cold_close_reconcile", "cold_force_terminate"}:
        if (not isinstance(expected_attempt, str) or not re.fullmatch(r"ck3rt_[0-9a-f]{32}", expected_attempt)
                or record is None or record.get("desktop") != expected_attempt or exit_domain is None):
            raise Error("owned close/force requires the exact original expected_attempt and domain")
        if operation == "cold_force_terminate":
            exit_domain.verify()
            if (not record.get("bootstrap_owner") or record.get("userdata") != {
                    "root": str(exit_domain.root), "id": exit_domain.record["id"],
                    "identity": exit_domain.record["directories"][""]}):
                raise Error("force requires the original owned launch/domain; no arbitrary PID")
    elif expected_attempt is not None:
        raise Error("expected_attempt is only valid for cold_close_reconcile/cold_force_terminate")
    if operation == "cold_next_attempt":
        if not isinstance(expected_previous_attempt, str) or not re.fullmatch(r"ck3rt_[0-9a-f]{32}", expected_previous_attempt):
            raise Error("expected_previous_attempt must be the previously observed launch.desktop token")
        if record is not None and record.get("previous_attempt") == expected_previous_attempt:
            return {"status": "ALREADY_ALLOCATED", "launch": record, "runtime_verified": False}
        if record is None or record["desktop"] != expected_previous_attempt:
            raise Error("expected previous attempt is missing or stale; no new launch")
        if not _terminal(record):
            fresh = operate("cold_status", exe, path, checkpoint, api_factory)
            if (fresh.get("cleanup_errors") or fresh["status"] not in {"EXITED", "PROCESS_ABSENT"}):
                raise Error("previous attempt has no trustworthy exit or fresh absence; no new launch")
            record = fresh["launch"]
        if managed is not None and record.get('process_created') is True and (
                record.get('process_group_required') == 1 or record.get('owned_process_group') is not None):
            if not _settled_owned_group(record):
                raise Error('original owned process group is not settled; no successor creation')
        path = path.with_name(expected_previous_attempt + ".next.json")
    elif expected_previous_attempt is not None:
        raise Error("expected_previous_attempt is only valid for cold_next_attempt")
    if operation == "cold_start":
        if record is not None:
            raise Error("launch attempt already exists; use cold_status, never replay or replace it")
    if launching:
        native = getattr(preparation, 'native_world', None)
        if native is not None:
            history_path = origin
            while (history := _record(history_path, exe)) is not None:
                for key in ('initial_world', 'saved_entry', 'native_world'):
                    entry = history.get(key)
                    if entry is not None:
                        if type(entry) is not dict or type(entry.get('spec')) is not dict:
                            raise Error('historical entry is unreadable; preserve it without native conversion')
                        if entry['spec'].get('intent') == native['intent']:
                            raise Error('native-world intent was already consumed by an original launch; no conversion or replay')
                history_path = origin.with_name(history['desktop'] + '.next.json')
        if not Path(exe).is_file() or executable(str(Path(exe).resolve(strict=True))) != exe:
            raise Error("cold_start.exe must be an existing canonical file, not an alias")
        record = {"v": 1, "exe": exe, "desktop": "ck3rt_" + uuid.uuid4().hex,
                  "phase": "INTENT", "intent_at_utc": datetime.now(timezone.utc).isoformat(),
                  "process_created": None, "runtime_verified": False}
        if expected_previous_attempt is not None:
            record["previous_attempt"] = expected_previous_attempt
        # Exclusive creation arbitrates aliases; even an incomplete record blocks retry.
        with path.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(record, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
    elif operation not in {"cold_status", "cold_process_status", "cold_close_request", "cold_close_reconcile", "cold_force_terminate"}:
        raise Error("unsupported cold-start operation")
    elif record is None:
        return {"status": "NOT_STARTED", "runtime_verified": False}
    elif _terminal(record):
        cached = {"status": record["phase"], "launch": record, "runtime_verified": False,
                "exit_confirmed": record["phase"] == "EXITED", "terminal_cached": True,
                "normal_no_save_exit": normal_no_save_exit(record)}
        if "native_exit" in record:
            proof = record["native_exit"]
            cached.update(consumer="OWNED_GUI_SHORTCUT",
                          request_enqueued=isinstance(proof, dict) and proof.get("request_enqueued") is True)
        if "force_exit" in record:
            cached.update(force_exit=record["force_exit"], forced_exit=record["force_exit"].get("terminate_returned") is True)
        return cached
    elif (record["phase"] not in {"PROCESS_CREATED", "PROCESS_ABSENT"} or record.get("process_created") is not True
          or not all(key in record for key in ("pid", "tid", "created_filetime", "session"))
          or any(key in record for key in ("terminal", "error", "cleanup_pending", "cleanup_errors"))):
        return {"status": "UNKNOWN", "launch": record, "runtime_verified": False}
    if operation == "cold_close_request" and "tid" not in record:
        raise Error("normal close requires the recorded creation TID")

    result = {"status": "UNKNOWN", "launch": record, "runtime_verified": False,
              "consumer": "NOT_CHECKED", "descendants_confined": None}
    api = None
    cleanup_errors = []
    pending_absence = None
    cleanup_started = False

    def retain_exit():
        if isinstance(record.get("force_exit"), dict):
            record["force_exit"].update(phase="exit_observed", wait_signaled=True,
                                        observed_at_utc=datetime.now(timezone.utc).isoformat())
        terminal_record = {**record, "phase": "EXITED",
                           "terminal": {"kind": "verified_process_handle_signaled",
                                        "observed_at_utc": datetime.now(timezone.utc).isoformat()}}
        _save_launch(path, terminal_record, checkpoint)  # retain evidence before releasing the verified process handle
        record.update(terminal_record)
        result.update(status="EXITED", exit_confirmed=True)

    def complete_owned_exit():
        proof = record.get("native_exit", {})
        if proof.get("phase") == "observed_terminal":
            proof["phase"] = "complete"
            if not normal_no_save_exit({k: v for k, v in record.items() if k != "cleanup_pending"}):
                proof["phase"] = "incomplete"
            _save_launch(path, record, checkpoint)

    def work():
        nonlocal pending_absence
        session = api.session()
        if launching:
            record["session"] = session
            if association is not None:
                association.start(api, record)
            if managed is not None:
                managed.start(api, record)
            if association is not None or managed is not None:
                record['process_group_required'] = 1
            desktop = api.desktop(record["desktop"], True)
            record["phase"] = "CREATING"
            _save_launch(path, record, checkpoint)
            options = {"continue_game": True} if preparation is not None and getattr(preparation, "continue_game", True) else {}
            if "userdata" in record:
                options["userdata"] = record["userdata"]
                def record_environment(receipt):
                    candidate = {**record, 'child_environment': receipt}
                    if len(_record_bytes(candidate)) + 4096 > MAX_RECORD_BYTES:
                        raise Error('owned environment cannot fit launch recovery bound')
                    record['child_environment'] = receipt
                    _save_launch(path, record, checkpoint)
                options['record_environment'] = record_environment
            if preparation is not None and getattr(preparation, "native_world", None) is not None:
                options["native_world"] = record["native_world"]["spec"]
            if association is not None or managed is not None:
                options['held'] = True
                if len(_record_bytes(record)) + 4096 > MAX_RECORD_BYTES:
                    raise NotCreated('owned observation result cannot fit launch recovery bound')
            if association is not None and association.selected['v'] == 5:
                options['before_game_effect'] = lambda: association.precreate(
                    api,record,desktop,lambda: _save_launch(path,record,checkpoint))
                def observation_creation_guard():
                    if time.monotonic() >= association.creation_deadline:
                        raise Error('original observation creation deadline expired')
                options['creation_guard'] = observation_creation_guard
            if managed is not None:
                options['before_game_effect'] = lambda: managed.precreate(
                    api,record,desktop,lambda: _save_launch(path,record,checkpoint))
                options['creation_guard'] = managed.check
            created_process = api.create(exe, record["desktop"], desktop, **options)
            handle, pid, tid = created_process[:3]
            record.update(phase="PROCESS_CREATED_UNVERIFIED", process_created=True, pid=pid, tid=tid)
            _save_launch(path, record, checkpoint)
            image, created = api.identity(handle)
            if executable(image) != exe or type(created) is not int or not 0 < created < 2**64:
                raise Error("created process identity could not be verified")
            record.update(phase="PROCESS_CREATED", created_filetime=created)
            _save_launch(path, record, checkpoint)
            if association is not None or managed is not None:
                # Bind while the original primary thread is still suspended.
                # Its children remain in this exact job after the CLI creator returns.
                import owned_process_group
                guard = managed.check if managed is not None else lambda: association.check(api, desktop)
                owned_process_group.bind(api, handle, record,
                    lambda: _save_launch(path, record, checkpoint), guard)
            if association is not None:
                save = lambda: _save_launch(path, record, checkpoint)
                association.arm(api, handle, record, desktop, save)
                association.release(api, handle, created_process[3], record, desktop, save)
            if managed is not None:
                save = lambda: _save_launch(path, record, checkpoint)
                managed.arm(api, handle, record, desktop, save)
                managed.release(api, handle, created_process[3], record, desktop, save)
            result["status"] = "PROCESS_CREATED"
            return
        if session != record["session"]:
            raise Error("launch belongs to another Windows session")
        if record.get('owned_process_group') is not None:
            import owned_process_group
            if owned_process_group.host_owns(record) and not owned_process_group.root_running(record):
                # This is the original verified kernel object, retained before release.
                # Windows may no longer answer image-name queries after its exit.
                retain_exit()
                complete_owned_exit()
                return
        try:
            handle = (api.open_process(record["pid"], terminate=True) if operation == "cold_force_terminate"
                      else api.open_process(record["pid"]))
        except OSError as exc:
            if getattr(exc, "winerror", None) != 87:
                raise
            processes = api.processes()
            if any(pid == record["pid"] or ntpath.basename(name).casefold() == "ck3.exe" for pid, name in processes):
                raise Error("saved PID or a CK3 process is present; no absence recovery")
            pending_absence = {"kind": "native_missing_pid_no_ck3_snapshot",
                               "identity": {key: record[key] for key in ABSENCE_IDENTITY},
                               "observed_at_utc": datetime.now(timezone.utc).isoformat(),
                               "open_process_winerror": exc.winerror, "process_count": len(processes)}
            return
        created = api.creation_time(handle)
        if type(created) is not int or not 0 < created < 2**64:
            raise Error("process creation time is invalid; no rebinding or recovery")
        if created != record["created_filetime"]:
            if operation not in {"cold_status", "cold_process_status"}:
                raise Error("process creation time changed; no PID rebinding or close")
            processes = api.processes()
            if any(ntpath.basename(name).casefold() == "ck3.exe" for _, name in processes):
                raise Error("a CK3 process is present; no absence recovery")
            confirmed = api.creation_time(handle)
            if type(confirmed) is not int or confirmed != created:
                raise Error("process creation time changed during absence sampling; no recovery")
            pending_absence = {"kind": "native_different_instance_no_ck3_snapshot",
                               "identity": {key: record[key] for key in ABSENCE_IDENTITY},
                               "observed_at_utc": datetime.now(timezone.utc).isoformat(),
                               "observed_created_filetime": created, "process_count": len(processes)}
            return
        if record["phase"] == "PROCESS_ABSENT":
            raise Error("previously absent process identity is now present; no rebinding or recovery")
        if not api.running(handle):
            if operation == "cold_close_reconcile" and isinstance(record.get("native_exit"), dict):
                _identity(api, handle, record)
                proof = record["native_exit"]
                try:
                    if proof.get("reconciliation", {}).get("v") == 1:
                        proof["records"].extend(_exit_phases(exit_domain, proof, source=reconcile_context["source"]))
                    elif not _exit_catchup(exit_domain, proof, reconcile_context["source"],
                                          time.monotonic() + 30, path, record, checkpoint):
                        raise Error("terminal original suffix was not fully qualified")
                    _exit_next(proof)
                    proof.update(exit_code=api.exit_code(handle), after=_exit_files(exit_domain), phase="observed_terminal")
                except Exception as exc:
                    proof["terminal_capture_failure"] = str(exc)
            retain_exit()
            complete_owned_exit()
            return
        _identity(api, handle, record)
        if operation == "cold_force_terminate":
            if api.process_binding(handle) != (record["pid"], record["session"]):
                raise Error("held process PID/session differs; no force termination")
            if "force_exit" in record:
                result.update(status="UNKNOWN", error="force claim already exists and owner is still running; no duplicate termination")
                return
            proof = {"v": 1, "phase": "claimed", "identity": {key: record[key] for key in ABSENCE_IDENTITY},
                     "claimed_at_utc": datetime.now(timezone.utc).isoformat(), "exit_code_requested": 1,
                     "terminate_returned": False, "wait_signaled": False, "wait_ms": 30_000}
            # Reserve the force outcome without interpreting or replacing the old close proof.
            future = {**record, "force_exit": proof, "terminal": {
                "kind": "verified_process_handle_signaled", "observed_at_utc": proof["claimed_at_utc"]}}
            if len(_record_bytes(future)) + MAX_DIAGNOSTIC_BYTES > MAX_RECORD_BYTES:
                raise Error("owned force result cannot fit the existing launch record bound; no termination")
            record["force_exit"] = proof
            _save_launch(path, record, checkpoint)  # The single force claim must precede the OS call.
            deadline = time.monotonic() + 30
            try:
                api.terminate_process(handle)
                proof.update(terminate_returned=True, phase="returned")
            except Exception as exc:
                proof["call_error"] = f"{type(exc).__name__}: {exc}"[:256]
            try:
                running = api.running(handle, max(0, int((deadline-time.monotonic())*1000)))
            except Exception as exc:
                proof.update(phase="unknown", wait_error=f"{type(exc).__name__}: {exc}"[:256])
                result.update(status="UNKNOWN", error="force wait failed; preserve claim and read back this owner")
            else:
                if running:
                    proof["phase"] = "unknown"
                    result.update(status="UNKNOWN", error="force wait expired; preserve claim and read back this owner")
                else:
                    retain_exit()
            return
        desktop = api.desktop(record["desktop"], False)
        if operation == "cold_process_status":
            # Process readiness does not depend on a GUI window already existing.
            # This is not a window enumeration or a descendant-containment proof.
            api.non_input(desktop)
            _identity(api, handle, record)
            if not api.running(handle):
                retain_exit()
                return
            result.update(status="RUNNING", non_input_at_sample=True, exit_confirmed=False,
                          desktop_scope="RECORDED_CREATION_DESKTOP_ONLY",
                          thread_desktop_observation="NOT_REQUESTED", window_observation="NOT_REQUESTED")
            return
        if (operation == 'cold_close_request' and exit_domain is not None
                and exit_domain.record.get('native_exit', {}).get('version') in {5, 6}):
            if (record.get('owned_observation', {}).get('state', 'RELEASED') != 'RELEASED'
                    or record.get('managed_launch', {}).get('state', 'RELEASED') != 'RELEASED'):
                raise Error('held/uncertain execution cannot consume the application close request')
            _owned_close(api, handle, desktop, None, record, path, checkpoint, exit_domain)
            result.update(status='CLOSE_INCOMPLETE', consumer='OWNED_APPLICATION_QUIT')
            if not api.running(handle):
                retain_exit()
                complete_owned_exit()
            return
        windows = [hwnd for hwnd in api.desktop_windows(desktop)
                   if api.is_window(hwnd) and api.window_pid(hwnd) == record["pid"]]
        api.non_input(desktop)
        result.update(status="RUNNING", windows_on_desktop=[hex(hwnd) for hwnd in windows],
                      non_input_at_sample=True, exit_confirmed=False)
        if operation in {"cold_close_request", "cold_close_reconcile"}:
            if record.get('owned_observation', {}).get('state', 'RELEASED') != 'RELEASED':
                raise Error('held/uncertain execution is not a normal close target; preserve release claim')
            if record.get('managed_launch', {}).get('state', 'RELEASED') != 'RELEASED':
                raise Error('held/uncertain managed execution is not a normal close target; preserve release claim')
            expected_thread = _exit_window_thread(record) if 'native_exit' in record else None
            state_close = exit_domain is not None and exit_domain.record.get('native_exit',{}).get('version') in {3,4}
            owned_close = exit_domain is not None and exit_domain.record.get('native_exit',{}).get('version') in {2,3,4}
            def matches(hwnd):
                actual_thread = api.window_tid(hwnd)
                return (api.is_window(hwnd) and api.window_pid(hwnd) == record["pid"]
                        and type(actual_thread) is int and 0 < actual_thread < 2**32
                        and (expected_thread is None or actual_thread == expected_thread) and not api.owner(hwnd)
                        and (state_close or api.visible(hwnd) and api.enabled(hwnd)))

            candidates = [hwnd for hwnd in windows if matches(hwnd)]
            if owned_close:
                candidates,descriptions=_state_window_candidates(api,candidates)
                if descriptions:result['window_candidates']=descriptions
            if len(candidates) != 1:
                raise Error("normal close needs one identified application window of the bound process" if state_close else
                            "normal close requires exactly one visible enabled unowned bound-process window")
            hwnd = candidates[0]
            if expected_thread is None:
                expected_thread = api.window_tid(hwnd)
            if operation == "cold_close_reconcile" and hwnd != record.get("native_exit", {}).get("hwnd"):
                raise Error("reconciliation cannot substitute another original window")
            _identity(api, handle, record)
            current_candidates=[item for item in api.desktop_windows(desktop) if matches(item)]
            if owned_close:current_candidates,_=_state_window_candidates(api,current_candidates)
            if not api.running(handle) or current_candidates != [hwnd]:
                raise Error("window/process changed before normal close")
            api.non_input(desktop)
            if exit_domain is not None:
                if operation == "cold_close_reconcile":
                    _owned_reconcile(api, handle, desktop, hwnd, record, path, checkpoint, exit_domain, reconcile_context)
                else:
                    _owned_close(api, handle, desktop, hwnd, record, path, checkpoint, exit_domain)
                result.update(status="CLOSE_INCOMPLETE", consumer="OWNED_GUI_SHORTCUT")
                if not api.running(handle):
                    retain_exit()
                    complete_owned_exit()
            else:
                api.post_close(hwnd)
                result.update(status="CLOSE_REQUESTED", request_enqueued=True)
                if not api.running(handle, 30_000):
                    retain_exit()

    def on_worker():
        try:
            work()
        finally:
            try:
                api.restore_desktop()
            except Exception as exc:
                cleanup_errors.append(f"SetThreadDesktop restore: {type(exc).__name__}: {exc}")

    try:
        with ExitStack() as inputs:
            if launching and preparation is not None:
                inputs.enter_context(preparation.prepare(record, path))
            # A failed cleanup/completion checkpoint must leave a barrier before any native ownership.
            _save_launch(path, {**record, "cleanup_pending": True}, checkpoint)
            record["cleanup_pending"] = True
            cleanup_started = True
            api = (api_factory or Native)()
            with ThreadPoolExecutor(max_workers=1) as worker:
                worker.submit(on_worker).result()
    except Exception as exc:
        result.update(status="UNKNOWN", error=f"{type(exc).__name__}: {exc}")
        result.update(_reader_wait_ready_diagnostic(exc))
        if launching:
            if isinstance(exc, NotCreated) or record["phase"] == "INTENT":
                record.update(phase="FAILED_NO_PROCESS", process_created=False)
                result["status"] = "FAILED_NO_PROCESS"
            elif association is not None and record.get('phase') == 'PROCESS_CREATED':
                # Exact identity remains recoverable through normal status/force/finalize.
                record['owned_observation'].update(state='UNKNOWN', failure=result['error'][:512])
            elif managed is not None and record.get('phase') == 'PROCESS_CREATED':
                record['managed_launch'].update(state='UNKNOWN', failure=result['error'][:512])
            else:
                record["phase"] = "UNKNOWN"
            if record['phase'] != 'PROCESS_CREATED':
                record["error"] = result["error"]
    finally:
        # Desktop restoration was attempted on the worker before its completion; join alone is insufficient.
        errors = cleanup_errors
        if api is not None:
            try:
                errors = cleanup_errors + api.dispose()
            except Exception as exc:
                errors = cleanup_errors + [f"dispose: {type(exc).__name__}: {exc}"]
                result.update(status="UNKNOWN", error=errors[-1])
            if errors:
                result["cleanup_errors"] = errors
                record["cleanup_errors"] = errors
                if pending_absence is not None:
                    result.update(status="UNKNOWN", error="native cleanup is uncertain; absence is not retained")
        if cleanup_started and not errors:
            # Earlier unresolved attempts never reach this call; clear only its own marker.
            record.pop("cleanup_pending")
            if pending_absence is not None and "error" not in result:
                absent = {**record, "phase": "PROCESS_ABSENT", "absence": pending_absence}
                try:
                    _save_launch(path, absent, checkpoint)
                except Exception as exc:
                    result.update(status="UNKNOWN", error=f"cannot retain absence observation: {type(exc).__name__}: {exc}")
                else:
                    record.update(absent)
                    result.update(status="PROCESS_ABSENT", exit_confirmed=False)
        if launching or (cleanup_started and pending_absence is None) or errors:
            try:
                _save_launch(path, record, checkpoint)
            except Exception as exc:
                raise Error(f"UNKNOWN attempt outcome: cannot save receipt at {path}; preserve receipt, do not retry: {exc}") from exc
    if "native_exit" in record:
        result["normal_no_save_exit"] = normal_no_save_exit(record)
        result["consumer"] = "OWNED_GUI_SHORTCUT"
        proof = record["native_exit"]
        result["request_enqueued"] = isinstance(proof, dict) and proof.get("request_enqueued") is True
    if "force_exit" in record:
        result.update(force_exit=record["force_exit"], normal_no_save_exit=False,
                      forced_exit=record["force_exit"].get("terminate_returned") is True and result["status"] == "EXITED")
    if 'owned_observation' in record:
        result.update(execution_state=record['owned_observation']['state'],
                      creation_count=1 if record.get('process_created') is True else None,
                      hidden_acceptance=False)
    if 'managed_launch' in record:
        result.update(execution_state=record['managed_launch']['state'],
                      creation_count=1 if record.get('process_created') is True else None,
                      containment_policy=record['managed_launch']['policy'],
                      capture_coverage='NOT_REQUESTED')
    return result
