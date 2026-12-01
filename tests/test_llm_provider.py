"""Tests for LLM providers, SSRF endpoint validation, redirect blocking, and BedrockService."""

from __future__ import annotations

import io
import json
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from aws_finops import llm_provider as llm_mod
from aws_finops.llm_provider import (
    BedrockProvider,
    MockLLMProvider,
    OllamaProvider,
    OpenAICompatibleProvider,
    SSRFViolationError,
    _NoRedirectHandler,
    validate_endpoint_url,
)
from aws_services import AWSResourceCollector
from bedrock_utils import BedrockService


@pytest.fixture(autouse=True)
def _clean_llm_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "LLM_PROVIDER",
        "LLM_ALLOWED_HOSTS",
        "OPENAI_ALLOW_PRIVATE_ENDPOINTS",
        "OLLAMA_BASE_URL",
        "OPENAI_BASE_URL",
        "OPENAI_API_KEY",
        "AWS_FINOPS_MOCK",
    ):
        monkeypatch.delenv(var, raising=False)


def _make_resolver(mapping: dict[str, list[str]]) -> Any:
    """Create a deterministic zero-network DNS resolver callback."""

    def _resolve(hostname: str, port: int = 80) -> list[str]:
        del port
        if hostname in mapping:
            return mapping[hostname]
        raise OSError(f"Unmapped test hostname: {hostname}")

    return _resolve


class _FakeHTTPResponse:
    def __init__(self, body_dict: dict[str, Any]) -> None:
        self._payload = json.dumps(body_dict).encode("utf-8")

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


# --- validate_endpoint_url SSRF guard tests ---


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://127.0.0.1/model",
        "gopher://127.0.0.1:11434/_GET",
    ],
)
def test_ssrf_blocks_non_http_schemes(bad_url: str) -> None:
    with pytest.raises(SSRFViolationError, match="scheme"):
        validate_endpoint_url(bad_url, local_only=True, resolver=_make_resolver({}))


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://user:pass@127.0.0.1:11434",
        "http://user@127.0.0.1:11434",
        "http://127.0.0.1:11434/#fragment",
        "http://127.0.0.1:11434/#",
    ],
)
def test_ssrf_blocks_embedded_credentials_and_fragments(bad_url: str) -> None:
    with pytest.raises(SSRFViolationError):
        validate_endpoint_url(bad_url, local_only=True, resolver=_make_resolver({}))


@pytest.mark.parametrize(
    "metadata_url",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://169.254.170.2/v2/credentials",
        "http://[fd00:ec2::254]/",
        "http://metadata.google.internal/",
        "http://0.0.0.0:11434",
        "http://[::ffff:169.254.169.254]/latest/meta-data/",
    ],
)
def test_ssrf_blocks_cloud_metadata_and_unspecified_endpoints(metadata_url: str) -> None:
    resolver = _make_resolver({"metadata.google.internal": ["169.254.169.254"]})
    with pytest.raises(SSRFViolationError):
        validate_endpoint_url(metadata_url, local_only=True, resolver=resolver)
    with pytest.raises(SSRFViolationError):
        validate_endpoint_url(
            metadata_url, local_only=False, allow_private=True, resolver=resolver
        )


def test_ssrf_blocks_dns_rebinding_to_metadata_or_public_ip() -> None:
    rebind_metadata = _make_resolver({"rebind.local": ["169.254.169.254"]})
    with pytest.raises(SSRFViolationError, match="metadata|Link-local"):
        validate_endpoint_url("http://rebind.local:11434", local_only=True, resolver=rebind_metadata)
    with pytest.raises(SSRFViolationError, match="metadata|Link-local"):
        validate_endpoint_url(
            "http://rebind.local:8000/v1",
            local_only=False,
            allow_private=True,
            resolver=rebind_metadata,
        )

    rebind_public = _make_resolver({"public.attacker.example": ["93.184.216.34"]})
    with pytest.raises(SSRFViolationError, match="Non-loopback"):
        validate_endpoint_url(
            "http://public.attacker.example:11434",
            local_only=True,
            resolver=rebind_public,
        )


def test_ssrf_allows_loopback_ipv4_and_ipv6_when_local_only() -> None:
    resolver = _make_resolver({})
    assert (
        validate_endpoint_url("http://127.0.0.1:11434", local_only=True, resolver=resolver)
        == "http://127.0.0.1:11434"
    )
    assert (
        validate_endpoint_url("http://[::1]:11434", local_only=True, resolver=resolver)
        == "http://[::1]:11434"
    )


def test_ssrf_docker_service_ollama_allowlist_and_metadata_still_blocked() -> None:
    docker_resolver = _make_resolver({"ollama": ["172.18.0.2"]})

    # Blocked without allowlist
    with pytest.raises(SSRFViolationError, match="Non-loopback"):
        validate_endpoint_url(
            "http://ollama:11434",
            local_only=True,
            allowed_hosts=set(),
            resolver=docker_resolver,
        )

    # Allowed when explicitly allowlisted
    validated = validate_endpoint_url(
        "http://ollama:11434",
        local_only=True,
        allowed_hosts={"ollama"},
        resolver=docker_resolver,
    )
    assert validated == "http://ollama:11434"

    # Still blocked if allowlisted host resolves to cloud metadata IP!
    poisoned_resolver = _make_resolver({"ollama": ["169.254.169.254"]})
    with pytest.raises(SSRFViolationError, match="metadata|Link-local"):
        validate_endpoint_url(
            "http://ollama:11434",
            local_only=True,
            allowed_hosts={"ollama"},
            resolver=poisoned_resolver,
        )


def test_ssrf_openai_mode_loopback_public_and_private_ip_policy() -> None:
    resolver = _make_resolver(
        {
            "api.example.com": ["93.184.216.34"],
            "internal.corp": ["192.168.10.20"],
        }
    )

    assert (
        validate_endpoint_url("http://127.0.0.1:8000/v1", local_only=False, resolver=resolver)
        == "http://127.0.0.1:8000/v1"
    )
    assert (
        validate_endpoint_url("https://api.example.com/v1", local_only=False, resolver=resolver)
        == "https://api.example.com/v1"
    )

    # Private RFC1918 blocked by default
    with pytest.raises(SSRFViolationError, match="Private"):
        validate_endpoint_url("http://10.0.0.5:8000/v1", local_only=False, resolver=resolver)
    with pytest.raises(SSRFViolationError, match="Private"):
        validate_endpoint_url("http://internal.corp:8000/v1", local_only=False, resolver=resolver)

    # Private RFC1918 allowed when allow_private=True
    assert (
        validate_endpoint_url(
            "http://internal.corp:8000/v1",
            local_only=False,
            allow_private=True,
            resolver=resolver,
        )
        == "http://internal.corp:8000/v1"
    )


# --- _NoRedirectHandler tests ---


def test_no_redirect_handler_blocks_302_direct_and_over_loopback() -> None:
    handler = _NoRedirectHandler()
    req = urllib.request.Request("http://127.0.0.1:11434/api/chat")
    with pytest.raises(SSRFViolationError, match="redirects are blocked"):
        handler.redirect_request(
            req,
            fp=None,
            code=302,
            msg="Found",
            headers={},
            newurl="http://169.254.169.254/latest/meta-data/",
        )

    # Verify real urllib opener triggers _NoRedirectHandler on HTTP 302
    class _RedirectHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return None

        def do_POST(self) -> None:
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
            self.send_header("Content-Length", "0")
            self.end_headers()

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _RedirectHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        provider = OllamaProvider(base_url=f"http://127.0.0.1:{port}", model_id="llama3.2")
        with pytest.raises(SSRFViolationError, match="redirects are blocked"):
            provider.generate("hello")
    finally:
        httpd.shutdown()
        thread.join(timeout=5.0)
        httpd.server_close()


# --- Provider & BedrockService tests ---


def test_mock_llm_provider_deterministic_responses() -> None:
    provider = MockLLMProvider()
    assert provider.provider_name == "mock"

    filter_out = provider.generate(
        'Convert query to JSON with "service_type", "region", "status", "gpu_only"\n'
        "Query: 서울 리전 실행 중인 GPU EC2 인스턴스"
    )
    parsed = json.loads(filter_out)
    assert parsed == {
        "service_type": "EC2",
        "region": "ap-northeast-2",
        "status": "running",
        "gpu_only": True,
    }


def test_ollama_provider_with_mocked_opener(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[tuple[urllib.request.Request, float]] = []

    class _FakeOpener:
        def open(self, req: urllib.request.Request, timeout: float = 30.0) -> _FakeHTTPResponse:
            captured.append((req, timeout))
            return _FakeHTTPResponse({"message": {"role": "assistant", "content": "ollama-ok"}})

    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: _FakeOpener())

    provider = OllamaProvider(
        base_url="http://127.0.0.1:11434",
        model_id="llama3.2",
        resolver=_make_resolver({}),
    )
    reply = provider.generate("Summarize idle GPUs", system_prompt="Be concise")
    assert reply == "ollama-ok"
    assert len(captured) == 1
    req, _ = captured[0]
    assert req.full_url == "http://127.0.0.1:11434/api/chat"
    sent_body = json.loads(req.data.decode("utf-8"))
    assert sent_body["model"] == "llama3.2"
    assert sent_body["stream"] is False
    assert sent_body["messages"][0]["role"] == "system"
    assert sent_body["messages"][1]["content"] == "Summarize idle GPUs"


def test_openai_compatible_provider_with_mocked_opener(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[urllib.request.Request] = []

    class _FakeOpener:
        def open(self, req: urllib.request.Request, timeout: float = 30.0) -> _FakeHTTPResponse:
            del timeout
            captured.append(req)
            return _FakeHTTPResponse(
                {"choices": [{"message": {"role": "assistant", "content": "openai-ok"}}]}
            )

    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: _FakeOpener())

    provider = OpenAICompatibleProvider(
        base_url="https://api.example.com/v1",
        api_key="test-token-value",
        model_id="gpt-4o-mini",
        resolver=_make_resolver({"api.example.com": ["93.184.216.34"]}),
    )
    reply = provider.generate("Analyze spend", system_prompt="FinOps expert")
    assert reply == "openai-ok"
    assert len(captured) == 1
    req = captured[0]
    assert req.full_url == "https://api.example.com/v1/chat/completions"
    assert req.get_header("Authorization") == "Bearer test-token-value"
    sent_body = json.loads(req.data.decode("utf-8"))
    assert sent_body["model"] == "gpt-4o-mini"


def test_bedrock_provider_lazy_init_does_not_call_boto3(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden_client(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("create_readonly_client/boto3 must not be called in __init__")

    monkeypatch.setattr(llm_mod, "create_readonly_client", _forbidden_client)
    monkeypatch.setitem(sys.modules, "boto3", None)

    provider = BedrockProvider(model_id="anthropic.claude-3-5-sonnet-20241022-v2:0")
    assert provider.provider_name == "bedrock"
    assert provider._client is None

    service = BedrockService(provider="bedrock")
    assert service.provider_name == "bedrock"
    assert isinstance(service.provider, BedrockProvider)
    assert service.provider._client is None

    # Now verify converse primary path and invoke_model fallback using injected clients
    class _ConverseClient:
        def converse(self, **kwargs: Any) -> dict[str, Any]:
            assert kwargs["modelId"] == provider.model_id
            return {"output": {"message": {"content": [{"text": "bedrock-converse-ok"}]}}}

    converse_provider = BedrockProvider(
        model_id=provider.model_id,
        client=_ConverseClient(),
    )
    assert converse_provider.generate("Hello") == "bedrock-converse-ok"

    class _InvokeOnlyClient:
        def invoke_model(self, **kwargs: Any) -> dict[str, Any]:
            assert kwargs["modelId"] == provider.model_id
            return {
                "body": io.BytesIO(
                    json.dumps({"content": [{"text": "bedrock-invoke-ok"}]}).encode("utf-8")
                )
            }

    invoke_provider = BedrockProvider(
        model_id=provider.model_id,
        client=_InvokeOnlyClient(),
    )
    assert invoke_provider.generate("Hello") == "bedrock-invoke-ok"


def test_bedrock_service_mock_end_to_end() -> None:
    service = BedrockService(provider="mock")
    assert service.provider_name == "mock"

    # 1. process_natural_language_query
    filters = service.process_natural_language_query("Show stopped EC2 instances in us-east-1")
    assert filters == {
        "service_type": "EC2",
        "region": "us-east-1",
        "status": "stopped",
        "gpu_only": False,
    }

    gpu_filters = service.process_natural_language_query("도쿄 리전의 실행 중인 p4d GPU 서버")
    assert gpu_filters["service_type"] == "EC2"
    assert gpu_filters["region"] == "ap-northeast-1"
    assert gpu_filters["status"] == "running"
    assert gpu_filters["gpu_only"] is True

    # 2. generate_cost_insights
    collector = AWSResourceCollector(mock=True)
    cost_data = collector.get_cost_analysis(days=30)
    assert cost_data is not None
    insights = service.generate_cost_insights(cost_data)
    assert "### 주요 비용 발생 요인" in insights
    assert "### 이상 패턴 분석" in insights
    assert "### 최적화 기회" in insights
    assert "### 비용 추세" in insights
    assert "Amazon Bedrock" in insights

    # 3. enhance_recommendations
    recs_df = collector.get_optimization_recommendations()
    first_rec = recs_df.iloc[0].to_dict()
    enhanced = service.enhance_recommendations(first_rec)
    assert first_rec["resource_id"] in enhanced
    assert "Recommended action" in enhanced

    # 4. chat_with_aws_expert (with and without context)
    chat_with_ctx = service.chat_with_aws_expert(
        "Which GPU instances are idle?",
        context={"resources": collector.collect_ec2_data(), "cost_data": cost_data},
    )
    assert "Resources in context" in chat_with_ctx
    assert "GPU resources" in chat_with_ctx

    chat_no_ctx = service.chat_with_aws_expert("How should I reduce Bedrock costs?")
    assert "How should I reduce Bedrock costs?" in chat_no_ctx
