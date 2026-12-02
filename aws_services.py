"""Backward-compatible DataFrame facade over :class:`aws_finops.AWSFinOpsCollector`.

Preserves the legacy :class:`AWSResourceCollector` interface used by ``app.py``
and unit tests while delegating collection, read-only enforcement, synthetic
mock mode, Bedrock telemetry, and anomaly detection to ``aws_finops``.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

from aws_finops.collector import AWSFinOpsCollector
from aws_finops.readonly import redact_sensitive

logger = logging.getLogger(__name__)


def _import_pandas() -> Any:
    import pandas as pd

    return pd


def _serialize_tags(tags: Any) -> str:
    if isinstance(tags, str):
        return tags
    if isinstance(tags, dict):
        return json.dumps(tags, ensure_ascii=False)
    return "{}"


def _resources_to_dataframe(resources: list[dict[str, Any]]) -> Any:
    pd = _import_pandas()
    if not resources:
        return pd.DataFrame()
    rows: list[dict[str, Any]] = []
    for item in resources:
        row = dict(item)
        row["tags"] = _serialize_tags(row.get("tags", {}))
        rows.append(row)
    return pd.DataFrame(rows)


class AWSResourceCollector:
    """Backward-compatible AWS resource & FinOps collector returning DataFrames."""

    def __init__(
        self,
        mock: bool | None = None,
        redact: bool = False,
        regions: list[str] | None = None,
    ) -> None:
        if mock is None:
            mock = os.getenv("AWS_FINOPS_MOCK", "").strip().lower() in ("1", "true", "yes")
        self.mock: bool = bool(mock)
        self.redact: bool = bool(redact)
        self.collector = AWSFinOpsCollector(
            mock=self.mock,
            redact=self.redact,
            regions=regions,
        )

    # --- Forwarded properties for seamless client injection & test compatibility ---

    @property
    def service_mapping(self) -> dict[str, str]:
        return self.collector.service_mapping

    @service_mapping.setter
    def service_mapping(self, value: dict[str, str]) -> None:
        self.collector.service_mapping = dict(value)

    @property
    def regions(self) -> list[str]:
        return self.collector.regions

    @regions.setter
    def regions(self, value: list[str]) -> None:
        self.collector.regions = list(value)

    @property
    def ce(self) -> Any:
        return self.collector.ce

    @ce.setter
    def ce(self, client: Any) -> None:
        self.collector.ce = client

    @property
    def ec2(self) -> Any:
        return self.collector.ec2

    @ec2.setter
    def ec2(self, client: Any) -> None:
        self.collector.ec2 = client

    @property
    def rds(self) -> Any:
        return self.collector.rds

    @rds.setter
    def rds(self, client: Any) -> None:
        self.collector.rds = client

    @property
    def lambda_client(self) -> Any:
        return self.collector.lambda_client

    @lambda_client.setter
    def lambda_client(self, client: Any) -> None:
        self.collector.lambda_client = client

    @property
    def s3(self) -> Any:
        return self.collector.s3

    @s3.setter
    def s3(self, client: Any) -> None:
        self.collector.s3 = client

    @property
    def cloudwatch(self) -> Any:
        return self.collector.cloudwatch

    @cloudwatch.setter
    def cloudwatch(self, client: Any) -> None:
        self.collector.cloudwatch = client

    # --- CloudWatch & per-resource cost ---

    def get_cloudwatch_metrics(
        self,
        resource_id: str,
        service_type: str,
        region: str,
        period: int = 3600,
    ) -> dict[str, Any]:
        """Collect CloudWatch metrics for a single resource."""
        metrics = self.collector.get_cloudwatch_metrics(
            resource_id=resource_id,
            service_type=service_type,
            region=region,
            period=period,
        )
        return redact_sensitive(metrics, enabled=self.redact)

    def get_resource_cost(self, resource_id: str, service_type: str, region: str) -> float:
        """Fetch recent unblended cost (USD) for a resource."""
        return self.collector.get_resource_cost(resource_id, service_type, region)

    # --- Resource DataFrame collectors ---

    def collect_ec2_data(self) -> Any:
        """Collect EC2 instances as a pandas DataFrame."""
        payload = self.collector.list_resources(service_type="EC2")
        return _resources_to_dataframe(payload["resources"])

    def collect_rds_data(self) -> Any:
        """Collect RDS instances as a pandas DataFrame."""
        payload = self.collector.list_resources(service_type="RDS")
        return _resources_to_dataframe(payload["resources"])

    def collect_lambda_data(self) -> Any:
        """Collect Lambda functions as a pandas DataFrame."""
        payload = self.collector.list_resources(service_type="Lambda")
        return _resources_to_dataframe(payload["resources"])

    def collect_s3_data(self) -> Any:
        """Collect S3 buckets as a pandas DataFrame."""
        payload = self.collector.list_resources(service_type="S3")
        return _resources_to_dataframe(payload["resources"])

    def collect_all_resources(self) -> Any:
        """Collect all supported AWS resources as a pandas DataFrame."""
        payload = self.collector.list_resources()
        return _resources_to_dataframe(payload["resources"])

    # --- Cost analysis, forecasting & visualizations ---

    def get_cost_analysis(self, days: int = 30) -> dict[str, Any] | None:
        """Return service, region, and daily cost DataFrames for the given window."""
        pd = _import_pandas()
        try:
            summary = self.collector.get_cost_summary(days=days)
            service_rows = [
                {"SERVICE": item["service"], "cost": float(item["cost_usd"])}
                for item in summary.get("service_costs", [])
            ]
            region_rows = [
                {"REGION": item["region"], "cost": float(item["cost_usd"])}
                for item in summary.get("region_costs", [])
            ]
            daily_rows = [
                {
                    "date": item["date"],
                    "SERVICE": item["service"],
                    "cost": float(item["cost_usd"]),
                }
                for item in summary.get("daily_costs", [])
            ]

            if not (service_rows or region_rows or daily_rows):
                return None

            service_df = (
                pd.DataFrame(service_rows)
                if service_rows
                else pd.DataFrame(columns=["SERVICE", "cost"])
            )
            region_df = (
                pd.DataFrame(region_rows)
                if region_rows
                else pd.DataFrame(columns=["REGION", "cost"])
            )
            daily_df = (
                pd.DataFrame(daily_rows)
                if daily_rows
                else pd.DataFrame(columns=["date", "SERVICE", "cost"])
            )

            result: dict[str, Any] = {
                "service_costs": service_df,
                "region_costs": region_df,
                "daily_costs": daily_df,
                "total_cost_usd": summary.get("total_cost_usd", 0.0),
                "data_source": summary.get("data_source"),
                "is_mock": summary.get("is_mock", False),
            }
            if "notice" in summary:
                result["notice"] = summary["notice"]
            return result
        except Exception as exc:
            logger.warning("Error in get_cost_analysis: %s", exc)
            return None

    def predict_costs(self, days: int = 30) -> dict[str, Any] | None:
        """Return per-service linear trend cost predictions."""
        try:
            summary = self.collector.get_cost_summary(days=days)
            return summary.get("predictions", {})
        except Exception as exc:
            logger.warning("Error predicting costs: %s", exc)
            return None

    def get_optimization_recommendations(self) -> Any:
        """Return prioritized optimization recommendations as a pandas DataFrame."""
        pd = _import_pandas()
        try:
            payload = self.collector.get_optimization_recommendations()
            recs = payload.get("recommendations", [])
            if not recs:
                return pd.DataFrame()
            rows: list[dict[str, Any]] = []
            for item in recs:
                row = dict(item)
                row["tags"] = _serialize_tags(row.get("tags", {}))
                rows.append(row)
            return pd.DataFrame(rows)
        except Exception as exc:
            logger.warning("Error generating recommendations: %s", exc)
            return pd.DataFrame()

    def create_cost_visualizations(self, days: int = 30) -> dict[str, Any] | None:
        """Create Plotly cost figures (lazily importing ``plotly.express``)."""
        try:
            cost_data = self.get_cost_analysis(days=days)
            if not cost_data:
                return None

            import plotly.express as px

            return {
                "service_pie": px.pie(
                    cost_data["service_costs"],
                    values="cost",
                    names="SERVICE",
                    title="Cost Distribution by Service",
                ),
                "daily_trend": px.line(
                    cost_data["daily_costs"],
                    x="date",
                    y="cost",
                    color="SERVICE",
                    title="Daily Cost Trend by Service",
                ),
                "region_bar": px.bar(
                    cost_data["region_costs"],
                    x="REGION",
                    y="cost",
                    title="Cost by Region",
                ),
            }
        except Exception as exc:
            logger.warning("Error creating visualizations: %s", exc)
            return None

    # --- FinOps & LLM cost analytics extensions ---

    def get_bedrock_costs(self, days: int = 30) -> dict[str, Any]:
        """Return Amazon Bedrock token usage and cost breakdown by model."""
        return self.collector.get_bedrock_costs(days=days)

    def get_cost_anomalies(self, days: int = 30, z_threshold: float = 2.0) -> dict[str, Any]:
        """Return detected daily cost anomalies."""
        return self.collector.get_cost_anomalies(days=days, z_threshold=z_threshold)

    def get_idle_resources(
        self,
        cpu_threshold: float = 20.0,
        gpu_only: bool = False,
        include_stopped: bool = True,
        min_rds_connections: int = 5,
    ) -> dict[str, Any]:
        """Return idle EC2/GPU, stopped EC2, and low-connection RDS resources."""
        return self.collector.get_idle_resources(
            cpu_threshold=cpu_threshold,
            gpu_only=gpu_only,
            include_stopped=include_stopped,
            min_rds_connections=min_rds_connections,
        )


__all__: list[str] = ["AWSResourceCollector"]
