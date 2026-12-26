"""scripts/probe_garmin.py promises output that is safe to share. Hold it to that."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import httpx
import pytest
from conftest import FAKE_GARMIN_KEY, FakeGarmin

SCRIPT = Path(__file__).parent.parent / "scripts" / "probe_garmin.py"


@pytest.fixture
def probe(monkeypatch):
    spec = importlib.util.spec_from_file_location("probe_garmin", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "probe_garmin", module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "PAUSE_SECONDS", 0)
    monkeypatch.setenv("GARMIN_PERSONAL_API_KEY", FAKE_GARMIN_KEY)
    return module


def _day(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=[
        {"calendarDate": "1999-09-09", "note": "secret-note", "level": 98765, "ratio": 0.98765,
         "nested": {"1999-09-08": 98765, "flag": None}},
    ])


def _leaky_exception(request: httpx.Request) -> httpx.Response:
    raise httpx.LocalProtocolError(request.headers["Authorization"])


@pytest.mark.parametrize(
    "data",
    [_day, _leaky_exception, lambda r: httpx.Response(500, text=r.headers["Authorization"])],
    ids=["values", "exception", "echo"],
)
def test_output_never_contains_values_key_or_token(probe, capsys, data):
    fake = FakeGarmin(data)
    probe.main(["--hints"], httpx.MockTransport(fake))

    out, err = capsys.readouterr()
    assert "token exchange" in out
    for secret in ("98765", "1999", "secret", FAKE_GARMIN_KEY, *fake.tokens[0].split(".")):
        assert secret not in out + err


def test_structure_is_reported(probe, capsys):
    probe.main(["--only", "stress"], httpx.MockTransport(FakeGarmin(_day)))
    out = capsys.readouterr().out
    assert "$[].level: int, present in 1 of 1" in out
    assert "$[].calendarDate: string(date)" in out
    assert "$[].nested.<non-identifier key>: int" in out
