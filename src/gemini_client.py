"""
Gemini API client for code generation (google-genai SDK).
"""

import importlib
import re
import time
from typing import Dict, List, Optional, Tuple, Type

from google import genai
from google.genai import errors, types
from loguru import logger
from pydantic import BaseModel, ValidationError

from .config import Config

# HTTP status codes worth retrying: rate limit / quota and server-side failures.
RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}


def _network_error_types() -> Tuple[Type[BaseException], ...]:
    """Connection/timeout errors of whichever HTTP library the SDK uses."""
    found = [OSError]  # ConnectionError, TimeoutError, requests' errors
    for module in ("httpx2", "httpx"):
        try:
            found.append(importlib.import_module(module).HTTPError)
        except (ImportError, AttributeError):
            pass
    return tuple(found)


NETWORK_ERRORS = _network_error_types()

SYSTEM_INSTRUCTION = (
    "You are an expert software developer. Generate clean, production-ready code "
    "following best practices for the specified language and framework."
)


class GeminiAPIError(Exception):
    """The API call failed for a reason the code cannot fix (key, model, quota...).

    Never send this to Gemini as a "code error".
    """


class GeminiEmptyResponseError(Exception):
    """Gemini answered without any text (e.g. blocked by safety filters)."""


class FileChange(BaseModel):
    """One file to create or replace, with its complete content."""

    path: str
    content: str


class ProjectFix(BaseModel):
    """Gemini's answer to a project-level validation failure."""

    explanation: str
    files: List[FileChange]


PROJECT_FIX_INSTRUCTIONS = (
    "\n### Instructions:\n"
    "- Find the root cause of the error and fix it with the smallest set of changes\n"
    "- Return every file you change with its COMPLETE new content (not a diff)\n"
    "- You may create a missing file, e.g. add a package to the dependency file\n"
    "- Paths are relative to the project root and use '/'\n"
    "- Do not change files that do not need to change\n"
    "- Do not weaken, skip or delete tests to make them pass; fix the code instead,\n"
    "  unless the test itself is clearly wrong\n"
    "- Modules must not start servers or block when imported: guard entry points\n"
    "  (e.g. if __name__ == '__main__': in Python)\n"
    "- Dependency files list package names WITHOUT versions\n"
    "- In 'explanation', say in one or two sentences what was wrong and what you changed"
)


class GeminiClient:
    """Client for interacting with Google's Gemini AI."""

    def __init__(self, config: Config, client: Optional[genai.Client] = None):
        self.config = config
        self.client = client or genai.Client(api_key=config.gemini_api_key)
        self.model = config.gemini_model
        logger.info(f"Initialized Gemini client with model: {self.model}")

    def generate_code(
        self,
        prompt: str,
        context: Optional[str] = None,
        previous_error: Optional[str] = None,
        previous_code: Optional[str] = None,
        filename: Optional[str] = None,
    ) -> str:
        """
        Generate (or fix) the code of one file.

        Raises:
            GeminiAPIError: the API failed and retrying will not help
            GeminiEmptyResponseError: the API returned no text
        """
        full_prompt = self.build_prompt(
            prompt, context, previous_error, previous_code, filename
        )
        logger.debug(f"Sending prompt to Gemini: {full_prompt[:200]}...")
        response = self._call_api(full_prompt)

        text = response.text
        if not text or not text.strip():
            reason = None
            if response.candidates:
                reason = response.candidates[0].finish_reason
            raise GeminiEmptyResponseError(
                f"Empty response from Gemini (finish reason: {reason})"
            )

        logger.info("Successfully generated code from Gemini")
        return text

    def fix_project(
        self,
        project_description: str,
        check_name: str,
        error: str,
        file_tree: List[str],
        files: Dict[str, str],
        previous_attempts: Optional[List[str]] = None,
    ) -> ProjectFix:
        """
        Ask Gemini to fix a project-level failure (install, import, build, tests).

        Raises:
            GeminiAPIError: the API failed and retrying will not help
            GeminiEmptyResponseError: no usable answer
        """
        prompt = self.build_project_fix_prompt(
            project_description, check_name, error, file_tree, files, previous_attempts
        )
        logger.debug(f"Sending project fix prompt to Gemini: {prompt[:200]}...")
        response = self._call_api(
            prompt,
            response_mime_type="application/json",
            response_schema=ProjectFix,
        )

        parsed = getattr(response, "parsed", None)
        if isinstance(parsed, ProjectFix):
            return parsed
        text = response.text
        if not text or not text.strip():
            raise GeminiEmptyResponseError("Empty response from Gemini for the project fix")
        try:
            return ProjectFix.model_validate_json(self.extract_code_from_response(text))
        except ValidationError as e:
            raise GeminiEmptyResponseError(f"Gemini's fix was not valid JSON: {e}") from e

    @staticmethod
    def build_project_fix_prompt(
        project_description: str,
        check_name: str,
        error: str,
        file_tree: List[str],
        files: Dict[str, str],
        previous_attempts: Optional[List[str]] = None,
    ) -> str:
        """Build the prompt for a project-level fix."""
        parts = [
            f"### Project:\n{project_description}",
            "\n### Project files:\n" + "\n".join(file_tree),
            f"\n### Failed check:\n{check_name}",
            f"\n### Error output:\n{error}",
        ]
        if previous_attempts:
            parts.append(
                "\n### Fixes already tried (they did not solve the problem, try something else):\n"
                + "\n".join(f"- {a}" for a in previous_attempts)
            )
        parts.append("\n### Current content of the relevant files:")
        for path, content in files.items():
            parts.append(f"\n--- {path} ---\n{content}")
        parts.append(PROJECT_FIX_INSTRUCTIONS)
        return "\n".join(parts)

    def _call_api(self, full_prompt: str, **generation_options):
        """Call the API, retrying with backoff on rate limits and server errors."""
        retries = max(0, self.config.gemini_api_retries)
        for attempt in range(retries + 1):
            try:
                return self.client.models.generate_content(
                    model=self.model,
                    contents=full_prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_INSTRUCTION,
                        **generation_options,
                    ),
                )
            except errors.APIError as e:
                retryable = e.code in RETRYABLE_STATUS
                detail = f"Gemini API error {e.code}: {e.message or e.status}"
            except NETWORK_ERRORS as e:
                retryable = True
                detail = f"Network error calling Gemini: {e}"

            if not retryable or attempt == retries:
                logger.error(detail)
                raise GeminiAPIError(self._hint(detail))

            wait = min(2 ** (attempt + 1), 60)
            logger.warning(f"{detail} - retrying in {wait}s ({attempt + 1}/{retries})")
            time.sleep(wait)

    def _hint(self, detail: str) -> str:
        """Add a hint about the usual cause of an API error."""
        if " 404" in detail or "not found" in detail.lower():
            return f"{detail}\nCheck GEMINI_MODEL in .env (current: {self.model})."
        if " 400" in detail or " 401" in detail or " 403" in detail:
            return f"{detail}\nCheck GEMINI_API_KEY in .env and the key's permissions."
        if " 429" in detail:
            return f"{detail}\nQuota or rate limit exhausted; wait or check your plan."
        return detail

    @staticmethod
    def build_prompt(
        prompt: str,
        context: Optional[str] = None,
        previous_error: Optional[str] = None,
        previous_code: Optional[str] = None,
        filename: Optional[str] = None,
    ) -> str:
        """Build the complete prompt for Gemini."""
        parts = []

        if context:
            parts.append(f"### Context:\n{context}")

        if filename:
            parts.append(f"\n### File to write:\n{filename}")

        parts.append(f"\n### Task:\n{prompt}")

        # Fix attempt: send the code that failed together with its error, so
        # Gemini corrects it instead of rewriting the file from scratch.
        if previous_error:
            if previous_code:
                parts.append(
                    "\n### Your previous version of this file (it failed validation):\n"
                    f"{previous_code}"
                )
            parts.append(
                f"\n### Validation error:\n{previous_error}\n"
                "Fix the code so this error is resolved. Keep everything that already "
                "works and return the COMPLETE corrected file, not just the changed part."
            )

        parts.append(
            "\n### Instructions:\n"
            "- Return ONLY the code for THIS SPECIFIC FILE, nothing else\n"
            "- Do not include ```language``` code blocks or markdown formatting\n"
            "- Do not include explanations, comments about what you're doing, or example usage\n"
            "- Include only the necessary imports and code for THIS specific file\n"
            "- DO NOT include code that belongs in other files\n"
            "- DO NOT create multiple files or sections in the response\n"
            "- Add brief inline comments for complex logic only\n"
            "- Ensure the code is complete and can be executed/compiled immediately\n"
            "\n### CRITICAL - File-Specific Content:\n"
            "- If asked for 'config.py', include ONLY configuration code (no models, no routes)\n"
            "- If asked for 'models.py', include ONLY database models (no API logic, no main code)\n"
            "- If asked for 'main.py' or 'app.py', include ONLY the application entry point\n"
            "- If asked for 'routes.py' or API endpoints, include ONLY route handlers\n"
            "- Never mix concerns: keep database, business logic, routes, and config separate\n"
            "- Each file should have a single, clear responsibility\n"
            "\n### Important - Dependencies:\n"
            "- When creating dependency files (requirements.txt, package.json, Gemfile, etc.), "
            "DO NOT specify versions\n"
            "- Use package names only (e.g., 'flask' not 'flask==3.0.3')\n"
            "- This ensures the latest stable versions are installed\n"
            "- Examples:\n"
            "  * Python: 'flask' instead of 'flask==3.0.3'\n"
            "  * Node.js: '@typescript-eslint/parser' instead of '@typescript-eslint/parser@^5.0.0'\n"
            "  * Ruby: 'rails' instead of 'rails (~> 7.0)'\n"
            "  * PHP: 'symfony/console' instead of 'symfony/console:^6.0'"
        )

        return "\n".join(parts)

    @staticmethod
    def extract_code_from_response(response: str) -> str:
        """
        Extract the code from Gemini's answer.

        Handles text before/after the code block and several blocks (the
        longest one is taken). An answer without code fences is returned as is.
        """
        blocks = re.findall(
            r"^[ \t]*(```|~~~)[^\n]*\n(.*?)^[ \t]*\1[ \t]*$",
            response,
            flags=re.DOTALL | re.MULTILINE,
        )
        if blocks:
            return max((body for _, body in blocks), key=len).rstrip() + "\n"

        # Opening fence without a closing one (truncated answer)
        match = re.search(r"^[ \t]*(```|~~~)[^\n]*\n(.*)\Z", response, re.DOTALL | re.MULTILINE)
        if match:
            return match.group(2).rstrip() + "\n"

        return response.strip() + "\n"
