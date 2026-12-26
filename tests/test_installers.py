"""Tests for the config merge embedded in both installers.

The Python block is cut out of each script and run against a temporary config,
so neither the real client config nor PowerShell is needed.
"""

from __future__ import annotations

import json
import re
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

    def _run(config: dict, garmin_key: str = "") -> tuple[dict, str]:
        path.write_text(json.dumps(config), encoding="utf-8")
        env = {
            "CONFIG_PATH": str(path),
            "PYTHON_BIN": "/new/python",
            "API_KEY": "fake-intervals-key",
            "GARMIN_KEY": garmin_key,
        }
        done = subprocess.run(
            [sys.executable, "-"], input=_embedded_python(request.param),
            env=env, capture_output=True, text=True, check=True,
        )
        assert "fake-" not in done.stdout + done.stderr
        return json.loads(path.read_text(encoding="utf-8")), done.stdout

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


def test_wrapper_script_is_kept_and_gets_no_plaintext_keys(register):
    wrapper = {"command": "/home/me/wrapper.sh"}
    config, output = register({"mcpServers": {"garmin": wrapper}}, garmin_key="fake-garmin-new")
    assert config["mcpServers"]["garmin"] == wrapper
    assert "INTERVALS_API_KEY, GARMIN_PERSONAL_API_KEY" in output


def test_custom_command_with_env_block_gets_updated_keys(register):
    entry = {"command": "uv", "args": ["run", "server"], "env": {"A": "1"}}
    config, _ = register({"mcpServers": {"garmin": entry}})
    assert config["mcpServers"]["garmin"] == entry | {
        "env": {"A": "1", "INTERVALS_API_KEY": "fake-intervals-key"}
    }
