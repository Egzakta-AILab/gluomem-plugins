#!/usr/bin/env python3
"""Pure-stdlib Dual-Target JSON-RPC 2.0 stdio MCP server for Claude Code, Codex, and Antigravity."""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from routing import (  # noqa: E402
    OutboxDB,
    RouteDecision,
    resolve_route,
    scrub_secrets,
    stable_event_id,
)

PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "memory_recall",
        "description": (
            "Search persistent memory. Specify target='company' (Egzakta shared/.11), "
            "'local' (non-work/games), 'both', or 'auto' (routed by current git repo)."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["query"],
            "properties": {
                "query": {"type": "string", "description": "Search query."},
                "target": {
                    "type": "string",
                    "enum": ["auto", "company", "local", "both"],
                    "default": "auto",
                },
                "k": {"type": "integer", "minimum": 1, "maximum": 30, "default": 8},
                "include_sources": {"type": "boolean", "default": False},
                "cwd": {"type": "string", "description": "Optional workspace path for repo auto-routing."},
            },
        },
    },
    {
        "name": "memory_remember",
        "description": (
            "Save a concise verified decision, preference, or fact to memory. "
            "Secrets are automatically redacted before transmission."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["content"],
            "properties": {
                "content": {"type": "string"},
                "kind": {
                    "type": "string",
                    "enum": ["fact", "preference", "decision", "procedure", "episode", "profile"],
                    "default": "decision",
                },
                "target": {"type": "string", "enum": ["auto", "company", "local"], "default": "auto"},
                "cwd": {"type": "string", "description": "Optional workspace path for repo auto-routing."},
            },
        },
    },
    {
        "name": "memory_status",
        "description": "Inspect active route (company vs local), outbox backlog, and server reachability.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "cwd": {"type": "string", "description": "Optional workspace path for repo auto-routing."}
            },
        },
    },
]


def _endpoint(target: str) -> tuple[str, str]:
    if target == "company":
        return (
            os.environ.get("GLUOMEM_COMPANY_URL", "http://127.0.0.1:8765").rstrip("/"),
            os.environ.get("GLUOMEM_COMPANY_KEY", os.environ.get("GLUOMEM_SERVICE_KEY", "gluomem-local-dev-key-32-chars-min!!")),
        )
    return (
        os.environ.get("GLUOMEM_LOCAL_URL", "http://127.0.0.1:8766").rstrip("/"),
        os.environ.get("GLUOMEM_LOCAL_KEY", os.environ.get("GLUOMEM_SERVICE_KEY", "gluomem-local-dev-key-32-chars-min!!")),
    )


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
    with urllib.request.urlopen(req, timeout=4.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _route_for(target: str, explicit_cwd: str | None = None) -> RouteDecision:
    cwd = (explicit_cwd or "").strip() or os.environ.get("GLUOMEM_CWD") or os.getcwd()
    auto = resolve_route(cwd)
    if target == "company":
        return RouteDecision("company", "egzakta", auto.principal_id, "my_work", auto.project, "explicit_company")
    if target == "local":
        return RouteDecision("local", "local", auto.principal_id, "personal", auto.project, "explicit_local")
    return auto


def _recall_one(target: str, query: str, k: int, include_sources: bool, cwd: str | None = None) -> list[dict[str, Any]]:
    route = _route_for(target, cwd)
    base, key = _endpoint(target)
    payload: dict[str, Any] = {"query": query, "k": k, "profile": "balanced", "include_sources": include_sources}
    if target == "company":
        proj_low = route.project.lower()
        extras: list[dict[str, str]] = [
            {"tenant_id": "egzakta", "principal_id": route.principal_id, "namespace": "egzakta"}
        ]
        if "sparkle" in proj_low:
            extras.append({"tenant_id": "egzakta", "principal_id": route.principal_id, "namespace": "team:sparkle"})
        elif "kvark" in proj_low:
            extras.append({"tenant_id": "egzakta", "principal_id": route.principal_id, "namespace": "team:kvark"})
        elif "gluomem" in proj_low:
            extras.append({"tenant_id": "egzakta", "principal_id": route.principal_id, "namespace": "team:gluomem"})
        payload["extra_scopes"] = extras
    try:
        res = _http_json("POST", f"{base}/v1/memories:recall", key, route, payload)
    except (OSError, urllib.error.URLError, ValueError):
        return []
    hits = res.get("hits") or []
    out = []
    for h in hits:
        out.append({**h, "target_store": target, "origin_space": h.get("origin_space") or f"{route.tenant_id}:{route.namespace}"})
    return out


def call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    explicit_cwd = str(args.get("cwd") or "").strip() or None
    if name == "memory_status":
        route = _route_for("auto", explicit_cwd)
        outbox = OutboxDB()
        pending = outbox.pending_counts()
        outbox.close()
        status: dict[str, Any] = {"active_route": asdict(route), "outbox_pending": pending, "servers": {}}
        for t in ("company", "local"):
            base, key = _endpoint(t)
            r = _route_for(t, explicit_cwd)
            try:
                res = _http_json("GET", f"{base}/v1/inspect/scopes", key, r)
                status["servers"][t] = {"reachable": True, "url": base, "scopes": len(res.get("scopes") or [])}
            except Exception as exc:
                status["servers"][t] = {"reachable": False, "url": base, "error": str(exc)}
        return status

    if name == "memory_recall":
        query = str(args.get("query") or "").strip()
        req_target = str(args.get("target") or "auto")
        k = int(args.get("k") or 8)
        inc = bool(args.get("include_sources", False))
        auto_route = _route_for("auto", explicit_cwd)
        targets = ["company", "local"] if req_target == "both" else ([auto_route.target] if req_target == "auto" else [req_target])
        if len(targets) == 1:
            hits = _recall_one(targets[0], query, k, inc, explicit_cwd)
        else:
            with ThreadPoolExecutor(max_workers=2) as pool:
                futs = [pool.submit(_recall_one, t, query, k, inc, explicit_cwd) for t in targets]
                merged: list[dict[str, Any]] = []
                for fut in futs:
                    merged.extend(fut.result())
            merged.sort(key=lambda h: float(h.get("final", 0.0)), reverse=True)
            hits = merged[:k]
        return {"target": req_target, "resolved_route": auto_route.target, "hits": hits}

    if name == "memory_remember":
        raw = str(args.get("content") or "").strip()
        cleaned, redacted = scrub_secrets(raw)
        kind = str(args.get("kind") or "decision")
        req_target = str(args.get("target") or "auto")
        route = _route_for("auto" if req_target == "auto" else req_target, explicit_cwd)
        base, key = _endpoint(route.target)
        event_id = stable_event_id("mcp", route.project, cleaned)
        res = _http_json(
            "POST",
            f"{base}/v1/events",
            key,
            route,
            {
                "event_id": event_id,
                "revision": 1,
                "source_type": "explicit_memory",
                "source_ref": f"repo:{route.project}:mcp",
                "content": cleaned,
                "kind": kind,
                "require_review": False,
            },
        )
        return {"target": route.target, "project": route.project, "redacted_kinds": redacted, "event_id": res.get("event_id")}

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
            "serverInfo": {"name": "gluomem-bridge", "version": "0.2.0"},
        }
        return {"jsonrpc": "2.0", "id": mid, "result": result}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        try:
            res = call_tool(str(params.get("name")), dict(params.get("arguments") or {}))
            text = json.dumps(res, ensure_ascii=False)
            return {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": text}]}}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": mid, "result": {"isError": True, "content": [{"type": "text", "text": str(exc)}]}}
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
