"""Pure-stdlib cross-platform GluoMem routing, secret scrubbing, and durable SQLite outbox."""

from __future__ import annotations

from html import escape
import hashlib
import os
import re
import sqlite3
import stat
import urllib.request
from urllib.parse import urlsplit
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

RouteTarget = Literal["company", "local"]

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


def disabled() -> bool:
    """Recheck each call so an owner can pause running MCP processes too."""
    if os.getenv("GLUOMEM_DISABLED") == "1":
        return True
    try:
        (home_gluomem_dir() / "disabled").lstat()
    except FileNotFoundError:
        return False
    except OSError:
        pass  # Unreadable state is not consent.
    return True


def endpoint(target: str) -> tuple[str, str]:
    """Only explicitly configured company reads may leave the loopback interface."""
    if disabled():
        raise ValueError("Memory disabled")
    if target == "local":
        url = os.getenv("GLUOMEM_LOCAL_URL", "").rstrip("/")
        if not re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}", url):
            raise ValueError("Configure GLUOMEM_LOCAL_URL as http://127.0.0.1:PORT")
        key = os.getenv("GLUOMEM_LOCAL_KEY")
    elif target == "company" and os.getenv("GLUOMEM_ALLOW_COMPANY") == "1":
        url = os.getenv("GLUOMEM_COMPANY_URL", "").rstrip("/")
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.path or parsed.query or parsed.fragment):
            raise ValueError("Configure a dedicated HTTPS company origin")
        key = os.getenv("GLUOMEM_COMPANY_KEY")
    else:
        raise ValueError("Target unavailable")
    if not key or not key.strip():
        raise ValueError("Missing dedicated credential")
    return url, key


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def open_request(req: urllib.request.Request, timeout: float):
    if disabled():
        raise ValueError("Memory disabled")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    return opener.open(req, timeout=timeout)


@dataclass(frozen=True, slots=True)
class RouteDecision:
    target: RouteTarget
    tenant_id: str
    principal_id: str
    namespace: str
    project: str
    reason: str

    def to_context_header(self) -> str:
        return (
            f'<memory_context route="{self.target}" project="{escape(self.project)}" '
            f'tenant="{self.tenant_id}" namespace="{self.namespace}" '
            f'reason="{self.reason}" />'
        )


def resolve_route(cwd: str | Path, *, principal: str | None = None) -> RouteDecision:
    """A path supplies a display tag only. It never selects an audience."""
    folder = str(cwd).replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] or "workspace"
    owner = principal or os.getenv("GLUOMEM_PRINCIPAL") or "owner"
    return RouteDecision("local", "local", owner, "personal", folder, "default_local")


def _prepare_outbox(path: Path) -> None:
    root = path.parent
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "posix":
        return  # Use an owner-only profile directory with inherited Windows ACLs.
    directory = root.lstat()
    if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.geteuid()
            or directory.st_mode & 0o022):
        raise PermissionError("Use a dedicated, owner-controlled outbox directory")
    # Create the file privately before SQLite opens it. Tighten legacy files and
    # recovery journals without changing permissions on arbitrary existing folders.
    for suffix in ("", "-journal", "-wal", "-shm"):
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            fd = os.open(str(path) + suffix, flags if suffix else flags | os.O_CREAT, 0o600)
        except FileNotFoundError:
            if suffix:
                continue
            raise
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_nlink != 1):
                raise PermissionError("Unsafe outbox file")
            if stat.S_IMODE(info.st_mode) != 0o600:
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)


class OutboxDB:
    """Durable SQLite outbox + circuit breaker state under ``~/.gluomem/outbox.sqlite``."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.path = db_path or (home_gluomem_dir() / "outbox.sqlite")
        _prepare_outbox(self.path)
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
