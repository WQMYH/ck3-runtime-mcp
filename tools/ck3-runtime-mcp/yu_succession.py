"""Fixed Yu census/scenario contracts. Raw complete frames, never inferred engine state."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

SCENARIOS = {1: ('h_yu_realm', 'yu_clan_ji'), 2: ('e_yu_office_cheng', 'yu_clan_cheng')}
INITIAL_CODES = {1: {5, 6}, 2: {1, 2, 3, 4}}
KINDS = {'yu_begin', 'yu_member', 'yu_candidate', 'yu_jade', 'yu_state', 'yu_end'}
# Original blocked scenario records persist this exact refusal text.
LEGACY_SAVE_GAP = ('Qualified native no-overwrite/local Save, an owned safe checkpoint, complete unique local-item '
                   'selection and differential loaded-world/history evidence are not established; no save/load reservation is issued')
SAVE_GAP = ('Original owned native Save/B/Load qualification and the current Yu world/actor witness are incomplete; '
            'preserve pending/UNKNOWN ownership and do not issue a death entry')
WORLD_KEYS = ('run_id', 'branch_id', 'observation_id', 'epoch', 'log_generation')
ENTRIES = {'yu.succession.census': (3, 'yu_runtime_census_effect'),
           'yu.succession.cheng': (4, 'yu_runtime_schedule_cheng_effect'),
           'yu.succession.crown': (5, 'yu_runtime_schedule_crown_effect')}


def is_death_entry(payload):
    definition = payload['definition']
    return (definition['id'] in {'yu.succession.cheng', 'yu.succession.crown'}
            or definition['effect'] in {ENTRIES[k][1] for k in ('yu.succession.cheng', 'yu.succession.crown')}
            or payload['dispatch_id'] == 2 and definition['entry_code'] in {4, 5})


def refuse_unready_death(payload, readiness=None):
    if is_death_entry(payload):
        if readiness is None:
            raise ValueError('fixed Yu death publication requires the owned scenario readiness: '+SAVE_GAP)
        verify_checkpoint_readiness(readiness)


def verify_checkpoint_readiness(readiness):
    from clock_and_saves import checkpoint_result
    from transport import Binding, LocalActor, _qualified_actor_source
    if not isinstance(readiness, dict) or set(readiness) != {'request', 'result', 'after_probe'}:
        raise ValueError('full original owned Load and after-probe evidence is required')
    request, result, after = (readiness[k] for k in ('request', 'result', 'after_probe'))
    if request.get('operation') != 'owned_load' or result.get('phase') != 'complete':
        raise ValueError('readiness is not the full original owned Load')
    actual = checkpoint_result(request, result['checkpoint_frames'], acquire=False)
    b = request['checkpoint_context']['b_result']
    if (not actual or actual.get('phase') != 'complete' or actual['marker'] != 1
            or actual['source_line'] != result.get('source_line')
            or checkpoint_result(b['request'], b['frames'], acquire=False)['marker'] != 2
            or not request['checkpoint_context']['save_request']['request_id'] < b['request']['request_id'] < request['request_id'] < after['request_id']):
        raise ValueError('readiness lacks original differential Save/B/Load ordering')
    binding = Binding(*(request[k] for k in ('run_id', 'branch_id', 'observation_id', 'epoch')))
    actor = LocalActor(binding, 'character', request['actor']['id'], after['request_id'], 'telemetry')
    source = _qualified_actor_source(after, actor, at=datetime.fromisoformat(after['terminal_evidence']['records'][-1]['observed_at_utc']))
    if (source['log_generation'] != request['gui_generation']
            or source['typed_fields']['game_date'] != request['source_game_date']
            or source['typed_fields'].get('paused') is not True):
        raise ValueError('post-Load same-world/paused evidence is absent')
    return actual


def checkpoint_death_fields(readiness, *, epoch, request_id, source=None, world=None):
    """Derive request-specific native fields from complete original Load evidence, never a ready flag."""
    if readiness is None:
        raise ValueError('fixed Yu death publication requires the original owned qualification: '+SAVE_GAP)
    verify_checkpoint_readiness(readiness)
    load, after = readiness['request'], readiness['after_probe']
    save_id = load['checkpoint_context']['save_request']['request_id']
    if load['epoch'] != epoch or not after['request_id'] < request_id:
        raise ValueError('death request must follow the same-epoch original completed Load and after-probe')
    if world is None:
        raise ValueError('fixed death entry requires its original qualified Yu world witness')
    validate_witness(world)
    launch = load['checkpoint_context']['qualification']['launch']
    if (any(world['owner']['launch'].get(k) != launch.get(k)
            for k in ('exe', 'desktop', 'pid', 'tid', 'created_filetime', 'session'))
            or world['identity']['log_generation'] != load['gui_generation']
            or any(world['identity'].get(k) != load[k]
                   for k in ('run_id', 'branch_id', 'observation_id', 'epoch'))):
        raise ValueError('Yu world and completed Load belong to different owners or generations')
    if source is not None:
        identity = source['identity_probe']
        if (any(load[k] != identity[k] for k in ('run_id', 'branch_id', 'observation_id', 'epoch'))
                or load['gui_generation'] != source['log_generation']
                or identity['request_id'] < after['request_id']
                or source['typed_fields'].get('paused') is not True
                or source['typed_fields']['game_date'] != world['date']
                or source['typed_fields']['player_character'] != world['player']):
            raise ValueError('completed Load belongs to another current actor context or generation')
    return {'checkpoint_save': save_id, 'checkpoint_load': load['request_id'], 'checkpoint_request': request_id}


def integer(value, *, minimum=0, maximum=2**31-1):
    try:
        n = Decimal(str(value))
        if not n.is_finite() or n != n.to_integral_value() or not minimum <= n <= maximum:
            raise ValueError('invalid bounded integer')
        return int(n)
    except (InvalidOperation, TypeError) as exc:
        raise ValueError('invalid bounded integer') from exc


def character(value, *, optional=False):
    n = integer(value, maximum=2**32-1)
    if n == 0 and optional:
        return None
    if n == 0:
        raise ValueError('missing real character reference')
    return {'kind': 'character', 'id': n}


def next_day(value):
    year, month, day = (int(x) for x in value.split('.'))
    date = datetime(year, month, day) + timedelta(days=1)
    return f'{date.year}.{date.month}.{date.day}'


def fresh_identity(view):
    interval = view.get('sampled_interval_utc') or {}
    try:
        low, high = (datetime.fromisoformat(interval[k]) for k in ('after', 'before'))
        now = datetime.now(timezone.utc)
        valid = low.tzinfo and high.tzinfo and low <= high <= now and (now-low).total_seconds() <= 5
    except (KeyError, TypeError, ValueError):
        valid = False
    identity = view.get('identity_probe') or {}
    fields = view.get('typed_fields') or {}
    if (not valid or view.get('live_available') is not True or view.get('identity_conflicts')
            or identity.get('same_character') is not True or identity.get('player') != identity.get('root')
            or identity.get('player') != fields.get('player_character')
            or identity.get('root') != fields.get('root_character')
            or not identity.get('log_generation') or identity.get('source') != 'debug'):
        raise ValueError('a new five-second same-player/ROOT action-0 proof is required')
    character(identity['player']['id'])
    return identity


def initial_witness(initial, owned, view, proof):
    identity = fresh_identity(view)
    if (not owned or not owned.get('launch') or view['typed_fields'].get('game_date') != initial['game_date']
            or view['typed_fields'].get('yu_empress_identity') is not True):
        raise ValueError('owned exact initial Yu empress witness is required')
    return {'initial': deepcopy(initial), 'owner': deepcopy(owned), 'identity': deepcopy(identity),
            'initial_sample': deepcopy(view), 'initial_request': deepcopy(proof), 'date': initial['game_date'],
            'player': deepcopy(identity['player']), 'transitions': []}


def qualify_world(witness, view):
    validate_witness(witness)
    identity = fresh_identity(view)
    original = witness['identity']
    if (any(identity.get(k) != original.get(k) for k in
            ('run_id', 'branch_id', 'epoch', 'observation_id', 'log_generation'))
            or view['typed_fields'].get('game_date') != witness['date']
            or identity['player'] != witness['player']):
        raise ValueError('date/player changed without a specific completed scenario transition')


def validate_witness(witness):
    from transport import Binding, LocalActor, _qualified_actor_source, _check_actor_request, _terminal_view, _utc
    from clock_and_saves import gui_result, compile_clock
    identity = witness['identity']
    binding = Binding(*(witness['initial_request'][k] for k in ('run_id', 'branch_id', 'observation_id', 'epoch')))
    def original_probe(proof, player):
        actor = LocalActor(binding, 'character', player['id'], proof['request_id'], 'telemetry')
        return _qualified_actor_source(proof, actor,
            at=datetime.fromisoformat(proof['terminal_evidence']['records'][-1]['observed_at_utc']))
    current = original_probe(witness['initial_request'], identity['player'])
    if (current['identity_probe'] != identity
            or witness['initial_sample']['identity_probe'] != identity
            or current['typed_fields'].get('game_date') != witness['initial']['game_date']
            or current['typed_fields'].get('yu_empress_identity') is not True):
        raise ValueError('original persisted world witness is not the qualified initial empress')
    date, player = witness['initial']['game_date'], identity['player']
    last = witness['initial_request']['request_id']
    crown_serial = 0
    for transition in witness['transitions']:
        request = transition['request']
        source = _check_actor_request(request['gui_actor_proof'], at=datetime.fromisoformat(request['submitted_at_utc']))
        actor_terminal = _terminal_view(request['gui_actor_proof'])
        if (source['typed_fields'].get('game_date') != date or source['typed_fields'].get('player_character') != player
                or source['log_generation'] != identity['log_generation']
                or actor_terminal['log_generation'] != identity['log_generation']
                or not last < source['identity_probe']['request_id'] < request['gui_actor_proof']['request_id'] < request['request_id']
                or _utc(actor_terminal['terminal_observed_at_utc']) > _utc(request['submitted_at_utc'])
                or request['gui_script'] != compile_clock(request) or request['request_id'] <= last
                or any(request.get(k) != getattr(binding, k) for k in ('run_id', 'branch_id', 'observation_id', 'epoch'))):
            raise ValueError('scenario clock transition is not bound to the preceding real world')
        result = gui_result(transition['result']['terminal_evidence'], request)
        if result is None or result['source_line'] != transition['result']['source_line']:
            raise ValueError('scenario clock result lacks original complete native evidence')
        new_player = result['player']
        if new_player != player or transition['name'] == 'crown_day':
            frames = transition.get('round_frames')
            stimulus = transition.get('stimulus')
            if (transition['name'] != 'crown_day' or not frames
                    or request['operation'] != 'advance_days'
                    or not stimulus):
                raise ValueError('new player lacks the completed crown stimulus')
            completed = entry_witness(stimulus, witness, 'yu.succession.crown', date=date, player=player)
            expected_frames(frames, identity, stimulus['request_id'], ((1, 0), (1, 1), (1, 2)))
            census_frame(frames[0], initial=frames[0]['state']['serial'] == 0)
            completion = _utc(completed['terminal_observed_at_utc'])
            clock_start = _utc(request['submitted_at_utc'])
            clock_end = _utc(result['terminal_evidence']['records'][-1]['observed_at_utc'])
            if (any(_utc(r['observed_at_utc']) < clock_start or _utc(r['observed_at_utc']) > clock_end
                    for f in frames[1:] for r in f['records'])
                    or any(not _utc(stimulus['submitted_at_utc']) <= _utc(r['observed_at_utc']) <= completion
                           for r in frames[0]['records'])
                    or compare_round(*frames)['status'] != 'PASSED'
                    or frames[0]['game_date'] != date
                    or frames[0]['state']['player'] != player or frames[0]['state']['holder'] != player
                    or frames[0]['state']['serial'] != crown_serial
                    or any(f['game_date'] != result['game_date'] for f in frames[1:])
                    or not last < stimulus['request_id'] < request['request_id']
                    or completion > clock_start
                    or frames[-1]['state']['chosen'] != new_player):
                raise ValueError('new player lacks the specific normal crown inheritance witness')
            crown_serial = frames[-1]['state']['serial']
        current = original_probe(transition['after_probe'], new_player)
        if (current['typed_fields']['game_date'] != result['game_date']
                or current['log_generation'] != identity['log_generation']
                or transition['after_probe']['request_id'] <= request['request_id']
                or _utc(transition['after_probe']['submitted_at_utc']) <
                   _utc(result['terminal_evidence']['records'][-1]['observed_at_utc'])):
            raise ValueError('post-transition action-0 differs from actual clock result')
        date, player, last = result['game_date'], new_player, transition['after_probe']['request_id']
    if date != witness['date'] or player != witness['player']:
        raise ValueError('persisted world was advanced without its complete transition history')


def entry_witness(request, witness, name, *, date=None, player=None):
    """Use completed original action-4 bytes, never a stored request number or PASS label."""
    from transport import _check_actor_request, _terminal_view, _utc
    definition = request['mod_test']['definition']
    code, effect = ENTRIES[name]
    source = _check_actor_request(request, at=_utc(request['submitted_at_utc']))
    terminal = _terminal_view(request)
    identity = witness['identity']
    if (request.get('action') != 4 or request.get('execution_status') != 'mod_test_invoked'
            or (definition['id'], definition['entry_code'], definition['effect']) != (name, code, effect)
            or definition['parameters'] or request['mod_test']['arguments'] or request['mod_test']['dispatch_id'] != 2
            or any(request.get(k) != identity[k] for k in WORLD_KEYS if k != 'log_generation')
            or source['log_generation'] != identity['log_generation'] or terminal['log_generation'] != identity['log_generation']
            or source['typed_fields'].get('game_date') != (date or witness['date'])
            or source['typed_fields'].get('player_character') != (player or witness['player'])
            or source['typed_fields'].get('paused') is not True
            or not 0 <= (_utc(terminal['terminal_observed_at_utc'])-_utc(request['submitted_at_utc'])).total_seconds() <= 30):
        raise ValueError('named entry lacks its exact owned paused action-4 completion')
    return terminal


def expected_frames(frames, identity, request_id, coverage, *, start=None, end=None, date=None, player=None):
    selected = []
    for scenario, phase in coverage:
        matching = [f for f in frames if f.get('request_id') == request_id
                    and f.get('scenario') == scenario and f.get('phase') == phase]
        if len(matching) != 1:
            raise ValueError('missing or ambiguous designated scenario frame')
        frame = matching[0]
        if (any(frame.get(k) != identity[k] for k in WORLD_KEYS)
                or frame['state']['target'] != scenario or verify_frame(frame) is not True):
            raise ValueError('designated frame is not bound to the original world and raw source')
        if (date is not None and frame['game_date'] != date
                or player is not None and frame['state']['player'] != player
                or any(start is not None and datetime.fromisoformat(r['observed_at_utc']) < datetime.fromisoformat(start)
                       or end is not None and datetime.fromisoformat(r['observed_at_utc']) > datetime.fromisoformat(end)
                       for r in frame['records'])):
            raise ValueError('designated frame is stale or outside the current action interval')
        selected.append(frame)
    return selected


def census_frame(frame, *, initial=False):
    state = frame['state']
    members = frame['members']
    holder = state['holder']
    pool = [m for m in members if m['character'] != holder]
    if (frame['phase'] != 0 or state['paused'] is not True or state['target'] != frame['scenario']
            or any(state[k] != holder for k in ('head', 'dynast')) or not state['law']
            or frame['jade_owners'] != [holder] or frame['candidates']
            or holder not in [m['character'] for m in members]
            or frame['scenario'] == 1 and holder != state['player']
            or any(not m['alive'] or not m['family'] for m in members)
            or state['actual'] is not None and state['actual'] != holder
            or frame['scenario'] == 2 and state['held'] != 1):
        raise ValueError('census lacks current holder/head/dynast, complete living cohort or unique jade')
    if initial:
        controls = {m['code']: m for m in pool}
        if (state['serial'] != 0 or state['phase'] != 0 or state['count'] != 0
                or set(controls) != INITIAL_CODES[frame['scenario']] or len(pool) != len(controls)
                or any(m['house'] != (2 if code in {3, 6} else 1)
                       or m['female'] != (code in {3, 6}) for code, m in controls.items())):
            raise ValueError('initial census differs from the independent designated controls')
        if frame['scenario'] == 2 and (controls[3]['age'] != 12
                or controls[4]['employer'] is None or controls[4]['employer'] in (holder, state['player'])):
            raise ValueError('branch girl or remote court control is not actually observed')


def fold_frames(poll, prior=None):
    """Preserve split frames and their provenance; gaps poison rather than complete them."""
    from observation import _telemetry
    state = deepcopy(prior or {'open': {}, 'complete': [], 'errors': []})
    gen = poll['next_cursor']['sources'].get('debug', {}).get('generation')
    eligible = (poll.get('live_eligible') is True and poll.get('truncated') is False
                and poll.get('gap') is False and not poll['next_cursor'].get('historical')
                and not poll['next_cursor']['sources']['debug'].get('blocked'))
    if not eligible:
        state['errors'].append('incomplete source coverage')
    for record in poll['records']:
        event = record.get('telemetry') or {}
        if event.get('kind') not in KINDS:
            continue
        try:
            fields = event['fields']
            observed = datetime.fromisoformat(record['observed_at_utc'])
            modified = datetime.fromisoformat(record['file_mtime_utc'])
            if (not eligible or record.get('source') != 'debug' or record.get('generation', gen) != gen
                    or event != _telemetry(record['raw']) or not gen or record.get('encoding_error')
                    or not observed.tzinfo or not modified.tzinfo or modified > observed
                    or observed > datetime.now(timezone.utc) or integer(fields['epoch']) != poll['epoch']):
                raise ValueError('frame source, epoch or original capture time is invalid')
            frame_id = integer(fields['frame'], minimum=1)
            req = integer(fields['req'], minimum=1)
            scenario = integer(fields['scenario'], minimum=1, maximum=2)
            phase = integer(fields['phase'], maximum=3)
            key = f'{gen}/{req}/{scenario}/{frame_id}'
            head = {'run_id': poll['run_id'], 'branch_id': poll['branch_id'], 'epoch': poll['epoch'],
                    'observation_id': poll.get('observation_id'),
                    'log_generation': gen, 'request_id': req, 'frame_id': frame_id,
                    'scenario': scenario, 'phase': phase}
            kind = event['kind']
            if kind == 'yu_begin':
                if key in state['open'] or any(f['key'] == key for f in state['complete']):
                    raise ValueError('duplicate frame begin')
                state['open'][key] = {**head, 'key': key, 'records': [], 'members': [],
                                      'candidates': [], 'jade_owners': [], 'state': None}
            frame = state['open'].get(key)
            if not frame or any(frame[k] != v for k, v in head.items()):
                raise ValueError('orphan or mismatched frame')
            frame['records'].append(deepcopy(record))
            if kind == 'yu_member':
                frame['members'].append({'character': character(fields['char']),
                    'code': integer(fields['code']), 'alive': bool(integer(fields['alive'], maximum=1)),
                    'family': bool(integer(fields['family'], maximum=1)),
                    'house': integer(fields['house'], maximum=2), 'age': integer(fields['age']),
                    'female': bool(integer(fields['female'], maximum=1)),
                    'employer': character(fields['employer']) if integer(fields['employer_present'], maximum=1) else None,
                    'held': integer(fields['held'])})
            elif kind in {'yu_candidate', 'yu_jade'}:
                frame['candidates' if kind == 'yu_candidate' else 'jade_owners'].append(character(fields['char']))
            elif kind == 'yu_state':
                if frame['state'] is not None:
                    raise ValueError('duplicate state')
                if any(integer(fields[k+'_present'], maximum=1) != 1 for k in ('holder', 'head', 'dynast')):
                    raise ValueError('mandatory current holder/head/dynast reference is absent')
                frame['state'] = {k: (character(fields[k]) if k not in {'owner', 'chosen', 'actual'}
                    or integer(fields[k + '_present'], maximum=1) else None)
                    for k in ('holder', 'head', 'dynast', 'owner', 'chosen', 'actual', 'player')}
                frame['state'].update(serial=integer(fields['serial']), phase=integer(fields['handover'], maximum=3),
                    target=integer(fields['target'], minimum=1, maximum=2),
                    paused=bool(integer(fields['paused'], maximum=1)),
                    inherited=bool(integer(fields['inherited'], maximum=1)),
                    law=bool(integer(fields['law'], maximum=1)), count=integer(fields['count']),
                    held=integer(fields['held']))
                frame['game_date'] = fields['date']
                next_day(frame['game_date'])  # Reject invalid calendar values, do not advance the engine.
            elif kind == 'yu_end':
                if (not frame['state'] or integer(fields['members']) != len(frame['members'])
                        or integer(fields['candidates']) != len(frame['candidates'])
                        or integer(fields['jades']) != len(frame['jade_owners'])
                        or fields.get('coverage') != 'global_living'):
                    raise ValueError('missing state, incomplete counts or incomplete jade coverage')
                for items in (frame['members'], frame['candidates'], frame['jade_owners']):
                    ids = [x.get('character', x)['id'] for x in items]
                    if len(ids) != len(set(ids)):
                        raise ValueError('duplicate member/candidate/jade reference')
                state['complete'].append(frame)
                frame['capture_context'] = {**deepcopy(poll), 'records': []}
                del state['open'][key]
            if len(frame['records']) > 512 or len(state['complete']) > 128:
                raise ValueError('scenario evidence limit; preserve and inspect')
        except (KeyError, TypeError, ValueError) as exc:
            state['errors'].append(str(exc))
    return state


def verify_frame(frame):
    """Re-fold original captured bytes before a stored comparison authorizes a new player."""
    decoded = fold_frames({**frame['capture_context'], 'records': frame['records']})
    return not decoded['errors'] and not decoded['open'] and decoded['complete'] == [frame]


def compare_round(baseline, draw, inherited, *, previous=None):
    """An exact normal-chain verdict; absent global/complete facts are never PASS."""
    errors = []
    same = (*WORLD_KEYS, 'scenario')
    if (any(any(f.get(k) != baseline.get(k) for k in same) for f in (draw, inherited))
            or baseline.get('request_id') != draw.get('request_id')
            or draw.get('request_id') != inherited.get('request_id')
            or (baseline.get('phase'), draw.get('phase'), inherited.get('phase')) != (0, 1, 2)):
        errors.append('frame/callback association mismatch')
    for frame in (baseline, draw, inherited):
        for items in (frame['members'], frame['candidates'], frame['jade_owners']):
            ids = [item.get('character', item)['id'] for item in items]
            if len(ids) != len(set(ids)):
                errors.append('duplicate member/candidate/jade reference')
    before, selected, after = (f['state'] for f in (baseline, draw, inherited))
    pool = {m['character']['id'] for m in baseline['members']
            if m['alive'] and m['family'] and m['character'] != before['holder']}
    actual_pool = {c['id'] for c in draw['candidates']}
    if pool != actual_pool or selected['count'] != len(pool):
        errors.append('production eligible set differs from independent living-family census')
    if previous is None and baseline['state']['serial'] == 0:
        codes = {m['code'] for m in baseline['members'] if m['character']['id'] in pool}
        if codes != INITIAL_CODES[baseline['scenario']] or len(pool) != len(INITIAL_CODES[baseline['scenario']]):
            errors.append('initial actual family census does not match adopted fixture')
    chosen = selected['chosen']
    if (not chosen or chosen['id'] not in pool or selected['owner'] != before['holder']
            or selected['serial'] != before['serial']+1 or selected['phase'] != 1
            or any(after[k] != chosen for k in ('chosen', 'actual', 'holder', 'head', 'dynast'))
            or after['owner'] != before['holder'] or after['serial'] != selected['serial']
            or after['phase'] != 2 or not after['inherited'] or not after['law']
            or inherited['jade_owners'] != [chosen]):
        errors.append('normal engine inheritance/head/dynast/global jade binding mismatch')
    expected_player = chosen if baseline['scenario'] == 1 else before['player']
    if after['player'] != expected_player:
        errors.append('current player did not continue through the expected inheritance')
    if baseline['scenario'] == 2 and before['held'] != 1:
        errors.append('Cheng target holds another configured title; stimulus is not isolated')
    if previous and (before['holder'] != previous['state']['chosen']
                     or before['serial'] != previous['state']['serial']
                     or any(previous.get(k) != baseline.get(k) for k in same)):
        errors.append('next round is not the retained previous result')
    return {'status': 'FAILED' if errors else 'PASSED', 'errors': errors,
            'eligible': [character(i) for i in sorted(pool)], 'chosen': chosen,
            'global_uniqueness': 'COMPLETE_GLOBAL_LIVING', 'runtime_verified': False}


def compare_retained(old, new):
    keys = ('holder', 'head', 'dynast', 'owner', 'chosen', 'actual', 'serial', 'phase', 'law', 'inherited', 'count')
    same = (all(old.get(k) == new.get(k) for k in (*WORLD_KEYS, 'scenario'))
            and all(old['state'].get(k) == new['state'].get(k) for k in keys))
    return {'status': 'PASSED' if same and old['jade_owners'] == new['jade_owners'] else 'FAILED',
            'duplicate_delivery': 'NOT_COVERED', 'runtime_verified': False}


def render_diagnostics():
    """Canonical diagnostic source/localization; no production selection or binding writes."""
    g = lambda name: f"[GetGlobalVariable('ck3rt_yu_{name}').GetValue]"
    c = lambda name: f"[GetGlobalVariable('ck3rt_yu_{name}').Char.GetID]"
    head = f"epoch={g('epoch')} req={g('req')} frame={g('frame')} scenario={g('scenario')} phase={g('phase')}"
    date = '[GetCurrentDate.GetYear].[GetCurrentDate.GetMonthOfYear].[GetCurrentDate.GetDayOfMonth]'
    loc = {}
    for kind in KINDS:
        loc['ck3rt_' + kind + '_line'] = 'ck3rt> v=1 kind=' + kind + ' ' + head
    loc['ck3rt_yu_member_line'] += (' char=' + c('member') + ' code=' + g('code') + ' alive=1 family=1'
        + ' house=' + g('house') + ' age=' + g('age') + ' female=' + g('female')
        + ' employer=' + c('employer') + ' employer_present=' + g('employer_present') + ' held=' + g('member_held'))
    for kind in ('candidate', 'jade'):
        loc[f'ck3rt_yu_{kind}_line'] += ' char=' + c('member')
    loc['ck3rt_yu_state_line'] += (''.join(' ' + k + '=' + c(k) + ' ' + k + '_present=' + g(k + '_present')
                                         for k in ('holder', 'head', 'dynast'))
        + ''.join(' ' + k + '=' + c(k) + ' ' + k + '_present=' + g(k + '_present') for k in ('owner', 'chosen', 'actual'))
        + " player=[GetPlayer.GetID] paused=[Select_CString(IsGamePaused, '1', '0')] target=" + g('target') + ' serial=' + g('serial')
        + ' handover=' + g('handover') + ' inherited=' + g('inherited') + ' law=' + g('law')
        + ' count=' + g('count') + ' held=' + g('held') + ' date=' + date)
    loc['ck3rt_yu_end_line'] += (' members=' + g('members') + ' candidates=' + g('candidates')
                               + ' jades=' + g('jades') + ' coverage=global_living')
    script = '''# CK3RT_YU_SUCCESSION_BEGIN — generated by yu_succession.render_diagnostics
yu_runtime_frame_begin_effect = {
    save_scope_as = yu_runtime_office
    set_global_variable = { name = ck3rt_yu_title value = this }
    if = { limit = { NOT = { exists = global_var:ck3rt_yu_frame } }
        set_global_variable = { name = ck3rt_yu_frame value = 0 }
    }
    change_global_variable = { name = ck3rt_yu_frame add = 1 }
    set_global_variable = { name = ck3rt_yu_phase value = $PHASE$ }
    set_global_variable = { name = ck3rt_yu_scenario value = 0 }
    set_global_variable = { name = ck3rt_yu_target value = 0 }
    if = { limit = { this = title:h_yu_realm }
        set_global_variable = { name = ck3rt_yu_scenario value = 1 }
        set_global_variable = { name = ck3rt_yu_target value = 1 }
    }
    if = { limit = { this = title:e_yu_office_cheng }
        set_global_variable = { name = ck3rt_yu_scenario value = 2 }
        set_global_variable = { name = ck3rt_yu_target value = 2 }
    }
    remove_global_variable = ck3rt_yu_holder
    remove_global_variable = ck3rt_yu_head
    remove_global_variable = ck3rt_yu_dynast
    set_global_variable = { name = ck3rt_yu_holder_present value = 0 }
    set_global_variable = { name = ck3rt_yu_head_present value = 0 }
    set_global_variable = { name = ck3rt_yu_dynast_present value = 0 }
    set_global_variable = { name = ck3rt_yu_members value = 0 }
    set_global_variable = { name = ck3rt_yu_candidates value = 0 }
    set_global_variable = { name = ck3rt_yu_jades value = 0 }
    debug_log = "ck3rt_yu_begin_line"
}
yu_runtime_candidate_effect = {
    if = { limit = { scope:yu_office = { has_variable = yu_runtime_stimulus_req } }
        set_global_variable = { name = ck3rt_yu_member value = this }
        change_global_variable = { name = ck3rt_yu_candidates add = 1 }
        debug_log = "ck3rt_yu_candidate_line"
    }
}
yu_runtime_production_begin_effect = {
    if = { limit = { has_variable = yu_runtime_stimulus_req }
        set_global_variable = { name = ck3rt_yu_epoch value = var:yu_runtime_stimulus_epoch }
        set_global_variable = { name = ck3rt_yu_req value = var:yu_runtime_stimulus_req }
        yu_runtime_frame_begin_effect = { PHASE = 1 }
    }
}
yu_runtime_production_end_effect = {
    if = { limit = { has_variable = yu_runtime_stimulus_req }
        yu_runtime_frame_end_effect = yes
    }
}
yu_runtime_inherited_frame_effect = {
    if = { limit = { has_variable = yu_runtime_stimulus_req }
        set_global_variable = { name = ck3rt_yu_epoch value = var:yu_runtime_stimulus_epoch }
        set_global_variable = { name = ck3rt_yu_req value = var:yu_runtime_stimulus_req }
        yu_runtime_frame_begin_effect = { PHASE = 2 }
        yu_runtime_frame_end_effect = yes
    }
}
yu_runtime_delayed_frame_effect = {
    if = { limit = { has_variable = yu_runtime_stimulus_req }
        set_global_variable = { name = ck3rt_yu_epoch value = var:yu_runtime_stimulus_epoch }
        set_global_variable = { name = ck3rt_yu_req value = var:yu_runtime_stimulus_req }
        yu_runtime_frame_begin_effect = { PHASE = 3 }
        yu_runtime_frame_end_effect = yes
    }
}
yu_runtime_frame_end_effect = {
    holder = {
        set_global_variable = { name = ck3rt_yu_holder value = this }
        set_global_variable = { name = ck3rt_yu_holder_present value = 1 }
    }
    holder.house.house_head = {
        set_global_variable = { name = ck3rt_yu_head value = this }
        set_global_variable = { name = ck3rt_yu_head_present value = 1 }
    }
    var:yu_family = { dynast = {
        set_global_variable = { name = ck3rt_yu_dynast value = this }
        set_global_variable = { name = ck3rt_yu_dynast_present value = 1 }
    } }
    set_global_variable = { name = ck3rt_yu_serial value = var:yu_round_serial }
    set_global_variable = { name = ck3rt_yu_count value = var:yu_draw_count }
    set_global_variable = { name = ck3rt_yu_handover value = 3 }
    if = { limit = { var:yu_handover_phase = flag:idle }
        set_global_variable = { name = ck3rt_yu_handover value = 0 }
    }
    if = { limit = { var:yu_handover_phase = flag:selected }
        set_global_variable = { name = ck3rt_yu_handover value = 1 }
    }
    if = { limit = { var:yu_handover_phase = flag:inherited }
        set_global_variable = { name = ck3rt_yu_handover value = 2 }
    }
    set_global_variable = { name = ck3rt_yu_inherited value = 0 }
    if = { limit = { var:yu_gain_was_inheritance = yes }
        set_global_variable = { name = ck3rt_yu_inherited value = 1 }
    }
    set_global_variable = { name = ck3rt_yu_law value = 0 }
    if = { limit = { has_title_law = yu_jade_player_succession }
        set_global_variable = { name = ck3rt_yu_law value = 1 }
    }
    set_global_variable = { name = ck3rt_yu_held value = 0 }
    holder = { every_held_title = {
        limit = { has_variable = yu_family }
        change_global_variable = { name = ck3rt_yu_held add = 1 }
    } }
'''
    for name, source in (('owner', 'yu_round_owner'), ('chosen', 'yu_drawn_character'), ('actual', 'yu_actual_holder')):
        script += f'''    set_global_variable = {{ name = ck3rt_yu_{name} value = holder }}
    set_global_variable = {{ name = ck3rt_yu_{name}_present value = 0 }}
    if = {{ limit = {{ exists = var:{source} }}
        set_global_variable = {{ name = ck3rt_yu_{name} value = var:{source} }}
        set_global_variable = {{ name = ck3rt_yu_{name}_present value = 1 }}
    }}
'''
    script += '''    debug_log = "ck3rt_yu_state_line"
    every_living_character = {
        limit = { OR = {
            AND = { global_var:ck3rt_yu_scenario = 1 has_trait = yu_rainbow_jade_holder }
            AND = { global_var:ck3rt_yu_scenario = 2 has_trait = yu_black_jade_cheng }
        } }
        set_global_variable = { name = ck3rt_yu_member value = this }
        change_global_variable = { name = ck3rt_yu_jades add = 1 }
        debug_log = "ck3rt_yu_jade_line"
    }
    debug_log = "ck3rt_yu_end_line"
}
yu_runtime_census_one_effect = {
    yu_runtime_frame_begin_effect = { PHASE = 0 }
    every_living_character = {
        limit = { dynasty = scope:yu_runtime_office.var:yu_family }
        set_global_variable = { name = ck3rt_yu_member value = this }
        change_global_variable = { name = ck3rt_yu_members add = 1 }
        set_global_variable = { name = ck3rt_yu_code value = 0 }
'''
    for code, key in enumerate(('yu_cheng_yuanhong', 'yu_probe_child', 'yu_probe_branch_girl',
                                'yu_probe_remote', 'yu_tech_ji_candidate_main', 'yu_tech_ji_candidate_branch'), 1):
        script += f'        if = {{ limit = {{ this = character:{key} }} set_global_variable = {{ name = ck3rt_yu_code value = {code} }} }}\n'
    script += '''        set_global_variable = { name = ck3rt_yu_house value = 0 }
        if = { limit = { house = { OR = { this = house:yu_house_cheng_main this = house:yu_house_ji_main } } }
            set_global_variable = { name = ck3rt_yu_house value = 1 }
        }
        if = { limit = { house = { OR = { this = house:yu_house_cheng_branch this = house:yu_house_ji_branch } } }
            set_global_variable = { name = ck3rt_yu_house value = 2 }
        }
        set_global_variable = { name = ck3rt_yu_age value = age }
        set_global_variable = { name = ck3rt_yu_female value = 0 }
        if = { limit = { is_female = yes } set_global_variable = { name = ck3rt_yu_female value = 1 } }
        set_global_variable = { name = ck3rt_yu_employer value = this }
        set_global_variable = { name = ck3rt_yu_employer_present value = 0 }
        if = { limit = { exists = court_owner }
            set_global_variable = { name = ck3rt_yu_employer value = court_owner }
            set_global_variable = { name = ck3rt_yu_employer_present value = 1 }
        }
        set_global_variable = { name = ck3rt_yu_member_held value = 0 }
        every_held_title = {
            limit = { has_variable = yu_family }
            change_global_variable = { name = ck3rt_yu_member_held add = 1 }
        }
        debug_log = "ck3rt_yu_member_line"
    }
    yu_runtime_frame_end_effect = yes
}
yu_runtime_census_effect = {
    set_global_variable = { name = ck3rt_yu_epoch value = var:ck3rt_bound_epoch }
    set_global_variable = { name = ck3rt_yu_req value = var:ck3rt_last_req }
    title:h_yu_realm = { yu_runtime_census_one_effect = yes }
    title:e_yu_office_cheng = { yu_runtime_census_one_effect = yes }
    set_variable = { name = ck3rt_mod_returned value = 1 }
}
'''
    for name, title, scenario in (('cheng', 'e_yu_office_cheng', 2), ('crown', 'h_yu_realm', 1)):
        script += f'''yu_runtime_schedule_{name}_effect = {{
    save_scope_as = yu_runtime_scheduler
    if = {{ limit = {{ NOT = {{ has_variable = yu_runtime_schedule_entered }} }}
        set_variable = {{ name = yu_runtime_schedule_entered value = 0 }}
        set_variable = {{ name = yu_runtime_schedule_returned value = 0 }}
    }}
    change_variable = {{ name = yu_runtime_schedule_entered add = 1 }}
    set_global_variable = {{ name = ck3rt_yu_epoch value = var:ck3rt_bound_epoch }}
    set_global_variable = {{ name = ck3rt_yu_req value = var:ck3rt_last_req }}
    title:{title} = {{
        if = {{ limit = {{ exists = holder holder = {{ is_alive = yes }}
            holder = {{ NOT = {{ any_held_title = {{ has_variable = yu_family
                NOT = {{ this = title:{title} }} }} }} }}
            trigger_if = {{ limit = {{ has_variable = yu_runtime_waiting_death }}
                NOT = {{ var:yu_runtime_waiting_death = holder }} }}
            OR = {{ var:yu_handover_phase = flag:idle var:yu_handover_phase = flag:inherited }} }}
            yu_runtime_census_one_effect = yes
            set_variable = {{ name = yu_runtime_stimulus_epoch value = global_var:ck3rt_yu_epoch }}
            set_variable = {{ name = yu_runtime_stimulus_req value = global_var:ck3rt_yu_req }}
            set_variable = {{ name = yu_runtime_waiting_death value = holder }}
            holder = {{ trigger_event = {{ id = yu_dynasty.9190 days = 1 }} }}
            scope:yu_runtime_scheduler = {{
                change_variable = {{ name = yu_runtime_schedule_returned add = 1 }}
                set_variable = {{ name = ck3rt_mod_returned value = 1 }}
            }}
        }}
    }}
}}
'''
    return script + '# CK3RT_YU_SUCCESSION_END\n', loc
