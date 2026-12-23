#!/usr/bin/env python3
"""Pure-stdlib fallback JSON-RPC 2.0 stdio MCP server implementing the 6-tool GluoMem contract.

Prefer the native ``gluomem-bridge mcp --host <host>`` binary on PATH for <15ms warm
daemon routing. This module remains as a zero-hardcode stdlib fallback and test target.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from dataclasses import asdict
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from routing import (  # noqa: E402
    OutboxDB,
    RouteDecision,
    disabled,
    endpoint,
    open_request,
    resolve_route,
    scrub_secrets,
    stable_event_id,
)

PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "memory_status",
        "description": "Inspect active workspace route, outbox backlog, and server reachability.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "cwd": {"type": "string", "description": "Optional workspace path for the local project label."}
            },
        },
    },
    {
        "name": "memory_workspaces",
        "description": "List memory workspaces available to the current connection.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "cwd": {"type": "string", "description": "Optional workspace path to highlight."}
            },
        },
    },
    {
        "name": "memory_recall",
        "description": (
            "Search local memory. Use company only for an explicit user request "
            "with a separately configured company connection. Never send personal data."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["query"],
            "properties": {
                "query": {"type": "string", "description": "Search query."},
                "target": {
                    "type": "string",
                    "enum": ["auto", "local", "company"],
                    "default": "auto",
                },
                "k": {"type": "integer", "minimum": 1, "maximum": 30, "default": 8},
                "include_sources": {"type": "boolean", "default": False},
                "cwd": {"type": "string", "description": "Optional workspace path for the local project label."},
            },
        },
    },
    {
        "name": "memory_remember",
        "description": (
            "Propose a verified fact for local review only when requested. "
            "Omit secrets."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["content"],
            "properties": {
                "content": {"type": "string"},
                "kind": {
                    "type": "string",
                    "enum": ["fact", "preference", "decision", "episode", "profile"],
                    "default": "decision",
                },
                "target": {"type": "string", "enum": ["auto", "local"], "default": "auto"},
                "cwd": {"type": "string", "description": "Optional workspace path for the local project label."},
            },
        },
    },
    {
        "name": "memory_update",
        "description": (
            "Propose a correction to a previously recalled local memory using an opaque reference "
            "and expected version. Never silently overwrites."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["reference", "content"],
            "properties": {
                "reference": {"type": "string", "description": "Opaque reference returned by memory_recall."},
                "content": {"type": "string", "description": "Corrected memory text."},
                "expected_version": {"type": "integer", "minimum": 1},
                "cwd": {"type": "string", "description": "Optional workspace path for the local project label."},
            },
        },
    },
    {
        "name": "memory_propose_share",
        "description": (
            "Queue a proposal to share a local memory into a team or shared workspace for "
            "steward review. Never auto-publishes."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["reference", "target_workspace"],
            "properties": {
                "reference": {"type": "string", "description": "Opaque reference for the local memory."},
                "target_workspace": {"type": "string", "description": "Destination workspace identifier."},
                "rationale": {"type": "string", "description": "Brief reason for proposing the share."},
                "cwd": {"type": "string", "description": "Optional workspace path for the local project label."},
            },
        },
    },
]


def _http_json(method: str, url: str, key: str, route: RouteDecision, body: dict[str, Any] | None = None) -> dict[str, Any]:
    headers = {
        "Authorization": f"Bearer {key}",
        "X-GluoMem-Tenant": route.tenant_id,
        "X-GluoMem-Principal": route.principal_id,
        "X-GluoMem-Namespace": route.namespace,
    }
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with open_request(req, timeout=4.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _route_for(target: str, explicit_cwd: str | None = None) -> RouteDecision:
    cwd = (explicit_cwd or "").strip() or os.environ.get("GLUOMEM_CWD") or os.getcwd()
    auto = resolve_route(cwd)
    if target == "company":
        tenant = os.getenv("GLUOMEM_COMPANY_TENANT", "").strip()
        namespace = os.getenv("GLUOMEM_COMPANY_NAMESPACE", "").strip()
        if not tenant or not namespace:
            raise ValueError("Configure GLUOMEM_COMPANY_TENANT and GLUOMEM_COMPANY_NAMESPACE")
        return RouteDecision("company", tenant, auto.principal_id, namespace, auto.project, "explicit_company")
    if target == "local":
        return RouteDecision("local", "local", auto.principal_id, "personal", auto.project, "explicit_local")
    return auto


def _recall_one(route: RouteDecision, query: str, k: int, include_sources: bool) -> list[dict[str, Any]]:
    target = route.target
    base, key = endpoint(target)
    payload: dict[str, Any] = {"query": query, "k": k, "profile": "balanced", "include_sources": include_sources}
    res = _http_json("POST", f"{base}/v1/memories:recall", key, route, payload)
    hits = res.get("hits") or []
    out = []
    for h in hits:
        out.append({**h, "target_store": target, "origin_space": h.get("origin_space") or f"{route.tenant_id}:{route.namespace}"})
    return out


def call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if disabled():
        raise ValueError("Memory disabled")
    explicit_cwd = str(args.get("cwd") or "").strip() or None
    if name == "memory_status":
        route = _route_for("auto", explicit_cwd)
        outbox = OutboxDB()
        pending = outbox.pending_counts()
        outbox.close()
        status: dict[str, Any] = {"active_route": asdict(route), "outbox_pending": pending, "servers": {}}
        try:
            base, key = endpoint("local")
            res = _http_json("GET", f"{base}/v1/auth/status", key, route)
            status["servers"]["local"] = {"reachable": True, "scopes": len(res.get("spaces") or [])}
        except (OSError, ValueError):
            status["servers"]["local"] = {"reachable": False}
        return status

    if name == "memory_workspaces":
        route = _route_for("auto", explicit_cwd)
        workspaces: list[dict[str, Any]] = []
        try:
            base, key = endpoint("local")
            res = _http_json("GET", f"{base}/v1/auth/status", key, route)
            for space in res.get("spaces") or []:
                workspaces.append({"id": str(space), "target": "local", "tenant_id": route.tenant_id})
        except (OSError, ValueError):
            pass
        return {"active_route": asdict(route), "workspaces": workspaces}

    if name == "memory_recall":
        query = scrub_secrets(str(args.get("query") or "").strip())[0]
        target = args.get("target", "auto")
        if target not in ("local", "auto", "company"):
            raise ValueError("Select one permitted memory target")
        route = _route_for(target, explicit_cwd)
        hits = _recall_one(route, query, int(args.get("k") or 8), bool(args.get("include_sources", False)))
        return {"target": target, "resolved_route": route.target, "hits": hits}

    if name == "memory_remember":
        raw = str(args.get("content") or "").strip()
        cleaned, redacted = scrub_secrets(raw)
        kind = str(args.get("kind") or "decision")
        if kind not in ("fact", "preference", "decision", "episode", "profile") or not cleaned:
            raise ValueError("Unsupported proposal")
        req_target = str(args.get("target") or "auto")
        if req_target not in ("auto", "local"):
            raise ValueError("Publication requires owner review outside this bridge")
        route = _route_for(req_target, explicit_cwd)
        base, key = endpoint(route.target)
        event_id = stable_event_id("mcp", route.project, cleaned)
        res = _http_json(
            "POST",
            f"{base}/v1/events",
            key,
            route,
            {
                "event_id": event_id,
                "revision": 1,
                "source_type": "tool_output",
                "source_ref": f"repo:{route.project}:mcp",
                "content": cleaned,
                "kind": kind,
                "require_review": True,
                "async_mode": True,
            },
        )
        if (
            res.get("dedup_key") != f"{event_id}:1"
            or res.get("job_type") != "ingest_event"
            or res.get("status") not in ("queued", "leased", "succeeded")
            or res.get("scope") != {
                "tenant_id": route.tenant_id,
                "principal_id": route.principal_id,
                "namespace": route.namespace,
            }
        ):
            raise ValueError("No matching proposal receipt")
        return {
            "target": route.target, "project": route.project, "redacted_kinds": redacted,
            "event_id": event_id, "queued_for_review": True,
        }

    if name == "memory_update":
        reference = str(args.get("reference") or "").strip()
        cleaned, redacted = scrub_secrets(str(args.get("content") or "").strip())
        if not reference or not cleaned:
            raise ValueError("Reference and corrected content are required")
        route = _route_for("local", explicit_cwd)
        base, key = endpoint("local")
        payload: dict[str, Any] = {
            "reference": reference,
            "content": cleaned,
            "require_review": True,
        }
        if args.get("expected_version") is not None:
            payload["expected_version"] = int(args["expected_version"])
        res = _http_json("POST", f"{base}/v1/memories:update", key, route, payload)
        if res.get("status") not in ("queued", "updated", "pending_review"):
            raise ValueError("Update proposal was not confirmed")
        return {
            "target": "local",
            "reference": reference,
            "redacted_kinds": redacted,
            "status": res["status"],
            "queued_for_review": True,
        }

    if name == "memory_propose_share":
        reference = str(args.get("reference") or "").strip()
        target_workspace = str(args.get("target_workspace") or "").strip()
        rationale, redacted = scrub_secrets(str(args.get("rationale") or "").strip())
        if not reference or not target_workspace:
            raise ValueError("Reference and target_workspace are required")
        route = _route_for("local", explicit_cwd)
        event_id = stable_event_id("share", target_workspace, f"{reference}:{rationale}")
        outbox = OutboxDB()
        try:
            outbox.enqueue(
                event_id=event_id,
                route=route,
                payload_json=json.dumps({
                    "event_id": event_id,
                    "kind": "share_proposal",
                    "reference": reference,
                    "target_workspace": target_workspace,
                    "rationale": rationale[:1000],
                    "require_review": True,
                    "auto_publish": False,
                }),
            )
        finally:
            outbox.close()
        return {
            "proposal_id": event_id,
            "target_workspace": target_workspace,
            "redacted_kinds": redacted,
            "published": False,
            "queued_for_steward_review": True,
        }

    raise ValueError(f"Unknown tool: {name}")


def dispatch_rpc(msg: dict[str, Any]) -> dict[str, Any] | None:
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "notifications/initialized":
        return None
    if method == "initialize":
        result = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "gluomem-bridge", "version": "1.0.0"},
        }
        return {"jsonrpc": "2.0", "id": mid, "result": result}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": [] if disabled() else TOOLS}}
    if method == "tools/call":
        try:
            res = call_tool(str(params.get("name")), dict(params.get("arguments") or {}))
            text = json.dumps(res, ensure_ascii=False)
            return {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": text}]}}
        except Exception:
            return {"jsonrpc": "2.0", "id": mid, "result": {"isError": True, "content": [{"type": "text", "text": "Memory unavailable. Check the target and connection."}]}}
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        reply = dispatch_rpc(msg)
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
