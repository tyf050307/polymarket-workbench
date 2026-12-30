# 11_AI_TRADING_SPEC — AI 自动交易（Phase 6）

状态：首版已实现（2026-12-20），**仅模拟盘 PAPER**；真实自动交易（LIVE）未开启。
入口：界面「AI 交易」页 / `GET /api/ai-trading`、`POST /api/ai-trading/{authorize,pause,resume,run,exits}`。

## 1. 目标与边界

- 用户给 AI 一笔**授权预算 + 最大允许亏损 + 授权期限**，让 AI 自主寻找可交易机会：
  - 首版策略：**折价买入 + 到达目标价提前卖出**（不必等到结算）；同时支持**硬止损**与**最晚退出时间**。
  - 短线/频繁波动交易首版不开放实盘，只保留观察；需在保守成交假设（排队、部分成交、双边手续费）下验证扣费后仍有优势后再另开。
- 硬边界（沿用 00/05/07）：
  - **LLM 只提交结构化交易计划**；不接触私钥、订单接口、提额或修改限制。
  - 独立确定性执行器核对盘口深度、即时期限、手续费、预算、单笔/单市场/单事件上限、止盈止损关系、目标价扣双边费用后的净空间；通过才在**独立 PAPER 子账本**模拟成交。
  - AI 不碰用户手动持仓（独立 book_id；真实模式下也必须按 `strategy_id`/标签归属，只卖带 AI 标签的仓位）。
  - 自动化真实交易仍需单独授权（`LIVE_AUTOMATED_APPROVAL` 保持 false、A-07 真实手续费字段未对账前不开 LIVE）。
- 授权到期：停止开新仓，已有持仓继续按预先批准的退出规则（目标止盈/止损/最晚退出）处理，不在到期瞬间强制市价清仓；需要新周期重新授权。
- 暂停新开仓（PAUSED）不等于清仓：已有持仓仍可按退出规则管理；不会影响手动持仓。
- 找机会始终手动触发。可在配置启用 `ai_exit_watch_enabled`（默认关闭），后台按 `ai_exit_watch_interval_sec`（默认 30 秒，修改间隔需重启）检查模拟仓退出，不调用模型；页面显示调度状态、最近后台检查和失败/等待原因。手动退出检查仍然可用。若 AI 操作或结算正在写账本，后台跳过该轮，下一轮再查；轮询不保证捕捉两次检查之间的触价。
- 止盈只在整仓股数可由目标价及以上的买盘承接时成交；深度不足时继续等待，但不得阻挡已到时限的退出。止损及超时按可成交买盘模拟执行，触发价不是保证成交价。
- 当前授权到期或达到已实现亏损阈值后，仅在所有 AI 模拟旧仓已关闭时允许新授权。历史留存旧仓仍参与手动和后台退出检查。亏损阈值只用于停止新开仓，不是账户最大实际亏损保证。

## 2. 数据表（迁移 d4e5f6a7b8c9）

- `ai_trade_accounts`：策略 `value_exit`、模式 `PAPER`、状态（`ACTIVE/PAUSED/STOPPED_LOSS/EXPIRED`）、`book_id`（独立 PAPER TradingBook）、`budget_cap`、`max_loss_cap`、`authorized_at`、`expires_at`、`config_json`（单笔/单市场/单事件上限、最小目标净空间、排除类别、最晚退出小时上限）。
- `ai_trade_plans`：每份提交的 AI 计划（含被拒/NO_TRADE）：market/token/outcome、入场上限、目标价、止损、最晚退出、合理价区间、理由/失效条件、置信度、状态（`PENDING/EXECUTED/CLOSED/REJECTED/NO_TRADE`）、拒绝原因、模型信息。
- `ai_trade_decisions`：决策日志（授权、暂停/恢复、到期、未发现机会、风控拒绝及原因、买入成交、止盈/止损/到期退出、等待流动性、亏损停止等）。
- 成交与账本复用：`TradingBook(strategy_id=value_exit)` + `CashLedger` + `Order` + `Trade` + FIFO `PositionLot/RealizedTrade`，所有订单 `source=SYSTEM`、`simulated=1`。

## 3. 规则与配置

### 热门盘口判断 V2

- 按本地开放市场的 24 小时成交量优先；只评估 YES/NO 二元子盘口，同一主事件每轮最多一次。沿用 `scan_min_hours` 的最短时间窗口。**按主盘口（事件）整体比较**：把该主盘口下所有可评估子选项（名称/中文问题/缓存 YES·NO 价格/成交量/到期，前 5 个附加实时双边盘口摘要）一起交给模型，模型必须比较全部子选项后给出 `selected_market_id` 唯一最优子选项，再对该子选项判断 YES/NO；单标的判断无效。调用模型前预检前 5 个子选项的实时双边盘口，全部不合格才跳过该主盘口并顺延补位。`ai_candidates_per_cycle` 限制每轮评估的主盘口数。
- 模型必须给出所看好的方向（`favored_outcome`）、该方向概率（`favored_probability`，50%–100%，50% 只允许低置信）、信心、主要理由和最强反证。模拟动作独立：可以 `NONE`，或只提议买入看好的方向，并在买入时给出希望投入的美元金额 `buy_amount_usd`（最低 $1，由执行器按盘口换算股数，仍需满足市场最小股数）；无效响应明确记为模型输出无效，不捏造观点。
- **联网信息（2026-12-21，`hot_direction_v11`）**：AI 交易不再让模型自行联网。每次判断前程序通过 DeepSeek Search API（`POST /v1/tools/search`，`ai_web_search_enabled` 默认开，`ai_web_search_count` 默认 5）按事件标题执行**最多 1 次搜索（硬上限，不依赖提示词）**；结果注入 payload `search_results`（`{index,title,url,summary,published_at,site_name,authority}`）与 `search_meta`。提示词要求模型只依据 `search_results` 陈述外部事实，并在 `cited_sources` 返回支持结论的 index 数组；程序校验索引必须存在于本次结果（非法值丢弃），写入 `plan_json._cited_sources`（支持结论的引用）、`_search_results`（全部搜索候选）、`_search_status`（`verified` / `unverified` / `failed:*` / `empty` / `disabled` / `no_query`）。概览 `judgment` 返回 `search_status / evidence_sources / search_sources / search_query`；界面区分「支持结论的引用（来自本次检索）」与「搜索候选（未作为结论依据）」，搜索结果为空或无可核对引用时显示「已搜索，但未核实」，搜索失败显示「联网搜索失败」。历史 v2–v10 记录的 `web_sources` 仍兼容展示。
- **LLM/搜索成本**：Search API 按成功请求计费（约 0.0054 元/次），每轮最多调用次数 = `ai_candidates_per_cycle`（默认 3）；`search_results` 条数由 `ai_web_search_count` 控制以限制注入 token。
- 原模拟执行闸门保留，实际每股买入成本（含买入费）不低于方向概率则拒绝；该条件不代表波段退出的预期收益。最近判断复用 `plan_json` 保存，概览返回判断时最小股数的参考买入均价，与实际成交价区分。不调整实际交易、后台退出或主模型配置。

| 配置键 | 默认 | 说明 |
|---|---|---|
| `ai_candidates_per_cycle` | 3 | 每轮最多让模型评估的本地市场数（按 24h 成交量优先） |
| `ai_max_order_usd` | 5 | 单笔最大资金占用 |
| `ai_min_order_usd` | 1 | AI 交易单笔最低买入金额（USD）；仍需同时满足市场最小股数（CLOB 当前普遍为 5 股） |
| `ai_max_market_usd` | 6 | 单市场最大资金占用 |
| `ai_max_event_usd` | 8 | 单事件（主盘口）最大资金占用，防同事件子选项相关集中 |
| `ai_min_target_edge` | 0.05 | 目标价卖出扣买入+卖出双边手续费后，每股最小净空间 |
| `ai_max_deadline_hours` | 720 | 计划允许的最晚退出小时数上限 |
| `ai_web_search_enabled` | true | 判断前是否调用 DeepSeek Search API（最多 1 次/事件） |
| `ai_web_search_count` | 5 | 每次搜索返回结果条数（1–10） |
| `book_staleness_sec` | 10 | 盘口新鲜度 |
| `market_excluded_categories` | sports/crypto/combos | 排除类别 |

闸门拒绝原因包含：`ACCOUNT_NOT_ACTIVE`、`AUTHORIZATION_EXPIRED`、`INVALID_ACTION_OR_TOKEN`、`MISSING_PRICE_RULES`、`PRICE_OUT_OF_RANGE`、`INVALID_EXIT_RULES`（需 止损 < 入场上限 < 目标）、`INVALID_DEADLINE_HOURS`、`EXCLUDED_CATEGORY`、`ALREADY_HOLDING`、`NO_BOOK/BOOK_SNAPSHOT/BOOK_STALE`、`EXTREME_PRICE`（盘口 <1.5% 或 >98.5%）、`MAX_LOSS_REACHED`、`INSUFFICIENT_CASH`、`BELOW_MIN_ORDER_SIZE`、`NO_LIQUIDITY_AT_LIMIT`、`ORDER_LIMIT_EXCEEDED`、`MARKET_LIMIT_EXCEEDED`、`EVENT_LIMIT_EXCEEDED`、`INVALID_STOP_LOSS`、`TARGET_NET_EDGE_TOO_LOW`。

模型调用记录在 `llm_usage_log`：`purpose=OTHER`、`role=ai_trading`，费用按定价表估算并单列在成绩单（模型调用次数/模型费 CNY）。

## 4. 页面

「AI 交易」页：
- 账户卡：模式/状态、授权预算、最大亏损、可用现金、持仓市值、总权益、已实现/未实现/扣费后总盈亏、累计手续费、毛盈亏、模型调用/模型费、成交笔数、拒绝/无机会次数、授权到期时间；顶部常驻「暂停新开仓」「恢复开新仓」。
- 授权表单（未授权或已到期时显示）：预算、最大允许亏损、授权天数；二次确认。
- 操作：「让 AI 找机会并检查退出（模拟成交）」「只检查止盈/止损/到期退出」「刷新」。
- 持仓与退出计划表：市场/方向/股数/成本价/入场价/目标止盈/止损/最晚退出（北京）/开仓理由与失效条件/浮盈（按最近价）。
- 决策记录：所有决策及风控拒绝原因（通俗中文）。

## 清理与去重

- 同一授权、同一子盘口只显示最新可见判断；历史计划仍保留，不覆盖成交和退出依据。
- 可清理单盘口或本轮判断，也可清理非成交决策。清理仅设置 `hidden_at`，不改策略运行、退出、成交流水、累计统计或审计。

## 5. 验收 / 测试

- `tests/test_ai_trading.py`：授权/暂停/恢复与预算；AI 计划通过闸门模拟买入、目标价触发止盈卖出与已实现盈亏；止损与亏损上限停止开新仓；目标空间不足被拒并记录原因；暂停/到期停止开新仓但保留退出；Search API 每次最多 1 次、cited_sources 校验（verified/unverified）、搜索失败降级、搜索开关关闭。
- `tests/test_adapters_contract.py`：LLM 适配器联网工具请求体（`tools`、无 `response_format`）、容错 JSON 解析与来源收集去重（现 AI 交易不使用）。
- `tests/test_deepseek_search.py`：Search API 单次请求体/鉴权/URL 清理/摘要截断、429 重试一次、4xx 不重试、空查询不触网。
- `tests/test_orderbook_panel.cjs`：热门盘口判断显示联网来源并过滤非 http(s) 链接。
- `tests/test_api.py`：`/api/ai-trading` 授权/概览/暂停/退出接口与口令校验。
- `tests/test_orderbook_panel.cjs`：AI 交易页面存在与账户/持仓/决策渲染。
