# 审枢 · AuditCore

[English](README.md) | [中文](README.zh-CN.md)

AuditCore 是一个面向后 AI 时代职场生产的财务审批 Agent 架构。它针对 AI 真正
能够承担、而不只是辅助的岗位工作设计，第一个落地场景是费用报销预审。

核心设计是：确定性规则和政策资产让审批结果可审计，后训练微调让模型在字段
抽取、条款理解、边界案例和待决问题处理上显著更准确。两者结合后，可以把一家
公司的制度包转换成可复用、可落地的审批 Agent，而不需要为每家公司修改引擎。

核心代码使用英文，政策资产支持中文，缺失、冲突或未批准的数据会显式降级为
人工复核，而不是静默放行。

## 项目定位

AuditCore 不是“通用模型 + Prompt”的工具封装，而是一个分层审批架构：

1. **接入层**把公司数据接入稳定的运行时边界。
2. **规则层**让硬约束显式、可测试。
3. **政策层**把公司报销制度转换成版本化资产。
4. **模型层**通过后训练/微调提升领域准确率、字段抽取、条款理解和待决问题
   处理能力。
5. **样式层**统一面向员工、审核员和审计方的输出。

微调是架构的一等公民，不是可选装饰。它让模型学会公司专属词表、条款结构、
抽取模式和边界案例，这是通用 Prompt 很难稳定覆盖的。算术、阈值和最终裁决
仍由确定性引擎负责，因此准确性提升不会牺牲可审计性。

本地小权重模型也让后训练真正满足企业数据保密要求。企业可以在自有硬件上完成
微调与部署，把报销单据、发票、条款和运行时数据留在本地，让整个审核流程本地
运行。训练产物只是模型权重或本地服务边界，原始财务数据不出企业部署范围。

最终效果是一个可复用的企业审批 Agent：换一家公司时，只改配置、政策资产、
Prompt、Contract 和微调计划，不改引擎。

## 四层模板

AuditCore 为每个适配边界都提供可复用模板：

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

模型层面向任意本地小权重模型设计，提供与具体模型解耦的后训练、部署和调用
框架边界，不内置训练器，也不绑定 HTTP 客户端。示例文档中的 Qwen2.5-14B
LoRA/INT8 流程只是一个参考示例。团队可以把基座模型替换为其他本地小权重模型，
同时保留同一套 Contract、运行时声明和网关边界。模型输出只作为辅助信息，最终
裁决始终留在政策/规则引擎。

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

企业报销规则会随公司、子公司、城市和政策版本变化。AuditCore 将三者分离：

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

## b-harness 客户端对接

AuditCore 的确定性引擎与模型层框架可直接对接现有 b-harness 桌面客户端，客户端路线
与独立部署路线并存。桥接脚本 `scripts/auditcore_bridge.py` 读取 b-harness/OA 的
规则审计报告，输出与生产预审完全一致的 `prereview/v1.1` 意见，写入
`audit_results/auditcore_prereview/`，客户端无需改动即可回读展示。

**调用方式**

```bash
# 批量生成预审意见（确定性，0 次模型调用）
python scripts/auditcore_bridge.py --root <公司数据根> --sample out/_sample_fds.json

# 合并 b-harness agent 文字为参考项（不参与裁决）
python scripts/auditcore_bridge.py --root <公司数据根> --fd <fdId> \
  --bridge out/agent_<fdId>.json

# 确认（stdin JSON：fdId / mode / finalRecommendation / reason / reviewer）
echo '{"fdId":"<fdId>","mode":"adopt"}' | \
  python scripts/auditcore_bridge.py --root <公司数据根> confirm

# 追问/重算单笔，可启用模型层（OpenAI 兼容网关）
python scripts/auditcore_bridge.py --root <公司数据根> resolve --fd <fdId> \
  --enable-llm --endpoint http://127.0.0.1:11434/v1 --model qwen2.5:7b
```

**客户端开关**

b-harness 侧通过环境变量切换引擎，默认仍走原 `.oa` 生产引擎，切换后行为不变：

- `AUDITCORE_ENGINE=auditcore`：启用 AuditCore 桥接。
- `AUDITCORE_BRIDGE`：`auditcore_bridge.py` 的绝对路径。
- `AUDITCORE_PY`：运行桥接的解释器，需已安装 `openclaim`（不依赖 `.oa` venv）。
- `AUDITCORE_ROOT`：公司数据根（含 `audit_results/` 与 `.oa/`）。

设置后，`chat.mjs` 的预审确认、追问端点改走桥接，`watcher.py` 的预审生成改由
AuditCore 产出；两者均向后兼容，未设置时维持原引擎。

**红线**

`needs_human_review` 恒为 `true`；`recommendation` / `risk_level` / `confidence`
由确定性逻辑决定，模型层只解答软待决问题、不参与裁决。硬阻断与硬降级仍 0 次模型
调用短路，模型不得改判。

## 开发

```bash
pytest tests -q
```

该命令覆盖 Profile、模板、脚手架、模型层框架和运行时测试。

MIT License，详见 `LICENSE`。
