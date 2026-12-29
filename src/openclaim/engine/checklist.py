# -*- coding: utf-8 -*-
"""审核要点清单 v1 加载、校验与覆盖摘要（B07）。

作用：让“审了什么、没审什么、哪些只能人工”随每份预审意见结构化可见，消除覆盖幻觉。
freeze_status 如实为 pending_finance_signoff（不伪造财务签批）。
"""
from __future__ import annotations

import os
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
CHECKLIST_PATH = Path(os.environ.get("OPENCLAIM_CHECKLIST_PATH") or (HERE / "policies" / "checklist_v1.yaml"))

VALID_AUTOM = {"hard_rule", "pending_q", "hint_only", "manual_only"}
_CACHE: dict = {}


def load_checklist(path: Path | None = None) -> dict:
    p = Path(path or CHECKLIST_PATH)
    mt = p.stat().st_mtime
    ent = _CACHE.get(str(p))
    if ent and ent[0] == mt:
        return ent[1]
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    dims = data.get("dimensions") or {}
    items = data.get("items") or []
    ids = [i.get("checklist_id") for i in items]
    if len(ids) != len(set(ids)):
        raise ValueError("审核要点清单 checklist_id 重复")
    for i in items:
        if i.get("dimension") not in dims:
            raise ValueError(f"非法维度：{i}")
        if i.get("automability") not in VALID_AUTOM:
            raise ValueError(f"非法可机判性：{i.get('checklist_id')}")
    data["_by_id"] = {i["checklist_id"]: i for i in items}
    _CACHE[str(p)] = (mt, data)
    return data


def coverage_summary(report: dict, policy_rules_applied: list[str], checklist_path: Path | None = None) -> dict:
    cl = load_checklist(checklist_path)
    r_refs = {i.get("rule") for i in (report.get("issues") or []) if i.get("rule") and i.get("rule") != "-"}
    executed = set(policy_rules_applied or []) | r_refs
    rows = []
    counts = {"covered_by_executed_rules": 0, "manual_only": 0, "not_triggered_for_claim": 0,
              "external_or_hint_unintegrated": 0}
    dim_counts: dict[str, dict] = {}
    for i in cl.get("items") or []:
        mapped = i.get("mapped_rules") or []
        hit = [m for m in mapped if m in executed]
        if i["automability"] == "manual_only":
            st = "manual_only"
            counts["manual_only"] += 1
        elif hit:
            st = "covered_by_executed_rules"
            counts["covered_by_executed_rules"] += 1
        elif mapped and i["automability"] in ("hard_rule", "pending_q"):
            # 规则已挂载但本单无对应费用形态触发
            st = "not_triggered_for_claim"
            counts["not_triggered_for_claim"] += 1
        else:
            st = "external_or_hint_unintegrated"
            counts["external_or_hint_unintegrated"] += 1
        dc = dim_counts.setdefault(i["dimension"], {"total": 0, "executed": 0, "manual_only": 0})
        dc["total"] += 1
        if st == "covered_by_executed_rules":
            dc["executed"] += 1
        if st == "manual_only":
            dc["manual_only"] += 1
        rows.append({"checklist_id": i["checklist_id"], "dimension": i["dimension"], "item": i["item"],
                     "automability": i["automability"], "status": st,
                     "uncovered_reason": i.get("uncovered_reason") or ""})
    total = len(rows)
    machine_pool = max(1, total - counts["manual_only"])
    summary = {
        "version": str(cl.get("version") or "1.0"),
        "freeze_status": cl.get("freeze_status"),
        "total_points": total,
        **counts,
        "machine_covered_ratio_of_non_manual": round(counts["covered_by_executed_rules"] / machine_pool, 3),
        "by_dimension": dim_counts,
        "note": "映射规则已执行的要点计入覆盖；本单未触发/外部接口未接入/人工-only 均如实分列，不以‘未告警’冒充已审",
    }
    return summary


def render_markdown(path_out: Path, checklist_path: Path | None = None) -> Path:
    cl = load_checklist(checklist_path)
    am_label = {"hard_rule": "硬规则裁决", "pending_q": "待决/人工核实", "hint_only": "仅提示（不改主建议）",
                "manual_only": "人工-only"}
    L = ["# 审核要点清单 v1（B07 共同源头台账）", "",
         f"> 状态：**{cl['freeze_status']}**（待财务负责人正式签批冻结；系统不伪造签批）。  ",
         f"> 版本：v{cl['version']}；机读源文件：`OPENCLAIM_CHECKLIST_PATH` 或 profile 内 checklist 文件。  ",
         "> 用途：作为规则映射、案例标注、golden 分层抽样与能力边界沟通的唯一台账。", "",
         "| 编号 | 维度 | 审核要点 | 判定层 | 可机判性 | 映射规则/政策 | 依据条款ID | 未覆盖原因与接口依赖 |",
         "|---|---|---|---|---|---|---|---|"]
    for i in cl["items"]:
        dep = "；".join(x for x in (i.get("uncovered_reason"), i.get("interface_dependency")) if x) or "—"
        L.append(f"| {i['checklist_id']} | {i['dimension']} {cl['dimensions'][i['dimension']]} | {i['item']} | "
                 f"{i['layer']} | {am_label[i['automability']]} | "
                 f"{', '.join(i.get('mapped_rules') or []) or '—'} | "
                 f"{', '.join(i.get('basis_clause_ids') or []) or '—'} | {dep} |")
    Path(path_out).write_text("\n".join(L) + "\n", encoding="utf-8")
    return Path(path_out)






