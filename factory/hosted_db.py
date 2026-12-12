"""Use a hosted (web) database instead of a local Docker one.

When DATABASE_URL is set in the factory's environment (for example a free Neon or Supabase
Postgres), every command the factory runs inherits it, so the repo's migrate/seed scripts and
tests reach that database. The Docker steps of `db_setup` are then dropped, so Docker Desktop
is not needed.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

DB_ENV = "DATABASE_URL"
_DOCKER = re.compile(r"\b(docker|docker-compose|podman|podman-compose)\b")
_SCRIPT = re.compile(r"^(?:pnpm|yarn|npm|bun)\s+(?:run\s+)?([\w:.-]+)\s*$")


def configured() -> bool:
    return bool(os.environ.get(DB_ENV, "").strip())


def _scripts(repo: Path) -> dict[str, str]:
    try:
        return json.loads((repo / "package.json").read_text(encoding="utf-8")).get("scripts") or {}
    except (OSError, ValueError, AttributeError):
        return {}


def _starts_container(step: str, scripts: dict[str, str]) -> bool:
    if _DOCKER.search(step):
        return True
    m = _SCRIPT.match(step.strip())  # `pnpm db:up` where db:up is `docker compose up -d db`
    return bool(m and _DOCKER.search(scripts.get(m.group(1), "")))


def strip_docker(command: str, repo: Path) -> str:
    """`docker compose up -d --wait && pnpm db:reset` -> `pnpm db:reset`."""
    scripts = _scripts(repo)
    steps = [s.strip() for s in command.split("&&")]
    return " && ".join(s for s in steps if s and not _starts_container(s, scripts))


def apply(repo: Path, cmds: dict) -> tuple[str, str] | None:
    """Drop the Docker steps from db_setup when a hosted database is configured.
    Returns (before, after) when the command changed, else None."""
    before = cmds.get("db_setup") or ""
    if not before or not configured():
        return None
    after = strip_docker(before, repo)
    if after == before:
        return None
    cmds["db_setup"] = after
    return before, after
