# 03_DATABASE_SCHEMA — 数据库结构

版本：V1.1.3 · 2026-12-17
数据库：SQLite（WAL、foreign_keys=ON）

## 1. 通用约定

- 主键：`id TEXT`（UUID4）；业务唯一键用 `UNIQUE` 约束。
- 时间：`TEXT`，UTC ISO-8601，例：`2026-12-17T12:30:00.000Z`。界面显示北京时间。禁止无时区字符串。
- 精确数值：金额、价格、股数、概率统一 `TEXT` 十进制字符串（如 `"0.5500"`），程序内用 `Decimal`。**禁止 REAL 存资金数据。**
- 枚举：`TEXT` + `CHECK (col IN (...))`。
- 布尔：`INTEGER` 0/1。
- 外部原始数据：`raw_json TEXT`（脱敏后原样保存）。
- 所有表默认 `created_at TEXT NOT NULL`；可变表有 `updated_at TEXT NOT NULL`。
- 外键必须开启；删除策略默认 `RESTRICT`，审计/历史表不物理删除。
- 任何表结构变更必须带 Alembic 迁移与迁移说明。

## 2. 核心表

### 2.1 系统与配置

**schema_migrations** — Alembic 管理，`version TEXT PK, applied_at TEXT`。

**app_config** — 可调参数（阈值、权重、预算等）
`key TEXT PK, value_json TEXT, description TEXT, updated_at TEXT`

**app_config_history** — 配置变更审计
`id PK, key, old_value_json, new_value_json, changed_by, changed_at`

**audit_log** — 资金与安全审计
`id PK, ts, actor, action, entity_type, entity_id, details_json`
索引：`(entity_type, entity_id)`, `(ts)`

**job_runs** — 调度与存档任务
`id PK, job_name, started_at, finished_at, status(RUNNING/SUCCESS/FAILED), error, stats_json`
索引：`(job_name, started_at)`

### 2.2 账户与市场

**trading_books**
`id PK, mode CHECK(READ_ONLY/PAPER/LIVE), strategy_id NULL, name, initial_capital TEXT NULL, base_currency TEXT DEFAULT 'USDC', created_at, is_active INTEGER`
约束：`LIVE` 只能有一个 active 账号账本；每个策略一个 `PAPER` 账本；`PAPER` 账本必须有 `initial_capital > 0` 且创建时写入一条 `cash_ledger(entry_type=INITIAL_CAPITAL)`。

**scheduler_lock**（单实例调度锁）
`lock_name TEXT PK, owner_id TEXT, acquired_at TEXT, heartbeat_at TEXT`

**llm_usage_log**（LLM/搜索调用与费用记账，CST-01）
`id PK, ts TEXT, provider, model_name, role TEXT NULL（Phase 2 迁移 c3d4e5f6a7b8）, config_hash TEXT NULL, purpose CHECK(SCAN/PREDICTION/RULE_READ/NEWS/OTHER), market_id TEXT NULL, input_tokens INTEGER NULL, cached_input_tokens INTEGER NULL, output_tokens INTEGER NULL, search_requests INTEGER NULL, estimated_cost TEXT, currency TEXT, cost_source CHECK(PRICING_TABLE/API_REPORT), pricing_version TEXT, status CHECK(SUCCESS/ERROR), error TEXT NULL, created_at`
索引：`(ts)`、`(provider, model_name, ts)`、`(market_id)`
规则：每次 LLM/搜索请求结束即写入；月度汇总按 UTC 月或本地月（口径记录在配置中）统计；`estimated_cost` 仅用于预算控制，实际账单为准；达到预算阈值写 `risk_events`/告警。

**cost_entries**（交易与外部成本明细，CST-03）
`id PK, ts TEXT, book_id TEXT NULL, category CHECK(TRADE_FEE/CHAIN_GAS/ONRAMP/OFFRAMP/SEARCH_API/LLM_API/OTHER), amount TEXT, currency TEXT, ref_type TEXT NULL, ref_id TEXT NULL, details_json TEXT, source CHECK(ACTUAL/DOCUMENTED/ESTIMATED), created_at`
索引：`(book_id, ts)`、`(category, ts)`、`(ref_type, ref_id)`
规则：`trades.fee` 为成交回报的实际手续费并用于已实现盈亏；`cost_entries(TRADE_FEE)` 记录同一费用的 `feeSchedule` 快照、`liquidity_role`、费率等审计信息，用于成本报表，不得在盈亏中再次扣除；充提/链上费用按已知的 `ACTUAL/DOCUMENTED` 金额入账，未知记为 `ESTIMATED` 并标注。

**accounts**
`id PK, address TEXT UNIQUE, account_type, signature_type INTEGER, funder_address, is_active INTEGER, created_at, updated_at`
不存私钥。`funder_address` 为代理钱包地址。

**markets**
`id PK`（condition_id）、`event_id, slug, question, question_zh TEXT NULL（展示用中文译名，由翻译服务生成，原文 question 不改动；迁移 a1b2c3d4e5f6）, category, neg_risk INTEGER, tick_size TEXT, min_order_size TEXT, end_date_utc TEXT, rules_text TEXT, resolution_source TEXT, fees_enabled INTEGER, fee_rate TEXT, fee_type TEXT, fee_schedule_json TEXT, status(OPEN/CLOSED/RESOLVED/UNKNOWN), resolved_outcome TEXT NULL, is_archived INTEGER, raw_json TEXT, updated_at`
索引：`(status)`, `(end_date_utc)`, `(event_id)`, `(category)`

**market_tokens**
`token_id TEXT PK, market_id TEXT FK, outcome CHECK(YES/NO), outcome_index INTEGER, created_at`
索引：`(market_id)`

### 2.3 订单与成交

**orders**
`id PK, client_order_id TEXT UNIQUE, exchange_order_id TEXT UNIQUE NULL, book_id FK, market_id FK, token_id FK, outcome, side CHECK(BUY/SELL), order_type CHECK(GTC/GTD/FOK/FAK), price TEXT, size TEXT, filled_size TEXT DEFAULT '0', avg_fill_price TEXT NULL, fee_paid TEXT DEFAULT '0', expiration_utc TEXT NULL, status TEXT, source CHECK(APP/WEB_EXTERNAL/SYSTEM), simulated INTEGER, submitted_at NULL, last_error TEXT NULL, raw_json TEXT, created_at, updated_at`
索引：`(status)`, `(market_id)`, `(token_id)`, `(created_at)`
状态枚举与转换见 `05_TRADING_RULES.md` §3。

**order_events**（订单状态迁移审计）
`id PK, order_id FK, from_status TEXT NULL, to_status TEXT, reason TEXT, exchange_payload_json TEXT NULL, created_at`
索引：`(order_id, created_at)`

**trades**
`id PK, exchange_trade_id TEXT UNIQUE NULL, order_id FK NULL, book_id FK, market_id FK, token_id FK, outcome, side, price TEXT, size TEXT, fee TEXT, fee_asset TEXT, liquidity_role CHECK(TAKER/MAKER/UNKNOWN), source CHECK(APP/WEB_EXTERNAL/SYSTEM), simulated INTEGER, traded_at TEXT, raw_json TEXT, created_at`
索引：`(market_id, traded_at)`, `(token_id, traded_at)`, `(order_id)`

### 2.4 持仓与盈亏

**position_lots**（FIFO 成本追踪）
`id PK, book_id FK, token_id FK, open_trade_id FK, qty_opened TEXT, qty_remaining TEXT, unit_cost TEXT, opened_at TEXT`
`unit_cost` = (买入价格 × 股数 + 买入手续费) / 股数，保留足够精度（建议 8 位小数）。

**positions**（当前快照，可重建）
`book_id, token_id, market_id, outcome, qty TEXT, avg_cost TEXT, cost_basis_total TEXT, market_price TEXT NULL, unrealized_pnl TEXT NULL, updated_at`
主键 `(book_id, token_id)`。以 `position_lots` 汇总 + 外部对账结果为准。

**realized_trades**（已实现盈亏明细，EV 的唯一来源）
`id PK, book_id FK, token_id FK, open_lot_id FK, close_trade_id FK NULL, qty TEXT, proceeds TEXT, cost_basis TEXT, close_fee TEXT, realized_pnl TEXT, close_type CHECK(SELL/RESOLUTION/REDEEM), closed_at TEXT`
索引：`(book_id, closed_at)`, `(token_id)`
定义：`realized_pnl = proceeds − cost_basis − close_fee`。
**费用口径**：`cost_basis = qty × unit_cost`，`unit_cost` 已含买入手续费摊薄（见 `position_lots`）；`close_fee` **只存本次平仓（卖出）产生的手续费**。买入手续费不得在 `realized_pnl` 中再次扣除。详见 `06_STRATEGY_SPEC.md` §2.1。

**cash_ledger**（append-only 现金账本，PAPER 与 LIVE 共用）
`seq INTEGER NOT NULL, id PK, book_id FK, entry_type CHECK(INITIAL_CAPITAL/BUY_PRINCIPAL/BUY_FEE/SELL_PROCEEDS/SELL_FEE/SETTLEMENT_PAYOUT/REDEEM_PAYOUT/REDEEM_FEE/FEE_REFUND/ADJUSTMENT), amount TEXT NOT NULL, balance_after TEXT NOT NULL, ref_type TEXT NULL, ref_id TEXT NULL, note TEXT NULL, created_at TEXT`
约束：`UNIQUE(book_id, seq)`；索引 `(book_id, seq)`、`(ref_type, ref_id)`。
规则：`amount` 为有符号十进制（流入为正、流出为负）；`balance_after = 上一条 balance_after + amount`（同一事务内写）；`INITIAL_CAPITAL` 只允许每个账本一条；所有账本记录与成交/订单在同一事务中写入，禁止修改或删除，只能追加冲正 `ADJUSTMENT`（必须写审计）。

**redemptions**
`id PK, account_id FK, market_id FK, token_id FK, qty TEXT, status CHECK(DETECTED/REDEEMABLE/SUBMITTED/CONFIRMED/FAILED), tx_hash NULL, amount_received TEXT NULL, detected_at, updated_at, raw_json`

**conditional_orders**
`id PK, book_id FK, market_id FK, token_id FK, type CHECK(TAKE_PROFIT/STOP_LOSS), trigger_price TEXT, size TEXT, slippage_cap TEXT, status CHECK(ACTIVE/TRIGGERED/COMPLETED/CANCELED/EXPIRED/FAILED), triggered_at NULL, linked_order_id NULL, attempts INTEGER DEFAULT 0, created_at, updated_at`

### 2.5 预测与评分

**predictions**
`id PK, market_id FK, outcome_side YES/NO, prediction_type CHECK(EVENT_PROBABILITY/PRICE_TREND), provider (deepseek/gpt_relay), model_name, role TEXT NULL（Phase 2 迁移 c3d4e5f6a7b8: primary/secondary/research）, config_hash TEXT NULL, prompt_version, probability_yes TEXT NULL, confidence CHECK(HIGH/MEDIUM/LOW), rationale TEXT, sources_json TEXT, rule_ambiguity_json TEXT NULL, payload_json TEXT NULL（含 rules_clarity）, market_price_at_prediction TEXT NULL, created_at, resolves_at TEXT NULL, status CHECK(PENDING/SCORED/VOID)`
索引：`(market_id, created_at)`, `(status)`, `(provider, model_name)`

**prediction_scores**
`prediction_id TEXT PK FK, resolved_outcome INTEGER, outcome_source TEXT, brier TEXT, log_loss TEXT, scored_at TEXT, notes TEXT`

### 2.6 聪明钱研究

**wallets**
`address TEXT PK, first_seen_at, last_seen_at, source CHECK(MARKET_TRADES/MANUAL), is_candidate INTEGER DEFAULT 0, updated_at`

**wallet_trades**（公开成交镜像，去重）
`id PK, wallet_address TEXT FK, source_trade_id TEXT, market_id FK NULL, event_id TEXT NULL, token_id TEXT NULL, side, price TEXT, size TEXT, notional TEXT, fee TEXT NULL, traded_at TEXT, raw_json TEXT, created_at`
唯一约束 `(source_trade_id)`；索引 `(wallet_address, traded_at)`, `(market_id)`

**wallet_positions**（公开持仓快照）
`wallet_address, token_id, market_id, event_id, qty TEXT, avg_cost TEXT NULL, realized_pnl TEXT NULL, status CHECK(OPEN/CLOSED/REDEEMED/UNKNOWN), snapshot_at TEXT`
主键 `(wallet_address, token_id)`

**wallet_profiles**（由任务计算生成）
`address TEXT PK, computed_at TEXT, sample_status TEXT CHECK(OK/INSUFFICIENT_SAMPLE/DATA_INCOMPLETE), data_completeness_json TEXT, metrics_json TEXT, params_hash TEXT`
`metrics_json` 字段定义见 `06_STRATEGY_SPEC.md` §6.3；保存计算所用参数哈希，便于复现。

**smart_money_signals**
`id PK, signal_type CHECK(NEW_POSITION/ADD/REDUCE/CLOSE/CONSENSUS), wallet_address NULL, market_id, event_id NULL, token_id, side, details_json, detected_at TEXT, created_at`

### 2.7 策略与回测

**strategy_signals**
`id PK, strategy_id, strategy_version, book_id NULL, market_id FK, token_id FK, side CHECK(BUY/SELL), signal_time TEXT, ref_price TEXT, model_probability TEXT NULL, net_edge TEXT NULL, factors_json TEXT, confidence TEXT NULL, status CHECK(NEW/REVIEWED/PAPER_ENTERED/IGNORED/EXPIRED), created_at`

**backtest_runs**
`id PK, strategy_id, strategy_version, params_json TEXT, data_start TEXT, data_end TEXT, assumptions_json TEXT, metrics_json TEXT, status CHECK(RUNNING/SUCCESS/FAILED), error TEXT NULL, created_at, finished_at NULL`
索引：`(strategy_id, created_at)`

### 2.8 行情存档

**market_snapshots**
`id PK, market_id FK, token_id FK, ts TEXT, best_bid TEXT NULL, best_ask TEXT NULL, midpoint TEXT NULL, last_trade_price TEXT NULL, spread TEXT NULL, volume_24h TEXT NULL, liquidity TEXT NULL, raw_json TEXT`
索引：`(token_id, ts)`

**orderbook_snapshots**
`id PK, token_id FK, ts TEXT, bids_json TEXT, asks_json TEXT, best_bid TEXT NULL, best_ask TEXT NULL, spread TEXT NULL`
索引：`(token_id, ts)`
高写入量表：存档周期与保留天数由 `app_config` 配置；建议默认保留策略定期归档/压缩。

### 2.9 风控与提醒

**risk_events**
`id PK, event_type, severity CHECK(INFO/WARN/CRITICAL), market_id NULL, message TEXT, details_json TEXT, created_at, resolved_at NULL`
索引：`(created_at)`, `(event_type)`

**alerts**
`id PK, alert_type, level CHECK(INFO/WARN/CRITICAL), title TEXT, body TEXT, dedupe_key TEXT UNIQUE, created_at, read_at NULL`
唯一键 `dedupe_key` 防重复提醒；可按天+类型生成。

## 3. 更新规则

1. 外部订单/成交/持仓以 API 返回为准做 upsert；本地新记录先写 `SUBMITTING`，收到确认后更新；对账后以外部为准修正本地。
2. 成交写入后在同一事务中更新 `position_lots`、`positions`、`realized_trades`；禁止部分更新。
3. `positions` 可重建，不作为唯一事实来源；`realized_trades` 与 `position_lots` 必须能解释每一个盈亏数字。
4. `predictions` 一旦写入不可改；重新预测产生新记录。评分写入 `prediction_scores` 一次。
5. `backtest_runs` 的 `params_json` 与 `metrics_json` 不可变；重跑生成新记录。
6. 抓取的 `raw_json` 只在脱敏后保存；不得存私钥、访问口令、请求头认证值。
7. 所有风控拒绝、对账不一致、模式切换写 `risk_events` 或 `audit_log`。
8. **账本与持仓一致性**：成交/结算/赎回写入时，必须在同一事务中写入 `cash_ledger`、更新 `position_lots` 与 `realized_trades`；三者的累计金额必须能对平（`Σ cash_ledger(交易相关条目)` 与已实现盈亏 + 持仓成本一致）。禁止只写其中一部分。
9. **余额定义（统一口径）**：
   - `cash_balance(book)` = `Σ cash_ledger.amount`（该 `book_id` 全部条目）；以最后一条的 `balance_after` 校验。
   - `reserved_cash(book)` = 该账本下所有非终态 `BUY` 订单的 `remaining_size × price + fee_est(remaining_size, price)` 之和（卖单不冻结现金）。
   - `available_cash`：`PAPER` = `cash_balance − reserved_cash`；`LIVE` = 交易所回报的可用余额（经对账，作为对外可用的权威值），`cash_ledger` 的 `cash_balance` 必须与交易所总余额对平，不一致 → `MISMATCH` 并冻结新 LIVE 订单。
   - `total_equity` = `cash_balance + Σ(持仓股数 × 标记价格)`；标记价格优先用盘口 mid（过期则用最近成交价并在返回中标注），无可用价格时该持仓按成本计并标注；`LIVE` 以对账后的交易所权益为准。
10. **PAPER 账本**：初始资金通过 `INITIAL_CAPITAL` 入账，所有成交、手续费、结算均记账；任何会导致 `available_cash < 0` 的买单或 `reserved_cash` 超限的订单必须拒绝。`PAPER` 账本与 `LIVE` 账本按 `book_id` 完全隔离。
11. **现金流水类型与映射**：买入 → `BUY_PRINCIPAL`（负，价格×股数）+ `BUY_FEE`（负，若有）；卖出 → `SELL_PROCEEDS`（正）+ `SELL_FEE`（负）；结算 → `SETTLEMENT_PAYOUT`（正，赢家 qty×1）；赎回 → `REDEEM_PAYOUT`（正，实际到账）± `REDEEM_FEE`；调整 → `ADJUSTMENT`（需原因）。
