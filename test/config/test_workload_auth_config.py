"""
Tests that the ENDPOINTS loader resolves ${PF_WORKLOAD_AUDIENCE} inside a typed auth block.

These guard behavior 8 of IMP-029: the existing template mechanism needs no change for the
new `auth` block, and an undefined variable still fails loudly.
"""

import json

import pytest

from src.config import EndpointsLoader, load_endpoints_from_env

AUDIENCE = "https://gateway.pf.example/_workload"


def _endpoints_json():
    return json.dumps(
        [
            {
                "url": "https://gateway.pf.example/reference/sync",
                "method": "POST",
                "auth": {"type": "google_oidc", "audience": "${PF_WORKLOAD_AUDIENCE}"},
                "timeout": 270,
                "max_attempts": 1,
            }
        ]
    )


def test_audience_template_is_resolved_inside_the_auth_block(monkeypatch):
    """The loader substitutes the audience and leaves every other field untouched."""
    monkeypatch.setenv("PF_WORKLOAD_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("ENDPOINTS", _endpoints_json())
    endpoints = load_endpoints_from_env()
    assert endpoints == [
        {
            "url": "https://gateway.pf.example/reference/sync",
            "method": "POST",
            "auth": {"type": "google_oidc", "audience": AUDIENCE},
            "timeout": 270,
            "max_attempts": 1,
        }
    ]


def test_undefined_audience_variable_fails_loudly(monkeypatch):
    """A missing PF_WORKLOAD_AUDIENCE is a ConfigurationError, never an empty audience."""
    monkeypatch.delenv("PF_WORKLOAD_AUDIENCE", raising=False)
    monkeypatch.setenv("ENDPOINTS", _endpoints_json())
    # Matched by class name: other suites re-execute src.config, which replaces the class object.
    with pytest.raises(Exception, match="PF_WORKLOAD_AUDIENCE") as exc_info:  # noqa: B017
        load_endpoints_from_env()
    assert type(exc_info.value).__name__ == "ConfigurationError"


def test_endpoint_with_auth_block_still_validates(monkeypatch):
    """An endpoint dict carrying the auth block is a valid endpoint for the loader."""
    monkeypatch.setenv("PF_WORKLOAD_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("ENDPOINTS", _endpoints_json())
    endpoint = load_endpoints_from_env()[0]
    assert EndpointsLoader.validate_endpoint(endpoint) is True


def test_deploy_workflow_pins_runtime_service_account_and_todoist_single_attempt():
    """deploy.yml keeps the explicit runtime service account and one Todoist attempt."""
    with open(".github/workflows/deploy.yml", encoding="utf-8") as handle:
        text = handle.read()
    assert (
        '--service-account="gcp-scheduler-runner@${{ env.PROJECT_ID }}.iam.gserviceaccount.com"'
        in text
    )
    todoist = text.split('"url": "https://gcp-todoist-runner', 1)[1].split("}, {", 1)[0]
    assert '"max_attempts": 1' in todoist


def test_deploy_workflow_calls_the_billing_report_with_a_workload_token():
    """The billing report endpoint is workload-authenticated, one attempt, 120 s."""
    with open(".github/workflows/deploy.yml", encoding="utf-8") as handle:
        text = handle.read()
    raw = text.split("ENDPOINTS: '", 1)[1].split("'\n", 1)[0]
    endpoints = json.loads(raw)
    reference = next(e for e in endpoints if e["url"].endswith("/reference/sync"))
    (billing,) = [e for e in endpoints if e["url"].endswith("/billing/reports/daily")]
    assert billing["url"].split("/")[2] == reference["url"].split("/")[2]
    assert billing["method"] == "POST"
    assert billing["auth"] == reference["auth"]
    assert billing["auth"]["audience"] == "${PF_WORKLOAD_AUDIENCE}"
    assert billing["max_attempts"] == 1
    assert billing["timeout"] == 120
    assert "headers" not in billing
