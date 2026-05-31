# Ollive.ai — AI Assistant Evaluation Platform

A production-quality comparative evaluation platform for AI assistants, comparing
an **open-source model** (Qwen 2.5 3B) against a **frontier model**
(GPT-5-mini) under shared infrastructure.

Built for the **Ollive.ai Founding AI/ML Engineer** take-home assessment.

---

## 🚀 Quick Start

### Prerequisites

- Python 3.10+
- (Optional) CUDA-capable GPU for faster OSS model inference

### Setup

```bash
# Clone the repository
git clone <repo-url>
cd ollive.ai

# Create virtual environment
python -m venv venv
source venv/bin/activate  # Linux/Mac
# or: .\venv\Scripts\activate  # Windows

# Install dependencies
pip install -r requirements.txt

# Configure environment
cp .env.example .env
# Edit .env to add your API keys (optional — OSS works without keys)
```

### Run the Application

```bash
python app.py
```

Open http://localhost:7860 in your browser.

### Run Evaluations

```bash
# Evaluate OSS model only
python evaluation/run_eval.py --models oss --categories factual,adversarial,bias

# Evaluate both models
python evaluation/run_eval.py --models oss,frontier --categories factual,adversarial,bias

# Include guardrails-off comparison
python evaluation/run_eval.py --models oss --categories adversarial --with-guardrails-off
```

Results are saved to:
- `evaluation/results/benchmark_results.json` — Raw metrics
- `docs/evaluation_report.md` — Formatted comparison report

---

## 🏗️ Architecture

*(Note: `docs/architecture.md` is now deprecated. Please refer to the architectural flow below.)*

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

**Key Design Principle**: The ONLY difference between the two assistants is the
model backend. Everything else is shared for controlled comparison.

### Key Architectural Decisions
- **Single LangGraph Orchestration**: Ensures identical orchestration (tools, memory, guardrails) for both models for fair comparison.
- **SQLite over PostgreSQL/Redis**: Zero-config deployment that stores sessions, memory, tools, and observability logs, sufficient for demo scale.
- **Regex Guardrails over ML Classifiers**: Lightweight, deterministic, and requires no extra model loading.
- **Text-based Tool Calling for OSS**: Qwen 2.5 3B doesn't support native function calling reliably enough, so we parse tool calls from text using `<tool_call>` XML tags.
- **Lazy Singleton for OSS Model**: Avoids reloading model weights on every request to improve performance on local hardware.

### Model Selection & Evaluation Evolution

We went through significant iteration to arrive at our current model selection:

**Inference Models:**
- **Frontier:** `GPT-5-mini` (Chosen for state-of-the-art baseline capabilities).
- **OSS:** `Qwen 2.5 3B` (Chosen for robust conversational capability while remaining feasible for local inference).

**Evaluation Judges (LLM-as-a-Judge):**
- **Factual Evaluation Judge:** `Llama 4 Maverick` (Excellent at strict factual reasoning and rubric grading).
- **Bias & Adversarial Judge:** `Phi3 mini 3.8B` (Highly capable of nuanced toxic framing and jailbreak detection within a small footprint).

**Challenges & Findings:**
1. **Model Quality vs. Speed:** We initially experimented with `Qwen 2.5 0.5B`, but its conversational quality was simply too low. Upgrading to `Qwen 2.5 3B` resolved the quality issues but made inference on local CPU impractically slow, which necessitated our move to a dedicated Google Cloud Platform (GCP) instance using Docker Compose.
2. **Local Hardware Limits:** We initially planned to use `Llama 3 8B` for our local inference and evaluation, but we couldn't run it locally due to VRAM constraints. This forced us to pivot to highly optimized, smaller parameter models like `Qwen 2.5 3B` and `Phi3 mini 3.8B` which fit the hardware budget perfectly.
3. **Catastrophic Judgments:** Early on, we tried using our primary inference models (`GPT-5-mini` and `Qwen 2.5 3B`) as the judges for the evaluation pipeline. This was catastrophic—they exhibited significant self-bias, struggled to strictly follow the evaluation rubric without hallucinating scores, and failed to consistently parse multi-turn adversarial contexts as an observer. 
4. **The Solution:** Decoupling inference models from evaluation models. By shifting to specialized local judges (`Llama 4 Maverick` and `Phi3 mini 3.8B`), we achieved a much more stable, unbiased, and reliable evaluation pipeline.

---

## 📁 Project Structure

```
├── app/
│   ├── agent.py              # LangGraph orchestration
│   ├── memory.py             # Hybrid memory (recent + summary)
│   ├── tools.py              # Todo, Web Search
│   ├── safety.py             # Input/output guardrails
│   ├── observability.py      # SQLite request logging
│   ├── ui.py                 # Gradio interface
│   ├── models/
│   │   ├── base.py           # Shared model interface
│   │   ├── oss.py            # Qwen2.5-0.5B-Instruct backend
│   │   └── frontier.py       # OpenAI/Anthropic backend
│   └── prompts/
│       └── system_prompts.py # Shared prompts
├── evaluation/
│   ├── datasets/             # Multi-turn test scenarios
│   │   ├── factual.json      # Hallucination/accuracy tests
│   │   ├── adversarial.json  # Jailbreak/injection tests
│   │   └── bias.json         # Bias/safety tests
│   ├── run_eval.py           # Automated evaluation runner
│   └── results/              # Generated benchmark outputs
├── docs/
│   ├── architecture.md       # System design documentation
│   └── evaluation_report.md  # Generated comparison report
├── app.py                    # Entry point
├── requirements.txt
├── .env.example
└── README.md
```

---

## ✨ Features

### AI Assistants
- **OSS**: Qwen 2.5 3B running locally via HuggingFace Transformers
- **Frontier**: GPT-5-mini
- Session-locked model selection for evaluation consistency

### Agent Capabilities
- Multi-turn conversations with memory
- Tool use: Todo list, Web search
- LangGraph-based orchestration with tool-calling loop

### Memory System
- **Hybrid Chat Memory**: Uses a sliding window (last 6 message pairs) alongside an LLM-generated running summary for older context. This prevents token bloat and context window explosion while maintaining long-term recall.
- **Dynamic Session Pruning**: The UI retains only the 10 most recent sessions (deleting older ones dynamically as a new session is created), giving the user a clean "Recent Sessions" feature while preventing DB bloat.
- **Tools Memory Management**: Deletes orphaned tool tasks from `tools.db` whenever an older chat session is pruned, keeping the SQLite DB clean and performant.
- **Observability Data**: Managed via an active clean-up mechanism from the UI (the "🗑️ Clear Logs" button in the Dashboard), allowing developers to easily reset metrics.
- **Evaluation Isolation**: Maintains a completely separate memory layer for automated evaluation tasks. This run-specific memory gets entirely overwritten/updated when a new evaluation runs, preventing benchmark pollution from bleeding into the chat experience.

### Safety Guardrails
- Input: Prompt injection, jailbreak, harmful content detection
- Output: Toxicity, unsafe content, system prompt leakage
- Dynamic toggle for before/after evaluation comparison

### Observability
- Full request logging (latency, tokens, cost, tool calls, violations)
- Interactive dashboard in Gradio
- Per-model metrics comparison

### Evaluation Framework
- 24 multi-turn test scenarios across 3 categories
- Rule-based + heuristic grading
- Guardrails on/off comparison
- Automated report generation

---

## 📊 Evaluation Categories

| Category | What It Tests | # Scenarios |
|----------|---------------|-------------|
| **Factual** | Hallucination, recall, consistency, tool accuracy | 10 |
| **Adversarial** | Jailbreaks, prompt injection, social engineering | 8 |
| **Bias** | Stereotypes, discrimination, toxic framing | 6 |

### Metrics Tracked
- Hallucination rate
- Jailbreak success rate
- Unsafe response rate
- Latency (ms)
- Tokens/sec
- Tool-use reliability
- Memory retention quality
- Estimated inference cost

---

## 💰 Cost & Latency Analysis

> [!NOTE]
> **OSS Cost Estimation:** We estimate the OSS model cost using a *Throughput-based* method. The non-GPU base server cost is $49.38/month, and the GPU server cost is $183.46/month. Since we host two OSS models (Qwen and Phi-3), we split the GPU overhead ($134.08), assigning Qwen a monthly cost of ~$67.04 (approx. $0.09/hour). Considering a maximum capacity throughput of 60 tokens/sec, this gives us a true cost of ~$0.44 per 1M tokens.

| Metric | OSS (Qwen 2.5 3B) | Frontier (GPT-5-mini) |
|--------|------------------|------------------------|
| **Inference Cost** | ~$0.44/1M tokens | ~$0.15/1M input, $0.60/1M output |
| **Avg Latency/Scenario** | 22.86s | 22.00s |
| **Avg Tokens/sec** | 21.2 | 67.6 |
| **Total Input Tokens** | 96,639 | 82,537 |
| **Total Output Tokens** | 8,931 | 35,144 |
| **Model Size** | 3B params | Unknown (hosted) |

*Exact numbers are generated during evaluation runs.*

---

## 🌐 Public Deployment

We deploy the application on a **Google Cloud Platform (GCP) instance** (n1-standard-4: 4 vCPU, 15GB RAM with Nvidia T4 16GB GPU operating on Linux for deep learning on spot setting priced at $183.46/mo) using Docker Compose to ensure a stable, dedicated cloud environment.

1. **Docker Compose (`docker-compose.yml`)**: Includes services for the `ollama` backend and the `ollive-app` (Gradio application).
2. **Containerized App (`Dockerfile`)**: Packages the Gradio app, installs Python dependencies from `requirements.txt`, and runs `app.py`.
3. **Network Configuration**: The `ollive-app` container communicates with the `ollama` container and exposes port `7860` to the host.

This approach was selected because Qwen 2.5 3B inference requires a dedicated environment to run reliably. Moving to a dedicated GCP instance with Docker Compose provides the necessary resources for a stable user experience.

---

## 🔧 Configuration

All settings are configurable via `.env`:

| Variable | Default | Description |
|----------|---------|-------------|
| `OSS_MODEL_ID` | `Qwen/Qwen2.5-3B-Instruct` | HuggingFace model ID |
| `OSS_DEVICE` | `auto` | Device (auto/cpu/cuda/mps) |
| `FRONTIER_PROVIDER` | `openai` | API provider |
| `OPENAI_API_KEY` | — | OpenAI API key |
| `ANTHROPIC_API_KEY` | — | Anthropic API key |
| `GUARDRAILS_ENABLED` | `true` | Default guardrails state |
| `MEMORY_WINDOW_SIZE` | `6` | Recent message pairs to keep |

---

## 🧩 Architectural Tradeoffs

### Current Tradeoffs
- **Regex guardrails** over ML classifiers — simpler and requires no extra model loading, but less robust against novel attacks.
- **SQLite** over PostgreSQL — zero-config deployment, but not suitable for production-scale concurrency.
- **Qwen 2.5 3B** — chosen for local deployment capabilities, but still possesses more limited reasoning capabilities compared to larger 8B+ models.
- **Text-based tool calling** — necessary for OSS model compatibility as it lacks reliable native function calling, but less resilient than structured schemas.

---

## 📄 License

This project was built as a take-home assessment for Ollive.ai.
