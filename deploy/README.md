# What runs on the host

`host.sha256` records the bytes of eight files the production host runs, by host path. The repository copies match it byte for byte (`tests/test_repo.py` enforces this), so on a host that passes the check those eight files equal this repository's copies.

| Repository | Host |
|---|---|
| `server.py`, `agent_keys.py`, `requirements.txt`, `bootstrap.sh`, `verify.py` | `/opt/aztec-agent-mcp/` |
| `systemd/*.service`, `systemd/*.timer` | `/etc/systemd/system/` |
| `sync_keys.py` | `/opt/aztec-agent-mcp/`, older version (below) |

Check a host, as root on it, against a commit of this repository:

```sh
manifest=$(mktemp) &&
  curl -fsSL -o "$manifest" https://raw.githubusercontent.com/AztecProtocol/aztec-agent-mcp/<commit>/deploy/host.sha256 &&
  sha256sum --check --strict "$manifest"
```

These files are kept unformatted (`[tool.ruff.format] exclude` in `pyproject.toml`) so their bytes stay equal to the host's; formatting them belongs with their next deploy.

## `sync_keys.py` differs from the host copy

The host copy seeds a fixed list of people's labels. This copy names no one, so it is left out of `host.sha256`. Hunks, all in the `__main__` block:

1. The positional `label` (`nargs="?"`) becomes `labels` (`nargs="*"`).
2. Every label is validated against `agent_keys.LABEL` before any Parameter Store call.
3. `initial` seeds only when labels are given, and seeds exactly those; without labels it seeds nothing and leaves the `keys-initialized` marker unset. The host's `bootstrap.sh` calls `initial` without labels, so a fresh host running this copy issues no keys until someone runs `sync_keys.py initial <label>…` or `issue <label>`.
4. `issue` requires exactly one label.

`refresh`, `publish`, `issue()` and the marker logic are unchanged.
