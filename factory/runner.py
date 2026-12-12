"""Run install/build/lint/test commands and judge the results (no AI)."""

from __future__ import annotations

import os
import re
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .repo import tail_lines


@dataclass
class CommandResult:
    command: str
    exit_code: int | None  # None = not run / timed out
    seconds: float
    output: str  # trimmed combined stdout+stderr
    failed_tests: list[str] = field(default_factory=list)
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    def summary(self) -> str:
        if self.exit_code is None and not self.timed_out:
            return f"{self.command or '(no command)'}: not run"
        status = "TIMEOUT" if self.timed_out else ("PASS" if self.ok else f"FAIL (exit {self.exit_code})")
        failed = f", {len(self.failed_tests)} failing tests" if self.failed_tests else ""
        return f"`{self.command}`: {status}{failed} in {self.seconds:.0f}s"

    def to_dict(self) -> dict:
        return asdict(self)


def run(command: str, cwd: Path, timeout_s: int) -> CommandResult:
    if not command.strip():
        return CommandResult(command="", exit_code=None, seconds=0.0, output="")
    env = {**os.environ, "CI": "true", "FORCE_COLOR": "0", "NO_COLOR": "1"}
    started = time.monotonic()
    try:
        p = subprocess.run(
            command, cwd=cwd, shell=True, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout_s, env=env,
            stdin=subprocess.DEVNULL,
        )
        out = (p.stdout or "") + ("\n" + p.stderr if p.stderr else "")
        return CommandResult(
            command=command, exit_code=p.returncode, seconds=time.monotonic() - started,
            output=tail_lines(strip_ansi(out), 150), failed_tests=parse_failed_tests(out),
        )
    except subprocess.TimeoutExpired as e:
        out = _decode(e.stdout) + _decode(e.stderr)
        return CommandResult(
            command=command, exit_code=None, seconds=time.monotonic() - started,
            output=tail_lines(strip_ansi(out), 150) + f"\n[timed out after {timeout_s}s]",
            timed_out=True,
        )


def _decode(b: bytes | str | None) -> str:
    if b is None:
        return ""
    return b if isinstance(b, str) else b.decode("utf-8", "replace")


ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def strip_ansi(s: str) -> str:
    return ANSI.sub("", s)


# Best-effort failing-test extraction for common frameworks. Unknown output -> [].
FAIL_PATTERNS = [
    re.compile(r"^FAILED (\S+::\S+)", re.M),  # pytest -q / -rA summary
    re.compile(r"^ERROR (\S+::\S+)", re.M),  # pytest collection/fixture errors
    re.compile(r"^\s*FAIL\s+(\S+\.(?:[cm]?[jt]sx?))\b", re.M),  # jest / vitest file
    re.compile(r"^\s*●\s+(.+?)\s*$", re.M),  # jest test title
    re.compile(r"^--- FAIL: (\S+)", re.M),  # go test
    re.compile(r"^\[ERROR\]\s+(\S+)\s+.*?(?:FAILURE|ERROR)!?", re.M),  # maven surefire
    re.compile(r"^(\S+ > .+) FAILED$", re.M),  # gradle
    re.compile(r"^test (\S+) \.\.\. FAILED$", re.M),  # cargo test
    re.compile(r"^(?:FAIL|ERROR): (\w+ \([\w.]+\))", re.M),  # unittest
]


def parse_failed_tests(output: str) -> list[str]:
    text = strip_ansi(output)
    found: list[str] = []
    for pat in FAIL_PATTERNS:
        for m in pat.finditer(text):
            name = m.group(1).strip()
            if name and name not in found:
                found.append(name)
    return found


def new_failures(baseline: dict | None, current: CommandResult) -> tuple[bool, list[str]]:
    """Did the test run get worse than the baseline?

    Returns (regressed, names). If the baseline passed, any failure is a regression.
    If the baseline already failed, compare parsed failing tests; if neither run could be
    parsed, fall back to: still failing = no regression (we can't tell), timeout = regression.
    """
    if current.ok:
        return False, []
    if current.timed_out:
        return True, ["(test run timed out)"]
    if not baseline or baseline.get("exit_code") == 0:
        return True, current.failed_tests or ["(test command failed)"]
    before = set(baseline.get("failed_tests") or [])
    after = current.failed_tests
    if after and before:
        added = [t for t in after if t not in before]
        return bool(added), added
    if after and not before:
        # Baseline failure was unparsed (e.g. build error); can't compare by name.
        return False, []
    return False, []
