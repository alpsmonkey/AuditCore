from __future__ import annotations

import json

from .contracts import ContractError, ModelRequest, ModelResponse, enforce_no_final_decision


class ModelClient:
    """Framework-side model boundary: build prompt, send, and verify contract."""

    def __init__(self, gateway, verifier=None):
        self._gateway = gateway
        self._verifier = verifier

    def invoke(self, request: ModelRequest, runtime, task_contract: dict | None = None) -> ModelResponse:
        if not runtime.enabled:
            raise ContractError(f"Runtime is disabled: {runtime.runtime_id}")
        response = self._gateway.send(request, runtime)
        enforce_no_final_decision(response.raw)
        if self._verifier is not None:
            ok, results = self._verifier(
                response.raw,
                task_contract or {},
                set(request.allowed_refs or ()),
                set(request.allowed_refs or ()),
                request.expected_values,
            )
            return ModelResponse(
                raw=response.raw,
                verified=bool(ok),
                verification=tuple(results or ()),
                artifact=response.artifact,
                provider=response.provider,
                model=response.model,
                prompt_hash=response.prompt_hash,
                latency_ms=response.latency_ms,
            )
        if task_contract:
            raise ContractError("A verifier is required when a task contract is supplied")
        return response
