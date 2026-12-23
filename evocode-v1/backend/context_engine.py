"""
backend/context_engine.py

Tree-Sitter Context Engine & Syntax Guard for EvoCode V2.

Layers:
- Layer 0: Repo Map (walks target repo excluding build/dependency artifacts)
- Layer 1: Next.js Route Mapper (resolves route_path to App/Pages router page, layout, and imports)
- Layer 2: AST Symbol & Import Graph Extractor (extracts exports, React components, Tailwind patterns)
- Layer 3: Post-Edit Syntax Guard (validates TS/TSX/JS/JSX/Python syntax via tree-sitter, returns line/col errors)
"""

import os
import re
import logging
from typing import Optional, Tuple, List, Dict, Any

try:
    import tree_sitter
    from tree_sitter import Language, Parser
    import tree_sitter_javascript
    import tree_sitter_typescript
    import tree_sitter_python

    # Initialize Languages & Parsers
    _JS_LANG = Language(tree_sitter_javascript.language())
    _TS_LANG = Language(tree_sitter_typescript.language_typescript())
    _TSX_LANG = Language(tree_sitter_typescript.language_tsx())
    _PY_LANG = Language(tree_sitter_python.language())

    _JS_PARSER = Parser(_JS_LANG)
    _TS_PARSER = Parser(_TS_LANG)
    _TSX_PARSER = Parser(_TSX_LANG)
    _PY_PARSER = Parser(_PY_LANG)
    TREE_SITTER_AVAILABLE = True
except Exception as e:
    logging.getLogger("context_engine").warning(f"Tree-sitter initialization warning: {e}")
    TREE_SITTER_AVAILABLE = False
    _JS_PARSER = None
    _TS_PARSER = None
    _TSX_PARSER = None
    _PY_PARSER = None

logger = logging.getLogger("context_engine")

_IGNORE_DIRS = {
    "node_modules", ".next", ".git", "dist", "build", "__pycache__",
    ".turbo", ".vercel", "coverage", ".vscode", ".idea", "public"
}

_SOURCE_EXTENSIONS = {".js", ".jsx", ".ts", ".tsx", ".css", ".mjs"}


def read_file_with_line_numbers(full_path: str) -> str:
    """Reads a file and returns its contents prefixed with zero-padded 1-indexed line numbers."""
    with open(full_path, "r", encoding="utf-8", errors="replace") as fh:
        content = fh.read()
    lines = content.splitlines()
    if not lines:
        return ""
    width = max(3, len(str(len(lines))))
    return "\n".join(f"{idx:0{width}d}: {line}" for idx, line in enumerate(lines, 1))


# ---------------------------------------------------------------------------
# Layer 0: Repo Map
# ---------------------------------------------------------------------------

def build_repo_map(repo_path: str, max_depth: int = 4) -> Dict[str, Any]:
    """
    Walks the target repository excluding dependencies and build artifacts,
    returning a structured tree of source files and directories.
    """
    abs_root = os.path.abspath(repo_path)
    if not os.path.exists(abs_root):
        return {"error": f"Path not found: {repo_path}", "files": []}

    repo_files = []
    tree_lines = []

    for root, dirs, files in os.walk(abs_root):
        # Prune ignored directories
        dirs[:] = [d for d in dirs if d not in _IGNORE_DIRS and not d.startswith(".")]

        rel_dir = os.path.relpath(root, abs_root)
        depth = 0 if rel_dir == "." else len(rel_dir.split(os.sep))
        if depth > max_depth:
            continue

        indent = "  " * depth
        dir_name = os.path.basename(root) if rel_dir != "." else os.path.basename(abs_root)
        tree_lines.append(f"{indent}📁 {dir_name}/")

        for f in sorted(files):
            if f.startswith(".") or f.endswith(".log"):
                continue
            rel_file = os.path.normpath(os.path.join(rel_dir, f)) if rel_dir != "." else f
            repo_files.append(rel_file.replace("\\", "/"))
            tree_lines.append(f"{indent}  📄 {f}")

    return {
        "repo_root": abs_root,
        "files_count": len(repo_files),
        "files": repo_files,
        "tree_text": "\n".join(tree_lines[:200])  # preview
    }


# ---------------------------------------------------------------------------
# Layer 1: Next.js Route Mapper
# ---------------------------------------------------------------------------

def resolve_nextjs_route(route_path: str, repo_path: str) -> Dict[str, Any]:
    """
    Given a URL pathname (e.g. '/pricing', '/about', '/'), resolves:
      - The primary page file (app/pricing/page.tsx or pages/pricing.tsx)
      - The parent layout files
      - Direct imported components referenced in that page
    """
    abs_root = os.path.abspath(repo_path)
    clean_route = route_path.strip()
    if clean_route.startswith("/"):
        clean_route = clean_route[1:]
    if clean_route.endswith("/"):
        clean_route = clean_route[:-1]

    # Candidate page directories
    extensions = [".tsx", ".jsx", ".js", ".ts"]
    app_dirs = ["app", "src/app"]
    pages_dirs = ["pages", "src/pages"]

    page_file: Optional[str] = None
    layout_files: List[str] = []
    imported_components: List[str] = []

    # 1. Search Next.js App Router (app/**/page.tsx)
    for base in app_dirs:
        candidate_dir = os.path.join(abs_root, base, clean_route) if clean_route else os.path.join(abs_root, base)
        if os.path.isdir(candidate_dir):
            for ext in extensions:
                p = os.path.join(candidate_dir, f"page{ext}")
                if os.path.isfile(p):
                    page_file = os.path.relpath(p, abs_root).replace("\\", "/")
                    break
        if page_file:
            # Check layouts from route dir up to base app dir
            curr = candidate_dir
            app_root = os.path.join(abs_root, base)
            while curr.startswith(app_root):
                for ext in extensions:
                    lay = os.path.join(curr, f"layout{ext}")
                    if os.path.isfile(lay):
                        rel_lay = os.path.relpath(lay, abs_root).replace("\\", "/")
                        if rel_lay not in layout_files:
                            layout_files.append(rel_lay)
                if curr == app_root:
                    break
                curr = os.path.dirname(curr)
            break

    # 2. Search Next.js Pages Router (pages/pricing.tsx) if not found in App Router
    if not page_file:
        for base in pages_dirs:
            target_name = "index" if not clean_route else clean_route
            for ext in extensions:
                p = os.path.join(abs_root, base, f"{target_name}{ext}")
                if os.path.isfile(p):
                    page_file = os.path.relpath(p, abs_root).replace("\\", "/")
                    break
            if page_file:
                break

    # 3. Fallback: search common components matching route name (e.g. About.jsx for /about)
    if not page_file:
        route_slug = clean_route.split("/")[-1] if clean_route else "index"
        for root, dirs, files in os.walk(abs_root):
            dirs[:] = [d for d in dirs if d not in _IGNORE_DIRS and not d.startswith(".")]
            for f in files:
                name, ext = os.path.splitext(f)
                if ext in extensions and name.lower() == route_slug.lower():
                    page_file = os.path.relpath(os.path.join(root, f), abs_root).replace("\\", "/")
                    break
            if page_file:
                break

    # 4. Resolve imported components from the page file
    if page_file:
        full_page = os.path.join(abs_root, page_file)
        try:
            with open(full_page, "r", encoding="utf-8", errors="ignore") as fh:
                content = fh.read()
            # Regex for import statements: import Foo from './components/Foo'
            import_matches = re.findall(r'from\s+[\'"]([^\'"]+)[\'"]', content)
            page_dir = os.path.dirname(full_page)
            for imp in import_matches:
                if imp.startswith("."):
                    # Relative import
                    base_imp = os.path.normpath(os.path.join(page_dir, imp))
                    for ext in extensions + ["/index.tsx", "/index.jsx", "/index.js"]:
                        candidate = base_imp + ext if not ext.startswith("/") else base_imp + ext
                        if os.path.isfile(candidate):
                            rel_comp = os.path.relpath(candidate, abs_root).replace("\\", "/")
                            if rel_comp not in imported_components:
                                imported_components.append(rel_comp)
                                break
        except Exception as e:
            logger.warning(f"[context_engine] Error reading imports from {page_file}: {e}")

    primary_file = page_file or (imported_components[0] if imported_components else None)
    return {
        "route_path": route_path,
        "page_file": page_file,
        "primary_file": primary_file,
        "layout_files": layout_files,
        "imported_components": imported_components,
    }


# ---------------------------------------------------------------------------
# Layer 2: AST Symbol & Import Graph Extractor
# ---------------------------------------------------------------------------

def _node_text(node: Any, source_bytes: bytes) -> str:
    return source_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def _strip_quotes(text: str) -> str:
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"', "`"):
        return text[1:-1]
    return text


def _unwrap_expression(node: Any) -> Any:
    """Unwraps parenthesized or HOC call expressions like React.memo(...) / forwardRef(...)."""
    while node is not None:
        if node.type == "parenthesized_expression" and node.named_children:
            node = node.named_children[0]
            continue
        if node.type == "call_expression":
            fn = node.child_by_field_name("function")
            args = node.child_by_field_name("arguments")
            if fn is not None and args is not None and args.named_children:
                fn_name = fn.text.decode("utf-8", errors="ignore") if hasattr(fn, "text") else ""
                if fn_name.endswith(("memo", "forwardRef")):
                    node = args.named_children[0]
                    continue
        break
    return node


def _extract_symbols_tree_sitter(file_path: str, code: str, parser: Any) -> Dict[str, Any]:
    """Walks the real tree-sitter AST to extract exact symbols with 1-indexed line ranges."""
    source_bytes = code.encode("utf-8")
    tree = parser.parse(source_bytes)

    symbols: List[Dict[str, Any]] = []
    functions: List[Dict[str, Any]] = []
    classes: List[Dict[str, Any]] = []
    components: List[str] = []
    exports: List[str] = []
    imports: List[str] = []
    tailwind_classes: List[str] = []
    markers: List[str] = []

    seen_symbols = set()

    def _add_unique(lst: List[str], val: str) -> None:
        if val and val not in lst:
            lst.append(val)

    def _record_symbol(name: str, kind: str, node: Any, is_exported: bool = False) -> None:
        if not name:
            return
        start_line = node.start_point[0] + 1
        end_line = node.end_point[0] + 1
        key = (name, kind, start_line, end_line)
        if key not in seen_symbols:
            seen_symbols.add(key)
            entry = {
                "name": name,
                "kind": kind,
                "start_line": start_line,
                "end_line": end_line,
            }
            symbols.append(entry)
            if kind == "class":
                classes.append(entry)
            else:
                functions.append(entry)
            if name[0].isupper():
                _add_unique(components, name)
        if is_exported:
            _add_unique(exports, name)

    def _extract_class_tokens(attr_value_node: Any) -> None:
        if attr_value_node is None:
            return
        for sub in attr_value_node.children:
            if sub.type in ("string", "string_fragment", "template_string"):
                raw = _strip_quotes(_node_text(sub, source_bytes))
                for tok in re.findall(r"[A-Za-z0-9_:./\[\]-]+", raw):
                    if tok.startswith("dark:") or ":dark:" in tok:
                        _add_unique(markers, "dark:")
                    _add_unique(tailwind_classes, tok)
            else:
                _extract_class_tokens(sub)

    def _walk(node: Any, in_export: bool = False) -> None:
        ntype = node.type

        if ntype == "export_statement":
            decl = node.child_by_field_name("declaration")
            val = node.child_by_field_name("value")
            if decl is not None:
                _walk(decl, in_export=True)
            elif val is not None:
                if val.type == "identifier":
                    _add_unique(exports, _node_text(val, source_bytes))
                else:
                    _walk(val, in_export=True)
            # Named export clauses: export { Foo, Bar as Baz }
            for ch in node.named_children:
                if ch.type == "export_clause":
                    for spec in ch.named_children:
                        if spec.type == "export_specifier":
                            alias = spec.child_by_field_name("alias")
                            name_node = alias or spec.child_by_field_name("name")
                            if name_node is not None:
                                _add_unique(exports, _node_text(name_node, source_bytes))
                elif ch is not decl and ch is not val:
                    _walk(ch, in_export=False)
            return

        if ntype in ("function_declaration", "generator_function_declaration", "function_definition"):
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                _record_symbol(_node_text(name_node, source_bytes), "function", node, is_exported=in_export)

        elif ntype in ("class_declaration", "class_definition"):
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                _record_symbol(_node_text(name_node, source_bytes), "class", node, is_exported=in_export)

        elif ntype in ("lexical_declaration", "variable_declaration"):
            for ch in node.named_children:
                if ch.type == "variable_declarator":
                    name_node = ch.child_by_field_name("name")
                    val_node = _unwrap_expression(ch.child_by_field_name("value"))
                    if name_node is not None and name_node.type == "identifier":
                        vname = _node_text(name_node, source_bytes)
                        if val_node is not None and val_node.type in ("arrow_function", "function_expression", "function"):
                            kind = "arrow_function" if val_node.type == "arrow_function" else "function"
                            _record_symbol(vname, kind, node, is_exported=in_export)
                        elif in_export:
                            _add_unique(exports, vname)

        elif ntype == "import_statement":
            src = node.child_by_field_name("source")
            if src is not None:
                _add_unique(imports, _strip_quotes(_node_text(src, source_bytes)))

        elif ntype == "import_from_statement":
            mod = node.child_by_field_name("module_name")
            if mod is not None:
                _add_unique(imports, _node_text(mod, source_bytes))

        elif ntype == "call_expression":
            fn = node.child_by_field_name("function")
            if fn is not None:
                fn_text = _node_text(fn, source_bytes)
                if fn_text == "useState" or fn_text.endswith(".useState"):
                    _add_unique(markers, "useState")
                elif fn_text in ("useEffect", "useContext", "useTheme") or fn_text.endswith((".useEffect", ".useContext")):
                    _add_unique(markers, fn_text.split(".")[-1])

        elif ntype == "jsx_attribute":
            if node.named_children:
                attr_name = _node_text(node.named_children[0], source_bytes)
                if attr_name == "className" and len(node.named_children) > 1:
                    _extract_class_tokens(node.named_children[1])

        elif ntype == "pair":
            key_node = node.child_by_field_name("key")
            if key_node is not None:
                ktext = _strip_quotes(_node_text(key_node, source_bytes))
                if ktext == "darkMode":
                    val_node = node.child_by_field_name("value")
                    vtext = _node_text(val_node, source_bytes) if val_node is not None else ""
                    _add_unique(markers, f"darkMode:{_strip_quotes(vtext)}" if vtext else "darkMode")

        for ch in node.children:
            _walk(ch, in_export=False)

    _walk(tree.root_node)

    # Also surface dark: / darkMode / useState markers if present inside strings/CSS
    if "dark:" in code:
        _add_unique(markers, "dark:")
    if "darkMode" in code and not any(m.startswith("darkMode") for m in markers):
        _add_unique(markers, "darkMode")
    if "prefers-color-scheme" in code:
        _add_unique(markers, "prefers-color-scheme")
    if ".dark" in code:
        _add_unique(markers, ".dark")

    return {
        "file_path": file_path,
        "symbols": symbols,
        "functions": functions,
        "classes": classes,
        "components": components,
        "exports": exports,
        "imports": imports,
        "markers": markers,
        "sample_tailwind_classes": tailwind_classes[:40],
        "loc": len(code.splitlines()),
        "used_tree_sitter": True,
    }


def extract_ast_symbols(file_path: str, code: str) -> Dict[str, Any]:
    """
    Extracts functions, classes, React components (with 1-indexed start/end lines),
    exports, imports, Tailwind classes, and dark-mode markers using tree-sitter.
    Falls back to regex only when tree-sitter is unavailable.
    """
    ext = os.path.splitext(file_path)[1].lower()
    parser = _get_parser_for_ext(ext) if ext != ".css" else None

    if TREE_SITTER_AVAILABLE and parser is not None:
        try:
            return _extract_symbols_tree_sitter(file_path, code, parser)
        except Exception as exc:
            logger.warning(f"[context_engine] Tree-sitter symbol extraction failed for {file_path}: {exc}")

    # Regex fallback (used when tree-sitter parser is unavailable or for CSS)
    lines = code.splitlines()
    symbols: List[Dict[str, Any]] = []
    functions: List[Dict[str, Any]] = []
    classes: List[Dict[str, Any]] = []
    components: List[str] = []
    markers: List[str] = []

    if ext != ".css":
        for m in re.finditer(r'^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?(function|class|const|let)\s+([A-Za-z_][A-Za-z0-9_]*)', code, re.MULTILINE):
            kind_kw, name = m.group(1), m.group(2)
            start_line = code.count("\n", 0, m.start()) + 1
            entry = {"name": name, "kind": "class" if kind_kw == "class" else "function", "start_line": start_line, "end_line": start_line}
            symbols.append(entry)
            if kind_kw == "class":
                classes.append(entry)
            else:
                functions.append(entry)
            if name[0].isupper() and name not in components:
                components.append(name)

    exports = [e for e in re.findall(r'export\s+(?:default\s+)?(?:function|class|const|let)?\s*([a-zA-Z0-9_]+)?', code) if e]
    exports = list(dict.fromkeys(exports))

    imports = list(dict.fromkeys(re.findall(r'import\s+(?:.*?)\s+from\s+[\'"]([^\'"]+)[\'"]', code)))
    if ext == ".css":
        imports.extend(re.findall(r'@import\s+[\'"]([^\'"]+)[\'"]', code))
        imports = list(dict.fromkeys(imports))

    tailwind_classes: List[str] = []
    for c in re.findall(r'className\s*=\s*[\'"`]([^\'"`]+)[\'"`]', code):
        tailwind_classes.extend(c.split())
    tailwind_classes = list(dict.fromkeys(tailwind_classes))[:40]

    for marker in ("darkMode", "dark:", "useState", "prefers-color-scheme", ".dark"):
        if marker in code and marker not in markers:
            markers.append(marker)

    return {
        "file_path": file_path,
        "symbols": symbols,
        "functions": functions,
        "classes": classes,
        "components": components,
        "exports": exports,
        "imports": imports,
        "markers": markers,
        "sample_tailwind_classes": tailwind_classes,
        "loc": len(lines),
        "used_tree_sitter": False,
    }


def build_compact_repo_index(repo_path: str, max_files: int = 80) -> str:
    """
    Walks `repo_path` and emits a compact, token-efficient AST repo index including:
      - package.json scripts and key dependencies
      - tailwind.config.* summary (e.g., darkMode config)
      - 1-2 line summary per source file with LOC, symbols (with Lstart-Lend), imports, and markers.
    """
    import json as _json

    abs_root = os.path.abspath(repo_path)
    if not os.path.isdir(abs_root):
        return f"ERROR: Repository path not found: {repo_path}"

    header_lines: List[str] = [f"REPO_ROOT: {os.path.basename(abs_root)}"]

    # 1. Summarize package.json scripts & key deps
    pkg_path = os.path.join(abs_root, "package.json")
    if os.path.isfile(pkg_path):
        try:
            with open(pkg_path, "r", encoding="utf-8", errors="ignore") as fh:
                pkg = _json.load(fh)
            scripts = list((pkg.get("scripts") or {}).keys())
            deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
            key_deps = [d for d in ("next", "react", "tailwindcss", "framer-motion", "typescript") if d in deps]
            if scripts:
                header_lines.append(f"package.json scripts: {', '.join(scripts)}")
            if key_deps:
                header_lines.append(f"package.json stack: {', '.join(f'{d}@{deps[d]}' for d in key_deps)}")
        except Exception as exc:
            logger.warning(f"[context_engine] Could not parse package.json: {exc}")

    # 2. Collect candidate source files (ignoring _IGNORE_DIRS, dotfiles, binaries, lockfiles, public/)
    collected: List[str] = []
    for root, dirs, files in os.walk(abs_root):
        dirs[:] = sorted(d for d in dirs if d not in _IGNORE_DIRS and not d.startswith("."))
        rel_dir = os.path.relpath(root, abs_root)
        for fname in sorted(files):
            if fname.startswith(".") or fname == "package-lock.json":
                continue
            ext = os.path.splitext(fname)[1].lower()
            if ext not in _SOURCE_EXTENSIONS:
                continue
            rel_file = os.path.normpath(os.path.join(rel_dir, fname)) if rel_dir != "." else fname
            collected.append(rel_file.replace("\\", "/"))

    # Prioritize app/, pages/, src/, and config files before truncating at max_files
    def _sort_key(p: str) -> tuple:
        if p.startswith(("tailwind.config.", "next.config.", "postcss.config.")):
            return (0, p)
        if p.startswith(("app/layout", "app/page", "app/globals", "src/app/layout", "src/app/page")):
            return (1, p)
        if p.startswith(("app/", "src/app/", "pages/", "src/pages/")):
            return (2, p)
        return (3, p)

    collected.sort(key=_sort_key)
    selected = collected[:max_files]

    file_lines: List[str] = []
    for rel_file in selected:
        full_path = os.path.join(abs_root, rel_file)
        try:
            with open(full_path, "r", encoding="utf-8", errors="ignore") as fh:
                content = fh.read()
        except Exception:
            continue

        info = extract_ast_symbols(rel_file, content)
        parts = [f"{rel_file} ({info['loc']}L)"]

        # Prefer exported symbols and top-level components/functions with line ranges
        sym_strs: List[str] = []
        seen_names = set()
        for sym in info.get("symbols", []):
            name = sym["name"]
            if name in seen_names:
                continue
            if name in info.get("exports", []) or name in info.get("components", []) or sym["kind"] in ("function", "class", "arrow_function"):
                seen_names.add(name)
                if sym["start_line"] != sym["end_line"]:
                    sym_strs.append(f"{name} (L{sym['start_line']}-{sym['end_line']})")
                else:
                    sym_strs.append(f"{name} (L{sym['start_line']})")
        for exp in info.get("exports", []):
            if exp not in seen_names:
                seen_names.add(exp)
                sym_strs.append(exp)

        if sym_strs:
            parts.append(f"exports/symbols: {', '.join(sym_strs[:8])}")
        if info.get("imports"):
            parts.append(f"imports: {', '.join(info['imports'][:8])}")
        if info.get("markers"):
            parts.append(f"markers: {', '.join(info['markers'][:6])}")

        # Highlight tailwind config darkMode snippet explicitly
        if os.path.basename(rel_file).startswith("tailwind.config."):
            dm_match = re.search(r"darkMode\s*:\s*['\"]?([a-zA-Z0-9_-]+)['\"]?", content)
            parts.append(f"darkMode={dm_match.group(1) if dm_match else 'default(media)'}")

        file_lines.append(" | ".join(parts))

    if len(collected) > max_files:
        file_lines.append(f"... ({len(collected) - max_files} additional source files omitted)")

    return "\n".join(header_lines + ["FILES:"] + file_lines)


# ---------------------------------------------------------------------------
# Layer 3: Post-Edit Syntax Guard (Tree-Sitter AST Validation)
# ---------------------------------------------------------------------------

def _get_parser_for_ext(ext: str) -> Optional[Any]:
    if not TREE_SITTER_AVAILABLE:
        return None
    if ext == ".tsx":
        return _TSX_PARSER
    elif ext == ".ts":
        return _TS_PARSER
    elif ext in (".jsx", ".js", ".mjs", ".cjs"):
        return _JS_PARSER
    elif ext == ".py":
        return _PY_PARSER
    return _TSX_PARSER  # default to TSX for modern web code


def _find_first_error_node(node: Any) -> Optional[Any]:
    """Recursively finds the first node with type ERROR or is_missing."""
    if node.type == "ERROR" or getattr(node, "is_missing", False):
        return node
    for child in node.children:
        res = _find_first_error_node(child)
        if res:
            return res
    return None


def validate_syntax(file_path: str, code: str) -> Tuple[bool, Optional[str]]:
    """
    Parses `code` using tree-sitter.
    If tree.root_node.has_error is True, locates the line and column of the error
    and returns (False, error_message).
    If valid or parser unavailable, returns (True, None).
    """
    ext = os.path.splitext(file_path)[1].lower()
    if ext not in (".js", ".jsx", ".ts", ".tsx", ".py"):
        # For non-code files (md, json, css), skip AST tree-sitter
        return True, None

    parser = _get_parser_for_ext(ext)
    if not parser:
        return True, None

    try:
        source_bytes = code.encode("utf-8")
        tree = parser.parse(source_bytes)

        if not tree.root_node.has_error:
            return True, None

        # Locate the exact error position
        err_node = _find_first_error_node(tree.root_node)
        if err_node:
            row, col = err_node.start_point
            line_no = row + 1
            col_no = col + 1
            # Extract surrounding line text for context
            lines = code.splitlines()
            line_snippet = lines[row].strip() if row < len(lines) else ""
            err_msg = (
                f"AST Syntax error in '{file_path}' at line {line_no}, col {col_no}: "
                f"unexpected token near '{line_snippet}'"
            )
        else:
            err_msg = f"AST Syntax error in '{file_path}': malformed syntax or unclosed tag/bracket"

        logger.warning(f"[context_engine] Syntax check failed: {err_msg}")
        return False, err_msg

    except Exception as e:
        logger.error(f"[context_engine] Error during tree-sitter syntax validation: {e}")
        return True, None  # Don't block on internal parser exceptions
