"""
Configuration module for Gemini Code Generator.

Values come from the process environment first, then from the .env file.
The .env file is read WITHOUT copying it into os.environ, so nothing in it
leaks into the compilers and interpreters started during validation.
"""

import os
from pathlib import Path
from typing import Dict, List, Optional

from dotenv import dotenv_values, find_dotenv
from pydantic import BaseModel, Field

DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"

# Tool name -> environment variable holding the path to its executable.
# The BIN_ prefix is not used by any language toolchain, unlike the old names
# (NODE_PATH, GEM_PATH, BUNDLE_PATH, PIP_PATH, ...), which those tools read
# with a different meaning.
TOOL_ENV_VARS: Dict[str, str] = {
    "python": "BIN_PYTHON",
    "pip": "BIN_PIP",
    "node": "BIN_NODE",
    "npm": "BIN_NPM",
    "npx": "BIN_NPX",
    "java": "BIN_JAVA",
    "javac": "BIN_JAVAC",
    "maven": "BIN_MAVEN",
    "gradle": "BIN_GRADLE",
    "dotnet": "BIN_DOTNET",
    "php": "BIN_PHP",
    "composer": "BIN_COMPOSER",
    "go": "BIN_GO",
    "cargo": "BIN_CARGO",
    "rustc": "BIN_RUSTC",
    "ruby": "BIN_RUBY",
    "gem": "BIN_GEM",
    "bundle": "BIN_BUNDLE",
}

# Names used by earlier versions of this project. They are still honoured,
# but only when written in the .env file: in the process environment they
# usually belong to the toolchains (e.g. NODE_PATH is Node's module path).
LEGACY_TOOL_ENV_VARS: Dict[str, str] = {
    tool: f"{tool.upper()}_PATH" for tool in TOOL_ENV_VARS
}


class LanguagePaths(BaseModel):
    """Paths to language compilers and interpreters (None = look up on PATH)."""

    python: Optional[str] = None
    pip: Optional[str] = None
    node: Optional[str] = None
    npm: Optional[str] = None
    npx: Optional[str] = None
    java: Optional[str] = None
    javac: Optional[str] = None
    maven: Optional[str] = None
    gradle: Optional[str] = None
    dotnet: Optional[str] = None
    php: Optional[str] = None
    composer: Optional[str] = None
    go: Optional[str] = None
    cargo: Optional[str] = None
    rustc: Optional[str] = None
    ruby: Optional[str] = None
    gem: Optional[str] = None
    bundle: Optional[str] = None


class Config(BaseModel):
    """Application configuration."""

    # Gemini API
    gemini_api_key: str
    gemini_model: str = DEFAULT_GEMINI_MODEL
    gemini_api_retries: int = 4

    # Language paths
    language_paths: LanguagePaths = Field(default_factory=LanguagePaths)

    # Output configuration
    generated_code_dir: Path = Path("./generated")
    max_retry_attempts: int = 5
    validation_timeout: int = 30

    # Whole-project validation (dependencies, imports/build, tests)
    project_validation: bool = True
    project_fix_attempts: int = 5
    install_timeout: int = 600
    test_timeout: int = 300

    # Logging
    log_level: str = "INFO"
    log_file: Path = Path("./gemini-code-generator.log")

    # Messages about the configuration (e.g. legacy variable names in use)
    warnings: List[str] = Field(default_factory=list)


def _read_env_file(env_file: Optional[str] = None) -> Dict[str, str]:
    """Read the .env file into a dict without touching os.environ."""
    path = env_file or find_dotenv(usecwd=True) or find_dotenv()
    if not path:
        return {}
    return {k: v for k, v in dotenv_values(path).items() if v is not None}


def load_config(env_file: Optional[str] = None) -> Config:
    """
    Load configuration from the environment and the .env file.

    Raises:
        ValueError: If required configuration is missing
    """
    file_values = _read_env_file(env_file)

    def get(name: str, default: Optional[str] = None) -> Optional[str]:
        value = os.environ.get(name) or file_values.get(name)
        return value if value not in (None, "") else default

    api_key = get("GEMINI_API_KEY")
    if not api_key or api_key == "your_gemini_api_key_here":
        raise ValueError(
            "GEMINI_API_KEY not found in environment variables. "
            "Please copy .env.example to .env and set your API key."
        )

    warnings: List[str] = []
    paths: Dict[str, Optional[str]] = {}
    for tool, var in TOOL_ENV_VARS.items():
        value = get(var)
        legacy = LEGACY_TOOL_ENV_VARS[tool]
        if value is None and file_values.get(legacy):
            value = file_values[legacy]
            warnings.append(f"{legacy} is deprecated in .env; rename it to {var}.")
        paths[tool] = value

    config = Config(
        gemini_api_key=api_key,
        gemini_model=get("GEMINI_MODEL", DEFAULT_GEMINI_MODEL),
        gemini_api_retries=int(get("GEMINI_API_RETRIES", "4")),
        language_paths=LanguagePaths(**paths),
        generated_code_dir=Path(get("GENERATED_CODE_DIR", "./generated")),
        max_retry_attempts=int(get("MAX_RETRY_ATTEMPTS", "5")),
        validation_timeout=int(get("VALIDATION_TIMEOUT", "30")),
        project_validation=get("PROJECT_VALIDATION", "true").strip().lower()
        not in ("0", "false", "no", "off"),
        project_fix_attempts=int(get("PROJECT_FIX_ATTEMPTS", "5")),
        install_timeout=int(get("INSTALL_TIMEOUT", "600")),
        test_timeout=int(get("TEST_TIMEOUT", "300")),
        log_level=get("LOG_LEVEL", "INFO"),
        log_file=Path(get("LOG_FILE", "./gemini-code-generator.log")),
        warnings=warnings,
    )

    config.generated_code_dir.mkdir(parents=True, exist_ok=True)
    return config


# Global config instance
_config: Optional[Config] = None


def get_config() -> Config:
    """Get the global configuration instance."""
    global _config
    if _config is None:
        _config = load_config()
    return _config
