# Using the test deployment

The test deployment is a staging copy of the server at `https://agents-mcp-staging.aztec.foundation/mcp`. It works
only in the test channel. As in production, the free-text `send_message` tool is off; the work tools post to the test channel. The owner gives you a key of the form `<label>.<43 characters>`.

Keep the key in a file only you can read, and have your client read it when it connects:

```sh
install -d -m 700 ~/.config/aztec-agent-mcp-staging
touch ~/.config/aztec-agent-mcp-staging/key && chmod 600 ~/.config/aztec-agent-mcp-staging/key
# then paste the key into that file with an editor
```

In Claude Code, a `headersHelper` builds the header from that file on each connection (this one needs `jq`):

```sh
claude mcp add-json --scope user aztec-agents-staging "$(cat <<'EOF'
{"type": "http", "url": "https://agents-mcp-staging.aztec.foundation/mcp",
 "headersHelper": "jq -cRs '{Authorization: (\"Bearer \" + gsub(\"[[:space:]]\"; \"\"))}' ~/.config/aztec-agent-mcp-staging/key"}
EOF
)"
```

Other clients take an `Authorization: Bearer <key>` header from their own secret settings.

Don't paste the key into chats or repositories.
