"""Tests for GarminPersonalClient: token handling, chunking and error safety."""

from __future__ import annotations

import re
import time
import traceback
from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest
from conftest import FAKE_GARMIN_KEY, FakeGarmin, fake_token

from garmin_mcp_bridge import __version__, garmin_client
from garmin_mcp_bridge.garmin_client import (
    ACTIVITIES_PAGE_SIZE,
    DAILY_SUMMARIES_MAX_DAYS,
    HRV_SUMMARIES_MAX_DAYS,
    SLEEP_SUMMARIES_MAX_DAYS,
    TOKEN_PATH,
    GarminAuthError,
    GarminError,
    GarminPersonalClient,
)


def _requested_range(request: httpx.Request) -> tuple[date, date]:
    first, last = re.findall(r"\d{4}-\d\d-\d\d", str(request.url))
    return date.fromisoformat(first), date.fromisoformat(last)


def _one_row_per_day(request: httpx.Request) -> httpx.Response:
    start, end = _requested_range(request)
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    return httpx.Response(200, json=[{"calendarDate": d.isoformat()} for d in days])


def _empty(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=[])


@pytest.fixture
def slept(monkeypatch) -> list[float]:
    """Record waits instead of sleeping."""
    waits: list[float] = []
    monkeypatch.setattr(garmin_client.time, "sleep", waits.append)
    return waits


# ---------------------------------------------------------------------- token


def test_plain_text_token_is_used_as_bearer_and_reused(garmin_client_for):
    fake = FakeGarmin(_empty)
    client = garmin_client_for(fake)

    client.get_sleep_summaries("2026-01-01", "2026-01-02")
    client.get_sleep_summaries("2026-01-01", "2026-01-02")

    assert len(fake.tokens) == 1
    assert [r.headers["Authorization"] for r in fake.requests] == [f"Bearer {fake.tokens[0]}"] * 2
    assert fake.requests[0].headers["User-Agent"] == f"garmin-mcp-bridge/{__version__}"


def test_no_token_is_requested_before_the_first_call(garmin_client_for):
    fake = FakeGarmin(_empty)
    garmin_client_for(fake)
    assert fake.tokens == []


@pytest.mark.parametrize(("lifetime", "exchanges"), [(3600 - 60, 2), (3600 + 60, 1)])
def test_token_is_renewed_with_less_than_an_hour_left(garmin_client_for, lifetime, exchanges):
    fake = FakeGarmin(_empty, lifetimes=(lifetime, 24 * 3600))
    client = garmin_client_for(fake)

    client.get_sleep_summaries("2026-01-01", "2026-01-01")
    client.get_sleep_summaries("2026-01-01", "2026-01-01")

    assert len(fake.tokens) == exchanges


def test_revoked_token_is_renewed_once_and_the_call_retried(garmin_client_for):
    def data(request: httpx.Request) -> httpx.Response:
        if request.headers["Authorization"] == f"Bearer {fake.tokens[0]}":
            return httpx.Response(401)
        return httpx.Response(200, json=[{"calendarDate": "2026-01-01"}])

    fake = FakeGarmin(data)
    rows = garmin_client_for(fake).get_sleep_summaries("2026-01-01", "2026-01-01")

    assert rows == [{"calendarDate": "2026-01-01"}]
    assert len(fake.tokens) == 2


def test_permanent_401_stops_after_one_retry(garmin_client_for):
    fake = FakeGarmin(lambda request: httpx.Response(401))

    with pytest.raises(GarminError, match="newly issued"):
        garmin_client_for(fake).get_sleep_summaries("2026-01-01", "2026-01-01")

    assert len(fake.requests) == 2
    assert len(fake.tokens) == 2


@pytest.mark.parametrize("body", ["", "not-a-jwt", "a.b.c", f'{{"token": "{fake_token()}"}}'])
def test_unusable_token_response_is_reported(garmin_client_for, body):
    client = garmin_client_for(lambda request: httpx.Response(200, text=body))
    with pytest.raises(GarminError, match="readable token"):
        client.get_sleep("2026-01-01")


def test_rejected_key_raises_auth_error_with_renewal_hint(garmin_client_for):
    client = garmin_client_for(lambda request: httpx.Response(401))
    with pytest.raises(GarminAuthError, match="expired.*personalApiToken"):
        client.get_sleep("2026-01-01")


@pytest.mark.parametrize("value", [None, "", "  "])
def test_missing_key_explains_how_to_create_one(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("GARMIN_PERSONAL_API_KEY", value)
    with pytest.raises(GarminAuthError, match="personalApiToken"):
        GarminPersonalClient()


# ------------------------------------------------------------------- chunking


@pytest.mark.parametrize(
    ("method", "limit", "rows_key"),
    [
        ("get_sleep_summaries", SLEEP_SUMMARIES_MAX_DAYS, None),
        ("get_daily_summaries", DAILY_SUMMARIES_MAX_DAYS, "data"),
        ("get_hrv_summaries", HRV_SUMMARIES_MAX_DAYS, "hrvSummaries"),
    ],
)
@pytest.mark.parametrize(("extra_days", "chunks"), [(0, 1), (1, 2)])
def test_ranges_are_split_at_the_limit(
    garmin_client_for, method, limit, rows_key, extra_days, chunks
):
    def data(request: httpx.Request) -> httpx.Response:
        response = _one_row_per_day(request)
        return httpx.Response(200, json={rows_key: response.json()}) if rows_key else response

    fake = FakeGarmin(data)
    start = date(2025, 1, 1)
    end = start + timedelta(days=limit - 1 + extra_days)

    rows = getattr(garmin_client_for(fake), method)(start.isoformat(), end.isoformat())

    ranges = [_requested_range(r) for r in fake.requests]
    assert len(ranges) == chunks
    assert ranges[0] == (start, start + timedelta(days=limit - 1))
    if extra_days:
        assert ranges[1] == (end, end)
    assert [r["calendarDate"] for r in rows] == [
        (start + timedelta(days=i)).isoformat() for i in range(limit + extra_days)
    ]


def test_range_up_to_the_last_possible_date_does_not_overflow(garmin_client_for):
    fake = FakeGarmin(lambda request: httpx.Response(200, json=[]))
    assert garmin_client_for(fake).get_sleep_summaries("9999-12-30", "9999-12-31") == []
    assert len(fake.requests) == 1


def test_overlapping_responses_are_merged_without_duplicates(garmin_client_for):
    def data(request: httpx.Request) -> httpx.Response:
        start, _ = _requested_range(request)
        neighbour = start - timedelta(days=1)
        return httpx.Response(
            200, json=[{"calendarDate": d.isoformat()} for d in (start, neighbour)]
        )

    rows = garmin_client_for(FakeGarmin(data)).get_sleep_summaries("2026-01-01", "2026-02-01")
    dates = [r["calendarDate"] for r in rows]
    assert dates == ["2025-12-31", "2026-01-01", "2026-01-31", "2026-02-01"]


def test_rows_without_a_date_are_dropped(garmin_client_for):
    payload = [{"calendarDate": None, "sleepTimeSeconds": None}, {"calendarDate": "2026-01-02"}]
    fake = FakeGarmin(lambda request: httpx.Response(200, json=payload))
    rows = garmin_client_for(fake).get_sleep_summaries("2026-01-01", "2026-01-02")
    assert rows == [{"calendarDate": "2026-01-02"}]


def _activity_pages(total: int, honours_start: bool = True):
    def data(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params["start"]) if honours_start else 0
        end = min(start + int(request.url.params["limit"]), total)
        return httpx.Response(200, json=[{"activityId": i} for i in range(start, end)])

    return data


@pytest.mark.parametrize(
    ("total", "requests"),
    [(0, 1), (3, 1), (ACTIVITIES_PAGE_SIZE, 2), (2 * ACTIVITIES_PAGE_SIZE + 1, 3)],
)
def test_activities_are_read_page_by_page(garmin_client_for, total, requests):
    fake = FakeGarmin(_activity_pages(total))
    rows = garmin_client_for(fake).list_activities("2026-01-01", "2026-01-31")

    assert [row["activityId"] for row in rows] == list(range(total))
    assert len(fake.requests) == requests
    assert {_requested_range(r) for r in fake.requests} == {(date(2026, 1, 1), date(2026, 1, 31))}


def test_paging_ends_even_if_the_offset_is_ignored(garmin_client_for):
    fake = FakeGarmin(_activity_pages(1000, honours_start=False))
    rows = garmin_client_for(fake).list_activities("2026-01-01", "2026-01-31")
    assert (len(rows), len(fake.requests)) == (ACTIVITIES_PAGE_SIZE, 2)


def test_no_content_response_means_no_rows(garmin_client_for):
    fake = FakeGarmin(lambda request: httpx.Response(204))
    assert garmin_client_for(fake).get_hrv_summaries("2026-01-01", "2026-01-02") == []


@pytest.mark.parametrize(
    ("oldest", "newest", "message"),
    [
        ("2026-01-02", "2026-01-01", "after the end date"),
        ("01.02.2026", "2026-01-01", "Not a date"),
    ],
)
def test_bad_dates_fail_before_any_request(garmin_client_for, oldest, newest, message):
    fake = FakeGarmin(_empty)
    with pytest.raises(GarminError, match=message):
        garmin_client_for(fake).get_sleep_summaries(oldest, newest)
    assert fake.requests == []


# ----------------------------------------------------------------- throttling


def test_short_retry_after_is_waited_out(garmin_client_for, slept):
    responses = iter(
        [httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200, json=[])]
    )
    client = garmin_client_for(FakeGarmin(lambda request: next(responses)))
    assert client.get_sleep_summaries("2026-01-01", "2026-01-01") == []
    assert slept == [7]


def test_repeated_429_raises_after_one_wait(garmin_client_for, slept):
    fake = FakeGarmin(lambda request: httpx.Response(429))
    with pytest.raises(GarminError, match="Rate limited"):
        garmin_client_for(fake).get_sleep_summaries("2026-01-01", "2026-01-01")
    assert slept == [5]
    assert len(fake.requests) == 2


@pytest.mark.parametrize("as_date", [False, True])
def test_long_retry_after_raises_instead_of_blocking(garmin_client_for, slept, as_date):
    later = datetime.now(timezone.utc) + timedelta(minutes=10)
    value = format_datetime(later, usegmt=True) if as_date else "600"
    fake = FakeGarmin(lambda request: httpx.Response(429, headers={"Retry-After": value}))
    with pytest.raises(GarminError, match="Rate limited"):
        garmin_client_for(fake).get_sleep_summaries("2026-01-01", "2026-01-01")
    assert slept == []


# -------------------------------------------------------------- secret safety


def _leaky_body(status: int):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text=request.headers["Authorization"])

    return handler


def _leaky_exception(request: httpx.Request) -> httpx.Response:
    raise httpx.LocalProtocolError(f"Illegal header value {request.headers['Authorization']!r}")


@pytest.mark.parametrize("stage", ["token", "data"])
@pytest.mark.parametrize(
    "failure",
    [_leaky_exception, *(_leaky_body(s) for s in (200, 302, 400, 401, 403, 404, 429, 500))],
)
def test_no_error_message_contains_key_or_token(garmin_client_for, slept, stage, failure):
    issued = fake_token()

    def handler(request: httpx.Request) -> httpx.Response:
        if stage == "data" and request.url.path == TOKEN_PATH:
            return httpx.Response(200, text=issued)
        return failure(request)

    with pytest.raises(GarminError) as caught:
        garmin_client_for(handler).get_sleep("2026-01-01")

    message = str(caught.value)
    assert FAKE_GARMIN_KEY not in message
    assert not any(part in message for part in issued.split("."))
    assert caught.value.__suppress_context__ or caught.value.__context__ is None


def test_malformed_key_is_not_quoted():
    with pytest.raises(GarminAuthError) as caught:
        GarminPersonalClient(api_key="broken\u2026placeholder")
    assert "placeholder" not in str(caught.value)


def test_token_expiry_is_read_from_the_exp_claim():
    assert garmin_client._jwt_expiry(fake_token(1000)) == pytest.approx(time.time() + 1000, abs=5)


def test_unforeseen_transport_error_does_not_quote_credentials(garmin_client_for):
    def explode(request: httpx.Request) -> httpx.Response:
        raise RuntimeError(f"odd header {request.headers['Authorization']}")

    for client in (garmin_client_for(explode), garmin_client_for(FakeGarmin(explode))):
        with pytest.raises(GarminError, match="RuntimeError") as caught:
            client.get_sleep("2026-01-01")
        message = "".join(traceback.format_exception(caught.value))
        assert FAKE_GARMIN_KEY not in message
        assert "fake-signature" not in message
