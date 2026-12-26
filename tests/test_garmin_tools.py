"""Tests for the recovery tools, check_connection and running without a Garmin key."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from conftest import FAKE_GARMIN_KEY, FakeGarmin

from garmin_mcp_bridge import server
from garmin_mcp_bridge.garmin_client import GarminAuthError, GarminError

DAILY = "/usersummary-service/v2/dailysummaries"
SLEEP = "/sleep-service/sleep/dailySleepSummariesByDate"
SLEEP_DETAIL = "/sleep-service/sleep/dailySleep"
HRV = "/hrv-service/hrv/daily/"
ACTIVITIES = "/activitylist-service/activities/search/activities"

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
        "activities": httpx.Response(200, json=[]),
    } | overrides

    def data(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == DAILY:
            return responses["daily"]
        if path == SLEEP:
            return responses["sleep"]
        if path.startswith(HRV):
            return responses["hrv"]
        if path == ACTIVITIES:
            return responses["activities"]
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


@pytest.mark.parametrize(("days", "warned"), [(6, False), (7, True)])
def test_field_absent_for_a_week_is_reported(install_garmin_client, days, warned):
    # As if Garmin had renamed avgLevel: the data is there, our field is not.
    rows = [
        {"calendarDate": f"2026-01-0{i}", "stress": {"averageLevel": 20, "maxLevel": 80}}
        for i in range(1, days + 1)
    ]
    empty = httpx.Response(200, json=[])
    fake = garmin_data(daily=httpx.Response(200, json={"data": rows}), sleep=empty, hrv=empty)
    install_garmin_client(FakeGarmin(fake))

    result = server.get_recovery("2026-01-01", "2026-01-07")

    assert result["count"] == days
    assert ("warnings" in result) is warned
    if warned:
        assert "stress_avg" in result["warnings"][0]
        assert "stress_max" not in result["warnings"][0]


def test_week_without_high_stress_is_not_reported_as_an_absent_field(install_garmin_client):
    week = [_stress_day(f"2026-01-0{i}", maxLevel=40) for i in range(1, 8)]
    result = _recovery_for(install_garmin_client, *week)

    assert result["count"] == 7
    assert "stress_high_min" not in result["warnings"][0]
    # The synthetic rows carry no Body Battery, so that warning must remain.
    assert "body_battery_high" in result["warnings"][0]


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
    is_list = request.url.path.endswith("/activities")
    return httpx.Response(
        200,
        json=[] if is_list else {"id": "i1", "name": "Test"},
        headers={"X-RateLimit-Remaining": "10,20"},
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
        "garmin_personal_api": {"configured": True, "ok": True},
        "activity_sync": {
            "checked": True, "days": 30, "garmin_activities": 0, "missing_count": 0,
        },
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


def _recorded(number: int, hours_ago: float = 48, utc_offset: int = 2, **fields) -> dict:
    """An activity of one hour as Garmin lists it; ``hours_ago`` is when it ended."""
    end = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    start_local = end - timedelta(hours=1) + timedelta(hours=utc_offset)
    return {
        "activityId": number,
        "activityName": "synthetic name",
        "activityType": {"typeKey": "running"},
        "startTimeLocal": f"{start_local:%Y-%m-%d %H:%M:%S}",
        "endTimeGMT": f"{end:%Y-%m-%d %H:%M:%S}",
    } | fields


def _synced(activity: dict, shift: float = 0, **fields) -> dict:
    """The same activity as Intervals.icu lists it."""
    start = datetime.fromisoformat(activity["startTimeLocal"]) + timedelta(minutes=shift)
    return {
        "id": "i1",
        "external_id": str(activity["activityId"]),
        "start_date_local": start.isoformat(),
    } | fields


@pytest.fixture
def sync_of(install_server_client, install_garmin_client):
    """Run check_connection on two activity lists; returns activity_sync."""

    def _run(garmin, intervals) -> dict:
        def intervals_handler(request: httpx.Request) -> httpx.Response:
            if not request.url.path.endswith("/activities"):
                return _athlete(request)
            _run.requests.append(request)
            return intervals if isinstance(intervals, httpx.Response) else httpx.Response(
                200, json=intervals
            )

        if not isinstance(garmin, httpx.Response):
            garmin = httpx.Response(200, json=garmin)
        fake = FakeGarmin(garmin_data(activities=garmin))
        install_server_client(intervals_handler)
        install_garmin_client(fake)
        result = server.check_connection()
        _run.requests += fake.requests
        assert result["ok"] is True
        assert result["garmin_personal_api"] == {"configured": True, "ok": True}
        return result["activity_sync"]

    _run.requests = []
    return _run


def test_missing_activities_are_named(sync_of):
    arrived, lost = _recorded(1), _recorded(2, hours_ago=24)
    sync = sync_of([lost, arrived], [_synced(arrived)])

    assert "Tell the user" in sync.pop("note")
    assert sync == {
        "checked": True, "days": 30, "garmin_activities": 2, "missing_count": 1,
        "missing": [{"start_date_local": lost["startTimeLocal"], "type": "running"}],
    }


@pytest.mark.parametrize(
    ("changes", "missing"),
    [
        # Garmin's id is enough, even if the two disagree on the time zone.
        ({"shift": 120}, 0),
        # Strava and uploads: another id or none, so the start time decides.
        ({"shift": 1, "external_id": "other"}, 0),
        ({"shift": -1, "external_id": None}, 0),
        ({"shift": 30, "external_id": "other"}, 1),
        ({"external_id": None, "start_date_local": None}, 1),
    ],
)
def test_activities_are_matched_by_id_or_start(sync_of, changes, missing):
    activity = _recorded(1)
    assert sync_of([activity], [_synced(activity, **changes)])["missing_count"] == missing


def test_a_new_activity_is_not_missing_yet(sync_of):
    # Offsets differ on purpose: the age must come from UTC, not from local time.
    for utc_offset in (-10, 13):
        fresh = _recorded(1, hours_ago=0.5, utc_offset=utc_offset)
        old = _recorded(2, hours_ago=1.5, utc_offset=utc_offset)
        sync = sync_of([fresh, old], [])
        assert (sync["garmin_activities"], sync["missing_count"]) == (2, 1)
        assert sync["missing"][0]["start_date_local"] == old["startTimeLocal"]


def test_a_long_gap_is_counted_in_full_but_listed_briefly(sync_of):
    sync = sync_of([_recorded(n, hours_ago=2 + n) for n in range(25)], [])
    assert (sync["missing_count"], len(sync["missing"])) == (25, 10)


def test_intervals_is_asked_for_a_day_more_on_both_sides(sync_of):
    sync_of([], [])
    today = date.today()
    intervals, garmin = (
        next(r.url.params for r in sync_of.requests if r.url.path.endswith(path))
        for path in ("/athlete/0/activities", ACTIVITIES)
    )
    assert garmin["startDate"] == (today - timedelta(days=30)).isoformat()
    assert garmin["endDate"] == today.isoformat()
    assert intervals["oldest"] == (today - timedelta(days=31)).isoformat()
    assert intervals["newest"] == (today + timedelta(days=1)).isoformat()


@pytest.mark.parametrize(
    ("garmin", "intervals", "error"),
    [
        (httpx.Response(500), [], "Garmin returned 500"),
        ([], httpx.Response(500, text="synthetic"), "Intervals.icu returned 500"),
        ([{"activityId": 1, "endTimeGMT": "synthetic"}], [], "Unexpected ValueError"),
        ([{"synthetic": 1}], [], "Unexpected KeyError"),
    ],
    ids=["garmin fails", "intervals fails", "other format", "renamed field"],
)
def test_a_failed_comparison_is_not_reported_as_a_gap(sync_of, garmin, intervals, error):
    sync = sync_of(garmin, intervals)
    assert sync["checked"] is False and error in sync["error"]
    assert set(sync) == {"checked", "error"}


def test_tools_explain_a_missing_key():
    for call in (server.get_recovery, lambda: server.get_sleep_detail("2026-01-01")):
        with pytest.raises(GarminAuthError, match="GARMIN_PERSONAL_API_KEY"):
            call()
