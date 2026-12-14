"""Tests for the printable endpoint name used in results, output and logs."""

# pylint: disable=redefined-outer-name,unused-argument,unused-import

from test.helpers_workload_auth import PLAIN_URL, captured_text, network, plain_endpoint

import pytest

from src.http_executor import HTTPExecutor, _safe_endpoint, _timeout_is_valid
from src.models import ExecutionStatus


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://h.example/a", "https://h.example/a"),
        ("https://user:placeholder@h.example:8443/a?k=v#frag", "https://h.example:8443/a"),
        ("https://h.example/a;p=1?k=v", "https://h.example/a;p=1"),
    ],
)
def test_safe_endpoint_drops_userinfo_query_and_fragment(url, expected):
    """The name keeps scheme, host, port and path only."""
    assert _safe_endpoint(url, 0) == expected


@pytest.mark.parametrize("url", ["https://[::1/x", "no-scheme", "https:///only-path", "", None])
def test_safe_endpoint_falls_back_to_the_position_when_the_url_cannot_be_shown(url):
    """An unparsable or incomplete URL is named by the endpoint position."""
    assert _safe_endpoint(url, 3) == "endpoint_3"


def test_a_timeout_too_large_for_a_float_is_not_valid():
    """An int beyond the float range is refused, not raised."""
    assert _timeout_is_valid(10**400, False) is False


@pytest.mark.parametrize("timeout", [None, True, "5", 0, -1, float("nan"), float("inf")])
def test_an_invalid_timeout_is_not_valid_with_auth(timeout):
    """With auth every non-positive-number timeout, including no deadline, is refused."""
    assert _timeout_is_valid(timeout, True) is False


def test_a_successful_result_does_not_carry_userinfo_or_query(network):
    """The endpoint of a result is the safe name, so a secret in the URL is not reported."""
    url = "https://user:LEAKMARK@plain.other.example/job?k=LEAKMARK"
    status, result = HTTPExecutor().execute_single_endpoint(0, plain_endpoint(url=url))
    assert status == ExecutionStatus.SUCCESS
    assert result.endpoint == "https://plain.other.example/job"
    assert "LEAKMARK" not in str(result.to_dict())


def test_an_unexpected_error_prints_its_class_and_location_but_not_its_text(
    network, capsys, caplog
):
    """A real bug stays findable (class and file:line) without echoing the exception text."""
    network.script(PLAIN_URL, RuntimeError("RAWTEXT"))
    status, result = HTTPExecutor().execute_single_endpoint(0, plain_endpoint())
    seen = captured_text(capsys, caplog)
    assert status == ExecutionStatus.ERROR
    assert result.error == "Unexpected error (RuntimeError)"
    assert "Unexpected error (RuntimeError) at " in seen
    assert ".py:" in seen
    assert "RAWTEXT" not in seen
