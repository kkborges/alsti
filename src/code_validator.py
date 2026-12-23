"""
Code validator and compiler.
Validates generated code by compiling it and capturing errors.

Every check runs inside its own temporary directory (also used as the working
directory), so compilers never leave files in the project or the current
directory. The temporary file gets the real name of the generated file.
"""

import re
import shutil
import subprocess
import tempfile
from enum import Enum
from pathlib import Path
from typing import List, Optional

from loguru import logger

from .config import TOOL_ENV_VARS, Config


class Language(str, Enum):
    """Supported programming languages."""

    PYTHON = "python"
    JAVASCRIPT = "javascript"
    TYPESCRIPT = "typescript"
    JAVA = "java"
    CSHARP = "csharp"
    PHP = "php"
    GO = "go"
    RUST = "rust"
    RUBY = "ruby"


class ValidationResult:
    """Result of code validation.

    environment_error=True means the check could not run (missing or broken
    compiler/interpreter). It is not a problem in the code, so it must not be
    sent to Gemini for fixing.
    """

    def __init__(
        self,
        success: bool,
        error_message: Optional[str] = None,
        environment_error: bool = False,
    ):
        self.success = success
        self.error_message = error_message
        self.environment_error = environment_error

    def __str__(self):
        if self.success:
            return "Validation successful"
        return f"Validation failed: {self.error_message}"


class ToolNotAvailableError(Exception):
    """A compiler/interpreter needed for validation cannot be run."""


class CodeValidator:
    """Validates code by compiling/running it."""

    # Files that should skip validation (configuration/dependency files)
    SKIP_VALIDATION_PATTERNS = [
        'requirements.txt',
        'package.json',
        'package-lock.json',
        'composer.json',
        'composer.lock',
        'Gemfile',
        'Gemfile.lock',
        'Cargo.toml',
        'Cargo.lock',
        'go.mod',
        'go.sum',
        'pom.xml',
        'build.gradle',
        'build.gradle.kts',
        '.csproj',
        '.sln',
        '.env',
        '.env.example',
        '.gitignore',
        'Dockerfile',
        'docker-compose.yml',
        'README.md',
        '.md',  # All markdown files
        '.txt',  # All text files (unless it's a specific language file)
        '.json',  # JSON files (configuration)
        '.yml',
        '.yaml',
        '.xml',
        '.toml',
        '.ini',
        '.cfg',
    ]

    # Default file name when the step has none, per language
    DEFAULT_FILENAMES = {
        Language.PYTHON: "main.py",
        Language.JAVASCRIPT: "main.js",
        Language.TYPESCRIPT: "main.ts",
        Language.JAVA: "Main.java",
        Language.CSHARP: "Program.cs",
        Language.PHP: "main.php",
        Language.GO: "main.go",
        Language.RUST: "lib.rs",
        Language.RUBY: "main.rb",
    }

    def __init__(self, config: Config):
        """
        Initialize code validator.

        Args:
            config: Application configuration
        """
        self.config = config
        self.language_paths = config.language_paths

    def should_skip_validation(self, filename: str) -> bool:
        """
        Check if a file should skip validation (config/dependency files).

        Args:
            filename: Filename to check

        Returns:
            True if validation should be skipped
        """
        filename_lower = filename.lower()
        base_filename = Path(filename).name.lower()

        for pattern in self.SKIP_VALIDATION_PATTERNS:
            pattern_lower = pattern.lower()

            if pattern_lower.startswith('.'):
                # Extension pattern
                if filename_lower.endswith(pattern_lower):
                    return True
            else:
                # Check if pattern matches the base filename or is contained in full path
                if base_filename == pattern_lower or pattern_lower in filename_lower:
                    return True

        return False

    def validate(
        self, code: str, language: Language, filename: Optional[str] = None
    ) -> ValidationResult:
        """
        Validate code by attempting to compile it.

        Args:
            code: Code to validate
            language: Programming language
            filename: Name of the generated file (used for the temporary copy)

        Returns:
            ValidationResult with success status and error message if any
        """
        if filename and self.should_skip_validation(filename):
            logger.info(f"Skipping validation for configuration file: {filename}")
            return ValidationResult(True, None)

        validators = {
            Language.PYTHON: self._validate_python,
            Language.JAVASCRIPT: self._validate_javascript,
            Language.TYPESCRIPT: self._validate_typescript,
            Language.JAVA: self._validate_java,
            Language.CSHARP: self._validate_csharp,
            Language.PHP: self._validate_php,
            Language.GO: self._validate_go,
            Language.RUST: self._validate_rust,
            Language.RUBY: self._validate_ruby,
        }
        validator = validators.get(language)
        if validator is None:
            return ValidationResult(
                False, f"Unsupported language: {language}", environment_error=True
            )

        logger.info(f"Validating {language.value} code...")
        try:
            with tempfile.TemporaryDirectory(prefix="codegen_validate_") as tmp:
                workdir = Path(tmp)
                source = workdir / self._temp_name(code, language, filename)
                source.write_text(code, encoding="utf-8")
                return validator(source, workdir)
        except ToolNotAvailableError as e:
            logger.error(str(e))
            return ValidationResult(False, str(e), environment_error=True)

    # ------------------------------------------------------------------ helpers

    def _temp_name(self, code: str, language: Language, filename: Optional[str]) -> str:
        """Name of the temporary source file (keeps the generated file's name)."""
        if filename:
            return Path(filename).name
        if language == Language.JAVA:
            # Java requires the file to be named after its public type
            match = re.search(
                r"\bpublic\s+(?:(?:abstract|final|sealed|non-sealed|static|strictfp)\s+)*"
                r"(?:class|interface|enum|record|@interface)\s+(\w+)",
                code,
            )
            if match:
                return f"{match.group(1)}.java"
        return self.DEFAULT_FILENAMES[language]

    # Commands tried, in order, when a tool has no path configured
    DEFAULT_COMMANDS = {
        "python": ["python3", "python"],
        "pip": ["pip3", "pip"],
        "maven": ["mvn"],
    }

    def _tool(self, tool: str) -> str:
        """Return the executable for a tool, or raise ToolNotAvailableError."""
        var = TOOL_ENV_VARS[tool]
        configured = getattr(self.language_paths, tool)
        if configured:
            resolved = shutil.which(str(Path(configured).expanduser()))
            if resolved is None:
                raise ToolNotAvailableError(
                    f"'{configured}' (set in {var}) is not an executable file. "
                    f"Fix {var} in .env."
                )
            return resolved

        commands = self.DEFAULT_COMMANDS.get(tool, [tool])
        for command in commands:
            resolved = shutil.which(command)
            if resolved:
                return resolved
        raise ToolNotAvailableError(
            f"'{commands[0]}' was not found on PATH. Install it or set {var} in .env."
        )

    def _run_command(self, command: List[str], cwd: Path) -> ValidationResult:
        """Run a validation command inside the temporary directory."""
        try:
            result = subprocess.run(
                command,
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=self.config.validation_timeout,
            )
        except subprocess.TimeoutExpired:
            return ValidationResult(
                False,
                f"Validation command timed out after {self.config.validation_timeout}s: "
                f"{' '.join(command)}",
                environment_error=True,
            )
        except OSError as e:
            return ValidationResult(
                False, f"Could not run {command[0]}: {e}", environment_error=True
            )

        if result.returncode == 0:
            return ValidationResult(True, None)
        output = (result.stderr or result.stdout or "").strip()
        return ValidationResult(False, output or f"Exited with code {result.returncode}")

    # --------------------------------------------------------------- languages

    def _validate_python(self, source: Path, workdir: Path) -> ValidationResult:
        return self._run_command(
            [self._tool("python"), "-m", "py_compile", source.name], workdir
        )

    def _validate_javascript(self, source: Path, workdir: Path) -> ValidationResult:
        return self._run_command([self._tool("node"), "--check", source.name], workdir)

    def _validate_typescript(self, source: Path, workdir: Path) -> ValidationResult:
        return self._run_command(
            [self._tool("npx"), "tsc", "--noEmit", source.name], workdir
        )

    def _validate_java(self, source: Path, workdir: Path) -> ValidationResult:
        out = workdir / "classes"
        out.mkdir()
        return self._run_command(
            [self._tool("javac"), "-d", str(out), source.name], workdir
        )

    def _validate_csharp(self, source: Path, workdir: Path) -> ValidationResult:
        csproj = workdir / "temp.csproj"
        csproj.write_text(
            '<?xml version="1.0" encoding="utf-8"?>'
            '<Project Sdk="Microsoft.NET.Sdk">'
            "<PropertyGroup>"
            "<OutputType>Exe</OutputType>"
            "<TargetFramework>net6.0</TargetFramework>"
            "</PropertyGroup>"
            "</Project>"
        )
        return self._run_command([self._tool("dotnet"), "build", csproj.name], workdir)

    def _validate_php(self, source: Path, workdir: Path) -> ValidationResult:
        return self._run_command([self._tool("php"), "-l", source.name], workdir)

    def _validate_go(self, source: Path, workdir: Path) -> ValidationResult:
        return self._run_command(
            [self._tool("go"), "build", "-o", str(workdir / "build_output"), source.name],
            workdir,
        )

    def _validate_rust(self, source: Path, workdir: Path) -> ValidationResult:
        return self._run_command(
            [
                self._tool("rustc"),
                "--crate-type", "lib",
                "--edition", "2021",
                "--out-dir", str(workdir / "build_output"),
                source.name,
            ],
            workdir,
        )

    def _validate_ruby(self, source: Path, workdir: Path) -> ValidationResult:
        return self._run_command([self._tool("ruby"), "-c", source.name], workdir)
