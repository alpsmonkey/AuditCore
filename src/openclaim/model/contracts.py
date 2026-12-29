from __future__ import annotations

from dataclasses import dataclass
from typing import Any


FORBIDDEN_DECISION_KEYS = {
    "recommendation", "risk_level", "confidence", "rules_verdict", "verdict_final",
    "decision", "approval_decision", "final_decision",
}


class ContractError(ValueError):
    """Model payload violates the OpenClaim model-layer contract."""


@dataclass(frozen=True)
class ModelTask:
    task_id: str
    prompt_template: str
    response_contract: str
    verifier: str | None = None
    allowed_fields: tuple[str, ...] = ()
    deterministic_required: bool = True


@dataclass(frozen=True)
class ModelRequest:
    task_id: str
    payload: dict[str, Any]
    context: dict[str, Any]
    expected_values: dict[str, Any] | None = None
    allowed_refs: set[str] | None = None
    run_id: str | None = None


@dataclass(frozen=True)
class ModelResponse:
    raw: dict[str, Any]
    verified: bool
    verification: tuple[dict[str, Any], ...] = ()
    artifact: dict[str, Any] | None = None
    provider: str | None = None
    model: str | None = None
    prompt_hash: str | None = None
    latency_ms: int | None = None


def enforce_no_final_decision(raw: dict[str, Any]) -> None:
    """Reject final decision fields; OpenClaim keeps adjudication in deterministic engine."""
    leaked = [key for key in FORBIDDEN_DECISION_KEYS if key in raw]
    if leaked:
        raise ContractError(f"Forbidden decision fields: {', '.join(leaked)}")
