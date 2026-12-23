# GluoMem for Gemini CLI (Tier 2 snippet guide)

Manual MCP setup using `gluomem-bridge` on `PATH`. This tier does not ship an auto-patcher.

## Setup

Merge the `gluomem` entry from `settings.snippet.json` (or `mcp.json`) into the `mcpServers` object of `~/.gemini/settings.json`, leaving your other servers and settings untouched.

Verify `gluomem-bridge` is available on `PATH`, then restart Gemini CLI.

## Pause

Create an empty file at `~/.gluomem/disabled` (or set `GLUOMEM_DISABLED=1`) to block tool calls immediately.
