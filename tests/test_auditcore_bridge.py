# -*- coding: utf-8 -*-
"""AuditCore bridge tests: b-harness/OA contract compatibility."""
import json
import shutil

import pytest

from scripts.auditcore_bridge import (
    BridgeContext,
    BridgeError,
    adapt_rule_issues,
    agent_text_findings,
    build_opinion,
    decide_confidence,
    decide_recommendation,
    decide_risk_level,
    save_opinion,
    validate_opinion,
)


ROOT = r"E:\workspace\2026-12-04-09-39-11"
PROFILE = ROOT + r"\.oa\profile.yaml"
SAMPLE_FD = "1a2ad35f8df94fd337aec47477a979e2"
HARD_BLOCK_FD = "19b5089b95e6c1faacf5bd142eda36d7"
LLM_CFG = {"enabled": True, "endpoint": "http://127.0.0.1:9/v1", "model": "fake", "provider": "test"}


def test_adapt_rule_issues_maps_levels_and_refs():
    findings = adapt_rule_issues({
        "issues": [
            {"rule": "R1", "level": "blocking", "msg": "金额不符"},
            {"rule": "-", "level": "info", "msg": "附件含支撑材料，未参与勾稽"},
        ]
    })
    assert findings[0]["source"] == "rule"
    assert findings[0]["rule_ref"] == "R1"
    assert findings[0]["result"] == "fail"
    assert findings[1]["rule_ref"] is None
    assert findings[1]["result"] == "pass"


def test_decision_mapping_is_deterministic():
    findings = [{"severity": "blocking"}]
    assert decide_recommendation("不通过", findings, [], False) == "return"
    assert decide_risk_level("return", findings) == "high"
    assert decide_recommendation("通过", [{"severity": "info"}], [], False) == "pass"
    assert decide_recommendation("通过", [{"severity": "warning"}], [], False) == "supplement"
    assert decide_confidence({}, [{"severity": "info"}], 2, 0)["level"] == "medium"


def test_agent_text_findings_do_not_adjudicate():
    findings = agent_text_findings({"analyze": "事由分析", "advisory_notes": ["补一"]})
    assert all(item["source"] == "agent" for item in findings)
    assert all(item["severity"] == "info" for item in findings)


def test_bridge_builds_schema_compatible_opinion(tmp_path):
    ctx = BridgeContext(ROOT, PROFILE)
    report = ctx.read_report(SAMPLE_FD)
    opinion = build_opinion(report, ctx, history={})
    validate_opinion(opinion)
    assert opinion["claim_id"] == SAMPLE_FD
    assert opinion["needs_human_review"] is True
    assert opinion["recommendation"] in ("pass", "supplement", "return")
    assert opinion["risk_level"] in ("low", "medium", "high")
    assert opinion["policy_set"]["status"] == "approved"
    assert opinion["audit_trail"]["input_fingerprint"]
    assert opinion["audit_trail"]["rules_bundle_hash"]


def test_bridge_saves_supersedes_and_confirms(tmp_path):
    ctx = BridgeContext(ROOT, PROFILE)
    report = ctx.read_report(SAMPLE_FD)
    out_dir = tmp_path / "auditcore_prereview"
    first = build_opinion(report, ctx, history={})
    save_opinion(report, first, out_dir)
    second = build_opinion(report, ctx, history={})
    saved = save_opinion(report, second, out_dir)
    assert saved.exists()
    assert second["supersedes"] is None
    confirmed = __import__("scripts.auditcore_bridge", fromlist=["confirm_opinion"]).confirm_opinion(
        SAMPLE_FD, ctx, out_dir, mode="adopt", reviewer="bridge-tester", reason="自动测试")
    assert confirmed["status"] == "confirmed"
    assert confirmed["approval"]["operator"] == "bridge-tester"
    assert confirmed["approval"]["previous_approval_hash"] is None


def test_bridge_requires_existing_report(tmp_path):
    ctx = BridgeContext(ROOT, PROFILE)
    with pytest.raises(BridgeError):
        ctx.read_report("missing")


def test_bridge_model_layer_short_circuits_on_hard_block():
    # 模型层接入后，硬阻断仍由 question_router 短路（0 次模型调用），且模型不得改判确定性结论。
    ctx = BridgeContext(ROOT, PROFILE)
    report = ctx.read_report(HARD_BLOCK_FD)
    opinion = build_opinion(report, ctx, history={}, llm_cfg=LLM_CFG)
    validate_opinion(opinion)
    route = opinion["audit_trail"]["route"]
    assert route["decision"] == "hard_block_short_circuit"
    assert route["llm_calls"] == 0
    assert opinion["recommendation"] == "return"
    assert opinion["needs_human_review"] is True
