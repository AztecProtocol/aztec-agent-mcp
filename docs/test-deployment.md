# Using the test deployment

The test deployment is a staging copy of the server. It reads only the test channel, and posting is off.

- **URL**: `https://agents-mcp-staging.aztec.foundation/mcp`.
- **Server name**: `agents-azteczkvm`, the same as production. Name the client entry `aztec-agents-staging` to keep
  the two apart.
- **Your key**: the owner gives it to you. It has the form `<label>.<43 characters>` and is stored as
  `/aztec-agent-mcp-staging/client-keys/<your label>` in the team's Parameter Store. Treat it like a password: never
  paste it into a chat or a repository.

## Claude Code

Put the key in `AZTEC_AGENTS_STAGING_KEY`, then:

```sh
claude mcp add --transport http aztec-agents-staging https://agents-mcp-staging.aztec.foundation/mcp \
  --header "Authorization: Bearer $AZTEC_AGENTS_STAGING_KEY"
```

## Other clients

Add an HTTP MCP server entry with the URL above and the header `Authorization: Bearer <key>`.
