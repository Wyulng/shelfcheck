#!/usr/bin/env sh
# Thin wrapper around the repository's existing unittest suite.
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT"

exec "${PYTHON:-python}" -m unittest discover -s tests -v
