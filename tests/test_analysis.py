"""Tests for the evaluation of per-second streams. The activities are made up."""

from __future__ import annotations

import httpx
import pytest

from garmin_mcp_bridge import analysis, server


class Recorder:
    """Builds the streams of an activity second by second."""

    def __init__(self, altitude: float = 500):
        self.streams: dict[str, list] = {name: [] for name in analysis.STREAMS}
        self.now, self.metres, self.altitude = -1, 0.0, altitude

    def go(self, seconds: int, speed: float, climb: float = 0.0, hr: int | None = 140):
        for _ in range(seconds):
            self.now += 1
            self.metres += speed
            self.altitude += climb / seconds
            for name, value in zip(
                analysis.STREAMS, (self.now, hr, self.altitude, self.metres, speed), strict=True
            ):
                self.streams[name].append(value)
        return self

    def stop_watch(self, seconds: int):
        self.now += seconds
        return self


@pytest.fixture
def mountain():
    """3 km up, a break at the top with the watch stopped, 3 km down with one stop."""
    return (
        Recorder().go(1500, 2, climb=300, hr=140).stop_watch(600)
        .go(500, 3, climb=-150, hr=150).go(90, 0, hr=120).go(500, 3, climb=-150, hr=150)
    ).streams


def test_a_mountain_is_divided_at_the_top(mountain):
    result = analysis.analyze(mountain)
    assert result["split"] == {"at": "highest_point", "km": 3.0}
    up, down = result["parts"]
    assert up == {
        "km": 3.0, "minutes": 25.0, "moving_min": 25.0, "speed_kmh": 7.2,
        "hr_mean": 140, "hr_max": 140, "climb_m": 299, "descent_m": 0,
    }
    # 1000 s at 150 and 90 s standing at 120.
    assert (down["minutes"], down["moving_min"], down["hr_mean"]) == (18.2, 16.7, 148)
    assert (down["speed_kmh"], down["climb_m"], down["descent_m"]) == (10.8, 0, 298)


def test_both_kinds_of_pauses_are_told_apart(mountain):
    result = analysis.analyze(mountain)
    assert (result["paused_min"], result["standing_min"]) == (10.0, 1.5)
    assert result["pauses"] == [
        {"kind": "recording_paused", "km": 3.0, "after_min": 25.0, "minutes": 10.0},
        {"kind": "standing", "km": 4.5, "after_min": 43.3, "minutes": 1.5},
    ]


def test_short_stops_count_in_the_total_but_are_not_listed():
    streams = Recorder().go(300, 3).go(30, 0).go(300, 3).stop_watch(30).go(300, 3).streams
    result = analysis.analyze(streams)
    assert (result["pauses"], result["standing_min"], result["paused_min"]) == ([], 0.5, 0.5)


def test_a_stop_at_the_end_is_found():
    result = analysis.analyze(Recorder().go(300, 3).go(120, 0).streams)
    assert [p["minutes"] for p in result["pauses"]] == [2.0]


def test_uphill_and_downhill_are_separated(mountain):
    ground = analysis.analyze(mountain)["terrain"]
    assert ground["uphill"]["km"] == pytest.approx(3, abs=0.06)
    assert ground["downhill"]["km"] == pytest.approx(3, abs=0.06)
    assert (ground["uphill"]["hr_mean"], ground["downhill"]["hr_mean"]) == (140, 148)


def test_flat_ground_is_neither(mountain):
    ground = analysis.analyze(Recorder().go(1000, 3, climb=20).streams)["terrain"]
    assert set(ground) == {"flat"}


def test_kilometre_splits():
    splits = analysis.analyze(Recorder().go(400, 5, hr=130).go(100, 4, hr=160).streams)["km_splits"]
    assert [s["split"] for s in splits] == [1, 2, 3]
    assert [s["km"] for s in splits] == pytest.approx([1.0, 1.0, 0.4], abs=0.011)
    assert [s["hr_mean"] for s in splits] == [130, 130, 160]
    # Ends with a single sample at exactly 2000 m.
    assert len(analysis.analyze(Recorder().go(400, 5).streams)["km_splits"]) == 2
    assert splits[0]["minutes"] == pytest.approx(3.3, abs=0.05)


def test_a_small_hill_does_not_divide():
    streams = Recorder().go(500, 3, climb=190).go(600, 3, climb=-190).streams
    assert analysis.analyze(streams)["split"]["at"] == "half_distance"


@pytest.mark.parametrize(("climb", "split_km", "expected"), [
    (150, None, {"at": "half_distance", "km": 1.5}),
    (400, 1.0, {"at": "given_km", "km": 1.0}),
    # The top is the finish: dividing there would leave nothing for the second part.
    (400, None, {"at": "half_distance", "km": 1.5}),
])
def test_without_a_summit_on_the_way_distance_decides(climb, split_km, expected):
    streams = Recorder().go(1500, 2, climb=climb).streams
    assert analysis.analyze(streams, split_km)["split"] == expected


def test_a_split_beyond_the_end_still_gives_two_parts():
    parts = analysis.analyze(Recorder().go(100, 3).streams, split_km=99)["parts"]
    assert len(parts) == 2 and parts[1]["minutes"] == 0.0


def test_drift_uses_moving_time():
    streams = Recorder().go(600, 3, hr=140).go(300, 0, hr=90).go(600, 3, hr=147).streams
    assert analysis.analyze(streams)["hr_drift"] == {
        "first_half": 140, "second_half": 147, "change_percent": 5.0,
    }


def test_a_coarser_recording_gives_the_same_means():
    fine = Recorder().go(600, 3, hr=140).go(300, 3, hr=170).streams
    # The watch saved every second at first and every fifth later on.
    keep = [*range(600), *range(600, 900, 5)]
    coarse = {name: [values[i] for i in keep] for name, values in fine.items()}
    for streams in (fine, coarse):
        whole = analysis.read_samples(streams)
        assert analysis._stretch(whole, list(range(len(whole))))["hr_mean"] == 150


def test_missing_measurements_are_left_out_and_not_zero():
    streams = Recorder().go(100, 3, hr=None).go(100, 3, hr=150).streams
    first, second = analysis.analyze(streams)["parts"]
    assert "hr_mean" not in first and "hr_max" not in first
    assert second["hr_mean"] == 150


def test_a_measured_zero_counts():
    assert analysis._mean([0, 10, None], [1, 1, 1], range(3)) == 5


def test_no_sample_belongs_to_both_parts():
    streams = Recorder().go(300, 3, hr=170).go(300, 3, hr=140).streams
    first, second = analysis.analyze(streams)["parts"]
    assert (first["hr_max"], second["hr_max"]) == (170, 140)


def test_strength_training_without_distance_is_divided_by_time():
    streams = {"time": list(range(600)), "heartrate": [100] * 300 + [120] * 300}
    result = analysis.analyze(streams)
    assert result["split"] == {"at": "half_time"}
    assert [p["hr_mean"] for p in result["parts"]] == [100, 120]
    assert result["parts"][0].keys() == {"minutes", "moving_min", "hr_mean", "hr_max"}
    assert "terrain" not in result and "km_splits" not in result


def test_speed_is_derived_if_the_device_sent_none():
    streams = Recorder().go(300, 3).go(120, 0).streams
    del streams["velocity_smooth"]
    assert analysis.analyze(streams)["standing_min"] == 2.0


@pytest.mark.parametrize("streams", [{}, {"time": []}, {"time": [0]}, {"heartrate": [1, 2]}])
def test_nothing_to_evaluate(streams):
    assert analysis.analyze(streams) is None


def test_altitude_noise_is_no_climb():
    assert analysis.climb_and_descent([100, 101, 100, 101, None, 100] * 50) == (0, 0)


def test_curve_keeps_the_means_and_shows_the_pause(mountain):
    samples = analysis.read_samples(mountain)
    _, cut = analysis.split_index(samples)
    points = analysis.curve(samples, cut)
    assert len(points) == pytest.approx(200, abs=1)
    for part, expected in ((1, 140), (2, 148)):
        pulse = [p["hr"] for p in points if p["part"] == part]
        assert sum(pulse) / len(pulse) == pytest.approx(expected, abs=1)
    # The point after the stopped watch has no speed, neither 0 nor an invented one.
    assert [p["speed_kmh"] for p in points].count(None) == 1
    assert [p["km"] for p in points] == sorted(p["km"] for p in points)


def test_short_activity_has_fewer_points_than_requested():
    samples = analysis.read_samples(Recorder().go(20, 3).streams)
    assert len(analysis.curve(samples, 9)) == 20


# --------------------------------------------------------------------- the tool


@pytest.fixture
def activity(install_server_client, mountain):
    asked = []

    def _install(streams):
        def handler(request: httpx.Request) -> httpx.Response:
            asked.append(request)
            if request.url.path.endswith("/streams"):
                rows = [{"type": name, "data": data} for name, data in streams.items()]
                return httpx.Response(200, json=rows)
            return httpx.Response(200, json={
                "id": "i1", "name": "Test", "type": "TrailRun", "raw_only": 1,
                "start_date_local": "2026-01-01T08:00:00",
            })

        install_server_client(handler)
        return asked

    return _install


def test_tool_returns_the_evaluation_without_positions(activity, mountain):
    asked = activity(mountain)
    result = server.analyze_activity("i1")
    assert (result["id"], result["type"], len(result["parts"])) == ("i1", "TrailRun", 2)
    assert "raw_only" not in result
    streams = next(r for r in asked if r.url.path.endswith("/streams"))
    assert streams.url.params["types"] == "time,heartrate,altitude,distance,velocity_smooth"


def test_tool_explains_an_activity_without_streams(activity):
    activity({})
    assert "no recorded time series" in server.analyze_activity("i1")["note"]
