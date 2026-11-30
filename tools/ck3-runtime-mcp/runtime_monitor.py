"""Durable diagnostic log history; no transport, actor or Game authority.

Store paths and source paths are supplied by the trusted CLI integration. A store
has one OS-released writer lock. Readers use only the atomic committed head and
immutable numbered segments; a published segment is recovered before any later
writer advances the source cursor. No accepted history is automatically removed.
"""
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import time
import uuid

from observation import _generation, _record_extent, poll_logs, seed_cursor


MAX_SOURCES = 8
RECORDS_PER_SOURCE = 50
BYTES_PER_SOURCE = 256 * 1024
MAX_HEAD_BYTES = 128 * 1024
MAX_SEGMENT_BYTES = 16 * 1024 * 1024
MAX_READ_RECORDS = 200
MAX_PASSIVE_STATE_BYTES = 8192
RETENTION = 'keep_all_until_explicit_retirement'


class Error(ValueError):
    """Invalid monitor input or evidence that cannot safely be advanced."""


class Busy(Error):
    """Another collector holds the OS lock; retained reads remain available."""


def _now():
    return datetime.now(timezone.utc)


def _bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':'), allow_nan=False).encode('utf-8')


def _digest(value):
    return hashlib.sha256(_bytes(value)).hexdigest()


def _atomic(path, data):
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temporary.open('xb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _json(path, maximum=MAX_HEAD_BYTES):
    try:
        with path.open('rb') as stream:
            raw = stream.read(maximum + 1)
        if len(raw) > maximum:
            raise Error('monitor metadata exceeds its bounded format')
        return json.loads(raw)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise Error(f'cannot read committed monitor metadata: {exc}') from exc


def _matching_extent(extent, cursor):
    if (isinstance(extent, dict) and cursor.get('generation') is not None
            and extent.get('generation') == cursor['generation']
            and type(extent.get('end_offset')) is int and extent['end_offset'] >= cursor['offset']
            and isinstance(extent.get('sampled_at_utc'), str)):
        return extent
    return None


def _retained_extent(previous, observations, cursor):
    previous = _matching_extent(previous, cursor)
    current = _matching_extent(observations[-1] if observations else None, cursor)
    if previous is not None and (current is None or current['end_offset'] == previous['end_offset']):
        return previous
    return current


def _previous_extent(cursor, sample):
    status = 'UNKNOWN' if cursor.get('generation') is not None else 'NO_PREVIOUS_GENERATION'
    result = {'status': status, 'committed_offset': cursor['offset'], 'observed_unread_bytes': None}
    sample = _matching_extent(sample, cursor)
    if sample is not None:
        unread = sample['end_offset'] - cursor['offset']
        result.update(status='UNREAD_OBSERVED' if unread else 'NO_UNREAD_OBSERVED',
                      observed_unread_bytes=unread, sampled_end_offset=sample['end_offset'],
                      sampled_at_utc=sample['sampled_at_utc'])
    return result


class Store:
    def __init__(self, root: Path):
        self.root = Path(root).absolute()

    @contextmanager
    def _lock(self):
        self.root.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(self.root / 'collector.lock', os.O_RDWR | os.O_CREAT, 0o600)
        locked = False
        try:
            if os.fstat(descriptor).st_size == 0:
                os.write(descriptor, b'\0')
            os.lseek(descriptor, 0, os.SEEK_SET)
            try:
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError as exc:
                if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise Busy('monitor collector busy; retained history remains readable') from exc
                raise
            yield
        finally:
            if locked:
                os.lseek(descriptor, 0, os.SEEK_SET)
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def _directory(self, monitor_id):
        if not isinstance(monitor_id, str) or not re.fullmatch(r'[0-9a-f]{32}', monitor_id):
            raise Error('invalid monitor_id')
        return self.root / monitor_id

    def _head(self, monitor_id):
        head = _json(self._directory(monitor_id) / 'head.json')
        if (head.get('version') != 1 or head.get('monitor_id') != monitor_id
                or head.get('phase') not in {'ACTIVE', 'DRAINING', 'STOPPED'}
                or type(head.get('high_water')) is not int or head['high_water'] < 0
                or type(head.get('segment_count')) is not int or head['segment_count'] < 0):
            raise Error('invalid committed monitor head')
        return head

    def _write_head(self, head):
        data = _bytes(head)
        if len(data) > MAX_HEAD_BYTES:
            raise Error('monitor head exceeds its bounded format')
        _atomic(self._directory(head['monitor_id']) / 'head.json', data)

    def _segment_path(self, monitor_id, index):
        return self._directory(monitor_id) / f'{index:020d}.segment'

    def _segment_header(self, monitor_id, index):
        path = self._segment_path(monitor_id, index)
        try:
            with path.open('rb') as stream:
                line = stream.readline(1024)
            header = json.loads(line)
            if (not line.endswith(b'\n') or header.get('index') != index
                    or type(header.get('first')) is not int or header['first'] < 1
                    or type(header.get('last')) is not int or header['last'] < header['first']
                    or not 0 < header.get('payload_bytes', 0) <= MAX_SEGMENT_BYTES):
                raise Error('invalid immutable monitor segment header')
            return header
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError) as exc:
            raise Error(f'cannot read immutable monitor segment: {exc}') from exc

    def _segment(self, monitor_id, index):
        header = self._segment_header(monitor_id, index)
        with self._segment_path(monitor_id, index).open('rb') as stream:
            stream.readline(1024)
            payload = stream.read(MAX_SEGMENT_BYTES + 1)
        if (len(payload) != header['payload_bytes']
                or hashlib.sha256(payload).hexdigest() != header['sha256']):
            raise Error('immutable monitor segment bytes changed or are incomplete')
        value = json.loads(payload)
        rows = value['records']
        if (len(rows) != header['last'] - header['first'] + 1
                or any(row['sequence'] != header['first'] + i for i, row in enumerate(rows))):
            raise Error('immutable monitor sequence is not contiguous')
        return header, value

    def _recover(self, head):
        index = head['segment_count'] + 1
        if not self._segment_path(head['monitor_id'], index).exists():
            return head
        header, value = self._segment(head['monitor_id'], index)
        successor = value['head']
        if (value['previous_head_sha256'] != _digest(head)
                or header['first'] != head['high_water'] + 1
                or successor['monitor_id'] != head['monitor_id']
                or successor['segment_count'] != index
                or successor['high_water'] != header['last']):
            raise Error('published segment does not extend this original committed head')
        self._write_head(successor)
        return successor

    def _commit(self, previous, head, rows):
        if rows:
            index = previous['segment_count'] + 1
            for i, row in enumerate(rows, previous['high_water'] + 1):
                row['sequence'] = i
                if (row.get('source') == 'debug' and isinstance(row.get('telemetry'), dict)
                        and row['telemetry'].get('kind') == 'monitor_state'):
                    # This is retained evidence, never actor authority. An oversized
                    # latest sample invalidates the cache rather than exposing an
                    # older sample as current; the complete row remains in history.
                    head['latest_passive_state'] = (deepcopy(row)
                        if len(_bytes(row)) <= MAX_PASSIVE_STATE_BYTES else None)
            head['segment_count'] = index
            head['high_water'] = rows[-1]['sequence']
            payload = _bytes({'previous_head_sha256': _digest(previous),
                              'head': head, 'records': rows})
            if len(payload) > MAX_SEGMENT_BYTES or len(_bytes(head)) > MAX_HEAD_BYTES:
                raise Error('bounded monitor batch exceeds durable format')
            header = {'index': index, 'first': rows[0]['sequence'], 'last': rows[-1]['sequence'],
                      'payload_bytes': len(payload), 'sha256': hashlib.sha256(payload).hexdigest()}
            path = self._segment_path(head['monitor_id'], index)
            temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
            try:
                with temporary.open('xb') as stream:
                    stream.write(_bytes(header) + b'\n' + payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                if path.exists():
                    raise Error('refusing to replace an already published monitor segment')
                os.rename(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
        self._write_head(head)

    def _view(self, head):
        keys = ('monitor_id', 'phase', 'binding', 'sources', 'start', 'started_at_utc',
                'high_water', 'source_status', 'last_collected_at_utc',
                'stop_started_at_utc', 'stop_deadline_utc', 'stopped_at_utc',
                'stop_completion_basis', 'final_tail_complete', 'remaining_sources',
                'initial_source_cursor', 'latest_passive_state')
        value = {key: deepcopy(head.get(key)) for key in keys}
        value.update(retained_from=1, retention_policy=RETENTION,
                     collector_health='NOT_CHECKED', authority='diagnostic_only',
                     source_cursor=deepcopy(head['cursor']['sources']),
                     final_tail_scope='CURRENT_SELECTED_GENERATIONS')
        return value

    def start(self, binding: dict, sources: dict[str, Path], *, start='now') -> dict:
        if start not in {'now', 'beginning'}:
            raise Error('start must be now or beginning')
        if (not isinstance(binding, dict)
                or any(not binding.get(key) for key in ('profile_id', 'run_id', 'branch_id', 'observation_id'))
                or type(binding.get('epoch')) is not int):
            raise Error('original profile/run/branch/observation/epoch binding is required')
        binding = json.loads(_bytes(binding))
        if len(_bytes(binding)) > 16384 or not 1 <= len(sources) <= MAX_SOURCES:
            raise Error('monitor binding or source count exceeds bounds')
        if any(not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', name)
               or not isinstance(path, Path) for name, path in sources.items()):
            raise Error('sources must be named trusted Path objects')
        paths = {name: str(path.resolve()) for name, path in sorted(sources.items())}
        with self._lock():
            active_path = self.root / 'active.json'
            if active_path.exists():
                active = _json(active_path)
                if not (self._directory(active['monitor_id']) / 'head.json').exists():
                    self._write_head(active['initial_head'])
                current = self._recover(self._head(active['monitor_id']))
                if current['phase'] != 'STOPPED':
                    if current['binding'] != binding or current['sources'] != paths:
                        raise Error('active monitor belongs to a different binding/source set')
                    return self._view(current)
            monitor_id = uuid.uuid4().hex
            samples = {}
            cursor = seed_cursor(binding['run_id'], binding['branch_id'],
                                 {name: Path(path) for name, path in paths.items()},
                                 epoch=binding['epoch'], at_end=start == 'now', _source_extents=samples)
            source_status = {name: {'status': 'NOT_COLLECTED'} for name in paths}
            for name, observations in samples.items():
                source_status[name]['observed_extent'] = observations[-1]
            head = {'version': 1, 'monitor_id': monitor_id, 'phase': 'ACTIVE', 'binding': binding,
                    'sources': paths, 'start': start, 'started_at_utc': _now().isoformat(),
                    'cursor': cursor, 'initial_source_cursor': deepcopy(cursor['sources']),
                     'source_status': source_status,
                    'oversized': {},
                    'high_water': 0, 'segment_count': 0, 'final_tail_complete': None}
            if len(_bytes(head)) > MAX_HEAD_BYTES:
                raise Error('initial monitor head exceeds bounds')
            self._directory(monitor_id).mkdir()
            # Persist the original seed before publication; start can finish a crashed
            # initial head write without reseeding past newly appended log bytes.
            _atomic(active_path, _bytes({'monitor_id': monitor_id, 'initial_head': head}))
            self._write_head(head)
            _atomic(active_path, _bytes({'monitor_id': monitor_id}))
            return self._view(head)

    def _boundary(self, name, old, reason, **details):
        return {'record_type': 'source_boundary', 'source': name,
                'source_generation': old.get('generation'), 'byte_offset': old['offset'],
                'observed_at_utc': _now().isoformat(), 'file_mtime_utc': None,
                'raw': None, 'telemetry': None, 'encoding_error': False,
                'reason': reason, 'details': details}

    def _follow(self, head, name, old, reason, previous_sample):
        binding = head['binding']
        path = Path(head['sources'][name])
        samples = {}
        new = seed_cursor(binding['run_id'], binding['branch_id'], {name: path},
                          epoch=binding['epoch'], at_end=False, _source_extents=samples)['sources'][name]
        head['cursor']['sources'][name] = new
        head['oversized'].pop(name, None)
        status = {'status': 'MISSING' if new['generation'] is None else 'FOLLOW_PENDING', 'boundary': reason}
        if name in samples:
            status['observed_extent'] = samples[name][-1]
        boundary = self._boundary(name, old, reason, next_generation=new['generation'],
                                  next_byte_offset=new['offset'], monitor_only_rebind=True,
                                  previous_extent=_previous_extent(old, previous_sample))
        return status, boundary

    def _unread_truncation(self, name, cursor, previous, observations):
        previous = _matching_extent(previous, cursor)
        if previous is None or not observations:
            return None
        smallest = min(observations, key=lambda sample: sample['end_offset'])
        new = _matching_extent(smallest, cursor)
        if new is None or new['end_offset'] >= previous['end_offset']:
            return None
        start, end = new['end_offset'], previous['end_offset']
        return self._boundary(name, cursor, 'UNREAD_TAIL_TRUNCATED',
                              previous_extent=_previous_extent(cursor, previous),
                              new_extent=new, removed_from_offset=start, removed_to_offset=end,
                              observed_removed_bytes=end - start)

    def _oversized(self, head, name, old, samples):
        path = Path(head['sources'][name])
        before = path.stat()
        prefix = bytes.fromhex(old.get('prefix', ''))
        with path.open('rb') as stream:
            opened = os.fstat(stream.fileno())
            if (_generation(before) != old['generation']
                    or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)
                    or before.st_size < old['offset'] or stream.read(len(prefix)) != prefix):
                return None
            _record_extent(samples, name, before)
            stream.seek(old['offset'])
            chunk = stream.read(BYTES_PER_SOURCE)
        after = path.stat()
        if _generation(after) != old['generation'] or after.st_size < before.st_size:
            return None
        if after.st_size != before.st_size:
            _record_extent(samples, name, after)
        newline = chunk.find(b'\n')
        count = newline + 1 if newline >= 0 else len(chunk)
        updated = dict(old, offset=old['offset'] + count, blocked=False, skip_fragment=False)
        head['cursor']['sources'][name] = updated
        head['oversized'][name] = newline < 0
        status = {'status': 'OVERSIZED_LINE_SKIPPED' if count else 'WAITING_OVERSIZED_SUFFIX',
                  'pending_bytes': max(0, after.st_size - updated['offset']),
                  'line_complete': newline >= 0}
        rows = [self._boundary(name, old, 'LINE_EXCEEDS_BUDGET',
                              skipped_from=old['offset'], skipped_to=updated['offset'],
                              line_complete=newline >= 0)] if count else []
        return status, rows

    def _acquire(self, head):
        rows = []
        binding = head['binding']
        for name, raw_path in head['sources'].items():
            path = Path(raw_path)
            old = deepcopy(head['cursor']['sources'][name])
            prior_status = head['source_status'].get(name, {})
            samples = {}
            source_rows = []
            follow_reason = None
            try:
                if head['oversized'].get(name):
                    skipped = self._oversized(head, name, old, samples)
                    if skipped is None:
                        follow_reason = 'GENERATION_CHANGED'
                    else:
                        status, source_rows = skipped
                else:
                    cursor = {**head['cursor'], 'sources': {name: old}}
                    poll = poll_logs(binding['run_id'], binding['branch_id'], {name: path}, cursor,
                                     max_records=RECORDS_PER_SOURCE,
                                     max_bytes_per_source=BYTES_PER_SOURCE, _source_extents=samples)
                    status = deepcopy(poll['source_status'][name])
                    reason = status['status']
                    if reason == 'LINE_EXCEEDS_BUDGET':
                        skipped = self._oversized(head, name, old, samples)
                        if skipped is None:
                            follow_reason = 'GENERATION_CHANGED_DURING_READ'
                        else:
                            status, source_rows = skipped
                    elif poll['gap']:
                        follow_reason = reason
                    else:
                        current = poll['next_cursor']['sources'][name]
                        head['cursor']['sources'][name] = current
                        if old.get('skip_fragment') and not current.get('skip_fragment'):
                            source_rows.append(self._boundary(name, old, 'START_AT_END_FRAGMENT_SKIPPED',
                                        next_byte_offset=(poll['records'][0]['byte_offset'] if poll['records']
                                                          else current['offset'])))
                        source_rows.extend(dict(row, record_type='line', source_generation=old['generation'])
                                           for row in poll['records'])
                        if reason == 'MISSING' and prior_status.get('status') != 'MISSING':
                            source_rows.append(self._boundary(name, old, 'SOURCE_MISSING'))
                        if name in samples:
                            status['pending_bytes'] = samples[name][-1]['end_offset'] - current['offset']
                        status['truncated'] = poll['truncated']
            except FileNotFoundError:
                follow_reason = 'SOURCE_DISAPPEARED'
            except (OSError, ValueError) as exc:
                status = {'status': 'SOURCE_ERROR', 'error': str(exc)}

            current = head['cursor']['sources'][name]
            previous = prior_status.get('observed_extent')
            observations = samples.get(name, ())
            truncated = self._unread_truncation(name, old, previous, observations)
            if truncated is not None:
                source_rows.insert(0, truncated)
            extent = _retained_extent(previous, observations, current)
            if follow_reason is not None:
                try:
                    status, boundary = self._follow(head, name, current, follow_reason, extent)
                except (OSError, ValueError) as exc:
                    status = {'status': 'SOURCE_ERROR', 'error': str(exc)}
                else:
                    source_rows.append(boundary)
                    extent = None  # _follow supplied the newly selected generation's sample.
            if extent is not None:
                status['observed_extent'] = extent
            if status['status'] == 'SOURCE_ERROR':
                if status != prior_status:
                    source_rows.append(self._boundary(name, current, 'SOURCE_ERROR', error=status['error']))
            head['source_status'][name] = status
            rows.extend(source_rows)
        return rows

    def _remaining(self, head):
        return {name: deepcopy(status) for name, status in head['source_status'].items()
                if status.get('status') not in {'CURRENT', 'INVALID_UTF8'}
                or status.get('pending_bytes', 0) or head['oversized'].get(name)}

    def collect(self, monitor_id) -> dict:
        with self._lock():
            previous = self._recover(self._head(monitor_id))
            if previous['phase'] == 'STOPPED':
                return dict(self._view(previous), records=[], accepted=0)
            head = deepcopy(previous)
            rows = self._acquire(head)
            observed = _now()
            if head['phase'] == 'DRAINING':
                remaining = self._remaining(head)
                if not remaining or observed >= datetime.fromisoformat(head['stop_deadline_utc']):
                    head.update(phase='STOPPED', stopped_at_utc=observed.isoformat(),
                                final_tail_complete=not remaining, remaining_sources=remaining,
                                stop_completion_basis='sources_caught_up' if not remaining
                                else 'original_utc_deadline')
            # The head timestamps a durable collection. Idle observations do not
            # replace the file or change the predecessor digest for crash recovery.
            if rows or head != previous:
                head['last_collected_at_utc'] = observed.isoformat()
                self._commit(previous, head, rows)
            return dict(self._view(head), records=deepcopy(rows), accepted=len(rows),
                        polled_at_utc=observed.isoformat())

    def status(self, monitor_id) -> dict:
        return self._view(self._head(monitor_id))

    def current_status(self):
        """Read the selected committed monitor without acquiring or repairing it."""
        path = self.root / 'active.json'
        if not path.is_file():
            return None
        return self.status(_json(path)['monitor_id'])

    def read(self, monitor_id, *, after=0, limit=100) -> dict:
        head = self._head(monitor_id)
        if type(after) is not int or not 0 <= after <= head['high_water']:
            raise Error('after must be an accepted sequence, not a future cursor')
        if type(limit) is not int or not 1 <= limit <= MAX_READ_RECORDS:
            raise Error(f'limit must be between 1 and {MAX_READ_RECORDS}')
        low, high = 1, head['segment_count'] + 1
        while low < high:
            middle = (low + high) // 2
            if self._segment_header(monitor_id, middle)['last'] <= after:
                low = middle + 1
            else:
                high = middle
        rows = []
        index = low
        while index <= head['segment_count'] and len(rows) < limit:
            _, segment = self._segment(monitor_id, index)
            rows.extend(row for row in segment['records'] if row['sequence'] > after)
            rows = rows[:limit]
            index += 1
        next_after = rows[-1]['sequence'] if rows else after
        return dict(self._view(head), records=rows, next_after=next_after,
                    has_more=next_after < head['high_water'])

    def stop(self, monitor_id, *, drain_seconds=8) -> dict:
        if type(drain_seconds) not in {int, float} or not 0 <= drain_seconds <= 30:
            raise Error('drain_seconds must be within 0..30')
        with self._lock():
            head = self._recover(self._head(monitor_id))
            if head['phase'] == 'STOPPED':
                return self._view(head)
            if head['phase'] == 'ACTIVE':
                now = _now()
                head.update(phase='DRAINING', stop_started_at_utc=now.isoformat(),
                            stop_deadline_utc=(now + timedelta(seconds=drain_seconds)).isoformat())
                self._write_head(head)
            remaining = max(0, (datetime.fromisoformat(head['stop_deadline_utc']) - _now()).total_seconds())
        monotonic_end = time.monotonic() + min(30.0, remaining)
        while True:
            result = self.collect(monitor_id)
            if result['phase'] == 'STOPPED':
                result.pop('records', None)
                result.pop('accepted', None)
                result.pop('polled_at_utc', None)
                return result
            if time.monotonic() >= monotonic_end:
                # Wall-clock rollback cannot make this call unbounded. Preserve the
                # original recorded deadline and report an incomplete final cut.
                with self._lock():
                    head = self._recover(self._head(monitor_id))
                    if head['phase'] != 'STOPPED':
                        remaining = self._remaining(head)
                        head.update(phase='STOPPED', stopped_at_utc=_now().isoformat(),
                                    final_tail_complete=not remaining, remaining_sources=remaining,
                                    stop_completion_basis='bounded_monotonic_wait')
                        self._write_head(head)
                    return self._view(head)
            if result['accepted'] and any(status.get('pending_bytes', 0) > 0
                                          for status in result['source_status'].values()):
                continue  # Drain known backlog within the same original deadline.
            time.sleep(min(0.05, max(0, monotonic_end - time.monotonic())))
