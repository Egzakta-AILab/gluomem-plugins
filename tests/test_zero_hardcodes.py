"""Static zero-hardcode check across gluomem-plugins production, manifest, doc, and test files."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Build forbidden patterns without embedding literal target tokens verbatim in one matchable line.
_FORBIDDEN: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("org_name", re.compile("egz" + "akta", re.IGNORECASE)),
    ("owner_first_name", re.compile("mikh" + "ail", re.IGNORECASE)),
    ("owner_last_name", re.compile("pavl" + "uhin", re.IGNORECASE)),
    ("legacy_namespace", re.compile("my_" + "work", re.IGNORECASE)),
    ("rack_ip", re.compile(r"192\.168\.36\." + "11")),
    ("users_abs_path", re.compile("/Us" + "ers/")),
    ("placeholder_abs_path", re.compile("/ABSOLUTE/" + "PATH/")),
    ("pilot_provider_url", re.compile("openrouter" + r"\.ai", re.IGNORECASE)),
    ("legacy_loopback_port", re.compile(r"127\.0\.0\.1:876[56]")),
    ("hardcoded_team_scope", re.compile("team:" + r"[a-z0-9_/-]+", re.IGNORECASE)),
)

_SKIP_DIRS = {".git", "__pycache__", ".pytest_cache"}
_SKIP_FILES = {Path(__file__).resolve()}
_TEXT_SUFFIXES = {".py", ".json", ".toml", ".yaml", ".yml", ".ts", ".js", ".mjs", ".md", ".example"}


def _iter_repo_files() -> list[Path]:
    files: list[Path] = []
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        if any(part in _SKIP_DIRS for part in path.parts):
            continue
        if path.resolve() in _SKIP_FILES:
            continue
        if path.suffix.lower() in _TEXT_SUFFIXES or path.name.endswith(".json"):
            files.append(path)
    return sorted(files)


def test_zero_hardcodes_across_repo() -> None:
    violations: list[str] = []
    for path in _iter_repo_files():
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(ROOT)
        for lineno, line in enumerate(text.splitlines(), start=1):
            for label, pattern in _FORBIDDEN:
                if pattern.search(line):
                    violations.append(f"{rel}:{lineno}: matched {label}")
    assert not violations, "Hardcodes found:\n" + "\n".join(violations)
