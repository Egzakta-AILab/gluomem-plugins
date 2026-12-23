"""A single approved question in an isolated native coding host."""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from kvark_managed import HostContext, ManagedReader, PairedDevice, _origin, _read_private
from native_session import run_native


@dataclass(frozen=True, repr=False)
class Preview:
    harness: str
    model_destination: str
    question: str
    content: str
    step: int = 1
    total: int = 1
    origin: str = ""
    followup_question: str = ""
    personal_fact: bool = False
    confirmation: str = ""
    team_reference: bool = False


class Withheld(RuntimeError):
    """No answer may be delivered to this session."""


def destination(value: str) -> tuple[str, str]:
    """Pin one HTTPS base URL and one exact provider model ID."""
    base, sep, model = value.partition("#")
    url = urlsplit(base)
    origin = _origin("https://" + url.netloc)
    if (
        not sep
        or base != origin + url.path
        or not re.fullmatch(r"(?:/[A-Za-z0-9_-]+)*", url.path)
        or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*", model
        )
    ):
        raise ValueError("Use an HTTPS model base URL followed by # and one model ID")
    return base, model


def _matches(body: dict, model: str, question: str) -> bool:
    # Accept only a fresh one-turn request. Reconstruct the provider input from
    # the approved fields. Never relay host instructions, history or tool input.
    messages = body.get("messages")
    return (
        body.get("model") == model
        and body.get("stream") is True
        and not body.get("tools")
        and not body.get("functions")
        and isinstance(messages, list)
        and len(messages) == 2
        and messages[0].get("role") == "system"
        and isinstance(messages[0].get("content"), str)
        and messages[1]
        in (
            {"role": "user", "content": question},
            {"role": "user", "content": [{"type": "text", "text": question}]},
        )
    )


def _stream(model: str, answer: str) -> bytes:
    chunks = []
    for delta, reason in (
        ({"role": "assistant", "content": answer}, None),
        ({}, "stop"),
    ):
        event = {
            "id": "chatcmpl-managed",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": reason}],
        }
        chunks.append("data: " + json.dumps(event) + "\n\n")
    return ("".join(chunks) + "data: [DONE]\n\n").encode()


def dispatch(
    *,
    policy_file: Path,
    device_token_file: Path | PairedDevice,
    binary: Path,
    approve: Callable[[Preview], bool | str],
    complete: Callable[[str, str, str], str],
    fact_reference: str | None = None,
    team_reference: str | None = None,
    expected_destination: str | None = None,
) -> str:
    """Run once. Both callbacks belong to the trusted owner process, never the host."""
    raw, stamp = _read_private(policy_file, None, 16 * 1024)
    policy = json.loads(raw)
    target, question, harness = (
        policy[k] for k in ("model_destination", "question", "harness")
    )
    _, model = destination(target)
    if (fact_reference is not None or team_reference is not None) and expected_destination != target:
        raise Withheld("Unapproved reference destination")
    if (
        binary.name != harness or not binary.is_absolute()
        or isinstance(device_token_file, PairedDevice) and device_token_file.binary != binary
    ):
        raise Withheld("Use the approved host executable")
    context = HostContext(
        Path(policy["checkout"]),
        secrets.token_hex(16),
        harness,
        "primary",
        target,
        False,
    )
    reader = ManagedReader(
        policy_file, device_token_file, lambda: context, reviewed=True,
        fact_reference=fact_reference, team_reference=team_reference,
    )
    if _read_private(policy_file, context.checkout, 16 * 1024) != (raw, stamp):
        raise Withheld("Policy changed during startup")
    ticket = secrets.token_urlsafe(32)
    used = False
    released = None
    deadline = monotonic() + 115

    def active() -> bool:
        return monotonic() < deadline and not child.done()

    def answer_once() -> str:
        binding = reader._bound()
        questions = binding.questions
        notes, receipts, excerpts = [], [], []
        for index, query in enumerate(questions):
            if not active():
                raise Withheld("Session ended")
            result = reader._preview(index)
            if result is None or not active():
                raise Withheld("No current reviewed evidence")
            note, receipt = result
            if receipt in receipts or note in notes:
                raise Withheld("Duplicate evidence")
            preview = Preview(harness, target, query, note)
            if binding.personal_fact is not None or team_reference is not None:
                preview = Preview(
                    harness, target, query, note, origin=binding.origin,
                    personal_fact=binding.personal_fact is not None,
                    team_reference=team_reference is not None,
                    confirmation=secrets.token_hex(8),
                )
            elif len(questions) == 2:
                preview = Preview(
                    harness, target, query, note, index + 1, 2,
                    origin=binding.origin,
                    followup_question=questions[1] if index == 0 else "",
                )
            decision = approve(preview)
            if preview.personal_fact or preview.team_reference:
                if not isinstance(decision, str):
                    raise Withheld("Reference confirmation required")
                code, separator, selected = decision.partition(" ")
                if not separator or code != preview.confirmation:
                    raise Withheld("Reference confirmation required")
                excerpt = note if selected == "/all" else selected
            else:
                excerpt = note if decision is True else decision
            if (
                not isinstance(excerpt, str)
                or not excerpt.strip()
                or excerpt not in note
                or excerpt in excerpts
            ):
                raise Withheld("No distinct approved excerpt")
            notes.append(note)
            receipts.append(receipt)
            excerpts.append(excerpt)
            evidence = "\n\n".join(excerpts)
            if (len(questions) == 2 or preview.personal_fact or preview.team_reference) and len(evidence.encode()) > 1500:
                raise Withheld("Evidence exceeds limit")
        if not active() or not reader._validate(*receipts) or not active():
            raise Withheld("Preview expired or changed")
        answer = complete(target, question, evidence)
        if (
            not isinstance(answer, str)
            or not answer.strip()
            or len(answer.encode()) > 64 * 1024
        ):
            raise Withheld("Invalid answer")
        if not active() or not reader._validate(*receipts):
            raise Withheld("Access or content changed during generation")
        return answer.strip()

    class Listener(BaseHTTPRequestHandler):
        timeout = 3

        def log_message(self, *args):
            pass

        def do_POST(self):
            nonlocal used, released
            try:
                if (
                    self.path != "/v1/chat/completions"
                    or used
                    or self.headers.get_all("Authorization") != ["Bearer " + ticket]
                    or "Transfer-Encoding" in self.headers
                    or len(self.headers.get_all("Content-Length", ())) != 1
                ):
                    return self.send_error(403)
                used = True
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 256 * 1024:
                    return self.send_error(413)
                if not _matches(json.loads(self.rfile.read(length)), model, question):
                    return self.send_error(400)
                answer = answer_once()
                if not active() or not reader.current():
                    raise Withheld("Session no longer current")
                body = _stream(model, answer)
            except Exception:  # noqa: BLE001 - keep callback and host errors private
                return self.send_error(403)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            released = answer

    # Keep approval and credential access on the owner's main thread. Only
    # the disposable native subprocess receives this one-use loopback ticket.
    with (
        HTTPServer(("127.0.0.1", 0), Listener) as server,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        server.timeout = 0.1
        origin = f"http://127.0.0.1:{server.server_port}"
        child = pool.submit(
            run_native, harness, binary, origin, ticket, model, question
        )
        while not child.done() and monotonic() < deadline:
            server.handle_request()
        try:
            output = child.result()
        except Exception:  # noqa: BLE001 - keep callback and host errors private
            raise Withheld("Native session ended without a verified answer") from None
    if (
        not released
        or output != released
        or monotonic() >= deadline
        or not reader.current()
    ):
        raise Withheld("No matching answer")
    return released
