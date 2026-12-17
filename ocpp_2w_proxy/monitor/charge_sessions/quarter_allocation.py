"""Spreading a charge session's energy over clock-aligned UTC quarter-hours. Pure, standard library only.

Algorithm, given the start point, the readings in between and the stop point (None while the session runs):

1. Edge cases, when a stop is given:
   - stop.wh < start.wh: no energy figure (None), anomaly.
   - stop.at < start.at: energy round(stop.wh - start.wh), no quarters, anomaly.
   - stop.at == start.at: energy round(stop.wh - start.wh), no quarters; anomaly only when that energy is not zero.
2. Sort the readings by (at, wh) and silently drop exact (at, wh) duplicates.
3. Accept readings in order, starting from accepted = [start]. The first rule that matches a reading r applies.
   "Drop!" drops the reading and sets anomaly.
   1. r.at < start.at, or there is a stop and r.at > stop.at: drop!
   2. r.at == start.at: drop silently when r.wh == start.wh, otherwise drop!
   3. There is a stop and r.at == stop.at: drop silently when r.wh == stop.wh, otherwise drop!
   4. There is a stop and r.wh > stop.wh: drop!
   5. r.wh < accepted[-1].wh: drop!
   6. r.at == accepted[-1].at (so r.wh is larger): replace accepted[-1] by r and set anomaly.
   7. Otherwise append r.
4. points = accepted + [stop] (the stop only when given); end = points[-1]. With a single point the result is
   energy 0, no quarters.
5. total = round(end.wh - start.wh), computed exactly, so huge registers cannot overflow. When end.at - start.at
   exceeds MAX_SPAN_SECONDS (a charger clock that jumped), the result is that total without quarters, anomaly set.
6. Spread, computed exactly with Fractions: between consecutive points p and q (dt = q.at - p.at > 0) the register
   rises linearly, so every quarter k gets (q.wh - p.wh) * overlap / dt, where overlap is the time of the segment that
   falls inside the quarter. The quarters run from the one holding start.at to the last one starting before end.at;
   quarters with zero energy are included, and an end exactly on a boundary adds no empty quarter after it.
7. Largest remainder: floor every share, then hand the rest of the total out as +1 to the quarters with the largest
   fractional parts, the earlier quarter first on an exact tie. The quarters add up exactly to the total.
8. Measured: a boundary is measured when it is start.at, end.at or the time of any point, or when the segment holding
   it is at most 120 s long. A quarter is measured when both its covered_from and covered_to are measured. max_gap_s
   is the longest segment that contributes to the quarter.

Known limitation: a register that resets per session makes every reading fall below meterStart. Those readings are
all dropped, so the result is one straight line from start to stop, with anomaly set.
"""

from __future__ import annotations

import math
from bisect import bisect_left
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction

QUARTER_SECONDS = 900
MEASURED_GAP_SECONDS = 120.0
MAX_SPAN_SECONDS = 64 * 86400  # longer than any session the locator can find, with its clock margins


@dataclass(frozen=True, slots=True)
class MeterPoint:
    at: float  # UTC epoch seconds
    wh: float  # cumulative register in Wh


@dataclass(frozen=True, slots=True)
class QuarterEnergy:
    start: float
    covered_from: float
    covered_to: float
    energy_wh: int
    measured: bool
    max_gap_s: float


@dataclass(frozen=True, slots=True)
class Allocation:
    energy_wh: int | None
    quarters: tuple[QuarterEnergy, ...]
    anomaly: bool
    covered_from: float | None
    covered_to: float | None


def allocate(start: MeterPoint, readings: Sequence[MeterPoint], stop: MeterPoint | None) -> Allocation:
    if stop is not None and (edge := _edge_case(start, stop)) is not None:
        return edge
    accepted, anomaly = _accepted_points(start, readings, stop)
    points = [*accepted, stop] if stop is not None else accepted
    if len(points) == 1:
        return Allocation(0, (), anomaly, start.at, start.at)
    end = points[-1]
    total = register_rise(start.wh, end.wh)
    if end.at - start.at > MAX_SPAN_SECONDS:
        return Allocation(total, (), True, start.at, end.at)
    shares, gaps = _shares(points)
    energies = _largest_remainder(shares, total)
    first = min(shares)
    covered = {
        k: (float(max(k * QUARTER_SECONDS, start.at)), float(min((k + 1) * QUARTER_SECONDS, end.at))) for k in shares
    }
    measured = _measured_boundaries(points, {bound for pair in covered.values() for bound in pair})
    quarters = tuple(
        QuarterEnergy(
            start=float(k * QUARTER_SECONDS),
            covered_from=covered[k][0],
            covered_to=covered[k][1],
            energy_wh=energies[k - first],
            measured=covered[k][0] in measured and covered[k][1] in measured,
            max_gap_s=float(gaps[k]),
        )
        for k in sorted(shares)
    )
    return Allocation(total, quarters, anomaly, start.at, end.at)


def register_rise(low: float, high: float) -> int:
    """``round(high - low)`` computed exactly: float subtraction of two huge registers can overflow to infinity."""
    return round(Fraction(high) - Fraction(low))


def _edge_case(start: MeterPoint, stop: MeterPoint) -> Allocation | None:
    if stop.wh < start.wh:
        return Allocation(None, (), True, start.at, stop.at)
    if stop.at < start.at:
        return Allocation(register_rise(start.wh, stop.wh), (), True, start.at, stop.at)
    if stop.at == start.at:
        energy = register_rise(start.wh, stop.wh)
        return Allocation(energy, (), energy != 0, start.at, stop.at)
    return None


def _accepted_points(
    start: MeterPoint, readings: Sequence[MeterPoint], stop: MeterPoint | None
) -> tuple[list[MeterPoint], bool]:
    accepted = [start]
    anomaly = False
    for r in sorted(set(readings), key=lambda point: (point.at, point.wh)):
        if _is_out_of_window(r, start, stop):
            anomaly = True
        elif r.at == start.at:
            anomaly = anomaly or r.wh != start.wh
        elif stop is not None and r.at == stop.at:
            anomaly = anomaly or r.wh != stop.wh
        elif (stop is not None and r.wh > stop.wh) or r.wh < accepted[-1].wh:
            anomaly = True
        elif r.at == accepted[-1].at:
            accepted[-1] = r
            anomaly = True
        else:
            accepted.append(r)
    return accepted, anomaly


def _is_out_of_window(r: MeterPoint, start: MeterPoint, stop: MeterPoint | None) -> bool:
    return r.at < start.at or (stop is not None and r.at > stop.at)


def _shares(points: Sequence[MeterPoint]) -> tuple[dict[int, Fraction], dict[int, Fraction]]:
    """Exact energy per quarter index, and the longest contributing segment per quarter index."""
    shares: dict[int, Fraction] = {}
    gaps: dict[int, Fraction] = {}
    for p, q in zip(points, points[1:], strict=False):
        p_at, q_at = Fraction(p.at), Fraction(q.at)
        dt = q_at - p_at
        rise = Fraction(q.wh) - Fraction(p.wh)
        k = math.floor(p_at / QUARTER_SECONDS)
        while k * QUARTER_SECONDS < q_at:
            quarter_start = Fraction(k * QUARTER_SECONDS)
            overlap = min(quarter_start + QUARTER_SECONDS, q_at) - max(quarter_start, p_at)
            if overlap > 0:
                shares[k] = shares.get(k, Fraction(0)) + rise * overlap / dt
                gaps[k] = max(gaps.get(k, Fraction(0)), dt)
            k += 1
    return shares, gaps


def _largest_remainder(shares: dict[int, Fraction], total: int) -> list[int]:
    """Whole-Wh energies, in quarter order, that add up to total."""
    ordered = [shares[k] for k in sorted(shares)]
    floors = [math.floor(share) for share in ordered]
    extra = max(0, min(total - sum(floors), len(ordered)))
    by_remainder = sorted(range(len(ordered)), key=lambda i: (-(ordered[i] - floors[i]), i))
    for i in by_remainder[:extra]:
        floors[i] += 1
    assert sum(floors) == total
    return floors


def _measured_boundaries(points: Sequence[MeterPoint], boundaries: set[float]) -> set[float]:
    ats = [p.at for p in points]
    return {b for b in boundaries if _is_measured(b, ats)}


def _is_measured(boundary: float, ats: Sequence[float]) -> bool:
    i = bisect_left(ats, boundary)
    if i < len(ats) and ats[i] == boundary:
        return True
    return 0 < i < len(ats) and ats[i] - ats[i - 1] <= MEASURED_GAP_SECONDS
