# -*- coding: utf-8 -*-
"""L1 非结构化字段抽取与归一化（B08）：正则/原生字段优先 + 可选模型语义兜底。

核心纪律：
- 抽取不做报销判断（只产字段值与 provenance）；
- 每条 provenance 含 {value, source, confidence, evidence, span}；对 regex/llm_extract 来源，
  `evidence` 必须是原文（reason / docSubject）的连续子串，span 为该子串在原文字段中的起止位置；
- 区分「总人数」与「仅来宾人数」：仅识别到“客户3人来访”而无总人数时，headcount 置低置信（<0.85），
  上层人均规则按 requires/degraded 转人工确认总人数，绝不拿 3 人直接硬除造成人均虚高；
- 模型兜底结果同样强制 evidence ∈ reason 原文子串、且数值型字段值必须出现在 evidence 中，缓存命中亦重验；
- 模型兜底通过注入回调 `llm_fallback` 执行（本模块不自行发起网络请求），默认关闭时纯本地零外发。
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

EXTRACTOR_VERSION = "l1-v1-profile"

PURPOSE_ENUMS = ("商务宴请", "员工聚餐", "客户来访接待", "短途当天往返", "一般差旅")

# (pattern, value_group, confidence)
_TOTAL_HC_PATTERNS = (
    (re.compile(r"(?:总人数|实际用餐人数|用餐人数|就餐人数|招待人数|接待总人数|人数)\s*(?:共|合计|为|是|[:：])?\s*(\d{1,3})\s*(?:人|位)"), 0.96),
    (re.compile(r"(?:共|合计|总共)\s*(?:有)?\s*(\d{1,3})\s*(?:人|位)"), 0.95),
    (re.compile(r"(\d{1,3})\s*(?:人|位)\s*(?:一起|共同)?(?:用餐|就餐|吃饭|参加|出席|宴请)"), 0.92),
)
_GUEST_HC_RE = re.compile(r"(?:客户|来宾|客人|宾客|外宾)\s*(\d{1,3})\s*(?:人|位)|(\d{1,3})\s*(?:人|位)\s*(?:客户|来宾|客人)")
_COMP_HC_RE = re.compile(r"(?:我方|公司|陪同)\s*(\d{1,3})\s*(?:人|位)(?:\s*陪同)?|(\d{1,3})\s*人(?:陪同|陪餐)")
_GUEST_BARE_RE = re.compile(r"(?<![\d年月份日.])(\d{1,3})\s*(?:人|位)(?![\d元天次张])")

_GRADE_PATTERNS = (
    ("A", re.compile(r"贵宾接待|贵宾客户|(?<![A-Za-z])A\s*类(?![A-Za-z])")),
    ("B", re.compile(r"高级接待|重要客户接待|(?<![A-Za-z])B\s*类(?![A-Za-z])")),
    ("C", re.compile(r"业务接待|(?<![A-Za-z])C\s*类(?![A-Za-z])")),
    ("D", re.compile(r"普通接待|(?<![A-Za-z])D\s*类(?![A-Za-z])")),
)

_PURPOSE_PATTERNS = (
    ("员工聚餐", re.compile(r"员工聚餐|部门聚餐|团队聚餐|团建聚餐")),
    ("短途当天往返", re.compile(r"短途出差|当天返回|当日往返")),
    ("一般差旅", re.compile(r"出差|差旅")),
    ("客户来访接待", re.compile(r"来访|来司交流|来厂考察")),
    ("商务宴请", re.compile(r"商务宴请|商务洽谈|业务洽谈")),
)

_COMPANION_RE = re.compile(r"(?:陪同人|陪同人员|陪餐人员|我方陪同|陪同领导)\s*[:：为是]?\s*([^，。；;\n]{1,25})")


def _num_int(v, lo=1, hi=200) -> int | None:
    try:
        if v is None or str(v).strip() == "":
            return None
        f = float(str(v).replace(",", "").strip())
        if f.is_integer() and lo <= int(f) <= hi:
            return int(f)
    except (TypeError, ValueError):
        pass
    return None


def _prov(value, source, confidence, evidence, text: str | None = None, field: str = "reason") -> dict:
    span = None
    if text is not None and evidence:
        pos = text.find(evidence)
        if pos >= 0:
            span = [pos, pos + len(evidence)]
    return {"value": value, "source": source, "confidence": round(float(confidence), 3),
            "evidence": str(evidence or "")[:200], "span": span, "source_field": field}


def validate_provenance(field_name: str, prov: dict, source_text: str) -> bool:
    """统一证据子串与值一致性校验（正则、LLM 直出、缓存回放都走同一关）。"""
    if not isinstance(prov, dict):
        return False
    ev = prov.get("evidence") or ""
    val = prov.get("value")
    src = prov.get("source")
    conf = prov.get("confidence")
    if not isinstance(conf, (int, float)) or not (0.0 <= float(conf) <= 1.0):
        return False
    if val is None:
        return True
    if src == "claim_form":
        return True          # 单据原生字段直接取值，无自然语言 span 要求
    if not source_text or not ev or ev not in source_text:
        return False
    if field_name == "headcount":
        n = _num_int(val)
        if n is None:
            return False
        if src == "reason_regex_sum":
            # 求和来源（来宾数+陪同数）：evidence 为覆盖两段的连续原文切片，其中人/位前数字之和须等于 val
            nums = [int(x) for x in re.findall(r"(\d{1,3})\s*(?:人|位)", ev)]
            return len(nums) >= 2 and n in (sum(nums), nums[0] + nums[-1])
        if str(n) not in ev.replace(" ", ""):
            return False
        # 防把“3天”里的 3 当人（evidence 中该数字后应出现人/位语境）
        if not re.search(re.escape(str(n)) + r"\s*(?:人|位)", ev):
            return False
    if field_name == "reception_grade" and val not in ("A", "B", "C", "D"):
        return False
    if field_name == 'purpose_enum' and val not in PURPOSE_ENUMS:
        return False
    return True


def _first_match(patterns, text):
    for item in patterns or ():
        pat = item
        if isinstance(item, tuple):
            for candidate in item:
                if hasattr(candidate, 'search'):
                    pat = candidate
                    break
        if hasattr(pat, 'search'):
            m = pat.search(text)
            if m:
                return m
    return None


def _patterns_from_config(raw, fallback):
    if raw is None:
        return fallback
    out = []
    for item in raw:
        if isinstance(item, dict):
            pat = re.compile(str(item.get('pattern') or ''))
            conf = float(item.get('confidence') or 0.85)
            val = item.get('value')
            out.append((val, pat) if val is not None else (pat, conf))
        elif isinstance(item, tuple):
            out.append(item)
        else:
            out.append((re.compile(str(item)), 0.85))
    return tuple(out)


def _default_profile():
    return {
        'purpose_enums': tuple(PURPOSE_ENUMS),
        'patterns': {
            'total_headcount': _TOTAL_HC_PATTERNS,
            'guest_headcount': (_GUEST_HC_RE,),
            'companion_headcount': (_COMP_HC_RE,),
            'guest_bare_headcount': (_GUEST_BARE_RE,),
            'reception_grade': _GRADE_PATTERNS,
            'purpose_enum': _PURPOSE_PATTERNS,
            'companion': (_COMPANION_RE,),
        },
    }


def _extract_from_reason(reason: str) -> dict:
    return _extract_from_reason_profile(reason, _default_profile())


def _extract_from_reason_profile(reason: str, profile: dict | None = None) -> dict:
    profile = profile or _default_profile()
    purpose_enums = tuple(profile.get('purpose_enums') or PURPOSE_ENUMS)
    patterns = profile.get('patterns') or {}
    total_patterns = _patterns_from_config(patterns.get('total_headcount'), _TOTAL_HC_PATTERNS)
    guest_patterns = _patterns_from_config(patterns.get('guest_headcount'), (_GUEST_HC_RE,))
    comp_patterns = _patterns_from_config(patterns.get('companion_headcount'), (_COMP_HC_RE,))
    guest_bare_patterns = _patterns_from_config(patterns.get('guest_bare_headcount'), (_GUEST_BARE_RE,))
    grade_patterns = _patterns_from_config(patterns.get('reception_grade'), _GRADE_PATTERNS)
    purpose_patterns = _patterns_from_config(patterns.get('purpose_enum'), _PURPOSE_PATTERNS)
    companion_patterns = _patterns_from_config(patterns.get('companion'), (_COMPANION_RE,))
    out: dict[str, dict] = {}
    if not reason:
        return out

    # 1) 总人数（最高优先级：明确总量表达）
    for pat, conf in total_patterns:
        m = pat.search(reason)
        if m:
            n = _num_int(m.group(1))
            if n is not None:
                out["headcount"] = _prov(n, "reason_regex", conf, m.group(0), reason)
                break

    # 2) 来宾人数与我方陪同人数分别抽取（用于区分人数口径与推算总量）
    guest_n = comp_n = None
    mg = _first_match(guest_patterns, reason)
    if mg:
        guest_n = _num_int(mg.group(1) or mg.group(2))
        out["guest_count"] = _prov(guest_n, "reason_regex", 0.9, mg.group(0), reason)
    mc = _first_match(comp_patterns, reason)
    if mc:
        comp_n = _num_int(mc.group(1) or mc.group(2))
        out["companion_count"] = _prov(comp_n, "reason_regex", 0.88, mc.group(0), reason)

    if "headcount" not in out:
        if guest_n and comp_n:
            # 分段不相邻时取覆盖两段的最小连续原文切片作 evidence
            start = min(mg.start(), mc.start())
            end = max(mg.end(), mc.end())
            span_txt = reason[start:end]
            out["headcount"] = _prov(guest_n + comp_n, "reason_regex_sum", 0.9, span_txt, reason)
        else:
            mb = _first_match(guest_bare_patterns, reason)
            only_n = guest_n or (_num_int(mb.group(1)) if mb else None)
            ev = (mb.group(0) if mb and not guest_n else (mg.group(0) if mg else ""))
            if only_n:
                # 仅知道来宾/局部人数，不确定是否含我方陪同 → 低置信，交上层 degraded 而非硬除
                out["headcount"] = _prov(only_n, "reason_guest_only", 0.6, ev, reason)

    # 3) 接待分级（仅显式级别词，高置信）
    for grade, pat in grade_patterns:
        m = pat.search(reason)
        if m:
            out["reception_grade"] = _prov(grade, "reason_regex", 0.92, m.group(0), reason)
            break

    # 4) 事由性质枚举（多义时取最具体类别：员工聚餐/短途优先于泛出差）
    for val, pat in purpose_patterns:
        m = pat.search(reason)
        if m:
            out["purpose_enum"] = _prov(val, "reason_regex", 0.85, m.group(0), reason)
            break

    # 5) 陪同对象/说明（自由短语但限长且为原文连续子串）
    mp = _first_match(companion_patterns, reason)
    if mp and mp.group(1).strip():
        ev = mp.group(0)
        val = mp.group(1).strip()
        out["companion"] = _prov(val, "reason_regex", 0.88, ev, reason)
    return out


def merge_native_and_reason(claim: dict | None, report: dict | None, source: dict, target: dict, reason: str) -> None:
    claim = claim or {}
    report = report or {}
    # 原生单据字段最高优先
    for k in ("headcount", "fdHeadcount", "dinersCount"):
        raw = claim.get(k) if claim.get(k) is not None else report.get(k)
        n = _num_int(raw)
        if n is not None:
            target["headcount"] = _prov(n, "claim_form", 1.0, f"{k}={n}", field=k)
            break
    for k in ("receptionGrade", "entertainmentLevel"):
        raw = str(claim.get(k) or report.get(k) or "").strip().upper()
        if raw in ("A", "B", "C", "D"):
            target["reception_grade"] = _prov(raw, "claim_form", 1.0, f"{k}={raw}", field=k)
            break

    # source（正则或 LLM）仅补缺，不覆盖原生字段
    for k, prov in (source or {}).items():
        if k not in target and isinstance(prov, dict):
            if validate_provenance(k, prov, reason):
                target[k] = dict(prov)


def extract_llm_fields(reason: str, missing: list[str], llm_fallback) -> dict:
    """调用注入的模型回调做 L1 抽取，严格校验 JSON、枚举、数值与 evidence 原文子串。"""
    out: dict[str, dict] = {}
    if not reason or not missing or llm_fallback is None:
        return out
    raw = llm_fallback({"task": "field_extract", "fields": list(missing),
                        'allowed_purpose_enum': list(purpose_enums), 'reason': reason})
    if not isinstance(raw, dict):
        return out
    fields_obj = raw.get("fields") if isinstance(raw.get("fields"), dict) else raw
    for name in missing:
        item = fields_obj.get(name)
        if not isinstance(item, dict):
            continue
        val = item.get("value")
        ev = str(item.get("evidence") or "")
        conf = item.get("confidence", 0.85)
        try:
            conf = min(0.9, max(0.0, float(conf)))   # 模型抽取置信封顶 0.9
        except (TypeError, ValueError):
            continue
        if name == "headcount":
            val = _num_int(val)
            if val is None:
                continue
        elif name == "reception_grade":
            val = str(val or "").strip().upper()
        elif name == "purpose_enum":
            val = str(val or "").strip()
        elif name == "companion":
            val = str(val or "").strip()[:30]
        prov = _prov(val, "llm_extract", conf, ev, reason)
        if validate_provenance(name, prov, reason):
            out[name] = prov
    return out


def extract_fields(claim: dict | None, report: dict | None, llm_fallback=None,
                   require_confidence: float = 0.85, cache_dir: Path | None = None, profile: dict | None = None) -> dict:
    """主入口：返回 {field: provenance}（含 guest_count/companion_count/companion 等附加字段）。

    - 先跑原生 + 正则；低于 require_confidence 或缺失的四个核心字段可尝试 LLM 兜底（若传 llm_fallback）；
    - `report['l1_fields']` 若存在（预审层提前抽取并注入）会作为高优先来源校验合并；
    - LLM 结果按原文 sha256 落盘缓存（可选 cache_dir），缓存回放仍重新过 evidence 子串校验。
    """
    report = report or {}
    claim = claim or {}
    reason = str(report.get("reason") or "")
    target: dict[str, dict] = {}
    regex_res = _extract_from_reason_profile(reason, profile)
    merge_native_and_reason(claim, report, regex_res, target, reason)

    # 外部（如预审层 LLM 抽取后）注入的 l1_fields：同样逐条校验 evidence
    injected = report.get("l1_fields")
    if isinstance(injected, dict):
        for k, prov in injected.items():
            if validate_provenance(k, prov, reason) and (prov.get("confidence") or 0) >= (target.get(k, {}).get("confidence") or 0):
                target[k] = dict(prov)

    core = ("headcount", "reception_grade", "purpose_enum", "companion")
    missing = [k for k in core
               if k not in target or (target[k].get("confidence") or 0) < require_confidence or target[k].get("value") is None]
    if missing and llm_fallback is not None:
        key = hashlib.sha256(f"{EXTRACTOR_VERSION}|{reason}".encode("utf-8")).hexdigest()[:24]
        cache_file = Path(cache_dir) / f"{key}.json" if cache_dir else None
        cached = None
        if cache_file and cache_file.exists():
            try:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                cached = None
        fresh = extract_llm_fields(reason, missing, (lambda payload: cached) if cached is not None else llm_fallback)
        if cache_file and cached is None and fresh:
            try:
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                cache_file.write_text(json.dumps(fresh, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
        for k, prov in fresh.items():
            if k in missing and validate_provenance(k, prov, reason):
                target[k] = prov
    return target





















