from __future__ import annotations

import argparse
import json
from pathlib import Path

import yaml

from .templates import TemplateLibrary, render_template


def _write_yaml(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")


def _write_jsonl(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")


def scaffold(target: str | Path, context: dict) -> Path:
    target = Path(target)
    target.mkdir(parents=True, exist_ok=True)
    layers = TemplateLibrary.load()

    profile = render_template(layers["profile"]["templates"]["company"], context)
    _write_yaml(target / "profile.yaml", profile)

    policy = layers["policy"]["templates"]
    _write_yaml(target / "policies" / "POLICY_SET.yaml", render_template(policy["policy_set"], context))
    _write_yaml(target / "policies" / "standards_params.yaml", render_template(policy["standards_params"], context))
    _write_jsonl(target / "policies" / "clauses.jsonl", render_template(policy["clause"], context))
    checklist_item = render_template(policy["checklist_item"], context)
    _write_yaml(target / "policies" / "checklist.yaml", {
        "version": "1.0",
        "title": "${title}",
        "freeze_status": "pending_finance_signoff",
        "dimensions": {str(checklist_item.get("dimension", "A")): "${dimension_name}"},
        "items": [checklist_item],
    })

    _write_yaml(target / "adapters" / "access.yaml", render_template(layers["adapter"], context))
    _write_yaml(target / "rules" / "rules.yaml", render_template(layers["rules"], context))
    _write_yaml(target / "model" / "model.yaml", render_template(layers["model"], context))
    _write_yaml(target / "model" / "runtimes.yaml", {
        "default_runtime": "local_int8",
        "runtimes": {
            "local_int8": {
                "provider_kind": "openai_compatible_http",
                "model": context.get("model", "Qwen2.5-14B-Instruct"),
                "endpoint": context.get("endpoint", "http://localhost:8080/v1"),
                "api_key_env": context.get("api_key_env", "OPENCLAIM_MODEL_API_KEY"),
                "temperature": 0.1,
                "max_tokens": 256,
                "timeout_seconds": 60,
                "quantization": "int8",
                "mode": "advisory",
                "enabled": False,
            }
        },
    })
    _write_yaml(target / "styles" / "report.yaml", render_template(layers["style"], context))
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="openclaim-scaffold")
    parser.add_argument("target", help="Directory to generate")
    parser.add_argument("--profile-id", default="new-company")
    parser.add_argument("--company", default="新公司名称")
    parser.add_argument("--description", default="OpenClaim company scaffold")
    parser.add_argument("--set", action="append", default=[], help="key=value template context")
    args = parser.parse_args(argv)
    context = {
        "profile_id": args.profile_id,
        "company": args.company,
        "description": args.description,
    }
    for item in args.set:
        key, value = item.split("=", 1)
        context[key] = value
    path = scaffold(args.target, context)
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
