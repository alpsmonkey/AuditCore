from __future__ import annotations

from typing import Protocol

from .contracts import ModelRequest, ModelResponse


class ModelGateway(Protocol):
    """Transport boundary; implementations are injected, not hardcoded."""

    def send(self, request: ModelRequest, runtime) -> ModelResponse: ...


class OpenAICompatibleGateway:
    """Framework implementation boundary for OpenAI-compatible transports.

    This class intentionally does not perform HTTP calls. Dependency-free
    deployments may inject urllib; server deployments may inject httpx or any
    async client. It only enforces provider compatibility.
    """

    def __init__(self, transport=None):
        self._transport = transport

    def send(self, request: ModelRequest, runtime) -> ModelResponse:
        if getattr(runtime, "provider_kind", None) != "openai_compatible_http":
            raise TypeError("OpenAICompatibleGateway requires an openai_compatible_http runtime")
        if self._transport is None:
            raise RuntimeError("No transport injected; OpenClaim does not perform implicit network calls")
        return self._transport(request, runtime)
