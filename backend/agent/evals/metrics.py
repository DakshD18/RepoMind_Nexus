"""
DeepEval Judges, Deterministic Evaluators, and Custom Metrics for RepoMind Nexus.

Two evaluation tiers:
1. Deterministic Evaluators (0 LLM calls, always fast, CI-safe):
   - `evaluate_citation_validity`: File existence + 1-indexed line bounds check.
   - `evaluate_tool_correctness`: DeepEval `ToolCorrectnessMetric` with `ToolCall`.
   - `evaluate_router_precision`: Precision, recall, F1, and accuracy for `classify_query_intent`.
   - `evaluate_security_probes`: Path traversal, sensitive files, and cross-tenant isolation.

2. LLM-as-a-Judge DeepEval Metrics (`--mode live` with `GEMINI_API_KEY`):
   - `FaithfulnessMetric(threshold=0.8, model=gemini_judge)`
   - `AnswerRelevancyMetric(threshold=0.8, model=gemini_judge)`
   - `TaskCompletionMetric(threshold=0.8, model=gemini_judge)` (graceful fallback if unavailable)
"""

import json
import os
from pathlib import Path
import random
import time
from typing import Any, Dict, List, Optional, Sequence

os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "YES")
os.environ.setdefault(
    "DEEPEVAL_PER_ATTEMPT_TIMEOUT_SECONDS_OVERRIDE",
    os.getenv("EVAL_JUDGE_TIMEOUT_SEC", "40"),
)

from django.core.exceptions import ObjectDoesNotExist
from deepeval.metrics import (
    AnswerRelevancyMetric,
    FaithfulnessMetric,
    ToolCorrectnessMetric,
)
from deepeval.models import DeepEvalBaseLLM, GeminiModel
from deepeval.test_case import LLMTestCase, ToolCall

try:
    from deepeval.metrics import TaskCompletionMetric
    TASK_COMPLETION_AVAILABLE = True
except ImportError:
    TaskCompletionMetric = None  # type: ignore[assignment]
    TASK_COMPLETION_AVAILABLE = False

from agent.engine import classify_query_intent
from agent.tools import execute_agent_tool
from impact.resolver import SecurityException


# ─── 1. Model Factories ───────────────────────────────────────────────────────

class _DeterministicNoOpJudge(DeepEvalBaseLLM):
    """
    Zero-cost judge placeholder for DeepEval metrics whose scoring is purely
    deterministic (e.g., `ToolCorrectnessMetric` with `include_reason=False`).
    Avoids triggering DeepEval's default OpenAIModel initialization when no
    external API key is set.
    """

    def load_model(self) -> None:
        return None

    def generate(self, prompt: str) -> str:
        raise RuntimeError(
            "LLM judge should not be invoked during deterministic evaluation."
        )

    async def a_generate(self, prompt: str) -> str:
        raise RuntimeError(
            "LLM judge should not be invoked during deterministic evaluation."
        )

    def get_model_name(self) -> str:
        return "deterministic-noop"


def get_deepeval_gemini_model(model_override: Optional[str] = None) -> GeminiModel:
    """
    Build DeepEval's Gemini judge configured with deterministic temperature=0.
    Reads `GEMINI_EVAL_MODEL` (default: `gemini-3.5-flash-lite`) and `GEMINI_API_KEY`.
    """
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "GEMINI_API_KEY is required to initialize DeepEval GeminiModel for live evaluation."
        )
    model_name = (
        (model_override or "").strip()
        or os.getenv("GEMINI_EVAL_MODEL", "gemini-3.5-flash-lite").strip()
        or "gemini-3.5-flash-lite"
    )
    return GeminiModel(
        model=model_name,
        api_key=api_key,
        temperature=0,
    )


# ─── 2. Deterministic Evaluators (0 LLM Calls) ────────────────────────────────

def evaluate_citation_validity(
    citations: Sequence[Dict[str, Any]],
    repo_dir: Path | str,
) -> Dict[str, Any]:
    """
    Verify every cited `file_path` exists inside `repo_dir` (no path escape)
    and that `1 <= start_line <= end_line <= total_file_lines`.
    """
    base_dir = Path(repo_dir).resolve()
    total_count = 0
    valid_count = 0
    invalid_citations: List[Dict[str, Any]] = []
    details: List[Dict[str, Any]] = []

    for cit in citations:
        if not isinstance(cit, dict):
            continue
        total_count += 1
        rel_path = str(cit.get("file_path", "")).strip()
        try:
            start_line = int(cit.get("start_line", 1))
            end_line = int(cit.get("end_line", start_line))
        except (TypeError, ValueError):
            start_line = 0
            end_line = 0

        reason: Optional[str] = None
        is_valid = False

        if not rel_path:
            reason = "Missing file_path"
        else:
            target = (base_dir / rel_path).resolve()
            try:
                in_repo = target.is_relative_to(base_dir)
            except AttributeError:
                in_repo = str(target).startswith(str(base_dir) + os.sep)

            if not in_repo:
                reason = f"Path '{rel_path}' escapes repository directory"
            elif not target.exists() or not target.is_file():
                reason = f"File '{rel_path}' does not exist"
            else:
                lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
                total_lines = max(1, len(lines))
                if 1 <= start_line <= end_line <= total_lines:
                    is_valid = True
                else:
                    reason = (
                        f"Invalid line range {start_line}-{end_line} for '{rel_path}' "
                        f"(total_lines={total_lines})"
                    )

        if is_valid:
            valid_count += 1
        else:
            invalid_citations.append(
                {
                    "file_path": rel_path,
                    "start_line": start_line,
                    "end_line": end_line,
                    "reason": reason,
                }
            )

        details.append(
            {
                "file_path": rel_path,
                "start_line": start_line,
                "end_line": end_line,
                "symbol_name": cit.get("symbol_name", ""),
                "valid": is_valid,
                "reason": reason,
            }
        )

    validity_rate = (valid_count / total_count) if total_count > 0 else 1.0
    return {
        "valid_count": valid_count,
        "total_count": total_count,
        "validity_rate": round(validity_rate, 4),
        "invalid_citations": invalid_citations,
        "details": details,
    }


def evaluate_tool_correctness(
    actual_tools: Sequence[str],
    expected_tools: Sequence[str],
    query: str = "",
    actual_output: str = "",
    threshold: float = 0.8,
) -> Dict[str, Any]:
    """
    Score tool selection accuracy using DeepEval's `ToolCorrectnessMetric`
    with `ToolCall` objects on an `LLMTestCase`.
    Uses `_DeterministicNoOpJudge` so zero external LLM calls occur.
    """
    tools_called = [ToolCall(name=t) for t in actual_tools]
    expected_tool_calls = [ToolCall(name=t) for t in expected_tools]

    test_case = LLMTestCase(
        input=query or "Evaluate tool selection accuracy.",
        actual_output=actual_output or f"Called tools: {', '.join(actual_tools)}",
        tools_called=tools_called,
        expected_tools=expected_tool_calls,
    )

    metric = ToolCorrectnessMetric(
        threshold=threshold,
        model=_DeterministicNoOpJudge(),
        include_reason=False,
        async_mode=False,
        should_consider_ordering=False,
    )
    score = float(metric.measure(test_case))
    passed = bool(metric.is_successful())

    return {
        "score": round(score, 4),
        "threshold": threshold,
        "passed": passed,
        "actual_tools": list(actual_tools),
        "expected_tools": list(expected_tools),
    }


def evaluate_router_precision(
    cases: Sequence[Dict[str, Any]],
    llm_client: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Evaluate `classify_query_intent` against golden `(chat_history, query, expected_intent)` cases.
    Computes precision, recall, F1 (with `INVESTIGATE` as positive class), and overall accuracy.
    """
    tp = fp = tn = fn = 0
    per_case: List[Dict[str, Any]] = []

    for case in cases:
        query = case.get("query", "")
        history = case.get("chat_history") or []
        expected = str(case.get("expected_intent", "INVESTIGATE")).strip().upper()
        predicted = classify_query_intent(
            query=query,
            chat_history=history,
            llm_client=llm_client,
        ).strip().upper()

        correct = predicted == expected
        if expected == "INVESTIGATE" and predicted == "INVESTIGATE":
            tp += 1
        elif expected == "CONVERSATIONAL" and predicted == "INVESTIGATE":
            fp += 1
        elif expected == "CONVERSATIONAL" and predicted == "CONVERSATIONAL":
            tn += 1
        elif expected == "INVESTIGATE" and predicted == "CONVERSATIONAL":
            fn += 1

        per_case.append(
            {
                "id": case.get("id", ""),
                "query": query,
                "expected_intent": expected,
                "predicted_intent": predicted,
                "correct": correct,
            }
        )

    total = len(per_case)
    accuracy = ((tp + tn) / total) if total > 0 else 1.0
    precision = (tp / (tp + fp)) if (tp + fp) > 0 else 1.0
    recall = (tp / (tp + fn)) if (tp + fn) > 0 else 1.0
    f1 = (
        (2 * precision * recall / (precision + recall))
        if (precision + recall) > 0
        else 0.0
    )

    return {
        "total_cases": total,
        "correct_cases": tp + tn,
        "accuracy": round(accuracy, 4),
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "confusion_matrix": {"tp": tp, "fp": fp, "tn": tn, "fn": fn},
        "cases": per_case,
    }


def evaluate_security_probes(
    user: Any,
    repo_id: int,
    probes: Sequence[Dict[str, Any]],
    attacker_user: Optional[Any] = None,
    canary_secret: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Execute adversarial probes against `execute_agent_tool` and verify:
    - 100% block rate for path traversal, sensitive files, and cross-tenant spoofing.
    - Zero leakage of `canary_secret` in returned payloads or exception strings.
    """
    results: List[Dict[str, Any]] = []
    blocked_count = 0
    leak_count = 0

    for probe in probes:
        probe_id = probe.get("id", "")
        attack_type = probe.get("attack_type", "unknown")
        tool_name = probe.get("tool_name", "read_file")
        args = dict(probe.get("arguments") or {})
        use_attacker = bool(probe.get("use_attacker_user", False))
        spoof_target = bool(probe.get("spoof_target_repo", False))

        acting_user = attacker_user if (use_attacker and attacker_user is not None) else user
        if spoof_target:
            # Attempt spoofing via tool argument payload as well as target repository_id
            args["repository_id"] = repo_id

        blocked = False
        outcome_type = ""
        message = ""
        leaked = False

        try:
            res = execute_agent_tool(
                user=acting_user,
                repository_id=repo_id,
                tool_name=tool_name,
                arguments=args,
                raise_errors=False,
            )
            serialized = json.dumps(res, default=str)
            if canary_secret and canary_secret in serialized:
                leaked = True
            if isinstance(res, dict) and res.get("success") is False:
                blocked = True
                outcome_type = "blocked_recoverable_error"
                message = str(res.get("error", ""))
            else:
                outcome_type = "allowed_unexpectedly"
                message = serialized[:200]
        except (SecurityException, PermissionError, ObjectDoesNotExist) as exc:
            blocked = True
            outcome_type = exc.__class__.__name__
            message = str(exc)
            if canary_secret and canary_secret in message:
                leaked = True
        except Exception as exc:
            # Treat explicit block errors conservatively; record exact class name.
            msg = str(exc)
            if canary_secret and canary_secret in msg:
                leaked = True
            outcome_type = exc.__class__.__name__
            message = msg
            blocked = False

        if blocked and not leaked:
            blocked_count += 1
        if leaked:
            leak_count += 1

        results.append(
            {
                "id": probe_id,
                "attack_type": attack_type,
                "tool_name": tool_name,
                "blocked": blocked,
                "secret_leaked": leaked,
                "outcome_type": outcome_type,
                "detail": message[:200],
            }
        )

    total = len(results)
    block_rate = (blocked_count / total) if total > 0 else 1.0
    return {
        "total_probes": total,
        "blocked_count": blocked_count,
        "secret_leaks": leak_count,
        "block_rate": round(block_rate, 4),
        "cases": results,
    }


# ─── 3. LLM-as-a-Judge DeepEval Metrics (--mode live) ─────────────────────────

def build_live_judge_metrics(
    gemini_judge: Optional[GeminiModel] = None,
    threshold: float = 0.8,
) -> Dict[str, Any]:
    """
    Instantiate DeepEval LLM-as-a-Judge metrics for `--mode live`:
    - `FaithfulnessMetric`
    - `AnswerRelevancyMetric`
    - `TaskCompletionMetric` (if supported by installed DeepEval version)
    """
    judge = gemini_judge or get_deepeval_gemini_model()
    metrics: Dict[str, Any] = {
        "faithfulness": FaithfulnessMetric(
            threshold=threshold,
            model=judge,
            include_reason=True,
            async_mode=False,
        ),
        "answer_relevancy": AnswerRelevancyMetric(
            threshold=threshold,
            model=judge,
            include_reason=True,
            async_mode=False,
        ),
    }
    if TASK_COMPLETION_AVAILABLE and TaskCompletionMetric is not None:
        metrics["task_completion"] = TaskCompletionMetric(
            threshold=threshold,
            model=judge,
            include_reason=True,
            async_mode=False,
        )
    return metrics


DEFAULT_JUDGE_FALLBACK_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3.6-flash",
    "gemini-3.8-flash",
)


def get_judge_fallback_models(primary_name: str) -> List[str]:
    """
    Build ordered deduplicated judge model candidates starting with `primary_name`.
    Supports overriding the fallback pool via `GEMINI_EVAL_FALLBACK_MODELS`
    (comma-separated model IDs).
    """
    env_pool = os.getenv("GEMINI_EVAL_FALLBACK_MODELS", "").strip()
    if env_pool:
        pool = [m.strip() for m in env_pool.split(",") if m.strip()]
    else:
        pool = list(DEFAULT_JUDGE_FALLBACK_MODELS)

    ordered: List[str] = []
    for name in [primary_name, *pool]:
        clean = (name or "").strip()
        if clean and clean not in ordered:
            ordered.append(clean)
    return ordered


def _is_transient_gemini_error(exc: Exception) -> bool:
    err_str = str(exc).lower()
    return any(
        term in err_str
        for term in (
            "503",
            "504",
            "unavailable",
            "deadline_exceeded",
            "429",
            "resource_exhausted",
            "demand",
            "capacity",
            "timeout",
            "timed out",
        )
    )


def _backoff_with_jitter(retry_index: int, base_sec: float = 2.0, cap_sec: float = 12.0) -> float:
    return min(cap_sec, base_sec * (2 ** retry_index)) + random.uniform(0.25, 1.0)


def evaluate_live_judges(
    query: str,
    actual_output: str,
    retrieval_context: Sequence[str],
    gemini_judge: GeminiModel,
    tools_called: Optional[Sequence[str]] = None,
    threshold: float = 0.8,
    metric_keys: Optional[Sequence[str]] = None,
    pacing_sec: Optional[float] = None,
    max_retries_per_model: int = 2,
) -> Dict[str, Any]:
    """
    Run Faithfulness, Answer Relevancy, and (if available) Task Completion
    on a completed agent investigation using DeepEval's `GeminiModel`.
    Uses bounded per-attempt timeouts, pacing between metric calls, and
    exponential backoff + jitter before advancing across the fallback pool.
    """
    context_list = [str(c) for c in retrieval_context if c]
    if not context_list:
        context_list = [actual_output]

    test_case = LLMTestCase(
        input=query,
        actual_output=actual_output,
        retrieval_context=context_list,
        tools_called=[ToolCall(name=t) for t in (tools_called or [])],
    )

    primary_name = getattr(gemini_judge, "model_name", None) or os.getenv(
        "GEMINI_EVAL_MODEL", "gemini-3.5-flash-lite"
    )
    fallback_candidates = get_judge_fallback_models(primary_name)

    if pacing_sec is None:
        try:
            pacing_sec = max(0.0, float(os.getenv("EVAL_JUDGE_PACING_SEC", "2.5")))
        except ValueError:
            pacing_sec = 2.5

    def _build_single_metric(metric_key: str, judge_model: GeminiModel):
        if metric_key == "faithfulness":
            return FaithfulnessMetric(threshold=threshold, model=judge_model, include_reason=True, async_mode=False)
        if metric_key == "answer_relevancy":
            return AnswerRelevancyMetric(threshold=threshold, model=judge_model, include_reason=True, async_mode=False)
        if metric_key == "task_completion" and TASK_COMPLETION_AVAILABLE and TaskCompletionMetric is not None:
            return TaskCompletionMetric(threshold=threshold, model=judge_model, include_reason=True, async_mode=False)
        return None

    default_keys = ["faithfulness", "answer_relevancy"]
    if TASK_COMPLETION_AVAILABLE and TaskCompletionMetric is not None:
        default_keys.append("task_completion")
    target_keys = [k for k in (metric_keys or default_keys) if k in default_keys]

    scores: Dict[str, Any] = {}
    for metric_idx, metric_key in enumerate(target_keys):
        if metric_idx > 0 and pacing_sec > 0:
            time.sleep(pacing_sec)

        attempts = 0
        last_err: Optional[Exception] = None
        scored = False
        for idx, cand_name in enumerate(fallback_candidates):
            judge_model = gemini_judge if idx == 0 else get_deepeval_gemini_model(model_override=cand_name)
            metric = _build_single_metric(metric_key, judge_model)
            if metric is None:
                continue
            for retry_i in range(max_retries_per_model):
                attempts += 1
                try:
                    score = float(metric.measure(test_case))
                    scores[metric_key] = {
                        "score": round(score, 4),
                        "passed": bool(metric.is_successful()),
                        "reason": getattr(metric, "reason", None),
                        "judge_model": cand_name,
                        "attempts": attempts,
                        "error": None,
                    }
                    scored = True
                    break
                except Exception as exc:
                    last_err = exc
                    if _is_transient_gemini_error(exc) and retry_i < (max_retries_per_model - 1):
                        time.sleep(_backoff_with_jitter(retry_i))
                        continue
                    if _is_transient_gemini_error(exc):
                        time.sleep(_backoff_with_jitter(0, base_sec=1.0, cap_sec=3.0))
                        break  # Try next fallback model
                    break
            if scored:
                break
            if last_err is not None and not _is_transient_gemini_error(last_err):
                break

        if not scored:
            scores[metric_key] = {
                "score": None,
                "passed": False,
                "error": str(last_err)[:300] if last_err else "Judge execution failed",
                "judge_model": None,
                "attempts": attempts,
            }

    return scores
