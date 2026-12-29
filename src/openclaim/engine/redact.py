# -*- coding: utf-8 -*-
"""联网搜索查询脱敏：只保留最小证据量，硬性剔除身份与票据标识。

原则：
    搜索只用于核实"法规/政策/术语"，不用于核实"这家公司这张票这个人"。
    因此任何能定位到具体主体、票据、账户、个人的字段，一律不得进入查询。

剔除类别：
    公司/机构名称、付款银行、开户行、银行账号、卡号、发票号码、
    统一社会信用代码、手机号、报销人/收款人姓名、精确金额。

用法：
    python redact.py "待检查的句子"
"""
import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
RESULTS = Path(os.environ.get("OPENCLAIM_RESULTS_DIR") or (HERE.parent.parent / "results"))
DENYLIST_FILE = Path(os.environ.get("OPENCLAIM_DENYLIST") or (HERE / "denylist.txt"))
RESULTS = HERE.parent / "audit_results"
DENYLIST_FILE = HERE / "denylist.txt"

# 正则类规则：(名称, 模式, 替换占位)
PATTERNS = [
    ("统一社会信用代码", r"\b[0-9A-HJ-NPQRTUWXY]{18}\b", "[信用代码]"),
    ("发票号码", r"\b\d{20}\b", "[发票号]"),
    ("手机号", r"\b1[3-9]\d{9}\b", "[手机]"),
    ("银行卡号", r"\b\d{16,19}\b", "[卡号]"),
    ("银行账号", r"\b\d{10,25}\b", "[账号]"),
    ("机构名称", r"[\u4e00-\u9fa5（）()A-Za-z]{2,30}?(?:股份有限公司|有限责任公司|有限公司|集团|事务所|"
                 r"银行|支行|分行|信用社|医院|诊所|酒店|饭店|宾馆|旅馆|旅行社|客运|运输|中心|工厂|厂)",
     "[机构]"),
    ("精确金额", r"\d[\d,]*\.\d{2}", "[金额]"),
    ("日期", r"\d{4}年\d{1,2}月\d{1,2}日|\d{4}-\d{2}-\d{2}", "[日期]"),
]

# 姓名类不做正则猜测（中文姓名无法可靠匹配），改用名单：审计过程中自动收集
def load_denylist() -> set:
    names = set()
    if DENYLIST_FILE.exists():
        names |= {l.strip() for l in DENYLIST_FILE.read_text(encoding="utf-8").splitlines() if l.strip()}
    for p in RESULTS.glob("*.json"):
        if p.name.startswith("_"):
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        for key in ("applicant",):
            v = (d.get(key) or "").strip()
            if v:
                names.add(v)
        for row in d.get("detailRows") or []:
            v = (row.get("person") or "").strip()
            if v:
                names.add(v)
    return names


# ---------------- LLM 上下文脱敏（区别于联网检索：保留金额/日期/供应商名称，仅去个人与票据标识） ----------------
# 用 (?<!\d)/(?!\d) 替代 \b，避免紧邻中文字符时 \b 不触发导致手机号漏脱敏。
LLM_PATTERNS = [
    ("身份证/信用代码", r"(?<![0-9A-Za-z])(?:\d{17}[\dXx]|[0-9A-HJ-NPQRTUWXY]{18})(?![0-9A-Za-z])", "[证件号]"),
    ("发票号码", r"(?<!\d)\d{20}(?!\d)", "[发票号]"),
    ("银行卡/账号", r"(?<!\d)\d{15,25}(?!\d)", "[账号]"),
    ("手机号", r"(?<!\d)1[3-9]\d{9}(?!\d)", "[手机]"),
    ("固话/长号", r"(?<!\d)0\d{9,11}(?!\d)", "[电话]"),
]

_deny_cache: tuple[float, set] = (0.0, set())


def _cached_denylist(ttl: float = 60.0) -> set:
    global _deny_cache
    import time as _t
    now = _t.time()
    if now - _deny_cache[0] > ttl:
        _deny_cache = (now, load_denylist())
    return _deny_cache[1]


def sanitize_for_llm(text: str, extra_names=()) -> tuple[str, list[str]]:
    """面向模型上下文的脱敏：保留金额、日期、机构/供应商名称；掩码个人敏感标识、完整票号与姓名。

    注意：与联网检索 `sanitize` 不同，本函数不抹掉金额和日期（审核分析必需），
    也不抹掉购销方公司名称（方案 v2 §6：属企业信息可保留）。
    """
    clean = str(text or "")
    hits: list[str] = []
    for name, pat, repl in LLM_PATTERNS:
        if re.search(pat, clean):
            hits.append(name)
            clean = re.sub(pat, repl, clean)
    names = {n for n in extra_names if n and len(str(n)) >= 2}
    names |= {n for n in _cached_denylist() if n and len(n) >= 2}
    for n in sorted(names, key=len, reverse=True):
        if n in clean:
            hits.append("姓名")
            clean = clean.replace(str(n), "[姓名]")
    return clean, list(dict.fromkeys(hits))


def assert_llm_safe(text: str, extra_names=()) -> None:
    """外发模型前最终闸：仍含敏感标识则拒绝发送（错误信息不回显原文，防二次泄露）。"""
    _, hits = sanitize_for_llm(text, extra_names)
    if hits:
        raise ValueError("外发内容仍含未脱敏敏感信息，已阻断：" + "、".join(hits))


def sanitize(text: str) -> tuple:
    """返回 (脱敏文本, 命中类别列表)。"""
    clean, hits = text, []
    for name, pat, repl in PATTERNS:
        if re.search(pat, clean):
            hits.append(name)
            clean = re.sub(pat, repl, clean)
    clean = re.sub(r"(\[[^\]]+\])(?:\s*\1)+", r"\1", clean)
    for n in sorted(load_denylist(), key=len, reverse=True):
        if n and n in clean:
            hits.append(f"姓名({n})")
            clean = clean.replace(n, "[姓名]")
    return clean, hits


def assert_safe(text: str) -> None:
    """查询若仍含任何禁项，直接拒绝发出。"""
    clean, hits = sanitize(text)
    if hits:
        raise ValueError("查询含受限信息，已阻断：" + "、".join(sorted(set(hits)))
                         + f"\n  原文：{text}\n  脱敏后：{clean}")


def main() -> int:
    if len(sys.argv) < 2:
        print('用法： python redact.py "待检查的句子"')
        return 2
    raw = " ".join(sys.argv[1:])
    clean, hits = sanitize(raw)
    print("原文  :", raw)
    print("命中  :", "、".join(dict.fromkeys(hits)) or "无")
    print("脱敏后:", clean)
    try:
        assert_safe(raw)
        print("结论  : 可发出")
    except ValueError as e:
        print("结论  :", str(e).splitlines()[0])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


