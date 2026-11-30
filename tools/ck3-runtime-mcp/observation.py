"""Bounded, read-only CK3 log observation for one explicit run and branch.

The bounded cursor is adapted from AGI-CK3 ``src/ck3env/observe.py`` at
f7ba72c85fcbb4d6cf11404a31ed1968170c8335 (MIT, AGI CK3 contributors).
The wire marker and numeric epoch follow the local T1 ``bridge/README.md``.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from math import isfinite
import hashlib
import os
from pathlib import Path
import re
from typing import Mapping
from transport import matches_request_event, mod_test_rejection_phase
from mod_test_dispatch import YU_FIELD_TYPES, PFA1_FIELD_TYPES, PFA1_FIXTURE_FIELD_TYPES, PFA1_CASE_FIELD_TYPES, PFA1_MODEL_FIELD_TYPES, PFA1_NATIVE_FIELD_TYPES, PFA1_CONTEXT_FIELDS


TAG = "ck3rt>"
MAX_BYTES = 1 << 20
MAX_RECORDS = 200
SUPPORTED_FIELDS = frozenset({
    "gold", "prestige", "player_character", "root_character", "game_date",
    "invite_knights_decision_active", "number_of_invite_knights_countdown", "paused",
}) | frozenset(YU_FIELD_TYPES) | frozenset(PFA1_FIELD_TYPES) | frozenset(PFA1_FIXTURE_FIELD_TYPES) | frozenset(PFA1_CASE_FIELD_TYPES) | frozenset(PFA1_MODEL_FIELD_TYPES) | frozenset(PFA1_NATIVE_FIELD_TYPES)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _generation(stat) -> str:
    return f"{stat.st_dev}:{stat.st_ino}:{stat.st_ctime_ns}"


def _record_extent(samples, name, stat) -> None:
    samples.setdefault(name, []).append({'generation': _generation(stat), 'end_offset': stat.st_size,
                                         'sampled_at_utc': _now()})


def _prefix(path: Path, length: int) -> bytes:
    with path.open("rb") as stream:
        return stream.read(length)


def _check_ids(run_id: str, branch_id: str) -> None:
    if not isinstance(run_id, str) or not run_id or not isinstance(branch_id, str) or not branch_id:
        raise ValueError("run_id and branch_id must be nonempty strings")


def _integer(raw: str | None) -> int | None:
    if not isinstance(raw, str) or len(raw) > 64:
        return None
    try:
        value = Decimal(raw)
        return int(value) if value.is_finite() and value == value.to_integral_value() and abs(value) < 2**63 else None
    except (InvalidOperation, ValueError, OverflowError):
        return None


def _typed_pfa1_state(raw, typed, errors, missing):
    """No omission or malformed representation becomes an absent-before success."""
    for field, kind in PFA1_FIELD_TYPES.items():
        if field not in raw:
            missing[field] = 'PFA1_SAMPLE_NOT_EMITTED'
            continue
        value = raw[field]
        try:
            if kind == 'identifier':
                if not re.fullmatch(r'[A-Za-z0-9_]{1,128}', value):
                    raise ValueError('invalid title identifier')
            elif kind == 'number':
                value = float(Decimal(value))
                if not isfinite(value) or not 0 <= value <= 100:
                    raise ValueError('invalid county control')
            else:
                value = _integer(value)
                maximum = 2**32 - 1 if field.endswith('holder_id') or field == 'pfa1_execute_actor_id' else 2**31 - 1
                if value is None or not 0 <= value <= maximum or kind == 'boolean' and value not in (0, 1):
                    raise ValueError('invalid bounded scalar')
                if kind == 'boolean':
                    value = bool(value)
            typed[field] = value
        except (ValueError, TypeError, InvalidOperation, OverflowError):
            errors[field] = 'INVALID_PFA1_' + kind.upper() + ':' + raw[field]
    if not any(field in errors or field in missing for field in PFA1_FIELD_TYPES):
        def require(ok, field):
            if not ok:
                errors[field] = 'INCONSISTENT_PFA1_REPRESENTATION'
        for presence, value in (('pfa1_phase_present', 'pfa1_phase'),
                                ('pfa1_generation_present', 'pfa1_generation')):
            require((typed[value] > 0) if typed[presence] else typed[value] == 0, value)
        require(typed['pfa1_phase'] <= 6, 'pfa1_phase')
        if typed['pfa1_county_present']:
            require(typed['pfa1_county_id'] != '0', 'pfa1_county_id')
        else:
            require(typed['pfa1_county_id'] == '0' and typed['pfa1_holder_id'] == 0
                    and typed['pfa1_county_control'] == 0 and not typed['pfa1_phase_present']
                    and not typed['pfa1_generation_present'], 'pfa1_county_present')
        witness = ('pfa1_execute_epoch', 'pfa1_execute_request', 'pfa1_execute_actor_id')
        require(all(typed[k] > 0 for k in witness) if typed['pfa1_witness_present']
                else all(typed[k] == 0 for k in witness), 'pfa1_witness_present')
        if typed['pfa1_prepare_seen']:
            require(typed['pfa1_witness_present'] and typed['pfa1_preconditions_ok']
                    and typed['pfa1_start_invoked'] and typed['pfa1_prepared_county_id'] != '0'
                    and typed['pfa1_prepared_holder_id'] > 0 and typed['pfa1_prepared_phase'] == 1
                    and typed['pfa1_prepared_generation'] > 0, 'pfa1_prepare_seen')
        else:
            require(typed['pfa1_prepared_county_id'] == '0' and typed['pfa1_prepared_holder_id'] == 0
                    and typed['pfa1_prepared_phase'] == 0 and typed['pfa1_prepared_generation'] == 0
                    and typed['pfa1_prepared_control'] == 0, 'pfa1_prepare_seen')
    if any(field in errors or field in missing for field in PFA1_FIELD_TYPES):
        for field in PFA1_FIELD_TYPES:
            typed.pop(field, None)
            missing.setdefault(field, 'PFA1_PROJECTION_INCOMPLETE')


def validate_pfa1_witness(before, after, requests, decision):
    """Business provenance only; no admission, publication, or freshness changes."""
    b, a = before.get('typed_fields', {}), after.get('typed_fields', {})
    if any(k not in b or k not in a for k in PFA1_FIELD_TYPES):
        return ['pfa1 projection is missing or invalid']
    if b.get('pfa1_eligible_count', 1) != 1:
        return ['pfa1 before county selection is absent or ambiguous']
    try:
        br, er, ar = (requests[k] for k in ('before', 'decision', 'after'))
        if (br['action'], er['action'], ar['action']) != (0, 4, 0):
            return ['pfa1 stage action mismatch']
        if any(r[k] != er[k] for r in (br, ar) for k in ('run_id', 'branch_id', 'observation_id', 'epoch')):
            return ['pfa1 stage binding mismatch']
        if decision['request_id'] != er['request_id'] or decision['epoch'] != er['epoch']:
            return ['pfa1 confirmed action4 identity mismatch']
        if not a['pfa1_witness_present']:
            return ['pfa1 entry witness not observed']
        if (b['pfa1_before_epoch'], b['pfa1_before_request']) != (br['epoch'], br['request_id']):
            return ['pfa1 before projection belongs to another sample']
        if (a['pfa1_before_epoch'], a['pfa1_before_request']) != (br['epoch'], br['request_id']):
            return ['pfa1 witness belongs to another before sample']
        if (a['pfa1_execute_epoch'], a['pfa1_execute_request']) != (er['epoch'], er['request_id']):
            return ['pfa1 witness belongs to another execute request']
        actor = er['actor']['id']
        if (a['pfa1_execute_actor_id'] != actor or b['player_character']['id'] != actor
                or a['player_character']['id'] != actor):
            return ['pfa1 witness actor mismatch']
        if (b['pfa1_county_id'] != a['pfa1_county_id']
                or b['pfa1_holder_id'] != a['pfa1_holder_id']):
            return ['pfa1 county or holder changed across initialization']
        if a['pfa1_prepare_seen'] and (a['pfa1_prepared_county_id'] != a['pfa1_county_id']
                or a['pfa1_prepared_holder_id'] != actor or a['pfa1_holder_id'] != actor
                or a['pfa1_prepared_generation'] != a['pfa1_generation']):
            return ['pfa1 selected-county preparation is foreign or stale']
    except (KeyError, TypeError):
        return ['pfa1 persisted request or sample identity is missing']
    return []


def _typed_pfa1_fixture(raw, typed, errors, missing):
    if not any(k in raw for k in PFA1_FIXTURE_FIELD_TYPES):
        return  # Earlier normal pfa1 records retain their exact 23-field contract.
    for key, kind in PFA1_FIXTURE_FIELD_TYPES.items():
        try:
            value = raw[key]
            if kind == 'identifier':
                if not re.fullmatch(r'[A-Za-z0-9_]{1,128}', value):
                    raise ValueError('invalid identifier')
            elif kind == 'number':
                value = float(Decimal(value))
                if not isfinite(value) or not 0 <= value <= 100:
                    raise ValueError('invalid control')
            else:
                value = _integer(value)
                limit = 2**32 if key.endswith('holder_id') or key.endswith('actor_id') else 2**31
                if value is None or not 0 <= value < limit or kind == 'boolean' and value not in (0, 1):
                    raise ValueError('invalid scalar')
                if kind == 'boolean':
                    value = bool(value)
            typed[key] = value
        except (KeyError, ValueError, TypeError, InvalidOperation, OverflowError):
            errors[key] = 'INVALID_OR_MISSING_PFA1_FIXTURE_FIELD'
    if not any(k in errors for k in PFA1_FIXTURE_FIELD_TYPES):
        absent = not typed['pfa1_seed_present']
        if ((absent and (typed['pfa1_seed_id'] != '0' or typed['pfa1_seed_holder_id'] != 0
                        or typed['pfa1_seed_control'] != 0 or typed['pfa1_seed_geographic']))
                or (not absent and (typed['pfa1_seed_id'] == '0' or typed['pfa1_seed_holder_id'] == 0))
                or typed['pfa1_fixture_applied'] and not typed['pfa1_fixture_claimed']):
            errors['pfa1_seed_present'] = 'INCONSISTENT_PFA1_FIXTURE_REPRESENTATION'
    if any(k in errors for k in PFA1_FIXTURE_FIELD_TYPES):
        for key in PFA1_FIXTURE_FIELD_TYPES:
            typed.pop(key, None)
            missing[key] = 'PFA1_FIXTURE_PROJECTION_INCOMPLETE'


def _typed_pfa1_case(raw, typed, errors, missing):
    """Optional normal-option facts, never an armed request or selection authority."""
    if not any(key in raw for key in PFA1_CASE_FIELD_TYPES):
        return
    for key, kind in PFA1_CASE_FIELD_TYPES.items():
        value = _integer(raw.get(key))
        limit = 2**32 if key.endswith('_id') else 2**31
        if value is None or not 0 <= value < limit or kind == 'boolean' and value not in (0, 1):
            errors[key] = 'INVALID_OR_MISSING_PFA1_CASE_FIELD'
        else:
            typed[key] = bool(value) if kind == 'boolean' else value
    if not any(key in errors for key in PFA1_CASE_FIELD_TYPES):
        def require(ok, key):
            if not ok:
                errors[key] = 'INCONSISTENT_PFA1_CASE_REPRESENTATION'
        county = typed.get('pfa1_county_present', False)
        require(all(key in typed for key in PFA1_FIELD_TYPES), 'pfa1_active_present')
        if typed['pfa1_active_present']:
            require(county and typed['pfa1_active_count'] == 1
                    and typed.get('pfa1_phase_present') and 1 <= typed['pfa1_phase'] <= 4
                    and typed.get('pfa1_generation_present'), 'pfa1_active_present')
        require((typed['pfa1_court_id'] > 0) if county else typed['pfa1_court_id'] == 0, 'pfa1_court_id')
        require(typed['pfa1_court_is_actor'] == (county and typed['pfa1_court_id'] ==
                typed.get('root_character', {}).get('id')), 'pfa1_court_is_actor')
        for name in ('actual', 'reported', 'judgment'):
            present, value = typed['pfa1_' + name + '_present'], typed['pfa1_' + name]
            require((county and (1 if name == 'actual' else 0) <= value <= 2) if present else value == 0,
                    'pfa1_' + name)
        for name, event in (('report', 1), ('court', 2)):
            prefix = 'pfa1_' + name + '_'
            if typed[prefix + 'witness_present']:
                require(county and typed.get('pfa1_generation_present')
                        and typed[prefix + 'generation'] == typed['pfa1_generation']
                        and typed[prefix + 'event'] == event and 1 <= typed[prefix + 'option'] <= 3
                        and typed[prefix + 'root_id'] > 0, prefix + 'witness_present')
            else:
                # The producer keeps an evaluable character for absent-witness localization only.
                require(all(typed[prefix + key] == 0 for key in ('event', 'option', 'generation'))
                        and typed[prefix + 'root_id'] in (0, typed.get('root_character', {}).get('id')),
                        prefix + 'witness_present')
        if not county:
            require(not any(typed[key] for key in PFA1_CASE_FIELD_TYPES if key != 'pfa1_active_count'),
                    'pfa1_active_present')
    if any(key in errors for key in PFA1_CASE_FIELD_TYPES):
        for key in PFA1_CASE_FIELD_TYPES:
            typed.pop(key, None)
            missing[key] = 'PFA1_CASE_PROJECTION_INCOMPLETE'


def _typed_pfa1_model(raw, typed, errors, missing):
    """Optional diagnostic facts; neither an option identity nor Select authority."""
    if not any(key in raw for key in PFA1_MODEL_FIELD_TYPES):
        return
    for key, kind in PFA1_MODEL_FIELD_TYPES.items():
        value = _integer(raw.get(key))
        limit = 2**32 if key.endswith('_id') else 2**31
        if value is None or not 0 <= value < limit or kind == 'boolean' and value not in (0, 1):
            errors[key] = 'INVALID_OR_MISSING_PFA1_MODEL_FIELD'
        else:
            typed[key] = bool(value) if kind == 'boolean' else value
    if not any(key in errors for key in PFA1_MODEL_FIELD_TYPES):
        good = (typed['pfa1_event_nonce_present'] == (typed['pfa1_event_nonce'] > 0)
                and (not typed['pfa1_event_nonce_present'] or typed.get('pfa1_active_present') is True))
        if typed['pfa1_model_armed']:
            good = (good and typed['pfa1_event_nonce_present'] and typed['pfa1_model_event'] == 1
                    and typed['pfa1_model_nonce'] == typed['pfa1_event_nonce']
                    and typed['pfa1_model_generation'] == typed.get('pfa1_generation')
                    and all(typed[key] > 0 for key in ('pfa1_model_epoch', 'pfa1_model_request',
                        'pfa1_model_before_epoch', 'pfa1_model_before_request', 'pfa1_model_root_id')))
        else:
            good = good and not any(typed[key] for key in PFA1_MODEL_FIELD_TYPES
                if key not in ('pfa1_event_nonce_present', 'pfa1_event_nonce', 'pfa1_model_root_id'))
        good = good and (not typed['pfa1_model_valid_seen'] or typed['pfa1_model_three'])
        if not good:
            errors['pfa1_model_armed'] = 'INCONSISTENT_PFA1_MODEL_REPRESENTATION'
    if any(key in errors for key in PFA1_MODEL_FIELD_TYPES):
        for key in PFA1_MODEL_FIELD_TYPES:
            typed.pop(key, None)
            missing[key] = 'PFA1_MODEL_PROJECTION_INCOMPLETE'


def _typed_pfa1_native(raw,typed,errors,missing):
    """An optional atomic producer group, never a Boolean supplied by a caller."""
    if not any(key in raw for key in PFA1_NATIVE_FIELD_TYPES):return
    for key,kind in PFA1_NATIVE_FIELD_TYPES.items():
        value=_integer(raw.get(key));limit=2**32 if key.endswith('_id') else 2**31
        if value is None or not 0<=value<limit or kind=='boolean' and value not in (0,1):
            errors[key]='INVALID_OR_MISSING_PFA1_NATIVE_FIELD'
        else:typed[key]=bool(value) if kind=='boolean' else value
    if not any(key in errors for key in PFA1_NATIVE_FIELD_TYPES):
        a={key.removeprefix('pfa1_native_'):typed[key] for key in PFA1_NATIVE_FIELD_TYPES}
        good=(a['seen']<=3 and a['matches']<=a['seen'] and a['option_index']<=3
            and (not a['valid'] or a['matches']>0)
            and (not a['body_returned'] or a['body_claim']) and (not a['body_claim'] or a['issued']))
        if a['probe']:
            good=good and all(a[key]>0 for key in ('epoch','request','root_id','generation','nonce'))
        else:
            good=good and all(not a[key] for key in a if key not in ('root_id','option_index')) and a['option_index']==3
        if a['issued']:
            good=good and (a['windows'],a['seen'],a['matches'],a['valid'])==(1,3,1,True) and a['option_index']<3
            good=good and a['select_epoch']==a['epoch'] and a['select_request']>0
        if not good:errors['pfa1_native_probe']='INCONSISTENT_PFA1_NATIVE_REPRESENTATION'
    if any(key in errors for key in PFA1_NATIVE_FIELD_TYPES):
        for key in PFA1_NATIVE_FIELD_TYPES:
            typed.pop(key,None);missing[key]='PFA1_NATIVE_PROJECTION_INCOMPLETE'


def validate_pfa1_native_report_witness(before,after,requests,decision):
    """The normal action4's retained requests and the actual named option body must agree."""
    try:
        b,a=before['typed_fields'],after['typed_fields'];br,er,ar=(requests[key] for key in ('before','decision','after'))
        if ((br['action'],er['action'],ar['action'])!=(0,4,0)
                or any(r[key]!=er[key] for r in (br,ar) for key in ('run_id','branch_id','observation_id','epoch'))
                or (decision['epoch'],decision['request_id'])!=(er['epoch'],er['request_id'])
                or (a['pfa1_native_select_epoch'],a['pfa1_native_select_request'])!=(er['epoch'],er['request_id'])
                or (a['pfa1_native_select_before_epoch'],a['pfa1_native_select_before_request'])!=(br['epoch'],br['request_id'])
                or not b['pfa1_native_probe'] or (b['pfa1_native_windows'],b['pfa1_native_seen'],b['pfa1_native_matches'],b['pfa1_native_valid'])!=(1,3,1,True)
                or not 0<=b['pfa1_native_option_index']<3 or b['pfa1_native_nonce']!=b['pfa1_event_nonce']
                or b['pfa1_native_generation']!=b['pfa1_generation'] or b['pfa1_native_epoch']!=er['epoch']
                or any(a[key]!=b[key] for key in ('pfa1_county_id','pfa1_holder_id','pfa1_generation',
                    'pfa1_native_epoch','pfa1_native_request','pfa1_native_root_id','pfa1_native_generation',
                    'pfa1_native_nonce','pfa1_native_option_index'))
                or any(s[key]['id']!=er['actor']['id'] for s in (b,a) for key in ('player_character','root_character'))
                or a['pfa1_native_root_id']!=er['actor']['id'] or a['pfa1_holder_id']!=er['actor']['id']
                or b['pfa1_reported_present'] is not False or b['pfa1_deferred'] is not False
                or any(a[key] is not True for key in ('pfa1_native_issued','pfa1_native_body_claim','pfa1_native_body_returned','pfa1_report_witness_present','pfa1_reported_present'))
                or (a['pfa1_report_event'],a['pfa1_report_option'],a['pfa1_report_root_id'],a['pfa1_report_generation'])!=(1,1,er['actor']['id'],a['pfa1_generation'])
                or a['pfa1_reported']!=a['pfa1_actual']):
            return ['native option/issue/body witness differs from original requests/event/player/ROOT']
        age=(datetime.fromisoformat(after['state_observed_at_utc'])-datetime.fromisoformat(er['submitted_at_utc'])).total_seconds()
        if not 0<=age<=5:return ['native report outcome is outside the original execute/fresh-after interval']
    except (KeyError,TypeError,ValueError):return ['native report request/source/body witness missing or malformed']
    return []


def validate_pfa1_model_witness(before, after, requests, decision):
    """Validate the arm against actual retained requests, not request arithmetic."""
    try:
        b, a = before['typed_fields'], after['typed_fields']
        br, er, ar = (requests[key] for key in ('before', 'decision', 'after'))
        if ((br['action'], er['action'], ar['action']) != (0, 4, 0)
                or any(r[key] != er[key] for r in (br, ar) for key in ('run_id', 'branch_id', 'observation_id', 'epoch'))
                or (decision['epoch'], decision['request_id']) != (er['epoch'], er['request_id'])
                or (a['pfa1_model_epoch'], a['pfa1_model_request']) != (er['epoch'], er['request_id'])
                or (a['pfa1_model_before_epoch'], a['pfa1_model_before_request']) != (br['epoch'], br['request_id'])
                or not a['pfa1_model_armed'] or not b['pfa1_event_nonce_present']
                or a['pfa1_model_event'] != 1 or a['pfa1_model_nonce'] != a['pfa1_event_nonce']
                or a['pfa1_model_generation'] != a['pfa1_generation']
                or any(a[key] != b[key] for key in ('pfa1_county_id', 'pfa1_holder_id', 'pfa1_generation', 'pfa1_event_nonce'))
                or a['pfa1_model_root_id'] != er['actor']['id']
                or any(s['player_character']['id'] != er['actor']['id'] or s['root_character']['id'] != er['actor']['id']
                    or s['pfa1_holder_id'] != er['actor']['id'] or s['pfa1_active_present'] is not True
                    or s['pfa1_phase'] != 1 or s['pfa1_reported_present'] is not False for s in (b, a))):
            return ['PFA1 model arm differs from actual requests/event/player/ROOT']
        # A late projected latch is not a fresh engine qualification receipt.
        if a['pfa1_model_three'] or a['pfa1_model_valid_seen']:
            age = (datetime.fromisoformat(after['state_observed_at_utc']) -
                   datetime.fromisoformat(er['submitted_at_utc'])).total_seconds()
            if not 0 <= age <= 5:
                return ['PFA1 model callback not bounded by the original execute/fresh after interval']
    except (KeyError, TypeError, ValueError):
        return ['PFA1 model request/source witness missing or malformed']
    return []


def validate_pfa1_fixture_witness(before, after, requests, decision):
    b, a = before.get('typed_fields', {}), after.get('typed_fields', {})
    try:
        br, er, ar = (requests[k] for k in ('before', 'decision', 'after'))
        if ((br['action'], er['action'], ar['action']) != (0, 4, 0)
                or any(r[k] != er[k] for r in (br, ar) for k in ('run_id', 'branch_id', 'observation_id', 'epoch'))
                or (decision['epoch'], decision['request_id']) != (er['epoch'], er['request_id'])
                or (a['pfa1_fixture_epoch'], a['pfa1_fixture_request']) != (er['epoch'], er['request_id'])
                or (a['pfa1_fixture_before_epoch'], a['pfa1_fixture_before_request']) != (br['epoch'], br['request_id'])
                or a['pfa1_fixture_actor_id'] != er['actor']['id']
                or b['pfa1_seed_id'] != a['pfa1_seed_id']
                or b['pfa1_seed_holder_id'] != a['pfa1_seed_holder_id']
                or a['pfa1_seed_holder_id'] != er['actor']['id']):
            return ['fixture witness differs from actual requests/seed/actor']
    except (KeyError, TypeError):
        return ['fixture witness is missing or incomplete']
    return []


def project_pfa1_execution_context(decision, request, generation):
    """Optional historical diagnostics from the actual terminal; never new authority."""
    evidence = (decision or {}).get('terminal_evidence') or {}
    records = evidence.get('records') or []
    rows = [row for row in records if ' ctx_' in row.get('raw', '')]
    if not rows:
        return None  # Old material keeps its exact result shape and admission behavior.
    result = {'status': 'UNBOUND', 'values': {}, 'errors': [],
              'projection_only': True, 'mutation_authority': False}
    try:
        def require(ok, reason):
            if not ok:
                raise ValueError(reason)
        require(isinstance(request, dict) and len(rows) == 1, 'missing request or duplicate context terminal')
        require(decision.get('phase') == 'complete' and decision.get('execution_status') == 'mod_test_invoked',
                'context is not an invoked terminal')
        require(all(decision.get(key) == request[key] for key in
                    ('run_id', 'branch_id', 'observation_id', 'epoch', 'request_id', 'action'))
                and request['action'] == 4, 'context request binding differs')
        require(all(evidence.get(key) is False for key in ('generation_changed', 'gap', 'truncated')),
                'context source barriers are incomplete or blocked')
        row = rows[0]
        require(row.get('source') == 'debug' and row.get('generation') == generation
                and row.get('encoding_error') is False, 'context source/generation differs')
        require(re.search(r'file: common/scripted_effects/ck3rt_mod_tests\.txt line: [0-9]+ '
                          r'\(ck3rt_mod_test_emit_terminal_effect\): ', row['raw']) is not None,
                'context producer differs')
        wire = _telemetry(row['raw'])
        require(wire == row.get('telemetry') and wire.get('kind') == 'complete', 'invalid context wire')
        fields = wire['fields']
        from mod_test_dispatch import matches_payload, is_pfa1_fixture
        payload = request['mod_test']
        require(_integer(fields.get('epoch')) == request['epoch']
                and _integer(fields.get('req')) == request['request_id']
                and _integer(fields.get('action')) == 4
                and _integer(fields.get('dispatch')) == payload['dispatch_id']
                and fields.get('status') == 'mod_test_invoked' and fields.get('entry_invoked') == '1'
                and matches_payload(payload, fields), 'context terminal selection differs')
        values = {}
        result['raw_fields'] = {key: fields[key] for key in PFA1_CONTEXT_FIELDS if key in fields}
        for key, (low, high) in PFA1_CONTEXT_FIELDS.items():
            value = _integer(fields.get(key))
            require(value is not None and low <= value <= high, 'missing or invalid context field: ' + key)
            values[key] = value
        actor = request['actor']
        require(actor.get('kind') == 'character' and type(actor.get('id')) is int
                and values['ctx_this_id'] == actor['id']
                and _integer(fields.get('actor_hi')) == 0
                and _integer(fields.get('actor_lo')) == actor['id'], 'context actor differs')
        require(values['ctx_epoch'] == request['epoch'] and values['ctx_request'] == request['request_id'],
                'retained context belongs to another request')
        for stem in ('gui_entry', 'top_liege'):
            require(values[f'ctx_{stem}_present'] or values[f'ctx_{stem}_id'] == values['ctx_this_id'],
                    'invalid absent-scope placeholder: ' + stem)
        require(values['ctx_top_liege_present'] or
                values['ctx_top_liege_celestial'] == values['ctx_top_liege_government'] == 0,
                'absent top liege has a predicate value')
        character = lambda key: {'kind': 'character', 'id': values[key]}
        governments = {0: 'OTHER_OR_UNKNOWN', 1: 'celestial_government', 2: 'feudal_government'}
        top_present = bool(values['ctx_top_liege_present'])
        result.update(status='OBSERVED', values={
            'requested_actor': deepcopy(actor), 'entry_this': character('ctx_this_id'),
            'script_root': character('ctx_root_id'),
            'gui_entry': {'status': 'PRESENT' if values['ctx_gui_entry_present'] else 'NOT_CAPTURED',
                          'character': character('ctx_gui_entry_id') if values['ctx_gui_entry_present'] else None},
            'event_root': {'status': 'NOT_CAPTURED_HERE'},
            'direct_liege': {'status': 'NOT_CAPTURED'},
            'top_liege': {'status': 'PRESENT' if top_present else 'ABSENT',
                          'character': character('ctx_top_liege_id') if top_present else None,
                          'celestial': bool(values['ctx_top_liege_celestial']) if top_present else None,
                          'government': governments[values['ctx_top_liege_government']] if top_present else None},
            'actor_celestial': bool(values['ctx_actor_celestial']),
            'actor_government': governments[values['ctx_actor_government']],
            'has_tgp_dlc_trigger': bool(values['ctx_tgp']),
            'fixture_guard': {'status': ('PASSED' if values['ctx_fixture_passed'] else 'NOT_PASSED')
                              if is_pfa1_fixture(payload) else 'NOT_APPLICABLE',
                              'prior_claim': bool(values['ctx_prior_claim'])}},
            evidence={'source': row['source'], 'generation': generation, 'byte_offset': row['byte_offset'],
                      'request_id': request['request_id'], 'epoch': request['epoch'],
                      'observed_at_utc': row['observed_at_utc'], 'submitted_at_utc': request['submitted_at_utc'],
                      'freshness': 'historical_execution_not_current_authority'})
    except (KeyError, TypeError, ValueError) as error:
        result['errors'].append(str(error))
    return result


def _typed_state(raw: dict[str, str]) -> tuple[dict, dict[str, str], dict[str, str]]:
    """Keep the wire text intact; only project fields with a checked representation."""
    typed: dict = {}
    errors: dict[str, str] = {}
    missing: dict[str, str] = {}
    for source, target in (("player_id", "player_character"), ("root_id", "root_character")):
        if source in raw:
            value = _integer(raw[source])
            if value is None or not 0 < value < 2**32:
                errors[target] = f"INVALID_UINT32:{raw[source]}"
            else:
                typed[target] = {"kind": "character", "id": value}
    if "prestige" in raw:
        try:
            value = float(Decimal(raw["prestige"]))
            if not isfinite(value):
                raise ValueError("nonfinite")
            typed["prestige"] = value
        except (InvalidOperation, ValueError, OverflowError):
            errors["prestige"] = f"INVALID_NUMBER:{raw['prestige']}"
    if "invite_knights_decision_active" in raw:
        value = _integer(raw["invite_knights_decision_active"])
        if value not in (0, 1):
            errors["invite_knights_decision_active"] = f"INVALID_BOOLEAN:{raw['invite_knights_decision_active']}"
        else:
            typed["invite_knights_decision_active"] = bool(value)
    presence = raw.get("number_of_invite_knights_countdown_present")
    if presence is not None:
        present = _integer(presence)
        if present == 0:
            missing["number_of_invite_knights_countdown"] = "VARIABLE_NOT_SET"
        elif present == 1:
            value = _integer(raw.get("number_of_invite_knights_countdown"))
            if value is None or value < 0:
                errors["number_of_invite_knights_countdown"] = f"INVALID_COUNTDOWN:{raw.get('number_of_invite_knights_countdown')}"
            else:
                typed["number_of_invite_knights_countdown"] = value
        else:
            errors["number_of_invite_knights_countdown"] = f"INVALID_PRESENCE:{presence}"
    if "game_date" in raw:
        match = re.fullmatch(r"([0-9]{1,5})\.([0-9]{1,2})\.([0-9]{1,2})", raw["game_date"])
        if not match or not (1 <= int(match[2]) <= 12 and 1 <= int(match[3]) <= 31):
            errors["game_date"] = f"INVALID_GAME_DATE:{raw['game_date']}"
        else:
            typed["game_date"] = ".".join(str(int(part)) for part in match.groups())
    if "paused" in raw:
        if raw["paused"] not in ("0", "1"):
            errors["paused"] = f"INVALID_BOOLEAN:{raw['paused']}"
        else:
            typed["paused"] = raw["paused"] == "1"
    for field, kind in YU_FIELD_TYPES.items():
        if field not in raw:
            missing[field] = "YU_SAMPLE_NOT_EMITTED"
            continue
        value = _integer(raw[field])
        if value is None or value < 0 or kind == "boolean" and value not in (0, 1):
            errors[field] = f"INVALID_YU_{kind.upper()}:{raw[field]}"
        else:
            typed[field] = bool(value) if kind == "boolean" else value
    _typed_pfa1_state(raw, typed, errors, missing)
    _typed_pfa1_fixture(raw, typed, errors, missing)
    _typed_pfa1_case(raw, typed, errors, missing)
    _typed_pfa1_model(raw, typed, errors, missing)
    _typed_pfa1_native(raw, typed, errors, missing)
    return typed, errors, missing


def seed_cursor(
    run_id: str, branch_id: str, sources: Mapping[str, Path], *, epoch: int | None = None,
    at_end: bool = True, min_mtime_ns: int | None = None, min_mtime_source: str | None = None,
    _source_extents: dict | None = None,
) -> dict:
    """Bind trusted paths; at_end ignores older data.

    min_mtime_source=None keeps the all-source time bound.
    """
    _check_ids(run_id, branch_id)
    if epoch is not None and (type(epoch) is not int or not 0 < epoch < 2**31):
        raise ValueError("epoch must be a positive signed 32-bit integer")
    if min_mtime_ns is not None and type(min_mtime_ns) is not int:
        raise ValueError("minimum source time must be integer nanoseconds")
    if min_mtime_source is not None and (min_mtime_ns is None or min_mtime_source not in sources):
        raise ValueError("minimum source time requires a bound source and nanoseconds")
    states = {}
    for name, path in sources.items():
        if not name or not isinstance(path, Path):
            raise ValueError("sources must map names to trusted Path objects")
        try:
            stat = path.stat()
            stream = path.open("rb")
        except FileNotFoundError:
            if min_mtime_ns is not None:
                raise ValueError("cold-session source is missing") from None
            states[name] = {"generation": None, "offset": 0, "prefix": "", "blocked": False, "skip_fragment": False}
            continue
        with stream:
            opened = os.fstat(stream.fileno())
            if (opened.st_dev, opened.st_ino) != (stat.st_dev, stat.st_ino):
                raise ValueError("log object changed while opening its boundary")
            length = min(stat.st_size, 128)
            prefix = stream.read(length)
            tail = b""
            if at_end and stat.st_size:
                stream.seek(stat.st_size - 1)
                tail = stream.read(1)
            stream.seek(0)
            after = os.fstat(stream.fileno())
            current = path.stat()
            if ((after.st_dev, after.st_ino) != (stat.st_dev, stat.st_ino)
                    or _generation(current) != _generation(stat) or after.st_size < stat.st_size
                    or current.st_size < stat.st_size
                    or stream.read(length) != prefix or len(prefix) != length
                    or (at_end and stat.st_size and len(tail) != 1)):
                raise ValueError("log changed while seeding its boundary; preserve the prior cursor")
            if (min_mtime_ns is not None and (min_mtime_source is None or name == min_mtime_source)
                    and any(info.st_mtime_ns < min_mtime_ns for info in (stat, opened, after, current))):
                raise ValueError("log predates the exact cold-process creation")
        if _source_extents is not None:
            _record_extent(_source_extents, name, current)
        states[name] = {
            "generation": _generation(stat),
            "offset": stat.st_size if at_end else 0,
            "prefix": prefix.hex(),
            "blocked": False,
            "skip_fragment": bool(at_end and stat.st_size and tail != b"\n"),
        }
    return {"run_id": run_id, "branch_id": branch_id, "epoch": epoch, "historical": not at_end, "sources": states}


def _telemetry(raw: str) -> dict | None:
    marker = raw.find(TAG)
    if marker < 0:
        return None
    fields = {}
    for token in raw[marker + len(TAG):].split():
        if "=" not in token:
            return {"parse_error": "malformed_token"}
        key, value = token.split("=", 1)
        if not key or key in fields:
            return {"parse_error": "duplicate_or_empty_key"}
        fields[key] = value
    if fields.get("v") != "1" or not fields.get("kind"):
        return {"parse_error": "unsupported_version_or_missing_kind"}
    return {"kind": fields.pop("kind"), "fields": fields}


def poll_logs(
    run_id: str,
    branch_id: str,
    sources: Mapping[str, Path],
    cursor: dict,
    *,
    max_records: int = MAX_RECORDS,
    max_bytes_per_source: int = MAX_BYTES,
    kinds: set[str] | None = None,
    transport_capture: bool = False,
    _partial_tail: dict | None = None,
    _source_extents: dict | None = None,
) -> dict:
    """Read complete UTF-8 lines only; a changed generation needs a new bind."""
    from monitor_state import is_envelope as passive_envelope, parse as parse_passive
    _check_ids(run_id, branch_id)
    if cursor.get("run_id") != run_id or cursor.get("branch_id") != branch_id:
        raise ValueError("cursor belongs to another run or branch")
    if set(cursor.get("sources", {})) != set(sources):
        raise ValueError("cursor sources differ from profile sources")
    if not 1 <= max_records <= MAX_RECORDS or not 1 <= max_bytes_per_source <= MAX_BYTES:
        raise ValueError("poll limits exceed the bounded reader")
    if transport_capture and kinds is not None:
        raise ValueError("transport capture cannot filter telemetry kinds")
    next_cursor = {"run_id": run_id, "branch_id": branch_id, "epoch": cursor.get("epoch"), "historical": bool(cursor.get("historical")), "sources": {}}
    records: list[dict] = []
    status: dict[str, dict] = {}
    gap = False
    truncated = False

    def retain_partial(name, stat, chunk, read_start, state, source_status):
        # A witness comes from this exact finite read, never a second EOF probe.
        if (_partial_tail is None or name != 'debug' or state.get('blocked')
                or state.get('skip_fragment') or not state.get('generation')
                or source_status['status'] not in {'CURRENT', 'PARTIAL_LINE'}
                or read_start + len(chunk) != stat.st_size):
            return
        consumed = state['offset'] - read_start
        tail = chunk[consumed:]
        if not 0 <= consumed < len(chunk) or b'\n' in tail:
            return  # A record/budget cutoff with any complete unread line is not a tail.
        _partial_tail.update(v=1, policy='finite-eof-partial-line-v1', source='debug',
            generation=state['generation'], read_offset=read_start, offset=state['offset'],
            finite_eof=stat.st_size, read_end=read_start + len(chunk),
            read_limit=max_bytes_per_source, partial_bytes=len(tail),
            partial_sha256=hashlib.sha256(tail).hexdigest(), contains_newline=False)

    for name, path in sources.items():
        old = cursor["sources"][name]
        state = dict(old)
        next_cursor["sources"][name] = state
        if old.get("blocked"):
            status[name] = {"status": "REQUIRES_REBIND"}
            gap = True
            continue
        try:
            stat = path.stat()
        except FileNotFoundError:
            if old.get("generation") is not None:
                state["blocked"] = True
                gap = True
                status[name] = {"status": "SOURCE_DISAPPEARED"}
            else:
                status[name] = {"status": "MISSING"}
            continue
        if old.get("generation") is None:
            # The new file's existing bytes were never bound to this run.
            state["blocked"] = True
            gap = True
            status[name] = {"status": "SOURCE_APPEARED_REQUIRES_REBIND"}
            continue
        elif (
            old["generation"] != _generation(stat)
            or stat.st_size < old["offset"]
            or _prefix(path, len(bytes.fromhex(old.get("prefix", "")))).hex() != old.get("prefix", "")
        ):
            state["blocked"] = True
            gap = True
            status[name] = {"status": "GENERATION_CHANGED"}
            continue
        if _source_extents is not None:
            _record_extent(_source_extents, name, stat)
        if not transport_capture and len(records) >= max_records:
            truncated = True
            status[name] = {"status": "DEFERRED"}
            continue
        available = stat.st_size - state["offset"]
        if available <= 0:
            status.setdefault(name, {"status": "CURRENT"})
            continue
        read_start = state['offset']
        with path.open("rb") as stream:
            stream.seek(state["offset"])
            chunk = stream.read(min(available, max_bytes_per_source))
        after = path.stat()
        if (_generation(after) != state["generation"] or after.st_size < stat.st_size
                or _prefix(path, len(bytes.fromhex(state.get("prefix", "")))).hex() != state.get("prefix", "")):
            state["blocked"] = True
            gap = True
            status[name] = {"status": "GENERATION_CHANGED_DURING_READ"}
            continue
        if _source_extents is not None and after.st_size != stat.st_size:
            _record_extent(_source_extents, name, after)
        # Match datetime.now's microsecond truncation; float mtime can round up.
        file_mtime_utc = (datetime(1970, 1, 1, tzinfo=timezone.utc)
                          + timedelta(microseconds=stat.st_mtime_ns // 1000)).isoformat()
        end = chunk.rfind(b"\n")
        if end < 0:
            truncated |= transport_capture
            if len(chunk) == max_bytes_per_source and available > len(chunk):
                state["blocked"] = True
                gap = True
                status[name] = {"status": "LINE_EXCEEDS_BUDGET"}
            else:
                status[name] = {"status": "PARTIAL_LINE"}
            retain_partial(name, stat, chunk, read_start, state, status[name])
            continue
        complete = chunk[:end + 1]
        decode_error = False
        for line in complete.split(b"\n")[:-1]:
            start = state["offset"]
            state["offset"] += len(line) + 1
            if state.get("skip_fragment"):
                state["skip_fragment"] = False
                continue
            if not transport_capture and len(records) >= max_records:
                state["offset"] = start
                truncated = True
                break
            line_decode_error = False
            try:
                raw = line.rstrip(b"\r").decode("utf-8")
            except UnicodeDecodeError:
                raw = line.rstrip(b"\r").decode("utf-8", "replace")
                line_decode_error = True
            if transport_capture:
                if passive_envelope(raw):
                    continue  # Reserved passive corruption cannot become an action-stream conflict.
                if not line_decode_error and TAG not in raw:
                    continue
                if len(records) >= max_records:
                    state["offset"] = start
                    truncated = True
                    break
            decode_error |= line_decode_error
            parsed = _telemetry(raw) if name == "debug" and not line_decode_error else None
            if name == 'debug' and passive_envelope(raw):
                parsed = parse_passive(raw)
            if transport_capture and parsed and parsed.get('kind') == 'monitor_state':
                continue  # The independent monitor retains these; they never fill the action queue.
            if kinds is not None and (parsed is None or parsed.get("kind") not in kinds):
                continue
            records.append({
                "source": name,
                "byte_offset": start,
                "observed_at_utc": _now(),
                "file_mtime_utc": file_mtime_utc,
                "raw": raw,
                "telemetry": parsed,
                "encoding_error": line_decode_error,
            })
        unread = stat.st_size - state["offset"]
        truncated |= unread > 0 and (transport_capture or len(chunk) == max_bytes_per_source or len(records) >= max_records)
        status[name] = {"status": "INVALID_UTF8" if decode_error else "CURRENT", "pending_bytes": unread}
        retain_partial(name, stat, chunk, read_start, state, status[name])
    return {
        "run_id": run_id,
        "branch_id": branch_id,
        "epoch": cursor.get("epoch"),
        "records": records,
        "next_cursor": next_cursor,
        "generation_changed": gap,
        "gap": gap,
        "truncated": truncated,
        "source_status": status,
        "live_eligible": not cursor.get("historical", False) and not gap and not truncated,
    }


ACTION_SOURCE_SCOPE = "debug-only-action-v1"


def action_poll_scope(poll: dict) -> str | None:
    """Validate an explicit new capture scope; never project a legacy capture."""
    if "action_source_scope" not in poll:
        if 'action_partial_tail' in poll:
            raise ValueError('partial-tail proof requires its original action capture scope')
        return None
    if (poll["action_source_scope"] != ACTION_SOURCE_SCOPE
            or set(poll.get("source_status", {})) != {"debug"}
            or "debug" not in poll.get("next_cursor", {}).get("sources", {})
            or any(row.get("source") != "debug" for row in poll.get("records", []))):
        raise ValueError("invalid debug-only action capture scope")
    if 'action_partial_tail' in poll:
        proof = poll['action_partial_tail']
        debug = poll['next_cursor']['sources']['debug']
        keys = {'v', 'policy', 'source', 'generation', 'read_offset', 'offset', 'finite_eof',
                'read_end', 'read_limit', 'partial_bytes', 'partial_sha256',
                'contains_newline', 'reader_truncated', 'reader_live_eligible'}
        if (not isinstance(proof, dict) or set(proof) != keys
                or type(proof['v']) is not int or proof['v'] != 1
                or proof['policy'] != 'finite-eof-partial-line-v1' or proof['source'] != 'debug'
                or any(type(proof[k]) is not int for k in
                       ('read_offset', 'offset', 'finite_eof', 'read_end', 'read_limit', 'partial_bytes'))
                or not 0 <= proof['read_offset'] <= proof['offset'] < proof['finite_eof'] == proof['read_end']
                or not 0 < proof['read_end'] - proof['read_offset'] <= proof['read_limit'] <= MAX_BYTES
                or proof['partial_bytes'] != proof['finite_eof'] - proof['offset']
                or proof['offset'] != debug['offset'] or proof['generation'] != debug.get('generation')
                or not proof['generation'] or debug.get('blocked') is not False
                or debug.get('skip_fragment') is not False
                or not isinstance(proof['partial_sha256'], str)
                or re.fullmatch('[0-9a-f]{64}', proof['partial_sha256']) is None
                or proof['contains_newline'] is not False or proof['reader_truncated'] is not True
                or proof['reader_live_eligible'] is not False
                or poll.get('gap') is not False or poll.get('generation_changed') is not False
                or poll.get('truncated') is not False or poll.get('live_eligible') is not True
                or poll['next_cursor'].get('historical') is not False
                or poll['source_status']['debug'].get('status') not in {'CURRENT', 'PARTIAL_LINE'}
                or poll['source_status']['debug'].get('pending_bytes', proof['partial_bytes']) != proof['partial_bytes']
                or any(row.get('encoding_error') is not False
                       or type(row.get('byte_offset')) is not int
                       or not proof['read_offset'] <= row['byte_offset'] < proof['offset']
                       for row in poll['records'])):
            raise ValueError('invalid original finite-EOF action partial-tail proof')
    return ACTION_SOURCE_SCOPE


def poll_action_logs(
    run_id: str, branch_id: str, sources: Mapping[str, Path], cursor: dict, *,
    max_records: int = MAX_RECORDS, max_bytes_per_source: int = MAX_BYTES,
    transport_capture: bool = True,
) -> dict:
    """Capture only the action producer, preserving untouched auxiliary cursors.

    This performs a new read with the original debug boundary. It cannot relabel
    an older full-source capture or clear that capture's gap/encoding barriers.
    Full observation and independent monitoring continue to use ``poll_logs``.
    """
    if "debug" not in sources or "debug" not in cursor.get("sources", {}):
        raise ValueError("action capture requires the original trusted debug source and cursor")
    narrow = deepcopy(cursor)
    narrow["sources"] = {"debug": deepcopy(cursor["sources"]["debug"])}
    partial_tail = {}
    poll = poll_logs(run_id, branch_id, {"debug": sources["debug"]}, narrow,
                     max_records=max_records, max_bytes_per_source=max_bytes_per_source,
                     transport_capture=transport_capture, _partial_tail=partial_tail)
    continued = deepcopy(cursor)
    continued["sources"]["debug"] = poll["next_cursor"]["sources"]["debug"]
    poll["next_cursor"] = continued
    poll["action_source_scope"] = ACTION_SOURCE_SCOPE
    if (partial_tail and poll['truncated'] is True and poll['gap'] is False
            and continued.get('historical') is False):
        partial_tail.update(reader_truncated=True, reader_live_eligible=poll['live_eligible'])
        poll['action_partial_tail'] = partial_tail
        poll.update(truncated=False, live_eligible=True)
    action_poll_scope(poll)
    return poll


def fold_observation(
    poll: dict, prior: dict | None = None, *, request_binding: dict | None = None, max_age_seconds: int = 5
) -> dict:
    """Project telemetry facts without treating unbound log text as live truth."""
    source_scope = action_poll_scope(poll)
    run_id, branch_id = poll["run_id"], poll["branch_id"]
    _check_ids(run_id, branch_id)
    if prior and (prior["run_id"], prior["branch_id"], prior.get("epoch")) != (run_id, branch_id, poll.get("epoch")):
        raise ValueError("observation belongs to another run or branch")
    if type(max_age_seconds) not in (int, float) or not isfinite(max_age_seconds) or not 0 <= max_age_seconds <= 5:
        raise ValueError("max_age_seconds must be between zero and five")
    if request_binding and (
        request_binding.get("run_id"), request_binding.get("branch_id"), request_binding.get("epoch")
    ) != (run_id, branch_id, poll.get("epoch")):
        raise ValueError("request binding belongs to another run, branch or epoch")
    generation = poll["next_cursor"]["sources"].get("debug", {}).get("generation")
    if prior and prior.get("log_generation") != generation:
        raise ValueError("observation belongs to another log generation")
    now = datetime.now(timezone.utc)
    capture_eligible = bool(poll["live_eligible"] is True and poll.get("truncated") is False
        and poll["gap"] is False and poll["next_cursor"].get("historical") is False
        and poll["next_cursor"]["sources"].get("debug", {}).get("blocked") is False)

    def utc(value):
        try:
            result = datetime.fromisoformat(value)
            return result if result.tzinfo else None
        except (ValueError, TypeError):
            return None

    binding = ({key: request_binding.get(key) for key in (
        "run_id", "branch_id", "observation_id", "epoch", "request_id", "action", "submitted_at_utc"
    )} | {"log_generation": generation}) if request_binding else None
    if binding and request_binding.get("actor") is not None:
        binding["actor"] = dict(request_binding["actor"])
    if binding and request_binding.get("action") == 4:
        from mod_test_dispatch import validate_payload
        binding["mod_test"] = validate_payload(request_binding.get("mod_test"))
    wire_binding = (request_binding if binding and request_binding.get('preentry_policy') is not None
                    else binding)
    state = dict(prior or {})
    from yu_succession import KINDS, fold_frames
    yu_frames = None
    if state.get('yu_frames') or any((r.get('telemetry') or {}).get('kind') in KINDS for r in poll['records']):
        yu_frames = fold_frames({**poll, 'observation_id': binding['observation_id'] if binding else None}, state.get('yu_frames'))
    previous = state.get("evidence_binding")
    conflicts = list(state.get("identity_conflicts", []))
    negative_terminals = list(state.get("negative_terminals", []))
    accepted_records = []  # Per-call witnesses; cached terminal flags cannot authorize a handoff.
    blocked = bool(state.get("evidence_blocked") or state.get("gap"))
    if previous != binding:
        # Only a later request following a witnessed terminal may discard request-local evidence.
        rollover = bool(previous and binding
            and all(previous.get(k) == binding.get(k) for k in
                    ("run_id", "branch_id", "observation_id", "epoch", "log_generation"))
            and type(binding["request_id"]) is int and type(previous.get("request_id")) is int
            and binding["request_id"] > previous["request_id"]
            and utc(binding["submitted_at_utc"]) and utc(previous.get("submitted_at_utc"))
            and utc(binding["submitted_at_utc"]) > utc(previous["submitted_at_utc"])
            and utc(state.get("terminal_observed_at_utc", state.get("complete_observed_at_utc")))
            and utc(binding["submitted_at_utc"]) >= utc(state.get("terminal_observed_at_utc", state.get("complete_observed_at_utc")))
            and state.get("terminal_verified") and state.get("capture_eligible") is True
            and state.get("terminal_request_id", state.get("complete_request_id")) == previous["request_id"])
        if previous and not rollover:
            blocked = True
        if not previous and any(state.get(k) is not None for k in ("state_request_id", "complete_request_id")):
            blocked = True  # Legacy cached samples lack the full external request binding.
        if rollover:
            expected_identity = {key: previous[key] for key in ("epoch", "request_id", "log_generation")}
            conflicts = [item for item in conflicts if not (
                item.get("binding") == previous and item.get("scope") == "request"
                and item.get("source") == "debug" and item.get("request_identity") == expected_identity)]
        state = {}
    if state.get("capture_eligible") is not True:
        state = {}  # Legacy positive caches have no captured eligibility; keep the barriers below.
    state["capture_eligible"] = capture_eligible or state.get("capture_eligible") is True
    state["evidence_binding"] = binding
    state["negative_terminals"] = negative_terminals
    state["evidence_blocked"] = bool(blocked or poll["gap"]
        or poll["next_cursor"].get("historical")
        or poll["next_cursor"]["sources"].get("debug", {}).get("blocked"))
    state["fields"] = dict(state.get("fields", {}))
    state["typed_fields"] = dict(state.get("typed_fields", {}))
    state.update(run_id=run_id, branch_id=branch_id, epoch=poll.get("epoch"), source_kind="telemetry")
    if source_scope is not None:
        state["action_source_scope"] = source_scope
    else:
        state.pop("action_source_scope", None)
    state.setdefault("fields", {})
    state.setdefault("identity_verified", False)
    state["log_generation"] = generation
    state["runtime_verified"] = False
    if yu_frames is not None:
        state['yu_frames'] = yu_frames
    submitted_at = utc(binding["submitted_at_utc"]) if binding else None
    request_id = binding.get("request_id") if binding else None
    action = binding.get("action") if binding else None
    bound = bool(binding and binding.get("observation_id") and generation
                 and type(request_id) is int and request_id > 0
                 and type(action) is int and action in (0, 1, 2, 3, 4)
                 and type(poll.get("epoch")) is int and 0 < poll["epoch"] < 2**31
                 and submitted_at and submitted_at <= now)

    def conflict(record, reason, *, scope="stream"):
        # Request-local calls occur only after source, wire identity and time validation.
        # Merely observing a foreign line while a request is bound does not assign ownership.
        fields = (record.get("telemetry") or {}).get("fields", {})
        identity = {"epoch": _integer(fields.get("epoch")), "request_id": _integer(fields.get("req")),
                    "log_generation": generation} if scope == "request" else None
        conflicts.append({"source": record.get("source"), "byte_offset": record.get("byte_offset"),
                          "reason": reason, "scope": scope, "binding": binding, "request_identity": identity})

    for record in poll["records"]:
        event = record.get("telemetry")
        if not event and not (record.get("encoding_error") and record.get("source") == "debug"):
            continue
        if record.get("source") != "debug" or record.get("generation", generation) != generation or not generation:
            conflict(record, "source_or_generation_mismatch", scope="stream")
            continue
        if (record.get("encoding_error") or not event or "parse_error" in event or "kind" not in event
                or event != _telemetry(record["raw"])):
            conflict(record, "malformed_telemetry", scope="stream")
            continue
        fields = event["fields"]
        kind = event["kind"]
        from runtime_debug import KINDS as DEBUG_KINDS
        from runtime_event import KINDS as EVENT_KINDS
        if kind in KINDS or kind in DEBUG_KINDS or kind in EVENT_KINDS or kind in {'monitor_state', 'gui_result', 'native_guard', 'checkpoint', 'load_item', 'load_witness'}:
            continue  # Dedicated frame/GUI consumers validate these; they never qualify an actor.
        if fields.get("v") != "1":
            conflict(record, "invalid_wire_version", scope="stream")
            continue
        if (kind == "hb" and set(fields) == {"v", "epoch", "seq", "req_last"}
                and _integer(fields.get("epoch")) == _integer(fields.get("req_last")) == 0
                and _integer(fields.get("seq")) is not None and _integer(fields["seq"]) >= 0):
            continue  # Pre-bind idle pulse: neither request identity nor a live sample.
        if poll.get("epoch") is None or _integer(fields.get("epoch")) != poll["epoch"]:
            conflict(record, "epoch_mismatch")
            continue
        observed_at, file_mtime = utc(record.get("observed_at_utc")), utc(record.get("file_mtime_utc"))
        if not (observed_at and file_mtime and file_mtime <= observed_at <= now):
            conflict(record, "invalid_record_time")
            continue
        if kind == "hb":
            if any(_integer(fields.get(k)) is None or _integer(fields[k]) < 0 for k in ("seq", "req_last")):
                conflict(record, "malformed_heartbeat", scope="stream")
                continue
            if not capture_eligible:
                continue
            state["identity_verified"] = True
            state["last_heartbeat_at_utc"] = record["observed_at_utc"]
            state["last_heartbeat_file_mtime_utc"] = record["file_mtime_utc"]
            state["heartbeat_seq"] = fields.get("seq")
            state["last_consumed_req"] = fields.get("req_last")
            accepted_records.append(record)
            continue
        if not bound or _integer(fields.get("req")) != request_id:
            conflict(record, "request_binding_mismatch")
            continue
        if file_mtime < submitted_at:
            conflict(record, "record_predates_submission")
            continue
        if kind not in {"ack", "state", "complete", "reject"}:
            conflict(record, "unknown_telemetry_kind", scope="stream")
            continue
        if kind in {"ack", "complete", "reject"} and _integer(fields.get("action")) != action:
            conflict(record, "action_mismatch")
            continue
        if kind in {"ack", "complete", "reject"} and not matches_request_event(wire_binding, {"kind": kind, **fields}):
            conflict(record, "request_event_mismatch")
            continue
        if not capture_eligible:
            continue
        if kind in {"complete", "reject"}:
            phase = "rejected" if kind == "reject" else "complete"
            if action == 4 and (state.get("terminal_phase") == "unknown" or
                    kind == "reject" and mod_test_rejection_phase({"kind": kind, **fields}) == "unknown"):
                phase = "unknown"
            state["terminal_verified"] = phase != "unknown"
            state["terminal_request_id"] = request_id
            state["terminal_observed_at_utc"] = record["observed_at_utc"]
            state["terminal_phase"] = phase
        if kind in {"ack", "complete", "reject"}:
            accepted_records.append(record)
        if kind == "reject":
            conflict(record, "request_rejected", scope="request")
            negative_terminals.append({"binding": binding, "reason": fields["reason"],
                                       "source": "debug", "log_generation": generation,
                                       "byte_offset": record["byte_offset"], "raw": record["raw"],
                                       "observed_at_utc": record["observed_at_utc"],
                                       "file_mtime_utc": record["file_mtime_utc"]})
            continue
        state["identity_verified"] = True
        if kind == "state":
            state["state_observed_at_utc"] = record["observed_at_utc"]
            state["state_at_utc"] = None  # The game wire does not supply a trusted UTC sample time.
            state["reported_sampled_at_utc"] = fields.get("sampled_at_utc")
            state["state_request_id"] = _integer(fields.get("req"))
            state["state_byte_offset"] = record["byte_offset"]
            state["state_source"] = record["source"]
            state["state_generation"] = generation
            state["state_file_mtime_utc"] = record["file_mtime_utc"]
            state["state_line"] = record["raw"]
            state["fields"] = {k: v for k, v in fields.items() if k not in {"v", "epoch", "req", "seq", "sampled_at_utc"}}
            state["typed_fields"], state["conversion_errors"], state["missing_reasons"] = _typed_state(state["fields"])
            player, root = state["typed_fields"].get("player_character"), state["typed_fields"].get("root_character")
            if player and root and player != root:
                conflict(record, "player_root_mismatch", scope="request")
        elif kind == "complete":
            state["complete_request_id"] = _integer(fields.get("req"))
            state["complete_byte_offset"] = record["byte_offset"]
            state["complete_source"] = record["source"]
            state["complete_generation"] = generation
            state["complete_action"] = action
            state["complete_status"] = fields["status"]
            state["complete_observed_at_utc"] = record["observed_at_utc"]
            state["complete_file_mtime_utc"] = record["file_mtime_utc"]
    state["identity_conflicts"] = conflicts
    terminal_blocked = bool(state["evidence_blocked"] or poll.get("truncated") or not poll["live_eligible"]
                            or any(item.get("scope") != "request" for item in conflicts))
    state["transport_records"] = [] if terminal_blocked else deepcopy(accepted_records)
    if action == 4 and state.get("terminal_phase") == "unknown":
        # Uncertainty anywhere in this batch wins over another definitive-looking line.
        state["transport_records"] = [record for record in state["transport_records"]
            if record["telemetry"]["kind"] == "reject"
            and mod_test_rejection_phase(record["telemetry"]["fields"]) == "unknown"]
    state["gap"] = bool(poll["gap"])
    state["sampled_interval_utc"] = None
    state["freshness_basis"] = "unverified"
    if bound:
        observed_at, file_mtime = utc(state.get("state_observed_at_utc")), utc(state.get("state_file_mtime_utc"))
        complete_at, complete_mtime = utc(state.get("complete_observed_at_utc")), utc(state.get("complete_file_mtime_utc"))
        ordered = bool(observed_at and file_mtime and complete_at and complete_mtime
                       and submitted_at <= file_mtime <= observed_at <= complete_at <= now
                       and file_mtime <= complete_mtime <= complete_at)
        if (action == 0 and state.get("complete_action") == 0 and state.get("complete_status") == "probe" and ordered
                and state.get("state_request_id") == request_id
                and state.get("complete_request_id") == request_id
                and state.get("state_source") == state.get("complete_source") == "debug"
                and state.get("state_generation") == state.get("complete_generation") == generation
                and state.get("state_byte_offset", -1) < state.get("complete_byte_offset", -1)
                and not state["evidence_blocked"] and not poll.get("truncated") and poll["live_eligible"]):
            state["sampled_interval_utc"] = {"after": binding["submitted_at_utc"], "before": state["state_observed_at_utc"]}
            state["freshness_basis"] = "same_request_state_before_complete"
    age = (now - submitted_at).total_seconds() if state["sampled_interval_utc"] else None
    state["age_seconds"] = age
    state["stale"] = age is None or not 0 <= age <= max_age_seconds or state["evidence_blocked"]
    heartbeat_time = utc(state.get("last_heartbeat_file_mtime_utc"))
    heartbeat_age = (now - heartbeat_time).total_seconds() if heartbeat_time else None
    eligible = bool(poll["live_eligible"] and not poll.get("truncated") and not state["evidence_blocked"] and not conflicts)
    state["transport_alive"] = bool(eligible and state["identity_verified"] and heartbeat_age is not None and 0 <= heartbeat_age <= max_age_seconds)
    state["live_available"] = bool(eligible and not state["stale"])
    state["identity_basis"] = "external_run_branch+log_generation+epoch" if state["identity_verified"] else "unverified"
    player = state["typed_fields"].get("player_character")
    root = state["typed_fields"].get("root_character")
    same_character = player["id"] == root["id"] if player and root else None
    if same_character is False and not any(item.get("reason") == "player_root_mismatch" for item in conflicts):
        conflicts.append({"source": "debug", "byte_offset": state.get("state_byte_offset"), "reason": "player_root_mismatch", "binding": binding})
        state["transport_alive"] = False
        state["live_available"] = False
    state["identity_probe"] = {
        "run_id": run_id, "branch_id": branch_id, "epoch": poll.get("epoch"),
        "observation_id": request_binding.get("observation_id") if request_binding else None,
        "request_id": state.get("state_request_id"), "log_generation": generation,
        "source": state.get("state_source"), "byte_offset": state.get("state_byte_offset"),
        "player": player, "root": root, "same_character": same_character,
        "sampled_interval_utc": state["sampled_interval_utc"], "runtime_verified": False,
        "root_basis": "bridge_entry_this_alias_not_event_root",
    }
    state['scope_semantics'] = {'root_character': 'bridge_entry_this_alias',
                                'event_root': 'NOT_CAPTURED_BY_BASIC_STATE'}
    state['age_seconds_basis'] = 'request_submission_upper_bound'
    state["coverage"] = {"observed_fields": sorted(state["fields"]),
                         "typed_character": bool(player and state["sampled_interval_utc"]),
                         "runtime_verified": False}
    return state


def query_observed_fields(observation: dict, fields: list[str], *, allowed_fields: set[str], live_required: bool = True) -> dict:
    """Report unsupported versus absent fields; never substitute a save."""
    supported = sorted(set(fields) & allowed_fields & SUPPORTED_FIELDS)
    unsupported = sorted(set(fields) - set(supported))
    raw = observation.get("fields", {})
    typed = observation.get("typed_fields", {})
    legacy = {"gold", "prestige"}
    missing = [name for name in supported if name not in (raw if name in legacy else typed)]
    unavailable = live_required and not observation.get("live_available", False)
    return {
        "run_id": observation["run_id"],
        "branch_id": observation["branch_id"],
        "source_kind": observation["source_kind"],
        "sampled_at_utc": observation.get("state_at_utc"),
        "sampled_interval_utc": observation.get("sampled_interval_utc"),
        "age_seconds": observation.get("age_seconds"),
        "age_seconds_basis": observation.get("age_seconds_basis"),
        "scope_semantics": deepcopy(observation.get("scope_semantics", {})),
        "stale": observation.get("stale", True),
        "values": {} if unavailable else {name: (raw if name in legacy else typed)[name] for name in supported if name not in missing},
        "typed_values": {} if unavailable else {name: typed[name] for name in supported if name in typed},
        "raw_values": {name: raw[name] for name in supported if name in raw},
        "conversion_errors": {name: observation.get("conversion_errors", {})[name] for name in supported if name in observation.get("conversion_errors", {})},
        "missing_reasons": {name: observation.get("missing_reasons", {})[name] for name in supported if name in observation.get("missing_reasons", {})},
        "runtime_verified": False,
        "state_line": observation.get("state_line"),
        "unsupported_fields": unsupported,
        "missing_fields": missing,
        "errors": ["LIVE_SOURCE_UNAVAILABLE"] if unavailable else [],
    }


def transport_records(poll: dict) -> list[dict]:
    """Queue original provenance, including bad records; T1 must fold before release."""
    action_poll_scope(poll)
    if poll["gap"] or poll["next_cursor"].get("historical") or poll.get("epoch") is None:
        raise ValueError("transport requires a fresh epoch-bound log generation")
    generation = poll["next_cursor"]["sources"].get("debug", {}).get("generation")
    return [deepcopy(record) | {"generation": record.get("generation", generation)}
            for record in poll["records"] if record.get("telemetry") or record.get("encoding_error")]
