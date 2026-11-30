"""Pure settled-history occupancy check, never workflow or business acceptance.

False means the original workflow must handle recovery/refusal. True only allows
an unrelated operation to proceed to its OWN admission and shared-slot guards;
it never clears pending/UNKNOWN transport ownership or authorizes replay.
"""
from dataclasses import asdict, is_dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import json
import re

from observation import _integer, _telemetry, action_poll_scope
from transport import matches_request_event, mod_test_rejection_phase


VERSIONS = {'invite_knights': {1}, 'mod_script_test': {2, 7}, 'engine_clock': {3, 6},
            'native_save_guard': {4}, 'native_checkpoint': {5, 8}}
STAGES = ('before', 'actor', 'decision', 'after')
BINDING = ('run_id', 'branch_id', 'observation_id', 'epoch')
REQUEST = BINDING + ('request_id', 'action', 'actor', 'operation', 'channel', 'submitted_at_utc')
MAX_HISTORY_BYTES = 2_000_000  # Existing durable profile-state envelope, not a new record-count gate.


def _require(value):
    if not value:
        raise ValueError('unsettled or inconsistent historical workflow')


def _utc(value):
    result = datetime.fromisoformat(value)
    _require(result.tzinfo is not None)
    return result


def _poll(poll, request, generation, *, allow_partial=False):
    _require(isinstance(poll, dict)
             and all(poll.get(key) == request[key] for key in ('run_id', 'branch_id', 'epoch'))
             and poll.get('gap') is False
             and (poll.get('truncated') is False or allow_partial and poll.get('truncated') is True)
             and poll.get('live_eligible') is True)
    cursor = poll['next_cursor']
    debug = cursor['sources']['debug']
    _require(cursor.get('historical') is False and debug.get('blocked') is False
             and debug.get('generation') == generation
             and type(debug.get('offset')) is int and debug['offset'] >= 0
             and all(cursor.get(key) == request[key] for key in ('run_id', 'branch_id', 'epoch')))
    return debug


def _row(poll, request, generation, source_line, *, allow_partial=False):
    debug = _poll(poll, request, generation, allow_partial=allow_partial)
    _require(isinstance(poll.get('records'), list) and len(poll['records']) == 1)
    submitted = _utc(request['submitted_at_utc'])
    matches = []
    for row in poll['records']:
        if row.get('raw', '').rstrip('\r\n') != source_line:
            continue
        event = _telemetry(row['raw'])
        offset = row['byte_offset']
        _require(row.get('source') == 'debug' and not row.get('encoding_error')
                 and row.get('generation', generation) == generation
                 and type(offset) is int and offset >= 0
                 and offset + len(row['raw'].encode('utf-8')) + 1 <= debug['offset']
                 and isinstance(event, dict) and event == row.get('telemetry')
                 and event['fields'].get('v') == '1'
                 and _integer(event['fields']['epoch']) == request['epoch']
                 and _integer(event['fields']['req']) == request['request_id']
                 and submitted <= _utc(row['file_mtime_utc']) <= _utc(row['observed_at_utc'])
                 <= submitted + timedelta(seconds=30))
        matches.append((row, event))
    _require(len(matches) == 1)
    return matches[0]


def _terminal(key, saved, result, request, stage):
    _require(isinstance(result, dict) and result.get('phase') in {'complete', 'rejected'}
             and all(name in result for name in REQUEST if name != 'actor')
             and all(result.get(name) == request.get(name) for name in REQUEST)
             and not result.get('unconfirmed_evidence')
             and isinstance(result.get('source_line'), str) and result['source_line'])
    partial = key == 'native_checkpoint' and saved['v'] == 8
    row, event = _row(result['terminal_evidence'], request, saved['generation'], result['source_line'],
                      allow_partial=partial)
    _require(action_poll_scope(result['terminal_evidence']) == saved.get('action_source_scope'))
    if request['action'] == 4:
        # Wire association does not reload/revalidate a historic business catalog
        # against today's supported assertions or operation implementation.
        payload, fields = request['mod_test'], event['fields']
        _require(stage == 'decision' and key == 'mod_script_test'
                 and result.get('mod_test') == payload == saved.get('mod_test')
                 and len(result['terminal_evidence']['records']) == 1
                 and _integer(fields.get('action')) == 4
                 and (_integer(fields.get('actor_hi')), _integer(fields.get('actor_lo')))
                 == divmod(request['actor']['id'], 65536)
                 and _integer(fields.get('dispatch')) == payload['dispatch_id']
                 and _integer(fields.get('test')) == payload['definition']['entry_code']
                 and fields.get('effect') == payload['definition']['effect']
                 and {name for name in fields if name.startswith('p_')}
                 == {'p_' + name for name in payload['arguments']})
        if result.get('preentry_terminal') is True:
            from runtime_debug import preentry_result
            _require(saved['v'] == 7 and result.get('preentry_policy') == request.get('preentry_policy'))
            proof = preentry_result(saved['samples']['decision'], request=request, terminal=result)
            _require(proof.get('preentry_terminal_verified') is True)
        else:
            for name, value in payload['arguments'].items():
                _require(type(value) in {int, float, bool})
                expected = Decimal(str(int(value) if type(value) is bool else value))
                actual = Decimal(fields['p_' + name])
                _require(expected.is_finite() and actual.is_finite() and actual == expected)
        if result['phase'] == 'complete':
            _require(event['kind'] == 'complete' and fields.get('status') == 'mod_test_invoked'
                     and fields.get('entry_invoked') == '1'
                     and result.get('execution_status') == 'mod_test_invoked')
        else:
            _require(event['kind'] == 'reject'
                     and mod_test_rejection_phase({'kind': event['kind'], **fields}) == 'rejected'
                     and result.get('execution_status') == 'rejected')
    elif request['channel'] == 'run_file':
        expected = ('rejected' if result['phase'] == 'rejected' else
                    'transport_probe_complete' if stage in {'before', 'after'} else
                    'actor_scope_matched' if stage == 'actor' else
                    'mod_test_invoked' if key == 'mod_script_test' else 'entry_invoked')
        _require(event['kind'] == ('reject' if result['phase'] == 'rejected' else 'complete')
                 and matches_request_event(request, {'kind': event['kind'], **event['fields']})
                 and result.get('execution_status') == expected)
    else:
        # Verify retained callback/terminal association, not current domain files,
        # modal eligibility, full native recipe success, or a business comparison.
        _require(stage == 'decision' and request.get('gui_generation') == saved['generation'])
        fields = event['fields']
        if key == 'engine_clock':
            _require(event['kind'] == 'gui_result'
                     and _integer(fields['op']) == {'pause_to': 1, 'advance_days': 2}[request['operation']])
            if result['phase'] == 'rejected':
                from clock_and_saves import modal_clock_refusal
                _require(result.get('execution_status') == 'gui_blocked' and modal_clock_refusal(request, fields)
                         and result.get('gui_modal_block') is True and result.get('reason') == fields['reason']
                         and result.get('paused_by_event') is True and result.get('game_date') == fields['date'])
            else:
                _require(result.get('execution_status') == 'gui_completed' and 'reason' not in fields)
        elif key == 'native_save_guard':
            _require(result['phase'] == 'complete' and event['kind'] == 'native_guard'
                     and result.get('execution_status') == 'native_guards_measured')
        else:
            _require(result['phase'] == 'complete' and key == 'native_checkpoint'
                     and result.get('execution_status') == 'checkpoint_completed')
            operation = request['operation']
            native = request.get('checkpoint_context', {}).get('recipe') in {
                'native-default-local-v1', 'runtime-owned-native-v2'}
            expected_op = {'owned_save': 3, 'owned_mark_b': 4, 'owned_load': 5}[operation] + (3 if native else 0)
            marker = 2 if operation == 'owned_mark_b' else 1
            _require(event['kind'] == ('load_witness' if operation == 'owned_load' else 'checkpoint')
                     and _integer(fields['marker']) == marker
                     and result.get('marker') == marker)
            if operation == 'owned_load':
                context = request['checkpoint_context']
                original_save = context['save_request']
                _require(result.get('checkpoint_context') == context
                         and type(original_save['request_id']) is int and 0 < original_save['request_id'] < 2**31
                         and _integer(fields['saved_req']) == original_save['request_id'] and fields.get('arms') == '0')
                if context.get('recipe') == 'runtime-owned-native-v2':
                    _require(_integer(fields['saved_epoch']) == original_save['epoch'])
            else:
                _require(_integer(fields['op']) == expected_op)
            frames = result['checkpoint_frames']
            _require(isinstance(frames, list) and frames)
            terminal_seen = False
            for frame in frames:
                _, parsed = _row(frame['poll'], request, saved['generation'], frame['source_line'],
                                  allow_partial=partial)
                _require(action_poll_scope(frame['poll']) == saved.get('action_source_scope')
                         and parsed['kind'] in {'checkpoint', 'load_item', 'load_witness'}
                         and frame['kind'] == parsed['kind'] and frame['fields'] == parsed['fields'])
                terminal_seen |= (frame['source_line'] == result['source_line']
                                  and frame['poll'] == result['terminal_evidence'])
            _require(terminal_seen)
    return row


def is_settled(key, saved, binding) -> bool:
    """Check only whether this complete retained attempt still occupies execution.

    Business comparison status, including UNKNOWN/INCONCLUSIVE, is not occupancy.
    Do not restore a workflow, resolve paths, read logs/materials, renew timestamps,
    or validate optional world/fixture/business/debug-result eligibility.
    """
    try:
        if is_dataclass(binding) and not isinstance(binding, type):
            binding = asdict(binding)
        _require(key in VERSIONS and isinstance(saved, dict) and isinstance(binding, dict)
                 and set(binding) == set(BINDING)
                 and type(saved.get('v')) is int and saved['v'] in VERSIONS[key])
        _require(all(isinstance(binding[name], str)
                     and re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', binding[name])
                     for name in BINDING if name != 'epoch')
                 and type(binding['epoch']) is int and 0 < binding['epoch'] < 2**31)
        # Bound malformed/untrusted retained data without imposing a new arbitrary
        # number of polls on a valid original request.
        _require(len(json.dumps(saved, ensure_ascii=False, allow_nan=False).encode('utf-8')) <= MAX_HISTORY_BYTES)
        _require(saved.get('binding') == binding
                 and isinstance(saved.get('attempt_id'), str)
                 and re.fullmatch(r'[0-9a-f]{32}', saved['attempt_id'])
                 and saved.get('stage') in {'done', 'refused'}
                 and saved.get('publication') == 'bound'
                 and 'inbox' in saved and saved['inbox'] is None
                 and isinstance(saved.get('generation'), str) and saved['generation'])
        cursor = saved['cursor']
        _require(all(cursor.get(name) == binding[name] for name in ('run_id', 'branch_id', 'epoch'))
                 and cursor['sources']['debug']['generation'] == saved['generation'])
        requests = saved['requests']
        _require(isinstance(requests, dict) and requests and not set(requests) - set(STAGES)
                 and type(saved.get('base_request_id')) is int and 0 <= saved['base_request_id'] < 2**31)
        names = [stage for stage in STAGES if stage in requests]
        _require(names == list(STAGES[:len(names)]))
        loaded = key == 'native_checkpoint' and saved['v'] == 8 and saved.get('checkpoint_mode') == 'owned_load'
        previous_time = None
        actor = None
        for position, stage in enumerate(names, 1):
            request = requests[stage]
            action = (0 if stage in {'before', 'after'} else 3 if stage == 'actor' else
                      1 if key == 'invite_knights' else 4 if key == 'mod_script_test' else None)
            operation = ('transport.probe' if action == 0 else 'actor.scope_probe' if action == 3 else
                         'decision.invite_knights' if action == 1 else 'mod.script_test' if action == 4 else
                         saved['clock_operation'] if key == 'engine_clock' else
                         'native_save_guard' if key == 'native_save_guard' else saved['checkpoint_mode'])
            _require(isinstance(request, dict) and all(name in request for name in REQUEST if name != 'actor')
                     and all(request[name] == binding[name] for name in BINDING)
                     and type(request['request_id']) is int
                     and request['request_id'] == saved['base_request_id'] + position < 2**31
                     and request['action'] == action
                     and (action is None or type(request['action']) is int)
                     and request['channel'] == ('gui' if action is None else 'run_file')
                     and request['operation'] == operation)
            submitted = _utc(request['submitted_at_utc'])
            _require(previous_time is None or submitted >= previous_time)
            previous_time = submitted
            if stage in {'actor', 'decision'}:
                current = request['actor']
                _require(isinstance(current, dict) and current.get('kind') == 'character'
                         and type(current.get('id')) is int and 0 < current['id'] < 2**32
                         and current.get('source_probe_request_id') == requests['before']['request_id']
                         and current.get('source_kind') == 'telemetry'
                         and (actor is None or current == actor)
                         and 0 <= (submitted - _utc(requests['before']['submitted_at_utc'])).total_seconds() <= 5)
                actor = current
            else:
                _require(request.get('actor') is None)
        _require(saved['request'] == requests[names[-1]])
        final = _terminal(key, saved, saved['terminal'], saved['request'], names[-1])
        if saved['stage'] == 'refused':
            if names == list(STAGES[:3]):
                terminal = saved['terminal']
                debug_refusal = (key == 'mod_script_test' and saved['v'] == 7
                                 and terminal.get('preentry_terminal') is True)
                clock_refusal = key == 'engine_clock' and terminal.get('execution_status') == 'gui_blocked'
                _require((debug_refusal or clock_refusal) and terminal['phase'] == 'rejected'
                         and saved.get('after') is None and not saved['samples']['after']
                         and saved['decision']['source_line'] == saved['terminal']['source_line']
                         and saved['decision']['terminal_evidence'] == saved['terminal']['terminal_evidence'])
                _terminal(key, saved, saved['actor_scope'], requests['actor'], 'actor')
                _require(saved['actor_scope']['phase'] == 'complete')
                _terminal(key, saved, saved['decision'], requests['decision'], 'decision')
            else:
                _require(names[-1] in {'before', 'actor'} and saved['terminal']['phase'] == 'rejected'
                         and saved.get('decision') is None)
        else:
            _require(names == list(STAGES[:3] if loaded else STAGES) and saved['terminal']['phase'] == 'complete')
            _terminal(key, saved, saved['actor_scope'], requests['actor'], 'actor')
            _require(saved['actor_scope']['phase'] == 'complete')
            _terminal(key, saved, saved['decision'], requests['decision'], 'decision')
            if loaded:
                from runtime_checkpoint import BranchIntent, loaded_branch_intent
                context = requests['decision']['checkpoint_context']
                _require(saved.get('checkpoint_context') == context
                         and saved['terminal']['source_line'] == saved['decision']['source_line']
                         and saved['terminal']['terminal_evidence'] == saved['decision']['terminal_evidence'])
                retained = BranchIntent.from_dict(saved.get('branch_intent'))
                expected = loaded_branch_intent(context, requests['decision'], saved['decision'])
                _require(retained == expected)
        samples = saved['samples']
        expected_samples = {'before', 'after'} | ({'decision'} if key != 'invite_knights' else set())
        _require(isinstance(samples, dict) and set(samples) == expected_samples
                 and all(isinstance(value, list) for value in samples.values()))
        if loaded:
            _require(not samples['after'])  # Only the constituent is settled; its rebind barrier remains owned.
        # The final captured input must actually be present in this snapshot; no
        # current files or recomputed business eligibility stand in for it.
        sample_stage = names[-1] if names[-1] in samples else None
        if sample_stage:
            _require(any(final in poll.get('records', []) for poll in samples[sample_stage]))
        return True
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError, RuntimeError, InvalidOperation):
        return False
