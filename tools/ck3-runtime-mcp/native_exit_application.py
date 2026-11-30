"""Explicit owned Application.Quit carrier for CK3 1.20.1.2."""
import hashlib
import os
import re
import stat

import native_exit_state as legacy


VERSION = 5
CONTRACT = 'application-quit-v5'
COMMIT_VERSION = 6
COMMIT_CONTRACT = 'application-quit-v6'
REQUEST_FILENAME, IDLE = legacy.REQUEST_FILENAME, legacy.IDLE
GUI = 'mod/ck3rt_owned_exit/gui/hud.gui'
SCRIPT, ENGINE_FILE = legacy.SCRIPT, legacy.ENGINE_FILE
LOCALIZATION_FILES = legacy.LOCALIZATION_FILES
PAYLOAD_PATHS = frozenset({GUI, SCRIPT}) | LOCALIZATION_FILES
PHASES = ('quit_claimed', 'native_quit')
CHAINS = (PHASES,)
_HUD_BEGIN = b'\t# CK3RT_RUNTIME_HOST_BEGIN'
_HUD_END = b'\t# CK3RT_RUNTIME_HOST_END'
_STAMP = r'\[\d{2}:\d{2}:\d{2}\]\[[A-Z]\]'
_NATIVE = re.compile(_STAMP + r'\[application\.cpp:1256\]: Quit: Quit from inside game')


def validate_carrier(carrier, expected_epoch=None, expected_context=None):
    if not isinstance(carrier, dict) or carrier.get('name') not in (CONTRACT, COMMIT_CONTRACT):
        raise ValueError('invalid Application.Quit carrier')
    legacy.validate_carrier({**carrier, 'name': 'state-callback-v3'}, expected_epoch, expected_context)
    return dict(carrier)


def carrier_version(carrier):
    return COMMIT_VERSION if validate_carrier(carrier)['name'] == COMMIT_CONTRACT else VERSION


def _prefix(domain, carrier):
    validate_carrier(carrier)
    prefix = legacy._prefix(domain, {**carrier, 'name': 'state-callback-v3'})
    return prefix.replace('ck3rt_exit_', 'ck3rt_exit6_', 1) if carrier['name'] == COMMIT_CONTRACT else prefix


def compile_arm(domain, carrier, request_id=1):
    validate_carrier(carrier)
    legacy_carrier = {**carrier, 'name': 'state-callback-v3'}
    arm = legacy.compile_arm(domain, legacy_carrier, request_id)
    if carrier['name'] == COMMIT_CONTRACT:
        return arm.replace(legacy._prefix(domain, legacy_carrier), _prefix(domain, carrier))
    return arm


def _stage_guard(prefix, epoch, stage):
    return (f'exists = global_var:{prefix}epoch exists = global_var:{prefix}id '
        f'exists = global_var:{prefix}stage global_var:{prefix}epoch = {epoch} '
        f'global_var:{prefix}id = 1 global_var:{prefix}stage = {stage}')


def compile_commit(domain, carrier, request_id=1):
    """Release this one arm only after the host has retained the stage-one claim."""
    prefix = _prefix(domain, carrier)
    if carrier_version(carrier) != COMMIT_VERSION or type(request_id) is not int or request_id != 1:
        raise ValueError('application quit commit requires its original v6 request')
    guard = _stage_guard(prefix, carrier['epoch'], 1)
    return (f'# Original application quit commit: {REQUEST_FILENAME}\n'
            f'if = {{\n    limit = {{ {guard} }}\n'
            f'    set_global_variable = {{ name = {prefix}stage value = 2 }}\n}}\n')


def _native_widget(prefix, scope):
    stage_two = (f"EqualTo_int32(FixedPointToInt(GetGlobalVariable('{prefix}stage')"
                 ".GetValueWithDefault('(CFixedPoint)-1')), '(int32)2')")
    spend = f"GetScriptedGui('{prefix}quit_spent')"
    return (f'\twidget = {{\n\t\tname = "{prefix}native_consumer"\n'
            '\t\tsize = { 1 1 }\n\t\talwaystransparent = yes\n'
            f'\t\tstate = {{ name = {prefix}native_once\n'
            f'\t\t\ttrigger_when = "[And(GetPlayer.IsValid, And({stage_two}, {spend}.IsValid({scope})))]"\n'
            '\t\t\tduration = 0.05\n\t\t\talpha = 0\n'
            '\t\t\ton_finish = "[Application.Quit]"\n'
            f'\t\t\tnext = {prefix}native_spent\n\t\t}}\n'
            f'\t\tstate = {{ name = {prefix}native_spent\n\t\t\tduration = 0.01\n\t\t\talpha = 0\n'
            f'\t\t\ton_start = "[{spend}.Execute({scope})]"\n\t\t}}\n\t}}\n')


def render(domain, carrier, hud: bytes):
    """Use the already rendered core HUD and its existing direct-child region."""
    prefix = _prefix(domain, carrier)
    version = carrier_version(carrier)
    if (type(hud) is not bytes or hud.count(_HUD_BEGIN) != 1 or hud.count(_HUD_END) != 1
            or b'\tname = "timeline_widget"' not in hud
            or not hud.index(b'\tname = "timeline_widget"') < hud.index(_HUD_BEGIN) < hud.index(_HUD_END)
            or b'[Application.Quit]' in hud):
        raise ValueError('Application.Quit needs the original core HUD consumer region')
    scope = 'GuiScope.SetRoot(GetPlayer.MakeScope).End'
    claim = f"GetScriptedGui('{prefix}quit_claimed')"
    stage_zero = (f"EqualTo_int32(FixedPointToInt(GetGlobalVariable('{prefix}stage')"
                  ".GetValueWithDefault('(CFixedPoint)-1')), '(int32)0')")
    legacy_quit = '\t\t\ton_start = "[Application.Quit]"\n' if version == VERSION else ''
    widget = (f'\twidget = {{\n\t\tname = "{prefix}request_poller"\n'
        '\t\tsize = { 1 1 }\n\t\talwaystransparent = yes\n'
        f'\t\tstate = {{ name = {prefix}read\n'
        '\t\t\ttrigger_when = "[GetPlayer.IsValid]"\n\t\t\tduration = 0.50\n\t\t\talpha = 0\n'
        f'\t\t\ton_start = "[ExecuteConsoleCommand(\'run {REQUEST_FILENAME}\')]"\n'
        f'\t\t\tnext = {prefix}wait\n\t\t}}\n'
        f'\t\tstate = {{ name = {prefix}wait duration = 0.01 alpha = 0 next = {prefix}read }}\n\t}}\n'
        f'\twidget = {{\n\t\tname = "{prefix}consumer"\n'
        '\t\tsize = { 1 1 }\n\t\talwaystransparent = yes\n'
        f'\t\tstate = {{ name = {prefix}quit_once\n'
        f'\t\t\ttrigger_when = "[And(GetPlayer.IsValid, And({stage_zero}, {claim}.IsValid({scope})))]"\n'
        '\t\t\tduration = 0.01\n\t\t\talpha = 0\n'
        f'\t\t\ton_start = "[{claim}.Execute({scope})]"\n'
        f'{legacy_quit}\t\t}}\n\t}}\n')
    guard = _stage_guard(prefix, carrier['epoch'], 0)
    script = (f'\ufeff{prefix}quit_claimed = {{\n    scope = character\n'
        f'    is_valid = {{ {guard} }}\n    effect = {{\n        if = {{ limit = {{ {guard} }}\n'
        f'            set_global_variable = {{ name = {prefix}stage value = 1 }}\n'
        f'            debug_log = "{prefix}quit_claimed_line"\n        }}\n    }}\n}}\n')
    if version == COMMIT_VERSION:
        widget += _native_widget(prefix, scope)
        spent = _stage_guard(prefix, carrier['epoch'], 2)
        script += (f'{prefix}quit_spent = {{\n    scope = character\n'
            f'    is_valid = {{ {spent} }}\n    effect = {{\n        if = {{ limit = {{ {spent} }}\n'
            f'            set_global_variable = {{ name = {prefix}stage value = 3 }}\n        }}\n    }}\n}}\n')
    newline = b'\r\n' if _HUD_END + b'\r\n' in hud else b'\n'
    result = {GUI: hud.replace(_HUD_END, widget.encode('ascii').replace(b'\n', newline) + _HUD_END, 1),
              SCRIPT: script.encode('utf-8')}
    marker = (f'ck3exit> v={version} domain={domain} nonce={carrier["nonce"]} context={carrier["context"]} '
              f'epoch={carrier["epoch"]} req=1 phase=quit_claimed stage=1')
    for language in ('english', 'simp_chinese'):
        path = f'mod/ck3rt_owned_exit/localization/{language}/ck3rt_exit_state_l_{language}.yml'
        result[path] = f'\ufeffl_{language}:\n {prefix}quit_claimed_line:0 "{marker}"\n'.encode('utf-8')
    return result


def parse_record(raw, domain, carrier, request_id=1):
    prefix = _prefix(domain, carrier)
    version = carrier_version(carrier)
    if type(raw) is not str or type(request_id) is not int or request_id != 1:
        raise ValueError('invalid original application exit request/record')
    if _NATIVE.fullmatch(raw):
        return {'v': version, 'phase': 'native_quit', 'raw': raw,
                'engine': {'file': 'application.cpp', 'line': 1256}}
    if 'ck3exit>' not in raw:
        return None
    entry = prefix + 'quit_claimed'
    expected = (f'ck3exit> v={version} domain={domain} nonce={carrier["nonce"]} context={carrier["context"]} '
                f'epoch={carrier["epoch"]} req=1 phase=quit_claimed stage=1')
    match = re.fullmatch(_STAMP + r'\[jomini_effect_impl\.cpp:[1-9][0-9]*\]: file: '
        + re.escape(ENGINE_FILE) + r' line: (?P<line>[1-9][0-9]*) '
        + re.escape(f'({entry}:effect): {expected}'), raw)
    if not match:
        raise ValueError('application quit claim has no exact original source/request')
    return {'v': version, 'domain': domain, 'nonce': carrier['nonce'], 'context': carrier['context'],
            'epoch': carrier['epoch'], 'request_id': request_id, 'phase': 'quit_claimed', 'stage': 1,
            'raw': raw, 'engine': {'file': ENGINE_FILE, 'line': int(match['line']), 'entry': entry}}


def _stamp(info):
    return [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size]


def _file(path, check):
    from bootstrap import _identity, _plain

    _plain(path)
    with path.open('rb') as stream:
        before = os.fstat(stream.fileno())
        identity = _identity(stream)
        digest = hashlib.sha256()
        size = 0
        while chunk := stream.read(1024 * 1024):
            check()
            size += len(chunk)
            digest.update(chunk)
        if (size != before.st_size or _stamp(before) != _stamp(os.fstat(stream.fileno()))
                or _stamp(before) != _stamp(_plain(path).stat())):
            raise ValueError('owned exit artifact changed during observation')
    return {'kind': 'file', 'identity': identity, 'bytes': size,
            'mtime_ns': before.st_mtime_ns, 'sha256': digest.hexdigest()}


def namespace(domain, check=lambda: None):
    """Observe this private Save tree and Continue bytes recursively."""
    from bootstrap import _plain

    result = {}

    def walk(path):
        check()
        key = path.relative_to(domain.root).as_posix()
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode):
            result[key] = _file(path, check)
            return
        _plain(path, directory=True)
        result[key] = {'kind': 'directory', 'identity': [info.st_dev, info.st_ino],
                       'mtime_ns': info.st_mtime_ns}
        for child in sorted(path.iterdir()):
            walk(child)
        if _stamp(info) != _stamp(_plain(path, directory=True).stat()):
            raise ValueError('owned Save directory changed during observation')

    save = domain.root / 'save games'
    _plain(save, directory=True)
    walk(save)
    continued = domain.root / 'continue_game.json'
    try:
        continued.lstat()
    except FileNotFoundError:
        result[continued.name] = None
    else:
        result[continued.name] = _file(continued, check)
    return result


def valid_namespace(value):
    if not isinstance(value, dict) or not {'save games', 'continue_game.json'} <= value.keys():
        return False
    if not isinstance(value['save games'], dict) or value['save games'].get('kind') != 'directory':
        return False
    for path, entry in value.items():
        if type(path) is not str:
            return False
        parts = path.split('/')
        if path == 'continue_game.json':
            if entry is None:
                continue
            if not isinstance(entry, dict) or entry.get('kind') != 'file':
                return False
        elif (parts[0] != 'save games' or any(part in {'', '.', '..'} or '\\' in part or ':' in part for part in parts)
                or len(parts) > 1 and (not isinstance(value.get('/'.join(parts[:-1])), dict)
                    or value['/'.join(parts[:-1])].get('kind') != 'directory')):
            return False
        if not isinstance(entry, dict) or type(entry.get('mtime_ns')) is not int:
            return False
        identity = entry.get('identity')
        if type(identity) is not list or len(identity) != 2 or any(type(n) is not int or n <= 0 for n in identity):
            return False
        base = {'kind', 'identity', 'mtime_ns'}
        if entry.get('kind') == 'directory' and entry.keys() == base:
            continue
        if (entry.get('kind') != 'file' or entry.keys() != base | {'bytes', 'sha256'}
                or type(entry['bytes']) is not int or entry['bytes'] < 0 or not legacy._hex(entry['sha256'], 64)):
            return False
    return True
