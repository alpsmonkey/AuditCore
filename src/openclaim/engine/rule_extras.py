# -*- coding: utf-8 -*-
"""扩展受控 checker（供 policy_engine 注册）：condition（DSL）与 risk_signal（B12 信号映射）。"""
from __future__ import annotations

from . import rules_dsl


def build_rule_env(facts: dict, report: dict) -> dict:
    """构造 DSL 可访问的扁平事实环境（键名采用模板友好 snake_case，并保留常用 camelCase 别名）。"""
    sig = facts.get("signals") or {}
    apply_sum = facts.get("applySum")
    inv_sum = facts.get("invoiceSum")
    invd_sum = facts.get("invoicedSum")
    diff = round(inv_sum - invd_sum, 4) if (inv_sum is not None and invd_sum is not None) else None
    rows = report.get("detailRows") or []
    invs = [i for i in (report.get("invoices") or []) if i.get("kind") != "doc"]
    env = {
        "apply_sum": apply_sum, "applySum": apply_sum,
        "invoice_sum": inv_sum, "invoiceSum": inv_sum,
        "invoiced_sum": invd_sum, "invoicedSum": invd_sum,
        "no_invoice_sum": facts.get("noInvoiceSum") or report.get("noInvoiceSum"),
        "diff_sum": diff, "abs_diff_sum": abs(diff) if diff is not None else None,
        "diff": diff,
        "amount": report.get("amount"),
        "headcount": facts.get("effective_headcount"),
        "reception_grade": facts.get("receptionGrade"), "receptionGrade": facts.get("receptionGrade"),
        "purpose_enum": facts.get("purposeEnum"),
        "submit_date": facts.get("submitDate"), "max_happen_date": facts.get("maxHappenDate"),
        "reimburse_late_days": facts.get("reimburseLateDays"), "reimburseLateDays": facts.get("reimburseLateDays"),
        "invoice_count": len([i for i in invs if i.get("total")]),
        "attachment_count": len(report.get("attachments") or []),
        "row_count": len(rows),
        "route_text": " ".join(str(r.get("route") or "") for r in rows),
        "reason_text": str(report.get("reason") or "")[:500],
        "item_text": " ".join(" ".join(map(str, i.get("items") or [])) if isinstance(i.get("items"), list) else "" for i in invs),
        # 风控信号扁平键
        "same_content_duplicate_file": sig.get("same_content_duplicate_file"),
        "has_sequential_invoices": sig.get("has_sequential_invoices"),
        "split_window_max_sum": sig.get("split_window_max_sum"),
        "split_candidate": sig.get("split_candidate"),
        "split_window_over_approval": sig.get("split_window_over_approval"),
        "approval_threshold_confirmed": sig.get("approval_threshold_confirmed"),
        "xml_remark_issue_count": sig.get("xml_remark_issue_count"),
        "weekend_invoice_count": sig.get("weekend_invoice_count"),
        # 预留布尔（仅在真实接口/字段接入后非空；缺省 False 但 override 校验仍要求字段明确为 True）
        "special_approval_valid": report.get("special_approval_valid") if "special_approval_valid" in report else None,
        "facts": facts, "signals": sig,
    }
    return env


def _resolve_dsl_params(expr: str, report: dict, ctx: dict, env: dict) -> str | None:
    """把表达式中引用到的参数 ID 解析后注入 env（顶层名与 params.<id> 双入口），缺失返回错误文本。"""
    from . import policy_engine as pe
    try:
        names = rules_dsl.referenced_names(expr)
    except rules_dsl.DSLError as e:
        return str(e)
    by_id = (ctx["params_table"] or {}).get("_by_id") or {}
    p_map = env.setdefault("params", {})
    biz_date = facts_biz_date(report, ctx)
    for n in sorted(names):
        if n in by_id or (n.isupper() and "_" in n):
            val, err = pe._resolve_param(ctx["params_table"], n, biz_date, ctx)
            if err:
                return err
            env[n] = val
            p_map[n] = val
    return None


def facts_biz_date(report: dict, ctx: dict) -> str | None:
    hd = ctx["facts"].get("maxHappenDate")
    return hd or (ctx["facts"].get("submitDate") or None)


def check_condition(rule, claim, report, history, ctx):
    """通用 DSL 条件规则：params.when 为命中（异常）条件；params.override 为受限豁免表达式。"""
    params = rule.get("params") or {}
    expr = params.get("when") or rule.get("when")
    if not isinstance(expr, str) or not expr.strip():
        ctx["degraded_ids"].add(rule["id"])
        ctx["hard_degraded_ids"].add(rule["id"])
        return [ctx_mk(rule, "unknown", rule.get("severity", "warning"),
                       "condition 规则缺少 params.when 表达式", f'{rule["item"]}：规则条件表达式未配置，转人工核实')], []
    ctx["applied_ids"].add(rule["id"])
    facts = ctx["facts"]
    env = build_rule_env(facts, report)
    perr = _resolve_dsl_params(expr, report, ctx, env)
    if perr:
        ctx["param_errors"].append(perr)
        ctx["degraded_ids"].add(rule["id"])
        ctx["hard_degraded_ids"].add(rule["id"])
        return [ctx_mk(rule, "unknown", rule.get("severity", "warning"), perr,
                       f'{rule["item"]}：引用参数无法解析（{perr[:80]}），已降级转人工')], []

    # requires 字段门：任一依赖字段为空 → degraded/manual（不猜 0 硬算）
    req = rule.get("requires") or params.get("requires") or []
    missing_req = [k for k in req if env.get(k) is None]
    if missing_req:
        msg = f'{rule["item"]}：依赖字段缺失（{"、".join(missing_req)}），未完成规则判定，请人工核实'
        ctx["degraded_ids"].add(rule["id"])
        ctx["hard_degraded_ids"].add(rule["id"])
        return [ctx_mk(rule, "unknown", rule.get("severity", "warning"),
                       f"requires 缺失：{missing_req}", msg, derived_keys=missing_req)], []

    try:
        hit = rules_dsl.evaluate_condition(expr, env)
    except rules_dsl.DSLError as e:
        ctx["degraded_ids"].add(rule["id"])
        ctx["hard_degraded_ids"].add(rule["id"])
        return [ctx_mk(rule, "unknown", rule.get("severity", "warning"), f"DSL 求值异常：{e}",
                       f'{rule["item"]}：规则条件数据不足无法确定计算（{str(e)[:60]}），请人工核实')], []

    if not hit:
        return [], []

    # override（受限布尔豁免）：必须明确求值为 True 才豁免；字段缺失/异常一律不豁免
    ov = params.get("override") or rule.get("override")
    if ov:
        try:
            ov_err = _resolve_dsl_params(str(ov), report, ctx, env)
            if ov_err is None and rules_dsl.evaluate_condition(str(ov), env) is True:
                return [], []
        except rules_dsl.DSLError:
            pass

    sev = rule.get("severity", "warning")
    default_res = "fail" if sev == "blocking" else ("pass" if sev in ("info", "note") else "warn")
    res = params.get("match_result") or default_res
    if sev in ("info", "note"):
        res = "warn"     # 让提示卡可见但不升主建议（decide_recommendation 只看 severity）
    tpl = params.get("message_template") or rule.get("message_template")
    msg = rules_dsl.render_template(tpl, env) if tpl else f'{rule["item"]}（命中条件：{expr}）'
    return [ctx_mk(rule, res, sev, f"条件命中：{expr}", msg)], []


def ctx_mk(rule: dict, result: str, severity: str, evidence: str, msg: str,
           derived_keys: list | None = None) -> dict:
    return {
        "source": "policy", "rule_ref": None, "policy_ref": rule["id"],
        "item": rule["item"], "result": result, "severity": severity,
        "evidence": str(evidence)[:300], "msg": str(msg)[:500],
        "confidence": "high" if result != "unknown" else "low", "superseded_by": None,
        "derived_keys": list(derived_keys or []),
        "question_id": rule.get("question_id") or None,
    }


def check_risk_signal(rule, claim, report, history, ctx):
    """把 signals.py 预计算布尔/计数映射为提示级 findings（severity 默认 info，不改主建议）。"""
    params = rule.get("params") or {}
    sig_kind = params.get("signal")
    facts = ctx["facts"]
    sig = facts.get("signals") or {}
    invs = [i for i in (report.get("invoices") or []) if i.get("kind") != "doc" and i.get("total")]

    # 适用性预筛：不适用不进入 applied
    if sig_kind in ("sequential_invoices",) and len(invs) < 2:
        return [], []
    if sig_kind == "split_window" and len(invs) < 2:
        return [], []
    if sig_kind == "xml_remark_missing" and not any(i.get("kind") == "xml" for i in invs):
        return [], []
    if sig_kind == "weekend_invoice" and not invs:
        return [], []

    ctx["applied_ids"].add(rule["id"])
    sev = rule.get("severity", "info")
    if sig_kind == "file_hash_dup":
        if sig.get("same_content_duplicate_file"):
            return [ctx_mk(rule, "warn", sev, "同一 SHA256 文件哈希对应多个附件文件名",
                           f'{rule["item"]}：检测到内容完全相同（同 file_hash）的文件以不同文件名重复上传 {sig["same_content_duplicate_file_count"]} 组，请人工核实是否重复提交',
                           derived_keys=["same_content_duplicate_file"])], []
        return [], []

    if sig_kind == "sequential_invoices":
        if sig.get("has_sequential_invoices"):
            groups = sig.get("sequential_invoice_groups") or []
            desc = "；".join(f'{g["seller"] or "同一销售方"} {g["count"]} 张连号（{g["range_masked"]}）' for g in groups[:3])
            return [ctx_mk(rule, "warn", sev, f"同销售方连号发票 {len(groups)} 组", f'{rule["item"]}：{desc}（提示级信号，定额/批量开票亦可能连号，请结合业务核实）',
                           derived_keys=["has_sequential_invoices"])], []
        return [], []

    if sig_kind == "split_window":
        # 未配置审批阈值时只预计算事实，不报降级也不报嫌疑（参数确认后自然生效）
        if sig.get("approval_threshold_confirmed") and sig.get("split_candidate"):
            ctx.setdefault("pending_candidates", []).append({
                "qid": rule.get("question_id") or f"Q-SPLIT-{len(ctx.get('pending_candidates', [])) + 1:02d}",
                "kind": "judgment", "impact": "advisory",
                "question": f'同一销售方在 {sig.get("split_window_days")} 天窗口内多张开票累计 {sig.get("split_window_max_sum"):.2f} 元达到审批阈值 {sig.get("approval_threshold_value"):.0f} 元且单笔均低于阈值，业务上是否为同一笔整体支出拆分结算？',
                "policy_refs": [rule["id"]],
                "basis_clause_ids": [],
                "context_facts": {k: sig.get(k) for k in ("split_window_max_sum", "split_window_days", "approval_threshold_value", "split_windows")},
                "reason_hint": str(report.get("reason") or "")[:200],
            })
            ws = (sig.get("split_windows") or [{}])[0]
            return [ctx_mk(rule, "warn", sev,
                           f"窗口累计 {sig.get('split_window_max_sum'):.2f} 元（{sig.get('split_window_days')} 天）",
                           f'{rule["item"]}：同销售方短窗多票单笔均低于审批阈值 {sig.get("approval_threshold_value"):.0f} 元但窗口累计达 {sig.get("split_window_max_sum"):.2f} 元，请核实是否存在拆单规避审批（窗口起始 {ws.get("start_date", "")}）',
                           derived_keys=["split_window_max_sum", "split_candidate"])], []
        return [], []

    if sig_kind == "xml_remark_missing":
        cnt = sig.get("xml_remark_issue_count") or 0
        if cnt > 0:
            issues = sig.get("xml_remark_issues") or []
            tips = "；".join(f'{x["file"]}：{x["tip"]}' for x in issues[:2])
            return [ctx_mk(rule, "warn", sev, f"XML 备注栏要素提示 {cnt} 项", f'{rule["item"]}：{tips}',
                           derived_keys=["xml_remark_issue_count"])], []
        return [], []

    if sig_kind == "weekend_invoice":
        cnt = sig.get("weekend_invoice_count") or 0
        if cnt > 0:
            return [ctx_mk(rule, "warn", sev, f"周末开票 {cnt} 张",
                           f'{rule["item"]}：本单有 {cnt} 张发票开票日期为周六/周日（{ "、".join((sig.get("weekend_invoice_dates") or [])[:3]) }），仅作时点提示，节假日调休以人工日历为准',
                           derived_keys=["weekend_invoice_count"])], []
        return [], []

    return [], []


