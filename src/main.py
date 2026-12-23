"""
Main CLI application for Gemini Code Generator.
"""

import sys
import json
from pathlib import Path
from typing import List
import click
from loguru import logger
from rich.console import Console

from .config import get_config
from .code_generator import CodeGenerator, ProjectStep
from .code_validator import Language
from .gemini_client import GeminiClient


console = Console()


def setup_logging(log_level: str, log_file: Path):
    """Setup logging configuration."""
    logger.remove()  # Remove default handler
    logger.add(sys.stderr, level=log_level, colorize=True)
    logger.add(log_file, level=log_level, rotation="10 MB")


def show_config_warnings(config) -> None:
    """Print configuration warnings (e.g. old variable names in .env)."""
    for warning in config.warnings:
        console.print(f"[yellow]⚠ {warning}[/yellow]")


@click.group()
@click.version_option(version="1.0.0")
def cli():
    """
    Gemini Code Generator - Generate code using AI with automatic validation and fixing.

    This tool uses Google's Gemini AI to generate code step-by-step,
    validates each step by compiling/running the code, and automatically
    fixes errors by sending them back to the AI.
    """
    pass


@cli.command()
@click.argument("project_file", type=click.Path(exists=True))
@click.option(
    "--description",
    "-d",
    help="Project description (overrides file)",
    default=None,
)
@click.option(
    "--skip-project-validation",
    is_flag=True,
    help="Do not install dependencies, import/build the project or run its tests at the end",
)
def generate(project_file: str, description: str, skip_project_validation: bool):
    """
    Generate a project from a JSON specification file.

    PROJECT_FILE should be a JSON file containing:
    - name: (Optional) Project folder name. If not provided, uses the JSON filename.
    - description: Overall project description
    - language: Default programming language
    - steps: Array of steps with name, description, language, filename, and dependencies

    Example:
    {
        "name": "sales_system",
        "description": "Web application for sales control",
        "language": "python",
        "steps": [
            {
                "name": "Database Models",
                "description": "Create SQLAlchemy models for products, suppliers, etc.",
                "language": "python",
                "filename": "models.py",
                "dependencies": []
            }
        ]
    }

    Generated files will be saved to: generated/<project_name>/
    """
    try:
        # Load configuration
        config = get_config()
        setup_logging(config.log_level, config.log_file)
        show_config_warnings(config)

        console.print("[bold]Gemini Code Generator[/bold]", style="blue")
        console.print("=" * 50 + "\n")

        # Load project specification
        with open(project_file, "r") as f:
            project_spec = json.load(f)

        project_description = description or project_spec.get("description", "")
        if not project_description:
            console.print("[red]Error: No project description provided[/red]")
            sys.exit(1)

        # Get project name (from JSON or filename)
        project_name = project_spec.get("name")
        if not project_name:
            # Use filename without extension as project name
            project_name = Path(project_file).stem

        # Parse steps
        steps = parse_steps(
            project_spec.get("steps", []),
            default_language=project_spec.get("language") or "python",
        )
        if not steps:
            console.print("[red]Error: No steps defined in project file[/red]")
            sys.exit(1)

        # Generate project
        generator = CodeGenerator(config)
        results = generator.generate_project(
            project_description, steps, project_name,
            validate_project=False if skip_project_validation else None,
        )

        # Exit with error code if any step or the project validation failed
        if not generation_succeeded(results, generator.project_outcome):
            sys.exit(1)

    except ValueError as e:
        console.print(f"[red]Configuration error: {e}[/red]")
        console.print(
            "\n[yellow]Hint: Copy .env.example to .env and set your GEMINI_API_KEY[/yellow]"
        )
        sys.exit(1)
    except Exception as e:
        console.print(f"[red]Error: {e}[/red]")
        logger.exception("Fatal error")
        sys.exit(1)


@cli.command()
@click.option(
    "--description",
    "-d",
    required=True,
    help="Description of what to generate",
)
@click.option(
    "--language",
    "-l",
    type=click.Choice([lang.value for lang in Language]),
    default="python",
    help="Programming language",
)
@click.option(
    "--filename",
    "-f",
    required=True,
    help="Output filename",
)
@click.option(
    "--skip-project-validation",
    is_flag=True,
    help="Do not install dependencies, import/build the project or run its tests at the end",
)
def quick(description: str, language: str, filename: str, skip_project_validation: bool):
    """
    Quickly generate a single file without a project specification.

    Example:
    python -m src.main quick -d "Create a REST API with Flask" -l python -f app.py
    """
    try:
        # Load configuration
        config = get_config()
        setup_logging(config.log_level, config.log_file)
        show_config_warnings(config)

        console.print("[bold]Gemini Code Generator - Quick Mode[/bold]", style="blue")
        console.print("=" * 50 + "\n")

        # Create a single step
        step = ProjectStep(
            name="Quick Generation",
            description=description,
            language=Language(language),
            filename=filename,
        )

        # Generate project name from filename (without extension)
        project_name = Path(filename).stem

        # Generate
        generator = CodeGenerator(config)
        results = generator.generate_project(
            description, [step], project_name,
            validate_project=False if skip_project_validation else None,
        )

        if not generation_succeeded(results, generator.project_outcome):
            sys.exit(1)

    except ValueError as e:
        console.print(f"[red]Configuration error: {e}[/red]")
        console.print(
            "\n[yellow]Hint: Copy .env.example to .env and set your GEMINI_API_KEY[/yellow]"
        )
        sys.exit(1)
    except Exception as e:
        console.print(f"[red]Error: {e}[/red]")
        logger.exception("Fatal error")
        sys.exit(1)


@cli.command()
@click.argument("project_dir", type=click.Path(exists=True, file_okay=False))
@click.option("--no-fix", is_flag=True, help="Only report problems; do not ask Gemini to fix them")
@click.option("--description", "-d", default=None,
              help="Project description (default: the one recorded when it was generated)")
def validate(project_dir: str, no_fix: bool, description: str):
    """
    Validate an already generated project and fix it with Gemini.

    Installs the dependencies, imports/builds every file, runs the tests and,
    while something fails, sends the error to Gemini and applies its fix.

    Example:
    python -m src.main validate generated/sales_control_system
    """
    from .project_validator import METADATA_FILE, ProjectRepairer

    try:
        config = get_config()
        setup_logging(config.log_level, config.log_file)
        show_config_warnings(config)

        project_path = Path(project_dir)
        if description is None:
            metadata_file = project_path / METADATA_FILE
            if metadata_file.exists():
                description = json.loads(metadata_file.read_text(encoding="utf-8")).get("description")
        description = description or project_path.name

        gemini_client = None if no_fix else GeminiClient(config)
        outcome = ProjectRepairer(config, gemini_client, console).validate_and_fix(
            project_path, description, fix=not no_fix
        )
        if not outcome.success:
            sys.exit(1)

    except ValueError as e:
        console.print(f"[red]Configuration error: {e}[/red]")
        sys.exit(1)


def generation_succeeded(results, project_outcome) -> bool:
    """All steps passed and, if the project was validated, so was the project."""
    steps_ok = all(r.success for r in results)
    project_ok = project_outcome is None or project_outcome.success
    return steps_ok and project_ok


@cli.command()
def init():
    """
    Initialize a new project by creating a .env file from .env.example.
    """
    env_example = Path(".env.example")
    env_file = Path(".env")

    if not env_example.exists():
        console.print("[red]Error: .env.example not found[/red]")
        sys.exit(1)

    if env_file.exists():
        if not click.confirm(".env already exists. Overwrite?"):
            console.print("[yellow]Initialization cancelled[/yellow]")
            return

    env_example.read_text()
    env_file.write_text(env_example.read_text())

    console.print("[green]✓ Created .env file[/green]")
    console.print(
        "\n[yellow]⚠ Don't forget to edit .env and set your GEMINI_API_KEY![/yellow]"
    )
    console.print(
        "\nGet your API key at: https://makersuite.google.com/app/apikey"
    )


def parse_steps(steps_data: List[dict], default_language: str = "python") -> List[ProjectStep]:
    """
    Parse steps from JSON data.

    Args:
        steps_data: List of step dictionaries
        default_language: Project-level language, used by steps without "language"

    Returns:
        List of ProjectStep objects
    """
    steps = []
    for step_data in steps_data:
        step = ProjectStep(
            name=step_data["name"],
            description=step_data["description"],
            language=Language(step_data.get("language") or default_language),
            filename=step_data["filename"],
            dependencies=step_data.get("dependencies", []),
        )
        steps.append(step)
    return steps


if __name__ == "__main__":
    cli()
