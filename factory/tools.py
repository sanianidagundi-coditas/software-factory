"""Tools the open-model agent loop gives to models: files, search and shell, confined to the repo."""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path
from typing import Any, Callable

from .browser import STEP_KINDS, BrowserError
from .repo import SKIP_DIRS, read_text, tail_lines
from .runner import run

MAX_READ_CHARS = 60_000
MAX_LIST = 300
MAX_MATCHES = 100

# Commands an agent may never run (the script owns git; nothing destructive).
DENY = [
    re.compile(r"\bgit\s+(commit|push|reset|checkout|switch|stash|rebase|merge|clean|branch\s+-[dD]|tag|remote)\b"),
    re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f|\brm\s+-[a-zA-Z]*f[a-zA-Z]*r"),
    re.compile(r"\b(sudo|shutdown|reboot|mkfs|format)\b"),
    re.compile(r"(^|[\s;&|])(npm|yarn|pnpm)\s+(run\s+)?(dev|start|serve|watch)\b"),
]


class ToolError(Exception):
    pass


def _fn(name: str, description: str, props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": props, "required": required},
        },
    }


SPECS: dict[str, dict[str, Any]] = {
    "read_file": _fn(
        "read_file", "Read a text file from the repository. Lines are numbered.",
        {"path": {"type": "string", "description": "Repo-relative path"},
         "offset": {"type": "integer", "description": "First line, 1-based (optional)"},
         "limit": {"type": "integer", "description": "Number of lines (optional)"}},
        ["path"]),
    "list_files": _fn(
        "list_files", "List repository files matching a glob pattern, e.g. 'src/**/*.py' or '*'.",
        {"pattern": {"type": "string"}}, ["pattern"]),
    "search": _fn(
        "search", "Search file contents with a regular expression. Returns path:line: text.",
        {"pattern": {"type": "string", "description": "Python regular expression"},
         "glob": {"type": "string", "description": "Only files matching this glob (optional)"}},
        ["pattern"]),
    "write_file": _fn(
        "write_file", "Create or overwrite a file with the full new content.",
        {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
    "edit_file": _fn(
        "edit_file", "Replace one exact, unique piece of text in a file. Include enough context to be unique.",
        {"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"}},
        ["path", "old_text", "new_text"]),
    "run_command": _fn(
        "run_command", "Run a non-interactive shell command in the repository root (tests, linters, builds). "
        "Git commands that change state are refused. Output is the last 150 lines.",
        {"command": {"type": "string"}}, ["command"]),
    "browser_check": _fn(
        "browser_check", "Open the running app in a real browser (headless Chromium), do what a user would do, "
        "check that text is visible, and save a screenshot. The app's servers are started for you. "
        "Use it to verify a screen you built or are reviewing.",
        {"path": {"type": "string", "description": "Page path, e.g. '/' or '/projects/new'"},
         "steps": {"type": "array", "description": "Actions in order. Each is one object, for example "
                   "{\"fill\": \"label=Email\", \"value\": \"a@b.co\"}, {\"click\": \"role=button[name='Save']\"}, "
                   "{\"press\": \"label=Search\", \"key\": \"Enter\"}, {\"goto\": \"/login\"}, "
                   "{\"wait_for\": \"text=Saved\"}. Selectors are Playwright selectors (text=, role=, label=, css).",
                   "items": {"type": "object"}},
         "expect_text": {"type": "array", "items": {"type": "string"},
                         "description": "Texts that must be visible at the end"}},
        ["path"]),
}

READ_ONLY = ["read_file", "list_files", "search"]
ALL = READ_ONLY + ["write_file", "edit_file", "run_command"]

ROLE_TOOLS: dict[str, list[str]] = {
    "scout": READ_ONLY + ["run_command"],
    "planner": READ_ONLY,
    "builder": ALL + ["browser_check"],
    "fixer": ALL + ["browser_check"],
    "review_task": READ_ONLY + ["browser_check"],
    "review_final": READ_ONLY,
    "replanner": [],
    "reporter": [],
}


class Toolbox:
    def __init__(self, repo: Path, command_timeout_s: int = 300):
        self.repo = repo.resolve()
        self.timeout = command_timeout_s
        self.browser = None  # a browser.Browser once the scout found how to serve the app
        self.handlers: dict[str, Callable[..., str]] = {
            "read_file": self.read_file, "list_files": self.list_files, "search": self.search,
            "write_file": self.write_file, "edit_file": self.edit_file, "run_command": self.run_command,
            "browser_check": self.browser_check,
        }

    def specs_for(self, role: str) -> list[dict[str, Any]]:
        return [SPECS[n] for n in ROLE_TOOLS[role] if n != "browser_check" or self.browser is not None]

    def call(self, name: str, args: dict[str, Any]) -> str:
        if name not in self.handlers:
            raise ToolError(f"Unknown tool {name!r}.")
        try:
            return self.handlers[name](**args)
        except TypeError as e:
            raise ToolError(f"Bad arguments for {name}: {e}") from None

    # --- paths -------------------------------------------------------------
    def _path(self, rel: str, *, must_exist: bool = False) -> Path:
        rel = (rel or "").strip().replace("\\", "/")
        p = (self.repo / rel).resolve()
        if p != self.repo and self.repo not in p.parents:
            raise ToolError(f"{rel}: outside the repository.")
        parts = p.relative_to(self.repo).parts
        if parts and parts[0] in (".git", ".factory"):
            raise ToolError(f"{rel}: .git/ and .factory/ are off limits.")
        if must_exist and not p.exists():
            raise ToolError(f"{rel}: no such file.")
        return p

    def _walk(self):
        for p in self.repo.rglob("*"):
            rel = p.relative_to(self.repo)
            if any(part in SKIP_DIRS for part in rel.parts):
                continue
            if p.is_file():
                yield rel.as_posix(), p

    # --- tools -------------------------------------------------------------
    def read_file(self, path: str, offset: int | None = None, limit: int | None = None) -> str:
        p = self._path(path, must_exist=True)
        if p.is_dir():
            raise ToolError(f"{path} is a directory; use list_files.")
        lines = read_text(p).splitlines()
        start = max(1, int(offset or 1))
        end = len(lines) if not limit else min(len(lines), start - 1 + int(limit))
        out = "\n".join(f"{i:>5}\t{lines[i - 1]}" for i in range(start, end + 1))
        if len(out) > MAX_READ_CHARS:
            out = out[:MAX_READ_CHARS] + "\n... [truncated; read on with offset/limit]"
        return out or "(empty file)"

    def list_files(self, pattern: str = "*") -> str:
        pattern = pattern.strip().lstrip("./") or "*"
        files = [rel for rel, _ in self._walk()
                 if fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(rel, f"{pattern}/*")
                 or ("/" not in pattern and fnmatch.fnmatch(rel.split("/")[-1], pattern))]
        files.sort()
        more = f"\n... and {len(files) - MAX_LIST} more" if len(files) > MAX_LIST else ""
        return "\n".join(files[:MAX_LIST]) + more if files else "(no matches)"

    def search(self, pattern: str, glob: str | None = None) -> str:
        try:
            rx = re.compile(pattern)
        except re.error as e:
            raise ToolError(f"Bad regular expression: {e}") from None
        hits: list[str] = []
        for rel, p in self._walk():
            if glob and not (fnmatch.fnmatch(rel, glob) or fnmatch.fnmatch(rel.split("/")[-1], glob)):
                continue
            try:
                text = p.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for n, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    hits.append(f"{rel}:{n}: {line.strip()[:200]}")
                    if len(hits) >= MAX_MATCHES:
                        return "\n".join(hits) + "\n... [more matches omitted]"
        return "\n".join(hits) or "(no matches)"

    def write_file(self, path: str, content: str) -> str:
        p = self._path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8", newline="")
        return f"Wrote {path} ({len(content.splitlines())} lines)."

    def edit_file(self, path: str, old_text: str, new_text: str) -> str:
        p = self._path(path, must_exist=True)
        text = read_text(p)
        n = text.count(old_text) if old_text else 0
        if n > 1:
            raise ToolError(f"old_text appears {n} times in {path}; include more surrounding text.")
        if n == 1:
            p.write_text(text.replace(old_text, new_text, 1), encoding="utf-8", newline="")
            return f"Edited {path}."
        # Models often get line endings, indentation or trailing spaces wrong: match line by line.
        if old_text.strip():
            p.write_text(tolerant_replace(text, old_text, new_text, path), encoding="utf-8", newline="")
            return f"Edited {path} (matched ignoring indentation and trailing spaces)."
        raise ToolError(f"old_text not found in {path}. Read the file again and copy the text exactly.")

    def run_command(self, command: str) -> str:
        for rx in DENY:
            if rx.search(command):
                raise ToolError("Command refused: git state changes, destructive or long-running commands "
                                "are not allowed.")
        res = run(command, self.repo, self.timeout)
        status = "TIMED OUT" if res.timed_out else f"exit code {res.exit_code}"
        return f"[{status}]\n{tail_lines(res.output, 150)}"


    def browser_check(self, path: str = "/", steps: list | None = None, expect_text: list | None = None) -> str:
        if self.browser is None:
            raise ToolError("No browser check for this repository (no way to serve the app was found).")
        if steps is not None and not isinstance(steps, list):
            raise ToolError("steps must be a list of objects.")
        for st in steps or []:
            if not isinstance(st, dict) or not any(k in st for k in STEP_KINDS):
                raise ToolError(f"Each step must be an object with one of {list(STEP_KINDS)}; got {st!r}.")
        try:
            return self.browser.check(path or "/", steps or [], [str(t) for t in expect_text or []])
        except BrowserError as e:
            raise ToolError(str(e)) from None
        except Exception as e:  # a browser problem must not end the agent's work
            raise ToolError(f"Browser check failed: {type(e).__name__}: {str(e)[:500]}") from None


def specs_for(role: str) -> list[dict[str, Any]]:
    return [SPECS[n] for n in ROLE_TOOLS[role]]


def tolerant_replace(text: str, old_text: str, new_text: str, path: str = "the file") -> str:
    """Replace the one block of lines that equals `old_text` when leading and trailing whitespace of
    every line is ignored. The block keeps the file's indentation and line endings. Raises ToolError
    when there is no such block or more than one."""
    eol = "\r\n" if "\r\n" in text else "\n"
    lines = text.replace("\r\n", "\n").split("\n")
    old = old_text.replace("\r\n", "\n").split("\n")
    while old and not old[0].strip():
        old.pop(0)
    while old and not old[-1].strip():
        old.pop()
    want = [l.strip() for l in old]
    k = len(want)
    hits = [i for i in range(len(lines) - k + 1) if [l.strip() for l in lines[i:i + k]] == want]
    if not hits:
        raise ToolError(f"old_text not found in {path}, even ignoring indentation and trailing spaces. "
                        "Read the file again and copy the text exactly.")
    if len(hits) > 1:
        raise ToolError(f"old_text matches {len(hits)} places in {path} (ignoring indentation); "
                        "include more surrounding text.")
    i = hits[0]
    # Each indentation the model used in old_text -> the one the file really has on that line.
    indents: dict[str, str] = {}
    for j, l in enumerate(old):
        if l.strip():
            indents.setdefault(_indent(l), _indent(lines[i + j]))
    new_lines = new_text.replace("\r\n", "\n").split("\n")
    if new_text.endswith("\n"):
        new_lines.pop()  # the matched block's own line break stays
    fixed = []
    for l in new_lines:
        if l.strip():
            ind = _indent(l)
            # The longest known indentation this line starts with; the rest of it is kept as written.
            known = max((g for g in indents if ind.startswith(g)), key=len, default=None)
            if known is not None:
                l = indents[known] + l[len(known):]
        fixed.append(l.rstrip())
    return eol.join(lines[:i] + fixed + lines[i + k:])


def _indent(line: str) -> str:
    return line[:len(line) - len(line.lstrip())]
