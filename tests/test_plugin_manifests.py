"""Validate JSON/TOML/YAML syntax, portable gluomem-bridge invocations, and 6-tool contract across all 9 plugins."""

from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGINS_DIR = ROOT / "plugins"
SHARED_DIR = ROOT / "shared"
sys.path.insert(0, str(SHARED_DIR))

import gluomem_mcp_bridge  # noqa: E402

EXPECTED_TOOLS = {
    "memory_status",
    "memory_workspaces",
    "memory_recall",
    "memory_remember",
    "memory_update",
    "memory_propose_share",
}

TIER1_PLUGINS = {
    "gluomem-claude": "claude",
    "gluomem-codex": "codex",
    "gluomem-antigravity": "antigravity",
    "gluomem-pi": "pi",
    "gluomem-cursor": "cursor",
}

TIER2_PLUGINS = {
    "gluomem-gemini": "gemini",
    "gluomem-opencode": "opencode",
    "gluomem-hermes": "hermes",
    "gluomem-openclaw": "openclaw",
}

ALL_PLUGINS = {**TIER1_PLUGINS, **TIER2_PLUGINS}


def _assert_no_abs_user_path(value: str, origin: Path) -> None:
    forbidden_prefix = "/Us" + "ers/"
    assert forbidden_prefix not in value, f"Absolute user path in {origin}: {value}"
    assert "/ABSOLUTE/" not in value, f"Placeholder absolute path in {origin}: {value}"


def _extract_hook_commands(obj: Any) -> list[str]:
    commands: list[str] = []
    if isinstance(obj, dict):
        if isinstance(obj.get("command"), str):
            commands.append(obj["command"])
        for val in obj.values():
            commands.extend(_extract_hook_commands(val))
    elif isinstance(obj, list):
        for item in obj:
            commands.extend(_extract_hook_commands(item))
    return commands


def test_all_nine_plugin_directories_present() -> None:
    present = {p.name for p in PLUGINS_DIR.iterdir() if p.is_dir()}
    assert present == set(ALL_PLUGINS.keys())


def test_all_json_toml_yaml_files_parse_cleanly() -> None:
    yaml = pytest.importorskip("yaml")
    for plugin_name in ALL_PLUGINS:
        pdir = PLUGINS_DIR / plugin_name
        assert (pdir / "README.md").is_file(), f"Missing README.md in {plugin_name}"
        for path in pdir.rglob("*"):
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            _assert_no_abs_user_path(text, path)
            if path.suffix == ".json":
                parsed = json.loads(text)
                assert isinstance(parsed, dict), f"Expected JSON object in {path}"
            elif path.suffix == ".toml" or path.name.endswith(".toml.example"):
                parsed = tomllib.loads(text)
                assert isinstance(parsed, dict), f"Expected TOML table in {path}"
            elif path.suffix in {".yaml", ".yml"}:
                parsed = yaml.safe_load(text)
                assert isinstance(parsed, dict), f"Expected YAML mapping in {path}"


@pytest.mark.parametrize("plugin_name,host", sorted(ALL_PLUGINS.items()))
def test_plugin_mcp_invokes_portable_gluomem_bridge(plugin_name: str, host: str) -> None:
    pdir = PLUGINS_DIR / plugin_name
    if plugin_name == "gluomem-antigravity":
        mcp_path = pdir / "mcp_config.json"
    elif plugin_name in {"gluomem-claude", "gluomem-codex"}:
        mcp_path = pdir / ".mcp.json"
    else:
        mcp_path = pdir / "mcp.json"
    assert mcp_path.is_file(), f"Missing MCP manifest: {mcp_path}"
    data = json.loads(mcp_path.read_text(encoding="utf-8"))

    if plugin_name == "gluomem-opencode":
        entry = data["mcp"]["gluomem"]
        assert entry["type"] == "local"
        assert entry["enabled"] is True
        assert entry["command"] == ["gluomem-bridge", "mcp", "--host", host]
    else:
        entry = data["mcpServers"]["gluomem"]
        assert entry["command"] == "gluomem-bridge"
        assert entry["args"] == ["mcp", "--host", host]


def test_tier1_manifests_and_hooks() -> None:
    # Claude Code
    claude_dir = PLUGINS_DIR / "gluomem-claude"
    assert json.loads((claude_dir / ".claude-plugin" / "plugin.json").read_text())["name"] == "gluomem-claude"
    claude_hooks = json.loads((claude_dir / "hooks" / "hooks.json").read_text())
    assert set(claude_hooks["hooks"].keys()) == {"SessionStart", "UserPromptSubmit", "PreCompact", "Stop"}
    for cmd in _extract_hook_commands(claude_hooks):
        assert cmd.startswith("gluomem-bridge hook ") and cmd.endswith(" --host claude")

    # Codex
    codex_dir = PLUGINS_DIR / "gluomem-codex"
    assert json.loads((codex_dir / ".codex-plugin" / "plugin.json").read_text())["name"] == "gluomem-codex"
    codex_hooks = json.loads((codex_dir / "hooks.json").read_text())
    assert set(codex_hooks.keys()) == {"SessionStart", "UserPromptSubmit", "Stop"}
    for cmd in _extract_hook_commands(codex_hooks):
        assert cmd.startswith("gluomem-bridge hook ") and cmd.endswith(" --host codex")
    codex_toml = tomllib.loads((codex_dir / "config.toml.example").read_text())
    assert codex_toml["mcp_servers"]["gluomem"] == {
        "command": "gluomem-bridge",
        "args": ["mcp", "--host", "codex"],
    }

    # Antigravity
    agy_dir = PLUGINS_DIR / "gluomem-antigravity"
    assert json.loads((agy_dir / "plugin.json").read_text())["name"] == "gluomem-antigravity"
    agy_hooks = json.loads((agy_dir / "hooks.json").read_text())
    assert set(agy_hooks["gluomem"].keys()) == {"SessionStart", "Stop"}
    assert "PreInvocation" not in agy_hooks["gluomem"]
    for cmd in _extract_hook_commands(agy_hooks):
        assert cmd.startswith("gluomem-bridge hook ") and cmd.endswith(" --host antigravity")

    # Pi
    pi_dir = PLUGINS_DIR / "gluomem-pi"
    pi_pkg = json.loads((pi_dir / "package.json").read_text())
    assert pi_pkg["name"] == "gluomem-pi"
    ext_path = pi_dir / "src" / "gluomem.ts"
    ext_src = ext_path.read_text(encoding="utf-8")
    assert "before_agent_start" in ext_src
    assert "gluomem-bridge" in ext_src
    assert '"hook", "prompt-recall", "--host", "pi"' in ext_src
    assert '"mcp", "--host", "pi"' in ext_src
    for tool_name in EXPECTED_TOOLS:
        assert f'name: "{tool_name}"' in ext_src

    # Cursor
    cursor_dir = PLUGINS_DIR / "gluomem-cursor"
    assert json.loads((cursor_dir / "plugin.json").read_text())["name"] == "gluomem-cursor"
    cursor_hooks = json.loads((cursor_dir / "hooks.json").read_text())
    assert cursor_hooks["version"] == 1
    assert set(cursor_hooks["hooks"].keys()) == {"beforeSubmitPrompt", "stop"}
    for cmd in _extract_hook_commands(cursor_hooks):
        assert cmd.startswith("gluomem-bridge hook ") and cmd.endswith(" --host cursor")


def test_tier2_snippets_and_no_auto_patchers() -> None:
    yaml = pytest.importorskip("yaml")
    for plugin_name in TIER2_PLUGINS:
        pdir = PLUGINS_DIR / plugin_name
        assert json.loads((pdir / "plugin.json").read_text())["name"] == plugin_name
        assert not list(pdir.glob("*.py")), f"Tier 2 must not ship auto-patcher scripts: {plugin_name}"

    gemini_snippet = json.loads((PLUGINS_DIR / "gluomem-gemini" / "settings.snippet.json").read_text())
    assert gemini_snippet["mcpServers"]["gluomem"] == {
        "command": "gluomem-bridge",
        "args": ["mcp", "--host", "gemini"],
    }

    opencode_readme = (PLUGINS_DIR / "gluomem-opencode" / "README.md").read_text()
    assert "opencode.jsonc" in opencode_readme and "comments" in opencode_readme.lower()

    hermes_cfg = yaml.safe_load((PLUGINS_DIR / "gluomem-hermes" / "config.snippet.yaml").read_text())
    assert hermes_cfg["mcp_servers"]["gluomem"] == {
        "command": "gluomem-bridge",
        "args": ["mcp", "--host", "hermes"],
    }

    openclaw_snippet = json.loads((PLUGINS_DIR / "gluomem-openclaw" / "openclaw.snippet.json").read_text())
    assert openclaw_snippet["mcpServers"]["gluomem"] == {
        "command": "gluomem-bridge",
        "args": ["mcp", "--host", "openclaw"],
    }
    openclaw_readme = (PLUGINS_DIR / "gluomem-openclaw" / "README.md").read_text()
    assert "plugins.slots.memory" in openclaw_readme


def test_shared_mcp_bridge_exposes_exact_six_tool_contract() -> None:
    tool_names = {tool["name"] for tool in gluomem_mcp_bridge.TOOLS}
    assert tool_names == EXPECTED_TOOLS
