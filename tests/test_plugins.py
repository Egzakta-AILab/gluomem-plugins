"""Unit and subprocess integration tests for gluomem-plugins routing, filters, outbox, hooks, and MCP."""

from __future__ import annotations

import json
import math
import os
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

PLUGINS_ROOT = Path(__file__).resolve().parents[1]
SHARED_DIR = PLUGINS_ROOT / "shared"
sys.path.insert(0, str(SHARED_DIR))

from gluomem_hook import flush_outbox, run_hook  # noqa: E402
from gluomem_mcp_bridge import call_tool, dispatch_rpc  # noqa: E402
from routing import (  # noqa: E402
    OutboxDB,
    RouteDecision,
    is_chatter_only,
    is_subagent_or_guardian,
    resolve_route,
    scrub_secrets,
    stable_event_id,
)


def _free_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    for var in list(os.environ):
        if var.startswith("GLUOMEM_"):
            monkeypatch.delenv(var)
    monkeypatch.setenv("GLUOMEM_HOME", str(tmp_path / ".gluomem"))


def test_path_remote_and_stale_overrides_never_authorize_sharing(tmp_path):
    repo = tmp_path / "org" / "project-alpha"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "config").write_text(
        '[remote "origin"]\nurl = https://token@github.com/example-org/project-alpha.git\n'
    )
    home = tmp_path / ".gluomem"
    home.mkdir()
    (home / "config.toml").write_text(f'[routing]\nwork_folders = ["{tmp_path.as_posix()}"]')
    for path in (repo, r"C:\dev\org\project-beta", tmp_path / "other"):
        route = resolve_route(path)
        assert (route.target, route.tenant_id, route.namespace) == ("local", "local", "personal")
        assert "token" not in str(route)


def test_explicit_company_read_only(monkeypatch):
    calls = []
    def request(*args):
        calls.append(args)
        return {"hits": []}

    monkeypatch.setattr("gluomem_mcp_bridge._http_json", request)
    monkeypatch.setenv("GLUOMEM_SERVICE_KEY", "ignored")
    args = {"query": "Who reviews this?", "target": "company", "cwd": "org/project-beta"}
    for name, value in (("ALLOW_COMPANY", "1"), ("COMPANY_URL", "https://example.invalid"),
                        ("COMPANY_KEY", "dedicated"), ("COMPANY_TENANT", "acme"),
                        ("COMPANY_NAMESPACE", "shared_work")):
        with pytest.raises(ValueError):
            call_tool("memory_recall", args)
        monkeypatch.setenv("GLUOMEM_" + name, value)
    with pytest.raises(ValueError):
        call_tool("memory_recall", dict(args, target="both"))
    with pytest.raises(ValueError):
        call_tool("memory_remember", {"content": "do not send", "target": "company"})
    with pytest.raises(ValueError):
        call_tool("memory_recall", dict(args, target="auto"))
    monkeypatch.setenv("GLUOMEM_LOCAL_URL", "https://example.invalid")
    monkeypatch.setenv("GLUOMEM_LOCAL_KEY", "local")
    with pytest.raises(ValueError):
        call_tool("memory_recall", dict(args, target="local"))
    assert not calls
    assert call_tool("memory_recall", args)["resolved_route"] == "company"
    assert len(calls) == 1 and calls[0][2] == "dedicated"
    assert calls[0][3].tenant_id == "acme"
    assert calls[0][3].namespace == "shared_work"
    assert "extra_scopes" not in calls[0][4]


def test_memory_propose_share_never_auto_publishes(tmp_path):
    res = call_tool(
        "memory_propose_share",
        {"reference": "ref-123", "target_workspace": "ws-shared", "rationale": "Team decision"},
    )
    assert res["published"] is False
    assert res["queued_for_steward_review"] is True
    outbox = OutboxDB()
    try:
        rows = outbox.list_pending()
        assert len(rows) == 1
        payload = json.loads(rows[0]["payload_json"])
        assert payload["kind"] == "share_proposal"
        assert payload["auto_publish"] is False
        assert payload["require_review"] is True
    finally:
        outbox.close()


def test_no_success_for_missing_receipt(monkeypatch):
    monkeypatch.setenv("GLUOMEM_LOCAL_URL", "http://127.0.0.1:18080")
    monkeypatch.setenv("GLUOMEM_LOCAL_KEY", "local")
    monkeypatch.setattr("gluomem_mcp_bridge._http_json", lambda *args: {"status": "queued"})
    with pytest.raises(ValueError, match="receipt"):
        call_tool("memory_remember", {"content": "Proposed local change."})


def test_pause_stops_hooks_mcp_and_flush(tmp_path, monkeypatch):
    home = tmp_path / ".gluomem"
    payload = {"prompt": "A sufficiently long private prompt."}
    assert run_hook("stop-capture", "generic", payload) == {"continue": True}
    assert run_hook("prompt-recall", "generic", payload) == {"continue": True}
    assert not home.exists()
    monkeypatch.setenv("GLUOMEM_CAPTURE", "1")
    monkeypatch.setenv("GLUOMEM_PROMPT_RECALL", "1")
    monkeypatch.setenv("GLUOMEM_LOCAL_KEY", "fixture")
    monkeypatch.setattr("gluomem_hook._post_json", lambda *a, **kw: pytest.fail("unexpected post"))
    payload["last_assistant_message"] = "Review the assistant's changes."
    assert run_hook("stop-capture", "generic", payload)["queued"]
    outbox = OutboxDB()
    outbox.enqueue(event_id="old", route=RouteDecision("company", "acme", "user", "shared_work", "A", "old"), payload_json="{}")
    assert flush_outbox(outbox, target="company") == 0
    (home / "disabled").touch()
    for mode in ("stop-capture", "session-start", "prompt-recall"):
        assert run_hook(mode, "generic", payload, flush_now=True) == {"continue": True}
    assert dispatch_rpc({"id": 1, "method": "tools/list"})["result"]["tools"] == []
    for name in ("memory_recall", "memory_status", "memory_remember"):
        with pytest.raises(ValueError, match="disabled"):
            call_tool(name, {})
    assert flush_outbox(outbox) == 0
    assert outbox.pending_counts() == {"local": 1, "company": 1}
    outbox.close()
    (home / "disabled").unlink()
    monkeypatch.setenv("GLUOMEM_DISABLED", "1")
    assert run_hook("stop-capture", "generic", payload) == {"continue": True}


def test_stop_never_captures_prompts_or_untyped_content(tmp_path, monkeypatch):
    monkeypatch.setenv("GLUOMEM_CAPTURE", "1")
    payload = {"prompt": "A private user prompt", "content": "Unattributed user data"}
    for extra in ({}, {"assistant_message": {"nested": "secret"}}, {"last_assistant_message": " "}):
        assert not run_hook("stop-capture", "generic", {**payload, **extra})["ingested"]
    assert not (tmp_path / ".gluomem").exists()
    payload["assistant_message"] = "The project builds successfully."
    assert run_hook("stop-capture", "generic", payload)["queued"]
    queue = OutboxDB()
    try:
        row, = queue.list_pending()
        assert json.loads(row["payload_json"])["content"] == payload["assistant_message"]
    finally:
        queue.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_outbox_owner_only_migration_and_link_refusal(tmp_path):
    db = OutboxDB()
    path = db.path
    db.enqueue(event_id="one", route=resolve_route("."), payload_json="{}")
    db.close()
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    path.chmod(0o644)
    db = OutboxDB()
    try:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert db.pending_counts() == {"local": 1}
    finally:
        db.close()
    linked = path.parent / "linked.sqlite"
    linked.symlink_to(path)
    with pytest.raises(OSError):
        OutboxDB(linked)


def test_all_secret_patterns_subagent_and_chatter_filters() -> None:
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAtokenbody\n-----END RSA PRIVATE KEY-----"
    samples = [
        ("pem_key", pem),
        ("openrouter_key", "sk-or-v1-" + ("ab12cd34" * 4)),
        ("anthropic_key", "sk-ant-api03-" + ("Z9x8Y7w6" * 3)),
        ("openai_key", "sk-proj-" + ("q1w2e3r4t5y6" * 2)),
        ("github_pat", "ghp_" + ("Ab12Cd34Ef" * 3)),
        ("linear_key", "lin_api_" + ("1234abcd" * 3)),
        ("aws_key", "AKIAIOSFODNN7EXAMPLE"),
        ("jwt", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJhYmMxMjM0NSJ9.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"),
        ("bearer_header", "Authorization: Bearer super_secret_token_987654321"),
        ("env_secret", "MY_SERVICE_TOKEN=very_secret_value_12345"),
    ]
    for kind, secret in samples:
        payload = f"config:\n{secret}" if kind == "env_secret" else f"config: {secret}"
        cleaned, found = scrub_secrets(payload)
        assert secret not in cleaned, f"Secret leaked for {kind}"
        assert found, f"No pattern matched for {kind}"

    # Subagent & Guardian skip heuristics
    assert is_subagent_or_guardian("C:\\Users\\dev\\.claude\\subagents\\agent-1.jsonl")
    assert is_subagent_or_guardian("/home/dev/.codex/worker.subagent.jsonl")
    assert is_subagent_or_guardian("/tmp/main.jsonl", {"is_subagent": True})
    assert is_subagent_or_guardian("/tmp/main.jsonl", {"isSidechain": True})
    assert is_subagent_or_guardian("/tmp/rollout.jsonl", {"agent_role": "guardian"})
    assert is_subagent_or_guardian("/tmp/rollout.jsonl", {"source": "guardian_review"})
    assert not is_subagent_or_guardian("/tmp/main.jsonl", {"role": "user"})

    # Chatter filters
    for noise in ("", "ok", "okay!", "run pytest", "LGTM.", "hi"):
        assert is_chatter_only(noise) is True
    assert is_chatter_only("Configured Ed25519 JWKS verification for KVARK.") is False


def test_outbox_dedup_circuit_breaker_and_http_drain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLUOMEM_HOME", str(tmp_path / ".gluomem"))
    route = RouteDecision("local", "local", "owner", "personal", "KVARK", "test")
    ob = OutboxDB()
    eid = stable_event_id("claude-code", "s-1", "Verified Postgres pool config.")
    ob.enqueue(event_id=eid, route=route, payload_json=json.dumps({"event_id": eid, "content": "Verified Postgres pool config."}))
    ob.enqueue(event_id=eid, route=route, payload_json=json.dumps({"event_id": eid, "content": "Duplicate"}))
    assert ob.pending_counts() == {"local": 1}

    # Circuit breaker opens at 3rd failure
    ob.record_failure("local", threshold=3, cooldown_s=30.0)
    assert ob.is_circuit_open("local") is False
    ob.record_failure("local", threshold=3, cooldown_s=30.0)
    assert ob.is_circuit_open("local") is False
    ob.record_failure("local", threshold=3, cooldown_s=30.0)
    assert ob.is_circuit_open("local") is True

    # Blocked while open, drains after success reset
    assert flush_outbox(ob, target="local") == 0
    ob.record_success("local")
    assert ob.is_circuit_open("local") is False

    received: list[dict[str, Any]] = []

    class _MockEvents(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            received.append(body)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')

        def log_message(self, format: str, *args: Any) -> None:
            return

    port = _free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), _MockEvents)
    thr = threading.Thread(target=srv.serve_forever, daemon=True)
    thr.start()
    try:
        monkeypatch.setenv("GLUOMEM_LOCAL_KEY", "fixture")
        monkeypatch.setenv("GLUOMEM_LOCAL_URL", f"http://127.0.0.1:{port}")
        assert flush_outbox(ob, target="local") == 1
        assert ob.pending_counts() == {}
        assert len(received) == 1
        assert received[0]["event_id"] == eid
    finally:
        srv.shutdown()
        srv.server_close()
        ob.close()


def test_hook_cli_hosts_latency_and_mcp_stdio_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gluomem_home = tmp_path / ".gluomem"
    monkeypatch.setenv("GLUOMEM_HOME", str(gluomem_home))

    work_dir = tmp_path / "org" / "project-beta"
    game_dir = tmp_path / "Games" / "BlazeRunner"
    work_dir.mkdir(parents=True)
    game_dir.mkdir(parents=True)

    # Mock local inspect/recall/events
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    class _MockGluoMem(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/v1/auth/status":
                calls.append(("GET", self.path, None))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"spaces":["personal"]}')
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            calls.append(("POST", self.path, body))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if self.path == "/v1/memories:recall":
                resp = {
                    "hits": [
                        {
                            "frame": {"id": "f-1", "content": "KVARK runs Purpose.MEMORY on GPU 5."},
                            "final": 0.91,
                            "origin_space": "local:personal",
                        }
                    ]
                }
                self.wfile.write(json.dumps(resp).encode("utf-8"))
            else:
                self.wfile.write(json.dumps({
                    "dedup_key": body["event_id"] + ":1", "status": "queued",
                    "job_type": "ingest_event",
                    "scope": {"tenant_id": "local", "principal_id": "owner", "namespace": "personal"},
                }).encode("utf-8"))

        def log_message(self, format: str, *args: Any) -> None:
            return

    port = _free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), _MockGluoMem)
    thr = threading.Thread(target=srv.serve_forever, daemon=True)
    thr.start()

    try:
        base = f"http://127.0.0.1:{port}"
        monkeypatch.setenv("GLUOMEM_LOCAL_KEY", "fixture")
        monkeypatch.setenv("GLUOMEM_PROMPT_RECALL", "1")
        monkeypatch.setenv("GLUOMEM_LOCAL_URL", base)

        # Test all host output formats in-process
        for host in ("claude-code", "codex", "antigravity", "generic"):
            out_start = run_hook("session-start", host, {"cwd": str(work_dir)})
            assert out_start["continue"] is True
            out_recall = run_hook(
                "prompt-recall",
                host,
                {"cwd": str(work_dir), "prompt": "Where does KVARK Purpose.MEMORY run?"},
            )
            assert out_recall["continue"] is True

        monkeypatch.setenv("GLUOMEM_LOCAL_URL", "http://127.0.0.1:1")
        # Fail-open check on unreachable server
        out_down = run_hook(
            "prompt-recall",
            "claude-code",
            {"cwd": str(game_dir), "prompt": "Which camera rig does BlazeRunner use?"},
        )
        assert out_down == {"continue": True}
        monkeypatch.setenv("GLUOMEM_LOCAL_URL", base)

        # Full stdio JSON-RPC 2.0 subprocess test against gluomem_mcp_bridge.py
        requests_jsonl = "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "memory_status", "arguments": {"cwd": str(work_dir)}}}),
                json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "memory_recall", "arguments": {"query": "Purpose.MEMORY", "target": "auto", "cwd": str(work_dir)}}}),
                json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "memory_remember", "arguments": {"content": "Remember OpenRouter sk-or-v1-abcd1234abcd1234abcd1234 test.", "target": "local", "cwd": str(game_dir)}}}),
                json.dumps({"jsonrpc": "2.0", "id": 6, "method": "unknown/method", "params": {}}),
            ]
        ) + "\n"
        mcp_proc = subprocess.run(
            [sys.executable, str(SHARED_DIR / "gluomem_mcp_bridge.py")],
            input=requests_jsonl,
            text=True,
            capture_output=True,
            check=True,
        )
        replies = [json.loads(line) for line in mcp_proc.stdout.splitlines() if line.strip()]
        by_id = {r["id"]: r for r in replies}
        assert set(by_id.keys()) == {1, 2, 3, 4, 5, 6}
        assert by_id[1]["result"]["serverInfo"]["name"] == "gluomem-bridge"
        assert {t["name"] for t in by_id[2]["result"]["tools"]} == {
            "memory_status",
            "memory_workspaces",
            "memory_recall",
            "memory_remember",
            "memory_update",
            "memory_propose_share",
        }
        status_payload = json.loads(by_id[3]["result"]["content"][0]["text"])
        assert status_payload["active_route"]["target"] == "local"
        assert status_payload["servers"] == {"local": {"reachable": True, "scopes": 1}}
        recall_payload = json.loads(by_id[4]["result"]["content"][0]["text"])
        assert len(recall_payload["hits"]) >= 1
        rem_payload = json.loads(by_id[5]["result"]["content"][0]["text"])
        assert rem_payload["target"] == "local"
        assert "openrouter_key" in rem_payload["redacted_kinds"]
        assert rem_payload["queued_for_review"] is True
        event = calls[-1][2]
        assert event["source_type"] == "tool_output"
        assert event["require_review"] and event["async_mode"]
        assert "sk-or-v1" not in event["content"]
        assert by_id[6]["error"]["code"] == -32601

        # In-process call_tool parity check + subprocess hook p95 latency check (< 300ms)
        st_local = call_tool("memory_status", {"cwd": str(game_dir)})
        assert st_local["active_route"]["target"] == "local"

        latencies: list[float] = []
        for idx in range(12):
            t0 = time.perf_counter()
            hproc = subprocess.run(
                [sys.executable, str(SHARED_DIR / "gluomem_hook.py"), "session-start", "--host", "claude-code"],
                input=json.dumps({"cwd": str(work_dir)}),
                text=True,
                capture_output=True,
                check=True,
            )
            latencies.append((time.perf_counter() - t0) * 1000.0)
            assert json.loads(hproc.stdout)["continue"] is True
        p95_ms = sorted(latencies)[max(0, math.ceil(0.95 * len(latencies)) - 1)]
        assert p95_ms < 300.0, f"Hook p95 exceeded 300ms: {p95_ms:.1f}ms"
    finally:
        srv.shutdown()
        srv.server_close()


def test_all_three_plugin_bundles_valid() -> None:
    # Claude Code bundle
    claude_dir = PLUGINS_ROOT / "plugins" / "gluomem-claude"
    assert json.loads((claude_dir / ".claude-plugin" / "plugin.json").read_text())["name"] == "gluomem-claude"
    assert json.loads((claude_dir / ".mcp.json").read_text())["mcpServers"]["gluomem"]["command"] == "gluomem-bridge"
    claude_hooks = json.loads((claude_dir / "hooks" / "hooks.json").read_text())
    assert set(claude_hooks["hooks"].keys()) == {"SessionStart", "UserPromptSubmit", "PreCompact", "Stop"}
    assert (claude_dir / "skills" / "gluomem" / "SKILL.md").is_file()
    for cmd in ("remember.md", "memory-status.md", "memory-open.md"):
        assert (claude_dir / "commands" / cmd).is_file()

    # Codex bundle
    codex_dir = PLUGINS_ROOT / "plugins" / "gluomem-codex"
    assert json.loads((codex_dir / ".codex-plugin" / "plugin.json").read_text())["name"] == "gluomem-codex"
    assert json.loads((codex_dir / ".mcp.json").read_text())["mcpServers"]["gluomem"]["command"] == "gluomem-bridge"
    codex_hooks = json.loads((codex_dir / "hooks.json").read_text())
    assert set(codex_hooks.keys()) == {"SessionStart", "UserPromptSubmit", "Stop"}
    assert (codex_dir / "skills" / "gluomem" / "SKILL.md").is_file()

    # Antigravity bundle
    agy_dir = PLUGINS_ROOT / "plugins" / "gluomem-antigravity"
    assert json.loads((agy_dir / "plugin.json").read_text())["name"] == "gluomem-antigravity"
    assert json.loads((agy_dir / "mcp_config.json").read_text())["mcpServers"]["gluomem"]["command"] == "gluomem-bridge"
    agy_hooks = json.loads((agy_dir / "hooks.json").read_text())
    assert set(agy_hooks["gluomem"].keys()) == {"SessionStart", "Stop"}
    assert "PreInvocation" not in agy_hooks["gluomem"]
    assert (agy_dir / "skills" / "gluomem" / "SKILL.md").is_file()
    for wf in ("remember.md", "memory-status.md", "memory-open.md"):
        assert (agy_dir / "commands" / wf).is_file()
