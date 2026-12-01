"""Tests for the zero-extra-dep JSON-RPC 2.0 Read-Only AWS FinOps MCP server."""

from __future__ import annotations

import http.client
import io
import json
import subprocess
import sys
import threading
from http.server import ThreadingHTTPServer
from typing import Any

import pytest

from aws_finops import mcp_server as mcp_mod
from aws_finops.collector import AWSFinOpsCollector
from aws_finops.mcp_server import (
    INVALID_PARAMS,
    MAX_HTTP_BODY_BYTES,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    PROTOCOL_VERSION,
    SERVER_NAME,
    MCPServer,
)

EXPECTED_TOOLS = {
    "aws_finops_idle_resources",
    "aws_finops_bedrock_costs",
    "aws_finops_cost_anomalies",
    "aws_finops_list_resources",
    "aws_finops_optimization_recommendations",
}


@pytest.fixture
def mock_mcp_server() -> MCPServer:
    collector = AWSFinOpsCollector(mock=True, redact=True)
    return MCPServer(collector)


# --- Direct JSON-RPC protocol & tool tests ---


def test_protocol_handshake_ping_and_tools_list(mock_mcp_server: MCPServer) -> None:
    init_resp = mock_mcp_server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": PROTOCOL_VERSION},
        }
    )
    assert init_resp is not None
    assert init_resp["id"] == 1
    assert init_resp["result"]["protocolVersion"] == PROTOCOL_VERSION
    assert init_resp["result"]["serverInfo"]["name"] == SERVER_NAME
    assert "tools" in init_resp["result"]["capabilities"]

    notif_resp = mock_mcp_server.handle_request(
        {"jsonrpc": "2.0", "method": "notifications/initialized"}
    )
    assert notif_resp is None

    ping_resp = mock_mcp_server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "ping"})
    assert ping_resp == {"jsonrpc": "2.0", "id": 2, "result": {}}

    list_resp = mock_mcp_server.handle_request({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    assert list_resp is not None
    tools = list_resp["result"]["tools"]
    assert len(tools) == 5
    assert {tool["name"] for tool in tools} == EXPECTED_TOOLS
    for tool in tools:
        assert tool["annotations"]["readOnlyHint"] is True
        assert tool["annotations"]["destructiveHint"] is False


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("aws_finops_idle_resources", {"gpu_only": True}),
        ("aws_finops_bedrock_costs", {"days": 7}),
        ("aws_finops_cost_anomalies", {}),
        ("aws_finops_list_resources", {}),
        ("aws_finops_optimization_recommendations", {}),
    ],
)
def test_tools_call_all_five_tools_mock_redacted(
    mock_mcp_server: MCPServer,
    tool_name: str,
    arguments: dict[str, Any],
) -> None:
    resp = mock_mcp_server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": f"call-{tool_name}",
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
    )
    assert resp is not None
    assert "error" not in resp
    result = resp["result"]
    assert result["isError"] is False

    payload = result["structuredContent"]
    assert payload["read_only"] is True
    assert payload["is_mock"] is True
    assert payload["redacted"] is True

    text_block = result["content"][0]["text"]
    assert json.loads(text_block)["is_mock"] is True
    # Ensure raw synthetic IDs / IPs / account numbers never leak when redacted=True.
    assert "i-00000000000010a1" not in text_block
    assert "i-00000000000010b2" not in text_block
    assert "10.0.12.41" not in text_block
    assert "000000000000" not in text_block

    if tool_name == "aws_finops_idle_resources":
        assert payload["items"]
        assert all(item["is_gpu"] is True for item in payload["items"])
        assert all(item["resource_id"].startswith("i-****") for item in payload["items"])
    elif tool_name == "aws_finops_bedrock_costs":
        assert payload["days"] == 7
        assert payload["total_cost_usd"] > 0
        assert len(payload["models"]) >= 1
    elif tool_name == "aws_finops_cost_anomalies":
        assert payload["anomaly_count"] >= 1
    elif tool_name == "aws_finops_list_resources":
        assert payload["count"] == 12
        ec2_ids = [r["resource_id"] for r in payload["resources"] if r["service_type"] == "EC2"]
        assert all(rid.startswith("i-****") for rid in ec2_ids)
    elif tool_name == "aws_finops_optimization_recommendations":
        assert payload["count"] >= 1
        assert payload["total_estimated_monthly_savings_usd"] > 0


# --- Error handling tests ---


def test_error_handling_parse_unknown_method_tool_and_out_of_range(
    mock_mcp_server: MCPServer,
) -> None:
    # Invalid JSON via serve_stdio -> -32700
    in_buf = io.StringIO("{not valid json\n")
    out_buf = io.StringIO()
    mock_mcp_server.serve_stdio(stdin=in_buf, stdout=out_buf)
    parse_resp = json.loads(out_buf.getvalue().strip())
    assert parse_resp["error"]["code"] == PARSE_ERROR

    # Unknown method -> -32601
    unknown_method = mock_mcp_server.handle_request(
        {"jsonrpc": "2.0", "id": 10, "method": "resources/delete"}
    )
    assert unknown_method is not None
    assert unknown_method["error"]["code"] == METHOD_NOT_FOUND

    # Unknown tool -> -32602
    unknown_tool = mock_mcp_server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "aws_finops_terminate_all", "arguments": {}},
        }
    )
    assert unknown_tool is not None
    assert unknown_tool["error"]["code"] == INVALID_PARAMS

    # Out-of-range arguments -> -32602
    bad_days = mock_mcp_server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {"name": "aws_finops_bedrock_costs", "arguments": {"days": 999}},
        }
    )
    assert bad_days is not None
    assert bad_days["error"]["code"] == INVALID_PARAMS

    bad_cpu = mock_mcp_server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 13,
            "method": "tools/call",
            "params": {"name": "aws_finops_idle_resources", "arguments": {"cpu_threshold": 150}},
        }
    )
    assert bad_cpu is not None
    assert bad_cpu["error"]["code"] == INVALID_PARAMS


def test_runtime_collector_exception_returns_sanitized_is_error(
    mock_mcp_server: MCPServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_access_key = "AKIA" + "0000000000000004"

    def _boom(**kwargs: Any) -> dict[str, Any]:
        raise RuntimeError(
            "Failed reading arn:aws:ec2:us-east-1:123456789012:instance/i-00000000000010a1 "
            f"using {fake_access_key} from 10.0.12.41"
        )

    monkeypatch.setattr(mock_mcp_server.collector, "get_idle_resources", _boom)

    resp = mock_mcp_server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 20,
            "method": "tools/call",
            "params": {"name": "aws_finops_idle_resources", "arguments": {}},
        }
    )
    assert resp is not None
    assert "error" not in resp
    result = resp["result"]
    assert result["isError"] is True
    err_text = result["content"][0]["text"]
    assert "RuntimeError:" in err_text
    assert "123456789012" not in err_text
    assert "i-00000000000010a1" not in err_text
    assert fake_access_key not in err_text
    assert "AKIA****************" in err_text
    assert "10.0.12.41" not in err_text
    assert "i-****10a1" in err_text
    assert "************" in err_text
    assert "[REDACTED_IP]" in err_text


# --- Real stdio subprocess integration test ---


def test_mcp_server_stdio_subprocess_mock() -> None:
    messages = [
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": PROTOCOL_VERSION},
            }
        ),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "aws_finops_idle_resources",
                    "arguments": {"gpu_only": True},
                },
            }
        ),
        "{invalid-json-line",
    ]
    proc = subprocess.run(
        [sys.executable, "-m", "aws_finops.mcp_server", "--mock"],
        input="\n".join(messages) + "\n",
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    # 5 responses expected (notifications/initialized yields no response)
    assert len(lines) == 5
    responses = [json.loads(line) for line in lines]

    assert responses[0]["id"] == 1
    assert responses[0]["result"]["serverInfo"]["name"] == SERVER_NAME
    assert responses[1] == {"jsonrpc": "2.0", "id": 2, "result": {}}
    assert responses[2]["id"] == 3
    assert {t["name"] for t in responses[2]["result"]["tools"]} == EXPECTED_TOOLS

    call_res = responses[3]["result"]
    assert call_res["isError"] is False
    structured = call_res["structuredContent"]
    assert structured["read_only"] is True
    assert structured["is_mock"] is True
    assert structured["redacted"] is True
    assert all(item["resource_id"].startswith("i-****") for item in structured["items"])

    assert responses[4]["error"]["code"] == PARSE_ERROR


# --- Loopback HTTP transport & bind-guard tests ---


def test_mcp_http_transport_loopback_and_oversized_payload(
    mock_mcp_server: MCPServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_httpd: list[ThreadingHTTPServer] = []
    ready = threading.Event()
    orig_create = mock_mcp_server.create_http_server

    def _capturing_create(*args: Any, **kwargs: Any) -> ThreadingHTTPServer:
        httpd = orig_create(*args, **kwargs)
        captured_httpd.append(httpd)
        ready.set()
        return httpd

    monkeypatch.setattr(mock_mcp_server, "create_http_server", _capturing_create)

    thread = threading.Thread(
        target=mock_mcp_server.serve_http,
        kwargs={"host": "127.0.0.1", "port": 0},
        daemon=True,
    )
    thread.start()
    assert ready.wait(timeout=5.0), "HTTP MCP server failed to start"
    httpd = captured_httpd[0]
    port = httpd.server_address[1]

    try:
        # 1. GET /healthz
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", "/healthz")
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200
            assert body["status"] == "ok"
            assert body["server"] == SERVER_NAME
            assert body["read_only"] is True
            assert body["is_mock"] is True
            assert body["redacted"] is True
        finally:
            conn.close()

        # 2. POST /mcp tools/list
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            req_bytes = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode(
                "utf-8"
            )
            conn.request(
                "POST",
                "/mcp",
                body=req_bytes,
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200
            assert {t["name"] for t in body["result"]["tools"]} == EXPECTED_TOOLS
        finally:
            conn.close()

        # 3. POST /mcp notification -> 202
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            notif_bytes = json.dumps(
                {"jsonrpc": "2.0", "method": "notifications/initialized"}
            ).encode("utf-8")
            conn.request(
                "POST",
                "/mcp",
                body=notif_bytes,
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            raw = resp.read()
            assert resp.status == 202
            assert raw == b""
        finally:
            conn.close()

        # 4. Oversized payload -> 413
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.putrequest("POST", "/mcp")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(MAX_HTTP_BODY_BYTES + 1))
            conn.endheaders()
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 413
            assert "error" in body
        finally:
            conn.close()
    finally:
        httpd.shutdown()
        thread.join(timeout=5.0)
        httpd.server_close()


@pytest.mark.parametrize("bad_host", ["0.0.0.0", "192.168.1.5"])
def test_mcp_http_rejects_non_loopback_bind_without_allow_remote(
    mock_mcp_server: MCPServer,
    bad_host: str,
) -> None:
    with pytest.raises(ValueError, match="non-loopback"):
        mock_mcp_server.serve_http(host=bad_host, port=0)

    with pytest.raises(ValueError, match="non-loopback"):
        mock_mcp_server.create_http_server(host=bad_host, port=0, allow_remote=False)


def test_mcp_http_allows_non_loopback_bind_when_allow_remote_true(
    mock_mcp_server: MCPServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound: list[tuple[str, int]] = []

    class DummyHTTPServer:
        def __init__(self, server_address: tuple[str, int], handler_cls: Any) -> None:
            bound.append(server_address)
            self.server_address = server_address
            self.handler_cls = handler_cls

    monkeypatch.setattr(mcp_mod, "ThreadingHTTPServer", DummyHTTPServer)

    httpd = mock_mcp_server.create_http_server(host="0.0.0.0", port=8765, allow_remote=True)
    assert isinstance(httpd, DummyHTTPServer)
    assert bound == [("0.0.0.0", 8765)]
