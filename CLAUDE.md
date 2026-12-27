# CLAUDE.md

Context for Claude Code working in this repository.

## What this is

An MCP server that exposes Garmin training data to MCP clients. It has two sources:

- **Intervals.icu REST API** (required). Syncs bidirectionally with Garmin Connect.
  Source for activities, streams, zones, wellness and CTL/ATL, and for all calendar
  writes: planned workouts that Intervals.icu pushes to the user's watch.
- **Garmin Personal API** (optional, needs `GARMIN_PERSONAL_API_KEY`). Garmin's
  official read-only API for individuals. Source for recovery data: stress, Body
  Battery, HRV and sleep stages. Its activity list only serves `check_connection`,
  which compares it with Intervals.icu to notice a broken sync.

Without a Garmin key the server must start and the Intervals.icu tools must work
unchanged.

## Architecture

```
garmin_mcp_bridge/
  client.py         Intervals.icu REST client. NO MCP dependency — keep it that way.
  garmin_client.py  Garmin Personal API client. Same rule.
  analysis.py       Calculations on the per-second streams of an activity.
  dashboard.py      Rows of the dashboard files. Column names are an interface.
  local_files.py    Atomic, owner-only writes; detects Git repositories.
  server.py         FastMCP tool definitions, stdio transport. Thin layer over the rest.
tests/              Offline unit tests on httpx.MockTransport.
selftest.py         End-to-end check against the live APIs.
scripts/            install.sh (macOS/Linux), install.ps1 (Windows),
                    probe_garmin.py (structure and range limits of Garmin's API),
                    archive_garmin.py (local copy of the raw recovery data,
                    weekly check of the activity sync)
```

The separation is deliberate: the clients must stay transport-agnostic so the
server can later be moved to HTTP/SSE (e.g. on a Raspberry Pi reacting to
webhooks) by replacing `server.py` alone. Do not import `mcp` anywhere else.

Both installers embed the same Python block that merges the server entry into the
client config. Change both; `tests/test_installers.py` runs each of them.

## Hard constraints

**Never send a `workout_doc` field when creating a calendar event.** Including
it — even as `{}` — makes Intervals.icu skip parsing the workout description
into structured steps. The workout then lands in the calendar unstructured and
never reaches the watch. This was established empirically against the live API;
the README documents the full test matrix. This is the single most important
behaviour in the codebase and it is counter-intuitive, so it is easy to
"helpfully" reintroduce. Do not.

**Keep the browser-like User-Agent** in `client.py`. Intervals.icu sits behind
Cloudflare, which challenges default Python library user agents and returns
sporadic 403s. `garmin_client.py` identifies itself honestly; keep that too.

**Never commit an API key.** `INTERVALS_API_KEY` and `GARMIN_PERSONAL_API_KEY`
come from the environment. There is no key in the repo and none should appear in
tests, fixtures or docs — use obviously fake placeholders. The same goes for real
health data: fixtures are synthetic.

**Never quote response bodies or HTTP exceptions in a `GarminError`.** `httpx`
puts an invalid header, and with it the key, into some exception messages.

**Missing is not 0.** Garmin omits or nulls what it did not measure. Leave such
fields out; a real 0 must survive. Filter with `is None`, never by truthiness.
The one gap that may be filled is a stress level, and only through
`with_zero_stress`, which proves the 0 from the day's total.

## Testing

Unit tests run offline against `httpx.MockTransport`, need no key and run in CI
together with the linter:

```bash
uv run ruff check .
uv run pytest
```

`docs/safeguards.md` lists which risk each check covers. Behaviour of the real APIs
is verified separately:

```bash
INTERVALS_API_KEY=your_key uv run selftest.py          # read paths
INTERVALS_API_KEY=your_key uv run selftest.py --write  # plus workout creation
```

The Garmin checks are skipped unless `GARMIN_PERSONAL_API_KEY` is set as well.

The `--write` run creates a workout 90 days out and deletes it again. It fails
deliberately if the description was not parsed into steps, which is the
regression guard for the `workout_doc` constraint above.

## Conventions

- **Language:** English for all code, comments, docs and commit messages. The
  maintainer is German; user-facing conversation may be German, the repo is not.
- **Commits:** Conventional Commits. `feat:`, `fix:`, `docs:`, `refactor:`,
  `chore:`. Body explains why, not what.
- **Style:** Comments explain reasoning that is not evident from the code —
  especially undocumented API behaviour. Do not narrate what the next line does.
- **Tool docstrings are the interface.** The model calling these tools sees only
  the docstring. Keep them precise about units, formats and side effects; the
  workout syntax reference in `create_planned_workout` is load-bearing.

## Context discipline

Tool responses go into a model's context window. The rules that follow:

- Streams are downsampled to ~200 points, with min/max/mean computed from the
  raw data first. A long activity is 10,000+ samples per stream. Anything that
  needs all of them belongs in `analysis.py`, not in the model's head.
- `export_dashboard_data` writes measurements to files and returns only counts,
  periods and totals.
- Activity payloads are filtered through `_ACTIVITY_FIELDS` in `server.py`.
  The raw API returns 200+ fields, mostly cycling power metrics. Add fields
  there when needed rather than returning everything. The Garmin tools use the
  `_RECOVERY_*` and `_SLEEP_*` allowlists in the same file.

## API notes: Intervals.icu

- Auth: HTTP Basic, username is the literal string `API_KEY`, password is the key.
- Athlete id `0` resolves to the key owner. No athlete id needs configuring.
- Rate limits: 5000/day, 2500 per rolling 15 min, 10/s per IP. The client waits
  out short 429 backoffs and raises on longer ones rather than hanging a call.
- Intervals.icu does not compute planned training load for HR-based runs, only
  for power-based workouts. Callers must pass `training_load` explicitly.

## API notes: Garmin Personal API

The OpenAPI spec is embedded in Garmin's Swagger page. It is not fully accurate, so
check field names and types with `scripts/probe_garmin.py`, which prints structure
without values.

- Auth: the key is exchanged for a 24 h access token. That response is the bare JWT
  as plain text, not JSON. There is no refresh token; exchange the key again.
- Keys last one year at most. Users have to create a new one by hand. Neither the API
  nor the token tells the date, so it comes from `GARMIN_PERSONAL_API_KEY_EXPIRES`.
- HRV in Intervals.icu can differ from Garmin's own value for single nights. In the one
  case examined, Garmin's nightly mean matched its single readings and the copy did not.
- Too long a range returns HTTP 400 without a reason. The limits are constants in
  `garmin_client.py`.
- Sleep summaries contain a row with `calendarDate: null` for a night without sleep.
- Sleep timestamps are epoch milliseconds, not the date-time strings the spec
  promises. `server.py` derives the UTC offset from the local minus the GMT value.
- Daily summaries include the daily stress and Body Battery figures, so the separate
  endpoints for those are not used.
- Garmin omits a stress level's duration when it is 0 minutes. The four levels plus
  activity and uncategorized add up to `totalDurationInMillis` exactly (180 of 180
  days checked in December 2026).
- The activity list filters by local start date. Its times are `YYYY-MM-DD HH:MM:SS`
  strings without an offset. Its `activityId` is the `external_id` in Intervals.icu if
  the activity came from Garmin directly (true for all checked in December 2026).
- Garmin mentions rate limits but publishes no numbers.

## Known gaps

Training Readiness and Garmin's acute (7-day) load are in neither API and therefore not
available. Do not add them through the unofficial `python-garminconnect` library: it
needs the full account credentials and breaks whenever Garmin changes something.

Garmin's load of a single activity does exist, as `activityTrainingLoad` in the activity
list. No tool returns it: CTL/ATL are built on `icu_training_load`, and the two loads are
calculated differently, so having both invites mixing them up.

There is no body composition tool. The Personal API has a weight endpoint, but its
fields and units could not be confirmed: the account used for probing has no scale
connected to Garmin. Weight comes from `get_wellness`. Run
`scripts/probe_garmin.py --only weight --hints` on an account with weigh-ins before
adding one.
