"""Offline unit tests for backward-compatible ``aws_services.AWSResourceCollector``."""

from __future__ import annotations

import json
import os
from typing import Any

import pandas as pd
import pytest

from aws_finops.mock_data import MOCK_NOTICE
from aws_services import AWSResourceCollector


class DummyCostExplorerFallback:
    """Cost Explorer stub exposing only ``get_cost_and_usage`` (fallback path)."""

    def __init__(self, response: dict[str, Any] | None = None, raise_exception: bool = False):
        self.response = response
        self.raise_exception = raise_exception
        self.calls: list[dict[str, Any]] = []

    def get_cost_and_usage(self, **kwargs: Any) -> dict[str, Any] | None:
        self.calls.append(kwargs)
        if self.raise_exception:
            raise RuntimeError("Simulated Cost Explorer failure")
        return self.response


class DummyCostExplorerWithResources:
    """Cost Explorer stub supporting ``get_cost_and_usage_with_resources`` (primary path)."""

    def __init__(
        self,
        resource_response: dict[str, Any] | None = None,
        fallback_response: dict[str, Any] | None = None,
        raise_on_resources: bool = False,
    ):
        self.resource_response = resource_response
        self.fallback_response = fallback_response
        self.raise_on_resources = raise_on_resources
        self.resource_calls: list[dict[str, Any]] = []
        self.fallback_calls: list[dict[str, Any]] = []

    def get_cost_and_usage_with_resources(self, **kwargs: Any) -> dict[str, Any] | None:
        self.resource_calls.append(kwargs)
        if self.raise_on_resources:
            raise RuntimeError("Resource-level CE not enabled")
        return self.resource_response

    def get_cost_and_usage(self, **kwargs: Any) -> dict[str, Any] | None:
        self.fallback_calls.append(kwargs)
        return self.fallback_response


class ForbiddenEC2Client:
    """EC2 spy that fails immediately if ``describe_tags`` (or any EC2 API) is called."""

    def describe_tags(self, **kwargs: Any) -> Any:
        raise AssertionError(f"ec2.describe_tags must not be called for non-EC2 resources: {kwargs}")

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"Unexpected EC2 client access: ec2.{name}")


@pytest.fixture
def live_collector(monkeypatch: pytest.MonkeyPatch) -> AWSResourceCollector:
    monkeypatch.delenv("AWS_FINOPS_MOCK", raising=False)
    return AWSResourceCollector(mock=False)


@pytest.fixture
def mock_collector(monkeypatch: pytest.MonkeyPatch) -> AWSResourceCollector:
    monkeypatch.delenv("AWS_FINOPS_MOCK", raising=False)
    return AWSResourceCollector(mock=True)


# --- get_resource_cost tests ---


def test_get_resource_cost_fallback_success(live_collector: AWSResourceCollector) -> None:
    response = {
        "ResultsByTime": [
            {"Total": {"UnblendedCost": {"Amount": "123.45"}}},
        ]
    }
    ce = DummyCostExplorerFallback(response=response)
    live_collector.ce = ce

    cost = live_collector.get_resource_cost("i-000000000000aaaa", "EC2", "us-east-1")
    assert cost == pytest.approx(123.45)
    assert len(ce.calls) == 1
    assert ce.calls[0]["Granularity"] == "MONTHLY"


def test_get_resource_cost_primary_with_resources(live_collector: AWSResourceCollector) -> None:
    response = {
        "ResultsByTime": [
            {"Total": {"UnblendedCost": {"Amount": "40.25"}}},
            {"Total": {"UnblendedCost": {"Amount": "59.75"}}},
        ]
    }
    ce = DummyCostExplorerWithResources(resource_response=response)
    live_collector.ce = ce

    cost = live_collector.get_resource_cost("i-000000000000bbbb", "EC2", "us-west-2")
    assert cost == pytest.approx(100.0)
    assert len(ce.resource_calls) == 1
    assert len(ce.fallback_calls) == 0
    filters = ce.resource_calls[0]["Filter"]["And"]
    dimension_map = {entry["Dimensions"]["Key"]: entry["Dimensions"]["Values"] for entry in filters}
    assert dimension_map["RESOURCE_ID"] == ["i-000000000000bbbb"]
    assert dimension_map["REGION"] == ["us-west-2"]
    assert dimension_map["SERVICE"] == ["Amazon Elastic Compute Cloud - Compute"]


def test_get_resource_cost_falls_back_when_with_resources_raises(
    live_collector: AWSResourceCollector,
) -> None:
    ce = DummyCostExplorerWithResources(
        raise_on_resources=True,
        fallback_response={"ResultsByTime": [{"Total": {"UnblendedCost": {"Amount": "77.50"}}}]},
    )
    live_collector.ce = ce

    cost = live_collector.get_resource_cost("i-000000000000cccc", "EC2", "us-east-1")
    assert cost == pytest.approx(77.50)
    assert len(ce.resource_calls) == 1
    assert len(ce.fallback_calls) == 1


def test_get_resource_cost_empty_results(live_collector: AWSResourceCollector) -> None:
    live_collector.ce = DummyCostExplorerFallback(response={"ResultsByTime": []})
    cost = live_collector.get_resource_cost("i-000000000000dddd", "EC2", "us-east-1")
    assert cost == 0.0


def test_get_resource_cost_exception_returns_zero(live_collector: AWSResourceCollector) -> None:
    live_collector.ce = DummyCostExplorerFallback(raise_exception=True)
    cost = live_collector.get_resource_cost("i-000000000000eeee", "EC2", "us-east-1")
    assert cost == 0.0


@pytest.mark.parametrize(
    ("service_type", "resource_id"),
    [
        ("RDS", "demo-rds-instance"),
        ("Lambda", "demo-lambda-fn"),
        ("S3", "demo-s3-bucket"),
    ],
)
def test_get_resource_cost_does_not_call_ec2_describe_tags_for_non_ec2(
    live_collector: AWSResourceCollector,
    service_type: str,
    resource_id: str,
) -> None:
    live_collector.ec2 = ForbiddenEC2Client()
    live_collector.ce = DummyCostExplorerFallback(
        response={"ResultsByTime": [{"Total": {"UnblendedCost": {"Amount": "12.34"}}}]}
    )

    cost = live_collector.get_resource_cost(resource_id, service_type, "us-east-1")
    assert cost == pytest.approx(12.34)


# --- Mock-mode DataFrame & FinOps method tests ---


def test_mock_collect_all_and_service_dataframes(mock_collector: AWSResourceCollector) -> None:
    expected_columns = {
        "resource_id",
        "service_type",
        "region",
        "status",
        "tags",
        "cost",
        "details",
        "is_mock",
        "data_source",
        "notice",
    }

    all_df = mock_collector.collect_all_resources()
    ec2_df = mock_collector.collect_ec2_data()
    rds_df = mock_collector.collect_rds_data()
    lambda_df = mock_collector.collect_lambda_data()
    s3_df = mock_collector.collect_s3_data()

    for df in (all_df, ec2_df, rds_df, lambda_df, s3_df):
        assert isinstance(df, pd.DataFrame)
        assert not df.empty
        assert expected_columns.issubset(df.columns)
        assert bool(df["is_mock"].all()) is True
        assert set(df["data_source"]) == {"synthetic_mock"}
        assert set(df["notice"]) == {MOCK_NOTICE}
        for raw_tag in df["tags"]:
            assert isinstance(raw_tag, str)
            assert isinstance(json.loads(raw_tag), dict)

    assert len(ec2_df) == 6
    assert set(ec2_df["service_type"]) == {"EC2"}
    assert len(rds_df) == 2
    assert set(rds_df["service_type"]) == {"RDS"}
    assert len(lambda_df) == 2
    assert set(lambda_df["service_type"]) == {"Lambda"}
    assert len(s3_df) == 2
    assert set(s3_df["service_type"]) == {"S3"}
    assert len(all_df) == len(ec2_df) + len(rds_df) + len(lambda_df) + len(s3_df)


def test_mock_get_cost_analysis_and_predictions(mock_collector: AWSResourceCollector) -> None:
    analysis = mock_collector.get_cost_analysis(days=30)
    assert analysis is not None
    assert analysis["is_mock"] is True
    assert analysis["data_source"] == "synthetic_mock"
    assert analysis["notice"] == MOCK_NOTICE
    assert analysis["total_cost_usd"] > 0

    service_df = analysis["service_costs"]
    region_df = analysis["region_costs"]
    daily_df = analysis["daily_costs"]
    assert isinstance(service_df, pd.DataFrame) and list(service_df.columns) == ["SERVICE", "cost"]
    assert isinstance(region_df, pd.DataFrame) and list(region_df.columns) == ["REGION", "cost"]
    assert isinstance(daily_df, pd.DataFrame) and list(daily_df.columns) == [
        "date",
        "SERVICE",
        "cost",
    ]
    assert not service_df.empty
    assert not region_df.empty
    assert not daily_df.empty

    predictions = mock_collector.predict_costs(days=30)
    assert isinstance(predictions, dict)
    assert predictions
    for entry in predictions.values():
        assert {
            "current_daily_avg",
            "predicted_daily_avg",
            "trend",
            "predicted_next_month",
        }.issubset(entry.keys())
        assert entry["trend"] in {"increasing", "decreasing", "stable"}


def test_mock_optimization_recommendations_dataframe(mock_collector: AWSResourceCollector) -> None:
    recs_df = mock_collector.get_optimization_recommendations()
    assert isinstance(recs_df, pd.DataFrame)
    assert not recs_df.empty
    assert {
        "resource_id",
        "service_type",
        "region",
        "tags",
        "recommendation_type",
        "priority",
        "estimated_monthly_savings_usd",
        "potential_savings",
        "action",
    }.issubset(recs_df.columns)
    assert "EC2" in set(recs_df["service_type"])
    assert "Bedrock" in set(recs_df["service_type"])
    for raw_tag in recs_df["tags"]:
        assert isinstance(json.loads(raw_tag), dict)

    # Envelope provenance from underlying collector
    envelope = mock_collector.collector.get_optimization_recommendations()
    assert envelope["is_mock"] is True
    assert envelope["data_source"] == "synthetic_mock"
    assert envelope["notice"] == MOCK_NOTICE


def test_mock_finops_analytics_provenance(mock_collector: AWSResourceCollector) -> None:
    bedrock = mock_collector.get_bedrock_costs(days=14)
    assert bedrock["is_mock"] is True
    assert bedrock["data_source"] == "synthetic_mock"
    assert bedrock["notice"] == MOCK_NOTICE
    assert bedrock["days"] == 14
    assert bedrock["total_cost_usd"] > 0
    assert len(bedrock["models"]) >= 1

    anomalies = mock_collector.get_cost_anomalies(days=30)
    assert anomalies["is_mock"] is True
    assert anomalies["data_source"] == "synthetic_mock"
    assert anomalies["notice"] == MOCK_NOTICE
    assert anomalies["anomaly_count"] >= 1
    assert len(anomalies["anomalies"]) == anomalies["anomaly_count"]

    idle = mock_collector.get_idle_resources()
    assert idle["is_mock"] is True
    assert idle["data_source"] == "synthetic_mock"
    assert idle["notice"] == MOCK_NOTICE
    assert idle["summary"]["idle_count"] == len(idle["items"])
    assert idle["summary"]["idle_gpu_count"] >= 1

    idle_gpu = mock_collector.get_idle_resources(gpu_only=True)
    assert idle_gpu["items"]
    assert all(item["is_gpu"] is True for item in idle_gpu["items"])


@pytest.mark.integration
def test_live_aws_resource_cost_integration() -> None:
    """Optional live AWS smoke check (deselected by default; configured via env vars)."""
    instance_id = os.getenv("AWS_TEST_INSTANCE_ID", "").strip()
    region = os.getenv("AWS_TEST_REGION", "us-east-1").strip()
    if not instance_id:
        pytest.skip("Set AWS_TEST_INSTANCE_ID to run live AWS integration test")

    collector = AWSResourceCollector(mock=False)
    cost = collector.get_resource_cost(instance_id, "EC2", region)
    assert isinstance(cost, float)
    assert cost >= 0.0
