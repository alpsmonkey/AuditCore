# -*- coding: utf-8 -*-
"""本地案例库与 candidate → approved → retired 质检回流（B11）。

- 存储：追加式 JSONL 事件日志（create / status 事件按 case_id 归并最新状态），默认 `OPENCLAIM_CASES_STORE` 或包内 `cases/cases.jsonl`；
- 质检纪律：所有 UI 人工采纳/改判一律先落 candidate；只有人工复核 approve 后才进入检索候选池；
- 下架纪律：approved 案例若关联 clause_ids 已全部失效/不存在，自动转 retired 且检索实时过滤；
- 隐私边界：不存完整 20 位票号；事由摘要经 redact.sanitize_for_llm 脱敏（保留公司名与业务金额）；
  模型检索只返回脱敏后的结论尺度与理由摘要，不暴露原单据票号。
"""
from __future__ import annotations

import hashlib
import json
import math
import threading
import time
import uuid
from collections import Counter
import os
from pathlib import Path

from . import clause_retriever
from . import facts as _facts
from . import rules_dsl  # noqa: F401（保持包依赖显式）

HERE = Path(__file__).resolve().parent
DEFAULT_STORE = Path(os.environ.get("OPENCLAIM_CASES_STORE") or (HERE / "cases" / "cases.jsonl"))
_LOCK = threading.RLock()

VALID_VERDICT = {"pass", "supplement", "return"}
VALID_STATUS = {"candidate", "approved", "retired"}
BANDS = ((0, 100), (100, 500), (500, 2000), (2000, 10000), (10000, float("inf")))


def _amount_band(amount: float | None) -> int | None:
    if amount is None:
        return None
    for idx, (lo, hi) in enumerate(BANDS):
        if lo <= amount < hi:
            return idx
    return None


def _sanitize_text(s: str, applicant: str = "", limit: int = 240) -> str:
    t = str(s or "")
    try:
        import redact
        t, _ = redact.sanitize_for_llm(t, extra_names=[applicant] if applicant else ())
    except Exception:  # noqa: BLE001
        pass
    t = " ".join(t.split())
    return t[: max(0, limit - 1)] + ("…" if len(t) > limit else "")


def derive_basis(report: dict, opinion: dict | None, clauses_path=None) -> tuple[list[str], list[str]]:
    """从报告/预审意见中非通过项推导默认关联条款 clause_ids 与规则依据 basis_refs。"""
    clause_ids: list[str] = []
    basis_refs: list[str] = []
    pol_refs = set()
    for i in (report.get("issues") or []):
        lv = i.get("level")
        r = i.get("rule")
        if r and r != "-" and lv in ("blocking", "warning"):
            basis_refs.append(r)
    for f in ((opinion or {}).get("findings") or []):
        if f.get("result") in ("fail", "warn", "unknown"):
            if f.get("policy_ref"):
                pol_refs.add(f["policy_ref"])
                if f["policy_ref"] not in basis_refs:
                    basis_refs.append(f["policy_ref"])   # 政策规则编号本身即为可核查依据（含本地提示集/自定义规则）
            if f.get("rule_ref") and f["rule_ref"] not in basis_refs:
                basis_refs.append(f["rule_ref"])
            for cid in f.get("clause_ids") or []:
                if clause_retriever.get_clause(cid, clauses_path) and cid not in clause_ids:
                    clause_ids.append(cid)
    if pol_refs:
        for c in clause_retriever.all_clauses(clauses_path):
            if pol_refs.intersection(c.get("policy_refs") or []):
                cid = c["clause_id"]
                if cid not in clause_ids:
                    clause_ids.append(cid)
    return clause_ids[:8], basis_refs[:8]


class CaseLibrary:
    def __init__(self, path: Path | None = None, active_checker=None, clauses_path=None):
        import os
        self.path = Path(path or os.environ.get("OPENCLAIM_CASES_STORE") or DEFAULT_STORE)
        self.clauses_path = clauses_path
        self._active_checker = active_checker  # fn(clause_id, case_or_biz_date) -> bool

    def _iter_events(self) -> list[dict]:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                e = json.loads(line)
                if isinstance(e, dict) and e.get("case_id") and e.get("event"):
                    out.append(e)
            except Exception:  # noqa: BLE001 — 坏行跳过不影响其它案例
                continue
        return out

    def _append_event(self, ev: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n"
        with _LOCK:
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()

    def _materialize(self) -> dict[str, dict]:
        cases: dict[str, dict] = {}
        for e in self._iter_events():
            cid = e["case_id"]
            if e["event"] == "create":
                d = dict(e.get("data") or {})
                d["case_id"] = cid
                d.setdefault("qc_status", "candidate")
                d["history"] = [{"at": e.get("at"), "to": d["qc_status"], "by": d.get("created_by"),
                                 "note": "创建候选案例"}]
                cases[cid] = d
            elif e["event"] == "status" and cid in cases:
                c = cases[cid]
                c["qc_status"] = e.get("qc_status")
                c["reviewer"] = e.get("reviewer")
                c["reviewed_at"] = e.get("at")
                if e.get("sod_mode"):
                    c["sod_mode"] = e.get("sod_mode")
                if e.get("reason"):
                    c["retire_reason"] = e.get("reason")
                c["reviewer_confirmed"] = (c["qc_status"] == "approved")
                c["history"].append({"at": e.get("at"), "to": c["qc_status"],
                                     "by": e.get("reviewer"), "note": e.get("reason") or ""})
        return cases

    def get(self, case_id: str) -> dict | None:
        return self._materialize().get(case_id)

    def list_cases(self, status: str | None = None, limit: int = 100) -> list[dict]:
        vals = sorted(self._materialize().values(), key=lambda x: x.get("created_at", ""), reverse=True)
        if status and status != "all":
            vals = [c for c in vals if c.get("qc_status") == status]
        return vals[:max(1, min(1000, int(limit or 100)))]

    def _clause_ok(self, cid: str, biz_date: str | None) -> bool:
        if self._active_checker is not None:
            return bool(self._active_checker(cid, biz_date))
        return clause_retriever.is_clause_active(cid, biz_date)

    def add_candidate(self, report: dict, facts: dict, opinion: dict | None, *,
                      verdict_label: str, action_type: str, reason_summary: str = "",
                      clause_ids: list | None = None, basis_refs: list | None = None,
                      qid: str | None = None, source: str = "human_ui",
                      created_by: str | None = None) -> dict:
        vmap = {"建议通过": "pass", "通过": "pass", "需补正": "supplement", "补正": "supplement",
                "建议退回": "return", "退回": "return"}
        vl = vmap.get(verdict_label, verdict_label)
        amap = {"采纳": "adopt", "采纳预审建议": "adopt", "改判": "override"}
        at = amap.get(action_type, action_type)
        if vl not in VALID_VERDICT:
            raise ValueError(f"人工结论 verdict_label 无效：{verdict_label}（应为 pass/supplement/return）")
        if at not in ("adopt", "override"):
            raise ValueError(f"动作 action_type 无效：{action_type}")
        if at == "override" and not str(reason_summary or "").strip():
            raise ValueError("改判必须填写一句改判理由")

        applicant = report.get("applicant") or ""
        clean_reason = _sanitize_text(reason_summary, applicant, 240)
        if not clean_reason:
            clean_reason = "采纳系统预审建议（未填写补充说明）" if at == "adopt" else "人工改判"

        rows = report.get("detailRows") or []
        fee_types = sorted({str(r.get("feeType") or "") for r in rows if r.get("feeType")})[:5]
        facts = facts or {}
        amt = facts.get("applySum") or report.get("amount") or 0
        hd = facts.get("maxHappenDate") or (report.get("docCreateTime") or "")[:10] or None
        sig = facts.get("signals") or {}
        flags = []
        for k, label in (("has_sequential_invoices", "sequential"), ("split_candidate", "split_suspect"),
                         ("same_content_duplicate_file", "dup_file")):
            if sig.get(k):
                flags.append(label)
        if (facts.get("xml_remark_issue_count") if "xml_remark_issue_count" in facts else sig.get("xml_remark_issue_count")):
            flags.append("remark_hint")

        def_cids, def_refs = derive_basis(report, opinion, clauses_path=self.clauses_path)
        cids = list(dict.fromkeys(clause_ids)) if clause_ids is not None else def_cids
        for cid in cids:
            if not clause_retriever.get_clause(cid, self.clauses_path):
                raise ValueError(f"关联条款 ID 不存在：{cid}")
        refs = list(dict.fromkeys(basis_refs)) if basis_refs is not None else def_refs

        from . import actor as _actor_mod
        creator, creator_src = _actor_mod.resolve_actor_name(created_by)
        case_id = "CASE-" + time.strftime("%Y%m%d") + "-" + uuid.uuid4().hex[:8].upper()
        data = {
            "created_by": creator,
            "created_by_source": creator_src,
            "fee_types": fee_types,
            "amount": round(float(amt or 0), 2),
            "amount_band": _amount_band(float(amt or 0)),
            "reception_grade": facts.get("receptionGrade"),
            "headcount": facts.get("effective_headcount") or facts.get("headcount"),
            "biz_date": str(hd)[:10] if hd else None,
            "flags": flags,
            "policy_version": str(((opinion or {}).get("policy_set") or {}).get("version") or ""),
            "verdict_label": vl,
            "action_type": at,
            "opinion_recommendation": (opinion or {}).get("recommendation"),
            "reason_summary": clean_reason,
            "clause_ids": cids[:10],
            "basis_refs": refs[:10],
            "qid": qid,
            "source": source,
            "trace_id": ((opinion or {}).get("audit_trail") or {}).get("trace_id"),
            "claim_key": hashlib.sha256(str(report.get("fdId") or "").encode()).hexdigest()[:12],
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "qc_status": "candidate",
        }
        with _LOCK:
            self._append_event({"event": "create", "case_id": case_id,
                                "at": data["created_at"], "data": data})
        return self.get(case_id)

    def transition(self, case_id: str, target_status: str, reviewer: str | None = None,
                   reason: str = "") -> dict:
        from . import actor as _actor_mod
        if reviewer is None or _actor_mod.is_placeholder(reviewer):
            if reviewer in ("system_clause_guard", "system_migration"):
                reviewer_name, reviewer_src = reviewer, "system_rule"
            else:
                reviewer_name, reviewer_src = _actor_mod.resolve_actor_name(None)
        else:
            reviewer_name, reviewer_src = _actor_mod.resolve_actor_name(reviewer)
        if target_status not in VALID_STATUS:
            raise ValueError(f"非法状态 {target_status}")
        with _LOCK:
            cur = self.get(case_id)
            if not cur:
                raise LookupError(f"案例不存在：{case_id}")
            if cur["qc_status"] == target_status:
                return cur
            if cur["qc_status"] == "retired":
                raise ValueError("retired 案例为终态留档，不可重新启用（请新建案例）")
            if target_status == "approved":
                if not cur.get("clause_ids") and not cur.get("basis_refs"):
                    raise ValueError("案例缺少依据（clause_ids 与 basis_refs 均为空），不得质检通过")
                bad = [c for c in cur.get("clause_ids") or [] if not clause_retriever.get_clause(c, self.clauses_path)]
                if bad:
                    raise ValueError(f"案例关联的条款已不存在：{bad}")
                # 若依赖过期条款（当前 effective_to 已过期）不允许 approve
                expired = [c for c in cur.get("clause_ids") or []
                           if (clause_retriever.get_clause(c, self.clauses_path) or {}).get("effective_to")]
                if expired:
                    raise ValueError(f"案例关联条款已设置失效日期，不可入库为 approved：{expired}")
            if target_status == "approved":
                cb = cur.get("created_by")
                sod_mode = ("creator_unrecorded" if not cb else
                            ("dual_control" if not _actor_mod.same_actor(cb, reviewer_name) else "self_review"))
            else:
                sod_mode = "retire"
            ev = {"event": "status", "case_id": case_id, "qc_status": target_status,
                  "at": time.strftime("%Y-%m-%d %H:%M:%S"), "reviewer": reviewer_name[:40],
                  "reviewer_source": reviewer_src, "sod_mode": sod_mode,
                  "reason": str(reason or "")[:120]}
            self._append_event(ev)
        return self.get(case_id)

    def approve(self, case_id: str, reviewer: str | None = None, reason: str = "人工质检通过") -> dict:
        return self.transition(case_id, "approved", reviewer=reviewer, reason=reason)

    def retire(self, case_id: str, reason: str = "人工停用", reviewer: str | None = None) -> dict:
        return self.transition(case_id, "retired", reviewer=reviewer, reason=reason)

    def sweep_inactive_clauses(self) -> int:
        """将 approved 且所有关联条款已失效（或非空且全部失效）的案例自动置 retired。返回下架数量。"""
        n = 0
        with _LOCK:
            for c in self.list_cases(status="approved", limit=1000):
                cids = c.get("clause_ids") or []
                if not cids:
                    continue
                active = [self._clause_ok(cid, c.get("biz_date")) for cid in cids]
                if not any(active):
                    self.transition(c["case_id"], "retired", reviewer="system_clause_guard",
                                    reason="关联制度条款已失效，自动下架")
                    n += 1
        return n

    def search_similar(self, report: dict, facts: dict | None = None, qid: str | None = None,
                       query: str = "", top_k: int = 3, min_score: float = 4.2,
                       policy_version: str | None = None) -> list[dict]:
        """检索 approved 且依据条款仍有效的高相似案例；候选与低相似案例一律不返回。"""
        facts = facts or {}
        rows = report.get("detailRows") or []
        q_fts = {str(r.get("feeType") or "") for r in rows if r.get("feeType")}
        q_amt = facts.get("applySum") or report.get("amount") or 0
        q_band = _amount_band(float(q_amt or 0))
        q_grade = facts.get("receptionGrade")
        biz_d = facts.get("maxHappenDate") or (report.get("docCreateTime") or "")[:10] or None
        sig = facts.get("signals") or {}
        q_flags = {k for k, f in (("sequential", sig.get("has_sequential_invoices")),
                                  ("split_suspect", sig.get("split_candidate")),
                                  ("dup_file", sig.get("same_content_duplicate_file"))) if f}
        q_text = _sanitize_text(query or report.get("reason") or "", report.get("applicant") or "", 200)

        from . import clause_retriever as cr
        q_toks = Counter(cr.tokenize(q_text, expand=True))

        out = []
        for c in self.list_cases(status="approved", limit=1000):
            # 实时下架检查：只要关联条款仍存在失效项（非空且全部失效）则跳过
            cids = c.get("clause_ids") or []
            if cids and not any(self._clause_ok(cid, biz_d) for cid in cids):
                continue
            c_fts = set(c.get("fee_types") or [])
            common = q_fts & c_fts
            same_qid = bool(qid and c.get("qid") == qid)
            # 最低结构相关性：同费用类型交集，或命中同一待决问题 qid（宁缺毋滥）
            if not common and not same_qid:
                continue
            score = 0.0
            matched = []
            if common:
                jac = len(common) / max(1, len(q_fts | c_fts))
                s_fee = round(4.0 * jac, 3)
                score += s_fee
                matched.append("同费用类型")
            if same_qid:
                score += 2.5
                matched.append("同一待决问题类型")
            if q_grade and c.get("reception_grade") and q_grade == c.get("reception_grade"):
                score += 1.5
                matched.append(f"同接待级别{q_grade}")
            cb = c.get("amount_band")
            if q_band is not None and cb is not None:
                if q_band == cb:
                    score += 1.5
                    matched.append("同金额档")
                elif abs(q_band - cb) == 1:
                    score += 0.7
            shared_flags = q_flags & set(c.get("flags") or [])
            if shared_flags:
                score += min(2.0, 0.8 * len(shared_flags))
            pv = policy_version or ""
            if pv and str(c.get("policy_version")) == str(pv):
                score += 0.5
            # 文本相似（BM25 简化余弦权重）
            c_toks = Counter(cr.tokenize((c.get("reason_summary") or "") + " " + " ".join(c.get("fee_types") or []), expand=True))
            overlap = sum(min(cnt, c_toks.get(t, 0)) for t, cnt in q_toks.items() if t in c_toks)
            denom = math.sqrt(max(1, sum(q_toks.values())) * max(1, sum(c_toks.values())))
            text_sim = min(1.0, overlap / denom)
            score += round(2.5 * text_sim, 3)
            if score >= float(min_score):
                out.append((score, {
                    "case_id": c["case_id"], "qc_status": "approved",
                    "verdict_label": c["verdict_label"], "action_type": c.get("action_type"),
                    "reason_summary": c.get("reason_summary") or "",
                    "clause_ids": c.get("clause_ids") or [],
                    "basis_refs": c.get("basis_refs") or [],
                    "fee_types": c.get("fee_types") or [],
                    "policy_version": c.get("policy_version"),
                    "score": round(score, 3), "matched_features": matched,
                    "similarity_note": "历史人工尺度参照（已经质检 approved），不替代当前制度硬规则与人工终审",
                }))
        out.sort(key=lambda x: (-x[0], x[1]["case_id"]))
        return [x[1] for x in out[:max(1, min(10, int(top_k or 3)))]]







