"""
Multi-Agent Pull Request Review & Security Audit Workflow (Phase 6 Step 1).

Implements a dedicated 3-agent LangGraph StateGraph on top of RepoMind's
security-sandboxed repository tools without altering the Phase 5 ReAct engine:

1. Diff & Impact Analyst (`diff_impact_node`):
   Validates changed files via `execute_agent_tool`, runs multi-file blast radius
   analysis, extracts AST/Tree-sitter symbols, and harvests initial citations.
2. Security & Bug Reviewer (`security_reviewer_node`):
   Reads changed symbols/files (plus missing-evidence files on verifier loops)
   and invokes a LangChain structured-output model (`SecurityAuditOutput`).
3. Citation Verifier (`citation_verifier_node`):
   Deterministically cross-checks findings against repository files and
   harvested citations, invoking `VerificationResult` to approve or trigger a
   self-correction loop back to the Security Reviewer.
4. Human Approval Gate (`human_approval_node`):
   Uses LangGraph `interrupt()` + `InMemorySaver` checkpointing for HITL
   approve/reject resume via `Command(resume=...)` when `require_approval=True`.
5. Report Finalizer (`finalize_report_node`):
   Generates a structured Markdown PR review report.
"""

import json
import logging
import operator
import os
import re
import time
import uuid
from typing import Annotated, Any, Callable, Dict, List, Literal, Optional, TypedDict

from urllib.parse import quote_plus

from django.conf import settings
from django.contrib.auth import get_user_model
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, tool
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from pydantic import BaseModel, Field

from impact.resolver import SecurityException
from impact.tools import _resolve_authenticated_repo
from .models import PRReviewThread
from .tools import execute_agent_tool

logger = logging.getLogger(__name__)


# ─── 1. Pydantic Structured Output Models ────────────────────────────────────

class SecurityFinding(BaseModel):
    severity: Literal["low", "medium", "high", "critical"]
    category: str = Field(
        description="Finding category such as 'security', 'bug', 'regression', or 'error_handling'."
    )
    file_path: str
    symbol_name: str
    start_line: int
    end_line: int
    title: str
    description: str
    recommendation: str


class SecurityAuditOutput(BaseModel):
    overall_risk: Literal["low", "medium", "high", "critical"]
    summary: str
    findings: List[SecurityFinding] = Field(default_factory=list)


class VerificationResult(BaseModel):
    is_verified: bool
    verified_findings: List[SecurityFinding] = Field(default_factory=list)
    missing_evidence: List[str] = Field(default_factory=list)
    verifier_notes: str = ""


# ─── 2. Shared LangGraph State ───────────────────────────────────────────────

class PRReviewState(TypedDict):
    repository_id: int
    user_id: int
    changed_files: List[str]
    pr_title: str
    pr_description: str
    require_approval: bool
    impact_report: Dict[str, Any]
    inspected_code: Annotated[List[Dict[str, Any]], operator.add]
    findings: List[Dict[str, Any]]
    overall_risk: str
    audit_summary: str
    is_verified: bool
    missing_evidence: List[str]
    verifier_notes: str
    revision_count: int
    max_revisions: int
    evidence_citations: Annotated[List[Dict[str, Any]], operator.add]
    agent_trace: Annotated[List[Dict[str, Any]], operator.add]
    approval_status: str
    reviewer_feedback: str
    final_report: str


# ─── 3. Bound LangChain Tools (Zero Tenant Leakage) ──────────────────────────

def build_pr_review_tools(user: Any, repository_id: int) -> List[BaseTool]:
    """
    Wrap RepoMind's existing security-sandboxed repository functions as LangChain
    `@tool` callables bound server-side to `user` and `repository_id`.
    """

    @tool("analyze_multi_file_impact")
    def lc_analyze_multi_file_impact(file_paths: List[str], max_depth: int = 6) -> Dict[str, Any]:
        """Analyze downstream blast radius and convergence hubs across multiple changed files."""
        return execute_agent_tool(
            user=user,
            repository_id=repository_id,
            tool_name="analyze_multi_file_impact",
            arguments={"file_paths": file_paths, "max_depth": max_depth},
            raise_errors=False,
        )

    @tool("get_file_symbols")
    def lc_get_file_symbols(file_path: str) -> Dict[str, Any]:
        """Extract AST/Tree-sitter symbol definitions, imports, and calls from a source file."""
        return execute_agent_tool(
            user=user,
            repository_id=repository_id,
            tool_name="get_file_symbols",
            arguments={"file_path": file_path},
            raise_errors=False,
        )

    @tool("read_symbol")
    def lc_read_symbol(file_path: str, symbol_name: str) -> Dict[str, Any]:
        """Read the full AST-bounded implementation of a function, class, or method."""
        return execute_agent_tool(
            user=user,
            repository_id=repository_id,
            tool_name="read_symbol",
            arguments={"file_path": file_path, "symbol_name": symbol_name},
            raise_errors=False,
        )

    @tool("read_file")
    def lc_read_file(file_path: str, start_line: int = 1, end_line: int = 120) -> Dict[str, Any]:
        """Safely read a bounded line range from a repository source file."""
        return execute_agent_tool(
            user=user,
            repository_id=repository_id,
            tool_name="read_file",
            arguments={"file_path": file_path, "start_line": start_line, "end_line": end_line},
            raise_errors=False,
        )

    @tool("get_git_history")
    def lc_get_git_history(file_path: Optional[str] = None, max_commits: int = 5) -> Dict[str, Any]:
        """Retrieve recent git commit history, optionally filtered to a specific file."""
        return execute_agent_tool(
            user=user,
            repository_id=repository_id,
            tool_name="get_git_history",
            arguments={"file_path": file_path, "max_commits": max_commits},
            raise_errors=False,
        )

    return [
        lc_analyze_multi_file_impact,
        lc_get_file_symbols,
        lc_read_symbol,
        lc_read_file,
        lc_get_git_history,
    ]


# ─── 4. Runtime Helpers & Structured LLM Invocation ──────────────────────────

def _get_configurable_user(state: PRReviewState, config: RunnableConfig) -> Any:
    configurable = (config or {}).get("configurable", {})
    user = configurable.get("user")
    if user is not None:
        return user
    UserModel = get_user_model()
    return UserModel.objects.get(pk=state["user_id"])


def _build_default_chat_model() -> ChatGoogleGenerativeAI:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "GEMINI_API_KEY is not configured. Please add it to your environment or backend/.env."
        )
    model_name = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
    return ChatGoogleGenerativeAI(
        model=model_name,
        google_api_key=api_key,
        temperature=0.1,
    )


def _coerce_structured_output(raw_result: Any, schema_cls: type[BaseModel]) -> BaseModel:
    if isinstance(raw_result, schema_cls):
        return raw_result
    if isinstance(raw_result, BaseModel):
        return schema_cls.model_validate(raw_result.model_dump())
    if isinstance(raw_result, dict):
        return schema_cls.model_validate(raw_result)
    if isinstance(raw_result, str):
        return schema_cls.model_validate_json(raw_result)
    raise TypeError(
        f"Expected {schema_cls.__name__} or dict from structured LLM, got {type(raw_result).__name__}."
    )


def _invoke_structured_llm(
    injected_llm: Optional[Any],
    schema_cls: type[BaseModel],
    system_prompt: str,
    user_payload: Dict[str, Any],
) -> BaseModel:
    """
    Invoke either an injected test double (callable, Runnable, or chat model)
    or the default `ChatGoogleGenerativeAI(...).with_structured_output(schema_cls)`.
    """
    messages = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=json.dumps(user_payload, indent=2, default=str)),
    ]

    if injected_llm is not None:
        if hasattr(injected_llm, "with_structured_output"):
            structured_runnable = injected_llm.with_structured_output(schema_cls)
            raw_res = structured_runnable.invoke(messages)
        elif hasattr(injected_llm, "invoke"):
            raw_res = injected_llm.invoke(messages)
        elif callable(injected_llm):
            raw_res = injected_llm(user_payload)
        else:
            raise TypeError(
                f"Injected LLM must be callable or support .invoke()/.with_structured_output(), got {type(injected_llm).__name__}."
            )
        return _coerce_structured_output(raw_res, schema_cls)

    llm = _build_default_chat_model()
    structured_llm = llm.with_structured_output(schema_cls)
    raw_res = structured_llm.invoke(messages)
    return _coerce_structured_output(raw_res, schema_cls)


def _citation_key(citation: Dict[str, Any]) -> tuple:
    return (
        citation.get("file_path", ""),
        int(citation.get("start_line", 1)),
        int(citation.get("end_line", 1)),
        citation.get("symbol_name", ""),
    )


def _dedupe_new_citations(
    candidates: List[Dict[str, Any]],
    existing: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    seen = {_citation_key(c) for c in (existing or []) if isinstance(c, dict)}
    unique: List[Dict[str, Any]] = []
    for item in candidates:
        if not isinstance(item, dict) or not item.get("file_path"):
            continue
        key = _citation_key(item)
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def _elapsed_ms(start_ts: float) -> int:
    return max(0, int((time.monotonic() - start_ts) * 1000))


def _make_trace_entry(
    state: PRReviewState,
    agent_name: str,
    node_name: str,
    summary: str,
    duration_ms: int,
) -> Dict[str, Any]:
    step_num = len(state.get("agent_trace", [])) + 1
    return {
        "step": step_num,
        "agent": agent_name,
        "node": node_name,
        "summary": summary,
        "duration_ms": duration_ms,
    }


def _extract_candidate_paths_from_evidence(
    missing_evidence: List[str],
    known_files: List[str],
) -> List[str]:
    """Identify repository file paths referenced inside verifier `missing_evidence` hints."""
    candidates: List[str] = []
    path_pattern = re.compile(r"[A-Za-z0-9_.\-/]+\.[A-Za-z0-9_]+")
    known_set = set(known_files)

    for note in missing_evidence:
        if not isinstance(note, str):
            continue
        for match in path_pattern.findall(note):
            clean = match.strip("./'\"")
            if clean and clean not in candidates:
                candidates.append(clean)
        for kf in known_set:
            if kf in note and kf not in candidates:
                candidates.append(kf)

    return candidates


# ─── 5. LangGraph Nodes ──────────────────────────────────────────────────────

def diff_impact_node(state: PRReviewState, config: RunnableConfig) -> Dict[str, Any]:
    """
    Agent 1 — Diff & Impact Analyst.
    Validates changed files via `execute_agent_tool`, runs multi-file impact analysis,
    extracts AST/Tree-sitter symbols, and harvests file/symbol citations.
    """
    t0 = time.monotonic()
    user = _get_configurable_user(state, config)
    repository_id = state["repository_id"]
    raw_files = state.get("changed_files") or []

    if not isinstance(raw_files, list) or len(raw_files) == 0:
        raise ValueError('"changed_files" must be a non-empty list of repository-relative file paths.')

    normalized_files: List[str] = []
    candidate_citations: List[Dict[str, Any]] = []
    file_line_counts: Dict[str, int] = {}

    # 1. Validate every changed file via execute_agent_tool (enforces tenant isolation,
    #    validate_safe_path, and _is_sensitive_file).
    for fp in raw_files:
        probe = execute_agent_tool(
            user=user,
            repository_id=repository_id,
            tool_name="read_file",
            arguments={"file_path": fp, "start_line": 1, "end_line": 5},
            raise_errors=True,
        )
        rel_path = probe.get("file_path") or str(fp).strip()
        if rel_path not in normalized_files:
            normalized_files.append(rel_path)
        total_lines = int(probe.get("total_lines") or 1)
        file_line_counts[rel_path] = max(1, total_lines)

    # 2. Run multi-file blast radius analysis across changed_files
    impact_res = execute_agent_tool(
        user=user,
        repository_id=repository_id,
        tool_name="analyze_multi_file_impact",
        arguments={"file_paths": normalized_files, "max_depth": 6},
        raise_errors=False,
    )

    if impact_res.get("success") is False:
        impact_report: Dict[str, Any] = {
            "target_files": normalized_files,
            "summary": {
                "target_file_count": len(normalized_files),
                "total_affected_files": 0,
                "direct_dependent_count": 0,
                "transitive_dependent_count": 0,
                "convergence_hub_count": 0,
                "max_depth": 0,
            },
            "risk_assessment": {"level": "LOW", "score": 5, "reasons": []},
            "direct_dependents": [],
            "transitive_dependents": [],
            "convergence_hubs": [],
            "cycles_detected": [],
            "warning": impact_res.get("error", "Impact analysis unavailable for selected files."),
        }
    else:
        impact_report = {
            "target_files": impact_res.get("target_files", normalized_files),
            "revision": impact_res.get("revision", ""),
            "summary": impact_res.get("summary", {}),
            "risk_assessment": impact_res.get("risk_assessment", {}),
            "direct_dependents": impact_res.get("direct_dependents", []),
            "transitive_dependents": impact_res.get("transitive_dependents", []),
            "convergence_hubs": impact_res.get("convergence_hubs", []),
            "cycles_detected": impact_res.get("cycles_detected", []),
        }

    # 3. Extract symbols per changed file and harvest citations
    file_symbols: Dict[str, List[Dict[str, Any]]] = {}
    for fp in normalized_files:
        candidate_citations.append({
            "file_path": fp,
            "start_line": 1,
            "end_line": file_line_counts.get(fp, 1),
            "symbol_name": "",
            "source_tool": "analyze_multi_file_impact",
        })
        sym_res = execute_agent_tool(
            user=user,
            repository_id=repository_id,
            tool_name="get_file_symbols",
            arguments={"file_path": fp},
            raise_errors=False,
        )
        sym_defs = sym_res.get("symbol_defs", []) if sym_res.get("success") is not False else []
        file_symbols[fp] = sym_defs
        for sdef in sym_defs:
            if isinstance(sdef, dict) and sdef.get("name"):
                candidate_citations.append({
                    "file_path": fp,
                    "start_line": int(sdef.get("start_line", 1)),
                    "end_line": int(sdef.get("end_line", 1)),
                    "symbol_name": sdef["name"],
                    "source_tool": "get_file_symbols",
                })

    for hub in impact_report.get("convergence_hubs", []):
        if isinstance(hub, dict) and hub.get("file_path"):
            candidate_citations.append({
                "file_path": hub["file_path"],
                "start_line": 1,
                "end_line": 1,
                "symbol_name": "",
                "source_tool": "analyze_multi_file_impact",
            })

    impact_report["file_symbols"] = file_symbols

    # 4. Optional git history context for changed files
    git_history = execute_agent_tool(
        user=user,
        repository_id=repository_id,
        tool_name="get_git_history",
        arguments={"file_path": normalized_files[0], "max_commits": 5},
        raise_errors=False,
    )
    if git_history.get("success") is not False:
        impact_report["recent_commits"] = git_history.get("commits", [])[:5]

    new_citations = _dedupe_new_citations(candidate_citations, state.get("evidence_citations", []))
    affected_total = impact_report.get("summary", {}).get("total_affected_files", 0)
    hub_total = impact_report.get("summary", {}).get("convergence_hub_count", 0)

    trace_entry = _make_trace_entry(
        state=state,
        agent_name="Diff & Impact Analyst",
        node_name="diff_impact_node",
        summary=(
            f"Validated {len(normalized_files)} changed file(s); "
            f"blast radius affects {affected_total} downstream file(s) with {hub_total} convergence hub(s)."
        ),
        duration_ms=_elapsed_ms(t0),
    )

    return {
        "changed_files": normalized_files,
        "impact_report": impact_report,
        "evidence_citations": new_citations,
        "agent_trace": [trace_entry],
    }


SECURITY_REVIEWER_SYSTEM_PROMPT = """You are RepoMind's Security & Bug Reviewer agent.
Analyze the changed files, their AST symbols, recent git context, and downstream blast radius.
Identify genuine security vulnerabilities, correctness bugs, regressions, and missing error handling.
Every finding MUST cite an exact `file_path`, `symbol_name`, `start_line`, and `end_line` observed in the inspected code.
If verifier feedback indicates `missing_evidence`, prioritize the newly inspected files and symbols to substantiate or remove unsupported claims."""


def security_reviewer_node(state: PRReviewState, config: RunnableConfig) -> Dict[str, Any]:
    """
    Agent 2 — Security & Bug Reviewer.
    Reads key symbols/files (plus any `missing_evidence` targets on verifier retries)
    and produces structured `SecurityAuditOutput` findings.
    """
    t0 = time.monotonic()
    configurable = (config or {}).get("configurable", {})
    user = _get_configurable_user(state, config)
    repository_id = state["repository_id"]
    security_llm = configurable.get("security_llm")

    tools = build_pr_review_tools(user=user, repository_id=repository_id)
    tool_map = {t.name: t for t in tools}

    changed_files = state.get("changed_files", [])
    impact_report = state.get("impact_report", {})
    file_symbols = impact_report.get("file_symbols", {})
    current_revision = int(state.get("revision_count", 0))
    missing_evidence = state.get("missing_evidence", [])

    already_inspected = {
        (item.get("file_path"), item.get("symbol_name", ""))
        for item in state.get("inspected_code", [])
        if isinstance(item, dict)
    }

    new_inspected: List[Dict[str, Any]] = []
    candidate_citations: List[Dict[str, Any]] = []

    def _record_read_result(res: Dict[str, Any], source_tool: str) -> None:
        if not isinstance(res, dict) or res.get("success") is False:
            return
        fp = res.get("file_path", "")
        sym = res.get("symbol_name", "")
        s_line = int(res.get("start_line", 1))
        e_line = int(res.get("end_line", 1))
        new_inspected.append({
            "file_path": fp,
            "symbol_name": sym,
            "start_line": s_line,
            "end_line": e_line,
            "content": res.get("content", ""),
            "revision": current_revision + 1,
            "source_tool": source_tool,
        })
        candidate_citations.append({
            "file_path": fp,
            "start_line": s_line,
            "end_line": e_line,
            "symbol_name": sym,
            "source_tool": source_tool,
        })

    if current_revision == 0:
        # Initial pass: read symbols of changed files (fallback to read_file)
        for fp in changed_files:
            sym_defs = file_symbols.get(fp, [])
            read_any_symbol = False
            for sdef in sym_defs[:5]:
                sym_name = sdef.get("name", "") if isinstance(sdef, dict) else ""
                if not sym_name or (fp, sym_name) in already_inspected:
                    continue
                res = tool_map["read_symbol"].invoke({"file_path": fp, "symbol_name": sym_name})
                if res.get("success") is not False:
                    _record_read_result(res, "read_symbol")
                    already_inspected.add((fp, sym_name))
                    read_any_symbol = True

            if not read_any_symbol or (fp, "") not in already_inspected:
                res = tool_map["read_file"].invoke({"file_path": fp, "start_line": 1, "end_line": 120})
                if res.get("success") is not False:
                    _record_read_result(res, "read_file")
                    already_inspected.add((fp, ""))

        # Also inspect up to 2 convergence hubs for integration context
        for hub in impact_report.get("convergence_hubs", [])[:2]:
            hub_path = hub.get("file_path") if isinstance(hub, dict) else None
            if hub_path and (hub_path, "") not in already_inspected:
                res = tool_map["read_file"].invoke({"file_path": hub_path, "start_line": 1, "end_line": 80})
                if res.get("success") is not False:
                    _record_read_result(res, "read_file")
                    already_inspected.add((hub_path, ""))
    else:
        # Self-correction pass: inspect files/symbols referenced in missing_evidence
        known_files = list(changed_files) + [
            d.get("file_path", "")
            for d in (impact_report.get("direct_dependents", []) + impact_report.get("convergence_hubs", []))
            if isinstance(d, dict) and d.get("file_path")
        ]
        evidence_paths = _extract_candidate_paths_from_evidence(missing_evidence, known_files)
        targets_to_read = evidence_paths or changed_files

        for fp in targets_to_read[:5]:
            sym_res = tool_map["get_file_symbols"].invoke({"file_path": fp})
            sym_defs = sym_res.get("symbol_defs", []) if sym_res.get("success") is not False else []
            for sdef in sym_defs[:3]:
                sym_name = sdef.get("name", "") if isinstance(sdef, dict) else ""
                if sym_name and (fp, sym_name) not in already_inspected:
                    res = tool_map["read_symbol"].invoke({"file_path": fp, "symbol_name": sym_name})
                    if res.get("success") is not False:
                        _record_read_result(res, "read_symbol")
                        already_inspected.add((fp, sym_name))

            res = tool_map["read_file"].invoke({"file_path": fp, "start_line": 1, "end_line": 150})
            if res.get("success") is not False:
                _record_read_result(res, "read_file")

    all_inspected = list(state.get("inspected_code", [])) + new_inspected
    prompt_payload = {
        "pr_title": state.get("pr_title", ""),
        "pr_description": state.get("pr_description", ""),
        "changed_files": changed_files,
        "revision": current_revision + 1,
        "impact_summary": impact_report.get("summary", {}),
        "impact_risk": impact_report.get("risk_assessment", {}),
        "convergence_hubs": impact_report.get("convergence_hubs", []),
        "inspected_code": all_inspected,
        "prior_findings": state.get("findings", []),
        "missing_evidence": missing_evidence,
        "verifier_notes": state.get("verifier_notes", ""),
    }

    audit_output: SecurityAuditOutput = _invoke_structured_llm(
        injected_llm=security_llm,
        schema_cls=SecurityAuditOutput,
        system_prompt=SECURITY_REVIEWER_SYSTEM_PROMPT,
        user_payload=prompt_payload,
    )

    findings_dicts = [f.model_dump() for f in audit_output.findings]
    new_revision_count = current_revision + 1
    new_citations = _dedupe_new_citations(candidate_citations, state.get("evidence_citations", []))

    trace_entry = _make_trace_entry(
        state=state,
        agent_name="Security & Bug Reviewer",
        node_name="security_reviewer_node",
        summary=(
            f"Revision {new_revision_count}: reported {len(findings_dicts)} finding(s) "
            f"with overall risk '{audit_output.overall_risk}'."
        ),
        duration_ms=_elapsed_ms(t0),
    )

    return {
        "inspected_code": new_inspected,
        "findings": findings_dicts,
        "overall_risk": audit_output.overall_risk,
        "audit_summary": audit_output.summary,
        "revision_count": new_revision_count,
        "evidence_citations": new_citations,
        "agent_trace": [trace_entry],
    }


CITATION_VERIFIER_SYSTEM_PROMPT = """You are RepoMind's Citation Verifier agent.
Cross-check every reported SecurityFinding against the deterministic file-verification checks and harvested evidence citations.
Reject or flag any finding whose file_path, symbol_name, or line numbers are unsubstantiated or out of bounds.
If critical evidence is missing and revisions remain, set is_verified=False and list concrete missing_evidence items."""


def citation_verifier_node(state: PRReviewState, config: RunnableConfig) -> Dict[str, Any]:
    """
    Agent 3 — Citation Verifier.
    Cross-checks findings against actual repository files and harvested citations,
    then invokes structured `VerificationResult` output.
    """
    t0 = time.monotonic()
    configurable = (config or {}).get("configurable", {})
    user = _get_configurable_user(state, config)
    repository_id = state["repository_id"]
    verifier_llm = configurable.get("verifier_llm")

    findings = state.get("findings", [])
    citations = state.get("evidence_citations", [])
    cited_files = {c.get("file_path") for c in citations if isinstance(c, dict) and c.get("file_path")}

    deterministic_checks: List[Dict[str, Any]] = []
    new_verifier_citations: List[Dict[str, Any]] = []

    for finding in findings:
        if not isinstance(finding, dict):
            continue
        fp = str(finding.get("file_path", "")).strip()
        s_line = int(finding.get("start_line", 1) or 1)
        e_line = int(finding.get("end_line", s_line) or s_line)
        sym = str(finding.get("symbol_name", "")).strip()

        check_entry: Dict[str, Any] = {
            "title": finding.get("title", ""),
            "file_path": fp,
            "symbol_name": sym,
            "start_line": s_line,
            "end_line": e_line,
            "in_harvested_citations": fp in cited_files,
            "file_exists": False,
            "line_range_valid": False,
            "issue": None,
        }

        if not fp:
            check_entry["issue"] = "Finding is missing a file_path."
            deterministic_checks.append(check_entry)
            continue

        probe = execute_agent_tool(
            user=user,
            repository_id=repository_id,
            tool_name="read_file",
            arguments={"file_path": fp, "start_line": max(1, s_line), "end_line": max(1, e_line)},
            raise_errors=False,
        )
        if probe.get("success") is False:
            check_entry["issue"] = probe.get("error", f"Could not verify file '{fp}'.")
        else:
            total_lines = int(probe.get("total_lines", 0))
            check_entry["file_exists"] = True
            valid_lines = 1 <= s_line <= e_line <= max(1, total_lines)
            check_entry["line_range_valid"] = valid_lines
            if not valid_lines:
                check_entry["issue"] = (
                    f"Line range {s_line}-{e_line} is invalid for '{fp}' (total lines: {total_lines})."
                )
            else:
                new_verifier_citations.append({
                    "file_path": probe.get("file_path", fp),
                    "start_line": s_line,
                    "end_line": e_line,
                    "symbol_name": sym,
                    "source_tool": "citation_verifier",
                })

        deterministic_checks.append(check_entry)

    prompt_payload = {
        "pr_title": state.get("pr_title", ""),
        "changed_files": state.get("changed_files", []),
        "overall_risk": state.get("overall_risk", "low"),
        "findings": findings,
        "evidence_citations": citations,
        "deterministic_checks": deterministic_checks,
        "revision_count": state.get("revision_count", 1),
        "max_revisions": state.get("max_revisions", 2),
    }

    verification: VerificationResult = _invoke_structured_llm(
        injected_llm=verifier_llm,
        schema_cls=VerificationResult,
        system_prompt=CITATION_VERIFIER_SYSTEM_PROMPT,
        user_payload=prompt_payload,
    )

    verified_findings_dicts = [f.model_dump() for f in verification.verified_findings]
    if not verification.is_verified and not verified_findings_dicts:
        next_findings = findings
    else:
        next_findings = verified_findings_dicts

    deduped_citations = _dedupe_new_citations(new_verifier_citations, citations)

    trace_entry = _make_trace_entry(
        state=state,
        agent_name="Citation Verifier",
        node_name="citation_verifier_node",
        summary=(
            f"Verification {'passed' if verification.is_verified else 'needs revision'}: "
            f"{len(verified_findings_dicts)} verified finding(s), "
            f"{len(verification.missing_evidence)} missing evidence item(s)."
        ),
        duration_ms=_elapsed_ms(t0),
    )

    return {
        "is_verified": bool(verification.is_verified),
        "findings": next_findings,
        "missing_evidence": list(verification.missing_evidence),
        "verifier_notes": verification.verifier_notes,
        "evidence_citations": deduped_citations,
        "agent_trace": [trace_entry],
    }


def should_retry_verification(state: PRReviewState) -> str:
    """
    Conditional edge after `citation_verifier_node`:
    Loop back to `security_reviewer_node` when verification fails and revisions remain.
    """
    if not state.get("is_verified", False) and state.get("revision_count", 0) < state.get("max_revisions", 2):
        return "security_reviewer_node"
    return "human_approval_node"


def human_approval_node(state: PRReviewState) -> Dict[str, Any]:
    """
    Human-in-the-Loop Approval Gate.
    Pauses graph execution via LangGraph `interrupt()` when `require_approval` is True,
    waiting for `Command(resume={"decision": "approve" | "reject", "feedback": "..."})`.
    No non-idempotent side effects occur prior to `interrupt()`.
    """
    if not state.get("require_approval", True):
        trace_entry = _make_trace_entry(
            state=state,
            agent_name="Human Approval Gate",
            node_name="human_approval_node",
            summary="Auto-approved (require_approval=False).",
            duration_ms=0,
        )
        return {
            "approval_status": "auto_approved",
            "reviewer_feedback": state.get("reviewer_feedback", ""),
            "agent_trace": [trace_entry],
        }

    interrupt_payload = {
        "overall_risk": state.get("overall_risk", "low"),
        "findings": state.get("findings", []),
        "impact_report": state.get("impact_report", {}),
        "evidence_citations": state.get("evidence_citations", []),
    }
    resume_data = interrupt(interrupt_payload)

    decision_raw = ""
    feedback = ""
    if isinstance(resume_data, dict):
        decision_raw = str(resume_data.get("decision", "")).strip().lower()
        feedback = str(resume_data.get("feedback", "") or "").strip()
    elif isinstance(resume_data, str):
        decision_raw = resume_data.strip().lower()

    if decision_raw in ("approve", "approved"):
        approval_status = "approved"
    elif decision_raw in ("reject", "rejected"):
        approval_status = "rejected"
    else:
        raise ValueError(
            f"Invalid HITL resume decision '{decision_raw}'. Expected 'approve' or 'reject'."
        )

    trace_entry = _make_trace_entry(
        state=state,
        agent_name="Human Approval Gate",
        node_name="human_approval_node",
        summary=f"Human reviewer decision: {approval_status}.",
        duration_ms=0,
    )

    return {
        "approval_status": approval_status,
        "reviewer_feedback": feedback,
        "agent_trace": [trace_entry],
    }


def finalize_report_node(state: PRReviewState) -> Dict[str, Any]:
    """
    Format a clean Markdown `final_report` combining blast radius, verified findings,
    risk level, approval status, and reviewer feedback.
    """
    t0 = time.monotonic()
    pr_title = state.get("pr_title") or "Untitled Pull Request"
    changed_files = state.get("changed_files", [])
    overall_risk = state.get("overall_risk", "low").upper()
    approval_status = state.get("approval_status", "pending")
    is_verified = state.get("is_verified", False)
    audit_summary = state.get("audit_summary", "")
    verifier_notes = state.get("verifier_notes", "")
    reviewer_feedback = state.get("reviewer_feedback", "")
    findings = state.get("findings", [])
    impact_summary = (state.get("impact_report") or {}).get("summary", {})
    hubs = (state.get("impact_report") or {}).get("convergence_hubs", [])

    lines = [
        f"# PR Review & Security Audit: {pr_title}",
        "",
        f"- **Overall Risk:** {overall_risk}",
        f"- **Approval Status:** {approval_status}",
        f"- **Verification:** {'Verified' if is_verified else 'Unverified (max revisions reached)'}",
        f"- **Changed Files ({len(changed_files)}):** {', '.join(f'`{f}`' for f in changed_files)}",
        "",
        "## Blast Radius Summary",
        f"- **Total Downstream Affected Files:** {impact_summary.get('total_affected_files', 0)}",
        f"- **Direct Dependents:** {impact_summary.get('direct_dependent_count', 0)}",
        f"- **Transitive Dependents:** {impact_summary.get('transitive_dependent_count', 0)}",
        f"- **Convergence Hubs:** {impact_summary.get('convergence_hub_count', 0)}",
    ]

    if hubs:
        hub_names = ", ".join(f"`{h.get('file_path')}`" for h in hubs if isinstance(h, dict) and h.get("file_path"))
        if hub_names:
            lines.append(f"- **Hub Files:** {hub_names}")

    if audit_summary:
        lines.extend(["", "## Audit Summary", audit_summary])

    lines.extend(["", f"## Verified Findings ({len(findings)})"])
    if not findings:
        lines.append("No security, regression, or bug findings reported.")
    else:
        for idx, f in enumerate(findings, 1):
            sev = str(f.get("severity", "low")).upper()
            lines.extend([
                f"### {idx}. [{sev}] {f.get('title', 'Finding')}",
                f"- **Category:** {f.get('category', 'general')}",
                f"- **Location:** `{f.get('file_path', '')}` (`{f.get('symbol_name', '')}`, lines {f.get('start_line', 1)}-{f.get('end_line', 1)})",
                f"- **Description:** {f.get('description', '')}",
                f"- **Recommendation:** {f.get('recommendation', '')}",
                "",
            ])

    if verifier_notes:
        lines.extend(["## Verifier Notes", verifier_notes])

    if reviewer_feedback:
        lines.extend(["", "## Human Reviewer Feedback", reviewer_feedback])

    final_report = "\n".join(lines).strip()

    trace_entry = _make_trace_entry(
        state=state,
        agent_name="Report Finalizer",
        node_name="finalize_report_node",
        summary=f"Finalized Markdown report with status '{approval_status}'.",
        duration_ms=_elapsed_ms(t0),
    )

    return {
        "final_report": final_report,
        "agent_trace": [trace_entry],
    }


# ─── 6. Graph Construction & Checkpointer ────────────────────────────────────

_POSTGRES_POOL: Optional[Any] = None


def _is_postgres_configured() -> bool:
    """Return True when Django is configured to use PostgreSQL or DATABASE_URL points to Postgres."""
    engine = settings.DATABASES.get("default", {}).get("ENGINE", "")
    if "postgresql" in engine or "postgis" in engine:
        return True
    db_url = os.getenv("DATABASE_URL", "").strip().lower()
    return db_url.startswith("postgres://") or db_url.startswith("postgresql://")


def _build_postgres_dsn() -> str:
    """Build a psycopg connection string from DATABASE_URL or Django DATABASES['default']."""
    db_url = os.getenv("DATABASE_URL", "").strip()
    if db_url.lower().startswith(("postgres://", "postgresql://")):
        return db_url
    db_cfg = settings.DATABASES.get("default", {})
    user = quote_plus(str(db_cfg.get("USER", "")))
    password = quote_plus(str(db_cfg.get("PASSWORD", "")))
    host = db_cfg.get("HOST", "localhost") or "localhost"
    port = db_cfg.get("PORT", "5432") or "5432"
    name = db_cfg.get("NAME", "postgres")
    return f"postgresql://{user}:{password}@{host}:{port}/{name}"


def get_pr_review_checkpointer() -> Any:
    """
    Factory returning a durable `PostgresSaver` when PostgreSQL is configured,
    or falling back cleanly to `InMemorySaver` on SQLite / local unit tests.
    """
    global _POSTGRES_POOL

    if _is_postgres_configured():
        from langgraph.checkpoint.postgres import PostgresSaver
        from psycopg_pool import ConnectionPool

        dsn = _build_postgres_dsn()
        pool = ConnectionPool(
            conninfo=dsn,
            max_size=10,
            kwargs={"autocommit": True, "prepare_threshold": 0},
        )
        checkpointer = PostgresSaver(pool)
        checkpointer.setup()
        _POSTGRES_POOL = pool
        logger.info("Initialized durable LangGraph PostgresSaver checkpointer.")
        return checkpointer

    logger.debug("Using InMemorySaver checkpointer (SQLite / non-PostgreSQL backend).")
    return InMemorySaver()


PR_REVIEW_CHECKPOINTER = InMemorySaver()
_USING_DURABLE_CHECKPOINTER = False


def build_pr_review_graph(checkpointer: Optional[Any] = None):
    """Build and compile the 3-agent PR Review & Security Audit StateGraph."""
    builder = StateGraph(PRReviewState)

    builder.add_node("diff_impact_node", diff_impact_node)
    builder.add_node("security_reviewer_node", security_reviewer_node)
    builder.add_node("citation_verifier_node", citation_verifier_node)
    builder.add_node("human_approval_node", human_approval_node)
    builder.add_node("finalize_report_node", finalize_report_node)

    builder.add_edge(START, "diff_impact_node")
    builder.add_edge("diff_impact_node", "security_reviewer_node")
    builder.add_edge("security_reviewer_node", "citation_verifier_node")
    builder.add_conditional_edges(
        "citation_verifier_node",
        should_retry_verification,
        {
            "security_reviewer_node": "security_reviewer_node",
            "human_approval_node": "human_approval_node",
        },
    )
    builder.add_edge("human_approval_node", "finalize_report_node")
    builder.add_edge("finalize_report_node", END)

    return builder.compile(checkpointer=checkpointer or PR_REVIEW_CHECKPOINTER)


PR_REVIEW_GRAPH = build_pr_review_graph(PR_REVIEW_CHECKPOINTER)


def _get_active_pr_review_graph():
    """Lazily upgrade the module-level graph to PostgresSaver when Postgres is configured."""
    global PR_REVIEW_CHECKPOINTER, PR_REVIEW_GRAPH, _USING_DURABLE_CHECKPOINTER

    if not _USING_DURABLE_CHECKPOINTER and _is_postgres_configured():
        PR_REVIEW_CHECKPOINTER = get_pr_review_checkpointer()
        PR_REVIEW_GRAPH = build_pr_review_graph(PR_REVIEW_CHECKPOINTER)
        _USING_DURABLE_CHECKPOINTER = True

    return PR_REVIEW_GRAPH


# ─── 7. Public Entry-Point Runners ───────────────────────────────────────────

def _format_graph_output(raw_state: Dict[str, Any], thread_id: str) -> Dict[str, Any]:
    """Convert raw LangGraph execution output into a 100% JSON-serializable dict."""
    is_interrupted = "__interrupt__" in raw_state and bool(raw_state["__interrupt__"])
    approval_status = raw_state.get("approval_status", "pending")

    if is_interrupted:
        status_str = "awaiting_approval"
    elif approval_status == "rejected":
        status_str = "rejected"
    else:
        status_str = "completed"

    deduped_citations = _dedupe_new_citations(raw_state.get("evidence_citations", []))

    return {
        "status": status_str,
        "thread_id": thread_id,
        "repository_id": raw_state.get("repository_id"),
        "overall_risk": raw_state.get("overall_risk", "low"),
        "audit_summary": raw_state.get("audit_summary", ""),
        "impact_report": raw_state.get("impact_report", {}),
        "findings": list(raw_state.get("findings", [])),
        "is_verified": bool(raw_state.get("is_verified", False)),
        "missing_evidence": list(raw_state.get("missing_evidence", [])),
        "verifier_notes": raw_state.get("verifier_notes", ""),
        "revision_count": int(raw_state.get("revision_count", 0)),
        "evidence_citations": deduped_citations,
        "agent_trace": list(raw_state.get("agent_trace", [])),
        "approval_status": approval_status,
        "reviewer_feedback": raw_state.get("reviewer_feedback", ""),
        "final_report": raw_state.get("final_report", ""),
    }


def run_pr_review(
    user: Any,
    repository_id: int,
    changed_files: List[str],
    pr_title: str = "",
    pr_description: str = "",
    require_approval: bool = True,
    max_revisions: int = 2,
    thread_id: Optional[str] = None,
    security_llm: Optional[Any] = None,
    verifier_llm: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Start a multi-agent PR Review & Security Audit workflow for an authenticated repository.
    """
    _resolve_authenticated_repo(user, repository_id)

    if not isinstance(changed_files, list) or len(changed_files) == 0:
        raise ValueError('"changed_files" must be a non-empty list of repository-relative file paths.')

    for fp in changed_files:
        if not isinstance(fp, str) or not fp.strip():
            raise ValueError('Every entry in "changed_files" must be a non-empty string.')

    try:
        safe_max_rev = max(1, min(int(max_revisions), 3))
    except (TypeError, ValueError):
        safe_max_rev = 2

    resolved_thread_id = thread_id or f"pr-review-{user.id}-{repository_id}-{uuid.uuid4().hex[:12]}"

    initial_state: PRReviewState = {
        "repository_id": int(repository_id),
        "user_id": int(user.id),
        "changed_files": [fp.strip() for fp in changed_files],
        "pr_title": str(pr_title or "").strip(),
        "pr_description": str(pr_description or "").strip(),
        "require_approval": bool(require_approval),
        "impact_report": {},
        "inspected_code": [],
        "findings": [],
        "overall_risk": "low",
        "audit_summary": "",
        "is_verified": False,
        "missing_evidence": [],
        "verifier_notes": "",
        "revision_count": 0,
        "max_revisions": safe_max_rev,
        "evidence_citations": [],
        "agent_trace": [],
        "approval_status": "pending",
        "reviewer_feedback": "",
        "final_report": "",
    }

    config: RunnableConfig = {
        "configurable": {
            "thread_id": resolved_thread_id,
            "user": user,
            "security_llm": security_llm,
            "verifier_llm": verifier_llm,
        }
    }

    graph = _get_active_pr_review_graph()

    PRReviewThread.objects.update_or_create(
        thread_id=resolved_thread_id,
        defaults={
            "user": user,
            "repository_id": int(repository_id),
            "status": "pending",
        },
    )

    result = graph.invoke(initial_state, config=config)
    formatted = _format_graph_output(result, resolved_thread_id)
    PRReviewThread.objects.filter(thread_id=resolved_thread_id).update(status=formatted["status"])
    return formatted


def resume_pr_review(
    user: Any,
    repository_id: int,
    thread_id: str,
    decision: str = "approve",
    feedback: str = "",
    security_llm: Optional[Any] = None,
    verifier_llm: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Resume an interrupted PR Review workflow via `Command(resume=...)` after validating
    both repository ownership and durable thread ownership across workers/restarts.
    """
    _resolve_authenticated_repo(user, repository_id)

    if not thread_id or not isinstance(thread_id, str) or not thread_id.strip():
        raise ValueError('A non-empty "thread_id" string is required.')

    clean_thread_id = thread_id.strip()
    norm_decision = str(decision or "").strip().lower()
    if norm_decision not in ("approve", "reject"):
        raise ValueError('Decision must be either "approve" or "reject".')

    # Multi-worker durable ownership check stored in DB (survives restarts/workers)
    thread_record = PRReviewThread.objects.filter(thread_id=clean_thread_id).first()
    if thread_record is not None:
        if thread_record.user_id != user.id or thread_record.repository_id != int(repository_id):
            raise PermissionError(
                "You are not authorized to resume this PR review thread."
            )

    config: RunnableConfig = {
        "configurable": {
            "thread_id": clean_thread_id,
            "user": user,
            "security_llm": security_llm,
            "verifier_llm": verifier_llm,
        }
    }

    graph = _get_active_pr_review_graph()
    snapshot = graph.get_state(config)
    saved_values = getattr(snapshot, "values", None) or {}
    if not saved_values:
        raise ValueError(f"No PR review session found for thread_id '{clean_thread_id}'.")

    if saved_values.get("user_id") != user.id or saved_values.get("repository_id") != int(repository_id):
        raise PermissionError(
            "You are not authorized to resume this PR review thread."
        )

    if not getattr(snapshot, "next", None):
        raise ValueError(f"PR review thread '{clean_thread_id}' is already completed and not awaiting approval.")

    result = graph.invoke(
        Command(resume={"decision": norm_decision, "feedback": str(feedback or "").strip()}),
        config=config,
    )
    formatted = _format_graph_output(result, clean_thread_id)
    PRReviewThread.objects.filter(thread_id=clean_thread_id).update(status=formatted["status"])
    return formatted
