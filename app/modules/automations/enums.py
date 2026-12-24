from enum import StrEnum


class AutomationStatus(StrEnum):
    """Lifecycle states for a customer-configured automation (`automations.status`)."""

    DRAFT = "draft"
    ACTIVE = "active"
    PAUSED = "paused"
    DISABLED = "disabled"
    ARCHIVED = "archived"


class ExecutionStatus(StrEnum):
    """State machine values for one automation run (`automation_executions.status`)."""

    PENDING = "pending"
    PROCESSING = "processing"
    WAITING = "waiting"
    SUCCEEDED = "succeeded"
    PARTIALLY_SUCCEEDED = "partially_succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"
    NEEDS_ATTENTION = "needs_attention"


class StepType(StrEnum):
    """Controlled node types supported by the compiled workflow runner."""

    CONDITION = "condition"
    BRANCH = "branch"
    ACTION = "action"
    DELAY = "delay"
    WAIT = "wait"


class StepStatus(StrEnum):
    """State machine values for one step (`automation_step_executions.status`)."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    WAITING = "waiting"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"
    NEEDS_ATTENTION = "needs_attention"


class KeywordMatchMode(StrEnum):
    """Supported keyword comparison strategies for text-matching conditions."""

    EXACT = "exact"
    CONTAINS = "contains"
    WHOLE_WORD = "whole_word"


class CapabilityStatus(StrEnum):
    """
    Honest classification of every platform capability (Section 8 & 21):
    Never claim a feature is supported unless verified against official docs.
    """

    SUPPORTED = "supported"
    RESTRICTED = "restricted"
    REQUIRES_PERMISSION = "requires_permission"
    UNSUPPORTED = "unsupported"