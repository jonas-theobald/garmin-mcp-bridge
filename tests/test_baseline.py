"""Tests for compare_to_baseline. All values are synthetic."""

from __future__ import annotations

from datetime import date, timedelta

import httpx
import pytest

from garmin_mcp_bridge import server
from garmin_mcp_bridge.garmin_client import GarminError

NEWEST = "2026-03-31"
FIRST_RECENT = "2026-03-25"
# Alternating 48 and 52: mean 50, sample standard deviation 2.02.
USUAL = [48, 52] * 30


def _records(field: str, recent: list, usual: list = USUAL) -> list[dict]:
    """One record per day, ending on NEWEST. None is a day without a measurement."""
    values = [*usual, *recent]
    first = date.fromisoformat(NEWEST) - timedelta(days=len(values) - 1)
    return [
        {"id": (first + timedelta(days=i)).isoformat(), field: value}
        for i, value in enumerate(values)
    ]


@pytest.fixture
def compare(install_server_client):
    def _compare(records: list[dict], newest: str | None = NEWEST) -> dict:
        def handler(request: httpx.Request) -> httpx.Response:
            _compare.params = dict(request.url.params)
            return httpx.Response(200, json=records)

        install_server_client(handler)
        return server.compare_to_baseline(newest)

    return _compare


def test_complete_result(compare):
    result = compare(_records("hrv", [50, 50, 50, 50, 50, 40, 46]))

    assert compare.params == {"oldest": "2026-01-24", "newest": NEWEST}
    assert result["recent"] == {"oldest": FIRST_RECENT, "newest": NEWEST}
    assert result["baseline"] == {"oldest": "2026-01-24", "newest": "2026-03-24"}
    assert result["metrics"].keys() == {"hrv_ms", "resting_hr", "sleep_h", "sleep_score"}
    assert result["metrics"]["hrv_ms"] == {
        "status": "normal",
        "recent_values": 7,
        "baseline_values": 60,
        "latest": {"date": NEWEST, "value": 46},
        "recent_mean": 48.0,
        "baseline_mean": 50.0,
        "normal_low": 47.98,
        "normal_high": 52.02,
        "unusual_days": [{"date": "2026-03-30", "value": 40, "status": "below"}],
    }


@pytest.mark.parametrize(("value", "status"), [
    (47, "below"), (48, "normal"), (50, "normal"), (52, "normal"), (53, "above"),
])
def test_status_follows_the_mean_of_the_week(compare, value, status):
    metric = compare(_records("restingHR", [value] * 7))["metrics"]["resting_hr"]
    assert metric["status"] == status
    # 47 and 53 are outside the normal range, but no unusual single days.
    assert metric["unusual_days"] == []


def test_the_recent_week_does_not_move_its_own_baseline(compare):
    metric = compare(_records("hrv", [500] * 7))["metrics"]["hrv_ms"]
    assert (metric["baseline_mean"], metric["baseline_values"]) == (50.0, 60)
    assert metric["status"] == "above"
    assert len(metric["unusual_days"]) == 7


def test_sleep_is_converted_to_hours(compare):
    metric = compare(_records("sleepSecs", [27_000] * 7, [28_800] * 60))["metrics"]["sleep_h"]
    assert (metric["recent_mean"], metric["baseline_mean"]) == (7.5, 8.0)


def test_days_without_a_measurement_are_not_zeros(compare):
    recent = [None, 50, None, 50, None, 50, None]
    metric = compare(_records("hrv", recent, [None, 48, 52] * 20))["metrics"]["hrv_ms"]
    assert (metric["recent_values"], metric["baseline_values"]) == (3, 40)
    assert (metric["recent_mean"], metric["baseline_mean"]) == (50.0, 50.0)
    assert metric["latest"]["date"] == "2026-03-30"
    assert metric["status"] == "normal"


def test_a_real_zero_counts(compare):
    metric = compare(_records("sleepScore", [0] * 7))["metrics"]["sleep_score"]
    assert metric["latest"]["value"] == 0
    assert (metric["recent_mean"], metric["status"]) == (0, "below")


def test_too_few_recent_values_give_no_status(compare):
    metric = compare(_records("hrv", [None] * 5 + [10, 10]))["metrics"]["hrv_ms"]
    assert metric["status"] == "not_enough_data"
    # The range is known all the same, and so is a single day far outside it.
    assert metric["normal_low"] == 47.98
    assert len(metric["unusual_days"]) == 2


@pytest.mark.parametrize(("count", "status"), [(19, "not_enough_data"), (20, "normal")])
def test_too_short_a_baseline_gives_no_range(compare, count, status):
    metric = compare(_records("hrv", [50] * 7, ([48, 52] * 10)[:count]))["metrics"]["hrv_ms"]
    assert metric["status"] == status
    assert ("normal_low" in metric) is (status == "normal")
    assert metric["recent_mean"] == 50


def test_no_data_at_all(compare):
    assert set(map(str, compare([])["metrics"].values())) == {
        "{'status': 'not_enough_data', 'recent_values': 0, 'baseline_values': 0}"
    }


def test_identical_values_are_normal(compare):
    metric = compare(_records("sleepSecs", [25_000] * 7, [25_000] * 60))["metrics"]["sleep_h"]
    assert (metric["status"], metric["unusual_days"]) == ("normal", [])


def test_defaults_to_today(compare):
    assert compare([], newest=None)["recent"]["newest"] == date.today().isoformat()


def test_invalid_date_is_explained(compare):
    with pytest.raises(GarminError, match="YYYY-MM-DD"):
        compare([], newest="last week")
