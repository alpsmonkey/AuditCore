# AuditCore

[English](README.md) | [中文](README.zh-CN.md)

AuditCore is a production-oriented financial approval agent architecture for
the post-AI workplace. It is designed for roles that AI can genuinely own—not
merely assist—starting with expense claim pre-review.

The core idea is simple but important: deterministic rules and policy assets
make decisions auditable, while fine-tuned models make interpretation, field
extraction, and pending-question handling far more accurate. Together, these
layers turn a company-specific policy bundle into a reusable, deployable
approval agent without changing engine code.

English core, Chinese policy assets, and explicit degraded/manual fallbacks.

## Positioning

AuditCore is not a prompt wrapper around a generic model. It is a layered
approval architecture:

1. **Adapter layer** brings company data into a stable runtime boundary.
2. **Rules layer** keeps hard constraints explicit and testable.
3. **Policy layer** turns company reimbursement policy into versioned assets.
4. **Model layer** uses post-training/fine-tuning to improve domain accuracy,
   field extraction, clause understanding, and pending-question resolution.
5. **Style layer** renders employee-facing, reviewer-facing, and audit-facing
   output consistently.

Fine-tuning is a first-class component, not an optional add-on. It teaches the
model company-specific vocabulary, clause structure, extraction patterns, and
boundary cases that generic prompting cannot reliably cover. Deterministic
engines still own arithmetic, thresholds, and final adjudication, so accuracy
improvements do not come at the cost of auditability.

Local small-weight models also make post-training practical for enterprise
privacy. A company can fine-tune and deploy the model on its own hardware, keep
claims, invoices, clauses, and runtime data on-premises, and run the complete
review workflow locally. Only model weights or a local service boundary are
produced by training; raw financial records never leave the deployment.

The result is a reusable enterprise approval agent: a company only changes
configuration, policy assets, prompts, contracts, and a fine-tune plan—not the
engine.

## Four-layer templates

AuditCore now ships reusable templates for every adaptation boundary:

| Layer | Template source | Purpose |
|---|---|---|
| Adapter | `src/openclaim/templates/adapter.yaml` | file, HTTP, webhook access templates |
| Rules | `src/openclaim/templates/rules.yaml` | controlled checkers and rule metadata |
| Policy | `src/openclaim/templates/policy.yaml` | rule set, standards, clauses, checklist |
| Model | `src/openclaim/templates/model.yaml` | prompts, providers, JSON contracts |
| Style | `src/openclaim/templates/style.yaml` | finding/question/result rendering |

Template syntax is `${variable}`, `${variable|default}`, and `${variable|null}`.
Structured values remain lists/dicts instead of being stringified.

## Model layer framework

The model layer is designed for any local small-weight model. It defines a
model-agnostic framework boundary for post-training, deployment, and invocation;
it does not bundle a trainer or HTTP client. The Qwen2.5-14B LoRA/INT8 workflow
is only a reference example. Teams can replace the base model with another
local small-weight model while keeping the same contracts, runtime declaration,
and gateway boundary. Model output remains advisory, and deterministic
adjudication stays in the policy/rules engine.

```text
dataset registration -> fine-tune plan -> runtime declaration -> injected gateway -> ModelClient
```

- `openclaim.model.register_dataset` validates an Alpaca JSON array, rejects
  duplicate and incomplete samples, and records file SHA-256.
- `openclaim.model.make_fine_tune_plan` builds a LoRA/QLoRA SFT plan declaration
  with INT8/Q8_0/F16 inference and no training execution.
- `openclaim.model.load_runtime` validates an OpenAI-compatible/local runtime
  declaration; temperature is capped at 0.1 and unsupported quantization is
  rejected.
- `OpenAICompatibleGateway` only accepts an injected transport callable. Core
  never performs implicit HTTP, downloads, or credentials resolution.
- `ModelClient` sends through the gateway and rejects final decision fields such
  as `recommendation`, `risk_level`, `confidence`, and `final_decision`.
- `build_prompt` / `build_contract` remain template-driven for field extraction,
  pending-question answering, and report transcription.

```python
from openclaim.model import ModelClient, ModelRequest, load_runtime, OpenAICompatibleGateway

runtime = load_runtime("company/model/runtimes.yaml", "local_int8")
gateway = OpenAICompatibleGateway(transport=your_http_transport)
client = ModelClient(gateway)
response = client.invoke(
    ModelRequest(task_id="field_extract", payload={}, context={}),
    runtime,
)
```

Runtime configuration is generated as `model/runtimes.yaml`; model prompts and
contracts are generated as `model/model.yaml`. Arithmetic stays in the
deterministic engine, financial data remains local to the deployment boundary,
and the model cannot issue an approval decision.

## Scaffold a company

```bash
openclaim-scaffold work/companies/example \
  --profile-id example --company "Example Co." \
  --set policy_set_id=EXAMPLE --set title="Example policy" \
  --set version=1 --set effective_date=2026-01-01 --set owner=policy \
  --set rules=[] --set params=[]
```

The generated directory contains:

```text
example/
├── profile.yaml
├── adapters/access.yaml
├── policies/POLICY_SET.yaml
├── policies/standards_params.yaml
├── policies/clauses.jsonl
├── policies/checklist.yaml
├── rules/rules.yaml
├── model/model.yaml
└── styles/report.yaml
```

For production use, copy the demo profile, fill these assets with the target
company's approved policy data, then run the engine through `Profile.load`.

## Why

Enterprise reimbursement rules differ by company, subsidiary, city, and policy
version. AuditCore separates:

- Company profile: extraction vocabulary, paths, clause IDs, and fee mapping.
- Policy assets: `standards_params.yaml`, rule YAML, clauses JSONL, checklist.
- Engine: controlled checkers, AST-limited condition DSL, and deterministic facts.

Numeric thresholds are never inlined into rules; they reference `param_id`
values from `standards_params.yaml`. Missing, overlapping, or unapproved policy
data degrades to manual review instead of silently passing.

## Quick start

```bash
pip install -e .[dev]
pytest tests -q
openclaim-evaluate profiles/demo/profile.yaml examples/sample_report.json
```

## Runtime API

```python
from openclaim.profile import Profile
from openclaim.orchestration import Runner, RunRequest

profile = Profile.load("profiles/demo/profile.yaml")
runner = Runner(profile)
result = runner.run(RunRequest(claim={"fdId": "FD-1"}, report=report))
```

`RunResult` exposes deterministic findings, degraded flags, and pending
questions. No final approval decision is produced when the policy bundle is
unapproved, parameter versions overlap, or required fields are missing.

## Core guarantees

- Grade-group ambiguity is merged into one pending question, not three alarms.
- Per-person limits only divide by confirmed total headcount.
- Missing headcount, dates, or parameters produce `unknown/degraded`.
- Rule `effective_from` is checked against row-level `happenDate`.
- Draft, retired, disabled, and out-of-vocabulary rules never adjudicate.
- Condition expressions use an AST allowlist; `eval` and `exec` are forbidden.

## Optional extras

```bash
pip install -e .[verify]
pip install -e .[server]
```

`verify` enables JSON Schema verification for model output. `server` is reserved
for an optional HTTP facade; core evaluation remains offline and dependency-light.

## b-harness client integration

AuditCore's deterministic engine and model layer framework can be wired into the
existing b-harness desktop client; the client route coexists with the standalone
deployment route. The bridge script `scripts/auditcore_bridge.py` reads b-harness/OA
rule audit reports and writes `prereview/v1.1` opinions identical to production
pre-review into `audit_results/auditcore_prereview/`, which the client reads back
without changes.

**Invocation**

```bash
# Batch pre-review (deterministic, 0 model calls)
python scripts/auditcore_bridge.py --root <company-root> --sample out/_sample_fds.json

# Merge b-harness agent text as advisory (never adjudicates)
python scripts/auditcore_bridge.py --root <company-root> --fd <fdId> \
  --bridge out/agent_<fdId>.json

# Confirm (stdin JSON: fdId / mode / finalRecommendation / reason / reviewer)
echo '{"fdId":"<fdId>","mode":"adopt"}' | \
  python scripts/auditcore_bridge.py --root <company-root> confirm

# Resolve/recompute one claim, optionally enabling the model layer (OpenAI-compatible)
python scripts/auditcore_bridge.py --root <company-root> resolve --fd <fdId> \
  --enable-llm --endpoint http://127.0.0.1:11434/v1 --model qwen2.5:7b
```

**Client switch**

The b-harness side switches engines via environment variables; the default remains
the original `.oa` production engine, and behavior is unchanged when switched:

- `AUDITCORE_ENGINE=auditcore`: enable the AuditCore bridge.
- `AUDITCORE_BRIDGE`: absolute path to `auditcore_bridge.py`.
- `AUDITCORE_PY`: interpreter running the bridge; must have `openclaim` installed (no `.oa` venv dependency).
- `AUDITCORE_ROOT`: company data root (containing `audit_results/` and `.oa/`).

When set, `chat.mjs` pre-review confirm/resolve endpoints route through the bridge,
and `watcher.py` pre-review generation is produced by AuditCore. Both stay
backward-compatible; without the variables the original engine is used.

**Red lines**

`needs_human_review` is always `true`; `recommendation` / `risk_level` /
`confidence` are deterministic — the model layer only answers soft pending
questions and never adjudicates. Hard-block and hard-degraded claims still
short-circuit with 0 model calls, and the model cannot override the verdict.

## Development

```bash
PYTHONPATH=src python -m pytest tests -q
```

This runs Profile, template, scaffold, model framework, and runtime tests.

MIT licensed. See `LICENSE`.
