# RepoMind Nexus 🧠

### Agentic AI-Powered Repository Intelligence & Multi-Agent PR Audit Platform

RepoMind Nexus is a full-stack repository intelligence platform that helps developers understand, investigate, and audit complex codebases by combining **deterministic static analysis**, **Code-Aware Hybrid RAG**, a **custom ReAct investigation engine**, and a **LangGraph + LangChain Multi-Agent PR Review workflow**.

Instead of relying on single-shot LLM guesses, deterministic engines handle AST parsing, dependency graphs, blast-radius math, and hybrid retrieval, while autonomous AI agents orchestrate multi-step investigations and evidence-verified pull request reviews.

---

## 🎯 Problem Statement

Understanding and maintaining large codebases is slow and error-prone. Developers spend hours navigating unfamiliar modules, tracing cross-file dependencies, debugging regressions, and manually reviewing pull requests for hidden blast radius or security flaws.

Conventional code search and standard AI chat tools retrieve isolated snippets, but they lack repository-wide structural awareness, multi-step investigative reasoning, and strict proof verification.

**RepoMind Nexus bridges this gap by unifying deterministic code intelligence with production-grade Agentic AI—moving developers from simple code search to evidence-grounded codebase investigation and automated PR auditing.**

---

## ✨ Key Features

- **Static & Impact Analysis:** Python AST and JS/TS Tree-sitter dependency graphs for single-file, multi-file/PR blast radius (with convergence hubs), and symbol-level call tracing.
- **Code-Aware Hybrid RAG:** AST-bounded code chunking (`SentenceTransformers` + `pgvector`) combining vector search, lexical matching, reranking, and DB/disk fallbacks.
- **Custom ReAct Agent (10 Read-Only Tools):** Native `google-genai` loop with AST-bounded `read_symbol`, server-side citation harvesting, 8k-char observation compaction, and forced synthesis on iteration caps.
- **Intent Router & Revision-Aware Cache:** Routes chat follow-ups to a 1-call conversational fast-path and serves repeated queries from a SHA-256 revision-invalidated semantic cache (cosine >= 0.92, 0 LLM calls).
- **Multi-Agent PR Review (LangGraph + LangChain):** 3-agent `StateGraph` (**Diff & Impact → Security Reviewer → Citation Verifier**) with Pydantic structured outputs, self-correction loops, checkpointing, and Human-in-the-Loop (HITL) approve/reject gates.
- **Zero-Trust Security & Workspace UI:** Server-side tenant isolation, `../` and secret-file blocking (`.env`, `.git`, keys), and a React + TypeScript UI featuring Universal Chat, Split-Pane Investigation Hub, Impact Graphs, and PR Review workflows.

---

## 🤖 Agentic AI Architecture

RepoMind Nexus intentionally pairs **two complementary agent architectures**—using the right pattern for each workload without duplicating core tools:

### 1. Interactive Investigation Engine (`google-genai` Custom ReAct Loop)

```text
User Query (Chat Toggle / Investigation Hub / Impact Deep-Link)
        │
        ▼
[Auth & SHA-256 Revision] ──▶ _resolve_authenticated_repo() + get_repository_revision()
        │
        ▼
[1. Tiered Intent Router] ──▶ CONVERSATIONAL ──▶ Single-pass tool-free LLM call (Session History)
        │
        ▼ (INVESTIGATE)
[2. Semantic Cache]       ──▶ Cache Hit (same repo_revision, cosine >= 0.92) ──▶ Instant (0 LLM calls)
        │
        ▼ (Cache Miss)
[3. ReAct Loop (1..8)]    ──▶ Gemini Function Calling ──▶ Zero-Trust Dispatcher (10 Read-Only Tools)
        │                                                       │
        │                                                       ▼
        └────────────────── Server-Side Citation Harvesting + 8k Observation Compaction
        │
        ▼ (Done or Max Iterations -> Forced Synthesis with tools=None)
Verified Markdown Answer + Step Trace Timeline + Clickable Citations
```

### 2. Multi-Agent PR Review Pipeline (`LangGraph` + `LangChain`)

```text
Changed Files + PR Context
        │
        ▼
[Agent 1: Diff & Impact Analyst]     ──▶ Multi-file BFS blast radius, convergence hubs & AST symbols
        │
        ▼
[Agent 2: Security & Bug Reviewer]   ──▶ Inspects symbols via read_symbol() -> Pydantic SecurityAuditOutput
        │
        ▼
[Agent 3: Citation Verifier]         ──▶ Validates claims against real file/line proof -> VerificationResult
        │
        ├── (Unverified & retries left) ──▶ Loops back to Security Reviewer for missing evidence
        │
        ▼ (Verified)
[Human-in-the-Loop Gate]             ──▶ LangGraph interrupt() pauses checkpointed thread_id
        │                                User clicks Approve or Reject (Command(resume=...))
        ▼
[Finalize Report Node]               ──▶ Renders & exports verified PR Security Audit Markdown Report
```

---

## 🏗️ Technology Stack

| Component | Technologies |
|---|---|
| **Frontend** | React, TypeScript, Vite, React Markdown |
| **Backend** | Python, Django, Django REST Framework |
| **LLMs & Orchestration** | Google Gemini (`google-genai`), LangGraph, LangChain (`langchain-google-genai`), Pydantic |
| **Retrieval & Caching** | Code-Aware Hybrid RAG, SentenceTransformers, `pgvector`, Revision-Aware Semantic Cache |
| **Static Analysis & Git** | Python AST, Tree-sitter (JS/TS), Network/BFS Impact Engine, GitPython |
| **Database** | PostgreSQL (`pgvector`) / SQLite |

---

## 🚀 Roadmap

- **Real-Time SSE Streaming:** Stream ReAct steps and LangGraph node transitions live to the frontend.
- **MCP (Model Context Protocol) Server:** Expose RepoMind's 10 deterministic tools directly to IDEs like VS Code, Cursor, and Claude Desktop.
- **Automated Agent Evaluation & Observability:** Benchmark tool-selection accuracy, citation faithfulness, router precision, and token latency across golden repository test suites.

---

**RepoMind Nexus — From Code Search to Evidence-Grounded Repository Investigation & Multi-Agent PR Auditing.**
