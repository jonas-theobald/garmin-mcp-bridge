"""
Transport-agnostic client for the Garmin Connect Personal API.

Garmin's official, read-only API for individuals. It supplies the recovery data
that Intervals.icu does not carry, and the activity list to check its sync against.
Like client.py, this module contains no MCP-specific code.

API reference:
  https://developer.garmin.com/gc-developer-program/personal/swagger-docs/
  https://github.com/garmin/connect-personal-api-python
"""

from __future__ import annotations

import base64
import json
import os
import re
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from . import __version__

BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
KEY_PAGE = "https://connect.garmin.com/app/settings/personalApiToken"

# No browser disguise here: that is a workaround for Cloudflare in front of
# Intervals.icu, and Garmin's official API does not need it.
USER_AGENT = f"garmin-mcp-bridge/{__version__}"

# Longest range per request, in days with both ends included. Measured against
# the live API with scripts/probe_garmin.py on 2026-12-26.
#
# Sleep: Garmin documents 31. The API accepted 32 and answered 33 with a bare
# HTTP 400, so stay on the documented side.
SLEEP_SUMMARIES_MAX_DAYS = 31
# Daily summaries and HRV: 366 days were accepted, but the account used for
# measuring had less history than that. 180 days is the longest range confirmed
# to come back complete.
DAILY_SUMMARIES_MAX_DAYS = 180
HRV_SUMMARIES_MAX_DAYS = 180

# Garmin documents a default of 99 per page but no maximum. A page cut down to a
# hidden maximum would look like the last one, so stay well below the default.
ACTIVITIES_PAGE_SIZE = 50

TOKEN_RENEWAL_WINDOW_SECONDS = 60 * 60
MAX_RETRY_AFTER_SECONDS = 30
KEY_EXPIRY_WARNING_DAYS = 14


class GarminError(RuntimeError):
    """Raised for API errors with a message safe to surface to the model.

    Messages never quote a response body or an underlying exception: HTTP
    libraries put the offending header, and with it the key, into some of them.
    """


class GarminAuthError(GarminError):
    """The API key is missing or was not accepted, so no endpoint can work."""


class GarminPersonalClient:
    """Thin synchronous wrapper around the Garmin Personal API.

    The API key only serves to obtain an access token, which lasts 24 hours or
    until the key expires. There is no refresh token; the key is exchanged
    again. The token is kept in memory and never written to disk.
    """

    def __init__(
        self,
        api_key: str | None = None,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ):
        key = (api_key or os.environ.get("GARMIN_PERSONAL_API_KEY") or "").strip()
        if not key:
            raise GarminAuthError(
                "No Garmin API key. This data needs a Garmin Personal API key: create "
                f"one at {KEY_PAGE} and set it as GARMIN_PERSONAL_API_KEY in the env "
                "block of the server entry, then restart the client. All Intervals.icu "
                "tools work without it."
            )
        if not re.fullmatch(r"[\x21-\x7e]+", key):
            raise GarminAuthError(
                "GARMIN_PERSONAL_API_KEY contains spaces or non-ASCII characters. "
                "It was probably not copied correctly."
            )
        self._key = key
        self._token: str | None = None
        self._token_expires_at = 0.0
        # Redirects stay off so the credentials cannot follow one to another host.
        self._http = httpx.Client(
            base_url=BASE_URL,
            timeout=timeout,
            headers={"User-Agent": USER_AGENT},
            follow_redirects=False,
            transport=transport,
        )

    # ---------------------------------------------------------------- internals

    def _send(self, method: str, path: str, *, retries: int = 1, **kwargs: Any) -> httpx.Response:
        try:
            response = self._http.request(method, path, **kwargs)
        except Exception as exc:
            # Not only httpx.RequestError: whatever is raised while a request with
            # credentials is under way could quote them.
            raise GarminError(
                f"Network error calling Garmin {path}: {type(exc).__name__}"
            ) from None

        if response.status_code == 429:
            wait = _retry_after_seconds(response)
            # Same policy as IntervalsClient: wait out short throttles, surface
            # long ones instead of hanging the MCP call.
            if retries > 0 and wait <= MAX_RETRY_AFTER_SECONDS:
                time.sleep(wait)
                return self._send(method, path, retries=retries - 1, **kwargs)
            raise GarminError(f"Rate limited by Garmin. Retry in {wait}s.")
        return response

    def _access_token(self) -> str:
        remaining = self._token_expires_at - time.time()
        if self._token is None or remaining < TOKEN_RENEWAL_WINDOW_SECONDS:
            self._exchange_key()
        return self._token

    def _exchange_key(self) -> None:
        response = self._send(
            "POST",
            TOKEN_PATH,
            headers={"Authorization": f"ApiKey {self._key}", "Accept": "*/*"},
        )
        if response.status_code in (401, 403):
            raise GarminAuthError(
                f"Garmin rejected the API key ({response.status_code}). It may be "
                "expired (keys last one year at most), deleted or copied incompletely. "
                f"Create a new one at {KEY_PAGE} and update GARMIN_PERSONAL_API_KEY."
            )
        if response.status_code != 200:
            raise GarminError(f"Garmin's token endpoint returned {response.status_code}.")
        # The body is the bare JWT as text/plain, not JSON.
        token = response.text.strip()
        self._token_expires_at = _jwt_expiry(token)
        self._token = token

    def _get(self, path: str, params: dict[str, str] | None = None) -> Any:
        def call() -> httpx.Response:
            headers = {
                "Authorization": f"Bearer {self._access_token()}",
                "Accept": "application/json",
            }
            return self._send("GET", path, params=params, headers=headers)

        response = call()
        if response.status_code == 401:
            # A token can be revoked before its exp claim. Renew exactly once: if
            # a fresh token is refused as well, trying again cannot help.
            self._token = None
            response = call()

        if response.status_code == 401:
            raise GarminError(f"Garmin refused a newly issued access token for {path}.")
        if response.status_code == 400:
            raise GarminError(
                f"Garmin rejected the request for {path} (400). It gives no reason; "
                "usually the date range is invalid or too long."
            )
        if response.status_code not in (200, 204):
            raise GarminError(f"Garmin returned {response.status_code} for {path}.")
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            raise GarminError(f"Garmin returned something other than JSON for {path}.") from None

    def _get_by_date(
        self,
        oldest: str,
        newest: str,
        max_days: int,
        fetch: Callable[[str, str], Any],
        rows_key: str | None = None,
    ) -> list[dict]:
        """Fetch a range in chunks and return one record per calendar date."""
        start, end = parse_date(oldest), parse_date(newest)
        if start > end:
            raise GarminError(f"The start date {oldest} is after the end date {newest}.")

        by_date: dict[str, dict] = {}
        while True:
            # Capped before adding, because the calendar ends at 9999-12-31.
            chunk_end = start + timedelta(days=min(max_days - 1, (end - start).days))
            payload = fetch(start.isoformat(), chunk_end.isoformat())
            if rows_key and isinstance(payload, dict):
                payload = payload.get(rows_key)
            for row in payload or []:
                # A night without recorded sleep arrives as a row whose date and
                # measurements are all null. It carries nothing to merge.
                if row.get("calendarDate"):
                    by_date[row["calendarDate"]] = row
            if chunk_end == end:
                break
            start = chunk_end + timedelta(days=1)
        return [by_date[day] for day in sorted(by_date)]

    # ------------------------------------------------------------------- reads

    def get_daily_summaries(self, oldest: str, newest: str) -> list[dict]:
        """Stress, Body Battery and heart rate per day (YYYY-MM-DD, inclusive).

        One call replaces the separate stress and Body Battery endpoints, which
        hold the same daily figures but allow only 28 and 31 days per request.
        """
        return self._get_by_date(
            oldest,
            newest,
            DAILY_SUMMARIES_MAX_DAYS,
            lambda start, end: self._get(
                "/usersummary-service/v2/dailysummaries",
                {"startDate": start, "endDate": end},
            ),
            rows_key="data",
        )

    def get_sleep_summaries(self, oldest: str, newest: str) -> list[dict]:
        """Sleep durations, stages and scores per night (YYYY-MM-DD, inclusive)."""
        return self._get_by_date(
            oldest,
            newest,
            SLEEP_SUMMARIES_MAX_DAYS,
            lambda start, end: self._get(
                "/sleep-service/sleep/dailySleepSummariesByDate",
                {"startDate": start, "endDate": end},
            ),
        )

    def get_hrv_summaries(self, oldest: str, newest: str) -> list[dict]:
        """Overnight HRV per night (YYYY-MM-DD, inclusive)."""
        return self._get_by_date(
            oldest,
            newest,
            HRV_SUMMARIES_MAX_DAYS,
            lambda start, end: self._get(f"/hrv-service/hrv/daily/{start}/{end}"),
            rows_key="hrvSummaries",
        )

    def get_sleep(self, day: str) -> dict:
        """One night in detail. All measurements are null if none was recorded."""
        return self._get(
            "/sleep-service/sleep/dailySleep", {"date": parse_date(day).isoformat()}
        ) or {}

    def list_activities(self, oldest: str, newest: str) -> list[dict]:
        """Activity summaries by local start date (YYYY-MM-DD, inclusive), newest first."""
        dates = {
            "startDate": parse_date(oldest).isoformat(),
            "endDate": parse_date(newest).isoformat(),
        }
        by_id: dict[int, dict] = {}
        while True:
            known = len(by_id)
            page = self._get(
                "/activitylist-service/activities/search/activities",
                dates | {"start": str(known), "limit": str(ACTIVITIES_PAGE_SIZE)},
            ) or []
            by_id.update((row["activityId"], row) for row in page)
            # A full page without anything new would otherwise repeat forever.
            if len(page) < ACTIVITIES_PAGE_SIZE or len(by_id) == known:
                return list(by_id.values())

    def close(self) -> None:
        self._http.close()


# --------------------------------------------------------------------- helpers


def parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise GarminError(f"Not a date in the form YYYY-MM-DD: {value!r}") from None


def key_expiry(today: date) -> dict[str, Any]:
    """When the API key expires, from GARMIN_PERSONAL_API_KEY_EXPIRES.

    Garmin's API does not tell, so the user has to write down the date chosen when
    creating the key. Empty if they did not.
    """
    configured = os.environ.get("GARMIN_PERSONAL_API_KEY_EXPIRES", "").strip()
    if not configured:
        return {}
    try:
        expires = date.fromisoformat(configured)
    except ValueError:
        # Not quoted: next to the key's own variable, it may well hold the key.
        return {"warning": "GARMIN_PERSONAL_API_KEY_EXPIRES is not a date like 2027-01-31."}
    days_left = (expires - today).days
    result: dict[str, Any] = {"key_expires": expires.isoformat(), "key_days_left": days_left}
    if days_left <= KEY_EXPIRY_WARNING_DAYS:
        state = "expired" if days_left < 0 else "expires"
        result["warning"] = (
            f"The Garmin API key {state} on {expires.isoformat()} and cannot be extended. "
            f"Create a new one at {KEY_PAGE}, then update GARMIN_PERSONAL_API_KEY and "
            "GARMIN_PERSONAL_API_KEY_EXPIRES."
        )
    return result


def _jwt_expiry(token: str) -> float:
    """Read the exp claim. The signature is Garmin's concern, not ours."""
    problem = GarminError("Garmin's token endpoint did not return a readable token.")
    if not re.fullmatch(r"[\w-]+\.[\w-]+\.[\w-]+", token, re.ASCII):
        raise problem
    payload = token.split(".")[1]
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return float(claims["exp"])
    except (KeyError, TypeError, ValueError):
        raise problem from None


def _retry_after_seconds(response: httpx.Response) -> int:
    """Retry-After may be a number of seconds or an HTTP date. Defaults to 5."""
    raw = response.headers.get("Retry-After", "").strip()
    if raw.isdecimal():
        return int(raw)
    try:
        moment = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return 5
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0, round((moment - datetime.now(timezone.utc)).total_seconds()))
