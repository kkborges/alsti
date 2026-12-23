"""
Gemini API client for code generation (google-genai SDK).
"""

import importlib
import re
import time
from typing import Optional, Tuple, Type

from google import genai
from google.genai import errors, types
from loguru import logger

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

    def _call_api(self, full_prompt: str):
        """Call the API, retrying with backoff on rate limits and server errors."""
        retries = max(0, self.config.gemini_api_retries)
        for attempt in range(retries + 1):
            try:
                return self.client.models.generate_content(
                    model=self.model,
                    contents=full_prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_INSTRUCTION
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
