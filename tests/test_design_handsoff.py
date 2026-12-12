"""Hands-off runs (no human input) and the design stage (one contract for backend and frontend)."""

import json

import factory.pipeline as pipeline_mod
from factory import plan as P
from factory.__main__ import main
from factory.config import Config
from factory.floor import STAGES
from factory.human import Human
from tests.test_e2e_fake import make_repo, make_responses

DESIGN = {
    "summary": "Notes get tags; the list can be filtered by one tag.",
    "api": [{"method": "GET", "path": "/api/notes", "request": "query tag?: string",
             "response": "200 [{id, title, tags: string[]}]", "errors": "", "status": "changed"},
            {"method": "POST", "path": "/api/notes", "request": "{title: string, tags?: string}",
             "response": "201 {id, title, tags}", "errors": "400 empty title | bad tags", "status": "changed"}],
    "data_model": [{"entity": "Note", "change": "tags: string[], lower-cased, unique, default []"}],
    "ui": [{"name": "TagFilter", "file": "apps/web/src/App.jsx", "behaviour": "click a tag to filter",
            "states": "empty list shows 'No notes'", "calls": ["GET /api/notes"]}],
    "test_strategy": ["apps/api/src/app.test.js: tag normalisation and ?tag filter"],
}


def test_repair_fills_a_missing_design_and_keeps_a_given_one():
    plan, notes = P.repair({"requirement_points": [], "tasks": []})
    assert plan["design"] == {"summary": "", "api": [], "data_model": [], "ui": [], "test_strategy": []}
    assert any("no design" in n for n in notes)
    plan, notes = P.repair({"requirement_points": [], "tasks": [], "design": {"summary": "x", "api": None}})
    assert plan["design"]["summary"] == "x" and plan["design"]["api"] == []
    plan, _ = P.repair({"requirement_points": [], "tasks": [], "design": DESIGN})
    assert plan["design"] == DESIGN


def test_design_markdown_and_replan_keeps_the_design():
    md = P.design_md({"design": DESIGN})
    assert "## API contract" in md and "| POST | /api/notes |" in md
    assert "400 empty title \\| bad tags" in md  # a pipe inside a cell must not break the table
    assert "**TagFilter** (`apps/web/src/App.jsx`)" in md and "Calls: GET /api/notes." in md
    assert P.design_md({}) == "(no design: follow the task description)"

    old = {"requirement_points": [], "design": DESIGN, "tasks": []}
    merged, notes = P.merge_replan(old, {"requirement_points": [], "tasks": [], "design": {}})
    assert merged["design"] == DESIGN and any("kept the previous" in n for n in notes)
    newer = {**DESIGN, "summary": "changed"}
    merged, _ = P.merge_replan(old, {"requirement_points": [], "tasks": [], "design": newer})
    assert merged["design"]["summary"] == "changed"
    assert '"design"' in P.with_status(merged)


def test_hands_off_in_config(tmp_path):
    f = tmp_path / "f.toml"
    f.write_text("hands_off = true\n")
    cfg = Config.load(f)
    assert cfg.hands_off and not cfg.ask_human


def test_hands_off_run_never_asks_and_follows_the_design(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    responses = make_responses(tmp_path)
    plan = json.loads((responses / "planner.json").read_text())
    plan["design"] = DESIGN
    plan["open_questions"] = [{"question": "Tags case sensitive?", "why": "filter results",
                               "default_answer": "no, lower-case them"}]
    (responses / "planner.json").write_text(json.dumps(plan))

    def never(_t):
        raise AssertionError("a hands-off run must not wait for a human")

    real = pipeline_mod.Human
    monkeypatch.setattr(pipeline_mod, "Human", lambda floor, state, **kw: real(
        floor, state, **{**kw, "read_line": never}))
    req = tmp_path / "req.md"
    req.write_text("Add subtract, multiply and divide to calc.py")

    assert main(["--repo", str(repo), "--requirement", str(req), "--minutes", "60",
                 "--fake-agents", str(responses), "--hands-off"]) == 0

    decisions = json.loads((repo / "factory-logs" / "decisions.json").read_text())
    assert decisions == [{**decisions[0], "answer": "no, lower-case them", "decided_by": "factory default"}]
    design = (repo / "factory-logs" / "design.md").read_text(encoding="utf-8")
    assert "| GET | /api/notes |" in design
    agents = repo / ".factory" / "agents"
    for role in ("builder", "review_task"):
        calls = sorted(agents.glob(f"*-{role}.md"))
        assert calls and all("DESIGN (" in c.read_text(encoding="utf-8")
                             and "/api/notes" in c.read_text(encoding="utf-8") for c in calls), role
    log = (repo / ".factory" / "run.log").read_text(encoding="utf-8")
    assert "stage design: Design: 2 endpoints, 1 data changes, 1 UI parts" in log
    assert STAGES.index("plan") < STAGES.index("design") < STAGES.index("build")


def test_without_hands_off_the_human_is_still_asked(tmp_path):
    from factory.floor import Floor
    from factory.state import State

    state = State(tmp_path)
    asked = []
    h = Human(Floor(log=state.log), state, read_line=lambda t: asked.append(t) or "")
    h.ask("Q?", "d")
    assert asked == [300]
