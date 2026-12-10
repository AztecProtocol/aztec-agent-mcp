# What runs on the host

One VM serves two environments behind one Caddy: production at `agents-mcp.aztec.foundation`, staging at `agents-mcp-staging.aztec.foundation`. Both run releases installed by the host kit; production adopts them beside its earlier layout, which stays installed so it can return to it.

## The host kit

| Repository | Host |
|---|---|
| `deploy/kit_extract.py`, `relctl.py`, `sync_keys.py`, `verify.py` | `/opt/aztec-agent-mcp-host/kits/<digest>/`, root-owned, with the commit in `COMMIT`; `/opt/aztec-agent-mcp-host/<env>.kit` points at the one an environment uses |
| `aztec_agent_mcp/` and the hash-pinned requirements, from one commit of `main` | `/srv/aztec-agent-mcp-<env>/releases/<commit>/`, sealed root-owned; `current` and `previous` link into `releases/` |
| `relctl.rendered()` | Every config, unit and Caddy file `setup` and `deploy` install, byte for byte; a dry run prints exactly these |
| `deploy/config.example.toml` | The shape of staging's `/etc/aztec-agent-mcp-staging/config.toml` and production's `/etc/aztec-agent-mcp/release.toml` |
| `deploy/slack-manifest.json` | The Slack app's configuration, applied by hand |

- `kit_extract.py` installs a kit from a payload only when its four files match the reviewed digest. `relctl.py` does the rest as root, each action under the host lock and bound to the reviewed kit and releases: `setup` (idempotent), `deploy` (build unless sealed, switch, commission, roll back on failure; redeploying the previous commit is the rollback, after `setup` of that commit when it carries another kit; the commit that runs answers `unchanged` once commissioning passes, unless `--restart` switches to it again, which restarts its service), `teardown` (staging only: stops the environment and drops its units, release and kit pointers and Caddy site; releases, config and keys stay, and the next deploy needs `setup` first), `restore-legacy` (production only, below) and the read-only `status`.
- A release is built by an unprivileged transient unit that runs no release code; root then refuses any link or node it did not expect before taking the tree over.
- Units are named `aztec-agent-mcp-<env>.{socket,service}` and `aztec-agent-mcp-<env>-keys.{service,timer}`; paths carry `-staging` for staging and no suffix for production (`/etc/aztec-agent-mcp`, `/srv/aztec-agent-mcp`, `/run/aztec-agent-mcp`).
- The service runs `python -m aztec_agent_mcp <config>` from its release's venv as a `DynamicUser`, serving only the Unix socket `app.sock` under its `/run` directory that its socket unit passes it (root:caddy, 0660). Its Slack token arrives through `LoadCredential`, which reads `slack-bot-token` once, at the service's start.
- Caddy's main `Caddyfile` only turns the admin endpoint off and imports one `aztec-agent-mcp*.caddy` fragment per environment. Every change to `/etc/caddy` is validated on a copy first, then installed, restarted and probed, and put back on any failure.
- `sync_keys.py refresh --env <env>`, every minute, mirrors `<prefix>/client-keys` as SHA-256 digests into `keys/` and `<prefix>/owners` as `<label>.json` records into `owners/`. Each record is exactly `{"name": ..., "user_id": ...}` (a member id, `U` or `W` then capitals and digits), root-owned 0644 and replaced atomically; the service reads it on every use, and a label without a valid record has no owner. A label's `user_id` never changes once mirrored.
- `setup` mirrors the Slack token from Parameter Store into `slack-bot-token` on every run, except on production while the earlier service serves (enabled, active, or Caddy's route): that service loads the same file, so until then it is fetched only when missing. Both values are compared stripped, as the service strips what it loads. A different stored value replaces the file, atomically, only if it is a bot token (`xoxb-`), is not the token in the other environment's file on this host, and Slack takes it: `auth.test` answers 200 with `ok`, a bot, both scopes the service needs and none outside `chat:write.customize`, and `conversations.history` with `limit=1` reads this environment's channel; nothing either answers is kept. Otherwise, or when the read fails, the file stays and a failed `slack-token` check says why; with no file to keep, `setup` refuses. A written token shows as an ok `slack-token` check. Production's `deploy` makes the same Slack check on the file before it touches the service. The service loads the file when it starts, so a written token reaches it at its next start: `deploy --restart` of the running commit, any other deploy, a rollback, a recovery and `restore-legacy` each load the file as it is then. The check cannot tell this app's bot from another bot with the same scopes that is also a member of this environment's channel.
- `verify.py` commissions a switch: the app answers on its socket and through Caddy, the commission key authenticates, the tool set is exactly the release's, staging and production stay apart, and staging's token is scoped as expected, with whether sender names are on.

## Deploying

Nothing deploys from CI. A person runs `deploy/deployctl.py` from a workstation, `uv run python -m deploy.deployctl <action> --env <env>` at the repository root, and it runs one host action through SSM Run Command. It needs AWS credentials for the profile named in the gitignored `deploy/local.toml`, which holds `account`, `region`, `instance`, `profile` and `[repo]` (`owner/name` per environment); none of those values belongs in this repository.

- **A dry run is the default.** A host action prints the exact script it would send, notes to read beside it, and the script's sha256. `setup`'s notes are the kit's digest, the diff of root code since the installed kit and every file it installs; `deploy`'s are the host's state and the commits since the one that runs. Nothing is sent without `--apply --target <env> --script-sha <that sha256>`: the target must equal `--env`, and a script that differs from the one read is refused.
- **Only commits of `main`.** `setup` and `deploy` take `--commit`, which must be an ancestor of the fetched `origin/main`. The kit and the release are read from that commit through git, never from the working tree.
- **Every action is bound to what the host ran when it was last read.** `status --apply` is read-only and records the environment's kit and commit under `~/.cache/aztec-agent-mcp-deployctl/`. The other actions carry that record in their script, and the host answers `stale` when it has moved since. Apply `status` before the first action and after each one.
- **Staging first.** For a commit `C`, on staging and then on production:
  1. `status`.
  2. `setup --commit C`, only when `C` carries another kit than the one installed: `deploy` refuses with `run setup first` until then. Read the diff of root code it prints, apply it, then `status` again.
  3. `deploy --commit C`. The host builds the release unless it is sealed there, switches to it, restarts the service and commissions it.
  4. `status`.
- **Results.** The host ends every action with one `RESULT` line of JSON that carries its checks. `ok` (`status`, `setup`), `deployed` and `unchanged` are success; after a `deploy`, `deployctl` also requires a 401 for an anonymous POST to the environment's public address. `refused`, `stale` and `busy` (another action holds the host lock, or a build still runs) changed nothing. `rolled_back` means the new release failed commissioning and the previous one serves again. `failed` means a step failed: its reason names it, and `status` shows where the host stands. `broken` means recovery did not come back healthy, and the host needs a person. With no `RESULT` line the action was interrupted: apply `status`.
- **Rolling back** is deploying the previous commit, which stays sealed on the host, after `setup` of that commit when it carries another kit.
- **A new Slack token or scope** (the app was reinstalled, or its scopes changed): store the bot token in Parameter Store at `<prefix>/slack-bot-token`, then apply `setup`, which takes it as the host kit's section describes and shows an ok `slack-token` check when it wrote one, then `deploy --restart --commit <the commit that runs>`, since the service reads the token only when it starts.
- A build needs 400 MB of free disk and 400 MB of available memory, and the host has no swap: a `deploy` short of either is refused.
- `build --commit C` prints the commit's kit digest and each payload's files and size without contacting the host.

## Keys and owners

`deployctl` writes both into Parameter Store from a workstation, printing what it would write unless given `--apply --target <env>`. The mirror picks a change up on its next run, about a minute later, and the service reads it on its next use: nothing restarts.

- `issue --env <env> --label <label> --name <name> --user-id <member id>` starts a label: a new key and, beside it, its owner (`--no-owner` for a key nobody owns). It refuses a label that already has a key, since replacing one would cut off whoever holds it.
- `own --env <env> --label <label> --name <name> --user-id <member id>`, with no `--no-owner`, gives a label that already has a key the owner it lacks. It writes `<prefix>/owners/<label>` alone, after checking by name that the key exists: the key is never read, decrypted or replaced, so its holder keeps using it. An identical record is left as it is; a record for another member is refused, since a label never changes hands, and so is one naming the same member differently.
- `commission`, the label commissioning authenticates as, never takes an owner, since losing its key as below would stop every deploy: it is issued with `--no-owner`.

An owner record is hard to undo, so check the member id before `--apply`. The mirror never deletes an owner file it wrote on the host. If the record in Parameter Store is later deleted, made invalid or changed to another member, the mirror withholds the label's key and deletes its digest, so the label stops authenticating, until the record names the same member again or the host's owner file is removed by hand. A changed name alone is applied.

## Production and its earlier layout

`deploy/bootstrap.sh` and `deploy/systemd/` describe how production was first installed under `/opt/aztec-agent-mcp/`: `aztec-agent-mcp.service` serving `127.0.0.1:8765`, and `aztec-agent-mcp-keys.timer` running the earlier `sync_keys.py`, which this repository no longer carries. The host keeps those files, and nothing here modifies them. Production's Caddy fragment, `aztec-agent-mcp.caddy`, is the one switch between the two layouts.

- `setup --env production` installs the kit, `release.toml` and the kit's key mirror. It hands the mirror over only when the kit's first run keeps every digest the earlier mirror wrote; otherwise the earlier timer is enabled again.
- The first `deploy` adopts releases: it starts the release beside the earlier service, points the fragment at the release socket, restarts Caddy, and stops the earlier service only once the public probe and commissioning pass. Any failure returns to the earlier service. Later deploys switch releases as staging's do.
- `restore-legacy` starts the earlier service, waits for it on its port, points the fragment back, restarts Caddy, and only then stops and unregisters the release. Releases, the kit, its key mirror and `release.toml` stay.
- `status --env production` reports which side serves (`mode`), the fragment's upstream, each earlier unit's state and whether any release unit is left (`release_absent`).
