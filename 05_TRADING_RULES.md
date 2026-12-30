# 05_TRADING_RULES — 交易规则、订单状态与风控

版本：V1.1.3 · 2026-12-17

## 0. 真实交易准入分层（MUST）

- **手动 LIVE**（用户在界面手动下单）：必须同时满足——Phase 0 验收通过（含 A-09 订单唯一识别与对账证明）；Phase 1 验收通过（PAPER + mock 全部通过）；用户明确批准并解锁；`ALLOW_LIVE_TRADING=true`。第一次真实下单仅限 $1 / 市场最小股数，作为独立人工 smoke gate。
- **自动化 LIVE**（条件单、策略信号、预测驱动的订单）：除上述外，还必须通过 Phase 4 回测与模拟盘门槛、人工审核、Phase 5 对应验收；预测/LLM 永远不得直接触发订单；自动执行开关默认关闭。
- 任何代码完成、阶段推进或重启都**不会自动获得** LIVE 权限；Phase 1 的 LIVE 能力默认锁定。

## 1. 市场与订单基本参数

- 价格、股数、最小下单量、tick size、negRisk、费率表**一律取市场元数据**（Gamma/CLOB），不得写死。
- 多数盘口最小单 5 股；实际以 `min_order_size` 为准；订单股数与价格必须对其 tick size 合法。
- **最小下单量可负担性**：预览必须计算 `min_order_cost = min_order_size × price + fee_est(min_order_size, price)`；`available_cash < min_order_cost` 时拒绝并返回 `INSUFFICIENT_FUNDS_FOR_MIN_SIZE`，提示最低所需资金；不得为了凑单绕过最小股数或建议超余额下单。最大可买股数 = `floor(available_cash / (price + fee_per_share))` 向下对齐合法精度与最小股数；为 0 时不可预览。小额账户（$20–50）尤其要处理这一情况。
- 多结果市场（negRisk）下单必须带正确的 `neg_risk` 参数；实现前在 Phase 0 验证。
- 价格取值 (0, 1)；价格显示为美分，存储为 0–1 小数（`Decimal`）。
- 时间：存储 UTC；UI 显示北京时间；GTD 过期时间以 UTC 传给交易所。

## 2. 手续费

- 估计公式（F-05）：`fee_est = shares × fee_rate × price × (1 − price)`，仅 taker；maker 为 0。
- **角色判定**：Maker/Taker 按成交时的流动性角色判定——被动挂单提供流动性 = maker；主动与现有挂单成交 = taker。**不能仅按市价单/限价单区分**：立即成交的限价单也属于 taker。估算与入账均以成交回报的 `liquidity_role`/`fee` 为准，不得仅根据订单类型推断手续费。
- `fee_rate` 取市场元数据 `feeSchedule`；已知参考：地缘政治 0；经济/文化/天气/加密（非 BTC 5m）/政治非选举 0.01；金融/科技/体育/选举/其他/Combos 0.05。**若元数据给出其他值，以元数据为准。**
- 成交后以交易所回报的 `fee` 与 `fee_asset` 为唯一入账依据（A-07 待验证）；显示与统计不得再叠加一次估计值。
- **手续费只扣一次（避免重复扣费）**：买入手续费摊入 `position_lots.unit_cost`（成本基础已含买入费）；`realized_trades.close_fee` **只存卖出/平仓产生的手续费**；`realized_pnl = proceeds − cost_basis − close_fee`，买入手续费不得再次扣除。现金账本按 `03` §3 的条目分开记账（`BUY_PRINCIPAL` / `BUY_FEE` / `SELL_PROCEEDS` / `SELL_FEE`），每条金额独立，汇总时不得重复计算。
- 净成本口径见 `06_STRATEGY_SPEC.md` §3；不允许不同模块各自重复扣手续费。

## 3. 订单状态机

`orders.status` 枚举与允许转换：

```
SUBMITTING ─▶ OPEN | PARTIALLY_FILLED | FILLED | REJECTED | UNKNOWN
OPEN ─▶ PARTIALLY_FILLED | FILLED | CANCEL_REQUESTED | EXPIRED | UNKNOWN
PARTIALLY_FILLED ─▶ PARTIALLY_FILLED | FILLED | CANCEL_REQUESTED | EXPIRED | UNKNOWN
CANCEL_REQUESTED ─▶ CANCELED | PARTIALLY_FILLED | FILLED | UNKNOWN
UNKNOWN ─▶（仅通过对账）OPEN | PARTIALLY_FILLED | FILLED | CANCELED | EXPIRED | REJECTED
FILLED / CANCELED / REJECTED / EXPIRED ─▶ 终态，不可再变
```

规则：

1. **交易所为准**：本地状态转换必须由交易所回报（下单响应、查单、成交、对账）驱动；每次转换写 `order_events`。
2. **幂等**：每个下单意图生成唯一 `client_order_id`；客户端重复点击或网络重试不得产生新订单。若交易所不支持客户端 ID，提交前用本地映射 + 查询确认。
3. **超时/5xx**：结果未知时置 `UNKNOWN`，**禁止直接重发**；先对账（查挂单、查成交、查订单），确认不存在才可重新提交。
4. **撤单/成交竞态**：撤单返回失败或「不存在」时，必须查询成交；若已成交则标 `FILLED`，若部分成交后撤单成功则 `CANCELED` 且保留 `filled_size`。
5. **部分成交**：`filled_size` 单调递增；达 `size` 转 `FILLED`；`FOK` 不成交直接 `EXPIRED`/`CANCELED`；`FAK` 未成交部分取消。
6. **风控拒绝**：写 `risk_events`，不产生交易所订单。
7. **外部订单**：发现网页手动订单/成交时标记 `source=WEB_EXTERNAL`，只读纳入；程序不得自动撤改。
8. **终态不可逆**。
9. **A-09 硬门槛（订单唯一识别与对账）**：Phase 0 必须证明交易所订单可被可靠唯一识别并与本地意图对应（客户端订单 ID 或经验证的等价映射）。**若不能证明：`LIVE` 保持禁用，`POST /api/orders`（LIVE）返回 `ORDER_IDENTITY_UNVERIFIED`，不得启用自动重试，Phase 1 的 LIVE 验收不得标记通过。** 不得用「大概能查到」替代证明。
10. **UNKNOWN 冻结**：进入 `UNKNOWN` 的订单，在对账完成前冻结同一 token 同方向的新 `LIVE` 订单；只能查询、对账或人工确认，不得自动重发或自动取消（除非交易所明确显示该单存在且用户确认）。

## 4. 对账（Reconciliation）

触发时机：进程启动（允许任何 LIVE 操作之前）、定时（默认 30s，可配置）、每次 LIVE 下单前（若距上次成功对账超过可配置阈值则先触发）、WebSocket 断线重连后。

对账内容：

- 交易所挂单 ↔ 本地非终态订单
- 近期成交 ↔ 本地 `trades` / `orders.filled_size`
- 余额/授权 ↔ 本地现金
- 持仓 ↔ 本地 `position_lots` / `positions`
- 外部手动订单与成交导入（`WEB_EXTERNAL`）

结果状态：`OK` / `MISMATCH`。`MISMATCH` 时：

- 冻结新的真实订单（撤单、减仓卖出仍可在人工确认下允许）；
- 写 `risk_events`（severity=CRITICAL）并生成告警；
- 对账修复后由用户确认解除，不得静默放行。

**可卖数量** = 对账后的 token 持仓 − 本地所有非终态卖单的未成交数量。对账数据过期（超过阈值）时禁止真实卖出。

### 4.1 现金、冻结与可用余额

统一公式见 `03_DATABASE_SCHEMA.md` §3 与 `06_STRATEGY_SPEC.md` §2.4：

- `cash_balance` = `cash_ledger` 该 `book_id` 的 `amount` 之和；最后一条的 `balance_after` 必须等于该和。
- `reserved_cash` = 该账本下所有非终态 `BUY` 订单的 `remaining_size × price + fee_est(remaining_size, price)` 之和。卖单冻结的是股数（并入可卖数量计算），不冻结现金。
- `available_cash`：`PAPER` = `cash_balance − reserved_cash`；`LIVE` = 交易所回报的可用余额（对账后权威值），且 `cash_balance` 需与交易所总余额对平。
- 任何导致 `available_cash < 0` 的订单拒绝；`PAPER` 买入必须同时写 `BUY_PRINCIPAL` 与 `BUY_FEE` 账本条目，卖出写 `SELL_PROCEEDS` 与 `SELL_FEE`，结算写 `SETTLEMENT_PAYOUT`，赎回写 `REDEEM_PAYOUT`/`REDEEM_FEE`。
- `total_equity` = `cash_balance + Σ(持仓股数 × 标记价格)`；标记价格口径见 `03` §3.9。

## 5. 下单前风控（全部通过才可提交 LIVE 订单）

| 编号 | 检查 | 说明 |
|---|---|---|
| RK-01 | 模式与授权 | `trading_mode=LIVE`、`ALLOW_LIVE_TRADING=true`、已解锁、`confirm=true` |
| RK-02 | 系统状态 | 总开关未冻结；对账 `OK` 且未过期；无连续失败冻结 |
| RK-03 | 市场状态 | 市场 OPEN、未过期、token 与市场匹配、规则可读 |
| RK-04 | 订单参数与最小量可负担 | tick 对齐、`size ≥ min_order_size`、`0 < price < 1`、类型合法；买单必须可负担 `min_order_cost`，否则 `INSUFFICIENT_FUNDS_FOR_MIN_SIZE` |
| RK-05 | 资金/持仓 | 买单：`available_cash ≥ 金额 + 费用`（已计未成交买单冻结，禁止负余额）；卖单：可卖股数足够（已扣非终态卖单冻结） |
| RK-06 | 单笔上限 | 单笔名义金额 ≤ `max_single_order_usd` |
| RK-07 | 总敞口 | 成交后总敞口 ≤ `max_total_exposure_usd`（或权益百分比） |
| RK-08 | 单市场集中度 | 成交后单市场敞口 ≤ `max_market_exposure_usd` |
| RK-09 | 相关性簇 | 按事件/系列/主题聚类后簇敞口 ≤ `max_cluster_exposure_usd` |
| RK-10 | 日亏损 | 当日已实现亏损达到 `max_daily_loss_usd` 时，禁止加仓/买入；允许减仓卖出（总开关冻结时全部禁止） |
| RK-11 | 连续失败 | 连续失败次数 < 阈值 |
| RK-12 | 价格防呆 | 限价相对 mid 偏离超过可配置阈值时拦截并要求重新确认 |

要求：风控结果写入 `audit_log`（含触发规则编号）；任何一项失败返回 `RISK_REJECTED` 与具体规则。相关性聚类优先级：同一 `event_id` / 同系列 → 规则主题标签（宏观主题映射表可配置）→ 可选 LLM 语义归类（归类结果缓存并人工可改）。

## 6. 条件单（本地止盈止损）

- 默认行为：到价**提醒**；只有 `auto_execute_enabled=true` 才自动提交卖单。
- 触发判断使用最新盘口：止损 `best_bid ≤ trigger_price`；止盈 `best_bid ≥ trigger_price`；盘口数据过期（超过 `book_staleness_sec`）不触发。
- 触发动作：提交带滑点上限的可成交限价卖单（FAK），价格不低于 `best_bid − slippage_cap`（同时对齐 tick 与合法价格范围）。未成交：冷却后重试，最多 `max_attempts` 次，超过则标记 `FAILED` 并发 CRITICAL 告警。
- 触发前检查是否已有同 token 未成交卖单，避免重复卖出。
- **两种独立止损触发器**：价格回撤（`stop_loss_price_drawdown_pct`，默认 0.15，`current_price ≤ entry_price × (1 − 0.15)`）与概率下降（`stop_loss_probability_points`，默认 0.10，即隐含概率下降 10 个百分点：`entry_prob − current_prob ≥ 0.10`）；`stop_loss_logic` 配置 `OR`（默认，任一触发）或 `AND`（同时满足）。例：80¢→70¢ 价格跌幅 12.5% 未达 15%，但概率下降 10 个百分点，在 `OR` 下由概率条件触发。阈值均为配置项，默认值见 `09` §7，不得硬编码。
- 条件单存于本地，**程序离线期间不会触发**；心跳丢失/调度停摆必须告警。
- **保护性挂单（AUT-02，可选，默认关闭）**：在交易所预挂 GTC 限价卖单作为离线备份。同一持仓默认只能在「本地条件单」与「保护性挂单」之间选一种启用方式，避免双卖；启用保护性挂单时撤销/调整由人工或明确的规则控制，必须在 UI 明示。价格插针可能提前成交，文档与 UI 需提示。
- 程序重启后条件单从数据库恢复；若期间已触发/已成交，以对账为准。

## 7. 结算与赎回

- 跟踪市场 `status=RESOLVED` 与持仓 token；写入/更新 `redemptions` 状态（DETECTED → REDEEMABLE → SUBMITTED → CONFIRMED 或 FAILED）。
- 赎回执行方式以 Phase 0 实测为准（官方代付或链上调用）；未验证前只做状态展示与提醒，不自动发起链上交易。
- 赎回到账金额写入账本，与已实现盈亏衔接（`close_type=REDEEM`）。

## 8. 配置参数（全部可配置，不得硬编码）

存放于 `.env`（安全项）或 `app_config`（业务项），示例默认值需用户确认后生效：

| 参数 | 说明 | 示例初始值 |
|---|---|---|
| `max_single_order_usd` | 单笔上限 | 5 |
| `max_total_exposure_usd` / `max_total_exposure_pct` | 总敞口上限 | 按权益 80% |
| `max_market_exposure_usd` | 单市场上限 | 10 |
| `max_cluster_exposure_usd` | 相关性簇上限 | 15 |
| `max_daily_loss_usd` | 日亏损上限 | 5 |
| `consecutive_failure_limit` | 连续失败冻结阈值 | 3 |
| `price_sanity_band_pct` | 限价偏离 mid 阈值 | 10% |
| `reconcile_interval_sec` | 对账周期 | 30 |
| `book_staleness_sec` | 盘口过期阈值 | 10 |
| `slippage_cap` | 模拟市价/止损卖出滑点上限 | 按盘口配置 |
| `conditional_max_attempts` | 条件单最大重试 | 3 |
| `stop_loss_price_drawdown_pct` | 价格回撤止损阈值 | 0.15 |
| `stop_loss_probability_points` | 隐含概率下降止损阈值（百分点） | 0.10 |
| `stop_loss_logic` | 两个止损条件的组合方式 | `OR` |
| `auto_execute_enabled` | 自动执行开关 | false |
| `protective_order_enabled` | 保护性挂单 | false |

## 9. 精度规则

- 价格/股数/金额运算使用 `Decimal`；显示价格用美分（如 `$0.553` → `55.3¢`）。
- 数量与金额上报前按交易所精度截断（向下取整，不得四舍五入超出资金）；内部保留高精度（建议 ≥ 8 位小数），展示按 2–4 位。
- 费用估计仅供参考；入账以实际成交回报为准。
