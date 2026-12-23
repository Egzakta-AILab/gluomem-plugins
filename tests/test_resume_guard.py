"""Protocol and time boundaries for the optional coding reader burst limit."""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytest.importorskip("gluomem")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared"))
import workstream as bridge  # noqa: E402


@pytest.fixture
def session(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GLUOMEM_HOME", str(tmp_path))
    monkeypatch.delenv("GLUOMEM_DISABLED", raising=False)
    subprocess.run(["git", "init", "-qb", "main"], check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "start",
            "--allow-empty",
        ],
        check=True,
    )
    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps(
            dict(
                workspace=str(root),
                project="Juniper",
                task="brief",
                branch="main",
                enabled=True,
                private=False,
            )
        )
    )
    packet = dict(status="ready", generation=1, packet="private-checkpoint", pending=[])
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(bridge, "monotonic", lambda: clock.now)
    client = Mock()
    client.resume_workstream.return_value.model_dump.side_effect = lambda **kwargs: packet.copy()
    reader = bridge.BurstReader(client, str(policy))
    server = bridge.PersonalServer(client, resume=reader)

    def send(method="tools/call", args=None, **kwargs):
        params = {"name": "memory_resume", "arguments": args or {}}
        msg = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        return server.handle_message(msg, **kwargs)

    return SimpleNamespace(
        clock=clock,
        packet=packet,
        send=send,
        policy=policy,
        client=client,
        reader=reader,
        read=client.resume_workstream,
    )


def test_fixed_window_does_not_slide_or_replay(session):
    s = session
    for second in range(56):
        s.clock.now = second
        result = s.send()["result"]
        assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
        if second % 9 < 2:
            assert result["structuredContent"] == s.packet
        else:
            assert result["structuredContent"]["status"] == "repeat_limited"
            assert set(result["structuredContent"]) == {"status", "message"}
            assert "private-checkpoint" not in json.dumps(result)
    assert s.read.call_count == 14
    assert "private-checkpoint" not in repr(vars(s.reader))


def test_changed_result_refresh_and_expiry(session):
    s = session
    s.send()
    s.packet["packet"] = "changed"
    assert s.send()["result"]["structuredContent"] == s.packet
    assert s.send()["result"]["structuredContent"] == s.packet
    assert s.send(args={"refresh": False})["result"]["structuredContent"]["status"] == "repeat_limited"
    s.packet.update(packet="newest", generation=2)
    assert s.send(args={"refresh": True})["result"]["structuredContent"] == s.packet
    assert s.send()["result"]["structuredContent"] == s.packet
    s.clock.now += 8
    assert s.send()["result"]["structuredContent"] == s.packet
    assert s.read.call_count == 6


def test_pause_policy_and_scope_still_apply(session, tmp_path):
    s = session
    s.send()
    s.send()
    (tmp_path / "disabled").touch()
    assert s.send("tools/list")["result"]["tools"] == []
    for args in ({}, {"refresh": True}):
        assert s.send(args=args)["error"]["message"] == "Memory disabled"
    (tmp_path / "disabled").unlink()
    assert s.send()["result"]["structuredContent"] == s.packet
    s.send()
    for args in ({"refresh": 1}, {"refresh": True, "task": "other"}, {"refresh": "yes"}):
        assert s.send(args=args)["error"]["code"] == -32602
    assert (
        s.send(args={"refresh": True}, scope_override={"namespace": "other"})["error"]["code"] == -32602
    )
    assert s.read.call_count == 4
    subprocess.run(["git", "switch", "-qc", "other"], check=True)
    assert s.send()["result"]["isError"]
    subprocess.run(["git", "switch", "-q", "main"], check=True)
    s.policy.write_text("{}")
    result = s.send(args={"refresh": True})["result"]
    assert result["isError"] and "private-checkpoint" not in json.dumps(result)
    assert s.read.call_count == 4


def test_failure_and_pending_never_qualify(session):
    s = session
    s.send()
    s.read.side_effect = PermissionError("secret")
    result = s.send()["result"]
    assert result["isError"] and "secret" not in json.dumps(result)
    s.read.side_effect = None
    s.send()
    s.packet["pending"] = ["unresolved"]
    for _ in range(4):
        assert s.send()["result"]["structuredContent"] == s.packet
    assert s.read.call_count == 7


def test_tool_changes_are_connection_local(session):
    s = session
    assert "refresh" in s.send("tools/list")["result"]["tools"][0]["inputSchema"]["properties"]
    plain = bridge.PersonalServer(s.client, resume=bridge.CodingReader(s.client, str(s.policy)))
    tool = plain.handle_message({"id": 1, "method": "tools/list"})["result"]["tools"][0]
    assert tool["inputSchema"]["properties"] == {} and "Read once" not in tool["description"]
    s.send()
    s.send()
    s.send("initialize")
    assert s.send()["result"]["structuredContent"] == s.packet


@pytest.mark.parametrize("guarded", [False, True])
@pytest.mark.parametrize("tool", ["memory_resume", "memory_evidence"])
def test_pause_during_read_suppresses_reply_and_allows_resume(session, tmp_path, guarded, tool):
    marker = tmp_path / "disabled"
    reader = session.reader if guarded else bridge.CodingReader(session.client, str(session.policy))
    server = bridge.PersonalServer(session.client, resume=reader)
    request = {"id": 2, "method": "tools/call", "params": {"name": tool, "arguments": {}}}
    if tool == "memory_evidence":
        request["params"]["arguments"] = {"query": "question"}
        reader.evidence = Mock(side_effect=lambda **kwargs: marker.touch() or session.packet)
    else:
        session.read.return_value.model_dump.side_effect = lambda **kwargs: marker.touch() or session.packet
    reply = server.handle_message(request)
    assert reply["error"]["message"] == "Memory disabled"
    assert "private-checkpoint" not in json.dumps(reply)
    assert session.reader.previous is None
    marker.unlink()
    session.read.return_value.model_dump.side_effect = lambda **kwargs: session.packet.copy()
    request["params"] = {"name": "memory_resume", "arguments": {}}
    assert server.handle_message(request)["result"]["structuredContent"] == session.packet


@pytest.mark.parametrize("host", ["pi", "opencode"])
def test_generated_profile_keeps_owner_pause_after_home_change(session, tmp_path, monkeypatch, host):
    args = SimpleNamespace(
        tenant_id="local", url="http://127.0.0.1:18080", principal_id="owner",
        namespace="juniper", workstream_file=str(session.policy),
        client_key_file=str(tmp_path / "client.key"), verify_grant=True, guard_resume=True,
    )
    profile = bridge.profile(host, args)
    command = (profile["mcpServers"]["gluomem"]["args"] if host == "pi"
               else profile["mcp"]["gluomem"]["command"])
    marker = Path(command[command.index("--owner-pause-file") + 1])
    assert marker == tmp_path / "disabled"
    host_home = tmp_path / "host"
    host_home.mkdir()
    monkeypatch.setenv("GLUOMEM_HOME", str(host_home))
    server = bridge.PersonalServer(session.client, resume=session.reader, owner_pause_file=marker)
    msg = {"id": 1, "method": "tools/call", "params": {"name": "memory_resume"}}
    for switch in (marker, host_home / "disabled"):
        switch.touch()
        assert server.handle_message(msg)["error"]["message"] == "Memory disabled"
        switch.unlink()
        assert server.handle_message(msg)["result"]["structuredContent"] == session.packet
    assert session.read.call_count == 2
