"""
Agent Tool Layer for RepoMind Impact Analysis.

Exposes RepoMind's deterministic impact analysis engine as pure, request-independent
Python functions ready for Gemini Function Calling, LangChain, and agentic workflows.

Guarantees:
1. Strict server-side user authorization and repository binding (prevents tenant IDOR).
2. Path traversal security (blocks ../ and absolute file escaping).
3. Max depth clamping (protects against unbounded LLM depth parameters).
4. Declarative Gemini-compatible tool schema definitions without leaking tenant context.
"""

import json
import logging
from pathlib import Path
from typing import Dict, List, Any, Tuple, Optional

from django.conf import settings
from repositories.models import Repository

from .resolver import validate_safe_path, SecurityException
from .graph import build_dependency_graph
from .analyzer import analyze_file_impact, analyze_multi_file_impact, analyze_symbol_impact
from .advisory import generate_ai_advisory

logger = logging.getLogger(__name__)


# ─── Security & Authorization Helpers ─────────────────────────────────────────

def _resolve_authenticated_repo(user: Any, repository_id: int) -> Tuple[Repository, Path]:
    """
    Resolve and authorize repository access for a given user.
    Enforces strict repository ownership: raises Repository.DoesNotExist if the repo
    does not belong to the user, preventing any LLM-induced tenant or repository spoofing.
    Verifies that the repository's local source directory exists on disk.
    """
    repo = Repository.objects.get(pk=repository_id, user=user)

    repo_dir = settings.CLONED_REPOS_DIR / f"{repo.owner}_{repo.name}_{repo.id}"
    if not repo_dir.exists() or not repo_dir.is_dir():
        raise FileNotFoundError(
            f"Repository source files for '{repo.owner}/{repo.name}' ({repository_id}) "
            "are not available locally. Please sync or re-analyse repository first."
        )

    return repo, repo_dir


def _clamp_max_depth(max_depth: Any) -> int:
    """Clamp max_depth to a safe boundary between 1 and 10 (default: 6)."""
    try:
        depth = int(max_depth)
    except (TypeError, ValueError):
        depth = 6
    return max(1, min(depth, 10))


# ─── Core Tool Functions ──────────────────────────────────────────────────────

def list_impact_files(
    user: Any,
    repository_id: int,
    force_rebuild: bool = False,
) -> Dict[str, Any]:
    """
    List all supported source code files in the repository that can be analyzed for impact,
    along with suggested high-coupling hub files.
    """
    repo, repo_dir = _resolve_authenticated_repo(user, repository_id)
    graph = build_dependency_graph(repo.id, repo_dir, force_rebuild=force_rebuild)

    hub_candidates = sorted(
        graph.reverse_graph.keys(),
        key=lambda f: len(graph.reverse_graph.get(f, [])),
        reverse=True,
    )
    suggested = [f for f in hub_candidates if len(graph.reverse_graph.get(f, [])) > 0][:8]

    return {
        'repository_id': repo.id,
        'revision': graph.revision,
        'total_files': len(graph.all_files),
        'files': list(graph.all_files),
        'suggested_files': suggested,
        'suggested_hub_files': suggested,
    }


def analyze_file_impact_tool(
    user: Any,
    repository_id: int,
    file_path: str,
    max_depth: int = 6,
    include_advisory: bool = False,
    force_rebuild: bool = False,
) -> Dict[str, Any]:
    """
    Perform deterministic single-file impact analysis.
    Identifies direct and transitive downstream dependents, circular dependencies,
    and calculates an explainable risk score.
    """
    repo, repo_dir = _resolve_authenticated_repo(user, repository_id)

    if not file_path or not isinstance(file_path, str) or not file_path.strip():
        raise ValueError('A valid "file_path" string is required.')

    target_full_path = validate_safe_path(repo_dir, file_path.strip())
    rel_path = str(target_full_path.relative_to(repo_dir))

    graph = build_dependency_graph(repo.id, repo_dir, force_rebuild=force_rebuild)
    if rel_path not in graph.all_files:
        raise ValueError(f"File '{rel_path}' is not a supported source code file in this repository.")

    safe_depth = _clamp_max_depth(max_depth)
    result = analyze_file_impact(graph, rel_path, max_depth=safe_depth)

    if include_advisory:
        result['ai_advisory'] = generate_ai_advisory(result)

    return result


def analyze_multi_file_impact_tool(
    user: Any,
    repository_id: int,
    file_paths: List[str],
    max_depth: int = 6,
    include_advisory: bool = False,
    force_rebuild: bool = False,
) -> Dict[str, Any]:
    """
    Perform composite multi-file impact analysis across multiple changed files.
    Identifies convergence hubs (modules impacted by multiple changed files)
    and joint blast radius.
    """
    repo, repo_dir = _resolve_authenticated_repo(user, repository_id)

    if not isinstance(file_paths, (list, tuple)) or len(file_paths) == 0:
        raise ValueError('"file_paths" must be a non-empty list of file path strings.')

    # Validate and deduplicate file paths preserving order
    normalized_paths: List[str] = []
    seen: set = set()
    for fp in file_paths:
        if not isinstance(fp, str) or not fp.strip():
            raise ValueError('All items in "file_paths" must be non-empty strings.')
        target_full_path = validate_safe_path(repo_dir, fp.strip())
        rel_p = str(target_full_path.relative_to(repo_dir))
        if rel_p not in seen:
            seen.add(rel_p)
            normalized_paths.append(rel_p)

    graph = build_dependency_graph(repo.id, repo_dir, force_rebuild=force_rebuild)
    for p in normalized_paths:
        if p not in graph.all_files:
            raise ValueError(f"File '{p}' is not a supported source code file in this repository.")

    safe_depth = _clamp_max_depth(max_depth)
    result = analyze_multi_file_impact(graph, normalized_paths, max_depth=safe_depth)

    if include_advisory:
        result['ai_advisory'] = generate_ai_advisory(result)

    return result


def analyze_symbol_impact_tool(
    user: Any,
    repository_id: int,
    file_path: str,
    symbol_name: str,
    max_depth: int = 6,
    include_advisory: bool = False,
    force_rebuild: bool = False,
) -> Dict[str, Any]:
    """
    Perform fine-grained symbol-level impact analysis for a specific function, class, or method.
    Traces active caller scopes, separates passive imports, and maps transitive call chains.
    """
    repo, repo_dir = _resolve_authenticated_repo(user, repository_id)

    if not file_path or not isinstance(file_path, str) or not file_path.strip():
        raise ValueError('A valid "file_path" string is required.')

    if not symbol_name or not isinstance(symbol_name, str) or not symbol_name.strip():
        raise ValueError('A valid "symbol_name" string is required.')

    target_full_path = validate_safe_path(repo_dir, file_path.strip())
    rel_path = str(target_full_path.relative_to(repo_dir))

    graph = build_dependency_graph(repo.id, repo_dir, force_rebuild=force_rebuild)
    if rel_path not in graph.all_files:
        raise ValueError(f"File '{rel_path}' is not a supported source code file in this repository.")

    safe_depth = _clamp_max_depth(max_depth)
    result = analyze_symbol_impact(graph, rel_path, symbol_name.strip(), max_depth=safe_depth)

    if include_advisory:
        result['ai_advisory'] = generate_ai_advisory(result)

    return result


# ─── Gemini Function Declarations / Tool Schemas ──────────────────────────────

IMPACT_AGENT_TOOL_SCHEMAS: List[Dict[str, Any]] = [
    {
        "name": "list_impact_files",
        "description": "List all source files available for impact analysis in the repository, along with suggested high-coupling hub files.",
        "parameters": {
            "type": "object",
            "properties": {
                "force_rebuild": {
                    "type": "boolean",
                    "description": "Whether to force a rebuild of the dependency graph cache.",
                    "default": False,
                }
            },
            "required": [],
        },
    },
    {
        "name": "analyze_file_impact",
        "description": "Perform deterministic impact analysis on a single repository file, calculating direct and transitive dependents, dependency paths, circular dependencies, and risk metrics.",
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Repository-relative path of the target file to analyze (e.g. 'backend/api/models.py').",
                },
                "max_depth": {
                    "type": "integer",
                    "description": "Maximum traversal depth in the reverse dependency graph (default: 6, max: 10).",
                    "default": 6,
                },
                "include_advisory": {
                    "type": "boolean",
                    "description": "Whether to generate an optional qualitative AI advisory (default: false).",
                    "default": False,
                },
                "force_rebuild": {
                    "type": "boolean",
                    "description": "Whether to force a rebuild of the dependency graph cache.",
                    "default": False,
                },
            },
            "required": ["file_path"],
        },
    },
    {
        "name": "analyze_multi_file_impact",
        "description": "Perform multi-file composite impact analysis across a set of changed repository files, detecting convergence hubs, blast radius, and joint regression risks.",
        "parameters": {
            "type": "object",
            "properties": {
                "file_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of repository-relative file paths to analyze together.",
                },
                "max_depth": {
                    "type": "integer",
                    "description": "Maximum traversal depth in the reverse dependency graph (default: 6, max: 10).",
                    "default": 6,
                },
                "include_advisory": {
                    "type": "boolean",
                    "description": "Whether to generate an optional qualitative AI advisory (default: false).",
                    "default": False,
                },
                "force_rebuild": {
                    "type": "boolean",
                    "description": "Whether to force a rebuild of the dependency graph cache.",
                    "default": False,
                },
            },
            "required": ["file_paths"],
        },
    },
    {
        "name": "analyze_symbol_impact",
        "description": "Perform fine-grained, symbol-level impact analysis for a specific function, class, or method, tracing active caller scopes across direct and transitive reverse call chains and distinguishing passive imports.",
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Repository-relative path where the target symbol is defined.",
                },
                "symbol_name": {
                    "type": "string",
                    "description": "Name of the target function, class, or method to trace.",
                },
                "max_depth": {
                    "type": "integer",
                    "description": "Maximum call propagation depth (default: 6, max: 10).",
                    "default": 6,
                },
                "include_advisory": {
                    "type": "boolean",
                    "description": "Whether to generate an optional qualitative AI advisory (default: false).",
                    "default": False,
                },
                "force_rebuild": {
                    "type": "boolean",
                    "description": "Whether to force a rebuild of the dependency graph cache.",
                    "default": False,
                },
            },
            "required": ["file_path", "symbol_name"],
        },
    },
]


def execute_impact_tool(
    user: Any,
    repository_id: int,
    tool_name: str,
    arguments: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Safely dispatch an impact tool call requested by an LLM or agent.
    Enforces server-side user authorization and repository binding.
    Any 'user' or 'repository_id' keys inside arguments are ignored/overridden.
    """
    args = dict(arguments or {})
    # Strip any client/LLM-supplied tenant or repo overrides to prevent spoofing
    args.pop('user', None)
    args.pop('repository_id', None)

    if tool_name == 'list_impact_files':
        force_rebuild = bool(args.get('force_rebuild', False))
        return list_impact_files(
            user=user,
            repository_id=repository_id,
            force_rebuild=force_rebuild,
        )

    elif tool_name in ('analyze_file_impact', 'analyze_file_impact_tool'):
        return analyze_file_impact_tool(
            user=user,
            repository_id=repository_id,
            file_path=args.get('file_path', ''),
            max_depth=args.get('max_depth', 6),
            include_advisory=bool(args.get('include_advisory', False)),
            force_rebuild=bool(args.get('force_rebuild', False)),
        )

    elif tool_name in ('analyze_multi_file_impact', 'analyze_multi_file_impact_tool'):
        return analyze_multi_file_impact_tool(
            user=user,
            repository_id=repository_id,
            file_paths=args.get('file_paths', []),
            max_depth=args.get('max_depth', 6),
            include_advisory=bool(args.get('include_advisory', False)),
            force_rebuild=bool(args.get('force_rebuild', False)),
        )

    elif tool_name in ('analyze_symbol_impact', 'analyze_symbol_impact_tool'):
        return analyze_symbol_impact_tool(
            user=user,
            repository_id=repository_id,
            file_path=args.get('file_path', ''),
            symbol_name=args.get('symbol_name', ''),
            max_depth=args.get('max_depth', 6),
            include_advisory=bool(args.get('include_advisory', False)),
            force_rebuild=bool(args.get('force_rebuild', False)),
        )

    else:
        valid_tools = [s['name'] for s in IMPACT_AGENT_TOOL_SCHEMAS]
        raise ValueError(
            f"Unknown tool '{tool_name}'. Available impact tools: {', '.join(valid_tools)}"
        )

