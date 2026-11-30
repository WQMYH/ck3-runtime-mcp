"""T4 test-save preflight and readback; engine control awaits the T1 wire."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

from snapshots import inspect_snapshot
from copy import deepcopy


_TEST_STEM = re.compile(r"CK3RT_0_4_2_T4_[A-Za-z0-9_-]{1,48}\Z")


def _test_path(save_dir: Path, stem: str) -> Path:
    if not isinstance(save_dir, Path) or not save_dir.is_absolute() or not save_dir.is_dir():
        raise ValueError("a bound absolute save directory is required")
    if not isinstance(stem, str) or not _TEST_STEM.fullmatch(stem):
        raise ValueError("checkpoint name must use the CK3RT_0_4_2_T4_ prefix")
    return save_dir / f"{stem}.ck3"


def checkpoint_target(save_dir: Path, stem: str) -> Path:
    """Resolve one named test slot and refuse an existing save before dispatch."""
    target = _test_path(save_dir, stem)
    if target.exists() or target.is_symlink():
        raise FileExistsError(target)
    return target


def inspect_test_save(
    save_dir: Path, stem: str, run_id: str, branch_id: str, *, expected_sha256: str | None = None,
    game_version: str = "1.19.0.6"
) -> dict:
    """Validate a named save's readable bytes; this does not prove game load."""
    target = _test_path(save_dir, stem)
    if target.is_symlink() or not target.is_file():
        raise ValueError("named checkpoint is missing or is not a regular file")
    snapshot = inspect_snapshot(target, run_id, branch_id, expected_sha256=expected_sha256)
    if not isinstance(game_version, str) or not re.fullmatch(r'\d+\.\d+\.\d+(?:\.\d+)?', game_version):
        raise ValueError('explicit bound game version is required')
    if snapshot["game_version"] != game_version:
        raise ValueError(f"checkpoint is not from the bound CK3 {game_version} build")
    return snapshot


def modal_clock_refusal(request, fields):
    from yu_succession import character
    return (request.get('gui_modal_block') is True and request['operation'] == 'advance_days'
            and fields.get('reason') == 'paused_by_event' and fields.get('paused_by_event') == '1'
            and fields.get('paused') == '1' and fields.get('date') == request['source_game_date']
            and character(fields['player']) == character(fields['root'])
            == {'kind': 'character', 'id': request['actor']['id']})


def gui_result(poll, request):
    """Resolve a claimed clock operation from its original native HUD terminal."""
    from copy import deepcopy
    from observation import _telemetry
    from yu_succession import integer, character, next_day
    from transport import _check_actor_request
    try:
        source = _check_actor_request(request['gui_actor_proof'], at=datetime.fromisoformat(request['submitted_at_utc']))
        date = source['typed_fields']['game_date']
        if (request['actor'] != request['gui_actor_proof']['actor']
                or request['gui_generation'] != source['log_generation']
                or request['source_game_date'] != date
                or request['target_game_date'] != (date if request['operation'] == 'pause_to' else next_day(date))
                or request['gui_script'] != compile_clock(request)
                or any(request[k] != request['gui_actor_proof'][k]
                       for k in ('run_id', 'branch_id', 'observation_id', 'epoch'))):
            return None
    except (KeyError, TypeError, ValueError, RuntimeError):
        return None
    generation = request['gui_generation']
    source = poll['next_cursor']['sources'].get('debug', {})
    if (poll.get('run_id') != request['run_id'] or poll.get('branch_id') != request['branch_id']
            or poll.get('epoch') != request['epoch'] or poll.get('gap') or poll.get('truncated')
            or poll.get('live_eligible') is not True or source.get('generation') != generation
            or source.get('blocked') or poll['next_cursor'].get('historical')):
        return None
    submitted = datetime.fromisoformat(request['submitted_at_utc'])
    answers = []
    for record in poll['records']:
        event = record.get('telemetry') or {}
        if event.get('kind') != 'gui_result':
            continue
        try:
            fields = event['fields']
            if integer(fields['epoch']) != request['epoch'] or integer(fields['req']) != request['request_id']:
                continue
            blocked = 'reason' in fields or 'paused_by_event' in fields
            if blocked and not modal_clock_refusal(request, fields):
                return None
            expected_date = request['source_game_date'] if blocked else request['target_game_date']
            observed, modified = (datetime.fromisoformat(record[k]) for k in ('observed_at_utc', 'file_mtime_utc'))
            if (event != _telemetry(record['raw']) or record['source'] != 'debug'
                    or record.get('generation', generation) != generation or record.get('encoding_error')
                    or not submitted <= modified <= observed <= datetime.now(timezone.utc)
                    or (observed-submitted).total_seconds() > 30
                    or integer(fields['epoch']) != request['epoch']
                    or integer(fields['req']) != request['request_id']
                    or integer(fields['op']) != {'pause_to': 1, 'advance_days': 2}[request['operation']]
                    or fields['paused'] != '1' or fields['date'] != expected_date
                    or character(fields['player']) != character(fields['root'])
                    or (request.get('gui_result_identity') == 'original_actor'
                        and character(fields['root'])['id'] != request['actor']['id'])):
                return None
            answer = {'phase': 'complete', 'execution_status': 'gui_completed',
                'game_date': fields['date'], 'paused': True, 'player': character(fields['player']),
                'root': character(fields['root']), 'source_line': record['raw'].rstrip('\r\n'),
                'terminal_evidence': {**deepcopy(poll), 'records': [deepcopy(record)]}}
            if blocked:
                answer.update(phase='rejected', execution_status='gui_blocked', reason='paused_by_event',
                              paused_by_event=True)
            answers.append(answer)
        except (KeyError, TypeError, ValueError):
            return None
    if len(answers) > 1 and any(a['source_line'] != answers[0]['source_line'] for a in answers[1:]):
        return None
    return answers[0] if answers else None


def validate_clock_transition(proof, *, binding, generation, initial_world=None, runtime_identity=False):
    """Validate a historical date transition; never return actor/publication authority."""
    from transport import Binding, LocalActor, _check_actor_request, _qualified_actor_source, _terminal_view
    from bootstrap import validate_entry_world
    from yu_succession import next_day
    request, after = proof['request'], proof['after_result']
    actor = request['gui_actor_proof']
    at = datetime.fromisoformat(proof['validated_at_utc'])
    before = _check_actor_request(actor, at=datetime.fromisoformat(request['submitted_at_utc']))
    actor_view = _terminal_view(actor)
    terminal = gui_result(proof['gui_evidence'], request)
    player = before['typed_fields']['player_character']
    actual_binding = Binding(**binding)
    last = _qualified_actor_source(after, LocalActor(actual_binding, 'character', player['id'],
                                                   after['request_id'], 'telemetry'), at=at)
    first = actor['actor_proof']['probe']
    requests = (first, actor, request, after)
    expected = first['request_id']
    for record, action in zip(requests, (0, 3, None, 0)):
        if (any(record.get(key) != value for key, value in binding.items())
                or record.get('request_id') != expected or record.get('action') != action):
            raise ValueError('clock transition request/order/binding changed')
        expected += 1
    operation = proof['clock_operation']
    date = before['typed_fields']['game_date']
    target = date if operation == 'pause_to' else next_day(date) if operation == 'advance_days' else None
    if (terminal is None or actor.get('execution_status') != 'actor_scope_matched'
            or actor_view['log_generation'] != generation
            or before['log_generation'] != generation or last['log_generation'] != generation
            or request['operation'] != operation or request['source_game_date'] != date
            or request['target_game_date'] != target or terminal['game_date'] != target
            or terminal['player'] != player or terminal['root'] != player
            or last['typed_fields'].get('paused') is not True
            or last['typed_fields'].get('game_date') != target
            or last['typed_fields'].get('player_character') != player
            or last['typed_fields'].get('root_character') != player
            or datetime.fromisoformat(after['submitted_at_utc']) < datetime.fromisoformat(request['submitted_at_utc'])):
        raise ValueError('clock transition lacks exact same-ROOT next-day/paused evidence')
    if initial_world is not None and not runtime_identity:
        source_spec = dict(initial_world['spec'], game_date=date)
        validate_entry_world(source_spec, before['typed_fields'])
        validate_entry_world(dict(source_spec, game_date=target), last['typed_fields'])
    return {'source_date': date, 'game_date': target, 'player': player,
            'generation': generation, 'last_request_id': after['request_id']}


def validate_clock_continuation(continuation, *, binding, generation, initial_world=None):
    """Recheck the retained chain for date admission only, with no stale actor reuse."""
    generic = continuation.get('v') == 2
    if (continuation.get('v') not in (1, 2) or continuation.get('binding') != binding
            or continuation.get('generation') != generation or continuation.get('initial_world') != initial_world
            or not isinstance(continuation.get('transitions'), list) or not continuation['transitions']):
        raise ValueError('partial/foreign clock continuation')
    prior = None
    dates = set()
    for proof in continuation['transitions']:
        actual = validate_clock_transition(proof, binding=binding, generation=generation,
                                           initial_world=initial_world, runtime_identity=generic)
        if prior is not None and ((not generic and (actual['source_date'] != prior['game_date'] or actual['player'] != prior['player']))
                or proof['request']['gui_actor_proof']['actor_proof']['probe']['request_id'] <= prior['last_request_id']):
            raise ValueError('clock continuation skipped a date, ROOT or original request')
        if not generic and prior is None and initial_world is not None and actual['source_date'] != initial_world['spec']['game_date']:
            raise ValueError('clock continuation does not begin at its immutable entry')
        dates.update((actual['source_date'], actual['game_date']))
        prior = actual
    return {**prior, 'admission_dates': dates, 'validation_policy': 'runtime_identity' if generic else 'entry_world'}


def compile_clock(request):
    """Stage once using the already captured current-player object, never character:<numeric-id>."""
    from transport import _actor_halves
    result_identity = request.get('gui_result_identity')
    if result_identity not in (None, 'original_actor'):
        raise ValueError('unknown native clock result identity')
    year, month, day = map(int, request['source_game_date'].split('.'))
    epoch, req = request['epoch'], request['request_id']
    proof = request['gui_actor_proof']
    hi, lo = _actor_halves(request['actor']['id'])
    guard = (f'global_var:ck3rt_diag_run_epoch = {epoch} '
             f'global_var:ck3rt_diag_run_id = {proof["request_id"]} global_var:ck3rt_diag_run_action = 3 '
             f'global_var:ck3rt_diag_run_actor_hi = {hi} global_var:ck3rt_diag_run_actor_lo = {lo} '
             'exists = global_var:ck3rt_diag_run_actor')
    lines = ['# CK3RT fixed native clock reservation; no actor entry or effect in this run file',
        'remove_global_variable = ck3rt_wire_ready',
        f'if = {{ limit = {{ {guard} trigger_if = {{ limit = {{ exists = global_var:ck3rt_gui_last }} '
        f'global_var:ck3rt_gui_last < {req} }} }}',
        '    remove_global_variable = ck3rt_gui_result_root',
        '    set_global_variable = { name = ck3rt_gui_actor value = global_var:ck3rt_diag_run_actor }']
    if result_identity == 'original_actor':
        lines.insert(1, '# The terminal receiver must be the original captured actor.')
    values = {'last': req, 'id': req, 'epoch': epoch, 'op': {'pause_to': 1, 'advance_days': 2}[request['operation']],
              'stage': 0, 'year': year, 'month': month, 'day': day}
    lines += [f'    set_global_variable = {{ name = ck3rt_gui_{k} value = {v} }}' for k, v in values.items()]
    return '\n'.join(lines + ['}']) + '\n'


def clock_widget(*, modal_clock=False):
    """Only current installed HUD callbacks: actual pause toggle, slow speed and measured date."""
    n = lambda key: f"FixedPointToInt(GetGlobalVariable('ck3rt_gui_{key}').GetValueWithDefault('(CFixedPoint)-1'))"
    eq = lambda key, value: f"EqualTo_int32({n(key)}, '(int32){value}')"
    both = lambda a, b: f'And({a}, {b})'
    family = f"Or({eq('op', 1)}, {eq('op', 2)})"
    call = lambda name: f"[GetScriptedGui('{name}').Execute(GuiScope.SetRoot(GetPlayer.MakeScope).End)]"
    same_date = both(both(f'EqualTo_int32(GetCurrentDate.GetYear, {n("year")})',
                         f'EqualTo_int32(GetCurrentDate.GetMonthOfYear, {n("month")})'),
                     f'EqualTo_int32(GetCurrentDate.GetDayOfMonth, {n("day")})')
    begin = both(eq('stage', 0), same_date)
    if modal_clock:
        begin = both(begin, f"Or({eq('op', 1)}, Not(IsPausedByEvent))")
    steps = [
        ('begin', begin, [call('ck3rt_clock_begin_gui')]),
        ('pause', both(eq('stage', 1), both(eq('op', 1), 'Not(IsGamePaused)')), ['[OnPause]']),
        ('paused', both(eq('stage', 1), both(eq('op', 1), 'IsGamePaused')), [call('ck3rt_clock_finish_gui')]),
        ('speed', both(eq('stage', 1), both(eq('op', 2), 'IsGamePaused')),
            ["[SetGameSpeed('(int32)0')]", call('ck3rt_clock_arm_gui')]),
        ('unpause', both(eq('op', 2), both(eq('stage', 2), 'IsGamePaused')), [call('ck3rt_clock_running_gui'), '[OnPause]']),
        ('running', both(eq('op', 2), both(eq('stage', 2), 'Not(IsGamePaused)')), [call('ck3rt_clock_running_gui')]),
        ('stop', both(eq('op', 2), both(eq('stage', 3), both(f'Not({same_date})', 'Not(IsGamePaused)'))), ['[OnPause]']),
        ('day', both(eq('op', 2), both(eq('stage', 3), both(f'Not({same_date})', 'IsGamePaused'))), [call('ck3rt_clock_finish_gui')]),
    ]
    if modal_clock:
        blocked = both(eq('stage', 0), both(eq('op', 2), both(same_date, 'IsPausedByEvent')))
        steps.insert(0, ('blocked_by_event', blocked, [call('ck3rt_clock_blocked_gui')]))
    out = ['\t# CK3RT_CLOCK_BEGIN — generated by clock_and_saves.clock_widget']
    for name, condition, callbacks in steps:
        condition = both(family, condition)
        out += ['\twidget = {', f'\t\tname = "ck3rt_clock_{name}"', '\t\tsize = { 1 1 }',
            '\t\talwaystransparent = yes', '\t\tstate = {', f'\t\t\tname = ck3rt_clock_{name}',
            f'\t\t\ttrigger_when = "[{condition}]"', '\t\t\tduration = 0.01', '\t\t\talpha = 0',
            *[f'\t\t\ton_start = "{c}"' for c in callbacks], '\t\t}', '\t}']
    return '\n'.join(out + ['\t# CK3RT_CLOCK_END']) + '\n'


def clock_scripted_guis(*, modal_clock=False):
    # is_valid is a UI query, not the effect's authorization boundary. Repeat the
    # original actor, operation family and predecessor inside every callback.
    actor = 'exists = global_var:ck3rt_gui_actor this = global_var:ck3rt_gui_actor '
    predecessors = {
        'begin': 'global_var:ck3rt_gui_stage = 0 OR = { global_var:ck3rt_gui_op = 1 global_var:ck3rt_gui_op = 2 }',
        'arm': 'global_var:ck3rt_gui_stage = 1 global_var:ck3rt_gui_op = 2',
        'running': 'global_var:ck3rt_gui_stage = 2 global_var:ck3rt_gui_op = 2',
        'finish': ('OR = { AND = { global_var:ck3rt_gui_stage = 1 global_var:ck3rt_gui_op = 1 } '
                   'AND = { global_var:ck3rt_gui_stage = 3 global_var:ck3rt_gui_op = 2 } }'),
    }
    out = ['# CK3RT_CLOCK_BEGIN — fixed current-player HUD consumers']
    transitions = [('begin', 1), ('arm', 2), ('running', 3), ('finish', 4)]
    logs = {'finish': 'ck3rt_gui_result_line'}
    if modal_clock:
        predecessors['blocked'] = 'global_var:ck3rt_gui_stage = 0 global_var:ck3rt_gui_op = 2'
        transitions.append(('blocked', 5))
        logs['blocked'] = 'ck3rt_gui_clock_blocked_line'
    for name, stage in transitions:
        guard = actor + predecessors[name]
        body = (('set_global_variable = { name = ck3rt_gui_result_root value = this } '
                 if name in logs else '') +
                f'set_global_variable = {{ name = ck3rt_gui_stage value = {stage} }}' +
                (f' debug_log = "{logs[name]}"' if name in logs else ''))
        out += [f'ck3rt_clock_{name}_gui = {{ scope = character',
                f'    is_valid = {{ {guard} }}',
                f'    effect = {{ if = {{ limit = {{ {guard} }} {body} }} }} }}']
    return '\n'.join(out + ['# CK3RT_CLOCK_END']) + '\n'


def compile_native_guard(request):
    """A real native-context acquisition; no Save/Load arm or callback is published."""
    source = compile_clock({**request, 'operation': 'pause_to'})
    source = source.replace('name = ck3rt_gui_op value = 1', 'name = ck3rt_gui_op value = 0')
    source = source.rsplit('}', 1)[0]
    source += '    set_global_variable = { name = ck3rt_guard_stage value = 0 }\n'
    for key in ('overwrite', 'valid', 'saving', 'local'):
        source += f'    set_global_variable = {{ name = ck3rt_guard_{key} value = -1 }}\n'
    return source + '}\n'


def native_guard_result(poll, request):
    """Re-derive native facts from original raw evidence; facts are not collision calibration."""
    from copy import deepcopy
    from observation import _telemetry
    from transport import _check_actor_request
    from yu_succession import integer, character
    if not isinstance(poll, dict) or not isinstance(request, dict):
        return None
    try:
        submitted = datetime.fromisoformat(request['submitted_at_utc'])
        proof = _check_actor_request(request['gui_actor_proof'], at=submitted)
        generation = request['gui_generation']
        if (request['operation'] != 'native_save_guard'
                or request['gui_script'] != compile_native_guard(request)
                or request['actor'] != request['gui_actor_proof']['actor']
                or proof['log_generation'] != generation
                or proof['typed_fields'].get('paused') is not True
                or request['source_game_date'] != proof['typed_fields']['game_date']
                or request['target_game_date'] != request['source_game_date']
                or any(request[k] != request['gui_actor_proof'][k] for k in
                       ('run_id', 'branch_id', 'epoch', 'observation_id'))
                or any(poll.get(k) != request[k] for k in ('run_id', 'branch_id', 'epoch'))
                or poll.get('gap') or poll.get('truncated') or poll.get('generation_changed')
                or poll.get('live_eligible') is not True
                or poll['next_cursor'].get('historical')
                or poll['next_cursor']['sources']['debug']['generation'] != generation
                or poll['next_cursor']['sources']['debug']['blocked']):
            return None
        answers = []
        for record in poll['records']:
            if not isinstance(record, dict):
                return None
            event = record.get('telemetry') or {}
            if not isinstance(event, dict):
                return None
            if event.get('kind') != 'native_guard':
                continue
            fields = event['fields']
            if integer(fields['epoch']) != request['epoch'] or integer(fields['req']) != request['request_id']:
                continue
            if set(fields) != {'v', 'epoch', 'req', 'overwrite', 'valid', 'saving', 'local', 'paused', 'date', 'player', 'root'}:
                return None
            observed, modified = (datetime.fromisoformat(record[k]) for k in ('observed_at_utc', 'file_mtime_utc'))
            facts = {k: integer(fields[k]) for k in ('overwrite', 'valid', 'saving', 'local')}
            if (event != _telemetry(record['raw']) or record['source'] != 'debug'
                    or record.get('generation') != generation or record.get('encoding_error')
                    or not submitted <= modified <= observed <= datetime.now(timezone.utc)
                    or (observed-submitted).total_seconds() > 30
                    or any(v not in (0, 1) for v in facts.values())
                    or fields['paused'] != '1' or fields['date'] != request['source_game_date']
                    or character(fields['player']) != proof['typed_fields']['player_character']
                    or character(fields['root']) != character(fields['player'])):
                return None
            answers.append({'phase': 'complete', 'execution_status': 'native_guards_measured',
                'native_facts': facts, 'atomic_collision_safety': 'UNQUALIFIED',
                'source_line': record['raw'].rstrip('\r\n'),
                'terminal_evidence': {**deepcopy(poll), 'records': [deepcopy(record)]}})
        if len(answers) > 1 and any(a['source_line'] != answers[0]['source_line'] for a in answers[1:]):
            return None
        return answers[0] if answers else None
    except (KeyError, ValueError, TypeError, RuntimeError):
        return None


def native_guard_widget(context):
    """Use boolean native consumers, without inventing a CString edit-action ABI."""
    number = lambda k: f"FixedPointToInt(GetGlobalVariable('ck3rt_{k}').GetValueWithDefault('(CFixedPoint)-1'))"
    stage = lambda value: f"EqualTo_int32({number('guard_stage')}, '(int32){value}')"
    call = lambda name: f"[GetScriptedGui('{name}').Execute(GuiScope.SetRoot(GetPlayer.MakeScope).End)]"
    valid = lambda name: f"GetScriptedGui('{name}').IsValid(GuiScope.SetRoot(GetPlayer.MakeScope).End)"
    steps = []
    if context == 'hud':
        steps.append(('open_pause', f"And({valid('ck3rt_guard_open_gui')}, And(Not(IsPauseMenuShown), IsGamePaused))", ['[OnPauseMenu]']))
    elif context == 'frontend_ingame_menu':
        steps.append(('open_save', f"And({valid('ck3rt_guard_open_gui')}, And(IsGamePaused, Not(GameHasMultiplePlayers)))",
                      [call('ck3rt_guard_open_gui'), '[PauseMenu.Save]']))
    elif context == 'window_save_game':
        for key, getter in (('overwrite', 'SaveGameWindow.IsOverwrite'), ('valid', 'SaveGameWindow.IsSaveNameOk'),
                            ('saving', 'SaveGameWindow.IsSaving')):
            for value in (0, 1):
                steps.append((key+str(value), f"And({valid(f'ck3rt_guard_{key}_{value}_gui')}, "+(getter if value else f'Not({getter})')+')',
                              [call(f'ck3rt_guard_{key}_{value}_gui')]))
        for value in (0, 1):
            steps.append(('local'+str(value), f"And({valid(f'ck3rt_guard_local_{value}_gui')}, "+('Not(CloudSaveData.ShouldSaveToCloud)' if value else
                         'CloudSaveData.ShouldSaveToCloud')+')', [call(f'ck3rt_guard_local_{value}_gui')]))
        ready = valid('ck3rt_guard_finish_gui')
        for key, getter in (('overwrite', 'SaveGameWindow.IsOverwrite'), ('valid', 'SaveGameWindow.IsSaveNameOk'),
                            ('saving', 'SaveGameWindow.IsSaving'), ('local', 'Not(CloudSaveData.ShouldSaveToCloud)')):
            matches = f"Or(And(EqualTo_int32({number('guard_'+key)}, '(int32)1'), {getter}), And(EqualTo_int32({number('guard_'+key)}, '(int32)0'), Not({getter})))"
            ready = f'And({ready}, {matches})'
        steps.append(('finish', f'And({stage(1)}, {ready})',
                      [call('ck3rt_guard_finish_gui'), '[SaveGameWindow.Cancel]']))
    else:
        raise ValueError('fixed native guard context required')
    out = ['\t# CK3RT_NATIVE_GUARD_BEGIN']
    for name, condition, callbacks in steps:
        cloud = name.startswith('local') or name == 'finish'
        out += ['\twidget = {', f'\t\tname = "ck3rt_native_guard_{name}"', '\t\tsize = { 1 1 }',
                '\t\talwaystransparent = yes']
        if cloud:
            out += ['\t\tdatacontext = "[SaveGameWindow.AccessCloudData]"']
        out += ['\t\tstate = {', f'\t\t\tname = ck3rt_native_guard_{name}',
                f'\t\t\ttrigger_when = "[{condition}]"', '\t\t\tduration = 0.01', '\t\t\talpha = 0',
                *[f'\t\t\ton_start = "{callback}"' for callback in callbacks], '\t\t}', '\t}']
    return '\n'.join(out + ['\t# CK3RT_NATIVE_GUARD_END'])+'\n'


def native_guard_scripted_guis():
    guard = ('exists = global_var:ck3rt_gui_actor this = global_var:ck3rt_gui_actor '
             'exists = global_var:ck3rt_guard_stage')
    effect = lambda condition, body: f'effect = {{ if = {{ limit = {{ {condition} }} {body} }} }}'
    out = ['# CK3RT_NATIVE_GUARD_BEGIN', 'ck3rt_guard_open_gui = { scope = character',
           f'    is_valid = {{ {guard} global_var:ck3rt_guard_stage = 0 }}',
           '    '+effect(guard+' global_var:ck3rt_guard_stage = 0', 'set_global_variable = { name = ck3rt_guard_stage value = 1 }')+' }']
    for key in ('overwrite', 'valid', 'saving', 'local'):
        for value in (0, 1):
            out += [f'ck3rt_guard_{key}_{value}_gui = {{ scope = character',
                    f'    is_valid = {{ {guard} global_var:ck3rt_guard_stage = 1 }}',
                    '    '+effect(guard+' global_var:ck3rt_guard_stage = 1', f'set_global_variable = {{ name = ck3rt_guard_{key} value = {value} }}')+' }']
    out += ['ck3rt_guard_finish_gui = { scope = character',
            f'    is_valid = {{ {guard} global_var:ck3rt_guard_stage = 1',
            *[f'        global_var:ck3rt_guard_{key} >= 0 global_var:ck3rt_guard_{key} <= 1'
              for key in ('overwrite', 'valid', 'saving', 'local')], '    }',
            '    '+effect(guard+' global_var:ck3rt_guard_stage = 1 '+' '.join(
                f'global_var:ck3rt_guard_{key} >= 0 global_var:ck3rt_guard_{key} <= 1'
                for key in ('overwrite', 'valid', 'saving', 'local')),
                'set_global_variable = { name = ck3rt_guard_stage value = 2 } debug_log = "ck3rt_native_guard_line"')+' }',
            '# CK3RT_NATIVE_GUARD_END']
    return '\n'.join(out)+'\n'


CHECKPOINT_OPS = {'owned_save': 3, 'owned_mark_b': 4, 'owned_load': 5}
NATIVE_CHECKPOINT_RECIPE = 'native-default-local-v1'


def native_checkpoint(request):
    from runtime_checkpoint import RECIPE
    recipe = request.get('checkpoint_context', {}).get('recipe')
    if recipe not in (None, NATIVE_CHECKPOINT_RECIPE, RECIPE):
        raise ValueError('unknown checkpoint recipe; preserve its original interpretation')
    return recipe in (NATIVE_CHECKPOINT_RECIPE, RECIPE)


def runtime_checkpoint_request(request):
    from runtime_checkpoint import RECIPE
    return request.get('checkpoint_context', {}).get('recipe') == RECIPE


def _checkpoint_deadline(request):
    """The original native request window, capped by the original owned operation."""
    submitted = datetime.fromisoformat(request['submitted_at_utc'])
    from datetime import timedelta
    deadline = submitted + timedelta(seconds=30)
    if runtime_checkpoint_request(request):
        from runtime_checkpoint import SaveContext, LoadContext
        context = request['checkpoint_context']
        schema = SaveContext if request['operation'] == 'owned_save' else LoadContext
        schema.from_dict(context)
        deadline = min(deadline, datetime.fromisoformat(context['deadline_at_utc']))
        if 'deadline_at_utc' in request:
            deadline = min(deadline, datetime.fromisoformat(request['deadline_at_utc']))
    return deadline


def checkpoint_op(request):
    return CHECKPOINT_OPS[request['operation']] + (3 if native_checkpoint(request) else 0)


def compile_checkpoint(request):
    from transport import _actor_halves
    if runtime_checkpoint_request(request):
        _checkpoint_deadline(request)  # Validate the immutable context before interpolation.
        if any(request.get(key) != value for key, value in request['checkpoint_context']['binding'].items()):
            raise ValueError('checkpoint compiler uses another issuing binding')
    source = compile_clock({**request, 'operation': 'pause_to'}).replace('name = ck3rt_gui_op value = 1',
                                           f'name = ck3rt_gui_op value = {checkpoint_op(request)}')
    source = source.replace('name = ck3rt_gui_op value = 2',
                           f'name = ck3rt_gui_op value = {checkpoint_op(request)}')
    hi, lo = _actor_halves(request['actor']['id'])
    tail = f'\n    set_global_variable = {{ name = ck3rt_gui_actor_hi value = {hi} }}\n    set_global_variable = {{ name = ck3rt_gui_actor_lo value = {lo} }}\n'
    if native_checkpoint(request):
        tail += '    set_global_variable = { name = ck3rt_native_recipe value = 1 }\n'
        if request['operation'] == 'owned_save':
            tail += ('    set_global_variable = { name = ck3rt_native_save_stage value = 0 }\n'
                     '    set_global_variable = { name = ck3rt_native_save_edited value = 0 }\n')
    if request['operation'] == 'owned_load':
        tail += '    set_global_variable = { name = ck3rt_load_stage value = 10 }\n'
        if runtime_checkpoint_request(request):
            saved = request['checkpoint_context']['save_request']
            # This request's fresh actor/claim arms B. A standalone mark-B action is optional.
            tail += (f'    set_global_variable = {{ name = ck3rt_checkpoint_epoch value = {saved["epoch"]} }}\n'
                     f'    set_global_variable = {{ name = ck3rt_checkpoint_req value = {saved["request_id"]} }}\n'
                     '    set_global_variable = { name = ck3rt_checkpoint_marker value = 2 }\n')
    if runtime_checkpoint_request(request):
        tail += (f'    debug_log = "ck3rt_checkpoint_progress> v=1 epoch={request["epoch"]} '
                 f'req={request["request_id"]} op={checkpoint_op(request)} stage=reservation_staged"\n')
    source = source.rstrip()[:-1] + tail + '}\n'
    return source


def parked_load_script(request):
    """Only the old B arm can enable OnLoad; after A loads this emits read-only evidence."""
    saved = request['checkpoint_context']['save_request']
    epoch, req = request['epoch'], request['request_id']
    source = (f'if = {{ limit = {{ global_var:ck3rt_gui_epoch = {epoch} global_var:ck3rt_gui_id = {req} '
            'global_var:ck3rt_load_stage = 2 global_var:ck3rt_checkpoint_marker = 2 } '
            'set_global_variable = { name = ck3rt_load_stage value = 3 } }\n'
            f'if = {{ limit = {{ global_var:ck3rt_checkpoint_epoch = {epoch} '
            f'global_var:ck3rt_checkpoint_req = {saved["request_id"]} global_var:ck3rt_checkpoint_marker = 1 '
            'NOT = { exists = global_var:ck3rt_load_stage } NOT = { exists = global_var:ck3rt_gui_stage } '
            'NOT = { exists = global_var:ck3rt_wire_ready } NOT = { exists = global_var:ck3rt_guard_stage } '
            'NOT = { exists = global_var:ck3rt_wire_checkpoint_save } NOT = { exists = global_var:ck3rt_wire_checkpoint_load } '
            'NOT = { exists = global_var:ck3rt_wire_checkpoint_request } } '
            f'debug_log = "ck3rt> v=1 kind=load_witness epoch={epoch} req={req} '
            f'saved_req={saved["request_id"]} marker=[GetGlobalVariable(\'ck3rt_checkpoint_marker\').GetValue] '
            'paused=[Select_CString(IsGamePaused, \'1\', \'0\')] '
            'date=[GetCurrentDate.GetYear].[GetCurrentDate.GetMonthOfYear].[GetCurrentDate.GetDayOfMonth] '
            'player=[GetPlayer.GetID] root=[GetPlayer.GetID] arms=0" }\n')
    if native_checkpoint(request):
        source = source.replace('global_var:ck3rt_load_stage = 2 ', 'global_var:ck3rt_load_stage = 12 ', 1)
        source = source.replace('NOT = { exists = global_var:ck3rt_gui_stage } ',
            'NOT = { exists = global_var:ck3rt_gui_stage } NOT = { exists = global_var:ck3rt_native_recipe } '
            'NOT = { exists = global_var:ck3rt_native_save_stage } NOT = { exists = global_var:ck3rt_native_save_edited } ', 1)
    if runtime_checkpoint_request(request):
        source = source.replace(f'global_var:ck3rt_checkpoint_epoch = {epoch} ',
                                f'global_var:ck3rt_checkpoint_epoch = {saved["epoch"]} ', 1)
        source = source.replace(f'saved_req={saved["request_id"]} ',
                                f'saved_epoch={saved["epoch"]} saved_req={saved["request_id"]} ', 1)
        source = source.replace('root=[GetPlayer.GetID]',
            "root=[GetGlobalVariable('ck3rt_checkpoint_saved_root').Char.GetID]", 1)
    return source


def native_checkpoint_advance(request, phase):
    """A durable original claim authorizes one stage transition, never another request."""
    if not native_checkpoint(request):
        raise ValueError('native stage publication cannot reinterpret a Text request')
    key, before, after = {'native_toggle_intent': ('native_save_stage', 4, 5),
                          'native_save_intent': ('native_save_stage', 8, 9),
                          'native_load_ready': ('load_stage', 1, 11)}[phase]
    return (f'if = {{ limit = {{ global_var:ck3rt_gui_epoch = {request["epoch"]} '
            f'global_var:ck3rt_gui_id = {request["request_id"]} global_var:ck3rt_native_recipe = 1 global_var:ck3rt_gui_op = {checkpoint_op(request)} '
            f'global_var:ck3rt_{key} = {before} }} '
            f'set_global_variable = {{ name = ck3rt_{key} value = {after} }} }}\n')


def native_load_cursor_script(request, scan, index):
    """Advance only the captured row of the original native load scan."""
    stage = 1 if scan == 0 else 12
    return (f'if = {{ limit = {{ global_var:ck3rt_gui_epoch = {request["epoch"]} '
            f'global_var:ck3rt_gui_id = {request["request_id"]} global_var:ck3rt_gui_op = 8 '
            'global_var:ck3rt_native_recipe = 1 global_var:ck3rt_checkpoint_marker = 2 '
            f'global_var:ck3rt_load_stage = {stage} global_var:ck3rt_load_scan_cursor = {index} }} '
            f'set_global_variable = {{ name = ck3rt_load_scan_cursor value = {index + 1} }} }}\n')


def checkpoint_scripted_guis():
    from transport import _actor_halves
    guard = ('exists = global_var:ck3rt_gui_actor this = global_var:ck3rt_gui_actor '
             'global_var:ck3rt_gui_stage = 0')
    out = ['# CK3RT_CHECKPOINT_BEGIN']
    for name, op in (('save', 3), ('b', 4), ('native_b', 7)):
        op_guard = guard + f' global_var:ck3rt_gui_op = {op}'
        if op == 3:
            op_guard += ' NOT = { exists = global_var:ck3rt_native_recipe }'
        op_guard = ('trigger_if = { limit = { exists = global_var:ck3rt_gui_stage '
                    f'exists = global_var:ck3rt_gui_op exists = global_var:ck3rt_gui_actor }} {op_guard} }} '
                    'trigger_else = { always = no }')
        changes = ['remove_global_variable = ' + key for key in
                   ('ck3rt_wire_ready', 'ck3rt_gui_stage', 'ck3rt_guard_stage', 'ck3rt_load_stage',
                     'ck3rt_wire_checkpoint_save', 'ck3rt_wire_checkpoint_load', 'ck3rt_wire_checkpoint_request',
                     'ck3rt_native_recipe', 'ck3rt_native_save_stage', 'ck3rt_native_save_edited')]
        if op == 3:
            changes += [f'set_global_variable = {{ name = ck3rt_checkpoint_{k} value = global_var:ck3rt_gui_{v} }}'
                        for k, v in (('epoch', 'epoch'), ('req', 'id'), ('actor_hi', 'actor_hi'), ('actor_lo', 'actor_lo'))]
        changes += [f'set_global_variable = {{ name = ck3rt_checkpoint_marker value = {1 if op == 3 else 2} }}']
        out += [f'ck3rt_checkpoint_{name}_gui = {{ scope = character',
                f'    is_valid = {{ {op_guard} }}',
                f'    effect = {{ if = {{ limit = {{ {op_guard} }} '+ ' '.join(changes)+' } } }']
    out += ['ck3rt_checkpoint_return_gui = { scope = character effect = { '
            'set_global_variable = { name = ck3rt_checkpoint_result_root value = this } '
            'debug_log = "ck3rt_checkpoint_line" } }',
            'ck3rt_load_open_gui = { scope = character is_valid = { global_var:ck3rt_load_stage = 10 } '
            'effect = { if = { limit = { global_var:ck3rt_load_stage = 10 } set_global_variable = { name = ck3rt_load_stage value = 1 } } } }',
            'ck3rt_load_select_gui = { scope = character',
            '    is_valid = { OR = { global_var:ck3rt_load_stage = 1 global_var:ck3rt_load_stage = 11 } }',
            '    effect = { if = { limit = { global_var:ck3rt_load_stage = 1 } set_global_variable = { name = ck3rt_load_stage value = 2 } } '
            'if = { limit = { global_var:ck3rt_load_stage = 11 global_var:ck3rt_native_recipe = 1 } '
            'set_global_variable = { name = ck3rt_load_scan_cursor value = 0 } '
            'set_global_variable = { name = ck3rt_load_stage value = 12 } } } }',
            'ck3rt_load_issue_gui = { scope = character',
            '    is_valid = { global_var:ck3rt_load_stage = 3 global_var:ck3rt_checkpoint_marker = 2 }',
            '    effect = { if = { limit = { global_var:ck3rt_load_stage = 3 global_var:ck3rt_checkpoint_marker = 2 } '
            'remove_global_variable = ck3rt_load_stage remove_global_variable = ck3rt_gui_stage '
            'remove_global_variable = ck3rt_wire_ready remove_global_variable = ck3rt_native_recipe } } }',
            native_save_scripted_guis(), _native_load_open_scripted_guis(),
            checkpoint_menu_context_scripted_gui(), '# CK3RT_CHECKPOINT_END']
    return '\n'.join(out)+'\n'


_NATIVE_SAVE_TRANSITIONS = (
    ('pause', 0, 1), ('open', 1, 2), ('freeze', 2, 3),
    ('toggle_intent', 3, 4), ('toggle', 5, 6), ('local', 3, 7),
    ('toggled_local', 6, 7), ('intent', 7, 8),
)


def native_save_scripted_guis():
    guard = ('exists = global_var:ck3rt_gui_actor this = global_var:ck3rt_gui_actor '
             'global_var:ck3rt_gui_stage = 0 global_var:ck3rt_gui_op = 6 global_var:ck3rt_native_recipe = 1')
    out = []
    for name, before, after in _NATIVE_SAVE_TRANSITIONS:
        condition = guard + f' global_var:ck3rt_native_save_stage = {before} global_var:ck3rt_native_save_edited = 0'
        phase = {'pause': 'native_pause_ready', 'open': 'native_save_open_claimed',
                 'freeze': 'native_save_window_ready', 'local': 'native_save_local_ready',
                 'toggled_local': 'native_save_local_ready',
                 'intent': 'native_save_intent_staged'}.get(name)
        progress = (' debug_log = "ck3rt_checkpoint_progress> v=1 '
            + ('authority=NONAUTHORITY ' if name == 'intent' else '') +
            "epoch=[GetGlobalVariable('ck3rt_gui_epoch').GetValue] "
            "req=[GetGlobalVariable('ck3rt_gui_id').GetValue] "
            f"op=[GetGlobalVariable('ck3rt_gui_op').GetValue] stage={phase}\"" if phase else '')
        # Only the eligible window state calls an intent effect. Capture its
        # actual character receiver and report before the host can arm Save.
        report = (' set_global_variable = { name = ck3rt_native_save_callback_receiver value = this } '
                  f'debug_log = "ck3rt_native_save_{name}_line"'
                  if name in {'toggle_intent', 'intent'} else '')
        out.append(f'ck3rt_native_save_{name}_gui = {{ scope = character is_valid = {{ {condition} }} '
            f'effect = {{ if = {{ limit = {{ {condition} }} '
            f'set_global_variable = {{ name = ck3rt_native_save_stage value = {after} }}{report}{progress} }} }} }}')
    lost = ('exists = global_var:ck3rt_gui_actor this = global_var:ck3rt_gui_actor '
            + ' '.join(f'exists = global_var:ck3rt_{key}' for key in
                       ('gui_stage', 'gui_op', 'native_recipe', 'native_save_stage', 'native_save_edited')) + ' '
            'global_var:ck3rt_gui_stage = 0 global_var:ck3rt_gui_op = 6 global_var:ck3rt_native_recipe = 1 '
            'global_var:ck3rt_native_save_stage >= 2 global_var:ck3rt_native_save_stage <= 9')
    # Retain the generic entry for old callers. Fixed entry names distinguish
    # event origins without introducing UI argument evaluation into invalidation.
    for reason in ('legacy_unspecified', 'hide', 'edit', 'cancel'):
        suffix = '' if reason == 'legacy_unspecified' else '_' + reason
        out.append(f'ck3rt_native_save_lost{suffix}_gui = {{ scope = character '
            f'effect = {{ if = {{ limit = {{ {lost} }} '
            'debug_log = "ck3rt_checkpoint_progress> v=1 authority=NONAUTHORITY '
            "epoch=[GetGlobalVariable('ck3rt_gui_epoch').GetValueWithDefault('(CFixedPoint)-1')] "
            "req=[GetGlobalVariable('ck3rt_gui_id').GetValueWithDefault('(CFixedPoint)-1')] op=6 "
            f'stage=native_save_invalidated reason={reason} '
            "previous_native_stage=[GetGlobalVariable('ck3rt_native_save_stage').GetValue] "
            "previous_edited=[GetGlobalVariable('ck3rt_native_save_edited').GetValue] "
            'root=[ROOT.Char.GetID]" '
            'set_global_variable = { name = ck3rt_native_save_edited value = 1 } '
            'set_global_variable = { name = ck3rt_native_save_stage value = 99 } } } }')
    issue = guard + ' global_var:ck3rt_native_save_stage = 9 global_var:ck3rt_native_save_edited = 0'
    changes = ' '.join('remove_global_variable = '+key for key in ('ck3rt_wire_ready', 'ck3rt_gui_stage',
        'ck3rt_guard_stage', 'ck3rt_load_stage', 'ck3rt_wire_checkpoint_save', 'ck3rt_wire_checkpoint_load',
        'ck3rt_wire_checkpoint_request', 'ck3rt_native_recipe', 'ck3rt_native_save_stage', 'ck3rt_native_save_edited',
        'ck3rt_native_save_callback_receiver'))
    changes += ' ' + ' '.join(f'set_global_variable = {{ name = ck3rt_checkpoint_{k} value = global_var:ck3rt_gui_{v} }}'
        for k, v in (('epoch', 'epoch'), ('req', 'id'), ('actor_hi', 'actor_hi'), ('actor_lo', 'actor_lo')))
    changes += ' set_global_variable = { name = ck3rt_checkpoint_marker value = 1 }'
    changes += ' set_global_variable = { name = ck3rt_checkpoint_saved_root value = this }'
    changes += ' debug_log = "ck3rt_native_save_dearmed"'
    out.append(f'ck3rt_native_save_issue_gui = {{ scope = character is_valid = {{ {issue} }} '
               f'effect = {{ if = {{ limit = {{ {issue} }} {changes} }} }} }}')
    out.append('ck3rt_native_save_ready_gui = { scope = character is_valid = { '
               'trigger_if = { limit = { exists = global_var:ck3rt_checkpoint_saved_root '
               'exists = global_var:ck3rt_checkpoint_marker exists = global_var:ck3rt_checkpoint_epoch '
               'exists = global_var:ck3rt_checkpoint_req exists = global_var:ck3rt_gui_epoch '
               'exists = global_var:ck3rt_gui_id } this = global_var:ck3rt_checkpoint_saved_root '
               'global_var:ck3rt_checkpoint_marker = 1 '
               'global_var:ck3rt_checkpoint_epoch = global_var:ck3rt_gui_epoch '
               'global_var:ck3rt_checkpoint_req = global_var:ck3rt_gui_id '
               'NOT = { exists = global_var:ck3rt_gui_stage } '
               'NOT = { exists = global_var:ck3rt_native_save_stage } } '
               'trigger_else = { always = no } } }')
    out.append('ck3rt_native_load_context_gui = { scope = character is_valid = { '
        'exists = global_var:ck3rt_gui_actor this = global_var:ck3rt_gui_actor global_var:ck3rt_gui_stage = 0 '
        'global_var:ck3rt_gui_op = 8 global_var:ck3rt_native_recipe = 1 global_var:ck3rt_checkpoint_marker = 2 } }')
    return '\n'.join(out)


def native_name_alias(*, saved=False):
    prefix = 'ck3rt_checkpoint_' if saved else 'ck3rt_gui_'
    req = 'req' if saved else 'id'
    key = ("Concatenate('ck3rt_native_default_', Concatenate(IntToString(FixedPointToInt(GetGlobalVariable('"+prefix+
           "epoch').GetValue)), Concatenate('_', IntToString(FixedPointToInt(GetGlobalVariable('"+prefix+req+"').GetValue)))))")
    return key, f'GetVariableSystem.Get({key})'


def checkpoint_menu_context_call(point):
    """Capture UI values without making a Character root or claiming an action."""
    if point not in (1, 2, 3):
        raise ValueError('fixed diagnostic menu point required')
    values = [('point', f"'(CFixedPoint){point}'")]
    values += [(key, f"Select_CFixedPoint({getter}, '1', '0')") for key, getter in
               (('player_valid', 'GetPlayer.IsValid'), ('menu_shown', 'IsPauseMenuShown'),
                ('paused', 'IsGamePaused'))]
    values += [(key, f'IntToFixedPoint(GetCurrentDate.Get{getter})') for key, getter in
               (('year', 'Year'), ('month', 'MonthOfYear'), ('day', 'DayOfMonth'))]
    values += [(key, f"GetGlobalVariable('ck3rt_{variable}').GetValueWithDefault('(CFixedPoint)-1')")
               for key, variable in (('epoch', 'gui_epoch'), ('req', 'gui_id'), ('op', 'gui_op'),
                    ('gui_stage', 'gui_stage'), ('recipe', 'native_recipe'),
                    ('native_stage', 'native_save_stage'), ('edited', 'native_save_edited'))]
    scope = 'GuiScope' + ''.join(f".AddScope('ck3rt_ui_{key}', MakeScopeValue({getter}))"
                               for key, getter in values) + '.End'
    return f"[GetScriptedGui('ck3rt_checkpoint_menu_context_gui').Execute({scope})]"


def checkpoint_menu_context_scripted_gui():
    """An omitted-scope, log-only diagnostic; missing rows never gate a request."""
    value = lambda key: f"[SCOPE.GetValue('ck3rt_ui_{key}')|0]"
    fields = ' '.join(f'{key}={value(key)}' for key in ('epoch', 'req', 'op', 'gui_stage',
        'recipe', 'native_stage', 'edited', 'point', 'player_valid', 'menu_shown', 'paused'))
    fields += f" date={value('year')}.{value('month')}.{value('day')}"
    return ('ck3rt_checkpoint_menu_context_gui = {\n'
            '    # No Character root, is_valid, action mutation or authority.\n'
            '    effect = { debug_log = "ck3rt_checkpoint_progress> v=1 '
            f'authority=NONAUTHORITY stage=menu_context {fields}" }}\n' + '}')


def checkpoint_menu_context_widget():
    """Separate root/create, root/shown and child/shown diagnostic callbacks."""
    return ('# CK3RT_MENU_CONTEXT_BEGIN\n'
            f'\toncreate = "{checkpoint_menu_context_call(1)}"\n'
            '\tstate = {\n\t\tname = ck3rt_checkpoint_menu_context_shown\n'
            '\t\ttrigger_when = "[IsPauseMenuShown]"\n\t\tduration = 0.01\n'
            f'\t\ton_start = "{checkpoint_menu_context_call(2)}"\n\t}}\n' +
            _checkpoint_widget('menu_context_child', 'IsPauseMenuShown',
                               [checkpoint_menu_context_call(3)]) +
            '# CK3RT_MENU_CONTEXT_END\n')


def _native_save_direct_guard(name):
    """Expose the existing effect predecessor to the GUI dependency tracker."""
    before = 9 if name == 'issue' else next(before for key, before, _ in _NATIVE_SAVE_TRANSITIONS if key == name)
    fields = (('gui_stage', 0), ('gui_op', 6), ('native_recipe', 1),
              ('native_save_stage', before), ('native_save_edited', 0))
    predicates = [f"EqualTo_int32(FixedPointToInt(GetGlobalVariable('ck3rt_{key}').GetValueWithDefault('(CFixedPoint)-1')), '(int32){value}')"
                  for key, value in fields]
    result = predicates[-1]
    for predicate in reversed(predicates[:-1]):
        result = f'And({predicate}, {result})'
    return result


def native_save_lost_call(reason):
    if reason not in {'hide', 'edit', 'cancel'}:
        raise ValueError('fixed native Save lifetime event required')
    return f"[GetScriptedGui('ck3rt_native_save_lost_{reason}_gui').Execute(GuiScope.SetRoot(GetPlayer.MakeScope).End)]"


def native_save_widget(context):
    """Keep names in native CString storage; only integer/Boolean facts reach commands."""
    call = lambda name: f"[GetScriptedGui('ck3rt_native_save_{name}_gui').Execute(GuiScope.SetRoot(GetPlayer.MakeScope).End)]"
    def valid(name):
        direct = _native_save_direct_guard(name)
        single_execute = ((context == 'frontend_ingame_menu' and name == 'pause')
            or (context == 'window_save_game' and name in {'local', 'toggled_local', 'toggle_intent', 'intent', 'issue'}))
        if single_execute:
            return direct  # The effect checks its original actor and predecessor.
        return (f"And({direct}, "
                f"GetScriptedGui('ck3rt_native_save_{name}_gui').IsValid(GuiScope.SetRoot(GetPlayer.MakeScope).End))")
    same_date = 'IsGamePaused'
    for part, field in (('Year', 'year'), ('MonthOfYear', 'month'), ('DayOfMonth', 'day')):
        same_date = f"And({same_date}, EqualTo_int32(GetCurrentDate.Get{part}, FixedPointToInt(GetGlobalVariable('ck3rt_gui_{field}').GetValue)))"
    steps = []
    if context == 'hud':
        steps.append(('pause', f'And({same_date}, And(Not(IsPauseMenuShown), {valid("pause")}))',
                      [call('pause'), '[OnPauseMenu]']))
    elif context == 'frontend_ingame_menu':
        # The HUD timeline is hidden while this menu is shown. Its existing-menu
        # transition belongs to the actual menu root, beside the Save callback.
        steps.append(('pause_existing', f'And({same_date}, And(IsPauseMenuShown, {valid("pause")}))', [call('pause')]))
        steps.append(('open', f'And({same_date}, And(Not(GameHasMultiplePlayers), {valid("open")}))',
                      [call('open'), '[PauseMenu.Save]']))
    elif context == 'window_save_game':
        key, alias = native_name_alias()
        ticket = f"Concatenate({key}, '_save_ticket')"
        name_ok = f"And(Not(EqualTo_string({alias}, '')), EqualTo_string(SaveGameWindow.GetDefaultSaveName, {alias}))"
        eligible = f'And({same_date}, And({name_ok}, And(Not(SaveGameWindow.IsOverwrite), And(SaveGameWindow.IsSaveNameOk, Not(SaveGameWindow.IsSaving)))))'
        steps.append(('freeze', f"And({same_date}, And({valid('freeze')}, EqualTo_string({alias}, '')))",
                      [call('freeze'), f'[GetVariableSystem.Set({key}, SaveGameWindow.GetDefaultSaveName)]',
                       f"[GetVariableSystem.Set({ticket}, 'ready')]"]))
        for name in ('local', 'toggled_local'):
            steps.append((name, f"And({valid(name)}, And({eligible}, Not(CloudSaveData.ShouldSaveToCloud)))", [call(name)]))
        steps.append(('toggle_intent', f"And({valid('toggle_intent')}, And({eligible}, And(CloudSaveData.ShouldSaveToCloud, CloudSaveData.AreCloudSavesAvailable)))",
                      [call('toggle_intent')]))
        steps.append(('toggle', f"And({valid('toggle')}, And({eligible}, And(CloudSaveData.ShouldSaveToCloud, CloudSaveData.AreCloudSavesAvailable)))",
                      [call('toggle')]))
        steps.append(('toggle_native', f"And({valid('toggled_local')}, And({eligible}, And(CloudSaveData.ShouldSaveToCloud, CloudSaveData.AreCloudSavesAvailable)))",
                      ['[CloudSaveData.OnCloudSaveClick]']))
        steps.append(('intent', f"And({valid('intent')}, And({eligible}, Not(CloudSaveData.ShouldSaveToCloud)))",
                      [call('intent')]))
        steps.append(('issue', f"And({valid('issue')}, And({eligible}, Not(CloudSaveData.ShouldSaveToCloud)))",
                      [call('issue')]))
        # The native call can run before a sibling ScriptedGui action. Use the
        # committed world marker to enter a separate state, and consume a UI-only
        # ticket so a serialized marker cannot arm another Save after Load.
        ready = "GetScriptedGui('ck3rt_native_save_ready_gui').IsValid(GuiScope.SetRoot(GetPlayer.MakeScope).End)"
        steps.append(('consume', f"And({ready}, And(EqualTo_string(GetVariableSystem.Get({ticket}), 'ready'), And({eligible}, Not(CloudSaveData.ShouldSaveToCloud))))",
                      [f"[GetVariableSystem.Clear({ticket})]", '[SaveGameWindow.Save]',
                       "[GetScriptedGui('ck3rt_checkpoint_return_gui').Execute(GuiScope.SetRoot(GetPlayer.MakeScope).End)]"]))
    out = '# CK3RT_NATIVE_SAVE_BEGIN\n'
    if context == 'frontend_ingame_menu':
        out += checkpoint_menu_context_widget()
    for name, condition, callbacks in steps:
        widget = _checkpoint_widget('native_save_'+name, condition, callbacks)
        if context == 'window_save_game':
            widget = widget.replace('\t\tsize', '\t\tdatacontext = "[SaveGameWindow.AccessCloudData]"\n\t\tsize', 1)
        out += widget
    return out+'# CK3RT_NATIVE_SAVE_END\n'


def native_save_intent_localization(step):
    """Report the passed window predicates and the live request, date and actors."""
    if type(step) is not int or step not in (1, 2):
        raise ValueError('fixed native Save intent step required')
    return (f'ck3rt> v=1 kind=checkpoint op=6 marker=0 step={step} '
            "epoch=[GetGlobalVariable('ck3rt_gui_epoch').GetValue] "
            "req=[GetGlobalVariable('ck3rt_gui_id').GetValue] "
            "save_req=[GetGlobalVariable('ck3rt_gui_id').GetValue] "
            f'name_ok=1 local={step - 1} valid=1 overwrite=0 saving=0 '
            "paused=[Select_CString(IsGamePaused, '1', '0')] "
            "player=[GetPlayer.GetID] root=[GetGlobalVariable('ck3rt_native_save_callback_receiver').Char.GetID] "
            "date=[GetCurrentDate.GetYear].[GetCurrentDate.GetMonthOfYear].[GetCurrentDate.GetDayOfMonth]")


def _checkpoint_state(name, condition, callbacks, *, finish=()):
    return '\n'.join(['\t\tstate = {', f'\t\t\tname = ck3rt_checkpoint_{name}',
        f'\t\t\ttrigger_when = "[{condition}]"', '\t\t\tduration = 0.01', '\t\t\talpha = 0',
        *[f'\t\t\ton_start = "{callback}"' for callback in callbacks],
        *[f'\t\t\ton_finish = "{callback}"' for callback in finish], '\t\t}'])+'\n'


def _checkpoint_widget(name, condition, callbacks, *, finish=()):
    return (f'\twidget = {{\n\t\tname = "ck3rt_checkpoint_{name}"\n\t\tsize = {{ 1 1 }}\n'
            '\t\talwaystransparent = yes\n' + _checkpoint_state(name, condition, callbacks, finish=finish)
            + '\t}\n')


def checkpoint_widget():
    call = lambda n: f"[GetScriptedGui('{n}').Execute(GuiScope.SetRoot(GetPlayer.MakeScope).End)]"
    valid = lambda n: f"GetScriptedGui('{n}').IsValid(GuiScope.SetRoot(GetPlayer.MakeScope).End)"
    out = '# CK3RT_CHECKPOINT_BEGIN\n'
    for name, command in (('save', "[ExecuteConsoleCommand('save_text ck3rt_checkpoint')]"), ('b', None), ('native_b', None)):
        callbacks = [call('ck3rt_checkpoint_'+name+'_gui')]
        if command:
            callbacks.append(command)
        callbacks.append(call('ck3rt_checkpoint_return_gui'))
        out += _checkpoint_widget(name, f"And(IsGamePaused, {valid('ck3rt_checkpoint_'+name+'_gui')})", callbacks)
    stage = "FixedPointToInt(GetGlobalVariable('ck3rt_load_stage').GetValueWithDefault('(CFixedPoint)-1'))"
    out += _checkpoint_widget('open_load', f"And(EqualTo_int32({stage}, '(int32)10'), And(IsGamePaused, Not(IsPauseMenuShown)))", ['[OnPauseMenu]'])
    return out+native_save_widget('hud')+'# CK3RT_CHECKPOINT_END\n'


def checkpoint_load_open_widgets():
    stage = "FixedPointToInt(GetGlobalVariable('ck3rt_load_stage').GetValueWithDefault('(CFixedPoint)-1'))"
    op = "FixedPointToInt(GetGlobalVariable('ck3rt_gui_op').GetValueWithDefault('(CFixedPoint)-1'))"
    scope = 'GuiScope.SetRoot(GetPlayer.MakeScope).End'
    ready = 'And(IsGamePaused, PauseMenu.CanLoadIngame)'
    opening = f"And(EqualTo_int32({stage}, '(int32)10'), {ready})"
    legacy = _checkpoint_widget('pause_load', f"And(EqualTo_int32({op}, '(int32)5'), {opening})",
        [f"[GetScriptedGui('ck3rt_load_open_gui').Execute({scope})]", '[PauseMenu.LoadIngame]'])
    claim = _checkpoint_widget('pause_load_claim', f"And(EqualTo_int32({op}, '(int32)8'), {opening})",
        [f"[GetScriptedGui('ck3rt_load_native_claim_gui').Execute({scope})]"])
    native = (f"And(EqualTo_int32({stage}, '(int32)13'), And({ready}, "
              f"GetScriptedGui('ck3rt_load_open_native_gui').IsValid({scope})))")
    return legacy + claim + _checkpoint_widget('pause_load_native', native, [], finish=['[PauseMenu.LoadIngame]'])


def _native_load_open_scripted_guis():
    common = ('exists = global_var:ck3rt_gui_actor this = global_var:ck3rt_gui_actor '
              'global_var:ck3rt_gui_stage = 0 global_var:ck3rt_gui_op = 8 '
              'global_var:ck3rt_native_recipe = 1 global_var:ck3rt_checkpoint_marker = 2 ')
    log = ('debug_log = "ck3rt_checkpoint_progress> v=1 '
           "epoch=[GetGlobalVariable('ck3rt_gui_epoch').GetValue] "
           "req=[GetGlobalVariable('ck3rt_gui_id').GetValue] op=8 stage={stage} "
           "root=[GetGlobalVariable('ck3rt_gui_actor').Char.GetID]\"")
    result = []
    for name, before, after, boundary in (
        ('native_claim', 10, 13, 'load_open_claimed'),
        ('visible', 13, 1, 'load_window_visible'),
    ):
        guard = common + f'global_var:ck3rt_load_stage = {before}'
        initialize_scan = ('set_global_variable = { name = ck3rt_load_scan_cursor value = 0 } '
                           if after == 1 else '')
        result.append(f'ck3rt_load_{name}_gui = {{ scope = character '
                      f'effect = {{ if = {{ limit = {{ {guard} }} '
                      f'{initialize_scan}'
                      f'set_global_variable = {{ name = ck3rt_load_stage value = {after} }} '
                      + log.format(stage=boundary) + ' } } }')
    result.append('ck3rt_load_open_native_gui = { scope = character is_valid = { '
                  'trigger_if = { limit = { exists = global_var:ck3rt_load_stage } '
                  + common + 'global_var:ck3rt_load_stage = 13 } trigger_else = { always = no } } }')
    # Fixed Root-only observations: no dynamic Console or scalar GUI arguments.
    # These report native predicates but never advance/authorize the operation.
    observation_guard = common + ' OR = { global_var:ck3rt_load_stage = 1 global_var:ck3rt_load_stage = 12 }'
    for boundary in ('model_empty', 'model_nonempty', 'row_valid', 'row_invalid'):
        result.append(f'ck3rt_load_{boundary}_gui = {{ scope = character '
                      f'effect = {{ if = {{ limit = {{ {observation_guard} }} '
                      + log.format(stage='load_' + boundary) + ' } } }')
    report_guard = (observation_guard + ' has_variable = ck3rt_bound_epoch '
                    'var:ck3rt_bound_epoch = global_var:ck3rt_gui_epoch')
    report_log = (log.format(stage='load_reporter_predicate').removesuffix('"')
                  + " load_stage=[GetGlobalVariable('ck3rt_load_stage').GetValue]")
    for key, bits in _load_row_variants():
        flags = ' '.join(f'{name}={bit}' for name, bit in zip(('match', 'local', 'valid', 'selected'), bits))
        result.append(f'ck3rt_load_reporter_{key}_gui = {{ scope = character '
                      f'effect = {{ if = {{ limit = {{ {report_guard} }} '
                      f'{report_log} {flags}" }} }} }}')
    result.append(f'''ck3rt_load_atomic_emit_gui = {{
    scope = character
    effect = {{
        if = {{ limit = {{
            {report_guard}
        }}
            debug_log = "ck3rt> [GetVariableSystem.Get('ck3rt_load_atomic_row')]"
        }}
    }}
}}''')
    return '\n'.join(result)


def inject_load_window_shown(source):
    anchor = '\tname = "ingame_load_ingame"'
    if source.count(anchor) != 1:
        raise ValueError('native Load window anchor changed')
    before, after = source.split(anchor, 1)
    event = '\t\ton_finish = "[GetVariableSystem.Set(\'pause_submenu\', \'load\')]"'
    if after.count(event) != 1:
        raise ValueError('native Load _show completion changed')
    callback = ('\t\ton_finish = "[GetScriptedGui(\'ck3rt_load_visible_gui\').Execute('
                'GuiScope.SetRoot(GetPlayer.MakeScope).End)]"')
    return before + anchor + after.replace(event, event + '\n' + callback, 1)


def _load_row_variants():
    from itertools import product

    for bits in product((0, 1), repeat=4):
        yield ''.join(map(str, bits)), bits


def native_load_row_effects():
    out = []
    for key, _ in _load_row_variants():
        out.append(f'''ck3rt_load_row_{key}_effect = {{
    if = {{ limit = {{ exists = global_var:ck3rt_gui_actor
        global_var:ck3rt_gui_op = 8 global_var:ck3rt_native_recipe = 1
        global_var:ck3rt_checkpoint_marker = 2
        OR = {{ global_var:ck3rt_load_stage = 1 global_var:ck3rt_load_stage = 12 }} }}
        global_var:ck3rt_gui_actor = {{
            if = {{ limit = {{ var:ck3rt_bound_epoch = global_var:ck3rt_gui_epoch }}
                set_global_variable = {{ name = ck3rt_load_report_index value = $index$ }}
                set_global_variable = {{ name = ck3rt_load_report_count value = $count$ }}
                set_global_variable = {{ name = ck3rt_load_report_scan value = 0 }}
                if = {{ limit = {{ global_var:ck3rt_load_stage = 12 }}
                    set_global_variable = {{ name = ck3rt_load_report_scan value = 1 }}
                }}
                debug_log = "ck3rt_load_row_{key}_line"
            }}
        }}
    }}
}}''')
    return '\n'.join(out) + '\n'


def native_load_row_localizations():
    fields = {'epoch': 'gui_epoch', 'req': 'gui_id', 'index': 'load_report_index',
              'count': 'load_report_count', 'scan': 'load_report_scan'}
    prefix = 'ck3rt> v=1 kind=load_item ' + ' '.join(
        f"{key}=[GetGlobalVariable('ck3rt_{value}').GetValue]" for key, value in fields.items())
    return {f'ck3rt_load_row_{key}_line': prefix + f' match={m} local={l} valid={v} selected={s}'
            for key, (m, l, v, s) in _load_row_variants()}


def checkpoint_load_row_hook(source):
    """Add an empty extension only to the actual shipped saved-game row item."""
    anchor = ('\t\t\t\t\t\t\t\t\t\tusing = SubTabShortcut\n')
    if source.count(anchor) != 1 or 'block "ck3rt_ingame_load_row"' in source:
        raise ValueError('shipped saved-game row hook changed or already installed')
    return source.replace(anchor, anchor + '\t\t\t\t\t\t\t\t\t\tblock "ck3rt_ingame_load_row" {}\n', 1)


def inject_checkpoint_load_row_override(source):
    """Only in-game widget_load_game supplies the row extension; frontend stays empty."""
    anchor = '\twidget_load_game = {\n'
    if source.count(anchor) != 1 or '# CK3RT_REAL_LOAD_ROW_BEGIN' in source:
        raise ValueError('in-game real Load row override changed or already installed')
    block = ('\t\t# CK3RT_REAL_LOAD_ROW_BEGIN\n\t\tblockoverride "ck3rt_ingame_load_row" {\n'
             + checkpoint_load_widget(row_only=True)
             + '\t\t}\n\t\t# CK3RT_REAL_LOAD_ROW_END\n')
    return source.replace(anchor, anchor + block, 1)


def checkpoint_load_widget(*, row_only=False):
    """A complete indexed native model precedes selection authorization; no scroll sample counts as complete."""
    stage = "FixedPointToInt(GetGlobalVariable('ck3rt_load_stage').GetValueWithDefault('(CFixedPoint)-1'))"
    call = lambda n: f"[GetScriptedGui('{n}').Execute(GuiScope.SetRoot(GetPlayer.MakeScope).End)]"
    op = "FixedPointToInt(GetGlobalVariable('ck3rt_gui_op').GetValueWithDefault('(CFixedPoint)-1'))"
    legacy = f"EqualTo_int32({op}, '(int32)5')"
    native = f"And(EqualTo_int32({op}, '(int32)8'), EqualTo_int32(FixedPointToInt(GetGlobalVariable('ck3rt_native_recipe').GetValueWithDefault('(CFixedPoint)0')), '(int32)1'))"
    native = f"And({native}, And(IsGamePaused, GetScriptedGui('ck3rt_native_load_context_gui').IsValid(GuiScope.SetRoot(GetPlayer.MakeScope).End)))"
    for part, field in (('Year', 'year'), ('MonthOfYear', 'month'), ('DayOfMonth', 'day')):
        native = f"And({native}, EqualTo_int32(GetCurrentDate.Get{part}, FixedPointToInt(GetGlobalVariable('ck3rt_gui_{field}').GetValue)))"
    _, alias = native_name_alias(saved=True)
    row_name = "GetString_CUTF8String(SaveGameItem.GetName)"
    native_match = f"And(Not(EqualTo_string({alias}, '')), EqualTo_string({row_name}, {alias}))"
    equal_name = f"Or(And({native}, {native_match}), And({legacy}, EqualTo_string({row_name}, 'ck3rt_checkpoint')))"
    # Every interpolated command value below is a GUI-produced integer or fixed Boolean; no filename enters console source.
    pieces = [("kind", "'load_item'"), ('epoch', "IntToString(FixedPointToInt(GetGlobalVariable('ck3rt_gui_epoch').GetValue))"),
              ('req', "IntToString(FixedPointToInt(GetGlobalVariable('ck3rt_gui_id').GetValue))"),
              ('index', 'IntToString(PdxGuiWidget.GetIndexInDataModel)'), ('count', 'IntToString(GetDataModelSize(LoadIngameWindow.GetSaveGames))'),
              ('match', f"Select_CString({equal_name}, '1', '0')"),
              ('local', "Select_CString(SaveGameItem.IsCloudSave, '0', '1')"), ('valid', "Select_CString(SaveGameItem.IsValid, '1', '0')"),
              ('selected', "Select_CString(SaveGameItem.IsSelected, '1', '0')")]
    expr = "'effect { debug_log = \\\"ck3rt> v=1'"
    for key, value in pieces:
        expr = f"Concatenate({expr}, Concatenate(' {key}=', {value}))"
    expr = f"Concatenate({expr}, '\\\" }}')"
    report = f'[ExecuteConsoleCommand({expr})]'
    callbacks = [report, "[ExecuteConsoleCommand('run ck3rt_request.txt')]"]
    states = _checkpoint_state('item',
        f"And({legacy}, Or(EqualTo_int32({stage}, '(int32)1'), EqualTo_int32({stage}, '(int32)2')))", callbacks)
    observing = f"And(GetPlayer.IsValid, Or(EqualTo_int32({stage}, '(int32)1'), EqualTo_int32({stage}, '(int32)12')))"
    for flag, predicate in (('valid', 'SaveGameItem.IsValid'), ('invalid', 'Not(SaveGameItem.IsValid)')):
        states += _checkpoint_state('real_row_' + flag, f'And({observing}, {predicate})',
                                    [call('ck3rt_load_row_' + flag + '_gui')])
    index = 'PdxGuiWidget.GetIndexInDataModel'
    count = 'GetDataModelSize(LoadIngameWindow.GetSaveGames)'
    cursor = "FixedPointToInt(GetGlobalVariable('ck3rt_load_scan_cursor').GetValueWithDefault('(CFixedPoint)-1'))"
    capture = f"And({observing}, And(EqualTo_int32({op}, '(int32)8'), EqualTo_int32({index}, {cursor})))"
    packed = "'v=1 kind=load_item cursor=1'"
    for field, value in (
        ('epoch', "IntToString(FixedPointToInt(GetGlobalVariable('ck3rt_gui_epoch').GetValue))"),
        ('req', "IntToString(FixedPointToInt(GetGlobalVariable('ck3rt_gui_id').GetValue))"),
        ('scan', f"Select_CString(EqualTo_int32({stage}, '(int32)1'), '0', '1')"),
        ('index', f'IntToString({index})'),
        ('count', f'IntToString({count})'),
    ):
        packed = f"Concatenate({packed}, Concatenate(' {field}=', {value}))"
    mailbox = 'ck3rt_load_atomic_row'
    getters = (native_match, 'Not(SaveGameItem.IsCloudSave)', 'SaveGameItem.IsValid', 'SaveGameItem.IsSelected')
    for key, bits in _load_row_variants():
        predicate = capture
        for bit, getter in zip(bits, getters):
            predicate = f"And({predicate}, {getter if bit else f'Not({getter})'})"
        flags = ' '.join(f'{name}={bit}' for name, bit in zip(('match', 'local', 'valid', 'selected'), bits))
        wire = f"Concatenate({packed}, ' {flags}')"
        exact = f"EqualTo_string(GetVariableSystem.Get('{mailbox}'), {wire})"
        states += _checkpoint_state(f'load_reporter_witness_{key}', predicate,
                                    [call(f'ck3rt_load_reporter_{key}_gui')])
        states += _checkpoint_state(f'atomic_row_capture_{key}', f'And({predicate}, Not({exact}))',
                                    [f"[GetVariableSystem.Set('{mailbox}', {wire})]"])
        states += _checkpoint_state(f'atomic_row_emit_{key}', f'And({predicate}, {exact})',
                                    [call('ck3rt_load_atomic_emit_gui')])
    match = f"And({equal_name}, And(Not(SaveGameItem.IsCloudSave), SaveGameItem.IsValid))"
    states += _checkpoint_state('select_legacy',
        f"And(And({legacy}, EqualTo_int32({stage}, '(int32)1')), {match})",
        ['[SaveGameItem.Select]', call('ck3rt_load_select_gui')])
    native_selection = f"And(And({native}, EqualTo_int32({stage}, '(int32)11')), {match})"
    states += _checkpoint_state('select', f'And({native_selection}, Not(SaveGameItem.IsSelected))',
                                ['[SaveGameItem.Select]'])
    states += _checkpoint_state('selection_seen', f'And({native_selection}, SaveGameItem.IsSelected)',
                                [call('ck3rt_load_select_gui')])
    if row_only:
        # States belong directly to the shipped button_saved_games row. A child
        # observer widget would change PdxGuiWidget.GetIndexInDataModel's receiver.
        return states
    rows = ''
    for flag, predicate in (('empty', "EqualTo_int32(GetDataModelSize(LoadIngameWindow.GetSaveGames), '(int32)0')"),
                            ('nonempty', "GreaterThan_int32(GetDataModelSize(LoadIngameWindow.GetSaveGames), '(int32)0')")):
        rows += _checkpoint_widget('load_model_' + flag, f'And({observing}, {predicate})',
                                   [call('ck3rt_load_model_' + flag + '_gui')])
    rows += '\twidget = {\n\t\tdatacontext = "[LoadIngameWindow.GetSelectedSavegame]"\n'+_checkpoint_widget('load',
        f"And(EqualTo_int32({stage}, '(int32)3'), And(LoadIngameWindow.HasSelectedSavegame, {match}))",
        [call('ck3rt_load_issue_gui'), '[LoadIngameWindow.OnLoad]'])+'\t}\n'
    return '# CK3RT_LOAD_MODEL_BEGIN\n'+rows+'# CK3RT_LOAD_MODEL_END\n'


def checkpoint_records(poll, request):
    from observation import _telemetry
    from yu_succession import integer
    if (poll.get('gap') or poll.get('truncated') and not runtime_checkpoint_request(request) or poll.get('live_eligible') is not True
            or poll.get('run_id') != request['run_id'] or poll.get('branch_id') != request['branch_id']
            or poll.get('epoch') != request['epoch'] or poll['next_cursor'].get('historical')
            or poll['next_cursor']['sources']['debug'].get('generation') != request['gui_generation']
            or poll['next_cursor']['sources']['debug'].get('blocked')):
        raise ValueError('checkpoint capture is incomplete/foreign/stale')
    submitted = datetime.fromisoformat(request['submitted_at_utc'])
    answers = []
    context = None
    for row in poll['records']:
        event = row.get('telemetry') or {}
        if event.get('kind') not in {'checkpoint', 'load_item', 'load_witness'}:
            continue
        fields = event['fields']
        if integer(fields.get('epoch')) != request['epoch'] or integer(fields.get('req')) != request['request_id']:
            continue
        observed, modified = (datetime.fromisoformat(row[k]) for k in ('observed_at_utc', 'file_mtime_utc'))
        if (event != _telemetry(row['raw']) or row['source'] != 'debug' or row.get('encoding_error')
                or row.get('generation', request['gui_generation']) != request['gui_generation']
                or not submitted <= modified <= observed <= datetime.now(timezone.utc)
                or observed > _checkpoint_deadline(request) or fields.get('v') != '1'):
            raise ValueError('checkpoint raw original/time/identity differs')
        if context is None:
            context = deepcopy({key: value for key, value in poll.items() if key != 'records'})
        answers.append({'poll': {**context, 'records': [deepcopy(row)]}, 'fields': deepcopy(fields),
                        'kind': event['kind'], 'source_line': row['raw'].rstrip('\r\n')})
    return answers


def load_item_coordinates(fields, *, native):
    from yu_succession import integer
    count = integer(fields['count'], minimum=1)
    index = integer(fields['index'], maximum=count - 1)
    scan = integer(fields['scan'], maximum=1) if native else 0
    return scan, index, count


def retain_checkpoint_frames(request, frames, incoming):
    """Retain distinct source frames and identify one unpublished scan step."""
    cursor_rows = {0: {}, 1: {}}
    known_items = set()
    for frame in frames:
        if frame['kind'] == 'load_item':
            fields = frame['fields']
            known_items.add(tuple(sorted(fields.items())))
            if fields.get('cursor') == '1':
                scan, index, _ = load_item_coordinates(fields, native=True)
                cursor_rows[scan][index] = fields

    step = None
    for frame in incoming:
        if frame['kind'] != 'load_item':
            if frame not in frames:
                frames.append(frame)
            continue

        fields = frame['fields']
        identity = tuple(sorted(fields.items()))
        if identity in known_items:
            continue
        if 'cursor' in fields:
            if (fields['cursor'] != '1' or request['operation'] != 'owned_load'
                    or not native_checkpoint(request)):
                raise ValueError('row cursor requires the original native Load')
            scan, index, count = load_item_coordinates(fields, native=True)
            rows = cursor_rows[scan]
            if (scan != int(bool(request.get('native_load_claimed'))) or index != len(rows)
                    or index in rows or step is not None):
                raise ValueError('row differs from the original native scan cursor')
            rows[index] = fields
            if index + 1 < count:
                step = scan, index
        known_items.add(identity)
        frames.append(frame)
    return step


def checkpoint_result(request, frames, *, acquire=True):
    from bootstrap import OwnedDomain, open_file, _identity, CHECKPOINT_NAME
    from snapshots import inspect_checkpoint_text, inspect_native_checkpoint, MAX_GAMESTATE_BYTES
    from yu_succession import integer, character
    from transport import _check_actor_request
    if acquire and not datetime.fromisoformat(request['submitted_at_utc']) <= datetime.now(timezone.utc) <= _checkpoint_deadline(request):
        raise ValueError('original checkpoint 30-second acquisition window expired')
    proof = _check_actor_request(request['gui_actor_proof'], at=datetime.fromisoformat(request['submitted_at_utc']))
    if (request['gui_script'] != compile_checkpoint(request) or request['gui_generation'] != proof['log_generation']
            or request['actor'] != request['gui_actor_proof']['actor'] or request['source_game_date'] != proof['typed_fields']['game_date']):
        raise ValueError('checkpoint original actor/compiled consumer changed')
    valid = []
    for frame in frames:
        derived = checkpoint_records(frame['poll'], request)
        if len(derived) != 1 or derived[0] != frame:
            raise ValueError('persisted native checkpoint frame was changed')
        if frame not in valid:
            valid.append(frame)
    context = request['checkpoint_context']
    native = native_checkpoint(request)
    runtime = runtime_checkpoint_request(request)
    domain = OwnedDomain(Path(context['domain_path']))
    if context['qualification']['domain'] != domain.record['id']:
        raise ValueError('checkpoint domain qualification is foreign')
    op = request['operation']
    if op == 'owned_load':
        items = [f for f in valid if f['kind'] == 'load_item']
        if not items:
            return None
        _, _, count = load_item_coordinates(items[0]['fields'], native=native)
        by_index = {}
        scans = {0: {}, 1: {}}
        for item in items:
            f = item['fields']
            scan, index, row_count = load_item_coordinates(f, native=native)
            prior = scans[scan].get(index) if native else by_index.get(index)
            ignored = {'selected', 'scan'} if native else {'selected'}
            if (row_count != count or index in by_index and
                    {k: v for k, v in by_index[index].items() if k not in ignored} != {k: v for k, v in f.items() if k not in ignored}
                    or prior and prior['selected'] == '1' and f['selected'] != '1'):
                raise ValueError('native indexed model changed or conflicts')
            if any(f[k] not in {'0', '1'} for k in ('match', 'local', 'valid', 'selected')):
                raise ValueError('untyped native item predicate')
            by_index[index] = f
            if native:
                scans[scan][index] = f
        if len(by_index) != count:
            return None
        # Match the actual native selector: cloud or invalid same-name rows
        # cannot receive Select and do not compete with its eligible local row.
        matches = [i for i, f in by_index.items() if f['match'] == '1'
                   and (not native or f['local'] == f['valid'] == '1')]
        if len(matches) != 1 or any(by_index[matches[0]][k] != '1' for k in ('local', 'valid')):
            raise ValueError('native fixed local item is not unique/valid')
        if native and acquire and not request.get('native_load_claimed'):
            if scans[1]:
                raise ValueError('native selection scan preceded the original complete-model claim')
            if len(scans[0]) != count:
                return None
            return {'phase': 'native_load_ready', 'native_index': matches[0], 'frames': valid}
        if by_index[matches[0]]['selected'] != '1':
            return None
        if native and (len(scans[0]) != count or len(scans[1]) != count
                       or scans[1][matches[0]]['selected'] != '1'):
            return None
        witnesses = [f for f in valid if f['kind'] == 'load_witness']
        if not witnesses:
            return {'phase': 'selected', 'native_index': matches[0], 'frames': valid}
        if acquire and not request.get('parked'):
            raise ValueError('Load witness arrived before the original parked publication')
        expected = context['save_request']
        frame = witnesses[-1]
        fields = frame['fields']
        if (integer(fields['saved_req']) != expected['request_id'] or fields.get('arms') != '0'
                or fields.get('marker') != '1'
                or (not runtime and context['b_result']['marker'] != 2)
                or (runtime and integer(fields.get('saved_epoch')) != expected['epoch'])):
            raise ValueError('Load does not show the original B-to-A/dearmed save')
    else:
        hits = [f for f in valid if f['kind'] == 'checkpoint']
        if native and op == 'owned_save':
            intents = [f for f in hits if 'step' in f['fields']]
            by_step = {}
            for intent in intents:
                f = intent['fields']
                step = integer(f['step'], minimum=1, maximum=2)
                if step in by_step and by_step[step]['fields'] != f:
                    raise ValueError('original native intent predicates changed')
                if (any(f.get(k) != v for k, v in {'op': '6', 'marker': '0', 'name_ok': '1',
                        'valid': '1', 'overwrite': '0', 'saving': '0', 'local': str(step-1), 'paused': '1'}.items())
                        or integer(f['save_req']) != request['request_id'] or f['date'] != request['source_game_date']
                        or character(f['player']) != character(f['root']) or character(f['player'])['id'] != request['actor']['id']):
                    raise ValueError('native Save original name/window/local/eligibility refused')
                by_step[step] = intent
            for step, phase, claim in ((1, 'native_toggle_intent', 'native_toggle_claimed'),
                                        (2, 'native_save_intent', 'native_save_claimed')):
                if acquire and step in by_step and not request.get(claim):
                    return {'phase': phase, 'source_line': by_step[step]['source_line'], 'frames': valid}
            hits = [f for f in hits if 'step' not in f['fields']]
            if hits and (2 not in by_step or acquire and not request.get('native_save_claimed')):
                raise ValueError('native Save return preceded its durable original issue claim')
        if not hits:
            return None
        frame = hits[-1]
        fields = frame['fields']
        expected = request if op == 'owned_save' else context['save_request']
        if (integer(fields['op']) != checkpoint_op(request) or integer(fields['marker']) != (1 if op == 'owned_save' else 2)
                or integer(fields['save_req']) != expected['request_id']):
            raise ValueError('native checkpoint marker is wrong')
    world_request = context['save_request'] if runtime and op == 'owned_load' else request
    if (fields['date'] != world_request['source_game_date'] or fields['paused'] != '1'
            or character(fields['player']) != character(fields['root'])
            or character(fields['player'])['id'] != world_request['actor']['id']):
        raise ValueError('native checkpoint changed original world/player/pause')
    result = {'phase': 'complete', 'execution_status': 'checkpoint_completed', 'marker': 1 if op != 'owned_mark_b' else 2,
              'source_line': frame['source_line'], 'terminal_evidence': frame['poll'], 'checkpoint_frames': valid}
    if runtime and op == 'owned_load':
        from runtime_checkpoint import expected_world
        result['loaded_world'] = expected_world(request)
    if op == 'owned_save' and acquire:
        namespace_parameters = {'recipe': context['recipe']} if runtime else {}
        target = domain.native_namespace(context['reservation'], acquire=True, **namespace_parameters) if native else Path(context['reservation']['path'])
        with open_file(target) as stream:
            import os
            before = os.fstat(stream.fileno())
            stamp = datetime.fromtimestamp(before.st_mtime, timezone.utc)
            if not datetime.fromisoformat(request['submitted_at_utc']) <= stamp <= datetime.now(timezone.utc):
                raise ValueError('checkpoint file is not a new original game-produced candidate')
            raw = stream.read(MAX_GAMESTATE_BYTES+1)
            decoder = inspect_native_checkpoint if native else inspect_checkpoint_text
            artifact = decoder(raw, {**request, 'game_version': domain.entry_spec['game_version']})
            after = os.fstat(stream.fileno())
            if native and ((before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or len(raw) != before.st_size):
                raise ValueError('native artifact changed during closed-writer acquisition')
            artifact['identity'] = _identity(stream)
            if native:
                artifact['path'] = str(target)
        now = datetime.now(timezone.utc).isoformat()
        if runtime:
            artifact['acquired_at_utc'] = now
        if native and (datetime.fromisoformat(now)-datetime.fromisoformat(request['submitted_at_utc'])).total_seconds() > 30:
            raise ValueError('original native Save acquisition finished outside its 30-second window')
        effect = domain.continue_effect(context['continue_original'], issued_at=request['submitted_at_utc'], acquired_at=now,
                                        **({'native_artifact': str(target)} if native else {}), **namespace_parameters)
        result.update(artifact=artifact, continue_effect=effect)
    elif op == 'owned_load' and acquire:
        target = Path(context['artifact']['path']) if native else Path(context['reservation']['path'])
        if runtime:
            from bootstrap import directory_identity
            domain.verify()
            if (target.parent != domain.root / 'save games'
                    or directory_identity(target.parent) != context['reservation']['identity']):
                raise ValueError('selected native artifact left its exact owned namespace')
        elif native and domain.native_namespace(context['reservation'], acquire=True) != target:
            raise ValueError('original native artifact namespace changed before Load acceptance')
        with open_file(target) as stream:
            raw = stream.read(MAX_GAMESTATE_BYTES+1)
            decoder = inspect_native_checkpoint if native else inspect_checkpoint_text
            artifact = decoder(raw, {**expected, 'game_version': domain.entry_spec['game_version']})
            if artifact['sha256'] != context['artifact']['sha256'] or _identity(stream) != context['artifact']['identity']:
                raise ValueError('original owned artifact changed before loaded-world acceptance')
        if domain.continue_state() != context['continue_effect']['actual']:
            raise ValueError('Continue changed during original Load; preserve ownership')
    if native and acquire and datetime.now(timezone.utc) > _checkpoint_deadline(request):
        raise ValueError('original native checkpoint finished outside its 30-second window')
    return result
