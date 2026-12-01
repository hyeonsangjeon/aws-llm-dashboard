"""Deterministic synthetic demo fixtures for offline/mock AWS FinOps mode.

All fixtures explicitly carry synthetic provenance metadata and never fabricate
real AWS billing, usage, or telemetry.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

MOCK_NOTICE = "Synthetic demo data — not real AWS billing, usage, or telemetry."

_MOCK_PROVENANCE: dict[str, Any] = {
    "data_source": "synthetic_mock",
    "is_mock": True,
    "notice": MOCK_NOTICE,
}


def get_mock_resources() -> list[dict[str, Any]]:
    """Return a fresh copy of 12 synthetic AWS resources across 4 services."""
    now_str = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    resources: list[dict[str, Any]] = [
        # --- EC2 (6 instances across us-east-1, us-west-2, ap-northeast-2) ---
        {
            "resource_id": "i-00000000000010a1",
            "service_type": "EC2",
            "region": "us-east-1",
            "status": "running",
            "creation_date": "2025-11-12 09:15:00",
            "last_modified": now_str,
            "tags": {
                "Name": "demo-llm-eval-gpu",
                "Environment": "staging",
                "Team": "ml-platform",
            },
            "cost": 874.80,
            "details": {
                "instance_type": "g5.2xlarge",
                "is_gpu": True,
                "private_ip": "10.0.12.41",
                "public_ip": "54.198.12.101",
                "vpc_id": "vpc-000000000000a1b2",
                "subnet_id": "subnet-000000000000c3d4",
                "account_id": "000000000000",
                "arn": "arn:aws:ec2:us-east-1:000000000000:instance/i-00000000000010a1",
                "metrics": {
                    "CPUUtilization": {"value": 2.4, "unit": "Percent"},
                    "GPUUtilization": {"value": 1.8, "unit": "Percent"},
                    "NetworkIn": {"value": 124800.0, "unit": "Bytes"},
                    "NetworkOut": {"value": 89400.0, "unit": "Bytes"},
                },
            },
            **_MOCK_PROVENANCE,
        },
        {
            "resource_id": "i-00000000000010b2",
            "service_type": "EC2",
            "region": "us-west-2",
            "status": "running",
            "creation_date": "2025-10-28 14:30:00",
            "last_modified": now_str,
            "tags": {
                "Name": "demo-training-sandbox",
                "Environment": "dev",
                "Team": "research",
            },
            "cost": 2410.00,
            "details": {
                "instance_type": "p4d.24xlarge",
                "is_gpu": True,
                "private_ip": "10.0.24.18",
                "public_ip": "",
                "vpc_id": "vpc-000000000000b2c3",
                "subnet_id": "subnet-000000000000d4e5",
                "account_id": "000000000000",
                "arn": "arn:aws:ec2:us-west-2:000000000000:instance/i-00000000000010b2",
                "metrics": {
                    "CPUUtilization": {"value": 3.1, "unit": "Percent"},
                    "GPUUtilization": {"value": 0.9, "unit": "Percent"},
                    "NetworkIn": {"value": 98200.0, "unit": "Bytes"},
                    "NetworkOut": {"value": 64100.0, "unit": "Bytes"},
                },
            },
            **_MOCK_PROVENANCE,
        },
        {
            "resource_id": "i-00000000000010c3",
            "service_type": "EC2",
            "region": "us-east-1",
            "status": "running",
            "creation_date": "2025-08-19 06:00:00",
            "last_modified": now_str,
            "tags": {
                "Name": "demo-inference-prod",
                "Environment": "prod",
                "Team": "ai-serving",
            },
            "cost": 724.10,
            "details": {
                "instance_type": "g5.xlarge",
                "is_gpu": True,
                "private_ip": "10.0.12.88",
                "public_ip": "54.198.12.142",
                "vpc_id": "vpc-000000000000a1b2",
                "subnet_id": "subnet-000000000000c3d4",
                "account_id": "000000000000",
                "arn": "arn:aws:ec2:us-east-1:000000000000:instance/i-00000000000010c3",
                "metrics": {
                    "CPUUtilization": {"value": 68.5, "unit": "Percent"},
                    "GPUUtilization": {"value": 74.2, "unit": "Percent"},
                    "NetworkIn": {"value": 4820000.0, "unit": "Bytes"},
                    "NetworkOut": {"value": 6190000.0, "unit": "Bytes"},
                },
            },
            **_MOCK_PROVENANCE,
        },
        {
            "resource_id": "i-00000000000010d4",
            "service_type": "EC2",
            "region": "ap-northeast-2",
            "status": "running",
            "creation_date": "2025-09-05 11:20:00",
            "last_modified": now_str,
            "tags": {
                "Name": "demo-batch-worker",
                "Environment": "staging",
                "Team": "data-eng",
            },
            "cost": 276.40,
            "details": {
                "instance_type": "m6i.2xlarge",
                "is_gpu": False,
                "private_ip": "10.0.32.15",
                "public_ip": "",
                "vpc_id": "vpc-000000000000c3d4",
                "subnet_id": "subnet-000000000000e5f6",
                "account_id": "000000000000",
                "arn": "arn:aws:ec2:ap-northeast-2:000000000000:instance/i-00000000000010d4",
                "metrics": {
                    "CPUUtilization": {"value": 6.2, "unit": "Percent"},
                    "NetworkIn": {"value": 310000.0, "unit": "Bytes"},
                    "NetworkOut": {"value": 195000.0, "unit": "Bytes"},
                },
            },
            **_MOCK_PROVENANCE,
        },
        {
            "resource_id": "i-00000000000010e5",
            "service_type": "EC2",
            "region": "us-east-1",
            "status": "stopped",
            "creation_date": "2025-06-14 03:45:00",
            "last_modified": now_str,
            "tags": {
                "Name": "demo-legacy-etl",
                "Environment": "dev",
                "Team": "data-eng",
            },
            "cost": 48.20,
            "details": {
                "instance_type": "c6i.xlarge",
                "is_gpu": False,
                "private_ip": "10.0.12.99",
                "public_ip": "",
                "vpc_id": "vpc-000000000000a1b2",
                "subnet_id": "subnet-000000000000c3d4",
                "account_id": "000000000000",
                "ebs_volume_id": "vol-00000000000020e5",
                "arn": "arn:aws:ec2:us-east-1:000000000000:instance/i-00000000000010e5",
                "metrics": {},
            },
            **_MOCK_PROVENANCE,
        },
        {
            "resource_id": "i-00000000000010f6",
            "service_type": "EC2",
            "region": "ap-northeast-2",
            "status": "running",
            "creation_date": "2025-07-22 17:10:00",
            "last_modified": now_str,
            "tags": {
                "Name": "demo-api-gateway-proxy",
                "Environment": "prod",
                "Team": "platform",
            },
            "cost": 60.50,
            "details": {
                "instance_type": "t3.large",
                "is_gpu": False,
                "private_ip": "10.0.32.44",
                "public_ip": "13.125.44.81",
                "vpc_id": "vpc-000000000000c3d4",
                "subnet_id": "subnet-000000000000e5f6",
                "account_id": "000000000000",
                "arn": "arn:aws:ec2:ap-northeast-2:000000000000:instance/i-00000000000010f6",
                "metrics": {
                    "CPUUtilization": {"value": 44.0, "unit": "Percent"},
                    "NetworkIn": {"value": 1540000.0, "unit": "Bytes"},
                    "NetworkOut": {"value": 1820000.0, "unit": "Bytes"},
                },
            },
            **_MOCK_PROVENANCE,
        },
        # --- RDS (2 instances) ---
        {
            "resource_id": "demo-analytics-pg-dev",
            "service_type": "RDS",
            "region": "us-east-1",
            "status": "available",
            "creation_date": "2025-09-01 10:00:00",
            "last_modified": now_str,
            "tags": {
                "Name": "demo-analytics-pg-dev",
                "Environment": "dev",
                "Team": "analytics",
            },
            "cost": 312.00,
            "details": {
                "engine": "postgres",
                "engine_version": "16.4",
                "instance_class": "db.r6g.xlarge",
                "storage": 500,
                "endpoint": "demo-analytics-pg-dev.c9akciq32.us-east-1.rds.amazonaws.com",
                "account_id": "000000000000",
                "metrics": {
                    "CPUUtilization": {"value": 4.5, "unit": "Percent"},
                    "DatabaseConnections": {"value": 2, "unit": "Count"},
                    "FreeableMemory": {"value": 24800000000.0, "unit": "Bytes"},
                },
            },
            **_MOCK_PROVENANCE,
        },
        {
            "resource_id": "demo-prod-orders-db",
            "service_type": "RDS",
            "region": "ap-northeast-2",
            "status": "available",
            "creation_date": "2025-05-15 04:20:00",
            "last_modified": now_str,
            "tags": {
                "Name": "demo-prod-orders-db",
                "Environment": "prod",
                "Team": "commerce",
            },
            "cost": 485.00,
            "details": {
                "engine": "postgres",
                "engine_version": "16.4",
                "instance_class": "db.r6g.2xlarge",
                "storage": 1000,
                "endpoint": "demo-prod-orders-db.c9akciq32.ap-northeast-2.rds.amazonaws.com",
                "account_id": "000000000000",
                "metrics": {
                    "CPUUtilization": {"value": 52.0, "unit": "Percent"},
                    "DatabaseConnections": {"value": 42, "unit": "Count"},
                    "FreeableMemory": {"value": 19200000000.0, "unit": "Bytes"},
                },
            },
            **_MOCK_PROVENANCE,
        },
        # --- Lambda (2 functions) ---
        {
            "resource_id": "demo-invoice-parser",
            "service_type": "Lambda",
            "region": "us-east-1",
            "status": "Active",
            "creation_date": "2025-10-02 12:00:00",
            "last_modified": "2025-11-20 08:45:00",
            "tags": {
                "Name": "demo-invoice-parser",
                "Environment": "prod",
                "Team": "finops",
            },
            "cost": 18.40,
            "details": {
                "runtime": "python3.12",
                "memory": 512,
                "timeout": 30,
                "handler": "handler.parse_invoice",
                "arn": "arn:aws:lambda:us-east-1:000000000000:function:demo-invoice-parser",
                "metrics": {
                    "Invocations": {"value": 14200, "unit": "Count"},
                    "Duration": {"value": 215.4, "unit": "Milliseconds"},
                    "Errors": {"value": 3, "unit": "Count"},
                    "Throttles": {"value": 0, "unit": "Count"},
                },
            },
            **_MOCK_PROVENANCE,
        },
        {
            "resource_id": "demo-rag-indexer",
            "service_type": "Lambda",
            "region": "us-west-2",
            "status": "Active",
            "creation_date": "2025-10-14 15:30:00",
            "last_modified": "2025-11-25 19:10:00",
            "tags": {
                "Name": "demo-rag-indexer",
                "Environment": "staging",
                "Team": "ml-platform",
            },
            "cost": 24.60,
            "details": {
                "runtime": "python3.12",
                "memory": 1024,
                "timeout": 60,
                "handler": "indexer.run",
                "arn": "arn:aws:lambda:us-west-2:000000000000:function:demo-rag-indexer",
                "metrics": {
                    "Invocations": {"value": 3850, "unit": "Count"},
                    "Duration": {"value": 842.0, "unit": "Milliseconds"},
                    "Errors": {"value": 0, "unit": "Count"},
                    "Throttles": {"value": 0, "unit": "Count"},
                },
            },
            **_MOCK_PROVENANCE,
        },
        # --- S3 (2 buckets) ---
        {
            "resource_id": "demo-ml-artifacts-bucket",
            "service_type": "S3",
            "region": "us-west-2",
            "status": "Active",
            "creation_date": "2025-09-10 08:00:00",
            "last_modified": now_str,
            "tags": {
                "Name": "demo-ml-artifacts-bucket",
                "Environment": "staging",
                "Team": "ml-platform",
            },
            "cost": 92.50,
            "details": {
                "arn": "arn:aws:s3:::demo-ml-artifacts-bucket",
                "storage_class": "STANDARD",
                "creation_date": "2025-09-10 08:00:00",
            },
            **_MOCK_PROVENANCE,
        },
        {
            "resource_id": "demo-app-logs-bucket",
            "service_type": "S3",
            "region": "ap-northeast-2",
            "status": "Active",
            "creation_date": "2025-07-04 12:30:00",
            "last_modified": now_str,
            "tags": {
                "Name": "demo-app-logs-bucket",
                "Environment": "prod",
                "Team": "platform",
            },
            "cost": 34.10,
            "details": {
                "arn": "arn:aws:s3:::demo-app-logs-bucket",
                "storage_class": "STANDARD_IA",
                "creation_date": "2025-07-04 12:30:00",
            },
            **_MOCK_PROVENANCE,
        },
    ]
    return resources


def get_mock_bedrock_costs(days: int = 30) -> dict[str, Any]:
    """Return deterministic synthetic Bedrock token & cost metrics scaled by ``days``."""
    safe_days = max(1, int(days))
    scale = safe_days / 30.0

    base_models: list[dict[str, Any]] = [
        {
            "model_id": "anthropic.claude-3-5-sonnet-20241022-v2:0",
            "region": "us-east-1",
            "invocations": 18400,
            "input_tokens": 42_500_000,
            "output_tokens": 11_800_000,
            "cost_usd": 684.50,
        },
        {
            "model_id": "amazon.nova-pro-v1:0",
            "region": "us-east-1",
            "invocations": 26100,
            "input_tokens": 31_000_000,
            "output_tokens": 7_900_000,
            "cost_usd": 198.20,
        },
        {
            "model_id": "amazon.titan-embed-text-v2:0",
            "region": "us-west-2",
            "invocations": 142000,
            "input_tokens": 68_000_000,
            "output_tokens": 0,
            "cost_usd": 42.30,
        },
    ]

    scaled_models: list[dict[str, Any]] = []
    for base in base_models:
        invocations = max(1, round(base["invocations"] * scale))
        input_tokens = max(1, round(base["input_tokens"] * scale))
        output_tokens = (
            max(1, round(base["output_tokens"] * scale)) if base["output_tokens"] > 0 else 0
        )
        cost_usd = round(base["cost_usd"] * scale, 2)
        scaled_models.append(
            {
                "model_id": base["model_id"],
                "region": base["region"],
                "invocations": invocations,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cost_usd": cost_usd,
                "share_pct": 0.0,
            }
        )

    total_cost_usd = round(sum(m["cost_usd"] for m in scaled_models), 2)
    for model in scaled_models:
        model["share_pct"] = (
            round((model["cost_usd"] / total_cost_usd) * 100.0, 1)
            if total_cost_usd > 0
            else 0.0
        )

    return {
        "days": safe_days,
        "total_cost_usd": total_cost_usd,
        "total_invocations": sum(m["invocations"] for m in scaled_models),
        "total_input_tokens": sum(m["input_tokens"] for m in scaled_models),
        "total_output_tokens": sum(m["output_tokens"] for m in scaled_models),
        "models": scaled_models,
        **_MOCK_PROVENANCE,
    }


def get_mock_daily_costs(days: int = 30) -> list[dict[str, Any]]:
    """Return deterministic synthetic daily costs ending today UTC.

    The two most recent days include clear Bedrock (~3.2x) and EC2 (~1.85x)
    spend spikes so statistical anomaly detection reliably fires (z-score > 2.5).
    """
    safe_days = max(1, int(days))
    today = datetime.now(UTC).date()
    start_date = today - timedelta(days=safe_days - 1)

    service_baselines: list[tuple[str, float]] = [
        ("Amazon Elastic Compute Cloud - Compute", 146.47),
        ("Amazon Bedrock", 28.50),
        ("Amazon Relational Database Service", 26.57),
        ("Amazon Simple Storage Service", 4.22),
        ("AWS Lambda", 1.43),
    ]

    daily_points: list[dict[str, Any]] = []
    for day_idx in range(safe_days):
        day_date = start_date + timedelta(days=day_idx)
        days_from_end = (safe_days - 1) - day_idx

        for svc_idx, (service_name, baseline) in enumerate(service_baselines):
            # Deterministic small variation (+/-5%) around the baseline.
            wiggle = (((day_idx * 7 + svc_idx * 3) % 5) - 2) * 0.025
            cost = baseline * (1.0 + wiggle)

            # Inject deterministic spend anomalies on the 2 most recent days.
            if safe_days >= 4 and days_from_end in (0, 1):
                if service_name == "Amazon Bedrock":
                    multiplier = 3.45 if days_from_end == 0 else 3.15
                    cost = baseline * multiplier
                elif service_name == "Amazon Elastic Compute Cloud - Compute":
                    multiplier = 1.95 if days_from_end == 0 else 1.82
                    cost = baseline * multiplier

            daily_points.append(
                {
                    "date": day_date.isoformat(),
                    "service": service_name,
                    "cost_usd": round(cost, 2),
                    **_MOCK_PROVENANCE,
                }
            )

    return daily_points


__all__: list[str] = [
    "MOCK_NOTICE",
    "get_mock_bedrock_costs",
    "get_mock_daily_costs",
    "get_mock_resources",
]
