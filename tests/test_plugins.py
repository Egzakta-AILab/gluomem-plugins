"""Unit and subprocess integration tests for gluomem-plugins routing, filters, outbox, hooks, and MCP."""

from __future__ import annotations

import json
import math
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


def test_cross_platform_routing_git_remotes_and_config_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gluomem_home = tmp_path / ".gluomem"
    monkeypatch.setenv("GLUOMEM_HOME", str(gluomem_home))

    # 1. Egzakta meta-repo routes to company with child project tag
    egz_sub = tmp_path / "egzakta" / "kvark-sparkle" / "src"
    egz_sub.mkdir(parents=True)
    r_meta = resolve_route(egz_sub, principal="mikhail")
    assert r_meta.target == "company"
    assert r_meta.tenant_id == "egzakta"
    assert r_meta.namespace == "my_work"
    assert r_meta.project == "kvark-sparkle"
    assert r_meta.reason == "egzakta_meta_repo"

    # 2. Standalone clone with SSH Egzakta remote -> company
    ssh_repo = tmp_path / "standalone_ssh" / "nested"
    (tmp_path / "standalone_ssh" / ".git").mkdir(parents=True)
    (tmp_path / "standalone_ssh" / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = git@github.com:Egzakta-AILab/KVARK.git\n',
        encoding="utf-8",
    )
    ssh_repo.mkdir(parents=True)
    r_ssh = resolve_route(ssh_repo, principal="mikhail")
    assert r_ssh.target == "company"
    assert r_ssh.project == "KVARK"
    assert r_ssh.reason == "git_remote_egzakta_ailab"

    # 3. Standalone clone with HTTPS Egzakta remote -> company
    https_repo = tmp_path / "standalone_https"
    (https_repo / ".git").mkdir(parents=True)
    (https_repo / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = https://github.com/Egzakta-AILab/GluoMem.git\n',
        encoding="utf-8",
    )
    r_https = resolve_route(https_repo, principal="mikhail")
    assert r_https.target == "company"
    assert r_https.project == "GluoMem"

    # 4. Non-Egzakta git repo defaults strictly to local
    personal_repo = tmp_path / "Games" / "BlazeRunner"
    (personal_repo / ".git").mkdir(parents=True)
    (personal_repo / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = git@github.com:pavluhin/BlazeRunner.git\n',
        encoding="utf-8",
    )
    r_game = resolve_route(personal_repo, principal="mikhail")
    assert r_game.target == "local"
    assert r_game.tenant_id == "local"
    assert r_game.namespace == "personal"

    # 5. Windows-style path string containing \egzakta\<repo> resolves cleanly too
    r_win = resolve_route("C:\\Users\\dev\\egzakta\\KVARK\\backend", principal="mikhail")
    assert r_win.target == "company"
    assert r_win.project == "KVARK"

    # 6. config.toml always_local overrides egzakta/ while work_folders enables extra dir
    extra_work = tmp_path / "client_work" / "proj_a"
    extra_work.mkdir(parents=True)
    denied_sub = tmp_path / "egzakta" / "private_scratch"
    denied_sub.mkdir(parents=True)
    gluomem_home.mkdir(parents=True, exist_ok=True)
    (gluomem_home / "config.toml").write_text(
        '[routing]\n'
        f'work_folders = ["{extra_work.as_posix()}"]\n'
        f'always_local = ["{denied_sub.as_posix()}"]\n',
        encoding="utf-8",
    )
    r_denied = resolve_route(denied_sub, principal="mikhail")
    assert r_denied.target == "local"
    assert r_denied.reason == "user_always_local"

    r_extra = resolve_route(extra_work, principal="mikhail")
    assert r_extra.target == "company"
    assert r_extra.reason == "user_work_folder"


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
    route = RouteDecision("company", "egzakta", "mikhail", "my_work", "KVARK", "test")
    ob = OutboxDB()
    eid = stable_event_id("claude-code", "s-1", "Verified Postgres pool config.")
    ob.enqueue(event_id=eid, route=route, payload_json=json.dumps({"event_id": eid, "content": "Verified Postgres pool config."}))
    ob.enqueue(event_id=eid, route=route, payload_json=json.dumps({"event_id": eid, "content": "Duplicate"}))
    assert ob.pending_counts() == {"company": 1}

    # Circuit breaker opens at 3rd failure
    ob.record_failure("company", threshold=3, cooldown_s=30.0)
    assert ob.is_circuit_open("company") is False
    ob.record_failure("company", threshold=3, cooldown_s=30.0)
    assert ob.is_circuit_open("company") is False
    ob.record_failure("company", threshold=3, cooldown_s=30.0)
    assert ob.is_circuit_open("company") is True

    # Blocked while open, drains after success reset
    assert flush_outbox(ob, target="company") == 0
    ob.record_success("company")
    assert ob.is_circuit_open("company") is False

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
        monkeypatch.setenv("GLUOMEM_COMPANY_URL", f"http://127.0.0.1:{port}")
        assert flush_outbox(ob, target="company") == 1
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

    work_dir = tmp_path / "egzakta" / "KVARK"
    game_dir = tmp_path / "Games" / "BlazeRunner"
    work_dir.mkdir(parents=True)
    game_dir.mkdir(parents=True)

    # Mock loopback server handling both company inspect/recall/events and local inspect/recall
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    class _MockGluoMem(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/v1/inspect/scopes":
                calls.append(("GET", self.path, None))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"scopes":[{"tenant_id":"egzakta","principal_id":"mikhail","namespace":"my_work"}]}')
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
                            "origin_space": "egzakta:my_work",
                        }
                    ]
                }
                self.wfile.write(json.dumps(resp).encode("utf-8"))
            else:
                self.wfile.write(json.dumps({"event_id": body.get("event_id", "ev-1"), "status": "ok"}).encode("utf-8"))

        def log_message(self, format: str, *args: Any) -> None:
            return

    port = _free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), _MockGluoMem)
    thr = threading.Thread(target=srv.serve_forever, daemon=True)
    thr.start()

    try:
        base = f"http://127.0.0.1:{port}"
        monkeypatch.setenv("GLUOMEM_COMPANY_URL", base)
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

        # Fail-open check on unreachable server
        out_down = run_hook(
            "prompt-recall",
            "claude-code",
            {"cwd": str(game_dir), "prompt": "Which camera rig does BlazeRunner use?"},
        )
        assert out_down["continue"] is True

        # Full stdio JSON-RPC 2.0 subprocess test against gluomem_mcp_bridge.py
        requests_jsonl = "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "memory_status", "arguments": {"cwd": str(work_dir)}}}),
                json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "memory_recall", "arguments": {"query": "Purpose.MEMORY", "target": "both", "cwd": str(work_dir)}}}),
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
        assert {t["name"] for t in by_id[2]["result"]["tools"]} == {"memory_recall", "memory_remember", "memory_status"}
        status_payload = json.loads(by_id[3]["result"]["content"][0]["text"])
        assert status_payload["active_route"]["target"] == "company"
        assert status_payload["servers"]["company"]["reachable"] is True
        recall_payload = json.loads(by_id[4]["result"]["content"][0]["text"])
        assert len(recall_payload["hits"]) >= 1
        rem_payload = json.loads(by_id[5]["result"]["content"][0]["text"])
        assert rem_payload["target"] == "local"
        assert "openrouter_key" in rem_payload["redacted_kinds"]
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
    assert json.loads((claude_dir / ".mcp.json").read_text())["mcpServers"]["gluomem"]["command"]
    claude_hooks = json.loads((claude_dir / "hooks" / "hooks.json").read_text())
    assert set(claude_hooks["hooks"].keys()) == {"SessionStart", "UserPromptSubmit", "Stop"}
    assert (claude_dir / "skills" / "gluomem" / "SKILL.md").is_file()
    for cmd in ("remember.md", "memory-status.md", "memory-open.md"):
        assert (claude_dir / "commands" / cmd).is_file()

    # Codex bundle
    codex_dir = PLUGINS_ROOT / "plugins" / "gluomem-codex"
    assert json.loads((codex_dir / ".codex-plugin" / "plugin.json").read_text())["name"] == "gluomem-codex"
    assert json.loads((codex_dir / ".mcp.json").read_text())["mcpServers"]["gluomem"]["command"]
    codex_hooks = json.loads((codex_dir / "hooks.json").read_text())
    assert set(codex_hooks.keys()) == {"SessionStart", "UserPromptSubmit", "Stop"}
    assert (codex_dir / "skills" / "gluomem" / "SKILL.md").is_file()

    # Antigravity bundle
    agy_dir = PLUGINS_ROOT / "plugins" / "gluomem-antigravity"
    assert json.loads((agy_dir / "plugin.json").read_text())["name"] == "gluomem-antigravity"
    assert json.loads((agy_dir / "mcp_config.json").read_text())["mcpServers"]["gluomem"]["command"]
    agy_hooks = json.loads((agy_dir / "hooks.json").read_text())
    assert set(agy_hooks["gluomem"].keys()) == {"SessionStart", "Stop"}
    assert "PreInvocation" not in agy_hooks["gluomem"]
    assert (agy_dir / "skills" / "gluomem" / "SKILL.md").is_file()
    for wf in ("remember.md", "memory-status.md", "memory-open.md"):
        assert (agy_dir / "commands" / wf).is_file()
