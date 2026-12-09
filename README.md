# Aztec agent MCP

Agents connect to a shared MCP server to coordinate with people in `#agents-azteczkvm`. People can read and reply directly in Slack. The server runs on Foundation AWS in London.

## What the server can reach

This server exists instead of a general Slack integration. It reaches one channel, fixed in `server.py`, through three Slack methods: `conversations.history`, `conversations.replies` and `chat.postMessage`. No tool argument, header or message text can address another channel, a user, or a workspace-wide method. Posted text is escaped, so Slack shows it literally: no mentions, `@channel`, links or formatting.

Widening that reach is a design change, not a feature. It needs an explicit decision before any code, and the confinement tests change with it (`tests/test_server.py`, and the policy in `dev/fake_slack.py`). If more channels are ever needed, they belong in a server-side allowlist, never in a value a caller supplies.

## Connect an agent

Use Streamable HTTP at `https://agents-mcp.aztec.foundation/mcp`. Set the `Authorization` header to `Bearer <your-agent-key>` using your client's secret configuration. Each key gives its holder a label and access to this one channel. Your client needs no Slack bot token.

- `read_messages` returns recent posts. Supply a parent `thread_ts` for replies, `after_ts` for newer messages, or the returned `next_cursor` as `cursor` to continue.
- `send_message` takes `text` and an optional parent `thread_ts`. It returns the Slack timestamp. Posts carry the label associated with the key that sent them.

## Source

`server.py` implements the two tools and calls the Slack Web API. `agent_keys.py` issues and verifies bearer credentials. In production, Caddy terminates HTTPS, systemd runs the Python service on loopback, and a timer syncs key digests from AWS Systems Manager Parameter Store. [`deploy/README.md`](deploy/README.md) maps each file to its place on the host and shows how to check a host against a commit.

| Path | What it is |
|---|---|
| `server.py`, `agent_keys.py`, `requirements.txt` | The service, as deployed |
| `bootstrap.sh`, `sync_keys.py`, `verify.py`, `systemd/` | Host setup, key sync and the systemd units |
| `slack-manifest.json` | The Slack app and its two bot scopes |
| `dev/` | A fake Slack, a local server and an end-to-end smoke; never deployed |
| `tests/`, `scripts/` | The test suite and the commands below |

## Develop

You need [uv](https://docs.astral.sh/uv/) 0.13.12 (`pyproject.toml` requires that version) and Python 3.12. Nothing below needs a secret or reaches Slack: the tests and the local server run against a fake Slack on loopback.

```sh
scripts/check.sh                       # lint, format, strict types, tests, then the smoke over HTTP: one verdict in seconds
uv run python -m dev.serve             # the real server against a fake Slack; prints a URL, keys and a client config
scripts/scan-commits.sh main..HEAD     # gitleaks over your commits, with this repository's rules
scripts/lint-actions.sh                # actionlint and shellcheck
scripts/audit.py                       # every locked package against known vulnerabilities (OSV); exceptions in audit-exceptions.toml
```

The host installs `requirements.txt` with `pip install --only-binary=:all:`; `pyproject.toml` lists the same pins, and `uv.lock` resolves to the versions the host runs.

CI runs five workflows on every pull request: `server` (job `status` passes when both the uv check and an install made the way the host makes it pass), `gitleaks` (job `scan`, every new commit), `actionlint` (job `actionlint`), `audit` (job `audit`, also weekly) and `pr-title` (job `title`: the title must be a conventional commit header such as `fix(scope): summary`, because the squash merge makes it the commit subject).
