# 06_STRATEGY_SPEC — 计算口径、预测、扫描、聪明钱与策略实验室

版本：V1.1.3 · 2026-12-17
本文件是所有指标公式的唯一来源。其他模块与文档只引用，不重定义。

## 1. 通用定则

- 所有公式的金额单位为 USDC 等价；股数单位为 share；价格为 0–1。
- 全程 `Decimal`；中间结果保留至少 8 位小数，展示时再舍入。
- 阈值/权重/窗口全部来自 `app_config`，**禁止硬编码**；本文件给出的示例值只是初始建议，须经回测/用户确认。
- 每个统计结果必须能追溯到 `realized_trades`、`predictions`、`raw_json` 等原始记录。

## 2. 盈亏与 EV 口径（核心）

### 2.1 单笔已实现净收益

一次「平仓」= 部分/全部卖出，或市场结算/赎回。持仓采用 **FIFO** 批次匹配（`position_lots`）。

对于匹配数量 `q`：

```
cost_basis = q × unit_cost            # unit_cost 含买入手续费摊薄（见 03 position_lots）
proceeds   = 卖出成交额（不含费） 或 结算赔付（q × 1 若赢，0 若输）
close_fee  = 卖出成交手续费（结算/赎回无则为 0）

net_pnl = proceeds − cost_basis − close_fee
```

- 手续费只在买入摊入 `unit_cost` 一次、卖出在 `close_fee` 扣一次；**不得重复扣费**。
- 买入手续费：`buy_fee / q_bought` 摊入 `unit_cost`（因此 `cost_basis` 已含买入手续费）。`realized_trades.close_fee` **只存本次平仓（卖出）手续费**，`realized_pnl = proceeds − cost_basis − close_fee`；买入手续费不得再次从 `realized_pnl` 扣除。数据库列名为 `close_fee`（`03` §2.4）。实际费用以成交回报为准。
- 未平仓持仓的浮盈浮亏**不计入**已实现 EV，单独展示为 `unrealized_pnl`。
- 只统计成本基础完整、已关闭的记录（`close_type` 为 SELL/RESOLUTION/REDEEM）；数据缺损的单笔标记 `VALID=false` 并排除。

### 2.2 钱包与策略指标

设有效已关闭交易集合为 `T`，`N = |T|`（必须 `N ≥ min_sample` 才输出结论）：

| 指标 | 公式 |
|---|---|
| `ev_usd_per_trade`（每笔 EV） | `Σ net_pnl_i / N` |
| `roi_per_trade_i` | `net_pnl_i / cost_basis_i`（`cost_basis_i > 0`） |
| `ev_roi_per_trade`（每笔 EV ROI） | `Σ roi_per_trade_i / N` —— **每笔交易 ROI 的算术平均值**（不是总 ROI、不是年化、不是资金加权）；排名与筛选主指标（避免大仓位单笔主导） |
| `roi_total` | `Σ net_pnl_i / Σ cost_basis_i`（真正的资金加权总 ROI） |
| `win_rate` | 满足 `net_pnl_i > 0` 的笔数 / `N`（不含未平仓；数据缺失单剔除） |
| `profit_factor` | `Σ positive net_pnl / |Σ negative net_pnl|`（无亏损则记 `inf` 并标注） |
| `max_drawdown_abs` / `max_drawdown_pct` | 见 §2.2.1：峰谷回撤绝对额与百分比；峰值 ≤ 0 时百分比记 `null`（未定义），只报告绝对额 |
| `single_trade_concentration` | `max(net_pnl_i, 0) / Σ positive net_pnl`（无正收益记 null） |

#### 2.2.1 最大回撤口径

- **策略 / 模拟盘 / 回测**：使用权益曲线 `equity_t = initial_capital + cumulative_realized_t + unrealized_mark_t`（按固定时间序列或每个成交时点估值，须在结果中注明 basis 与采样频率）。对每个时点：`drawdown_t = peak_equity_up_to_t − equity_t`；`max_drawdown_abs = max_t drawdown_t`；`max_drawdown_pct = (peak − equity_t) / peak`，仅当 `peak > 0` 时有定义，否则为 `null`（峰值 ≤ 0 不计算百分比）。结果中同时报告 `max_drawdown_basis`（`equity_curve` 或 `realized_curve`）。
- **钱包画像**（没有初始本金）：使用累计已实现净收益曲线 `C_t`（按 `closed_at` 排序，起点 0）；`max_drawdown_abs = max_t (peak_C_up_to_t − C_t)`；若 `peak_C > 0` 则 `max_drawdown_pct = max_t (peak_C − C_t) / peak_C`，否则 `max_drawdown_pct = null` 并标注。不得用 0 或负数作分母，不得产出负回撤或无穷大。

示例（仅用于说明，不是数据）：三笔已关闭交易净收益 `+2, −1, +0.5`（按 `closed_at` 排序）→ 累计收益 `+2, +1, +1.5`；`ev_usd_per_trade = 1.5 / 3 = 0.5`；`win_rate = 2/3`；`profit_factor = 2.5 / 1.0 = 2.5`；最大回撤 = 峰值 2 到谷底 1 = 1（50%）。

### 2.3 现金、可用余额与总权益

（与 `03_DATABASE_SCHEMA.md` §3、`05_TRADING_RULES.md` §4.1 一致）

- `cash_balance(book)` = `Σ cash_ledger.amount`（同 book）；`reserved_cash` = 非终态 `BUY` 订单 `remaining_size × price + fee_est(remaining_size, price)` 之和。
- `available_cash`：`PAPER` = `cash_balance − reserved_cash`；`LIVE` = 交易所对账后的可用余额（权威值）。
- `total_equity` = `cash_balance + Σ(持仓股数 × 标记价格)`；标记价格优先盘口 mid，盘口过期用最近成交价并标注，无价格按成本计并标注；`LIVE` 以对账后的交易所权益为准。
- `realized_pnl_total` = `Σ realized_trades.realized_pnl`；不得与 `cash_ledger` 的现金变动混为同一个数（二者定义不同，必须分别展示）。

### 2.4 边界

- `N < min_sample` → 结果为 `INSUFFICIENT_SAMPLE`，不得进入候选/推荐。
- 同一事件的不同子市场（同 `event_id`）按事件聚合：按事件总净收益计入，不重复计票（见 §5.4）。

## 3. 净 Edge、手续费与滑点（交易与扫描共用）

对**买入**方向（事件概率预测或扫描）：

```
p_exec(S)    = 盘口深度加权可成交均价（买 S 股吃单的 VWAP ask）  # 已包含 spread 与深度滑点
fee_per_share = fee_rate × p_exec × (1 − p_exec)                 # F-05 估计式
net_cost_per_share = p_exec + fee_per_share
p_model      = 模型对该 outcome（YES/NO）的概率（YES 存 probability_yes；NO = 1 − probability_yes，除非模型单独给出）
net_edge     = p_model − net_cost_per_share                     # 单位：每 share 的期望收益（1 share 结算为 $1）
expected_roi_per_share = net_edge / net_cost_per_share
```

- 只有一个口径：**用可成交 VWAP 时不再另扣 spread/slippage**，只扣手续费；如果用 best ask 代替 VWAP，必须另列滑点估计并扣掉，而且不得同时用两种方式。默认采用 `p_exec(S)` 口径。
- 对**卖出**：`net_proceeds_per_share = p_exec_bid(S) − fee_per_share`；卖出价值 = `net_proceeds_per_share − p_model`（正数表示相对模型高估值得卖）。
- 盘口深度不足 S 股 → `p_exec = null`，不可交易。
- 费用/滑点估算与实际成交的偏差只用于研究，入账始终用实际回报。

**扫描综合评分**：各因子先做硬过滤，再加权：

硬过滤（任一不通过则排除/不入榜）：`spread > max_spread`、`depth(S) < min_depth`、`time_to_resolution < min_hours` 或 `> max_days`、`rules_clarity < min_rules_clarity`、`net_edge <= min_net_edge`。

评分因子（示例，权重配置化）：`net_edge`、`spread`、`liquidity/depth`、`time_to_resolution`、`rules_clarity`（LLM 评分 0–1 + 理由）、`capital_efficiency`（`expected_roi_per_share` 与年化参考）、`exit_difficulty`（卖出口径滑点/深度）。每个入榜项输出各因子原始值与总分；不得只展示单一 Edge。

## 4. 预测评分与概率校准

对每条已结算的事件概率预测（模型输出 `p = probability of YES`，实际结果 `o ∈ {0,1}`）：

```
brier    = (p − o)²
log_loss = −[o·ln(p) + (1−o)·ln(1−p)]，p 截断到 [1e-6, 1−1e-6]
```

- 聚合：按模型（provider + model_name）、按板块类别、按置信度、按 prompt 版本分组，报告 `n`、均值 Brier、均值 Log Loss。
- **Calibration Curve**：分箱（默认 10 箱：0–0.1, …, 0.9–1.0，可配置）；每箱报告 n、预测均值、实际命中率、差值。每箱 n < `min_bin_n` 标为不可靠，不展示为结论。
- 预测无法判定（市场作废/取消）标 `VOID`，不计分。
- 概率校准修正（如分箱经验校准或 isotonic）：仅当该模型样本 `n ≥ calibration_min_sample` 且按时间留出验证后才启用；原始概率与校准后概率都保存；样本不足只展示原始值。
- 未结算预测不计分；重新预测是新记录，不覆盖旧记录（防事后修改）。
- **模型选择政策**：不按厂商宣传或排行榜选预测模型；模型是否长期使用由记分板（Brier、Log Loss、Calibration、扣费后 Net Edge、模拟 ROI、最大回撤）在足够已结算样本后决定，按 `provider + model_name` 分别统计、并列比较；样本不足标 `INSUFFICIENT_SAMPLE`。调整主/备模型属于配置变更，必须记录变更日志与新旧模型对比基线，不得静默替换或覆盖历史预测。

## 5. 聪明钱口径（Smart Money）

### 5.1 数据来源与候选池

- 数据来自公开接口（Data API v2 trades/positions/user-pnl 等；可用性与回溯深度按 Phase 0 实测，A-03）。
- 候选钱包从**市场成交**中构建，禁止只取当前排行榜（防幸存者偏差）；手动添加的钱包标记来源，单独展示。
- 同一钱包同一市场只保留唯一成交记录（`source_trade_id` 去重）；事件级别用 `event_id` 聚合。
- 钱包的「已实现」统计只来自已平仓或已结算结果；未平仓持仓单独列出。
- **可重建性门槛（MUST）**：钱包在观察窗口内的开仓、加仓、减仓、平仓与结算必须能由公开数据完整重建（含成本基础与已实现结果）。可重建的判定至少包括：覆盖观察窗口的逐笔成交或等价完整序列；部分卖出与分批建仓可还原；市场结算状态可追溯。任一关键环节缺失 → `sample_status=DATA_INCOMPLETE`，只允许展示可验证字段（如当前公开持仓），**不得进入候选池、群体共识、跟单回测或生成推荐**；不得用不完整数据推算胜率或 EV。判定细则与接口可得性在 Phase 0 实测后记录到 `04`。

### 5.2 画像字段（`wallet_profiles.metrics_json`）

必须包含：`closed_trade_count`、`open_position_count`、`ev_usd_per_trade`、`ev_roi_per_trade`、`roi_total`、`win_rate`、`profit_factor`、`max_drawdown_abs`、`max_drawdown_pct`（未定义时为 null）、`max_drawdown_basis`、`single_trade_concentration`、`category_breakdown`（按类别上述指标）、`event_count`、`data_window_start/end`、`data_completeness`（可重建比例与缺失项）、`params_hash`、`sample_status`（`OK` / `INSUFFICIENT_SAMPLE` / `DATA_INCOMPLETE`）。

### 5.3 筛选条件（全部配置化，禁止硬编码阈值）

参数名（初始示例值需回测后由用户确认，不写死在代码）：

`min_closed_trades`（示例 30）、`min_observation_days`（示例 60）、`min_ev_roi_per_trade`（示例 0.02）、`max_drawdown_pct`（示例 0.25）、`max_single_trade_concentration`（示例 0.40）、`min_profit_factor`。

未达到样本或任一条件 → 非候选，仅显示画像不进入共识/推荐。

### 5.4 持仓事件与群体共识

- 事件：`NEW_POSITION / ADD / REDUCE / CLOSE`。由成交与持仓快照推导；同一事件的多次小额加仓在 `consensus_window`（可配置）内合并为一次方向投票。
- 群体共识：对同一市场同一 outcome，在窗口内由**合格的候选钱包**独立投同一方向的计数 ≥ `min_wallets_consensus`（示例 3）；同一 `event_id` 系列只计一次；单一钱包无论下多少单只计 1 票。
- 共识信号只生成提醒/策略信号，不自动下单。

### 5.5 跟单回测规则

- 信号时间 = 钱包公开成交的 `traded_at`；跟随成交价 = 信号后延迟 `follow_delay_sec` 起可成交的 VWAP（含滑点），并扣手续费；禁止使用信号时间之前的数据（防前视偏差）。
- 按钱包/钱包组合分别回测；结果字段：跟随规则参数、样本数、净收益、收益率、最大回撤、胜率、EV、与持有到结算的对比。
- 结论必须标注数据窗口、样本量与假设；不得因回测好看就自动实盘。

## 6. 策略实验室与模拟盘

### 6.1 策略信号契约 `StrategySignal`

必须字段：`strategy_id`、`strategy_version`、`market_id`、`token_id`、`side`（BUY/SELL）、`signal_time`（UTC）、`ref_price`、`model_probability`（可空）、`net_edge`（可空）、`factors_json`（策略依据与因子）、`confidence`、`params_hash`。

策略不得直接调用下单模块；它只输出信号。

### 6.2 首批策略与后续策略

| strategy_id | 规则概念 | 阶段 |
|---|---|---|
| `ai_probability_edge` | 扣费后 `net_edge ≥ min_edge` 且通过扫描硬过滤 | Phase 4 |
| `smart_money_follow` | 合格候选钱包开仓/加仓 → 跟随信号（回测验证后） | Phase 4 |
| `group_consensus` | 满足 §5.4 共识条件 | Phase 4 |
| `mean_reversion`（超跌反弹） | 短期异常下跌后的反弹条件 | 后续 |
| `near_expiry`（到期市场） | 临近结算的定价偏差 | 后续 |
| `orderbook_imbalance` | 买卖深度不对称；需先积累盘口快照 | 后续 |

### 6.3 回测引擎

- 输入：存档的价格/盘口/成交快照 + 公开历史数据；输出写入 `backtest_runs`。
- 必须计入手续费与滑点；无法获得当时盘口时，用可配置的保守滑点模型并标注假设。
- Walk-forward：按时间切分参数期/验证期，不得使用未来信息；所有指标按 §2。
- 每份回测必须报告：样本数、时间范围、假设、费用/滑点模型、收益率、最大回撤、胜率、EV、`params_hash`；样本不足时标 `INSUFFICIENT_SAMPLE`。
- 历史盘口缺失（A-05）导致盘口类策略无法历史回测，只能从存档开始后验证。

### 6.4 模拟盘（PAPER）撮合规则

- 独立 `book_id`（每策略一个），使用真实行情但不调用真实下单；初始资金通过 `cash_ledger` 的 `INITIAL_CAPITAL` 入账，所有成交、手续费、结算走同一账本（`03` §3）。
- **盘口新鲜度与时间**：只使用时间戳晚于订单创建或上次处理时点、且不超过 `paper_book_max_age_sec` 的盘口快照；过期或缺失 → 不成交，订单保持挂单或按类型过期。禁止使用未来数据（回测/模拟盘均为 point-in-time）。
- **主动成交（taker，立即成交）**：市价单与可立即成交的限价单（价格穿越对手价），按当前盘口深度计算 VWAP，成交量 ≤ 可见深度，不得优于盘口价。买单：限价 ≥ best ask 才可立即成交，成交价按 VWAP ask（≤ 限价）；卖单对称。只能部分成交时按可见深度成交，剩余按订单类型处理（FAK/FOK/GTC/GTD）。手续费按 taker 费率用 §3 估算。
- **被动成交（maker，挂单等待）**：不能因为价格触及限价就判定成交。默认保守规则：买单挂单仅当后续快照出现 `best_ask < 限价`（严格低于、价格穿过）或该价位出现真实成交打印才视为有成交机会；卖单仅当 `best_bid > 限价` 或真实成交打印。仅触及（相等）默认不成交（`paper_queue_model=conservative_touch_no_fill`）；可配置更严格的 `strict_through_only`。成交量参考后续快照该价位显示量或成交打印量，按 `paper_passive_fill_fraction`（默认 ≤ 对手量）部分成交；可跨快照累计部分成交，直到填满、撤单或到期。挂单成交按 maker 费率（0）估算；主动穿越价差按 taker 费率。
- **历史盘口缺失（A-05）**：回测拿不到当时盘口时，只能使用 `slippage_model_params` 中的保守滑点模型（如固定每股价差 + 深度比例），并在结果中标注为估算；不得用 midpoint 或「触及即成交」等乐观假设。盘口敏感策略只能从存档开始后做模拟盘验证。
- **数据缺失/过期**：无有效盘口快照时不成交，订单不因数据缺口获得有利价格。每次模拟成交写入 `trades(simulated=1)` 及对应 `cash_ledger`、`position_lots`、`realized_trades`，口径与实盘相同（§2）。
- **输出**：使用 §2 同一套 EV/回撤口径；在 `assumptions_json` 中记录队列模型、滑点模型、延迟与费率假设与样本量。
- **实盘门槛**：回测 + 模拟盘样本达到配置门槛、人工复核通过后，才允许策略信号进入人工确认的真实订单流程；**不存在自动从 PAPER 切换到 LIVE 的代码路径**；自动执行受 Phase 5 与 `ALLOW_LIVE_TRADING` 约束。

## 7. LLM 预测契约

输出必须为 JSON（schema 校验，不合法重试一次后丢弃并记录）：

```json
{
  "probability_yes": 0.72,
  "confidence": "MEDIUM",
  "rationale": "……",
  "cited_sources": [1],
  "rule_ambiguity": [{"clause": "…", "issue": "…", "severity": "LOW|MEDIUM|HIGH"}],
  "rules_clarity": 0.8
}
```

- `probability_yes` 必须在 [0,1]；`confidence` ∈ HIGH/MEDIUM/LOW；模型不得自行输出 URL：程序在调用前最多执行 1 次 DeepSeek Search API 搜索并注入 `search_results`，模型只能返回 `cited_sources`（结果 index 数组），程序校验 index 存在后才写入 `sources_json`（title/url/published_at），无有效引用标 `search_status=unverified`。搜索失败降级不阻断预测。
- 价格走势预测使用独立 `prediction_type=PRICE_TREND` 与 `payload_json`，必须标注「实验性」。
- 对应 `prompt_version` 入库；修改提示词必须升级版本号，记入 CHANGELOG。
- 多模型对同一市场各自独立请求、独立落库；不互相参考对方的结论（除非未来的对比实验显式设计并版本化）。

## 8. 配置参数清单（均不得硬编码）

- 预测/校准：`min_bin_n`、`calibration_min_sample`、`prediction_daily_budget`。
- 扫描：`max_spread`、`min_depth`、`min_hours`、`max_days`、`min_rules_clarity`、`min_net_edge`、各因子权重、`scan_daily_budget`。
- 聪明钱：`min_closed_trades`、`min_observation_days`、`min_ev_roi_per_trade`、`max_drawdown_pct`、`max_single_trade_concentration`、`min_profit_factor`、`consensus_window`、`min_wallets_consensus`、`follow_delay_sec`。
- 策略/模拟盘：`paper_initial_capital`、`paper_book_max_age_sec`、`paper_queue_model`、`paper_passive_fill_fraction`、`min_backtest_trades`、`slippage_model_params`、各策略自身参数。
