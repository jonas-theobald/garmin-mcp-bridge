#!/usr/bin/env python3
"""
End-to-end check against the live Intervals.icu and Garmin APIs.

Run this before wiring the server into an MCP client, so a failure points at
credentials or the sync rather than at the MCP plumbing.

    INTERVALS_API_KEY=your_key uv run selftest.py

Add --write to also create and immediately delete a throwaway planned workout.
That is the only way to confirm the path that pushes sessions to your watch.

The Garmin checks run only if GARMIN_PERSONAL_API_KEY is set, and report counts
rather than health values.
"""

import os
import sys
from datetime import date, timedelta

from garmin_mcp_bridge.client import IntervalsClient, IntervalsError
from garmin_mcp_bridge.garmin_client import GarminError, GarminPersonalClient
from garmin_mcp_bridge.server import (
    _RECOVERY_DAILY_FIELDS,
    _RECOVERY_HRV_FIELDS,
    _RECOVERY_SLEEP_FIELDS,
    activity_sync,
    analyze_activity,
    compare_to_baseline,
    hrv_comparison,
    never_reported,
    with_zero_stress,
)

PASS, WARN, FAIL, SKIP = "PASS", "WARN", "FAIL", "SKIP"
results: list[tuple[str, str, str]] = []


def check(name: str, fn):
    try:
        results.append((PASS, name, fn()))
    except (IntervalsError, GarminError) as exc:
        results.append((FAIL, name, str(exc)))
    except Exception as exc:  # noqa: BLE001 - a selftest reports everything
        results.append((FAIL, name, f"{type(exc).__name__}: {exc}"))


def check_garmin(intervals: IntervalsClient, oldest: str, newest: str) -> None:
    if not os.environ.get("GARMIN_PERSONAL_API_KEY", "").strip():
        results.append((SKIP, "garmin personal api", "optional, GARMIN_PERSONAL_API_KEY not set"))
        return

    garmin: dict = {}

    def _summaries():
        garmin["api"] = GarminPersonalClient()
        rows = [with_zero_stress(r) for r in garmin["api"].get_daily_summaries(oldest, newest)]
        garmin["daily"] = rows
        stress = sum(1 for r in rows if (r.get("stress") or {}).get("avgLevel") is not None)
        battery = sum(1 for r in rows if (r.get("bodyBattery") or {}).get("maxValue") is not None)
        return f"{len(rows)} days, {stress} with stress, {battery} with Body Battery"

    def _hrv():
        garmin["hrv"] = garmin["api"].get_hrv_summaries(oldest, newest)
        return f"{len(garmin['hrv'])} nights"

    def _sleep():
        rows = garmin["sleep"] = garmin["api"].get_sleep_summaries(oldest, newest)
        garmin["nights"] = [r["calendarDate"] for r in rows if r.get("sleepTimeSeconds")]
        return f"{len(garmin['nights'])} nights"

    def _sleep_detail():
        if not garmin["nights"]:
            return "no night available to inspect"
        night = garmin["api"].get_sleep(garmin["nights"][-1])
        stages = sum(1 for k in ("deep", "light", "rem") if night.get(f"{k}SleepSeconds"))
        return f"{stages} of 3 sleep stages, score {'yes' if night.get('sleepScores') else 'no'}"

    def _sync():
        garmin["sync"] = sync = activity_sync(intervals, garmin["api"])
        return (
            f"{sync['garmin_activities']} activities in {sync['days']}d, "
            f"{sync['missing_count']} missing in Intervals.icu"
        )

    def _hrv_comparison():
        garmin["compared"] = compared = hrv_comparison(intervals, garmin["api"])
        return (
            f"{compared['compared_nights']} nights in {compared['days']}d, "
            f"{compared['differing_count']} differ from Intervals.icu"
        )

    check("garmin key + daily summaries", _summaries)
    if results[-1][0] == FAIL:
        for name in ("garmin hrv", "garmin sleep", "garmin sleep detail", "activity sync",
                     "hrv comparison"):
            results.append((SKIP, name, "daily summaries failed"))
        return
    check("garmin hrv", _hrv)
    check("garmin sleep", _sleep)
    if "nights" in garmin:
        check("garmin sleep detail", _sleep_detail)
    check("activity sync", _sync)
    if garmin.get("sync", {}).get("missing_count"):
        # The code works; the account's connection needs attention.
        results[-1] = (WARN, *results[-1][1:])
    check("hrv comparison", _hrv_comparison)
    if garmin.get("compared", {}).get("differing_count"):
        results[-1] = (WARN, *results[-1][1:])

    # Dropped silently at runtime, so this is where a renamed field shows up.
    sources = {
        "daily": _RECOVERY_DAILY_FIELDS,
        "hrv": _RECOVERY_HRV_FIELDS,
        "sleep": _RECOVERY_SLEEP_FIELDS,
    }
    absent = [
        name
        for source, fields in sources.items()
        if source in garmin
        for name in never_reported(garmin[source], fields)
    ]
    detail = f"never a value in 30d: {', '.join(absent)}" if absent else "all fields seen"
    results.append((WARN if absent else PASS, "garmin field names", detail))
    garmin["api"].close()


def main() -> int:
    write_mode = "--write" in sys.argv

    try:
        api = IntervalsClient()
    except IntervalsError as exc:
        print(f"{FAIL}  {exc}")
        return 1

    today = date.today()
    month_ago = (today - timedelta(days=30)).isoformat()
    today_str = today.isoformat()
    state: dict = {}

    def _auth():
        athlete = api.get_athlete()
        state["athlete"] = athlete
        return f"athlete {athlete.get('id')} ({athlete.get('name')})"

    def _zones():
        settings = state["athlete"].get("sportSettings") or []
        run = next(
            (s for s in settings if "Run" in (s.get("types") or [])),
            settings[0] if settings else None,
        )
        if not run:
            raise RuntimeError("no sport settings found")
        return (
            f"LTHR={run.get('lthr')} maxHR={run.get('max_hr')} "
            f"zones={len(run.get('hr_zones') or [])}"
        )

    def _activities():
        acts = api.list_activities(month_ago, today_str)
        state["activities"] = acts
        if not acts:
            return "0 activities in last 30d — has the Garmin backfill run?"
        newest = acts[0]
        return (
            f"{len(acts)} activities, newest: {newest.get('type')} "
            f"{newest.get('start_date_local')}"
        )

    def _detail():
        acts = state.get("activities") or []
        if not acts:
            raise RuntimeError("no activity available to inspect")
        act = api.get_activity(acts[0]["id"], intervals=True)
        return f"{act.get('name')} — {len(act.get('icu_intervals') or [])} intervals"

    def _streams():
        acts = state.get("activities") or []
        if not acts:
            raise RuntimeError("no activity available to inspect")
        streams = api.get_streams(acts[0]["id"], ["heartrate", "altitude"])
        return f"streams: {({s.get('type'): len(s.get('data') or []) for s in streams})}"

    def _analysis():
        acts = state.get("activities") or []
        if not acts:
            raise RuntimeError("no activity available to inspect")
        result = analyze_activity(acts[0]["id"])
        if "parts" not in result:
            return result["note"]
        return f"{result['samples']} samples, {len(result.get('km_splits', []))} kilometre splits"

    def _wellness():
        records = api.get_wellness(month_ago, today_str)
        with_hrv = sum(1 for r in records if r.get("hrv") is not None)
        return f"{len(records)} days, {with_hrv} with HRV"

    def _baseline():
        metrics = compare_to_baseline()["metrics"]
        enough = [m for m in metrics.values() if m["status"] != "not_enough_data"]
        return f"{len(enough)} of {len(metrics)} metrics have enough data"

    def _events():
        events = api.list_events(today_str, (today + timedelta(days=30)).isoformat())
        return f"{len(events)} planned events in next 30d"

    check("auth + athlete profile", _auth)
    check("sport settings / zones", _zones)
    check("list activities (30d)", _activities)
    check("activity detail + intervals", _detail)
    check("activity streams", _streams)
    check("activity analysis", _analysis)
    check("wellness (HRV/sleep/RHR)", _wellness)
    check("comparison with baseline", _baseline)
    check("calendar events", _events)
    check_garmin(api, month_ago, today_str)

    if write_mode:
        def _write():
            target = (today + timedelta(days=90)).isoformat()
            event = {
                "category": "WORKOUT",
                "start_date_local": f"{target}T00:00:00",
                "type": "Run",
                "name": "SELFTEST - delete me",
                "description": "- 10m Z1\n\n2x\n- 2m Z3\n- 2m Z1\n\n- 5m Z1",
                "target": "HR",
                # No workout_doc key on purpose. Sending one, even empty, makes
                # the server skip parsing the description. See README.
            }
            created = api.create_event(event)
            steps = len((created.get("workout_doc") or {}).get("steps") or [])
            api.delete_event(created["id"])
            if steps == 0:
                raise RuntimeError(
                    "workout created but the description was NOT parsed into "
                    "steps — it would not sync to your watch"
                )
            return f"created+deleted, {steps} steps parsed"

        check("create + delete planned workout", _write)
    else:
        results.append((SKIP, "create + delete planned workout", "re-run with --write"))

    print()
    for status, name, detail in results:
        print(f"{status:4}  {name:34}  {detail}")
    print()

    failed = sum(1 for s, _, _ in results if s == FAIL)
    skipped = sum(1 for s, _, _ in results if s == SKIP)
    api.close()
    warned = sum(1 for s, _, _ in results if s == WARN)
    passed = len(results) - failed - skipped - warned
    print(f"{passed} passed, {failed} failed" + (f", {warned} to check" if warned else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
