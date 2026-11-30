"""In-process monitor collection, with one OS-held automatic collector per monitor."""
import os
import threading
import time
from datetime import datetime, timezone

_LOCK = threading.RLock()
_CONTROLLERS = {}


def _key(store, monitor_id):
    return str(store.root.resolve()), monitor_id


def _lease(store, monitor_id):
    store.status(monitor_id)  # Validate a committed, retained monitor before deriving its path.
    path = store.root / monitor_id / 'automatic.lock'
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.fstat(fd).st_size == 0:
            os.write(fd, b'0')
        os.lseek(fd, 0, os.SEEK_SET)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _release(fd):
    # Closing the only owned descriptor releases its OS byte lock, including on host death.
    os.close(fd)


def status(store, monitor_id):
    with _LOCK:
        current = _CONTROLLERS.get(_key(store, monitor_id))
        if current is None:
            return {'mode': 'PULL_OR_OTHER_HOST', 'local_alive': False,
                    'other_host_liveness': 'NOT_CHECKED'}
        return {**dict(current['state']), 'mode': 'AUTOMATIC_IN_PROCESS',
                'local_alive': current['thread'].is_alive(), 'pid': os.getpid()}


def _poll_delay(source_status):
    # Pending bytes alone can be a single line waiting for its newline.
    backlog = any(status.get('truncated') or
                  (status.get('status') == 'OVERSIZED_LINE_SKIPPED' and status.get('pending_bytes', 0) > 0)
                  for status in source_status.values())
    return .01 if backlog else .25


def start(store, monitor_id):
    from runtime_monitor import Busy
    if store.status(monitor_id)['phase'] != 'ACTIVE':
        return status(store, monitor_id)
    key = _key(store, monitor_id)
    with _LOCK:
        previous = _CONTROLLERS.get(key)
        if previous and previous['thread'].is_alive():
            return status(store, monitor_id)
        if previous and previous['state'].get('lease_closed') is not True:
            raise ValueError('original automatic collector has unresolved descriptor custody')
        try:
            fd = _lease(store, monitor_id)
        except OSError:
            return {'mode': 'AUTOMATIC_COLLECTOR_HELD_ELSEWHERE', 'local_alive': False,
                    'other_host_liveness': 'OS_LEASE_HELD_OR_UNAVAILABLE'}
        try:
            still_active = store.status(monitor_id)['phase'] == 'ACTIVE'
        except BaseException:
            _release(fd)
            raise
        if not still_active:
            _release(fd)
            return status(store, monitor_id)
        done = threading.Event()
        state = {'started_at_utc': datetime.now(timezone.utc).isoformat(),
                 'lease_closed': False, 'error': None}

        def run():
            try:
                while not done.is_set():
                    delay = .25
                    try:
                        result = store.collect(monitor_id)
                        state.update(last_pump_at_utc=datetime.now(timezone.utc).isoformat(),
                                     high_water=result['high_water'])
                        if result['phase'] != 'ACTIVE':
                            return
                        delay = _poll_delay(result['source_status'])
                    except Busy:
                        pass  # Another bounded collection owns the store; no copied cursor is used.
                    if done.wait(delay):
                        return
            except BaseException as error:
                state['error'] = repr(error)
            finally:
                try:
                    _release(fd)
                    state['lease_closed'] = True
                except BaseException as error:
                    state['close_error'] = repr(error)
                done.set()

        thread = threading.Thread(target=run, name='ck3rt-monitor-' + monitor_id, daemon=True)
        _CONTROLLERS[key] = {'thread': thread, 'done': done, 'state': state}
        try:
            thread.start()
        except BaseException:
            _CONTROLLERS.pop(key, None)
            _release(fd)
            raise
        return status(store, monitor_id)


def stop(store, monitor_id, *, drain_seconds=8):
    from runtime_monitor import Busy
    end = time.monotonic() + drain_seconds
    with _LOCK:
        current = _CONTROLLERS.get(_key(store, monitor_id))
        if current:
            current['done'].set()
    if current:
        current['thread'].join(timeout=max(0, min(2, end - time.monotonic())))
    while True:
        try:
            result = store.stop(monitor_id, drain_seconds=max(0, min(30, end - time.monotonic())))
            break
        except Busy:
            if time.monotonic() >= end:
                raise ValueError('original monitor stop window spent waiting for its collector')
            time.sleep(.025)
    released = False
    while True:
        try:
            fd = _lease(store, monitor_id)
        except OSError:
            if time.monotonic() >= end:
                break
            time.sleep(.025)
        else:
            _release(fd)
            released = True
            break
    return dict(result, collector=status(store, monitor_id), collector_released=released)
