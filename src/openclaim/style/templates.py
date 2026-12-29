from __future__ import annotations

from functools import lru_cache

from ..templates import TemplateLibrary, render_template


@lru_cache(maxsize=1)
def _layer() -> dict:
    return TemplateLibrary.layer("style")


def _fallback(icon: str = "•", tone: str = "neutral") -> dict:
    return {"icon": icon, "tone": tone}


def render_finding(finding: dict) -> str:
    style = _layer()["finding"].get(finding.get("result"), _fallback())
    context = {**finding, **style}
    return render_template(_layer()["report"]["finding"], context)


def render_question(question: dict) -> str:
    style = _layer()["question"].get(question.get("kind"), _fallback())
    context = {**question, **style}
    return render_template(_layer()["report"]["question"], context)


def render_report(result: dict) -> str:
    header = render_template(_layer()["report"]["header"], result)
    findings = "\n\n".join(render_finding(item) for item in result.get("findings", []))
    questions = "\n\n".join(
        render_question(item) for item in result.get("pending_questions", [])
    )
    blocks = [header]
    if findings:
        blocks.append(findings)
    if questions:
        blocks.append(questions)
    return "\n\n".join(blocks) + "\n"
