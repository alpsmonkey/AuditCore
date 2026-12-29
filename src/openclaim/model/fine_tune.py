from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


class FineTunePlanError(ValueError):
    """Fine-tune plan violates the OpenClaim training boundary."""


@dataclass(frozen=True)
class FineTunePlan:
    plan_id: str
    base_model: str
    method: str
    stage: str
    datasets: tuple[dict, ...]
    output_dir: str
    merge_dir: str
    quantization: str
    evaluation_sets: tuple[str, ...]


def make_fine_tune_plan(
    plan_id: str,
    base_model: str,
    datasets: list[dict],
    output_dir: str | Path,
    merge_dir: str | Path,
    *,
    method: str = "lora",
    stage: str = "sft",
    quantization: str = "int8",
    evaluation_sets: list[str] | None = None,
) -> FineTunePlan:
    if method not in {"lora", "qlora"}:
        raise FineTunePlanError(f"Unsupported fine-tune method: {method}")
    if stage != "sft":
        raise FineTunePlanError(f"Unsupported training stage: {stage}")
    if quantization.lower() not in {"int8", "q8_0", "fp16"}:
        raise FineTunePlanError(f"Unsupported exported inference quantization: {quantization}")
    if not datasets:
        raise FineTunePlanError("Fine-tune plan requires at least one registered dataset")
    task_ids = [str(item.get("task_id") or "") for item in datasets]
    if len(task_ids) != len(set(task_ids)):
        raise FineTunePlanError("Dataset task_id must be unique in a fine-tune plan")
    return FineTunePlan(
        plan_id=plan_id,
        base_model=base_model,
        method=method,
        stage=stage,
        datasets=tuple(datasets),
        output_dir=str(output_dir),
        merge_dir=str(merge_dir),
        quantization=quantization.lower(),
        evaluation_sets=tuple(evaluation_sets or []),
    )
