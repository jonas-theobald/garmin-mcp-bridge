"""Rules from CLAUDE.md that hold for the repository as a whole."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from garmin_mcp_bridge import __version__

ROOT = Path(__file__).parent.parent


def _tracked_files() -> list[Path]:
    # Untracked but not ignored files count too: they are the next commit.
    listed = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    )
    return [ROOT / name for name in listed.stdout.splitlines() if (ROOT / name).is_file()]


# A Garmin key has about 130 characters and its access token is a JWT. Neither
# has a prefix GitHub's push protection would recognise.
SECRET_PATTERNS = {
    "a JWT": re.compile(r"\beyJ[\w-]{15,}\.[\w-]{15,}\."),
    "a long token": re.compile(r"(?<![\w/+-])(?=[\w+-]*\d)(?=[\w+-]*[A-Za-z])[\w+-]{80,}"),
    "an assigned key": re.compile(
        r"(?:INTERVALS_API_KEY|GARMIN_PERSONAL_API_KEY)[\"']?\s*[=:]\s*[\"']?"
        r"(?!your_|test-|fake-)[A-Za-z0-9_-]{16,}"
    ),
}


def _secrets_in(text: str) -> list[str]:
    return [name for name, pattern in SECRET_PATTERNS.items() if pattern.search(text)]


def test_no_secrets_in_the_repository():
    findings = {
        str(path.relative_to(ROOT)): found
        for path in _tracked_files()
        # The lock file is all hashes.
        if path.name != "uv.lock"
        and (found := _secrets_in(path.read_text(encoding="utf-8", errors="ignore")))
    }
    assert findings == {}


@pytest.mark.parametrize(
    "sample",
    ["ey" + "J" + "a1" * 10 + "." + "b2" * 10 + ".c", "x9" * 65,
     "INTERVALS_API" + "_KEY=" + "a1b2" * 5],
    ids=["jwt", "garmin key", "assignment"],
)
def test_the_secret_scan_finds_what_it_should(sample):
    assert _secrets_in(f"prefix {sample} suffix")


@pytest.mark.parametrize("module", ["client", "garmin_client"])
def test_clients_do_not_need_mcp(module):
    code = f"import sys; sys.modules['mcp'] = None; import garmin_mcp_bridge.{module}"
    subprocess.run([sys.executable, "-c", code], check=True)


def test_version_is_the_same_everywhere():
    for name in ("pyproject.toml", "uv.lock"):
        text = (ROOT / name).read_text(encoding="utf-8")
        found = re.search(r'name = "garmin-mcp-bridge"\nversion = "([^"]+)"', text)
        assert found and found.group(1) == __version__, name


def test_powershell_installer_is_ascii():
    # Windows PowerShell 5.1 reads a file without a BOM in the local code page.
    assert (ROOT / "scripts" / "install.ps1").read_bytes().isascii()
