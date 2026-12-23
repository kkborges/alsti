from src.code_generator import ProjectStep
from src.code_validator import Language
from src.gemini_client import GeminiAPIError, GeminiEmptyResponseError
from src.main import parse_steps

BROKEN = "def f(:\n    pass\n"
FIXED = "def f():\n    pass\n"


def _step(filename="f.py", language=Language.PYTHON):
    return ProjectStep("Step", "Create f", language, filename)


def test_fix_attempt_receives_previous_code_and_error(make_generator):
    gen = make_generator([BROKEN, FIXED])
    results = gen.generate_project("demo", [_step()], "demo")

    assert results[0].success and results[0].attempts == 2
    first, second = gen.gemini_client.calls
    assert first["previous_code"] is None and first["previous_error"] is None
    assert second["previous_code"] == BROKEN
    assert "SyntaxError" in second["previous_error"]
    assert (gen.project_dir / "f.py").read_text() == FIXED


def test_api_failure_stops_project_and_is_never_sent_as_code_error(make_generator):
    gen = make_generator([GeminiAPIError("Gemini API error 404: model not found")])
    results = gen.generate_project("demo", [_step("a.py"), _step("b.py")], "demo")

    assert len(gen.gemini_client.calls) == 1  # no retries, second step not attempted
    assert [r.success for r in results] == [False, False]
    assert all(r.validation_result.environment_error for r in results)


def test_environment_error_is_not_sent_to_gemini(make_generator, config):
    config.language_paths.python = "/nonexistent/python3"
    gen = make_generator([FIXED, FIXED, FIXED])
    results = gen.generate_project("demo", [_step()], "demo")

    assert not results[0].success
    assert results[0].validation_result.environment_error
    assert len(gen.gemini_client.calls) == 1


def test_empty_response_is_retried_without_fake_error(make_generator):
    gen = make_generator([GeminiEmptyResponseError("blocked"), FIXED])
    results = gen.generate_project("demo", [_step()], "demo")

    assert results[0].success
    assert gen.gemini_client.calls[1]["previous_error"] is None


def test_last_failed_version_is_kept(make_generator):
    gen = make_generator([BROKEN, BROKEN, BROKEN])
    results = gen.generate_project("demo", [_step("pkg/f.py")], "demo")

    assert not results[0].success
    assert (gen.project_dir / "_failed" / "pkg" / "f.py").read_text() == BROKEN
    assert not (gen.project_dir / "pkg" / "f.py").exists()


def test_steps_use_project_default_language():
    steps = parse_steps(
        [{"name": "a", "description": "x", "filename": "a.js"},
         {"name": "b", "description": "y", "filename": "b.py", "language": "python"}],
        default_language="javascript",
    )
    assert [s.language for s in steps] == [Language.JAVASCRIPT, Language.PYTHON]
