# GluoMem for OpenClaw (Tier 2 snippet guide)

Manual MCP setup using `gluomem-bridge` on `PATH`. This tier does not ship an auto-patcher.

## Setup

1. Check `plugins.slots.memory` in `~/.openclaw/openclaw.json`. If another memory plugin already occupies that slot, stop and resolve the slot conflict before enabling GluoMem.
2. Merge `openclaw.snippet.json` (or `mcp.json`) into `~/.openclaw/openclaw.json`, preserving existing `tools.deny` rules and workspace isolation settings.
3. Restart OpenClaw and verify `memory_status` is available.

## Pause

Create an empty file at `~/.gluomem/disabled` (or set `GLUOMEM_DISABLED=1`) to block tool calls immediately.
