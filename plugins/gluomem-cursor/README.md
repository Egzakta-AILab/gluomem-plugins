# GluoMem for Cursor

Portable MCP and hooks manifest for Cursor using `gluomem-bridge` on `PATH`.

## Requirements

- `gluomem-bridge` installed on `PATH` and connected to a running `gluomemd` daemon.

## Install

Merge `mcp.json` into `~/.cursor/mcp.json` (or a workspace `.cursor/mcp.json`) and optionally merge `hooks.json` into `~/.cursor/hooks.json`.

## Pause

Create an empty file at `~/.gluomem/disabled` (or set `GLUOMEM_DISABLED=1`) to block tool calls and hooks immediately.
