# -*- coding: utf-8 -*-
"""L2 事实与预计算层（纯函数，无外部系统与模型访问）。

职责：
  - 把报销单报告、参数解析结果、L1 轻量抽取（正则级）汇总成结构化 `facts`；
  - 所有算术（人均、差额、超期天数、阈值上下档布尔值）在此由代码完成；
  - 字段缺失不猜值：`headcount` 缺失时 `per_cap` 为 None，由上层规则置 unknown/degraded；
  - L2 不直接产出终局结论，只提供可被规则与模型引用的确定性事实字段。

借鉴《费用报销审核方案 v2》§4.3：计算与判断分离；普通上限与上浮上限分别预计算，
消除“先用上浮适用性选标准、再用标准判上浮”的循环论证。
"""
from __future__ import annotations

import re
from datetime import datetime, date

_DATE_RE = re.compile(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})")

# 严格的人数表达（避免把“2天”“20号”误判为人，也不把任意数字都当人）
_HEADCOUNT_PATTERNS = (
    re.compile(r"(?:人数|接待人数|用餐人数|共|合计)\s*[:：为]?\s*(\d{1,3})\s*人"),
    re.compile(r"(\d{1,3})\s*人(?:[，,。、\s；;)]|接待|用餐|就餐|陪同|$)"),
)

_GRADE_PATTERNS = (
    ("A", re.compile(r"贵宾接待|贵宾客户|\bA\s*类|(?<![A-Za-z])A类")),
    ("B", re.compile(r"高级接待|重要客户接待|\bB\s*类|(?<![A-Za-z])B类")),
    ("C", re.compile(r"业务接待|\bC\s*类|(?<![A-Za-z])C类")),
    ("D", re.compile(r"普通接待|\bD\s*类|(?<![A-Za-z])D类")),
)


def parse_date(v) -> date | None:
    if not v:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    m = _DATE_RE.search(str(v))
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _num(v) -> float | None:
    try:
        if v is None or str(v).strip() == "":
            return None
        return round(float(str(v).replace(",", "")), 4)
    except (TypeError, ValueError):
        return None


def normalize_company(name: str) -> str:
    """纯函数实现，供抬头一致性与规则层共用。"""
    if not name:
        return ""
    out = []
    for ch in str(name):
        code = ord(ch)
        if 0xFF01 <= code <= 0xFF5E:
            ch = chr(code - 0xFEE0)
        elif ch == "\u3000":
            ch = " "
        out.append(ch)
    return "".join("".join(out).split()).lower()


_TITLE_LABEL_NOISE_RE = re.compile(r"(?:开票资料|开票信息|发票资料|抬头资料|开票信息资料)+$")
_TAXID18_RE = re.compile(r"^[0-9A-Z]{18}$")


def _strip_title_noise(nb: str) -> str:
    """去掉购买方名称末尾非主体字样的附加标签（如“…开票资料”），返回用于核心名比对的主体部分。"""
    return _TITLE_LABEL_NOISE_RE.sub("", nb or "") if nb else ""


def _norm_tax_id(v) -> str:
    return re.sub(r"[^0-9A-Za-z]", "", str(v or "")).upper()


def infer_company_tax_ids(company: str, invoices: list | None, explicit_tax_id: str = "") -> set[str]:
    """推导报销主体的纳税人识别号参考集合（仅用于本单内比对，不跨单持久化）。

    来源：显式公司税号字段 + 同一单据中购买方名称与报销主体精确一致的其他发票购买方税号。
    """
    out = set()
    et = _norm_tax_id(explicit_tax_id)
    if _TAXID18_RE.match(et):
        out.add(et)
    nc = normalize_company(company)
    for inv in invoices or []:
        if nc and normalize_company(inv.get("buyer") or "") == nc:
            bt = _norm_tax_id(inv.get("buyerTax"))
            if _TAXID18_RE.match(bt):
                out.add(bt)
    return out


def title_relation(company: str, buyer: str, inv_file: str = "",
                   buyer_tax: str = "", company_tax_ids: set | list | None = None,
                   party_confidence: float | None = None) -> dict | None:
    """结构化比较报销主体与发票购买方（供政策 #2.1 与 R3 共用同一口径）。

    判定优先级：
    1. 购买方缺失或明确标记低置信（party_confidence<0.6）→ 返回 None（由上层 unknown/degraded 处理）；
    2. 原文/归一化完全一致 → pass / format_diff(info)；
    3. 购买方税号命中报销主体参考税号 → 归属主体确认：
       - 名称仅带附加字样/简称 → info（tax_matched_name_irregular，建议规范换开但不阻断）；
       - 名称核心差异极大 → warning（tax_name_conflict，人工核对是否串栏）；
    4. 去附加字样后名称存在包含/相等关系 → info（containment / 附加字样差异）；
    5. 低置信名称来源（如 OCR party_confidence<0.8）名称不一致 → warning（不误判硬阻断）；
    6. 高置信名称不一致（且税号参考存在时税号亦不符）→ blocking（真实抬头不一致）。
    """
    if not company or not buyer:
        return None
    if party_confidence is not None and party_confidence < 0.6:
        return None
    prefix = f"{inv_file}：" if inv_file else ""
    if company == buyer or normalize_company(company) == normalize_company(buyer):
        if company == buyer:
            return {"level": "pass", "kind": "pass",
                    "msg": f"{prefix}购买方与报销主体一致（{buyer}）"}
        return {"level": "info", "kind": "format_diff",
                "msg": f"{prefix}购买方「{buyer}」与报销主体「{company}」仅存在全/半角、空格等写法差异，归一化后一致"}
    nc, nb = normalize_company(company), normalize_company(buyer)
    nb_core = _strip_title_noise(nb) or nb
    bt = _norm_tax_id(buyer_tax)
    ct = {_norm_tax_id(x) for x in (company_tax_ids or ()) if _norm_tax_id(x)}
    tax_match = bool(bt and ct and bt in ct)
    tax_mismatch = bool(bt and ct and bt not in ct)

    if tax_match:
        if nb_core and (nb_core == nc or nb_core in nc or nc in nb_core):
            return {"level": "info", "kind": "tax_matched_name_irregular",
                    "msg": (f"{prefix}购买方税号 {bt} 与报销主体「{company}」纳税人识别号一致，归属主体可确认；"
                            f"票面名称「{buyer}」非标准全称（含附加字样或简称差异），建议要求销售方规范换开，不作抬头不一致阻断")}
        return {"level": "warning", "kind": "tax_name_conflict",
                "msg": (f"{prefix}购买方税号 {bt} 与报销主体税号一致，但票面购买方名称「{buyer}」"
                        f"与报销主体「{company}」名称差异较大，请人工核对票面购买方栏是否填写异常")}

    name_core_related = bool(nc and nb_core and (nc in nb_core or nb_core in nc))
    if party_confidence is not None and party_confidence < 0.8:
        # OCR / 单标签弱置信来源：名称不一致不直接硬阻断（“豪江”常被 OCR 成“家江/象江”）
        pc_txt = f"{party_confidence:.2f}"
        return {"level": "warning", "kind": "low_conf_name_diff",
                "msg": (f"{prefix}票面购买方「{buyer}」与报销主体「{company}」文字不一致，"
                        f"但购买方名称来源于 OCR/弱锚点识别（置信度 {pc_txt}），存在识别误差可能，"
                        f"请人工核对票面抬头与税号") + (f"；其购买方税号与主体参考税号亦不一致" if tax_mismatch else "")}

    if name_core_related:
        if nb_core != nb:
            return {"level": "info", "kind": "label_suffix_diff",
                    "msg": f"{prefix}购买方「{buyer}」含末尾附加开票字样，去除后主体核心名与报销主体「{company}」存在包含/一致关系，建议人工确认"}
        return {"level": "info", "kind": "containment",
                "msg": f"{prefix}购买方「{buyer}」与报销主体「{company}」名称存在包含关系（疑似简称或总/分公司），建议人工确认"}

    if tax_mismatch:
        return {"level": "blocking", "kind": "tax_and_name_mismatch",
                "msg": f"{prefix}购买方税号 {bt} 与报销主体「{company}」参考税号（{'/'.join(sorted(ct))}）不一致，且购买方名称「{buyer}」亦不一致"}

    return {"level": "blocking", "kind": "mismatch",
            "msg": f"{prefix}购买方「{buyer}」与报销主体「{company}」不一致"}


def extract_headcount(claim: dict, report: dict, profile: dict | None = None) -> tuple[int | None, dict]:
    """人数优先级：单据原生字段 > 说明明确总人数正则；仅来宾人数时低置信交 degraded。返回 (值, provenance)。"""
    from . import field_extract
    provs = field_extract.extract_fields(claim, report, profile=profile)
    p = provs.get("headcount")
    if p and p.get("value") is not None:
        prov = dict(p)
        return int(p["value"]), prov
    return None, {"value": None, "source": (p or {}).get("source"), "confidence": (p or {}).get("confidence", 0.0),
                  "evidence": (p or {}).get("evidence") or "单据与说明中未识别到明确总人数"}


def extract_reception_grade(claim: dict, report: dict, profile: dict | None = None) -> tuple[str | None, dict]:
    """从说明中识别接待级别 A/B/C/D（仅在明确提及级别/接待类型时取值）。"""
    from . import field_extract
    provs = field_extract.extract_fields(claim, report, profile=profile)
    p = provs.get("reception_grade")
    if p and p.get("value") in ("A", "B", "C", "D"):
        return p["value"], dict(p)
    return None, {"value": None, "source": None, "confidence": 0.0,
                  "evidence": "说明中未注明接待分级（A/B/C/D）"}


def build_facts(claim: dict | None, report: dict, tier1_cities: list | None = None,
                l1_fields: dict | None = None, profile: dict | None = None) -> dict:
    """生成单据级预计算事实（所有阈值比较所需的算术输入在此一次算清）。"""
    from . import field_extract
    claim = claim or {}
    rows = report.get("detailRows") or []
    l1 = field_extract.extract_fields(claim, report, profile=profile)
    if l1_fields:
        for k, prov in l1_fields.items():
            if field_extract.validate_provenance(k, prov, str(report.get("reason") or "")):
                l1[k] = dict(prov)
    hc_p = l1.get("headcount") or {}
    gr_p = l1.get("reception_grade") or {}
    headcount = int(hc_p["value"]) if hc_p.get("value") is not None else None
    hc_prov = dict(hc_p) if hc_p else {"value": None, "source": None, "confidence": 0.0,
                                     "evidence": "单据与说明中未识别到明确总人数"}
    grade = gr_p.get("value") if gr_p.get("value") in ("A", "B", "C", "D") else None
    grade_prov = dict(gr_p) if gr_p else {"value": None, "source": None, "confidence": 0.0,
                                        "evidence": "说明中未注明接待分级（A/B/C/D）"}
    submit_d = (parse_date(claim.get("submitDate")) or parse_date(report.get("submitDate"))
                or parse_date(report.get("docCreateTime")))
    happen_dates = []
    for r in rows:
        d = parse_date(r.get("happenDate"))
        if d:
            happen_dates.append(d)
    max_hd = max(happen_dates) if happen_dates else None
    late_days = (submit_d - max_hd).days if (submit_d and max_hd) else None

    tier1 = list(tier1_cities or [])
    row_facts = []
    for idx, r in enumerate(rows):
        apply_amt, inv_amt = _num(r.get("apply")), _num(r.get("invoice"))
        hd = parse_date(r.get("happenDate"))
        route = str(r.get("route") or "")
        city_hit = next((c for c in tier1 if c and c in route), None)
        eff_hc = headcount if (hc_prov.get("confidence") or 0) >= 0.85 else None
        row_facts.append({
            "row": r.get("row", idx),
            "feeType": r.get("feeType") or "",
            "apply": apply_amt,
            "invoice": inv_amt,
            "amount_basis_apply": apply_amt,
            "amount_basis_invoice": inv_amt if inv_amt and inv_amt > 0 else apply_amt,
            "happenDate": hd.isoformat() if hd else None,
            "weekend": (hd.weekday() >= 5) if hd else None,
            "route": route,
            "tier1_city": city_hit,
            "city_tier": (1 if city_hit else (2 if route.strip() else None)),
            "headcount": eff_hc,
            "per_cap_apply": round(apply_amt / eff_hc, 4)
            if (apply_amt is not None and eff_hc and eff_hc > 0) else None,
            "per_cap_invoice": round(inv_amt / eff_hc, 4)
            if (inv_amt is not None and eff_hc and eff_hc > 0) else None,
        })

    company = str(report.get("company") or "")
    title_relations = []
    title_unknowns = []
    company_tax_ids = infer_company_tax_ids(
        company, report.get("invoices") or [],
        str(report.get("companyTaxId") or report.get("companyTax") or ""))
    # 与规则层 R3 同口径：仅对解析出金额（total>0）的票据核抬头；total=None 的多为支撑材料扫描件，不作抬头硬比。
    # 但已计价发票若购买方缺失或明确标记极低置信（<0.6），必须显式 unknown 并触发 degraded，不得静默视为抬头通过。
    for inv in report.get("invoices") or []:
        if not inv.get("total"):
            continue
        buyer_v = (inv.get("buyer") or "").strip()
        pc_v = inv.get("party_confidence")
        if company and (not buyer_v or (pc_v is not None and pc_v < 0.6)):
            title_unknowns.append({
                "file": inv.get("file") or "",
                "reason": "购买方名称未识别" if not buyer_v else f"购买方名称识别置信度过低（{pc_v:.2f}）",
            })
            continue
        rel = title_relation(company, buyer_v, inv.get("file") or "",
                             buyer_tax=inv.get("buyerTax") or "",
                             company_tax_ids=company_tax_ids,
                             party_confidence=pc_v)
        if rel is not None:
            title_relations.append(rel)

    return {
        "submitDate": submit_d.isoformat() if submit_d else None,
        "maxHappenDate": max_hd.isoformat() if max_hd else None,
        "reimburseLateDays": late_days,
        "headcount": headcount,
        "effective_headcount": headcount if (hc_prov.get("confidence") or 0) >= 0.85 else None,
        "headcount_provenance": hc_prov,
        "receptionGrade": grade,
        "receptionGrade_provenance": grade_prov,
        "purposeEnum": (l1.get("purpose_enum") or {}).get("value"),
        "purpose_provenance": l1.get("purpose_enum") or {},
        "companion": (l1.get("companion") or {}).get("value"),
        "guestCount": (l1.get("guest_count") or {}).get("value"),
        "companionCount": (l1.get("companion_count") or {}).get("value"),
        "applySum": _num(report.get("applySum")),
        "invoiceSum": _num(report.get("invoiceSum")),
        "invoicedSum": _num(report.get("invoicedSum")),
        "rowFacts": row_facts,
        "titleRelations": title_relations,
        "titleUnknowns": title_unknowns,
        "companyTaxIds": sorted(company_tax_ids),
    }







