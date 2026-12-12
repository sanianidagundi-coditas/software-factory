"""Everything the run records under <repo>/.factory/."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class State:
    def __init__(self, repo: Path):
        self.dir = repo / ".factory"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.dir / "run.log"
        self.timeline: list[dict[str, str]] = []
        self.assumptions: list[dict[str, str]] = []
        self.total_cost_usd = 0.0
        self.tokens_in = 0
        self.tokens_out = 0

    # --- log ---------------------------------------------------------------
    def log(self, message: str, *, milestone: bool = False) -> None:
        line = f"{now_iso()} {message}"
        print(line, flush=True)
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        if milestone:
            self.timeline.append({"time": now_iso(), "event": message})
            self.save_json("timeline.json", self.timeline)

    def add_assumptions(self, source: str, items: list[str] | None) -> None:
        for item in items or []:
            if item.strip():
                self.assumptions.append({"source": source, "assumption": item.strip()})
        self.save_json("assumptions.json", self.assumptions)

    # --- json files --------------------------------------------------------
    def save_json(self, name: str, data: Any) -> None:
        tmp = self.dir / (name + ".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.dir / name)

    def load_json(self, name: str, default: Any = None) -> Any:
        p = self.dir / name
        if not p.exists():
            return default
        return json.loads(p.read_text(encoding="utf-8"))

    def save_text(self, name: str, text: str) -> None:
        (self.dir / name).write_text(text, encoding="utf-8")
