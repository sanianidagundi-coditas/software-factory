"""Keep secrets out of everything the factory commits.

Three layers:
- secret files (.env, keys, certificates) are excluded locally so `git add -A` never picks them up;
- every commit is checked first: a secret file that is staged anyway is unstaged, and added lines that
  hold a known secret value or look like a token stop the commit (SecretLeak);
- text the factory writes into the repo (factory-logs/, FACTORY.md, the report page) is redacted first.

The known values come from the environment: every variable whose name says it is a key, token, secret,
password or URL of a service the factory talks to. URL values add their host name too, so an endpoint's
domain never appears in the repo either.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlparse

REDACTED = "[redacted]"

# Local ignore patterns (.git/info/exclude, never committed). Unanchored, so nested copies match too.
EXCLUDE_GLOBS = [".env", ".env.local", ".env.*.local", ".env.development", ".env.production", "*.pem",
                 "*.key", "*.p12", "*.pfx", "id_rsa", "id_ed25519", ".npmrc.local"]

SECRET_FILE = re.compile(
    r"(^|/)(\.env(\.[\w.-]+)?|[^/]+\.(pem|key|p12|pfx)|id_(rsa|dsa|ecdsa|ed25519)|credentials\.json)$")
SAFE_FILE = re.compile(r"(^|/)\.env\.(example|sample|template|dist|test)$")

TOKEN_PATTERNS = {
    "GitHub token": re.compile(r"\b(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b|\bgithub_pat_[A-Za-z0-9_]{40,}\b"),
    "API key (sk-...)": re.compile(r"\bsk-(or-|proj-|ant-)?[A-Za-z0-9_-]{24,}\b"),
    "AWS access key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "Slack token": re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b"),
    "private key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "bearer token": re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{24,}"),
    "token in URL": re.compile(r"https?://[^/\s:@]+:[^/\s@]{12,}@"),
}

# (Not PWD: shells set it to the working directory.)
SECRET_NAME = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|BASE_URL|ENDPOINT|FLOOR_URL)$",
                         re.IGNORECASE)
GENERIC_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "github.com", "api.github.com", "openrouter.ai",
                 "example.com"}
MIN_LEN = 8


class SecretLeak(RuntimeError):
    pass


def secret_values(env: dict[str, str] | None = None) -> list[str]:
    """Values worth hiding, longest first (so a URL is replaced before its host name)."""
    env = dict(os.environ if env is None else env)
    out: set[str] = set()
    for name, value in env.items():
        value = (value or "").strip()
        if not SECRET_NAME.search(name) or len(value) < MIN_LEN:
            continue
        out.add(value)
        if "://" in value:
            host = urlparse(value).hostname or ""
            if host and host not in GENERIC_HOSTS and "." in host:
                out.add(host)
    return sorted(out, key=len, reverse=True)


def redact(text: str, values: list[str] | None = None) -> str:
    for v in secret_values() if values is None else values:
        if v in text:
            text = text.replace(v, REDACTED)
    for pattern in TOKEN_PATTERNS.values():
        text = pattern.sub(REDACTED, text)
    from .audit import scrub  # names that must never be published (FORBIDDEN_TERMS)
    return scrub(text)


TEXT_SUFFIXES = {".md", ".json", ".log", ".txt", ".html", ".yml", ".yaml", ".csv", ".diff"}


def redact_tree(root: Path, values: list[str] | None = None) -> int:
    """Redact every text file under `root` in place. Returns how many files changed."""
    values = secret_values() if values is None else values
    changed = 0
    for p in root.rglob("*"):
        if not p.is_file() or p.suffix.lower() not in TEXT_SUFFIXES:
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        clean = redact(text, values)
        if clean != text:
            p.write_text(clean, encoding="utf-8")
            changed += 1
    return changed


def is_secret_file(path: str) -> bool:
    path = path.replace("\\", "/")
    return bool(SECRET_FILE.search(path)) and not SAFE_FILE.search(path)


def _git(repo: Path, *args: str) -> str:
    p = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    return p.stdout if p.returncode == 0 else ""


def exclude_secret_files(repo: Path) -> None:
    """Add EXCLUDE_GLOBS to .git/info/exclude (local only: the target repo's files are not changed)."""
    exclude = Path(_git(repo, "rev-parse", "--git-path", "info/exclude").strip() or ".git/info/exclude")
    if not exclude.is_absolute():
        exclude = repo / exclude
    exclude.parent.mkdir(parents=True, exist_ok=True)
    current = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    have = set(current.splitlines())
    new = [g for g in EXCLUDE_GLOBS if g not in have]
    if new:
        with exclude.open("a", encoding="utf-8") as f:
            f.write(("" if current.endswith("\n") or not current else "\n") + "\n".join(new) + "\n")


def check_staged(repo: Path, values: list[str] | None = None, log=print) -> None:
    """Run before every commit. Unstages secret files; raises SecretLeak if an added line holds a secret.
    The message names the file and the kind of secret, never the value."""
    values = secret_values() if values is None else values
    for path in [p for p in _git(repo, "diff", "--cached", "--name-only").splitlines() if p]:
        if is_secret_file(path):
            _git(repo, "reset", "-q", "--", path)
            if _git(repo, "ls-files", "--", path).strip():  # tracked already: drop the change, keep the tree clean
                _git(repo, "checkout", "-q", "--", path)
            log(f"secret guard: kept {path} out of the commit (secret file)")
    problems: list[str] = []
    current = ""
    for line in _git(repo, "diff", "--cached", "-U0", "--no-color").splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else line[4:]
            continue
        if not line.startswith("+") or line.startswith("+++"):
            continue
        added = line[1:]
        if any(v in added for v in values):
            problems.append(f"{current}: a value from the environment")
            continue
        for kind, pattern in TOKEN_PATTERNS.items():
            if pattern.search(added):
                problems.append(f"{current}: {kind}")
                break
    if problems:
        uniq = sorted(set(problems))
        raise SecretLeak("secret guard stopped the commit: " + "; ".join(uniq[:10]))
