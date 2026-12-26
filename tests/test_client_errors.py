"""Error paths of IntervalsClient that a user only meets on a bad day."""

from __future__ import annotations

import httpx
import pytest
from conftest import FAKE_API_KEY

from garmin_mcp_bridge.client import IntervalsClient, IntervalsError


def _refuse(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused")


@pytest.mark.parametrize(
    ("handler", "message"),
    [
        (_refuse, "Network error"),
        (lambda request: httpx.Response(401), "Authentication failed"),
        (lambda request: httpx.Response(404), "Not found"),
        (lambda request: httpx.Response(422, text="bad workout"), "422.*bad workout"),
        (lambda request: httpx.Response(500), "500"),
    ],
    ids=["network", "401", "404", "422", "500"],
)
def test_failures_become_readable_errors_without_the_key(mock_intervals_client, handler, message):
    with pytest.raises(IntervalsError, match=message) as caught:
        mock_intervals_client(handler).get_athlete()
    assert FAKE_API_KEY not in str(caught.value)


def test_missing_key_is_explained(monkeypatch):
    monkeypatch.delenv("INTERVALS_API_KEY", raising=False)
    with pytest.raises(IntervalsError, match="INTERVALS_API_KEY"):
        IntervalsClient()


@pytest.mark.parametrize("header", ["", "many", "1,few"])
def test_unreadable_rate_limit_header_is_ignored(mock_intervals_client, header):
    client = mock_intervals_client(
        lambda request: httpx.Response(
            200, json={"id": "i1"}, headers={"X-RateLimit-Remaining": header}
        )
    )
    assert client.get_athlete() == {"id": "i1"}
    assert client.rate_limit.daily_remaining is None


def test_empty_list_response_is_an_empty_list(mock_intervals_client):
    client = mock_intervals_client(lambda request: httpx.Response(200))
    assert client.list_activities("2026-01-01", "2026-01-02") == []
