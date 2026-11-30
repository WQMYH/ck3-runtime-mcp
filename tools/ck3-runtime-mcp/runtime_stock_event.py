"""Registration of the shipped global_culture.0005 character event."""

from functools import cache
from hashlib import sha256
import json
from pathlib import Path

import runtime_native_event


ADAPTER_ID = 'runtime.registered.global_culture.0005.v1'
CODE = 2
EVENT_ID = 'global_culture.0005'
OPTION = 'global_culture.0005.a'
SELECT_OPERATION = 'runtime.event.select_registered'
WINDOW = runtime_native_event.WINDOW
EVENTS = 'events/global_culture_events.txt'
MANIFEST = 'runtime_stock_event_manifest.json'
ORIGINAL_SHA256 = 'af85fb3ef6049dd7112bcd2255e2a0f33b6b5b58dbc0b415625b6b8df239e32c'
EVENTS_SHA256 = 'c5b44e2f7767bde2c5e995b387f1b05febf5d694a74f5f3eb050a957c80efc34'
WIRE_MAX = 2**31 - 1
_WINDOW_SHA256 = 'c412c7dcd2aa4b3f335fe1e38b9210fcb313b9cc40d67acd35f00b83f41f8498'
_SCOPE = 'EventWindowData.GetScope'
_ROOT = 'GuiScope.SetRoot(GetPlayer.MakeScope).End'


def _set(name, value):
    return f'set_global_variable = {{ name = ck3rt_gc5_{name} value = {value} }}'


def _armed_guard():
    return ('exists = global_var:ck3rt_gc5_actor this = global_var:ck3rt_gc5_actor '
            'has_variable = ck3rt_bound_epoch has_variable = ck3rt_last_req '
            'var:ck3rt_bound_epoch = global_var:ck3rt_gc5_epoch '
            'global_var:ck3rt_gc5_request = var:ck3rt_last_req '
            'global_var:ck3rt_gc5_nonce > 0 global_var:ck3rt_gc5_index = 0')


def _report(*, stage, result, nonce):
    fields = (('epoch', 'var:ck3rt_bound_epoch'), ('nonce', nonce),
              ('req', 'var:ck3rt_last_req'), ('index', '0'), ('valid', '1'),
              ('stage', stage), ('result', result), ('actor', 'this'))
    return '\n            '.join(_set('report_' + key, value) for key, value in fields)


def patch_events(original):
    """Insert registration into the exact source file; preserve its other events."""
    if sha256(original).hexdigest() != ORIGINAL_SHA256:
        raise ValueError('registered original event source differs')
    nl = b'\r\n' if b'\r\n' in original else b'\n'
    block = nl.join(line.encode() for line in (
        'global_culture.0005 = {', '\ttype = character_event',
        '\ttitle = global_culture.0005.t', '\tdesc = global_culture.0005.desc',
        '\ttheme = culture_change', '', '\toption = {',
        '\t\tname = global_culture.0005.a', '\t}', '}'))
    if original.count(block) != 1:
        raise ValueError('registered event shape differs')
    immediate = f'''immediate = {{
        save_scope_as = ck3rt_gc5_receiver
        save_scope_value_as = {{ name = ck3rt_gc5_adapter value = 2 }}
        save_scope_value_as = {{ name = ck3rt_gc5_nonce value = 0 }}
        save_scope_value_as = {{ name = ck3rt_gc5_consumed value = 0 }}
        if = {{ limit = {{ NOT = {{ exists = global_var:ck3rt_gc5_counter }} }}
            {_set('counter', '0')}
        }}
        if = {{ limit = {{ exists = global_var:ck3rt_gc5_counter
            global_var:ck3rt_gc5_counter >= 0 global_var:ck3rt_gc5_counter < {WIRE_MAX} }}
            change_global_variable = {{ name = ck3rt_gc5_counter add = 1 }}
            save_scope_value_as = {{ name = ck3rt_gc5_nonce value = global_var:ck3rt_gc5_counter }}
            debug_log = "ck3rt-stock> event=global_culture.0005 nonce=[GetGlobalVariable('ck3rt_gc5_counter').GetValue|0]"
        }}
    }}'''
    body = f'''hidden_effect = {{
        if = {{ limit = {{ exists = scope:ck3rt_gc5_receiver this = scope:ck3rt_gc5_receiver
        exists = scope:ck3rt_gc5_nonce scope:ck3rt_gc5_nonce > 0
        scope:ck3rt_gc5_adapter = 2 scope:ck3rt_gc5_consumed = 0
        {_armed_guard()}
        scope:ck3rt_gc5_nonce = global_var:ck3rt_gc5_nonce
        global_var:ck3rt_gc5_stage = 3 }}
            {_set('stage', '4')}
            {_report(stage='4', result='1', nonce='scope:ck3rt_gc5_nonce')}
            debug_log = "ck3rt_gc5_stage_line"
        }}
        # Every actual option body, including manual selection, retires this scope token.
        save_scope_value_as = {{ name = ck3rt_gc5_consumed value = 1 }}
    }}'''
    start = original.index(block)
    before_option = start + block.index(nl + b'\toption = {')
    option = b'\t\tname = global_culture.0005.a'
    after_option = start + block.index(option) + len(option)
    return (original[:before_option] + ('\n\t' + immediate + '\n').encode().replace(b'\n', nl)
            + original[before_option:after_option] + ('\n\t\t' + body).encode().replace(b'\n', nl)
            + original[after_option:])


def _gui(name):
    return f"GetScriptedGui('{_gui_name(name)}')"


def _local_value(name):
    return f"{_SCOPE}.GetValue('ck3rt_gc5_{name}')"


def _occurrence():
    receiver = f"{_SCOPE}.sC('ck3rt_gc5_receiver')"
    return runtime_native_event._and(
        receiver + '.IsValid', f'EqualTo_uint32({receiver}.GetID, GetPlayer.GetID)',
        f"EqualTo_CFixedPoint({_local_value('adapter')}, '(CFixedPoint)2')",
        f"EqualTo_CFixedPoint({_local_value('consumed')}, '(CFixedPoint)0')",
        f"GreaterThan_CFixedPoint({_local_value('nonce')}, '(CFixedPoint)0')")


def _suffix():
    nonce = f"IntToString(FixedPointToInt({_local_value('nonce')}))"
    return f"Select_CString({_occurrence()}, Concatenate(' adapter=2 nonce=', {nonce}), '')"


def _window_states():
    nonce = "GetGlobalVariable('ck3rt_gc5_nonce').GetValue"
    row = ['GetPlayer.IsValid', 'EventWindow.IsOnTop', _occurrence(),
           f"EqualTo_CFixedPoint({_local_value('nonce')}, {nonce})",
           "EqualTo_int32(GetDataModelSize(EventWindowData.GetOptions), '(int32)1')",
           "EqualTo_int32(PdxGuiWidget.GetIndexInDataModel, '(int32)0')", 'EventOption.IsValid']
    states = []
    for name in ('claim', 'ready', 'select'):
        callback = 'EventOption.Select' if name == 'select' else f'{_gui(name)}.Execute({_ROOT})'
        guard = runtime_native_event._and(*row, f'{_gui(name)}.IsValid({_ROOT})')
        states.append(f'''state = {{
    name = ck3rt_gc5_{name}
    duration = 0.01
    trigger_when = "[{guard}]"
    on_start = "[{callback}]"
}}''')
    return '\n'.join(states)


def _window(raw, *, restore=False):
    source = raw.decode('utf-8-sig')
    nl = '\r\n' if '\r\n' in source else '\n'
    for header in (True, False):
        ordinary = runtime_native_event._states(header).replace('\n', nl)
        registered = runtime_native_event._states(header, suffix=_suffix())
        if not header:
            registered += '\n' + _window_states()
        registered = registered.replace('\n', nl)
        old, new = (registered, ordinary) if restore else (ordinary, registered)
        if source.count(old) != 1:
            raise ValueError('native event observer seam changed')
        source = source.replace(old, new, 1)
    return source.encode('utf-8-sig' if raw.startswith(b'\xef\xbb\xbf') else 'utf-8')


def _scripted_guis():
    result = []
    for name, stage, after in (('claim', 1, '2'), ('ready', 2, '3'), ('select', 3, None)):
        guard = _armed_guard() + f' global_var:ck3rt_gc5_stage = {stage}'
        effect = ''
        if after:
            effect = f'''
    effect = {{ if = {{ limit = {{ {guard} }}
            {_set('stage', after)}
            {_report(stage=after, result='0', nonce='global_var:ck3rt_gc5_nonce')}
            debug_log = "ck3rt_gc5_stage_line"
    }} }}'''
        result.append(f'{_gui_name(name)} = {{\n    scope = character\n    is_valid = {{ {guard} }}{effect}\n}}\n')
    return '\n'.join(result)


def _gui_name(name):
    return f'ck3rt_gc5_{name}_gui'


def _assets():
    effect = f'''ck3rt_event_select_registered_effect = {{
    if = {{ limit = {{ OR = {{
        NOT = {{ exists = global_var:ck3rt_gc5_stage }}
        global_var:ck3rt_gc5_stage = 4
        NOT = {{ global_var:ck3rt_gc5_epoch = var:ck3rt_bound_epoch }}
    }} }}
        {_set('actor', 'this')}
        {_set('epoch', 'var:ck3rt_bound_epoch')}
        {_set('nonce', '$nonce$')}
        {_set('request', 'var:ck3rt_last_req')}
        {_set('index', '$index$')}
        {_set('stage', '1')}
    }}
    set_variable = {{ name = ck3rt_mod_returned value = 1 }}
}}
'''
    manifest = {'adapter_id': ADAPTER_ID, 'code': CODE, 'event_id': EVENT_ID,
                'option': {'key': OPTION, 'index': 0}, 'window': WINDOW, 'events': EVENTS,
                'original_sha256': ORIGINAL_SHA256}
    assets = {MANIFEST: (json.dumps(manifest, sort_keys=True) + '\n').encode(),
              'common/scripted_effects/ck3rt_stock_event.txt': effect.encode('utf-8-sig'),
              'common/scripted_guis/ck3rt_stock_event.txt': _scripted_guis().encode('utf-8-sig')}
    fields = ' '.join(
        "root_id=[GetGlobalVariable('ck3rt_gc5_report_actor').Char.GetID]" if key == 'root_id'
        else f"{key}=[GetGlobalVariable('ck3rt_gc5_report_{key}').GetValue|0]"
        for key in ('epoch', 'nonce', 'root_id', 'req', 'index', 'valid', 'stage', 'result'))
    for language in ('english', 'simp_chinese'):
        assets[f'localization/{language}/ck3rt_stock_event_l_{language}.yml'] = (
            f'\ufeffl_{language}:\n'
            f' ck3rt_gc5_stage_line:0 "ck3rt> v=1 kind=event_stage adapter=2 {fields}"\n').encode()
    return assets


@cache
def _hashes():
    return {WINDOW: _WINDOW_SHA256, EVENTS: EVENTS_SHA256,
            **{path: sha256(raw).hexdigest() for path, raw in _assets().items()}}


@cache
def adapter_hash():
    return sha256(json.dumps(_hashes(), sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _verify(material):
    if {path: sha256(raw).hexdigest() for path, raw in material.items()} != _hashes():
        raise ValueError('registered stock event material differs')


def material(window, source):
    payload = {**_assets(), WINDOW: _window(window), EVENTS: patch_events(source)}
    _verify(payload)
    return payload


def prepared_adapter(catalog_path, *, window=None, events=None):
    root = Path(catalog_path).parent
    restored = {WINDOW: window, EVENTS: events}
    payload = {path: restored[path] if restored.get(path) is not None else (root / path).read_bytes()
               for path in _hashes()}
    _verify(payload)
    return adapter_hash(), _window(payload[WINDOW], restore=True)
