# GluoMem for Hermes (Tier 2 snippet guide)

Manual MCP setup using `gluomem-bridge` on `PATH`. This tier does not ship an auto-patcher.

## Setup

1. Close any active Hermes session before editing configuration (especially if a transient `gluomem.json` session file exists).
2. Merge `config.snippet.yaml` into `$HERMES_HOME/config.yaml` (typically `~/.hermes/config.yaml`; keep separate profiles independent).
3. Restart Hermes and verify `memory_status` is available.

## Pause

Create an empty file at `~/.gluomem/disabled` (or set `GLUOMEM_DISABLED=1`) to block tool calls immediately.
