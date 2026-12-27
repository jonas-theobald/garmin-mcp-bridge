"""
Evaluate the per-second streams of one activity.

Pure calculation without network access or MCP. The streams a tool returns are
cut down to some 200 points, which is enough to see a curve but not to work out
means, splits or pauses. That happens here, on the complete data.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

STREAMS = ("time", "heartrate", "altitude", "distance", "velocity_smooth")

# Devices record every second or, to save space, every few seconds. A longer
# step means that the recording was paused.
RECORDING_GAP_S = 15
# Slower than any walking pace, including steep climbs. GPS drifts at rest.
STANDING_M_PER_S = 0.3
LISTED_PAUSE_S = 60
# Barometric altitude flickers. Only changes of this size count as climbing.
ALTITUDE_STEP_M = 2
# Grade over a stretch of twice this length, or every bump would be a hill.
GRADE_REACH_M = 50
SLOPE = 0.03
# The highest point only divides an activity in a useful way if there is a real
# climb and enough distance on both sides of it.
SUMMIT_MIN_CLIMB_M = 200
SUMMIT_SHARE = (0.15, 0.85)


@dataclass
class Samples:
    """One activity, one entry per recorded moment. None is "not measured"."""

    time: list[float]
    heartrate: list[float | None]
    altitude: list[float | None]
    distance: list[float | None]
    speed: list[float | None]
    # Seconds that each entry stands for, without paused time.
    seconds: list[float]

    def __len__(self) -> int:
        return len(self.time)


def read_samples(streams: dict[str, list]) -> Samples | None:
    time = streams.get("time") or []
    if len(time) < 2:
        return None

    def column(name: str) -> list:
        values = list(streams.get(name) or [])[: len(time)]
        return values + [None] * (len(time) - len(values))

    # Distance and time both start at the first sample, so it stands for no time.
    seconds = [0.0]
    for before, now in zip(time, time[1:], strict=False):
        step = now - before
        seconds.append(step if step <= RECORDING_GAP_S else 1.0)

    distance = column("distance")
    speed = column("velocity_smooth")
    if all(v is None for v in speed):
        for i in range(1, len(time)):
            if distance[i] is not None and distance[i - 1] is not None:
                speed[i] = (distance[i] - distance[i - 1]) / max(time[i] - time[i - 1], 1)
    return Samples(time, column("heartrate"), column("altitude"), distance, speed, seconds)


# -------------------------------------------------------------------- building blocks


def _mean(values: list, weights: list[float], indices: Iterable[int]) -> float | None:
    total = weight = 0.0
    for i in indices:
        if values[i] is not None:
            total += values[i] * weights[i]
            weight += weights[i]
    return total / weight if weight else None


def _rounded(value: float | None, digits: int = 0) -> float | int | None:
    if value is None:
        return None
    return round(value, digits) if digits else round(value)


def _known(record: dict) -> dict:
    return {k: v for k, v in record.items() if v is not None}


def climb_and_descent(altitude: Iterable[float | None]) -> tuple[float, float] | None:
    anchor = None
    up = down = 0.0
    for value in altitude:
        if value is None:
            continue
        if anchor is None:
            anchor = value
        elif value - anchor >= ALTITUDE_STEP_M:
            up += value - anchor
            anchor = value
        elif anchor - value >= ALTITUDE_STEP_M:
            down += anchor - value
            anchor = value
    return None if anchor is None else (up, down)


def _is_standing(s: Samples, i: int) -> bool:
    return s.speed[i] is not None and s.speed[i] < STANDING_M_PER_S


def _covered(s: Samples, indices: Iterable[int]) -> float | None:
    """Metres covered on the way to each of these samples."""
    metres = None
    for i in indices:
        if i and s.distance[i] is not None and s.distance[i - 1] is not None:
            metres = (metres or 0.0) + s.distance[i] - s.distance[i - 1]
    return metres


def _stretch(s: Samples, indices: list[int]) -> dict:
    """Key figures for any set of samples, connected or not."""
    recorded = sum(s.seconds[i] for i in indices)
    moving = sum(s.seconds[i] for i in indices if not _is_standing(s, i))
    metres = _covered(s, indices)
    pulse = [s.heartrate[i] for i in indices if s.heartrate[i] is not None]
    return _known({
        "km": _rounded(metres / 1000 if metres is not None else None, 2),
        "minutes": _rounded(recorded / 60, 1),
        "moving_min": _rounded(moving / 60, 1),
        "speed_kmh": _rounded(metres / moving * 3.6 if metres and moving else None, 1),
        "hr_mean": _rounded(_mean(s.heartrate, s.seconds, indices)),
        "hr_max": max(pulse, default=None),
    })


def _with_climb(s: Samples, indices: list[int]) -> dict:
    change = climb_and_descent(s.altitude[i] for i in indices)
    result = _stretch(s, indices)
    if change:
        result |= {"climb_m": round(change[0]), "descent_m": round(change[1])}
    return result


# --------------------------------------------------------------------- evaluations


def split_index(s: Samples, split_km: float | None = None) -> tuple[str, int]:
    """Last sample of the first part, and what decided it."""
    last = len(s) - 2
    metres = [d for d in s.distance if d is not None]
    if not metres or metres[-1] <= 0:
        half = s.time[0] + (s.time[-1] - s.time[0]) / 2
        return "half_time", min(sum(t <= half for t in s.time) - 1, last)

    def at(metre: float) -> int:
        reached = (i for i, d in enumerate(s.distance) if d is not None and d >= metre)
        return min(next(reached, last), last)

    if split_km is not None:
        return "given_km", at(split_km * 1000)
    heights = [(a, i) for i, a in enumerate(s.altitude) if a is not None]
    if heights:
        top, summit = max(heights, key=lambda pair: (pair[0], -pair[1]))
        share = (s.distance[summit] or 0) / metres[-1]
        between = SUMMIT_SHARE[0] <= share <= SUMMIT_SHARE[1]
        if between and top - heights[0][0] >= SUMMIT_MIN_CLIMB_M:
            return "highest_point", summit
    return "half_distance", at(metres[-1] / 2)


def pauses(s: Samples) -> dict:
    """Interruptions: the recording was paused, or it ran on while standing."""
    found = []
    paused = standing = 0.0

    def add(kind: str, start: int, seconds: float) -> None:
        if seconds >= LISTED_PAUSE_S:
            found.append(_known({
                "kind": kind,
                "km": _rounded(s.distance[start] / 1000, 2)
                if s.distance[start] is not None else None,
                "after_min": round((s.time[start] - s.time[0]) / 60, 1),
                "minutes": round(seconds / 60, 1),
            }))

    since = None
    for i in range(len(s)):
        gap = s.time[i] - s.time[i - 1] if i else 0
        still = _is_standing(s, i)
        if since is not None and (not still or gap > RECORDING_GAP_S):
            add("standing", since, sum(s.seconds[since:i]))
            since = None
        if gap > RECORDING_GAP_S:
            paused += gap
            add("recording_paused", i - 1, gap)
        if still:
            standing += s.seconds[i]
            since = i if since is None else since
    if since is not None:
        add("standing", since, sum(s.seconds[since:]))
    return {
        "paused_min": round(paused / 60, 1),
        "standing_min": round(standing / 60, 1),
        "pauses": found,
    }


def terrain(s: Samples) -> dict | None:
    """Uphill, flat and downhill, by the grade around each sample."""
    usable = [i for i in range(len(s)) if None not in (s.distance[i], s.altitude[i])]
    if not usable or s.distance[usable[-1]] - s.distance[usable[0]] < 4 * GRADE_REACH_M:
        return None
    groups: dict[str, list[int]] = {"uphill": [], "flat": [], "downhill": []}
    behind = ahead = 0
    for i in usable:
        here = s.distance[i]
        while s.distance[usable[behind]] < here - GRADE_REACH_M:
            behind += 1
        while ahead + 1 < len(usable) and s.distance[usable[ahead + 1]] <= here + GRADE_REACH_M:
            ahead += 1
        start, end = usable[behind], usable[ahead]
        run = s.distance[end] - s.distance[start]
        grade = (s.altitude[end] - s.altitude[start]) / run if run >= GRADE_REACH_M / 2 else 0
        groups["uphill" if grade > SLOPE else "downhill" if grade < -SLOPE else "flat"].append(i)
    return {name: _stretch(s, indices) for name, indices in groups.items() if indices}


def km_splits(s: Samples) -> list[dict]:
    kilometres: dict[int, list[int]] = {}
    for i, metre in enumerate(s.distance):
        if metre is not None:
            kilometres.setdefault(int(metre // 1000), []).append(i)
    rows = []
    for number in sorted(kilometres):
        row = _with_climb(s, kilometres[number])
        # A last sample just past a full kilometre is no kilometre of its own.
        if row.get("km", 0) >= 0.05:
            rows.append({"split": number + 1, **row})
    return rows


def hr_drift(s: Samples) -> dict | None:
    """Mean heart rate in the first and second half of the moving time."""
    moving = [i for i in range(len(s)) if not _is_standing(s, i)]
    half = sum(s.seconds[i] for i in moving) / 2
    passed, cut = 0.0, 0
    for cut, i in enumerate(moving, start=1):  # noqa: B007 - used after the loop
        passed += s.seconds[i]
        if passed >= half:
            break
    first = _mean(s.heartrate, s.seconds, moving[:cut])
    second = _mean(s.heartrate, s.seconds, moving[cut:])
    if not first or not second:
        return None
    return {
        "first_half": round(first),
        "second_half": round(second),
        "change_percent": round((second / first - 1) * 100, 1),
    }


def analyze(streams: dict[str, list], split_km: float | None = None) -> dict | None:
    """Everything above for one activity. None if there is nothing to evaluate."""
    s = read_samples(streams)
    if s is None:
        return None
    reason, cut = split_index(s, split_km)
    where = s.distance[cut]
    result: dict[str, Any] = {
        "samples": len(s),
        "split": _known({
            "at": reason, "km": _rounded(where / 1000 if where is not None else None, 2),
        }),
        "parts": [
            _with_climb(s, list(range(cut + 1))),
            _with_climb(s, list(range(cut + 1, len(s)))),
        ],
        "terrain": terrain(s),
        "hr_drift": hr_drift(s),
        **pauses(s),
        "km_splits": km_splits(s) or None,
    }
    return _known(result)


def curve(s: Samples, cut: int, points: int = 200) -> list[dict]:
    """Evenly spaced means for a chart. Keeps a pause visible as missing speed.

    Means instead of single samples, so that averaging the points of a part gives
    the same heart rate as the complete data.
    """
    rows = []
    for part, first, last in ((1, 0, cut + 1), (2, cut + 1, len(s))):
        count = max(1, round(points * (last - first) / len(s)))
        for n in range(count):
            window = range(
                first + (last - first) * n // count, first + (last - first) * (n + 1) // count
            )
            if not window:
                continue
            middle = window[len(window) // 2]
            interrupted = any(
                i and s.time[i] - s.time[i - 1] > RECORDING_GAP_S for i in window
            )
            metres = None if interrupted else _covered(s, window)
            seconds = sum(s.seconds[i] for i in window)
            rows.append({
                "part": part,
                "km": _rounded(
                    s.distance[middle] / 1000 if s.distance[middle] is not None else None, 3
                ),
                "hr": _rounded(_mean(s.heartrate, s.seconds, window)),
                "altitude_m": _rounded(s.altitude[middle], 1),
                "speed_kmh": _rounded(metres / seconds * 3.6 if metres is not None else None, 1),
            })
    return rows
