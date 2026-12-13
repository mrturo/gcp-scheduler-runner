"""
Test doubles and builders for the outbound workload authentication tests (IMP-029).

FakeNetwork replaces every way the runner can reach the network (requests.request,
requests.get and requests.sessions.Session.request) and the clock, so no test touches
the real network, the real GCP metadata server or real time.
"""

import json
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl, urlsplit

import pytest
import requests

GATEWAY_HOST = "gateway.pf.example"
PF_URL = f"https://{GATEWAY_HOST}/reference/sync"
PLAIN_URL = "https://plain.other.example/job"
AUDIENCE = "https://gateway.pf.example/_workload"
METADATA_HOSTS = ("metadata.google.internal", "169.254.169.254", "metadata")
METADATA_IDENTITY_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity"
)
NOT_PASSED = "<not passed>"
DROP = object()
UUID4_PATTERN = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
_SESSION_POSITIONAL = (
    "params",
    "data",
    "headers",
    "cookies",
    "files",
    "auth",
    "timeout",
    "allow_redirects",
    "proxies",
    "hooks",
    "stream",
    "verify",
    "cert",
    "json",
)


def header_value(headers: Optional[Dict[str, Any]], name: str) -> Optional[Any]:
    """Return a header value looking the name up case-insensitively."""
    for key, value in (headers or {}).items():
        if key.lower() == name.lower():
            return value
    return None


def effective_timeout(timeout) -> float:
    """Return the largest number in a requests timeout (a number or a tuple)."""
    if isinstance(timeout, (tuple, list)):
        return max(float(item) for item in timeout if item is not None)
    return float(timeout)


def make_response(status=200, body=None, headers=None) -> requests.Response:
    """Build a real requests.Response with a JSON, text or empty body."""
    response = requests.Response()
    response.status_code = status
    if body is None:
        body = {"result": "ok"}
    if isinstance(body, (dict, list)):
        response._content = json.dumps(body).encode("utf-8")  # pylint: disable=protected-access
    else:
        response._content = str(body).encode("utf-8")  # pylint: disable=protected-access
    response.encoding = "utf-8"
    response.headers.update(headers or {})
    return response


@dataclass
class RecordedCall:  # pylint: disable=too-many-instance-attributes
    """One request that reached the fake network."""

    method: str
    url: str
    headers: Dict[str, Any]
    params: Dict[str, Any]
    timeout: Any
    json: Any
    data: Any
    allow_redirects: Any = NOT_PASSED

    def header(self, name: str):
        """Return a header value, case-insensitively, or None."""
        return header_value(self.headers, name)


@dataclass
class MetadataCall:
    """One request to the metadata server."""

    method: str
    url: str
    query: Dict[str, str]
    headers: Dict[str, Any]
    timeout: Any

    def header(self, name: str):
        """Return a header value, case-insensitively, or None."""
        return header_value(self.headers, name)


@dataclass
class Mint:
    """One attempt to mint an identity token."""

    audience: Optional[str]
    token: Optional[str]


class FakeClock:
    """Deterministic replacement for time.monotonic and time.sleep."""

    def __init__(self, start: float = 1000.0):
        self.now = start
        self.sleeps: List[float] = []
        self._lock = threading.Lock()

    def monotonic(self) -> float:
        """Return the current fake time."""
        with self._lock:
            return self.now

    def sleep(self, seconds: float) -> None:
        """Record the sleep and move the clock forward by it."""
        with self._lock:
            self.sleeps.append(seconds)
            self.now += seconds

    def advance(self, seconds: float) -> None:
        """Move the clock forward."""
        with self._lock:
            self.now += seconds


@dataclass
class FakeNetwork:  # pylint: disable=too-many-instance-attributes
    """Fake for every outbound HTTP path. Records endpoint and metadata calls apart."""

    clock: FakeClock = field(default_factory=FakeClock)
    request_duration: float = 0.0
    calls: List[RecordedCall] = field(default_factory=list)
    metadata_calls: List[MetadataCall] = field(default_factory=list)
    mints: List[Mint] = field(default_factory=list)
    scripts: Dict[str, List[Any]] = field(default_factory=dict)
    mint_outcomes: List[Any] = field(default_factory=list)
    persistent_mint_failure: Any = None
    _positions: Dict[str, int] = field(default_factory=dict)
    _lock: Any = field(default_factory=threading.Lock)

    @property
    def tokens(self) -> List[str]:
        """Every token successfully minted so far."""
        return [mint.token for mint in self.mints if mint.token]

    def script(self, url: str, *outcomes) -> None:
        """Script the outcomes of consecutive calls to url; the last one repeats.

        An outcome is an int status, an exception instance (raised) or a Response.
        """
        self.scripts[url] = list(outcomes)

    def calls_to(self, url: str) -> List[RecordedCall]:
        """Return the recorded endpoint calls for one URL."""
        return [call for call in self.calls if call.url == url]

    def fail_mints(self, outcome) -> None:
        """Make every mint fail. Outcome: exception, {"status", "body"} dict or "empty"."""
        self.persistent_mint_failure = outcome

    def install(self, monkeypatch) -> None:
        """Patch every outbound path and the clock."""
        net = self

        def fake_request(method, url, **kwargs):
            return net.dispatch(method, url, **kwargs)

        def fake_get(url, params=None, **kwargs):
            return net.dispatch("GET", url, params=params, **kwargs)

        def fake_session_request(_session, method, url, *args, **kwargs):
            kwargs.update(dict(zip(_SESSION_POSITIONAL, args)))
            return net.dispatch(method, url, **kwargs)

        monkeypatch.setattr(requests, "request", fake_request)
        monkeypatch.setattr(requests, "get", fake_get)
        monkeypatch.setattr(requests.sessions.Session, "request", fake_session_request)
        monkeypatch.setattr(time, "monotonic", self.clock.monotonic)
        monkeypatch.setattr(time, "sleep", self.clock.sleep)

    def dispatch(self, method: str, url: str, **kwargs):
        """Route a call to the metadata or the endpoint behavior."""
        parts = urlsplit(url)
        if parts.hostname in METADATA_HOSTS:
            query = dict(parse_qsl(parts.query))
            params = kwargs.get("params")
            if isinstance(params, dict):
                query.update({key: str(value) for key, value in params.items()})
            base = f"{parts.scheme}://{parts.netloc}{parts.path}"
            return self._metadata(method, base, query, kwargs)
        return self._endpoint(method, url, kwargs)

    def _endpoint(self, method, url, kwargs):
        with self._lock:
            self.calls.append(
                RecordedCall(
                    method=method,
                    url=url,
                    headers=dict(kwargs.get("headers") or {}),
                    params=dict(kwargs.get("params") or {}),
                    timeout=kwargs.get("timeout"),
                    json=kwargs.get("json"),
                    data=kwargs.get("data"),
                    allow_redirects=kwargs.get("allow_redirects", NOT_PASSED),
                )
            )
            script = self.scripts.get(url, [200])
            position = self._positions.get(url, 0)
            self._positions[url] = position + 1
            outcome = script[min(position, len(script) - 1)]
        self.clock.advance(self.request_duration)
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, requests.Response):
            return outcome
        return make_response(outcome)

    def _metadata(self, method, base, query, kwargs):
        headers = dict(kwargs.get("headers") or {})
        with self._lock:
            self.metadata_calls.append(
                MetadataCall(method, base, query, headers, kwargs.get("timeout"))
            )
            is_identity = base.endswith("/service-accounts/default/identity")
            if not is_identity:
                return make_response(200, "", {"Metadata-Flavor": "Google"})
            outcome = self.persistent_mint_failure
            if outcome is None and self.mint_outcomes:
                outcome = self.mint_outcomes.pop(0)
            number = len(self.mints) + 1
            if outcome is None or outcome == "ok":
                token = f"fake-oidc-token-{number}"
                self.mints.append(Mint(query.get("audience"), token))
                return make_response(200, token, {"Metadata-Flavor": "Google"})
            self.mints.append(Mint(query.get("audience"), None))
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome == "empty":
            return make_response(200, "", {"Metadata-Flavor": "Google"})
        return make_response(outcome["status"], outcome.get("body", ""))


def pf_endpoint(url: Any = PF_URL, audience: Any = AUDIENCE, **overrides) -> Dict[str, Any]:
    """Build a PF endpoint using google_oidc. Pass key=DROP to remove a default key."""
    endpoint: Dict[str, Any] = {
        "url": url,
        "method": "POST",
        "auth": {"type": "google_oidc", "audience": audience},
        "timeout": 30,
    }
    for key, value in overrides.items():
        if value is DROP:
            endpoint.pop(key, None)
        else:
            endpoint[key] = value
    return endpoint


def plain_endpoint(url: Any = PLAIN_URL, **overrides) -> Dict[str, Any]:
    """Build an endpoint without auth that keeps a configured X-API-Key header."""
    endpoint: Dict[str, Any] = {
        "url": url,
        "method": "POST",
        "headers": {"X-API-Key": "plain-api-key-value"},
        "timeout": 30,
    }
    for key, value in overrides.items():
        if value is DROP:
            endpoint.pop(key, None)
        else:
            endpoint[key] = value
    return endpoint


def assert_canonical_uuid4(value: Any) -> None:
    """Assert the value is a canonical lowercase UUIDv4 string."""
    assert isinstance(value, str)
    assert UUID4_PATTERN.match(value), value


def captured_text(capsys, caplog) -> str:
    """Return everything written to stdout, stderr and the log so far."""
    captured = capsys.readouterr()
    return captured.out + captured.err + caplog.text


@pytest.fixture
def network(monkeypatch):
    """Install FakeNetwork and FakeClock and allow the gateway host for google_oidc."""
    monkeypatch.setenv("WORKLOAD_TOKEN_HOSTS", f"other.pf.example,{GATEWAY_HOST}")
    monkeypatch.setenv("PF_WORKLOAD_AUDIENCE", AUDIENCE)
    fake = FakeNetwork()
    fake.install(monkeypatch)
    return fake
