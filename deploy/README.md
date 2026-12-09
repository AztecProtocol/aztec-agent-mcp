# What runs on the host

| Repository | Host |
|---|---|
| `aztec_agent_mcp/` | `/opt/aztec-agent-mcp/aztec_agent_mcp/` |
| `requirements.txt`, `deploy/bootstrap.sh`, `deploy/sync_keys.py`, `deploy/verify.py` | `/opt/aztec-agent-mcp/` |
| `deploy/systemd/*.service`, `deploy/systemd/*.timer` | `/etc/systemd/system/` |
| `deploy/slack-manifest.json` | The Slack app's configuration, applied by hand |

The service runs `python -m aztec_agent_mcp` from the venv with `/opt/aztec-agent-mcp` as its working directory. `sync_keys.py` and `verify.py` run on the system Python and import `aztec_agent_mcp.keys` from the same directory. Keys are issued on the host with `cd /opt/aztec-agent-mcp && python3 -m aztec_agent_mcp.keys issue <label>`, or through `sync_keys.py issue <label>`.

## `sync_keys.py` differs from the copy hosts ran before this layout

The earlier host copy seeds a fixed list of people's labels. This copy names no one. Differences, all in the `__main__` block:

1. The positional `label` (`nargs="?"`) becomes `labels` (`nargs="*"`).
2. Every label is validated against `keys.LABEL` before any Parameter Store call.
3. `initial` seeds only when labels are given, and seeds exactly those; without labels it seeds nothing and leaves the `keys-initialized` marker unset. `bootstrap.sh` calls `initial` without labels, so a fresh host running this copy issues no keys until someone runs `sync_keys.py initial <label>…` or `issue <label>`.
4. `issue` requires exactly one label.

`refresh`, `publish`, `issue()` and the marker logic are unchanged.
