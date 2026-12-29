# -*- coding: utf-8 -*-
"""Bridge b-harness/OA reports into the AuditCore engine.

This script is intentionally deployment-local: it points AuditCore at an
existing company data root (rules reports, policy bundle, clauses, cases) and
writes AuditCore opinions next to the local audit data. No OA writes and no
implicit network calls.

Usage:
  python auditcore_bridge.py --root E:\\path\\to\\company --fd <fdId>
  python auditcore_bridge.py --root E:\\path\\to\\company --sample out\\_sample_fds.json
  python auditcore_bridge.py --root E:\\path\\to\\company --bridge out\\agent_<fd>.json

The generated opinion uses the b-harness client contract:
  schema_version=prereview/v1.1, recommendation, risk_level, findings,
  pending_questions, audit_trail, needs_human_review=True.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path

from openclaim.engine import checklist as checklist_mod
from openclaim.engine import clause_retriever
from openclaim.engine import policy_engine
from openclaim.engine import redact
from openclaim.engine import rules_registry
from openclaim.engine import verifiers


LEVEL_TO_RESULT = {"blocking": "fail", "warning": "warn", "info": "pass", "note": "pass"}
UNKNOWN_HINTS = ("未解析", "无法", "未能", "缺失")
SRC_TAG = {"rule": "规则", "policy": "政策", "agent": "AI 参考"}
SEV_TAG = {"blocking": "阻断", "warning": "存疑", "info": "说明", "note": "税法提示"}
REC_TAG = {"pass": "建议通过", "supplement": "需补正", "return": "建议退回"}
SEV_CN = {"low": "低", "medium": "中", "high": "高"}
RESULT_CN = {"pass": "通过", "warn": "存疑", "fail": "不符", "unknown": "未知"}
ITEM_HINTS = {
    "R1": "金额勾稽", "R3": "主体一致", "R4": "语义匹配", "R5": "开票日期",
    "R6": "差旅补贴提示", "R7": "餐饮专票提示", "R8": "明细未填发票金额",
    "R9": "票据未解析", "R10": "说明勾稽",
}
TEXT_AGENT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["analyze", "advisory_notes"],
    "properties": {
        "analyze": {"type": "string", "maxLength": 400},
        "advisory_notes": {"type": "array", "items": {"type": "string", "maxLength": 120}},
    },
}


class BridgeError(ValueError):
    """Bridge input, profile, or output contract is invalid."""


def stable_json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def guess_item(rule: str, msg: str) -> str:
    if rule in ITEM_HINTS:
        return ITEM_HINTS[rule]
    if "税法" in msg or "元：" in msg:
        return "税法提示"
    if "支撑材料" in msg:
        return "附件列示"
    return "规则意见"


def adapt_rule_issues(report: dict) -> list[dict]:
    findings = []
    for index, issue in enumerate(report.get("issues") or []):
        msg = str(issue.get("msg") or "")
        result = LEVEL_TO_RESULT.get(issue.get("level") or "info", "unknown")
        if result == "pass" and any(hint in msg for hint in UNKNOWN_HINTS):
            result = "unknown"
        rule_no = issue.get("rule") or ""
        findings.append({
            "id": f"R-{index + 1:02d}", "source": "rule",
            "rule_ref": rule_no if rule_no and rule_no != "-" else None,
            "policy_ref": None, "item": guess_item(rule_no, msg), "result": result,
            "severity": issue.get("level") or "info", "evidence": msg[:200],
            "msg": msg, "confidence": "high" if result != "unknown" else "low",
            "superseded_by": None,
        })
    return findings


def decide_recommendation(rules_verdict: str, findings: list[dict], missing: list[str],
                          degraded: bool) -> str:
    severities = {finding["severity"] for finding in findings}
    if str(rules_verdict).startswith("不通过") or "blocking" in severities:
        return "return"
    if degraded or str(rules_verdict).startswith("存疑") or "warning" in severities or missing:
        return "supplement"
    return "pass"


def decide_risk_level(recommendation: str, findings: list[dict]) -> str:
    severities = {finding["severity"] for finding in findings}
    if recommendation == "return" or "blocking" in severities:
        return "high"
    if recommendation == "supplement" or "warning" in severities:
        return "medium"
    return "low"


def decide_confidence(report: dict, findings: list[dict], rules_evaluated: int | None,
                      rules_degraded: int) -> dict:
    invoices = report.get("invoices") or []
    parsed_amount = sum(item.get("total") or 0 for item in invoices if item.get("total"))
    total_amount = report.get("invoiceSum") or 0
    evidence_coverage = round(min(1.0, parsed_amount / total_amount), 3) if total_amount > 0 else None
    if rules_evaluated is not None and rules_evaluated > 0:
        policy_coverage = round(max(0.0, min(1.0, (rules_evaluated - rules_degraded) / rules_evaluated)), 3)
    else:
        policy_findings = [item for item in findings if item["source"] == "policy"]
        policy_coverage = 1.0 if rules_evaluated == 0 else (
            round(len([item for item in policy_findings if item["result"] != "unknown"]) / len(policy_findings), 3)
            if policy_findings else None)
    if evidence_coverage is not None and evidence_coverage >= 0.95 and (
            policy_coverage is None or policy_coverage >= 0.8):
        level = "high"
    elif evidence_coverage is not None and evidence_coverage >= 0.8 and (
            policy_coverage is None or policy_coverage >= 0.5):
        level = "medium"
    elif evidence_coverage is None and (policy_coverage is None or policy_coverage >= 0.8) and not any(
            item["severity"] in ("blocking", "warning") for item in findings):
        level = "medium"
    else:
        level = "low"
    return {"level": level, "evidence_coverage": evidence_coverage,
            "policy_coverage": policy_coverage, "derivation": "deterministic"}


def build_suggestions(findings: list[dict], missing: list[str]) -> list[str]:
    out = []
    for item in missing:
        out.append(f"补齐：{item}")
    for finding in findings:
        if finding["source"] != "policy":
            continue
        if finding["result"] == "fail" and finding.get("policy_ref"):
            out.append(f"按 {finding['policy_ref']} 核准口径调整：{finding['msg'][:80]}")
        elif finding["result"] == "unknown" and finding["severity"] in ("warning", "blocking"):
            out.append(f"人工核实：{finding['msg'][:90]}")
    return list(dict.fromkeys(out))[:10]


def hashable_input(obj):
    volatile = {"auditedAt", "attachmentsCleaned", "evidence_preserved_count", "evidence_policy"}
    if isinstance(obj, dict):
        out = {}
        for key, value in obj.items():
            if key in volatile or str(key).startswith("__"):
                continue
            if key == "_raw_text":
                out["_raw_text_sha256"] = hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()
            else:
                out[key] = hashable_input(value)
        return out
    if isinstance(obj, list):
        return [hashable_input(item) for item in obj]
    return obj


def raw_input_sha256(report: dict) -> str:
    return hashlib.sha256(stable_json(hashable_input(report)).encode("utf-8")).hexdigest()


def input_fingerprint(report: dict, policy_set: dict, model_id: str, prompt_hash: str,
                      clause_hash: str, extra: dict | None = None) -> str:
    digest = hashlib.sha256()
    digest.update((report.get("fdId") or "").encode("utf-8"))
    digest.update(raw_input_sha256(report).encode("utf-8"))
    digest.update(stable_json({
        "verdict": report.get("verdict"),
        "docCreateTime": report.get("docCreateTime") or report.get("submitDate") or "",
        "company": report.get("company") or "",
        "issues": [(item.get("rule"), item.get("level"), item.get("msg")) for item in report.get("issues") or []],
        "sums": [report.get("applySum"), report.get("invoicedSum"),
                 report.get("noInvoiceSum"), report.get("invoiceSum")],
        "rows": [(row.get("feeType"), row.get("apply"), row.get("invoice"), row.get("happenDate"))
                 for row in report.get("detailRows") or []],
        "invoices": [(item.get("invoiceNo"), item.get("date"), item.get("total"),
                      item.get("buyer"), item.get("seller"), item.get("items"))
                     for item in report.get("invoices") or []],
    }).encode("utf-8"))
    digest.update(rules_registry_version(policy_set, clause_hash).encode("utf-8"))
    digest.update(stable_json({key: policy_set.get(key) for key in ("policy_set", "version", "status", "rules")}).encode("utf-8"))
    digest.update((clause_hash + "|" + stable_json(extra or {})).encode("utf-8"))
    digest.update((model_id or "").encode("utf-8"))
    digest.update((prompt_hash or "").encode("utf-8"))
    return digest.hexdigest()[:16]


def rules_registry_version(policy_set: dict, clause_hash: str) -> str:
    digest = hashlib.sha256()
    digest.update(stable_json({"rules": policy_set.get("rules") or []}).encode("utf-8"))
    digest.update((clause_hash or "").encode("utf-8"))
    digest.update(str(policy_engine.TOLERANCE).encode("utf-8"))
    return "auditcore-" + digest.hexdigest()[:12]


class BridgeContext:
    def __init__(self, root: Path, profile_path: Path):
        root = Path(root)
        profile_path = Path(profile_path)
        self.root = root.resolve()
        self.profile_path = profile_path.resolve()
        self.profile = _load_profile(self.profile_path)
        policies = (self.profile_path.parent / str(self.profile.get("policy_dir") or "policies")).resolve()
        if not policies.exists():
            raise BridgeError(f"policy_dir does not exist: {policies}")
        self.policies = policies
        self.results_dir = self.root / "audit_results"
        standards = policies / str(self.profile.get("standards_file") or "standards_params.yaml")
        clauses = policies / str(self.profile.get("clauses_file") or "clauses.jsonl")
        checklist_path = policies / str(self.profile.get("checklist_file") or "checklist_v1.yaml")
        self.params_table = policy_engine.load_standards(standards)
        self.policy_set = policy_engine.load_policy_bundle(policies)
        if self.policy_set.get("status") != "approved":
            raise BridgeError("主政策集 status 必须为 approved")
        self.clause_hash = clause_retriever.clauses_hash(clauses)
        self.checklist_path = checklist_path
        self.ruleset_version = rules_registry_version(self.policy_set, self.clause_hash)

    def read_report(self, fd: str) -> dict:
        if not self.results_dir.exists():
            raise BridgeError(f"audit_results does not exist: {self.results_dir}")
        for path in self.results_dir.glob("*.json"):
            if path.name.startswith("_"):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if data.get("fdId") == fd:
                return _enrich_report_meta(data, self.results_dir / "_task_feed_cache.json")
        raise BridgeError(f"规则报告不存在：{fd}")


_META_CACHE: dict = {}


def _enrich_report_meta(report: dict, cache_path: Path) -> dict:
    """只读本地缓存补齐老报告缺失的 docCreateTime（提交日），不发起 OA 网络请求。

    避免 date_window 因历史报告无提交日期而全部标 degraded，也绝不回退去用 date.today()。
    与 .oa/prereview.py 的 _enrich_report_meta 行为保持一致。
    """
    if report.get("docCreateTime") or report.get("submitDate"):
        return report
    fd = report.get("fdId") or ""
    if not fd:
        return report
    key = str(cache_path)
    try:
        mt = cache_path.stat().st_mtime
        ent = _META_CACHE.get(key)
        if not ent or ent[0] != mt:
            raw = json.loads(cache_path.read_text(encoding="utf-8")) or {}
            m = {}
            idx = raw.get("index") or {}
            if isinstance(idx, dict):
                for key2, value in idx.items():
                    if isinstance(value, dict) and value.get("docCreateTime"):
                        m[key2] = value["docCreateTime"]
            payload = raw.get("payload") or {}
            for doc in (payload.get("docs") or []):
                if isinstance(doc, dict) and doc.get("fdId") and doc.get("docCreateTime"):
                    m.setdefault(doc["fdId"], doc["docCreateTime"])
            ent = (mt, m)
            _META_CACHE[key] = ent
        dc = (ent[1].get(fd) or "")
        if dc:
            out = dict(report)
            out["docCreateTime"] = str(dc)
            return out
    except Exception:  # noqa: BLE001 — 缓存缺失/损坏时保持原报告不阻断
        pass
    return report


def _load_profile(path: Path) -> dict:
    import yaml
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise BridgeError("profile.yaml 结构无效")
    return raw


def opinion_path(report: dict, out_dir: Path) -> Path:
    doc = report.get("docNumber") or report.get("fdId") or "unknown"
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir / f"{doc}.json"


def read_opinion(fd: str, out_dir: Path) -> dict | None:
    for path in Path(out_dir).glob("*.json"):
        if path.name.startswith("_"):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if data.get("claim_id") == fd:
            return data
    return None


def agent_text_findings(raw: dict) -> list[dict]:
    out = []
    analyze = str(raw.get("analyze") or "").strip()
    if analyze:
        out.append({
            "id": "A-01", "source": "agent", "rule_ref": None, "policy_ref": None,
            "item": "事由分析（AI）", "result": "unknown", "severity": "info",
            "evidence": "模型生成的文字分析，供参考，不作为裁决依据",
            "msg": analyze[:200], "confidence": "low", "superseded_by": None,
        })
    for index, note in enumerate(raw.get("advisory_notes") or []):
        if not str(note or "").strip():
            continue
        out.append({
            "id": f"A-{index + 2:02d}", "source": "agent", "rule_ref": None, "policy_ref": None,
            "item": "补正建议（AI）", "result": "unknown", "severity": "info",
            "evidence": "模型生成的补正建议，供参考", "msg": str(note)[:200],
            "confidence": "low", "superseded_by": None,
        })
    return out


def build_opinion(report: dict, ctx: BridgeContext, history: dict | None = None,
                  model_meta: dict | None = None, agent_findings: list[dict] | None = None,
                  verifier_results: list[dict] | None = None, tokens: dict | None = None,
                  model_calls: list[dict] | None = None,
                  llm_cfg: dict | None = None) -> dict:
    started = time.time()
    trace_id = str(uuid.uuid4())
    report_eff = dict(report)
    claim = {
        "fdId": report_eff.get("fdId") or "",
        "docNumber": report_eff.get("docNumber") or "",
        "submitDate": report_eff.get("docCreateTime") or "",
    }
    rule_findings = adapt_rule_issues(report_eff)
    evaluated = policy_engine.evaluate_detailed(
        claim, report_eff, ctx.policy_set, history=history or {},
        params_table=ctx.params_table,
        profile={
            "purpose_enums": tuple((ctx.profile.get("extraction") or {}).get("purpose_enums") or []),
            "patterns": dict((ctx.profile.get("extraction") or {}).get("patterns") or {}),
        },
    )
    from openclaim.engine import question_router
    route_decision = {"decision": "auditcore_deterministic", "short_circuit": False,
                      "llm_calls": 0, "reason": "AuditCore deterministic engine"}
    route_errors: list[str] = []
    if llm_cfg and llm_cfg.get("enabled"):
        # 模型层：execute_route 负责硬阻断/硬降级短路、软待决逐题解答、V1–V6 校验与模型传输。
        # recommendation/risk_level/confidence 仍由确定性逻辑决定，模型不得改判。
        routed = question_router.execute_route(
            report_eff, evaluated, rule_findings, {"llm": llm_cfg},
            model_caller=None, policy_set=ctx.policy_set,
            history=history or {}, params_table=ctx.params_table)
        evaluated = routed["pol_res"]
        pending_questions = routed["pending_questions"]
        clause_ids = list(routed["clauses_retrieved"])
        case_ids = list(routed["cases_retrieved"])
        route_decision = routed["route"]
        route_errors = list(routed.get("errors") or [])
        if routed.get("model_meta"):
            model_meta = routed["model_meta"]
        agent_findings = list(agent_findings or []) + list(routed.get("agent_findings") or [])
        verifier_results = list(verifier_results or []) + list(routed.get("verifier_results") or [])
        model_calls = list(model_calls or []) + list(routed.get("model_calls") or [])
        tokens = dict(tokens or {"prompt": 0, "completion": 0})
        for key, value in (routed.get("usage") or {}).items():
            tokens[key] = int(tokens.get(key, 0) or 0) + int(value or 0)
    else:
        question_view = question_router.prepare_questions(
            report_eff, evaluated, history=history or {},
            clauses_path=ctx.policies / str(ctx.profile.get("clauses_file") or "clauses.jsonl"),
            standards_path=ctx.policies / str(ctx.profile.get("standards_file") or "standards_params.yaml"),
            fee_type_mapping=dict((ctx.profile.get("extraction") or {}).get("fee_type_mapping") or {}),
        )
        pending_questions = question_view["pending_questions"]
        clause_ids = [item["clause_id"] for item in question_view["clauses"]]
        case_ids = [item["case_id"] for item in question_view["cases"]]
    findings = list(rule_findings)
    for index, item in enumerate(evaluated["findings"]):
        item = dict(item)
        item["id"] = f"P-{index + 1:02d}"
        findings.append(item)
    for index, item in enumerate(agent_findings or []):
        item = dict(item)
        item["id"] = f"A-{index + 1:02d}"
        findings.append(item)
    missing = list(dict.fromkeys(evaluated["missing"]))
    recommendation = decide_recommendation(
        report_eff.get("verdict") or "", findings, missing, degraded=evaluated["degraded"])
    risk_level = decide_risk_level(recommendation, findings)
    confidence = decide_confidence(
        report_eff, findings, evaluated["rules_evaluated"], evaluated["rules_degraded_count"])
    checklist_summary = checklist_mod.coverage_summary(
        report_eff, evaluated["applied"], ctx.checklist_path)
    rules_fired = sorted({item["policy_ref"] for item in evaluated["findings"]
                          if item.get("policy_ref") and item.get("result") in ("fail", "warn")})
    tokens = tokens or {"prompt": 0, "completion": 0}
    opinion = {
        "schema_version": "prereview/v1.1",
        "claim_id": claim["fdId"],
        "doc_number": report_eff.get("docNumber") or "",
        "doc_subject": str(report_eff.get("docSubject") or "")[:120],
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "rules_verdict": report_eff.get("verdict") or "",
        "recommendation": recommendation,
        "risk_level": risk_level,
        "degraded": bool(evaluated["degraded"]),
        "hard_degraded": bool(evaluated["hard_degraded"]),
        "rules_degraded": list(evaluated["degraded_rules"]),
        "hard_degraded_rules": list(evaluated["hard_degraded_rules"]),
        "params_used": evaluated["params_used"],
        "field_provenance": {},
        "checklist": checklist_summary,
        "pending_questions": pending_questions,
        "findings": findings,
        "missing_documents": missing,
        "suggestions": build_suggestions(findings, missing),
        "policy_set": {
            "id": ctx.policy_set.get("policy_set", ""),
            "version": str(ctx.policy_set.get("version", "")),
            "status": ctx.policy_set.get("status", ""),
            "rules_applied": evaluated["applied"],
        },
        "ruleset_version": ctx.ruleset_version,
        "model": model_meta,
        "agent_unavailable": False,
        "confidence": confidence,
        "needs_human_review": True,
        "status": "draft",
        "approval": None,
        "audit_trail": {
            "trace_id": trace_id,
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started)),
            "duration_ms": int((time.time() - started) * 1000),
            "tool_calls": [],
            "tokens": tokens,
            "input_fingerprint": input_fingerprint(
                report_eff, ctx.policy_set, (model_meta or {}).get("id", ""),
                (model_meta or {}).get("prompt_hash") or "", ctx.clause_hash,
                extra={"params_used": evaluated["params_used"],
                       "bundle_hash": ctx.policy_set.get("bundle_hash")}),
            "errors": route_errors,
            "verifier_results": list(verifier_results or []),
            "derived_fields": dict(evaluated.get("facts_summary") or {}),
            "field_provenance": {},
            "rules_fired": rules_fired,
            "rules_degraded": list(evaluated["degraded_rules"]),
            "params_used": evaluated["params_used"],
            "clauses_retrieved": clause_ids,
            "cases_retrieved": case_ids,
            "route": route_decision,
            "l1_fields": {},
            "raw_input_sha256": raw_input_sha256(report_eff),
            "model_calls": list(model_calls or []),
            "rules_bundle_hash": str(ctx.policy_set.get("bundle_hash") or ""),
            "clauses_hash": ctx.clause_hash,
        },
        "supersedes": None,
    }
    validate_opinion(opinion)
    return opinion


def validate_opinion(opinion: dict) -> None:
    import jsonschema
    schema_path = Path(__file__).resolve().parents[1] / "contracts" / "prereview_schema.json"
    if not schema_path.exists():
        raise BridgeError(f"prereview schema missing: {schema_path}")
    jsonschema.validate(opinion, json.loads(schema_path.read_text(encoding="utf-8")))


def render_report(opinion: dict) -> str:
    lines = [f"# 报销预审查验报告 · {opinion.get('doc_number') or opinion['claim_id']}", ""]
    lines += [
        f"- 单据主题：{opinion.get('doc_subject', '')}",
        f"- 规则审计结论：{opinion['rules_verdict']}",
        f"- **预审建议：{REC_TAG[opinion['recommendation']]}**（风险等级：{SEV_CN[opinion['risk_level']]}）",
        f"- 降级防漏：{'存在待人工核实规则（未无条件放行）' if opinion.get('degraded') else '无（适用规则均完成求值）'}"
        + (f" → {', '.join(opinion.get('rules_degraded') or [])}" if opinion.get("rules_degraded") else ""),
        f"- 政策集：{opinion['policy_set']['id']} v{opinion['policy_set']['version']}（{opinion['policy_set']['status']}）",
        f"- 规则版本：{opinion['ruleset_version']}",
        "- 人工确认：未确认（机器预审草稿，仅供审核岗参考）",
        f"- 置信度：{opinion['confidence']['level']}（确定性推导，非模型自评）",
        f"- 生成时间：{opinion['generated_at']}；AI 参与：{opinion['model'].get('id', '') if opinion['model'] else '无（确定性输出）'}",
        "",
        "## 逐项查验（findings）", "",
        "| 来源 | 归因 | 项目 | 结果 | 级别 | 证据 |", "|---|---|---|---|---|---|",
    ]

    def cell(value) -> str:
        return str(value if value is not None else "").replace("|", "\\|").replace("\n", " ")

    for finding in opinion["findings"]:
        ref = finding.get("rule_ref") or finding.get("policy_ref") or "-"
        lines.append(f"| {cell(SRC_TAG[finding['source']])} | {cell(ref)} | {cell(finding['item'])} | "
                     f"{cell(RESULT_CN[finding['result']])} | {cell(SEV_TAG.get(finding['severity'], finding['severity']))} | "
                     f"{cell(finding['evidence'][:80])} |")
    if opinion.get("missing_documents"):
        lines += ["", "## 缺件清单", ""] + [f"- {item}" for item in opinion["missing_documents"]]
    questions = opinion.get("pending_questions") or []
    if questions:
        lines += ["", "## 逐题待决问题（question_id）", "",
                  "| qid | 类型 | 问题 | 状态 | 解答/结论 |", "|---|---|---|---|---|"]
        for question in questions:
            answer = question.get("answer") or {}
            answer_text = answer.get("reason") or (
                f"选定 {question.get('resolved_value')}" if question.get("resolved_value") else "—")
            lines.append(f"| {cell(question.get('qid'))} | {cell(question.get('kind'))} | "
                         f"{cell(str(question.get('question') or '')[:60])} | {cell(question.get('status'))} | "
                         f"{cell(str(answer_text)[:60])} |")
    if opinion.get("suggestions"):
        lines += ["", "## 补正建议", ""] + [f"- {item}" for item in opinion["suggestions"]]
    checklist = opinion.get("checklist") or {}
    lines += ["", f"> 审核要点台账覆盖：{checklist.get('covered_by_executed_rules')}/{checklist.get('total_points')} "
                  f"要点本单已由执行规则覆盖，人工-only {checklist.get('manual_only')} 项", "",
              "## 结论与留痕", "",
              "> 本意见为**预审建议**（needs_human_review=true），最终 go/nogo 由审核岗在 OA 内决定。",
              f"> trace_id={opinion['audit_trail']['trace_id']}；指纹={opinion['audit_trail']['input_fingerprint']}；"
              f"耗时 {opinion['audit_trail']['duration_ms']}ms。"]
    return "\n".join(lines)


def save_opinion(report: dict, opinion: dict, out_dir: Path) -> Path:
    path = opinion_path(report, out_dir)
    old = read_opinion(report.get("fdId") or "", out_dir)
    if old and old.get("audit_trail", {}).get("input_fingerprint") != \
            opinion["audit_trail"]["input_fingerprint"]:
        opinion["supersedes"] = old.get("audit_trail", {}).get("input_fingerprint")
    payload_json = json.dumps(opinion, ensure_ascii=False, indent=1)
    payload_md = render_report(opinion)
    tmp_json = path.with_suffix(f".json.{os.getpid()}.tmp")
    tmp_md = path.with_suffix(f".md.{os.getpid()}.tmp")
    tmp_json.write_text(payload_json, encoding="utf-8")
    tmp_md.write_text(payload_md, encoding="utf-8")
    os.replace(tmp_json, path)
    os.replace(tmp_md, path.with_suffix(".md"))
    return path


def _write_trail_snapshot(report: dict, opinion: dict, out_dir: Path) -> Path:
    doc = re.sub(r'[\\/:*?"<>|]', "_", str(report.get("docNumber") or opinion["claim_id"] or "unknown"))
    trail_dir = out_dir.parent / "trail" / doc
    trail_dir.mkdir(parents=True, exist_ok=True)
    trace_id = opinion["audit_trail"]["trace_id"]
    path = trail_dir / f"{trace_id}.json"
    snapshot = {
        "snapshot_version": "1.0", "trace_id": trace_id,
        "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "claim_id": opinion["claim_id"], "doc_number": opinion.get("doc_number"),
        "input_fingerprint": opinion["audit_trail"]["input_fingerprint"],
        "raw_input_sha256": opinion["audit_trail"]["raw_input_sha256"],
        "ruleset_version": opinion["ruleset_version"],
        "inputs_snapshot": {"fdId": report.get("fdId"), "verdict": report.get("verdict")},
        "policy_snapshot": {"rules_bundle_hash": opinion["audit_trail"]["rules_bundle_hash"],
                            "clauses_hash": opinion["audit_trail"]["clauses_hash"]},
        "opinion": opinion,
    }
    with open(path, "x", encoding="utf-8") as handle:
        handle.write(json.dumps(snapshot, ensure_ascii=False, indent=1))
    return path


def confirm_opinion(fd: str, ctx: BridgeContext, out_dir: Path, mode: str = "adopt",
                    final_recommendation: str | None = None, reason: str = "",
                    reviewer: str | None = None, expected_trace_id: str | None = None) -> dict:
    from openclaim.engine.actor import resolve_actor_name
    if mode not in ("adopt", "override"):
        raise BridgeError("mode 只能为 adopt 或 override")
    opinion = read_opinion(fd, out_dir)
    if not opinion:
        raise BridgeError("该单据尚无 AuditCore 预审意见")
    if expected_trace_id and opinion.get("audit_trail", {}).get("trace_id") != expected_trace_id:
        raise BridgeError("预审意见已更新，请刷新后再确认")
    current = opinion["recommendation"]
    final_rec = final_recommendation or current if mode == "adopt" else (final_recommendation or "")
    if final_rec not in REC_TAG:
        raise BridgeError("final_recommendation 必须为 pass/supplement/return")
    clean_reason = redact.sanitize_for_llm(str(reason or "").strip())[0][:500]
    effective_mode = "override" if final_rec != current else mode
    if effective_mode == "override" and not clean_reason:
        raise BridgeError("改判必须填写理由")
    reviewer_name, reviewer_source = resolve_actor_name(reviewer)
    request_id = str(uuid.uuid4())
    previous_hash = None
    if isinstance(opinion.get("approval"), dict):
        previous_hash = hashlib.sha256(stable_json(opinion["approval"]).encode("utf-8")).hexdigest()
    approval = {
        "request_id": request_id,
        "operator": reviewer_name,
        "confirmed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "action": effective_mode,
        "original_recommendation": current,
        "final_recommendation": final_rec,
        "reason": clean_reason,
        "actor_source": reviewer_source,
        "previous_approval_hash": previous_hash,
    }
    opinion["status"] = "confirmed"
    opinion["approval"] = approval
    validate_opinion(opinion)
    path = opinion_path({"fdId": fd, "docNumber": opinion.get("doc_number")}, out_dir)
    path.write_text(json.dumps(opinion, ensure_ascii=False, indent=1), encoding="utf-8")
    confirm_dir = out_dir.parent / "trail" / re.sub(r'[\\/:*?"<>|]', "_", opinion.get("doc_number") or fd) / "confirmations"
    confirm_dir.mkdir(parents=True, exist_ok=True)
    (confirm_dir / f"{request_id}.json").write_text(
        json.dumps({"confirmation_version": "1.0", "request_id": request_id,
                    "opinion": opinion},
                   ensure_ascii=False, indent=1), encoding="utf-8")
    return opinion


def load_history(ctx: BridgeContext) -> dict:
    registry_path = ctx.root / "invoice_registry.json"
    if registry_path.exists():
        try:
            return {"invoice_registry": json.loads(registry_path.read_text(encoding="utf-8")).get("invoices", {})}
        except (OSError, json.JSONDecodeError):
            return {}
    return {}


def build_llm_cfg(enable_llm: bool, endpoint: str, model: str, api_key_env: str,
                  provider: str = "openai-compatible", temperature: float = 0.0,
                  timeout: float = 90.0, max_out: int = 2000) -> dict | None:
    """把 CLI 参数组装成 question_router 的 llm 配置；未启用时返回 None。"""
    if not enable_llm:
        return None
    from openclaim.engine import llm_transport
    llm_cfg = {
        "enabled": True, "endpoint": endpoint, "model": model, "provider": provider,
        "temperature": temperature, "timeout_seconds": timeout,
        "api_key_env": api_key_env, "max_output_tokens": max_out,
    }
    if not llm_transport.is_loopback_endpoint(endpoint):
        # 非回环端点：显式放行 + DPIA 编号（与生产预审 resolve 行为一致）
        llm_cfg["external"] = {"allow_external_send": True,
                               "dpia_approved_ref": "LOCAL-DESKTOP-USER-CONFIRMED"}
    return llm_cfg


def confirm_from_stdin(ctx: BridgeContext, out_dir: Path) -> dict:
    payload = json.loads(sys.stdin.read() or "{}")
    fd = str(payload.get("fdId") or "").strip()
    if not fd:
        raise BridgeError("缺少 fdId")
    opinion = confirm_opinion(
        fd, ctx, out_dir, mode=str(payload.get("mode") or "adopt"),
        final_recommendation=payload.get("finalRecommendation") or payload.get("final_recommendation"),
        reason=str(payload.get("reason") or ""), reviewer=payload.get("reviewer") or None,
        expected_trace_id=payload.get("expectedTraceId") or None)
    return {"ok": True, "opinion": opinion}


def resolve_fd(ctx: BridgeContext, out_dir: Path, fd: str, llm_cfg: dict | None,
               history: dict, bridge_paths: list[str] | None = None) -> dict:
    report = ctx.read_report(fd)
    model_meta = None
    agent_findings: list[dict] = []
    verifier_results: list[dict] = []
    tokens = {"prompt": 0, "completion": 0}
    for candidate in (bridge_paths or []):
        path = Path(candidate)
        if path.name != f"agent_{fd}.json" or not path.exists():
            continue
        agent = json.loads(path.read_text(encoding="utf-8"))
        raw = {"analyze": agent.get("analyze") or "", "advisory_notes": agent.get("advisory_notes") or []}
        allowed_rules = {f"R{index}" for index in range(1, 11)}
        allowed_policy = {rule["id"] for rule in ctx.policy_set.get("rules") or []}
        ok, verifier_results = verifiers.check_text_agent_output(
            raw, TEXT_AGENT_SCHEMA, allowed_rules, allowed_policy)
        if not ok:
            raise BridgeError("bridge agent output failed verifier")
        agent_findings = agent_text_findings(raw)
        model = agent.get("model") or {}
        model_meta = {"id": model.get("id") or "", "provider": model.get("provider") or "b-harness",
                      "prompt_hash": model.get("prompt_hash"), "temperature": model.get("temperature"),
                      "unavailable": False}
        usage = agent.get("usage") or {}
        tokens = {"prompt": int(usage.get("inputTokens") or 0),
                  "completion": int(usage.get("outputTokens") or 0)}
        break
    opinion = build_opinion(report, ctx, history=history, model_meta=model_meta,
                            agent_findings=agent_findings, verifier_results=verifier_results,
                            tokens=tokens, llm_cfg=llm_cfg)
    saved = save_opinion(report, opinion, out_dir)
    _write_trail_snapshot(report, opinion, out_dir)
    return {"ok": True, "saved_path": str(saved), "opinion": opinion}


def main() -> int:
    parser = argparse.ArgumentParser(description="AuditCore bridge for b-harness/OA local data")
    parser.add_argument("cmd", nargs="?", choices=["confirm", "resolve"],
                        help="子命令：confirm（stdin JSON 确认）/ resolve（重算单笔预审）")
    parser.add_argument("--root", required=True, help="company data root containing audit_results")
    parser.add_argument("--profile", help="profile.yaml path; defaults to <root>/.oa/profile.yaml")
    parser.add_argument("--out", help="AuditCore opinion output dir; defaults to <root>/audit_results/auditcore_prereview")
    parser.add_argument("--fd", action="append", help="fdId; repeatable")
    parser.add_argument("--sample", help="JSON file containing {'fds': [...]}")
    parser.add_argument("--bridge", action="append", help="agent_<fd>.json to merge as advisory text")
    parser.add_argument("--enable-llm", action="store_true", help="enable injected model transport")
    parser.add_argument("--endpoint", default="http://127.0.0.1:11434/v1")
    parser.add_argument("--model", default="qwen2.5:7b")
    parser.add_argument("--api-key-env", default="AUDITCORE_MODEL_API_KEY")
    parser.add_argument("--provider", default="openai-compatible")
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--timeout", type=float, default=90.0)
    parser.add_argument("--max-out", type=int, default=2000)
    args = parser.parse_args()
    subcommand = args.cmd

    root = Path(args.root).expanduser().resolve()
    profile_path = Path(args.profile).expanduser().resolve() if args.profile else root / ".oa" / "profile.yaml"
    if not profile_path.exists():
        raise BridgeError(f"profile not found: {profile_path}")
    ctx = BridgeContext(root, profile_path)
    out_dir = Path(args.out).expanduser().resolve() if args.out else ctx.results_dir / "auditcore_prereview"
    llm_cfg = build_llm_cfg(args.enable_llm, args.endpoint, args.model, args.api_key_env,
                            provider=args.provider, temperature=args.temperature,
                            timeout=args.timeout, max_out=args.max_out)
    history = load_history(ctx)

    if subcommand == "confirm":
        try:
            result = confirm_from_stdin(ctx, out_dir)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
            return 1

    if subcommand == "resolve":
        if not args.fd or len(args.fd) != 1:
            parser.error("resolve 需要恰好一个 --fd")
        try:
            result = resolve_fd(ctx, out_dir, args.fd[0], llm_cfg, history, args.bridge)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
            return 1

    fds: list[str] = []
    if args.fd:
        fds.extend(args.fd)
    if args.sample:
        sample = json.loads(Path(args.sample).read_text(encoding="utf-8"))
        fds.extend(sample.get("fds") or [])
    if not fds:
        parser.error("provide --fd or --sample")

    results = []
    for fd in fds:
        try:
            result = resolve_fd(ctx, out_dir, fd, llm_cfg, history, args.bridge)
            opinion = result["opinion"]
            results.append({"fdId": fd, "ok": True, "recommendation": opinion["recommendation"],
                            "risk_level": opinion["risk_level"], "degraded": opinion["degraded"],
                            "hard_degraded": opinion["hard_degraded"],
                            "pending_questions": len(opinion["pending_questions"]),
                            "saved": result["saved_path"]})
        except Exception as exc:
            results.append({"fdId": fd, "ok": False, "error": f"{type(exc).__name__}: {exc}"})
    print(json.dumps({"ok": all(item["ok"] for item in results), "out_dir": str(out_dir),
                      "results": results}, ensure_ascii=False))
    return 0 if all(item["ok"] for item in results) else 2


if __name__ == "__main__":
    raise SystemExit(main())
