"""The factory: discover -> plan -> build loop (with replans) -> final check -> report."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from . import plan as P
from . import repo as R
from .agents import AgentError
from .clock import Clock
from .config import Config
from .runner import CommandResult, new_failures, run
from .state import State


class AgentRunner(Protocol):
    def run(self, role: str, values: dict[str, object]) -> object: ...


@dataclass
class Inputs:
    requirement: str
    standards: str = ""
    report_format: str = ""
    change_request_file: Path | None = None
    push: bool = False


class TaskFailed(Exception):
    pass


class Pipeline:
    def __init__(self, repo: Path, inputs: Inputs, config: Config, agents: AgentRunner,
                 state: State, clock: Clock):
        self.repo = repo
        self.inp = inputs
        self.cfg = config
        self.agents = agents
        self.state = state
        self.clock = clock
        self.profile: dict = {}
        self.baseline: dict = {}
        self.plan: dict = {"requirement_points": [], "tasks": [], "assumptions": []}
        self.coverage: list = []
        self.final_tests: CommandResult | None = None
        self.change_request = ""
        self._cr_hash = ""
        self.base_sha = ""
        self.branch = ""

    # ------------------------------------------------------------------ run
    def run(self) -> Path:
        try:
            self.preflight()
            self.discover()
            self.make_plan()
            self.build_loop()
            self.final_check()
        except Exception as e:  # always leave a report behind
            self.state.log(f"run stopped early: {type(e).__name__}: {e}", milestone=True)
            # Don't leave half-done task changes in the working tree.
            if self.base_sha:
                try:
                    R.reset_to(self.repo, R.head(self.repo))
                except R.GitError as ge:
                    self.state.log(f"cleanup failed: {ge}")
        return self.write_report()

    # ------------------------------------------------------------ preflight
    def preflight(self) -> None:
        if not R.is_clean(self.repo):
            raise RuntimeError("Working tree is not clean; commit or stash your changes first.")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        self.branch = f"factory/{stamp}"
        R.git(self.repo, "checkout", "-q", "-b", self.branch)
        self.base_sha = R.head(self.repo)
        self.state.save_json("run.json", {"branch": self.branch, "base_sha": self.base_sha})
        self.state.log(f"preflight ok: branch {self.branch} from {self.base_sha[:8]}", milestone=True)

    # ------------------------------------------------------------- discover
    def discover(self) -> None:
        self.state.log("phase 1: discover", milestone=True)
        profile = self.agents.run("scout", {
            "FILE_TREE": R.file_tree(self.repo),
            "STACK_HINTS": R.stack_hints(self.repo),
            "KEY_FILES": R.key_files(self.repo),
            "REQUIREMENT": self.inp.requirement,
        })
        cmds = profile["commands"]
        if cmds.get("test_one") and "{file}" not in cmds["test_one"]:
            self.state.log(f"test_one has no {{file}} placeholder, ignoring it: {cmds['test_one']}")
            cmds["test_one"] = ""
        self.profile = profile
        self.state.save_json("repo_profile.json", profile)
        self.state.add_assumptions("scout", profile.get("assumptions"))

        t = self.cfg.command_timeout_s
        for name in ("install", "build", "lint", "test_all"):
            res = run(cmds.get(name, ""), self.repo, t)
            self.baseline[name] = res.to_dict()
            self.state.log(f"baseline {name}: {res.summary()}")
        self.state.save_json("baseline.json", self.baseline)
        # Installs can create files (venvs, caches, lockfile updates) - keep them out of task commits.
        untracked = R.git(self.repo, "ls-files", "--others", "--exclude-standard", "--directory").splitlines()
        if untracked:
            R.exclude_paths(self.repo, untracked)
            self.state.log(f"excluded {len(untracked)} untracked paths created by install/build: {untracked[:10]}")
        if not R.is_clean(self.repo):
            R.commit_all(self.repo, "chore: files changed by install/build (factory baseline)")
        self.state.log("baseline recorded: " + self.baseline_summary(), milestone=True)

    def baseline_summary(self) -> str:
        parts = []
        for name in ("install", "build", "lint", "test_all"):
            b = self.baseline.get(name) or {}
            if not b.get("command"):
                continue
            ok = "pass" if b.get("exit_code") == 0 else ("timeout" if b.get("timed_out") else "FAIL")
            parts.append(f"{name}={ok}")
        return ", ".join(parts) or "no commands"

    def baseline_failures(self) -> str:
        lines = []
        for name in ("build", "lint", "test_all"):
            b = self.baseline.get(name) or {}
            if b.get("command") and b.get("exit_code") != 0:
                tests = b.get("failed_tests") or []
                lines.append(f"{name} (`{b['command']}`) already failing"
                             + (": " + ", ".join(tests[:50]) if tests else "") )
                if not tests:
                    lines.append(R.tail_lines(b.get("output", ""), 30))
        return "\n".join(lines) or "(none: everything passed before we started)"

    # ----------------------------------------------------------------- plan
    def make_plan(self) -> None:
        self.state.log("phase 2: plan", milestone=True)
        rel = [p for p in self.profile.get("relevant_files", []) if isinstance(p, str)]
        raw = self.agents.run("planner", {
            "REQUIREMENT": self.inp.requirement,
            "CODE_STANDARDS": self.inp.standards or "(none given)",
            "REPO_PROFILE": json.dumps(self.profile, indent=2),
            "RELEVANT_FILE_CONTENTS": R.files_contents(self.repo, rel[:15], self.cfg.max_prompt_file_chars),
            "BASELINE_FAILURES": self.baseline_failures(),
        })
        for t in raw.get("tasks", []):
            t["status"] = "todo"
        plan, notes = P.repair(raw, max_tasks=self.cfg.max_tasks)
        self.state.add_assumptions("planner", plan.get("assumptions"))
        self.state.add_assumptions("script", notes)
        if not plan["tasks"]:
            raise RuntimeError("Planner returned no tasks.")
        self.plan = plan
        self.save_plan()
        self.state.log(f"plan: {len(plan['requirement_points'])} requirement points, "
                       f"{len(plan['tasks'])} tasks", milestone=True)

    def save_plan(self) -> None:
        self.state.save_json("plan.json", self.plan)

    # ----------------------------------------------------------- build loop
    def build_loop(self) -> None:
        self.state.log("phase 3: build", milestone=True)
        while True:
            self.check_change_request()
            task = P.next_runnable(self.plan)
            self.save_plan()
            if task is None:
                break
            if not self.clock.can_start_task():
                self.defer_remaining("Not enough time left before the deadline.")
                break
            started = time.monotonic()
            self.run_task(task)
            self.clock.record_task(time.monotonic() - started)
            self.save_plan()
            self.write_fallback_report()

    def defer_remaining(self, reason: str) -> None:
        for t in self.plan["tasks"]:
            if t["status"] == "todo":
                t["status"] = "deferred"
                t["deferred_reason"] = reason
        self.save_plan()
        self.state.log(f"deferred remaining tasks: {reason}", milestone=True)

    def run_task(self, task: dict) -> None:
        tid = task["id"]
        self.state.log(f"{tid} start: {task['title']}", milestone=True)
        start_sha = R.head(self.repo)
        try:
            build = self.agents.run("builder", self.builder_values(task, feedback=""))
            self.state.add_assumptions(f"builder {tid}", build.get("assumptions"))
            outside = build.get("files_outside_plan", [])
            self.ensure_green(task, start_sha)

            review = self.agents.run("review_task", self.review_values(task, start_sha, outside))
            blocking = [c for c in review.get("required_changes", []) if c.get("severity") == "blocking"]
            minor = [c for c in review.get("required_changes", []) if c.get("severity") != "blocking"]
            msg = f"{tid}: {task['title']}\n\nCovers: {', '.join(task.get('covers', []))}"
            sha = R.commit_all(self.repo, msg)
            if sha is None:
                raise TaskFailed("Builder made no changes.")

            if review.get("verdict") == "changes_requested" and blocking:
                self.state.log(f"{tid} review requested {len(blocking)} blocking changes")
                sha = self.review_round(task, sha, msg, blocking) or sha
            task["notes"] = [f"minor review note: {c['file']}: {c['change']}" for c in minor]
            task["status"] = "done"
            task["commit"] = sha
            self.state.log(f"{tid} done: commit {sha[:8]}", milestone=True)
            if self.inp.push:
                self.push()
        except (TaskFailed, AgentError, R.GitError) as e:
            R.reset_to(self.repo, start_sha)
            task["status"] = "blocked"
            task["blocked_reason"] = str(e)[:500]
            self.state.log(f"{tid} blocked: {task['blocked_reason']}", milestone=True)

    def review_round(self, task: dict, sha: str, msg: str, blocking: list[dict]) -> str | None:
        """One round of review changes on top of the committed task. Dropped if it breaks checks."""
        feedback = "\n".join(f"- {c['file']}: {c['change']} (why: {c['why']})" for c in blocking)
        try:
            self.agents.run("builder", self.builder_values(task, feedback=feedback))
            self.ensure_green(task, sha)
        except (TaskFailed, AgentError) as e:
            R.reset_to(self.repo, sha)
            task.setdefault("notes", []).append(f"review changes not applied: {e}")
            self.state.log(f"{task['id']} review round failed, keeping pre-review commit: {e}")
            return None
        R.git(self.repo, "add", "-A")
        if R.git(self.repo, "diff", "--cached", "--name-only"):
            R.git(self.repo, "commit", "-q", "--amend", "-m", msg + "\n\nReview feedback addressed.")
        return R.head(self.repo)

    # -------------------------------------------------------------- checks
    def checks(self, task: dict) -> CommandResult | None:
        """Run build, lint, the task's tests and the full suite. Returns the first failure."""
        cmds = self.profile["commands"]
        t = self.cfg.command_timeout_s
        for name in ("build", "lint"):
            base = self.baseline.get(name) or {}
            if cmds.get(name) and base.get("exit_code") == 0:
                res = run(cmds[name], self.repo, t)
                if not res.ok:
                    return res
        if cmds.get("test_one"):
            for f in task.get("test_files", []):
                if (self.repo / f).exists():
                    res = run(cmds["test_one"].replace("{file}", f), self.repo, t)
                    self.state.log(f"{task['id']} test_one {f}: {res.summary()}")
                    if not res.ok:
                        return res
                else:
                    self.state.log(f"{task['id']} planned test file missing: {f}")
        if cmds.get("test_all"):
            res = run(cmds["test_all"], self.repo, t)
            regressed, names = new_failures(self.baseline.get("test_all"), res)
            self.state.log(f"{task['id']} test_all: {res.summary()}"
                           + (f" new failures: {names[:10]}" if regressed else ""))
            if regressed:
                return res
        return None

    def ensure_green(self, task: dict, start_sha: str) -> None:
        failure = self.checks(task)
        attempts: list[str] = []
        n = 0
        while failure is not None:
            n += 1
            if n > self.cfg.fixer_attempts:
                raise TaskFailed(f"Checks still failing after {self.cfg.fixer_attempts} fix attempts: "
                                 f"{failure.summary()}")
            fix = self.agents.run("fixer", {
                "TASK_JSON": P.for_agent(task),
                "DIFF": R.trim(R.diff_since(self.repo, start_sha), self.cfg.max_diff_chars),
                "FAILED_COMMAND": failure.command,
                "ERROR_OUTPUT": failure.output,
                "BASELINE_FAILURES": self.baseline_failures(),
                "ATTEMPT": n,
                "MAX_ATTEMPTS": self.cfg.fixer_attempts,
                "PREVIOUS_ATTEMPTS": "\n".join(attempts) or "(none)",
            })
            if fix.get("environment_issue", "").strip():
                raise TaskFailed(f"Environment issue: {fix['environment_issue']}")
            for c in fix.get("test_changes", []):
                self.state.log(f"{task['id']} fixer changed its own test {c.get('path')}: {c.get('reason')}")
            attempts.append(f"Attempt {n}: cause: {fix.get('root_cause')} | fix: {fix.get('fix')} "
                            f"| still failing: {failure.command}")
            failure = self.checks(task)

    # -------------------------------------------------------------- values
    def builder_values(self, task: dict, feedback: str) -> dict[str, object]:
        cmds = self.profile["commands"]
        return {
            "TASK_JSON": P.for_agent(task),
            "REPO_PROFILE": json.dumps(self.profile, indent=2),
            "CODE_STANDARDS": self.inp.standards or "(none given)",
            "DONE_TASKS_SUMMARY": P.done_summary(self.plan),
            "TASK_FILE_CONTENTS": R.files_contents(self.repo, P.task_paths(task), self.cfg.max_prompt_file_chars),
            "REVIEW_FEEDBACK": feedback or "(none)",
            "TEST_ONE_COMMAND": cmds.get("test_one") or cmds.get("test_all") or "(no test command found)",
            "LINT_COMMAND": cmds.get("lint") or "(none)",
            "TASK_ID": task["id"],
        }

    def review_values(self, task: dict, start_sha: str, outside: list) -> dict[str, object]:
        return {
            "TASK_JSON": P.for_agent(task),
            "CODE_STANDARDS": self.inp.standards or "(none given)",
            "CONVENTIONS": "\n".join(f"- {c}" for c in self.profile.get("conventions", [])) or "(none)",
            "FILES_OUTSIDE_PLAN": json.dumps(outside, indent=2) if outside else "(none)",
            "DIFF": R.trim(R.diff_since(self.repo, start_sha), self.cfg.max_diff_chars),
        }

    # ------------------------------------------------------- change request
    def check_change_request(self) -> None:
        f = self.inp.change_request_file
        if not f or not f.is_file():
            return
        text = f.read_text(encoding="utf-8", errors="replace").strip()
        h = hashlib.sha256(text.encode()).hexdigest()
        if not text or h == self._cr_hash:
            return
        self._cr_hash = h
        self.change_request = (self.change_request + "\n\n" + text).strip() if self.change_request else text
        self.state.save_text("change_request.md", self.change_request)
        self.state.log("change request detected; replanning", milestone=True)
        try:
            new = self.agents.run("replanner", {
                "REQUIREMENT": self.inp.requirement,
                "CHANGE_REQUEST": text,
                "PLAN_WITH_STATUS": P.with_status(self.plan),
                "GIT_LOG": R.log_oneline(self.repo, self.base_sha),
                "MINUTES_LEFT": self.clock.minutes_left(),
                "AVG_TASK_MINUTES": round(self.clock.avg_task() / 60, 1),
                "NEXT_TASK_ID": P.next_task_id(self.plan["tasks"]),
            })
        except AgentError as e:
            self.state.log(f"replanner failed, keeping the old plan: {e}", milestone=True)
            return
        summary = new.get("change_summary", "")
        merged, notes = P.merge_replan(self.plan, new)
        merged, notes2 = P.repair(merged, max_tasks=self.cfg.max_tasks)
        self.state.add_assumptions("replanner", new.get("assumptions"))
        self.state.add_assumptions("script", notes + notes2)
        self.plan = merged
        self.plan.setdefault("change_summaries", []).append(summary)
        self.save_plan()
        self.state.log(f"replanned: {summary}", milestone=True)

    # ---------------------------------------------------------------- final
    def final_check(self) -> None:
        self.state.log("phase 4: final check", milestone=True)
        cmd = self.profile.get("commands", {}).get("test_all", "")
        self.final_tests = run(cmd, self.repo, self.cfg.command_timeout_s)
        self.state.log(f"final tests: {self.final_tests.summary()}", milestone=True)
        try:
            out = self.agents.run("review_final", self.final_values())
        except AgentError as e:
            self.state.log(f"final review failed: {e}", milestone=True)
            return
        self.coverage = out.get("coverage", [])
        self.state.save_json("coverage.json", self.coverage)
        new_tasks = out.get("new_tasks", [])[:3]
        if not new_tasks:
            return
        new_ids = []
        for t in new_tasks:
            t["id"] = P.next_task_id(self.plan["tasks"])
            new_ids.append(t["id"])
            t["status"] = "todo"
            t["depends_on"] = [d for d in t.get("depends_on", []) if any(x["id"] == d for x in self.plan["tasks"])]
            self.plan["tasks"].append(t)
        self.plan, notes = P.repair(self.plan, max_tasks=self.cfg.max_tasks)
        self.state.add_assumptions("script", notes)
        self.state.log(f"final review added {len(new_tasks)} gap tasks", milestone=True)
        self.build_loop()  # one extra round only; no second final review
        self.final_tests = run(cmd, self.repo, self.cfg.command_timeout_s)
        self.state.log(f"final tests after gap tasks: {self.final_tests.summary()}", milestone=True)
        # Coverage from the review is now possibly stale; say so in the report.
        if any(t["status"] == "done" for t in self.plan["tasks"] if t["id"] in new_ids):
            self.coverage.append({"id": "-", "status": "partly_met",
                                  "evidence": "Gap tasks ran after this coverage check; see plan status."})

    def final_values(self) -> dict[str, object]:
        stat = R.git(self.repo, "diff", "--stat", self.base_sha, "HEAD")
        full = R.git(self.repo, "diff", self.base_sha, "HEAD", "--", ".", ":(exclude).factory")
        return {
            "REQUIREMENT": self.inp.requirement,
            "CHANGE_REQUEST": self.change_request or "(none)",
            "PLAN_WITH_STATUS": P.with_status(self.plan),
            "FULL_DIFF": stat + "\n\n" + R.trim(full, self.cfg.max_diff_chars),
            "TEST_RESULTS": self.test_results_text(self.final_tests),
            "NEXT_TASK_ID": P.next_task_id(self.plan["tasks"]),
        }

    def test_results_text(self, res: CommandResult | None) -> str:
        if res is None:
            return "(not run)"
        regressed, names = new_failures(self.baseline.get("test_all"), res)
        extra = f"\nNew failures vs baseline: {names}" if regressed else "\nNo new failures vs baseline."
        return res.summary() + extra + "\n" + R.tail_lines(res.output, 40)

    # --------------------------------------------------------------- report
    def report_values(self) -> dict[str, object]:
        b = self.baseline.get("test_all") or {}
        before = (f"`{b.get('command')}` exit {b.get('exit_code')}; failing tests: {b.get('failed_tests') or 'none parsed'}"
                  if b.get("command") else "(no test command)")
        timeline = "\n".join(f"- {e['time']} {e['event']}" for e in self.state.timeline)
        return {
            "REPORT_FORMAT": self.inp.report_format or "(none given)",
            "REQUIREMENT": self.inp.requirement,
            "CHANGE_REQUEST": self.change_request or "(none)",
            "PLAN_WITH_STATUS": P.with_status(self.plan),
            "COVERAGE": json.dumps(self.coverage, indent=2) if self.coverage else "(none)",
            "BASELINE_RESULTS": before,
            "FINAL_RESULTS": self.test_results_text(self.final_tests),
            "GIT_LOG": R.log_oneline(self.repo, self.base_sha) if self.base_sha else "(none)",
            "TIMELINE": timeline or "(none)",
            "ASSUMPTIONS": "\n".join(f"- [{a['source']}] {a['assumption']}" for a in self.state.assumptions) or "(none)",
        }

    def write_fallback_report(self) -> str:
        """Mechanical report (no AI) so a crash or timeout still leaves something honest."""
        v = self.report_values()
        lines = ["# Factory report (automatic fallback)", "",
                 "## Summary",
                 f"Tasks: {P.count(self.plan, 'done')} done, {P.count(self.plan, 'blocked')} blocked, "
                 f"{P.count(self.plan, 'deferred')} deferred, {P.count(self.plan, 'todo')} not started.", "",
                 "## Tasks"]
        for t in self.plan["tasks"]:
            extra = t.get("commit", "")[:8] or t.get("blocked_reason") or t.get("deferred_reason", "")
            lines.append(f"- {t['id']} [{t['status']}] {t['title']} {('— ' + extra) if extra else ''}")
        lines += ["", "## Test results", f"Before: {v['BASELINE_RESULTS']}", "",
                  f"After: {self.final_tests.summary() if self.final_tests else '(final run not reached)'}",
                  "", "## Commits", "```", str(v["GIT_LOG"]), "```",
                  "", "## Assumptions", str(v["ASSUMPTIONS"]),
                  "", "## Timeline", str(v["TIMELINE"])]
        text = "\n".join(lines) + "\n"
        self.state.save_text("REPORT.fallback.md", text)
        return text

    def write_report(self) -> Path:
        self.state.log("phase 5: report", milestone=True)
        fallback = self.write_fallback_report()
        try:
            text = self.agents.run("reporter", self.report_values())
        except AgentError as e:
            self.state.log(f"reporter failed, using fallback report: {e}")
            text = fallback
        out = self.repo / "REPORT.md"
        out.write_text(str(text).rstrip() + "\n", encoding="utf-8")
        if self.base_sha:
            try:
                R.git(self.repo, "add", "REPORT.md")
                R.git(self.repo, "commit", "-q", "-m", "docs: factory run report", "--", "REPORT.md")
            except R.GitError as e:
                self.state.log(f"could not commit report: {e}")
            if self.inp.push:
                self.push()
        self.state.log(f"done. total agent cost ~${self.state.total_cost_usd:.2f}", milestone=True)
        return out

    def push(self) -> None:
        if not R.has_remote(self.repo):
            self.state.log("push skipped: no remote")
            return
        self.state.log(f"push {self.branch}: {R.push(self.repo, self.branch)}")
