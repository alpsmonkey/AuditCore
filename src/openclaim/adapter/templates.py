from __future__ import annotations

from functools import lru_cache

from ..templates import TemplateLibrary, render_template


@lru_cache(maxsize=1)
def _templates() -> dict:
    return TemplateLibrary.layer("adapter")["templates"]


def list_templates() -> list[str]:
    return sorted(_templates())


def build_adapter(template_id: str, **context) -> dict:
    try:
        template = _templates()[template_id]
    except KeyError as exc:
        raise KeyError(f"Unknown adapter template: {template_id}") from exc
    return render_template(template, context)
