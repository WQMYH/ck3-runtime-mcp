"""Prepared source binding and original-request receipts for generic native events."""

from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import re

import runtime_generic_event_material as material
import runtime_generic_event_source as source
import runtime_stock_event


ADAPTER_ID = 'runtime.generic.character.v1'
CODE = source.ADAPTER_CODE
KIND = source.KIND
SELECT_OPERATION = 'runtime.event.select_generic'
MANIFEST = 'runtime_generic_event_manifest.json'
GUIS = 'common/scripted_guis/ck3rt_generic_event.txt'
EFFECT = 'common/scripted_effects/ck3rt_generic_event.txt'
VERSION = 'runtime-core-v12'
_HEX = re.compile(r'[0-9a-f]{64}\Z')
_STAGE = re.compile(r'ck3rt> v=1 kind=generic_event_stage definition=([0-9]{1,10}) nonce=([0-9]{1,10})'
                    r' ordinal=([0-9]{1,10}) root_id=([0-9]{1,10}) req=([0-9]{1,10})'
                    r' epoch=([0-9]{1,10}) stage=([2-5])\s*\Z')


def digest_valid(value):
    return isinstance(value, str) and _HEX.fullmatch(value) is not None


def registered_source(manifest):
    files = manifest['files']
    return (files.get(runtime_stock_event.EVENTS, {}).get('original_sha256') == runtime_stock_event.ORIGINAL_SHA256
            and any(row['event_id'] == runtime_stock_event.EVENT_ID for row in manifest['definitions'].values()))


def scripted_effects():
    return material.arm_effect() + source.stage_effects().encode('utf-8')


def definition():
    positive = {'type': 'integer', 'min': 1, 'max': source.MAX_WIRE}
    nonnegative = {'type': 'integer', 'min': 0, 'max': source.MAX_WIRE - 1}
    return {'id': SELECT_OPERATION, 'entry_code': 207, 'effect': material.ARM_EFFECT,
            'parameters': {'definition': positive, 'nonce': positive, 'ordinal': nonnegative,
                           'index': nonnegative, 'count': positive},
            'assertions': [{'field': 'event_dispatch_returned', 'op': 'eq', 'value': True}]}


def read_inventory(root):
    if not isinstance(root, str) or not Path(root).is_absolute():
        raise ValueError('event_source_root requires an absolute source root')
    root = Path(root).resolve(strict=True)
    events = root / 'events'
    if not events.is_dir():
        raise ValueError('event_source_root has no events directory')
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in sorted(events.rglob('*.txt')) if path.is_file()}


def render(inventory, window, *, stock_events=None, big_window_original=None, letter_window_original=None):
    import runtime_big_event_window as big
    import runtime_letter_event_window as letter
    enabled_letter = letter_window_original is not None
    enabled_big = big_window_original is not None
    stock = stock_events is not None
    inputs = dict(inventory)
    if stock:
        original = inputs.get(runtime_stock_event.EVENTS)
        if original is not None and runtime_stock_event.patch_events(original) != stock_events:
            raise ValueError('active registered event source differs from its prepared registration')
        inputs[runtime_stock_event.EVENTS] = stock_events
    overlays, report = source.render(inputs, excluded_events=(runtime_stock_event.EVENT_ID,) if stock else (), big_window=enabled_big, letter_window=enabled_letter)
    option_count = max(report['default_window_max_options'], report.get('big_window_max_options', 0), report.get('letter_window_max_options', 0))
    if not option_count:
        return {}
    definitions = {str(row['definition_ordinal']): {'event_id': row['event_id'], 'window': row['window'],
                                                 'option_count': row['option_count'], 'source': row['path']}
                   for row in report['definitions'] if row['eligible']}
    manifest = {'version': 2, 'stock': stock, 'option_count': option_count, 'definitions': definitions,
                'files': {name: {key: item[key] for key in ('original_sha256', 'generated_sha256')}
                          for name, item in report['files'].items() if name in overlays}}
    if enabled_big:
        manifest['version'] = 3
        manifest['extra_windows'] = {big.WINDOW: {'original_sha256': big.ORIGINAL_SHA256}}
    if enabled_letter:
        manifest['version'] = 4
        manifest.setdefault('extra_windows', {})[letter.WINDOW] = {'original_sha256': letter.ORIGINAL_SHA256}
    if stock:
        manifest['registered_source'] = report['files'][runtime_stock_event.EVENTS]
    raw = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + '\n').encode('utf-8')
    digest = sha256(raw).hexdigest()
    extra = {}
    if enabled_big:
        extra[big.WINDOW] = big.render_window(big_window_original, option_count=option_count, manifest_sha256=digest)
    if enabled_letter:
        extra[letter.WINDOW] = letter.render_window(letter_window_original, option_count=option_count, manifest_sha256=digest)
    return {**overlays, **extra, MANIFEST: raw, GUIS: material.scripted_guis(), EFFECT: scripted_effects(),
            material.WINDOW: material.render_window(window, option_count=option_count,
                                                     manifest_sha256=digest, stock=stock)}


def _original_stock(raw, entry):
    if sha256(raw).hexdigest() != entry['generated_sha256']:
        raise ValueError('generated registered source differs')
    chunks = []
    cursor = shift = 0
    for insertion in entry['insertions']:
        start = insertion['original_offset'] + shift
        length = insertion['length']
        end = start + length
        if (not cursor <= start < end <= len(raw)
                or sha256(raw[start:end]).hexdigest() != insertion['sha256']):
            raise ValueError('registered source insertion differs')
        chunks.append(raw[cursor:start])
        cursor = end
        shift += length
    chunks.append(raw[cursor:])
    restored = b''.join(chunks)
    if sha256(restored).hexdigest() != runtime_stock_event.EVENTS_SHA256:
        raise ValueError('original registered source differs')
    return restored


def prepared_adapter(catalog_path, *, stock, restore_stock=False, require_registered_source=False):
    root = Path(catalog_path).parent
    raw = (root / MANIFEST).read_bytes()
    manifest = json.loads(raw)
    if manifest['version'] not in (1, 2, 3, 4) or manifest['stock'] is not stock:
        raise ValueError('prepared generic event manifest differs')
    if require_registered_source and not registered_source(manifest):
        raise ValueError('prepared generic source does not contain the registered debug trigger target')
    digest = sha256(raw).hexdigest()
    if manifest['version'] == 3:
        import runtime_big_event_window as big
        if manifest.get('extra_windows') != {big.WINDOW: {'original_sha256': big.ORIGINAL_SHA256}}:
            raise ValueError('prepared extra native window contract differs')
        big.restore_window((root / big.WINDOW).read_bytes(), option_count=manifest['option_count'], manifest_sha256=digest)
    elif manifest['version'] == 4:
        import runtime_big_event_window as big
        import runtime_letter_event_window as letter
        windows = manifest.get('extra_windows', {})
        allowed = {m.WINDOW: m for m in (big, letter)}
        if (letter.WINDOW not in windows or not set(windows) <= set(allowed)
                or any(entry != {'original_sha256': allowed[name].ORIGINAL_SHA256} for name, entry in windows.items())):
            raise ValueError('prepared letter window contract differs')
        for name in windows:
            allowed[name].restore_window((root / name).read_bytes(), option_count=manifest['option_count'], manifest_sha256=digest)
    elif 'extra_windows' in manifest:
        raise ValueError('legacy manifest cannot declare extra native windows')
    base = material.restore_window((root / material.WINDOW).read_bytes(), option_count=manifest['option_count'],
                                   manifest_sha256=digest, stock=stock)
    effects = material.arm_effect() if manifest['version'] == 1 else scripted_effects()
    if (root / GUIS).read_bytes() != material.scripted_guis() or (root / EFFECT).read_bytes() != effects:
        raise ValueError('prepared generic event dispatch differs')
    stock_events = (_original_stock((root / runtime_stock_event.EVENTS).read_bytes(), manifest['registered_source'])
                    if restore_stock else None)
    return digest, base, stock_events


def observation(header, rows, expected_digest):
    if header['manifest'] != expected_digest:
        raise ValueError('loaded generic event manifest differs from original request')
    ordinals = Counter(row['ordinal'] for row in rows)
    options = []
    for row in rows:
        ordinal = row['ordinal']
        option = {'index': row['index'], 'valid': row['valid']}
        if ordinal >= 0 and ordinals[ordinal] == 1:
            option.update(ordinal=ordinal, key=f'option:{ordinal}')
        options.append(option)
    return {'adapter_id': ADAPTER_ID, 'adapter_sha256': expected_digest,
            'definition_id': header['definition'], 'nonce': header['nonce'], 'occurrence_id': header['nonce'],
            'root_id': header['root_id'], 'model_consistency': 'SOURCE_STAMPED_OCCURRENCE',
            'selection_authority': (len(rows) == header['count']
                                    and any(option['valid'] and 'key' in option for option in options)),
            'options': options}


def arguments(selection):
    return {'definition': selection['definition_id'], 'nonce': selection['nonce'],
            'ordinal': selection['option_ordinal'], 'index': selection['index'], 'count': selection['option_count']}


def parse_stage(raw):
    match = _STAGE.search(raw)
    if match is None:
        return None
    values = dict(zip(source.WIRE_FIELDS, map(int, match.groups())))
    if (not 0 < values['root_id'] < 2**32
            or any(not 0 < values[key] <= source.MAX_WIRE for key in ('definition', 'nonce', 'req', 'epoch'))
            or not 0 <= values['ordinal'] < source.MAX_WIRE):
        raise ValueError('invalid generic event stage identity')
    return values


def validate_result(captures, request):
    from runtime_event import IDENTITY, _frames

    result = {'status': 'UNKNOWN', 'stage': 'unobserved', 'body_returned': False, 'pending': True,
              'native_select_observed': False, 'window_closed': None, 'mutation_replayed': False}
    try:
        selection = request['event_selection']
        if (selection['adapter_id'] != ADAPTER_ID
                or selection['adapter_sha256'] != request['event_context']['generic_adapter_sha256']
                or any(selection[key] != request[key] for key in IDENTITY)
                or selection['root_id'] != request['actor']['id']):
            raise ValueError('original generic selection binding differs')
        stages, evidence = [], []
        for frame, record in _frames(captures, request, parser=parse_stage):
            if (frame['definition'] != selection['definition_id'] or frame['nonce'] != selection['nonce']
                    or frame['ordinal'] != selection['option_ordinal']):
                raise ValueError('native receiver differs from selected source occurrence or option')
            if frame['stage'] != len(stages) + 2:
                raise ValueError('generic native stages are incomplete or out of order')
            stages.append(frame['stage'])
            evidence.append(record)
        names = {2: 'claimed', 3: 'dispatched', 4: 'body_entered', 5: 'body_returned'}
        result.update(stage=names[stages[-1]] if stages else 'unobserved', source_evidence=evidence,
                      native_select_observed=4 in stages)
        if stages == [2, 3, 4, 5]:
            result.update(status='COMPLETED', body_returned=True, pending=False,
                          result=selection['option_ordinal'] + 1)
    except (KeyError, TypeError, ValueError) as error:
        result['reason'] = str(error)
    return result
