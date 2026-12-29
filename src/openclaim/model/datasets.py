from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path


class DatasetError(ValueError):
    """Fine-tune dataset registration or sample validation failed."""


@dataclass(frozen=True)
class DatasetRecord:
    instruction: str
    input: str
    output: str
    task_id: str
    source: str | None = None
    labels: tuple[str, ...] = ()


def _record_from_sample(raw: dict, task_id: str, source: str | None) -> DatasetRecord:
    if not isinstance(raw, dict):
        raise DatasetError("Dataset sample must be an object")
    missing = [key for key in ("instruction", "input", "output") if not str(raw.get(key) or "").strip()]
    if missing:
        raise DatasetError(f"Dataset sample missing fields: {', '.join(missing)}")
    labels = raw.get("labels")
    if labels is not None and not isinstance(labels, list):
        raise DatasetError("Dataset labels must be a list")
    return DatasetRecord(
        instruction=str(raw["instruction"]).strip(),
        input=str(raw["input"]).strip(),
        output=str(raw["output"]).strip(),
        task_id=task_id,
        source=str(raw.get("source") or source or "").strip() or None,
        labels=tuple(str(label) for label in labels or []),
    )


def register_dataset(path: str | Path, task_id: str, *, minimum_samples: int = 1) -> dict:
    """Validate an Alpaca-style JSON array and return a framework registration entry."""
    file_path = Path(path)
    if not file_path.exists():
        raise DatasetError(f"Dataset file does not exist: {file_path}")
    try:
        raw = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DatasetError(f"Dataset file is invalid JSON: {exc}") from exc
    if not isinstance(raw, list):
        raise DatasetError("Dataset must be a JSON array")
    if len(raw) < minimum_samples:
        raise DatasetError(f"Dataset has {len(raw)} samples; minimum is {minimum_samples}")
    records = [_record_from_sample(item, task_id, file_path.name) for item in raw]
    seen_keys = set()
    for index, record in enumerate(records):
        key = hashlib.sha256(
            f"{record.task_id}|{record.instruction}|{record.input}|{record.output}".encode("utf-8")
        ).hexdigest()
        if key in seen_keys:
            raise DatasetError(f"Duplicate sample at index {index}")
        seen_keys.add(key)
    return {
        "task_id": task_id,
        "file_name": file_path.name,
        "file_path": str(file_path.resolve()),
        "formatting": "alpaca",
        "sample_count": len(records),
        "sha256": hashlib.sha256(file_path.read_bytes()).hexdigest(),
    }
