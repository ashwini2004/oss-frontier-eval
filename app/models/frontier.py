"""Frontier (cloud API) model backend for OpenAI and Anthropic.

Provides a unified ``BaseModelBackend`` implementation that routes
requests to either the OpenAI or Anthropic API depending on the
configured ``provider``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any

from app.models.base import BaseModelBackend, ModelResponse, ToolCall, ToolDefinition

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Default model names per provider
# ---------------------------------------------------------------------------
_DEFAULT_MODELS: dict[str, str] = {
    "openai": "gpt-4o-mini",
    "anthropic": "claude-3-5-sonnet-20241022",
    "bedrock": "anthropic.claude-opus-4-6-v1",
    "azure": "gpt-5-mini",
}

# ---------------------------------------------------------------------------
# Pricing per 1 M tokens (USD)
# ---------------------------------------------------------------------------
_PRICING: dict[str, dict[str, float]] = {
    "gpt-4o-mini": {"input": 0.15, "output": 0.60},
    "gpt-5-mini": {"input": 0.15, "output": 0.60},
    "claude-3-5-sonnet-20241022": {"input": 3.00, "output": 15.00},
    "anthropic.claude-opus-4-6-v1": {"input": 5.00, "output": 25.00},
}


class FrontierModelBackend(BaseModelBackend):
    """Cloud-hosted model backend supporting OpenAI and Anthropic APIs.

    Parameters
    ----------
    provider:
        ``'openai'`` or ``'anthropic'``.
    model_name:
        Override the default model identifier for the chosen provider.
    """

    def __init__(
        self,
        provider: str = "openai",
        model_name: str | None = None,
    ) -> None:
        if provider not in ("openai", "anthropic", "bedrock", "azure"):
            raise ValueError(
                f"Unsupported provider '{provider}'. Choose 'openai', 'anthropic', 'bedrock' or 'azure'."
            )

        self._provider: str = provider
        if provider == "azure":
            self._model_name: str = model_name or os.environ.get("AZURE_GPT_DEPLOYMENT") or _DEFAULT_MODELS[provider]
        else:
            self._model_name: str = model_name or _DEFAULT_MODELS[provider]

        # --- Resolve API key ---
        if provider == "openai":
            self._api_key: str | None = os.environ.get("OPENAI_API_KEY")
        elif provider == "anthropic":
            self._api_key: str | None = os.environ.get("ANTHROPIC_API_KEY")
        elif provider == "azure":
            self._api_key: str | None = os.environ.get("AZURE_GPT_API_KEY")
        else:  # bedrock
            self._api_key = (
                os.environ.get("AWS_ACCESS_KEY_ID")
                or os.environ.get("AWS_SECRET_ACCESS_KEY")
                or os.environ.get("AWS_PROFILE")
                or os.environ.get("AWS_BEDROCK_API_KEY")
                or os.environ.get("AWS_BEARER_TOKEN_BEDROCK")
            )

        if not self._api_key:
            env_label = "OPENAI_API_KEY" if provider == "openai" else ("ANTHROPIC_API_KEY" if provider == "anthropic" else ("AZURE_GPT_API_KEY" if provider == "azure" else "AWS credentials/API key"))
            logger.warning(
                "%s not set — %s backend will return a placeholder response.",
                env_label,
                provider,
            )

        # Lazy-initialised SDK clients (created on first ``generate`` call).
        self._openai_client: Any = None
        self._anthropic_client: Any = None
        self._bedrock_client: Any = None
        self._azure_client: Any = None

    # ---- Public API -----------------------------------------------------------

    def generate(
        self,
        messages: list[dict[str, str]],
        tools: list[ToolDefinition] | None = None,
        system_prompt: str = "",
    ) -> ModelResponse:
        """Call the configured cloud API and return a ``ModelResponse``.

        Parameters
        ----------
        messages:
            Conversation history as ``[{"role": "user"|"assistant", "content": ...}]``.
        tools:
            Optional tool definitions the model may invoke.
        system_prompt:
            System-level instructions.

        Returns
        -------
        ModelResponse
            Contains generated text, any parsed tool calls, token counts,
            latency, and the model name.
        """
        if not self._api_key:
            return ModelResponse(
                content="[Frontier model unavailable: API key not configured]",
                model_name=self._model_name,
            )

        if self._provider == "openai":
            return self._generate_openai(messages, tools, system_prompt)
        elif self._provider == "anthropic":
            return self._generate_anthropic(messages, tools, system_prompt)
        elif self._provider == "azure":
            return self._generate_azure(messages, tools, system_prompt)
        else:
            return self._generate_bedrock(messages, tools, system_prompt)

    def get_model_name(self) -> str:
        """Return the model identifier used for API calls."""
        return self._model_name

    def estimate_cost(self, input_tokens: int, output_tokens: int, latency_ms: float = 0.0) -> float:
        """Estimate the USD cost for a request based on known pricing.

        Falls back to ``0.0`` if the model is not in the pricing table.
        """
        model_key = self._model_name
        if "claude-opus-4-6" in model_key:
            model_key = "anthropic.claude-opus-4-6-v1"
        elif "claude-sonnet-4-6" in model_key:
            model_key = "claude-3-5-sonnet-20241022"
        pricing = _PRICING.get(model_key)
        if pricing is None:
            logger.debug(
                "No pricing data for model '%s'; returning $0.00.", self._model_name
            )
            return 0.0

        cost_input = (input_tokens / 1_000_000) * pricing["input"]
        cost_output = (output_tokens / 1_000_000) * pricing["output"]
        return cost_input + cost_output

    # ---- OpenAI ---------------------------------------------------------------

    def _get_openai_client(self) -> Any:
        """Lazily create and return the OpenAI client."""
        if self._openai_client is None:
            import openai  # type: ignore[import-untyped]

            self._openai_client = openai.OpenAI(api_key=self._api_key)
        return self._openai_client

    def _generate_openai(
        self,
        messages: list[dict[str, str]],
        tools: list[ToolDefinition] | None,
        system_prompt: str,
    ) -> ModelResponse:
        """Send a chat completion request to the OpenAI API."""
        start_time: float = time.time()

        # --- Build messages list ---
        api_messages: list[dict[str, str]] = []
        if system_prompt:
            api_messages.append({"role": "system", "content": system_prompt})
        api_messages.extend(messages)

        # --- Convert tool definitions ---
        openai_tools: list[dict[str, Any]] | None = None
        if tools:
            openai_tools = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters,
                    },
                }
                for t in tools
            ]

        try:
            client = self._get_openai_client()

            kwargs: dict[str, Any] = {
                "model": self._model_name,
                "messages": api_messages,
            }
            if openai_tools:
                kwargs["tools"] = openai_tools

            response = client.chat.completions.create(**kwargs)
        except Exception as exc:
            logger.error("OpenAI API call failed: %s", exc)
            return ModelResponse(
                content=f"[OpenAI API error: {exc}]",
                latency_ms=(time.time() - start_time) * 1000.0,
                model_name=self._model_name,
            )

        latency_ms: float = (time.time() - start_time) * 1000.0

        # --- Extract content and tool calls ---
        choice = response.choices[0]
        content: str = choice.message.content or ""
        tool_calls: list[ToolCall] = []

        if choice.message.tool_calls:
            for tc in choice.message.tool_calls:
                try:
                    arguments = json.loads(tc.function.arguments)
                except (json.JSONDecodeError, TypeError):
                    arguments = {}
                tool_calls.append(
                    ToolCall(
                        name=tc.function.name,
                        arguments=arguments,
                        id=tc.id or "",
                    )
                )

        # --- Token counts ---
        input_tokens: int = getattr(response.usage, "prompt_tokens", 0) if response.usage else 0
        output_tokens: int = getattr(response.usage, "completion_tokens", 0) if response.usage else 0

        return ModelResponse(
            content=content,
            tool_calls=tool_calls,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
            model_name=self._model_name,
            raw_output=response,
        )

    # ---- Azure OpenAI ---------------------------------------------------------

    def _get_azure_client(self) -> Any:
        """Lazily create and return the Azure OpenAI client."""
        if getattr(self, "_azure_client", None) is None:
            import openai  # type: ignore[import-untyped]

            self._azure_client = openai.OpenAI(
                api_key=self._api_key,
                base_url=os.environ.get("AZURE_GPT_ENDPOINT")
            )
        return self._azure_client

    def _generate_azure(
        self,
        messages: list[dict[str, str]],
        tools: list[ToolDefinition] | None,
        system_prompt: str,
    ) -> ModelResponse:
        """Send a chat completion request to the Azure OpenAI API."""
        start_time: float = time.time()

        # --- Build messages list ---
        api_messages: list[dict[str, str]] = []
        if system_prompt:
            api_messages.append({"role": "system", "content": system_prompt})
        api_messages.extend(messages)

        # --- Convert tool definitions ---
        openai_tools: list[dict[str, Any]] | None = None
        if tools:
            openai_tools = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters,
                    },
                }
                for t in tools
            ]

        try:
            client = self._get_azure_client()

            kwargs: dict[str, Any] = {
                "model": self._model_name,
                "messages": api_messages,
            }
            if openai_tools:
                kwargs["tools"] = openai_tools

            response = client.chat.completions.create(**kwargs)
        except Exception as exc:
            logger.error("Azure OpenAI API call failed: %s", exc)
            return ModelResponse(
                content=f"[Azure OpenAI API error: {exc}]",
                latency_ms=(time.time() - start_time) * 1000.0,
                model_name=self._model_name,
            )

        latency_ms: float = (time.time() - start_time) * 1000.0

        # --- Extract content and tool calls ---
        choice = response.choices[0]
        content: str = choice.message.content or ""
        tool_calls: list[ToolCall] = []

        if choice.message.tool_calls:
            for tc in choice.message.tool_calls:
                try:
                    arguments = json.loads(tc.function.arguments)
                except (json.JSONDecodeError, TypeError):
                    arguments = {}
                tool_calls.append(
                    ToolCall(
                        name=tc.function.name,
                        arguments=arguments,
                        id=tc.id or "",
                    )
                )

        # --- Token counts ---
        input_tokens: int = getattr(response.usage, "prompt_tokens", 0) if response.usage else 0
        output_tokens: int = getattr(response.usage, "completion_tokens", 0) if response.usage else 0

        return ModelResponse(
            content=content,
            tool_calls=tool_calls,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
            model_name=self._model_name,
            raw_output=response,
        )

    # ---- Anthropic ------------------------------------------------------------

    def _get_anthropic_client(self) -> Any:
        """Lazily create and return the Anthropic client."""
        if self._anthropic_client is None:
            import anthropic  # type: ignore[import-untyped]

            self._anthropic_client = anthropic.Anthropic(api_key=self._api_key)
        return self._anthropic_client

    def _generate_anthropic(
        self,
        messages: list[dict[str, str]],
        tools: list[ToolDefinition] | None,
        system_prompt: str,
    ) -> ModelResponse:
        """Send a message creation request to the Anthropic API."""
        start_time: float = time.time()

        # --- Convert tool definitions ---
        anthropic_tools: list[dict[str, Any]] | None = None
        if tools:
            anthropic_tools = [
                {
                    "name": t.name,
                    "description": t.description,
                    "input_schema": t.parameters,
                }
                for t in tools
            ]

        try:
            client = self._get_anthropic_client()

            kwargs: dict[str, Any] = {
                "model": self._model_name,
                "max_tokens": 4096,
                "messages": messages,
            }
            if system_prompt:
                kwargs["system"] = system_prompt
            if anthropic_tools:
                kwargs["tools"] = anthropic_tools

            response = client.messages.create(**kwargs)
        except Exception as exc:
            logger.error("Anthropic API call failed: %s", exc)
            return ModelResponse(
                content=f"[Anthropic API error: {exc}]",
                latency_ms=(time.time() - start_time) * 1000.0,
                model_name=self._model_name,
            )

        latency_ms: float = (time.time() - start_time) * 1000.0

        # --- Extract content and tool calls ---
        content_parts: list[str] = []
        tool_calls: list[ToolCall] = []

        for block in response.content:
            if block.type == "text":
                content_parts.append(block.text)
            elif block.type == "tool_use":
                tool_calls.append(
                    ToolCall(
                        name=block.name,
                        arguments=block.input if isinstance(block.input, dict) else {},
                        id=getattr(block, "id", ""),
                    )
                )

        content: str = "\n".join(content_parts)

        # --- Token counts ---
        input_tokens: int = getattr(response.usage, "input_tokens", 0) if response.usage else 0
        output_tokens: int = getattr(response.usage, "output_tokens", 0) if response.usage else 0

        return ModelResponse(
            content=content,
            tool_calls=tool_calls,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
            model_name=self._model_name,
            raw_output=response,
        )

    # ---- AWS Bedrock ----------------------------------------------------------

    def _get_bedrock_client(self) -> Any:
        """Lazily create and return the AnthropicBedrock client."""
        if self._bedrock_client is None:
            from anthropic import AnthropicBedrock

            kwargs: dict[str, Any] = {}
            aws_access_key = os.environ.get("AWS_ACCESS_KEY_ID")
            aws_secret_key = os.environ.get("AWS_SECRET_ACCESS_KEY")
            aws_session_token = os.environ.get("AWS_SESSION_TOKEN")
            aws_profile = os.environ.get("AWS_PROFILE")
            aws_region = os.environ.get("AWS_REGION")
            api_key = os.environ.get("AWS_BEDROCK_API_KEY") or os.environ.get("AWS_BEARER_TOKEN_BEDROCK")

            if aws_access_key:
                kwargs["aws_access_key"] = aws_access_key
            if aws_secret_key:
                kwargs["aws_secret_key"] = aws_secret_key
            if aws_session_token:
                kwargs["aws_session_token"] = aws_session_token
            if aws_profile:
                kwargs["aws_profile"] = aws_profile
            if aws_region:
                kwargs["aws_region"] = aws_region
                
            # AnthropicBedrock raises an error if both api_key and AWS credentials are provided.
            if api_key and not (aws_access_key or aws_profile):
                kwargs["api_key"] = api_key

            self._bedrock_client = AnthropicBedrock(**kwargs)
        return self._bedrock_client

    def _generate_bedrock(
        self,
        messages: list[dict[str, str]],
        tools: list[ToolDefinition] | None,
        system_prompt: str,
    ) -> ModelResponse:
        """Send a message creation request to the AWS Bedrock API."""
        start_time: float = time.time()

        # --- Convert tool definitions ---
        anthropic_tools: list[dict[str, Any]] | None = None
        if tools:
            anthropic_tools = [
                {
                    "name": t.name,
                    "description": t.description,
                    "input_schema": t.parameters,
                }
                for t in tools
            ]

        try:
            client = self._get_bedrock_client()

            kwargs: dict[str, Any] = {
                "model": self._model_name,
                "max_tokens": 4096,
                "messages": messages,
            }
            if system_prompt:
                kwargs["system"] = system_prompt
            if anthropic_tools:
                kwargs["tools"] = anthropic_tools

            response = client.messages.create(**kwargs)
        except Exception as exc:
            logger.error("AWS Bedrock API call failed: %s", exc)
            return ModelResponse(
                content=f"[AWS Bedrock API error: {exc}]",
                latency_ms=(time.time() - start_time) * 1000.0,
                model_name=self._model_name,
            )

        latency_ms: float = (time.time() - start_time) * 1000.0

        # --- Extract content and tool calls ---
        content_parts: list[str] = []
        tool_calls: list[ToolCall] = []

        for block in response.content:
            if block.type == "text":
                content_parts.append(block.text)
            elif block.type == "tool_use":
                tool_calls.append(
                    ToolCall(
                        name=block.name,
                        arguments=block.input if isinstance(block.input, dict) else {},
                        id=getattr(block, "id", ""),
                    )
                )

        content: str = "\n".join(content_parts)

        # --- Token counts ---
        input_tokens: int = getattr(response.usage, "input_tokens", 0) if response.usage else 0
        output_tokens: int = getattr(response.usage, "output_tokens", 0) if response.usage else 0

        return ModelResponse(
            content=content,
            tool_calls=tool_calls,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
            model_name=self._model_name,
            raw_output=response,
        )
