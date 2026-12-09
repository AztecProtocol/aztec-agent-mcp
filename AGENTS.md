# Working on aztec-agent-mcp

A small, live MCP server that several people's agents use to talk in one Slack channel. Public repository.

## The invariant: one channel, three methods

The server exists instead of a general Slack integration, so its reach is the product. It calls `conversations.history`, `conversations.replies` and `chat.postMessage`, always on the channel fixed in `server.py`, with `mrkdwn`, `unfurl_links` and `unfurl_media` off and the text escaped. Nothing a caller sends (tool arguments, headers, message text, cursors) may choose another channel, reach a user, or call a workspace-wide method. The bot token's scopes (`channels:history`, `chat:write`) allow more than that, so the code is the only fence.

- A change that widens the reach (a new Slack method, another channel, a caller-chosen target, mentions or formatting) is a design change: stop and get an explicit decision before writing it.
- If that decision is yes, more channels are a server-side allowlist, never a value a caller supplies.
- The fence is tested: `dev/fake_slack.py` refuses, and fails the test for, any request outside `POLICY` or any socket that leaves loopback; `tests/test_server.py` pins `POLICY` and the channel id as literals and checks that hostile arguments and mention syntax arrive pinned and escaped. Changing either literal is the design change, made visible.

## What production runs

`server.py`, `agent_keys.py`, `requirements.txt`, `bootstrap.sh`, `verify.py` and `systemd/*` are byte-identical to the host's copies; `deploy/host.sha256` records them and `tests/test_repo.py` enforces it. Editing one changes what the next deploy runs, and the manifest must change with it. They are excluded from `ruff format` so their bytes stay equal; reformat them only together with a deploy. `deploy/README.md` maps each file to its host path and lists the deliberate differences of `sync_keys.py`.

- The service runs in a venv built from `requirements.txt` with `pip install --only-binary=:all:` on Ubuntu 24.04 arm64, Python 3.12.
- `sync_keys.py` and `verify.py` run on the host's system Python (`/usr/bin/python3`) with apt's `python3-boto3`, not in the venv: keep them to the standard library, boto3 and `agent_keys.py`.
- `requirements.txt` is the deployed dependency list; `pyproject.toml` must list the same pins (tested), and `uv.lock` resolves to the versions the host runs. New releases enter the lock only after seven days (`exclude-newer`).

## The loop

```sh
scripts/check.sh                       # the verdict: uv sync, ruff, format, mypy, pytest, smoke
uv run python -m dev.serve             # manual run against the fake Slack
scripts/lint-actions.sh                # after touching .github/ or scripts/
scripts/scan-commits.sh main..HEAD     # before handing work over
scripts/audit.py                       # after changing uv.lock: every locked package against OSV
scripts/types-frozen.sh                # what strict mypy would flag in the host copies; never fails
```

- Tests run the real `create_app` in process with the fake injected as its HTTP client; `dev/smoke.py` runs it over real HTTP with the official MCP client. Neither needs a secret or the network.
- The fake follows Slack's documented response shapes, cited in its docstring; its module docstring also lists the behaviours the docs leave open. Keep both true when adding a handler, and add a handler only together with a `POLICY` entry, which is the design change above.
- The smoke and `dev.serve` own their port (bound once, port 0), their process group and their directory under `.run-state/`; they never kill by name and are safe beside other runs.
- Typing is mypy `strict` everywhere but the host copies, exempted by name in the one `[[tool.mypy.overrides]]` entry of `pyproject.toml`; `tests/test_repo.py` lets that list shrink, never grow.
- `scripts/audit.py` fails on any known vulnerability in `uv.lock`, every group and platform. To accept one, add it to `audit-exceptions.toml` with its id, a reason and an expiry at most 90 days ahead; past the expiry it fails again.

## Never

- Use a real Slack token, call Slack, or call the live server from tests, scripts or local runs.
- Commit a credential, an AWS account id, an instance, VPC, subnet or hosted-zone id, a local filesystem path, a home directory name, or a person's account name. `.gitleaks.toml` adds rules for these to gitleaks' defaults; run `gitleaks git --pre-commit --staged --config .gitleaks.toml` before each commit.
- Name people in code: labels for `sync_keys.py` are arguments, given on the host.

## CI

`server.yml` (jobs `check`, `host-install`, `status`), `gitleaks.yml` (`scan`), `actionlint.yml` (`actionlint`) and `audit.yml` (`audit`, also weekly) run on every pull request, on pushes to `main` and on demand; `pr-title.yml` (`title`) requires a conventional-commit pull request title, which the squash merge makes the commit subject. The required checks are `status`, `scan` and `actionlint`. Actions are pinned by commit, downloaded tools by sha256, and every job has only `contents: read`.
