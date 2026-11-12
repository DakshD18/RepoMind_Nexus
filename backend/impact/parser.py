"""
AST and Tree-sitter Code Parser for Impact Analysis.

Extracts:
- Import statements (module names, imported symbols, line numbers, and aliases)
- Exported / defined symbols (classes, functions, methods, constants) with line ranges
- Scoped function and symbol calls (identifying calling functions/methods and active callers)
- Symbol references / calls within the file to establish exact relationship types
"""

import ast
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Set, Optional, Dict, Tuple, Any

logger = logging.getLogger(__name__)


@dataclass
class SymbolDef:
    name: str                       # e.g. "verify_token" or "AuthService.validate"
    symbol_type: str                # 'function' | 'class' | 'method' | 'variable'
    start_line: int                 # 1-indexed
    end_line: int                   # 1-indexed
    enclosing_class: Optional[str] = None
    calls: List[str] = field(default_factory=list)


@dataclass
class RawImport:
    source_module: str              # e.g. "api.models" or "./components/Button"
    imported_names: List[str]       # e.g. ["User", "Ride"] or ["*"] or ["default"]
    line_number: int                # 1-indexed line number
    level: int = 0                  # 0 for absolute, 1 for ., 2 for .., etc. (Python)
    is_commonjs: bool = False       # True for require(...)
    aliases: Dict[str, str] = field(default_factory=dict)  # local_alias -> original_symbol


@dataclass
class FileParseResult:
    file_path: str                  # Relative to repo root
    language: str                   # 'python' | 'javascript' | 'typescript' | 'unknown'
    raw_imports: List[RawImport] = field(default_factory=list)
    defined_symbols: List[str] = field(default_factory=list)
    referenced_symbols: Set[str] = field(default_factory=set)
    syntax_valid: bool = True
    error_message: str = ''
    symbol_defs: List[SymbolDef] = field(default_factory=list)
    calls_by_scope: Dict[str, Set[str]] = field(default_factory=dict)


# ─── Python Parser using standard ast ──────────────────────────────────────────

class PythonScopeVisitor(ast.NodeVisitor):
    def __init__(self):
        self.scope_stack: List[str] = ['<module>']
        self.class_stack: List[str] = []
        self.calls_by_scope: Dict[str, Set[str]] = {'<module>': set()}
        self.symbol_defs: List[SymbolDef] = []
        self.defined_symbols: List[str] = []
        self.referenced_symbols: Set[str] = set()

    def visit_ClassDef(self, node: ast.ClassDef):
        self.defined_symbols.append(node.name)
        curr_scope = self.scope_stack[-1]
        for base in node.bases:
            if isinstance(base, ast.Name):
                self.calls_by_scope[curr_scope].add(base.id)
                self.referenced_symbols.add(base.id)
            elif isinstance(base, ast.Attribute):
                self.calls_by_scope[curr_scope].add(base.attr)
                self.referenced_symbols.add(base.attr)
                if isinstance(base.value, ast.Name):
                    self.calls_by_scope[curr_scope].add(f"{base.value.id}.{base.attr}")
                    self.referenced_symbols.add(base.value.id)

        sym_def = SymbolDef(
            name=node.name,
            symbol_type='class',
            start_line=node.lineno,
            end_line=getattr(node, 'end_lineno', node.lineno),
        )
        self.symbol_defs.append(sym_def)
        self.class_stack.append(node.name)
        self.scope_stack.append(node.name)
        self.calls_by_scope.setdefault(node.name, set())

        self.generic_visit(node)

        self.scope_stack.pop()
        self.class_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef):
        self._visit_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
        self._visit_func(node)

    def _visit_func(self, node):
        self.defined_symbols.append(node.name)
        enclosing = self.class_stack[-1] if self.class_stack else None
        sym_type = 'method' if enclosing else 'function'
        scoped_name = f"{enclosing}.{node.name}" if enclosing else node.name

        sym_def = SymbolDef(
            name=scoped_name,
            symbol_type=sym_type,
            start_line=node.lineno,
            end_line=getattr(node, 'end_lineno', node.lineno),
            enclosing_class=enclosing,
        )
        self.symbol_defs.append(sym_def)
        self.scope_stack.append(scoped_name)
        self.calls_by_scope.setdefault(scoped_name, set())

        self.generic_visit(node)

        sym_def.calls = sorted(list(self.calls_by_scope.get(scoped_name, set())))
        self.scope_stack.pop()

    def visit_Assign(self, node: ast.Assign):
        for target in node.targets:
            if isinstance(target, ast.Name):
                self.defined_symbols.append(target.id)
                self.symbol_defs.append(SymbolDef(
                    name=target.id,
                    symbol_type='variable',
                    start_line=node.lineno,
                    end_line=getattr(node, 'end_lineno', node.lineno),
                ))
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign):
        if isinstance(node.target, ast.Name):
            self.defined_symbols.append(node.target.id)
            self.symbol_defs.append(SymbolDef(
                name=node.target.id,
                symbol_type='variable',
                start_line=node.lineno,
                end_line=getattr(node, 'end_lineno', node.lineno),
            ))
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call):
        curr_scope = self.scope_stack[-1]
        if isinstance(node.func, ast.Name):
            self.calls_by_scope[curr_scope].add(node.func.id)
            self.referenced_symbols.add(node.func.id)
        elif isinstance(node.func, ast.Attribute):
            self.calls_by_scope[curr_scope].add(node.func.attr)
            self.referenced_symbols.add(node.func.attr)
            if isinstance(node.func.value, ast.Name):
                self.calls_by_scope[curr_scope].add(f"{node.func.value.id}.{node.func.attr}")
                self.referenced_symbols.add(node.func.value.id)
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name):
        self.referenced_symbols.add(node.id)
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute):
        self.referenced_symbols.add(node.attr)
        self.generic_visit(node)


def parse_python_file(file_path_rel: str, source_code: str) -> FileParseResult:
    """Parse Python file using the built-in ast module."""
    result = FileParseResult(file_path=file_path_rel, language='python')

    try:
        tree = ast.parse(source_code, filename=file_path_rel)
    except SyntaxError as e:
        result.syntax_valid = False
        result.error_message = f"SyntaxError at line {e.lineno}: {e.msg}"
        return result
    except Exception as e:
        result.syntax_valid = False
        result.error_message = f"Parsing error: {str(e)}"
        return result

    # 1. Imports
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                aliases_map = {}
                if alias.asname:
                    aliases_map[alias.asname] = alias.name
                result.raw_imports.append(RawImport(
                    source_module=alias.name,
                    imported_names=[alias.asname or alias.name],
                    line_number=getattr(node, 'lineno', 1),
                    level=0,
                    aliases=aliases_map,
                ))
        elif isinstance(node, ast.ImportFrom):
            mod_name = node.module or ''
            names = []
            aliases_map = {}
            for alias in node.names:
                names.append(alias.name)
                if alias.asname:
                    aliases_map[alias.asname] = alias.name
            result.raw_imports.append(RawImport(
                source_module=mod_name,
                imported_names=names,
                line_number=getattr(node, 'lineno', 1),
                level=node.level or 0,
                aliases=aliases_map,
            ))

    # 2. Scope, definitions, and call traversal
    visitor = PythonScopeVisitor()
    visitor.visit(tree)

    result.defined_symbols = visitor.defined_symbols
    result.symbol_defs = visitor.symbol_defs
    result.referenced_symbols = visitor.referenced_symbols
    result.calls_by_scope = visitor.calls_by_scope

    return result


# ─── JS / TS Parser using Tree-sitter ─────────────────────────────────────────

_PARSERS = None

def _get_ts_parsers():
    global _PARSERS
    if _PARSERS is None:
        try:
            import tree_sitter_javascript as tsjavascript
            import tree_sitter_typescript as tstypescript
            from tree_sitter import Language, Parser

            _PARSERS = {
                '.js': Parser(Language(tsjavascript.language())),
                '.jsx': Parser(Language(tsjavascript.language())),
                '.ts': Parser(Language(tstypescript.language_typescript())),
                '.tsx': Parser(Language(tstypescript.language_tsx())),
            }
        except Exception as e:
            logger.warning("Tree-sitter parser initialization failed: %s", e)
            _PARSERS = {}
    return _PARSERS


def parse_jsts_file(file_path_rel: str, source_code: str) -> FileParseResult:
    """Parse JavaScript / TypeScript files using Tree-sitter."""
    ext = Path(file_path_rel).suffix.lower()
    lang_name = 'typescript' if ext in ('.ts', '.tsx') else 'javascript'
    result = FileParseResult(file_path=file_path_rel, language=lang_name)

    parsers = _get_ts_parsers()
    parser = parsers.get(ext)

    if parser is None:
        # Fallback regex-based parsing if tree-sitter unavailable
        return _fallback_jsts_regex_parse(file_path_rel, source_code, lang_name)

    try:
        source_bytes = source_code.encode('utf-8')
        tree = parser.parse(source_bytes)
    except Exception as e:
        result.syntax_valid = False
        result.error_message = f"Tree-sitter parse error: {str(e)}"
        return result

    def get_text(node):
        return source_bytes[node.start_byte:node.end_byte].decode('utf-8', errors='replace')

    scope_stack: List[str] = ['<module>']
    class_stack: List[str] = []
    calls_by_scope: Dict[str, Set[str]] = {'<module>': set()}

    def walk(node):
        ntype = node.type
        pushed_scope = False
        pushed_class = False

        # 1. Imports
        if ntype == 'import_statement':
            source_mod = ''
            imported_names = []
            aliases_map = {}
            for child in node.children:
                if child.type == 'string':
                    source_mod = get_text(child).strip('\'"`')
                elif child.type == 'import_clause':
                    for sub in child.children:
                        if sub.type == 'identifier':
                            imported_names.append(get_text(sub))
                        elif sub.type == 'namespace_import':
                            for nchild in sub.children:
                                if nchild.type == 'identifier':
                                    ident = get_text(nchild)
                                    aliases_map[ident] = '*'
                            imported_names.append('*')
                        elif sub.type == 'named_imports':
                            for spec in sub.children:
                                if spec.type == 'import_specifier':
                                    spec_idents = [get_text(c) for c in spec.children if c.type == 'identifier']
                                    if len(spec_idents) == 1:
                                        imported_names.append(spec_idents[0])
                                    elif len(spec_idents) >= 2:
                                        orig = spec_idents[0]
                                        alias = spec_idents[1]
                                        imported_names.append(orig)
                                        aliases_map[alias] = orig
                                elif spec.type == 'identifier':
                                    imported_names.append(get_text(spec))
            if source_mod:
                line_no = node.start_point[0] + 1
                result.raw_imports.append(RawImport(
                    source_module=source_mod,
                    imported_names=imported_names or ['default'],
                    line_number=line_no,
                    aliases=aliases_map,
                ))

        # 2. CommonJS require('...')
        elif ntype == 'call_expression':
            fn_node = node.child_by_field_name('function')
            if fn_node and get_text(fn_node) == 'require':
                args_node = node.child_by_field_name('arguments')
                if args_node and args_node.children:
                    for arg in args_node.children:
                        if arg.type == 'string':
                            source_mod = get_text(arg).strip('\'"`')
                            line_no = node.start_point[0] + 1
                            result.raw_imports.append(RawImport(
                                source_module=source_mod,
                                imported_names=['*'],
                                line_number=line_no,
                                is_commonjs=True,
                            ))

            curr_scope = scope_stack[-1]
            if fn_node:
                if fn_node.type == 'identifier':
                    callee = get_text(fn_node)
                    if callee != 'require':
                        calls_by_scope[curr_scope].add(callee)
                elif fn_node.type == 'member_expression':
                    prop_node = fn_node.child_by_field_name('property')
                    obj_node = fn_node.child_by_field_name('object')
                    if prop_node:
                        pname = get_text(prop_node)
                        calls_by_scope[curr_scope].add(pname)
                        if obj_node and obj_node.type == 'identifier':
                            calls_by_scope[curr_scope].add(f"{get_text(obj_node)}.{pname}")

        elif ntype == 'new_expression':
            ctor_node = node.child_by_field_name('constructor')
            curr_scope = scope_stack[-1]
            if ctor_node and ctor_node.type == 'identifier':
                calls_by_scope[curr_scope].add(get_text(ctor_node))

        # 3. Export / Definitions and Scope Management
        elif ntype == 'class_declaration':
            name_node = node.child_by_field_name('name')
            if name_node:
                cname = get_text(name_node)
                result.defined_symbols.append(cname)
                class_stack.append(cname)
                pushed_class = True
                result.symbol_defs.append(SymbolDef(
                    name=cname,
                    symbol_type='class',
                    start_line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                ))

        elif ntype == 'method_definition':
            name_node = node.child_by_field_name('name')
            if name_node:
                mname = get_text(name_node)
                enclosing = class_stack[-1] if class_stack else None
                scoped = f"{enclosing}.{mname}" if enclosing else mname
                result.defined_symbols.append(mname)
                result.symbol_defs.append(SymbolDef(
                    name=scoped,
                    symbol_type='method',
                    start_line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    enclosing_class=enclosing,
                ))
                scope_stack.append(scoped)
                calls_by_scope.setdefault(scoped, set())
                pushed_scope = True

        elif ntype == 'function_declaration':
            name_node = node.child_by_field_name('name')
            if name_node:
                fname = get_text(name_node)
                result.defined_symbols.append(fname)
                result.symbol_defs.append(SymbolDef(
                    name=fname,
                    symbol_type='function',
                    start_line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                ))
                scope_stack.append(fname)
                calls_by_scope.setdefault(fname, set())
                pushed_scope = True

        elif ntype == 'variable_declarator':
            ident = node.child_by_field_name('name')
            value_node = node.child_by_field_name('value')
            if ident:
                vname = get_text(ident)
                result.defined_symbols.append(vname)
                if value_node and value_node.type in ('arrow_function', 'function_expression'):
                    result.symbol_defs.append(SymbolDef(
                        name=vname,
                        symbol_type='function',
                        start_line=node.start_point[0] + 1,
                        end_line=node.end_point[0] + 1,
                    ))
                    scope_stack.append(vname)
                    calls_by_scope.setdefault(vname, set())
                    pushed_scope = True
                else:
                    result.symbol_defs.append(SymbolDef(
                        name=vname,
                        symbol_type='variable',
                        start_line=node.start_point[0] + 1,
                        end_line=node.end_point[0] + 1,
                    ))

        # 4. References
        elif ntype in ('identifier', 'property_identifier', 'type_identifier'):
            result.referenced_symbols.add(get_text(node))

        for child in node.children:
            walk(child)

        if pushed_scope:
            curr_scoped = scope_stack.pop()
            matching_sdef = next((s for s in result.symbol_defs if s.name == curr_scoped), None)
            if matching_sdef:
                matching_sdef.calls = sorted(list(calls_by_scope.get(curr_scoped, set())))

        if pushed_class:
            class_stack.pop()

    walk(tree.root_node)
    result.calls_by_scope = calls_by_scope
    return result


def _fallback_jsts_regex_parse(file_path_rel: str, source_code: str, lang_name: str) -> FileParseResult:
    """Regex fallback for JS/TS import extraction if Tree-sitter is missing."""
    result = FileParseResult(file_path=file_path_rel, language=lang_name)
    import_re = re.compile(
        r"""(?:import\s+(?:([\w*\s{},]+)\s+from\s+)?['"]([^'"]+)['"]|require\(['"]([^'"]+)['"]\))"""
    )
    for line_idx, line in enumerate(source_code.splitlines(), start=1):
        match = import_re.search(line)
        if match:
            symbols, import_source, req_source = match.groups()
            source = import_source or req_source
            if source:
                sym_list = []
                aliases_map = {}
                if symbols:
                    parts = [s.strip() for s in re.split(r'[,{}\s]+', symbols) if s.strip()]
                    idx = 0
                    while idx < len(parts):
                        item = parts[idx]
                        if idx + 2 < len(parts) and parts[idx+1] == 'as':
                            orig = item
                            alias = parts[idx+2]
                            sym_list.append(orig)
                            aliases_map[alias] = orig
                            idx += 3
                        else:
                            sym_list.append(item)
                            idx += 1
                result.raw_imports.append(RawImport(
                    source_module=source,
                    imported_names=sym_list or ['default'],
                    line_number=line_idx,
                    aliases=aliases_map,
                ))
    return result


def parse_source_file(file_path_rel: str, full_path: Path) -> Optional[FileParseResult]:
    """Parse a file based on its extension."""
    ext = full_path.suffix.lower()
    try:
        with open(full_path, 'r', encoding='utf-8', errors='replace') as f:
            content = f.read()
    except Exception as e:
        logger.warning("Could not read file %s: %s", full_path, e)
        return None

    if ext == '.py':
        return parse_python_file(file_path_rel, content)
    elif ext in ('.js', '.jsx', '.ts', '.tsx'):
        return parse_jsts_file(file_path_rel, content)

    return None
