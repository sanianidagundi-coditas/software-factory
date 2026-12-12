"""Run configuration. Defaults can be overridden by a TOML file (see factory.example.toml)."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_MODEL = "claude-opus-5-5"  # planner, replanner, final review
ROUTINE_MODEL = "claude-sonnet-5-5"  # scout, builder, fixer, task review, reporter

READ_TOOLS = ["Read", "Glob", "Grep"]
WRITE_TOOLS = ["Read", "Write", "Edit", "Glob", "Grep", "Bash"]

# Tools each role may use. An empty list means no tools at all.
ROLE_TOOLS: dict[str, list[str]] = {
    "scout": READ_TOOLS + ["Bash"],
    "planner": READ_TOOLS,
    "builder": WRITE_TOOLS,
    "fixer": WRITE_TOOLS,
    "review_task": READ_TOOLS,
    "review_final": READ_TOOLS,
    "replanner": [],
    "reporter": [],
}

# Denied in every permission mode, even if Bash is allowed.
DENIED_COMMANDS = [
    "Bash(git commit*)",
    "Bash(git push*)",
    "Bash(git reset*)",
    "Bash(git checkout*)",
    "Bash(git switch*)",
    "Bash(git stash*)",
    "Bash(git rebase*)",
    "Bash(git merge*)",
    "Bash(git clean*)",
    "Bash(rm -rf*)",
]


@dataclass
class RoleConfig:
    model: str = DEFAULT_MODEL
    effort: str | None = None  # low | medium | high | xhigh | max; None = model default
    max_turns: int = 60
    max_budget_usd: float | None = None


@dataclass
class Config:
    roles: dict[str, RoleConfig] = field(default_factory=dict)
    fixer_attempts: int = 2
    agent_retries: int = 1
    command_timeout_s: int = 900
    reserve_minutes: float = 12.0
    first_task_estimate_minutes: float = 10.0
    min_tasks: int = 3
    max_tasks: int = 12
    max_prompt_file_chars: int = 12_000
    max_diff_chars: int = 40_000

    def role(self, name: str) -> RoleConfig:
        return self.roles.get(name) or RoleConfig()

    @classmethod
    def load(cls, path: Path | None) -> "Config":
        cfg = cls(roles={r: _default_role(r) for r in ROLE_TOOLS})
        if path is None:
            return cfg
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
        for key, value in data.items():
            if key == "roles":
                for role, overrides in value.items():
                    base = cfg.roles.setdefault(role, RoleConfig())
                    for k, v in overrides.items():
                        if not hasattr(base, k):
                            raise ValueError(f"Unknown setting roles.{role}.{k}")
                        setattr(base, k, v)
            elif hasattr(cfg, key):
                setattr(cfg, key, value)
            else:
                raise ValueError(f"Unknown setting {key}")
        return cfg


def _default_role(role: str) -> RoleConfig:
    """Cost-conscious defaults: Opus only where judgment over the whole plan matters
    (planning, replanning, final coverage); Sonnet at medium effort for routine work.
    Every call is capped; a call that hits its cap fails and is not retried."""
    if role in ("planner", "replanner", "review_final"):
        return RoleConfig(model=DEFAULT_MODEL, effort="medium", max_turns=40, max_budget_usd=2.0)
    if role in ("builder", "fixer"):
        return RoleConfig(model=ROUTINE_MODEL, effort="medium", max_turns=60, max_budget_usd=1.5)
    if role == "reporter":
        return RoleConfig(model=ROUTINE_MODEL, effort="medium", max_turns=3, max_budget_usd=0.5)
    return RoleConfig(model=ROUTINE_MODEL, effort="medium", max_turns=40, max_budget_usd=1.0)
