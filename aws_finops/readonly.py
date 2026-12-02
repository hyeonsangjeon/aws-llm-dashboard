"""Read-only AWS API enforcement and sensitive identifier redaction.

Zero third-party imports at module import time: ``boto3`` is imported lazily
only inside :func:`create_readonly_client` when constructing live AWS clients.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any


class ReadOnlyViolationError(PermissionError):
    """Raised when code attempts a disallowed or mutating AWS API call."""


ALLOWED_READ_ONLY_OPERATIONS: dict[str, frozenset[str]] = {
    "ec2": frozenset(
        {
            "describe_regions",
            "describe_instances",
            "describe_tags",
            "describe_volumes",
        }
    ),
    "rds": frozenset(
        {
            "describe_db_instances",
        }
    ),
    "lambda": frozenset(
        {
            "list_functions",
            "list_tags",
        }
    ),
    "s3": frozenset(
        {
            "list_buckets",
            "get_bucket_location",
            "get_bucket_tagging",
        }
    ),
    "cloudwatch": frozenset(
        {
            "get_metric_statistics",
            "list_metrics",
        }
    ),
    "ce": frozenset(
        {
            "get_cost_and_usage",
            "get_cost_and_usage_with_resources",
            "get_anomalies",
            "get_cost_forecast",
        }
    ),
    "bedrock": frozenset(
        {
            "list_foundation_models",
        }
    ),
    "bedrock-runtime": frozenset(
        {
            "invoke_model",
            "converse",
        }
    ),
    "sts": frozenset(
        {
            "get_caller_identity",
        }
    ),
}


class ReadOnlyClientProxy:
    """Proxy wrapping a boto3 client that strictly allows only allowlisted ops."""

    def __init__(self, client: Any, service_name: str) -> None:
        self._client = client
        self._service_name = service_name

    @property
    def service_name(self) -> str:
        """Return the AWS service name wrapped by this proxy."""
        return self._service_name

    @property
    def allowed_operations(self) -> frozenset[str]:
        """Return the frozenset of allowlisted operation names for this service."""
        return ALLOWED_READ_ONLY_OPERATIONS.get(self._service_name, frozenset())

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)

        allowed = ALLOWED_READ_ONLY_OPERATIONS.get(self._service_name, frozenset())

        if name == "get_paginator":
            def safe_get_paginator(operation_name: str) -> Any:
                if operation_name not in allowed:
                    raise ReadOnlyViolationError(
                        f"Blocked non-read-only AWS API call: {self._service_name}.{operation_name}"
                    )
                return self._client.get_paginator(operation_name)

            return safe_get_paginator

        if name in allowed:
            return getattr(self._client, name)

        raise ReadOnlyViolationError(
            f"Blocked non-read-only AWS API call: {self._service_name}.{name}"
        )

    def __repr__(self) -> str:
        return f"ReadOnlyClientProxy(service_name={self._service_name!r})"


def create_readonly_client(
    service_name: str,
    region_name: str | None = None,
    session: Any = None,
) -> ReadOnlyClientProxy:
    """Create a boto3 client wrapped in :class:`ReadOnlyClientProxy`.

    ``boto3`` is imported lazily so mock-mode CLI and MCP server workflows run
    with pure Python stdlib.
    """
    if service_name not in ALLOWED_READ_ONLY_OPERATIONS:
        raise ReadOnlyViolationError(
            f"Blocked unsupported or non-read-only AWS service: {service_name}"
        )

    client_kwargs: dict[str, Any] = {}
    if region_name:
        client_kwargs["region_name"] = region_name

    if session is not None:
        client = session.client(service_name, **client_kwargs)
    else:
        import boto3  # Lazy import: never loaded in --mock mode.

        client = boto3.client(service_name, **client_kwargs)

    return ReadOnlyClientProxy(client, service_name)


_ARN_ACCOUNT_RE = re.compile(r"(arn:aws[\w-]*:[^:\s\"']+:[^:\s\"']*:)\d{12}(:)")
_ACCESS_KEY_RE = re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b")
_RDS_ENDPOINT_RE = re.compile(
    r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+\.rds\.amazonaws\.com",
    re.IGNORECASE,
)
_RESOURCE_ID_RE = re.compile(r"\b(i|vpc|subnet|vol|eni)-([0-9a-fA-F]{5,17})\b")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_STANDALONE_12_DIGIT_RE = re.compile(r"^\d{12}$")
_INLINE_12_DIGIT_RE = re.compile(r"\b\d{12}\b")

_ACCOUNT_KEYS = frozenset({"account", "account_id", "owner_id", "aws_account"})
_IP_KEYS = frozenset({"private_ip", "public_ip"})


def _mask_resource_id(match: re.Match[str]) -> str:
    prefix, suffix = match.group(1), match.group(2)
    return f"{prefix}-****{suffix[-4:]}"


def _mask_ipv4(match: re.Match[str]) -> str:
    parts = match.group(0).split(".")
    if all(0 <= int(part) <= 255 for part in parts):
        return "[REDACTED_IP]"
    return match.group(0)


def _redact_string_patterns(text: str) -> str:
    redacted = _ARN_ACCOUNT_RE.sub(r"\g<1>************\g<2>", text)
    redacted = _ACCESS_KEY_RE.sub(r"\1****************", redacted)
    redacted = _RDS_ENDPOINT_RE.sub("***-redacted.rds.amazonaws.com", redacted)
    redacted = _RESOURCE_ID_RE.sub(_mask_resource_id, redacted)
    redacted = _IPV4_RE.sub(_mask_ipv4, redacted)
    if _STANDALONE_12_DIGIT_RE.fullmatch(redacted.strip()):
        return "************"
    return redacted


def _redact_string(text: str) -> str:
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            return json.dumps(_redact_value(parsed), ensure_ascii=False)
    return _redact_string_patterns(text)


def _redact_account_field(value: Any) -> Any:
    if value is None or value == "" or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return "************"
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return value
        if " " in stripped:
            redacted = _redact_string(value)
            return _INLINE_12_DIGIT_RE.sub("************", redacted)
        return "************"
    return _redact_value(value)


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return _redact_string(value)
    if isinstance(value, dict):
        result: dict[Any, Any] = {}
        for key, item in value.items():
            key_lower = key.lower() if isinstance(key, str) else ""
            new_key = _redact_string_patterns(key) if isinstance(key, str) else copy.deepcopy(key)

            if key_lower in _ACCOUNT_KEYS:
                result[new_key] = _redact_account_field(item)
            elif key_lower in _IP_KEYS and isinstance(item, str) and item.strip():
                result[new_key] = "[REDACTED_IP]"
            elif (
                key_lower == "endpoint"
                and isinstance(item, str)
                and ".rds.amazonaws.com" in item.lower()
            ):
                result[new_key] = "***-redacted.rds.amazonaws.com"
            else:
                result[new_key] = _redact_value(item)
        return result
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(item) for item in value)
    if isinstance(value, set):
        return {_redact_value(item) for item in value}
    return copy.deepcopy(value)


def redact_sensitive(data: Any, enabled: bool = True) -> Any:
    """Return a copy of ``data`` with sensitive AWS identifiers masked.

    Does not mutate ``data``. When ``enabled`` is ``False``, returns an
    unmodified deep copy.
    """
    if not enabled:
        return copy.deepcopy(data)
    return _redact_value(data)


__all__: list[str] = [
    "ALLOWED_READ_ONLY_OPERATIONS",
    "ReadOnlyClientProxy",
    "ReadOnlyViolationError",
    "create_readonly_client",
    "redact_sensitive",
]
