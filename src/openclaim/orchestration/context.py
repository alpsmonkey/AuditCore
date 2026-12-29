# -*- coding: utf-8 -*-
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from ..profile import Profile


@dataclass(frozen=True)
class RunRequest:
    claim: dict
    report: dict
    history: dict | None = None
    l1_fields: dict | None = None
    run_id: str | None = None


@dataclass
class RunResult:
    evaluated: dict
    questions: dict
    profile_id: str
    policy_bundle_hash: str
    hard_degraded: bool
    degraded: bool
    findings: list = field(default_factory=list)


class Runner:
    """Profile-scoped orchestration entrypoint for read-only deterministic pre-review."""

    def __init__(self, profile: Profile, history_provider: Callable[[dict], dict] | None = None):
        self.profile = profile
        self.history_provider = history_provider or (lambda request: request.history or {})

    def run(self, request: RunRequest) -> RunResult:
        history = self.history_provider(request)
        evaluated = self.profile.evaluate(
            request.claim, request.report, history=history, l1_fields=request.l1_fields
        )
        questions = self.profile.prepare_questions(request.report, evaluated, history=history)
        return RunResult(
            evaluated=evaluated,
            questions=questions,
            profile_id=self.profile.runtime.profile_id,
            policy_bundle_hash=str(self.profile.runtime.policy_set.get("bundle_hash") or ""),
            degraded=bool(evaluated.get("degraded")),
            hard_degraded=bool(evaluated.get("hard_degraded")),
            findings=list(evaluated.get("findings") or []),
        )
