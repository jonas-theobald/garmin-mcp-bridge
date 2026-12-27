#!/usr/bin/env python3
"""
Keep a local copy of Garmin's recovery data, one JSON file per day.

    uv run scripts/archive_garmin.py

Stores the records behind get_recovery as Garmin sends them: daily summaries
(stress, Body Battery, heart rate and more), sleep and HRV. Activities are not
included. The archive holds health data in plain text and therefore has to live
outside any Git repository.

The first run goes back one year. Later runs fetch what is new plus the last
two weeks, because a watch may sync late. Older days are only ever completed,
never changed, so a problem on Garmin's side cannot damage the archive.

If INTERVALS_API_KEY is set, the run also checks whether the activities of the
last 30 days reached Intervals.icu. That sync can stop without any error, and
check_connection only tells those who ask. With GARMIN_PERSONAL_API_KEY_EXPIRES
it warns two weeks before the key expires.

The key comes from GARMIN_PERSONAL_API_KEY or, on macOS, from the Keychain item
"garmin-personal-api". The scheduled job loads the repository's .env if there is
one.

    --dir PATH         Target folder. Defaults to ~/GarminArchive.
    --since DATE       Go back to this day (YYYY-MM-DD) and fill gaps.
    --notify           Show a macOS notification if the run fails, activities are
                       missing or the key is about to expire. A backup that stops
                       unnoticed is worse than none.
    --print-schedule   Print a launchd job for a weekly run. See the README.
"""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import plistlib
import shutil
import subprocess
import sys
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from garmin_mcp_bridge.client import IntervalsClient, IntervalsError
from garmin_mcp_bridge.garmin_client import (
    GarminAuthError,
    GarminError,
    GarminPersonalClient,
    key_expiry,
)
from garmin_mcp_bridge.local_files import enclosing_git_repository, write_json
from garmin_mcp_bridge.server import activity_sync

# Section in the day file -> client method.
SOURCES = {
    "daily_summary": "get_daily_summaries",
    "sleep": "get_sleep_summaries",
    "hrv": "get_hrv_summaries",
}
REPOSITORY = Path(__file__).resolve().parent.parent
FIRST_RUN_DAYS = 365
REFRESH_DAYS = 14
KEYCHAIN_SERVICE = "garmin-personal-api"
SCHEDULE_LABEL = "garmin-mcp-bridge.archive"


class ArchiveError(RuntimeError):
    """A local problem that stops the run. Messages contain no health data."""


# ---------------------------------------------------------------------- storage


def check_location(root: Path) -> None:
    repository = enclosing_git_repository(root)
    if repository:
        raise ArchiveError(
            f"{root} is inside the Git repository {repository}. Health data must not end "
            "up in a commit; choose another folder with --dir."
        )


def day_files(root: Path) -> list[Path]:
    return sorted(root.glob("[0-9][0-9][0-9][0-9]/????-??-??.json"))


def read_day(path: Path) -> dict:
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:
        content = None
    if not isinstance(content, dict):
        raise ArchiveError(f"{path} is damaged. Restore it from a backup or move it away.")
    return content


def count_values(value: Any) -> int:
    if isinstance(value, dict):
        return sum(count_values(v) for v in value.values())
    if isinstance(value, list):
        return sum(count_values(v) for v in value)
    return value is not None


def store(root: Path, source: str, record: dict, frozen_before: date) -> str:
    """Merge one record into its day file. Returns "new", "updated" or "kept"."""
    # Parsed because it becomes part of a path.
    day = date.fromisoformat(record["calendarDate"])
    path = root / f"{day:%Y}" / f"{day.isoformat()}.json"
    content = read_day(path)
    old = content.get(source)
    if old is not None and (
        day < frozen_before or old == record or count_values(record) < count_values(old)
    ):
        return "kept"
    write_json(path, {**content, "date": day.isoformat(), source: record}, sort_keys=True)
    return "new" if old is None else "updated"


# -------------------------------------------------------------------------- run


def last_archived(root: Path) -> dict[str, date]:
    """Latest day per source. One source may have failed while others worked."""
    latest: dict[str, date] = {}
    for path in reversed(day_files(root)):
        for source in SOURCES.keys() & read_day(path).keys():
            latest.setdefault(source, date.fromisoformat(path.stem))
        if len(latest) == len(SOURCES):
            break
    return latest


def archive(
    api: GarminPersonalClient, root: Path, today: date, since: date | None = None
) -> Iterator[tuple[bool, str]]:
    """Update the archive. Yields (succeeded, message) per source."""
    # Today is still changing; the next run picks it up.
    end = today - timedelta(days=1)
    refresh_from = today - timedelta(days=REFRESH_DAYS)
    latest = last_archived(root)
    for source, method in SOURCES.items():
        if since:
            start = since
        elif source in latest:
            start = min(latest[source], refresh_from)
        else:
            start = today - timedelta(days=FIRST_RUN_DAYS)
        try:
            records = getattr(api, method)(start.isoformat(), end.isoformat())
        except GarminAuthError:
            raise
        except GarminError as exc:
            yield False, f"{source}: {exc}"
            continue
        results = [store(root, source, record, refresh_from) for record in records]
        yield True, (
            f"{source}: {len(records)} days since {start}, "
            f"{results.count('new')} new, {results.count('updated')} updated"
        )


def check_sync(garmin: GarminPersonalClient) -> tuple[str, str]:
    """Did the recent activities reach Intervals.icu? Returns (status, message)."""
    if not os.environ.get("INTERVALS_API_KEY", "").strip():
        return "skip", "activity sync: INTERVALS_API_KEY is not set"
    intervals = IntervalsClient()
    try:
        sync = activity_sync(intervals, garmin)
    finally:
        intervals.close()
    if not sync["missing_count"]:
        return "ok", (
            f"activity sync: {sync['garmin_activities']} activities in "
            f"{sync['days']} days, none missing"
        )
    latest = max(a["start_date_local"] for a in sync["missing"])[:10]
    return "WARN", (
        f"{sync['missing_count']} of {sync['garmin_activities']} activities of the last "
        f"{sync['days']} days did not reach Intervals.icu, the latest from {latest}. "
        "check_connection names them and says what to do."
    )


def check_expiry(today: date) -> tuple[str, str]:
    """Does the Garmin key expire soon? Returns (status, message)."""
    expiry = key_expiry(today)
    if "warning" in expiry:
        return "WARN", expiry["warning"]
    if not expiry:
        return "skip", "key expiry: GARMIN_PERSONAL_API_KEY_EXPIRES is not set"
    return "ok", f"key expiry: {expiry['key_days_left']} days left"


def find_key() -> str | None:
    key = os.environ.get("GARMIN_PERSONAL_API_KEY", "").strip()
    if key or sys.platform != "darwin":
        return key or None
    found = subprocess.run(
        ["/usr/bin/security", "find-generic-password",
         "-a", getpass.getuser(), "-s", KEYCHAIN_SERVICE, "-w"],
        capture_output=True, text=True, check=False,
    )
    return found.stdout.strip() or None


def notify(message: str) -> None:
    if sys.platform != "darwin":
        return
    # Passed as an argument, so the text cannot be read as AppleScript.
    subprocess.run(
        ["/usr/bin/osascript",
         "-e", "on run argv",
         "-e", 'display notification (item 1 of argv) with title "Garmin MCP bridge"',
         "-e", "end run",
         message],
        check=False, capture_output=True,
    )


def schedule(root: Path) -> str:
    """A launchd job for Mondays at 9. A Mac asleep at that time catches up on waking."""
    python = [sys.executable]
    env_file = REPOSITORY / ".env"
    if env_file.exists():
        # launchd passes no shell environment, so uv has to load the file.
        uv = shutil.which("uv")
        if not uv:
            raise ArchiveError("uv is not on the PATH, but the job needs it to load .env.")
        python = [uv, "run", "--no-sync", "--project", str(REPOSITORY),
                  "--env-file", str(env_file), "python"]
    log = str(root / "archive.log")
    return plistlib.dumps({
        "Label": SCHEDULE_LABEL,
        "ProgramArguments": [
            *python, str(Path(__file__).resolve()), "--notify", "--dir", str(root),
        ],
        "StartCalendarInterval": {"Weekday": 1, "Hour": 9, "Minute": 0},
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }).decode()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Keep a local copy of Garmin's recovery data.")
    # Not in ~/Documents: macOS blocks scheduled jobs there, and it may be in iCloud.
    parser.add_argument("--dir", type=Path, default=Path.home() / "GarminArchive")
    parser.add_argument("--since", type=date.fromisoformat)
    parser.add_argument("--notify", action="store_true")
    parser.add_argument("--print-schedule", action="store_true")
    args = parser.parse_args(argv)
    root = args.dir.expanduser().resolve()
    # Importing the MCP server turns on a log line per request, which would bury
    # the few lines that matter in archive.log.
    logging.getLogger("httpx").setLevel(logging.WARNING)

    failures = []
    alerts = []
    try:
        check_location(root)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if args.print_schedule:
            print(schedule(root))
            return 0
        print(f"{date.today()}  {root}")
        # First, because an expired key ends the run and this explains why.
        status, message = check_expiry(date.today())
        print(f"  {status:5} {message}")
        if status == "WARN":
            alerts.append(message)
        api = GarminPersonalClient(api_key=find_key())
        for succeeded, message in archive(api, root, date.today(), args.since):
            print(f"  {'ok   ' if succeeded else 'FAIL '} {message}")
            if not succeeded:
                failures.append(message)
        status, message = check_sync(api)
        print(f"  {status:5} {message}")
        if status == "WARN":
            # The archive itself is complete, so this is no failed run.
            alerts.append(message)
        api.close()
    except (ArchiveError, GarminError, IntervalsError, OSError) as exc:
        print(f"  FAIL  {exc}")
        failures.append(str(exc))
    except Exception as exc:
        # The log needs the traceback, but nobody reads it without a notification.
        if args.notify:
            notify(f"The archive run stopped with an unexpected {type(exc).__name__}.")
        raise
    if args.notify:
        for message in failures[:1] + alerts:
            notify(message)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
