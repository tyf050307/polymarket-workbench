# AGENTS.md — Polymarket 交易预测程序

本文件是所有编程 Agent（Claude Code、Codex、ChatGPT、DeepSeek 等）进入本仓库时必须先读的入口。

> 注意：不是所有工具都会自动读取本文件。若你的工具未自动加载，请在任务提示中要求先读 `README.md` 与 `00_MASTER_SPEC.md`。

## 开工前必须阅读

1. `00_MASTER_SPEC.md` — 项目总纲与不可违反的约束
2. `07_AI_DEVELOPMENT_RULES.md` — 开发纪律
3. 本次任务涉及的模块文档（见下表）
4. 当前代码与数据库结构（代码尚未创建时跳过）

## 文档索引

| 文件 | 内容 |
|---|---|
| `00_MASTER_SPEC.md` | 项目总纲、核心不变量、事实/假设登记 |
| `01_PRODUCT_REQUIREMENTS.md` | 产品需求与功能清单 |
| `02_TECHNICAL_ARCHITECTURE.md` | 技术架构、模块边界、数据流 |
| `03_DATABASE_SCHEMA.md` | 数据表、字段与更新规则 |
| `04_API_SPECIFICATION.md` | Polymarket 外部接口、内部 API、外部依赖 |
| `05_TRADING_RULES.md` | 订单状态机、手续费、风控、条件单 |
| `06_STRATEGY_SPEC.md` | EV、ROI、Edge、Brier、扫描、聪明钱、策略实验室的统一口径 |
| `07_AI_DEVELOPMENT_RULES.md` | 所有 AI 必须遵守的开发规则 |
| `08_TESTING_ACCEPTANCE.md` | 测试标准与各 Phase 验收条件 |
| `10_SMART_MONEY_REFERENCE.md` | 聪明钱观察名单快照（仅参考，不是候选池） |
| `11_AI_TRADING_SPEC.md` | AI 自动交易（Phase 6 首版 PAPER）：预算授权、交易计划闸门、止盈止损退出、决策日志 |
| `CHANGELOG.md` | 文档与版本变更记录 |

## 硬约束（违反任何一条即视为无效改动）

- 不得把私钥、API Key 写进代码、日志、Git 或发送给任何 LLM。
- 默认只读；真实下单分层准入（`00_MASTER_SPEC.md` §3.16、`08_TESTING_ACCEPTANCE.md` §2.5）：手动 LIVE 需 Phase 0/1 验收通过并经用户明确授权；自动化/策略 LIVE 另需 Phase 4/5 门槛与人工审核；`ALLOW_LIVE_TRADING` 默认关闭；Phase 0 未证明 A-09 前 LIVE 禁用。
- LLM 预测、策略信号不得直接触发真实订单。
- 金额、价格、股数一律用 `Decimal`，不得用浮点数做资金计算。
- 所有指标必须使用 `06_STRATEGY_SPEC.md` 的统一公式，不得另起口径。
- 不得在验证前把 `00_MASTER_SPEC.md` 中「待验证 / 假设」条目当作事实使用。
- 不得擅自修改公共接口或扩大范围；发现需求冲突先报告。
- 改动必须更新测试、文档与 `CHANGELOG.md`，未测试不得标记完成。
- 文档之间如有冲突，以 `00_MASTER_SPEC.md` 为准；仍无法解决则停下并报告，不得猜测。

## 当前状态

请以 [README](README.md) 的公开版说明为准。
