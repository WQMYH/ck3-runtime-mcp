"""One prospective pfa1-compatible material, using the existing fixed dispatcher."""
from pathlib import Path
import re

from mod_test_catalog import load_catalog
from mod_test_dispatch import PFA1_DISPATCH_ID, SUPPORTED_TEST_FIELDS, PFA1_CASE_FIELD_TYPES, PFA1_MODEL_FIELD_TYPES, PFA1_NATIVE_FIELD_TYPES, PFA1_NATIVE_REPORT_TEST_ID, render_dispatch


def render_runtime_material(repository=None, *, passive_epoch=None):
    """Return the independent core bundle; preparation/deployment belongs to its caller."""
    from runtime_material import render_runtime_material as render
    return render(repository) if passive_epoch is None else render(repository, passive_epoch=passive_epoch)


def render_pfa1_material(repository=None, *, exit_carrier='mouse-button-v2'):
    """Return bytes only: never allocate a profile, deploy, or rewrite general/Yu material."""
    repository = Path(repository) if repository is not None else Path(__file__).resolve().parents[2]
    if exit_carrier not in {'mouse-button-v1', 'mouse-button-v2'}:
        raise ValueError('unknown pfa1 material carrier; no inferred migration')
    source = repository / 'mods/ck3rt_runtime'
    catalog_bytes = (repository / 'mods/political-feedback-a1/runtime/mod_tests.json').read_bytes()
    import json
    normal = json.loads(catalog_bytes)
    setup = json.loads((repository / 'tools/ck3-runtime-mcp/fixtures/pfa1_vanilla_1178/mod_tests.json').read_bytes())
    catalog_bytes = (json.dumps({'version': 1, 'tests': normal['tests'] + setup['tests']}, indent=2) + '\n').encode('utf-8')
    catalog = load_catalog(catalog_bytes, supported_fields=set(SUPPORTED_TEST_FIELDS))
    rendered = render_dispatch(catalog, PFA1_DISPATCH_ID,
                               with_pfa1_context=exit_carrier == 'mouse-button-v2')
    result = {}
    for relative in ('common/scripted_effects/ck3rt_actions.txt',
                     'common/scripted_effects/ck3rt_transport.txt',
                     'common/on_action/ck3rt_startup_witness.txt',
                     'common/scripted_guis/ck3rt_transport_gui.txt', 'gui/hud.gui', 'gui/console.gui'):
        result[relative] = (source / relative).read_bytes()
    entered_key = 'ck3rt_pfa1_entered_line'
    entrance_key = 'ck3rt_pfa1_consumer_entrance_line'
    if exit_carrier == 'mouse-button-v2':
        path = 'common/scripted_guis/ck3rt_transport_gui.txt'
        gui = result[path].decode('utf-8')
        # The literal prefix binds insertion to the actual consumer's first guarded capture.
        hook = '''ck3rt_request_consume_gui = {
    scope = character
    is_valid = { exists = root }
    effect = {
        # This scope comes from GUI GetPlayer.MakeScope, never from the run file.
        if = {
            limit = {
                global_var:ck3rt_wire_ready = 1
                exists = global_var:ck3rt_wire_epoch
                exists = global_var:ck3rt_wire_id
                exists = global_var:ck3rt_wire_action
                exists = global_var:ck3rt_wire_actor_hi
                exists = global_var:ck3rt_wire_actor_lo
            }
            # Request-correlated entry evidence, before localization/logging or consumption.
            set_global_variable = { name = ck3rt_diag_enter_epoch value = global_var:ck3rt_wire_epoch }
            set_global_variable = { name = ck3rt_diag_enter_id value = global_var:ck3rt_wire_id }
            set_global_variable = { name = ck3rt_diag_enter_action value = global_var:ck3rt_wire_action }
            set_global_variable = { name = ck3rt_diag_enter_actor_hi value = global_var:ck3rt_wire_actor_hi }
            set_global_variable = { name = ck3rt_diag_enter_actor_lo value = global_var:ck3rt_wire_actor_lo }
            set_global_variable = { name = ck3rt_diag_root value = this }
'''
        if (not gui.startswith(hook) or gui.count(hook) != 1
                or any(key in gui for key in (entered_key, entrance_key,
                                              'ck3rt_diag_entrance_seen', 'ck3rt_diag_entrance_root'))):
            raise ValueError('pfa1 entry/capture hook changed; no material produced')
        gui = gui.replace(hook, hook + f'            debug_log = "{entered_key}"\n', 1)
        entrance = '''        # Diagnostic invocation only: once per fresh world, never wire/admission state.
        if = {
            limit = { NOT = { exists = global_var:ck3rt_diag_entrance_seen } }
            set_global_variable = { name = ck3rt_diag_entrance_seen value = 1 }
            set_global_variable = { name = ck3rt_diag_entrance_root value = this }
            debug_log = "ck3rt_pfa1_consumer_entrance_line"
        }
'''
        gui = gui.replace('    effect = {\n', '    effect = {\n' + entrance, 1)
        result[path] = gui.encode('utf-8')
        from bootstrap import PFA1_HUD_CONSOLE_FILE
        hud = result['gui/hud.gui'].decode('utf-8')
        hook = '\t\tstate = {\n\t\t\tname = ck3rt_stage\n\t\t\ttrigger_when = "[GetPlayer.IsValid]"\n'
        if hud.count(hook) != 1 or 'ck3rt_console_entry' in hud:
            raise ValueError('normal HUD startup state changed; no diagnostic material produced')
        entry = ('\t\tstate = {\n\t\t\tname = ck3rt_console_entry\n\t\t\ttrigger_when = "[GetPlayer.IsValid]"\n'
                 '\t\t\tduration = 0.01\n\t\t\talpha = 0.9\n'
                 f'\t\t\ton_start = "[ExecuteConsoleCommand(\'run {Path(PFA1_HUD_CONSOLE_FILE).name}\')]"\n'
                 '\t\t\tnext = ck3rt_stage\n\t\t}\n'
                 '\t\tstate = {\n\t\t\tname = ck3rt_stage\n')
        result['gui/hud.gui'] = hud.replace(hook, entry, 1).encode('utf-8')
    # The canonical generic emitter is sufficient; its Yu-enriched counterpart is not copied.
    generic = (repository / 'tools/ck3-runtime-mcp/bridge/observation/common/scripted_effects/ck3rt_observation.txt').read_text(encoding='utf-8-sig')
    old = '    debug_log = "ck3rt_obs_state_line"'
    if generic.count(old) != 1:
        raise ValueError('generic observation hook changed; no material produced')
    generic = generic.replace(old, '    pfa1_runtime_observe_effect = yes\n    pfa1_runtime_emit_state_effect = yes')
    result['common/scripted_effects/ck3rt_observation.txt'] = generic.encode('utf-8')
    result['common/scripted_effects/ck3rt_mod_tests.txt'] = rendered['effects'].encode('utf-8')
    clock_sources = set()
    case_sources = set()
    model_sources = set()
    native_sources = set()
    for language in ('english', 'simp_chinese'):
        path = f'localization/{language}/ck3rt_l_{language}.yml'
        original = (source / path).read_bytes().decode('utf-8-sig').splitlines()
        # Drop only the old compiled Mod terminal keys, then add this exact catalog's keys.
        kept = [line for line in original if not re.match(r'\s+ck3rt_mod_[\w.]+:', line)]
        kept += [f' {key}:0 "{value}"' for key, value in rendered['localization'].items()]
        pfa1 = repository / f'mods/political-feedback-a1/mod/political_feedback_a1/localization/{language}/pfa1_runtime_l_{language}.yml'
        state_rows = [line for line in pfa1.read_text(encoding='utf-8-sig').splitlines()
                      if re.match(r'\s+pfa1_rt_state_[\w]+:',line)]
        getter = "paused=[Select_CString(IsGamePaused,'1','0')]"
        present = [getter in line for line in state_rows]
        if len(state_rows)!=10 or len({line.split(':',1)[0] for line in state_rows})!=10 or (any(present) and not all(present)):
            raise ValueError('PFA1 clock producer branches are missing, duplicated or partial')
        clock_sources.add(all(present))
        emitted_case = [any(field + '=' in line for field in PFA1_CASE_FIELD_TYPES) for line in state_rows]
        if any(emitted_case) and any(len(re.findall(r'\b' + field + '=', line)) != 1
                                     for line in state_rows for field in PFA1_CASE_FIELD_TYPES):
            raise ValueError('PFA1 case producer branches are partial or duplicated')
        case_sources.add(all(emitted_case))
        emitted_model = [any(field + '=' in line for field in PFA1_MODEL_FIELD_TYPES) for line in state_rows]
        if any(emitted_model) and (not all(emitted_model) or any(
                len(re.findall(r'\b' + field + '=', line)) != 1
                for line in state_rows for field in PFA1_MODEL_FIELD_TYPES)):
            raise ValueError('PFA1 event-model producer branches are partial or duplicated')
        model_sources.add(all(emitted_model))
        locale=pfa1.read_text(encoding='utf-8-sig').splitlines()
        native=[line for line in locale if re.match(r'\s+pfa1_rt_native_fields:',line)]
        wrappers=[line for line in locale if re.match(r'\s+pfa1_rt_native_state_[\w]+_line:',line)]
        if native or wrappers:
            if (len(native)!=1 or len(wrappers)!=10
                    or any(len(re.findall(r'\b'+field+'=',native[0]))!=1 for field in PFA1_NATIVE_FIELD_TYPES)
                    or any(line.count('$pfa1_rt_native_fields$')!=1 or line.count('$pfa1_rt_state_')!=1 for line in wrappers)):
                raise ValueError('PFA1 native-option producer group is partial/duplicated')
        native_sources.add(bool(native))
        # Generic clock consumers are present independently of PFA1 observation fields.
        observation = source/f'localization/{language}/ck3rt_obs_l_{language}.yml'
        terminals = [line for line in observation.read_text(encoding='utf-8-sig').splitlines()
                     if re.match(r'\s+ck3rt_gui_result_line:',line)]
        if len(terminals)!=1 or any(re.match(r'\s+ck3rt_gui_result_line:',line) for line in kept):
            raise ValueError('clock terminal localization is missing/duplicated/conflicting')
        kept.append(terminals[0])
        if exit_carrier == 'mouse-button-v2':
            if any(key in line for line in original for key in (entered_key, entrance_key)):
                raise ValueError('pfa1 diagnostic localization already exists; no duplicate producer')
            from transport import _diagnostic_number
            values = ' '.join(f"{field}=[{_diagnostic_number('ck3rt_diag_enter_' + field)}]"
                              for field in ('epoch', 'id', 'action', 'actor_hi', 'actor_lo'))
            kept.append(f' {entered_key}:0 "ck3rt_diag> v=6 stage=entered {values} '
                        "player=[GetPlayer.GetID] root=[GetGlobalVariable('ck3rt_diag_root').Char.GetID]\"")
            kept.append(f' {entrance_key}:0 "ck3rt_diag> v=7 stage=consumer_entrance '
                        "player=[GetPlayer.GetID] root=[GetGlobalVariable('ck3rt_diag_entrance_root').Char.GetID]\"")
        result[path] = ('\ufeff' + '\n'.join(kept) + '\n').encode('utf-8')
    if len(clock_sources)!=1:
        raise ValueError('both PFA1 locale clock producers must use the same declared contract')
    if len(case_sources) != 1:
        raise ValueError('both PFA1 locale case producers must use the same declared contract')
    if len(model_sources) != 1:
        raise ValueError('both PFA1 locale event-model producers must use the same declared contract')
    if len(native_sources)!=1 or PFA1_NATIVE_REPORT_TEST_ID in catalog and native_sources!={True}:
        raise ValueError('both PFA1 locales need the actual native-option producer for its selected entry')
    result['descriptor.mod'] = b'name="CK3 Runtime pfa1 prospective material"\nversion="pfa1-source-1"\n'
    result['mod_tests.json'] = catalog_bytes
    for path, data in result.items():
        if path.endswith(('.txt', '.gui', '.yml')) and any(token in data for token in (b'yu_runtime_', b'title:h_yu_realm', b'yu_player_is_wuye')):
            raise ValueError('unresolved Yu-only material reference: ' + path)
    return result
