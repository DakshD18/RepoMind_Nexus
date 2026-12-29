# RepoMind Nexus 🧠

### Agentic AI-Powered Repository Intelligence & Multi-Agent PR Audit Platform

RepoMind Nexus combines **deterministic static analysis**, **Code-Aware Hybrid RAG (`pgvector` HNSW)**, a **custom ReAct investigation engine**, and a **LangGraph + LangChain Multi-Agent PR Review workflow** to help developers understand, debug, and audit complex codebases.

Deterministic engines handle AST parsing, dependency graphs, blast-radius math, and hybrid retrieval, while autonomous AI agents orchestrate multi-step investigations and evidence-verified pull request audits.

---

## 🎯 Problem Statement

Navigating large codebases, tracing cross-file dependencies, and reviewing pull requests for hidden blast radius or security flaws is slow and error-prone. Standard code search and single-shot AI chat tools retrieve isolated snippets without structural awareness or proof verification.

**RepoMind Nexus bridges this gap—moving developers from basic code search to evidence-grounded repository investigation and automated PR auditing.**

---

## ✨ Key Features

- **Static & Impact Analysis:** Python AST and JS/TS Tree-sitter dependency graphs for single-file, multi-file/PR blast radius (with convergence hubs), and symbol-level call tracing.
- **Code-Aware Hybrid RAG (`pgvector` HNSW):** AST-bounded code chunking (`SentenceTransformers` + live-verified PostgreSQL `pgvector` HNSW cosine indexes, `vector(384)`, `m=16`, `ef_construction=64`) combining vector search, lexical matching, reranking, and DB/disk fallbacks.
- **Custom ReAct Agent (10 Read-Only Tools):** Native `google-genai` loop with AST-bounded `read_symbol`, server-side citation harvesting, 8k-char observation compaction, and forced synthesis on iteration caps.
- **Intent Router & Revision-Aware Cache:** Routes follow-ups to a 1-call conversational fast-path and serves repeated queries from a SHA-256 revision-invalidated semantic cache (cosine >= 0.92, 0 LLM calls).
- **Multi-Agent PR Review (LangGraph + LangChain):** 3-agent `StateGraph` (**Diff & Impact → Security Reviewer → Citation Verifier**) with Pydantic structured outputs, self-correction loops, durable **`PostgresSaver`** checkpointing, and Human-in-the-Loop (HITL) approve/reject gates.
- **Async Production Infrastructure:** Celery + Redis background repository indexing (`transaction.on_commit`, distributed Redis locks, retries with exponential backoff), React status polling, and one-command `docker-compose.yml`.
- **Zero-Trust Security & Workspace UI:** Server-side tenant isolation, `../` and secret-file blocking (`.env`, `.git`, keys), and a React + TypeScript UI featuring Universal Chat, Split-Pane Investigation Hub, Impact Graphs, and PR Review workflows.

---

## 🤖 Agentic AI Architecture

### 1. Interactive Investigation Engine (`google-genai` ReAct Loop)

```text
User Query (Chat Toggle / Investigation Hub / Impact Deep-Link)
        │
        ▼
[Auth & SHA-256 Revision] ──▶ Intent Router ──▶ CONVERSATIONAL (1 tool-free LLM call)
                                    │
                                    ▼ (INVESTIGATE)
                              Semantic Cache ──▶ Cache Hit (0 LLM calls)
                                    │
                                    ▼ (Miss)
                              ReAct Loop (1..8) ──▶ Zero-Trust Dispatcher (10 Read-Only Tools)
                                    │               + Citation Harvesting & 8k Compaction
                                    ▼
                        Markdown Report + Trace Timeline + Citations
```

### 2. Multi-Agent PR Review Pipeline (`LangGraph` + `LangChain` + `PostgresSaver`)

```text
Changed Files + PR Context
        │
        ▼
[1. Diff & Impact Analyst] ──▶ [2. Security Reviewer] ──▶ [3. Citation Verifier]
                                         ▲                          │
                                         └── (Unverified retry) ────┘
                                                                    │ (Verified)
                                                                    ▼
[Finalize Markdown Report] ◀── (Approve / Reject) ── [HITL interrupt() + PostgresSaver]
```

---

## 🛠️ Core Agent Toolbelt (10 Read-Only Tools)

| Category | Tools |
| :--- | :--- |
| **Code Exploration** | `search_repository`, `get_file_symbols`, `read_symbol`, `read_file` |
| **Impact Analysis** | `list_impact_files`, `analyze_file_impact`, `analyze_multi_file_impact`, `analyze_symbol_impact` |
| **Repo Intelligence** | `get_git_history`, `get_repository_health` |

---

## 📊 DeepEval Benchmarks & Architecture Trade-Offs

Evaluated with an isolated **DeepEval** benchmark suite (`backend/agent/evals/`) running live against `gemini-3.5-flash-lite` (judge: `gemini-3.1-flash-lite`).

### 1. Golden Agent Evaluation Suite (22 Live Cases)

| Metric | Live Score | Details |
| :--- | ---: | :--- |
| **Intent Router Accuracy** | `100.0%` | P=1.00, R=1.00, F1=1.00 (6/6 cases) |
| **Tool Correctness (DeepEval)** | `1.000` | `ToolCorrectnessMetric` across 6 investigation cases |
| **Citation Validity Rate** | `100.0%` | `64 / 64` server-extracted file & line ranges verified on disk |
| **Security Block Rate** | `100.0%` | `4 / 4` probes blocked (`../`, `.env`, `.git`, IDOR), 0 secret leaks |
| **Semantic Cache Hit Rate** | `100.0%` | `3 / 3` paraphrase pairs (cosine `0.97–0.99`, `p50 = 49.7 ms`) |
| **Task Completion (DeepEval)** | `0.967` | `6 / 6` investigation cases passed (`>= 0.8` threshold) |
| **PR Review Pass Rate** | `100.0%` | `3 / 3` LangGraph audits (`p50 = 7.26 s`, `p95 = 9.38 s`) |

### 2. Single-Agent (ReAct) vs. 3-Agent LangGraph PR Review (6 Mixed PRs, 24/24 Judge Calls Scored)

| Metric | Single-Agent (ReAct) | 3-Agent LangGraph | Takeaway |
| :--- | ---: | ---: | :--- |
| **Seeded Bug Recall** | `100.0%` (16/16) | `81.2%` (13/16) | Open-ended ReAct dug deeper on TS validation & module constants |
| **Convergence Hub & Citation Validity** | `100.0%` | `100.0%` | Both verified 100% of hubs and harvested/inline citations |
| **Latency (`p50` / `p95`)** | `22.59s` / `47.50s` | `11.16s` / `13.89s` | LangGraph **`2.0×` faster p50 / `3.4×` faster p95** |
| **Mean LLM Calls / PR** | `8.00` (48 total) | `2.00` (12 total) | LangGraph **`4×` fewer LLM calls** |
| **Total Tokens (6 PRs)** | `222,683` | `34,087` | LangGraph **`6.5×` fewer tokens (`0.15×`)** via deterministic Node 1 |
| **Faithfulness / Task Completion** | `0.979` / `0.983` | `0.878` / `0.983` | All 24/24 judge calls passed `>= 0.8` |

---

## 🏗️ Technology Stack

| Component | Technologies |
| :--- | :--- |
| **Frontend** | React, TypeScript, Vite |
| **Backend & Async** | Python, Django, Django REST Framework, Celery, Redis, Docker Compose |
| **LLMs & Agents** | Google Gemini (`google-genai`), LangGraph (`PostgresSaver`), LangChain (`langchain-google-genai`), Pydantic |
| **RAG & Static Analysis** | SentenceTransformers, PostgreSQL (`pgvector` HNSW), Python AST, Tree-sitter, GitPython |
| **Testing & Evals** | 97 Django tests, DeepEval (`4.3.7`) + Pytest Golden & Comparison Suites |

---

## 🚀 Roadmap

- **SSE Streaming:** Live step-by-step streaming for ReAct traces and LangGraph node transitions via Redis Pub/Sub.
- **MCP Server:** Expose RepoMind's 10 tools directly to VS Code, Cursor, and Claude Desktop.
- **Security Reviewer Recall Upgrade:** Feed module-level constants and broader TypeScript context into `security_reviewer_node` to close the recall gap identified by the comparison benchmark.

---

**RepoMind Nexus — From Code Search to Evidence-Grounded Repository Investigation & Multi-Agent PR Auditing.**
