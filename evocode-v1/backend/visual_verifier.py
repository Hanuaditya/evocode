"""
backend/visual_verifier.py

Playwright + Gemini Vision Judge for EvoCode V2.

Features:
- Ephemeral server boot (next start on a dedicated ephemeral port)
- Playwright headless Chromium capture (1280x800) + console error / page error recording
- Gemini Multimodal Vision Judge: compares Before and After screenshots against user intent
- Graceful fallback if headless browser is not available.
"""

import os
import re
import json
import time
import base64
import logging
import subprocess
from typing import Optional, List, Dict, Any

try:
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False

from llm_router import get_coding_llm

logger = logging.getLogger("visual_verifier")


def capture_route_screenshot(
    url: str,
    output_path: str,
    viewport: tuple = (1280, 800),
    timeout_ms: int = 15000
) -> Dict[str, Any]:
    """
    Launches headless Playwright Chromium to navigate to `url`,
    collects console errors and unhandled exceptions, and writes a PNG screenshot to `output_path`.
    """
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    console_errors: List[str] = []

    if not PLAYWRIGHT_AVAILABLE:
        logger.warning("[visual_verifier] Playwright is not installed. Generating mock screenshot.")
        _generate_placeholder_png(output_path)
        return {
            "success": True,
            "screenshot_path": output_path,
            "console_errors": [],
            "note": "Playwright unavailable, placeholder generated"
        }

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": viewport[0], "height": viewport[1]})
            page = context.new_page()

            # Listen for console errors
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on("pageerror", lambda exc: console_errors.append(str(exc)))

            logger.info(f"[visual_verifier] Navigating to {url}...")
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            time.sleep(1.0)  # brief stabilization for animations

            page.screenshot(path=output_path, full_page=False)
            browser.close()

            logger.info(f"[visual_verifier] Screenshot saved to {output_path}")
            return {
                "success": True,
                "screenshot_path": output_path,
                "console_errors": console_errors,
            }

    except Exception as e:
        logger.error(f"[visual_verifier] Screenshot capture failed: {e}")
        _generate_placeholder_png(output_path)
        return {
            "success": False,
            "screenshot_path": output_path,
            "console_errors": [str(e)],
            "error": str(e)
        }


def judge_visual_diff(
    user_request: str,
    before_img_path: Optional[str],
    after_img_path: str,
    console_errors: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Evaluates Before and After visual artifacts against the user request using Gemini Vision.
    If console errors are present, immediately fails with structured critique.
    """
    console_errors = console_errors or []

    # 1. Hard fail on console errors
    if console_errors:
        critique = f"Console errors detected on page: {'; '.join(console_errors[:3])}"
        logger.warning(f"[visual_verifier] Visual verdict: FAILED due to console errors: {critique}")
        return {
            "passed": False,
            "status": "failed",
            "critique": critique,
            "confidence": 30,
            "console_errors": console_errors
        }

    # 2. Check if visual verifier is disabled
    enable_verifier = os.getenv("ENABLE_VISUAL_VERIFIER", "false").lower() == "true"
    if not enable_verifier:
        return {
            "passed": True,
            "status": "skipped",
            "critique": "Visual verifier disabled via ENABLE_VISUAL_VERIFIER=false.",
            "confidence": None,
            "console_errors": []
        }

    if not after_img_path or not os.path.isfile(after_img_path):
        return {
            "passed": False,
            "status": "error",
            "critique": f"Visual verifier error: AFTER screenshot not found at '{after_img_path}'.",
            "confidence": 0,
            "console_errors": []
        }

    # 3. Gemini Vision Multimodal Judge (Before + After when both exist)
    try:
        llm = get_coding_llm(temperature=0.0)

        has_before = bool(before_img_path and os.path.isfile(before_img_path))
        if has_before:
            with open(before_img_path, "rb") as f:
                before_b64 = base64.b64encode(f.read()).decode("utf-8")
        with open(after_img_path, "rb") as f:
            after_b64 = base64.b64encode(f.read()).decode("utf-8")

        comparison_instruction = (
            "Compare the BEFORE screenshot and the AFTER screenshot."
            if has_before
            else "Inspect the rendered AFTER screenshot."
        )
        prompt = f"""You are an automated visual QA judge evaluating whether a code change fulfilled a user request.

User Request:
<user_comment>
{user_request}
</user_comment>

{comparison_instruction}
Check:
1. Did the requested UI change take effect cleanly?
2. Are there obvious visual defects, overlapping text, cut-off buttons, or broken alignment?

Respond strictly in valid JSON format:
{{
  "passed": true or false,
  "critique": "A concise 1-2 sentence explanation of whether the visual change satisfies the request",
  "confidence": 85
}}"""

        from langchain_core.messages import HumanMessage
        content_blocks: List[Dict[str, Any]] = [{"type": "text", "text": prompt}]
        if has_before:
            content_blocks.append({"type": "text", "text": "BEFORE screenshot"})
            content_blocks.append({
                "type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{before_b64}"}
            })
        content_blocks.append({"type": "text", "text": "AFTER screenshot"})
        content_blocks.append({
            "type": "image_url",
            "image_url": {"url": f"data:image/png;base64,{after_b64}"}
        })

        resp = llm.invoke([HumanMessage(content=content_blocks)])
        raw_content = resp.content if hasattr(resp, "content") else str(resp)
        if isinstance(raw_content, list):
            content_text = "".join(
                p.get("text", "") if isinstance(p, dict) else str(p) for p in raw_content
            ).strip()
        else:
            content_text = str(raw_content).strip()

        clean_json = content_text
        if clean_json.startswith("```json"):
            clean_json = clean_json[7:]
        if clean_json.startswith("```"):
            clean_json = clean_json[3:]
        if clean_json.endswith("```"):
            clean_json = clean_json[:-3]
        clean_json = clean_json.strip()
        start = clean_json.find("{")
        end = clean_json.rfind("}")
        if start != -1 and end != -1 and end > start:
            clean_json = clean_json[start:end + 1]

        data = json.loads(clean_json)
        passed = bool(data.get("passed", False))
        return {
            "passed": passed,
            "status": "passed" if passed else "failed",
            "critique": str(data.get("critique", "")),
            "confidence": int(data.get("confidence", 0)),
            "console_errors": []
        }

    except Exception as e:
        logger.error(f"[visual_verifier] Gemini Vision Judge call failed: {e}")
        return {
            "passed": False,
            "status": "error",
            "critique": f"Visual verifier error: {e}",
            "confidence": 0,
            "console_errors": []
        }


def _generate_placeholder_png(output_path: str) -> None:
    """Generates a minimal 1x1 valid PNG image byte array if needed."""
    try:
        # 1x1 transparent PNG binary bytes
        png_1x1 = (
            b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
            b'\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\rIDATx\x9cc\xf8\xff\xff?'
            b'\x03\x05\x00\x07\xfa\x02\xfe\xa74v\xa5\x00\x00\x00\x00IEND\xaeB`\x82'
        )
        with open(output_path, "wb") as f:
            f.write(png_1x1)
    except Exception:
        pass
