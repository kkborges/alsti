from types import SimpleNamespace

import pytest
from google.genai import errors

from src import gemini_client
from src.gemini_client import GeminiAPIError, GeminiClient


# ------------------------------------------------------------ code extraction

@pytest.mark.parametrize("response,expected", [
    ("Here is the code:\n```python\nx = 1\n```\nHope it helps", "x = 1\n"),
    ("```python\nx = 1\n```", "x = 1\n"),
    ("x = 1", "x = 1\n"),
    ("```js\nconst a = 1;\n", "const a = 1;\n"),  # truncated, no closing fence
    ("Usage:\n```bash\nrun\n```\nCode:\n```python\ndef f():\n    return 1\n```",
     "def f():\n    return 1\n"),  # several blocks: the longest is the code
])
def test_extract_code(response, expected):
    assert GeminiClient.extract_code_from_response(response) == expected


# --------------------------------------------------------------------- prompt

def test_fix_prompt_contains_previous_code_and_error():
    prompt = GeminiClient.build_prompt(
        "Create f", previous_error="SyntaxError: line 1",
        previous_code="def f(:\n    pass", filename="f.py",
    )
    assert "def f(:\n    pass" in prompt
    assert "SyntaxError: line 1" in prompt
    assert "f.py" in prompt


def test_first_prompt_has_no_fix_section():
    assert "previous version" not in GeminiClient.build_prompt("Create f")


# ------------------------------------------------------------ API error policy

class FakeModels:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def generate_content(self, **kwargs):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _api_error(code, status, message="error"):
    cls = errors.ClientError if code < 500 else errors.ServerError
    return cls(code, {"error": {"code": code, "message": message, "status": status}})


def _client(config, outcomes):
    models = FakeModels(outcomes)
    return GeminiClient(config, client=SimpleNamespace(models=models)), models


def _ok(text):
    return SimpleNamespace(text=text, candidates=[])


def test_rate_limit_is_retried_with_backoff(config, monkeypatch):
    sleeps = []
    monkeypatch.setattr(gemini_client.time, "sleep", sleeps.append)
    client, models = _client(config, [
        _api_error(429, "RESOURCE_EXHAUSTED"),
        _api_error(503, "UNAVAILABLE"),
        _ok("x = 1"),
    ])
    assert client.generate_code("Create x") == "x = 1"
    assert models.calls == 3
    assert sleeps == [2, 4]


def test_model_not_found_fails_at_once_with_hint(config, monkeypatch):
    monkeypatch.setattr(gemini_client.time, "sleep", lambda s: pytest.fail("must not retry"))
    client, models = _client(config, [
        _api_error(404, "NOT_FOUND", "models/gemini-1.5-pro is not found"),
    ])
    with pytest.raises(GeminiAPIError, match="GEMINI_MODEL"):
        client.generate_code("Create x")
    assert models.calls == 1


def test_persistent_rate_limit_gives_up(config, monkeypatch):
    monkeypatch.setattr(gemini_client.time, "sleep", lambda s: None)
    config.gemini_api_retries = 2
    client, models = _client(config, [_api_error(429, "RESOURCE_EXHAUSTED")] * 3)
    with pytest.raises(GeminiAPIError, match="429"):
        client.generate_code("Create x")
    assert models.calls == 3


def test_empty_response_raises_specific_error(config):
    client, _ = _client(config, [SimpleNamespace(text=None, candidates=[])])
    with pytest.raises(gemini_client.GeminiEmptyResponseError):
        client.generate_code("Create x")


def test_network_error_is_retried(config, monkeypatch):
    monkeypatch.setattr(gemini_client.time, "sleep", lambda s: None)
    client, models = _client(config, [ConnectionError("connection reset"), _ok("x = 1")])
    assert client.generate_code("Create x") == "x = 1"
    assert models.calls == 2


def test_fix_project_parses_json_answer(config):
    answer = ('```json\n{"explanation": "Added sqlalchemy.", "files": '
              '[{"path": "requirements.txt", "content": "flask\\nsqlalchemy\\n"}]}\n```')
    client, models = _client(config, [SimpleNamespace(text=answer, parsed=None, candidates=[])])
    fix = client.fix_project("demo", "python: import every module",
                             "ModuleNotFoundError: No module named 'sqlalchemy'",
                             ["app.py", "requirements.txt"], {"requirements.txt": "flask\n"})
    assert fix.explanation == "Added sqlalchemy."
    assert fix.files[0].path == "requirements.txt"
    assert fix.files[0].content == "flask\nsqlalchemy\n"


def test_fix_project_requests_structured_json(config):
    from src.gemini_client import ProjectFix
    captured = {}

    class Models:
        def generate_content(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(parsed=ProjectFix(explanation="ok", files=[]),
                                   text="", candidates=[])

    client = GeminiClient(config, client=SimpleNamespace(models=Models()))
    assert client.fix_project("d", "c", "e", [], {}).explanation == "ok"
    assert captured["config"].response_mime_type == "application/json"
    assert captured["config"].response_schema is ProjectFix


def test_fix_project_prompt_has_error_files_and_history():
    prompt = GeminiClient.build_project_fix_prompt(
        "Sales system", "python: run tests (pytest)", "assert -1 == 5",
        ["calc.py", "test_calc.py"], {"calc.py": "def add(a, b):\n    return a - b\n"},
        ["python: run tests (pytest): changed the test"],
    )
    for expected in ["Sales system", "python: run tests (pytest)", "assert -1 == 5",
                     "--- calc.py ---", "return a - b", "changed the test",
                     "Do not weaken, skip or delete tests"]:
        assert expected in prompt


def test_invalid_fix_json_is_an_empty_response(config):
    client, _ = _client(config, [SimpleNamespace(text="not json", parsed=None, candidates=[])])
    with pytest.raises(gemini_client.GeminiEmptyResponseError):
        client.fix_project("d", "c", "e", [], {})
