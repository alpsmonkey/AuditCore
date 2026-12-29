# -*- coding: utf-8 -*-
"""Minimal CLI for offline deterministic evaluation with a profile."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .profile import Profile


def evaluate(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="openclaim-evaluate")
    parser.add_argument("profile", help="Path to profile.yaml")
    parser.add_argument("report", help="Path to structured report JSON")
    parser.add_argument("--history", help="Optional history JSON path")
    args = parser.parse_args(argv)

    profile = Profile.load(args.profile)
    report = json.loads(Path(args.report).read_text(encoding="utf-8"))
    history = json.loads(Path(args.history).read_text(encoding="utf-8")) if args.history else None
    result = profile.evaluate(report.get("claim") or {"fdId": report.get("fdId")}, report, history=history)
    questions = profile.prepare_questions(report, result)
    payload = {
        "profile_id": profile.runtime.profile_id,
        "degraded": result.get("degraded"),
        "hard_degraded": result.get("hard_degraded"),
        "findings": result.get("findings", []),
        "pending_questions": questions.get("pending_questions", []),
    }
    json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(evaluate())
