import os

import pytest

from src.code_validator import Language
from tests.conftest import require


def test_python_syntax_error_is_a_code_error(validator):
    result = validator.validate("def f(:\n    pass\n", Language.PYTHON, "app.py")
    assert not result.success
    assert not result.environment_error
    assert "SyntaxError" in result.error_message


def test_python_valid_code(validator):
    assert validator.validate("def f():\n    return 1\n", Language.PYTHON, "app.py").success


def test_config_files_are_skipped(validator):
    assert validator.validate("flask\nsqlalchemy\n", Language.PYTHON, "requirements.txt").success
    assert validator.should_skip_validation("Dockerfile")
    assert not validator.should_skip_validation("main.py")


def test_missing_tool_is_an_environment_error(validator):
    validator.language_paths.python = "/nonexistent/python3"
    result = validator.validate("x = 1\n", Language.PYTHON, "app.py")
    assert not result.success
    assert result.environment_error
    assert "BIN_PYTHON" in result.error_message


def test_javascript_ignores_system_node_path(validator, monkeypatch):
    require("node")
    monkeypatch.setenv("NODE_PATH", "/usr/local/lib/node_modules")
    code = "import fs from 'fs';\nexport const a = 1;\n"
    assert validator.validate(code, Language.JAVASCRIPT, "a.mjs").success


@pytest.mark.parametrize("code,filename", [
    ("public final class Calc { }", "Calc.java"),
    ("public interface Repo { }", "src/repo/Repo.java"),
    ("public enum Role { ADMIN, CASHIER }", None),
    ("public abstract class Base { }", None),
])
def test_java_public_types(validator, code, filename):
    require("javac")
    result = validator.validate(code, Language.JAVA, filename)
    assert result.success, result.error_message


@pytest.mark.parametrize("language,tool,code,filename", [
    (Language.RUST, "rustc", "pub async fn add(a: i32, b: i32) -> i32 { a + b }\n", "lib.rs"),
    (Language.GO, "go", "package main\n\nfunc main() {}\n", "main.go"),
    (Language.JAVA, "javac", "public class Main { }\n", "Main.java"),
    (Language.PYTHON, "python3", "x = 1\n", "app.py"),
])
def test_no_build_artifacts_left_in_current_directory(
    validator, tmp_path, monkeypatch, language, tool, code, filename
):
    require(tool)
    workdir = tmp_path / "cwd"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    result = validator.validate(code, language, filename)
    assert result.success, result.error_message
    assert os.listdir(workdir) == []
