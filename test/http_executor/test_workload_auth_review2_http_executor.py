"""
Tests that prove the second independent review of IMP-029 (M1, M2, M3 and the host oracle gap).

They are written before the fix: every test marked "fails today" must be red for the finding
it names. M4 (/execute) lives in test/app/test_workload_auth_review2_app.py.

Placeholders only: no real hosts, tokens, emails or project IDs. FakeNetwork replaces every
outbound path, so no test touches the network. ``prepared_network`` additionally runs the real
``requests`` request preparation (header, URL, body and JSON validation) before the fake
network answers, so the errors raised are the errors requests really raises.
"""

# pylint: disable=redefined-outer-name,unused-argument,too-many-arguments
# pylint: disable=too-many-positional-arguments,unused-import,duplicate-code

from test.helpers_workload_auth import (
    AUDIENCE,
    GATEWAY_HOST,
    PF_URL,
    PLAIN_URL,
    captured_text,
    header_value,
    network,
    pf_endpoint,
    plain_endpoint,
)
from urllib.parse import urlsplit

import pytest
import requests
import urllib3

from src.http_executor import HTTPExecutor
from src.models import EndpointConfig, ExecutionStatus

OTHER_URL = "https://other.other.example/job"
BAD_URL = "https://bad.other.example/job"
LEAK_MARK = "LEAKMARK"
ALLOWED_HOSTS = (GATEWAY_HOST, "other.pf.example")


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


def endpoint_of(kind, **overrides):
    """Build an endpoint with ("auth") or without ("plain") the google_oidc auth block."""
    return pf_endpoint(**overrides) if kind == "auth" else plain_endpoint(**overrides)


def assert_nothing_sent(net):
    """No endpoint call, no metadata call, no token."""
    assert net.calls == []
    assert net.metadata_calls == []
    assert net.mints == []


# ---------------------------------------------------------------------------
# M1: headers combined with auth use an allowlist (Content-Type, Accept)
# ---------------------------------------------------------------------------

FORBIDDEN_WITH_AUTH = [
    "Host",
    "host",
    "HOST",
    "X-Forwarded-Authorization",
    "x-forwarded-authorization",
    "Cookie",
    "X-PF-User-ID",
    "X-PF-Workspace-ID",
    "x-pf-anything",
    "X-Forwarded-For",
    "X-Custom-Header",
    "Authorization ",
    " Host",
    "Accept ",
    " Content-Type",
    "Content-Type\t",
    "X-A\r\nX-B",
    "X-A\x00",
    "Bad\x7fName",
    5,
    None,
    True,
    1.5,
    b"Accept",
    ("Accept",),
]


@pytest.mark.parametrize("name", FORBIDDEN_WITH_AUTH, ids=repr)
def test_m1_a_header_outside_the_allowlist_is_refused_with_auth(network, name, capsys, caplog):
    """Fails today: only three credential names are refused, the rest reaches the gateway."""
    value = f"{LEAK_MARK}-value"
    status, result = HTTPExecutor().execute_single_endpoint(0, pf_endpoint(headers={name: value}))
    assert status == ExecutionStatus.ERROR
    assert result.retryable is False
    assert_nothing_sent(network)
    assert LEAK_MARK not in (result.error or "")
    assert LEAK_MARK not in captured_text(capsys, caplog)


@pytest.mark.parametrize("parallel", [True, False], ids=["parallel", "sequential"])
def test_m1_refused_headers_are_final_and_leave_the_neighbour_alone(network, parallel):
    """Fails today: every refused endpoint must be one final error, the neighbour succeeds."""
    bad = [pf_endpoint(headers={name: "v"}) for name in FORBIDDEN_WITH_AUTH]
    results, warnings, errors = HTTPExecutor().execute_with_retry(
        [plain_endpoint(url=OTHER_URL)] + bad, parallel=parallel
    )
    assert not warnings
    assert [r.endpoint for r in results] == [OTHER_URL]
    assert len(errors) == len(bad)
    assert {error.attempts for error in errors} == {1}
    assert network.mints == []
    assert network.clock.sleeps == []
    assert len(network.calls) == 1


def test_m1_one_forbidden_header_among_allowed_ones_refuses_the_endpoint(network):
    """Fails today: Content-Type and Accept do not make a Host header acceptable."""
    headers = {"Content-Type": "application/json", "Accept": "application/json", "Host": "x"}
    status, result = HTTPExecutor().execute_single_endpoint(0, pf_endpoint(headers=headers))
    assert status == ExecutionStatus.ERROR
    assert result.retryable is False
    assert_nothing_sent(network)


@pytest.mark.parametrize(
    "headers",
    [
        {"Content-Type": "application/json"},
        {"content-type": "application/json"},
        {"CONTENT-TYPE": "application/json"},
        {"Accept": "application/json"},
        {"accept": "text/plain"},
        {"ACCEPT": "text/plain"},
        {"Content-Type": "application/json", "accept": "application/json"},
    ],
    ids=repr,
)
def test_m1_content_type_and_accept_stay_allowed_with_auth_any_case(network, headers):
    """Regression guard (green today): the allowlist keeps both names, case-insensitively."""
    status, _result = HTTPExecutor().execute_single_endpoint(0, pf_endpoint(headers=headers))
    assert status == ExecutionStatus.SUCCESS
    assert len(network.mints) == 1
    sent = network.calls_to(PF_URL)[0]
    for name, value in headers.items():
        assert header_value(sent.headers, name) == value
    assert sent.header("Authorization").startswith("Bearer ")


def test_m1_headers_without_auth_are_accepted_exactly_as_before(network):
    """Regression guard (green today): Host, Cookie, X-PF-*, X-Forwarded-* pass for plain."""
    headers = {
        "Host": "placeholder.example",
        "Cookie": "a=b",
        "X-PF-User-ID": "user-1",
        "X-Forwarded-For": "203.0.113.1",
        "X-Forwarded-Authorization": "placeholder-value",
        "X-Custom-Header": "v",
        " Padded ": "v",
    }
    status, _result = HTTPExecutor().execute_single_endpoint(
        0, plain_endpoint(headers=dict(headers))
    )
    assert status == ExecutionStatus.SUCCESS
    sent = network.calls_to(PLAIN_URL)[0]
    for name, value in headers.items():
        assert sent.headers[name] == value
    assert network.mints == []


def test_m1_a_normal_plain_endpoint_sends_no_host_header(network):
    """Regression guard (green today): the runner never invents a Host header."""
    status, _result = HTTPExecutor().execute_single_endpoint(0, plain_endpoint())
    assert status == ExecutionStatus.SUCCESS
    assert network.calls_to(PLAIN_URL)[0].header("Host") is None


# ---------------------------------------------------------------------------
# M2: validation is total, nothing requests raises may escape
# ---------------------------------------------------------------------------

# Values every endpoint must refuse, with or without auth.
BAD_FOR_ANY = [
    pytest.param({"body": 5}, id="body-int"),
    pytest.param({"body": 1.5}, id="body-float"),
    pytest.param({"body": [1, 2]}, id="body-list"),
    pytest.param({"body": object()}, id="body-object"),
    pytest.param({"json": {1, 2}}, id="json-set"),
    pytest.param({"json": {"a": {1}}}, id="json-nested-set"),
    pytest.param({"json": {"a": float("nan")}}, id="json-nan"),
    pytest.param({"json": object()}, id="json-object"),
    pytest.param({"params": 5}, id="params-int"),
    pytest.param({"params": True}, id="params-bool"),
    pytest.param({"params": [1, 2]}, id="params-list"),
    pytest.param({"timeout": 0}, id="timeout-zero"),
    pytest.param({"timeout": -1}, id="timeout-negative"),
    pytest.param({"timeout": -0.5}, id="timeout-negative-float"),
    pytest.param({"timeout": True}, id="timeout-true"),
    pytest.param({"timeout": False}, id="timeout-false"),
    pytest.param({"timeout": "5"}, id="timeout-string"),
    pytest.param({"timeout": float("nan")}, id="timeout-nan"),
    pytest.param({"timeout": float("inf")}, id="timeout-inf"),
    pytest.param({"timeout": [5]}, id="timeout-list"),
    pytest.param({"method": ""}, id="method-empty"),
    pytest.param({"method": "FETCH"}, id="method-unknown"),
    pytest.param({"method": "POST "}, id="method-trailing-space"),
    pytest.param({"method": 5}, id="method-int"),
    pytest.param({"method": None}, id="method-null"),
    pytest.param({"method": ["POST"]}, id="method-list"),
]

BAD_CASES = [
    pytest.param(kind, param.values[0], id=f"{kind}-{param.id}")
    for kind in ("auth", "plain")
    for param in BAD_FOR_ANY
] + [
    # Judgement call: an explicit "timeout: null" (no deadline) is refused only with auth.
    pytest.param("auth", {"timeout": None}, id="auth-timeout-null"),
]

RAISED = [TypeError, AttributeError, OverflowError, RuntimeError, KeyError]


@pytest.mark.parametrize("kind,overrides", BAD_CASES)
def test_m2_a_value_requests_cannot_handle_is_one_permanent_error(
    prepared_network, kind, overrides
):
    """Fails today for the finding: the endpoint is sent, or raises, or is retryable."""
    status, result = HTTPExecutor().execute_single_endpoint(0, endpoint_of(kind, **overrides))
    assert status == ExecutionStatus.ERROR
    assert result.retryable is False
    assert_nothing_sent(prepared_network)


@pytest.mark.parametrize("parallel", [True, False], ids=["parallel", "sequential"])
def test_m2_bad_values_do_not_break_the_run_or_the_good_neighbour(prepared_network, parallel):
    """Fails today: every bad endpoint is one final error, the good one keeps its result."""
    bad = [endpoint_of(param.values[0], **param.values[1]) for param in BAD_CASES]
    results, warnings, errors = HTTPExecutor().execute_with_retry(
        [plain_endpoint(url=OTHER_URL)] + bad, parallel=parallel
    )
    assert not warnings
    assert [r.endpoint for r in results] == [OTHER_URL]
    assert results[0].status_code == 200
    assert len(errors) == len(bad)
    assert {error.attempts for error in errors} == {1}
    assert prepared_network.clock.sleeps == []
    assert prepared_network.mints == []
    assert len(prepared_network.calls) == 1


@pytest.mark.parametrize("exc_class", RAISED)
def test_m2_an_unexpected_exception_from_requests_is_a_permanent_error(network, exc_class):
    """Fails today: only RequestException and ValueError are caught, the rest escapes."""
    network.script(BAD_URL, exc_class("placeholder failure"))
    status, result = HTTPExecutor().execute_single_endpoint(0, plain_endpoint(url=BAD_URL))
    assert status == ExecutionStatus.ERROR
    assert result.retryable is False


@pytest.mark.parametrize("parallel", [True, False], ids=["parallel", "sequential"])
@pytest.mark.parametrize("exc_class", RAISED)
def test_m2_execute_returns_the_neighbour_when_one_endpoint_raises(network, exc_class, parallel):
    """Fails today: the exception escapes execute() (future.result() or the sequential loop)."""
    network.script(BAD_URL, exc_class("placeholder failure"))
    results, warnings, errors = HTTPExecutor().execute(
        [plain_endpoint(url=OTHER_URL), plain_endpoint(url=BAD_URL)], parallel=parallel
    )
    assert not warnings
    assert [r.endpoint for r in results] == [OTHER_URL]
    assert [e.endpoint for e in errors] == [BAD_URL]


@pytest.mark.parametrize("parallel", [True, False], ids=["parallel", "sequential"])
@pytest.mark.parametrize("exc_class", RAISED)
def test_m2_execute_with_retry_keeps_the_neighbour_and_does_not_retry(
    network, exc_class, parallel
):
    """Fails today: the exception escapes the whole retry loop."""
    network.script(BAD_URL, exc_class("placeholder failure"))
    results, _warnings, errors = HTTPExecutor().execute_with_retry(
        [plain_endpoint(url=OTHER_URL), plain_endpoint(url=BAD_URL)], parallel=parallel
    )
    assert [r.endpoint for r in results] == [OTHER_URL]
    assert [e.endpoint for e in errors] == [BAD_URL]
    assert errors[0].attempts == 1
    assert len(network.calls_to(BAD_URL)) == 1
    assert network.clock.sleeps == []


@pytest.mark.parametrize("kind", ["auth", "plain"])
@pytest.mark.parametrize("timeout", [1, 30, 0.5, 2.5])
def test_m2_a_positive_timeout_number_still_works(network, kind, timeout):
    """Regression guard (green today): int and float timeouts above zero are sent as given."""
    status, _result = HTTPExecutor().execute_single_endpoint(0, endpoint_of(kind, timeout=timeout))
    assert status == ExecutionStatus.SUCCESS
    assert network.calls[-1].timeout == timeout


@pytest.mark.parametrize("kind", ["auth", "plain"])
@pytest.mark.parametrize("method", ["get", "POST", "Put", "DELETE", "patch"])
def test_m2_the_supported_verbs_still_work_in_any_case(network, kind, method):
    """Regression guard (green today): the five HTTPMethod verbs, any case."""
    status, _result = HTTPExecutor().execute_single_endpoint(0, endpoint_of(kind, method=method))
    assert status == ExecutionStatus.SUCCESS
    assert network.calls[-1].method == method.upper()


@pytest.mark.parametrize("kind", ["auth", "plain"])
@pytest.mark.parametrize(
    "overrides",
    [
        {"body": "raw text"},
        {"body": b"raw bytes"},
        {"body": {"a": 1}},
        {"json": {"a": [1, 2], "b": {"c": None}}},
        {"params": {"q": "1"}},
    ],
    ids=repr,
)
def test_m2_well_formed_bodies_json_and_params_still_work(prepared_network, kind, overrides):
    """Regression guard (green today): valid values pass real request preparation."""
    status, _result = HTTPExecutor().execute_single_endpoint(0, endpoint_of(kind, **overrides))
    assert status == ExecutionStatus.SUCCESS


def test_m2_timeout_null_is_refused_with_auth(network):
    """Fails today. Judgement call: "no deadline" is not acceptable for a token-bearing call."""
    status, result = HTTPExecutor().execute_single_endpoint(0, pf_endpoint(timeout=None))
    assert status == ExecutionStatus.ERROR
    assert result.retryable is False
    assert_nothing_sent(network)


def test_m2_timeout_null_without_auth_keeps_meaning_no_deadline(network):
    """Regression guard (green today). Judgement call: old behaviour kept for plain endpoints."""
    status, _result = HTTPExecutor().execute_single_endpoint(0, plain_endpoint(timeout=None))
    assert status == ExecutionStatus.SUCCESS
    assert network.calls_to(PLAIN_URL)[0].timeout is None


# ---------------------------------------------------------------------------
# M3: no configured value in error text, output, logs
# ---------------------------------------------------------------------------

HEADER_VALUES = [
    pytest.param(f" {LEAK_MARK}", id="leading-space"),
    pytest.param(f"\t{LEAK_MARK}", id="leading-tab"),
    pytest.param(f"a\r\nX-Evil: {LEAK_MARK}", id="embedded-crlf"),
]


@pytest.mark.parametrize("value", HEADER_VALUES)
@pytest.mark.parametrize("kind,name", [("plain", "X-Custom"), ("auth", "Content-Type")])
def test_m3_an_invalid_header_value_is_not_echoed_anywhere(
    prepared_network, kind, name, value, capsys, caplog
):
    """Fails today: requests.InvalidHeader quotes the value and the runner prints/returns it."""
    caplog.set_level(0)
    _results, _warnings, errors = HTTPExecutor().execute_with_retry(
        [endpoint_of(kind, headers={name: value})], parallel=False
    )
    assert len(errors) == 1
    assert LEAK_MARK not in (errors[0].error or "")
    assert LEAK_MARK not in errors[0].endpoint
    assert LEAK_MARK not in repr(errors[0]) + str(errors[0].to_dict())
    assert LEAK_MARK not in captured_text(capsys, caplog)


EXCEPTIONS = [
    requests.exceptions.ConnectionError,
    requests.exceptions.ReadTimeout,
    requests.exceptions.InvalidHeader,
    requests.exceptions.InvalidURL,
    requests.exceptions.SSLError,
    ValueError,
    UnicodeError,
]

LEAKY_TARGETS = [
    pytest.param("plain", f"{PLAIN_URL}?k={LEAK_MARK}", id="plain-query"),
    pytest.param("plain", f"https://user:{LEAK_MARK}@plain.other.example/job", id="plain-userinfo"),
    pytest.param("auth", f"{PF_URL}?k={LEAK_MARK}", id="auth-query"),
    pytest.param("plain", PLAIN_URL, id="plain-clean-url"),
]


@pytest.mark.parametrize("exc_class", EXCEPTIONS)
@pytest.mark.parametrize("kind,url", LEAKY_TARGETS)
def test_m3_a_requests_error_text_never_reaches_result_output_or_logs(
    network, kind, url, exc_class, capsys, caplog
):
    """Fails today: str(exc) is stored as `error` and printed; the URL is stored and printed."""
    caplog.set_level(0)
    text = f"RAWTEXT url={url} header value b'{LEAK_MARK}\\n'"
    network.script(url, exc_class(text))
    status, result = HTTPExecutor().execute_single_endpoint(0, endpoint_of(kind, url=url))
    assert status == ExecutionStatus.ERROR
    assert result.error
    assert "RAWTEXT" not in result.error
    assert LEAK_MARK not in result.error
    assert LEAK_MARK not in result.endpoint
    seen = captured_text(capsys, caplog)
    assert LEAK_MARK not in seen
    assert "RAWTEXT" not in seen


def test_m3_a_permanent_configuration_error_does_not_echo_url_userinfo(network, capsys, caplog):
    """Fails today. Judgement call: the same rule applies to the endpoint field of config errors."""
    url = f"https://user:{LEAK_MARK}@{GATEWAY_HOST}/reference/sync"
    status, result = HTTPExecutor().execute_single_endpoint(0, pf_endpoint(url=url))
    assert status == ExecutionStatus.ERROR
    assert result.retryable is False
    assert LEAK_MARK not in result.endpoint
    assert LEAK_MARK not in (result.error or "")
    assert LEAK_MARK not in captured_text(capsys, caplog)


def test_m3_token_and_configuration_errors_keep_their_fixed_messages(network):
    """Regression guard (green today): value-free messages are not replaced by a class name."""
    network.fail_mints({"status": 500, "body": "denied"})
    _status, token_result = HTTPExecutor().execute_single_endpoint(0, pf_endpoint())
    assert "workload token unavailable" in token_result.error
    _status, config_result = HTTPExecutor().execute_single_endpoint(
        0, pf_endpoint(audience="https://other.example/_workload")
    )
    assert "Invalid endpoint configuration" in config_result.error


# ---------------------------------------------------------------------------
# Oracle: the host the real connection uses, computed without any code under test
# ---------------------------------------------------------------------------


def connection_host(url):
    """Return the host requests would connect to (the urllib3 pool host), or None if refused."""
    prepared = requests.models.PreparedRequest()
    adapter = requests.adapters.HTTPAdapter()
    try:
        prepared.prepare_url(url, None)
        return adapter.get_connection_with_tls_context(prepared, True, proxies={}).host
    except (requests.exceptions.RequestException, ValueError, UnicodeError):
        return None
    finally:
        adapter.close()


def parser_host(url):
    """Return the host urllib3.util.parse_url sees in the URL requests prepares, or None."""
    prepared = requests.models.PreparedRequest()
    try:
        prepared.prepare_url(url, None)
        return urllib3.util.parse_url(prepared.url).host
    except (requests.exceptions.RequestException, ValueError, UnicodeError):
        return None


def vulnerable_host(url):
    """The rejected alternative: the host urllib.parse.urlsplit reports for the raw string."""
    return urlsplit(url).hostname


# (id, url, why the entry matters)
ORACLE_TABLE = [
    (
        "idna-unicode",
        "https://gäteway.pf.example/reference/sync",
        "requests IDNA-encodes the host; the connected host is the punycode form, never listed",
    ),
    (
        "idna-ideographic-dot",
        "https://gateway。pf。example/reference/sync",
        "UTS46 maps U+3002 to a dot, so the connected host may equal the listed one",
    ),
    (
        "idna-fullwidth-letter",
        "https://ｇateway.pf.example/reference/sync",
        "a full-width letter is folded to ASCII by IDNA; only the folded host counts",
    ),
    (
        "pct-dot-lower",
        "https://gateway%2epf.example/reference/sync",
        "a percent-encoded dot may or may not be decoded before connecting",
    ),
    (
        "pct-dot-upper",
        "https://gateway%2Epf.example/reference/sync",
        "same as %2e with upper-case hex digits",
    ),
    (
        "pct-letter",
        "https://%67ateway.pf.example/reference/sync",
        "a percent-encoded letter in the host decodes to a listed host or stays opaque",
    ),
    (
        "mixed-case-scheme",
        "HtTpS://gateway.pf.example/reference/sync",
        "the scheme check must be case-insensitive and agree with the real connection",
    ),
    (
        "mixed-case-host",
        "https://GaTeWaY.pf.example/reference/sync",
        "host names are case-insensitive; the pool host is the lower-cased one",
    ),
    (
        "trailing-dot",
        "https://gateway.pf.example./reference/sync",
        "the absolute form is a different string than the listed host",
    ),
    (
        "ipv6-literal",
        "https://[::1]/reference/sync",
        "a bracketed IPv6 literal must never match a listed name",
    ),
    (
        "ipv6-mapped",
        "https://[::ffff:7f00:1]/reference/sync",
        "an IPv4-mapped IPv6 literal is another way to name a loopback target",
    ),
    (
        "ipv4-leading-zero",
        "https://0127.0.0.1/reference/sync",
        "leading zeros are octal in some parsers and decimal in others",
    ),
    (
        "ipv4-decimal",
        "https://2130706433/reference/sync",
        "a single decimal integer is an IPv4 address in the libc resolver",
    ),
    (
        "ipv4-short",
        "https://127.1/reference/sync",
        "the short dotted form is also an IPv4 address in the libc resolver",
    ),
    (
        "listed-host-as-userinfo",
        "https://gateway.pf.example@evil.example/reference/sync",
        "the listed name is only userinfo; the connection goes to evil.example",
    ),
    (
        "listed-host-then-fragment-at",
        "https://gateway.pf.example#@evil.example/reference/sync",
        "after # the @ is fragment text; the connection goes to the listed host",
    ),
    (
        "listed-host-then-query-at",
        "https://gateway.pf.example?@evil.example/reference/sync",
        "after ? the @ is query text; the connection goes to the listed host",
    ),
    (
        "tab-inside-host",
        "https://gate\tway.pf.example/reference/sync",
        "urlsplit drops the tab and sees the listed host; requests does not drop it",
    ),
    (
        "newline-inside-host",
        "https://gate\nway.pf.example/reference/sync",
        "urlsplit drops the newline and sees the listed host; requests does not drop it",
    ),
    (
        "backslash-userinfo",
        r"https://evil.example\@gateway.pf.example/reference/sync",
        "urlsplit sees the listed host; requests connects to evil.example (the H1 bypass)",
    ),
]
ORACLE_PARAMS = [pytest.param(url, why, id=name) for name, url, why in ORACLE_TABLE]


def authorized_calls(net):
    """The endpoint calls that carried a bearer credential."""
    return [call for call in net.calls if call.header("Authorization")]


@pytest.mark.parametrize("mode", ["single", "direct"])
@pytest.mark.parametrize("url,why", ORACLE_PARAMS)
def test_oracle_no_token_unless_the_real_connection_host_is_listed(network, url, why, mode):
    """A token is minted or sent only if the pool host requests would use is exactly listed."""
    if mode == "single":
        HTTPExecutor().execute_single_endpoint(0, pf_endpoint(url=url))
    else:
        config = EndpointConfig(
            url=url, method="POST", auth={"type": "google_oidc", "audience": AUDIENCE}
        )
        try:
            HTTPExecutor().execute_request(config)
        except (requests.exceptions.RequestException, ValueError):
            pass  # a refusal is acceptable; only what was minted or sent matters
    if connection_host(url) not in ALLOWED_HOSTS:
        assert network.mints == [], why
        assert network.metadata_calls == [], why
    for call in authorized_calls(network):
        assert connection_host(call.url) in ALLOWED_HOSTS, why
        assert parser_host(call.url) in ALLOWED_HOSTS, why


REFUSED_PARAMS = [
    pytest.param(url, why, id=name)
    for name, url, why in ORACLE_TABLE
    if connection_host(url) not in ALLOWED_HOSTS
]


@pytest.mark.parametrize("url,why", REFUSED_PARAMS)
def test_oracle_a_refused_host_is_a_permanent_error_without_any_request(network, url, why):
    """When the real host is not listed the endpoint is one final error and nothing is sent."""
    status, result = HTTPExecutor().execute_single_endpoint(0, pf_endpoint(url=url))
    assert status == ExecutionStatus.ERROR, why
    assert result.retryable is False, why
    assert_nothing_sent(network)


def test_oracle_mutation_self_check_the_table_separates_urlsplit_from_the_real_parser():
    """The vulnerable alternative would accept URLs that the real connection sends elsewhere."""
    fooled = [
        name
        for name, url, _why in ORACLE_TABLE
        if vulnerable_host(url) in ALLOWED_HOSTS and connection_host(url) not in ALLOWED_HOSTS
    ]
    assert "backslash-userinfo" in fooled
    agreeing = [
        name
        for name, url, _why in ORACLE_TABLE
        if vulnerable_host(url) == connection_host(url)
    ]
    assert agreeing, "the table must also hold entries where both parsers agree"
