"""
Single-Agent (ReAct) vs. Multi-Agent (3-Agent LangGraph) PR Review Comparison Benchmark.

Measures accuracy, citation validity, latency, LLM call count, and token usage
side-by-side without modifying any production agent file:
- Arm A (`single_agent`): `run_agent_investigation` with a strong, fair PR audit prompt
  and `TokenCountingGenAIClient` proxy.
- Arm B (`multi_agent`): `run_pr_review(require_approval=False)` with instrumented
  `ChatGoogleGenerativeAI` wrappers using `include_raw=True`.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "YES")

from langchain_google_genai import ChatGoogleGenerativeAI

from agent.engine import run_agent_investigation
from agent.pr_review_graph import (
    SecurityAuditOutput,
    SecurityFinding,
    VerificationResult,
    run_pr_review,
)

from .fixture_repo import eval_fixture_context
from .metrics import (
    TASK_COMPLETION_AVAILABLE,
    _backoff_with_jitter,
    _is_transient_gemini_error,
    evaluate_citation_validity,
    evaluate_live_judges,
    get_deepeval_gemini_model,
    get_judge_fallback_models,
)
from .runner import (
    EVALS_DIR,
    REPORTS_DIR,
    _FakeCandidate,
    _FakeContent,
    _FakeFunctionCall,
    _FakePart,
    _FakeResponse,
    _avg,
    _extract_retrieval_context,
    _percentile,
    isolated_eval_environment,
)

DEFAULT_COMPARISON_DATASET_PATH = EVALS_DIR / "pr_comparison_dataset.json"

_INLINE_CITATION_RE = re.compile(
    r"(?P<path>[A-Za-z0-9_./-]+\.(?:py|ts|tsx|js|jsx)):L?(?P<start>\d+)(?:\s*-\s*L?(?P<end>\d+))?"
)
_MARKDOWN_LINE_CITATION_RE = re.compile(
    r"`(?P<path>[A-Za-z0-9_./-]+\.(?:py|ts|tsx|js|jsx))`\s*\((?:`[^`]*`,\s*)?lines?\s+(?P<start>\d+)(?:\s*-\s*(?P<end>\d+))?\)",
    re.IGNORECASE,
)


# ─── 1. Token & Call Accumulator + Zero-Touch Instrumentation ────────────────

@dataclass
class TokenUsageStats:
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    retries: int = 0

    def record(self, input_tokens: int, output_tokens: int, total_tokens: int) -> None:
        self.llm_calls += 1
        inp = int(input_tokens or 0)
        out = int(output_tokens or 0)
        tot = int(total_tokens or 0) or (inp + out)
        self.input_tokens += inp
        self.output_tokens += out
        self.total_tokens += tot

    def to_dict(self) -> Dict[str, int]:
        return {
            "llm_calls": self.llm_calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "retries": self.retries,
        }


class _TokenCountingModelsProxy:
    def __init__(self, real_models: Any, stats: TokenUsageStats):
        self._real_models = real_models
        self._stats = stats

    def generate_content(self, *args: Any, **kwargs: Any) -> Any:
        response = self._real_models.generate_content(*args, **kwargs)
        usage = getattr(response, "usage_metadata", None)
        inp = int(getattr(usage, "prompt_token_count", 0) or 0)
        out = int(getattr(usage, "candidates_token_count", 0) or 0)
        tot = int(getattr(usage, "total_token_count", 0) or 0) or (inp + out)
        self._stats.record(inp, out, tot)
        return response


class TokenCountingGenAIClient:
    """
    Zero-touch proxy around `google.genai.Client` passed via `llm_client=`.
    Counts every `models.generate_content(...)` call and accumulates token usage
    from `response.usage_metadata`.
    """

    def __init__(self, real_client: Any, stats: Optional[TokenUsageStats] = None):
        self._real_client = real_client
        self.stats = stats if stats is not None else TokenUsageStats()
        self.models = _TokenCountingModelsProxy(real_client.models, self.stats)


class _InstrumentedStructuredRunnable:
    def __init__(
        self,
        model_candidates: List[str],
        api_key: str,
        schema_cls: type,
        stats: TokenUsageStats,
        max_retries_per_model: int = 2,
    ):
        self._model_candidates = list(model_candidates)
        self._api_key = api_key
        self._schema_cls = schema_cls
        self._stats = stats
        self._max_retries_per_model = max_retries_per_model

    def _build_chat_model(self, model_name: str) -> ChatGoogleGenerativeAI:
        # Omit `temperature` on Gemini 3.x models to avoid fixed-sampling warnings.
        kwargs: Dict[str, Any] = {
            "model": model_name,
            "google_api_key": self._api_key,
        }
        if not model_name.startswith("gemini-3"):
            kwargs["temperature"] = 0.1
        return ChatGoogleGenerativeAI(**kwargs)

    def invoke(self, messages: Any, **invoke_kwargs: Any) -> Any:
        last_err: Optional[Exception] = None
        for model_name in self._model_candidates:
            chat_model = self._build_chat_model(model_name)
            runnable = chat_model.with_structured_output(
                self._schema_cls, include_raw=True
            )
            for retry_i in range(self._max_retries_per_model):
                try:
                    raw_bundle = runnable.invoke(messages, **invoke_kwargs)
                    if isinstance(raw_bundle, dict) and "raw" in raw_bundle:
                        raw_msg = raw_bundle.get("raw")
                        parsed = raw_bundle.get("parsed")
                        usage = getattr(raw_msg, "usage_metadata", None) or {}
                        if isinstance(usage, dict):
                            inp = int(usage.get("input_tokens", 0) or 0)
                            out = int(usage.get("output_tokens", 0) or 0)
                            tot = int(usage.get("total_tokens", 0) or 0) or (inp + out)
                        else:
                            inp = int(getattr(usage, "input_tokens", 0) or 0)
                            out = int(getattr(usage, "output_tokens", 0) or 0)
                            tot = int(getattr(usage, "total_tokens", 0) or 0) or (inp + out)
                        self._stats.record(inp, out, tot)
                        if parsed is None:
                            parsing_err = raw_bundle.get("parsing_error")
                            raise ValueError(
                                f"Structured output parsing failed for {self._schema_cls.__name__}: {parsing_err}"
                            )
                        return parsed
                    self._stats.record(0, 0, 0)
                    return raw_bundle
                except Exception as exc:
                    last_err = exc
                    if _is_transient_gemini_error(exc) and retry_i < (self._max_retries_per_model - 1):
                        self._stats.retries += 1
                        time.sleep(_backoff_with_jitter(retry_i))
                        continue
                    if _is_transient_gemini_error(exc):
                        self._stats.retries += 1
                        time.sleep(_backoff_with_jitter(0, base_sec=1.0, cap_sec=3.0))
                        break
                    raise
        if last_err is not None:
            raise last_err
        raise RuntimeError(f"All PR review models failed for {self._schema_cls.__name__}.")


class _InstrumentedChatModelWrapper:
    def __init__(
        self,
        model_candidates: List[str],
        api_key: str,
        stats: TokenUsageStats,
    ):
        self._model_candidates = list(model_candidates)
        self._api_key = api_key
        self._stats = stats

    def with_structured_output(self, schema_cls: type, **kwargs: Any) -> _InstrumentedStructuredRunnable:
        return _InstrumentedStructuredRunnable(
            model_candidates=self._model_candidates,
            api_key=self._api_key,
            schema_cls=schema_cls,
            stats=self._stats,
        )


def build_instrumented_pr_llms(
    model_name: Optional[str] = None,
    api_key: Optional[str] = None,
    stats: Optional[TokenUsageStats] = None,
) -> Tuple[Any, Any, TokenUsageStats]:
    """
    Build instrumented `(security_llm, verifier_llm, stats)` sharing a single
    `TokenUsageStats` accumulator for `run_pr_review(...)`.
    """
    resolved_key = (api_key or os.getenv("GEMINI_API_KEY", "")).strip()
    if not resolved_key:
        raise RuntimeError("GEMINI_API_KEY is required for live PR review comparison.")
    primary = (model_name or os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")).strip()
    candidates = get_judge_fallback_models(primary)
    acc = stats if stats is not None else TokenUsageStats()
    sec_llm = _InstrumentedChatModelWrapper(candidates, resolved_key, acc)
    ver_llm = _InstrumentedChatModelWrapper(candidates, resolved_key, acc)
    return sec_llm, ver_llm, acc


# ─── 2. Fair Single-Agent Prompt & Deterministic Doubles ──────────────────────

def build_single_agent_pr_prompt(case: Dict[str, Any]) -> str:
    """
    Build a strong, fair single-agent PR audit prompt giving Arm A the exact same
    metadata, tool obligations, and citation format as the 3-agent LangGraph pipeline.
    """
    changed_files = case.get("changed_files", [])
    files_str = ", ".join(f"`{f}`" for f in changed_files)
    impact_tool = (
        "analyze_file_impact" if len(changed_files) == 1 else "analyze_multi_file_impact"
    )
    return (
        f"Perform a thorough Pull Request security and bug review.\n\n"
        f"- **PR Title:** {case.get('pr_title', '')}\n"
        f"- **PR Description:** {case.get('pr_description', '')}\n"
        f"- **Changed Files ({len(changed_files)}):** {files_str}\n\n"
        f"Follow these steps before writing your final answer:\n"
        f"1. Run `{impact_tool}` on the changed file(s) to determine downstream affected files "
        f"and identify any multi-file convergence hubs.\n"
        f"2. Inspect every changed file's symbols and implementation using `get_file_symbols` "
        f"and `read_symbol` (or `read_file`).\n"
        f"3. Identify genuine security vulnerabilities, correctness bugs, regressions, "
        f"and missing error handling.\n"
        f"4. Return a structured PR review report stating:\n"
        f"   - **Overall Risk** (`low`, `medium`, `high`, or `critical`)\n"
        f"   - **Affected Files** and **Convergence Hubs** (explicitly naming each hub file or 'None')\n"
        f"   - Every finding with an exact inline citation formatted as `file_path:Lstart-Lend` "
        f"(e.g. `tokens.py:L11-L31`), severity, description, and fix recommendation."
    )


class _DeterministicUsageMetadata:
    def __init__(self, prompt_tokens: int, candidate_tokens: int):
        self.prompt_token_count = prompt_tokens
        self.candidates_token_count = candidate_tokens
        self.total_token_count = prompt_tokens + candidate_tokens


class _DeterministicFakeResponse(_FakeResponse):
    def __init__(
        self,
        text: str = "",
        function_calls: Optional[List[_FakeFunctionCall]] = None,
        prompt_tokens: int = 420,
        candidate_tokens: int = 180,
    ):
        super().__init__(text=text, function_calls=function_calls)
        self.usage_metadata = _DeterministicUsageMetadata(prompt_tokens, candidate_tokens)


class _DeterministicSingleAgentModels:
    def __init__(self, case: Dict[str, Any]):
        changed = case["changed_files"]
        plan: List[Tuple[str, Dict[str, Any]]] = []
        if len(changed) == 1:
            plan.append(("analyze_file_impact", {"file_path": changed[0], "max_depth": 6}))
        else:
            plan.append(("analyze_multi_file_impact", {"file_paths": changed, "max_depth": 6}))
        for fp in changed:
            plan.append(("get_file_symbols", {"file_path": fp}))
            plan.append(("read_file", {"file_path": fp, "start_line": 1, "end_line": 120}))
        self._plan = plan
        self._final_answer = case.get("deterministic_single_answer", "Review complete.")
        self._idx = 0

    def generate_content(self, model: str, contents: Any, config: Any) -> _DeterministicFakeResponse:
        if self._idx < len(self._plan):
            tool_name, tool_args = self._plan[self._idx]
            self._idx += 1
            return _DeterministicFakeResponse(
                text=f"Calling {tool_name} to inspect PR changes.",
                function_calls=[_FakeFunctionCall(tool_name, tool_args)],
                prompt_tokens=380 + (self._idx * 65),
                candidate_tokens=95,
            )
        return _DeterministicFakeResponse(
            text=self._final_answer,
            prompt_tokens=920,
            candidate_tokens=320,
        )


class _DeterministicSingleAgentClient:
    def __init__(self, case: Dict[str, Any]):
        self.models = _DeterministicSingleAgentModels(case)


def _build_deterministic_pr_llms(case: Dict[str, Any]) -> Tuple[Any, Any, TokenUsageStats]:
    stats = TokenUsageStats()
    seeded = [SecurityFinding(**f) for f in case.get("deterministic_findings", [])]
    overall_risk = case.get("deterministic_overall_risk", "medium")

    def security_llm(_payload: Dict[str, Any]) -> SecurityAuditOutput:
        stats.record(input_tokens=1150, output_tokens=360, total_tokens=1510)
        return SecurityAuditOutput(
            overall_risk=overall_risk,
            summary=f"Found {len(seeded)} security/correctness issue(s).",
            findings=seeded,
        )

    def verifier_llm(payload: Dict[str, Any]) -> VerificationResult:
        checks = payload.get("deterministic_checks", [])
        all_ok = all(c.get("file_exists") and c.get("line_range_valid") for c in checks)
        stats.record(input_tokens=880, output_tokens=210, total_tokens=1090)
        return VerificationResult(
            is_verified=all_ok,
            verified_findings=seeded if all_ok else [],
            missing_evidence=[] if all_ok else ["Invalid citation line range."],
            verifier_notes="Verified all finding citations." if all_ok else "Citation check failed.",
        )

    return security_llm, verifier_llm, stats


# ─── 3. Side-by-Side Grading Functions ────────────────────────────────────────

def extract_inline_citations(text: str) -> List[Dict[str, Any]]:
    """
    Extract inline citations from both Arm A (`file_path:Lstart-Lend`) and
    Arm B's Markdown format (`` `file_path` (`symbol`, lines start-end) ``).
    """
    found: List[Dict[str, Any]] = []
    seen = set()
    for pattern in (_INLINE_CITATION_RE, _MARKDOWN_LINE_CITATION_RE):
        for match in pattern.finditer(text or ""):
            fp = match.group("path").strip().lstrip("./")
            s_line = int(match.group("start"))
            e_line = int(match.group("end") or s_line)
            key = (fp, s_line, e_line)
            if key in seen:
                continue
            seen.add(key)
            found.append({"file_path": fp, "start_line": s_line, "end_line": e_line})
    return found


def score_bug_recall(
    expected_bugs: Sequence[Dict[str, Any]],
    report_text: str,
    findings: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Deterministically score seeded bug recall:
    A bug is matched when its `file_path` appears alongside at least one of its
    identifying `keywords` (in structured `findings` or in `report_text`).
    """
    total = len(expected_bugs)
    if total == 0:
        return {"matched": 0, "total": 0, "recall": 1.0, "details": []}

    text_lower = (report_text or "").lower()
    finding_blobs: List[Tuple[str, str]] = []
    for f in findings or []:
        if isinstance(f, dict):
            fp = str(f.get("file_path", "")).lower()
            blob = " ".join(
                str(f.get(k, ""))
                for k in ("file_path", "symbol_name", "title", "description", "recommendation")
            ).lower()
            finding_blobs.append((fp, blob))

    matched = 0
    details: List[Dict[str, Any]] = []
    for bug in expected_bugs:
        bug_fp = str(bug.get("file_path", "")).lower()
        sym = str(bug.get("symbol_name", "")).lower()
        keywords = [str(kw).lower() for kw in bug.get("keywords", []) if kw]

        hit = False
        for fp, blob in finding_blobs:
            if bug_fp and bug_fp not in fp and bug_fp not in blob:
                continue
            if any(kw in blob for kw in keywords):
                hit = True
                break

        if not hit and bug_fp in text_lower:
            # Check text match requiring file path present and either keyword or symbol+keyword
            if any(kw in text_lower for kw in keywords) and (not sym or sym in text_lower or bug_fp in text_lower):
                hit = True

        if hit:
            matched += 1
        details.append({"id": bug.get("id", ""), "file_path": bug.get("file_path", ""), "matched": hit})

    return {
        "matched": matched,
        "total": total,
        "recall": round(matched / total, 4),
        "details": details,
    }


def score_convergence_hub_recall(
    expected_hubs: Sequence[str],
    report_text: str,
    structured_hubs: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """
    Score fraction of `expected_convergence_hubs` detected in either structured
    `impact_report.convergence_hubs` or explicitly named in final prose.
    Returns `recall=None` when a case has no expected convergence hubs (simple PRs).
    """
    expected = [str(h).strip() for h in expected_hubs if str(h).strip()]
    if not expected:
        return {"matched": 0, "total": 0, "recall": None, "missing": []}

    structured_set = {str(h).strip() for h in (structured_hubs or []) if h}
    text_lower = (report_text or "").lower()

    matched = 0
    missing: List[str] = []
    for hub in expected:
        if hub in structured_set or hub.lower() in text_lower:
            matched += 1
        else:
            missing.append(hub)

    return {
        "matched": matched,
        "total": len(expected),
        "recall": round(matched / len(expected), 4),
        "missing": missing,
    }


# ─── 4. Dataset Loader & Aggregation ──────────────────────────────────────────

def load_pr_comparison_dataset(dataset_path: Optional[Path | str] = None) -> Dict[str, Any]:
    path = Path(dataset_path) if dataset_path else DEFAULT_COMPARISON_DATASET_PATH
    return json.loads(path.read_text(encoding="utf-8"))


def _aggregate_arm(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    if not records:
        return {}
    latencies_s = [float(r["latency_s"]) for r in records]
    bug_matched = sum(r["bug_recall"]["matched"] for r in records)
    bug_total = sum(r["bug_recall"]["total"] for r in records)
    hub_matched = sum(r["hub_recall"]["matched"] for r in records if r["hub_recall"]["total"] > 0)
    hub_total = sum(r["hub_recall"]["total"] for r in records if r["hub_recall"]["total"] > 0)
    cit_valid = sum(r["citation_validity"]["valid_count"] for r in records)
    cit_total = sum(r["citation_validity"]["total_count"] for r in records)
    inline_valid = sum(r["inline_citation_validity"]["valid_count"] for r in records)
    inline_total = sum(r["inline_citation_validity"]["total_count"] for r in records)

    calls = [r["token_usage"]["llm_calls"] for r in records]
    inp_tok = [r["token_usage"]["input_tokens"] for r in records]
    out_tok = [r["token_usage"]["output_tokens"] for r in records]
    tot_tok = [r["token_usage"]["total_tokens"] for r in records]

    faith_vals = [
        (r.get("judge_scores") or {}).get("faithfulness", {}).get("score")
        for r in records
        if r.get("judge_scores")
    ]
    task_vals = [
        (r.get("judge_scores") or {}).get("task_completion", {}).get("score")
        for r in records
        if r.get("judge_scores")
    ]

    faith_scored = sum(1 for v in faith_vals if v is not None)
    task_scored = sum(1 for v in task_vals if v is not None)

    return {
        "case_count": len(records),
        "bug_recall": round(bug_matched / bug_total, 4) if bug_total else 1.0,
        "bugs_matched": bug_matched,
        "bugs_total": bug_total,
        "convergence_hub_recall": round(hub_matched / hub_total, 4) if hub_total else None,
        "hubs_matched": hub_matched,
        "hubs_total": hub_total,
        "citation_validity_rate": round(cit_valid / cit_total, 4) if cit_total else 1.0,
        "citations_valid": cit_valid,
        "citations_total": cit_total,
        "inline_citation_validity_rate": round(inline_valid / inline_total, 4) if inline_total else 1.0,
        "inline_citations_valid": inline_valid,
        "inline_citations_total": inline_total,
        "latency_s": {
            "mean": round(sum(latencies_s) / len(latencies_s), 3),
            "p50": round((_percentile(latencies_s, 50) or 0.0), 3),
            "p95": round((_percentile(latencies_s, 95) or 0.0), 3),
        },
        "tokens": {
            "mean_llm_calls": round(sum(calls) / len(calls), 2),
            "total_llm_calls": sum(calls),
            "mean_input_tokens": round(sum(inp_tok) / len(inp_tok), 1),
            "mean_output_tokens": round(sum(out_tok) / len(out_tok), 1),
            "mean_total_tokens": round(sum(tot_tok) / len(tot_tok), 1),
            "total_input_tokens": sum(inp_tok),
            "total_output_tokens": sum(out_tok),
            "total_tokens": sum(tot_tok),
        },
        "judge": {
            "faithfulness_avg": _avg(faith_vals),
            "faithfulness_scored": f"{faith_scored}/{len(records)}",
            "task_completion_avg": _avg(task_vals),
            "task_completion_scored": f"{task_scored}/{len(records)}",
        },
    }


def _build_summary_pair(
    single_records: Sequence[Dict[str, Any]],
    multi_records: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    single_agg = _aggregate_arm(single_records)
    multi_agg = _aggregate_arm(multi_records)
    s_tok = (single_agg.get("tokens") or {}).get("total_tokens", 0)
    m_tok = (multi_agg.get("tokens") or {}).get("total_tokens", 0)
    token_ratio = round(m_tok / s_tok, 2) if s_tok > 0 else None
    return {
        "single_agent": single_agg,
        "multi_agent": multi_agg,
        "multi_vs_single_token_ratio": token_ratio,
    }


# ─── 5. Main Benchmark Runner ─────────────────────────────────────────────────

def run_agent_comparison(
    mode: str = "deterministic",
    dataset_path: Optional[Path | str] = None,
    output_dir: Optional[Path | str] = None,
    use_isolated_db: bool = True,
) -> Dict[str, Any]:
    if use_isolated_db:
        with isolated_eval_environment():
            return _run_agent_comparison_impl(mode, dataset_path, output_dir)
    return _run_agent_comparison_impl(mode, dataset_path, output_dir)


def _run_agent_comparison_impl(
    mode: str,
    dataset_path: Optional[Path | str],
    output_dir: Optional[Path | str],
) -> Dict[str, Any]:
    norm_mode = (mode or "deterministic").strip().lower()
    if norm_mode not in ("deterministic", "live"):
        raise ValueError(f"Unsupported mode '{mode}'. Expected 'deterministic' or 'live'.")

    dataset = load_pr_comparison_dataset(dataset_path)
    out_dir = Path(output_dir) if output_dir else REPORTS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    agent_model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
    eval_judge_model = os.getenv("GEMINI_EVAL_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"

    gemini_judge = None
    real_genai_client = None
    if norm_mode == "live":
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is required for live agent comparison.")
        from google import genai
        real_genai_client = genai.Client(api_key=api_key)
        gemini_judge = get_deepeval_gemini_model()

    judge_metrics = ["faithfulness"]
    if TASK_COMPLETION_AVAILABLE:
        judge_metrics.append("task_completion")

    started_at = datetime.now(timezone.utc).isoformat()
    suite_t0 = time.monotonic()

    single_records: List[Dict[str, Any]] = []
    multi_records: List[Dict[str, Any]] = []
    per_case: List[Dict[str, Any]] = []

    with eval_fixture_context(run_tag="prcmp") as fixture:
        user = fixture.owner
        repo = fixture.repository
        repo_dir = fixture.repo_dir

        for case in dataset["cases"]:
            case_id = case["id"]
            complexity = case["complexity"]
            changed_files = case["changed_files"]
            expected_bugs = case.get("expected_bug_keywords", [])
            expected_hubs = case.get("expected_convergence_hubs", [])
            prompt = build_single_agent_pr_prompt(case)

            if norm_mode == "live":
                print(f"[compare] Running {case_id} ({complexity}, {changed_files})...", flush=True)

            # ── Arm A: Tuned Single-Agent (ReAct) ──
            single_stats = TokenUsageStats()
            if norm_mode == "deterministic":
                raw_client = _DeterministicSingleAgentClient(case)
            else:
                raw_client = real_genai_client
            counted_client = TokenCountingGenAIClient(raw_client, stats=single_stats)

            t0 = time.monotonic()
            s_out = run_agent_investigation(
                user=user,
                repository_id=repo.id,
                query=prompt,
                max_iterations=8,
                llm_client=counted_client,
                route_mode="investigate",
                use_cache=False,
            )
            s_latency_s = round(time.monotonic() - t0, 3)

            s_text = s_out.get("answer") or ""
            s_cits = s_out.get("evidence_citations") or []
            s_inline_cits = extract_inline_citations(s_text)
            s_cit_eval = evaluate_citation_validity(s_cits, repo_dir)
            s_inline_eval = evaluate_citation_validity(s_inline_cits, repo_dir)
            s_bug_eval = score_bug_recall(expected_bugs, s_text)
            s_hub_eval = score_convergence_hub_recall(expected_hubs, s_text)

            s_judge = None
            if norm_mode == "live" and gemini_judge is not None:
                s_ctx = _extract_retrieval_context(s_out.get("investigation_trace", []))
                s_judge = evaluate_live_judges(
                    query=prompt,
                    actual_output=s_text,
                    retrieval_context=s_ctx,
                    gemini_judge=gemini_judge,
                    tools_called=s_out.get("tools_used", []),
                    threshold=0.8,
                    metric_keys=judge_metrics,
                )

            s_rec = {
                "id": case_id,
                "complexity": complexity,
                "status": s_out.get("status"),
                "latency_s": s_latency_s,
                "tools_used": s_out.get("tools_used", []),
                "token_usage": single_stats.to_dict(),
                "bug_recall": s_bug_eval,
                "hub_recall": s_hub_eval,
                "citation_validity": {
                    "valid_count": s_cit_eval["valid_count"],
                    "total_count": s_cit_eval["total_count"],
                    "validity_rate": s_cit_eval["validity_rate"],
                },
                "inline_citation_validity": {
                    "valid_count": s_inline_eval["valid_count"],
                    "total_count": s_inline_eval["total_count"],
                    "validity_rate": s_inline_eval["validity_rate"],
                },
                "judge_scores": s_judge,
            }
            single_records.append(s_rec)

            # ── Arm B: 3-Agent LangGraph PR Review ──
            if norm_mode == "deterministic":
                sec_llm, ver_llm, multi_stats = _build_deterministic_pr_llms(case)
            else:
                sec_llm, ver_llm, multi_stats = build_instrumented_pr_llms(
                    model_name=agent_model,
                )

            t0 = time.monotonic()
            m_out = run_pr_review(
                user=user,
                repository_id=repo.id,
                changed_files=changed_files,
                pr_title=case.get("pr_title", ""),
                pr_description=case.get("pr_description", ""),
                require_approval=False,
                security_llm=sec_llm,
                verifier_llm=ver_llm,
            )
            m_latency_s = round(time.monotonic() - t0, 3)

            m_text = m_out.get("final_report") or ""
            m_findings = m_out.get("findings") or []
            m_cits = m_out.get("evidence_citations") or []
            m_inline_cits = extract_inline_citations(m_text)
            m_hubs = [
                h.get("file_path")
                for h in (m_out.get("impact_report") or {}).get("convergence_hubs", [])
                if isinstance(h, dict) and h.get("file_path")
            ]

            m_cit_eval = evaluate_citation_validity(m_cits, repo_dir)
            m_inline_eval = evaluate_citation_validity(m_inline_cits, repo_dir)
            m_bug_eval = score_bug_recall(expected_bugs, m_text, findings=m_findings)
            m_hub_eval = score_convergence_hub_recall(expected_hubs, m_text, structured_hubs=m_hubs)

            m_judge = None
            if norm_mode == "live" and gemini_judge is not None:
                m_ctx = [
                    json.dumps(m_out.get("impact_report", {}), default=str)[:4000],
                    json.dumps(m_findings, default=str)[:4000],
                ]
                m_judge = evaluate_live_judges(
                    query=prompt,
                    actual_output=m_text,
                    retrieval_context=m_ctx,
                    gemini_judge=gemini_judge,
                    tools_called=["analyze_multi_file_impact", "get_file_symbols", "read_symbol", "citation_verifier"],
                    threshold=0.8,
                    metric_keys=judge_metrics,
                )

            m_rec = {
                "id": case_id,
                "complexity": complexity,
                "status": m_out.get("status"),
                "overall_risk": m_out.get("overall_risk"),
                "is_verified": m_out.get("is_verified"),
                "revision_count": m_out.get("revision_count"),
                "latency_s": m_latency_s,
                "token_usage": multi_stats.to_dict(),
                "bug_recall": m_bug_eval,
                "hub_recall": m_hub_eval,
                "findings_count": len(m_findings),
                "citation_validity": {
                    "valid_count": m_cit_eval["valid_count"],
                    "total_count": m_cit_eval["total_count"],
                    "validity_rate": m_cit_eval["validity_rate"],
                },
                "inline_citation_validity": {
                    "valid_count": m_inline_eval["valid_count"],
                    "total_count": m_inline_eval["total_count"],
                    "validity_rate": m_inline_eval["validity_rate"],
                },
                "judge_scores": m_judge,
            }
            multi_records.append(m_rec)

            per_case.append(
                {
                    "id": case_id,
                    "complexity": complexity,
                    "changed_files": changed_files,
                    "single_agent": s_rec,
                    "multi_agent": m_rec,
                }
            )

    total_duration_ms = round((time.monotonic() - suite_t0) * 1000.0, 2)

    s_simple = [r for r in single_records if r["complexity"] == "simple"]
    m_simple = [r for r in multi_records if r["complexity"] == "simple"]
    s_complex = [r for r in single_records if r["complexity"] == "complex"]
    m_complex = [r for r in multi_records if r["complexity"] == "complex"]

    report: Dict[str, Any] = {
        "suite": "RepoMind Nexus — Single-Agent vs. Multi-Agent PR Review Comparison",
        "mode": norm_mode,
        "timestamp_utc": started_at,
        "total_duration_ms": total_duration_ms,
        "total_cases": len(per_case),
        "dataset_version": dataset.get("version", "1.0.0"),
        "models": {
            "agent_model": agent_model,
            "eval_judge_model": eval_judge_model,
        },
        "summary": {
            "overall": _build_summary_pair(single_records, multi_records),
            "simple": _build_summary_pair(s_simple, m_simple),
            "complex": _build_summary_pair(s_complex, m_complex),
        },
        "cases": per_case,
    }

    json_path = out_dir / "agent_comparison_report.json"
    md_path = out_dir / "agent_comparison_report.md"
    json_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    md_path.write_text(render_comparison_markdown(report), encoding="utf-8")

    report["report_paths"] = {
        "json": str(json_path),
        "markdown": str(md_path),
    }
    return report


def _pct(val: Optional[float]) -> str:
    return "N/A" if val is None else f"{val * 100:.1f}%"


def _score(val: Optional[float]) -> str:
    return "N/A (live only)" if val is None else f"{val:.3f}"


def render_comparison_markdown(report: Dict[str, Any]) -> str:
    ov = report["summary"]["overall"]
    sa = ov["single_agent"]
    ma = ov["multi_agent"]
    simp = report["summary"]["simple"]
    comp = report["summary"]["complex"]
    ratio = ov.get("multi_vs_single_token_ratio")
    ratio_str = f"{ratio:.2f}x" if ratio is not None else "N/A"

    lines = [
        "# RepoMind Nexus — Single-Agent vs. Multi-Agent PR Review Comparison",
        "",
        f"- **Mode:** `{report['mode']}`",
        f"- **Timestamp (UTC):** `{report['timestamp_utc']}`",
        f"- **PR Benchmark Cases:** `{report['total_cases']}` (`{simp['single_agent'].get('case_count', 0)}` simple, `{comp['single_agent'].get('case_count', 0)}` complex)",
        f"- **Agent Model:** `{report['models']['agent_model']}`",
        f"- **Judge Model:** `{report['models']['eval_judge_model']}`",
        f"- **Total Runtime:** `{report['total_duration_ms']:.2f} ms`",
        "",
        "## Overall Side-by-Side Summary",
        "",
        "| Metric | Arm A: Single-Agent (ReAct) | Arm B: 3-Agent LangGraph |",
        "| :--- | ---: | ---: |",
        f"| **Seeded Bug Recall** | {_pct(sa['bug_recall'])} ({sa['bugs_matched']}/{sa['bugs_total']}) | {_pct(ma['bug_recall'])} ({ma['bugs_matched']}/{ma['bugs_total']}) |",
        f"| **Convergence Hub Recall** | {_pct(sa['convergence_hub_recall'])} ({sa['hubs_matched']}/{sa['hubs_total']}) | {_pct(ma['convergence_hub_recall'])} ({ma['hubs_matched']}/{ma['hubs_total']}) |",
        f"| **Harvested Citation Validity** | {_pct(sa['citation_validity_rate'])} ({sa['citations_valid']}/{sa['citations_total']}) | {_pct(ma['citation_validity_rate'])} ({ma['citations_valid']}/{ma['citations_total']}) |",
        f"| **Inline Text Citation Validity** | {_pct(sa['inline_citation_validity_rate'])} ({sa['inline_citations_valid']}/{sa['inline_citations_total']}) | {_pct(ma['inline_citation_validity_rate'])} ({ma['inline_citations_valid']}/{ma['inline_citations_total']}) |",
        f"| **Latency Mean / p50 / p95** | {sa['latency_s']['mean']:.3f}s / {sa['latency_s']['p50']:.3f}s / {sa['latency_s']['p95']:.3f}s | {ma['latency_s']['mean']:.3f}s / {ma['latency_s']['p50']:.3f}s / {ma['latency_s']['p95']:.3f}s |",
        f"| **Mean LLM Calls / Case** | {sa['tokens']['mean_llm_calls']:.2f} | {ma['tokens']['mean_llm_calls']:.2f} |",
        f"| **Total LLM Calls** | {sa['tokens']['total_llm_calls']} | {ma['tokens']['total_llm_calls']} |",
        f"| **Mean Total Tokens / Case** | {sa['tokens']['mean_total_tokens']:.1f} | {ma['tokens']['mean_total_tokens']:.1f} |",
        f"| **Total Tokens (in / out / total)** | {sa['tokens']['total_input_tokens']} / {sa['tokens']['total_output_tokens']} / {sa['tokens']['total_tokens']} | {ma['tokens']['total_input_tokens']} / {ma['tokens']['total_output_tokens']} / {ma['tokens']['total_tokens']} |",
        f"| **Token Ratio (Multi / Single)** | 1.00x | {ratio_str} |",
        f"| **Faithfulness (DeepEval)** | {_score(sa['judge']['faithfulness_avg'])} ({sa['judge']['faithfulness_scored']}) | {_score(ma['judge']['faithfulness_avg'])} ({ma['judge']['faithfulness_scored']}) |",
        f"| **Task Completion (DeepEval)** | {_score(sa['judge']['task_completion_avg'])} ({sa['judge']['task_completion_scored']}) | {_score(ma['judge']['task_completion_avg'])} ({ma['judge']['task_completion_scored']}) |",
        "",
        "## Simple (1-File) vs. Complex (Multi-File) Breakdown",
        "",
        "| Segment | Arm | Bug Recall | Hub Recall | Citations Valid | p50 Latency | Mean Calls | Mean Tokens | Token Ratio |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]

    for seg_label, seg in (("Simple (1-file)", simp), ("Complex (Multi-file)", comp)):
        s_a = seg["single_agent"]
        m_a = seg["multi_agent"]
        seg_ratio = f"{seg['multi_vs_single_token_ratio']:.2f}x" if seg.get("multi_vs_single_token_ratio") is not None else "N/A"
        lines.append(
            f"| {seg_label} | Single-Agent | {_pct(s_a['bug_recall'])} | {_pct(s_a['convergence_hub_recall'])} "
            f"| {_pct(s_a['citation_validity_rate'])} | {s_a['latency_s']['p50']:.3f}s "
            f"| {s_a['tokens']['mean_llm_calls']:.2f} | {s_a['tokens']['mean_total_tokens']:.1f} | 1.00x |"
        )
        lines.append(
            f"| {seg_label} | 3-Agent LangGraph | {_pct(m_a['bug_recall'])} | {_pct(m_a['convergence_hub_recall'])} "
            f"| {_pct(m_a['citation_validity_rate'])} | {m_a['latency_s']['p50']:.3f}s "
            f"| {m_a['tokens']['mean_llm_calls']:.2f} | {m_a['tokens']['mean_total_tokens']:.1f} | {seg_ratio} |"
        )

    lines.extend([
        "",
        "## Per-Case Comparison",
        "",
        "| Case | Complexity | Files | Single Bugs | Multi Bugs | Single Hubs | Multi Hubs | Single Cit | Multi Cit | Single Calls/Tok | Multi Calls/Tok |",
        "| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for c in report["cases"]:
        sr = c["single_agent"]
        mr = c["multi_agent"]
        lines.append(
            f"| `{c['id']}` | `{c['complexity']}` | {', '.join(f'`{f}`' for f in c['changed_files'])} "
            f"| {_pct(sr['bug_recall']['recall'])} | {_pct(mr['bug_recall']['recall'])} "
            f"| {_pct(sr['hub_recall']['recall'])} | {_pct(mr['hub_recall']['recall'])} "
            f"| {_pct(sr['citation_validity']['validity_rate'])} | {_pct(mr['citation_validity']['validity_rate'])} "
            f"| {sr['token_usage']['llm_calls']}/{sr['token_usage']['total_tokens']} "
            f"| {mr['token_usage']['llm_calls']}/{mr['token_usage']['total_tokens']} |"
        )

    lines.extend([
        "",
        "## Key Takeaways",
        "",
        f"- **Token efficiency:** Multi-Agent / Single-Agent total token ratio is `{ratio_str}` overall "
        f"(`{simp['multi_vs_single_token_ratio']:.2f}x` simple, `{comp['multi_vs_single_token_ratio']:.2f}x` complex)."
        if ratio is not None and simp.get("multi_vs_single_token_ratio") is not None and comp.get("multi_vs_single_token_ratio") is not None
        else "- **Token efficiency:** Token counts recorded from usage metadata across both arms.",
        f"- **Predictability:** 3-Agent LangGraph enforces a fixed deterministic diff → review → verify pipeline "
        f"({ma['tokens']['mean_llm_calls']:.2f} LLM calls/case) vs. ReAct's variable tool-loop ({sa['tokens']['mean_llm_calls']:.2f} LLM calls/case).",
        f"- **Grounding:** Harvested citation validity was {_pct(sa['citation_validity_rate'])} (Single) vs. {_pct(ma['citation_validity_rate'])} (Multi).",
    ])
    if report["mode"] == "deterministic":
        lines.append(
            "- *Note:* Deterministic mode validates pipeline instrumentation, token counting, scoring, and report generation offline. "
            "Run `--compare-agents --mode live` to capture real Gemini bug recall, latency, and DeepEval judge comparisons."
        )

    return "\n".join(lines) + "\n"
