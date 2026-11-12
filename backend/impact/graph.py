"""
Dependency Graph Builder & Cache Manager for Impact Analysis.

Explicit Graph Direction:
- Forward Edge (A -> B): File A imports / depends on File B.
- Reverse Edge (B -> A): File A is a dependent of File B.
  (If File B changes, we traverse reverse edges to find A and its downstream dependents).

Cache Invalidation:
- Keys cache by Git HEAD commit revision (or content hash fingerprint if Git is unavailable).
- Automatically invalidates and rebuilds when repository is synced, re-analysed, or edited.
"""

import os
import json
import logging
import hashlib
from pathlib import Path
from dataclasses import dataclass, field, asdict
from typing import Dict, List, Set, Optional, Tuple, Any

import git

from .parser import parse_source_file, FileParseResult
from .resolver import resolve_python_import, resolve_js_ts_import

logger = logging.getLogger(__name__)

SUPPORTED_EXTENSIONS = {'.py', '.js', '.jsx', '.ts', '.tsx'}

SKIP_DIRS = {
    '.git', 'node_modules', '__pycache__', '.venv', 'venv', 'env',
    'dist', 'build', '.next', '.cache', 'vendor', '.mypy_cache',
    '.pytest_cache', 'coverage', 'site-packages', 'migrations',
}

CACHE_FILENAME = '.repomind_impact_cache.json'
CACHE_SCHEMA_VERSION = 2


@dataclass
class DependencyEdge:
    source_file: str            # File importing
    target_file: str            # File being imported
    relationship_type: str      # 'imports_module' | 'imports_symbol' | 'calls_function' | 'inherits_class'
    imported_symbols: List[str]
    line_number: int
    symbol_usage: Dict[str, List[str]] = field(default_factory=dict)  # target_symbol -> caller_scopes


@dataclass
class DependentEdge:
    dependent_file: str         # File that depends on this file
    relationship_type: str
    imported_symbols: List[str]
    line_number: int
    symbol_usage: Dict[str, List[str]] = field(default_factory=dict)  # target_symbol -> caller_scopes


@dataclass
class FileMeta:
    file_path: str
    language: str
    line_count: int
    defined_symbols: List[str]
    symbol_defs: List[dict] = field(default_factory=list)


class RepositoryDependencyGraph:
    def __init__(self, repo_id: int, repo_dir: Path, revision: str):
        self.repo_id = repo_id
        self.repo_dir = repo_dir
        self.revision = revision
        self.all_files: List[str] = []
        # forward_graph[A] = list of files that A depends on (A imports B)
        self.forward_graph: Dict[str, List[DependencyEdge]] = {}
        # reverse_graph[B] = list of files that depend on B (B is imported by A)
        self.reverse_graph: Dict[str, List[DependentEdge]] = {}
        self.file_metadata: Dict[str, FileMeta] = {}
        self.unresolved_imports: List[dict] = []
        self.syntax_errors: List[dict] = []

    def to_dict(self) -> dict:
        return {
            'schema_version': CACHE_SCHEMA_VERSION,
            'repo_id': self.repo_id,
            'revision': self.revision,
            'all_files': self.all_files,
            'forward_graph': {
                k: [asdict(e) for e in edges] for k, edges in self.forward_graph.items()
            },
            'reverse_graph': {
                k: [asdict(e) for e in edges] for k, edges in self.reverse_graph.items()
            },
            'file_metadata': {
                k: asdict(meta) for k, meta in self.file_metadata.items()
            },
            'unresolved_imports': self.unresolved_imports,
            'syntax_errors': self.syntax_errors,
        }

    @classmethod
    def from_dict(cls, data: dict, repo_dir: Path) -> 'RepositoryDependencyGraph':
        graph = cls(repo_id=data['repo_id'], repo_dir=repo_dir, revision=data['revision'])
        graph.all_files = data.get('all_files', [])
        graph.forward_graph = {
            k: [DependencyEdge(**e) for e in edges]
            for k, edges in data.get('forward_graph', {}).items()
        }
        graph.reverse_graph = {
            k: [DependentEdge(**e) for e in edges]
            for k, edges in data.get('reverse_graph', {}).items()
        }
        graph.file_metadata = {
            k: FileMeta(**m) for k, m in data.get('file_metadata', {}).items()
        }
        graph.unresolved_imports = data.get('unresolved_imports', [])
        graph.syntax_errors = data.get('syntax_errors', [])
        return graph


def _hash_file_content(hasher: Any, full_path: Path) -> None:
    """Read a file in chunks and update the provided hashlib hasher."""
    try:
        with open(full_path, 'rb') as f:
            while chunk := f.read(65536):
                hasher.update(chunk)
    except (OSError, IOError):
        pass


def get_repository_revision(
    repo_dir: Path,
    scanned_files: Optional[List[Tuple[str, Path]]] = None,
) -> str:
    """
    Get a robust, content-based revision fingerprint for a repository.

    Detects:
    - Committed changes (Git HEAD commit hexsha)
    - Staged changes, unstaged edits, and repeated edits to dirty files
    - Added or deleted source files
    - Modifications to files that are already marked dirty

    Always excludes cache files (.repomind_impact_cache.json) and non-source files.
    Returns a 40-character hex string.
    """
    repo_dir = Path(repo_dir).resolve()
    hasher = hashlib.sha256()

    # 1. Incorporate Git HEAD commit if available
    try:
        git_repo = git.Repo(repo_dir)
        try:
            head_sha = git_repo.head.commit.hexsha
            hasher.update(f"git_head:{head_sha}\n".encode('utf-8'))
        except Exception:
            # Empty repo with no commits yet
            pass
    except Exception:
        # Not a git repo or git unavailable
        pass

    # 2. Content-based fingerprint of all supported source code files
    if scanned_files is None:
        scanned_files = _scan_repository_files(repo_dir)

    for rel_path, full_path in scanned_files:
        hasher.update(f"file:{rel_path}\n".encode('utf-8'))
        _hash_file_content(hasher, full_path)

    return hasher.hexdigest()[:40]


def _scan_repository_files(repo_dir: Path) -> List[Tuple[str, Path]]:
    """Scan repo directory for all supported source code files."""
    repo_dir = Path(repo_dir).resolve()
    files_to_process = []
    for root, dirs, files in os.walk(repo_dir):
        # Exclude skip directories in place
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for f in files:
            if f == CACHE_FILENAME:
                continue
            ext = Path(f).suffix.lower()
            if ext in SUPPORTED_EXTENSIONS:
                full_path = (Path(root) / f).resolve()
                try:
                    rel_path = str(full_path.relative_to(repo_dir))
                    files_to_process.append((rel_path, full_path))
                except Exception:
                    continue
    return sorted(files_to_process, key=lambda x: x[0])


def compute_symbol_usage(
    raw_imp,
    source_parse: FileParseResult,
    target_defs: Set[str],
) -> Dict[str, List[str]]:
    """
    Compute which calling scopes in source_parse invoke or reference target symbols.
    Handles direct imports, import aliases, wildcard imports, and module-prefixed calls.
    """
    symbol_usage: Dict[str, List[str]] = {}
    symbol_to_local_names: Dict[str, Set[str]] = {}

    if '*' in raw_imp.imported_names:
        for sym in target_defs:
            symbol_to_local_names[sym] = {sym}
    else:
        for sym in raw_imp.imported_names:
            symbol_to_local_names.setdefault(sym, set()).add(sym)

    # Map aliases back to original symbols
    for alias, orig_sym in getattr(raw_imp, 'aliases', {}).items():
        if orig_sym in symbol_to_local_names:
            symbol_to_local_names[orig_sym].add(alias)
        else:
            symbol_to_local_names[orig_sym] = {orig_sym, alias}

    # Module prefix calls (e.g. `auth.verify_token` or `a.verify_token`)
    module_prefixes = set()
    if raw_imp.source_module:
        module_prefixes.add(raw_imp.source_module.split('.')[-1])
    for alias, orig in getattr(raw_imp, 'aliases', {}).items():
        module_prefixes.add(alias)

    for target_sym in target_defs:
        if target_sym not in symbol_to_local_names:
            symbol_to_local_names[target_sym] = set()
        for prefix in module_prefixes:
            symbol_to_local_names[target_sym].add(f"{prefix}.{target_sym}")

    for target_sym, local_names in symbol_to_local_names.items():
        if target_sym not in target_defs and target_sym not in raw_imp.imported_names:
            continue

        calling_scopes: List[str] = []
        for scope_name, called_set in source_parse.calls_by_scope.items():
            if local_names & called_set:
                calling_scopes.append(scope_name)

        if calling_scopes or target_sym in raw_imp.imported_names:
            symbol_usage[target_sym] = sorted(list(dict.fromkeys(calling_scopes)))

    return symbol_usage


def build_dependency_graph(repo_id: int, repo_dir: Path, force_rebuild: bool = False) -> RepositoryDependencyGraph:
    """
    Build or load from cache the dependency graph for a repository.
    Validates cache against schema version and current repository content fingerprint.
    """
    repo_dir = Path(repo_dir).resolve()
    scanned_files = _scan_repository_files(repo_dir)
    current_revision = get_repository_revision(repo_dir, scanned_files=scanned_files)
    cache_path = repo_dir / CACHE_FILENAME

    # Check cache validity
    if not force_rebuild and cache_path.exists():
        try:
            with open(cache_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if (
                data.get('schema_version') == CACHE_SCHEMA_VERSION
                and data.get('revision') == current_revision
                and data.get('repo_id') == repo_id
            ):
                logger.debug("Loaded dependency graph from cache for repo %s (rev %s)", repo_id, current_revision)
                return RepositoryDependencyGraph.from_dict(data, repo_dir)
            else:
                logger.info(
                    "Cache invalid: schema mismatch or rev mismatch (schema=%s, rev=%s, cur_rev=%s)",
                    data.get('schema_version'), data.get('revision'), current_revision
                )
        except Exception as e:
            logger.warning("Failed reading impact graph cache: %s", e)

    # Rebuild graph
    graph = RepositoryDependencyGraph(repo_id=repo_id, repo_dir=repo_dir, revision=current_revision)
    all_rel_paths = {rel for rel, _ in scanned_files}
    graph.all_files = sorted(list(all_rel_paths))

    parsed_map: Dict[str, FileParseResult] = {}

    # Step 1: Parse all files
    for rel_path, full_path in scanned_files:
        parse_res = parse_source_file(rel_path, full_path)
        if parse_res is None:
            continue

        if not parse_res.syntax_valid:
            graph.syntax_errors.append({
                'file_path': rel_path,
                'error': parse_res.error_message,
            })

        parsed_map[rel_path] = parse_res

        # Store metadata
        try:
            with open(full_path, 'r', encoding='utf-8', errors='replace') as sf:
                line_count = sum(1 for _ in sf)
        except Exception:
            line_count = 0

        graph.file_metadata[rel_path] = FileMeta(
            file_path=rel_path,
            language=parse_res.language,
            line_count=line_count,
            defined_symbols=parse_res.defined_symbols,
            symbol_defs=[asdict(s) for s in parse_res.symbol_defs],
        )

        graph.forward_graph[rel_path] = []
        graph.reverse_graph[rel_path] = []

    # Step 2: Resolve imports and wire forward & reverse edges with symbol usage
    for source_rel, parse_res in parsed_map.items():
        for raw_imp in parse_res.raw_imports:
            target_rel = None

            if parse_res.language == 'python':
                target_rel = resolve_python_import(
                    module_name=raw_imp.source_module,
                    importing_file_rel=source_rel,
                    base_dir=repo_dir,
                    level=raw_imp.level,
                    all_repo_files=all_rel_paths,
                )
            elif parse_res.language in ('javascript', 'typescript'):
                target_rel = resolve_js_ts_import(
                    import_path=raw_imp.source_module,
                    importing_file_rel=source_rel,
                    base_dir=repo_dir,
                    all_repo_files=all_rel_paths,
                )

            if target_rel and target_rel in all_rel_paths:
                # Do not self-loop on file-level import
                if target_rel == source_rel:
                    continue

                target_parse = parsed_map.get(target_rel)
                target_defs = set(target_parse.defined_symbols) if target_parse else set()
                symbol_usage = compute_symbol_usage(raw_imp, parse_res, target_defs)

                has_active_calls = any(len(scopes) > 0 for scopes in symbol_usage.values())
                if has_active_calls:
                    rel_type = 'calls_function'
                elif raw_imp.imported_names and raw_imp.imported_names != ['*']:
                    rel_type = 'imports_symbol'
                else:
                    rel_type = 'imports_module'

                fwd_edge = DependencyEdge(
                    source_file=source_rel,
                    target_file=target_rel,
                    relationship_type=rel_type,
                    imported_symbols=raw_imp.imported_names,
                    line_number=raw_imp.line_number,
                    symbol_usage=symbol_usage,
                )
                graph.forward_graph.setdefault(source_rel, []).append(fwd_edge)

                rev_edge = DependentEdge(
                    dependent_file=source_rel,
                    relationship_type=rel_type,
                    imported_symbols=raw_imp.imported_names,
                    line_number=raw_imp.line_number,
                    symbol_usage=symbol_usage,
                )
                graph.reverse_graph.setdefault(target_rel, []).append(rev_edge)

            else:
                # External package or unresolved import
                graph.unresolved_imports.append({
                    'file': source_rel,
                    'module': raw_imp.source_module,
                    'line': raw_imp.line_number,
                })

    # Save to cache
    try:
        with open(cache_path, 'w', encoding='utf-8') as f:
            json.dump(graph.to_dict(), f, indent=2)
        logger.debug("Saved dependency graph cache to %s", cache_path)
    except Exception as e:
        logger.warning("Could not write impact graph cache: %s", e)

    return graph
