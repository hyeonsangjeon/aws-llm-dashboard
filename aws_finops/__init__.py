"""Read-only AWS FinOps & LLM cost analytics toolkit."""

from __future__ import annotations

from .collector import AWSFinOpsCollector, is_gpu_instance_type
from .mock_data import MOCK_NOTICE
from .readonly import (
    ReadOnlyClientProxy,
    ReadOnlyViolationError,
    create_readonly_client,
    redact_sensitive,
)

__version__ = "0.2.0"

__all__: list[str] = [
    "__version__",
    "AWSFinOpsCollector",
    "MOCK_NOTICE",
    "ReadOnlyClientProxy",
    "ReadOnlyViolationError",
    "create_readonly_client",
    "is_gpu_instance_type",
    "redact_sensitive",
]
