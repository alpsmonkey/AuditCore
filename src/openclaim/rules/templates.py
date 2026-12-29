from __future__ import annotations

from functools import lru_cache

from ..engine.policy_engine import ALLOWED_CHECKS
from ..templates import TemplateLibrary, render_template


@lru_cache(maxsize=1)
def _templates() -> dict:
    return TemplateLibrary.layer("rules")["templates"]


def list_templates() -> list[str]:
    return sorted(_templates())


def build_rule(template_id: str, **context) -> dict:
    try:
        template = _templates()[template_id]
    except KeyError as exc:
        raise KeyError(f"Unknown rule template: {template_id}") from exc
    rule = render_template(template, context)
    if rule.get("check") not in ALLOWED_CHECKS:
        raise ValueError(f"Rule template produced unsupported checker: {rule.get('check')}")
    return rule
