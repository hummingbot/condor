# Adding an external MCP server

Condor's agents can use tools from MCP servers you add yourself.

## Which agents see it

- **ACP agents** (Claude Code, Gemini CLI and other ACP bridges) start in the Condor directory and read the stdio
  servers in `.mcp.json` there. Condor adds its own `condor` and `mcp-hummingbot` servers per session; an entry with the
  same name is replaced by Condor's, any other name is kept.
- **pydantic-ai backends** (`ollama:`, `lmstudio:`, `openrouter:` ...) only get the servers Condor builds per session;
  they do not read `.mcp.json`.

## How

Add an entry under `mcpServers` in `.mcp.json` (keep the existing ones), then start a new agent session:

```json
"my-server": {
  "type": "stdio",
  "command": "uvx",
  "args": ["my-mcp-server"],
  "env": {}
}
```

Secrets go in `env`, not in `args` (arguments are visible in `ps`). Prefer read-only servers: an ACP agent can call any
tool the server exposes.

## Example: FTK prediction-market and funding data

[`ftk-mcp-lite`](https://github.com/0x3f97/ftk-agent-kit/tree/main/integrations) (MIT) has three read-only tools:
`ftk_btc_edge` (Polymarket BTC price-target markets vs. the options-implied probability), `ftk_polymarket_pnl`
(Polymarket wallet true PnL, or a PnL-after-fees leaderboard) and `ftk_funding_board` (best short/long venue pair and
annualized funding spread per perpetual symbol). No key needed: it uses the provider's free tier by default.

```bash
git clone https://github.com/0x3f97/ftk-agent-kit && (cd ftk-agent-kit/integrations && uv sync)
```

```json
"ftk": {
  "type": "stdio",
  "command": "uv",
  "args": ["run", "--directory", "/absolute/path/to/ftk-agent-kit/integrations", "ftk-mcp-lite"],
  "env": { "FTK_SRC": "condor" }
}
```

Then ask the agent, for example: "Use ftk_funding_board and show the five symbols with the highest funding spread
that have at least $5M daily volume." Each answer has a `pricing` field describing the provider's paid tier; nothing is
paid unless you add a payment variable to `env`. `FTK_SRC` only labels the requests as coming from Condor.

With Condor's `mcp` 2.x client the server may log one `server/discover` validation message at start-up; the client
then falls back to the standard handshake.
