"""Passive current-player samples; these never qualify an action or renew a request."""
from datetime import datetime, timezone
from decimal import Decimal
import re

KINDS = frozenset({'monitor_state'})
TAG = 'ck3mon>'
INTERVAL_SECONDS = 1
_FIELDS = {'v', 'epoch', 'seq', 'player_id', 'root_id', 'gold', 'prestige', 'game_date', 'paused'}
_FIELDS_V2 = _FIELDS | {'menu_shown'}
_CLOCK_FIELDS = ('epoch', 'id', 'op', 'stage', 'year', 'month', 'day')
_FIELDS_V3 = _FIELDS_V2 | {'paused_by_event', 'manually_paused'} | {'clock_' + k for k in _CLOCK_FIELDS}
_NUMBER = re.compile(r'-?(?:0|[1-9][0-9]{0,17})(?:\.[0-9]{1,6})?')


def validate_passive_epoch(value):
    if type(value) is not int or not 0 < value < 2**31:
        raise ValueError('passive epoch must be an explicit positive signed 32-bit integer')
    return value


def scripted_gui(*, passive_epoch=None):
    if passive_epoch is not None:
        validate_passive_epoch(passive_epoch)
    source = '''ck3rt_monitor_state_gui = {
    scope = character
    is_valid = { is_ai = no exists = var:ck3rt_bound_epoch NOT = { var:ck3rt_bound_epoch = 0 } }
    effect = {
        set_global_variable = { name = ck3rt_monitor_root value = this }
        if = { limit = { NOT = { exists = var:ck3rt_monitor_seq } }
            set_variable = { name = ck3rt_monitor_seq value = 0 }
        }
        change_variable = { name = ck3rt_monitor_seq add = 1 }
        set_variable = { name = ck3rt_monitor_gold value = gold }
        set_variable = { name = ck3rt_monitor_prestige value = prestige }
        debug_log = "ck3rt_monitor_state_line"
    }
}
'''
    if passive_epoch is not None:
        source = source.replace(
            'is_ai = no exists = var:ck3rt_bound_epoch NOT = { var:ck3rt_bound_epoch = 0 }',
            'is_ai = no')
    return source


def widget():
    return '''
    # Passive timer uses the same ordinary HUD state sequencing as the request poller.
    widget = {
        name = "ck3rt_monitor_timer"
        size = { 1 1 }
        alwaystransparent = yes
        state = {
            name = ck3rt_monitor_tick
            trigger_when = "[GetPlayer.IsValid]"
            duration = 1
            alpha = 0
            on_start = "[GetScriptedGui('ck3rt_monitor_state_gui').Execute(GuiScope.SetRoot(GetPlayer.MakeScope).End)]"
            next = ck3rt_monitor_wait
        }
        state = { name = ck3rt_monitor_wait duration = 0.01 alpha = 0 next = ck3rt_monitor_tick }
    }
'''


def localization(*, passive_epoch=None, monitor_context=False):
    if type(monitor_context) is not bool or monitor_context and passive_epoch is None:
        raise ValueError("passive context requires an explicit passive epoch")
    if passive_epoch is not None:
        validate_passive_epoch(passive_epoch)
    root = "GetGlobalVariable('ck3rt_monitor_root').Char"
    variable = lambda name: f"[{root}.MakeScope.Var('{name}').GetValue]"
    epoch = str(passive_epoch) if passive_epoch is not None else variable('ck3rt_bound_epoch')
    version = '3' if monitor_context else '1' if passive_epoch is None else '2'
    menu = '' if passive_epoch is None else " menu_shown=[Select_CString(IsPauseMenuShown, '1', '0')]"
    context = ''
    if monitor_context:
        context = (" paused_by_event=[Select_CString(IsPausedByEvent, '1', '0')]"
                   " manually_paused=[Select_CString(IsManuallyPaused, '1', '0')]")
        for key in _CLOCK_FIELDS:
            context += (f" clock_{key}=[IntToString(FixedPointToInt(GetGlobalVariable('ck3rt_gui_{key}')"
                        ".GetValueWithDefault('(CFixedPoint)-1')))]")
    return {'ck3rt_monitor_state_line': TAG + f' v={version} kind=monitor_state '
        f"epoch={epoch} seq={variable('ck3rt_monitor_seq')} "
        f"player_id=[GetPlayer.GetID] root_id=[{root}.GetID] "
        f"gold={variable('ck3rt_monitor_gold')} prestige={variable('ck3rt_monitor_prestige')} "
        "game_date=[GetCurrentDate.GetYear].[GetCurrentDate.GetMonthOfYear].[GetCurrentDate.GetDayOfMonth] "
        "paused=[Select_CString(IsGamePaused, '1', '0')]" + menu + context}


def is_envelope(raw):
    passive, action = raw.find(TAG), raw.find('ck3rt>')
    return passive >= 0 and (action < 0 or passive < action)


def parse(raw):
    """Use the common field grammar with an exclusive diagnostic envelope."""
    from observation import _telemetry
    if not is_envelope(raw):
        return None
    at = raw.index(TAG)
    tokens = raw[at + len(TAG):].split()
    extended = '3' if 'v=3' in tokens else '2' if 'v=2' in tokens else None
    if extended:
        # Reuse the common duplicate/token grammar without extending action wire versions.
        tokens[tokens.index('v=' + extended)] = 'v=1'
    value = _telemetry(raw[:at] + 'ck3rt> ' + ' '.join(tokens))
    if not value or value.get('kind') not in KINDS or value.get('parse_error'):
        return {'kind': 'monitor_state', 'fields': {}, 'parse_error': 'malformed_passive_state'}
    if extended:
        value['fields']['v'] = extended
    return value


def latest(records, binding, *, now=None):
    """Read passive values with provenance, never a source for Transport actor proof."""
    from observation import _telemetry
    result = {'status': 'MISSING', 'typed_values': {}, 'actor_authority': False,
              'coverage': 'current_player_only', 'producer_interval_seconds': INTERVAL_SECONDS}
    for row in reversed(records):
        event = row.get('telemetry') or {}
        if row.get('source') != 'debug' or event.get('kind') not in KINDS:
            continue
        try:
            fields = event['fields']
            original = parse(row['raw']) if is_envelope(row['raw']) else _telemetry(row['raw'])
            version = fields.get('v')
            schema = {'1': _FIELDS, '2': _FIELDS_V2, '3': _FIELDS_V3}.get(version)
            if (row.get('encoding_error') is not False or event != original
                    or schema is None or set(fields) != schema
                    or fields['epoch'] != str(binding['epoch'])
                    or not row.get('source_generation') or fields['paused'] not in {'0', '1'}
                    or (version in {'2', '3'} and fields['menu_shown'] not in {'0', '1'})):
                raise ValueError('passive state schema/source/epoch differs')
            ids = {k: int(fields[k]) for k in ('player_id', 'root_id', 'seq')}
            if (any(str(v) != fields[k] or not 0 < v < 2**32 for k, v in ids.items())
                    or ids['player_id'] != ids['root_id']):
                raise ValueError('passive actual player/root/sequence is invalid')
            numbers = {}
            for key in ('gold', 'prestige'):
                if not _NUMBER.fullmatch(fields[key]):
                    raise ValueError('passive number is malformed')
                value = Decimal(fields[key])
                numbers[key] = int(value) if value == value.to_integral_value() else float(value)
            date = fields['game_date'].split('.')
            if (len(date) != 3 or any(not re.fullmatch(r'[0-9]{1,9}', x) for x in date)
                    or not 1 <= int(date[1]) <= 12 or not 1 <= int(date[2]) <= 31):
                raise ValueError('passive date is malformed')
            captured = datetime.fromisoformat(row['observed_at_utc'])
            if captured.utcoffset() is None:
                raise ValueError('passive capture time is naive')
            current = now or datetime.now(timezone.utc)
            age = (current - captured).total_seconds()
            modified = datetime.fromisoformat(row['file_mtime_utc'])
            if modified.utcoffset() is None:
                raise ValueError('passive source time is naive')
            source_age = (current - modified).total_seconds()
            known_stale = not 0 <= age <= 5 or not 0 <= source_age <= 5
            values = {'player_character': {'kind': 'character', 'id': ids['player_id']},
                      'root_character': {'kind': 'character', 'id': ids['root_id']}, **numbers,
                      'game_date': fields['game_date'], 'paused': fields['paused'] == '1'}
            if version in {'2', '3'}:
                values['menu_shown'] = fields['menu_shown'] == '1'
            if version == '3':
                for key in ('paused_by_event', 'manually_paused'):
                    if fields[key] not in {'0', '1'}:
                        raise ValueError('passive pause reason is malformed')
                    values[key] = fields[key] == '1'
                clock = {}
                for key in _CLOCK_FIELDS:
                    raw_value = fields['clock_' + key]
                    number = int(raw_value)
                    if str(number) != raw_value or not -1 <= number < 2**31:
                        raise ValueError('passive clock context is malformed')
                    clock[key] = None if number == -1 else number
                parts = [clock[k] for k in ('year', 'month', 'day')]
                if all(part is not None for part in parts):
                    if not 1 <= parts[1] <= 12 or not 1 <= parts[2] <= 31:
                        raise ValueError('passive original clock date is malformed')
                    clock['source_game_date'] = '.'.join(str(part) for part in parts)
                else:
                    clock['source_game_date'] = None
                # Raw shared GUI reservation context; neither clock authority nor a terminal receipt.
                values['clock_context'] = clock
            return {**result, 'status': 'STALE' if known_stale else 'OBSERVED',
                'typed_values': values, 'capture_age_seconds': age, 'source_modified_age_seconds': source_age,
                'known_stale': known_stale, 'producer_time': 'NOT_ATTESTED', 'current_world': 'NOT_CHECKED',
                'sample_sequence': ids['seq'], 'record_sequence': row['sequence'],
                'provenance': {k: row[k] for k in ('source', 'source_generation', 'byte_offset',
                    'observed_at_utc', 'file_mtime_utc', 'raw')}, 'binding': dict(binding)}
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            return {**result, 'status': 'INVALID', 'error': str(error)}
    return result
