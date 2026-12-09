#!/usr/bin/env bash
# Report what strict mypy would flag in the modules pyproject.toml exempts (host copies), without
# failing on findings: the list is for whoever next changes those files. Fails only if mypy cannot run.
set -euo pipefail
cd "$(dirname "$0")/.."
mapfile -t files < <(uv run --no-sync python -c '
import tomllib
with open("pyproject.toml", "rb") as f:
    overrides = tomllib.load(f)["tool"]["mypy"]["overrides"]
print(*(m + ".py" for o in overrides if o.get("ignore_errors") for m in o["module"]), sep="\n")
')
# --config-file= ignores pyproject.toml, so the exemption does not apply here.
status=0
uv run --no-sync mypy --config-file= --cache-dir .mypy_cache/frozen --strict --python-version 3.12 --explicit-package-bases "${files[@]}" || status=$?
[ "$status" -le 1 ]
