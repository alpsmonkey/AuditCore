# -*- coding: utf-8 -*-
"""Four-layer template, scaffold, and runtime integration tests."""
from pathlib import Path
import shutil

import yaml

from openclaim.adapter.templates import build_adapter, list_templates as list_adapters
from openclaim.model.templates import build_contract, build_prompt, list_contracts, list_prompts
from openclaim.policy.templates import build_policy_asset
from openclaim.rules.templates import build_rule, list_templates as list_rules
from openclaim.style.templates import render_report
from openclaim.scaffold import scaffold
from openclaim.templates import TemplateLibrary, render_template


def test_all_template_layers_are_loaded():
    data = TemplateLibrary.load()
    assert {"adapter", "rules", "policy", "model", "style", "profile"} <= set(data)


def test_adapter_templates_render_without_unresolved_placeholders():
    assert {"file", "http", "webhook"} <= set(list_adapters())
    adapter = build_adapter(
        "http", base_url="https://example.com", token="demo", run_id="R1", company="示例公司"
    )
    assert adapter["url"] == "https://example.com/claims"
    assert adapter["headers"]["Authorization"] == "Bearer demo"


def test_rule_templates_are_within_engine_vocabulary():
    assert set(list_rules()) <= {"limit", "date_window", "required_attachments", "category_allowlist",
                                 "condition", "risk_signal", "buyer_matches_company", "duplicate_invoice_no"}
    rule = build_rule(
        "limit", id="NEW#1", item="餐饮限额", effective_from="2026-01-01",
        fee_type_contains="餐饮", limit_param="MEAL_CAP", per="person_per_meal",
    )
    assert rule["check"] == "limit"
    assert rule["params"]["limit_param"] == "MEAL_CAP"


def test_policy_templates_render_structured_fragments():
    param = build_policy_asset(
        "param", param_id="MEAL_CAP", name="餐饮上限", value=100, unit="CNY",
        effective_from="2026-01-01", effective_to=None, basis_clause="X", version="1", owner="policy",
    )
    assert param["param_id"] == "MEAL_CAP" and param["effective_to"] is None
    policy_set = build_policy_asset(
        "policy_set", policy_set_id="NEW", title="新公司制度", version="1",
        effective_date="2026-01-01", owner="policy", rules=[{"id": "NEW#1"}],
    )
    assert policy_set["rules"] == [{"id": "NEW#1"}]


def test_model_prompts_and_contracts_are_separated():
    assert {"field_extract", "question_answers", "report_analysis"} == set(list_prompts())
    assert {"field_extract", "question_answers", "report_analysis"} == set(list_contracts())
    prompt = build_prompt("field_extract", fields=["headcount"], purpose_enums=["A"], reason="3人")
    assert "只输出 JSON" in prompt["system"]


def test_style_renders_findings_and_questions():
    text = render_report({
        "profile_id": "demo",
        "findings": [{"item": "限额", "result": "fail", "msg": "超限", "policy_ref": "NEW#1"}],
        "pending_questions": [{"qid": "Q1", "kind": "choice", "question": "级别？"}],
    })
    assert "# 预审意见 · demo" in text and "⛔" in text and "🎯" in text


def test_render_template_keeps_unknown_placeholders():
    assert render_template("x-${missing}", {}) == "x-${missing}"
    assert render_template("x-${missing|fallback}", {}) == "x-fallback"


def test_scaffold_generates_four_layer_directory(tmp_path):
    target = tmp_path / "new-company"
    path = scaffold(target, {
        "profile_id": "new-company",
        "company": "新公司",
        "description": "OpenClaim scaffold",
        "policy_set_id": "NEW",
        "title": "新公司制度",
        "version": "1",
        "effective_date": "2026-01-01",
        "owner": "policy",
        "rules": [],
        "params": [],
        "clause_id": "CL-X",
        "source_id": "SRC",
        "source_title": "制度",
        "clause_no": "1",
        "path": "1",
        "text": "条款",
        "fee_types": ["餐饮"],
        "policy_refs": [],
        "param_ids": [],
        "page": 1,
        "checklist_id": "CK-1",
        "dimension": "A",
        "dimension_name": "制度标准",
        "layer": "L3",
        "data_source": "明细",
        "automability": "hard_rule",
    })
    assert (path / "profile.yaml").exists()
    assert (path / "policies" / "POLICY_SET.yaml").exists()
    assert (path / "adapters" / "access.yaml").exists()
    assert (path / "rules" / "rules.yaml").exists()
    assert (path / "model" / "model.yaml").exists()
    assert (path / "styles" / "report.yaml").exists()
    profile = yaml.safe_load((path / "profile.yaml").read_text(encoding="utf-8"))
    assert profile["profile_id"] == "new-company"
    policy = yaml.safe_load((path / "policies" / "POLICY_SET.yaml").read_text(encoding="utf-8"))
    assert policy["policy_set"] == "NEW" and policy["rules"] == []
