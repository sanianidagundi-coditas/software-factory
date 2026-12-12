"""Load prompt templates and fill {{PLACEHOLDERS}}."""

from __future__ import annotations

import re
from pathlib import Path

PROMPT_DIR = Path(__file__).parent / "prompts"
PLACEHOLDER = re.compile(r"\{\{([A-Z0-9_]+)\}\}")


def shared_rules() -> str:
    return (PROMPT_DIR / "_shared.md").read_text(encoding="utf-8").strip()


def template(role: str) -> str:
    return (PROMPT_DIR / f"{role}.md").read_text(encoding="utf-8").strip()


def placeholders(role: str) -> set[str]:
    return set(PLACEHOLDER.findall(template(role)))


def render(role: str, values: dict[str, object]) -> str:
    """Fill every placeholder in one pass. Raises if one has no value, so nothing leaks as {{X}}.

    One pass (not repeated str.replace) means a value that itself contains "{{X}}"
    (for example repository text) is never expanded again.
    """
    text = template(role)
    missing = placeholders(role) - set(values)
    if missing:
        raise KeyError(f"{role}: no value for {sorted(missing)}")

    def sub(m: re.Match[str]) -> str:
        v = values[m.group(1)]
        return v if isinstance(v, str) else str(v)

    return PLACEHOLDER.sub(sub, text)
