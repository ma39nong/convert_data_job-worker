#!/usr/bin/env bash
set -euo pipefail
TASK_LEGACY_REVIEW_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$TASK_LEGACY_REVIEW_ROOT"
if [[ ! -x .venv/bin/python ]]; then
  echo '缺少 Python 环境，请先运行 ./scripts/setup_legacy_review.sh' >&2
  exit 1
fi
exec .venv/bin/python -m convest.legacy_review.server "$@"
