# -*- coding: utf-8 -*-
"""End-to-end Profile runtime tests: deterministic evaluation, question routing, and profile validation."""
from pathlib import Path

import pytest

from openclaim.profile import Profile, ProfileError


PROFILE_PATH = Path(__file__).resolve().parents[1] / "profiles/demo/profile.yaml"


@pytest.fixture(scope="module")
def profile() -> Profile:
    return Profile.load(PROFILE_PATH)


def base_report(profile: Profile, **over):
    company = profile.runtime.company
    report = {
        "fdId": "fd_test",
        "docNumber": "ZDBX20269999999",
        "company": company,
        "reason": "",
        "amount": 0,
        "docCreateTime": "2026-12-15 09:00:00",
        "detailRows": [],
        "invoices": [],
        "issues": [],
        "attachments": [],
        "supports": [],
        "applySum": 0,
        "invoicedSum": 0,
        "invoiceSum": 0,
    }
    report.update(over)
    return report


def test_profile_load_and_policy_status(profile):
    assert profile.runtime.profile_id == "demo"
    assert profile.runtime.policy_set["status"] == "approved"
    assert len(profile.runtime.policy_set["rules"]) == 27


def test_profile_extraction_and_hard_limit(profile):
    report = base_report(
        profile,
        reason="高级接待客户用餐，共3人",
        detailRows=[{"feeType": "业务招待费", "apply": 600, "invoice": 600, "happenDate": "2026-12-11"}],
        invoices=[{
            "invoiceNo": "1" * 20, "total": 600, "buyer": profile.runtime.company,
            "items": ["*餐饮服务*餐费"], "kind": "pdf", "file": "a.pdf",
        }],
    )
    result = profile.evaluate({"fdId": "fd_test"}, report)
    hits = [f for f in result["findings"] if f["policy_ref"] == "POL-2026-01#4.2-B"]
    assert len(hits) == 1 and hits[0]["result"] == "fail"
    assert result["degraded"] is False


def test_profile_grade_unknown_becomes_question(profile):
    report = base_report(
        profile,
        reason="招待客户用餐",
        detailRows=[{"feeType": "业务招待费", "apply": 600, "invoice": 600, "happenDate": "2026-12-11"}],
        invoices=[{
            "invoiceNo": "1" * 20, "total": 600, "buyer": profile.runtime.company,
            "items": ["*餐饮服务*餐费"], "kind": "pdf", "file": "a.pdf",
        }],
    )
    result = profile.evaluate({"fdId": "fd_test"}, report)
    questions = profile.prepare_questions(report, result)
    assert result["hard_degraded"] is True
    assert questions["pending_questions"][0]["qid"] == "Q-ENT-MEAL-GRADE"


def test_profile_requires_approved_policy_and_assets(tmp_path):
    source = PROFILE_PATH.parent
    target = tmp_path / "bad-profile"
    import shutil
    shutil.copytree(source, target)
    policy_file = target / "policies" / "POL-2026-01.yaml"
    text = policy_file.read_text(encoding="utf-8").replace("status: approved", "status: draft", 1)
    policy_file.write_text(text, encoding="utf-8")
    with pytest.raises(ProfileError):
        Profile.load(target / "profile.yaml")


def test_profile_missing_required_clause(tmp_path):
    source = PROFILE_PATH.parent
    target = tmp_path / "missing-clause"
    import shutil
    shutil.copytree(source, target)
    profile_file = target / "profile.yaml"
    text = profile_file.read_text(encoding="utf-8").replace(
        "required_clauses: [CL-HJ-4.1, CL-HJ-4.2, CL-HJ-4.3]",
        "required_clauses: [CL-NO-SUCH]",
    )
    profile_file.write_text(text, encoding="utf-8")
    with pytest.raises(ProfileError):
        Profile.load(target / "profile.yaml")
