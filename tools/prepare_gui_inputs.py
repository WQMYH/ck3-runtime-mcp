"""Verify and adopt six explicitly supplied local Runtime GUI inputs."""

import argparse
import hashlib
import json
from pathlib import Path
import tempfile


ROOT = Path(__file__).resolve().parents[1]


def plain(path, *, directory=False):
    path = Path(path)
    info = path.lstat()
    if path.is_symlink() or getattr(info, 'st_file_attributes', 0) & 0x400:
        raise ValueError('GUI input paths must be ordinary files and directories')
    if path.is_dir() != directory:
        raise ValueError('GUI input path has an unexpected type')
    return path


def prepare(source):
    source = plain(source.resolve(strict=True), directory=True)
    specification = json.loads((ROOT / 'inputs/gui-inputs.json').read_text(encoding='utf-8'))
    rows = specification['files']
    content = {}
    for row in rows:
        relative = Path(row['path'])
        if relative.is_absolute() or '..' in relative.parts or relative.parts[0] != 'gui':
            raise ValueError('Invalid relative GUI input path in the manifest')
        parent = source
        for component in relative.parts[:-1]:
            parent = plain(parent / component, directory=True)
        raw = plain(source / relative).read_bytes()
        if len(raw) != row['bytes'] or hashlib.sha256(raw).hexdigest() != row['sha256']:
            raise ValueError('GUI input differs from the declared source generation: ' + row['path'])
        content[relative.relative_to('gui')] = raw

    mod = plain(ROOT / 'mods/ck3rt_runtime', directory=True)
    target = mod / 'gui'
    if target.exists():
        plain(target, directory=True)
        for relative, raw in content.items():
            file = plain(target / relative)
            if file.read_bytes() != raw:
                raise ValueError('Existing local GUI input differs; preserve it for review')
        status = 'UNCHANGED'
    else:
        with tempfile.TemporaryDirectory(prefix='.gui-inputs-', dir=mod) as temporary:
            staging = Path(temporary).resolve(strict=True)
            if staging.parent != mod.resolve(strict=True):
                raise ValueError('Unexpected local staging directory')
            for relative, raw in content.items():
                output = staging / relative
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_bytes(raw)
            staging.rename(target)
        status = 'PREPARED'

    return {'status': status, 'files': len(content), 'runtime': specification['tested_runtime'],
            'game_acceptance': specification['tested_game'], 'live_verified': False,
            'output': str(target.relative_to(ROOT).as_posix())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=Path,
                        help='Local Mod root containing the six instrumented gui/ inputs')
    args = parser.parse_args()
    try:
        result = prepare(args.source)
    except (OSError, ValueError) as error:
        parser.exit(2, str(error) + '\n')
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
