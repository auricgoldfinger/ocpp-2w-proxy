"""The since/until period of a request, and how a session that runs past it is cut down to the part inside it.

A session overlapping the period is reported with only its quarter-hours that overlap the period; a quarter that
straddles a bound counts in full. Its energy and covered span then describe that part alone.
"""

from __future__ import annotations

from dataclasses import dataclass

from .quarter_allocation import QUARTER_SECONDS, Allocation

RECEIVE_SLACK_SECONDS = 300.0  # a message the charger queued may be received a little after its session ended


@dataclass(frozen=True, slots=True)
class Window:
    since: float | None = None
    until: float | None = None  # exclusive

    def crosses(self, low: float, high: float) -> bool:
        """Whether the receive span ``low..high`` may reach outside the window, so its session may be cut."""
        return (self.since is not None and low < self.since + RECEIVE_SLACK_SECONDS) or (
            self.until is not None and high > self.until - RECEIVE_SLACK_SECONDS
        )

    def receive_range(self, low: float, high: float) -> tuple[float, float]:
        """The part of the receive span ``low..high`` whose messages can carry readings inside the window.

        A session whose Start was received after ``until`` was queued by a charger that was offline: the readings
        it queued before ``until`` arrive right after that Start, so they are read from there.
        """
        clipped_low = low if self.since is None else min(max(low, self.since - RECEIVE_SLACK_SECONDS), high)
        clipped_high = high if self.until is None else min(high, max(self.until, low) + RECEIVE_SLACK_SECONDS)
        return clipped_low, max(clipped_high, clipped_low)

    def holds_quarter(self, start: float) -> bool:
        return (self.since is None or start + QUARTER_SECONDS > self.since) and (
            self.until is None or start < self.until
        )


def clip(allocation: Allocation, window: Window) -> tuple[Allocation, bool]:
    """The allocation cut down to the quarters inside ``window``, and whether anything was cut away."""
    kept = tuple(q for q in allocation.quarters if window.holds_quarter(q.start))
    if allocation.energy_wh is None or len(kept) == len(allocation.quarters):
        return allocation, False
    if not kept:
        return Allocation(0, (), allocation.anomaly, None, None), True
    energy = sum(q.energy_wh for q in kept)
    return Allocation(energy, kept, allocation.anomaly, kept[0].covered_from, kept[-1].covered_to), True


UNBOUNDED = Window()
