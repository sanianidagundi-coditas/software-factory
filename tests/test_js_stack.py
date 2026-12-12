"""The target stack: pnpm workspace (apps/api + apps/web), Vitest, TypeScript, run from Windows too."""

import sys

import pytest

from factory import repo as R
from factory.clock import Clock
from factory.config import Config
from factory.open_agent import AgentFailed, LLMSettings, make_client
from factory.pipeline import Inputs, Pipeline
from factory.runner import parse_counts, parse_failed_tests, run, split_env_prefix
from factory.state import State

WORKSPACE_RUN = """\
apps/api test:  ✓ src/health.test.ts (2 tests) 12ms
apps/api test:  FAIL  src/projects.test.ts > projects > creates a project
apps/api test:  × src/projects.test.ts > projects > rejects empty name 5ms
apps/api test:  Test Files  1 failed | 3 passed (4)
apps/api test:       Tests  2 failed | 40 passed (42)
apps/web test:  Test Files  2 passed (2)
apps/web test:       Tests  9 passed (9)
apps/web test:    Duration  1.20s
"""


def make_workspace(tmp_path):
    for app in ("api", "web"):
        (tmp_path / "apps" / app / "src").mkdir(parents=True)
        (tmp_path / "apps" / app / "package.json").write_text('{"scripts": {"test": "vitest run"}}')
    (tmp_path / "package.json").write_text('{"scripts": {"test": "pnpm -r test"}}')
    (tmp_path / "pnpm-workspace.yaml").write_text("packages:\n  - apps/*\n")
    (tmp_path / "pnpm-lock.yaml").write_text("")
    (tmp_path / "apps" / "web" / "vite.config.ts").write_text("")
    (tmp_path / "apps" / "api" / "drizzle.config.ts").write_text("")
    return tmp_path


def test_vitest_workspace_failures_and_counts():
    assert parse_failed_tests(WORKSPACE_RUN) == ["src/projects.test.ts > projects > creates a project",
                                                 "src/projects.test.ts > projects > rejects empty name"]
    assert parse_counts(WORKSPACE_RUN) == (49, 2)  # both packages summed
    assert parse_counts(" Test Files  1 passed (1)\n      Tests  3 passed (3)\n   Duration  1s") == (3, 0)
    assert parse_counts("Tests:       1 failed, 41 passed, 42 total") == (41, 1)  # jest


def test_env_prefix_is_applied_by_the_runner(tmp_path):
    assert split_env_prefix("CI=true NODE_ENV='test' pnpm -r test") == (
        {"CI": "true", "NODE_ENV": "test"}, "pnpm -r test")
    assert split_env_prefix("pnpm test A=b") == ({}, "pnpm test A=b")
    res = run(f'FOO_X=hello "{sys.executable}" -c "import os; print(os.environ[\'FOO_X\'])"', tmp_path, 30)
    assert res.ok and "hello" in res.output  # works in cmd.exe too


def test_workspace_is_visible_to_the_scout(tmp_path):
    repo = make_workspace(tmp_path)
    hints = R.stack_hints(repo)
    for text in ("pnpm workspace", "apps/web/vite.config.ts: Vite", "drizzle.config.ts",
                 "workspace packages: apps/api, apps/web"):
        assert text in hints
    files = [l for l in R.key_files(repo).splitlines() if l.startswith("=====")]
    assert "===== apps/api/package.json =====" in files and "===== pnpm-workspace.yaml =====" in files


def test_test_one_runs_inside_the_package(tmp_path):
    repo = make_workspace(tmp_path)
    assert R.package_of(repo, "apps/api/src/x.test.ts") == ("apps/api", "src/x.test.ts")
    assert R.package_of(repo, "tests/a.py") == (".", "tests/a.py")
    p = Pipeline(repo, Inputs("x"), Config.load(None), agents=None, state=State(repo),
                 clock=Clock(10, 1, 1), issues=False)
    assert p.test_one_command("pnpm -C {pkg_dir} exec vitest run {pkg_file}", "apps/web/src/A.test.tsx") \
        == "pnpm -C apps/web exec vitest run src/A.test.tsx"
    assert p.test_one_command("pnpm vitest run {file}", "apps/web/src/A.test.tsx") \
        == "pnpm vitest run apps/web/src/A.test.tsx"


def test_endpoint_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://endpoint.test/v1")
    monkeypatch.setenv("LLM_MODELS", "m-a, m-b")
    monkeypatch.setenv("LLM_FREE_ENDPOINT", "1")
    cfg = Config.load(None)
    assert cfg.llm.base_url == "http://endpoint.test/v1" and cfg.llm.models == ["m-a", "m-b"]
    assert cfg.llm.free_endpoint and cfg.llm.api_key_env == "LLM_API_KEY"
    with pytest.raises(AgentFailed, match="LLM_BASE_URL"):
        make_client(LLMSettings())
