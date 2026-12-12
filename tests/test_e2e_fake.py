"""End-to-end dry run: real git, real pytest runs, canned agent answers (no API calls).

Scenario on a tiny Python repo:
- a change request is waiting at start -> replanner adds T4
- T1 builds and is approved
- T2 gets a blocking review comment -> one review round -> commit amended
- T3's builder writes a wrong test -> fixer can't fix it -> blocked and its files reset
- T4 builds and is approved
- final review, reporter -> FACTORY.md and factory-logs/ committed
"""

import json
import subprocess
import sys
from pathlib import Path

from factory.__main__ import main

PY = f'"{sys.executable}"'

CALC_V0 = "def add(a, b):\n    return a + b\n"
CALC_V1 = CALC_V0 + "\n\ndef subtract(a, b):\n    return a - b\n"
CALC_V2 = CALC_V1 + "\n\ndef multiply(a, b):\n    return a * b\n"
CALC_V2_DOC = CALC_V2 + '\n\n"""Small calculator."""\n'
CALC_V3_BROKEN = CALC_V2_DOC + "\n\ndef divide(a, b):\n    return a / b\n"
CALC_V4 = CALC_V2_DOC + "\n\ndef power(a, b):\n    return a ** b\n"


def make_test(name, call, expected):
    return f"from calc import *\n\n\ndef test_{name}():\n    assert {call} == {expected}\n"


def task(i, title, test, deps=()):
    return {
        "id": f"T{i}", "title": title, "description": title, "covers": ["R1"], "priority": "must",
        "files": [{"path": "calc.py", "kind": "existing"}, {"path": test, "kind": "new"}],
        "test_files": [test], "acceptance_criteria": [title], "tests": test,
        "depends_on": list(deps), "status": "todo",
    }


def builder(tid, files):
    return {"_write": files, "task_id": tid, "files_changed": list(files), "files_outside_plan": [],
            "tests_added": [], "self_check": "yes", "assumptions": [f"{tid} assumption"]}


def approve(tid):
    return {"task_id": tid, "verdict": "approve", "required_changes": []}


def write(d: Path, name: str, data):
    (d / name).write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout


def make_repo(tmp: Path) -> Path:
    repo = tmp / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "calc.py").write_text(CALC_V0)
    (repo / "tests" / "test_add.py").write_text(make_test("add", "add(1, 2)", 3))
    (repo / "conftest.py").write_text("import sys, os\nsys.path.insert(0, os.path.dirname(__file__))\n")
    (repo / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "factory@example.com")
    git(repo, "config", "user.name", "factory")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    return repo


def make_responses(tmp: Path) -> Path:
    r = tmp / "responses"
    r.mkdir()
    write(r, "scout.json", {
        "languages": ["Python"], "frameworks": [], "package_manager": "pip",
        "commands": {"install": "", "build": "", "lint": "",
                     "test_all": f"{PY} -m pytest -q -p no:cacheprovider",
                     "test_one": f"{PY} -m pytest -q -p no:cacheprovider {{file}}"},
        "commands_confidence": {k: "verified" for k in ("install", "build", "lint", "test_all", "test_one")},
        "structure": {"source_dirs": ["."], "test_dirs": ["tests"], "entry_points": []},
        "conventions": ["tests in tests/test_*.py"], "test_style": "pytest", "relevant_files": ["calc.py"],
        "env_notes": [], "assumptions": ["scout assumption"],
    })
    points = [{"id": "R1", "text": "calculator ops", "priority": "must"}]
    t1 = task(1, "subtract", "tests/test_subtract.py")
    t2 = task(2, "multiply", "tests/test_multiply.py", ["T1"])
    t3 = task(3, "divide", "tests/test_divide.py")
    t4 = task(4, "power", "tests/test_power.py")
    write(r, "planner.json", {"requirement_points": points, "tasks": [t1, t2, t3], "assumptions": []})
    write(r, "replanner.json", {"requirement_points": points + [{"id": "R2", "text": "power", "priority": "must"}],
                                "tasks": [t1, t2, t3, t4], "assumptions": [], "change_summary": "Added T4 power."})
    write(r, "builder.1.json", builder("T1", {"calc.py": CALC_V1,
                                              "tests/test_subtract.py": make_test("subtract", "subtract(5, 3)", 2)}))
    write(r, "builder.2.json", builder("T2", {"calc.py": CALC_V2,
                                              "tests/test_multiply.py": make_test("multiply", "multiply(2, 3)", 6)}))
    write(r, "builder.3.json", builder("T2", {"calc.py": CALC_V2_DOC}))  # review round
    write(r, "builder.4.json", builder("T3", {"calc.py": CALC_V3_BROKEN,
                                              "tests/test_divide.py": make_test("divide", "divide(6, 3)", 99)}))
    write(r, "builder.5.json", builder("T4", {"calc.py": CALC_V4,
                                              "tests/test_power.py": make_test("power", "power(2, 3)", 8)}))
    write(r, "fixer.json", {"task_id": "T3", "root_cause": "unknown", "fix": "none", "files_changed": [],
                            "test_changes": [], "environment_issue": "", "confidence": "low"})
    write(r, "review_task.1.json", approve("T1"))
    write(r, "review_task.2.json", {"task_id": "T2", "verdict": "changes_requested", "required_changes": [
        {"file": "calc.py", "change": "add module docstring", "why": "standards", "severity": "blocking"},
        {"file": "calc.py", "change": "nicer names", "why": "taste", "severity": "minor"}]})
    write(r, "review_task.3.json", approve("T4"))
    write(r, "review_final.json", {"coverage": [{"id": "R1", "status": "partly_met", "evidence": "divide blocked"}],
                                   "new_tasks": []})
    write(r, "reporter.md", "# Report\n\nAll claims verified.\n")
    return r


def test_full_run_with_fake_agents(tmp_path):
    repo = make_repo(tmp_path)
    responses = make_responses(tmp_path)
    req = tmp_path / "req.md"
    req.write_text("Add subtract, multiply and divide to calc.py")
    cr = tmp_path / "cr.md"
    cr.write_text("Also add power.")

    rc = main(["--repo", str(repo), "--requirement", str(req), "--change-request-file", str(cr),
               "--minutes", "60", "--fake-agents", str(responses)])
    assert rc == 0

    plan = json.loads((repo / ".factory" / "plan.json").read_text())
    status = {t["id"]: t["status"] for t in plan["tasks"]}
    assert status == {"T1": "done", "T2": "done", "T3": "blocked", "T4": "done"}, plan
    assert "fix attempts" in next(t for t in plan["tasks"] if t["id"] == "T3")["blocked_reason"]
    assert plan["change_summaries"] == ["Added T4 power."]

    # Blocked T3 left nothing behind; T4's code is there.
    calc = (repo / "calc.py").read_text()
    assert "divide" not in calc and "power" in calc and "Small calculator" in calc
    assert not (repo / "tests" / "test_divide.py").exists()

    # Local PR flow: every finished task is a --no-ff merge into main; no feature branches left.
    assert git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"
    merges = git(repo, "log", "--merges", "--format=%s", "main").splitlines()
    assert merges == ["Merge branch 'docs/factory-report'", "Merge branch 'feat/t4-power'",
                      "Merge branch 'feat/t2-multiply'", "Merge branch 'feat/t1-subtract'"]
    all_commits = git(repo, "log", "--no-merges", "--format=%s", "main").splitlines()
    commits = [c for c in all_commits if not c.startswith("chore(factory)")]
    assert commits[:5] == ["docs: add FACTORY.md, the software factory run report", "feat(T4): power",
                           "fix(T2): address review feedback", "feat(T2): multiply", "feat(T1): subtract"]
    assert "chore(factory): final logs" in all_commits and "chore(factory): logs up to T1" in all_commits

    # Only the factory commits: every commit made during the run carries its own git identity.
    root = git(repo, "rev-list", "--max-parents=0", "main").strip()
    people = git(repo, "log", "--format=%an <%ae>%n%cn <%ce>", f"{root}..main").split("\n")
    assert set(people) - {""} == {"Software Factory Bot <software-factory-bot@users.noreply.github.com>"}

    # The trail is committed: run log, plan and one transcript per agent call.
    logs = repo / "factory-logs"
    assert (logs / "run.log").exists() and (logs / "plan.json").exists()
    transcripts = sorted(p.name for p in (logs / "agents").glob("*.md"))
    assert transcripts[0] == "001-scout.md" and any(n.endswith("-reporter.md") for n in transcripts)
    assert "## Prompt" in (logs / "agents" / "001-scout.md").read_text(encoding="utf-8")
    assert "factory-logs/run.log" in git(repo, "ls-files")
    assert git(repo, "branch", "--format=%(refname:short)").split() == ["main"]
    assert git(repo, "status", "--porcelain") == ""  # .factory/ is excluded, tree clean

    # Each PR description is saved, with acceptance criteria, checks and the AI review.
    pr_t2 = (repo / ".factory" / "prs" / "feat_t2-multiply.md").read_text()
    assert "## Acceptance criteria" in pr_t2 and "PASS" in pr_t2
    assert "changes_requested" in pr_t2 and "follow-up commit" in pr_t2
    t1 = next(t for t in plan["tasks"] if t["id"] == "T1")
    assert t1["pr"].endswith("feat_t1-subtract.md") and len(t1["commit"]) == 40

    assert (repo / "FACTORY.md").read_text().startswith("# Report")
    assert (repo / ".factory" / "REPORT.fallback.md").exists()
    assumptions = json.loads((repo / ".factory" / "assumptions.json").read_text())
    assert {"source": "scout", "assumption": "scout assumption"} in assumptions
    timeline = json.loads((repo / ".factory" / "timeline.json").read_text())
    assert any("T3 blocked" in e["event"] for e in timeline)
    baseline = json.loads((repo / ".factory" / "baseline.json").read_text())
    assert baseline["test_all"]["exit_code"] == 0


def test_full_run_reports_to_floor(tmp_path, monkeypatch):
    from tests.test_floor import Recorder

    rec = Recorder()
    monkeypatch.setenv("FACTORY_TOKEN", "ft_e2e")
    try:
        repo = make_repo(tmp_path)
        responses = make_responses(tmp_path)
        req = tmp_path / "req.md"
        req.write_text("Add subtract, multiply and divide to calc.py")
        cr = tmp_path / "cr.md"
        cr.write_text("Also add power.")
        assert main(["--repo", str(repo), "--requirement", str(req), "--change-request-file", str(cr),
                     "--minutes", "60", "--fake-agents", str(responses), "--floor-url", rec.url]) == 0
    finally:
        rec.close()

    types = rec.types()
    assert types[0] == "pipeline" and types[-1] == "done" and types.count("done") == 1
    done = rec.events[-1]
    assert done["message"].startswith("3/4 tasks merged, 1 blocked · tests 4 passed / 0 failed"), done
    assert done["progress"] == {"done": 3, "total": 4} and done["tests"] == {"passed": 4, "failed": 0}
    # One artifact per merged task PR (local flow: no URL links).
    assert [e["message"] for e in rec.events if e["type"] == "artifact"] == [
        "T1 merged: subtract", "T2 merged: multiply", "T4 merged: power"]
    stages_seen = [e["stage"] for e in rec.events]
    assert set(stages_seen) <= set(rec.events[0]["stages"])


def test_fake_run_never_reports_without_explicit_floor_url(tmp_path, monkeypatch):
    from tests.test_floor import Recorder

    rec = Recorder()
    monkeypatch.setenv("FACTORY_FLOOR_URL", rec.url)
    monkeypatch.setenv("FACTORY_TOKEN", "ft_e2e")
    try:
        repo = make_repo(tmp_path)
        req = tmp_path / "req.md"
        req.write_text("x")
        assert main(["--repo", str(repo), "--requirement", str(req),
                     "--fake-agents", str(make_responses(tmp_path))]) == 0
    finally:
        rec.close()
    assert rec.events == []  # a dry run must never set our finish time


def test_dirty_repo_still_writes_report(tmp_path):
    repo = make_repo(tmp_path)
    responses = make_responses(tmp_path)
    (repo / "calc.py").write_text("dirty")
    req = tmp_path / "req.md"
    req.write_text("x")
    assert main(["--repo", str(repo), "--requirement", str(req), "--fake-agents", str(responses)]) == 0
    log = (repo / ".factory" / "run.log").read_text()
    assert "not clean" in log
    assert (repo / "calc.py").read_text() == "dirty"  # user's work untouched
