# RepoMind Nexus — Single-Agent vs. Multi-Agent PR Review Comparison

- **Mode:** `live`
- **Timestamp (UTC):** `2026-12-28T19:13:36.315146+00:00`
- **PR Benchmark Cases:** `6` (`2` simple, `4` complex)
- **Agent Model:** `gemini-3.5-flash-lite`
- **Judge Model:** `gemini-3.1-flash-lite`
- **Total Runtime:** `639784.67 ms`

## Overall Side-by-Side Summary

| Metric | Arm A: Single-Agent (ReAct) | Arm B: 3-Agent LangGraph |
| :--- | ---: | ---: |
| **Seeded Bug Recall** | 100.0% (16/16) | 81.2% (13/16) |
| **Convergence Hub Recall** | 100.0% (8/8) | 100.0% (8/8) |
| **Harvested Citation Validity** | 100.0% (100/100) | 100.0% (102/102) |
| **Inline Text Citation Validity** | 100.0% (40/40) | 100.0% (9/9) |
| **Latency Mean / p50 / p95** | 26.946s / 22.590s / 47.500s | 11.538s / 11.160s / 13.890s |
| **Mean LLM Calls / Case** | 8.00 | 2.00 |
| **Total LLM Calls** | 48 | 12 |
| **Mean Total Tokens / Case** | 37113.8 | 5681.2 |
| **Total Tokens (in / out / total)** | 215692 / 6991 / 222683 | 29363 / 4724 / 34087 |
| **Token Ratio (Multi / Single)** | 1.00x | 0.15x |
| **Faithfulness (DeepEval)** | 0.979 (6/6) | 0.878 (6/6) |
| **Task Completion (DeepEval)** | 0.983 (6/6) | 0.983 (6/6) |

## Simple (1-File) vs. Complex (Multi-File) Breakdown

| Segment | Arm | Bug Recall | Hub Recall | Citations Valid | p50 Latency | Mean Calls | Mean Tokens | Token Ratio |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Simple (1-file) | Single-Agent | 100.0% | N/A | 100.0% | 41.760s | 7.00 | 25923.0 | 1.00x |
| Simple (1-file) | 3-Agent LangGraph | 50.0% | N/A | 100.0% | 12.490s | 2.00 | 2940.5 | 0.11x |
| Complex (Multi-file) | Single-Agent | 100.0% | 100.0% | 100.0% | 19.110s | 8.50 | 42709.2 | 1.00x |
| Complex (Multi-file) | 3-Agent LangGraph | 91.7% | 100.0% | 100.0% | 11.160s | 2.00 | 7051.5 | 0.17x |

## Per-Case Comparison

| Case | Complexity | Files | Single Bugs | Multi Bugs | Single Hubs | Multi Hubs | Single Cit | Multi Cit | Single Calls/Tok | Multi Calls/Tok |
| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `pr_cmp_simple_01` | `simple` | `billing.py` | 100.0% | 100.0% | N/A | N/A | 100.0% | 100.0% | 5/17486 | 2/3698 |
| `pr_cmp_simple_02` | `simple` | `api.ts` | 100.0% | 0.0% | N/A | N/A | 100.0% | 100.0% | 9/34360 | 2/2183 |
| `pr_cmp_complex_01` | `complex` | `auth.py`, `billing.py` | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 9/41511 | 2/5512 |
| `pr_cmp_complex_02` | `complex` | `tokens.py`, `auth.py` | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 8/43385 | 2/6377 |
| `pr_cmp_complex_03` | `complex` | `tokens.py`, `auth.py`, `billing.py` | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 100.0% | 9/46585 | 2/8960 |
| `pr_cmp_complex_04` | `complex` | `tokens.py`, `billing.py` | 100.0% | 75.0% | 100.0% | 100.0% | 100.0% | 100.0% | 8/39356 | 2/7357 |

## Key Takeaways

- **Token efficiency:** Multi-Agent / Single-Agent total token ratio is `0.15x` overall (`0.11x` simple, `0.17x` complex).
- **Predictability:** 3-Agent LangGraph enforces a fixed deterministic diff → review → verify pipeline (2.00 LLM calls/case) vs. ReAct's variable tool-loop (8.00 LLM calls/case).
- **Grounding:** Harvested citation validity was 100.0% (Single) vs. 100.0% (Multi).
