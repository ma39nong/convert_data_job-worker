#!/usr/bin/env bash
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"
config="$root/configs/capture.descfly.yaml"
exec "$root/.venv/bin/python" "$root/scripts/install_capture_service.py" --config "$config" --apply
