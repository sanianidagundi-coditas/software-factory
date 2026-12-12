"""CLI: python -m factory --repo PATH --requirement FILE [options]"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import repo as R
from .agents import Agents, FakeAgents, OpenAgents
from .clock import Clock
from .config import Config
from .pipeline import Inputs, Pipeline
from .state import State


def read_opt(path: str | None) -> str:
    return Path(path).read_text(encoding="utf-8").strip() if path else ""


def load_dotenv(*paths: Path) -> None:
    """Minimal .env support (KEY=VALUE lines). Existing environment variables win."""
    for path in paths:
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="factory", description="Automated software factory")
    ap.add_argument("--repo", required=True, help="Path to the target git repository")
    ap.add_argument("--requirement", required=True, help="File with the requirement text")
    ap.add_argument("--change-request-file", help="File watched between tasks; when it appears or changes, the plan is updated")
    ap.add_argument("--minutes", type=float, default=180, help="Time budget for the whole run")
    ap.add_argument("--standards", help="File with code standards from the organizers")
    ap.add_argument("--report-format", help="File describing the required REPORT.md format")
    ap.add_argument("--config", help="TOML config (models, endpoint, PR settings); see factory.example.toml")
    ap.add_argument("--pr-mode", choices=["auto", "github", "local"], help="Override pr.mode from the config")
    ap.add_argument("--base-branch", help="Branch PRs merge into (default: the current branch)")
    ap.add_argument("--fake-agents", help="Directory of canned agent responses (dry run, no model calls)")
    args = ap.parse_args(argv)

    load_dotenv(Path.cwd() / ".env", Path(__file__).resolve().parent.parent / ".env")
    repo = Path(args.repo).resolve()
    if not R.is_git_repo(repo):
        print(f"error: {repo} is not a git repository", file=sys.stderr)
        return 2
    R.exclude_factory_dir(repo)  # before .factory/ exists, so the tree stays clean

    config = Config.load(Path(args.config) if args.config else None)
    if args.pr_mode:
        config.pr.mode = args.pr_mode
    if args.base_branch:
        config.pr.base_branch = args.base_branch
    state = State(repo)
    clock = Clock(args.minutes, config.reserve_minutes, config.first_task_estimate_minutes)
    if args.fake_agents:
        agents = FakeAgents(repo, Path(args.fake_agents).resolve(), state)
    elif config.backend == "claude":
        agents = Agents(repo, config, state)
    else:
        agents = OpenAgents(repo, config, state)
    inputs = Inputs(
        requirement=read_opt(args.requirement),
        standards=read_opt(args.standards),
        report_format=read_opt(args.report_format),
        change_request_file=Path(args.change_request_file).resolve() if args.change_request_file else None,
    )
    report = Pipeline(repo, inputs, config, agents, state, clock).run()
    print(f"report: {report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
