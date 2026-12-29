# -*- coding: utf-8 -*-
"""模型输出校验器（纯代码、无模型调用）。借鉴方案 v2 §4.7：校验器优先于置信度。

校验分级：
  硬拦截（任一 fail → 整体不通过，上层重试 1 次后仍失败则丢弃模型文字、仅保留确定性结论）：
    V1 JSON Schema 严格校验           → SCHEMA_INVALID
    V2 引用存在性（白名单子集）        → HALLUCINATED_REF
    V3 方向一致（仅数值/布尔约束）      → DIRECTION_CONFLICT
    V4 used_values 数值回验（容差 1e-6）→ NUM_MISMATCH
    V5 越权检查（qid 范围/禁改裁决字段） → OUT_OF_SCOPE
    V6 覆盖检查（逐 qid 恰好一次）      → INCOMPLETE
  观察期（默认 observe-only，绝不拦截）：
    V7 复述一致（自由文本事实要素一致性）→ OBSERVE_ONLY

边界纪律（吸取方案 v2 修订记录第 6 条）：
  - V3 只检查机器可判的数值/布尔约束，不假装能机检语义前提（如“是否真有客户陪同”）；
  - V4 只回验结构化 `used_values` 字段，不对自由文本 reason 里的所有数字做正则拦截（避免误杀历史案例金额）。
"""
from __future__ import annotations

import json
import math
import re

try:
    import jsonschema
except ImportError:  # pragma: no cover - optional dependency for verifier extras
    jsonschema = None

REF_RULE_RE = re.compile(r"\bR\d{1,2}\b")
REF_POLICY_RE = re.compile(r"POL-[A-Za-z0-9_-]+#[0-9A-Za-z.\-]+")
FORBIDDEN_DECISION_KEYS = {
    "recommendation", "risk_level", "confidence", "rules_verdict", "verdict_final",
    "decision", "approval_decision", "final_decision",
}


class VerifierError(ValueError):
    """硬校验失败，code 字段为机器可读失败码。"""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _rec(code: str, status: str, detail: str = "", level: str = "hard") -> dict:
    return {"code": code, "status": status, "level": level, "detail": detail[:240]}


def verify_used_values(used_values: dict | None, expected_values: dict | None, tol: float = 1e-6) -> tuple[bool, str]:
    """V4 数值回验：模型回填的每个 used_values 字段必须存在于 expected_values 且数值相等。

    规则：
      - 只允许回填 expected_values 中声明过的字段（多填未提供字段视为编造 → 失败）；
      - 布尔与数值严格区分（True 不等于 1）；
      - 数值容差默认 1e-6。
    """
    expected_values = expected_values or {}
    if not isinstance(used_values, dict):
        return False, "used_values 不是对象"
    for k, v in used_values.items():
        if k not in expected_values or expected_values[k] is None:
            return False, f"used_values 引用了未提供或为空的事实字段：{k}"
        ev = expected_values[k]
        if isinstance(ev, bool) or isinstance(v, bool):
            if bool(ev) != bool(v) or type(ev) is not type(v):
                return False, f"{k} 布尔值不一致：{v!r} != {ev!r}"
            continue
        try:
            fv, fe = float(v), float(ev)
        except (TypeError, ValueError):
            if str(v) != str(ev):
                return False, f"{k} 非数值且文本不一致：{v!r} != {ev!r}"
            continue
        if math.isnan(fv) or math.isnan(fe) or abs(fv - fe) > tol:
            return False, f"{k} 数值不一致：{fv} != {fe}"
    return True, ""


# ---------------- 模式 A：当前整单文书契约 {analyze, advisory_notes} ----------------

def check_text_agent_output(raw: dict, schema: dict, allowed_rule_refs: set,
                            allowed_policy_refs: set, expected_values: dict | None = None) -> tuple[bool, list[dict]]:
    """对当前 analyze + advisory_notes 输出执行校验，返回 (ok, results)。

    校验顺序不提前中断，便于一次返回全部失败原因供重试提示与审计留痕。
    results 内 code 字段格式：`V1(SCHEMA_INVALID)` 等（既保留 V 编号又带方案 2 失败码）。
    """
    results: list[dict] = []
    ok_all = True

    def fail(vid: str, code: str, detail: str):
        nonlocal ok_all
        ok_all = False
        results.append(_rec(f"{vid}:{code}", "fail", detail))

    def passed(vid: str, code: str, detail: str = ""):
        results.append(_rec(f"{vid}:{code}", "pass", detail))

    if jsonschema is None:
        results.append(_rec("V1:SCHEMA_CHECK", "skipped", "jsonschema 未安装，跳过 Schema 校验"))
        return False, results

    # V5 越权：原始响应若含裁决字段或 qid 外键（除允许的兼容中文字段外）→ 检查归一化后是否仍残留
    raw_extra = []
    if isinstance(raw, dict):
        for k in raw:
            if k in FORBIDDEN_DECISION_KEYS or (k not in schema.get("properties", {})
                                                and k not in ("事由分析", "补正建议", "__usage")):
                raw_extra.append(k)
        leaked = [k for k in raw if k in FORBIDDEN_DECISION_KEYS and k in schema.get("properties", {})]
        if leaked:
            fail("V5", "OUT_OF_SCOPE", f"输出包含被禁裁决字段：{leaked}")

    # V1 Schema（先校验原始结构中非兼容键或长度；调用方已做兼容键归一化时再复核）
    try:
        jsonschema.validate(raw, schema)
        passed("V1", "SCHEMA_VALID")
    except jsonschema.ValidationError as e:
        fail("V1", "SCHEMA_INVALID", e.message)

    # V2 引用存在性
    text = str(raw.get("analyze") or "") + "\n" + "\n".join(str(x) for x in (raw.get("advisory_notes") or []))
    bad_rules = sorted({r for r in REF_RULE_RE.findall(text) if r not in (allowed_rule_refs or set())})
    bad_pols = sorted({p for p in REF_POLICY_RE.findall(text) if p not in (allowed_policy_refs or set())})
    if bad_rules or bad_pols:
        fail("V2", "HALLUCINATED_REF", f"引用了本次未提供的规则/政策编号：{bad_rules + bad_pols}")
    else:
        passed("V2", "REF_VERIFIED", f"校验引用 {len(REF_RULE_RE.findall(text)) + len(REF_POLICY_RE.findall(text))} 处")

    # V3 方向一致：当前模型不输出逐项 verdict，不做语义假装机检
    results.append(_rec("V3:DIRECTION_CHECK", "skipped", "文书契约不输出逐项 verdict，V3 留待待决问题契约启用"))

    # V4 数值回验：若模型附带 used_values 则严格校验；纯文本未声明则明确记录 skipped 不误杀
    if isinstance(raw, dict) and isinstance(raw.get("used_values"), dict):
        ok4, m4 = verify_used_values(raw.get("used_values"), expected_values)
        if ok4:
            passed("V4", "VALUES_VERIFIED")
        else:
            fail("V4", "NUM_MISMATCH", m4)
    else:
        results.append(_rec("V4:NUM_CHECK", "skipped", "纯文本契约未声明 used_values，不对自由文本数字做正则拦截"))

    if raw_extra and not any(r["code"].startswith("V5") and r["status"] == "fail" for r in results):
        passed("V5", "SCOPE_GUARD", f"归一化已隔离 {len(raw_extra)} 个非白名单键（不进入 findings）")
    elif not any(r["code"].startswith("V5") for r in results):
        passed("V5", "SCOPE_GUARD", "仅含允许的参考文字字段，不含裁决字段")

    # V6 覆盖：analyze 非空（长度合规由 V1 保证）
    if not str(raw.get("analyze") or "").strip():
        fail("V6", "INCOMPLETE", "analyze 为空，未完成事由分析")
    else:
        passed("V6", "COVERAGE_OK")

    # V7 复述一致（observe-only，默认绝不拦截）
    results.append(_rec("V7:PARAPHRASE", "observe", "观察项：自由文本复述一致性仅留痕不拦截", level="observe-only"))
    return ok_all, results


# ---------------- 模式 B：待决问题逐题契约 {answers:[{qid,...}]}（供 B09 启用，先行提供并单测） ----------------

_ANSWERS_ITEM_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["qid", "verdict", "value", "clause_ids", "used_values", "reason"],
    "properties": {
        "qid": {"type": "string", "minLength": 1},
        "verdict": {"enum": ["pass", "fail", "uncertain"]},
        "value": {"type": ["string", "number", "null"]},
        "evidence_text": {"type": "string", "maxLength": 200},
        "clause_ids": {"type": "array", "items": {"type": "string"}},
        "case_ids": {"type": "array", "items": {"type": "string"}},
        "used_values": {"type": "object"},
        "reason": {"type": "string", "maxLength": 600},
    },
}

_ANSWERS_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["answers"],
    "properties": {"answers": {"type": "array", "items": _ANSWERS_ITEM_SCHEMA}},
}


def answers_json_schema() -> dict:
    """返回对外 JSON Schema（供 OpenAI response_format json_schema 下发）。"""
    return dict(_ANSWERS_SCHEMA)


def check_answers_output(raw: dict, pending_questions: list, allowed_clause_ids: set,
                         allowed_case_ids: set | None = None, expected_values: dict | None = None,
                         value_constraints: dict | None = None) -> tuple[bool, list[dict]]:
    """校验逐题待决回答。

    pending_questions: [{"qid": ..., "question": ...}]
    value_constraints: {qid: {"field": "over_biz_cap", "must_be_false_for_pass": True}} 形式的机器可判约束描述。
    """
    results = []
    ok_all = True

    def fail(vid, code, detail):
        nonlocal ok_all
        ok_all = False
        results.append(_rec(f"{vid}:{code}", "fail", detail))

    def passed(vid, code, detail=""):
        results.append(_rec(f"{vid}:{code}", "pass", detail))

    if jsonschema is None:
        results.append(_rec("V1:SCHEMA_CHECK", "skipped", "jsonschema 未安装，跳过 Schema 校验"))
        return False, results

    try:
        jsonschema.validate(raw, _ANSWERS_SCHEMA)
        passed("V1", "SCHEMA_VALID")
    except jsonschema.ValidationError as e:
        fail("V1", "SCHEMA_INVALID", e.message)
        return False, results

    ans = raw.get("answers") or []
    qids_given = [q["qid"] for q in (pending_questions or [])]
    qids_out = [a.get("qid") for a in ans]

    # V2 引用白名单
    bad_c = sorted({c for a in ans for c in (a.get("clause_ids") or []) if c not in (allowed_clause_ids or set())})
    bad_case = sorted({c for a in ans for c in (a.get("case_ids") or [])
                       if c not in (allowed_case_ids or set())})
    if bad_c or bad_case:
        fail("V2", "HALLUCINATED_REF", f"引用不在检索白名单内：{bad_c + bad_case}")
    else:
        passed("V2", "REF_VERIFIED")

    # V5 越权：qid 必须在给定待决列表内；不允许顶层裁决字段
    extra_top = [k for k in raw if k not in ("answers",)]
    out_of_qids = [q for q in qids_out if q not in qids_given]
    if extra_top or out_of_qids or any(k in a for a in ans for k in FORBIDDEN_DECISION_KEYS):
        fail("V5", "OUT_OF_SCOPE", f"越权字段 {extra_top} 或超出待决范围的 qid {out_of_qids}")
    else:
        passed("V5", "SCOPE_GUARD")

    # V6 覆盖：每个给定 qid 恰好出现一次（含漏答与重复答）
    missing_q = [q for q in qids_given if qids_out.count(q) != 1]
    if len(ans) != len(qids_given) or missing_q or len(qids_out) != len(set(qids_out)):
        bad_cnt = {q: qids_out.count(q) for q in set(qids_given + qids_out) if qids_out.count(q) != 1}
        fail("V6", "INCOMPLETE", f"待决问题未恰好各答一次：{bad_cnt}")
    else:
        passed("V6", "COVERAGE_OK")

    # V4 used_values 回验（answers 模式强制要求每个 qid 声明 used_values 以支撑数值回验）
    v4_bad = []
    for a in ans:
        ok4, m4 = verify_used_values(a.get("used_values"), expected_values)
        if not ok4:
            v4_bad.append(f"{a.get('qid')}: {m4}")
    if v4_bad:
        fail("V4", "NUM_MISMATCH", "；".join(v4_bad))
    else:
        passed("V4", "VALUES_VERIFIED")

    # V3 数值/布尔方向一致（仅校验明确声明的机器可判约束）
    v3_bad = []
    for a in ans:
        vc = (value_constraints or {}).get(a.get("qid")) or {}
        fld = vc.get("field")
        if fld and fld in (expected_values or {}):
            fv = expected_values[fld]
            if a["verdict"] == "pass" and vc.get("pass_requires_false") and fv is True:
                v3_bad.append(f"{a['qid']} 在 {fld}=true 时判 pass（方向矛盾）")
            if a["verdict"] == "pass" and vc.get("pass_requires_true") and fv is False:
                v3_bad.append(f"{a['qid']} 在 {fld}=false 时判 pass（方向矛盾）")
    if v3_bad:
        fail("V3", "DIRECTION_CONFLICT", "；".join(v3_bad))
    elif value_constraints:
        passed("V3", "DIRECTION_OK")
    else:
        results.append(_rec("V3:DIRECTION_CHECK", "skipped", "未声明数值约束，V3 未启用"))

    results.append(_rec("V7:PARAPHRASE", "observe", "观察项：只记录不拦截", level="observe-only"))
    return ok_all, results


def main() -> int:
    """CLI：从 stdin 读取模型 JSON 输出，按 profile 政策集/R1–R10 白名单做 V1–V6 校验并输出 JSON。

    供 b-harness/agent.mjs（B 路径 Node 侧）直接复用同一套 Python 校验规则，避免两套口径漂移。
    """
    import sys
    try:
        raw = json.loads(sys.stdin.read() or "{}")
        from . import policy_engine
        ps = policy_engine.load_policy_set()
        allowed_pol = {r["id"] for r in ps.get("rules") or []}
        allowed_rule = {f"R{i}" for i in range(1, 11)}
        ok, results = check_text_agent_output(
            raw,
            {"type": "object", "additionalProperties": False,
             "required": ["analyze", "advisory_notes"],
             "properties": {"analyze": {"type": "string"}, "advisory_notes": {"type": "array"}}},
            allowed_rule, allowed_pol)
        sys.stdout.write(json.dumps({"ok": ok, "results": results}, ensure_ascii=False) + "\n")
        return 0 if ok else 1
    except Exception as e:  # noqa: BLE001
        sys.stdout.write(json.dumps({"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"},
                                    ensure_ascii=False) + "\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

