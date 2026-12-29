from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
import yaml


class RuntimeConfigError(ValueError):
    """Model runtime configuration is invalid or not deployable."""


@dataclass(frozen=True)
class RuntimeSpec:
    runtime_id: str
    provider_kind: str
    model: str
    endpoint: str
    api_key_env: str
    temperature: float
    max_tokens: int
    timeout_seconds: int
    quantization: str
    mode: str
    enabled: bool

    @property
    def api_key(self) -> str | None:
        return os.environ.get(self.api_key_env) if self.api_key_env else None


def load_runtime(config_path: str | Path, runtime_id: str | None = None) -> RuntimeSpec:
    """Load one OpenAI-compatible runtime declaration; never resolves credentials."""
    path = Path(config_path)
    if not path.exists():
        raise RuntimeConfigError(f"Runtime config does not exist: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise RuntimeConfigError(f"Runtime config is invalid YAML: {exc}") from exc
    runtimes = raw.get("runtimes")
    if not isinstance(runtimes, dict) or not runtimes:
        raise RuntimeConfigError("Runtime config must define a runtimes map")
    selected = runtime_id or raw.get("default_runtime")
    if not selected or selected not in runtimes:
        raise RuntimeConfigError(f"Runtime not declared or default missing: {selected}")
    item = runtimes[selected]
    if not isinstance(item, dict):
        raise RuntimeConfigError("Runtime declaration must be an object")
    required = ("provider_kind", "model", "endpoint", "api_key_env")
    missing = [key for key in required if not str(item.get(key) or "").strip()]
    if missing:
        raise RuntimeConfigError(f"Runtime missing fields: {', '.join(missing)}")
    kind = str(item["provider_kind"])
    if kind not in {"openai_compatible_http", "mlx_local", "ollama_local", "in_process_callable"}:
        raise RuntimeConfigError(f"Unsupported provider_kind: {kind}")
    quantization = str(item.get("quantization") or "int8")
    if quantization.lower() not in {"int8", "q8_0", "fp16"}:
        raise RuntimeConfigError(f"Unsupported inference quantization: {quantization}")
    temperature = float(item.get("temperature", 0.1))
    if not 0.0 <= temperature <= 0.1:
        raise RuntimeConfigError("Audit model temperature must be <= 0.1")
    spec = RuntimeSpec(
        runtime_id=str(selected),
        provider_kind=kind,
        model=str(item["model"]),
        endpoint=str(item["endpoint"]),
        api_key_env=str(item["api_key_env"]),
        temperature=temperature,
        max_tokens=int(item.get("max_tokens", 256)),
        timeout_seconds=int(item.get("timeout_seconds", 60)),
        quantization=quantization,
        mode=str(item.get("mode") or "advisory"),
        enabled=bool(item.get("enabled", False)),
    )
    if spec.mode not in {"advisory", "question_answering", "analysis"}:
        raise RuntimeConfigError(f"Unsupported mode: {spec.mode}")
    return spec
