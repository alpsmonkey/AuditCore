from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import re

import yaml


_TEMPLATE_DIR = Path(__file__).resolve().parent
_PLACEHOLDER_RE = re.compile(r"\$\{([^}]+)\}")


class TemplateError(ValueError):
    """Template structure is invalid or a required layer is missing."""


def render_template(template, context):
    """Recursively render `${var}` and `${var|default}` placeholders.

    Non-string values are returned unchanged. If a placeholder is the whole
    string and the context value is a list or dict, the original object is
    returned so structured YAML fragments can be injected.
    """
    if isinstance(template, dict):
        return {key: render_template(value, context) for key, value in template.items()}
    if isinstance(template, list):
        return [render_template(value, context) for value in template]
    if not isinstance(template, str):
        return template

    whole_match = _PLACEHOLDER_RE.fullmatch(template)
    if whole_match:
        return _replace_placeholder(whole_match, template, context)

    def replace(match: re.Match) -> object:
        value = _replace_placeholder(match, template, context)
        return value if value is not None else match.group(0)

    return _PLACEHOLDER_RE.sub(replace, template)


def _replace_placeholder(match: re.Match, template: str, context: dict):
    expression = match.group(1)
    if "|" in expression:
        name, default = expression.split("|", 1)
    else:
        name, default = expression, None
    value = context.get(name)
    if value is None:
        if default == "null":
            return None
        return default if default is not None else match.group(0)
    if template == match.group(0) and isinstance(value, (dict, list)):
        return value
    return str(value)


@lru_cache(maxsize=1)
def load_templates() -> dict:
    templates: dict[str, dict] = {}
    for path in sorted(_TEMPLATE_DIR.glob("*.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not data.get("layer"):
            continue
        templates[str(data["layer"])] = data
    required = {"adapter", "rules", "policy", "model", "style", "profile"}
    missing = sorted(required - templates.keys())
    if missing:
        raise TemplateError(f"Missing template layers: {', '.join(missing)}")
    return templates


class TemplateLibrary:
    @staticmethod
    def load() -> dict:
        return load_templates()

    @staticmethod
    def layer(layer: str) -> dict:
        try:
            return load_templates()[layer]
        except KeyError as exc:
            raise TemplateError(f"Unknown template layer: {layer}") from exc

