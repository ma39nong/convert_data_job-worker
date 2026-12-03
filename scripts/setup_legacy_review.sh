#!/usr/bin/env bash
set -euo pipefail
TASK_LEGACY_REVIEW_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$TASK_LEGACY_REVIEW_ROOT"

# uv can supply Python 3.11 on servers whose system Python is older.
TASK_REVIEW_UV="${LEGACY_REVIEW_UV:-uv}"
if ! command -v "$TASK_REVIEW_UV" >/dev/null 2>&1 && [[ -z "${LEGACY_REVIEW_UV:-}" && -x runtime/bin/uv ]]; then
  TASK_REVIEW_UV="$TASK_LEGACY_REVIEW_ROOT/runtime/bin/uv"
fi
if command -v "$TASK_REVIEW_UV" >/dev/null 2>&1; then
  if [[ ! -x .venv/bin/python ]]; then
    "$TASK_REVIEW_UV" venv --python 3.11 .venv
  fi
  "$TASK_REVIEW_UV" pip install --python .venv/bin/python -e '.[legacy-review]'
else
  TASK_REVIEW_PYTHON="${LEGACY_REVIEW_PYTHON:-python3}"
  "$TASK_REVIEW_PYTHON" -c 'import sys; assert sys.version_info >= (3, 11), "需要 Python 3.11+；可设置 LEGACY_REVIEW_PYTHON 或使用 uv"'
  if [[ ! -x .venv/bin/python ]]; then
    "$TASK_REVIEW_PYTHON" -m venv .venv
  fi
  .venv/bin/python -m pip install -e '.[legacy-review]'
fi
