# -*- coding: utf-8 -*-
"""Model layer framework tests: contracts, runtime, gateway, client, fine-tune."""
import json
from pathlib import Path

import pytest
import yaml

from openclaim.model import (
    ContractError,
    ModelClient,
    ModelRequest,
    ModelResponse,
    OpenAICompatibleGateway,
    RuntimeConfigError,
    load_runtime,
    make_fine_tune_plan,
    register_dataset,
)
from openclaim.model.templates import build_contract, build_prompt


def _runtime_config(tmp_path: Path, temperature=0.1, quantization="int8",
                    provider_kind="openai_compatible_http") -> Path:
    config = {
        "default_runtime": "local_int8",
        "runtimes": {
            "local_int8": {
                "provider_kind": provider_kind,
                "model": "Qwen2.5-14B-Instruct",
                "endpoint": "http://localhost:8080/v1",
                "api_key_env": "OPENCLAIM_MODEL_API_KEY",
                "temperature": temperature,
                "max_tokens": 256,
                "timeout_seconds": 60,
                "quantization": quantization,
                "mode": "advisory",
                "enabled": True,
            }
        },
    }
    path = tmp_path / "runtimes.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    return path


def _dataset(tmp_path: Path, samples=None) -> Path:
    if samples is None:
        samples = [{"instruction": "抽取字段", "input": "餐饮3人", "output": "{\"fields\":{}}"}]
    path = tmp_path / "dataset.json"
    path.write_text(json.dumps(samples, ensure_ascii=False), encoding="utf-8")
    return path


def _mock_gateway(raw=None):
    class MockGateway:
        def __init__(self):
            self.calls = []

        def send(self, request, runtime):
            self.calls.append((request, runtime))
            return ModelResponse(
                raw=raw or {"fields": {"headcount": 3}},
                verified=False,
                provider="mock",
                model="test",
            )

    return MockGateway()


def test_register_dataset_validates_alpaca_records(tmp_path):
    path = _dataset(tmp_path)
    entry = register_dataset(path, "field_extract")
    assert entry["formatting"] == "alpaca"
    assert entry["sample_count"] == 1
    assert entry["sha256"]


def test_register_dataset_rejects_missing_field_duplicate_and_minimum(tmp_path):
    path = _dataset(tmp_path, [{"instruction": "x", "input": "y"}])
    with pytest.raises(Exception, match="missing fields"):
        register_dataset(path, "field_extract")

    duplicate = _dataset(tmp_path, [
        {"instruction": "x", "input": "y", "output": "z"},
        {"instruction": "x", "input": "y", "output": "z"},
    ])
    with pytest.raises(Exception, match="Duplicate sample"):
        register_dataset(duplicate, "field_extract")

    small = _dataset(tmp_path, [{"instruction": "x", "input": "y", "output": "z"}])
    with pytest.raises(Exception, match="minimum is"):
        register_dataset(small, "field_extract", minimum_samples=2)


def test_load_runtime_accepts_audit_safe_config(tmp_path):
    spec = load_runtime(_runtime_config(tmp_path))
    assert spec.provider_kind == "openai_compatible_http"
    assert spec.temperature == 0.1
    assert spec.quantization == "int8"
    assert spec.enabled is True


def test_load_runtime_rejects_unsafe_or_unknown_config(tmp_path):
    for config, message in (
        (_runtime_config(tmp_path / "a", temperature=0.2), "temperature"),
        (_runtime_config(tmp_path / "b", quantization="int4"), "quantization"),
        (_runtime_config(tmp_path / "c", provider_kind="magic"), "provider_kind"),
        (tmp_path / "missing.yaml", "does not exist"),
        (tmp_path / "empty", "does not exist"),
    ):
        with pytest.raises(RuntimeConfigError, match=message):
            load_runtime(config)


def test_fine_tune_plan_is_advisory_and_validated(tmp_path):
    dataset = register_dataset(_dataset(tmp_path), "field_extract")
    plan = make_fine_tune_plan(
        "qwen-lora", "Qwen2.5-14B-Instruct", [dataset],
        tmp_path / "lora", tmp_path / "merged",
    )
    assert plan.method == "lora" and plan.stage == "sft"
    assert plan.quantization == "int8"
    assert plan.datasets[0]["task_id"] == "field_extract"

    for kwargs in (
        {"method": "full"},
        {"stage": "rlhf"},
        {"quantization": "int4"},
    ):
        with pytest.raises(Exception):
            make_fine_tune_plan(
                "bad", "Qwen2.5-14B-Instruct", [dataset],
                tmp_path / "bad", tmp_path / "bad", **kwargs,
            )


def test_model_client_verifies_contract_and_blocks_final_decision(tmp_path):
    gateway = _mock_gateway()
    client = ModelClient(gateway)
    spec = load_runtime(_runtime_config(tmp_path))
    request = ModelRequest(
        task_id="field_extract",
        payload={"reason": "3人"},
        context={"fields": ["headcount"]},
    )
    response = client.invoke(request, spec)
    assert response.raw["fields"]["headcount"] == 3
    assert len(gateway.calls) == 1

    gateway = _mock_gateway({"recommendation": "approve", "fields": {}})
    client = ModelClient(gateway)
    with pytest.raises(ContractError, match="Forbidden decision fields"):
        client.invoke(request, spec)


def test_openai_gateway_requires_injected_transport():
    runtime = type("Runtime", (), {"provider_kind": "openai_compatible_http"})()
    gateway = OpenAICompatibleGateway()
    request = ModelRequest(task_id="field_extract", payload={}, context={})
    with pytest.raises(RuntimeError, match="No transport injected"):
        gateway.send(request, runtime)

    with pytest.raises(TypeError, match="openai_compatible_http"):
        OpenAICompatibleGateway(lambda request, runtime: ModelResponse(raw={})).send(
            request, type("Runtime", (), {"provider_kind": "ollama_local"})()
        )
