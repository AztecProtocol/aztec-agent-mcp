import os
from pathlib import Path

import httpx
import uvicorn

from aztec_agent_mcp.app import create_app

config_dir = Path("/etc/aztec-agent-mcp")
credential = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "slack-bot-token"
app = create_app(
    credential.read_text().strip(),
    os.environ["PUBLIC_ORIGIN"],
    config_dir / "keys",
    httpx.AsyncClient(timeout=15, trust_env=False),
)
uvicorn.run(app, host="127.0.0.1", port=8765, proxy_headers=False, access_log=False)
