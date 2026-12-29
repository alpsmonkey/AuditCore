# -*- coding: utf-8 -*-
"""政策引擎：加载受控政策集与标准参数表，执行确定性 checker（L2 事实 + L3 判断分离）。

设计约束（v2.3 整改版，借鉴方案 v2 §4.2–4.4）：
  - 数值阈值优先引用 standards_params.yaml 的 param_id（limit_param 等），按行业务发生日解析；
    同一 param_id 在适用日期命中 0 条或多条（重叠/缺失版本）→ 参数配置错误，置 degraded 转人工。
  - 只允许词表内 checker；政策集 status != approved 时不裁决；enabled=false 跳过。
  - 依赖字段缺失/低置信或关键日期缺失 → 规则置 degraded（输出 result=unknown 的待核实提示），
    **不硬判也不静默放行**，并由 evaluate_detailed 汇总 degraded_rules。
  - `applied`（rules_applied）记录所有对本单适用且实际参与求值的规则 ID（不再只记告警命中的规则）。
  - 抬头一致性直接基于结构化 `company` 与发票 `buyer` 计算（不扫 msg 文本、不漏判多张票）；
    无结构化票面数据时回退 R3 issue，且 warning 正确映射为 warn/warning。
  - 限额分档：
      · per ∈ {person_per_meal, person} 必须除以人数；人数缺失不拿整行金额硬比，置 unknown/degraded；
      · 带 grade 的 B/C/D 档规则：级别明确时只判对应档；级别未注明时不并发判多档，按 grade_group
        合并输出一条「分级未明」待核实 finding（防三条告警刷屏与误判）；
      · 城市分档按行 route 匹配参数表一类城市名单；非一档城市不再由一档规则产出 unknown 噪音。
  - 报销时限（date_window）：以单据提交日（docCreateTime/submitDate）减明细最晚 happenDate，
    不再用 date.today() 导致历史回放漂移；提交日或发生日缺失时置 unknown/degraded。
  - 制度 effective_from：规则行 happenDate 早于本规则实施日时，不套用本制度标准硬判，
    按规则合并产出一条「早于实施日」unknown 提示并记 degraded。

公开接口：
  load_policy_set(path=None) -> dict
  load_standards(path=None) -> dict
  evaluate(claim, report, policy_set, history=None) -> (findings, missing, applied)
  evaluate_detailed(claim, report, policy_set, history=None, params_table=None) -> dict
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, date
from pathlib import Path

import yaml

from . import facts as _facts
from . import signals as _signals
from . import rules_dsl as _dsl
from . import rule_extras as _extras

HERE = Path(__file__).resolve().parent
POLICY_DIR = Path(os.environ.get("OPENCLAIM_POLICY_DIR") or (HERE / "policies"))
STANDARDS_PATH = Path(os.environ.get("OPENCLAIM_STANDARDS_PATH") or (POLICY_DIR / "standards_params.yaml"))

ALLOWED_CHECKS = {
    "limit", "buyer_matches_company", "duplicate_invoice_no",
    "required_attachments", "date_window", "category_allowlist",
    "risk_signal", "condition",
}

DEFAULT_TOLERANCE = 0.01  # 仅在参数表缺失 AMOUNT_TOLERANCE 时的兼容兜底；正常走参数表
TOLERANCE = DEFAULT_TOLERANCE  # 向后兼容旧引用（prereview 等）；求值实际使用参数表 AMOUNT_TOLERANCE
PER_CAP_TYPES = {"person_per_meal", "person"}

_policy_cache: dict = {}
_standards_cache: dict = {}


class PolicyError(Exception):
    """政策集/参数表加载或结构错误。"""


# ---------------- 参数表加载与按日期解析 ----------------

def load_standards(path: Path | None = None) -> dict:
    path = Path(path or STANDARDS_PATH)
    try:
        mt = path.stat().st_mtime
    except OSError as e:
        raise PolicyError(f"标准参数表不可读：{path}（{e}）") from e
    key = str(path)
    ent = _standards_cache.get(key)
    if ent and ent[0] == mt:
        return ent[1]
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    params = data.get("params")
    if not isinstance(params, list):
        raise PolicyError("标准参数表结构无效：缺少 params 列表")
    by_id = {}
    for p in params:
        pid = p.get("param_id")
        if not pid or "value" not in p:
            raise PolicyError(f"参数缺少 param_id 或 value：{p}")
        by_id.setdefault(pid, []).append(p)
    data["_by_id"] = by_id
    _standards_cache[key] = (mt, data)
    return data


def _resolve_param(table: dict, param_id: str, biz_date: str | None, ctx: dict):
    """按业务日期解析唯一参数；返回 (value, err_msg)。成功时写入 ctx['params_used']（含值快照）。"""
    if not param_id:
        return None, "参数引用为空"
    cands_all = (table or {}).get("_by_id", {}).get(param_id)
    if not cands_all:
        return None, f"标准参数表未定义参数 {param_id}"
    d = str(biz_date)[:10] if biz_date else None
    cands = []
    for e in cands_all:
        if e.get("status") == "retired":
            continue
        ef, et = str(e.get("effective_from") or "")[:10], str(e.get("effective_to") or "")[:10]
        if d:
            if ef and d < ef:
                continue
            if et and d >= et:
                continue
        elif et:
            # 无业务日期时只能匹配无失效日的当前有效参数；若有多版本仍会因数量 >1 判错
            continue
        cands.append(e)
    if len(cands) != 1:
        return None, f"参数 {param_id} 在业务日期 {d or '未知'} 下适用版本数为 {len(cands)}（应为 1，存在缺失或重叠）"
    e = cands[0]
    val = e.get("value")
    ver = str(e.get("version") or (table.get("version") or ""))
    key = (param_id, ver, json.dumps(val, ensure_ascii=False, sort_keys=True))
    if key not in ctx["_param_keys"]:
        ctx["_param_keys"].add(key)
        ctx["params_used"].append({
            "param_id": param_id, "version": ver, "value": val,
            "effective_from": e.get("effective_from"),
        })
    return val, None


def _tolerance(ctx: dict, biz_date: str | None = None) -> float:
    v, err = _resolve_param(ctx["params_table"], "AMOUNT_TOLERANCE", biz_date, ctx)
    return float(v) if (err is None and isinstance(v, (int, float))) else DEFAULT_TOLERANCE


# ---------------- 匹配与格式化工具 ----------------

def _row_items_text(report: dict) -> str:
    parts = []
    for inv in report.get("invoices") or []:
        for it in inv.get("items") or []:
            parts.append(" ".join(str(x) for x in it) if isinstance(it, list) else str(it))
    return " ".join(parts)


def _match(meta: dict, params: dict, report: dict) -> bool:
    m = params.get("match") or params.get("when") or {}
    ft = meta.get("feeType") or ""
    if m.get("feeType_contains") and m["feeType_contains"] not in ft:
        return False
    if m.get("invoice_item_contains") and not re.search(m["invoice_item_contains"], _row_items_text(report)):
        return False
    if m.get("apply_only") and meta.get("invoice"):
        return False
    if m.get("route_contains") and m["route_contains"] not in (meta.get("route") or ""):
        return False
    return True


def _mk(rule: dict, result: str, severity: str, evidence: str, msg: str,
        rule_ref=None, confidence: str = "high", derived_keys=None) -> dict:
    return {
        "source": "policy", "rule_ref": rule_ref, "policy_ref": rule["id"],
        "item": rule["item"], "result": result, "severity": severity,
        "evidence": str(evidence)[:300], "msg": msg,
        "confidence": confidence, "superseded_by": None,
        "question_id": rule.get("question_id") or None,
        "derived_keys": list(derived_keys or []),
    }


def mark_deg(ctx: dict, rid: str, hard: bool = True) -> None:
    ctx["degraded_ids"].add(rid)
    if hard:
        ctx["hard_degraded_ids"].add(rid)


def _row_amt(row: dict) -> tuple[float | None, float | None]:
    out = []
    for v in (row.get("apply"), row.get("invoice")):
        try:
            out.append(float(str(v).replace(",", "")) if v is not None and str(v).strip() != "" else None)
        except (TypeError, ValueError):
            out.append(None)
    return out[0], out[1]


def _is_before_impl(row_hd: str | None, rule: dict) -> bool:
    ef = str(rule.get("effective_from") or "")[:10]
    if not ef or not row_hd:
        return False
    return str(row_hd)[:10] < ef


def _pre_impl_finding(rule: dict, n_rows: int, ctx: dict) -> None:
    ef = str(rule.get("effective_from"))[:10]
    ctx["extra_findings"].append(_mk(
        rule, "unknown", rule.get("severity", "warning"),
        f"{n_rows} 行明细业务发生日早于本规则制度实施日 {ef}",
        f'{rule["item"]}：有 {n_rows} 行业务发生日早于制度实施日 {ef}，无本制度标准可依，请人工确认适用制度口径',
        confidence="low"))
    mark_deg(ctx, rule["id"], True)


def _has_headcount_per_cap(rule: dict) -> bool:
    return (rule.get("params") or {}).get("per") in PER_CAP_TYPES


def _hc_known(facts: dict, rule: dict | None = None) -> bool:
    prov = facts.get("headcount_provenance") or {}
    min_conf = float((rule or {}).get("require_confidence") or 0.85)
    return bool(facts.get("effective_headcount") and facts["effective_headcount"] > 0
                and prov.get("confidence", 0) >= min_conf)


def _grade_known(facts: dict, rule: dict | None = None) -> bool:
    min_conf = float((rule or {}).get("require_confidence") or 0.85)
    return bool(facts.get("receptionGrade")
                and (facts.get("receptionGrade_provenance") or {}).get("confidence", 0) >= min_conf)


# ---------------- 受控 checkers（返回 (findings, missing)，适用时写 ctx['applied_ids']） ----------------

def check_limit(rule, claim, report, history, ctx):
    params = rule.get("params") or {}
    basis = params.get("apply_basis") or "apply"
    per = params.get("per") or ""
    matched_rows = [r for r in (report.get("detailRows") or []) if _match(r, params, report)]
    if not matched_rows:
        return [], []

    grade_this = params.get("grade")
    grade_group = params.get("grade_group")
    grade_ok = _grade_known(ctx["facts"], rule)
    grade_actual = ctx["facts"].get("receptionGrade") if grade_ok else None

    if grade_this and grade_group and grade_ok and grade_actual != grade_this:
        return [], []   # 明确属于其它接待级别 → 本规则不适用

    # 城市档适用性预筛选（在标记 applied 之前）：非本档城市不进入本规则适用集
    city_mode = params.get("city_tier")
    city_t1_cache: dict = {}

    def _is_tier1_row(r: dict) -> bool:
        hd_r = r.get("happenDate")
        if hd_r not in city_t1_cache:
            v, perr = _resolve_param(ctx["params_table"], params.get("city_param") or "TRAVEL_CITY_TIER1_CITIES", hd_r, ctx)
            if perr:
                ctx["param_errors"].append(perr)
                v = []
            city_t1_cache[hd_r] = v if isinstance(v, list) else []
        t1 = city_t1_cache[hd_r]
        route = str(r.get("route") or "")
        return any(c and c in route for c in t1)

    if city_mode is not None:
        if city_mode == 1:
            matched_rows = [r for r in matched_rows if _is_tier1_row(r)]
        else:
            matched_rows = [r for r in matched_rows if not _is_tier1_row(r)]
        if not matched_rows:
            return [], []

    # 对本单适用且参与求值
    ctx["applied_ids"].add(rule["id"])

    findings = []
    pre_rows = [r for r in matched_rows if _is_before_impl(r.get("happenDate"), rule)]
    if pre_rows:
        _pre_impl_finding(rule, len(pre_rows), ctx)
    live_rows = [r for r in matched_rows if not _is_before_impl(r.get("happenDate"), rule)]
    if not live_rows:
        return [], []

    # 分级未明：写入组缓冲，统一合并为一条 unknown，不并发判 B/C/D
    if grade_this and grade_group and not grade_ok:
        g = ctx["grade_groups"].setdefault(grade_group, {
            "rep_rule": rule, "rule_ids": [], "caps": [], "per_caps": [], "amounts": [], "labels": [],
            "hc_missing": not _hc_known(ctx["facts"], rule), "per": per, "basis": basis,
        })
        if rule["id"] not in g["rule_ids"]:
            g["rule_ids"].append(rule["id"])
        for r in live_rows:
            af, inf = _row_amt(r)
            amt = inf if basis == "invoice" else af
            lim, perr = (None, None)
            if params.get("limit_param"):
                lim, perr = _resolve_param(ctx["params_table"], params["limit_param"], r.get("happenDate"), ctx)
            elif params.get("limit_cny") is not None:
                lim = params.get("limit_cny")
            if perr:
                ctx["param_errors"].append(perr)
            if isinstance(lim, (int, float)):
                item_lbl = f'{params["grade"]} 档 {lim:.0f}'
                if item_lbl not in g["labels"]:
                    g["labels"].append(item_lbl)
                    g["caps"].append(float(lim))
            hc = ctx["facts"].get("effective_headcount") if _hc_known(ctx["facts"], rule) else None
            if isinstance(amt, (int, float)) and amt > 0:
                g["amounts"].append(float(amt))
                if per in PER_CAP_TYPES and hc:
                    g["per_caps"].append(round(amt / hc, 2))
        return [], []

    # 逐行确定性求值（非分级组，或级别已明确且等于本档）
    unknown_once = set()
    for r in live_rows:
        hd = r.get("happenDate") or None
        tol = _tolerance(ctx, hd)
        af, inf = _row_amt(r)
        amt = inf if basis == "invoice" else af

        def add_unknown(evidence: str, msg: str):
            findings.append(_mk(rule, "unknown", rule.get("severity", "warning"),
                                evidence, msg, confidence="low"))

        # 1) 超申请比例型
        ratio = None
        if params.get("ratio_param"):
            ratio, perr = _resolve_param(ctx["params_table"], params["ratio_param"], hd, ctx)
            if perr:
                ctx["param_errors"].append(perr)
                add_unknown(perr, f'{rule["item"]}：超申请比例参数无法解析，请检查参数表配置')
                mark_deg(ctx, rule["id"], True)
                continue
        elif params.get("limit_ratio_over_claim") is not None:
            ratio = float(params["limit_ratio_over_claim"])
        if ratio is not None:
            base_amt = af if basis == "invoice" else inf
            if amt is None or base_amt is None or base_amt <= 0:
                if "amt" not in unknown_once:
                    unknown_once.add("amt")
                    add_unknown(f"申请 {af} / 票面 {inf}（缺失或为 0）",
                                f'{rule["item"]}：申请或票面金额缺失，无法核算超申请比例标准，请人工核实')
                mark_deg(ctx, rule["id"], True)
                continue
            if amt > base_amt * float(ratio) + tol:
                pct = round((float(ratio) - 1) * 100)
                findings.append(_mk(rule, "fail", rule.get("severity", "warning"),
                    f"票面 {amt:.2f} > 申请 {base_amt:.2f} × {ratio}（{rule.get('source_clause', '')}）",
                    f'{rule["item"]}：票面金额 {amt:.2f} 超申请标准 {base_amt:.2f} 的 {pct}% 容差，超出部分不予报销'))
            continue

        # 2) 城市分档
        applicable_limit, limit_label = None, "限额"
        if params.get("city_tier") is not None:
            city_param = params.get("city_param") or "TRAVEL_CITY_TIER1_CITIES"
            tier1, perr = _resolve_param(ctx["params_table"], city_param, hd, ctx)
            if perr:
                ctx["param_errors"].append(perr)
                if "city_param" not in unknown_once:
                    unknown_once.add("city_param")
                    add_unknown(perr, f'{rule["item"]}：城市分级参数异常，无法确定适用城市档，请人工核实')
                mark_deg(ctx, rule["id"], True)
                continue
            route = str(r.get("route") or "")
            want_tier = params.get("city_tier")
            if want_tier != 1 and not route.strip():
                if "route_empty" not in unknown_once:
                    unknown_once.add("route_empty")
                    add_unknown("明细行行程地点 route 为空，无法判定城市档位",
                                f'{rule["item"]}：行程地点缺失，无法判定适用城市住宿限额，请人工核实城市档位')
                mark_deg(ctx, rule["id"], True)
                continue
            if params.get("limit_param"):
                applicable_limit, perr = _resolve_param(ctx["params_table"], params["limit_param"], hd, ctx)
                if perr:
                    ctx["param_errors"].append(perr)
                    add_unknown(perr, f'{rule["item"]}：限额参数无法唯一解析，请检查参数表版本配置')
                    mark_deg(ctx, rule["id"], True)
                    continue
            else:
                applicable_limit = params.get("limit_cny")
            limit_label = "一类城市限额" if want_tier == 1 else "非一类城市限额"

        # 3) 星期档（差旅补贴）
        elif params.get("weekday_limit_param") or params.get("weekend_limit_param") or \
                params.get("weekday_limit_cny") is not None or params.get("weekend_limit_cny") is not None:
            wd_p, we_p = params.get("weekday_limit_param"), params.get("weekend_limit_param")
            wd = _resolve_param(ctx["params_table"], wd_p, hd, ctx)[0] if wd_p else params.get("weekday_limit_cny")
            we = _resolve_param(ctx["params_table"], we_p, hd, ctx)[0] if we_p else params.get("weekend_limit_cny")
            wk = _facts.parse_date(hd)
            if wk is None:
                if "weekday_missing" not in unknown_once:
                    unknown_once.add("weekday_missing")
                    add_unknown("happenDate 缺失或无法解析，无法判定工作日/周末补贴档",
                                f'{rule["item"]}：业务发生日期缺失，无法判定适用补贴档位（工作日 {wd} / 周末 {we}），请人工核实')
                mark_deg(ctx, rule["id"], True)
                continue
            applicable_limit = we if wk.weekday() >= 5 else wd
            limit_label = "周末档限额" if wk.weekday() >= 5 else "工作日档限额"

            # 跨多天补贴一笔总额（travelDays > 1）不能按单日标准直接硬判：
            # 日均 > 最高档(周末) → fail；日均介于两档之间 → unknown 待核实逐日档位；日均 ≤ 最低档 → 合规。
            days_n = None
            try:
                raw_td = float(str(r.get("travelDays") or "").strip())
                if raw_td.is_integer() and 1 <= int(raw_td) <= 60:
                    days_n = int(raw_td)
            except (TypeError, ValueError):
                days_n = None
            if days_n is not None and days_n > 1:
                if amt is None or amt <= 0:
                    continue
                daily = round(amt / days_n, 4)
                hi_cap, lo_cap = max(float(we), float(wd)), min(float(we), float(wd))
                clause = rule.get("source_clause", "")
                if daily > hi_cap + tol:
                    findings.append(_mk(rule, "fail", rule.get("severity", "warning"),
                        f"本行 {amt:.2f} 元 ÷ travelDays {days_n} 天 = 日均 {daily:.2f} > 周末档上限 {hi_cap:.2f}（{clause}）",
                        f'{rule["item"]}：按本行金额 {amt:.2f} 元分摊 {days_n} 天，日均 {daily:.2f} 元仍超最高档 {hi_cap:.2f} 元（若含非补贴支出行请人工拆分核实）'))
                elif daily > lo_cap + tol:
                    mark_deg(ctx, rule["id"], True)
                    findings.append(_mk(rule, "unknown", rule.get("severity", "warning"),
                        f"本行 {amt:.2f} 元 ÷ {days_n} 天 = 日均 {daily:.2f} 元，介于工作日 {lo_cap:.0f} 与周末 {hi_cap:.0f} 之间",
                        f'{rule["item"]}：跨 {days_n} 天补贴日均 {daily:.2f} 元介于两档之间，未提供逐日金额拆分，请人工核实工作日/周末各日档位（不以单日均超工作日档直接判超）',
                        confidence="medium"))
                # daily <= lo_cap：即使全按工作日档也不超，合规不告警
                continue
            if days_n is None:
                lo_cap = min(float(we), float(wd))
                if isinstance(amt, (int, float)) and amt > 0 and amt <= lo_cap + tol:
                    continue   # 总额不超过最低单日档，按任意天数均不超
                mark_deg(ctx, rule["id"], True)
                findings.append(_mk(rule, "unknown", rule.get("severity", "warning"),
                    f"travelDays 缺失/异常，本行申请额 {amt}", f'{rule["item"]}：缺少出差天数 travelDays，无法按天分摊核算补贴档位，请人工核实',
                    confidence="low"))
                continue

        # 4) 固定参数/字面限额
        else:
            if params.get("limit_param"):
                applicable_limit, perr = _resolve_param(ctx["params_table"], params["limit_param"], hd, ctx)
                if perr:
                    ctx["param_errors"].append(perr)
                    add_unknown(perr, f'{rule["item"]}：限额参数无法唯一解析（业务发生日 {hd or "未知"}），请检查参数表')
                    mark_deg(ctx, rule["id"], True)
                    continue
            else:
                applicable_limit = params.get("limit_cny")
            limit_label = "限额"

        if not isinstance(applicable_limit, (int, float)):
            add_unknown(f"限额值非数值：{applicable_limit}", f'{rule["item"]}：适用限额参数非数值，请人工核实')
            mark_deg(ctx, rule["id"], True)
            continue

        if amt is None:
            if "amt_missing" not in unknown_once:
                unknown_once.add("amt_missing")
                add_unknown("明细行比较金额缺失", f'{rule["item"]}：明细行金额缺失，无法核算限额，请人工核实')
            mark_deg(ctx, rule["id"], True)
            continue
        if amt <= 0:
            continue

        # 5) 人均型规则
        if per in PER_CAP_TYPES:
            if not _hc_known(ctx["facts"], rule):
                if "hc_missing" not in unknown_once:
                    unknown_once.add("hc_missing")
                    raw_cand = ctx["facts"].get("headcount")
                    cand_txt = f"（仅识别到局部/来宾人数约 {raw_cand} 人，未确认是否含我方陪同总人数）" if raw_cand else "（未识别到人数）"
                    add_unknown(f"本行金额 {amt:.2f} 元，人均标准 {applicable_limit:.2f}；人数证据不足 {cand_txt}",
                                f'{rule["item"]}：{cand_txt}，无法按人均 {applicable_limit:.2f} 元核算，请人工确认用餐总人数')
                mark_deg(ctx, rule["id"], True)
                continue
            hc = ctx["facts"]["effective_headcount"]
            per_cap = round(amt / hc, 4)
            if per_cap > applicable_limit + tol:
                findings.append(_mk(rule, "fail", rule.get("severity", "warning"),
                    f"人均 {per_cap:.2f}（金额 {amt:.2f} ÷ {hc} 人，来源 {ctx['facts']['headcount_provenance']['source']}）"
                    f" > {limit_label} {applicable_limit:.2f}（{rule.get('source_clause', '')}）",
                    f'{rule["item"]}：人均 {per_cap:.2f} 元超过标准 {applicable_limit:.2f} 元'
                    f'（本行 {amt:.2f} 元 / {hc} 人），人均超出 {per_cap - applicable_limit:.2f} 元'))
            continue

        # 非人均（元/间按整行口径）
        if amt > applicable_limit + tol:
            findings.append(_mk(rule, "fail", rule.get("severity", "warning"),
                f"金额 {amt:.2f} > {limit_label} {applicable_limit:.2f}（{rule.get('source_clause', '')}）",
                f'{rule["item"]}：金额 {amt:.2f} 超过限额 {applicable_limit:.2f}，超出 {amt - applicable_limit:.2f}'))
    return findings, []


def check_buyer_matches_company(rule, claim, report, history, ctx):
    ctx["applied_ids"].add(rule["id"])
    findings = []
    rels = ctx["facts"].get("titleRelations") or []
    unknowns = ctx["facts"].get("titleUnknowns") or []
    for r in rels:
        if r["level"] == "blocking":
            findings.append(_mk(rule, "fail", "blocking", r["msg"][:200], r["msg"], rule_ref="R3"))
        elif r["level"] == "warning":
            # 税号一致但名称差异大 / OCR 低置信名称差异：降级为补正级提示，绝不直接硬阻断退回
            findings.append(_mk(rule, "warn", "warning", r["msg"][:200], r["msg"],
                                rule_ref="R3", confidence="medium"))
    if rels or unknowns:
        # 有完整结构化比对结果：info 写法差异给一条汇总 pass（不逐张刷），mismatch 已逐条 fail
        n_info = sum(1 for r in rels if r["level"] == "info")
        if n_info:
            findings.append(_mk(rule, "pass", "info", f"{n_info} 张发票名称存在排版/附加字样或税号核实归属差异",
                                "部分发票购买方名称与报销主体存在全半角/空格差异、简称包含关系，或税号一致仅名称带附加字样（建议规范换开），建议人工顺手确认",
                                rule_ref="R3"))
        for u in unknowns:
            f_msg = f"{u.get('file') or '发票'}：{u.get('reason') or '购买方未识别'}，无法自动核对发票抬头，请人工核对票面原件"
            findings.append(_mk(rule, "unknown", rule.get("severity", "warning"),
                                u.get("reason") or "购买方名称未识别", f_msg,
                                rule_ref="R3", confidence="low"))
            mark_deg(ctx, rule["id"], True)
        return findings, []

    # 无结构化比对输入（如无 invoices 的旧报告/测试）：回退 R3 结构化 rule 字段（不依赖纯文本）
    r3_issues = [i for i in (report.get("issues") or [])
                 if i.get("rule") == "R3" or ("购买方" in (i.get("msg") or "") and "报销主体" in (i.get("msg") or ""))]
    info_emitted = False
    for i in r3_issues:
        msg = i.get("msg") or ""
        lv = i.get("level") or "info"
        res, sev = {
            "blocking": ("fail", "blocking"), "warning": ("warn", "warning"),
            "info": ("pass", "info"), "note": ("pass", "note"),
        }.get(lv, ("unknown", "warning"))
        if res == "pass":
            if info_emitted:
                continue
            info_emitted = True
        findings.append(_mk(rule, res, sev, msg[:200], msg, rule_ref="R3",
                            confidence="high" if res != "unknown" else "medium"))
    parsed_invs = [i for i in (report.get("invoices") or []) if i.get("total")]
    if not (report.get("company") or "").strip() and parsed_invs and not findings:
        findings.append(_mk(rule, "unknown", rule.get("severity", "warning"),
            "报销主体 company 为空", "发票抬头与报销主体核对：单据报销主体字段缺失，无法自动比对，请人工核实",
            rule_ref="R3", confidence="low"))
        mark_deg(ctx, rule["id"], True)
    return findings, []


def check_duplicate_invoice_no(rule, claim, report, history, ctx):
    registry = (history or {}).get("invoice_registry") or {}
    ctx["applied_ids"].add(rule["id"])
    findings = []
    my_docs = {claim.get("docNumber") or "", report.get("docNumber") or ""} - {""}
    my_fds = {claim.get("fdId") or "", report.get("fdId") or ""} - {""}
    for inv in report.get("invoices") or []:
        no = inv.get("invoiceNo")
        if not no:
            continue
        hit = registry.get(no)
        if not hit:
            continue
        others = [d for d in (hit.get("docs") or [])
                  if d.get("state") != "released"
                  and (d.get("docNumber") or "") not in my_docs and (d.get("fdId") or "") not in my_fds]
        if others:
            first = others[0]
            findings.append(_mk(rule, "warn", rule.get("severity", "warning"),
                f"发票号命中本地查重底库其它单据（登记日期 {str(first.get('auditedAt', ''))[:10]}）",
                f"{rule['item']}：本单存在与本地已审记录重复的票号，请人工核实（D2：仅预警，不自动退回）",
                confidence="high"))
    return findings, []


def check_required_attachments(rule, claim, report, history, ctx):
    params = rule.get("params") or {}
    rows = [r for r in (report.get("detailRows") or []) if _match(r, params, report)]
    if not rows:
        return [], []   # 完整应用 match/when 条件（含 invoice_item_contains），防住宿/车票误触餐饮报备规则
    ctx["applied_ids"].add(rule["id"])

    findings, missing = [], []
    reason = report.get("reason") or ""
    att_names = " ".join(a.get("name") or "" for a in report.get("attachments") or [])
    att_names += " " + " ".join(s.get("file") or "" for s in report.get("supports") or [])
    for req in params.get("require_any") or []:
        pat = req.get("pattern") or ""
        target = req.get("target") or "attachment"
        hay = att_names if target == "attachment" else (reason if target == "reason" else att_names + " " + reason)
        if re.search(pat, hay):
            continue
        msg_text = params.get("missing_msg") or f"缺少：{pat}"
        missing.append(msg_text)
        findings.append(_mk(rule, "warn", rule.get("severity", "warning"),
            f"附件/说明中未匹配到「{pat}」（匹配范围：{target}）",
            params.get("missing_msg") or f'{rule["item"]}：缺少必要材料（{pat}）'))
    return findings, missing


def check_date_window(rule, claim, report, history, ctx):
    params = rule.get("params") or {}
    mrows = [r for r in (report.get("detailRows") or []) if _match(r, params, report)]
    if not mrows:
        return [], []
    ctx["applied_ids"].add(rule["id"])

    pre_rows = [r for r in mrows if _is_before_impl(r.get("happenDate"), rule)]
    if pre_rows:
        _pre_impl_finding(rule, len(pre_rows), ctx)
    hd = ctx["facts"].get("maxHappenDate")

    days, perr = (None, None)
    if params.get("days_param"):
        days, perr = _resolve_param(ctx["params_table"], params["days_param"], hd, ctx)
    elif params.get("days") is not None:
        days = params["days"]
    if perr or days is None:
        if perr:
            ctx["param_errors"].append(perr)
        mark_deg(ctx, rule["id"], True)
        return [_mk(rule, "unknown", rule.get("severity", "warning"),
                    perr or "时限参数缺失", f'{rule["item"]}：时限参数无法解析，请人工核实')], []

    late_days = ctx["facts"].get("reimburseLateDays")
    submit_d = ctx["facts"].get("submitDate")
    if late_days is None or not submit_d or not hd:
        mark_deg(ctx, rule["id"], True)
        return [_mk(rule, "unknown", rule.get("severity", "warning"),
            f"提交日期={submit_d or '缺失'}；明细最晚发生日期={hd or '缺失'}",
            f'{rule["item"]}：缺少单据提交日期或明细业务发生日期，无法核算 {days} 天报销时限，请人工核实（不以当前系统日期代替）',
            confidence="low")], []

    if late_days > days:
        return [_mk(rule, "warn", rule.get("severity", "warning"),
            f"明细最晚发生日 {hd} → 提交日 {submit_d} 相隔 {late_days} 天 > {days} 天"
            f"（{rule.get('source_clause', '')}；以最晚发生日近似出差结束日）",
            f'{rule["item"]}：业务发生至单据提交相隔 {late_days} 天，超过 {days} 天报销时限（超 {late_days - days} 天）',
            confidence="medium")], []
    return [], []


def check_category_allowlist(rule, claim, report, history, ctx):
    params = rule.get("params") or {}
    denied = params.get("denied") or []
    rows = [r for r in (report.get("detailRows") or [])
            if (r.get("feeType") or "") and _match(r, params, report)]
    if not rows:
        return [], []
    ctx["applied_ids"].add(rule["id"])
    findings = []
    for r in rows:
        ft = r.get("feeType") or ""
        for d in denied:
            if d in ft:
                findings.append(_mk(rule, "fail", rule.get("severity", "warning"),
                    f"明细行费用类型「{ft}」命中禁报项「{d}」",
                    f'{rule["item"]}：费用类型「{ft}」属禁报项（{d}）'))
    return findings, []


CHECKERS = {
    "limit": check_limit,
    "buyer_matches_company": check_buyer_matches_company,
    "duplicate_invoice_no": check_duplicate_invoice_no,
    "required_attachments": check_required_attachments,
    "date_window": check_date_window,
    "category_allowlist": check_category_allowlist,
    "risk_signal": _extras.check_risk_signal,
    "condition": _extras.check_condition,
}

_PARAM_REF_KEYS = ("limit_param", "weekday_limit_param", "weekend_limit_param",
                   "ratio_param", "days_param", "city_param", "threshold_param")


def load_policy_set(path: Path | None = None) -> dict:
    path = Path(path or (POLICY_DIR / "POL-2026-01.yaml"))
    try:
        mt = path.stat().st_mtime
    except OSError as e:
        raise PolicyError(f"政策集不可读：{path}（{e}）") from e
    key = str(path)
    ent = _policy_cache.get(key)
    if ent and ent[0] == mt:
        return ent[1]
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "rules" not in data:
        raise PolicyError("政策集结构无效：缺少 rules")
    main_std = path.parent / 'standards_params.yaml'
    std = load_standards(main_std) if main_std.exists() else {'_by_id': {}}
    for r in data["rules"]:
        if r.get("check") not in ALLOWED_CHECKS:
            raise PolicyError(f"未受控的 check：{r.get('check')}（规则 {r.get('id')}）")
        for req_k in ("id", "item", "check", "severity"):
            if req_k not in r:
                raise PolicyError(f"规则缺少字段 {req_k}：{r.get('id')}")
        p = r.get("params") or {}
        if not isinstance(p, dict):
            raise PolicyError(f"规则 params 必须是字典：{r.get('id')}")
        if r.get("on_missing_field") is not None and r.get("on_missing_field") not in ("degraded", "manual"):
            raise PolicyError(f"非法 on_missing_field：{r.get('on_missing_field')}（规则 {r.get('id')}）")
        for pk in _PARAM_REF_KEYS:
            ref = p.get(pk)
            if ref and std["_by_id"] and ref not in std["_by_id"]:
                raise PolicyError(f"规则 {r.get('id')} 引用了不存在的参数 {pk}={ref}")
        r["version"] = str(r.get("version") or data.get("version") or "1")
        if r.get("status") is not None and r.get("status") not in ("draft", "approved", "retired"):
            raise PolicyError(f"非法规则状态 status={r.get('status')}（{r.get('id')}）")
        if r.get("level") is not None and r.get("level") not in ("hard", "soft"):
            raise PolicyError(f"非法规则 level={r.get('level')}（{r.get('id')}，应为 hard/soft）")
        if r.get("require_confidence") is not None and not (0 <= float(r["require_confidence"]) <= 1):
            raise PolicyError(f"非法 require_confidence（{r.get('id')}）")
        expr_to_check = (p.get("when") if r.get("check") == "condition" else None)
        if expr_to_check is not None:
            try:
                _dsl.parse_condition(str(expr_to_check))
            except _dsl.DSLError as e:
                raise PolicyError(f"规则 {r.get('id')} when 条件不合法：{e}") from e
        if p.get("override"):
            try:
                _dsl.parse_condition(str(p["override"]))
            except _dsl.DSLError as e:
                raise PolicyError(f"规则 {r.get('id')} override 条件不合法：{e}") from e
    ids = [r["id"] for r in data["rules"]]
    if len(ids) != len(set(ids)):
        raise PolicyError("规则 id 重复")
    _policy_cache[key] = (mt, data)
    return data


def _merge_grade_groups(ctx: dict) -> list[dict]:
    out = []
    facts = ctx["facts"]
    for gname, g in ctx["grade_groups"].items():
        rule = g["rep_rule"]
        if not g["rule_ids"]:
            continue
        parts = []
        hc = facts.get("effective_headcount") if not g.get("hc_missing") else None
        hc_note = f"已识别用餐总人数 {hc} 人" if hc else "未确认用餐总人数（无法核算人均）"
        parts.append(hc_note)
        per_str = ""
        if g["per_caps"]:
            lo, hi = min(g["per_caps"]), max(g["per_caps"])
            per_str = f"{lo:.2f}" if lo == hi else f"{lo:.2f}–{hi:.2f}"
            parts.append(f"测算人均区间约 {per_str} 元/人")
        elif g["amounts"]:
            parts.append(f"相关明细行金额合计约 {sum(g['amounts']):.2f} 元")
        caps_str = "/".join(f"{c:.0f}" for c in sorted(set(g["caps"]))) or "见参数表"
        msg = (f'{rule["item"]}（分级规则组）：'
               f'{"、".join(parts)}，无法唯一确定适用档位，请人工确认接待级别（各档上限 {caps_str} 元）')
        out.append(_mk(rule, "unknown", rule.get("severity", "warning"),
                       "；".join(parts) + f"（规则组 {gname}）", msg, confidence="medium",
                       derived_keys=["headcount", "receptionGrade"]))
        # 产出软待决问题候选：可由模型结合条款 §4.1 与说明原文做语义选择题，代码回填后重算硬标准
        clause_ids = list((ctx.get("policy_set") or {}).get("grade_groups", {}).get(
            gname, {}).get("clause_ids") or
            (["CL-HJ-4.1", "CL-HJ-4.2"] if "meal" in gname else ["CL-HJ-4.1", "CL-HJ-4.3"]))
        ctx["pending_candidates"].append({
            "qid": f"Q-{str(gname).upper().replace('_', '-')}-GRADE",
            "kind": "choice", "impact": "cap" if not g.get("hc_missing") else "blocked_by_hc",
            "group": gname, "rule_ids": list(g["rule_ids"]),
            "question": f'请依据制度 §4.1 接待分级定义判断本单接待属于 A（贵宾）、B（高级）、C（业务）、D（普通）哪一档？' +
                        (f"当前已识别用餐总人数 {hc} 人。" if hc else "注意：用餐总人数尚未确认，需人工补充人数后才能核算人均。"),
            "options": ["A", "B", "C", "D"],
            "policy_refs": list(g["rule_ids"]),
            "basis_clause_ids": clause_ids,
            "context_facts": {
                "headcount": hc, "per_cap_range": per_str or None,
                "grade_caps_cny": sorted(set(g["caps"])),
                "amount_sum": round(sum(g["amounts"]), 2) if g["amounts"] else None,
            },
            "reason_hint": str((ctx.get("report") or {}).get("reason") or "")[:300],
        })
    return out


def load_policy_bundle(policy_dir: Path | None = None, include_imported: bool = True,
                       include_risk: bool = True) -> dict:
    """合并主政策集 POL-2026-01、风控提示集 POL-RISK-01 与已导入规则 imported_rules.yaml。

    - imported_rules.yaml 顶层 status=approved 仅表示文件可加载，单条规则自带 status/enabled；
      evaluate_detailed 逐条过滤 status in (draft, retired) 或 enabled=false，草稿零影响。
    - 返回合成 policy_set 字典（rules 为并集），供 build_opinion / evaluate_detailed 一次执行。
    """
    pdir = Path(policy_dir or POLICY_DIR)
    main_ps = load_policy_set(pdir / "POL-2026-01.yaml")
    rules = list(main_ps.get("rules") or [])
    sets_meta = [{"id": main_ps.get("policy_set"), "version": str(main_ps.get("version") or ""),
                  "status": main_ps.get("status")}]
    hash_parts = [_stable_local(main_ps.get("rules") or [])]
    if include_risk:
        rp = pdir / "POL-RISK-01.yaml"
        if rp.exists():
            rps = load_policy_set(rp)
            if rps.get("status") == "approved":
                rules.extend(rps.get("rules") or [])
                hash_parts.append(_stable_local(rps.get("rules") or []))
                sets_meta.append({"id": rps.get("policy_set"), "version": str(rps.get("version") or ""),
                                  "status": rps.get("status")})
    if include_imported:
        ip = pdir / "imported_rules.yaml"
        if ip.exists():
            try:
                ips = load_policy_set(ip)
                # 导入文件内规则按各自 status/enabled 过滤，不因其顶层 status 屏蔽主政策集
                imp_rules = list(ips.get("rules") or [])
                rules.extend(imp_rules)
                hash_parts.append(_stable_local(imp_rules))
                sets_meta.append({"id": ips.get("policy_set"), "version": str(ips.get("version") or "1"),
                                  "status": "approved"})
            except PolicyError as e:
                # 导入文件损坏时不静默忽略：注入一条虚拟必降级配置规则，使预审显式暴露
                rules.append({
                    "id": "POL-IMPORTED#CONFIG-ERROR", "version": "0", "item": "导入规则文件配置异常",
                    "check": "condition", "severity": "warning", "enabled": True, "status": "approved",
                    "params": {"when": "True", "message_template": f"导入规则文件校验失败：{str(e)[:120]}"},
                })
                hash_parts.append("IMPORT_CONFIG_ERROR:" + str(e))
    import hashlib
    bhash = hashlib.sha256("|".join(hash_parts).encode("utf-8")).hexdigest()[:16]
    return {
        "policy_set": main_ps.get("policy_set", "POL-2026-01"),
        "version": str(main_ps.get("version") or ""),
        "status": main_ps.get("status", "approved"),
        "grade_groups": main_ps.get("grade_groups") or {},
        "_standards_path": str(pdir / "standards_params.yaml"),
        "rules": rules, "sets": sets_meta, "bundle_hash": bhash,
    }


def _stable_local(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def evaluate_detailed(claim: dict, report: dict, policy_set: dict,
                      history: dict | None = None, params_table: dict | None = None, profile: dict | None = None,
                      l1_fields: dict | None = None) -> dict:
    """完整求值并返回确定性结果与审计明细（degraded=True 时上层不得给出无条件“建议通过”）。"""
    if (policy_set.get("status") or "") != "approved":
        return {
            "findings": [], "missing": [], "applied": [], "degraded": False, "degraded_rules": [],
            "hard_degraded": False, "hard_degraded_rules": [],
            "params_used": [], "facts_summary": {}, "facts": {}, "pending_candidates": [],
            "rules_evaluated": 0, "rules_degraded_count": 0,
        }
    if params_table is None:
        default_std = Path(policy_set.get('_standards_path') or Path(__file__).resolve().parent / 'policies' / 'standards_params.yaml')
        params_table = load_standards(default_std) if default_std.exists() else {'_by_id': {}}
    claim = dict(claim or {})
    claim.setdefault("submitDate", report.get("docCreateTime") or report.get("submitDate"))
    tier1 = []
    try:
        tval, _ = _resolve_param(params_table, "TRAVEL_CITY_TIER1_CITIES", claim.get("submitDate"), {
            "params_used": [], "_param_keys": set()})
        if isinstance(tval, list):
            tier1 = tval
    except Exception:  # noqa: BLE001
        tier1 = []
    facts = _facts.build_facts(claim, report, tier1_cities=tier1, l1_fields=l1_fields or claim.get("l1_fields"), profile=profile)
    facts["signals"] = _signals.compute_signals(report, params_table)
    ctx = {
        "facts": facts, "params_table": params_table, "params_used": [], "report": report,
        "_param_keys": set(), "degraded_ids": set(), "hard_degraded_ids": set(), "param_errors": [],
        "policy_set": policy_set,
        "grade_groups": {}, "extra_findings": [], "applied_ids": set(), "pending_candidates": [],
    }

    rules = [r for r in (policy_set.get("rules") or [])
             if r.get("enabled") is not False and r.get("status") not in ("draft", "retired")]
    findings, missing = [], []
    for rule in rules:
        fn = CHECKERS.get(rule["check"])
        if fn is None:
            raise PolicyError(f"未受控的 check：{rule['check']}")
        f, m = fn(rule, claim, report, history or {}, ctx)
        findings.extend(f)
        missing.extend(dict.fromkeys(m))

    param_errs = list(dict.fromkeys(ctx["param_errors"]))
    if param_errs:
        findings.append({
            "source": "policy", "rule_ref": None, "policy_ref": None,
            "item": "标准参数表配置异常", "result": "unknown", "severity": "warning",
            "evidence": "；".join(param_errs)[:300],
            "msg": "部分规则的标准参数缺失或多版本重叠，未能完成确定性核算，已降级转人工（请检查 standards_params.yaml 生效区间）",
            "confidence": "low", "superseded_by": None, "question_id": None, "derived_keys": [],
        })

    findings.extend(_merge_grade_groups(ctx))
    findings.extend(ctx["extra_findings"])
    missing = list(dict.fromkeys(missing))

    # 分级未明组内规则：默认属软降级（可由语义待决解答级别）；若同时缺用餐总人数，升级为硬降级
    deg_ids = set(ctx["degraded_ids"])
    soft_only_ids = set()
    for g in ctx["grade_groups"].values():
        if g["rule_ids"]:
            deg_ids.update(g["rule_ids"])
            ctx["applied_ids"].update(g["rule_ids"])
            if not g.get("hc_missing"):
                soft_only_ids.update(g["rule_ids"])
            else:
                ctx["hard_degraded_ids"].update(g["rule_ids"])
    hard_deg_ids = (deg_ids - soft_only_ids) | (ctx["hard_degraded_ids"] & deg_ids)
    degraded_flag = bool(deg_ids) or bool(param_errs)
    hard_deg_flag = bool(hard_deg_ids) or bool(param_errs)

    applied = [r["id"] for r in rules if r["id"] in ctx["applied_ids"]]
    degraded_rules = [r["id"] for r in rules if r["id"] in deg_ids]
    hard_degraded_rules = [r["id"] for r in rules if r["id"] in hard_deg_ids]

    sig = facts.get("signals") or {}
    facts_summary = {
        "submitDate": facts.get("submitDate"), "maxHappenDate": facts.get("maxHappenDate"),
        "reimburseLateDays": facts.get("reimburseLateDays"), "headcount": facts.get("effective_headcount"),
        "headcount_candidate": facts.get("headcount"),
        "headcount_source": (facts.get("headcount_provenance") or {}).get("source"),
        "headcount_confidence": (facts.get("headcount_provenance") or {}).get("confidence"),
        "receptionGrade": facts.get("receptionGrade"),
        "receptionGrade_source": (facts.get("receptionGrade_provenance") or {}).get("source"),
        "purposeEnum": facts.get("purposeEnum"),
        "signals": {k: sig.get(k) for k in (
            "same_content_duplicate_file", "has_sequential_invoices", "approval_threshold_confirmed",
            "split_window_max_sum", "split_candidate", "xml_remark_issue_count", "weekend_invoice_count")},
        "tax_status_note": sig.get("tax_status_note"),
    }
    return {
        "findings": findings, "missing": missing, "applied": applied,
        "degraded": degraded_flag, "degraded_rules": degraded_rules,
        "hard_degraded": hard_deg_flag, "hard_degraded_rules": hard_degraded_rules,
        "params_used": ctx["params_used"], "facts_summary": facts_summary, "facts": facts,
        "pending_candidates": ctx["pending_candidates"],
        "rules_evaluated": len(applied), "rules_degraded_count": len(degraded_rules),
    }


def evaluate(claim: dict, report: dict, policy_set: dict, history: dict | None = None,
             profile: dict | None = None):
    """兼容原三元组接口：(findings, missing, rules_applied)。

    rules_applied 现指“对本单适用且实际参与求值的规则”（语义修正）。
    """
    d = evaluate_detailed(claim, report, policy_set, history, profile=profile)
    return d["findings"], d["missing"], d["applied"]











