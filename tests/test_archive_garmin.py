"""Tests for the local archive. Its job is to not lose data and to not leak it."""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import plistlib
import re
import sys
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest
from conftest import FAKE_API_KEY, FAKE_GARMIN_KEY, FakeGarmin

from garmin_mcp_bridge.client import IntervalsClient

SCRIPT = Path(__file__).parent.parent / "scripts" / "archive_garmin.py"
TODAY = date(2026, 6, 30)


@pytest.fixture
def archive(monkeypatch):
    spec = importlib.util.spec_from_file_location("archive_garmin", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "archive_garmin", module)
    spec.loader.exec_module(module)
    # Never touch the real Keychain or show a real notification.
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: pytest.fail("subprocess used"))
    return module


class Garmin:
    """Serves one record per requested day; tests change ``level`` and ``down``."""

    def __init__(self):
        self.level: object = 1
        self.down: set[str] = set()
        self.first_day = date(2026, 6, 1)
        self.asked: dict[str, tuple[date, date]] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        source = next(s for s, part in
                      {"daily": "dailysummaries", "sleep": "Sleep", "hrv": "hrv"}.items()
                      if part in path)
        if source in self.down:
            return httpx.Response(500)
        start, end = map(date.fromisoformat, re.findall(r"\d{4}-\d\d-\d\d", str(request.url)))
        first, _ = self.asked.get(source, (start, end))
        self.asked[source] = (min(first, start), end)
        days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
        rows = [{"calendarDate": d.isoformat(), "source": source, "values": {"level": self.level}}
                for d in days if d >= self.first_day]
        key = {"daily": "data", "hrv": "hrvSummaries"}.get(source)
        return httpx.Response(200, json={key: rows} if key else rows)


@pytest.fixture
def garmin():
    return Garmin()


@pytest.fixture
def run(archive, garmin, garmin_client_for, tmp_path):
    def _run(today: date = TODAY, since: date | None = None) -> list[tuple[bool, str]]:
        garmin.asked.clear()
        api = garmin_client_for(FakeGarmin(garmin))
        return list(archive.archive(api, tmp_path, today, since))

    return _run


def _day(root: Path, day: str) -> dict:
    return json.loads((root / day[:4] / f"{day}.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------- what is stored


def test_first_run_stores_complete_records_for_a_year(run, garmin, tmp_path):
    messages = run()

    assert all(ok for ok, _ in messages)
    assert "29 new, 0 updated" in messages[0][1]
    assert set(garmin.asked.values()) == {(date(2025, 6, 30), date(2026, 6, 29))}
    record = {"calendarDate": "2026-06-01", "values": {"level": 1}}
    assert _day(tmp_path, "2026-06-01") == {
        "date": "2026-06-01",
        "daily_summary": record | {"source": "daily"},
        "sleep": record | {"source": "sleep"},
        "hrv": record | {"source": "hrv"},
    }
    # Today is incomplete and has to wait.
    assert not (tmp_path / "2026" / "2026-06-30.json").exists()


def test_second_run_only_asks_for_recent_days_and_changes_nothing(run, garmin, tmp_path):
    run()
    before = {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*.json")}
    messages = run()

    assert set(garmin.asked.values()) == {(date(2026, 6, 16), date(2026, 6, 29))}
    assert all("0 new, 0 updated" in text for _, text in messages)
    assert {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*.json")} == before


def test_recent_days_are_updated_and_older_days_stay_frozen(run, garmin, tmp_path):
    run()
    garmin.level = 2
    run(since=date(2026, 6, 1))

    assert _day(tmp_path, "2026-06-15")["sleep"]["values"]["level"] == 1
    assert _day(tmp_path, "2026-06-16")["sleep"]["values"]["level"] == 2


def test_a_record_is_never_replaced_by_an_emptier_one(run, garmin, tmp_path):
    run()
    garmin.level = None
    run()
    assert _day(tmp_path, "2026-06-29")["sleep"]["values"]["level"] == 1


# --------------------------------------------------------------------- failures


def test_a_failing_source_is_reported_and_caught_up_later(run, garmin, tmp_path):
    run()
    garmin.down = {"hrv"}
    messages = run(today=TODAY + timedelta(days=40))
    assert [ok for ok, _ in messages] == [True, True, False]
    assert "hrv" not in _day(tmp_path, "2026-07-20")

    garmin.down = set()
    run(today=TODAY + timedelta(days=41))

    # HRV resumes at its own last day, not at that of the other sources.
    assert garmin.asked["hrv"][0] == date(2026, 6, 29)
    assert garmin.asked["sleep"][0] == date(2026, 7, 27)
    assert set(_day(tmp_path, "2026-07-20")) == {"date", "daily_summary", "sleep", "hrv"}


def test_since_fills_gaps_in_old_days(run, garmin, tmp_path):
    garmin.down = {"hrv"}
    run()
    garmin.down = set()
    garmin.level = 2
    run(since=date(2026, 6, 1))

    day = _day(tmp_path, "2026-06-02")
    assert day["hrv"]["values"]["level"] == 2
    assert day["sleep"]["values"]["level"] == 1


def test_interrupted_write_keeps_the_old_file(archive, tmp_path, monkeypatch):
    path = tmp_path / "2026" / "2026-06-01.json"
    archive.write_json(path, {"date": "2026-06-01"})

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(archive.json, "dump", interrupt)
    with pytest.raises(KeyboardInterrupt):
        archive.write_json(path, {"date": "broken"})
    assert [p.name for p in path.parent.iterdir()] == [path.name]
    assert _day(tmp_path, "2026-06-01") == {"date": "2026-06-01"}


def test_damaged_file_stops_the_run_instead_of_being_overwritten(archive, run, tmp_path):
    run()
    damaged = tmp_path / "2026" / "2026-06-29.json"
    damaged.write_text("{", encoding="utf-8")
    with pytest.raises(archive.ArchiveError, match="damaged"):
        run()
    assert damaged.read_text(encoding="utf-8") == "{"


@pytest.mark.parametrize("day", ["../../evil", "2026-06-01/../../../evil"])
def test_a_date_from_the_api_cannot_leave_the_archive(archive, tmp_path, day):
    with pytest.raises(ValueError):
        archive.store(tmp_path, "sleep", {"calendarDate": day}, TODAY)
    assert list(tmp_path.iterdir()) == []


# ------------------------------------------------------------- privacy and usage


def test_refuses_a_folder_inside_a_git_repository(archive, tmp_path, capsys):
    (tmp_path / ".git").mkdir()
    target = tmp_path / "data" / "garmin"
    assert archive.main(["--dir", str(target)]) == 1
    assert "Git repository" in capsys.readouterr().out
    assert not target.exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows has no POSIX permissions")
def test_only_the_owner_can_read_the_archive(run, tmp_path):
    run()
    assert (tmp_path / "2026").stat().st_mode & 0o077 == 0
    assert (tmp_path / "2026" / "2026-06-01.json").stat().st_mode & 0o077 == 0


@pytest.fixture
def command(archive, garmin, garmin_client_for, tmp_path, monkeypatch):
    """Run main() against the fake API and record notifications."""
    notified: list[str] = []
    monkeypatch.setenv("GARMIN_PERSONAL_API_KEY", FAKE_GARMIN_KEY)
    monkeypatch.setattr(archive, "notify", notified.append)

    def _command(*options: str, handler=None) -> tuple[int, list[str]]:
        api = garmin_client_for(handler or FakeGarmin(garmin))
        monkeypatch.setattr(archive, "GarminPersonalClient", lambda api_key: api)
        return archive.main(["--dir", str(tmp_path / "archive"), *options]), notified

    _command.notified = notified
    return _command


def test_successful_run_prints_counts_only(command, garmin, capsys):
    garmin.level = 987654
    assert command("--notify", "--since", "2026-06-01") == (0, [])
    out = capsys.readouterr().out
    assert "sleep:" in out and "987654" not in out and FAKE_GARMIN_KEY not in out


def test_expired_key_fails_loudly(command, capsys):
    code, notified = command("--notify", handler=lambda request: httpx.Response(401))
    assert code == 1
    assert len(notified) == 1 and "rejected the API key" in notified[0]
    assert FAKE_GARMIN_KEY not in capsys.readouterr().out


def test_single_failing_source_fails_the_run(command, garmin):
    garmin.down = {"sleep"}
    code, notified = command("--notify", "--since", "2026-06-01")
    assert code == 1 and "sleep" in notified[0]


@pytest.mark.parametrize(("days_left", "status", "alerts"), [(15, "ok", 0), (14, "WARN", 1)])
def test_key_about_to_expire_is_notified(
    command, monkeypatch, capsys, days_left, status, alerts
):
    expires = date.today() + timedelta(days=days_left)
    monkeypatch.setenv("GARMIN_PERSONAL_API_KEY_EXPIRES", expires.isoformat())
    code, notified = command("--notify", "--since", "2026-06-01")
    # The archive itself worked, so the run did not fail.
    assert (code, len(notified)) == (0, alerts)
    assert all(f"expires on {expires}" in message for message in notified)
    line = capsys.readouterr().out.splitlines()[1]
    assert line.split()[0] == status


# --------------------------------------------------------------- activity sync


@pytest.fixture
def synced(archive, command, garmin, garmin_client_for, monkeypatch):
    """Run main() with two recorded activities, of which ``arrived`` were synced."""
    start = date.today() - timedelta(days=3)
    recorded = [
        {"activityId": number, "startTimeLocal": f"{start - timedelta(days=number)} 08:00:00",
         "endTimeGMT": f"{start - timedelta(days=number)} 09:00:00",
         "activityType": {"typeKey": "running"}}
        for number in (1, 2)
    ]
    monkeypatch.setenv("INTERVALS_API_KEY", FAKE_API_KEY)

    def _synced(arrived: list[int], status: int = 200) -> tuple[int, list[str]]:
        def intervals(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, json=[{"external_id": str(n)} for n in arrived])

        def garmin_api(request: httpx.Request) -> httpx.Response:
            if "activities" in request.url.path:
                return httpx.Response(200, json=recorded)
            return garmin(request)

        monkeypatch.setattr(archive, "IntervalsClient", lambda: IntervalsClient(
            api_key=FAKE_API_KEY, transport=httpx.MockTransport(intervals)))
        return command("--notify", "--since", "2026-06-01", handler=FakeGarmin(garmin_api))

    _synced.latest = str(start - timedelta(days=1))
    return _synced


def test_no_notification_if_all_activities_arrived(synced, capsys):
    assert synced([1, 2]) == (0, [])
    assert "2 activities in 30 days, none missing" in capsys.readouterr().out


def test_requests_are_not_logged(synced, caplog):
    caplog.set_level(logging.INFO)
    synced([1, 2])
    assert [r for r in caplog.records if r.name == "httpx"] == []


def test_missing_activities_are_notified_without_failing_the_archive(synced, capsys):
    code, notified = synced([])
    assert code == 0
    assert len(notified) == 1
    assert "2 of 2 activities" in notified[0] and f"latest from {synced.latest}" in notified[0]
    assert "WARN" in capsys.readouterr().out


def test_a_failing_source_does_not_hide_missing_activities(synced, garmin):
    garmin.down = {"sleep"}
    code, notified = synced([1])
    assert code == 1
    assert "sleep" in notified[0] and "1 of 2 activities" in notified[1]


def test_a_sync_check_that_cannot_run_is_no_silent_success(synced, capsys):
    code, notified = synced([], status=401)
    assert code == 1
    assert len(notified) == 1 and "INTERVALS_API_KEY" in notified[0]
    assert FAKE_API_KEY not in capsys.readouterr().out


def test_without_an_intervals_key_the_check_is_skipped(command, capsys):
    assert command("--notify", "--since", "2026-06-01") == (0, [])
    assert "skip  activity sync" in capsys.readouterr().out


def test_an_unforeseen_error_is_notified_too(archive, command, monkeypatch):
    def broken(*args):
        raise KeyError("private detail")

    monkeypatch.setattr(archive, "archive", broken)
    with pytest.raises(KeyError):
        command("--notify")
    assert command.notified == ["The archive run stopped with an unexpected KeyError."]


# -------------------------------------------------------------------- schedule


def test_schedule_is_a_valid_launchd_job_without_a_key(archive, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(archive, "REPOSITORY", tmp_path / "no-env-file-here")
    monkeypatch.setenv("GARMIN_PERSONAL_API_KEY", FAKE_GARMIN_KEY)
    assert archive.main(["--dir", str(tmp_path), "--print-schedule"]) == 0
    out = capsys.readouterr().out
    job = plistlib.loads(out.encode())
    assert job["ProgramArguments"][1:3] == [str(SCRIPT.resolve()), "--notify"]
    assert job["StartCalendarInterval"] == {"Weekday": 1, "Hour": 9, "Minute": 0}
    assert FAKE_GARMIN_KEY not in out


def test_schedule_loads_the_env_file_through_uv(archive, tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(f"GARMIN_PERSONAL_API_KEY={FAKE_GARMIN_KEY}", encoding="utf-8")
    monkeypatch.setattr(archive, "REPOSITORY", tmp_path)

    monkeypatch.setattr(archive.shutil, "which", lambda name: "/somewhere/uv")
    text = archive.schedule(tmp_path / "archive")
    arguments = plistlib.loads(text.encode())["ProgramArguments"]
    assert arguments[0] == "/somewhere/uv"
    assert arguments[arguments.index("--env-file") + 1] == str(env_file)
    assert arguments[-4:-1] == [str(SCRIPT.resolve()), "--notify", "--dir"]
    assert FAKE_GARMIN_KEY not in text

    monkeypatch.setattr(archive.shutil, "which", lambda name: None)
    with pytest.raises(archive.ArchiveError, match="uv"):
        archive.schedule(tmp_path / "archive")


def test_key_is_read_from_the_keychain_on_macos_only(archive, monkeypatch):
    class Found:
        stdout = "from-keychain\n"

    monkeypatch.setattr(archive.subprocess, "run", lambda *a, **k: Found)
    monkeypatch.setattr(archive.sys, "platform", "darwin")
    assert archive.find_key() == "from-keychain"
    monkeypatch.setattr(archive.sys, "platform", "linux")
    assert archive.find_key() is None
    monkeypatch.setenv("GARMIN_PERSONAL_API_KEY", " from-env ")
    assert archive.find_key() == "from-env"
