"""Pure request-bound PFA1 world-use witness and separate business qualification."""
from datetime import datetime, timezone
from pathlib import Path
import re

KEYS = {'auh', 'actor_government', 'actor_celestial_flag',
        'liege_government', 'liege_celestial_flag'}
MARKER = 'ck3rt_diag> v=9 stage=pfa1_scenario '
WITNESS_MARKER = 'ck3rt_diag> v=10 stage=pfa1_tier6_witness '
PRODUCER = re.compile(r'file: common/scripted_effects/pfa1_runtime_observation\.txt '
                      r'line: [0-9]+ \(pfa1_runtime_emit_state_effect\): ')


def evaluate(qualified, binding, generation, origin, captures, *, now=None):
    """One fresh action0 interval; no persistent writes, SDK or runtime operations."""
    from observation import _integer

    result = {'accepted': False, 'status': 'UNBOUND', 'facts': {}, 'rows': [],
              'witness': {'status': 'UNKNOWN', 'value': None},
              'business': {'status': 'UNKNOWN', 'eligible': False}}

    def require(condition, reason):
        if not condition:
            raise ValueError(reason)

    try:
        eligibility = qualified['eligibility']
        request, view = eligibility['probe'], eligibility['source']
        for key in ('run_id', 'branch_id', 'observation_id', 'epoch'):
            require(request.get(key) == binding[key], 'qualification request binding differs')
        require(request['action'] == 0 and request['phase'] == 'complete'
                and request['execution_status'] == 'transport_probe_complete', 'fresh action0 is not complete')
        require(all(eligibility['launch'].get(k) == v for k, v in binding['launch'].items()),
                'qualified launch differs from the current owner')
        root = Path(eligibility['launch']['userdata']['root'])
        require(root.name == eligibility['domain']
                and Path(origin['source']) == root / 'logs/debug.log', 'diagnostic source is not the qualified domain')
        cursor = origin['cursor']
        require(not cursor.get('historical') and all(cursor.get(k) == binding[k]
                for k in ('run_id', 'branch_id', 'epoch')), 'original diagnostic cursor binding differs')
        source = cursor['sources']['debug']
        require(source['generation'] == generation and not source['blocked'] and not source['skip_fragment'],
                'original diagnostic cursor is blocked or from another generation')
        terminal_source = request['source_capture']['next_cursor']['sources']['debug']
        require(terminal_source['generation'] == generation and terminal_source['prefix'] == source['prefix'],
                'qualification source prefix/generation differs')
        require(view['log_generation'] == generation and view['identity_verified'] is True
                and view['capture_eligible'] is True and view['live_available'] is True
                and view['stale'] is False and view['gap'] is False and not view['identity_conflicts'],
                'qualification source is not live, exact and eligible')
        actor = view['typed_fields']['player_character']
        require(actor == view['typed_fields']['root_character'] and actor['kind'] == 'character'
                and type(actor['id']) is int and actor['id'] > 0, 'typed player/ROOT differs')
        identity = request['request_id']
        require(view['state_request_id'] == view['complete_request_id'] == identity
                and view['complete_action'] == 0 and view['complete_status'] == 'probe',
                'qualification state/terminal belongs to another request')
        age = ((now or datetime.now(timezone.utc)) - datetime.fromisoformat(view['state_observed_at_utc'])).total_seconds()
        require(0 <= age <= 5, 'original fresh state is outside five seconds')

        records, offset = {}, source['offset']
        for capture in captures:
            require(capture['generation'] == generation and capture['persistent_cursor_written'] is False
                    and capture['finite_start'] == offset
                    and capture['committed_in_memory'] == capture['finite_eof'] >= offset,
                    'diagnostic finite prefixes are incomplete, changed or noncontiguous')
            end = capture['finite_eof']
            for row in capture['records']:
                position = row['byte_offset']
                require(row['source'] == 'debug' and row['generation'] == generation
                        and row['encoding_error'] is False and type(position) is int
                        and offset <= position < end, 'diagnostic row source/cursor differs')
                require(position not in records or records[position] == row, 'different rows at one source offset')
                records[position] = row
            offset = end
        phases = {}
        for row in records.values():
            wire = row.get('telemetry') or {}
            fields = wire.get('fields') or {}
            if (_integer(fields.get('epoch')) != request['epoch']
                    or _integer(fields.get('req')) != identity or wire.get('kind') not in {'ack', 'state', 'complete'}):
                continue
            kind = wire['kind']
            require(kind not in phases, 'duplicate same-request protocol phase')
            require(kind == 'state' or _integer(fields.get('action')) == 0, 'protocol action differs')
            expected = (PRODUCER if kind == 'state' else re.compile(
                r'file: common/scripted_effects/ck3rt_transport\.txt line: [0-9]+ \(ck3rt_consume_effect\): '))
            require(expected.search(row['raw']) is not None, 'protocol producer differs')
            phases[kind] = row
        require(set(phases) == {'ack', 'state', 'complete'}, 'actual same-request ACK/state/complete is missing')
        ack, state, complete = (phases[k]['byte_offset'] for k in ('ack', 'state', 'complete'))
        require(ack < state < complete and state == view['state_byte_offset']
                and complete == view['complete_byte_offset'], 'actual protocol order or qualification offsets differ')
        state_fields = phases['state']['telemetry']['fields']
        require(_integer(state_fields.get('player_id')) == _integer(state_fields.get('root_id')) == actor['id'],
                'actual state player/ROOT differs')
        result.update(request={k: request[k] for k in ('run_id', 'branch_id', 'observation_id', 'epoch', 'request_id', 'action')},
                      generation=generation, original_cursor=source, finite_end=offset,
                      interval={'ack': ack, 'state': state, 'complete': complete}, player_root=actor['id'],
                      source_age_seconds=age)
        witness = {}
        for position, row in sorted(records.items()):
            if not ack < position < state:
                continue
            for marker, target, keys in ((MARKER, result['facts'], KEYS),
                                         (WITNESS_MARKER, witness, {'world_hegemony'})):
                if marker not in row['raw']:
                    continue
                require(PRODUCER.search(row['raw']) is not None, 'scenario diagnostic producer differs')
                match = re.fullmatch(r'key=([a-z_]+) value=([A-Za-z_0-9]+)', row['raw'].split(marker, 1)[1])
                require(match is not None and match[1] in keys, 'malformed scenario diagnostic')
                key, value = match.groups()
                if key in target:
                    result.update(status='CONTRADICTORY', reason='duplicate scenario key: ' + key)
                    return result
                target[key] = value
                result['rows'].append(row)
        require(set(witness) == {'world_hegemony'}, 'missing world hegemony witness')
        require(witness['world_hegemony'] in {'0', '1'}, 'unsupported world witness value')
        present = witness['world_hegemony'] == '1'
        result['witness'] = {'status': 'OBSERVED_WORLD_USE' if present else 'NO_WITNESS', 'value': present}
        facts = result['facts']
        require(set(facts) == KEYS, 'missing scenario keys: ' + ','.join(sorted(KEYS - set(facts))))
        require(facts['auh'] in {'0', '1'}
                and all(facts[k] in {'celestial_government', 'feudal_government', 'OTHER_OR_UNKNOWN'}
                        for k in ('actor_government', 'liege_government'))
                and all(facts[k] in {'0', '1', 'UNKNOWN'} for k in ('actor_celestial_flag', 'liege_celestial_flag')),
                'unsupported scenario value')
        if any((facts[who + '_government'] == 'celestial_government' and facts[who + '_celestial_flag'] != '1')
               or (facts[who + '_government'] == 'feudal_government' and facts[who + '_celestial_flag'] != '0')
               for who in ('actor', 'liege')):
            status, reason = 'CONTRADICTORY', 'government identity and Celestial flag disagree'
        elif any(v in {'OTHER_OR_UNKNOWN', 'UNKNOWN'} for v in facts.values()):
            status, reason = 'UNKNOWN', 'actual government/flag is not classified'
        elif any(facts[who + '_government'] != 'celestial_government' or facts[who + '_celestial_flag'] != '1'
                 for who in ('actor', 'liege')):
            status, reason = 'NEGATIVE', 'actual actor/top liege is not Celestial'
        else:
            status, reason = 'ELIGIBLE', 'actual Celestial actor/top liege'
        result['business'] = {'status': status, 'eligible': status == 'ELIGIBLE'}
        if not present:
            result.update(status='UNKNOWN', reason='no sixth-tier world-use witness; capability remains UNKNOWN')
        elif status != 'ELIGIBLE':
            result.update(status=status, reason=reason)
        else:
            result.update(accepted=True, status='QUALIFIED', reason='observed sixth-tier world use and actual Celestial business prerequisites')
    except (KeyError, TypeError, ValueError) as error:
        result.update(accepted=False, status='UNBOUND', reason=str(error))
    return result
