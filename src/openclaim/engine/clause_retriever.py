# -*- coding: utf-8 -*-
"""本地条款原文检索（B10）：元数据生效期/费用类型过滤 + 纯 Python BM25，零向量库依赖。

- 运行时只读本包内的 `policies/clauses.jsonl` 与 `standards_params.yaml`，不访问外部制度目录。
- 检索顺序：先按 biz_date 落在 [effective_from, effective_to) 与 fee_type 过滤版本范围，再算 BM25；
  早于制度实施日（如 2024-05-01 查差旅标准）返回空列表并显式标注 applicable_version_found=false。
- 表格数值不重复维护在规则里：命中条款附带的 params 值从 standards_params 按 biz_date 实时解析返回。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
CLAUSES_PATH = Path(os.environ.get("OPENCLAIM_CLAUSES_PATH") or (HERE / "policies" / "clauses.jsonl"))
STANDARDS_PATH = Path(os.environ.get("OPENCLAIM_STANDARDS_PATH") or (HERE / "policies" / "standards_params.yaml"))

_CACHE: dict = {}   # str(path) -> (mtime, size, clauses_list, df_counter, avgdl, doc_tokens)

# 审核口语 → 制度原词（只做查询扩展，不改动条款原文）
SYNONYMS = {
    "打车": ["出租车", "交通费"],
    "出租车": ["市内交通", "交通费"],
    "吃饭": ["用餐", "就餐"],
    "餐费": ["用餐", "就餐"],
    "聚餐": ["用餐", "接待"],
    "住宿": ["酒店", "住宿费"],
    "酒店": ["住宿"],
    "贵宾": ["A类", "接待"],
    "重要客户": ["高级接待", "B类"],
    "普通客户": ["普通接待", "D类"],
    "客户级别": ["分级", "接待"],
    "接待类别": ["分级", "A类", "B类", "C类", "D类"],
    "补贴": ["差旅补贴", "生活补贴", "补助"],
    "饭补": ["出差补贴", "生活补贴"],
    "即墨": ["短途", "30元"],
    "超时": ["时限", "1周", "跨期"],
    "超期": ["1周", "跨期", "时限"],
    "几天": ["时限", "天数"],
    "飞机": ["交通工具", "经济舱"],
    "机票": ["票价", "最低票价"],
    "报销材料": ["发票上传", "出差报告", "附件"],
    "流水号": ["个人报销申请单", "申请流水号"],
    "酒水": ["用酒", "酒品"],
    "自付": ["客人费用", "自付"],
    "发票抬头": ["购买方", "发票"],
    "城市": ["城市分类", "一类城市"],
}

_CJK_RUN = re.compile(r"[\u4e00-\u9fa5]+")
_WORD_RE = re.compile(r"[A-Za-z0-9]+(?:\.[0-9]+)*")


def tokenize(text: str, expand: bool = False, synonyms: dict | None = None) -> list[str]:
    """中文二元 bigram + 英文/数字词；expand=True 时追加领域同义词 token（用于查询侧）。"""
    synonyms = synonyms or SYNONYMS
    t = str(text or "")
    tokens = [w.lower() for w in _WORD_RE.findall(t)]
    for run in _CJK_RUN.findall(t):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i:i + 2] for i in range(len(run) - 1))
            # 4 字及以上词组额外保留 3-gram，提高“一类城市/业务招待”等精确短语权重
            if len(run) >= 3:
                tokens.extend(run[i:i + 3] for i in range(len(run) - 2))
    if expand:
        for k, vals in synonyms.items():
            if k in t:
                for v in vals:
                    tokens.extend(tokenize(v, expand=False))
    return tokens


def _load(path: Path | None = None) -> tuple[list[dict], Counter, float, list[list[str]]]:
    p = Path(path or CLAUSES_PATH)
    st = p.stat()
    ent = _CACHE.get(str(p))
    if ent and ent[0] == st.st_mtime and ent[1] == st.st_size:
        return ent[2], ent[3], ent[4], ent[5]
    clauses = []
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            clauses.append(json.loads(line))
    doc_tokens = [tokenize(c.get("path", "") + " " + c.get("title", "") + " "
                           + c.get("clause_no", "") + " " + (c.get("text") or "")) for c in clauses]
    df: Counter = Counter()
    for toks in doc_tokens:
        for tk in set(toks):
            df[tk] += 1
    avgdl = sum(len(t) for t in doc_tokens) / max(1, len(doc_tokens))
    _CACHE[str(p)] = (st.st_mtime, st.st_size, clauses, df, avgdl, doc_tokens)
    return clauses, df, avgdl, doc_tokens


def clauses_hash(path: Path | None = None) -> str:
    p = Path(path or CLAUSES_PATH)
    if not p.exists():
        return ""
    return hashlib.sha256(p.read_bytes()).hexdigest()[:16]


def all_clauses(path: Path | None = None) -> list[dict]:
    return list(_load(path)[0])


def get_clause(clause_id: str, path: Path | None = None) -> dict | None:
    return next((c for c in _load(path)[0] if c.get("clause_id") == clause_id), None)


def is_clause_active(clause_id: str, biz_date: str | None = None, path: Path | None = None) -> bool:
    c = get_clause(clause_id, path)
    if not c:
        return False
    d = str(biz_date or "")[:10]
    ef, et = str(c.get("effective_from") or "")[:10], str(c.get("effective_to") or "")[:10]
    if d and ef and d < ef:
        return False
    if d and et and d >= et:
        return False
    # 若调用方只问“条款是否已废止/存在”，effective_from 在未来但库中仍属当前有效版本时视为有效；
    # 查询检索 search() 才按历史 biz_date 严格过滤实施日。
    return True


def _param_at(param_id: str, biz_date: str | None, standards_path: Path | None = None) -> dict:
    import yaml
    sp = Path(standards_path or STANDARDS_PATH)
    data = yaml.safe_load(sp.read_text(encoding='utf-8')) or {}
    d = str(biz_date or "")[:10]
    hits = []
    for e in data.get("params") or []:
        if e.get("param_id") != param_id or e.get("status") in ("retired", "unconfirmed"):
            continue
        ef, et = str(e.get("effective_from") or "")[:10], str(e.get("effective_to") or "")[:10]
        if d:
            if ef and d < ef:
                continue
            if et and d >= et:
                continue
        elif et:
            continue
        hits.append(e)
    if len(hits) == 1:
        e = hits[0]
        return {"param_id": param_id, "value": e.get("value"), "unit": e.get("unit"),
                "version": e.get("version"), "effective_from": e.get("effective_from")}
    return {"param_id": param_id, "value": None,
            "error": f"参数 {param_id} 在 {d or '未知日期'} 下适用版本数为 {len(hits)}（非 1）"}


def param_values_for(param_ids: list, biz_date: str | None, standards_path: Path | None = None) -> list[dict]:
    return [_param_at(pid, biz_date, standards_path) for pid in (param_ids or [])]


def search(query: str, fee_type: str | None = None, biz_date: str | None = None,
           top_k: int = 3, min_score: float = 0.5, path: Path | None = None,
           standards_path: Path | None = None, synonyms: dict | None = None) -> dict:
    """先按业务日期和费用类型过滤，再按 BM25 取 Top-K。返回附 param_ids 的当前生效参数值。"""
    clauses, df, avgdl, doc_tokens = _load(path)
    n_docs = len(clauses)
    d = str(biz_date or "")[:10]
    ft = str(fee_type or "").strip()

    candidates = []
    filtered_out_date = 0
    for idx, c in enumerate(clauses):
        efs = [c.get("effective_from"), c.get("effective_to")]
        ef, et = str(efs[0] or "")[:10], str(efs[1] or "")[:10]
        if d and ef and d < ef:
            filtered_out_date += 1
            continue
        if d and et and d >= et:
            filtered_out_date += 1
            continue
        fts = c.get("fee_types") or []
        if ft and "*" not in fts and ft not in fts and not any(ft in x or x in ft for x in fts if x != "*"):
            continue
        candidates.append(idx)

    q_tokens = Counter(tokenize(query, expand=True, synonyms=synonyms))
    k1, b = 1.5, 0.75
    scored = []
    for idx in candidates:
        c = clauses[idx]
        toks = doc_tokens[idx]
        if not toks:
            continue
        tf = Counter(toks)
        score = 0.0
        title_text = c.get("title", "") + c.get("clause_no", "")
        for qt, qf in q_tokens.items():
            f = tf.get(qt, 0)
            if not f:
                continue
            idf = math.log(1.0 + (n_docs - df.get(qt, 0) + 0.5) / (df.get(qt, 0) + 0.5))
            tf_weight = (f * (k1 + 1)) / (f + k1 * (1 - b + b * len(toks) / max(1e-6, avgdl)))
            bonus = 1.6 if qt in title_text else 1.0
            score += idf * tf_weight * bonus * min(2.0, qf)
        if score >= min_score:
            scored.append((score, c))

    scored.sort(key=lambda x: (-x[0], x[1]["clause_id"]))
    out = []
    for score, c in scored[:max(1, min(10, int(top_k or 3)))]:
        item = dict(c)
        item["score"] = round(score, 4)
        item["params"] = [_param_at(pid, d, standards_path) for pid in (c.get("param_ids") or [])]
        out.append(item)

    version_ok = bool(candidates)
    note = "按业务发生日与费用类型过滤后检索（表格阈值以返回的 params canonical 值为准）"
    if not version_ok:
        note = (f"业务日期 {d or '未提供'} 在费用类型「{ft or '不限'}」下无已生效的适用制度版本"
                f"（{filtered_out_date} 条候选因未到实施日期或已失效被过滤），未返回条款")
    elif not out:
        note = "适用版本范围内未检索到高相关条款原文（请调整 query 关键词或转人工查制度全文）"
    return {
        "count": len(out), "results": out,
        "applicable_version_found": version_ok,
        "date_filtered_out": filtered_out_date,
        "clauses_hash": clauses_hash(path),
        "note": note,
    }






