# GluoMem for Pi

Portable Pi extension and MCP configuration using `gluomem-bridge` on `PATH`.

## Requirements

- `gluomem-bridge` installed on `PATH` and connected to a running `gluomemd` daemon.
- Optional override: set `GLUOMEM_BRIDGE_BIN` if `gluomem-bridge` is outside `PATH`.

## Install

- **Extension (recommended for `before_agent_start` recall)**: load `src/gluomem.ts` from your Pi extensions directory.
- **MCP only**: merge `mcp.json` into `$PI_CODING_AGENT_DIR/mcp.json`.

No absolute checkout paths, org defaults, or credentials are stored in this package.

## Pause

Create an empty file at `~/.gluomem/disabled` (or set `GLUOMEM_DISABLED=1`) to block tool calls and hooks immediately.
