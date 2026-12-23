"""
backend/utils/langchain_tools.py

Centralized LangChain @tool definitions available to the CodeAgentWithTools.

Tools:
  - read_file       : Read any file inside the repo safely
  - write_file      : Overwrite a file inside the repo (with path traversal guard)
  - list_directory  : List entries inside a repo directory
  - search_codebase : Search for a string pattern across the repo

All tools enforce a REPO_PATH boundary so the agent cannot escape the repository.

CRITICAL: Explicit args_schema (Pydantic) is required for Gemini to avoid
          MALFORMED_FUNCTION_CALL errors during tool-use agentic loops.
"""

import os
import re
import fnmatch
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Optional, Any, Set, List

from pydantic import BaseModel, Field
from langchain_core.tools import tool, StructuredTool

try:
    from context_engine import validate_syntax, read_file_with_line_numbers
except Exception:
    validate_syntax = None
    read_file_with_line_numbers = None

logger = logging.getLogger(__name__)

# Thread/async-safe per-run ContextVars (keeps parallel jobs isolated to their own git worktree)
_active_repo_root: ContextVar[Optional[str]] = ContextVar("evocode_repo_root", default=None)
_edited_files_var: ContextVar[Optional[Set[str]]] = ContextVar("evocode_edited_files", default=None)


@contextmanager
def set_active_repo_root(path: str):
    """Scopes all tool calls in the current context to the given repository/worktree root."""
    token = _active_repo_root.set(os.path.abspath(path))
    try:
        yield os.path.abspath(path)
    finally:
        _active_repo_root.reset(token)


@contextmanager
def track_edited_files():
    """Tracks successfully edited relative file paths for the current agent run."""
    edited: Set[str] = set()
    token = _edited_files_var.set(edited)
    try:
        yield edited
    finally:
        _edited_files_var.reset(token)


def get_edited_files() -> List[str]:
    """Returns the sorted list of files edited in the active tracking context."""
    edited = _edited_files_var.get()
    return sorted(edited) if edited else []


def _get_repo_path(repo_root: Optional[str] = None) -> str:
    """Return the absolute, normalised repo root from explicit arg, ContextVar, or env fallback."""
    if repo_root:
        return os.path.abspath(repo_root)
    ctx_root = _active_repo_root.get()
    if ctx_root:
        return os.path.abspath(ctx_root)
    return os.path.abspath(os.getenv("REPO_PATH", "."))


def _safe_resolve(filepath: str, repo_root: Optional[str] = None) -> tuple[str, str | None]:
    """
    Resolve *filepath* relative to the active repo/worktree root and verify it stays inside.

    Returns:
        (full_path, None)        on success
        ("",       error_msg)    when the path escapes the repo boundary
    """
    abs_root = _get_repo_path(repo_root)
    full_path = os.path.abspath(os.path.join(abs_root, filepath))

    if not full_path.startswith(abs_root + os.sep) and full_path != abs_root:
        error = (
            f"❌ Security error: '{filepath}' resolves outside the repository root "
            f"('{abs_root}'). Operation blocked."
        )
        logger.warning(f"[langchain_tools] Path traversal attempt blocked: {filepath!r}")
        return "", error

    return full_path, None


# ---------------------------------------------------------------------------
# Pydantic schemas — Gemini requires explicit args_schema to generate valid
# tool-call JSON. Without these, Gemini emits MALFORMED_FUNCTION_CALL.
# ---------------------------------------------------------------------------

class ReadFileInput(BaseModel):
    """Input schema for reading a file."""
    filepath: str = Field(
        description=(
            "Relative path from the repository root to the file you want to read. "
            "Example: 'app/components/About.jsx'. "
            "Must NOT start with '/' or contain '..' path traversal."
        )
    )


class WriteFileInput(BaseModel):
    """Input schema for writing / overwriting a file."""
    filepath: str = Field(
        description=(
            "Relative path from the repository root to the file you want to write. "
            "Example: 'app/components/About.jsx'. "
            "Must NOT start with '/' or contain '..' path traversal."
        )
    )
    content: str = Field(
        description=(
            "Complete, valid file content to write. "
            "MUST include the entire file — never a partial snippet. "
            "Preserve original indentation and line endings."
        )
    )


class ListDirectoryInput(BaseModel):
    """Input schema for listing directory contents."""
    dirpath: str = Field(
        default=".",
        description=(
            "Relative path to the directory inside the repository. "
            "Use '.' to list the repository root."
        )
    )


class ReplaceInFileInput(BaseModel):
    """Input schema for surgically replacing text in a file."""
    file_path: str = Field(
        description="Relative path from the repository root to the file you want to edit."
    )
    exact_old_text: str = Field(
        description="The original text to be replaced. Must match the file content."
    )
    new_text: str = Field(
        description="The new text to insert in its place."
    )


class SearchCodebaseInput(BaseModel):
    """Input schema for searching the codebase for a text pattern."""
    query: str = Field(
        description="The text string or keyword to search for across files."
    )
    file_pattern: Optional[str] = Field(
        default="*",
        description=(
            "Glob pattern to restrict which files are searched. "
            "Examples: '*.jsx', '*.py', '*.ts'. Defaults to all files ('*')."
        )
    )


def _format_with_line_numbers(full_path: str) -> str:
    if read_file_with_line_numbers:
        return read_file_with_line_numbers(full_path)
    with open(full_path, "r", encoding="utf-8", errors="replace") as fh:
        lines = fh.read().splitlines()
    if not lines:
        return ""
    width = max(3, len(str(len(lines))))
    return "\n".join(f"{idx:0{width}d}: {line}" for idx, line in enumerate(lines, 1))


def _record_edited(file_path: str, repo_root: Optional[str] = None, edited_files: Optional[Set[str]] = None) -> None:
    normalized = file_path.replace("\\", "/")
    if normalized.startswith("./"):
        normalized = normalized[2:]
    if edited_files is not None:
        edited_files.add(normalized)
    ctx_set = _edited_files_var.get()
    if ctx_set is not None:
        ctx_set.add(normalized)


def _do_read_file(filepath: str, repo_root: Optional[str] = None) -> str:
    try:
        full_path, err = _safe_resolve(filepath, repo_root=repo_root)
        if err:
            return err

        if not os.path.isfile(full_path):
            return f"❌ File not found: '{filepath}' (resolved to '{full_path}')"

        content = _format_with_line_numbers(full_path)
        logger.info(f"[read_file] Read {len(content):,} chars (line-numbered) from {filepath!r}")
        return content

    except Exception as exc:
        error_msg = f"❌ Error reading '{filepath}': {exc}"
        logger.error(f"[langchain_tools] {error_msg}")
        return error_msg


def _do_write_file(
    filepath: str,
    content: str,
    repo_root: Optional[str] = None,
    edited_files: Optional[Set[str]] = None,
) -> str:
    try:
        full_path, err = _safe_resolve(filepath, repo_root=repo_root)
        if err:
            return err

        parent_dir = os.path.dirname(full_path)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)

        with open(full_path, "w", encoding="utf-8") as fh:
            fh.write(content)

        _record_edited(filepath, repo_root=repo_root, edited_files=edited_files)
        byte_count = len(content.encode("utf-8"))
        logger.info(
            f"[write_file] ✅ Modified {filepath!r} — "
            f"{len(content):,} chars / {byte_count:,} bytes"
        )
        return (
            f"✅ Successfully wrote {len(content):,} chars "
            f"({byte_count:,} bytes) to '{filepath}'"
        )

    except Exception as exc:
        error_msg = f"❌ Error writing '{filepath}': {exc}"
        logger.error(f"[langchain_tools] {error_msg}")
        return error_msg


def _do_list_directory(dirpath: str = ".", repo_root: Optional[str] = None) -> str:
    try:
        full_path, err = _safe_resolve(dirpath, repo_root=repo_root)
        if err:
            return err

        if not os.path.isdir(full_path):
            return f"❌ Directory not found: '{dirpath}' (resolved to '{full_path}')"

        entries = sorted(os.listdir(full_path))
        logger.info(f"[list_directory] {len(entries)} entries in {dirpath!r}")
        return "\n".join(entries) if entries else "(empty directory)"

    except Exception as exc:
        error_msg = f"❌ Error listing '{dirpath}': {exc}"
        logger.error(f"[langchain_tools] {error_msg}")
        return error_msg


def _clean_llm_markdown(text: Any) -> str:
    """Strips ONLY outer triple-backtick code-fence wrappers, preserving exact leading indentation."""
    if isinstance(text, list):
        text = "".join([p.get("text", "") if isinstance(p, dict) else str(p) for p in text])
    elif not isinstance(text, str):
        text = str(text)
    text = re.sub(r'^```[a-zA-Z0-9_-]*\r?\n', '', text)
    text = re.sub(r'\r?\n```$', '', text)
    return text


def _do_replace_in_file(
    file_path: str,
    exact_old_text: str,
    new_text: str,
    repo_root: Optional[str] = None,
    edited_files: Optional[Set[str]] = None,
) -> str:
    try:
        full_path, err = _safe_resolve(file_path, repo_root=repo_root)
        if err:
            return err

        if not os.path.isfile(full_path):
            return f"❌ File not found: '{file_path}' (resolved to '{full_path}')"

        with open(full_path, "r", encoding="utf-8") as f:
            content = f.read()

        # Strip ONLY outer markdown fences — preserve exact leading indentation and whitespace
        cleaned_old = _clean_llm_markdown(exact_old_text)
        cleaned_new = _clean_llm_markdown(new_text)

        if not cleaned_old:
            return (
                f"❌ Empty exact_old_text for '{file_path}'. "
                "Re-read the file with read_file to get line-numbered context and retry."
            )

        match_count = content.count(cleaned_old)
        if match_count == 0:
            return (
                f"❌ Could not find exact_old_text in '{file_path}' (0 matches). "
                "Re-read the file with read_file (it returns line-numbered content) "
                "and copy the exact text including leading indentation."
            )

        if match_count > 1:
            return (
                f"❌ Ambiguous edit in '{file_path}': exact_old_text matched {match_count} locations. "
                "Include more surrounding context lines so the match is unique, then retry."
            )

        new_content = content.replace(cleaned_old, cleaned_new, 1)

        # AST Syntax Validation Guard
        if validate_syntax:
            is_valid, syntax_err = validate_syntax(file_path, new_content)
            if not is_valid:
                logger.warning(
                    f"[replace_in_file] AST Syntax check failed for {file_path!r}: {syntax_err}. "
                    "Edit rolled back (file untouched)."
                )
                return (
                    f"❌ AST Syntax validation failed: {syntax_err}.\n"
                    f"File '{file_path}' was NOT modified (change rolled back).\n"
                    "Please self-correct: check for missing closing tags, mismatched braces, or invalid syntax and retry."
                )

        with open(full_path, "w", encoding="utf-8") as f:
            f.write(new_content)

        _record_edited(file_path, repo_root=repo_root, edited_files=edited_files)
        logger.info(f"[replace_in_file] Surgical edit applied to {file_path!r} (AST verified)")
        return f"✅ Successfully replaced text in {file_path} (AST syntax verified)"

    except Exception as e:
        error_msg = f"❌ Error modifying file: {str(e)}"
        logger.error(f"[langchain_tools] {error_msg}")
        return error_msg


def _do_search_codebase(query: str, file_pattern: str = "*", repo_root: Optional[str] = None) -> str:
    try:
        abs_root = _get_repo_path(repo_root)
        matches = []

        for root, dirs, files in os.walk(abs_root):
            dirs[:] = [
                d for d in dirs
                if not d.startswith(".") and d not in ("node_modules", "__pycache__", ".next", "dist", "build")
            ]
            for filename in files:
                if not fnmatch.fnmatch(filename, file_pattern):
                    continue
                full_path = os.path.join(root, filename)
                rel_path = os.path.relpath(full_path, abs_root)
                try:
                    with open(full_path, "r", encoding="utf-8", errors="ignore") as fh:
                        for line_no, line in enumerate(fh, 1):
                            if query in line:
                                matches.append(f"{rel_path}:{line_no}: {line.rstrip()}")
                except Exception:
                    continue

        if not matches:
            return f"No matches found for '{query}' (pattern: {file_pattern})"

        logger.info(f"[search_codebase] {len(matches)} match(es) for {query!r}")
        result_lines = matches[:50]
        suffix = f"\n... ({len(matches) - 50} more results truncated)" if len(matches) > 50 else ""
        return "\n".join(result_lines) + suffix

    except Exception as exc:
        error_msg = f"❌ Error searching codebase: {exc}"
        logger.error(f"[langchain_tools] {error_msg}")
        return error_msg


# ---------------------------------------------------------------------------
# read_file
# ---------------------------------------------------------------------------

@tool(args_schema=ReadFileInput)
def read_file(filepath: str) -> str:
    """
    Read the full text content of a file inside the repository with line numbers (001: ...).

    Always call this tool BEFORE writing to any file so you have the current
    state of the code and exact indentation.
    """
    return _do_read_file(filepath)


# ---------------------------------------------------------------------------
# write_file
# ---------------------------------------------------------------------------

@tool(args_schema=WriteFileInput)
def write_file(filepath: str, content: str) -> str:
    """
    Overwrite a file in the repository with new code.

    Use this tool ONLY after you have:
      1. Read the current file with read_file.
      2. Generated the COMPLETE updated file content.
      3. Verified the code is syntactically correct.

    Do NOT write partial files — always provide the full file content.
    """
    return _do_write_file(filepath, content)


# ---------------------------------------------------------------------------
# list_directory
# ---------------------------------------------------------------------------

@tool(args_schema=ListDirectoryInput)
def list_directory(dirpath: str = ".") -> str:
    """
    List the files and subdirectories inside a repository directory.

    Use this tool when you need to discover what files exist before deciding
    which ones to read or modify.
    """
    return _do_list_directory(dirpath)


@tool(args_schema=ReplaceInFileInput)
def replace_in_file(file_path: str, exact_old_text: str, new_text: str) -> str:
    """
    Surgical edit tool: replaces a unique match of exact_old_text with new_text in the target file.
    PREFER this over write_file — only the changed lines are touched.
    """
    return _do_replace_in_file(file_path, exact_old_text, new_text)


# ---------------------------------------------------------------------------
# search_codebase
# ---------------------------------------------------------------------------

@tool(args_schema=SearchCodebaseInput)
def search_codebase(query: str, file_pattern: str = "*") -> str:
    """
    Search for a text string across all files in the repository.

    Use this when you need to find where a function, variable, or string
    is defined or used before making targeted edits.
    """
    return _do_search_codebase(query, file_pattern)


def build_tools(repo_root: str, edited_files: Optional[Set[str]] = None) -> list:
    """
    Factory returning worktree-scoped LangChain tools bound to `repo_root`
    and an optional `edited_files` tracking set (safe across worker threads).
    """
    abs_root = os.path.abspath(repo_root)

    def _rf(filepath: str) -> str:
        return _do_read_file(filepath, repo_root=abs_root)

    def _ld(dirpath: str = ".") -> str:
        return _do_list_directory(dirpath, repo_root=abs_root)

    def _sc(query: str, file_pattern: str = "*") -> str:
        return _do_search_codebase(query, file_pattern, repo_root=abs_root)

    def _rep(file_path: str, exact_old_text: str, new_text: str) -> str:
        return _do_replace_in_file(file_path, exact_old_text, new_text, repo_root=abs_root, edited_files=edited_files)

    return [
        StructuredTool.from_function(
            func=_rf,
            name="read_file",
            description="Read the full text content of a file inside the repository with line numbers (001: ...).",
            args_schema=ReadFileInput,
        ),
        StructuredTool.from_function(
            func=_ld,
            name="list_directory",
            description="List the files and subdirectories inside a repository directory.",
            args_schema=ListDirectoryInput,
        ),
        StructuredTool.from_function(
            func=_sc,
            name="search_codebase",
            description="Search for a text string across all files in the repository.",
            args_schema=SearchCodebaseInput,
        ),
        StructuredTool.from_function(
            func=_rep,
            name="replace_in_file",
            description="Surgical edit tool: replaces a unique match of exact_old_text with new_text in the target file.",
            args_schema=ReplaceInFileInput,
        ),
    ]


# ---------------------------------------------------------------------------
# Exported tool bundle
# ---------------------------------------------------------------------------

# Import this list directly into CodeAgentWithTools:
#   from utils.langchain_tools import ALL_TOOLS
ALL_TOOLS = [read_file, list_directory, search_codebase, replace_in_file]
