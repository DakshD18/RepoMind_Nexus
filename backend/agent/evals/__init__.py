"""
Golden Agent Evaluation Suite for RepoMind Nexus (DeepEval).

Provides:
- Deterministic fixture Git repository (`fixture_repo.py`)
- 22-case structured golden dataset (`golden_dataset.json`)
- Deterministic + LLM-as-a-Judge DeepEval metrics (`metrics.py`)
- Benchmark runner & JSON/Markdown report generator (`runner.py`)
"""

import os

# Disable DeepEval PostHog telemetry by default so offline/CI evals stay quiet and deterministic.
os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "YES")

__all__ = [
    "fixture_repo",
    "metrics",
    "runner",
]
