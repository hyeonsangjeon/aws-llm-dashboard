"""Tests for read-only AWS client proxy enforcement and sensitive data redaction."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from aws_finops.readonly import (
    ALLOWED_READ_ONLY_OPERATIONS,
    ReadOnlyClientProxy,
    ReadOnlyViolationError,
    create_readonly_client,
    redact_sensitive,
)


class DummyBotoClient:
    """Minimal boto3 client stand-in that records invoked method and paginator names."""

    def __init__(self) -> None:
        self.invocations: list[tuple[str, dict[str, Any]]] = []
        self.paginators: list[str] = []

    def get_paginator(self, operation_name: str) -> dict[str, str]:
        self.paginators.append(operation_name)
        return {"paginator_for": operation_name}

    def __getattr__(self, name: str) -> Any:
        def _call(**kwargs: Any) -> dict[str, Any]:
            self.invocations.append((name, kwargs))
            return {"operation": name, "kwargs": kwargs}

        return _call


class DummySession:
    """Fake boto3 session so ``create_readonly_client`` runs completely offline."""

    def __init__(self) -> None:
        self.created: list[tuple[str, dict[str, Any]]] = []

    def client(self, service_name: str, **kwargs: Any) -> DummyBotoClient:
        self.created.append((service_name, kwargs))
        return DummyBotoClient()


# --- ReadOnlyClientProxy tests ---


@pytest.mark.parametrize(
    ("service_name", "operation_name"),
    [
        (svc, op)
        for svc, ops in sorted(ALLOWED_READ_ONLY_OPERATIONS.items())
        for op in sorted(ops)
    ],
)
def test_readonly_proxy_allows_every_allowlisted_operation(
    service_name: str,
    operation_name: str,
) -> None:
    underlying = DummyBotoClient()
    proxy = ReadOnlyClientProxy(underlying, service_name)

    fn = getattr(proxy, operation_name)
    result = fn(Marker="test")
    assert result == {"operation": operation_name, "kwargs": {"Marker": "test"}}
    assert underlying.invocations == [(operation_name, {"Marker": "test"})]


def test_readonly_proxy_allows_read_only_paginator() -> None:
    underlying = DummyBotoClient()
    proxy = ReadOnlyClientProxy(underlying, "lambda")

    paginator = proxy.get_paginator("list_functions")
    assert paginator == {"paginator_for": "list_functions"}
    assert underlying.paginators == ["list_functions"]


@pytest.mark.parametrize(
    ("service_name", "blocked_op"),
    [
        ("ec2", "terminate_instances"),
        ("ec2", "stop_instances"),
        ("ec2", "run_instances"),
        ("s3", "delete_bucket"),
        ("s3", "put_object"),
        ("rds", "delete_db_instance"),
        ("lambda", "delete_function"),
        ("ce", "create_anomaly_monitor"),
        ("bedrock", "delete_custom_model"),
        ("iam", "list_users"),
        ("dynamodb", "scan"),
    ],
)
def test_readonly_proxy_blocks_mutating_and_unlisted_operations(
    service_name: str,
    blocked_op: str,
) -> None:
    underlying = DummyBotoClient()
    proxy = ReadOnlyClientProxy(underlying, service_name)

    assert issubclass(ReadOnlyViolationError, PermissionError)
    with pytest.raises(ReadOnlyViolationError, match=f"{service_name}\\.{blocked_op}"):
        getattr(proxy, blocked_op)
    assert underlying.invocations == []


def test_readonly_proxy_blocks_mutating_paginator() -> None:
    underlying = DummyBotoClient()
    proxy = ReadOnlyClientProxy(underlying, "lambda")

    with pytest.raises(ReadOnlyViolationError, match=r"lambda\.delete_function"):
        proxy.get_paginator("delete_function")
    assert underlying.paginators == []


@pytest.mark.parametrize("unsupported_service", ["iam", "dynamodb", "kms", "secretsmanager"])
def test_create_readonly_client_blocks_unsupported_services(unsupported_service: str) -> None:
    session = DummySession()
    with pytest.raises(ReadOnlyViolationError, match=unsupported_service):
        create_readonly_client(unsupported_service, session=session)
    assert session.created == []


def test_create_readonly_client_wraps_allowed_service_with_session() -> None:
    session = DummySession()
    proxy = create_readonly_client("ec2", region_name="us-west-2", session=session)

    assert isinstance(proxy, ReadOnlyClientProxy)
    assert proxy.service_name == "ec2"
    assert session.created == [("ec2", {"region_name": "us-west-2"})]
    assert proxy.describe_instances()["operation"] == "describe_instances"


# --- redact_sensitive tests ---


def test_redact_masks_accounts_arns_keys_resource_ids_ips_and_rds_endpoints() -> None:
    fake_access_key = "AKIA" + "0000000000000001"
    fake_session_key = "ASIA" + "0000000000000002"
    payload = {
        "account_id": "123456789012",
        "owner_id": 987654321098,
        "account": "111122223333",
        "aws_account": "444455556666",
        "standalone_account": "555566667777",
        "arn": "arn:aws:ec2:us-east-1:123456789012:instance/i-00000000000010a1",
        "access_key": fake_access_key,
        "session_key": fake_session_key,
        "instance_id": "i-00000000000010a1",
        "vpc_id": "vpc-000000000000a1b2",
        "subnet_id": "subnet-000000000000c3d4",
        "volume_id": "vol-00000000000020e5",
        "eni_id": "eni-0000000000009f8e",
        "private_ip": "10.0.12.41",
        "public_ip": "54.198.12.101",
        "ip_in_text": "Connect to 192.168.10.25 on port 5432",
        "endpoint": "demo-analytics-pg.c9akciq32.us-east-1.rds.amazonaws.com",
        "endpoint_in_text": "Host is demo-orders.abc123def.ap-northeast-2.rds.amazonaws.com:5432",
    }

    redacted = redact_sensitive(payload, enabled=True)

    assert redacted["account_id"] == "************"
    assert redacted["owner_id"] == "************"
    assert redacted["account"] == "************"
    assert redacted["aws_account"] == "************"
    assert redacted["standalone_account"] == "************"
    assert redacted["arn"] == "arn:aws:ec2:us-east-1:************:instance/i-****10a1"
    assert redacted["access_key"] == "AKIA****************"
    assert redacted["session_key"] == "ASIA****************"
    assert redacted["instance_id"] == "i-****10a1"
    assert redacted["vpc_id"] == "vpc-****a1b2"
    assert redacted["subnet_id"] == "subnet-****c3d4"
    assert redacted["volume_id"] == "vol-****20e5"
    assert redacted["eni_id"] == "eni-****9f8e"
    assert redacted["private_ip"] == "[REDACTED_IP]"
    assert redacted["public_ip"] == "[REDACTED_IP]"
    assert redacted["ip_in_text"] == "Connect to [REDACTED_IP] on port 5432"
    assert redacted["endpoint"] == "***-redacted.rds.amazonaws.com"
    assert redacted["endpoint_in_text"] == "Host is ***-redacted.rds.amazonaws.com:5432"


def test_redact_masks_sensitive_values_inside_json_encoded_tags_without_breaking_json() -> None:
    fake_access_key = "AKIA" + "0000000000000003"
    tags_obj = {
        "Name": "demo-eval-node",
        "OwnerAccount": "123456789012",
        "BastionIP": "10.20.30.40",
        "KeyHint": fake_access_key,
        "LinkedInstance": "i-00000000000010a1",
        "DbHost": "demo-db.xyz123abc.us-east-1.rds.amazonaws.com",
    }
    record = {"tags": json.dumps(tags_obj)}

    redacted = redact_sensitive(record, enabled=True)

    assert isinstance(redacted["tags"], str)
    parsed_tags = json.loads(redacted["tags"])
    assert parsed_tags["Name"] == "demo-eval-node"
    assert parsed_tags["OwnerAccount"] == "************"
    assert parsed_tags["BastionIP"] == "[REDACTED_IP]"
    assert parsed_tags["KeyHint"] == "AKIA****************"
    assert parsed_tags["LinkedInstance"] == "i-****10a1"
    assert parsed_tags["DbHost"] == "***-redacted.rds.amazonaws.com"


def test_redact_does_not_mutate_original_input() -> None:
    original = {
        "resources": [
            {
                "resource_id": "i-00000000000010a1",
                "account_id": "123456789012",
                "private_ip": "10.0.12.41",
                "tags": json.dumps({"Host": "10.0.12.41"}),
            }
        ]
    }
    snapshot = copy.deepcopy(original)

    redacted = redact_sensitive(original, enabled=True)

    assert original == snapshot
    assert redacted != original
    assert redacted["resources"][0]["resource_id"] == "i-****10a1"


def test_redact_disabled_returns_unredacted_deep_copy() -> None:
    original = {
        "resource_id": "i-00000000000010a1",
        "account_id": "123456789012",
        "nested": {"private_ip": "10.0.12.41"},
    }

    copied = redact_sensitive(original, enabled=False)

    assert copied == original
    assert copied is not original
    assert copied["nested"] is not original["nested"]
    copied["nested"]["private_ip"] = "changed"
    assert original["nested"]["private_ip"] == "10.0.12.41"
