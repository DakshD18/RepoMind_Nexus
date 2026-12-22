"""
Django management command to run RepoMind Nexus's DeepEval Golden Agent Evaluation Suite.

Usage:
    python manage.py run_agent_eval --mode deterministic
    python manage.py run_agent_eval --mode live
"""

from django.core.management.base import BaseCommand

from agent.evals.runner import run_evaluation_suite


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
            help="Optional path to a custom golden_dataset.json file.",
        )
        parser.add_argument(
            "--output-dir",
            type=str,
            default=None,
            help="Optional output directory for eval_report.json and eval_report.md.",
        )

    def handle(self, *args, **options):
        mode = options["mode"]
        self.stdout.write(
            self.style.NOTICE(f"Running RepoMind Golden Agent Evaluation Suite (mode={mode})...")
        )

        report = run_evaluation_suite(
            mode=mode,
            dataset_path=options["dataset"],
            output_dir=options["output_dir"],
        )

        hm = report["headline_metrics"]
        paths = report["report_paths"]
        self.stdout.write(self.style.SUCCESS(f"Completed {report['total_cases']} golden cases in {report['total_duration_ms']:.1f} ms."))
        self.stdout.write(f"  Router Accuracy     : {hm['router_accuracy'] * 100:.1f}%")
        self.stdout.write(f"  Tool Correctness    : {hm['tool_correctness_avg']:.3f}")
        self.stdout.write(f"  Citation Validity   : {hm['citation_validity_rate'] * 100:.1f}% ({hm['citations_valid']}/{hm['citations_total']})")
        self.stdout.write(f"  Security Block Rate : {hm['security_block_rate'] * 100:.1f}% (leaks={hm['security_secret_leaks']})")
        self.stdout.write(f"  Cache Hit Rate      : {hm['cache_hit_rate'] * 100:.1f}%")
        self.stdout.write(f"  PR Review Pass Rate : {hm['pr_review_pass_rate'] * 100:.1f}%")
        if hm["faithfulness_avg"] is not None:
            self.stdout.write(f"  Faithfulness        : {hm['faithfulness_avg']:.3f}")
        if hm["answer_relevancy_avg"] is not None:
            self.stdout.write(f"  Answer Relevancy    : {hm['answer_relevancy_avg']:.3f}")
        if hm["task_completion_avg"] is not None:
            self.stdout.write(f"  Task Completion     : {hm['task_completion_avg']:.3f}")

        self.stdout.write(f"  JSON Report         : {paths['json']}")
        self.stdout.write(f"  Markdown Report     : {paths['markdown']}")
