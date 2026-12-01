# aws-llm-dashboard

[English](README.md) | [한국어](README.ko.md)

**Read-only AWS FinOps MCP server, CLI, and 60-second Docker Streamlit dashboard** for auditing idle GPU/EC2 instances, Amazon Bedrock token spend, and daily cost anomalies.

Built for zero-risk cost inspection: every AWS call passes through a strict client-side read-only allowlist, sensitive AWS identifiers are masked by default, LLM analysis supports pluggable backends (`mock`, `ollama`, `openai`-compatible, `bedrock`) with SSRF guards, and `--mock` mode runs completely offline on pure Python stdlib.

![AWS FinOps Dashboard (Synthetic Demo Mode)](pic/dashboard-demo.png)

> **Demo data notice:** The screenshot above renders **synthetic `--mock` demo fixtures** (not real AWS billing or live account telemetry). Switch **Data Source** to **AWS Read-Only Live** in the sidebar with read-only IAM credentials to inspect real AWS accounts.

---

## Quick Start: 60-Second Self-Hosting (Docker Compose)

Boot the dashboard in synthetic demo mode with zero AWS credentials or API keys:

```bash
docker compose up
```

Open **`http://localhost:8501`**. By default, `docker-compose.yml` sets `AWS_FINOPS_MOCK=1`, `AWS_FINOPS_REDACT=1`, and `LLM_PROVIDER=mock`.

### Optional: Local Ollama LLM Profile

Run a private local Ollama container alongside the dashboard:

```bash
LLM_PROVIDER=ollama \
OLLAMA_BASE_URL=http://ollama:11434 \
LLM_ALLOWED_HOSTS=ollama \
  docker compose --profile ollama up
```

Pull a model once inside the container:

```bash
docker compose exec ollama ollama pull llama3.2
```

### Live Read-Only AWS Mode

1. Attach the least-privilege read-only policy [`iam/readonly-finops-policy.json`](iam/readonly-finops-policy.json) to your IAM user or role.
2. *(Optional)* If using `LLM_PROVIDER=bedrock`, also attach [`iam/optional-bedrock-invoke-policy.json`](iam/optional-bedrock-invoke-policy.json).
3. Copy `.env.example` to `.env`, set `AWS_FINOPS_MOCK=0` (and `AWS_DEFAULT_REGION`), uncomment the read-only `${HOME}/.aws:/home/appuser/.aws:ro` mount in `docker-compose.yml` (or pass AWS credentials via environment), and run `docker compose up`.

---

## 3-Line MCP Setup

Connect the read-only MCP server (`aws-finops-mcp` / `python3 -m aws_finops.mcp_server`) directly to your coding agent.

- **Instant offline trial:** include `"--mock"` in `args` (runs with zero AWS credentials and pure Python stdlib).
- **Live read-only AWS:** omit `"--mock"` and ensure your read-only AWS credentials/profile are configured.
- If installed via `pip` or `uv`, you can use `aws-finops-mcp` in place of `python3 -m aws_finops.mcp_server`.

### 1. Claude Code

```bash
# Instant offline demo (--mock); omit --mock for live read-only AWS
claude mcp add aws-finops-readonly -- python3 -m aws_finops.mcp_server --mock
```

Or add a project-local `.mcp.json` (remove `"--mock"` for live read-only AWS):

```json
{"mcpServers": {"aws-finops-readonly": {"command": "python3", "args": ["-m", "aws_finops.mcp_server", "--mock"]}}}
```

### 2. Codex CLI (`~/.codex/config.toml`)

```toml
[mcp_servers.aws_finops_readonly]
command = "python3"
args = ["-m", "aws_finops.mcp_server", "--mock"]  # remove "--mock" for live AWS
```

### 3. GitHub Copilot CLI (`~/.copilot/mcp-config.json`)

```json
{"mcpServers": {"aws-finops-readonly": {"type": "local", "command": "python3", "args": ["-m", "aws_finops.mcp_server", "--mock"]}}}
```

Portable agent skill metadata and prompt playbooks live in [`SKILL.md`](SKILL.md) (`aws-finops-readonly`).

---

## Cost-Saving Query Examples

### MCP Agent Prompts

- **Idle GPU audit:** *"Call `aws_finops_idle_resources` with `gpu_only=true` and `cpu_threshold=20`. Group idle GPU instances by region and instance family, estimate monthly savings, and cross-check with `aws_finops_list_resources` (`gpu_only=true`) so active prod inference nodes are not touched."*
- **Bedrock token spend breakdown:** *"Call `aws_finops_bedrock_costs` for the last 30 days and `aws_finops_optimization_recommendations`. Identify the highest-spend foundation model, compare input vs. output token volume, and quantify savings from routing routine prompts to a lower-cost tier."*
- **Spend anomaly triage:** *"Call `aws_finops_cost_anomalies` with `days=30` and `z_threshold=2.0`. For each `HIGH` spike, correlate with `aws_finops_idle_resources` or `aws_finops_bedrock_costs` and summarize likely causes without modifying any resources."*

### Direct CLI Examples (Synthetic `--mock` Output)

Every CLI subcommand supports `--mock`, `--no-redact`, `--format table|json`, and repeatable `--region <name>`.

```bash
aws-finops idle --gpu-only --mock
```

```text
[SYNTHETIC DEMO DATA — NOT REAL AWS BILLING]
Idle AWS Resources  [READ-ONLY] [REDACTED]
Summary: 2 idle resource(s) (GPU: 2) | Est. Monthly Savings: $2,299.36 | CPU Threshold: 20.0%

Resource ID  Name                   Service  Type          Region     Status     Cost/mo  Est. Savings/mo  Reason
───────────  ─────────────────────  ───────  ────────────  ─────────  ───────  ─────────  ───────────────  ──────────────────────────────────────────────────────
i-****10b2   demo-training-sandbox  EC2      p4d.24xlarge  us-west-2  running  $2,410.00        $1,687.00  Low GPU utilization (0.9%); Low CPU utilization (3.1%)
i-****10a1   demo-llm-eval-gpu      EC2      g5.2xlarge    us-east-1  running    $874.80          $612.36  Low GPU utilization (1.8%); Low CPU utilization (2.4%)
```

```bash
aws-finops bedrock-costs --days 30 --mock
```

```text
[SYNTHETIC DEMO DATA — NOT REAL AWS BILLING]
Amazon Bedrock Costs & Token Telemetry  [READ-ONLY] [REDACTED]
Window: 30d | Total Spend: $925.00 | Invocations: 186,500 | Tokens: 141,500,000 in / 19,700,000 out

Model ID                                   Region     Invocations  Input Tokens  Output Tokens  Cost (USD)  Share
─────────────────────────────────────────  ─────────  ───────────  ────────────  ─────────────  ──────────  ─────
anthropic.claude-3-5-sonnet-20241022-v2:0  us-east-1       18,400    42,500,000     11,800,000     $684.50  74.0%
amazon.nova-pro-v1:0                       us-east-1       26,100    31,000,000      7,900,000     $198.20  21.4%
amazon.titan-embed-text-v2:0               us-west-2      142,000    68,000,000              0      $42.30   4.6%
```

```bash
aws-finops anomalies --mock
```

```text
[SYNTHETIC DEMO DATA — NOT REAL AWS BILLING]
AWS Cost Anomalies  [READ-ONLY] [REDACTED]
Window: 30d (z >= 2.0) | Total Spend: $6,605.34 | Anomalies: 4

Date        Service                                  Actual  Baseline     Delta  Z-Score  Severity  Source
──────────  ──────────────────────────────────────  ───────  ────────  ────────  ───────  ────────  ───────────
2026-12-01  Amazon Elastic Compute Cloud - Compute  $285.62   $150.61  +$135.01     6.00  HIGH      statistical
2026-12-01  Amazon Bedrock                           $98.33    $30.59   +$67.74     6.03  HIGH      statistical
2026-11-30  Amazon Elastic Compute Cloud - Compute  $266.58   $146.47  +$120.11    16.40  HIGH      statistical
2026-11-30  Amazon Bedrock                           $89.77    $28.47   +$61.30    43.05  HIGH      statistical
```

```bash
aws-finops recommendations --mock
```

```text
[SYNTHETIC DEMO DATA — NOT REAL AWS BILLING]
FinOps Optimization Recommendations  [READ-ONLY] [REDACTED]
Recommendations: 6 | Total Est. Monthly Savings: $2,781.68

Priority  Service  Resource ID                                Region          Type                          Est. Savings/mo  Reason
────────  ───────  ─────────────────────────────────────────  ──────────────  ────────────────────────────  ───────────────  ────────────────────────────────────────────────────────────────────────
HIGH      EC2      i-****10b2                                 us-west-2       GPU Rightsizing / Scheduling        $1,687.00  Low GPU utilization (0.9%); Low CPU utilization (3.1%)
HIGH      EC2      i-****10a1                                 us-east-1       GPU Rightsizing / Scheduling          $612.36  Low GPU utilization (1.8%); Low CPU utilization (2.4%)
HIGH      Bedrock  anthropic.claude-3-5-sonnet-20241022-v2:0  us-east-1       Model Tiering                         $171.12  High-cost frontier model represents 74.0% of Bedrock spend ($684.50/30d)
MEDIUM    EC2      i-****10d4                                 ap-northeast-2  Downsizing                            $138.20  Low CPU utilization (6.2%)
MEDIUM    RDS      demo-analytics-pg-dev                      us-east-1       Downsizing                            $124.80  Low database connections (2 < 5)
LOW       EC2      i-****10e5                                 us-east-1       Termination                            $48.20  Instance is stopped and still incurs attached EBS charges
```

### MCP Tools & CLI Reference

| MCP Tool (`readOnlyHint: true`) | CLI Subcommand (`aws-finops ...`) | What It Audits |
| --- | --- | --- |
| `aws_finops_idle_resources` | `idle [--gpu-only] [--cpu-threshold 20.0] [--no-stopped] [--min-rds-connections 5]` | Low-utilization GPU/EC2, stopped EC2 with EBS charges, low-connection RDS |
| `aws_finops_bedrock_costs` | `bedrock-costs [--days 30]` | Per-model Bedrock spend, invocations, and input/output token counts |
| `aws_finops_cost_anomalies` | `anomalies [--days 30] [--z-threshold 2.0]` | Daily service spend spikes (statistical z-score + AWS Cost Anomaly Detection) |
| `aws_finops_list_resources` | `resources [--service EC2\|RDS\|Lambda\|S3] [--region-filter <r>] [--status <s>] [--gpu-only]` | Filtered EC2, RDS, Lambda, and S3 inventory |
| `aws_finops_optimization_recommendations` | `recommendations` | Prioritized rightsizing, GPU scheduling, termination, and Bedrock tiering actions |
| *(MCP server launcher)* | `mcp [--transport stdio\|http] [--host 127.0.0.1] [--port 8765]` | Runs the JSON-RPC 2.0 MCP server (stdio or loopback HTTP) |

---

## Architecture Overview

```text
Claude Code / Codex / Copilot CLI        Browser (localhost:8501)        Terminal
              │                                    │                         │
              ▼                                    ▼                         ▼
   aws_finops/mcp_server.py                     app.py               aws_finops/cli.py
              └─────────────────────────┬──────────┴─────────────────────────┘
                                        ▼
                            AWSFinOpsCollector (aws_finops/collector.py)
                              ├── --mock  ──▶ Deterministic synthetic fixtures
                              └── Live    ──▶ ReadOnlyClientProxy (allowlist) ──▶ AWS Read-Only APIs
                                        │
                                        ▼
                       Default Redactor (aws_finops/readonly.py)
                                        │
                                        ▼
              Pluggable LLM Layer + SSRF Guard (aws_finops/llm_provider.py)
                   mock | ollama (loopback) | openai-compatible | bedrock
```

See [`pic/flow.png`](pic/flow.png) for the original high-level request/response flow diagram.

---

## Security & Read-Only Guarantees

- **Client-side read-only allowlist (`ReadOnlyClientProxy`):** Every boto3 client is wrapped in `aws_finops/readonly.py`. Mutating or non-allowlisted AWS API calls raise `ReadOnlyViolationError` before any network request leaves the process, and all 5 MCP tools declare `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`, and `openWorldHint: false`.
- **Least-privilege IAM separation:** [`iam/readonly-finops-policy.json`](iam/readonly-finops-policy.json) grants only `Describe*`/`List*`/`Get*` inventory, CloudWatch, Cost Explorer, and `bedrock:ListFoundationModels` actions. Model invocation is isolated in [`iam/optional-bedrock-invoke-policy.json`](iam/optional-bedrock-invoke-policy.json).
- **Default sensitive redaction:** 12-digit AWS account IDs, ARNs, access keys (`AKIA`/`ASIA`), IPv4 addresses, RDS hostnames, and EC2/VPC/subnet/EBS/ENI IDs (`i-****10b2`) are masked automatically (`AWS_FINOPS_REDACT=1`). Opt out only when needed via `--no-redact` or `AWS_FINOPS_REDACT=0`.
- **SSRF & loopback guards:** `aws_finops/llm_provider.py` validates every Ollama and OpenAI-compatible URL before opening a socket — blocking non-HTTP(S) schemes, URL credentials/fragments, HTTP redirects, cloud metadata hosts/IPs (`169.254.169.254`, `fd00:ec2::254`, `metadata.google.internal`), link-local/multicast/unspecified ranges, non-loopback Ollama hosts (unless allowlisted in `LLM_ALLOWED_HOSTS`), and private IPs on OpenAI-compatible endpoints (unless `OPENAI_ALLOW_PRIVATE_ENDPOINTS=1` or `LLM_ALLOWED_HOSTS`). Likewise, `aws-finops mcp --transport http` binds only to loopback (`127.0.0.1`, `localhost`, `::1`) unless `--allow-remote-bind` is explicitly passed.
- **Portable Agent Skill:** Ready-to-load MCP rules and FinOps investigation prompts in [`SKILL.md`](SKILL.md).

---

## LLM Backend Matrix

| `LLM_PROVIDER` | Environment Variables | Default Target / Model | SSRF / IAM Policy |
| --- | --- | --- | --- |
| `mock` *(default)* | `LLM_PROVIDER=mock` | Deterministic offline analyzer | Zero network calls, zero credentials |
| `ollama` | `OLLAMA_BASE_URL`, `OLLAMA_MODEL`, `LLM_ALLOWED_HOSTS` | `http://127.0.0.1:11434` · `llama3.2` | Loopback-only by default; add Docker service host (e.g. `ollama`) via `LLM_ALLOWED_HOSTS`; metadata IPs & redirects always blocked |
| `openai` | `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `OPENAI_MODEL`, `OPENAI_ALLOW_PRIVATE_ENDPOINTS`, `LLM_ALLOWED_HOSTS` | `gpt-4o-mini` | Public HTTPS/HTTP or loopback; private RFC1918 IPs blocked unless `OPENAI_ALLOW_PRIVATE_ENDPOINTS=1` or `LLM_ALLOWED_HOSTS`; metadata IPs & redirects always blocked |
| `bedrock` | `BEDROCK_MODEL_ID`, `AWS_DEFAULT_REGION`, `AWS_PROFILE` | `us.anthropic.claude-3-5-sonnet-20241022-v2:0` | Uses AWS SDK via `ReadOnlyClientProxy`; requires [`iam/optional-bedrock-invoke-policy.json`](iam/optional-bedrock-invoke-policy.json) |

---

## Local Development & Testing

Requires Python 3.11+ (3.12 recommended) and [`uv`](https://docs.astral.sh/uv/):

```bash
uv sync --extra dev --python 3.12
uv run pytest
uv run ruff check
```

Run the Streamlit dashboard locally in synthetic demo mode:

```bash
AWS_FINOPS_MOCK=1 LLM_PROVIDER=mock uv run streamlit run app.py
```

Run the CLI directly in mock mode:

```bash
uv run aws-finops idle --mock
uv run aws-finops bedrock-costs --days 30 --mock
```

---

## Multi-Cloud FinOps

Running workloads across both AWS and Azure? Pair `aws-llm-dashboard` with **[`hyeonsangjeon/azmeter`](https://github.com/hyeonsangjeon/azmeter)** — *Terminal meter: Azure cost-to-date vs monthly budget, per subscription*. Together they give lightweight, read-only AWS (MCP + CLI + dashboard) and Azure (terminal budget meter) cost tracking from the same terminal or coding-agent workflow.

---

## Legacy Reference Samples

The `bedrock_agent/` Streamlit workshop demo (configured via `BEDROCK_AGENT_ID` and `BEDROCK_AGENT_ALIAS_ID`) and `examples/` scripts are preserved as legacy reference samples.
