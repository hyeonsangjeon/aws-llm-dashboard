"""Streamlit FinOps dashboard for read-only AWS inventory, GPU idle detection,
Bedrock token telemetry, spend anomalies, and pluggable LLM analysis.
"""

from __future__ import annotations

import argparse
import inspect
import json
import logging
import os
import sys
from typing import Any

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

from aws_finops import is_gpu_instance_type
from aws_finops.llm_provider import (
    LLMProviderError,
    SSRFViolationError,
    parse_query_filters,
)
from aws_services import AWSResourceCollector
from bedrock_utils import BedrockService

logger = logging.getLogger(__name__)

st.set_page_config(
    page_title="AWS FinOps & LLM Cost Monitor",
    page_icon="☁️",
    layout="wide",
    initial_sidebar_state="expanded",
)

CHART_PALETTE: list[str] = [
    "#2563EB",
    "#7C3AED",
    "#0EA5E9",
    "#10B981",
    "#F59E0B",
    "#EC4899",
]

SERVICE_SHORT_LABELS: dict[str, str] = {
    "Amazon Elastic Compute Cloud - Compute": "EC2 Compute",
    "Amazon Relational Database Service": "RDS",
    "Amazon Simple Storage Service": "S3",
    "Amazon Bedrock": "Bedrock",
    "AWS Lambda": "Lambda",
}

PROVIDER_LABELS: dict[str, str] = {
    "mock": "Mock (Offline)",
    "ollama": "Ollama (Local)",
    "openai": "OpenAI-Compatible",
    "bedrock": "Amazon Bedrock",
}
LABEL_TO_PROVIDER: dict[str, str] = {label: key for key, label in PROVIDER_LABELS.items()}

SAMPLE_QUERIES: list[str] = [
    "Find idle GPU EC2 instances",
    "Show running EC2 in us-east-1",
    "List all RDS databases",
    "us-west-2 리전의 모든 리소스 보기",
]

CHAT_PROMPTS: list[str] = [
    "Summarize top cost drivers and idle GPU savings",
    "Which Bedrock models drive the most token spend?",
    "Explain the detected spend anomalies and next steps",
]

CATEGORY_LABELS: dict[str, str] = {
    "idle_gpu_ec2": "Idle GPU EC2",
    "idle_ec2": "Idle EC2",
    "stopped_ec2": "Stopped EC2",
    "idle_rds": "Idle RDS",
    "bedrock_model_tiering": "Bedrock Model Tiering",
}

SEVERITY_LABELS: dict[str, str] = {
    "high": "🔴 HIGH",
    "medium": "🟠 MEDIUM",
    "low": "🟡 LOW",
}


# ---------------------------------------------------------------------------
# Environment, CLI & compatibility helpers
# ---------------------------------------------------------------------------


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    lowered = raw.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    return default


def _parse_cli_mock_flag(argv: list[str] | None = None) -> bool:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--mock", action="store_true", default=False)
    args, _ = parser.parse_known_args(argv if argv is not None else sys.argv[1:])
    return bool(args.mock)


def _resolve_default_provider(default_mock: bool) -> str:
    raw = os.getenv("LLM_PROVIDER", "").strip().lower()
    if raw in {"openai-compatible", "openai_compatible"}:
        return "openai"
    if raw in PROVIDER_LABELS:
        return raw
    return "mock" if default_mock else "bedrock"


def _stretch_kwarg(widget_fn: Any) -> dict[str, Any]:
    """Return modern ``width='stretch'`` or legacy ``use_container_width=True``."""
    try:
        params = inspect.signature(widget_fn).parameters
    except (TypeError, ValueError):
        return {}
    width_param = params.get("width")
    if width_param is not None and isinstance(width_param.default, str):
        return {"width": "stretch"}
    if "use_container_width" in params:
        return {"use_container_width": True}
    return {}


def _render_badge(label: str, *, color: str = "blue", icon: str | None = None) -> None:
    if hasattr(st, "badge"):
        kwargs: dict[str, Any] = {"color": color}
        if icon:
            kwargs["icon"] = icon
        st.badge(label, **kwargs)
    else:
        st.caption(f"**[{label}]**")


def _short_service_name(name: str) -> str:
    return SERVICE_SHORT_LABELS.get(name, name)


def _format_signed_usd(value: float) -> str:
    sign = "+" if value >= 0 else "-"
    return f"{sign}${abs(value):,.2f}"


def _format_compact_number(value: float | int) -> str:
    num = float(value)
    if num >= 1_000_000_000:
        return f"{num / 1_000_000_000:.1f}B"
    if num >= 1_000_000:
        return f"{num / 1_000_000:.1f}M"
    if num >= 1_000:
        return f"{num / 1_000:.1f}K"
    return f"{int(round(num)):,}"


def _format_metric_value(value: Any, unit: str) -> str:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)

    if unit == "Percent":
        return f"{num:.1f}%"
    if unit == "Bytes":
        if num >= 1_073_741_824:
            return f"{num / 1_073_741_824:.2f} GB"
        if num >= 1_048_576:
            return f"{num / 1_048_576:.2f} MB"
        if num >= 1_024:
            return f"{num / 1_024:.1f} KB"
        return f"{num:.0f} B"
    if unit == "Milliseconds":
        return f"{num:,.1f} ms"
    if unit == "Count":
        return f"{int(round(num)):,}"
    return f"{num:,.2f} {unit}".strip()


def _parse_tags(raw_tags: Any) -> dict[str, str]:
    if isinstance(raw_tags, dict):
        return {str(k): str(v) for k, v in raw_tags.items()}
    if isinstance(raw_tags, str) and raw_tags.strip():
        try:
            parsed = json.loads(raw_tags)
            if isinstance(parsed, dict):
                return {str(k): str(v) for k, v in parsed.items()}
        except (json.JSONDecodeError, TypeError):
            pass
    return {}


def _resource_name_from_tags(raw_tags: Any, fallback: str = "-") -> str:
    tags = _parse_tags(raw_tags)
    return tags.get("Name") or next(iter(tags.values()), fallback)


def _is_resource_gpu(details: Any) -> bool:
    if not isinstance(details, dict):
        return False
    return bool(details.get("is_gpu") or is_gpu_instance_type(details.get("instance_type")))


def _resource_type_label(service_type: str, details: Any) -> str:
    if not isinstance(details, dict):
        return "-"
    if service_type == "EC2":
        return str(details.get("instance_type") or "-")
    if service_type == "RDS":
        return str(details.get("instance_class") or details.get("engine") or "-")
    if service_type == "Lambda":
        return str(details.get("runtime") or "-")
    if service_type == "S3":
        return str(details.get("storage_class") or "S3")
    return "-"


def _query_requests_idle(query: str) -> bool:
    lowered = (query or "").lower()
    return any(keyword in lowered for keyword in ("idle", "unused", "유휴", "미사용", "놀고"))


def _status_badge_color(status: str) -> str:
    lowered = (status or "").lower()
    if lowered in {"running", "available", "active"}:
        return "green"
    if lowered in {"stopped", "terminated", "deleting"}:
        return "gray"
    return "orange"


# ---------------------------------------------------------------------------
# Cached data fetchers (keyed explicitly by mock_mode & redact_mode)
# ---------------------------------------------------------------------------


@st.cache_data(ttl=300, show_spinner=False)
def fetch_resources(mock_mode: bool, redact_mode: bool) -> pd.DataFrame:
    collector = AWSResourceCollector(mock=mock_mode, redact=redact_mode)
    return collector.collect_all_resources()


@st.cache_data(ttl=300, show_spinner=False)
def fetch_cost_analysis(
    mock_mode: bool,
    redact_mode: bool,
    days: int = 30,
) -> dict[str, Any] | None:
    collector = AWSResourceCollector(mock=mock_mode, redact=redact_mode)
    return collector.get_cost_analysis(days=days)


@st.cache_data(ttl=300, show_spinner=False)
def fetch_cost_predictions(
    mock_mode: bool,
    redact_mode: bool,
    days: int = 30,
) -> dict[str, Any]:
    collector = AWSResourceCollector(mock=mock_mode, redact=redact_mode)
    return collector.predict_costs(days=days) or {}


@st.cache_data(ttl=300, show_spinner=False)
def fetch_bedrock_costs(
    mock_mode: bool,
    redact_mode: bool,
    days: int = 30,
) -> dict[str, Any]:
    collector = AWSResourceCollector(mock=mock_mode, redact=redact_mode)
    return collector.get_bedrock_costs(days=days)


@st.cache_data(ttl=300, show_spinner=False)
def fetch_cost_anomalies(
    mock_mode: bool,
    redact_mode: bool,
    days: int = 30,
    z_threshold: float = 2.0,
) -> dict[str, Any]:
    collector = AWSResourceCollector(mock=mock_mode, redact=redact_mode)
    return collector.get_cost_anomalies(days=days, z_threshold=z_threshold)


@st.cache_data(ttl=300, show_spinner=False)
def fetch_idle_resources(
    mock_mode: bool,
    redact_mode: bool,
    cpu_threshold: float = 20.0,
    gpu_only: bool = False,
) -> dict[str, Any]:
    collector = AWSResourceCollector(mock=mock_mode, redact=redact_mode)
    return collector.get_idle_resources(cpu_threshold=cpu_threshold, gpu_only=gpu_only)


@st.cache_data(ttl=300, show_spinner=False)
def fetch_recommendations(mock_mode: bool, redact_mode: bool) -> pd.DataFrame:
    collector = AWSResourceCollector(mock=mock_mode, redact=redact_mode)
    return collector.get_optimization_recommendations()


# ---------------------------------------------------------------------------
# LLM provider construction (with SSRF / validation fallback)
# ---------------------------------------------------------------------------


def _build_llm_service(
    provider_key: str,
    config: dict[str, str],
) -> tuple[BedrockService, str | None]:
    try:
        if provider_key == "mock":
            return BedrockService(provider="mock"), None
        if provider_key == "ollama":
            return (
                BedrockService(
                    provider="ollama",
                    base_url=config.get("ollama_url", "").strip(),
                    model_id=config.get("ollama_model", "").strip() or None,
                ),
                None,
            )
        if provider_key == "openai":
            return (
                BedrockService(
                    provider="openai",
                    base_url=config.get("openai_url", "").strip(),
                    api_key=config.get("openai_api_key", ""),
                    model_id=config.get("openai_model", "").strip() or None,
                ),
                None,
            )
        if provider_key == "bedrock":
            return (
                BedrockService(
                    provider="bedrock",
                    model_id=config.get("bedrock_model", "").strip() or None,
                    region_name=config.get("aws_region", "").strip() or None,
                ),
                None,
            )
        raise ValueError(f"Unsupported LLM provider: {provider_key!r}")
    except (SSRFViolationError, ValueError, LLMProviderError) as exc:
        logger.warning("LLM provider initialization failed (%s): %s", provider_key, exc)
        return BedrockService(provider="mock"), str(exc)


# ---------------------------------------------------------------------------
# Sidebar rendering
# ---------------------------------------------------------------------------


def _render_sidebar() -> dict[str, Any]:
    default_mock = _parse_cli_mock_flag() or _env_bool("AWS_FINOPS_MOCK", False)
    default_redact = _env_bool("AWS_FINOPS_REDACT", True)
    default_provider = _resolve_default_provider(default_mock)

    default_ollama_url = os.getenv("OLLAMA_BASE_URL", "").strip() or "http://127.0.0.1:11434"
    default_ollama_model = os.getenv("OLLAMA_MODEL", "").strip() or "llama3.2"
    default_openai_url = os.getenv("OPENAI_BASE_URL", "").strip() or "http://127.0.0.1:8000/v1"
    default_openai_key = os.getenv("OPENAI_API_KEY", "")
    default_openai_model = os.getenv("OPENAI_MODEL", "").strip() or "gpt-4o-mini"
    default_bedrock_model = (
        os.getenv("BEDROCK_MODEL_ID", "").strip()
        or "us.anthropic.claude-3-5-sonnet-20241022-v2:0"
    )
    default_aws_region = os.getenv("AWS_DEFAULT_REGION", "").strip() or "us-east-1"

    with st.sidebar:
        st.subheader("⚙️ FinOps Controls")
        _render_badge("Read-Only AWS APIs Enforced", color="green", icon=":material/verified_user:")

        data_source = st.radio(
            "Data Source",
            options=["Synthetic Demo (--mock)", "AWS Read-Only Live"],
            index=0 if default_mock else 1,
            key="sidebar_data_source",
            help=(
                "Synthetic Demo runs 100% offline with sample fixtures. "
                "AWS Read-Only Live queries your AWS account using read-only APIs only."
            ),
        )
        mock_mode = data_source == "Synthetic Demo (--mock)"

        redact_mode = st.checkbox(
            "Redact sensitive IDs & Account IDs",
            value=default_redact,
            key="sidebar_redact_mode",
            help="Masks AWS account IDs, ARNs, IPs, RDS endpoints, and instance/VPC IDs.",
        )

        st.divider()
        st.subheader("🤖 LLM Analysis Backend")
        provider_options = list(PROVIDER_LABELS.values())
        default_provider_label = PROVIDER_LABELS.get(default_provider, PROVIDER_LABELS["mock"])
        selected_label = st.selectbox(
            "Provider",
            options=provider_options,
            index=provider_options.index(default_provider_label),
            key="sidebar_llm_provider",
        )
        provider_key = LABEL_TO_PROVIDER[selected_label]

        llm_cfg: dict[str, str] = {
            "ollama_url": default_ollama_url,
            "ollama_model": default_ollama_model,
            "openai_url": default_openai_url,
            "openai_api_key": default_openai_key,
            "openai_model": default_openai_model,
            "bedrock_model": default_bedrock_model,
            "aws_region": default_aws_region,
        }

        if provider_key == "mock":
            st.caption("Deterministic offline analyzer — zero external network calls.")
        elif provider_key == "ollama":
            llm_cfg["ollama_url"] = st.text_input(
                "Ollama Base URL",
                value=default_ollama_url,
                key="sidebar_ollama_url",
            )
            llm_cfg["ollama_model"] = st.text_input(
                "Ollama Model",
                value=default_ollama_model,
                key="sidebar_ollama_model",
            )
            st.caption(
                "SSRF guard enforces loopback-only endpoints by default "
                "(allowlist extra hosts via `LLM_ALLOWED_HOSTS`)."
            )
        elif provider_key == "openai":
            llm_cfg["openai_url"] = st.text_input(
                "Base URL",
                value=default_openai_url,
                key="sidebar_openai_url",
            )
            llm_cfg["openai_model"] = st.text_input(
                "Model",
                value=default_openai_model,
                key="sidebar_openai_model",
            )
            llm_cfg["openai_api_key"] = st.text_input(
                "API Key",
                value=default_openai_key,
                type="password",
                key="sidebar_openai_api_key",
            )
            st.caption(
                "SSRF guard blocks cloud metadata & private IPs unless explicitly enabled."
            )
        elif provider_key == "bedrock":
            llm_cfg["bedrock_model"] = st.text_input(
                "Bedrock Model ID",
                value=default_bedrock_model,
                key="sidebar_bedrock_model",
            )
            llm_cfg["aws_region"] = st.text_input(
                "AWS Region",
                value=default_aws_region,
                key="sidebar_bedrock_region",
            )
            st.caption("Uses lazy read-only Bedrock runtime client (`converse` / `invoke_model`).")

        llm_service, llm_error = _build_llm_service(provider_key, llm_cfg)
        if llm_error:
            st.error(
                f"LLM endpoint validation failed: {llm_error}. "
                "Falling back to Mock (Offline) analyzer."
            )

        st.divider()
        st.subheader("🔎 Quick Filters")
        service_filter = st.multiselect(
            "Services",
            options=["EC2", "RDS", "Lambda", "S3"],
            default=[],
            placeholder="All services",
            key="sidebar_service_filter",
        )
        gpu_only_filter = st.checkbox(
            "GPU Instances Only",
            value=False,
            key="sidebar_gpu_only",
        )
        idle_only_filter = st.checkbox(
            "Idle Only",
            value=False,
            key="sidebar_idle_only",
        )

        st.divider()
        st.subheader("⚡ Sample Queries")
        sample_selected = False
        for idx, sample in enumerate(SAMPLE_QUERIES):
            if st.button(sample, key=f"sample_query_{idx}", **_stretch_kwarg(st.button)):
                st.session_state["nl_query_input"] = sample
                st.session_state["active_nl_query"] = sample
                sample_selected = True
        if sample_selected:
            st.caption("Loaded into **Resource Query** tab.")

        st.divider()
        if st.button("🔄 Refresh Data Cache", key="sidebar_refresh", **_stretch_kwarg(st.button)):
            st.cache_data.clear()
            st.rerun()

    return {
        "mock_mode": mock_mode,
        "redact_mode": redact_mode,
        "llm_service": llm_service,
        "service_filter": service_filter,
        "gpu_only_filter": gpu_only_filter,
        "idle_only_filter": idle_only_filter,
    }


# ---------------------------------------------------------------------------
# Top header & KPI summary row
# ---------------------------------------------------------------------------


def _render_header_and_kpis(
    *,
    mock_mode: bool,
    redact_mode: bool,
    cost_data: dict[str, Any] | None,
    predictions: dict[str, Any],
    bedrock_costs: dict[str, Any],
    anomalies_data: dict[str, Any],
    idle_data: dict[str, Any],
) -> None:
    st.title("☁️ AWS FinOps & LLM Cost Monitor")
    st.caption(
        "Read-Only AWS Inventory · Idle GPU Detection · Bedrock Token Costs · Spend Anomalies"
    )

    if mock_mode:
        st.info(
            "**Synthetic Demo Mode — synthetic sample fixtures (not real AWS billing or telemetry)** "
            "· Switch to **AWS Read-Only Live** in the sidebar with read-only IAM credentials to "
            "inspect real AWS accounts.",
            icon="🧪",
        )
    elif not cost_data and not (idle_data.get("items") or []):
        st.warning(
            "AWS Read-Only Live mode returned no billing or resource data. Verify AWS credentials "
            "and attach `iam/readonly-finops-policy.json`, or switch to **Synthetic Demo (--mock)**.",
            icon="🔐",
        )

    total_spend = float((cost_data or {}).get("total_cost_usd", 0.0))
    predicted_next_month = sum(
        float(pred.get("predicted_next_month", 0.0))
        for pred in predictions.values()
        if isinstance(pred, dict)
    )
    if total_spend > 0 and predicted_next_month > 0:
        spend_delta = predicted_next_month - total_spend
        spend_delta_label = f"{_format_signed_usd(spend_delta)} projected/mo"
        spend_delta_color = "inverse"
    else:
        svc_count = len((cost_data or {}).get("service_costs", []))
        spend_delta_label = f"{svc_count} services"
        spend_delta_color = "off"

    idle_summary = idle_data.get("summary") or {}
    idle_savings = float(idle_summary.get("estimated_monthly_savings_usd", 0.0))
    idle_count = int(idle_summary.get("idle_count", 0))
    idle_gpu_count = int(idle_summary.get("idle_gpu_count", 0))

    bedrock_spend = float(bedrock_costs.get("total_cost_usd", 0.0))
    total_tokens = int(bedrock_costs.get("total_input_tokens", 0)) + int(
        bedrock_costs.get("total_output_tokens", 0)
    )
    total_invocations = int(bedrock_costs.get("total_invocations", 0))

    anomalies = anomalies_data.get("anomalies") or []
    anomaly_count = int(anomalies_data.get("anomaly_count", len(anomalies)))
    if anomalies:
        peak_z = max(float(item.get("z_score", 0.0)) for item in anomalies)
        has_high = any(str(item.get("severity", "")).lower() == "high" for item in anomalies)
        top_severity = "HIGH" if has_high else str(anomalies[0].get("severity", "medium")).upper()
        anomaly_delta = f"Peak z={peak_z:.1f} · {top_severity}"
        anomaly_delta_color = "inverse"
    else:
        anomaly_delta = "Baseline normal"
        anomaly_delta_color = "off"

    kpi_cols = st.columns(4)
    with kpi_cols[0], st.container(border=True):
        st.metric(
            label="30-Day Spend",
            value=f"${total_spend:,.2f}",
            delta=spend_delta_label,
            delta_color=spend_delta_color,
        )

    with kpi_cols[1], st.container(border=True):
        st.metric(
            label="Idle GPU / EC2 Savings (30d)",
            value=f"${idle_savings:,.2f}",
            delta=f"{idle_gpu_count} idle GPUs · {idle_count} idle resources",
            delta_color="off",
        )

    with kpi_cols[2], st.container(border=True):
        st.metric(
            label="Bedrock Token Spend (30d)",
            value=f"${bedrock_spend:,.2f}",
            delta=(
                f"{_format_compact_number(total_tokens)} tokens · "
                f"{_format_compact_number(total_invocations)} calls"
            ),
            delta_color="off",
        )

    with kpi_cols[3], st.container(border=True):
        spike_unit = "spike" if anomaly_count == 1 else "spikes"
        st.metric(
            label="Detected Spend Anomalies",
            value=f"{anomaly_count} {spike_unit}",
            delta=anomaly_delta,
            delta_color=anomaly_delta_color,
        )


# ---------------------------------------------------------------------------
# Tab 1: Cost & Anomalies
# ---------------------------------------------------------------------------


def _build_daily_trend_figure(
    daily_df: pd.DataFrame,
    anomalies: list[dict[str, Any]],
) -> go.Figure:
    plot_df = daily_df.copy()
    plot_df["Service"] = plot_df["SERVICE"].map(_short_service_name)

    fig = px.line(
        plot_df,
        x="date",
        y="cost",
        color="Service",
        markers=True,
        title="Daily Spend Trend by Service (30d)",
        color_discrete_sequence=CHART_PALETTE,
        hover_data={"SERVICE": True, "Service": False, "cost": ":$.2f"},
    )

    if anomalies:
        anom_dates = [str(a.get("date", "")) for a in anomalies]
        anom_costs = [float(a.get("actual_cost_usd", 0.0)) for a in anomalies]
        anom_text = [
            (
                f"{_short_service_name(str(a.get('service', '')))} · "
                f"z={float(a.get('z_score', 0.0)):.1f} "
                f"(+${float(a.get('delta_usd', 0.0)):,.2f})"
            )
            for a in anomalies
        ]
        fig.add_trace(
            go.Scatter(
                x=anom_dates,
                y=anom_costs,
                mode="markers",
                name="Detected Spike",
                text=anom_text,
                hovertemplate="%{text}<br>Date: %{x}<br>Actual: $%{y:,.2f}<extra></extra>",
                marker={
                    "color": "#DC2626",
                    "size": 10,
                    "symbol": "diamond",
                    "line": {"width": 1.5, "color": "#FFFFFF"},
                },
            )
        )

    fig.update_layout(
        height=340,
        margin={"l": 12, "r": 12, "t": 44, "b": 10},
        xaxis_title="",
        yaxis_title="Daily Cost (USD)",
        yaxis_tickprefix="$",
        legend={
            "orientation": "h",
            "yanchor": "top",
            "y": -0.22,
            "xanchor": "center",
            "x": 0.5,
            "title": None,
        },
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
    )
    return fig


def _build_service_pie_figure(service_df: pd.DataFrame) -> go.Figure:
    plot_df = service_df.copy()
    plot_df["Service"] = plot_df["SERVICE"].map(_short_service_name)
    fig = px.pie(
        plot_df,
        values="cost",
        names="Service",
        hole=0.52,
        title="Spend Distribution by Service",
        color_discrete_sequence=CHART_PALETTE,
    )
    fig.update_traces(
        textposition="inside",
        textinfo="percent",
        hovertemplate="%{label}<br>$%{value:,.2f} (%{percent})<extra></extra>",
    )
    fig.update_layout(
        height=340,
        margin={"l": 12, "r": 12, "t": 44, "b": 10},
        legend={
            "orientation": "h",
            "yanchor": "top",
            "y": -0.15,
            "xanchor": "center",
            "x": 0.5,
            "title": None,
        },
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
    )
    return fig


def _build_region_bar_figure(region_df: pd.DataFrame) -> go.Figure:
    fig = px.bar(
        region_df,
        x="REGION",
        y="cost",
        color="REGION",
        text_auto="$.2f",
        title="30-Day Spend by Region",
        color_discrete_sequence=CHART_PALETTE,
    )
    fig.update_layout(
        height=290,
        showlegend=False,
        margin={"l": 12, "r": 12, "t": 44, "b": 10},
        xaxis_title="",
        yaxis_title="Cost (USD)",
        yaxis_tickprefix="$",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
    )
    fig.update_traces(textposition="outside", cliponaxis=False)
    return fig


def _render_cost_and_anomalies_tab(
    *,
    mock_mode: bool,
    redact_mode: bool,
    cost_data: dict[str, Any] | None,
    predictions: dict[str, Any],
    bedrock_costs: dict[str, Any],
    anomalies_data: dict[str, Any],
    llm_service: BedrockService,
) -> None:
    anomalies = anomalies_data.get("anomalies") or []

    if cost_data and not cost_data["service_costs"].empty:
        chart_col1, chart_col2 = st.columns([1.45, 1])
        with chart_col1:
            daily_df = cost_data.get("daily_costs")
            if isinstance(daily_df, pd.DataFrame) and not daily_df.empty:
                st.plotly_chart(
                    _build_daily_trend_figure(daily_df, anomalies),
                    **_stretch_kwarg(st.plotly_chart),
                )
            else:
                st.info("Daily cost series is unavailable.")
        with chart_col2:
            st.plotly_chart(
                _build_service_pie_figure(cost_data["service_costs"]),
                **_stretch_kwarg(st.plotly_chart),
            )
    else:
        st.info("No 30-day AWS Cost Explorer data available for the active configuration.")

    region_col, bedrock_col = st.columns([1, 1.45])
    with region_col:
        st.subheader("🌍 Spend by Region")
        if cost_data and not cost_data["region_costs"].empty:
            st.plotly_chart(
                _build_region_bar_figure(cost_data["region_costs"]),
                **_stretch_kwarg(st.plotly_chart),
            )
        else:
            st.info("No regional cost breakdown available.")

    with bedrock_col:
        st.subheader("🧠 Bedrock Token & Model Spend (30d)")
        models = bedrock_costs.get("models") or []
        if models:
            st.caption(
                f"Total: **${float(bedrock_costs.get('total_cost_usd', 0.0)):,.2f}** · "
                f"Invocations: **{int(bedrock_costs.get('total_invocations', 0)):,}** · "
                f"Input: **{_format_compact_number(bedrock_costs.get('total_input_tokens', 0))}** · "
                f"Output: **{_format_compact_number(bedrock_costs.get('total_output_tokens', 0))}**"
            )
            models_df = pd.DataFrame(
                [
                    {
                        "Model ID": m.get("model_id", ""),
                        "Region": m.get("region", ""),
                        "Invocations": int(m.get("invocations", 0)),
                        "Input Tokens": _format_compact_number(m.get("input_tokens", 0)),
                        "Output Tokens": _format_compact_number(m.get("output_tokens", 0)),
                        "Cost (USD)": float(m.get("cost_usd", 0.0)),
                        "Share %": float(m.get("share_pct", 0.0)),
                    }
                    for m in models
                ]
            )
            st.dataframe(
                models_df,
                hide_index=True,
                column_config={
                    "Invocations": st.column_config.NumberColumn(format="%d"),
                    "Cost (USD)": st.column_config.NumberColumn(format="$%.2f"),
                    "Share %": st.column_config.ProgressColumn(
                        min_value=0.0,
                        max_value=100.0,
                        format="%.1f%%",
                    ),
                },
                **_stretch_kwarg(st.dataframe),
            )
        else:
            st.info("No Amazon Bedrock token usage or spend recorded in this window.")

    st.subheader("🚨 Detected Spend Anomalies")
    if anomalies:
        anom_df = pd.DataFrame(
            [
                {
                    "Date": item.get("date", ""),
                    "Service": item.get("service", ""),
                    "Actual": float(item.get("actual_cost_usd", 0.0)),
                    "Baseline": float(item.get("baseline_avg_usd", 0.0)),
                    "Delta": float(item.get("delta_usd", 0.0)),
                    "Z-Score": float(item.get("z_score", 0.0)),
                    "Severity": SEVERITY_LABELS.get(
                        str(item.get("severity", "low")).lower(),
                        str(item.get("severity", "")).upper(),
                    ),
                    "Source": item.get("source", "statistical"),
                }
                for item in anomalies
            ]
        )
        st.dataframe(
            anom_df,
            hide_index=True,
            column_config={
                "Actual": st.column_config.NumberColumn(format="$%.2f"),
                "Baseline": st.column_config.NumberColumn(format="$%.2f"),
                "Delta": st.column_config.NumberColumn(format="+$%.2f"),
                "Z-Score": st.column_config.NumberColumn(format="%.2f"),
            },
            **_stretch_kwarg(st.dataframe),
        )
    else:
        st.success("No spend anomalies exceeded the z-score threshold (2.0) in the last 30 days.")

    if predictions:
        st.subheader("📈 30-Day Service Cost Forecast")
        sorted_preds = sorted(
            predictions.items(),
            key=lambda kv: float(kv[1].get("predicted_next_month", 0.0)),
            reverse=True,
        )[:5]
        pred_cols = st.columns(len(sorted_preds))
        for col, (svc_name, pred) in zip(pred_cols, sorted_preds, strict=False):
            current_avg = float(pred.get("current_daily_avg", 0.0))
            predicted_avg = float(pred.get("predicted_daily_avg", 0.0))
            next_month = float(pred.get("predicted_next_month", 0.0))
            trend = str(pred.get("trend", "stable"))
            with col, st.container(border=True):
                st.metric(
                    label=svc_name,
                    value=f"${next_month:,.2f}/mo",
                    delta=f"{_format_signed_usd(predicted_avg - current_avg)}/day",
                    delta_color="inverse",
                )
                st.caption(f"Avg: ${current_avg:.2f}/day · Trend: {trend}")

    st.subheader("🤖 AI Cost Insights")
    st.caption(f"Backend: `{llm_service.provider_name}` · Model: `{llm_service.model_id}`")

    insights_cache: dict[str, str] = st.session_state.setdefault("ai_cost_insights_cache", {})
    cache_key = f"{mock_mode}:{redact_mode}:{llm_service.provider_name}:{llm_service.model_id}"

    if not cost_data:
        st.info("Collect cost data first to generate AI FinOps insights.")
        return

    if llm_service.provider_name == "mock":
        if cache_key not in insights_cache:
            insights_cache[cache_key] = llm_service.generate_cost_insights(cost_data)
        with st.container(border=True):
            st.markdown(insights_cache[cache_key])
    else:
        if st.button(
            "Generate AI Cost Insights",
            type="primary",
            key="btn_generate_cost_insights",
        ):
            with st.spinner(f"Analyzing cost breakdown with {llm_service.provider_name}..."):
                try:
                    insights_cache[cache_key] = llm_service.generate_cost_insights(cost_data)
                except (SSRFViolationError, LLMProviderError) as exc:
                    st.error(f"Could not generate cost insights: {exc}")
        if cache_key in insights_cache:
            with st.container(border=True):
                st.markdown(insights_cache[cache_key])
        else:
            st.info(
                "Click **Generate AI Cost Insights** to invoke the configured remote LLM on demand."
            )


# ---------------------------------------------------------------------------
# Tab 2: Idle & Optimization
# ---------------------------------------------------------------------------


def _render_idle_and_optimization_tab(
    *,
    mock_mode: bool,
    redact_mode: bool,
    idle_data: dict[str, Any],
    recommendations_df: pd.DataFrame,
    service_filter: list[str],
    gpu_only_filter: bool,
    llm_service: BedrockService,
) -> None:
    st.subheader("💡 Idle Resources & Cost Optimization")

    filter_col1, filter_col2 = st.columns([1, 2])
    with filter_col1:
        tab_gpu_only = st.checkbox(
            "GPU Only",
            value=gpu_only_filter,
            key="opt_tab_gpu_only",
            help="Show only GPU/ML accelerator idle instances and GPU optimization actions.",
        )
    effective_gpu_only = bool(gpu_only_filter or tab_gpu_only)

    available_categories = (
        sorted(recommendations_df["category"].dropna().unique().tolist())
        if not recommendations_df.empty and "category" in recommendations_df.columns
        else []
    )
    with filter_col2:
        selected_categories = st.multiselect(
            "Filter Categories",
            options=available_categories,
            default=[],
            format_func=lambda cat: CATEGORY_LABELS.get(cat, cat),
            placeholder="All optimization categories",
            key="opt_tab_category_filter",
        )

    idle_items = list(idle_data.get("items") or [])
    if effective_gpu_only:
        idle_items = [item for item in idle_items if item.get("is_gpu")]
    if service_filter:
        idle_items = [item for item in idle_items if item.get("service_type") in service_filter]

    filtered_recs = recommendations_df.copy()
    if not filtered_recs.empty:
        if effective_gpu_only:
            gpu_idle_ids = {
                item["resource_id"]
                for item in (idle_data.get("items") or [])
                if item.get("is_gpu")
            }
            filtered_recs = filtered_recs[
                (filtered_recs["category"] == "idle_gpu_ec2")
                | (filtered_recs["resource_id"].isin(gpu_idle_ids))
            ]
        if service_filter:
            allowed_services = set(service_filter) | (
                {"Bedrock"} if not effective_gpu_only else set()
            )
            filtered_recs = filtered_recs[filtered_recs["service_type"].isin(allowed_services)]
        if selected_categories:
            filtered_recs = filtered_recs[filtered_recs["category"].isin(selected_categories)]

    total_rec_savings = (
        float(filtered_recs["estimated_monthly_savings_usd"].sum())
        if not filtered_recs.empty and "estimated_monthly_savings_usd" in filtered_recs.columns
        else 0.0
    )
    gpu_savings = sum(
        float(item.get("estimated_monthly_savings_usd", 0.0))
        for item in idle_items
        if item.get("category") == "idle_gpu_ec2"
    )
    gpu_count = sum(1 for item in idle_items if item.get("category") == "idle_gpu_ec2")

    s_cols = st.columns(3)
    with s_cols[0], st.container(border=True):
        st.metric("Est. Monthly Savings", f"${total_rec_savings:,.2f}/mo")
    with s_cols[1], st.container(border=True):
        st.metric(
            "Idle GPU Instances",
            f"{gpu_count} GPU",
            delta=f"${gpu_savings:,.2f}/mo savings",
            delta_color="off",
        )
    with s_cols[2], st.container(border=True):
        st.metric("Prioritized Actions", f"{len(filtered_recs)}")

    if idle_items:
        st.markdown("#### Detected Idle Resources")
        idle_table = pd.DataFrame(
            [
                {
                    "Resource ID": item.get("resource_id", ""),
                    "Name": item.get("name") or "-",
                    "Service": item.get("service_type", ""),
                    "Type": item.get("instance_type") or "-",
                    "GPU": "Yes" if item.get("is_gpu") else "No",
                    "Region": item.get("region", ""),
                    "Status": item.get("status", ""),
                    "Monthly Cost": float(item.get("current_monthly_cost_usd", 0.0)),
                    "Est. Savings": float(item.get("estimated_monthly_savings_usd", 0.0)),
                    "Reason": item.get("reason", ""),
                }
                for item in idle_items
            ]
        )
        st.dataframe(
            idle_table,
            hide_index=True,
            column_config={
                "Monthly Cost": st.column_config.NumberColumn(format="$%.2f"),
                "Est. Savings": st.column_config.NumberColumn(format="$%.2f"),
            },
            **_stretch_kwarg(st.dataframe),
        )
    else:
        st.info("No idle resources match the current filters.")

    st.markdown("#### Prioritized Optimization Recommendations")
    if filtered_recs.empty:
        st.info("No optimization recommendations match the current filters.")
        return

    strategy_cache: dict[str, str] = st.session_state.setdefault("rec_strategy_cache", {})

    for idx, (_, rec) in enumerate(filtered_recs.iterrows()):
        rec_dict = rec.to_dict()
        rec_id = str(rec_dict.get("resource_id", f"rec-{idx}"))
        svc_type = str(rec_dict.get("service_type", "AWS"))
        rec_type = str(rec_dict.get("recommendation_type", "Optimization"))
        priority = str(rec_dict.get("priority", "medium")).lower()
        savings = float(rec_dict.get("estimated_monthly_savings_usd", 0.0))
        category = str(rec_dict.get("category", ""))
        priority_badge = SEVERITY_LABELS.get(priority, priority.upper())

        expander_label = (
            f"{priority_badge} · {rec_id} ({svc_type} — {rec_type}) · "
            f"Save ${savings:,.2f}/mo"
        )
        with st.expander(expander_label, expanded=False):
            c1, c2 = st.columns(2)
            with c1:
                st.markdown(f"**Category:** {CATEGORY_LABELS.get(category, category or rec_type)}")
                st.markdown(f"**Region:** `{rec_dict.get('region', '-')}`")
                st.markdown(f"**Reason:** {rec_dict.get('reason', '-')}")
            with c2:
                st.markdown(f"**Est. Monthly Savings:** `${savings:,.2f}/mo`")
                st.markdown(f"**Recommended Action:** {rec_dict.get('action', '-')}")

            parsed_tags = _parse_tags(rec_dict.get("tags"))
            if parsed_tags:
                st.caption(
                    "Tags: " + ", ".join(f"{k}={v}" for k, v in list(parsed_tags.items())[:6])
                )

            strat_key = (
                f"{mock_mode}:{redact_mode}:{llm_service.provider_name}:"
                f"{llm_service.model_id}:{rec_id}:{category}"
            )
            if st.button(
                "Generate AI Strategy",
                key=f"btn_ai_strategy_{idx}_{rec_id}",
            ):
                with st.spinner(
                    f"Generating optimization strategy via {llm_service.provider_name}..."
                ):
                    try:
                        payload = dict(rec_dict)
                        payload["tags"] = parsed_tags
                        strategy_cache[strat_key] = llm_service.enhance_recommendations(payload)
                    except (SSRFViolationError, LLMProviderError) as exc:
                        st.error(f"Failed to generate AI strategy: {exc}")

            if strat_key in strategy_cache:
                with st.container(border=True):
                    st.markdown(strategy_cache[strat_key])


# ---------------------------------------------------------------------------
# Tab 3: Resource Query
# ---------------------------------------------------------------------------


def _apply_resource_filters(
    resources_df: pd.DataFrame,
    *,
    query_params: dict[str, Any] | None,
    service_filter: list[str],
    gpu_only_filter: bool,
    idle_only_filter: bool,
    idle_resource_ids: set[str],
    query_idle_flag: bool,
) -> pd.DataFrame:
    if resources_df.empty:
        return resources_df

    filtered = resources_df.copy()

    if query_params:
        if query_params.get("service_type"):
            filtered = filtered[
                filtered["service_type"].str.lower() == str(query_params["service_type"]).lower()
            ]
        if query_params.get("region"):
            filtered = filtered[
                filtered["region"].str.lower() == str(query_params["region"]).lower()
            ]
        if query_params.get("status"):
            filtered = filtered[
                filtered["status"].str.lower() == str(query_params["status"]).lower()
            ]
        if query_params.get("gpu_only"):
            filtered = filtered[filtered["details"].apply(_is_resource_gpu)]

    if service_filter:
        filtered = filtered[filtered["service_type"].isin(service_filter)]

    if gpu_only_filter:
        filtered = filtered[filtered["details"].apply(_is_resource_gpu)]

    if idle_only_filter or query_idle_flag:
        filtered = filtered[filtered["resource_id"].isin(idle_resource_ids)]

    return filtered


def _render_resource_query_tab(
    *,
    resources_df: pd.DataFrame,
    idle_data: dict[str, Any],
    service_filter: list[str],
    gpu_only_filter: bool,
    idle_only_filter: bool,
    llm_service: BedrockService,
) -> None:
    st.subheader("🔍 Natural-Language AWS Resource Query")

    query_text = st.text_input(
        "Ask about your AWS resources (English or Korean):",
        placeholder="Example: Find idle GPU EC2 instances or us-west-2 리전의 모든 리소스 보기",
        key="nl_query_input",
    )

    btn_col1, btn_col2, _ = st.columns([1.2, 1, 4])
    with btn_col1:
        run_clicked = st.button(
            "Query Resources",
            type="primary",
            key="btn_run_nl_query",
            **_stretch_kwarg(st.button),
        )
    with btn_col2:
        if st.button("Clear Query", key="btn_clear_nl_query", **_stretch_kwarg(st.button)):
            st.session_state["active_nl_query"] = ""
            st.session_state.pop("nl_query_input", None)
            st.rerun()

    if run_clicked:
        st.session_state["active_nl_query"] = query_text.strip()

    active_query = str(st.session_state.get("active_nl_query", "")).strip()
    filter_cache: dict[str, dict[str, Any]] = st.session_state.setdefault("nl_filter_cache", {})
    query_params: dict[str, Any] | None = None

    if active_query:
        cache_key = f"{active_query}:{llm_service.provider_name}:{llm_service.model_id}"
        if cache_key not in filter_cache:
            try:
                filter_cache[cache_key] = llm_service.process_natural_language_query(active_query)
            except (SSRFViolationError, LLMProviderError) as exc:
                st.warning(
                    f"LLM filter parser failed ({exc}); using deterministic local query parser."
                )
                filter_cache[cache_key] = parse_query_filters(active_query)
        query_params = filter_cache[cache_key]

    idle_resource_ids = {
        str(item.get("resource_id", "")) for item in (idle_data.get("items") or [])
    }
    query_idle_flag = _query_requests_idle(active_query) if active_query else False

    filtered = _apply_resource_filters(
        resources_df,
        query_params=query_params,
        service_filter=service_filter,
        gpu_only_filter=gpu_only_filter,
        idle_only_filter=idle_only_filter,
        idle_resource_ids=idle_resource_ids,
        query_idle_flag=query_idle_flag,
    )

    # Display active structured filters transparently.
    filter_chips: list[str] = []
    if query_params:
        if query_params.get("service_type"):
            filter_chips.append(f"Service={query_params['service_type']}")
        if query_params.get("region"):
            filter_chips.append(f"Region={query_params['region']}")
        if query_params.get("status"):
            filter_chips.append(f"Status={query_params['status']}")
        if query_params.get("gpu_only"):
            filter_chips.append("GPU Only")
    if query_idle_flag or idle_only_filter:
        filter_chips.append("Idle Only")
    if service_filter:
        filter_chips.append(f"Services={','.join(service_filter)}")
    if gpu_only_filter and "GPU Only" not in filter_chips:
        filter_chips.append("GPU Only")

    if filter_chips:
        st.caption(
            f"Showing **{len(filtered)}** of {len(resources_df)} resources · "
            f"Active filters: `{' · '.join(filter_chips)}`"
        )
    else:
        st.caption(f"Showing all **{len(filtered)}** discovered resources.")

    if filtered.empty:
        st.info("No resources match the current query and sidebar filters.")
        return

    table_rows = [
        {
            "Resource ID": str(row.get("resource_id", "")),
            "Name": _resource_name_from_tags(row.get("tags")),
            "Service": str(row.get("service_type", "")),
            "Type": _resource_type_label(str(row.get("service_type", "")), row.get("details")),
            "GPU": "Yes" if _is_resource_gpu(row.get("details")) else "No",
            "Region": str(row.get("region", "")),
            "Status": str(row.get("status", "")),
            "Est. 30d Cost": float(row.get("cost", 0.0)),
        }
        for _, row in filtered.iterrows()
    ]
    st.dataframe(
        pd.DataFrame(table_rows),
        hide_index=True,
        column_config={"Est. 30d Cost": st.column_config.NumberColumn(format="$%.2f")},
        **_stretch_kwarg(st.dataframe),
    )

    st.markdown("#### Resource Detail & Tag Inspector")
    resource_ids = filtered["resource_id"].astype(str).tolist()
    if (
        "query_selected_resource_id" in st.session_state
        and st.session_state["query_selected_resource_id"] not in resource_ids
    ):
        st.session_state["query_selected_resource_id"] = resource_ids[0]
    selected_id = st.selectbox(
        "Select a resource to inspect:",
        options=resource_ids,
        key="query_selected_resource_id",
    )

    selected_rows = filtered[filtered["resource_id"].astype(str) == selected_id]
    if selected_rows.empty:
        return
    record = selected_rows.iloc[0]

    with st.container(border=True):
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Service", str(record.get("service_type", "-")))
        m2.metric("Region", str(record.get("region", "-")))
        m3.metric("Status", str(record.get("status", "-")))
        m4.metric("Est. 30d Cost", f"${float(record.get('cost', 0.0)):,.2f}")

        detail_col, tag_col = st.columns([1.4, 1])
        with detail_col:
            st.markdown("**Configuration & Telemetry**")
            details = record.get("details")
            if isinstance(details, dict) and details:
                st.json(details, expanded=True)
            else:
                st.caption("No extended resource details available.")
        with tag_col:
            st.markdown("**Tags**")
            parsed_tags = _parse_tags(record.get("tags"))
            if parsed_tags:
                st.json(parsed_tags, expanded=True)
            else:
                st.caption("No tags attached to this resource.")


# ---------------------------------------------------------------------------
# Tab 4: Resource Metrics
# ---------------------------------------------------------------------------


def _render_resource_metrics_tab(
    *,
    resources_df: pd.DataFrame,
    idle_data: dict[str, Any],
    gpu_only_filter: bool,
    idle_only_filter: bool,
) -> None:
    st.subheader("📈 CloudWatch Resource Metrics")

    selected_service = st.selectbox(
        "Select Service",
        options=["EC2", "RDS", "Lambda"],
        key="metrics_selected_service",
    )

    if resources_df.empty:
        st.info("No resources collected for metrics inspection.")
        return

    svc_df = resources_df[resources_df["service_type"] == selected_service].copy()
    if gpu_only_filter and selected_service == "EC2":
        svc_df = svc_df[svc_df["details"].apply(_is_resource_gpu)]
    if idle_only_filter:
        idle_ids = {str(item.get("resource_id", "")) for item in (idle_data.get("items") or [])}
        svc_df = svc_df[svc_df["resource_id"].isin(idle_ids)]

    if svc_df.empty:
        st.info(f"No {selected_service} resources match the active sidebar filters.")
        return

    for idx, (_, resource) in enumerate(svc_df.iterrows()):
        res_id = str(resource.get("resource_id", f"res-{idx}"))
        res_name = _resource_name_from_tags(resource.get("tags"), fallback="Unnamed")
        status = str(resource.get("status", "unknown"))
        region = str(resource.get("region", "-"))
        cost = float(resource.get("cost", 0.0))
        details = resource.get("details") if isinstance(resource.get("details"), dict) else {}
        is_gpu = _is_resource_gpu(details)
        res_type = _resource_type_label(selected_service, details)
        metrics = details.get("metrics") if isinstance(details.get("metrics"), dict) else {}

        with st.container(border=True):
            h1, h2, h3, h4 = st.columns([2.6, 1.4, 1.3, 1.0])
            with h1:
                st.markdown(f"**`{res_id}`**")
                st.caption(f"Name: {res_name}")
            with h2:
                st.markdown(f"**{res_type}**")
                if is_gpu:
                    _render_badge("GPU Accelerator", color="violet")
                else:
                    st.caption(selected_service)
            with h3:
                st.markdown(f"**${cost:,.2f}/mo**")
                st.caption(region)
            with h4:
                _render_badge(status, color=_status_badge_color(status))

            if metrics:
                ordered_names = sorted(
                    metrics.keys(),
                    key=lambda name: (0 if "GPU" in name else 1 if "CPU" in name else 2, name),
                )
                metric_cols = st.columns(min(len(ordered_names), 4))
                for m_idx, metric_name in enumerate(ordered_names):
                    metric_entry = metrics.get(metric_name) or {}
                    formatted = _format_metric_value(
                        metric_entry.get("value", "-"),
                        str(metric_entry.get("unit", "")),
                    )
                    with metric_cols[m_idx % len(metric_cols)]:
                        st.metric(label=metric_name, value=formatted)
            else:
                st.caption("No recent CloudWatch metrics available for this resource.")

            with st.expander("Inspect Details & Tags", expanded=False):
                d_col, t_col = st.columns([1.4, 1])
                with d_col:
                    st.json(details, expanded=False)
                with t_col:
                    tags = _parse_tags(resource.get("tags"))
                    if tags:
                        st.json(tags, expanded=True)
                    else:
                        st.caption("No tags")


# ---------------------------------------------------------------------------
# Tab 5: FinOps Chat
# ---------------------------------------------------------------------------


def _build_chat_context(
    *,
    resources_df: pd.DataFrame,
    cost_data: dict[str, Any] | None,
    bedrock_costs: dict[str, Any],
    idle_data: dict[str, Any],
    anomalies_data: dict[str, Any],
) -> dict[str, Any]:
    cost_payload: dict[str, Any] = {}
    if isinstance(cost_data, dict):
        cost_payload = {
            "total_cost_usd": cost_data.get("total_cost_usd", 0.0),
            "service_costs": (
                cost_data["service_costs"].to_dict(orient="records")
                if isinstance(cost_data.get("service_costs"), pd.DataFrame)
                else []
            ),
            "region_costs": (
                cost_data["region_costs"].to_dict(orient="records")
                if isinstance(cost_data.get("region_costs"), pd.DataFrame)
                else []
            ),
            "daily_costs": (
                cost_data["daily_costs"].to_dict(orient="records")
                if isinstance(cost_data.get("daily_costs"), pd.DataFrame)
                else []
            ),
        }

    return {
        "resources": resources_df.to_dict(orient="records") if not resources_df.empty else [],
        "cost_data": cost_payload,
        "models": bedrock_costs.get("models") or [],
        "bedrock_summary": {
            "total_cost_usd": bedrock_costs.get("total_cost_usd", 0.0),
            "total_invocations": bedrock_costs.get("total_invocations", 0),
            "total_input_tokens": bedrock_costs.get("total_input_tokens", 0),
            "total_output_tokens": bedrock_costs.get("total_output_tokens", 0),
        },
        "idle_resources": idle_data.get("items") or [],
        "anomalies": anomalies_data.get("anomalies") or [],
    }


def _render_finops_chat_tab(
    *,
    resources_df: pd.DataFrame,
    cost_data: dict[str, Any] | None,
    bedrock_costs: dict[str, Any],
    idle_data: dict[str, Any],
    anomalies_data: dict[str, Any],
    llm_service: BedrockService,
) -> None:
    st.subheader("💬 FinOps Assistant Chat")
    st.caption(
        f"Provider: `{llm_service.provider_name}` (`{llm_service.model_id}`) · "
        f"Grounded in **{len(resources_df)}** resources, "
        f"**{len(bedrock_costs.get('models') or [])}** Bedrock models, "
        f"**{len(idle_data.get('items') or [])}** idle items, and "
        f"**{int(anomalies_data.get('anomaly_count', 0))}** anomalies."
    )

    history: list[dict[str, str]] = st.session_state.setdefault("finops_chat_history", [])

    prompt_cols = st.columns([2, 2, 2, 1])
    pending_question: str | None = None
    for idx, prompt_text in enumerate(CHAT_PROMPTS):
        with prompt_cols[idx]:
            if st.button(prompt_text, key=f"chat_quick_{idx}", **_stretch_kwarg(st.button)):
                pending_question = prompt_text
    with prompt_cols[3]:
        if st.button("Clear Chat", key="chat_clear_btn", **_stretch_kwarg(st.button)):
            st.session_state["finops_chat_history"] = []
            st.rerun()

    with st.form("finops_chat_form", clear_on_submit=True):
        input_col, submit_col = st.columns([5, 1])
        with input_col:
            typed_question = st.text_input(
                "Ask about your AWS spend, idle GPUs, Bedrock models, or anomalies:",
                label_visibility="collapsed",
                placeholder="Ask a FinOps question (e.g., How much can we save on idle GPUs?)...",
            )
        with submit_col:
            submitted = st.form_submit_button(
                "Send",
                type="primary",
                **_stretch_kwarg(st.form_submit_button),
            )
        if submitted and typed_question.strip():
            pending_question = typed_question.strip()

    if pending_question:
        history.append({"role": "user", "content": pending_question})
        context = _build_chat_context(
            resources_df=resources_df,
            cost_data=cost_data,
            bedrock_costs=bedrock_costs,
            idle_data=idle_data,
            anomalies_data=anomalies_data,
        )
        with st.spinner(f"Asking {llm_service.provider_name}..."):
            try:
                answer = llm_service.chat_with_aws_expert(pending_question, context=context)
            except (SSRFViolationError, LLMProviderError) as exc:
                answer = f"Error invoking `{llm_service.provider_name}`: {exc}"
        history.append({"role": "assistant", "content": answer})

    if not history:
        with st.chat_message("assistant"):
            st.markdown(
                "Ask me anything about your AWS spend, idle GPU/EC2 savings, Bedrock model "
                "token usage, or detected cost anomalies. Pick a quick prompt above or type a "
                "question below."
            )
    else:
        for message in history:
            with st.chat_message(message["role"]):
                st.markdown(message["content"])


# ---------------------------------------------------------------------------
# Main entrypoint
# ---------------------------------------------------------------------------


def main() -> None:
    controls = _render_sidebar()
    mock_mode: bool = controls["mock_mode"]
    redact_mode: bool = controls["redact_mode"]
    llm_service: BedrockService = controls["llm_service"]
    service_filter: list[str] = controls["service_filter"]
    gpu_only_filter: bool = controls["gpu_only_filter"]
    idle_only_filter: bool = controls["idle_only_filter"]

    resources_df = fetch_resources(mock_mode, redact_mode)
    cost_data = fetch_cost_analysis(mock_mode, redact_mode, days=30)
    predictions = fetch_cost_predictions(mock_mode, redact_mode, days=30)
    bedrock_costs = fetch_bedrock_costs(mock_mode, redact_mode, days=30)
    anomalies_data = fetch_cost_anomalies(mock_mode, redact_mode, days=30, z_threshold=2.0)
    idle_data = fetch_idle_resources(mock_mode, redact_mode, cpu_threshold=20.0, gpu_only=False)
    recommendations_df = fetch_recommendations(mock_mode, redact_mode)

    _render_header_and_kpis(
        mock_mode=mock_mode,
        redact_mode=redact_mode,
        cost_data=cost_data,
        predictions=predictions,
        bedrock_costs=bedrock_costs,
        anomalies_data=anomalies_data,
        idle_data=idle_data,
    )

    tab_cost, tab_idle, tab_query, tab_metrics, tab_chat = st.tabs(
        [
            "📊 Cost & Anomalies",
            "💡 Idle & Optimization",
            "🔍 Resource Query",
            "📈 Resource Metrics",
            "💬 FinOps Chat",
        ]
    )

    with tab_cost:
        _render_cost_and_anomalies_tab(
            mock_mode=mock_mode,
            redact_mode=redact_mode,
            cost_data=cost_data,
            predictions=predictions,
            bedrock_costs=bedrock_costs,
            anomalies_data=anomalies_data,
            llm_service=llm_service,
        )

    with tab_idle:
        _render_idle_and_optimization_tab(
            mock_mode=mock_mode,
            redact_mode=redact_mode,
            idle_data=idle_data,
            recommendations_df=recommendations_df,
            service_filter=service_filter,
            gpu_only_filter=gpu_only_filter,
            llm_service=llm_service,
        )

    with tab_query:
        _render_resource_query_tab(
            resources_df=resources_df,
            idle_data=idle_data,
            service_filter=service_filter,
            gpu_only_filter=gpu_only_filter,
            idle_only_filter=idle_only_filter,
            llm_service=llm_service,
        )

    with tab_metrics:
        _render_resource_metrics_tab(
            resources_df=resources_df,
            idle_data=idle_data,
            gpu_only_filter=gpu_only_filter,
            idle_only_filter=idle_only_filter,
        )

    with tab_chat:
        _render_finops_chat_tab(
            resources_df=resources_df,
            cost_data=cost_data,
            bedrock_costs=bedrock_costs,
            idle_data=idle_data,
            anomalies_data=anomalies_data,
            llm_service=llm_service,
        )

    with st.expander("ℹ️ Usage & Read-Only Guardrails", expanded=False):
        st.markdown(
            "- **Read-Only Enforcement**: Every AWS SDK call flows through "
            "`aws_finops.ReadOnlyClientProxy` with an explicit allowlist of describe/list/get "
            "operations — zero start/stop/terminate/delete mutations.\n"
            "- **Synthetic Demo Mode**: Launch with `streamlit run app.py -- --mock` or "
            "`AWS_FINOPS_MOCK=1` to inspect deterministic sample fixtures without AWS credentials.\n"
            "- **Pluggable LLM Backends**: Switch between offline Mock, local Ollama (loopback "
            "SSRF-guarded), OpenAI-compatible APIs, or Amazon Bedrock in the sidebar.\n"
            "- **Cache TTL**: Collected data is cached for 5 minutes per `(data_source, redaction)` "
            "configuration; use **Refresh Data Cache** in the sidebar to force a reload."
        )

    st.divider()
    redaction_label = "Enabled" if redact_mode else "Disabled"
    st.caption(
        f"Read-only AWS APIs enforced · Active LLM backend: `{llm_service.provider_name}` "
        f"(`{llm_service.model_id}`) · Sensitive ID redaction: **{redaction_label}** · "
        "Monitoring Azure costs too? Try [hyeonsangjeon/azmeter](https://github.com/hyeonsangjeon/azmeter)."
    )


if __name__ == "__main__":
    main()



