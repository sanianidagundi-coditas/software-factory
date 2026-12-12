"""CLI: python -m factory --repo PATH --requirement FILE [options]"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import repo as R
from .agents import Agents, FakeAgents
from .clock import Clock
from .config import Config
from .pipeline import Inputs, Pipeline
from .state import State


def read_opt(path: str | None) -> str:
    return Path(path).read_text(encoding="utf-8").strip() if path else ""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="factory", description="Automated software factory")
    ap.add_argument("--repo", required=True, help="Path to the target git repository")
    ap.add_argument("--requirement", required=True, help="File with the requirement text")
    ap.add_argument("--change-request-file", help="File watched between tasks; when it appears or changes, the plan is updated")
    ap.add_argument("--minutes", type=float, default=180, help="Time budget for the whole run")
    ap.add_argument("--standards", help="File with code standards from the organizers")
    ap.add_argument("--report-format", help="File describing the required REPORT.md format")
    ap.add_argument("--config", help="TOML config (models, effort, limits); see factory.example.toml")
    ap.add_argument("--push", action="store_true", help="Push the branch after each task and at the end")
    ap.add_argument("--fake-agents", help="Directory of canned agent responses (dry run, no API calls)")
    args = ap.parse_args(argv)

    repo = Path(args.repo).resolve()
    if not R.is_git_repo(repo):
        print(f"error: {repo} is not a git repository", file=sys.stderr)
        return 2
    R.exclude_factory_dir(repo)  # before .factory/ exists, so the tree stays clean

    config = Config.load(Path(args.config) if args.config else None)
    state = State(repo)
    clock = Clock(args.minutes, config.reserve_minutes, config.first_task_estimate_minutes)
    agents = (FakeAgents(repo, Path(args.fake_agents).resolve(), state) if args.fake_agents
              else Agents(repo, config, state))
    inputs = Inputs(
        requirement=read_opt(args.requirement),
        standards=read_opt(args.standards),
        report_format=read_opt(args.report_format),
        change_request_file=Path(args.change_request_file).resolve() if args.change_request_file else None,
        push=args.push,
    )
    report = Pipeline(repo, inputs, config, agents, state, clock).run()
    print(f"report: {report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
