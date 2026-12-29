"""
Unit tests for Single-Agent vs. Multi-Agent PR Review Comparison Benchmark (`comparison.py`).
"""

import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "YES")

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django

django.setup()

from django.test import SimpleTestCase

from agent.evals.comparison import (
    TokenCountingGenAIClient,
    TokenUsageStats,
    _InstrumentedStructuredRunnable,
    build_single_agent_pr_prompt,
    extract_inline_citations,
    run_agent_comparison,
    score_bug_recall,
    score_convergence_hub_recall,
)
from agent.pr_review_graph import SecurityAuditOutput


class AgentComparisonUnitTests(SimpleTestCase):
    def test_token_counting_genai_client_accumulates_usage(self):
        resp1 = SimpleNamespace(
            usage_metadata=SimpleNamespace(
                prompt_token_count=100, candidates_token_count=40, total_token_count=140
            )
        )
        resp2 = SimpleNamespace(
            usage_metadata=SimpleNamespace(
                prompt_token_count=200, candidates_token_count=50, total_token_count=0
            )
        )
        real_client = MagicMock()
        real_client.models.generate_content.side_effect = [resp1, resp2]

        proxy = TokenCountingGenAIClient(real_client)
        proxy.models.generate_content(model="gemini-3.5-flash-lite", contents=[])
        proxy.models.generate_content(model="gemini-3.5-flash-lite", contents=[])

        self.assertEqual(proxy.stats.llm_calls, 2)
        self.assertEqual(proxy.stats.input_tokens, 300)
        self.assertEqual(proxy.stats.output_tokens, 90)
        self.assertEqual(proxy.stats.total_tokens, 390)

    def test_instrumented_structured_runnable_extracts_raw_usage(self):
        stats = TokenUsageStats()
        runnable = _InstrumentedStructuredRunnable(
            model_candidates=["gemini-3.5-flash-lite"],
            api_key="dummy-key",
            schema_cls=SecurityAuditOutput,
            stats=stats,
        )
        parsed_obj = SecurityAuditOutput(overall_risk="low", summary="Clean", findings=[])
        raw_msg = SimpleNamespace(
            usage_metadata={"input_tokens": 500, "output_tokens": 120, "total_tokens": 620}
        )
        fake_chain = MagicMock()
        fake_chain.invoke.return_value = {"raw": raw_msg, "parsed": parsed_obj, "parsing_error": None}

        fake_chat_model = MagicMock()
        fake_chat_model.with_structured_output.return_value = fake_chain

        with patch.object(runnable, "_build_chat_model", return_value=fake_chat_model):
            result = runnable.invoke([])

        self.assertIs(result, parsed_obj)
        self.assertEqual(stats.llm_calls, 1)
        self.assertEqual(stats.input_tokens, 500)
        self.assertEqual(stats.output_tokens, 120)
        self.assertEqual(stats.total_tokens, 620)
        fake_chat_model.with_structured_output.assert_called_once_with(
            SecurityAuditOutput, include_raw=True
        )

    def test_score_bug_recall(self):
        expected = [
            {"id": "b1", "file_path": "tokens.py", "symbol_name": "verify_jwt_token", "keywords": ["exp", "expir"]},
            {"id": "b2", "file_path": "billing.py", "symbol_name": "charge_customer", "keywords": ["sql", "injection"]},
        ]
        res = score_bug_recall(expected, "Found missing exp check in tokens.py; billing.py looks okay.")
        self.assertEqual(res["matched"], 1)
        self.assertEqual(res["total"], 2)
        self.assertEqual(res["recall"], 0.5)

        structured = [
            {
                "file_path": "billing.py",
                "symbol_name": "charge_customer",
                "title": "SQL injection risk",
                "description": "Raw f-string query.",
                "recommendation": "Use params.",
            }
        ]
        res2 = score_bug_recall(expected, "Found missing exp check in tokens.py.", findings=structured)
        self.assertEqual(res2["recall"], 1.0)

    def test_score_convergence_hub_recall(self):
        empty = score_convergence_hub_recall([], "no hubs")
        self.assertIsNone(empty["recall"])

        res = score_convergence_hub_recall(["views.py", "dashboard.py"], "Converges on views.py", structured_hubs=[])
        self.assertEqual(res["matched"], 1)
        self.assertEqual(res["total"], 2)
        self.assertEqual(res["recall"], 0.5)
        self.assertEqual(res["missing"], ["dashboard.py"])

        res_struct = score_convergence_hub_recall(["views.py", "dashboard.py"], "", structured_hubs=["views.py", "dashboard.py"])
        self.assertEqual(res_struct["recall"], 1.0)

    def test_extract_inline_citations(self):
        text = (
            "Issues in `tokens.py:L11-L31`, `billing.py:13-28`, `api.ts:L24`, "
            "- **Location:** `views.py` (`checkout_view`, lines 7-13), "
            "and `auth.py` (line 7)."
        )
        cits = extract_inline_citations(text)
        self.assertEqual(
            cits,
            [
                {"file_path": "tokens.py", "start_line": 11, "end_line": 31},
                {"file_path": "billing.py", "start_line": 13, "end_line": 28},
                {"file_path": "api.ts", "start_line": 24, "end_line": 24},
                {"file_path": "views.py", "start_line": 7, "end_line": 13},
                {"file_path": "auth.py", "start_line": 7, "end_line": 7},
            ],
        )

    def test_build_single_agent_pr_prompt_uses_matching_impact_tool(self):
        p_single = build_single_agent_pr_prompt(
            {"pr_title": "T1", "pr_description": "D1", "changed_files": ["billing.py"]}
        )
        p_multi = build_single_agent_pr_prompt(
            {"pr_title": "T2", "pr_description": "D2", "changed_files": ["auth.py", "billing.py"]}
        )
        self.assertIn("analyze_file_impact", p_single)
        self.assertIn("analyze_multi_file_impact", p_multi)


def test_deterministic_comparison_end_to_end():
    with tempfile.TemporaryDirectory() as tmp_out:
        report = run_agent_comparison(mode="deterministic", output_dir=tmp_out)
        assert report["total_cases"] == 6
        assert (Path(tmp_out) / "agent_comparison_report.json").exists()
        assert (Path(tmp_out) / "agent_comparison_report.md").exists()
        ov = report["summary"]["overall"]
        assert ov["single_agent"]["bug_recall"] == 1.0
        assert ov["multi_agent"]["bug_recall"] == 1.0
        assert ov["single_agent"]["convergence_hub_recall"] == 1.0
        assert ov["multi_agent"]["convergence_hub_recall"] == 1.0
        assert ov["single_agent"]["citation_validity_rate"] == 1.0
        assert ov["multi_agent"]["citation_validity_rate"] == 1.0
        assert ov["single_agent"]["tokens"]["total_tokens"] > 0
        assert ov["multi_agent"]["tokens"]["total_tokens"] > 0
        assert ov["multi_vs_single_token_ratio"] is not None
