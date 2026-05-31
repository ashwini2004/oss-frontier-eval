"""OSS (open-source) model backend using Ollama.

Communicates with a local or remote Ollama server via its OpenAI-compatible API.
"""

from __future__ import annotations

import json
import logging
import os
import time
import subprocess
from typing import Any
import requests

from app.models.base import BaseModelBackend, ModelResponse, ToolCall, ToolDefinition

logger = logging.getLogger(__name__)

_DEFAULT_MODEL_ID: str = "qwen2.5:0.5b"

class OSSModelBackend(BaseModelBackend):
    def __init__(self, model_id: str = _DEFAULT_MODEL_ID, device: str = "auto") -> None:
        self._model_id: str = os.environ.get("OSS_MODEL_ID", model_id)
        self._base_url: str = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434/v1")
        self._ollama_api_url: str = self._base_url.replace("/v1", "/api")

        logger.info("Initialising Ollama backend for model '%s' at %s", self._model_id, self._base_url)

        self._ensure_ollama_setup()
        self._client: Any = None

    def _ensure_ollama_setup(self) -> None:
        """Start the Ollama server via Docker and pull the model if missing."""
        # Attempt to start Ollama via docker-compose if not already running
        try:
            logger.info("Starting Ollama via docker compose...")
            repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../"))
            try:
                subprocess.run(["docker", "compose", "up", "-d"], check=True, capture_output=True, text=True, cwd=repo_root)
            except FileNotFoundError:
                subprocess.run(["docker-compose", "up", "-d"], check=True, capture_output=True, text=True, cwd=repo_root)
        except subprocess.CalledProcessError as exc:
            logger.warning("Could not auto-start Ollama via docker compose. Assuming it's already running. (Error: %s, Stderr: %s)", exc, exc.stderr.strip() if exc.stderr else "")
        except Exception as exc:
            logger.warning("Could not auto-start Ollama via docker compose. Assuming it's already running. (%s)", exc)

        max_retries = 10
        for i in range(max_retries):
            try:
                res = requests.get(self._base_url.replace("/v1", "/"))
                if res.status_code == 200:
                    logger.info("Ollama server is up and reachable.")
                    break
            except requests.RequestException:
                pass
            
            logger.warning("Waiting for Ollama server to start (attempt %d/%d)...", i+1, max_retries)
            time.sleep(2)
        else:
            logger.error("Ollama server not reachable at %s", self._base_url)
            return

        # Check if model exists and pull if it doesn't
        try:
            tags_res = requests.get(f"{self._ollama_api_url}/tags")
            if tags_res.status_code == 200:
                models = [m["name"] for m in tags_res.json().get("models", [])]
                if self._model_id not in models and f"{self._model_id}:latest" not in models:
                    logger.info("Model '%s' not found locally. Pulling from Ollama... (This may take a while)", self._model_id)
                    pull_res = requests.post(f"{self._ollama_api_url}/pull", json={"name": self._model_id}, stream=True)
                    for line in pull_res.iter_lines():
                        if line:
                            data = json.loads(line)
                            status = data.get("status", "")
                            if "downloading" not in status:
                                logger.info("Ollama pull: %s", status)
                    logger.info("Model '%s' successfully pulled.", self._model_id)
                
            # Preload the model into memory so the first inference call is fast
            logger.info("Preloading model '%s' into memory...", self._model_id)
            requests.post(f"{self._ollama_api_url}/generate", json={"model": self._model_id, "keep_alive": "5m"})
            logger.info("Model '%s' successfully preloaded.", self._model_id)
        except Exception as exc:
            logger.error("Failed to check/pull/preload model from Ollama: %s", exc)

    def _get_client(self) -> Any:
        if self._client is None:
            import openai  # type: ignore[import-untyped]
            self._client = openai.OpenAI(
                api_key="ollama",
                base_url=self._base_url
            )
        return self._client

    def generate(
        self,
        messages: list[dict[str, str]],
        tools: list[ToolDefinition] | None = None,
        system_prompt: str = "",
    ) -> ModelResponse:
        start_time: float = time.time()

        api_messages: list[dict[str, str]] = []
        if system_prompt:
            api_messages.append({"role": "system", "content": system_prompt})
        api_messages.extend(messages)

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
            client = self._get_client()

            kwargs: dict[str, Any] = {
                "model": self._model_id,
                "messages": api_messages,
            }
            if openai_tools:
                kwargs["tools"] = openai_tools

            response = client.chat.completions.create(**kwargs)
        except Exception as exc:
            logger.error("Ollama API call failed: %s", exc)
            return ModelResponse(
                content=f"[Ollama API error: {exc}]",
                latency_ms=(time.time() - start_time) * 1000.0,
                model_name=self._model_id,
            )

        latency_ms: float = (time.time() - start_time) * 1000.0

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

        input_tokens: int = getattr(response.usage, "prompt_tokens", 0) if response.usage else 0
        output_tokens: int = getattr(response.usage, "completion_tokens", 0) if response.usage else 0

        return ModelResponse(
            content=content,
            tool_calls=tool_calls,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
            model_name=self._model_id,
            raw_output=response,
        )

    def get_model_name(self) -> str:
        return self._model_id

    def estimate_cost(self, input_tokens: int, output_tokens: int, latency_ms: float = 0.0) -> float:
        # Base non-GPU server cost: $49.38 / month
        # GPU server cost: $183.46 / month
        # GPU Overhead: $183.46 - $49.38 = $134.08 / month
        # Since we host two OSS models (Qwen and Phi-3), we split the GPU overhead.
        # Qwen's assigned monthly cost = GPU Overhead / 2
        gpu_overhead = 183.46 - 49.38
        qwen_monthly_cost = gpu_overhead / 2.0  # ~$67.04
        
        # We calculate cost per token based on maximum throughput under load.
        # Assuming our GCP n1-standard-4 (with Nvidia T4 GPU) can process ~60 tokens/sec.
        assumed_throughput_tps = 60.0 
        
        # Calculate cost per second (30 days = 2,592,000 seconds)
        instance_cost_per_sec = qwen_monthly_cost / 2592000.0
        cost_per_token = instance_cost_per_sec / assumed_throughput_tps
        
        total_tokens = input_tokens + output_tokens
        return total_tokens * cost_per_token
