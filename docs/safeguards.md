# Safeguards

What can go wrong in this project, and which check catches it. If you change code
that a row names, run that check. If you find a new way to break things, add a row.

| Risk | Safeguard | Runs |
|---|---|---|
| `workout_doc` is sent again, so workouts never reach the watch | `test_workout_doc.py`; live: `selftest.py --write` | every PR; before a release |
| A tool loses a parameter or a key that a scheduled task relies on | `test_tool_contract.py` compares signatures and complete results | every PR |
| A key, token or health value ends up in the repo or in shared output | `test_repository.py` scans all files, `test_garmin_client.py` checks error messages, `test_probe_garmin.py` checks the probe; GitHub push protection for known key formats | every PR; every push |
| Missing data is reported as 0, or a real 0 disappears | `test_garmin_tools.py` | every PR |
| Section means, pauses or climbs of a session are wrong | `test_analysis.py` recalculates made-up activities whose results are known | every PR |
| A dashboard shows invented zeros, a wrong unit or an empty chart after a renamed column | `test_dashboard.py` compares complete rows | every PR |
| A failing source empties a dashboard file, or old data passes for new | the file is kept and named under `failed`; `test_dashboard.py` | every export; every PR |
| `compare_to_baseline` calls a normal week unusual, or judges by too few values | `test_baseline.py` | every PR |
| Garmin renames a field, which then silently disappears | `get_recovery` adds a warning after a week without a value; `selftest.py` reports `WARN garmin field names` | every call; before a release |
| Garmin changes a limit, the token format or an endpoint | `selftest.py`, then `scripts/probe_garmin.py` for details | before a release, or when a tool reports errors |
| Activities stop reaching Intervals.icu, so CTL/ATL are too low without any error | `check_connection` compares the last 30 days, or more on request, with Garmin's list; the weekly archive job does so too and shows a notification; `selftest.py` reports `WARN activity sync`; `test_garmin_tools.py` and `test_archive_garmin.py` test both | every call; weekly; before a release; every PR |
| The Garmin key expires | with `GARMIN_PERSONAL_API_KEY_EXPIRES` set, `check_connection` and a notification of the weekly archive job warn 14 days ahead; Garmin's email a week before | every call; weekly |
| HRV in Intervals.icu differs from Garmin's | `check_connection` names the nights; `selftest.py` reports `WARN hrv comparison`; `test_garmin_tools.py` | every call; before a release; every PR |
| Garmin is down or the key is missing | `test_garmin_tools.py`: Intervals.icu tools and the other sources keep working | every PR |
| The local archive loses or overwrites good data | `test_archive_garmin.py`: old days are frozen, a record is never replaced by an emptier one, writes are atomic | every PR |
| The local archive stops without anyone noticing | a failed scheduled run shows a notification; `test_archive_garmin.py` | every run |
| The local archive or the dashboard export is committed | both refuse folders inside a Git repository; `test_archive_garmin.py`, `test_dashboard.py` | every run; every PR |
| GPS positions end up in an export or an evaluation | neither requests them; `test_analysis.py` and `test_dashboard.py` check requests and files | every PR |
| Re-running an installer damages the client config | `test_installers.py`, plus a syntax check of both scripts in CI | every PR |
| It only works on the maintainer's machine | CI on Linux and Windows, oldest and newest supported Python | every PR |
| A new release of a dependency breaks the server | `uv.lock` pins versions for users; a weekly CI run tests the newest ones | weekly |

## Why the live APIs are not tested in CI

That would need real keys as secrets of a public repository, and the logs would be
public as well. The live check stays manual.

## Before a release

1. `uv run ruff check .` and `uv run pytest`
2. `uv run selftest.py --write` with both keys set. No `FAIL`; look into every `WARN`.
3. Restart the MCP client, call `check_connection`, and compare one day of
   `get_recovery` with the Garmin app.
4. Raise the version in `pyproject.toml` and `garmin_mcp_bridge/__init__.py`, then run
   `uv lock`.

## If a tool misbehaves

1. `check_connection` tells which of the two sources is affected.
2. `selftest.py` narrows it down to an endpoint or a field.
3. `scripts/probe_garmin.py --only NAME` shows what Garmin sends now. The output holds
   no values and can go into an issue.
4. Reproduce it with synthetic data in a test first, then fix it.
