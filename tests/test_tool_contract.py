"""The contract of the Intervals.icu tools: names, parameters and return shapes.

Scheduled tasks and saved prompts call these tools by name, and nobody is there
to notice when a key disappears. A failure here means a breaking change. Adapt
the expectation only if that is intended, and say so in the release notes.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import subprocess
import sys

import httpx
import pytest

from garmin_mcp_bridge import server

SIGNATURES = {
    "check_connection": "(days_back: 'int' = 30) -> 'dict'",
    "get_athlete_profile": "() -> 'dict'",
    "list_activities": (
        "(oldest: 'str | None' = None, newest: 'str | None' = None, "
        "days_back: 'int' = 14, activity_type: 'str | None' = None) -> 'dict'"
    ),
    "get_activity": "(activity_id: 'str', include_intervals: 'bool' = True) -> 'dict'",
    "get_activity_streams": "(activity_id: 'str', types: 'list[str] | None' = None) -> 'dict'",
    "analyze_activity": "(activity_id: 'str', split_km: 'float | None' = None) -> 'dict'",
    "export_dashboard_data": (
        "(activities_since: 'str', session_ids: 'list[str] | None' = None) -> 'dict'"
    ),
    "get_wellness": (
        "(oldest: 'str | None' = None, newest: 'str | None' = None, "
        "days_back: 'int' = 14) -> 'dict'"
    ),
    "compare_to_baseline": "(newest: 'str | None' = None) -> 'dict'",
    "list_planned_workouts": (
        "(oldest: 'str | None' = None, newest: 'str | None' = None, "
        "days_ahead: 'int' = 14) -> 'dict'"
    ),
    "create_planned_workout": (
        "(start_date: 'str', name: 'str', description: 'str', "
        "activity_type: 'str' = 'Run', moving_time: 'int | None' = None, "
        "target: 'str' = 'HR', training_load: 'int | None' = None, "
        "external_id: 'str | None' = None) -> 'dict'"
    ),
    "delete_planned_workout": "(event_id: 'int') -> 'dict'",
    "get_recovery": (
        "(oldest: 'str | None' = None, newest: 'str | None' = None, "
        "days_back: 'int' = 14) -> 'dict'"
    ),
    "get_sleep_detail": "(date: 'str') -> 'dict'",
}


def test_signatures():
    actual = {name: str(inspect.signature(getattr(server, name))) for name in SIGNATURES}
    assert actual == SIGNATURES


def test_exactly_these_tools_are_registered():
    tools = asyncio.run(server.mcp.list_tools())
    assert {tool.name for tool in tools} == set(SIGNATURES)
    assert all(tool.description for tool in tools)


# -------------------------------------------------------------- return shapes


@pytest.fixture
def intervals(install_server_client):
    """Answer every Intervals.icu call with one payload and record the request."""
    requests: list[httpx.Request] = []

    def _serve(payload: object) -> list[httpx.Request]:
        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json=payload)

        install_server_client(handler)
        return requests

    return _serve


RANGE = {"oldest": "2026-01-01", "newest": "2026-01-14"}


def test_list_activities(intervals):
    requests = intervals([
        {"id": "i1", "type": "Run", "moving_time": 3600, "distance": 10_000.0,
         "total_elevation_gain": 100.4, "icu_training_load": 50, "raw_only": 1, "feel": None},
        {"id": "i2", "type": "Run", "moving_time": 1800},
        {"id": "i3", "type": "Ride", "moving_time": 999},
    ])

    assert server.list_activities("2026-01-01", "2026-01-14", activity_type="run") == {
        "range": RANGE,
        "count": 2,
        "totals": {
            "moving_time_h": 1.5, "distance_km": 10.0, "elevation_gain_m": 100,
            "training_load": 50,
        },
        "activities": [
            {"id": "i1", "distance": 10_000.0, "moving_time": 3600, "type": "Run",
             "total_elevation_gain": 100.4, "icu_training_load": 50},
            {"id": "i2", "type": "Run", "moving_time": 1800},
        ],
    }
    assert dict(requests[0].url.params) == RANGE


def test_get_activity(intervals):
    requests = intervals({
        "id": "i1", "name": "Test", "raw_only": 1,
        "icu_intervals": [{"type": "WORK", "zone": 4, "raw_only": 1}],
    })
    base = {"id": "i1", "name": "Test"}
    assert server.get_activity("i1") == base | {"intervals": [{"type": "WORK", "zone": 4}]}
    assert server.get_activity("i1", include_intervals=False) == base
    assert [r.url.params["intervals"] for r in requests] == ["true", "false"]


def test_get_activity_streams(intervals):
    requests = intervals([{"type": "heartrate", "data": [100, 120]}, {"type": "latlng"}])
    assert server.get_activity_streams("i1", ["heartrate", "latlng"]) == {
        "activity_id": "i1",
        "streams": [
            {"type": "heartrate", "points": 2, "min": 100, "max": 120, "mean": 110.0,
             "series": [100, 120]},
            {"type": "latlng", "points": 0, "series": []},
        ],
    }
    assert requests[0].url.params["types"] == "heartrate,latlng"


def test_get_wellness(intervals):
    intervals([
        {"id": "2026-01-01", "hrv": 60, "restingHR": 50, "sleepSecs": 27_000, "raw_only": 1},
        {"id": "2026-01-02", "hrv": 70, "restingHR": None},
    ])
    assert server.get_wellness("2026-01-01", "2026-01-14") == {
        "range": RANGE,
        "count": 2,
        "baselines": {
            "hrv_mean": 65.0, "resting_hr_mean": 50.0, "sleep_h_mean": 7.5, "weight_mean": None,
        },
        "days": [
            {"id": "2026-01-01", "hrv": 60, "restingHR": 50, "sleepSecs": 27_000},
            {"id": "2026-01-02", "hrv": 70},
        ],
    }


def test_get_athlete_profile(intervals):
    intervals({"id": "i1", "name": "Test", "raw_only": 1,
               "sportSettings": [{"types": ["Run"], "lthr": 170, "raw_only": 1}]})
    assert server.get_athlete_profile() == {
        "id": "i1", "name": "Test", "sport_settings": [{"types": ["Run"], "lthr": 170}],
    }


def test_list_planned_workouts(intervals):
    intervals([{"id": 5, "category": "WORKOUT", "name": "Test", "raw_only": 1}])
    assert server.list_planned_workouts("2026-01-01", "2026-01-14") == {
        "range": RANGE,
        "count": 1,
        "events": [{"id": 5, "category": "WORKOUT", "name": "Test"}],
    }


def test_create_planned_workout(intervals):
    requests = intervals({"id": 5, "name": "Test", "type": "Run", "moving_time": 300,
                          "start_date_local": "2026-01-01T00:00:00", "icu_training_load": 9,
                          "workout_doc": {"steps": [{}]}, "raw_only": 1})
    result = server.create_planned_workout(
        "2026-01-01", "Test", "- 5m Z1", moving_time=300, training_load=9
    )
    assert "sync" in result.pop("note")
    assert result == {
        "id": 5, "start_date_local": "2026-01-01T00:00:00", "name": "Test", "type": "Run",
        "moving_time": 300, "icu_training_load": 9, "parsed_steps": 1, "garmin_sync_likely": True,
    }
    body = json.loads(requests[0].content)
    assert (body["moving_time"], body["icu_training_load"]) == (300, 9)


def test_delete_planned_workout(intervals):
    requests = intervals({})
    assert server.delete_planned_workout(5) == {"deleted": 5}
    assert (requests[0].method, requests[0].url.path) == ("DELETE", "/api/v1/athlete/0/events/5")


# --------------------------------------------------------------- the real process


def _run_server(env: dict[str, str]) -> subprocess.Popen:
    clean = {k: v for k, v in os.environ.items()
             if k not in ("INTERVALS_API_KEY", "GARMIN_PERSONAL_API_KEY")}
    return subprocess.Popen(
        [sys.executable, "-m", "garmin_mcp_bridge.server"], env=clean | env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


def test_server_starts_over_stdio_without_a_garmin_key():
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        }},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    process = _run_server({"INTERVALS_API_KEY": "test-placeholder-key"})
    try:
        for message in messages:
            process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()
        replies = [json.loads(process.stdout.readline()) for _ in range(2)]
    finally:
        process.kill()
        process.communicate()
    assert {tool["name"] for tool in replies[1]["result"]["tools"]} == set(SIGNATURES)


def test_server_refuses_to_start_without_an_intervals_key():
    process = _run_server({})
    _, stderr = process.communicate(timeout=30)
    assert process.returncode != 0
    assert "INTERVALS_API_KEY is not set" in stderr
