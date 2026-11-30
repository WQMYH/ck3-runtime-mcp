"""Bound dedicated-save input and conditional Continue restoration; no world proof."""

from __future__ import annotations

import base64
import ctypes as C
import hashlib
import json
import os
import re
import stat
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from contextlib import ExitStack, contextmanager
from pathlib import Path

from snapshots import inspect_snapshot


MAX_CONTINUE = 65536
MAX_JOURNAL = 256000
SPEC_KEYS = {"version", "game_version", "save_game_version", "non_ironman", "fixture", "continue_template", "save_roots"}
INITIAL_WORLD_TARGET = {"game_version": "1.20.0.4", "bookmark": "bm_yu_tianyun_40",
                        "character_name": "yu_ji_wuye_name", "game_date": "867.1.2", "non_ironman": True}
INITIAL_WORLD_GUI = {"frontend_main.gui", "frontend_bookmarks.gui", "window_resign_confirmation.gui"}
NATIVE_EXIT_TEMPLATE = "tools/ck3-runtime-mcp/templates/owned_native_exit.gui"
NATIVE_EXIT_MOUSE_TEMPLATE = 'tools/ck3-runtime-mcp/templates/owned_native_exit_mouse.gui'
NATIVE_EXIT_STATE_TEMPLATE = 'tools/ck3-runtime-mcp/templates/owned_native_exit_state.gui'
NATIVE_EXIT_STATE_SHA256 = '69fd00e503236eab820bfdbda5d9c8f96ed10f065dcf6e80af29be842e611483'
NATIVE_EXIT_OUTCOME_TEMPLATE = 'tools/ck3-runtime-mcp/templates/owned_native_exit_outcome.gui'
NATIVE_EXIT_OUTCOME_SHA256 = '59a983324b3873068739d899a91b814904a15b8d68697b48de54c9da55474927'
NATIVE_EXIT_MOUSE_SHA256 = '894e6b44f75d2b0a65506b4ad61e3ee0730958d942e3efad96fcab2836729a64'
NATIVE_EXIT_MOUSE_OVERLAY_PREVIOUS_SHA256 = '5b441725527caf5a958dcb7650a4d8aecc40def9c6d903c5c053703228a60b58'
NATIVE_EXIT_MOUSE_PREVIOUS_SHA256 = '7435c3f407c3abca3722e01a97b290141c22642330223292cf639d935905db26'
NATIVE_EXIT_MOUSE_LEGACY_SHA256 = 'c05bfbca82a385fa2778faa639bd21f4f7e6fc45e657590e65cabe1e93c9deb5'
NATIVE_EXIT_MOUSE_FILES = {f'mod/ck3rt_owned_exit/localization/{language}/ck3rt_mouse_l_{language}.yml'
                         for language in ('english', 'simp_chinese')}
NATIVE_EXIT_MOUSE_DIRS = {'mod/ck3rt_owned_exit/localization', 'mod/ck3rt_owned_exit/localization/english',
                        'mod/ck3rt_owned_exit/localization/simp_chinese'}
NATIVE_EXIT_TOKEN = b"__CK3RT_NATIVE_DOMAIN__"
NATIVE_EXIT_BASELINE_SHA256 = "9b8ca6d2cc17ecb575c21f5a683719d4ce6472958e3bf311e2419db09c34d1c9"
NATIVE_EXIT_TEMPLATE_SHA256 = "26210caff63905952e6a5f5a7d985c37265b4a214261e340bce8214a1e5bb099"
NATIVE_EXIT_LEGACY_SHA256 = "cbf6850ce070c8e7c7014ed5142f3efaabf2e993f36f30a4e73cc09d22fa6b5f"
NATIVE_EXIT_SHORTCUTS_SHA256 = "d2aa3a6f3a9de9729d778e240920e5a15f724d1f5b0adee5861ef6831797cd66"
NATIVE_EXIT_SHORTCUTS_1201_SHA256 = "a2b401865646c994da71b56b75429aabb8ea77891dd8a6f8c66bc8f1cfb7e36a"
NATIVE_EXIT_DIRS = {"mod/ck3rt_owned_exit", "mod/ck3rt_owned_exit/gui"}
NATIVE_EXIT_GUI = "mod/ck3rt_owned_exit/gui/window_resign_confirmation.gui"
NATIVE_EXIT_EXTRA = {"mod/ck3rt_owned_exit/gui/shortcuts.shortcuts",
                     "mod/ck3rt_owned_exit/common/scripted_guis/ck3rt_owned_exit.txt"}
NATIVE_EXIT_EXTRA_DIRS = {"mod/ck3rt_owned_exit/common", "mod/ck3rt_owned_exit/common/scripted_guis"}
APPLICATION_EXIT_CARRIER = 'application-quit-v5'
APPLICATION_EXIT_COMMIT_CARRIER = 'application-quit-v6'
APPLICATION_EXIT_CARRIERS = {APPLICATION_EXIT_CARRIER: 5, APPLICATION_EXIT_COMMIT_CARRIER: 6}
APPLICATION_EXIT_EXE_SHA256 = '52c4678588c11ef6dd49c815198bc0108134d69699a30b90bc66f080268e8110'
CORE_EXIT_CARRIERS = {'mouse-button-v2': 2, 'state-callback-v3': 3,
                      'state-outcome-v4': 4, **APPLICATION_EXIT_CARRIERS}
NATIVE_WORLD_TARGET = {**INITIAL_WORLD_TARGET, "ruler_title": "h_yu_realm"}
PFA1_NATIVE_WORLD_TARGET = {"policy": "pfa1-vanilla-1178", "game_version": "1.20.0.4",
                          "bookmark": "bm_1178_china", "ruler_title": "c_zhangzhou",
                          "game_date": "1178.10.1", "non_ironman": True}
PFA1_CURRENT_NATIVE_WORLD_TARGET = {**PFA1_NATIVE_WORLD_TARGET, "game_version": "1.20.1"}
PFA1_12011_NATIVE_WORLD_TARGET = {**PFA1_NATIVE_WORLD_TARGET, "game_version": "1.20.1.1"}
PFA1_12012_NATIVE_WORLD_TARGET = {**PFA1_NATIVE_WORLD_TARGET, "game_version": "1.20.1.2"}
RUNTIME_NATIVE_WORLD_POLICY = 'runtime-native-entry-v1'
RUNTIME_NATIVE_WORLD_VERSIONS = frozenset({'1.20.0.4', '1.20.1', '1.20.1.1', '1.20.1.2'})


def is_runtime_world(spec):
    return isinstance(spec, dict) and spec.get('policy') == RUNTIME_NATIVE_WORLD_POLICY


def is_pfa1_world(spec):
    return isinstance(spec, dict) and spec.get('policy') == PFA1_NATIVE_WORLD_TARGET['policy']


def entry_world_fields(spec):
    if is_runtime_world(spec):
        return {'player_character', 'root_character', 'game_date'}
    return ({'pfa1_seed_present', 'pfa1_seed_geographic', 'pfa1_seed_id', 'pfa1_seed_holder_id'}
            if is_pfa1_world(spec) else {'yu_empress_identity'})


def validate_entry_world(spec, typed):
    if typed.get('game_date') != spec['game_date']:
        raise ValueError('entry world has the wrong actual date')
    if is_runtime_world(spec):
        player, root = typed.get('player_character'), typed.get('root_character')
        if (not isinstance(player, dict) or player != root or player.get('kind') != 'character'
                or type(player.get('id')) is not int or not 0 < player['id'] < 2**32):
            raise ValueError('runtime entry needs the actual independent matching player/ROOT')
    elif is_pfa1_world(spec):
        player, root = typed.get('player_character'), typed.get('root_character')
        if (not isinstance(player, dict) or player != root or player.get('kind') != 'character'
                or type(player.get('id')) is not int or player['id'] <= 0
                or typed.get('pfa1_seed_present') is not True
                or typed.get('pfa1_seed_geographic') is not True
                or typed.get('pfa1_seed_id') in (None, '0')
                or typed.get('pfa1_seed_holder_id') != player['id']):
            raise ValueError('Vanilla1178 needs the actual directly held c_zhangzhou and independent player/ROOT')
    elif typed.get('yu_empress_identity') is not True:
        raise ValueError('entry world must identify the actual Yu empress')


def validate_native_world(spec):
    """Explicit general native entry; old PFA1 and default Yu contracts stay fixed."""
    if is_runtime_world(spec):
        keys = {'version', 'policy', 'game_version', 'bookmark', 'ruler_title',
                'game_date', 'non_ironman', 'intent'}
        if (type(spec) is not dict or set(spec) != keys
                or type(spec['version']) is not int or spec['version'] != 1
                or type(spec['game_version']) is not str or spec['game_version'] not in RUNTIME_NATIVE_WORLD_VERSIONS
                or spec['non_ironman'] is not True
                or type(spec['bookmark']) is not str
                or re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,127}', spec['bookmark']) is None
                or type(spec['ruler_title']) is not str
                or re.fullmatch(r'[bcdkeh]_[A-Za-z0-9_]{1,126}', spec['ruler_title']) is None
                or type(spec['game_date']) is not str
                or re.fullmatch(r'[1-9][0-9]{0,8}\.(?:[1-9]|1[0-2])\.(?:[1-9]|[12][0-9]|3[01])', spec['game_date']) is None
                or type(spec['intent']) is not str or re.fullmatch(r'ck3rt_[0-9a-f]{32}', spec['intent']) is None):
            raise ValueError('runtime native entry requires supported release, safe explicit bookmark/title/date, non-Ironman and intent')
        return spec
    target = PFA1_NATIVE_WORLD_TARGET if is_pfa1_world(spec) else NATIVE_WORLD_TARGET
    if is_pfa1_world(spec) and spec.get("game_version") == "1.20.1":
        target = PFA1_CURRENT_NATIVE_WORLD_TARGET
    elif is_pfa1_world(spec) and spec.get("game_version") == "1.20.1.1":
        target = PFA1_12011_NATIVE_WORLD_TARGET
    elif is_pfa1_world(spec) and spec.get("game_version") == "1.20.1.2":
        target = PFA1_12012_NATIVE_WORLD_TARGET
    if (type(spec) is not dict or set(spec) != {"version", "intent"} | set(target)
            or type(spec["version"]) is not int or spec["version"] != 1
            or any(type(spec[key]) is not type(value) or spec[key] != value
                   for key, value in target.items())
            or not isinstance(spec["intent"], str) or not re.fullmatch(r"ck3rt_[0-9a-f]{32}", spec["intent"])):
        raise ValueError("native_world requires an explicit supported fixed release, non-Ironman target and intent")
    return spec


def native_entry_arguments(spec):
    """Render only the fixed native startup switches from a validated entry."""
    validate_native_world(spec)
    return ['-skip', '-bookmark=' + spec['bookmark'], '-play=' + spec['ruler_title']]


def _native_gui(path):
    path = _plain(path, directory=True)
    if any((path / name).exists() or (path / name).is_symlink() for name in INITIAL_WORLD_GUI):
        raise ValueError("native entry requires the old automated frontend templates to be absent")
    return {"path": str(path), "identity": directory_identity(path)}


def _mouse_context(profile):
    raw = json.loads(profile)
    # Owned allocation rewrites userdir/log paths; the run/world identity remains immutable.
    context = {k: raw[k] for k in ('run_id', 'branch_id', 'observation_id', 'epoch')}
    context['native_world'] = raw['cold_start']['native_world']
    return hashlib.sha256(json.dumps(context, sort_keys=True).encode('utf-8')).hexdigest()


def _mouse_carrier(profile, carrier):
    """Immutable selection, not a caller assertion of engine qualification."""
    if (not isinstance(carrier, dict) or set(carrier) != {'name', 'nonce', 'context', 'layout'}
            or carrier['name'] not in {'mouse-button-v1', 'mouse-button-v2'} or carrier['layout'] != 'viewport-percent-v1'
            or not isinstance(carrier['nonce'], str) or not re.fullmatch(r'[0-9a-f]{32}', carrier['nonce'])
            or carrier['context'] != _mouse_context(profile)):
        raise ValueError('unsupported or foreign mouse material; no carrier inference or migration')
    return carrier


def _state_carrier(profile, carrier):
    name = carrier.get('name') if isinstance(carrier, dict) else None
    if name in APPLICATION_EXIT_CARRIERS:
        from native_exit_application import validate_carrier
    elif name == 'state-outcome-v4':
        from native_exit_outcome import validate_carrier
    else:
        from native_exit_state import validate_carrier
    return validate_carrier(carrier, expected_epoch=_profile_passive_epoch(profile),
                            expected_context=_mouse_context(profile))


def _native_exit_sources(repo, profile, handles, *, version=2, carrier=None, runtime_source=None):
    try:
        cold = json.loads(profile)["cold_start"]
        exe = Path(cold["exe"])
        world = validate_native_world(cold["native_world"])
        current_shortcuts = world["game_version"] in {"1.20.1", "1.20.1.1", "1.20.1.2"}
    except (KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("native exit source requires the original normal profile binding") from exc
    if type(version) is not int or version not in {1, 2, 3, 4, 5, 6}:
        raise ValueError("unknown native exit generation")
    if version in APPLICATION_EXIT_CARRIERS.values():
        if (world['game_version'] != '1.20.1.2' or not isinstance(runtime_source, dict)
                or APPLICATION_EXIT_CARRIERS.get(_state_carrier(profile, carrier)['name']) != version):
            raise ValueError('Application.Quit requires its original engine and core HUD')
        executable = _plain(exe)
        engine = handles.enter_context(open_file(executable))
        digest = hashlib.file_digest(engine, 'sha256').hexdigest()
        if digest != APPLICATION_EXIT_EXE_SHA256:
            raise ValueError('Application.Quit engine differs from the proven native binding')
        bound_hud = runtime_source['files']['gui/hud.gui']
        hud_path = _plain(Path(runtime_source['path']) / 'gui/hud.gui')
        stream = handles.enter_context(open_file(hud_path))
        raw = _bytes(stream, limit=bound_hud['bytes'])
        actual = {'identity': _identity(stream), 'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
        if actual != bound_hud:
            raise ValueError('Application.Quit HUD differs from the selected core material')
        return {'executable': {'path': str(executable), 'identity': _identity(engine), 'sha256': digest},
                'hud': {'path': str(hud_path), **actual}}, {'hud': raw}
    if carrier is not None:
        if version in {3,4}:
            _state_carrier(profile, carrier)
            if carrier['name'] != {3:'state-callback-v3',4:'state-outcome-v4'}[version]:
                raise ValueError('state carrier differs from its original contract version')
        else:
            _mouse_carrier(profile, carrier)
        if version not in {2, 3, 4}:
            raise ValueError('mouse carrier requires explicitly prepared version-2 material')
    elif version in {3,4}:
        raise ValueError('state exit generation requires its explicit immutable carrier')
    result, content = {}, {}
    sources = [
        ("baseline", exe.parent.parent / "game/gui/window_resign_confirmation.gui", NATIVE_EXIT_BASELINE_SHA256),
        ("template", Path(repo) / (NATIVE_EXIT_OUTCOME_TEMPLATE if version == 4 else
                                 NATIVE_EXIT_STATE_TEMPLATE if version == 3 else
                                 NATIVE_EXIT_MOUSE_TEMPLATE if carrier is not None else NATIVE_EXIT_TEMPLATE),
         NATIVE_EXIT_OUTCOME_SHA256 if version == 4 else NATIVE_EXIT_STATE_SHA256 if version == 3 else
         NATIVE_EXIT_MOUSE_SHA256 if carrier is not None else NATIVE_EXIT_TEMPLATE_SHA256 if version == 2 else NATIVE_EXIT_LEGACY_SHA256),
    ]
    if version in {2, 3, 4}:
        sources.append(("shortcuts", exe.parent.parent / "game/gui/shortcuts.shortcuts",
                        NATIVE_EXIT_SHORTCUTS_1201_SHA256 if current_shortcuts else NATIVE_EXIT_SHORTCUTS_SHA256))
    for key, path, digest in sources:
        path = _plain(path)
        stream = handles.enter_context(open_file(path))
        raw = stream.read(MAX_CONTINUE + 1)
        if len(raw) > MAX_CONTINUE or hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError(f"unsupported/changed native exit {key}; no new material or creation")
        result[key] = {"path": str(path), "identity": _identity(stream), "sha256": digest}
        content[key] = raw
    return result, content


def _native_exit_generated(domain, sources, *, version, carrier=None):
    if version in APPLICATION_EXIT_CARRIERS.values():
        from native_exit_application import render
        return render(domain, carrier, sources['hud'])
    if version == 4:
        from native_exit_outcome import render
        return render(domain, carrier, sources['template'], sources['shortcuts'])
    if version == 3:
        from native_exit_state import render
        return render(domain, carrier, sources['template'], sources['shortcuts'])
    if version == 2:
        return _native_exit_payload(domain, sources, carrier=carrier)
    return {NATIVE_EXIT_GUI: sources['template'].replace(NATIVE_EXIT_TOKEN, domain.encode('ascii'))}


def _native_exit_payload(domain, sources, *, carrier=None):
    """One domain's ordinary buttons, shortcut bindings and real engine log producers."""
    if not re.fullmatch(r"[0-9a-f]{32}", domain):
        raise ValueError("invalid native exit domain")
    prefix = "ck3rt_exit_" + domain + "_"
    shortcuts = sources["shortcuts"].rstrip()
    if not shortcuts.endswith(b"}"):
        raise ValueError("invalid canonical shortcut bindings")
    if carrier is None:
        shortcuts = shortcuts[:-1] + (
            f'\n\t{prefix}unsave = "F23"\n\t{prefix}exit = "F24"\n}}\n').encode("ascii")
    phases = ("ready_save", "ready_nosave", "unsave_issued", "unsave_returned", "exit_issued", "exit_returned")
    script = "".join(
        f'{prefix}{phase} = {{ scope = character is_valid = {{ is_ai = no }} '
        f'effect = {{ if = {{ limit = {{ is_ai = no }} '
        f'debug_log = "ck3exit> v=2 domain={domain} phase={phase}" }} }} }}\n'
        for phase in phases)
    result = {
        NATIVE_EXIT_GUI: sources["template"].replace(NATIVE_EXIT_TOKEN, domain.encode("ascii")),
        "mod/ck3rt_owned_exit/gui/shortcuts.shortcuts": shortcuts,
        "mod/ck3rt_owned_exit/common/scripted_guis/ck3rt_owned_exit.txt": script.encode("utf-8"),
    }
    if carrier is not None:
        # Old material keeps its exact producer; only the explicit new variant captures this.
        mouse = f'ck3rt_mouse_{domain}_{carrier["nonce"]}_'
        result[NATIVE_EXIT_GUI] = result[NATIVE_EXIT_GUI].replace(b'__CK3RT_MOUSE_NONCE__', carrier['nonce'].encode('ascii'))
        phases = ('probe_ready', 'qualified', 'geometry_unsave', 'geometry_exit', 'arm_ready', 'armed')
        captured = carrier['name'] == 'mouse-button-v2'
        scope_variable = mouse + 'root'
        for phase in phases:
            capture = (f'remove_global_variable = {scope_variable} '
                       f'set_global_variable = {{ name = {scope_variable} value = this }} ' if captured else '')
            script += (f'{mouse}{phase} = {{ scope = character is_valid = {{ is_ai = no }} '
                       f'effect = {{ if = {{ limit = {{ is_ai = no }} {capture}'
                       f'debug_log = "{mouse}{phase}_line" }} }} }}\n')
        result['mod/ck3rt_owned_exit/common/scripted_guis/ck3rt_owned_exit.txt'] = script.encode('utf-8')
        for language in ('english', 'simp_chinese'):
            text = '\ufeffl_' + language + ':\n'
            root = f"[GetGlobalVariable('{scope_variable}').Char.GetID]" if captured else '[ROOT.Char.GetID]'
            text += ''.join(f' {mouse}{phase}_line:0 "ck3mouse> v=1 domain={domain} nonce={carrier["nonce"]} '
                            f'context={carrier["context"]} layout=viewport-percent-v1 phase={phase} '
                            f'player=[GetPlayer.GetID] root={root}"\n' for phase in phases)
            result[f'mod/ck3rt_owned_exit/localization/{language}/ck3rt_mouse_l_{language}.yml'] = text.encode('utf-8')
    return result


def validate_initial_world(spec):
    """Approved Yu preparation/recovery shape; no arbitrary menu, actor or launch input."""
    if (type(spec) is not dict or set(spec) != {"version", "intent", "gui"} | set(INITIAL_WORLD_TARGET)
            or type(spec["version"]) is not int or spec["version"] != 1
            or type(spec["game_version"]) is not str or spec["game_version"] not in {"1.20.0.3", "1.20.0.4"}
            or any(type(spec[key]) is not type(value) or spec[key] != value
                   for key, value in INITIAL_WORLD_TARGET.items() if key != "game_version")
            or not isinstance(spec["intent"], str) or not re.fullmatch(r"ck3rt_[0-9a-f]{32}", spec["intent"])
            or type(spec["gui"]) is not dict or set(spec["gui"]) != INITIAL_WORLD_GUI):
        raise ValueError("initial_world requires the explicit current Yu867 non-Ironman intent and three prepared GUI files")
    parents = set()
    for name, item in spec["gui"].items():
        if (type(item) is not dict or set(item) != {"path", "sha256"}
                or not isinstance(item["path"], str) or not Path(item["path"]).is_absolute()
                or Path(item["path"]).name != name or Path(item["path"]).parent.name != "gui"
                or not isinstance(item["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])):
            raise ValueError("initial_world GUI files need exact names, absolute paths and SHA256")
        parents.add(Path(item["path"]).parent)
    if len(parents) != 1:
        raise ValueError("initial_world preparation belongs to one canonical Runtime GUI directory")
    return spec


def validate_spec(spec):
    """Validate the public input shape; disk validation happens after G2 reservation."""
    if (not isinstance(spec, dict) or set(spec) != SPEC_KEYS or type(spec["version"]) is not int
            or spec["version"] != 1 or spec["non_ironman"] is not True):
        raise ValueError("bootstrap requires a version 1, explicitly non-Ironman specimen")
    for key in ("game_version", "save_game_version"):
        if not isinstance(spec[key], str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", spec[key]):
            raise ValueError("bootstrap requires explicit game/save version bindings")
    for key in ("fixture", "continue_template"):
        item = spec[key]
        if (not isinstance(item, dict) or set(item) != {"path", "sha256"}
                or not isinstance(item["path"], str) or not Path(item["path"]).is_absolute()
                or not isinstance(item["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])):
            raise ValueError("bootstrap fixture/template require absolute paths and lowercase SHA256")
    roots = spec["save_roots"]
    if (not isinstance(roots, list) or not 1 <= len(roots) <= 8
            or any(not isinstance(root, str) or not Path(root).is_absolute() for root in roots)):
        raise ValueError("bootstrap requires explicit local/known-cloud save roots")
    return spec


def validate_saved_entry(spec):
    """Explicit current Yu Continue input; destination and launch flags are internal."""
    keys = (SPEC_KEYS - {"save_roots"}) | {"intent", "bookmark", "character_name", "game_date"}
    if (type(spec) is not dict or set(spec) != keys
            or any(type(spec[key]) is not type(value) or spec[key] != value
                   for key, value in INITIAL_WORLD_TARGET.items())
            or not isinstance(spec["intent"], str) or not re.fullmatch(r"ck3rt_[0-9a-f]{32}", spec["intent"])):
        raise ValueError("saved_entry requires an explicit current .4 Yu867 non-Ironman specimen intent")
    validate_spec({**{key: spec[key] for key in SPEC_KEYS - {"save_roots"}},
                   "save_roots": [str(Path(spec["fixture"]["path"]).parent)]})
    return spec


def _plain(path, *, directory=False):
    path = Path(path)
    if not path.is_absolute() or path.anchor.startswith("\\\\") or any(":" in part for part in path.parts[1:]):
        raise ValueError("bootstrap paths must be local absolute paths without alternate streams")
    for component in (*reversed(path.parents), path):
        info = os.lstat(component)
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("bootstrap refuses reparse paths")
    check = stat.S_ISDIR if directory else stat.S_ISREG
    if not check(info.st_mode) or (not directory and (info.st_nlink != 1 or not info.st_ino)):
        raise ValueError("bootstrap requires an unambiguous regular file/directory")
    return path.resolve(strict=True)


def _identity(stream):
    info = os.fstat(stream.fileno())
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("bootstrap opened a nonregular/reparse/ambiguous file")
    return [info.st_dev, info.st_ino]


def _compress_new_stream(stream):
    """Optional transparent compression, only before a new stream is published."""
    import msvcrt, sys
    _identity(stream)
    if ("x" not in stream.mode or not stream.readable() or not stream.writable()
            or stream.tell() != 0 or os.fstat(stream.fileno()).st_size != 0):
        raise ValueError("compression requires an exclusive-created empty read/write stream")
    kernel = C.WinDLL("kernel32", use_last_error=True)
    ioctl = kernel.DeviceIoControl
    ioctl.argtypes = (C.c_void_p, C.c_uint32, C.c_void_p, C.c_uint32,
                      C.c_void_p, C.c_uint32, C.POINTER(C.c_uint32), C.c_void_p)
    ioctl.restype = C.c_int
    state, returned = C.c_ushort(1), C.c_uint32()
    C.set_last_error(0)
    if not ioctl(msvcrt.get_osfhandle(stream.fileno()), 0x0009C040,  # FSCTL_SET_COMPRESSION
                 C.byref(state), C.sizeof(state), None, 0, C.byref(returned), None):
        print("NTFS_STREAM_COMPRESSION_UNAVAILABLE winerror=" + str(C.get_last_error())
              + "; ordinary writes retained", file=sys.stderr, flush=True)
        return False
    return True


@contextmanager
def profile_lock_file(path):
    """New exclusive non-inheritable marker; the kernel retires it even on owner death."""
    import msvcrt
    path=Path(path);_plain(path.parent,directory=True)
    kernel=C.WinDLL('kernel32',use_last_error=True);create,close=kernel.CreateFileW,kernel.CloseHandle
    create.argtypes=(C.c_wchar_p,C.c_uint32,C.c_uint32,C.c_void_p,C.c_uint32,C.c_uint32,C.c_void_p)
    create.restype=C.c_void_p;close.argtypes,close.restype=(C.c_void_p,),C.c_int
    # CREATE_NEW, no sharing, OPEN_REPARSE_POINT | DELETE_ON_CLOSE; never open an existing marker here.
    handle=create(str(path),0xC0010000,0,None,1,0x04200000,None)
    if handle is None or handle==C.c_void_p(-1).value:raise C.WinError(C.get_last_error())
    try:fd=msvcrt.open_osfhandle(handle,os.O_BINARY|os.O_RDWR|os.O_NOINHERIT)
    except BaseException:close(handle);raise
    try:stream=os.fdopen(fd,'w+b')
    except BaseException:os.close(fd);raise
    with stream:
        if _identity(stream)!=directory_file_identity(path):raise ValueError('new profile marker path changed')
        yield stream


def directory_file_identity(path):
    info=_plain(path).stat()
    return [info.st_dev,info.st_ino]


@contextmanager
def open_file(path, *, write=False, delete=False):
    """Existing file only: exclusive writer or non-inheritable read-only sharing lease."""
    import msvcrt

    path = _plain(path)
    kernel = C.WinDLL("kernel32", use_last_error=True)
    create, close = kernel.CreateFileW, kernel.CloseHandle
    create.argtypes = (C.c_wchar_p, C.c_uint32, C.c_uint32, C.c_void_p, C.c_uint32, C.c_uint32, C.c_void_p)
    create.restype = C.c_void_p
    close.argtypes, close.restype = (C.c_void_p,), C.c_int
    handle = create(str(path), (0xC0000000 if write else 0x80000000) | (0x10000 if delete else 0), 0 if write or delete else 1,
                    None, 3, 0x00200000, None)  # OPEN_EXISTING + OPEN_REPARSE_POINT; no inheritance
    if handle == C.c_void_p(-1).value or handle is None:
        error=C.WinError(C.get_last_error())
        error.filename=str(path)
        raise error
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_BINARY | (os.O_RDWR if write else os.O_RDONLY))
    except BaseException:
        close(handle)
        raise
    try:
        stream = os.fdopen(fd, "r+b" if write else "rb")
    except BaseException:
        os.close(fd)
        raise
    with stream:
        info = os.stat(_plain(path))
        if _identity(stream) != [info.st_dev, info.st_ino]:
            raise ValueError("bootstrap file changed while opening")
        yield stream


def _bytes(stream, *, limit=MAX_CONTINUE):
    stream.seek(0)
    raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Continue/template exceeds the bounded input size")
    return raw


def _write(stream, raw):
    stream.seek(0)
    stream.write(raw)
    stream.truncate()
    stream.flush()
    os.fsync(stream.fileno())  # Windows CRT _commit; flush before the next stage.


def _json(raw):
    def unique(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise ValueError("ambiguous duplicate JSON key")
        return value
    return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique)


def _read_json(path):
    _plain(path)
    with path.open("rb") as stream:
        raw = stream.read(MAX_JOURNAL + 1)
    if len(raw) > MAX_JOURNAL:
        raise ValueError("bootstrap journal exceeds its bound")
    return _json(raw)


def _save(path, value, *, create=False):
    """Durable original bytes before mutation; partial/stale temporary stays a barrier."""
    raw = json.dumps(value, sort_keys=True).encode("utf-8")
    if len(raw) > MAX_JOURNAL:
        raise ValueError("bootstrap journal exceeds its bound")
    temporary = path if create else path.with_name(path.name + ".tmp")
    with temporary.open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    if not create:
        os.replace(temporary, path)


def owner_path(directory, user_dir):
    key = hashlib.sha256(os.path.normcase(str(Path(user_dir).resolve())).encode("utf-8")).hexdigest()
    return directory / f"cold-bootstrap-user-{key}.json"


def retired_predecessor(directory, record, *, successor_user_dir):
    """Read a completed different-userdata predecessor as historical metadata only.

    The caller holds the normal executable/owner locks. This proof neither opens
    retired userdata nor authorizes a Game effect; current successor admission and
    same-owner recovery retain their full original checks.
    """
    import cold_start
    directory = Path(directory)

    def canonical_text(value):
        path = Path(value)
        if (not path.is_absolute() or path.anchor.startswith('\\\\')
                or '..' in path.parts or any(':' in part for part in path.parts[1:])):
            raise ValueError('retired predecessor requires recorded canonical local paths')
        return str(path)  # Deliberately do not resolve/stat the retired userdata.

    group = record.get('owned_process_group') or {} if isinstance(record, dict) else {}
    closed_absence = (isinstance(record, dict) and record.get('phase') == 'PROCESS_ABSENT'
        and not any(key in record for key in ('cleanup_pending', 'cleanup_errors'))
        and ((group.get('phase') == 'EMPTY' and group.get('assigned') is True
              and group.get('policy') == 'host-custody-kill-on-close-no-breakaway-v1'
              and group.get('empty_proof') == 'CUSTODIAN_EXIT_KILL_ON_CLOSE_AND_FRESH_ABSENCE'
              and group.get('references_closed') == {'job': True, 'root': True}
              and group.get('root') == {key: record.get(key) for key in ('desktop','exe','pid','created_filetime','session')})
             or cold_start._settled_owned_group(record)))
    if not isinstance(record, dict) or not (cold_start._terminal(record) or closed_absence):
        raise ValueError('retired predecessor requires completed launch terminal evidence')
    launch_path, saved = cold_start._latest(cold_start.record_path(directory, record['exe']), record['exe'])
    if saved != record:
        raise ValueError('retired predecessor differs from the canonical original launch record')
    path = Path(record['bootstrap_owner'])
    if path.parent != directory or not re.fullmatch(r'cold-bootstrap-user-[0-9a-f]{64}\.json', path.name):
        raise ValueError('retired predecessor owner is not a canonical session reference')
    owner = _read_json(path)
    if (not isinstance(owner, dict) or set(owner) != {'v', 'user_dir', 'exe', 'attempt'}
            or type(owner['v']) is not int or owner['v'] != 1
            or owner['exe'] != record['exe'] or owner['attempt'] != record['desktop']):
        raise ValueError('retired predecessor launch and original owner differ')
    user_dir = canonical_text(owner['user_dir'])
    successor = canonical_text(successor_user_dir)
    if os.path.normcase(user_dir) == os.path.normcase(successor):
        raise ValueError('same userdata requires original live recovery checks')
    key = hashlib.sha256(os.path.normcase(user_dir).encode('utf-8')).hexdigest()
    if path.name != f'cold-bootstrap-user-{key}.json':
        raise ValueError('retired predecessor owner reference differs from its recorded userdata')
    transaction_path = directory / f"cold-bootstrap-{owner['attempt']}.json"
    transaction = _read_json(transaction_path)
    if (not isinstance(transaction, dict) or transaction.get('owner') != owner
            or transaction.get('phase') != 'RESTORED'):
        raise ValueError('retired predecessor has no completed original RESTORED transaction')
    mode = transaction.get('mode', 'continue')
    spec, binding = transaction.get('spec'), transaction.get('binding')
    validators = {'continue': validate_spec, 'initial_world': validate_initial_world,
                  'owned_initial': validate_initial_world, 'owned_saved': validate_saved_entry,
                  'owned_native': validate_native_world}
    if mode not in validators or not isinstance(binding, dict):
        raise ValueError('retired predecessor mode/binding is invalid')
    validators[mode](spec)
    entry = {'initial_world': 'initial_world', 'owned_initial': 'initial_world',
             'owned_saved': 'saved_entry', 'owned_native': 'native_world'}.get(mode)
    if entry is not None and record.get(entry) != {'spec': spec, 'binding': binding}:
        raise ValueError('retired predecessor launch spec/binding differs from original transaction')
    if mode.startswith('owned_'):
        profile_id = binding.get('profile_id')
        if type(profile_id) is not str or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', profile_id):
            raise ValueError('retired predecessor has no original profile identity')
        domain = _read_json(directory / (profile_id + '.userdata.json'))
        identity = domain.get('directories', {}).get('')
        if (domain.get('phase') != 'PREPARED' or domain.get('mode', 'owned_initial') != mode
                or domain.get('v') != {'owned_initial': 1, 'owned_saved': 2, 'owned_native': 3}[mode]
                or domain.get('profile_id') != profile_id or domain.get(entry) != spec
                or domain.get('root') != user_dir or domain.get('id') != Path(user_dir).name
                or not re.fullmatch(r'[0-9a-f]{32}', str(domain.get('id', '')))
                or not isinstance(identity, list) or len(identity) != 2
                or any(type(value) is not int or value <= 0 for value in identity)
                or record.get('userdata') != {'root': user_dir, 'id': domain['id'], 'identity': identity}
                or transaction.get('continue_original') != domain.get('continue_original')
                or not isinstance(transaction.get('continue_original'), dict)):
            raise ValueError('retired predecessor metadata does not bind its original owned domain')
        if domain.get('rendering_contract') is not None:
            receipt = transaction.get('rendering_input') or {}
            original = domain.get('files', {}).get('pdx_settings.txt', {})
            if (receipt.get('selection') != domain['rendering_contract'].get('selection')
                    or receipt.get('material') != domain['rendering_contract']
                    or any(receipt.get(key) != original.get(key) for key in ('identity', 'sha256', 'bytes'))
                    or receipt.get('state') not in {'LEASE_HELD', 'HANDOFF_CLAIMED', 'HANDED_OFF_BEFORE_RESUME'}
                    or record.get('rendering_input') != receipt):
                raise ValueError('retired predecessor rendering receipt differs from its original handoff')
    else:
        original = base64.b64decode(transaction['original'], validate=True)
        if len(original) > MAX_CONTINUE or hashlib.sha256(original).hexdigest() != transaction['original_sha256']:
            raise ValueError('retired predecessor original restoration byte evidence is invalid')
    return {'phase': 'RESTORED', 'owner': deepcopy(owner), 'binding': deepcopy(binding),
            'mode': mode, 'launch_path': str(launch_path), 'transaction_path': str(transaction_path),
            'scope': 'RETIRED_PREDECESSOR_METADATA_ONLY', 'retired_userdata_opened': False,
            'current_world': 'NOT_CHECKED', 'game_authority': False}


class Continue:
    """One canonical-directory owner, with one small original-byte receipt per attempt."""

    def __init__(self, directory, user_dir, exe, *, spec=None, binding=None, initial_world=None, saved_entry=None, native_world=None):
        if sum(value is not None for value in (spec, initial_world, saved_entry, native_world)) > 1:
            raise ValueError("Continue and initial_world preparation are mutually exclusive")
        self.user_dir = Path(user_dir).resolve()
        self.initial_world = initial_world
        self.saved_entry = saved_entry
        self.native_world = native_world
        self.continue_game = initial_world is None and native_world is None
        self.exe, self.spec, self.binding = exe, next((value for value in (initial_world, saved_entry, native_world, spec) if value is not None), None), binding
        self.owner_path = owner_path(directory, self.user_dir)
        self.owner, self.transaction = None, None
        self.owner_committed = False
        if self.owner_path.exists() or self.owner_path.is_symlink():
            self.owner = _read_json(self.owner_path)
            if (not isinstance(self.owner, dict) or set(self.owner) != {"v", "user_dir", "exe", "attempt"}
                    or self.owner["v"] != 1 or self.owner["user_dir"] != str(self.user_dir)
                    or not isinstance(self.owner["exe"], str)
                    or not re.fullmatch(r"ck3rt_[0-9a-f]{32}", str(self.owner["attempt"]))):
                raise ValueError("bootstrap owner is invalid; preserve it")
            self.transaction = _read_json(self.transaction_path)
            if (not isinstance(self.transaction, dict) or self.transaction.get("owner") != self.owner
                    or self.transaction.get("phase") not in {"ORIGINAL_SAVED", "PREPARED", "RESTORED"}):
                raise ValueError("bootstrap restoration state is unknown; preserve the owner")
            if self.transaction.get("mode", "continue") not in {"continue", "initial_world", "owned_initial", "owned_saved", "owned_native"}:
                raise ValueError("unknown preparation mode; preserve its owner")
            mode = self.transaction.get("mode")
            (validate_native_world if mode == "owned_native" else validate_saved_entry if mode == "owned_saved" else validate_initial_world if mode in {"initial_world", "owned_initial"} else validate_spec)(self.transaction["spec"])
            self.owner_committed = True

    @property
    def transaction_path(self):
        return self.owner_path.parent / f"cold-bootstrap-{self.owner['attempt']}.json"

    def guard_launch(self):
        if self.owner and self.transaction["phase"] != "RESTORED":
            raise ValueError("canonical user directory has unresolved Continue restoration; finalize its owner")
        if self.native_world is not None:
            validate_native_world(self.native_world)
            if self.owner and self.native_world["intent"] == self.transaction["spec"].get("intent"):
                raise ValueError("native-world intent already owned an attempt; no conversion or replay")
        if self.saved_entry is not None:
            validate_saved_entry(self.saved_entry)
            if self.owner and self.saved_entry["intent"] == self.transaction["spec"].get("intent"):
                raise ValueError("saved-entry intent already owned an attempt; no second creation or replay")
        if (self.initial_world is not None and self.owner and self.transaction.get("mode") in {"initial_world", "owned_initial"}
                and self.initial_world["intent"] == self.transaction["spec"]["intent"]):
            raise ValueError("initial-world intent already owned an attempt; no second creation or menu replay")
        if (self.initial_world is not None
                and validate_initial_world(self.initial_world)["game_version"] != INITIAL_WORLD_TARGET["game_version"]):
            raise ValueError(f"new initial-world preparation requires current {INITIAL_WORLD_TARGET['game_version']}; "
                             "historical specs are read/recovery only")

    def verify_owner(self, record, *, historical=False):
        if self.owner and _read_json(self.owner_path) != self.owner:
            raise ValueError("Continue owner changed; preserve the other owner")
        if (not self.owner or not record or self.owner["exe"] != self.exe
                or record.get("exe") != self.exe or record.get("desktop") != self.owner["attempt"]
                or record.get("bootstrap_owner") != str(self.owner_path)
                or not historical and self.binding is not None and self.transaction.get("binding") != self.binding):
            raise ValueError("launch and Continue owner/binding do not match; preserve both")
        if self.transaction.get("mode") in {"initial_world", "owned_initial"}:
            if (record.get("initial_world") != {"spec": self.transaction["spec"], "binding": self.transaction["binding"]}
                    or not historical and self.initial_world != self.transaction["spec"]):
                raise ValueError("initial-world launch and explicit profile intent differ; no omitted-key handoff")
        if self.transaction.get("mode") == "owned_saved":
            if (record.get("saved_entry") != {"spec": self.transaction["spec"], "binding": self.transaction["binding"]}
                    or not historical and self.saved_entry != self.transaction["spec"]):
                raise ValueError("saved-entry launch and explicit profile intent differ")
        if self.transaction.get("mode") == "owned_native":
            if (record.get("native_world") != {"spec": self.transaction["spec"], "binding": self.transaction["binding"]}
                    or not historical and self.native_world != self.transaction["spec"]):
                raise ValueError("native-world launch and explicit profile intent differ")

    @classmethod
    def from_launch(cls, directory, record):
        """Recover a restored predecessor through its original owner, never the successor's root."""
        directory = Path(directory)
        path = Path(record['bootstrap_owner'])
        if path.parent != directory or not re.fullmatch(r'cold-bootstrap-user-[0-9a-f]{64}\.json', path.name):
            raise ValueError('predecessor Continue owner must be its canonical session reference')
        owner = _read_json(path)
        original = cls(directory, owner['user_dir'], record['exe'])
        if original.owner_path != path:
            raise ValueError('predecessor Continue owner reference differs from its original user directory')
        transaction = original.transaction
        binding, spec = transaction['binding'], transaction['spec']
        mode = transaction.get('mode', 'continue')
        if mode in {'owned_initial', 'owned_saved', 'owned_native'}:
            profile_id = binding.get('profile_id')
            if type(profile_id) is not str or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', profile_id):
                raise ValueError('owned predecessor has no original profile identity')
            domain = OwnedDomain(directory / (profile_id+'.userdata.json'))
            if domain.record['profile_id'] != profile_id or domain.entry_spec != spec:
                raise ValueError('owned predecessor domain and original binding differ')
            original = OwnedContinue(directory, domain, record['exe'], binding=binding)
        elif mode == 'initial_world':
            original = cls(directory, owner['user_dir'], record['exe'], initial_world=spec, binding=binding)
        else:
            original = cls(directory, owner['user_dir'], record['exe'], spec=spec, binding=binding)
        original.verify_owner(record)
        transaction = original.transaction
        if transaction['phase'] != 'RESTORED':
            raise ValueError('predecessor has unresolved Continue restoration; finalize its original owner')
        if mode in {'owned_initial', 'owned_saved', 'owned_native'}:
            if (transaction['continue_original'] != domain.record['continue_original']
                    or domain.continue_state() != transaction['continue_original']):
                raise ValueError('owned predecessor Continue restoration changed; preserve its owner')
        else:
            with open_file(original.user_dir / 'continue_game.json') as stream:
                if (_identity(stream) != transaction['file_identity']
                        or _bytes(stream) != base64.b64decode(transaction['original'], validate=True)):
                    raise ValueError('predecessor Continue restoration changed; preserve its owner')
        return original

    def summary(self):
        result = {"phase": "NOT_PREPARED", "read_lease_held": False, "runtime_verified": False}
        if self.owner:
            if not self.owner_committed:
                return dict(result, phase="OWNERSHIP_UNKNOWN", ownership_committed=False)
            result.update(phase=self.transaction["phase"], owner=self.owner,
                          restoration="RESTORED" if self.transaction["phase"] == "RESTORED" else "PENDING",
                          input=self.transaction["spec"], binding=self.transaction["binding"],
                          fixture_game_date=self.transaction.get("fixture_game_date"))
            if self.transaction.get("mode") in {"initial_world", "owned_initial", "owned_native"}:
                result.update(mode=self.transaction["mode"], continue_mutation="none", world_verified=False)
            if self.transaction.get("mode") == "owned_saved":
                result.update(mode="owned_saved", startup_handoff=deepcopy(self.transaction.get("startup_handoff")),
                              startup_retirement=deepcopy(self.transaction.get("startup_retirement")), world_verified=False)
        return result

    def _initial_gui_leases(self, handles):
        for item in self.transaction["spec"]["gui"].values():
            stream = handles.enter_context(open_file(Path(item["path"])))
            raw = stream.read(1_000_001)
            if len(raw) > 1_000_000 or hashlib.sha256(raw).hexdigest() != item["sha256"]:
                raise ValueError("prepared initial-world GUI bytes changed; no launch or handoff")

    @contextmanager
    def _prepare_initial_world(self, record):
        import cold_start

        spec = validate_initial_world(self.initial_world)
        intent = {"bootstrap_owner": str(self.owner_path), "initial_world": {"spec": spec, "binding": self.binding}}
        largest = {**record, **intent, "phase": "PROCESS_CREATED_UNVERIFIED", "process_created": True,
                   "session": 2**32-1, "pid": 2**32-1, "tid": 2**32-1,
                   "created_filetime": 2**64-1, "cleanup_pending": True}
        if len(json.dumps(largest).encode("utf-8")) > cold_start.MAX_RECORD_BYTES:
            raise ValueError("initial-world intent exceeds the existing 16 KiB launch record bound; no native creation")
        _plain(self.user_dir, directory=True)
        target = self.user_dir / "continue_game.json"
        with ExitStack() as handles:
            stream = handles.enter_context(open_file(target))
            original, identity = _bytes(stream), _identity(stream)
            previous_owner = self.owner
            if ((self.owner_path.exists() and _read_json(self.owner_path) != previous_owner)
                    or (not self.owner_path.exists() and previous_owner is not None)):
                raise ValueError("Continue owner changed before initial preparation; no overwrite")
            self.owner_committed = False
            self.owner = {"v": 1, "user_dir": str(self.user_dir), "exe": self.exe, "attempt": record["desktop"]}
            self.transaction = {"owner": self.owner, "mode": "initial_world", "phase": "ORIGINAL_SAVED",
                                "spec": spec, "binding": self.binding, "file_identity": identity,
                                "original": base64.b64encode(original).decode("ascii"),
                                "original_sha256": hashlib.sha256(original).hexdigest()}
            self._initial_gui_leases(handles)
            _save(self.transaction_path, self.transaction, create=True)
            _save(self.owner_path, self.owner, create=not self.owner_path.exists())
            self.owner_committed = True
            record.update(intent)
            self.transaction["phase"] = "PREPARED"
            _save(self.transaction_path, self.transaction)
            yield
        # The read lease is bounded to creation. Engine writes after release remain an explicit qualification risk.

    @contextmanager
    def binding_lease(self):
        initial = self.transaction.get("mode") == "initial_world"
        expected = base64.b64decode(self.transaction["original" if initial else "planned"], validate=True)
        digest = self.transaction["original_sha256"] if initial else self.transaction["spec"]["continue_template"]["sha256"]
        if len(expected) > MAX_CONTINUE or hashlib.sha256(expected).hexdigest() != digest:
            raise ValueError("Continue prepared-byte evidence is invalid")
        with ExitStack() as handles:
            lease = handles.enter_context(open_file(self.user_dir / "continue_game.json"))
            if _identity(lease) != self.transaction["file_identity"] or _bytes(lease) != expected:
                raise ValueError("Continue object or prepared bytes changed; preserve its owner")
            if initial:
                self._initial_gui_leases(handles)
            yield lease, expected

    @contextmanager
    def prepare(self, record, record_path):
        self.guard_launch()
        if self.initial_world is not None:
            with self._prepare_initial_world(record):
                yield
            return
        spec = validate_spec(self.spec)
        _plain(self.user_dir, directory=True)
        fixture = _plain(Path(spec["fixture"]["path"]))
        template = _plain(Path(spec["continue_template"]["path"]))
        roots = [_plain(Path(root), directory=True) for root in spec["save_roots"]]
        local = _plain(self.user_dir / "save games", directory=True)
        if (roots[0] != local or len(set(roots)) != len(roots) or fixture.parent != local
                or not re.fullmatch(r"CK3RT_[A-Za-z0-9_-]{1,80}\.ck3", fixture.name)):
            raise ValueError("bootstrap must bind one dedicated local CK3RT_ save and distinct save roots")
        matches = [item for root in roots for item in root.iterdir()
                   if item.suffix.casefold() == ".ck3" and item.stem.casefold() == fixture.stem.casefold()]
        if matches != [fixture]:
            raise ValueError("bootstrap save basename is ambiguous across the bound save roots")
        target = self.user_dir / "continue_game.json"
        with ExitStack() as handles:
            save = handles.enter_context(open_file(fixture))
            source = handles.enter_context(open_file(template))
            planned = _bytes(source)
            if hashlib.sha256(planned).hexdigest() != spec["continue_template"]["sha256"]:
                raise ValueError("bootstrap Continue template changed")
            document = _json(planned)
            if not isinstance(document, dict) or document.get("title") != fixture.stem or "filename" in document:
                raise ValueError("game-produced Continue template must name exactly the dedicated basename")
            metadata = inspect_snapshot(fixture, self.binding["run_id"], self.binding["branch_id"],
                                        expected_sha256=spec["fixture"]["sha256"])
            if (metadata["game_version"] != spec["game_version"]
                    or metadata["save_game_version"] != spec["save_game_version"]):
                raise ValueError("bootstrap fixture version differs from its explicit binding")
            with open_file(target, write=True) as stream:
                original, identity = _bytes(stream), _identity(stream)
                if original == planned:
                    raise ValueError("Continue already equals the specimen; existing ownership is ambiguous")
                previous_owner = self.owner
                if ((self.owner_path.exists() and _read_json(self.owner_path) != previous_owner)
                        or (not self.owner_path.exists() and previous_owner is not None)):
                    raise ValueError("Continue owner changed before preparation; no overwrite")
                self.owner_committed = False
                self.owner = {"v": 1, "user_dir": str(self.user_dir), "exe": self.exe, "attempt": record["desktop"]}
                self.transaction = {"owner": self.owner, "phase": "ORIGINAL_SAVED", "spec": spec,
                                    "binding": self.binding, "fixture_game_date": metadata["game_date"],
                                    "original": base64.b64encode(original).decode("ascii"),
                                    "original_sha256": hashlib.sha256(original).hexdigest(),
                                    "planned": base64.b64encode(planned).decode("ascii"), "file_identity": identity}
                _save(self.transaction_path, self.transaction, create=True)
                _save(self.owner_path, self.owner, create=not self.owner_path.exists())
                self.owner_committed = True
                record["bootstrap_owner"] = str(self.owner_path)
                _write(stream, planned)
            lease = handles.enter_context(open_file(target))
            if _identity(lease) != identity or _bytes(lease) != planned:
                raise ValueError("Continue changed during sharing handover; no launch")
            fixture_info = os.stat(_plain(fixture))
            if [fixture_info.st_dev, fixture_info.st_ino] != _identity(save):
                raise ValueError("bootstrap fixture object changed")
            self.transaction["phase"] = "PREPARED"
            _save(self.transaction_path, self.transaction)
            yield
        # No lease survives this bounded call or a host crash. Durable ownership is a replay barrier only.

    def finalize(self, record):
        import cold_start

        self.verify_owner(record)
        # Read the saved attempt and resample through the same lifecycle path, under the caller's locks.
        # A caller-supplied record or cached absence never authorizes a byte write.
        result = cold_start.operate("cold_status", self.exe,
                                   cold_start.record_path(self.owner_path.parent, self.exe), _save)
        record = result.get("launch")
        self.verify_owner(record)
        if (result.get("cleanup_errors") or not (cold_start._terminal(record) or result["status"] == "PROCESS_ABSENT")):
            raise ValueError("restoration requires this owner's trustworthy EXITED, proved no-creation or fresh absence")
        if self.transaction["phase"] == "RESTORED":
            return {**result, "bootstrap": self.summary()}
        if _read_json(self.owner_path) != self.owner:
            raise ValueError("Continue owner changed before restoration; preserve the other owner")
        if self.transaction.get("mode") == "initial_world":
            # No guessed rollback of engine/external edits, and no write to the original Continue object.
            with open_file(self.user_dir / "continue_game.json") as stream:
                original = base64.b64decode(self.transaction["original"], validate=True)
                if (len(original) > MAX_CONTINUE or hashlib.sha256(original).hexdigest() != self.transaction["original_sha256"]
                        or _identity(stream) != self.transaction["file_identity"] or _bytes(stream) != original):
                    raise ValueError("initial-world Continue changed; preserve original/current bytes and unresolved owner")
            self.transaction["phase"] = "RESTORED"
            _save(self.transaction_path, self.transaction)
            return {**result, "bootstrap": self.summary()}
        target = self.user_dir / "continue_game.json"
        original = base64.b64decode(self.transaction["original"], validate=True)
        planned = base64.b64decode(self.transaction["planned"], validate=True)
        if (len(original) > MAX_CONTINUE or len(planned) > MAX_CONTINUE
                or hashlib.sha256(original).hexdigest() != self.transaction["original_sha256"]
                or hashlib.sha256(planned).hexdigest() != self.transaction["spec"]["continue_template"]["sha256"]):
            raise ValueError("invalid restoration byte evidence; preserve the owner")
        with open_file(target, write=True) as stream:
            if _identity(stream) != self.transaction["file_identity"]:
                raise ValueError("Continue object changed; no restoration")
            current = _bytes(stream)
            if current == planned:
                _write(stream, original)
            elif current != original:
                raise ValueError("Continue bytes belong to an external/engine edit; no restoration")
            else:
                stream.flush()
                os.fsync(stream.fileno())
        self.transaction["phase"] = "RESTORED"
        _save(self.transaction_path, self.transaction)
        return {**result, "bootstrap": self.summary()}


CHECKPOINT_NAME = "ck3rt_checkpoint"


def directory_identity(path):
    info = _plain(path, directory=True).stat()
    if not info.st_ino:
        raise ValueError("owned directory lacks a real filesystem identity")
    return [info.st_dev, info.st_ino]


def _launch_root_compatible(root):
    # Native.create passes one argv value through list2cmdline/CreateProcessW.
    # Directory ownership is checked separately; punctuation is not ownership.
    return root.is_absolute()


def _pfa1_mod_targets(repo):
    repo = Path(repo)
    return {'ck3rt_runtime': repo / '_local/runtime-mcp/materials/pfa1-current',
            'pfa1': repo / 'mods/political-feedback-a1/mod/political_feedback_a1',
            'ck3rt_fixture_pfa1': repo / 'tools/ck3-runtime-mcp/fixtures/pfa1_vanilla_1178'}


def _profile_passive_epoch(profile):
    from monitor_state import validate_passive_epoch
    try:
        raw = json.loads(profile)
        return validate_passive_epoch(raw['epoch'])
    except (KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError('owned passive epoch requires its original immutable profile') from exc


def _runtime_material_directory(repo, inventory):
    digest = hashlib.sha256(json.dumps(inventory, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()
    return Path(repo) / '_local/runtime-mcp/materials/runtime-core' / digest


def _event_window_source(event_source_root, window, *, required=False):
    if event_source_root is not None:
        root = Path(event_source_root)
        if not root.is_absolute():
            raise ValueError('event_source_root requires an absolute source root')
        try:
            with open_file(root.resolve(strict=True) / window.WINDOW) as source:
                original = _bytes(source, limit=1 << 20)
            if hashlib.sha256(original).hexdigest() == window.ORIGINAL_SHA256:
                return original
        except (OSError, ValueError):
            if required:
                raise
    if required:
        raise ValueError(f'original event window source differs from the prepared generation: {window.WINDOW}')
    return None


def _runtime_material(repo, *, passive_epoch=None, stock_event_source=None, debug_generation=None,
                      registered_open_version=None, event_source_root=None, monitor_context=False, modal_clock=False,
                      debug_event_ids=None, prepared_open_version=None, big_window_original=None,
                      letter_window_original=None):
    from runtime_debug import CATALOG_GENERATION
    from runtime_generic_event import read_inventory
    from runtime_material import render_runtime_material
    stock_event_bytes = None
    if stock_event_source is not None:
        if not isinstance(stock_event_source, str) or not Path(stock_event_source).is_absolute():
            raise ValueError('stock_event_source requires an absolute original event source path')
        with Path(stock_event_source).open('rb') as source:
            stock_event_bytes = _bytes(source)
    inventory = read_inventory(event_source_root) if event_source_root is not None else None
    expected = render_runtime_material(repo, passive_epoch=passive_epoch, stock_event_bytes=stock_event_bytes,
                                       debug_generation=CATALOG_GENERATION if debug_generation is None else debug_generation,
                                       registered_open_version=registered_open_version, event_inventory=inventory,
                                       monitor_context=monitor_context, modal_clock=modal_clock,
                                       debug_event_ids=debug_event_ids, prepared_open_version=prepared_open_version,
                                       big_window_original=big_window_original,
                                       letter_window_original=letter_window_original)
    inventory = {name: hashlib.sha256(raw).hexdigest() for name, raw in sorted(expected.items())}
    return _runtime_material_directory(repo, inventory), expected


def runtime_material_target(repo, *, passive_epoch=None):
    """Resolve the immutable core bundle; its mod_tests.json uses dispatch id 1."""
    return _runtime_material(repo, passive_epoch=passive_epoch)[0]


def _prepare_runtime_material(repo, *, passive_epoch=None, stock_event_source=None, registered_open_version=None,
                              rendered=None):
    """Create only a new generation; full source leases precede domain allocation."""
    target, expected = rendered if rendered is not None else _runtime_material(
        repo, passive_epoch=passive_epoch, stock_event_source=stock_event_source,
        registered_open_version=registered_open_version)
    if not target.exists() and not target.is_symlink():
        target.parent.mkdir(parents=True, exist_ok=True)
        _plain(target.parent, directory=True)
        try:
            target.mkdir()
        except FileExistsError:
            pass  # Another preparer owns publication; the caller verifies full bytes.
        else:
            for name, raw in expected.items():
                path = target / name
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open('xb') as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
    _plain(target, directory=True)
    return target


def _runtime_source_leases(repo, handles, *, passive_epoch=None, stock_event_source=None, debug_generation=None,
                           registered_open_version=None, event_source_root=None, monitor_context=False,
                           modal_clock=False, debug_event_ids=None, prepared_open_version=None,
                           big_window_original=None, letter_window_original=None, rendered=None):
    target, expected = rendered if rendered is not None else _runtime_material(
        repo, passive_epoch=passive_epoch, stock_event_source=stock_event_source, debug_generation=debug_generation,
        registered_open_version=registered_open_version, event_source_root=event_source_root,
        monitor_context=monitor_context, modal_clock=modal_clock, debug_event_ids=debug_event_ids,
        prepared_open_version=prepared_open_version, big_window_original=big_window_original,
        letter_window_original=letter_window_original)
    return _material_source_leases({'ck3rt_runtime': target}, expected, handles, label='runtime core')


def prepare_preloaded_material(repo, *, passive_epoch, stock_event_source=None, event_source_root=None,
                               debug_event_ids=None):
    """Prepare the same core material for a game launched outside the owned factory."""
    import runtime_big_event_window as big_window
    import runtime_letter_event_window as letter_window
    from runtime_material import (BIG_EVENT_MATERIAL_VERSION, LETTER_EVENT_MATERIAL_VERSION, MODAL_CLOCK_MATERIAL_VERSION,
                                  PREPARED_EVENT_MATERIAL_VERSION, RUNTIME_DISPATCH_ID)
    from runtime_registered_open import PREPARED_MANIFEST, VERSION as REGISTERED_OPEN_VERSION

    registered_open_version = REGISTERED_OPEN_VERSION if stock_event_source is not None else None
    rendered = _runtime_material(repo, passive_epoch=passive_epoch, stock_event_source=stock_event_source,
                                 registered_open_version=registered_open_version, event_source_root=event_source_root,
                                 monitor_context=True, modal_clock=True, debug_event_ids=debug_event_ids,
                                 big_window_original=_event_window_source(event_source_root, big_window),
                                 letter_window_original=_event_window_source(event_source_root, letter_window))
    target = _prepare_runtime_material(repo, rendered=rendered)
    with ExitStack() as handles:
        source = _runtime_source_leases(repo, handles, rendered=rendered)['ck3rt_runtime']
    inventory = {name: {k: item[k] for k in ('bytes', 'sha256')}
                 for name, item in source['files'].items()}
    version = MODAL_CLOCK_MATERIAL_VERSION
    if letter_window.WINDOW in inventory:
        version = LETTER_EVENT_MATERIAL_VERSION
    elif big_window.WINDOW in inventory:
        version = BIG_EVENT_MATERIAL_VERSION
    elif PREPARED_MANIFEST in inventory:
        version = PREPARED_EVENT_MATERIAL_VERSION
    return {
        'status': 'PREPARED', 'material_version': version,
        'passive_epoch': passive_epoch, 'mod_directory': str(target), 'material_sha256': target.name,
        'files': inventory, 'external_descriptor': f'name="ck3rt_runtime"\npath="{target.as_posix()}"\n',
        'optional_run_files': {PFA1_HUD_CONSOLE_FILE: PFA1_HUD_CONSOLE_SCRIPT},
        'mod_tests': {'path': str(target / 'mod_tests.json'), 'sha256': inventory['mod_tests.json']['sha256'],
                      'dispatch_id': RUNTIME_DISPATCH_ID},
    }


def _pfa1_source_leases(repo, handles, *, exit_carrier):
    """Bound source objects, including the actual current prospective Runtime output."""
    from bridge import render_pfa1_material
    targets = _pfa1_mod_targets(repo)
    expected = render_pfa1_material(repo, exit_carrier=exit_carrier)
    return _material_source_leases(targets, expected, handles, label='pfa1')


def _material_source_leases(targets, expected, handles, *, label, prepared_core_files=None):
    result = {}
    for name, target in targets.items():
        target = _plain(target, directory=True)
        paths = {p.relative_to(target).as_posix(): p for p in sorted(target.rglob('*')) if p.is_file()}
        fixed = name == 'ck3rt_runtime'
        inventory = prepared_core_files if prepared_core_files is not None else expected
        if fixed and paths.keys() != inventory.keys():
            raise ValueError(f'{label} current material differs from its actual catalog/producer; no new owner')
        if not fixed and not 1 <= len(paths) <= 96:
            raise ValueError(f'fixed {label} source inventory is incomplete or exceeds its bound')
        files = {}
        for relative, path in paths.items():
            _plain(path)
            stream = handles.enter_context(open_file(path))
            identity = _identity(stream)
            limit = 1 << 20
            if fixed:
                limit = (prepared_core_files[relative]['bytes'] if prepared_core_files is not None
                         else len(expected[relative]))
                if type(limit) is not int or limit < 0:
                    raise ValueError(f'{label} bound source size is invalid')
            data = stream.read(limit + 1)
            if _identity(stream) != identity:
                raise ValueError(f'{label} source changed during its preparation lease')
            if fixed and prepared_core_files is None and data != expected[relative]:
                raise ValueError(f'{label} current material differs from its actual catalog/producer; no new owner')
            if not fixed and len(data) > limit:
                raise ValueError(f'fixed {label} source file exceeds one MiB')
            files[relative] = {'identity': identity, 'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
        result[name] = {'path': str(target), 'identity': directory_identity(target), 'files': files}
    return result


PFA1_HUD_CONSOLE_FILE = 'run/ck3rt_hud_console.txt'
PFA1_HUD_CONSOLE_SCRIPT = '''# Diagnostic only; never wire, player, actor or activation authority.
if = {
    limit = { NOT = { exists = global_var:ck3rt_hud_console_seen } }
    set_global_variable = { name = ck3rt_hud_console_seen value = 1 }
    debug_log = "ck3diag> v=1 stage=hud_console phase=begin"
}
'''
PFA1_HUD_CONSOLE_CONTRACT = {'v': 1, 'file': PFA1_HUD_CONSOLE_FILE,
                             'sha256': hashlib.sha256(PFA1_HUD_CONSOLE_SCRIPT.encode('utf-8')).hexdigest()}

WINDOWED_DX11_SELECTION = 'ck3-1.20.1.1-windowed-dx11-v1'
WINDOWED_DX11_SELECTIONS = {'1.20.1.1': WINDOWED_DX11_SELECTION,
                          '1.20.1.2': 'ck3-1.20.1.2-windowed-dx11-v1'}
WINDOWED_DX11_BYTES = (b'"Graphics"={\r\n\t"renderer"={\r\n\t\tversion=0\r\n\t\tvalue="DX11"\r\n\t}\r\n'
                      b'\t"display_mode"={\r\n\t\tversion=0\r\n\t\tvalue="windowed"\r\n\t}\r\n}\r\n')


class OwnedDomain:
    """One exclusive normal userdata preparation, never a caller-supplied ready certificate."""

    def __init__(self, path):
        self.path = Path(path)
        self.record = _read_json(self.path)
        if (self.record.get("v") not in {1, 2, 3} or self.record.get("phase") != "PREPARED"
                or not re.fullmatch(r"[0-9a-f]{32}", self.record.get("id", ""))):
            raise ValueError("owned userdata preparation is unresolved; preserve it")
        selection = self.record.get('material_selection')
        if selection is not None and (self.record['v'] != 3 or selection not in {'runtime_core', 'pfa1'}):
            raise ValueError('unknown or non-native material selection; no historical conversion')
        if selection != 'runtime_core' and 'runtime_sources' in self.record:
            raise ValueError('core source binding has no original material selection')
        if 'runtime_passive_epoch' in self.record:
            if (selection != 'runtime_core' or self.record['v'] != 3
                    or type(self.record['runtime_passive_epoch']) is not int
                    or self.record['runtime_passive_epoch'] != _profile_passive_epoch(self.record['profile'])):
                raise ValueError('passive epoch differs from its original owned profile/material selection')
        if 'runtime_stock_event_source' in self.record:
            if (selection != 'runtime_core' or not isinstance(self.record['runtime_stock_event_source'], str)
                    or self.record['runtime_stock_event_source'] != json.loads(self.record['profile']).get('stock_event_source')):
                raise ValueError('registered stock event source differs from its original profile')
        if 'runtime_event_source_root' in self.record:
            if (selection != 'runtime_core' or not isinstance(self.record['runtime_event_source_root'], str)
                    or self.record['runtime_event_source_root'] != json.loads(self.record['profile']).get('event_source_root')):
                raise ValueError('generic event source root differs from its original profile')
        if 'runtime_monitor_context' in self.record and (
                selection != 'runtime_core' or self.record['runtime_monitor_context'] is not True):
            raise ValueError('unknown original passive monitor context generation')
        if 'runtime_modal_clock' in self.record and (
                selection != 'runtime_core' or self.record['runtime_modal_clock'] is not True):
            raise ValueError('unknown original modal clock generation')
        if 'runtime_prepared_open_version' in self.record:
            from runtime_registered_open import PREPARED_VERSION
            if (selection != 'runtime_core' or type(self.record['runtime_prepared_open_version']) is not int
                    or self.record['runtime_prepared_open_version'] != PREPARED_VERSION):
                raise ValueError('unknown original named trigger generation')
        for window_field in ('runtime_big_event_window', 'runtime_letter_event_window'):
            if window_field in self.record and (
                    selection != 'runtime_core' or self.record[window_field] is not True
                    or 'runtime_event_source_root' not in self.record):
                raise ValueError(f'unknown original event window generation: {window_field}')
        if 'runtime_debug_generation' in self.record:
            from runtime_debug import CATALOG_GENERATION, INT32_CATALOG_GENERATION

            if (selection != 'runtime_core'
                    or self.record['runtime_debug_generation'] not in (CATALOG_GENERATION, INT32_CATALOG_GENERATION)):
                raise ValueError('unsupported original owned debug generation')
        if self.record["v"] == 3:
            if self.record.get("mode") != "owned_native" or {"initial_world", "saved_entry"} & set(self.record):
                raise ValueError("native entry needs its explicit version 3 mode; no historical conversion")
            validate_native_world(self.record["native_world"])
            if is_runtime_world(self.record['native_world']) and selection != 'runtime_core':
                raise ValueError('runtime native entry requires its explicit original core material selection')
            if selection == 'pfa1' and not is_pfa1_world(self.record['native_world']):
                raise ValueError('pfa1 material requires its explicit native world preset')
            if selection == 'runtime_core':
                if (set(self.record.get('runtime_sources', {})) != {'ck3rt_runtime'}
                        or 'pfa1_sources' in self.record
                        or self.record.get('native_exit', {}).get('carrier', {}).get('name') not in CORE_EXIT_CARRIERS
                        or not isinstance(self.record.get('native_repository'), dict)):
                    raise ValueError('runtime core requires its original core-only sources and exit material')
            elif is_pfa1_world(self.record['native_world']) and (
                    set(self.record.get('pfa1_sources', {})) != set(_pfa1_mod_targets('.'))
                    or self.record.get('native_exit', {}).get('carrier', {}).get('name') not in {'mouse-button-v1', 'mouse-button-v2'}
                    or not isinstance(self.record.get('native_repository'), dict)):
                raise ValueError('new pfa1 policy requires its original bound sources and mouse material')
        elif self.record["v"] == 2:
            if self.record.get("mode") != "owned_saved" or {"initial_world", "native_world"} & set(self.record):
                raise ValueError("owned saved entry needs its explicit version 2 mode")
            validate_saved_entry(self.record["saved_entry"])
        else:
            if self.record.get("mode", "owned_initial") != "owned_initial" or {"saved_entry", "native_world"} & set(self.record):
                raise ValueError("historical owned domain cannot acquire saved-entry permission")
            validate_initial_world(self.record["initial_world"])
        if "native_exit" in self.record:
            exit_material = self.record["native_exit"]
            if type(exit_material) is not dict:
                raise ValueError('invalid native exit material')
            version = exit_material.get('version')
            expected = ({'version', 'domain', 'executable', 'hud', 'carrier'} if version in APPLICATION_EXIT_CARRIERS.values() else
                        {'version', 'domain', 'baseline', 'template'}
                        | ({'shortcuts'} if version in {2, 3, 4} else set())
                        | ({'carrier'} if 'carrier' in exit_material else set()))
            if (self.record["v"] != 3 or set(exit_material) != expected
                    or type(version) is not int or version not in {1, 2, 3, 4, 5, 6}
                    or exit_material["domain"] != self.record["id"]):
                raise ValueError("native exit material belongs only to its original new native generation")
            if version in APPLICATION_EXIT_CARRIERS.values():
                if (selection != 'runtime_core' or self.entry_spec['game_version'] != '1.20.1.2'
                        or APPLICATION_EXIT_CARRIERS.get(_state_carrier(self.record['profile'], exit_material['carrier'])['name']) != version
                        or exit_material['executable'].get('sha256') != APPLICATION_EXIT_EXE_SHA256):
                    raise ValueError('Application.Quit material requires its original core and native engine')
            elif 'carrier' in exit_material:
                if exit_material['version'] in {3,4}:
                    _state_carrier(self.record['profile'], exit_material['carrier'])
                    version=exit_material['version']
                    if (exit_material['carrier']['name'] != {3:'state-callback-v3',4:'state-outcome-v4'}[version]
                            or exit_material['template']['sha256'] !=
                            {3:NATIVE_EXIT_STATE_SHA256,4:NATIVE_EXIT_OUTCOME_SHA256}[version]):
                        raise ValueError('state selection differs from its prepared template')
                else:
                    _mouse_carrier(self.record['profile'], exit_material['carrier'])
                    if (exit_material['version'] != 2 or exit_material['template']['sha256'] not in
                            {NATIVE_EXIT_MOUSE_SHA256,NATIVE_EXIT_MOUSE_OVERLAY_PREVIOUS_SHA256,
                             NATIVE_EXIT_MOUSE_PREVIOUS_SHA256,NATIVE_EXIT_MOUSE_LEGACY_SHA256}):
                        raise ValueError('mouse selection does not match its newly prepared template')
            elif exit_material['version'] in {3,4}:
                raise ValueError('state exit material has no original carrier')
        self.root = Path(self.record["root"])
        self.verify()

    @property
    def entry_key(self):
        return {1: "initial_world", 2: "saved_entry", 3: "native_world"}[self.record["v"]]

    @property
    def entry_spec(self):
        return self.record[self.entry_key]

    @classmethod
    def prepare(cls, path, base, *, profile_id, profile, repo, initial_world=None, saved_entry=None, native_world=None,
                exit_carrier=None, rendering_selection=None, material_selection=None):
        path, base, repo = Path(path), Path(base), Path(repo)
        if sum(value is not None for value in (initial_world, saved_entry, native_world)) != 1:
            raise ValueError("one explicit owned entry mode is required")
        if exit_carrier is not None and (type(exit_carrier) is not str
                or (exit_carrier != 'mouse-button-v1' and exit_carrier not in CORE_EXIT_CARRIERS) or native_world is None):
            raise ValueError('only explicit new native material can select an exit carrier')
        if native_world is not None:
            validate_native_world(native_world)
            if is_runtime_world(native_world) and material_selection != 'runtime_core':
                raise ValueError('runtime native entry requires explicit runtime_core material')
        else:
            (validate_saved_entry if saved_entry is not None else validate_initial_world)(saved_entry if saved_entry is not None else initial_world)
        if rendering_selection is not None and (native_world is None
                or rendering_selection != WINDOWED_DX11_SELECTIONS.get(native_world['game_version'])):
            raise ValueError('unsupported explicit rendering selection/version; no fallback')
        if material_selection is not None and (native_world is None
                or material_selection not in {'runtime_core', 'pfa1'}
                or material_selection == 'pfa1' and not is_pfa1_world(native_world)):
            raise ValueError('unsupported explicit native material selection; no fallback')
        if exit_carrier in CORE_EXIT_CARRIERS and CORE_EXIT_CARRIERS[exit_carrier] >= 3 and material_selection != 'runtime_core':
            raise ValueError('new state carrier requires the explicitly selected core material')
        if material_selection == 'runtime_core' and exit_carrier is not None and exit_carrier not in CORE_EXIT_CARRIERS:
            raise ValueError('exit carrier is unavailable for runtime core')
        if path.exists() or path.is_symlink():
            original = cls(path)  # Immutable original allocation; never allocate another after a lost return.
            if native_world is not None and (original.entry_key != "native_world" or original.entry_spec != native_world):
                raise ValueError("native preparation cannot reinterpret an existing domain")
            if exit_carrier is not None and original.record.get('native_exit', {}).get('carrier', {}).get('name') != exit_carrier:
                raise ValueError('existing material cannot migrate to another carrier')
            if rendering_selection is not None and original.record.get('rendering_contract', {}).get('selection') != rendering_selection:
                raise ValueError('existing material cannot migrate to selected rendering')
            original_selection = original.record.get('material_selection',
                'pfa1' if original.record['v'] == 3 and is_pfa1_world(original.entry_spec) else None)
            if material_selection is not None and original_selection != material_selection:
                raise ValueError('existing domain cannot migrate to another material selection')
            if ('runtime_passive_epoch' in original.record
                    and original.record['runtime_passive_epoch'] != _profile_passive_epoch(profile)):
                raise ValueError('existing domain cannot rebind its original passive epoch')
            return original
        if native_world is not None and (is_pfa1_world(native_world) or material_selection == 'runtime_core') and exit_carrier is None:
            exit_carrier = 'mouse-button-v2'  # New allocations only; existing records return above.
        token = uuid.uuid4().hex
        exit_version = CORE_EXIT_CARRIERS.get(exit_carrier, 2)
        carrier = ({'name': exit_carrier, 'nonce': uuid.uuid4().hex, 'context': _mouse_context(profile),
                    **({'epoch':_profile_passive_epoch(profile)} if exit_version >= 3 else
                       {'layout':'viewport-percent-v1'})} if exit_carrier is not None else None)
        root = base / token
        if not _launch_root_compatible(root):
            raise ValueError("owned userdata launch path must be absolute")
        if native_world is not None:
            core = material_selection == 'runtime_core'
            pfa1 = not core and is_pfa1_world(native_world)
            if core:
                import runtime_big_event_window as big_window
                import runtime_letter_event_window as letter_window
                from runtime_registered_open import VERSION as REGISTERED_OPEN_VERSION

                passive_epoch = _profile_passive_epoch(profile)
                profile_fields = json.loads(profile)
                stock_event_source = profile_fields.get('stock_event_source')
                event_source_root = profile_fields.get('event_source_root')
                registered_open_version = REGISTERED_OPEN_VERSION if stock_event_source is not None else None
                rendered = _runtime_material(repo, passive_epoch=passive_epoch, stock_event_source=stock_event_source,
                                             registered_open_version=registered_open_version,
                                             event_source_root=event_source_root,
                                             monitor_context=True, modal_clock=True,
                                             debug_event_ids=profile_fields.get('debug_event_ids'),
                                             big_window_original=_event_window_source(event_source_root, big_window),
                                             letter_window_original=_event_window_source(event_source_root, letter_window))
                targets = {'ck3rt_runtime': _prepare_runtime_material(repo, rendered=rendered)}
            elif pfa1:
                targets = _pfa1_mod_targets(repo)
            else:
                _plain(repo / "Yu Dynasty A Clutivation Empire/mod", directory=True)
                targets = {'ck3rt_runtime': repo / 'mods/ck3rt_runtime', 'yu': repo / 'Yu Dynasty A Clutivation Empire/mod'}
            native_gui = _native_gui(targets['ck3rt_runtime'] / 'gui')
            with ExitStack() as inputs:
                if pfa1:
                    pfa1_sources = _pfa1_source_leases(repo, inputs, exit_carrier=carrier['name'])
                elif core:
                    runtime_sources = _runtime_source_leases(repo, inputs, rendered=rendered)
                exit_binding = {'runtime_source': runtime_sources['ck3rt_runtime']} if exit_version in APPLICATION_EXIT_CARRIERS.values() else {}
                exit_sources, exit_content = _native_exit_sources(
                    repo, profile, inputs, version=exit_version, carrier=carrier, **exit_binding)
        base.mkdir(parents=True, exist_ok=True)
        _plain(base, directory=True)
        record = {"v": 1, "id": token, "phase": "ALLOCATING", "root": str(root),
                  "profile_id": profile_id, "profile": profile, "directories": {}, "files": {},
                  "continue_original": {"present": False}, "created_at_utc": datetime.now(timezone.utc).isoformat()}
        if native_world is not None:
            record.update(v=3, mode="owned_native", native_world=deepcopy(native_world), native_runtime_gui=native_gui,
                          native_exit={"version": exit_version, "domain": token, **exit_sources})
            if carrier is not None:
                record['native_exit']['carrier'] = carrier
            if material_selection is not None:
                record['material_selection'] = material_selection
            if core:
                from runtime_debug import CATALOG_GENERATION
                from runtime_registered_open import PREPARED_MANIFEST, PREPARED_VERSION

                record['runtime_passive_epoch'] = passive_epoch
                record['runtime_debug_generation'] = CATALOG_GENERATION
                record['runtime_monitor_context'] = True
                record['runtime_modal_clock'] = True
                if PREPARED_MANIFEST in runtime_sources['ck3rt_runtime']['files']:
                    record['runtime_prepared_open_version'] = PREPARED_VERSION
                if big_window.WINDOW in runtime_sources['ck3rt_runtime']['files']:
                    record['runtime_big_event_window'] = True
                if letter_window.WINDOW in runtime_sources['ck3rt_runtime']['files']:
                    record['runtime_letter_event_window'] = True
                if stock_event_source is not None:
                    record['runtime_stock_event_source'] = stock_event_source
                if event_source_root is not None:
                    record['runtime_event_source_root'] = event_source_root
            if pfa1 or core:
                record['runtime_sources' if core else 'pfa1_sources'] = runtime_sources if core else pfa1_sources
                record['native_repository'] = {'path': str(repo), 'identity': directory_identity(repo)}
                if carrier['name'] in CORE_EXIT_CARRIERS:
                    record['startup_console'] = deepcopy(PFA1_HUD_CONSOLE_CONTRACT)
        _save(path, record, create=True)  # Reserve allocation before making any domain object.
        root.mkdir()
        directories = ("", "logs", "save games", "mod")
        if native_world is not None:
            directories += ("mod/ck3rt_owned_exit", "mod/ck3rt_owned_exit/gui",
                            "mod/ck3rt_owned_exit/common", "mod/ck3rt_owned_exit/common/scripted_guis")
            if carrier is not None:
                directories += tuple(sorted(NATIVE_EXIT_MOUSE_DIRS))
        for name in directories:
            directory = root / name
            if name:
                directory.mkdir()
            record["directories"][name] = directory_identity(directory)
        from transport import PULSE
        content = {"dlc_load.json": json.dumps({"enabled_mods": ["mod/ck3rt_runtime.mod", "mod/yu.mod"], "disabled_dlcs": []}),
                   **{f"logs/{n}.log": "" for n in ("debug", "error", "game", "system")}}
        if rendering_selection is not None:
            content['pdx_settings.txt'] = WINDOWED_DX11_BYTES.decode('utf-8')
        if native_world is not None:
            mods = ['mod/' + name + '.mod' for name in targets]
            content["dlc_load.json"] = json.dumps({"enabled_mods": mods + ['mod/ck3rt_owned_exit.mod'], "disabled_dlcs": []})
            content["mod/ck3rt_owned_exit.mod"] = f'name="ck3rt_owned_exit_{token}"\npath="{(root / "mod/ck3rt_owned_exit").as_posix()}"\n'
            content.update({name: raw.decode("utf-8") for name, raw in
                            _native_exit_generated(token, exit_content, version=exit_version, carrier=carrier).items()})
        targets = (targets.items() if native_world is not None else
                   (("ck3rt_runtime", repo / "mods/ck3rt_runtime"), ("yu", repo / "Yu Dynasty A Clutivation Empire/mod")))
        for name, target in targets:
            _plain(target, directory=True)
            content[f"mod/{name}.mod"] = f'name="{name}"\npath="{target.as_posix()}"\n'
        for name, text in content.items():
            with (root / name).open("xb") as stream:
                raw = text.encode("utf-8")
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
                record["files"][name] = {"identity": _identity(stream), "sha256": hashlib.sha256(raw).hexdigest()}
                if name == 'pdx_settings.txt':record['files'][name]['bytes'] = len(raw)
        if rendering_selection is not None:
            record['rendering_contract'] = {'v':1,'selection':rendering_selection,'domain':token,'root':str(root),
                'root_identity':record['directories'][''],'game_version':native_world['game_version'],
                'mode':'windowed','renderer':'DX11','files':{'pdx_settings.txt':deepcopy(record['files']['pdx_settings.txt'])},
                'consumer_contract':{'game_version':native_world['game_version'],'source':'OWNED_PDX_SETTINGS_INPUT_V1',
                    'path':'pdx_settings.txt','precedence':'NOT_VERIFIED','effective_mode':'NOT_OBSERVED','effective_renderer':'NOT_OBSERVED'}}
        from transport import Transport, _slot_lock, _atomic_text
        bus = Transport(root, path.with_name(profile_id + '.transport.json'))
        with _slot_lock(bus.slot_path):
            bus.state = bus._load(locked=True)
            bus._save()
            _atomic_text(bus.request_path, PULSE)
        record['directories']['run'] = directory_identity(root / 'run')
        if native_world is not None and exit_version in {3, 4, 5, 6}:
            from native_exit_state import REQUEST_FILENAME as EXIT_REQUEST_FILENAME, IDLE as EXIT_IDLE
            with (root/'run'/EXIT_REQUEST_FILENAME).open('xb') as stream:
                stream.write(EXIT_IDLE.encode('utf-8'));stream.flush();os.fsync(stream.fileno())
        if 'startup_console' in record:
            # Establish the original empty shared slot before adding the immutable diagnostic.
            with (root / PFA1_HUD_CONSOLE_FILE).open('xb') as stream:
                raw = PFA1_HUD_CONSOLE_SCRIPT.encode('utf-8')
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
                record['files'][PFA1_HUD_CONSOLE_FILE] = {'identity': _identity(stream),
                                                       'sha256': hashlib.sha256(raw).hexdigest()}
        if saved_entry is not None:
            record.update(v=2, mode="owned_saved", saved_entry=deepcopy(saved_entry))
            with ExitStack() as inputs:
                fixture = _plain(Path(saved_entry["fixture"]["path"]))
                if fixture.suffix.lower() != ".ck3":
                    raise ValueError("saved-entry specimen must be one explicit game-produced .ck3 object")
                source = inputs.enter_context(open_file(fixture))
                from snapshots import MAX_CONTAINER_BYTES
                raw = source.read(MAX_CONTAINER_BYTES + 1)
                if len(raw) > MAX_CONTAINER_BYTES or hashlib.sha256(raw).hexdigest() != saved_entry["fixture"]["sha256"]:
                    raise ValueError("saved-entry source exceeds the bound or differs from its immutable specimen")
                meta = inspect_snapshot(fixture, profile_id, profile, expected_sha256=saved_entry["fixture"]["sha256"])
                if any(meta[key] != saved_entry[key] for key in ("game_version", "save_game_version", "game_date")):
                    raise ValueError("saved-entry specimen version/date differs from the bound current Yu world")
                template = inputs.enter_context(open_file(Path(saved_entry["continue_template"]["path"])))
                planned = _bytes(template)
                doc = _json(planned)
                if (hashlib.sha256(planned).hexdigest() != saved_entry["continue_template"]["sha256"]
                        or not isinstance(doc, dict) or doc.get("title") != fixture.stem or "filename" in doc):
                    raise ValueError("saved entry needs the exact title-only game-produced Continue template; filename schemas remain unqualified")
                record["specimen"] = {"path": str(fixture), "identity": _identity(source), "sha256": meta["source_sha256"],
                                      "bytes": len(raw), "metadata": meta,
                                      "template_identity": _identity(template)}
                record["startup"] = {}
                for key, target, data in (("save", root / "save games" / fixture.name, raw),
                                          ("continue", root / "continue_game.json", planned)):
                    with target.open("xb") as stream:
                        stream.write(data)
                        stream.flush()
                        os.fsync(stream.fileno())
                        record["startup"][key] = {"path": str(target), "identity": _identity(stream), "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
                record["startup"]["continue"]["raw"] = base64.b64encode(planned).decode("ascii")
        elif native_world is None:
            record["initial_world"] = deepcopy(initial_world)
        record["phase"] = "PREPARED"
        _save(path, record)
        return cls(path)

    def _mod_leases(self, handles):
        raw = {}
        sources = (self.record.get('runtime_sources') if self.record.get('material_selection') == 'runtime_core'
                   else self.record.get('pfa1_sources') if self.record['v'] == 3 and is_pfa1_world(self.entry_spec) else None)
        names = (('dlc_load.json',) + tuple('mod/' + name + '.mod' for name in sources)
                 if sources is not None else ("dlc_load.json", "mod/ck3rt_runtime.mod", "mod/yu.mod"))
        if "native_exit" in self.record:
            version = self.record['native_exit']['version']
            names += ("mod/ck3rt_owned_exit.mod",)
            if version in APPLICATION_EXIT_CARRIERS.values():
                from native_exit_application import PAYLOAD_PATHS
                names += tuple(sorted(PAYLOAD_PATHS))
            else:
                names += (NATIVE_EXIT_GUI,)
            if version in {3,4}:
                from native_exit_state import PAYLOAD_PATHS
                names += tuple(sorted(PAYLOAD_PATHS - {NATIVE_EXIT_GUI}))
            if self.record["native_exit"]["version"] == 2:
                names += tuple(sorted(NATIVE_EXIT_EXTRA))
                if 'carrier' in self.record['native_exit']:
                    names += tuple(sorted(NATIVE_EXIT_MOUSE_FILES))
        if 'startup_console' in self.record:
            names += (PFA1_HUD_CONSOLE_FILE,)
        for name in names:
            stream = handles.enter_context(open_file(self.root / name))
            if name == 'mod/ck3rt_owned_exit/gui/hud.gui':
                raw[name] = _bytes(stream, limit=1 << 20)
            else:
                raw[name] = _bytes(stream)
            if (_identity(stream) != self.record["files"][name]["identity"]
                    or hashlib.sha256(raw[name]).hexdigest() != self.record["files"][name]["sha256"]):
                raise ValueError("bound Runtime/Yu Mod preparation changed")
        return raw

    def native_material_leases(self, handles, *, empty=False, prepared_core=False):
        self.verify()
        gui = self.record["native_runtime_gui"]
        raw = self._mod_leases(handles)
        target = Path(gui["path"]).parent.as_posix()
        if (raw["mod/ck3rt_runtime.mod"] != f'name="ck3rt_runtime"\npath="{target}"\n'.encode("utf-8")
                or _native_gui(Path(gui["path"])) != gui):
            raise ValueError("native Runtime GUI source differs from its original preparation")
        if "native_exit" in self.record:
            version = self.record["native_exit"]["version"]
            carrier = self.record['native_exit'].get('carrier')
            core = self.record.get('material_selection') == 'runtime_core'
            pfa1 = not core and is_pfa1_world(self.entry_spec)
            repo = (Path(self.record['native_repository']['path']) if pfa1 or core else Path(gui['path']).parents[2])
            if pfa1 or core:
                bound = self.record['runtime_sources' if core else 'pfa1_sources']
                if core and prepared_core:
                    # Live qualification re-leases the original adopted files within the actor window.
                    original = bound['ck3rt_runtime']
                    inventory = {path: item['sha256'] for path, item in original['files'].items()}
                    target = _runtime_material_directory(repo, inventory)
                    actual = _material_source_leases({'ck3rt_runtime': target}, None,
                                                     handles, label='runtime core',
                                                     prepared_core_files=original['files'])
                elif core:
                    import runtime_big_event_window as big_window
                    import runtime_letter_event_window as letter_window
                    from runtime_debug import INT32_CATALOG_GENERATION
                    from runtime_registered_open import LEGACY_PREPARED_VERSION, bound_version as registered_open_version

                    event_source_root = self.record.get('runtime_event_source_root')
                    big_window_original = (_event_window_source(event_source_root, big_window, required=True)
                                           if self.record.get('runtime_big_event_window') else None)
                    letter_window_original = (_event_window_source(event_source_root, letter_window, required=True)
                                              if self.record.get('runtime_letter_event_window') else None)
                    actual = _runtime_source_leases(
                        repo, handles, passive_epoch=self.record.get('runtime_passive_epoch'),
                        stock_event_source=self.record.get('runtime_stock_event_source'),
                        event_source_root=event_source_root,
                        monitor_context=self.record.get('runtime_monitor_context', False),
                        modal_clock=self.record.get('runtime_modal_clock', False),
                        debug_event_ids=json.loads(self.record['profile']).get('debug_event_ids'),
                        prepared_open_version=self.record.get('runtime_prepared_open_version', LEGACY_PREPARED_VERSION),
                        big_window_original=big_window_original,
                        letter_window_original=letter_window_original,
                        debug_generation=self.record.get('runtime_debug_generation', INT32_CATALOG_GENERATION),
                        registered_open_version=registered_open_version(bound['ck3rt_runtime']['files']))
                else:
                    actual = _pfa1_source_leases(repo, handles, exit_carrier=carrier['name'])
                if (directory_identity(repo) != self.record['native_repository']['identity']
                        or actual != bound):
                    raise ValueError('original selected material source objects changed')
                for name, item in bound.items():
                    if raw['mod/' + name + '.mod'] != f'name="{name}"\npath="{Path(item["path"]).as_posix()}"\n'.encode('utf-8'):
                        raise ValueError('selected mount differs from its original source binding')
            exit_binding = {'runtime_source': bound['ck3rt_runtime']} if version in APPLICATION_EXIT_CARRIERS.values() else {}
            sources, content = _native_exit_sources(
                repo, self.record["profile"], handles, version=version, carrier=carrier, **exit_binding)
            generated = _native_exit_generated(self.record['id'], content, version=version, carrier=carrier)
            if ({"version": version, "domain": self.record["id"], **sources,
                 **({'carrier': carrier} if carrier is not None else {})} != self.record["native_exit"]
                    or any(raw[name] != expected for name, expected in generated.items())
                    or raw["mod/ck3rt_owned_exit.mod"] != f'name="ck3rt_owned_exit_{self.record["id"]}"\npath="{(self.root / "mod/ck3rt_owned_exit").as_posix()}"\n'.encode("utf-8")
                    or raw["dlc_load.json"] != json.dumps({"enabled_mods":
                        (['mod/' + name + '.mod' for name in (_pfa1_mod_targets(repo) if pfa1 else bound)]
                         if pfa1 or core else ['mod/ck3rt_runtime.mod', 'mod/yu.mod'])
                        + ['mod/ck3rt_owned_exit.mod'], "disabled_dlcs": []}).encode("utf-8")):
                raise ValueError("native exit source/generation/mount differs from its original preparation")
        if empty and (list((self.root / "save games").iterdir())
                      or self.continue_state() != self.record["continue_original"]):
            raise ValueError("native entry requires the original empty Save namespace and absent Continue")

    def startup_leases(self, handles, *, delete=False):
        """Only the two originally published objects, held against sharing/replacement."""
        self.verify()
        startup = self.record["startup"]
        from snapshots import MAX_CONTAINER_BYTES
        if (set(startup) != {"save", "continue"}
                or any(type(startup[key].get("bytes")) is not int or not 0 < startup[key]["bytes"] <= bound
                       or startup[key].get("sha256") != self.entry_spec[spec_key]["sha256"]
                       for key, bound, spec_key in (("save", MAX_CONTAINER_BYTES, "fixture"), ("continue", MAX_CONTINUE, "continue_template")))):
            raise ValueError("startup receipt differs from its bounded immutable input specification")
        target = Path(startup["save"]["path"])
        if (target.parent != self.root / "save games" or target.name != Path(self.entry_spec["fixture"]["path"]).name
                or startup["continue"]["path"] != str(self.root / "continue_game.json")
                or list((self.root / "save games").iterdir()) != [target]):
            raise ValueError("startup namespace is foreign or changed; preserve every object")
        leases = {}
        for key in ("save", "continue"):
            expected = startup[key]
            stream = handles.enter_context(open_file(Path(expected["path"]), delete=delete))
            raw = stream.read(expected["bytes"] + 1)
            if (_identity(stream) != expected["identity"] or len(raw) != expected["bytes"]
                    or hashlib.sha256(raw).hexdigest() != expected["sha256"]
                    or key == "continue" and raw != base64.b64decode(expected["raw"], validate=True)):
                raise ValueError("startup object/full bytes differ from their original publication")
            leases[key] = stream
        return leases

    def verify(self):
        if self.root.name != self.record["id"]:
            raise ValueError("owned root changed")
        directories = {"", "run", "logs", "save games", "mod"}
        if "native_exit" in self.record:
            directories |= NATIVE_EXIT_DIRS
            if self.record['native_exit']['version'] in {3, 4, 5, 6}:
                directories |= NATIVE_EXIT_EXTRA_DIRS | NATIVE_EXIT_MOUSE_DIRS
            if self.record["native_exit"]["version"] == 2:
                directories |= NATIVE_EXIT_EXTRA_DIRS
                if 'carrier' in self.record['native_exit']:
                    directories |= NATIVE_EXIT_MOUSE_DIRS
        for name, identity in self.record["directories"].items():
            if name not in directories or directory_identity(self.root / name) != identity:
                raise ValueError("owned directory was replaced; preserve its owner")
        if set(self.record["directories"]) != directories:
            raise ValueError("incomplete owned directory identities")
        console = self.record.get('startup_console')
        if console is not None:
            if (console != PFA1_HUD_CONSOLE_CONTRACT or self.record['v'] != 3
                    or not (is_pfa1_world(self.entry_spec) or self.record.get('material_selection') == 'runtime_core')
                    or self.record.get('native_exit', {}).get('carrier', {}).get('name') not in CORE_EXIT_CARRIERS
                    or self.record['files'].get(PFA1_HUD_CONSOLE_FILE, {}).get('sha256') != console['sha256']):
                raise ValueError('original startup console contract/material changed')
        elif PFA1_HUD_CONSOLE_FILE in self.record['files']:
            raise ValueError('startup console material has no original contract')
        selected=self.record.get('rendering_contract')
        if selected is not None:
            version=self.entry_spec.get('game_version');selection=WINDOWED_DX11_SELECTIONS.get(version)
            expected={'v':1,'selection':selection,'domain':self.record['id'],'root':str(self.root),
                'root_identity':self.record['directories'][''],'game_version':version,'mode':'windowed','renderer':'DX11',
                'files':{'pdx_settings.txt':self.record['files'].get('pdx_settings.txt')},
                'consumer_contract':{'game_version':version,'source':'OWNED_PDX_SETTINGS_INPUT_V1','path':'pdx_settings.txt',
                    'precedence':'NOT_VERIFIED','effective_mode':'NOT_OBSERVED','effective_renderer':'NOT_OBSERVED'}}
            file=selected.get('files',{}).get('pdx_settings.txt')
            if (self.entry_key!='native_world' or selection is None
                    or selected!=expected or type(file) is not dict or file.get('bytes')!=len(WINDOWED_DX11_BYTES)
                    or file.get('sha256')!=hashlib.sha256(WINDOWED_DX11_BYTES).hexdigest()):
                raise ValueError('selected rendering metadata/version/root/content binding changed')
        elif 'pdx_settings.txt' in self.record.get('files',{}):
            raise ValueError('recorded settings input has no original rendering selection')

    @contextmanager
    def rendering_input_lease(self):
        """Dedicated input lease; the original held-release caller must hand it off before resume."""
        self.verify()
        if self.record.get('rendering_contract') is None:
            yield None,None
            return
        with open_file(self.root/'pdx_settings.txt') as stream:
            receipt=self.verify_rendering_stream(stream)
            yield stream,receipt

    def verify_rendering_stream(self,stream):
        expected=self.record['files']['pdx_settings.txt'];raw=_bytes(stream)
        current=_plain(self.root/'pdx_settings.txt').stat()
        if (stream.closed or _identity(stream)!=expected['identity'] or [current.st_dev,current.st_ino]!=expected['identity']
                or raw!=WINDOWED_DX11_BYTES or len(raw)!=expected['bytes']
                or hashlib.sha256(raw).hexdigest()!=expected['sha256']):
            raise ValueError('original selected rendering input missing/changed/foreign; no Game effect')
        return {'v':1,'selection':self.record['rendering_contract']['selection'],'material':deepcopy(self.record['rendering_contract']),
            'identity':_identity(stream),'sha256':expected['sha256'],'bytes':len(raw),'validated_at_utc':datetime.now(timezone.utc).isoformat(),
            'state':'LEASE_HELD','effective_mode':'NOT_OBSERVED','effective_renderer':'NOT_OBSERVED'}

    def rendering_observation(self):
        """A bounded post-handoff observation, never a rebind or renderer acknowledgement."""
        if self.record.get('rendering_contract') is None:return None
        result={'observed_at_utc':datetime.now(timezone.utc).isoformat(),'effective_mode':'NOT_OBSERVED','effective_renderer':'NOT_OBSERVED'}
        try:
            with _plain(self.root/'pdx_settings.txt').open('rb') as stream:
                raw=stream.read(65537);identity=_identity(stream)
            if len(raw)>65536:raise ValueError('owned settings observation exceeds 64 KiB')
            original=self.record['files']['pdx_settings.txt']
            result.update(identity=identity,sha256=hashlib.sha256(raw).hexdigest(),bytes=len(raw),
                state='UNCHANGED_PREPARED_INPUT' if identity==original['identity'] and raw==WINDOWED_DX11_BYTES else 'CHANGED_AFTER_HANDOFF')
        except (OSError,ValueError) as error:result.update(state='UNREADABLE_AFTER_HANDOFF',error=repr(error))
        return result

    def qualify(self, request, launch, source, *, entry=False):
        from transport import LocalActor, Binding, _qualified_actor_source
        from observation import _generation
        self.verify()
        binding = Binding(*(request[k] for k in ("run_id", "branch_id", "observation_id", "epoch")))
        actor = LocalActor(binding, "character", source["identity_probe"]["player"]["id"], request["request_id"], "telemetry")
        actual = _qualified_actor_source(request, actor)
        if (actual["identity_probe"] != source["identity_probe"] or launch.get("phase") != "PROCESS_CREATED"
                or launch.get("userdata") != {"root": str(self.root), "id": self.record["id"], "identity": self.record["directories"][""]}
                or any(key in launch for key in ("terminal", "error", "cleanup_pending", "cleanup_errors"))
                or not launch.get("created_filetime") or not launch.get("pid")):
            raise ValueError("same original child has not adopted the owned run/world")
        debug = _plain(self.root / "logs/debug.log")
        from transport import PULSE
        if (_generation(debug.stat()) != actual["log_generation"]
                or debug.stat().st_mtime < datetime.fromisoformat(launch["intent_at_utc"]).timestamp()
                or _plain(self.root / "run/ck3rt_request.txt").read_text(encoding="utf-8") != PULSE):
            raise ValueError("fresh owned log/run adoption evidence is missing")
        if self.record["v"] in {2, 3}:
            from cold_start import installed_game_version
            typed = actual["typed_fields"]
            if entry:
                validate_entry_world(self.entry_spec, typed)
            if (typed.get("player_character") != typed.get("root_character")
                    or installed_game_version(launch["exe"]) != self.entry_spec["game_version"]):
                route = "native-world" if self.record["v"] == 3 else "saved-entry"
                raise ValueError(f"{route} adoption requires current .4 and fresh typed player/ROOT/date")
            with ExitStack() as handles:
                if self.record["v"] == 3:
                    self.native_material_leases(handles, prepared_core=not entry)
                else:
                    self._mod_leases(handles)
        return {"domain": self.record["id"], "root_identity": self.record["directories"][""],
                "launch": deepcopy(launch), "probe": deepcopy(request), "source": deepcopy(actual),
                "qualified_at_utc": datetime.now(timezone.utc).isoformat()}

    def reserve(self, intent):
        self.verify()
        target = self.root / "save games" / (CHECKPOINT_NAME + ".ck3")
        raw = ("CK3RT OWNED NON-SAVE RESERVATION " + intent).encode("ascii")
        with target.open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
            identity = _identity(stream)
        return {"path": str(target), "original_present": False, "identity": identity,
                "bytes": base64.b64encode(raw).decode("ascii"), "reserved_at_utc": datetime.now(timezone.utc).isoformat()}

    def native_namespace(self, reservation=None, *, acquire=False, recipe=None):
        """Bind an empty owned namespace; never create or nominate a native save name."""
        self.verify()
        directory = self.root / 'save games'
        identity = directory_identity(directory)
        if recipe == 'runtime-owned-native-v2':
            if reservation is not None and (reservation.get('directory') != str(directory)
                    or reservation.get('identity') != identity
                    or not isinstance(reservation.get('original_entries'), list)
                    or any(not isinstance(name, str) or Path(name).name != name
                           for name in reservation['original_entries'])
                    or len(set(reservation['original_entries'])) != len(reservation['original_entries'])):
                raise ValueError('native Save namespace/preimage changed')
            entries = list(directory.iterdir())
            if not acquire:
                if reservation is not None:
                    if sorted(path.name for path in entries) != sorted(reservation['original_entries']):
                        raise ValueError('native Save namespace changed before original issuance')
                    return deepcopy(reservation)
                return {'directory': str(directory), 'identity': identity,
                        'original_entries': sorted(path.name for path in entries),
                        'reserved_at_utc': datetime.now(timezone.utc).isoformat()}
            if reservation is None:
                raise ValueError('native Save acquisition requires its original namespace preimage')
            previous = set(reservation['original_entries'])
            candidates = [path for path in entries if path.name not in previous and path.suffix.lower() == '.ck3']
            if not candidates:
                raise FileNotFoundError('original native Save has not produced a new owned artifact')
            if len(candidates) != 1:
                raise ValueError('new native Save artifacts are ambiguous; preserve every object')
            return _plain(candidates[0])
        if recipe not in (None, 'native-default-local-v1'):
            raise ValueError('unknown native Save recipe; preserve the original namespace')
        if reservation is not None and (reservation.get('directory') != str(directory)
                or reservation.get('identity') != identity or reservation.get('original_entries') != []):
            raise ValueError('native Save namespace/preimage changed')
        entries = list(directory.iterdir())
        if not acquire:
            if entries:
                raise ValueError('native default Save requires the original empty owned namespace')
            return {'directory': str(directory), 'identity': identity, 'original_entries': [],
                    'reserved_at_utc': datetime.now(timezone.utc).isoformat()}
        if not entries:
            raise FileNotFoundError('original native Save has not produced an owned artifact')
        if len(entries) != 1 or entries[0].suffix.lower() != '.ck3':
            raise ValueError('native Save namespace is ambiguous; preserve every object')
        _plain(entries[0])
        return entries[0]

    def continue_state(self):
        self.verify()
        target = self.root / "continue_game.json"
        if not target.exists() and not target.is_symlink():
            return {"present": False}
        with open_file(target) as stream:
            return {"present": True, "identity": _identity(stream), "bytes": base64.b64encode(_bytes(stream)).decode("ascii")}

    def continue_effect(self, original, *, issued_at, acquired_at, native_artifact=None, recipe=None):
        if recipe not in (None, 'native-default-local-v1', 'runtime-owned-native-v2'):
            raise ValueError('unknown Continue effect recipe')
        actual = self.continue_state()
        if actual == original:
            return {"original": original, "actual": actual, "effect": "unchanged"}
        if not actual.get("present") or original.get("present") and recipe != 'runtime-owned-native-v2':
            raise ValueError("unexpected original Continue change; no guessed attribution")
        raw = base64.b64decode(actual["bytes"], validate=True)
        doc = _json(raw)
        stamp = datetime.fromtimestamp((self.root / "continue_game.json").stat().st_mtime, timezone.utc)
        title = CHECKPOINT_NAME if native_artifact is None else Path(native_artifact).stem
        filename_ok = 'filename' not in doc if isinstance(doc, dict) else False
        if native_artifact is not None and isinstance(doc, dict) and 'filename' in doc:
            target = Path(native_artifact)
            if target.parent != self.root / 'save games':
                raise ValueError('Continue attribution needs the original owned artifact')
            filename_ok = doc['filename'] in {target.name, str(target), target.as_posix()}
        if (not isinstance(doc, dict) or doc.get("title") != title or not filename_ok
                or not datetime.fromisoformat(issued_at) <= stamp <= datetime.fromisoformat(acquired_at)):
            raise ValueError("new Continue is not attributable to the original fixed checkpoint")
        return {"original": original, "actual": actual,
                "effect": "owned_updated" if original.get('present') else "owned_new"}


class OwnedContinue(Continue):
    """One explicit owned entry with the original absent Continue restoration target."""

    def __init__(self, directory, domain, exe, *, binding):
        self.domain = domain
        self._rendering_association = None
        self._rendering_stream = None
        self._rendering_handoff_spent = False
        super().__init__(directory, domain.root, exe, binding=binding,
                         **{domain.entry_key: domain.entry_spec})

    def guard_launch(self):
        super().guard_launch()
        if not _launch_root_compatible(self.domain.root):
            raise ValueError("owned userdata launch path must be absolute")

    def verify_owner(self, record, *, historical=False):
        super().verify_owner(record, historical=historical)
        self.domain.verify()
        if record.get("userdata") != {"root": str(self.user_dir), "id": self.domain.record["id"],
                                      "identity": self.domain.record["directories"][""]}:
            raise ValueError("owned launch userdata differs from its actual preparation")
        if self.domain.record.get('rendering_contract') is not None:
            receipt=(self.transaction or {}).get('rendering_input') or {}
            original=self.domain.record['files']['pdx_settings.txt']
            if (receipt.get('selection')!=self.domain.record['rendering_contract']['selection'] or receipt.get('material')!=self.domain.record['rendering_contract']
                    or any(receipt.get(key)!=original[key] for key in ('identity','sha256','bytes'))
                    or receipt.get('state') not in {'LEASE_HELD','HANDOFF_CLAIMED','HANDED_OFF_BEFORE_RESUME'}
                    or record.get('rendering_input')!=receipt):
                raise ValueError('original rendering handoff owner/receipt changed; no rebind')

    def bind_rendering_association(self,association):
        """Only the exact selected canonical held-creation object can hand off settings."""
        if self.domain.record.get('rendering_contract') is None:return
        import owned_observation
        if (self._rendering_association is not None or type(association) is not owned_observation.Association
                or association.preparation is not self or association.selected.get('v')!=5
                or association.selected.get('binding')!=self.binding
                or association.selected.get('game_hiding',{}).get('rendering')!=self.domain.record['rendering_contract']):
            raise ValueError('rendering handoff requires the original selected held Association')
        self._rendering_association=association

    def bind_managed_launch(self, boundary):
        """Select the canonical lifecycle boundary, not an observer certificate."""
        import cold_start
        if (type(boundary) is not cold_start.ManagedLaunch or boundary.preparation is not self
                or self._rendering_association is not None):
            raise ValueError('managed launch requires its original canonical preparation')
        self._rendering_association = boundary

    def handoff_managed_rendering(self, record, save):
        import cold_start
        boundary = self._rendering_association
        if type(boundary) is not cold_start.ManagedLaunch or boundary.preparation is not self:
            raise ValueError('managed rendering has no original launch boundary')
        return self._handoff_rendering(record, save, 'managed_launch')

    def handoff_rendering(self,record,save):
        return self._handoff_rendering(record,save,'owned_observation')

    def _handoff_rendering(self,record,save,state_key):
        if self.domain.record.get('rendering_contract') is None:return None
        import time
        association=self._rendering_association
        if (self._rendering_handoff_spent or association is None or self._rendering_stream is None
                or record is not self._rendering_record or record['desktop']!=self.owner['attempt']
                or record.get(state_key,{}).get('state')!='RELEASE_CLAIMED'
                or time.monotonic()>=association.deadline):
            raise ValueError('original rendering handoff unavailable/spent/expired; no resume')
        self.domain.verify_rendering_stream(self._rendering_stream)
        self._rendering_handoff_spent=True
        receipt=deepcopy(self.transaction['rendering_input'])
        receipt.update(state='HANDOFF_CLAIMED',claimed_at_utc=datetime.now(timezone.utc).isoformat())
        self.transaction['rendering_input']=receipt;record['rendering_input']=deepcopy(receipt)
        _save(self.transaction_path,self.transaction);save()
        self._rendering_stream.close()
        receipt.update(state='HANDED_OFF_BEFORE_RESUME',handed_off_at_utc=datetime.now(timezone.utc).isoformat(),input_lease_closed=True)
        self.transaction['rendering_input']=receipt;record['rendering_input']=deepcopy(receipt)
        _save(self.transaction_path,self.transaction);save()
        return deepcopy(receipt)

    def summary(self):
        result=super().summary()
        if self.domain.record.get('rendering_contract') is not None:
            result.update(rendering_input=deepcopy((self.transaction or {}).get('rendering_input')),
                rendering_observation=deepcopy((self.transaction or {}).get('rendering_observation')),
                effective_renderer='NOT_OBSERVED',effective_display_mode='NOT_OBSERVED')
        return result

    @contextmanager
    def prepare(self, record, record_path):
        self.guard_launch()
        self.domain.verify()
        saved = self.saved_entry is not None
        if not saved and self.domain.continue_state() != self.domain.record["continue_original"]:
            raise ValueError("initial Continue absence changed before creation")
        self.owner = {"v": 1, "user_dir": str(self.user_dir), "exe": self.exe, "attempt": record["desktop"]}
        self.transaction = {"owner": self.owner, "mode": self.domain.record.get("mode", "owned_initial"), "phase": "ORIGINAL_SAVED",
                            "spec": self.spec, "binding": self.binding, "continue_original": self.domain.record["continue_original"]}
        with ExitStack() as handles:
            if self.domain.record.get('rendering_contract') is not None:
                if self._rendering_association is None:
                    raise ValueError('selected rendering needs the canonical held-release handoff; no unguarded launch')
                self._rendering_stream,receipt=handles.enter_context(self.domain.rendering_input_lease())
                self._rendering_record=record
                self.transaction['rendering_input']=receipt;record['rendering_input']=deepcopy(receipt)
            if saved or self.native_world is not None:
                import cold_start
                if cold_start.installed_game_version(self.exe) != self.spec["game_version"]:
                    route = "native-world" if self.native_world is not None else "saved-entry"
                    raise ValueError(f"new {route} creation requires the bound current .4 executable")
                if saved:
                    self.domain.startup_leases(handles)
                else:
                    self.domain.native_material_leases(handles, empty=True)
            else:
                self._initial_gui_leases(handles)
            _save(self.transaction_path, self.transaction, create=True)
            _save(self.owner_path, self.owner, create=not self.owner_path.exists())
            self.owner_committed = True
            record.update(bootstrap_owner=str(self.owner_path),
                          userdata={"root": str(self.user_dir), "id": self.domain.record["id"],
                                    "identity": self.domain.record["directories"][""]})
            record[self.domain.entry_key] = {"spec": self.spec, "binding": self.binding}
            import cold_start
            largest = {**record, "phase": "PROCESS_CREATED_UNVERIFIED", "process_created": True,
                       "session": 2**32-1, "pid": 2**32-1, "tid": 2**32-1,
                       "created_filetime": 2**64-1, "cleanup_pending": True}
            if len(json.dumps(largest).encode('utf-8')) > cold_start.MAX_RECORD_BYTES:
                raise ValueError('owned initial-world creation record exceeds its recovery bound; no Native creation')
            self.transaction["phase"] = "PREPARED"
            _save(self.transaction_path, self.transaction)
            yield

    @contextmanager
    def binding_lease(self):
        self.domain.verify()
        if self.domain.record.get('rendering_contract') is not None:
            receipt=self.transaction.get('rendering_input') or {}
            if receipt.get('state')=='LEASE_HELD' and self._rendering_stream is not None:
                self.domain.verify_rendering_stream(self._rendering_stream)
            elif receipt.get('state')=='HANDED_OFF_BEFORE_RESUME':
                self.transaction['rendering_observation']=self.domain.rendering_observation()
                _save(self.transaction_path,self.transaction)
            else:raise ValueError('original rendering handoff is missing/uncertain; no material rebind')
        if self.saved_entry is None and self.domain.continue_state() != self.transaction["continue_original"]:
            raise ValueError("owned Continue changed before initial binding")
        with ExitStack() as handles:
            if self.saved_entry is not None:
                if self.transaction.get("startup_handoff") or self.transaction.get("startup_retirement"):
                    raise ValueError("startup input claim cannot be rebound or replayed")
                leases = self.domain.startup_leases(handles)
                yield leases["continue"], base64.b64decode(self.domain.record["startup"]["continue"]["raw"], validate=True)
            else:
                if self.native_world is not None:
                    self.domain.native_material_leases(handles, empty=True)
                else:
                    self._initial_gui_leases(handles)
                yield None, b""

    def retire_startup(self, key, qualification=None):
        """Durable once-only exact-object disposal; a partial/failed claim never replays."""
        if self.saved_entry is None or key not in {"startup_handoff", "startup_retirement"}:
            raise ValueError("only an explicitly owned saved entry has startup inputs")
        if _read_json(self.transaction_path) != self.transaction:
            raise ValueError("startup input owner journal changed; preserve it")
        previous = self.transaction.get(key)
        if previous is not None:
            return deepcopy(previous) if previous.get("phase") == "COMPLETE" else {**deepcopy(previous), "phase": "UNKNOWN"}
        if self.transaction.get("startup_handoff") or self.transaction.get("startup_retirement"):
            raise ValueError("another startup disposal claim is unresolved; no second route")
        if key == "startup_handoff":
            if not isinstance(qualification, dict):
                raise ValueError("startup handoff needs the original qualified action0, not a ready certificate")
            self.verify_owner(qualification["launch"])
            actual = self.domain.qualify(qualification["probe"], qualification["launch"], qualification["source"], entry=True)
            if (actual["domain"] != qualification.get("domain") or actual["root_identity"] != qualification.get("root_identity")
                    or any(actual["source"].get(field) != qualification["source"].get(field)
                           for field in ("evidence_binding", "identity_probe", "typed_fields", "log_generation"))):
                raise ValueError("startup handoff qualification changed before its claim")
        result = {"phase": "CLAIMED", "owner": deepcopy(self.owner), "dispose_requested": [],
                  "qualification": deepcopy(qualification), "claimed_at_utc": datetime.now(timezone.utc).isoformat()}
        self.transaction[key] = result
        _save(self.transaction_path, self.transaction)  # A crash from this point is a non-replayable claim.
        try:
            with ExitStack() as handles:
                leases = self.domain.startup_leases(handles, delete=True)
                for name in ("save", "continue"):
                    _dispose_file(leases[name])
                    result["dispose_requested"].append(name)
                    _save(self.transaction_path, self.transaction)
            if list((self.user_dir / "save games").iterdir()) or self.domain.continue_state() != self.transaction["continue_original"]:
                raise ValueError("startup disposal is not observed as empty/absent; preserve unresolved ownership")
            result.update(phase="COMPLETE", completed_at_utc=datetime.now(timezone.utc).isoformat(),
                          namespace=self.domain.native_namespace(), continue_state=self.domain.continue_state())
        except (OSError, ValueError, TypeError, KeyError) as exc:
            result.update(phase="UNKNOWN", error=f"{type(exc).__name__}: {exc}")
        _save(self.transaction_path, self.transaction)
        return deepcopy(result)

    @staticmethod
    def _continue_digest(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                         allow_nan=False).encode('utf-8')).hexdigest()

    @staticmethod
    def _continue_transition(effect):
        if type(effect) is not dict or set(effect) != {'original', 'actual', 'effect'}:
            raise ValueError('unsupported Continue effect')
        for state in (effect['original'], effect['actual']):
            if type(state) is not dict or type(state.get('present')) is not bool:
                raise ValueError('Continue state is malformed')
            if state['present']:
                identity = state.get('identity')
                if (set(state) != {'present', 'identity', 'bytes'} or type(identity) is not list
                        or len(identity) != 2 or any(type(part) is not int or part < 0 for part in identity)
                        or not identity[1] or type(state['bytes']) is not str
                        or len(base64.b64decode(state['bytes'], validate=True)) > MAX_CONTINUE):
                    raise ValueError('Continue object identity/bytes are malformed')
            elif set(state) != {'present'}:
                raise ValueError('absent Continue state is malformed')
        original, actual, kind = effect['original'], effect['actual'], effect['effect']
        if not ((kind == 'unchanged' and original == actual)
                or (kind == 'owned_new' and not original['present'] and actual['present'])
                or (kind == 'owned_updated' and original['present'] and actual['present'] and original != actual)):
            raise ValueError('Continue effect has no supported attributable transition')

    def _checked_continue_effect(self):
        effect = self.transaction.get('continue_effect')
        history = self.transaction.get('continue_effect_history')
        head = self.transaction.get('continue_effect_history_sha256')
        if effect is None:
            if history is not None or head is not None:
                raise ValueError('Continue history has no committed effect')
            return None
        self._continue_transition(effect)
        original = self.transaction['continue_original']
        if effect['original'] != original:
            raise ValueError('Continue lifetime original changed')
        if history is None:
            if head is not None:
                raise ValueError('Continue history is missing')
            return effect  # An original legacy commitment; no source facts are invented.
        if type(history) is not list or not history:
            raise ValueError('Continue history is malformed')
        cursor, previous = original, None
        for index, entry in enumerate(history):
            if (type(entry) is not dict or set(entry) != {'v', 'effect', 'provenance', 'previous_sha256', 'sha256'}
                    or type(entry['v']) is not int or entry['v'] != 1 or entry['previous_sha256'] != previous
                    or entry['sha256'] != self._continue_digest({k:v for k,v in entry.items() if k != 'sha256'})):
                raise ValueError('Continue history association changed')
            self._continue_transition(entry['effect'])
            if (entry['effect']['original'] != cursor
                    or entry['provenance'] is not None and type(entry['provenance']) is not dict
                    or index and entry['provenance'] is None):
                raise ValueError('Continue history is forked or lacks transition provenance')
            cursor, previous = entry['effect']['actual'], entry['sha256']
        if cursor != effect['actual'] or head != previous:
            raise ValueError('Continue current effect differs from its retained history')
        return effect

    def _continue_provenance(self, effect, request, artifact):
        from runtime_checkpoint import RECIPE, saved_checkpoint
        context = request['checkpoint_context']
        if context.get('recipe') != RECIPE:
            raise ValueError('continued ownership updates require the explicit runtime recipe')
        saved_checkpoint(context, request, artifact, effect)
        origin, launch = context['owned_origin'], context['qualification']['launch']
        if (origin['profile_id'] != self.domain.record['profile_id'] or origin['domain_id'] != self.domain.record['id']
                or Path(origin['domain_path']) != self.domain.path or Path(origin['root']) != self.domain.root
                or origin['root_identity'] != self.domain.record['directories']['']
                or launch.get('phase') != 'PROCESS_CREATED'
                or launch.get('userdata') != {'root':str(self.domain.root), 'id':self.domain.record['id'],
                                             'identity':self.domain.record['directories']['']}
                or any(key in launch for key in ('terminal', 'error', 'cleanup_pending', 'cleanup_errors'))):
            raise ValueError('Continue update belongs to another physical owned launch/domain')
        self.verify_owner(launch)  # Physical cold owner stays initial A; the Save request may be on committed C.
        actual = self.domain.continue_effect(effect['original'], issued_at=request['submitted_at_utc'],
            acquired_at=artifact['acquired_at_utc'], native_artifact=artifact['path'], recipe=RECIPE)
        if actual != effect:
            raise ValueError('Continue update differs from its selected artifact attribution')
        return {'request':{key:deepcopy(request[key]) for key in
                    ('run_id','branch_id','observation_id','epoch','request_id','operation','actor',
                     'submitted_at_utc','source_game_date','gui_generation')},
                'request_sha256':self._continue_digest(request), 'context_sha256':self._continue_digest(context),
                'launch':deepcopy(origin['launch']), 'artifact':deepcopy(artifact)}

    def accept_continue(self, effect, *, request=None, artifact=None):
        self.domain.verify()
        if self.saved_entry is not None and self.transaction.get("startup_handoff", {}).get("phase") != "COMPLETE":
            raise ValueError("native Save Continue attribution requires the completed original startup handoff")
        self._continue_transition(effect)
        if _read_json(self.transaction_path) != self.transaction or self.domain.continue_state() != effect['actual']:
            raise ValueError("Continue effect changed before ownership commit")
        prior = self._checked_continue_effect()
        history = deepcopy(self.transaction.get('continue_effect_history') or [])
        last = history[-1]['effect'] if history else prior
        if prior is not None and (effect == prior or effect == last):
            return deepcopy(prior)  # Same physical effect, including a lost-return retry: no new write.
        expected = prior['actual'] if prior is not None else self.transaction['continue_original']
        if effect['original'] != expected:
            raise ValueError('Continue update is not the exact committed preimage')
        if effect['original'] == effect['actual']:
            return deepcopy(prior)  # No ownership transition to adopt.
        if (request is None) != (artifact is None) or prior is not None and request is None:
            raise ValueError('Continue update requires its original Save request and selected artifact')
        provenance = self._continue_provenance(effect, request, artifact) if request is not None else None
        if prior is not None and not history:
            entry = {'v':1, 'effect':deepcopy(prior), 'provenance':None, 'previous_sha256':None}
            entry['sha256'] = self._continue_digest(entry)
            history.append(entry)
        entry = {'v':1, 'effect':deepcopy(effect), 'provenance':provenance,
                 'previous_sha256':history[-1]['sha256'] if history else None}
        entry['sha256'] = self._continue_digest(entry)
        history.append(entry)
        candidate = deepcopy(self.transaction)
        candidate.update(continue_effect={'original':deepcopy(self.transaction['continue_original']),
            'actual':deepcopy(effect['actual']), 'effect':('owned_new' if not self.transaction['continue_original']['present']
                                                         else 'owned_updated')},
            continue_effect_history=history, continue_effect_history_sha256=entry['sha256'])
        _save(self.transaction_path, candidate)
        self.transaction = candidate
        return deepcopy(candidate['continue_effect'])

    def finalize(self, record):
        import cold_start
        self.verify_owner(record)
        result = cold_start.operate("cold_status", self.exe, cold_start.record_path(self.owner_path.parent, self.exe), _save)
        self.verify_owner(result.get("launch"))
        if result.get("cleanup_errors") or not (cold_start._terminal(result["launch"]) or result["status"] == "PROCESS_ABSENT"):
            raise ValueError("owned restoration requires this exact owner's verified exit/absence")
        if self.transaction["phase"] == "RESTORED":
            return {**result, "bootstrap": self.summary()}
        if self.saved_entry is not None:
            handoff = self.transaction.get("startup_handoff")
            if handoff is not None and handoff.get("phase") != "COMPLETE":
                raise ValueError("startup handoff is unresolved; terminal finalize cannot retry its input effects")
            if handoff is None and self.retire_startup("startup_retirement").get("phase") != "COMPLETE":
                raise ValueError("terminal startup retirement is unresolved; preserve its owner")
        original = self.transaction["continue_original"]
        current = self.domain.continue_state()
        if current != original:
            effect = self._checked_continue_effect()
            if not effect or effect["actual"] != current or effect["original"] != original or original["present"]:
                raise ValueError("foreign/unattributed Continue change; preserve its unresolved owner")
            with open_file(self.user_dir / "continue_game.json", delete=True) as stream:
                if _identity(stream) != current["identity"] or base64.b64encode(_bytes(stream)).decode("ascii") != current["bytes"]:
                    raise ValueError("owned Continue changed before exact-object removal")
                _dispose_file(stream)
        if self.domain.continue_state() != original:
            raise ValueError("Continue restoration not observed; preserve owner")
        self.transaction["phase"] = "RESTORED"
        _save(self.transaction_path, self.transaction)
        return {**result, "bootstrap": self.summary()}


def _dispose_file(stream):
    import msvcrt
    dispose = C.WinDLL("kernel32", use_last_error=True).SetFileInformationByHandle
    dispose.argtypes, dispose.restype = (C.c_void_p, C.c_int, C.c_void_p, C.c_uint32), C.c_int
    flag = C.c_ubyte(1)
    if not dispose(msvcrt.get_osfhandle(stream.fileno()), 4, C.byref(flag), C.sizeof(flag)):
        raise OSError("cannot remove the exact owned input object")
