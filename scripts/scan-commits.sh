#!/usr/bin/env bash
# Scan the commits of the repository in the current directory, contents and messages, with
# this repository's gitleaks rules: a range (<base>..<head>, the commits in head but not in
# base) or --all of history.
set -euo pipefail
config="$(cd "$(dirname "$0")/.." && pwd)/.gitleaks.toml"

usage() {
  printf '%s\n' "usage: $0 <base>..<head> | --all" >&2
  exit 2
}

[ $# -eq 1 ] || usage
if [ "$1" = --all ]; then
  scope=--all
else
  case "$1" in *..*) ;; *) usage ;; esac
  ends=()
  for end in "${1%%..*}" "${1#*..}"; do
    sha=$(git rev-parse --quiet --verify "$end^{commit}") || {
      printf '%s\n' "not a commit: '$end'" >&2
      exit 1
    }
    ends+=("$sha")
  done
  scope="${ends[0]}..${ends[1]}"
fi
# gitleaks reports success after scanning zero commits, so an empty scope must fail here.
[ -n "$(git rev-list -n 1 "$scope" 2>/dev/null)" ] || {
  printf '%s\n' "no commits in $1" >&2
  exit 1
}
command -v gitleaks >/dev/null || {
  echo "gitleaks is not on PATH; CI pins 8.30.1 (.github/workflows/gitleaks.yml)" >&2
  exit 127
}

# No --verbose: a finding's printed line can carry other values, and CI logs are public.
# Without --diff-merges git log prints no diff for a merge, so a value added while resolving
# one would go unscanned.
flags=(--no-banner --redact --ignore-gitleaks-allow --config "$config")
# gitleaks git skips every file in the default path allowlist, which extending the default
# rules always brings in. Read from stdin, added lines carry no path for it to match. --text
# also reads what git deems binary, hence sed under LC_ALL=C. Each hunk header becomes "@@",
# replaced before ">" is stripped so no added line becomes one, and no match spans two hunks.
added=(git log --diff-merges=first-parent -p -U0 --text --no-textconv --no-color --format= --output-indicator-new='>' "$scope")
if ! gitleaks git "${flags[@]}" --log-opts="--no-color --diff-merges=first-parent $scope" . ||
  ! "${added[@]}" | LC_ALL=C sed -n -e 's/^@@.*/@@/p' -e 's/^>//p' | gitleaks stdin "${flags[@]}" ||
  ! git log --format=%B "$scope" | gitleaks stdin "${flags[@]}"; then
  quoted=$(printf '%q ' "${flags[@]}")
  printf '%s\n' "To see the findings, run locally: gitleaks git --verbose ${quoted}--log-opts='--no-color --diff-merges=first-parent $scope' ." >&2
  printf '%s\n' "for added lines in any path: $(printf '%q ' "${added[@]}")| LC_ALL=C sed -n -e 's/^@@.*/@@/p' -e 's/^>//p' | gitleaks stdin --verbose ${quoted% }" >&2
  printf '%s\n' "and for commit messages: git log --format=%B $scope | gitleaks stdin --verbose ${quoted% }" >&2
  exit 1
fi
