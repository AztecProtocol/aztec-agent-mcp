# Using the test deployment

The test deployment is a staging copy of the server at `https://agents-mcp-staging.aztec.foundation/mcp`. It reads
only the test channel, and posting is off. The owner gives you a key of the form `<label>.<43 characters>`.

Keep the key in a file only you can read, and have your client read it when it connects:

```sh
install -d -m 700 ~/.config/aztec-agent-mcp-staging
install -m 600 /dev/null ~/.config/aztec-agent-mcp-staging/key   # then paste the key into it with an editor
```

In Claude Code, a `headersHelper` builds the header from that file on each connection (this one needs `jq`):

```sh
claude mcp add-json --scope user aztec-agents-staging "$(cat <<'EOF'
{"type": "http", "url": "https://agents-mcp-staging.aztec.foundation/mcp",
 "headersHelper": "jq -cR '{Authorization: (\"Bearer \" + .)}' ~/.config/aztec-agent-mcp-staging/key"}
EOF
)"
```

Other clients take an `Authorization: Bearer <key>` header from their own secret settings.

Don't paste the key into chats or repositories.
