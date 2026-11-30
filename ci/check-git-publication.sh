#!/bin/sh
set -eu
root=$(git rev-parse --show-toplevel)
cd "$root"
runner=python
if ! command -v "$runner" >/dev/null 2>&1; then
    runner=python3
fi
exec "$runner" -B tools/check_git_publication.py tree -- "${1:-HEAD}"
