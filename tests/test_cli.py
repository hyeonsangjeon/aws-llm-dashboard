"""Tests for the pure-stdlib read-only ``aws_finops.cli`` interface."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from aws_finops.cli import MOCK_BANNER, main


@pytest.fixture(autouse=True)
def _clean_finops_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AWS_FINOPS_MOCK", raising=False)
    monkeypatch.delenv("AWS_FINOPS_REDACT", raising=False)


def _run_cli_subprocess(*args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.pop("AWS_FINOPS_MOCK", None)
    env.pop("AWS_FINOPS_REDACT", None)
    return subprocess.run(
        [sys.executable, "-m", "aws_finops", *args],
        text=True,
        capture_output=True,
        env=env,
        timeout=30,
        check=False,
    )


def test_cli_idle_mock_json(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["idle", "--mock", "--format", "json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["read_only"] is True
    assert payload["is_mock"] is True
    assert payload["redacted"] is True
    assert payload["summary"]["idle_count"] == len(payload["items"])
    assert payload["items"]
    ec2_items = [item for item in payload["items"] if item["service_type"] == "EC2"]
    assert ec2_items
    assert all(item["resource_id"].startswith("i-****") for item in ec2_items)


def test_cli_idle_mock_gpu_only_table_banner_and_redacted(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = main(["idle", "--mock", "--gpu-only", "--format", "table"])
    assert code == 0
    out = capsys.readouterr().out
    assert MOCK_BANNER in out
    assert "[READ-ONLY]" in out
    assert "[REDACTED]" in out
    assert "i-****" in out
    assert "i-00000000000010a1" not in out
    assert "g5.2xlarge" in out
    assert "p4d.24xlarge" in out
    assert "m6i.2xlarge" not in out


def test_cli_idle_mock_no_redact_json(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["idle", "--mock", "--no-redact", "--format", "json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["is_mock"] is True
    assert payload["redacted"] is False
    resource_ids = {item["resource_id"] for item in payload["items"]}
    assert "i-00000000000010a1" in resource_ids
    assert "i-00000000000010b2" in resource_ids


def test_cli_bedrock_costs_mock_days_14_json(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["bedrock-costs", "--mock", "--days", "14", "--format", "json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["read_only"] is True
    assert payload["is_mock"] is True
    assert payload["days"] == 14
    assert payload["total_cost_usd"] > 0
    assert payload["total_invocations"] > 0
    assert len(payload["models"]) == 3


def test_cli_anomalies_mock_json(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["anomalies", "--mock", "--format", "json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["read_only"] is True
    assert payload["is_mock"] is True
    assert payload["anomaly_count"] >= 1
    assert len(payload["anomalies"]) == payload["anomaly_count"]
    services = {item["service"] for item in payload["anomalies"]}
    assert "Amazon Bedrock" in services


def test_cli_resources_mock_ec2_gpu_only_json(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["resources", "--mock", "--service", "EC2", "--gpu-only", "--format", "json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["read_only"] is True
    assert payload["is_mock"] is True
    assert payload["redacted"] is True
    assert payload["count"] == 3
    for resource in payload["resources"]:
        assert resource["service_type"] == "EC2"
        assert resource["details"]["is_gpu"] is True
        assert resource["resource_id"].startswith("i-****")


def test_cli_recommendations_mock_json(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["recommendations", "--mock", "--format", "json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["read_only"] is True
    assert payload["is_mock"] is True
    assert payload["count"] >= 1
    assert payload["total_estimated_monthly_savings_usd"] > 0
    categories = {rec["category"] for rec in payload["recommendations"]}
    assert "idle_gpu_ec2" in categories
    assert "bedrock_model_tiering" in categories


def test_cli_invalid_argument_ranges_return_exit_2(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["bedrock-costs", "--mock", "--days", "0"]) == 2
    assert "between 1 and 90" in capsys.readouterr().err

    assert main(["anomalies", "--mock", "--days", "2"]) == 2
    assert "between 3 and 90" in capsys.readouterr().err

    assert main(["idle", "--mock", "--cpu-threshold", "105"]) == 2
    assert "between 0 and 100" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("argv", "expected_key"),
    [
        (["idle", "--mock", "--format", "json"], "items"),
        (["bedrock-costs", "--mock", "--days", "14", "--format", "json"], "models"),
        (["anomalies", "--mock", "--format", "json"], "anomalies"),
        (["resources", "--mock", "--service", "EC2", "--gpu-only", "--format", "json"], "resources"),
        (["recommendations", "--mock", "--format", "json"], "recommendations"),
    ],
)
def test_cli_subprocess_json_commands(argv: list[str], expected_key: str) -> None:
    proc = _run_cli_subprocess(*argv)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["read_only"] is True
    assert data["is_mock"] is True
    assert expected_key in data


def test_cli_subprocess_idle_table_banner() -> None:
    proc = _run_cli_subprocess("idle", "--mock", "--gpu-only", "--format", "table")
    assert proc.returncode == 0, proc.stderr
    assert MOCK_BANNER in proc.stdout
    assert "[REDACTED]" in proc.stdout
