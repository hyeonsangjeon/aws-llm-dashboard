"""Backward-compatible wrapper around :mod:`aws_finops.llm_provider`.

Never instantiates ``boto3`` or imports ``pandas`` at module import or
``BedrockService.__init__`` time, so mock mode, Ollama, and OpenAI-compatible
providers work without AWS credentials installed.
"""

from __future__ import annotations

import logging
from typing import Any

from aws_finops.llm_provider import (
    BaseLLMProvider,
    FinOpsAssistant,
    LLMProviderError,
    SSRFViolationError,
    create_llm_provider,
)

logger = logging.getLogger(__name__)


class BedrockService:
    """Backward-compatible AWS FinOps LLM service delegating to :class:`FinOpsAssistant`."""

    def __init__(
        self,
        provider: BaseLLMProvider | str | None = None,
        **kwargs: Any,
    ) -> None:
        resolved_provider = (
            provider
            if isinstance(provider, BaseLLMProvider)
            else create_llm_provider(provider, **kwargs)
        )
        self.assistant = FinOpsAssistant(provider=resolved_provider)
        self.provider: BaseLLMProvider = self.assistant.provider

    @property
    def provider_name(self) -> str:
        """Return the active LLM provider identifier (mock/ollama/openai/bedrock)."""
        return self.provider.provider_name

    @property
    def model_id(self) -> str:
        """Return the configured model identifier for the active provider."""
        return self.provider.model_id

    @model_id.setter
    def model_id(self, value: str) -> None:
        self.provider.model_id = value

    def invoke_model(
        self,
        prompt: str,
        max_tokens: int = 1000,
        temperature: float = 0.7,
        system_prompt: str | None = None,
    ) -> str | None:
        """Invoke the configured LLM provider and return generated text (or ``None`` on error)."""
        try:
            return self.assistant.generate(
                prompt,
                system_prompt=system_prompt,
                max_tokens=max_tokens,
                temperature=temperature,
            )
        except SSRFViolationError:
            raise
        except (LLMProviderError, Exception) as exc:
            logger.warning("Error invoking %s model: %s", self.provider_name, exc)
            return None

    def process_natural_language_query(self, query: str) -> dict[str, Any]:
        """Convert a natural-language query into AWS resource filter parameters."""
        return self.assistant.process_natural_language_query(query)

    def generate_cost_insights(self, cost_data: dict[str, Any]) -> str:
        """Analyze AWS cost breakdown data and return markdown FinOps insights."""
        try:
            return self.assistant.generate_cost_insights(cost_data)
        except SSRFViolationError:
            raise
        except Exception as exc:
            logger.warning("Error generating cost insights: %s", exc)
            return "현재 비용 분석을 생성할 수 없습니다."

    def enhance_recommendations(self, resource_data: Any) -> str:
        """Generate a detailed optimization strategy for resource recommendation data."""
        try:
            return self.assistant.enhance_recommendations(resource_data)
        except SSRFViolationError:
            raise
        except Exception as exc:
            logger.warning("Error enhancing recommendations: %s", exc)
            return "현재 추천 사항을 생성할 수 없습니다."

    def chat_with_aws_expert(self, user_question: str, context: Any = None) -> str:
        """Answer an AWS FinOps question grounded in optional resource/cost context."""
        try:
            return self.assistant.chat_with_aws_expert(user_question, context=context)
        except SSRFViolationError:
            raise
        except Exception as exc:
            logger.warning("Error in chat with AWS expert: %s", exc)
            return "Unable to process your question at this time."


__all__: list[str] = ["BedrockService"]
