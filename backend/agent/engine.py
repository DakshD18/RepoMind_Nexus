"""
Custom ReAct Agent Engine for RepoMind Nexus (Phase 5 Step 5.2).

Orchestrates multi-turn Gemini Function Calling agentic investigation loops with:
1. Strict tenant authorization upfront via _resolve_authenticated_repo.
2. Disciplined ReAct workflow with deterministic tool selection.
3. Automatic evidence citation harvesting and visited-file tracking.
4. Context protection through observation compacting and char truncation.
5. Duplicate tool call deduplication guards.
6. Graceful recoverable error handling with self-correction.
7. Forced evidence synthesis when max_iterations is reached.
"""

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Dict, List, Any, Tuple, Optional, Set, Callable

from django.conf import settings
from repositories.models import Repository

from impact.tools import _resolve_authenticated_repo
from impact.resolver import SecurityException
from impact.graph import get_repository_revision
from .tools import execute_agent_tool, get_gemini_tools
from .cache import lookup_semantic_cache, store_semantic_cache
from .prompts import (
    AGENT_SYSTEM_INSTRUCTION,
    FORCED_SYNTHESIS_PROMPT,
    INTENT_ROUTER_PROMPT,
    CONVERSATIONAL_AGENT_SYSTEM_INSTRUCTION,
)

logger = logging.getLogger(__name__)


# ─── 1. State & Trace Dataclasses ─────────────────────────────────────────────

@dataclass
class AgentStep:
    step_number: int
    thought: str
    tool_name: str
    tool_arguments: Dict[str, Any]
    observation_summary: Dict[str, Any]
    is_error: bool = False
    duration_ms: int = 0


@dataclass
class AgentInvestigationState:
    query: str
    repository_id: int
    iteration: int = 0
    max_iterations: int = 8
    mode: str = 'investigate'
    cache_hit: bool = False
    repo_revision: str = ""
    steps: List[AgentStep] = field(default_factory=list)
    visited_files: Set[str] = field(default_factory=set)
    tools_used: List[str] = field(default_factory=list)
    evidence_citations: List[Dict[str, Any]] = field(default_factory=list)
    status: str = 'investigating'  # 'investigating' | 'completed' | 'max_iterations_reached' | 'error'
    final_answer: str = ""
    total_duration_ms: int = 0

    def to_dict(self) -> Dict[str, Any]:
        """Convert investigation state to 100% JSON-serializable API dictionary."""
        return {
            'answer': self.final_answer,
            'status': self.status,
            'mode': self.mode,
            'cache_hit': self.cache_hit,
            'repo_revision': self.repo_revision,
            'query': self.query,
            'repository_id': self.repository_id,
            'evidence_citations': list(self.evidence_citations),
            'investigation_trace': [
                {
                    'step_number': s.step_number,
                    'thought': s.thought,
                    'tool_name': s.tool_name,
                    'tool_arguments': s.tool_arguments,
                    'observation_summary': s.observation_summary,
                    'is_error': s.is_error,
                    'duration_ms': s.duration_ms,
                }
                for s in self.steps
            ],
            'visited_files': sorted(list(self.visited_files)),
            'tools_used': list(self.tools_used),
            'summary': {
                'total_steps': len(self.steps),
                'total_iterations': self.iteration,
                'max_iterations': self.max_iterations,
                'total_duration_ms': self.total_duration_ms,
                'status': self.status,
                'mode': self.mode,
                'cache_hit': self.cache_hit,
                'repo_revision': self.repo_revision,
                'total_citations': len(self.evidence_citations),
                'total_files_visited': len(self.visited_files),
            },
        }


# ─── 2. Helpers: Compacting, Citations & Extraction ───────────────────────────

def _compact_observation(observation: Any) -> Any:
    """
    Ensure observation payload does not exceed 8,000 characters when serialized to JSON.
    Truncates large string fields or excessive lists to preserve Gemini context window.
    """
    try:
        raw_json = json.dumps(observation, default=str)
    except Exception:
        raw_json = str(observation)

    if len(raw_json) <= 8000:
        return observation

    if isinstance(observation, dict):
        compacted = {}
        for k, v in observation.items():
            if isinstance(v, str) and len(v) > 1500:
                compacted[k] = v[:1500] + "... [truncated]"
            elif isinstance(v, list) and len(v) > 8:
                compacted[k] = v[:8] + [f"... [{len(v) - 8} items omitted]"]
            else:
                compacted[k] = v

        try:
            if len(json.dumps(compacted, default=str)) <= 8000:
                return compacted
        except Exception:
            pass

    return {
        'truncated_result': raw_json[:7800] + "\n... [Observation truncated to 8,000 character limit]"
    }


def _harvest_citations(
    tool_name: str,
    args: Dict[str, Any],
    observation: Dict[str, Any],
    state: AgentInvestigationState,
) -> None:
    """
    Extract structured evidence citations (file_path, start_line, end_line, symbol_name, source_tool)
    from tool outputs and register visited files in state.
    """
    if not isinstance(observation, dict):
        return

    # Skip recording citations from failed calls
    if observation.get('success') is False or observation.get('is_error') is True:
        return

    def _add_citation(fp: str, s_line: int = 1, e_line: int = 1, sym: str = ''):
        if not fp or not isinstance(fp, str):
            return
        clean_fp = fp.strip()
        state.visited_files.add(clean_fp)

        # Avoid duplicate citations
        for existing in state.evidence_citations:
            if (
                existing.get('file_path') == clean_fp
                and existing.get('start_line') == s_line
                and existing.get('end_line') == e_line
                and existing.get('symbol_name') == sym
            ):
                return

        state.evidence_citations.append({
            'file_path': clean_fp,
            'start_line': int(s_line),
            'end_line': int(e_line),
            'symbol_name': sym,
            'source_tool': tool_name,
        })

    if tool_name == 'read_file':
        fp = observation.get('file_path') or args.get('file_path', '')
        s_line = observation.get('start_line', args.get('start_line', 1))
        e_line = observation.get('end_line', args.get('end_line', 1))
        _add_citation(fp, s_line, e_line)

    elif tool_name == 'read_symbol':
        fp = observation.get('file_path') or args.get('file_path', '')
        s_line = observation.get('start_line', 1)
        e_line = observation.get('end_line', 1)
        sym = observation.get('symbol_name') or args.get('symbol_name', '')
        _add_citation(fp, s_line, e_line, sym=sym)

    elif tool_name == 'search_repository':
        for res in observation.get('results', []):
            if isinstance(res, dict):
                _add_citation(
                    res.get('file_path', ''),
                    res.get('start_line', 1),
                    res.get('end_line', 1),
                    res.get('symbol_name', ''),
                )

    elif tool_name == 'get_file_symbols':
        fp = observation.get('file_path') or args.get('file_path', '')
        state.visited_files.add(fp)
        for sdef in observation.get('symbol_defs', []):
            if isinstance(sdef, dict):
                _add_citation(
                    fp,
                    sdef.get('start_line', 1),
                    sdef.get('end_line', 1),
                    sdef.get('name', ''),
                )

    elif tool_name in ('analyze_file_impact', 'analyze_file_impact_tool'):
        target = observation.get('target_file') or args.get('file_path', '')
        _add_citation(target)
        for imp in observation.get('impacted_files', []):
            if isinstance(imp, dict) and imp.get('file_path'):
                state.visited_files.add(imp['file_path'])

    elif tool_name in ('analyze_multi_file_impact', 'analyze_multi_file_impact_tool'):
        for tf in observation.get('target_files', args.get('file_paths', [])):
            _add_citation(tf)
        for hub in observation.get('convergence_hubs', []):
            if isinstance(hub, dict) and hub.get('file_path'):
                state.visited_files.add(hub['file_path'])

    elif tool_name in ('analyze_symbol_impact', 'analyze_symbol_impact_tool'):
        target_f = observation.get('target_file') or args.get('file_path', '')
        target_s = observation.get('target_symbol') or args.get('symbol_name', '')
        _add_citation(target_f, sym=target_s)
        for caller in observation.get('direct_callers', []):
            if isinstance(caller, dict) and caller.get('caller_file'):
                _add_citation(
                    caller['caller_file'],
                    s_line=caller.get('call_site_line', 1),
                    e_line=caller.get('call_site_line', 1),
                    sym=caller.get('caller_scope', ''),
                )

    elif tool_name == 'get_git_history':
        if args.get('file_path'):
            state.visited_files.add(args['file_path'])
        for commit in observation.get('commits', []):
            for cf in commit.get('files_changed', []):
                state.visited_files.add(cf)

    elif tool_name == 'list_impact_files':
        for sf in observation.get('suggested_files', []):
            state.visited_files.add(sf)


def _extract_candidate_components(candidate: Any) -> Tuple[str, List[Any]]:
    """Extract model thought/reasoning text and any function_call objects from a candidate."""
    if not candidate or not hasattr(candidate, 'content') or not candidate.content:
        return "", []

    parts = getattr(candidate.content, 'parts', []) or []
    thought_segments = []
    function_calls = []

    for part in parts:
        fc = getattr(part, 'function_call', None)
        if fc is not None:
            function_calls.append(fc)
        text = getattr(part, 'text', None)
        if text and text.strip():
            thought_segments.append(text.strip())

    thought = " ".join(thought_segments)
    return thought, function_calls


# ─── 3. Custom ReAct Agent Investigation Loop ─────────────────────────────────

def _generate_with_fallback(client: Any, primary_model: str, contents: Any, config: Any) -> Any:
    """
    Executes generate_content with primary_model, automatically falling back across
    fast/lightweight alternative models if temporary 503 capacity or 429 rate limit spikes occur.
    """
    candidate_models = [primary_model]
    for alt in ['gemini-3.5-flash-lite', 'gemini-3.6-flash', 'gemini-3.1-flash-lite']:
        if alt not in candidate_models:
            candidate_models.append(alt)

    last_error = None
    for model_candidate in candidate_models:
        try:
            return client.models.generate_content(
                model=model_candidate,
                contents=contents,
                config=config,
            )
        except Exception as e:
            last_error = e
            err_str = str(e).lower()
            if any(term in err_str for term in ['503', 'unavailable', '429', 'resource_exhausted', 'demand', 'capacity']):
                logger.warning(
                    "Model %s encountered temporary capacity/quota limit (%s). Falling back to next available model...",
                    model_candidate,
                    str(e)[:120],
                )
                continue
            raise e

    raise last_error


# ─── 3. Intent Routing & Conversational Fast Path ─────────────────────────────

INVESTIGATE_REGEX = re.compile(
    r'\b('
    r'search(\s+for|\s+code|\s+repository)?|'
    r'find(\s+all|\s+files|\s+usages|\s+references)?|'
    r'look\s*up|'
    r'where\s+(is|are|can\s+i\s+find)|'
    r'blast\s*radius|'
    r'impact(\s+of|\s+analysis)?|'
    r'dependenc(y|ies)|depend(s)?\s+on|'
    r'caller(s)?|call\s*graph|'
    r'git\s+(log|history|commits?)|recent\s+commits?|who\s+(wrote|authored|modified|changed|committed)|'
    r'repo(sitory)?\s+health|technical\s+debt|cyclomatic|maintainability|'
    r'read\s+(file|symbol)|parse\s+(file|source|ast)|inspect\s+file|'
    r'check\s+(file|repo|codebase)|'
    r'which\s+files'
    r')\b',
    re.IGNORECASE,
)

CONVERSATIONAL_REGEX = re.compile(
    r'\b('
    r'explain(\s+(that|this|the\s+above|it|further|again))?|'
    r'summariz(e|ation)(\s+(that|this|the\s+above|the\s+risks|findings|results|it))?|'
    r'(write|generate|create|add)\s+((a|some)\s+)?(unit\s+)?tests?|'
    r'(refactor|rewrite|optimize|simplify)(\s+(that|this|the\s+code|it))?|'
    r'what\s+(do|does|did)\s+you\s+mean|'
    r'can\s+you\s+clarify|clarify(\s+(that|this))?|'
    r'how\s+does\s+(that|this|it)\s+work|'
    r'why\s+(did|is|are)\s+(you|that|this)|'
    r'thanks|thank\s+you|'
    r'from\s+(the\s+)?code\s+above|'
    r'you\s+just\s+(found|mentioned|showed|analyzed|shared)|'
    r'(that|this)\s+(function|method|class|snippet|file|implementation)|'
    r'the\s+(first|second|third|last)\s+file|'
    r'in\s+simpler?\s+(words|terms)|in\s+plain\s+english|'
    r'give\s+me\s+an\s+example|'
    r'what\s+does\s+line\b'
    r')\b',
    re.IGNORECASE,
)


def classify_query_intent(
    query: str,
    chat_history: Optional[List[Dict[str, Any]]] = None,
    llm_client: Optional[Any] = None,
) -> str:
    """
    Classify a user query given recent chat_history into 'CONVERSATIONAL' or 'INVESTIGATE'.

    Fast Path 1: If no previous turns exist (empty or None chat_history),
                 immediately returns 'INVESTIGATE' with zero LLM calls.
    Fast Path 2: Deterministic regex heuristics on clear follow-up patterns
                 vs. explicit investigation / tool requests.
    Fallback: Lightweight LLM classification using INTENT_ROUTER_PROMPT if inconclusive.
    """
    if not chat_history:
        return "INVESTIGATE"

    q_clean = (query or "").strip()
    if not q_clean:
        return "INVESTIGATE"

    # Fast Path 2A: Strong investigation trigger takes priority
    if INVESTIGATE_REGEX.search(q_clean):
        return "INVESTIGATE"

    # Fast Path 2B: Strong conversational follow-up expression
    if CONVERSATIONAL_REGEX.search(q_clean):
        return "CONVERSATIONAL"

    # Fallback: Lightweight LLM classification
    if llm_client is not None or os.getenv('GEMINI_API_KEY'):
        try:
            if llm_client is not None:
                client = llm_client
            else:
                from google import genai
                client = genai.Client(api_key=os.getenv('GEMINI_API_KEY'))

            history_lines = []
            for item in (chat_history or [])[-4:]:
                r = item.get('role', 'user')
                c = (item.get('content') or item.get('text') or '')[:300]
                history_lines.append(f"{r}: {c}")
            history_summary = "\n".join(history_lines)

            prompt = (
                f"{INTENT_ROUTER_PROMPT}\n\n"
                f"--- CONVERSATION HISTORY ---\n{history_summary}\n\n"
                f"--- USER QUERY ---\n{q_clean}\n\n"
                f"Classification (CONVERSATIONAL or INVESTIGATE):"
            )

            from google.genai import types
            config = types.GenerateContentConfig(temperature=0.0)
            model_name = os.getenv('GEMINI_MODEL', 'gemini-2.5-flash')
            resp = _generate_with_fallback(
                client=client,
                primary_model=model_name,
                contents=[types.Content(role="user", parts=[types.Part.from_text(text=prompt)])],
                config=config,
            )
            raw_text = (getattr(resp, 'text', '') or '').strip().upper()
            if "CONVERSATIONAL" in raw_text:
                return "CONVERSATIONAL"
            if "INVESTIGATE" in raw_text:
                return "INVESTIGATE"
        except Exception as e:
            logger.warning("LLM intent classification failed: %s; defaulting to INVESTIGATE", e)

    return "INVESTIGATE"


def run_conversational_turn(
    user: Any,
    repository_id: int,
    query: str,
    chat_history: List[Dict[str, Any]],
    prior_citations: Optional[List[Dict[str, Any]]] = None,
    llm_client: Optional[Any] = None,
    repo_revision: str = "",
) -> Dict[str, Any]:
    """
    Execute a fast single-pass conversational follow-up turn without tools.
    Enforces server-side tenant authorization upfront.
    Preserves prior_citations from the session.
    """
    start_time = time.time()

    # 1. Enforce strict server-side tenant authorization upfront
    repo, repo_dir = _resolve_authenticated_repo(user, repository_id)
    if not repo_revision:
        repo_revision = get_repository_revision(repo_dir)

    # 2. LLM Client setup
    model_name = os.getenv('GEMINI_MODEL', 'gemini-2.5-flash')
    if llm_client is None:
        api_key = os.getenv('GEMINI_API_KEY', '').strip()
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is not configured. Please add it to your environment or backend/.env.")
        from google import genai
        client = genai.Client(api_key=api_key)
    else:
        client = llm_client

    # 3. Conversation history building
    from google.genai import types

    contents: List[types.Content] = []
    if chat_history:
        for item in chat_history:
            role = item.get('role', 'user')
            if role == 'assistant':
                role = 'model'
            text_val = item.get('content') or item.get('text') or ''
            if not text_val and 'parts' in item:
                parts_val = item['parts']
                if isinstance(parts_val, list):
                    text_val = " ".join(str(p) for p in parts_val)
            if text_val:
                contents.append(
                    types.Content(role=role, parts=[types.Part.from_text(text=str(text_val))])
                )

    contents.append(
        types.Content(role="user", parts=[types.Part.from_text(text=query.strip())])
    )

    # 4. Single tool-free Gemini call
    config = types.GenerateContentConfig(
        system_instruction=CONVERSATIONAL_AGENT_SYSTEM_INSTRUCTION,
        temperature=0.2,
    )

    response = _generate_with_fallback(
        client=client,
        primary_model=model_name,
        contents=contents,
        config=config,
    )

    candidate = response.candidates[0] if response and response.candidates else None
    thought, _ = _extract_candidate_components(candidate)
    final_answer = thought or getattr(response, 'text', '') or "Follow-up question answered."

    duration_ms = int((time.time() - start_time) * 1000)
    citations = list(prior_citations or [])
    visited_files = sorted(list({
        c['file_path'] for c in citations
        if isinstance(c, dict) and c.get('file_path')
    }))

    return {
        'answer': final_answer,
        'status': 'completed',
        'mode': 'conversational',
        'cache_hit': False,
        'repo_revision': repo_revision,
        'query': query.strip(),
        'repository_id': repo.id,
        'evidence_citations': citations,
        'investigation_trace': [],
        'visited_files': visited_files,
        'tools_used': [],
        'summary': {
            'total_steps': 0,
            'total_iterations': 1,
            'max_iterations': 1,
            'total_duration_ms': duration_ms,
            'status': 'completed',
            'mode': 'conversational',
            'cache_hit': False,
            'repo_revision': repo_revision,
            'total_citations': len(citations),
            'total_files_visited': len(visited_files),
        },
    }


# ─── 4. Custom ReAct Agent Investigation Loop ─────────────────────────────────

def run_agent_investigation(
    user: Any,
    repository_id: int,
    query: str,
    max_iterations: int = 8,
    chat_history: Optional[List[Dict[str, Any]]] = None,
    llm_client: Optional[Any] = None,
    route_mode: str = "auto",
    prior_citations: Optional[List[Dict[str, Any]]] = None,
    use_cache: bool = True,
    similarity_threshold: float = 0.92,
    embed_fn: Optional[Callable[[str], List[float]]] = None,
) -> Dict[str, Any]:
    """
    Execute an evidence-driven ReAct investigation on a repository.

    Args:
        user: Authenticated Django user initiating the investigation.
        repository_id: Database ID of the target repository.
        query: User question or investigation request.
        max_iterations: Maximum ReAct loop iterations (bounded between 1 and 12).
        chat_history: Optional previous messages [{'role': 'user'|'model', 'content': '...'}]
        llm_client: Optional injected Gemini client for deterministic testing.
        route_mode: 'auto' | 'investigate' | 'conversational'.
        prior_citations: Optional citations from previous assistant messages in session.
        use_cache: Whether to use revision-aware semantic caching.
        similarity_threshold: Cosine similarity threshold for vector cache match (default 0.92).
        embed_fn: Optional custom embedding function for deterministic testing.

    Returns:
        JSON-serializable dictionary with final answer, citations, trace, and summary.
    """
    start_time = time.time()

    # 1. Enforce strict server-side tenant authorization upfront
    repo, repo_dir = _resolve_authenticated_repo(user, repository_id)

    # 2. Compute content-based repository revision
    repo_revision = get_repository_revision(repo_dir)

    # 3. Check routing mode
    mode_str = (route_mode or "auto").lower().strip()
    is_conversational = False
    if mode_str == "conversational":
        is_conversational = True
    elif mode_str == "auto":
        intent = classify_query_intent(query=query, chat_history=chat_history, llm_client=llm_client)
        if intent == "CONVERSATIONAL":
            is_conversational = True

    if is_conversational:
        return run_conversational_turn(
            user=user,
            repository_id=repository_id,
            query=query,
            chat_history=chat_history or [],
            prior_citations=prior_citations,
            llm_client=llm_client,
            repo_revision=repo_revision,
        )

    # 4. Revision-Aware Semantic Cache Lookup (INVESTIGATE mode)
    if use_cache:
        cached_result = lookup_semantic_cache(
            repository_id=repo.id,
            repo_revision=repo_revision,
            query=query,
            similarity_threshold=similarity_threshold,
            embed_fn=embed_fn,
        )
        if cached_result is not None:
            return cached_result

    # 5. Parameter clamping & State initialization
    try:
        max_iter = int(max_iterations)
    except (TypeError, ValueError):
        max_iter = 8
    safe_max_iterations = max(1, min(max_iter, 12))

    state = AgentInvestigationState(
        query=query.strip(),
        repository_id=repo.id,
        max_iterations=safe_max_iterations,
        mode='investigate',
        cache_hit=False,
        repo_revision=repo_revision,
    )

    # Seed prior citations if provided
    if prior_citations:
        for pc in prior_citations:
            if isinstance(pc, dict) and pc.get('file_path'):
                clean_fp = pc['file_path'].strip()
                state.visited_files.add(clean_fp)
                if not any(
                    existing.get('file_path') == clean_fp
                    and existing.get('start_line') == pc.get('start_line', 1)
                    and existing.get('end_line') == pc.get('end_line', 1)
                    and existing.get('symbol_name') == pc.get('symbol_name', '')
                    for existing in state.evidence_citations
                ):
                    state.evidence_citations.append(dict(pc))

    # 4. LLM Client setup
    model_name = os.getenv('GEMINI_MODEL', 'gemini-2.5-flash')
    if llm_client is None:
        api_key = os.getenv('GEMINI_API_KEY', '').strip()
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is not configured. Please add it to your environment or backend/.env.")
        from google import genai
        client = genai.Client(api_key=api_key)
    else:
        client = llm_client

    # 5. Conversation history building
    from google.genai import types

    contents: List[types.Content] = []

    if chat_history:
        for item in chat_history:
            role = item.get('role', 'user')
            if role == 'assistant':
                role = 'model'
            text_val = item.get('content') or item.get('text') or ''
            if not text_val and 'parts' in item:
                parts_val = item['parts']
                if isinstance(parts_val, list):
                    text_val = " ".join(str(p) for p in parts_val)
            if text_val:
                contents.append(
                    types.Content(role=role, parts=[types.Part.from_text(text=str(text_val))])
                )

    contents.append(
        types.Content(role="user", parts=[types.Part.from_text(text=query.strip())])
    )

    executed_calls: Dict[Tuple[str, str], Dict[str, Any]] = {}
    gemini_tools = get_gemini_tools()

    # 6. Core ReAct Loop
    for current_iter in range(1, safe_max_iterations + 1):
        state.iteration = current_iter

        config = types.GenerateContentConfig(
            system_instruction=AGENT_SYSTEM_INSTRUCTION,
            temperature=0.1,
            tools=gemini_tools,
        )

        response = _generate_with_fallback(
            client=client,
            primary_model=model_name,
            contents=contents,
            config=config,
        )

        candidate = response.candidates[0] if response and response.candidates else None
        thought, function_calls = _extract_candidate_components(candidate)

        # Case A: Model returned NO function calls -> Final Answer reached
        if not function_calls:
            final_text = thought
            if not final_text and hasattr(response, 'text') and response.text:
                final_text = response.text

            state.final_answer = final_text or "Investigation completed without final output."
            state.status = 'completed'
            state.total_duration_ms = int((time.time() - start_time) * 1000)
            res_dict = state.to_dict()
            if use_cache and res_dict.get('status') == 'completed':
                store_semantic_cache(
                    repository_id=repo.id,
                    repo_revision=repo_revision,
                    query=query,
                    response_payload=res_dict,
                    embed_fn=embed_fn,
                )
            return res_dict

        # Case B: Model returned one or more function calls
        # Append exact model turn into contents
        contents.append(candidate.content)

        function_response_parts: List[types.Part] = []

        for fc in function_calls:
            fc_name = getattr(fc, 'name', '')
            fc_args = dict(getattr(fc, 'args', {}) or {})
            step_start = time.time()

            if fc_name not in state.tools_used:
                state.tools_used.append(fc_name)

            # Check duplicate identical calls
            canonical_args_str = json.dumps(fc_args, sort_keys=True, default=str)
            call_key = (fc_name, canonical_args_str)

            if call_key in executed_calls:
                obs = {
                    'status': 'duplicate_call_skipped',
                    'tool_name': fc_name,
                    'message': f"Tool '{fc_name}' with these exact arguments was already executed previously. Review earlier results and proceed to the next step or final answer.",
                    'previous_result': executed_calls[call_key],
                }
                is_err = False
            else:
                obs = execute_agent_tool(
                    user=user,
                    repository_id=repo.id,
                    tool_name=fc_name,
                    arguments=fc_args,
                    raise_errors=False,
                )
                is_err = (obs.get('success') is False) or ('error' in obs and not obs.get('success', True))
                executed_calls[call_key] = obs

            step_duration = int((time.time() - step_start) * 1000)

            # Harvest citations & visited files
            _harvest_citations(fc_name, fc_args, obs, state)

            # Record step in trace
            step_obj = AgentStep(
                step_number=len(state.steps) + 1,
                thought=thought,
                tool_name=fc_name,
                tool_arguments=fc_args,
                observation_summary=obs,
                is_error=is_err,
                duration_ms=step_duration,
            )
            state.steps.append(step_obj)

            # Wrap compact observation in function response part
            compact_obs = _compact_observation(obs)
            function_response_parts.append(
                types.Part.from_function_response(
                    name=fc_name,
                    response={'result': compact_obs},
                )
            )

        # Append turn's function response back to contents
        contents.append(
            types.Content(role="user", parts=function_response_parts)
        )

    # 7. Forced Evidence Synthesis when max_iterations reached
    state.status = 'max_iterations_reached'
    contents.append(
        types.Content(
            role="user",
            parts=[types.Part.from_text(text=FORCED_SYNTHESIS_PROMPT)],
        )
    )

    synthesis_config = types.GenerateContentConfig(
        system_instruction=AGENT_SYSTEM_INSTRUCTION,
        temperature=0.2,
    )

    try:
        synth_response = _generate_with_fallback(
            client=client,
            primary_model=model_name,
            contents=contents,
            config=synthesis_config,
        )
        synth_candidate = synth_response.candidates[0] if synth_response and synth_response.candidates else None
        synth_thought, _ = _extract_candidate_components(synth_candidate)
        state.final_answer = synth_thought or getattr(synth_response, 'text', '') or "Investigation concluded at maximum iteration limit."
    except Exception as e:
        logger.warning("Forced synthesis call failed: %s", e)
        state.final_answer = (
            f"Investigation reached maximum iterations ({safe_max_iterations}). "
            f"Analyzed {len(state.visited_files)} files across {len(state.steps)} steps."
        )

    state.total_duration_ms = int((time.time() - start_time) * 1000)
    res_dict = state.to_dict()
    if use_cache and res_dict.get('status') == 'completed':
        store_semantic_cache(
            repository_id=repo.id,
            repo_revision=repo_revision,
            query=query,
            response_payload=res_dict,
            embed_fn=embed_fn,
        )
    return res_dict

