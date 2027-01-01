# Defines the core Template abstraction and the Controlled Compiled Workflow
# Plan data structures:
#   - `CompiledStep`: one typed, engine-executable step (`condition`, `branch`,
#     `action`, `delay`, `wait`) with explicit error/retry policy.
#   - `CompiledWorkflowPlan`: deterministic plan produced by a template's
#     `compile_plan()` method and executed by the shared Phase 4 engine.
#   - `TemplateMetadata`: static blueprint metadata + capability declarations.
#   - `BaseAutomationTemplate` (ABC): base class every DMRoot template inherits.


from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ValidationError

from app.core.exceptions import BadRequestException
from app.modules.automations.enums import StepType


@dataclass(frozen=True, slots=True)
class CompiledStep:
    """
    One controlled step inside a compiled automation plan.

    WHY explicit fields instead of arbitrary expressions?
    Security: the frontend can never inject arbitrary action names, Python
    expressions, or cycles—only trusted templates emit `CompiledStep` objects.
    """

    step_id: str
    step_type: StepType
    step_order: int
    action_type: str | None = None
    condition_type: str | None = None
    config: dict[str, Any] = field(default_factory=dict)
    on_true: str | None = None  # step_id or None (continue/end)
    on_false: str | None = None  # step_id or "end" (stop execution cleanly)
    next_step_id: str | None = None  # explicit next step_id after action/wait/delay (or "end")
    timeout_step_id: str | None = None  # jump target when WAIT times out (default "end")
    timeout_seconds: int | None = None  # WAIT timeout or DELAY duration in seconds
    wait_event_types: tuple[str, ...] = ()  # inbound event types that resume WAIT
    allow_reentry: bool = False  # True only for bounded interactive loop steps
    continue_on_error: bool = False
    max_retries: int = 3


@dataclass(frozen=True, slots=True)
class CompiledWorkflowPlan:
    """Deterministic execution blueprint compiled from a validated customer config."""

    platform: str
    template_slug: str
    schema_version: int
    trigger_type: str
    steps: tuple[CompiledStep, ...]

    def step_by_id(self, step_id: str) -> CompiledStep | None:
        for step in self.steps:
            if step.step_id == step_id:
                return step
        return None


@dataclass(frozen=True, slots=True)
class TemplateMetadata:
    """Declarative blueprint metadata owned by the template class."""

    platform: str
    slug: str
    name: str
    description: str
    category: str
    icon: str
    version: int
    schema_version: int
    trigger_type: str
    supported_conditions: tuple[str, ...]
    supported_actions: tuple[str, ...]
    required_capabilities: tuple[str, ...]
    optional_capabilities: tuple [str, ...] = ()
    unsupported_capabilities: tuple[str, ...] = ()


class BaseAutomationTemplate(ABC):
    """
    Base class for every DMRoot automation template.

    To add a new template (e.g., Instagram Story Reply or WhatsApp Welcome):
      1. Define a strict Pydantic `config_model` (`extra="forbid"`).
      2. Subclass `BaseAutomationTemplate`, set `metadata` and `config_model`.
      3. Implement `required_capabilities_for_config()` and `compile_plan()`.
      4. Register an instance in `template_registry`.
    """

    metadata: TemplateMetadata
    config_model: type[BaseModel]

    def upgrade_config(
        self,
        raw_config: dict[str, Any],
        *,
        from_version: int,
    ) -> dict[str, Any]:
        """
        Backward-compatible hook for future template schema upgrades.
        Override when `metadata.schema_version` increments to v2+.
        """
        if from_version == self.metadata.schema_version:
            return raw_config
        raise BadRequestException(
            f"Unsupported config schema_version {from_version} for template "
            f"'{self.metadata.platform}/{self.metadata.slug}' "
            f"(current version is {self.metadata.schema_version})"
        )

    def validate_config(
        self,
        raw_config: dict[str, Any],
        *,
        schema_version: int | None = None,
    ) -> BaseModel:
        """
        Upgrade (if older saved version) and validate config strictly via Pydantic.
        Raises BadRequestException with clean field-level details on validation errors.
        """
        version = schema_version or self.metadata.schema_version
        normalized = self.upgrade_config(raw_config, from_version=version)
        try:
            return self.config_model.model_validate(normalized)
        except ValidationError as exc:
            details = [
                {
                    "field": ".".join(str(part) for part in err["loc"]),
                    "message": err["msg"],
                    "type": err["type"],
                }
                for err in exc.errors()
            ]
            raise BadRequestException(
                message="Invalid automation configuration",
                details=details,
            ) from None

    @abstractmethod
    def required_capabilities_for_config(
        self,
        config: BaseModel,
    ) -> tuple[str, ...]:
        """
        Return the exact platform capabilities required by THIS specific config.

        WHY dynamic per config?
        Example: If a customer enables ONLY Private Reply (and turns Public
        Comment Reply OFF), we shouldn't require capabilities for disabled actions.
        """

    @abstractmethod
    def compile_plan(self, config: BaseModel) -> CompiledWorkflowPlan:
        """Compile a validated customer config into engine-executable steps."""

    def export_frontend_contract(self) -> dict[str, Any]:
        """
        Build the safe frontend discovery contract (Section 16).
        Exposes JSON Schema + triggers/conditions/actions without Python internals.
        """
        return {
            "schema_version": self.metadata.schema_version,
            "trigger_type": self.metadata.trigger_type,
            "supported_conditions": list(self.metadata.supported_conditions),
            "supported_actions": list(self.metadata.supported_actions),
            "required_capabilities": list(self.metadata.required_capabilities),
            "optional_capabilities": list(self.metadata.optional_capabilities),
            "unsupported_capabilities": list(self.metadata.unsupported_capabilities),
            "json_schema": self.config_model.model_json_schema(),
        }
