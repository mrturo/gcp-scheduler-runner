"""
Tests that prove the independent-review findings of IMP-029 (H1, M1, M2, M3, L1, L2, L3).

Placeholders only: no real hosts, tokens, emails or project IDs. FakeNetwork replaces every
outbound path, so no test touches the network. The effective host of a URL is taken from the
parser that requests really uses (PreparedRequest.prepare_url followed by urllib3 parse_url),
not from urllib.parse.urlsplit.
"""

# pylint: disable=redefined-outer-name,unused-argument,too-many-arguments
# pylint: disable=too-many-positional-arguments,unused-import

from test.helpers_workload_auth import (
    AUDIENCE,
    GATEWAY_HOST,
    PF_URL,
    PLAIN_URL,
    assert_canonical_uuid4,
    captured_text,
    network,
    pf_endpoint,
    plain_endpoint,
)
from urllib.parse import urlsplit

import pytest
import requests
import urllib3

from src import http_executor as http_executor_module
from src.http_executor import HTTPExecutor, WorkloadTokenError
from src.models import EndpointConfig, ExecutionStatus

ALLOWED_HOSTS = (GATEWAY_HOST, "other.pf.example")
OTHER_URL = "https://other.other.example/job"
LEAK_MARK = "LEAKMARK"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def effective_target(url):
    """Return the urllib3 Url that requests would really connect to, or None if it refuses."""
    prepared = requests.models.PreparedRequest()
    try:
        prepared.prepare_url(url, None)
        return urllib3.util.parse_url(prepared.url)
    except (requests.exceptions.RequestException, ValueError, UnicodeError):
        return None


def token_may_be_sent(url) -> bool:
    """True only for https, an allowed host, no userinfo and port 443 (per requests)."""
    target = effective_target(url)
    return (
        target is not None
        and target.scheme == "https"
        and target.auth is None
        and target.port in (None, 443)
        and (target.host or "") in ALLOWED_HOSTS
    )


def assert_no_token_minted_or_sent(net):
    """No metadata request and no endpoint call that carries credentials."""
    assert net.mints == []
    assert net.metadata_calls == []
    assert [call for call in net.calls if call.header("Authorization")] == []


def assert_every_authorized_call_targets_an_allowed_host(net):
    """Whatever carried a bearer token must go to an allowed host per the real parser."""
    for call in net.calls:
        if call.header("Authorization"):
            assert token_may_be_sent(call.url), "token sent to an unlisted effective host"


HOST_TRICKS = [
    pytest.param(
        r"https://evil.example\@gateway.pf.example/reference/sync", id="backslash-userinfo"
    ),
    pytest.param(
        r"https://evil.example\\@gateway.pf.example/reference/sync", id="double-backslash"
    ),
    pytest.param(r"https://evil.example\gateway.pf.example/reference/sync", id="backslash-path"),
    pytest.param(
        r"https://gateway.pf.example\@evil.example/reference/sync", id="allowed-before-bs"
    ),
    pytest.param(r"https://evil.example\ @gateway.pf.example/x", id="backslash-space"),
    pytest.param("https://user@gateway.pf.example/reference/sync", id="userinfo-user"),
    pytest.param("https://user:pw@gateway.pf.example/reference/sync", id="userinfo-user-password"),
    pytest.param("https://evil.example@gateway.pf.example/reference/sync", id="userinfo-host"),
    pytest.param(
        "https://gateway.pf.example:443@evil.example/reference/sync", id="allowed-as-userinfo"
    ),
    pytest.param("https://evil.example#@gateway.pf.example/x", id="fragment-at"),
    pytest.param("https://evil.example?@gateway.pf.example/x", id="query-at"),
    pytest.param("https://evil.example/@gateway.pf.example/x", id="path-at"),
    pytest.param(" https://evil.example@gateway.pf.example/x", id="leading-space-userinfo"),
    pytest.param("https://gateway.pf.example /reference/sync", id="space-after-host"),
    pytest.param("https://evil.example @gateway.pf.example/x", id="space-before-at"),
    pytest.param("https://evil.example\t@gateway.pf.example/x", id="tab-before-at"),
    pytest.param("https://evil.example\n@gateway.pf.example/x", id="newline-before-at"),
    pytest.param("https://gateway.pf.example\r\nX-Evil: 1/reference/sync", id="crlf-header"),
    pytest.param("https://evil.example\x00@gateway.pf.example/x", id="nul-before-at"),
    pytest.param("https://gateway.pf.example\x7f/reference/sync", id="del-char"),
    pytest.param("https://gateway.pf.example:8443/reference/sync", id="port-8443"),
    pytest.param("https://gateway.pf.example:80/reference/sync", id="port-80"),
    pytest.param("https://gateway.pf.example:0/reference/sync", id="port-0"),
    pytest.param("https://gateway.pf.example:444/reference/sync", id="port-444"),
    pytest.param("https://gateway.pf.example:/reference/sync", id="empty-port"),
    pytest.param("https://gateway.pf.example:x/reference/sync", id="non-numeric-port"),
    pytest.param("http://gateway.pf.example/reference/sync", id="plain-http"),
    pytest.param("HTTP://GATEWAY.PF.EXAMPLE/reference/sync", id="plain-http-uppercase"),
    pytest.param("https://gateway.pf.example./reference/sync", id="trailing-dot"),
    pytest.param("https://GATEWAY.PF.EXAMPLE./reference/sync", id="trailing-dot-uppercase"),
    pytest.param("https://gateway.pf.example.:443/reference/sync", id="trailing-dot-port"),
    pytest.param("https://gateway.pf.example.evil.example/reference/sync", id="suffix-host"),
    pytest.param("https://evil.gateway.pf.example/reference/sync", id="subdomain-host"),
    pytest.param("//gateway.pf.example/reference/sync", id="no-scheme"),
    pytest.param("https:///gateway.pf.example/reference/sync", id="empty-authority"),
    pytest.param("https://evil.example/reference/sync", id="plain-other-host"),
]

ALLOWED_VARIANTS = [
    pytest.param(PF_URL, id="plain"),
    pytest.param("https://GATEWAY.PF.EXAMPLE/reference/sync", id="uppercase-host"),
    pytest.param("HTTPS://gateway.pf.example/reference/sync", id="uppercase-scheme"),
    pytest.param("https://gateway.pf.example:443/reference/sync", id="explicit-443"),
]


# Variants the real parser lets through are covered by the positive tests, not by the property.
DISALLOWED = [param for param in HOST_TRICKS if not token_may_be_sent(param.values[0])]


def run_single(url, **overrides):
    """Run one google_oidc endpoint through execute_single_endpoint."""
    return HTTPExecutor().execute_single_endpoint(0, pf_endpoint(url=url, **overrides))


def run_direct(url):
    """Call execute_request directly, bypassing the configuration validation."""
    config = EndpointConfig(
        url=url, method="POST", auth={"type": "google_oidc", "audience": AUDIENCE}
    )
    try:
        HTTPExecutor().execute_request(config)
    except (requests.exceptions.RequestException, ValueError):
        pass  # a refusal is acceptable; what matters is that nothing was minted or sent


# ---------------------------------------------------------------------------
# H1: the allowlist must use the host that requests will really connect to
# ---------------------------------------------------------------------------


def test_premise_urlsplit_and_requests_disagree_on_the_backslash_host():
    """Guards the test itself: urlsplit sees the allowed host, requests sees the evil one."""
    url = r"https://evil.example\@gateway.pf.example/reference/sync"
    assert urlsplit(url).hostname == GATEWAY_HOST
    assert effective_target(url).host == "evil.example"


@pytest.mark.parametrize("url", DISALLOWED)
def test_h1_no_token_is_minted_or_sent_unless_the_effective_host_is_allowed(network, url):
    """Property: a token is minted or sent only if the real parser's target passes the allowlist."""
    status, result = run_single(url)
    assert_no_token_minted_or_sent(network)
    assert_every_authorized_call_targets_an_allowed_host(network)
    assert status == ExecutionStatus.ERROR
    assert result.retryable is False


def test_h1_headline_backslash_url_is_rejected_before_any_network_call(network):
    """The reviewed bypass: evil.example\\@allowed-host must not reach metadata or evil.example."""
    status, result = run_single(r"https://evil.example\@gateway.pf.example/reference/sync")
    assert status == ExecutionStatus.ERROR
    assert result.retryable is False
    assert network.calls == []
    assert_no_token_minted_or_sent(network)


@pytest.mark.parametrize("url", ALLOWED_VARIANTS)
def test_h1_allowed_variants_still_get_a_token(network, url):
    """Uppercase host or scheme and an explicit port 443 are the same allowed target."""
    assert token_may_be_sent(url)
    status, _result = run_single(url)
    assert status == ExecutionStatus.SUCCESS
    assert len(network.mints) == 1
    assert_every_authorized_call_targets_an_allowed_host(network)
    assert len([call for call in network.calls if call.header("Authorization")]) == 1


@pytest.mark.parametrize("parallel", [True, False], ids=["parallel", "sequential"])
def test_h1_property_holds_through_execute_with_retry(network, parallel):
    """The whole run (with retries) never mints or sends for any trick URL."""
    urls = [param.values[0] for param in DISALLOWED]
    HTTPExecutor().execute_with_retry([pf_endpoint(url=u) for u in urls], parallel=parallel)
    assert_no_token_minted_or_sent(network)
    assert network.clock.sleeps == []


# ---------------------------------------------------------------------------
# L3: the same guard when execute_request is called directly
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("url", DISALLOWED + [pytest.param(PLAIN_URL, id="not-allowlisted")])
def test_l3_execute_request_directly_never_mints_or_sends_for_a_disallowed_target(network, url):
    """execute_request must carry its own guard, not rely on execute_single_endpoint."""
    run_direct(url)
    assert_no_token_minted_or_sent(network)


def test_l3_execute_request_directly_still_works_for_an_allowed_target(network):
    """Positive control for the direct path."""
    run_direct(PF_URL)
    assert len(network.mints) == 1
    assert_every_authorized_call_targets_an_allowed_host(network)


# ---------------------------------------------------------------------------
# L2: userinfo and non-443 ports on an otherwise allowed host
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        pytest.param("https://placeholder-user@gateway.pf.example/reference/sync", id="user"),
        pytest.param("https://placeholder-user:placeholder-pw@gateway.pf.example/x", id="user-pw"),
        pytest.param("https://gateway.pf.example:8443/reference/sync", id="port-8443"),
        pytest.param("https://gateway.pf.example:444/reference/sync", id="port-444"),
    ],
)
def test_l2_userinfo_and_non_443_port_are_permanent_errors_without_a_call(network, url, capsys):
    """Rejected up front with a fixed message that does not repeat the userinfo."""
    status, result = run_single(url)
    assert status == ExecutionStatus.ERROR
    assert result.retryable is False
    assert "placeholder-pw" not in (result.error or "")
    assert network.calls == []
    assert_no_token_minted_or_sent(network)


# ---------------------------------------------------------------------------
# M1: validation is total, nothing raises out of execute_single_endpoint
# ---------------------------------------------------------------------------

BAD_CONFIGS = [
    pytest.param(plain_endpoint(headers="X-A: b"), id="plain-headers-str"),
    pytest.param(plain_endpoint(headers=["X-A"]), id="plain-headers-list"),
    pytest.param(plain_endpoint(headers=5), id="plain-headers-int"),
    pytest.param(plain_endpoint(headers=True), id="plain-headers-bool"),
    pytest.param(pf_endpoint(headers="X-A: b"), id="auth-headers-str"),
    pytest.param(pf_endpoint(headers=[("X-A", "b")]), id="auth-headers-pairs"),
    pytest.param(pf_endpoint(headers=5), id="auth-headers-int"),
    pytest.param(plain_endpoint(url=123), id="url-int"),
    pytest.param(plain_endpoint(url=["x"]), id="url-list"),
    pytest.param(plain_endpoint(url={"a": 1}), id="url-dict"),
    pytest.param(plain_endpoint(url=True), id="url-bool"),
    pytest.param(plain_endpoint(url=b"https://plain.other.example/job"), id="url-bytes"),
    pytest.param(pf_endpoint(url=123), id="auth-url-int"),
    pytest.param(pf_endpoint(url=["x"]), id="auth-url-list"),
    pytest.param(plain_endpoint(url=None), id="url-null"),
    pytest.param(pf_endpoint(auth="google_oidc"), id="auth-str"),
    pytest.param(pf_endpoint(auth=["google_oidc"]), id="auth-list"),
    pytest.param(pf_endpoint(auth=5), id="auth-int"),
    pytest.param(pf_endpoint(auth=True), id="auth-bool"),
    pytest.param(pf_endpoint(auth=""), id="auth-empty-str"),
    pytest.param(pf_endpoint(auth=0), id="auth-zero"),
    pytest.param(pf_endpoint(auth=[]), id="auth-empty-list"),
    pytest.param(pf_endpoint(auth={"type": ["google_oidc"], "audience": AUDIENCE}), id="type-list"),
    pytest.param(pf_endpoint(auth={"type": "google_oidc", "audience": 5}), id="audience-int"),
    pytest.param(pf_endpoint(auth={"type": "google_oidc", "audience": [AUDIENCE]}), id="aud-list"),
    pytest.param(plain_endpoint(method=5), id="method-int"),
    pytest.param(plain_endpoint(method=None), id="method-null"),
    pytest.param(plain_endpoint(method=["POST"]), id="method-list"),
    pytest.param(plain_endpoint(max_attempts=0), id="attempts-zero"),
    pytest.param(plain_endpoint(max_attempts=-1), id="attempts-negative"),
    pytest.param(plain_endpoint(max_attempts=True), id="attempts-true"),
    pytest.param(plain_endpoint(max_attempts=False), id="attempts-false"),
    pytest.param(plain_endpoint(max_attempts="3"), id="attempts-string"),
    pytest.param(plain_endpoint(max_attempts=2.0), id="attempts-float-whole"),
    pytest.param(plain_endpoint(max_attempts=1.5), id="attempts-float"),
    pytest.param(plain_endpoint(max_attempts=[3]), id="attempts-list"),
    pytest.param(pf_endpoint(max_attempts=0), id="auth-attempts-zero"),
    pytest.param(pf_endpoint(max_attempts="1"), id="auth-attempts-string"),
]


@pytest.mark.parametrize("raw", BAD_CONFIGS)
def test_m1_malformed_endpoint_becomes_a_permanent_error_and_never_raises(network, raw):
    """No exception, an ERROR result that is not retryable, and no request of any kind."""
    status, result = HTTPExecutor().execute_single_endpoint(0, raw)
    assert status == ExecutionStatus.ERROR
    assert result.retryable is False
    assert network.calls == []
    assert network.metadata_calls == []


@pytest.mark.parametrize("parallel", [True, False], ids=["parallel", "sequential"])
def test_m1_malformed_endpoints_do_not_break_the_run_or_the_good_neighbour(network, parallel):
    """execute_with_retry returns normally: the good endpoint succeeds, each bad one is final."""
    raws = [param.values[0] for param in BAD_CONFIGS]
    results, warnings, errors = HTTPExecutor().execute_with_retry(
        [plain_endpoint(url=OTHER_URL)] + raws, parallel=parallel
    )
    assert not warnings
    assert [r.endpoint for r in results] == [OTHER_URL]
    assert len(errors) == len(raws)
    assert {error.attempts for error in errors} == {1}
    assert network.clock.sleeps == []
    assert len(network.calls) == 1


@pytest.mark.parametrize("kind", ["plain", "pf"])
def test_m1_headers_null_behaves_as_before_the_auth_work(network, kind):
    """headers: null is an empty header set: the request is sent with its X-Request-ID."""
    raw = plain_endpoint(headers=None) if kind == "plain" else pf_endpoint(headers=None)
    url = PLAIN_URL if kind == "plain" else PF_URL
    status, result = HTTPExecutor().execute_single_endpoint(0, raw)
    assert status == ExecutionStatus.SUCCESS
    calls = network.calls_to(url)
    assert len(calls) == 1
    assert_canonical_uuid4(calls[0].header("X-Request-ID"))
    assert result.request_id == calls[0].header("X-Request-ID")
    assert len(network.mints) == (1 if kind == "pf" else 0)


# ---------------------------------------------------------------------------
# M2: endpoints that share a URL keep their own configuration and request ID
# ---------------------------------------------------------------------------


def tagged(tag, **overrides):
    """A plain endpoint on a shared URL, told apart by an X-Tag header."""
    return plain_endpoint(headers={"X-Tag": tag}, **overrides)


def calls_by_tag(net):
    """Group the calls to the shared URL by their X-Tag header."""
    grouped = {}
    for call in net.calls_to(PLAIN_URL):
        grouped.setdefault(call.header("X-Tag"), []).append(call)
    return grouped


@pytest.mark.parametrize("completion", ["submitted-order", "reversed-order"])
def test_m2_same_url_endpoints_keep_their_cap_and_request_id_on_retry(
    network, monkeypatch, completion
):
    """A (max_attempts 1) and B share a URL: A is sent once, B three times, each with one ID."""
    if completion == "reversed-order":
        # Parallel futures can complete in any order; make that order deterministic.
        monkeypatch.setattr(
            http_executor_module, "as_completed", lambda futures: iter(reversed(list(futures)))
        )
    network.script(PLAIN_URL, 500)
    _results, _warnings, errors = HTTPExecutor().execute_with_retry(
        [tagged("a", max_attempts=1), tagged("b")], parallel=True
    )
    grouped = calls_by_tag(network)
    assert len(grouped["a"]) == 1
    assert len(grouped["b"]) == 3
    ids_b = {call.header("X-Request-ID") for call in grouped["b"]}
    ids_a = {call.header("X-Request-ID") for call in grouped["a"]}
    assert len(ids_a) == 1
    assert len(ids_b) == 1
    assert ids_a.isdisjoint(ids_b)
    assert sorted(error.attempts for error in errors) == [1, 3]
    assert {error.request_id for error in errors} == ids_a | ids_b


def test_m2_same_url_endpoints_keep_their_headers_on_every_retry(network, monkeypatch):
    """Retry n of B must still carry B's own header, never A's."""
    monkeypatch.setattr(
        http_executor_module, "as_completed", lambda futures: iter(reversed(list(futures)))
    )
    network.script(PLAIN_URL, 500)
    HTTPExecutor().execute_with_retry([tagged("a"), tagged("b")], parallel=True)
    grouped = calls_by_tag(network)
    assert len(grouped["a"]) == 3
    assert len(grouped["b"]) == 3
    for tag, calls in grouped.items():
        assert len({call.header("X-Request-ID") for call in calls}) == 1, tag


def test_m2_same_url_with_and_without_auth_do_not_swap_credentials(network, monkeypatch):
    """The auth endpoint is minted for on every attempt, its plain twin never is."""
    monkeypatch.setattr(
        http_executor_module, "as_completed", lambda futures: iter(reversed(list(futures)))
    )
    network.script(PF_URL, 500)
    HTTPExecutor().execute_with_retry(
        [
            pf_endpoint(headers={"Accept": "auth"}),
            plain_endpoint(url=PF_URL, headers={"Accept": "x"}),
        ],
        parallel=True,
    )
    by_tag = {}
    for call in network.calls_to(PF_URL):
        by_tag.setdefault(call.header("Accept"), []).append(call)
    assert all(call.header("Authorization") for call in by_tag["auth"])
    assert not any(call.header("Authorization") for call in by_tag["x"])


# ---------------------------------------------------------------------------
# M3: explicit boundaries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [0, -1, True, False, "3", 2.0, 1.5, [3], {}],
    ids=["zero", "negative", "true", "false", "string", "float-whole", "float", "list", "dict"],
)
@pytest.mark.parametrize("builder", [pf_endpoint, plain_endpoint], ids=["auth", "plain"])
def test_m3_invalid_max_attempts_is_one_permanent_error_with_no_request(network, builder, value):
    """Not clamped, not coerced, not retried: the endpoint is never sent."""
    results, _warnings, errors = HTTPExecutor().execute_with_retry(
        [builder(max_attempts=value)], parallel=False
    )
    assert not results
    assert len(errors) == 1
    assert errors[0].attempts == 1
    assert errors[0].retryable is False
    assert network.calls == []
    assert network.mints == []
    assert network.clock.sleeps == []


@pytest.mark.parametrize("value", ["google_oidc", ["google_oidc"], 5, True, "", 0, []], ids=repr)
def test_m3_non_dict_auth_is_a_permanent_error_with_no_request(network, value):
    """A non-dict auth block is refused once, with no mint and no call."""
    _results, _warnings, errors = HTTPExecutor().execute_with_retry(
        [pf_endpoint(auth=value)], parallel=False
    )
    assert len(errors) == 1
    assert errors[0].attempts == 1
    assert errors[0].retryable is False
    assert network.calls == [] and network.metadata_calls == []


@pytest.mark.parametrize(
    "duration,expected_requests",
    [
        pytest.param(297.0, 2, id="299s-total-retries"),
        pytest.param(298.0, 1, id="300s-total-stops"),
        pytest.param(299.0, 1, id="301s-total-stops"),
    ],
)
def test_m3_retry_budget_boundary_is_elapsed_plus_backoff_against_300(
    network, duration, expected_requests
):
    """First backoff is 2 s: 297+2=299 retries, 298+2=300 and 299+2=301 do not."""
    network.request_duration = duration
    network.script(PLAIN_URL, 500)
    _results, _warnings, errors = HTTPExecutor().execute_with_retry(
        [plain_endpoint()], parallel=False, max_attempts=2
    )
    assert len(network.calls_to(PLAIN_URL)) == expected_requests
    assert errors[0].attempts == expected_requests


@pytest.mark.parametrize("parallel", [True, False], ids=["parallel", "sequential"])
def test_m3_request_ids_stay_aligned_per_endpoint_across_attempts(network, parallel):
    """Three failing endpoints: each keeps one canonical ID over 3 attempts; IDs are distinct."""
    urls = [PLAIN_URL, OTHER_URL, PF_URL]
    for url in urls:
        network.script(url, 500)
    _results, _warnings, errors = HTTPExecutor().execute_with_retry(
        [plain_endpoint(), plain_endpoint(url=OTHER_URL), pf_endpoint()], parallel=parallel
    )
    seen = []
    for url in urls:
        ids = {call.header("X-Request-ID") for call in network.calls_to(url)}
        assert len(network.calls_to(url)) == 3
        assert len(ids) == 1
        assert_canonical_uuid4(next(iter(ids)))
        seen.append(next(iter(ids)))
    assert len(set(seen)) == 3
    assert {error.endpoint: error.request_id for error in errors} == dict(zip(urls, seen))


# ---------------------------------------------------------------------------
# L1: the token body must look like a token and must never be echoed
# ---------------------------------------------------------------------------

BAD_BODIES = [
    pytest.param(f"tok.{LEAK_MARK}\r\nX-Injected: 1", id="inner-crlf"),
    pytest.param(f"tok.{LEAK_MARK}\nrest", id="inner-lf"),
    pytest.param(f"tok.{LEAK_MARK}\rrest", id="inner-cr"),
    pytest.param(f"tok {LEAK_MARK}", id="inner-space"),
    pytest.param(f"Bearer {LEAK_MARK}", id="bearer-prefix"),
    pytest.param(f"tok\t{LEAK_MARK}", id="inner-tab"),
    pytest.param(f"tok\x00{LEAK_MARK}", id="nul"),
    pytest.param(f'tok"{LEAK_MARK}', id="quote"),
    pytest.param(f"tok;{LEAK_MARK}", id="semicolon"),
    pytest.param(f"tok,{LEAK_MARK}", id="comma"),
    pytest.param(f"toké{LEAK_MARK}", id="non-ascii"),
    pytest.param(f"<html>{LEAK_MARK}</html>", id="html"),
    pytest.param('{"error": "' + LEAK_MARK + '"}', id="json"),
]


@pytest.mark.parametrize("body", BAD_BODIES)
def test_l1_a_non_token_body_is_rejected_and_not_sent_or_echoed(network, body, capsys, caplog):
    """The endpoint is not called with that body and no output or result repeats it."""
    network.fail_mints({"status": 200, "body": body})
    status, result = run_single(PF_URL)
    assert status == ExecutionStatus.ERROR
    assert network.calls == []
    assert LEAK_MARK not in captured_text(capsys, caplog)
    assert LEAK_MARK not in repr(result)
    assert LEAK_MARK not in str(result.to_dict())


@pytest.mark.parametrize("body", BAD_BODIES)
def test_l1_direct_call_raises_a_fixed_message_without_the_body(network, body):
    """execute_request raises WorkloadTokenError whose text is fixed and body-free."""
    network.fail_mints({"status": 200, "body": body})
    config = EndpointConfig(url=PF_URL, auth={"type": "google_oidc", "audience": AUDIENCE})
    with pytest.raises(WorkloadTokenError) as excinfo:
        HTTPExecutor().execute_request(config)
    assert str(excinfo.value) == "workload token unavailable"
    assert LEAK_MARK not in repr(excinfo.value)


@pytest.mark.parametrize("status", [401, 403, 500])
def test_l1_an_error_status_body_is_not_echoed(network, status, capsys, caplog):
    """A failing metadata response with a body is dropped, as before."""
    network.fail_mints({"status": status, "body": f"denied {LEAK_MARK}"})
    _status, result = run_single(PF_URL)
    assert network.calls == []
    assert LEAK_MARK not in captured_text(capsys, caplog) + repr(result)


@pytest.mark.parametrize(
    "body",
    ["abc.def.ghi", "abc.def.ghi\n", "  abc.def.ghi \r\n", "Ab0._~+/=-.x_y-z=="],
    ids=["jwt-shape", "trailing-newline", "surrounding-whitespace", "full-alphabet"],
)
def test_l1_a_token_shaped_body_is_accepted_and_trimmed(network, body):
    """Letters, digits and ._~+/=- are a token; surrounding whitespace is trimmed."""
    network.fail_mints({"status": 200, "body": body})
    status, _result = run_single(PF_URL)
    assert status == ExecutionStatus.SUCCESS
    sent = network.calls_to(PF_URL)[0].header("Authorization")
    assert sent == f"Bearer {body.strip()}"


@pytest.mark.parametrize("auth", [["google_oidc"], "google_oidc", {"type": "google_oidc"}])
def test_execute_request_directly_rejects_a_malformed_auth_block(network, auth):
    """A direct call with a malformed auth raises the config error, never a TypeError."""
    config = EndpointConfig(url=PF_URL, auth=auth)
    with pytest.raises(http_executor_module.WorkloadConfigError):
        HTTPExecutor().execute_request(config)
    assert_no_token_minted_or_sent(network)


@pytest.mark.parametrize(
    "audience", ["https://other.example/_workload", AUDIENCE + "/", AUDIENCE.upper()]
)
def test_l1_an_audience_other_than_the_configured_one_is_a_permanent_error(network, audience):
    """A caller-chosen audience never reaches the metadata server and nothing is sent."""
    status, result = run_single(PF_URL, audience=audience)
    assert status == ExecutionStatus.ERROR
    assert result.retryable is False
    assert network.calls == []
    assert network.metadata_calls == []


def test_l1_audience_is_denied_when_none_is_configured(network, monkeypatch):
    """With PF_WORKLOAD_AUDIENCE unset the runner fails closed, even for a matching value."""
    monkeypatch.delenv("PF_WORKLOAD_AUDIENCE")
    status, result = run_single(PF_URL)
    assert status == ExecutionStatus.ERROR
    assert result.retryable is False
    assert network.calls == [] and network.metadata_calls == []
