"""
Code generator that orchestrates the generation, validation, and fixing process.
"""

from pathlib import Path
from typing import List, Dict, Optional
from dataclasses import dataclass
from loguru import logger
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn

from .config import Config
from .gemini_client import GeminiAPIError, GeminiClient, GeminiEmptyResponseError
from .code_validator import CodeValidator, Language, ValidationResult


@dataclass
class ProjectStep:
    """Represents a step in the project generation."""

    name: str
    description: str
    language: Language
    filename: str
    dependencies: List[str] = None

    def __post_init__(self):
        if self.dependencies is None:
            self.dependencies = []


@dataclass
class GenerationResult:
    """Result of code generation for a step."""

    step: ProjectStep
    code: str
    validation_result: ValidationResult
    attempts: int
    success: bool


class CodeGenerator:
    """Orchestrates code generation with validation and error fixing."""

    def __init__(self, config: Config):
        """
        Initialize code generator.

        Args:
            config: Application configuration
        """
        self.config = config
        self.gemini_client = GeminiClient(config)
        self.validator = CodeValidator(config)
        self.console = Console()
        self.project_dir = None  # Will be set during project generation

    def generate_project(
        self,
        project_description: str,
        steps: List[ProjectStep],
        project_name: str = None,
        validate_project: Optional[bool] = None,
    ) -> List[GenerationResult]:
        """
        Generate a complete project by executing steps in order.

        Args:
            project_description: Overall project description
            steps: List of steps to execute
            project_name: Name for the project folder (auto-generated if not provided)

        Returns:
            List of generation results
        """
        # Generate project name if not provided
        if not project_name:
            import re
            # Create slug from description (first 30 chars, lowercase, alphanumeric + underscore)
            project_name = re.sub(r'[^a-z0-9_]', '_', project_description[:30].lower())
            project_name = re.sub(r'_+', '_', project_name).strip('_')

        # Create project directory
        self.project_dir = self.config.generated_code_dir / project_name
        self.project_dir.mkdir(parents=True, exist_ok=True)
        self.project_outcome = None
        self._save_metadata(project_description, steps)

        logger.info(f"Starting project generation: {project_description}")
        logger.info(f"Project directory: {self.project_dir}")
        self.console.print(
            f"\n[bold blue]🚀 Starting project generation[/bold blue]"
        )
        self.console.print(f"[dim]Project: {project_description}[/dim]")
        self.console.print(f"[dim]Output: {self.project_dir}[/dim]\n")

        results = []
        generated_code = {}  # Store generated code for context

        for idx, step in enumerate(steps, 1):
            self.console.print(
                f"[bold cyan]Step {idx}/{len(steps)}: {step.name}[/bold cyan]"
            )
            self.console.print(f"[dim]{step.description}[/dim]")

            try:
                result = self._generate_step(
                    step, project_description, generated_code
                )
            except GeminiAPIError as e:
                # Key, model, quota or network problem: retrying the remaining
                # steps would only repeat the same failure.
                logger.error(f"Gemini API failure, stopping generation: {e}")
                self.console.print(f"[bold red]✗ Gemini API failure: {e}[/bold red]")
                self.console.print("[red]Generation stopped. Fix the problem and run again.[/red]\n")
                for pending in steps[idx - 1:]:
                    results.append(GenerationResult(
                        step=pending,
                        code="",
                        validation_result=ValidationResult(
                            False, f"Not generated: Gemini API failure ({e})",
                            environment_error=True,
                        ),
                        attempts=0,
                        success=False,
                    ))
                break
            results.append(result)

            if result.success:
                generated_code[step.filename] = result.code
                self._save_code(step.filename, result.code)
                self.console.print(
                    f"[green]✓ {step.name} completed successfully "
                    f"({result.attempts} attempt(s))[/green]\n"
                )
            else:
                self.console.print(
                    f"[red]✗ {step.name} failed after "
                    f"{result.attempts} attempts[/red]\n"
                )
                logger.error(
                    f"Failed to generate {step.name}: "
                    f"{result.validation_result.error_message}"
                )
                # Continue with other steps even if one fails
                # You may want to break here depending on dependencies

        self._print_summary(results)

        if validate_project is None:
            validate_project = self.config.project_validation
        api_or_env_failure = any(
            not r.success and r.validation_result.environment_error for r in results
        )
        if validate_project and api_or_env_failure:
            self.console.print(
                "[yellow]Project validation skipped: fix the API/environment problem above first.[/yellow]"
            )
        elif validate_project:
            from .project_validator import ProjectRepairer
            repairer = ProjectRepairer(self.config, self.gemini_client, self.console)
            try:
                self.project_outcome = repairer.validate_and_fix(
                    self.project_dir, project_description
                )
            except GeminiAPIError as e:
                self.console.print(f"[bold red]✗ Gemini API failure: {e}[/bold red]")
        return results

    def _save_metadata(self, project_description: str, steps: List[ProjectStep]):
        """Record what the project is, for `validate` to reuse later."""
        import json
        from .project_validator import METADATA_FILE
        metadata = {
            "description": project_description,
            "steps": [
                {"name": s.name, "filename": s.filename, "language": s.language.value}
                for s in steps
            ],
        }
        (self.project_dir / METADATA_FILE).write_text(
            json.dumps(metadata, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    def _generate_step(
        self,
        step: ProjectStep,
        project_description: str,
        generated_code: Dict[str, str],
    ) -> GenerationResult:
        """
        Generate code for a single step with retry logic.

        Args:
            step: Step to generate
            project_description: Overall project description
            generated_code: Previously generated code for context

        Returns:
            GenerationResult
        """
        context = self._build_context(
            project_description, step, generated_code
        )

        code = None
        validation_result = None
        previous_error = None
        previous_code = None
        attempt = 0

        for attempt in range(1, self.config.max_retry_attempts + 1):
            if attempt > 1:
                self.console.print(
                    f"[yellow]  ↻ Retry {attempt}/{self.config.max_retry_attempts}[/yellow]"
                )

            # Generate code. GeminiAPIError (key, model, quota...) is not
            # caught here: it stops the whole project in generate_project.
            try:
                with Progress(
                    SpinnerColumn(),
                    TextColumn("[progress.description]{task.description}"),
                    console=self.console,
                ) as progress:
                    progress.add_task(description="  Generating code...", total=None)
                    response = self.gemini_client.generate_code(
                        step.description,
                        context,
                        previous_error=previous_error,
                        previous_code=previous_code,
                        filename=step.filename,
                    )
            except GeminiEmptyResponseError as e:
                # Nothing to fix in the code: ask again with the same prompt
                logger.warning(f"Attempt {attempt}: {e}")
                self.console.print(f"[yellow]  ⚠ {e}[/yellow]")
                validation_result = ValidationResult(False, str(e))
                continue

            code = self.gemini_client.extract_code_from_response(response)

            # Validate code
            with Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                console=self.console,
            ) as progress:
                progress.add_task(description="  Validating code...", total=None)
                validation_result = self.validator.validate(
                    code, step.language, step.filename
                )

            if validation_result.success:
                return GenerationResult(
                    step=step,
                    code=code,
                    validation_result=validation_result,
                    attempts=attempt,
                    success=True,
                )

            if validation_result.environment_error:
                # The compiler could not run: Gemini cannot fix that
                self.console.print(
                    f"[red]  ✗ Environment problem, not a code error: "
                    f"{validation_result.error_message}[/red]"
                )
                break

            previous_error = validation_result.error_message
            previous_code = code
            self.console.print(
                f"[yellow]  ⚠ Validation error: "
                f"{validation_result.error_message[:100]}...[/yellow]"
            )

        # All attempts failed: keep the last version for inspection
        if code:
            self._save_failed_code(step.filename, code)

        return GenerationResult(
            step=step,
            code=code or "",
            validation_result=validation_result or ValidationResult(False, "All attempts failed"),
            attempts=attempt,
            success=False,
        )

    def _build_context(
        self,
        project_description: str,
        step: ProjectStep,
        generated_code: Dict[str, str],
    ) -> str:
        """
        Build context for code generation.

        Args:
            project_description: Overall project description
            step: Current step
            generated_code: Previously generated code

        Returns:
            Context string
        """
        parts = [f"Project: {project_description}"]

        # Add dependency code if available
        if step.dependencies:
            parts.append("\n### Related Files:")
            for dep in step.dependencies:
                if dep in generated_code:
                    parts.append(f"\n#### {dep}:")
                    parts.append(f"```{step.language}")
                    parts.append(generated_code[dep])
                    parts.append("```")

        return "\n".join(parts)

    def _save_code(self, filename: str, code: str):
        """
        Save generated code to file.

        Args:
            filename: Output filename (relative to project directory)
            code: Code content
        """
        output_path = self.project_dir / filename
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(code, encoding="utf-8")
        logger.info(f"Saved code to {output_path}")

    def _save_failed_code(self, filename: str, code: str):
        """Save the last failed version of a file to <project>/_failed/."""
        output_path = self.project_dir / "_failed" / filename
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(code, encoding="utf-8")
        logger.info(f"Saved last failed version to {output_path}")

    def _print_summary(self, results: List[GenerationResult]):
        """
        Print summary of generation results.

        Args:
            results: List of generation results
        """
        self.console.print("\n[bold]📊 Generation Summary[/bold]")
        self.console.print("=" * 50)

        successful = sum(1 for r in results if r.success)
        failed = len(results) - successful

        self.console.print(f"Total steps: {len(results)}")
        self.console.print(f"[green]Successful: {successful}[/green]")
        self.console.print(f"[red]Failed: {failed}[/red]")

        if failed > 0:
            self.console.print("\n[bold red]Failed steps:[/bold red]")
            for result in results:
                if not result.success:
                    self.console.print(f"  - {result.step.name}")
                    if result.validation_result.error_message:
                        self.console.print(
                            f"    Error: {result.validation_result.error_message[:200]}"
                        )

        self.console.print(
            f"\n[dim]Generated files saved to: {self.project_dir}[/dim]"
        )
