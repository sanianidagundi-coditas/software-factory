"""Asking a human when the spec is unclear.

The factory asks in the console where it runs and shows `waiting_on_human` on the Factory Floor.
If nobody answers within the timeout (or the run is not interactive), it goes on with its own default
answer. Every question, answer and who decided is recorded for FACTORY.md.
"""

from __future__ import annotations

import queue
import sys
import threading
from typing import Callable

from .floor import Floor
from .state import State

_lines: "queue.Queue[str]" = queue.Queue()
_reader: threading.Thread | None = None


def _read_stdin() -> None:
    for line in sys.stdin:
        _lines.put(line.rstrip("\r\n"))


def _console_line(timeout_s: float) -> str | None:
    """One line from stdin, or None on timeout. One reader thread for the whole run, so a question
    that timed out never swallows the answer to the next one."""
    global _reader
    if _reader is None:
        _reader = threading.Thread(target=_read_stdin, name="human-input", daemon=True)
        _reader.start()
    try:
        return _lines.get(timeout=timeout_s)
    except queue.Empty:
        return None


class Human:
    def __init__(self, floor: Floor, state: State, *, timeout_s: float = 300, enabled: bool = True,
                 read_line: Callable[[float], str | None] | None = None):
        self.floor = floor
        self.state = state
        self.timeout_s = timeout_s
        self.read_line = read_line or _console_line
        self.enabled = enabled and (read_line is not None or sys.stdin.isatty())

    def ask(self, question: str, default: str, why: str = "") -> tuple[str, bool]:
        """Returns (answer, answered_by_a_human)."""
        answer, by_human = default, False
        if self.enabled:
            self.floor.set(status="waiting_on_human", now=f"Question for a human: {question}")
            mins = self.timeout_s / 60
            print("\n" + "=" * 70 + "\nTHE FACTORY HAS A QUESTION"
                  + (f"\nWhy it matters: {why}" if why else "")
                  + f"\n\n  {question}\n\nDefault if you just press Enter (or wait {mins:g} min): {default}\n"
                  + "=" * 70, flush=True)
            line = self.read_line(self.timeout_s)
            self.floor.set(status="working", now="Got the answer; carrying on" if line else "No answer; using the default")
            if line and line.strip():
                answer, by_human = line.strip(), True
                self.floor.human_intervention()
        self.state.add_decision(question, answer, "human" if by_human else "factory default", why)
        return answer, by_human
