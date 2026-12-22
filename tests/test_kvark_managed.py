import json
import os
import ssl
import subprocess
import sys
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared"))
import kvark_managed as managed

TOKEN = "kvark_mem_" + "a" * 43
QUESTION = "Which approved decision applies?"
HIT = {"status": "recalled", "content": "A synthetic decision"}
DENIED = {"status": "unavailable", "content": None}


@pytest.fixture
def pairing(tmp_path, monkeypatch):
    monkeypatch.setenv("GLUOMEM_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("GLUOMEM_DISABLED", raising=False)
    checkout = tmp_path / "project"
    checkout.mkdir()

    def git(*args):
        subprocess.run(
            ["git", "-C", str(checkout), *args], check=True, capture_output=True,
        )

    git("init", "-b", "main")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "--allow-empty", "-m", "fixture")
    state = {
        "context": managed.HostContext(checkout, "session", "pi", "primary", "approved/local-model", False),
        "requests": [],
        "reply": HIT,
        "http_status": 200,
        "during": lambda: None,
    }

    class Server(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["requests"].append((self.path, self.headers.get("Authorization"), body))
            state["during"]()
            self.send_response(state["http_status"])
            self.send_header("Location", "/unexpected")
            self.end_headers()
            reply = state.get("endpoint_replies", {}).get(self.path, state["reply"])
            self.wfile.write(json.dumps(reply).encode())

        def do_GET(self):
            state["requests"].append(("unexpected redirect",))

        def log_message(self, *args):
            pass

    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj",
         "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", str(key), "-out", str(cert)],
        check=True, capture_output=True,
    )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    with ThreadingHTTPServer(("127.0.0.1", 0), Server) as server:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        private = tmp_path / "owner"
        private.mkdir(mode=0o700)
        policy, token = private / "kvark.json", private / "device"
        policy.write_text(json.dumps({
            "enabled": True,
            "checkout": str(checkout),
            "branch": "main",
            "origin": f"https://127.0.0.1:{server.server_port}",
            "harness": "pi",
            "agent": "primary",
            "model_destination": "approved/local-model",
            "question": QUESTION,
        }))
        token.write_text(TOKEN + "\n")
        for path in (policy, token):
            os.chmod(path, 0o600)
        state.update(policy=policy, token=token, git=git, checkout=checkout)
        state["reader"] = managed.ManagedReader(policy, token, lambda: state["context"])
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield state
        finally:
            server.shutdown()
            thread.join()


def test_tls_transport_and_exact_question(pairing):
    reader = pairing["reader"]
    with pytest.raises(TypeError):
        reader.recall(query="agent-supplied")
    assert reader.recall() == HIT
    pairing["reply"] = {"status": "abstained", "content": None}
    assert reader.recall() == pairing["reply"]
    assert pairing["requests"] == [
        ("/api/personal-memory/devices/recall", f"Bearer {TOKEN}", {"query": QUESTION}),
    ] * 2


@pytest.mark.parametrize("change", [
    {"delegated": True}, {"delegated": None}, {"model_destination": ""},
    {"model_destination": "other"}, {"harness": "opencode"}, {"agent": "other"},
    {"session_id": "other"},
])
def test_denies_unapproved_host_without_network(pairing, change):
    pairing["context"] = replace(pairing["context"], **change)
    assert pairing["reader"].recall() == DENIED
    assert pairing["requests"] == []


@pytest.mark.parametrize("change", ["pause", "policy", "token", "branch", "delegation"])
@pytest.mark.parametrize("during_request", [False, True])
def test_revocation_and_changes(pairing, change, during_request):
    def revoke():
        if change == "pause":
            pairing["policy"].with_suffix(".disabled").touch()
        elif change == "policy":
            pairing["policy"].write_text(pairing["policy"].read_text() + "\n")
        elif change == "token":
            pairing["token"].write_text("kvark_mem_" + "b" * 43)
        elif change == "branch":
            pairing["git"]("checkout", "-b", "other")
        else:
            pairing["context"] = replace(pairing["context"], delegated=True)

    if during_request:
        pairing["during"] = revoke
    else:
        revoke()
    assert pairing["reader"].recall() == DENIED
    assert len(pairing["requests"]) == int(during_request)


def test_redirect_and_malformed_response(pairing):
    reader = pairing["reader"]
    pairing["http_status"] = 307
    assert reader.recall() == DENIED
    assert len(pairing["requests"]) == 1
    pairing["http_status"] = 200
    pairing["reply"] = {"status": "abstained", "content": "must not disclose"}
    assert reader.recall() == DENIED
    assert len(pairing["requests"]) == 2


@pytest.mark.parametrize("origin", [
    "http://memory.example", "https://MEMORY.example", "https://memory.example/",
    "https://memory.example?", "https://memory.example#", "https://memory.example:443",
    "https://user@memory.example", "https://memory.example\n", " https://memory.example",
])
def test_requires_canonical_https_origin(origin):
    with pytest.raises(ValueError):
        managed._origin(origin)
