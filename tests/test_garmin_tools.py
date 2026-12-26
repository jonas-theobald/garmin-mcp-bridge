"""Tests for the recovery tools, check_connection and running without a Garmin key."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys

import httpx
import pytest
from conftest import FAKE_GARMIN_KEY, FakeGarmin

from garmin_mcp_bridge import server
from garmin_mcp_bridge.garmin_client import GarminAuthError, GarminError

DAILY = "/usersummary-service/v2/dailysummaries"
SLEEP = "/sleep-service/sleep/dailySleepSummariesByDate"
SLEEP_DETAIL = "/sleep-service/sleep/dailySleep"
HRV = "/hrv-service/hrv/daily/"

DAILY_ROWS = {
    "data": [
        {
            "calendarDate": "2026-01-01",
            "userProfilePk": 1,
            "stress": {
                "avgLevel": 20,
                "maxLevel": 90,
                "restDurationInMillis": 36_000_000,
                "lowStressDurationInMillis": 7_200_000,
                "mediumStressDurationInMillis": 0,
                "qualifier": "balanced",
            },
            "bodyBattery": {
                "chargedValue": 60,
                "drainedValue": 0,
                "maxValue": 95,
                "minValue": 20,
                "activityEvents": [{"deviceId": 1}],
            },
            "heartRate": {"restingValue": 50, "maxValue": 150},
        },
        {
            "calendarDate": "2026-01-02",
            "stress": {"avgLevel": 0},
            "bodyBattery": {},
            "heartRate": {"restingValue": 52},
        },
        {"calendarDate": "2026-01-03", "stress": {}, "bodyBattery": {}, "heartRate": {}},
    ]
}
SLEEP_ROWS = [
    {
        "calendarDate": "2026-01-01",
        "sleepTimeSeconds": 27_000,
        "sleepScores": {"overall": {"value": 80, "qualifierKey": "GOOD"}},
        "userNote": "synthetic note",
    },
    {"calendarDate": None, "sleepTimeSeconds": None},
]
HRV_ROWS = {
    "hrvSummaries": [
        {"calendarDate": "2026-01-01", "lastNightAvg": 60, "weeklyAvg": 58, "status": "BALANCED"}
    ],
    "userProfilePk": 1,
}


def garmin_data(**overrides: httpx.Response):
    """Serve the synthetic rows; keyword arguments replace single endpoints."""
    responses = {
        "daily": httpx.Response(200, json=DAILY_ROWS),
        "sleep": httpx.Response(200, json=SLEEP_ROWS),
        "hrv": httpx.Response(200, json=HRV_ROWS),
    } | overrides

    def data(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == DAILY:
            return responses["daily"]
        if path == SLEEP:
            return responses["sleep"]
        if path.startswith(HRV):
            return responses["hrv"]
        return httpx.Response(404)

    return data


# --------------------------------------------------------------- get_recovery


def test_recovery_merges_all_sources_into_one_row_per_day(install_garmin_client):
    install_garmin_client(FakeGarmin(garmin_data()))
    result = server.get_recovery("2026-01-01", "2026-01-03")

    assert result["range"] == {"oldest": "2026-01-01", "newest": "2026-01-03"}
    assert result["days"][0] == {
        "date": "2026-01-01",
        "stress_avg": 20,
        "stress_max": 90,
        "stress_rest_min": 600,
        "stress_low_min": 120,
        "stress_medium_min": 0,
        "body_battery_charged": 60,
        "body_battery_drained": 0,
        "body_battery_high": 95,
        "body_battery_low": 20,
        "resting_hr": 50,
        "hrv_last_night_ms": 60,
        "hrv_weekly_ms": 58,
        "hrv_status": "BALANCED",
        "sleep_h": 7.5,
        "sleep_score": 80,
    }
    assert "warnings" not in result


def test_missing_values_stay_missing_and_real_zeros_count(install_garmin_client):
    install_garmin_client(FakeGarmin(garmin_data()))
    result = server.get_recovery("2026-01-01", "2026-01-03")

    # The third day carries no value at all, so it is left out, not zero-filled.
    assert result["count"] == 2
    assert result["days"][1] == {"date": "2026-01-02", "stress_avg": 0, "resting_hr": 52}
    # stress_avg: the 0 counts. sleep_h: the day without sleep does not.
    assert result["means"]["stress_avg"] == 10
    assert result["means"]["sleep_h"] == 7.5
    assert "stress_high_min" not in result["means"]
    assert "hrv_status" not in result["means"]


def _stress_day(day: str, **durations: int | None) -> dict:
    """45,000,000 ms of data, all of it spent at rest, low stress, active or uncategorized."""
    stress = {
        "avgLevel": 20,
        "totalDurationInMillis": 45_000_000,
        "restDurationInMillis": 36_000_000,
        "lowStressDurationInMillis": 7_200_000,
        "activityDurationInMillis": 1_200_000,
        "uncategorizedDurationInMillis": 600_000,
    }
    return {"calendarDate": day, "stress": stress | durations}


def _recovery_for(install_garmin_client, *rows: dict) -> dict:
    empty = httpx.Response(200, json=[])
    daily = httpx.Response(200, json={"data": list(rows)})
    install_garmin_client(FakeGarmin(garmin_data(daily=daily, sleep=empty, hrv=empty)))
    return server.get_recovery("2026-01-01", "2026-01-03")


def test_stress_level_garmin_omits_at_zero_is_returned_as_zero(install_garmin_client):
    result = _recovery_for(
        install_garmin_client,
        _stress_day("2026-01-01"),
        _stress_day("2026-01-02", highStressDurationInMillis=None),
        _stress_day(
            "2026-01-03", restDurationInMillis=34_200_000, highStressDurationInMillis=1_800_000
        ),
    )

    assert [day["stress_high_min"] for day in result["days"]] == [0, 0, 30]
    assert [day["stress_medium_min"] for day in result["days"]] == [0, 0, 0]
    assert result["days"][0]["stress_rest_min"] == 600
    assert result["means"]["stress_high_min"] == 10


@pytest.mark.parametrize(
    "durations",
    [
        {"totalDurationInMillis": 45_000_001},
        {"totalDurationInMillis": None},
        {"activityDurationInMillis": None},
    ],
    ids=["time unaccounted for", "no total", "other part missing"],
)
def test_unexplained_stress_gap_stays_missing(install_garmin_client, durations):
    result = _recovery_for(install_garmin_client, _stress_day("2026-01-01", **durations))

    assert result["days"][0]["stress_rest_min"] == 600
    assert "stress_high_min" not in result["days"][0]
    assert "stress_medium_min" not in result["means"]


def test_day_without_any_stress_measurement_gets_no_zeros(install_garmin_client):
    result = _recovery_for(
        install_garmin_client,
        {
            "calendarDate": "2026-01-01",
            "stress": {"totalDurationInMillis": 0},
            "heartRate": {"restingValue": 50},
        },
    )

    assert result["days"] == [{"date": "2026-01-01", "resting_hr": 50}]


@pytest.mark.parametrize(
    "arguments",
    [("2000-01-01", "2026-01-01"), ("2024-12-31", "2026-01-01"), (None, None, 366)],
    ids=["decades", "one day too many", "days_back"],
)
def test_recovery_refuses_ranges_beyond_a_year(install_garmin_client, arguments):
    fake = FakeGarmin(garmin_data())
    install_garmin_client(fake)
    with pytest.raises(GarminError, match="366 days"):
        server.get_recovery(*arguments)
    assert not fake.requests


def test_recovery_accepts_a_whole_year(install_garmin_client):
    install_garmin_client(FakeGarmin(garmin_data()))
    assert server.get_recovery("2025-01-01", "2026-01-01")["count"] == 2


def test_one_failing_endpoint_becomes_a_warning(install_garmin_client):
    install_garmin_client(FakeGarmin(garmin_data(hrv=httpx.Response(500))))
    result = server.get_recovery("2026-01-01", "2026-01-03")

    assert len(result["warnings"]) == 1
    assert "HRV" in result["warnings"][0] and "500" in result["warnings"][0]
    assert result["days"][0]["stress_avg"] == 20
    assert result["days"][0]["sleep_h"] == 7.5
    assert "hrv_last_night_ms" not in result["days"][0]


def test_all_endpoints_failing_is_an_error(install_garmin_client):
    down = httpx.Response(500)
    install_garmin_client(FakeGarmin(garmin_data(daily=down, sleep=down, hrv=down)))
    with pytest.raises(GarminError, match="HRV.*sleep"):
        server.get_recovery("2026-01-01", "2026-01-03")


def test_rejected_key_is_an_error_not_three_warnings(install_garmin_client):
    calls = []

    def reject(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(401)

    install_garmin_client(reject)
    with pytest.raises(GarminAuthError):
        server.get_recovery("2026-01-01", "2026-01-03")
    assert len(calls) == 1


# ----------------------------------------------------------- get_sleep_detail


def _night(**overrides: object) -> dict:
    # 2026-01-01T22:30Z to 2026-01-02T06:00Z at UTC+1. The local values are
    # shifted by the offset, which is how Garmin sends them.
    start, end, hour = 1_767_306_600_000, 1_767_333_600_000, 3_600_000
    night = {
        "calendarDate": "2026-01-02",
        "sleepTimeSeconds": 25_200,
        "napTimeSeconds": 0,
        "awakeCount": 0,
        "deepSleepSeconds": 5_400,
        "lightSleepSeconds": 14_400,
        "remSleepSeconds": 5_400,
        "awakeSleepSeconds": 1_800,
        "unmeasurableSleepSeconds": None,
        "sleepStartTimestampGMT": start,
        "sleepEndTimestampGMT": end,
        "sleepStartTimestampLocal": start + hour,
        "sleepEndTimestampLocal": end + hour,
        "sleepScores": {
            "overall": {"value": 82, "qualifierKey": "GOOD"},
            "totalDuration": {"qualifierKey": "FAIR", "optimalStart": 1.0},
            "deepPercentage": {
                "value": 21, "qualifierKey": "EXCELLENT", "optimalStart": 16.0,
                "optimalEnd": 33.0, "idealStartInSeconds": 1.0,
            },
        },
        "sleepNeed": {"deviceId": 1},
        "userNote": "synthetic note",
    }
    return night | overrides


def _serve_night(night: dict) -> FakeGarmin:
    def data(request: httpx.Request) -> httpx.Response:
        assert request.url.path == SLEEP_DETAIL
        assert dict(request.url.params) == {"date": "2026-01-02"}
        return httpx.Response(200, json=night)

    return FakeGarmin(data)


def test_sleep_detail_returns_only_stages_score_and_timing(install_garmin_client):
    install_garmin_client(_serve_night(_night()))

    assert server.get_sleep_detail("2026-01-02") == {
        "date": "2026-01-02",
        "start": "2026-01-01T23:30+01:00",
        "end": "2026-01-02T07:00+01:00",
        "sleep_h": 7,
        "nap_min": 0,
        "awakenings": 0,
        "stages": {"deep_min": 90, "light_min": 240, "rem_min": 90, "awake_min": 30},
        "score": {
            "overall": 82,
            "qualifier": "GOOD",
            "duration_qualifier": "FAIR",
            "deep_percent": 21,
            "deep_percent_optimal_min": 16.0,
            "deep_percent_optimal_max": 33.0,
            "deep_qualifier": "EXCELLENT",
        },
    }


def test_night_without_recorded_sleep_has_no_zeros(install_garmin_client):
    night = dict.fromkeys(_night()) | {"deviceRemCapable": False}
    install_garmin_client(_serve_night(night))
    assert server.get_sleep_detail("2026-01-02") == {
        "date": "2026-01-02",
        "note": "Garmin has no recorded sleep for this date.",
    }


def test_night_without_score_or_timing_omits_them(install_garmin_client):
    night = _night(sleepScores=None, sleepStartTimestampLocal=None)
    install_garmin_client(_serve_night(night))
    result = server.get_sleep_detail("2026-01-02")
    assert "score" not in result and "start" not in result
    assert result["end"] == "2026-01-02T07:00+01:00"


# ----------------------------------------------------------- check_connection


def _athlete(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200, json={"id": "i1", "name": "Test"}, headers={"X-RateLimit-Remaining": "10,20"}
    )


INTERVALS_STATUS = {
    "ok": True,
    "athlete_id": "i1",
    "name": "Test",
    "rate_limit_remaining_15min": 10,
    "rate_limit_remaining_day": 20,
}


def test_connection_without_garmin_key(install_server_client):
    install_server_client(_athlete)
    assert server.check_connection() == INTERVALS_STATUS | {
        "garmin_personal_api": {"configured": False, "ok": False}
    }


def test_connection_with_working_garmin_key(install_server_client, install_garmin_client):
    install_server_client(_athlete)
    install_garmin_client(FakeGarmin(garmin_data()))
    assert server.check_connection() == INTERVALS_STATUS | {
        "garmin_personal_api": {"configured": True, "ok": True}
    }


def _unforeseen(request: httpx.Request) -> httpx.Response:
    raise RuntimeError(f"unforeseen {request.headers['Authorization']}")


@pytest.mark.parametrize(
    "handler", [lambda request: httpx.Response(401), _unforeseen], ids=["401", "unforeseen"]
)
def test_garmin_failure_does_not_break_the_intervals_result(
    install_server_client, install_garmin_client, handler
):
    install_server_client(_athlete)
    install_garmin_client(handler)
    result = server.check_connection()

    garmin = result.pop("garmin_personal_api")
    assert result == INTERVALS_STATUS
    assert garmin["configured"] is True and garmin["ok"] is False
    assert garmin["error"] and FAKE_GARMIN_KEY not in garmin["error"]


# -------------------------------------------------------- without a Garmin key

# Parameter names of the tools that existed before the Garmin source. Scheduled
# tasks call them by name, so a change here is a breaking change.
ORIGINAL_TOOLS = {
    "check_connection": [],
    "get_athlete_profile": [],
    "list_activities": ["oldest", "newest", "days_back", "activity_type"],
    "get_activity": ["activity_id", "include_intervals"],
    "get_activity_streams": ["activity_id", "types"],
    "get_wellness": ["oldest", "newest", "days_back"],
    "list_planned_workouts": ["oldest", "newest", "days_ahead"],
    "create_planned_workout": [
        "start_date", "name", "description", "activity_type", "moving_time",
        "target", "training_load", "external_id",
    ],
    "delete_planned_workout": ["event_id"],
}
GARMIN_TOOLS = {"get_recovery", "get_sleep_detail"}


def test_tool_names_and_parameters():
    listed = asyncio.run(server.mcp.list_tools())
    tools = {t.name: list(t.inputSchema["properties"]) for t in listed}
    assert {name: tools[name] for name in ORIGINAL_TOOLS} == ORIGINAL_TOOLS
    assert set(tools) == set(ORIGINAL_TOOLS) | GARMIN_TOOLS


def test_original_tools_work_without_a_garmin_key(install_server_client):
    def intervals(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "DELETE":
            return httpx.Response(200)
        if request.method == "POST":
            return httpx.Response(200, json={"id": 5, "workout_doc": {"steps": [{}]}})
        if path.endswith("/activities"):
            return httpx.Response(200, json=[{"id": "i9", "type": "Run", "moving_time": 3600}])
        if path.endswith("/streams"):
            return httpx.Response(200, json=[{"type": "heartrate", "data": [100, 120]}])
        if path.endswith("/activity/i9"):
            return httpx.Response(200, json={"id": "i9", "icu_intervals": [{"type": "WORK"}]})
        if path.endswith("/wellness"):
            return httpx.Response(200, json=[{"id": "2026-01-01", "hrv": 60}])
        if path.endswith("/events"):
            return httpx.Response(200, json=[{"id": 5, "name": "Test"}])
        return _athlete(request)

    install_server_client(intervals)

    assert server.check_connection()["ok"] is True
    assert server.get_athlete_profile()["id"] == "i1"
    assert server.list_activities()["count"] == 1
    assert server.get_activity("i9")["intervals"] == [{"type": "WORK"}]
    assert server.get_activity_streams("i9")["streams"][0]["mean"] == 110
    assert server.get_wellness()["baselines"]["hrv_mean"] == 60
    assert server.list_planned_workouts()["count"] == 1
    assert server.create_planned_workout("2026-01-01", "Test", "- 5m Z1")["id"] == 5
    assert server.delete_planned_workout(5) == {"deleted": 5}


def test_garmin_tools_explain_the_missing_key():
    for call in (server.get_recovery, lambda: server.get_sleep_detail("2026-01-01")):
        with pytest.raises(GarminAuthError, match="GARMIN_PERSONAL_API_KEY"):
            call()


def test_server_process_starts_without_a_garmin_key():
    env = {k: v for k, v in os.environ.items() if k != "GARMIN_PERSONAL_API_KEY"}
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        }},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    process = subprocess.Popen(
        [sys.executable, "-m", "garmin_mcp_bridge.server"],
        env=env | {"INTERVALS_API_KEY": "test-placeholder-key"},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    try:
        for message in messages:
            process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()
        replies = [json.loads(process.stdout.readline()) for _ in range(2)]
    finally:
        process.kill()
        process.communicate()
    names = {tool["name"] for tool in replies[1]["result"]["tools"]}
    assert set(ORIGINAL_TOOLS) <= names
