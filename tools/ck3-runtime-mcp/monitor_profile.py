"""Narrow, read-only source selection for monitoring and static catalogs.

Executable/window/world readiness, current volume IDs and material leases grant
execution authority; they are not prerequisites for reading explicitly selected
logs or hash-bound catalog bytes. This module imports no execution machinery.
It never changes a profile/domain or grants actor authority. Explicit read paths
are resolved once to their selected targets; owned sources retain their allocated
root and engine-log path association.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import stat


PROFILE_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z')
SOURCE_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z')
IDENTITY = re.compile(r'[A-Za-z0-9_.:-]{1,128}\Z')
MAX_PROFILE_BYTES = 16384
MAX_METADATA_BYTES = 2_000_000
MAX_CATALOG_BYTES = 65536


class Error(ValueError):
    """The requested source cannot be associated with its declared binding."""


def _plain_path(path):
    """Select a canonical read target, including ordinary Windows redirection.

    Missing logs and absent historical environment objects are allowed. Current
    file/volume identity is deliberately not compared to historical identities.
    A link is not execution authority; the monitor binds the resulting target,
    not an alias that could later be pointed at another source.
    """
    try:
        return Path(path).resolve()
    except (OSError, RuntimeError) as exc:
        raise Error(f'cannot resolve selected read path: {exc}') from exc


def _absolute(value, label):
    if not isinstance(value, str) or not value or not Path(value).is_absolute():
        raise Error(f'{label} must be an explicit absolute path')
    return _plain_path(Path(value))


def _read(path, maximum):
    path = _plain_path(path)
    try:
        before = path.stat()
        if not stat.S_ISREG(before.st_mode):
            raise Error('selected metadata/catalog is not a regular file')
        with path.open('rb') as stream:
            opened = os.fstat(stream.fileno())
            raw = stream.read(maximum + 1)
            after = os.fstat(stream.fileno())
        _plain_path(path)
        current = path.stat()
        if (any((item.st_dev, item.st_ino) != (before.st_dev, before.st_ino)
                for item in (opened, after, current))
                or any(item.st_size != len(raw) or item.st_mtime_ns != before.st_mtime_ns
                       for item in (opened, after, current))):
            raise Error('selected metadata/catalog changed while reading')
        if len(raw) > maximum:
            raise Error('selected metadata/catalog exceeds its byte limit')
        return raw
    except OSError as exc:
        raise Error(f'cannot read selected metadata/catalog: {exc}') from exc


def _json(path, maximum):
    def unique(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise Error('duplicate JSON keys make source binding ambiguous')
        return value

    def invalid_constant(value):
        raise Error(f'non-finite JSON constant: {value}')

    try:
        value = json.loads(_read(path, maximum).decode('utf-8-sig'),
                           object_pairs_hook=unique, parse_constant=invalid_constant)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise Error(f'invalid selected JSON: {exc}') from exc
    if not isinstance(value, dict):
        raise Error('selected JSON must be an object')
    return value


def _profile(profile_id, profiles):
    if not isinstance(profile_id, str) or not PROFILE_ID.fullmatch(profile_id):
        raise Error('profile must be a named profile ID, not a path')
    directory = _plain_path(Path(profiles))
    path = _plain_path(directory / (profile_id + '.json'))
    if path.parent != directory:
        raise Error('named profile resolves outside its profile directory')
    value = _json(path, MAX_PROFILE_BYTES)
    if type(value.get('version')) is not int or value['version'] != 1:
        raise Error('profile must have version 1')
    return value


def _fingerprint(profile):
    return json.dumps({key: value for key, value in profile.items() if not key.startswith('_')},
                      ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _normalized(profile):
    for key in ('run_id', 'branch_id', 'observation_id'):
        value = profile.get(key)
        if not isinstance(value, str) or not IDENTITY.fullmatch(value):
            raise Error(f'{key} must be an explicit bounded identity label')
    if type(profile.get('epoch')) is not int or not 0 < profile['epoch'] < 2**31:
        raise Error('epoch must be a positive signed 32-bit integer')
    logs = profile.get('logs')
    if not isinstance(logs, dict) or not 1 <= len(logs) <= 8:
        raise Error('logs must name 1 to 8 explicit sources')
    sources = {}
    for name, path in logs.items():
        if not isinstance(name, str) or not SOURCE_NAME.fullmatch(name):
            raise Error('log source names must be simple identifiers')
        sources[name] = _absolute(path, f'logs.{name}')
    # These are exactly the two public fields normalized by cli._load_profile
    # before its OwnedDomain binding check; unrelated fields remain provenance.
    normalized = dict(profile, logs={name: str(path) for name, path in sources.items()},
                      ck3_user_dir=str(_absolute(profile.get('ck3_user_dir'), 'ck3_user_dir')))
    return normalized, sources


def _domain(profile_id, normalized, sessions, owned_base):
    launch = normalized.get('cold_start')
    if not isinstance(launch, dict) or launch.get('owned_userdata') is not True:
        return None
    path = _plain_path(Path(sessions) / (profile_id + '.userdata.json'))
    if not path.exists():
        return None  # Preserve the explicitly selected pre-preparation log paths.
    record = _json(path, MAX_METADATA_BYTES)
    token = record.get('id')
    if (type(record.get('v')) is not int or record['v'] not in {1, 2, 3}
            or not isinstance(token, str) or not re.fullmatch(r'[0-9a-f]{32}', token)
            or record.get('profile_id') != profile_id
            or record.get('profile') != _fingerprint(normalized)):
        raise Error('owned log metadata differs from the original profile binding')
    root = _absolute(record.get('root'), 'owned metadata root')
    # Resolve the CLI-selected allocation base, not the token child: resolving
    # both sides would let a token junction make a foreign root look allocated.
    expected = _plain_path(owned_base) / token
    if root != expected or root.name != token:
        raise Error('owned log metadata root differs from its allocated root/token binding')
    return record, root


def monitor_config(profile_id, *, profiles: Path, sessions: Path, owned_base: Path) -> dict:
    """Return the existing normalized monitor binding and trusted source paths.

    Source existence/readability belongs to the per-source collector status, not
    this selection step. Domain metadata is read without constructing OwnedDomain.
    """
    normalized, sources = _normalized(_profile(profile_id, profiles))
    domain = _domain(profile_id, normalized, sessions, owned_base)
    if domain is not None:
        _, root = domain
        if set(sources) - {'debug', 'game', 'error', 'system'}:
            raise Error('owned metadata defines only the four normal engine log names')
        selected = {}
        for name in sources:
            expected = root / 'logs' / (name + '.log')
            path = _plain_path(expected)
            if path != expected:
                raise Error('owned log path is redirected from its allocated engine source')
            selected[name] = path
        sources = selected
        normalized.update(ck3_user_dir=str(root), logs={name: str(path) for name, path in sources.items()})
    return {'binding': {'profile_id': profile_id, 'profile': _fingerprint(normalized),
                        **{key: normalized[key] for key in ('run_id', 'branch_id', 'observation_id', 'epoch')}},
            'sources': sources}


def _catalog_selection(profile_id, profile, sessions, owned_base):
    explicit = profile.get('mod_tests')
    if explicit is not None:
        return explicit
    normalized, _ = _normalized(profile)
    domain = _domain(profile_id, normalized, sessions, owned_base)
    if domain is None or domain[0].get('material_selection') != 'runtime_core':
        raise Error('profile has no bound Mod catalog')
    record, _ = domain
    try:
        if record['v'] != 3:
            raise Error('core catalog source has no native metadata binding')
        source = record['runtime_sources']['ck3rt_runtime']
        directory = _absolute(source['path'], 'core catalog source')
        return {'path': str(directory / 'mod_tests.json'),
                'sha256': source['files']['mod_tests.json']['sha256'], 'dispatch_id': 1}
    except (KeyError, TypeError) as exc:
        raise Error('core catalog source metadata is missing or malformed') from exc


def read_catalog(profile_id, *, profiles: Path, sessions: Path, owned_base: Path) -> dict:
    """Read exact declared bytes; caller retains normal catalog/schema validators.

    Explicit catalogs do not depend on logs, executable, window or world setup.
    Core catalogs without an explicit profile entry use original source metadata,
    not a newly rendered bundle and not current material/source leases.
    """
    selection = _catalog_selection(profile_id, _profile(profile_id, profiles), sessions, owned_base)
    if (not isinstance(selection, dict) or set(selection) != {'path', 'sha256', 'dispatch_id'}
            or not isinstance(selection['sha256'], str)
            or not re.fullmatch(r'[a-f0-9]{64}', selection['sha256'])
            or type(selection['dispatch_id']) is not int or not 0 < selection['dispatch_id'] < 2**31):
        raise Error('catalog requires explicit path, sha256 and positive dispatch_id')
    path = _absolute(selection['path'], 'mod_tests.path')
    raw = _read(path, MAX_CATALOG_BYTES)
    if hashlib.sha256(raw).hexdigest() != selection['sha256']:
        raise Error('bound catalog bytes changed')
    return {'raw': raw, 'path': path,
            'binding': {key: selection[key] for key in ('sha256', 'dispatch_id')}}
