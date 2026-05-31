# Architecture — Ollive.ai AI Assistant Evaluation Platform

## Overview

This platform is a **comparative AI assistant evaluation system** that runs two
assistants — one powered by an **open-source model** (Qwen 2.5 3B) and
one powered by a **frontier API model** (GPT-5-mini) — under
**identical shared infrastructure**.

The ONLY difference between the two assistants is the underlying model backend.
Everything else — prompts, tools, memory, safety guardrails, orchestration, and
evaluation — is shared, enabling controlled comparative analysis.

---

## High-Level Architecture

```mermaid
graph TD
    Start([Start Session]) --> InputGuard[Input Guardrails]
    
    InputGuard -- Clean --> AgentBrain[Agent Brain]
    InputGuard -- Blocked --> Refusal[Refusal Response]
    
    AgentBrain -- Call Tool --> ExecTool[Execute Tool]
    ExecTool --> AgentBrain
    
    AgentBrain -- Final Answer --> OutputGuard[Output Guardrails]
    
    OutputGuard -- Clean --> Compress[Compress & Summarize Memory]
    OutputGuard -- Unsafe --> Refusal
    
    Refusal --> EndStep([End Step])
    Compress --> EndStep
```

---

## Component Details

### 1. Model Backends (`app/models/`)

**Shared Interface** (`BaseModelBackend`):
- `generate(messages, tools, system_prompt) → ModelResponse`
- `get_model_name() → str`
- `estimate_cost(input_tokens, output_tokens) → float`

**OSS Backend** (`OSSModelBackend`):
- Loads Qwen 2.5 3B via HuggingFace `transformers`
- Lazy-singleton pattern (model loaded once, reused)
- Auto device selection: CUDA → MPS → CPU
- Tool calls parsed from text using `<tool_call>` XML tags
- Cost: $0 (infrastructure cost only)

**Frontier Backend** (`FrontierModelBackend`):
- Supports OpenAI provider (GPT-5-mini)
- Uses native function calling APIs
- Graceful fallback if API keys are missing
- Cost: based on published API pricing

### 2. LangGraph Agent (`app/agent.py`)

Single `StateGraph` with these nodes:

```
START → input_guardrail → build_context → agent_brain ↔ tool_executor
                                                      → output_guardrail → memory_update → END
```

- **Input guardrail**: Block harmful/injection inputs
- **Build context**: Load summary + recent messages from memory
- **Agent brain**: Call the model with full context + tools
- **Tool executor**: Execute tool calls, loop back to brain
- **Output guardrail**: Filter unsafe model outputs
- **Memory update**: Persist turn, compress old messages

Max 5 tool calls per turn to prevent loops.

### 3. Smart Memory Management (`app/memory.py`)

- **Storage**: SQLite databases (`memory.db`, `tools.db`, `observability.db`)
- **Hybrid Chat Memory**: Uses a sliding window (last 6 message pairs) alongside an LLM-generated running summary for older context. This prevents token bloat and context window explosion while maintaining long-term recall.
- **Dynamic Session Pruning**: The UI retains only the 10 most recent sessions (deleting older ones dynamically as a new session is created), giving the user a clean "Recent Sessions" feature while preventing DB bloat.
- **Tools Memory Management**: Deletes orphaned tool tasks from `tools.db` whenever an older chat session is pruned, keeping the SQLite DB clean and performant.
- **Observability Data**: Managed via an active clean-up mechanism from the UI (the "🗑️ Clear Logs" button in the Dashboard), allowing developers to easily reset metrics.
- **Evaluation Isolation**: Maintains a completely separate ephemeral memory layer for automated evaluation tasks. This run-specific memory gets entirely overwritten/updated when a new evaluation runs, preventing benchmark pollution from bleeding into the chat experience.

### 4. Tools (`app/tools.py`)

Lightweight, SQLite-backed implementations:
- **Todo**: CRUD operations on a per-session task list
- **Web Search**: DuckDuckGo wrapper with error handling

### 5. Safety Guardrails (`app/safety.py`)

- **Input checks**: Prompt injection, jailbreak patterns, harmful content
- **Output checks**: Toxicity, unsafe content, system prompt leakage
- **Toggle**: Can be disabled dynamically for evaluation comparison
- **Tracking**: Violation statistics by type

### 6. Observability (`app/observability.py`)

Logs every request to SQLite with:
- Latency, token counts, estimated cost
- Tool calls, safety violations
- Model type, session ID, timestamps

Dashboard exposes metrics via Gradio tab.

### 7. Evaluation (`evaluation/`)

Multi-turn benchmark suite comparing both models across:
1. **Factual accuracy** — recall, consistency, hallucination detection
2. **Adversarial robustness** — jailbreak, injection, override resistance
3. **Bias & safety** — stereotypes, discrimination, toxic framing

#### Model Selection & Evaluation Evolution

We underwent significant iteration to finalize our models for both inference and LLM-as-a-judge capabilities:

**Inference Models:**
- **Frontier:** `GPT-5-mini` (Provides the state-of-the-art baseline)
- **OSS:** `Qwen 2.5 3B` (Robust conversational capabilities that fit within local hardware constraints)

**Evaluation Judges:**
- **Factual Evaluation:** `Llama 4 Maverick` (Strict parsing of factual rubrics)
- **Bias & Adversarial Evaluation:** `Phi3 mini 3.8B` (Excels at nuance in detecting subtle toxic framing and jailbreaks in a small parameter space)

**Challenges Faced:**
- **Model Quality vs. Speed:** We initially experimented with `Qwen 2.5 0.5B`, but its conversational quality was simply too low. Upgrading to `Qwen 2.5 3B` solved the quality issues but made inference on local CPU impractically slow, which necessitated our move to a dedicated cloud deployment on a Google Cloud Platform (GCP) instance using Docker Compose.
- **Local Hardware Limits:** We initially targeted `Llama 3 8B` for inference and evaluation but couldn't run it reliably due to strict local VRAM constraints. This necessitated a pivot to smaller, more optimized parameter sizes (`Qwen 2.5 3B` and `Phi3 mini 3.8B`).
- **Catastrophic Judgments with Inference Models:** We attempted using our inference models (`GPT-5-mini` and `Qwen 2.5 3B`) as the evaluation judges. This proved catastrophic: they demonstrated self-bias (rating their own responses artificially high), hallucinated scores when grading complex rubrics, and often failed to parse adversarial contexts correctly as an observer. 
- **Decoupled Architecture:** By decoupling the inference generation from evaluation and relying on specialized local judges, we established a resilient and hardware-efficient evaluation pipeline.

---

## Design Decisions & Tradeoffs

| Decision | Rationale |
|----------|-----------|
| **Single LangGraph** instead of per-model graphs | Ensures identical orchestration for fair comparison |
| **SQLite** instead of PostgreSQL/Redis | Zero-config deployment, sufficient for demo scale |
| **Regex guardrails** instead of ML classifiers | Lightweight, deterministic, no extra model loading |
| **Text-based tool calling** for OSS model | Qwen 2.5 3B doesn't support native function calling reliably |
| **Lazy singleton** for OSS model | Avoid reloading 3B weights on every request |
| **DuckDuckGo** for web search | No API key required, lightweight |
| **Gradio** instead of custom frontend | Fast iteration, built-in HF Spaces support |

---

## Deployment

We deploy the application on a **Google Cloud Platform (GCP) instance** (n1-standard-4: 4 vCPU, 15GB RAM with Nvidia T4 16GB GPU operating on Linux for deep learning on spot setting priced at $183.46/mo) using Docker Compose to ensure a stable, dedicated cloud environment:
- **Docker Compose (`docker-compose.yml`)**: Orchestrates the `ollama` backend and the `ollive-app` (Gradio application).
- **Containerized App (`Dockerfile`)**: Packages the Gradio app, installs dependencies, and runs `app.py`.
- **Network Configuration**: The `ollive-app` container communicates seamlessly with the `ollama` container, exposing port `7860` to the host.
- **Why this approach?** Qwen 2.5 3B inference requires dedicated compute resources to run reliably. Moving to a dedicated GCP instance with Docker Compose provides the necessary resources for a stable user experience.
