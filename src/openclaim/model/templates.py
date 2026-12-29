from __future__ import annotations

from functools import lru_cache

from ..templates import TemplateLibrary, render_template


@lru_cache(maxsize=1)
def _layer() -> dict:
    return TemplateLibrary.layer("model")


def list_prompts() -> list[str]:
    return sorted(_layer()["prompts"])


def list_contracts() -> list[str]:
    return sorted(_layer()["contracts"])


def build_prompt(template_id: str, **context) -> dict:
    try:
        template = _layer()["prompts"][template_id]
    except KeyError as exc:
        raise KeyError(f"Unknown model prompt template: {template_id}") from exc
    return render_template(template, context)


def build_contract(template_id: str, **context) -> dict:
    try:
        template = _layer()["contracts"][template_id]
    except KeyError as exc:
        raise KeyError(f"Unknown model contract template: {template_id}") from exc
    return render_template(template, context)
