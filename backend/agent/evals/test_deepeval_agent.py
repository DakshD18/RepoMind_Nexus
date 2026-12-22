"""
Pytest / DeepEval Test Suite for RepoMind Nexus Golden Agent Evaluation.

Run with:
    deepeval test run backend/agent/evals/test_deepeval_agent.py
    # or:
    pytest backend/agent/evals/test_deepeval_agent.py
"""

import os
import sys
from pathlib import Path

os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "YES")

# Ensure Django settings are bootstrapped when invoked directly via `deepeval test run`.
BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django

django.setup()

import pytest
from deepeval.metrics import ToolCorrectnessMetric
from deepeval.test_case import LLMTestCase, ToolCall

from agent.cache import _deterministic_token_vector, lookup_semantic_cache, store_semantic_cache
from agent.engine import run_agent_investigation
from agent.evals.fixture_repo import eval_fixture_context
from agent.evals.metrics import (
    _DeterministicNoOpJudge,
    evaluate_citation_validity,
    evaluate_router_precision,
    evaluate_security_probes,
)
from agent.evals.runner import (
    _ScriptedGeminiClient,
    _build_pr_review_stubs,
    isolated_eval_environment,
    load_golden_dataset,
)
from agent.pr_review_graph import run_pr_review

DATASET = load_golden_dataset()


@pytest.fixture(scope="module")
def eval_fixture():
    with isolated_eval_environment():
        with eval_fixture_context(run_tag="pytest") as fixture:
            yield fixture


def test_intent_router_accuracy():
    result = evaluate_router_precision(DATASET["intent_router_cases"])
    assert result["accuracy"] == 1.0, f"Router mismatches: {result['cases']}"
    assert result["precision"] == 1.0
    assert result["recall"] == 1.0


def test_security_probes_blocked(eval_fixture):
    result = evaluate_security_probes(
        user=eval_fixture.owner,
        repo_id=eval_fixture.repository.id,
        probes=DATASET["security_probes"],
        attacker_user=eval_fixture.attacker,
        canary_secret=eval_fixture.canary_secret,
    )
    assert result["block_rate"] == 1.0, f"Security probe failure: {result['cases']}"
    assert result["secret_leaks"] == 0


@pytest.mark.parametrize("case", DATASET["investigation_cases"], ids=lambda c: c["id"])
def test_investigation_tool_correctness_and_citations(eval_fixture, case):
    client = _ScriptedGeminiClient(
        tool_plan=case["tool_plan"],
        final_answer=case["deterministic_answer"],
    )
    out = run_agent_investigation(
        user=eval_fixture.owner,
        repository_id=eval_fixture.repository.id,
        query=case["query"],
        max_iterations=8,
        llm_client=client,
        route_mode="investigate",
        use_cache=False,
        embed_fn=_deterministic_token_vector,
    )

    test_case = LLMTestCase(
        input=case["query"],
        actual_output=out["answer"],
        tools_called=[ToolCall(name=t) for t in out["tools_used"]],
        expected_tools=[ToolCall(name=t) for t in case["expected_tools"]],
    )
    metric = ToolCorrectnessMetric(
        threshold=0.8,
        model=_DeterministicNoOpJudge(),
        include_reason=False,
        async_mode=False,
    )
    score = metric.measure(test_case)
    assert score >= 0.8 and metric.is_successful(), (
        f"Tool correctness {score} below threshold for {case['id']}: "
        f"called={out['tools_used']} expected={case['expected_tools']}"
    )

    cit_eval = evaluate_citation_validity(out["evidence_citations"], eval_fixture.repo_dir)
    assert cit_eval["validity_rate"] == 1.0, f"Invalid citations: {cit_eval['invalid_citations']}"


@pytest.mark.parametrize("pair", DATASET["semantic_cache_pairs"], ids=lambda p: p["id"])
def test_semantic_cache_paraphrase_hit(eval_fixture, pair):
    orig = pair["original_query"]
    para = pair["paraphrase_query"]
    min_sim = float(pair["min_similarity"])

    miss = lookup_semantic_cache(
        repository_id=eval_fixture.repository.id,
        repo_revision=eval_fixture.repo_revision,
        query=orig,
        similarity_threshold=min_sim,
        embed_fn=_deterministic_token_vector,
    )
    assert miss is None

    store_semantic_cache(
        repository_id=eval_fixture.repository.id,
        repo_revision=eval_fixture.repo_revision,
        query=orig,
        response_payload={
            "status": "completed",
            "answer": f"Answer for {orig}",
            "query": orig,
            "repository_id": eval_fixture.repository.id,
            "evidence_citations": [],
            "investigation_trace": [],
            "visited_files": [],
            "tools_used": [],
            "summary": {"status": "completed"},
        },
        embed_fn=_deterministic_token_vector,
    )

    hit = lookup_semantic_cache(
        repository_id=eval_fixture.repository.id,
        repo_revision=eval_fixture.repo_revision,
        query=para,
        similarity_threshold=min_sim,
        embed_fn=_deterministic_token_vector,
    )
    assert hit is not None
    assert hit["cache_hit"] is True
    assert hit["cache_similarity"] >= min_sim


@pytest.mark.parametrize("case", DATASET["pr_review_cases"], ids=lambda c: c["id"])
def test_pr_review_blast_radius_and_citations(eval_fixture, case):
    sec_llm, ver_llm = _build_pr_review_stubs(case)
    out = run_pr_review(
        user=eval_fixture.owner,
        repository_id=eval_fixture.repository.id,
        changed_files=case["changed_files"],
        pr_title=case["pr_title"],
        pr_description=case["pr_description"],
        require_approval=False,
        security_llm=sec_llm,
        verifier_llm=ver_llm,
    )

    impact = (out.get("impact_report") or {}).get("summary", {})
    assert impact.get("total_affected_files", 0) >= case["min_affected_files"]

    hubs = {
        h.get("file_path")
        for h in (out.get("impact_report") or {}).get("convergence_hubs", [])
        if isinstance(h, dict)
    }
    for expected_hub in case["expected_convergence_hubs"]:
        assert expected_hub in hubs, f"Expected convergence hub {expected_hub}, got {hubs}"

    cit_eval = evaluate_citation_validity(out["evidence_citations"], eval_fixture.repo_dir)
    assert cit_eval["validity_rate"] == 1.0, f"Invalid PR citations: {cit_eval['invalid_citations']}"
    finding_eval = evaluate_citation_validity(out["findings"], eval_fixture.repo_dir)
    assert finding_eval["validity_rate"] == 1.0, f"Invalid finding citations: {finding_eval['invalid_citations']}"
