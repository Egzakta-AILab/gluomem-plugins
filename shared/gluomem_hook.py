#!/usr/bin/env python3
"""Pure-stdlib fast GluoMem lifecycle hook entrypoint (< 300ms target, fail-open)."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from routing import (  # noqa: E402
    OutboxDB,
    disabled,
    endpoint,
    open_request,
    RouteDecision,
    is_chatter_only,
    is_subagent_or_guardian,
    resolve_route,
    scrub_secrets,
    stable_event_id,
)


def _post_json(url: str, key: str, route: RouteDecision, body: dict[str, Any], *, timeout_s: float = 0.22) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
            "X-GluoMem-Tenant": route.tenant_id,
            "X-GluoMem-Principal": route.principal_id,
            "X-GluoMem-Namespace": route.namespace,
        },
        method="POST",
    )
    with open_request(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8"))


def flush_outbox(outbox: OutboxDB, *, target: str | None = None, limit: int = 20) -> int:
    if disabled() or target not in (None, "local"):
        return 0
    flushed = 0
    for item in outbox.list_pending(target="local", limit=limit):
        t = item["target"]
        if outbox.is_circuit_open(t):
            continue
        if (item["tenant_id"] != "local" or item["namespace"] != "personal"
                or item["principal_id"] != resolve_route(".").principal_id):
            continue
        try:
            base, key = endpoint(t)
        except ValueError:
            break
        route = RouteDecision(t, item["tenant_id"], item["principal_id"], item["namespace"], item["project"], "outbox")
        try:
            _post_json(f"{base}/v1/events", key, route, json.loads(item["payload_json"]), timeout_s=2.0)
            outbox.mark_sent(item["id"])
            outbox.record_success(t)
            flushed += 1
        except (OSError, urllib.error.URLError, ValueError) as exc:
            outbox.mark_failed(item["id"], str(exc))
            outbox.record_failure(t)
    return flushed


def run_hook(mode: str, host: str, payload: dict[str, Any], *, flush_now: bool = False) -> dict[str, Any]:
    if disabled() or payload.get("private") or payload.get("private_mode"):
        return {"continue": True}
    if mode == "prompt-recall" and os.getenv("GLUOMEM_PROMPT_RECALL") != "1":
        return {"continue": True}
    if mode == "stop-capture" and os.getenv("GLUOMEM_CAPTURE") != "1":
        return {"continue": True}
    cwd = str(payload.get("cwd") or payload.get("workspace") or os.getcwd())
    route = resolve_route(cwd)
    event_map = {
        "session-start": "SessionStart",
        "prompt-recall": "UserPromptSubmit",
        "stop-capture": "Stop",
        "pre-compact": "PreCompact",
    }
    hook_event = event_map[mode]

    if mode == "pre-compact":
        return {"continue": True}

    if mode == "session-start":
        header = route.to_context_header()
        if host == "generic":
            return {"continue": True, "route": asdict(route), "additionalContext": header}
        return {
            "continue": True,
            "hookSpecificOutput": {"hookEventName": hook_event, "additionalContext": header},
        }

    if mode == "prompt-recall":
        query = str(payload.get("prompt") or payload.get("query") or payload.get("user_message") or "").strip()
        if not query or is_chatter_only(query):
            return {"continue": True}
        outbox = OutboxDB()
        try:
            if outbox.is_circuit_open(route.target):
                return {"continue": True}
            base, key = endpoint(route.target)
            res = _post_json(
                f"{base}/v1/memories:recall",
                key,
                route,
                {"query": scrub_secrets(query)[0], "k": 4, "profile": "balanced"},
                timeout_s=0.19,
            )
            outbox.record_success(route.target)
            hits = res.get("hits") or []
            if not hits:
                return {"continue": True}
            lines = [route.to_context_header()]
            for h in hits[:4]:
                fr = h.get("frame", h)
                lines.append(f"- [{route.target}/{route.project}] {str(fr.get('content', '')).strip()[:220]}")
            ctx = "\n".join(lines)
            if host == "generic":
                return {"continue": True, "additionalContext": ctx, "hits_count": len(hits)}
            return {
                "continue": True,
                "hookSpecificOutput": {"hookEventName": hook_event, "additionalContext": ctx},
            }
        except (OSError, urllib.error.URLError, ValueError):
            outbox.record_failure(route.target)
            return {"continue": True}
        finally:
            outbox.close()

    # stop-capture (async-only durable enqueue, never stalls client turn)
    tpath = str(payload.get("transcript_path") or payload.get("session_path") or "")
    if is_subagent_or_guardian(tpath, payload):
        return {"continue": True, "ingested": False, "reason": "subagent_or_guardian_skipped"}

    message = payload.get("last_assistant_message") or payload.get("assistant_message")
    if not isinstance(message, str) or not message.strip():
        return {"continue": True, "ingested": False, "reason": "no_assistant_message"}
    raw_text = message.strip()
    scrubbed, redacted_kinds = scrub_secrets(raw_text)
    if is_chatter_only(scrubbed):
        return {"continue": True, "ingested": False, "reason": "chatter_only"}

    session_id = str(payload.get("session_id") or payload.get("conversation_id") or f"{host}:turn")
    event_id = stable_event_id(host, session_id, scrubbed)
    event_payload = {
        "event_id": event_id,
        "revision": 1,
        "source_type": "tool_output",
        "source_ref": f"repo:{route.project}:{host}",
        "content": scrubbed[:12000],
        "require_review": True,
    }
    outbox = OutboxDB()
    try:
        outbox.enqueue(event_id=event_id, route=route, payload_json=json.dumps(event_payload))
        flushed = flush_outbox(outbox, target=route.target, limit=5) if flush_now else 0
        pending = outbox.pending_counts().get(route.target, 0)
    finally:
        outbox.close()

    return {
        "continue": True,
        "queued": True,
        "target": route.target,
        "project": route.project,
        "redacted_kinds": redacted_kinds,
        "flushed": flushed,
        "pending": pending,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GluoMem stdlib hook client")
    parser.add_argument("mode", choices=["session-start", "prompt-recall", "stop-capture", "pre-compact", "flush"])
    parser.add_argument(
        "--host",
        choices=[
            "claude",
            "claude-code",
            "codex",
            "antigravity",
            "pi",
            "cursor",
            "gemini",
            "opencode",
            "hermes",
            "openclaw",
            "generic",
        ],
        default="generic",
    )
    parser.add_argument("--flush-now", action="store_true")
    args = parser.parse_args(argv)

    if disabled():
        print(json.dumps({"flushed": 0} if args.mode == "flush" else {"continue": True}))
        return 0
    if args.mode == "flush":
        outbox = OutboxDB()
        try:
            count = flush_outbox(outbox)
            print(json.dumps({"flushed": count, "pending": outbox.pending_counts()}))
        finally:
            outbox.close()
        return 0

    raw = sys.stdin.read() if not sys.stdin.isatty() else "{}"
    try:
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except ValueError:
        payload = {}
    try:
        out = run_hook(args.mode, args.host, payload, flush_now=args.flush_now)
    except (OSError, sqlite3.Error):
        out = {"continue": True, "ingested": False, "reason": "outbox_unavailable"}
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
