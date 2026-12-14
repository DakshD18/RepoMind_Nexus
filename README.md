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

- **Deterministic Static & Impact Analysis:** Python AST and JS/TS Tree-sitter parsers build forward/reverse dependency graphs supporting **Single-File** (reverse BFS), **Multi-File / PR Blast Radius** (multi-source BFS with convergence hub detection), and **Symbol-Level** call-site tracing.
- **Code-Aware Hybrid RAG:** Splits source files along AST function/class boundaries (`CodeChunk`), embeds them with SentenceTransformers into PostgreSQL (`pgvector`), and combines semantic vector search, lexical retrieval, and reranking—with automatic database and disk fallbacks.
- **Custom ReAct Investigation Agent:** Built on native `google-genai` (Gemini Function Calling) orchestrating **10 strictly read-only tools** (including AST-bounded `read_symbol`, `get_file_symbols`, `search_repository`, `get_git_history`, `get_repository_health`, and 4 impact analysis tools).
- **3-Tier Optimization Waterfall:**
  - **Tiered Intent Router:** Fast regex heuristics (with lightweight LLM fallback) route conversational follow-ups to a single-pass, tool-free **Conversational Fast-Path**, preserving session citations.
  - **Revision-Aware Semantic Cache:** Caches completed investigation responses by `(repository_id, repo_revision)` using exact query hashes and cosine similarity (>= 0.92) for instant 0-LLM-call hits—automatically invalidated by a **SHA-256 content fingerprint** whenever any file changes.
  - **ReAct Investigation Loop:** Runs multi-turn `Reason → Act → Observe` investigations with duplicate-call skipping, 8,000-char observation compaction, model capacity fallbacks, server-side citation harvesting, and forced evidence synthesis on iteration caps.
- **Multi-Agent PR Review & Security Audit (LangGraph + LangChain):** A stateful 3-agent `StateGraph` (**Diff & Impact Analyst → Security & Bug Reviewer → Citation Verifier**) featuring Pydantic structured outputs, conditional self-correction loops when proof is missing, `InMemorySaver` checkpointing, and a **Human-in-the-Loop (HITL)** `interrupt()` / `Command(resume=...)` approval gate.
- **Zero-Trust Security & Sandboxing:** Server-side tenant isolation stripping LLM-supplied user/repo IDs, `../` path traversal blocking, sensitive file denylists (`.env`, `.git`, `.pem`, `.key`, `.db`), strictly read-only tool execution, and indirect prompt injection defenses.
- **Unified Developer Workspace (React + TypeScript):**
  - **Universal Chat** with a **Deep Agent Mode** toggle and inline trace/citation accordions.
  - **Split-Pane Deep Investigation Hub** with preset audit templates, iteration controls, live step timelines, clickable `file:Lstart-Lend` citation badges, and Markdown export.
  - **Interactive Impact Analysis** with one-click deep links into both the Investigation Hub and PR Review workspace.
  - **PR Review & HITL Approval UI** with a 5-stage multi-agent stepper, severity-coded findings, Approve/Reject review controls, and downloadable Markdown audit reports.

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
| **Quality & Testing** | Django Automated Test Suite (92 deterministic unit/API/HITL tests), TypeScript strict builds |

---

## 🚀 Roadmap

- **Real-Time SSE Streaming:** Stream ReAct steps and LangGraph node transitions live to the frontend.
- **MCP (Model Context Protocol) Server:** Expose RepoMind's 10 deterministic tools directly to IDEs like VS Code, Cursor, and Claude Desktop.
- **Automated Agent Evaluation & Observability:** Benchmark tool-selection accuracy, citation faithfulness, router precision, and token latency across golden repository test suites.

---

**RepoMind Nexus — From Code Search to Evidence-Grounded Repository Investigation & Multi-Agent PR Auditing.**
