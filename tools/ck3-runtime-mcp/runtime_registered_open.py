"""Source-bound native debug event triggers."""
import hashlib
import json
import re
from pathlib import Path

from runtime_stock_event import ADAPTER_ID, EVENT_ID, adapter_hash as stock_adapter_hash

OPERATION = 'runtime.event.open_registered'
KIND = 'event_open_return'
MANIFEST = 'runtime_registered_open_manifest.json'
VERSION = 2
LEGACY_VERSION = 1
PREPARED_OPERATION = 'runtime.event.open_prepared'
PREPARED_EFFECT = 'ck3rt_event_open_prepared_effect'
PREPARED_MANIFEST = 'runtime_prepared_open_manifest.json'
PREPARED_VERSION = 2
LEGACY_PREPARED_VERSION = 1
_EVENT_TOKEN = r'[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+'
_MARKER = re.compile(
    rf'ck3rt> v=1 kind={KIND} event={re.escape(EVENT_ID)} '
    r'epoch=([0-9]+) req=([0-9]+) root_id=([0-9]+)\s*$')
_PREPARED_MARKER = re.compile(
    rf'ck3rt> v=1 kind={KIND} event=({_EVENT_TOKEN}) definition=([0-9]+) '
    r'epoch=([0-9]+) req=([0-9]+) root_id=([0-9]+)\s*$')


def definition():
    return {'id': OPERATION, 'entry_code': 206,
            'effect': 'ck3rt_event_open_registered_effect', 'parameters': {},
            'assertions': [{'field': 'event_dispatch_returned', 'op': 'eq', 'value': True}]}


def prepared_definition():
    from runtime_generic_event_source import MAX_WIRE
    return {'id': PREPARED_OPERATION, 'entry_code': 208, 'effect': PREPARED_EFFECT,
            'parameters': {'definition': {'type': 'integer', 'min': 1, 'max': MAX_WIRE}},
            'assertions': [{'field': 'event_dispatch_returned', 'op': 'eq', 'value': True}]}


def prepared_material(event_ids, generic_manifest, *, registered=False, version=None):
    """Compile explicit names from the actual instrumented event inventory."""
    if event_ids is None:
        return {}
    if (type(event_ids) is not list
            or any(type(name) is not str or re.fullmatch(_EVENT_TOKEN, name) is None for name in event_ids)
            or len(set(event_ids)) != len(event_ids)):
        raise ValueError('debug_event_ids must list distinct named event IDs')
    selected = sorted(name for name in event_ids if not registered or name != EVENT_ID)
    if not selected:
        return {}
    if generic_manifest is None:
        raise ValueError('named debug events require prepared source definitions from event_source_root')
    version = PREPARED_VERSION if version is None else version
    if version not in (PREPARED_VERSION, LEGACY_PREPARED_VERSION):
        raise ValueError('unsupported named trigger material version')
    source = json.loads(generic_manifest)
    definitions = {row['event_id']: int(ordinal) for ordinal, row in source['definitions'].items()}
    missing = set(selected) - definitions.keys()
    if missing:
        raise ValueError('no prepared native event definition for ' + ', '.join(sorted(missing)))
    events = {name: definitions[name] for name in selected}
    source_digest = hashlib.sha256(generic_manifest).hexdigest()
    manifest = {'version': version, 'source_sha256': source_digest, 'events': events}
    parameter = '$definition$' if version == PREPARED_VERSION else 'var:ck3rt_mod_req_p_definition'
    script = [f'{PREPARED_EFFECT} = {{']
    localizations = []
    for index, (name, ordinal) in enumerate(events.items()):
        branch = 'if' if index == 0 else 'else_if'
        key = f'ck3rt_prepared_open_return_{ordinal}'
        script.append(f'''    {branch} = {{
        limit = {{ {parameter} = {ordinal} }}
        trigger_event = {name}
        set_global_variable = {{ name = ck3rt_registered_open_actor value = this }}
        set_global_variable = {{ name = ck3rt_registered_open_epoch value = var:ck3rt_bound_epoch }}
        set_global_variable = {{ name = ck3rt_registered_open_request value = var:ck3rt_last_req }}
        debug_log = "{key}"
        remove_global_variable = ck3rt_registered_open_actor
        remove_global_variable = ck3rt_registered_open_epoch
        remove_global_variable = ck3rt_registered_open_request
        set_variable = {{ name = ck3rt_mod_returned value = 1 }}
    }}''')
        line = (f"ck3rt> v=1 kind={KIND} event={name} definition={ordinal} "
                "epoch=[GetGlobalVariable('ck3rt_registered_open_epoch').GetValue|0] "
                "req=[GetGlobalVariable('ck3rt_registered_open_request').GetValue|0] "
                "root_id=[GetGlobalVariable('ck3rt_registered_open_actor').Char.GetID]")
        localizations.append(f' {key}:0 "{line}"\n')
    script.append('}\n')
    result = {
        'common/scripted_effects/ck3rt_prepared_open.txt': '\n'.join(script).encode('utf-8-sig'),
        PREPARED_MANIFEST: (json.dumps(manifest, sort_keys=True) + '\n').encode('utf-8'),
    }
    for language in ('english', 'simp_chinese'):
        result[f'localization/{language}/ck3rt_prepared_open_l_{language}.yml'] = (
            f'\ufeffl_{language}:\n' + ''.join(localizations)).encode('utf-8')
    return result


def _manifest(version):
    return (json.dumps({'version': version, 'event_id': EVENT_ID, 'operation': OPERATION},
                       sort_keys=True) + '\n').encode('utf-8')


def bound_version(files):
    entry = files.get(MANIFEST)
    if entry is None:
        return None
    for version in (VERSION, LEGACY_VERSION):
        if entry['sha256'] == hashlib.sha256(_manifest(version)).hexdigest():
            return version
    raise ValueError('registered trigger material manifest differs from its bound version')


def material(version=VERSION):
    if version not in (VERSION, LEGACY_VERSION):
        raise ValueError('unsupported registered trigger material version')
    returned = '    set_variable = { name = ck3rt_mod_returned value = 1 }\n' if version == VERSION else ''
    effect = f'''ck3rt_event_open_registered_effect = {{
    culture:castilian = {{ save_scope_as = castilian }}
    culture:catalan = {{ save_scope_as = catalan }}
    culture:occitan = {{ save_scope_as = occitan }}
    culture:andalusian = {{ save_scope_as = andalusian }}
    trigger_event = {EVENT_ID}
    set_global_variable = {{ name = ck3rt_registered_open_actor value = this }}
    set_global_variable = {{ name = ck3rt_registered_open_epoch value = var:ck3rt_bound_epoch }}
    set_global_variable = {{ name = ck3rt_registered_open_request value = var:ck3rt_last_req }}
    debug_log = "ck3rt_registered_open_return"
    remove_global_variable = ck3rt_registered_open_actor
    remove_global_variable = ck3rt_registered_open_epoch
    remove_global_variable = ck3rt_registered_open_request
{returned}}}
'''
    line = (f"ck3rt> v=1 kind={KIND} event={EVENT_ID} "
            "epoch=[GetGlobalVariable('ck3rt_registered_open_epoch').GetValue|0] "
            "req=[GetGlobalVariable('ck3rt_registered_open_request').GetValue|0] "
            "root_id=[GetGlobalVariable('ck3rt_registered_open_actor').Char.GetID]")
    encoding = 'utf-8-sig' if version == VERSION else 'utf-8'
    result = {'common/scripted_effects/ck3rt_registered_open.txt': effect.encode(encoding),
              MANIFEST: _manifest(version)}
    for language in ('english', 'simp_chinese'):
        result[f'localization/{language}/ck3rt_registered_open_l_{language}.yml'] = (
            f'\ufeffl_{language}:\n ck3rt_registered_open_return:0 "{line}"\n').encode('utf-8')
    return result


def _material_hash(material_files):
    hashes = {name: hashlib.sha256(raw).hexdigest() for name, raw in material_files.items()}
    return hashlib.sha256(json.dumps(hashes, sort_keys=True).encode('utf-8')).hexdigest()


def adapter_hash():
    return _material_hash(material())


def prepared_adapter(catalog_path):
    root = Path(catalog_path).parent
    for name, expected in material().items():
        with (root / name).open('rb') as stream:
            if stream.read(len(expected) + 1) != expected:
                raise ValueError('registered trigger material changed')
    return adapter_hash()


def prepared_trigger(catalog_path, event_id, event_ids, *, registered=False):
    from runtime_generic_event import MANIFEST as GENERIC_MANIFEST
    root = Path(catalog_path).parent
    source = (root / GENERIC_MANIFEST).read_bytes()
    expected = prepared_material(event_ids, source, registered=registered)
    if PREPARED_MANIFEST not in expected:
        raise ValueError('no named debug events were selected at preparation')
    manifest = json.loads(expected[PREPARED_MANIFEST])
    if event_id not in manifest['events']:
        raise ValueError('event_id was not selected at preparation')
    for name, raw in expected.items():
        with (root / name).open('rb') as stream:
            if stream.read(len(raw) + 1) != raw:
                raise ValueError('prepared named trigger material changed')
    return _material_hash(expected), manifest['events'][event_id], manifest['source_sha256']


def operation_id(context):
    from runtime_generic_event import digest_valid
    from runtime_generic_event_source import MAX_WIRE

    generic = context.get('generic_adapter_sha256')
    registered = context.get('registered_adapter_sha256')
    if 'trigger_definition_id' in context:
        ordinal = context['trigger_definition_id']
        if (context.get('operation') != 'event_open'
                or type(context.get('event_id')) is not str or re.fullmatch(_EVENT_TOKEN, context['event_id']) is None
                or type(ordinal) is not int or not 0 < ordinal <= MAX_WIRE
                or registered is not None or not digest_valid(generic)
                or not digest_valid(context.get('adapter_sha256'))):
            raise ValueError('named trigger requires its prepared source definition')
        return PREPARED_OPERATION
    if (context.get('operation') != 'event_open' or context.get('event_id') != EVENT_ID
            or context.get('adapter_sha256') != adapter_hash()
            or not ((generic is None and registered == stock_adapter_hash())
                    or (registered is None and digest_valid(generic)))):
        raise ValueError('registered trigger requires the selected event material')
    return OPERATION


def _parse(raw):
    match = _MARKER.search(raw) if '\n' not in raw and '\r' not in raw else None
    if match:
        return dict(zip(('epoch', 'req', 'root_id'), map(int, match.groups())))
    return None


def _parse_prepared(raw):
    match = _PREPARED_MARKER.search(raw) if '\n' not in raw and '\r' not in raw else None
    if match:
        event_id, ordinal, epoch, req, root_id = match.groups()
        return {'event_id': event_id, 'definition_id': int(ordinal),
                'epoch': int(epoch), 'req': int(req), 'root_id': int(root_id)}
    return None


def project(captures, request):
    from runtime_event import _frames
    from runtime_generic_event import ADAPTER_ID as GENERIC_ADAPTER

    unknown = {'status': 'UNKNOWN', 'selection_authority': False}
    try:
        context = request['event_context']
        prepared = operation_id(context) == PREPARED_OPERATION
        returned = _frames(captures, request, parser=_parse_prepared if prepared else _parse)
        if len(returned) != 1:
            return {**unknown, 'reason': 'original trigger return not observed exactly once'}
        if prepared:
            event = returned[0][0]
            ordinal = context['trigger_definition_id']
            if event['event_id'] != context['event_id'] or event['definition_id'] != ordinal:
                return {**unknown, 'reason': 'native trigger return differs from the original prepared definition'}
        return {'status': 'TRIGGERED', 'trigger_returned': True, 'trigger_event_id': context['event_id'],
                'request_id': request['request_id'],
                'adapter_id': GENERIC_ADAPTER if 'generic_adapter_sha256' in context else ADAPTER_ID,
                'adapter_sha256': context['adapter_sha256'],
                'selection_authority': False, 'source_evidence': [returned[0][1]]}
    except (KeyError, ValueError, TypeError) as exc:
        return {**unknown, 'reason': str(exc)}
