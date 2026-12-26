"""Tests for IntervalsClient auth, headers and error handling.

No network access — every request is served by httpx.MockTransport.
"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest

from garmin_mcp_bridge import client as client_module
from garmin_mcp_bridge.client import USER_AGENT, IntervalsClient, IntervalsError


def test_uses_basic_auth_with_literal_username_api_key(mock_intervals_client):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers["Authorization"]
        return httpx.Response(200, json={"id": "i1"})

    client = mock_intervals_client(handler)
    client.get_athlete()

    scheme, _, encoded = captured["auth"].partition(" ")
    assert scheme == "Basic"
    username, _, password = base64.b64decode(encoded).decode().partition(":")
    assert username == "API_KEY"
    assert password == "test-placeholder-key"


def test_sends_browser_like_user_agent(mock_intervals_client):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["user_agent"] = request.headers["User-Agent"]
        return httpx.Response(200, json={"id": "i1"})

    client = mock_intervals_client(handler)
    client.get_athlete()

    assert captured["user_agent"] == USER_AGENT
    assert "Mozilla" in captured["user_agent"]


@pytest.mark.parametrize("status", [401, 403])
def test_auth_errors_raise_intervals_error_mentioning_key(mock_intervals_client, status):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"message": "nope"})

    client = mock_intervals_client(handler)

    with pytest.raises(IntervalsError, match="(?i)key"):
        client.get_athlete()


def test_long_retry_after_raises_instead_of_blocking(mock_intervals_client):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "120"})

    client = mock_intervals_client(handler)

    with pytest.raises(IntervalsError, match="Rate limited"):
        client.get_athlete()


@pytest.mark.parametrize(
    ("argument", "variable", "expected"),
    [
        (None, None, "0"),
        (None, "", "0"),
        (None, "i123", "i123"),
        ("i456", "i123", "i456"),
    ],
)
def test_athlete_id_precedence(monkeypatch, argument, variable, expected):
    monkeypatch.delenv("INTERVALS_ATHLETE_ID", raising=False)
    if variable is not None:
        monkeypatch.setenv("INTERVALS_ATHLETE_ID", variable)

    # Leave the argument out rather than passing None: the default was the bug.
    arguments = {} if argument is None else {"athlete_id": argument}
    client = IntervalsClient(api_key="test-placeholder-key", **arguments)

    assert client.athlete_id == expected


def test_retry_after_as_http_date_is_understood(mock_intervals_client):
    later = format_datetime(datetime.now(timezone.utc) + timedelta(minutes=10), usegmt=True)
    client = mock_intervals_client(
        lambda request: httpx.Response(429, headers={"Retry-After": later})
    )
    with pytest.raises(IntervalsError, match="Rate limited"):
        client.get_athlete()


@pytest.mark.parametrize(
    ("header", "wait"),
    [("3", 3), (None, 5), ("soon", 5), ("Wed, 21 Oct 2015 07:28:00 GMT", 0)],
)
def test_short_throttle_is_waited_out_once(mock_intervals_client, monkeypatch, header, wait):
    waits = []
    monkeypatch.setattr(client_module.time, "sleep", waits.append)
    headers = {} if header is None else {"Retry-After": header}
    responses = iter([httpx.Response(429, headers=headers), httpx.Response(200, json={"id": "i1"})])

    assert mock_intervals_client(lambda request: next(responses)).get_athlete() == {"id": "i1"}
    assert waits == [wait]
