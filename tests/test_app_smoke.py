"""Focused Streamlit AppTest smoke tests for app.py."""

from __future__ import annotations

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

APP_PATH = Path(__file__).resolve().parent.parent / "app.py"

EXPECTED_KPI_LABELS = {
    "30-Day Spend",
    "Idle GPU / EC2 Savings (30d)",
    "Bedrock Token Spend (30d)",
    "Detected Spend Anomalies",
}


@pytest.fixture(autouse=True)
def _isolated_mock_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Configure deterministic offline mock defaults and isolate ambient LLM env vars."""
    for var in (
        "OLLAMA_BASE_URL",
        "OLLAMA_MODEL",
        "OPENAI_BASE_URL",
        "OPENAI_API_KEY",
        "OPENAI_MODEL",
        "OPENAI_ALLOW_PRIVATE_ENDPOINTS",
        "BEDROCK_MODEL_ID",
        "LLM_ALLOWED_HOSTS",
    ):
        monkeypatch.delenv(var, raising=False)

    monkeypatch.setenv("AWS_FINOPS_MOCK", "1")
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.setenv("AWS_FINOPS_REDACT", "1")


def test_app_renders_mock_dashboard_with_demo_notice_and_kpis() -> None:
    at = AppTest.from_file(str(APP_PATH), default_timeout=30)
    at.run()

    assert not at.exception
    assert any("Synthetic Demo Mode" in info.value for info in at.info)

    rendered_metrics = {metric.label: metric.value for metric in at.metric}
    assert EXPECTED_KPI_LABELS.issubset(rendered_metrics.keys())
    assert rendered_metrics["30-Day Spend"].startswith("$")
    assert rendered_metrics["Idle GPU / EC2 Savings (30d)"].startswith("$")
    assert rendered_metrics["Bedrock Token Spend (30d)"].startswith("$")
    assert "spike" in rendered_metrics["Detected Spend Anomalies"]


def test_app_ssrf_guard_falls_back_safely_on_metadata_ollama_url() -> None:
    at = AppTest.from_file(str(APP_PATH), default_timeout=30)
    at.run()
    assert not at.exception

    at.sidebar.selectbox(key="sidebar_llm_provider").select("Ollama (Local)").run()
    assert not at.exception

    at.sidebar.text_input(key="sidebar_ollama_url").input("http://169.254.169.254").run()
    assert not at.exception

    sidebar_errors = [err.value for err in at.sidebar.error]
    assert any(
        "LLM endpoint validation failed" in msg and "Mock (Offline)" in msg
        for msg in sidebar_errors
    ), f"Expected SSRF validation fallback error, got: {sidebar_errors}"
    assert any("Active LLM backend: `mock`" in cap.value for cap in at.caption)


def test_app_redaction_toggle_switches_cleanly_without_stale_exceptions() -> None:
    at = AppTest.from_file(str(APP_PATH), default_timeout=30)
    at.run()
    assert not at.exception
    assert at.sidebar.checkbox(key="sidebar_redact_mode").value is True
    assert any("Sensitive ID redaction: **Enabled**" in cap.value for cap in at.caption)
    redacted_selected = at.selectbox(key="query_selected_resource_id").value

    at.sidebar.checkbox(key="sidebar_redact_mode").uncheck().run()
    assert not at.exception
    assert at.sidebar.checkbox(key="sidebar_redact_mode").value is False
    assert any("Sensitive ID redaction: **Disabled**" in cap.value for cap in at.caption)
    unredacted_selected = at.selectbox(key="query_selected_resource_id").value
    assert unredacted_selected != redacted_selected

    at.sidebar.checkbox(key="sidebar_redact_mode").check().run()
    assert not at.exception
    assert at.sidebar.checkbox(key="sidebar_redact_mode").value is True
    assert any("Sensitive ID redaction: **Enabled**" in cap.value for cap in at.caption)
