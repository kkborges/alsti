import os
from pathlib import Path

import pytest
from rich.console import Console

from src.gemini_client import FileChange, GeminiAPIError, ProjectFix
from src.project_validator import (
    REPORT_FILE,
    ProjectRepairer,
    ProjectValidator,
    clean_python_traceback,
    project_files,
    python_module_name,
)
from tests.conftest import require


def write(root: Path, files: dict):
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return root


class FakeFixer:
    """Stands in for GeminiClient.fix_project."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    def fix_project(self, description, check_name, error, file_tree, files,
                    previous_attempts=None):
        self.calls.append({"check": check_name, "error": error, "files": dict(files),
                           "tree": file_tree, "previous": previous_attempts})
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def repairer(config, answers=()):
    fixer = FakeFixer(answers)
    return ProjectRepairer(config, fixer, Console(file=open(os.devnull, "w"))), fixer


def fix(explanation, files=None):
    return ProjectFix(explanation=explanation,
                      files=[FileChange(path=p, content=c) for p, c in (files or {}).items()])


@pytest.fixture
def proj(tmp_path):
    """Empty project folder (tmp_path itself holds the test's .env)."""
    path = tmp_path / "proj"
    path.mkdir()
    return path


# ----------------------------------------------------------------- helpers

def test_project_files_ignore_dependencies_and_internal_files(tmp_path):
    write(tmp_path, {
        "app.py": "", "models/user.py": "", ".env.example": "",
        ".venv/lib/x.py": "", "node_modules/a/index.js": "", "_failed/app.py": "",
        "pkg/__pycache__/x.pyc": "", ".codegen.json": "{}", REPORT_FILE: "",
    })
    assert project_files(tmp_path) == [".env.example", "app.py", "models/user.py"]


@pytest.mark.parametrize("rel,module", [
    ("app.py", "app"), ("models/user.py", "models.user"),
    ("models/__init__.py", "models"), ("my-script.py", None),
])
def test_python_module_name(rel, module):
    assert python_module_name(rel) == module


def test_clean_python_traceback_keeps_only_project_frames():
    raw = (
        'Traceback (most recent call last):\n'
        '  File "<string>", line 1, in <module>\n'
        '    import importlib, sys; importlib.import_module(sys.argv[1])\n'
        '  File "/usr/lib/python3.13/importlib/__init__.py", line 88, in import_module\n'
        '    return _bootstrap._gcd_import(name[level:], package, level)\n'
        '  File "<frozen importlib._bootstrap>", line 1387, in _gcd_import\n'
        '  File "/proj/models/user.py", line 2, in <module>\n'
        '    from database import BaseModel\n'
        "ImportError: cannot import name 'BaseModel' from 'database'\n"
    )
    cleaned = clean_python_traceback(raw)
    assert "importlib" not in cleaned and "<string>" not in cleaned
    assert '/proj/models/user.py", line 2' in cleaned
    assert cleaned.endswith("from 'database'")


def test_plan_detects_each_stack(proj, config):
    write(proj, {
        "app.py": "", "requirements.txt": "", "test_app.py": "",
        "package.json": '{"scripts": {"test": "jest", "build": "tsc"}}', "web/main.ts": "",
        "Main.java": "", "go.mod": "module x", "Cargo.toml": "", "composer.json": "{}",
        "Gemfile": "",
    })
    names = [name for name, _ in ProjectValidator(config).plan(proj, project_files(proj))]
    for expected in ["python: install requirements.txt", "python: import every module",
                     "python: run tests (pytest)", "node: install dependencies (npm install)",
                     "typescript: type check (tsc --noEmit)", "node: build (npm run build)",
                     "node: run tests (npm test)", "java: compile all files together (javac)",
                     "go: build (go build ./...)", "rust: build (cargo build)",
                     "php: install dependencies (composer install)",
                     "ruby: install gems (bundle install)"]:
        assert expected in names


def test_npm_placeholder_test_script_is_not_run(proj, config):
    write(proj, {"package.json":
                     '{"scripts": {"test": "echo \\"Error: no test specified\\" && exit 1"}}'})
    names = [n for n, _ in ProjectValidator(config).plan(proj, project_files(proj))]
    assert "node: run tests (npm test)" not in names


def test_invalid_package_json_is_a_code_error(proj, config):
    write(proj, {"package.json": "{ not json"})
    result = ProjectValidator(config).run(proj)[-1]
    assert not result.success and not result.environment_error
    assert result.files == ["package.json"]


# ------------------------------------------------------- repair loop (python)

BROKEN = {
    "database.py": "class Base:\n    pass\n",
    "models/user.py": "from database import BaseModel\n\nclass User(BaseModel):\n    pass\n",
}


def test_cross_file_import_error_is_found_and_fixed(proj, config):
    write(proj, BROKEN)
    rep, fixer = repairer(config, [
        fix("User imported BaseModel, but database.py defines Base.",
            files={"models/user.py": "from database import Base\n\nclass User(Base):\n    pass\n"}),
    ])
    outcome = rep.validate_and_fix(proj, "demo")

    assert outcome.success
    assert len(outcome.rounds) == 1 and outcome.rounds[0].files == ["models/user.py"]
    call = fixer.calls[0]
    assert call["check"] == "python: import every module"
    assert "cannot import name 'BaseModel'" in call["error"]
    assert "models/user.py" in call["files"]  # the file named in the traceback
    report = (proj / REPORT_FILE).read_text()
    assert "PASSED" in report and "User imported BaseModel" in report


def test_blocking_import_is_reported_as_fixable(proj, config):
    config.validation_timeout = 3
    write(proj, {"server.py": "import time\nwhile True:\n    time.sleep(1)\n"})
    result = ProjectValidator(config).run(proj)[-1]
    assert not result.success and not result.environment_error
    assert "if __name__ == '__main__':" in result.output
    assert result.files == ["server.py"]


def test_fix_with_syntax_error_is_caught_before_other_checks(proj, config):
    write(proj, BROKEN)
    rep, fixer = repairer(config, [
        fix("first try", files={"models/user.py": "from database import Base\nclass User(Base:\n"}),
        fix("second try", files={"models/user.py": "from database import Base\n\nclass User(Base):\n    pass\n"}),
    ])
    outcome = rep.validate_and_fix(proj, "demo")

    assert outcome.success and len(outcome.rounds) == 2
    assert fixer.calls[1]["check"] == "syntax of the files changed by the fix"
    assert fixer.calls[1]["previous"] == ["python: import every module: first try"]


def test_gives_up_after_max_rounds(proj, config):
    config.project_fix_attempts = 2
    write(proj, BROKEN)
    rep, fixer = repairer(config, [fix("no-op"), fix("no-op")])
    outcome = rep.validate_and_fix(proj, "demo")
    assert not outcome.success and len(fixer.calls) == 2
    assert "2 fix round" in outcome.stopped_reason
    assert "FAILED" in (proj / REPORT_FILE).read_text()


def test_no_fix_mode_only_reports(proj, config):
    write(proj, BROKEN)
    rep, fixer = repairer(config)
    outcome = rep.validate_and_fix(proj, "demo", fix=False)
    assert not outcome.success and fixer.calls == []


def test_paths_outside_the_project_are_rejected(tmp_path, config):
    project = write(tmp_path / "proj", BROKEN)
    rep, _ = repairer(config, [ProjectFix(explanation="x", files=[
        FileChange(path="../evil.py", content="x"),
        FileChange(path="/etc/evil.py", content="x"),
        FileChange(path=".venv/lib/evil.py", content="x"),
        FileChange(path="./models/user.py",
                   content="from database import Base\n\nclass User(Base):\n    pass\n"),
        FileChange(path=".env.example", content="KEY=\n"),
    ])])
    outcome = rep.validate_and_fix(project, "demo")

    assert outcome.success
    assert outcome.rounds[0].files == ["models/user.py", ".env.example"]
    assert len(outcome.rounds[0].rejected) == 3
    assert not (tmp_path / "evil.py").exists()
    assert not (project / ".venv" / "lib" / "evil.py").exists()


def test_environment_error_is_not_sent_to_gemini(proj, config):
    config.language_paths.python = "/nonexistent/python3"
    write(proj, BROKEN)
    rep, fixer = repairer(config, [fix("never used")])
    outcome = rep.validate_and_fix(proj, "demo")
    assert not outcome.success and fixer.calls == []
    assert outcome.results[-1].environment_error


def test_api_failure_stops_the_loop(proj, config):
    write(proj, BROKEN)
    rep, fixer = repairer(config, [GeminiAPIError("429 quota")])
    outcome = rep.validate_and_fix(proj, "demo")
    assert not outcome.success and "Gemini API failure" in outcome.stopped_reason


# ----------------------------------------------- other stacks (need network)

@pytest.mark.network
def test_python_dependencies_and_tests(proj, config):
    write(proj, {
        "requirements.txt": "six\n",
        "calc.py": "import six\n\ndef add(a, b):\n    return a - b\n",
        "test_calc.py": "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
    })
    results = ProjectValidator(config).run(proj)
    assert [r.success for r in results] == [True, True, True, False]
    assert results[-1].name == "python: run tests (pytest)"
    assert "assert -1 == 5" in results[-1].output
    assert set(results[-1].files) >= {"test_calc.py"}


@pytest.mark.network
def test_unknown_package_is_a_code_error(proj, config):
    write(proj, {"requirements.txt": "this-package-does-not-exist-codegen-xyz\n", "a.py": ""})
    result = ProjectValidator(config).run(proj)[-1]
    assert result.name == "python: install requirements.txt"
    assert not result.success and not result.environment_error
    assert result.files == ["requirements.txt"]


@pytest.mark.network
def test_typescript_cross_file_error(proj, config):
    require("npm")
    write(proj, {
        "package.json": '{"name": "t", "private": true, "devDependencies": {"typescript": "*"}}',
        "src/math.ts": "export function sum(a: number, b: number): number { return a + b; }\n",
        "src/index.ts": "import { total } from './math';\nconsole.log(total(1, 2));\n",
    })
    result = ProjectValidator(config).run(proj)[-1]
    assert result.name == "typescript: type check (tsc --noEmit)" and not result.success
    assert "src/index.ts" in result.files


def test_java_files_compiled_together(proj, config):
    require("javac")
    write(proj, {
        "src/shop/Product.java": "package shop;\npublic class Product { public int price() { return 1; } }\n",
        "src/shop/Cart.java": "package shop;\npublic class Cart { int t(Product p) { return p.cost(); } }\n",
    })
    result = ProjectValidator(config).run(proj)[-1]
    assert not result.success and "cannot find symbol" in result.output
    assert "src/shop/Cart.java" in result.files


def test_go_module_build_error(proj, config):
    require("go")
    write(proj, {
        "go.mod": "module example.com/shop\n\ngo 1.21\n",
        "main.go": "package main\n\nfunc main() { println(total()) }\n",
        "util.go": "package main\n\nfunc sum() int { return 1 }\n",
    })
    result = ProjectValidator(config).run(proj)[-1]
    assert result.name == "go: build (go build ./...)" and not result.success
    assert "main.go" in result.files


def test_rust_cargo_test_failure(proj, config):
    require("cargo")
    write(proj, {
        "Cargo.toml": '[package]\nname = "calc"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": "pub fn add(a: i32, b: i32) -> i32 { a - b }\n\n"
                      "#[cfg(test)]\nmod tests {\n    #[test]\n"
                      "    fn adds() { assert_eq!(super::add(2, 3), 5); }\n}\n",
    })
    results = ProjectValidator(config).run(proj)
    assert results[0].success
    assert results[-1].name == "rust: run tests (cargo test)" and not results[-1].success
