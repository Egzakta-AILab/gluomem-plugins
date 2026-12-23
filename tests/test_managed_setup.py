import importlib
import json
import stat
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared"))
setup = importlib.import_module("managed_setup")


@pytest.fixture
def create(tmp_path, monkeypatch):
    monkeypatch.setenv("GLUOMEM_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("GLUOMEM_DISABLED", raising=False)
    tmp_path = tmp_path.resolve()
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.chdir(checkout)
    subprocess.run(["git", "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "commit", "--allow-empty", "-m", "fixture"],
        check=True, capture_output=True,
    )
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    path = private / "test.json"
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(setup.secrets, "token_hex", lambda size: "a" * (size * 2))

    def run(*args, response="aaaaaaaa", policy=path):
        inputs = iter(("Which delivery window was approved?", response))
        monkeypatch.setattr(setup, "_hidden", lambda prompt: next(inputs))
        monkeypatch.setattr(sys, "argv", [
            "managed_setup.py", "create", "--policy", str(policy), "--harness",
            "pi", "--origin", "https://kvark.example", *args,
        ])
        return setup.main()

    return run, path, checkout


TEST_DESTINATION = "https://models.example/v1#fixture-model"


def test_create_and_pause_existing_reader(create, monkeypatch):
    run, path, checkout = create
    assert run("--destination", TEST_DESTINATION) == 0
    raw = path.read_bytes()
    policy = json.loads(raw)
    assert policy == {
        "enabled": True, "checkout": str(checkout), "branch": "main",
        "origin": "https://kvark.example", "harness": "pi", "agent": "primary",
        "model_destination": TEST_DESTINATION, "question": "Which delivery window was approved?",
    }
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert run("--destination", "https://models.example/v1#other") == 1
    managed = importlib.import_module("kvark_managed")
    token = path.parent / "device"
    token.write_text("kvark_mem_" + "a" * 43)
    token.chmod(0o600)
    context = managed.HostContext(checkout, "session", "pi", "primary", TEST_DESTINATION, False)
    reader = managed.ManagedReader(path, token, lambda: context, reviewed=True)
    assert reader.current()
    monkeypatch.setattr(sys, "argv", ["managed_setup.py", "pause", "--policy", str(path)])
    assert setup.main() == setup.main() == 0
    assert not reader.current()
    assert path.read_bytes() == raw


def test_cancel_and_reject_redirects(create):
    run, path, checkout = create
    assert run("--destination", TEST_DESTINATION, response="enable") == 1
    assert not list(path.parent.iterdir())
    assert run("--destination", "https://user@models.example/v1#other") == 1
    inside = checkout / "private"
    inside.mkdir(mode=0o700)
    assert run("--destination", TEST_DESTINATION, policy=inside / "test.json") == 1
    symlink = path.parent / "link"
    symlink.symlink_to(inside)
    assert run("--destination", TEST_DESTINATION, policy=symlink / "test.json") == 1
    path.symlink_to(inside / "test.json")
    assert run("--destination", TEST_DESTINATION) == 1
    assert not list(inside.iterdir())


def test_custom_destination_and_required_attached_checkout(create):
    run, path, _ = create
    target = "https://models.example/v1#custom"
    assert run("--destination", target) == 0
    assert json.loads(path.read_text())["model_destination"] == target
    fresh = path.with_name("fresh.json")
    subprocess.run(["git", "checkout", "--detach"], check=True, capture_output=True)
    assert run("--destination", target, policy=fresh) == 1
    assert not fresh.exists()


def test_checkout_alias_rejected_for_setup_policy_and_device(create, monkeypatch):
    run, path, checkout = create
    alias = checkout.with_name(checkout.name.upper())
    if not alias.exists():
        pytest.skip("requires a case-insensitive filesystem")
    assert alias.samefile(checkout)
    private = alias / "private"
    private.mkdir(mode=0o700)
    in_checkout = private / "test.json"
    assert run("--destination", TEST_DESTINATION, policy=in_checkout) == 1
    assert not in_checkout.exists()

    assert run("--destination", TEST_DESTINATION) == 0
    in_checkout.write_bytes(path.read_bytes())
    in_checkout.chmod(0o600)
    monkeypatch.setattr(sys, "argv", ["managed_setup.py", "pause", "--policy", str(in_checkout)])
    assert setup.main() == 1
    assert not in_checkout.with_suffix(".disabled").exists()

    managed = importlib.import_module("kvark_managed")
    token = private / "device"
    token.write_text("kvark_mem_" + "a" * 43)
    token.chmod(0o600)
    context = managed.HostContext(checkout, "session", "pi", "primary", TEST_DESTINATION, False)
    with pytest.raises(ValueError, match="outside the checkout"):
        managed.ManagedReader(path, token, lambda: context, reviewed=True)
    with pytest.raises(ValueError, match="outside the checkout"):
        managed.ManagedReader(in_checkout, token, lambda: context, reviewed=True)


@pytest.mark.parametrize("stop", ["cancel", "interrupt", "pause"])
def test_ask_once_cleans_up_on_stop(create, monkeypatch, stop):
    ask = importlib.import_module("managed_ask")
    _, path, _ = create
    token = path.parent / "device"
    token.write_text("kvark_mem_" + "a" * 43)
    token.chmod(0o600)
    import tempfile

    monkeypatch.setattr(ask, "private_session", lambda: tempfile.TemporaryDirectory(dir=path.parent))
    monkeypatch.setattr(sys, "argv", [
        "managed_ask.py", "--origin", "https://kvark.example", "--device", str(token),
        "--binary", "/trusted/pi", "--destination", "https://models.example/v1#custom",
    ])
    inputs = iter(["Which delivery window was approved?", "aaaaaaaa"])

    observed = []

    def enter(prompt):
        if "Model API key" not in prompt:
            return next(inputs)
        observed.extend(path.parent.glob("*/question.json"))
        if stop == "interrupt":
            raise KeyboardInterrupt
        if stop == "pause":
            monkeypatch.setenv("GLUOMEM_DISABLED", "1")
            return "fake-key"
        return ""

    monkeypatch.setattr(ask.getpass, "getpass", enter)
    monkeypatch.setattr(importlib.import_module("managed_dispatch"), "run_native",
                        lambda *args: pytest.fail("Started a host"))
    assert ask.main() == 1
    assert len(observed) == 1
    assert list(path.parent.iterdir()) == [token]


@pytest.mark.parametrize("problem", ["cancel", "invalid", "oversize", "checkout", "link", "existing", "permissions"])
def test_pair_refuses_unsafe_storage_and_never_replaces_credentials(
    create, monkeypatch, tmp_path, capsys, problem
):
    ask = importlib.import_module("managed_ask")
    _, _, checkout = create
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    home = checkout if problem == "checkout" else tmp_path.resolve()
    monkeypatch.setenv("HOME", str(home))
    folder = home / ".gluomem-device"
    if problem == "link":
        folder.symlink_to(checkout, target_is_directory=True)
    if problem in ("existing", "permissions"):
        folder.mkdir(mode=0o700)
    if problem == "permissions":
        folder.chmod(0o755)
    if problem == "existing":
        (folder / "pi.json").write_bytes(b"keep")
    binary = tmp_path.resolve() / "pi"
    binary.touch(mode=0o700)
    target = "https://models.example/v1#" + ("x" * 17000 if problem == "oversize" else "test")
    public = iter(["https://kvark.example", str(binary), target])
    monkeypatch.setattr("builtins.input", lambda _: next(public))
    monkeypatch.setattr(sys, "argv", ["managed_ask.py", "pair"])

    def secret(_):
        if problem == "oversize":
            return "kvark_mem_" + "a" * 43
        assert problem in {"cancel", "invalid"}
        return "" if problem == "cancel" else "not-a-device-token"

    monkeypatch.setattr(ask.getpass, "getpass", secret)
    assert ask.main() == 1
    assert "not-a-device-token" not in "".join(capsys.readouterr())
    if problem == "existing":
        assert (folder / "pi.json").read_bytes() == b"keep"
    else:
        assert not (folder / "pi.json").exists()
    assert list(checkout.iterdir()) == [checkout / ".git"]


def test_bad_pairing_cannot_hide_other_agent_or_leak_values(tmp_path, monkeypatch, capsys):
    ask = importlib.import_module("managed_ask")
    monkeypatch.setenv("HOME", str(tmp_path))
    folder = tmp_path / ".gluomem-device"
    folder.mkdir(mode=0o700)
    for host in ("pi", "opencode"):
        path = folder / f"{host}.json"
        path.touch(mode=0o600)
        path.write_text(json.dumps(dict(origin="https://kvark.example", binary=f"/bin/{host}",
                                        destination=None if host == "pi" else TEST_DESTINATION,
                                        token="kvark_mem_" + "a" * 43)))
    monkeypatch.setattr(sys, "argv", ["managed_ask.py", "status"])
    assert ask.main() == 1
    output = "".join(capsys.readouterr())
    assert "pi.json" in output and "opencode paired" in output
    assert "kvark_mem_" not in output


def test_pause_full_size_legacy_pairing(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path.resolve()))
    path = setup._pairing_path("pi")
    path.parent.mkdir(mode=0o700)
    data = dict(origin="https://kvark.example", binary="/bin/pi", destination=TEST_DESTINATION,
                token="kvark_mem_" + "a" * 43)
    data["destination"] += "x" * (16 * 1024 - len(json.dumps(data)))
    path.touch(mode=0o600)
    path.write_text(json.dumps(data))
    assert setup.pause_device("pi", True) == 0
    assert setup.paired_device("pi").paused
    assert setup.pause_device("pi", False) == 0
    assert json.loads(path.read_text()) == data
