# 02_TECHNICAL_ARCHITECTURE — 技术架构

版本：V1.1.3 · 2026-12-17

## 1. 部署形态

- 单个本地 Docker 容器，docker compose 启动，`restart: unless-stopped`。
- 数据卷：Docker 命名卷挂载到 `/data`（SQLite、备份、存档）；配置：通过根目录 `.env` 注入容器环境变量；不把密钥打进镜像。
- 端口映射：`127.0.0.1:8890:8890`（默认端口 8890，可配置；不得绑定 0.0.0.0）。
- 网络：默认直连；可通过容器环境变量 `HTTP_PROXY` / `HTTPS_PROXY` 配置可达的代理。
- 健康检查：`GET /api/health` 返回进程状态、最近心跳、调度任务状态、对账状态、当前 trading_mode。

## 2. 分层与模块

单向依赖：`web/ui → services → adapters → 外部世界`；`services → storage`。禁止 adapter 反向调 service，禁止前端直接访问外部 API。

### 2.1 adapters（外部适配层）

| 模块 | 职责 |
|---|---|
| `adapters/polymarket_clob.py` | 封装官方 `py-clob-client`：签名、API key 派生、下单、撤单、查挂单、查成交、余额/授权查询；只暴露项目内部 DTO |
| `adapters/polymarket_public.py` | Gamma / CLOB 公共 / Data API v2 只读接口：市场、盘口、价格历史、持仓、成交、用户盈亏等 |
| `adapters/llm.py` | 统一 LLM Provider 接口；按配置角色（primary / secondary / research）路由模型，业务代码不写死模型名；DeepSeek 与 GPT relay 各一个 provider；强制结构化输出 schema 校验与用量记录 |
| `adapters/search.py` | 搜索 API 适配（Tavily/Brave/Serper 或后续选定源） |
| `adapters/clock.py` | 统一 UTC 时间源，便于测试注入 |

要求：所有外部请求带 UA、超时、重试（仅幂等请求自动重试；下单请求重试前必须查询）、限流退避；原始响应落库（脱敏后）。

### 2.2 services（领域服务）

| 服务 | 职责 |
|---|---|
| `AccountService` | 账户、余额、代理钱包信息、对账入口 |
| `CashLedgerService` | 现金账本（append-only）：初始资金、买卖、费用、结算、赎回入账；计算现金余额、挂单冻结、可用余额、总权益；PAPER 与 LIVE 共用规则，LIVE 以交易所余额对账 |
| `MarketService` | 市场元数据、盘口、价格历史、关注列表 |
| `OrderService` | 订单预览（费用/滑点/可买量）、提交、撤单、订单查询；执行订单状态机（05） |
| `ReconciliationService` | 启动/定时/交易前对账：挂单、成交、持仓、外部手动订单；产出不一致事件并触发冻结 |
| `PositionService` | FIFO 批次、成本基础、已实现盈亏、持仓快照 |
| `RiskService` | 所有下单前风控检查（基础 + 组合级）；冻结与总开关 |
| `PredictionService` | 规则解读、概率评估、多模型并列、落库 |
| `CalibrationService` | Brier、Log Loss、校准曲线、分组统计、校准修正（达到样本阈值才启用） |
| `SmartMoneyService` | 钱包画像、EV、稳定性、持仓追踪、群体共识、跟单回测 |
| `ScanService` | 多因子扫描与综合评分、机会榜 |
| `StrategyLabService` | 策略信号、回测引擎、模拟盘账本、策略对比 |
| `ConditionalOrderService` | 本地止盈止损/条件单引擎、重试与冷却 |
| `AlertService` | 提醒生成、去重、每日摘要 |
| `ArchiveService` | 定时存档价格、盘口、成交、持仓快照 |
| `AuditService` | 审计日志 |
| `CostBudgetService` | LLM/搜索调用用量与费用记账（`llm_usage_log`）、月度预算汇总与阈值告警/停用（CST-01）；交易成本归集（`cost_entries`、CST-03）；扫描与决策分层的模型路由（CST-02）：Python 初筛 → DeepSeek Flash → 高价值/分歧时才升级 GPT/Pro |

### 2.3 交易模式（trading_mode）

| 模式 | 行为 |
|---|---|
| `READ_ONLY`（默认） | 只读外部接口；不允许任何订单（含模拟） |
| `PAPER` | 真实行情 + 虚拟账本模拟成交；使用独立 `book_id`，不调用真实下单 |
| `LIVE` | 真实订单；需同时满足：环境变量 `ALLOW_LIVE_TRADING=true` + 用户界面解锁 + 每单确认；全部风控通过；对账状态正常 |

要求：

- 模式切换写审计日志；每次服务重启回到 `LIVE` 需要重新解锁，不得自动进入 `LIVE`。
- `StrategyLabService`（回测/模拟盘）与 `OrderService` 的 LIVE 执行路径之间不得存在直接调用。通过接口边界与启动检查保证：策略/预测服务拿不到 LIVE 下单的句柄。
- 模拟成交规则见 `06_STRATEGY_SPEC.md` §6.4；PAPER 初始资金、资金冻结与余额规则见 `03_DATABASE_SCHEMA.md` §3 与 `05_TRADING_RULES.md` §4.1。
- **LIVE 准入分层**：`LIVE` 解锁接口接受两种用途——`MANUAL`（用户手动下单）与 `AUTOMATED`（策略/条件单/预测驱动）。`MANUAL` 需 Phase 0、Phase 1 验收通过且 A-09 通过；`AUTOMATED` 还需 Phase 4 回测与模拟盘门槛及人工审核、Phase 5 对应验收。任一项缺失时解锁请求被拒。

## 3. 数据流

### 3.1 市场与行情
```
Polymarket 公共接口 ──▶ MarketService ──▶ SQLite(markets/tokens/market_snapshots/orderbook_snapshots)
                                    └──▶ UI / ScanService / ConditionalOrderService
ArchiveService（调度）──▶ 定时拉取并落盘快照
```

### 3.2 交易
```
UI 下单预览 ──▶ OrderService.preview（盘口、费用、滑点、可买/可卖量）
UI 确认 ──▶ RiskService.check ──▶ OrderService.submit（幂等 client_order_id）
        ──▶ CLOB adapter（签名并提交）──▶ 状态机更新
ReconciliationService ◀── WS 推送（若可用）/ 轮询 ──▶ 成交、挂单、持仓
```

### 3.3 预测
```
MarketService(规则/元数据) + search.py + 盘口
   ──▶ PredictionService 构造提示词（带 prompt_version）
   ──▶ LLM provider（结构化 JSON 输出）
   ──▶ schema 校验 ──▶ predictions 落库 ──▶ UI/提醒
结算后 ──▶ CalibrationService 评分 ──▶ prediction_scores
```
预测链路中不存在任何指向 OrderService LIVE 路径的调用。

### 3.4 聪明钱与策略
```
Data API 公开成交/持仓 ──▶ SmartMoneyService（画像、EV、共识）──▶ wallet_profiles / signals
策略信号 ──▶ StrategyLab 回测引擎（历史数据 + 存档快照）
         └─▶ 模拟盘引擎（实时行情）──▶ paper 账本/指标
```

## 4. 调度任务（APScheduler，单实例）

| 任务 | 默认周期（可配置） | 说明 |
|---|---|---|
| 对账 | 30 秒 | 挂单/成交/持仓；启动立即执行一次 |
| 盘口/价格快照 | 价格 1–5 分钟；盘口关注列表 1–5 分钟 | ArchiveService；根据预算配置 |
| 条件单检查 | 5–15 秒 | 仅读取盘口并评估触发条件 |
| 预测评分 | 每小时 | 检查已结算市场并计分 |
| 全市场扫描 | 可配置（默认每日若干次） | 受每日预算上限约束 |
| 每日摘要 | 每日 09:00 北京时间 | 可配置 |

调度作业写入 `job_runs`；连续失败触发告警（AUT-06）。

**单实例约束（MUST）**：Uvicorn 固定 `--workers 1`；docker compose 固定单副本（`replicas: 1`）；进程启动时在 `scheduler_lock` 表获取调度锁并定期刷新 `heartbeat_at`。若发现锁已被其他存活实例持有或心跳未过期，立即失败退出（fail fast），不得双实例同时调度。多 worker / 多副本是禁止的部署方式。

## 5. 网络与代理

- 默认直连外部 API；如部署环境需要代理，设置容器环境变量 `HTTP_PROXY` / `HTTPS_PROXY`（可选 `NO_PROXY`）。
- Python 侧使用 httpx 显式代理配置（`settings.proxy_url`），未配置时直连。
- 外部 API 不可用时告警并保持 `READ_ONLY`。

## 6. 安全设计

- 私钥只从环境变量/只读挂载文件读取到内存签名器；不写数据库；不写日志；异常堆栈需脱敏。
- Web：仅 127.0.0.1；变更接口需 `X-Access-Token`（来自 `.env` 的随机令牌）；静态页无外部 CDN 依赖。
- 无提现/转账接口与代码路径。
- LLM 请求只发送市场公开信息、规则与公开新闻，不发送账户凭据、私钥、访问口令。
- 容器内非 root 用户运行（可行时）；日志输出结构化 JSON 并经过 redaction 过滤器。

## 7. 故障与恢复

- 启动流程：加载配置 → 打开 DB → 迁移 → 启动只读数据服务 → 执行一次全量对账 → 启动调度 → 根据配置决定是否允许 UI 解锁 LIVE。
- 外部接口不可用：停止新的真实订单，保留挂单；告警；恢复后先对账再解锁。
- 对账状态 `MISMATCH`：冻结新订单、写 `risk_events`、提示用户。
- 崩溃重启：对账前不得进入 LIVE。
- SQLite：WAL、foreign_keys=ON、busy_timeout；写操作集中在服务层，避免多写者竞争。

## 8. 配置项（.env，部分）

| 变量 | 说明 | 默认 |
|---|---|---|
| `APP_PORT` | 监听端口 | `8890` |
| `UI_ACCESS_TOKEN` | Web 变更接口口令 | 无默认，必须设置 |
| `POLY_PRIVATE_KEY` 或 `POLY_PRIVATE_KEY_FILE` | 钱包私钥 | 无 |
| `POLY_FUNDER_ADDRESS` | 代理钱包地址 | 无 |
| `POLY_SIGNATURE_TYPE` | 签名类型（Phase 0 确认） | 待定 |
| `HTTP_PROXY` / `HTTPS_PROXY` | 可选 HTTP/HTTPS 代理 | 无（默认直连） |
| `ALLOW_LIVE_TRADING` | 真实交易总闸（默认关） | `false` |
| `DEEPSEEK_API_KEY` | DeepSeek | 无 |
| `GPT_RELAY_BASE_URL` / `GPT_RELAY_API_KEY` | GPT relay | 无 |
| `SEARCH_API_KEY` | 搜索源 | 无 |
| `DB_PATH` | SQLite 路径 | `/data/polymarket.db` |
| 风控/扫描/阈值 | 见 05、06 配置节 | 均不得硬编码 |
| `monthly_ai_budget_cny` / `budget_warn_ratio` | LLM+搜索月度预算与告警比例（CST-01） | 设计预算 ¥50–100/月，告警 80% |
| `llm_roles` / `gpt_escalation_policy` | LLM 角色配置：primary / secondary / research 的 provider、model、启用状态与升级触发阈值（CST-02、`04` §2.1） | 示例：primary=deepseek-flash；secondary=gpt-6.2-sol；research=gpt-6.3-astra（enabled=false）；阈值配置化 |

## 9. 版本与依赖

- `requirements.lock` 固定精确版本；Phase 0 实测后把经测试版本记录到 `04_API_SPECIFICATION.md`。
- Python 目标 3.12；若 `py-clob-client` 在 3.12 不兼容，记录证据后再调整。
- 数据库迁移用 Alembic，每个版本单向可升级；数据变更必须可回滚或有备份步骤。
