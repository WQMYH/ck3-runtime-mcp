"""Core debug materials and same-effect-request evidence projection.

Integration retains action4 publication, original actor proof, single flight and
UNKNOWN recovery. This module performs no I/O, publication, target-ID resolution
or clock renewal. Add KINDS to the dedicated observation seam and FIELDS to the
catalog renderer's supported fields before including these bytes in NEW material.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Context, Decimal, localcontext
import hashlib
import json
import re

from mod_test_catalog import bind_arguments, load_catalog

DISPATCH_ID = 1
DEV_VARIABLE = 'ck3rt_dev_value'
FIELDS = frozenset({'debug_value', 'debug_present'})
KINDS = frozenset({'debug_state', 'debug_refused'})
_IDENTITY = ('run_id', 'branch_id', 'observation_id', 'epoch')
_TARGETS = {'character': ('Char', None), 'primary_title': ('Title', 'primary_title'),
            'dynasty': ('Dynasty', 'dynasty')}
_NUMBER = re.compile(r'-?(?:0|[1-9][0-9]{0,17})(?:\.[0-9]{1,6})?')
_ID = re.compile(r'[A-Za-z0-9_:.\-]{1,128}')


INT32_CATALOG_GENERATION = 'signed-int32-v3'
CATALOG_GENERATION = 'decimal-dev-v5'
DECIMAL_PLACES = 5
_BOUNDARY_PROBE_GENERATION = 'numeric-boundary-probe-v1'
_INT32_PROBE_GENERATION = 'numeric-int32-probe-v1'
_FRACTION_PROBE_GENERATION = 'numeric-fraction-probe-v1'
_DECIMAL_EXPRESSION_PROBE_GENERATION = 'decimal-dev-v4'
_CATALOG_GENERATIONS = ('positive-prestige-v1', 'signed-prestige-v2',
                        _BOUNDARY_PROBE_GENERATION, _INT32_PROBE_GENERATION, INT32_CATALOG_GENERATION,
                        CATALOG_GENERATION)
_HISTORICAL_DECIMAL_GENERATIONS = (_FRACTION_PROBE_GENERATION, _DECIMAL_EXPRESSION_PROBE_GENERATION)


def catalog(*, generation=CATALOG_GENERATION):
    """Declared controls only. No arbitrary variable names, effects or target IDs."""
    if generation not in (*_CATALOG_GENERATIONS, *_HISTORICAL_DECIMAL_GENERATIONS):
        raise ValueError('unknown Runtime debug catalog generation')
    # Historical material keeps its original parameter definitions.
    minimum = 1 if generation == 'positive-prestige-v1' else -100
    prestige = {'type': 'integer', 'min': minimum, 'max': 100}
    dev_value = {'type': 'integer', 'min': -1000000, 'max': 1000000}
    if generation == _BOUNDARY_PROBE_GENERATION:
        prestige = {'type': 'integer', 'min': 101, 'max': 101}
        dev_value = {'type': 'integer', 'min': 1000001, 'max': 1000001}
    elif generation in (_INT32_PROBE_GENERATION, INT32_CATALOG_GENERATION, CATALOG_GENERATION,
                       *_HISTORICAL_DECIMAL_GENERATIONS):
        prestige = {'type': 'integer', 'min': -(2**31), 'max': 2**31 - 1}
        dev_value = dict(prestige)
        if generation in (CATALOG_GENERATION, *_HISTORICAL_DECIMAL_GENERATIONS):
            dev_value['type'] = 'number'
        if generation == CATALOG_GENERATION:
            dev_value['decimal_places'] = DECIMAL_PLACES
        elif generation == _DECIMAL_EXPRESSION_PROBE_GENERATION:
            dev_value['decimal_places'] = 6
    tests = [{'id': 'runtime.debug.character.add_prestige', 'entry_code': 101,
              'effect': 'ck3rt_debug_character_add_prestige_effect',
              'parameters': {'amount': prestige},
              'assertions': [{'field': 'debug_value', 'op': 'delta_eq', 'parameter': 'amount'}]}]
    code = 102
    for target in _TARGETS:
        for verb in ('set', 'remove'):
            tests.append({'id': f'runtime.debug.{target}.{verb}_dev_value', 'entry_code': code,
                'effect': f'ck3rt_debug_{target}_{verb}_dev_value_effect',
                'parameters': {'value': dev_value} if verb == 'set' else {},
                'assertions': ([{'field': 'debug_present', 'op': 'eq', 'value': True},
                                {'field': 'debug_value', 'op': 'eq', 'parameter': 'value'}] if verb == 'set' else
                               [{'field': 'debug_present', 'op': 'eq', 'value': False}])})
            code += 1
    return load_catalog(json.dumps({'version': 1, 'tests': tests}), supported_fields=set(FIELDS))


def render_native_value(definition, literal):
    """Reconstruct retained staging from the retired six-place experiment."""
    if (definition['id'] not in {f'runtime.debug.{target}.set_dev_value' for target in _TARGETS}
            or definition['parameters'].get('value', {}).get('decimal_places') != 6):
        return literal
    integer, _, fraction = literal.partition('.')
    fraction = fraction.rstrip('0')
    if len(fraction) != 6:
        return literal
    numerator = int(fraction) * (-1 if integer.startswith('-') else 1)
    ratio = f'{{ value = {numerator} divide = 1000000 }}'
    whole = int(integer)
    return f'{{ value = {whole} add = {ratio} }}' if whole else ratio


def _catalog_bytes():
    return (json.dumps({'version': 1, 'tests': list(catalog().values())},
                       ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode('utf-8')


def bind_operation(name, arguments, *, dispatch_id=DISPATCH_ID, catalog_sha256=None):
    definitions = catalog()
    if type(name) is not str or name not in definitions or type(dispatch_id) is not int or not 0 < dispatch_id < 2**31:
        raise ValueError('unknown named runtime debug operation or dispatch')
    definition = definitions[name]
    bound = bind_arguments(definition, arguments)
    digest = catalog_sha256 or hashlib.sha256(_catalog_bytes()).hexdigest()
    if not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest):
        raise ValueError('debug operation requires its prepared catalog hash')
    return {'dispatch_id': dispatch_id, 'catalog_sha256': digest,
            'definition': definition, 'arguments': bound['values']}


def validate_operation(payload, *, historical=False):
    """Keep an exact prepared definition; never rebind old requests to new policy."""
    if (type(payload) is not dict
            or set(payload) != {'dispatch_id', 'catalog_sha256', 'definition', 'arguments'}):
        raise ValueError('debug operation lacks its original prepared binding')
    definition = payload['definition']
    generations = (*_CATALOG_GENERATIONS, *_HISTORICAL_DECIMAL_GENERATIONS) if historical else _CATALOG_GENERATIONS
    if (type(definition) is not dict or type(definition.get('id')) is not str or not any(
            catalog(generation=generation).get(definition.get('id')) == definition
            for generation in generations)):
        raise ValueError('debug definition is not a supported original generation')
    dispatch, digest = payload['dispatch_id'], payload['catalog_sha256']
    if (type(dispatch) is not int or not 0 < dispatch < 2**31
            or not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest)):
        raise ValueError('debug operation requires its original dispatch/catalog binding')
    bound = bind_arguments(definition, payload['arguments'])
    return {'dispatch_id': dispatch, 'catalog_sha256': digest,
            'definition': deepcopy(definition), 'arguments': bound['values']}


def _selection(definition):
    parts = definition['id'].split('.')
    return parts[2], parts[3], 'prestige' if parts[3] == 'add_prestige' else DEV_VARIABLE


def _sample(field, phase, code):
    rows = ['set_global_variable = { name = ck3rt_debug_present value = 0 }',
            'set_global_variable = { name = ck3rt_debug_value value = 0 }',
            'global_var:ck3rt_debug_target = {']
    if field == 'prestige':
        rows += ['    set_global_variable = { name = ck3rt_debug_present value = 1 }',
                 '    set_global_variable = { name = ck3rt_debug_value value = prestige }']
    else:
        rows += [f'    if = {{ limit = {{ has_variable = {DEV_VARIABLE} }}',
                 '        set_global_variable = { name = ck3rt_debug_present value = 1 }',
                 f'        set_global_variable = {{ name = ck3rt_debug_value value = var:{DEV_VARIABLE} }}', '    }']
    rows += ['}', f'debug_log = "ck3rt_debug_{code}_{phase}_line"']
    return rows


def render_debug_material(*, dispatch_id=DISPATCH_ID):
    """Return bytes only; caller composes action4 dispatch into new core material."""
    if type(dispatch_id) is not int or not 0 < dispatch_id < 2**31:
        raise ValueError('debug dispatch must be a positive int32')
    effects, localization = [], {}
    root = "GetGlobalVariable('ck3rt_debug_root').Char"
    for definition in catalog().values():
        selector, verb, field = _selection(definition)
        cast, relation = _TARGETS[selector]
        kind = 'title' if selector == 'primary_title' else selector
        code = definition['entry_code']
        body = ['set_global_variable = { name = ck3rt_debug_root value = this }',
                'remove_global_variable = ck3rt_debug_target']
        if definition['parameters']:
            parameter = next(iter(definition['parameters']))
            # Macro arguments are evaluated in the actor scope BEFORE entering a
            # title/dynasty. var:ck3rt_mod_req_p_* belongs to that actor only.
            body.append(f'set_global_variable = {{ name = ck3rt_debug_argument value = ${parameter}$ }}')
        if relation is None:
            body.append('set_global_variable = { name = ck3rt_debug_target value = this }')
        else:
            body += [f'if = {{ limit = {{ exists = {relation} }}',
                     f'    {relation} = {{ set_global_variable = {{ name = ck3rt_debug_target value = this }} }}', '}']
        body += ['if = { limit = { exists = global_var:ck3rt_debug_target }']
        operation = ('add_prestige = global_var:ck3rt_debug_argument' if verb == 'add_prestige' else
                     f'set_variable = {{ name = {DEV_VARIABLE} value = global_var:ck3rt_debug_argument }}' if verb == 'set_dev_value' else
                     f'remove_variable = {DEV_VARIABLE}')
        applied = (_sample(field, 'before', code) + ['global_var:ck3rt_debug_target = {', '    ' + operation, '}']
                   + _sample(field, 'after', code) + ['set_variable = { name = ck3rt_mod_returned value = 1 }'])
        body += ['    ' + row for row in applied]
        body += ['}', f'else = {{ debug_log = "ck3rt_debug_{code}_absent_line" }}']
        effects += [definition['effect'] + ' = {', *('    ' + row for row in body), '}', '']
        head = (f'ck3rt> v=1 kind={{kind}} epoch=[{root}.MakeScope.Var(\'ck3rt_bound_epoch\').GetValue] '
                f'req=[{root}.MakeScope.Var(\'ck3rt_last_req\').GetValue] action=4 dispatch={dispatch_id} test={code} '
                f'root_id=[{root}.GetID] target_kind={kind} field={field}')
        for phase in ('before', 'after'):
            localization[f'ck3rt_debug_{code}_{phase}_line'] = (head.format(kind='debug_state') +
                f" phase={phase} target_id=[GetGlobalVariable('ck3rt_debug_target').{cast}.GetID]"
                " present=[GetGlobalVariable('ck3rt_debug_present').GetValue]"
                " value=[GetGlobalVariable('ck3rt_debug_value').GetValue]")
            if definition['parameters']:
                # The actual macro argument was captured in the original actor
                # scope before changing to the target, not echoed from host JSON.
                localization[f'ck3rt_debug_{code}_{phase}_line'] += (
                    " argument=[GetGlobalVariable('ck3rt_debug_argument').GetValue]")
        localization[f'ck3rt_debug_{code}_absent_line'] = head.format(kind='debug_refused') + ' reason=target_absent'
    result = {'runtime_debug_catalog.json': _catalog_bytes(),
              'common/scripted_effects/ck3rt_runtime_debug.txt': ('\n'.join(effects) + '\n').encode('utf-8')}
    for language in ('english', 'simp_chinese'):
        result[f'localization/{language}/ck3rt_debug_l_{language}.yml'] = (
            '\ufeffl_' + language + ':\n' + '\n'.join(f' {key}:0 "{value}"' for key, value in localization.items()) + '\n').encode('utf-8')
    return result


def _utc(value):
    if not isinstance(value, str):
        raise ValueError('missing original UTC timestamp')
    result = datetime.fromisoformat(value)
    if result.utcoffset() != timedelta(0):
        raise ValueError('timestamp must retain UTC offset')
    return result


def _number(value):
    if not isinstance(value, str) or not _NUMBER.fullmatch(value):
        raise ValueError('malformed finite debug numeric value')
    return Decimal(value)


def _typed(value):
    return int(value) if value == value.to_integral_value() else float(value)


def _exact_delta(before, after):
    """Subtract the bounded wire decimals without inheriting caller rounding."""
    exponent = min(before.as_tuple().exponent, after.as_tuple().exponent)
    precision = max(len(value.as_tuple().digits) + value.as_tuple().exponent - exponent
                    for value in (before, after)) + 1
    with localcontext(Context(prec=precision)):
        return after - before


def _decimal_details(before, after, delta):
    """Keep legacy JSON numbers; disclose lossy projections with exact strings."""
    values = {'before': before, 'after': after, 'delta': delta}
    approximate = []
    for name, value in values.items():
        if value is None:
            continue
        projected = _typed(value)
        if type(projected) is float and Decimal.from_float(projected) != value:
            approximate.append(name + '.value' if name != 'delta' else name)
    if not approximate:
        return {}
    return {'exact_decimal': {name: format(value, 'f') if value is not None else None
                              for name, value in values.items()},
            'approximate_json_fields': approximate}


def _wire(record):
    raw = record.get('raw')
    if not isinstance(raw, str) or len(raw) > 8192 or '\n' in raw or '\r' in raw:
        raise ValueError('invalid original complete debug line')
    if 'ck3rt>' not in raw:
        return None
    fields = {}
    for token in raw.split('ck3rt>', 1)[1].split():
        if '=' not in token:
            raise ValueError('malformed original telemetry token')
        key, value = token.split('=', 1)
        if not key or key in fields:
            raise ValueError('duplicate original telemetry field')
        fields[key] = value
    parsed = record.get('telemetry')
    if parsed != {'kind': fields.get('kind'), 'fields': {k: v for k, v in fields.items() if k != 'kind'}}:
        raise ValueError('retained parsed telemetry differs from original bytes')
    return fields


_PREENTRY_SETTERS = {
    'runtime.debug.character.set_dev_value': (102, 'ck3rt_debug_character_set_dev_value_effect'),
    'runtime.debug.primary_title.set_dev_value': (104, 'ck3rt_debug_primary_title_set_dev_value_effect'),
    'runtime.debug.dynasty.set_dev_value': (106, 'ck3rt_debug_dynasty_set_dev_value_effect'),
}


def preentry_policy(payload):
    """Bind the known setter's pre-entry result contract at publication."""
    definition = payload['definition']
    if (payload['dispatch_id'] != 1 or _PREENTRY_SETTERS.get(definition['id']) != (
            definition['entry_code'], definition['effect'])
            or set(payload['arguments']) != {'value'}):
        return None
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')
    return {'version': 1, 'contract': 'runtime-debug-setter-code12-v1',
            'payload_sha256': hashlib.sha256(encoded).hexdigest()}


def _preentry_head(request):
    actor = request['actor']['id']
    return {'v': '1', 'epoch': str(request['epoch']), 'req': str(request['request_id']),
            'action': '4', 'actor_hi': str(actor // 65536), 'actor_lo': str(actor % 65536)}


def preentry_matches(request, event):
    """Identify the native setter rejection for the original claimed request."""
    try:
        payload = request['mod_test']
        policy = preentry_policy(payload)
        if (policy is None or request.get('preentry_policy') != policy
                or request.get('action') != 4 or request.get('operation') != 'mod.script_test'
                or request.get('channel') != 'run_file' or request.get('phase') == 'unknown'
                or 'unconfirmed_evidence' in request or request['actor']['kind'] != 'character'
                or type(request['actor']['id']) is not int or not 0 < request['actor']['id'] < 2**32):
            return False
        definition = payload['definition']
        expected = {**_preentry_head(request), 'kind': 'reject', 'dispatch': '1',
                    'test': str(definition['entry_code']), 'effect': definition['effect'],
                    'reason': 'mod_test_refused', 'entry_invoked': '0', 'failure_code': '12'}
        return (set(event) == set(expected) | {'p_value'}
                and all(event[key] == value for key, value in expected.items())
                and _number(event['p_value']).is_finite())
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return False


def _preentry_row_key(row):
    return tuple(row[key] for key in ('byte_offset', 'raw', 'observed_at_utc', 'file_mtime_utc'))


def preentry_capture(poll, request, generation, *, acquired_at=None):
    """Inspect the original capture for this request, including body telemetry."""
    from observation import action_poll_scope

    cursor = poll['next_cursor']
    debug = cursor['sources']['debug']
    identity = ('run_id', 'branch_id', 'epoch')
    scope = action_poll_scope(request['scope_probe']['terminal_evidence'])
    if (any(poll.get(key) != request[key] or cursor.get(key) != request[key] for key in identity)
            or poll.get('observation_id', request['observation_id']) != request['observation_id']
            or action_poll_scope(poll) != scope
            or debug.get('generation') != generation or debug.get('blocked') is not False
            or cursor.get('historical') is not False or poll.get('gap') is not False
            or poll.get('generation_changed') is not False
            or poll['source_status']['debug'].get('status') not in {'CURRENT', 'PARTIAL_LINE'}):
        raise ValueError('pre-entry capture differs from the original action source')
    submitted, deadline = _utc(request['submitted_at_utc']), _utc(request['deadline_at_utc'])
    head = _preentry_head(request)
    candidates = set()
    for row in poll['records']:
        if row.get('source') != 'debug':
            continue
        if row.get('encoding_error') is not False:
            raise ValueError('invalid encoding in original pre-entry capture')
        fields = _wire(row)
        if fields is None or (fields.get('epoch'), fields.get('req')) != (head['epoch'], head['req']):
            continue
        offset = row.get('byte_offset')
        observed = _utc(row['observed_at_utc'])
        if (type(offset) is not int or offset < 0 or type(debug.get('offset')) is not int
                or offset + len(row['raw'].encode('utf-8')) + 1 > debug['offset']
                or row.get('generation', generation) != generation
                or not submitted <= _utc(row['file_mtime_utc']) <= observed < deadline
                or (acquired_at is not None and observed > acquired_at)):
            raise ValueError('pre-entry record differs from the original capture interval or frontier')
        if fields == {**head, 'kind': 'ack'}:
            continue
        if fields.get('kind') != 'reject' or not preentry_matches(request, fields):
            raise ValueError('same-request body or incompatible terminal in original capture')
        candidates.add(_preentry_row_key(row))
    return candidates


def preentry_result(captures, *, request, terminal):
    """Project the durable original rejection without acquiring newer logs."""
    from transport import _check_actor_request, TransportError

    unknown = {'status': 'UNKNOWN', 'ack_seen': False, 'effect_return_verified': False,
               'diff': None, 'mutation_replayed': False}
    try:
        payload = request['mod_test']
        identity = (*_IDENTITY, 'request_id', 'action', 'operation', 'channel', 'actor',
                    'mod_test', 'submitted_at_utc', 'deadline_at_utc', 'staging',
                    'actor_proof', 'scope_probe', 'preentry_policy')
        if (terminal.get('preentry_terminal') is not True or terminal.get('phase') != 'rejected'
                or terminal.get('execution_status') != 'rejected' or terminal.get('entry_invoked') != 0
                or terminal.get('failure_code') != 12 or 'preentry_capture_problem' in terminal
                or 'unconfirmed_evidence' in terminal or validate_operation(payload, historical=True) != payload
                or any(terminal.get(key) != request.get(key) for key in identity)):
            raise ValueError('pre-entry terminal differs from the original claim')
        submitted = _utc(request['submitted_at_utc'])
        deadline = _utc(request['deadline_at_utc'])
        acquired = _utc(terminal['preentry_decided_at_utc'])
        if deadline != submitted + timedelta(seconds=30) or not submitted <= acquired < deadline:
            raise ValueError('pre-entry terminal exceeds the original request interval')
        generation = _check_actor_request(request, at=submitted)['log_generation']
        evidence = terminal['terminal_evidence']
        if (evidence.get('live_eligible') is not True or evidence.get('truncated') is not False
                or len(evidence['records']) != 1):
            raise ValueError('missing complete original pre-entry terminal capture')
        row = evidence['records'][0]
        candidate = _preentry_row_key(row)
        if (candidate not in preentry_capture(evidence, request, generation, acquired_at=acquired)
                or terminal['source_line'] != row['raw']):
            raise ValueError('canonical original pre-entry record is missing')
        for capture in captures:
            preentry_capture(capture, request, generation, acquired_at=acquired)
        return unknown | {'status': 'REFUSED', 'reason': 'parameter_rejected_before_entry',
            'ack_seen': terminal.get('ack_seen') is True, 'operation_applied': False, 'entry_invoked': False,
            'preentry_terminal_verified': True, 'failure_code': 12,
            'requested_value': payload['arguments']['value'], 'reported_value': _wire(row)['p_value'],
            'binding': {key: request[key] for key in (*_IDENTITY, 'request_id')} | {'log_generation': generation},
            'provenance': [{key: row[key] for key in
                ('source', 'byte_offset', 'observed_at_utc', 'file_mtime_utc', 'raw')}],
            'deadline_at_utc': deadline.isoformat()}
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, TransportError) as error:
        return unknown | {'error': str(error)}


def validate_debug_result(captures, *, request, terminal):
    """Project original polls and terminal. Malformed/incomplete evidence is UNKNOWN.

    request is the original Transport action4 request (including actor_proof,
    scope_probe and staging). Its original submission defines the 30-second end;
    historical projection never creates a new admission or a refreshed deadline.

    Existing diff values stay JSON integers/floats. If a float loses precision,
    diff.exact_decimal carries the exact before/after/delta decimal strings (or
    None for absence), and approximate_json_fields names the lossy projections.
    The match decision always uses exact decimals, independent of caller context.
    """
    if isinstance(terminal, dict) and terminal.get('preentry_terminal') is True:
        return preentry_result(captures, request=request, terminal=terminal)
    result = {'status': 'UNKNOWN', 'ack_seen': False, 'effect_return_verified': False,
              'diff': None, 'mutation_replayed': False}
    try:
        from transport import _check_actor_request, TransportError
        from mod_test_dispatch import matches_payload
        if (not isinstance(request, dict) or request.get('action') != 4
                or request.get('operation') != 'mod.script_test' or request.get('channel') != 'run_file'):
            raise ValueError('debug projection needs the original action4 request')
        submitted = _utc(request['submitted_at_utc'])
        deadline = submitted + timedelta(seconds=30)
        if 'deadline_at_utc' in request and _utc(request['deadline_at_utc']) != deadline:
            raise ValueError('debug request deadline was renewed or changed')
        source = _check_actor_request(request, at=submitted)
        generation = source['log_generation']
        payload = request['mod_test']
        definition = payload['definition']
        expected_payload = validate_operation(payload, historical=True)
        if payload != expected_payload:
            raise ValueError('debug definition or arguments differ from the declared control')
        selector, verb, field = _selection(definition)
        kind = 'title' if selector == 'primary_title' else selector
        root_id = request['actor']['id']
        if type(root_id) is not int or not 0 < root_id < 2**32:
            raise ValueError('debug root is not the original actual character')
        if (not isinstance(terminal, dict) or any(terminal.get(key) != request.get(key) for key in
                (*_IDENTITY, 'request_id', 'action', 'operation', 'channel', 'actor', 'mod_test', 'submitted_at_utc'))):
            raise ValueError('terminal belongs to another original request')
        if not isinstance(captures, (list, tuple)) or len(captures) > 256:
            raise ValueError('debug capture list is missing or unbounded')
        polls = [*captures, terminal['terminal_evidence']]
        records, count = {}, 0
        for poll in polls:
            cursor = poll['next_cursor']; debug = cursor['sources']['debug']
            if (any(poll.get(key) != request[key] for key in ('run_id', 'branch_id', 'epoch'))
                    or poll.get('observation_id', request['observation_id']) != request['observation_id']
                    or debug.get('generation') != generation or debug.get('blocked') is not False
                    or cursor.get('historical') is not False or poll.get('gap') is not False
                    or poll.get('generation_changed') is not False or poll.get('truncated') is not False
                    or poll.get('live_eligible') is not True or poll['source_status']['debug'].get('status') != 'CURRENT'):
                raise ValueError('debug capture lost original source generation or eligibility')
            for row in poll['records']:
                count += 1
                if count > 8192:
                    raise ValueError('debug capture records exceed bound')
                if row.get('source') != 'debug':
                    continue
                if row.get('encoding_error') is not False:
                    raise ValueError('debug capture contains malformed encoding')
                fields = _wire(row)
                if fields is None:
                    continue
                if fields.get('epoch') != str(request['epoch']) or fields.get('req') != str(request['request_id']):
                    continue
                if fields.get('kind') not in KINDS | {'ack', 'complete', 'reject'}:
                    continue
                offset = row.get('byte_offset')
                if (type(offset) is not int or offset < 0 or type(debug.get('offset')) is not int
                        or offset + len(row['raw'].encode('utf-8')) + 1 > debug['offset']
                        or not submitted <= _utc(row['observed_at_utc']) <= deadline
                        or not submitted <= _utc(row['file_mtime_utc']) <= deadline):
                    raise ValueError('debug row is outside original complete-line frontier or request interval')
                key = (row['source'], generation, offset)
                if key in records and records[key][0] != row:
                    raise ValueError('conflicting duplicate original debug capture')
                records[key] = (deepcopy(row), fields)
        ordered = sorted(records.values(), key=lambda item: item[0]['byte_offset'])
        pair, refused, completed = [], [], []
        expected_head = {'v': '1', 'epoch': str(request['epoch']), 'req': str(request['request_id']),
            'action': '4', 'dispatch': str(payload['dispatch_id']), 'test': str(definition['entry_code'])}
        for row, fields in ordered:
            wire_kind = fields['kind']
            if any(fields.get(key) != value for key, value in expected_head.items() if key not in {'dispatch', 'test'}):
                raise ValueError('debug row header differs from the original request')
            if wire_kind == 'ack':
                if (fields.get('actor_hi'), fields.get('actor_lo')) != tuple(str(value) for value in divmod(root_id, 65536)):
                    raise ValueError('ACK actor differs from original root')
                result['ack_seen'] = True
                continue
            if any(fields.get(key) != value for key, value in expected_head.items()):
                raise ValueError('debug dispatch/entry changed within the effect request')
            if wire_kind in KINDS:
                head = expected_head | {'kind': wire_kind, 'root_id': str(root_id), 'target_kind': kind, 'field': field}
                if any(fields.get(key) != value for key, value in head.items()):
                    raise ValueError('debug root, target selector or field changed')
                if wire_kind == 'debug_refused':
                    if fields != head | {'reason': 'target_absent'}:
                        raise ValueError('malformed debug target refusal')
                    refused.append(row)
                    continue
                argument_fields = {'argument'} if 'argument' in fields and definition['parameters'] else set()
                if set(fields) != set(head) | {'phase', 'target_id', 'present', 'value'} | argument_fields:
                    raise ValueError('unknown or missing debug snapshot field')
                if argument_fields:
                    _number(fields['argument'])
                if (fields['phase'] not in {'before', 'after'} or fields['present'] not in {'0', '1'}
                        or not _ID.fullmatch(fields['target_id']) or fields['target_id'] in {'none', '-'}
                        or selector == 'character' and fields['target_id'] != str(root_id)):
                    raise ValueError('invalid actual target or snapshot phase/presence')
                value = _number(fields['value'])
                if fields['present'] == '0' and value != 0:
                    raise ValueError('absent field has a noncanonical numeric payload')
                pair.append((row, fields, value))
            else:
                expected = expected_head | {'kind': wire_kind, 'effect': definition['effect'],
                    'actor_hi': str(root_id // 65536), 'actor_lo': str(root_id % 65536)}
                expected.update({'p_' + name: literal for name, literal in bind_arguments(definition, payload['arguments'])['literals'].items()})
                tail = {'status', 'entry_invoked'} if wire_kind == 'complete' else {'reason', 'entry_invoked', 'failure_code'}
                if (set(fields) != set(expected) | tail
                        or any(fields.get(key) != value for key, value in expected.items() if not key.startswith('p_'))
                        or not matches_payload(payload, fields)):
                    raise ValueError('effect terminal arguments/actor differ')
                completed.append((row, fields))
        if len(completed) != 1 or completed[0][0]['raw'] != terminal.get('source_line'):
            raise ValueError('missing or conflicting original effect terminal')
        last, fields = completed[0]
        if (fields['kind'] == 'reject' and refused and len(refused) == 1 and not pair
                and fields.get('entry_invoked') == '1' and fields.get('reason') == 'mod_test_return_unconfirmed'
                and fields.get('failure_code') == '14'
                and terminal.get('phase') == 'rejected' and terminal.get('execution_status') == 'rejected'
                and refused[0]['byte_offset'] < last['byte_offset']):
            return result | {'status': 'REFUSED', 'reason': 'target_absent', 'operation_applied': False}
        if (fields['kind'] != 'complete' or fields.get('status') != 'mod_test_invoked'
                or fields.get('entry_invoked') != '1' or terminal.get('phase') != 'complete'
                or terminal.get('execution_status') != 'mod_test_invoked'):
            raise ValueError('ACK or rejected/unconfirmed return is not effect completion')
        result['effect_return_verified'] = True
        if (refused or len(pair) != 2 or [item[1]['phase'] for item in pair] != ['before', 'after']
                or pair[0][1]['target_id'] != pair[1][1]['target_id']
                or not pair[0][0]['byte_offset'] < pair[1][0]['byte_offset'] < last['byte_offset']
                or pair[0][0]['byte_offset'] + len(pair[0][0]['raw'].encode('utf-8')) + 1 > pair[1][0]['byte_offset']
                or pair[1][0]['byte_offset'] + len(pair[1][0]['raw'].encode('utf-8')) + 1 > last['byte_offset']
                or not _utc(pair[0][0]['observed_at_utc']) <= _utc(pair[1][0]['observed_at_utc']) <= _utc(last['observed_at_utc'])):
            raise ValueError('missing ordered before/after pair on the same retained target')
        before, after = ({'present': item[1]['present'] == '1',
                          'value': _typed(item[2]) if item[1]['present'] == '1' else None} for item in pair)
        delta = _exact_delta(pair[0][2], pair[1][2]) if before['present'] and after['present'] else None
        matched = (delta == Decimal(str(payload['arguments']['amount'])) if verb == 'add_prestige' else
                   after['present'] and pair[1][2] == Decimal(str(payload['arguments']['value'])) if verb == 'set_dev_value' else
                   not after['present'])
        argument_rows = ['argument' in item[1] for item in pair]
        if any(argument_rows):
            if not all(argument_rows):
                raise ValueError('numeric argument readback is incomplete; not a legacy pair')
            parameter = next(iter(definition['parameters']))
            requested = bind_arguments(definition, payload['arguments'])['literals'][parameter]
            argument_matched = all(_number(item[1]['argument']) == Decimal(requested) for item in pair)
            result['argument_readback'] = {
                'parameter': parameter, 'requested_decimal': requested,
                'before_decimal': pair[0][1]['argument'], 'after_decimal': pair[1][1]['argument'],
                'matched': argument_matched, 'source': 'actual_actor_scope_macro_capture'}
            matched = matched and argument_matched
        result.update(status='DONE' if matched else 'FAILED',
            diff={'target': {'kind': kind, 'id': pair[0][1]['target_id']}, 'field': field,
                  'before': before, 'after': after, 'delta': _typed(delta) if delta is not None else None,
                  'presence_changed': before['present'] != after['present'], 'matched': bool(matched),
                  **_decimal_details(pair[0][2] if before['present'] else None,
                                     pair[1][2] if after['present'] else None, delta)},
            binding={key: request[key] for key in (*_IDENTITY, 'request_id')} | {'log_generation': generation},
            provenance=[{key: item[0][key] for key in ('source', 'byte_offset', 'observed_at_utc', 'file_mtime_utc', 'raw')}
                        for item in pair], deadline_at_utc=deadline.isoformat())
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, TransportError) as error:
        result['error'] = str(error)
    return result
