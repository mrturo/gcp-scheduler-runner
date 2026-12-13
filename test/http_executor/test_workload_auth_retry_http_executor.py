"""
Tests for retry policy and X-Request-ID of HTTPExecutor (IMP-029, section 7).

Covers: 401/403 as permanent errors, per-endpoint max_attempts, the 300 s retry budget and
one X-Request-ID per endpoint execution, reused on internal retries and recorded in results.
"""

# pylint: disable=redefined-outer-name,unused-argument,too-many-arguments
# pylint: disable=too-many-positional-arguments,unused-import

import json
import logging
from test.helpers_workload_auth import (
    PF_URL,
    PLAIN_URL,
    assert_canonical_uuid4,
    captured_text,
    network,
    pf_endpoint,
    plain_endpoint,
)

import pytest
import requests

from src.http_executor import HTTPExecutor
from src.models import ExecutionStatus

OTHER_URL = "https://other.other.example/job"

ENDPOINT_KINDS = {
    "pf-google-oidc": (pf_endpoint, PF_URL),
    "plain-dict": (plain_endpoint, PLAIN_URL),
    "plain-string": (lambda: PLAIN_URL, PLAIN_URL),
}


def run_with_retry(raws, parallel=False, max_attempts=3):
    """Run endpoints through execute_with_retry with the default backoff."""
    return HTTPExecutor().execute_with_retry(raws, parallel=parallel, max_attempts=max_attempts)


# ---------------------------------------------------------------------------
# Behavior 6: 401 and 403 are permanent, other failures are still retried
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("kind", list(ENDPOINT_KINDS))
def test_401_and_403_are_permanent_for_every_endpoint_kind(network, kind, status):
    """One request, no sleep, attempts == 1 and the status code is kept."""
    build, url = ENDPOINT_KINDS[kind]
    network.script(url, status)
    results, warnings, errors = run_with_retry([build()])
    assert not results
    assert not warnings
    assert len(network.calls_to(url)) == 1
    assert network.clock.sleeps == []
    assert len(errors) == 1
    assert errors[0].attempts == 1
    assert errors[0].status_code == status


@pytest.mark.parametrize("parallel", [True, False], ids=["parallel", "sequential"])
def test_401_endpoint_does_not_stop_a_failing_neighbour_from_being_retried(network, parallel):
    """A 401 endpoint is attempted once while a 500 neighbour is attempted three times."""
    network.script(PLAIN_URL, 401)
    network.script(OTHER_URL, 500)
    results, _warnings, errors = run_with_retry(
        [plain_endpoint(), plain_endpoint(url=OTHER_URL)], parallel=parallel
    )
    assert not results
    assert len(network.calls_to(PLAIN_URL)) == 1
    assert len(network.calls_to(OTHER_URL)) == 3
    by_url = {error.endpoint: error for error in errors}
    assert by_url[PLAIN_URL].attempts == 1
    assert by_url[OTHER_URL].attempts == 3


RETRIABLE = [
    pytest.param(404, id="http-404"),
    pytest.param(429, id="http-429"),
    pytest.param(500, id="http-500"),
    pytest.param(503, id="http-503"),
    pytest.param(requests.exceptions.ConnectionError("down"), id="connection-error"),
    pytest.param(requests.exceptions.Timeout("slow"), id="timeout"),
]


@pytest.mark.parametrize("outcome", RETRIABLE)
@pytest.mark.parametrize("kind", ["pf-google-oidc", "plain-dict"])
def test_other_failures_are_still_retried_up_to_three_attempts(network, kind, outcome):
    """Statuses other than 401/403 and transport errors make 3 requests and 2 sleeps."""
    build, url = ENDPOINT_KINDS[kind]
    network.script(url, outcome)
    _results, _warnings, errors = run_with_retry([build()])
    assert len(network.calls_to(url)) == 3
    assert len(network.clock.sleeps) == 2
    if kind == "pf-google-oidc":
        assert len(network.mints) == 3
    assert len(errors) == 1
    assert errors[0].attempts == 3


@pytest.mark.parametrize(
    "outcome", [500, requests.exceptions.Timeout("slow")], ids=["http-500", "timeout"]
)
def test_per_endpoint_max_attempts_of_one_means_a_single_request(network, outcome):
    """max_attempts=1 on the endpoint overrides the global 3: one request, no sleep."""
    network.script(PLAIN_URL, outcome)
    _results, _warnings, errors = run_with_retry([plain_endpoint(max_attempts=1)])
    assert len(network.calls_to(PLAIN_URL)) == 1
    assert network.clock.sleeps == []
    assert len(errors) == 1
    assert errors[0].attempts == 1


def test_per_endpoint_max_attempts_of_one_on_a_pf_endpoint_mints_once(network):
    """The contract example (/sync with max_attempts 1) sends and mints exactly once."""
    network.script(PF_URL, 500)
    _results, _warnings, errors = run_with_retry([pf_endpoint(max_attempts=1)])
    assert len(network.calls_to(PF_URL)) == 1
    assert len(network.mints) == 1
    assert network.clock.sleeps == []
    assert errors[0].attempts == 1


@pytest.mark.parametrize("parallel", [True, False], ids=["parallel", "sequential"])
def test_per_endpoint_max_attempts_of_two_does_not_limit_a_neighbour(network, parallel):
    """An endpoint with max_attempts=2 gets 2 requests while one without it gets 3."""
    network.script(PLAIN_URL, 500)
    network.script(OTHER_URL, 500)
    _results, _warnings, errors = run_with_retry(
        [plain_endpoint(max_attempts=2), plain_endpoint(url=OTHER_URL)], parallel=parallel
    )
    assert len(network.calls_to(PLAIN_URL)) == 2
    assert len(network.calls_to(OTHER_URL)) == 3
    by_url = {error.endpoint: error for error in errors}
    assert by_url[PLAIN_URL].attempts == 2
    assert by_url[OTHER_URL].attempts == 3


@pytest.mark.parametrize(
    "duration,expected_requests",
    [
        pytest.param(150.0, 2, id="150s-stops-after-two"),
        pytest.param(298.0, 1, id="298s-gives-no-retry"),
        pytest.param(100.0, 3, id="100s-retries-within-budget"),
    ],
)
def test_retry_budget_is_the_300_second_scheduler_deadline(network, duration, expected_requests):
    """Elapsed time plus backoff is held to 300 s, not the old 1800 s."""
    network.request_duration = duration
    network.script(PLAIN_URL, 500)
    _results, _warnings, errors = run_with_retry([plain_endpoint()])
    assert len(network.calls_to(PLAIN_URL)) == expected_requests
    assert len(errors) == 1
    assert errors[0].attempts == expected_requests
    assert len(network.clock.sleeps) == expected_requests - 1


# ---------------------------------------------------------------------------
# Behavior 7: X-Request-ID
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["pf-google-oidc", "plain-dict", "plain-string"])
def test_request_id_is_a_uuid4_and_identical_across_retries(network, kind):
    """Every attempt carries the same canonical lowercase UUIDv4, recorded in the result."""
    build, url = ENDPOINT_KINDS[kind]
    network.script(url, 500)
    _results, _warnings, errors = run_with_retry([build()])
    calls = network.calls_to(url)
    assert len(calls) == 3
    ids = [call.header("X-Request-ID") for call in calls]
    assert_canonical_uuid4(ids[0])
    assert ids == [ids[0]] * 3
    assert errors[0].request_id == ids[0]
    assert errors[0].to_dict()["request_id"] == ids[0]


@pytest.mark.parametrize(
    "outcome",
    [
        pytest.param(200, id="success"),
        pytest.param(404, id="http-error"),
        pytest.param(requests.exceptions.Timeout("slow"), id="timeout"),
        pytest.param(requests.exceptions.ConnectionError("down"), id="connection-error"),
    ],
)
@pytest.mark.parametrize("kind", ["pf-google-oidc", "plain-dict"])
def test_request_id_is_recorded_for_success_http_error_and_transport_error(network, kind, outcome):
    """request_id is the ID that was sent and appears under the key request_id in to_dict()."""
    build, url = ENDPOINT_KINDS[kind]
    network.script(url, outcome)
    _status, result = HTTPExecutor().execute_single_endpoint(0, build())
    assert len(network.calls_to(url)) == 1
    sent = network.calls_to(url)[0].header("X-Request-ID")
    assert_canonical_uuid4(sent)
    assert result.request_id == sent
    assert result.to_dict()["request_id"] == sent
    assert json.loads(json.dumps(result.to_dict(), default=str))["request_id"] == sent


def test_request_id_appears_in_stdout_or_logs(network, capsys, caplog):
    """The effective request ID is logged so a run can be correlated with PF backends."""
    caplog.set_level(logging.DEBUG)
    results, _warnings, _errors = run_with_retry([plain_endpoint()])
    assert len(results) == 1
    sent = network.calls[0].header("X-Request-ID")
    assert_canonical_uuid4(sent)
    assert sent in captured_text(capsys, caplog)


def test_two_endpoints_get_different_request_ids(network):
    """Each endpoint execution gets its own ID, including in parallel mode."""
    results, _warnings, _errors = HTTPExecutor().execute(
        [plain_endpoint(), plain_endpoint(url=OTHER_URL), pf_endpoint()], parallel=True
    )
    assert len(results) == 3
    ids = [call.header("X-Request-ID") for call in network.calls]
    assert len(ids) == 3
    for request_id in ids:
        assert_canonical_uuid4(request_id)
    assert len(set(ids)) == 3
    assert sorted(r.request_id for r in results) == sorted(ids)


def test_two_runs_of_the_same_endpoint_get_different_request_ids(network):
    """An ID is never reused between separate executions."""
    first, _warnings, _errors = run_with_retry([plain_endpoint()])
    second, _warnings, _errors = run_with_retry([plain_endpoint()])
    assert len(first) == 1
    assert len(second) == 1
    assert len(network.calls) == 2
    ids = [call.header("X-Request-ID") for call in network.calls]
    assert_canonical_uuid4(ids[0])
    assert_canonical_uuid4(ids[1])
    assert ids[0] != ids[1]
    assert first[0].request_id == ids[0]
    assert second[0].request_id == ids[1]
    assert first[0].status == ExecutionStatus.SUCCESS
