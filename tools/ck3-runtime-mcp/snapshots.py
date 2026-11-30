"""Inspect an explicitly bound CK3 test save without presenting it as live data.

The current 1.19.0.6 sample has a SAV header followed by an embedded ZIP.
This module only validates the container and flat metadata; object fields need
a version-checked Clausewitz parser before they can be advertised.
"""

from __future__ import annotations

import hashlib
import io
import zipfile
from datetime import datetime, timezone
from pathlib import Path
import re
from decimal import Decimal


MAX_CONTAINER_BYTES = 32 << 20
MAX_GAMESTATE_BYTES = 128 << 20
MAX_HEADER_SCAN = 1 << 20
META_KEYS = {b"save_game_version", b"version", b"meta_date"}


def _candidates(raw: bytes):
    end = min(len(raw), MAX_HEADER_SCAN)
    offset = raw.find(b"PK\x03\x04", 0, end)
    found = 0
    while offset >= 0 and found < 256:
        yield offset
        found += 1
        offset = raw.find(b"PK\x03\x04", offset + 4, end)


def _metadata(head: bytes) -> dict:
    if not head.lstrip().startswith(b"meta_data={"):
        raise ValueError("UNSUPPORTED_GAMESTATE_HEADER")
    result = {}
    for line in head.splitlines()[:256]:
        if b"=" not in line:
            continue
        key, value = line.strip().split(b"=", 1)
        if key in META_KEYS and key not in result:
            result[key] = value.strip().strip(b'"').decode("ascii")
        if len(result) == len(META_KEYS):
            break
    return {key.decode("ascii"): result.get(key) for key in META_KEYS}


def _gamestate_member(archive):
    """Select one physical named member from the archive's central directory."""
    members = archive.infolist()
    selected = [member for member in members if member.filename == 'gamestate']
    if len(selected) != 1:
        raise ValueError('GAMESTATE_CONTAINER_NOT_UNIQUE_OR_UNREADABLE')
    member = selected[0]
    if member.flag_bits & 1 or member.file_size > MAX_GAMESTATE_BYTES:
        raise ValueError('UNSUPPORTED_OR_OVERSIZE_GAMESTATE')
    # ZipFile rebases header_offset for concatenated prefixes. Opening the full
    # original bytes once avoids counting that same physical member once per PK
    # signature. Distinct named entries remain ambiguous even with equal bytes.
    return member, min(info.header_offset for info in members)


def inspect_snapshot(
    path: Path,
    run_id: str,
    branch_id: str,
    *,
    expected_sha256: str | None = None,
) -> dict:
    """Read one trusted, explicit test binding; never pick a latest save."""
    if not isinstance(path, Path) or not run_id or not branch_id:
        raise ValueError("trusted Path, run_id and branch_id are required")
    before = path.stat()
    if before.st_size > MAX_CONTAINER_BYTES:
        raise ValueError("SAVE_CONTAINER_EXCEEDS_BUDGET")
    raw = path.read_bytes()
    after = path.stat()
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (
        after.st_size, after.st_mtime_ns, after.st_ino
    ) or len(raw) != before.st_size:
        raise ValueError("SAVE_CHANGED_DURING_READ")
    digest = hashlib.sha256(raw).hexdigest()
    if expected_sha256 and digest.lower() != expected_sha256.lower():
        raise ValueError("SAVE_DIGEST_MISMATCH")
    if not raw.startswith((b"SAV", b"PK\x03\x04")):
        raise ValueError("UNSUPPORTED_SAVE_CONTAINER")
    if next(_candidates(raw), None) is None:
        raise ValueError("GAMESTATE_CONTAINER_NOT_UNIQUE_OR_UNREADABLE")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            member, offset = _gamestate_member(archive)
            head = bytearray()
            size = 0
            with archive.open(member) as payload:
                while chunk := payload.read(1 << 20):
                    size += len(chunk)
                    if size > MAX_GAMESTATE_BYTES:
                        raise ValueError("GAMESTATE_EXCEEDS_BUDGET")
                    if len(head) < 65536:
                        head.extend(chunk[:65536 - len(head)])
            meta = _metadata(bytes(head))
    except (zipfile.BadZipFile, EOFError, OSError) as exc:
        raise ValueError("GAMESTATE_CONTAINER_NOT_UNIQUE_OR_UNREADABLE") from exc
    return {
        "run_id": run_id,
        "branch_id": branch_id,
        "snapshot_id": f"sha256:{digest}",
        "source_kind": "snapshot",
        "source_sha256": digest,
        "observed_at_utc": datetime.now(timezone.utc).isoformat(),
        "sampled_at_utc": datetime.fromtimestamp(after.st_mtime, timezone.utc).isoformat(),
        "game_date": meta["meta_date"],
        "game_version": meta["version"],
        "save_game_version": meta["save_game_version"],
        "container": {"kind": "SAV+ZIP" if offset else "ZIP", "zip_offset": offset, "gamestate_bytes": size},
        "stale": True,
        "live_available": False,
        "coverage": {
            "observed_fields": sorted(key for key, value in meta.items() if value is not None),
            "missing_fields": sorted(key for key, value in meta.items() if value is None),
            "typed_character": False,
        },
    }


def inspect_native_checkpoint(raw, expected):
    """Reuse the root Text proof after bounded native container extraction; binary stays unknown."""
    if not isinstance(raw, bytes) or len(raw) > MAX_GAMESTATE_BYTES:
        raise ValueError('NATIVE_SAVE_EXCEEDS_BUDGET')
    payload, container = raw, {'kind': 'Text'}
    if raw.startswith((b'SAV', b'PK\x03\x04')) and b'PK\x03\x04' in raw[:MAX_HEADER_SCAN]:
        if len(raw) > MAX_CONTAINER_BYTES:
            raise ValueError('SAVE_CONTAINER_EXCEEDS_BUDGET')
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                member, offset = _gamestate_member(archive)
                with archive.open(member) as stream:
                    payload = stream.read(MAX_GAMESTATE_BYTES + 1)
                if len(payload) > MAX_GAMESTATE_BYTES or len(payload) != member.file_size:
                    raise ValueError('GAMESTATE_EXCEEDS_BUDGET')
        except (zipfile.BadZipFile, EOFError, OSError) as exc:
            raise ValueError('GAMESTATE_CONTAINER_NOT_UNIQUE_OR_UNREADABLE') from exc
        container = {'kind': 'SAV+ZIP' if offset else 'ZIP', 'zip_offset': offset, 'gamestate_bytes': len(payload)}
    # shortcut: unknown native binary/schema stays UNKNOWN until version-bound decoding material exists.
    result = inspect_checkpoint_text(payload, expected, native_arms=True)
    return {**result, 'sha256': hashlib.sha256(raw).hexdigest(), 'bytes': len(raw), 'container': container}


def inspect_checkpoint_text(raw, expected, *, native_arms=False):
    """Bounded, root-scoped Text acquisition; unsupported current schema stays unknown."""
    if not isinstance(raw, bytes) or len(raw) > MAX_GAMESTATE_BYTES:
        raise ValueError("CHECKPOINT_TEXT_EXCEEDS_BUDGET")
    text = raw.decode("utf-8-sig")
    if text.startswith("SAV"):
        end = text.find("\n", 0, 4096)
        if end < 0:
            raise ValueError("UNSUPPORTED_TEXT_HEADER")
        text = text[end + 1:]
    if not text.lstrip().startswith("meta_data="):
        raise ValueError("UNSUPPORTED_CURRENT_TEXT_SCHEMA")
    token = re.compile(r'(?:\s+|#[^\r\n]*)*("(?:\\.|[^"\\])*"|[{}=]|[^\s{}=#"]+)?')
    def tokens():
        pos = 0
        while pos < len(text):
            m = token.match(text, pos)
            if m is None or (m[1] is None and m.end() != len(text)):
                raise ValueError("MALFORMED_TEXT_TOKEN")
            pos = m.end()
            if m[1] is not None:
                yield m[1]
    stream = iter(tokens())
    current = next(stream, None)
    values, variables = {}, {}
    wanted = {('meta_data', 'version'), ('meta_data', 'meta_date'), ('meta_data', 'save_game_version'),
              ('date',), ('played_character', 'character')}
    arms = {'ck3rt_wire_ready', 'ck3rt_gui_stage', 'ck3rt_guard_stage', 'ck3rt_load_stage',
            'ck3rt_wire_checkpoint_save', 'ck3rt_wire_checkpoint_load', 'ck3rt_wire_checkpoint_request'}
    if native_arms:
        arms |= {'ck3rt_native_recipe', 'ck3rt_native_save_stage', 'ck3rt_native_save_edited',
                 'ck3rt_native_save_callback_receiver'}
    evidence_names = arms | {'ck3rt_checkpoint_epoch', 'ck3rt_checkpoint_req', 'ck3rt_checkpoint_marker',
                             'ck3rt_checkpoint_actor_hi', 'ck3rt_checkpoint_actor_lo'}
    def scalar(value):
        if value.startswith('"'):
            # Evidence values are ASCII IDs/numbers, never escaped user prose.
            if '\\' in value:
                raise ValueError("ESCAPED_CHECKPOINT_EVIDENCE")
            return value[1:-1]
        return value
    def advance():
        nonlocal current
        old, current = current, next(stream, None)
        return old
    def retain_global(record):
        name = scalar(record.get('name', ''))
        flag = scalar(record.get('flag', '')) if native_arms else ''
        if flag in arms:
            raise ValueError("CHECKPOINT_DESTRUCTIVE_ARM_SERIALIZED")
        if flag in evidence_names:
            data = record.get('data')
            if ('name' in record or flag in variables or not isinstance(data, dict)
                    or not isinstance(data.get('type'), str) or not isinstance(data.get('identity', '0'), str)
                    or scalar(data.get('type', '')) != 'value'):
                raise ValueError("AMBIGUOUS_CHECKPOINT_GLOBAL")
            # Native fixed-point values serialize the integer identity at a
            # scale of 100000. The writer omits the identity when it is zero.
            identity = scalar(data.get('identity', '0'))
            if not re.fullmatch(r'[0-9]{1,15}', identity):
                raise ValueError("INVALID_CHECKPOINT_GLOBAL_IDENTITY")
            whole, fraction = divmod(int(identity), 100000)
            if fraction:
                raise ValueError("INVALID_CHECKPOINT_GLOBAL_IDENTITY")
            variables[flag] = str(whole)
        elif name in evidence_names:
            if name in variables or scalar(record.get('type', '')) != 'value' or 'value' not in record:
                raise ValueError("AMBIGUOUS_CHECKPOINT_GLOBAL")
            variables[name] = scalar(record['value'])
    def block(path, depth=0):
        if depth > 96:
            raise ValueError("TEXT_NESTING_BUDGET")
        local, index = {}, 0
        global_record = len(path) == 3 and path[:2] == ('variables', 'data')
        native_data = native_arms and len(path) == 4 and path[:2] == ('variables', 'data') and path[-1] == 'data'
        while current is not None and current != '}':
            name = advance()
            if name == '{':
                block((*path, str(index)), depth + 1)
                index += 1
                if advance() != '}':
                    raise ValueError("UNCLOSED_TEXT_BLOCK")
                continue
            if name in ('=', '}'):
                raise ValueError("MALFORMED_TEXT_ASSIGNMENT")
            if current != '=':
                continue  # Non-evidence scalar arrays remain syntax checked.
            advance()
            child = (*path, scalar(name))
            if current == '{':
                advance()
                nested = block(child, depth + 1)
                if advance() != '}':
                    raise ValueError("UNCLOSED_TEXT_BLOCK")
                if ((native_arms and global_record and child[-1] == 'data')
                        or (native_data and child[-1] in ('type', 'identity'))):
                    if child[-1] in local:
                        raise ValueError("DUPLICATE_GLOBAL_VARIABLE_RECORD")
                    local[child[-1]] = nested
            else:
                if current is None or current in ('}', '='):
                    raise ValueError("MISSING_TEXT_VALUE")
                # Preserve the syntactically checked token until it is known to
                # be evidence. Unrelated prose can legally contain escapes.
                value = advance()
                if child in wanted:
                    if child in values:
                        raise ValueError("DUPLICATE_ROOT_CHECKPOINT_EVIDENCE")
                    values[child] = scalar(value)
                if global_record or (native_data and child[-1] in ('type', 'identity')):
                    if child[-1] in local:
                        raise ValueError("DUPLICATE_GLOBAL_VARIABLE_RECORD")
                    local[child[-1]] = value
        if global_record:
            retain_global(local)
        return local
    block(())
    if current is not None:
        raise ValueError("UNEXPECTED_TEXT_CLOSE")
    required = {'ck3rt_checkpoint_epoch': expected['epoch'], 'ck3rt_checkpoint_req': expected['request_id'],
                'ck3rt_checkpoint_marker': 1, 'ck3rt_checkpoint_actor_hi': expected['actor']['id'] // 65536,
                'ck3rt_checkpoint_actor_lo': expected['actor']['id'] % 65536}
    if any(name not in variables or not re.fullmatch(r'\d{1,10}(?:\.\d{1,3})?', variables[name])
           or Decimal(variables[name]) != value for name, value in required.items()):
        raise ValueError("CHECKPOINT_MARKER_WORLD_MISMATCH")
    if any(name in variables for name in arms):
        raise ValueError("CHECKPOINT_DESTRUCTIVE_ARM_SERIALIZED")
    if (values.get(('meta_data', 'version')) != expected['game_version']
            or values.get(('meta_data', 'meta_date')) != expected['source_game_date']
            or values.get(('date',)) != expected['source_game_date']
            or values.get(('played_character', 'character')) != str(expected['actor']['id'])):
        raise ValueError("CHECKPOINT_CURRENT_ROOT_WORLD_MISMATCH")
    return {'sha256': hashlib.sha256(raw).hexdigest(), 'bytes': len(raw), 'game_version': expected['game_version'],
            'game_date': expected['source_game_date'], 'player': expected['actor']['id'],
            'marker': required, 'schema': 'root-meta/date/played_character/variables-data', 'runtime_verified': False}
