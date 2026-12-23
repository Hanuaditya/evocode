"""
backend/utils/signal_orchestrator.py

Autonomous V2 orchestrator for FeatureSignal jobs.
Runs as a FastAPI BackgroundTasks worker with its own SQLAlchemy session,
emitting AuditEvent rows at every lifecycle stage so GET /api/signals/{id}/stream
delivers live progress.

Pipeline:
  1. planning  — locate_target_files() + llm_router.call_with_fallback(purpose="coding")
                 If confidence_score < CONFIDENCE_AUTO_THRESHOLD or requires_human:
                   save strategy_guide, set status="assist_mode_blocked", stop (no PR).
  2. coding    — SandboxRunner.isolated_sandbox() ephemeral git worktree
               — CodeAgentWithTools(repo_root=worktree_path) with MAX_FIX_RETRIES retries
               — captures `git diff` into signal.diff_patch
               — records every attempt in V2FixAttempt
  3. verifying — SandboxRunner.run_tests(execution_dir=worktree_path) (uses npm run build
                 when no test script exists) + optional Before/After visual_verifier
  4. pr_ready  — real GitHubManager branch push + PR creation using repo.default_branch
"""

import os
import json
import logging
import subprocess
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from database import SessionLocal
from models import FeatureSignal, AuditEvent, V2FixAttempt
from llm_router import call_with_fallback
from utils.sandbox_runner import SandboxRunner
from utils.github_manager import GitHubManager
from utils.code_agent_with_tools import locate_target_files, CodeAgentWithTools
import visual_verifier

logger = logging.getLogger("signal_orchestrator")


def _emit_event(
    db: Session,
    signal: FeatureSignal,
    stage: str,
    event_type: str,
    payload: Optional[Dict[str, Any]] = None,
    status: Optional[str] = None,
    current_step: Optional[str] = None,
) -> None:
    """Persists an AuditEvent and optionally updates signal status/step immediately."""
    if status is not None:
        signal.status = status
    if current_step is not None:
        signal.current_step = current_step
    signal.last_heartbeat = datetime.utcnow()
    db.add(
        AuditEvent(
            signal_id=signal.id,
            stage=stage,
            event_type=event_type,
            payload_json=json.dumps(payload) if payload is not None else None,
        )
    )
    db.commit()


def _parse_plan_json(raw: str) -> Dict[str, Any]:
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start:end + 1]
    return json.loads(text)


def _capture_git_diff(worktree_path: str) -> str:
    """Captures `git diff` inside the active worktree (never modifies the repo)."""
    try:
        res = subprocess.run(
            ["git", "diff"],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        return res.stdout or ""
    except Exception as exc:
        logger.warning(f"[signal_orchestrator] git diff capture warning: {exc}")
        return ""


def _list_changed_files(worktree_path: str) -> List[str]:
    """Lists modified files tracked in the worktree via git diff --name-only."""
    try:
        res = subprocess.run(
            ["git", "diff", "--name-only"],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        files = [line.strip().replace("\\", "/") for line in (res.stdout or "").splitlines() if line.strip()]
        return files
    except Exception as exc:
        logger.warning(f"[signal_orchestrator] git diff --name-only warning: {exc}")
        return []


def _fail_signal(db: Session, signal: FeatureSignal, stage: str, reason: str) -> Dict[str, Any]:
    signal.error_message = reason
    _emit_event(
        db,
        signal,
        stage=stage,
        event_type="pipeline_failed",
        payload={"error": reason[:500]},
        status="failed",
        current_step="failed",
    )
    logger.error(f"[signal_orchestrator] Signal #{signal.id} failed ({stage}): {reason}")
    return {"success": False, "status": "failed", "error": reason}


def run_signal_orchestrator(signal_id: int) -> Dict[str, Any]:
    """
    Synchronous entry point for FastAPI BackgroundTasks.
    Manages its own SQLAlchemy SessionLocal() and guarantees closure in finally.
    """
    db = SessionLocal()
    started_at = time.time()
    try:
        signal = db.query(FeatureSignal).filter(FeatureSignal.id == signal_id).first()
        if not signal:
            logger.warning(f"[signal_orchestrator] Signal #{signal_id} not found — aborting.")
            return {"success": False, "error": f"Signal {signal_id} not found"}

        repo_path = os.getenv("REPO_PATH", "")
        if not repo_path or not os.path.isdir(repo_path):
            return _fail_signal(db, signal, "plan", f"REPO_PATH not configured or missing: {repo_path!r}")

        task_text = (signal.canonical_summary or signal.title or "").strip()
        if not task_text:
            return _fail_signal(db, signal, "plan", "Signal has no title or canonical_summary.")

        # ── Stage 1: Planning ────────────────────────────────────────────
        _emit_event(
            db,
            signal,
            stage="plan",
            event_type="planning_started",
            payload={"signal_id": signal.id, "route_path": signal.route_path},
            status="planning",
            current_step="planning",
        )

        located = locate_target_files(task_text, repo_path)
        primary_files = located.get("primary_files", [])
        related_files = located.get("related_files", [])
        primary_file = primary_files[0] if primary_files else os.getenv("TARGET_FILE_PATH", "app/page.js")

        _emit_event(
            db,
            signal,
            stage="plan",
            event_type="files_located",
            payload={
                "primary_files": primary_files,
                "related_files": related_files,
                "reason": located.get("reason", ""),
            },
        )

        existing_plan = f"\n\nEXISTING PLAN DRAFT:\n{signal.plan_markdown}" if signal.plan_markdown else ""
        planning_prompt = (
            "You are a senior software engineer planning an autonomous, minimal code change.\n\n"
            f"FEATURE SIGNAL TITLE: {signal.title}\n"
            f"REQUIREMENT:\n{task_text}\n"
            f"ROUTE: {signal.route_path or '/'}\n"
            f"PRIMARY FILES: {', '.join(primary_files) or primary_file}\n"
            f"RELATED FILES: {', '.join(related_files) or 'none'}"
            f"{existing_plan}\n\n"
            "Return ONLY a valid raw JSON object (no markdown fencing) with exact keys:\n"
            '- "plan_markdown": Detailed Markdown plan (Summary, Files to Modify, Step-by-Step Instructions).\n'
            '- "confidence_score": Integer 0-100 (90+ simple text/CSS, 70-89 component/state, <70 risky multi-file/API/logic).\n'
            '- "requires_human": Boolean (true if confidence_score < 70).'
        )

        try:
            raw_plan = call_with_fallback(
                prompt=planning_prompt,
                purpose="coding",
                temperature=0.2,
            )
            plan_data = _parse_plan_json(raw_plan)
            confidence_score = int(plan_data.get("confidence_score", 0))
            requires_human = bool(plan_data.get("requires_human", confidence_score < 70))
            plan_markdown = str(plan_data.get("plan_markdown") or plan_data.get("implementation_plan") or "").strip()
            if not plan_markdown:
                raise ValueError("LLM returned empty plan_markdown")
        except Exception as exc:
            logger.error(f"[signal_orchestrator] Planning LLM failed for signal #{signal.id}: {exc}")
            plan_markdown = (
                f"# Strategy Guide for Signal #{signal.id}\n\n"
                f"Automated planning failed and requires manual review.\n\n"
                f"## Error\n`{exc}`\n\n"
                f"## Requirement\n{task_text}\n\n"
                f"## Located Files\n- Primary: {', '.join(primary_files) or primary_file}\n"
            )
            confidence_score = 0
            requires_human = True

        signal.plan_markdown = plan_markdown
        signal.confidence_score = confidence_score
        signal.requires_human = requires_human
        threshold = int(os.getenv("CONFIDENCE_AUTO_THRESHOLD", "70"))

        _emit_event(
            db,
            signal,
            stage="plan",
            event_type="plan_generated",
            payload={
                "confidence_score": confidence_score,
                "requires_human": requires_human,
                "threshold": threshold,
                "primary_file": primary_file,
            },
        )

        if confidence_score < threshold or requires_human:
            signal.strategy_guide = plan_markdown
            _emit_event(
                db,
                signal,
                stage="plan",
                event_type="assist_mode_blocked",
                payload={"confidence_score": confidence_score, "threshold": threshold},
                status="assist_mode_blocked",
                current_step="assist_mode_blocked",
            )
            logger.info(
                f"[signal_orchestrator] Signal #{signal.id} routed to assist_mode_blocked "
                f"(confidence={confidence_score} < {threshold} or requires_human={requires_human})"
            )
            return {
                "success": True,
                "status": "assist_mode_blocked",
                "confidence_score": confidence_score,
            }

        # ── Stage 2: Coding + Verification inside ephemeral git worktree ─
        sandbox = SandboxRunner(project_root_path=repo_path)
        max_retries = int(os.getenv("MAX_FIX_RETRIES", "3"))
        enable_visual = os.getenv("ENABLE_VISUAL_VERIFIER", "false").lower() == "true"

        with sandbox.isolated_sandbox(signal_id=signal.id, delete_on_failure=True) as wt_info:
            worktree_path = wt_info["worktree_path"]
            branch_name = wt_info["branch_name"]
            signal.branch_name = branch_name

            _emit_event(
                db,
                signal,
                stage="code",
                event_type="worktree_created",
                payload={"branch_name": branch_name},
                status="coding",
                current_step="coding",
            )

            agent = CodeAgentWithTools(repo_root=worktree_path)
            error_context = ""
            last_error = ""
            changed_files: List[str] = []
            verified = False

            for attempt_num in range(1, max_retries + 1):
                _emit_event(
                    db,
                    signal,
                    stage="code",
                    event_type="coding_attempt_started",
                    payload={"attempt": attempt_num, "max_retries": max_retries, "primary_file": primary_file},
                    status="coding",
                    current_step=f"coding_attempt_{attempt_num}",
                )

                bug_desc = task_text
                if error_context:
                    bug_desc += f"\n\nPREVIOUS ATTEMPT FAILED:\n{error_context}"

                agent_res = agent.fix_with_fallback(
                    bug_description=bug_desc,
                    target_file_path=primary_file,
                    build_plan=plan_markdown,
                )

                diff_text = _capture_git_diff(worktree_path)
                signal.diff_patch = diff_text
                changed_files = _list_changed_files(worktree_path)
                if not changed_files:
                    changed_files = list(agent_res.get("edited_files", []))

                ast_passed = bool(agent_res.get("success"))

                _emit_event(
                    db,
                    signal,
                    stage="test",
                    event_type="verification_started",
                    payload={
                        "attempt": attempt_num,
                        "ast_passed": ast_passed,
                        "changed_files": changed_files,
                    },
                    status="verifying",
                    current_step=f"verifying_attempt_{attempt_num}",
                )

                if not ast_passed or not changed_files:
                    verify_res = {
                        "passed": False,
                        "mode": "test",
                        "output": "",
                        "error": agent_res.get("error") or "Agent did not modify any files.",
                    }
                    tests_passed = False
                else:
                    verify_res = sandbox.run_tests(execution_dir=worktree_path)
                    tests_passed = bool(verify_res.get("passed"))

                # Visual Verification (optional, when ENABLE_VISUAL_VERIFIER=true)
                visual_passed = True
                visual_note = ""
                if enable_visual and ast_passed and tests_passed:
                    verdict = visual_verifier.judge_visual_diff(
                        user_request=task_text,
                        before_img_path=signal.before_img_path,
                        after_img_path=signal.after_img_path or "",
                        console_errors=[],
                    )
                    signal.visual_verdict = json.dumps(verdict)
                    visual_passed = bool(verdict.get("passed"))
                    visual_note = str(verdict.get("critique", ""))
                    _emit_event(
                        db,
                        signal,
                        stage="visual",
                        event_type="visual_verdict",
                        payload=verdict,
                    )

                attempt_error = None
                if not (ast_passed and tests_passed and visual_passed):
                    parts = []
                    if not ast_passed:
                        parts.append(f"Coding failed: {agent_res.get('error')}")
                    elif not changed_files:
                        parts.append("No files were changed.")
                    if ast_passed and not tests_passed:
                        parts.append(f"Verification ({verify_res.get('mode', 'test')}) failed: {verify_res.get('error') or verify_res.get('output', '')[:800]}")
                    if not visual_passed:
                        parts.append(f"Visual verification failed: {visual_note}")
                    attempt_error = " | ".join(p for p in parts if p)
                    last_error = attempt_error

                db.add(
                    V2FixAttempt(
                        signal_id=signal.id,
                        attempt_number=attempt_num,
                        ast_passed=ast_passed,
                        tests_passed=tests_passed,
                        visual_passed=visual_passed,
                        error_log=(attempt_error or "")[:5000] if attempt_error else None,
                    )
                )
                db.commit()

                if ast_passed and tests_passed and visual_passed and changed_files:
                    _emit_event(
                        db,
                        signal,
                        stage="test",
                        event_type="verification_passed",
                        payload={
                            "attempt": attempt_num,
                            "mode": verify_res.get("mode", "test"),
                            "changed_files": changed_files,
                        },
                    )
                    verified = True
                    break

                _emit_event(
                    db,
                    signal,
                    stage="test",
                    event_type="attempt_failed",
                    payload={"attempt": attempt_num, "error": (attempt_error or "")[:500]},
                )
                error_context = (attempt_error or "")[:2000]

            if not verified:
                return _fail_signal(
                    db,
                    signal,
                    "test",
                    f"Failed after {max_retries} attempt(s): {last_error}",
                )

            # ── Stage 3: Push changed files & open real GitHub PR ────────
            _emit_event(
                db,
                signal,
                stage="pr",
                event_type="pr_creation_started",
                payload={"branch_name": branch_name, "changed_files": changed_files},
                current_step="pr_creation",
            )

            gh_token = os.getenv("GITHUB_TOKEN", "")
            gh_owner = os.getenv("REPO_OWNER", "")
            gh_name = os.getenv("REPO_NAME", "")
            if not (gh_token and gh_owner and gh_name):
                return _fail_signal(db, signal, "pr", "Missing GITHUB_TOKEN, REPO_OWNER, or REPO_NAME.")

            gh = GitHubManager(gh_token, gh_owner, gh_name)
            auth_res = gh.authenticate()
            if not auth_res.get("success"):
                return _fail_signal(db, signal, "pr", f"GitHub auth failed: {auth_res.get('error')}")

            default_branch = gh.repo.default_branch if gh.repo else "master"

            b_res = gh.create_branch(default_branch, branch_name)
            if not b_res.get("success"):
                return _fail_signal(db, signal, "pr", f"Branch creation failed: {b_res.get('error')}")

            for rel_path in changed_files:
                full_path = os.path.join(worktree_path, rel_path)
                if not os.path.isfile(full_path):
                    return _fail_signal(db, signal, "pr", f"Changed file missing in worktree: {rel_path}")
                with open(full_path, "r", encoding="utf-8") as fh:
                    new_content = fh.read()
                u_res = gh.update_file(
                    branch_name=branch_name,
                    file_path=rel_path,
                    new_content=new_content,
                    commit_message=f"EvoCode: signal #{signal.id} — {rel_path}",
                )
                if not u_res.get("success"):
                    return _fail_signal(db, signal, "pr", f"Failed to push {rel_path}: {u_res.get('error')}")

            pr_body = (
                f"## Summary\n{task_text}\n\n"
                f"## Files modified\n"
                + "\n".join(f"- `{f}`" for f in changed_files)
                + f"\n\n## Confidence\n{signal.confidence_score}%\n\n---\n*Generated autonomously by EvoCode V2*"
            )
            pr_res = gh.create_pull_request(
                head_branch=branch_name,
                base_branch=default_branch,
                title=f"EvoCode: {signal.title}",
                body=pr_body,
            )
            if not pr_res.get("success"):
                return _fail_signal(db, signal, "pr", f"PR creation failed: {pr_res.get('error')}")

            pr_data = pr_res.get("data", {})
            signal.github_pr_number = pr_data.get("pr_number")
            signal.github_pr_url = pr_data.get("pr_url")
            signal.branch_name = branch_name
            signal.error_message = None
            signal.latency_ms = int((time.time() - started_at) * 1000)

            _emit_event(
                db,
                signal,
                stage="pr",
                event_type="pr_created",
                payload={
                    "pr_url": signal.github_pr_url,
                    "pr_number": signal.github_pr_number,
                    "branch_name": branch_name,
                    "default_branch": default_branch,
                },
                status="pr_ready",
                current_step="pr_ready",
            )
            logger.info(f"[signal_orchestrator] Signal #{signal.id} PR ready: {signal.github_pr_url}")
            return {
                "success": True,
                "status": "pr_ready",
                "pr_url": signal.github_pr_url,
                "pr_number": signal.github_pr_number,
                "branch_name": branch_name,
            }

    except Exception as exc:
        logger.exception(f"[signal_orchestrator] Unhandled crash for signal #{signal_id}: {exc}")
        try:
            db.rollback()
            sig = db.query(FeatureSignal).filter(FeatureSignal.id == signal_id).first()
            if sig:
                return _fail_signal(db, sig, "pipeline", str(exc))
        except Exception:
            pass
        return {"success": False, "status": "failed", "error": str(exc)}
    finally:
        db.close()
