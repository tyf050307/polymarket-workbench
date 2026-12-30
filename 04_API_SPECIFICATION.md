# 04_API_SPECIFICATION — 接口与外部依赖

版本：V1.1.3 · 2026-12-17

状态标记：**已验证 / 待验证 / 假设**。Phase 0 必须逐项实测并在此更新实测结论、字段样本与版本号。**不得凭训练记忆补全接口细节。**

## 1. Polymarket 外部接口

### 1.1 只读公共接口（已验证的端点范围，Phase 0 复核字段）

| 来源 | Base URL | 用途 |
|---|---|---|
| Gamma API | `https://gamma-api.polymarket.com` | 市场/事件元数据（`/markets`、`/events`、`/public-search`、`/tags`） |
| CLOB 公共 | `https://clob.polymarket.com` | 盘口与行情（`/book?token_id=`、`/midpoint`、`/spread`、`/last-trade-price`） |
| Data API v2 | `https://data-api.polymarket.com/v2/*` | 价格历史、holders、trades、oi、positions、leaderboard、user-pnl、value |

已知要点（**已验证，2026-12-16 用户实测；Phase 0 以实际响应复核**）：

- Gamma：`outcomePrices`、`clobTokenIds` 是 JSON 字符串，需要二次解析；含 `feesEnabled`、`feeType`、`feeSchedule`、`orderMinSize`。
- CLOB 公共请求需要带浏览器类 `User-Agent`，默认 Python UA 会 403。
- Data API v2：统一 `{"data": ...}` 返回；使用 cursor 分页（无 offset）；v1 已下线。
- `endDate` 为 UTC；美东 23:59 对应次日北京时间 12:59（夏令时 11:59）。
- `/prices-history` 在 CLOB 公共接口已下线；价格历史走 Data API v2。

### 1.2 交易接口（CLOB，鉴权）— **待验证**

- 使用官方 `py-clob-client` 封装；不手写签名协议。
- 认证层级（假设，Phase 0 核对 SDK 版本行为）：
  - L1：钱包私钥本地签名（EIP-712 订单 / 派生 API 凭据）
  - L2：API Key 三件套（apiKey/secret/passphrase）请求签名，HMAC
- 订单参数必须来自市场元数据：`tick_size`、`min_order_size`、`neg_risk`、费率。
- Phase 0 需要确认并记录：
  1. `py-clob-client` 版本、Python 3.12 兼容性、pUSD 抵押支持（A-02）。
  2. 签名类型与 funder（A-01）。
  3. 下单是否需要 `neg_risk` 等额外字段及其取值。
  4. **订单唯一识别与对账（A-09 硬门槛）**：订单是否支持客户端自定义 ID；若不支持，是否存在可靠的等价映射（用返回的订单 ID、挂单快照与成交记录在超时后唯一确定一笔提交）。**若无法证明可靠唯一识别与对账，LIVE 保持禁用、不得启用自动重试、不得通过 LIVE 验收。**
  5. 成交回报中 `fee` 的币种、精度与扣费口径（A-07）。
  6. 撤单、查挂单、查成交、余额/授权查询的确切方法与返回结构。
  7. 赎回方式：官方代付或链上调用（A-04）。
  8. WebSocket 用户频道是否可用（A-06）；不可用则轮询对账。
  9. 市场最小下单量与当前资金约束：`min_order_size × price + fee` 是否可负担；预览时如何处理不可负担。

### 1.3 请求纪律

- 超时：公共读 10–20s；交易提交 20–30s；LLM 60s+。全部可配置。
- 重试：仅幂等请求（GET）自动指数退避 + 抖动；429/5xx 优先退避并读 `Retry-After`（若有）。
- **POST 下单不得盲重试**：超时/5xx → 标记 `UNKNOWN` → 先查挂单/成交/订单状态对账，确认未成交再决定是否重发。
- 所有外部原始响应脱敏后落库；记录 endpoint、耗时、状态码。
- 时间以 UTC 存储；模块边界统一转换。

## 2. LLM 与搜索

| 服务 | 接入方式 | 说明 |
|---|---|---|
| DeepSeek | OpenAI 兼容接口，`DEEPSEEK_API_KEY` | 已有 |
| GPT relay | OpenAI 兼容 `/v1/chat/completions` 中转站，地址与密钥通过 `GPT_RELAY_BASE_URL` / `GPT_RELAY_API_KEY` 环境变量配置（不入库） | 可选；模型分组可用性因服务商而异 |
| DeepSeek 联网搜索（Search API） | 适配器 `app/adapters/deepseek_search.py`；`POST https://api.deepseek.com/v1/tools/search`（Bearer `DEEPSEEK_API_KEY`）；Body `{query,count,ori_question}` | **已验证（2026-12-21）**：每次 AI 交易判断由程序调用**最多 1 次（硬上限）**，count 默认 5（1–10）；返回 `results[{rerank_score,title,url,snippet,summary,date,site_name,authority}]`，实测 0.5–0.8s；按成功请求计费 $0.75/1000 次（约 0.0054 元/次，不按 token 计搜索费），注入模型的 search_results 计入模型 input token；模型只能返回 `cited_sources:[index]` 引用，程序校验索引存在性并区分「支持结论的引用」与「搜索候选」；408/429/5xx 重试一次。DeepSeek 服务端工具 `deepseek_web_search` 仍保留在 `llm.py` 适配器中可选，但 AI 交易不再使用（无法硬限搜索次数、无法逐条核对引用） |
| 第三方搜索 API | 适配器 `adapters/search.py` | 暂未接入（候选：Tavily / 博查 / Brave / Exa 等）；仅当内置搜索质量不足时再评估 |

### 2.1 统一 LLM Provider 接口与模型分层（MUST）

**业务代码不得写死任何模型名称或供应商**；所有模型选择通过配置，按逻辑角色（role）路由。**以下是暂定初始配置，仅作参考、不是锁定决策**；模型、供应商、触发阈值与定价表均可随时通过配置更换（无需改代码），开工前以官方文档与账户实测为准：

```yaml
llm:
  primary:                       # 第一层：日常分析引擎
    provider: deepseek
    model: deepseek-flash        # 按官方 API 实际模型名确认
    enabled: true
  secondary:                     # 第二层：独立复核引擎（按需）
    provider: gpt_relay
    model: gpt-6.2-sol           # relay 列表中已有该模型；需验证当前 key 分组可用
    enabled: true
    triggers:                    # 以下均为配置化示例阈值，不得硬编码
      min_abs_edge: 0.08
      high_value_notional_usd: 5
      max_model_uncertainty: 0.20
      max_disagreement: 0.15
  research:                      # 第三层：研究引擎（默认关闭，仅手动按需）
    provider: gpt_relay
    model: gpt-6.3-astra
    enabled: false
```

> 部署配置说明（2026-12-19，用户指定）：本机部署不使用 GPT relay、不使用 pro 模型；`app_config.llm_roles` 实际配置为 primary / secondary / research 全部 `provider=deepseek, model=deepseek-flash`（research 默认 disabled）。以下 YAML 为规格中的原始示例，保留作为配置结构参考。

规则：

- 三层职责：`primary` 负责常规盘口初析、新闻/事件归纳、概率估计、风险提取与结构化 JSON；`secondary` 只分析满足触发条件（DeepSeek 概率与市场隐含概率差距大、高价值盘口、不确定性大、可能存在逻辑漏洞等）的盘口，**不做全市场重复分析**；`research` 仅用于复杂策略研究、重大分歧研究、回测结果解释、架构审查，不进入日常自动流程。
- 所有 role 的 provider/model/prompt_version 与配置哈希必须记录到 `llm_usage_log` / `predictions`；更换模型只改配置，不改业务代码。
- 触发阈值、模型名称、定价表全部可配置；定价表带 `pricing_version`，估算费用只作预算管理（CST-01）。
- DeepSeek 与 GPT relay 均为 OpenAI 兼容 `/v1/chat/completions` 风格接入（以实测为准）；统一 provider 接口负责 JSON schema 校验、重试一次、费用估算与错误归一化。
- **模型能力不预设**：是否长期使用某个模型由 `06_STRATEGY_SPEC.md` §4 的记分板（Brier / Log Loss / Calibration / 扣费后 Net Edge / 模拟 ROI / 最大回撤）在足够已结算样本后决定，不按厂商榜单决定。
- 研究模型（如 GPT-6.3 Astra、Claude Fable 5.2 等更高价模型）默认不采购/不启用，只有明确研究需求时手动调用；备用模型（如 Claude Sonnet 5.5）同样不默认启用。
- 状态记录：`gpt-6.3-astra` 已实测（2026-12-17 经 HK 节点可对话，F-03）；`gpt-6.2-sol` 在当前 relay 列表中但分组可用性待验证；DeepSeek 官方 API 模型名为 `deepseek-flash`（已实测）；DeepSeek 服务端联网搜索 `deepseek_web_search` 已实测（2026-12-21）。

LLM 输出强制 JSON schema（见 `06_STRATEGY_SPEC.md` §7），校验失败的重试一次后丢弃并记录；**LLM 任何输出都不得直接成单**。发往 LLM 的内容只包含公开市场信息、规则与公开新闻，不含账户凭据/私钥/访问口令。

## 3. 内部 HTTP API（FastAPI，给本地 UI 用）

统一响应：成功 `{"data": ...}`；失败 `{"error": {"code": "...", "message": "...", "details": ...}}`。
变更类请求需请求头 `X-Access-Token`（与 `.env` 中 `UI_ACCESS_TOKEN` 一致）。
仅限 `127.0.0.1` 访问。

| 方法与路径 | 说明 |
|---|---|
| `GET /api/health` | 进程、心跳、模式、对账状态、调度状态 |
| `GET /api/account` | 余额、持仓、盈亏、权限状态（含 `live_wallet` 真实账户只读快照） |
| `GET /api/account/live` | 真实账户只读快照：pUSD 现金（CLOB）、持仓与市值（Data API v2）；`refresh=true` 强制刷新；15 秒缓存（`live_account_cache_sec`），外部失败返回错误字段/旧快照 |
| `GET /api/cash` / `GET /api/cash/ledger` | 现金账本汇总：cash_balance、reserved_cash、available_cash、total_equity；流水明细（按 book 过滤） |
| `GET /api/markets` / `GET /api/markets/{id}` | 列表/筛选/搜索；详情、盘口、规则、到期。`yes_price` / `no_price` 分别按 Gamma 缓存的 `outcomes` 与 `outcomePrices` 对应读取；为 0–1 的十进制字符串，缺失或无效时为 `null`，不互相补算，不代表实时可成交价。`price_change_24h` 保留原义，界面标在 YES 一侧。 |
| `GET /api/market-groups` | 主盘口分组；`markets` 与 `hot_market` 中的市场对象同样提供独立的 `yes_price` / `no_price`。 |
| `GET /api/markets/{id}/book` | 盘口深度、价差、`ts_ms`（毫秒时间戳）、`source`（`LIVE`：交易所响应；`SNAPSHOT`：历史回退，只作参考，不自动填价） |
| `GET /api/account/live/position-check` | 需访问口令；`token_id` 可选。按最新真实持仓和新鲜买盘检查止损与止盈复核条件，估算买盘覆盖量及扣费回款；不创建、修改或提交任何订单。 |
| `GET /api/markets/{id}/history` | 价格历史 |
| `POST /api/orders/preview` | 预览订单（不落单）：旧字段保持原义；新增 `immediate_estimate`（新鲜盘口按限价和订单类型估算的成交量、均价、费用、买入支出或卖出净回款）和 `size_reference`（按可用现金或可卖股数折算，受单笔上限、风控和最小股数约束）。盘口不可用、过期或来自快照时，两字段为空。 |
| `POST /api/orders` | 提交订单（需 `confirm: true`；LIVE 模式需解锁）；幂等 |
| `GET /api/orders` / `DELETE /api/orders/{id}` / `DELETE /api/orders` | 挂单查询/撤单/全撤 |
| `GET /api/trades` | 成交记录与费用统计 |
| `GET /api/positions` / `GET /api/redemptions` | 持仓、赎回状态 |
| `POST /api/predictions` | 触发对一个市场的预测（`market_id`；可选 `roles: ["primary","secondary"]`，省略则默认路由：primary + 满足触发条件时 secondary）；事件概率 + 规则解读；不触发下单 |
| `GET /api/predictions` / `GET /api/scoreboard` | 预测列表（含 score）、Brier/LogLoss/校准曲线/分箱/校准修正/模拟 ROI/最大回撤；`POST /api/scoreboard/score` 手动评分；`DELETE /api/predictions/{id}` 删除单条（含评分）、`DELETE /api/predictions` 清空（可选 `market_id`），需口令并写审计 |
| `GET /api/calendar` | 到期日历：持仓到期时间（北京时间）、剩余小时、即将到期标记 |
| `POST /api/settlement/run` | 手动触发结算检测（PAPER 自动结算；LIVE 生成赎回记录）与到期提醒 |
| `POST /api/redemptions/{id}/status` | 赎回状态流转（DETECTED→REDEEMABLE→SUBMITTED→CONFIRMED/FAILED；人工确认，不自动链上赎回） |
| `GET /api/costs/usage` | LLM 用量明细与月度预算状态（OK/WARN/EXCEEDED） |
| `GET /api/smart-money/wallets` | 钱包画像列表（候选标记、sample_status、EV/ROI/胜率/盈亏比/回撤/集中度、观察名单时效） |
| `GET /api/smart-money/reference` | 参考观察名单（10_SMART_MONEY_REFERENCE 的 8 个优秀钱包）：擅长板块、结论/注意事项、最近 BUY 成交、当前公开持仓快照（须注册在 `/api/smart-money/{address}` 之前） |
| `POST /api/smart-money/reference/refresh` | 拉取 8 个参考钱包最新公开成交与持仓（需口令；写审计 `SMART_MONEY_REFERENCE_REFRESHED`） |
| `GET /api/smart-money/{address}` | 钱包详情：完整 metrics、数据完整性、持仓快照、信号事件；`DELETE /api/smart-money/{address}` 删除该钱包研究数据（画像/成交/持仓/带钱包信号）；`DELETE /api/smart-money` 清空全部聪明钱研究数据（含共识信号），均需口令并写审计 |
| `POST /api/smart-money/refresh` | 发现并/或刷新钱包画像（`wallets` 或 `condition_id`；从市场成交发现，不用排行榜） |
| `POST /api/smart-money/{address}/follow-backtest` | 跟单回测（存档价格，信号时间+延迟后成交，无前视偏差） |
| `POST /api/smart-money/consensus/run` | 计算合格候选钱包群体共识信号 |
| `GET /api/ai-trading` | 独立 AI 模拟账本概览；`can_authorize` 表示可否开启新授权，`prior_open_positions` 为历史授权未平仓。`plans[].judgment` 返回模型选边、该方向概率、反证、参考买入均价与提示词版本（旧版记录此字段为空）；`exit_watch` 返回后台检查状态 `DISABLED/ENABLED/UNAVAILABLE`、当前调度间隔、最近完成时间与等待原因计数。 |
| `POST /api/ai-trading/{authorize,pause,resume,run,exits}` | 需口令，仅操作 AI 模拟账本；`run` 手动找机会并检查退出，`exits` 检查所有 AI 模拟仓且不调用模型。同一进程正在处理模拟仓写入时返回 409。 |
| `DELETE /api/ai-trading/judgments[/{market_id}]` / `DELETE /api/ai-trading/decisions` | 需口令；清理当前授权的判断显示或可清理决策（不删执行依据、成交和风控审计）；返回最新概览及 `deleted`。概览判断按子盘口保留最新可见结果。 |
| `DELETE /api/scan` / `DELETE /api/alerts/read` | 需口令；清空扫描缓存或隐藏已读 INFO 提醒，保留提醒去重键，返回 `deleted`。 |
| `GET /api/scan` / `POST /api/scan/run` | 本地市场扫描（仅读取上次缓存结果，无缓存返回 `null`）/ 运行多因子扫描（`enrich_llm` 可对重点候选调用 primary LLM；纯 Python 初筛不调 LLM）。返回 `scope`（仅本地缓存市场范围/取样）、`reviewable_items`/`watch_items`/`excluded_items` 三组、`reason_counts`/`reason_labels`、`status`（REVIEWABLE/WATCH/EXCLUDED）；YES/NO 分别按各自盘口评估 |
| `GET /api/strategies` / `POST /api/strategies/{id}/generate` / `GET /api/strategies/signals` | 策略列表与信号生成/查询（策略只输出信号，不下单）；`DELETE /api/strategies/signals/{id}` 删除单条、`DELETE /api/strategies/signals` 清空（可选 `strategy_id`） |
| `POST /api/backtests` / `GET /api/backtests/{id}` | 运行/查询历史回测（计入手续费与保守滑点、无前视偏差、样本不足标 INSUFFICIENT_SAMPLE）。严格结果 `trades`/`metrics` 只含信号时间之后的存档价格入场；使用 `ref_price` 的样本单独放在 `exploratory_trades`/`exploratory_metrics`；`data_coverage` 提供信号总数、严格/回退样本数、跳过原因、数据覆盖率、估算成交比例。`GET /api/backtests` 列出最近记录；`DELETE /api/backtests/{id}` / `DELETE /api/backtests` 删除单条/清空 |
| `GET/POST /api/conditional-orders`、`DELETE /api/conditional-orders/{id}`、`POST /api/conditional-orders/run` | 本地止盈止损条件单：创建/列表/取消/立即检查；默认只提醒，`auto_execute_enabled=true` 才自动 FAK 卖出；止损双触发器 OR/AND |
| `POST /api/protective-orders` | 保护性挂单（GTC 限价卖单，默认关闭；与本地条件单互斥防双卖） |
| `POST /api/alerts/daily-summary` | 立即生成每日摘要并写入提醒（按北京日期去重） |
| `GET /api/smart-money/wallets` / `GET /api/smart-money/{address}` | 钱包画像与追踪 |
| `POST /api/smart-money/refresh` | 重算画像（受预算限制） |
| `GET /api/scan` / `POST /api/scan/run` | 机会榜与触发扫描 |
| `GET /api/strategies` / `POST /api/backtests` / `GET /api/backtests/{id}` | 策略与回测 |
| `GET /api/alerts` / `POST /api/alerts/{id}/read` | 提醒 |
| `GET /api/costs/summary` / `GET /api/costs/usage` | 月度 LLM/搜索费用汇总、预算阈值状态与调用明细；交易费用/充提费用归集 |
| `POST /api/mode/unlock-live` / `POST /api/mode/lock` | 解锁/锁定 LIVE（写审计日志；解锁需要令牌 + 环境变量允许 + 对应准入模式 `scope: MANUAL/AUTOMATED` 满足 `02` §2.3 条件）。解锁前先做 LIVE 账本初始化：账本为空时以交易所 pUSD 余额写入初始 `ADJUSTMENT`，从 Data API 同步当前真实持仓为 SYSTEM FIFO 占位（不重复扣现金）；随后执行一次交易所对账，对账不一致或外部接口失败则回滚并保持 `READ_ONLY`。成功后返回 `reconcile` 报告 |
| `POST /api/kill-switch` | 冻结/解冻所有新订单（写审计日志） |
| `GET /api/settings` / `PUT /api/settings` | 可调配置（不返回密钥；不回显私钥） |

错误码（至少）：`UNAUTHORIZED`、`READ_ONLY_MODE`、`LIVE_LOCKED`、`RECON_MISMATCH`、`RISK_REJECTED`（details 含具体规则）、`INVALID_ORDER`、`INSUFFICIENT_BALANCE`、`INSUFFICIENT_FUNDS_FOR_MIN_SIZE`（资金不足以满足市场最小下单量）、`INSUFFICIENT_SHARES`、`EXCHANGE_ERROR`、`ORDER_IDENTITY_UNVERIFIED`（A-09 未通过，LIVE 禁用）、`NOT_FOUND`、`CONFLICT`。

## 4. 依赖与版本记录表（Phase 0 填写）

| 组件 | 版本 | 验证状态 |
|---|---|---|
| Python | 3.12.14 | 已验证（Phase 0 2026-12-19，venv） |
| `py-clob-client-v2` | 1.2.3（`requirements.lock` 精确锁定） | 已验证：PyPI 官方包可安装、3.12 兼容、离线签名可用；旧 `py-clob-client` 最新 0.34.6（2026-02-19），不采用 |
| FastAPI / Pydantic / SQLAlchemy / Alembic / httpx / APScheduler / Uvicorn | fastapi 0.168.3 / pydantic 2.14.4 / sqlalchemy 2.1.10 / alembic 1.20.1 / httpx 0.29.0 / apscheduler 3.11.3 / uvicorn 0.58.0 | 已验证（`requirements.lock`，测试 48 passed） |
| Polymarket CLOB API 行为 | 只读实测：/ok /time /book /midpoint /spread /last-trade-price /tick-size /neg-risk /fee-rate 200；Gamma closed=true 必需、condition_ids 重复参数 | 已实测（只读）；下单行为待 LIVE smoke |
| Data API v2 字段样本 | `tests/fixtures/polymarket/`（leaderboard/positions/trades/prices-history/events/markets/book） | 已验证（23 个公开路径；openapi 22 paths） |
| pUSD 抵押与赎回流程 | — | 待验证（需账户凭据） |

### 4.1 Phase 0 实测补充（2026-12-19）

- Gamma 公共接口字段：`orderPriceMinTickSize`、`orderMinSize`、`negRisk`、`feesEnabled`、`feeType`、`feeSchedule`（`{exponent, rate, takerOnly, rebateRate}`）、`makerBaseFee`、`takerBaseFee`（基点）、`clobTokenIds` 与 `outcomePrices` 为 JSON 字符串。
- CLOB：默认 Python UA 本次实测返回 200（此前记录 403）；客户端仍固定发送浏览器 UA 以稳健。
- `py-clob-client-v2` 方法：`derive_api_key` / `create_order` / `create_and_post_order` / `post_order` / `cancel_order` / `get_order` / `get_open_orders` / `get_trades` / `get_balance_allowance` / `update_balance_allowance` / `get_tick_size` / `get_neg_risk` / `get_fee_rate_bps`。
- `OrderArgsV2` 字段：`token_id, price, size, side, expiration, builder_code, metadata, user_usdc_balance, position_id`（无 `client_order_id`；`metadata` 为 bytes32）。
- 签名类型枚举：`EOA=0, POLY_PROXY=1, POLY_GNOSIS_SAFE=2, POLY_1271=3`。
- 订单唯一识别（A-09）候选机制：本地订单 UUID 编码进 `metadata` bytes32；并在提交前本地计算订单哈希用于超时后查询对账。**未经实单证明，LIVE 禁用。**

### 4.2 Phase 0 账户只读实测（历史记录；账户探针和原始报告不在公开版中）

- 签名 EOA：由 `POLY_PRIVATE_KEY` 推导（地址已脱敏）。
- 代理/存款钱包（funder）：通过 `POLY_FUNDER_ADDRESS` 配置（地址已脱敏）。
- 签名类型：`POLY_SIGNATURE_TYPE=3`（POLY_1271）。仅 sig=3 时 `get_balance_allowance(COLLATERAL)` 返回非零余额；sig=0/1/2 返回 0。
- L1 私钥签名 `derive_api_key` 成功（L2 凭据仅驻内存，未落盘/未打印）。
- pUSD 现金余额：非零（具体数值已脱敏）。
- 持仓：Data API `/v2/positions` 正常返回（具体持仓、数量与市值已脱敏）。
- 挂单：`get_open_orders` 0 条；历史成交：CLOB `get_trades` 与 Data API `/v2/trades` 返回一致（具体条数已脱敏）。
- 真实下单调用：0 次（账户只读实测阶段）。

### 4.3 A-09 订单唯一识别与对账 — LIVE smoke 实测（2026-12-19，用户批准）

- 订单：某政治类盘口 YES，BUY 最小股数（5 股），限价挂在买一价（不主动吃单，具体市场与价格已脱敏）。
- 机制：提交前用 `ExchangeOrderBuilderV2` 本地计算 EIP-712 订单哈希；提交后交易所返回 `orderID` **完全等于本地哈希**（哈希已脱敏）。
- 回执丢失模拟：`get_order(本地哈希)` 返回该订单，`status=LIVE`；`get_open_orders` 可见该单。
- 撤单：`cancel_order` 成功 → 交易所 `get_order` status=CANCELED，挂单列表归零；pUSD 余额前后不变。
- 结论：**A-09 已验证**；实现上订单表保存 `local_order_hash`，UNKNOWN 订单对账时按本地哈希查询裁决，绝不重发。
- 残留限制：本次未触发成交，实际成交回报中的 `fee`/流动性角色字段（A-07）仍待后续实单成交验证；A-04 赎回方式、A-06 WebSocket 待验证。

所有 `PIN_ON_PHASE0` 必须在安装测试后写入 `requirements.lock` 并同步到本表。
