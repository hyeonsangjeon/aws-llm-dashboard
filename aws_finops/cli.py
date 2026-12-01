"""Pure-stdlib read-only AWS FinOps CLI and MCP launcher."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from typing import Any

from . import mcp_server
from .collector import AWSFinOpsCollector, is_gpu_instance_type

MOCK_BANNER = "[SYNTHETIC DEMO DATA — NOT REAL AWS BILLING]"

_SERVICE_CANONICAL: dict[str, str] = {
    "ec2": "EC2",
    "rds": "RDS",
    "lambda": "Lambda",
    "s3": "S3",
}


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _env_falsy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"0", "false", "no", "off"}


def _normalize_service_type(value: str) -> str:
    return _SERVICE_CANONICAL.get(value.strip().lower(), value.strip())


def _format_usd(amount: Any) -> str:
    try:
        return f"${float(amount):,.2f}"
    except (TypeError, ValueError):
        return "$0.00"


def _format_int(value: Any) -> str:
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "0"


def _render_table(
    headers: list[str],
    rows: list[list[str]],
    right_align: set[int] | None = None,
) -> str:
    """Render a clean aligned Unicode box-line table using pure stdlib."""
    align_right = right_align or set()
    widths = [len(h) for h in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            if idx < len(widths):
                widths[idx] = max(widths[idx], len(cell))

    def _fmt_row(cells: list[str]) -> str:
        formatted: list[str] = []
        for idx, width in enumerate(widths):
            cell = cells[idx] if idx < len(cells) else ""
            formatted.append(cell.rjust(width) if idx in align_right else cell.ljust(width))
        return "  ".join(formatted)

    sep = "  ".join("─" * width for width in widths)
    lines = [_fmt_row(headers), sep]
    for row in rows:
        lines.append(_fmt_row(row))
    return "\n".join(lines)


def _render_header(title: str, data: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    if data.get("is_mock"):
        lines.append(MOCK_BANNER)
    badges = ["[READ-ONLY]"]
    badges.append("[REDACTED]" if data.get("redacted") else "[UNREDACTED]")
    lines.append(f"{title}  {' '.join(badges)}")
    return lines


def _format_idle_table(data: dict[str, Any]) -> str:
    summary = data.get("summary") or {}
    items = data.get("items") or []
    lines = _render_header("Idle AWS Resources", data)
    lines.append(
        f"Summary: {summary.get('idle_count', len(items))} idle resource(s) "
        f"(GPU: {summary.get('idle_gpu_count', 0)}) | "
        f"Est. Monthly Savings: {_format_usd(summary.get('estimated_monthly_savings_usd', 0.0))} | "
        f"CPU Threshold: {summary.get('cpu_threshold', 20.0)}%"
    )
    lines.append("")

    if not items:
        lines.append("No idle resources found matching the current filters.")
        return "\n".join(lines)

    headers = [
        "Resource ID",
        "Name",
        "Service",
        "Type",
        "Region",
        "Status",
        "Cost/mo",
        "Est. Savings/mo",
        "Reason",
    ]
    rows = [
        [
            str(item.get("resource_id", "")),
            str(item.get("name", "") or "-"),
            str(item.get("service_type", "")),
            str(item.get("instance_type", "") or "-"),
            str(item.get("region", "")),
            str(item.get("status", "")),
            _format_usd(item.get("current_monthly_cost_usd", 0.0)),
            _format_usd(item.get("estimated_monthly_savings_usd", 0.0)),
            str(item.get("reason", "")),
        ]
        for item in items
    ]
    lines.append(_render_table(headers, rows, right_align={6, 7}))
    return "\n".join(lines)


def _format_bedrock_table(data: dict[str, Any]) -> str:
    models = data.get("models") or []
    lines = _render_header("Amazon Bedrock Costs & Token Telemetry", data)
    lines.append(
        f"Window: {data.get('days', 30)}d | "
        f"Total Spend: {_format_usd(data.get('total_cost_usd', 0.0))} | "
        f"Invocations: {_format_int(data.get('total_invocations', 0))} | "
        f"Tokens: {_format_int(data.get('total_input_tokens', 0))} in / "
        f"{_format_int(data.get('total_output_tokens', 0))} out"
    )
    lines.append("")

    if not models:
        lines.append("No Bedrock model usage or cost records found.")
        return "\n".join(lines)

    headers = [
        "Model ID",
        "Region",
        "Invocations",
        "Input Tokens",
        "Output Tokens",
        "Cost (USD)",
        "Share",
    ]
    rows = [
        [
            str(m.get("model_id", "")),
            str(m.get("region", "")),
            _format_int(m.get("invocations", 0)),
            _format_int(m.get("input_tokens", 0)),
            _format_int(m.get("output_tokens", 0)),
            _format_usd(m.get("cost_usd", 0.0)),
            f"{float(m.get('share_pct', 0.0)):.1f}%",
        ]
        for m in models
    ]
    lines.append(_render_table(headers, rows, right_align={2, 3, 4, 5, 6}))
    return "\n".join(lines)


def _format_anomalies_table(data: dict[str, Any]) -> str:
    anomalies = data.get("anomalies") or []
    lines = _render_header("AWS Cost Anomalies", data)
    lines.append(
        f"Window: {data.get('days', 30)}d (z >= {data.get('z_threshold', 2.0)}) | "
        f"Total Spend: {_format_usd(data.get('total_cost_usd', 0.0))} | "
        f"Anomalies: {data.get('anomaly_count', len(anomalies))}"
    )
    lines.append("")

    if not anomalies:
        lines.append("No spend anomalies detected for the selected window and threshold.")
        return "\n".join(lines)

    headers = [
        "Date",
        "Service",
        "Actual",
        "Baseline",
        "Delta",
        "Z-Score",
        "Severity",
        "Source",
    ]
    rows = [
        [
            str(a.get("date", "")),
            str(a.get("service", "")),
            _format_usd(a.get("actual_cost_usd", 0.0)),
            _format_usd(a.get("baseline_avg_usd", 0.0)),
            f"+{_format_usd(a.get('delta_usd', 0.0))}",
            f"{float(a.get('z_score', 0.0)):.2f}",
            str(a.get("severity", "")).upper(),
            str(a.get("source", "")),
        ]
        for a in anomalies
    ]
    lines.append(_render_table(headers, rows, right_align={2, 3, 4, 5}))
    return "\n".join(lines)


def _resource_spec(resource: dict[str, Any]) -> str:
    details = resource.get("details") or {}
    for key in ("instance_type", "instance_class", "runtime", "storage_class"):
        val = details.get(key)
        if val:
            return str(val)
    return "-"


def _format_resources_table(data: dict[str, Any]) -> str:
    resources = data.get("resources") or []
    lines = _render_header("AWS Resources", data)
    lines.append(f"Count: {data.get('count', len(resources))} resource(s)")
    lines.append("")

    if not resources:
        lines.append("No resources matched the current filters.")
        return "\n".join(lines)

    headers = [
        "Resource ID",
        "Name",
        "Service",
        "Region",
        "Status",
        "Spec",
        "GPU",
        "Cost/mo",
    ]
    rows: list[list[str]] = []
    for res in resources:
        tags = res.get("tags") if isinstance(res.get("tags"), dict) else {}
        details = res.get("details") if isinstance(res.get("details"), dict) else {}
        service = str(res.get("service_type", ""))
        if service == "EC2":
            gpu_flag = (
                "yes"
                if (details.get("is_gpu") or is_gpu_instance_type(details.get("instance_type")))
                else "no"
            )
        else:
            gpu_flag = "-"
        rows.append(
            [
                str(res.get("resource_id", "")),
                str(tags.get("Name", "") or "-"),
                service,
                str(res.get("region", "")),
                str(res.get("status", "")),
                _resource_spec(res),
                gpu_flag,
                _format_usd(res.get("cost", 0.0)),
            ]
        )
    lines.append(_render_table(headers, rows, right_align={7}))
    return "\n".join(lines)


def _format_recommendations_table(data: dict[str, Any]) -> str:
    recommendations = data.get("recommendations") or []
    lines = _render_header("FinOps Optimization Recommendations", data)
    lines.append(
        f"Recommendations: {data.get('count', len(recommendations))} | "
        f"Total Est. Monthly Savings: "
        f"{_format_usd(data.get('total_estimated_monthly_savings_usd', 0.0))}"
    )
    lines.append("")

    if not recommendations:
        lines.append("No optimization recommendations at this time.")
        return "\n".join(lines)

    headers = [
        "Priority",
        "Service",
        "Resource ID",
        "Region",
        "Type",
        "Est. Savings/mo",
        "Reason",
    ]
    rows = [
        [
            str(rec.get("priority", "")).upper(),
            str(rec.get("service_type", "")),
            str(rec.get("resource_id", "")),
            str(rec.get("region", "")),
            str(rec.get("recommendation_type", "")),
            _format_usd(rec.get("estimated_monthly_savings_usd", 0.0)),
            str(rec.get("reason", "")),
        ]
        for rec in recommendations
    ]
    lines.append(_render_table(headers, rows, right_align={5}))
    return "\n".join(lines)


def _add_shared_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--mock",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Use deterministic synthetic demo data (also enabled via AWS_FINOPS_MOCK=1).",
    )
    parser.add_argument(
        "--no-redact",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Disable default sensitive ID/account redaction (also via AWS_FINOPS_REDACT=0).",
    )
    parser.add_argument(
        "--format",
        dest="output_format",
        choices=["table", "json"],
        default=argparse.SUPPRESS,
        help="Output format: table or json (default: table).",
    )
    parser.add_argument(
        "--region",
        action="append",
        dest="regions",
        default=argparse.SUPPRESS,
        help="Target AWS region (repeatable, e.g., --region us-east-1).",
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the ``aws-finops`` CLI parser with shared subcommand options."""
    common = argparse.ArgumentParser(add_help=False)
    _add_shared_options(common)

    parser = argparse.ArgumentParser(
        prog="aws-finops",
        description=(
            "Read-only AWS FinOps CLI for idle GPU/EC2 detection, Bedrock token costs, "
            "spend anomalies, and MCP server access."
        ),
    )
    parser.set_defaults(mock=False, no_redact=False, output_format="table", regions=None)
    _add_shared_options(parser)

    subparsers = parser.add_subparsers(dest="command", required=True)

    idle_parser = subparsers.add_parser(
        "idle",
        parents=[common],
        help="Detect idle GPU/EC2 instances, stopped EC2 instances, and low-connection RDS.",
    )
    idle_parser.add_argument(
        "--gpu-only",
        action="store_true",
        default=False,
        help="Show only GPU/ML accelerator EC2 instances.",
    )
    idle_parser.add_argument(
        "--cpu-threshold",
        type=float,
        default=20.0,
        help="CPU/GPU utilization percentage threshold (default: 20.0).",
    )
    idle_parser.add_argument(
        "--no-stopped",
        action="store_true",
        default=False,
        help="Exclude stopped EC2 instances.",
    )
    idle_parser.add_argument(
        "--min-rds-connections",
        type=int,
        default=5,
        help="Minimum RDS DatabaseConnections threshold (default: 5).",
    )

    bedrock_parser = subparsers.add_parser(
        "bedrock-costs",
        parents=[common],
        help="Show Amazon Bedrock spend and token telemetry broken down by model.",
    )
    bedrock_parser.add_argument(
        "--days",
        type=int,
        default=30,
        help="Lookback window in days, 1 to 90 (default: 30).",
    )

    anomalies_parser = subparsers.add_parser(
        "anomalies",
        parents=[common],
        help="Detect daily AWS spend spikes using z-score analysis.",
    )
    anomalies_parser.add_argument(
        "--days",
        type=int,
        default=30,
        help="Lookback window in days, 3 to 90 (default: 30).",
    )
    anomalies_parser.add_argument(
        "--z-threshold",
        type=float,
        default=2.0,
        help="Minimum z-score required to report a spend anomaly (default: 2.0).",
    )

    resources_parser = subparsers.add_parser(
        "resources",
        parents=[common],
        help="List AWS resources with optional service, region, status, and GPU filters.",
    )
    resources_parser.add_argument(
        "--service",
        type=_normalize_service_type,
        choices=["EC2", "RDS", "Lambda", "S3"],
        default=None,
        help="Filter by AWS service type (EC2, RDS, Lambda, S3).",
    )
    resources_parser.add_argument(
        "--region-filter",
        type=str,
        default=None,
        help="Filter listed resources to a single AWS region (e.g., us-east-1).",
    )
    resources_parser.add_argument(
        "--status",
        type=str,
        default=None,
        help="Filter by resource status (e.g., running, stopped, available).",
    )
    resources_parser.add_argument(
        "--gpu-only",
        action="store_true",
        default=False,
        help="Show only GPU/ML accelerator EC2 instances.",
    )

    subparsers.add_parser(
        "recommendations",
        parents=[common],
        help="Generate prioritized FinOps optimization recommendations.",
    )

    mcp_parser = subparsers.add_parser(
        "mcp",
        help="Run the read-only AWS FinOps MCP server (stdio or HTTP).",
    )
    mcp_parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help="MCP transport protocol (default: stdio).",
    )
    mcp_parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="HTTP bind host (default: 127.0.0.1).",
    )
    mcp_parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="HTTP bind port (default: 8765).",
    )
    mcp_parser.add_argument(
        "--allow-remote-bind",
        action="store_true",
        default=False,
        help="Explicitly allow binding HTTP transport to a non-loopback host.",
    )
    mcp_parser.add_argument(
        "--mock",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Use deterministic synthetic demo data (also enabled via AWS_FINOPS_MOCK=1).",
    )
    mcp_parser.add_argument(
        "--no-redact",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Disable default sensitive ID/account redaction (also via AWS_FINOPS_REDACT=0).",
    )
    mcp_parser.add_argument(
        "--region",
        action="append",
        dest="regions",
        default=argparse.SUPPRESS,
        help="Target AWS region (repeatable).",
    )

    return parser


def _delegate_mcp(args: argparse.Namespace) -> int:
    mcp_argv: list[str] = [
        "--transport",
        args.transport,
        "--host",
        args.host,
        "--port",
        str(args.port),
    ]
    if args.allow_remote_bind:
        mcp_argv.append("--allow-remote-bind")
    if args.mock:
        mcp_argv.append("--mock")
    if args.no_redact:
        mcp_argv.append("--no-redact")
    for region in args.regions or []:
        mcp_argv.extend(["--region", region])
    return mcp_server.main(mcp_argv)


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``aws-finops`` and ``python -m aws_finops``."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "mcp":
        return _delegate_mcp(args)

    use_mock = bool(args.mock or _env_truthy("AWS_FINOPS_MOCK"))
    redact = not (bool(args.no_redact) or _env_falsy("AWS_FINOPS_REDACT"))
    regions = list(args.regions) if args.regions else None

    collector = AWSFinOpsCollector(mock=use_mock, redact=redact, regions=regions)

    if args.command == "idle":
        if not math.isfinite(args.cpu_threshold) or not 0.0 <= args.cpu_threshold <= 100.0:
            print("Error: --cpu-threshold must be between 0 and 100.", file=sys.stderr)
            return 2
        if args.min_rds_connections < 0:
            print("Error: --min-rds-connections must be >= 0.", file=sys.stderr)
            return 2
        data = collector.get_idle_resources(
            cpu_threshold=args.cpu_threshold,
            gpu_only=args.gpu_only,
            include_stopped=not args.no_stopped,
            min_rds_connections=args.min_rds_connections,
        )
        formatter = _format_idle_table
    elif args.command == "bedrock-costs":
        if not 1 <= args.days <= 90:
            print("Error: --days must be between 1 and 90.", file=sys.stderr)
            return 2
        data = collector.get_bedrock_costs(days=args.days)
        formatter = _format_bedrock_table
    elif args.command == "anomalies":
        if not 3 <= args.days <= 90:
            print("Error: --days must be between 3 and 90.", file=sys.stderr)
            return 2
        if not math.isfinite(args.z_threshold) or args.z_threshold <= 0:
            print("Error: --z-threshold must be > 0.", file=sys.stderr)
            return 2
        data = collector.get_cost_anomalies(days=args.days, z_threshold=args.z_threshold)
        formatter = _format_anomalies_table
    elif args.command == "resources":
        data = collector.list_resources(
            service_type=args.service,
            region=args.region_filter,
            status=args.status,
            gpu_only=args.gpu_only,
        )
        formatter = _format_resources_table
    elif args.command == "recommendations":
        data = collector.get_optimization_recommendations()
        formatter = _format_recommendations_table
    else:  # pragma: no cover - argparse enforces valid subcommands
        parser.error(f"Unknown command: {args.command}")
        return 2

    if args.output_format == "json":
        print(json.dumps(data, indent=2, default=str))
    else:
        print(formatter(data))
    return 0


__all__: list[str] = [
    "MOCK_BANNER",
    "build_parser",
    "main",
]

if __name__ == "__main__":
    raise SystemExit(main())
