# -*- coding: utf-8 -*-
"""AuditCore 自有的模型传输层（OpenAI 兼容网关 + 端点门禁 + 外发脱敏）。

本模块让 AuditCore 引擎自包含，不依赖任何外部 `.oa` 工程。功能与生产预审
引擎的传输层对齐：本地回环端点免脱敏、非回环端点需显式放行与 DPIA 编号、
外发前做 LLM 上下文脱敏断言，调用 OpenAI 兼容 /chat/completions 并容错解析 JSON。
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

from openclaim.engine import redact


def clean_for_llm(text, applicant: str = "") -> str:
    """对进入模型上下文的自由文本做脱敏（保留金额/日期/公司名，去手机号/证件/长账号/姓名）。"""
    s = str(text or "")
    extra = [applicant] if applicant else []
    s, _ = redact.sanitize_for_llm(s, extra_names=extra)
    return s


def is_loopback_endpoint(endpoint: str) -> bool:
    match = re.match(r"^https?://([^/:]+)", endpoint or "")
    host = match.group(1).lower() if match else ""
    return host in ("127.0.0.1", "localhost", "::1")


def endpoint_gate_check(llm_cfg: dict) -> str | None:
    """返回 None=放行，否则返回拒绝原因（启动时校验，§9.3 门禁）。"""
    endpoint = (llm_cfg.get("endpoint") or "").strip()
    if not endpoint:
        return "llm.endpoint 未配置"
    if is_loopback_endpoint(endpoint):
        return None  # 本地回环：免脱敏，白名单原文可送
    external = llm_cfg.get("external") or {}
    if not external.get("allow_external_send"):
        return "非回环端点需 external.allow_external_send=true"
    if not (external.get("dpia_approved_ref") or "").strip():
        return "非回环端点需 external.dpia_approved_ref 非空（DPIA 编号）"
    if endpoint.startswith("https://") is False and not endpoint.startswith("http://127"):
        return "非回环端点必须使用 https"
    return None


def assert_outbound_safe(payload_text: str) -> None:
    """外发前脱敏断言：使用 LLM 上下文脱敏口径（仅查个人敏感标识与完整票号，不误杀金额/日期）。"""
    redact.assert_llm_safe(payload_text)


def extract_json(text: str) -> str:
    """容错：模型可能带 ```json 围栏或前后缀文字，取首个 JSON 对象。"""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?", "", stripped).replace("```", "").strip()
    start = stripped.find("{")
    if start < 0:
        raise ValueError("模型输出未包含 JSON 对象")
    depth, in_str, esc = 0, False, False
    for i in range(start, len(stripped)):
        ch = stripped[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return stripped[start:i + 1]
    return stripped[start:]


def chat_json(endpoint: str, model: str, api_key: str, system: str, user: str,
              temperature: float, timeout: float, output_schema: dict) -> dict:
    """调用 OpenAI 兼容 /chat/completions，要求 JSON 对象，返回解析后的 dict。"""
    payload = {
        "model": model, "temperature": temperature,
        "max_tokens": output_schema.get("__max_out", 1200),
        "response_format": {"type": "json_object", "json_schema": {
            "name": "agent_output", "strict": True,
            "schema": {k: v for k, v in output_schema.items() if not k.startswith("__")}}},
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(endpoint.rstrip("/") + "/chat/completions", data=body,
                                 headers={"Content-Type": "application/json"}, method="POST")
    if api_key:
        req.add_header("Authorization", f"Bearer {api_key}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # 部分 OpenAI 兼容网关不支持 json_schema strict response_format（返回 400）：
        # 去掉 response_format 重发一次（提示词已强约束 JSON），后续 V1–V6 校验器照常硬拦截不合规输出。
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "ignore")[:300]
        except Exception:  # noqa: BLE001
            pass
        if exc.code == 400 and "response_format" in payload:
            payload.pop("response_format", None)
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req2 = urllib.request.Request(endpoint.rstrip("/") + "/chat/completions", data=body,
                                          headers={"Content-Type": "application/json"}, method="POST")
            if api_key:
                req2.add_header("Authorization", f"Bearer {api_key}")
            with urllib.request.urlopen(req2, timeout=timeout) as resp:
                meta = json.loads(resp.read().decode("utf-8"))
        else:
            raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc
    choice = (meta.get("choices") or [{}])[0]
    if (choice.get("finish_reason") or "") == "length":
        raise ValueError("模型输出因 max_tokens 截断（finish_reason=length），请增大 max_output_tokens")
    content = (choice.get("message") or {}).get("content") or ""
    parsed = json.loads(extract_json(content))
    parsed.setdefault("__usage", meta.get("usage") or {})
    return parsed
