"""Plan helpers: validation/repair, task selection, formatting (no AI)."""

from __future__ import annotations

import copy
import json
import re
from typing import Any

# Fields the script adds to tasks; agents never see them in their schemas.
INTERNAL_FIELDS = ("commit", "pr", "blocked_reason", "notes", "issues")
DESIGN_LISTS = ("api", "data_model", "ui", "test_strategy")


def task_num(task_id: str) -> int:
    m = re.search(r"(\d+)$", task_id or "")
    return int(m.group(1)) if m else 0


def next_task_id(tasks: list[dict]) -> str:
    return f"T{max([task_num(t['id']) for t in tasks] + [0]) + 1}"


def next_req_id(points: list[dict]) -> str:
    return f"R{max([task_num(p['id']) for p in points] + [0]) + 1}"


def repair(plan: dict, *, max_tasks: int = 12) -> tuple[dict, list[str]]:
    """Make a plan safe to execute. Returns (plan, notes about what was changed)."""
    plan = copy.deepcopy(plan)
    notes: list[str] = []
    plan.setdefault("requirement_points", [])
    plan.setdefault("assumptions", [])
    design = plan.get("design") if isinstance(plan.get("design"), dict) else {}
    if not design:
        notes.append("Planner gave no design; tasks run without a shared contract.")
    plan["design"] = {
        "summary": str(design.get("summary") or ""),
        **{k: [x for x in as_list(design.get(k)) if x] for k in DESIGN_LISTS},
    }
    tasks: list[dict] = plan.setdefault("tasks", [])

    seen: set[str] = set()
    for t in tasks:
        if not t.get("id") or t["id"] in seen:
            new_id = next_task_id(tasks)
            notes.append(f"Task id {t.get('id')!r} was missing or duplicated; renamed to {new_id}.")
            t["id"] = new_id
        seen.add(t["id"])
        t.setdefault("status", "todo")
        if t["status"] not in ("todo", "done", "blocked", "deferred"):
            t["status"] = "todo"
        for key in ("covers", "files", "test_files", "acceptance_criteria", "depends_on"):
            t.setdefault(key, [])
        t["files"] = [f if isinstance(f, dict) else {"path": str(f), "kind": "existing"} for f in t["files"]]
        t["test_files"] = [p.replace("\\", "/") for p in t["test_files"]]

    # Dependencies must point to tasks earlier in the list.
    earlier: set[str] = set()
    for t in tasks:
        bad = [d for d in t["depends_on"] if d not in earlier]
        if bad:
            notes.append(f"{t['id']}: dropped dependencies on {bad} (unknown or later in the list).")
            t["depends_on"] = [d for d in t["depends_on"] if d in earlier]
        earlier.add(t["id"])

    todo = [t for t in tasks if t["status"] == "todo"]
    if len(todo) > max_tasks:
        for t in todo[max_tasks:]:
            t["status"] = "deferred"
            t["deferred_reason"] = f"Plan exceeded {max_tasks} open tasks."
        notes.append(f"Deferred {len(todo) - max_tasks} tasks beyond the limit of {max_tasks}.")

    known_points = {p["id"] for p in plan["requirement_points"]}
    covered = {c for t in tasks for c in t["covers"]}
    uncovered = sorted(known_points - covered)
    if uncovered:
        notes.append(f"Requirement points with no task: {uncovered}.")
    return plan, notes


def merge_replan(old: dict, new: dict) -> tuple[dict, list[str]]:
    """Done tasks are never edited or dropped by a replan: restore them from the old plan."""
    notes: list[str] = []
    old_by_id = {t["id"]: t for t in old["tasks"]}
    new_tasks = new.get("tasks", [])
    new_ids = {t.get("id") for t in new_tasks}
    done_old = [t for t in old["tasks"] if t["status"] == "done"]

    merged: list[dict] = []
    # Done tasks first, in their original order (they're already committed).
    for t in done_old:
        merged.append(copy.deepcopy(t))
        if t["id"] not in new_ids:
            notes.append(f"Replanner dropped done task {t['id']}; restored.")
    for t in new_tasks:
        if t.get("id") in old_by_id and old_by_id[t["id"]]["status"] == "done":
            if _strip(t) != _strip(old_by_id[t["id"]]):
                notes.append(f"Replanner edited done task {t['id']}; edit ignored.")
            continue
        old_t = old_by_id.get(t.get("id"))
        if old_t:
            for f in INTERNAL_FIELDS:
                if f in old_t and f not in t:
                    t[f] = old_t[f]
        merged.append(t)
    out = {**new, "tasks": merged}
    out.pop("change_summary", None)
    new_design = new.get("design") if isinstance(new.get("design"), dict) else {}
    if not (new_design.get("summary") or any(new_design.get(k) for k in DESIGN_LISTS)) and old.get("design"):
        out["design"] = copy.deepcopy(old["design"])
        notes.append("Replanner gave no design; kept the previous one.")
    return out, notes


def _strip(t: dict) -> dict:
    return {k: v for k, v in t.items() if k not in INTERNAL_FIELDS and k != "status"}


def next_runnable(plan: dict) -> dict | None:
    """First todo task whose dependencies are done. Blocks tasks whose deps can never finish."""
    status = {t["id"]: t["status"] for t in plan["tasks"]}
    for t in plan["tasks"]:
        if t["status"] != "todo":
            continue
        deps = t.get("depends_on", [])
        dead = [d for d in deps if status.get(d) in ("blocked", "deferred")]
        if dead:
            t["status"] = "blocked"
            t["blocked_reason"] = f"Depends on {dead}, which did not finish."
            status[t["id"]] = "blocked"
            continue
        if all(status.get(d) == "done" for d in deps):
            return t
    return None


def for_agent(task: dict) -> str:
    """Task JSON as shown to agents (without script-only fields)."""
    return json.dumps({k: v for k, v in task.items() if k not in INTERNAL_FIELDS}, indent=2)


def with_status(plan: dict) -> str:
    return json.dumps(
        {"requirement_points": plan["requirement_points"], "design": plan.get("design", {}),
         "tasks": plan["tasks"]}, indent=2
    )


def design_md(plan: dict) -> str:
    """The design as Markdown: the contract every builder, fixer and reviewer works to."""
    d = plan.get("design") or {}
    if not (d.get("summary") or any(d.get(k) for k in DESIGN_LISTS)):
        return "(no design: follow the task description)"
    out = ["# Design", "", d.get("summary") or ""]
    if d.get("api"):
        out += ["", "## API contract", "", "| Method | Path | Request | Response | Errors | Status |",
                "|---|---|---|---|---|---|"]
        for e in d["api"]:
            cells = [str(e.get(k, "")).replace("|", "\\|").replace("\n", " ") or "-"
                     for k in ("method", "path", "request", "response", "errors", "status")]
            out.append("| " + " | ".join(cells) + " |")
    if d.get("data_model"):
        out += ["", "## Data model", ""] + [f"- **{c.get('entity', '?')}**: {c.get('change', '')}" for c in d["data_model"]]
    if d.get("ui"):
        out += ["", "## UI", ""]
        for u in d["ui"]:
            calls = ", ".join(as_list(u.get("calls"))) or "none"
            out.append(f"- **{u.get('name', '?')}** (`{u.get('file', '?')}`): {u.get('behaviour', '')} "
                       f"States: {u.get('states', '-')}. Calls: {calls}.")
    if d.get("test_strategy"):
        out += ["", "## Test strategy", ""] + [f"- {t}" for t in d["test_strategy"]]
    return "\n".join(out).strip()


def task_paths(task: dict) -> list[str]:
    paths = [f["path"] for f in task.get("files", [])]
    for p in task.get("test_files", []):
        if p not in paths:
            paths.append(p)
    return paths


def done_summary(plan: dict) -> str:
    lines = []
    for t in plan["tasks"]:
        if t["status"] == "done":
            files = ", ".join(task_paths(t))
            lines.append(f"- {t['id']} {t['title']} (commit {str(t.get('commit', ''))[:8]}): {files}")
    return "\n".join(lines) or "(nothing yet)"


def count(plan: dict, status: str) -> int:
    return sum(1 for t in plan["tasks"] if t["status"] == status)


def as_list(value: Any) -> list:
    return value if isinstance(value, list) else []
