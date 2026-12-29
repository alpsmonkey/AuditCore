# -*- coding: utf-8 -*-
"""统一规则注册表与元数据 schema 校验（B13）。

- R1–R10：如实登记为 execution_mode='procedural_audit_one'（执行主体仍在 audit.audit_one，不伪装已表驱动）；
- 政策层 YAML 规则与 Excel 导入规则：统一元数据（id/version/status/level/priority/effective_from/effective_to/
  when/requires/require_confidence/on_missing_field/action/override/basis/message_template）；
- `condition` checker 的 `params.when` 与 `override` 全部走 rules_dsl 白名单 AST 校验（严禁 eval）。
"""
from __future__ import annotations

import re
from pathlib import Path

from . import clause_retriever
from . import policy_engine
from . import rule_extras
from . import rules_dsl

HERE = Path(__file__).resolve().parent

BUILTIN_RULE_CATALOG = [
    {"id": f"R{i}", "item": name, "check": "procedural", "severity": sev, "level": lv, "domain": dom,
     "requires": req, "basis": basis, "execution_mode": "procedural_audit_one", "enabled": True,
     "status": "approved", "version": "1"}
    for i, name, sev, lv, dom, req, basis in [
        (1, "有票行金额与发票合计勾稽", "blocking", "hard", "金额勾稽", ["invoiced_sum", "invoice_sum"], "openclaim R1"),
        (2, "无票行与未认领发票关系提示", "warning", "hard", "金额勾稽", ["invoiced_sum"], "openclaim R2"),
        (3, "发票购买方抬头与报销主体一致", "blocking", "hard", "主体一致", ["company"], "发票管理办法；报销主体一致性"),
        (4, "票面项目与费用类型语义匹配", "warning", "soft", "语义匹配", ["item_text"], "openclaim R4"),
        (5, "开票日期与业务发生日期时点核对", "warning", "hard", "时点", ["max_happen_date"], "openclaim R5"),
        (6, "差旅补贴税法提示", "info", "hard", "其他", [], "税法提示"),
        (7, "餐饮专票进项提示", "note", "hard", "其他", [], "增值税进项抵扣规定"),
        (8, "明细未填发票金额提示与勾稽", "warning", "hard", "金额勾稽", ["apply_sum", "invoice_sum"], "openclaim R8"),
        (9, "有票附件未解析出金额提示", "warning", "hard", "票据形态", ["invoice_count"], "openclaim R9"),
        (10, "说明事由及列示金额核对", "warning", "soft", "金额勾稽", ["apply_sum"], "openclaim R10"),
    ]
]

ALLOWED_REQUIRES = {k for k, v in rule_extras.build_rule_env({}, {"detailRows": [], "invoices": []}).items()
                    if not isinstance(v, dict)} | {"amount", "headcount", "reception_grade", "purpose_enum",
                                                    "max_happen_date", "submit_date", "reimburse_late_days"}
PARAM_REF_KEYS = ("limit_param", "weekday_limit_param", "weekend_limit_param",
                  "ratio_param", "days_param", "city_param", "threshold_param")
RISK_SIGNAL_KINDS = {"file_hash_dup", "sequential_invoices", "split_window", "xml_remark_missing", "weekend_invoice"}
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _std_ids(standards_table: dict | None, standards_path: Path | None = None) -> set[str]:
    tbl = standards_table
    if tbl is None:
        tbl = policy_engine.load_standards(standards_path) if standards_path else policy_engine.load_standards()
    return set((tbl.get("_by_id") or {}).keys())


def _check_dsl_names(expr: str, param_ids: set[str]) -> str | None:
    try:
        names = rules_dsl.referenced_names(expr)
    except rules_dsl.DSLError as e:
        return str(e)
    bad = sorted(n for n in names
                 if n not in ALLOWED_REQUIRES and n not in param_ids and n not in ("params", "facts", "signals"))
    if bad:
        return f"未定义的事实字段或参数标识符：{', '.join(bad)}（数值阈值请先入 standards_params.yaml 参数表）"
    return None


def validate_rule_meta(rule: dict, standards_table: dict | None = None, clauses_path: Path | None = None, standards_path: Path | None = None) -> list[dict]:
    """返回 [{field, error}] 问题列表；空列表表示结构合法（不抛异常便于导入器按行/列汇总）。"""
    errs: list[dict] = []

    def bad(field, msg):
        errs.append({"field": field, "error": msg})

    if not isinstance(rule, dict):
        return [{"field": "*", "error": "规则不是对象"}]
    for k in ("id", "item", "check", "severity"):
        if not str(rule.get(k) or "").strip():
            bad(k, "必填项为空")
    rid = rule.get("id")
    chk = rule.get("check")
    if chk not in policy_engine.ALLOWED_CHECKS:
        bad("checker", f"未受控的 checker：{chk}（可选：{', '.join(sorted(policy_engine.ALLOWED_CHECKS))}）")
    if rule.get("severity") not in ("blocking", "warning", "info", "note"):
        bad("级别", f"非法级别 {rule.get('severity')}")
    st = rule.get("status", "draft")
    if st not in ("draft", "approved", "retired"):
        bad("状态", f"非法状态 {st}")
    if rule.get("level") is not None and rule.get("level") not in ("hard", "soft"):
        bad("level", "level 只能是 hard 或 soft")
    if rule.get("on_missing_field") is not None and rule.get("on_missing_field") not in ("degraded", "manual"):
        bad("on_missing_field", "只能是 degraded 或 manual")
    if rule.get("require_confidence") is not None:
        try:
            cf = float(rule["require_confidence"])
            if not (0 <= cf <= 1):
                raise ValueError()
        except (TypeError, ValueError):
            bad("require_confidence", "须为 0–1 数值")
    for dk in ("effective_from", "effective_to"):
        v = rule.get(dk)
        if v not in (None, "") and not _DATE_RE.match(str(v)[:10]):
            bad(dk, f"{dk} 日期格式须为 YYYY-MM-DD，实际 {v}")
    ef, et = str(rule.get("effective_from") or "")[:10], str(rule.get("effective_to") or "")[:10]
    if ef and et and et <= ef:
        bad("失效日期", f"失效日期 {et} 必须晚于生效日期 {ef}")

    req = rule.get("requires") or []
    if not isinstance(req, list):
        bad("依赖字段", "requires 必须为列表")
    else:
        unknown_req = [x for x in req if x not in ALLOWED_REQUIRES]
        if unknown_req and chk == "condition":
            bad("依赖字段", f"不支持的依赖字段名：{', '.join(unknown_req)}")

    params = rule.get("params")
    if not isinstance(params, dict):
        bad("params", "params 必须为字典")
        params = {}
    pids = _std_ids(standards_table, standards_path)
    for pk in PARAM_REF_KEYS:
        ref = params.get(pk)
        if ref and ref not in pids:
            bad("参数引用", f"{pk} 引用了不存在的参数 {ref}")

    if chk == "condition":
        expr = params.get("when")
        if not isinstance(expr, str) or not expr.strip():
            bad("触发条件", "condition 规则的触发条件（受限条件表达式）不能为空")
        else:
            m = _check_dsl_names(expr, pids)
            if m:
                bad("触发条件", m)
        if params.get("override"):
            m2 = _check_dsl_names(str(params["override"]), pids)
            if m2:
                bad("豁免条件", f"豁免表达式非法：{m2}")
    if chk == "risk_signal" and params.get("signal") not in RISK_SIGNAL_KINDS:
        bad("checker", f"risk_signal 不支持 signal={params.get('signal')}（可选：{', '.join(sorted(RISK_SIGNAL_KINDS))}）")

    for cid in rule.get("clause_ids") or []:
        if not clause_retriever.get_clause(cid, clauses_path):
            bad("依据", f"引用的条款 ID 不存在：{cid}")
    return errs


def list_registered_rules(policy_dir: Path | None = None) -> list[dict]:
    out = [dict(r) for r in BUILTIN_RULE_CATALOG]
    pdir = Path(policy_dir or policy_engine.POLICY_DIR)
    for y in sorted(pdir.glob("*.yaml")):
        if y.name.startswith(("POL-", "imported_rules")):
            try:
                ps = policy_engine.load_policy_set(y)
            except Exception:  # noqa: BLE001
                continue
            for r in ps.get("rules") or []:
                out.append({**r, "execution_mode": "policy_checker", "origin_file": y.name})
    return out








