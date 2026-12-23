import shutil
from pathlib import Path

import pytest
from rich.console import Console

from src.code_generator import CodeGenerator
from src.code_validator import CodeValidator
from src.config import load_config


@pytest.fixture
def config(tmp_path, monkeypatch):
    """Config read from an empty .env, with output inside tmp_path."""
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GENERATED_CODE_DIR", str(tmp_path / "generated"))
    monkeypatch.setenv("LOG_FILE", str(tmp_path / "test.log"))
    env_file = tmp_path / ".env"
    env_file.write_text("")
    cfg = load_config(str(env_file))
    cfg.max_retry_attempts = 3
    cfg.project_validation = False  # tests that want it turn it on
    return cfg


@pytest.fixture
def validator(config):
    return CodeValidator(config)


class FakeGemini:
    """Stands in for GeminiClient: returns queued answers and records calls."""

    def __init__(self, answers, fixes=()):
        self.answers = list(answers)
        self.fixes = list(fixes)
        self.calls = []
        self.fix_calls = []

    def fix_project(self, description, check_name, error, file_tree, files,
                    previous_attempts=None):
        self.fix_calls.append({"check": check_name, "error": error, "files": dict(files)})
        return self.fixes.pop(0)

    def generate_code(self, prompt, context=None, previous_error=None,
                      previous_code=None, filename=None):
        self.calls.append({
            "previous_error": previous_error,
            "previous_code": previous_code,
            "filename": filename,
        })
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    @staticmethod
    def extract_code_from_response(response):
        from src.gemini_client import GeminiClient
        return GeminiClient.extract_code_from_response(response)


@pytest.fixture
def make_generator(config):
    def _make(answers, fixes=()):
        generator = CodeGenerator(config)
        generator.gemini_client = FakeGemini(answers, fixes)
        generator.console = Console(file=open("/dev/null", "w") if Path("/dev/null").exists() else None)
        return generator
    return _make


def require(tool):
    """Skip the test when a compiler is not installed."""
    if shutil.which(tool) is None:
        pytest.skip(f"{tool} not installed")
