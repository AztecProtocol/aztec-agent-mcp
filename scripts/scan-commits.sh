#!/usr/bin/env bash
# Scan the commits of the repository in the current directory with this repository's gitleaks
# rules: a range (<base>..<head>, the commits in head but not in base) or --all of history.
set -euo pipefail
config="$(cd "$(dirname "$0")/.." && pwd)/.gitleaks.toml"

usage() {
  echo "usage: $0 <base>..<head> | --all" >&2
  exit 2
}

[ $# -eq 1 ] || usage
command -v gitleaks >/dev/null || {
  echo "gitleaks is not on PATH; CI pins 8.30.1 (.github/workflows/gitleaks.yml)" >&2
  exit 127
}

if [ "$1" = --all ]; then
  scope=--all
else
  case "$1" in *..*) ;; *) usage ;; esac
  # gitleaks exits 0 after scanning zero commits of a range it cannot resolve, so check both ends first.
  ends=()
  for end in "${1%%..*}" "${1#*..}"; do
    sha=$(git rev-parse --quiet --verify "$end^{commit}") || {
      echo "not a commit: '$end'" >&2
      exit 1
    }
    ends+=("$sha")
  done
  scope="${ends[0]}..${ends[1]}"
  [ -n "$(git rev-list "$scope")" ] || {
    echo "no commits in $1" >&2
    exit 1
  }
fi

# Without --diff-merges git log prints no diff for a merge commit, so a value added while
# resolving a merge would go unscanned.
gitleaks git --no-banner --redact --verbose --config "$config" --log-opts="--diff-merges=first-parent $scope" .
