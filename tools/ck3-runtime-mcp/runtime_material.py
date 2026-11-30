"""Pure core Runtime material producer, independent of optional business Mods."""
from pathlib import Path
import re

from mod_test_catalog import load_catalog
from mod_test_dispatch import render_dispatch
from runtime_debug import (
    CATALOG_GENERATION, INT32_CATALOG_GENERATION, FIELDS as DEBUG_FIELDS,
    catalog as debug_catalog, render_debug_material,
)
import runtime_event
import runtime_generic_event
import runtime_native_event
import runtime_registered_open
import runtime_stock_event
import monitor_state
import json


RUNTIME_DISPATCH_ID = 1
RUNTIME_MATERIAL_VERSION = 'runtime-core-v7'
MODAL_CLOCK_MATERIAL_VERSION = 'runtime-core-v14'
PREPARED_EVENT_MATERIAL_VERSION = 'runtime-core-v16'
BIG_EVENT_MATERIAL_VERSION = 'runtime-core-v17'
LETTER_EVENT_MATERIAL_VERSION = 'runtime-core-v18'
REGISTERED_MATERIAL_VERSION = 'runtime-core-v8'
REGISTERED_OPEN_MATERIAL_VERSION = 'runtime-core-v10'
HUD_CONSOLE_FILE = 'run/ck3rt_hud_console.txt'
CORE_FIELDS = frozenset({'gold', 'prestige', 'game_date', 'paused',
                        'invite_knights_decision_active', 'number_of_invite_knights_countdown'}) | DEBUG_FIELDS | runtime_event.FIELDS
_LOCALE = re.compile(r'^\s+([A-Za-z_][\w.]*):\d*\s+"(.*)"\s*$')


def _localization(path, language):
    return _localization_content(path.read_bytes(), language)


def _localization_content(raw, language):
    lines = raw.decode('utf-8-sig').splitlines()
    if not lines or lines[0] != 'l_' + language + ':':
        raise ValueError('core localization language header changed: ' + language)
    result = {}
    for line in lines[1:]:
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        match = _LOCALE.fullmatch(line)
        if match is None or match[1] in result:
            raise ValueError('core localization is malformed or duplicated: ' + language)
        result[match[1]] = match[2]
    return result


def _capture_v2(result):
    """Use the same captured-object/run/HUD sequencing as the current v2 carrier."""
    path = 'common/scripted_guis/ck3rt_transport_gui.txt'
    gui = result[path].decode('utf-8-sig')
    opening = ('ck3rt_request_consume_gui = {\n    scope = character\n'
               '    is_valid = { exists = root }\n    effect = {\n')
    captured = '            set_global_variable = { name = ck3rt_diag_root value = this }\n'
    if (not gui.startswith(opening) or gui.count(captured) != 1
            or 'ck3rt_diag_entrance_seen' in gui or 'ck3rt_entered_line' in gui):
        raise ValueError('core consumer capture hook changed or was already decorated')
    gui = gui.replace(captured, captured + '            debug_log = "ck3rt_entered_line"\n', 1)
    entrance = '''        # Diagnostic only; never wire or actor authority.
        if = {
            limit = { NOT = { exists = global_var:ck3rt_diag_entrance_seen } }
            set_global_variable = { name = ck3rt_diag_entrance_seen value = 1 }
            set_global_variable = { name = ck3rt_diag_entrance_root value = this }
            debug_log = "ck3rt_consumer_entrance_line"
        }
'''
    gui = gui.replace(opening, opening + entrance, 1)
    result[path] = gui.encode('utf-8')
    hud = result['gui/hud.gui'].decode('utf-8-sig')
    hook = '\t\tstate = {\n\t\t\tname = ck3rt_stage\n\t\t\ttrigger_when = "[GetPlayer.IsValid]"\n'
    if hud.count(hook) != 1 or 'ck3rt_console_entry' in hud:
        raise ValueError('core HUD startup hook changed or was already decorated')
    entry = ('\t\tstate = {\n\t\t\tname = ck3rt_console_entry\n'
             '\t\t\ttrigger_when = "[GetPlayer.IsValid]"\n\t\t\tduration = 0.01\n\t\t\talpha = 0.9\n'
             f'\t\t\ton_start = "[ExecuteConsoleCommand(\'run {Path(HUD_CONSOLE_FILE).name}\')]"\n'
             '\t\t\tnext = ck3rt_stage\n\t\t}\n\t\tstate = {\n\t\t\tname = ck3rt_stage\n')
    result['gui/hud.gui'] = hud.replace(hook, entry, 1).encode('utf-8')


def render_runtime_material(repository=None, *, passive_epoch=None, stock_event_bytes=None,
                            debug_generation=CATALOG_GENERATION, registered_open_version=None,
                            event_inventory=None, monitor_context=False, modal_clock=False, debug_event_ids=None,
                            prepared_open_version=None, big_window_original=None, letter_window_original=None):
    """Return a deterministic bytes map; no profile allocation, writes or Game access."""
    if passive_epoch is not None:
        monitor_state.validate_passive_epoch(passive_epoch)
    if debug_generation not in (CATALOG_GENERATION, INT32_CATALOG_GENERATION):
        raise ValueError('unsupported core debug generation')
    repository = Path(repository) if repository is not None else Path(__file__).resolve().parents[2]
    source = repository / 'mods/ck3rt_runtime'
    templates = repository / 'tools/ck3-runtime-mcp/bridge'
    event_material = runtime_event.render_event_material()
    event_material.update(runtime_native_event.material((source / runtime_native_event.WINDOW).read_bytes()))
    if stock_event_bytes is not None:
        event_material.update(runtime_stock_event.material(event_material[runtime_native_event.WINDOW],
                                                           stock_event_bytes))
    generic = (runtime_generic_event.render(event_inventory, event_material[runtime_native_event.WINDOW],
                                             stock_events=event_material.get(runtime_stock_event.EVENTS),
                                             big_window_original=big_window_original, letter_window_original=letter_window_original)
               if event_inventory is not None else {})
    generic_events = {name: raw for name, raw in generic.items()
                      if name.startswith('events/') or name == runtime_generic_event.MANIFEST}
    event_material.update((name, raw) for name, raw in generic.items() if name not in generic_events)
    generic_named_open = (stock_event_bytes is None and bool(generic)
                          and runtime_generic_event.registered_source(json.loads(generic[runtime_generic_event.MANIFEST])))
    if generic_named_open and registered_open_version is None:
        registered_open_version = runtime_registered_open.VERSION
    base = json.loads((source / 'mod_tests.json').read_bytes())
    entries = (base['tests'] + list(debug_catalog(generation=debug_generation).values())
               + list(runtime_event.catalog(include_registered=stock_event_bytes is not None,
                                            include_generic=bool(generic)).values()))
    if registered_open_version is not None:
        if (stock_event_bytes is None and not generic_named_open) or debug_generation != CATALOG_GENERATION:
            raise ValueError('registered trigger requires the current stock event material')
        entries.append(runtime_registered_open.definition())
        event_material.update(runtime_registered_open.material(registered_open_version))
    prepared_open = runtime_registered_open.prepared_material(
        debug_event_ids, generic.get(runtime_generic_event.MANIFEST), registered=registered_open_version is not None,
        version=prepared_open_version)
    if prepared_open:
        entries.append(runtime_registered_open.prepared_definition())
        event_material.update(prepared_open)
    catalog_bytes = (json.dumps({'version': 1, 'tests': entries},
                               ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode('utf-8')
    catalog = load_catalog(catalog_bytes, supported_fields=set(CORE_FIELDS))
    if any(not name.startswith('runtime.') for name in catalog):
        raise ValueError('core Runtime catalog contains an optional business entry')
    rendered = render_dispatch(catalog, RUNTIME_DISPATCH_ID)
    paths = ('common/scripted_effects/ck3rt_actions.txt',
             'common/scripted_effects/ck3rt_transport.txt',
             'common/scripted_guis/ck3rt_transport_gui.txt',
             'common/scripted_effects/ck3rt_load_rows.txt',
             'common/on_action/ck3rt_startup_witness.txt',
             'gui/hud.gui', 'gui/console.gui',
             'gui/frontend_ingame_menu.gui', 'gui/frontend_load.gui', 'gui/window_save_game.gui', 'LICENSE.AGICK3')
    result = {path: (source / path).read_bytes() for path in paths}
    debug_material = render_debug_material(dispatch_id=RUNTIME_DISPATCH_ID)
    for path, raw in debug_material.items():
        if path.startswith('common/'):
            if path in result:
                raise ValueError('duplicate runtime debug material path')
            result[path] = raw
    if result.keys() & event_material.keys():
        raise ValueError('duplicate native event material path')
    result.update(event_material)
    result['common/scripted_effects/ck3rt_observation.txt'] = (
        templates / 'observation/common/scripted_effects/ck3rt_observation.txt').read_bytes()
    emitter = result['common/scripted_effects/ck3rt_observation.txt'].decode('utf-8-sig')
    if (emitter.count('debug_log = "ck3rt_obs_state_line"') != 1
            or 'set_global_variable = { name = ck3rt_obs_root value = this }' not in emitter):
        raise ValueError('core state emitter must capture its actual object and emit one coherent state')
    result['common/scripted_effects/ck3rt_mod_tests.txt'] = rendered['effects'].encode('utf-8')
    _capture_v2(result)
    result['common/scripted_guis/ck3rt_monitor_state.txt'] = monitor_state.scripted_gui(
        passive_epoch=passive_epoch).encode('utf-8-sig' if passive_epoch is not None else 'utf-8')
    hud = result['gui/hud.gui'].decode('utf-8-sig')
    region_begin = '\t# CK3RT_RUNTIME_HOST_BEGIN\n'
    region_end = '\t# CK3RT_RUNTIME_HOST_END\n'
    if hud.count(region_begin) != 1 or hud.count(region_end) != 1:
        raise ValueError('normal Runtime direct-child HUD region changed')
    start = hud.index(region_begin)
    end = hud.index(region_end, start) + len(region_end)
    region = hud[start:end]
    monitor_hook = '\twidget = {\n\t\tname = "ck3rt_hud"\n'
    if hud.count(monitor_hook) != 1 or region.count(monitor_hook) != 1:
        raise ValueError('normal Runtime HUD poller hook changed')
    region = region.replace(monitor_hook, monitor_state.widget() + monitor_hook, 1)
    result['gui/hud.gui'] = (hud[:start] + region + hud[end:]).encode('utf-8')
    from clock_and_saves import clock_scripted_guis, clock_widget
    for path, producer in (('common/scripted_guis/ck3rt_transport_gui.txt', clock_scripted_guis),
                           ('gui/hud.gui', clock_widget)):
        original = producer().strip().encode('utf-8')
        if result[path].count(original) != 1:
            raise ValueError('core material differs from its current native clock producer')
        if modal_clock:
            result[path] = result[path].replace(original, producer(modal_clock=True).strip().encode('utf-8'), 1)
    required = set()
    for path, raw in result.items():
        if path.endswith(('.txt', '.gui')):
            required.update(re.findall(r'\bdebug_log\s*=\s*"([A-Za-z_][\w.]*)"', raw.decode('utf-8-sig')))
    from transport import _diagnostic_number
    values = ' '.join(f"{field}=[{_diagnostic_number('ck3rt_diag_enter_' + field)}]"
                      for field in ('epoch', 'id', 'action', 'actor_hi', 'actor_lo'))
    diagnostic = {
        'ck3rt_entered_line': f'ck3rt_diag> v=6 stage=entered {values} '
            "player=[GetPlayer.GetID] root=[GetGlobalVariable('ck3rt_diag_root').Char.GetID]",
        'ck3rt_consumer_entrance_line': 'ck3rt_diag> v=7 stage=consumer_entrance '
            "player=[GetPlayer.GetID] root=[GetGlobalVariable('ck3rt_diag_entrance_root').Char.GetID]",
    }
    base_rows = set()
    for language in ('english', 'simp_chinese'):
        rows = _localization(templates / f'transport/localization/{language}/ck3rt_l_{language}.yml', language)
        for additions in (_localization(templates / f'observation/localization/{language}/ck3rt_obs_l_{language}.yml', language),
                          rendered['localization'], diagnostic, monitor_state.localization(passive_epoch=passive_epoch, monitor_context=monitor_context),
                          _localization_content(debug_material[f'localization/{language}/ck3rt_debug_l_{language}.yml'], language)):
            if rows.keys() & additions.keys():
                raise ValueError('duplicate core localization key')
            rows.update(additions)
        if modal_clock:
            rows['ck3rt_gui_clock_blocked_line'] = (rows['ck3rt_gui_result_line'] +
                " reason=paused_by_event paused_by_event=[Select_CString(IsPausedByEvent, '1', '0')]")
        event_rows = {}
        for path, content in event_material.items():
            if path.startswith(f'localization/{language}/'):
                additions = _localization_content(content, language)
                if event_rows.keys() & additions.keys():
                    raise ValueError('duplicate event localization key')
                event_rows.update(additions)
        if rows.keys() & event_rows.keys():
            raise ValueError('duplicate event localization key')
        if missing := required - rows.keys() - event_rows.keys():
            raise ValueError('unresolved core localization: ' + ', '.join(sorted(missing)))
        base = rows['ck3rt_obs_state_line']
        if any(len(re.findall(r'\b' + name + '=', base)) != 1 for name in
               ('epoch', 'req', 'player_id', 'root_id', 'gold', 'prestige', 'game_date', 'paused')):
            raise ValueError('core base state is partial or has duplicate fields')
        if ("paused=[Select_CString(IsGamePaused, '1', '0')]" not in base
                or "root_id=[GetGlobalVariable('ck3rt_obs_root').Char.GetID]" not in base):
            raise ValueError('core state must use actual engine pause and captured object getters')
        base_rows.add(base)
        result[f'localization/{language}/ck3rt_l_{language}.yml'] = (
            '\ufeffl_' + language + ':\n' + '\n'.join(f' {key}:0 "{value}"' for key, value in rows.items()) + '\n').encode('utf-8')
    if len(base_rows) != 1:
        raise ValueError('core locales disagree on the state producer')
    version = RUNTIME_MATERIAL_VERSION if stock_event_bytes is None else REGISTERED_MATERIAL_VERSION
    if debug_generation == INT32_CATALOG_GENERATION:
        version = 'runtime-core-v5' if stock_event_bytes is None else 'runtime-core-v6'
    if registered_open_version is not None:
        version = ('runtime-core-v9' if registered_open_version == runtime_registered_open.LEGACY_VERSION
                   else REGISTERED_OPEN_MATERIAL_VERSION)
    if generic:
        version = runtime_generic_event.VERSION
    if prepared_open:
        version = ('runtime-core-v15' if prepared_open_version == runtime_registered_open.LEGACY_PREPARED_VERSION
                   else PREPARED_EVENT_MATERIAL_VERSION)
    if letter_window_original is not None and generic:
        version = LETTER_EVENT_MATERIAL_VERSION
    elif big_window_original is not None and generic:
        version = BIG_EVENT_MATERIAL_VERSION
    result['descriptor.mod'] = f'name="CK3 Runtime Core"\nversion="{version}"\n'.encode('utf-8')
    result['mod_tests.json'] = catalog_bytes
    for path, raw in result.items():
        if path.endswith(('.txt', '.gui', '.yml', '.json')) and any(
                token in raw for token in (b'pfa1_', b'yu_runtime_', b'title:h_yu_realm', b'yu_player_is_wuye')):
            raise ValueError('optional business reference in core material: ' + path)
    # Source overlays preserve the loaded files' own logging and Mod references.
    result.update(generic_events)
    return result
