"""Tests for the dashboard export. All values are synthetic."""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta

import httpx
import pytest
from conftest import FakeGarmin

from garmin_mcp_bridge import dashboard, local_files, server
from garmin_mcp_bridge.client import IntervalsError
from garmin_mcp_bridge.garmin_client import GarminError

TODAY = date(2026, 6, 30)


# ------------------------------------------------------------------------- rows


def test_recovery_has_a_row_for_every_day_and_null_for_gaps():
    rows = dashboard.recovery_rows(
        TODAY,
        {"2026-06-30": {"hrv_last_night_ms": 60, "resting_hr": 50, "sleep_h": 7.5,
                        "sleep_score": 80, "body_battery_high": 90, "body_battery_low": 0,
                        "stress_avg": 0}},
        {"2026-06-30": {"ctl": 10.126, "atl": 0.0}, "2026-06-29": {"ctl": 9.0}},
    )
    assert (len(rows), rows[0]["datum"], rows[-1]["datum"]) == (28, "2026-06-03", "2026-06-30")
    assert rows[-1] == {
        "datum": "2026-06-30", "hrv": 60, "ruhepuls": 50, "schlaf_h": 7.5, "schlaf_score": 80,
        "bb_max": 90, "bb_min": 0, "stress": 0, "ctl": 10.13, "atl": 0.0,
    }
    assert rows[-2]["ctl"] == 9.0
    assert {k for k, v in rows[0].items() if v is None} == set(rows[0]) - {"datum"}


def test_months_are_means_of_measured_days():
    hrv = {"2026-05-31": 70.0, "2026-06-01": 60.0, "2026-06-02": 65.0}
    wellness = {
        "2026-06-01": {"restingHR": 50, "sleepSecs": 25_200},
        "2026-06-02": {"restingHR": 53, "sleepSecs": None},
        # No night, so this is not a resting heart rate.
        "2026-06-03": {"restingHR": 130},
    }
    assert dashboard.month_rows(hrv, wellness) == [
        {"monat": "Mai", "hrv": 70.0, "ruhepuls": None, "schlaf_h": None},
        {"monat": "Jun", "hrv": 62.5, "ruhepuls": 51.5, "schlaf_h": 7.0},
    ]


def test_at_most_twelve_months_across_the_turn_of_the_year():
    days = {f"{2025 + m // 12}-{m % 12 + 1:02}-15": 50.0 + m for m in range(3, 18)}
    rows = dashboard.month_rows(days, {})
    assert [r["monat"] for r in rows][0] == "Jul"
    assert (len(rows), rows[-1]["hrv"]) == (12, 67.0)


@pytest.mark.parametrize(("today", "first"), [
    (date(2026, 12, 31), date(2026, 1, 1)),
    (date(2027, 1, 1), date(2026, 2, 1)),
    (date(2026, 6, 30), date(2025, 7, 1)),
])
def test_first_month(today, first):
    assert dashboard.month_start(today) == first


def test_activities_are_sorted_converted_and_categorised():
    rows, left_out = dashboard.activity_rows([
        {"type": "WeightTraining", "start_date_local": "2026-06-03T18:00:00", "name": "Kraft",
         "moving_time": 3000, "distance": None, "icu_training_load": 0},
        {"type": "TrailRun", "start_date_local": "2026-06-01T08:00:00", "name": "Trail",
         "moving_time": 3629, "distance": 10_004.0, "total_elevation_gain": 300.04,
         "icu_training_load": 60, "average_heartrate": 144.6, "icu_ctl": 12.345},
        {"type": "Workout", "start_date_local": "2026-06-02T08:00:00", "name": "Atmen"},
    ])
    assert rows == [
        {"datum": "2026-06-01", "name": "Trail", "art": "Lauf", "minuten": 60.5, "km": 10.0,
         "hm": 300.0, "load": 60, "hf": 145, "ctl": 12.35},
        {"datum": "2026-06-03", "name": "Kraft", "art": "Kraft", "minuten": 50.0, "km": None,
         "hm": None, "load": 0, "hf": None, "ctl": None},
    ]
    assert left_out == {"Workout": 1}


@pytest.mark.parametrize(("description", "expected"), [
    ("Locker bleiben.\n\n- 5m Z1 Gehen\n\n5x\n- 4m Z1\n- 1m Z1", "Locker bleiben."),
    ("Flach.\nBei Schmerz abbrechen.", "Flach. Bei Schmerz abbrechen."),
    ("- 10m Z1\n- 20m Z2", "10m Z1, 20m Z2"),
    ("5x5 Kniebeugen", "5x5 Kniebeugen"),
    ("", None),
    (None, None),
])
def test_instruction_is_the_prose_of_a_workout(description, expected):
    assert dashboard.instruction(description) == expected


def test_plan_has_sessions_and_races_only():
    rows = dashboard.plan_rows([
        {"category": "RACE_A", "start_date_local": "2026-07-03T00:00:00", "name": "Rennen"},
        {"category": "NOTE", "start_date_local": "2026-07-02T00:00:00", "name": "Notiz"},
        {"category": "WORKOUT", "start_date_local": "2026-07-01T00:00:00", "name": "Lauf",
         "moving_time": 1800, "icu_training_load": 25, "description": "Locker."},
    ])
    assert rows == [
        {"datum": "2026-07-01", "einheit": "Lauf", "minuten": 30, "load": 25,
         "vorgabe": "Locker."},
        {"datum": "2026-07-03", "einheit": "Rennen", "minuten": None, "load": None,
         "vorgabe": None},
    ]


def test_a_mountain_session_is_named_after_ascent_and_descent():
    mountain = {
        "time": list(range(1000)),
        "heartrate": [150] * 500 + [130] * 500,
        "distance": [3 * i for i in range(1000)],
        "altitude": [*range(500), *range(500, 0, -1)],
    }
    activity = {"id": "i1", "name": "Berg", "start_date_local": "2026-06-05T08:00:00"}
    figures, points = dashboard.session_rows(activity, mountain)
    assert (figures["titel"], figures["teil1"], figures["teil2"]) == (
        "Berg, 05.06.", "Aufstieg", "Abstieg"
    )
    assert (figures["hf_teil1"], figures["hf_teil2"]) == (150, 130)
    assert {p["teil"] for p in points} == {1, 2}


# --------------------------------------------------------------------- the export

FILES = {"erholung.json", "monate.json", "einheiten.json", "plan.json"}
SESSION_FILES = {"analyse.json", "verlauf.json"}


class Intervals:
    """Serves one record per requested kind; ``down`` names paths that fail."""

    def __init__(self):
        self.down: set[str] = set()
        self.asked: dict[str, dict] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        kind = next(k for k in ("streams", "wellness", "activities", "events", "activity")
                    if k in request.url.path)
        self.asked[kind] = dict(request.url.params)
        if kind in self.down:
            return httpx.Response(500)
        today = date.today().isoformat()
        return httpx.Response(200, json={
            "wellness": [{"id": today, "ctl": 5.0, "atl": 4.0, "restingHR": 50, "hrv": 1}],
            "activities": [{"type": "Run", "start_date_local": f"{today}T08:00:00",
                            "name": "Lauf", "moving_time": 3600, "distance": 10_000,
                            "icu_training_load": 50, "device_name": "Garmin Test"}],
            "events": [],
            "activity": {"id": "i1", "name": "Lauf", "start_date_local": f"{today}T08:00:00",
                         "distance": 1200, "icu_hr_zone_times": [100, 300], "latlng": "secret"},
            "streams": [{"type": "time", "data": list(range(400))},
                        {"type": "heartrate", "data": [130] * 200 + [150] * 200},
                        {"type": "distance", "data": [3 * i for i in range(400)]}],
        }[kind])


@pytest.fixture
def export(install_server_client, install_garmin_client, monkeypatch, tmp_path):
    intervals = Intervals()
    garmin_down: set[str] = set()

    def garmin(request: httpx.Request) -> httpx.Response:
        if any(part in request.url.path for part in garmin_down):
            return httpx.Response(500)
        today = date.today().isoformat()
        if "hrv" in request.url.path:
            rows = [{"calendarDate": today, "lastNightAvg": 60}]
            return httpx.Response(200, json={"hrvSummaries": rows})
        if "dailysummaries" in request.url.path:
            rows = [{"calendarDate": today, "heartRate": {"restingValue": 50}}]
            return httpx.Response(200, json={"data": rows})
        return httpx.Response(200, json=[{"calendarDate": today, "sleepTimeSeconds": 27_000}])

    install_server_client(intervals)
    install_garmin_client(FakeGarmin(garmin))
    folder = tmp_path / "export"
    monkeypatch.setenv("DASHBOARD_EXPORT_DIR", str(folder))

    def _export(*arguments, **options):
        return server.export_dashboard_data(*(arguments or ("2026-06-06",)), **options)

    _export.folder, _export.intervals, _export.garmin_down = folder, intervals, garmin_down
    return _export


def _rows(folder, name):
    return json.loads((folder / name).read_text(encoding="utf-8"))["rows"]


def test_export_writes_the_files_and_returns_a_summary(export):
    today = date.today()
    result = export()
    assert {p.name for p in export.folder.iterdir()} == FILES
    assert "failed" not in result and result["devices"] == ["Garmin Test"]
    assert result["written"]["einheiten.json"] == {
        "rows": 1, "from": today.isoformat(), "to": today.isoformat(),
        "missing_values": {"hm": 1, "hf": 1, "ctl": 1},
        "totals": {"minuten": 60.0, "km": 10.0, "hm": 0, "load": 50},
    }
    assert result["written"]["erholung.json"]["missing_values"]["hrv"] == 27
    assert result["written"]["plan.json"] == {"rows": 0}
    # HRV comes from Garmin, not the differing value of Intervals.icu.
    assert _rows(export.folder, "erholung.json")[-1]["hrv"] == 60
    assert _rows(export.folder, "monate.json")[-1]["hrv"] == 60
    assert export.intervals.asked["activities"]["oldest"] == "2026-06-06"
    assert export.intervals.asked["events"] == {
        "oldest": (today + timedelta(days=1)).isoformat(),
        "newest": (today + timedelta(days=7)).isoformat(),
    }


def test_sessions_are_exported_on_request_without_positions(export):
    export(session_ids=["i1"])
    assert {p.name for p in export.folder.iterdir()} == FILES | SESSION_FILES
    (figures,) = _rows(export.folder, "analyse.json")
    assert figures == {
        "einheit": "i1", "titel": f"Lauf, {datetime.now():%d.%m.}", "km": 1.2, "hm": None,
        "minuten": None, "hf": None, "hf_max": None,
        "teil1": "1. Hälfte", "teil2": "2. Hälfte",
        "z1": 100, "z2": 300, "z3": None, "z4": None, "z5": None, "z6": None, "z7": None,
        "hf_teil1": 130, "hf_teil2": 150, "kmh_teil1": 10.8, "kmh_teil2": 10.8, "pause_min": 0.0,
    }
    points = _rows(export.folder, "verlauf.json")
    assert points[0].keys() == {"einheit", "km", "hf", "hoehe", "kmh", "teil"}
    assert "latlng" not in export.intervals.asked["streams"]["types"]
    assert "secret" not in "".join(p.read_text(encoding="utf-8") for p in export.folder.iterdir())


def test_a_failing_garmin_endpoint_keeps_the_old_files(export):
    export()
    before = (export.folder / "erholung.json").read_text(encoding="utf-8")
    export.garmin_down.add("sleep")
    result = export()
    assert set(result["failed"]) == {"erholung.json", "monate.json"}
    assert set(result["written"]) == {"einheiten.json", "plan.json"}
    assert (export.folder / "erholung.json").read_text(encoding="utf-8") == before


def test_without_a_garmin_key_the_rest_is_exported(export, monkeypatch):
    monkeypatch.delenv("GARMIN_PERSONAL_API_KEY")
    monkeypatch.setattr(server, "_garmin_client", None)
    result = export()
    assert "No Garmin API key" in result["failed"]["erholung.json"]
    assert {p.name for p in export.folder.iterdir()} == {"einheiten.json", "plan.json"}


def test_nothing_exported_is_an_error(export):
    export.intervals.down = {"wellness", "activities", "events"}
    with pytest.raises(IntervalsError, match="Nothing was exported"):
        export()
    assert not export.folder.exists()


def test_other_files_in_the_folder_are_left_alone(export):
    export.folder.mkdir()
    (export.folder / "status.json").write_text("mine", encoding="utf-8")
    export()
    assert (export.folder / "status.json").read_text(encoding="utf-8") == "mine"


@pytest.mark.parametrize(("folder", "message"), [
    (None, "DASHBOARD_EXPORT_DIR is not set"),
    ("  ", "DASHBOARD_EXPORT_DIR is not set"),
    ("relative/folder", "absolute path"),
    ("{tmp}/missing/export", "does not exist"),
    ("{tmp}/repository/export", "Git repository"),
])
def test_unsuitable_folders_are_refused_before_any_request(
    export, monkeypatch, tmp_path, folder, message
):
    (tmp_path / "repository" / ".git").mkdir(parents=True)
    if folder is None:
        monkeypatch.delenv("DASHBOARD_EXPORT_DIR")
    else:
        monkeypatch.setenv("DASHBOARD_EXPORT_DIR", folder.replace("{tmp}", str(tmp_path)))
    with pytest.raises(ValueError, match=message):
        export()
    assert export.intervals.asked == {}


def test_invalid_start_date(export):
    with pytest.raises(GarminError, match="YYYY-MM-DD"):
        export("June")


@pytest.mark.skipif(os.name == "nt", reason="Windows has no POSIX permissions")
def test_only_the_owner_can_read_the_export(export):
    export()
    assert export.folder.stat().st_mode & 0o077 == 0
    assert all(p.stat().st_mode & 0o077 == 0 for p in export.folder.iterdir())


def test_interrupted_write_keeps_the_old_file(tmp_path, monkeypatch):
    path = tmp_path / "a.json"
    local_files.write_json(path, {"rows": [1]})

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(local_files.json, "dump", interrupt)
    with pytest.raises(KeyboardInterrupt):
        local_files.write_json(path, {"rows": [2]})
    assert [p.name for p in tmp_path.iterdir()] == ["a.json"]
    assert json.loads(path.read_text(encoding="utf-8")) == {"rows": [1]}
