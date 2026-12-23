# GluoMem for Codex

Portable plugin manifest for Codex using `gluomem-bridge` on `PATH`.

## Requirements

- `gluomem-bridge` installed on `PATH` and connected to a running `gluomemd` daemon.
- Workspace trusted in Codex so project MCP and hooks can load.

## Install

Install the plugin directory, or merge `config.toml.example` into `~/.codex/config.toml` and `hooks.json` into your Codex hooks configuration. Keep existing `[projects."..."]` trust entries intact.

## Pause

Create an empty file at `~/.gluomem/disabled` (or set `GLUOMEM_DISABLED=1`) to block tool calls and hooks immediately.
