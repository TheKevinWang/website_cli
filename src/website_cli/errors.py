from typing import Literal

from .resource_evidence import ResourceEvidence

Outcome = Literal["not_started", "completed", "unknown"]


class OperationError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        details: object = None,
        outcome: Outcome | None = None,
        *,
        exit_code: int | None = None,
        resource_evidence: ResourceEvidence | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details
        self.outcome: Outcome = outcome if outcome is not None else "not_started"
        self.outcome_explicit = outcome is not None
        if exit_code is not None and (type(exit_code) is not int or not 1 <= exit_code <= 255):
            raise ValueError("Site exit code must be an integer between 1 and 255")
        self.exit_code = exit_code
        if resource_evidence is not None and not isinstance(resource_evidence, ResourceEvidence):
            raise ValueError("Resource evidence must be typed")
        self.resource_evidence = resource_evidence

    def as_dict(self) -> dict[str, object]:
        result: dict[str, object] = dict(
            code=self.code, message=self.message, details=self.details, outcome=self.outcome
        )
        if self.exit_code is not None:
            result["exit_code"] = self.exit_code
        if self.resource_evidence is not None:
            result["resource_evidence"] = self.resource_evidence.as_dict()
        return result


class StepTimeoutError(OperationError):
    def __init__(self, step: str, *, idle: bool, completed: int | None) -> None:
        message = (
            f"Step {step} stopped making progress (completed: {completed})"
            if idle else f"Step {step} exceeded its time limit"
        )
        details: dict[str, object] = {"step": step, "reason": "idle" if idle else "deadline"}
        if completed is not None:
            details["completed"] = completed
        super().__init__("STEP_TIMEOUT", message, details, outcome="unknown")
