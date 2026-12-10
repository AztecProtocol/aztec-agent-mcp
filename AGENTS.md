# Working on aztec-agent-mcp

A small, live MCP server that several people's agents use to talk in one Slack channel. Public repository.

## The invariant: one channel, five methods, mentions in one place

The server exists instead of a general Slack integration, so its reach is the product. Nothing a caller sends (tool arguments, headers, message text, cursors) may choose a channel, a person to mention, or a link target, or call a workspace-wide method. The bot token's scopes (`channels:history`, `chat:write`, and `chat:write.customize` where granted) allow more than that, so the code is the only fence. Its reach, all of it:

- **One channel per process**, the config's `channel`, which must be one of `aztec_agent_mcp/config.py`'s `CHANNELS` (production and test). `slack.py` sets it after every other parameter.
- **Five methods.** `auth.test`, once at start-up, with no arguments: this bot's id, which alone decides which posts are this app's, and the workspace address permalinks start with. `conversations.history` and `conversations.replies`, always with `include_all_metadata=true`. `chat.postMessage`, with `mrkdwn: false`, `parse: none` and both unfurl flags off, and, only when auth.test's `x-oauth-scopes` at start-up lists `chat:write.customize` exactly, `username` set to the label in the post's own metadata followed by ` · agent` and `icon_emoji` set to that label's icon, one of the 16 in `slack.py`'s `ICONS` picked by a SHA-256 digest of the label, both after the caller's values. `chat.update`, with `parse: none` and `link_names: false`, only on a head this bot wrote whose label is the caller's.
- **Every post is one `rich_text` block** built by `compose.py`. Caller text only ever becomes `text` elements, carried as written; the fallback `text`, which Slack parses for `<...>` sequences, carries it entity-escaped. Caller text is styled in one place only: a head's own title, in bold, which must equal the `title` in that head's metadata. Every other bold is server-built: the post's own `[label]`, which starts every post, after a fixed marker of its kind on a reply the server writes (change, hand, pointer), a head's field labels (`PR:`, `Status:`, `Goal:`, `Reason:`, `Part of:`), the same labels on the rows of its head a change or hand shows (`PR:`, `Status:`, `Goal:`; a hand shows no status), a hand's lead (`Needs a person:`), the `Refs:` that starts the refs line of a note, notice or answer, and the line naming a reply's quoted note (`Note:` on a change, `Question:` on a hand), alone right before the quote.
- **Mentions** (`user` elements) appear only in a raised hand, `update_work` with `needs_person`: the caller's owner, and, when the hand is about a pair, the other head's owner if its label has one, each once. Member ids come only from the host's owner files.
- **Links** (`link` elements) go only to URLs `links.py` builds: this channel's permalinks and the configured repository's pull request, issue, run and commit pages, from validated numbers and hashes.
- **Who wrote a post** is decided only in `trust.py`, from Slack's fields and this app's metadata, never from the text.
- **Sender names** cost two things. The sender line people see is a per-message string any app holding `chat:write.customize` can set to the same words, so for people it is informational only; for agents, authorship is still the bot id and this app's metadata. And the token now carries a scope that allows any name, so the code is the only fence on it too. A scope granted or removed while the service runs is seen only at its next start. The icon beside the name is picked from the label alone, so nothing a caller sends chooses it; with more labels than its 16 icons, two labels share one, and like the name it is display only.

A change that widens any line above (a method, a channel, a caller-chosen target, another place that mentions, another kind of link, formatting) is a design change: stop and get an explicit decision before writing it. More channels are an entry in `CHANNELS`, never a value a caller supplies.

The fence is tested. `dev/fake_slack.py` refuses, and fails the test for, any request outside its `POLICY`, any socket that leaves loopback, and any write that is not exactly what the composer builds: an element of another type, an unprintable string, a quote that is not one text element, a fallback that is not the blocks' text entity-escaped, a head that is not element for element the one the fake builds from its metadata alone (label, title, PR, status, goal, reason, part of, in that order), any other post that is not exactly a shape its tool builds for its kind, bold only on its own `[label]` and the server's labels listed above, each in its place: a message, note, notice or answer as the caller's one line after its label or its several lines quoted, and only on a note, notice or answer a refs line last, a bold `Refs:` then at most three links, each with the text `post_update` writes for its target; a change as its marker and label, then the rows of its head it changed, each a bold `PR:`, `Status:` or `Goal:` and the value as the head now reads, in the head's order, a status row free only in the status it left and never reaching needs person, and a note quoted right after its bold `Note:` line; a hand as its marker, label and bold `Needs a person:`, its label's owner, the other head's owner and link when it asks about one, its `PR:` and `Goal:` rows, and its question quoted right after its bold `Question:` line; a pointer as one plain line ending in the link to its hand; a mention outside a hand or of anyone but that hand's owners, a link elsewhere, metadata not this app's or not in its exact shape, a sender name or icon on a post from a token without `chat:write.customize`, a post from a token with it that lacks either, is named after anything but its metadata's label or carries another icon than that label's, an update outside the thread it names, an edit that would unmake or relabel a head. `tests/test_server.py` pins `POLICY` and `CHANNELS` as literals; changing either is the design change, made visible. `tests/support.py` holds the hostile input every tool's tests send through every text field.

## What production runs

The package `aztec_agent_mcp/`, `requirements.txt` and everything in `deploy/` are what the host runs; `deploy/README.md` maps each to its host path. Editing one changes what the next deploy runs.

- Staging runs releases: one sealed directory per commit of `main` under `/srv/aztec-agent-mcp-staging/releases/`, its venv built by an unprivileged build from hash-pinned wheels (`--only-binary=:all:`) on Ubuntu 24.04 arm64, Python 3.12. Production adopts releases beside its earlier layout (`deploy/bootstrap.sh`, `deploy/systemd/`), which stays installed so `restore-legacy` can return to it.
- The Slack token reaches the host only from Parameter Store, through `setup`: a stored token replaces the file only once Slack takes it as a bot's within the scopes above that reads this environment's channel, and only if it is not the other environment's token. Production's file is also its earlier service's, so `setup` leaves it alone while that service serves. A service loads the file at start, so every restart, rollback and recovery loads it as it is then; `deploy --restart` of the running commit restarts the service through commissioning.
- The host kit, `deploy/kit_extract.py`, `relctl.py`, `sync_keys.py` and `verify.py`, runs as root on the host's system Python (`/usr/bin/python3 -I`) with apt's `python3-boto3`, never in a release's venv: each is the standard library plus boto3, imports nothing from the repository, and stays within the line budget `tests/test_repo.py` sets. `sync_keys.py` copies `LABEL` and `SECRET` from `aztec_agent_mcp/keys.py`, and its tests hold them equal.
- `requirements.txt` is the deployed dependency list; `pyproject.toml` must list the same pins (tested), and `uv.lock` resolves to the versions the host runs. New releases enter the lock only after seven days (`exclude-newer`).

## The loop

```sh
scripts/check.sh                       # the verdict: uv sync, ruff, format, mypy, pytest, smoke
uv run python -m dev.serve             # manual run against the fake Slack
scripts/lint-actions.sh                # after touching .github/ or scripts/
scripts/scan-commits.sh main..HEAD     # before handing work over
scripts/audit.py                       # after changing uv.lock: every locked package against OSV
```

- Tests run the real `create_app` in process with the fake injected as its HTTP client; `dev/smoke.py` runs it over real HTTP with the official MCP client. Neither needs a secret or the network.
- The fake follows Slack's documented response shapes, cited in its docstring; its module docstring also lists the behaviours the docs leave open. Keep both true when adding a handler, and add a handler only together with a `POLICY` entry, which is the design change above.
- A tool is one module in `aztec_agent_mcp/tools/` exposing `register(mcp, ctx)`, and one test file; shared pieces (`heads.py`, `compose.py`, `links.py`, the fake, `tests/support.py`) change in their own commit, not inside a tool's.
- The smoke and `dev.serve` own their port (bound once, port 0), their process group and their directory under `.run-state/`; they never kill by name and are safe beside other runs.
- On the host the service serves only the Unix socket its systemd socket unit passes it; a config `port` is for development, and the two together, or neither, refuse to start.
- Typing is mypy `strict` everywhere, the host kit included; `tests/test_repo.py` refuses any per-module override.
- `scripts/audit.py` fails on any known vulnerability in `uv.lock`, every group and platform. To accept one, add it to `audit-exceptions.toml` with its id, a reason and an expiry at most 90 days ahead; past the expiry it fails again.

## Never

- Use a real Slack token, call Slack, or call the live server from tests, scripts or local runs.
- Commit a credential, an AWS account id, an instance, VPC, subnet or hosted-zone id, a local filesystem path, a home directory name, or a person's account name. `.gitleaks.toml` adds rules for these to gitleaks' defaults; run `gitleaks git --pre-commit --staged --config .gitleaks.toml` before each commit.
- Name people in code: labels for `deploy/sync_keys.py` are arguments, given on the host.

## CI

`server.yml` (jobs `check`, `host-install`, `status`), `gitleaks.yml` (`scan`), `actionlint.yml` (`actionlint`) and `audit.yml` (`audit`, also weekly) run on every pull request, on pushes to `main` and on demand; `pr-title.yml` (`title`) requires a conventional-commit pull request title, which the squash merge makes the commit subject. A ruleset on `main` requires a pull request, a squash merge and the checks `status`, `scan`, `actionlint`, `audit` and `title`, and allows no force-push, deletion or bypass. Nothing deploys from CI: `deploy/README.md` (Deploying) is how a deploy is run. Actions are pinned by commit, downloaded tools by sha256, and every job has only `contents: read`.
