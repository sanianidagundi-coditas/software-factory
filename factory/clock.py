"""Deadline tracking: decide whether there is time to start another task."""

from __future__ import annotations

import time


class Clock:
    def __init__(self, minutes: float, reserve_minutes: float, first_task_estimate: float,
                 now: callable = time.monotonic):
        self._now = now
        self.start = now()
        self.deadline = self.start + minutes * 60
        self.reserve = reserve_minutes * 60
        self.first_estimate = first_task_estimate * 60
        self.task_seconds: list[float] = []

    def remaining(self) -> float:
        return max(0.0, self.deadline - self._now())

    def minutes_left(self) -> int:
        return int(self.remaining() // 60)

    def avg_task(self) -> float:
        if not self.task_seconds:
            return self.first_estimate
        return sum(self.task_seconds) / len(self.task_seconds)

    def record_task(self, seconds: float) -> None:
        self.task_seconds.append(seconds)

    def can_start_task(self) -> bool:
        return self.remaining() - self.reserve > 1.3 * self.avg_task()

    def past_reserve(self) -> bool:
        return self.remaining() <= self.reserve
