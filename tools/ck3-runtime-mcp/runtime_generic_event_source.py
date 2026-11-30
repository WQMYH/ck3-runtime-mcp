"""Lossless source producer. Input is the caller's active event inventory.

Byte offsets, insertions only; no reads, writes, imports of product or game calls.
Type/scope defaults follow installed events/_events.info:11-12.
Definition numbers are inventory-generation local; this module never publishes.
"""
from dataclasses import dataclass
from hashlib import sha256
import re

MAX_WIRE = 2147483647
VERSION = 'automatic-event-source-v2'
PREFIX = 'ck3rt_generic_event_'
FLAG_PREFIX = 'ck3rt_auto_option_'
KIND = 'generic_event_stage'
ADAPTER_CODE = 3
STAGES = {'claimed': 2, 'dispatch': 3, 'entered': 4, 'body': 5}
WIRE_FIELDS = ('definition', 'nonce', 'ordinal', 'root_id', 'req', 'epoch', 'stage')
SCOPE_NAMES = ('ck3rt_generic_event_definition', 'ck3rt_generic_event_nonce',
               'ck3rt_generic_event_receiver', 'ck3rt_generic_event_consumed')


class SourceError(ValueError):
    pass


@dataclass(frozen=True)
class Token:
    value: bytes
    start: int
    end: int


def lex(raw):
    # The engine accepts UTF-8/BOM; do not silently reinterpret another encoding.
    raw.decode('utf-8-sig', errors='strict')
    tokens = []
    i = 3 if raw.startswith(b'\xef\xbb\xbf') else 0
    while i < len(raw):
        c = raw[i]
        if c in b' \t\r\n':
            i += 1
        elif c == 35:
            end = raw.find(b'\n', i)
            i = len(raw) if end < 0 else end + 1
        elif c == 34:
            start = i
            i += 1
            while i < len(raw):
                if raw[i] == 92:
                    i += 2
                elif raw[i] == 34:
                    i += 1
                    tokens.append(Token(raw[start:i], start, i))
                    break
                else:
                    i += 1
            else:
                raise SourceError(f'unterminated string at byte {start}')
        elif c in b'{}=':
            tokens.append(Token(raw[i:i+1], i, i+1))
            i += 1
        else:
            start = i
            while i < len(raw) and raw[i] not in b' \t\r\n#"{}=':
                i += 1
            tokens.append(Token(raw[start:i], start, i))
    return tokens


def pairs(tokens):
    stack, result = [], {}
    for i, token in enumerate(tokens):
        if token.value == b'{':
            stack.append(i)
        elif token.value == b'}':
            if not stack:
                raise SourceError(f'unmatched closing brace at byte {token.start}')
            opening = stack.pop()
            result[opening] = i
    if stack:
        raise SourceError(f'unclosed block at byte {tokens[stack[-1]].start}')
    return result


def assignments(tokens, matching, start, end):
    """Only direct assignments; nested contents are opaque and never rewritten."""
    result = []
    i = start
    while i < end:
        if i + 2 < end and tokens[i+1].value == b'=':
            value = i + 2
            closing = matching.get(value, value)
            if closing >= end:
                raise SourceError('assignment escapes containing block')
            result.append((tokens[i].value, value, closing))
            i = closing + 1
        elif tokens[i].value == b'{':
            i = matching[i] + 1
        else:
            i += 1
    return result


def scalar(tokens, entry):
    _, first, last = entry
    if first != last or tokens[first].value.startswith(b'"'):
        return None  # no quoted/type-expression interpretation
    return tokens[first].value.decode('utf-8')


def inspect(path, raw, *, letter_window=False):
    tokens = lex(raw)
    matching = pairs(tokens)
    reports = []
    # Reserve names even in nested blocks, but not ordinary comments/strings.
    conflict = [t.value.decode() for t in tokens
                if t.value.strip(b'"').split(b':')[-1] in {x.encode() for x in SCOPE_NAMES}
                or t.value.strip(b'"').split(b':')[-1].startswith(b'ck3rt_auto_')]
    for key, opening, closing in assignments(tokens, matching, 0, len(tokens)):
        if opening == closing:
            continue
        event_id = key.decode('utf-8')
        children = assignments(tokens, matching, opening + 1, closing)
        by = lambda name: [x for x in children if x[0] == name.encode()]
        types, hidden, immediate, options, windows, scope = (by(k) for k in
            ('type', 'hidden', 'immediate', 'option', 'window', 'scope'))
        row = {'path': path, 'event_id': event_id, 'byte_start': tokens[opening].start,
               'byte_end': tokens[closing].end, 'eligible': False,
               'type': scalar(tokens, types[0]) if len(types) == 1 else 'character_event' if not types else None,
               'type_explicit': bool(types),
               'hidden': scalar(tokens, hidden[0]) if len(hidden) == 1 else 'absent' if not hidden else 'multiple',
               'window': scalar(tokens, windows[0]) if len(windows) == 1 else 'default' if not windows else 'multiple',
               'option_count': len(options), 'immediate_count': len(immediate), 'options': []}
        reasons = []
        if letter_window and row['type'] == 'letter_event' and row['window'] == 'default':
            row['window'] = 'letter_event'
        if row['type'] not in (('character_event', 'letter_event') if letter_window else ('character_event',)):
            reasons.append('not_character_event')
        if row['hidden'] not in ('absent', 'no'):
            reasons.append('hidden_or_visibility_expression')
        if scope and (len(scope) != 1 or scalar(tokens, scope[0]) != 'character'):
            reasons.append('noncharacter_or_unknown_explicit_scope')
        if len(immediate) > 1 or any(a == b for _, a, b in immediate):
            reasons.append('immediate_not_one_literal_block')
        if not options or any(a == b for _, a, b in options):
            reasons.append('missing_or_nonliteral_option')
        if conflict:
            reasons.append('reserved_scope_or_flag_collision_in_source')
        for ordinal, (_, op, close) in enumerate(options):
            children_option = assignments(tokens, matching, op+1, close) if op != close else []
            flags = [scalar(tokens, x) for x in children_option if x[0] == b'add_internal_flag']
            row['options'].append({'ordinal': ordinal, 'existing_internal_flags': flags,
                                   'flag_syntax': 'custom_and_special_coexistence_observed',
                                   'has_trigger': any(x[0] == b'trigger' for x in children_option),
                                   'has_show_as_unavailable': any(x[0] == b'show_as_unavailable' for x in children_option)})
        row['reasons'] = reasons
        row['eligible'] = not reasons
        reports.append((row, tokens, opening, closing, immediate, options))
    return reports


def creation(definition):
    return f'''if = {{ limit = {{ is_ai = no }}
save_scope_as = ck3rt_generic_event_receiver
save_scope_value_as = {{ name = ck3rt_generic_event_definition value = {definition} }}
save_scope_value_as = {{ name = ck3rt_generic_event_nonce value = 0 }}
save_scope_value_as = {{ name = ck3rt_generic_event_consumed value = 0 }}
if = {{ limit = {{ NOT = {{ exists = global_var:ck3rt_auto_counter }} }}
    set_global_variable = {{ name = ck3rt_auto_counter value = 0 }}
}}
if = {{ limit = {{ exists = global_var:ck3rt_auto_counter
    global_var:ck3rt_auto_counter >= 0 global_var:ck3rt_auto_counter < {MAX_WIRE} }}
    change_global_variable = {{ name = ck3rt_auto_counter add = 1 }}
    save_scope_value_as = {{ name = ck3rt_generic_event_nonce value = global_var:ck3rt_auto_counter }}
}}
}}'''


def _stage_effect(*, entering):
    definition, ordinal = '$definition$', '$ordinal$'
    fields = {'definition': 'scope:ck3rt_generic_event_definition', 'nonce': 'scope:ck3rt_generic_event_nonce',
              'ordinal': ordinal, 'actor': 'this', 'req': 'var:ck3rt_last_req',
              'epoch': 'var:ck3rt_bound_epoch'}
    capture = '\n'.join(f'set_global_variable = {{ name = ck3rt_auto_report_{k} value = {v} }}'
                        for k, v in fields.items())
    stage = STAGES['entered'] if entering else STAGES['body']
    before = STAGES['dispatch'] if entering else STAGES['entered']
    consumed = 0 if entering else 1
    line = 'ck3rt> v=1 kind=generic_event_stage ' + ' '.join(
        "root_id=[GetGlobalVariable('ck3rt_auto_report_actor').Char.GetID]" if k == 'actor'
        else f"{k}=[GetGlobalVariable('ck3rt_auto_report_{k}').GetValue|0]" for k in fields) + f' stage={stage}'
    name = 'enter' if entering else 'return'
    return f'''{PREFIX}{name}_effect = {{
    if = {{ limit = {{
        exists = scope:ck3rt_generic_event_receiver this = scope:ck3rt_generic_event_receiver
        scope:ck3rt_generic_event_definition = {definition}
        scope:ck3rt_generic_event_nonce > 0 scope:ck3rt_generic_event_consumed = {consumed}
        has_variable = ck3rt_bound_epoch has_variable = ck3rt_last_req
        exists = global_var:ck3rt_generic_event_actor this = global_var:ck3rt_generic_event_actor
        global_var:ck3rt_generic_event_epoch = var:ck3rt_bound_epoch
        global_var:ck3rt_generic_event_request = var:ck3rt_last_req
        global_var:ck3rt_generic_event_definition = {definition}
        global_var:ck3rt_generic_event_nonce = scope:ck3rt_generic_event_nonce
        global_var:ck3rt_generic_event_option_ordinal = {ordinal}
        global_var:ck3rt_generic_event_stage = {before}
    }}
        set_global_variable = {{ name = ck3rt_generic_event_stage value = {stage} }}
        {capture}
        debug_log = "{line}"
    }}
}}'''


def stage_effects():
    return '\n' + '\n\n'.join(_stage_effect(entering=entering) for entering in (True, False)) + '\n'


def option_body(definition, ordinal, *, entering):
    name = 'enter' if entering else 'return'
    # The occurrence is retired in the option's own scope before any original effects.
    retire = '''
    if = { limit = { exists = scope:ck3rt_generic_event_receiver }
        save_scope_value_as = { name = ck3rt_generic_event_consumed value = 1 }
    }''' if entering else ''
    return (f'hidden_effect = {{\n    {PREFIX}{name}_effect = '
            f'{{ definition = {definition} ordinal = {ordinal} }}{retire}\n}}')


def render(inventory, *, excluded_events=(), big_window=False, letter_window=False):
    """inventory is {active mod-relative events/path.txt: exact bytes}.

    Caller resolves load-order overrides/replace_path first. No tree scan here.
    Returns output bytes and source-bound manifest; unselected bytes untouched.
    """
    if isinstance(excluded_events, (str, bytes)):
        raise SourceError('excluded_events must be a collection of event IDs')
    excluded = frozenset(excluded_events)
    if any(not isinstance(name, str) or not name for name in excluded):
        raise SourceError('excluded event IDs must be nonempty strings')
    windows = {'default', 'character_event'}
    if big_window:
        windows.add('big_event_window')
    if letter_window:
        windows.add('letter_event')
    reports, seen = [], set()
    definition = 0
    output, patches = {}, {}
    for path, original in sorted(inventory.items()):
        if not path.startswith('events/') or '..' in path.split('/'):
            raise SourceError('active relative event path required')
        # New bytes follow this file's first newline; original mixed newlines persist.
        first_lf = original.find(b'\n')
        nl = b'\r\n' if first_lf > 0 and original[first_lf-1:first_lf] == b'\r' else b'\n'
        edits = []
        for row, tokens, opening, closing, immediate, options in inspect(path, original, letter_window=letter_window):
            if row['event_id'] in seen:
                raise SourceError('duplicate top-level definition in active inventory: ' + row['event_id'])
            seen.add(row['event_id'])
            if row['event_id'] in excluded:
                row['eligible'] = False
                row['reasons'].append('explicit_exclusion_preserve_existing_adapter')
            if row['window'] not in windows:
                row['eligible'] = False
                row['reasons'].append('window_consumer_unavailable')
            reports.append(row)
            if not row['eligible']:
                continue
            definition += 1
            if definition > MAX_WIRE or len(options) > MAX_WIRE:
                raise SourceError('protocol integer representation exhausted')
            row['definition_ordinal'] = definition
            encode = lambda s: s.replace('\n', nl.decode()).encode('utf-8')
            if immediate:
                pos = tokens[immediate[0][1]].end
                text = '\n' + creation(definition) + '\n'
            else:
                pos = tokens[opening].end
                text = '\nimmediate = {\n' + creation(definition) + '\n}\n'
            edits.append((pos, encode(text)))
            for ordinal, (_, op, close) in enumerate(options):
                flag = f'{FLAG_PREFIX}{definition}_{ordinal}'
                row['options'][ordinal]['generated_flag'] = flag
                edits.append((tokens[op].end, encode('\nadd_internal_flag = ' + flag + '\n'
                    + option_body(definition, ordinal, entering=True) + '\n')))
                edits.append((tokens[close].start, encode('\n'
                    + option_body(definition, ordinal, entering=False) + '\n')))
        edits.sort(key=lambda x: x[0])
        merged = []
        for pos, data in edits:
            if merged and merged[-1][0] == pos:
                merged[-1] = (pos, merged[-1][1] + data)
            else:
                merged.append((pos, data))
        edits = merged
        parts = []
        cursor = 0
        for pos, data in edits:
            parts.extend((original[cursor:pos], data))
            cursor = pos
        parts.append(original[cursor:])
        generated = b''.join(parts)
        untouched = []
        cursor = 0
        shift = 0
        for pos, data in edits:
            actual = pos + shift
            untouched.append(generated[cursor:actual])
            cursor = actual + len(data)
            if generated[actual:cursor] != data:
                raise AssertionError('insertion reconstruction mismatch')
            shift += len(data)
        untouched.append(generated[cursor:])
        assert b''.join(untouched) == original
        lex(generated)  # generated quotes/comments also remain lexically complete
        if edits:
            output[path] = generated
        patches[path] = {'original_sha256': sha256(original).hexdigest(),
                         'generated_sha256': sha256(generated).hexdigest(),
                         'insertions': [{'original_offset': pos, 'length': len(data),
                                         'sha256': sha256(data).hexdigest()} for pos, data in edits]}
    default_max = max((r['option_count'] for r in reports if r['eligible']
                       and r['window'] in ('default', 'character_event')), default=0)
    report = {'version': VERSION, 'files': patches, 'definitions': reports, 'instrumented_count': definition,
              'excluded_events': sorted(excluded), 'default_window_max_options': default_max,
              'native_verified': False, 'flag_contract': 'custom_and_special_coexistence_observed',
              'identity_scope': 'definition ordinal + nonce + actor + host branch/epoch/source generation'}
    if big_window:
        report['big_window_max_options'] = max((row['option_count'] for row in reports
            if row['eligible'] and row['window'] == 'big_event_window'), default=0)
    if letter_window:
        report['letter_window_max_options'] = max((row['option_count'] for row in reports if row['eligible'] and row['window'] == 'letter_event'), default=0)
    return output, report
