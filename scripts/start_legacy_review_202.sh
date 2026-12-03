#!/usr/bin/env bash
set -euo pipefail
TASK_LEGACY_REVIEW_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
TASK_REVIEW_DATA="${LEGACY_REVIEW_DATA_ROOT:-/data/data-demo/real/tomato/data/mcap/sharpa/full-block-more/dagger-data-early}"
TASK_REVIEW_CACHE="${LEGACY_REVIEW_CACHE:-$TASK_LEGACY_REVIEW_ROOT/runtime/legacy-review-cache}"
if [[ ! -d "$TASK_REVIEW_DATA" ]]; then
  echo "服务器数据目录不存在：$TASK_REVIEW_DATA" >&2
  echo '请在 202 服务器运行，或设置 LEGACY_REVIEW_DATA_ROOT。' >&2
  exit 1
fi
exec "$TASK_LEGACY_REVIEW_ROOT/scripts/start_legacy_review.sh" \
  --root "$TASK_REVIEW_DATA" --cache "$TASK_REVIEW_CACHE" --no-browser "$@"
