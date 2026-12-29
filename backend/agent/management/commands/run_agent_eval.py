"""
Django management command to run RepoMind Nexus's DeepEval Golden Agent Evaluation Suite.

Usage:
    python manage.py run_agent_eval --mode deterministic
    python manage.py run_agent_eval --mode live
    python manage.py run_agent_eval --rejudge-missing
    python manage.py run_agent_eval --compare-agents --mode deterministic
    python manage.py run_agent_eval --compare-agents --mode live
"""

from django.core.management.base import BaseCommand

from agent.evals.comparison import run_agent_comparison
from agent.evals.runner import rejudge_missing_metrics, run_evaluation_suite


class Command(BaseCommand):
    help = "Run RepoMind Nexus Golden Agent Evaluation Suite using DeepEval."

    def add_arguments(self, parser):
        parser.add_argument(
            "--mode",
            type=str,
            choices=["deterministic", "live"],
            default="deterministic",
            help="Evaluation mode: 'deterministic' (0 API calls, CI-safe) or 'live' (Gemini + DeepEval judges).",
        )
        parser.add_argument(
            "--dataset",
            type=str,
            default=None,
            help="Optional path to a custom golden_dataset.json or pr_comparison_dataset.json file.",
        )
        parser.add_argument(
            "--output-dir",
            type=str,
            default=None,
            help="Optional output directory for report artifacts.",
        )
        parser.add_argument(
            "--rejudge-missing",
            action="store_true",
            default=False,
            help="Load existing eval_report.json and re-run only missing (null) live judge metrics.",
        )
        parser.add_argument(
            "--compare-agents",
            action="store_true",
            default=False,
            help="Run Single-Agent (ReAct) vs. Multi-Agent (3-Agent LangGraph) PR review comparison benchmark.",
        )

    def handle(self, *args, **options):
        mode = options["mode"]

        if options["compare_agents"]:
            self.stdout.write(
                self.style.NOTICE(
                    f"Running Single-Agent vs. Multi-Agent PR Review Comparison (mode={mode})..."
                )
            )
            report = run_agent_comparison(
                mode=mode,
                dataset_path=options["dataset"],
                output_dir=options["output_dir"],
            )
            ov = report["summary"]["overall"]
            sa = ov["single_agent"]
            ma = ov["multi_agent"]
            ratio = ov.get("multi_vs_single_token_ratio")
            paths = report["report_paths"]
            self.stdout.write(
                self.style.SUCCESS(
                    f"Completed {report['total_cases']} PR comparison cases in {report['total_duration_ms']:.1f} ms."
                )
            )
            self.stdout.write(
                f"  Bug Recall (S / M)        : {sa['bug_recall'] * 100:.1f}% / {ma['bug_recall'] * 100:.1f}%"
            )
            if sa["convergence_hub_recall"] is not None and ma["convergence_hub_recall"] is not None:
                self.stdout.write(
                    f"  Hub Recall (S / M)        : {sa['convergence_hub_recall'] * 100:.1f}% / {ma['convergence_hub_recall'] * 100:.1f}%"
                )
            self.stdout.write(
                f"  Citation Valid (S / M)    : {sa['citation_validity_rate'] * 100:.1f}% / {ma['citation_validity_rate'] * 100:.1f}%"
            )
            self.stdout.write(
                f"  Mean LLM Calls (S / M)    : {sa['tokens']['mean_llm_calls']:.2f} / {ma['tokens']['mean_llm_calls']:.2f}"
            )
            self.stdout.write(
                f"  Total Tokens (S / M)      : {sa['tokens']['total_tokens']} / {ma['tokens']['total_tokens']}"
                + (f" (ratio={ratio:.2f}x)" if ratio is not None else "")
            )
            self.stdout.write(f"  JSON Report               : {paths['json']}")
            self.stdout.write(f"  Markdown Report           : {paths['markdown']}")
            return

        if options["rejudge_missing"]:
            self.stdout.write(
                self.style.NOTICE("Re-judging missing live metrics from existing eval_report.json...")
            )
            report = rejudge_missing_metrics(output_dir=options["output_dir"])
        else:
            self.stdout.write(
                self.style.NOTICE(f"Running RepoMind Golden Agent Evaluation Suite (mode={mode})...")
            )
            report = run_evaluation_suite(
                mode=mode,
                dataset_path=options["dataset"],
                output_dir=options["output_dir"],
            )

        hm = report["headline_metrics"]
        sc = hm.get("scored_counts") or {}
        paths = report["report_paths"]
        self.stdout.write(
            self.style.SUCCESS(
                f"Completed {report['total_cases']} golden cases in {report['total_duration_ms']:.1f} ms."
            )
        )
        self.stdout.write(f"  Router Accuracy     : {hm['router_accuracy'] * 100:.1f}%")
        self.stdout.write(f"  Tool Correctness    : {hm['tool_correctness_avg']:.3f} ({sc.get('tool_correctness', 'N/A')})")
        self.stdout.write(f"  Citation Validity   : {hm['citation_validity_rate'] * 100:.1f}% ({hm['citations_valid']}/{hm['citations_total']})")
        self.stdout.write(f"  Security Block Rate : {hm['security_block_rate'] * 100:.1f}% (leaks={hm['security_secret_leaks']})")
        self.stdout.write(f"  Cache Hit Rate      : {hm['cache_hit_rate'] * 100:.1f}%")
        self.stdout.write(f"  PR Review Pass Rate : {hm['pr_review_pass_rate'] * 100:.1f}%")
        if hm["faithfulness_avg"] is not None:
            self.stdout.write(f"  Faithfulness        : {hm['faithfulness_avg']:.3f} ({sc.get('faithfulness', 'N/A')})")
        if hm["answer_relevancy_avg"] is not None:
            self.stdout.write(f"  Answer Relevancy    : {hm['answer_relevancy_avg']:.3f} ({sc.get('answer_relevancy', 'N/A')})")
        if hm["task_completion_avg"] is not None:
            self.stdout.write(f"  Task Completion     : {hm['task_completion_avg']:.3f} ({sc.get('task_completion', 'N/A')})")

        self.stdout.write(f"  JSON Report         : {paths['json']}")
        self.stdout.write(f"  Markdown Report     : {paths['markdown']}")
