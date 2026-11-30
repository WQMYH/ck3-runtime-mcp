"""Native default character-window consumer for source-stamped occurrences.

Pure bytes generation. No game, publication, source mutation or host authority.
"""
import hashlib
import re

import runtime_native_event
from runtime_generic_event_source import ADAPTER_CODE, FLAG_PREFIX, KIND, MAX_WIRE, PREFIX, STAGES, WIRE_FIELDS

SCOPE = 'EventWindowData.GetScope'
ROOT = runtime_native_event._ROOT
WINDOW = runtime_native_event.WINDOW
ARM_EFFECT = PREFIX + 'arm_effect'
UNTAGGED_ORDINAL = -2
HEADER_ORDINAL = -1
ARM_PARAMETERS = ('definition', 'nonce', 'ordinal', 'index', 'count')


def local_value(name):
    return f"{SCOPE}.GetValue('{PREFIX}{name}')"


def global_value(name):
    return f"GetGlobalVariable('{PREFIX}{name}').GetValueWithDefault('(CFixedPoint)0')"


def occurrence():
    receiver = f"{SCOPE}.sC('{PREFIX}receiver')"
    return runtime_native_event._and(
        f'{receiver}.IsValid', f'EqualTo_uint32({receiver}.GetID, GetPlayer.GetID)',
        f"GreaterThan_CFixedPoint({local_value('definition')}, '(CFixedPoint)0')",
        f"GreaterThan_CFixedPoint({local_value('nonce')}, '(CFixedPoint)0')",
        f"EqualTo_CFixedPoint({local_value('consumed')}, '(CFixedPoint)0')")


def option_flag(ordinal):
    definition = f"IntToString(FixedPointToInt({local_value('definition')}))"
    return f"Concatenate('{FLAG_PREFIX}', Concatenate({definition}, Concatenate('_', IntToString({ordinal}))))"


def native_option_tag(option_count):
    """Exactly one generated flag; ambiguous or absent flags remain unselectable."""
    if type(option_count) is not int or not 1 <= option_count <= MAX_WIRE:
        raise ValueError('option_count must be the source manifest default-window maximum')
    selected = "'(int32)-2'"
    count = "'(int32)0'"
    for ordinal in reversed(range(option_count)):
        index = f"'(int32){ordinal}'"
        has = f'EventOption.HasFlag({option_flag(index)})'
        selected = f'Select_int32({has}, {index}, {selected})'
        count = f"Add_int32(Select_int32({has}, '(int32)1', '(int32)0'), {count})"
    return f"Select_int32(EqualTo_int32({count}, '(int32)1'), {selected}, '(int32)-2')"


def suffix(*, header, tag, manifest_sha256, stock=False, big_window=False, letter_window=False):
    if not isinstance(manifest_sha256, str) or not re.fullmatch('[0-9a-f]{64}', manifest_sha256):
        raise ValueError('exact source manifest SHA256 required')
    wire = "' adapter=3'"
    for key, value in (
        ('nonce', f"FixedPointToInt({local_value('nonce')})"),
        ('definition', f"FixedPointToInt({local_value('definition')})"),
        ('ordinal', "'(int32)-1'" if header else tag),
    ):
        wire = f"Concatenate({wire}, Concatenate(' {key}=', IntToString({value})))"
    if big_window and letter_window:
        raise ValueError('one actual native window required')
    window = ' window=letter_event' if letter_window else ' window=big_event_window' if big_window else ''
    wire = f"Concatenate({wire}, ' manifest={manifest_sha256}{window}')"
    fallback = "''"
    if stock:
        import runtime_stock_event
        fallback = runtime_stock_event._suffix()
    return f"Select_CString({occurrence()}, {wire}, {fallback})"


def _guard():
    return (f'exists = global_var:{PREFIX}actor this = global_var:{PREFIX}actor '
            f'has_variable = ck3rt_bound_epoch var:ck3rt_bound_epoch = global_var:{PREFIX}epoch '
            f'has_variable = ck3rt_last_req var:ck3rt_last_req = global_var:{PREFIX}request '
            f'global_var:{PREFIX}definition > 0 global_var:{PREFIX}nonce > 0 '
            f'global_var:{PREFIX}option_ordinal >= 0 global_var:{PREFIX}index >= 0 '
            f'global_var:{PREFIX}index < global_var:{PREFIX}count')


def _line(stage):
    fields = []
    names = {'ordinal': 'option_ordinal', 'req': 'request'}
    for key in WIRE_FIELDS:
        if key == 'root_id':
            fields.append(f"root_id=[GetGlobalVariable('{PREFIX}actor').Char.GetID]")
        elif key == 'stage':
            fields.append(f'stage={stage}')
        else:
            fields.append(f"{key}=[GetGlobalVariable('{PREFIX}{names.get(key, key)}').GetValue|0]")
    return 'ck3rt> v=1 kind=' + KIND + ' ' + ' '.join(fields)


def scripted_guis():
    result = []
    for name, before, after in (('claim', 1, 2), ('dispatch', 2, 3)):
        guard = _guard() + f' global_var:{PREFIX}stage = {before}'
        result.append(f'''{PREFIX}{name}_gui = {{
    scope = character
    is_valid = {{ {guard} }}
    effect = {{ if = {{ limit = {{ {guard} }}
        set_global_variable = {{ name = {PREFIX}stage value = {after} }}
        debug_log = "{_line(after)}"
    }} }}
}}
''')
    return '\n'.join(result).encode('utf-8-sig')


def arm_effect():
    # Host already owns the slot and validates original observation/source manifest.
    # Source also refuses to replace an armed/in-flight token in the same epoch.
    body = '\n'.join(f'set_global_variable = {{ name = {PREFIX}{key} value = {value} }}'
                     for key, value in (
        ('actor', 'this'), ('epoch', 'var:ck3rt_bound_epoch'), ('request', 'var:ck3rt_last_req'),
        ('definition', '$definition$'), ('nonce', '$nonce$'), ('option_ordinal', '$ordinal$'),
        ('index', '$index$'), ('count', '$count$'), ('stage', '1')))
    return f'''{ARM_EFFECT} = {{
    if = {{ limit = {{ has_variable = ck3rt_bound_epoch has_variable = ck3rt_last_req
        OR = {{ NOT = {{ exists = global_var:{PREFIX}stage }}
            global_var:{PREFIX}stage = 0 global_var:{PREFIX}stage = 5
            NOT = {{ global_var:{PREFIX}epoch = var:ck3rt_bound_epoch }} }}
    }}
        {body}
    }}
    set_variable = {{ name = ck3rt_mod_returned value = 1 }}
}}
'''.encode('utf-8-sig')


def select_states(tag):
    row = ('GetPlayer.IsValid', 'EventWindow.IsOnTop', occurrence(), 'EventOption.IsValid',
           f"EqualTo_CFixedPoint({local_value('definition')}, {global_value('definition')})",
           f"EqualTo_CFixedPoint({local_value('nonce')}, {global_value('nonce')})",
           f"EqualTo_int32({tag}, FixedPointToInt({global_value('option_ordinal')}))",
           f"EqualTo_int32(PdxGuiWidget.GetIndexInDataModel, FixedPointToInt({global_value('index')}))",
           f"EqualTo_int32(GetDataModelSize(EventWindowData.GetOptions), FixedPointToInt({global_value('count')}))")
    states = []
    for name, gui_name in (('claim', 'claim'), ('select', 'dispatch')):
        gui = f"GetScriptedGui('{PREFIX}{gui_name}_gui')"
        guard = runtime_native_event._and(*row, f'{gui}.IsValid({ROOT})')
        # This is the explicitly selected native sequence, not an inferred promise
        # about engine callback order. Source entry requires stage3; otherwise UNKNOWN.
        native = '\n    on_start = "[EventOption.Select]"' if name == 'select' else ''
        states.append(f'''state = {{
    name = {PREFIX}{name}
    duration = 0.01
    trigger_when = "[{guard}]"
    on_start = "[{gui}.Execute({ROOT})]"{native}
}}''')
    return '\n'.join(states)


def _base_hash(stock):
    if stock:
        import runtime_stock_event
        return runtime_stock_event._hashes()[WINDOW]
    return runtime_native_event.WINDOW_SHA256


def _seams(header, tag, manifest_sha256, stock):
    old_suffix = None
    if stock:
        import runtime_stock_event
        old_suffix = runtime_stock_event._suffix()
    original = runtime_native_event._states(header, suffix=old_suffix)
    compiled = runtime_native_event._states(header, suffix=suffix(
        header=header, tag=tag, manifest_sha256=manifest_sha256, stock=stock))
    if not header:
        compiled += '\n' + select_states(tag)
    return original, compiled


def render_window(base_native_window, *, option_count, manifest_sha256, stock=False):
    """Extend exact normal observer bytes; retain stock states when stock=True.

    option_count = source_manifest['default_window_max_options'], never total events
    or a manual cap. manifest_sha256 hashes the exact serialized source manifest.
    """
    if hashlib.sha256(base_native_window).hexdigest() != _base_hash(stock):
        raise ValueError('prepared base native/stock window differs')
    window = base_native_window.decode('utf-8-sig')
    nl = '\r\n' if '\r\n' in window else '\n'
    tag = native_option_tag(option_count)
    for header in (True, False):
        seam, replacement = _seams(header, tag, manifest_sha256, stock)
        seam = seam.replace('\n', nl)
        if window.count(seam) != 1:
            raise ValueError('actual native observer seam changed')
        window = window.replace(seam, replacement.replace('\n', nl), 1)
    return window.encode('utf-8-sig' if base_native_window.startswith(b'\xef\xbb\xbf') else 'utf-8')


def restore_window(compiled_window, *, option_count, manifest_sha256, stock=False):
    """Exact inverse plus original prepared hash verification; no base-file reads."""
    window = compiled_window.decode('utf-8-sig')
    nl = '\r\n' if '\r\n' in window else '\n'
    tag = native_option_tag(option_count)
    for header in (True, False):
        original, compiled = _seams(header, tag, manifest_sha256, stock)
        compiled = compiled.replace('\n', nl)
        if window.count(compiled) != 1:
            raise ValueError('compiled generic window seam differs')
        window = window.replace(compiled, original.replace('\n', nl), 1)
    restored = window.encode('utf-8-sig' if compiled_window.startswith(b'\xef\xbb\xbf') else 'utf-8')
    if hashlib.sha256(restored).hexdigest() != _base_hash(stock):
        raise ValueError('restored native/stock window identity differs')
    return restored
