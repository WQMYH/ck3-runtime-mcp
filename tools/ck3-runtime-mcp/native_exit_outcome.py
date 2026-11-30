"""Explicit v4 no-save outcome material; a native return is optional evidence.

The genuine ready_nosave and exit_issued callbacks require native ShouldSave=false
in the bound GUI. Their source-bound chain alone does not prove process exit.
The host must additionally prove original-handle exit0, unchanged Save/Continue,
the original deadline and resource return. No v2/v3 record is reinterpreted.
"""
import re

from native_exit_state import (REQUEST_FILENAME, IDLE, GUI, SCRIPT, SHORTCUTS,
    LOCALIZATION_FILES, PAYLOAD_PATHS, ENGINE_FILE, _hex, _positive, _poller)
import native_exit_state as legacy


CONTRACT = 'native-no-save-outcome-v4'
PHASES = ('armed', 'ready_save', 'unsave_issued', 'unsave_observed',
          'ready_nosave', 'exit_issued', 'exit_returned')
STAGES = dict(zip(PHASES, range(1, 8)))
_ISSUED_CHAINS = (PHASES[:-1],
    ('armed', 'ready_save', 'unsave_issued', 'ready_nosave', 'exit_issued'),
    ('armed', 'ready_nosave', 'exit_issued'))
CHAINS = tuple(chain + suffix for chain in _ISSUED_CHAINS
               for suffix in ((), ('exit_returned',)))
_TOKENS = (b'__CK3RT_NATIVE_DOMAIN__', b'__CK3RT_EXIT_NONCE__', b'__CK3RT_EXIT_EPOCH__')
_BEGIN = b'\t# CK3RT_NATIVE_EXIT_OUTCOME_V4_BEGIN'
_END = b'\t# CK3RT_NATIVE_EXIT_OUTCOME_V4_END'


def validate_carrier(carrier, expected_epoch=None, expected_context=None):
    if (type(carrier) is not dict or set(carrier) != {'name', 'nonce', 'context', 'epoch'}
            or carrier['name'] != 'state-outcome-v4' or not _hex(carrier['nonce'], 32)
            or not _hex(carrier['context'], 64) or not _positive(carrier['epoch'])
            or expected_epoch is not None and (not _positive(expected_epoch) or carrier['epoch'] != expected_epoch)
            or expected_context is not None and (not _hex(expected_context, 64) or carrier['context'] != expected_context)):
        raise ValueError('invalid or foreign state-outcome-v4 carrier')
    return dict(carrier)


def _prefix(domain, carrier):
    validate_carrier(carrier)
    if not _hex(domain, 32):
        raise ValueError('exit domain must be the original allocated token')
    return f'ck3rt_exit_{domain}_{carrier["nonce"]}_'


def compile_arm(domain, carrier, request_id=1):
    """Reuse the one-shot initializer without granting old carriers v4 meaning."""
    _prefix(domain, carrier)
    return legacy.compile_arm(domain, {**carrier, 'name': 'state-callback-v3'}, request_id)


def _guard(prefix, epoch, phase):
    common = (f'is_ai = no exists = global_var:{prefix}epoch '
              f'exists = global_var:{prefix}id exists = global_var:{prefix}stage '
              f'global_var:{prefix}epoch = {epoch} global_var:{prefix}id = 1 ')
    if phase == 'armed':
        return common + (f'global_var:{prefix}stage = 0 '
                         f'NOT = {{ exists = global_var:{prefix}receiver }} '
                         f'NOT = {{ exists = global_var:{prefix}root }}')
    common += f'exists = global_var:{prefix}receiver this = global_var:{prefix}receiver '
    if phase == 'ready_nosave':
        # Read-only native false can be observed after the issued toggle even if
        # its separate observer never ran. This does not re-enable the toggle.
        return common + 'OR = { ' + ' '.join(f'global_var:{prefix}stage = {n}' for n in (1, 3, 4)) + ' }'
    return common + f'global_var:{prefix}stage = {STAGES[phase] - 1}'


def _script(prefix, carrier):
    entries = []
    for phase in PHASES:
        guard = _guard(prefix, carrier['epoch'], phase)
        capture = f'set_global_variable = {{ name = {prefix}root value = this }}'
        if phase == 'armed':
            capture = f'set_global_variable = {{ name = {prefix}receiver value = this }} ' + capture
        entries.append(f'{prefix}{phase} = {{\n    scope = character\n'
                       f'    is_valid = {{ {guard} }}\n'
                       f'    effect = {{ if = {{ limit = {{ {guard} }}\n'
                       f'        {capture}\n'
                       f'        set_global_variable = {{ name = {prefix}stage value = {STAGES[phase]} }}\n'
                       f'        debug_log = "{prefix}{phase}_line"\n    }} }}\n}}\n')
    return ('\ufeff'+''.join(entries)).encode('utf-8')


def render(domain, carrier, template: bytes, shortcuts: bytes):
    prefix = _prefix(domain, carrier)
    if type(template) is not bytes or type(shortcuts) is not bytes:
        raise ValueError('native outcome rendering requires original byte inputs')
    if (template.count(_BEGIN) != 1 or template.count(_END) != 1
            or template.index(_BEGIN) >= template.index(_END)
            or any(token not in template for token in _TOKENS)):
        raise ValueError('not the explicit state-outcome-v4 template')
    callbacks = (b'on_start = "[ResignConfirmationWindow.OnDesktop]"',
                 b'on_start = "[GetScriptedGui(\'ck3rt_exit___CK3RT_NATIVE_DOMAIN_____CK3RT_EXIT_NONCE___exit_returned\').Execute(GuiScope.SetRoot(GetPlayer.MakeScope).End)]"')
    normalized = template.replace(b'\r\n', b'\n')
    if (normalized.count(callbacks[0]) != 1 or normalized.count(callbacks[1]) != 1
            or callbacks[0] + b'\n\t\t\t' + callbacks[1] not in normalized
            or b'_exit_returned_consumer' in normalized):
        raise ValueError('optional exit return must follow OnDesktop in its original callback')
    gui = template
    for token, value in zip(_TOKENS, (domain, carrier['nonce'], str(carrier['epoch']))):
        gui = gui.replace(token, value.encode('ascii'))
    if b'__CK3RT_' in gui:
        raise ValueError('native outcome template has an unbound material token')
    newline = b'\r\n' if b'\r\n' in template else b'\n'
    gui = gui.replace(_END, _poller(prefix, newline) + _END, 1)
    result = {GUI: gui, SHORTCUTS: shortcuts, SCRIPT: _script(prefix, carrier)}
    for language in ('english', 'simp_chinese'):
        text = '\ufeffl_' + language + ':\n'
        request = f"[IntToString(FixedPointToInt(GetGlobalVariable('{prefix}id').GetValue))]"
        root = f"[GetGlobalVariable('{prefix}root').Char.GetID]"
        receiver = f"[GetGlobalVariable('{prefix}receiver').Char.GetID]"
        for phase in PHASES:
            text += (f' {prefix}{phase}_line:0 "ck3exit> v=4 domain={domain} nonce={carrier["nonce"]} '
                     f'context={carrier["context"]} epoch={carrier["epoch"]} req={request} '
                     f'phase={phase} stage={STAGES[phase]} root={root} '
                     f'player=[GetPlayer.GetID] receiver={receiver}"\n')
        result[f'mod/ck3rt_owned_exit/localization/{language}/ck3rt_exit_state_l_{language}.yml'] = text.encode('utf-8')
    return result


def parse_record(raw, domain, carrier, request_id=1):
    """Require the original engine entry, version, request and actual receiver."""
    prefix = _prefix(domain, carrier)
    if type(request_id) is not int or request_id != 1 or type(raw) is not str:
        raise ValueError('invalid original exit request/record')
    if 'ck3exit>' not in raw:
        return None
    if len(raw) > 8192:
        raise ValueError('exit producer record exceeds its bound')
    line = raw.removesuffix('\n').removesuffix('\r')
    pattern = (r'file: ' + re.escape(ENGINE_FILE) + r' line: (?P<line>[1-9][0-9]*) '
        r'\((?P<entry>' + re.escape(prefix) + r'(?P<phase>' + '|'.join(PHASES) + r')):effect\): '
        r'ck3exit> v=4 domain=' + re.escape(domain) + r' nonce=' + re.escape(carrier['nonce'])
        + r' context=' + re.escape(carrier['context']) + r' epoch=' + str(carrier['epoch'])
        + r' req=' + str(request_id) + r' phase=(?P=phase) stage=(?P<stage>[1-7]) '
        r'root=(?P<root>[1-9][0-9]*) player=(?P<player>[1-9][0-9]*) '
        r'receiver=(?P<receiver>[1-9][0-9]*)$')
    match = re.search(pattern, line)
    if (not match or '\n' in line or '\r' in line or line.count('ck3exit>') != 1
            or int(match['stage']) != STAGES[match['phase']]):
        raise ValueError('exit marker lacks its exact original engine entry and request binding')
    identities = {key: int(match[key]) for key in ('root', 'player', 'receiver')}
    if not all(0 < value < 2**32 for value in identities.values()) or len(set(identities.values())) != 1:
        raise ValueError('exit phase has a different actual receiver/root/player')
    return {'v': 4, 'domain': domain, 'nonce': carrier['nonce'], 'context': carrier['context'],
            'epoch': carrier['epoch'], 'request_id': request_id, 'phase': match['phase'],
            'stage': int(match['stage']), **identities,
            'engine': {'file': ENGINE_FILE, 'line': int(match['line']), 'entry': match['entry']}, 'raw': raw}


def issued_chain(records):
    """Prove native-false/issued sequence only; OS outcome remains host evidence."""
    try:
        if not isinstance(records, (list, tuple)) or not 3 <= len(records) <= 7:
            return False
        first = records[0]
        carrier = {'name': 'state-outcome-v4', **{key: first[key] for key in ('nonce', 'context', 'epoch')}}
        phases = []
        for row in records:
            parsed = parse_record(row['raw'], first['domain'], carrier, first['request_id'])
            if parsed is None or any(row.get(key) != value for key, value in parsed.items()):
                return False
            if any(parsed[key] != first[key] for key in ('root', 'player', 'receiver')):
                return False
            phases.append(parsed['phase'])
        return tuple(phases) in CHAINS
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def return_observed(records):
    return bool(issued_chain(records) and records[-1]['phase'] == 'exit_returned')
