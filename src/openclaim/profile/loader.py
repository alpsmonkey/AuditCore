# -*- coding: utf-8 -*-
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from ..engine import checklist as _checklist
from ..engine import clause_retriever as _clause_retriever
from ..engine import policy_engine as _policy_engine


class ProfileError(ValueError):
    """Profile 结构非法或缺少受控政策资产。"""


@dataclass(frozen=True)
class RuntimeContext:
    profile: dict
    policy_set: dict
    params_table: dict
    clauses_path: Path
    standards_path: Path
    checklist_path: Path
    cases_store: Path | None

    @property
    def profile_id(self) -> str:
        return str(self.profile.get("profile_id") or "unnamed")

    @property
    def company(self) -> str:
        return str(self.profile.get("company") or "")

    @property
    def fee_type_mapping(self) -> dict:
        return dict(self.profile.get("extraction", {}).get("fee_type_mapping") or {})


@dataclass(frozen=True)
class Profile:
    runtime: RuntimeContext
    extraction_patterns: dict = field(default_factory=dict)
    purpose_enums: tuple[str, ...] = ()

    @classmethod
    def load(cls, path: str | Path) -> "Profile":
        profile_path = Path(path).resolve()
        raw = yaml.safe_load(profile_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ProfileError("profile.yaml 结构无效：顶层必须是对象")
        for key in ("profile_id", "company", "policy_dir"):
            if not str(raw.get(key) or "").strip():
                raise ProfileError(f"profile 缺少必填字段：{key}")
        policies = (profile_path.parent / raw["policy_dir"]).resolve()
        if not policies.exists():
            raise ProfileError(f"policy_dir 不存在：{policies}")
        main = policies / str(raw.get("policy_set_file") or "POL-2026-01.yaml")
        standards = policies / str(raw.get("standards_file") or "standards_params.yaml")
        clauses = policies / str(raw.get("clauses_file") or "clauses.jsonl")
        checklist_file = policies / str(raw.get("checklist_file") or "checklist_v1.yaml")
        for label, item in (("policy_set_file", main), ("standards_file", standards),
                            ("clauses_file", clauses), ("checklist_file", checklist_file)):
            if not item.exists():
                raise ProfileError(f"{label} 不存在：{item}")
        params_table = _policy_engine.load_standards(standards)
        policy_set = _policy_engine.load_policy_bundle(policies)
        if policy_set.get("status") != "approved":
            raise ProfileError("主政策集 status 必须为 approved")
        if str(policy_set.get("_standards_path")) != str(standards):
            raise ProfileError(f"standards_file 与政策包实际参数表不一致：{policy_set.get('_standards_path')}")
        for clause_id in raw.get("required_clauses") or []:
            if _clause_retriever.get_clause(clause_id, clauses) is None:
                raise ProfileError(f"依据条款不存在：{clause_id}")
        _checklist.load_checklist(checklist_file)
        cases_store = raw.get("cases_store")
        runtime = RuntimeContext(
            profile=raw,
            policy_set=policy_set,
            params_table=params_table,
            clauses_path=clauses,
            standards_path=standards,
            checklist_path=checklist_file,
            cases_store=Path(cases_store) if cases_store else None,
        )
        extraction = dict(raw.get("extraction") or {})
        patterns = dict(extraction.get("patterns") or {})
        purpose_enums = tuple(extraction.get("purpose_enums") or [])
        return cls(runtime=runtime, extraction_patterns=patterns, purpose_enums=purpose_enums)

    def evaluate(self, claim: dict, report: dict, history: dict | None = None,
                 params_table: dict | None = None, l1_fields: dict | None = None) -> dict:
        profile_cfg = {
            "purpose_enums": self.purpose_enums,
            "patterns": self.extraction_patterns,
        }
        return _policy_engine.evaluate_detailed(
            claim, report, self.runtime.policy_set, history=history,
            params_table=params_table or self.runtime.params_table,
            profile=profile_cfg, l1_fields=l1_fields,
        )

    def prepare_questions(self, report: dict, evaluated: dict, history: dict | None = None):
        from ..engine import question_router as _router
        return _router.prepare_questions(
            report, evaluated, history,
            clauses_path=self.runtime.clauses_path,
            standards_path=self.runtime.standards_path,
            fee_type_mapping=self.runtime.fee_type_mapping,
        )


