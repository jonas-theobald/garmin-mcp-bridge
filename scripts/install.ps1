#Requires -Version 5.1
<#
.SYNOPSIS
    Install garmin-mcp-bridge and register it with Claude Desktop on Windows.

.DESCRIPTION
    Checks for uv, builds the environment, verifies the Intervals.icu API key
    against the live API, and adds the server to claude_desktop_config.json.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1
#>

$ErrorActionPreference = 'Stop'

$RepoDir    = Split-Path -Parent $PSScriptRoot
$ConfigPath = Join-Path $env:APPDATA 'Claude\claude_desktop_config.json'
$ClientName = 'Claude Desktop'

function Write-Head($msg) { Write-Host $msg -ForegroundColor White }
function Write-Ok($msg)   { Write-Host "  ok    $msg" -ForegroundColor Green }
function Write-Warn($msg) { Write-Host "  warn  $msg" -ForegroundColor Yellow }
function Stop-Install($msg) { Write-Host "  error $msg" -ForegroundColor Red; exit 1 }

Write-Head 'garmin-mcp-bridge installer'
Write-Host ''

# --- 1. uv -------------------------------------------------------------------

Write-Head '1/6  Checking for uv'
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Warn 'uv not found'
    $reply = Read-Host '  Install uv now via the official installer? [y/N]'
    if ($reply -match '^[Yy]$') {
        Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
        $uvBin = Join-Path $env:USERPROFILE '.local\bin'
        if (Test-Path (Join-Path $uvBin 'uv.exe')) { $env:Path = "$uvBin;$env:Path" }
        if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
            Stop-Install 'uv installed but not on PATH. Open a new terminal and re-run.'
        }
    } else {
        Stop-Install 'uv is required. See https://docs.astral.sh/uv/getting-started/installation/'
    }
}
Write-Ok "uv $((uv --version) -split ' ' | Select-Object -Last 1)"

# --- 2. environment ----------------------------------------------------------

Write-Head '2/6  Building the environment'
Push-Location $RepoDir
try { uv sync --quiet } finally { Pop-Location }

$PythonBin = Join-Path $RepoDir '.venv\Scripts\python.exe'
if (-not (Test-Path $PythonBin)) { Stop-Install "Expected interpreter missing at $PythonBin" }
Write-Ok $PythonBin

# --- 3. API key --------------------------------------------------------------

Write-Head '3/6  Intervals.icu API key'
Write-Host "  Get it at https://intervals.icu/settings - bottom of the page, 'Developer Settings'."
$ApiKey = $env:INTERVALS_API_KEY
if (-not $ApiKey) {
    $secure = Read-Host '  Paste your API key' -AsSecureString
    $ApiKey = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
        [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure))
}
if (-not $ApiKey) { Stop-Install 'No API key given.' }

# --- 4. Garmin key (optional) ------------------------------------------------

Write-Head '4/6  Garmin Personal API key (optional)'
Write-Host '  Adds stress, Body Battery and sleep stages. Everything else works without it.'
Write-Host '  Create one at https://connect.garmin.com/app/settings/personalApiToken'
$GarminKey = $env:GARMIN_PERSONAL_API_KEY
if (-not $GarminKey) {
    $secure = Read-Host '  Paste your Garmin key, or press Enter to skip' -AsSecureString
    $GarminKey = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
        [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure))
}
if (-not $GarminKey) { Write-Ok 'skipped, a key registered earlier is kept' }

# --- 5. verify ---------------------------------------------------------------

Write-Head '5/6  Verifying against the live API'
$env:INTERVALS_API_KEY = $ApiKey
$env:GARMIN_PERSONAL_API_KEY = $GarminKey
& $PythonBin (Join-Path $RepoDir 'selftest.py')
if ($LASTEXITCODE -ne 0) {
    Write-Host ''
    Write-Warn 'Selftest reported failures.'
    Write-Warn 'If activities are missing, run the Garmin backfill: Intervals.icu >'
    Write-Warn "Settings > Connections > Garmin > 'Download old data'."
    $reply = Read-Host "  Register with $ClientName anyway? [y/N]"
    if ($reply -notmatch '^[Yy]$') { Stop-Install 'Aborted.' }
}

# --- 6. register -------------------------------------------------------------

Write-Head "6/6  Registering with $ClientName"
New-Item -ItemType Directory -Force -Path (Split-Path $ConfigPath) | Out-Null
if (-not (Test-Path $ConfigPath)) { '{}' | Set-Content -Path $ConfigPath -Encoding UTF8 }

$env:CONFIG_PATH = $ConfigPath
$env:PYTHON_BIN  = $PythonBin
$env:API_KEY     = $ApiKey
$env:GARMIN_KEY  = $GarminKey

# Patching is done in Python: ConvertTo-Json mangles nested structures on
# PowerShell 5.1 and would silently reshape unrelated settings.
$patch = @'
import json, os, shutil, sys

path = os.environ["CONFIG_PATH"]
try:
    with open(path, encoding="utf-8-sig") as fh:
        config = json.load(fh)
except json.JSONDecodeError as exc:
    sys.exit(f"  error {path} is not valid JSON ({exc}). Fix or remove it, then re-run.")

if not isinstance(config, dict):
    sys.exit(f"  error {path} does not contain a JSON object.")

# Merge instead of replace, so a re-run keeps settings made by hand and a
# Garmin key entered earlier. install.sh and install.ps1 share this block;
# tests/test_installers.py checks that both behave the same.
entry = config.setdefault("mcpServers", {}).setdefault("garmin", {})
keys = {"INTERVALS_API_KEY": os.environ["API_KEY"]}
if os.environ.get("GARMIN_KEY"):
    keys["GARMIN_PERSONAL_API_KEY"] = os.environ["GARMIN_KEY"]

args = ["-m", "garmin_mcp_bridge.server"]
custom_launcher = bool(entry) and entry.get("args") != args
launcher = " ".join(str(part) for part in [entry.get("command"), *(entry.get("args") or [])])
if custom_launcher and "garmin_mcp_bridge" not in launcher.replace("-", "_"):
    # Any other program can be registered under this name, and it would be
    # started with the keys. Better to stop than to guess.
    sys.exit(
        f"  error 'garmin' in {path} does not visibly start this server.\n"
        "        Nothing was changed there. If it is your own wrapper for this server, it\n"
        f"        keeps working and has to provide: {', '.join(keys)}\n"
        "        Otherwise rename that entry and run this installer again."
    )

if not custom_launcher:
    entry["command"] = os.environ["PYTHON_BIN"]
    entry["args"] = args
if custom_launcher and "INTERVALS_API_KEY" not in (entry.get("env") or {}):
    # The keys come from somewhere else, such as a .env file. Writing them here
    # in plain text would defeat its purpose.
    print("  warn  custom launch command kept, no keys written. It has to provide:")
    print(f"        {', '.join(keys)}")
else:
    entry["env"] = {**(entry.get("env") or {}), **keys}

# Encoded before the file is opened, so a failure cannot leave half a config.
data = json.dumps(config, indent=2, ensure_ascii=False).encode("utf-8")
# Both files hold keys in plain text. The copy inherits the permissions.
os.chmod(path, 0o600)
backup = path + ".bak"
shutil.copy(path, backup)
with open(path, "wb") as fh:
    fh.write(data)

print(f"  ok    servers now configured: {', '.join(config['mcpServers'])}")
print(f"  ok    backup written to {backup}")
'@

$patch | & $PythonBin -
if ($LASTEXITCODE -ne 0) { Stop-Install 'Could not update the config file.' }

Write-Host ''
Write-Head 'Done.'
Write-Host "  Quit $ClientName completely (right-click the tray icon > Quit) and start it again."
Write-Host '  Then ask it: "Call check_connection."'
Write-Host ''
Write-Host '  API keys in this file are stored in plain text:'
Write-Host "    $ConfigPath"
Write-Host "  See the README section 'Keeping the key out of the config' for an alternative."
