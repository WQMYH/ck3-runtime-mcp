"""Read-only projection of configured material and retained engine evidence."""
from __future__ import annotations

import hashlib
import re

from runtime_debug import catalog as debug_catalog
from runtime_event import OPERATIONS as CORE_EVENT_OPERATIONS, operation_id as event_operation_id
from runtime_generic_event import ADAPTER_ID as GENERIC_EVENT_ADAPTER, SELECT_OPERATION as GENERIC_EVENT_SELECT
from runtime_native_event import OPERATION as NATIVE_EVENT_OBSERVE
from runtime_registered_open import OPERATION as REGISTERED_OPEN, PREPARED_OPERATION as PREPARED_OPEN
from runtime_stock_event import SELECT_OPERATION as STOCK_EVENT_SELECT
from transport import TransportError


_BINDING = ('run_id', 'branch_id', 'observation_id', 'epoch')
_CLOCK_OPERATIONS = ('pause_to', 'advance_days')
_EVENT_INTERFACES = {name: interface for interface, name in CORE_EVENT_OPERATIONS.items()}
_EVENT_INTERFACES.update({NATIVE_EVENT_OBSERVE: 'event_observe', GENERIC_EVENT_SELECT: 'event_select',
                          STOCK_EVENT_SELECT: 'event_select', REGISTERED_OPEN: 'event_open',
                          PREPARED_OPEN: 'event_open'})
_INTERFACES = {
    'transport.probe': 'probe', 'monitor.state': 'monitor_status',
    'pause_to': 'engine_clock_run', 'advance_days': 'engine_clock_run',
    'event_open': 'event_open', 'event_observe': 'event_observe', 'event_select': 'event_select',
    'checkpoint.save': 'owned_checkpoint_start', 'checkpoint.load': 'owned_checkpoint_step',
}
_DESCRIPTOR_BYTES = 4096


def _binding(value):
    return {key: value[key] for key in _BINDING}


def _location(row):
    if (row.get('source') != 'debug' or type(row.get('byte_offset')) is not int
            or row['byte_offset'] < 0 or not isinstance(row.get('observed_at_utc'), str)):
        raise ValueError('invalid retained source location')
    return {key: row[key] for key in ('source', 'byte_offset', 'observed_at_utc')}


def configured_material(catalog_path, catalog_binding, domain):
    """The adjacent descriptor describes prepared bytes. The engine has no digest echo."""
    if catalog_binding is None:
        return {'status': 'UNCONFIRMED'}
    material = {'status': 'CATALOG_VALIDATED', 'catalog_binding': catalog_binding,
                'version_status': 'UNCONFIRMED'}
    descriptor = catalog_path.with_name('descriptor.mod')
    try:
        with descriptor.open('rb') as stream:
            raw = stream.read(_DESCRIPTOR_BYTES + 1)
        if len(raw) > _DESCRIPTOR_BYTES:
            return material
        digest = hashlib.sha256(raw).hexdigest()
        if domain is not None:
            expected = domain.record['runtime_sources']['ck3rt_runtime']['files']['descriptor.mod']['sha256']
            if digest != expected:
                return material
        version = re.search(rb'(?m)^version[ \t]*=[ \t]*"([A-Za-z0-9_.-]{1,128})"[ \t]*\r?$', raw)
        if version is not None:
            material.update(version=version[1].decode('ascii'), version_status='DECLARED',
                            descriptor_sha256=digest)
    except (OSError, KeyError, TypeError):
        pass
    return material


def _probe_evidence(probe):
    if not probe or probe.get('complete_action') != 0 or probe.get('complete_status') != 'probe':
        return None
    identity = probe['evidence_binding']
    request_id = probe['complete_request_id']
    if (any(identity[key] != probe[key] for key in ('run_id', 'branch_id', 'epoch'))
            or probe.get('observation_id', identity['observation_id']) != identity['observation_id']
            or identity['log_generation'] != probe['complete_generation'] or identity['action'] != 0
            or type(request_id) is not int or request_id <= 0 or identity['request_id'] != request_id):
        return None
    return {'binding': _binding(identity), 'request_id': request_id,
            'source_generation': probe['complete_generation'],
            **_location({'source': probe['complete_source'], 'byte_offset': probe['complete_byte_offset'],
                         'observed_at_utc': probe['complete_observed_at_utc']})}


def _passive_evidence(monitor, fingerprint):
    from monitor_state import latest

    if not monitor or not monitor.get('latest_passive_state'):
        return None
    binding = monitor['binding']
    if binding.get('profile') != fingerprint:
        return None
    row = monitor['latest_passive_state']
    sample = latest([row], binding)
    if not sample['typed_values']:
        return None
    return {'binding': _binding(binding), 'source_generation': row['source_generation'],
            'monitor_id': monitor['monitor_id'], 'monitor_phase': monitor['phase'],
            'sequence': sample['record_sequence'], **_location(row)}


def _debug_evidence(workflow):
    if not workflow or workflow.get('stage') != 'done':
        return None
    result = workflow['check'].get('debug_result')
    if (not result or result['status'] != 'DONE' or result['effect_return_verified'] is not True
            or result['diff']['matched'] is not True):
        return None
    request = workflow['requests']['decision']
    payload = request['mod_test']
    source = result['binding']
    if (_binding(source) != workflow['binding'] or _binding(request) != workflow['binding']
            or request['request_id'] != source['request_id']
            or source['log_generation'] != workflow['generation']):
        return None
    return payload['definition']['id'], {
        'binding': workflow['binding'], 'request_id': request['request_id'],
        'source_generation': source['log_generation'],
        'catalog_binding': {'sha256': payload['catalog_sha256'], 'dispatch_id': payload['dispatch_id']},
        'target': result['diff']['target'], 'arguments': payload['arguments'],
        'locations': [_location(row) for row in result['provenance']],
    }


def _clock_evidence(history, operation):
    from clock_and_saves import validate_clock_transition

    if not history or history.get('v') not in (1, 2):
        return None
    for proof in reversed(history['transitions']):
        if proof.get('clock_operation') != operation:
            continue
        binding, generation = history['binding'], history['generation']
        actual = validate_clock_transition(proof, binding=binding, generation=generation,
                                           initial_world=history['initial_world'],
                                           runtime_identity=history['v'] == 2)
        request = proof['request']
        return {'binding': binding, 'request_id': request['request_id'], 'source_generation': generation,
                'after_request_id': actual['last_request_id'], 'validated_at_utc': proof['validated_at_utc'],
                'source_game_date': actual['source_date'], 'game_date': actual['game_date'],
                'player': actual['player']}


def _event_evidence(receipt, operation):
    if receipt.get('phase') != 'complete':
        return None
    result, request = receipt['event_result'], receipt['request']
    if operation in (REGISTERED_OPEN, PREPARED_OPEN):
        context = request['event_context']
        if (result['status'] != 'TRIGGERED' or result.get('trigger_returned') is not True
                or result['request_id'] != request['request_id']
                or result['trigger_event_id'] != context.get('event_id')
                or event_operation_id(context) != operation):
            return None
        adapter = {**result, 'event_id': result['trigger_event_id']}
    elif operation == 'event_select':
        if result['status'] != 'COMPLETED' or result.get('body_returned') is not True:
            return None
        adapter = request['event_selection']
    else:
        if (result['status'] != 'OBSERVED' or _binding(result) != _binding(request)
                or result['request_id'] != request['request_id']):
            return None
        adapter = result
    generation = request['event_generation']
    rows = result['source_evidence']
    if not rows or any(row['generation'] != generation for row in rows):
        return None
    return {'binding': _binding(request), 'request_id': request['request_id'],
            'source_generation': generation, 'adapter_id': adapter.get('adapter_id'),
            'adapter_sha256': adapter.get('adapter_sha256'), 'event_id': adapter.get('event_id'),
            'locations': [_location(rows[0]), _location(rows[-1])]}


def _save_evidence(transaction):
    from runtime_checkpoint import CheckpointRef

    ref = transaction.get('checkpoint_ref')
    if ref:
        ref = CheckpointRef.from_dict(ref).to_dict()
        request = ref['save_request']
        artifact = ref['artifact']
        return {
            'binding': _binding(request), 'request_id': request['request_id'],
            'source_generation': request['gui_generation'], 'checkpoint_id': ref['checkpoint_id'],
            'artifact_sha256': artifact['sha256'], 'game_date': artifact['game_date'],
        }


def _load_evidence(committed_branch):
    if committed_branch:
        request = committed_branch['intent']['load_request']
        return {
            'binding': _binding(request), 'request_id': request['request_id'],
            'source_generation': request['gui_generation'], 'checkpoint_id': committed_branch['checkpoint_id'],
            'loaded_binding': committed_branch['binding'],
        }


def _read(projection, *args):
    """Unavailable evidence must not hide the other capability results."""
    try:
        return projection(*args)
    except (KeyError, ValueError, TypeError, AttributeError, OSError, ArithmeticError, TransportError):
        return None


def project(*, state, transport, monitor, binding, fingerprint, generation, material, tests,
            process, committed_branch, managed, debug_configured):
    """The inputs are retained receipts and metadata. This never authorizes a request."""
    catalog_binding = material.get('catalog_binding')
    operations = {}
    interfaces = {**_INTERFACES, **dict.fromkeys(debug_catalog(), 'debug_run')}
    for name in tests:
        interfaces.setdefault(name, _EVENT_INTERFACES.get(name, 'mod_script_test_run'))
    for name in (REGISTERED_OPEN, PREPARED_OPEN):
        interfaces.setdefault(name, _EVENT_INTERFACES[name])
    configured_event_interfaces = {_EVENT_INTERFACES[name] for name in tests if name in _EVENT_INTERFACES}
    for name, interface in interfaces.items():
        configured = 'UNCONFIRMED'
        if name in ('transport.probe', 'monitor.state') and debug_configured:
            configured = 'SOURCE_DECLARED'
        if name in tests and interface in {'debug_run', 'mod_script_test_run', 'event_open', 'event_select'}:
            configured = 'CATALOG_DECLARED'
        if name in configured_event_interfaces:
            configured = 'CATALOG_DECLARED'
        if name in {'checkpoint.save', 'checkpoint.load'} and not managed:
            configured = 'ENTRY_NOT_APPLICABLE'
        operations[name] = {'implemented': True, 'interface': interface, 'configuration': configured,
                            'verified': {'status': 'UNCONFIRMED'}}

    def evidence(value, status):
        if (value is None or value['binding']['run_id'] != binding['run_id']
                or not isinstance(value.get('source_generation'), str) or not value['source_generation']):
            return {'status': 'UNCONFIRMED'}
        reasons = []
        relevant_binding = value.get('loaded_binding', value['binding'])
        if relevant_binding != binding:
            reasons.append('DIFFERENT_BINDING')
        if generation is None:
            reasons.append('SOURCE_GENERATION_UNAVAILABLE')
        elif value['source_generation'] != generation:
            reasons.append('SOURCE_GENERATION_CHANGED')
        if value.get('catalog_binding', catalog_binding) != catalog_binding:
            reasons.append('DIFFERENT_CATALOG')
        if process.get('status') in {'CLOSED', 'EXITED'}:
            reasons.append('PROCESS_CLOSED')
        return {'status': status, 'scope': 'HISTORICAL' if reasons else 'BOUND_SOURCE',
                'scope_reasons': reasons, **value}

    def record(name, value):
        if value is None or type(value.get('request_id')) is not int or value['request_id'] <= 0:
            return
        verified = evidence(value, 'VERIFIED')
        if verified['status'] != 'VERIFIED':
            return
        prior = operations[name]['verified']
        if prior['status'] != 'VERIFIED' or verified['request_id'] > prior['request_id']:
            operations[name]['verified'] = verified

    producers = {
        'transport.probe': evidence(_read(_probe_evidence, transport.get('transport_observation')), 'OBSERVED'),
        'monitor.state': evidence(_read(_passive_evidence, monitor, fingerprint), 'OBSERVED'),
    }
    for name, value in producers.items():
        if value['status'] == 'OBSERVED':
            operations[name]['verified'] = {**value, 'status': 'VERIFIED'}
    debug = _read(_debug_evidence, state.get('mod_script_test'))
    if debug and debug[0] in operations:
        record(*debug)
    for key in ('clock_continuation', 'runtime_clock_continuation'):
        for operation in _CLOCK_OPERATIONS:
            record(operation, _read(_clock_evidence, state.get(key), operation))
    for receipt in (transport.get('event_receipts') or {}).values():
        for operation in ('event_observe', 'event_select', REGISTERED_OPEN, PREPARED_OPEN):
            proof = _read(_event_evidence, receipt, operation)
            record(operation, proof)
            if operation in (REGISTERED_OPEN, PREPARED_OPEN):
                record('event_open', proof)
            if (operation == 'event_select' and GENERIC_EVENT_SELECT in operations
                    and proof and proof['adapter_id'] == GENERIC_EVENT_ADAPTER):
                record(GENERIC_EVENT_SELECT, proof)
    if managed:
        record('checkpoint.save', _read(_save_evidence, state.get('owned_checkpoint') or {}))
        record('checkpoint.load', _read(_load_evidence, committed_branch))

    return {'version': 1, 'configured_material': material, 'loaded_producers': producers,
            'operations': operations, 'process': process, 'operation_availability': 'NOT_CHECKED',
            'source_generation': generation, 'operation_evidence_scope': 'RETAINED_RECEIPTS',
            'debug_evidence_scope': 'LATEST_RETAINED_WORKFLOW'}
