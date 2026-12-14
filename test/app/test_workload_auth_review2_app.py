"""
Tests for the second independent review of IMP-029 through POST /execute (M2c, M3, M4).

They are written before the fix: tests marked "fails today" must be red for the finding they
name. Placeholders only; FakeNetwork replaces every outbound path. The Flask app runs with
TESTING on (see conftest), so an exception that escapes the executor would propagate out of
``client.post`` and fail the test, which is how an escaping exception shows up here.
"""

# pylint: disable=redefined-outer-name,unused-argument,too-many-arguments
# pylint: disable=too-many-positional-arguments,unused-import,duplicate-code

from test.helpers_workload_auth import (
    PF_URL,
    PLAIN_URL,
    captured_text,
    network,
    pf_endpoint,
    plain_endpoint,
)

import pytest
import requests

import src.app as app_mod

OTHER_URL = "https://other.other.example/job"
BAD_URL = "https://bad.other.example/job"
LEAK_MARK = "LEAKMARK"


@pytest.fixture
def prepared_network(network, monkeypatch):
    """FakeNetwork whose requests.request first prepares the request with real requests code."""

    def request_with_real_prepare(method, url, **kwargs):
        requests.Request(
            method,
            url,
            headers=kwargs.get("headers"),
            params=kwargs.get("params"),
            data=kwargs.get("data"),
            json=kwargs.get("json"),
        ).prepare()
        return network.dispatch(method, url, **kwargs)

    monkeypatch.setattr(requests, "request", request_with_real_prepare)
    return network


def configure(monkeypatch, endpoints):
    """Make the given endpoints the configured (environment) ones."""
    monkeypatch.setattr(app_mod, "ENDPOINTS_TO_EXECUTE", endpoints)


def endpoints_of(items):
    """Return the endpoint URLs of the serialized results or errors."""
    return [item["endpoint"] for item in items]


# ---------------------------------------------------------------------------
# M2 (c): a bad endpoint never turns /execute into an unhandled error
# ---------------------------------------------------------------------------

JSON_BAD = [
    pytest.param({"body": 5}, id="body-int"),
    pytest.param({"body": [1, 2]}, id="body-list"),
    pytest.param({"params": 5}, id="params-int"),
    pytest.param({"params": [1, 2]}, id="params-list"),
    pytest.param({"timeout": 0}, id="timeout-zero"),
    pytest.param({"timeout": -1}, id="timeout-negative"),
    pytest.param({"timeout": True}, id="timeout-true"),
    pytest.param({"timeout": "5"}, id="timeout-string"),
    pytest.param({"timeout": [5]}, id="timeout-list"),
    pytest.param({"method": ""}, id="method-empty"),
    pytest.param({"method": "FETCH"}, id="method-unknown"),
]


@pytest.mark.parametrize("parallel", [True, False], ids=["parallel", "sequential"])
@pytest.mark.parametrize("overrides", JSON_BAD)
def test_m2_execute_lists_the_neighbour_and_one_final_error(
    client, prepared_network, overrides, parallel
):
    """Fails today: the bad endpoint is sent, or retried, instead of one permanent error."""
    body = {
        "endpoints": [plain_endpoint(url=OTHER_URL), plain_endpoint(url=BAD_URL, **overrides)],
        "parallel": parallel,
    }
    response = client.post("/execute", json=body)
    assert response.is_json
    data = response.get_json()
    assert data["total_endpoints"] == 2
    assert endpoints_of(data["results"]) == [OTHER_URL]
    assert endpoints_of(data["details"]["errors"]) == [BAD_URL]
    assert data["details"]["errors"][0]["attempts"] == 1
    assert prepared_network.clock.sleeps == []


@pytest.mark.parametrize("parallel", [True, False], ids=["parallel", "sequential"])
@pytest.mark.parametrize("exc_class", [TypeError, AttributeError, OverflowError])
def test_m2_execute_survives_an_exception_raised_by_requests(
    client, network, monkeypatch, exc_class, parallel
):
    """Fails today: the exception escapes the route (a 500 caused by the bad endpoint)."""
    configure(monkeypatch, [plain_endpoint(url=OTHER_URL), plain_endpoint(url=BAD_URL)])
    network.script(BAD_URL, exc_class("placeholder failure"))
    response = client.post("/execute", json={"parallel": parallel})
    assert response.is_json
    data = response.get_json()
    assert data["total_endpoints"] == 2
    assert endpoints_of(data["results"]) == [OTHER_URL]
    assert endpoints_of(data["details"]["errors"]) == [BAD_URL]
    assert data["details"]["errors"][0]["attempts"] == 1
    assert network.clock.sleeps == []


# ---------------------------------------------------------------------------
# M3: the JSON body, stdout and logs never hold a configured value
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", [f" {LEAK_MARK}", f"\t{LEAK_MARK}", f"a\r\nX: {LEAK_MARK}"])
def test_m3_execute_does_not_echo_an_invalid_header_value(
    client, prepared_network, value, capsys, caplog
):
    """Fails today: InvalidHeader quotes the value and it ends up in the JSON and on stdout."""
    caplog.set_level(0)
    body = {"endpoints": [plain_endpoint(headers={"X-Custom": value})]}
    response = client.post("/execute", json=body)
    assert response.is_json
    assert response.get_json()["failed"] == 1
    assert LEAK_MARK not in response.get_data(as_text=True)
    assert LEAK_MARK not in captured_text(capsys, caplog)


@pytest.mark.parametrize(
    "url",
    [
        pytest.param(f"{PLAIN_URL}?k={LEAK_MARK}", id="query"),
        pytest.param(f"https://user:{LEAK_MARK}@plain.other.example/job", id="userinfo"),
    ],
)
def test_m3_execute_does_not_echo_the_url_query_or_userinfo_of_a_failed_call(
    client, network, url, capsys, caplog
):
    """Fails today: the full URL is the result's endpoint and is printed."""
    caplog.set_level(0)
    network.script(url, requests.exceptions.ConnectionError(f"RAWTEXT {url}"))
    response = client.post("/execute", json={"endpoints": [plain_endpoint(url=url)]})
    assert response.is_json
    text = response.get_data(as_text=True)
    assert LEAK_MARK not in text
    assert "RAWTEXT" not in text
    assert LEAK_MARK not in captured_text(capsys, caplog)


# ---------------------------------------------------------------------------
# M4: caller-supplied endpoints never carry auth; the payload never reaches auth endpoints
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("parallel", [True, False], ids=["parallel", "sequential"])
def test_m4_a_caller_supplied_auth_endpoint_is_a_permanent_error(client, network, parallel):
    """Fails today: the caller can make the runner mint a token and call the gateway."""
    body = {
        "endpoints": [pf_endpoint(), plain_endpoint(url=OTHER_URL)],
        "parallel": parallel,
    }
    response = client.post("/execute", json=body)
    data = response.get_json()
    assert data["total_endpoints"] == 2
    assert endpoints_of(data["results"]) == [OTHER_URL]
    assert endpoints_of(data["details"]["errors"]) == [PF_URL]
    assert data["details"]["errors"][0]["attempts"] == 1
    assert network.mints == []
    assert network.metadata_calls == []
    assert network.calls_to(PF_URL) == []
    assert network.clock.sleeps == []


def test_m4_a_caller_supplied_auth_endpoint_alone_sends_nothing(client, network):
    """Fails today: no token may be minted and no request sent for caller-supplied auth."""
    response = client.post("/execute", json={"endpoints": [pf_endpoint()]})
    data = response.get_json()
    assert data["success"] is False
    assert data["failed"] == 1
    assert network.mints == []
    assert network.calls == []


def test_m4_configured_endpoints_keep_their_auth(client, network, monkeypatch):
    """Regression guard (green today): environment endpoints still get a bearer token."""
    configure(monkeypatch, [pf_endpoint(), plain_endpoint(url=OTHER_URL)])
    response = client.post("/execute", json={})
    data = response.get_json()
    assert data["success"] is True
    assert sorted(endpoints_of(data["results"])) == sorted([PF_URL, OTHER_URL])
    assert len(network.mints) == 1
    assert network.calls_to(PF_URL)[0].header("Authorization").startswith("Bearer ")
    assert network.calls_to(OTHER_URL)[0].header("Authorization") is None


@pytest.mark.parametrize("key", ["default_payload", "payload"])
@pytest.mark.parametrize("value", [{"k": "v"}, "raw-text"], ids=["object", "text"])
def test_m4_the_request_payload_is_never_sent_to_an_auth_endpoint(
    client, network, monkeypatch, key, value
):
    """Fails today: default_payload / payload becomes the body of the auth endpoint's request."""
    configure(monkeypatch, [pf_endpoint(), plain_endpoint(url=OTHER_URL)])
    response = client.post("/execute", json={key: value})
    assert response.get_json()["total_endpoints"] == 2
    sent = network.calls_to(PF_URL)
    assert len(sent) == 1
    assert sent[0].json is None
    assert sent[0].data is None
    plain = network.calls_to(OTHER_URL)[0]
    assert (plain.json if isinstance(value, dict) else plain.data) == value


def test_m4_an_auth_endpoint_keeps_its_own_configured_body(client, network, monkeypatch):
    """Regression guard (green today): only the request payload is withheld, not its own json."""
    configure(monkeypatch, [pf_endpoint(json={"own": 1})])
    client.post("/execute", json={"default_payload": {"k": "v"}})
    assert network.calls_to(PF_URL)[0].json == {"own": 1}


def test_m4_caller_supplied_plain_endpoints_still_receive_the_payload(client, network):
    """Regression guard (green today): endpoints without auth behave exactly as before."""
    body = {"endpoints": [plain_endpoint(url=OTHER_URL)], "default_payload": {"k": "v"}}
    response = client.post("/execute", json=body)
    assert response.get_json()["success"] is True
    assert network.calls_to(OTHER_URL)[0].json == {"k": "v"}
