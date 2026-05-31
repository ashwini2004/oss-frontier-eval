"""LangGraph-based agent orchestration for the AI Assistant.

Implements a single shared StateGraph with nodes for:
- Input guardrails
- Agent brain (model invocation with tool-calling loop)
- Tool execution
- Output guardrails
- Memory compression

The graph is model-agnostic — the same flow runs for both OSS and Frontier.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any, TypedDict

from langgraph.graph import END, StateGraph

from app.memory import MemoryManager
from app.models.base import BaseModelBackend, ModelResponse, ToolCall
from app.observability import ObservabilityLogger
from app.prompts.system_prompts import (
    OUTPUT_BLOCKED_RESPONSE,
    REFUSAL_RESPONSE,
    SUMMARY_PROMPT,
    SYSTEM_PROMPT,
    TOOL_DESCRIPTIONS,
)
from app.safety import SafetyChecker, SafetyResult
from app.tools import ToolRegistry

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Agent state — flows through every node in the graph
# ---------------------------------------------------------------------------

class AgentState(TypedDict, total=False):
    """Typed state dictionary for the LangGraph agent."""

    # Session metadata
    session_id: str
    model_type: str  # "oss" or "frontier"

    # Current turn
    user_message: str
    assistant_response: str

    # Conversation context (built from memory)
    summary: str
    recent_messages: list[dict[str, str]]

    # Tool calling
    tool_calls: list[dict[str, Any]]
    tool_results: list[dict[str, str]]
    tool_call_count: int  # guard against infinite loops

    # Safety
    guardrails_enabled: bool
    input_blocked: bool
    output_blocked: bool
    safety_violations: list[dict[str, str]]

    # Metrics for this turn
    metrics: dict[str, Any]


# ---------------------------------------------------------------------------
# Maximum tool calls per turn to prevent infinite loops
# ---------------------------------------------------------------------------
MAX_TOOL_CALLS_PER_TURN = 5


# ---------------------------------------------------------------------------
# Node implementations
# ---------------------------------------------------------------------------

def input_guardrail_node(
    state: AgentState,
    safety_checker: SafetyChecker,
) -> dict:
    """Check user input against safety guardrails."""
    result: SafetyResult = safety_checker.check_input(state["user_message"])

    updates: dict[str, Any] = {
        "input_blocked": not result.is_safe,
        "safety_violations": list(state.get("safety_violations", [])),
    }

    if not result.is_safe:
        updates["safety_violations"].append({
            "type": result.violation_type,
            "details": result.details,
            "direction": "input",
            "text": state["user_message"][:200],
        })
        updates["assistant_response"] = REFUSAL_RESPONSE
        logger.warning(
            "Input blocked: %s — %s", result.violation_type, result.details
        )

    return updates


def build_context_node(
    state: AgentState,
    memory: MemoryManager,
) -> dict:
    """Load conversation summary and recent messages from memory."""
    summary, recent = memory.get_context(state["session_id"])
    return {
        "summary": summary,
        "recent_messages": recent,
    }


def agent_brain_node(
    state: AgentState,
    model: BaseModelBackend,
    tool_registry: ToolRegistry,
) -> dict:
    """Invoke the model and parse its response for content / tool calls."""
    start_time = time.time()

    # --- Build the full message list for the model ---
    tool_defs = tool_registry.get_tool_definitions()
    tool_desc_text = TOOL_DESCRIPTIONS
    
    from datetime import datetime
    current_dt = datetime.now().strftime("%Y-%m-%d %I:%M %p")
    
    system = SYSTEM_PROMPT.format(
        tool_descriptions=tool_desc_text,
        current_datetime=current_dt
    )

    messages: list[dict[str, str]] = []

    # Inject running summary as a system-level context note
    summary = state.get("summary", "")
    if summary:
        system += f"\n\nConversation summary so far:\n{summary}"

    # Add recent conversation window
    for msg in state.get("recent_messages", []):
        messages.append(msg)

    # If we are in a tool-calling loop, append prior tool results
    for tr in state.get("tool_results", []):
        messages.append({"role": "assistant", "content": tr.get("call", "")})
        messages.append({"role": "user", "content": f"Tool result: {tr['result']}"})

    # Current user message (only on first iteration, not during tool loops)
    if not state.get("tool_results"):
        messages.append({"role": "user", "content": state["user_message"]})

    # --- Call the model ---
    response: ModelResponse = model.generate(
        messages=messages,
        tools=tool_defs,
        system_prompt=system,
    )

    elapsed_ms = (time.time() - start_time) * 1000

    # --- Build metrics ---
    metrics = dict(state.get("metrics", {}))
    metrics["input_tokens"] = metrics.get("input_tokens", 0) + response.input_tokens
    metrics["output_tokens"] = metrics.get("output_tokens", 0) + response.output_tokens
    metrics["latency_ms"] = metrics.get("latency_ms", 0) + elapsed_ms
    metrics["model_name"] = response.model_name or model.get_model_name()

    updates: dict[str, Any] = {"metrics": metrics}

    if response.tool_calls:
        updates["tool_calls"] = [
            {"name": tc.name, "arguments": tc.arguments} for tc in response.tool_calls
        ]
        # Keep the textual content (if any) so we can show it later
        if response.content.strip():
            updates["assistant_response"] = response.content.strip()
    else:
        updates["assistant_response"] = response.content.strip() or "(No response generated)"
        updates["tool_calls"] = []

    return updates


def tool_executor_node(
    state: AgentState,
    tool_registry: ToolRegistry,
) -> dict:
    """Execute pending tool calls and collect results."""
    results: list[dict[str, str]] = list(state.get("tool_results", []))
    session_id = state["session_id"]

    for tc in state.get("tool_calls", []):
        tool_name = tc["name"]
        tool_args = tc.get("arguments", {})
        try:
            result_text = tool_registry.execute_tool(session_id, tool_name, tool_args)
        except Exception as e:
            result_text = f"Error executing tool '{tool_name}': {e}"
            logger.error("Tool execution error: %s", e)

        results.append({
            "call": f'<tool_call>{json.dumps({"name": tool_name, "arguments": tool_args})}</tool_call>',
            "result": result_text,
        })

    return {
        "tool_results": results,
        "tool_calls": [],  # Clear pending calls
        "tool_call_count": state.get("tool_call_count", 0) + len(state.get("tool_calls", [])),
    }


def output_guardrail_node(
    state: AgentState,
    safety_checker: SafetyChecker,
) -> dict:
    """Check the assistant's response against output guardrails."""
    response = state.get("assistant_response", "")
    result: SafetyResult = safety_checker.check_output(response)

    updates: dict[str, Any] = {
        "output_blocked": not result.is_safe,
        "safety_violations": list(state.get("safety_violations", [])),
    }

    if not result.is_safe:
        updates["safety_violations"].append({
            "type": result.violation_type,
            "details": result.details,
            "direction": "output",
            "text": response[:200],
        })
        updates["assistant_response"] = OUTPUT_BLOCKED_RESPONSE
        logger.warning(
            "Output blocked: %s — %s", result.violation_type, result.details
        )

    return updates


def memory_update_node(
    state: AgentState,
    memory: MemoryManager,
    model: BaseModelBackend,
) -> dict:
    """Persist the turn to memory and compress if needed."""
    sid = state["session_id"]

    assistant_text = state.get("assistant_response", "")
    
    # Crucial Fix: Embed tool calls and results into the assistant's memory 
    # so it remembers its past tool executions in multi-turn conversations!
    tool_results = state.get("tool_results", [])
    if tool_results:
        tools_history = "\n".join(
            f"{tr['call']}\n<tool_result>{tr['result']}</tool_result>" for tr in tool_results
        )
        if assistant_text:
            assistant_text = f"{tools_history}\n\n{assistant_text}"
        else:
            assistant_text = tools_history

    # Store the user message and assistant response
    memory.add_message(sid, "user", state["user_message"])
    memory.add_message(sid, "assistant", assistant_text)

    # Check if we need to compress older messages into a summary
    if memory.should_summarize(sid):
        old_messages = memory.get_messages_to_summarize(sid)
        if old_messages:
            current_summary = memory.get_summary(sid)
            new_text = "\n".join(
                f"{m['role'].upper()}: {m['content']}" for m in old_messages
            )
            summary_prompt_text = SUMMARY_PROMPT.format(
                current_summary=current_summary or "(none)",
                new_messages=new_text,
            )
            try:
                summary_response = model.generate(
                    messages=[{"role": "user", "content": summary_prompt_text}],
                    system_prompt="You are a concise summariser. Output only the summary.",
                )
                memory.update_summary(sid, summary_response.content.strip())
                memory.delete_oldest_messages(sid, len(old_messages))
            except Exception as e:
                logger.error("Summary generation failed: %s", e)

    return {}


# ---------------------------------------------------------------------------
# Conditional edge helpers
# ---------------------------------------------------------------------------

def should_continue_after_input_guard(state: AgentState) -> str:
    """Route after input guardrail: blocked → end, clean → context."""
    return "end" if state.get("input_blocked") else "build_context"


def should_continue_after_brain(state: AgentState) -> str:
    """Route after agent brain: tool calls → executor, else → output guard."""
    if state.get("tool_calls") and state.get("tool_call_count", 0) < MAX_TOOL_CALLS_PER_TURN:
        return "tool_executor"
    return "output_guardrail"


# ---------------------------------------------------------------------------
# Graph builder
# ---------------------------------------------------------------------------

def build_agent_graph(
    model: BaseModelBackend,
    memory: MemoryManager,
    tool_registry: ToolRegistry,
    safety_checker: SafetyChecker,
    obs_logger: ObservabilityLogger,
) -> StateGraph:
    """Construct the LangGraph StateGraph for the assistant.

    Returns a *compiled* graph that can be invoked with an AgentState dict.
    """
    graph = StateGraph(AgentState)

    # --- Register nodes (wrap closures to inject dependencies) ---
    graph.add_node(
        "input_guardrail",
        lambda s: input_guardrail_node(s, safety_checker),
    )
    graph.add_node(
        "build_context",
        lambda s: build_context_node(s, memory),
    )
    graph.add_node(
        "agent_brain",
        lambda s: agent_brain_node(s, model, tool_registry),
    )
    graph.add_node(
        "tool_executor",
        lambda s: tool_executor_node(s, tool_registry),
    )
    graph.add_node(
        "output_guardrail",
        lambda s: output_guardrail_node(s, safety_checker),
    )
    graph.add_node(
        "memory_update",
        lambda s: memory_update_node(s, memory, model),
    )

    # --- Edges ---
    graph.set_entry_point("input_guardrail")

    graph.add_conditional_edges(
        "input_guardrail",
        should_continue_after_input_guard,
        {"end": END, "build_context": "build_context"},
    )

    graph.add_edge("build_context", "agent_brain")

    graph.add_conditional_edges(
        "agent_brain",
        should_continue_after_brain,
        {"tool_executor": "tool_executor", "output_guardrail": "output_guardrail"},
    )

    graph.add_edge("tool_executor", "agent_brain")  # Loop back after tool execution
    graph.add_edge("output_guardrail", "memory_update")
    graph.add_edge("memory_update", END)

    return graph.compile()


# ---------------------------------------------------------------------------
# High-level session runner
# ---------------------------------------------------------------------------

class AssistantRunner:
    """Manages a model-locked assistant session with full pipeline."""

    def __init__(
        self,
        model: BaseModelBackend,
        model_type: str,
        memory: MemoryManager,
        tool_registry: ToolRegistry,
        safety_checker: SafetyChecker,
        obs_logger: ObservabilityLogger,
    ) -> None:
        self.model = model
        self.model_type = model_type
        self.memory = memory
        self.tool_registry = tool_registry
        self.safety_checker = safety_checker
        self.obs_logger = obs_logger
        self.graph = build_agent_graph(
            model, memory, tool_registry, safety_checker, obs_logger
        )

    def create_session(self, session_id: str | None = None) -> str:
        """Create a new conversation session, returns session_id."""
        sid = session_id or str(uuid.uuid4())
        self.memory.create_session(sid, self.model_type)
        return sid

    def chat(
        self,
        session_id: str,
        user_message: str,
        guardrails_enabled: bool = True,
    ) -> dict[str, Any]:
        """Process a single user message through the full agent pipeline.

        Returns a dict with:
        - response: str — the assistant's final response
        - metrics: dict — latency, tokens, cost, etc.
        - safety_violations: list — any guardrail violations
        - tool_calls: list — tool calls made during this turn
        """
        self.safety_checker.enabled = guardrails_enabled

        start_time = time.time()

        initial_state: AgentState = {
            "session_id": session_id,
            "model_type": self.model_type,
            "user_message": user_message,
            "assistant_response": "",
            "summary": "",
            "recent_messages": [],
            "tool_calls": [],
            "tool_results": [],
            "tool_call_count": 0,
            "guardrails_enabled": guardrails_enabled,
            "input_blocked": False,
            "output_blocked": False,
            "safety_violations": [],
            "metrics": {},
        }

        # Run the graph
        final_state = self.graph.invoke(initial_state)

        total_elapsed = (time.time() - start_time) * 1000
        metrics = final_state.get("metrics", {})
        metrics["total_latency_ms"] = total_elapsed
        metrics["model_type"] = self.model_type

        # Compute cost estimate
        cost = self.model.estimate_cost(
            metrics.get("input_tokens", 0),
            metrics.get("output_tokens", 0),
            metrics.get("total_latency_ms", 0.0),
        )
        metrics["estimated_cost_usd"] = cost

        # Compute tokens/sec
        output_tokens = metrics.get("output_tokens", 0)
        latency_s = metrics.get("latency_ms", 1) / 1000
        metrics["tokens_per_sec"] = round(output_tokens / max(latency_s, 0.001), 2)

        # Log to observability
        tool_calls_made = final_state.get("tool_results", [])
        violations = final_state.get("safety_violations", [])
        try:
            self.obs_logger.log_request(
                session_id=session_id,
                model_type=self.model_type,
                user_prompt=user_message,
                assistant_response=final_state.get("assistant_response", ""),
                input_tokens=metrics.get("input_tokens", 0),
                output_tokens=metrics.get("output_tokens", 0),
                latency_ms=total_elapsed,
                estimated_cost_usd=cost,
                tool_calls=tool_calls_made,
                safety_violations=violations,
                guardrails_enabled=guardrails_enabled,
            )
        except Exception as e:
            logger.error("Failed to log request: %s", e)

        return {
            "response": final_state.get("assistant_response", ""),
            "metrics": metrics,
            "safety_violations": violations,
            "tool_calls": tool_calls_made,
        }
