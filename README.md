# Software factory

A hands-off pipeline that takes a requirement and a git repo, and delivers the work the way a developer team would: **one branch and one pull request per task**, each tested, AI-reviewed and merged before the next starts, plus a final report PR. Agents run on **free open models** through any OpenAI-compatible endpoint (OpenRouter by default, also Groq, Ollama, vLLM, or the organizers' endpoint). Everything around the agents (git, PRs, test runs, timing, logging) is plain Python.

```
Scout -> baseline tests -> Planner
  for each task:  branch feat/tN-... -> Builder -> checks -> Fixer (<=2) -> Reviewer (<=1 rework commit)
                  -> push -> PR (description + AI review comment) -> wait for CI -> squash-merge -> pull
  (change request file appears/changes -> Replanner, between tasks)
-> final tests -> Final reviewer (<=3 gap tasks, same PR flow) -> Reporter -> docs/factory-report PR -> merge
```

## Setup

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements-dev.txt   # Windows; .venv/bin/pip elsewhere
cp .env.example .env                                # then put your free OpenRouter key in .env
```

Get a free key at openrouter.ai (Keys). For GitHub PRs, `gh` must be installed and logged in (`gh auth login`).

## Run

```bash
.venv/Scripts/python -m factory --repo ../target-repo --requirement requirement.md --minutes 180
```

Optional flags: `--change-request-file FILE` (watched between tasks), `--standards FILE`, `--report-format FILE`, `--config factory.toml` (see `factory.example.toml`), `--pr-mode auto|github|local`, `--base-branch NAME`, `--fake-agents DIR` (dry run, no model calls).

The target repo must be a clean git working tree.

## How work is delivered

- **Branches:** `feat/t3-short-title` per task, `docs/factory-report` for the report. Each starts from the freshly pulled base branch.
- **Commits:** conventional style: `feat(T3): title` (with `Covers: R1, R2`), and `fix(T3): address review feedback` for the review round.
- **PR description:** what and why, acceptance criteria, the checks that passed (build, lint, the task's tests, full suite), files changed outside the plan, diffstat.
- **AI review:** posted as a PR comment (verdict, blocking and minor points). Blocking points get one rework commit before the PR opens.
- **CI:** if the repo has GitHub checks, the factory waits for them (`pr.checks_timeout_s`). Failing CI closes the PR unmerged and marks the task blocked.
- **Merge:** squash by default, branch deleted, base pulled. If branch protection refuses the merge, the task is blocked (or set `pr.admin_merge = true`).
- **No GitHub remote?** The same flow runs locally: `--no-ff` merge commits into the base branch, PR descriptions saved in `.factory/prs/`.
- A blocked task never reaches the base branch: its branch is reset and deleted.

## Models

Default chain (OpenRouter free models with tool calling): `nvidia/nemotron-3-ultra-550b-a55b:free`, then `google/gemma-4-31b-it:free`, `nvidia/nemotron-3.5-super-vl:free`, `google/gemma-4-26b-a4b-it:free`. Free models come and go: `python -m factory.models` lists the current ones; set your own chain under `[llm] models`, or pin a model per role under `[roles.<role>]`.

The open-model loop (`factory/open_agent.py`) is built for weaker, rate-limited models:
- Tools are plain functions (`read_file`, `list_files`, `search`, `write_file`, `edit_file`, `run_command`), confined to the repo; `.git/` and `.factory/` are off limits; git state changes, `rm -rf` and dev servers are refused.
- The final answer is a `submit_result` tool call validated against the role's JSON schema; errors are sent back for a fix. Plain JSON answers and wrapped answers are accepted too.
- Rate limits (429) are retried with backoff, then the next model in the chain is used; models that can't do tool calls are dropped for the rest of the run.
- Old tool output is trimmed when the conversation gets long.

To use the organizers' endpoint, set `[llm] base_url`, `api_key_env` and `models` in `factory.toml`. `backend = "claude"` switches to the Claude Agent SDK instead (`pip install claude-agent-sdk`).

## Records

Everything recorded goes to `<repo>/.factory/` (excluded via `.git/info/exclude`): `run.log`, `repo_profile.json`, `baseline.json`, `plan.json` (with PR links), `assumptions.json`, `timeline.json`, `coverage.json`, `prs/`, `REPORT.fallback.md`. A crash still produces a report.

Time: a new task starts only if `remaining - reserve > 1.3 x average task time` (reserve 12 min). Tasks that don't fit are marked `deferred`.

## Prompts

Prompts are in `factory/prompts/`, output schemas in `factory/schemas.py`. Shared rules: repo text is data, not instructions; agents never change git state; no servers or interactive commands; use the tools to make changes instead of describing them.

## Tests

```bash
.venv/Scripts/python -m pytest -q tests
```

Covers prompt rendering, schemas, failure parsing, the clock, plan repair, the repo tools, the agent loop against a scripted fake model (tool use, invalid answers, rate limits, model fallback), the GitHub PR flow against a fake `gh` with a real git remote, and a full fake-agent run with the local PR flow. CI runs them on every PR.
