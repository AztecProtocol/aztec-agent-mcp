# What runs on the host

One VM serves two environments behind one Caddy: production at `agents-mcp.aztec.foundation`, staging at `agents-mcp-staging.aztec.foundation`. Staging runs releases installed by the host kit; production still runs the earlier layout until it adopts releases.

## The host kit (staging today)

| Repository | Host |
|---|---|
| `deploy/kit_extract.py`, `relctl.py`, `sync_keys.py`, `verify.py` | `/opt/aztec-agent-mcp-host/kits/<digest>/`, root-owned, with the commit in `COMMIT`; `/opt/aztec-agent-mcp-host/<env>.kit` points at the one an environment uses |
| `aztec_agent_mcp/` and the hash-pinned requirements, from one commit of `main` | `/srv/aztec-agent-mcp-<env>/releases/<commit>/`, sealed root-owned; `current` and `previous` link into `releases/` |
| `relctl.rendered()` | Every config, unit and Caddy file `setup` and `deploy` install, byte for byte; a dry run prints exactly these |
| `deploy/config.example.toml` | The shape of `/etc/aztec-agent-mcp-<env>/config.toml` |
| `deploy/slack-manifest.json` | The Slack app's configuration, applied by hand |

- `kit_extract.py` installs a kit from a payload only when its four files match the reviewed digest. `relctl.py` does the rest as root, each action under the host lock and bound to the reviewed kit and releases: `setup` (idempotent), `deploy` (build unless sealed, switch, commission, roll back on failure; redeploying the previous commit is the rollback), `teardown` (stops the environment and drops its units, release and kit pointers and Caddy site; releases, config and keys stay, and the next deploy needs `setup` first) and the read-only `status`.
- A release is built by an unprivileged transient unit that runs no release code; root then refuses any link or node it did not expect before taking the tree over.
- The service runs `python -m aztec_agent_mcp /etc/aztec-agent-mcp-<env>/config.toml` from its release's venv as a `DynamicUser`, serving only the Unix socket `/run/aztec-agent-mcp-<env>/app.sock` that its socket unit passes it (root:caddy, 0660). Its token arrives through `LoadCredential`.
- Caddy's main `Caddyfile` only turns the admin endpoint off and imports one `aztec-agent-mcp*.caddy` fragment per environment. Every change to `/etc/caddy` is validated on a copy first, then installed, restarted and probed, and put back on any failure.
- `sync_keys.py refresh --env <env>`, every minute, mirrors `<prefix>/client-keys` as SHA-256 digests into `keys/` and `<prefix>/owners` as `<label>.json` records into `owners/`. Each record is exactly `{"name": ..., "user_id": ...}` (a member id, `U` or `W` then capitals and digits), root-owned 0644 and replaced atomically; the service reads it on every use, and a label without a valid record has no owner. A label's `user_id` never changes once mirrored.
- `verify.py` commissions a switch: the app answers on its socket and through Caddy, the commission key authenticates, the tool set is exactly the release's, staging and production stay apart, and staging's token is scoped as expected.

## Production (earlier layout)

`deploy/bootstrap.sh` and `deploy/systemd/` describe how production was first installed under `/opt/aztec-agent-mcp/`, serving `127.0.0.1:8765`. The host still runs the copies installed then, including the earlier `sync_keys.py` (`initial`, and `refresh` without `--env`), which this repository no longer carries. Nothing here reinstalls them: production moves to the host kit in its own change.
