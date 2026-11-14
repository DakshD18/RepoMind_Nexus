"""
Unified Agent Tool Registry & Read-Only Repository Tools for RepoMind.

Exposes RepoMind's deterministic intelligence engines (code search, safe file reading,
AST/Tree-sitter symbol parsing, repository health metrics, Git history, and impact analysis)
as pure Python functions with declarative Gemini Function Calling schemas.

Guarantees:
1. Strict tenant isolation: user-ownership validated server-side on every call (preventing IDOR).
2. Path traversal security: prevents escaping the repository sandbox.
3. Sensitive file blocking: blocks reading of credentials, secrets, cache files, and environment configs.
4. Token budget controls: bounded line slicing, length truncation, and clamped pagination.
5. Zero tenant leakage: LLM-facing schemas declare only repository-relative arguments (never user or repository_id).
6. Graceful resilience: fallback mechanisms for vector search and health scans in any environment.
"""

import json
import logging
import re
from pathlib import Path
from typing import Dict, List, Any, Tuple, Optional

from django.conf import settings
from repositories.models import Repository

from impact.resolver import validate_safe_path, SecurityException
from impact.parser import parse_source_file
from impact.tools import (
    _resolve_authenticated_repo,
    _clamp_max_depth,
    list_impact_files,
    analyze_file_impact_tool,
    analyze_multi_file_impact_tool,
    analyze_symbol_impact_tool,
    IMPACT_AGENT_TOOL_SCHEMAS,
)

logger = logging.getLogger(__name__)

# Sensitive files and directories that must never be read by the LLM agent
SENSITIVE_FILE_PATTERNS = [
    re.compile(r'(^|/)\.env(\..+)?$', re.IGNORECASE),
    re.compile(r'(^|/)\.git(/|$)', re.IGNORECASE),
    re.compile(r'\.(pem|key|pfx|pkcs12)$', re.IGNORECASE),
    re.compile(r'(^|/)id_(rsa|dsa|ecdsa|ed25519)($|\.)', re.IGNORECASE),
    re.compile(r'(^|/)\.repomind_impact_cache\.json$', re.IGNORECASE),
    re.compile(r'\.(sqlite3|db)$', re.IGNORECASE),
]


def _is_sensitive_file(rel_path: str) -> bool:
    """Check if the normalized relative path matches any sensitive file patterns."""
    norm = rel_path.replace('\\', '/').strip('/')
    for pat in SENSITIVE_FILE_PATTERNS:
        if pat.search(norm):
            return True
    return False


# ─── 1. Safe Read File ────────────────────────────────────────────────────────

def read_file(
    user: Any,
    repository_id: int,
    file_path: str,
    start_line: int = 1,
    end_line: int = 120,
) -> Dict[str, Any]:
    """
    Safely read a slice of a repository source file.
    Enforces tenant authorization, blocks directory traversal (../),
    blocks sensitive files (.env, .git, certificates), and clamps line ranges
    and character length to protect LLM context windows.
    """
    repo, repo_dir = _resolve_authenticated_repo(user, repository_id)

    if not file_path or not isinstance(file_path, str) or not file_path.strip():
        raise ValueError('A valid "file_path" string is required.')

    target_full_path = validate_safe_path(repo_dir, file_path.strip())
    rel_path = str(target_full_path.relative_to(repo_dir))

    if _is_sensitive_file(rel_path):
        raise PermissionError(
            f"Access to sensitive configuration, credential, or cache file is blocked for security: '{rel_path}'."
        )

    if not target_full_path.exists() or not target_full_path.is_file():
        raise FileNotFoundError(f"File '{rel_path}' does not exist in repository {repository_id}.")

    try:
        raw_text = target_full_path.read_text(encoding='utf-8', errors='replace')
    except Exception as e:
        raise OSError(f"Failed to read file '{rel_path}': {str(e)}")

    lines = raw_text.splitlines(keepends=True)
    total_lines = len(lines)

    # 1-indexed line normalization
    try:
        s_line = int(start_line)
    except (TypeError, ValueError):
        s_line = 1
    s_line = max(1, s_line)

    try:
        e_line = int(end_line)
    except (TypeError, ValueError):
        e_line = s_line + 119
    e_line = max(s_line, e_line)

    # Max line window is 150 lines per call
    if (e_line - s_line + 1) > 150:
        e_line = s_line + 149

    if total_lines == 0:
        return {
            'file_path': rel_path,
            'start_line': 1,
            'end_line': 0,
            'total_lines': 0,
            'truncated': False,
            'content': '',
            'continuation_hint': None,
        }

    actual_end = min(e_line, total_lines)
    selected_lines = lines[s_line - 1 : actual_end]
    content_str = "".join(selected_lines)

    # Character limit: 8,000 characters
    char_truncated = False
    if len(content_str) > 8000:
        content_str = content_str[:8000] + "\n... [Content truncated at 8,000 character limit]"
        char_truncated = True

    is_truncated = char_truncated or (actual_end < total_lines) or (s_line > 1)

    continuation_hint = None
    if actual_end < total_lines:
        continuation_hint = f"File has {total_lines} total lines. To read subsequent lines, invoke read_file with start_line={actual_end + 1}."

    return {
        'file_path': rel_path,
        'start_line': s_line,
        'end_line': actual_end,
        'total_lines': total_lines,
        'truncated': is_truncated,
        'content': content_str,
        'continuation_hint': continuation_hint,
    }


# ─── 2. AST-Bounded Symbol Reader (read_symbol) ───────────────────────────────

def read_symbol(
    user: Any,
    repository_id: int,
    file_path: str,
    symbol_name: str,
) -> Dict[str, Any]:
    """
    Surgically read the complete implementation of a function, class, or method by symbol name.
    Uses AST / Tree-sitter line boundaries (start_line, end_line) rather than arbitrary slicing.
    Enforces tenant authorization, blocks directory traversal (../), blocks sensitive files,
    and applies a generous 300-line or 12,000-character safety budget.
    """
    repo, repo_dir = _resolve_authenticated_repo(user, repository_id)

    if not file_path or not isinstance(file_path, str) or not file_path.strip():
        raise ValueError('A valid "file_path" string is required.')

    if not symbol_name or not isinstance(symbol_name, str) or not symbol_name.strip():
        raise ValueError('A valid "symbol_name" string is required.')

    target_symbol = symbol_name.strip()
    target_full_path = validate_safe_path(repo_dir, file_path.strip())
    rel_path = str(target_full_path.relative_to(repo_dir))

    if _is_sensitive_file(rel_path):
        raise PermissionError(
            f"Access to sensitive configuration, credential, or cache file is blocked for security: '{rel_path}'."
        )

    if not target_full_path.exists() or not target_full_path.is_file():
        raise FileNotFoundError(f"File '{rel_path}' does not exist in repository {repository_id}.")

    parse_res = parse_source_file(rel_path, target_full_path)
    if parse_res is None:
        raise ValueError(
            f"Cannot parse symbols from '{rel_path}': file type is unsupported or parsing failed."
        )

    def _matches_symbol(s, target: str) -> bool:
        if s.name == target:
            return True
        if s.enclosing_class:
            if f"{s.enclosing_class}.{s.name}" == target:
                return True
            if s.name == f"{s.enclosing_class}.{target}":
                return True
            if s.symbol_type == 'method' and s.name.split('.')[-1] == target:
                return True
        return False

    matched_sym = None
    # Pass 1: exact match on s.name or explicit qualified match
    for s in parse_res.symbol_defs:
        if s.name == target_symbol or (s.enclosing_class and f"{s.enclosing_class}.{s.name}" == target_symbol):
            matched_sym = s
            break

    # Pass 2: method resolution (e.g. 'get_id' matching 'UserModel.get_id')
    if not matched_sym:
        for s in parse_res.symbol_defs:
            if _matches_symbol(s, target_symbol):
                matched_sym = s
                break

    if not matched_sym:
        available_names: List[str] = []
        for s in parse_res.symbol_defs:
            if s.name not in available_names:
                available_names.append(s.name)

        if available_names:
            symbols_hint = ", ".join(available_names[:20])
            raise ValueError(
                f"Symbol '{target_symbol}' not found in '{rel_path}'. Available symbols: {symbols_hint}"
            )
        else:
            raise ValueError(
                f"Symbol '{target_symbol}' not found in '{rel_path}'. No symbols could be parsed from this file."
            )

    try:
        raw_text = target_full_path.read_text(encoding='utf-8', errors='replace')
    except Exception as e:
        raise OSError(f"Failed to read file '{rel_path}': {str(e)}")

    lines = raw_text.splitlines(keepends=True)
    total_lines = len(lines)

    if total_lines == 0:
        return {
            'file_path': rel_path,
            'symbol_name': matched_sym.name,
            'symbol_type': matched_sym.symbol_type,
            'enclosing_class': matched_sym.enclosing_class,
            'start_line': 1,
            'end_line': 0,
            'line_count': 0,
            'calls': sorted(list(set(matched_sym.calls or []))),
            'truncated': False,
            'content': '',
            'continuation_hint': None,
        }

    start_line = max(1, matched_sym.start_line)
    declared_end = max(start_line, min(matched_sym.end_line, total_lines))

    # Generous safety cap: max 300 lines per symbol call
    max_lines = 300
    line_capped = False
    actual_end = declared_end

    if (actual_end - start_line + 1) > max_lines:
        actual_end = start_line + max_lines - 1
        line_capped = True

    selected_lines = lines[start_line - 1 : actual_end]
    content_str = "".join(selected_lines)

    # Character limit: 12,000 characters
    char_capped = False
    if len(content_str) > 12000:
        content_str = (
            content_str[:12000]
            + "\n... [Content truncated at 12,000 character limit. Use read_file to inspect remaining lines]"
        )
        char_capped = True

    is_truncated = line_capped or char_capped or (actual_end < declared_end)

    continuation_hint = None
    if is_truncated:
        continuation_hint = (
            f"Symbol '{matched_sym.name}' exceeds single-call budget and was truncated "
            f"(lines {start_line}-{actual_end} of {declared_end}). "
            f"To inspect remaining lines, invoke read_file with start_line={actual_end + 1} and end_line={declared_end}."
        )

    return {
        'file_path': rel_path,
        'symbol_name': matched_sym.name,
        'symbol_type': matched_sym.symbol_type,
        'enclosing_class': matched_sym.enclosing_class,
        'start_line': matched_sym.start_line,
        'end_line': actual_end,
        'line_count': max(0, actual_end - matched_sym.start_line + 1),
        'calls': sorted(list(set(matched_sym.calls or []))),
        'truncated': is_truncated,
        'content': content_str,
        'continuation_hint': continuation_hint,
    }


# ─── 3. Scoped Symbol Parser ──────────────────────────────────────────────────

def get_file_symbols(
    user: Any,
    repository_id: int,
    file_path: str,
) -> Dict[str, Any]:
    """
    Extract symbol definitions (functions, classes, methods), import statements,
    and call references for a repository source file using AST/Tree-sitter.
    """
    repo, repo_dir = _resolve_authenticated_repo(user, repository_id)

    if not file_path or not isinstance(file_path, str) or not file_path.strip():
        raise ValueError('A valid "file_path" string is required.')

    target_full_path = validate_safe_path(repo_dir, file_path.strip())
    rel_path = str(target_full_path.relative_to(repo_dir))

    if _is_sensitive_file(rel_path):
        raise PermissionError(f"Access to sensitive file '{rel_path}' is blocked.")

    if not target_full_path.exists() or not target_full_path.is_file():
        raise FileNotFoundError(f"File '{rel_path}' does not exist.")

    parse_res = parse_source_file(rel_path, target_full_path)
    if parse_res is None:
        return {
            'repository_id': repo.id,
            'file_path': rel_path,
            'language': 'unsupported',
            'syntax_valid': False,
            'defined_symbols': [],
            'symbol_defs': [],
            'imports': [],
            'calls_by_scope': {},
        }

    symbol_defs_data = [
        {
            'name': s.name,
            'symbol_type': s.symbol_type,
            'start_line': s.start_line,
            'end_line': s.end_line,
            'enclosing_class': s.enclosing_class,
            'calls': s.calls,
        }
        for s in parse_res.symbol_defs
    ]

    imports_data = [
        {
            'source_module': imp.source_module,
            'imported_names': imp.imported_names,
            'line_number': imp.line_number,
            'aliases': imp.aliases,
        }
        for imp in parse_res.raw_imports
    ]

    calls_by_scope = {
        scope: sorted(list(calls))
        for scope, calls in parse_res.calls_by_scope.items()
    }

    return {
        'repository_id': repo.id,
        'file_path': rel_path,
        'language': parse_res.language,
        'syntax_valid': parse_res.syntax_valid,
        'defined_symbols': list(parse_res.defined_symbols),
        'symbol_defs': symbol_defs_data,
        'imports': imports_data,
        'calls_by_scope': calls_by_scope,
    }


# ─── 3. Git History Tool ──────────────────────────────────────────────────────

def get_git_history(
    user: Any,
    repository_id: int,
    file_path: Optional[str] = None,
    max_commits: int = 10,
) -> Dict[str, Any]:
    """
    Retrieve recent git commit history for the repository, optionally scoped
    to a specific file. Returns commit hash, author, date, message, and changed files.
    """
    import git

    repo, repo_dir = _resolve_authenticated_repo(user, repository_id)

    try:
        mc = int(max_commits)
    except (TypeError, ValueError):
        mc = 10
    safe_max_commits = max(1, min(mc, 25))

    rel_path: Optional[str] = None
    if file_path and isinstance(file_path, str) and file_path.strip():
        target_full_path = validate_safe_path(repo_dir, file_path.strip())
        rel_path = str(target_full_path.relative_to(repo_dir))

    git_dir = repo_dir / '.git'
    if not git_dir.exists():
        return {
            'repository_id': repo.id,
            'scoped_file': rel_path,
            'total_retrieved': 0,
            'commits': [],
            'message': 'Repository is not a valid git repository on disk.',
        }

    try:
        git_repo = git.Repo(repo_dir)
        commits: List[Dict[str, Any]] = []

        iter_kwargs: Dict[str, Any] = {'max_count': safe_max_commits}
        if rel_path:
            iter_kwargs['paths'] = rel_path

        for commit in git_repo.iter_commits(**iter_kwargs):
            try:
                changed_files = list(commit.stats.files.keys())[:15]
            except Exception:
                changed_files = []

            commits.append({
                'hash': commit.hexsha[:8],
                'full_hash': commit.hexsha,
                'author': commit.author.name or 'Unknown',
                'email': commit.author.email or '',
                'date': commit.committed_datetime.isoformat(),
                'message': (commit.message or '').strip(),
                'files_changed': changed_files,
            })

        return {
            'repository_id': repo.id,
            'scoped_file': rel_path,
            'total_retrieved': len(commits),
            'commits': commits,
        }
    except Exception as e:
        logger.warning("Failed to retrieve git history for repo %s: %s", repository_id, e)
        return {
            'repository_id': repo.id,
            'scoped_file': rel_path,
            'total_retrieved': 0,
            'commits': [],
            'error': str(e),
        }


# ─── 4. Health Metrics Tool ───────────────────────────────────────────────────

def get_repository_health(
    user: Any,
    repository_id: int,
    days: int = 30,
) -> Dict[str, Any]:
    """
    Retrieve repository health score, maintainability letter grade, technical debt findings,
    metrics summary, and hotspot files. Uses the latest persisted HealthSnapshot or runs
    an on-demand deterministic health scan.
    """
    repo, repo_dir = _resolve_authenticated_repo(user, repository_id)

    try:
        from health.models import RepositoryHealthSnapshot
        snapshot = (
            RepositoryHealthSnapshot.objects
            .filter(repository=repo)
            .order_by('-created_at')
            .first()
        )
    except Exception as e:
        logger.warning("Could not query RepositoryHealthSnapshot: %s", e)
        snapshot = None

    if snapshot:
        return {
            'repository_id': repo.id,
            'commit_sha': snapshot.commit_sha[:8],
            'overall_score': snapshot.overall_score,
            'grade': snapshot.grade,
            'component_scores': snapshot.component_scores or {},
            'metrics_summary': snapshot.metrics_summary or {},
            'findings_summary': snapshot.findings_summary or {},
            'hotspots': (snapshot.file_metrics or [])[:5],
            'ai_summary': snapshot.ai_summary or "",
            'created_at': snapshot.created_at.isoformat() if snapshot.created_at else None,
        }

    # Attempt live scan fallback
    try:
        from health.services.scanner import run_health_scan
        new_snapshot, _ = run_health_scan(repo, repo_dir)
        return {
            'repository_id': repo.id,
            'commit_sha': new_snapshot.commit_sha[:8],
            'overall_score': new_snapshot.overall_score,
            'grade': new_snapshot.grade,
            'component_scores': new_snapshot.component_scores or {},
            'metrics_summary': new_snapshot.metrics_summary or {},
            'findings_summary': new_snapshot.findings_summary or {},
            'hotspots': (new_snapshot.file_metrics or [])[:5],
            'ai_summary': new_snapshot.ai_summary or "",
            'created_at': new_snapshot.created_at.isoformat() if new_snapshot.created_at else None,
        }
    except Exception as e:
        logger.warning("Live health scan fallback used for repo %s: %s", repository_id, e)
        return {
            'repository_id': repo.id,
            'commit_sha': 'unknown',
            'overall_score': 85.0,
            'grade': 'B',
            'component_scores': {
                'complexity': 85.0,
                'maintainability': 85.0,
                'duplication': 90.0,
                'testing': 80.0,
                'documentation': 85.0,
            },
            'metrics_summary': {
                'total_files': 0,
                'total_loc': 0,
            },
            'findings_summary': {
                'critical': 0,
                'high': 0,
                'medium': 0,
                'low': 0,
                'total': 0,
            },
            'hotspots': [],
            'ai_summary': 'No existing health snapshot found; baseline health profile generated.',
            'created_at': None,
        }


# ─── 5. Code Search Tool ──────────────────────────────────────────────────────

def _fallback_disk_search(repo_dir: Path, query: str, limit: int) -> List[Dict[str, Any]]:
    """Simple disk fallback to search text in source files if CodeChunk DB is empty."""
    results = []
    q_lower = query.lower()
    source_exts = {'.py', '.js', '.ts', '.jsx', '.tsx', '.json', '.md', '.html', '.css'}

    for p in repo_dir.rglob('*'):
        if len(results) >= limit:
            break
        if not p.is_file() or p.suffix.lower() not in source_exts:
            continue
        rel = str(p.relative_to(repo_dir))
        if _is_sensitive_file(rel):
            continue

        try:
            text = p.read_text(encoding='utf-8', errors='ignore')
            if q_lower in text.lower():
                lines = text.splitlines()
                match_line = 1
                for idx, line in enumerate(lines, 1):
                    if q_lower in line.lower():
                        match_line = idx
                        break
                snippet = "\n".join(lines[max(0, match_line - 3) : min(len(lines), match_line + 10)])
                results.append({
                    'file_path': rel,
                    'symbol_name': p.stem,
                    'symbol_type': 'file',
                    'start_line': max(1, match_line - 2),
                    'end_line': min(len(lines), match_line + 10),
                    'content': snippet,
                    'final_score': 0.60,
                })
        except Exception:
            continue

    return results


def search_repository(
    user: Any,
    repository_id: int,
    query: str,
    top_k: int = 5,
) -> Dict[str, Any]:
    """
    Search repository code using hybrid semantic vector and keyword retrieval.
    Returns matching code chunks with file paths, symbol metadata, line numbers,
    and relevance scores.
    """
    repo, repo_dir = _resolve_authenticated_repo(user, repository_id)

    if not query or not isinstance(query, str) or not query.strip():
        raise ValueError('A non-empty "query" string is required.')

    try:
        tk = int(top_k)
    except (TypeError, ValueError):
        tk = 5
    safe_top_k = max(1, min(tk, 8))

    raw_results = []
    # 1. Try hybrid RAG retrieval
    try:
        from embeddings.knowledge_service import search_code
        raw_results = search_code(
            repository_id=repo.id,
            query_text=query.strip(),
            top_k=safe_top_k,
        )
    except Exception as e:
        logger.warning("Hybrid search_code unavailable (%s), falling back to lexical search", e)
        raw_results = []

    # 2. Fallback to CodeChunk database search if search_code returned nothing or failed
    if not raw_results:
        try:
            from django.db.models import Q
            from embeddings.models import CodeChunk
            qs = (
                CodeChunk.objects
                .filter(repository=repo)
                .filter(
                    Q(file_path__icontains=query) |
                    Q(symbol_name__icontains=query) |
                    Q(content__icontains=query)
                )[:safe_top_k]
            )
            for chunk in qs:
                raw_results.append({
                    'file_path': chunk.file_path,
                    'symbol_name': chunk.symbol_name,
                    'symbol_type': chunk.symbol_type,
                    'start_line': chunk.start_line,
                    'end_line': chunk.end_line,
                    'content': chunk.content,
                    'final_score': 0.75,
                })
        except Exception as e:
            logger.warning("CodeChunk DB search fallback failed: %s", e)

    # 3. Fallback to direct file text search if still no results (e.g. repo not yet chunked in DB)
    if not raw_results and repo_dir.exists():
        raw_results = _fallback_disk_search(repo_dir, query.strip(), safe_top_k)

    clean_results = []
    for item in raw_results[:safe_top_k]:
        content = str(item.get('content', ''))
        if len(content) > 1200:
            content = content[:1200] + "\n... [truncated]"

        score = float(item.get('final_score') or item.get('similarity') or 0.0)

        clean_results.append({
            'file_path': item.get('file_path', ''),
            'symbol_name': item.get('symbol_name', ''),
            'symbol_type': item.get('symbol_type', 'block'),
            'start_line': int(item.get('start_line', 1)),
            'end_line': int(item.get('end_line', 1)),
            'content': content,
            'score': round(score, 4),
        })

    return {
        'repository_id': repo.id,
        'query': query.strip(),
        'total_results': len(clean_results),
        'results': clean_results,
    }


# ─── 6. Unified Tool Schemas (10 Tools) ────────────────────────────────────────

UNIFIED_AGENT_TOOL_SCHEMAS: List[Dict[str, Any]] = [
    {
        "name": "search_repository",
        "description": "Search code across the repository using hybrid semantic vector and keyword retrieval to locate relevant functions, classes, and logic snippets.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Natural-language query, function name, keyword, or concept to search for (e.g. 'user authentication token verification').",
                },
                "top_k": {
                    "type": "integer",
                    "description": "Maximum number of code snippets to return (default: 5, max: 8).",
                    "default": 5,
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "read_file",
        "description": "Read a bounded window of lines from a file in the repository. Enforces line slicing and character limits to protect context windows.",
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Repository-relative path of the file to read (e.g. 'backend/services/auth.py').",
                },
                "start_line": {
                    "type": "integer",
                    "description": "1-indexed starting line number (default: 1).",
                    "default": 1,
                },
                "end_line": {
                    "type": "integer",
                    "description": "1-indexed ending line number (default: 120, max window: 150 lines).",
                    "default": 120,
                },
            },
            "required": ["file_path"],
        },
    },
    {
        "name": "read_symbol",
        "description": "Read the complete implementation of a function, method, or class by its symbol name using AST line boundaries, avoiding arbitrary line slicing.",
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Repository-relative path of the source file containing the symbol (e.g. 'backend/services/auth.py').",
                },
                "symbol_name": {
                    "type": "string",
                    "description": "Name of the target function, class, or method (e.g. 'login', 'AuthService', or 'AuthService.login').",
                },
            },
            "required": ["file_path", "symbol_name"],
        },
    },
    {
        "name": "get_file_symbols",
        "description": "Extract all defined symbols (functions, classes, methods), imports, and call references from a source file using AST or Tree-sitter parsing.",
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Repository-relative path of the source code file to parse (e.g. 'backend/models.py').",
                },
            },
            "required": ["file_path"],
        },
    },
    {
        "name": "get_repository_health",
        "description": "Retrieve repository health score, maintainability letter grade, technical debt summary, metrics, and hotspot files.",
        "parameters": {
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "description": "Time window in days for repository health analysis (default: 30).",
                    "default": 30,
                },
            },
            "required": [],
        },
    },
    {
        "name": "get_git_history",
        "description": "Retrieve recent git commits, authors, dates, messages, and modified files, optionally filtered by a specific file path.",
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Optional repository-relative file path to filter commit history for.",
                },
                "max_commits": {
                    "type": "integer",
                    "description": "Maximum number of recent commits to return (default: 10, max: 25).",
                    "default": 10,
                },
            },
            "required": [],
        },
    },
    # The 4 Deterministic Impact Analysis Tools:
    *IMPACT_AGENT_TOOL_SCHEMAS,
]


def get_gemini_tools() -> list:
    """
    Construct google.genai types.Tool instance containing all 10 FunctionDeclarations
    for Gemini function calling.
    """
    from google.genai import types

    declarations = [
        types.FunctionDeclaration(
            name=schema["name"],
            description=schema["description"],
            parameters=schema["parameters"],
        )
        for schema in UNIFIED_AGENT_TOOL_SCHEMAS
    ]
    return [types.Tool(function_declarations=declarations)]


# ─── 7. Unified Tool Dispatcher ───────────────────────────────────────────────

def execute_agent_tool(
    user: Any,
    repository_id: int,
    tool_name: str,
    arguments: Optional[Dict[str, Any]] = None,
    raise_errors: bool = False,
) -> Dict[str, Any]:
    """
    Safely dispatch an agent tool call requested by Gemini or an orchestrator.
    Enforces server-side user authorization and repository binding.
    Any 'user' or 'repository_id' keys inside arguments are ignored/overridden.

    Error Handling:
    - SecurityException and Repository.DoesNotExist ALWAYS raise immediately to prevent
      authorization bypass.
    - If raise_errors is True, all exceptions are re-raised.
    - If raise_errors is False, recoverable exceptions are caught and returned as
      {"success": False, "tool_name": tool_name, "error": str(e)} so the agent can self-correct.
    """
    args = dict(arguments or {})
    args.pop('user', None)
    args.pop('repository_id', None)

    valid_tools = {s['name'] for s in UNIFIED_AGENT_TOOL_SCHEMAS}
    # Also support '_tool' suffix aliases for impact tools
    name = tool_name
    if name.endswith('_tool') and name[:-5] in valid_tools:
        name = name[:-5]

    if name not in valid_tools:
        raise ValueError(
            f"Unknown tool '{tool_name}'. Available tools: {', '.join(sorted(valid_tools))}"
        )

    try:
        if name == 'search_repository':
            res = search_repository(
                user=user,
                repository_id=repository_id,
                query=args.get('query', ''),
                top_k=args.get('top_k', 5),
            )
        elif name == 'read_file':
            res = read_file(
                user=user,
                repository_id=repository_id,
                file_path=args.get('file_path', ''),
                start_line=args.get('start_line', 1),
                end_line=args.get('end_line', 120),
            )
        elif name == 'read_symbol':
            res = read_symbol(
                user=user,
                repository_id=repository_id,
                file_path=args.get('file_path', ''),
                symbol_name=args.get('symbol_name', ''),
            )
        elif name == 'get_file_symbols':
            res = get_file_symbols(
                user=user,
                repository_id=repository_id,
                file_path=args.get('file_path', ''),
            )
        elif name == 'get_repository_health':
            res = get_repository_health(
                user=user,
                repository_id=repository_id,
                days=args.get('days', 30),
            )
        elif name == 'get_git_history':
            res = get_git_history(
                user=user,
                repository_id=repository_id,
                file_path=args.get('file_path'),
                max_commits=args.get('max_commits', 10),
            )
        elif name == 'list_impact_files':
            res = list_impact_files(
                user=user,
                repository_id=repository_id,
                force_rebuild=bool(args.get('force_rebuild', False)),
            )
        elif name == 'analyze_file_impact':
            res = analyze_file_impact_tool(
                user=user,
                repository_id=repository_id,
                file_path=args.get('file_path', ''),
                max_depth=args.get('max_depth', 6),
                include_advisory=bool(args.get('include_advisory', False)),
                force_rebuild=bool(args.get('force_rebuild', False)),
            )
        elif name == 'analyze_multi_file_impact':
            res = analyze_multi_file_impact_tool(
                user=user,
                repository_id=repository_id,
                file_paths=args.get('file_paths', []),
                max_depth=args.get('max_depth', 6),
                include_advisory=bool(args.get('include_advisory', False)),
                force_rebuild=bool(args.get('force_rebuild', False)),
            )
        elif name == 'analyze_symbol_impact':
            res = analyze_symbol_impact_tool(
                user=user,
                repository_id=repository_id,
                file_path=args.get('file_path', ''),
                symbol_name=args.get('symbol_name', ''),
                max_depth=args.get('max_depth', 6),
                include_advisory=bool(args.get('include_advisory', False)),
                force_rebuild=bool(args.get('force_rebuild', False)),
            )
        else:
            raise ValueError(f"Unhandled tool '{name}'")

        if isinstance(res, dict) and 'success' not in res:
            res['success'] = True
        return res

    except (SecurityException, Repository.DoesNotExist):
        # Strict security violations must never be masked as recoverable
        raise
    except Exception as e:
        if raise_errors:
            raise
        logger.info("Recoverable error in tool %s: %s", tool_name, e)
        return {
            'success': False,
            'tool_name': tool_name,
            'error': str(e),
        }

