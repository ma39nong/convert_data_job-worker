#!/usr/bin/env bash
set -euo pipefail
project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd -- "$project_dir"
python_path="${CONVEST_PYTHON:-$project_dir/.venv/bin/python}"
if [[ ! -x "$python_path" ]]; then
  python_path="$HOME/convert_data_job-worker/.venv/bin/python"
fi
if [[ ! -x "$python_path" ]]; then
  echo '请先按 README 建立 .venv 并安装 conversion、training 依赖，或设置 CONVEST_PYTHON。' >&2
  exit 1
fi
export PYTHONPATH="$project_dir/src${PYTHONPATH:+:$PYTHONPATH}"
exec "$python_path" -m convest.gui.server "$@"
