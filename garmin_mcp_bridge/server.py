"""
MCP server exposing Garmin training data to Claude.

Activities, streams, zones, CTL/ATL and the calendar come from Intervals.icu.
Recovery data comes from Garmin's own Personal API and is optional: without a
Garmin key only the recovery tools report an error. With one, check_connection
also compares the activities of both sources.

Transport is stdio: Claude Desktop launches this file as a subprocess. All
domain logic lives in client.py and garmin_client.py, so swapping in an HTTP
transport later means replacing only the final ``mcp.run()`` call.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import mean, stdev
from typing import Any

from mcp.server.fastmcp import FastMCP

from . import analysis, dashboard
from .client import IntervalsClient, IntervalsError, summarize_stream
from .garmin_client import (
    GarminAuthError,
    GarminError,
    GarminPersonalClient,
    key_expiry,
    parse_date,
)
from .local_files import enclosing_git_repository, write_json

mcp = FastMCP("intervals-icu")

_client: IntervalsClient | None = None
_garmin_client: GarminPersonalClient | None = None


def client() -> IntervalsClient:
    """Lazily construct the client so a missing key surfaces as a tool error."""
    global _client
    if _client is None:
        _client = IntervalsClient()
    return _client


def garmin_client() -> GarminPersonalClient:
    """Lazily construct the Garmin client; raises if no Garmin key is set."""
    global _garmin_client
    if _garmin_client is None:
        _garmin_client = GarminPersonalClient()
    return _garmin_client


def _default_range(days: int) -> tuple[str, str]:
    today = date.today()
    return (today - timedelta(days=days)).isoformat(), today.isoformat()


# Summary keys worth returning. The raw activity payload has 200+ fields, most
# of which are cycling power metrics that are noise for a trail block.
_ACTIVITY_FIELDS = [
    "id", "start_date_local", "name", "type", "description",
    "distance", "moving_time", "elapsed_time", "total_elevation_gain",
    "average_speed", "max_speed", "pace", "gap",
    "average_heartrate", "max_heartrate", "icu_hr_zone_times",
    "icu_training_load", "icu_intensity", "icu_efficiency_factor",
    "icu_atl", "icu_ctl", "trimp", "calories", "feel", "perceived_exertion",
    "average_cadence", "icu_average_watts", "decoupling",
]

_WELLNESS_FIELDS = [
    "id", "hrv", "hrvSDNN", "restingHR", "sleepSecs", "sleepScore",
    "sleepQuality", "weight", "readiness", "fatigue", "soreness", "stress",
    "mood", "motivation", "injury", "steps", "ctl", "atl", "rampRate",
    "vo2max", "respiration", "spO2",
]

# compare_to_baseline: output field -> (path in the wellness record, divisor).
_BASELINE_FIELDS = {
    "hrv_ms": (("hrv",), None),
    "resting_hr": (("restingHR",), None),
    "sleep_h": (("sleepSecs",), 3600),
    "sleep_score": (("sleepScore",), None),
}
_RECENT_DAYS = 7
_BASELINE_DAYS = 60
# With fewer values than this, a mean or a spread says too little to judge by.
_RECENT_MIN_VALUES = 3
_BASELINE_MIN_VALUES = 20
# In standard deviations of the daily values. Half a deviation is common for a
# weekly HRV mean, but it flags so many ordinary weeks that a flag means little.
_NORMAL_RANGE_SD = 1
_UNUSUAL_DAY_SD = 2


# get_recovery returns one row per day, and Garmin needs a request per 31 nights.
_RECOVERY_MAX_DAYS = 366

# Output field -> (path in Garmin's record, divisor). Garmin reports stress
# durations in milliseconds and sleep in seconds.
_RECOVERY_DAILY_FIELDS = {
    "stress_avg": (("stress", "avgLevel"), None),
    "stress_max": (("stress", "maxLevel"), None),
    "stress_rest_min": (("stress", "restDurationInMillis"), 60_000),
    "stress_low_min": (("stress", "lowStressDurationInMillis"), 60_000),
    "stress_medium_min": (("stress", "mediumStressDurationInMillis"), 60_000),
    "stress_high_min": (("stress", "highStressDurationInMillis"), 60_000),
    "body_battery_charged": (("bodyBattery", "chargedValue"), None),
    "body_battery_drained": (("bodyBattery", "drainedValue"), None),
    "body_battery_high": (("bodyBattery", "maxValue"), None),
    "body_battery_low": (("bodyBattery", "minValue"), None),
    "resting_hr": (("heartRate", "restingValue"), None),
}
# The parts of stress.totalDurationInMillis.
_STRESS_LEVEL_KEYS = (
    "restDurationInMillis",
    "lowStressDurationInMillis",
    "mediumStressDurationInMillis",
    "highStressDurationInMillis",
)
_STRESS_OTHER_KEYS = ("activityDurationInMillis", "uncategorizedDurationInMillis")
_RECOVERY_HRV_FIELDS = {
    "hrv_last_night_ms": (("lastNightAvg",), None),
    "hrv_weekly_ms": (("weeklyAvg",), None),
    "hrv_status": (("status",), None),
}
_RECOVERY_SLEEP_FIELDS = {
    "sleep_h": (("sleepTimeSeconds",), 3600),
    "sleep_score": (("sleepScores", "overall", "value"), None),
}

# A week without a single value for a field is worth a warning in get_recovery.
_SUSPICIOUS_ABSENCE_DAYS = 7

# check_connection and the archive job compare the two sources this far back.
_SYNC_CHECK_DAYS = 30
# A new activity takes a while to reach Intervals.icu. That is not a gap yet.
_SYNC_GRACE = timedelta(hours=1)
_SYNC_START_TOLERANCE = timedelta(minutes=5)
_SYNC_LISTED = 10
# Rounding explains 1 ms. More than this changes how a night is judged.
_HRV_TOLERANCE_MS = 5

_SLEEP_STAGE_FIELDS = {
    "deep_min": (("deepSleepSeconds",), 60),
    "light_min": (("lightSleepSeconds",), 60),
    "rem_min": (("remSleepSeconds",), 60),
    "awake_min": (("awakeSleepSeconds",), 60),
    "unmeasurable_min": (("unmeasurableSleepSeconds",), 60),
}
# Only the stage components carry a value and a usable optimal range; Garmin
# rates duration, awakenings, restlessness and stress by qualifier alone.
_SLEEP_SCORE_FIELDS = {
    "overall": (("overall", "value"), None),
    "qualifier": (("overall", "qualifierKey"), None),
    "duration_qualifier": (("totalDuration", "qualifierKey"), None),
    "awakenings_qualifier": (("awakeCount", "qualifierKey"), None),
    "restlessness_qualifier": (("restlessness", "qualifierKey"), None),
    "stress_qualifier": (("stress", "qualifierKey"), None),
    "deep_percent": (("deepPercentage", "value"), None),
    "deep_percent_optimal_min": (("deepPercentage", "optimalStart"), None),
    "deep_percent_optimal_max": (("deepPercentage", "optimalEnd"), None),
    "deep_qualifier": (("deepPercentage", "qualifierKey"), None),
    "light_percent": (("lightPercentage", "value"), None),
    "light_percent_optimal_min": (("lightPercentage", "optimalStart"), None),
    "light_percent_optimal_max": (("lightPercentage", "optimalEnd"), None),
    "light_qualifier": (("lightPercentage", "qualifierKey"), None),
    "rem_percent": (("remPercentage", "value"), None),
    "rem_percent_optimal_min": (("remPercentage", "optimalStart"), None),
    "rem_percent_optimal_max": (("remPercentage", "optimalEnd"), None),
    "rem_qualifier": (("remPercentage", "qualifierKey"), None),
}


def _pick(record: dict, fields: list[str]) -> dict:
    return {k: record[k] for k in fields if record.get(k) is not None}


def _extract(record: dict, fields: dict[str, tuple[tuple[str, ...], int | None]]) -> dict:
    """Flatten allowlisted nested fields. Missing stays missing, 0 stays 0."""
    out = {}
    for name, (path, divisor) in fields.items():
        value: Any = record
        for key in path:
            value = value.get(key) if isinstance(value, dict) else None
        if value is not None:
            out[name] = round(value / divisor, 2) if divisor else value
    return out


def against_baseline(values: dict[str, float], recent_from: str) -> dict:
    """Compare the values since ``recent_from`` with the ones before.

    ``values`` maps ISO dates to measurements and lacks the days without one.
    The recent days are not part of the baseline, or they would hide their own
    deviation.
    """
    recent = {day: v for day, v in values.items() if day >= recent_from}
    usual = [v for day, v in values.items() if day < recent_from]
    result: dict[str, Any] = {
        "status": "not_enough_data",
        "recent_values": len(recent),
        "baseline_values": len(usual),
    }
    if recent:
        latest = max(recent)
        result["latest"] = {"date": latest, "value": recent[latest]}
        result["recent_mean"] = round(mean(recent.values()), 2)
    if len(usual) < _BASELINE_MIN_VALUES:
        return result

    centre, spread = mean(usual), stdev(usual)

    def position(value: float, width: int) -> str:
        # Rounded like the output, so that a status never contradicts the numbers.
        if value < round(centre - width * spread, 2):
            return "below"
        return "above" if value > round(centre + width * spread, 2) else "normal"

    result["baseline_mean"] = round(centre, 2)
    result["normal_low"] = round(centre - _NORMAL_RANGE_SD * spread, 2)
    result["normal_high"] = round(centre + _NORMAL_RANGE_SD * spread, 2)
    if len(recent) >= _RECENT_MIN_VALUES:
        result["status"] = position(result["recent_mean"], _NORMAL_RANGE_SD)
    result["unusual_days"] = [
        {"date": day, "value": recent[day], "status": position(recent[day], _UNUSUAL_DAY_SD)}
        for day in sorted(recent)
        if position(recent[day], _UNUSUAL_DAY_SD) != "normal"
    ]
    return result


def with_zero_stress(record: dict) -> dict:
    """Put back the stress levels that Garmin leaves out of a day at 0 minutes.

    Garmin omits a level that was never reached instead of sending 0, which
    would drop those days from the mean. The durations of a day add up to its
    total to the millisecond, so if the ones present already do, the absent ones
    are 0. Otherwise they are unknown and stay missing.
    """
    stress = record.get("stress")
    if not isinstance(stress, dict):
        return record
    total = stress.get("totalDurationInMillis")
    present = sum(stress.get(k) or 0 for k in _STRESS_LEVEL_KEYS + _STRESS_OTHER_KEYS)
    # A total of 0 means nothing was measured, not a day without stress.
    if not total or present != total:
        return record
    zeros = {k: 0 for k in _STRESS_LEVEL_KEYS if stress.get(k) is None}
    return record | {"stress": stress | zeros}


def never_reported(records: list[dict], fields: dict) -> list[str]:
    """Allowlisted fields that no record contains.

    Missing fields are dropped silently, so a field Garmin renames would vanish
    without an error. Over enough days its complete absence is suspicious.
    """
    seen = {name for record in records for name in _extract(record, fields)}
    return [name for name in fields if name not in seen]


def missing_in_intervals(garmin: list[dict], intervals: list[dict]) -> list[dict]:
    """Garmin activities that have no counterpart among the Intervals.icu ones.

    What Intervals.icu gets from Garmin directly carries Garmin's id as its
    external_id. Anything that took another way, such as Strava or an upload,
    does not and is recognised by its start time.
    """
    ids = {str(a.get("external_id")) for a in intervals}
    starts = [
        datetime.fromisoformat(a["start_date_local"])
        for a in intervals if a.get("start_date_local")
    ]
    synced_before = datetime.now(timezone.utc).replace(tzinfo=None) - _SYNC_GRACE

    def arrived(activity: dict) -> bool:
        if str(activity["activityId"]) in ids:
            return True
        start = datetime.fromisoformat(activity["startTimeLocal"])
        return any(abs(start - other) <= _SYNC_START_TOLERANCE for other in starts)

    return [
        a for a in garmin
        if datetime.fromisoformat(a["endTimeGMT"]) < synced_before and not arrived(a)
    ]


def activity_sync(
    intervals: IntervalsClient, garmin: GarminPersonalClient, days: int = _SYNC_CHECK_DAYS
) -> dict:
    """Compare the activities of both sources. Raises if one cannot be read."""
    today = date.today()
    oldest = today - timedelta(days=days)
    recorded = garmin.list_activities(oldest.isoformat(), today.isoformat())
    # The two can disagree on the time zone and thus on the date of an activity.
    day = timedelta(days=1)
    synced = intervals.list_activities((oldest - day).isoformat(), (today + day).isoformat())

    missing = missing_in_intervals(recorded, synced)
    result: dict[str, Any] = {
        "checked": True,
        "days": days,
        "garmin_activities": len(recorded),
        "missing_count": len(missing),
    }
    if missing:
        result["missing"] = [
            {
                "start_date_local": a["startTimeLocal"],
                "type": (a.get("activityType") or {}).get("typeKey"),
            }
            for a in missing[:_SYNC_LISTED]
        ]
        result["note"] = (
            "Garmin has activities that Intervals.icu lacks, so load totals and CTL/ATL "
            "are too low. Tell the user. The gap can be filled with 'Download old data' "
            "in the Intervals.icu settings. If new activities do not arrive either, "
            "disconnect the two in Intervals.icu and in Garmin Connect, then connect them "
            "again. It is no fault if the user excluded that activity type from the sync "
            "or deleted the activity in Intervals.icu."
        )
    return result


def hrv_comparison(
    intervals: IntervalsClient, garmin: GarminPersonalClient, days: int = _SYNC_CHECK_DAYS
) -> dict:
    """Compare the overnight HRV of both sources. Raises if one cannot be read."""
    oldest, newest = _default_range(days)
    measured = {
        r["calendarDate"]: r["lastNightAvg"]
        for r in garmin.get_hrv_summaries(oldest, newest) if r.get("lastNightAvg") is not None
    }
    copied = {
        r["id"]: r["hrv"]
        for r in intervals.get_wellness(oldest, newest) if r.get("hrv") is not None
    }
    nights = sorted(measured.keys() & copied.keys(), reverse=True)
    differing = [d for d in nights if abs(measured[d] - copied[d]) > _HRV_TOLERANCE_MS]
    result: dict[str, Any] = {
        "checked": True,
        "days": days,
        "compared_nights": len(nights),
        "differing_count": len(differing),
    }
    if differing:
        result["differing"] = [
            {"date": d, "garmin_ms": measured[d], "intervals_ms": copied[d]}
            for d in differing[:_SYNC_LISTED]
        ]
        result["note"] = (
            "Use Garmin's value for these nights, which is the original and what "
            "get_recovery returns. get_wellness and compare_to_baseline use the one of "
            "Intervals.icu. It can be corrected by hand in the Intervals.icu calendar."
        )
    return result


# ------------------------------------------------------------------ read tools


@mcp.tool()
def get_athlete_profile() -> dict:
    """Get athlete profile: thresholds, HR/pace zones, FTP, weight, sport settings.

    Call this first in a coaching session. Zone boundaries are needed to
    interpret every other number, and to write workouts with correct targets.
    """
    athlete = client().get_athlete()
    profile = _pick(athlete, [
        "id", "name", "sex", "bio", "city", "country", "timezone",
        "icu_weight", "icu_resting_hr", "email",
    ])

    sports = []
    for setting in athlete.get("sportSettings") or []:
        sports.append(_pick(setting, [
            "types", "ftp", "lthr", "max_hr", "threshold_pace",
            "hr_zones", "hr_zone_names", "pace_zones", "pace_zone_names",
            "power_zones", "warmup_time", "cooldown_time",
        ]))
    profile["sport_settings"] = sports
    return profile


@mcp.tool()
def list_activities(
    oldest: str | None = None,
    newest: str | None = None,
    days_back: int = 14,
    activity_type: str | None = None,
) -> dict:
    """List completed activities with training load, HR and elevation.

    Args:
        oldest: Start date YYYY-MM-DD. Defaults to ``days_back`` before today.
        newest: End date YYYY-MM-DD (inclusive). Defaults to today.
        days_back: Used only when explicit dates are omitted.
        activity_type: Optional filter, e.g. "Run", "Ride", "Hike",
            "WeightTraining". Matched case-insensitively.
    """
    if not oldest or not newest:
        default_oldest, default_newest = _default_range(days_back)
        oldest = oldest or default_oldest
        newest = newest or default_newest

    activities = client().list_activities(oldest, newest)
    if activity_type:
        wanted = activity_type.lower()
        activities = [a for a in activities if (a.get("type") or "").lower() == wanted]

    rows = [_pick(a, _ACTIVITY_FIELDS) for a in activities]
    total_time = sum(a.get("moving_time") or 0 for a in activities)
    return {
        "range": {"oldest": oldest, "newest": newest},
        "count": len(rows),
        "totals": {
            "moving_time_h": round(total_time / 3600, 2),
            "distance_km": round(sum(a.get("distance") or 0 for a in activities) / 1000, 2),
            "elevation_gain_m": round(
                sum(a.get("total_elevation_gain") or 0 for a in activities)
            ),
            "training_load": round(sum(a.get("icu_training_load") or 0 for a in activities)),
        },
        "activities": rows,
    }


@mcp.tool()
def get_activity(activity_id: str, include_intervals: bool = True) -> dict:
    """Get one activity in detail, optionally with detected intervals/laps.

    Use for post-session analysis: how each interval actually went, HR drift,
    and where elevation was gained. Activity ids look like "i55751783".
    """
    activity = client().get_activity(activity_id, intervals=include_intervals)
    result = _pick(activity, _ACTIVITY_FIELDS + [
        "icu_zone_times", "icu_hr_zone_times", "icu_pace_zone_times",
        "icu_weighted_avg_watts", "lthr", "threshold_pace", "max_hr",
        "session_rpe", "compliance", "icu_recording_time",
    ])
    if include_intervals:
        result["intervals"] = [
            _pick(iv, [
                "type", "label", "distance", "moving_time", "average_heartrate",
                "max_heartrate", "average_speed", "gap", "total_elevation_gain",
                "average_gradient", "zone", "intensity", "decoupling",
                "average_cadence", "average_watts",
            ])
            for iv in (activity.get("icu_intervals") or [])
        ]
    return result


@mcp.tool()
def get_activity_streams(
    activity_id: str,
    types: list[str] | None = None,
) -> dict:
    """Get time-series streams for an activity, downsampled to ~200 points each.

    Args:
        activity_id: e.g. "i55751783".
        types: Stream names. Defaults to heartrate, altitude, velocity_smooth,
            distance, cadence, grade_smooth. Others: watts, temp, latlng,
            time, moving, fixed_watts.

    Returns min/max/mean plus a downsampled series per stream. Full per-second
    data is deliberately not returned: a long trail run is >10k samples per
    stream and the shape is what matters for coaching, not every sample.
    """
    types = types or [
        "heartrate", "altitude", "velocity_smooth", "distance",
        "cadence", "grade_smooth",
    ]
    streams = client().get_streams(activity_id, types)
    return {
        "activity_id": activity_id,
        "streams": [
            summarize_stream(s.get("type", "unknown"), s.get("data") or [])
            for s in streams
        ],
    }


def _full_streams(activity_id: str) -> dict[str, list]:
    streams = client().get_streams(activity_id, list(analysis.STREAMS))
    return {s["type"]: s.get("data") or [] for s in streams if s.get("type")}


@mcp.tool()
def analyze_activity(activity_id: str, split_km: float | None = None) -> dict:
    """Evaluate one activity on its complete per-second data.

    Use this for section means, kilometre splits, uphill against downhill, heart
    rate drift and pauses. Do not work these out from get_activity_streams, whose
    ~200 points are too coarse.

    Args:
        activity_id: e.g. "i55751783".
        split_km: Where to divide the activity into two parts. By default that is
            the highest point if there is a climb of 200 m or more with enough
            distance on both sides, otherwise half the distance.

    Returns (km, minutes, km/h, bpm, metres; what was not measured is absent):
        split: where the two parts meet and why there: highest_point,
            half_distance, half_time (no distance recorded) or given_km.
        parts: the first and the second part. ``minutes`` is recorded time,
            ``moving_min`` excludes standing. Speed refers to moving time, heart
            rate to all recorded time.
        terrain: the same for all uphill, flat and downhill sections together;
            uphill and downhill mean a grade of more than 3 %.
        hr_drift: heart rate of the first and second half of the moving time.
            Only says something about endurance if effort and terrain were steady.
        pauses: interruptions of a minute or more, with position and minutes after
            the start. ``recording_paused``: the watch was stopped. ``standing``:
            it kept recording. paused_min and standing_min are the totals and
            include shorter ones.
        km_splits: one row per kilometre.
        climb_m, descent_m: from altitude changes of 2 m and more, so they can
            differ by some percent from Garmin's total.
    """
    activity = client().get_activity(activity_id)
    result = analysis.analyze(_full_streams(activity_id), split_km)
    head = _pick(activity, ["id", "name", "type", "start_date_local"])
    if result is None:
        return {**head, "note": "This activity has no recorded time series."}
    return head | result


@mcp.tool()
def get_wellness(
    oldest: str | None = None,
    newest: str | None = None,
    days_back: int = 14,
) -> dict:
    """Get daily wellness: HRV, resting HR, sleep, weight, CTL/ATL, soreness.

    This is the autoregulation input. Check it before prescribing a hard
    session, and compare HRV and resting HR against the athlete's own recent
    baseline rather than population norms. compare_to_baseline does that
    calculation; the means here cover the requested range only.
    """
    if not oldest or not newest:
        default_oldest, default_newest = _default_range(days_back)
        oldest = oldest or default_oldest
        newest = newest or default_newest

    records = [_pick(r, _WELLNESS_FIELDS) for r in client().get_wellness(oldest, newest)]

    def _mean(key: str) -> float | None:
        vals = [r[key] for r in records if isinstance(r.get(key), (int, float))]
        return round(sum(vals) / len(vals), 2) if vals else None

    return {
        "range": {"oldest": oldest, "newest": newest},
        "count": len(records),
        "baselines": {
            "hrv_mean": _mean("hrv"),
            "resting_hr_mean": _mean("restingHR"),
            "sleep_h_mean": round(_mean("sleepSecs") / 3600, 2) if _mean("sleepSecs") else None,
            "weight_mean": _mean("weight"),
        },
        "days": records,
    }


@mcp.tool()
def compare_to_baseline(newest: str | None = None) -> dict:
    """Compare HRV, resting HR and sleep of the last 7 days with the 60 days before.

    Use this instead of calculating baselines from get_wellness. It answers
    whether the athlete's recovery is currently unusual for them.

    Args:
        newest: Last of the 7 days, YYYY-MM-DD. Defaults to today, which
            includes last night once the watch has synced.

    Per metric (hrv_ms: overnight rMSSD, resting_hr: bpm, sleep_h: hours,
    sleep_score: 0-100):
        status: where recent_mean lies relative to normal_low and normal_high:
            "below", "normal" or "above". "not_enough_data" with fewer than 3
            recent or 20 baseline values; do not draw a conclusion then.
        recent_mean, baseline_mean: means of the 7 and of the 60 days.
        normal_low, normal_high: baseline_mean plus and minus one standard
            deviation of the daily values.
        latest: the most recent value with its date. It may be some days old.
        unusual_days: recent days more than two standard deviations from
            baseline_mean. About 1 day in 20 does so by chance.
        recent_values, baseline_values: number of days with a measurement.

    "below" and "above" are directions, not verdicts: low HRV and high resting
    HR point to strain, illness, alcohol or poor sleep, most of all together
    and over several days. A single flag is weak evidence. This is neither a
    readiness score nor a diagnosis; ask the athlete how they feel.
    """
    end = parse_date(newest) if newest else date.today()
    recent_from = end - timedelta(days=_RECENT_DAYS - 1)
    baseline_from = recent_from - timedelta(days=_BASELINE_DAYS)

    records = client().get_wellness(baseline_from.isoformat(), end.isoformat())
    days = {r["id"]: _extract(r, _BASELINE_FIELDS) for r in records}
    return {
        "recent": {"oldest": recent_from.isoformat(), "newest": end.isoformat()},
        "baseline": {
            "oldest": baseline_from.isoformat(),
            "newest": (recent_from - timedelta(days=1)).isoformat(),
        },
        "metrics": {
            name: against_baseline(
                {day: values[name] for day, values in days.items() if name in values},
                recent_from.isoformat(),
            )
            for name in _BASELINE_FIELDS
        },
    }


@mcp.tool()
def list_planned_workouts(
    oldest: str | None = None,
    newest: str | None = None,
    days_ahead: int = 14,
) -> dict:
    """List calendar events: planned workouts, notes and races.

    Use before writing a new week so existing plan entries are not duplicated.
    Every event id returned here can be passed to ``delete_planned_workout``.
    """
    today = date.today()
    oldest = oldest or today.isoformat()
    newest = newest or (today + timedelta(days=days_ahead)).isoformat()

    events = client().list_events(oldest, newest)
    return {
        "range": {"oldest": oldest, "newest": newest},
        "count": len(events),
        "events": [
            _pick(e, [
                "id", "start_date_local", "category", "name", "description",
                "type", "moving_time", "distance", "icu_training_load",
                "icu_intensity", "target", "external_id", "color",
            ])
            for e in events
        ],
    }


# ------------------------------------------- recovery tools (Garmin Personal API)


@mcp.tool()
def get_recovery(
    oldest: str | None = None,
    newest: str | None = None,
    days_back: int = 14,
) -> dict:
    """Get daily recovery data from Garmin: stress, Body Battery, HRV, sleep.

    Source: Garmin's official Personal API, not Intervals.icu. Needs the
    optional GARMIN_PERSONAL_API_KEY. This is the only source here for Garmin's
    stress score and Body Battery. For CTL/ATL, weight and subjective wellness
    use get_wellness. HRV here and in get_wellness should match, since both
    originate from the watch; they are not two independent measurements.

    Args:
        oldest: Start date YYYY-MM-DD. Defaults to ``days_back`` before today.
        newest: End date YYYY-MM-DD (inclusive). Defaults to today.
        days_back: Used only when explicit dates are omitted.

    A call covers at most 366 days, both ends included.

    Fields per day:
        stress_avg, stress_max: Garmin stress level, 0-100.
        stress_rest_min, stress_low_min, stress_medium_min, stress_high_min:
            minutes spent at each level.
        body_battery_charged, body_battery_drained: points gained and lost.
        body_battery_high, body_battery_low: highest and lowest level, 5-100.
        resting_hr: bpm.
        hrv_last_night_ms, hrv_weekly_ms: overnight average and 7-day average
            in milliseconds. hrv_status: Garmin's rating, e.g. BALANCED.
        sleep_h: hours asleep without naps. sleep_score: 0-100.

    A field that is absent was not reported by Garmin; it does not mean 0.
    Days without any data are left out. Values for today are still changing,
    and ``means`` includes them. If one of Garmin's endpoints fails, the rest
    is returned and ``warnings`` names what is missing. ``warnings`` also names
    fields without a single value in a week or more; pass that on to the user.
    """
    if not oldest or not newest:
        default_oldest, default_newest = _default_range(days_back)
        oldest = oldest or default_oldest
        newest = newest or default_newest

    if (parse_date(newest) - parse_date(oldest)).days >= _RECOVERY_MAX_DAYS:
        raise GarminError(
            f"{oldest} to {newest} is more than {_RECOVERY_MAX_DAYS} days. "
            "Ask for a shorter range."
        )

    api = garmin_client()

    def daily_summaries(start: str, end: str) -> list[dict]:
        return [with_zero_stress(r) for r in api.get_daily_summaries(start, end)]

    sources = [
        ("stress, Body Battery and resting HR", daily_summaries, _RECOVERY_DAILY_FIELDS),
        ("HRV", api.get_hrv_summaries, _RECOVERY_HRV_FIELDS),
        ("sleep", api.get_sleep_summaries, _RECOVERY_SLEEP_FIELDS),
    ]
    days: dict[str, dict] = {}
    warnings = []
    notices = []
    for label, fetch, fields in sources:
        try:
            records = fetch(oldest, newest)
        except GarminAuthError:
            raise
        except GarminError as exc:
            warnings.append(f"No {label}: {exc}")
            continue
        for record in records:
            values = _extract(record, fields)
            if values:
                days.setdefault(record["calendarDate"], {}).update(values)
        absent = never_reported(records, fields)
        if absent and len(records) >= _SUSPICIOUS_ABSENCE_DAYS:
            notices.append(
                f"Garmin sent {len(records)} days of {label} but never a value for "
                f"{', '.join(absent)}. If the Garmin app shows one, the API has changed."
            )

    if len(warnings) == len(sources):
        raise GarminError(" ".join(warnings))

    rows = [{"date": day, **days[day]} for day in sorted(days)]
    means = {}
    for _, _, fields in sources:
        for name in fields:
            values = [r[name] for r in rows if isinstance(r.get(name), (int, float))]
            if values:
                means[name] = round(sum(values) / len(values), 2)

    result = {
        "range": {"oldest": oldest, "newest": newest},
        "count": len(rows),
        "means": means,
        "days": rows,
    }
    if warnings or notices:
        result["warnings"] = warnings + notices
    return result


def _sleep_time(record: dict, edge: str) -> str | None:
    """Local time with UTC offset for ``edge`` ("Start" or "End") of the night.

    Garmin sends both as epoch milliseconds, the local one shifted by the UTC
    offset. The difference is that offset.
    """
    utc_ms = record.get(f"sleep{edge}TimestampGMT")
    local_ms = record.get(f"sleep{edge}TimestampLocal")
    if utc_ms is None or local_ms is None:
        return None
    offset = timezone(timedelta(milliseconds=local_ms - utc_ms))
    return datetime.fromtimestamp(utc_ms / 1000, offset).isoformat(timespec="minutes")


@mcp.tool()
def get_sleep_detail(date: str) -> dict:
    """Get one night in detail: sleep stages, score and timing.

    Source: Garmin's official Personal API, not Intervals.icu. Needs the
    optional GARMIN_PERSONAL_API_KEY. For several nights use get_recovery.

    Args:
        date: YYYY-MM-DD. Garmin files a night under the day of waking up.

    Returns ``start`` and ``end`` in local time with UTC offset, ``sleep_h`` as
    hours asleep without naps, ``nap_min``, ``awakenings`` as a count,
    ``stages`` in minutes, and ``score``: overall 0-100 plus what went into it.
    Qualifiers are POOR, FAIR, GOOD or EXCELLENT. Deep, light and REM sleep are
    also given in percent of the night with Garmin's optimal range. A field
    that is absent was not reported by Garmin; it does not mean 0.
    """
    record = garmin_client().get_sleep(date)
    if record.get("sleepTimeSeconds") is None:
        return {"date": date, "note": "Garmin has no recorded sleep for this date."}

    result = {
        "date": date,
        "start": _sleep_time(record, "Start"),
        "end": _sleep_time(record, "End"),
        **_extract(record, {
            "sleep_h": (("sleepTimeSeconds",), 3600),
            "nap_min": (("napTimeSeconds",), 60),
            "awakenings": (("awakeCount",), None),
        }),
        "stages": _extract(record, _SLEEP_STAGE_FIELDS),
        "score": _extract(record.get("sleepScores") or {}, _SLEEP_SCORE_FIELDS),
    }
    return {k: v for k, v in result.items() if v is not None and v != {}}


# -------------------------------------------------------------- dashboard export


def _export_folder() -> Path:
    configured = os.environ.get("DASHBOARD_EXPORT_DIR", "").strip()
    if not configured:
        raise ValueError(
            "DASHBOARD_EXPORT_DIR is not set. Add the target folder to the env block of "
            "the server entry and restart the client."
        )
    folder = Path(configured).expanduser()
    if not folder.is_absolute():
        raise ValueError(f"DASHBOARD_EXPORT_DIR has to be an absolute path, not {configured!r}.")
    repository = enclosing_git_repository(folder.resolve())
    if repository:
        raise ValueError(
            f"{folder} is inside the Git repository {repository}. Health data must not end "
            "up in a commit; choose another folder."
        )
    # A typo would otherwise create a folder nobody looks into.
    if not folder.parent.is_dir():
        raise ValueError(f"{folder.parent} does not exist, so the export has no place to go.")
    return folder


def _recovery_and_months(today: date) -> dict[str, list[dict]]:
    start = dashboard.month_start(today).isoformat()
    recent = (today - timedelta(days=dashboard.RECOVERY_DAYS - 1)).isoformat()
    end = today.isoformat()
    wellness = {r["id"]: r for r in client().get_wellness(start, end)}

    # Unlike get_recovery, an endpoint that fails stops the export of these files:
    # in a file nobody could tell the outage from a night without a measurement.
    api = garmin_client()
    days: dict[str, dict] = {}
    hrv = {}
    for record in api.get_hrv_summaries(start, end):
        values = _extract(record, _RECOVERY_HRV_FIELDS)
        days.setdefault(record["calendarDate"], {}).update(values)
        if "hrv_last_night_ms" in values:
            hrv[record["calendarDate"]] = values["hrv_last_night_ms"]
    for records, fields in (
        (api.get_daily_summaries(recent, end), _RECOVERY_DAILY_FIELDS),
        (api.get_sleep_summaries(recent, end), _RECOVERY_SLEEP_FIELDS),
    ):
        for record in records:
            days.setdefault(record["calendarDate"], {}).update(_extract(record, fields))
    return {
        "erholung.json": dashboard.recovery_rows(today, days, wellness),
        "monate.json": dashboard.month_rows(hrv, wellness),
    }


def _describe(rows: list[dict]) -> dict:
    """Enough to check a file without reading it: size, period and gaps."""
    result: dict[str, Any] = {"rows": len(rows)}
    if rows and "datum" in rows[0]:
        result |= {"from": rows[0]["datum"], "to": rows[-1]["datum"]}
    missing = {k: sum(r[k] is None for r in rows) for k in (rows[0] if rows else {})}
    if any(missing.values()):
        result["missing_values"] = {k: n for k, n in missing.items() if n}
    return result


@mcp.tool()
def export_dashboard_data(
    activities_since: str, session_ids: list[str] | None = None
) -> dict:
    """Write the data files of the training dashboard to the local disk.

    Use this instead of copying values from other tools by hand. The files go to
    the folder in DASHBOARD_EXPORT_DIR, replacing those of the last export; no
    other file is touched and nothing is sent anywhere. Each is
    ``{"rows": [...]}`` in ascending order, with null for what was not measured.

    Args:
        activities_since: First day of einheiten.json, YYYY-MM-DD.
        session_ids: Activities to take apart, e.g. ["i55751783"]. Without them
            analyse.json and verlauf.json stay as they are.

    Files:
        erholung.json: the last 28 days including today. HRV, resting HR, sleep,
            Body Battery and stress from Garmin, CTL and ATL from Intervals.icu.
        monate.json: means per month, at most 12. HRV from Garmin. Resting HR only of
            days with a measured night.
        einheiten.json: activities from Intervals.icu. Types without a category
            of their own, such as breathing exercises, are counted in left_out.
        plan.json: planned sessions and races of the 7 days after today.
        analyse.json, verlauf.json: key figures and ~200 points per session, worked
            out on per-second data. Never contains GPS positions.

    Returns no measurements, only what is needed to check the export: rows,
    period, totals and missing values per file. A file listed in ``failed`` was not
    written and still holds the data of an earlier export; tell the user.
    ``devices`` names what recorded the activities, for the source line that
    Garmin's brand guidelines ask for.
    """
    folder = _export_folder()
    today = date.today()
    since = parse_date(activities_since)
    files: dict[str, list[dict]] = {}
    details: dict[str, dict] = {}
    failed: dict[str, str] = {}
    devices: set[str] = set()

    def activities() -> dict[str, list[dict]]:
        found = client().list_activities(since.isoformat(), today.isoformat())
        rows, left_out = dashboard.activity_rows(found)
        devices.update(a["device_name"] for a in found if a.get("device_name"))
        details["einheiten.json"] = {
            "totals": {
                name: round(sum(r[name] or 0 for r in rows), 1)
                for name in ("minuten", "km", "hm", "load")
            },
            **({"left_out": left_out} if left_out else {}),
        }
        return {"einheiten.json": rows}

    def plan() -> dict[str, list[dict]]:
        first, last = today + timedelta(days=1), today + timedelta(days=dashboard.PLAN_DAYS)
        events = client().list_events(first.isoformat(), last.isoformat())
        return {"plan.json": dashboard.plan_rows(events)}

    def sessions() -> dict[str, list[dict]]:
        figures, points = [], []
        for activity_id in session_ids or []:
            rows = dashboard.session_rows(
                client().get_activity(activity_id), _full_streams(activity_id)
            )
            if rows is None:
                raise IntervalsError(f"{activity_id} has no recorded time series.")
            figures.append(rows[0])
            points.extend(rows[1])
        return {"analyse.json": figures, "verlauf.json": points}

    steps = [
        (("erholung.json", "monate.json"), lambda: _recovery_and_months(today)),
        (("einheiten.json",), activities),
        (("plan.json",), plan),
    ]
    if session_ids:
        steps.append((("analyse.json", "verlauf.json"), sessions))
    for names, build in steps:
        try:
            files |= build()
        except (IntervalsError, GarminError) as exc:
            failed |= dict.fromkeys(names, str(exc))
    if not files:
        raise IntervalsError("Nothing was exported. " + " ".join(dict.fromkeys(failed.values())))

    for name, rows in files.items():
        write_json(folder / name, {"rows": rows})
    result: dict[str, Any] = {
        "folder": str(folder),
        "written": {name: _describe(rows) | details.get(name, {}) for name, rows in files.items()},
        "devices": sorted(devices),
    }
    if failed:
        result["failed"] = failed
    return result


# ----------------------------------------------------------------- write tools


@mcp.tool()
def create_planned_workout(
    start_date: str,
    name: str,
    description: str,
    activity_type: str = "Run",
    moving_time: int | None = None,
    target: str = "HR",
    training_load: int | None = None,
    external_id: str | None = None,
) -> dict:
    """Create a structured planned workout on the Intervals.icu calendar.

    Intervals.icu syncs planned workouts to a connected Garmin Connect account,
    so this is the path for getting a session onto the watch. See the README
    caveat: confirm the first workout actually reaches Garmin before relying
    on this in a training block.

    Args:
        start_date: Local date YYYY-MM-DD. Time is forced to 00:00:00, which
            the API requires for calendar events.
        name: Short session title, e.g. "3x8min Schwelle".
        description: Workout in Intervals.icu syntax (see below).
        activity_type: "Run", "Ride", "Hike", "WeightTraining", "Swim".
        moving_time: Total duration in seconds. Optional; Intervals.icu derives
            it from the parsed description.
        target: "HR", "PACE" or "POWER". Use "HR" for trail and hiking work
            where pace is meaningless on steep terrain.
        training_load: Optional manual load override.
        external_id: Stable id of your own. Reusing it with the same date makes
            the call idempotent, so a re-planned week updates instead of
            duplicating.

    Workout syntax — one step per line, prefixed "- ":

        - 15m Z2 Warmup
        3x
        - 8m Z4
        - 3m Z1
        - 10m Z1 Cooldown

    A bare "Nx" line on its own starts a repeated block; the following steps
    until the next blank line are repeated. Durations use m/s/h. Targets can be
    zones ("Z2"), ranges of threshold ("75-82%"), or free text for steps with
    no measurable target. Blank lines separate blocks.
    """
    event: dict[str, Any] = {
        "category": "WORKOUT",
        "start_date_local": f"{start_date}T00:00:00",
        "type": activity_type,
        "name": name,
        "description": description,
        "target": target,
        # Deliberately no workout_doc key. Sending one — even empty — makes
        # Intervals.icu treat the steps as already supplied and skip parsing
        # the description, which leaves the workout unstructured and therefore
        # unable to sync to Garmin. Verified against the live API by
        # the probe script; omitting the key is the only variant that
        # parsed.
    }
    if moving_time is not None:
        event["moving_time"] = moving_time
    if training_load is not None:
        event["icu_training_load"] = training_load

    if external_id:
        event["external_id"] = external_id
        created = client().upsert_events([event])
        result = created[0] if created else {}
    else:
        result = client().create_event(event)

    parsed = result.get("workout_doc") or {}
    return {
        "id": result.get("id"),
        "start_date_local": result.get("start_date_local"),
        "name": result.get("name"),
        "type": result.get("type"),
        "moving_time": result.get("moving_time"),
        "icu_training_load": result.get("icu_training_load"),
        "parsed_steps": len(parsed.get("steps") or []),
        "garmin_sync_likely": bool(parsed.get("steps")),
        "note": (
            "parsed_steps is 0 — the description was not parsed into structured "
            "steps, so this will NOT sync to Garmin. Open the workout in the "
            "Intervals.icu web app and save it to trigger parsing, then check "
            "the description syntax."
            if not parsed.get("steps")
            else "Workout parsed into structured steps and should sync to Garmin."
        ),
    }


@mcp.tool()
def delete_planned_workout(event_id: int) -> dict:
    """Delete a calendar event by its numeric id (from list_planned_workouts)."""
    client().delete_event(event_id)
    return {"deleted": event_id}


@mcp.tool()
def check_connection(days_back: int = 30) -> dict:
    """Verify the API keys, the sync between both sources and the rate limit headroom.

    Args:
        days_back: How far back to compare the two sources, 1 to 366 days. Use more
            than the default if a longer period is judged, such as a training block.

    ``garmin_personal_api`` reports on the optional second source separately:
    ``configured`` is false if no Garmin key is set, which is a valid setup
    that only disables the recovery tools. ``ok`` at the top level refers to
    Intervals.icu alone. ``key_expires`` and ``key_days_left`` are present if the
    user configured the date. Pass a ``warning`` on to the user, it appears 14
    days ahead.

    ``activity_sync`` is present only with a working Garmin key. It tells
    whether the activities of the last ``days_back`` days made it from Garmin to
    Intervals.icu. ``missing_count`` above 0 means that totals and CTL/ATL are
    too low: pass ``note`` on to the user before drawing conclusions from them.
    ``missing`` names the latest ones. Activities that ended within the last
    hour are not counted as missing. ``checked`` is false if the comparison
    itself failed, which says nothing about the sync.

    ``hrv_comparison``, under the same condition, names nights for which the two
    sources differ by more than 5 ms. ``note`` says which value to use.
    """
    if not 1 <= days_back <= _RECOVERY_MAX_DAYS:
        raise ValueError(f"days_back has to be between 1 and {_RECOVERY_MAX_DAYS}.")
    athlete = client().get_athlete()
    garmin = _garmin_status()
    sync = {
        "activity_sync": _comparison(activity_sync, "activities", days_back),
        "hrv_comparison": _comparison(hrv_comparison, "HRV", days_back),
    } if garmin["ok"] else {}
    limit = client().rate_limit
    return {
        "ok": True,
        "athlete_id": athlete.get("id"),
        "name": athlete.get("name"),
        "rate_limit_remaining_15min": limit.window_remaining,
        "rate_limit_remaining_day": limit.daily_remaining,
        "garmin_personal_api": garmin,
        **sync,
    }


def _garmin_status() -> dict:
    """Never raises: a Garmin problem must not hide the Intervals.icu result."""
    if not os.environ.get("GARMIN_PERSONAL_API_KEY", "").strip():
        return {"configured": False, "ok": False}
    today = date.today()
    expiry = key_expiry(today)
    try:
        garmin_client().get_daily_summaries(today.isoformat(), today.isoformat())
    except GarminError as exc:
        return {"configured": True, "ok": False, "error": str(exc), **expiry}
    except Exception as exc:
        # Only the class name: an unforeseen message could quote the key.
        error = f"Unexpected {type(exc).__name__} while calling Garmin."
        return {"configured": True, "ok": False, "error": error, **expiry}
    return {"configured": True, "ok": True, **expiry}


def _comparison(compare: Callable[..., dict], what: str, days: int) -> dict:
    """Never raises, for the same reason as _garmin_status."""
    try:
        return compare(client(), garmin_client(), days)
    except (IntervalsError, GarminError) as exc:
        return {"checked": False, "error": str(exc)}
    except Exception as exc:
        error = f"Unexpected {type(exc).__name__} while comparing {what}."
        return {"checked": False, "error": error}


def main() -> None:
    if not os.environ.get("INTERVALS_API_KEY"):
        # Fail loudly at startup rather than on the first tool call, so the
        # error lands in the Claude Desktop MCP log where it can be found.
        raise SystemExit(
            "INTERVALS_API_KEY is not set. Add it to the env block of the "
            "server entry in claude_desktop_config.json."
        )
    mcp.run()


if __name__ == "__main__":
    main()
