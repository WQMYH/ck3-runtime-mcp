"""One approved static Mod dispatcher and its request payload representation."""
from copy import deepcopy
from decimal import Decimal, InvalidOperation
import json
import re
from itertools import product

from mod_test_catalog import bind_arguments, load_catalog

YU_FIELD_TYPES = {
    'yu_test_entered': 'integer', 'yu_test_returned': 'integer', 'yu_audit_seen': 'integer',
    'yu_initialized_titles': 'integer', 'yu_initial_holders': 'integer',
    'yu_family_holders': 'integer', 'yu_dynast_holders': 'integer', 'yu_house_heads': 'integer',
    'yu_jade_holders': 'integer', 'yu_office_links': 'integer', 'yu_city_links': 'integer',
    'yu_central_links': 'integer', 'yu_empress_identity': 'boolean', 'yu_ming_identity': 'boolean',
    'yu_recommended_registered': 'integer',
    'yu_schedule_entered': 'integer', 'yu_schedule_returned': 'integer',
}
PFA1_DISPATCH_ID = 3
PFA1_TEST_ID = 'pfa1.local-review.initialize'
PFA1_EFFECT = 'pfa1_runtime_open_local_review_effect'
PFA1_FIELD_TYPES = {
    'pfa1_entry_eligible': 'boolean',
    'pfa1_county_present': 'boolean',
    'pfa1_county_id': 'identifier',
    'pfa1_holder_id': 'integer',
    'pfa1_phase_present': 'boolean',
    'pfa1_phase': 'integer',
    'pfa1_generation_present': 'boolean',
    'pfa1_generation': 'integer',
    'pfa1_county_control': 'number',
    'pfa1_witness_present': 'boolean',
    'pfa1_preconditions_ok': 'boolean',
    'pfa1_start_invoked': 'boolean',
    'pfa1_prepare_seen': 'boolean',
    'pfa1_before_epoch': 'integer',
    'pfa1_before_request': 'integer',
    'pfa1_execute_epoch': 'integer',
    'pfa1_execute_request': 'integer',
    'pfa1_execute_actor_id': 'integer',
    'pfa1_prepared_county_id': 'identifier',
    'pfa1_prepared_holder_id': 'integer',
    'pfa1_prepared_phase': 'integer',
    'pfa1_prepared_generation': 'integer',
    'pfa1_prepared_control': 'number',
}
PFA1_CASE_FIELD_TYPES = {
    'pfa1_active_count': 'integer', 'pfa1_active_present': 'boolean',
    'pfa1_actual_present': 'boolean', 'pfa1_actual': 'integer',
    'pfa1_reported_present': 'boolean', 'pfa1_reported': 'integer',
    'pfa1_judgment_present': 'boolean', 'pfa1_judgment': 'integer',
    'pfa1_court_id': 'integer', 'pfa1_court_is_actor': 'boolean',
    'pfa1_deferred': 'boolean', 'pfa1_defer_wait': 'boolean',
    'pfa1_report_witness_present': 'boolean', 'pfa1_report_event': 'integer',
    'pfa1_report_option': 'integer', 'pfa1_report_root_id': 'integer', 'pfa1_report_generation': 'integer',
    'pfa1_court_witness_present': 'boolean', 'pfa1_court_event': 'integer',
    'pfa1_court_option': 'integer', 'pfa1_court_root_id': 'integer', 'pfa1_court_generation': 'integer',
}
PFA1_MODEL_TEST_ID = 'pfa1.local-report.qualify-model'
PFA1_NATIVE_REPORT_TEST_ID = 'pfa1.local-report.select-candid'
PFA1_NATIVE_FIELD_TYPES = {
    'pfa1_native_probe':'boolean','pfa1_native_epoch':'integer','pfa1_native_request':'integer',
    'pfa1_native_root_id':'integer','pfa1_native_generation':'integer','pfa1_native_nonce':'integer',
    'pfa1_native_windows':'integer','pfa1_native_seen':'integer','pfa1_native_matches':'integer',
    'pfa1_native_option_index':'integer','pfa1_native_valid':'boolean',
    'pfa1_native_select_epoch':'integer','pfa1_native_select_request':'integer',
    'pfa1_native_select_before_epoch':'integer','pfa1_native_select_before_request':'integer',
    'pfa1_native_issued':'boolean','pfa1_native_body_claim':'boolean','pfa1_native_body_returned':'boolean',
}
PFA1_MODEL_FIELD_TYPES = {
    'pfa1_event_nonce_present': 'boolean', 'pfa1_event_nonce': 'integer',
    'pfa1_model_armed': 'boolean', 'pfa1_model_epoch': 'integer', 'pfa1_model_request': 'integer',
    'pfa1_model_before_epoch': 'integer', 'pfa1_model_before_request': 'integer',
    'pfa1_model_generation': 'integer', 'pfa1_model_nonce': 'integer',
    'pfa1_model_root_id': 'integer', 'pfa1_model_event': 'integer',
    'pfa1_model_three': 'boolean', 'pfa1_model_valid_seen': 'boolean',
}
PFA1_FIXTURE_FIELD_TYPES = {
    'pfa1_seed_present': 'boolean', 'pfa1_seed_geographic': 'boolean',
    'pfa1_seed_id': 'identifier', 'pfa1_seed_holder_id': 'integer', 'pfa1_seed_control': 'number',
    'pfa1_eligible_count': 'integer', 'pfa1_dirty_count': 'integer',
    'pfa1_fixture_claimed': 'boolean', 'pfa1_fixture_applied': 'boolean',
    'pfa1_fixture_epoch': 'integer', 'pfa1_fixture_request': 'integer',
    'pfa1_fixture_before_epoch': 'integer', 'pfa1_fixture_before_request': 'integer',
    'pfa1_fixture_actor_id': 'integer',
}


def is_pfa1_fixture(payload):
    definition = payload.get('definition', {})
    return (payload.get('dispatch_id') == PFA1_DISPATCH_ID
            and definition.get('id') == 'pfa1.fixture.prepare' and definition.get('entry_code') == 2
            and definition.get('effect') == 'ck3rt_fixture_pfa1_prepare' and definition.get('parameters') == {}
            and payload.get('arguments') == {})


def is_pfa1_model(payload):
    definition = payload.get('definition', {})
    return (payload.get('dispatch_id') == PFA1_DISPATCH_ID
            and definition.get('id') == PFA1_MODEL_TEST_ID and definition.get('entry_code') == 3
            and definition.get('effect') == 'pfa1_runtime_qualify_local_report_effect'
            and definition.get('parameters') == {} and payload.get('arguments') == {})


def is_pfa1_entry(payload):
    definition = payload.get('definition', {})
    return (payload.get('dispatch_id') == PFA1_DISPATCH_ID
            and definition.get('id') == PFA1_TEST_ID and definition.get('entry_code') == 1
            and definition.get('effect') == PFA1_EFFECT and definition.get('parameters') == {}
            and payload.get('arguments') == {})


def is_pfa1_native_report(payload):
    definition=payload.get('definition',{})
    return (payload.get('dispatch_id')==PFA1_DISPATCH_ID
        and definition.get('id')==PFA1_NATIVE_REPORT_TEST_ID and definition.get('entry_code')==4
        and definition.get('effect')=='pfa1_runtime_select_candid_report_effect'
        and definition.get('parameters')=={} and payload.get('arguments')=={})



from runtime_debug import FIELDS as RUNTIME_DEBUG_FIELDS
from runtime_event import FIELDS as RUNTIME_EVENT_FIELDS

SUPPORTED_TEST_FIELDS = RUNTIME_DEBUG_FIELDS | RUNTIME_EVENT_FIELDS | frozenset({'prestige', 'invite_knights_decision_active',
    'number_of_invite_knights_countdown', 'game_date', 'paused'}) | frozenset(YU_FIELD_TYPES) | frozenset(PFA1_FIELD_TYPES) | frozenset(PFA1_FIXTURE_FIELD_TYPES) | frozenset(PFA1_CASE_FIELD_TYPES) | frozenset(PFA1_MODEL_FIELD_TYPES) | frozenset(PFA1_NATIVE_FIELD_TYPES)


def validate_payload(payload):
    if (type(payload) is not dict or set(payload) != {'dispatch_id', 'catalog_sha256', 'definition', 'arguments'}
            or type(payload['dispatch_id']) is not int or not 0 < payload['dispatch_id'] < 2**31
            or type(payload['catalog_sha256']) is not str
            or not re.fullmatch('[a-f0-9]{64}', payload['catalog_sha256'])):
        raise ValueError('Mod test needs its prepared dispatch/catalog binding')
    catalog = load_catalog(json.dumps({'version': 1, 'tests': [payload['definition']]}),
                           supported_fields=set(SUPPORTED_TEST_FIELDS))
    definition = next(iter(catalog.values()))
    bound = bind_arguments(definition, payload['arguments'])
    return {**deepcopy(payload), 'definition': definition, 'arguments': bound['values']}


def wire_fields(payload):
    payload = validate_payload(payload)
    definition = payload['definition']
    bound = bind_arguments(definition, payload['arguments'])
    fields = {'dispatch': str(payload['dispatch_id']), 'test': str(definition['entry_code'])}
    for name in sorted(definition['parameters']):
        value = bound['values'][name]
        fields['p_' + name] = str(int(value)) if type(value) is bool else bound['literals'][name]
    return fields


def matches_payload(payload, event):
    try:
        fields = wire_fields(payload)
        if event.get('effect') != payload['definition']['effect']:
            return False
        if {key for key in event if key.startswith('p_')} != {key for key in fields if key.startswith('p_')}:
            return False
        return all(Decimal(event[key]).is_finite() and Decimal(event[key]) == Decimal(value)
                   for key, value in fields.items())
    except (ValueError, KeyError, TypeError, InvalidOperation):
        return False


PFA1_CONTEXT_FIELDS = {
    'ctx_v': (1, 1), 'ctx_epoch': (1, 2**31 - 1), 'ctx_request': (1, 2**31 - 1),
    'ctx_this_id': (1, 2**32 - 1), 'ctx_root_id': (1, 2**32 - 1),
    'ctx_gui_entry_present': (0, 1), 'ctx_gui_entry_id': (1, 2**32 - 1),
    'ctx_top_liege_present': (0, 1), 'ctx_top_liege_id': (1, 2**32 - 1),
    'ctx_actor_celestial': (0, 1), 'ctx_top_liege_celestial': (0, 1),
    'ctx_actor_government': (0, 2), 'ctx_top_liege_government': (0, 2),
    'ctx_tgp': (0, 1), 'ctx_fixture_passed': (0, 1), 'ctx_prior_claim': (0, 1),
}


def render_dispatch(catalog, dispatch_id, *, with_pfa1_context=False):
    """Offline preparation only; returns static source and wire localization keys."""
    if type(dispatch_id) is not int or not 0 < dispatch_id < 2**31:
        raise ValueError('dispatch_id must be a positive int32 preparation identity')
    catalog = load_catalog(json.dumps({'version': 1, 'tests': list(catalog.values())}),
                           supported_fields=set(SUPPORTED_TEST_FIELDS))
    prepare = ['ck3rt_mod_test_prepare_effect = {',
        '    set_variable = { name = ck3rt_mod_valid value = 0 }',
        '    set_variable = { name = ck3rt_mod_error value = 11 }',
        '    set_variable = { name = ck3rt_mod_req_dispatch value = 0 }',
        '    set_variable = { name = ck3rt_mod_req_test value = 0 }',
        '    if = { limit = { exists = global_var:ck3rt_wire_dispatch exists = global_var:ck3rt_wire_test }',
        '        set_variable = { name = ck3rt_mod_req_dispatch value = global_var:ck3rt_wire_dispatch }',
        '        set_variable = { name = ck3rt_mod_req_test value = global_var:ck3rt_wire_test }',
        '        set_global_variable = { name = ck3rt_diag_enter_dispatch value = global_var:ck3rt_wire_dispatch }',
        '        set_global_variable = { name = ck3rt_diag_enter_test value = global_var:ck3rt_wire_test }',
        f'        if = {{ limit = {{ var:ck3rt_mod_req_dispatch = {dispatch_id} }}',
        '            set_variable = { name = ck3rt_mod_error value = 10 }', '        }']
    same = ['ck3rt_mod_test_same_payload_effect = {',
        '    set_variable = { name = ck3rt_mod_same value = 0 }']
    execute = ['ck3rt_mod_test_execute_effect = {',
        '    set_variable = { name = ck3rt_mod_last_dispatch value = var:ck3rt_mod_req_dispatch }',
        '    set_variable = { name = ck3rt_mod_last_test value = var:ck3rt_mod_req_test }',
        '    set_variable = { name = ck3rt_last_result value = 8 }',
        '    set_variable = { name = ck3rt_mod_returned value = 0 }']
    emit = ['ck3rt_mod_test_emit_terminal_effect = {']
    localization = {}
    for test in catalog.values():
        from yu_succession import is_death_entry
        death_closed = is_death_entry({'dispatch_id': dispatch_id, 'definition': test})
        code, parameters = test['entry_code'], test['parameters']
        payload = {'dispatch_id': dispatch_id, 'definition': test, 'arguments': {}}
        context_entry = with_pfa1_context and any(check(payload) for check in
            (is_pfa1_fixture, is_pfa1_entry, is_pfa1_model, is_pfa1_native_report))
        ready = [f'var:ck3rt_mod_req_dispatch = {dispatch_id}', f'var:ck3rt_mod_req_test = {code}']
        equal = ['var:ck3rt_mod_req_dispatch = var:ck3rt_mod_last_dispatch',
                 f'var:ck3rt_mod_req_test = {code}', 'var:ck3rt_mod_req_test = var:ck3rt_mod_last_test']
        copies, saved, arguments = [], [], []
        prepare += [f'        if = {{ limit = {{ var:ck3rt_mod_req_test = {code} }}',
                    f'            if = {{ limit = {{ var:ck3rt_mod_req_dispatch = {dispatch_id} }}',
                    f'                set_variable = {{ name = ck3rt_mod_error value = {15 if death_closed else 12} }}', '            }']
        if death_closed:
            ready += ['exists = global_var:ck3rt_wire_checkpoint_save',
                      'exists = global_var:ck3rt_wire_checkpoint_load',
                      'exists = global_var:ck3rt_wire_checkpoint_request',
                      'exists = global_var:ck3rt_checkpoint_epoch',
                      'exists = global_var:ck3rt_checkpoint_req',
                      'exists = global_var:ck3rt_checkpoint_marker',
                      'global_var:ck3rt_checkpoint_epoch = global_var:ck3rt_wire_epoch',
                      'global_var:ck3rt_checkpoint_req = global_var:ck3rt_wire_checkpoint_save',
                      'global_var:ck3rt_checkpoint_marker = 1',
                      'global_var:ck3rt_wire_checkpoint_load > global_var:ck3rt_wire_checkpoint_save',
                      'global_var:ck3rt_wire_checkpoint_load < global_var:ck3rt_wire_id',
                      'global_var:ck3rt_wire_checkpoint_request = global_var:ck3rt_wire_id']
        for name, declaration in parameters.items():
            wire, current, last = 'ck3rt_wire_p_' + name, 'ck3rt_mod_req_p_' + name, 'ck3rt_mod_last_p_' + name
            prepare += [f'        set_variable = {{ name = {current} value = 0 }}',
                f'        if = {{ limit = {{ var:ck3rt_mod_req_test = {code} exists = global_var:{wire} }}',
                f'            set_variable = {{ name = {current} value = global_var:{wire} }}',
                f'            set_global_variable = {{ name = ck3rt_diag_enter_p_{name} value = global_var:{wire} }}', '        }']
            ready.append('exists = global_var:' + wire)
            if declaration['type'] == 'boolean':
                ready.append(f'OR = {{ var:{current} = 0 var:{current} = 1 }}')
            else:
                low, high = declaration['min'], declaration['max']
                ready += [f'var:{current} >= {format(Decimal(str(low)), "f")}',
                          f'var:{current} <= {format(Decimal(str(high)), "f")}']
            equal.append(f'var:{current} = var:{last}')
            saved.append(f'        set_variable = {{ name = {last} value = var:{current} }}')
            arguments.append(f'{name} = var:{current}')
        prepare += ['        if = { limit = { ' + ' '.join(ready) + ' }',
                    '            set_variable = { name = ck3rt_mod_valid value = 1 }',
                    '            set_variable = { name = ck3rt_mod_error value = 0 }', '        }', '        }']
        same += ['    if = { limit = { ' + ' '.join(equal) + ' }',
                 '        set_variable = { name = ck3rt_mod_same value = 1 }', '    }']
        execute += [f'    if = {{ limit = {{ var:ck3rt_mod_req_test = {code} }}', *saved,
            '        if = { limit = { var:ck3rt_actor_valid = 1 var:ck3rt_mod_valid = 1 }']
        if context_entry:
            execute.append('            pfa1_runtime_capture_context_effect = yes')
        booleans = [name for name, declaration in parameters.items() if declaration['type'] == 'boolean']
        for values in product((False, True), repeat=len(booleans)):
            choices = dict(zip(booleans, values))
            terms = [f'{name} = {"yes" if choices[name] else "no"}' if name in choices else
                     f'{name} = var:ck3rt_mod_req_p_{name}' for name in parameters]
            call = test['effect'] + (' = { ' + ' '.join(terms) + ' }' if terms else ' = yes')
            if choices:
                condition = ' '.join(f'var:ck3rt_mod_req_p_{name} = {int(value)}' for name, value in choices.items())
                execute.append('            if = { limit = { ' + condition + ' } ' + call + ' }')
            else:
                execute.append('            ' + call)
        execute += [
            '            if = { limit = { var:ck3rt_mod_returned = 1 }',
            '                set_variable = { name = ck3rt_last_result value = 7 }', '            }',
            '            else = { set_variable = { name = ck3rt_mod_error value = 14 } }', '        }',
            '        else_if = { limit = { var:ck3rt_actor_valid = 0 }',
            '            set_variable = { name = ck3rt_mod_error value = 13 }', '        }', '    }']
        head = ('ck3rt> v=1 kind={kind} epoch=[GetPlayer.MakeScope.Var(\'ck3rt_bound_epoch\').GetValue] '
            'req=[GetPlayer.MakeScope.Var(\'ck3rt_last_req\').GetValue] action=4 '
            'actor_hi=[GetPlayer.MakeScope.Var(\'ck3rt_last_actor_hi\').GetValue] '
            'actor_lo=[GetPlayer.MakeScope.Var(\'ck3rt_last_actor_lo\').GetValue] '
            'dispatch=[GetPlayer.MakeScope.Var(\'ck3rt_mod_last_dispatch\').GetValue] '
            f'test={code} effect={test["effect"]}')
        tail = ''.join(f' p_{name}=[GetPlayer.MakeScope.Var(\'ck3rt_mod_last_p_{name}\').GetValue]' for name in parameters)
        good, bad = f'ck3rt_mod_complete_{code}_line', f'ck3rt_mod_reject_{code}_line'
        unconfirmed = f'ck3rt_mod_unconfirmed_{code}_line'
        localization[good] = head.format(kind='complete') + ' status=mod_test_invoked entry_invoked=1' + tail
        if context_entry:
            for field in PFA1_CONTEXT_FIELDS:
                name = field.removeprefix('ctx_')
                getter = ("[GetGlobalVariable('ck3rt_context_" + name.removesuffix('_id') + "').Char.GetID]"
                          if name.endswith('_id') else
                          "[GetGlobalVariable('ck3rt_context_" + name + "').GetValue]")
                localization[good] += ' ' + field + '=' + ('1' if field == 'ctx_v' else getter)
        localization[bad] = head.format(kind='reject') + (' reason=mod_test_refused entry_invoked=0 '
            'failure_code=[GetPlayer.MakeScope.Var(\'ck3rt_mod_last_error\').GetValue]') + tail
        localization[unconfirmed] = head.format(kind='reject') + (
            ' reason=mod_test_return_unconfirmed entry_invoked=1 failure_code=14') + tail
        emit += [f'    if = {{ limit = {{ var:ck3rt_mod_last_test = {code} }}',
            '        if = { limit = { var:ck3rt_last_result = 7 }', f'            debug_log = "{good}"',
            '        }', '        else_if = { limit = { var:ck3rt_mod_last_error = 14 }',
            f'            debug_log = "{unconfirmed}"',
            '        }', f'        else = {{ debug_log = "{bad}" }}', '    }']
    prepare += ['    }', '}']
    same.append('}')
    execute += ['    set_variable = { name = ck3rt_mod_last_error value = var:ck3rt_mod_error }',
                '    set_variable = { name = ck3rt_terminal value = 1 }',
                '    ck3rt_mod_test_emit_terminal_effect = yes', '}']
    known = ' '.join(f'var:ck3rt_mod_last_test = {test["entry_code"]}' for test in catalog.values())
    emit += ['    if = { limit = { NOT = { OR = { ' + known + ' } } }',
             '        debug_log = "ck3rt_mod_unknown_line"', '    }', '}']
    localization['ck3rt_mod_unknown_line'] = (
        'ck3rt> v=1 kind=reject epoch=[GetPlayer.MakeScope.Var(\'ck3rt_bound_epoch\').GetValue] '
        'req=[GetPlayer.MakeScope.Var(\'ck3rt_last_req\').GetValue] action=4 '
        'actor_hi=[GetPlayer.MakeScope.Var(\'ck3rt_last_actor_hi\').GetValue] '
        'actor_lo=[GetPlayer.MakeScope.Var(\'ck3rt_last_actor_lo\').GetValue] '
        'dispatch=[GetPlayer.MakeScope.Var(\'ck3rt_mod_last_dispatch\').GetValue] '
        'test=[GetPlayer.MakeScope.Var(\'ck3rt_mod_last_test\').GetValue] reason=unknown_mod_test')
    return {'effects': '\n'.join(prepare + [''] + same + [''] + execute + [''] + emit) + '\n',
            'localization': localization}
