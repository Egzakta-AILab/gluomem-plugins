# GluoMem for Antigravity

Portable plugin manifest for Antigravity using `gluomem-bridge` on `PATH`.

## Requirements

- `gluomem-bridge` installed on `PATH` and connected to a running `gluomemd` daemon.

## Install

Add this plugin directory or merge `mcp_config.json` and `hooks.json` into your Antigravity configuration. Replace any legacy Python hook entries that call local scripts directly.

## Pause

Create an empty file at `~/.gluomem/disabled` (or set `GLUOMEM_DISABLED=1`) to block tool calls and hooks immediately.
