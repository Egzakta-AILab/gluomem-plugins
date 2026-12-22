"""Paired personal MCP for coding agents. Run with the GluoMem client interpreter."""

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from time import monotonic

import httpx

from gluomem.cli import _coding_key, _scope_from_cli_args
from gluomem.client.sdk import GluoMemClient
from gluomem.harnesses.workstream import CodingReader
from gluomem.mcp.server import McpServer, run_stdio_server

sys.path.insert(0, str(Path(__file__).resolve().parent))
from routing import disabled, home_gluomem_dir  # noqa: E402


class BurstReader(CodingReader):
    """Limit only consecutive identical ready reads on this stdio connection."""

    window = 8
    previous = None
    limited_until = 0

    def reset(self):
        self.previous = None
        self.limited_until = 0

    def __call__(self):
        return self.resume()

    def resume(self, *, for_mcp=False):
        parent_resume = getattr(super(), "resume", None)
        if monotonic() < self.limited_until:
            if parent_resume is not None:
                self.reset_changes()
            # A skipped read must still fail closed on a branch or policy change.
            try:
                self._check()
            except (ValueError, OSError, subprocess.SubprocessError):
                self.reset()
                raise
            return {
                "status": "repeat_limited",
                "message": "No new read. Continue the task without repeating this call. "
                "Refresh once only after context loss or a known change.",
            }
        previous = self.previous
        self.reset()  # Failed, empty and pending reads never prime the limit.
        if parent_resume is None:
            result = super().__call__()
        else:
            result = parent_resume(for_mcp=for_mcp)
        if result.get("status") == "ready" and result.get("packet") and not result.get("pending"):
            digest = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).digest()
            now = monotonic()
            if previous and previous[0] == digest and now - previous[1] < self.window:
                self.limited_until = now + self.window
            else:
                self.previous = (digest, now)
        return result


def guarded_tool(tool):
    if tool["name"] != "memory_resume":
        return tool
    schema = tool["inputSchema"]
    refresh = {
        "type": "boolean",
        "description": "Set true only after context loss, compaction or a known checkpoint change.",
    }
    # The official dispatcher shares tool declarations across servers.
    return {
        **tool,
        "description": tool["description"]
        + " Read once, then continue the task. Do not repeat a successful read.",
        "inputSchema": {**schema, "properties": {**schema["properties"], "refresh": refresh}},
    }


def owner_marker(value):
    marker = Path(value)
    if not marker.is_absolute() or marker.name != "disabled":
        raise ValueError("Use an absolute owner pause path ending in disabled")
    return marker


def paused(owner_pause_file):
    """Honor both the host's current switch and the profile creator's switch."""
    if disabled():
        return True
    if owner_pause_file is None:
        return False
    try:
        owner_pause_file.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        pass
    return True


class PersonalServer(McpServer):
    """Check the same owner switch as the hooks, even on a cached MCP connection."""

    def __init__(self, client, *, owner_pause_file=None, **kwargs):
        super().__init__(client, **kwargs)
        self.owner_pause_file = owner_pause_file

    def handle_message(self, message, **kwargs):
        guard = self._resume if isinstance(self._resume, BurstReader) else None
        method = message.get("method")
        if "id" not in message:
            return super().handle_message(message, **kwargs)
        if not paused(self.owner_pause_file):
            response = self._dispatch(message, guard, **kwargs)
            # Suppress both content fields if the owner paused during a read.
            if method not in ("tools/list", "tools/call") or not paused(self.owner_pause_file):
                return response
        if guard:
            guard.reset()
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": message["id"], "result": {"tools": []}}
        if method == "tools/call":
            return {
                "jsonrpc": "2.0",
                "id": message["id"],
                "error": {"code": -32000, "message": "Memory disabled"},
            }
        return self._dispatch(message, guard, **kwargs)

    def _dispatch(self, message, guard, **kwargs):
        method = message.get("method")
        if not guard or kwargs.get("scope_override") is not None:
            return super().handle_message(message, **kwargs)
        params = message.get("params")
        if method == "initialize":
            guard.reset()
        if method == "tools/call" and isinstance(params, dict):
            args = params.get("arguments")
            if params.get("name") in ("memory_evidence", "memory_propose_handoff"):
                guard.reset()
            elif (
                params.get("name") == "memory_resume"
                and isinstance(args, dict)
                and set(args) == {"refresh"}
                and isinstance(args["refresh"], bool)
            ):
                if args["refresh"]:
                    guard.reset()
                message = {**message, "params": {**params, "arguments": {}}}
        response = super().handle_message(message, **kwargs)
        if method == "tools/list" and response and "result" in response:
            result = response["result"]
            result["tools"] = [guarded_tool(tool) for tool in result["tools"]]
        return response


def verify_grant(url, key, scope, binding):
    """Require a single personal space with exactly the selected task capabilities."""
    expected = {"auth:status", "resume"}
    if binding.evidence:
        expected.add("evidence")
    if binding.propose_handoff:
        expected.add("capture")
    try:
        response = httpx.get(
            url.rstrip("/") + "/v1/auth/status",
            headers={
                "Authorization": f"Bearer {key}",
                "X-GluoMem-Tenant": scope.tenant_id,
                "X-GluoMem-Principal": scope.principal_id,
                "X-GluoMem-Namespace": scope.namespace,
            },
            timeout=5,
            trust_env=False,
            follow_redirects=False,
        )
        response.raise_for_status()
        status = response.json()
    except (httpx.HTTPError, ValueError):
        print(
            "Cannot verify the local grant. Check the service, client key and status endpoint.",
            file=sys.stderr,
        )
        return False
    if (
        not isinstance(status, dict)
        or status.get("tenant_id") != scope.tenant_id
        or status.get("principal_id") != scope.principal_id
        or status.get("spaces") != [scope.namespace]
        or status.get("capabilities") != sorted(expected)
    ):
        print(
            "Use a dedicated personal key with exactly the task permissions. Owner keys are unsupported.",
            file=sys.stderr,
        )
        return False
    return True


def profile(host, args):
    """Return a config fragment. Never include credential values or force a working directory."""
    command = [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--host", host]
    marker = getattr(args, "owner_pause_file", None) or home_gluomem_dir() / "disabled"
    command.extend(["--owner-pause-file", str(owner_marker(marker))])
    if args.verify_grant:
        command.append("--verify-grant")
    if args.guard_resume:
        command.append("--guard-resume")
    for name in ("tenant_id", "url", "principal_id", "namespace", "workstream_file", "client_key_file"):
        command.extend(["--" + name.replace("_", "-"), getattr(args, name)])
    if host == "pi":
        server = {"command": command[0], "args": command[1:], "exposure": "direct"}
        return {"mcpServers": {"gluomem": server}}
    return {"mcp": {"gluomem": {"type": "local", "command": command, "enabled": True}}}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--tenant-id", required=True, choices=["local"])
    for option in ("url", "principal-id", "namespace", "workstream-file", "client-key-file"):
        parser.add_argument("--" + option, required=True)
    parser.add_argument(
        "--verify-grant", action="store_true", help="check local client rights before connecting"
    )
    parser.add_argument(
        "--guard-resume", action="store_true", help="limit bursts of identical successful reads"
    )
    parser.add_argument(
        "--owner-pause-file", type=owner_marker, help="also check the original owner's disabled file"
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--profile", choices=["pi", "opencode"], help="print configuration only")
    modes.add_argument("--host", choices=["pi", "opencode"], help="verify the configured host")
    parser.set_defaults(service_key=None)
    args = parser.parse_args()
    marker = args.owner_pause_file
    if paused(marker):
        return 2 if args.profile else 0
    # The general CLI falls back to an operator environment key for an empty path.
    if not all(
        value.strip()
        for value in (
            args.client_key_file,
            args.workstream_file,
            args.url,
            args.namespace,
            args.principal_id,
        )
    ):
        print("Supply a dedicated client key file, policy, local URL and scope.", file=sys.stderr)
        return 2
    try:
        key = _coding_key(args)  # Also enforces the exact loopback origin before any HTTP.
        scope = _scope_from_cli_args(args)
        with GluoMemClient(
            args.url,
            service_key=key,
            default_scope=scope,
            timeout=5,
            transport=httpx.HTTPTransport(trust_env=False),
        ) as client:
            reader_type = BurstReader if args.guard_resume else CodingReader
            reader = reader_type(client, args.workstream_file)
            if reader.binding.harness not in (None, args.profile or args.host):
                raise ValueError("Use the paired host")
            if (args.profile or args.verify_grant) and not reader.binding.permits(reader.cwd):
                raise ValueError("Check project and branch")
            if args.verify_grant and not verify_grant(args.url, key, scope, reader.binding):
                return 2
            if args.profile:
                print(json.dumps(profile(args.profile, args), indent=2))
                return 0
            server = PersonalServer(client, default_scope=scope, resume=reader, owner_pause_file=marker)
            return run_stdio_server(server)
    except (ValueError, OSError, subprocess.SubprocessError, httpx.HTTPError):
        print(
            "Check your personal client key file, policy, local URL and current branch.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
