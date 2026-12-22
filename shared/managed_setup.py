"""Prepare or pause one private KVARK question policy without contacting any service."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import secrets
import subprocess
import sys
import warnings
from contextlib import contextmanager, suppress
from pathlib import Path

from kvark_managed import (
    PAIRING_LIMIT, PairedDevice, _file_stamp, _git, _in_checkout, _origin, _read_private, _validate_question, device_token,
)
from native_session import HOST_VERSIONS
from managed_dispatch import destination

PILOT = "https://openrouter.ai/api/v1#deepseek/deepseek-v4.1-flash-1214"


def display(text: str) -> str:
    """Keep readable Unicode while escaping terminal controls and invisible markers."""
    return "".join(char if char.isprintable() else ascii(char)[1:-1] for char in text)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        super().error("Check arguments. Enter the question only at the hidden prompt. See --help.")


@contextmanager
def _private_directory(path: Path):
    # Walk without following links, then keep the exact directory open for writes.
    if not path.is_absolute() or path.suffix != ".json" or path.resolve() != path:
        raise ValueError("Use a canonical absolute .json policy path")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in path.parent.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Use an existing owner-only policy directory")
        yield fd
    finally:
        os.close(fd)


def _publish(fd: int, name: str, data: bytes, *, replace: bool = False) -> None:
    # Publish a complete file in one operation. link never replaces an entry.
    temporary = ".setup-" + secrets.token_hex(16)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    file = os.open(temporary, flags, 0o600, dir_fd=fd)
    try:
        with os.fdopen(file, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
        else:
            os.link(temporary, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=fd)


def _hidden(prompt: str) -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass(prompt)


def _pairing_path(host: str) -> Path:
    if host not in HOST_VERSIONS:
        raise ValueError("Unknown agent")
    return Path.home() / ".gluomem-device" / f"{host}.json"


def _pairing_payload(origin: str, binary: Path, target: str, token: str, *, paused: bool = False) -> bytes:
    data = dict(origin=origin, binary=str(binary), destination=target, token=token)
    suspended = json.dumps({**data, "paused": True}).encode()
    if len(suspended) > PAIRING_LIMIT:
        raise ValueError("Pairing too large")
    return suspended if paused else json.dumps(data).encode()


def pair_device() -> int:
    print("Enter the HTTPS address of KVARK, the full path to pi or opencode,")
    print("and the approved model base URL followed by #model. No network request is made.")
    try:
        origin = _origin(input("KVARK origin > ").strip())
    except ValueError:
        print("Use the KVARK HTTPS origin without a path or trailing slash.")
        return 1
    binary = Path(input("Agent executable > ").strip()).expanduser()
    if not (
        binary.name in HOST_VERSIONS and binary.is_absolute() and str(binary).isprintable()
        and binary.is_file() and os.access(binary, os.X_OK)
    ):
        print("Use the full path of a trusted pi or opencode executable.")
        return 1
    path = _pairing_path(binary.name)
    target = input("Model destination > ").strip()
    try:
        destination(target)
    except ValueError:
        print("Use an approved HTTPS model URL followed by # and its model ID.")
        return 1
    if any(os.path.lexists(parent / ".git") for parent in path.parents):
        raise ValueError("Keep the pairing outside a checkout")
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with _private_directory(path) as fd:
        if os.path.lexists(path):
            print(f"{binary.name} is already paired. Unpair it before replacing its token.")
            return 1
        print(f"Save {display(str(binary))} for {origin} and {display(target)}.")
        print("Paste a KVARK device token to save it on this computer. Press Enter to cancel.")
        token = _hidden("Device token (hidden) > ")
        if not token:
            return 1
        try:
            device_token(token)
        except ValueError:
            print("Expected a KVARK device token. No pairing saved.")
            return 1
        _publish(fd, path.name, _pairing_payload(origin, binary, target, token))
    print(f"Saved locally. Ask a question with gluomem-personal kvark {binary.name}.")
    return 0


def paired_device(host: str) -> PairedDevice:
    device = PairedDevice.load(_pairing_path(host))
    destination(device.destination)
    return device


def pairing_status() -> int:
    failed = False
    for host in HOST_VERSIONS:
        try:
            device = paired_device(host)
        except FileNotFoundError:
            print(f"{host} is not paired.")
        except (ValueError, OSError, RecursionError):
            failed = True
            print(f"Cannot read {host}. Check ~/.gluomem-device/{host}.json or move it aside to pair again.")
        else:
            state = "paused" if device.paused else "paired locally"
            print(f"{host} {state} with {device.origin} and {display(device.destination)}")
    print("Server access has not been checked.")
    return int(failed)


@contextmanager
def _edit_pairing(device: PairedDevice):
    import fcntl  # POSIX only. Never hold the lock while waiting for user input.

    with _private_directory(device.path) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if _file_stamp(os.stat(device.path.name, dir_fd=fd, follow_symlinks=False)) != device.stamp:
            raise ValueError("Pairing changed")
        yield fd


def pause_device(host: str, paused: bool) -> int:
    device = paired_device(host)
    if device.paused != paused:
        with _edit_pairing(device) as fd:
            payload = _pairing_payload(device.origin, device.binary, device.destination, device.token, paused=paused)
            # Replacing the file invalidates pending questions even after a quick resume.
            _publish(fd, device.path.name, payload, replace=True)
    print(f"KVARK access for {host} {'paused' if paused else 'resumed'} on this computer.")
    return 0


def unpair_device(host: str) -> int:
    device = paired_device(host)
    print(f"Remove {host} for {device.origin} from this computer. Revoke the token in KVARK separately.")
    if input("Remove this pairing? [y/N] ").lower() not in ("y", "yes"):
        return 1
    with _edit_pairing(device) as fd:
        os.unlink(device.path.name, dir_fd=fd)
    print(f"Removed the local {host} pairing.")
    return 0


def create_policy(
    path: Path, harness: str, origin: str, target: str, *,
    temporary: bool = False, reference_only: bool = False,
) -> int:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("Use a private interactive terminal")
    origin = _origin(origin)
    destination(target)
    cwd = Path.cwd()
    checkout = Path(_git(cwd, "rev-parse", "--show-toplevel"))
    branch = _git(checkout, "symbolic-ref", "--quiet", "--short", "HEAD")
    _git(checkout, "rev-parse", "--verify", "HEAD")
    if _in_checkout(path, checkout):
        raise ValueError("Keep the policy outside the checkout")

    with _private_directory(path) as fd:
        for name in (path.name, path.with_suffix(".disabled").name):
            try:
                os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise ValueError("Use a fresh policy filename")
        question = _hidden("Exact question (hidden) > ")
        if not question:
            return 1
        _validate_question(question)
        policy = {
            "enabled": True,
            "checkout": str(checkout),
            "branch": branch,
            "origin": origin,
            "harness": harness,
            "agent": "primary",
            "model_destination": target,
            "question": question,
        }
        data = (json.dumps(policy, ensure_ascii=False, indent=2) + "\n").encode()
        if len(data) > 16 * 1024:
            raise ValueError("Private policy exceeds size limit")
        print(f"Checkout  {display(str(checkout))}")
        print(f"Branch    {display(branch)}")
        print(f"Host      {harness}")
        print(f"KVARK     {origin}")
        print(f"Model     {target}")
        print(f"Question {display(question)}")
        if reference_only:
            print("The host receives the question. KVARK receives only the reference you choose.")
        else:
            print("When run, the host and KVARK receive this question.")
        print("After separate review, the model receives the question and the approved excerpt.")
        print("The host receives the final answer. Repository files are never shared by this flow.")
        challenge = secrets.token_hex(4)
        action = "ask once" if temporary else "save this local policy"
        print(f"Enter {challenge} to {action}. Press Enter to cancel.", flush=True)
        if _hidden("> ") != challenge:
            return 1
        if _git(checkout, "symbolic-ref", "--quiet", "--short", "HEAD") != branch:
            raise ValueError("Checkout branch changed")
        with _private_directory(path) as current_fd:
            if not os.path.samestat(os.fstat(fd), os.fstat(current_fd)):
                raise ValueError("Policy directory changed")
            _publish(current_fd, path.name, data)
    if not temporary:
        print("Private question policy created.")
    return 0


def _pause(path: Path) -> int:
    with _private_directory(path) as fd:
        raw, _ = _read_private(path, None, 16 * 1024)
        checkout = Path(json.loads(raw)["checkout"])
        if not checkout.is_absolute() or _in_checkout(path, checkout):
            raise ValueError("Keep the policy outside the checkout")
        try:
            _publish(fd, path.with_suffix(".disabled").name, b"")
        except FileExistsError:
            pass  # Any existing marker already blocks ManagedReader.
    print("Private memory paused for this policy.")
    return 0


def main() -> int:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", allow_abbrev=False)
    create.add_argument("--policy", required=True, type=Path)
    create.add_argument("--harness", required=True, choices=HOST_VERSIONS)
    create.add_argument("--origin", required=True)
    target = create.add_mutually_exclusive_group(required=True)
    target.add_argument("--pilot", action="store_true", help="Select OpenRouter DeepSeek V4.1 Flash 1214")
    target.add_argument("--destination", help="Approved HTTPS model base URL followed by #model")
    pause = commands.add_parser("pause", allow_abbrev=False)
    pause.add_argument("--policy", required=True, type=Path)
    args = parser.parse_args()
    try:
        if args.command == "pause":
            return _pause(args.policy)
        return create_policy(args.policy, args.harness, args.origin, PILOT if args.pilot else args.destination)
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, subprocess.SubprocessError,
            getpass.GetPassWarning, EOFError, KeyboardInterrupt):
        print(
            "Policy action stopped. Check the private path, checkout, destination or terminal.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
