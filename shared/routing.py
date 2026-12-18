"""Pure-stdlib cross-platform GluoMem routing, secret scrubbing, and durable SQLite outbox."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]

RouteTarget = Literal["company", "local"]

_EGZAKTA_REMOTE_RE = re.compile(r"(?:github\.com[:/]|/)egzakta-ailab/([^/\s.]+)", re.IGNORECASE)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pem_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")),
    ("openrouter_key", re.compile(r"\bsk-or-v1-[A-Za-z0-9]{16,}\b")),
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,}\b")),
    ("openai_key", re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{20,}\b")),
    ("github_pat", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("linear_key", re.compile(r"\blin_api_[A-Za-z0-9]{16,}\b")),
    ("aws_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("bearer_header", re.compile(r"(?i)(Authorization\s*:\s*Bearer\s+)[^\s\"'`]{12,}")),
    ("env_secret", re.compile(r"(?im)^([ \t]*(?:export[ \t]+)?[A-Z0-9_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|DSN|PRIVATE_KEY)[A-Z0-9_]*[ \t]*=[ \t]*)([^\s#]{8,})")),
)

_CHATTER_EXACT = frozenset({
    "ok", "okay", "k", "yes", "yep", "yeah", "no", "nope", "sure",
    "thanks", "thank you", "ty", "continue", "go ahead", "proceed",
    "done", "looks good", "lgtm", "run pytest", "pytest", "run tests",
})


def home_gluomem_dir() -> Path:
    raw = os.environ.get("GLUOMEM_HOME")
    return Path(raw).expanduser() if raw else (Path.home() / ".gluomem")


def scrub_secrets(text: str) -> tuple[str, list[str]]:
    if not text:
        return text, []
    found: list[str] = []
    out = text
    for kind, pat in _SECRET_PATTERNS:
        if kind in {"bearer_header", "env_secret"}:
            out, n = pat.subn(rf"\1[REDACTED:{kind}]", out)
        else:
            out, n = pat.subn(f"[REDACTED:{kind}]", out)
        if n > 0 and kind not in found:
            found.append(kind)
    return out, found


def is_subagent_or_guardian(transcript_path: str = "", payload: dict[str, Any] | None = None) -> bool:
    norm = transcript_path.replace("\\", "/").lower()
    if "/subagents/" in norm or norm.endswith(".subagent.jsonl"):
        return True
    if not payload:
        return False
    if payload.get("is_subagent") or payload.get("isSidechain"):
        return True
    src = str(payload.get("source") or "").lower()
    role = str(payload.get("agent_role") or payload.get("role") or "").lower()
    if src == "subagent" or "guardian" in src or "guardian" in role:
        return True
    return False


def is_chatter_only(text: str) -> bool:
    cleaned = text.strip()
    if not cleaned:
        return True
    norm = re.sub(r"[.!?\s]+$", "", cleaned.lower())
    return norm in _CHATTER_EXACT or len(cleaned) < 10


def _read_git_origin(cwd: Path) -> str:
    # Fast direct .git/config probe first (~0.2ms, zero subprocess overhead)
    cur = cwd.resolve()
    for parent in (cur, *cur.parents):
        git_cfg = parent / ".git" / "config"
        if git_cfg.is_file():
            try:
                raw = git_cfg.read_text(encoding="utf-8", errors="ignore")
                in_origin = False
                for line in raw.splitlines():
                    s = line.strip()
                    if s.startswith("["):
                        in_origin = s.lower() == '[remote "origin"]'
                    elif in_origin and s.lower().startswith("url ="):
                        return s.split("=", 1)[1].strip()
            except OSError:
                break
            break
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=0.35,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _load_user_overrides() -> tuple[list[str], list[str]]:
    cfg_path = home_gluomem_dir() / "config.toml"
    if not cfg_path.is_file() or tomllib is None:
        return [], []
    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        routing = data.get("routing") or {}
        work_folders = [str(p).replace("\\", "/").rstrip("/").lower() for p in routing.get("work_folders", [])]
        deny_local = [str(p).replace("\\", "/").rstrip("/").lower() for p in routing.get("always_local", [])]
        return work_folders, deny_local
    except Exception:
        return [], []


@dataclass(frozen=True, slots=True)
class RouteDecision:
    target: RouteTarget
    tenant_id: str
    principal_id: str
    namespace: str
    project: str
    reason: str
    git_origin: str = ""

    def to_context_header(self) -> str:
        return (
            f'<memory_context route="{self.target}" project="{self.project}" '
            f'tenant="{self.tenant_id}" namespace="{self.namespace}" '
            f'reason="{self.reason}" local_fallback="available" />'
        )


def resolve_route(cwd: str | Path, *, principal: str | None = None) -> RouteDecision:
    """Resolve cross-platform git-remote and meta-repo routing for a working directory."""
    raw = str(cwd).strip()
    is_win_drive = bool(re.match(r"^[A-Za-z]:[\\/]", raw))
    if is_win_drive and os.name != "nt":
        norm_path = raw.replace("\\", "/").rstrip("/")
        folder_name = norm_path.rsplit("/", 1)[-1] or "workspace"
        resolved = Path(norm_path)
    else:
        p = Path(raw).expanduser()
        try:
            resolved = p.resolve()
        except OSError:
            resolved = p
        norm_path = str(resolved).replace("\\", "/")
        folder_name = resolved.name or "workspace"
    low_path = norm_path.lower()
    eff_principal = principal or os.environ.get("GLUOMEM_PRINCIPAL") or "mikhail"

    _, always_local = _load_user_overrides()
    for deny in always_local:
        if deny and low_path.startswith(deny):
            return RouteDecision("local", "local", eff_principal, "personal", folder_name, "user_always_local")

    # Meta-repo detection: .../egzakta/<child_repo>/... -> company + sub-project tag
    parts = [part for part in norm_path.split("/") if part]
    for idx, seg in enumerate(parts):
        if seg.lower() == "egzakta" and idx + 1 < len(parts):
            sub_proj = parts[idx + 1]
            # Check inner child repo git origin first
            sub_root = Path("/".join(parts[: idx + 2]))
            if norm_path.startswith("/"):
                sub_root = Path("/" + str(sub_root))
            origin = _read_git_origin(resolved) or _read_git_origin(sub_root)
            return RouteDecision("company", "egzakta", eff_principal, "my_work", sub_proj, "egzakta_meta_repo", origin)

    origin = _read_git_origin(resolved)
    m = _EGZAKTA_REMOTE_RE.search(origin)
    if m:
        repo_name = m.group(1)
        return RouteDecision("company", "egzakta", eff_principal, "my_work", repo_name, "git_remote_egzakta_ailab", origin)

    work_folders, _ = _load_user_overrides()
    for wf in work_folders:
        if wf and low_path.startswith(wf):
            return RouteDecision("company", "egzakta", eff_principal, "my_work", folder_name, "user_work_folder", origin)

    return RouteDecision("local", "local", eff_principal, "personal", folder_name, "default_local", origin)


class OutboxDB:
    """Durable SQLite outbox + circuit breaker state under ``~/.gluomem/outbox.sqlite``."""

    def __init__(self, db_path: Path | None = None) -> None:
        root = home_gluomem_dir()
        root.mkdir(parents=True, exist_ok=True)
        self.path = db_path or (root / "outbox.sqlite")
        self._conn = sqlite3.connect(str(self.path), timeout=2.0)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS pending_events ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "event_id TEXT UNIQUE NOT NULL, "
            "target TEXT NOT NULL, "
            "tenant_id TEXT NOT NULL, "
            "principal_id TEXT NOT NULL, "
            "namespace TEXT NOT NULL, "
            "project TEXT NOT NULL, "
            "payload_json TEXT NOT NULL, "
            "created_at REAL NOT NULL, "
            "attempts INTEGER NOT NULL DEFAULT 0, "
            "last_error TEXT)"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS circuit_state ("
            "target TEXT PRIMARY KEY, "
            "failures INTEGER NOT NULL DEFAULT 0, "
            "opened_until REAL NOT NULL DEFAULT 0)"
        )
        self._conn.commit()

    def enqueue(self, *, event_id: str, route: RouteDecision, payload_json: str) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO pending_events "
            "(event_id, target, tenant_id, principal_id, namespace, project, payload_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                event_id,
                route.target,
                route.tenant_id,
                route.principal_id,
                route.namespace,
                route.project,
                payload_json,
                time.time(),
            ),
        )
        self._conn.commit()

    def pending_counts(self) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT target, COUNT(*) FROM pending_events GROUP BY target"
        ).fetchall()
        return {str(r[0]): int(r[1]) for r in rows}

    def list_pending(self, target: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        sql = (
            "SELECT id, event_id, target, tenant_id, principal_id, namespace, project, payload_json, attempts "
            "FROM pending_events"
        )
        params: tuple[Any, ...] = ()
        if target:
            sql += " WHERE target = ?"
            params = (target,)
        sql += " ORDER BY id ASC LIMIT ?"
        params = (*params, limit)
        cur = self._conn.execute(sql, params)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]

    def mark_sent(self, row_id: int) -> None:
        self._conn.execute("DELETE FROM pending_events WHERE id = ?", (row_id,))
        self._conn.commit()

    def mark_failed(self, row_id: int, error: str) -> None:
        self._conn.execute(
            "UPDATE pending_events SET attempts = attempts + 1, last_error = ? WHERE id = ?",
            (error[:240], row_id),
        )
        self._conn.commit()

    def is_circuit_open(self, target: str) -> bool:
        row = self._conn.execute(
            "SELECT opened_until FROM circuit_state WHERE target = ?", (target,)
        ).fetchone()
        return bool(row and float(row[0]) > time.time())

    def record_success(self, target: str) -> None:
        self._conn.execute(
            "INSERT INTO circuit_state (target, failures, opened_until) VALUES (?, 0, 0) "
            "ON CONFLICT(target) DO UPDATE SET failures = 0, opened_until = 0",
            (target,),
        )
        self._conn.commit()

    def record_failure(self, target: str, *, threshold: int = 3, cooldown_s: float = 30.0) -> None:
        row = self._conn.execute(
            "SELECT failures FROM circuit_state WHERE target = ?", (target,)
        ).fetchone()
        fails = (int(row[0]) if row else 0) + 1
        opened_until = time.time() + cooldown_s if fails >= threshold else 0.0
        self._conn.execute(
            "INSERT INTO circuit_state (target, failures, opened_until) VALUES (?, ?, ?) "
            "ON CONFLICT(target) DO UPDATE SET failures = ?, opened_until = ?",
            (target, fails, opened_until, fails, opened_until),
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()


def stable_event_id(host: str, session_id: str, text: str) -> str:
    digest = hashlib.sha256(f"{host}:{session_id}:{text}".encode("utf-8")).hexdigest()[:24]
    return f"hook-{host}-{digest}"
