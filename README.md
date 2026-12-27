# garmin-mcp-bridge

Bring your Garmin training data into Claude — and push structured workouts back to your watch.

It combines two documented APIs:

- **[Intervals.icu](https://intervals.icu)** (required) syncs with Garmin Connect in both directions. It supplies activities, streams, zones and CTL/ATL, and it is the only way to write workouts.
- **[Garmin's Personal API](https://developer.garmin.com/gc-developer-program/personal/personal-api)** (optional) has been open to individuals since October 2026. It is read-only and supplies what Intervals.icu does not provide out of the box: stress score, Body Battery and sleep stages.

```
                     ┌──► Intervals.icu ──────────┐
Garmin    Garmin     │                            ├──► this MCP server ──► Claude
watch ──► Connect ───┤                            │                          │
             ▲       └──► Personal API (optional)─┘                          │
             │                                                               │
             └─── Intervals.icu ◄─────────── planned workouts ◄──────────────┘
```

The server is free, runs locally and stores nothing, unless you ask it to [export files for a dashboard](#exporting-data-for-a-dashboard). Your data stays with Garmin and Intervals.icu, which keeps its own copy of what you sync, and whatever a tool returns goes to your MCP client. Intervals.icu is free to use (donation-supported).

## What you get

Fourteen tools your MCP client can call. Eleven use Intervals.icu:

| Tool | What it does |
|---|---|
| `check_connection` | Verify the API keys, report rate limit headroom. With a Garmin key, also name activities that did not reach Intervals.icu and nights whose HRV differs, and warn before the key expires |
| `get_athlete_profile` | Thresholds, HR/pace/power zones, FTP, weight |
| `list_activities` | Activities in a date range, with totals for time, distance, elevation and load |
| `get_activity` | One session in detail, including detected intervals |
| `get_activity_streams` | Time series (HR, altitude, pace, gradient, cadence), downsampled |
| `analyze_activity` | Evaluation of one session on every recorded sample: ascent and descent or two halves, uphill against downhill, HR drift, pauses, kilometre splits |
| `get_wellness` | HRV, resting HR, sleep, weight, CTL/ATL, plus computed baselines |
| `compare_to_baseline` | HRV, resting HR and sleep of the last 7 days against your own normal range from the 60 days before |
| `list_planned_workouts` | Calendar: planned sessions, notes, races |
| `create_planned_workout` | Create a structured workout → syncs to your watch |
| `delete_planned_workout` | Remove a calendar entry |

Two more use Garmin's Personal API and need the optional Garmin key:

| Tool | What it does |
|---|---|
| `get_recovery` | Per day: stress, Body Battery, HRV, resting HR, sleep duration and score, plus means |
| `get_sleep_detail` | One night: sleep stages, score and timing |

One writes files and uses both sources:

| Tool | What it does |
|---|---|
| `export_dashboard_data` | Write recovery, activities, monthly means and the week's plan as JSON files [for a dashboard](#exporting-data-for-a-dashboard) |

Then ask things like *"compare my last four weeks of load to the block before"*, *"was my easy pace drifting?"*, or *"build tomorrow's threshold session and put it on my watch"*.

## Requirements

- An MCP client. Claude Desktop is the reference; anything speaking MCP works.
- A Garmin Connect account with activities in it.
- An Intervals.icu account (free).
- Optional: a Garmin Personal API key for the recovery tools.
- Python 3.10+. The installer sets this up via [uv](https://docs.astral.sh/uv/) if you do not have it.

## Setup

### 1. Create an Intervals.icu account

Sign up at [intervals.icu/signup](https://intervals.icu/signup). You can log in with Strava, Google, or email.

### 2. Connect Garmin

In **Settings → Connections**, find the Garmin Connect card and authorise it. Make sure these are ticked:

- **Download activities**
- **Download wellness data** — HRV, sleep, resting HR
- **Upload planned workouts** — required if you want workouts to reach your watch

### 3. Run the backfill

This is the step people miss. Garmin only pushes *new* activities from the moment you connect. Your history does not arrive on its own.

On the same Garmin card, click **Download old data** — once under *Download activities* and again under *Download wellness data*. They are separate. Pick a start date far enough back to cover the training you care about.

Give it a few minutes. If nothing arrives after an hour, the connection itself is the problem: disconnect on *both* sides — in Intervals.icu and in Garmin Connect under Account Settings → Connected Apps — then reconnect.

### 4. Get your API key

**Settings → Developer Settings** (bottom of the page) → generate a key.

This key grants full access to your Intervals.icu data. Treat it like a password.

### 5. Optional: create a Garmin Personal API key

Skip this if you do not need stress, Body Battery or sleep stages. Everything else works without it, and you can add the key later by running the installer again.

1. Log in to Garmin Connect in a browser and open [the Personal API Key page](https://connect.garmin.com/app/settings/personalApiToken).
2. Select **Create Key**, accept the terms and choose an expiration period. The longest is one year.
3. Copy the key right away. Garmin shows it only once.

**The key expires**, after one year at the latest, and cannot be extended. Garmin sends an email about a week before. Create a new key then and run the installer again, or replace `GARMIN_PERSONAL_API_KEY` in your client config. Until you do, only the recovery tools fail.

The API does not tell when a key expires. Write the date down next to the key, and `check_connection` and the [weekly archive job](#keeping-your-own-copy) warn you 14 days ahead:

```
GARMIN_PERSONAL_API_KEY_EXPIRES=2027-01-31
```

The key gives read access to your health data, so treat it like a password too. Garmin's terms limit the API to personal, non-commercial use.

### 6. Install

```bash
git clone https://github.com/jonas-theobald/garmin-mcp-bridge.git
cd garmin-mcp-bridge
```

**macOS / Linux**

```bash
./scripts/install.sh
```

**Windows**

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1
```

The installer checks for uv, builds the environment, asks for your Intervals.icu key and optionally the Garmin key, runs the selftest against the live APIs, and registers the server with Claude Desktop — backing up your existing config first.

Running it again is safe: it updates the keys you enter and keeps your other settings for this server.

### 7. Restart your client

Quit Claude Desktop **completely** (Cmd+Q on macOS, tray icon → Quit on Windows) and start it again. It only reads the MCP config at startup.

Then ask: *"Call check_connection."*

## Manual install

If you would rather not run a script:

```bash
uv sync
INTERVALS_API_KEY=your_key uv run selftest.py
```

**Setting the key locally without typing it inline every time:** copy `.env.example` to `.env` and fill in your key — `.env` is gitignored, so it never gets committed. `uv run` picks it up with `--env-file`:

```bash
cp .env.example .env
# edit .env, set INTERVALS_API_KEY and optionally GARMIN_PERSONAL_API_KEY
uv run --env-file .env selftest.py
```

This keeps the key out of your shell history and out of the client config below — useful for local testing. It is separate from the client config's `env` block, which the MCP client needs regardless (see [Keeping the key out of the config](#keeping-the-key-out-of-the-config) for avoiding plaintext there too).

Then add this to your client's config file:

| OS | Path |
|---|---|
| macOS | `~/Library/Application Support/Claude/claude_desktop_config.json` |
| Windows | `%APPDATA%\Claude\claude_desktop_config.json` |
| Linux | `~/.config/Claude/claude_desktop_config.json` |

```json
{
  "mcpServers": {
    "garmin": {
      "command": "/absolute/path/to/garmin-mcp-bridge/.venv/bin/python",
      "args": ["-m", "garmin_mcp_bridge.server"],
      "env": {
        "INTERVALS_API_KEY": "your_key",
        "GARMIN_PERSONAL_API_KEY": "your_garmin_key"
      }
    }
  }
}
```

Leave out the `GARMIN_PERSONAL_API_KEY` line if you do not use the recovery tools.

Use an absolute path to the interpreter inside `.venv`, not `uv run`. The client starts the server without your shell environment, so `uv` will not be on its PATH. On Windows the interpreter is at `.venv\Scripts\python.exe`.

If the file already has other settings, merge this in rather than replacing it — and mind the commas. Invalid JSON is ignored silently, which looks exactly like the server failing to start.

## Verifying it works

The selftest exercises every read path plus, with `--write`, the workout creation path:

```bash
INTERVALS_API_KEY=your_key uv run selftest.py --write
```

```
PASS  auth + athlete profile              athlete i123456 (Your Name)
PASS  sport settings / zones              LTHR=165 maxHR=185 zones=7
PASS  list activities (30d)               12 activities, newest: Run 2026-01-15T07:30:00
PASS  activity detail + intervals         Easy run — 5 intervals
PASS  activity streams                    streams: {'heartrate': 3600, 'altitude': 3600}
PASS  activity analysis                   3600 samples, 10 kilometre splits
PASS  wellness (HRV/sleep/RHR)            31 days, 30 with HRV
PASS  comparison with baseline            4 of 4 metrics have enough data
PASS  calendar events                     0 planned events in next 30d
SKIP  garmin personal api                 optional, GARMIN_PERSONAL_API_KEY not set
PASS  create + delete planned workout     created+deleted, 3 steps parsed
```

With a Garmin key set, the `SKIP` line is replaced by checks for daily summaries, HRV and sleep. They report counts, not health values.

To check the config and server as your client will actually launch them:

```bash
python3 - <<'EOF'
import json, os, subprocess
path = os.path.expanduser("~/Library/Application Support/Claude/claude_desktop_config.json")
srv = json.load(open(path))["mcpServers"]["garmin"]
msgs = [
    {"jsonrpc":"2.0","id":1,"method":"initialize","params":{
        "protocolVersion":"2024-11-05","capabilities":{},
        "clientInfo":{"name":"verify","version":"1"}}},
    {"jsonrpc":"2.0","method":"notifications/initialized"},
    {"jsonrpc":"2.0","id":2,"method":"tools/list"},
]
proc = subprocess.run([srv["command"], *srv["args"]],
                      input="".join(json.dumps(m)+"\n" for m in msgs),
                      capture_output=True, text=True,
                      env={**os.environ, **srv.get("env", {})}, timeout=30)
for line in proc.stdout.splitlines():
    try: msg = json.loads(line)
    except ValueError: continue
    if msg.get("id") == 2:
        print("OK —", len(msg["result"]["tools"]), "tools")
        break
else:
    print("FAILED\n", proc.stdout[:500], "\n", proc.stderr[:1000])
EOF
```

## Writing workouts

`create_planned_workout` takes a description in Intervals.icu's native workout syntax:

```
- 15m Z2 Warmup

3x
- 8m Z4
- 3m Z1

- 10m Z1 Cooldown
```

One step per line, prefixed `- `. A bare `Nx` line starts a repeat block covering the steps up to the next blank line. Durations use `s`, `m`, `h`. Targets can be zones (`Z2`), percentages of threshold (`75-82%`), absolute heart rates (`150-160bpm`), or paces (`5:30/km`).

Set `target` to `HR`, `PACE` or `POWER`. For trail and hiking, use `HR` — pace means nothing on a 25% gradient.

### The workout_doc trap

**Never include a `workout_doc` field in the payload.**

A planned workout only syncs to your watch if Intervals.icu parsed the description into structured steps. What triggers that parsing is undocumented, and the intuitive guess is wrong: sending `workout_doc: {}` to *request* parsing actually **suppresses** it. The server reads the presence of the field as "steps already supplied" and skips the parser. The workout lands in the calendar unstructured and never reaches the watch.

Measured against the live API — every case below sent `workout_doc: {}` except the last:

| Payload | Result |
|---|---|
| single endpoint / Run / zones / HR | not parsed |
| bulk endpoint / Run / zones / HR | not parsed |
| single / Run / % of LTHR / HR | not parsed |
| single / Run / absolute bpm / HR | not parsed |
| single / Run / pace / PACE | not parsed |
| single / Ride / % of FTP / POWER | not parsed |
| **single / Run / zones / HR, no `workout_doc`** | **parsed — 3 steps, 1380s** |

With the field omitted, parsing works across both endpoints, both sports tested, and zone, percentage, bpm and pace syntax alike.

This server omits it and reports back after every write:

- `parsed_steps` — how many steps the server recognised
- `garmin_sync_likely` — `false` when nothing parsed

If you get `false`, open the workout in the Intervals.icu web app and save it — that forces parsing — then check your description syntax.

## Troubleshooting

**Tools do not appear in the client.** The config is only read at startup; quit fully and relaunch. Then check the file is valid JSON (`python3 -m json.tool <path>`) and that the `command` path exists. Invalid JSON is ignored without an error message.

**401 Unauthorized.** The key was regenerated or copied incompletely. Get a fresh one from Developer Settings.

**Recovery tools fail, everything else works.** Ask for `check_connection` and look at `garmin_personal_api`. `configured: false` means the server sees no `GARMIN_PERSONAL_API_KEY`. A rejected key is usually expired or was copied incompletely; [create a new one](#5-optional-create-a-garmin-personal-api-key).

**Zero activities.** The backfill has not run — see step 3. Wellness and activities backfill separately.

**Recent activities are missing.** The activity sync can stop while wellness data keeps arriving. Nothing fails then, but totals and CTL/ATL are too low. With a Garmin key, `check_connection` compares the last 30 days of both sources and names what is missing under `activity_sync`, so ask for it at the start of a coaching session. For a longer period ask for more days, for example 90. The [weekly archive job](#keeping-your-own-copy) checks the same on its own. To fill the gap, use **Download old data**. If new activities do not arrive either, disconnect on both sides and reconnect. [Step 3](#3-run-the-backfill) describes both.

**HRV differs between two tools.** `get_recovery` returns Garmin's value, `get_wellness` the copy in Intervals.icu, which can be wrong for single nights. `check_connection` lists nights that differ by more than 5 ms under `hrv_comparison`. Garmin's value is the original; you can correct the copy in the Intervals.icu calendar.

**Sporadic 403s.** Intervals.icu sits behind Cloudflare, which challenges default library user agents. The client sends a browser-like `User-Agent` for this reason; do not remove it.

**429 Rate limited.** 5000 requests per day, 2500 per rolling 15 minutes, 10 per second per IP. Effectively unreachable in personal use. The client waits out short backoffs and surfaces longer ones as errors rather than hanging.

**Planned load is empty for runs.** Intervals.icu computes planned training load for power-based workouts but not for HR-based runs. Pass `training_load` explicitly if you want future CTL projections to be meaningful.

## Keeping the key out of the config

The installer writes your API key in plain text into the client config. That is normal for MCP servers, but if you would rather not, use one of the ways below. Afterwards delete `claude_desktop_config.json.bak` next to the config: the installer keeps the previous version there, including the keys in it.

**`.env` file** (all platforms) — one place for the client, the selftest and the scripts. Still plain text, but ignored by Git and separate from the config. Create it as shown under [Manual install](#manual-install), run `chmod 600 .env`, and let uv load it:

```json
"garmin": {
  "command": "/absolute/path/to/uv",
  "args": [
    "run", "--no-sync",
    "--project", "/absolute/path/to/garmin-mcp-bridge",
    "--env-file", "/absolute/path/to/garmin-mcp-bridge/.env",
    "python", "-m", "garmin_mcp_bridge.server"
  ]
}
```

`which uv` prints the first path. Running the installer again leaves such an entry alone. In general it only touches an entry that visibly starts this server, and stops if something else is registered as `garmin`.

**macOS** — store it in the Keychain:

```bash
read -rs KEY    # paste the key and press Enter, nothing is shown
security add-generic-password -U -a "$USER" -s intervals-icu -w "$KEY"; unset KEY
```

This keeps the key out of your shell history. Do not let `security` ask for it by leaving out the value: that cuts it off after 128 characters. For the optional Garmin key, do the same with `-s garmin-personal-api`.

Then point `command` at a wrapper script (`chmod +x` it) and drop the `env` block:

```bash
#!/bin/bash
export INTERVALS_API_KEY=$(security find-generic-password -a "$USER" -s intervals-icu -w)
export GARMIN_PERSONAL_API_KEY=$(security find-generic-password -a "$USER" -s garmin-personal-api -w)
exec /absolute/path/to/.venv/bin/python -m garmin_mcp_bridge.server
```

**Windows** — the same pattern works with a `.cmd` wrapper reading from Credential Manager via `cmdkey`.

## Exporting data for a dashboard

A dashboard needs more numbers than a language model should copy by hand: it takes long and typing errors go unnoticed. `export_dashboard_data` writes them to disk instead and returns only what is needed to check them: rows, period, totals and gaps per file.

Tell the server where to write, in the `env` block of the client config or in `.env`, and restart the client:

```
DASHBOARD_EXPORT_DIR=/absolute/path/to/dashboard-data
```

| File | Content |
|---|---|
| `erholung.json` | Last 28 days: HRV, resting HR, sleep, Body Battery, stress, CTL and ATL |
| `monate.json` | Means per month, at most 12 |
| `einheiten.json` | Activities since a given date |
| `plan.json` | Planned sessions and races of the next 7 days |
| `analyse.json`, `verlauf.json` | On request: key figures and a curve of ~200 points for selected sessions |

Each file is `{"rows": [...]}`. The column names are German because the dashboard this was built for is; they are listed in `dashboard.py`. What was not measured is `null`. If a source fails, its files keep their previous content and the tool says so.

The files hold **health data in plain text**. Only your user account can read them, they never contain GPS positions, and the tool refuses to write into a Git repository. If you publish a dashboard, Garmin's [brand guidelines](https://developer.garmin.com/brand-guidelines/overview/) ask you to name the device as the source, for example "Garmin Forerunner 265".

## Keeping your own copy

Garmin may be the only place that holds your stress and Body Battery history, and access ends when the API key expires. `scripts/archive_garmin.py` keeps a copy of the data behind `get_recovery`, one JSON file per day with everything Garmin sends:

```bash
uv run --env-file .env scripts/archive_garmin.py
```

The first run goes back one year (`--since YYYY-MM-DD` for more), later runs only fetch what is new. Files go to `~/GarminArchive`; choose another folder with `--dir`. They contain **health data in plain text**, so the script refuses to write into a Git repository. Include the folder in your backups.

**Weekly on macOS:** the job takes the key from `.env` or from the Keychain, [both described above](#keeping-the-key-out-of-the-config). Set up one of them, then:

```bash
JOB=~/Library/LaunchAgents/garmin-mcp-bridge.archive.plist
uv run scripts/archive_garmin.py --print-schedule > "$JOB"
launchctl bootstrap gui/$(id -u) "$JOB"
launchctl kickstart gui/$(id -u)/garmin-mcp-bridge.archive   # first run now
cat ~/GarminArchive/archive.log
```

It runs on Mondays at 9 and shows a notification if something fails, or if the key expires within 14 days and `.env` contains the date. If `.env` also contains `INTERVALS_API_KEY`, the job checks the activity sync as well and notifies you about activities of the last 30 days that did not reach Intervals.icu. To remove the job: `launchctl bootout gui/$(id -u)/garmin-mcp-bridge.archive` and delete the file.

For your complete history including activity files, request an export from [Garmin's data management page](https://www.garmin.com/account/datamanagement/).

## Design notes

**Streams are downsampled.** A three hour trail run is over 10,000 samples per stream. The tool returns min, max and mean computed from the raw data, plus a series block-averaged to roughly 200 points. The shape is what informs coaching; every individual sample just burns context. Questions that need every sample, such as the mean heart rate of the descent, are answered in code by `analyze_activity`.

**Fields are filtered.** A raw activity payload carries 200+ fields, most of them cycling power metrics. The tools return a curated subset. If you need something that is missing, add it to `_ACTIVITY_FIELDS` in `server.py`.

**Baselines are calculated, not estimated.** `compare_to_baseline` does the arithmetic in code, because language models are unreliable at averaging long lists. The normal range is the mean of the 60 previous days plus and minus one standard deviation of the daily values. It returns a direction per metric and no combined readiness score, which would suggest a precision that is not there.

**Missing is not zero.** Garmin leaves out what it did not measure. The recovery tools do the same and never fill a gap with 0, which would distort every average. The one exception is a stress level with 0 minutes, which Garmin also leaves out: it is returned as 0 if the day's other durations add up exactly to its total.

**Long ranges are split.** Garmin limits the days per request and answers longer ranges with an unexplained HTTP 400. `garmin_client.py` splits them, using limits measured with `scripts/probe_garmin.py`. That script prints field names, types and counts instead of values, so its output can be shared in an issue after a quick look.

**Transport is separate from logic.** Only `server.py` depends on MCP. Moving this to an HTTP/SSE server — say, on a Raspberry Pi so a webhook can react to every upload — means replacing `server.py` only.

**Why not run it on a Pi today?** A stdio server is launched as a subprocess by the client, so it must live on the same machine. Remote hosting means HTTP transport, an auth layer, and TLS, for no benefit while the client only runs on your desktop anyway.

## Sources

The undocumented behaviour above was established empirically against the live API. The documented parts:

- [API access to Intervals.icu](https://forum.intervals.icu/t/api-access-to-intervals-icu/609) — auth, rate limits, the Cloudflare note
- [Uploading planned workouts](https://forum.intervals.icu/t/uploading-planned-workouts-to-intervals-icu/63624) — event payloads
- [API Integration Cookbook](https://forum.intervals.icu/t/intervals-icu-api-integration-cookbook/80090) — wellness, activities, webhooks
- [API reference](https://intervals.icu/api-docs.html)
- [Garmin Personal API](https://developer.garmin.com/gc-developer-program/personal/personal-api), its [endpoint reference](https://developer.garmin.com/gc-developer-program/personal/swagger-docs/) and [Garmin's Python client](https://github.com/garmin/connect-personal-api-python)

## License

MIT. See [LICENSE](LICENSE).

Not affiliated with Garmin or Intervals.icu.
