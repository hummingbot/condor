"""Rate limits for waking a running loop before its next scheduled tick.

A loop sleeps ``frequency_sec`` between ticks. Code that notices something
urgent (a news alarm, a person pressing "Tick now") can ask the engine to tick
early; :class:`EarlyTickLimiter` decides *when* that may happen, so nothing can
make a loop tick in a tight loop:

* ``min_gap_sec`` -- the least time between the start of the last tick and an
  early one;
* ``max_per_hour`` -- how many early ticks any rolling hour may hold. ``0``
  turns early ticks off for the loop.

Pure: it is handed the clock readings and keeps only the start times of the
early ticks it allowed, so it can be tested without asyncio or a real clock.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any, Mapping

#: Defaults when the loop config states nothing (implementation 01 §4.1).
DEFAULT_MIN_GAP_SEC = 60.0
DEFAULT_MAX_PER_HOUR = 6

#: The rolling window ``max_per_hour`` counts over.
WINDOW_SEC = 3600.0


def _non_negative(value: Any, default: float) -> float:
    """``value`` as a non-negative float, or ``default`` when it is not one."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number != number or number < 0:  # NaN or negative
        return default
    return number


@dataclass
class EarlyTickLimiter:
    """When an early tick may start, given the ones already taken."""

    min_gap_sec: float = DEFAULT_MIN_GAP_SEC
    max_per_hour: int = DEFAULT_MAX_PER_HOUR
    _early_starts: deque[float] = field(default_factory=deque, repr=False)

    @classmethod
    def from_config(cls, config: Mapping[str, Any]) -> "EarlyTickLimiter":
        """Build from a loop config; a missing or unusable value takes its default."""
        return cls(
            min_gap_sec=_non_negative(
                config.get("min_early_tick_gap_sec"), DEFAULT_MIN_GAP_SEC
            ),
            max_per_hour=int(
                _non_negative(
                    config.get("max_early_ticks_per_hour"), DEFAULT_MAX_PER_HOUR
                )
            ),
        )

    @property
    def enabled(self) -> bool:
        return self.max_per_hour > 0

    def _forget_old(self, now: float) -> None:
        while self._early_starts and now - self._early_starts[0] >= WINDOW_SEC:
            self._early_starts.popleft()

    def used_last_hour(self, now: float) -> int:
        """Early ticks started within the last hour."""
        self._forget_old(now)
        return len(self._early_starts)

    def earliest_allowed(self, now: float, last_tick_start: float) -> float | None:
        """The earliest time (``>= now``) an early tick may start.

        ``None`` when the hourly allowance is used up (or early ticks are off):
        the caller then waits for the regular tick instead.
        """
        if not self.enabled:
            return None
        if self.used_last_hour(now) >= self.max_per_hour:
            return None
        return max(now, last_tick_start + self.min_gap_sec)

    def record_early_start(self, now: float) -> None:
        """Count an early tick that is starting at ``now``."""
        self._forget_old(now)
        self._early_starts.append(now)
