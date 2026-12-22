"""Run with the GluoMem client extra installed."""

import json
import os
import secrets
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("gluomem")
pytest.importorskip("httpx")
BRIDGE = Path(__file__).resolve().parents[1] / "shared/workstream.py"


def test_only_scoped_local_client_can_pass_online_check(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    env = {
        "HOME": str(tmp_path),
        "PATH": os.environ["PATH"],
        "HTTP_PROXY": "http://127.0.0.1:1",
        "GLUOMEM_SERVICE_KEY": secrets.token_hex(32),
    }
    for cmd in (
        ["git", "init", "-qb", "main"],
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "fixture",
            "--allow-empty",
        ],
    ):
        subprocess.run(cmd, cwd=workspace, env=env, check=True, capture_output=True)
    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps(
            dict(
                workspace=str(workspace),
                branch="main",
                project="A",
                task="B",
                enabled=True,
                private=False,
            )
        )
    )
    key = tmp_path / "client.key"
    token = secrets.token_hex(32)
    key.write_text(token)
    calls = []
    response = dict(
        tenant_id="local",
        principal_id="owner",
        spaces=["juniper"],
        capabilities=["auth:status", "resume"],
    )

    class Status(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            calls.append((self.path, self.headers.get("Authorization") == f"Bearer {token}"))
            self.send_response(302 if redirect else 200)
            self.send_header("Location", "/wrong")
            self.end_headers()
            self.wfile.write(json.dumps(response).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Status) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}"
        redirect = False

        def check(*, online=True, endpoint=url, path=key, success=False):
            cmd = [
                sys.executable,
                "-I",
                "-B",
                BRIDGE,
                "--profile",
                "pi",
                "--tenant-id",
                "local",
                "--principal-id",
                "owner",
                "--namespace",
                "juniper",
                "--url",
                endpoint,
                "--client-key-file",
                path,
                "--workstream-file",
                policy,
            ]
            if online:
                cmd.append("--verify-grant")
            result = subprocess.run(
                cmd, cwd=workspace, env=env, capture_output=True, text=True, timeout=15
            )
            assert token not in result.stderr + result.stdout
            assert result.returncode == (0 if success else 2)
            if success:
                assert (
                    "--verify-grant" in json.loads(result.stdout)["mcpServers"]["gluomem"]["args"]
                ) == online
            else:
                assert result.stderr and not result.stdout

        try:
            check(online=False, success=True)
            check(path="")
            check(endpoint=url + "/outside")
            assert not calls
            check(success=True)
            response["capabilities"] = ["auth:status", "operator"]
            check()
            response["capabilities"] = ["auth:status", "recall", "resume"]
            check()
            response["capabilities"] = ["auth:status", "resume"]
            response["spaces"] = ["other"]
            check()
            redirect = True
            check()
            assert calls == [("/v1/auth/status", True)] * 5
        finally:
            server.shutdown()
            thread.join()
    check()  # Refused connection must not emit usable configuration.
