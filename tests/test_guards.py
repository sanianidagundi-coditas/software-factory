"""Forbidden-name audit, freeze time, streaming, tolerant edits, undeclared imports, test-count guard,
browser checks per UI task and the human-intervention count."""

from __future__ import annotations

import json
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from factory import audit, deps
from factory import repo as R
from factory.__main__ import minutes_until
from factory.floor import _scrubbed
from factory.open_agent import LLMSettings, OpenAgent, _Transient
from factory.pipeline import Pipeline, is_ui_file
from factory.runner import CommandResult
from factory.secrets_guard import redact
from factory.state import State
from factory.tools import ToolError, Toolbox, tolerant_replace

TERMS = ["Acmecorp", "Globex"]


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Software Factory Bot")
    git(tmp_path, "config", "user.email", "bot@users.noreply.github.com")
    (tmp_path / "a.txt").write_text("hello\n")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "init")
    return tmp_path


# ------------------------------------------------------------------ audit
def test_terms_come_from_env_and_match_any_case(monkeypatch):
    monkeypatch.setenv("FORBIDDEN_TERMS", " acmecorp , Globex,ab")
    terms = audit.forbidden_terms()
    assert sorted(terms) == ["Globex", "acmecorp"]  # too-short "ab" dropped
    assert audit.found("Built for ACMECORP", terms) == [f"term #{terms.index('acmecorp') + 1}"]
    assert audit.scrub("acmeCorp and globex", terms) == "[redacted] and [redacted]"


def test_redact_scrubs_terms_and_gh_text_keeps_urls(monkeypatch):
    monkeypatch.setenv("FORBIDDEN_TERMS", ",".join(TERMS))
    assert "Acmecorp" not in redact("Task manager for acmecorp")
    args = audit.scrub_gh_args(("pr", "create", "https://github.com/acmecorp-x/r", "--title", "Acmecorp app",
                                "--body", "for globex"))
    assert args[2] == "https://github.com/acmecorp-x/r"
    assert args[4] == "[redacted] app" and args[6] == "for [redacted]"


def test_floor_scrubs_text_but_not_links(monkeypatch):
    monkeypatch.setenv("FORBIDDEN_TERMS", ",".join(TERMS))
    body = _scrubbed({"now": "T1 Acmecorp login", "links": {"repo": "https://github.com/acmecorp/r"},
                      "usage": {"by_model": [{"model": "globex-coder"}]}})
    assert body["now"] == "T1 [redacted] login"
    assert body["links"]["repo"] == "https://github.com/acmecorp/r"
    assert body["usage"]["by_model"][0]["model"] == "[redacted]-coder"


def test_commit_stops_on_term_in_code_and_scrubs_message(repo, monkeypatch):
    monkeypatch.setenv("FORBIDDEN_TERMS", ",".join(TERMS))
    R.set_identity(repo, "Software Factory Bot", "bot@users.noreply.github.com")
    (repo / "b.txt").write_text("const brand = 'GLOBEX';\n")
    with pytest.raises(R.GitError, match="term #"):
        R.commit_all(repo, "feat: b")
    assert git(repo, "diff", "--cached", "--name-only") == ""  # unstaged again
    (repo / "b.txt").write_text("const brand = 'Tasks';\n")
    R.commit_all(repo, "feat: task board for Acmecorp")
    assert "Acmecorp" not in git(repo, "log", "-1", "--format=%B")


def test_commit_stops_when_identity_is_not_the_bot(repo, monkeypatch):
    monkeypatch.setenv("FORBIDDEN_TERMS", ",".join(TERMS))
    R.set_identity(repo, "Software Factory Bot", "bot@users.noreply.github.com")
    git(repo, "config", "user.email", "someone@acmecorp.com")
    (repo / "c.txt").write_text("x\n")
    with pytest.raises(R.GitError, match="identity"):
        R.commit_all(repo, "feat: c")


def test_audit_repo_finds_files_messages_and_identities(repo, monkeypatch):
    monkeypatch.setenv("FORBIDDEN_TERMS", ",".join(TERMS))
    (repo / "notes.md").write_text("made at Globex\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=dev@acmecorp.com", "commit", "-q", "-m", "wip globex")
    findings = audit.audit_repo(repo)
    joined = "\n".join(findings)
    assert "file notes.md" in joined and "author" in joined and "message" in joined
    assert "Acmecorp" not in joined and "Globex" not in joined  # labels only
    assert audit.main([str(repo)]) == 1


# ------------------------------------------------------------- freeze
def test_minutes_until_freeze():
    now = datetime(2026, 12, 12, 13, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    assert minutes_until("17:00", now) == 240
    assert minutes_until("2026-12-12T13:30:00+05:30", now) == 30
    with pytest.raises(ValueError):
        minutes_until("12:00", now)


# ------------------------------------------------------------ streaming
def chunk(content=None, tool=None, usage=None):
    delta = SimpleNamespace(content=content, tool_calls=[tool] if tool else None)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)] if (content or tool) else [], usage=usage)


def tool_delta(index, id=None, name=None, args=None):
    return SimpleNamespace(index=index, id=id, function=SimpleNamespace(name=name, arguments=args))


class StreamClient:
    def __init__(self, chunks, delay=0.0):
        self.chunks, self.delay, self.kwargs = chunks, delay, None
        self.chat = SimpleNamespace(completions=self)

    def create(self, **kw):
        self.kwargs = kw

        def gen():
            for c in self.chunks:
                time.sleep(self.delay)
                yield c
        return gen()


def agent(client, **s):
    return OpenAgent(client, LLMSettings(models=["m"], **s), Toolbox(Path(".")), log=lambda _: None)


def test_stream_assembles_text_and_tool_calls():
    client = StreamClient([
        chunk(content="Let me "), chunk(content="look."),
        chunk(tool=tool_delta(0, id="c1", name="read_file", args='{"pa')),
        chunk(tool=tool_delta(0, args='th": "a.ts"}')),
        chunk(usage=SimpleNamespace(prompt_tokens=100, completion_tokens=20)),
    ])
    msg, pt, ct = agent(client)._streamed({"model": "m", "messages": []}, "m")
    assert client.kwargs["stream"] is True and client.kwargs["timeout"] == 180.0
    assert msg["content"] == "Let me look."
    assert msg["tool_calls"] == [{"id": "c1", "type": "function",
                                  "function": {"name": "read_file", "arguments": '{"path": "a.ts"}'}}]
    assert (pt, ct) == (100, 20)


def test_stream_abandoned_when_only_empty_chunks_arrive():
    client = StreamClient([chunk(content="hi")] + [chunk()] * 5, delay=0.05)
    with pytest.raises(_Transient, match="no output"):
        agent(client, idle_timeout_s=0.1)._streamed({"model": "m", "messages": []}, "m")


def test_stream_accepts_a_server_that_ignores_stream():
    class Plain(StreamClient):
        def create(self, **kw):
            return SimpleNamespace(choices=[SimpleNamespace(message={"role": "assistant", "content": "ok"})],
                                   usage=SimpleNamespace(prompt_tokens=1, completion_tokens=2))
    msg, pt, ct = agent(Plain([]))._streamed({"model": "m", "messages": []}, "m")
    assert msg["content"] == "ok" and (pt, ct) == (1, 2)


# ------------------------------------------------------- tolerant edits
def test_tolerant_edit_ignores_indent_and_trailing_spaces_and_keeps_file_indent():
    src = "function f() {\r\n    if (x) {  \r\n        return 1;\r\n    }\r\n}\r\n"
    out = tolerant_replace(src, "if (x) {\n    return 1;\n}", "if (x) {\n    return 2;\n}")
    assert out == "function f() {\r\n    if (x) {\r\n        return 2;\r\n    }\r\n}\r\n"


def test_tolerant_edit_refuses_zero_or_many_matches():
    with pytest.raises(ToolError, match="2 places"):
        tolerant_replace("a\n  b\na\nb\n", "a\nb", "c")
    with pytest.raises(ToolError, match="not found"):
        tolerant_replace("a\nb\n", "x", "c")


def test_edit_file_uses_the_tolerant_match(tmp_path):
    (tmp_path / "f.py").write_text("def f():\n    return 1\n")
    out = Toolbox(tmp_path).edit_file("f.py", "def f():\n  return 1", "def f():\n  return 2")
    assert "ignoring indentation" in out
    assert (tmp_path / "f.py").read_text() == "def f():\n    return 2\n"


# ------------------------------------------------------- undeclared imports
def test_undeclared_imports(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"devDependencies": {"vitest": "4"}}))
    web = tmp_path / "apps" / "web"
    (web / "src").mkdir(parents=True)
    (web / "package.json").write_text(json.dumps({"name": "web", "dependencies": {"react": "19"}}))
    (web / "tsconfig.json").write_text('{\n  // aliases\n  "compilerOptions": {"paths": {"@/*": ["src/*"]}},\n}')
    (web / "src" / "a.tsx").write_text(
        'import React from "react";\nimport { z } from "zod";\nimport x from "@/lib/x";\n'
        'import fs from "node:fs";\nimport path from "path";\nimport { it } from "vitest";\n'
        'import { Button } from "@scope/ui/button";\n// import y from "commented";\n'
        'const l = require("lodash");\nexport { b } from "./b";\n')
    missing = deps.undeclared_imports(tmp_path, ["apps/web/src/a.tsx"])
    assert missing == {"apps/web/package.json": ["@scope/ui", "lodash", "zod"]}
    assert "zod" in deps.describe(missing)


# ------------------------------------------------------- tests guard
VITEST = " Test Files  3 passed (3)\n      Tests  {} passed ({})\n"


def test_fewer_passing_tests_than_baseline_blocks():
    fake = SimpleNamespace(baseline={"test_all": {"output": VITEST.format(40, 40)}})
    now = CommandResult(command="pnpm test", exit_code=0, seconds=1, output=VITEST.format(38, 38))
    assert "38 tests pass now, 40 passed" in Pipeline.fewer_passing(fake, now)
    more = CommandResult(command="pnpm test", exit_code=0, seconds=1, output=VITEST.format(45, 45))
    assert Pipeline.fewer_passing(fake, more) == ""


def test_ui_files():
    assert is_ui_file("apps/web/src/App.tsx") and is_ui_file("src/styles.css")
    assert not is_ui_file("apps/api/src/routes.ts") and not is_ui_file("apps/web/src/App.test.tsx")


# ------------------------------------------------------- interventions
def test_interventions_count_only_human_answers(tmp_path):
    st = State(tmp_path)
    st.add_decision("Sort order?", "newest first", "factory default")
    st.add_decision("Max tasks per list?", "50", "human", "limits the UI")
    text = (st.dir / "interventions.md").read_text(encoding="utf-8")
    assert st.human_interventions() == 1
    assert "Total human interventions: **1**" in text and "Sort order?" in text


def test_compiled_twins_never_reach_a_commit(repo):
    src = repo / "src"
    src.mkdir()
    (src / "legacy.js").write_text("module.exports = 1;\n")  # tracked JS next to nothing: kept
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "legacy")
    (src / "App.tsx").write_text("export default 1;\n")
    for out in ("App.js", "App.d.ts", "App.js.map", "tsconfig.tsbuildinfo"):
        (src / out).write_text("// generated\n")
    (src / "helper.js").write_text("export const x = 1;\n")  # hand-written JS, no TS twin: kept
    R.diff_since(repo, R.head(repo))  # marks new files intent-to-add, like the review step does
    assert R.commit_all(repo, "feat: app", log=lambda *_: None)
    tracked = set(git(repo, "ls-files").split())
    assert {"src/App.tsx", "src/helper.js", "src/legacy.js"} <= tracked
    assert not tracked & {"src/App.js", "src/App.d.ts", "src/App.js.map", "src/tsconfig.tsbuildinfo"}
    assert not (src / "App.js").exists()
