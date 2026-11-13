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
import time
from dataclasses import dataclass, field
from typing import Dict, List, Any, Tuple, Optional, Set

from django.conf import settings
from repositories.models import Repository

from impact.tools import _resolve_authenticated_repo
from impact.resolver import SecurityException
from .tools import execute_agent_tool, get_gemini_tools
from .prompts import AGENT_SYSTEM_INSTRUCTION, FORCED_SYNTHESIS_PROMPT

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


def run_agent_investigation(
    user: Any,
    repository_id: int,
    query: str,
    max_iterations: int = 8,
    chat_history: Optional[List[Dict[str, Any]]] = None,
    llm_client: Optional[Any] = None,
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

    Returns:
        JSON-serializable dictionary with final answer, citations, trace, and summary.
    """
    start_time = time.time()

    # 1. Enforce strict server-side tenant authorization upfront
    repo, repo_dir = _resolve_authenticated_repo(user, repository_id)

    # 2. Parameter clamping & State initialization
    try:
        max_iter = int(max_iterations)
    except (TypeError, ValueError):
        max_iter = 8
    safe_max_iterations = max(1, min(max_iter, 12))

    state = AgentInvestigationState(
        query=query.strip(),
        repository_id=repo.id,
        max_iterations=safe_max_iterations,
    )

    # 3. LLM Client setup
    model_name = os.getenv('GEMINI_MODEL', 'gemini-2.5-flash')
    if llm_client is None:
        api_key = os.getenv('GEMINI_API_KEY', '').strip()
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is not configured. Please add it to your environment or backend/.env.")
        from google import genai
        client = genai.Client(api_key=api_key)
    else:
        client = llm_client

    # 4. Conversation history building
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

    # 5. Core ReAct Loop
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
            return state.to_dict()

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

    # 6. Forced Evidence Synthesis when max_iterations reached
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
    return state.to_dict()

