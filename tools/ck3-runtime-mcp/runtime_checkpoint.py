"""Pure owned-checkpoint records and load/rebind handoff validation.

No filesystem, transport publication or Game authority lives here. The normal
native consumer must acquire the selected artifact and validate its GUI frames.
These records preserve that provenance; they do not prove actual Save/Load alone.
"""
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import base64
import hashlib
import json
import ntpath
import re
from typing import ClassVar
from uuid import uuid4

RECIPE = 'runtime-owned-native-v2'
VERSION = 1
_BINDING = ('run_id', 'branch_id', 'observation_id', 'epoch')
_RESOURCE = ('profile_id', 'profile_sha256', 'domain_id', 'domain_path', 'root', 'root_identity',
             'save_directory', 'save_directory_identity', 'game_version')


class Error(ValueError):
    pass


def _require(condition, message):
    if not condition:
        raise Error(message)


def _canonical(value):
    try:
        return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise Error('record must contain finite JSON values') from exc


def _integer(value, *, minimum=1, maximum=2**31-1):
    _require(type(value) is int and minimum <= value <= maximum, 'invalid integer identity')
    return value


def _token(value):
    _require(type(value) is str and re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', value), 'invalid binding token')
    return value


def _hex(value, length):
    _require(type(value) is str and re.fullmatch(r'[0-9a-f]{' + str(length) + '}', value), 'invalid digest/token')
    return value


def _instant(value):
    try:
        parsed = datetime.fromisoformat(value)
        _require(parsed.utcoffset() is not None, 'timestamp must include an offset')
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError) as exc:
        raise Error('invalid original timestamp') from exc


def _path(value):
    _require(type(value) is str and '\0' not in value, 'invalid owned path')
    drive, tail = ntpath.splitdrive(value)
    _require(re.fullmatch(r'[A-Za-z]:', drive) and tail.startswith(('\\', '/'))
             and '..' not in re.split(r'[\\/]', tail) and ':' not in tail, 'owned path must be absolute local')
    return ntpath.normcase(ntpath.normpath(value))


def _file_identity(value):
    _require(type(value) is list and len(value) == 2, 'invalid file identity')
    for part in value:
        _integer(part, maximum=2**64-1)


def _binding(value):
    _require(type(value) is dict and set(value) == set(_BINDING), 'invalid binding fields')
    for key in _BINDING[:3]:
        _token(value[key])
    _integer(value['epoch'])
    return deepcopy(value)


def _origin(value):
    _require(type(value) is dict and set(value) == set(_RESOURCE) | {'launch'}, 'invalid owned origin fields')
    _token(value['profile_id']); _hex(value['profile_sha256'], 64); _hex(value['domain_id'], 32)
    for key in ('domain_path', 'root', 'save_directory'):
        _path(value[key])
    _require(ntpath.basename(_path(value['root'])) == value['domain_id'], 'owned root token differs from domain')
    _require(_path(value['save_directory']) == ntpath.join(_path(value['root']), 'save games'),
             'checkpoint namespace is outside the owned save directory')
    _file_identity(value['root_identity']); _file_identity(value['save_directory_identity'])
    _require(type(value['game_version']) is str and re.fullmatch(r'\d+(?:\.\d+){2,3}', value['game_version']),
             'invalid source game version')
    launch = value['launch']
    _require(type(launch) is dict and set(launch) == {'desktop','exe','pid','created_filetime','session'},
             'invalid current physical launch identity')
    _require(type(launch['desktop']) is str and re.fullmatch(r'ck3rt_[0-9a-f]{32}', launch['desktop']),
             'invalid owned launch token')
    _path(launch['exe'])
    _integer(launch['pid'], maximum=2**32-1)
    _integer(launch['created_filetime'], maximum=2**64-1)
    _integer(launch['session'], minimum=0, maximum=2**32-1)
    return deepcopy(value)


def _qualification(value, origin):
    _require(type(value) is dict and value.get('domain') == origin['domain_id']
             and type(value.get('launch')) is dict
             and all(_canonical(value['launch'].get(key)) == _canonical(part)
                     for key, part in origin['launch'].items())
             and ('root_identity' not in value or _canonical(value['root_identity']) == _canonical(origin['root_identity'])),
             'qualification belongs to another owned child/domain')
    return deepcopy(value)


def _namespace(value, origin):
    _require(type(value) is dict and {'directory','identity','original_entries','reserved_at_utc'} <= set(value),
             'invalid owned namespace reservation')
    _require(_path(value['directory']) == _path(origin['save_directory'])
             and value['identity'] == origin['save_directory_identity'], 'namespace identity differs from owned origin')
    _file_identity(value['identity']); _instant(value['reserved_at_utc'])
    entries = value['original_entries']
    _require(type(entries) is list and len(entries) <= 4096, 'invalid namespace preimage')
    _require(all(type(name) is str and name and ntpath.basename(name) == name
                 and name not in {'.','..'} for name in entries)
             and len({name.casefold() for name in entries}) == len(entries), 'ambiguous namespace preimage')
    return deepcopy(value)


def _request(value, *, operation=None, binding=None):
    _require(type(value) is dict, 'request identity is missing')
    found = _binding({key: value[key] for key in _BINDING})
    if binding is not None:
        _require(found == binding, 'request uses another issuing binding')
    _require(operation is None or value.get('operation') == operation, 'request operation changed')
    actor = value['actor']
    _require(type(actor) is dict and actor.get('kind') == 'character', 'request actor is not a character')
    _integer(actor.get('id'), maximum=2**32-1)
    submitted = _instant(value['submitted_at_utc'])
    deadline = value.get('deadline_at_utc', (submitted + timedelta(seconds=30)).isoformat())
    _require(_instant(deadline) > submitted, 'request deadline precedes original submission')
    _require(type(value['source_game_date']) is str and re.fullmatch(r'\d+\.\d+\.\d+', value['source_game_date']),
             'request source date is missing')
    _require(type(value['gui_generation']) is str and value['gui_generation'], 'request source generation is missing')
    return {**found, 'operation': value['operation'], 'request_id': _integer(value['request_id']),
            'actor': {'kind': 'character', 'id': actor['id']}, 'submitted_at_utc': value['submitted_at_utc'],
            'deadline_at_utc': deadline, 'source_game_date': value['source_game_date'],
            'gui_generation': value['gui_generation']}


def _rebind_request(value, *, binding):
    """Transport rebind precedes new actor authority and must not require one."""
    _require(type(value) is dict and value.get('operation') == 'transport.rebind', 'invalid rebind request')
    found = _binding({key: value[key] for key in _BINDING})
    _require(found == binding, 'rebind uses another target binding')
    submitted = _instant(value['submitted_at_utc'])
    deadline = value.get('deadline_at_utc', (submitted + timedelta(seconds=30)).isoformat())
    _require(_instant(deadline) > submitted, 'rebind deadline precedes original submission')
    _require(type(value['log_generation']) is str and value['log_generation'], 'rebind source generation is missing')
    return {**found, 'operation': 'transport.rebind', 'request_id': _integer(value['request_id']),
            'submitted_at_utc': value['submitted_at_utc'], 'deadline_at_utc': deadline,
            'log_generation': value['log_generation']}


@dataclass(frozen=True)
class _Record:
    _json: str
    KIND: ClassVar[str] = ''

    def to_dict(self):
        return json.loads(self._json)

    @property
    def sha256(self):
        return hashlib.sha256(self._json.encode()).hexdigest()

    @classmethod
    def from_dict(cls, value):
        try:
            _validate(cls, value)
        except (KeyError, TypeError, AttributeError, OverflowError) as exc:
            raise Error('incomplete checkpoint record') from exc
        return cls(_canonical(value))


@dataclass(frozen=True)
class SaveContext(_Record):
    KIND = 'save_context'


@dataclass(frozen=True)
class CheckpointRef(_Record):
    KIND = 'checkpoint_ref'


@dataclass(frozen=True)
class LoadContext(_Record):
    KIND = 'load_context'


@dataclass(frozen=True)
class BranchIntent(_Record):
    KIND = 'branch_intent'


@dataclass(frozen=True)
class CommittedBranch(_Record):
    KIND = 'committed_branch'


def _data(value, cls):
    result = value.to_dict() if isinstance(value, cls) else deepcopy(value)
    return cls.from_dict(result).to_dict()


def _header(value, cls):
    _require(type(value) is dict and value.get('v') == VERSION and type(value.get('v')) is int
             and value.get('kind') == cls.KIND and value.get('recipe') == RECIPE, 'unsupported checkpoint record')
    _canonical(value)


def _validate(cls, value):
    _header(value, cls)
    if cls is SaveContext:
        origin = _origin(value['owned_origin']); _binding(value['binding'])
        _hex(value['checkpoint_id'], 32); _instant(value['deadline_at_utc'])
        _namespace(value['reservation'], origin); _qualification(value['qualification'], origin)
        _require(value['domain_path'] == origin['domain_path'] and type(value['continue_original']) is dict,
                 'save ownership context changed')
    elif cls is CheckpointRef:
        context = _data(value['save_context'], SaveContext)
        request = _request(value['save_request'], operation='owned_save', binding=context['binding'])
        _require(value['checkpoint_id'] == context['checkpoint_id'], 'checkpoint ID changed')
        _artifact(value['artifact'], context, request)
        _require(type(value['continue_effect']) is dict
                 and value['continue_effect'].get('original') == context['continue_original']
                 and type(value['continue_effect'].get('actual')) is dict, 'Continue provenance changed')
        if value['continue_effect'].get('effect') == 'owned_updated':
            _updated_continue(value['continue_effect'], value['artifact'])
    elif cls is LoadContext:
        checkpoint = _data(value['checkpoint'], CheckpointRef)
        saved = checkpoint['save_context']; origin = _origin(value['owned_origin'])
        _require(all(origin[key] == saved['owned_origin'][key] for key in _RESOURCE), 'artifact is from another owned resource')
        current, target = _binding(value['binding']), _binding(value['target_binding'])
        _require((target['run_id'], target['branch_id']) != (current['run_id'], current['branch_id'])
                 and (target['run_id'], target['branch_id']) != (saved['binding']['run_id'], saved['binding']['branch_id'])
                 and target['epoch'] not in {current['epoch'], saved['binding']['epoch']},
                 'Load needs a new branch and an epoch distinct from current and saved namespaces')
        _hex(value['load_id'], 32); _instant(value['deadline_at_utc']); _qualification(value['qualification'], origin)
        _require(value['domain_path'] == origin['domain_path'] and value['reservation'] == saved['reservation']
                 and value['artifact'] == checkpoint['artifact'] and value['save_request'] == checkpoint['save_request']
                 and value['continue_original'] == saved['continue_original']
                 and value['continue_effect'] == checkpoint['continue_effect'], 'Load changed its selected artifact/history')
        if value.get('b_result') is not None:
            _mark_b(value['b_result'], value)
    elif cls is BranchIntent:
        context = _data(value['load_context'], LoadContext)
        _require(value['transition_id'] == context['load_id'] and value['phase'] == 'AWAITING_REBIND',
                 'branch intent changed')
        _load_evidence(context, value['load_request'], value['loaded_result'])
    elif cls is CommittedBranch:
        intent = _data(value['intent'], BranchIntent)
        context = intent['load_context']
        _require(value.get('phase') == 'COMMITTED' and value.get('actor_authority') is False
                 and value.get('requires_fresh_probe') is True, 'branch commit cannot grant actor authority')
        _require(value.get('binding') == context['target_binding'] and value.get('previous_binding') == context['binding']
                 and value.get('transition_id') == context['load_id'] and value.get('owned_origin') == context['owned_origin']
                 and value.get('checkpoint_id') == context['checkpoint']['checkpoint_id']
                 and value.get('loaded_world') == intent['loaded_result']['loaded_world'], 'committed branch fields changed')
        _rebind(intent, value['rebind_result'])
    else:
        raise Error('unsupported record class')


def save_context(owned_origin, current_binding, namespace, continue_original, qualification,
                 deadline_at_utc, *, checkpoint_id=None):
    origin = _origin(owned_origin)
    return SaveContext.from_dict({'v': VERSION, 'kind': SaveContext.KIND, 'recipe': RECIPE,
        'checkpoint_id': uuid4().hex if checkpoint_id is None else checkpoint_id, 'owned_origin': origin,
        'binding': _binding(current_binding), 'domain_path': origin['domain_path'],
        'qualification': deepcopy(qualification), 'reservation': deepcopy(namespace),
        'continue_original': deepcopy(continue_original), 'deadline_at_utc': deadline_at_utc})


def _artifact(artifact, context, request):
    _require(type(artifact) is dict, 'selected artifact metadata is missing')
    origin = context['owned_origin']
    path = _path(artifact['path'])
    _require(ntpath.dirname(path) == _path(origin['save_directory']) and path.endswith('.ck3'),
             'selected artifact is outside the owned namespace')
    _require(ntpath.basename(path).casefold() not in {name.casefold() for name in context['reservation']['original_entries']},
             'Save would overwrite an existing namespace entry')
    _file_identity(artifact['identity']); _hex(artifact['sha256'], 64)
    _integer(artifact['bytes'], maximum=2**63-1)
    _integer(artifact['player'], maximum=2**32-1)
    _require(artifact['game_version'] == origin['game_version']
             and artifact['game_date'] == request['source_game_date'] and artifact['player'] == request['actor']['id'],
             'selected artifact does not match the saved world')
    expected = {'ck3rt_checkpoint_epoch': request['epoch'], 'ck3rt_checkpoint_req': request['request_id'],
                'ck3rt_checkpoint_marker': 1, 'ck3rt_checkpoint_actor_hi': request['actor']['id'] // 65536,
                'ck3rt_checkpoint_actor_lo': request['actor']['id'] % 65536}
    _require(artifact['marker'] == expected and all(type(v) is int for v in artifact['marker'].values()),
             'selected artifact marker differs from original Save')
    acquired = _instant(artifact['acquired_at_utc'])
    _require(_instant(request['submitted_at_utc']) <= acquired <= min(_instant(request['deadline_at_utc']),
             _instant(context['deadline_at_utc'])), 'artifact acquisition exceeded an original deadline')


def saved_checkpoint(context, save_request, artifact, continue_effect):
    context = _data(context, SaveContext)
    request = _request(save_request, operation='owned_save', binding=context['binding'])
    return CheckpointRef.from_dict({'v': VERSION, 'kind': CheckpointRef.KIND, 'recipe': RECIPE,
        'checkpoint_id': context['checkpoint_id'], 'save_context': context, 'save_request': request,
        'artifact': deepcopy(artifact), 'continue_effect': deepcopy(continue_effect)})


def _updated_continue(effect, artifact):
    """Validate attribution of the new Continue, without qualifying its old target."""
    original, actual = effect['original'], effect['actual']
    _require(original.get('present') is True and actual.get('present') is True,
             'updated Continue needs the original and actual owned file')
    _file_identity(original.get('identity')); _file_identity(actual.get('identity'))
    _require(type(original.get('bytes')) is str and type(actual.get('bytes')) is str
             and len(actual['bytes']) <= 1_048_576, 'updated Continue bytes are missing/unbounded')
    try:
        document = json.loads(base64.b64decode(actual['bytes'], validate=True).decode('utf-8-sig'))
    except (ValueError, UnicodeError) as exc:
        raise Error('updated Continue is not attributable JSON') from exc
    target = artifact['path']
    _require(type(document) is dict and document.get('title') == ntpath.splitext(ntpath.basename(target))[0],
             'updated Continue title differs from selected artifact')
    if 'filename' in document:
        filename = document['filename']
        _require(type(filename) is str and (filename == ntpath.basename(target)
                 or _path(filename) == _path(target)), 'updated Continue filename differs from selected artifact')


def load_context(checkpoint_ref, owned_origin, current_binding, target_binding, qualification,
                 deadline_at_utc, *, load_id=None):
    checkpoint = _data(checkpoint_ref, CheckpointRef); saved = checkpoint['save_context']
    return LoadContext.from_dict({'v': VERSION, 'kind': LoadContext.KIND, 'recipe': RECIPE,
        'load_id': uuid4().hex if load_id is None else load_id, 'checkpoint': checkpoint, 'owned_origin': _origin(owned_origin),
        'binding': _binding(current_binding), 'target_binding': _binding(target_binding),
        'domain_path': owned_origin['domain_path'], 'qualification': deepcopy(qualification),
        'reservation': saved['reservation'], 'artifact': checkpoint['artifact'], 'save_request': checkpoint['save_request'],
        'continue_original': saved['continue_original'], 'continue_effect': checkpoint['continue_effect'],
        'deadline_at_utc': deadline_at_utc, 'b_result': None})


def expected_world(request):
    context = request.get('checkpoint_context')
    _require(type(context) is dict and context.get('recipe') == RECIPE, 'new recipe required; legacy interpretation stays separate')
    if request.get('operation') == 'owned_load':
        context = _data(context, LoadContext)
        saved = context['save_request']; artifact = context['artifact']
        return {'game_date': artifact['game_date'], 'player': artifact['player'], 'root': artifact['player'],
                'paused': True, 'saved_epoch': saved['epoch'], 'saved_request_id': saved['request_id'], 'arms': 0}
    source = _request(request, operation=request.get('operation'), binding=context['binding'])
    return {'game_date': source['source_game_date'], 'player': source['actor']['id'], 'root': source['actor']['id'],
            'paused': True, 'saved_epoch': source['epoch'], 'saved_request_id': source['request_id'], 'arms': 0}


def _wire(raw):
    _require(type(raw) is str and 0 < len(raw) <= 65536 and 'ck3rt>' in raw, 'missing native result line')
    fields = {}
    for token in raw.split('ck3rt>', 1)[1].split():
        _require('=' in token, 'malformed native result token')
        key, value = token.split('=', 1)
        _require(key and key not in fields, 'duplicate native result key')
        fields[key] = value
    _require(fields.get('v') == '1', 'unsupported native result wire version')
    return fields


def _evidence(result, request, deadline):
    _require(result.get('phase') == 'complete', 'actual terminal result is required')
    binding = {key: request[key] for key in _BINDING}
    actual = (_rebind_request(result, binding=binding) if request['operation'] == 'transport.rebind'
              else _request(result, operation=request['operation'], binding=binding))
    _require(actual == request,
             'terminal belongs to another request')
    poll = result['terminal_evidence']; raw = result['source_line']
    _require(type(poll) is dict and poll.get('live_eligible') is True
             and all(poll.get(key) == request[key] for key in ('run_id','branch_id','epoch'))
             and type(poll.get('epoch')) is int
             and poll.get('next_cursor', {}).get('historical') is False,
             'terminal needs eligible same-binding captured provenance')
    rows = [row for row in poll['records'] if row.get('source') == 'debug' and row.get('raw') == raw]
    _require(len(rows) == 1 and rows[0].get('encoding_error') is False, 'terminal source record is missing/ambiguous')
    row = rows[0]
    generation = row.get('generation', row.get('source_generation'))
    _require(generation == request.get('gui_generation', request.get('log_generation')), 'terminal debug generation changed')
    captured = _instant(row['observed_at_utc'])
    _require(_instant(request['submitted_at_utc']) <= captured <= min(_instant(request['deadline_at_utc']),
             _instant(deadline)), 'terminal capture exceeded an original deadline')
    fields = _wire(raw)
    _require(fields.get('epoch') == str(request['epoch']) and fields.get('req') == str(request['request_id']),
             'native line belongs to another epoch/request')
    return fields, captured


def _mark_b(result, context):
    request = _request(result, operation='owned_mark_b', binding=context['binding'])
    fields, captured = _evidence(result, request, context['deadline_at_utc'])
    prior = result.get('checkpoint_context')
    _require(type(prior) is dict and prior.get('b_result') is None
             and {k:v for k,v in prior.items() if k != 'b_result'} ==
                 {k:v for k,v in context.items() if k != 'b_result'}, 'B marker context changed')
    _require(result.get('execution_status') == 'checkpoint_completed' and result.get('marker') == 2
             and fields.get('kind') == 'checkpoint' and fields.get('marker') == '2'
             and fields.get('op') == '7'
             and fields.get('date') == request['source_game_date'] and fields.get('paused') == '1'
             and fields.get('player') == fields.get('root') == str(request['actor']['id']),
             'current-world B marker is not established')
    return request, captured


def mark_b_context(context, mark_b_result):
    context = _data(context, LoadContext)
    _require(context['b_result'] is None, 'original B marker is already bound')
    context['b_result'] = deepcopy(mark_b_result)
    return LoadContext.from_dict(context)


def _load_evidence(context, load_request, loaded_result):
    request = _request(load_request, operation='owned_load', binding=context['binding'])
    _require(_data(load_request['checkpoint_context'], LoadContext) == context
             and _data(loaded_result['checkpoint_context'], LoadContext) == context,
             'Load changed its original issuing/artifact context')
    if context.get('b_result') is not None:
        marked, mark_time = _mark_b(context['b_result'], context)
        _require(request['request_id'] > marked['request_id'] and request['actor'] == marked['actor']
                 and request['source_game_date'] == marked['source_game_date']
                 and _instant(request['submitted_at_utc']) >= mark_time,
                 'Load issuing authority differs from the supplied B witness')
    fields, captured = _evidence(loaded_result, request, context['deadline_at_utc'])
    target = expected_world({**request, 'checkpoint_context': context})
    world = loaded_result.get('loaded_world')
    _require(type(world) is dict and set(world) == set(target)
             and all(type(world[key]) is int for key in ('player','root','saved_epoch','saved_request_id','arms'))
             and world.get('paused') is True, 'loaded world values have invalid types')
    _require(loaded_result.get('execution_status') == 'checkpoint_completed'
             and type(loaded_result.get('marker')) is int and loaded_result['marker'] == 1 and world == target
             and fields.get('kind') == 'load_witness' and fields.get('marker') == '1'
             and fields.get('saved_epoch') == str(target['saved_epoch'])
             and fields.get('saved_req') == str(target['saved_request_id'])
             and fields.get('date') == target['game_date'] and fields.get('paused') == '1'
             and fields.get('player') == fields.get('root') == str(target['player']) and fields.get('arms') == '0',
             'actual loaded world does not match selected artifact A')
    return request, captured


def loaded_branch_intent(context, load_request, loaded_result):
    context = _data(context, LoadContext)
    _load_evidence(context, load_request, loaded_result)
    request = deepcopy(load_request)
    receipt = deepcopy(loaded_result)
    # The transport's pending request acquires these fields after publication.
    # Preserve them once, in the terminal receipt shared with the workflow.
    for field in ('checkpoint_frames', 'native_load_claimed', 'native_publications', 'parked', 'parked_script'):
        if field in request:
            _require(field in receipt and request[field] == receipt[field],
                     'Load progress differs from its retained terminal receipt')
            del request[field]
    receipt.pop('observed_at_utc', None)  # The raw terminal poll carries the capture time.
    return BranchIntent.from_dict({'v': VERSION, 'kind': BranchIntent.KIND, 'recipe': RECIPE,
        'phase': 'AWAITING_REBIND', 'transition_id': context['load_id'], 'load_context': context,
        'load_request': request, 'loaded_result': receipt})


def _rebind(intent, result):
    context = intent['load_context']; target = context['target_binding']
    request = _rebind_request(result, binding=target)
    loaded, loaded_at = _load_evidence(context, intent['load_request'], intent['loaded_result'])
    _require(result.get('action') == 2 and type(result.get('action')) is int
             and result.get('execution_status') == 'bridge_rebound'
             and result.get('branch_transition_id') == context['load_id']
             and request['request_id'] > max(loaded['request_id'], context['save_request']['request_id'])
             and request['log_generation'] == loaded['gui_generation']
             and _instant(request['submitted_at_utc']) >= loaded_at, 'rebind is not the original Load successor')
    fields, _ = _evidence(result, request, context['deadline_at_utc'])
    _require(fields.get('kind') == 'complete' and fields.get('action') == '2', 'actual rebind completion is missing')


def commit_branch(intent, rebind_result):
    intent = _data(intent, BranchIntent)
    _rebind(intent, rebind_result)
    context = intent['load_context']
    return CommittedBranch.from_dict({'v': VERSION, 'kind': CommittedBranch.KIND, 'recipe': RECIPE,
        'phase': 'COMMITTED', 'intent': intent, 'rebind_result': deepcopy(rebind_result),
        'transition_id': context['load_id'], 'binding': context['target_binding'], 'previous_binding': context['binding'],
        'owned_origin': context['owned_origin'], 'checkpoint_id': context['checkpoint']['checkpoint_id'],
        'loaded_world': intent['loaded_result']['loaded_world'],
        'actor_authority': False, 'requires_fresh_probe': True})


def require_current_binding(reference_binding, committed_branch):
    """Reject old world-reference identities; this never qualifies an actor."""
    branch = _data(committed_branch, CommittedBranch)
    reference = _binding(reference_binding)
    _require(reference == branch['binding'], 'stale world reference belongs to a previous branch/epoch')
    return reference
