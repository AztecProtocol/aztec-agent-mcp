#!/usr/bin/env bash
# Report what strict mypy would flag in the modules pyproject.toml exempts (untyped host scripts), without
# failing on findings: the list is for whoever next changes those files. Fails only if mypy cannot run.
set -euo pipefail
cd "$(dirname "$0")/.."
exempt=$(uv run --no-sync python -c '
import tomllib
with open("pyproject.toml", "rb") as f:
    overrides = tomllib.load(f)["tool"]["mypy"].get("overrides", [])
print(*(m for o in overrides if o.get("ignore_errors") for m in o["module"]))
')
args=()
for module in $exempt; do args+=(-m "$module"); done
if [ ${#args[@]} -eq 0 ]; then
  echo "No module is exempt from strict typing."
  exit 0
fi
# --config-file= ignores pyproject.toml, so the exemption does not apply here.
status=0
uv run --no-sync mypy --config-file= --cache-dir .mypy_cache/frozen --strict --enable-error-code ignore-without-code --python-version 3.12 --explicit-package-bases "${args[@]}" || status=$?
[ "$status" -le 1 ]
