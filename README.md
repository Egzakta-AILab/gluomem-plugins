# GluoMem Plugins

Cross-platform lifecycle hooks and dual-target MCP server for Claude Code, OpenAI Codex CLI, Antigravity, and generic stdio MCP coding harnesses.

## Structure

- `shared/routing.py`: Pure-stdlib `git remote origin` + `egzakta/` meta-repo router, pre-storage secret scrubber, subagent/Guardian transcript skip logic, and SQLite outbox with circuit breaker.
- `shared/gluomem_hook.py`: Sub-300 ms CLI hook entrypoint (`session-start`, `prompt-recall`, `stop-capture`, `flush`).
- `shared/gluomem_mcp_bridge.py`: Dual-target JSON-RPC 2.0 stdio MCP server (`memory_recall`, `memory_remember`, `memory_status` with `target="auto"|"company"|"local"|"both"` and optional `cwd`).
- `plugins/gluomem-claude/`: Claude Code plugin (`hooks/hooks.json`, `.mcp.json`, skills, commands).
- `plugins/gluomem-codex/`: Codex CLI plugin (`.codex-plugin/plugin.json`, `hooks.json`, `.mcp.json`, skills, commands).
- `plugins/gluomem-antigravity/`: Antigravity plugin (`plugin.json`, `hooks.json` with `SessionStart` + `Stop`, `mcp_config.json`, skills, commands).

## Tests

```bash
python3 -m pytest tests/test_plugins.py -v
```
