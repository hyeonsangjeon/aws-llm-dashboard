# aws-llm-dashboard

[한국어](README.ko.md) | [English](README.md)

유휴 GPU/EC2 인스턴스, Amazon Bedrock 토큰 비용, 일별 비용 이상 징후를 안전하게 점검하는 **읽기 전용 AWS FinOps MCP 서버 · CLI · 60초 Docker Streamlit 대시보드**입니다.

쓰기 권한 없이 AWS 비용과 리소스를 분석할 수 있도록 설계했습니다. 모든 라이브 AWS 호출은 클라이언트 측 읽기 전용 화이트리스트를 거치며, 계정 ID·리소스 ID 같은 민감 정보는 기본으로 마스킹합니다. LLM 분석 백엔드(`mock`, `ollama`, `openai` 호환, `bedrock`)를 자유롭게 교체할 수 있고, `--mock` 모드를 쓰면 외부 라이브러리나 AWS 자격 증명 없이 오프라인에서 바로 실행됩니다.

![AWS FinOps 대시보드 (Synthetic Demo Mode)](pic/dashboard-demo.png)

> **데모 데이터 안내:** 위 스크린샷은 **합성 `--mock` 데모 데이터**로 렌더링한 화면이며 실제 AWS 과금이나 라이브 계정 데이터가 아닙니다. 실제 AWS 계정을 조회하려면 읽기 전용 IAM 자격 증명을 설정한 뒤 사이드바의 **Data Source**를 **AWS Read-Only Live**로 전환하세요.

---

## 60초 셀프 호스팅 (Docker Compose)

AWS 자격 증명이나 API 키 없이 합성 데모 모드로 대시보드를 바로 실행할 수 있습니다.

```bash
docker compose up
```

브라우저에서 **`http://localhost:8501`**을 여세요. 기본 `docker-compose.yml` 설정은 `AWS_FINOPS_MOCK=1`, `AWS_FINOPS_REDACT=1`, `LLM_PROVIDER=mock`입니다.

### 선택 사항: 로컬 Ollama 프로필 실행

대시보드와 함께 로컬 Ollama 컨테이너를 띄워 프라이빗하게 분석할 수 있습니다.

```bash
LLM_PROVIDER=ollama \
OLLAMA_BASE_URL=http://ollama:11434 \
LLM_ALLOWED_HOSTS=ollama \
  docker compose --profile ollama up
```

최초 1회 컨테이너 안에서 사용할 모델을 받아 두세요.

```bash
docker compose exec ollama ollama pull llama3.2
```

### 실제 AWS 읽기 전용 모드 연결

1. 최소 권한 읽기 전용 정책 [`iam/readonly-finops-policy.json`](iam/readonly-finops-policy.json)을 IAM 사용자나 역할에 연결합니다.
2. *(선택)* `LLM_PROVIDER=bedrock`을 사용할 경우 [`iam/optional-bedrock-invoke-policy.json`](iam/optional-bedrock-invoke-policy.json)을 함께 연결합니다.
3. `.env.example`을 `.env`로 복사해 `AWS_FINOPS_MOCK=0`(및 `AWS_DEFAULT_REGION`)을 지정하고, `docker-compose.yml`의 읽기 전용 `${HOME}/.aws:/home/appuser/.aws:ro` 볼륨 주석을 해제(또는 환경 변수로 자격 증명 전달)한 뒤 `docker compose up`을 실행합니다.

---

## 3줄 MCP 연동 설정

코딩 에이전트에 읽기 전용 MCP 서버(`aws-finops-mcp` 또는 `python3 -m aws_finops.mcp_server`)를 바로 연결할 수 있습니다.

- **오프라인 즉시 체험:** `args`에 `"--mock"`을 넣으면 AWS 자격 증명 없이 Python 표준 라이브러리만으로 동작합니다.
- **실제 AWS 읽기 전용 조회:** `"--mock"`을 빼고 읽기 전용 AWS 자격 증명/프로필을 사용하세요.
- `pip`이나 `uv`로 패키지를 설치했다면 `python3 -m aws_finops.mcp_server` 대신 `aws-finops-mcp`를 바로 쓸 수 있습니다.

### 1. Claude Code

```bash
# 오프라인 데모(--mock) / 실제 AWS 조회 시 --mock 제거
claude mcp add aws-finops-readonly -- python3 -m aws_finops.mcp_server --mock
```

프로젝트 루트에 `.mcp.json`으로 둘 수도 있습니다(실제 AWS 조회 시 `"--mock"` 제거):

```json
{"mcpServers": {"aws-finops-readonly": {"command": "python3", "args": ["-m", "aws_finops.mcp_server", "--mock"]}}}
```

### 2. Codex CLI (`~/.codex/config.toml`)

```toml
[mcp_servers.aws_finops_readonly]
command = "python3"
args = ["-m", "aws_finops.mcp_server", "--mock"]  # 실제 AWS 조회 시 "--mock" 제거
```

### 3. GitHub Copilot CLI (`~/.copilot/mcp-config.json`)

```json
{"mcpServers": {"aws-finops-readonly": {"type": "local", "command": "python3", "args": ["-m", "aws_finops.mcp_server", "--mock"]}}}
```

에이전트 간 이식 가능한 스킬 정의와 점검 프롬프트는 [`SKILL.md`](SKILL.md)(`aws-finops-readonly`)에 정리되어 있습니다.

---

## 비용 절감 질의 예시

### MCP 에이전트 프롬프트 예시

- **유휴 GPU 점검:** *"Call `aws_finops_idle_resources` with `gpu_only=true` and `cpu_threshold=20`. 리전과 인스턴스 패밀리별로 유휴 GPU와 예상 월간 절감액을 정리하고, `aws_finops_list_resources` (`gpu_only=true`)와 대조해 운영 중인 추론 노드가 섞이지 않았는지 확인해 줘."*
- **Bedrock 토큰 비용 분석:** *"최근 30일 `aws_finops_bedrock_costs`와 `aws_finops_optimization_recommendations`를 조회해 비용 비중이 가장 큰 모델, 입출력 토큰 비율, 단순 작업의 하위 모델 라우팅 시 절감 효과를 정리해 줘."*
- **비용 급증 원인 추적:** *"`aws_finops_cost_anomalies` (`days=30`, `z_threshold=2.0`)에서 `HIGH` 등급 급증 건을 찾고, 해당 서비스를 `aws_finops_idle_resources`나 `aws_finops_bedrock_costs`로 교차 확인해 인프라 변경 없이 원인 요약서를 작성해 줘."*

### CLI 직접 실행 예시 (합성 `--mock` 출력)

모든 하위 명령은 `--mock`, `--no-redact`, `--format table|json`, 반복 가능한 `--region <리전>` 옵션을 지원합니다.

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

### MCP 도구 및 CLI 요약

| MCP 도구 (`readOnlyHint: true`) | CLI 하위 명령 (`aws-finops ...`) | 점검 대상 |
| --- | --- | --- |
| `aws_finops_idle_resources` | `idle [--gpu-only] [--cpu-threshold 20.0] [--no-stopped] [--min-rds-connections 5]` | 저활용 GPU/EC2, EBS 비용이 남는 중지 EC2, 연결 수가 적은 RDS |
| `aws_finops_bedrock_costs` | `bedrock-costs [--days 30]` | 모델별 Bedrock 비용, 호출 수, 입출력 토큰 사용량 |
| `aws_finops_cost_anomalies` | `anomalies [--days 30] [--z-threshold 2.0]` | 일별 서비스 지출 급증 탐지 (통계 z-score + AWS Cost Anomaly Detection) |
| `aws_finops_list_resources` | `resources [--service EC2\|RDS\|Lambda\|S3] [--region-filter <r>] [--status <s>] [--gpu-only]` | 서비스·리전·상태·GPU 필터 기반 EC2/RDS/Lambda/S3 인벤토리 |
| `aws_finops_optimization_recommendations` | `recommendations` | GPU 스케줄링, 다운사이징, 미사용 종료, Bedrock 모델 티어링 우선순위 권고 |
| *(MCP 서버 실행기)* | `mcp [--transport stdio\|http] [--host 127.0.0.1] [--port 8765]` | JSON-RPC 2.0 MCP 서버 실행 (stdio 또는 루프백 HTTP) |

---

## 아키텍처 개요

```text
Claude Code / Codex / Copilot CLI        브라우저 (localhost:8501)        터미널
              │                                    │                         │
              ▼                                    ▼                         ▼
   aws_finops/mcp_server.py                     app.py               aws_finops/cli.py
              └─────────────────────────┬──────────┴─────────────────────────┘
                                        ▼
                            AWSFinOpsCollector (aws_finops/collector.py)
                              ├── --mock  ──▶ 결정론적 합성 데모 데이터
                              └── Live    ──▶ ReadOnlyClientProxy (허용 목록) ──▶ AWS 읽기 전용 API
                                        │
                                        ▼
                        기본 민감정보 마스킹 (aws_finops/readonly.py)
                                        │
                                        ▼
               플러거블 LLM 백엔드 + SSRF 가드 (aws_finops/llm_provider.py)
                    mock | ollama (루프백) | openai 호환 | bedrock
```

초기 요청/응답 흐름도는 [`pic/flow.png`](pic/flow.png)에서 확인할 수 있습니다.

---

## 보안 및 읽기 전용 보장

- **클라이언트 측 읽기 전용 화이트리스트 (`ReadOnlyClientProxy`):** 모든 `boto3` 클라이언트를 `aws_finops/readonly.py` 프록시로 감쌉니다. 허용 목록 밖의 변경·삭제 API는 네트워크 요청 전에 `ReadOnlyViolationError`로 차단되며, 5개 MCP 도구 모두 `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`, `openWorldHint: false`를 선언합니다.
- **최소 권한 IAM 분리:** [`iam/readonly-finops-policy.json`](iam/readonly-finops-policy.json)은 `Describe*`/`List*`/`Get*` 리소스 조회, CloudWatch, Cost Explorer, `bedrock:ListFoundationModels` 권한만 포함합니다. Bedrock 모델 추론 권한은 [`iam/optional-bedrock-invoke-policy.json`](iam/optional-bedrock-invoke-policy.json)으로 분리되어 있습니다.
- **민감 식별자 기본 마스킹:** 12자리 AWS 계정 ID, ARN, 액세스 키(`AKIA`/`ASIA`), IPv4 주소, RDS 엔드포인트, EC2/VPC/서브넷/EBS/ENI ID(`i-****10b2`)를 기본으로 가립니다(`AWS_FINOPS_REDACT=1`). 원문 ID가 꼭 필요할 때만 `--no-redact` 또는 `AWS_FINOPS_REDACT=0`으로 해제합니다.
- **SSRF 및 루프백 보호:** `aws_finops/llm_provider.py`는 Ollama 및 OpenAI 호환 엔드포인트 호출 전에 URL을 검증합니다. 비 HTTP(S) 스킴, URL 내 자격 증명·프래그먼트, HTTP 리다이렉트, 클라우드 메타데이터 주소(`169.254.169.254`, `fd00:ec2::254`, `metadata.google.internal`), 링크-로컬/멀티캐스트 대역을 차단합니다. Ollama는 기본 루프백만 허용하고(`LLM_ALLOWED_HOSTS`로 Docker 서비스 호스트 등 명시 허용), OpenAI 호환 API는 `OPENAI_ALLOW_PRIVATE_ENDPOINTS=1` 또는 `LLM_ALLOWED_HOSTS`가 없으면 사설 IP를 거부합니다. `aws-finops mcp --transport http` 역시 `--allow-remote-bind`를 명시하지 않으면 루프백(`127.0.0.1`, `localhost`, `::1`)에만 바인딩합니다.
- **이식 가능한 에이전트 스킬:** [`SKILL.md`](SKILL.md)에 에이전트용 MCP 규칙과 비용 점검 프롬프트가 정의되어 있습니다.

---

## LLM 백엔드 매트릭스

| `LLM_PROVIDER` | 주요 환경 변수 | 기본 대상 / 모델 | SSRF · IAM 정책 |
| --- | --- | --- | --- |
| `mock` *(기본값)* | `LLM_PROVIDER=mock` | 결정론적 오프라인 분석기 | 외부 네트워크 호출 없음, 자격 증명 불필요 |
| `ollama` | `OLLAMA_BASE_URL`, `OLLAMA_MODEL`, `LLM_ALLOWED_HOSTS` | `http://127.0.0.1:11434` · `llama3.2` | 기본 루프백 전용, Docker 서비스명(`ollama` 등)은 `LLM_ALLOWED_HOSTS`로 허용, 메타데이터 IP·리다이렉트 상시 차단 |
| `openai` | `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `OPENAI_MODEL`, `OPENAI_ALLOW_PRIVATE_ENDPOINTS`, `LLM_ALLOWED_HOSTS` | `gpt-4o-mini` | 퍼블릭 HTTP(S)·루프백 허용, 사설 IP는 `OPENAI_ALLOW_PRIVATE_ENDPOINTS=1` 또는 `LLM_ALLOWED_HOSTS` 지정 시만 허용, 메타데이터 IP·리다이렉트 상시 차단 |
| `bedrock` | `BEDROCK_MODEL_ID`, `AWS_DEFAULT_REGION`, `AWS_PROFILE` | `us.anthropic.claude-3-5-sonnet-20241022-v2:0` | `ReadOnlyClientProxy` 경유 AWS SDK 호출, [`iam/optional-bedrock-invoke-policy.json`](iam/optional-bedrock-invoke-policy.json) 필요 |

---

## 로컬 개발 및 테스트

Python 3.11 이상(3.12 권장)과 [`uv`](https://docs.astral.sh/uv/)가 필요합니다.

```bash
uv sync --extra dev --python 3.12
uv run pytest
uv run ruff check
```

합성 데모 모드로 로컬 대시보드 실행:

```bash
AWS_FINOPS_MOCK=1 LLM_PROVIDER=mock uv run streamlit run app.py
```

CLI 직접 테스트:

```bash
uv run aws-finops idle --mock
uv run aws-finops bedrock-costs --days 30 --mock
```

---

## 멀티클라우드 FinOps

AWS와 Azure를 함께 운영 중이라면 **[`hyeonsangjeon/azmeter`](https://github.com/hyeonsangjeon/azmeter)**(*구독별 월간 예산 대비 Azure 누적 비용 터미널 미터*)와 조합해 보세요. 같은 터미널·에이전트 워크플로우에서 `aws-llm-dashboard`로 AWS 비용·유휴 GPU·Bedrock 토큰을 점검하고, `azmeter`로 Azure 구독 예산 소진 현황을 가볍게 추적할 수 있습니다.

---

## 레거시 참고 예제

기존 `bedrock_agent/` Streamlit 워크숍 앱(`BEDROCK_AGENT_ID`, `BEDROCK_AGENT_ALIAS_ID` 환경 변수로 설정)과 `examples/` 스크립트는 참고용 레거시 예제로 유지됩니다.
