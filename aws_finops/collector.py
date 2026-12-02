"""Core read-only AWS FinOps collector with synthetic mock mode support.

Zero third-party imports at module level: all AWS access flows lazily through
:func:`aws_finops.readonly.create_readonly_client`.
"""

from __future__ import annotations

import copy
import logging
import math
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

from .mock_data import (
    MOCK_NOTICE,
    get_mock_bedrock_costs,
    get_mock_daily_costs,
    get_mock_resources,
)
from .readonly import create_readonly_client, redact_sensitive

logger = logging.getLogger(__name__)

GPU_INSTANCE_PREFIXES: tuple[str, ...] = (
    "p2",
    "p3",
    "p4",
    "p5",
    "g3",
    "g4",
    "g5",
    "g6",
    "inf1",
    "inf2",
    "trn1",
    "trn2",
    "dl1",
)

SERVICE_MAPPING: dict[str, str] = {
    "EC2": "Amazon Elastic Compute Cloud - Compute",
    "RDS": "Amazon Relational Database Service",
    "Lambda": "AWS Lambda",
    "S3": "Amazon Simple Storage Service",
    "Bedrock": "Amazon Bedrock",
}

_REVERSE_SERVICE_MAPPING: dict[str, str] = {v: k for k, v in SERVICE_MAPPING.items()}
_SERVICE_NORMALIZATION: dict[str, str] = {
    "ec2": "EC2",
    "rds": "RDS",
    "lambda": "Lambda",
    "s3": "S3",
    "bedrock": "Bedrock",
}
_DEFAULT_REGIONS: tuple[str, ...] = ("us-east-1", "us-west-2", "ap-northeast-2")

_FRONTIER_MODEL_HINTS: tuple[str, ...] = (
    "sonnet",
    "opus",
    "claude-3-5",
    "claude-3-7",
    "claude-4",
    "nova-premier",
    "gpt-4",
)
_BUDGET_MODEL_HINTS: tuple[str, ...] = (
    "haiku",
    "micro",
    "lite",
    "mini",
    "embed",
    "titan-embed",
)

_ENVELOPE_KEYS = frozenset(
    {"read_only", "data_source", "is_mock", "redacted", "generated_at", "notice"}
)


def is_gpu_instance_type(instance_type: str | None) -> bool:
    """Return True if an EC2 instance type belongs to a GPU/ML accelerator family."""
    if not instance_type:
        return False
    family = instance_type.strip().lower().split(".", 1)[0]
    return any(family.startswith(prefix) for prefix in GPU_INSTANCE_PREFIXES)


def _sum_ce_total_amount(response: dict[str, Any] | None) -> float:
    if not isinstance(response, dict):
        return 0.0
    total = 0.0
    for period in response.get("ResultsByTime") or []:
        amount = period.get("Total", {}).get("UnblendedCost", {}).get("Amount")
        if amount is not None:
            total += float(amount)
    return total


def _format_timestamp(value: Any) -> str:
    if isinstance(value, str):
        return value
    if hasattr(value, "strftime"):
        return str(value.strftime("%Y-%m-%d %H:%M:%S"))
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")


class AWSFinOpsCollector:
    """Read-only AWS FinOps collector supporting synthetic mock and live AWS modes."""

    def __init__(
        self,
        mock: bool = False,
        redact: bool = True,
        regions: list[str] | None = None,
    ) -> None:
        self.mock = bool(mock)
        self.redact = bool(redact)
        self.service_mapping: dict[str, str] = dict(SERVICE_MAPPING)

        self._explicit_regions: list[str] | None = (
            list(regions) if regions is not None else None
        )
        self._resolved_regions: list[str] | None = None

        self._clients: dict[tuple[str, str | None], Any] = {}
        self._injected: set[str] = set()
        self._ce: Any = None
        self._ec2: Any = None
        self._rds: Any = None
        self._lambda_client: Any = None
        self._s3: Any = None
        self._cloudwatch: Any = None

    # --- Lazy read-only AWS client properties (with explicit test injection) ---

    @property
    def ce(self) -> Any:
        if self._ce is None:
            self._ce = self._get_client("ce")
        return self._ce

    @ce.setter
    def ce(self, client: Any) -> None:
        self._ce = client
        self._injected.add("ce")

    @property
    def ec2(self) -> Any:
        if self._ec2 is None:
            self._ec2 = self._get_client("ec2")
        return self._ec2

    @ec2.setter
    def ec2(self, client: Any) -> None:
        self._ec2 = client
        self._injected.add("ec2")

    @property
    def rds(self) -> Any:
        if self._rds is None:
            self._rds = self._get_client("rds")
        return self._rds

    @rds.setter
    def rds(self, client: Any) -> None:
        self._rds = client
        self._injected.add("rds")

    @property
    def lambda_client(self) -> Any:
        if self._lambda_client is None:
            self._lambda_client = self._get_client("lambda")
        return self._lambda_client

    @lambda_client.setter
    def lambda_client(self, client: Any) -> None:
        self._lambda_client = client
        self._injected.add("lambda")

    @property
    def s3(self) -> Any:
        if self._s3 is None:
            self._s3 = self._get_client("s3")
        return self._s3

    @s3.setter
    def s3(self, client: Any) -> None:
        self._s3 = client
        self._injected.add("s3")

    @property
    def cloudwatch(self) -> Any:
        if self._cloudwatch is None:
            self._cloudwatch = self._get_client("cloudwatch")
        return self._cloudwatch

    @cloudwatch.setter
    def cloudwatch(self, client: Any) -> None:
        self._cloudwatch = client
        self._injected.add("cloudwatch")

    @property
    def regions(self) -> list[str]:
        if self._explicit_regions is not None:
            return list(self._explicit_regions)
        if self.mock:
            return list(_DEFAULT_REGIONS)
        if self._resolved_regions is None:
            try:
                response = self.ec2.describe_regions()
                names = [r["RegionName"] for r in response.get("Regions", []) if r.get("RegionName")]
                self._resolved_regions = names or list(_DEFAULT_REGIONS)
            except Exception as exc:
                logger.warning("Falling back to default AWS regions: %s", exc)
                self._resolved_regions = list(_DEFAULT_REGIONS)
        return list(self._resolved_regions)

    @regions.setter
    def regions(self, value: list[str]) -> None:
        self._explicit_regions = list(value)

    def _get_client(self, service_name: str, region_name: str | None = None) -> Any:
        slot_map: dict[str, Any] = {
            "ce": self._ce,
            "ec2": self._ec2,
            "rds": self._rds,
            "lambda": self._lambda_client,
            "s3": self._s3,
            "cloudwatch": self._cloudwatch,
        }
        if service_name in self._injected and slot_map.get(service_name) is not None:
            return slot_map[service_name]

        if region_name is None and slot_map.get(service_name) is not None:
            return slot_map[service_name]

        cache_key = (service_name, region_name)
        if cache_key not in self._clients:
            self._clients[cache_key] = create_readonly_client(
                service_name, region_name=region_name
            )
        return self._clients[cache_key]

    def _envelope(self, payload: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {
            "read_only": True,
            "data_source": "synthetic_mock" if self.mock else "aws_live",
            "is_mock": self.mock,
            "redacted": self.redact,
            "generated_at": datetime.now(UTC).isoformat(),
        }
        if self.mock:
            result["notice"] = MOCK_NOTICE

        for key, value in payload.items():
            if key not in _ENVELOPE_KEYS:
                result[key] = value

        return redact_sensitive(result, enabled=self.redact)

    # --- Cost & CloudWatch helpers ---

    def get_resource_cost(self, resource_id: str, service_type: str, region: str) -> float:
        """Fetch recent unblended cost (USD) for a resource.

        In live mode, attempts ``ce.get_cost_and_usage_with_resources`` first and
        falls back gracefully to ``ce.get_cost_and_usage`` when resource-level
        Cost Explorer data is unavailable or unsupported on the client.
        """
        if self.mock:
            for item in get_mock_resources():
                if item["resource_id"] == resource_id:
                    return float(item.get("cost", 0.0))
            return 0.0

        aws_service = self.service_mapping.get(service_type, service_type)
        end_date = datetime.now(UTC)

        # 1. Try resource-level Cost Explorer query (14-day max window).
        try:
            with_resources = getattr(self.ce, "get_cost_and_usage_with_resources", None)
        except Exception:
            with_resources = None

        if callable(with_resources):
            try:
                start_14 = end_date - timedelta(days=14)
                response = with_resources(
                    TimePeriod={
                        "Start": start_14.strftime("%Y-%m-%d"),
                        "End": end_date.strftime("%Y-%m-%d"),
                    },
                    Granularity="DAILY",
                    Metrics=["UnblendedCost"],
                    Filter={
                        "And": [
                            {"Dimensions": {"Key": "REGION", "Values": [region]}},
                            {"Dimensions": {"Key": "SERVICE", "Values": [aws_service]}},
                            {"Dimensions": {"Key": "RESOURCE_ID", "Values": [resource_id]}},
                        ]
                    },
                )
                return _sum_ce_total_amount(response)
            except Exception as exc:
                logger.debug(
                    "get_cost_and_usage_with_resources unavailable for %s (%s); falling back",
                    resource_id,
                    exc,
                )

        # 2. Fallback to service+region Cost Explorer query (30-day window).
        try:
            start_30 = end_date - timedelta(days=30)
            response = self.ce.get_cost_and_usage(
                TimePeriod={
                    "Start": start_30.strftime("%Y-%m-%d"),
                    "End": end_date.strftime("%Y-%m-%d"),
                },
                Granularity="MONTHLY",
                Metrics=["UnblendedCost"],
                Filter={
                    "And": [
                        {"Dimensions": {"Key": "REGION", "Values": [region]}},
                        {"Dimensions": {"Key": "SERVICE", "Values": [aws_service]}},
                    ]
                },
            )
            return _sum_ce_total_amount(response)
        except Exception as exc:
            logger.warning("Error getting resource cost for %s: %s", resource_id, exc)
            return 0.0

    def get_cloudwatch_metrics(
        self,
        resource_id: str,
        service_type: str,
        region: str,
        period: int = 3600,
    ) -> dict[str, Any]:
        """Collect recent CloudWatch metrics for an EC2, RDS, or Lambda resource."""
        if self.mock:
            for item in get_mock_resources():
                if item["resource_id"] == resource_id:
                    return copy.deepcopy(item.get("details", {}).get("metrics", {}))
            return {}

        metric_configs: dict[str, dict[str, Any]] = {
            "EC2": {
                "namespace": "AWS/EC2",
                "dimension_name": "InstanceId",
                "metrics": [
                    ("CPUUtilization", "Percent"),
                    ("NetworkIn", "Bytes"),
                    ("NetworkOut", "Bytes"),
                    ("DiskReadBytes", "Bytes"),
                    ("DiskWriteBytes", "Bytes"),
                ],
            },
            "RDS": {
                "namespace": "AWS/RDS",
                "dimension_name": "DBInstanceIdentifier",
                "metrics": [
                    ("CPUUtilization", "Percent"),
                    ("FreeableMemory", "Bytes"),
                    ("DatabaseConnections", "Count"),
                    ("ReadIOPS", "Count/Second"),
                    ("WriteIOPS", "Count/Second"),
                ],
            },
            "Lambda": {
                "namespace": "AWS/Lambda",
                "dimension_name": "FunctionName",
                "metrics": [
                    ("Invocations", "Count"),
                    ("Duration", "Milliseconds"),
                    ("Errors", "Count"),
                    ("Throttles", "Count"),
                ],
            },
        }

        normalized = _SERVICE_NORMALIZATION.get(service_type.lower(), service_type)
        config = metric_configs.get(normalized)
        if not config:
            return {}

        try:
            cloudwatch = self._get_client("cloudwatch", region_name=region)
            end_time = datetime.now(UTC)
            start_time = end_time - timedelta(hours=1)
            dimension = [{"Name": config["dimension_name"], "Value": resource_id}]
            metrics_data: dict[str, Any] = {}

            for metric_name, unit in config["metrics"]:
                try:
                    response = cloudwatch.get_metric_statistics(
                        Namespace=config["namespace"],
                        MetricName=metric_name,
                        Dimensions=dimension,
                        StartTime=start_time,
                        EndTime=end_time,
                        Period=period,
                        Statistics=["Average"],
                    )
                    datapoints = response.get("Datapoints") or []
                    if datapoints:
                        datapoints = sorted(
                            datapoints, key=lambda pt: pt.get("Timestamp", end_time)
                        )
                        metrics_data[metric_name] = {
                            "value": round(float(datapoints[-1]["Average"]), 2),
                            "unit": unit,
                        }
                except Exception as exc:
                    logger.debug(
                        "Error fetching CloudWatch metric %s for %s: %s",
                        metric_name,
                        resource_id,
                        exc,
                    )

            return metrics_data
        except Exception as exc:
            logger.warning("Error getting CloudWatch metrics for %s: %s", resource_id, exc)
            return {}

    # --- Resource collection ---

    def _collect_live_ec2(self, target_regions: list[str]) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        now_str = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
        for region in target_regions:
            try:
                ec2_client = self._get_client("ec2", region_name=region)
                response = ec2_client.describe_instances()
                for reservation in response.get("Reservations", []):
                    for instance in reservation.get("Instances", []):
                        instance_id = instance["InstanceId"]
                        instance_type = instance.get("InstanceType", "")
                        metrics = self.get_cloudwatch_metrics(instance_id, "EC2", region)
                        cost = self.get_resource_cost(instance_id, "EC2", region)
                        tags = {
                            tag["Key"]: tag["Value"]
                            for tag in instance.get("Tags", [])
                            if "Key" in tag
                        }
                        results.append(
                            {
                                "resource_id": instance_id,
                                "service_type": "EC2",
                                "region": region,
                                "status": instance.get("State", {}).get("Name", "unknown"),
                                "creation_date": _format_timestamp(instance.get("LaunchTime")),
                                "last_modified": now_str,
                                "tags": tags,
                                "cost": cost,
                                "details": {
                                    "instance_type": instance_type,
                                    "is_gpu": is_gpu_instance_type(instance_type),
                                    "private_ip": instance.get("PrivateIpAddress", ""),
                                    "public_ip": instance.get("PublicIpAddress", ""),
                                    "vpc_id": instance.get("VpcId", ""),
                                    "subnet_id": instance.get("SubnetId", ""),
                                    "metrics": metrics,
                                },
                            }
                        )
            except Exception as exc:
                logger.warning("Error collecting EC2 in %s: %s", region, exc)
        return results

    def _collect_live_rds(self, target_regions: list[str]) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        now_str = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
        for region in target_regions:
            try:
                rds_client = self._get_client("rds", region_name=region)
                response = rds_client.describe_db_instances()
                for instance in response.get("DBInstances", []):
                    db_id = instance["DBInstanceIdentifier"]
                    metrics = self.get_cloudwatch_metrics(db_id, "RDS", region)
                    cost = self.get_resource_cost(db_id, "RDS", region)
                    tags = {
                        tag["Key"]: tag["Value"]
                        for tag in instance.get("TagList", [])
                        if "Key" in tag
                    }
                    results.append(
                        {
                            "resource_id": db_id,
                            "service_type": "RDS",
                            "region": region,
                            "status": instance.get("DBInstanceStatus", "unknown"),
                            "creation_date": _format_timestamp(instance.get("InstanceCreateTime")),
                            "last_modified": now_str,
                            "tags": tags,
                            "cost": cost,
                            "details": {
                                "engine": instance.get("Engine", ""),
                                "engine_version": instance.get("EngineVersion", ""),
                                "instance_class": instance.get("DBInstanceClass", ""),
                                "storage": instance.get("AllocatedStorage", 0),
                                "endpoint": instance.get("Endpoint", {}).get("Address", ""),
                                "metrics": metrics,
                            },
                        }
                    )
            except Exception as exc:
                logger.warning("Error collecting RDS in %s: %s", region, exc)
        return results

    def _collect_live_lambda(self, target_regions: list[str]) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for region in target_regions:
            try:
                lambda_client = self._get_client("lambda", region_name=region)
                paginator = lambda_client.get_paginator("list_functions")
                for page in paginator.paginate():
                    for function in page.get("Functions", []):
                        fn_name = function["FunctionName"]
                        metrics = self.get_cloudwatch_metrics(fn_name, "Lambda", region)
                        cost = self.get_resource_cost(fn_name, "Lambda", region)
                        try:
                            tags_resp = lambda_client.list_tags(Resource=function["FunctionArn"])
                            tags = dict(tags_resp.get("Tags", {}))
                        except Exception:
                            tags = {}
                        last_mod = _format_timestamp(function.get("LastModified"))
                        results.append(
                            {
                                "resource_id": fn_name,
                                "service_type": "Lambda",
                                "region": region,
                                "status": "Active",
                                "creation_date": last_mod,
                                "last_modified": last_mod,
                                "tags": tags,
                                "cost": cost,
                                "details": {
                                    "runtime": function.get("Runtime", ""),
                                    "memory": function.get("MemorySize", 0),
                                    "timeout": function.get("Timeout", 0),
                                    "handler": function.get("Handler", ""),
                                    "arn": function.get("FunctionArn", ""),
                                    "metrics": metrics,
                                },
                            }
                        )
            except Exception as exc:
                logger.warning("Error collecting Lambda in %s: %s", region, exc)
        return results

    def _collect_live_s3(self, region_filter: str | None = None) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        now_str = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
        try:
            s3_client = self._get_client("s3")
            response = s3_client.list_buckets()
            for bucket in response.get("Buckets", []):
                name = bucket["Name"]
                try:
                    loc = s3_client.get_bucket_location(Bucket=name)
                    bucket_region = loc.get("LocationConstraint") or "us-east-1"
                    if region_filter and bucket_region != region_filter:
                        continue
                    try:
                        tag_resp = s3_client.get_bucket_tagging(Bucket=name)
                        tags = {
                            tag["Key"]: tag["Value"]
                            for tag in tag_resp.get("TagSet", [])
                            if "Key" in tag
                        }
                    except Exception:
                        tags = {}
                    cost = self.get_resource_cost(name, "S3", bucket_region)
                    created = _format_timestamp(bucket.get("CreationDate"))
                    results.append(
                        {
                            "resource_id": name,
                            "service_type": "S3",
                            "region": bucket_region,
                            "status": "Active",
                            "creation_date": created,
                            "last_modified": now_str,
                            "tags": tags,
                            "cost": cost,
                            "details": {
                                "arn": f"arn:aws:s3:::{name}",
                                "creation_date": created,
                            },
                        }
                    )
                except Exception as exc:
                    logger.warning("Error processing S3 bucket %s: %s", name, exc)
        except Exception as exc:
            logger.warning("Error collecting S3 buckets: %s", exc)
        return results

    def collect_raw_resources(
        self,
        service_type: str | None = None,
        region: str | None = None,
    ) -> list[dict[str, Any]]:
        """Collect unredacted resource dicts for internal analytics or downstream wrappers."""
        normalized_service = (
            _SERVICE_NORMALIZATION.get(service_type.lower(), service_type)
            if service_type
            else None
        )

        if self.mock:
            resources = get_mock_resources()
            if normalized_service:
                resources = [
                    r
                    for r in resources
                    if str(r.get("service_type", "")).lower() == normalized_service.lower()
                ]
            if region:
                resources = [r for r in resources if r.get("region") == region]
            return resources

        target_regions = [region] if region else self.regions
        collectors_by_service = {
            "EC2": lambda: self._collect_live_ec2(target_regions),
            "RDS": lambda: self._collect_live_rds(target_regions),
            "Lambda": lambda: self._collect_live_lambda(target_regions),
            "S3": lambda: self._collect_live_s3(region_filter=region),
        }

        if normalized_service:
            fn = collectors_by_service.get(normalized_service)
            return fn() if fn else []

        tasks = list(collectors_by_service.values())
        collected: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=min(4, len(tasks))) as executor:
            for batch in executor.map(lambda task: task(), tasks):
                collected.extend(batch)
        return collected

    def list_resources(
        self,
        service_type: str | None = None,
        region: str | None = None,
        status: str | None = None,
        gpu_only: bool = False,
    ) -> dict[str, Any]:
        """List AWS resources with optional service, region, status, and GPU filters."""
        resources = self.collect_raw_resources(service_type=service_type, region=region)
        if status:
            target_status = status.lower()
            resources = [
                r for r in resources if str(r.get("status", "")).lower() == target_status
            ]
        if gpu_only:
            resources = [
                r
                for r in resources
                if r.get("service_type") == "EC2"
                and (
                    r.get("details", {}).get("is_gpu")
                    or is_gpu_instance_type(r.get("details", {}).get("instance_type"))
                )
            ]
        return self._envelope({"count": len(resources), "resources": resources})

    # --- Idle resource & GPU waste detection ---

    def _find_idle_items(
        self,
        cpu_threshold: float = 20.0,
        gpu_only: bool = False,
        include_stopped: bool = True,
        min_rds_connections: int = 5,
    ) -> list[dict[str, Any]]:
        resources = self.collect_raw_resources()
        items: list[dict[str, Any]] = []

        for res in resources:
            service = res.get("service_type", "")
            status = str(res.get("status", "")).lower()
            details = res.get("details") or {}
            metrics = details.get("metrics") or {}
            tags = res.get("tags") if isinstance(res.get("tags"), dict) else {}
            name = tags.get("Name", "")
            cost = float(res.get("cost", 0.0))

            if service == "EC2":
                instance_type = details.get("instance_type", "")
                is_gpu = bool(details.get("is_gpu") or is_gpu_instance_type(instance_type))
                if gpu_only and not is_gpu:
                    continue

                if status == "running":
                    cpu_val = metrics.get("CPUUtilization", {}).get("value")
                    gpu_val = metrics.get("GPUUtilization", {}).get("value")

                    if is_gpu:
                        low_cpu = cpu_val is not None and float(cpu_val) < cpu_threshold
                        low_gpu = gpu_val is not None and float(gpu_val) < cpu_threshold
                        if low_cpu or low_gpu:
                            reasons: list[str] = []
                            if low_gpu:
                                reasons.append(f"Low GPU utilization ({gpu_val}%)")
                            if low_cpu:
                                reasons.append(f"Low CPU utilization ({cpu_val}%)")
                            items.append(
                                {
                                    "resource_id": res["resource_id"],
                                    "name": name,
                                    "service_type": "EC2",
                                    "region": res.get("region", ""),
                                    "status": res.get("status", ""),
                                    "instance_type": instance_type,
                                    "is_gpu": True,
                                    "category": "idle_gpu_ec2",
                                    "current_monthly_cost_usd": round(cost, 2),
                                    "estimated_monthly_savings_usd": round(cost * 0.70, 2),
                                    "reason": "; ".join(reasons),
                                    "recommended_action": (
                                        "Stop or schedule idle GPU instance when unused, "
                                        "or downsize to a smaller accelerator family"
                                    ),
                                    "metrics": copy.deepcopy(metrics),
                                    "tags": copy.deepcopy(tags),
                                }
                            )
                    elif cpu_val is not None and float(cpu_val) < cpu_threshold:
                        items.append(
                            {
                                "resource_id": res["resource_id"],
                                "name": name,
                                "service_type": "EC2",
                                "region": res.get("region", ""),
                                "status": res.get("status", ""),
                                "instance_type": instance_type,
                                "is_gpu": False,
                                "category": "idle_ec2",
                                "current_monthly_cost_usd": round(cost, 2),
                                "estimated_monthly_savings_usd": round(cost * 0.50, 2),
                                "reason": f"Low CPU utilization ({cpu_val}%)",
                                "recommended_action": (
                                    "Downsize to a smaller instance type or enable auto-scaling"
                                ),
                                "metrics": copy.deepcopy(metrics),
                                "tags": copy.deepcopy(tags),
                            }
                        )
                elif status == "stopped" and include_stopped:
                    items.append(
                        {
                            "resource_id": res["resource_id"],
                            "name": name,
                            "service_type": "EC2",
                            "region": res.get("region", ""),
                            "status": res.get("status", ""),
                            "instance_type": instance_type,
                            "is_gpu": is_gpu,
                            "category": "stopped_ec2",
                            "current_monthly_cost_usd": round(cost, 2),
                            "estimated_monthly_savings_usd": round(cost, 2),
                            "reason": "Instance is stopped and still incurs attached EBS charges",
                            "recommended_action": (
                                "Snapshot and terminate unused instance to eliminate residual "
                                "EBS volume costs"
                            ),
                            "metrics": copy.deepcopy(metrics),
                            "tags": copy.deepcopy(tags),
                        }
                    )

            elif service == "RDS" and not gpu_only:
                if status in {"available", "running"}:
                    connections = metrics.get("DatabaseConnections", {}).get("value")
                    if connections is not None and float(connections) < min_rds_connections:
                        items.append(
                            {
                                "resource_id": res["resource_id"],
                                "name": name or res["resource_id"],
                                "service_type": "RDS",
                                "region": res.get("region", ""),
                                "status": res.get("status", ""),
                                "instance_type": details.get("instance_class", ""),
                                "is_gpu": False,
                                "category": "idle_rds",
                                "current_monthly_cost_usd": round(cost, 2),
                                "estimated_monthly_savings_usd": round(cost * 0.40, 2),
                                "reason": (
                                    f"Low database connections ({connections} < "
                                    f"{min_rds_connections})"
                                ),
                                "recommended_action": (
                                    "Downsize DB instance class or migrate dev/staging workloads "
                                    "to Aurora Serverless"
                                ),
                                "metrics": copy.deepcopy(metrics),
                                "tags": copy.deepcopy(tags),
                            }
                        )

        items.sort(
            key=lambda item: (-item["estimated_monthly_savings_usd"], item["resource_id"])
        )
        return items

    def get_idle_resources(
        self,
        cpu_threshold: float = 20.0,
        gpu_only: bool = False,
        include_stopped: bool = True,
        min_rds_connections: int = 5,
    ) -> dict[str, Any]:
        """Detect idle EC2/GPU, stopped EC2, and low-connection RDS resources."""
        items = self._find_idle_items(
            cpu_threshold=cpu_threshold,
            gpu_only=gpu_only,
            include_stopped=include_stopped,
            min_rds_connections=min_rds_connections,
        )
        summary = {
            "idle_count": len(items),
            "idle_gpu_count": sum(1 for item in items if item["category"] == "idle_gpu_ec2"),
            "estimated_monthly_savings_usd": round(
                sum(item["estimated_monthly_savings_usd"] for item in items), 2
            ),
            "cpu_threshold": cpu_threshold,
            "gpu_only": gpu_only,
        }
        return self._envelope({"summary": summary, "items": items})

    # --- Bedrock cost & token telemetry ---

    def _get_raw_bedrock_costs(self, days: int = 30) -> dict[str, Any]:
        safe_days = max(1, int(days))
        if self.mock:
            return get_mock_bedrock_costs(days=safe_days)

        end_date = datetime.now(UTC)
        start_date = end_date - timedelta(days=safe_days)

        # 1. Cost Explorer spend grouped by USAGE_TYPE for Amazon Bedrock.
        usage_costs: dict[str, float] = {}
        try:
            response = self.ce.get_cost_and_usage(
                TimePeriod={
                    "Start": start_date.strftime("%Y-%m-%d"),
                    "End": end_date.strftime("%Y-%m-%d"),
                },
                Granularity="MONTHLY",
                Metrics=["UnblendedCost"],
                Filter={
                    "Dimensions": {
                        "Key": "SERVICE",
                        "Values": [self.service_mapping.get("Bedrock", "Amazon Bedrock")],
                    }
                },
                GroupBy=[{"Type": "DIMENSION", "Key": "USAGE_TYPE"}],
            )
            for period in response.get("ResultsByTime", []):
                for group in period.get("Groups", []):
                    key = (group.get("Keys") or ["unknown"])[0]
                    amount = float(
                        group.get("Metrics", {}).get("UnblendedCost", {}).get("Amount", 0.0)
                    )
                    usage_costs[key] = round(usage_costs.get(key, 0.0) + amount, 4)
        except Exception as exc:
            logger.warning("Error querying Bedrock Cost Explorer spend: %s", exc)

        # 2. Best-effort CloudWatch AWS/Bedrock token & invocation telemetry.
        cw_models: dict[tuple[str, str], dict[str, Any]] = {}
        cw_period = max(3600, min(86400, safe_days * 3600))
        for region in self.regions:
            try:
                cw = self._get_client("cloudwatch", region_name=region)
                listed = cw.list_metrics(Namespace="AWS/Bedrock")
                model_ids: set[str] = set()
                for metric in listed.get("Metrics", []):
                    for dim in metric.get("Dimensions", []):
                        if dim.get("Name") == "ModelId" and dim.get("Value"):
                            model_ids.add(dim["Value"])

                for model_id in sorted(model_ids):
                    entry = cw_models.setdefault(
                        (model_id, region),
                        {
                            "model_id": model_id,
                            "region": region,
                            "invocations": 0,
                            "input_tokens": 0,
                            "output_tokens": 0,
                            "cost_usd": 0.0,
                            "share_pct": 0.0,
                        },
                    )
                    for metric_name, field in (
                        ("Invocations", "invocations"),
                        ("InputTokenCount", "input_tokens"),
                        ("OutputTokenCount", "output_tokens"),
                    ):
                        try:
                            stat = cw.get_metric_statistics(
                                Namespace="AWS/Bedrock",
                                MetricName=metric_name,
                                Dimensions=[{"Name": "ModelId", "Value": model_id}],
                                StartTime=start_date,
                                EndTime=end_date,
                                Period=cw_period,
                                Statistics=["Sum"],
                            )
                            total_val = sum(
                                float(pt.get("Sum", 0.0)) for pt in stat.get("Datapoints", [])
                            )
                            entry[field] = int(round(total_val))
                        except Exception as exc:
                            logger.debug(
                                "Bedrock CloudWatch metric %s unavailable for %s: %s",
                                metric_name,
                                model_id,
                                exc,
                            )
            except Exception as exc:
                logger.debug("Bedrock CloudWatch listing unavailable in %s: %s", region, exc)

        models = list(cw_models.values())
        total_ce_cost = round(sum(usage_costs.values()), 2)

        if not models and usage_costs:
            for usage_type, amount in sorted(usage_costs.items(), key=lambda kv: -kv[1]):
                models.append(
                    {
                        "model_id": usage_type,
                        "region": self.regions[0] if self.regions else "us-east-1",
                        "invocations": 0,
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "cost_usd": round(amount, 2),
                        "share_pct": 0.0,
                    }
                )
        elif models and total_ce_cost > 0:
            total_tokens = sum(m["input_tokens"] + m["output_tokens"] for m in models)
            for model in models:
                if total_tokens > 0:
                    weight = (model["input_tokens"] + model["output_tokens"]) / total_tokens
                else:
                    weight = 1.0 / len(models)
                model["cost_usd"] = round(total_ce_cost * weight, 2)

        total_cost_usd = round(
            total_ce_cost if total_ce_cost > 0 else sum(m["cost_usd"] for m in models), 2
        )
        for model in models:
            model["share_pct"] = (
                round((model["cost_usd"] / total_cost_usd) * 100.0, 1)
                if total_cost_usd > 0
                else 0.0
            )
        models.sort(key=lambda m: (-m["cost_usd"], m["model_id"]))

        return {
            "days": safe_days,
            "total_cost_usd": total_cost_usd,
            "total_invocations": sum(m["invocations"] for m in models),
            "total_input_tokens": sum(m["input_tokens"] for m in models),
            "total_output_tokens": sum(m["output_tokens"] for m in models),
            "models": models,
        }

    def get_bedrock_costs(self, days: int = 30) -> dict[str, Any]:
        """Return Amazon Bedrock token usage and cost breakdown by model."""
        return self._envelope(self._get_raw_bedrock_costs(days=days))

    # --- Cost summary, forecasting & anomaly detection ---

    def _get_raw_daily_costs(self, days: int = 30) -> list[dict[str, Any]]:
        safe_days = max(1, int(days))
        if self.mock:
            return [
                {
                    "date": pt["date"],
                    "service": pt["service"],
                    "cost_usd": float(pt["cost_usd"]),
                }
                for pt in get_mock_daily_costs(days=safe_days)
            ]

        end_date = datetime.now(UTC)
        start_date = end_date - timedelta(days=safe_days)
        daily_costs: list[dict[str, Any]] = []
        try:
            response = self.ce.get_cost_and_usage(
                TimePeriod={
                    "Start": start_date.strftime("%Y-%m-%d"),
                    "End": end_date.strftime("%Y-%m-%d"),
                },
                Granularity="DAILY",
                Metrics=["UnblendedCost"],
                GroupBy=[{"Type": "DIMENSION", "Key": "SERVICE"}],
            )
            for period in response.get("ResultsByTime", []):
                date_str = period.get("TimePeriod", {}).get("Start", "")
                for group in period.get("Groups", []):
                    svc = (group.get("Keys") or ["Unknown"])[0]
                    cost_usd = float(
                        group.get("Metrics", {}).get("UnblendedCost", {}).get("Amount", 0.0)
                    )
                    daily_costs.append(
                        {"date": date_str, "service": svc, "cost_usd": round(cost_usd, 2)}
                    )
        except Exception as exc:
            logger.warning("Error querying daily costs from Cost Explorer: %s", exc)
        return daily_costs

    def _compute_predictions(self, daily_costs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        by_service: dict[str, list[tuple[str, float]]] = {}
        for point in daily_costs:
            cost_val = float(point["cost_usd"])
            if cost_val > 0:
                by_service.setdefault(point["service"], []).append((point["date"], cost_val))

        predictions: dict[str, dict[str, Any]] = {}
        for full_service, entries in by_service.items():
            entries.sort(key=lambda pair: pair[0])
            costs = [c for _, c in entries]
            n = len(costs)
            if n == 0:
                continue

            current_avg = sum(costs) / n
            if n > 1:
                x_mean = (n - 1) / 2.0
                denom = sum((idx - x_mean) ** 2 for idx in range(n))
                slope = (
                    sum((idx - x_mean) * (cost - current_avg) for idx, cost in enumerate(costs))
                    / denom
                    if denom > 0
                    else 0.0
                )
            else:
                slope = 0.0

            predicted_avg = max(0.0, current_avg + slope)
            if slope > 0.05:
                trend = "increasing"
            elif slope < -0.05:
                trend = "decreasing"
            else:
                trend = "stable"

            label = _REVERSE_SERVICE_MAPPING.get(full_service, full_service)
            predictions[label] = {
                "current_daily_avg": round(current_avg, 2),
                "predicted_daily_avg": round(predicted_avg, 2),
                "trend": trend,
                "predicted_next_month": round(predicted_avg * 30.0, 2),
            }

        return predictions

    def get_cost_summary(self, days: int = 30) -> dict[str, Any]:
        """Return service, region, and daily cost breakdowns plus linear trend predictions."""
        safe_days = max(1, int(days))
        daily_costs = self._get_raw_daily_costs(days=safe_days)

        service_totals: dict[str, float] = {}
        for point in daily_costs:
            svc = point["service"]
            service_totals[svc] = service_totals.get(svc, 0.0) + float(point["cost_usd"])

        region_totals: dict[str, float] = {}
        if self.mock:
            raw_region_weights: dict[str, float] = {}
            for res in get_mock_resources():
                reg = res["region"]
                raw_region_weights[reg] = raw_region_weights.get(reg, 0.0) + float(res["cost"])
            bedrock_raw = get_mock_bedrock_costs(days=safe_days)
            for model in bedrock_raw["models"]:
                reg = model["region"]
                raw_region_weights[reg] = raw_region_weights.get(reg, 0.0) + float(
                    model["cost_usd"]
                )
            total_cost = sum(service_totals.values())
            weight_sum = sum(raw_region_weights.values())
            if weight_sum > 0 and total_cost > 0:
                for reg, weight in raw_region_weights.items():
                    region_totals[reg] = round(total_cost * (weight / weight_sum), 2)
        else:
            end_date = datetime.now(UTC)
            start_date = end_date - timedelta(days=safe_days)
            try:
                svc_resp = self.ce.get_cost_and_usage(
                    TimePeriod={
                        "Start": start_date.strftime("%Y-%m-%d"),
                        "End": end_date.strftime("%Y-%m-%d"),
                    },
                    Granularity="MONTHLY",
                    Metrics=["UnblendedCost"],
                    GroupBy=[{"Type": "DIMENSION", "Key": "SERVICE"}],
                )
                service_totals = {}
                for period in svc_resp.get("ResultsByTime", []):
                    for group in period.get("Groups", []):
                        key = (group.get("Keys") or ["Unknown"])[0]
                        amt = float(
                            group.get("Metrics", {}).get("UnblendedCost", {}).get("Amount", 0.0)
                        )
                        service_totals[key] = service_totals.get(key, 0.0) + amt
            except Exception as exc:
                logger.warning("Error querying service costs: %s", exc)

            try:
                reg_resp = self.ce.get_cost_and_usage(
                    TimePeriod={
                        "Start": start_date.strftime("%Y-%m-%d"),
                        "End": end_date.strftime("%Y-%m-%d"),
                    },
                    Granularity="MONTHLY",
                    Metrics=["UnblendedCost"],
                    GroupBy=[{"Type": "DIMENSION", "Key": "REGION"}],
                )
                for period in reg_resp.get("ResultsByTime", []):
                    for group in period.get("Groups", []):
                        key = (group.get("Keys") or ["global"])[0]
                        amt = float(
                            group.get("Metrics", {}).get("UnblendedCost", {}).get("Amount", 0.0)
                        )
                        region_totals[key] = region_totals.get(key, 0.0) + amt
            except Exception as exc:
                logger.warning("Error querying region costs: %s", exc)

        service_costs = [
            {"service": svc, "cost_usd": round(amt, 2)}
            for svc, amt in sorted(service_totals.items(), key=lambda kv: -kv[1])
        ]
        region_costs = [
            {"region": reg, "cost_usd": round(amt, 2)}
            for reg, amt in sorted(region_totals.items(), key=lambda kv: -kv[1])
        ]
        total_cost_usd = round(sum(item["cost_usd"] for item in service_costs), 2)
        predictions = self._compute_predictions(daily_costs)

        return self._envelope(
            {
                "days": safe_days,
                "total_cost_usd": total_cost_usd,
                "service_costs": service_costs,
                "region_costs": region_costs,
                "daily_costs": daily_costs,
                "predictions": predictions,
            }
        )

    def get_cost_anomalies(
        self,
        days: int = 30,
        z_threshold: float = 2.0,
    ) -> dict[str, Any]:
        """Detect daily spend spikes statistically and (in live mode) via AWS CE."""
        safe_days = max(1, int(days))
        daily_costs = self._get_raw_daily_costs(days=safe_days)

        by_service: dict[str, list[dict[str, Any]]] = {}
        service_totals: dict[str, float] = {}
        for point in daily_costs:
            svc = point["service"]
            by_service.setdefault(svc, []).append(point)
            service_totals[svc] = service_totals.get(svc, 0.0) + float(point["cost_usd"])

        anomalies: list[dict[str, Any]] = []
        for service, series in by_service.items():
            series.sort(key=lambda pt: pt["date"])
            for idx in range(3, len(series)):
                prior = [float(p["cost_usd"]) for p in series[:idx]]
                baseline_avg = sum(prior) / len(prior)
                variance = sum((val - baseline_avg) ** 2 for val in prior) / len(prior)
                std_dev = math.sqrt(variance)
                # Minimum floor prevents low-spend or perfectly flat services from spamming alerts.
                effective_std = max(std_dev, baseline_avg * 0.05, 1.0)

                actual = float(series[idx]["cost_usd"])
                delta = actual - baseline_avg
                z_score = delta / effective_std

                if z_score >= z_threshold and delta >= 5.0:
                    if z_score >= 4.0 or delta >= 100.0:
                        severity = "high"
                    elif z_score >= 3.0 or delta >= 25.0:
                        severity = "medium"
                    else:
                        severity = "low"
                    anomalies.append(
                        {
                            "date": series[idx]["date"],
                            "service": service,
                            "actual_cost_usd": round(actual, 2),
                            "baseline_avg_usd": round(baseline_avg, 2),
                            "delta_usd": round(delta, 2),
                            "z_score": round(z_score, 2),
                            "severity": severity,
                            "source": "statistical",
                        }
                    )

        # In live mode, best-effort merge AWS Cost Anomaly Detection findings.
        if not self.mock:
            end_date = datetime.now(UTC)
            start_date = end_date - timedelta(days=safe_days)
            try:
                aws_resp = self.ce.get_anomalies(
                    DateInterval={
                        "StartDate": start_date.strftime("%Y-%m-%d"),
                        "EndDate": end_date.strftime("%Y-%m-%d"),
                    }
                )
                seen = {(a["date"], a["service"], a["source"]) for a in anomalies}
                for item in aws_resp.get("Anomalies", []):
                    impact = item.get("Impact") or {}
                    actual = float(impact.get("TotalActualSpend", 0.0))
                    expected = float(impact.get("TotalExpectedSpend", 0.0))
                    delta = float(impact.get("TotalImpact", actual - expected))
                    root_causes = item.get("RootCauses") or []
                    service = (
                        root_causes[0].get("Service", "AWS Service")
                        if root_causes
                        else item.get("DimensionValue", "AWS Service")
                    )
                    date_str = item.get("AnomalyStartDate") or end_date.strftime("%Y-%m-%d")
                    key = (date_str, service, "aws_cost_anomaly_detection")
                    if key in seen:
                        continue
                    seen.add(key)
                    anomalies.append(
                        {
                            "date": date_str,
                            "service": service,
                            "actual_cost_usd": round(actual, 2),
                            "baseline_avg_usd": round(expected, 2),
                            "delta_usd": round(delta, 2),
                            "z_score": round(delta / max(expected * 0.05, 1.0), 2),
                            "severity": "high" if delta >= 100.0 else "medium",
                            "source": "aws_cost_anomaly_detection",
                        }
                    )
            except Exception as exc:
                logger.debug("AWS native ce.get_anomalies unavailable: %s", exc)

        anomalies.sort(key=lambda a: (a["date"], a["delta_usd"]), reverse=True)
        total_cost_usd = round(sum(service_totals.values()), 2)
        top_services = [
            {"service": svc, "cost_usd": round(amt, 2)}
            for svc, amt in sorted(service_totals.items(), key=lambda kv: -kv[1])[:5]
        ]

        return self._envelope(
            {
                "days": safe_days,
                "z_threshold": z_threshold,
                "total_cost_usd": total_cost_usd,
                "anomaly_count": len(anomalies),
                "anomalies": anomalies,
                "top_services": top_services,
            }
        )

    # --- Prioritized optimization recommendations ---

    def get_optimization_recommendations(self) -> dict[str, Any]:
        """Combine idle EC2/GPU, stopped EC2, idle RDS, and Bedrock tiering advice."""
        idle_items = self._find_idle_items()
        recommendations: list[dict[str, Any]] = []

        rec_type_map = {
            "idle_gpu_ec2": "GPU Rightsizing / Scheduling",
            "idle_ec2": "Downsizing",
            "stopped_ec2": "Termination",
            "idle_rds": "Downsizing",
        }

        for item in idle_items:
            savings = float(item["estimated_monthly_savings_usd"])
            category = item["category"]
            if category == "idle_gpu_ec2" or savings >= 500.0:
                priority = "high"
            elif savings >= 100.0:
                priority = "medium"
            else:
                priority = "low"

            recommendations.append(
                {
                    "resource_id": item["resource_id"],
                    "service_type": item["service_type"],
                    "region": item["region"],
                    "tags": copy.deepcopy(item.get("tags", {})),
                    "recommendation_type": rec_type_map.get(category, "Optimization"),
                    "category": category,
                    "priority": priority,
                    "reason": item["reason"],
                    "estimated_monthly_savings_usd": round(savings, 2),
                    "potential_savings": round(savings, 2),
                    "action": item["recommended_action"],
                }
            )

        # Add Bedrock model-tiering recommendation if a frontier model exceeds 50% share.
        bedrock = self._get_raw_bedrock_costs(days=30)
        for model in bedrock.get("models", []):
            model_id_lower = str(model.get("model_id", "")).lower()
            share_pct = float(model.get("share_pct", 0.0))
            cost_usd = float(model.get("cost_usd", 0.0))
            is_budget = any(hint in model_id_lower for hint in _BUDGET_MODEL_HINTS)
            is_frontier = any(hint in model_id_lower for hint in _FRONTIER_MODEL_HINTS)
            if share_pct > 50.0 and cost_usd > 0 and (is_frontier or not is_budget):
                savings = round(cost_usd * 0.25, 2)
                recommendations.append(
                    {
                        "resource_id": model["model_id"],
                        "service_type": "Bedrock",
                        "region": model.get("region", "us-east-1"),
                        "tags": {},
                        "recommendation_type": "Model Tiering",
                        "category": "bedrock_model_tiering",
                        "priority": "high" if savings >= 100.0 else "medium",
                        "reason": (
                            f"High-cost frontier model represents {share_pct:.1f}% of Bedrock "
                            f"spend (${cost_usd:.2f}/30d)"
                        ),
                        "estimated_monthly_savings_usd": savings,
                        "potential_savings": savings,
                        "action": (
                            "Route routine classification/extraction traffic to a lower-cost "
                            "model tier (e.g., Nova Lite or Claude Haiku) and enable prompt "
                            "caching"
                        ),
                    }
                )

        recommendations.sort(
            key=lambda r: (-r["estimated_monthly_savings_usd"], r["resource_id"])
        )
        total_savings = round(
            sum(r["estimated_monthly_savings_usd"] for r in recommendations), 2
        )

        return self._envelope(
            {
                "count": len(recommendations),
                "total_estimated_monthly_savings_usd": total_savings,
                "recommendations": recommendations,
            }
        )


__all__: list[str] = [
    "AWSFinOpsCollector",
    "GPU_INSTANCE_PREFIXES",
    "SERVICE_MAPPING",
    "is_gpu_instance_type",
]
