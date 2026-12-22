"""Private KVARK recall for host integrations with trusted live dispatch context."""

from __future__ import annotations

import base64
import json
import os
import re
import stat
import subprocess
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from routing import disabled, open_request

TOOL = {
    "name": "kvark_private_memory_recall",
    "description": "Read private KVARK memory for the question approved by the session owner.",
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
}
_MAX_RESPONSE = 64 * 1024


@dataclass(frozen=True)
class HostContext:
    """Obtain from the host dispatcher after resolving the actual result destination."""

    checkout: Path
    session_id: str
    harness: str
    agent: str
    model_destination: str
    delegated: bool


def _origin(value: str) -> str:
    url = urlsplit(value)
    host = url.hostname
    if (
        url.scheme != "https" or not host
        or len(host) > 253
        or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in host.split(".")
        )
        or url.port in (0, 443)
        or value != f"https://{host}" + (f":{url.port}" if url.port else "")
    ):
        raise ValueError("Expected a canonical HTTPS origin")
    return value


def _in_checkout(path: Path, checkout: Path) -> bool:
    if path.is_relative_to(checkout):
        return True
    try:
        root = checkout.stat()
    except FileNotFoundError:
        return False
    # A differently spelled ancestor can identify the same directory on macOS.
    return any(os.path.samestat(parent.stat(), root) for parent in path.parents)


def _read_private(path: Path, checkout: Path | None, limit: int) -> tuple[str, tuple[int, ...]]:
    if (
        not path.is_absolute()
        or path.resolve(strict=True) != path
        or (checkout is not None and _in_checkout(path, checkout))
    ):
        raise ValueError("Use a private file outside the checkout")
    parent = path.parent.stat()
    if parent.st_uid != os.getuid() or parent.st_mode & 0o077:
        raise ValueError("Use a private pairing directory")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("File must be private and owned by the session owner")
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("Private configuration exceeds size limit")
        after = os.fstat(stream.fileno())
        stamp = _file_stamp(info)
        if stamp != _file_stamp(after) or stamp != _file_stamp(path.lstat()):
            raise ValueError("Private file changed while reading")
        return data.decode("utf-8"), stamp


def _file_stamp(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_uid,
        info.st_size, info.st_mtime_ns, info.st_ctime_ns,
    )


# A full-size pairing from the first release must still have room for the pause flag.
PAIRING_LIMIT = 16 * 1024 + len(b', "paused": true')


def device_token(value: str) -> str:
    if not re.fullmatch(r"kvark_mem_[A-Za-z0-9_-]{43}", value):
        raise ValueError("Expected a KVARK memory device token")
    return value


@dataclass(frozen=True, repr=False)
class PairedDevice:
    path: Path
    stamp: tuple[int, ...]
    origin: str
    binary: Path
    destination: str
    token: str
    paused: bool

    @classmethod
    def load(cls, path: Path, checkout: Path | None = None) -> PairedDevice:
        raw, stamp = _read_private(path, checkout, PAIRING_LIMIT)
        data = json.loads(raw, object_pairs_hook=_unique_fields)
        paused = data.pop("paused", False) if isinstance(data, dict) else None
        if (
            not isinstance(paused, bool) or set(data) != {"origin", "binary", "destination", "token"}
            or not all(isinstance(v, str) and v.isprintable() for v in data.values())
        ):
            raise ValueError("Invalid pairing")
        binary = Path(data["binary"])
        if not binary.is_absolute() or binary.name != path.stem:
            raise ValueError("Unexpected paired executable")
        return cls(
            path, stamp, _origin(data["origin"]), binary, data["destination"], device_token(data["token"]), paused
        )


def _validate_question(question: str) -> None:
    if not isinstance(question, str) or not 1 <= len(question) <= 4096 or question.strip() != question:
        raise ValueError("Policy requires an exact approved question")
    question.encode("utf-8")


def _git(checkout: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(checkout), *args],
        env={key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=3,
    ).removesuffix("\n")


@dataclass(frozen=True, repr=False)
class _Authorization:
    context: HostContext
    policy: str
    policy_stamp: tuple[int, ...]
    token: str
    token_stamp: tuple[int, ...]
    origin: str
    questions: tuple[str, ...]
    head: str
    personal_fact: dict[str, str | int] | None


class ManagedReader:
    """Register only in a trusted native dispatcher, pinned to one host session."""

    def __init__(
        self,
        policy_file: Path,
        device_token_file: Path | PairedDevice,
        current_context: Callable[[], HostContext | None],
        *,
        reviewed: bool = False,
        fact_reference: str | None = None,
        team_reference: str | None = None,
    ):
        if fact_reference is not None and not reviewed:
            raise ValueError("Personal fact references require review")
        self._session_fact = (
            parse_fact_reference(fact_reference) if fact_reference is not None else None
        )
        if team_reference is not None and (not reviewed or fact_reference is not None):
            raise ValueError("Team references require separate review")
        self._session_team = (
            parse_team_reference(team_reference) if team_reference is not None else None
        )
        self._reviewed = reviewed
        self._policy_file = policy_file
        self._token_file = device_token_file
        self._current_context = current_context
        initial = self._authorize()
        self._binding = (initial.context, initial.policy_stamp, initial.token_stamp, initial.head)

    def current(self) -> bool:
        """Recheck the original pairing, including the exact checkout revision."""
        try:
            self._bound()
            return True
        except Exception:  # noqa: BLE001 - callbacks can fail with private context
            return False

    def _bound(self) -> _Authorization:
        state = self._authorize()
        if (state.context, state.policy_stamp, state.token_stamp, state.head) != self._binding:
            raise ValueError("Pairing changed")
        return state

    def _paused(self) -> bool:
        if disabled():
            return True
        try:
            self._policy_file.with_suffix(".disabled").lstat()
        except FileNotFoundError:
            return False
        return True

    def _authorize(self) -> _Authorization:
        if self._paused():
            raise ValueError("Memory disabled")
        context = self._current_context()
        if (
            context is None or context.delegated is not False
            or context.harness not in {"pi", "opencode"}
            or not all(
                isinstance(value, str) and value.strip() and value == value.strip()
                for value in (context.session_id, context.agent, context.model_destination)
            )
        ):
            raise ValueError("Trusted host context unavailable")
        checkout = context.checkout
        if (
            not checkout.is_absolute() or checkout.resolve(strict=True) != checkout
            or _git(checkout, "rev-parse", "--show-toplevel") != str(checkout)
        ):
            raise ValueError("Use the exact Git checkout")
        policy, policy_stamp = _read_private(self._policy_file, checkout, 16 * 1024)
        data = json.loads(policy, object_pairs_hook=_unique_fields)
        fields = {"enabled", "checkout", "branch", "origin", "harness", "agent",
                  "model_destination", "question"}
        if self._reviewed and self._session_fact is None and self._session_team is None and isinstance(data, dict):
            if "personal_fact" in data:
                fields.add("personal_fact")
            elif "followup_question" in data:
                fields.add("followup_question")
        if (
            not isinstance(data, dict)
            or set(data) != fields
            or data["enabled"] is not True
            or data["checkout"] != str(checkout)
            or data["branch"] != _git(checkout, "symbolic-ref", "--quiet", "--short", "HEAD")
            or data["harness"] != context.harness
            or data["agent"] != context.agent
            or data["model_destination"] != context.model_destination
        ):
            raise ValueError("Policy does not permit this host context")
        questions = tuple(data[k] for k in ("question", "followup_question") if k in data)
        for question in questions:
            _validate_question(question)
        if len(set(questions)) != len(questions):
            raise ValueError("Expected distinct questions")
        personal_fact = _fact_pin(data["personal_fact"]) if "personal_fact" in data else self._session_fact
        origin = _origin(data["origin"])
        device = self._token_file
        if isinstance(device, PairedDevice):
            if (
                device.paused or PairedDevice.load(device.path, checkout) != device
                or device.origin != origin or device.binary.name != context.harness
                or device.destination != context.model_destination
            ):
                raise ValueError("Pairing changed")
            token, token_stamp = device.token, device.stamp
        else:
            raw, token_stamp = _read_private(device, checkout, 128)
            token = device_token(raw.removesuffix("\n"))
        head = _git(checkout, "rev-parse", "--verify", "HEAD")
        return _Authorization(context, policy, policy_stamp, token, token_stamp, origin, questions, head, personal_fact)

    def _device_request(self, operation: str, *, index: int = 0, receipts: tuple[str, ...] = ()) -> object:
        before = self._bound()
        payload: dict[str, object]
        if operation in ("validate", "validate-pair"):
            if len(receipts) != len(before.questions) or len(set(receipts)) != len(receipts):
                return None
            payload = {"receipt": receipts[0]} if operation == "validate" else {"receipts": receipts}
            if self._session_team is not None:
                operation = "validate-team"
        elif self._session_team is not None:
            if operation != "preview" or index != 0:
                return None
            operation = "preview-team"
            payload = {"reference": self._session_team}
        else:
            if operation == "recall" and (len(before.questions) != 1 or before.personal_fact is not None):
                return None
            payload = {"query": before.questions[index]}
            if operation == "preview" and before.personal_fact is not None:
                operation = "preview-fact"
                payload["personal_fact"] = before.personal_fact
        request = urllib.request.Request(
            before.origin + "/api/personal-memory/devices/" + operation,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {before.token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Cache-Control": "no-store",
            },
            method="POST",
        )
        if self._paused():
            return None
        with open_request(request, timeout=4) as response:
            if response.status != 200:
                return None
            body = response.read(_MAX_RESPONSE + 1)
        if len(body) > _MAX_RESPONSE:
            return None
        result = json.loads(
            body.decode("utf-8"),
            object_pairs_hook=None if operation == "recall" else _unique_fields,
        )
        if operation == "preview-fact":
            if (
                not isinstance(result, dict)
                or set(result) != {"status", "content", "receipt", "personal_fact"}
                or _fact_pin(result["personal_fact"]) != before.personal_fact
            ):
                return None
            del result["personal_fact"]
        if self._authorize() == before and not self._paused():
            return result
        return None

    def recall(self) -> dict[str, str | None]:
        """Run the ordinary owner-pinned recall without a receipt."""
        try:
            result = self._device_request("recall")
            if isinstance(result, dict) and set(result) == {"status", "content"}:
                outcome, content = result["status"], result["content"]
                if outcome == "recalled" and isinstance(content, str) and content.strip():
                    return {"status": "recalled", "content": content}
                if outcome == "abstained" and content is None:
                    return {"status": "abstained", "content": None}
        except Exception:  # noqa: BLE001 - keep host and transport details private
            pass
        return {"status": "unavailable", "content": None}

    def _preview(self, index: int = 0) -> tuple[str, str] | None:
        """Fetch content for owner review and keep its receipt within native dispatch."""
        try:
            result = self._device_request("preview", index=index)
            if not isinstance(result, dict) or set(result) != {"status", "content", "receipt"}:
                return None
            content, receipt = result["content"], result["receipt"]
            if (
                result["status"] == "recalled"
                and isinstance(content, str) and content.strip()
                and _canonical_base64(receipt)
            ):
                content.encode("utf-8")
                return content, receipt
        except Exception:  # noqa: BLE001 - keep host and transport details private
            pass
        return None

    def _validate(self, *receipts: str) -> bool:
        try:
            operation = "validate-pair" if len(receipts) == 2 else "validate"
            result = self._device_request(operation, receipts=receipts)
            return isinstance(result, dict) and set(result) == {"valid"} and result["valid"] is True
        except Exception:  # noqa: BLE001 - keep host and transport details private
            return False


def _unique_fields(fields: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(fields)
    if len(result) != len(fields):
        raise ValueError("Duplicate device response field")
    return result


def _canonical_base64(value: object) -> bool:
    if not isinstance(value, str) or not 1 <= len(value) <= 4096:
        return False
    try:
        return base64.b64encode(base64.b64decode(value, validate=True)).decode("ascii") == value
    except ValueError:
        return False


def parse_team_reference(raw: str) -> str:
    if not isinstance(raw, str) or len(raw.encode()) > 8192:
        raise ValueError("Expected a bounded team reference")
    try:
        envelope = json.loads(raw, object_pairs_hook=_unique_fields)
    except RecursionError:
        raise ValueError("Invalid team reference") from None
    if (
        not isinstance(envelope, dict)
        or set(envelope) != {"team_reference"}
        or not _canonical_base64(envelope["team_reference"])
    ):
        raise ValueError("Expected only a canonical team reference")
    return envelope["team_reference"]


def parse_fact_reference(raw: str) -> dict[str, str | int]:
    """Use the same strict envelope at the terminal and at the dispatch boundary."""
    if not isinstance(raw, str) or len(raw.encode()) > 1024:
        raise ValueError("Expected a short fact reference")
    try:
        envelope = json.loads(raw, object_pairs_hook=_unique_fields)
    except RecursionError:
        raise ValueError("Invalid fact reference") from None
    if not isinstance(envelope, dict) or set(envelope) != {"personal_fact"}:
        raise ValueError("Expected only a personal fact reference")
    return _fact_pin(envelope["personal_fact"])


def _fact_pin(value: object) -> dict[str, str | int]:
    if not isinstance(value, dict) or set(value) != {"source_id", "version"}:
        raise ValueError("Expected a personal fact source and version")
    source_id, version = value["source_id"], value["version"]
    if (
        not isinstance(source_id, str)
        or str(UUID(source_id)) != source_id
        or type(version) is not int
        or not 1 <= version <= 2_147_483_647
    ):
        raise ValueError("Expected a canonical personal fact source and positive version")
    return {"source_id": source_id, "version": version}
