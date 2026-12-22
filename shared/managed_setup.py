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
from contextlib import contextmanager
from pathlib import Path

from kvark_managed import _git, _in_checkout, _origin, _read_private, _validate_question
from managed_ask import display
from managed_dispatch import destination

PILOT = "https://openrouter.ai/api/v1#deepseek/deepseek-v4.1-flash-1214"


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


def _publish(fd: int, name: str, data: bytes) -> None:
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
        os.link(temporary, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
    finally:
        os.unlink(temporary, dir_fd=fd)


def _hidden(prompt: str) -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass(prompt)


def _create(args) -> int:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("Use a private interactive terminal")
    origin = _origin(args.origin)
    target = PILOT if args.pilot else args.destination
    destination(target)
    cwd = Path.cwd()
    checkout = Path(_git(cwd, "rev-parse", "--show-toplevel"))
    branch = _git(checkout, "symbolic-ref", "--quiet", "--short", "HEAD")
    _git(checkout, "rev-parse", "--verify", "HEAD")
    if _in_checkout(args.policy, checkout):
        raise ValueError("Keep the policy outside the checkout")

    with _private_directory(args.policy) as fd:
        for name in (args.policy.name, args.policy.with_suffix(".disabled").name):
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
            "harness": args.harness,
            "agent": "primary",
            "model_destination": target,
            "question": question,
        }
        data = (json.dumps(policy, ensure_ascii=False, indent=2) + "\n").encode()
        if len(data) > 16 * 1024:
            raise ValueError("Private policy exceeds size limit")
        print(f"Checkout  {display(str(checkout))}")
        print(f"Branch    {display(branch)}")
        print(f"Host      {args.harness}")
        print(f"KVARK     {origin}")
        print(f"Model     {target}")
        print(f"Question {display(question)}")
        print("When run, the host and KVARK receive this question.")
        print("After separate review, the model receives the question and the approved excerpt.")
        print("The host receives the final answer. Repository files are never shared by this flow.")
        challenge = secrets.token_hex(4)
        print(f"Enter {challenge} to save this local policy. Press Enter to cancel.", flush=True)
        if _hidden("> ") != challenge:
            return 1
        if _git(checkout, "symbolic-ref", "--quiet", "--short", "HEAD") != branch:
            raise ValueError("Checkout branch changed")
        with _private_directory(args.policy) as current_fd:
            if not os.path.samestat(os.fstat(fd), os.fstat(current_fd)):
                raise ValueError("Policy directory changed")
            _publish(current_fd, args.policy.name, data)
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
    create.add_argument("--harness", required=True, choices=("pi", "opencode"))
    create.add_argument("--origin", required=True)
    target = create.add_mutually_exclusive_group(required=True)
    target.add_argument("--pilot", action="store_true", help="Select OpenRouter DeepSeek V4.1 Flash 1214")
    target.add_argument("--destination", help="Approved HTTPS model base URL followed by #model")
    pause = commands.add_parser("pause", allow_abbrev=False)
    pause.add_argument("--policy", required=True, type=Path)
    args = parser.parse_args()
    try:
        return _create(args) if args.command == "create" else _pause(args.policy)
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, subprocess.SubprocessError,
            getpass.GetPassWarning, EOFError, KeyboardInterrupt):
        print(
            "Policy action stopped. Check the private path, checkout, destination or terminal.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
