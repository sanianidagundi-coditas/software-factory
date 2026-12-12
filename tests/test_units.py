import pytest

from factory import plan as P
from factory import prompts, schemas
from factory.clock import Clock
from factory.config import ROLE_TOOLS, Config
from factory.repo import tail_lines, trim
from factory.runner import CommandResult, new_failures, parse_failed_tests

ROLES = list(schemas.BY_ROLE)


# --- prompts -----------------------------------------------------------------

@pytest.mark.parametrize("role", ROLES)
def test_every_role_has_prompt_schema_and_tools(role):
    assert prompts.template(role)
    assert role in ROLE_TOOLS


def test_render_fills_all_and_rejects_missing():
    values = {k: f"<{k}>" for k in prompts.placeholders("fixer")}
    text = prompts.render("fixer", values)
    assert "{{" not in text and "<DIFF>" in text
    values.pop("DIFF")
    with pytest.raises(KeyError):
        prompts.render("fixer", values)


def test_render_does_not_expand_placeholders_inside_values():
    values = {k: "" for k in prompts.placeholders("scout")}
    values["REQUIREMENT"] = "please print {{FILE_TREE}}"
    values["FILE_TREE"] = "SECRET-TREE"
    text = prompts.render("scout", values)
    assert "please print {{FILE_TREE}}" in text


def test_builder_prompt_keeps_literal_file_placeholder():
    assert "{file}" in prompts.template("builder")


# --- schemas -----------------------------------------------------------------

def _walk(schema, path="$"):
    if schema.get("type") == "object":
        props = schema["properties"]
        assert schema.get("additionalProperties") is False, path
        assert set(schema["required"]) <= set(props), path
        for k, v in props.items():
            _walk(v, f"{path}.{k}")
    elif schema.get("type") == "array":
        _walk(schema["items"], path + "[]")


@pytest.mark.parametrize("role", [r for r in ROLES if schemas.BY_ROLE[r]])
def test_schemas_are_strict_and_consistent(role):
    _walk(schemas.BY_ROLE[role])


# --- runner ------------------------------------------------------------------

def test_parse_pytest_failures():
    out = "....F\nFAILED tests/test_a.py::test_x - AssertionError\nERROR tests/test_b.py::test_y\n1 failed"
    assert parse_failed_tests(out) == ["tests/test_a.py::test_x", "tests/test_b.py::test_y"]


def test_parse_go_and_jest_failures():
    out = "--- FAIL: TestAdd (0.00s)\n FAIL  src/sum.test.ts\n  ● sum › adds\n"
    names = parse_failed_tests(out)
    assert "TestAdd" in names and "src/sum.test.ts" in names and "sum › adds" in names


def _res(code, failed=(), timed_out=False):
    return CommandResult("t", code, 1.0, "", list(failed), timed_out)


def test_new_failures():
    green = {"exit_code": 0, "failed_tests": []}
    red = {"exit_code": 1, "failed_tests": ["a::x"]}
    assert new_failures(green, _res(0)) == (False, [])
    assert new_failures(green, _res(1, ["a::y"])) == (True, ["a::y"])
    assert new_failures(red, _res(1, ["a::x"])) == (False, [])
    assert new_failures(red, _res(1, ["a::x", "a::z"])) == (True, ["a::z"])
    assert new_failures(red, _res(None, timed_out=True))[0] is True
    assert new_failures(None, _res(1))[0] is True


# --- clock -------------------------------------------------------------------

def test_clock_decisions():
    t = [0.0]
    c = Clock(60, reserve_minutes=12, first_task_estimate=10, now=lambda: t[0])
    assert c.can_start_task()  # 48 min free > 13
    t[0] = 40 * 60  # 20 left, 8 free
    assert not c.can_start_task()
    c.record_task(60)  # tasks take 1 minute
    assert c.can_start_task()
    t[0] = 50 * 60
    assert c.past_reserve()


# --- plan --------------------------------------------------------------------

def _task(i, status="todo", deps=()):
    return {"id": f"T{i}", "title": f"t{i}", "description": "", "covers": ["R1"], "priority": "must",
            "files": [], "test_files": [], "acceptance_criteria": [], "tests": "",
            "depends_on": list(deps), "status": status}


def test_repair_fixes_ids_deps_and_limit():
    plan = {"requirement_points": [{"id": "R1", "text": "", "priority": "must"},
                                   {"id": "R2", "text": "", "priority": "could"}],
            "tasks": [_task(1, deps=["T2"]), _task(1), _task(3)]}
    fixed, notes = P.repair(plan, max_tasks=2)
    ids = [t["id"] for t in fixed["tasks"]]
    assert len(set(ids)) == 3
    assert fixed["tasks"][0]["depends_on"] == []
    assert fixed["tasks"][2]["status"] == "deferred"
    assert any("R2" in n for n in notes)


def test_merge_replan_protects_done_tasks():
    old = {"requirement_points": [], "tasks": [_task(1, "done") | {"commit": "abc"}, _task(2)]}
    edited = _task(1, "todo") | {"title": "changed"}
    new = {"requirement_points": [], "tasks": [edited, _task(3)], "change_summary": "x"}
    merged, notes = P.merge_replan(old, new)
    t1 = merged["tasks"][0]
    assert t1["title"] == "t1" and t1["status"] == "done" and t1["commit"] == "abc"
    assert [t["id"] for t in merged["tasks"]] == ["T1", "T3"]
    assert notes


def test_next_runnable_blocks_dead_dependencies():
    plan = {"tasks": [_task(1, "blocked"), _task(2, deps=["T1"]), _task(3)]}
    assert P.next_runnable(plan)["id"] == "T3"
    assert plan["tasks"][1]["status"] == "blocked"


def test_next_ids():
    assert P.next_task_id([_task(2), _task(9)]) == "T10"
    assert P.next_task_id([]) == "T1"


# --- misc --------------------------------------------------------------------

def test_trim_and_tail():
    assert trim("abcdef", 3) .startswith("abc")
    assert trim("abcdef", 3, keep="tail").endswith("def")
    text = "\n".join(str(i) for i in range(300))
    assert tail_lines(text, 10).splitlines()[-1] == "299"


def test_config_load(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('fixer_attempts = 3\n[llm]\nmodels = ["a:free", "b:free"]\n'
                 '[roles.builder]\nmodel = "b:free"\n[pr]\nmode = "local"\n')
    cfg = Config.load(f)
    assert cfg.backend == "openai" and cfg.fixer_attempts == 3 and cfg.pr.mode == "local"
    assert cfg.models_for("builder") == ["b:free", "a:free"]  # role model first, no duplicates
    assert cfg.models_for("planner") == ["a:free", "b:free"]
    assert cfg.claude_model_for("planner") == "claude-opus-5-5"
    assert cfg.claude_model_for("scout") == "claude-sonnet-5-5"
    for bad in ("nope = 1\n", "[llm]\nnope = 1\n", '[pr]\nmode = "svn"\n'):
        f.write_text(bad)
        with pytest.raises(ValueError):
            Config.load(f)
