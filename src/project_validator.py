"""
Whole-project validation and repair.

Per-file validation only checks syntax. This module checks the generated
project as a whole, the way a developer would:

1. installs its dependencies in an isolated place inside the project
   (.venv, node_modules, vendor/, target/...)
2. imports / builds / type-checks every file together, which catches wrong
   imports between files and missing packages
3. runs the project's tests, when it has any

When a check fails, the error and the relevant files are sent to Gemini,
which answers with the files to change; the checks then run again.

WARNING: this installs the packages Gemini chose and runs the generated code
(module imports, builds, tests) on this machine.
"""

import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Callable, Dict, List, Optional, Tuple

from loguru import logger
from rich.console import Console

from .code_validator import CodeValidator, Language, ToolNotAvailableError
from .config import Config
from .gemini_client import GeminiAPIError, GeminiEmptyResponseError

# Folders holding dependencies, build output or tool state: never listed,
# never sent to Gemini, never written by a fix.
IGNORED_DIRS = {
    ".venv", "venv", "node_modules", "_failed", "__pycache__", ".git",
    "target", "vendor", "bin", "obj", "build", "dist", "out",
    ".pytest_cache", ".mypy_cache", ".gradle", ".idea", ".vscode",
}
METADATA_FILE = ".codegen.json"
REPORT_FILE = "VALIDATION_REPORT.md"
INTERNAL_FILES = {METADATA_FILE, REPORT_FILE}

EXTENSION_LANGUAGES = {
    ".py": Language.PYTHON,
    ".js": Language.JAVASCRIPT,
    ".mjs": Language.JAVASCRIPT,
    ".cjs": Language.JAVASCRIPT,
    ".ts": Language.TYPESCRIPT,
    ".java": Language.JAVA,
    ".cs": Language.CSHARP,
    ".php": Language.PHP,
    ".go": Language.GO,
    ".rs": Language.RUST,
    ".rb": Language.RUBY,
}

MANIFEST_FILES = [
    "requirements.txt", "pyproject.toml", "package.json", "tsconfig.json",
    "pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle",
    "go.mod", "Cargo.toml", "composer.json", "Gemfile",
]

# Output that means the network failed, not the project
NETWORK_ERROR = re.compile(
    r"Failed to establish a new connection|Temporary failure in name resolution|"
    r"Name or service not known|ProxyError|SSLError|CERTIFICATE_VERIFY_FAILED|"
    r"ETIMEDOUT|ENOTFOUND|ECONNRESET|ECONNREFUSED|EAI_AGAIN|Could not resolve host|"
    r"[Nn]etwork is unreachable|Read timed out|Connection reset by peer|"
    r"dial tcp|i/o timeout|Could not transfer artifact",
)

# Python files that cannot be imported on their own by design
SKIP_IMPORT_FILES = {"setup.py"}
SKIP_IMPORT_DIRS = {"migrations", "alembic"}

MAX_OUTPUT_CHARS = 8000
MAX_CONTEXT_CHARS = 120_000

IMPORT_SNIPPET = "import importlib, sys; importlib.import_module(sys.argv[1])"


@dataclass
class CheckResult:
    """Outcome of one project check."""

    name: str
    success: bool
    output: str = ""
    environment_error: bool = False
    files: List[str] = field(default_factory=list)
    skipped: bool = False


@dataclass
class FixRound:
    """One round of the repair loop."""

    check: str
    error: str
    explanation: str = ""
    files: List[str] = field(default_factory=list)
    rejected: List[str] = field(default_factory=list)


@dataclass
class ProjectValidationOutcome:
    """Final result of validate_and_fix."""

    success: bool
    results: List[CheckResult]
    rounds: List[FixRound]
    stopped_reason: str = ""


@dataclass
class _Run:
    returncode: Optional[int]
    output: str
    timed_out: bool = False


Check = Tuple[str, Callable[[], CheckResult]]


def trim_output(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    """Keep the start and the end of a long output (errors are usually there)."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    head = limit // 3
    omitted = len(text) - limit
    return f"{text[:head]}\n... [{omitted} characters omitted] ...\n{text[-(limit - head):]}"


def clean_python_traceback(text: str, limit: int = 3000) -> str:
    """Drop the frames of Python's import machinery and of the import snippet,
    and keep the end of the traceback, where the actual error is."""
    kept, skipping = [], False
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith('File "'):
            skipping = bool(re.match(
                r'File "(<frozen [^"]*>|<string>|[^"]*[\\/]importlib[\\/]__init__\.py)"',
                stripped,
            ))
            if skipping:
                continue
        elif skipping and line.startswith(" "):
            continue
        else:
            skipping = False
        kept.append(line)
    cleaned = "\n".join(kept).strip()
    if len(cleaned) > limit:
        cleaned = "...\n" + cleaned[-limit:]
    return cleaned


def project_files(project_dir: Path) -> List[str]:
    """Project files as sorted POSIX paths relative to the project root."""
    found = []
    for root, dirs, names in os.walk(project_dir):
        dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS)
        rel_root = Path(root).relative_to(project_dir)
        for name in names:
            rel = (rel_root / name).as_posix()
            if rel not in INTERNAL_FILES:
                found.append(rel)
    return sorted(found)


def python_module_name(rel_path: str) -> Optional[str]:
    """'models/user.py' -> 'models.user'; None if it cannot be imported by name."""
    parts = list(PurePosixPath(rel_path).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts or not all(p.isidentifier() for p in parts):
        return None
    return ".".join(parts)


class ProjectValidator:
    """Runs the checks that apply to the files of a project."""

    def __init__(self, config: Config):
        self.config = config
        self.syntax = CodeValidator(config)

    # ----------------------------------------------------------------- public

    def run(
        self, project_dir: Path, changed_files: Optional[List[str]] = None
    ) -> List[CheckResult]:
        """Run the checks in order, stopping at the first failure."""
        project_dir = project_dir.resolve()
        files = project_files(project_dir)

        checks: List[Check] = []
        if changed_files:
            checks.append((
                "syntax of the files changed by the fix",
                lambda: self._check_syntax(project_dir, changed_files),
            ))
        checks += self.plan(project_dir, files)

        results: List[CheckResult] = []
        for name, run_check in checks:
            logger.info(f"Project check: {name}")
            try:
                result = run_check()
            except ToolNotAvailableError as e:
                result = CheckResult(name, False, str(e), environment_error=True)
            result.name = name
            if not result.success and not result.environment_error:
                mentioned = self._mentioned_files(result.output, project_dir, files)
                result.files = list(dict.fromkeys(result.files + mentioned))
            results.append(result)
            if not result.success:
                break
        return results

    def plan(self, project_dir: Path, files: List[str]) -> List[Check]:
        """List the checks that apply to this project, in execution order."""
        extensions = {PurePosixPath(f).suffix.lower() for f in files}
        top_level = {f for f in files if "/" not in f}
        checks: List[Check] = []

        if ".py" in extensions or "requirements.txt" in top_level:
            checks += self._python_checks(project_dir, files, top_level)
        if "package.json" in top_level or extensions & {".js", ".mjs", ".cjs", ".ts", ".tsx"}:
            checks += self._node_checks(project_dir, files, top_level)
        if ".java" in extensions:
            checks += self._java_checks(project_dir, files, top_level)
        if "go.mod" in top_level:
            checks += self._go_checks(project_dir, files)
        if "Cargo.toml" in top_level:
            checks += self._rust_checks(project_dir)
        if ".php" in extensions or "composer.json" in top_level:
            checks += self._php_checks(project_dir, files, top_level)
        if ".rb" in extensions or "Gemfile" in top_level:
            checks += self._ruby_checks(project_dir, files, top_level)
        if any(f.endswith((".csproj", ".sln")) for f in files):
            checks += self._dotnet_checks(project_dir, files)
        return checks

    # ---------------------------------------------------------------- helpers

    def _env(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        """Environment for project commands, isolated from this tool's own setup."""
        env = dict(os.environ)
        for name in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PYTHONSTARTUP"):
            env.pop(name, None)
        env.update({
            "PYTHONDONTWRITEBYTECODE": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "PIP_NO_INPUT": "1",
            "CI": "true",
            "npm_config_fund": "false",
            "npm_config_audit": "false",
            "npm_config_update_notifier": "false",
        })
        env.update(extra or {})
        return env

    def _run(
        self,
        command: List[str],
        cwd: Path,
        timeout: int,
        env: Optional[Dict[str, str]] = None,
    ) -> _Run:
        logger.debug(f"Running: {' '.join(command)} (cwd={cwd})")
        try:
            proc = subprocess.run(
                command,
                cwd=cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=env or self._env(),
            )
        except subprocess.TimeoutExpired as e:
            out = (e.stdout or "") if isinstance(e.stdout, str) else ""
            return _Run(None, out, timed_out=True)
        except OSError as e:
            raise ToolNotAvailableError(f"Could not run {command[0]}: {e}") from e
        output = "\n".join(p for p in (proc.stdout, proc.stderr) if p and p.strip())
        return _Run(proc.returncode, output)

    def _command_check(
        self,
        command: Callable[[], List[str]],
        cwd: Path,
        timeout: int,
        files_on_error: Optional[List[str]] = None,
        env: Optional[Dict[str, str]] = None,
        installs: bool = False,
        ok_codes: Tuple[int, ...] = (0,),
    ) -> CheckResult:
        """Run one command; installs=True treats network failures and timeouts
        as environment problems instead of code problems."""
        cmd = command()
        run = self._run(cmd, cwd, timeout, env)
        if run.timed_out:
            message = f"`{' '.join(cmd)}` did not finish within {timeout}s.\n{run.output}"
            return CheckResult("", False, trim_output(message), environment_error=installs,
                               files=list(files_on_error or []))
        if run.returncode in ok_codes:
            return CheckResult("", True, trim_output(run.output, 2000))
        network = installs and bool(NETWORK_ERROR.search(run.output))
        return CheckResult(
            "", False, trim_output(run.output) or f"Exited with code {run.returncode}",
            environment_error=network, files=list(files_on_error or []),
        )

    def _mentioned_files(self, output: str, project_dir: Path, files: List[str]) -> List[str]:
        """Project files that appear in an error output."""
        if not output:
            return []
        basenames: Dict[str, List[str]] = {}
        for rel in files:
            basenames.setdefault(PurePosixPath(rel).name, []).append(rel)
        mentioned = []
        for rel in files:
            native = str(Path(rel))
            name = PurePosixPath(rel).name
            if (rel in output or native in output or str(project_dir / native) in output
                    or (len(basenames[name]) == 1 and len(name) > 4
                        and re.search(rf"(?<![\w.-]){re.escape(name)}\b", output))):
                mentioned.append(rel)
        return mentioned

    def _check_syntax(self, project_dir: Path, changed: List[str]) -> CheckResult:
        errors = []
        for rel in changed:
            language = EXTENSION_LANGUAGES.get(PurePosixPath(rel).suffix.lower())
            path = project_dir / rel
            if language is None or not path.exists():
                continue
            result = self.syntax.validate(path.read_text(encoding="utf-8"), language, rel)
            if result.environment_error:
                return CheckResult("", False, result.error_message, environment_error=True)
            if not result.success:
                errors.append((rel, result.error_message))
        if not errors:
            return CheckResult("", True)
        output = "\n\n".join(f"### {rel}\n{trim_output(msg, 3000)}" for rel, msg in errors)
        return CheckResult("", False, output, files=[rel for rel, _ in errors])

    # ----------------------------------------------------------------- python

    @staticmethod
    def _venv_python(project_dir: Path) -> Path:
        if os.name == "nt":
            return project_dir / ".venv" / "Scripts" / "python.exe"
        return project_dir / ".venv" / "bin" / "python"

    def _python_checks(self, project_dir: Path, files: List[str], top_level) -> List[Check]:
        venv_python = self._venv_python(project_dir)
        checks: List[Check] = [("python: create virtual environment (.venv)",
                                lambda: self._python_venv(project_dir))]
        if "requirements.txt" in top_level:
            checks.append(("python: install requirements.txt", lambda: self._command_check(
                lambda: [str(venv_python), "-m", "pip", "install", "-r", "requirements.txt"],
                project_dir, self.config.install_timeout,
                files_on_error=["requirements.txt"], installs=True,
            )))
        modules = [f for f in files if f.endswith(".py")]
        if modules:
            checks.append(("python: import every module",
                           lambda: self._python_imports(project_dir, modules)))
        tests = [f for f in modules
                 if PurePosixPath(f).name.startswith("test_") or f.endswith("_test.py")]
        if tests:
            checks.append(("python: run tests (pytest)",
                           lambda: self._python_tests(project_dir)))
        return checks

    def _python_venv(self, project_dir: Path) -> CheckResult:
        if self._venv_python(project_dir).exists():
            return CheckResult("", True, "already exists", skipped=True)
        python = self.syntax._tool("python")
        result = self._command_check(
            lambda: [python, "-m", "venv", ".venv"], project_dir,
            self.config.install_timeout, installs=True,
        )
        result.environment_error = not result.success
        return result

    def _python_imports(self, project_dir: Path, modules: List[str]) -> CheckResult:
        venv_python = str(self._venv_python(project_dir))
        failures, failed_files, skipped = [], [], []
        timeout = self.config.validation_timeout
        for rel in modules:
            path = PurePosixPath(rel)
            if path.name in SKIP_IMPORT_FILES or SKIP_IMPORT_DIRS & set(path.parts[:-1]):
                continue
            module = python_module_name(rel)
            if module is None:
                skipped.append(rel)
                continue
            run = self._run([venv_python, "-c", IMPORT_SNIPPET, module], project_dir, timeout)
            if run.timed_out:
                failures.append(
                    f"### {rel} (module {module})\nImporting it did not finish within {timeout}s: "
                    "the module probably starts a server or waits for input when imported. "
                    "Guard the entry point with `if __name__ == '__main__':`."
                )
                failed_files.append(rel)
            elif run.returncode != 0:
                failures.append(f"### {rel} (module {module})\n{clean_python_traceback(run.output)}")
                failed_files.append(rel)
        note = f"\n(not importable by name, skipped: {', '.join(skipped)})" if skipped else ""
        if not failures:
            return CheckResult("", True, f"{len(modules)} modules imported{note}")
        return CheckResult("", False, trim_output("\n\n".join(failures)) + note, files=failed_files)

    def _python_tests(self, project_dir: Path) -> CheckResult:
        venv_python = str(self._venv_python(project_dir))
        has_pytest = self._run([venv_python, "-c", "import pytest"], project_dir, 60)
        if has_pytest.returncode != 0:
            install = self._command_check(
                lambda: [venv_python, "-m", "pip", "install", "pytest"],
                project_dir, self.config.install_timeout, installs=True,
            )
            if not install.success:
                install.environment_error = True
                return install
        # exit code 5 = no tests collected
        return self._command_check(
            lambda: [venv_python, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--color=no"],
            project_dir, self.config.test_timeout, ok_codes=(0, 5),
        )

    # ------------------------------------------------------------------- node

    def _node_checks(self, project_dir: Path, files: List[str], top_level) -> List[Check]:
        checks: List[Check] = []
        scripts: Dict[str, str] = {}
        if "package.json" in top_level:
            try:
                package = json.loads((project_dir / "package.json").read_text(encoding="utf-8"))
                scripts = package.get("scripts") or {}
            except (json.JSONDecodeError, AttributeError) as e:
                error = f"package.json is not valid JSON: {e}"
                return [("node: read package.json",
                         lambda: CheckResult("", False, error, files=["package.json"]))]
            checks.append(("node: install dependencies (npm install)", lambda: self._command_check(
                lambda: [self.syntax._tool("npm"), "install"], project_dir,
                self.config.install_timeout, files_on_error=["package.json"], installs=True,
            )))

        ts_files = [f for f in files if f.endswith((".ts", ".tsx")) and not f.endswith(".d.ts")]
        if ts_files:
            checks.append(("typescript: type check (tsc --noEmit)",
                           lambda: self._typescript(project_dir, ts_files, top_level)))
        if "build" in scripts:
            checks.append(("node: build (npm run build)", lambda: self._command_check(
                lambda: [self.syntax._tool("npm"), "run", "build"], project_dir,
                self.config.test_timeout,
            )))
        test_script = scripts.get("test", "")
        if test_script and "no test specified" not in test_script:
            checks.append(("node: run tests (npm test)", lambda: self._command_check(
                lambda: [self.syntax._tool("npm"), "test"], project_dir,
                self.config.test_timeout,
            )))
        return checks

    def _typescript(self, project_dir: Path, ts_files: List[str], top_level) -> CheckResult:
        local = project_dir / "node_modules" / ".bin" / ("tsc.cmd" if os.name == "nt" else "tsc")
        if not local.exists():
            return CheckResult(
                "", False,
                "The TypeScript compiler is not installed in the project. Add \"typescript\" "
                "(and the @types packages the code needs) to devDependencies in package.json, "
                "creating package.json if the project has none.",
                files=["package.json"] if "package.json" in top_level else [],
            )
        if "tsconfig.json" in top_level:
            command = [str(local), "--noEmit", "-p", "."]
        else:
            command = [str(local), "--noEmit", "--skipLibCheck", "--target", "es2022",
                       "--module", "esnext", "--moduleResolution", "bundler",
                       "--esModuleInterop", "--jsx", "react-jsx", *ts_files]
        return self._command_check(lambda: command, project_dir, self.config.test_timeout)

    # ------------------------------------------------------------------- java

    def _java_checks(self, project_dir: Path, files: List[str], top_level) -> List[Check]:
        if "pom.xml" in top_level:
            return [("java: build and test (mvn test)", lambda: self._command_check(
                lambda: [self.syntax._tool("maven"), "-B", "-q", "test"], project_dir,
                self.config.install_timeout, files_on_error=["pom.xml"], installs=True,
            ))]
        if top_level & {"build.gradle", "build.gradle.kts"}:
            return [("java: build and test (gradle build)", lambda: self._command_check(
                lambda: [self.syntax._tool("gradle"), "build", "--console=plain"], project_dir,
                self.config.install_timeout, installs=True,
            ))]
        java_files = [f for f in files if f.endswith(".java")]
        return [("java: compile all files together (javac)",
                 lambda: self._javac_all(project_dir, java_files))]

    def _javac_all(self, project_dir: Path, java_files: List[str]) -> CheckResult:
        with tempfile.TemporaryDirectory(prefix="codegen_javac_") as out:
            return self._command_check(
                lambda: [self.syntax._tool("javac"), "-d", out, *java_files],
                project_dir, self.config.test_timeout,
            )

    # --------------------------------------------------------------------- go

    def _go_checks(self, project_dir: Path, files: List[str]) -> List[Check]:
        go = lambda: self.syntax._tool("go")  # noqa: E731
        checks: List[Check] = [
            ("go: download modules (go mod tidy)", lambda: self._command_check(
                lambda: [go(), "mod", "tidy"], project_dir, self.config.install_timeout,
                files_on_error=["go.mod"], installs=True)),
            ("go: build (go build ./...)", lambda: self._command_check(
                lambda: [go(), "build", "./..."], project_dir, self.config.test_timeout)),
            ("go: vet (go vet ./...)", lambda: self._command_check(
                lambda: [go(), "vet", "./..."], project_dir, self.config.test_timeout)),
        ]
        if any(f.endswith("_test.go") for f in files):
            checks.append(("go: run tests (go test ./...)", lambda: self._command_check(
                lambda: [go(), "test", "./..."], project_dir, self.config.test_timeout)))
        return checks

    # ------------------------------------------------------------------- rust

    def _rust_checks(self, project_dir: Path) -> List[Check]:
        cargo = lambda: self.syntax._tool("cargo")  # noqa: E731
        return [
            ("rust: build (cargo build)", lambda: self._command_check(
                lambda: [cargo(), "build", "--quiet"], project_dir,
                self.config.install_timeout, installs=True)),
            ("rust: run tests (cargo test)", lambda: self._command_check(
                lambda: [cargo(), "test", "--quiet"], project_dir, self.config.test_timeout)),
        ]

    # -------------------------------------------------------------------- php

    def _php_checks(self, project_dir: Path, files: List[str], top_level) -> List[Check]:
        checks: List[Check] = []
        if "composer.json" in top_level:
            checks.append(("php: install dependencies (composer install)",
                           lambda: self._command_check(
                               lambda: [self.syntax._tool("composer"), "install",
                                        "--no-interaction", "--no-progress"],
                               project_dir, self.config.install_timeout,
                               files_on_error=["composer.json"], installs=True)))
        php_files = [f for f in files if f.endswith(".php")]
        if php_files:
            checks.append(("php: lint every file (php -l)",
                           lambda: self._lint_each(project_dir, php_files, "php", ["-l"])))
        checks.append(("php: run tests (phpunit)", lambda: self._phpunit(project_dir)))
        return checks

    def _phpunit(self, project_dir: Path) -> CheckResult:
        phpunit = project_dir / "vendor" / "bin" / "phpunit"
        if not phpunit.exists() or not (project_dir / "tests").is_dir():
            return CheckResult("", True, "no phpunit tests", skipped=True)
        return self._command_check(
            lambda: [self.syntax._tool("php"), str(phpunit)], project_dir,
            self.config.test_timeout,
        )

    # ------------------------------------------------------------------- ruby

    def _ruby_checks(self, project_dir: Path, files: List[str], top_level) -> List[Check]:
        # BUNDLE_PATH keeps the gems inside the project (vendor/bundle)
        bundle_env = self._env({"BUNDLE_PATH": str(project_dir / "vendor" / "bundle")})
        checks: List[Check] = []
        if "Gemfile" in top_level:
            checks.append(("ruby: install gems (bundle install)", lambda: self._command_check(
                lambda: [self.syntax._tool("bundle"), "install"], project_dir,
                self.config.install_timeout, files_on_error=["Gemfile"], env=bundle_env,
                installs=True)))
        rb_files = [f for f in files if f.endswith(".rb")]
        if rb_files:
            checks.append(("ruby: syntax of every file (ruby -c)",
                           lambda: self._lint_each(project_dir, rb_files, "ruby", ["-c"])))
        gemfile = project_dir / "Gemfile"
        if (project_dir / "spec").is_dir() and gemfile.exists() and "rspec" in gemfile.read_text():
            checks.append(("ruby: run tests (rspec)", lambda: self._command_check(
                lambda: [self.syntax._tool("bundle"), "exec", "rspec"], project_dir,
                self.config.test_timeout, env=bundle_env)))
        return checks

    def _lint_each(self, project_dir: Path, rel_files: List[str], tool: str,
                   args: List[str]) -> CheckResult:
        executable = self.syntax._tool(tool)
        failures, failed = [], []
        for rel in rel_files:
            run = self._run([executable, *args, rel], project_dir, self.config.validation_timeout)
            if run.timed_out or run.returncode != 0:
                failures.append(f"### {rel}\n{trim_output(run.output, 3000)}")
                failed.append(rel)
        if not failures:
            return CheckResult("", True)
        return CheckResult("", False, trim_output("\n\n".join(failures)), files=failed)

    # ----------------------------------------------------------------- dotnet

    def _dotnet_checks(self, project_dir: Path, files: List[str]) -> List[Check]:
        dotnet = lambda: self.syntax._tool("dotnet")  # noqa: E731
        checks: List[Check] = [("dotnet: build (dotnet build)", lambda: self._command_check(
            lambda: [dotnet(), "build"], project_dir, self.config.install_timeout,
            installs=True))]
        has_tests = any(
            f.endswith(".csproj")
            and "Microsoft.NET.Test.Sdk" in (project_dir / f).read_text(encoding="utf-8")
            for f in files
        )
        if has_tests:
            checks.append(("dotnet: run tests (dotnet test)", lambda: self._command_check(
                lambda: [dotnet(), "test"], project_dir, self.config.test_timeout)))
        return checks


class ProjectRepairer:
    """Validates a project and asks Gemini to fix it until the checks pass."""

    def __init__(self, config: Config, gemini_client, console: Optional[Console] = None):
        self.config = config
        self.gemini_client = gemini_client
        self.console = console or Console()
        self.validator = ProjectValidator(config)

    def validate_and_fix(
        self, project_dir: Path, project_description: str, fix: bool = True
    ) -> ProjectValidationOutcome:
        project_dir = project_dir.resolve()
        rounds: List[FixRound] = []
        changed: Optional[List[str]] = None
        max_rounds = self.config.project_fix_attempts if fix else 0

        self.console.print("\n[bold blue]🔎 Validating the whole project[/bold blue]")
        self.console.print(
            "[dim]Installs dependencies and runs the generated code (imports, build, tests).[/dim]"
        )

        while True:
            results = self.validator.run(project_dir, changed)
            self._print_results(results)
            failure = next((r for r in results if not r.success), None)

            if failure is None:
                outcome = ProjectValidationOutcome(True, results, rounds)
                break
            if failure.environment_error:
                outcome = ProjectValidationOutcome(
                    False, results, rounds,
                    "Environment problem (tool, network or install), not sent to Gemini.",
                )
                break
            if len(rounds) >= max_rounds:
                reason = ("Fixing disabled." if not fix else
                          f"Still failing after {max_rounds} fix round(s).")
                outcome = ProjectValidationOutcome(False, results, rounds, reason)
                break

            fix_round = FixRound(check=failure.name, error=failure.output)
            rounds.append(fix_round)
            self.console.print(
                f"[yellow]  ↻ Asking Gemini to fix it (round {len(rounds)}/{max_rounds})[/yellow]"
            )
            try:
                answer = self._ask_fix(project_dir, project_description, failure, rounds[:-1])
            except GeminiAPIError as e:
                self.console.print(f"[bold red]✗ Gemini API failure: {e}[/bold red]")
                outcome = ProjectValidationOutcome(False, results, rounds, f"Gemini API failure: {e}")
                break
            except GeminiEmptyResponseError as e:
                fix_round.explanation = f"(no usable answer: {e})"
                changed = None
                continue

            fix_round.explanation = answer.explanation
            changed, fix_round.rejected = self._apply(project_dir, answer)
            fix_round.files = changed
            self.console.print(f"[dim]  {answer.explanation}[/dim]")
            if changed:
                self.console.print(f"[dim]  Changed: {', '.join(changed)}[/dim]")

        self._write_report(project_dir, project_description, outcome)
        self._print_outcome(outcome, project_dir)
        return outcome

    # ---------------------------------------------------------------- helpers

    def _ask_fix(self, project_dir: Path, description: str, failure: CheckResult,
                 previous: List[FixRound]):
        files = project_files(project_dir)
        context = self._context_files(project_dir, files, failure.files)
        attempts = [f"{r.check}: {r.explanation}" for r in previous if r.explanation]
        return self.gemini_client.fix_project(
            description, failure.name, failure.output, files, context, attempts
        )

    def _context_files(self, project_dir: Path, files: List[str],
                       mentioned: List[str]) -> Dict[str, str]:
        """Files sent with a fix request: the ones in the error, the dependency
        manifests, then (if the error names no file) the remaining source files."""
        manifests = [f for f in files if f in MANIFEST_FILES or f.endswith(".csproj")]
        sources = [f for f in files if PurePosixPath(f).suffix.lower() in EXTENSION_LANGUAGES]
        ordered = list(dict.fromkeys(
            [f for f in mentioned if f in files] + manifests
            + ([] if mentioned else sources)
        ))
        context: Dict[str, str] = {}
        budget = MAX_CONTEXT_CHARS
        for rel in ordered:
            try:
                content = (project_dir / rel).read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            if len(content) > budget:
                context[rel] = "(omitted: too large for the request)"
                continue
            context[rel] = content
            budget -= len(content)
        return context

    def _apply(self, project_dir: Path, answer) -> Tuple[List[str], List[str]]:
        """Write Gemini's files, refusing paths outside the project's own files."""
        written, rejected = [], []
        for change in answer.files:
            rel = re.sub(r"^\./", "", change.path.strip().replace("\\", "/")) if change.path else ""
            path = PurePosixPath(rel)
            if (not rel or path.is_absolute() or ".." in path.parts
                    or re.match(r"^[A-Za-z]:", rel)
                    or set(path.parts) & IGNORED_DIRS or rel in INTERNAL_FILES):
                rejected.append(change.path)
                logger.warning(f"Rejected file from Gemini's fix: {change.path!r}")
                continue
            target = project_dir / Path(*path.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(change.content, encoding="utf-8")
            written.append(rel)
        return written, rejected

    def _print_results(self, results: List[CheckResult]):
        for r in results:
            if r.success:
                mark = "[dim]–[/dim]" if r.skipped else "[green]✓[/green]"
                self.console.print(f"  {mark} {r.name}")
            else:
                kind = "environment problem" if r.environment_error else "failed"
                self.console.print(f"  [red]✗ {r.name} ({kind})[/red]")
                self.console.print(f"[dim]{trim_output(r.output, 600)}[/dim]")

    def _print_outcome(self, outcome: ProjectValidationOutcome, project_dir: Path):
        if outcome.success:
            fixes = f" after {len(outcome.rounds)} fix round(s)" if outcome.rounds else ""
            self.console.print(f"[bold green]✓ Project validated{fixes}[/bold green]")
        else:
            self.console.print(f"[bold red]✗ Project validation failed: {outcome.stopped_reason}[/bold red]")
        self.console.print(f"[dim]Report: {project_dir / REPORT_FILE}[/dim]")

    def _write_report(self, project_dir: Path, description: str,
                      outcome: ProjectValidationOutcome):
        lines = [
            "# Validation report",
            "",
            f"- Project: {description}",
            f"- Date: {datetime.now().isoformat(timespec='seconds')}",
            f"- Result: {'PASSED' if outcome.success else 'FAILED'}",
        ]
        if outcome.stopped_reason:
            lines.append(f"- Reason: {outcome.stopped_reason}")
        lines += ["", "## Checks (last run)", ""]
        for r in outcome.results:
            status = "skipped" if r.skipped else ("ok" if r.success else
                     ("environment problem" if r.environment_error else "FAILED"))
            lines.append(f"- {r.name}: {status}")
        failure = next((r for r in outcome.results if not r.success), None)
        if failure:
            lines += ["", "## Error", "", "```", trim_output(failure.output), "```"]
        if outcome.rounds:
            lines += ["", "## Fix rounds", ""]
            for i, r in enumerate(outcome.rounds, 1):
                lines.append(f"### {i}. {r.check}")
                lines.append("")
                lines.append(r.explanation or "(no explanation)")
                if r.files:
                    lines.append(f"\nChanged: {', '.join(r.files)}")
                if r.rejected:
                    lines.append(f"\nRejected paths: {', '.join(map(str, r.rejected))}")
                lines.append("")
        (project_dir / REPORT_FILE).write_text("\n".join(lines) + "\n", encoding="utf-8")
