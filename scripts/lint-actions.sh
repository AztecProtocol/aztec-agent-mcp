#!/usr/bin/env bash
# Lint the workflows (actionlint) and the shell scripts they run (shellcheck).
set -euo pipefail
cd "$(dirname "$0")/.."
for tool in actionlint shellcheck; do
  command -v "$tool" >/dev/null || {
    echo "$tool is not on PATH; CI pins actionlint 1.7.12 (.github/workflows/actionlint.yml)" >&2
    exit 127
  }
done
actionlint
shellcheck scripts/*.sh
