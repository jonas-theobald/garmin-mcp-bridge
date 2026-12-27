"""
Turn records of both sources into the rows of a training dashboard.

The column names are German because an existing dashboard reads them. They are its
interface, like the names of a tool: renaming one leaves a chart empty.

Like the clients, this module does not know MCP. A value that was not measured is
null in every file, never 0 and never left out.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import date, datetime, timedelta
from statistics import mean

from . import analysis

RECOVERY_DAYS = 28
PLAN_DAYS = 7
MONTHS = 12

SPORTS = {
    "Lauf": ("Run", "TrailRun", "VirtualRun"),
    "Rad": (
        "Ride", "VirtualRide", "GravelRide", "MountainBikeRide", "EBikeRide",
        "EMountainBikeRide", "TrackRide", "Cyclocross", "Velomobile", "Handcycle",
    ),
    "Kraft": ("WeightTraining",),
    "Wandern und Gehen": ("Hike", "Walk", "Snowshoe"),
    "Schwimmen": ("Swim", "OpenWaterSwim"),
}
_SPORT_OF = {kind: sport for sport, kinds in SPORTS.items() for kind in kinds}
_MONTH_NAMES = (
    "Jan", "Feb", "Mär", "Apr", "Mai", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dez",
)
_PART_NAMES = {
    "highest_point": ("Aufstieg", "Abstieg"),
    "half_distance": ("1. Hälfte", "2. Hälfte"),
    "half_time": ("1. Hälfte", "2. Hälfte"),
}
# Lines of the workout syntax: a step ("- 5m Z1") or a repeat ("5x").
_WORKOUT_LINE = re.compile(r"\s*(-\s|\d+\s*x\s*$)", re.IGNORECASE)


def _scaled(value: float | None, divisor: float = 1, digits: int = 0) -> float | int | None:
    if value is None:
        return None
    return round(value / divisor, digits) if digits else round(value / divisor)


def _days(first: date, last: date) -> list[str]:
    return [(first + timedelta(days=i)).isoformat() for i in range((last - first).days + 1)]


def month_start(today: date) -> date:
    """First day of the oldest month that belongs in ``month_rows``."""
    months = today.year * 12 + today.month - MONTHS
    return date(months // 12, months % 12 + 1, 1)


def recovery_rows(today: date, garmin: dict[str, dict], wellness: dict[str, dict]) -> list[dict]:
    """One row per day, days without a measurement included.

    ``garmin`` maps dates to the fields of get_recovery, ``wellness`` to the records
    of Intervals.icu.
    """
    rows = []
    for day in _days(today - timedelta(days=RECOVERY_DAYS - 1), today):
        measured, load = garmin.get(day, {}), wellness.get(day, {})
        rows.append({
            "datum": day,
            "hrv": measured.get("hrv_last_night_ms"),
            "ruhepuls": measured.get("resting_hr"),
            "schlaf_h": measured.get("sleep_h"),
            "schlaf_score": measured.get("sleep_score"),
            "bb_max": measured.get("body_battery_high"),
            "bb_min": measured.get("body_battery_low"),
            "stress": measured.get("stress_avg"),
            "ctl": _scaled(load.get("ctl"), digits=2),
            "atl": _scaled(load.get("atl"), digits=2),
        })
    return rows


def month_rows(hrv: dict[str, float], wellness: dict[str, dict]) -> list[dict]:
    """Monthly means. ``hrv`` maps dates to Garmin's overnight average.

    Resting HR only counts on days with a measured night. Without one Garmin reports
    the lowest value of the day, which can be far above the real resting HR.
    """
    months: dict[str, dict[str, list[float]]] = {}
    for day in sorted(hrv.keys() | wellness.keys()):
        record = wellness.get(day, {})
        sleep = record.get("sleepSecs")
        night = day in hrv or sleep is not None
        values = {
            "hrv": hrv.get(day),
            "ruhepuls": record.get("restingHR") if night else None,
            "schlaf_h": None if sleep is None else sleep / 3600,
        }
        for name, value in values.items():
            if value is not None:
                columns = months.setdefault(day[:7], {})
                columns.setdefault(name, []).append(value)
    return [
        {
            "monat": _MONTH_NAMES[int(month[5:]) - 1],
            **{
                name: round(mean(columns[name]), 1) if name in columns else None
                for name in ("hrv", "ruhepuls", "schlaf_h")
            },
        }
        for month, columns in sorted(months.items())[-MONTHS:]
    ]


def activity_rows(activities: list[dict]) -> tuple[list[dict], dict[str, int]]:
    """Rows, oldest first, and how many activities of which type were left out."""
    rows = []
    left_out: Counter[str] = Counter()
    for a in sorted(activities, key=lambda a: a.get("start_date_local") or ""):
        sport = _SPORT_OF.get(a.get("type") or "")
        if sport is None:
            left_out[a.get("type") or "unknown"] += 1
            continue
        rows.append({
            "datum": (a.get("start_date_local") or "")[:10],
            "name": a.get("name"),
            "art": sport,
            "minuten": _scaled(a.get("moving_time"), 60, 1),
            "km": _scaled(a.get("distance"), 1000, 2),
            "hm": _scaled(a.get("total_elevation_gain"), digits=1),
            "load": _scaled(a.get("icu_training_load")),
            "hf": _scaled(a.get("average_heartrate")),
            "ctl": _scaled(a.get("icu_ctl"), digits=2),
        })
    return rows, dict(left_out)


def instruction(description: str | None) -> str | None:
    """The sentences of a workout description, without its machine-readable steps."""
    lines = [line.strip() for line in (description or "").splitlines() if line.strip()]
    prose = [line for line in lines if not _WORKOUT_LINE.match(line)]
    return " ".join(prose) or ", ".join(line.lstrip("- ") for line in lines) or None


def plan_rows(events: list[dict]) -> list[dict]:
    """Planned sessions and races, without notes and other calendar entries."""
    return [
        {
            "datum": (e.get("start_date_local") or "")[:10],
            "einheit": e.get("name"),
            "minuten": _scaled(e.get("moving_time"), 60),
            "load": _scaled(e.get("icu_training_load")),
            "vorgabe": instruction(e.get("description")),
        }
        for e in sorted(events, key=lambda e: e.get("start_date_local") or "")
        if e.get("category") == "WORKOUT" or (e.get("category") or "").startswith("RACE")
    ]


def session_rows(activity: dict, streams: dict[str, list]) -> tuple[dict, list[dict]] | None:
    """Key figures and curve of one session. None without per-second data."""
    samples = analysis.read_samples(streams)
    result = analysis.analyze(streams)
    if samples is None or result is None:
        return None
    unit = str(activity["id"])
    reason, cut = analysis.split_index(samples)
    started = datetime.fromisoformat(activity["start_date_local"])
    zones = activity.get("icu_hr_zone_times") or []
    first, second = result["parts"]
    figures = {
        "einheit": unit,
        "titel": f"{activity.get('name')}, {started:%d.%m.}",
        "km": _scaled(activity.get("distance"), 1000, 2),
        "hm": _scaled(activity.get("total_elevation_gain")),
        "minuten": _scaled(activity.get("moving_time"), 60, 1),
        "hf": _scaled(activity.get("average_heartrate")),
        "hf_max": _scaled(activity.get("max_heartrate")),
        "teil1": _PART_NAMES[reason][0],
        "teil2": _PART_NAMES[reason][1],
        **{f"z{n}": zones[n - 1] if n <= len(zones) else None for n in range(1, 8)},
        "hf_teil1": first.get("hr_mean"),
        "hf_teil2": second.get("hr_mean"),
        "kmh_teil1": first.get("speed_kmh"),
        "kmh_teil2": second.get("speed_kmh"),
        "pause_min": result["paused_min"],
    }
    points = [
        {
            "einheit": unit, "km": p["km"], "hf": p["hr"], "hoehe": p["altitude_m"],
            "kmh": p["speed_kmh"], "teil": p["part"],
        }
        for p in analysis.curve(samples, cut)
    ]
    return figures, points
