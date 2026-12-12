"""Open-model agent loop (scripted fake model), repo tools, and the GitHub PR flow (fake gh)."""

import copy
import json
import subprocess
from types import SimpleNamespace

import pytest

from factory import schemas
from factory.config import PRConfig
from factory.open_agent import AgentFailed, LLMSettings, OpenAgent, extract_json
from factory.tools import ToolError, Toolbox
from factory.vcs import GitHubFlow, LocalFlow, branch_name


# --- tools -------------------------------------------------------------------

@pytest.fixture
def box(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("def f():\n    return 1\n")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("secret")
    return Toolbox(tmp_path, command_timeout_s=30)


def test_tools_read_list_search(box):
    assert "1\tdef f():" in box.call("read_file", {"path": "src/a.py"})
    assert box.call("list_files", {"pattern": "**/*.py"}) == "src/a.py"
    assert box.call("search", {"pattern": r"return \d"}) == "src/a.py:2: return 1"


def test_tools_write_and_edit(box):
    box.call("write_file", {"path": "src/b.py", "content": "x = 1\ny = 2\n"})
    box.call("edit_file", {"path": "src/b.py", "old_text": "y = 2", "new_text": "y = 3"})
    assert (box.repo / "src" / "b.py").read_text() == "x = 1\ny = 3\n"
    with pytest.raises(ToolError, match="not found"):
        box.call("edit_file", {"path": "src/b.py", "old_text": "zzz", "new_text": ""})
    box.call("write_file", {"path": "src/c.py", "content": "a\na\n"})
    with pytest.raises(ToolError, match="2 times"):
        box.call("edit_file", {"path": "src/c.py", "old_text": "a", "new_text": "b"})


@pytest.mark.parametrize("path", ["../outside.txt", ".git/config", ".factory/plan.json", "C:/Windows/x"])
def test_tools_stay_inside_repo(box, path):
    with pytest.raises(ToolError):
        box.call("read_file", {"path": path}) if "outside" not in path else box.call(
            "write_file", {"path": path, "content": "x"})


@pytest.mark.parametrize("cmd", ["git commit -m x", "git push", "git reset --hard", "rm -rf src",
                                 "npm run dev", "sudo ls"])
def test_tools_refuse_dangerous_commands(box, cmd):
    with pytest.raises(ToolError, match="refused"):
        box.call("run_command", {"command": cmd})


def test_tools_run_command(box):
    out = box.call("run_command", {"command": "python -c \"print(6*7)\""})
    assert out.startswith("[exit code 0]") and "42" in out


# --- agent loop ----------------------------------------------------------------

class FakeModel:
    """Plays back scripted assistant messages; records every request."""

    def __init__(self, script, fail_first=None):
        self.script = list(script)
        self.requests = []
        self.fail_first = list(fail_first or [])
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **kw):
        self.requests.append(copy.deepcopy(kw))  # the loop keeps mutating its message list
        if self.fail_first:
            raise self.fail_first.pop(0)
        msg = self.script.pop(0)
        usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=usage)


def call(name, args, i=0):
    return {"id": f"c{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


REVIEW_OK = {"task_id": "T1", "verdict": "approve", "required_changes": []}


def agent(tmp_path, model):
    s = LLMSettings(base_url="http://localhost:1/v1", models=["m1", "m2"], max_retries_per_model=2)
    return OpenAgent(model, s, Toolbox(tmp_path), log=lambda *_: None)


def test_loop_uses_tools_then_submits(tmp_path):
    (tmp_path / "a.txt").write_text("hello")
    model = FakeModel([
        {"role": "assistant", "content": "", "tool_calls": [call("read_file", {"path": "a.txt"})]},
        {"role": "assistant", "content": "", "tool_calls": [call("submit_result", REVIEW_OK, 1)]},
    ])
    out = agent(tmp_path, model).run("review_task", "rules", "task", schemas.REVIEW_TASK, ["m1"], 10)
    assert out.result == REVIEW_OK and out.turns == 2 and out.prompt_tokens == 20
    tool_msg = model.requests[1]["messages"][-1]
    assert tool_msg["role"] == "tool" and "hello" in tool_msg["content"]
    names = [t["function"]["name"] for t in model.requests[0]["tools"]]
    assert "submit_result" in names and "write_file" not in names  # reviewer is read-only


def test_loop_rejects_invalid_result_then_accepts_fix(tmp_path):
    bad = {"task_id": "T1", "verdict": "maybe", "required_changes": []}
    model = FakeModel([
        {"role": "assistant", "tool_calls": [call("submit_result", bad)]},
        {"role": "assistant", "tool_calls": [call("submit_result", {"result": REVIEW_OK}, 1)]},  # wrapped
    ])
    out = agent(tmp_path, model).run("review_task", "r", "p", schemas.REVIEW_TASK, ["m1"], 10)
    assert out.result == REVIEW_OK
    assert "rejected" in model.requests[1]["messages"][-1]["content"]


def test_loop_accepts_plain_json_and_nudges(tmp_path):
    model = FakeModel([
        {"role": "assistant", "content": "I will now review the code."},
        {"role": "assistant", "content": "```json\n" + json.dumps(REVIEW_OK) + "\n```"},
    ])
    out = agent(tmp_path, model).run("review_task", "r", "p", schemas.REVIEW_TASK, ["m1"], 10)
    assert out.result == REVIEW_OK
    assert "submit_result" in model.requests[1]["messages"][-1]["content"]


def test_loop_text_answer_for_reporter(tmp_path):
    model = FakeModel([{"role": "assistant", "content": "# Report\nok"}])
    out = agent(tmp_path, model).run("reporter", "r", "p", None, ["m1"], 3)
    assert out.result == "# Report\nok"
    assert "tools" not in model.requests[0]


class HTTPErr(Exception):
    def __init__(self, status, text="error"):
        super().__init__(text)
        self.status_code = status
        self.response = SimpleNamespace(status_code=status, headers={"retry-after": "0"})


def test_loop_falls_back_to_next_model(tmp_path, monkeypatch):
    monkeypatch.setattr("factory.open_agent.time.sleep", lambda s: None)
    model = FakeModel([{"role": "assistant", "content": "# R"}],
                      fail_first=[HTTPErr(404, "No endpoints found that support tool use")])
    a = agent(tmp_path, model)
    out = a.run("reporter", "r", "p", None, ["m1", "m2"], 3)
    assert out.model == "m2" and "m1" in a.dead_models
    assert [r["model"] for r in model.requests] == ["m1", "m2"]


def test_loop_retries_rate_limits_then_moves_on(tmp_path, monkeypatch):
    monkeypatch.setattr("factory.open_agent.time.sleep", lambda s: None)
    model = FakeModel([{"role": "assistant", "content": "# R"}],
                      fail_first=[HTTPErr(429, "rate limit"), HTTPErr(429, "rate limit")])
    out = agent(tmp_path, model).run("reporter", "r", "p", None, ["m1", "m2"], 3)
    assert [r["model"] for r in model.requests] == ["m1", "m1", "m2"] and out.model == "m2"


def test_loop_stops_on_auth_error(tmp_path):
    model = FakeModel([], fail_first=[HTTPErr(401, "bad key")])
    with pytest.raises(AgentFailed, match="bad key"):
        agent(tmp_path, model).run("reporter", "r", "p", None, ["m1", "m2"], 3)


def test_extract_json():
    assert extract_json('text {"a": 1} more') == {"a": 1}
    assert extract_json("```json\n{\"b\": 2}\n```") == {"b": 2}
    assert extract_json("no json") is None


# --- PR flow -----------------------------------------------------------------

def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def remote_repo(tmp_path):
    """A clone whose 'origin' is a local bare repo, so push/pull really work."""
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(bare), str(work)], check=True, capture_output=True)
    git(work, "config", "user.email", "f@example.com")
    git(work, "config", "user.name", "f")
    (work / "a.txt").write_text("a\n")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "init")
    git(work, "push", "-q", "origin", "main")
    return work


def test_branch_name():
    assert branch_name("feat", "T12", "Add: Login & Logout!") == "feat/t12-add-login-logout"


def test_github_flow_opens_reviews_and_merges(remote_repo, tmp_path):
    calls = []

    def fake_gh(*args):
        calls.append(args)
        if args[:2] == ("pr", "create"):
            return "https://github.com/o/r/pull/7"
        if args[:2] == ("pr", "checks"):
            return json.dumps([{"name": "ci", "state": "SUCCESS", "bucket": "pass"}])
        if args[:2] == ("pr", "merge"):  # emulate GitHub's squash merge on the remote
            git(remote_repo, "checkout", "-q", "main")
            git(remote_repo, "merge", "-q", "--squash", "feat/t1-x")
            git(remote_repo, "commit", "-q", "-m", "feat(T1): x (#7)")
            git(remote_repo, "push", "-q", "origin", "main")
            git(remote_repo, "push", "-q", "origin", "--delete", "feat/t1-x")
            return ""
        if args[:2] == ("pr", "view"):
            return json.dumps({"mergeCommit": {"oid": git(remote_repo, "rev-parse", "origin/main")}})
        return ""

    flow = GitHubFlow(remote_repo, PRConfig(), tmp_path / "prs", log=lambda *_: None, gh=fake_gh)
    start = flow.start("feat/t1-x")
    (remote_repo / "b.txt").write_text("b\n")
    git(remote_repo, "add", "-A")
    git(remote_repo, "commit", "-q", "-m", "feat(T1): x")
    done = flow.deliver("feat/t1-x", "feat(T1): x", "body", "### AI code review: approve")

    assert done.pr_url == "https://github.com/o/r/pull/7"
    assert git(remote_repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert (remote_repo / "b.txt").exists() and done.merge_sha != start
    kinds = [a[:2] for a in calls]
    assert kinds == [("pr", "create"), ("pr", "comment"), ("pr", "checks"), ("pr", "merge"), ("pr", "view")]
    create = calls[0]
    assert create[create.index("--base") + 1] == "main" and "--squash" in calls[3]


def test_github_flow_closes_pr_when_ci_fails(remote_repo, tmp_path):
    calls = []

    def fake_gh(*args):
        calls.append(args)
        if args[:2] == ("pr", "create"):
            return "https://github.com/o/r/pull/8"
        if args[:2] == ("pr", "checks"):
            return json.dumps([{"name": "ci", "state": "FAILURE", "bucket": "fail"}])
        return ""

    flow = GitHubFlow(remote_repo, PRConfig(), tmp_path / "prs", log=lambda *_: None, gh=fake_gh)
    start = flow.start("feat/t2-y")
    (remote_repo / "c.txt").write_text("c\n")
    git(remote_repo, "add", "-A")
    git(remote_repo, "commit", "-q", "-m", "feat(T2): y")
    with pytest.raises(Exception, match="CI checks failed"):
        flow.deliver("feat/t2-y", "feat(T2): y", "body", "")
    assert ("pr", "close") in [a[:2] for a in calls]
    assert ("pr", "merge") not in [a[:2] for a in calls]
    flow.abandon("feat/t2-y", start)
    assert git(remote_repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert not (remote_repo / "c.txt").exists()


def test_local_flow_merges_no_ff(remote_repo, tmp_path):
    flow = LocalFlow(remote_repo, PRConfig(), tmp_path / "prs", log=lambda *_: None)
    flow.start("feat/t1-z")
    (remote_repo / "d.txt").write_text("d\n")
    git(remote_repo, "add", "-A")
    git(remote_repo, "commit", "-q", "-m", "feat(T1): z")
    done = flow.deliver("feat/t1-z", "feat(T1): z", "body", "review")
    assert git(remote_repo, "log", "-1", "--format=%s") == "Merge branch 'feat/t1-z'"
    assert done.pr_url.endswith("feat_t1-z.md")


def test_paid_openrouter_models_are_refused(tmp_path):
    model = FakeModel([{"role": "assistant", "content": "# R"}])
    s = LLMSettings(base_url="https://openrouter.ai/api/v1")
    a = OpenAgent(model, s, Toolbox(tmp_path), log=lambda *_: None)
    with pytest.raises(AgentFailed, match="paid"):
        a.run("reporter", "r", "p", None, ["anthropic/claude-opus-5-5"], 3)
    assert model.requests == []  # nothing was sent
    assert a.run("reporter", "r", "p", None, ["x/y:free"], 3).result == "# R"
