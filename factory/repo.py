"""Repository inspection and git helpers (no AI)."""

from __future__ import annotations

import subprocess
from pathlib import Path

SKIP_DIRS = {
    ".git", ".factory", "node_modules", ".venv", "venv", "env", "__pycache__", "dist", "build",
    "target", ".next", ".nuxt", "coverage", ".idea", ".vscode", ".gradle", ".mypy_cache",
    ".pytest_cache", ".tox", "vendor", "bin", "obj",
}

# marker file -> hint
MARKERS = {
    "package.json": "Node.js (npm/yarn/pnpm; check lockfile)",
    "package-lock.json": "npm",
    "yarn.lock": "yarn",
    "pnpm-lock.yaml": "pnpm",
    "bun.lockb": "bun",
    "tsconfig.json": "TypeScript",
    "pyproject.toml": "Python (pyproject)",
    "requirements.txt": "Python (pip requirements)",
    "setup.py": "Python (setuptools)",
    "Pipfile": "Python (pipenv)",
    "poetry.lock": "Python (poetry)",
    "uv.lock": "Python (uv)",
    "pytest.ini": "pytest",
    "tox.ini": "tox",
    "go.mod": "Go modules",
    "Cargo.toml": "Rust (cargo)",
    "pom.xml": "Java (Maven)",
    "build.gradle": "JVM (Gradle)",
    "build.gradle.kts": "Kotlin/JVM (Gradle)",
    "Gemfile": "Ruby (bundler)",
    "composer.json": "PHP (composer)",
    "mix.exs": "Elixir (mix)",
    "Makefile": "make targets",
    "Dockerfile": "Docker",
    "docker-compose.yml": "docker compose services",
    ".github/workflows": "GitHub Actions CI",
    ".gitlab-ci.yml": "GitLab CI",
    "Jenkinsfile": "Jenkins CI",
}

KEY_FILE_NAMES = [
    "README.md", "README.rst", "README", "CONTRIBUTING.md", "package.json", "pyproject.toml",
    "setup.cfg", "pytest.ini", "tox.ini", "Makefile", "go.mod", "Cargo.toml", "pom.xml",
    "build.gradle", "build.gradle.kts", "composer.json", "Gemfile", ".gitlab-ci.yml", "Jenkinsfile",
]


def trim(text: str, max_chars: int, *, keep: str = "head") -> str:
    if len(text) <= max_chars:
        return text
    note = f"\n... [trimmed {len(text) - max_chars} chars] ...\n"
    if keep == "tail":
        return note + text[-max_chars:]
    return text[:max_chars] + note


def tail_lines(text: str, n: int = 150) -> str:
    lines = text.splitlines()
    if len(lines) <= n:
        return text
    return f"... [{len(lines) - n} earlier lines trimmed]\n" + "\n".join(lines[-n:])


def file_tree(repo: Path, max_entries: int = 400) -> str:
    out: list[str] = []

    def walk(d: Path, depth: int) -> None:
        try:
            entries = sorted(d.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
        except OSError:
            return
        for p in entries:
            if len(out) >= max_entries:
                return
            if p.name in SKIP_DIRS and p.is_dir():
                continue
            rel = p.relative_to(repo).as_posix()
            out.append(("  " * depth) + (rel.split("/")[-1] + ("/" if p.is_dir() else "")))
            if p.is_dir():
                walk(p, depth + 1)

    walk(repo, 0)
    if len(out) >= max_entries:
        out.append(f"... (truncated at {max_entries} entries)")
    return "\n".join(out)


def stack_hints(repo: Path) -> str:
    hints = [f"- {m}: {h}" for m, h in MARKERS.items() if (repo / m).exists()]
    return "\n".join(hints) or "- (no known marker files found)"


def key_files(repo: Path, max_chars_each: int = 4000, max_total: int = 24000) -> str:
    paths = [repo / n for n in KEY_FILE_NAMES if (repo / n).is_file()]
    wf = repo / ".github" / "workflows"
    if wf.is_dir():
        paths += sorted(wf.glob("*.y*ml"))[:3]
    parts: list[str] = []
    total = 0
    for p in paths:
        body = trim(read_text(p), max_chars_each)
        block = f"===== {p.relative_to(repo).as_posix()} =====\n{body}\n"
        if total + len(block) > max_total:
            parts.append("... (more key files omitted)")
            break
        parts.append(block)
        total += len(block)
    return "\n".join(parts) or "(none found)"


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return f"(could not read: {e})"


def files_contents(repo: Path, rels: list[str], max_chars_each: int, max_total: int = 60000) -> str:
    parts: list[str] = []
    total = 0
    for rel in rels:
        p = (repo / rel).resolve()
        if repo.resolve() not in p.parents and p != repo.resolve():
            continue  # outside the repo
        if not p.is_file():
            parts.append(f"===== {rel} =====\n(does not exist yet)\n")
            continue
        block = f"===== {rel} =====\n{trim(read_text(p), max_chars_each)}\n"
        if total + len(block) > max_total:
            parts.append(f"===== {rel} =====\n(omitted to save space; open it yourself)\n")
            continue
        parts.append(block)
        total += len(block)
    return "\n".join(parts) or "(no files)"


# --- git --------------------------------------------------------------------

class GitError(RuntimeError):
    pass


def git(repo: Path, *args: str, check: bool = True) -> str:
    p = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    if check and p.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {p.stderr.strip() or p.stdout.strip()}")
    return p.stdout.strip()


def is_git_repo(repo: Path) -> bool:
    return git(repo, "rev-parse", "--is-inside-work-tree", check=False) == "true"


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD")


def is_clean(repo: Path) -> bool:
    return git(repo, "status", "--porcelain") == ""


def exclude_paths(repo: Path, patterns: list[str]) -> None:
    """Add patterns to .git/info/exclude (local ignore, never committed)."""
    exclude = Path(git(repo, "rev-parse", "--git-path", "info/exclude"))
    if not exclude.is_absolute():
        exclude = repo / exclude
    exclude.parent.mkdir(parents=True, exist_ok=True)
    current = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    have = set(current.splitlines())
    new = [p if p.startswith("/") or p == ".factory/" else "/" + p for p in patterns]
    new = [p for p in new if p not in have]
    if new:
        with exclude.open("a", encoding="utf-8") as f:
            f.write(("" if current.endswith("\n") or not current else "\n") + "\n".join(new) + "\n")


def exclude_factory_dir(repo: Path) -> None:
    exclude_paths(repo, [".factory/"])


def diff_since(repo: Path, base: str) -> str:
    """Committed + uncommitted + untracked changes since `base`."""
    git(repo, "add", "-A", "--intent-to-add")  # so new files show in the diff
    return git(repo, "diff", base, "--", ".", ":(exclude).factory")


def changed_files(repo: Path, base: str) -> list[str]:
    git(repo, "add", "-A", "--intent-to-add")
    out = git(repo, "diff", "--name-only", base, "--", ".", ":(exclude).factory")
    return [l for l in out.splitlines() if l]


def commit_all(repo: Path, message: str) -> str | None:
    git(repo, "add", "-A")
    if git(repo, "diff", "--cached", "--name-only") == "":
        return None
    git(repo, "commit", "-q", "-m", message)
    return head(repo)


def reset_to(repo: Path, sha: str) -> None:
    git(repo, "reset", "-q", "--hard", sha)
    git(repo, "clean", "-fdq", "-e", ".factory/")


def has_remote(repo: Path) -> bool:
    return git(repo, "remote", check=False) != ""


def push(repo: Path, branch: str) -> str:
    p = subprocess.run(
        ["git", "push", "-q", "-u", "origin", branch], cwd=repo, capture_output=True, text=True
    )
    return "ok" if p.returncode == 0 else f"failed: {p.stderr.strip()[:300]}"


def log_oneline(repo: Path, base: str) -> str:
    return git(repo, "log", "--oneline", "--no-decorate", f"{base}..HEAD") or "(no commits yet)"
