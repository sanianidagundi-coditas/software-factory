"""Forbidden-term audit: names that must never appear in what the factory publishes.

The terms come from the environment (FORBIDDEN_TERMS, comma-separated), never from a file in a repo,
so the names themselves are not written anywhere. Matching ignores case.

- Text the factory writes (factory-logs/, FACTORY.md, the report page, commit messages) is scrubbed:
  every match is replaced (see secrets_guard.redact).
- Before every commit: an added line holding a term stops the commit, and so does a git author or
  committer identity holding one, or an identity other than the factory's own.
- At the end of a run, and on demand (`python -m factory.audit [repo]`): the tracked files, every commit
  message and every author/committer name and email in the history are scanned.

Findings never print the term itself, only its number in FORBIDDEN_TERMS ("term #2").
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

REPLACEMENT = "[redacted]"
MIN_LEN = 3


class ForbiddenTerm(RuntimeError):
    pass


def forbidden_terms(env: dict[str, str] | None = None) -> list[str]:
    env = os.environ if env is None else env
    raw = env.get("FORBIDDEN_TERMS", "")
    terms = {t.strip() for t in raw.split(",") if len(t.strip()) >= MIN_LEN}
    return sorted(terms, key=len, reverse=True)


def _label(terms: list[str], term: str) -> str:
    return f"term #{terms.index(term) + 1}"


def _pattern(terms: list[str]) -> re.Pattern | None:
    if not terms:
        return None
    return re.compile("|".join(re.escape(t) for t in terms), re.IGNORECASE)


def found(text: str, terms: list[str] | None = None) -> list[str]:
    """Labels ("term #N") of the terms in `text`."""
    terms = forbidden_terms() if terms is None else terms
    low = text.lower()
    return [_label(terms, t) for t in terms if t.lower() in low]


def scrub(text: str, terms: list[str] | None = None) -> str:
    pat = _pattern(forbidden_terms() if terms is None else terms)
    return pat.sub(REPLACEMENT, text) if pat else text


TEXT_FLAGS = ("--title", "--body", "--subject")


def scrub_gh_args(args: tuple[str, ...]) -> tuple[str, ...]:
    """Scrub (and redact secrets from) the free text given to `gh` (titles, bodies); URLs and other
    arguments are left alone."""
    from .secrets_guard import redact
    out = list(args)
    for i in range(1, len(out)):
        if out[i - 1] in TEXT_FLAGS:
            out[i] = redact(out[i])
    return tuple(out)


def _git(repo: Path, *args: str) -> str:
    p = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    return p.stdout if p.returncode == 0 else ""


def check_identity(repo: Path, expected_email: str = "", terms: list[str] | None = None) -> None:
    """Raise ForbiddenTerm if the identity the next commit would use holds a term, or (when
    `expected_email` is given) is not the factory's own."""
    terms = forbidden_terms() if terms is None else terms
    for var in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
        ident = _git(repo, "var", var).strip()
        hits = found(ident, terms)
        if hits:
            raise ForbiddenTerm(f"audit stopped the commit: the git {var.split('_')[1].lower()} identity "
                                f"holds {', '.join(hits)}")
        if expected_email and f"<{expected_email}>" not in ident:
            raise ForbiddenTerm(f"audit stopped the commit: the git {var.split('_')[1].lower()} is not the "
                                f"factory's own identity ({expected_email})")


def check_staged(repo: Path, terms: list[str] | None = None) -> None:
    """Raise ForbiddenTerm if an added line in the staged diff holds a term."""
    terms = forbidden_terms() if terms is None else terms
    if not terms:
        return
    problems: set[str] = set()
    current = ""
    for line in _git(repo, "diff", "--cached", "-U0", "--no-color").splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else line[4:]
            continue
        if line.startswith("+") and not line.startswith("+++"):
            for h in found(line[1:] + " " + current, terms):
                problems.add(f"{current}: {h}")
    if problems:
        raise ForbiddenTerm("audit stopped the commit: " + "; ".join(sorted(problems)[:10]))


def audit_repo(repo: Path, terms: list[str] | None = None, rev: str = "--all") -> list[str]:
    """Scan tracked files (names and contents), commit messages and identities. Returns findings."""
    terms = forbidden_terms() if terms is None else terms
    out: list[str] = []
    for t in terms:
        label = _label(terms, t)
        files = _git(repo, "grep", "-I", "-i", "-l", "-F", "-e", t).splitlines()
        out += [f"file {f}: {label}" for f in files if f]
        out += [f"file name {f}: {label}" for f in _git(repo, "ls-files").splitlines() if t.lower() in f.lower()]
    log = _git(repo, "log", rev, "--format=%H%x1f%an <%ae>%x1f%cn <%ce>%x1f%B%x1e")
    for rec in log.split("\x1e"):
        parts = rec.strip().split("\x1f")
        if len(parts) < 4:
            continue
        sha, author, committer, body = parts[0][:8], parts[1], parts[2], parts[3]
        for what, text in (("author", author), ("committer", committer), ("message", body)):
            for h in found(text, terms):
                out.append(f"commit {sha} {what}: {h}")
    return out


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    repo = Path(args[0] if args else ".").resolve()
    terms = forbidden_terms()
    if not terms:
        print("FORBIDDEN_TERMS is not set (comma-separated names to look for); nothing to check.")
        return 2
    findings = audit_repo(repo, terms)
    for f in findings:
        print(f)
    print(f"{len(findings)} finding(s) for {len(terms)} term(s) in {repo.name}")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
