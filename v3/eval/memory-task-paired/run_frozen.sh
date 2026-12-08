#!/usr/bin/env bash
# Run from v3/ with a new, task-scoped evidence directory name.
set -euo pipefail
: "${1:?supply a fresh evidence directory name}"
[[ "$1" =~ ^[a-zA-Z0-9_-]+$ ]]
v3_root=$(pwd -P)
[[ -f "$v3_root/pyproject.toml" && -f "$v3_root/eval/memory-task-paired/freeze.json" ]]
repo_root=$(git rev-parse --show-toplevel)
runtime_sha=${MI2_PAIRED_SOURCE_SHA:-$(git rev-parse HEAD)}
[[ "$runtime_sha" =~ ^[0-9a-f]{40}$ ]]
git cat-file -e "$runtime_sha^{commit}"
runtime_copy=$(mktemp -d -t magr-paired-runtime-XXXXXXXX)
trap 'rm -rf -- "$runtime_copy"' EXIT
git -C "$repo_root" archive "$runtime_sha" v3/src v3/migrations v3/config v3/tests v3/web v3/pyproject.toml | tar -xf - -C "$runtime_copy"
ln -s "$v3_root/.env" "$runtime_copy/v3/.env"
ln -s "$v3_root/.local" "$runtime_copy/v3/.local"
evidence_dir="$repo_root/docs/memory-intelligence-v2/evidence/.local"
output="$evidence_dir/$1"
[[ ! -e "$output" && ! -e "$output.log" ]]
export PYTHONPATH="$runtime_copy/v3/src:$runtime_copy/v3/tests"
export MGAR_V3_BGE_PYTHON="$v3_root/.local/bge-runtime/bin/python"
export MGAR_V3_BGE_MODEL_PATH="$v3_root/.local/models/bge-m3"
export MI2_PAIRED_RUNTIME_SHA="$runtime_sha"
export MI2_PAIRED_OUTPUT="$output"
controller=eval/memory-task-paired/run.py
if [[ "${2:-}" == "--run-app" ]]; then controller=eval/memory-task-paired/run_app.py; fi
"$v3_root/.local/evaluation-venv/bin/python" -m pytest -qs "$controller" --basetemp="$runtime_copy/pytest-work" --junitxml="$output.xml" > "$output.log" 2>&1
"$v3_root/.local/evaluation-venv/bin/python" eval/memory-task-paired/report.py "$output"
