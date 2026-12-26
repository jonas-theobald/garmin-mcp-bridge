"""Tests for the config merge embedded in both installers.

The Python block is cut out of each script and run against a temporary config,
so neither the real client config nor PowerShell is needed.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).parent.parent / "scripts"
ARGS = ["-m", "garmin_mcp_bridge.server"]


def _embedded_python(script: str) -> str:
    text = (SCRIPTS / script).read_text(encoding="utf-8")
    pattern = r"<<'PY'\n(.*?)\nPY\n" if script.endswith(".sh") else r"@'\n(.*?)\n'@"
    return re.search(pattern, text, re.DOTALL).group(1)


@pytest.fixture(params=["install.sh", "install.ps1"])
def register(request, tmp_path):
    path = tmp_path / "config.json"

    def _run(
        config: dict, garmin_key: str = "", succeeds: bool = True, mode: int = 0o600
    ) -> tuple[dict, str]:
        path.write_text(json.dumps(config), encoding="utf-8")
        path.chmod(mode)
        # Python does not start on Windows without the system's own variables.
        env = os.environ | {
            "CONFIG_PATH": str(path),
            "PYTHON_BIN": "/new/python",
            "API_KEY": "fake-intervals-key",
            "GARMIN_KEY": garmin_key,
        }
        done = subprocess.run(
            [sys.executable, "-"], input=_embedded_python(request.param),
            env=env, capture_output=True, text=True,
        )
        output = done.stdout + done.stderr
        assert (done.returncode == 0) is succeeds, output
        assert "fake-" not in output
        return json.loads(path.read_text(encoding="utf-8")), output

    _run.path = path
    _run.backup = tmp_path / "config.json.bak"
    return _run


def test_fresh_install_without_garmin_key(register):
    config, _ = register({})
    assert config["mcpServers"]["garmin"] == {
        "command": "/new/python",
        "args": ARGS,
        "env": {"INTERVALS_API_KEY": "fake-intervals-key"},
    }


def test_rerun_keeps_existing_env_and_custom_settings(register):
    before = {
        "theme": "dark",
        "mcpServers": {
            "other": {"command": "x"},
            "garmin": {
                "command": "/old/python",
                "args": ARGS,
                "env": {
                    "INTERVALS_API_KEY": "fake-old",
                    "GARMIN_PERSONAL_API_KEY": "fake-garmin-old",
                    "HTTPS_PROXY": "http://proxy",
                },
                "timeout": 60,
            },
        },
    }
    config, _ = register(before)

    assert config["theme"] == "dark"
    assert config["mcpServers"]["other"] == {"command": "x"}
    assert config["mcpServers"]["garmin"] == {
        "command": "/new/python",
        "args": ARGS,
        "env": {
            "INTERVALS_API_KEY": "fake-intervals-key",
            "GARMIN_PERSONAL_API_KEY": "fake-garmin-old",
            "HTTPS_PROXY": "http://proxy",
        },
        "timeout": 60,
    }


def test_new_garmin_key_replaces_the_old_one(register):
    entry = {"command": "/p", "args": ARGS, "env": {"GARMIN_PERSONAL_API_KEY": "fake-garmin-old"}}
    config, _ = register({"mcpServers": {"garmin": entry}}, garmin_key="fake-garmin-new")
    env = config["mcpServers"]["garmin"]["env"]
    assert env["GARMIN_PERSONAL_API_KEY"] == "fake-garmin-new"


MODULE_ARGS = ["run", "--env-file", ".env", "python", *ARGS]


@pytest.mark.parametrize("env", [{}, {"env": {"LANG": "de"}}], ids=["no env", "unrelated env"])
def test_own_launcher_without_keys_gets_no_plaintext_keys(register, env):
    entry = {"command": "uv", "args": MODULE_ARGS} | env
    config, output = register({"mcpServers": {"garmin": entry}}, garmin_key="fake-garmin-new")
    assert config["mcpServers"]["garmin"] == entry
    assert "INTERVALS_API_KEY, GARMIN_PERSONAL_API_KEY" in output


def test_own_launcher_with_keys_gets_updated_keys(register):
    env = {"A": "1", "INTERVALS_API_KEY": "fake-old"}
    entry = {"command": "uv", "args": MODULE_ARGS, "env": env}
    config, _ = register({"mcpServers": {"garmin": entry}})
    assert config["mcpServers"]["garmin"] == entry | {
        "env": {"A": "1", "INTERVALS_API_KEY": "fake-intervals-key"}
    }


@pytest.mark.parametrize(
    "entry",
    [
        {"command": "uvx", "args": ["some-other-garmin-server"], "env": {"GARMIN_EMAIL": "x"}},
        {"command": "uvx", "args": ["some-other-server"], "env": {"INTERVALS_API_KEY": "x"}},
        {"command": "/home/me/wrapper.sh"},
        {"url": "https://example.com/mcp"},
    ],
    ids=["foreign server", "foreign server for Intervals.icu", "unknown wrapper", "remote server"],
)
def test_keys_never_go_to_an_entry_that_may_be_another_program(register, entry):
    before = {"mcpServers": {"garmin": entry}}
    config, output = register(before, garmin_key="fake-garmin-new", succeeds=False)
    assert config == before
    assert not register.backup.exists()
    assert "INTERVALS_API_KEY, GARMIN_PERSONAL_API_KEY" in output
    assert "rename" in output


@pytest.mark.skipif(os.name == "nt", reason="Windows has no POSIX permissions")
def test_files_with_keys_are_readable_by_the_owner_only(register):
    register({}, mode=0o644)
    assert stat.S_IMODE(register.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(register.backup.stat().st_mode) == 0o600


def test_config_survives_a_value_that_cannot_be_written(register):
    # Valid JSON, but the lone surrogate has no UTF-8 encoding.
    before = {"mcpServers": {}, "title": "\ud800"}
    config, _ = register(before, succeeds=False)
    assert config == before
