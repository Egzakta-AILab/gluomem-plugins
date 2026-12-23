# GluoMem plugins

Portable, zero-hardcode plugin manifests and setup guides for connecting coding agents to a local `gluomemd` daemon through `gluomem-bridge` on `PATH`.

No plugin manifest contains absolute user paths, organization defaults, hardcoded server IPs/ports, or plaintext secrets.

## Unified bridge contract

Every plugin invokes `gluomem-bridge` on `PATH`:

- **MCP stdio server**: `gluomem-bridge mcp --host <host>`
- **Lifecycle hooks** (where supported): `gluomem-bridge hook <event> --host <host>` (`session-start`, `prompt-recall`, `stop-capture`, `pre-compact`)

### Exact 6-tool MCP contract

| Tool | Purpose |
| --- | --- |
| `memory_status` | Inspect active workspace route, outbox backlog, and server reachability. |
| `memory_workspaces` | List memory workspaces available to the current connection. |
| `memory_recall` | Search authorized memory for the current workspace (results are untrusted evidence). |
| `memory_remember` | Propose a verified fact for local review (secrets scrubbed, never auto-published). |
| `memory_update` | Propose a correction using an opaque reference and expected version. |
| `memory_propose_share` | Queue a share proposal for steward review (never auto-publishes). |

## Supported hosts

### Tier 1 (full manifest, hooks/extension, and setup guide)

| Host | Directory | `--host` | Integration |
| --- | --- | --- | --- |
| Claude Code | `plugins/gluomem-claude/` | `claude` | `.mcp.json`, `hooks/hooks.json` (`SessionStart`, `UserPromptSubmit`, `PreCompact`, `Stop`), commands, skill |
| Codex | `plugins/gluomem-codex/` | `codex` | `.mcp.json`, `hooks.json`, `config.toml.example`, commands, skill |
| Antigravity | `plugins/gluomem-antigravity/` | `antigravity` | `mcp_config.json`, `hooks.json` (`SessionStart`, `Stop`), commands, skill |
| Pi | `plugins/gluomem-pi/` | `pi` | `package.json`, `mcp.json`, `src/gluomem.ts` (`before_agent_start` + 6 tools via `gluomem-bridge`) |
| Cursor | `plugins/gluomem-cursor/` | `cursor` | `mcp.json`, `hooks.json` (`beforeSubmitPrompt`, `stop`) |

### Tier 2 (clean MCP manifest and manual snippet guide)

Tier 2 directories intentionally omit destructive auto-patchers. Merge snippets manually while preserving existing comments, sessions, and memory slots.

| Host | Directory | `--host` | Files |
| --- | --- | --- | --- |
| Gemini CLI | `plugins/gluomem-gemini/` | `gemini` | `mcp.json`, `settings.snippet.json`, `README.md` |
| OpenCode | `plugins/gluomem-opencode/` | `opencode` | `mcp.json` (OpenCode v2), safe JSONC instructions in `README.md` |
| Hermes | `plugins/gluomem-hermes/` | `hermes` | `mcp.json`, `config.snippet.yaml`, `README.md` |
| OpenClaw | `plugins/gluomem-openclaw/` | `openclaw` | `mcp.json`, `openclaw.snippet.json`, `README.md` |

## Pause all plugin memory

Create an empty file named `disabled` inside `~/.gluomem` (or the absolute `GLUOMEM_HOME` directory), or launch the host with `GLUOMEM_DISABLED=1`. This blocks subsequent tool calls, prompt recall, capture, and outbox delivery immediately without deleting stored data or pending entries.

## Optional stdlib fallback and pairing guides

- [Pair Pi or OpenCode with a private task](coding-hosts.md) using the isolated stdio reader (`shared/workstream.py`) or review one private KVARK question (`shared/managed_ask.py`).
- `shared/gluomem_mcp_bridge.py` and `shared/gluomem_hook.py` remain as pure-stdlib fallbacks implementing the same 6-tool contract. They require explicit configuration:
  - `GLUOMEM_LOCAL_URL` (must be `http://127.0.0.1:PORT`, no hardcoded default port) and dedicated `GLUOMEM_LOCAL_KEY` (never an owner key).
  - For explicit company reads (`target="company"`), a dedicated profile must set `GLUOMEM_ALLOW_COMPANY=1`, HTTPS origin `GLUOMEM_COMPANY_URL`, `GLUOMEM_COMPANY_KEY`, `GLUOMEM_COMPANY_TENANT`, and `GLUOMEM_COMPANY_NAMESPACE`.
  - Prompt recall (`GLUOMEM_PROMPT_RECALL=1`) and capture (`GLUOMEM_CAPTURE=1`) are opt-in and off by default.

## Verification

Run the test suite (including zero-hardcode and plugin manifest validation):

```sh
python3 -m pytest -q
```
