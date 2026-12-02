"""Zero-extra-dependency JSON-RPC 2.0 Read-Only MCP Server for AWS FinOps.

Strict stdout discipline: in stdio mode, ``stdout`` carries *only* newline-delimited
JSON-RPC 2.0 responses. All diagnostics and warnings go exclusively to ``sys.stderr``.
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
import math
import os
import socket
import sys
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, TextIO

from .collector import AWSFinOpsCollector
from .readonly import redact_sensitive

SERVER_NAME = "aws-finops-mcp"
SERVER_VERSION = "0.2.0"
PROTOCOL_VERSION = "2024-11-05"

MAX_HTTP_BODY_BYTES = 1024 * 1024  # 1 MiB
LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

_READ_ONLY_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

_VALID_SERVICE_TYPES: frozenset[str] = frozenset({"EC2", "RDS", "Lambda", "S3"})

_TOOL_DEFINITIONS: tuple[dict[str, Any], ...] = (
    {
        "name": "aws_finops_idle_resources",
        "description": (
            "Detect idle GPU/EC2 instances, stopped EC2 instances still incurring EBS "
            "charges, and low-connection RDS databases with estimated monthly savings."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "cpu_threshold": {
                    "type": "number",
                    "default": 20.0,
                    "minimum": 0,
                    "maximum": 100,
                    "description": (
                        "Utilization threshold percentage below which running EC2/GPU "
                        "instances are flagged as idle."
                    ),
                },
                "gpu_only": {
                    "type": "boolean",
                    "default": False,
                    "description": "When true, return only GPU/ML accelerator EC2 instances.",
                },
                "include_stopped": {
                    "type": "boolean",
                    "default": True,
                    "description": (
                        "When true, include stopped EC2 instances incurring attached EBS costs."
                    ),
                },
                "min_rds_connections": {
                    "type": "integer",
                    "default": 5,
                    "minimum": 0,
                    "description": (
                        "Minimum DatabaseConnections count below which RDS instances are "
                        "flagged as idle."
                    ),
                },
            },
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "aws_finops_bedrock_costs",
        "description": (
            "Retrieve Amazon Bedrock spend, invocation counts, and input/output token "
            "volume broken down by model over a rolling lookback window."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "default": 30,
                    "minimum": 1,
                    "maximum": 90,
                    "description": "Lookback window in days (1 to 90).",
                },
            },
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "aws_finops_cost_anomalies",
        "description": (
            "Detect daily AWS spend spikes using statistical z-score analysis and "
            "(in live mode) AWS Cost Anomaly Detection."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "default": 30,
                    "minimum": 3,
                    "maximum": 90,
                    "description": "Lookback window in days (3 to 90).",
                },
                "z_threshold": {
                    "type": "number",
                    "default": 2.0,
                    "exclusiveMinimum": 0,
                    "description": "Minimum z-score required to report a spend spike.",
                },
            },
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "aws_finops_list_resources",
        "description": (
            "List AWS resources (EC2, RDS, Lambda, S3) with optional service, region, "
            "status, and GPU accelerator filters."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "service_type": {
                    "type": "string",
                    "enum": ["EC2", "RDS", "Lambda", "S3"],
                    "description": "Optional AWS service filter.",
                },
                "region": {
                    "type": "string",
                    "description": "Optional AWS region filter (e.g., us-east-1).",
                },
                "status": {
                    "type": "string",
                    "description": "Optional status filter (e.g., running, stopped, available).",
                },
                "gpu_only": {
                    "type": "boolean",
                    "default": False,
                    "description": "When true, return only GPU/ML accelerator EC2 instances.",
                },
            },
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "aws_finops_optimization_recommendations",
        "description": (
            "Generate prioritized FinOps optimization recommendations combining idle "
            "EC2/GPU, stopped EC2, idle RDS, and Amazon Bedrock model-tiering guidance."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
)

logger = logging.getLogger(__name__)


def list_tool_definitions() -> list[dict[str, Any]]:
    """Return a deep copy of all registered read-only MCP tool definitions."""
    return copy.deepcopy(list(_TOOL_DEFINITIONS))


def is_loopback_host(host: str) -> bool:
    """Return True if ``host`` is an allowed local loopback bind address."""
    return host.strip().lower() in LOOPBACK_HOSTS


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _env_falsy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"0", "false", "no", "off"}


class _InvalidParamsError(ValueError):
    """Raised when MCP tool arguments fail schema validation."""


def _reject_unknown_keys(arguments: dict[str, Any], allowed: frozenset[str]) -> None:
    unknown = sorted(set(arguments.keys()) - allowed)
    if unknown:
        raise _InvalidParamsError(f"Unexpected argument(s): {', '.join(unknown)}")


def _require_bool(arguments: dict[str, Any], key: str, default: bool) -> bool:
    value = arguments.get(key)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise _InvalidParamsError(f"Argument '{key}' must be a boolean")
    return value


def _require_int(
    arguments: dict[str, Any],
    key: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    value = arguments.get(key)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise _InvalidParamsError(f"Argument '{key}' must be an integer")
    if minimum is not None and value < minimum:
        raise _InvalidParamsError(f"Argument '{key}' must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise _InvalidParamsError(f"Argument '{key}' must be <= {maximum}")
    return value


def _require_number(
    arguments: dict[str, Any],
    key: str,
    default: float,
    *,
    minimum: float | None = None,
    exclusive_minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    value = arguments.get(key)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _InvalidParamsError(f"Argument '{key}' must be a number")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise _InvalidParamsError(f"Argument '{key}' must be a finite number")
    if minimum is not None and numeric < minimum:
        raise _InvalidParamsError(f"Argument '{key}' must be >= {minimum}")
    if exclusive_minimum is not None and numeric <= exclusive_minimum:
        raise _InvalidParamsError(f"Argument '{key}' must be > {exclusive_minimum}")
    if maximum is not None and numeric > maximum:
        raise _InvalidParamsError(f"Argument '{key}' must be <= {maximum}")
    return numeric


def _optional_str(
    arguments: dict[str, Any],
    key: str,
    *,
    choices: frozenset[str] | None = None,
) -> str | None:
    value = arguments.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _InvalidParamsError(f"Argument '{key}' must be a string")
    stripped = value.strip()
    if not stripped:
        return None
    if choices is not None and stripped not in choices:
        allowed_list = ", ".join(sorted(choices))
        raise _InvalidParamsError(f"Argument '{key}' must be one of: {allowed_list}")
    return stripped


def _jsonrpc_ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(
    req_id: Any,
    code: int,
    message: str,
    data: Any = None,
) -> dict[str, Any]:
    error_obj: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error_obj["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": error_obj}


class _IPv6ThreadingHTTPServer(ThreadingHTTPServer):
    address_family = socket.AF_INET6


class MCPServer:
    """Zero-extra-dep JSON-RPC 2.0 MCP server exposing read-only AWS FinOps tools."""

    def __init__(self, collector: AWSFinOpsCollector) -> None:
        self.collector = collector
        self._tool_handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "aws_finops_idle_resources": self._call_idle_resources,
            "aws_finops_bedrock_costs": self._call_bedrock_costs,
            "aws_finops_cost_anomalies": self._call_cost_anomalies,
            "aws_finops_list_resources": self._call_list_resources,
            "aws_finops_optimization_recommendations": self._call_optimization_recommendations,
        }

    # --- Validated tool handlers ---

    def _call_idle_resources(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _reject_unknown_keys(
            arguments,
            frozenset({"cpu_threshold", "gpu_only", "include_stopped", "min_rds_connections"}),
        )
        cpu_threshold = _require_number(
            arguments, "cpu_threshold", 20.0, minimum=0.0, maximum=100.0
        )
        gpu_only = _require_bool(arguments, "gpu_only", False)
        include_stopped = _require_bool(arguments, "include_stopped", True)
        min_rds_connections = _require_int(arguments, "min_rds_connections", 5, minimum=0)
        return self.collector.get_idle_resources(
            cpu_threshold=cpu_threshold,
            gpu_only=gpu_only,
            include_stopped=include_stopped,
            min_rds_connections=min_rds_connections,
        )

    def _call_bedrock_costs(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _reject_unknown_keys(arguments, frozenset({"days"}))
        days = _require_int(arguments, "days", 30, minimum=1, maximum=90)
        return self.collector.get_bedrock_costs(days=days)

    def _call_cost_anomalies(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _reject_unknown_keys(arguments, frozenset({"days", "z_threshold"}))
        days = _require_int(arguments, "days", 30, minimum=3, maximum=90)
        z_threshold = _require_number(arguments, "z_threshold", 2.0, exclusive_minimum=0.0)
        return self.collector.get_cost_anomalies(days=days, z_threshold=z_threshold)

    def _call_list_resources(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _reject_unknown_keys(
            arguments, frozenset({"service_type", "region", "status", "gpu_only"})
        )
        service_type = _optional_str(arguments, "service_type", choices=_VALID_SERVICE_TYPES)
        region = _optional_str(arguments, "region")
        status = _optional_str(arguments, "status")
        gpu_only = _require_bool(arguments, "gpu_only", False)
        return self.collector.list_resources(
            service_type=service_type,
            region=region,
            status=status,
            gpu_only=gpu_only,
        )

    def _call_optimization_recommendations(self, arguments: dict[str, Any]) -> dict[str, Any]:
        _reject_unknown_keys(arguments, frozenset())
        return self.collector.get_optimization_recommendations()

    # --- JSON-RPC 2.0 dispatcher ---

    def handle_request(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """Process a single JSON-RPC 2.0 request and return a response dict or None."""
        if not isinstance(request, dict):
            return _jsonrpc_error(None, INVALID_REQUEST, "Invalid Request: expected JSON object")

        req_id = request.get("id")
        if request.get("jsonrpc") != "2.0":
            return _jsonrpc_error(req_id, INVALID_REQUEST, "Invalid Request: jsonrpc must be '2.0'")

        method = request.get("method")
        if not isinstance(method, str) or not method.strip():
            return _jsonrpc_error(
                req_id, INVALID_REQUEST, "Invalid Request: method must be a non-empty string"
            )

        params = request.get("params")
        if params is not None and not isinstance(params, dict):
            return _jsonrpc_error(
                req_id, INVALID_PARAMS, "Invalid params: expected JSON object"
            )
        params_dict: dict[str, Any] = params if isinstance(params, dict) else {}

        # Notifications receive no response.
        if method == "notifications/initialized" or (
            method.startswith("notifications/") and "id" not in request
        ):
            return None

        if method == "initialize":
            client_protocol = params_dict.get("protocolVersion")
            negotiated_version = (
                client_protocol
                if isinstance(client_protocol, str) and client_protocol.strip()
                else PROTOCOL_VERSION
            )
            return _jsonrpc_ok(
                req_id,
                {
                    "protocolVersion": negotiated_version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {
                        "name": SERVER_NAME,
                        "version": SERVER_VERSION,
                    },
                },
            )

        if method == "ping":
            return _jsonrpc_ok(req_id, {})

        if method == "tools/list":
            return _jsonrpc_ok(req_id, {"tools": list_tool_definitions()})

        if method == "tools/call":
            return self._handle_tool_call(req_id, params_dict)

        return _jsonrpc_error(req_id, METHOD_NOT_FOUND, f"Method not found: {method}")

    def _handle_tool_call(self, req_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name.strip():
            return _jsonrpc_error(req_id, INVALID_PARAMS, "Missing or invalid tool name")

        handler = self._tool_handlers.get(tool_name)
        if handler is None:
            return _jsonrpc_error(req_id, INVALID_PARAMS, f"Unknown tool: {tool_name}")

        raw_arguments = params.get("arguments")
        if raw_arguments is None:
            arguments: dict[str, Any] = {}
        elif isinstance(raw_arguments, dict):
            arguments = raw_arguments
        else:
            return _jsonrpc_error(
                req_id, INVALID_PARAMS, "Tool arguments must be a JSON object"
            )

        try:
            validated_result = self._invoke_validated_tool(tool_name, handler, arguments)
        except _InvalidParamsError as exc:
            return _jsonrpc_error(req_id, INVALID_PARAMS, str(exc))
        except Exception as exc:
            sanitized_msg = redact_sensitive(str(exc), enabled=True)
            err_text = (
                f"{type(exc).__name__}: {sanitized_msg}"
                if sanitized_msg
                else type(exc).__name__
            )
            logger.warning("Tool %s failed: %s", tool_name, err_text)
            return _jsonrpc_ok(
                req_id,
                {
                    "content": [{"type": "text", "text": err_text}],
                    "isError": True,
                },
            )

        return _jsonrpc_ok(
            req_id,
            {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(validated_result, indent=2, default=str),
                    }
                ],
                "structuredContent": validated_result,
                "isError": False,
            },
        )

    @staticmethod
    def _invoke_validated_tool(
        tool_name: str,
        handler: Callable[[dict[str, Any]], dict[str, Any]],
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        """Run parameter validation and collector execution for ``tool_name``."""
        del tool_name
        return handler(arguments)

    # --- Transports ---

    def serve_stdio(
        self,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
    ) -> None:
        """Serve newline-delimited JSON-RPC 2.0 messages over stdio."""
        in_stream = stdin if stdin is not None else sys.stdin
        out_stream = stdout if stdout is not None else sys.stdout

        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                response: dict[str, Any] | None = _jsonrpc_error(
                    None, PARSE_ERROR, f"Parse error: {exc.msg}"
                )
            else:
                response = self.handle_request(payload)

            if response is not None:
                out_stream.write(json.dumps(response, default=str) + "\n")
                out_stream.flush()

    def create_http_server(
        self,
        host: str = "127.0.0.1",
        port: int = 8765,
        allow_remote: bool = False,
    ) -> ThreadingHTTPServer:
        """Create a configured stdlib HTTP server with loopback bind protection."""
        if not allow_remote and not is_loopback_host(host):
            raise ValueError(
                f"Refusing to bind MCP HTTP server to non-loopback host {host!r}. "
                "Bind to 127.0.0.1/localhost/::1 or explicitly enable allow_remote."
            )

        mcp_server = self

        class _MCPRequestHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                logger.debug("MCP HTTP %s - %s", self.address_string(), format % args)

            def _send_json(
                self,
                status_code: int,
                body: dict[str, Any],
                *,
                close_connection: bool = False,
            ) -> None:
                encoded = json.dumps(body, default=str).encode("utf-8")
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                if close_connection:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                self.wfile.write(encoded)
                self.wfile.flush()

            def _send_empty(self, status_code: int) -> None:
                self.send_response(status_code)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                if path == "/healthz":
                    self._send_json(
                        200,
                        {
                            "status": "ok",
                            "server": SERVER_NAME,
                            "version": SERVER_VERSION,
                            "read_only": True,
                            "is_mock": mcp_server.collector.mock,
                            "redacted": mcp_server.collector.redact,
                        },
                    )
                    return
                self._send_json(404, {"error": "Not found"})

            def do_POST(self) -> None:
                path = self.path.split("?", 1)[0]
                if path != "/mcp":
                    self._send_json(404, {"error": "Not found"})
                    return

                raw_length = self.headers.get("Content-Length")
                if raw_length is None:
                    self._send_json(
                        400,
                        _jsonrpc_error(None, INVALID_REQUEST, "Missing Content-Length header"),
                        close_connection=True,
                    )
                    return

                try:
                    content_length = int(raw_length)
                except ValueError:
                    self._send_json(
                        400,
                        _jsonrpc_error(None, INVALID_REQUEST, "Invalid Content-Length header"),
                        close_connection=True,
                    )
                    return

                if content_length < 0:
                    self._send_json(
                        400,
                        _jsonrpc_error(None, INVALID_REQUEST, "Negative Content-Length header"),
                        close_connection=True,
                    )
                    return

                if content_length > MAX_HTTP_BODY_BYTES:
                    self._send_json(
                        413,
                        _jsonrpc_error(
                            None,
                            INVALID_REQUEST,
                            f"Request body exceeds {MAX_HTTP_BODY_BYTES} byte limit",
                        ),
                        close_connection=True,
                    )
                    return

                raw_body = self.rfile.read(content_length)
                try:
                    payload = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    self._send_json(
                        400,
                        _jsonrpc_error(None, PARSE_ERROR, f"Parse error: {exc}"),
                    )
                    return

                response = mcp_server.handle_request(payload)
                if response is None:
                    self._send_empty(202)
                else:
                    self._send_json(200, response)

        server_cls = _IPv6ThreadingHTTPServer if ":" in host else ThreadingHTTPServer
        return server_cls((host, port), _MCPRequestHandler)

    def serve_http(
        self,
        host: str = "127.0.0.1",
        port: int = 8765,
        allow_remote: bool = False,
    ) -> None:
        """Start the HTTP MCP server on ``host:port`` until interrupted."""
        httpd = self.create_http_server(host=host, port=port, allow_remote=allow_remote)
        actual_host, actual_port = httpd.server_address[:2]
        logger.info(
            "%s v%s listening on http://%s:%s/mcp (read_only=True, is_mock=%s, redacted=%s)",
            SERVER_NAME,
            SERVER_VERSION,
            actual_host,
            actual_port,
            self.collector.mock,
            self.collector.redact,
        )
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.server_close()


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for the read-only AWS FinOps MCP server."""
    parser = argparse.ArgumentParser(
        prog="aws-finops-mcp",
        description=(
            "Read-only AWS FinOps MCP Server (stdio or HTTP JSON-RPC 2.0, zero extra deps)."
        ),
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help="MCP transport protocol (default: stdio).",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="HTTP bind host (default: 127.0.0.1; non-loopback requires --allow-remote-bind).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="HTTP bind port (default: 8765).",
    )
    parser.add_argument(
        "--allow-remote-bind",
        action="store_true",
        default=False,
        help="Explicitly allow binding HTTP transport to a non-loopback interface.",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        default=False,
        help="Use deterministic synthetic demo data (also enabled via AWS_FINOPS_MOCK=1).",
    )
    parser.add_argument(
        "--no-redact",
        action="store_true",
        default=False,
        help="Disable default sensitive ID/account redaction (also via AWS_FINOPS_REDACT=0).",
    )
    parser.add_argument(
        "--region",
        action="append",
        dest="regions",
        default=None,
        help="Target AWS region (repeatable, e.g., --region us-east-1 --region us-west-2).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``aws-finops-mcp`` and ``python -m aws_finops.mcp_server``."""
    logging.basicConfig(
        level=logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )

    parser = build_parser()
    args = parser.parse_args(argv)

    use_mock = bool(args.mock or _env_truthy("AWS_FINOPS_MOCK"))
    redact = not (bool(args.no_redact) or _env_falsy("AWS_FINOPS_REDACT"))
    regions = list(args.regions) if args.regions else None

    collector = AWSFinOpsCollector(mock=use_mock, redact=redact, regions=regions)
    server = MCPServer(collector)

    if args.transport == "stdio":
        try:
            server.serve_stdio()
        except (BrokenPipeError, KeyboardInterrupt):
            return 0
        return 0

    try:
        server.serve_http(
            host=args.host,
            port=args.port,
            allow_remote=args.allow_remote_bind,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"Error starting HTTP server: {exc}", file=sys.stderr)
        return 1
    return 0


__all__: list[str] = [
    "LOOPBACK_HOSTS",
    "MAX_HTTP_BODY_BYTES",
    "MCPServer",
    "PROTOCOL_VERSION",
    "SERVER_NAME",
    "SERVER_VERSION",
    "build_parser",
    "is_loopback_host",
    "list_tool_definitions",
    "main",
]

if __name__ == "__main__":
    raise SystemExit(main())
