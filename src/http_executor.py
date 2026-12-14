"""HTTP request executor module.

This module handles HTTP request execution with support for parallel and sequential modes.
Follows Single Responsibility Principle (SRP) - handles only HTTP execution logic.

Endpoints may opt in to outbound workload authentication with a typed ``auth`` block
(``{"type": "google_oidc", "audience": "..."}``): the runner then mints a short-lived
Google identity token from the metadata server for every attempt and sends it as a Bearer
credential. The token is never stored, logged, or included in results or reports.
"""

import json
import math
import os
import re
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed  # pylint: disable=E0611
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import requests
import urllib3

from src.models import EndpointConfig, ExecutionResult, ExecutionStatus, HTTPMethod

# Maximum seconds to spend on retry cycles, matching Cloud Scheduler's attempt deadline.
_RETRY_ATTEMPT_DEADLINE_SECONDS = 300.0

# Responses that retrying cannot fix: the credential or the authorization is rejected.
_PERMANENT_STATUS_CODES = (401, 403)

_METADATA_IDENTITY_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity"
)
_METADATA_TIMEOUT_SECONDS = 5
_TOKEN_UNAVAILABLE = "workload token unavailable"
_AUTH_TYPE_GOOGLE_OIDC = "google_oidc"
_CREDENTIAL_HEADERS = ("authorization", "proxy-authorization", "x-api-key")
# With auth, only these header names may be configured (exact names, any case): everything
# else could be used to redirect or impersonate the call that carries the token.
_AUTH_ALLOWED_HEADERS = ("content-type", "accept")
_SUPPORTED_METHODS = tuple(method.value for method in HTTPMethod)
# Errors that name a bad configured value: retrying cannot fix them.
_PERMANENT_REQUEST_ERRORS = (
    requests.exceptions.InvalidHeader,
    requests.exceptions.InvalidURL,
    requests.exceptions.InvalidSchema,
    requests.exceptions.MissingSchema,
)
_REQUEST_ID_HEADER = "X-Request-ID"
_TOKEN_SHAPE = re.compile(r"[A-Za-z0-9._~+/=-]+")
# Whitespace, control characters and backslashes make parsers disagree about the host.
_UNSAFE_URL_CHARS = re.compile(r"[\x00-\x20\x7f\\]")
_TOKEN_PORTS = (None, 443)


class WorkloadConfigError(ValueError):
    """Permanent endpoint configuration error: the request is never sent and never retried."""


class WorkloadTokenError(requests.exceptions.RequestException):
    """The workload identity token could not be minted. Carries no token or cause text."""


def _allowed_token_hosts() -> List[str]:
    """Return the hosts allowed to receive a workload token (WORKLOAD_TOKEN_HOSTS)."""
    raw = os.environ.get("WORKLOAD_TOKEN_HOSTS", "")
    return [host.strip().lower() for host in raw.split(",") if host.strip()]


def _header_names(headers) -> List[str]:
    """Return the configured header names, lowercased."""
    return [str(name).lower() for name in (headers or {})]


def _audience_is_configured(audience) -> bool:
    """Return True when audience is exactly the configured PF_WORKLOAD_AUDIENCE."""
    configured = os.environ.get("PF_WORKLOAD_AUDIENCE", "")
    return bool(configured) and audience == configured


def _safe_endpoint(url, index: int) -> str:
    """Return a printable name for url without userinfo, query or fragment.

    Falls back to ``endpoint_<index>`` when the URL cannot be shown safely. The name is
    what results, output and logs carry for a failed endpoint, so it never holds a value
    a caller put in the userinfo or the query of the URL.
    """
    try:
        parts = urlsplit(url)
        host = parts.netloc.rpartition("@")[2]
        if parts.scheme and host:
            return f"{parts.scheme}://{host}{parts.path}"
    except (AttributeError, TypeError, ValueError):
        pass
    return f"endpoint_{index}"


def _timeout_is_valid(timeout, wants_token: bool) -> bool:
    """Return True for a finite positive number; ``None`` (no deadline) only without auth."""
    if timeout is None:
        return not wants_token
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        return False
    try:
        return math.isfinite(timeout) and timeout > 0
    except OverflowError:
        return False


def _json_is_valid(value) -> bool:
    """Return True when value is None or an object that serializes to strict JSON."""
    if value is None:
        return True
    if not isinstance(value, dict):
        return False
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError, OverflowError, RecursionError):
        return False
    return True


def _body_is_valid(body) -> bool:
    """Return True for no body, text, bytes, or an object that serializes to JSON."""
    if isinstance(body, dict):
        return _json_is_valid(body)
    return body is None or isinstance(body, (str, bytes))


def _auth_headers_are_valid(names) -> bool:
    """Return True when every configured header name is allowed together with auth."""
    return all(isinstance(name, str) and name.lower() in _AUTH_ALLOWED_HEADERS for name in names)


def _is_valid_attempt_cap(value) -> bool:
    """Return True when value is a positive integer usable as a per-endpoint cap."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _check_token_target(url) -> None:
    """Raise WorkloadConfigError unless url may receive a workload token.

    The host is taken from the parser that ``requests`` really uses (prepare_url, then
    urllib3), never from urllib.parse, so the checked host is the host that is contacted.
    Only https, port 443, no userinfo, and a host in WORKLOAD_TOKEN_HOSTS pass.
    """
    message = "workload token is not allowed for this endpoint"
    if not isinstance(url, str) or _UNSAFE_URL_CHARS.search(url):
        raise WorkloadConfigError(f"Invalid endpoint configuration: {message}")
    prepared = requests.models.PreparedRequest()
    try:
        prepared.prepare_url(url, None)
        target = urllib3.util.parse_url(prepared.url or "")
    except (requests.exceptions.RequestException, ValueError, UnicodeError) as exc:
        raise WorkloadConfigError(f"Invalid endpoint configuration: {message}") from exc
    if (
        target.scheme != "https"
        or target.auth is not None
        or target.port not in _TOKEN_PORTS
        or (target.host or "") not in _allowed_token_hosts()
    ):
        raise WorkloadConfigError(f"Invalid endpoint configuration: {message}")


def _validate_endpoint(endpoint_config: EndpointConfig) -> None:
    """Raise WorkloadConfigError when the endpoint configuration is not acceptable.

    Total: any input type yields WorkloadConfigError, never another exception. Messages
    name the problem only, never a configured value (a header may hold a secret).
    """
    auth = endpoint_config.auth
    wants_token = auth is not None
    auth_is_dict = isinstance(auth, dict)
    auth_dict: Dict[str, Any] = auth if isinstance(auth, dict) else {}
    audience = auth_dict.get("audience")
    headers_ok = isinstance(endpoint_config.headers, dict)
    names = _header_names(endpoint_config.headers) if headers_ok else []
    raw_names = list(endpoint_config.headers) if headers_ok else []
    checks = [
        (
            not isinstance(endpoint_config.url, str) or not endpoint_config.url,
            "url must be a string",
        ),
        (not headers_ok, "headers must be an object"),
        (_REQUEST_ID_HEADER.lower() in names, "X-Request-ID is generated by the runner"),
        (
            endpoint_config.max_attempts is not None
            and not _is_valid_attempt_cap(endpoint_config.max_attempts),
            "max_attempts must be a positive integer",
        ),
        (
            wants_token and (not auth_is_dict or auth_dict.get("type") != _AUTH_TYPE_GOOGLE_OIDC),
            "unsupported auth type",
        ),
        (
            wants_token and not (isinstance(audience, str) and audience),
            "auth audience must be a non-empty string",
        ),
        (
            wants_token and isinstance(audience, str) and not _audience_is_configured(audience),
            "auth audience is not the configured one",
        ),
        (
            wants_token and any(name in names for name in _CREDENTIAL_HEADERS),
            "credential headers cannot be combined with auth",
        ),
        (
            wants_token and not _auth_headers_are_valid(raw_names),
            "only Content-Type and Accept headers can be combined with auth",
        ),
        (endpoint_config.method not in _SUPPORTED_METHODS, "unsupported method"),
        (
            not (endpoint_config.params is None or isinstance(endpoint_config.params, dict)),
            "params must be an object",
        ),
        (not _body_is_valid(endpoint_config.body), "body must be text, bytes or an object"),
        (not _json_is_valid(endpoint_config.json_data), "json must be a serializable object"),
        (
            not _timeout_is_valid(endpoint_config.timeout, wants_token),
            "timeout must be a positive number",
        ),
    ]
    problems = [message for failed, message in checks if failed]
    if problems:
        raise WorkloadConfigError(f"Invalid endpoint configuration: {problems[0]}")
    if wants_token:
        _check_token_target(endpoint_config.url)


def _mint_workload_token(audience: str) -> str:
    """Mint a Google identity token for audience from the metadata server.

    Raises WorkloadTokenError with a fixed message on any failure: the underlying
    exception text and any response body are deliberately dropped.
    """
    token = ""
    try:
        response = requests.get(
            _METADATA_IDENTITY_URL,
            params={"audience": audience, "format": "full"},
            headers={"Metadata-Flavor": "Google"},
            timeout=_METADATA_TIMEOUT_SECONDS,
        )
        body = response.text.strip() if response.status_code == 200 else ""
        if _TOKEN_SHAPE.fullmatch(body):
            token = body
    except requests.exceptions.RequestException:
        token = ""
    if not token:
        raise WorkloadTokenError(_TOKEN_UNAVAILABLE)
    return token


class HTTPExecutor:
    """Executes HTTP requests to configured endpoints.
    Supports both parallel (ThreadPoolExecutor) and sequential execution modes.
    Follows Strategy Pattern for execution strategies.
    """

    def __init__(self, max_workers: int = 10, allow_auth: bool = True):
        """
        Initialize HTTP executor.
        Args:
            max_workers: Maximum number of parallel workers for ThreadPoolExecutor
            allow_auth: False when the endpoints come from a caller: an ``auth`` block
                is then refused, so a caller cannot make the runner mint a token. The
                default (True) is for configured endpoints only: any code that executes
                endpoints supplied by a caller must pass False.
        """
        self.max_workers = max_workers
        self.allow_auth = allow_auth

    def execute_request(
        self, endpoint_config: EndpointConfig, default_payload=None
    ) -> requests.Response:
        """
        Execute a single HTTP request.
        Args:
            endpoint_config: EndpointConfig with request parameters (already validated)
            default_payload: Default payload if no body is specified
        Returns:
            requests.Response object
        Raises:
            WorkloadTokenError: a workload token was required and could not be minted
        """
        # A request payload is never sent to an endpoint that carries a workload token.
        if endpoint_config.auth is not None:
            default_payload = None
        # Determine payload source: prefer json_data, then body, then default_payload
        if endpoint_config.json_data is not None:
            payload = endpoint_config.json_data
        elif endpoint_config.body is not None:
            payload = endpoint_config.body
        else:
            payload = default_payload
        # Assign to json or data based on payload type
        json_data = None
        data = None
        if isinstance(payload, dict):
            json_data = payload
        elif payload is not None:
            data = payload
        headers = dict(endpoint_config.headers)
        extra: Dict[str, Any] = {}
        if endpoint_config.auth is not None:
            auth = endpoint_config.auth
            if not isinstance(auth, dict) or not _audience_is_configured(auth.get("audience")):
                raise WorkloadConfigError("Invalid endpoint configuration: unsupported auth type")
            _check_token_target(endpoint_config.url)
            token = _mint_workload_token(endpoint_config.auth["audience"])
            headers["Authorization"] = f"Bearer {token}"
            # A token must never follow a redirect to another host.
            extra["allow_redirects"] = False
        return requests.request(
            endpoint_config.method,
            endpoint_config.url,
            headers=headers,
            params=endpoint_config.params,
            timeout=endpoint_config.timeout,
            json=json_data,
            data=data,
            **extra,
        )

    def execute_single_endpoint(  # pylint: disable=too-many-locals
        self,
        endpoint_idx: int,
        endpoint_config_raw,
        default_payload=None,
        request_id: Optional[str] = None,
    ) -> Tuple[ExecutionStatus, ExecutionResult]:
        """
        Execute a single endpoint and return status and result.
        Args:
            endpoint_idx: Index of the endpoint in the list
            endpoint_config_raw: Raw endpoint configuration (string or dict)
            default_payload: Default payload for requests without body
            request_id: X-Request-ID to reuse (a retry); a new UUIDv4 when omitted
        Returns:
            Tuple of (ExecutionStatus, ExecutionResult)
        """
        endpoint_name = None
        location = ""
        request_id = request_id or str(uuid.uuid4())
        try:
            # Parse endpoint configuration
            try:
                endpoint_config = EndpointConfig.from_config(endpoint_config_raw)
            except ValueError as exc:
                raise WorkloadConfigError(str(exc)) from exc
            endpoint_name = _safe_endpoint(endpoint_config.url, endpoint_idx)
            print(f"Executing: {endpoint_name} (request_id={request_id})")
            if not self.allow_auth and endpoint_config.auth is not None:
                raise WorkloadConfigError(
                    "Invalid endpoint configuration: auth is not accepted from the request"
                )
            # Validate the configuration as written, before the runner adds its own headers.
            _validate_endpoint(endpoint_config)
            endpoint_config.headers = {**endpoint_config.headers, _REQUEST_ID_HEADER: request_id}
            response = self.execute_request(endpoint_config, default_payload)
            # Create result from response
            result = ExecutionResult.from_response(
                endpoint_name,
                endpoint_config.method,
                response,
                request_id=request_id,
                index=endpoint_idx,
            )
            print(f"Completed: {endpoint_name} - Status: {response.status_code}")
            return (result.status, result)
        except (WorkloadConfigError, WorkloadTokenError) as exc:
            # These messages name the problem only and never hold a configured value.
            message, retryable = str(exc), isinstance(exc, WorkloadTokenError)
        except requests.exceptions.RequestException as exc:
            # The text of a requests error may quote a header value or the URL: keep the class.
            message = f"Request failed ({type(exc).__name__})"
            retryable = not isinstance(exc, _PERMANENT_REQUEST_ERRORS)
        except Exception as exc:  # pylint: disable=broad-except
            message, retryable = f"Unexpected error ({type(exc).__name__})", False
            frame = traceback.extract_tb(exc.__traceback__)[-1]
            # Where it happened helps to find a real bug; the exception text is never printed.
            location = f" at {os.path.basename(frame.filename)}:{frame.lineno}"
        name = endpoint_name or f"endpoint_{endpoint_idx}"
        print(f"Error on {name}: {message}{location} (request_id={request_id})")
        error_result = ExecutionResult.from_error(
            name, message, request_id=request_id, retryable=retryable, index=endpoint_idx
        )
        return (ExecutionStatus.ERROR, error_result)

    def execute_parallel(
        self,
        endpoints: List,
        default_payload=None,
        request_ids: Optional[List[str]] = None,
    ) -> Tuple[List[ExecutionResult], List[ExecutionResult], List[ExecutionResult]]:
        """
        Execute endpoints in parallel using ThreadPoolExecutor.
        Args:
            endpoints: List of endpoint configurations
            default_payload: Default payload for endpoints without body
            request_ids: Optional X-Request-ID per endpoint (reused on retries)
        Returns:
            Tuple of (successes, warnings, errors) as lists of ExecutionResult
        """
        results = []
        warnings = []
        errors = []
        print(f"🚀 Execution mode: PARALLEL (max_workers={self.max_workers})")
        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            # Submit all tasks
            future_to_idx = {
                executor.submit(
                    self.execute_single_endpoint,
                    idx,
                    config,
                    default_payload,
                    request_ids[idx] if request_ids else None,
                ): idx
                for idx, config in enumerate(endpoints)
            }
            # Collect results as they complete
            for future in as_completed(future_to_idx):
                status, result = future.result()
                if status == ExecutionStatus.SUCCESS:
                    results.append(result)
                elif status == ExecutionStatus.WARNING:
                    warnings.append(result)
                else:  # ERROR
                    errors.append(result)
        return results, warnings, errors

    def execute_sequential(
        self,
        endpoints: List,
        default_payload=None,
        request_ids: Optional[List[str]] = None,
    ) -> Tuple[List[ExecutionResult], List[ExecutionResult], List[ExecutionResult]]:
        """
        Execute endpoints sequentially (one by one).
        Args:
            endpoints: List of endpoint configurations
            default_payload: Default payload for endpoints without body
            request_ids: Optional X-Request-ID per endpoint (reused on retries)
        Returns:
            Tuple of (successes, warnings, errors) as lists of ExecutionResult
        """
        results = []
        warnings = []
        errors = []
        print("🔄 Execution mode: SEQUENTIAL")
        for endpoint_idx, endpoint_config in enumerate(endpoints):
            status, result = self.execute_single_endpoint(
                endpoint_idx,
                endpoint_config,
                default_payload,
                request_ids[endpoint_idx] if request_ids else None,
            )
            if status == ExecutionStatus.SUCCESS:
                results.append(result)
            elif status == ExecutionStatus.WARNING:
                warnings.append(result)
            else:  # ERROR
                errors.append(result)
        return results, warnings, errors

    def execute(
        self,
        endpoints: List,
        parallel: bool = True,
        default_payload=None,
        request_ids: Optional[List[str]] = None,
    ) -> Tuple[List[ExecutionResult], List[ExecutionResult], List[ExecutionResult]]:
        """
        Execute endpoints in parallel or sequential mode.
        Args:
            endpoints: List of endpoint configurations
            parallel: If True, execute in parallel; otherwise sequential
            default_payload: Default payload for endpoints without body
            request_ids: Optional X-Request-ID per endpoint (reused on retries)
        Returns:
            Tuple of (successes, warnings, errors) as lists of ExecutionResult
        """
        # Use sequential mode for single endpoint or if parallel is disabled
        if not parallel or len(endpoints) <= 1:
            return self.execute_sequential(endpoints, default_payload, request_ids)
        return self.execute_parallel(endpoints, default_payload, request_ids)

    def _partition_errors_for_retry(
        self,
        errors: List[ExecutionResult],
        pending_configs: List,
    ) -> Tuple[List, List[ExecutionResult], List[ExecutionResult]]:
        """
        Partition failed results into retriable configs and permanent errors.

        Each failed result carries the position of its endpoint in pending_configs, so
        endpoints that share a URL are never mixed up. Permanent configuration errors and
        401/403 responses are final: retrying a rejected credential or an invalid
        configuration cannot succeed.

        Args:
            errors: ERROR results from the latest execute() call
            pending_configs: Raw configs that were attempted in that call
        Returns:
            Tuple of (retriable_raw_configs, retriable_errors, permanent_errors)
        """
        retriable_configs: List = []
        retriable_errors: List[ExecutionResult] = []
        permanent_errors: List[ExecutionResult] = []

        # shortcut: results without a position (built outside execute_single_endpoint)
        # fall back to pairing by URL; the executor always sets index.
        unclaimed = {
            i: cfg for i, cfg in enumerate(pending_configs) if i not in {e.index for e in errors}
        }
        for error in errors:
            matched = self._config_for(error, pending_configs, unclaimed)
            if (
                matched is not None
                and error.retryable
                and error.status_code not in _PERMANENT_STATUS_CODES
            ):
                retriable_configs.append(matched)
                retriable_errors.append(error)
            else:
                permanent_errors.append(error)

        return retriable_configs, retriable_errors, permanent_errors

    @staticmethod
    def _config_for(error: ExecutionResult, pending_configs: List, unclaimed: dict):
        """Return the raw config behind error: by position, else first unclaimed same-URL one."""
        if error.index is not None:
            return pending_configs[error.index]
        for i, cfg in list(unclaimed.items()):
            if (
                isinstance(cfg, str)
                and cfg == error.endpoint
                or (isinstance(cfg, dict) and cfg.get("url") == error.endpoint)
            ):
                return unclaimed.pop(i)
        return None

    @staticmethod
    def _attempt_cap(raw_config, max_attempts: int) -> int:
        """Return the total attempts allowed for one endpoint.

        A per-endpoint ``max_attempts`` can only lower the global value.
        """
        configured = raw_config.get("max_attempts") if isinstance(raw_config, dict) else None
        if configured is not None and _is_valid_attempt_cap(configured):
            return min(max_attempts, configured)
        return max_attempts

    def execute_with_retry(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
        self,
        endpoints: List,
        parallel: bool = True,
        default_payload=None,
        max_attempts: int = 3,
        backoff_base_seconds: float = 2.0,
        backoff_max_seconds: float = 30.0,
    ) -> Tuple[List[ExecutionResult], List[ExecutionResult], List[ExecutionResult]]:
        """
        Execute endpoints with internal retry, limited only to endpoints that failed.

        Successful and warning endpoints are never re-executed. Only ERROR endpoints
        are retried up to max_attempts times total with exponential backoff between
        attempts; an endpoint's own ``max_attempts`` can lower that cap, and 401/403
        responses and invalid configurations are never retried. Every endpoint keeps
        one X-Request-ID across its attempts. Retries stop early if the elapsed time
        would exceed the Cloud Scheduler attempt-deadline budget
        (_RETRY_ATTEMPT_DEADLINE_SECONDS).

        Args:
            endpoints: List of endpoint configurations (strings or dicts)
            parallel: If True, execute in parallel; otherwise sequential
            default_payload: Default payload for endpoints without body
            max_attempts: Maximum total attempts per endpoint (1 = no retry)
            backoff_base_seconds: Base for exponential backoff in seconds
            backoff_max_seconds: Maximum backoff cap in seconds
        Returns:
            Tuple of (successes, warnings, errors) as lists of ExecutionResult
        """
        start_time = time.monotonic()
        all_results: List[ExecutionResult] = []
        all_warnings: List[ExecutionResult] = []
        final_errors: List[ExecutionResult] = []
        pending_configs = list(endpoints)
        pending_ids: Optional[List[str]] = None

        for attempt_num in range(1, max_attempts + 1):
            # The first pass generates the request IDs; retries reuse them.
            retry_ids = {} if pending_ids is None else {"request_ids": pending_ids}
            results, warnings, errors = self.execute(
                pending_configs, parallel, default_payload, **retry_ids
            )

            # Stamp the attempt number on every result from this pass
            for result in results:
                result.attempts = attempt_num
            for warning in warnings:
                warning.attempts = attempt_num

            all_results.extend(results)
            all_warnings.extend(warnings)

            if not errors:
                break  # all endpoints succeeded or warned — nothing to retry

            retriable_configs, retriable_errors, permanent_errors = (
                self._partition_errors_for_retry(errors, pending_configs)
            )
            for error in permanent_errors:
                error.attempts = attempt_num
            final_errors.extend(permanent_errors)

            # Endpoints that reached their own attempt cap are final as well.
            still_configs: List = []
            still_errors: List[ExecutionResult] = []
            for cfg, error in zip(retriable_configs, retriable_errors):
                error.attempts = attempt_num
                if attempt_num >= self._attempt_cap(cfg, max_attempts):
                    final_errors.append(error)
                else:
                    still_configs.append(cfg)
                    still_errors.append(error)
            retriable_configs, retriable_errors = still_configs, still_errors

            if not retriable_configs:
                break

            # Exponential backoff: base * 2^(attempt-1), capped at max
            backoff = min(backoff_base_seconds * (2 ** (attempt_num - 1)), backoff_max_seconds)

            # Respect the Cloud Scheduler attempt-deadline budget
            elapsed = time.monotonic() - start_time
            if elapsed + backoff >= _RETRY_ATTEMPT_DEADLINE_SECONDS:
                print(
                    f"⏱ Retry budget exhausted after {elapsed:.1f}s — "
                    f"stopping with {len(retriable_errors)} unresolved error(s)"
                )
                final_errors.extend(retriable_errors)
                break

            print(
                f"🔁 Retrying {len(retriable_configs)} failed endpoint(s) "
                f"(attempt {attempt_num + 1}/{max_attempts}, backoff={backoff:.1f}s)"
            )
            time.sleep(backoff)
            pending_configs = retriable_configs
            pending_ids = [error.request_id or "" for error in retriable_errors]

        return all_results, all_warnings, final_errors
