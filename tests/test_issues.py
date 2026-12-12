"""GitHub issues as new stories: a fake `gh` stands in for GitHub."""

import json

from factory import issues as I
from factory.__main__ import main
from tests.test_e2e_fake import git, make_repo, make_responses


class FakeGh:
    """Issue #1 is open from the start; #2 appears from the third `issue list` call on."""

    def __init__(self):
        self.list_calls = 0
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args: str) -> str:
        self.calls.append(args)
        if args[:2] == ("issue", "list"):
            self.list_calls += 1
            issues = [{"number": 1, "title": "Calculator basics", "body": "Keep add working.", "labels": []}]
            if self.list_calls >= 3:
                issues.append({"number": 2, "title": "Add power", "body": "Also add power.",
                               "labels": [{"name": "story"}]})
            return json.dumps(issues)
        return ""

    def actions(self, verb: str) -> list[tuple[str, ...]]:
        return [c for c in self.calls if c[:2] == ("issue", verb)]


def test_new_issue_mid_run_is_planned_built_and_closed(tmp_path, monkeypatch):
    fake = FakeGh()
    monkeypatch.setattr(I.IssueWatcher, "for_repo",
                        classmethod(lambda cls, repo, log=print: cls(repo, log, gh=fake)))
    repo = make_repo(tmp_path)
    responses = make_responses(tmp_path)
    req = tmp_path / "req.md"
    req.write_text("Add subtract, multiply and divide to calc.py")

    assert main(["--repo", str(repo), "--requirement", str(req), "--minutes", "60",
                 "--fake-agents", str(responses)]) == 0

    # The issue open at the start became part of the requirement.
    assert "GitHub issue #1: Calculator basics" in (repo / ".factory" / "requirement_with_issues.md").read_text()
    # The new issue went through the replanner and its task is tagged with it.
    plan = json.loads((repo / ".factory" / "plan.json").read_text())
    t4 = next(t for t in plan["tasks"] if t["id"] == "T4")
    assert t4["status"] == "done" and t4["issues"] == [2]
    assert "Refs #2" in git(repo, "log", "--format=%B", "main")
    # Comments on pick-up and merge; #2 closed once its task was merged. #1 (no own tasks) stays open.
    commented = [c[2] for c in fake.actions("comment")]
    assert commented.count("1") == 1 and commented.count("2") == 2
    assert [c[2] for c in fake.actions("close")] == ["2"]


def test_gh_failure_turns_issues_off_quietly():
    logs = []

    def broken(*args):
        raise RuntimeError("gh: not logged in")

    w = I.IssueWatcher(None, logs.append, gh=broken)
    assert w.new_issues() == [] and w.new_issues() == []
    assert len(logs) == 1 and "carrying on" in logs[0]


def test_change_request_text_is_trimmed_and_labelled():
    text = I.as_change_request([{"number": 7, "title": " T ", "body": "x" * 7000,
                                 "labels": [{"name": "bug"}]}])
    assert text.startswith("### GitHub issue #7: T\nLabels: bug") and "[trimmed]" in text
