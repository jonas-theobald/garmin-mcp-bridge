#!/usr/bin/env python3
"""
Probe the Garmin Connect Personal API and print the shape of its responses.

    uv run --env-file .env scripts/probe_garmin.py

The output is meant to be pasted into an issue or a chat, so it contains key
paths, types, list lengths, counts and HTTP status codes only. It never contains
a response value, the API key or the access token. Exceptions are reported by
class name because their messages can quote request headers.

Skim the output before you share it. Keys that look like dates, numbers or free
text are hidden, but a name or an id made of letters could not be told from a
field name. None of the endpoints below is known to use one as a key.

    --end YYYY-MM-DD   Last day to query. Defaults to yesterday, the most recent
                       complete day. Use another day if the watch was not worn.
    --only NAME        Probe a single endpoint, for example --only weight.
    --hints            Also answer two yes/no questions the structure cannot:
                       is weight in grams or kilograms, and do stress or Body
                       Battery use negative placeholders? Prints fixed words,
                       never the numbers.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import httpx

from garmin_mcp_bridge import __version__

BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"

# Garmin mentions rate limits without giving numbers, so stay well below any
# plausible one.
PAUSE_SECONDS = 0.5
MAX_RETRY_AFTER_SECONDS = 30

# Inclusive day counts, tried in order until one is rejected. The exact limit is
# then found by bisection. 28, 31 and 365/366 are the limits Garmin's OpenAPI
# spec names for some endpoints.
RANGE_LADDER = (1, 7, 28, 31, 90, 180, 365, 366)


class ProbeError(RuntimeError):
    """Aborts the run. Messages must not contain the key, the token or values."""


class RateLimitedError(ProbeError):
    """Ends the whole run; the next endpoint would only be throttled too."""


@dataclass(frozen=True)
class Endpoint:
    name: str
    path: str
    params: dict[str, str] = field(default_factory=dict)
    is_range: bool = True
    # Weigh-ins are often sparse; even 90 days may hold none and show no fields.
    structure_days: int = 7


ENDPOINTS = (
    Endpoint("stress", "/usersummary-service/stats/stress/daily/{start}/{end}"),
    Endpoint(
        "body battery",
        "/wellness-service/wellness/bodyBattery/reports/daily",
        {"startDate": "{start}", "endDate": "{end}"},
    ),
    Endpoint(
        "daily summaries",
        "/usersummary-service/v2/dailysummaries",
        {"startDate": "{start}", "endDate": "{end}"},
    ),
    Endpoint(
        "sleep summaries",
        "/sleep-service/sleep/dailySleepSummariesByDate",
        {"startDate": "{start}", "endDate": "{end}"},
    ),
    Endpoint(
        "sleep, one night",
        "/sleep-service/sleep/dailySleep",
        {"date": "{end}"},
        is_range=False,
    ),
    Endpoint("hrv summaries", "/hrv-service/hrv/daily/{start}/{end}"),
    Endpoint(
        "weight",
        "/weight-service/weight/range/{start}/{end}",
        {"includeAll": "true"},
        structure_days=366,
    ),
    Endpoint(
        "activities",
        "/activitylist-service/activities/search/activities",
        {"startDate": "{start}", "endDate": "{end}"},
        structure_days=31,
    ),
)


# ------------------------------------------------------------------------- http


class Probe:
    def __init__(self, key: str, end: date, transport: httpx.BaseTransport | None = None):
        self.end = end
        self._last_request = 0.0
        # Redirects stay off so the credentials cannot follow one to another host.
        self._http = httpx.Client(
            base_url=BASE_URL,
            timeout=60.0,
            headers={"User-Agent": f"garmin-mcp-bridge/{__version__}"},
            follow_redirects=False,
            transport=transport,
        )
        self._token = self._exchange(key)

    def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        for attempt in range(2):
            time.sleep(max(0.0, self._last_request + PAUSE_SECONDS - time.monotonic()))
            try:
                response = self._http.request(method, path, **kwargs)
            except Exception as exc:
                raise ProbeError(f"request failed: {type(exc).__name__}") from None
            finally:
                self._last_request = time.monotonic()
            if response.status_code != 429:
                return response
            raw = response.headers.get("Retry-After", "")
            wait = int(raw) if raw.isdigit() else None
            if attempt or wait is None or wait > MAX_RETRY_AFTER_SECONDS:
                break
            print(f"  429, waiting {wait}s as asked by Retry-After")
            time.sleep(wait)
        retry_after = f"{wait}s" if wait is not None else "missing or not a number"
        raise RateLimitedError(f"rate limited (429), Retry-After: {retry_after}")

    def _exchange(self, key: str) -> str:
        print("== token exchange")
        response = self._send(
            "POST", TOKEN_PATH, headers={"Authorization": f"ApiKey {key}", "Accept": "*/*"}
        )
        print(f"  {describe_status(response)}")
        if response.status_code != 200:
            hint = " The key looks truncated." if len(key) < 100 else ""
            raise ProbeError(f"no token, so nothing else can be probed.{hint}")
        token = response.text.strip()
        if not re.fullmatch(r"[\w-]+\.[\w-]+\.[\w-]+", token, re.ASCII):
            raise ProbeError("the token response is not a plain-text JWT")
        try:
            payload = token.split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            hours = (float(claims["exp"]) - time.time()) / 3600
        except (IndexError, KeyError, TypeError, ValueError):
            raise ProbeError("the JWT has no readable exp claim") from None
        print(f"  plain-text JWT with exp claim, valid for {hours:.1f} h")
        return token

    def get(self, endpoint: Endpoint, days: int) -> httpx.Response:
        dates = {
            "start": (self.end - timedelta(days=days - 1)).isoformat(),
            "end": self.end.isoformat(),
        }
        return self._send(
            "GET",
            endpoint.path.format(**dates),
            params={k: v.format(**dates) for k, v in endpoint.params.items()},
            headers={"Authorization": f"Bearer {self._token}", "Accept": "application/json"},
        )

    def close(self) -> None:
        self._http.close()


def describe_status(response: httpx.Response) -> str:
    content_type = response.headers.get("Content-Type", "none").split(";")[0]
    body = "body" if response.content else "empty body"
    return f"HTTP {response.status_code}, {body}, content type {content_type}"


# -------------------------------------------------------------------- structure


@dataclass
class Node:
    """Merged shape of every value seen at one path."""

    types: set[str] = field(default_factory=set)
    count: int = 0
    objects: int = 0
    lengths: list[int] = field(default_factory=list)
    keys: dict[str, Node] = field(default_factory=dict)
    items: Node | None = None

    def add(self, value: Any) -> None:
        self.count += 1
        self.types.add(type_name(value))
        if isinstance(value, dict):
            self.objects += 1
            for key, child in value.items():
                self.keys.setdefault(safe_key(key), Node()).add(child)
        elif isinstance(value, list):
            self.lengths.append(len(value))
            self.items = self.items or Node()
            for child in value:
                self.items.add(child)

    def lines(self, path: str = "$", parents: int | None = None) -> Iterator[str]:
        text = f"{path}: {' | '.join(sorted(self.types)) or 'nothing (list was empty)'}"
        if self.lengths:
            low, high = min(self.lengths), max(self.lengths)
            text += f", length {low}" if low == high else f", length {low} to {high}"
        if parents is not None:
            text += f", present in {self.count} of {parents}"
        yield text
        for key in sorted(self.keys):
            yield from self.keys[key].lines(f"{path}.{key}", self.objects)
        if self.items is not None:
            yield from self.items.lines(f"{path}[]")


def type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, str):
        if re.fullmatch(r"\d{4}-\d\d-\d\d", value):
            return "string(date)"
        if re.match(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d", value):
            return "string(datetime)"
        return "string"
    return type(value).__name__


def safe_key(key: str) -> str:
    """Hide keys that are data themselves, such as dates or ids used as map keys."""
    return key if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,59}", key) else "<non-identifier key>"


def row_count(payload: Any) -> str:
    """Rows in the response. A 200 with too few rows would be silent truncation."""
    if isinstance(payload, list):
        return f"{len(payload)} rows"
    lists = [v for v in payload.values() if isinstance(v, list)] if payload else []
    return f"{len(lists[0])} rows" if len(lists) == 1 else "row count unclear"


def parse(response: httpx.Response) -> Any:
    if not response.content:
        return None
    try:
        return response.json()
    except ValueError:
        raise ProbeError("the response body is not JSON") from None


# ----------------------------------------------------------------------- probes


def probe_structure(probe: Probe, endpoint: Endpoint) -> Any:
    lengths = dict.fromkeys((endpoint.structure_days, 7, 1)) if endpoint.is_range else (1,)
    for days in lengths:
        response = probe.get(endpoint, days)
        print(f"  {days} day(s): {describe_status(response)}")
        if response.status_code != 400:
            break
    if response.status_code not in (200, 204):
        raise ProbeError("no structure to show, skipping the range test")
    payload = parse(response)
    if payload is None:
        return None
    root = Node()
    root.add(payload)
    for line in root.lines():
        print(f"    {line}")
    return payload


def probe_range(probe: Probe, endpoint: Endpoint) -> None:
    def accepted(days: int) -> bool | None:
        response = probe.get(endpoint, days)
        ok = response.status_code in (200, 204)
        detail = row_count(parse(response)) if response.status_code == 200 else ""
        print(f"    {days:>3} days: HTTP {response.status_code} {detail}".rstrip())
        if ok:
            return True
        return False if response.status_code == 400 else None

    print("  range lengths, both ends included:")
    good, bad = 0, None
    for days in RANGE_LADDER:
        verdict = accepted(days)
        if verdict is None:
            print("  => stopped, this status says nothing about the range")
            return
        if not verdict:
            bad = days
            break
        good = days
    if bad is None:
        print(f"  => no limit found up to {good} days")
        return
    while bad - good > 1:
        middle = (good + bad) // 2
        verdict = accepted(middle)
        if verdict is None:
            print(f"  => limit is between {good} and {bad - 1} days")
            return
        good, bad = (middle, bad) if verdict else (good, middle)
    print(f"  => longest accepted range: {good} days" if good else "  => every range was rejected")


def walk(value: Any, path: str = "") -> Iterator[tuple[str, Any]]:
    if isinstance(value, dict):
        for key, child in value.items():
            yield from walk(child, f"{path}.{key}")
    elif isinstance(value, list):
        for child in value:
            yield from walk(child, path)
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        yield path, value


def print_hints(payloads: dict[str, Any]) -> None:
    print("== hints")
    for name in ("weight", "muscleMass", "boneMass"):
        values = [
            v for p, v in walk(payloads.get("weight")) if p.endswith(f".{name}") and v > 0
        ]
        # Nobody's weight, muscle or bone mass is above 1000 kg or below 1000 g.
        unit = "no data"
        if values:
            unit = "grams" if min(values) >= 1000 else "kilograms"
            if min(values) < 1000 <= max(values):
                unit = "mixed"
        print(f"  unit of {name}: {unit}")

    daily = payloads.get("daily summaries")
    groups = {
        "stress": [v for _, v in walk(payloads.get("stress"))],
        "daily summaries, stress": [v for p, v in walk(daily) if ".stress." in p],
        "body battery": [
            v
            for p, v in walk(payloads.get("body battery"))
            if p.endswith((".charged", ".drained"))
        ],
        "daily summaries, body battery": [
            v for p, v in walk(daily) if ".bodyBattery." in p and p.endswith("Value")
        ],
    }
    for name, values in groups.items():
        answer = "no data" if not values else "yes" if min(values) < 0 else "no"
        print(f"  negative placeholders in {name}: {answer}")


# ------------------------------------------------------------------------- main


def read_key() -> str:
    key = os.environ.get("GARMIN_PERSONAL_API_KEY", "").strip()
    if not key:
        raise ProbeError(
            "GARMIN_PERSONAL_API_KEY is not set. Create a key at "
            "https://connect.garmin.com/app/settings/personalApiToken"
        )
    # Checked here because the HTTP library quotes an invalid header in its error.
    if not re.fullmatch(r"[\x21-\x7e]+", key):
        raise ProbeError("GARMIN_PERSONAL_API_KEY contains spaces or non-ASCII characters")
    return key


def main(argv: list[str] | None = None, transport: httpx.BaseTransport | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print the structure of Garmin API responses.")
    parser.add_argument(
        "--end", type=date.fromisoformat, default=date.today() - timedelta(days=1)
    )
    parser.add_argument("--only", choices=[e.name for e in ENDPOINTS], metavar="NAME")
    parser.add_argument("--hints", action="store_true")
    args = parser.parse_args(argv)

    try:
        probe = Probe(read_key(), args.end, transport)
    except ProbeError as exc:
        print(f"  error: {exc}")
        return 1

    failed = False
    payloads: dict[str, Any] = {}
    for endpoint in ENDPOINTS:
        if args.only not in (None, endpoint.name):
            continue
        print(f"\n== {endpoint.name}: {endpoint.path}")
        try:
            payloads[endpoint.name] = probe_structure(probe, endpoint)
            if endpoint.is_range:
                probe_range(probe, endpoint)
        except RateLimitedError as exc:
            failed = True
            print(f"  error: {exc}. Stopping here, try again later.")
            break
        except ProbeError as exc:
            failed = True
            print(f"  error: {exc}")
    if args.hints:
        print()
        print_hints(payloads)
    probe.close()
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:
        # A traceback could quote response data.
        sys.exit(f"unexpected {type(exc).__name__}")
