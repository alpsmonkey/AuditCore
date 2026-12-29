# -*- coding: utf-8 -*-
"""操作人身份解析与职责分离工具（留痕 P0-4，纯标准库）。

原则：
1. 新产生的正式留痕绝不写入"桌面审核员" / "local_reviewer" / "finance_reviewer" 等匿名占位字符串；
   未显式提供有效身份时，统一解析为本机真实操作系统登录用户（Windows USERNAME / getpass.getuser()）。
2. 自动系统规则事件（如条款失效自动下架 system_clause_guard）显式保留系统标识并标 source=system_rule。
3. SoD 判定只比较真实非占位身份；历史无 created_by/imported_by 的旧数据如实标记 legacy 不伪造。
"""
from __future__ import annotations

import getpass
import os
import re

PLACEHOLDER_NAMES = {
    "", "桌面审核员", "local_reviewer", "finance_reviewer", "unknown",
    "审核员", "复核人", "finance-policy", "default", "admin",
}
SYSTEM_ACTORS = {"system_clause_guard", "system_migration"}
_HOST_SAFE = re.compile(r"[^\w.\-@]", re.UNICODE)


def is_placeholder(value: str | None) -> bool:
    s = str(value or "").strip()
    return s in PLACEHOLDER_NAMES or s.lower() in {p.lower() for p in PLACEHOLDER_NAMES if p.isascii()}


def is_system_actor(value: str | None) -> bool:
    return str(value or "").strip() in SYSTEM_ACTORS


def resolve_actor(explicit: str | None = None) -> dict:
    """返回 {id, name, source}；source ∈ explicit / env_operator / windows_user / system_rule。"""
    s = str(explicit or "").strip()
    if is_system_actor(s):
        return {"id": s, "name": s, "source": "system_rule"}
    if s and not is_placeholder(s):
        clean = _HOST_SAFE.sub("_", s)[:40].strip("_") or s[:40]
        return {"id": clean, "name": clean, "source": "explicit"}
    for env_key in ("OPENCLAIM_OPERATOR_NAME", "OPENCLAIM_OPERATOR_ID"):
        v = str(os.environ.get(env_key) or "").strip()
        if v and not is_placeholder(v):
            clean = _HOST_SAFE.sub("_", v)[:40].strip("_")
            if clean:
                return {"id": clean, "name": clean, "source": "env_operator"}
    try:
        u = (os.getlogin() or "").strip()
    except OSError:
        u = ""
    u = u or str(getpass.getuser() or "").strip() or str(os.environ.get("USERNAME") or "").strip()
    if u and not is_placeholder(u):
        clean = _HOST_SAFE.sub("_", u)[:40].strip("_") or u[:40]
        return {"id": clean, "name": clean, "source": "windows_user"}
    raise RuntimeError("无法解析真实操作人身份：请显式传入 reviewer/created_by 或设置环境变量 OPENCLAIM_OPERATOR_ID")


def resolve_actor_name(value: str | None = None) -> tuple[str, str]:
    a = resolve_actor(value)
    return a["name"], a["source"]


def same_actor(a: str | None, b: str | None) -> bool:
    sa, sb = str(a or "").strip(), str(b or "").strip()
    return bool(sa and sb) and sa.lower() == sb.lower()


def now_iso() -> str:
    from datetime import datetime
    return datetime.now().astimezone().isoformat(timespec="seconds")

