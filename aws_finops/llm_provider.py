"""Multi-provider LLM abstraction with strict SSRF protection and offline mock mode.

Zero third-party imports at module import time: ``boto3`` is imported lazily
only inside :class:`BedrockProvider` via
:func:`aws_finops.readonly.create_readonly_client`.
"""

from __future__ import annotations

import inspect
import ipaddress
import json
import logging
import math
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from typing import Any

from .readonly import create_readonly_client

logger = logging.getLogger(__name__)

_OFFLINE_MOCK_NOTE = (
    "*(Offline deterministic mock analyzer — no external LLM called. "
    "All figures are derived strictly from the supplied input data.)*"
)

_BLOCKED_METADATA_HOSTS: frozenset[str] = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
        "instance-data.ec2.internal",
        "169.254.169.254",
        "169.254.170.2",
        "fd00:ec2::254",
        "0.0.0.0",
        "::",
    }
)

_BLOCKED_METADATA_IPS: frozenset[ipaddress.IPv4Address | ipaddress.IPv6Address] = frozenset(
    {
        ipaddress.ip_address("169.254.169.254"),
        ipaddress.ip_address("169.254.170.2"),
        ipaddress.ip_address("fd00:ec2::254"),
        ipaddress.ip_address("100.100.100.200"),
    }
)

_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")

_AWS_REGION_RE = re.compile(
    r"(?<![a-z0-9])("
    r"(?:us|eu|ap|sa|ca|me|af|il)"
    r"-(?:north|south|east|west|central|northeast|northwest|southeast|southwest)"
    r"-\d)(?![a-z0-9])",
    re.IGNORECASE,
)

_GPU_QUERY_RE = re.compile(
    r"(?:유휴\s*gpu|가속기|\bgpu\b|\baccelerator\b|\bnvidia\b|\bcuda\b|"
    r"(?<![a-z0-9])(?:p2|p3|p4d|p4de|p4|p5|g3|g4dn|g4|g5g|g5|g6|inf1|inf2|trn1|trn2|dl1)"
    r"(?:\.[a-z0-9]+)?(?![a-z0-9]))",
    re.IGNORECASE,
)

_REGION_ALIASES: tuple[tuple[str, str], ...] = (
    ("서울", "ap-northeast-2"),
    ("seoul", "ap-northeast-2"),
    ("도쿄", "ap-northeast-1"),
    ("tokyo", "ap-northeast-1"),
    ("버지니아", "us-east-1"),
    ("virginia", "us-east-1"),
    ("오레곤", "us-west-2"),
    ("오리건", "us-west-2"),
    ("oregon", "us-west-2"),
    ("싱가포르", "ap-southeast-1"),
    ("singapore", "ap-southeast-1"),
    ("프랑크푸르트", "eu-central-1"),
    ("frankfurt", "eu-central-1"),
    ("아일랜드", "eu-west-1"),
    ("ireland", "eu-west-1"),
)

_SERVICE_CANONICAL: dict[str, str] = {
    "ec2": "EC2",
    "rds": "RDS",
    "lambda": "Lambda",
    "s3": "S3",
}


class SSRFViolationError(ValueError):
    """Raised when an LLM endpoint URL violates SSRF safety rules."""


class LLMProviderError(RuntimeError):
    """Raised when an LLM backend invocation fails."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject all HTTP redirects to prevent redirect-based SSRF bypasses."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        raise SSRFViolationError("HTTP redirects are blocked on LLM endpoints")


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _parse_allowed_hosts(allowed_hosts: Iterable[str] | None) -> set[str]:
    if allowed_hosts is None:
        raw = os.getenv("LLM_ALLOWED_HOSTS", "")
        entries: Iterable[str] = raw.split(",") if raw else ()
    elif isinstance(allowed_hosts, str):
        entries = allowed_hosts.split(",")
    else:
        entries = allowed_hosts
    return {entry.strip().lower().rstrip(".") for entry in entries if entry and entry.strip()}


def _unwrap_ip(
    raw_ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(raw_ip, ipaddress.IPv6Address) and raw_ip.ipv4_mapped is not None:
        return raw_ip.ipv4_mapped
    return raw_ip


def _parse_ip_literal(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    cleaned = value.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0]
    try:
        return ipaddress.ip_address(cleaned)
    except ValueError:
        return None


def _invoke_resolver(
    resolver: Callable[..., Any],
    hostname: str,
    port: int,
) -> Any:
    try:
        sig = inspect.signature(resolver)
    except (TypeError, ValueError):
        return resolver(hostname, port, type=socket.SOCK_STREAM)

    params = list(sig.parameters.values())
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params)
    has_type_kw = any(
        p.name == "type"
        and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        for p in params
    )
    if has_var_kw or has_type_kw:
        return resolver(hostname, port, type=socket.SOCK_STREAM)

    positional_params = [
        p
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_var_pos = any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params)
    if has_var_pos or len(positional_params) >= 2:
        return resolver(hostname, port)
    if len(positional_params) == 1:
        return resolver(hostname)
    return resolver()


def _resolve_host_ips(
    hostname: str,
    port: int,
    resolver: Callable[..., Any] | None,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    literal_ip = _parse_ip_literal(hostname)
    if literal_ip is not None:
        return [literal_ip]

    try:
        raw_records = (
            socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
            if resolver is None
            else _invoke_resolver(resolver, hostname, port)
        )
    except (socket.gaierror, OSError) as exc:
        raise SSRFViolationError(f"Could not resolve endpoint host: {hostname}") from exc

    if isinstance(raw_records, (str, ipaddress.IPv4Address, ipaddress.IPv6Address)):
        raw_records = [raw_records]

    resolved: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    try:
        iterable = list(raw_records)
    except TypeError as exc:
        raise SSRFViolationError(f"Could not resolve endpoint host: {hostname}") from exc

    for record in iterable:
        candidate: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
        if isinstance(record, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
            candidate = record
        elif isinstance(record, str):
            candidate = _parse_ip_literal(record)
        elif (
            isinstance(record, (tuple, list))
            and len(record) >= 5
            and isinstance(record[4], (tuple, list))
            and len(record[4]) >= 1
            and isinstance(record[4][0], str)
        ):
            candidate = _parse_ip_literal(record[4][0])

        if candidate is None:
            raise SSRFViolationError(f"Invalid DNS resolution record for host: {hostname}")
        resolved.append(candidate)

    if not resolved:
        raise SSRFViolationError(f"Could not resolve endpoint host: {hostname}")
    return resolved


def validate_endpoint_url(
    url: str,
    *,
    local_only: bool = False,
    allowed_hosts: set[str] | None = None,
    allow_private: bool = False,
    resolver: Callable[..., Any] | None = None,
) -> str:
    """Validate an LLM HTTP(S) endpoint URL against SSRF vectors.

    Parameters
    ----------
    url:
        Target endpoint URL.
    local_only:
        When ``True`` (used by :class:`OllamaProvider`), only loopback IPs are
        permitted unless the hostname is explicitly allowlisted via
        ``allowed_hosts`` or ``LLM_ALLOWED_HOSTS`` (in which case private IPs
        are also permitted, while link-local/metadata IPs remain blocked).
    allowed_hosts:
        Explicit set of allowlisted hostnames. When ``None``, merges entries
        from the comma-separated ``LLM_ALLOWED_HOSTS`` environment variable.
    allow_private:
        When ``True`` (or when ``OPENAI_ALLOW_PRIVATE_ENDPOINTS=1`` and
        ``local_only=False``), allows non-loopback RFC1918/private IPs while
        still blocking link-local, metadata, multicast, and unspecified IPs.
    resolver:
        Optional custom DNS resolver for deterministic testing.
    """
    if not isinstance(url, str) or not url.strip():
        raise SSRFViolationError("Endpoint URL must be a non-empty string")

    cleaned = url.strip()
    if any(ch.isspace() or ord(ch) < 0x20 for ch in cleaned):
        raise SSRFViolationError("Endpoint URL contains whitespace or control characters")

    parsed = urllib.parse.urlparse(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise SSRFViolationError(f"Unsupported URL scheme: {parsed.scheme!r}")

    if parsed.username is not None or parsed.password is not None:
        raise SSRFViolationError("Credentials in endpoint URL are not allowed")

    if parsed.fragment or "#" in cleaned:
        raise SSRFViolationError("URL fragments are not allowed on LLM endpoints")

    try:
        parsed_port = parsed.port
    except ValueError as exc:
        raise SSRFViolationError(f"Invalid port in endpoint URL: {url!r}") from exc

    if parsed_port is not None and not (1 <= parsed_port <= 65535):
        raise SSRFViolationError(f"Port out of range in endpoint URL: {parsed_port}")

    if not parsed.hostname:
        raise SSRFViolationError("Endpoint URL must include a hostname")

    hostname = parsed.hostname.lower().rstrip(".")
    if not hostname:
        raise SSRFViolationError("Endpoint URL must include a non-empty hostname")

    if hostname in _BLOCKED_METADATA_HOSTS or hostname.endswith(".metadata.google.internal"):
        raise SSRFViolationError(f"Blocked cloud metadata hostname: {hostname}")

    effective_allowed_hosts = _parse_allowed_hosts(allowed_hosts)
    is_allowlisted = hostname in effective_allowed_hosts
    effective_allow_private = bool(allow_private) or (
        not local_only and _env_flag("OPENAI_ALLOW_PRIVATE_ENDPOINTS")
    )

    port = parsed_port or (443 if scheme == "https" else 80)
    resolved_ips = _resolve_host_ips(hostname, port, resolver)

    for raw_ip in resolved_ips:
        ip = _unwrap_ip(raw_ip)

        if ip.is_link_local or ip in _BLOCKED_METADATA_IPS:
            raise SSRFViolationError(
                f"Link-local or cloud metadata IP address is blocked: {ip}"
            )
        if ip.is_multicast:
            raise SSRFViolationError(f"Multicast IP address is blocked: {ip}")
        if ip.is_unspecified:
            raise SSRFViolationError(f"Unspecified IP address is blocked: {ip}")

        is_cgnat = isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NETWORK

        if local_only:
            if is_allowlisted:
                if not (ip.is_loopback or (ip.is_private and not ip.is_reserved) or is_cgnat):
                    raise SSRFViolationError(
                        f"Allowlisted local-only host '{hostname}' resolved to "
                        f"disallowed IP address: {ip}"
                    )
            elif not ip.is_loopback:
                raise SSRFViolationError(
                    f"Non-loopback IP address {ip} is blocked for local-only host '{hostname}'"
                )
        else:
            if ip.is_loopback:
                continue
            if ip.is_private or ip.is_reserved or is_cgnat:
                if not (effective_allow_private or is_allowlisted):
                    raise SSRFViolationError(
                        f"Private or reserved IP address {ip} is blocked for host '{hostname}'"
                    )

    host_part = f"[{hostname}]" if ":" in hostname else hostname
    netloc = f"{host_part}:{parsed_port}" if parsed_port is not None else host_part
    return urllib.parse.urlunparse((scheme, netloc, parsed.path, parsed.params, parsed.query, ""))


def parse_query_filters(query: str) -> dict[str, Any]:
    """Deterministically parse Korean/English resource queries into filter parameters."""
    text = (query or "").strip()
    lowered = text.lower()

    gpu_only = bool(_GPU_QUERY_RE.search(text))

    service_type: str | None = None
    if re.search(r"(?<![a-z0-9])rds(?![a-z0-9])", lowered) or any(
        kw in lowered for kw in ("postgres", "mysql", "aurora", "데이터베이스", "database")
    ):
        service_type = "RDS"
    elif re.search(r"(?<![a-z0-9])lambda(?![a-z0-9])", lowered) or any(
        kw in lowered for kw in ("람다", "serverless", "서버리스", "함수")
    ):
        service_type = "Lambda"
    elif re.search(r"(?<![a-z0-9])s3(?![a-z0-9])", lowered) or any(
        kw in lowered for kw in ("버킷", "bucket")
    ):
        service_type = "S3"
    elif (
        re.search(r"(?<![a-z0-9])ec2(?![a-z0-9])", lowered)
        or gpu_only
        or any(kw in lowered for kw in ("인스턴스", "instance", "서버"))
    ):
        service_type = "EC2"
    elif re.search(r"(?<![a-z0-9])db(?![a-z0-9])", lowered):
        service_type = "RDS"

    region: str | None = None
    region_match = _AWS_REGION_RE.search(text)
    if region_match:
        region = region_match.group(1).lower()
    else:
        for alias, canonical_region in _REGION_ALIASES:
            if alias in lowered:
                region = canonical_region
                break

    status: str | None = None
    if re.search(r"(?<![a-z])stopped(?![a-z])", lowered) or any(
        kw in lowered for kw in ("중지", "정지", "꺼진", "멈춘")
    ):
        status = "stopped"
    elif re.search(r"(?<![a-z])running(?![a-z])", lowered) or any(
        kw in lowered for kw in ("실행 중", "실행중", "가동 중", "가동중", "켜진")
    ):
        status = "running"
    elif re.search(r"(?<![a-z])available(?![a-z])", lowered) or any(
        kw in lowered for kw in ("사용 가능", "가용")
    ):
        status = "available"
    elif re.search(r"(?<![a-z])active(?![a-z])", lowered) or "활성" in lowered:
        status = "active"

    return {
        "service_type": service_type,
        "region": region,
        "status": status,
        "gpu_only": gpu_only,
    }


def _to_serializable(value: Any) -> Any:
    """Convert nested structures (including duck-typed pandas DataFrames/Series) to JSON-safe data."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if hasattr(value, "to_dict") and callable(value.to_dict):
        if hasattr(value, "columns"):
            return _to_serializable(value.to_dict(orient="records"))
        return _to_serializable(value.to_dict())
    if hasattr(value, "item") and callable(value.item):
        try:
            return _to_serializable(value.item())
        except Exception:
            pass
    if isinstance(value, dict):
        return {str(k): _to_serializable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_to_serializable(item) for item in value]
    return str(value)


def _extract_embedded_json(text: str) -> Any:
    """Extract the largest valid JSON object or array embedded inside ``text``."""
    decoder = json.JSONDecoder()
    candidates: list[tuple[int, Any]] = []
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch in "{[":
            try:
                obj, end = decoder.raw_decode(text, idx)
                if isinstance(obj, (dict, list)):
                    candidates.append((end - idx, obj))
                idx = end
                continue
            except json.JSONDecodeError:
                pass
        idx += 1

    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return candidates[0][1]


def _coerce_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(num) or math.isinf(num):
        return None
    return num


def _extract_cost_entry(row: dict[str, Any], label_keys: tuple[str, ...]) -> tuple[str, float] | None:
    label: str | None = None
    for key in label_keys:
        val = row.get(key)
        if val is not None and str(val).strip():
            label = str(val).strip()
            break
    cost: float | None = None
    for cost_key in ("cost", "cost_usd", "amount", "unblended_cost"):
        cost = _coerce_float(row.get(cost_key))
        if cost is not None:
            break
    if label is None or cost is None:
        return None
    return (label, cost)


class BaseLLMProvider(ABC):
    """Abstract base class for pluggable FinOps LLM providers."""

    provider_name: str
    model_id: str

    @abstractmethod
    def generate(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        max_tokens: int = 1000,
        temperature: float = 0.3,
    ) -> str:
        """Generate a text completion for ``prompt``."""


class MockLLMProvider(BaseLLMProvider):
    """Deterministic, zero-network offline analyzer grounded strictly in input data."""

    provider_name = "mock"

    def __init__(self, model_id: str | None = None) -> None:
        self.model_id = model_id or "deterministic-offline-analyzer"

    def generate(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        max_tokens: int = 1000,
        temperature: float = 0.3,
    ) -> str:
        del system_prompt, max_tokens, temperature

        if self._looks_like_filter_prompt(prompt):
            query_text = self._extract_labeled_line(prompt, "Query:") or prompt
            return json.dumps(parse_query_filters(query_text), ensure_ascii=False)

        payload = _extract_embedded_json(prompt)
        lowered = prompt.lower()

        if self._looks_like_cost_insights(lowered, payload):
            return self._render_cost_insights(payload if isinstance(payload, dict) else {})

        if self._looks_like_recommendation(lowered, payload):
            return self._render_recommendations(payload)

        question = self._extract_labeled_line(prompt, "Question:") or prompt.strip().splitlines()[0]
        return self._render_chat_response(question, payload)

    @staticmethod
    def _looks_like_filter_prompt(prompt: str) -> bool:
        return (
            "service_type" in prompt
            and "region" in prompt
            and ("Query:" in prompt or "filter parameter" in prompt.lower())
        )

    @staticmethod
    def _extract_labeled_line(prompt: str, label: str) -> str | None:
        for line in prompt.splitlines():
            stripped = line.strip()
            if stripped.startswith(label):
                value = stripped[len(label) :].strip()
                if value:
                    return value
        return None

    @staticmethod
    def _looks_like_cost_insights(lowered_prompt: str, payload: Any) -> bool:
        if isinstance(payload, dict) and any(
            key in payload for key in ("service_costs", "region_costs", "by_service", "by_region")
        ):
            if "question:" not in lowered_prompt:
                return True
        return "주요 비용 발생 요인" in lowered_prompt or "cost insights" in lowered_prompt

    @staticmethod
    def _looks_like_recommendation(lowered_prompt: str, payload: Any) -> bool:
        if "question:" in lowered_prompt:
            return False
        if "최적화 전략" in lowered_prompt or "optimization strategy" in lowered_prompt:
            return True
        if isinstance(payload, dict) and any(
            key in payload
            for key in (
                "recommendation_type",
                "potential_savings",
                "estimated_monthly_savings_usd",
                "recommended_action",
            )
        ):
            return True
        if isinstance(payload, list) and payload and isinstance(payload[0], dict):
            return any(
                key in payload[0]
                for key in (
                    "recommendation_type",
                    "potential_savings",
                    "estimated_monthly_savings_usd",
                    "recommended_action",
                )
            )
        return False

    def _render_cost_insights(self, cost_data: dict[str, Any]) -> str:
        service_rows = cost_data.get("service_costs") or cost_data.get("by_service") or []
        region_rows = cost_data.get("region_costs") or cost_data.get("by_region") or []
        daily_rows = cost_data.get("daily_costs") or []

        services: list[tuple[str, float]] = []
        if isinstance(service_rows, list):
            for row in service_rows:
                if isinstance(row, dict):
                    entry = _extract_cost_entry(row, ("SERVICE", "service", "name"))
                    if entry is not None:
                        services.append(entry)
        services.sort(key=lambda item: (-item[1], item[0]))

        regions: list[tuple[str, float]] = []
        if isinstance(region_rows, list):
            for row in region_rows:
                if isinstance(row, dict):
                    entry = _extract_cost_entry(row, ("REGION", "region", "name"))
                    if entry is not None:
                        regions.append(entry)
        regions.sort(key=lambda item: (-item[1], item[0]))

        total_cost = sum(cost for _, cost in services)
        if total_cost == 0.0 and regions:
            total_cost = sum(cost for _, cost in regions)

        # Daily totals and statistical spikes computed strictly from daily_rows.
        daily_by_date: dict[str, float] = {}
        daily_by_service: dict[str, list[tuple[str, float]]] = {}
        if isinstance(daily_rows, list):
            for row in daily_rows:
                if not isinstance(row, dict):
                    continue
                date_str = str(row.get("date") or "").strip()
                cost = _coerce_float(
                    row.get("cost") if row.get("cost") is not None else row.get("cost_usd")
                )
                svc = str(row.get("SERVICE") or row.get("service") or "Total").strip()
                if date_str and cost is not None:
                    daily_by_date[date_str] = daily_by_date.get(date_str, 0.0) + cost
                    daily_by_service.setdefault(svc, []).append((date_str, cost))

        anomalies: list[str] = []
        for svc, points in sorted(daily_by_service.items()):
            if len(points) < 4:
                continue
            values = [val for _, val in points]
            mean = sum(values) / len(values)
            variance = sum((val - mean) ** 2 for val in values) / len(values)
            stdev = math.sqrt(variance)
            if stdev <= 0.0:
                continue
            for date_str, val in sorted(points):
                z_score = (val - mean) / stdev
                if z_score >= 2.0:
                    anomalies.append(
                        f"**{svc}** on `{date_str}` reached **${val:,.2f}** "
                        f"(mean ${mean:,.2f}, z={z_score:.2f})"
                    )

        lines: list[str] = ["### 주요 비용 발생 요인"]
        if services:
            lines.append(
                f"- Total observed cost across {len(services)} service(s): **${total_cost:,.2f}**."
            )
            for svc, cost in services[:5]:
                share = (cost / total_cost * 100.0) if total_cost > 0 else 0.0
                lines.append(f"- **{svc}**: **${cost:,.2f}** ({share:.1f}% of input total)")
        else:
            lines.append("- No service-level cost records were provided in the input.")

        if regions:
            top_regions = ", ".join(f"{reg} (${cost:,.2f})" for reg, cost in regions[:3])
            lines.append(f"- Top region(s) by observed spend: {top_regions}.")

        lines.append("")
        lines.append("### 이상 패턴 분석")
        if anomalies:
            for item in anomalies[:5]:
                lines.append(f"- {item}")
        elif daily_by_date:
            lines.append(
                f"- Across {len(daily_by_date)} observed day(s), no service exceeded a "
                "z-score of 2.0 relative to its input baseline."
            )
        else:
            lines.append("- No daily cost series was provided to evaluate spend anomalies.")

        lines.append("")
        lines.append("### 최적화 기회")
        if services:
            top_svc, top_val = services[0]
            lines.append(
                f"- Prioritize rightsizing and utilization audits on **{top_svc}** "
                f"(${top_val:,.2f} observed), focusing on idle compute/GPU hours and "
                "Commitment/Savings Plans coverage."
            )
            if len(services) > 1:
                second_svc, second_val = services[1]
                lines.append(
                    f"- Review secondary cost driver **{second_svc}** (${second_val:,.2f} observed) "
                    "for model tiering, storage lifecycle policies, or idle capacity."
                )
        else:
            lines.append(
                "- Supply service, region, or daily cost records to identify concrete cost drivers."
            )

        lines.append("")
        lines.append("### 비용 추세")
        if len(daily_by_date) >= 2:
            ordered_days = sorted(daily_by_date.items())
            midpoint = max(1, len(ordered_days) // 2)
            first_avg = sum(val for _, val in ordered_days[:midpoint]) / midpoint
            second_slice = ordered_days[midpoint:]
            second_avg = sum(val for _, val in second_slice) / len(second_slice)
            delta = second_avg - first_avg
            direction = (
                "increasing" if delta > 0.01 else ("decreasing" if delta < -0.01 else "stable")
            )
            lines.append(
                f"- Observed daily average moved from **${first_avg:,.2f}/day** "
                f"to **${second_avg:,.2f}/day** ({direction}, delta {delta:+,.2f}/day) "
                f"across {len(ordered_days)} day(s)."
            )
        elif len(daily_by_date) == 1:
            only_date, only_val = next(iter(daily_by_date.items()))
            lines.append(
                f"- Single daily observation on `{only_date}`: **${only_val:,.2f}** "
                "(multiple days required for trend direction)."
            )
        else:
            lines.append("- Insufficient daily cost data in input to compute a trend.")

        lines.append("")
        lines.append(_OFFLINE_MOCK_NOTE)
        return "\n".join(lines)

    def _render_recommendations(self, payload: Any) -> str:
        items: list[dict[str, Any]] = []
        if isinstance(payload, dict):
            nested = payload.get("items") or payload.get("recommendations")
            if isinstance(nested, list):
                items = [item for item in nested if isinstance(item, dict)]
            else:
                items = [payload]
        elif isinstance(payload, list):
            items = [item for item in payload if isinstance(item, dict)]

        if not items:
            return (
                "No resource recommendation records were provided in the input; "
                "supply at least one resource record to generate an optimization plan.\n\n"
                f"{_OFFLINE_MOCK_NOTE}"
            )

        sections: list[str] = []
        for item in items[:10]:
            resource_id = str(item.get("resource_id") or "unspecified-resource")
            service_type = str(item.get("service_type") or "AWS")
            region = str(item.get("region") or "").strip()
            rec_type = str(
                item.get("recommendation_type") or item.get("category") or "optimization"
            )
            reason = str(item.get("reason") or "Utilization or configuration review flagged.")
            action = str(
                item.get("action")
                or item.get("recommended_action")
                or "Review resource utilization and rightsize or schedule during idle windows."
            )
            savings = _coerce_float(
                item.get("potential_savings")
                if item.get("potential_savings") is not None
                else item.get("estimated_monthly_savings_usd")
            )
            current_cost = _coerce_float(
                item.get("current_monthly_cost_usd")
                if item.get("current_monthly_cost_usd") is not None
                else item.get("cost")
            )
            tags = item.get("tags")
            tag_summary = ""
            if isinstance(tags, dict) and tags:
                tag_pairs = ", ".join(f"{k}={v}" for k, v in list(tags.items())[:5])
                tag_summary = f" (tags: {tag_pairs})"

            loc_part = f" in `{region}`" if region else ""
            cost_parts: list[str] = []
            if current_cost is not None:
                cost_parts.append(f"observed current cost is **${current_cost:,.2f}**")
            if savings is not None:
                cost_parts.append(f"input estimated savings are **${savings:,.2f}**")
            cost_sentence = (
                f" Based on the supplied record, {' and '.join(cost_parts)}."
                if cost_parts
                else " No cost or savings figure was included in the input record."
            )

            paragraph = (
                f"**{resource_id}** ({service_type}{loc_part}){tag_summary} was flagged for "
                f"**{rec_type}** because: {reason}.{cost_sentence} "
                f"Recommended action: {action}. "
                "Before applying any change outside read-only analysis, confirm workload "
                "ownership via tags, snapshot attached storage or DB state if stopping or "
                "downsizing, and verify peak CloudWatch utilization over at least 7–14 days."
            )
            sections.append(paragraph)

        sections.append(_OFFLINE_MOCK_NOTE)
        return "\n\n".join(sections)

    def _render_chat_response(self, question: str, context: Any) -> str:
        lines: list[str] = [f"### AWS FinOps Summary for: {question}"]

        if isinstance(context, dict):
            resources = context.get("resources")
            cost_data = context.get("cost_data")
            models = context.get("models")

            if isinstance(resources, list):
                lines.append(self._summarize_resources_for_chat(resources))

            if isinstance(cost_data, dict):
                svc_rows = cost_data.get("service_costs") or cost_data.get("by_service") or []
                parsed_svcs: list[tuple[str, float]] = []
                if isinstance(svc_rows, list):
                    for row in svc_rows:
                        if isinstance(row, dict):
                            entry = _extract_cost_entry(row, ("SERVICE", "service", "name"))
                            if entry is not None:
                                parsed_svcs.append(entry)
                if parsed_svcs:
                    parsed_svcs.sort(key=lambda pair: (-pair[1], pair[0]))
                    total = sum(val for _, val in parsed_svcs)
                    top_desc = ", ".join(
                        f"{svc} (${val:,.2f})" for svc, val in parsed_svcs[:3]
                    )
                    lines.append(
                        f"- **Observed spend**: **${total:,.2f}** across {len(parsed_svcs)} "
                        f"service(s); largest drivers: {top_desc}."
                    )

            if isinstance(models, list) and models:
                model_total = sum(
                    _coerce_float(m.get("cost_usd")) or 0.0
                    for m in models
                    if isinstance(m, dict)
                )
                lines.append(
                    f"- **Bedrock models in context**: {len(models)} model(s), "
                    f"observed total **${model_total:,.2f}**."
                )

            if len(lines) == 1:
                keys = ", ".join(sorted(context.keys())[:8]) or "empty"
                lines.append(
                    f"- Context object received with keys: `{keys}`. No resource list or "
                    "cost breakdown arrays were detected to aggregate."
                )
        elif isinstance(context, list):
            lines.append(self._summarize_resources_for_chat(context))
        else:
            lines.append(
                "- No account resource or billing context was attached. Attach resource or "
                "cost data to receive account-grounded figures; for general FinOps hygiene, "
                "audit idle GPU/EC2 instances, review Bedrock model tiering, and verify "
                "stopped EBS/unattached volumes under read-only IAM permissions."
            )

        lines.append("")
        lines.append(_OFFLINE_MOCK_NOTE)
        return "\n".join(lines)

    @staticmethod
    def _summarize_resources_for_chat(resources: list[Any]) -> str:
        dict_rows = [row for row in resources if isinstance(row, dict)]
        if not dict_rows:
            return "- **Resources in context**: 0 records."

        by_service: dict[str, int] = {}
        gpu_ids: list[str] = []
        costed: list[tuple[str, float]] = []
        for row in dict_rows:
            svc = str(row.get("service_type") or "Unknown")
            by_service[svc] = by_service.get(svc, 0) + 1
            details = row.get("details") if isinstance(row.get("details"), dict) else {}
            if row.get("is_gpu") or details.get("is_gpu"):
                gpu_ids.append(str(row.get("resource_id") or "unknown"))
            cost = _coerce_float(row.get("cost"))
            if cost is not None:
                costed.append((str(row.get("resource_id") or "unknown"), cost))

        svc_summary = ", ".join(f"{svc}: {cnt}" for svc, cnt in sorted(by_service.items()))
        parts = [f"- **Resources in context**: {len(dict_rows)} total ({svc_summary})."]
        if gpu_ids:
            parts.append(
                f"- **GPU resources**: {len(gpu_ids)} ({', '.join(gpu_ids[:5])})."
            )
        if costed:
            costed.sort(key=lambda pair: (-pair[1], pair[0]))
            total_res_cost = sum(val for _, val in costed)
            top_res = ", ".join(f"{rid} (${val:,.2f})" for rid, val in costed[:3])
            parts.append(
                f"- **Resource-level observed cost**: **${total_res_cost:,.2f}** "
                f"(top: {top_res})."
            )
        return "\n".join(parts)


class OllamaProvider(BaseLLMProvider):
    """Local/allowlisted Ollama chat provider protected by strict SSRF checks."""

    provider_name = "ollama"

    def __init__(
        self,
        base_url: str | None = None,
        model_id: str | None = None,
        *,
        timeout: float = 30.0,
        allowed_hosts: set[str] | None = None,
        resolver: Callable[..., Any] | None = None,
    ) -> None:
        raw_url = base_url if base_url is not None else os.getenv(
            "OLLAMA_BASE_URL", "http://127.0.0.1:11434"
        )
        self._allowed_hosts = allowed_hosts
        self._resolver = resolver
        self.base_url = validate_endpoint_url(
            raw_url,
            local_only=True,
            allowed_hosts=self._allowed_hosts,
            resolver=self._resolver,
        )
        self.model_id = model_id or os.getenv("OLLAMA_MODEL", "llama3.2")
        self.timeout = float(timeout)

    def generate(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        max_tokens: int = 1000,
        temperature: float = 0.3,
    ) -> str:
        validated_base = validate_endpoint_url(
            self.base_url,
            local_only=True,
            allowed_hosts=self._allowed_hosts,
            resolver=self._resolver,
        )
        endpoint = f"{validated_base.rstrip('/')}/api/chat"

        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        payload = {
            "model": self.model_id,
            "messages": messages,
            "stream": False,
            "options": {
                "num_predict": int(max_tokens),
                "temperature": float(temperature),
            },
        }
        body_bytes = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=body_bytes,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        opener = urllib.request.build_opener(_NoRedirectHandler)
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
        except SSRFViolationError:
            raise
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as exc:
            raise LLMProviderError(f"Ollama request failed: {exc}") from exc

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise LLMProviderError(f"Ollama returned invalid JSON: {exc}") from exc

        message = data.get("message") if isinstance(data, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) and isinstance(data, dict):
            content = data.get("response")
        if not isinstance(content, str):
            raise LLMProviderError("Ollama response did not contain message content")
        return content


class OpenAICompatibleProvider(BaseLLMProvider):
    """OpenAI-compatible ``/chat/completions`` provider with SSRF protection."""

    provider_name = "openai"

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        model_id: str | None = None,
        *,
        timeout: float = 30.0,
        allow_private: bool = False,
        allowed_hosts: set[str] | None = None,
        resolver: Callable[..., Any] | None = None,
    ) -> None:
        raw_url = base_url if base_url is not None else os.getenv(
            "OPENAI_BASE_URL", "http://127.0.0.1:8000/v1"
        )
        self.allow_private = bool(allow_private) or _env_flag("OPENAI_ALLOW_PRIVATE_ENDPOINTS")
        self._allowed_hosts = allowed_hosts
        self._resolver = resolver
        self.base_url = validate_endpoint_url(
            raw_url,
            local_only=False,
            allowed_hosts=self._allowed_hosts,
            allow_private=self.allow_private,
            resolver=self._resolver,
        )
        self._api_key = api_key if api_key is not None else os.getenv("OPENAI_API_KEY", "")
        self.model_id = model_id or os.getenv("OPENAI_MODEL", "gpt-4o-mini")
        self.timeout = float(timeout)

    def generate(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        max_tokens: int = 1000,
        temperature: float = 0.3,
    ) -> str:
        validated_base = validate_endpoint_url(
            self.base_url,
            local_only=False,
            allowed_hosts=self._allowed_hosts,
            allow_private=self.allow_private,
            resolver=self._resolver,
        )
        endpoint = f"{validated_base.rstrip('/')}/chat/completions"

        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        payload = {
            "model": self.model_id,
            "messages": messages,
            "max_tokens": int(max_tokens),
            "temperature": float(temperature),
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        req = urllib.request.Request(
            endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        opener = urllib.request.build_opener(_NoRedirectHandler)
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
        except SSRFViolationError:
            raise
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as exc:
            raise LLMProviderError(f"OpenAI-compatible request failed: {exc}") from exc

        try:
            data = json.loads(raw)
            choices = data["choices"]
            content = choices[0]["message"]["content"]
        except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
            raise LLMProviderError(
                f"OpenAI-compatible response missing choices/content: {exc}"
            ) from exc

        if isinstance(content, list):
            parts = [
                block.get("text", "")
                for block in content
                if isinstance(block, dict) and isinstance(block.get("text"), str)
            ]
            return "".join(parts)
        if not isinstance(content, str):
            raise LLMProviderError("OpenAI-compatible response content is not a string")
        return content


class BedrockProvider(BaseLLMProvider):
    """Amazon Bedrock runtime provider using a lazy read-only boto3 client."""

    provider_name = "bedrock"

    def __init__(
        self,
        model_id: str | None = None,
        region_name: str | None = None,
        *,
        client: Any = None,
        session: Any = None,
    ) -> None:
        self.model_id = model_id or os.getenv(
            "BEDROCK_MODEL_ID", "us.anthropic.claude-3-5-sonnet-20241022-v2:0"
        )
        self.region_name = region_name or os.getenv("AWS_DEFAULT_REGION", "us-east-1")
        self._client: Any = client
        self._session: Any = session

    def _get_client(self) -> Any:
        if self._client is None:
            self._client = create_readonly_client(
                "bedrock-runtime",
                region_name=self.region_name,
                session=self._session,
            )
        return self._client

    def generate(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        max_tokens: int = 1000,
        temperature: float = 0.3,
    ) -> str:
        client = self._get_client()

        converse_fn = getattr(client, "converse", None)
        converse_error: Exception | None = None
        if callable(converse_fn):
            try:
                converse_kwargs: dict[str, Any] = {
                    "modelId": self.model_id,
                    "messages": [{"role": "user", "content": [{"text": prompt}]}],
                    "inferenceConfig": {
                        "maxTokens": int(max_tokens),
                        "temperature": float(temperature),
                    },
                }
                if system_prompt:
                    converse_kwargs["system"] = [{"text": system_prompt}]
                response = converse_fn(**converse_kwargs)
                blocks = response.get("output", {}).get("message", {}).get("content", [])
                texts = [
                    block["text"]
                    for block in blocks
                    if isinstance(block, dict) and isinstance(block.get("text"), str)
                ]
                if texts:
                    return "".join(texts)
                raise LLMProviderError("Bedrock converse returned no text blocks")
            except Exception as exc:
                converse_error = exc
                logger.debug(
                    "Bedrock converse failed for %s; falling back to invoke_model: %s",
                    self.model_id,
                    exc,
                )

        invoke_fn = getattr(client, "invoke_model", None)
        if not callable(invoke_fn):
            if converse_error is not None:
                raise LLMProviderError(f"Bedrock invocation failed: {converse_error}") from converse_error
            raise LLMProviderError("Bedrock client does not expose converse or invoke_model")

        body: dict[str, Any] = {
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": int(max_tokens),
            "messages": [{"role": "user", "content": prompt}],
            "temperature": float(temperature),
        }
        if system_prompt:
            body["system"] = system_prompt

        try:
            response = invoke_fn(modelId=self.model_id, body=json.dumps(body))
            raw_body = response["body"]
            payload_text = raw_body.read() if hasattr(raw_body, "read") else raw_body
            if isinstance(payload_text, bytes):
                payload_text = payload_text.decode("utf-8")
            response_body = json.loads(payload_text)
        except Exception as exc:
            raise LLMProviderError(f"Bedrock invoke_model failed: {exc}") from exc

        content = response_body.get("content") if isinstance(response_body, dict) else None
        if isinstance(content, list) and content:
            texts = [
                block["text"]
                for block in content
                if isinstance(block, dict) and isinstance(block.get("text"), str)
            ]
            if texts:
                return "".join(texts)
        if isinstance(response_body, dict) and isinstance(response_body.get("completion"), str):
            return response_body["completion"]
        raise LLMProviderError("Unexpected Bedrock invoke_model response format")


def create_llm_provider(provider: str | None = None, **kwargs: Any) -> BaseLLMProvider:
    """Instantiate an LLM provider from explicit name or environment defaults."""
    resolved = (provider or "").strip().lower()
    if not resolved:
        resolved = os.getenv("LLM_PROVIDER", "").strip().lower()
    if not resolved:
        resolved = "mock" if _env_flag("AWS_FINOPS_MOCK") else "bedrock"

    if resolved == "mock":
        return MockLLMProvider(**kwargs)
    if resolved == "ollama":
        return OllamaProvider(**kwargs)
    if resolved in {"openai", "openai-compatible", "openai_compatible"}:
        return OpenAICompatibleProvider(**kwargs)
    if resolved == "bedrock":
        return BedrockProvider(**kwargs)

    raise ValueError(
        f"Unsupported LLM provider: {resolved!r}. "
        "Supported providers: 'mock', 'ollama', 'openai', 'bedrock'."
    )


class FinOpsAssistant:
    """High-level FinOps LLM assistant delegating to any :class:`BaseLLMProvider`."""

    def __init__(
        self,
        provider: BaseLLMProvider | str | None = None,
        **kwargs: Any,
    ) -> None:
        if isinstance(provider, BaseLLMProvider):
            self.provider: BaseLLMProvider = provider
        else:
            self.provider = create_llm_provider(provider, **kwargs)

    @property
    def provider_name(self) -> str:
        return self.provider.provider_name

    @property
    def model_id(self) -> str:
        return self.provider.model_id

    @model_id.setter
    def model_id(self, value: str) -> None:
        self.provider.model_id = value

    def generate(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        max_tokens: int = 1000,
        temperature: float = 0.3,
    ) -> str:
        return self.provider.generate(
            prompt,
            system_prompt=system_prompt,
            max_tokens=max_tokens,
            temperature=temperature,
        )

    def process_natural_language_query(self, query: str) -> dict[str, Any]:
        """Convert a natural-language query into AWS resource filter parameters."""
        fallback = parse_query_filters(query)
        prompt = (
            "Convert this natural language query to AWS resource filter parameters.\n"
            f"Query: {query}\n\n"
            "Return only a JSON object with these exact fields:\n"
            "{\n"
            '    "service_type": "EC2" or "RDS" or "Lambda" or "S3" or null,\n'
            '    "region": "AWS region name if specified, otherwise null",\n'
            '    "status": "running/stopped/available/active if specified, otherwise null",\n'
            '    "gpu_only": true or false\n'
            "}"
        )

        try:
            response = self.provider.generate(prompt, max_tokens=500, temperature=0.0)
        except SSRFViolationError:
            raise
        except Exception as exc:
            logger.warning("LLM filter extraction failed; using deterministic parser: %s", exc)
            return fallback

        if not response or not isinstance(response, str):
            return fallback

        parsed = _extract_embedded_json(response)
        if not isinstance(parsed, dict):
            return fallback

        raw_service = parsed.get("service_type")
        service_type: str | None = None
        if isinstance(raw_service, str) and raw_service.strip().lower() not in {"", "null", "none"}:
            service_type = _SERVICE_CANONICAL.get(
                raw_service.strip().lower(), raw_service.strip()
            )

        raw_region = parsed.get("region")
        region: str | None = None
        if isinstance(raw_region, str) and raw_region.strip().lower() not in {"", "null", "none"}:
            region = raw_region.strip().lower()

        raw_status = parsed.get("status")
        status: str | None = None
        if isinstance(raw_status, str) and raw_status.strip().lower() not in {"", "null", "none"}:
            status = raw_status.strip().lower()

        raw_gpu = parsed.get("gpu_only")
        if isinstance(raw_gpu, bool):
            gpu_only = raw_gpu
        elif isinstance(raw_gpu, str):
            gpu_only = raw_gpu.strip().lower() in {"1", "true", "yes"}
        else:
            gpu_only = bool(fallback["gpu_only"])

        return {
            "service_type": service_type,
            "region": region,
            "status": status,
            "gpu_only": gpu_only,
        }

    def generate_cost_insights(self, cost_data: dict[str, Any]) -> str:
        """Analyze AWS cost breakdown data and return markdown FinOps insights."""
        serialized = _to_serializable(cost_data) if cost_data is not None else {}
        if isinstance(serialized, dict) and "daily_costs" not in serialized:
            serialized = {**serialized, "daily_costs": []}

        prompt = (
            "다음 AWS 비용 데이터를 분석하여 상세한 인사이트를 제공해주세요:\n"
            f"{json.dumps(serialized, ensure_ascii=False)}\n\n"
            "다음 항목들에 대해 입력 데이터 수치에 근거해 분석해주세요:\n"
            "1. 주요 비용 발생 요인\n"
            "2. 비정상적인 패턴이나 급격한 비용 증가\n"
            "3. 비용 최적화가 가능한 영역\n"
            "4. 전반적인 비용 추세와 향후 예측\n\n"
            "분석 결과를 다음과 같은 형식으로 제공해주세요:\n\n"
            "### 주요 비용 발생 요인\n"
            "- [구체적인 분석 내용]\n\n"
            "### 이상 패턴 분석\n"
            "- [비정상적인 비용 패턴 설명]\n\n"
            "### 최적화 기회\n"
            "- [구체적인 최적화 방안]\n\n"
            "### 비용 추세\n"
            "- [추세 분석 및 예측]"
        )
        return self.provider.generate(prompt, max_tokens=1500, temperature=0.3)

    def enhance_recommendations(self, resource_data: Any) -> str:
        """Generate an actionable optimization strategy for resource recommendation data."""
        serialized = _to_serializable(resource_data)
        prompt = (
            "다음 AWS 리소스에 대한 상세한 최적화 전략을 제공해주세요:\n"
            f"{json.dumps(serialized, ensure_ascii=False)}\n\n"
            "다음 내용을 포함하여 자연스러운 문장으로 작성해주세요:\n"
            "1. 현재 상황 분석과 문제점\n"
            "2. 구체적인 최적화 방안과 기대효과\n"
            "3. 예상되는 비용 절감 효과 (입력 데이터에 근거)\n"
            "4. 구현 시 고려사항과 주의점\n"
            "5. AWS 모범 사례 기반의 권장사항\n\n"
            "resource id를 필수로 포함하고, tags 등 추가 정보가 있으면 함께 활용해주세요."
        )
        return self.provider.generate(prompt, max_tokens=1000, temperature=0.5)

    def chat_with_aws_expert(self, user_question: str, context: Any = None) -> str:
        """Answer an AWS FinOps question grounded in optional structured context."""
        serialized_context = _to_serializable(context) if context is not None else None
        context_block = (
            json.dumps(serialized_context, ensure_ascii=False)
            if serialized_context
            else "No additional context provided"
        )
        prompt = (
            "You are an AWS FinOps expert. Answer this question about AWS resources "
            "using only facts supported by the provided context when citing figures:\n"
            f"Question: {user_question}\n\n"
            "Context (if available):\n"
            f"{context_block}\n\n"
            "Provide a detailed, technical, yet easy to understand response."
        )
        return self.provider.generate(prompt, max_tokens=2000, temperature=0.5)


__all__: list[str] = [
    "BaseLLMProvider",
    "BedrockProvider",
    "FinOpsAssistant",
    "LLMProviderError",
    "MockLLMProvider",
    "OllamaProvider",
    "OpenAICompatibleProvider",
    "SSRFViolationError",
    "create_llm_provider",
    "parse_query_filters",
    "validate_endpoint_url",
]
