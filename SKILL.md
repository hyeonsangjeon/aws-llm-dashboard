---
name: aws-finops-readonly
description: >-
  Read-only AWS FinOps & LLM cost analytics via MCP or CLI. Use when hunting
  idle GPU/EC2 or RDS resources, breaking down Amazon Bedrock token costs by
  model, triaging AWS spend anomalies, listing cloud inventory, or running a
  FinOps optimization audit without write permissions.
---

# AWS FinOps Read-Only Skill (`aws-finops-readonly`)

Inspect AWS idle GPU/EC2 waste, Amazon Bedrock token spend, and daily billing anomalies from any MCP-capable coding agent or terminal using strictly read-only AWS APIs.

## Read-Only & Safety Guarantees

- **Strict API Allowlist**: Every live AWS client is wrapped by `ReadOnlyClientProxy` (`aws_finops/readonly.py`) and paired with the least-privilege policy in `iam/readonly-finops-policy.json`. Any mutating or non-allowlisted call raises `ReadOnlyViolationError`.
- **MCP Tool Annotations**: All 5 MCP tools declare `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`, and `openWorldHint: false`.
- **Default Sensitive Redaction**: 12-digit AWS account IDs, ARNs, access keys (`AKIA`/`ASIA`), IPv4 addresses, RDS endpoints, and EC2/VPC/EBS IDs are masked by default (`redacted: true`). Opt out explicitly only when needed with `--no-redact` or `AWS_FINOPS_REDACT=0`.
- **Explicit Synthetic `--mock` Mode**: Pass `--mock` (or set `AWS_FINOPS_MOCK=1`) to run offline with pure Python stdlib and deterministic synthetic fixtures clearly tagged with `is_mock: true` and `data_source: "synthetic_mock"`.
- **Loopback-Only HTTP Binding**: `--transport http` binds only to loopback hosts (`127.0.0.1`, `localhost`, `::1`) unless `--allow-remote-bind` is explicitly passed.

## 3-Line MCP Setup Snippets

> Add `"--mock"` to `args` for zero-credential offline testing. If installed via `pip`/`uv`, you can substitute `aws-finops-mcp` for `python3 -m aws_finops.mcp_server`.

### 1. Claude Code

```bash
claude mcp add aws-finops-readonly -- python3 -m aws_finops.mcp_server
```

Or drop a project-local `.mcp.json`:

```json
{"mcpServers": {"aws-finops-readonly": {"command": "python3", "args": ["-m", "aws_finops.mcp_server"]}}}
```

### 2. Codex CLI (`~/.codex/config.toml`)

```toml
[mcp_servers.aws_finops_readonly]
command = "python3"
args = ["-m", "aws_finops.mcp_server"]
```

### 3. GitHub Copilot CLI (`~/.copilot/mcp-config.json`)

```json
{"mcpServers": {"aws-finops-readonly": {"type": "local", "command": "python3", "args": ["-m", "aws_finops.mcp_server"]}}}
```

## Tool & CLI Quick Reference

All CLI commands support `--mock`, `--no-redact`, `--format table|json`, and repeatable `--region <name>`.

| MCP Tool (Read-Only) | Key Parameters | CLI Subcommand (`python3 -m aws_finops ...` / `aws-finops ...`) | Purpose |
| --- | --- | --- | --- |
| `aws_finops_idle_resources` | `cpu_threshold` (20.0), `gpu_only` (false), `include_stopped` (true), `min_rds_connections` (5) | `idle [--gpu-only] [--cpu-threshold 20.0] [--no-stopped] [--min-rds-connections 5]` | Flag idle GPU/EC2 instances, stopped EC2 with residual EBS costs, and idle RDS databases |
| `aws_finops_bedrock_costs` | `days` (30, 1–90) | `bedrock-costs [--days 30]` | Break down Amazon Bedrock spend, invocations, and input/output tokens per model |
| `aws_finops_cost_anomalies` | `days` (30, 3–90), `z_threshold` (2.0) | `anomalies [--days 30] [--z-threshold 2.0]` | Detect daily service spend spikes via z-score analysis and AWS Cost Anomaly Detection |
| `aws_finops_list_resources` | `service_type` (`EC2\|RDS\|Lambda\|S3`), `region`, `status`, `gpu_only` (false) | `resources [--service EC2\|RDS\|Lambda\|S3] [--region-filter <r>] [--status <s>] [--gpu-only]` | Inventory AWS resources with service, region, state, and GPU filters |
| `aws_finops_optimization_recommendations` | `{}` (none) | `recommendations` | Prioritize rightsizing, GPU scheduling, termination, and Bedrock model-tiering savings |
| *(MCP Server Launcher)* | `--transport stdio\|http`, `--host`, `--port`, `--allow-remote-bind` | `mcp [--transport stdio\|http] [--host 127.0.0.1] [--port 8765]` | Start the read-only JSON-RPC 2.0 MCP server directly from the CLI |

## Example FinOps Investigation Prompts

- **Idle GPU Hunt**: *"Call `aws_finops_idle_resources` with `gpu_only=true` and `cpu_threshold=20`. Summarize idle GPU instances by region, instance family, utilization, and estimated monthly savings, then cross-check with `aws_finops_list_resources` (`gpu_only=true`) to distinguish active prod inference nodes from idle sandboxes."*
- **Bedrock Token Spend Breakdown**: *"Call `aws_finops_bedrock_costs` for the last 30 days and `aws_finops_optimization_recommendations`. Identify which foundation model dominates spend share, compare input vs. output token ratios, and estimate savings from routing routine tasks to a budget tier."*
- **Sudden Spend Anomaly Triage**: *"Call `aws_finops_cost_anomalies` with `days=30` and `z_threshold=2.0`. For each high-severity spike, inspect the corresponding service with `aws_finops_idle_resources` or `aws_finops_bedrock_costs` and produce an evidence-backed root-cause brief without making any infrastructure changes."*

## Multi-Cloud FinOps Companion

Running workloads across both AWS and Azure? Pair this skill with [`hyeonsangjeon/azmeter`](https://github.com/hyeonsangjeon/azmeter) for read-only Azure subscription cost tracking and unified multi-cloud FinOps reviews.
