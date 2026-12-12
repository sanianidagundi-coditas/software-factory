"""The factory: discover -> plan -> build loop (with replans) -> final check -> report."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from . import audit
from . import deps
from . import hosted_db
from . import plan as P
from . import private_deps
from . import repo as R
from . import report_page
from . import secrets_guard
from .agents import AgentError
from .browser import Browser
from .clock import Clock
from .config import Config
from .floor import STAGES, Floor, https_repo_url
from .human import Human
from .issues import IssueWatcher, as_change_request
from .runner import CommandResult, new_failures, parse_counts, run
from .state import State
from .vcs import DeliveryError, LocalFlow, PushFlow, branch_name, make_flow

LOGS_DIR = "factory-logs"  # committed copy of .factory/: the run's trail for the judges


class AgentRunner(Protocol):
    def run(self, role: str, values: dict[str, object]) -> object: ...


@dataclass
class Inputs:
    requirement: str
    standards: str = ""
    report_format: str = ""
    change_request_file: Path | None = None
    watch_minutes: float = 0.0  # after the work is delivered, keep polling GitHub issues this long


UI_SUFFIXES = (".tsx", ".jsx", ".vue", ".svelte", ".css", ".scss", ".html")
UI_DIRS = ("apps/web/", "web/", "frontend/", "client/", "packages/ui/")


def is_ui_file(path: str) -> bool:
    path = path.replace("\\", "/")
    if "/test" in path or ".test." in path or ".spec." in path:
        return False
    return path.endswith(UI_SUFFIXES) or path.startswith(UI_DIRS)


class TaskFailed(Exception):
    pass


class Pipeline:
    def __init__(self, repo: Path, inputs: Inputs, config: Config, agents: AgentRunner,
                 state: State, clock: Clock, floor: Floor | None = None,
                 issues: IssueWatcher | None | bool = True, human: Human | None = None,
                 issues_remote: str = "origin", pages: bool = True, gh=None):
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
        self.flow: LocalFlow | None = None
        self.current_branch = ""  # feature branch being worked on, if any
        self.floor = floor or Floor(log=state.log)  # disabled unless given
        self.stopped = ""  # why the run stopped early, if it did
        self.models_down = False  # every model failing: shown as `blocked` on the floor
        # True = find GitHub issues from the origin remote; False = off; or a ready watcher (tests).
        self._issues_arg = issues
        self.issues: IssueWatcher | None = None
        self.issue_tasks: dict[int, list[str]] = {}  # issue number -> tasks planned for it
        self.issues_closed: set[int] = set()
        self.human = human or Human(self.floor, state, timeout_s=config.human_timeout_s,
                                    enabled=config.ask_human)
        self.browser_checks: list[dict] = []  # one real-browser check per UI task (browser_checks.json)
        self.ui_rules = ""  # agent rules shipped inside UI library packages, found after install
        self.private = private_deps.PrivateDeps()  # workspace packages left out: private registry, no token
        self.issues_remote = issues_remote  # remote whose GitHub issues are the new stories
        self.pages = pages  # publish docs/report/ with GitHub Pages when the repo is on GitHub
        self.page_url = ""
        self._gh = gh  # injectable `gh` for tests

    # ------------------------------------------------------------------ run
    def run(self) -> Path:
        self.floor.start(STAGES)
        report = self.state.dir / "FACTORY.md"
        try:
            try:
                self.preflight()
                self.discover()
                self.make_plan()
                self.build_loop()
                self.final_check()
            except Exception as e:  # always leave a report behind
                self.stopped = f"{type(e).__name__}: {e}"
                self.floor.set(status="blocked", now=f"stopped early: {self.stopped}")
                self.state.log(f"run stopped early: {self.stopped}", milestone=True)
                self.cleanup_after_crash()
            report = self.write_report()
            if not self.stopped:
                try:
                    report = self.watch_for_issues() or report
                except Exception as e:
                    self.state.log(f"issue watch stopped: {type(e).__name__}: {e}", milestone=True)
        finally:
            self.stop_servers()
            # Compulsory for the Factory Floor, even if the report itself crashed.
            try:
                message = self.done_message()
            except Exception as e:
                message = f"finished ({type(e).__name__} while summarising)"
            self.floor.done(message)
        return report

    def cleanup_after_crash(self) -> None:
        """Don't leave half-done task changes or branches behind."""
        if not self.flow:
            return
        try:
            if self.current_branch:
                self.flow.abandon(self.current_branch, R.head(self.repo))
            else:
                R.reset_to(self.repo, R.head(self.repo))
        except Exception as ge:
            self.state.log(f"cleanup failed: {ge}")

    def check_identity(self) -> None:
        """Before the first commit: only the factory's own identity commits, and no forbidden name
        appears in it. Stops the run (nothing is delivered) otherwise."""
        R.check_merge_identity(self.repo)
        ident = R.git(self.repo, "var", "GIT_AUTHOR_IDENT", check=False).rsplit(">", 1)[0] + ">"
        self.state.log(f"git identity for every commit: {secrets_guard.redact(ident)}", milestone=True)
        if not audit.forbidden_terms():
            self.state.log("WARNING: FORBIDDEN_TERMS is not set; the forbidden-name audit checks nothing",
                           milestone=True)

    def final_audit(self) -> None:
        """Scan the tree and the run's commits for forbidden names; the result goes into the trail."""
        try:
            rev = f"{self.base_sha}..HEAD" if self.base_sha else "HEAD"
            findings = audit.audit_repo(self.repo, rev=rev)
            self.state.save_json("audit.json", {"terms": len(audit.forbidden_terms()), "commits": rev,
                                                "findings": findings})
            self.state.log(f"forbidden-name audit: {len(findings)} finding(s)"
                           + (": " + "; ".join(findings[:10]) if findings else ""), milestone=True)
        except Exception as e:
            self.state.log(f"forbidden-name audit failed: {type(e).__name__}: {e}")

    def stage(self, name: str, now: str) -> None:
        self.state.log(f"stage {name}: {now}")
        self.floor.set(stage=name, now=now)

    def _agent(self, role: str, values: dict[str, object]):
        """Every agent call goes through here, so the floor knows when agents are busy."""
        self.floor.agent_started()
        try:
            out = self.agents.run(role, values)
        except AgentError as e:
            if "all models failed" in str(e):
                self.models_down = True
                self.floor.set(status="blocked", now=f"{role}: every model failing ({str(e)[:120]})")
            raise
        finally:
            self.floor.agent_finished()
        if self.models_down and not self.stopped:
            self.models_down = False
            self.floor.set(status="working")
        return out

    def report_tests(self, res: CommandResult | None) -> None:
        if res is None or not res.command:
            return
        passed, failed = parse_counts(res.output)
        if passed is None and failed is None and res.failed_tests:
            failed = len(res.failed_tests)
        self.floor.tests(passed, failed)

    # ------------------------------------------------------------ preflight
    def preflight(self) -> None:
        self.stage("preflight", "Preflight: checking the repo, git identity and delivery mode")
        if not R.is_clean(self.repo):
            raise RuntimeError("Working tree is not clean; commit or stash your changes first.")
        secrets_guard.exclude_secret_files(self.repo)  # .env, keys: never staged by `git add -A`
        self.flow = make_flow(self.repo, self.cfg.pr, self.state.dir / "prs", log=self.state.log)
        self.flow.sync_base()
        self.base_sha = R.head(self.repo)
        self.state.save_json("run.json", {"base_branch": self.flow.base, "base_sha": self.base_sha,
                                          "delivery": self.flow.name})
        self.state.log(f"preflight ok: {self.flow.name} PR flow into '{self.flow.base}' "
                       f"from {self.base_sha[:8]}", milestone=True)
        self.record_environment()
        self.check_identity()
        repo_url = https_repo_url(R.git(self.repo, "remote", "get-url", "origin", check=False))
        if repo_url:
            self.floor.add_link("repo", repo_url)
        if self._issues_arg is True:
            self.issues = (IssueWatcher.for_repo(self.repo, self.state.log) if self.issues_remote == "origin"
                           else IssueWatcher.for_repo(self.repo, self.state.log, remote=self.issues_remote))
        elif isinstance(self._issues_arg, IssueWatcher):
            self.issues = self._issues_arg
        if self.issues:
            existing = self.issues.new_issues()
            if existing:
                self.inp.requirement += ("\n\n## GitHub issues already open (part of this work)\n\n"
                                         + as_change_request(existing))
                self.state.save_text("requirement_with_issues.md", self.inp.requirement)
                for i in existing:
                    self.issue_tasks[i["number"]] = []
                    self.issues.comment(i["number"], "The software factory picked this up as part of the main "
                                        "requirement. Progress: `factory-logs/plan.json` on the base branch.")
            self.state.log(f"issues: watching GitHub issues ({len(existing)} open at start)", milestone=True)

    def record_environment(self) -> None:
        """Tool versions for the trail; warnings for what the JS stack needs. Never fails the run."""
        tools = {"node": "node -v", "pnpm": "pnpm -v", "docker": "docker --version", "git": "git --version"}
        env = {}
        for name, cmd in tools.items():
            try:
                res = run(cmd, self.repo, 30)
                env[name] = res.output.strip().splitlines()[-1] if res.ok and res.output.strip() else "missing"
            except Exception:
                env[name] = "missing"
        self.state.save_json("environment.json", env)
        self.state.log(f"environment: {env}")
        if (self.repo / "package.json").exists():
            major = env["node"].lstrip("v").split(".")[0]
            if not major.isdigit() or int(major) < 22:
                self.state.log(f"WARNING: Node 22+ expected, found {env['node']}", milestone=True)
            if (self.repo / "pnpm-lock.yaml").exists() and env["pnpm"] == "missing":
                self.state.log("WARNING: the repo uses pnpm but pnpm is not installed", milestone=True)

    # ------------------------------------------------------------- discover
    def discover(self) -> None:
        self.state.log("phase 1: discover", milestone=True)
        self.stage("scout", "Scout: finding the stack and the build/test commands")
        profile = self._agent("scout", {
            "FILE_TREE": R.file_tree(self.repo),
            "STACK_HINTS": R.stack_hints(self.repo),
            "KEY_FILES": R.key_files(self.repo),
            "REQUIREMENT": self.inp.requirement,
        })
        cmds = profile["commands"]
        if cmds.get("test_one") and not any(ph in cmds["test_one"] for ph in ("{file}", "{pkg_file}")):
            self.state.log(f"test_one has no {{file}}/{{pkg_file}} placeholder, ignoring it: {cmds['test_one']}")
            cmds["test_one"] = ""
        self.profile = profile
        self.state.save_json("repo_profile.json", profile)
        self.state.add_assumptions("scout", profile.get("assumptions"))
        self.skip_private_packages(cmds)
        self.use_hosted_db(cmds)

        t = self.cfg.command_timeout_s
        self.stage("baseline", "Baseline: running install, build, lint and tests before any change")
        for name in ("install", "db_setup", "build", "typecheck", "lint", "test_all"):
            res = run(cmds.get(name, ""), self.repo, t)
            self.baseline[name] = res.to_dict()
            self.state.log(f"baseline {name}: {res.summary()}")
            if name == "test_all":
                self.report_tests(res)
        self.state.save_json("baseline.json", self.baseline)
        self.setup_browser()
        self.ui_rules = R.ui_rules(self.repo)
        if self.ui_rules:
            self.state.save_text("ui_rules.md", self.ui_rules)
            self.state.log("found UI library rules for agents; every planner/builder/reviewer gets them",
                           milestone=True)
        # Installs can create files (venvs, caches, lockfile updates) - keep them out of task commits.
        untracked = R.git(self.repo, "ls-files", "--others", "--exclude-standard", "--directory").splitlines()
        if untracked:
            R.exclude_paths(self.repo, untracked)
            self.state.log(f"excluded {len(untracked)} untracked paths created by install/build: {untracked[:10]}")
        if not R.is_clean(self.repo):
            # Tracked files changed by install (e.g. lockfiles): restore them; nothing lands on the
            # base branch except through a pull request.
            self.state.log("install/build changed tracked files; restoring them")
            R.reset_to(self.repo, R.head(self.repo))
        self.state.log("baseline recorded: " + self.baseline_summary(), milestone=True)

    def use_hosted_db(self, cmds: dict) -> None:
        """With DATABASE_URL set (a hosted Postgres), skip the Docker steps of db_setup."""
        changed = hosted_db.apply(self.repo, cmds)
        if changed:
            before, after = changed
            self.state.save_json("repo_profile.json", self.profile)
            self.state.log(f"hosted database: db_setup `{before}` -> `{after or '(off)'}`", milestone=True)
            self.state.add_decision("A hosted database is configured: does the run need Docker?",
                                    "No: use DATABASE_URL and leave out the Docker steps of db_setup", "factory")
        elif "docker" in (cmds.get("db_setup") or "") and not hosted_db.configured():
            self.state.log("WARNING: db_setup needs Docker. To use a hosted Postgres instead, set DATABASE_URL "
                           "and TEST_DATABASE_URL in the factory's .env", milestone=True)

    def skip_private_packages(self, cmds: dict) -> None:
        """A private registry with no token here must not stop the run: leave out the workspace packages
        that need it, so the rest still installs, builds and tests. Recorded as a factory decision."""
        try:
            self.private = private_deps.detect(self.repo)
        except Exception as e:  # never let this check fail the run
            self.state.log(f"private registry check skipped: {type(e).__name__}: {e}")
            return
        if not self.private.active:
            return
        changes = private_deps.apply(self.repo, cmds, self.private)
        self.state.save_json("repo_profile.json", self.profile)
        for name, (before, after) in changes.items():
            self.state.log(f"private registry: {name}: `{before}` -> `{after or '(off)'}`")
        scopes = ", ".join(sorted(self.private.scopes))
        self.state.add_decision(
            f"No registry token for {scopes}: how should the workspace be installed?",
            f"Leave out {', '.join(self.private.excluded)}; install, build and test "
            f"{', '.join(self.private.kept) or 'the rest'}"
            + ("; browser checks off (the web app needs the private library)" if self.private.excluded_web else ""),
            "factory",
            "The token is optional for a run. Without it the whole install would fail, so nothing could be "
            "tested. Code in the left-out packages is still written against the real library.")

    def setup_browser(self) -> None:
        cmds = self.profile.get("commands", {})
        serve, url = (cmds.get("serve") or "").strip(), (cmds.get("web_url") or "").strip()
        toolbox = getattr(getattr(self.agents, "agent", None), "toolbox", None)
        if not (serve and url.startswith("http") and toolbox is not None):
            self.state.log("browser checks off (no serve command / web URL, or not the open-model backend)")
            return
        toolbox.browser = Browser(self.repo, [serve], url, self.state.dir / "screenshots", log=self.state.log)
        self.state.log(f"browser checks on: `{serve}` -> {url}", milestone=True)

    def browser_smoke(self, task: dict, start_sha: str) -> str:
        """A real-browser check for every task that touches the UI: open the app, screenshot it
        (factory-logs/screenshots/), report page errors. Never blocks the task; a check that can't run
        is logged as skipped, with the reason."""
        changed = R.changed_files(self.repo, start_sha)
        if not any(is_ui_file(f) for f in changed):
            return "Browser check: not a UI change."
        toolbox = getattr(getattr(self.agents, "agent", None), "toolbox", None)
        browser = getattr(toolbox, "browser", None)
        record = {"task": task["id"], "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        if browser is None:
            record.update(result="skipped", reason="no serve command / web URL found, or not the open-model backend")
        else:
            self.floor.set(now=f"{task['id']} checks: real browser")
            try:
                out = browser.check("/")
                head = out.splitlines()[0]
                errors = next((l for l in out.splitlines() if l.startswith("console errors:")), "")
                shot = next((l.split(": ", 1)[1] for l in out.splitlines() if l.startswith("screenshot:")), "")
                record.update(result="passed" if "PASSED" in head and errors.endswith("none") else "problems",
                              detail=errors, screenshot=shot.replace(".factory/", LOGS_DIR + "/"))
            except Exception as e:  # Chromium missing, server not starting: say so, don't fail the task
                record.update(result="skipped", reason=f"{type(e).__name__}: {str(e)[:300]}")
        self.browser_checks.append(record)
        self.state.save_json("browser_checks.json", self.browser_checks)
        line = (f"Browser check: {record['result']}"
                + (f" ({record.get('reason') or record.get('detail')})" if record["result"] != "passed" else "")
                + (f", screenshot `{record['screenshot']}`" if record.get("screenshot") else ""))
        self.state.log(f"{task['id']} {line}", milestone=True)
        return line

    def stop_servers(self) -> None:
        toolbox = getattr(getattr(self.agents, "agent", None), "toolbox", None)
        if toolbox is not None and getattr(toolbox, "browser", None) is not None:
            try:
                toolbox.browser.stop()
            except Exception as e:
                self.state.log(f"could not stop the app servers: {e}")

    def baseline_summary(self) -> str:
        parts = []
        for name in ("install", "db_setup", "build", "typecheck", "lint", "test_all"):
            b = self.baseline.get(name) or {}
            if not b.get("command"):
                continue
            ok = "pass" if b.get("exit_code") == 0 else ("timeout" if b.get("timed_out") else "FAIL")
            parts.append(f"{name}={ok}")
        return ", ".join(parts) or "no commands"

    def baseline_failures(self) -> str:
        lines = []
        for name in ("build", "typecheck", "lint", "test_all"):
            b = self.baseline.get(name) or {}
            if b.get("command") and b.get("exit_code") != 0:
                tests = b.get("failed_tests") or []
                lines.append(f"{name} (`{b['command']}`) already failing"
                             + (": " + ", ".join(tests[:50]) if tests else "") )
                if not tests:
                    lines.append(R.tail_lines(b.get("output", ""), 30))
        if self.private.active:
            lines.append(self.private.note())
        return "\n".join(lines) or "(none: everything passed before we started)"

    # ----------------------------------------------------------------- plan
    def make_plan(self) -> None:
        self.state.log("phase 2: plan", milestone=True)
        self.stage("plan", "Planner: splitting the requirement into tasks")
        raw = self._agent("planner", self.planner_values())
        answered = self.ask_open_questions(raw.get("open_questions") or [])
        if answered:
            # A human changed a default: plan again with the answers as part of the requirement.
            self.inp.requirement += "\n\n## Clarifications from the product owner\n\n" + "\n".join(
                f"- Q: {q}\n  A: {a}" for q, a in answered)
            self.state.save_text("requirement_clarified.md", self.inp.requirement)
            self.stage("plan", "Planner: re-planning with the human's answers")
            try:
                raw = self._agent("planner", self.planner_values())
            except AgentError as e:
                self.state.log(f"re-plan with answers failed, keeping the first plan: {e}", milestone=True)
        raw.pop("open_questions", None)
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
        d = plan["design"]
        self.stage("design", f"Design: {len(d['api'])} endpoints, {len(d['data_model'])} data changes, "
                             f"{len(d['ui'])} UI parts; every task follows this contract")
        self.save_design()

    def save_design(self) -> None:
        self.state.save_text("design.md", P.design_md(self.plan))

    def planner_values(self) -> dict[str, object]:
        rel = [p for p in self.profile.get("relevant_files", []) if isinstance(p, str)]
        return {
            "REQUIREMENT": self.inp.requirement,
            "CODE_STANDARDS": self.inp.standards or "(none given)",
            "REPO_PROFILE": json.dumps(self.profile, indent=2),
            "RELEVANT_FILE_CONTENTS": R.files_contents(self.repo, rel[:15], self.cfg.max_prompt_file_chars),
            "BASELINE_FAILURES": self.baseline_failures(),
            "UI_RULES": self.ui_rules or "(none found)",
        }

    def ask_open_questions(self, questions: list) -> list[tuple[str, str]]:
        """Ask the planner's questions. Returns the ones a human answered (question, answer)."""
        answered = []
        for q in questions[:3]:
            if not isinstance(q, dict) or not str(q.get("question", "")).strip():
                continue
            default = str(q.get("default_answer", "")).strip() or "(planner's choice)"
            answer, by_human = self.human.ask(q["question"].strip(), default, str(q.get("why", "")).strip())
            if by_human and answer.strip().lower() not in (default.lower(), "ok", "yes", "default"):
                answered.append((q["question"].strip(), answer))
        return answered

    def save_plan(self) -> None:
        self.state.save_json("plan.json", self.plan)
        tasks = self.plan.get("tasks", [])
        self.floor.progress(sum(t.get("status") == "done" for t in tasks), len(tasks))

    # ----------------------------------------------------------- build loop
    def build_loop(self) -> None:
        self.state.log("phase 3: build", milestone=True)
        while True:
            self.check_change_request()
            self.check_issues()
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
        assert self.flow is not None
        branch = branch_name("feat", tid, task["title"])
        self.state.log(f"{tid} start: {task['title']} (branch {branch})", milestone=True)
        start_sha = self.flow.start(branch)
        self.current_branch = branch
        try:
            self.stage("build", f"{tid} build: {task['title']}")
            build = self._agent("builder", self.builder_values(task, feedback=""))
            self.state.add_assumptions(f"builder {tid}", build.get("assumptions"))
            outside = build.get("files_outside_plan", [])
            ensure_log = self.ensure_green(task, start_sha)
            ensure_log.append(self.browser_smoke(task, start_sha))

            self.stage("review", f"{tid} review: AI code review of the diff")
            review = self._agent("review_task", self.review_values(task, start_sha, outside))
            changes = review.get("required_changes", [])
            blocking = [c for c in changes if c.get("severity") == "blocking"]
            minor = [c for c in changes if c.get("severity") != "blocking"]
            title = f"feat({tid}): {task['title']}"
            refs = "".join(f"\nRefs {self.issue_ref(n)}" for n in task.get("issues", []))
            if R.commit_all(self.repo, f"{title}\n\nCovers: {', '.join(task.get('covers', []))}{refs}",
                            log=self.state.log) is None:
                if review.get("verdict") == "changes_requested":
                    raise TaskFailed("Builder made no changes.")
                # An earlier task already did this one (checks and review passed on the unchanged
                # code). Count it as done so the tasks that depend on it still run.
                self.flow.abandon(branch, start_sha)
                self.current_branch = ""
                task["status"] = "done"
                task["notes"] = ["No changes needed: earlier tasks already cover this one; "
                                 "tests and the review passed on the existing code."]
                self.state.log(f"{tid} done without changes: already covered by earlier tasks",
                               milestone=True)
                self.save_plan()
                return

            round_note = ""
            if review.get("verdict") == "changes_requested" and blocking:
                self.state.log(f"{tid} review requested {len(blocking)} blocking changes")
                round_note = self.review_round(task, blocking)
            task["notes"] = [f"minor review note: {c['file']}: {c['change']}" for c in minor]

            body = self.pr_body(task, outside, ensure_log, start_sha, review, round_note)
            comment = self.review_comment(review, round_note)
            self.commit_logs(f"chore(factory): logs up to {tid}")
            self.stage("pull-request", f"{tid} deliver: {self.flow.name} merge of {branch}")
            done = self.flow.deliver(branch, title, body, comment)
            self.current_branch = ""
            task["status"] = "done"
            task["commit"] = done.merge_sha
            task["pr"] = done.pr_url
            self.state.log(f"{tid} merged: {done.pr_url} ({done.merge_sha[:8]})", milestone=True)
            self.save_plan()
            self.floor.add_link(f"pr-{tid}", done.pr_url)
            self.floor.artifact(f"{tid} merged: {task['title']}", done.pr_url)
            if self.issues:
                for n in task.get("issues", []):
                    self.issues.comment(n, f"{tid} ({task['title']}) is merged into `{self.flow.base}`: "
                                           f"{done.merge_sha[:10]}.")
        except (TaskFailed, AgentError, R.GitError, DeliveryError) as e:
            self.flow.abandon(branch, start_sha)
            self.current_branch = ""
            task["status"] = "blocked"
            task["blocked_reason"] = str(e)[:500]
            self.state.log(f"{tid} blocked: {task['blocked_reason']}", milestone=True)
            self.floor.set(now=f"{tid} blocked, moving on: {task['blocked_reason']}")
        finally:
            self.stop_servers()

    def commit_logs(self, message: str) -> None:
        """Copy .factory/ into factory-logs/ and commit only that folder. Never fails the run."""
        try:
            dest = self.repo / LOGS_DIR
            shutil.copytree(self.state.dir, dest, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns("*.tmp"))
            n = secrets_guard.redact_tree(dest)
            if n:
                self.state.log(f"redacted secret values in {n} file(s) under {LOGS_DIR}/")
            R.git(self.repo, "add", "--", LOGS_DIR)
            R.commit_staged(self.repo, message, log=self.state.log)
        except Exception as e:
            self.state.log(f"could not commit {LOGS_DIR}/: {e}")

    def review_round(self, task: dict, blocking: list[dict]) -> str:
        """One round of review changes as a follow-up commit. Dropped if it breaks the checks."""
        sha = R.head(self.repo)
        feedback = "\n".join(f"- {c['file']}: {c['change']} (why: {c['why']})" for c in blocking)
        self.floor.set(now=f"{task['id']} review: applying {len(blocking)} blocking review changes")
        try:
            self._agent("builder", self.builder_values(task, feedback=feedback))
            self.ensure_green(task, sha)
        except (TaskFailed, AgentError) as e:
            R.reset_to(self.repo, sha)
            task.setdefault("notes", []).append(f"review changes not applied: {e}")
            self.state.log(f"{task['id']} review round failed, keeping pre-review commit: {e}")
            return f"Review round failed and was dropped: {e}"
        R.commit_all(self.repo, f"fix({task['id']}): address review feedback\n\n{feedback}", log=self.state.log)
        return "Blocking review points were addressed in a follow-up commit:\n" + feedback

    def pr_body(self, task: dict, outside: list, checks_log: list[str], start_sha: str,
                review: dict | None = None, round_note: str = "") -> str:
        files = R.git(self.repo, "diff", "--stat", start_sha, "HEAD")
        crit = "\n".join(f"- [x] {c}" for c in task.get("acceptance_criteria", []))
        out = "\n".join(f"- `{o.get('path')}`: {o.get('reason')}" for o in outside) or "None."
        checks = "\n".join(f"- {c}" for c in checks_log) or "- (no test commands available)"
        points = {p["id"]: p.get("text", "") for p in self.plan.get("requirement_points", []) if "id" in p}
        covers = "\n".join(f"- **{c}**: {points.get(c, '')}" for c in task.get("covers", [])) or "- (none listed)"
        refs = "".join(f"\nRefs {self.issue_ref(n)}" for n in task.get("issues", []))
        return secrets_guard.redact(
            f"## Summary\n{task.get('description', '')}\n\n"
            f"Task **{task['id']}** · priority {task.get('priority', '-')}\n\n"
            f"## Requirement points covered\n{covers}\n\n"
            f"## Acceptance criteria\n{crit or '- (none listed)'}\n\n"
            f"## Coding standards\n{self.standards_section(review or {}, round_note)}\n\n"
            f"## Tests\n{task.get('tests', '')}\n\nChecks run before opening this PR:\n{checks}\n\n"
            f"## Files outside the plan\n{out}\n\n"
            f"## Changes\n```\n{files}\n```\n"
            f"{refs}\n\n"
            "_Opened automatically by the software factory._"
        )

    def issue_ref(self, number: int) -> str:
        """#12, or owner/repo#12 when the issues live in another repository (e.g. the upstream one)."""
        slug = getattr(self.issues, "slug", "") if self.issues else ""
        origin = R.github_slug(R.git(self.repo, "remote", "get-url", "origin", check=False))
        return f"{slug}#{number}" if slug and origin and slug.lower() != origin.lower() else f"#{number}"

    def standards_section(self, review: dict, round_note: str) -> str:
        """What this PR was checked against, and how: only claims the run can back up."""
        cmds = self.profile.get("commands", {})
        source = ("the organizers' code standards (given to the builder and the reviewer)" if self.inp.standards
                  else "the repository's own conventions found by the scout")
        lines = [f"- Standards used: {source}."]
        conv = [c for c in self.profile.get("conventions", []) if isinstance(c, str)][:6]
        if conv:
            lines.append("- Repository conventions followed: " + "; ".join(conv) + ".")
        for name in ("lint", "typecheck"):
            base = self.baseline.get(name) or {}
            if cmds.get(name):
                state = ("passed before merge" if base.get("exit_code") == 0
                         else "already failing before the run, so not used as a gate")
                lines.append(f"- {name.capitalize()} `{cmds[name]}`: {state}.")
        if self.ui_rules:
            lines.append("- UI library rules shipped with the installed packages were given to the builder and "
                         "the reviewer.")
        changes = review.get("required_changes", [])
        blocking = sum(c.get("severity") == "blocking" for c in changes)
        verdict = review.get("verdict", "?")
        lines.append(f"- Separate AI reviewer verdict: **{verdict}** ({blocking} blocking, "
                     f"{len(changes) - blocking} minor points; the full review is a comment on this PR).")
        if round_note:
            lines.append("- " + round_note.splitlines()[0])
        return "\n".join(lines)

    @staticmethod
    def review_comment(review: dict, round_note: str) -> str:
        lines = [f"### AI code review: **{review.get('verdict', '?')}**"]
        for c in review.get("required_changes", []):
            lines.append(f"- **{c.get('severity')}** `{c.get('file')}`: {c.get('change')} ({c.get('why')})")
        if len(lines) == 1:
            lines.append("No issues found.")
        if round_note:
            lines += ["", round_note]
        return "\n".join(lines)

    # -------------------------------------------------------------- checks
    def checks(self, task: dict, start_sha: str = "") -> CommandResult | None:
        """Run the dependency check, build, lint, the task's tests and the full suite. Returns the
        first failure."""
        self.passed_checks: list[str] = []
        cmds = self.profile["commands"]
        t = self.cfg.command_timeout_s
        if start_sha:
            missing = deps.undeclared_imports(self.repo, R.changed_files(self.repo, start_sha))
            if missing:
                self.state.log(f"{task['id']} undeclared packages: {missing}")
                return CommandResult(command="dependency check (imports vs package.json)", exit_code=1,
                                     seconds=0.0, output=deps.describe(missing))
        for name in ("build", "typecheck", "lint"):
            base = self.baseline.get(name) or {}
            if cmds.get(name) and base.get("exit_code") == 0:
                self.floor.set(now=f"{task['id']} checks: {name}")
                res = run(cmds[name], self.repo, t)
                if not res.ok:
                    return res
                self.passed_checks.append(res.summary())
        if cmds.get("test_one"):
            for f in task.get("test_files", []):
                if (self.repo / f).exists():
                    self.floor.set(now=f"{task['id']} checks: test {f}")
                    res = run(self.test_one_command(cmds["test_one"], f), self.repo, t)
                    self.state.log(f"{task['id']} test_one {f}: {res.summary()}")
                    if not res.ok and self.db_unavailable(res):
                        # No database on this machine (db_setup failed before any change): the test can't
                        # run here, which says nothing about the code. Recorded, not fixed in a loop.
                        self.state.log(f"{task['id']} test_one {f}: skipped, no database on this machine")
                        self.passed_checks.append(f"{f}: not run (no database on this machine)")
                        continue
                    if not res.ok:
                        return res
                    self.passed_checks.append(res.summary())
                else:
                    self.state.log(f"{task['id']} planned test file missing: {f}")
        if cmds.get("test_all"):
            self.floor.set(now=f"{task['id']} checks: full test suite")
            res = run(cmds["test_all"], self.repo, t)
            regressed, names = new_failures(self.baseline.get("test_all"), res)
            self.report_tests(res)
            self.state.log(f"{task['id']} test_all: {res.summary()}"
                           + (f" new failures: {names[:10]}" if regressed else ""))
            if regressed:
                return res
            fewer = self.fewer_passing(res)
            if fewer:
                self.state.log(f"{task['id']} {fewer}")
                return CommandResult(command=res.command, exit_code=1, seconds=res.seconds,
                                     output=fewer + "\n\n" + res.output)
            self.passed_checks.append(res.summary() + ("" if res.ok else " (same failures as before the run)"))
        return None

    _DB_DOWN = re.compile(r"password authentication failed|ECONNREFUSED|connect ECONNREFUSED|"
                          r"database \"[^\"]+\" does not exist|role \"[^\"]+\" does not exist|"
                          r"getaddrinfo ENOTFOUND|Connection terminated unexpectedly", re.I)

    def db_unavailable(self, res: CommandResult) -> bool:
        """A test failed only because the database is unreachable, and it was already unreachable
        before the run (db_setup failed in the baseline)."""
        base = self.baseline.get("db_setup") or {}
        return bool(base.get("command") and base.get("exit_code") != 0 and self._DB_DOWN.search(res.output or ""))

    def fewer_passing(self, res: CommandResult) -> str:
        """Existing-tests guard: fewer passing tests than before the run means a test was deleted,
        skipped or broken. Returns the reason, or "" when the count held (or can't be read)."""
        base_passed, _ = parse_counts((self.baseline.get("test_all") or {}).get("output", ""))
        passed, _ = parse_counts(res.output)
        if base_passed and passed is not None and passed < base_passed:
            return (f"Existing-tests guard: {passed} tests pass now, {base_passed} passed before the run. "
                    "A test that existed before was removed, skipped or broken; restore it.")
        return ""

    def test_one_command(self, template: str, rel_file: str) -> str:
        """Fill {file} (repo-relative), {pkg_dir} and {pkg_file} (inside the nearest package)."""
        pkg_dir, pkg_file = R.package_of(self.repo, rel_file)
        return template.replace("{pkg_dir}", pkg_dir).replace("{pkg_file}", pkg_file).replace("{file}", rel_file)

    def ensure_green(self, task: dict, start_sha: str) -> list[str]:
        failure = self.checks(task, start_sha)
        attempts: list[str] = []
        n = 0
        while failure is not None:
            n += 1
            if n > self.cfg.fixer_attempts:
                raise TaskFailed(f"Checks still failing after {self.cfg.fixer_attempts} fix attempts: "
                                 f"{failure.summary()}")
            self.stage("fix", f"{task['id']} fix attempt {n}/{self.cfg.fixer_attempts}: {failure.summary()}")
            fix = self._agent("fixer", {
                "TASK_JSON": P.for_agent(task),
                "DIFF": R.trim(R.diff_since(self.repo, start_sha), self.cfg.max_diff_chars),
                "FAILED_COMMAND": failure.command,
                "ERROR_OUTPUT": failure.output,
                "BASELINE_FAILURES": self.baseline_failures(),
                "ATTEMPT": n,
                "MAX_ATTEMPTS": self.cfg.fixer_attempts,
                "PREVIOUS_ATTEMPTS": "\n".join(attempts) or "(none)",
                "DESIGN": P.design_md(self.plan),
            })
            if fix.get("environment_issue", "").strip():
                raise TaskFailed(f"Environment issue: {fix['environment_issue']}")
            for c in fix.get("test_changes", []):
                self.state.log(f"{task['id']} fixer changed its own test {c.get('path')}: {c.get('reason')}")
            attempts.append(f"Attempt {n}: cause: {fix.get('root_cause')} | fix: {fix.get('fix')} "
                            f"| still failing: {failure.command}")
            failure = self.checks(task, start_sha)
        return [f"{c}" for c in self.passed_checks] + (
            [f"(needed {n} fix attempt{'s' if n != 1 else ''})"] if n else [])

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
            "LINT_COMMAND": " && ".join(c for c in (cmds.get("typecheck"), cmds.get("lint")) if c) or "(none)",
            "TASK_ID": task["id"],
            "UI_RULES": self.ui_rules or "(none found)",
            "DESIGN": P.design_md(self.plan),
        }

    def review_values(self, task: dict, start_sha: str, outside: list) -> dict[str, object]:
        return {
            "TASK_JSON": P.for_agent(task),
            "CODE_STANDARDS": self.inp.standards or "(none given)",
            "CONVENTIONS": "\n".join(f"- {c}" for c in self.profile.get("conventions", [])) or "(none)",
            "FILES_OUTSIDE_PLAN": json.dumps(outside, indent=2) if outside else "(none)",
            "DIFF": R.trim(R.diff_since(self.repo, start_sha), self.cfg.max_diff_chars),
            "UI_RULES": self.ui_rules or "(none found)",
            "DESIGN": P.design_md(self.plan),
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
        self.state.log("change request detected; replanning", milestone=True)
        self.replan(text, "change request file")

    def check_issues(self) -> None:
        if not self.issues:
            return
        new = self.issues.new_issues()
        if not new:
            return
        nums = [i["number"] for i in new]
        self.state.log(f"new GitHub issues {', '.join('#' + str(n) for n in nums)}; replanning", milestone=True)
        ids = self.replan(as_change_request(new), "GitHub issues " + ", ".join(f"#{n}" for n in nums))
        for n in nums:
            self.issue_tasks[n] = list(ids)
            note = (f"Planned as {', '.join(ids)}. Each task is tested, reviewed and merged by the software factory."
                    if ids else "Read by the software factory; no new tasks were needed (see FACTORY.md).")
            self.issues.comment(n, note)
        for t in self.plan["tasks"]:
            if t["id"] in ids:
                t["issues"] = sorted(set(t.get("issues", [])) | set(nums))
        self.save_plan()

    def replan(self, text: str, source: str) -> list[str]:
        """Hand a change (file or issues) to the replanner. Returns the ids of the tasks it added."""
        self.change_request = (self.change_request + "\n\n" + text).strip() if self.change_request else text
        self.state.save_text("change_request.md", self.change_request)
        self.stage("replan", f"Replanner: updating the plan for {source}")
        before = {t["id"] for t in self.plan["tasks"]}
        try:
            new = self._agent("replanner", {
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
            return []
        summary = new.get("change_summary", "")
        merged, notes = P.merge_replan(self.plan, new)
        merged, notes2 = P.repair(merged, max_tasks=self.cfg.max_tasks)
        self.state.add_assumptions("replanner", new.get("assumptions"))
        self.state.add_assumptions("script", notes + notes2)
        self.plan = merged
        self.plan.setdefault("change_summaries", []).append(summary)
        self.save_plan()
        self.save_design()
        self.state.log(f"replanned ({source}): {summary}", milestone=True)
        return [t["id"] for t in self.plan["tasks"] if t["id"] not in before]

    # --------------------------------------------------------- issue watch
    def watch_for_issues(self) -> Path | None:
        """After delivery, keep polling for new issues for `watch_minutes` (never past the deadline
        reserve). Each batch is planned, built and reported like the main work."""
        if not self.issues or self.inp.watch_minutes <= 0:
            return None
        end = time.monotonic() + min(self.inp.watch_minutes * 60, self.clock.remaining() - self.clock.reserve)
        report = None
        self.state.log(f"watching GitHub issues for up to {self.inp.watch_minutes:g} minutes", milestone=True)
        while time.monotonic() < end:
            self.floor.set(stage="replan", now=f"Watching GitHub for new issues "
                                                f"({max(0, int((end - time.monotonic()) // 60))} min left)")
            before = len(self.plan["tasks"])
            self.check_issues()
            if len(self.plan["tasks"]) > before:
                self.build_loop()
                report = self.write_report()
                continue
            time.sleep(min(30.0, max(0.0, end - time.monotonic())))
        return report

    def close_finished_issues(self) -> None:
        if not self.issues:
            return
        by_id = {t["id"]: t for t in self.plan["tasks"]}
        for n, ids in self.issue_tasks.items():
            if n in self.issues_closed or not ids:
                continue
            tasks = [by_id[i] for i in ids if i in by_id]
            if tasks and all(t["status"] == "done" for t in tasks):
                shas = ", ".join(f"{t['id']} {str(t.get('commit', ''))[:10]}" for t in tasks)
                self.issues.close(n, f"Done by the software factory: {shas}. Details in FACTORY.md.")
                self.issues_closed.add(n)

    # ---------------------------------------------------------------- final
    def final_check(self) -> None:
        self.state.log("phase 4: final check", milestone=True)
        self.stage("final-review", "Final review: full test run and requirement coverage check")
        cmd = self.profile.get("commands", {}).get("test_all", "")
        self.final_tests = run(cmd, self.repo, self.cfg.command_timeout_s)
        self.report_tests(self.final_tests)
        self.state.log(f"final tests: {self.final_tests.summary()}", milestone=True)
        try:
            out = self._agent("review_final", self.final_values())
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
        self.stage("final-review", "Final review: test run after the gap tasks")
        self.final_tests = run(cmd, self.repo, self.cfg.command_timeout_s)
        self.report_tests(self.final_tests)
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
            "DESIGN": P.design_md(self.plan) if self.plan else "(no plan)",
            "COVERAGE": json.dumps(self.coverage, indent=2) if self.coverage else "(none)",
            "BASELINE_RESULTS": before,
            "FINAL_RESULTS": self.test_results_text(self.final_tests),
            "GIT_LOG": R.log_oneline(self.repo, self.base_sha) if self.base_sha else "(none)",
            "TIMELINE": timeline or "(none)",
            "ASSUMPTIONS": "\n".join(f"- [{a['source']}] {a['assumption']}" for a in self.state.assumptions) or "(none)",
            "DECISIONS": "\n".join(f"- Q: {d['question']} -> A: {d['answer']} (decided by {d['decided_by']})"
                                   for d in self.state.decisions) or "(no open questions)",
            "HUMAN_INTERVENTIONS": str(self.state.human_interventions()),
            "BROWSER_CHECKS": "\n".join(
                f"- {c['task']}: {c['result']}" + (f" ({c.get('reason') or c.get('detail')})" if c["result"] != "passed" else "")
                + (f", screenshot {c['screenshot']}" if c.get("screenshot") else "")
                for c in self.browser_checks) or "(no UI tasks were checked in a browser)",
            "HOW_IT_WORKS": self.how_it_works(),
            "USAGE": json.dumps(self.state.usage_report() or {"note": "no model calls recorded"}),
        }

    README_START = "<!-- software-factory:start -->"
    README_END = "<!-- software-factory:end -->"

    def update_readme(self) -> None:
        """Add (or refresh) a short section in the target README: what the factory built, how to run
        it, and where its report and trail are. Everything else in the README is left alone."""
        path = self.repo / "README.md"
        current = path.read_text(encoding="utf-8") if path.exists() else ""
        cmds = self.profile.get("commands", {}) if self.profile else {}
        done = [t for t in (self.plan or {}).get("tasks", []) if t.get("status") == "done"]
        lines = [self.README_START, "## Built by the software factory", "",
                 "Features added in the automated run (details, decisions and test results in "
                 "[FACTORY.md](FACTORY.md); the full trail is in [factory-logs/](factory-logs/)):", ""]
        lines += [f"- {t['id']}: {t['title']}" for t in done] or ["- (no task was completed)"]
        run_cmds = [(label, cmds.get(key)) for label, key in (("Install", "install"), ("Database", "db_setup"),
                                                              ("Run", "serve"), ("Test", "test_all"))]
        if any(c for _, c in run_cmds):
            lines += ["", "How to run it:", ""] + [f"- {label}: `{c}`" for label, c in run_cmds if c]
        lines.append(self.README_END)
        block = "\n".join(lines)
        if self.README_START in current and self.README_END in current:
            head, rest = current.split(self.README_START, 1)
            text = head + block + rest.split(self.README_END, 1)[1]
        else:
            text = current.rstrip() + ("\n\n" if current.strip() else "") + block + "\n"
        path.write_text(secrets_guard.redact(text), encoding="utf-8")

    def how_it_works(self) -> str:
        flow = self.flow.name if self.flow else "none"
        models = ", ".join(self.cfg.llm.models[:4]) if self.cfg.backend == "openai" else "Claude Agent SDK"
        return "\n".join([
            "Plain-Python pipeline; only the agent steps use a model. Stages: scout (find stack and commands) -> "
            "baseline (install/build/lint/test before any change) -> planner (requirement points and small tasks, "
            "open questions to a human, or its own defaults when hands-off) -> design (API contract, data model, UI "
            "parts and test strategy that every later agent works to; factory-logs/design.md) -> per task: builder -> checks (build, lint, task tests, full suite) -> "
            "fixer (up to %d attempts) -> separate reviewer agent (blocking points get one rework round) -> "
            "merge -> replanner when a change request or GitHub issue arrives -> final review -> reporter." % self.cfg.fixer_attempts,
            f"Delivery: '{flow}' flow into '{self.flow.base if self.flow else '-'}'; one branch per task; every "
            f"commit and merge by the factory's own git identity ({self.cfg.git_name}).",
            f"Models: {'an OpenAI-compatible endpoint' if self.cfg.backend == 'openai' else '-'}; "
            f"fallback chain: {models}.",
            "Secrets: .env and key files are never staged; every commit is checked for tokens and for the values "
            "of secret environment variables; factory-logs/ and the report are redacted before they are committed.",
            "Trail: factory-logs/ holds run.log, plan.json, decisions.json, interventions.md, assumptions.json, "
            "timeline.json, baseline.json, browser_checks.json with screenshots/, audit.json and one transcript "
            "per agent call (factory-logs/agents/).",
            "Guards before every merge: packages imported but not declared in package.json go back to the fixer; "
            "fewer passing tests than the baseline blocks the task; a forbidden-name audit checks every commit, "
            "its message and the git identity. Every UI task gets a real-browser check with a screenshot.",
        ])

    def write_fallback_report(self) -> str:
        """Mechanical report (no AI) so a crash or timeout still leaves something honest."""
        v = self.report_values()
        lines = ["# Factory report (automatic fallback)", "",
                 "## Summary",
                 f"Tasks: {P.count(self.plan, 'done')} done, {P.count(self.plan, 'blocked')} blocked, "
                 f"{P.count(self.plan, 'deferred')} deferred, {P.count(self.plan, 'todo')} not started.", "",
                 "## Tasks"]
        for t in self.plan["tasks"]:
            extra = t.get("pr", "") or t.get("blocked_reason") or t.get("deferred_reason", "")
            lines.append(f"- {t['id']} [{t['status']}] {t['title']} {('— ' + extra) if extra else ''}")
        lines += ["", "## Test results", f"Before: {v['BASELINE_RESULTS']}", "",
                  f"After: {self.final_tests.summary() if self.final_tests else '(final run not reached)'}",
                  "", "## Commits", "```", str(v["GIT_LOG"]), "```",
                  "", "## How the factory works", str(v["HOW_IT_WORKS"]),
                  "", "## Decisions", str(v["DECISIONS"]),
                  "", f"Human interventions: {v['HUMAN_INTERVENTIONS']} (factory-logs/interventions.md)",
                  "", "## Browser checks", str(v["BROWSER_CHECKS"]),
                  "", "## Assumptions", str(v["ASSUMPTIONS"]),
                  "", "## Timeline", str(v["TIMELINE"])]
        text = "\n".join(lines) + "\n"
        self.state.save_text("REPORT.fallback.md", text)
        return text

    def write_report(self) -> Path:
        self.state.log("phase 5: report", milestone=True)
        self.stage("report", "Reporter: writing FACTORY.md")
        self.final_audit()
        self.state.write_interventions()
        fallback = self.write_fallback_report()
        try:
            text = self._agent("reporter", self.report_values())
        except AgentError as e:
            self.state.log(f"reporter failed, using fallback report: {e}")
            text = fallback
        text = secrets_guard.redact(str(text))
        slug = R.github_slug(R.git(self.repo, "remote", "get-url", "origin", check=False))
        if self.pages and slug and self.flow and self.flow.name != "local":
            self.page_url = report_page.pages_url(slug)
            text = text.rstrip() + f"\n\nReport page: {self.page_url}\n"
        out = self.repo / "FACTORY.md"
        if not self.flow:  # preflight failed: leave the report in .factory only
            self.state.save_text("FACTORY.md", str(text))
            self.state.log("report written to .factory/FACTORY.md (nothing delivered)", milestone=True)
            return self.state.dir / "FACTORY.md"
        branch = "docs/factory-report"
        start_sha = self.flow.start(branch)
        out.write_text(str(text).rstrip() + "\n", encoding="utf-8")
        try:
            self.update_readme()
            self.write_report_page(text)
            R.commit_all(self.repo, "docs: add FACTORY.md, the software factory run report", log=self.state.log)
            tokens = f"tokens in/out {self.state.tokens_in}/{self.state.tokens_out}"
            self.state.log(f"report ready. {tokens}", milestone=True)
            self.commit_logs("chore(factory): final logs")
            done = self.flow.deliver(branch, "docs: software factory run report",
                                     "Final report of the automated run: plan, PRs, tests, assumptions "
                                     "and known gaps.\n\n_Opened automatically by the software factory._", "")
            self.state.log(f"report merged: {done.pr_url}", milestone=True)
            self.floor.add_link("report", done.pr_url)
            self.publish_page(slug)
        except (R.GitError, DeliveryError) as e:
            self.state.log(f"could not deliver the report: {e}")
            self.state.save_text("FACTORY.md", str(text))
            self.flow.abandon(branch, start_sha)
        self.close_finished_issues()
        if isinstance(self.flow, PushFlow) and not self.flow.push_base():
            self.state.log(f"WARNING: final push of {self.flow.base} failed; main on GitHub is behind", milestone=True)
        tokens = f"tokens in/out {self.state.tokens_in}/{self.state.tokens_out}"
        cost = f", Claude cost ~${self.state.total_cost_usd:.2f}" if self.state.total_cost_usd else ""
        self.state.log(f"done. {tokens}{cost}", milestone=True)
        return out

    def write_report_page(self, report_md: str) -> None:
        """docs/report/index.html: the run at a glance plus the full report. Never fails the report."""
        try:
            page_dir = self.repo / report_page.PAGE_DIR
            page_dir.mkdir(parents=True, exist_ok=True)
            shots = report_page.copy_screenshots(self.state.dir / "screenshots", page_dir)
            tests = ""
            if self.final_tests and self.final_tests.command:
                passed, failed = parse_counts(self.final_tests.output)
                tests = (f"{passed} passed / {failed or 0} failed" if passed is not None
                         else ("pass" if self.final_tests.ok else "FAIL"))
            origin = R.git(self.repo, "remote", "get-url", "origin", check=False)
            html_text = report_page.render(
                title=self.repo.name, report_md=report_md, plan=self.plan, coverage=self.coverage,
                tests=tests, baseline=self.baseline_summary(), timeline=self.state.timeline,
                decisions=self.state.decisions, repo_url=https_repo_url(origin) if origin else "",
                screenshots=shots, generated=time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
                human_answers=sum(d.get("decided_by") == "human" for d in self.state.decisions))
            (page_dir / "index.html").write_text(secrets_guard.redact(html_text), encoding="utf-8")
        except Exception as e:
            self.state.log(f"could not write the report page: {type(e).__name__}: {e}")

    def publish_page(self, slug: str) -> None:
        """Serve docs/ with GitHub Pages so docs/report/ is a public page. Never fails the run."""
        if not (self.page_url and slug and self.flow):
            return
        err = report_page.enable_pages(slug, self.flow.base, self._gh or self._run_gh)
        if err:
            self.state.log(f"GitHub Pages not turned on ({err}); the page is in {report_page.PAGE_DIR}/ "
                           "in the repository", milestone=True)
            return
        self.state.log(f"report page: {self.page_url} (GitHub Pages builds it in a minute or two)", milestone=True)
        self.floor.add_link("report-page", self.page_url)

    def _run_gh(self, *args: str) -> str:
        import subprocess
        p = subprocess.run(["gh", *args], cwd=self.repo, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=60)
        if p.returncode != 0:
            raise RuntimeError((p.stderr or p.stdout).strip()[:300])
        return p.stdout.strip()

    # ---------------------------------------------------------------- floor
    def done_message(self) -> str:
        tasks = self.plan.get("tasks", [])
        if not tasks:
            return f"stopped before any task: {self.stopped}" if self.stopped else "no tasks planned"
        n = {k: P.count(self.plan, k) for k in ("done", "blocked", "deferred", "todo")}
        parts = [f"{n['done']}/{len(tasks)} tasks merged"]
        parts += [f"{n[k]} {k}" for k in ("blocked", "deferred") if n[k]]
        msg = ", ".join(parts)
        if self.final_tests and self.final_tests.command:
            passed, failed = parse_counts(self.final_tests.output)
            if passed is not None:
                msg += f" · tests {passed} passed / {failed or 0} failed"
            else:
                msg += f" · tests {'pass' if self.final_tests.ok else 'FAIL'}"
        if self.page_url:
            msg += f" · report {self.page_url}"
        if self.stopped:
            msg = f"stopped early ({self.stopped[:80]}); " + msg
        return msg
