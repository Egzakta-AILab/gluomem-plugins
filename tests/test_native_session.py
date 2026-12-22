import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared"))
import native_session

GATEWAY = "http://127.0.0.1:54321"
MODEL = "openai/gpt-6.1-terra"
QUESTION = "Which decision applies?"
TOKEN = "synthetic-session-token"
BINARY = Path("/trusted/client")


def invoke(host, gateway=GATEWAY, model=MODEL):
    return native_session.run_native(host, BINARY, gateway, TOKEN, model, QUESTION)


@pytest.mark.parametrize("host,version", [("pi", "1.10.0"), ("opencode", "1.19.6")])
def test_isolated_turn(monkeypatch, tmp_path, host, version):
    monkeypatch.chdir(tmp_path)
    for key in (
        "NODE_OPTIONS",
        "OPENAI_API_KEY",
        "GLUOMEM_HOME",
        "TMPDIR",
        "OPENCODE_CONFIG_CONTENT",
    ):
        monkeypatch.setenv(key, "private-marker")
    roots = []

    def run(args, *, cwd, env, input, **kwargs):
        assert not list(cwd.iterdir())
        assert "private-marker" not in str(env)
        assert cwd.parent.stat().st_mode & 0o077 == 0
        assert QUESTION not in str((args, env))
        assert TOKEN not in str(args)
        if args == [BINARY, "--version"]:
            assert not input and TOKEN not in str(env)
            roots.append(cwd.parent)
            return subprocess.CompletedProcess(args, 0, version)
        assert cwd.parent == roots[-1]
        assert env["GM_SESSION_TOKEN"] == TOKEN and input == QUESTION
        assert args[args.index("--model") + 1] == "gluomem/" + MODEL
        home = Path(env["HOME"])
        assert home.parent == cwd.parent and home != cwd
        if host == "pi":
            assert {
                "--no-tools",
                "--no-session",
                "--no-context-files",
                "--no-mcp",
                "--no-extensions",
                "--no-skills",
                "--no-prompt-templates",
            } <= set(args)
            config = (home / "pi/models.json").read_text()
            reply = "Blue\n"
        else:
            assert "--pure" in args and env["OPENCODE_DB"] == ":memory:"
            config = (home / "config/opencode/opencode.json").read_text()
            assert json.loads(config)["permission"] == {"*": "deny"}
            reply = "\n".join(
                map(
                    json.dumps,
                    [
                        {"type": "step_start"},
                        {"type": "text", "part": {"text": "Blue"}},
                        {"type": "step_finish", "part": {"reason": "stop"}},
                    ],
                )
            )
        assert GATEWAY + "/v1" in config and MODEL in config
        assert TOKEN not in config and QUESTION not in config
        return subprocess.CompletedProcess(args, 0, reply)

    monkeypatch.setattr(subprocess, "run", run)
    assert invoke(host) == invoke(host) == "Blue"
    assert len(set(roots)) == 2 and not any(p.exists() for p in roots)


@pytest.mark.parametrize(
    "reply",
    [
        '{"type":"error","message":"sensitive"}',
        "sensitive",
        "",
        '{"type":"text","part":{"text":"sensitive"}}',
    ],
)
def test_no_partial_answers_or_diagnostics(monkeypatch, reply):
    def run(args, **kwargs):
        return subprocess.CompletedProcess(
            args, 0, "1.19.6" if "--version" in args else reply
        )

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(RuntimeError) as failure:
        invoke("opencode")
    assert "sensitive" not in str(failure.value)


def test_version_checked_before_question(monkeypatch):
    def run(args, **kwargs):
        assert args == [BINARY, "--version"]
        assert not kwargs["input"]
        return subprocess.CompletedProcess(args, 0, "other")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(RuntimeError):
        invoke("pi")


def test_invalid_destinations():
    for url in ("http://example.org:80", GATEWAY + "/path", "http://127.0.0.1:65536"):
        with pytest.raises(ValueError):
            invoke("pi", gateway=url)
    with pytest.raises(ValueError):
        invoke("opencode", model="{file:/tmp/example}")
