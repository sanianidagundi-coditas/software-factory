"""JSON schemas for each agent's structured output (passed as output_format)."""

from __future__ import annotations

from typing import Any


def _obj(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": props,
        "required": required if required is not None else list(props),
        "additionalProperties": False,
    }


STR = {"type": "string"}
STR_LIST = {"type": "array", "items": STR}
ASSUMPTIONS = {"type": "array", "items": STR, "description": "Choices made without asking."}

TASK_STATUS = {"type": "string", "enum": ["todo", "done", "blocked", "deferred"]}
PRIORITY = {"type": "string", "enum": ["must", "should", "could"]}

REQUIREMENT_POINT = _obj(
    {"id": {**STR, "description": "R1, R2, ..."}, "text": STR, "priority": PRIORITY}
)

TASK = _obj(
    {
        "id": {**STR, "description": "T1, T2, ..."},
        "title": STR,
        "description": {**STR, "description": "Specific enough to implement without the requirement."},
        "covers": {**STR_LIST, "description": "Requirement point ids."},
        "priority": PRIORITY,
        "files": {
            "type": "array",
            "items": _obj({"path": STR, "kind": {"type": "string", "enum": ["new", "existing"]}}),
        },
        "test_files": {**STR_LIST, "description": "Repo-relative test file paths this task adds or changes."},
        "acceptance_criteria": STR_LIST,
        "tests": {**STR, "description": "What tests to add and where."},
        "depends_on": STR_LIST,
        "status": TASK_STATUS,
        "deferred_reason": STR,
    },
    required=[
        "id", "title", "description", "covers", "priority", "files", "test_files",
        "acceptance_criteria", "tests", "depends_on", "status",
    ],
)

COMMAND_CONF = {"type": "string", "enum": ["verified", "likely", "guess", "none"]}

SCOUT = _obj(
    {
        "languages": STR_LIST,
        "frameworks": STR_LIST,
        "package_manager": STR,
        "commands": _obj(
            {
                "install": STR,
                "build": STR,
                "typecheck": {**STR, "description": "Type check only, e.g. pnpm -r typecheck or tsc --noEmit. \"\" if none."},
                "lint": STR,
                "test_all": STR,
                "test_one": {**STR, "description": "Command with a {file} placeholder, or {pkg_dir} + {pkg_file} "
                             "for a test inside a workspace package."},
                "db_setup": {**STR, "description": "Start and reset/seed the database (e.g. docker compose up -d "
                             "&& pnpm db:reset). Must finish on its own."},
                "serve": {**STR, "description": "Starts the API and web app for manual use (e.g. pnpm dev). "
                          "Runs until stopped; the script starts and stops it."},
                "web_url": {**STR, "description": "URL of the web app once served, e.g. http://localhost:5173"},
            }
        ),
        "commands_confidence": _obj(
            {k: COMMAND_CONF for k in ("install", "build", "lint", "test_all", "test_one")}
        ),
        "structure": _obj({"source_dirs": STR_LIST, "test_dirs": STR_LIST, "entry_points": STR_LIST}),
        "conventions": STR_LIST,
        "test_style": STR,
        "relevant_files": STR_LIST,
        "env_notes": STR_LIST,
        "assumptions": ASSUMPTIONS,
    }
)

OPEN_QUESTION = _obj(
    {
        "question": STR,
        "why": {**STR, "description": "What changes for users or tests depending on the answer."},
        "default_answer": {**STR, "description": "What you will do if nobody answers. The plan uses it."},
    }
)

PLAN = _obj(
    {
        "requirement_points": {"type": "array", "items": REQUIREMENT_POINT},
        "tasks": {"type": "array", "items": TASK},
        "assumptions": ASSUMPTIONS,
        "open_questions": {"type": "array", "items": OPEN_QUESTION, "maxItems": 3},
    }
)

REPLAN = _obj(
    {
        "requirement_points": {"type": "array", "items": REQUIREMENT_POINT},
        "tasks": {"type": "array", "items": TASK},
        "assumptions": ASSUMPTIONS,
        "change_summary": STR,
    }
)

BUILDER = _obj(
    {
        "task_id": STR,
        "files_changed": STR_LIST,
        "files_outside_plan": {
            "type": "array",
            "items": _obj({"path": STR, "reason": STR}),
        },
        "tests_added": STR_LIST,
        "self_check": {"type": "string", "enum": ["yes", "no", "could not run"]},
        "assumptions": ASSUMPTIONS,
    }
)

FIXER = _obj(
    {
        "task_id": STR,
        "root_cause": STR,
        "fix": STR,
        "files_changed": STR_LIST,
        "test_changes": {"type": "array", "items": _obj({"path": STR, "reason": STR})},
        "environment_issue": {**STR, "description": "Empty unless the failure is not caused by the code."},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
    }
)

REVIEW_TASK = _obj(
    {
        "task_id": STR,
        "verdict": {"type": "string", "enum": ["approve", "changes_requested"]},
        "required_changes": {
            "type": "array",
            "items": _obj(
                {
                    "file": STR,
                    "change": STR,
                    "why": STR,
                    "severity": {"type": "string", "enum": ["blocking", "minor"]},
                }
            ),
        },
    }
)

REVIEW_FINAL = _obj(
    {
        "coverage": {
            "type": "array",
            "items": _obj(
                {
                    "id": STR,
                    "status": {"type": "string", "enum": ["met", "partly_met", "not_met"]},
                    "evidence": STR,
                }
            ),
        },
        "new_tasks": {"type": "array", "items": TASK},
    }
)

BY_ROLE: dict[str, dict[str, Any] | None] = {
    "scout": SCOUT,
    "planner": PLAN,
    "builder": BUILDER,
    "fixer": FIXER,
    "review_task": REVIEW_TASK,
    "review_final": REVIEW_FINAL,
    "replanner": REPLAN,
    "reporter": None,
}
