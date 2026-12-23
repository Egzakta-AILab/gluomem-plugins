# GluoMem for Claude Code

Portable plugin manifest for Claude Code using `gluomem-bridge` on `PATH`.

## Requirements

- `gluomem-bridge` installed on `PATH` and connected to a running `gluomemd` daemon.
- No absolute checkout paths, org defaults, or secrets are stored in this plugin.

## Install

Install the plugin from this directory or copy `.mcp.json` and `hooks/hooks.json` into your Claude Code plugin/user configuration. Ensure any legacy Python hook entries are replaced rather than stacked alongside `gluomem-bridge`.

## Pause

Create an empty file at `~/.gluomem/disabled` (or set `GLUOMEM_DISABLED=1`) to block tool calls and hooks immediately.
