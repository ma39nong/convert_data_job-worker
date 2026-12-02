#!/usr/bin/env bash
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"
config="$root/configs/capture.descfly.yaml"
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
exec nice -n 15 ionice -c 3 "$root/.venv/bin/python" -u -m convest.capture.cli run --config "$config"
