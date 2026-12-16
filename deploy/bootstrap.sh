#!/bin/bash
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get -o Acquire::Retries=4 update -qq
apt-get -o Acquire::Retries=4 install -y -qq caddy python3-venv python3-boto3 ca-certificates
install -d -m 0755 /opt/aztec-agent-mcp /etc/aztec-agent-mcp /etc/aztec-agent-mcp/keys
python3 -m venv /opt/aztec-agent-mcp/venv
/opt/aztec-agent-mcp/venv/bin/pip install --no-cache-dir --only-binary=:all: --require-hashes --no-deps -r /opt/aztec-agent-mcp/requirements.txt
printf '%s\n' PUBLIC_ORIGIN=https://agents-mcp.aztec.foundation > /etc/aztec-agent-mcp/service.env
/usr/bin/python3 - <<'PY'
import os, boto3
from pathlib import Path
os.umask(0o077)
ssm = boto3.client("ssm",region_name="eu-west-2")
token = ssm.get_parameter(Name="/aztec-agent-mcp/slack-bot-token",WithDecryption=True)["Parameter"]["Value"]
if not token.startswith("xoxb-"):
    raise RuntimeError("Dedicated Slack bot parameter is invalid")
Path("/etc/aztec-agent-mcp/slack-bot-token").write_text(token)
PY
PYTHONPATH=/opt/aztec-agent-mcp /usr/bin/python3 /opt/aztec-agent-mcp/sync_keys.py initial
cat > /etc/caddy/Caddyfile <<'EOF'
{
    auto_https disable_redirects
}
agents-mcp.aztec.foundation {
    tls {
        issuer acme {
            disable_http_challenge
        }
    }
    handle /mcp {
        reverse_proxy 127.0.0.1:8765
    }
    handle {
        respond 404
    }
}
EOF
caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
systemctl daemon-reload
systemctl enable --now aztec-agent-mcp.service aztec-agent-mcp-keys.timer caddy.service
systemctl reload caddy.service
