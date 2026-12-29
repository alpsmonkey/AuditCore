# OpenClaim

[English](README.md) | [中文](README.zh-CN.md)

基于公司配置档案的费用报销预审 Agent 核心。它把某家公司专属的制度包转换成
确定性、可审计的预审引擎，而不需要为每家公司修改代码。

核心代码使用英文，政策资产支持中文，缺失、冲突或未批准的数据会显式降级为
人工复核，而不是静默放行。

## 四层模板

OpenClaim 为每个适配边界都提供可复用模板：

| 层 | 模板来源 | 用途 |
|---|---|---|
| 接入层 | `src/openclaim/templates/adapter.yaml` | 文件、HTTP、Webhook 接入模板 |
| 规则层 | `src/openclaim/templates/rules.yaml` | 受控检查器与规则元数据 |
| 政策层 | `src/openclaim/templates/policy.yaml` | 制度集、标准参数、条款、清单 |
| 模型层 | `src/openclaim/templates/model.yaml` | Prompt、Provider、JSON Contract |
| 样式层 | `src/openclaim/templates/style.yaml` | 发现项、待决问题、结果渲染 |

模板语法支持 `${variable}`、`${variable|default}`、`${variable|null}`。
列表和字典会保持结构化注入，不会被强制转成字符串。

## 模型层框架

模型层把 Qwen2.5-14B LoRA/INT8 部署方案整合为框架边界，不内置训练器，也不
绑定 HTTP 客户端。模型输出只作为辅助信息，最终裁决始终留在政策/规则引擎。

```text
数据集注册 -> 微调计划 -> 运行时声明 -> 注入网关 -> ModelClient
```

- `openclaim.model.register_dataset` 校验 Alpaca JSON 数组，拦截重复和不完整
  样本，并记录文件 SHA-256。
- `openclaim.model.make_fine_tune_plan` 生成 LoRA/QLoRA SFT 微调计划声明，
  支持 INT8/Q8_0/F16 推理，只做计划，不执行训练。
- `openclaim.model.load_runtime` 校验 OpenAI-compatible/本地运行时声明；
  temperature 上限为 0.1，并拒绝不支持的量化方案。
- `OpenAICompatibleGateway` 只接受外部注入的 transport callable。核心不会隐式
  发起 HTTP、下载模型或解析凭据。
- `ModelClient` 通过网关发送请求，并拒绝 `recommendation`、`risk_level`、
  `confidence`、`final_decision` 等终审字段。
- `build_prompt` / `build_contract` 保持模板驱动，用于字段抽取、待决问答和
  结果转写。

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

脚手架会生成 `model/runtimes.yaml` 运行时配置和 `model/model.yaml` 模板配置。
算术计算留在确定性引擎内，财务数据保持在部署边界内，模型不能给出审批结论。

## 生成一家公司

```bash
openclaim-scaffold companies/example \
  --profile-id example --company "示例公司" \
  --set policy_set_id=EXAMPLE --set title="示例制度" \
  --set version=1 --set effective_date=2026-01-01 --set owner=policy \
  --set rules=[] --set params=[]
```

生成目录结构：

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

生产使用时，建议以 demo profile 为基础，把模板内容替换为目标公司已批准的制度
数据，然后通过 `Profile.load` 加载运行。

## 设计原因

企业报销规则会随公司、子公司、城市和政策版本变化。OpenClaim 将三者分离：

- 公司配置档案：抽取词表、字段路径、条款 ID、费用映射。
- 政策资产：`standards_params.yaml`、规则 YAML、条款 JSONL、检查清单。
- 引擎：受控检查器、AST 白名单条件 DSL、确定性事实构造。

数字阈值不会硬编码进规则，而是引用 `standards_params.yaml` 中的 `param_id`。
缺失、重叠或未批准的政策数据会降级为人工复核，而不是静默通过。

## 快速开始

```bash
pip install -e .[dev]
pytest tests -q
openclaim-evaluate profiles/demo/profile.yaml examples/sample_report.json
```

## 运行时 API

```python
from openclaim.profile import Profile
from openclaim.orchestration import Runner, RunRequest

profile = Profile.load("profiles/demo/profile.yaml")
runner = Runner(profile)
result = runner.run(RunRequest(claim={"fdId": "FD-1"}, report=report))
```

`RunResult` 暴露确定性发现项、降级标记和待决问题。当制度包未批准、参数版本
重叠或必填字段缺失时，不会产生最终审批结论。

## 核心保证

- 分级组歧义会合并成一条待决问题，而不是输出多个噪音告警。
- 人均限额只在确认总人数后进行除法。
- 缺失人数、日期或参数会得到 `unknown/degraded`。
- 规则的 `effective_from` 会按明细行级 `happenDate` 检查。
- 草稿、退役、禁用和词表外规则永远不会参与裁决。
- 条件表达式使用 AST 白名单；禁止 `eval` 和 `exec`。

## 可选扩展

```bash
pip install -e .[verify]
pip install -e .[server]
```

`verify` 启用模型输出 JSON Schema 校验。`server` 预留给可选 HTTP facade；
核心预审保持离线、轻依赖。

## 开发

```bash
pytest tests -q
```

该命令覆盖 Profile、模板、脚手架、模型层框架和运行时测试。

MIT License，详见 `LICENSE`。
