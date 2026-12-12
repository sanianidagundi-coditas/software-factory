"""Clone from a remote, work, push main: the hand-in path. A bare repo stands in for GitHub."""

import json

from factory import repo as R
from factory.__main__ import main
from tests.test_e2e_fake import git, make_repo, make_responses

BOT = "Software Factory Bot <software-factory-bot@users.noreply.github.com>"


def test_clone_run_and_push_to_main(tmp_path):
    seed = make_repo(tmp_path)
    origin = tmp_path / "origin.git"
    git(tmp_path, "clone", "-q", "--bare", str(seed), str(origin))
    responses = make_responses(tmp_path)
    req = tmp_path / "req.md"
    req.write_text("Add subtract, multiply and divide to calc.py")
    work = tmp_path / "work" / "app"

    rc = main(["--repo-url", str(origin), "--repo", str(work), "--requirement", str(req),
               "--minutes", "60", "--fake-agents", str(responses)])
    assert rc == 0

    run = json.loads((work / ".factory" / "run.json").read_text())
    assert run["delivery"] == "push"
    # Everything reached origin's main, made only by the factory.
    assert git(origin, "rev-parse", "main") == git(work, "rev-parse", "main")
    files = git(origin, "ls-tree", "-r", "--name-only", "main").split()
    assert "FACTORY.md" in files and "factory-logs/run.log" in files
    root = git(origin, "rev-list", "--max-parents=0", "main").strip()
    people = set(git(origin, "log", "--format=%an <%ae>%n%cn <%ce>", f"{root}..main").split("\n")) - {""}
    assert people == {BOT}


def test_authed_url_only_touches_plain_https():
    assert R.authed_url("https://github.com/o/r.git", "t0k") == "https://x-access-token:t0k@github.com/o/r.git"
    assert R.authed_url("git@github.com:o/r.git", "t0k") == "git@github.com:o/r.git"
    assert R.authed_url("https://u:p@github.com/o/r", "t0k") == "https://u:p@github.com/o/r"
    assert R.authed_url("https://github.com/o/r", "") == "https://github.com/o/r"
