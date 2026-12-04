#!/usr/bin/env bash
set -euo pipefail
project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
site="${GUI_NATIVE_SITE:-$project_dir/outputs/gui/native-runtime}"
python_path="${CONVEST_PYTHON:-$project_dir/.venv/bin/python}"
if [[ ! -x "$python_path" ]]; then
  python_path="$HOME/convert_data_job-worker/.venv/bin/python"
fi
"$python_path" -m pip install --upgrade --target "$site" 'av==17.0.0' 'mcap-ros2-support==0.6.0' 'Pillow>=10,<13'
echo "原生运行环境已准备：$site；旧30Hz环境不变。"
