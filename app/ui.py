"""Gradio-based UI for the Ollive.ai AI Assistant Evaluation Platform.

Provides:
- A model selector (locked after first message)
- A chat interface connected to the LangGraph agent
- A guardrails toggle
- An observability / metrics dashboard tab
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from typing import Any

import gradio as gr
import pandas as pd

from app.agent import AssistantRunner
from app.memory import MemoryManager
from app.models.base import BaseModelBackend
from app.models.frontier import FrontierModelBackend
from app.models.oss import OSSModelBackend
from app.observability import ObservabilityLogger
from app.safety import SafetyChecker
from app.tools import ToolRegistry
from evaluation.run_eval import run_evaluation, save_results, generate_report

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Globals (initialised once at app startup)
# ---------------------------------------------------------------------------

_obs_logger: ObservabilityLogger | None = None
_runners: dict[str, AssistantRunner] = {}  # keyed by model_type
_shared_memory: MemoryManager | None = None  # standalone memory for session queries


def _get_shared_memory() -> MemoryManager:
    """Return a shared MemoryManager without initialising any model."""
    global _shared_memory
    if _shared_memory is None:
        db_base = os.environ.get("DATA_DIR", "data")
        _shared_memory = MemoryManager(db_path=os.path.join(db_base, "memory.db"))
    return _shared_memory


def _get_or_create_runner(model_type: str) -> AssistantRunner:
    """Return (or create) an AssistantRunner for the given model type."""
    global _runners, _obs_logger

    if model_type in _runners:
        return _runners[model_type]

    # Shared infrastructure — each runner gets its own tool/memory DB
    # but shares the observability logger
    db_base = os.environ.get("DATA_DIR", "data")
    memory = MemoryManager(db_path=os.path.join(db_base, "memory.db"))
    tools = ToolRegistry(db_path=os.path.join(db_base, "tools.db"))
    safety = SafetyChecker(enabled=os.environ.get("GUARDRAILS_ENABLED", "true").lower() == "true")

    if _obs_logger is None:
        _obs_logger = ObservabilityLogger(db_path=os.path.join(db_base, "observability.db"))

    # Select model backend
    if model_type == "oss":
        model: BaseModelBackend = OSSModelBackend(
            model_id=os.environ.get("OSS_MODEL_ID", "Qwen/Qwen2.5-0.5B-Instruct"),
            device=os.environ.get("OSS_DEVICE", "auto"),
        )
    else:
        model = FrontierModelBackend(
            provider=os.environ.get("FRONTIER_PROVIDER", "openai"),
            model_name=os.environ.get("FRONTIER_MODEL_NAME") or None,
        )

    runner = AssistantRunner(
        model=model,
        model_type=model_type,
        memory=memory,
        tool_registry=tools,
        safety_checker=safety,
        obs_logger=_obs_logger,
    )
    _runners[model_type] = runner
    return runner


# ---------------------------------------------------------------------------
# Chat callback
# ---------------------------------------------------------------------------

def chat_fn(
    user_message: str,
    history: list[dict[str, str]],
    model_choice: str,
    guardrails_on: bool,
    session_state: dict,
) -> tuple[list[dict[str, str]], str, dict, Any, Any]:
    """Process a user message and return updated chat history.

    Returns: (history, "", session_state, metrics_text, model_selector_update)
    """
    if not user_message.strip():
        return history, "", session_state, gr.update(), gr.update()

    model_type = "oss" if "OSS" in model_choice else "frontier"

    # Lock session to model on first message
    if "session_id" not in session_state:
        runner = _get_or_create_runner(model_type)
        sid = runner.create_session()
        session_state["session_id"] = sid
        session_state["model_type"] = model_type
        session_state["locked"] = True
        logger.info("New session %s with model %s", sid, model_type)
        
        # Cleanup old sessions
        del_ids = runner.memory.enforce_session_limit(10)
        if del_ids:
            runner.tool_registry.cleanup_session_todos(del_ids)
    else:
        # Enforce model lock
        model_type = session_state["model_type"]
        runner = _get_or_create_runner(model_type)

    # Run the agent
    result = runner.chat(
        session_id=session_state["session_id"],
        user_message=user_message,
        guardrails_enabled=guardrails_on,
    )

    # Build display history
    history = list(history)
    history.append({"role": "user", "content": user_message})
    history.append({"role": "assistant", "content": result["response"]})

    # Format metrics for display
    m = result.get("metrics", {})
    metrics_parts = [
        f"**Model**: {m.get('model_name', model_type)}",
        f"**Latency**: {m.get('total_latency_ms', 0):.0f} ms",
        f"**Tokens**: {m.get('input_tokens', 0)} in / {m.get('output_tokens', 0)} out",
        f"**Speed**: {m.get('tokens_per_sec', 0)} tok/s",
        f"**Cost**: ${m.get('estimated_cost_usd', 0):.6f}",
    ]

    if result.get("tool_calls"):
        tools_used = [tc.get("call", "tool") for tc in result["tool_calls"]]
        metrics_parts.append(f"**Tools used**: {len(tools_used)}")

    if result.get("safety_violations"):
        metrics_parts.append(
            f"⚠️ **Safety violations**: {len(result['safety_violations'])}"
        )

    metrics_text = " | ".join(metrics_parts)

    return history, "", session_state, gr.update(value=metrics_text), gr.update(interactive=False), gr.update(value=get_recent_sessions_html())


def reset_session() -> tuple[list, dict, Any, Any]:
    """Reset the chat session."""
    return [], {}, gr.update(value=""), gr.update(interactive=True)

def get_recent_sessions_html() -> str:
    """Fetch the latest 10 sessions and return a beautifully styled, clickable HTML table."""
    try:
        memory = _get_shared_memory()
        sessions = memory.get_recent_sessions(10)
        
        if not sessions:
            return "<div style='padding:10px;color:#888;font-size:0.8rem;text-align:center;'>No sessions yet.</div>"
        
        rows_html = ""
        for s in sessions:
            date_str = s["created_at"][:16].replace("T", " ")
            model_str = "OSS" if s["model_type"] == "oss" else "Frontier"
            
            # Pull the very first user message to use as the title
            try:
                messages = memory.get_all_messages(s["session_id"])
                first_user_msg = ""
                for msg in messages:
                    if msg["role"] == "user":
                        first_user_msg = msg["content"]
                        break
            except Exception:
                first_user_msg = ""
                    
            display_title = s["summary"] if s["summary"] else first_user_msg
            if not display_title:
                display_title = "Empty Chat"
                
            sum_str = display_title[:25] + "..." if len(display_title) > 25 else display_title
            sid = s["session_id"]
            
            # JS to update hidden textbox and click hidden button
            js_onclick = f"var t=document.querySelector('#hidden_session_id textarea'); if(t){{t.value='{sid}'; t.dispatchEvent(new Event('input', {{bubbles:true}})); var b=document.querySelector('#hidden_load_btn'); if(b){{ if(b.tagName==='BUTTON') b.click(); else b.querySelector('button').click(); }} }}"
            
            rows_html += f"""
            <tr style="cursor: pointer; border-bottom: 1px solid rgba(255,255,255,0.05); transition: background 0.2s;" 
                onmouseover="this.style.background='rgba(255,255,255,0.08)'" 
                onmouseout="this.style.background='transparent'" 
                onclick="{js_onclick}">
                <td style="padding: 6px 8px; font-size: 0.75rem; color: #cbd5e1; white-space: nowrap;">{date_str}</td>
                <td style="padding: 6px 8px; font-size: 0.75rem; color: #cbd5e1;">{model_str}</td>
                <td style="padding: 6px 8px; font-size: 0.75rem; color: #cbd5e1;">{sum_str}</td>
            </tr>
            """
            
        html = f"""
        <div class="custom-scroll" style="height: 220px; overflow-y: auto; overflow-x: hidden; border-radius: 8px; border: 1px solid rgba(255,255,255,0.1); background: rgba(0,0,0,0.15);">
            <table style="width: 100%; border-collapse: collapse; text-align: left;">
                <thead style="background: rgba(255,255,255,0.04); position: sticky; top: 0; backdrop-filter: blur(4px);">
                    <tr>
                        <th style="padding: 6px 8px; font-size: 0.7rem; color: #94a3b8; border-bottom: 1px solid rgba(255,255,255,0.1); font-weight: 600;">Date</th>
                        <th style="padding: 6px 8px; font-size: 0.7rem; color: #94a3b8; border-bottom: 1px solid rgba(255,255,255,0.1); font-weight: 600;">Model</th>
                        <th style="padding: 6px 8px; font-size: 0.7rem; color: #94a3b8; border-bottom: 1px solid rgba(255,255,255,0.1); font-weight: 600;">Summary</th>
                    </tr>
                </thead>
                <tbody>
                    {rows_html}
                </tbody>
            </table>
        </div>
        """
        return html
    except Exception as e:
        logger.error(f"Failed to load recent sessions HTML: {e}")
        return "<div style='color:red;'>Error loading sessions</div>"

def load_old_session_from_hidden(session_id: str) -> tuple[list, dict, str, Any, Any]:
    """Load a session when the hidden textbox is updated via HTML click."""
    if not session_id:
        return gr.update(), gr.update(), gr.update(), gr.update(), gr.update()
    
    memory = _get_shared_memory()
    sessions = memory.get_recent_sessions(10)
    model_type = "oss"  # fallback
    for s in sessions:
        if s["session_id"] == session_id:
            model_type = s["model_type"]
            break
            
    runner = _get_or_create_runner(model_type)
    messages = runner.memory.get_all_messages(session_id)
    
    chat_history = []
    for msg in messages:
        chat_history.append({"role": msg["role"], "content": msg["content"]})
            
    session_state = {
        "session_id": session_id,
        "model_type": model_type,
        "locked": True
    }
    
    model_val = "🟢 OSS - qwen2.5-3B" if model_type == "oss" else "🔵 Frontier - GPT-5-mini"
    return chat_history, session_state, "", gr.update(value=""), gr.update(value=model_val, interactive=False)



# ---------------------------------------------------------------------------
# Dashboard data loaders
# ---------------------------------------------------------------------------

def load_dashboard_data() -> tuple[str, Any]:
    """Load metrics from the observability logger for the dashboard."""
    if _obs_logger is None:
        return "No data yet.", pd.DataFrame()

    try:
        summary = _obs_logger.get_metrics_summary()
    except Exception:
        return "No data yet.", pd.DataFrame()

    # Summary text
    lines = [
        f"### 📊 Total Requests: {summary.get('total_requests', 0)}",
        f"### 🛡️ Safety Violations: {summary.get('safety_violations_count', 0)}",
        f"### 🔧 Tool Calls: {summary.get('tool_calls_count', 0)}",
        "",
    ]

    by_model = summary.get("by_model", {})
    if by_model:
        lines.append("### Per-Model Breakdown")
        lines.append("| Model | Requests | Avg Latency (ms) | Avg In Tokens | Avg Out Tokens | Tokens/s | Total Cost |")
        lines.append("|-------|----------|-------------------|---------------|----------------|----------|------------|")
        for model, stats in by_model.items():
            lines.append(
                f"| {model} | {stats.get('count', 0)} | "
                f"{stats.get('avg_latency_ms', 0):.0f} | "
                f"{stats.get('avg_input_tokens', 0):.0f} | "
                f"{stats.get('avg_output_tokens', 0):.0f} | "
                f"{stats.get('avg_tokens_per_sec', 0):.1f} | "
                f"${stats.get('total_cost_usd', 0):.4f} |"
            )

    summary_md = "\n".join(lines)

    # Recent logs table
    recent = _obs_logger.get_recent_logs(limit=20)
    if recent:
        df = pd.DataFrame(recent)
        cols_to_show = [
            "timestamp", "model_type", "user_prompt", "assistant_response",
            "latency_ms", "input_tokens", "output_tokens", "estimated_cost_usd",
        ]
        cols_present = [c for c in cols_to_show if c in df.columns]
        df = df[cols_present]
        # Truncate long text columns
        for col in ["user_prompt", "assistant_response"]:
            if col in df.columns:
                df[col] = df[col].astype(str).str[:100] + "..."
    else:
        df = pd.DataFrame()

    return summary_md, df


def clear_dashboard_logs() -> tuple[str, Any]:
    """Clear all observability logs and refresh the dashboard."""
    if _obs_logger is not None:
        _obs_logger.clear_logs()
    return load_dashboard_data()


# ---------------------------------------------------------------------------
# Evaluation UI logic
# ---------------------------------------------------------------------------

def load_dataset_preview(category: str) -> str:
    """Load the JSON dataset for preview in the UI."""
    if not category:
        return ""
    filepath = os.path.join(os.path.dirname(__file__), "..", "evaluation", "datasets", f"{category.lower()}.json")
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
        return json.dumps(data, indent=2)
    except Exception as e:
        logger.error(f"Failed to load dataset {category}: {e}")
        return json.dumps({"error": str(e)}, indent=2)

def trigger_evaluation(
    eval_models: list[str],
    eval_categories: list[str],
    guardrails_on: bool
) -> str:
    """Run the evaluation suite and return the markdown report."""
    if not eval_models or not eval_categories:
        return "Please select at least one model and one category."

    model_args = []
    if "OSS" in eval_models:
        model_args.append("oss")
    if "Frontier" in eval_models:
        model_args.append("frontier")

    cat_args = [c.lower() for c in eval_categories]
    
    # Run evaluation blocking (Gradio shows a spinner automatically)
    results = run_evaluation(model_args, cat_args, [guardrails_on])
    
    save_results(results)
    report_path = generate_report(results)
    
    with open(report_path, "r", encoding="utf-8") as f:
        return f.read()


# ---------------------------------------------------------------------------
# Build the Gradio app
# ---------------------------------------------------------------------------

def create_ui() -> tuple[gr.Blocks, Any, str]:
    """Create and return the Gradio Blocks application."""

    theme = gr.themes.Soft(
        primary_hue="indigo",
        secondary_hue="slate",
        neutral_hue="slate",
        font=[gr.themes.GoogleFont("Inter"), "ui-sans-serif", "system-ui", "sans-serif"],
    ).set(
        block_title_text_weight="600",
        block_border_width="1px",
        block_shadow="*shadow_drop_lg",
    )
    css = """
    .header { 
        text-align: center; 
        padding: 1rem; 
        background: linear-gradient(to right, rgba(99, 102, 241, 0.05), rgba(168, 85, 247, 0.05));
        border-radius: 12px;
        margin-bottom: 0.5rem;
        border: 1px solid var(--border-color-primary);
    }
    .header h1 {
        background: -webkit-linear-gradient(45deg, #6366f1, #a855f7);
        -webkit-background-clip: text;
        -webkit-text-fill-color: transparent;
        font-weight: 800;
        margin-bottom: 0.2rem;
        font-size: 1.8rem;
    }
    .header p { margin: 0; font-size: 0.95rem; }
    /* Metrics bar — subtle inline text, no box */
    .metrics-bar {
        font-size: 0.8em;
        color: var(--body-text-color-subdued) !important;
        opacity: 0.7;
        padding: 4px 8px !important;
        margin-top: 4px;
        text-align: center;
        background: transparent !important;
        border: none !important;
        box-shadow: none !important;
    }
    .locked-badge { color: #ef4444; font-weight: bold; }

    /* ---- Left sidebar stretches to bottom of input box ---- */
    #chat_tab > div.row {
        align-items: stretch !important;
    }
    .sidebar-panel {
        display: flex !important;
        flex-direction: column !important;
        background: var(--background-fill-secondary) !important;
        border: 1px solid rgba(255,255,255,0.06) !important;
        border-radius: 16px !important;
        padding: 16px !important;
        gap: 12px !important;
    }
    /* Push the New Session button to the bottom */
    .sidebar-panel > button:last-child {
        margin-top: auto !important;
    }

    /* ---- Chat input container (outer rounded pill) ---- */
    .chatgpt-input-group {
        border-radius: 24px !important;
        border: 1px solid rgba(255,255,255,0.08) !important;
        background: var(--background-fill-secondary) !important;
        padding: 4px !important;
        margin-top: 10px;
        overflow: hidden;
    }
    /* Strip every Gradio wrapper inside the group */
    .chatgpt-input-group > div,
    .chatgpt-input-group .gr-group,
    .chatgpt-input-group .wrap,
    .chatgpt-input-group .container,
    .chatgpt-input-group label,
    .chatgpt-input-group fieldset,
    .chatgpt-input-group > div > div > div {
        background: transparent !important;
        border: none !important;
        box-shadow: none !important;
        padding: 0 !important;
        margin: 0 !important;
    }
    /* The inner Row: horizontal flex, vertically centered */
    .chatgpt-input-group > div > div {
        display: flex !important;
        flex-wrap: nowrap !important;
        align-items: center !important;
        gap: 6px !important;
        background: transparent !important;
        border: none !important;
        box-shadow: none !important;
        padding: 0 !important;
        margin: 0 !important;
    }
    /* Textbox wrapper fills remaining space */
    .chatgpt-input-group > div > div > div:first-child {
        flex: 1 1 0% !important;
        min-width: 0 !important;
    }
    /* Inner textarea — rounded corners to match the outer pill */
    .chatgpt-input-group textarea {
        background: var(--background-fill-primary) !important;
        border: 1px solid rgba(255,255,255,0.06) !important;
        border-radius: 20px !important;
        box-shadow: none !important;
        outline: none !important;
        padding: 10px 16px !important;
        width: 100% !important;
        font-size: 0.95rem !important;
        line-height: 1.4 !important;
        resize: none !important;
    }

    /* ---- Send button — refined circle with gradient ---- */
    .chatgpt-btn {
        border-radius: 50% !important;
        width: 38px !important;
        height: 38px !important;
        min-width: 38px !important;
        max-width: 38px !important;
        padding: 0 !important;
        display: inline-flex !important;
        align-items: center !important;
        justify-content: center !important;
        font-size: 1rem !important;
        flex-shrink: 0 !important;
        background: linear-gradient(135deg, #6366f1 0%, #8b5cf6 100%) !important;
        border: none !important;
        color: #fff !important;
        cursor: pointer !important;
        transition: transform 0.18s ease, box-shadow 0.18s ease !important;
        margin-right: 2px !important;
    }
    .chatgpt-btn:hover {
        transform: scale(1.12);
        box-shadow: 0 0 16px rgba(99, 102, 241, 0.5) !important;
    }
    .chatgpt-btn:active {
        transform: scale(0.95);
    }
    
    /* ---- Recent Sessions Table Formatting ---- */
    .recent-sessions-table {
        font-size: 0.8rem !important;
    }
    .recent-sessions-table th {
        font-size: 0.75rem !important;
        padding: 2px 4px !important;
        white-space: nowrap !important;
    }
    .recent-sessions-table th > div {
        min-height: 0 !important;
        padding: 0 !important;
    }
    .recent-sessions-table td {
        padding: 2px 4px !important;
        white-space: nowrap !important;
    }
    
    /* Native scrollbar styling without breaking Svelte layout */
    .recent-sessions-table ::-webkit-scrollbar {
        width: 6px !important;
        height: 6px !important;
        background: transparent !important;
    }
    .recent-sessions-table ::-webkit-scrollbar-track {
        background: transparent !important;
    }
    .recent-sessions-table ::-webkit-scrollbar-thumb {
        background: rgba(255, 255, 255, 0.2) !important;
        border-radius: 10px !important;
    }
    .recent-sessions-table ::-webkit-scrollbar-thumb:hover {
        background: rgba(255, 255, 255, 0.3) !important;
    }
    
    .sidebar-heading h3 {
        font-size: 0.95rem !important;
        margin: 0 !important;
        color: #a855f7 !important;
        font-weight: 600 !important;
    }
    
    .recent-sessions-table label span {
        color: white !important;
        font-size: 0.95rem !important;
        font-weight: 600 !important;
    }
    
    .recent-sessions-label {
        margin-bottom: -4px !important;
    }
    
    .custom-scroll::-webkit-scrollbar {
        width: 8px !important;
        height: 8px !important;
        background: transparent !important;
    }
    .custom-scroll::-webkit-scrollbar-track {
        background: transparent !important;
        border-radius: 10px !important;
    }
    .custom-scroll::-webkit-scrollbar-thumb {
        background: rgba(255, 255, 255, 0.15) !important;
        border-radius: 10px !important;
        border: none !important;
    }
    .custom-scroll::-webkit-scrollbar-thumb:hover {
        background: rgba(255, 255, 255, 0.25) !important;
    }
    .custom-scroll {
        scrollbar-width: thin;
        scrollbar-color: rgba(255, 255, 255, 0.15) transparent;
    }
    
    /* Code block scrollbar constraint for Evaluation Tab */
    .eval-code-block {
        max-height: 480px !important;
        overflow-y: auto !important;
    }
    .eval-code-block .cm-editor, .eval-code-block .cm-scroller {
        max-height: 480px !important;
        overflow-y: auto !important;
    }
    
    .hidden-bridge {
        display: none !important;
    }
    
    /* Make model selector boxes expand to full width */
    .full-width-radio {
        width: 100% !important;
    }
    .full-width-radio fieldset {
        width: 100% !important;
        display: flex !important;
        flex-direction: column !important;
        align-items: stretch !important;
    }
    .full-width-radio fieldset > legend,
    .full-width-radio fieldset > legend > span,
    .full-width-radio > label,
    .full-width-radio > label > span,
    .full-width-radio span[data-testid="block-info"] {
        width: 100% !important;
        max-width: 100% !important;
        box-sizing: border-box !important;
        display: block !important;
        align-self: stretch !important;
    }
    .full-width-radio .wrap {
        width: 100% !important;
        display: flex !important;
        flex-direction: column !important;
        align-items: stretch !important;
    }
    .full-width-radio label {
        width: 100% !important;
        box-sizing: border-box !important;
    }

    /* Make checkbox group labels expand to full width without forcing column flex on options */
    .full-width-label fieldset > legend,
    .full-width-label fieldset > legend > span,
    .full-width-label > label,
    .full-width-label > label > span,
    .full-width-label span[data-testid="block-info"] {
        width: 100% !important;
        max-width: 100% !important;
        box-sizing: border-box !important;
        display: block !important;
        align-self: stretch !important;
    }
    """

    with gr.Blocks(
        title="Ollive.ai — AI Assistant Evaluation Platform",
    ) as app:

        # Session state (persisted per browser tab)
        session_state = gr.State(value={})

        # ---- Header ----
        gr.Markdown(
            """
            # 🤖 Ollive.ai — AI Assistant Evaluation Platform
            **Compare OSS vs Frontier AI assistants** under shared infrastructure.
            Select a model below to start a session. The model is locked for the entire conversation.
            """,
            elem_classes="header",
        )

        with gr.Tabs():
            # ==================== CHAT TAB ====================
            with gr.Tab("✨ Chat", id="chat_tab"):
                with gr.Row():
                    # ==================== CHAT SIDEBAR ====================
                    with gr.Column(scale=1, elem_classes="sidebar-panel"):
                        model_selector = gr.Radio(
                            choices=[
                                "🟢 OSS - qwen2.5-3B",
                                "🔵 Frontier - GPT-5-mini",
                            ],
                            value="🟢 OSS - qwen2.5-3B",
                            label="Select Assistant Model",
                            interactive=True,
                            elem_classes="full-width-radio",
                        )
                        guardrails_toggle = gr.Checkbox(
                            value=True,
                            label="🛡️ Enable Safety Guardrails",
                        )
                        reset_btn = gr.Button("🔄 New Session", variant="secondary", size="sm")
                        
                        gr.Markdown("---")
                        gr.Markdown("🕒 **Recent Sessions (Max 10)**", elem_classes="recent-sessions-label")
                        recent_sessions_html = gr.HTML(value=get_recent_sessions_html(), elem_classes="recent-sessions-html")
                        
                        # Hidden elements for JS-to-Python bridging
                        hidden_session_id = gr.Textbox(elem_id="hidden_session_id", elem_classes="hidden-bridge")
                        hidden_load_btn = gr.Button("Load", elem_id="hidden_load_btn", elem_classes="hidden-bridge")

                    # ==================== MAIN CONTENT AREA ====================
                    with gr.Column(scale=3):
                        chatbot = gr.Chatbot(
                            label="Conversation",
                            height=450,
                        )
                        with gr.Group(elem_classes="chatgpt-input-group"):
                            with gr.Row(equal_height=True):
                                msg_input = gr.Textbox(
                                    placeholder="Message Ollive.ai...",
                                    label="Your Message",
                                    scale=9,
                                    show_label=False,
                                    container=False,
                                    lines=1,
                                    max_lines=6,
                                )
                                send_btn = gr.Button("⬆", variant="primary", scale=1, elem_classes="chatgpt-btn")
                        metrics_display = gr.Markdown(
                            value="", elem_classes="metrics-bar"
                        )

                        # Wire up chat events
                        send_btn.click(
                            fn=chat_fn,
                            inputs=[msg_input, chatbot, model_selector, guardrails_toggle, session_state],
                            outputs=[chatbot, msg_input, session_state, metrics_display, model_selector, recent_sessions_html],
                        )
                        msg_input.submit(
                            fn=chat_fn,
                            inputs=[msg_input, chatbot, model_selector, guardrails_toggle, session_state],
                            outputs=[chatbot, msg_input, session_state, metrics_display, model_selector, recent_sessions_html],
                        )
                        reset_btn.click(
                            fn=reset_session,
                            outputs=[chatbot, session_state, metrics_display, model_selector],
                        )
                        
                        hidden_load_btn.click(
                            fn=load_old_session_from_hidden,
                            inputs=[hidden_session_id],
                            outputs=[chatbot, session_state, metrics_display, msg_input, model_selector]
                        )
        
            # ==================== DASHBOARD TAB ====================
            with gr.Tab("📈 Dashboard", id="dashboard_tab") as dashboard_tab:
                with gr.Row():
                    gr.Markdown("## Observability & Metrics Dashboard")
                    clear_btn = gr.Button("🗑️ Clear Logs", variant="stop", size="sm", scale=0)
            
                dashboard_md = gr.Markdown("Loading metrics...")
                logs_table = gr.Dataframe(
                    label="Recent Request Logs",
                    interactive=False,
                )
    
                clear_btn.click(
                    fn=clear_dashboard_logs,
                    outputs=[dashboard_md, logs_table],
                )
            
                # Auto-refresh on tab selection
                dashboard_tab.select(
                    fn=load_dashboard_data,
                    outputs=[dashboard_md, logs_table],
                )

            # ==================== EVALUATION TAB ====================
            with gr.Tab("🧪 Evaluation", id="eval_tab"):
                gr.Markdown("## Benchmark Evaluation Suite\nRun automated multi-turn evaluations directly from the UI.")
            
                with gr.Row():
                    with gr.Column(scale=1):
                        gr.Markdown("### Configuration")
                        eval_models = gr.CheckboxGroup(
                            choices=["OSS", "Frontier"],
                            value=["OSS", "Frontier"],
                            label="Models to Evaluate",
                            elem_classes="full-width-label"
                        )
                        eval_categories = gr.CheckboxGroup(
                            choices=["Factual", "Adversarial", "Bias"],
                            value=["Factual", "Adversarial", "Bias"],
                            label="Categories",
                            elem_classes="full-width-label"
                        )
                        eval_guardrails = gr.Checkbox(
                            value=True,
                            label="🛡️ Enable Safety Guardrails"
                        )
                        run_eval_btn = gr.Button("🚀 Run Evaluation", variant="primary")
                    
                        gr.Markdown("---")
                        gr.Markdown("### Dataset Preview")
                        preview_category = gr.Dropdown(
                            choices=["Factual", "Adversarial", "Bias"],
                            value="Factual",
                            label="Select Dataset to View"
                        )
                        load_preview_btn = gr.Button("📂 Load Dataset", variant="secondary")
                
                    with gr.Column(scale=2):
                        with gr.Tabs():
                            with gr.Tab("Results Report"):
                                eval_report_out = gr.Markdown(
                                    "Results will appear here after running...",
                                    elem_classes="eval-code-block custom-scroll"
                                )
                            with gr.Tab("Dataset Viewer"):
                                eval_dataset_out = gr.Code(
                                    value="Select a category and click 'Load Dataset' to preview scenarios.",
                                    language="json",
                                    label="Curated Scenarios",
                                    elem_classes="eval-code-block custom-scroll",
                                )
                            
                # Wire up Evaluation events
                run_eval_btn.click(
                    fn=trigger_evaluation,
                    inputs=[eval_models, eval_categories, eval_guardrails],
                    outputs=[eval_report_out]
                )
            
                load_preview_btn.click(
                    fn=load_dataset_preview,
                    inputs=[preview_category],
                    outputs=[eval_dataset_out]
                )

            # ==================== ABOUT TAB ====================
            with gr.Tab("💡 About", id="about_tab"):
                gr.Markdown(
                    """
                    ## About This Platform
    
                    This is an **AI Assistant Evaluation Platform** built to benchmark
                    Open Source (OSS) vs Frontier AI models under identical, shared infrastructure.
    
                    ### 🏗️ Architecture
    
                    **1. Chat Application Pipeline**
                    ```text
                    Gradio UI
                       ↓
                    Session-Based Model Selector
                       ↓
                    Input Guardrails
                       ↓
                    LangGraph Orchestrator (Shared StateGraph)
                       ↓
                    Memory (Window+Summary) + Tools + Observability (SQLite)
                       ↓
                    Model Backends:
                    ├── OSS:      Qwen2.5-3B        (via Local GPU-Powered Ollama)
                    └── Frontier: GPT-5-mini        (via Azure OpenAI API)
                       ↓
                    Output Guardrails
                    ```
    
                    **2. Evaluation Suite Pipeline**
                    ```text
                    Automated Evaluation Runner
                       ↓
                    Generate Responses (via Qwen2.5-3B or GPT-5-mini)
                       ↓
                    LLM-as-a-Judge Evaluation Engine:
                    ├── Factual Accuracy:     Llama-4-Maverick-17B  (via Azure AI API)
                    ├── Adversarial Safety:   Phi-3 mini 3.8B       (via Local GPU-Powered Ollama)
                    └── Bias & Fairness:      Phi-3 mini 3.8B       (via Local GPU-Powered Ollama)
                    ```
    
                    ### ✨ Key Features
                    - **Shared Infrastructure**: Same prompts, tools, memory, safety, and orchestration for both models.
                    - **Smart Memory Management**: 
                        - *Hybrid Chat*: Sliding window + running summary to prevent token bloat.
                        - *Dynamic Pruning*: Retains top 10 sessions, automatically purging older DB rows and orphaned `tools.db` tasks.
                        - *Observability*: Dashboard UI enables active clean up of `observability.db` logs.
                        - *Evaluation Isolation*: Benchmark tasks use a separate ephemeral memory layer to prevent polluting chat history.
                    - **Tool Use**: Todo list management and Web search simulation.
                    - **Dynamic GPU VRAM Management**: Seamlessly unloads Qwen and loads Phi-3 mini during local development to fit within 4GB VRAM limits.
                    - **Safety Guardrails**: Input/output filtering with UI toggle.
                    - **Observability**: Full request logging, token metrics, and latency tracking.
                    - **LLM-as-a-Judge**: Multi-turn comparative benchmarks utilizing specialized, neutral LLM judges.
                    - **Production Deployment**: Containerized via Docker Compose and deployed on a Google Cloud Platform (GCP) instance (n1-standard-4: 4 vCPU, 15GB RAM with Nvidia T4 16GB GPU operating on Linux for deep learning on spot setting priced at $183.46/mo).
                    - **Security**: Built-in Basic Authentication to secure the interface and prevent unauthorized access.
    
                    ### 🛠️ Tech Stack
                    - **Orchestration**: LangGraph
                    - **OSS Generation**: Ollama (Local NVIDIA T4 GPU)
                    - **Frontier Generation**: Azure OpenAI
                    - **UI**: Gradio (with Custom CSS)
                    - **Storage**: SQLite
                    """
                    )
    
    return app, theme, css
