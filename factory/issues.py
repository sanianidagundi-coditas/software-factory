"""New stories as GitHub issues: read open issues with `gh`, hand new ones to the replanner,
comment on progress and close them once every task for them is merged.

Issue text is data from outside: it goes to the replanner as a change request, never as instructions
to the script. Any `gh` failure is logged once and the run carries on without issues.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Callable

from . import repo as R
from .audit import scrub_gh_args

MAX_BODY = 6000


class IssueWatcher:
    def __init__(self, repo: Path, log: Callable[[str], None] = print,
                 gh: Callable[..., str] | None = None, slug: str = ""):
        self.repo = repo
        self.log = log
        self._gh_impl = gh  # injectable for tests
        self.slug = slug  # owner/repo to watch; '' = the repo gh picks for the clone
        self.seen: set[int] = set()
        self.enabled = True
        self._warned = False

    @classmethod
    def for_repo(cls, repo: Path, log=print, remote: str = "origin") -> "IssueWatcher | None":
        url = R.git(repo, "remote", "get-url", remote, check=False)
        slug = R.github_slug(url)
        if not slug:
            return None
        return cls(repo, log, slug=slug)

    def gh(self, *args: str) -> str:
        args = scrub_gh_args(args)
        if self.slug:
            args = (*args, "-R", self.slug)
        if self._gh_impl:
            return self._gh_impl(*args)
        p = subprocess.run(["gh", *args], cwd=self.repo, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=60)
        if p.returncode != 0:
            raise RuntimeError((p.stderr or p.stdout).strip()[:300])
        return (p.stdout or "").strip()

    def open_issues(self) -> list[dict]:
        if not self.enabled:
            return []
        try:
            raw = self.gh("issue", "list", "--state", "open", "--limit", "100",
                          "--json", "number,title,body,labels,createdAt")
            issues = json.loads(raw or "[]")
        except Exception as e:
            if not self._warned:
                self.log(f"issues: cannot read GitHub issues ({e}); carrying on without them")
                self._warned = True
            return []
        return sorted((i for i in issues if isinstance(i.get("number"), int)), key=lambda i: i["number"])

    def new_issues(self) -> list[dict]:
        """Open issues not seen before, oldest first. Marks them seen."""
        fresh = [i for i in self.open_issues() if i["number"] not in self.seen]
        self.seen.update(i["number"] for i in fresh)
        return fresh

    def comment(self, number: int, text: str) -> None:
        try:
            self.gh("issue", "comment", str(number), "--body", text)
        except Exception as e:
            self.log(f"issues: could not comment on #{number}: {e}")

    def close(self, number: int, text: str) -> None:
        try:
            self.gh("issue", "close", str(number), "--comment", text)
        except Exception as e:
            self.log(f"issues: could not close #{number}: {e}")


def as_change_request(issues: list[dict]) -> str:
    parts = []
    for i in issues:
        labels = ", ".join(l.get("name", "") for l in i.get("labels") or [] if isinstance(l, dict))
        body = (i.get("body") or "").strip()
        if len(body) > MAX_BODY:
            body = body[:MAX_BODY] + "\n... [trimmed]"
        parts.append(f"### GitHub issue #{i['number']}: {i.get('title', '').strip()}"
                     + (f"\nLabels: {labels}" if labels else "") + f"\n\n{body or '(no description)'}")
    return "\n\n".join(parts)
