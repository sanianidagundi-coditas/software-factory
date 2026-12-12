"""Asking a human when the spec is unclear: answer, timeout, and re-planning with the answer."""

import json

import factory.pipeline as pipeline_mod
from factory.floor import Floor
from factory.human import Human
from factory.__main__ import main
from factory.state import State
from tests.test_e2e_fake import make_repo, make_responses


def test_answer_counts_as_intervention_and_is_recorded(tmp_path):
    state = State(tmp_path)
    floor = Floor(log=state.log)
    h = Human(floor, state, read_line=lambda t: "  only integers ")
    assert h.ask("Floats too?", "yes, floats", "changes validation") == ("only integers", True)
    assert floor._snap["human_interventions"] == 1 and floor._snap["status"] == "working"
    d = json.loads((tmp_path / ".factory" / "decisions.json").read_text())
    assert d[0]["decided_by"] == "human" and d[0]["answer"] == "only integers"


def test_timeout_or_enter_keeps_the_default(tmp_path):
    state = State(tmp_path)
    floor = Floor(log=state.log)
    for reply in (None, ""):
        h = Human(floor, state, read_line=lambda t, r=reply: r)
        assert h.ask("Q?", "the default") == ("the default", False)
    assert floor._snap["human_interventions"] == 0
    assert [d["decided_by"] for d in state.decisions] == ["factory default", "factory default"]


def test_human_answer_triggers_a_second_plan(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    responses = make_responses(tmp_path)
    plan = json.loads((responses / "planner.json").read_text())
    plan["open_questions"] = [{"question": "Should divide by zero raise?", "why": "error behaviour",
                               "default_answer": "raise ZeroDivisionError"}]
    (responses / "planner.json").write_text(json.dumps(plan))
    real = pipeline_mod.Human
    monkeypatch.setattr(pipeline_mod, "Human",
                        lambda floor, state, **kw: real(floor, state, read_line=lambda t: "return None"))
    req = tmp_path / "req.md"
    req.write_text("Add subtract, multiply and divide to calc.py")

    assert main(["--repo", str(repo), "--requirement", str(req), "--minutes", "60",
                 "--fake-agents", str(responses)]) == 0

    clarified = (repo / ".factory" / "requirement_clarified.md").read_text()
    assert "A: return None" in clarified
    planner_calls = sorted((repo / ".factory" / "agents").glob("*-planner.md"))
    assert len(planner_calls) == 2
    assert "Clarifications from the product owner" in planner_calls[1].read_text(encoding="utf-8")
    decisions = json.loads((repo / "factory-logs" / "decisions.json").read_text())
    assert decisions[0]["decided_by"] == "human"
