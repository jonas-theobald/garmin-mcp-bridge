"""Shared pytest fixtures.

Every test wires its own httpx.MockTransport handler, so the suite needs
neither network access nor real API keys (see CLAUDE.md#Testing). All payloads
are synthetic.
"""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Callable

import httpx
import pytest

from garmin_mcp_bridge import server
from garmin_mcp_bridge.client import IntervalsClient
from garmin_mcp_bridge.garmin_client import TOKEN_PATH, GarminPersonalClient

FAKE_API_KEY = "test-placeholder-key"
FAKE_GARMIN_KEY = "test-placeholder-garmin-key"

Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture
def mock_intervals_client() -> Callable[[Handler], IntervalsClient]:
    """Factory: build an IntervalsClient whose requests are served by ``handler``."""

    def _build(handler: Handler) -> IntervalsClient:
        return IntervalsClient(api_key=FAKE_API_KEY, transport=httpx.MockTransport(handler))

    return _build


@pytest.fixture
def install_server_client(monkeypatch) -> Callable[[Handler], IntervalsClient]:
    """Point the server's lazily-built client at a MockTransport for this test."""

    def _install(handler: Handler) -> IntervalsClient:
        instance = IntervalsClient(api_key=FAKE_API_KEY, transport=httpx.MockTransport(handler))
        monkeypatch.setattr(server, "_client", instance)
        return instance

    return _install


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    """Keep settings exported in the developer's shell out of the tests."""
    monkeypatch.delenv("INTERVALS_API_KEY", raising=False)
    monkeypatch.delenv("GARMIN_PERSONAL_API_KEY", raising=False)
    monkeypatch.delenv("GARMIN_PERSONAL_API_KEY_EXPIRES", raising=False)
    monkeypatch.delenv("INTERVALS_ATHLETE_ID", raising=False)
    monkeypatch.delenv("DASHBOARD_EXPORT_DIR", raising=False)
    monkeypatch.setattr(server, "_garmin_client", None)


def fake_token(lifetime_seconds: float = 24 * 3600, marker: str = "a") -> str:
    """An unsigned JWT look-alike. ``marker`` tells two tokens apart."""

    def encode(part: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(part).encode()).decode().rstrip("=")

    claims = {"exp": time.time() + lifetime_seconds}
    return f"{encode({'alg': 'none'})}.{encode(claims)}.fake-signature-{marker}"


class FakeGarmin:
    """MockTransport handler that issues tokens and delegates data calls.

    ``data`` receives the request for every GET. ``lifetimes`` sets the validity
    of successive tokens; the last one repeats.
    """

    def __init__(self, data: Handler, lifetimes: tuple[float, ...] = (24 * 3600,)):
        self.data = data
        self.lifetimes = lifetimes
        self.tokens: list[str] = []
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == TOKEN_PATH:
            assert request.method == "POST"
            assert request.headers["Authorization"] == f"ApiKey {FAKE_GARMIN_KEY}"
            assert request.headers["Accept"] == "*/*"
            index = min(len(self.tokens), len(self.lifetimes) - 1)
            self.tokens.append(fake_token(self.lifetimes[index], marker=str(len(self.tokens))))
            return httpx.Response(200, text=self.tokens[-1] + "\n")
        assert request.method == "GET"
        self.requests.append(request)
        return self.data(request)


@pytest.fixture
def garmin_client_for() -> Callable[[Handler], GarminPersonalClient]:
    """Factory: build a GarminPersonalClient whose requests go to ``handler``."""

    def _build(handler: Handler) -> GarminPersonalClient:
        return GarminPersonalClient(
            api_key=FAKE_GARMIN_KEY, transport=httpx.MockTransport(handler)
        )

    return _build


@pytest.fixture
def install_garmin_client(monkeypatch, garmin_client_for) -> Callable[[Handler], None]:
    """Configure a fake Garmin key and point the server at ``handler``."""

    def _install(handler: Handler) -> None:
        monkeypatch.setenv("GARMIN_PERSONAL_API_KEY", FAKE_GARMIN_KEY)
        monkeypatch.setattr(server, "_garmin_client", garmin_client_for(handler))

    return _install
