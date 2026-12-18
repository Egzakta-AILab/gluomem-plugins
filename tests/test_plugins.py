"""Unit tests for gluomem-plugins pure-stdlib routing, hooks, outbox, and MCP manifests."""

from __future__ import annotations

import json
import sys
from pathlib import Path

PLUGINS_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGINS_ROOT / "shared"))

from gluomem_hook import run_hook  # noqa: E402
from gluomem_mcp_bridge import call_tool, dispatch_rpc  # noqa: E402
from routing import (  # noqa: E402
    OutboxDB,
    is_subagent_or_guardian,
    resolve_route,
    scrub_secrets,
)


def test_cross_platform_routing_and_manifests(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GLUOMEM_HOME", str(tmp_path / ".gluomem"))

    # Egzakta meta-repo routes to company with sub-project tag
    egz_sub = tmp_path / "egzakta" / "kvark-sparkle"
    egz_sub.mkdir(parents=True)
    r_work = resolve_route(egz_sub, principal="mikhail")
    assert r_work.target == "company"
    assert r_work.project == "kvark-sparkle"
    assert r_work.tenant_id == "egzakta"

    # Non-work game folder routes strictly to local
    game_dir = tmp_path / "Games" / "BlazeRunner"
    game_dir.mkdir(parents=True)
    r_game = resolve_route(game_dir, principal="mikhail")
    assert r_game.target == "local"
    assert r_game.tenant_id == "local"

    # Secret scrubbing and subagent skip
    fake = "sk-or-v1-" + ("ab12cd34" * 4)
    cleaned, kinds = scrub_secrets(f"token={fake}")
    assert fake not in cleaned
    assert kinds
    assert is_subagent_or_guardian("/tmp/proj/subagents/a-1.jsonl")
    assert is_subagent_or_guardian("/tmp/rollout.jsonl", {"agent_role": "guardian"})

    # Stop capture queues offline in SQLite outbox without crashing when server is down
    out_stop = run_hook(
        "stop-capture",
        "antigravity",
        {
            "cwd": str(egz_sub),
            "session_id": "s-1",
            "last_assistant_message": f"Configured Ed25519 JWKS verification without leaking {fake}.",
        },
        flush_now=False,
    )
    assert out_stop["queued"] is True
    assert out_stop["target"] == "company"
    assert fake not in json.dumps(out_stop)
    ob = OutboxDB()
    assert ob.pending_counts().get("company") == 1
    ob.close()

    # Check MCP JSON-RPC initialize & tools/list
    init_r = dispatch_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init_r and init_r["result"]["serverInfo"]["name"] == "gluomem-bridge"
    tools_r = dispatch_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = {t["name"] for t in tools_r["result"]["tools"]}
    assert names == {"memory_recall", "memory_remember", "memory_status"}

    # Verify slots=True RouteDecision serializes via asdict() in generic hook and memory_status
    generic_start = run_hook("session-start", "generic", {"cwd": str(egz_sub)})
    assert generic_start["route"]["target"] == "company"
    assert generic_start["route"]["project"] == "kvark-sparkle"

    monkeypatch.setenv("GLUOMEM_CWD", str(egz_sub))
    status_res = call_tool("memory_status", {})
    assert status_res["active_route"]["target"] == "company"
    assert status_res["active_route"]["project"] == "kvark-sparkle"

    status_game = call_tool("memory_status", {"cwd": str(game_dir)})
    assert status_game["active_route"]["target"] == "local"
    assert status_game["active_route"]["project"] == "BlazeRunner"

    # Verify plugin manifests
    claude_hooks = json.loads((PLUGINS_ROOT / "plugins/gluomem-claude/hooks/hooks.json").read_text())
    assert set(claude_hooks["hooks"].keys()) == {"SessionStart", "UserPromptSubmit", "Stop"}

    codex_manifest = json.loads((PLUGINS_ROOT / "plugins/gluomem-codex/.codex-plugin/plugin.json").read_text())
    assert codex_manifest["name"] == "gluomem-codex"

    agy_hooks = json.loads((PLUGINS_ROOT / "plugins/gluomem-antigravity/hooks.json").read_text())
    assert set(agy_hooks["gluomem"].keys()) == {"SessionStart", "Stop"}
    assert "PreInvocation" not in agy_hooks["gluomem"]
