"""Developer-style delivery: one branch per task, merged before the next starts.

PushFlow (the default with a remote) merges each task branch locally with a --no-ff merge commit made
by the factory's own git identity, then pushes the base branch: every commit on main is the factory's.
GitHubFlow uses the `gh` CLI (push, PR with a structured description, AI review comment, wait for CI,
merge). LocalFlow merges locally and pushes nothing. Each PR description is saved under .factory/prs/.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from . import repo as R
from .audit import scrub_gh_args
from .secrets_guard import redact
from .config import PRConfig


class DeliveryError(RuntimeError):
    pass


@dataclass
class Delivered:
    merge_sha: str
    pr_url: str  # GitHub URL, or the local file holding the PR description


def slug(text: str, n: int = 40) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:n].rstrip("-") or "task"


def branch_name(kind: str, task_id: str, title: str) -> str:
    return f"{kind}/{task_id.lower()}-{slug(title)}"


class LocalFlow:
    name = "local"

    def __init__(self, repo: Path, cfg: PRConfig, prs_dir: Path, log=print):
        self.repo = repo
        self.cfg = cfg
        self.prs_dir = prs_dir
        self.log = log
        self.base = cfg.base_branch or R.git(repo, "rev-parse", "--abbrev-ref", "HEAD")

    # Shared steps -----------------------------------------------------------
    def sync_base(self) -> None:
        R.git(self.repo, "checkout", "-q", self.base)

    def start(self, branch: str) -> str:
        """Fresh branch from the up-to-date base. Returns the start SHA."""
        self.sync_base()
        R.git(self.repo, "branch", "-D", branch, check=False)
        R.git(self.repo, "checkout", "-q", "-b", branch)
        return R.head(self.repo)

    def abandon(self, branch: str, start_sha: str) -> None:
        R.reset_to(self.repo, start_sha)
        self.sync_base()
        R.git(self.repo, "branch", "-D", branch, check=False)

    # Delivery -----------------------------------------------------------------
    def deliver(self, branch: str, title: str, body: str, review_comment: str) -> Delivered:
        self.prs_dir.mkdir(parents=True, exist_ok=True)
        pr_file = self.prs_dir / f"{branch.replace('/', '_')}.md"
        pr_file.write_text(f"# {title}\n\n{body}\n\n---\n\n{review_comment}\n", encoding="utf-8")
        self.sync_base()
        try:
            R.check_merge_identity(self.repo)
            R.git(self.repo, "merge", "-q", "--no-ff", branch, "-m", redact(f"Merge branch '{branch}'\n\n{title}"))
        except R.GitError as e:
            R.git(self.repo, "merge", "--abort", check=False)
            raise DeliveryError(f"local merge failed: {e}") from e
        R.git(self.repo, "branch", "-D", branch, check=False)
        return Delivered(R.head(self.repo), str(pr_file))


class PushFlow(LocalFlow):
    """Local --no-ff merges by the factory's identity, then `git push origin <base>`.

    A failed push never loses work: the merge stays on the local base branch and the next
    delivery (or `push_base()` at the end of the run) pushes it again.
    """
    name = "push"

    def sync_base(self) -> None:
        R.git(self.repo, "checkout", "-q", self.base)
        R.git(self.repo, "pull", "-q", "--no-rebase", "--no-edit", "origin", self.base, check=False)

    def deliver(self, branch: str, title: str, body: str, review_comment: str) -> Delivered:
        done = super().deliver(branch, title, body, review_comment)
        self.push_base()
        return done

    def push_base(self) -> bool:
        try:
            R.git(self.repo, "push", "-q", "origin", f"{self.base}:{self.base}")
            return True
        except R.GitError as first:
            # Someone (e.g. an issue bot) moved origin: merge it in and try once more.
            R.git(self.repo, "pull", "-q", "--no-rebase", "--no-edit", "origin", self.base, check=False)
            try:
                R.git(self.repo, "push", "-q", "origin", f"{self.base}:{self.base}")
                return True
            except R.GitError as e:
                self.log(f"push of {self.base} failed, will retry on the next delivery: {e or first}")
                return False


class GitHubFlow(LocalFlow):
    name = "github"

    def __init__(self, repo: Path, cfg: PRConfig, prs_dir: Path, log=print, gh=None):
        super().__init__(repo, cfg, prs_dir, log)
        self._gh_impl = gh  # injectable for tests

    def gh(self, *args: str, check: bool = True) -> str:
        args = scrub_gh_args(args)
        if self._gh_impl:
            return self._gh_impl(*args)
        p = subprocess.run(["gh", *args], cwd=self.repo, capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        if check and p.returncode != 0:
            raise DeliveryError(f"gh {' '.join(args[:3])} failed: {(p.stderr or p.stdout).strip()[:400]}")
        return (p.stdout or "").strip()

    def sync_base(self) -> None:
        R.git(self.repo, "checkout", "-q", self.base)
        R.git(self.repo, "pull", "-q", "--ff-only", "origin", self.base)

    def deliver(self, branch: str, title: str, body: str, review_comment: str) -> Delivered:
        R.git(self.repo, "push", "-q", "-u", "origin", f"{branch}:{branch}", "--force-with-lease")
        url = self.gh("pr", "create", "--base", self.base, "--head", branch, "--title", title, "--body", body)
        url = url.splitlines()[-1].strip() if url else ""
        self.log(f"opened PR {url}")
        if review_comment:
            self.gh("pr", "comment", url, "--body", review_comment, check=False)

        ok, details = self.wait_for_checks(url)
        if not ok:
            self.gh("pr", "comment", url, "--body",
                    f"Factory: CI checks failed, closing this PR without merging.\n\n```\n{details[:3000]}\n```",
                    check=False)
            self.gh("pr", "close", url, "--delete-branch", check=False)
            raise DeliveryError(f"CI checks failed on {url}: {details[:300]}")

        merge_args = ["pr", "merge", url, f"--{self.cfg.merge_method}", "--delete-branch"]
        if self.cfg.merge_method == "squash":
            merge_args += ["--subject", title]
        if self.cfg.admin_merge:
            merge_args.append("--admin")
        try:
            self.gh(*merge_args)
        except DeliveryError as e:
            raise DeliveryError(f"merge refused for {url} (branch protection or conflict?): {e}") from e
        self.sync_base()
        R.git(self.repo, "branch", "-D", branch, check=False)
        merged = self._merge_sha(url) or R.head(self.repo)
        return Delivered(merged, url)

    def wait_for_checks(self, url: str) -> tuple[bool, str]:
        """True when all checks pass, or when the repo reports no checks at all."""
        deadline = time.monotonic() + self.cfg.checks_timeout_s
        time.sleep(5 if not self._gh_impl else 0)  # let CI register the new PR
        while True:
            raw = self.gh("pr", "checks", url, "--json", "name,state,bucket", check=False)
            try:
                checks = json.loads(raw) if raw.startswith("[") else []
            except json.JSONDecodeError:
                checks = []
            if not checks:
                return True, "no checks reported"
            buckets = [c.get("bucket") for c in checks]
            if all(b in ("pass", "skipping") for b in buckets):
                return True, "all checks passed"
            if any(b in ("fail", "cancel") for b in buckets):
                failed = [c["name"] for c in checks if c.get("bucket") in ("fail", "cancel")]
                return False, f"failed checks: {failed}"
            if time.monotonic() > deadline:
                return False, f"checks still pending after {self.cfg.checks_timeout_s}s: {checks}"
            time.sleep(15)

    def _merge_sha(self, url: str) -> str:
        raw = self.gh("pr", "view", url, "--json", "mergeCommit", check=False)
        try:
            return (json.loads(raw).get("mergeCommit") or {}).get("oid", "")
        except (json.JSONDecodeError, AttributeError):
            return ""


def github_available(repo: Path) -> bool:
    url = R.git(repo, "remote", "get-url", "origin", check=False)
    if "github.com" not in url:
        return False
    # Ask GitHub whether the active token works. (`gh auth status` exits non-zero when *any*
    # stored account has a problem, even if the active one is fine.)
    try:
        p = subprocess.run(["gh", "api", "user", "--jq", ".login"], cwd=repo, capture_output=True,
                           text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return p.returncode == 0 and bool(p.stdout.strip())


def make_flow(repo: Path, cfg: PRConfig, prs_dir: Path, log=print) -> LocalFlow:
    if cfg.mode == "local":
        return LocalFlow(repo, cfg, prs_dir, log)
    if cfg.mode == "github":
        if not github_available(repo):
            raise DeliveryError("pr.mode = github, but there is no GitHub 'origin' remote or gh is not logged in.")
        return GitHubFlow(repo, cfg, prs_dir, log)
    if cfg.mode == "push" or R.has_remote(repo):
        if not R.has_remote(repo):
            raise DeliveryError("pr.mode = push, but the repository has no 'origin' remote.")
        return PushFlow(repo, cfg, prs_dir, log)
    log("no remote: using local branches and merge commits, nothing is pushed")
    return LocalFlow(repo, cfg, prs_dir, log)
