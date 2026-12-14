"""
Tests for the outbound workload authentication of HTTPExecutor (IMP-029, section 7).

Covers: Bearer OIDC token for typed PF endpoints, the metadata token source, the token
allowlist, rejected configurations and mint failures. The tests assert only observable
behavior: what is sent, what is never sent and what the results and outputs contain.
"""

# pylint: disable=redefined-outer-name,unused-argument,too-many-arguments
# pylint: disable=too-many-positional-arguments,unused-import

import copy
import json
import logging
from email import message_from_string
from test.helpers_workload_auth import (
    AUDIENCE,
    GATEWAY_HOST,
    METADATA_IDENTITY_URL,
    PF_URL,
    PLAIN_URL,
    captured_text,
    effective_timeout,
    network,
    pf_endpoint,
    plain_endpoint,
)

import pytest
import requests

import src.app as app_mod
from src.config import load_endpoints_from_env
from src.http_executor import HTTPExecutor
from src.models import EndpointConfig, ExecutionStatus


def run_single(raw):
    """Execute one raw endpoint config through the single-endpoint path."""
    return HTTPExecutor().execute_single_endpoint(0, raw)


def run_expecting_rejection(net, raw):
    """Run through execute_with_retry and assert a permanent error with nothing sent."""
    results, warnings, errors = HTTPExecutor().execute_with_retry(
        [raw], parallel=False, max_attempts=3
    )
    assert not results
    assert not warnings
    assert len(errors) == 1
    error = errors[0]
    assert error.status == ExecutionStatus.ERROR
    assert error.attempts == 1
    assert error.error
    assert net.calls == []
    assert net.metadata_calls == []
    assert net.clock.sleeps == []
    return error


# ---------------------------------------------------------------------------
# Behavior 1: typed google_oidc config sends a Bearer token, others do not
# ---------------------------------------------------------------------------


def test_google_oidc_endpoint_sends_bearer_with_minted_token(network):
    """A google_oidc endpoint sends exactly the token minted by the metadata server."""
    status, _result = run_single(pf_endpoint())
    assert status == ExecutionStatus.SUCCESS
    assert len(network.mints) == 1
    assert len(network.calls) == 1
    token = network.mints[0].token
    assert token.startswith("fake-oidc-token-")
    assert network.calls[0].header("Authorization") == f"Bearer {token}"
    assert network.calls[0].url == PF_URL


def test_literal_audience_reaches_metadata_call(network, monkeypatch):
    """The configured audience is the one requested from the metadata server."""
    monkeypatch.setenv("PF_WORKLOAD_AUDIENCE", "https://gateway.pf.example/_other")
    run_single(pf_endpoint(audience="https://gateway.pf.example/_other"))
    assert len(network.calls) == 1
    assert [mint.audience for mint in network.mints] == ["https://gateway.pf.example/_other"]


def test_templated_audience_is_resolved_before_reaching_metadata(network, monkeypatch):
    """${PF_WORKLOAD_AUDIENCE} in ENDPOINTS is resolved and reaches the metadata call."""
    monkeypatch.setenv("PF_WORKLOAD_AUDIENCE", "https://gateway.pf.example/_resolved")
    monkeypatch.setenv(
        "ENDPOINTS",
        json.dumps([pf_endpoint(audience="${PF_WORKLOAD_AUDIENCE}")]),
    )
    endpoints = load_endpoints_from_env()
    results, _warnings, errors = HTTPExecutor().execute_with_retry(endpoints, parallel=False)
    assert not errors
    assert len(results) == 1
    assert [mint.audience for mint in network.mints] == ["https://gateway.pf.example/_resolved"]
    assert len(network.calls) == 1
    assert network.calls[0].header("Authorization") == f"Bearer {network.mints[0].token}"


def test_endpoint_without_auth_gets_no_metadata_call_and_keeps_headers(network):
    """An endpoint without auth is sent as configured: no token, its headers, X-Request-ID."""
    status, _result = run_single(plain_endpoint())
    assert status == ExecutionStatus.SUCCESS
    assert len(network.calls) == 1
    call = network.calls[0]
    assert network.metadata_calls == []
    assert call.header("Authorization") is None
    assert call.header("X-API-Key") == "plain-api-key-value"
    assert call.header("X-Request-ID")


def test_plain_string_url_gets_no_token_even_if_host_is_allowlisted(network):
    """A bare string URL on an allowlisted host never receives a token."""
    status, _result = run_single(PF_URL)
    assert status == ExecutionStatus.SUCCESS
    assert len(network.calls) == 1
    assert network.metadata_calls == []
    assert network.calls[0].header("Authorization") is None
    assert network.calls[0].header("X-Request-ID")


def test_dict_without_auth_on_allowlisted_host_gets_no_token(network):
    """Only the typed auth block opts in: an allowlisted host alone is not enough."""
    status, _result = run_single(plain_endpoint(url=PF_URL))
    assert status == ExecutionStatus.SUCCESS
    assert len(network.calls) == 1
    assert network.metadata_calls == []
    assert network.calls[0].header("Authorization") is None


def test_plain_endpoint_may_keep_configured_authorization_header(network):
    """Behavior without auth is unchanged: a configured Authorization header is sent as is."""
    raw = plain_endpoint(headers={"Authorization": "Basic cGxhaW4=", "X-API-Key": "k"})
    status, _result = run_single(raw)
    assert status == ExecutionStatus.SUCCESS
    assert network.calls[0].header("Authorization") == "Basic cGxhaW4="
    assert network.calls[0].header("X-API-Key") == "k"


# ---------------------------------------------------------------------------
# Behavior 2: token source and token secrecy
# ---------------------------------------------------------------------------


def test_token_is_minted_from_the_metadata_server_with_expected_request(network):
    """The token comes from the documented metadata identity URL, with audience and format."""
    run_single(pf_endpoint())
    assert len(network.calls) == 1
    assert len(network.metadata_calls) >= 1
    identity_calls = [c for c in network.metadata_calls if c.url == METADATA_IDENTITY_URL]
    assert len(identity_calls) == 1
    call = identity_calls[0]
    assert call.method == "GET"
    assert call.query["audience"] == AUDIENCE
    assert call.query["format"] == "full"
    assert call.header("Metadata-Flavor") == "Google"
    assert 0 < effective_timeout(call.timeout) <= 10


def test_every_attempt_mints_a_fresh_token(network):
    """A retry mints again, so the two PF requests carry two different tokens."""
    url = PF_URL
    network.script(url, 503, 200)
    results, _warnings, errors = HTTPExecutor().execute_with_retry(
        [pf_endpoint()], parallel=False, max_attempts=2
    )
    assert not errors
    assert len(results) == 1
    assert len(network.calls) == 2
    assert len(network.mints) == 2
    first, second = (call.header("Authorization") for call in network.calls)
    assert first == f"Bearer {network.mints[0].token}"
    assert second == f"Bearer {network.mints[1].token}"
    assert network.mints[0].token != network.mints[1].token


def test_token_is_never_stored_in_config_or_results_or_output(network, capsys, caplog):
    """The token is absent from the raw config, EndpointConfig, the result and all output."""
    caplog.set_level(logging.DEBUG)
    network.script(PF_URL, 401)
    raw = pf_endpoint()
    before = copy.deepcopy(raw)
    status, result = run_single(raw)
    assert status == ExecutionStatus.ERROR
    assert len(network.calls) == 1
    assert network.calls[0].header("Authorization") == f"Bearer {network.tokens[0]}"
    config = EndpointConfig.from_config(raw)
    texts = [
        json.dumps(raw),
        repr(config),
        repr(vars(config)),
        repr(result),
        json.dumps(result.to_dict(), default=str),
        captured_text(capsys, caplog),
    ]
    for token in network.tokens:
        for text in texts:
            assert token not in text
    assert raw == before


def test_execute_response_and_email_never_contain_the_token(network, client, monkeypatch, capsys):
    """/execute JSON, stdout and the email (with attachments) never carry the token."""
    sent = []

    class RecordingSMTP:  # pylint: disable=missing-function-docstring,missing-class-docstring
        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def starttls(self):
            return None

        def login(self, *_args):
            return None

        def send_message(self, message):
            sent.append(message)

    monkeypatch.setattr("smtplib.SMTP", RecordingSMTP)
    network.script(PF_URL, 401)
    # Only configured endpoints may carry an auth block (a caller-supplied one is refused).
    monkeypatch.setattr(app_mod, "ENDPOINTS_TO_EXECUTE", [pf_endpoint()])
    payload = {"parallel": False, "send_email": True}
    response = client.post("/execute", json=payload)
    body = response.get_data(as_text=True)
    assert len(network.calls) == 1
    assert len(network.tokens) == 1
    assert json.loads(body)["failed"] == 1
    assert json.loads(body)["email_notification"]["email_sent"] is True
    assert len(sent) == 1
    email_text = sent[0].as_string()
    for part in message_from_string(email_text).walk():
        decoded = part.get_payload(decode=True)
        if decoded:
            email_text += decoded.decode("utf-8", errors="replace")
    assert "ERROR_01" in email_text
    token = network.tokens[0]
    assert token not in body
    assert token not in email_text
    captured = capsys.readouterr()
    assert token not in captured.out + captured.err


# ---------------------------------------------------------------------------
# Behavior 3: allowlist WORKLOAD_TOKEN_HOSTS
# ---------------------------------------------------------------------------


def test_allowed_host_sends_request_without_following_redirects(network):
    """An allowlisted https host gets the token and the request does not follow redirects."""
    status, _result = run_single(pf_endpoint())
    assert status == ExecutionStatus.SUCCESS
    assert len(network.calls) == 1
    assert network.calls[0].allow_redirects is False
    assert len(network.mints) == 1


@pytest.mark.parametrize(
    "hosts_env,url",
    [
        pytest.param("other.pf.example", PF_URL, id="host-not-listed"),
        pytest.param(None, PF_URL, id="variable-unset"),
        pytest.param("", PF_URL, id="variable-empty"),
        pytest.param(GATEWAY_HOST, f"http://{GATEWAY_HOST}/reference/sync", id="http-scheme"),
        pytest.param(
            GATEWAY_HOST, f"https://evil-{GATEWAY_HOST}/reference/sync", id="lookalike-prefix"
        ),
        pytest.param(
            GATEWAY_HOST,
            f"https://{GATEWAY_HOST}.evil.example/reference/sync",
            id="lookalike-suffix",
        ),
        pytest.param(
            GATEWAY_HOST,
            f"https://{GATEWAY_HOST}@evil.example/reference/sync",
            id="userinfo-trick",
        ),
    ],
)
def test_google_oidc_is_rejected_unless_https_host_is_allowlisted(
    network, monkeypatch, hosts_env, url
):
    """Anything but an exact allowlisted https host is a permanent error with nothing sent."""
    if hosts_env is None:
        monkeypatch.delenv("WORKLOAD_TOKEN_HOSTS", raising=False)
    else:
        monkeypatch.setenv("WORKLOAD_TOKEN_HOSTS", hosts_env)
    run_expecting_rejection(network, pf_endpoint(url=url))


# ---------------------------------------------------------------------------
# Behavior 4: rejected configurations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "auth",
    [
        pytest.param({"type": "basic", "audience": AUDIENCE}, id="unknown-type"),
        pytest.param({"type": "api_key", "audience": AUDIENCE}, id="unknown-type-api-key"),
        pytest.param({"type": "google_oidc"}, id="audience-missing"),
        pytest.param({"type": "google_oidc", "audience": ""}, id="audience-empty"),
        pytest.param({"type": "google_oidc", "audience": 123}, id="audience-int"),
        pytest.param({"type": "google_oidc", "audience": None}, id="audience-none"),
        pytest.param({"type": "google_oidc", "audience": [AUDIENCE]}, id="audience-list"),
    ],
)
def test_invalid_auth_block_is_rejected(network, auth):
    """An unknown auth type or a missing or non-string audience sends nothing."""
    run_expecting_rejection(network, pf_endpoint(auth=auth))


@pytest.mark.parametrize(
    "header",
    [
        "Authorization",
        "authorization",
        "AUTHORIZATION",
        "Proxy-Authorization",
        "proxy-authorization",
        "X-API-Key",
        "x-api-key",
        "X-Api-Key",
    ],
)
def test_google_oidc_endpoint_with_credential_header_is_rejected(network, header):
    """A google_oidc endpoint may not also configure a credential header, in any casing."""
    run_expecting_rejection(network, pf_endpoint(headers={header: "configured-secret-value"}))


@pytest.mark.parametrize("header", ["X-Request-ID", "x-request-id", "X-REQUEST-ID"])
@pytest.mark.parametrize("kind", ["google_oidc", "plain"])
def test_configured_request_id_header_is_rejected(network, kind, header):
    """X-Request-ID is generated by the runner; configuring it is a permanent error."""
    headers = {header: "00000000-0000-4000-8000-000000000000"}
    raw = pf_endpoint(headers=headers) if kind == "google_oidc" else plain_endpoint(headers=headers)
    run_expecting_rejection(network, raw)


# ---------------------------------------------------------------------------
# Behavior 5: mint failure
# ---------------------------------------------------------------------------

MINT_FAILURES = [
    pytest.param(
        requests.exceptions.ConnectionError("injected-connection-detail"),
        "injected-connection-detail",
        id="connection-error",
    ),
    pytest.param(
        requests.exceptions.Timeout("injected-timeout-detail"),
        "injected-timeout-detail",
        id="timeout",
    ),
    pytest.param({"status": 500, "body": "injected-500-body"}, "injected-500-body", id="http-500"),
    pytest.param({"status": 404, "body": "injected-404-body"}, "injected-404-body", id="http-404"),
    pytest.param("empty", "fake-oidc-token", id="empty-body"),
]


@pytest.mark.parametrize("failure,injected_text", MINT_FAILURES)
def test_mint_failure_sends_no_request_and_leaks_nothing(
    network, capsys, caplog, failure, injected_text
):
    """A failed mint is an ERROR naming the cause class only; the PF request is not sent."""
    network.fail_mints(failure)
    status, result = run_single(pf_endpoint())
    assert status == ExecutionStatus.ERROR
    assert len(network.metadata_calls) >= 1
    assert network.calls == []
    assert "workload token unavailable" in result.error
    output = captured_text(capsys, caplog)
    for text in (result.error, repr(result), json.dumps(result.to_dict(), default=str), output):
        assert injected_text not in text
        assert "fake-oidc-token" not in text


@pytest.mark.parametrize("parallel", [True, False], ids=["parallel", "sequential"])
@pytest.mark.parametrize("failure,_injected", MINT_FAILURES)
def test_mint_failure_does_not_affect_a_plain_endpoint_in_the_same_run(
    network, parallel, failure, _injected
):
    """The plain endpoint still succeeds while the google_oidc endpoint fails to mint."""
    network.fail_mints(failure)
    endpoints = [pf_endpoint(), plain_endpoint()]
    results, warnings, errors = HTTPExecutor().execute(endpoints, parallel=parallel)
    assert not warnings
    assert [r.endpoint for r in results] == [PLAIN_URL]
    assert [e.endpoint for e in errors] == [PF_URL]
    assert "workload token unavailable" in errors[0].error
    assert [call.url for call in network.calls] == [PLAIN_URL]
    assert network.calls[0].header("Authorization") is None
