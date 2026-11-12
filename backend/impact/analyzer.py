"""
Impact Analyzer and Risk Calculation Engine.

Traverses the reverse dependency graph to identify:
1. Direct dependents (depth 1)
2. Transitive dependents (depth > 1) with complete dependency chains
3. Circular dependencies along the path

Calculates an explainable, deterministic risk score (0-100) and risk level (LOW, MEDIUM, HIGH)
based on transparent graph metrics:
- Direct and transitive dependent counts
- Blast radius ratio (affected files / total repository files)
- Maximum dependency depth
- In-degree centrality (fan-in)
- Circular coupling
"""

from collections import deque
from typing import Dict, List, Set, Any, Tuple
from .graph import RepositoryDependencyGraph, DependentEdge, FileMeta


def analyze_file_impact(graph: RepositoryDependencyGraph, target_file: str, max_depth: int = 6) -> dict:
    """
    Perform impact analysis on target_file by traversing the reverse graph.
    Returns complete impact report including direct and transitive dependents,
    dependency paths, tree structure, explainable risk score, and limitations.
    """
    total_repo_files = len(graph.all_files) or 1
    target_meta = graph.file_metadata.get(target_file)

    # 1. Reverse graph traversal (BFS)
    # Queue items: (current_file, depth, path_so_far)
    queue = deque([(target_file, 0, [target_file])])
    visited: Dict[str, int] = {target_file: 0}

    direct_dependents: List[dict] = []
    transitive_dependents: List[dict] = []
    dependency_paths: List[List[str]] = []
    cycles_detected: List[List[str]] = []
    affected_files_set: Set[str] = set()

    # Direct edges for immediate dependents
    direct_edges_map: Dict[str, List[DependentEdge]] = {}
    for edge in graph.reverse_graph.get(target_file, []):
        direct_edges_map.setdefault(edge.dependent_file, []).append(edge)

    while queue:
        curr_file, depth, path = queue.popleft()

        if depth >= max_depth:
            continue

        reverse_edges = graph.reverse_graph.get(curr_file, [])
        for edge in reverse_edges:
            next_file = edge.dependent_file

            # Cycle detection: next_file already in current path
            if next_file in path:
                cycle = path[path.index(next_file):] + [next_file]
                if cycle not in cycles_detected:
                    cycles_detected.append(cycle)
                continue

            new_depth = depth + 1
            new_path = path + [next_file]

            if next_file not in visited or new_depth < visited[next_file]:
                visited[next_file] = new_depth
                affected_files_set.add(next_file)
                dependency_paths.append(new_path)

                if new_depth == 1:
                    direct_dependents.append({
                        'file_path': next_file,
                        'relationship_type': edge.relationship_type,
                        'imported_symbols': edge.imported_symbols,
                        'line_number': edge.line_number,
                    })
                else:
                    transitive_dependents.append({
                        'file_path': next_file,
                        'depth': new_depth,
                        'via': path[-1],
                        'dependency_path': new_path,
                    })

                queue.append((next_file, new_depth, new_path))

    # 2. Build structured dependency tree for UI
    def build_tree(node_file: str, current_depth: int, current_chain: Set[str]) -> dict:
        node_tree = {
            'file_path': node_file,
            'depth': current_depth,
            'children': [],
        }
        if current_depth >= max_depth or node_file in current_chain:
            return node_tree

        new_chain = current_chain | {node_file}
        for edge in graph.reverse_graph.get(node_file, []):
            dep = edge.dependent_file
            if dep not in current_chain:
                child_tree = build_tree(dep, current_depth + 1, new_chain)
                child_tree['relationship_type'] = edge.relationship_type
                child_tree['imported_symbols'] = edge.imported_symbols
                child_tree['line_number'] = edge.line_number
                node_tree['children'].append(child_tree)

        return node_tree

    dependency_tree = build_tree(target_file, 0, set())

    # 3. Calculate Explainable Risk Assessment
    direct_count = len(direct_dependents)
    transitive_count = len(transitive_dependents)
    total_affected = len(affected_files_set)
    max_observed_depth = max([visited[f] for f in affected_files_set], default=0)
    blast_radius_ratio = total_affected / total_repo_files

    score = 0
    reasons: List[str] = []
    factors: Dict[str, Any] = {
        'direct_dependent_count': direct_count,
        'transitive_dependent_count': transitive_count,
        'total_affected_files': total_affected,
        'max_dependency_depth': max_observed_depth,
        'blast_radius_ratio': round(blast_radius_ratio, 3),
        'in_degree_centrality': direct_count,
        'cycles_detected_count': len(cycles_detected),
    }

    # Factor A: Direct dependents
    direct_pts = min(direct_count * 10, 30)
    score += direct_pts
    if direct_count > 0:
        reasons.append(f"Directly imported by {direct_count} file{'s' if direct_count != 1 else ''} (+{direct_pts} pts)")
    else:
        reasons.append("No files directly import this file (leaf module)")

    # Factor B: Transitive dependents
    transitive_pts = min(transitive_count * 5, 25)
    score += transitive_pts
    if transitive_count > 0:
        reasons.append(f"Transitively reaches {transitive_count} downstream module{'s' if transitive_count != 1 else ''} (+{transitive_pts} pts)")

    # Factor C: Dependency depth
    if max_observed_depth >= 3:
        score += 20
        reasons.append(f"Deep dependency chain of {max_observed_depth} hops increases cascading failure risk (+20 pts)")
    elif max_observed_depth == 2:
        score += 10
        reasons.append("Two-tier dependency chain (+10 pts)")

    # Factor D: Centrality / Blast radius ratio
    if blast_radius_ratio >= 0.25:
        score += 20
        reasons.append(f"High repository centrality: affects {round(blast_radius_ratio * 100)}% of the entire codebase (+20 pts)")
    elif blast_radius_ratio >= 0.10:
        score += 10
        reasons.append(f"Moderate repository impact: affects {round(blast_radius_ratio * 100)}% of codebase (+10 pts)")

    # Factor E: High in-degree centrality
    if direct_count >= 5:
        score += 15
        reasons.append(f"Hub module with high in-degree fan-in ({direct_count} incoming imports) (+15 pts)")

    # Factor F: Circular dependencies
    if cycles_detected:
        score += 10
        reasons.append(f"Part of {len(cycles_detected)} circular dependency loop{'s' if len(cycles_detected) != 1 else ''} (+10 pts)")

    score = max(5, min(100, score))

    if score >= 70:
        risk_level = 'HIGH'
    elif score >= 40:
        risk_level = 'MEDIUM'
    else:
        risk_level = 'LOW'

    # 4. Limitations & Edge Cases
    limitations: List[str] = [
        "Analysis is static: dynamic reflection (e.g. getattr, importlib) is not executed.",
        "External library imports (e.g. standard library, 3rd party packages) are excluded from the repository impact graph.",
    ]
    if graph.syntax_errors:
        limitations.append(f"{len(graph.syntax_errors)} file(s) with syntax errors could not be parsed.")

    return {
        'target_file': target_file,
        'repository_id': graph.repo_id,
        'revision': graph.revision,
        'target_metadata': {
            'language': target_meta.language if target_meta else 'unknown',
            'line_count': target_meta.line_count if target_meta else 0,
            'defined_symbols': target_meta.defined_symbols if target_meta else [],
        },
        'summary': {
            'total_affected_files': total_affected,
            'direct_dependent_count': direct_count,
            'transitive_dependent_count': transitive_count,
            'max_depth': max_observed_depth,
            'total_repository_files': total_repo_files,
        },
        'risk_assessment': {
            'level': risk_level,
            'score': score,
            'reasons': reasons,
            'factors': factors,
            'is_estimate': True,
            'disclaimer': "Risk scores are explainable heuristic estimates based on static graph metrics, not guaranteed runtime failure predictions.",
        },
        'direct_dependents': sorted(direct_dependents, key=lambda x: x['file_path']),
        'transitive_dependents': sorted(transitive_dependents, key=lambda x: (x['depth'], x['file_path'])),
        'dependency_paths': dependency_paths,
        'cycles_detected': cycles_detected,
        'dependency_tree': dependency_tree,
        'limitations': limitations,
    }


def analyze_multi_file_impact(
    graph: RepositoryDependencyGraph,
    target_files: List[str],
    max_depth: int = 6,
) -> dict:
    """
    Perform multi-file impact analysis across a set of target files by executing
    a Multi-Source BFS traversal over the reverse dependency graph.

    Features:
    - Multi-Source BFS: Roots initialized with all files in target_files.
    - Deduplication: Downstream files reached from multiple roots appear once,
      capturing the minimum observed depth.
    - Convergence Detection: Tracks `affected_by` for each node; downstream files
      reached by multiple distinct target files are flagged as convergence hubs.
    - Composite Risk Assessment: Factors in convergence hub count (integration risk),
      aggregate blast radius ratio, maximum depth, and cycle coupling.
    """
    total_repo_files = len(graph.all_files) or 1
    # Deduplicate while preserving order
    target_files = list(dict.fromkeys(target_files))
    target_set = set(target_files)

    # Multi-Source BFS queue: (current_file, depth, path_so_far, root_target)
    queue = deque([(t, 0, [t], t) for t in target_files])
    visited_min_depth: Dict[str, int] = {t: 0 for t in target_files}
    seen_root_visits: Set[Tuple[str, str]] = {(t, t) for t in target_files}

    affected_by: Dict[str, Set[str]] = {}
    direct_edges_map: Dict[str, List[Tuple[str, DependentEdge]]] = {}
    dependency_paths: List[List[str]] = []
    cycles_detected: List[List[str]] = []

    while queue:
        curr_file, depth, path, root_target = queue.popleft()

        if depth >= max_depth:
            continue

        reverse_edges = graph.reverse_graph.get(curr_file, [])
        for edge in reverse_edges:
            next_file = edge.dependent_file

            # Cycle detection: next_file already in current path
            if next_file in path:
                cycle = path[path.index(next_file):] + [next_file]
                if cycle not in cycles_detected:
                    cycles_detected.append(cycle)
                continue

            new_depth = depth + 1
            new_path = path + [next_file]
            dependency_paths.append(new_path)

            if next_file not in target_set:
                affected_by.setdefault(next_file, set()).add(root_target)
                if depth == 0:
                    direct_edges_map.setdefault(next_file, []).append((curr_file, edge))

            if next_file not in visited_min_depth or new_depth < visited_min_depth[next_file]:
                visited_min_depth[next_file] = new_depth

            if (next_file, root_target) not in seen_root_visits:
                seen_root_visits.add((next_file, root_target))
                queue.append((next_file, new_depth, new_path, root_target))

    affected_files_set = set(affected_by.keys())

    # Build direct and transitive dependent lists (strictly deduplicated)
    direct_dependents: List[dict] = []
    transitive_dependents: List[dict] = []

    for f in sorted(affected_files_set):
        min_depth = visited_min_depth[f]
        roots_reaching_f = sorted(list(affected_by[f]))
        is_conv = len(roots_reaching_f) > 1

        if min_depth == 1:
            edges_for_f = direct_edges_map.get(f, [])
            all_imported_symbols: List[str] = []
            rel_type = 'imports_module'
            line_no = 1
            if edges_for_f:
                for _, edge in edges_for_f:
                    all_imported_symbols.extend(edge.imported_symbols)
                rel_type = edges_for_f[0][1].relationship_type
                line_no = edges_for_f[0][1].line_number

            direct_dependents.append({
                'file_path': f,
                'relationship_type': rel_type,
                'imported_symbols': sorted(list(set(all_imported_symbols))),
                'line_number': line_no,
                'impacted_by': roots_reaching_f,
                'is_convergence_hub': is_conv,
            })
        else:
            # Transitive dependent
            # Find the primary via and path corresponding to the minimum depth
            matching_paths = [p for p in dependency_paths if p[-1] == f and len(p) == min_depth + 1]
            chosen_path = matching_paths[0] if matching_paths else [p for p in dependency_paths if p[-1] == f][0]
            via_file = chosen_path[-2] if len(chosen_path) >= 2 else ''

            transitive_dependents.append({
                'file_path': f,
                'depth': min_depth,
                'via': via_file,
                'dependency_path': chosen_path,
                'impacted_by': roots_reaching_f,
                'is_convergence_hub': is_conv,
            })

    # Convergence hubs (files reached by 2 or more distinct target files)
    convergence_hubs = [
        {
            'file_path': f,
            'depth': visited_min_depth[f],
            'impacted_by': sorted(list(affected_by[f])),
            'impacted_by_count': len(affected_by[f]),
        }
        for f in sorted(affected_files_set)
        if len(affected_by.get(f, set())) > 1
    ]

    # Target metadata
    targets_metadata: Dict[str, dict] = {}
    languages: List[str] = []
    total_lines = 0
    all_defined_symbols: List[str] = []
    for tf in target_files:
        meta = graph.file_metadata.get(tf)
        if meta:
            targets_metadata[tf] = {
                'language': meta.language,
                'line_count': meta.line_count,
                'defined_symbols': meta.defined_symbols,
            }
            languages.append(meta.language)
            total_lines += meta.line_count
            all_defined_symbols.extend(meta.defined_symbols)
        else:
            targets_metadata[tf] = {
                'language': 'unknown',
                'line_count': 0,
                'defined_symbols': [],
            }

    # Composite Risk Assessment
    direct_count = len(direct_dependents)
    transitive_count = len(transitive_dependents)
    total_affected = len(affected_files_set)
    conv_count = len(convergence_hubs)
    max_observed_depth = max([visited_min_depth[f] for f in affected_files_set], default=0)
    blast_radius_ratio = total_affected / total_repo_files

    score = 0
    reasons: List[str] = []
    factors: Dict[str, Any] = {
        'target_file_count': len(target_files),
        'direct_dependent_count': direct_count,
        'transitive_dependent_count': transitive_count,
        'convergence_hub_count': conv_count,
        'total_affected_files': total_affected,
        'max_dependency_depth': max_observed_depth,
        'blast_radius_ratio': round(blast_radius_ratio, 3),
        'cycles_detected_count': len(cycles_detected),
    }

    # Factor A: Direct dependents
    direct_pts = min(direct_count * 10, 30)
    score += direct_pts
    if direct_count > 0:
        reasons.append(f"Directly imported by {direct_count} file{'s' if direct_count != 1 else ''} (+{direct_pts} pts)")
    else:
        reasons.append("No files directly import the target file set")

    # Factor B: Transitive dependents
    transitive_pts = min(transitive_count * 5, 25)
    score += transitive_pts
    if transitive_count > 0:
        reasons.append(f"Transitively reaches {transitive_count} downstream module{'s' if transitive_count != 1 else ''} (+{transitive_pts} pts)")

    # Factor C: Convergence Hubs (Multiple roots converge on shared downstream files)
    if conv_count > 0:
        conv_pts = min(conv_count * 10, 25)
        score += conv_pts
        reasons.append(f"{conv_count} convergence hub{'s' if conv_count != 1 else ''} shared by multiple modified files (+{conv_pts} pts)")

    # Factor D: Dependency depth
    if max_observed_depth >= 3:
        score += 20
        reasons.append(f"Deep dependency chain of {max_observed_depth} hops increases cascading failure risk (+20 pts)")
    elif max_observed_depth == 2:
        score += 10
        reasons.append("Two-tier dependency chain (+10 pts)")

    # Factor E: Centrality / Blast radius ratio
    if blast_radius_ratio >= 0.25:
        score += 20
        reasons.append(f"High repository centrality: affects {round(blast_radius_ratio * 100)}% of the entire codebase (+20 pts)")
    elif blast_radius_ratio >= 0.10:
        score += 10
        reasons.append(f"Moderate repository impact: affects {round(blast_radius_ratio * 100)}% of codebase (+10 pts)")

    # Factor F: Multi-file changeset scale
    if len(target_files) >= 3:
        score += 10
        reasons.append(f"Multi-file change set ({len(target_files)} target files) spans broader surface (+10 pts)")

    # Factor G: Circular dependencies
    if cycles_detected:
        score += 10
        reasons.append(f"Part of {len(cycles_detected)} circular dependency loop{'s' if len(cycles_detected) != 1 else ''} (+10 pts)")

    score = max(5, min(100, score))

    if score >= 70:
        risk_level = 'HIGH'
    elif score >= 40:
        risk_level = 'MEDIUM'
    else:
        risk_level = 'LOW'

    # Limitations
    limitations: List[str] = [
        "Analysis is static: dynamic reflection (e.g. getattr, importlib) is not executed.",
        "External library imports (e.g. standard library, 3rd party packages) are excluded from the repository impact graph.",
    ]
    if graph.syntax_errors:
        limitations.append(f"{len(graph.syntax_errors)} file(s) with syntax errors could not be parsed.")

    # Unique primary language
    unique_languages = sorted(list(set(languages)))
    primary_language = unique_languages[0] if len(unique_languages) == 1 else ('multi' if unique_languages else 'unknown')

    return {
        'target_files': target_files,
        'target_file': ", ".join(target_files),
        'repository_id': graph.repo_id,
        'revision': graph.revision,
        'target_metadata': {
            'language': primary_language,
            'line_count': total_lines,
            'defined_symbols': all_defined_symbols,
        },
        'targets_metadata': targets_metadata,
        'summary': {
            'target_file_count': len(target_files),
            'total_affected_files': total_affected,
            'direct_dependent_count': direct_count,
            'transitive_dependent_count': transitive_count,
            'convergence_hub_count': conv_count,
            'max_depth': max_observed_depth,
            'total_repository_files': total_repo_files,
        },
        'risk_assessment': {
            'level': risk_level,
            'score': score,
            'reasons': reasons,
            'factors': factors,
            'is_estimate': True,
            'disclaimer': "Risk scores are explainable heuristic estimates based on static graph metrics across all target files.",
        },
        'direct_dependents': sorted(direct_dependents, key=lambda x: x['file_path']),
        'transitive_dependents': sorted(transitive_dependents, key=lambda x: (x['depth'], x['file_path'])),
        'convergence_hubs': sorted(convergence_hubs, key=lambda x: (-x['impacted_by_count'], x['file_path'])),
        'dependency_paths': dependency_paths,
        'cycles_detected': cycles_detected,
        'limitations': limitations,
    }


def analyze_symbol_impact(
    graph: RepositoryDependencyGraph,
    target_file: str,
    target_symbol: str,
    max_depth: int = 6,
) -> dict:
    """
    Perform fine-grained, symbol-level impact analysis starting from target_symbol in target_file.
    Traces active caller functions/methods across direct and transitive reverse dependencies.
    Distinguishes active call sites from passive (unused) imports.
    """
    if target_file not in graph.all_files and target_file not in graph.file_metadata:
        raise ValueError(f"File '{target_file}' not found in repository dependency graph.")

    target_meta = graph.file_metadata.get(target_file)
    symbol_info = {
        'name': target_symbol,
        'is_defined': False,
        'symbol_type': 'unknown',
        'start_line': None,
        'end_line': None,
        'enclosing_class': None,
    }

    if target_meta:
        for sdef in getattr(target_meta, 'symbol_defs', []):
            sname = sdef.get('name', '')
            if sname == target_symbol or sname.endswith(f".{target_symbol}"):
                symbol_info['is_defined'] = True
                symbol_info['symbol_type'] = sdef.get('symbol_type', 'function')
                symbol_info['start_line'] = sdef.get('start_line')
                symbol_info['end_line'] = sdef.get('end_line')
                symbol_info['enclosing_class'] = sdef.get('enclosing_class')
                break

        if not symbol_info['is_defined'] and target_symbol in target_meta.defined_symbols:
            symbol_info['is_defined'] = True
            symbol_info['symbol_type'] = 'symbol'

    # Reverse BFS queue: (curr_file, curr_sym, depth, chain)
    queue = deque([(target_file, target_symbol, 0, [f"{target_file}::{target_symbol}"])])
    visited_nodes: Set[Tuple[str, str]] = {(target_file, target_symbol)}

    direct_callers: List[dict] = []
    transitive_callers: List[dict] = []
    active_callers: List[dict] = []
    passive_imports: List[dict] = []
    call_chains: List[str] = []
    cycles_detected: List[List[str]] = []
    affected_files: Set[str] = set()

    while queue:
        curr_file, curr_sym, depth, chain = queue.popleft()

        if depth >= max_depth:
            continue

        rev_edges = graph.reverse_graph.get(curr_file, [])
        for edge in rev_edges:
            dep_file = edge.dependent_file

            # Collect matching callers from symbol_usage
            matching_callers: List[str] = []
            sym_candidates = [curr_sym]
            if '.' in curr_sym:
                sym_candidates.append(curr_sym.split('.')[-1])

            for cand in sym_candidates:
                if cand in edge.symbol_usage:
                    matching_callers.extend(edge.symbol_usage[cand])

            matching_callers = list(dict.fromkeys(matching_callers))

            if depth == 0:
                if matching_callers:
                    for caller in matching_callers:
                        call_node = f"{dep_file}::{caller}"
                        if call_node in chain:
                            cycle = chain[chain.index(call_node):] + [call_node]
                            if cycle not in cycles_detected:
                                cycles_detected.append(cycle)
                            continue

                        new_chain = chain + [call_node]
                        dep_meta = graph.file_metadata.get(dep_file)
                        caller_def = None
                        if dep_meta:
                            for s in getattr(dep_meta, 'symbol_defs', []):
                                if s.get('name') == caller or s.get('name', '').endswith(f".{caller}"):
                                    caller_def = s
                                    break

                        caller_type = caller_def.get('symbol_type', 'function') if caller_def else ('module' if caller == '<module>' else 'function')
                        line_no = caller_def.get('start_line', edge.line_number) if caller_def else edge.line_number

                        caller_info = {
                            'file_path': dep_file,
                            'caller_symbol': caller,
                            'symbol_type': caller_type,
                            'line_number': line_no,
                            'depth': 1,
                            'via': curr_sym,
                            'call_chain': new_chain,
                        }
                        direct_callers.append(caller_info)
                        active_callers.append(caller_info)
                        call_chains.append(" -> ".join(new_chain))
                        affected_files.add(dep_file)

                        if caller != '<module>':
                            if (dep_file, caller) not in visited_nodes:
                                visited_nodes.add((dep_file, caller))
                                queue.append((dep_file, caller, depth + 1, new_chain))
                            base_c = caller.split('.')[-1] if '.' in caller else caller
                            if base_c != caller and (dep_file, base_c) not in visited_nodes:
                                visited_nodes.add((dep_file, base_c))
                                queue.append((dep_file, base_c, depth + 1, new_chain))

                else:
                    # No active callers in dep_file at depth 0
                    is_imported = (
                        target_symbol in edge.imported_symbols
                        or '*' in edge.imported_symbols
                        or 'default' in edge.imported_symbols
                        or edge.relationship_type in ('imports_module', 'imports_symbol')
                    )
                    if is_imported and not any(p['file_path'] == dep_file for p in passive_imports):
                        passive_imports.append({
                            'file_path': dep_file,
                            'imported_symbols': edge.imported_symbols,
                            'line_number': edge.line_number,
                            'reason': f"Imports '{target_symbol}' or '{curr_file}' without calling or referencing it in any analyzed scope",
                        })

            else:
                # depth > 0 (transitive call propagation)
                if matching_callers:
                    for caller in matching_callers:
                        call_node = f"{dep_file}::{caller}"
                        if call_node in chain:
                            cycle = chain[chain.index(call_node):] + [call_node]
                            if cycle not in cycles_detected:
                                cycles_detected.append(cycle)
                            continue

                        new_chain = chain + [call_node]
                        dep_meta = graph.file_metadata.get(dep_file)
                        caller_def = None
                        if dep_meta:
                            for s in getattr(dep_meta, 'symbol_defs', []):
                                if s.get('name') == caller or s.get('name', '').endswith(f".{caller}"):
                                    caller_def = s
                                    break

                        caller_type = caller_def.get('symbol_type', 'function') if caller_def else ('module' if caller == '<module>' else 'function')
                        line_no = caller_def.get('start_line', edge.line_number) if caller_def else edge.line_number

                        caller_info = {
                            'file_path': dep_file,
                            'caller_symbol': caller,
                            'symbol_type': caller_type,
                            'line_number': line_no,
                            'depth': depth + 1,
                            'via': curr_sym,
                            'call_chain': new_chain,
                        }
                        transitive_callers.append(caller_info)
                        active_callers.append(caller_info)
                        call_chains.append(" -> ".join(new_chain))
                        affected_files.add(dep_file)

                        if caller != '<module>':
                            if (dep_file, caller) not in visited_nodes:
                                visited_nodes.add((dep_file, caller))
                                queue.append((dep_file, caller, depth + 1, new_chain))
                            base_c = caller.split('.')[-1] if '.' in caller else caller
                            if base_c != caller and (dep_file, base_c) not in visited_nodes:
                                visited_nodes.add((dep_file, base_c))
                                queue.append((dep_file, base_c, depth + 1, new_chain))

    direct_count = len(direct_callers)
    transitive_count = len(transitive_callers)
    total_callers = len(active_callers)
    affected_file_count = len(affected_files)
    max_call_depth = max([c['depth'] for c in active_callers], default=0)

    score = 0
    reasons: List[str] = []
    factors: Dict[str, Any] = {
        'direct_caller_count': direct_count,
        'transitive_caller_count': transitive_count,
        'total_active_callers': total_callers,
        'affected_files_count': affected_file_count,
        'max_call_depth': max_call_depth,
        'passive_import_count': len(passive_imports),
        'cycles_detected_count': len(cycles_detected),
    }

    # Factor A: Direct callers (0-35 pts)
    direct_pts = min(direct_count * 10, 35)
    score += direct_pts
    if direct_count > 0:
        reasons.append(f"Actively called by {direct_count} direct call site{'s' if direct_count != 1 else ''} (+{direct_pts} pts)")
    else:
        reasons.append("No active direct callers detected (leaf or unused symbol)")

    # Factor B: Transitive callers (0-30 pts)
    transitive_pts = min(transitive_count * 5, 30)
    score += transitive_pts
    if transitive_count > 0:
        reasons.append(f"Reaches {transitive_count} downstream caller{'s' if transitive_count != 1 else ''} transitively (+{transitive_pts} pts)")

    # Factor C: Call depth (0-20 pts)
    if max_call_depth >= 3:
        score += 20
        reasons.append(f"Deep call chain of {max_call_depth} tiers increases cascading regression risk (+20 pts)")
    elif max_call_depth == 2:
        score += 10
        reasons.append("Two-tier call chain (+10 pts)")

    # Factor D: Breadth of affected files (0-15 pts)
    if affected_file_count >= 3:
        score += 15
        reasons.append(f"Spans {affected_file_count} distinct dependent files (+15 pts)")
    elif affected_file_count >= 1:
        score += 5
        reasons.append(f"Localized to {affected_file_count} dependent file{'s' if affected_file_count != 1 else ''} (+5 pts)")

    score = min(max(score, 0), 100)
    risk_level = 'HIGH' if score >= 60 else ('MEDIUM' if score >= 30 else 'LOW')

    limitations = [
        "Dynamic attribute lookups via getattr(), setattr(), or eval() are not detected by static AST parsing.",
        "Higher-order functions passing function pointers without immediate calls may only be tracked at reference sites.",
        "Runtime monkey-patching or dependency injection frameworks are not captured statically.",
    ]

    return {
        'target_file': target_file,
        'target_symbol': target_symbol,
        'repository_id': graph.repo_id,
        'revision': graph.revision,
        'symbol_info': symbol_info,
        'summary': {
            'direct_caller_count': direct_count,
            'transitive_caller_count': transitive_count,
            'total_active_callers': total_callers,
            'total_affected_files': affected_file_count,
            'passive_import_count': len(passive_imports),
            'max_call_depth': max_call_depth,
        },
        'risk_assessment': {
            'level': risk_level,
            'score': score,
            'reasons': reasons,
            'factors': factors,
            'is_estimate': True,
            'disclaimer': "Risk scores are explainable heuristic estimates based on static graph metrics and symbol call sites.",
        },
        'active_callers': active_callers,
        'direct_callers': direct_callers,
        'transitive_callers': transitive_callers,
        'passive_imports': passive_imports,
        'call_chains': call_chains,
        'cycles_detected': cycles_detected,
        'limitations': limitations,
    }

