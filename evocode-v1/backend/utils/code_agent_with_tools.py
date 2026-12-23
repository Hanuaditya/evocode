"""
backend/utils/code_agent_with_tools.py

Agentic code fixer that uses LangGraph's create_react_agent (the modern
replacement for the deprecated AgentExecutor + create_tool_calling_agent).

The agent reads project files before writing — eliminating hallucinations.
Provides both sync and async streaming execution paths.
"""

import os
import re
import json
import logging
import threading
from typing import Any, Dict, Optional, List, Set

from langchain_core.messages import HumanMessage
from langgraph.prebuilt import create_react_agent

from llm_router import get_coding_llm, call_with_fallback
from context_engine import build_compact_repo_index, validate_syntax
from utils.streaming_callback import StreamingCallbackHandler
from utils.langchain_tools import (
    ALL_TOOLS,
    build_tools,
    set_active_repo_root,
    track_edited_files,
    _clean_llm_markdown,
    _safe_resolve,
)

logger = logging.getLogger(__name__)


def locate_target_files(request_text: str, repo_path: str) -> Dict[str, Any]:
    """
    Stage-1 lightweight file locator using the compact AST repo index
    and the triage LLM (gemini-3.5-flash-lite by default).
    Filters out any hallucinated paths that do not exist under `repo_path`.
    """
    abs_root = os.path.abspath(repo_path)
    if not os.path.isdir(abs_root):
        return {"primary_files": [], "related_files": [], "reason": f"Repo path not found: {repo_path}"}

    repo_index = build_compact_repo_index(abs_root)
    system_prompt = (
        "You are a precise codebase file locator. Given a user request and a compact AST repo index, "
        "identify ONLY existing files from the index that need to be modified or inspected. "
        "Return ONLY valid raw JSON with no markdown fencing and exact keys: "
        '{"primary_files": [...], "related_files": [...], "reason": "..."}.'
    )
    prompt = (
        f"REQUEST:\n{request_text}\n\n"
        f"REPO INDEX:\n{repo_index}\n\n"
        "Return the JSON object identifying primary_files (files to edit) and related_files "
        "(supporting files to inspect). Use exact relative paths from the index only."
    )

    try:
        raw = call_with_fallback(
            prompt=prompt,
            system_prompt=system_prompt,
            purpose="triage",
            temperature=0.0,
        ).strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
        # Extract JSON object if surrounded by stray prose
        json_start = raw.find("{")
        json_end = raw.rfind("}")
        if json_start != -1 and json_end != -1 and json_end > json_start:
            raw = raw[json_start:json_end + 1]
        data = json.loads(raw)
    except Exception as exc:
        logger.warning(f"[locate_target_files] Locator LLM failed: {exc}")
        return {"primary_files": [], "related_files": [], "reason": f"Locator failed: {exc}"}

    def _validate_paths(items: Any) -> List[str]:
        if not isinstance(items, list):
            return []
        valid: List[str] = []
        for item in items:
            if not isinstance(item, str):
                continue
            rel = item.strip().replace("\\", "/")
            if rel.startswith("./"):
                rel = rel[2:]
            rel = rel.lstrip("/")
            if not rel:
                continue
            full = os.path.abspath(os.path.join(abs_root, rel))
            if not (full.startswith(abs_root + os.sep) and os.path.isfile(full)):
                logger.warning(f"[locate_target_files] Filtered out non-existent/hallucinated path: {item!r}")
                continue
            if rel not in valid:
                valid.append(rel)
        return valid

    return {
        "primary_files": _validate_paths(data.get("primary_files", [])),
        "related_files": _validate_paths(data.get("related_files", [])),
        "reason": str(data.get("reason", "")),
    }

# ---------------------------------------------------------------------------
# System prompt
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = """You are a senior software engineer executing a SURGICAL code change task.

You have access to filesystem tools: read_file, list_directory, search_codebase, replace_in_file.

WORKFLOW:
1. ALWAYS read the target file first with read_file before making any edits.
2. Read any related files if needed (imports, shared components, config).
3. Identify the EXACT lines to change. Do NOT regenerate the whole file.
4. Use replace_in_file to apply the surgical change. This is the ONLY edit tool available.
5. Confirm ONLY what you changed and why.

CRITICAL INSTRUCTIONS FOR SURGICAL FIXES:
- You MUST use replace_in_file for ALL edits. write_file does NOT exist. Do not attempt to use it.
- PREFER THE replace_in_file TOOL. Find the specific block of code that is broken, and use replace_in_file to swap it out.
- You are performing a SURGICAL FIX. You are STRICTLY FORBIDDEN from modifying unrelated logic, BUT you MUST update surrounding layout or structural classes (like grid columns or flex containers) if they need to be adjusted to gracefully accommodate your requested change.
- PRESERVE ALL EXISTING FORMATTING. Do not drop hyphens, change quotes, alter indentations, or reformat code in the rest of the file.
- Double-check your output against the original file provided. Collateral damage to unrelated code is considered a critical system failure.
- Do NOT hallucinate file contents — always read first.
- Do NOT remove comments, tests, or unrelated logic.
- If a file doesn't exist, say so and stop — never invent a path.
"""


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------

# (prompt is now a method on the class — see create_prompt below)


# ---------------------------------------------------------------------------
# Main class
# ---------------------------------------------------------------------------

class CodeAgentWithTools:
    """
    Agentic code fixer powered by LangGraph's create_react_agent.

    Provides:
      - fix_with_context()           — synchronous single-shot execution
      - fix_with_context_streaming() — async streaming via astream_events()
    """

    # ------------------------------------------------------------------
    # Safeguard limits (equivalent to AgentExecutor.max_iterations /
    # max_execution_time).  Adjust here to tune quota vs. thoroughness.
    # ------------------------------------------------------------------
    MAX_ITERATIONS     = 15  # LangGraph recursion_limit: max tool-call round-trips
    MAX_EXECUTION_TIME = 90  # Wall-clock seconds before thread is abandoned

    def __init__(self, repo_root: Optional[str] = None) -> None:
        self.repo_root = os.path.abspath(repo_root) if repo_root else None
        self.model = get_coding_llm(temperature=0.0)

        # Default LangGraph agent (per-run calls rebuild tools bound to active worktree)
        self._agent = create_react_agent(
            model=self.model,
            tools=build_tools(self.repo_root) if self.repo_root else ALL_TOOLS,
            prompt=_SYSTEM_PROMPT,
        )

        logger.info(
            f"[CodeAgentWithTools] Initialized with {getattr(self.model, 'model', 'llm')} + langgraph "
            f"(max_iterations={self.MAX_ITERATIONS}, timeout={self.MAX_EXECUTION_TIME}s, repo_root={self.repo_root or 'env'})"
        )

    def _effective_repo_root(self) -> str:
        return self.repo_root or os.path.abspath(os.getenv("REPO_PATH", "."))

    # ------------------------------------------------------------------
    # Prompt builder
    # ------------------------------------------------------------------

    def create_prompt(
        self,
        bug_description: str,
        target_file_path: str,
        build_plan: Optional[str] = None,
        repo_index: Optional[str] = None,
        located_files: Optional[Dict[str, Any]] = None,
    ) -> str:
        plan_section = f"\nPlan:\n{build_plan}\n" if build_plan else ""
        located_section = ""
        if located_files:
            pf = ", ".join(located_files.get("primary_files", [])) or target_file_path
            rf = ", ".join(located_files.get("related_files", [])) or "none"
            reason = located_files.get("reason", "")
            located_section = (
                f"\nLocated Target Files:\n"
                f"- Primary files: {pf}\n"
                f"- Related files: {rf}\n"
                + (f"- Reason: {reason}\n" if reason else "")
            )
        index_section = f"\nCompact AST Repo Index:\n{repo_index}\n" if repo_index else ""
        return f"""Fix this task: {bug_description}

Primary Target File: {target_file_path}
{located_section}{plan_section}{index_section}
INSTRUCTIONS:
1. Read the primary target file with read_file (returns 001: ... line numbers).
2. Read related files if needed (e.g. components, layout, config).
3. Find the EXACT unique block of text to replace.
4. Use replace_in_file with exact old/new text preserving exact leading indentation.
5. If related files also need corresponding adjustments (like props, button handlers, or imports), use replace_in_file on them too.
6. Be precise - match exact whitespace and formatting.

Tools available:
- read_file(filepath)
- list_directory(dirpath)
- search_codebase(query, file_pattern)
- replace_in_file(file_path, exact_old_text, new_text)

DO NOT regenerate entire files. Only replace what needs changing.
"""

    def fix_with_context(
        self,
        bug_description: str,
        target_file_path: str,
        build_plan: Optional[str] = None,
        repo_index: Optional[str] = None,
        located_files: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Synchronous agent run with hard limits, worktree-scoped tools, and
        deterministic edited-file tracking.
        """
        effective_root = self._effective_repo_root()
        if repo_index is None and os.path.isdir(effective_root):
            repo_index = build_compact_repo_index(effective_root)
        prompt = self.create_prompt(
            bug_description,
            target_file_path,
            build_plan=build_plan,
            repo_index=repo_index,
            located_files=located_files,
        )

        edited_files: Set[str] = set()
        scoped_tools = build_tools(effective_root, edited_files=edited_files)
        scoped_agent = create_react_agent(
            model=self.model,
            tools=scoped_tools,
            prompt=_SYSTEM_PROMPT,
        )

        outcome: Dict[str, Any] = {}
        exc_holder: list = []

        def _invoke() -> None:
            try:
                with set_active_repo_root(effective_root), track_edited_files() as ctx_edited:
                    result = scoped_agent.invoke(
                        {"messages": [HumanMessage(content=prompt)]},
                        config={"recursion_limit": self.MAX_ITERATIONS},
                    )
                    edited_files.update(ctx_edited)

                final_output = ""
                if "messages" in result and result["messages"]:
                    raw_content = result["messages"][-1].content
                    if isinstance(raw_content, list):
                        final_output = "".join([p.get("text", "") if isinstance(p, dict) else str(p) for p in raw_content])
                    else:
                        final_output = str(raw_content) if raw_content else str(result["messages"][-1])

                logger.info(
                    f"[CodeAgentWithTools] fix_with_context complete. "
                    f"Output length: {len(final_output)}, edited_files={sorted(edited_files)}"
                )
                outcome["result"] = {
                    "success": True,
                    "output": final_output,
                    "error": None,
                    "edited_files": sorted(edited_files),
                }
            except Exception as exc:
                exc_holder.append(exc)

        worker = threading.Thread(target=_invoke, daemon=True)
        worker.start()
        worker.join(timeout=self.MAX_EXECUTION_TIME)

        if worker.is_alive():
            logger.error(
                f"[CodeAgentWithTools] ⏱ Agent timed out after {self.MAX_EXECUTION_TIME}s "
                f"— aborting tool-based attempt."
            )
            return {
                "success": False,
                "output": "",
                "error": f"Agent timed out after {self.MAX_EXECUTION_TIME}s",
                "edited_files": sorted(edited_files),
            }

        if exc_holder:
            err = exc_holder[0]
            logger.error(f"[CodeAgentWithTools] fix_with_context error: {err}")
            return {
                "success": False,
                "output": "",
                "error": str(err),
                "edited_files": sorted(edited_files),
            }

        return outcome.get(
            "result",
            {"success": False, "output": "", "error": "No result captured", "edited_files": sorted(edited_files)},
        )

    # ------------------------------------------------------------------
    # Fallback execution (direct LLM when tools malfunction)
    # ------------------------------------------------------------------

    def fix_with_fallback(
        self,
        bug_description: str,
        target_file_path: str,
        build_plan: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Runs two-stage localization + ReAct tool-based fix first.
        Success is determined strictly from the edited-files tracker (not LLM prose).
        Falls back to direct generation with AST validation before writing.
        """
        effective_root = self._effective_repo_root()
        repo_index = build_compact_repo_index(effective_root) if os.path.isdir(effective_root) else None
        located = locate_target_files(bug_description, effective_root) if os.path.isdir(effective_root) else None
        if located and located.get("primary_files") and not target_file_path:
            target_file_path = located["primary_files"][0]

        logger.info(f"[CodeAgentWithTools] 🔧 Attempting tool-based fix for {target_file_path}")

        # ── Attempt 1: ReAct agent with tools ────────────────────────────
        try:
            result = self.fix_with_context(
                bug_description,
                target_file_path,
                build_plan=build_plan,
                repo_index=repo_index,
                located_files=located,
            )
            out_str = str(result.get("output", ""))
            edited_files = result.get("edited_files", [])

            if result.get("success") and edited_files:
                logger.info(f"[CodeAgentWithTools] ✅ Tool-based fix succeeded — edited {edited_files}")
                return {
                    "success": True,
                    "method": "tools",
                    "output": out_str,
                    "edited_files": edited_files,
                    "error": None,
                }

            logger.warning(
                "[CodeAgentWithTools] ⚠️ Agent ran but no file edits were recorded by tracker. "
                f"Output: {out_str[:200]}"
            )
        except Exception as exc:
            logger.warning(f"[CodeAgentWithTools] ⚠️ Tool-based fix raised: {exc}")

        # ── Attempt 2: Direct LLM generation fallback ─────────────────────
        logger.info("[CodeAgentWithTools] 🔄 Falling back to direct code generation")
        try:
            file_full_path, err = _safe_resolve(target_file_path, repo_root=effective_root)
            if err:
                return {"success": False, "method": "direct", "output": "", "error": err}

            with open(file_full_path, "r", encoding="utf-8") as fh:
                current_content = fh.read()

            direct_prompt = (
                f"You are a senior software engineer performing a SURGICAL code fix.\n\n"
                f"TASK: {bug_description}\n\n"
                f"CURRENT FILE ({target_file_path}):\n"
                f"```\n{current_content}\n```\n\n"
                f"CRITICAL INSTRUCTIONS FOR SURGICAL FIXES:\n"
                f"- You are performing a SURGICAL FIX. You must return the entire file content, but you are STRICTLY FORBIDDEN from modifying any lines of code, CSS classes, variables, or logic that are not directly related to the requested bug fix.\n"
                f"- PRESERVE ALL EXISTING FORMATTING. Do not drop hyphens, change quotes, alter indentations, or reformat code in the rest of the file. (e.g., If a Tailwind class is `grid-cols-1`, it MUST remain exactly `grid-cols-1`).\n"
                f"- Double-check your output against the original file provided. Collateral damage to unrelated code is considered a critical system failure. Return ONLY the raw code, with no markdown code block wrappers."
            )
            if build_plan:
                direct_prompt += f"\n\nBUILD PLAN (for context only — do not deviate from SURGICAL RULES):\n{build_plan}"

            response = self.model.invoke([HumanMessage(content=direct_prompt)])
            if isinstance(response.content, list):
                raw_output = "".join([p.get("text", "") if isinstance(p, dict) else str(p) for p in response.content])
            else:
                raw_output = str(response.content)

            code_match = re.search(r"```[a-zA-Z0-9_-]*\r?\n([\s\S]*?)\r?\n```", raw_output)
            new_content = code_match.group(1) if code_match else _clean_llm_markdown(raw_output)

            if not new_content.strip():
                return {
                    "success": False,
                    "method": "direct",
                    "output": "",
                    "error": "Direct generation returned empty content",
                }

            # AST Syntax Validation BEFORE writing to disk
            is_valid, syntax_err = validate_syntax(target_file_path, new_content)
            if not is_valid:
                logger.error(f"[CodeAgentWithTools] ❌ Direct fallback rejected due to syntax error: {syntax_err}")
                return {
                    "success": False,
                    "method": "direct",
                    "output": "",
                    "error": f"Direct fallback syntax validation failed: {syntax_err}",
                }

            with open(file_full_path, "w", encoding="utf-8") as fh:
                fh.write(new_content)

            byte_count = len(new_content.encode("utf-8"))
            logger.info(
                f"[CodeAgentWithTools] ✅ Direct fallback wrote {byte_count:,} bytes "
                f"to {target_file_path!r} (AST verified)"
            )
            return {
                "success": True,
                "method": "direct",
                "output": f"✅ Successfully wrote {len(new_content):,} chars ({byte_count:,} bytes) to '{target_file_path}' (AST verified)",
                "edited_files": [target_file_path.replace("\\", "/")],
                "error": None,
            }

        except Exception as exc:
            logger.error(f"[CodeAgentWithTools] ❌ Direct fallback error: {exc}")
            return {"success": False, "method": "direct", "output": "", "error": str(exc)}

    # ------------------------------------------------------------------
    # Async streaming execution
    # ------------------------------------------------------------------

    async def fix_with_context_streaming(
        self,
        bug_description: str,
        target_file_path: str,
        build_plan: Optional[str],
        callback_handler: StreamingCallbackHandler,
    ) -> Dict[str, Any]:
        """
        Async agent run that streams every lifecycle event through the provided
        callback_handler into its asyncio.Queue, enabling SSE real-time delivery.
        """
        effective_root = self._effective_repo_root()
        repo_index = build_compact_repo_index(effective_root) if os.path.isdir(effective_root) else None
        located = locate_target_files(bug_description, effective_root) if os.path.isdir(effective_root) else None
        prompt = self.create_prompt(
            bug_description,
            target_file_path,
            build_plan=build_plan,
            repo_index=repo_index,
            located_files=located,
        )
        edited_files: Set[str] = set()
        scoped_agent = create_react_agent(
            model=self.model,
            tools=build_tools(effective_root, edited_files=edited_files),
            prompt=_SYSTEM_PROMPT,
        )
        final_output = ""

        try:
            with set_active_repo_root(effective_root), track_edited_files() as ctx_edited:
                async for event in scoped_agent.astream_events(
                    {"messages": [HumanMessage(content=prompt)]},
                    version="v2",
                    config={"callbacks": [callback_handler], "recursion_limit": self.MAX_ITERATIONS},
                ):
                    kind = event.get("event", "")

                    if kind == "on_chain_end":
                        data = event.get("data", {})
                        output_val = data.get("output", {})
                        if isinstance(output_val, dict):
                            msgs = output_val.get("messages", [])
                            if msgs:
                                raw_c = msgs[-1].content
                                if isinstance(raw_c, list):
                                    final_output = "".join([p.get("text", "") if isinstance(p, dict) else str(p) for p in raw_c])
                                else:
                                    final_output = str(raw_c)
                        elif isinstance(output_val, list):
                            final_output = "".join([p.get("text", "") if isinstance(p, dict) else str(p) for p in output_val])
                        elif isinstance(output_val, str):
                            final_output = output_val

                    elif kind == "on_chat_model_stream":
                        chunk = event.get("data", {}).get("chunk")
                        if chunk and hasattr(chunk, "content") and chunk.content:
                            await callback_handler.queue.put(
                                {"type": "token", "data": chunk.content}
                            )
                edited_files.update(ctx_edited)

            logger.info("[CodeAgentWithTools] fix_with_context_streaming complete")
            return {"success": True, "output": final_output, "edited_files": sorted(edited_files), "error": None}

        except Exception as exc:
            logger.error(f"[CodeAgentWithTools] fix_with_context_streaming error: {exc}")
            try:
                await callback_handler.queue.put(
                    {"type": "error", "message": f"❌ Agent execution failed: {exc}"}
                )
                await callback_handler.queue.put(
                    {"type": "done", "message": "Stream closed due to error."}
                )
            except Exception:
                pass
            return {"success": False, "output": "", "error": str(exc)}
