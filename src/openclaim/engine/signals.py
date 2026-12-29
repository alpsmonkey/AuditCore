# -*- coding: utf-8 -*-
"""B12 票据合规与舞弊风险信号预计算（纯本地、纯函数、无网络）。

信号原则：
- L2 只算布尔/计数/窗口金额事实；是否构成违规由上层规则与人工判断，信号本身默认提示级（info）；
- 数电 XML 备注栏读取可靠（remark_source='xml'）才做备注要素提示；PDF/OCR 文本层备注不作硬提示；
- 审批金额阈值 `APPROVAL_AMOUNT_THRESHOLD` 未经财务确认前 value=None → split_candidate=None，
  只预计算窗口累计金额事实，不拿拍脑袋阈值刷告警；
- 所有面向 trace / 模型的摘要不包含完整 20 位发票号码（区间只给首尾掩码）。
"""
from __future__ import annotations

from datetime import date

from . import facts as _facts

REMARK_RULES = (
    (("建筑服务", "建筑"), ("项目", "地点", "地址"), "建筑服务备注栏通常须注明建筑服务发生地县（市、区）名称及项目名称"),
    (("不动产租赁", "房屋租赁"), ("地址", "不动产", "坐落"), "不动产经营租赁备注栏通常须注明不动产详细地址"),
    (("差额征税",), ("差额",), "差额征税发票备注栏通常须注明差额征税相关信息"),
)


def _mask_no(s: str) -> str:
    t = str(s or "")
    if len(t) < 9:
        return "*" * len(t)
    return t[:4] + "****" + t[-4:]


def _resolve_optional_param(params_table: dict | None, param_id: str, biz_date: str | None):
    by_id = (params_table or {}).get("_by_id") or {}
    cands = by_id.get(param_id) or []
    d = str(biz_date or "")[:10]
    hits = []
    for e in cands:
        if e.get("status") == "retired":
            continue
        ef, et = str(e.get("effective_from") or "")[:10], str(e.get("effective_to") or "")[:10]
        if d and ef and d < ef:
            continue
        if d and et and d >= et:
            continue
        hits.append(e)
    if len(hits) != 1:
        return None
    p = hits[0]
    if p.get("status") == "unconfirmed":
        return None
    return p.get("value")


def compute_signals(report: dict, params_table: dict | None = None) -> dict:
    invs = [i for i in (report.get("invoices") or []) if isinstance(i, dict) and i.get("kind") != "doc"]
    parsed = [i for i in invs if i.get("total")]
    biz_dates = [_facts.parse_date(i.get("date")) for i in parsed]
    nonnull_dates = [d for d in biz_dates if d]
    ref_date = min(nonnull_dates).isoformat() if nonnull_dates else (report.get("docCreateTime") or "")[:10]

    # 1) 同文件哈希挂不同文件名（同一文件重复上传）
    hash_files: dict[str, set[str]] = {}
    for i in invs:
        fh = i.get("file_hash")
        fn = str(i.get("file") or "")
        if fh and fn:
            hash_files.setdefault(fh, set()).add(fn)
    dup_file_hashes = {h: sorted(fs) for h, fs in hash_files.items() if len(fs) > 1}
    same_content_dup = len(dup_file_hashes) > 0

    # 2) 同销售方连号发票（8 位或 20 位纯数字号码，数值差恰为 1）
    by_seller: dict[str, list[tuple[int, dict]]] = {}
    for i in parsed:
        no = str(i.get("invoiceNo") or "").strip()
        if no.isdigit() and len(no) in (8, 20):
            seller = _facts.normalize_company(i.get("seller") or "") or str(i.get("seller") or "")
            by_seller.setdefault(seller, []).append((int(no), i))
    seq_groups = []
    for _seller_key, pairs in by_seller.items():
        if len(pairs) < 2:
            continue
        pairs.sort(key=lambda x: x[0])
        run = [pairs[0]]
        for item in pairs[1:]:
            if item[0] - run[-1][0] == 1:
                run.append(item)
            else:
                if len(run) >= 2:
                    seq_groups.append(run)
                run = [item]
        if len(run) >= 2:
            seq_groups.append(run)
    seq_summary = []
    for grp in seq_groups:
        seller_name = str(grp[0][1].get("seller") or "")[:30]
        seq_summary.append({
            "seller": seller_name, "count": len(grp),
            "range_masked": f"{_mask_no(grp[0][1].get('invoiceNo'))}~{_mask_no(grp[-1][1].get('invoiceNo'))}",
            "date": str(grp[0][1].get("date") or ""),
        })

    # 3) 同销售方短窗拆单预计算（窗口内累计 ≥ 审批阈值 且 单笔均 < 审批阈值）
    win_days_raw = _resolve_optional_param(params_table, "SPLIT_WINDOW_DAYS", ref_date)
    try:
        win_days = int(win_days_raw) if win_days_raw else 7
        if not (1 <= win_days <= 90):
            win_days = 7
    except (TypeError, ValueError):
        win_days = 7
    threshold = _resolve_optional_param(params_table, "APPROVAL_AMOUNT_THRESHOLD", ref_date)
    try:
        threshold = float(threshold) if isinstance(threshold, (int, float)) and threshold > 0 else None
    except (TypeError, ValueError):
        threshold = None

    dated_by_seller: dict[str, list[tuple[date, float]]] = {}
    for i in parsed:
        d = _facts.parse_date(i.get("date"))
        seller = _facts.normalize_company(i.get("seller") or "") or str(i.get("seller") or "（未识别销售方）")
        if d and seller:
            try:
                amt = float(i.get("total") or 0)
            except (TypeError, ValueError):
                continue
            if amt > 0:
                dated_by_seller.setdefault(seller, []).append((d, amt))

    window_sums = []
    for seller_key, entries in dated_by_seller.items():
        entries.sort(key=lambda x: x[0])
        for idx_a, (d_a, _) in enumerate(entries):
            win_items = [(d, a) for d, a in entries[idx_a:] if (d - d_a).days <= win_days]
            if len(win_items) < 2:
                continue
            wsum = round(sum(a for _, a in win_items), 2)
            window_sums.append({"seller": str(win_items[0][0] and seller_key or "")[:30] if seller_key else "",
                                "start_date": d_a.isoformat(),
                                "count": len(win_items), "sum": wsum,
                                "max_single": round(max(a for _, a in win_items), 2)})
    clean_ws = window_sums
    max_win_sum = max((w["sum"] for w in clean_ws), default=0.0)
    split_candidate = None
    split_over_window = None
    if threshold is not None:
        split_over_window = any(w["sum"] >= threshold for w in clean_ws)
        split_candidate = any(w["sum"] >= threshold and w["max_single"] < threshold for w in clean_ws)

    # 4) XML 备注栏关键词提示（仅对来源可靠的结构化 XML 备注核验）
    remark_issues = []
    for i in parsed:
        if i.get("remark_source") != "xml":
            continue
        item_txt = " ".join(str(x) for x in (i.get("items") or []))
        remark = str(i.get("remark") or "")
        for keys, req_words, tip in REMARK_RULES:
            if any(k in item_txt for k in keys):
                if not any(w in remark for w in req_words):
                    remark_issues.append({"file": str(i.get("file") or "")[:40],
                                          "invoice_masked": _mask_no(i.get("invoiceNo")), "tip": tip})
                break

    # 5) 周末开票日期（事实计数，非违规结论；法定调休日历未接入时以周末为口径并说明）
    weekend_dates = []
    for i in parsed:
        d = _facts.parse_date(i.get("date"))
        if d and d.weekday() >= 5:
            weekend_dates.append(d.isoformat())

    # 6) 来源分布与税务状态（显式未核验，仅信息展示）
    src_counts: dict[str, int] = {}
    for i in invs:
        s = str(i.get("source") or i.get("engine") or "unknown")
        src_counts[s] = src_counts.get(s, 0) + 1

    return {
        "same_content_duplicate_file": same_content_dup,
        "same_content_duplicate_file_count": len(dup_file_hashes),
        "has_sequential_invoices": bool(seq_summary),
        "sequential_invoice_groups": seq_summary[:10],
        "split_window_days": win_days,
        "approval_threshold_value": threshold,
        "approval_threshold_confirmed": threshold is not None,
        "split_windows": clean_ws[:10],
        "split_window_max_sum": round(max_win_sum, 2),
        "split_window_over_approval": split_over_window,
        "split_candidate": split_candidate,
        "xml_remark_issues": remark_issues[:10],
        "xml_remark_issue_count": len(remark_issues),
        "weekend_invoice_count": len(weekend_dates),
        "weekend_invoice_dates": sorted(set(weekend_dates))[:10],
        "invoice_source_counts": src_counts,
        "tax_status_unverified": bool(invs),
        "tax_status_note": "税务状态未核验（未接入税务数字账户）；查重范围为本机已审记录台账（释放占用不计）",
    }

