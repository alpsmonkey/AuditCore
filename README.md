# OpenClaim

Profile-driven expense claim pre-review agent core. It turns a company-specific
policy bundle into a deterministic, auditable engine without changing code.

English core, Chinese policy assets, and explicit degraded/manual fallbacks.

## Four-layer templates

OpenClaim now ships reusable templates for every adaptation boundary:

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

The model layer integrates the Qwen2.5-14B LoRA/INT8 deployment approach as a
framework boundary, not as a bundled trainer or HTTP client. It keeps model
output advisory and deterministic adjudication in the policy/rules engine.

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
version. OpenClaim separates:

- Company profile: extraction vocabulary, paths, clause IDs, and fee mapping.
- Policy assets: `standards_params.yaml`, rule YAML, clauses JSONL, checklist.
- Engine: controlled checkers, AST-limited condition DSL, and deterministic facts.

Numeric thresholds are never inlined into rules; they reference `param_id`
values from `standards_params.yaml`. Missing, overlapping, or unapproved policy
data degrades to manual review instead of silently passing.

## Quick start

```bash
PYTHONPATH=work/openclaim/src python -m pytest work/openclaim/tests -q
PYTHONPATH=work/openclaim/src python -m openclaim.cli \
  work/openclaim/profiles/demo/profile.yaml work/openclaim/examples/sample_report.json
```

## Runtime API

```python
from openclaim.profile import Profile
from openclaim.orchestration import Runner, RunRequest

profile = Profile.load("work/openclaim/profiles/demo/profile.yaml")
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
pip install -e work/openclaim[verify]
pip install -e work/openclaim[server]
```

`verify` enables JSON Schema verification for model output. `server` is reserved
for an optional HTTP facade; core evaluation remains offline and dependency-light.

## Development

```bash
PYTHONPATH=work/openclaim/src python work/_ref/profile_engine.py
PYTHONPATH=work/openclaim/src python -m pytest work/openclaim/tests -q
```

The first command runs the 16 migrated policy-engine scenarios. The second runs
Profile, template, scaffold, and runtime tests.

MIT licensed. See `LICENSE`.
