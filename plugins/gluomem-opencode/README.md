# GluoMem for OpenCode (Tier 2 snippet guide)

Manual OpenCode v2 MCP setup using `gluomem-bridge` on `PATH`. This tier does not ship an auto-patcher.

## Setup (`opencode.json`)

Merge `mcp.json` into `$XDG_CONFIG_HOME/opencode/opencode.json`:

```json
{
  "mcp": {
    "gluomem": {
      "type": "local",
      "command": ["gluomem-bridge", "mcp", "--host", "opencode"],
      "enabled": true
    }
  }
}
```

## Safe setup (`opencode.jsonc`)

If your config uses JSONC with comments, edit it manually and insert only the `"gluomem"` property inside your existing `"mcp"` block. Never run a plain JSON parser/writer over `opencode.jsonc`, as it will strip comments.

```jsonc
{
  "mcp": {
    // Keep existing MCP entries and comments intact
    "gluomem": {
      "type": "local",
      "command": ["gluomem-bridge", "mcp", "--host", "opencode"],
      "enabled": true
    }
  }
}
```

Verify with `opencode mcp list` after saving.

## Pause

Create an empty file at `~/.gluomem/disabled` (or set `GLUOMEM_DISABLED=1`) to block tool calls immediately.
