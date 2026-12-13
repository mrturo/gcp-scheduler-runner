"""Data models and constants for the application.

This module defines core data structures and constants used across the application.
Follows Single Responsibility Principle (SRP) - handles only data structures.
"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional


class ExecutionStatus(Enum):
    """Enum for execution status classification."""

    SUCCESS = "success"
    WARNING = "warning"
    ERROR = "error"


class HTTPMethod(Enum):
    """Supported HTTP methods."""

    GET = "GET"
    POST = "POST"
    PUT = "PUT"
    DELETE = "DELETE"
    PATCH = "PATCH"


@dataclass
class EndpointConfig:  # pylint: disable=too-many-instance-attributes
    """Configuration for a single endpoint execution.
    Supports both simple URL strings and full cURL-like configuration.
    """

    url: str
    method: str = "POST"
    headers: Dict[str, str] = field(default_factory=dict)
    body: Optional[Any] = None
    json_data: Optional[Dict] = None
    params: Dict[str, str] = field(default_factory=dict)
    timeout: int = 30
    # Optional typed authentication block, validated when the request is built. It holds
    # configuration only (type and audience); a minted token is never stored here.
    auth: Optional[Any] = None
    # Optional per-endpoint cap on total attempts (it can only lower the global default).
    max_attempts: Optional[Any] = None

    @classmethod
    def from_config(cls, config):
        """
        Create EndpointConfig from various input formats.
        Args:
            config: String URL or dict configuration
        Returns:
            EndpointConfig instance
        """
        if isinstance(config, str):
            return cls(url=config, method="POST")
        if isinstance(config, dict):
            method = config.get("method", "POST")
            if not isinstance(method, str):
                raise ValueError("Invalid endpoint configuration: method must be a string")
            return cls(
                url=config.get("url"),
                method=method.upper(),
                # headers: null means no headers, as before.
                headers={} if config.get("headers") is None else config["headers"],
                body=config.get("body"),
                json_data=config.get("json"),
                params=config.get("params", {}),
                timeout=config.get("timeout", 30),
                auth=config.get("auth"),
                max_attempts=config.get("max_attempts"),
            )
        raise ValueError(f"Invalid endpoint configuration type: {type(config)}")


@dataclass
class ExecutionResult:  # pylint: disable=too-many-instance-attributes
    """Result of a single endpoint execution."""

    endpoint: str
    method: str
    status_code: int
    response: Any
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())
    error: Optional[str] = None
    status: ExecutionStatus = ExecutionStatus.SUCCESS
    attempts: int = field(default=1)
    # X-Request-ID sent on every attempt of this endpoint execution (a lowercase UUIDv4).
    request_id: Optional[str] = None
    # False for permanent configuration errors: retrying them cannot succeed.
    retryable: bool = field(default=True, repr=False)
    # Position of the endpoint in the list it was executed from (not serialized).
    index: Optional[int] = field(default=None, repr=False)

    def to_dict(self) -> Dict:
        """Convert to dictionary representation."""
        result = {
            "endpoint": self.endpoint,
            "method": self.method,
            "status_code": self.status_code,
            "response": self.response,
            "timestamp": self.timestamp,
            "attempts": self.attempts,
        }
        if self.request_id:
            result["request_id"] = self.request_id
        if self.error:
            result["error"] = self.error
        return result

    @classmethod
    def from_error(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        cls,
        endpoint: str,
        error_message: str,
        request_id: Optional[str] = None,
        retryable: bool = True,
        index: Optional[int] = None,
    ):
        """Create error result."""
        return cls(
            endpoint=endpoint,
            method="UNKNOWN",
            status_code=0,
            response=None,
            error=error_message,
            status=ExecutionStatus.ERROR,
            request_id=request_id,
            retryable=retryable,
            index=index,
        )

    @classmethod
    def from_response(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        cls,
        endpoint: str,
        method: str,
        response,
        request_id: Optional[str] = None,
        index: Optional[int] = None,
    ):
        """
        Create result from HTTP response.
        Args:
            endpoint: Endpoint URL
            method: HTTP method used
            response: requests.Response object
            request_id: X-Request-ID sent with the request
        Returns:
            ExecutionResult with appropriate status classification
        """
        try:
            response_data = response.json()
        except (ValueError, Exception):  # pylint: disable=broad-except
            response_data = response.text
        status = cls._classify_status(response.status_code)
        error = None if status != ExecutionStatus.ERROR else f"HTTP {response.status_code}"
        return cls(
            endpoint=endpoint,
            method=method,
            status_code=response.status_code,
            response=response_data,
            status=status,
            error=error,
            request_id=request_id,
            index=index,
        )

    @staticmethod
    def _classify_status(status_code: int) -> ExecutionStatus:
        """
        Classify HTTP status code into execution status.
        Args:
            status_code: HTTP status code
        Returns:
            ExecutionStatus enum value
        """
        if status_code == 207:
            return ExecutionStatus.WARNING
        if 200 <= status_code < 300:
            return ExecutionStatus.SUCCESS
        return ExecutionStatus.ERROR


@dataclass
class ExecutionSummaryBase:
    """Base summary for multiple endpoint executions (max 7 attributes)."""

    total_endpoints: int
    successful: int
    warnings: int
    failed: int
    results: List[Dict] = field(default_factory=list)
    details: Dict[str, List[Dict]] = field(default_factory=lambda: {"warnings": [], "errors": []})
    execution_mode: str = "sequential"


@dataclass
class ExecutionSummary(ExecutionSummaryBase):
    """Summary of multiple endpoint executions (extended)."""

    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())
    email_notification: Dict = field(default_factory=dict)

    @property
    def success(self) -> bool:
        """Check if execution was completely successful."""
        return self.failed == 0

    @property
    def has_errors(self) -> bool:
        """Check if execution has errors."""
        return self.failed > 0

    @property
    def has_warnings(self) -> bool:
        """Check if execution has warnings."""
        return self.warnings > 0

    def get_http_status(self) -> int:
        """
        Determine appropriate HTTP status code for the execution.
        Returns:
            500 if all endpoints failed, 207 if warnings, 200 if success
        """
        if self.failed == self.total_endpoints and self.total_endpoints > 0:
            return 500
        if self.has_errors:
            return 207 if self.has_warnings else 500
        if self.has_warnings:
            return 207
        return 200

    def to_dict(self) -> Dict:
        """Convert to dictionary representation."""
        return {
            "success": self.success,
            "total_endpoints": self.total_endpoints,
            "successful": self.successful,
            "warnings": self.warnings,
            "failed": self.failed,
            "results": self.results,
            "details": self.details,
            "execution_mode": self.execution_mode,
            "timestamp": self.timestamp,
            "email_notification": self.email_notification,
        }


@dataclass
class EmailConfig:
    """Email notification configuration."""

    smtp_host: str
    smtp_port: int
    smtp_user: Optional[str]
    smtp_password: Optional[str]
    email_from: Optional[str]
    email_to: Optional[str]

    def is_configured(self) -> bool:
        """Check if email configuration is complete."""
        return all(
            [
                self.smtp_user,
                self.smtp_password,
                self.email_to,
                self.smtp_host,
                self.smtp_port,
            ]
        )


# Constants for email status
EMAIL_STATUS_SUCCESS = "✅ SUCCESS"
EMAIL_STATUS_WARNING = "⚠️ COMPLETED WITH WARNINGS"
EMAIL_STATUS_FAILED = "❌ FAILED"

# Color constants for email HTML
COLOR_SUCCESS = "#28a745"
COLOR_WARNING = "#ff9800"
COLOR_ERROR = "#dc3545"
