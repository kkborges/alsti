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


def test_generated_project_is_validated_and_fixed(make_generator, config):
    from src.gemini_client import FileChange, ProjectFix
    from src.main import generation_succeeded
    from src.project_validator import METADATA_FILE

    config.project_validation = True
    steps = [
        ProjectStep("Database", "Create Base", Language.PYTHON, "database.py"),
        ProjectStep("User model", "Create User", Language.PYTHON, "models/user.py"),
    ]
    fixed_user = "from database import Base\n\nclass User(Base):\n    pass\n"
    gen = make_generator(
        # each file is valid on its own, but the import between them is wrong
        ["class Base:\n    pass\n", "from database import BaseModel\n\nclass User(BaseModel):\n    pass\n"],
        fixes=[ProjectFix(explanation="Use Base.",
                          files=[FileChange(path="models/user.py", content=fixed_user)])],
    )
    results = gen.generate_project("demo", steps, "demo")

    assert all(r.success for r in results)
    assert gen.project_outcome.success and len(gen.project_outcome.rounds) == 1
    assert "BaseModel" in gen.gemini_client.fix_calls[0]["error"]
    assert (gen.project_dir / "models/user.py").read_text() == fixed_user
    assert (gen.project_dir / METADATA_FILE).exists()
    assert generation_succeeded(results, gen.project_outcome)


def test_project_validation_can_be_skipped(make_generator, config):
    config.project_validation = True
    gen = make_generator([FIXED])
    gen.generate_project("demo", [_step()], "demo", validate_project=False)
    assert gen.project_outcome is None
    assert not (gen.project_dir / ".venv").exists()


def test_failed_project_validation_fails_the_run(make_generator, config):
    from src.main import generation_succeeded
    from src.project_validator import ProjectValidationOutcome

    config.project_validation = False
    gen = make_generator([FIXED])
    results = gen.generate_project("demo", [_step()], "demo")
    assert generation_succeeded(results, None)
    assert not generation_succeeded(results, ProjectValidationOutcome(False, [], []))
