"""Minimum, maximum and mean of a value over a time window.

A sample holds until the next one (a sensor reports changes, not a steady
stream). None marks a time without a valid value; that time does not count
as covered.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Iterator
from typing import Optional


class SampleWindow:
    """Keeps the samples of the last `max_age` seconds."""

    def __init__(self, max_age: float) -> None:
        self.max_age = max_age
        self._samples: deque[tuple[float, Optional[float]]] = deque()

    def add(self, now: float, value: Optional[float]) -> None:
        """Take in the value at time `now`; a repeated value adds nothing."""
        if self._samples and now < self._samples[-1][0]:
            # the clock went back: the samples are in the future, start again
            self._samples.clear()
        if self._samples and self._samples[-1][1] == value:
            self._prune(now)
            return
        self._samples.append((now, value))
        self._prune(now)

    def clear(self) -> None:
        self._samples.clear()

    def _prune(self, now: float) -> None:
        # keep the sample that holds at the start of the oldest window
        while len(self._samples) >= 2 and self._samples[1][0] <= now - self.max_age:
            self._samples.popleft()

    def _segments(self, now: float, window: float) -> Iterator[tuple[float, float]]:
        """(duration, value) of each valid piece within [now - window, now]."""
        start = now - window
        samples = list(self._samples)
        for index, (at, value) in enumerate(samples):
            end = samples[index + 1][0] if index + 1 < len(samples) else now
            begin = max(at, start)
            end = min(end, now)
            last = index + 1 == len(samples)
            # a value that ended exactly at the start of the window is not in it;
            # the newest value counts even at the very moment it arrived
            if value is None or end < begin or (end == begin and not last):
                continue
            yield end - begin, value

    def coverage(self, now: float, window: float) -> float:
        """Share of the window, 0 to 1, with a valid value."""
        if window <= 0:
            return 1.0
        return min(1.0, sum(d for d, _ in self._segments(now, window)) / window)

    def minimum(self, now: float, window: float, min_coverage: float = 0.0) -> Optional[float]:
        """Lowest value in the window; None when too little of it is covered."""
        values = self._values(now, window, min_coverage)
        return min(values) if values else None

    def maximum(self, now: float, window: float, min_coverage: float = 0.0) -> Optional[float]:
        """Highest value in the window; None when too little of it is covered."""
        values = self._values(now, window, min_coverage)
        return max(values) if values else None

    def mean(self, now: float, window: float, min_coverage: float = 0.0) -> Optional[float]:
        """Time-weighted mean over the valid part of the window."""
        if self.coverage(now, window) < min_coverage:
            return None
        segments = list(self._segments(now, window))
        if not segments:
            return None
        total = sum(d for d, _ in segments)
        if total <= 0:
            return segments[-1][1]
        return sum(d * v for d, v in segments) / total

    def _values(self, now: float, window: float, min_coverage: float) -> list[float]:
        if min_coverage > 0 and self.coverage(now, window) < min_coverage:
            return []
        return [v for _, v in self._segments(now, window)]
