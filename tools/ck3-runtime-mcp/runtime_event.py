"""Instrumented native event adapter; pure material/binding/evidence functions.

The caller owns normal action4 admission, original actor proof, publication,
durable single-flight claim and BOTH original UTC/monotonic deadlines. This
module never opens a process or publishes/retries a command. An action4 ack for
select is only an arm receipt; event_body_return is the distinct native result.
Uninstrumented native events have no supported occurrence identity here.
"""
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import cache
import hashlib
import json

from mod_test_catalog import bind_arguments, load_catalog
import runtime_native_event
import runtime_generic_event
import runtime_registered_open
import runtime_stock_event

VERSION = 'instrumented-event-v2'
LEGACY_VERSION = 'instrumented-event-v1'
_VERSIONS = (VERSION, LEGACY_VERSION)
ADAPTER_ID = 'runtime.demo.v1'
EVENT_ID = 'ck3rt_event.1'
EVENT_WINDOW = 'ck3rt_event_window'
_REGISTERED_KINDS = frozenset({'event_row', 'event_stage'})
KINDS = _REGISTERED_KINDS | {runtime_native_event.KIND, runtime_registered_open.KIND, runtime_generic_event.KIND}
TERMINAL_STATUSES = frozenset({'OBSERVED', 'COMPLETED', 'TRIGGERED'})
FIELDS = frozenset({'event_dispatch_returned'})
# Existing runtime numeric identifier wire, not a claim about every CFixedPoint.
WIRE_MAX = 2147483647
IDENTITY = ('run_id', 'branch_id', 'observation_id', 'epoch')
OPERATIONS = {f'event_{verb}': f'runtime.event.{verb}' for verb in ('open', 'observe', 'select')}


def catalog(*, include_registered=False, include_generic=False):
    positive = {'type': 'integer', 'min': 1, 'max': WIRE_MAX}
    definitions = []
    operations = [
        (201, 'open', {}), (202, 'observe', {}), (204, 'observe_current', {}),
        (203, 'select', {'nonce': positive, 'index': {'type': 'integer', 'min': 0, 'max': 1}}),
    ]
    if include_registered:
        operations.append((205, 'select_registered',
                           {'nonce': positive, 'index': {'type': 'integer', 'min': 0, 'max': 0}}))
    for code, verb, parameters in operations:
        definitions.append({'id': f'runtime.event.{verb}', 'entry_code': code,
            'effect': f'ck3rt_event_{verb}_effect', 'parameters': parameters,
            # This field is only the existing dispatch ack. Native completion
            # MUST be projected with validate_result, not catalog assertions.
            'assertions': [{'field': 'event_dispatch_returned', 'op': 'eq', 'value': True}]})
    if include_generic:
        definitions.append(runtime_generic_event.definition())
    return load_catalog(json.dumps({'version': 1, 'tests': definitions}), supported_fields=set(FIELDS))


def manifest(version=VERSION):
    return {'version': version, 'adapter_id': ADAPTER_ID, 'event_id': EVENT_ID,
            'window': EVENT_WINDOW, 'options': [
                {'key': 'accept', 'index': 0, 'localization': 'ck3rt_event.1.a'},
                {'key': 'dismiss', 'index': 1, 'localization': 'ck3rt_event.1.b'}],
            'option_model': 'two unconditional source-defined options, fixed order',
            'scope_identity': ['ck3rt_event_epoch', 'ck3rt_event_nonce'],
            'runtime_verified': False}


@cache
def adapter_hash(version=VERSION):
    # Bind the whole actual producer/consumer material, not just display labels.
    digest = hashlib.sha256()
    for path, data in sorted(render_event_material(version).items()):
        digest.update(path.encode()); digest.update(b'\0'); digest.update(data)
    return digest.hexdigest()


def prepared_adapter(catalog_path):
    """Verify the named adapter in the same immutable bundle as the catalog."""
    root = catalog_path.parent
    manifest_path = 'runtime_event_manifest.json'
    current = (root / manifest_path).read_bytes()
    for version in _VERSIONS:
        material = render_event_material(version)
        if current != material[manifest_path]:
            continue
        if any((root / path).read_bytes() != expected for path, expected in material.items()
               if path != manifest_path):
            break
        return adapter_hash(version)
    raise ValueError('prepared native event adapter differs from the supported material')


def supports_adapter(digest, *, event_id=None):
    if event_id is not None:
        return event_id == runtime_registered_open.EVENT_ID and digest == runtime_registered_open.adapter_hash()
    return any(digest == adapter_hash(version) for version in _VERSIONS)


def operation_id(context):
    operation = context['operation']
    if 'event_id' in context:
        return runtime_registered_open.operation_id(context)
    if 'generic_adapter_sha256' in context:
        if (not runtime_generic_event.digest_valid(context['generic_adapter_sha256'])
                or context['adapter_sha256'] != adapter_hash()):
            raise ValueError('generic event request requires its prepared manifest')
        if (operation == 'event_select' and not {'native_adapter_sha256', 'registered_adapter_sha256', 'event_id'}
                & context.keys()):
            return runtime_generic_event.SELECT_OPERATION
        if operation != 'event_observe' or 'native_adapter_sha256' not in context or 'event_id' in context:
            raise ValueError('generic event material requires current observation or selection')
    if 'registered_adapter_sha256' in context:
        if context['registered_adapter_sha256'] != runtime_stock_event.adapter_hash():
            raise ValueError('registered stock event material differs')
        if operation == 'event_select' and 'native_adapter_sha256' not in context:
            return runtime_stock_event.SELECT_OPERATION
        if operation != 'event_observe' or 'native_adapter_sha256' not in context:
            raise ValueError('registered stock material requires current observation or selection')
    if 'native_adapter_sha256' in context:
        if (operation != 'event_observe' or context['adapter_sha256'] != adapter_hash()
                or context['native_adapter_sha256'] != runtime_native_event.adapter_hash()):
            raise ValueError('current observation requires its prepared native event material')
        return runtime_native_event.OPERATION
    return OPERATIONS[operation]


def definition(name):
    if name == runtime_registered_open.OPERATION:
        return runtime_registered_open.definition()
    if name == runtime_registered_open.PREPARED_OPERATION:
        return runtime_registered_open.prepared_definition()
    if name == runtime_generic_event.SELECT_OPERATION:
        return runtime_generic_event.definition()
    return catalog(include_registered=name == runtime_stock_event.SELECT_OPERATION)[name]


def bind_operation(name, arguments, *, dispatch_id, catalog_sha256):
    operation = definition(name)
    bound = bind_arguments(operation, arguments)
    if type(dispatch_id) is not int or not 0 < dispatch_id <= WIRE_MAX:
        raise ValueError('invalid registered dispatch')
    if (not isinstance(catalog_sha256, str) or len(catalog_sha256) != 64
            or any(c not in '0123456789abcdef' for c in catalog_sha256)):
        raise ValueError('prepared catalog hash required')
    return {'dispatch_id': dispatch_id, 'catalog_sha256': catalog_sha256,
            'definition': operation, 'arguments': bound['values']}


def bind_selection(observation, option_key, *, binding, loaded_adapter_sha256):
    """Bind a retained complete row observation; caller still admits a new write.

The returned nonce/index are supplied to bind_operation(runtime.event.select).
The entire selection object MUST be retained in that original request. Recheck
current scope/validity happens in the native GUI, not by trusting this snapshot.
"""
    adapter_id = observation.get('adapter_id')
    generic = adapter_id == runtime_generic_event.ADAPTER_ID
    supported = ((adapter_id == ADAPTER_ID and supports_adapter(loaded_adapter_sha256))
                 or (adapter_id == runtime_stock_event.ADAPTER_ID
                     and loaded_adapter_sha256 == runtime_stock_event.adapter_hash())
                 or (generic and runtime_generic_event.digest_valid(loaded_adapter_sha256)
                     and observation.get('selection_authority') is True))
    if (observation.get('status') != 'OBSERVED'
            or any(observation.get(k) != binding.get(k) for k in IDENTITY)
            or observation.get('adapter_sha256') != loaded_adapter_sha256
            or not supported):
        raise ValueError('observation binding or loaded adapter differs')
    options = [r for r in observation['options'] if r.get('key') == option_key]
    if len(options) != 1 or options[0]['valid'] is not True:
        raise ValueError('option absent or invalid in observed native model')
    selection = {**{k: observation[k] for k in IDENTITY},
            'adapter_id': adapter_id, 'adapter_sha256': loaded_adapter_sha256,
            'root_id': observation['root_id'], 'nonce': observation['nonce'],
            'index': options[0]['index'], 'option_key': option_key,
            'observation_request_id': observation['request_id'],
            'source_evidence': deepcopy(observation['source_evidence'])}
    if generic:
        selection.update(definition_id=observation['definition_id'], option_count=observation['option_count'],
                         option_ordinal=options[0]['ordinal'])
    return selection


def selection_arguments(selection):
    if selection['adapter_id'] == runtime_generic_event.ADAPTER_ID:
        return runtime_generic_event.arguments(selection)
    return {'nonce': selection['nonce'], 'index': selection['index']}


def disarm_fragment(request):
    """Exact carrier revocation for the owner's original timeout/recovery path.

    This is script text only, not permission to publish an extra request. The
    owner must use its current guarded transport, retain UNKNOWN if delivery is
    unknown, and never treat disarming as rollback of Select already issued.
    """
    epoch, request_id = request['epoch'], request['request_id']
    selection = request['event_selection']
    if any(type(v) is not int or not 0 < v <= WIRE_MAX for v in (epoch, request_id, selection['nonce'])):
        raise ValueError('invalid original event carrier')
    return (f'if = {{ limit = {{ global_var:ck3rt_event_epoch = {epoch} '
            f'global_var:ck3rt_event_request = {request_id} '
            f'global_var:ck3rt_event_nonce = {selection["nonce"]} '
            'OR = { global_var:ck3rt_event_stage = 1 global_var:ck3rt_event_stage = 2 } } '
            'set_global_variable = { name = ck3rt_event_stage value = 0 } }\n')


def _and(parts):
    result = parts[-1]
    for value in reversed(parts[:-1]):
        result = f'And({value}, {result})'
    return result


def render_event_material(version=VERSION):
    """Return NEW core material bytes only. No PFA/Yu resources are required.

Custom window only applies to our event; no replacement of the event tree.
Open is an explicit normal dispatch, never automatic startup or a global gate.
Both buttons remain usable by a player. Such manual consumption is not reported
as completion of an unrelated managed selection.
"""
    common = ('exists = scope:ck3rt_event_epoch exists = scope:ck3rt_event_nonce '
              'exists = scope:ck3rt_event_receiver this = scope:ck3rt_event_receiver '
              'has_variable = ck3rt_bound_epoch '
              'scope:ck3rt_event_epoch = var:ck3rt_bound_epoch '
              'exists = global_var:ck3rt_event_actor '
              'this = global_var:ck3rt_event_actor '
              'global_var:ck3rt_event_epoch = scope:ck3rt_event_epoch '
              'global_var:ck3rt_event_nonce = scope:ck3rt_event_nonce')
    select_guard = (common + ' exists = global_var:ck3rt_event_request '
                    'global_var:ck3rt_event_request = var:ck3rt_last_req ')
    setg = lambda key, value: f'set_global_variable = {{ name = ck3rt_event_{key} value = {value} }}'
    # Body capture uses real event scope. GUI callbacks below use fixed facts
    # witnessed in their source-specific native predicate, never scalar AddScope.
    report_fields = ('epoch nonce root_id req index valid stage result')
    log = 'ck3rt> v=1 kind={kind} adapter=1 ' + ' '.join(
        f"{key}=[GetGlobalVariable('ck3rt_event_report_{key}').GetValue|0]"
        for key in report_fields.split())
    capture = '\n'.join(setg('report_' + key, value) for key, value in (
        ('epoch', 'scope:ck3rt_event_epoch'), ('nonce', 'scope:ck3rt_event_nonce'),
        ('req', 'global_var:ck3rt_event_request'), ('index', 'scope:ck3rt_event_row'),
        ('valid', 'scope:ck3rt_event_valid'), ('stage', 'global_var:ck3rt_event_stage'),
        ('result', 'global_var:ck3rt_event_result')))
    # Character ID is emitted through its typed native getter, not scope numeric casting.
    log = log.replace("[GetGlobalVariable('ck3rt_event_report_root_id').GetValue|0]",
                      "[GetGlobalVariable('ck3rt_event_report_actor').Char.GetID]")
    capture += '\n' + setg('report_actor', 'this')
    effects = f'''ck3rt_event_open_effect = {{
    {setg('actor', 'this')}
    {setg('probe', 'var:ck3rt_last_req')}
    {setg('request', '0')}
    {setg('stage', '0')}
    {setg('result', '0')}
    {setg('seen_0', '0')} {setg('seen_1', '0')}
    trigger_event = {EVENT_ID}
    set_variable = {{ name = ck3rt_mod_returned value = 1 }}
}}
ck3rt_event_observe_effect = {{
    {setg('probe', 'var:ck3rt_last_req')}
    set_variable = {{ name = ck3rt_mod_returned value = 1 }}
}}
ck3rt_event_select_effect = {{
    if = {{ limit = {{ exists = global_var:ck3rt_event_actor this = global_var:ck3rt_event_actor
        global_var:ck3rt_event_epoch = var:ck3rt_bound_epoch global_var:ck3rt_event_nonce = $nonce$
        OR = {{ global_var:ck3rt_event_stage = 0 global_var:ck3rt_event_stage = 4 }} }}
        {setg('request', 'var:ck3rt_last_req')}
        {setg('index', '$index$')}
        {setg('result', '0')}
        {setg('stage', '1')}
    }}
    # Arm/dispatch return is deliberately distinct from event body return.
    set_variable = {{ name = ck3rt_mod_returned value = 1 }}
}}
'''
    # Monotonic occurrence allocation lives in immediate, not in a Character.Var
    # sampled later by GUI. Never reset within an epoch or reuse after exhaustion.
    event = f'''namespace = ck3rt_event
{EVENT_ID} = {{
    type = character_event
    window = {EVENT_WINDOW}
    title = ck3rt_event.1.t
    desc = ck3rt_event.1.desc
    theme = realm
    immediate = {{
        save_scope_as = ck3rt_event_receiver
        if = {{ limit = {{ NOT = {{ exists = global_var:ck3rt_event_epoch }} }}
            {setg('epoch', 'var:ck3rt_bound_epoch')} {setg('nonce', '0')}
        }}
        if = {{ limit = {{ NOT = {{ global_var:ck3rt_event_epoch = var:ck3rt_bound_epoch }} }}
            {setg('epoch', 'var:ck3rt_bound_epoch')} {setg('nonce', '0')}
        }}
        save_scope_value_as = {{ name = ck3rt_event_epoch value = var:ck3rt_bound_epoch }}
        save_scope_value_as = {{ name = ck3rt_event_nonce value = 0 }}
        if = {{ limit = {{ global_var:ck3rt_event_nonce < {WIRE_MAX} }}
            change_global_variable = {{ name = ck3rt_event_nonce add = 1 }}
            save_scope_value_as = {{ name = ck3rt_event_nonce value = global_var:ck3rt_event_nonce }}
        }}
    }}
'''
    for index, key in enumerate(('a', 'b')):
        event += f'''    option = {{
        name = ck3rt_event.1.{key}
        hidden_effect = {{
            save_scope_value_as = {{ name = ck3rt_event_row value = {index} }}
            save_scope_value_as = {{ name = ck3rt_event_valid value = 1 }}
            if = {{ limit = {{ {select_guard} global_var:ck3rt_event_stage = 3
                global_var:ck3rt_event_index = {index} }}
                {setg('stage', '4')}
                # The demonstration effect is a real event body write; no gameplay fixture.
                {setg('result', str(index + 1))}
                {capture}
                debug_log = "ck3rt_event_stage_line"
            }}
        }}
    }}
'''
    event += '}\n'
    root_guard = ('exists = global_var:ck3rt_event_actor this = global_var:ck3rt_event_actor '
                  'has_variable = ck3rt_bound_epoch '
                  'global_var:ck3rt_event_epoch = var:ck3rt_bound_epoch '
                  'global_var:ck3rt_event_nonce > 0 ')
    gui_scripts = ''
    scope = 'GuiScope.SetRoot(GetPlayer.MakeScope).End'
    call = lambda name: f"[GetScriptedGui('ck3rt_event_{name}_gui').Execute({scope})]"
    n = lambda name: f"GetGlobalVariable('ck3rt_event_{name}').GetValue"
    eqstage = lambda stage: f"EqualTo_CFixedPoint({n('stage')}, '(CFixedPoint){stage}')"
    receiver = "EventWindowData.GetScope.sC('ck3rt_event_receiver')"
    base = ['GetPlayer.IsValid', f'{receiver}.IsValid',
            f'EqualTo_uint32({receiver}.GetID, GetPlayer.GetID)',
            f"EqualTo_uint32({receiver}.GetID, GetGlobalVariable('ck3rt_event_actor').Char.GetID)",
            "EqualTo_int32(GetDataModelSize(EventWindowData.GetOptions), '(int32)2')"]
    base += [f"EqualTo_CFixedPoint(EventWindowData.GetScope.GetValue('ck3rt_event_{key}'), {n(key)})"
             for key in ('epoch', 'nonce')]
    if version == VERSION:
        base.insert(0, 'EventWindow.IsOnTop')
    elif version != LEGACY_VERSION:
        raise ValueError('unknown registered event adapter version')
    states = ''
    for index in (0, 1):
        row_base = [*base, f"EqualTo_int32(PdxGuiWidget.GetIndexInDataModel, '(int32){index}')"]
        for valid in (0, 1):
            name = f'row_{index}_{valid}'
            guard = (root_guard + f'global_var:ck3rt_event_probe = var:ck3rt_last_req '
                     f'NOT = {{ global_var:ck3rt_event_seen_{index} = global_var:ck3rt_event_probe }}')
            witnessed = capture.replace('scope:ck3rt_event_epoch', 'global_var:ck3rt_event_epoch').replace(
                'scope:ck3rt_event_nonce', 'global_var:ck3rt_event_nonce').replace(
                'scope:ck3rt_event_row', str(index)).replace('scope:ck3rt_event_valid', str(valid))
            row_capture = witnessed.replace('global_var:ck3rt_event_request', 'global_var:ck3rt_event_probe')
            gui_scripts += f'''ck3rt_event_{name}_gui = {{
    scope = character
    is_valid = {{ {guard} }}
    effect = {{ if = {{ limit = {{ {guard} }}
        {setg(f'seen_{index}', 'global_var:ck3rt_event_probe')}
        {row_capture}
        debug_log = "ck3rt_event_row_line"
    }} }}
}}
'''
            predicate = _and([*row_base, 'EventOption.IsValid' if valid else 'Not(EventOption.IsValid)',
                f"Not(EqualTo_CFixedPoint({n(f'seen_{index}')}, {n('probe')}))",
                f"GetScriptedGui('ck3rt_event_{name}_gui').IsValid({scope})"])
            states += f'''state = {{ name = ck3rt_event_{name} duration = 0.01
    trigger_when = "[{predicate}]"
    on_start = "{call(name)}"
}}
'''
        for before, after, label in ((1, 2, 'claim'), (2, 3, 'ready'), (3, None, 'select')):
            name = f'{label}_{index}'
            guard = (root_guard + 'global_var:ck3rt_event_request = var:ck3rt_last_req '
                     f'global_var:ck3rt_event_stage = {before} global_var:ck3rt_event_index = {index}')
            gui_scripts += f'ck3rt_event_{name}_gui = {{\n    scope = character\n    is_valid = {{ {guard} }}\n'
            if after is not None:
                # This state completes its source effect before a DIFFERENT
                # state can become eligible for native Select. Sibling callback
                # ordering is deliberately irrelevant (actual12 evidence).
                gui_scripts += f'''    effect = {{ if = {{ limit = {{ {guard} }}
        {setg('stage', str(after))}
        {witnessed}
        debug_log = "ck3rt_event_stage_line"
    }} }}
'''
            gui_scripts += '}\n'
            predicate = _and([*row_base, 'EventOption.IsValid', eqstage(before),
                f"EqualTo_CFixedPoint({n('index')}, '(CFixedPoint){index}')",
                f"GetScriptedGui('ck3rt_event_{name}_gui').IsValid({scope})"])
            callback = '[EventOption.Select]' if after is None else call(name)
            states += f'''state = {{ name = ck3rt_event_{name} duration = 0.01
    trigger_when = "[{predicate}]"
    on_start = "{callback}"
}}
'''
    gui = f'''window = {{
    name = "{EVENT_WINDOW}"
    parentanchor = center widgetanchor = center size = {{ 600 180 }} layer = events
    visible = "[GetPlayer.IsValid]"
    datacontext = "[EventWindow.AccessEventWindowData]"
    textbox = {{ size = {{ 580 70 }} text = "[EventWindowData.GetTitle]" }}
    fixedgridbox = {{ position = {{ 20 80 }} addcolumn = 560 addrow = 42
        datamodel = "[EventWindowData.GetOptions]"
        item = {{ button_eventoption = {{ {states} }} }}
    }}
}}
'''
    materials = {
        'runtime_event_manifest.json': (json.dumps(manifest(version), sort_keys=True, indent=2) + '\n').encode(),
        'common/scripted_effects/ck3rt_runtime_event.txt': effects.encode(),
        'common/scripted_guis/ck3rt_runtime_event.txt': gui_scripts.encode(),
        'events/ck3rt_runtime_event.txt': event.encode(),
        f'gui/event_windows/{EVENT_WINDOW}.gui': gui.encode(),
    }
    localizations = {'ck3rt_event.1.t': 'Runtime event interaction',
        'ck3rt_event.1.desc': 'Choose an option to exercise the loaded native event adapter.',
        'ck3rt_event.1.a': 'Accept', 'ck3rt_event.1.b': 'Dismiss',
        'ck3rt_event_row_line': log.format(kind='event_row'),
        'ck3rt_event_stage_line': log.format(kind='event_stage')}
    for language in ('english', 'simp_chinese'):
        materials[f'localization/{language}/ck3rt_event_l_{language}.yml'] = (
            '\ufeffl_' + language + ':\n' + '\n'.join(f' {key}:0 "{value}"' for key, value in localizations.items()) + '\n').encode()
    return materials


def _utc(value):
    value = datetime.fromisoformat(value)
    if value.utcoffset() != timedelta(0):
        raise ValueError('original UTC required')
    return value


def parse_frame(raw, *, include_registered=False):
    """Strict original-line parser; unknown unrelated kinds return None."""
    if type(raw) is not str or 'ck3rt>' not in raw:
        return None
    if '\n' in raw or '\r' in raw:
        raise ValueError('complete single line required')
    fields = {}
    for token in raw.split('ck3rt>', 1)[1].split():
        key, value = token.split('=', 1)
        if key in fields:
            raise ValueError('duplicate wire key')
        fields[key] = value
    if fields.get('kind') not in _REGISTERED_KINDS:
        return None
    expected = {'v', 'kind', 'adapter', 'epoch', 'nonce', 'root_id', 'req', 'index', 'valid', 'stage', 'result'}
    adapters = {'1', str(runtime_stock_event.CODE)} if include_registered else {'1'}
    if fields.keys() != expected or fields['v'] != '1' or fields['adapter'] not in adapters:
        raise ValueError('unknown event frame schema')
    typed = {'kind': fields['kind']}
    for key in expected - {'kind'}:
        number = Decimal(fields[key])
        if not number.is_finite() or number != number.to_integral_value():
            raise ValueError('noninteger event field')
        typed[key] = int(number)
    last_index = 0 if typed['adapter'] == runtime_stock_event.CODE else 1
    if (not 0 < typed['epoch'] <= WIRE_MAX or not 0 < typed['nonce'] <= WIRE_MAX
            or not 0 < typed['root_id'] < 2**32 or not 0 < typed['req'] <= WIRE_MAX
            or not 0 <= typed['index'] <= last_index or typed['valid'] not in (0, 1)
            or typed['stage'] not in range(5) or not 0 <= typed['result'] <= last_index + 1):
        raise ValueError('event field outside adapter representation')
    return typed


def _frames(captures, request, *, parser=parse_frame):
    submitted = _utc(request['submitted_at_utc'])
    end = submitted + timedelta(seconds=30)
    if request.get('deadline_at_utc'):
        end = min(end, _utc(request['deadline_at_utc']))
    generation = request['event_generation']
    found = []
    seen = set()
    last_offset = -1
    for poll in captures:
        if (any(poll.get(k) != request[k] for k in ('run_id', 'branch_id', 'epoch'))
                or poll.get('gap') or poll.get('truncated') or poll.get('live_eligible') is not True):
            raise ValueError('incomplete or foreign capture')
        source = poll['next_cursor']['sources']['debug']
        if source.get('generation') != generation or source.get('blocked') or poll['next_cursor'].get('historical'):
            raise ValueError('source generation changed')
        for record in poll['records']:
            frame = parser(record['raw'])
            if frame is None or frame['req'] != request['request_id'] or frame['epoch'] != request['epoch']:
                continue
            observed, modified = (_utc(record[k]) for k in ('observed_at_utc', 'file_mtime_utc'))
            if (record.get('source') != 'debug' or record.get('encoding_error')
                    or record.get('generation', generation) != generation
                    or not submitted <= modified <= observed <= end
                    or frame['root_id'] != request['actor']['id']):
                raise ValueError('unbound or late native evidence')
            # Only identical durable records may be deduplicated.
            identity = json.dumps(record, sort_keys=True)
            if identity not in seen:
                offset = record['byte_offset']
                if type(offset) is not int or offset <= last_offset:
                    raise ValueError('native evidence source order changed')
                last_offset = offset
                found.append((frame, deepcopy(record))); seen.add(identity)
    return found


def observe(captures, *, request, loaded_adapter_sha256):
    result = {'status': 'UNKNOWN', 'selection_authority': False}
    try:
        if not supports_adapter(loaded_adapter_sha256):
            raise ValueError('loaded adapter content differs')
        registered = request.get('event_context', {}).get('registered_adapter_sha256')
        if registered is not None and registered != runtime_stock_event.adapter_hash():
            raise ValueError('loaded stock event adapter content differs')
        frames = _frames(captures, request, parser=lambda raw: parse_frame(raw, include_registered=registered is not None))
        rows = [(f, r) for f, r in frames if f['kind'] == 'event_row' and f['adapter'] == 1]
        occurrences = {(f['epoch'], f['nonce'], f['root_id']) for f, _ in rows}
        if len(occurrences) != 1:
            raise ValueError('missing, multiple or replaced instrumented event')
        options = {}
        for frame, record in rows:
            previous = options.get(frame['index'])
            if previous and previous[0]['valid'] != frame['valid']:
                raise ValueError('option validity changed during observation')
            options[frame['index']] = (frame, record)
        if options.keys() != {0, 1}:
            raise ValueError('incomplete native option model')
        _, nonce, root = next(iter(occurrences))
        return {**result, **{k: request[k] for k in IDENTITY}, 'status': 'OBSERVED',
            'request_id': request['request_id'], 'adapter_id': ADAPTER_ID,
            'adapter_sha256': loaded_adapter_sha256, 'nonce': nonce, 'root_id': root,
            'options': [{'key': definition['key'], 'index': index, 'valid': bool(options[index][0]['valid'])}
                        for index, definition in enumerate(manifest()['options'])],
            'source_evidence': [record for _, record in rows]}
    except (KeyError, TypeError, ValueError, InvalidOperation) as error:
        result['reason'] = str(error)
        return result


def validate_result(captures, *, request):
    """Correlated native body return, not a transport ack or disappearance claim.

Host must separately retain original publication/claim and deadline enforcement.
Window disappearance/next-modal, subsequent monitor and next-operation evidence
are separate integration acceptance facts; this function does not invent them.
"""
    if (request.get('event_selection') or {}).get('adapter_id') == runtime_generic_event.ADAPTER_ID:
        return runtime_generic_event.validate_result(captures, request)
    result = {'status': 'UNKNOWN', 'stage': 'unobserved', 'body_returned': False,
              'pending': True, 'native_select_observed': False,
              'window_closed': None, 'mutation_replayed': False}
    try:
        selection = request['event_selection']
        stock = selection['adapter_id'] == runtime_stock_event.ADAPTER_ID
        context = request.get('event_context', {})
        valid_adapter = (selection['adapter_sha256'] == context.get('registered_adapter_sha256')
                         == runtime_stock_event.adapter_hash() if stock else
                         selection['adapter_id'] == ADAPTER_ID and supports_adapter(selection['adapter_sha256'])
                         and 'registered_adapter_sha256' not in context)
        if (not valid_adapter
                or any(selection[k] != request[k] for k in IDENTITY)
                or selection['root_id'] != request['actor']['id']):
            raise ValueError('original selection binding differs')
        stages = []
        evidence = []
        frames = _frames(captures, request, parser=lambda raw: parse_frame(raw, include_registered=stock))
        for frame, record in frames:
            if frame['kind'] != 'event_stage':
                continue
            if (frame['adapter'] != (runtime_stock_event.CODE if stock else 1)
                    or frame['nonce'] != selection['nonce'] or frame['index'] != selection['index']
                    or frame['valid'] != 1):
                raise ValueError('native receiver differs from selected occurrence/option')
            stage = frame['stage']
            if stage not in (2, 3, 4) or (stages and stage <= stages[-1]):
                raise ValueError('invalid native result ordering')
            if stage not in stages:
                stages.append(stage)
            if frame['result'] != (selection['index'] + 1 if stage == 4 else 0):
                raise ValueError('result does not match the selected body')
            evidence.append(record)
        result['stage'] = {2: 'claimed', 3: 'select_ready', 4: 'body_returned'}.get(stages[-1] if stages else 0, 'unobserved')
        result['source_evidence'] = evidence
        if stages == [2, 3, 4]:
            # The body proves consumption. There is no separate observation of
            # the void native call, nor proof that the window has disappeared.
            result.update(status='COMPLETED', body_returned=True, pending=False,
                          result=selection['index'] + 1)
        return result
    except (KeyError, TypeError, ValueError, InvalidOperation) as error:
        result['reason'] = str(error)
        return result


def select_retained(receipts, request_id, option_key, *, binding, adapter, registered_adapter=None,
                    generic_adapter=None):
    """Reconstruct the current observed occurrence from its original rows."""
    if type(request_id) is not int or not 0 < request_id <= WIRE_MAX or type(option_key) is not str:
        raise ValueError('select requires an original observation request and an option key')
    relevant = [receipt for receipt in receipts.values()
                if receipt['event_result']['status'] in {'OBSERVED', 'COMPLETED'}
                and all(receipt['request'][key] == binding[key] for key in IDENTITY)]
    latest = max(relevant, key=lambda receipt: receipt['request']['request_id'], default=None)
    if latest is None or latest['request']['request_id'] != request_id:
        raise ValueError('event observation has been consumed, superseded, or belongs to another binding')
    request = latest['request']
    observed = project(latest['captures'], request)
    if observed != latest['event_result']:
        raise ValueError('retained native event observation does not reproduce')
    if observed.get('adapter_id') == runtime_stock_event.ADAPTER_ID:
        adapter = registered_adapter
    elif observed.get('adapter_id') == runtime_generic_event.ADAPTER_ID:
        adapter = generic_adapter
    elif observed.get('adapter_id') != ADAPTER_ID:
        raise ValueError('observed window has no verified occurrence identity for selection')
    return bind_selection(observed, option_key, binding=binding, loaded_adapter_sha256=adapter), request['event_generation']


def project(captures, request):
    return project_with_cursor(captures, request)[0]


def project_with_cursor(captures, request):
    if 'event_id' in request['event_context']:
        return runtime_registered_open.project(captures, request), None
    if request['event_context']['operation'] == 'event_select':
        return validate_result(captures, request=request), None
    registered = observe(captures, request=request,
                         loaded_adapter_sha256=request['event_context']['adapter_sha256'])
    if ('native_adapter_sha256' not in request['event_context']
            or not any((row.get('telemetry') or {}).get('kind') == runtime_native_event.KIND
                       for poll in captures for row in poll['records'])):
        return registered, None
    if registered['status'] == 'OBSERVED':
        return {'status': 'UNKNOWN', 'selection_authority': False,
                'reason': 'current event changed during observation'}, None
    return runtime_native_event.project(captures, request)
