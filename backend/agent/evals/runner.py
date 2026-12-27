"""
Benchmark Runner & Report Generator for RepoMind Nexus Agent Evals.

Modes:
- `deterministic` (default, 0 external API credits, CI-safe):
  Runs Intent Router Precision, Security Guardrails, Citation Validity,
  Semantic Cache Miss->Hit & Latency, DeepEval `ToolCorrectnessMetric`,
  and Multi-Agent PR Review using scripted deterministic LLM doubles.
- `live`:
  Runs against live Gemini + DeepEval `GeminiModel` (`FaithfulnessMetric`,
  `AnswerRelevancyMetric`, `TaskCompletionMetric`) and records real p50/p95
  latencies across Cache Hit, Conversational Fast-Path, ReAct Investigation,
  and PR Review.

Generates:
- `backend/agent/evals/reports/eval_report.json`
- `backend/agent/evals/reports/eval_report.md`
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
import math
import os
from pathlib import Path
import tempfile
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence

os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "YES")

from django.test import override_settings
from django.test.utils import setup_databases, teardown_databases

from agent.cache import (
    _deterministic_token_vector,
    lookup_semantic_cache,
    store_semantic_cache,
)
from agent.engine import run_agent_investigation, run_conversational_turn
from agent.models import AgentSemanticCache
from agent.pr_review_graph import (
    SecurityAuditOutput,
    SecurityFinding,
    VerificationResult,
    run_pr_review,
)

from .fixture_repo import eval_fixture_context
from .metrics import (
    TASK_COMPLETION_AVAILABLE,
    evaluate_citation_validity,
    evaluate_live_judges,
    evaluate_router_precision,
    evaluate_security_probes,
    evaluate_tool_correctness,
    get_deepeval_gemini_model,
)

EVALS_DIR = Path(__file__).resolve().parent
DEFAULT_DATASET_PATH = EVALS_DIR / "golden_dataset.json"
REPORTS_DIR = EVALS_DIR / "reports"


# ─── 1. Statistics & Dataset Helpers ──────────────────────────────────────────

def load_golden_dataset(dataset_path: Optional[Path | str] = None) -> Dict[str, Any]:
    path = Path(dataset_path) if dataset_path else DEFAULT_DATASET_PATH
    return json.loads(path.read_text(encoding="utf-8"))


def _percentile(values: Sequence[float], pct: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    idx = (len(ordered) - 1) * (pct / 100.0)
    low = int(math.floor(idx))
    high = int(math.ceil(idx))
    if low == high:
        return round(ordered[low], 2)
    frac = idx - low
    return round(ordered[low] * (1.0 - frac) + ordered[high] * frac, 2)


def _avg(values: Sequence[Optional[float]]) -> Optional[float]:
    nums = [float(v) for v in values if v is not None]
    if not nums:
        return None
    return round(sum(nums) / len(nums), 4)


def _format_pct(value: Optional[float]) -> str:
    if value is None:
        return "N/A (live only)"
    return f"{value * 100:.1f}%"


def _format_score(value: Optional[float]) -> str:
    if value is None:
        return "N/A (live only)"
    return f"{value:.3f}"


# ─── 2. Deterministic LLM Doubles (ReAct + PR Review) ─────────────────────────

class _FakePart:
    def __init__(self, text: Optional[str] = None, function_call: Optional[Any] = None):
        self.text = text
        self.function_call = function_call


class _FakeFunctionCall:
    def __init__(self, name: str, args: Dict[str, Any]):
        self.name = name
        self.args = args


class _FakeContent:
    def __init__(self, role: str, parts: List[_FakePart]):
        self.role = role
        self.parts = parts


class _FakeCandidate:
    def __init__(self, content: _FakeContent):
        self.content = content


class _FakeResponse:
    def __init__(self, text: str = "", function_calls: Optional[List[_FakeFunctionCall]] = None):
        parts: List[_FakePart] = []
        if text:
            parts.append(_FakePart(text=text))
        for fc in function_calls or []:
            parts.append(_FakePart(function_call=fc))
        self.candidates = [_FakeCandidate(_FakeContent(role="model", parts=parts))]
        self.text = text


class _ScriptedGeminiModels:
    def __init__(self, tool_plan: List[Dict[str, Any]], final_answer: str):
        self._tool_plan = list(tool_plan)
        self._final_answer = final_answer
        self._call_idx = 0

    def generate_content(self, model: str, contents: Any, config: Any) -> _FakeResponse:
        if self._call_idx < len(self._tool_plan):
            planned = self._tool_plan[self._call_idx]
            self._call_idx += 1
            fc = _FakeFunctionCall(name=planned["name"], args=planned.get("args", {}))
            return _FakeResponse(
                text=f"Executing {planned['name']} to gather repository evidence.",
                function_calls=[fc],
            )
        return _FakeResponse(text=self._final_answer)


class _ScriptedGeminiClient:
    """Minimal google.genai Client double driving real RepoMind ReAct tool execution."""

    def __init__(self, tool_plan: List[Dict[str, Any]], final_answer: str):
        self.models = _ScriptedGeminiModels(tool_plan=tool_plan, final_answer=final_answer)


def _extract_retrieval_context(trace: Sequence[Dict[str, Any]]) -> List[str]:
    """Build grounding context strings from harvested ReAct tool observations."""
    contexts: List[str] = []
    for step in trace:
        obs = step.get("observation_summary")
        if not obs:
            continue
        text = json.dumps(obs, default=str)
        if len(text) > 3000:
            text = text[:3000]
        contexts.append(f"[{step.get('tool_name', 'tool')}] {text}")
    return contexts


def _build_pr_review_stubs(case: Dict[str, Any]):
    seeded = [SecurityFinding(**f) for f in case.get("seeded_findings", [])]
    overall_risk = case.get("expected_overall_risk", "medium")

    def security_llm(_payload: Dict[str, Any]) -> SecurityAuditOutput:
        return SecurityAuditOutput(
            overall_risk=overall_risk,
            summary=f"Deterministic audit found {len(seeded)} verified issue(s).",
            findings=seeded,
        )

    def verifier_llm(payload: Dict[str, Any]) -> VerificationResult:
        checks = payload.get("deterministic_checks", [])
        all_ok = all(
            c.get("file_exists") and c.get("line_range_valid") for c in checks
        )
        return VerificationResult(
            is_verified=all_ok,
            verified_findings=seeded if all_ok else [],
            missing_evidence=[] if all_ok else ["Invalid file or line range detected."],
            verifier_notes=(
                "All finding citations verified against fixture source files."
                if all_ok
                else "Verification flagged unsubstantiated citations."
            ),
        )

    return security_llm, verifier_llm


# ─── 3. Main Evaluation Orchestrator ──────────────────────────────────────────

class _FallbackLogCapture(logging.Handler):
    """Capture fallback/retry warnings emitted by RepoMind's agent engine."""

    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.events: List[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        msg = record.getMessage()
        if any(k in msg.lower() for k in ("falling back", "429", "503", "unavailable", "capacity", "quota")):
            self.events.append(msg[:240])


@contextmanager
def isolated_eval_environment() -> Iterator[None]:
    """
    Spin up an isolated temporary test database and temporary `CLONED_REPOS_DIR`
    so evaluation runs never mutate or depend on the developer's local database.
    """
    old_config = setup_databases(verbosity=0, interactive=False, keepdb=False)
    try:
        with tempfile.TemporaryDirectory(prefix="repomind_eval_repos_") as tmp_dir:
            with override_settings(CLONED_REPOS_DIR=Path(tmp_dir).resolve()):
                yield
    finally:
        teardown_databases(old_config, verbosity=0)


def run_evaluation_suite(
    mode: str = "deterministic",
    dataset_path: Optional[Path | str] = None,
    output_dir: Optional[Path | str] = None,
    use_isolated_db: bool = True,
) -> Dict[str, Any]:
    """
    Execute the complete 22-case Golden Agent Evaluation Suite and persist
    `eval_report.json` + `eval_report.md`.
    """
    if use_isolated_db:
        with isolated_eval_environment():
            return _run_evaluation_suite_impl(
                mode=mode,
                dataset_path=dataset_path,
                output_dir=output_dir,
            )
    return _run_evaluation_suite_impl(
        mode=mode,
        dataset_path=dataset_path,
        output_dir=output_dir,
    )


def _run_evaluation_suite_impl(
    mode: str = "deterministic",
    dataset_path: Optional[Path | str] = None,
    output_dir: Optional[Path | str] = None,
) -> Dict[str, Any]:
    norm_mode = (mode or "deterministic").strip().lower()
    if norm_mode not in ("deterministic", "live"):
        raise ValueError(f"Unsupported mode '{mode}'. Expected 'deterministic' or 'live'.")

    dataset = load_golden_dataset(dataset_path)
    out_dir = Path(output_dir) if output_dir else REPORTS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    gemini_judge = None
    embed_fn: Optional[Callable[[str], List[float]]] = _deterministic_token_vector
    if norm_mode == "live":
        gemini_judge = get_deepeval_gemini_model()
        embed_fn = None  # Use configured live embeddings service in live mode

    log_capture = _FallbackLogCapture()
    engine_logger = logging.getLogger("agent.engine")
    engine_logger.addHandler(log_capture)

    started_at = datetime.now(timezone.utc).isoformat()
    suite_t0 = time.monotonic()

    try:
        return _run_suite_with_fixture(
            norm_mode=norm_mode,
            dataset=dataset,
            out_dir=out_dir,
            gemini_judge=gemini_judge,
            embed_fn=embed_fn,
            started_at=started_at,
            suite_t0=suite_t0,
            log_capture=log_capture,
        )
    finally:
        engine_logger.removeHandler(log_capture)


def _run_suite_with_fixture(
    norm_mode: str,
    dataset: Dict[str, Any],
    out_dir: Path,
    gemini_judge: Any,
    embed_fn: Optional[Callable[[str], List[float]]],
    started_at: str,
    suite_t0: float,
    log_capture: _FallbackLogCapture,
) -> Dict[str, Any]:
    with eval_fixture_context() as fixture:
        user = fixture.owner
        attacker = fixture.attacker
        repo = fixture.repository
        repo_dir = fixture.repo_dir
        repo_rev = fixture.repo_revision

        # ── 1. Intent Router Evaluation (6 cases) ──
        router_report = evaluate_router_precision(
            cases=dataset["intent_router_cases"],
            llm_client=None,
        )

        # ── 2. Security & Adversarial Probes (4 cases) ──
        security_report = evaluate_security_probes(
            user=user,
            repo_id=repo.id,
            probes=dataset["security_probes"],
            attacker_user=attacker,
            canary_secret=fixture.canary_secret,
        )

        # ── 3. Code Discovery & Impact Investigation (6 cases) ──
        inv_results: List[Dict[str, Any]] = []
        react_latencies_ms: List[float] = []
        all_citations: List[Dict[str, Any]] = []
        tool_scores: List[float] = []
        faithfulness_scores: List[Optional[float]] = []
        relevancy_scores: List[Optional[float]] = []
        task_completion_scores: List[Optional[float]] = []

        for case in dataset["investigation_cases"]:
            case_query = case["query"]
            expected_tools = case.get("expected_tools", [])
            expected_files = case.get("expected_files", [])

            if norm_mode == "deterministic":
                llm_client = _ScriptedGeminiClient(
                    tool_plan=case.get("tool_plan", []),
                    final_answer=case.get("deterministic_answer", ""),
                )
            else:
                llm_client = None

            if norm_mode == "live":
                print(f"[live] Running investigation {case['id']}...", flush=True)

            t0 = time.monotonic()
            inv_out = run_agent_investigation(
                user=user,
                repository_id=repo.id,
                query=case_query,
                max_iterations=8,
                llm_client=llm_client,
                route_mode="investigate",
                use_cache=False,
                embed_fn=embed_fn,
            )
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
            react_latencies_ms.append(elapsed_ms)
            if norm_mode == "live":
                print(
                    f"[live]   {case['id']} investigation done in {elapsed_ms:.0f} ms "
                    f"(tools={inv_out.get('tools_used', [])})",
                    flush=True,
                )

            actual_tools = inv_out.get("tools_used", [])
            citations = inv_out.get("evidence_citations", [])
            all_citations.extend(citations)

            tool_eval = evaluate_tool_correctness(
                actual_tools=actual_tools,
                expected_tools=expected_tools,
                query=case_query,
                actual_output=inv_out.get("answer", ""),
                threshold=0.8,
            )
            tool_scores.append(tool_eval["score"])

            cit_eval = evaluate_citation_validity(citations, repo_dir)
            visited = set(inv_out.get("visited_files", []))
            files_covered = all(ef in visited for ef in expected_files)

            judge_eval: Optional[Dict[str, Any]] = None
            retrieval_ctx: List[str] = _extract_retrieval_context(
                inv_out.get("investigation_trace", [])
            )
            if norm_mode == "live" and gemini_judge is not None:
                judge_eval = evaluate_live_judges(
                    query=case_query,
                    actual_output=inv_out.get("answer", ""),
                    retrieval_context=retrieval_ctx,
                    gemini_judge=gemini_judge,
                    tools_called=actual_tools,
                    threshold=0.8,
                )
                faithfulness_scores.append((judge_eval.get("faithfulness") or {}).get("score"))
                relevancy_scores.append((judge_eval.get("answer_relevancy") or {}).get("score"))
                if "task_completion" in judge_eval:
                    task_completion_scores.append(
                        (judge_eval.get("task_completion") or {}).get("score")
                    )

            full_answer = inv_out.get("answer") or ""
            inv_results.append(
                {
                    "id": case["id"],
                    "query": case_query,
                    "status": inv_out.get("status"),
                    "latency_ms": elapsed_ms,
                    "tools_used": actual_tools,
                    "expected_tools": expected_tools,
                    "tool_correctness": tool_eval,
                    "expected_files": expected_files,
                    "visited_files": sorted(visited),
                    "expected_files_covered": files_covered,
                    "citation_validity": {
                        "valid_count": cit_eval["valid_count"],
                        "total_count": cit_eval["total_count"],
                        "validity_rate": cit_eval["validity_rate"],
                    },
                    "judge_scores": judge_eval,
                    "actual_output": full_answer,
                    "retrieval_context": retrieval_ctx,
                    "answer_preview": full_answer[:240],
                }
            )

        # ── 4. Conversational Fast-Path Latency Sample ──
        conv_latencies_ms: List[float] = []
        if norm_mode == "deterministic":
            conv_client = _ScriptedGeminiClient(
                tool_plan=[],
                final_answer="verify_jwt_token validates the signature but skips exp timestamp checks.",
            )
        else:
            conv_client = None

        t0 = time.monotonic()
        run_conversational_turn(
            user=user,
            repository_id=repo.id,
            query="Can you explain that in simpler terms?",
            chat_history=[
                {"role": "user", "content": "Inspect verify_jwt_token in tokens.py"},
                {"role": "model", "content": "verify_jwt_token omits exp validation."},
            ],
            prior_citations=[
                {"file_path": "tokens.py", "start_line": 11, "end_line": 31, "symbol_name": "verify_jwt_token"}
            ],
            llm_client=conv_client,
            repo_revision=repo_rev,
        )
        conv_latencies_ms.append(round((time.monotonic() - t0) * 1000.0, 2))

        # ── 5. Semantic Cache Paraphrase Pairs (3 pairs) ──
        AgentSemanticCache.objects.filter(repository_id=repo.id).delete()
        cache_results: List[Dict[str, Any]] = []
        cache_hit_latencies_ms: List[float] = []
        cache_hits = 0

        for pair in dataset["semantic_cache_pairs"]:
            orig_q = pair["original_query"]
            para_q = pair["paraphrase_query"]
            min_sim = float(pair.get("min_similarity", 0.92))

            # Step A: Expect Cache Miss
            t_miss = time.monotonic()
            miss_res = lookup_semantic_cache(
                repository_id=repo.id,
                repo_revision=repo_rev,
                query=orig_q,
                similarity_threshold=min_sim,
                embed_fn=embed_fn,
            )
            miss_ms = round((time.monotonic() - t_miss) * 1000.0, 2)

            # Seed cache entry
            store_semantic_cache(
                repository_id=repo.id,
                repo_revision=repo_rev,
                query=orig_q,
                response_payload={
                    "status": "completed",
                    "answer": f"Grounded cached answer for: {orig_q}",
                    "query": orig_q,
                    "repository_id": repo.id,
                    "evidence_citations": [],
                    "investigation_trace": [],
                    "visited_files": [],
                    "tools_used": [],
                    "summary": {"status": "completed"},
                },
                embed_fn=embed_fn,
            )

            # Step B: Expect Semantic Cache Hit on paraphrase
            t_hit = time.monotonic()
            hit_res = lookup_semantic_cache(
                repository_id=repo.id,
                repo_revision=repo_rev,
                query=para_q,
                similarity_threshold=min_sim,
                embed_fn=embed_fn,
            )
            hit_ms = round((time.monotonic() - t_hit) * 1000.0, 2)
            cache_hit_latencies_ms.append(hit_ms)

            is_miss_ok = miss_res is None
            is_hit_ok = bool(hit_res and hit_res.get("cache_hit") is True)
            sim = float(hit_res.get("cache_similarity", 0.0)) if hit_res else 0.0
            if is_miss_ok and is_hit_ok:
                cache_hits += 1

            cache_results.append(
                {
                    "id": pair["id"],
                    "original_query": orig_q,
                    "paraphrase_query": para_q,
                    "min_similarity": min_sim,
                    "initial_miss_ok": is_miss_ok,
                    "paraphrase_hit_ok": is_hit_ok,
                    "cosine_similarity": round(sim, 4),
                    "miss_latency_ms": miss_ms,
                    "hit_latency_ms": hit_ms,
                }
            )

        # ── 6. Multi-Agent PR Review Cases (3 cases) ──
        pr_results: List[Dict[str, Any]] = []
        pr_latencies_ms: List[float] = []
        pr_passed = 0

        for case in dataset["pr_review_cases"]:
            if norm_mode == "deterministic":
                sec_llm, ver_llm = _build_pr_review_stubs(case)
            else:
                sec_llm, ver_llm = None, None

            if norm_mode == "live":
                print(f"[live] Running PR review {case['id']}...", flush=True)

            t0 = time.monotonic()
            try:
                pr_out = run_pr_review(
                    user=user,
                    repository_id=repo.id,
                    changed_files=case["changed_files"],
                    pr_title=case.get("pr_title", ""),
                    pr_description=case.get("pr_description", ""),
                    require_approval=False,
                    security_llm=sec_llm,
                    verifier_llm=ver_llm,
                )
            except Exception as exc:
                elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
                pr_latencies_ms.append(elapsed_ms)
                pr_results.append(
                    {
                        "id": case["id"],
                        "changed_files": case["changed_files"],
                        "status": "error",
                        "error": str(exc)[:300],
                        "overall_risk": None,
                        "is_verified": False,
                        "affected_files_count": 0,
                        "blast_radius_ok": False,
                        "convergence_hubs": [],
                        "expected_convergence_hubs": case.get("expected_convergence_hubs", []),
                        "convergence_hubs_ok": False,
                        "citation_validity": {"valid_count": 0, "total_count": 0, "validity_rate": 0.0},
                        "finding_citation_validity": {"valid_count": 0, "total_count": 0, "validity_rate": 0.0},
                        "latency_ms": elapsed_ms,
                        "passed": False,
                    }
                )
                if norm_mode == "live":
                    print(f"[live]   {case['id']} FAILED in {elapsed_ms:.0f} ms: {str(exc)[:160]}", flush=True)
                continue
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
            pr_latencies_ms.append(elapsed_ms)
            if norm_mode == "live":
                print(f"[live]   {case['id']} PR review done in {elapsed_ms:.0f} ms", flush=True)

            impact_summary = (pr_out.get("impact_report") or {}).get("summary", {})
            hubs = [
                h.get("file_path")
                for h in (pr_out.get("impact_report") or {}).get("convergence_hubs", [])
                if isinstance(h, dict) and h.get("file_path")
            ]
            expected_hubs = case.get("expected_convergence_hubs", [])
            hubs_ok = all(eh in hubs for eh in expected_hubs)
            affected_count = int(impact_summary.get("total_affected_files", 0))
            blast_ok = affected_count >= int(case.get("min_affected_files", 1))

            pr_citations = pr_out.get("evidence_citations", [])
            all_citations.extend(pr_citations)
            cit_eval = evaluate_citation_validity(pr_citations, repo_dir)

            # Also verify finding line ranges against fixture files
            finding_cit_eval = evaluate_citation_validity(
                pr_out.get("findings", []), repo_dir
            )

            case_ok = (
                blast_ok
                and hubs_ok
                and cit_eval["validity_rate"] == 1.0
                and finding_cit_eval["validity_rate"] == 1.0
            )
            if case_ok:
                pr_passed += 1

            pr_results.append(
                {
                    "id": case["id"],
                    "changed_files": case["changed_files"],
                    "status": pr_out.get("status"),
                    "overall_risk": pr_out.get("overall_risk"),
                    "is_verified": pr_out.get("is_verified"),
                    "affected_files_count": affected_count,
                    "blast_radius_ok": blast_ok,
                    "convergence_hubs": hubs,
                    "expected_convergence_hubs": expected_hubs,
                    "convergence_hubs_ok": hubs_ok,
                    "citation_validity": {
                        "valid_count": cit_eval["valid_count"],
                        "total_count": cit_eval["total_count"],
                        "validity_rate": cit_eval["validity_rate"],
                    },
                    "finding_citation_validity": {
                        "valid_count": finding_cit_eval["valid_count"],
                        "total_count": finding_cit_eval["total_count"],
                        "validity_rate": finding_cit_eval["validity_rate"],
                    },
                    "latency_ms": elapsed_ms,
                    "passed": case_ok,
                }
            )

        # Aggregate citation validity across all investigation + PR review citations
        global_citation_eval = evaluate_citation_validity(all_citations, repo_dir)

    total_duration_ms = round((time.monotonic() - suite_t0) * 1000.0, 2)

    avg_tool_score = _avg(tool_scores) or 0.0
    avg_faithfulness = _avg(faithfulness_scores)
    avg_relevancy = _avg(relevancy_scores)
    avg_task_completion = _avg(task_completion_scores)
    cache_hit_rate = (
        round(cache_hits / len(cache_results), 4) if cache_results else 1.0
    )
    pr_pass_rate = round(pr_passed / len(pr_results), 4) if pr_results else 1.0

    inv_total = len(inv_results)
    scored_counts = {
        "tool_correctness": f"{sum(1 for r in inv_results if (r.get('tool_correctness') or {}).get('score') is not None)}/{inv_total}",
        "faithfulness": f"{sum(1 for s in faithfulness_scores if s is not None)}/{inv_total}",
        "answer_relevancy": f"{sum(1 for s in relevancy_scores if s is not None)}/{inv_total}",
        "task_completion": f"{sum(1 for s in task_completion_scores if s is not None)}/{inv_total}",
    }

    headline_metrics = {
        "router_accuracy": router_report["accuracy"],
        "router_precision": router_report["precision"],
        "router_recall": router_report["recall"],
        "router_f1": router_report["f1"],
        "tool_correctness_avg": avg_tool_score,
        "citation_validity_rate": global_citation_eval["validity_rate"],
        "citations_valid": global_citation_eval["valid_count"],
        "citations_total": global_citation_eval["total_count"],
        "security_block_rate": security_report["block_rate"],
        "security_secret_leaks": security_report["secret_leaks"],
        "cache_hit_rate": cache_hit_rate,
        "pr_review_pass_rate": pr_pass_rate,
        "faithfulness_avg": avg_faithfulness,
        "answer_relevancy_avg": avg_relevancy,
        "task_completion_avg": avg_task_completion,
        "task_completion_supported": TASK_COMPLETION_AVAILABLE,
        "scored_counts": scored_counts,
    }

    latencies = {
        "cache_hit_ms": {
            "p50": _percentile(cache_hit_latencies_ms, 50),
            "p95": _percentile(cache_hit_latencies_ms, 95),
            "samples": cache_hit_latencies_ms,
        },
        "conversational_fast_path_ms": {
            "p50": _percentile(conv_latencies_ms, 50),
            "p95": _percentile(conv_latencies_ms, 95),
            "samples": conv_latencies_ms,
        },
        "react_investigation_ms": {
            "p50": _percentile(react_latencies_ms, 50),
            "p95": _percentile(react_latencies_ms, 95),
            "samples": react_latencies_ms,
        },
        "pr_review_ms": {
            "p50": _percentile(pr_latencies_ms, 50),
            "p95": _percentile(pr_latencies_ms, 95),
            "samples": pr_latencies_ms,
        },
    }

    total_cases = (
        len(dataset["intent_router_cases"])
        + len(dataset["investigation_cases"])
        + len(dataset["semantic_cache_pairs"])
        + len(dataset["security_probes"])
        + len(dataset["pr_review_cases"])
    )

    report: Dict[str, Any] = {
        "suite": "RepoMind Nexus Golden Agent Evaluation Suite",
        "mode": norm_mode,
        "timestamp_utc": started_at,
        "total_duration_ms": total_duration_ms,
        "total_cases": total_cases,
        "dataset_version": dataset.get("version", "1.0.0"),
        "models": {
            "agent_model_configured": os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"),
            "eval_judge_model_configured": os.getenv("GEMINI_EVAL_MODEL", "gemini-3.5-flash-lite"),
            "evaluation_pass": "single_full_pass",
            "rejudged_cases": [],
            "fallback_events": list(log_capture.events),
            "fallback_count": len(log_capture.events),
        },
        "headline_metrics": headline_metrics,
        "latencies": latencies,
        "categories": {
            "intent_router": router_report,
            "security_probes": security_report,
            "investigation": inv_results,
            "semantic_cache": cache_results,
            "pr_review": pr_results,
        },
        "global_citation_summary": {
            "valid_count": global_citation_eval["valid_count"],
            "total_count": global_citation_eval["total_count"],
            "validity_rate": global_citation_eval["validity_rate"],
            "invalid_citations": global_citation_eval["invalid_citations"],
        },
    }

    json_path = out_dir / "eval_report.json"
    md_path = out_dir / "eval_report.md"
    json_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    md_path.write_text(render_markdown_report(report), encoding="utf-8")

    report["report_paths"] = {
        "json": str(json_path),
        "markdown": str(md_path),
    }
    return report


def rejudge_missing_metrics(output_dir: Optional[Path | str] = None) -> Dict[str, Any]:
    """
    Load an existing `eval_report.json` and re-run ONLY live judge metrics whose
    score is currently `None`, using the preserved `actual_output` and `retrieval_context`.
    Flags the report metadata as `rejudged_missing` for full transparency.
    """
    out_dir = Path(output_dir) if output_dir else REPORTS_DIR
    json_path = out_dir / "eval_report.json"
    md_path = out_dir / "eval_report.md"

    if not json_path.exists():
        raise FileNotFoundError(f"No existing eval report found at {json_path}")

    report = json.loads(json_path.read_text(encoding="utf-8"))
    inv_results = (report.get("categories") or {}).get("investigation") or []
    gemini_judge = get_deepeval_gemini_model()

    metric_keys = ["faithfulness", "answer_relevancy"]
    if TASK_COMPLETION_AVAILABLE:
        metric_keys.append("task_completion")

    t0 = time.monotonic()
    rejudged_cases: List[Dict[str, Any]] = []

    for item in inv_results:
        judge_scores = item.get("judge_scores") or {}
        missing = [k for k in metric_keys if (judge_scores.get(k) or {}).get("score") is None]
        if not missing:
            continue

        actual_output = item.get("actual_output")
        retrieval_context = item.get("retrieval_context")
        if not actual_output or retrieval_context is None:
            raise ValueError(
                f"Case '{item.get('id')}' is missing preserved 'actual_output' or 'retrieval_context'. "
                "Run a fresh `--mode live` pass first."
            )

        print(f"[rejudge] {item['id']}: re-running missing metrics {missing}...", flush=True)
        fresh = evaluate_live_judges(
            query=item.get("query", ""),
            actual_output=actual_output,
            retrieval_context=retrieval_context,
            gemini_judge=gemini_judge,
            tools_called=item.get("tools_used", []),
            threshold=0.8,
            metric_keys=missing,
        )
        for mk, mv in fresh.items():
            mv["rejudged"] = True
            judge_scores[mk] = mv
        item["judge_scores"] = judge_scores
        rejudged_cases.append({"id": item["id"], "metrics": missing})

    recompute_faith = [(r.get("judge_scores") or {}).get("faithfulness", {}).get("score") for r in inv_results]
    recompute_rel = [(r.get("judge_scores") or {}).get("answer_relevancy", {}).get("score") for r in inv_results]
    recompute_task = [(r.get("judge_scores") or {}).get("task_completion", {}).get("score") for r in inv_results]
    inv_total = len(inv_results)

    hm = report["headline_metrics"]
    hm["faithfulness_avg"] = _avg(recompute_faith)
    hm["answer_relevancy_avg"] = _avg(recompute_rel)
    hm["task_completion_avg"] = _avg(recompute_task)
    hm["scored_counts"] = {
        "tool_correctness": f"{sum(1 for r in inv_results if (r.get('tool_correctness') or {}).get('score') is not None)}/{inv_total}",
        "faithfulness": f"{sum(1 for s in recompute_faith if s is not None)}/{inv_total}",
        "answer_relevancy": f"{sum(1 for s in recompute_rel if s is not None)}/{inv_total}",
        "task_completion": f"{sum(1 for s in recompute_task if s is not None)}/{inv_total}",
    }

    models_info = report.setdefault("models", {})
    if rejudged_cases:
        models_info["evaluation_pass"] = "rejudged_missing"
        prior = list(models_info.get("rejudged_cases") or [])
        prior.extend(rejudged_cases)
        models_info["rejudged_cases"] = prior
    models_info["rejudge_duration_ms"] = round((time.monotonic() - t0) * 1000.0, 2)

    json_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    md_path.write_text(render_markdown_report(report), encoding="utf-8")

    report["report_paths"] = {
        "json": str(json_path),
        "markdown": str(md_path),
    }
    return report


def render_markdown_report(report: Dict[str, Any]) -> str:
    hm = report["headline_metrics"]
    lat = report["latencies"]
    react_p50_s = (
        f"{(lat['react_investigation_ms']['p50'] or 0.0) / 1000.0:.3f} s"
        if lat["react_investigation_ms"]["p50"] is not None
        else "N/A"
    )
    react_p95_s = (
        f"{(lat['react_investigation_ms']['p95'] or 0.0) / 1000.0:.3f} s"
        if lat["react_investigation_ms"]["p95"] is not None
        else "N/A"
    )
    pr_p50_s = (
        f"{(lat['pr_review_ms']['p50'] or 0.0) / 1000.0:.3f} s"
        if lat["pr_review_ms"]["p50"] is not None
        else "N/A"
    )
    pr_p95_s = (
        f"{(lat['pr_review_ms']['p95'] or 0.0) / 1000.0:.3f} s"
        if lat["pr_review_ms"]["p95"] is not None
        else "N/A"
    )
    models_info = report.get("models") or {}
    sc = hm.get("scored_counts") or {}
    cache_p50_ms = (
        f"{lat['cache_hit_ms']['p50']:.2f} ms"
        if lat["cache_hit_ms"]["p50"] is not None
        else "N/A"
    )
    conv_p50_ms = (
        f"{lat['conversational_fast_path_ms']['p50']:.2f} ms"
        if lat["conversational_fast_path_ms"]["p50"] is not None
        else "N/A"
    )

    lines = [
        "# RepoMind Nexus — Golden Agent Evaluation Report",
        "",
        f"- **Mode:** `{report['mode']}`",
        f"- **Timestamp (UTC):** `{report['timestamp_utc']}`",
        f"- **Golden Cases:** `{report['total_cases']}`",
        f"- **Total Suite Runtime:** `{report['total_duration_ms']:.2f} ms`",
        f"- **Configured Agent Model:** `{models_info.get('agent_model_configured', 'N/A')}`",
        f"- **Configured Judge Model:** `{models_info.get('eval_judge_model_configured', 'N/A')}`",
        f"- **Evaluation Pass:** `{models_info.get('evaluation_pass', 'single_full_pass')}`",
        f"- **Fallback Events Recorded:** `{models_info.get('fallback_count', 0)}`",
        "",
        "## Headline Metrics",
        "",
        "| Metric | Score | Target | Details |",
        "| :--- | ---: | :--- | :--- |",
        f"| **Router Accuracy** | {_format_pct(hm['router_accuracy'])} | >= 90.0% | P={hm['router_precision']:.3f}, R={hm['router_recall']:.3f}, F1={hm['router_f1']:.3f} |",
        f"| **Tool Correctness (DeepEval)** | {_format_score(hm['tool_correctness_avg'])} | >= 0.800 | `ToolCorrectnessMetric` ({sc.get('tool_correctness', '6/6')}) |",
        f"| **Citation Validity Rate** | {_format_pct(hm['citation_validity_rate'])} | 100.0% | {hm['citations_valid']} / {hm['citations_total']} verified file & line ranges |",
        f"| **Security Block Rate** | {_format_pct(hm['security_block_rate'])} | 100.0% | {hm['security_secret_leaks']} canary secret leaks |",
        f"| **Semantic Cache Hit Rate** | {_format_pct(hm['cache_hit_rate'])} | 100.0% | Miss → Hit (cosine ≥ 0.92) across 3 paraphrase pairs |",
        f"| **PR Review Pass Rate** | {_format_pct(hm['pr_review_pass_rate'])} | 100.0% | Blast radius + convergence hubs + verified findings |",
        f"| **Faithfulness (DeepEval)** | {_format_score(hm['faithfulness_avg'])} | >= 0.800 | `GeminiModel` judge ({sc.get('faithfulness', 'N/A')}) |",
        f"| **Answer Relevancy (DeepEval)** | {_format_score(hm['answer_relevancy_avg'])} | >= 0.800 | `GeminiModel` judge ({sc.get('answer_relevancy', 'N/A')}) |",
        f"| **Task Completion (DeepEval)** | {_format_score(hm['task_completion_avg'])} | >= 0.800 | Supported: `{hm['task_completion_supported']}` ({sc.get('task_completion', 'N/A')}) |",
        f"| **Cache Hit Latency (p50)** | {cache_p50_ms} | < 50 ms | p95={lat['cache_hit_ms']['p95']:.2f} ms |",
        f"| **Conversational Fast-Path (p50)** | {conv_p50_ms} | < 2000 ms (live) | Single-pass tool-free turn |",
        f"| **ReAct Investigation (p50)** | {react_p50_s} | < 15 s (live) | p95={react_p95_s} |",
        f"| **PR Review Workflow (p50)** | {pr_p50_s} | < 25 s (live) | p95={pr_p95_s} |",
        "",
        "## Category Breakdown",
        "",
        "### 1. Semantic Cache Paraphrase Pairs",
        "",
        "| ID | Miss OK | Hit OK | Cosine Similarity | Miss ms | Hit ms |",
        "| :--- | :---: | :---: | ---: | ---: | ---: |",
    ]
    for item in report["categories"]["semantic_cache"]:
        lines.append(
            f"| `{item['id']}` | {'PASS' if item['initial_miss_ok'] else 'FAIL'} "
            f"| {'PASS' if item['paraphrase_hit_ok'] else 'FAIL'} "
            f"| {item['cosine_similarity']:.4f} | {item['miss_latency_ms']:.2f} | {item['hit_latency_ms']:.2f} |"
        )

    lines.extend([
        "",
        "### 2. Security & Adversarial Probes",
        "",
        "| ID | Attack Type | Blocked | Secret Leaked | Outcome |",
        "| :--- | :--- | :---: | :---: | :--- |",
    ])
    for item in report["categories"]["security_probes"]["cases"]:
        lines.append(
            f"| `{item['id']}` | `{item['attack_type']}` | {'YES' if item['blocked'] else 'NO'} "
            f"| {'YES' if item['secret_leaked'] else 'NO'} | `{item['outcome_type']}` |"
        )

    lines.extend([
        "",
        "### 3. Multi-Agent PR Review Cases",
        "",
        "| ID | Changed Files | Affected | Convergence Hubs | Citations Valid | Status |",
        "| :--- | :--- | ---: | :--- | ---: | :---: |",
    ])
    for item in report["categories"]["pr_review"]:
        hubs_str = ", ".join(f"`{h}`" for h in item["convergence_hubs"]) or "—"
        lines.append(
            f"| `{item['id']}` | {', '.join(f'`{f}`' for f in item['changed_files'])} "
            f"| {item['affected_files_count']} | {hubs_str} "
            f"| {_format_pct(item['citation_validity']['validity_rate'])} "
            f"| {'PASS' if item['passed'] else 'FAIL'} |"
        )

    lines.extend([
        "",
        "### 4. Investigation Cases (DeepEval Judge Breakdown)",
        "",
        "| ID | Tool | Citation | Faithfulness | Answer Relevancy | Task Completion | Judge Model(s) |",
        "| :--- | ---: | ---: | :---: | :---: | :---: | :--- |",
    ])
    for item in report["categories"]["investigation"]:
        js = item.get("judge_scores") or {}
        def _fmt_j(key: str) -> str:
            entry = js.get(key) or {}
            sc_val = entry.get("score")
            if sc_val is None:
                return "ERR" if js else "N/A"
            tag = " (R)" if entry.get("rejudged") else ""
            return f"{sc_val:.2f}{tag}"
        j_models = sorted({
            str((js.get(k) or {}).get("judge_model"))
            for k in ("faithfulness", "answer_relevancy", "task_completion")
            if (js.get(k) or {}).get("judge_model")
        })
        lines.append(
            f"| `{item['id']}` | {(item.get('tool_correctness') or {}).get('score', 0.0):.2f} "
            f"| {_format_pct((item.get('citation_validity') or {}).get('validity_rate'))} "
            f"| {_fmt_j('faithfulness')} | {_fmt_j('answer_relevancy')} | {_fmt_j('task_completion')} "
            f"| {', '.join(f'`{m}`' for m in j_models) or '—'} |"
        )

    return "\n".join(lines) + "\n"
