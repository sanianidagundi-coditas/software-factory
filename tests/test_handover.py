"""PDF in, own GitHub repo, secret guard, report page: the hands-off hand-over path."""

import json

import pytest

from factory import repo as R
from factory import report_page as RP
from factory import secrets_guard as S
from factory.__main__ import main
from factory.requirement import find_repo_url, read_requirement
from tests.test_e2e_fake import git, make_repo, make_responses


# --- PDF ---------------------------------------------------------------------

def make_pdf(path, text: str, link: str = ""):
    """A one-page PDF with real text (and optionally a link annotation), written by hand."""
    stream = "BT /F1 12 Tf 72 720 Td (" + text.replace("(", "\\(").replace(")", "\\)") + ") Tj ET"
    annots = "/Annots [6 0 R]" if link else ""
    objs = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        f"/Resources << /Font << /F1 5 0 R >> >> {annots} >>",
        f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    if link:
        objs.append(f"<< /Type /Annot /Subtype /Link /Rect [72 700 300 730] /A << /S /URI /URI ({link}) >> >>")
    out = "%PDF-1.4\n"
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out.encode("latin-1")))
        out += f"{i} 0 obj\n{body}\nendobj\n"
    xref = len(out.encode("latin-1"))
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n"
    out += "".join(f"{o:010d} 00000 n \n" for o in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    path.write_bytes(out.encode("latin-1"))
    return path


def test_pdf_text_and_link_are_read(tmp_path):
    pdf = make_pdf(tmp_path / "brief.pdf", "Build a todo app. Repo: see link.",
                   link="https://github.com/acme/todo-starter")
    text = read_requirement(pdf)
    assert "Build a todo app" in text
    assert "https://github.com/acme/todo-starter" in text
    assert find_repo_url(text) == "https://github.com/acme/todo-starter.git"


def test_find_repo_url_skips_non_repo_links():
    assert find_repo_url("see https://github.com/orgs/x and https://github.com/o/r.git.") == \
        "https://github.com/o/r.git"
    assert find_repo_url("no link here") == ""


# --- secret guard -------------------------------------------------------------

def test_redact_hides_env_values_hosts_and_tokens():
    env = {"LLM_API_KEY": "abcd1234efgh", "LLM_BASE_URL": "https://models.secret-host.dev/v1",
           "HOME": "/home/me", "LLM_FREE_ENDPOINT": "1"}
    values = S.secret_values(env)
    text = ("key abcd1234efgh at https://models.secret-host.dev/v1 host models.secret-host.dev "
            "gh ghp_" + "a" * 36 + " home /home/me")
    out = S.redact(text, values)
    assert "abcd1234efgh" not in out and "secret-host" not in out and "ghp_" not in out
    assert "/home/me" in out  # not a secret


def test_guard_unstages_env_file_and_blocks_secret_lines(tmp_path, monkeypatch):
    monkeypatch.setenv("SOME_API_KEY", "s3cr3t-value-123")
    repo = make_repo(tmp_path)
    S.exclude_secret_files(repo)
    (repo / ".env").write_text("SOME_API_KEY=s3cr3t-value-123\n")
    (repo / "notes.md").write_text("hello\n")
    assert R.commit_all(repo, "add notes", log=lambda m: None)
    assert ".env" not in git(repo, "ls-files")  # excluded locally, never staged

    (repo / "config.py").write_text('KEY = "s3cr3t-value-123"\n')
    with pytest.raises(R.GitError, match="config.py"):
        R.commit_all(repo, "leak", log=lambda m: None)
    (repo / "config.py").write_text('TOKEN = "ghp_' + "b" * 36 + '"\n')
    with pytest.raises(R.GitError, match="GitHub token"):
        R.commit_all(repo, "leak", log=lambda m: None)
    assert "s3cr3t" not in git(repo, "log", "-p")


def test_guard_unstages_a_forced_secret_file(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "apps").mkdir()
    (repo / "apps" / "server.pem").write_text("not really a key\n")
    (repo / "apps" / ".env.example").write_text("KEY=\n")
    git(repo, "add", "-f", "apps/server.pem", "apps/.env.example")
    R.commit_staged(repo, "add files", log=lambda m: None)
    files = git(repo, "ls-files")
    assert "apps/.env.example" in files and "server.pem" not in files


def test_fake_run_never_commits_secret_values(tmp_path, monkeypatch):
    monkeypatch.setenv("TEAM_TOKEN", "tok-very-secret-42")
    repo = make_repo(tmp_path)
    responses = make_responses(tmp_path)
    req = tmp_path / "req.md"
    req.write_text("Add subtract (the team token is tok-very-secret-42, keep it private)")
    assert main(["--repo", str(repo), "--requirement", str(req), "--minutes", "60",
                 "--fake-agents", str(responses)]) == 0
    assert "tok-very-secret-42" in (repo / ".factory" / "requirement.md").read_text()  # local only
    assert "tok-very-secret-42" not in git(repo, "log", "-p", "--all")
    assert "[redacted]" in (repo / "factory-logs" / "requirement.md").read_text()
    page = (repo / "docs" / "report" / "index.html").read_text(encoding="utf-8")
    assert page.startswith("<!DOCTYPE html>") and "subtract" in page and "<script" not in page
    pr = (repo / ".factory" / "prs" / "feat_t2-multiply.md").read_text()
    assert "## Coding standards" in pr and "## Requirement points covered" in pr


# --- own repo -----------------------------------------------------------------

class FakeGh:
    def __init__(self, exists=False):
        self.calls = []
        self.exists = exists

    def __call__(self, *args):
        self.calls.append(args)
        if args[:2] == ("api", "user"):
            return "me\n"
        if args[:2] == ("repo", "view") and not self.exists:
            raise R.GitError("not found")
        return ""


def test_create_own_repo_moves_origin_and_pushes(tmp_path):
    seed = make_repo(tmp_path)
    upstream = tmp_path / "upstream.git"
    mine = tmp_path / "mine.git"
    git(tmp_path, "clone", "-q", "--bare", str(seed), str(upstream))
    git(tmp_path, "init", "-q", "--bare", str(mine))
    work = R.clone(str(upstream), tmp_path / "work")
    gh = FakeGh()
    url = R.create_own_repo(work, "todo", "private", gh=gh, url=str(mine), log=lambda m: None)
    assert url == str(mine)
    assert ("repo", "create", "me/todo", "--private") in gh.calls
    assert git(work, "remote", "get-url", "origin").strip() == str(mine)
    assert git(work, "remote", "get-url", "upstream").strip() == str(upstream)
    assert git(work, "config", "remote.origin.gh-resolved").strip() == "base"
    assert git(mine, "rev-parse", "main") == git(work, "rev-parse", "main")
    # Running it again changes nothing and creates nothing.
    gh2 = FakeGh(exists=True)
    R.create_own_repo(work, "todo", "private", gh=gh2, url=str(mine), log=lambda m: None)
    assert not any(c[:2] == ("repo", "create") for c in gh2.calls)


def test_github_slug():
    assert R.github_slug("https://github.com/o/r.git") == "o/r"
    assert R.github_slug("git@github.com:o/r.git") == "o/r"
    assert R.github_slug("/tmp/x.git") == ""


# --- report page -------------------------------------------------------------

def test_report_page_escapes_and_renders():
    plan = {"requirement_points": [{"id": "R1", "text": "x"}],
            "tasks": [{"id": "T1", "title": "<b>evil</b>", "status": "done", "covers": ["R1"],
                       "pr": "https://github.com/o/r/pull/1", "issues": [3]},
                      {"id": "T2", "title": "y", "status": "blocked", "blocked_reason": "tests"}]}
    html = RP.render(title="app", report_md="# Report\n\n| a | b |\n|---|---|\n| 1 | **2** |\n\n```\ncode <x>\n```",
                     plan=plan, coverage=[{"id": "R1", "status": "met", "evidence": "ok"}], tests="4 passed / 0 failed",
                     baseline="test_all=pass", timeline=[{"time": "2026-12-12T10:00:00Z", "event": "start"}],
                     decisions=[], repo_url="https://github.com/o/r", screenshots=[], generated="now")
    assert "<b>evil</b>" not in html and "&lt;b&gt;evil&lt;/b&gt;" in html
    assert "<table>" in html and "<strong>2</strong>" in html and "code &lt;x&gt;" in html
    assert 'href="https://github.com/o/r/pull/1"' in html and "#3" in html
    assert "1 / 2" in html


def test_pages_url_and_enable():
    assert RP.pages_url("Me/todo") == "https://me.github.io/todo/report/"
    calls = []

    def gh(*args):
        calls.append(args)
        if args[2] == "POST":
            raise RuntimeError("409 already enabled")
        return ""
    assert RP.enable_pages("me/todo", "main", gh) == ""
    assert calls[-1][:4] == ("api", "-X", "PUT", "repos/me/todo/pages")
