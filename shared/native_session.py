"""Single-use trusted CLI profiles for the local managed gateway."""

import json
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

HOST_VERSIONS = {"pi": "1.10.0", "opencode": "1.19.6"}


def private_session():
    """Keep question files and host profiles out of checkout-supplied temp directories."""
    return TemporaryDirectory(dir="/tmp")


def run_native(
    harness: str,
    binary: Path,
    gateway: str,
    session_token: str,
    model: str,
    question: str,
    *,
    timeout: float = 120,
) -> str:
    """Use operator-trusted installations. This isolates profiles, not the OS."""
    if harness not in HOST_VERSIONS or not binary.is_absolute():
        raise ValueError("Expected a supported host and absolute executable")
    if not re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}", gateway):
        raise ValueError("Expected loopback gateway")
    if not 0 < int(gateway.rsplit(":", 1)[1]) <= 65535:
        raise ValueError("Invalid gateway port")
    if (
        not re.fullmatch(r"[a-zA-Z0-9._/-]+", model)
        or not session_token
        or not question.strip()
    ):
        raise ValueError("Missing or invalid native request")
    # Never use a checkout-controlled TMPDIR, PATH or runtime startup options.
    with private_session() as tmp:
        root = Path(tmp)
        home, workspace = root / "home", root / "workspace"
        profile, config = home / "pi", home / "config/opencode"
        for path in (profile, config, workspace):
            path.mkdir(parents=True)
        env = {
            "HOME": str(home),
            "TMPDIR": tmp,
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
            "XDG_CONFIG_HOME": str(home / "config"),
            "XDG_CACHE_HOME": str(home / "cache"),
            "XDG_STATE_HOME": str(home / "state"),
            "XDG_DATA_HOME": str(home / "data"),
            "PI_CODING_AGENT_DIR": str(profile),
            "PI_SKIP_VERSION_CHECK": "1",
            "OPENCODE_DB": ":memory:",
            "OPENCODE_DISABLE_PROJECT_CONFIG": "true",
            "OPENCODE_DISABLE_CLAUDE_CODE": "true",
            "OPENCODE_DISABLE_MODELS_FETCH": "true",
            "OPENCODE_DISABLE_AUTOUPDATE": "true",
            "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
            "OPENCODE_DISABLE_LSP_DOWNLOAD": "true",
        }

        def run(*args, data=""):
            result = subprocess.run(
                [binary, *args],
                input=data,
                cwd=workspace,
                env=env,
                capture_output=True,
                check=False,
                encoding="utf-8",
                timeout=timeout,
            )

            if result.returncode:
                raise RuntimeError("Native host failed")
            if not result.stdout.strip():
                raise RuntimeError("Empty native response")
            return result.stdout.strip()

        if run("--version") != HOST_VERSIONS[harness]:
            raise RuntimeError("Unsupported native host version")
        env["GM_SESSION_TOKEN"] = session_token
        if harness == "pi":
            provider = {
                "api": "openai-completions",
                "baseUrl": gateway + "/v1",
                "apiKey": "${GM_SESSION_TOKEN}",
                "models": [{"id": model}],
            }
            (profile / "models.json").write_text(
                json.dumps({"providers": {"gluomem": provider}})
            )
            return run(
                "--no-session",
                "--no-context-files",
                "--no-skills",
                "--no-prompt-templates",
                "--no-extensions",
                "--no-tools",
                "--no-mcp",
                "--model",
                "gluomem/" + model,
                "-p",
                data=question,
            )
        provider = {
            "npm": "@ai-sdk/openai-compatible",
            "name": "GluoMem",
            "options": {"baseURL": gateway + "/v1", "apiKey": "{env:GM_SESSION_TOKEN}"},
            "models": {model: {"name": model}},
        }
        settings = {
            "provider": {"gluomem": provider},
            "enabled_providers": ["gluomem"],
            "permission": {"*": "deny"},
            "snapshot": False,
        }
        (config / "opencode.json").write_text(json.dumps(settings))
        events = run(
            "run",
            "--pure",
            "--model",
            "gluomem/" + model,
            "--title",
            "Managed",
            "--format",
            "json",
            data=question,
        )
        # OpenCode can report a failed generation with exit status zero.
        try:
            parts = [json.loads(line) for line in events.splitlines()]
            if [p["type"] for p in parts] == [
                "step_start",
                "text",
                "step_finish",
            ] and parts[-1]["part"]["reason"] == "stop":
                answer = parts[1]["part"]["text"]
                if isinstance(answer, str) and answer.strip():
                    return answer.strip()
        except (ValueError, TypeError, KeyError):
            pass
        raise RuntimeError("Unexpected native response")
