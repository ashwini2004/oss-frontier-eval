"""Base model backend interface for the AI Assistant Evaluation Platform.

Both the OSS (Qwen) and Frontier (OpenAI / Anthropic) backends implement
the same `BaseModelBackend` interface so the agent orchestration layer
can swap them transparently.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


# ---------------------------------------------------------------------------
# Data classes shared across the entire platform
# ---------------------------------------------------------------------------

@dataclass
class ToolCall:
    """A single tool invocation extracted from model output."""

    name: str
    arguments: dict[str, Any]
    id: str = ""  # Tracking ID (auto-generated if empty)


@dataclass
class ToolDefinition:
    """JSON-Schema-style definition of a tool the model can call."""

    name: str
    description: str
    parameters: dict[str, Any]  # JSON Schema "properties" + "required"


@dataclass
class ModelResponse:
    """Standardised response returned by any model backend."""

    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: float = 0.0
    model_name: str = ""
    raw_output: Any = None


# ---------------------------------------------------------------------------
# Abstract base class
# ---------------------------------------------------------------------------

class BaseModelBackend(ABC):
    """Abstract base for model backends.

    Subclasses must implement:
    - generate()  — run inference
    - get_model_name() — human-readable model identifier
    - estimate_cost() — USD cost estimate for a request
    """

    @abstractmethod
    def generate(
        self,
        messages: list[dict[str, str]],
        tools: list[ToolDefinition] | None = None,
        system_prompt: str = "",
    ) -> ModelResponse:
        """Generate a model response given conversation history.

        Parameters
        ----------
        messages : list of {"role": ..., "content": ...} dicts.
        tools : optional tool definitions available for this call.
        system_prompt : system-level instructions prepended to context.

        Returns
        -------
        ModelResponse with content and/or tool_calls populated.
        """
        ...

    @abstractmethod
    def get_model_name(self) -> str:
        """Return the canonical name of the underlying model."""
        ...

    @abstractmethod
    def estimate_cost(self, input_tokens: int, output_tokens: int, latency_ms: float = 0.0) -> float:
        """Return estimated cost in USD for the given token counts and runtime."""
        ...
