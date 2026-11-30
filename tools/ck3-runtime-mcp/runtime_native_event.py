"""Read the current native character-event option model."""
from functools import cache
import hashlib
import json
import re


OPERATION = 'runtime.event.observe_current'
ADAPTER_ID = 'runtime.native.character.v1'
KIND = 'native_event_model'
WINDOW = 'gui/event_windows/character_event.gui'
ORIGINAL_SHA256 = 'b0c3efdd81d08e4682c6bdfa9c4fff76351083359b642e9420b8b9d389c6f2e9'
WINDOW_SHA256 = 'd7123f674f233353de59485b799e1c8a0297c829ede2ddc01ba27b5568af8c4f'
_MAILBOX = 'ck3rt_native_event_row'
_ROOT = 'GuiScope.SetRoot(GetPlayer.MakeScope).End'
_FRAME = re.compile(r'ck3rt> v=1 kind=native_event_model epoch=([0-9]{1,10}) req=([0-9]{1,10})'
                    r' index=(-1|[0-9]{1,10}) count=([0-9]{1,10}) valid=([01])'
                    r'(?: adapter=([23]) nonce=([0-9]{1,10})'
                    r'(?: definition=([0-9]{1,10}) ordinal=(-2|-1|[0-9]{1,10}) manifest=([0-9a-f]{64})'
                    r'(?: window=(big_event_window|letter_event))?)?)?'
                    r' root_id=([0-9]{1,10})\s*\Z')
_WIRE_MAX = 2**31 - 1


def _integer(field):
    return (f"FixedPointToInt(GetGlobalVariable('ck3rt_native_event_{field}')"
            ".GetValueWithDefault('(CFixedPoint)-2'))")


def _guard():
    return ('exists = global_var:ck3rt_native_event_actor this = global_var:ck3rt_native_event_actor '
            'has_variable = ck3rt_bound_epoch var:ck3rt_bound_epoch = global_var:ck3rt_native_event_epoch '
            'has_variable = ck3rt_last_req var:ck3rt_last_req = global_var:ck3rt_native_event_req '
            'global_var:ck3rt_native_event_cursor >= -1')


def _and(*parts):
    expression = parts[-1]
    for part in reversed(parts[:-1]):
        expression = f'And({part}, {expression})'
    return expression


def _states(header, *, suffix=None):
    index = "'(int32)-1'" if header else 'PdxGuiWidget.GetIndexInDataModel'
    count = 'GetDataModelSize(EventWindowData.GetOptions)'
    cursor = _integer('cursor')
    gui = "GetScriptedGui('ck3rt_native_event_report_gui')"
    current = _and('GetPlayer.IsValid', 'EventWindow.IsOnTop', f'{gui}.IsValid({_ROOT})',
                   f'EqualTo_int32({cursor}, {index})')
    wire = "'v=1 kind=native_event_model'"
    for field, value in (
        ('epoch', f"IntToString({_integer('epoch')})"), ('req', f"IntToString({_integer('req')})"),
        ('index', f'IntToString({index})'), ('count', f'IntToString({count})'),
        ('valid', "'0'" if header else "Select_CString(EventOption.IsValid, '1', '0')"),
    ):
        wire = f"Concatenate({wire}, Concatenate(' {field}=', {value}))"
    if suffix is not None:
        wire = f'Concatenate({wire}, {suffix})'
    exact = f"EqualTo_string(GetVariableSystem.Get('{_MAILBOX}'), {wire})"
    last = f"EqualTo_int32({count}, Add_int32({index}, '(int32)1'))"
    role = 'header' if header else 'row'
    callbacks = (
        ('capture', _and(current, f'Not({exact})'), f"GetVariableSystem.Set('{_MAILBOX}', {wire})"),
        ('emit', _and(current, exact, f'Not({last})'), f'{gui}.Execute({_ROOT})'),
        ('finish', _and(current, exact, last),
         f"GetScriptedGui('ck3rt_native_event_finish_gui').Execute({_ROOT})"),
    )
    return '\n'.join(f'''state = {{
    name = ck3rt_native_event_{role}_{name}
    duration = 0.01
    trigger_when = "[{condition}]"
    on_start = "[{callback}]"
}}''' for name, condition, callback in callbacks)


def render_window(original):
    """Insert observers into the shipped window and its actual option row."""
    if hashlib.sha256(original).hexdigest() != ORIGINAL_SHA256:
        raise ValueError('original character event GUI version differs')
    source = original.decode('utf-8-sig')
    newline = '\r\n' if '\r\n' in source else '\n'
    root = 'datacontext = "[EventWindow.AccessEventWindowData]"'
    row = 'button_eventoption = {}'
    if (source.count(root) != 1 or source.count(row) != 1
            or 'name = "option_grid"' not in source
            or 'datamodel = "[EventWindowData.GetOptions]"' not in source):
        raise ValueError('original character event GUI anchors changed')
    source = source.replace(root, root + newline + _states(True).replace('\n', newline))
    source = source.replace(row, 'button_eventoption = {' + newline + _states(False).replace('\n', newline)
                            + newline + '}')
    return source.encode('utf-8-sig' if original.startswith(b'\xef\xbb\xbf') else 'utf-8')


def _assets():
    effect = '''ck3rt_event_observe_current_effect = {
    ck3rt_event_observe_effect = yes
    set_global_variable = { name = ck3rt_native_event_actor value = this }
    set_global_variable = { name = ck3rt_native_event_epoch value = var:ck3rt_bound_epoch }
    set_global_variable = { name = ck3rt_native_event_req value = var:ck3rt_last_req }
    set_global_variable = { name = ck3rt_native_event_cursor value = -1 }
}
'''
    guard = _guard()
    reports = []
    for kind in ('report', 'finish'):
        finish = ('set_global_variable = { name = ck3rt_native_event_cursor value = -2 }'
                  if kind == 'finish' else '')
        reports.append(f'''ck3rt_native_event_{kind}_gui = {{
    scope = character
    is_valid = {{ {guard} }}
    effect = {{
        if = {{ limit = {{ {guard} }}
            debug_log = "ck3rt> [GetVariableSystem.Get('{_MAILBOX}')] root_id=[GetGlobalVariable('ck3rt_native_event_actor').Char.GetID]"
            {finish}
        }}
    }}
}}
''')
    manifest = {'adapter_id': ADAPTER_ID, 'window': WINDOW, 'original_sha256': ORIGINAL_SHA256,
                'window_sha256': WINDOW_SHA256, 'occurrence_identity': None}
    return {
        'runtime_native_event_manifest.json': (json.dumps(manifest, sort_keys=True) + '\n').encode(),
        'common/scripted_effects/ck3rt_native_event.txt': effect.encode('utf-8-sig'),
        'common/scripted_guis/ck3rt_native_event.txt': '\n'.join(reports).encode('utf-8-sig'),
    }


def material(window):
    if hashlib.sha256(window).hexdigest() != WINDOW_SHA256:
        raise ValueError('generated native character event GUI changed')
    return {**_assets(), WINDOW: window}


@cache
def adapter_hash():
    digest = hashlib.sha256(WINDOW_SHA256.encode())
    for name, content in sorted(_assets().items()):
        digest.update(name.encode())
        digest.update(b'\0')
        digest.update(content)
    return digest.hexdigest()


def prepared_adapter(catalog_path, *, base_window=None):
    root = catalog_path.parent
    expected = material((root / WINDOW).read_bytes() if base_window is None else base_window)
    for path, content in expected.items():
        if path != WINDOW and (root / path).read_bytes() != content:
            raise ValueError('prepared native character event material differs')
    return adapter_hash()


def parse_frame(raw):
    match = _FRAME.search(raw)
    if match is None:
        return None
    epoch, req, index, count, valid, adapter, nonce, definition, ordinal, manifest, window, root = match.groups()
    epoch, req, index, count, valid, root = map(int, (epoch, req, index, count, valid, root))
    if not (0 < epoch <= _WIRE_MAX and 0 < req <= _WIRE_MAX and 0 < root < 2**32
            and 0 <= count <= _WIRE_MAX and index < count and (index != -1 or not valid)):
        raise ValueError('invalid native event model coordinates')
    frame = {'epoch': epoch, 'req': req, 'index': index, 'count': count, 'valid': bool(valid), 'root_id': root}
    if adapter is not None:
        if not 0 < int(nonce) <= _WIRE_MAX:
            raise ValueError('invalid source-stamped occurrence nonce')
        frame.update(adapter=int(adapter), nonce=int(nonce))
    if adapter == '3':
        if definition is None or not 0 < int(definition) <= _WIRE_MAX:
            raise ValueError('missing or invalid generic event definition')
        ordinal = int(ordinal)
        if not (ordinal == -1 if index == -1 else ordinal == -2 or 0 <= ordinal < _WIRE_MAX):
            raise ValueError('invalid generic event option ordinal')
        frame.update(definition=int(definition), ordinal=ordinal, manifest=manifest)
        if window is not None:
            frame['window'] = window
    elif definition is not None:
        raise ValueError('generic event fields attached to a different adapter')
    return frame


def project(captures, request):
    from runtime_event import IDENTITY, _frames
    import runtime_generic_event
    import runtime_stock_event

    result = {**{key: request[key] for key in IDENTITY}, 'request_id': request['request_id'],
              'adapter_id': ADAPTER_ID, 'adapter_sha256': adapter_hash(), 'window': 'character_event',
              'status': 'UNKNOWN', 'occurrence_id': None, 'selection_authority': False}
    try:
        if request['event_context']['native_adapter_sha256'] != adapter_hash():
            raise ValueError('original native observer material differs')
        model = {}
        for frame, record in _frames(captures, request, parser=parse_frame):
            index = frame['index']
            if index in model:
                if model[index][0] != frame:
                    raise ValueError('native event model row changed')
                continue
            if index != len(model) - 1 or (model and any(frame.get(key) != model[-1][0].get(key)
                    for key in ('count', 'adapter', 'nonce', 'definition', 'manifest', 'window'))):
                raise ValueError('native event model count, occurrence or order changed')
            model[index] = (frame, record)
        if not model:
            return {**result, 'reason': 'no current character event model observed'}, None
        header = model[-1][0]
        if 'window' in header:
            result['window'] = header['window']
        count = header['count']
        options = [{'index': index, 'valid': frame['valid']} for index, (frame, _) in model.items() if index >= 0]
        result.update(option_count=count, options=options, observer_character_id=request['actor']['id'],
                      model_consistency='INDEX_AND_COUNT_ONLY',
                      source_evidence=[record for _, record in model.values()])
        if header.get('adapter') == runtime_stock_event.CODE:
            registered = request['event_context'].get('registered_adapter_sha256')
            if registered != runtime_stock_event.adapter_hash() or count != 1:
                raise ValueError('native stock model differs from its prepared registration')
            result.update(adapter_id=runtime_stock_event.ADAPTER_ID, adapter_sha256=registered,
                          event_id=runtime_stock_event.EVENT_ID, nonce=header['nonce'], occurrence_id=header['nonce'],
                          root_id=header['root_id'], model_consistency='REGISTERED_OCCURRENCE')
            if options:
                options[0]['key'] = runtime_stock_event.OPTION
        elif header.get('adapter') == runtime_generic_event.CODE:
            result.update(runtime_generic_event.observation(
                header, [frame for index, (frame, _) in model.items() if index >= 0],
                request['event_context'].get('generic_adapter_sha256')))
        if len(options) == count:
            return {**result, 'status': 'OBSERVED'}, None
        return {**result, 'reason': 'native event model scan incomplete'}, len(options) - 1
    except (KeyError, TypeError, ValueError) as error:
        return {**result, 'reason': str(error)}, None


def cursor_script(request, before):
    epoch, req = request['epoch'], request['request_id']
    return (f'if = {{ limit = {{ exists = global_var:ck3rt_native_event_actor '
            f'global_var:ck3rt_native_event_epoch = {epoch} global_var:ck3rt_native_event_req = {req} '
            f'global_var:ck3rt_native_event_cursor = {before} }} '
            f'global_var:ck3rt_native_event_actor = {{ if = {{ limit = {{ {_guard()} }} '
            f'set_global_variable = {{ name = ck3rt_native_event_cursor value = {before + 1} }} }} }} }}\n')
