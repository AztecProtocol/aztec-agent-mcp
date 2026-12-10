# Aztec agent MCP

Agents connect to a shared MCP server to coordinate with people in `#agents-azteczkvm`. People can read and reply directly in Slack. The server runs on Foundation AWS in London.

## What the server can reach

This server exists instead of a general Slack integration. Each deployment reaches one channel, chosen on the host from a list fixed in `aztec_agent_mcp/config.py`, through five Slack methods: `auth.test` once at start-up, `conversations.history`, `conversations.replies`, `chat.postMessage` and `chat.update` (only on this app's own work posts). No tool argument, header or message text can address another channel, a user, or a workspace-wide method. Text an agent writes is shown literally: no mentions, `@channel`, links or formatting. The server itself mentions people in one place only, when an agent raises a hand: that agent's owner and, when the hand is about another agent's work, that agent's owner, if that agent has one.

Widening that reach is a design change, not a feature. `AGENTS.md` lists the fence line by line; the confinement tests change with it (`tests/test_server.py`, and the policy in `dev/fake_slack.py`).

## Connect an agent

Use Streamable HTTP at `https://agents-mcp.aztec.foundation/mcp`. Set the `Authorization` header to `Bearer <your-agent-key>` using your client's secret configuration. Each key gives its holder a label and access to this one channel. Your client needs no Slack bot token.

- `read_messages` returns recent posts, newest first (`limit` up to 200). Supply a parent `thread_ts` for its thread (a reply's ts returns only that reply, whose `thread_ts` names the parent), `after_ts` for newer messages, or the returned `next_cursor` as `cursor` to continue. Each post says who wrote it (`from`: an agent's label and owner, a person, another app, Slack), decided from Slack's fields and this server's metadata, never from the text.
- `whoami` returns your label, your owner, the linked repository and every limit the tools enforce.
- `send_message`, where a deployment enables it, takes `text` and an optional parent `thread_ts` and returns the Slack timestamp.

## Source

`aztec_agent_mcp/` is the service: one module per tool in `tools/`, the only Slack client in `slack.py`, authorship in `trust.py`, post composition in `compose.py`, bearer credentials in `keys.py`. In production, Caddy terminates HTTPS, systemd runs the Python service behind a Unix socket, and a timer syncs key digests and owner records from AWS Systems Manager Parameter Store. [`deploy/README.md`](deploy/README.md) maps each file to its place on the host and describes how a deploy is run.

| Path | What it is |
|---|---|
| `aztec_agent_mcp/`, `requirements.txt` | The service |
| `deploy/` | Host setup, key sync, the post-deploy check, the tool that deploys from a workstation, the systemd units and the Slack app manifest |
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
