/* 本地单页前端：无外部依赖，所有请求发往同源 /api。界面文案全部中文；数据库枚举在展示层翻译。 */
const state = {
  token: sessionStorage.getItem('pm_token') || '',
  market: null,
  tokens: [],
  preview: null,
  tradingMode: 'READ_ONLY',
};

// 启动器可通过 URL hash 传入口令（hash 不会发送到服务器/访问日志），读入后立即清除地址栏 hash
(function initTokenFromHash() {
  const m = location.hash.match(/token=([^&]+)/);
  if (m) {
    try {
      state.token = decodeURIComponent(m[1]);
      sessionStorage.setItem('pm_token', state.token);
    } catch (e) { /* ignore */ }
    history.replaceState(null, '', location.pathname);
  }
})();

const $ = (id) => document.getElementById(id);
const fmt = (v) => (v === null || v === undefined ? '—' : String(v));

// ---------- 枚举中文映射 ----------
const T = {
  status: {
    SUBMITTING: '提交中', OPEN: '挂单中', PARTIALLY_FILLED: '部分成交', FILLED: '已成交',
    REJECTED: '已拒绝', UNKNOWN: '状态未知', CANCEL_REQUESTED: '撤单中', CANCELED: '已撤单', EXPIRED: '已过期',
  },
  side: { BUY: '买入', SELL: '卖出' },
  outcome: { YES: '是', NO: '否' },
  entry: {
    INITIAL_CAPITAL: '初始资金', BUY_PRINCIPAL: '买入本金', BUY_FEE: '买入手续费',
    SELL_PROCEEDS: '卖出所得', SELL_FEE: '卖出手续费', SETTLEMENT_PAYOUT: '结算赔付',
    REDEEM_PAYOUT: '赎回所得', REDEEM_FEE: '赎回手续费', FEE_REFUND: '费用退回', ADJUSTMENT: '调整',
  },
  role: { TAKER: '主动吃单（付费）', MAKER: '被动挂单（免费）', UNKNOWN: '未知' },
  source: { APP: '程序下单', WEB_EXTERNAL: '网页手动', SYSTEM: '系统' },
  orderType: {
    GTC: '限价挂单 GTC', GTD: '到期前有效 GTD', FOK: '全部成交否则取消 FOK', FAK: '部分成交即取消 FAK',
  },
  mode: { READ_ONLY: '只读模式', PAPER: '模拟盘', LIVE: '真实交易' },
  scope: { MANUAL: '手动', AUTOMATED: '自动化' },
  marketStatus: { OPEN: '开放交易', CLOSED: '已关闭', RESOLVED: '已结算', UNKNOWN: '未知' },
  recon: { OK: '对账正常', MISMATCH: '对账不一致', UNKNOWN: '尚未对账' },
  category: {
    politics: '政治', economics: '经济', economy: '经济', culture: '文化', weather: '天气',
    crypto: '加密货币', geopolitics: '地缘政治', sports: '体育', finance: '金融',
    tech: '科技', technology: '科技', elections: '选举', other: '其他', combos: '组合盘',
    // 手续费分类（feeType）回退显示名
    politics_elections: '政治·选举', zero: '其他（零费率）', sports_v3: '体育',
    crypto_v2: '加密货币', finance_prices: '金融', general: '综合',
  },
  eventType: { RECON_MISMATCH: '对账不一致', RISK_REJECTED: '风控拒绝', KILL_SWITCH: '总开关冻结' },
  level: { INFO: '提示', WARN: '警告', CRITICAL: '严重' },
  closeType: { SELL: '卖出平仓', RESOLUTION: '结算', REDEEM: '赎回' },
  alertType: { RECON_MISMATCH: '对账不一致', EXPIRY: '持仓到期提醒', REDEMPTION: '赎回提醒', BUDGET_WARN: '预算告警' },
  predStatus: { PENDING: '待结算', SCORED: '已评分', VOID: '作废' },
  redeem: { DETECTED: '已检测', REDEEMABLE: '可赎回', SUBMITTED: '已提交', CONFIRMED: '已确认到账', FAILED: '失败' },
};
const zh = (map, v) => (map && map[v] ? map[v] : (v === null || v === undefined ? '—' : String(v)));
const zhStatus = (v) => zh(T.status, v);
const zhSide = (v) => zh(T.side, v);
const zhOutcome = (v) => zh(T.outcome, v);
const zhCat = (v) => (v ? (T.category[String(v).toLowerCase()] || v) : '—');

const CFG_LABELS = {
  max_single_order_usd: '单笔订单金额上限（USD）',
  max_total_exposure_usd: '总敞口上限（USD，留空则为 null 时用比例）',
  max_total_exposure_pct: '总敞口占权益比例上限',
  max_market_exposure_usd: '单市场敞口上限（USD）',
  max_cluster_exposure_usd: '相关性簇敞口上限（USD）',
  max_daily_loss_usd: '当日已实现亏损上限（USD）',
  consecutive_failure_limit: '连续失败冻结阈值（次）',
  price_sanity_band_pct: '限价相对盘口中间价偏离阈值',
  reconcile_interval_sec: '对账周期（秒）',
  reconcile_max_age_sec: '对账结果可用时效（秒）',
  book_staleness_sec: '盘口过期阈值（秒）',
  slippage_cap: '模拟市价/止损卖出的滑点上限',
  conditional_max_attempts: '条件单最大重试次数',
  stop_loss_price_drawdown_pct: '价格回撤止损阈值',
  stop_loss_probability_points: '隐含概率下降止损阈值（百分点）',
  stop_loss_logic: '止损两条件组合方式（OR / AND）',
  auto_execute_enabled: '条件单自动执行开关（默认关）',
  protective_order_enabled: '保护性挂单开关（默认关）',
  paper_initial_capital: '模拟盘初始资金',
  paper_book_max_age_sec: '模拟盘可用盘口最大年龄（秒）',
  paper_queue_model: '被动成交排队模型',
  paper_passive_fill_fraction: '被动成交占对手显示量比例上限',
  paper_resting_auto_fill: '盘口更新时自动检查挂单成交',
  archive_top_markets: '存档抓取热门市场数量',
  archive_book_tokens: '存档抓取盘口的 token 数量',
  checklist_enabled: '下单前检查清单开关',
  checklist_blocking: '清单违规是否拦截（默认只提示）',
  checklist_min_price: '偏好价格区间下限',
  checklist_max_price: '偏好价格区间上限',
  checklist_avoid_new_above: '高于此价格不建议开新仓',
  checklist_min_edge_points: '要求的最小净优势点数',
  auto_translate_enabled: '后台自动把英文市场标题翻译为中文',
  ai_exit_watch_enabled: '后台检查 AI 模拟仓退出（不调用模型）',
  ai_exit_watch_interval_sec: 'AI 模拟仓退出检查间隔（秒，重启后生效）',
  ai_web_search_enabled: 'AI 交易：判断前调用 DeepSeek 联网搜索（硬上限 1 次/事件）',
  ai_web_search_count: 'AI 交易：每次搜索返回结果条数（1-10）',
  prediction_web_search_enabled: 'AI 预测：判断前调用 DeepSeek 联网搜索（硬上限 1 次/条预测）',
  prediction_web_search_count: 'AI 预测：每次搜索返回结果条数（1-10）',
  market_new_days: '新盘口视图：近 N 天内上架视为新盘口',
  market_new_min_liquidity_usd: '新盘口视图：最低流动性 USD（不设成交量门槛）',
  market_new_refresh_limit: '新盘口视图：刷新时按上架时间拉取的市场数上限',
  translate_batch_size: '每次翻译批量处理的市场数量',
  live_account_cache_sec: '真实账户只读快照缓存（秒）',
  expiry_remind_hours: '持仓到期前提前提醒（小时）',
  calendar_days: '到期日历默认展示未来天数',
  llm_roles: 'LLM 角色配置（JSON：primary/secondary/research 的 provider/model/触发阈值）',
  monthly_ai_budget_cny: 'AI 月度预算（CNY）',
  budget_warn_ratio: '预算告警比例（如 0.8）',
  budget_allow_manual_over: '超预算后是否允许手动预测',
  prediction_daily_budget: '每日自动预测次数上限',
  prediction_prompt_version: '预测提示词版本',
  scoreboard_min_sample: '记分板样本不足阈值',
  min_bin_n: '校准曲线每箱最小样本数',
  calibration_min_sample: '启用校准修正的最小样本数',
  calibration_min_improvement: '校准修正需在验证集改善的最小 Brier',
  llm_pricing_json: 'LLM 定价表（JSON）',
  credibility_action_table_json: '可信度评分操作对照表（JSON：区间→操作→交易笔数/资金比例）',
  min_closed_trades: '候选钱包最少已平仓笔数',
  min_observation_days: '候选钱包最少观察天数',
  min_ev_roi_per_trade: '候选钱包每笔 EV ROI 下限',
  max_drawdown_pct: '候选钱包最大回撤上限',
  max_single_trade_concentration: '单笔收益集中度上限',
  min_profit_factor: '盈亏比下限',
  consensus_window: '群体共识时间窗口（秒）',
  min_wallets_consensus: '群体共识最少合格钱包数',
  follow_delay_sec: '跟单回测延迟（秒）',
  watchlist_stale_days: '观察名单过期提示天数',
  watchlist_low_weight_days: '观察名单降权天数',
  watchlist_remove_days: '观察名单移出天数',
  smart_money_max_pages: '刷新钱包最多翻页次数',
  backtest_fee_rate: '跟单/回测估算费率',
  market_refresh_default_limit: '刷新热门市场默认入库数量（按24h成交量，最多100）',
  market_list_limit: '页面市场列表最大读取条数（默认100）',
  market_filter_min_liquidity_usd: '市场过滤：流动性（USD）下限',
  market_filter_min_volume_24h_usd: '市场过滤：24h 成交量（USD）下限',
  market_filter_min_probability: '市场过滤：概率下限（YES 或 NO 任一边低于此值隐藏）',
  market_filter_max_probability: '市场过滤：概率上限（YES 或 NO 任一边高于此值隐藏）',
  market_excluded_categories: '排除的市场类别关键词（如 sports/crypto/combos）',
  scan_max_markets: '单次扫描最多市场数',
  scan_default_size: '扫描假设买入股数',
  scan_max_spread: '扫描硬过滤：价差上限',
  scan_min_depth: '扫描硬过滤：卖盘深度下限',
  scan_min_hours: '扫描硬过滤：距结算最少小时',
  scan_max_days: '扫描硬过滤：距结算最多天数',
  scan_min_rules_clarity: '扫描硬过滤：规则清晰度下限',
  scan_default_rules_clarity: '无规则评分时默认清晰度',
  scan_min_net_edge: '扫描硬过滤：净 Edge 下限',
  scan_min_probability: '扫描硬过滤：模型概率下限（默认 0.015 = 1.5%）',
  scan_max_probability: '扫描硬过滤：模型概率上限（默认 0.985 = 98.5%）',
  scan_edge_full_score: '评分归一化：净 Edge 满分值',
  scan_depth_full_score: '评分归一化：深度满分股数',
  scan_roi_full_score: '评分归一化：ROI 满分值',
  scan_max_slippage: '评分：卖出口径滑点上限',
  scan_weights_json: '扫描因子权重（JSON）',
  scan_daily_llm_limit: '扫描每日 LLM 初筛上限',
  strategy_min_edge: 'AI 概率策略最小净 Edge',
  backtest_initial_capital: '回测初始资金',
  backtest_size: '回测每笔股数',
  min_backtest_trades: '回测最少样本数',
  backtest_slippage_model_json: '回测保守滑点模型（JSON）',
  conditional_check_interval_sec: '条件单检查周期（秒）',
  conditional_retry_cooldown_sec: '条件单重试冷却（秒）',
  daily_summary_hour_utc: '每日摘要 UTC 小时（1=北京 09:00）',
  daily_summary_minute_utc: '每日摘要 UTC 分钟',
  retention_days: '行情/盘口快照保留天数（0 = 不清理）',
  job_runs_retention_days: '调度记录保留天数（0 = 不清理）',
  job_runs_failed_retention_days: '失败调度记录保留天数（0 = 不清理）',
  backup_enabled: '每日数据库备份开关',
  backup_keep_count: '保留的备份份数',
  backup_hour_utc: '每日备份 UTC 小时（19 = 北京次日 03:00）',
  backup_minute_utc: '每日备份 UTC 分钟',
  scheduler_failure_alert_threshold: '调度连续失败告警阈值',
  heartbeat_alert_sec: '心跳缺失告警秒数',
};
const cfgLabel = (k) => CFG_LABELS[k] || k;

function toBeijing(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return String(iso);
  const parts = new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
  }).formatToParts(d).reduce((acc, p) => { acc[p.type] = p.value; return acc; }, {});
  return `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute}:${parts.second}（北京）`;
}

// 数字显示统一收口：金额默认 2 位小数；价格用美分（最多 1 位）；股数最多 2 位；极小费用最多 4 位
const fmtNum = (v, digits = 2) => {
  if (v === null || v === undefined || v === '') return '—';
  const n = Number(v);
  if (!isFinite(n)) return String(v);
  let s = n.toFixed(digits);
  if (s.includes('.')) s = s.replace(/0+$/, '').replace(/\.$/, '');
  return s === '-0' ? '0' : s;
};
const usd = (v) => {
  if (v === null || v === undefined || v === '') return '—';
  const n = Number(v);
  if (!isFinite(n)) return String(v);
  return (n < 0 ? '-$' : '$') + Math.abs(n).toFixed(2);
};
const usdFine = (v) => {
  if (v === null || v === undefined || v === '') return '—';
  const n = Number(v);
  if (!isFinite(n)) return String(v);
  const a = Math.abs(n);
  return (n < 0 ? '-$' : '$') + fmtNum(a, a >= 1 ? 2 : 4);
};
const pct = (v) => {
  if (v === null || v === undefined || v === '') return '—';
  const n = Number(v);
  if (!isFinite(n)) return String(v);
  return (n >= 0 ? '+' : '') + n.toFixed(2) + '%';
};
const ratioPct = (v) => {
  if (v === null || v === undefined || v === '') return '—';
  const n = Number(v);
  if (!isFinite(n)) return String(v);
  return fmtNum(n * 100, 2) + '%';
};
const ratePct = (v) => {
  if (v === null || v === undefined || v === '') return '—';
  const n = Number(v);
  if (!isFinite(n)) return String(v);
  return fmtNum(n * 100, 2) + '%';
};
const shares = (v) => fmtNum(v, 2);
const orderShares = (v) => {
  if (v === null || v === undefined || v === '') return '';
  const n = Number(v);
  if (!isFinite(n)) return '';
  return fmtNum(Math.floor(n * 100) / 100, 2);
};
const cents = (v) => {
  if (v === null || v === undefined || v === '') return '—';
  const n = Number(v);
  if (!isFinite(n)) return String(v);
  return fmtNum(n * 100, 1) + '¢';
};

function esc(s) {
  return String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function toast(msg, isErr = false) {
  const el = $('toast');
  el.textContent = msg;
  el.className = 'toast' + (isErr ? ' err' : '');
  clearTimeout(el._t);
  el._t = setTimeout(() => el.classList.add('hidden'), isErr ? 6500 : 3000);
}

async function api(path, opts = {}) {
  const headers = Object.assign({ 'Content-Type': 'application/json' }, opts.headers || {});
  if (opts.mutate) headers['X-Access-Token'] = state.token;
  const res = await fetch(path, {
    method: opts.method || 'GET',
    headers,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  let data = null;
  try { data = await res.json(); } catch (e) { /* ignore */ }
  if (!res.ok) {
    const err = (data && data.error) || { code: 'HTTP_' + res.status, message: '请求失败', details: {} };
    const e = new Error(err.message || '请求失败');
    e.code = err.code; e.details = err.details; e.httpStatus = res.status;
    throw e;
  }
  return data ? data.data : null;
}

function errText(e) {
  let msg = e.message || String(e);
  const vs = e.details && e.details.violations;
  if (Array.isArray(vs) && vs.length) {
    msg += '\n' + vs.map(v => `· ${v.rule ? v.rule + '：' : ''}${v.message || ''}`).join('\n');
  }
  return msg;
}

function kv(target, pairs) {
  $(target).innerHTML = pairs.map(([k, v]) => `<div class="kv"><span class="k">${k}</span><span class="v">${fmt(v)}</span></div>`).join('');
}

// ---------- 头部/健康 ----------
function applyTradingModeUI() {
  const isLive = state.tradingMode === 'LIVE';
  const wrap = $('tradeFormWrap');
  const notice = $('tradeUnavailable');
  if (wrap) { if (isLive) wrap.classList.remove('hidden'); else wrap.classList.add('hidden'); }
  if (notice) { if (isLive) notice.classList.add('hidden'); else notice.classList.remove('hidden'); }
  if (!isLive) clearPreview();
}

async function refreshHealth() {
  try {
    const h = await api('/api/health');
    state.tradingMode = h.trading_mode || 'READ_ONLY';
    const badge = $('modeBadge');
    badge.className = 'badge ' + (h.trading_mode === 'LIVE' ? 'live' : h.trading_mode === 'PAPER' ? 'paper' : 'read-only');
    badge.textContent = h.trading_mode === 'LIVE'
      ? `真实交易 · ${zh(T.scope, h.live_scope)}`
      : (h.trading_mode === 'PAPER' ? '模拟盘' : '只读模式');
    const liveRow = $('liveModeRow');
    if (liveRow) {
      if (h.allow_live_trading) liveRow.classList.remove('hidden');
      else liveRow.classList.add('hidden');
    }
    const recBtn = $('btnReconcile');
    if (recBtn) {
      if (h.trading_mode === 'LIVE') recBtn.classList.remove('hidden');
      else recBtn.classList.add('hidden');
    }
    const unlockBtn = $('btnUnlockLive');
    if (unlockBtn) {
      if (h.trading_mode === 'LIVE') unlockBtn.classList.add('hidden');
      else unlockBtn.classList.remove('hidden');
    }
    const lockBtn = $('btnLock');
    if (lockBtn) {
      if (h.allow_live_trading && h.trading_mode === 'LIVE') lockBtn.classList.remove('hidden');
      else lockBtn.classList.add('hidden');
    }
    const killOn = $('btnKillOn');
    const killOff = $('btnKillOff');
    if (killOn) killOn.disabled = !!h.kill_switch_engaged;
    if (killOff) killOff.disabled = !h.kill_switch_engaged;
    applyTradingModeUI();
    const kb = $('killBadge');
    kb.classList.remove('hidden');
    kb.className = 'badge ' + (h.kill_switch_engaged ? 'bad' : 'ok');
    kb.textContent = h.kill_switch_engaged ? '总开关已冻结' : '总开关正常';
    const rb = $('reconBadge');
    rb.classList.remove('hidden');
    rb.className = 'badge ' + (h.recon_status === 'OK' ? 'ok' : h.recon_status === 'MISMATCH' ? 'bad' : 'read-only');
    rb.textContent = zh(T.recon, h.recon_status);
    $('gateHint').textContent =
      `当前模式：${h.trading_mode === 'LIVE' ? '真实交易（' + zh(T.scope, h.live_scope) + '）' : '只读'} · ` +
      `总开关：${h.kill_switch_engaged ? '已冻结（新下单被拦截）' : '正常'} · ` +
      `真实交易总闸：${h.allow_live_trading ? '已开启' : '关闭'} · 订单唯一识别（A-09）：${h.a09_verified ? '已验证' : '未验证'} · ` +
      `对账：${zh(T.recon, h.recon_status)}${h.last_reconciled_at ? '（最近 ' + toBeijing(h.last_reconciled_at) + '）' : ''} · ` +
      `调度：${h.scheduler_running ? '运行中' : '已停止'} · ` +
      `心跳延迟：${h.heartbeat_age_sec === null ? '—' : h.heartbeat_age_sec.toFixed(1) + ' 秒'}`;
  } catch (e) { toast('健康检查失败：' + errText(e), true); }
}

async function loadLiveWallet(force = false) {
  try {
    const w = await api('/api/account/live' + (force ? '?refresh=true' : ''));
    if (!w.available) {
      kv('liveAccountBox', [['状态', '未同步：' + (w.reason || '未配置')]]);
      $('liveAccountNote').textContent = '';
      document.querySelector('#livePositionTable tbody').innerHTML = '<tr><td colspan="10" class="muted">未配置真实钱包地址</td></tr>';
      return 'UNAVAILABLE';
    }
    kv('liveAccountBox', [
      ['pUSD 现金余额', usd(w.cash_balance)],
      ['持仓市值', usd(w.positions_value)],
      ['总权益（现金+持仓）', usd(w.total_equity)],
      ['持仓数量', w.positions_count],
      ['钱包地址', w.address ? w.address.slice(0, 8) + '…' + w.address.slice(-6) : '—'],
      ['签名类型', Number(w.signature_type) === 3 ? 'POLY_1271（3）' : fmt(w.signature_type)],
      ['同步时间', toBeijing(w.synced_at)],
    ]);
    $('liveAccountNote').textContent = (w.errors && w.errors.length ? '部分数据获取失败：' + w.errors.join('；') : '与 Polymarket 网页一致的账户数据；来源：' + (w.source || ''));
    const rows = w.positions || [];
    document.querySelector('#livePositionTable tbody').innerHTML = rows.map(p => '<tr>' +
      '<td title="' + esc(p.title || '') + '">' + esc(p.title_zh || p.title || p.market_id || '') +
        (p.title_zh && p.title ? '<br><span class="muted">' + esc(p.title) + '</span>' : '') + '</td>' +
      '<td>' + zhOutcome(String(p.outcome || '').toUpperCase()) + '</td>' +
      '<td>' + shares(p.size) + '</td>' +
      '<td>' + cents(p.avg_price) + '</td><td>' + cents(p.current_price) + '</td>' +
      '<td>' + usd(p.current_value) + '</td>' +
      '<td>' + usd(p.unrealized_pnl) + '（' + pct(p.percent_pnl) + '）</td>' +
      '<td>' + (p.end_date ? esc(toBeijing(p.end_date)) : '—') + '</td>' +
      '<td>' + (p.redeemable ? '是' : '') + '</td>' +
      '<td>' + (p.redeemable
        ? '<a href="https://polymarket.com/portfolio" target="_blank" rel="noopener noreferrer">去 Polymarket 网页赎回</a>'
        : `<button class="small" data-pos-check="${esc(p.token_id || '')}">分析</button> <button class="small" data-pos-sell="${esc(p.token_id || '')}" data-pos-market="${esc(p.market_id || '')}" data-pos-outcome="${esc(String(p.outcome || '').toUpperCase())}" data-pos-size="${esc(p.size || '')}">卖出</button>`) +
      '</td></tr>').join('') ||
      '<tr><td colspan="10" class="muted">暂无持仓</td></tr>';
    document.querySelectorAll('[data-pos-sell]').forEach(btn => btn.addEventListener('click', () => {
      jumpToTrade(btn.dataset.posMarket, btn.dataset.posSell, btn.dataset.posOutcome, 'SELL', btn.dataset.posSize);
    }));
    document.querySelectorAll('[data-pos-check]').forEach(btn => {
      btn.disabled = !btn.dataset.posCheck;
      btn.addEventListener('click', () => runPositionCheck(btn.dataset.posCheck));
    });
    if (w.stale) return 'STALE';
    return w.errors?.length ? 'PARTIAL' : 'FRESH';
  } catch (e) {
    toast('真实账户加载失败：' + errText(e), true);
    return 'FAILED';
  }
}

let positionCheckPending = false;
let positionCheckVersion = 0;
const POSITION_STATUS = { STOP_LOSS: '触及止损线', PROFIT_REVIEW: '止盈待复核', NO_TRIGGER: '暂未触发',
  UNAVAILABLE: '暂不能判断', REDEEMABLE: '已结算，可赎回' };
const POSITION_REASONS = { DRAWDOWN: '相对成本的跌幅达到阈值', POINTS: '买一价比成本低到设定的价差', BOTH: '两条止损线均已触及',
  TARGET: '买一价达到已设置的止盈目标', SMALL_UPSIDE: '已有浮盈，买一接近满额结算价；请比较现在卖和等待结算',
  NO_COST: '缺少有效持仓成本', NO_SIZE: '缺少有效持仓数量', NO_FRESH_BOOK: '没有新鲜的交易所盘口', NO_BID: '买盘无有效报价',
  NONE: '未触及当前规则，不等于建议继续持有。', SETTLED: '请到 Polymarket 持仓页核对可赎回状态。' };

async function runPositionCheck(tokenId = '') {
  if (positionCheckPending) return;
  const version = ++positionCheckVersion;
  const box = $('positionCheckResults');
  const button = $('btnPositionCheck');
  positionCheckPending = true;
  button.disabled = true;
  box.textContent = '正在获取最新持仓和买盘…';
  try {
    const data = await api('/api/account/live/position-check' + (tokenId ? '?token_id=' + encodeURIComponent(tokenId) : ''),
                           {headers: {'X-Access-Token': state.token}});
    if (version !== positionCheckVersion) return;
    if (!data.available) { box.textContent = '账户未配置，无法分析。'; return; }
    box.innerHTML = data.positions.map(p => {
      const price = p.best_bid == null ? '' : `成本 ${cents(p.entry)} · 买一 ${cents(p.best_bid)} · 相对变动 ${ratioPct(p.relative_change)} · 报价 ${toBeijing(p.ts_ms)}`;
      const thresholds = p.stop_drawdown == null ? '' : `止损参考：跌幅 ${ratioPct(p.stop_drawdown)} ${p.stop_logic === 'AND' ? '且' : '或'} 价差 ${cents(p.stop_points)}${p.take_profit == null ? '' : ' · 止盈目标 ' + cents(p.take_profit)}`;
      const depth = p.below_minimum ? `持仓低于最小下单量 ${shares(p.min_qty)} 股。` : p.covered_qty == null ? '' :
        `可见买盘覆盖 ${shares(p.covered_qty)} / ${shares(p.quantity)} 股${p.full_exit_covered ? '' : '（不足整笔）'}；${p.estimated_proceeds == null ? '净回款不可估算' : '扣费后约 ' + usdFine(p.estimated_proceeds)}。未扣已挂单冻结股数。`;
      const settle = p.settle_if_wins == null ? '' : `整笔持有至结算：该选项胜出 ${usdFine(p.settle_if_wins)}，落败 $0。`;
      return `<div class="item"><b>${esc(p.title || p.market_id || '未命名市场')} · ${esc(zhOutcome(String(p.outcome || '').toUpperCase()))}</b>
        <span class="tag ${p.status === 'STOP_LOSS' ? 'CRITICAL' : p.status === 'PROFIT_REVIEW' ? 'WARN' : ''}">${esc(POSITION_STATUS[p.status] || p.status)}</span>
        <div>${esc(POSITION_REASONS[p.reason] || '')}</div>${[price, thresholds, depth, settle].filter(Boolean).map(s => `<div class="hint">${esc(s)}</div>`).join('')}</div>`;
    }).join('') || '<p class="hint">没有查到对应持仓，可能已经卖出或结算。</p>';
  } catch (e) {
    if (version === positionCheckVersion) box.textContent = e.code === 'UNAUTHORIZED'
      ? '请先在页面顶部保存访问口令。' : '持仓分析失败：' + errText(e);
  } finally {
    positionCheckPending = false;
    button.disabled = false;
  }
}

// ---------- 市场 ----------
let listVersion = 0;
let detailVersion = 0;
let bookVersion = 0;
let previewVersion = 0;
let returnMarket = null;
const MARKET_AUTO_REFRESH_MS = 3 * 60 * 1000;
const AI_ANALYSIS_MAX_OPTIONS = 60;
const AI_ANALYSIS_STOP_CODES = ['UNAUTHORIZED', 'BUDGET_EXCEEDED', 'LLM_ROLE_DISABLED'];
let marketGroupsByKey = {};
let marketById = {};
let marketSnapshotIds = null;
const newMarketIds = new Set();
let marketLoadInFlight = 0;
let lastMarketAutoRefreshAt = Date.now();
let marketAutoRefreshBusy = false;
let marketMetaBase = '';
let marketAutoRefreshNote = '';
let aiAnalysisState = { running: false, cancel: false };

const PAGE_SIZE = 30;
function pageWindow(total, wanted) {
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const page = Math.min(Math.max(0, wanted), pages - 1);
  return { page, pages, start: page * PAGE_SIZE, end: Math.min(total, (page + 1) * PAGE_SIZE) };
}

function attachPager(container, selector, anchor = container) {
  let page = 0;
  let bar;
  function update() {
    const rows = [...container.querySelectorAll(selector)].filter(row => !row.classList.contains('page-filtered'));
    const w = pageWindow(rows.length, page);
    page = w.page;
    for (const row of container.querySelectorAll('.page-filtered')) row.classList.add('page-off');
    rows.forEach((row, i) => row.classList[i < w.start || i >= w.end ? 'add' : 'remove']('page-off'));
    if (!bar && w.pages > 1) {
      bar = document.createElement('div');
      bar.className = 'btn-row list-pager';
      bar.innerHTML = '<button type="button" class="small">上一页</button><span aria-live="polite"></span><button type="button" class="small">下一页</button>';
      bar.firstElementChild.addEventListener('click', () => { page--; update(); });
      bar.lastElementChild.addEventListener('click', () => { page++; update(); });
      anchor.after(bar);
    }
    if (bar) {
      bar.hidden = w.pages <= 1;
      bar.firstElementChild.disabled = !page;
      bar.lastElementChild.disabled = page >= w.pages - 1;
      bar.children[1].textContent = `第 ${page + 1}/${w.pages} 页 · ${rows.length} 条`;
    }
  }
  new MutationObserver(update).observe(container, {childList: true});
  container.addEventListener('pager-update', () => { page = 0; update(); });
  update();
}

function bindListPagers() {
  if (typeof MutationObserver === 'undefined') return;
  const add = (el, selector, anchor) => {
    if (!el || el.dataset.paged) return;
    el.dataset.paged = '1';
    attachPager(el, selector, anchor);
  };
  for (const table of document.querySelectorAll('table[id]')) {
    add(table.tBodies[0], ':scope > tr:not(:has(td[colspan]))', table.closest('.table-wrap') || table);
  }
  for (const id of ['marketList', 'smRefList', 'smSignals', 'aiJudgmentList', 'aiDecisionList', 'alertList', 'riskList', 'positionCheckResults', 'smBlacklist']) {
    add($(id), ':scope > div:not(.market-detail-slot)');
  }
  const groups = $('marketList');
  const bindGroups = () => {
    for (const children of groups.querySelectorAll('.market-group-children')) add(children, ':scope > .child-row');
  };
  new MutationObserver(bindGroups).observe(groups, {childList: true});
  bindGroups();
}

function activateTab(name) {
  document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
  document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
  document.querySelector(`.tab[data-tab="${name}"]`).classList.add('active');
  $('tab-' + name).classList.add('active');
  if (name === 'trade' && typeof setTimeout === 'function') setTimeout(() => { marketAutoRefreshTick(); }, 0);
}

function voteCell(m, groupPreview = false) {
  const side = (outcome, value, delta = '') => {
    const price = value == null || String(value).trim() === '' ? NaN : Number(value);
    if (!Number.isFinite(price) || price < 0 || price > 1) {
      return `<div class="vote-side"><span class="vote-label">${outcome} 报价暂无数据</span></div>`;
    }
    const pct = price * 100;
    return `<div class="vote-side vote-${outcome.toLowerCase()}">
      <span class="vote-label">${outcome}</span>
      <div class="vote-top"><span class="vote-pct">${fmtNum(pct, 2)}%</span>${delta}</div>
      <div class="vote-bar" aria-hidden="true"><span class="vote-fill" style="width:${pct.toFixed(3)}%"></span></div>
    </div>`;
  };
  let delta = '';
  const rawC = m.price_change_24h === null || m.price_change_24h === undefined || m.price_change_24h === '' ? NaN : Number(m.price_change_24h);
  if (isFinite(rawC)) {
    const d = rawC * 100;
    if (Math.abs(d) >= 0.05) delta = `<span class="vote-delta ${d > 0 ? 'up' : 'down'}" title="24 小时变动（百分点）">${d > 0 ? '▲' : '▼'} ${Math.abs(d).toFixed(1)} pp</span>`;
    else delta = '<span class="vote-delta flat" title="24 小时变动（百分点）">0.0 pp</span>';
  }
  const previewLabel = groupPreview
    ? `<span class="vote-label">最热子选项参考价${typeof groupPreview === 'string' && groupPreview
      ? ` · <b class="hot-opt-name">${esc(groupPreview)}</b>` : ''}</span>`
    : '';
  return `<div class="vote-cell">
    ${previewLabel}
    <div class="vote-pair">${side('YES', m.yes_price, delta)}${side('NO', m.no_price)}</div>
  </div>`;
}

// 最小价位/最小股数不逐行写字：只用颜色圆点区分（悬停看数值，详情里看完整值）。
function tickClass(m) {
  const tick = m.tick_size === null || m.tick_size === undefined || m.tick_size === '' ? NaN : Number(m.tick_size);
  if (!isFinite(tick) || Math.abs(tick - 0.01) <= 1e-9) return '';
  return tick < 0.01 ? 'tick-fine' : 'tick-coarse';
}

function attrChips(m) {
  let out = '';
  const tc = tickClass(m);
  if (tc === 'tick-fine') {
    out += `<span class="tick-dot tick-fine" title="最小价位 ${esc(m.tick_size)}（比常规 0.01 更细）"></span>`;
  } else if (tc === 'tick-coarse') {
    out += `<span class="tick-dot tick-coarse" title="最小价位 ${esc(m.tick_size)}（比常规 0.01 更粗）"></span>`;
  }
  const minQty = m.min_order_size === null || m.min_order_size === undefined || m.min_order_size === '' ? NaN : Number(m.min_order_size);
  if (isFinite(minQty) && minQty > 5) {
    out += `<span class="minq-dot" title="最小股数 ${esc(m.min_order_size)} 股（高于常规 5 股）"></span>`;
  }
  return out;
}

function marketLabel(m) {
  return (m && (m.option_label_zh || m.option_label)) || '';
}

function marketFeeLabel(m) {
  if (m.fees_enabled === false || m.fees_enabled === 0) return '免交易手续费';
  const rate = Number(m.fee_rate);
  return Number.isFinite(rate) && rate > 0
    ? `基础费率 ${fmtNum(rate * 100, 6)}%`
    : '费率未确认';
}

function daysLeftInfo(m) {
  const iso = m && m.end_date_utc;
  if (!iso) return null;
  const end = new Date(iso);
  if (isNaN(end.getTime())) return null;
  const diffMs = end.getTime() - Date.now();
  if (diffMs <= 0) return { text: '已到截止时间', cls: 'soon' };
  const days = Math.ceil(diffMs / 86400000);
  return { text: `剩 ${days} 天`, cls: days <= 14 ? 'soon' : '' };
}

function endDateCellHtml(m, prefix = '') {
  const date = m && m.end_date_beijing ? m.end_date_beijing.replace(' 北京时间', '（北京）') : '—';
  const info = daysLeftInfo(m);
  const left = info ? `<br><span class="days-left ${info.cls}">${esc(info.text)}</span>` : '';
  return `<span class="end-date">${esc(prefix + date)}</span>${left}`;
}

function groupEndDateHtml(markets) {
  const times = (markets || []).map(m => m && m.end_date_utc ? new Date(m.end_date_utc).getTime() : NaN).filter(isFinite);
  if (!times.length) return '—';
  const earliest = Math.min(...times);
  const target = (markets || []).find(m => m && m.end_date_utc && new Date(m.end_date_utc).getTime() === earliest);
  const multi = new Set(times).size > 1;
  return endDateCellHtml(target, multi ? '最早 ' : '');
}

function fmtVolumeUsd(v) {
  if (v === null || v === undefined || v === '') return '—';
  const n = Number(v);
  if (!isFinite(n)) return String(v);
  if (n >= 100000000) return '$' + fmtNum(n / 100000000, 2) + '亿';
  if (n >= 10000) return '$' + fmtNum(n / 10000, 1) + '万';
  if (n >= 1000) return '$' + fmtNum(n / 1000, 1) + '千';
  return '$' + fmtNum(n, 0);
}

function volumeCellHtml(v) {
  if (v === null || v === undefined || v === '') return '<span class="muted">—</span>';
  const n = Number(v);
  const title = isFinite(n) ? ` title="24h 成交量 $${n.toFixed(2)}"` : '';
  return `<span class="vol-val"${title}>${esc(fmtVolumeUsd(v))}</span>`;
}

function groupVolumeOf(g, markets) {
  if (g && g.total_volume !== null && g.total_volume !== undefined && g.total_volume !== '') return g.total_volume;
  const first = markets && markets[0];
  return first && first.volume_24h !== undefined ? first.volume_24h : null;
}

function marketRowHtml(m, extraClass = '', optionNumber = null, isNew = false, volume = null) {
  const lbl = marketLabel(m);
  const kind = optionNumber === null ? '单一市场' : `子选项 ${String(optionNumber).padStart(2, '0')}`;
  const chip = (lbl ? `<span class="opt-chip">${esc(lbl)}</span> ` : '') + attrChips(m);
  const tcls = tickClass(m);
  const cls = ['market-row', extraClass, tcls].filter(Boolean).join(' ');
  const aiBtn = `<button type="button" class="small ai-analyze-btn" data-ai-analyze-market="${esc(m.id)}">AI 分析</button>`;
  return `<div class="${cls}" data-id="${esc(m.id)}">
      <div class="m-title"><span class="market-kind">${kind}</span>${isNew ? '<span class="new-badge">新</span>' : ''}${chip}${esc(m.question_zh || m.question || m.id)}${m.question_zh ? `<br><span class="muted">原文：${esc(m.question)}</span>` : ''}<span class="market-fee">${marketFeeLabel(m)}</span></div>
      ${voteCell(m)}
      <div>${esc(zhCat(m.display_category || m.category))}</div>
      <div>${endDateCellHtml(m)}</div>
      ${optionNumber === null ? `<div>${volumeCellHtml(volume)}</div><div>${aiBtn}</div>`
        : `<div class="child-actions">${m.status === 'OPEN'
          ? `<button type="button" class="small child-buy-yes" data-child-outcome="YES">买 YES</button><button type="button" class="small child-buy-no" data-child-outcome="NO">买 NO</button>${aiBtn}`
          : '<button type="button" class="small" data-child-outcome="">查看详情</button>'}</div>`}</div>`;
}

function groupKeyOf(g) {
  const markets = Array.isArray(g.markets) && g.markets.length ? g.markets : (g.hot_market ? [g.hot_market] : []);
  const hot = g.hot_market || markets[0] || {};
  const title = g.title || hot.question_zh || hot.question || '';
  return g.event_id || g.group_key || title;
}

function marketGroupHtml(g, newIds = null, expandedSet = null) {
  const markets = Array.isArray(g.markets) && g.markets.length ? g.markets : (g.hot_market ? [g.hot_market] : []);
  const isGroup = !!(g.is_group || markets.length > 1);
  if (!markets.length) return '';
  const isNew = (m) => !!(newIds && m && m.id && newIds.has(m.id));
  if (!isGroup) return marketRowHtml(markets[0], '', null, isNew(markets[0]), groupVolumeOf(g, markets));
  const hot = g.hot_market || markets[0];
  const title = g.title || hot.question_zh || hot.question || '';
  const titleOrig = g.title_original && g.title_original !== title
    ? `<br><span class="muted">原文：${esc(g.title_original)}</span>` : '';
  const hotLbl = marketLabel(hot) || hot.question_zh || hot.question || '未命名选项';
  const gid = groupKeyOf(g);
  const expanded = !!(expandedSet && expandedSet.has(gid));
  return `<div class="market-group${expanded ? ' expanded' : ''}" data-group="${esc(gid)}">
    <div class="market-group-main" data-group-toggle="${esc(gid)}" role="button" tabindex="0" aria-expanded="${expanded ? 'true' : 'false'}">
      <div class="m-title"><span class="market-kind">主盘口</span>${isNew(hot) ? '<span class="new-badge">新</span>' : ''}<span class="group-title">${esc(title)}</span>${titleOrig}</div>
      ${voteCell(hot, hotLbl)}
      <div>${esc(zhCat(hot.display_category || hot.category))}</div>
      <div class="muted"><span class="opt-count">共 ${markets.length} 个选项</span><span class="group-expand-hint"> · 点行展开/收起</span><br>${groupEndDateHtml(markets)}</div>
      <div>${volumeCellHtml(groupVolumeOf(g, markets))}</div>
      <div><button type="button" class="small ai-analyze-btn" data-ai-analyze-group="${esc(gid)}" title="逐个分析该主盘口下全部子选项">AI 分析</button></div>
    </div>
    <div class="market-group-children">
      <div class="child-list-heading">子选项列表 <span>${markets.length} 项 · 点主盘口行展开/收起；子项可看盘口、下单或单独 AI 分析</span></div>
      ${markets.map((m, i) => marketRowHtml(m, 'child-row', i + 1, isNew(m))).join('')}
    </div>
  </div>`;
}

function normalizeMarketGroups(data) {
  const rawGroups = Array.isArray(data) ? data : ((data && data.groups) || []);
  return rawGroups.map(g => (g && Array.isArray(g.markets)) ? g : ({
    is_group: false, event_id: g.event_id, group_key: 'market:' + (g.id || ''),
    title: g.question_zh || g.question || g.id || '', hot_market: g, markets: [g], market_count: 1,
    total_volume: g.total_volume !== undefined ? g.total_volume : (g.volume_24h !== undefined ? g.volume_24h : null),
  }));
}

function collectMarketIds(groups) {
  const ids = new Set();
  groups.forEach(g => {
    const ms = Array.isArray(g.markets) && g.markets.length ? g.markets : (g.hot_market ? [g.hot_market] : []);
    ms.forEach(m => { if (m && m.id) ids.add(m.id); });
  });
  return ids;
}

function updateMarketSnapshot(groups, markNew = true) {
  const next = collectMarketIds(groups);
  let newCount = 0;
  if (marketSnapshotIds && markNew) {
    next.forEach(id => { if (!marketSnapshotIds.has(id)) { newMarketIds.add(id); newCount++; } });
  }
  marketSnapshotIds = next;
  return newCount;
}

function marketMetaText(groups, q, newOnly = false) {
  const totalMarkets = groups.reduce((n, g) => n + ((g.markets || []).length), 0);
  const multiCount = groups.filter(g => g.is_group || (g.markets || []).length > 1).length;
  if (newOnly) {
    return (q ? `新盘口搜索「${q}」：` : '新盘口视图：') +
      `${groups.length} 个主盘口（共 ${totalMarkets} 个市场，其中多选项盘口 ${multiCount} 个；按 Gamma 上架时间筛选，已放宽成交量门槛、只保留达到最低流动性的新盘口，按上架时间从新到旧排列）`;
  }
  return q
    ? `本地搜索「${q}」：${groups.length} 个主盘口（共 ${totalMarkets} 个市场；搜索不受「只看新盘口」与成交量/流动性门槛限制；未找到可点“在 Polymarket 在线搜索”）`
    : `本地已缓存并显示 ${groups.length} 个主盘口（共 ${totalMarkets} 个市场，其中多选项盘口 ${multiCount} 个；点击主盘口行展开/收起子选项，行右侧「AI 分析」一键分析；按事件 24h 成交量排序，已过滤被排除类别，以及 YES 或 NO 参考价任一边 <8% 或 >92% 的极端市场）`;
}

function setMarketMeta(base, includeNote = true) {
  $('marketMeta').textContent = (base || '') + (includeNote && marketAutoRefreshNote ? '；' + marketAutoRefreshNote : '');
}

function localClockText() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, '0');
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function bindMarketListEvents(list) {
  list.querySelectorAll('.market-group-main').forEach(main => {
    const toggle = (e) => {
      if (e && e.target && e.target.closest && e.target.closest('button')) return;
      const grp = main.parentElement;
      if (!grp) return;
      const open = !grp.classList.contains('expanded');
      if (open) grp.classList.add('expanded'); else grp.classList.remove('expanded');
      main.setAttribute('aria-expanded', open ? 'true' : 'false');
    };
    main.addEventListener('click', toggle);
    main.addEventListener('keydown', (e) => {
      if (e.target && e.target.closest && e.target.closest('button')) return;
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggle(); }
    });
  });
  list.querySelectorAll('[data-child-outcome]').forEach(button => button.addEventListener('click', (e) => {
    e.stopPropagation();
    const row = button.closest('.child-row');
    if (row) openMarket(row.dataset.id, undefined, button.dataset.childOutcome);
  }));
  // 子选项行：点击行内空白处（非按钮）切换展开/收起详情，和主盘口标题的开关一致
  list.querySelectorAll('.market-row.child-row').forEach(row => row.addEventListener('click', (e) => {
    if (e.target.closest('button')) return;
    const md = $('marketDetail');
    const isOpen = state.market && state.market.id === row.dataset.id &&
      !md.classList.contains('hidden') && md.parentElement !== $('detailHolder');
    if (isOpen) closeDetail(); else openMarket(row.dataset.id);
  }));
  list.querySelectorAll('.market-row:not(.child-row)').forEach(row => row.addEventListener('click', (e) => {
    if (e.target && e.target.closest && e.target.closest('button')) return;
    const md = $('marketDetail');
    const isOpen = state.market && state.market.id === row.dataset.id &&
      !md.classList.contains('hidden') && md.parentElement !== $('detailHolder');
    if (isOpen) closeDetail(); else openMarket(row.dataset.id);
  }));
  list.querySelectorAll('[data-ai-analyze-group]').forEach(btn => btn.addEventListener('click', (e) => {
    e.stopPropagation();
    const g = marketGroupsByKey[btn.dataset.aiAnalyzeGroup];
    if (g) startGroupAiAnalysis(g);
  }));
  list.querySelectorAll('[data-ai-analyze-market]').forEach(btn => btn.addEventListener('click', (e) => {
    e.stopPropagation();
    startMarketAiAnalysis(btn.dataset.aiAnalyzeMarket);
  }));
}

function renderMarketGroups(groups, opts = {}) {
  const { preserveExpanded = null, newIds = newMarketIds } = opts;
  // 重新渲染前收回详情，并使旧列表上的请求失效。
  closeDetail();
  marketGroupsByKey = {};
  marketById = {};
  for (const g of groups) {
    const ms = Array.isArray(g.markets) && g.markets.length ? g.markets : (g.hot_market ? [g.hot_market] : []);
    if (!ms.length) continue;
    marketGroupsByKey[groupKeyOf(g)] = g;
    for (const m of ms) if (m && m.id) marketById[m.id] = m;
  }
  const list = $('marketList');
  list.innerHTML = groups.map(g => marketGroupHtml(g, newIds, preserveExpanded)).join('') ||
    '<div class="muted" style="padding:12px">暂无市场，点击“从 Polymarket 刷新”</div>';
  bindMarketListEvents(list);
}

async function loadMarkets(refresh = false, opts = {}) {
  const version = ++listVersion;
  const q = $('marketQuery').value.trim();
  marketLoadInFlight++;
  try {
    const params = new URLSearchParams({ limit: '50' });
    const newOnly = !!($('marketNewOnly') && $('marketNewOnly').checked);
    // 搜索是找具体市场：不受「只看新盘口」限制，避免勾着新盘口时搜不到老盘口
    const effectiveNewOnly = newOnly && !q;
    if (q) params.set('q', q);
    if (refresh) params.set('refresh', 'true');
    if (effectiveNewOnly) params.set('view', 'new');
    const data = await api('/api/market-groups?' + params.toString());
    const groups = normalizeMarketGroups(data);
    if (version !== listVersion) return false;
    if (!q) updateMarketSnapshot(groups, refresh);
    marketMetaBase = marketMetaText(groups, q, effectiveNewOnly);
    setMarketMeta(marketMetaBase, !q);
    renderMarketGroups(groups, { preserveExpanded: opts.preserveExpanded || null });
    return true;
  } catch (e) {
    if (version === listVersion) toast('市场加载失败：' + errText(e), true);
    return false;
  } finally {
    marketLoadInFlight = Math.max(0, marketLoadInFlight - 1);
  }
}

function isTradeTabActive() {
  const p = $('tab-trade');
  return !!(p && p.classList && p.classList.contains('active'));
}

async function silentRefreshMarkets() {
  if (marketAutoRefreshBusy) return false;
  if ($('marketQuery').value.trim()) return false;
  marketAutoRefreshBusy = true;
  lastMarketAutoRefreshAt = Date.now();
  const version = ++listVersion;
  try {
    const newOnly = !!($('marketNewOnly') && $('marketNewOnly').checked);
    const data = await api('/api/market-groups?limit=50&refresh=true' + (newOnly ? '&view=new' : ''));
    if (version !== listVersion) return false;
    const groups = normalizeMarketGroups(data);
    const newCount = updateMarketSnapshot(groups, true);
    const list = $('marketList');
    const expanded = new Set();
    if (list && typeof list.querySelectorAll === 'function') {
      list.querySelectorAll('.market-group.expanded').forEach(el => {
        if (el && el.dataset && el.dataset.group) expanded.add(el.dataset.group);
      });
    }
    const detailOpen = $('marketDetail') && !$('marketDetail').classList.contains('hidden');
    const openId = state.market && detailOpen ? state.market.id : null;
    const openToken = openId ? $('ordToken').value : null;
    marketMetaBase = marketMetaText(groups, '', newOnly);
    marketAutoRefreshNote = `自动刷新 ${localClockText()}` +
      (newCount ? ` · 发现 ${newCount} 个新盘口` : ' · 本轮无新盘口');
    setMarketMeta(marketMetaBase);
    renderMarketGroups(groups, { preserveExpanded: expanded, newIds: newMarketIds });
    if (openId && marketById[openId]) {
      await openMarket(openId, openToken || undefined, undefined, null, { noScroll: true });
    }
    if (newCount > 0) toast(`自动刷新：发现 ${newCount} 个新盘口`);
    return true;
  } catch (e) {
    marketAutoRefreshNote = `自动刷新失败：${errText(e)}（保留原列表）`;
    if (marketMetaBase) setMarketMeta(marketMetaBase);
    return false;
  } finally {
    marketAutoRefreshBusy = false;
  }
}

async function marketAutoRefreshTick(force = false) {
  const box = $('marketAutoRefresh');
  if (box && box.checked === false) return false;
  if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return false;
  if (!isTradeTabActive()) return false;
  if ($('marketQuery').value.trim()) return false;
  if (marketLoadInFlight > 0 || marketAutoRefreshBusy) return false;
  if (!force && Date.now() - lastMarketAutoRefreshAt < MARKET_AUTO_REFRESH_MS) return false;
  return silentRefreshMarkets();
}

function startMarketAutoRefreshScheduler() {
  if (typeof setInterval !== 'function') return;
  setInterval(() => { marketAutoRefreshTick(); }, 60000);
  if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') marketAutoRefreshTick();
    });
  }
}

function placeDetailUnderRow(marketId) {
  const md = $('marketDetail');
  const holder = $('detailHolder');
  // 先把详情面板收回占位，再清理旧的详情槽位与选中态
  if (md.parentElement !== holder) holder.appendChild(md);
  document.querySelectorAll('#marketList .market-detail-slot').forEach(el => el.remove());
  document.querySelectorAll('#marketList .market-row.selected').forEach(r => r.classList.remove('selected'));
  md.classList.remove('hidden');
  let target = null;
  document.querySelectorAll('#marketList .market-row').forEach(r => {
    if (r.dataset.id === marketId) target = r;
  });
  if (target && !target.classList.contains('page-off') && !target.closest?.('.page-off')) {
    // 目标子选项位于折叠的主盘口里时，先展开该盘口再插入详情
    const grp = target.closest ? target.closest('.market-group') : null;
    if (grp && !grp.classList.contains('expanded')) {
      grp.classList.add('expanded');
      const main = grp.querySelector('.market-group-main');
      if (main) main.setAttribute('aria-expanded', 'true');
    }
    target.classList.add('selected');
    const slot = document.createElement('div');
    slot.className = 'market-detail-slot';
    slot.appendChild(md);
    target.after(slot);
  } else {
    // 当前列表里找不到该市场时，退回到列表下方显示
    holder.parentElement.appendChild(md);
  }
}

async function openMarket(marketId, preselectTokenId, buyOutcome, jump = null, opts = {}) {
  closeDetail();
  const version = detailVersion;
  try {
    const m = await api('/api/markets/' + encodeURIComponent(marketId));
    if (version !== detailVersion) return;
    state.market = m;
    state.tokens = m.tokens || [];
    const optLblD = m.option_label_zh || m.option_label;
    const evTitleD = m.event_title_zh || m.event_title;
    const optTxt = optLblD ? `（选项：${optLblD}${evTitleD ? ' · 事件：' + evTitleD : ''}）` : '';
    $('detailTitle').textContent = (m.question_zh || m.question || m.id) + optTxt;
    const origParts = [];
    if (optLblD) origParts.push(`所属事件：${evTitleD || '—'} · 选项：${optLblD}`);
    if (m.question_zh) origParts.push('原文标题：' + (m.question || ''));
    origParts.push(`最小价位 ${m.tick_size || '—'} · 最小股数 ${m.min_order_size || '—'}`);
    origParts.push(marketFeeLabel(m));
    $('detailOriginal').textContent = origParts.join(' ｜ ');
    $('detailRules').textContent = m.rules_text || '（该市场暂无规则文本）';
    applyTradingModeUI();
    const sel = $('ordToken');
    sel.innerHTML = state.tokens.map(t => `<option value="${esc(t.token_id)}">${esc(zhOutcome(t.outcome))}（${esc(t.token_id.slice(0, 10))}…）</option>`).join('');
    if (buyOutcome || jump) {
      const outcome = buyOutcome || jump.outcome;
      const matches = t => String(t.outcome).toUpperCase() === outcome;
      const targetToken = state.tokens.find(t => matches(t) && t.token_id === preselectTokenId)
        || state.tokens.find(matches);
      $('ordSide').value = jump?.side || 'BUY';
      if (jump) $('ordSize').value = targetToken && jump.size ? orderShares(jump.size) : '5';
      sel.value = targetToken?.token_id || '';
      if (!targetToken) toast(`该市场暂无 ${outcome} 盘口，未预选其他方向`, true);
    } else if (preselectTokenId && state.tokens.some(t => t.token_id === preselectTokenId)) {
      sel.value = preselectTokenId;
    }
    placeDetailUnderRow(m.id);
    if (!opts.noScroll) $('marketDetail').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    await loadSelectedBook();
  } catch (e) {
    if (version === detailVersion) toast('打开市场失败：' + errText(e), true);
  }
}

function jumpToTrade(marketId, tokenId, outcome, side = 'BUY', size = null) {
  activateTab('trade');
  return openMarket(marketId, tokenId, null, {
    outcome: String(outcome || '').toUpperCase(), side: side === 'SELL' ? 'SELL' : 'BUY', size,
  });
}

async function loadSelectedBook() {
  const version = ++bookVersion;
  const marketId = state.market?.id;
  const tokenId = $('ordToken').value;
  const price = $('ordPrice');
  const box = $('bookBox');
  price.value = '';
  clearPreview();
  if (!marketId || !tokenId) {
    box.textContent = '该市场暂无可用盘口';
    return;
  }
  box.textContent = '正在加载盘口…';
  try {
    const book = await api(`/api/markets/${encodeURIComponent(marketId)}/book?token_id=${encodeURIComponent(tokenId)}`);
    if (version !== bookVersion) return;
    renderBook(book);
    // 不再自动填入限价：价格留空时按市价（按盘口吃单）提交，填了价格才是限价单
  } catch (e) {
    if (version === bookVersion) box.textContent = '盘口不可用：' + errText(e);
  }
}

function renderBook(b) {
  kv('bookBox', [
    ['盘口来源', b.source === 'SNAPSHOT' ? '历史快照（仅供参考，不自动填价）' : b.source === 'LIVE' ? '交易所盘口' : '来源未标注'],
    ['报价时间（北京）', toBeijing(Number(b.ts_ms) > 0 ? Number(b.ts_ms) : null)],
    ['想卖：当前最高买价', cents(b.best_bid)],
    ['想买：当前最低卖价', cents(b.best_ask)],
    ['买卖价差', cents(b.spread)],
    ['买盘档数', (b.bids || []).length],
    ['卖盘档数', (b.asks || []).length],
  ]);
}

// ---------- 预览/下单 ----------
function orderBody() {
  const modeEl = $('ordPriceMode');
  const mode = modeEl && modeEl.value === 'MARKET' ? 'MARKET' : 'LIMIT';
  const marketOrder = mode === 'MARKET';
  return {
    market_id: state.market.id,
    token_id: $('ordToken').value,
    side: $('ordSide').value,
    price: marketOrder ? '' : $('ordPrice').value.trim(),
    size: $('ordSize').value.trim(),
    order_type: marketOrder ? 'FAK' : $('ordType').value,
    market_order: marketOrder,
  };
}

function syncOrdPriceMode() {
  const modeEl = $('ordPriceMode');
  const marketOrder = !!(modeEl && modeEl.value === 'MARKET');
  const priceEl = $('ordPrice');
  if (priceEl) {
    priceEl.disabled = marketOrder;
    priceEl.placeholder = marketOrder ? '市价单无需填限价' : '限价单请填价格';
    if (marketOrder) priceEl.value = '';
  }
  const typeEl = $('ordType');
  if (typeEl) typeEl.disabled = marketOrder;
  clearPreview();
}

function clearPreview() {
  ++previewVersion;
  state.preview = null;
  $('previewWrap').classList.add('hidden');
  $('previewBox').innerHTML = '';
}

function closeDetail() {
  ++detailVersion;
  ++bookVersion;
  state.market = null;
  state.tokens = [];
  const md = $('marketDetail');
  const holder = $('detailHolder');
  holder.appendChild(md);
  $('marketList').querySelectorAll('.market-detail-slot').forEach(el => el.remove());
  $('marketList').querySelectorAll('.market-row.selected').forEach(r => r.classList.remove('selected'));
  md.classList.add('hidden');
  $('bookBox').textContent = '';
  $('ordPrice').value = '';
  clearPreview();
}

async function previewOrder(sizingOnly = false) {
  if (!state.market) return toast('请先选择市场', true);
  const body = orderBody();
  if (!body.market_order && !body.price) {
    return toast('限价单需要填写每股限价；如果想不限价按市价吃单，请把「下单方式」切换为市价单。', true);
  }
  if (!(Number(body.size) > 0)) return toast('请填写股数', true);
  if (sizingOnly) {
    if (state.tradingMode !== 'LIVE') return toast('请先解锁真实交易以核对可用余额。', true);
    if (body.side !== 'BUY') return toast('参考股数仅用于买入。', true);
    if (!(Number(state.market.min_order_size) > 0)) return toast('市场最小下单股数未知，无法估算。', true);
    body.size = String(state.market.min_order_size);
    body.live_sizing = true;
  }
  clearPreview();
  const version = previewVersion;
  try {
    const p = await api('/api/orders/preview', { method: 'POST', body });
    if (version !== previewVersion) return;
    $('previewWrap').classList.remove('hidden');
    if (sizingOnly) {
      const options = p.size_reference?.options || [];
      kv('previewBox', [
        ['真实账户可用现金（本地对账）', usd(p.available_cash)],
        ['买入参考', options.length ? options.map(o => `${shares(o.qty)} 股 · 含费最多约 ${usdFine(o.limit_cost)}`).join('；')
          : `0 股（按参考比例买不到最小 ${shares(p.min_order_size)} 股；按当前余额最多可买 ${shares(p.max_buy_shares)} 股，最小下单约 ${usdFine(p.min_order_cost)}；可在配置页调高 preview_buy_reference_pct）`],
        ['最低订单预计成本', usdFine(p.min_order_cost)],
        ['说明', '按当前限价和最新盘口估算；合约归零可能亏掉全部成本。未填单、未提交。'],
      ]);
      return;
    }
    state.preview = p;
    const selling = body.side === 'SELL';
    const estimate = p.immediate_estimate;
    const reference = p.size_reference;
    kv('previewBox', [
      [body.market_order ? '市价单（按当前盘口吃单）预计立即成交' : '限价内预计立即成交', estimate ? `${shares(estimate.fillable_qty)} / ${shares(p.size)} 股` : '无可用的实时盘口，不作估算'],
      ...(body.market_order ? [['市价保护上限（按当前深度自动计算，不会按此价成交）', cents(p.price)]] : []),
      ['预计成交每股均价', estimate ? cents(estimate.average_price) : '—'],
      ['预计立即成交手续费', estimate ? usdFine(estimate.fee) : '—'],
      [selling ? '预计立即到账（扣费后）' : '预计立即支出（含费）', estimate ? usdFine(estimate.amount) : '—'],
      ['全单限价名义金额（未计费）', usd(p.notional)],
      ...(selling ? [['可卖股数（扣除挂单）', shares(p.sellable_qty)]] : [
        ['可用现金', usd(p.available_cash)],
        ['买到最少股数需（按限价含估计费）', usdFine(p.min_order_cost)],
      ]),
      [selling ? '卖出份额参考（占可卖股数）' : '买入份额参考（占可用现金）',
        !reference ? '盘口不可用，暂无参考' : reference.options.length
          ? reference.options.map(o => `${shares(o.qty)} 股（约 ${ratioPct(o.actual_pct)}${o.limit_cost == null ? '' : '，约 ' + usdFine(o.limit_cost)}）`).join('；')
          : '没有满足最小股数、限价深度及风控的参考份额，建议先跳过'],
      ['说明', '仅按当前可见盘口估算，不保证成交；参考份额不会自动填单。'],
      ['风控预检', p.risk_passed ? '通过' : '不通过：' + p.risk_violations.map(v => v.message).join('； ')],
      ['检查清单', (p.checklist_hints || []).map(h => (h.blocking ? '【拦截】' : '【提示】') + h.message).join('； ') || '无'],
    ]);
    if (p.blocked_by_checklist) toast('检查清单拦截：' + p.checklist_hints.map(h => h.message).join('； '), true);
  } catch (e) {
    if (version === previewVersion) toast('预览失败：' + errText(e), true);
  }
}

let orderSubmitting = false;
let uncertainOrder = null;

function markOrderUncertain(clientOrderId) {
  uncertainOrder = `订单结果未知（本地编号：${clientOrderId}）。请先查看订单并对账，不要重复提交。`;
  toast(uncertainOrder, true);
}

async function submitOrder() {
  if (orderSubmitting) return;
  if (!state.market) return toast('请先选择市场', true);
  const body = orderBody();
  if (!body.market_order && !body.price) {
    return toast('限价单需要填写每股限价；如果想不限价按市价吃单，请把「下单方式」切换为市价单。', true);
  }
  if (!(Number(body.size) > 0)) return toast('请填写股数', true);
  if (!body.market_order && body.order_type === 'GTD') {
    const expCheck = $('ordExp').value.trim();
    if (!expCheck) return toast('GTD 订单需要填写 UTC 过期时间', true);
  }
  body.confirm = true;
  const cid = 'ui-' + Date.now() + '-' + Math.random().toString(36).slice(2, 8);
  body.client_order_id = cid;
  if (body.order_type === 'GTD') {
    const exp = $('ordExp').value.trim();
    if (!exp) return toast('GTD 订单需要填写 UTC 过期时间', true);
    body.expiration_utc = exp;
  }
  const msg = `确认提交？\n市场：${state.market.question}\n方向：${zhSide(body.side)}\n` +
    (body.market_order ? `价格：市价（按当前盘口吃单，股数必须全部成交，否则不成交/剩余取消）\n` : `价格：${cents(body.price)}\n`) +
    `股数：${shares(body.size)}\n类型：${body.market_order ? '市价单（FAK）' : zh(T.orderType, body.order_type)}`;
  if (uncertainOrder && !confirm(`${uncertainOrder}\n只有确认已核对前一笔，才继续创建新订单。继续？`)) return;
  if (!confirm(msg)) return;
  uncertainOrder = null;
  const button = $('btnSubmit');
  orderSubmitting = true;
  button.disabled = true;
  try {
    const o = await api('/api/orders', { method: 'POST', body, mutate: true });
    if (!o?.id || !o.status || ['UNKNOWN', 'SUBMITTING'].includes(o.status)) {
      markOrderUncertain(cid);
    } else {
      toast(`订单结果：${zhStatus(o.status)}（${o.id.slice(0, 8)}…）`, o.status === 'REJECTED');
    }
    refreshAll();
  } catch (e) {
    if (!e.httpStatus || e.httpStatus >= 500 || [408, 409].includes(e.httpStatus)) markOrderUncertain(cid);
    else toast('下单失败：' + errText(e), true);
  } finally {
    orderSubmitting = false;
    button.disabled = false;
  }
}

// ---------- 订单/成交/持仓/账本 ----------
async function loadOrders() {
  try {
    const [ordersAll, tradesAll] = await Promise.all([api('/api/orders?limit=200'), api('/api/trades?limit=200')]);
    const orders = ordersAll.filter(o => !o.simulated);
    const trades = tradesAll.filter(t => !t.simulated && t.source !== 'SYSTEM');
    document.querySelector('#orderTable tbody').innerHTML = orders.map(o => `<tr>
      <td>${esc(toBeijing(o.created_at))}</td>
      <td>${esc(o.market_id.slice(0, 10))}… ${zhSide(o.side)} ${zhOutcome(o.outcome)}</td>
      <td>${o.market_order ? '市价（吃单）' : zh(T.orderType, o.order_type)}</td><td>${o.market_order ? '按盘口' : cents(o.price)}</td>
      <td>${shares(o.filled_size)} / ${shares(o.size)}</td><td>${zhStatus(o.status)}</td><td>${zh(T.source, o.source)}</td>
      <td>${['OPEN','PARTIALLY_FILLED','CANCEL_REQUESTED','UNKNOWN','SUBMITTING'].includes(o.status) && o.source !== 'WEB_EXTERNAL'
        ? `<button class="small danger" data-cancel="${esc(o.id)}">撤单</button>` : ''}</td></tr>`).join('') ||
      '<tr><td colspan="8" class="muted">暂无订单</td></tr>';
    document.querySelectorAll('[data-cancel]').forEach(b => b.addEventListener('click', async () => {
      try { await api('/api/orders/' + b.dataset.cancel, { method: 'DELETE', mutate: true }); toast('已撤单'); loadOrders(); }
      catch (e) { toast('撤单失败：' + errText(e), true); }
    }));
    document.querySelector('#tradeTable tbody').innerHTML = trades.map(t => `<tr>
      <td>${esc(toBeijing(t.traded_at))}</td><td>${zhSide(t.side)}</td><td>${cents(t.price)}</td><td>${shares(t.size)}</td>
      <td>${usdFine(t.fee)}</td><td>${zh(T.role, t.liquidity_role)}</td>
      <td>${zh(T.source, t.source)}</td></tr>`).join('') ||
      '<tr><td colspan="7" class="muted">暂无成交</td></tr>';
  } catch (e) { toast('订单加载失败：' + errText(e), true); }
}

// ---------- 赎回 ----------
async function loadRedemptions() {
  try {
    const rows = await api('/api/redemptions');
    document.querySelector('#redemptionTable tbody').innerHTML = rows.map(r => {
      let act = '';
      if (r.status === 'DETECTED') act = `<button class="small" data-rd="${esc(r.id)}" data-to="REDEEMABLE">标记可赎回</button>`;
      if (r.status === 'REDEEMABLE') act = `<button class="small" data-rd="${esc(r.id)}" data-to="SUBMITTED">提交赎回</button>`;
      if (r.status === 'SUBMITTED') act = `<button class="small" data-rd="${esc(r.id)}" data-to="CONFIRMED">确认到账</button> <button class="small danger" data-rd="${esc(r.id)}" data-to="FAILED">失败</button>`;
      if (r.status === 'FAILED') act = `<button class="small" data-rd="${esc(r.id)}" data-to="REDEEMABLE">重试</button>`;
      return `<tr><td>${esc(r.market_id.slice(0, 12))}… ${esc(r.token_id.slice(0, 10))}…</td><td>${shares(r.qty)}</td>
        <td>${zh(T.redeem, r.status)}</td><td>${r.amount_received === null || r.amount_received === undefined ? '—' : usd(r.amount_received)}</td><td>${esc(toBeijing(r.updated_at))}</td><td>${act}</td></tr>`;
    }).join('') || '<tr><td colspan="6" class="muted">暂无赎回记录</td></tr>';
    document.querySelectorAll('[data-rd]').forEach(btn => btn.addEventListener('click', async () => {
      const to = btn.dataset.to;
      const body = { status: to };
      if (to === 'SUBMITTED') body.tx_hash = prompt('请输入赎回交易哈希（可留空）', '') || null;
      if (to === 'CONFIRMED') {
        const amt = prompt('实际到账金额（USDC）', '');
        if (amt === null) return;
        body.amount_received = amt.trim() || null;
        const fee = prompt('赎回手续费（USDC，可留空为 0）', '0');
        body.fee = fee && fee.trim() ? fee.trim() : '0';
      }
      try { await api('/api/redemptions/' + btn.dataset.rd + '/status', { method: 'POST', body, mutate: true }); toast('赎回状态已更新'); loadRedemptions(); }
      catch (e) { toast('更新失败：' + errText(e), true); }
    }));
  } catch (e) { toast('赎回记录加载失败：' + errText(e), true); }
}

// ---------- AI 预测 / 记分板 ----------
let predMarketsVersion = 0;
let predGroupsByKey = {};
let predLastGroupKey = '';

function predGroupKeyOf(g, idx = 0) {
  return (g && (g.group_key || g.event_id || g.title)) || ('g' + idx);
}

function predGroupOptionLabel(g) {
  const ms = ((g && g.markets) || []).filter(m => m && m.id);
  const fallback = ms[0] && (ms[0].question_zh || ms[0].question) || '';
  const title = g.title || (g.hot_market && (g.hot_market.question_zh || g.hot_market.question)) || fallback || '未命名主盘口';
  const suffix = (g.is_group || ms.length > 1) ? `（${ms.length} 个选项）` : '';
  return `${title}${suffix}`;
}

function predSubOptionLabel(m) {
  const lbl = marketLabel(m);
  const q = m.question_zh || m.question || m.id || '';
  return lbl ? `${lbl} — ${q}` : q;
}

function populatePredSubMarkets(groupKey, wantSubId = null) {
  const selS = $('predSubMarket');
  if (!selS) return;
  const g = predGroupsByKey[groupKey];
  const ms = ((g && g.markets) || []).filter(m => m && m.id);
  const opts = [`<option value="">全部判断（${ms.length} 个子盘口）</option>`].concat(
    ms.map(m => `<option value="${esc(m.id)}">${esc(predSubOptionLabel(m))}</option>`));
  selS.innerHTML = opts.join('');
  selS.value = (wantSubId && ms.some(m => m.id === wantSubId)) ? wantSubId : '';
}

async function populatePredMarkets(target = null, opts = {}) {
  const version = ++predMarketsVersion;
  let groups = [];
  try { groups = normalizeMarketGroups(await api('/api/market-groups?limit=100')); }
  catch (e) { if (!target) return; }
  if (version !== predMarketsVersion) return;
  groups = groups.filter(g => g && Array.isArray(g.markets) && g.markets.length);
  for (const g of groups) {
    for (const m of g.markets) if (m && m.id && !marketById[m.id]) marketById[m.id] = m;
  }
  let targetKey = null;
  if (target && target.id) {
    let found = groups.find(g => g.markets.some(m => m && m.id === target.id)) || null;
    if (!found) {
      found = {
        is_group: false, event_id: target.event_id || null, group_key: 'market:' + target.id,
        title: target.question_zh || target.question || target.id, hot_market: target,
        markets: [target], market_count: 1, total_volume: null,
      };
      groups = [found, ...groups];
    }
    targetKey = predGroupKeyOf(found);
  }
  const selG = $('predMarket');
  const selS = $('predSubMarket');
  const prevKey = targetKey || selG.value || predLastGroupKey;
  const prevSub = target ? (opts.selectAll ? '' : target.id) : (selS ? selS.value : '');
  predGroupsByKey = {};
  const renderedKeys = [];
  selG.innerHTML = groups.map((g, idx) => {
    let key = predGroupKeyOf(g, idx);
    if (predGroupsByKey[key]) key = key + '#' + idx;
    predGroupsByKey[key] = g;
    renderedKeys.push(key);
    return `<option value="${esc(key)}">${esc(predGroupOptionLabel(g))}</option>`;
  }).join('') || '<option value="">（无主盘口，请先刷新市场）</option>';
  const key = renderedKeys.includes(prevKey) ? prevKey : (renderedKeys[0] || '');
  selG.value = key;
  predLastGroupKey = key;
  populatePredSubMarkets(key, prevSub);
}

function marketDisplayName(m) {
  if (!m) return '';
  const lbl = marketLabel(m);
  const q = m.question_zh || m.question || m.id || '';
  return lbl ? `${lbl} · ${q}` : q;
}

function setAiAnalysisStatus(text, { running = false, error = false } = {}) {
  const box = $('aiAnalysisStatus');
  box.classList.remove('hidden');
  if (running) box.classList.add('running'); else box.classList.remove('running');
  if (error) box.classList.add('error'); else box.classList.remove('error');
  $('aiAnalysisText').textContent = text;
  if (running) {
    $('btnStopAiAnalysis').classList.remove('hidden');
    $('btnCloseAiAnalysis').classList.add('hidden');
  } else {
    $('btnStopAiAnalysis').classList.add('hidden');
    $('btnCloseAiAnalysis').classList.remove('hidden');
  }
}

function hideAiAnalysisStatus() {
  const box = $('aiAnalysisStatus');
  box.classList.add('hidden');
  box.classList.remove('running');
  box.classList.remove('error');
  $('aiAnalysisText').textContent = '';
  $('btnStopAiAnalysis').classList.add('hidden');
  $('btnCloseAiAnalysis').classList.add('hidden');
}

async function openPredictTabFor(target, selectToken = null, predOpts = {}) {
  returnMarket = { id: target.id, token: selectToken || null, query: $('marketQuery').value };
  $('btnReturnMarket').classList.remove('hidden');
  activateTab('predict');
  loadCredibilityGuide(); loadRecommendations();
  await populatePredMarkets(target, predOpts);
  if (!$('tab-predict').classList.contains('active')) return false;
  loadPredBudget(); loadPredictions(); loadScoreboard();
  return true;
}

async function startMarketAiAnalysis(marketId) {
  if (!marketId) return null;
  if (aiAnalysisState.running) {
    toast('已有 AI 分析正在进行，请等待完成或先停止', true);
    return null;
  }
  const m = marketById[marketId] || { id: marketId, question: marketId };
  return runAiAnalysisBatch([marketId], marketDisplayName(m), m, { totalOptions: 1 });
}

async function startGroupAiAnalysis(group) {
  if (!group) return null;
  if (aiAnalysisState.running) {
    toast('已有 AI 分析正在进行，请等待完成或先停止', true);
    return null;
  }
  const listed = Array.isArray(group.markets) && group.markets.length ? group.markets : (group.hot_market ? [group.hot_market] : []);
  const markets = listed.filter(m => m && m.id);
  if (!markets.length) {
    toast('该主盘口暂无可分析的市场', true);
    return null;
  }
  for (const m of markets) if (!marketById[m.id]) marketById[m.id] = m;
  const hot = markets.find(m => group.hot_market && m.id === group.hot_market.id) || group.hot_market || markets[0];
  const ordered = [hot, ...markets.filter(m => m.id !== hot.id)];
  const picked = ordered.slice(0, AI_ANALYSIS_MAX_OPTIONS);
  const label = group.title || marketDisplayName(hot) || hot.id;
  return runAiAnalysisBatch(picked.map(m => m.id), label, hot, {
    totalOptions: markets.length,
    truncated: markets.length > picked.length,
  });
}

async function runAiAnalysisBatch(marketIds, label, targetMarket, opts = {}) {
  if (!marketIds.length || (!opts.inTab && !targetMarket)) return null;
  aiAnalysisState = { running: true, cancel: false };
  const mode = $('predMode') ? $('predMode').value : 'routed';
  const predBody = (mid) => {
    const body = { market_id: mid, manual: true };
    if (mode === 'primary') body.roles = ['primary'];
    if (mode === 'primary+secondary') body.roles = ['primary', 'secondary'];
    return body;
  };
  let ok = 0, failed = 0, stopReason = '';
  const failures = [];
  const truncatedNote = opts.truncated ? `（共 ${opts.totalOptions} 个选项，按上限只分析前 ${marketIds.length} 个）` : '';
  setAiAnalysisStatus(`准备分析「${label}」：共 ${marketIds.length} 个${truncatedNote}…`, { running: true });
  window.scrollTo({ top: 0, behavior: 'smooth' });
  if (!opts.inTab) {
    try {
      await openPredictTabFor(targetMarket, null, { selectAll: marketIds.length > 1 });
    } catch (e) { /* 页面跳转失败不阻断分析 */ }
  }
  try {
    for (let i = 0; i < marketIds.length; i++) {
      if (aiAnalysisState.cancel) { stopReason = '已手动停止'; break; }
      const mid = marketIds[i];
      const name = marketDisplayName(marketById[mid]) || mid;
      setAiAnalysisStatus(`AI 分析「${label}」：${i + 1}/${marketIds.length} · 正在分析 ${name}…` +
        (failed ? `（已失败 ${failed}）` : '') + (truncatedNote ? ` ${truncatedNote}` : ''), { running: true });
      try {
        await api('/api/predictions', { method: 'POST', body: predBody(mid), mutate: true });
        ok++;
      } catch (e) {
        failed++;
        failures.push(`${name}：${errText(e)}`);
        if (AI_ANALYSIS_STOP_CODES.includes(e.code)) {
          stopReason = e.code === 'UNAUTHORIZED' ? '缺少访问口令' : '预算或模型配置拦截';
          break;
        }
      }
    }
  } finally {
    aiAnalysisState.running = false;
    aiAnalysisState.cancel = false;
    setAiAnalysisStatus(`「${label}」分析请求已结束，正在刷新预测列表…`, { running: true });
    try {
      await Promise.all([loadPredictions(), loadRecommendations(), loadScoreboard(), loadPredBudget()]);
    } catch (e) { /* ignore */ }
  }
  const summary = `「${label}」AI 分析完成：成功 ${ok}/${marketIds.length}` +
    (failed ? `，失败 ${failed}` : '') + (stopReason ? `（${stopReason}）` : '') +
    (opts.truncated ? `；共 ${opts.totalOptions} 个选项，只分析前 ${marketIds.length} 个` : '');
  setAiAnalysisStatus(summary + (failures.length ? `；${failures.slice(0, 3).join('；')}${failures.length > 3 ? '…' : ''}` : ''),
    { running: false, error: failed > 0 && ok === 0 });
  toast(summary, failed > 0 && ok === 0);
  return { ok, failed, stopped: !!stopReason };
}

async function loadPredBudget() {
  try {
    const u = await api('/api/costs/usage?limit=1');
    const b = u.budget || {};
    kv('predBudgetBox', [
      ['月份', b.month],
      ['已用 / 月预算（CNY）', fmtNum(b.spent_cny || 0, 2) + ' / ' + fmtNum(b.monthly_budget_cny, 2)],
      ['预算状态', b.status === 'EXCEEDED' ? '已超预算（默认拦截）' : b.status === 'WARN' ? '接近上限（告警）' : '正常'],
      ['手动超预算', '见配置 budget_allow_manual_over'],
    ]);
  } catch (e) { /* ignore */ }
}

function optionMeaning(m, outcome) {
  const optLbl = m.option_label_zh || m.option_label;
  const label = optLbl ? `「${optLbl}」` : `市场问题「${m.question_zh || m.question || m.id}」`;
  const oc = String(outcome || '').toUpperCase();
  return oc === 'YES' ? `${label}发生 / 结算为 YES` : `${label}不发生 / 结算为 NO`;
}

function tradeButtonsHtml(m, marketId) {
  const tokens = m.tokens || [];
  const yes = tokens.find(t => String(t.outcome).toUpperCase() === 'YES');
  const no = tokens.find(t => String(t.outcome).toUpperCase() === 'NO');
  let html = '';
  if (yes) html += `<button class="small" data-jump-market="${esc(marketId)}" data-jump-token="${esc(yes.token_id)}" data-jump-outcome="YES">买入 YES</button> `;
  if (no) html += `<button class="small" data-jump-market="${esc(marketId)}" data-jump-token="${esc(no.token_id)}" data-jump-outcome="NO">买入 NO</button>`;
  return html || '—';
}

function bindJumpButtons() {
  document.querySelectorAll('[data-jump-token]:not([data-jump-bound])').forEach(btn => {
    btn.dataset.jumpBound = '1';
    btn.addEventListener('click', () => jumpToTrade(btn.dataset.jumpMarket, btn.dataset.jumpToken, btn.dataset.jumpOutcome));
  });
}

let credGuideData = null;

function renderCredibilityGuide() {
  const data = credGuideData;
  if (!data) return;
  const tiers = data.tiers || [];
  document.querySelector('#credGuideTable tbody').innerHTML = tiers.map(t => {
    const lo = Number(t.min_score), hi = Number(t.max_score);
    const range = `${lo} – ${hi}` + (hi >= 100 ? '（含 ' + hi + '）' : '（不含 ' + hi + '）');
    const sp = Number(t.single_order_pct || 0), ep = Number(t.equity_pct || 0);
    const mt = Number(t.max_trades || 0);
    const tradesTxt = mt > 0 ? `最多 ${fmtNum(mt, 0)} 笔` : '0 笔（不下单）';
    return `<tr>
      <td><b>${range}</b></td><td>${esc(t.level || '')}</td>
      <td>${esc(t.action || '')}</td>
      <td>${fmtNum(sp * 100, 0)}%</td><td>${fmtNum(ep * 100, 1)}%</td>
      <td><b>${tradesTxt}</b></td><td class="muted">${esc(t.note || '')}</td></tr>`;
  }).join('') || '<tr><td colspan="7" class="muted">未配置对照表</td></tr>';
  $('credGuideNote').textContent = (data.disclaimer || '') + ' ' + (data.max_single_order_note || '');
}

async function loadCredibilityGuide() {
  try {
    credGuideData = await api('/api/predictions/credibility-guide');
    renderCredibilityGuide();
  } catch (e) { toast('对照表加载失败：' + errText(e), true); }
}

async function loadRecommendations() {
  try {
    const rows = await api('/api/predictions/recommendations?limit=5');
    document.querySelector('#recommendationTable tbody').innerHTML = rows.map((r, i) => {
      const rec = r.recommendation || {};
      const b = rec.breakdown || {};
      const m = r.market || {};
      const outcome = String(rec.outcome || '').toUpperCase();
      const consensusLabel = rec.consensus_type === 'INDEPENDENT_MODELS' ? '独立模型共识'
        : rec.consensus_type === 'SAME_MODEL_REPEAT' ? '同模型重复一致'
        : rec.consensus_type === 'SINGLE' ? '单模型（中性）' : '一致性';
      const optLbl = m.option_label_zh || m.option_label;
      const evTitle = m.event_title_zh || m.event_title;
      const ctxLine = optLbl
        ? `<br><span class="muted">选项：${esc(optLbl)}${evTitle ? '（事件：' + esc(evTitle) + '）' : ''}</span>`
        : '';
      return `<tr>
        <td>${i + 1}</td>
        <td>${esc(m.question_zh || m.question || r.market_id)}${ctxLine}</td>
        <td><b>${zhOutcome(outcome)}</b><br><span class="muted">指：${esc(optionMeaning(m, outcome))}</span></td>
        <td><b>${ratioPct(rec.probability)}</b></td>
        <td><b>${rec.credibility_score ? Number(rec.credibility_score).toFixed(0) : '—'}</b> / 100（${esc(rec.grade_zh || '—')}）</td>
        <td class="muted">概率强度 ${fmtNum(b.probability_strength, 2)} · 模型置信 ${fmtNum(b.model_confidence, 2)} · 市场一致 ${fmtNum(b.market_agreement, 2)} · ${consensusLabel} ${fmtNum(b.model_consensus, 2)}</td>
        <td>${esc(r.model_name)}（${esc(r.role || '')}）</td>
        <td>${tradeButtonsHtml(m, r.market_id)}</td></tr>`;
    }).join('') || '<tr><td colspan="8" class="muted">暂无建议：先在上方选择市场并点击“生成预测”</td></tr>';
    bindJumpButtons();
  } catch (e) { toast('选择建议加载失败：' + errText(e), true); }
}

async function loadPredictions() {
  try {
    const rows = await api('/api/predictions?limit=300');
    document.querySelector('#predictionTable tbody').innerHTML = rows.map(p => {
      const sc = p.score;
      const rec = p.recommendation || {};
      const scoreTxt = sc ? `Brier ${fmtNum(sc.brier, 4)} / LL ${fmtNum(sc.log_loss, 4)}` : '';
      const src = (p.sources || []).map(s => s.url ? `<a href="${esc(s.url)}" target="_blank" rel="noopener noreferrer">${esc(s.title)}</a>` : esc(s.title)).join('；');
      const searchStatus = (p.payload || {}).search_status;
      let srcHtml = src || '无来源';
      if (searchStatus === 'unverified' || searchStatus === 'empty') srcHtml = '已搜索，但未核实';
      else if (searchStatus === 'disabled') srcHtml = '未启用联网搜索';
      else if (String(searchStatus || '').startsWith('failed:')) srcHtml = '联网搜索失败，本次预测未使用外部检索信息';
      else if (searchStatus === 'verified') srcHtml = src;
      const pm = p.market || {};
      const mkt = (pm.question_zh || pm.question) ? (pm.question_zh || pm.question) : (p.market_id.slice(0, 12) + '…');
      const pmOptLbl = pm.option_label_zh || pm.option_label;
      const pmEvTitle = pm.event_title_zh || pm.event_title;
      const optLine = pmOptLbl ? `<br><span class="muted">选项：${esc(pmOptLbl)}${pmEvTitle ? '（事件：' + esc(pmEvTitle) + '）' : ''}</span>` : '';
      const recOutcome = String(rec.outcome || '').toUpperCase();
      const recTxt = rec.outcome ? `${zhOutcome(recOutcome)} ${ratioPct(rec.probability)}<br><span class="muted">指：${esc(optionMeaning(pm, recOutcome))}</span>` : '—';
      const credTxt = rec.credibility_score ? `${Number(rec.credibility_score).toFixed(0)} / 100（${esc(rec.grade_zh || '')}）` : '—';
      const jumpHtml = tradeButtonsHtml(pm, p.market_id);
      return `<tr>
        <td>${esc(toBeijing(p.created_at))}</td>
        <td title="${esc(pm.question || p.market_id)}">${esc(mkt)}${optLine}</td>
        <td>${esc(p.provider)}/${esc(p.model_name)}（${esc(p.role || '')}）</td>
        <td><b>${ratioPct(p.probability_yes)}</b></td>
        <td>${recTxt}<div style="margin-top:4px">${jumpHtml}</div></td>
        <td>${credTxt}</td>
        <td>${esc(p.confidence)}</td>
        <td>${cents(p.market_price_at_prediction)}</td>
        <td title="${esc(p.rationale || '')}">${esc((p.rationale || '').slice(0, 80))}${(p.rationale || '').length > 80 ? '…' : ''}<br><span class="muted">${srcHtml || '无来源'}</span></td>
        <td>${zh(T.predStatus, p.status)}<br><span class="muted">${scoreTxt}</span></td>
        <td><button class="small danger" data-pred-del="${esc(p.id)}">删除</button></td></tr>`;
    }).join('') || '<tr><td colspan="11" class="muted">暂无预测记录</td></tr>';
    bindJumpButtons();
    document.querySelectorAll('[data-pred-del]').forEach(btn => btn.addEventListener('click', async () => {
      if (!confirm('确认删除这条预测记录（含评分）？删除后记分板与选择建议会重新计算。')) return;
      try {
        await api('/api/predictions/' + encodeURIComponent(btn.dataset.predDel), { method: 'DELETE', mutate: true });
        toast('预测记录已删除');
        scanViewVersion++;
        renderScanResult(null);
        await loadPredictions(); await loadRecommendations(); await loadScoreboard();
      } catch (e) { toast('删除失败：' + errText(e), true); }
    }));
  } catch (e) { toast('预测列表加载失败：' + errText(e), true); }
}

async function loadScoreboard() {
  try {
    const b = await api('/api/scoreboard');
    const rows = b.groups || [];
    document.querySelector('#scoreboardTable tbody').innerHTML = rows.map(g => `<tr>
      <td>${esc(g.provider)}/${esc(g.model_name)}</td>
      <td>${g.n}${g.sample_status === 'INSUFFICIENT_SAMPLE' ? '（样本不足）' : ''}</td>
      <td>${fmtNum(g.brier, 4)}</td><td>${fmtNum(g.log_loss, 4)}</td>
      <td>${fmtNum(g.avg_net_edge, 4)}</td><td>${g.simulated_roi === null ? '—' : pct(Number(g.simulated_roi) * 100)}</td>
      <td>${g.max_drawdown_pct === null ? '—' : pct(Number(g.max_drawdown_pct) * 100)}</td>
      <td>${g.calibration_correction && g.calibration_correction.enabled ? '已启用（' + g.calibration_correction.reason + '）' : '未启用（' + ((g.calibration_correction || {}).reason || '—') + '）'}</td></tr>`).join('') ||
      '<tr><td colspan="8" class="muted">暂无已评分预测</td></tr>';
    $('scoreboardNote').textContent = '生成时间：' + toBeijing(b.generated_at) + '；分组口径：provider + model_name；样本不足的模型不构成结论。';
  } catch (e) { toast('记分板加载失败：' + errText(e), true); }
}

async function runSinglePrediction(marketId) {
  if (!marketId) return toast('请先选择市场', true);
  const mode = $('predMode').value;
  const body = { market_id: marketId, manual: true };
  if (mode === 'primary') body.roles = ['primary'];
  if (mode === 'primary+secondary') body.roles = ['primary', 'secondary'];
  try {
    toast('正在调用模型生成预测（可能需要十几秒）…');
    const res = await api('/api/predictions', { method: 'POST', body, mutate: true });
    const okN = (res.predictions || []).length;
    const errs = (res.errors || []).map(e => `${e.role}: ${e.error}`).join('；');
    const firstRec = (res.predictions || []).map(p => p.recommendation).find(Boolean);
    const recMsg = firstRec ? `推荐 ${zhOutcome(String(firstRec.outcome).toUpperCase())}（概率 ${ratioPct(firstRec.probability)}，可信度 ${Number(firstRec.credibility_score).toFixed(0)}/100 ${firstRec.grade_zh}）` : '';
    toast(`完成：成功 ${okN} 条` + (recMsg ? `；${recMsg}` : '') + (errs ? `；失败：${errs}` : '') + (res.secondary && res.secondary.triggered ? '；已触发 secondary（' + res.secondary.reasons.join(',') + '）' : ''), errs && !okN);
    await loadPredictions();
    await loadRecommendations();
    await loadScoreboard();
    await loadPredBudget();
  } catch (e) { toast('预测失败：' + errText(e), true); }
}

async function runPrediction() {
  const group = predGroupsByKey[$('predMarket').value];
  if (!group) return toast('请先选择主盘口', true);
  const subId = $('predSubMarket') ? $('predSubMarket').value : '';
  const ms = (group.markets || []).filter(m => m && m.id);
  if (!ms.length) return toast('该主盘口暂无可预测的子盘口', true);
  if (subId || ms.length === 1) return runSinglePrediction(subId || ms[0].id);
  if (aiAnalysisState.running) {
    toast('已有 AI 分析正在进行，请等待完成或先停止', true);
    return null;
  }
  const hot = ms.find(m => group.hot_market && m.id === group.hot_market.id) || ms[0];
  const ordered = [hot, ...ms.filter(m => m.id !== hot.id)];
  const picked = ordered.slice(0, AI_ANALYSIS_MAX_OPTIONS);
  const label = group.title || marketDisplayName(hot) || hot.id;
  return runAiAnalysisBatch(picked.map(m => m.id), label, null, {
    totalOptions: ms.length, truncated: ms.length > picked.length, inTab: true,
  });
}

// ---------- 聪明钱研究（Phase 3） ----------
let currentSmartWallet = null;
const SM_REF_STATUS = { OK: '数据完整', INSUFFICIENT_SAMPLE: '样本少，仅参考', DATA_INCOMPLETE: '数据不完整，仅参考' };

function smRefBuyRows(buys, hadAll) {
  if (!buys || !buys.length) {
    if (hadAll) return '<div class="muted">最近没有「擅长板块」里的买入（取消勾选「只看擅长板块的买入」可查看全部）。</div>';
    return '<div class="muted">尚未抓取到最近买入（点上方「刷新这些钱包」按钮）。</div>';
  }
  return `<div class="table-wrap"><table class="ref-table"><thead><tr>
      <th>买入时间（北京）</th><th>他买了什么</th><th>方向</th><th>他买的价格</th><th>花了多少钱</th><th>板块</th></tr></thead><tbody>` +
    buys.map(b => {
      const oc = String(b.outcome || '').toUpperCase();
      const q = b.question_zh || b.question || b.market_id || '—';
      const opt = b.option_label ? ` <span class="opt-chip">${esc(b.option_label)}</span>` : '';
      const cat = b.category ? esc(zhCat(b.category)) : '—';
      const match = b.sector_match
        ? `<span class="ref-match">★擅长：${esc(b.sector_match)}</span>`
        : `<span class="muted">${cat}（非强项）</span>`;
      return `<tr>
        <td>${esc(toBeijing(b.traded_at))}</td>
        <td>${esc(q)}${opt}</td>
        <td><b>${oc === 'NO' ? '看好 NO' : oc === 'YES' ? '看好 YES' : esc(oc || '买入')}</b></td>
        <td>${cents(b.price)}</td>
        <td>${usd(b.notional)}</td>
        <td>${match}</td></tr>`;
    }).join('') + '</tbody></table></div>';
}

function smRefPositionsHtml(positions) {
  if (!positions || !positions.length) return '<div class="muted">暂无公开持仓快照</div>';
  const rows = positions.map(p => {
    const oc = String(p.outcome || '').toUpperCase();
    const q = p.question_zh || p.question || p.market_id || '—';
    const opt = p.option_label ? ` <span class="opt-chip">${esc(p.option_label)}</span>` : '';
    const match = p.sector_match ? `<span class="ref-match">★擅长：${esc(p.sector_match)}</span>`
      : `<span class="muted">${p.category ? esc(zhCat(p.category)) : '—'}</span>`;
    return `<tr><td>${esc(q)}${opt}</td><td><b>${oc || '—'}</b></td><td>${shares(p.qty)}</td>
      <td>${cents(p.avg_cost)}</td><td>${usd(p.cost_basis_usd)}</td><td>${match}</td></tr>`;
  }).join('');
  return `<details class="secondary-detail"><summary>当前公开持仓（${positions.length}）</summary>
    <div class="table-wrap"><table class="ref-table"><thead><tr><th>市场 / 选项</th><th>方向</th><th>股数</th><th>均价</th><th>估算成本</th><th>板块</th></tr></thead>
    <tbody>${rows}</tbody></table></div></details>`;
}

function smRefCardHtml(w, buys, strongOnly) {
  const sectors = (w.sectors || []).map(s =>
    `<span class="ref-sector">${esc(s.label)} ${Math.round(Number(s.share || 0) * 100)}%</span>`).join('');
  const addr = String(w.address || '');
  const url = w.profile_url ? ` <a href="${esc(w.profile_url)}" target="_blank" rel="noopener">Polymarket 主页</a>` : '';
  const status = w.sample_status ? (SM_REF_STATUS[w.sample_status] || esc(w.sample_status)) : '尚未抓取';
  const synced = w.last_synced_at ? esc(toBeijing(w.last_synced_at)) : '—';
  const allN = (w.recent_buys || []).length;
  const sub = strongOnly
    ? `最近买入：擅长板块 ${buys.length} 笔（共 ${allN} 笔；取消勾选「只看擅长板块的买入」可看全部）`
    : `最近买入：最近 ${buys.length} 笔（含非强项）`;
  return `<div class="ref-card">
    <div class="ref-head">
      <span class="ref-name">${esc(w.name)}</span>
      <span class="muted">${esc(addr.slice(0, 8))}…${esc(addr.slice(-6))}</span>${url}
      <span class="tag">${status}</span>
      <span class="muted">最近抓取：${synced}</span>
    </div>
    <div class="ref-sectors">擅长板块：${sectors}</div>
    <div class="ref-summary">${esc(w.summary || '')}${w.caution ? ` <span class="ref-caution">注意：${esc(w.caution)}</span>` : ''}</div>
    ${w.history_note ? `<div class="muted">${esc(w.history_note)}</div>` : ''}
    <div class="ref-sub">${sub}</div>
    ${smRefBuyRows(buys, strongOnly && allN > 0)}
    ${smRefPositionsHtml(w.open_positions)}
  </div>`;
}

let smartRefAddrs = [];
let smartRefData = null;
let smartRefOnlyStrong = true;

function renderSmartReference() {
  const d = smartRefData;
  if (!d) return;
  $('smRefMeta').textContent = `名单快照 ${d.snapshot_date} · ${d.source}`;
  const wallets = d.wallets || [];
  $('smRefList').innerHTML = wallets.map(w => {
    const all = w.recent_buys || [];
    const buys = smartRefOnlyStrong ? all.filter(b => b.sector_match) : all;
    return smRefCardHtml(w, buys, smartRefOnlyStrong);
  }).join('') || '<div class="muted">暂无参考钱包</div>';
  $('smBlacklist').innerHTML = (d.not_follow || []).map(x =>
    `<div class="item"><b>${esc(x.name)}</b>：${esc(x.reason)}</div>`).join('') || '<span class="muted">—</span>';
}

async function loadSmartReference() {
  try {
    const d = await api('/api/smart-money/reference');
    smartRefData = d;
    smartRefAddrs = (d.wallets || []).map(w => w.address);
    renderSmartReference();
  } catch (e) { toast('参考钱包加载失败：' + errText(e), true); }
}
let smartDetailVersion = 0;
let smartBacktestVersion = 0;
const SM_STATUS = { OK: '正常', INSUFFICIENT_SAMPLE: '样本不足', DATA_INCOMPLETE: '数据不完整' };

async function populateSmMarkets() {
  try {
    const rows = await api('/api/markets?limit=100');
    $('smMarket').innerHTML = rows.map(m => `<option value="${esc(m.id)}">${esc(m.question_zh || m.question || m.id)}</option>`).join('') || '<option value="">（无市场）</option>';
  } catch (e) { /* ignore */ }
}

async function loadSmartWallets() {
  try {
    const rows = await api('/api/smart-money/wallets');
    document.querySelector('#smTable tbody').innerHTML = rows.map(w => {
      const m = w.metrics || {};
      return `<tr class="clickable" data-sm="${esc(w.address)}">
        <td>${esc(w.address.slice(0, 8))}…${esc(w.address.slice(-6))}</td>
        <td>${w.source === 'MARKET_TRADES' ? '市场成交' : (w.source === 'MANUAL' ? '手动' : esc(w.source))}</td>
        <td>${w.is_candidate ? '<b style="color:var(--ok)">是</b>' : '否'}</td>
        <td>${SM_STATUS[w.sample_status] || esc(w.sample_status)}</td>
        <td>${fmt(m.closed_trade_count)}</td>
        <td>${m.ev_usd_per_trade === undefined || m.ev_usd_per_trade === null ? '—' : usd(m.ev_usd_per_trade)}</td>
        <td>${m.ev_roi_per_trade === undefined || m.ev_roi_per_trade === null ? '—' : pct(Number(m.ev_roi_per_trade) * 100)}</td>
        <td>${m.win_rate === undefined || m.win_rate === null ? '—' : ratioPct(m.win_rate)}</td>
        <td>${fmtNum(m.profit_factor, 2)}</td>
        <td>${m.max_drawdown_pct === undefined || m.max_drawdown_pct === null ? '—' : ratioPct(m.max_drawdown_pct)}</td>
        <td>${m.single_trade_concentration === undefined || m.single_trade_concentration === null ? '—' : ratioPct(m.single_trade_concentration)}</td>
        <td>${(w.freshness || {}).status || '—'}</td>
        <td><button class="small danger" data-sm-del="${esc(w.address)}">删除</button></td></tr>`;
    }).join('') || '<tr><td colspan="13" class="muted">暂无钱包画像，先在市场下拉框选择市场并点击“从该市场发现并刷新钱包”。</td></tr>';
    document.querySelectorAll('[data-sm]').forEach(tr => tr.addEventListener('click', () => openSmartWallet(tr.dataset.sm)));
    document.querySelectorAll('[data-sm-del]').forEach(btn => btn.addEventListener('click', async (e) => {
      e.stopPropagation();
      const addr = btn.dataset.smDel;
      if (!confirm(`确认删除钱包 ${addr.slice(0, 8)}…${addr.slice(-6)} 的画像、成交、持仓与信号？`)) return;
      try {
        await api('/api/smart-money/' + encodeURIComponent(addr), { method: 'DELETE', mutate: true });
        toast('钱包研究数据已删除');
        resetSmartDetail();
        await Promise.all([loadSmartWallets(), loadSmartReference()]);
      } catch (err) { toast('删除失败：' + errText(err), true); }
    }));
  } catch (e) { toast('钱包列表加载失败：' + errText(e), true); }
}

function resetSmartDetail() {
  smartDetailVersion++;
  smartBacktestVersion++;
  currentSmartWallet = null;
  $('smBacktestOut').textContent = '';
  $('smDetail').classList.add('hidden');
}

async function openSmartWallet(address) {
  resetSmartDetail();
  const version = smartDetailVersion;
  try {
    const d = await api('/api/smart-money/' + encodeURIComponent(address));
    if (version !== smartDetailVersion) return;
    currentSmartWallet = address;
    const m = d.metrics || {};
    $('smDetail').classList.remove('hidden');
    $('smDetailTitle').textContent = `钱包 ${address}`;
    kv('smDetailBox', [
      ['样本状态', SM_STATUS[d.sample_status] || d.sample_status],
      ['候选钱包', m.is_candidate ? '是' : '否'],
      ['已平仓笔数', m.closed_trade_count], ['未平仓持仓数', m.open_position_count],
      ['每笔 EV（USD）', m.ev_usd_per_trade === null || m.ev_usd_per_trade === undefined ? '—' : usd(m.ev_usd_per_trade)],
      ['每笔 EV ROI', m.ev_roi_per_trade === null || m.ev_roi_per_trade === undefined ? '—' : ratioPct(m.ev_roi_per_trade)],
      ['总 ROI', m.roi_total === null || m.roi_total === undefined ? '—' : ratioPct(m.roi_total)],
      ['胜率', m.win_rate === null || m.win_rate === undefined ? '—' : ratioPct(m.win_rate)],
      ['盈亏比', fmtNum(m.profit_factor, 2)],
      ['最大回撤（绝对/比例）', `${usd(m.max_drawdown_abs)} / ${m.max_drawdown_pct === null || m.max_drawdown_pct === undefined ? '未定义' : ratioPct(m.max_drawdown_pct)}`],
      ['单笔集中度', m.single_trade_concentration === null || m.single_trade_concentration === undefined ? '—' : ratioPct(m.single_trade_concentration)],
      ['观察天数', m.observation_days],
      ['数据窗口', `${fmt(m.data_window_start)} ~ ${fmt(m.data_window_end)}`],
      ['数据完整性', JSON.stringify((m.data_completeness || {}).issues || [])],
      ['筛选结果', JSON.stringify(m.filter_results || {})],
      ['参数哈希', d.params_hash],
      ['观察名单状态', (d.freshness || {}).status],
    ]);
    document.querySelector('#smPosTable tbody').innerHTML = (d.positions || []).map(p => `<tr>
      <td>${esc(String(p.token_id).slice(0, 12))}…</td><td>${esc(String(p.market_id || '').slice(0, 12))}…</td>
      <td>${shares(p.qty)}</td><td>${cents(p.avg_cost)}</td><td>${esc(p.status)}</td></tr>`).join('') ||
      '<tr><td colspan="5" class="muted">暂无公开持仓</td></tr>';
    $('smSignals').innerHTML = (d.signals || []).map(s => `<div class="item">
      <span class="tag">${esc(s.signal_type)}</span><b>${esc(s.side)}</b>
      <span class="muted">${esc(toBeijing(s.detected_at))} · 市场 ${esc(String(s.market_id || '').slice(0, 10))}… · 事件 ${esc(s.event_id || '—')}</span>
      </div>`).join('') || '<span class="muted">暂无信号事件</span>';
    $('smBacktestOut').textContent = '';
    $('smDetail').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  } catch (e) {
    if (version === smartDetailVersion) toast('钱包详情加载失败：' + errText(e), true);
  }
}

async function smRefresh(body) {
  try {
    toast('正在刷新钱包画像（需要调用 Polymarket 公开数据，可能较慢）…');
    const res = await api('/api/smart-money/refresh', { method: 'POST', body, mutate: true });
    const n = (res.refreshed || []).length;
    toast(`已刷新 ${n} 个钱包` + ((res.errors || []).length ? `；失败 ${res.errors.length} 个：${res.errors[0].error}` : ''));
    await loadSmartWallets();
  } catch (e) { toast('刷新失败：' + errText(e), true); }
}

// ---------- AI 自动交易（Phase 6 首版：PAPER） ----------
const AI_STATUS_ZH = {
  ACTIVE: '已授权 · 手动找机会', PAUSED: '已暂停新开仓', STOPPED_LOSS: '已实现亏损触线，已停止开新仓',
  EXPIRED: '授权已到期（仅按规则退出）', REVOKED: '已撤销',
};
const AI_DECISION_ZH = {
  AI_AUTHORIZED: '已授权', PAUSED: '暂停', RESUMED: '恢复', ACCOUNT_EXPIRED: '授权到期',
  NO_OPPORTUNITY: '未发现机会', GATE_REJECTED: '风控拒绝', ENTRY_FILLED: '买入成交',
  TAKE_PROFIT_EXIT: '止盈卖出', STOP_LOSS_EXIT: '止损卖出', TIME_EXIT: '到期卖出',
  EXIT_WAITING: '等待退出', STOPPED_LOSS: '亏损达上限', LLM_ERROR: '模型错误',
  LLM_BUDGET_BLOCKED: '模型预算拦截', LLM_INVALID: '模型输出无效', SKIPPED_NO_BOOK: '无盘口跳过',
};
const AI_GATE_ZH = {
  ACCOUNT_NOT_ACTIVE: '账户状态不允许开新仓', AUTHORIZATION_EXPIRED: '授权已过期',
  INVALID_ACTION_OR_TOKEN: '方向无效', MISSING_PRICE_RULES: '缺少价格规则',
  PRICE_OUT_OF_RANGE: '价格超出范围', INVALID_EXIT_RULES: '止盈/止损关系不对（需 止损 < 限价 < 目标）',
  INVALID_DEADLINE_HOURS: '最晚退出小时数无效', EXCLUDED_CATEGORY: '类别被排除', ALREADY_HOLDING: '已持有该方向',
  NO_BOOK: '无盘口', BOOK_SNAPSHOT: '盘口为历史快照', BOOK_STALE: '盘口过期',
  EXTREME_PRICE: '价格过于极端', MAX_LOSS_REACHED: '已触达最大亏损', INSUFFICIENT_CASH: '可用现金不足',
  BELOW_MIN_ORDER_SIZE: '低于最小股数', NO_LIQUIDITY_AT_LIMIT: '限价内卖盘深度不足',
  ORDER_LIMIT_EXCEEDED: '超过单笔上限', MARKET_LIMIT_EXCEEDED: '超过单市场上限',
  EVENT_LIMIT_EXCEEDED: '超过单事件上限', INVALID_STOP_LOSS: '止损价必须低于预计入场价',
  TARGET_NET_EDGE_TOO_LOW: '目标价扣双边费后空间不足',
  PRICE_NOT_BELOW_FAVORED_PROBABILITY: '含买入费的每股成本不低于模型估计概率',
  MISSING_FAVORED_PROBABILITY: '模型未给出所看好方向的概率',
  INVALID_BUY_AMOUNT: '模型给出的买入金额无效',
  BELOW_MIN_ORDER_VALUE: '低于最低买入金额 $1',
};

const AI_EXIT_WAIT_ZH = {
  NO_BOOK: '盘口不可用', BOOK_SNAPSHOT: '仅有历史快照', BOOK_STALE: '盘口过期', NO_BID: '无买盘',
  INSUFFICIENT_BID_DEPTH: '买盘不足以卖出整仓', INSUFFICIENT_TARGET_DEPTH: '已触价，够价买盘不足',
};

function aiExitSummary(exits = []) {
  const waits = exits.filter(x => x.action === 'WAIT');
  const reasons = [...new Set(waits.map(x => AI_EXIT_WAIT_ZH[x.reason] || x.reason))].join('、');
  return `成交 ${exits.length - waits.length} 笔，等待 ${waits.length} 笔${reasons ? `（${reasons}）` : ''}`;
}

function aiSizingHtml(sizing) {
  if (!sizing) return '<div class="hint">模拟仓位：旧判断未计算仓位。</div>';
  const reason = sizing.reason === 'MODEL_NO_TRADE' ? '模型不建议买入' :
    sizing.reason === 'INVALID_SIZING_RATIO' ? '买入参考比例无效' : AI_GATE_ZH[sizing.reason] || sizing.reason;
  const amounts = [sizing.budget_usd != null ? `本笔预算 ${usdFine(sizing.budget_usd)}` : '',
    sizing.min_order_cost_usd != null ? `最低 ${shares(sizing.min_qty)} 股约需 ${usdFine(sizing.min_order_cost_usd)}` : ''];
  if (!reason) amounts.push(`预计含费支出 ${usdFine(sizing.cost_usd)}`, `若合约归零最多亏 ${usdFine(sizing.max_loss_usd)}`);
  const sizeLabel = reason ? '建议仓位（模拟）：0 股' : `建议买入金额（模拟）：${usdFine(sizing.cost_usd)}（约 ${shares(sizing.qty)} 股）`;
  return `<div class="hint"><b>${esc(sizeLabel)}</b>${reason ? ' · ' + esc(reason) : ''}
    ${amounts.filter(Boolean).map(s => ' · ' + esc(s)).join('')}</div>`;
}

function aiSizingBrief(sizing) {
  if (!sizing) return '旧判断未计算';
  const reason = sizing.reason === 'MODEL_NO_TRADE' ? '模型不建议买入' :
    sizing.reason === 'INVALID_SIZING_RATIO' ? '买入参考比例无效' : AI_GATE_ZH[sizing.reason] || sizing.reason;
  if (reason) return reason;
  return `模拟盘 · 约 ${usdFine(sizing.cost_usd)}`;
}

function renderAiJudgments(plans) {
  const statuses = {NO_TRADE: '不建议买入', REJECTED: '风控拦截 · 未买入',
    EXECUTED: '已模拟买入', CLOSED: '模拟仓已关闭', PENDING: '待检查'};
  const levels = {LOW: '低', MEDIUM: '中', HIGH: '高'};
  $('aiJudgmentList').innerHTML = plans.filter(p => p.judgment).map(p => {
    const j = p.judgment;
    const reasons = (p.reject_reasons || []).map(r => AI_GATE_ZH[r] || r).join('；');
    const fav = p.favored_outcome || j.favored_outcome;
    const brief = (j.trade_reason || p.reason || '').replace(/\s+/g, ' ').trim();
    const briefShort = brief.length > 110 ? brief.slice(0, 110) + '…' : (brief || '—');
    let jumpBtn = '';
    if (p.market_id && fav) {
      const tokAttr = p.trade_token_id ? ` data-ai-jump-token="${esc(p.trade_token_id)}"` : '';
      jumpBtn = `<button class="small" data-ai-jump-market="${esc(p.market_id)}"${tokAttr} data-ai-jump-outcome="${esc(fav)}">查看 ${esc(fav)} 盘口</button>`;
    }
    const clearBtn = p.market_id
      ? `<button class="small" data-clear-ai-market="${esc(p.market_id)}">清理此盘口判断</button>` : '';
    const liveCount = j.live_option_count === null || j.live_option_count === undefined ? null : Number(j.live_option_count);
    const compareLine = (j.compared_option_count || 0) > 1
      ? `<div class="ai-judgment-compare muted">主盘口整体比较：比较 ${esc(j.compared_option_count)} 个子选项${liveCount === null ? '' : `，其中 ${esc(liveCount)} 个有实时盘口`}，选中「${esc(j.selected_label || p.question || '')}」</div>` : '';
    const marketSlug = String(p.market_slug || j.market_slug || '').trim();
    const marketLinkLine = marketSlug
      ? `<div class="ai-judgment-sources muted"><b>Polymarket 官方盘口</b>：<a href="https://polymarket.com/market/${esc(encodeURIComponent(marketSlug))}" target="_blank" rel="noopener noreferrer">在官网查看该子选项盘口</a></div>`
      : '';
    const validSources = (list) => (Array.isArray(list) ? list : [])
      .filter(s => s && typeof s.url === 'string' && /^https?:\/\//i.test(s.url));
    const sourceLinks = (items, limit) => items.slice(0, limit).map(s => `<a href="${esc(s.url)}" target="_blank" rel="noopener noreferrer">${esc(s.title || s.url)}</a>`).join(' · ');
    const evidenceSources = validSources(j.evidence_sources);
    const searchSources = validSources(j.search_sources);
    const evidenceUrls = new Set(evidenceSources.map(s => s.url));
    const otherCandidates = searchSources.filter(s => !evidenceUrls.has(s.url));
    const webSources = validSources(j.web_sources);
    let webLine = '';
    let candidatesDetail = '';
    if (j.search_status) {
      if (j.search_status === 'verified' && evidenceSources.length) {
        webLine = `<div class="ai-judgment-sources muted"><b>支持结论的引用（来自本次检索）</b>：${sourceLinks(evidenceSources, 5)}${evidenceSources.length > 5 ? ` 等 ${evidenceSources.length} 条` : ''}</div>`;
      } else if (String(j.search_status).startsWith('failed')) {
        webLine = '<div class="ai-judgment-sources muted">联网搜索失败，本次判断未使用外部检索信息</div>';
      } else if (j.search_status === 'disabled') {
        webLine = '<div class="ai-judgment-sources muted">未启用联网搜索</div>';
      } else {
        webLine = '<div class="ai-judgment-sources muted">已搜索，但未核实（没有可核对的支持性来源）</div>';
      }
      if (otherCandidates.length) {
        candidatesDetail = `<br><b>搜索候选（未作为结论依据）：</b>${sourceLinks(otherCandidates, 5)}${otherCandidates.length > 5 ? ` 等 ${otherCandidates.length} 条` : ''}`;
      }
    } else if (webSources.length) {
      webLine = `<div class="ai-judgment-sources muted">联网来源${j.web_search_requests ? `（搜索 ${esc(j.web_search_requests)} 次）` : ''}：${sourceLinks(webSources, 5)}${webSources.length > 5 ? ` 等 ${webSources.length} 条` : ''}</div>`;
    }
    const refSource = j.entry_reference_price == null ? '暂无报价' : ({
      CACHE: '缓存参考价（非可成交价）', LIVE_BOOK: '判断时实时盘口',
    }[j.entry_reference_source] || '历史报价 · 来源未记录');
    const status = statuses[p.status] || p.status || '状态未知';
    const stat = (label, value, note = '') => `<div class="ai-stat"><dt>${esc(label)}</dt><dd>${esc(value)}</dd>${note ? `<dd class="ai-stat-note">${esc(note)}</dd>` : ''}</div>`;
    const size = aiSizingBrief(p.sizing);
    return `<div class="item ai-judgment">
      <div class="ai-judgment-head"><h4 class="ai-judgment-title">${esc(p.question || p.market_id)}</h4><span class="muted">${esc(toBeijing(p.created_at))}</span></div>
      ${marketLinkLine}
      ${compareLine}
      ${webLine}
      <dl class="ai-judgment-stats">
        ${stat('模型方向', `看好 ${fav || '—'}`)}
        ${stat('估计概率', ratioPct(j.favored_probability), `${levels[p.confidence] || '未知'}置信`)}
        ${stat('参考价', cents(j.entry_reference_price), refSource)}
        ${stat('建议仓位', p.sizing ? `${shares(p.sizing.reason ? 0 : p.sizing.qty)} 股` : '—', size)}
      </dl>
      <div class="ai-judgment-brief"><b>${esc(status)}</b><span>${esc(briefShort)}</span></div>
      <details class="secondary-detail"><summary>查看完整论证与仓位明细</summary>
        <b>判断理由：</b>${esc(p.reason || '—')}<br>
        <b>最强反证：</b>${esc(j.counter_evidence || '—')}<br>
        <b>交易结论：</b>${esc(statuses[p.status] || p.status)}${j.trade_reason ? ` · ${esc(j.trade_reason)}` : ''}
        ${aiSizingHtml(p.sizing)}
        ${candidatesDetail}
        ${reasons ? `<br><span class="muted">未成交原因：${esc(reasons)}</span>` : ''}
      </details>
      <div class="btn-row" style="margin-top:6px">${jumpBtn}${clearBtn}</div>
    </div>`;
  }).join('') || '<span class="muted">暂无热门盘口判断，点击「判断热门盘口」开始。</span>';
  document.querySelectorAll('[data-clear-ai-market]').forEach(btn => btn.addEventListener('click', () => {
    clearAiHistory('judgments/' + encodeURIComponent(btn.dataset.clearAiMarket), '清理此盘口的判断？');
  }));
  document.querySelectorAll('[data-ai-jump-market]').forEach(btn => btn.addEventListener('click', () => {
    jumpToTrade(btn.dataset.aiJumpMarket, btn.dataset.aiJumpToken || null,
      btn.dataset.aiJumpOutcome, 'BUY');
  }));
}

function renderAiTrading(d) {
  renderAiJudgments(d?.plans || []);
  const watch = d?.exit_watch || {};
  const last = watch.last_run;
  let watchText = watch.status === 'ENABLED' ? `已开启 · 每 ${watch.interval_sec} 秒检查模拟仓（不调用模型）`
    : watch.status === 'UNAVAILABLE' ? '未运行 · 调度器不可用，请手动检查'
    : '未开启 · 请手动检查；也可在配置页开启后台检查';
  if (last?.finished_at) {
    watchText += `；最近后台检查：${toBeijing(last.finished_at)}`;
    if (last.error) watchText += ` · ${last.error}`;
    for (const [reason, count] of Object.entries(last.wait_reasons || {})) {
      watchText += ` · ${AI_EXIT_WAIT_ZH[reason] || reason}（${count}）`;
    }
  } else if (watch.status === 'ENABLED') {
    watchText += '；尚未完成首次检查';
  }
  $('aiWatchStatus').textContent = `退出检查：${watchText}`;
  const prior = d?.prior_open_positions || [];
  $('aiPriorPositions').textContent = prior.length
    ? `仍有以前授权的模拟仓，退出检查会继续处理：${prior.map(p => `${p.question} · ${p.outcome} ${shares(p.qty)}`).join('；')}`
    : '';
  const acc = d && d.account;
  const sc = (d && d.scorecard) || {};
  const note = (d && d.mode_note) || '';
  $('aiNote').textContent = note;
  const noAccRow = $('aiNoAccountRow');
  const ctrlRow = $('aiControlRow');
  $('btnAiRun').disabled = acc?.status !== 'ACTIVE';
  $('aiRunHint').textContent = !acc ? '请先在下方授权模拟盘预算。' :
    acc.status === 'ACTIVE' ? '手动启动判断；仅在通过风控后模拟买入，不动真钱。' :
    `暂不能启动：${AI_STATUS_ZH[acc.status] || acc.status}`;
  if (!acc) {
    if ($('aiAccountDetails')) $('aiAccountDetails').open = true;
    kv('aiAccountBox', [['状态', '尚未授权 AI 交易']]);
    if (noAccRow) noAccRow.classList.remove('hidden');
    if (ctrlRow) ctrlRow.classList.add('hidden');
    document.querySelector('#aiPosTable tbody').innerHTML = '<tr><td colspan="10" class="muted">尚未授权</td></tr>';
    $('aiDecisionList').innerHTML = '<span class="muted">暂无决策记录</span>';
    return;
  }
  if (noAccRow) {
    if (d.can_authorize) noAccRow.classList.remove('hidden');
    else noAccRow.classList.add('hidden');
  }
  if (ctrlRow) ctrlRow.classList.remove('hidden');
  $('btnAiPause').disabled = acc.status !== 'ACTIVE';
  $('btnAiResume').disabled = acc.status !== 'PAUSED';
  if (!d.can_authorize && ['EXPIRED', 'STOPPED_LOSS', 'REVOKED'].includes(acc.status)) {
    $('aiNote').textContent = `${note}。仍有模拟仓，全部退出或结算后即可重新授权。`;
  }
  kv('aiAccountBox', [
    ['运行模式', acc.mode === 'PAPER' ? '模拟盘 PAPER（不动真钱）' : acc.mode],
    ['当前状态', AI_STATUS_ZH[acc.status] || acc.status],
    ['授权预算', usd(acc.budget_cap)],
    ['停止开仓的已实现亏损阈值', usd(acc.max_loss_cap)],
    ['可用现金', usd(sc.available_cash)],
    ['持仓市值（按最近价）', usd(sc.positions_value)],
    ['总权益（现金+持仓）', usd(sc.equity)],
    ['已实现净盈亏', usd(sc.realized_pnl)],
    ['未实现浮盈', usd(sc.unrealized_pnl)],
    ['扣费后总盈亏', usd(sc.net_pnl)],
    ['累计手续费', usd(sc.fees_usd)],
    ['毛盈亏（未扣费）', usd(sc.gross_pnl_before_fees)],
    ['模型调用 / 模型费', `${fmt(sc.model_calls)} 次 / ${fmtNum(sc.model_cost_cny, 4)} 元`],
    ['成交笔数', fmt(sc.order_fill_count)],
    ['被风控拒绝 / 无机会', `${fmt(sc.rejected_count)} / ${fmt(sc.no_trade_count)}`],
    ['授权时间', toBeijing(acc.authorized_at)],
    ['授权到期（北京）', toBeijing(acc.expires_at)],
  ]);
  const rows = d.positions || [];
  document.querySelector('#aiPosTable tbody').innerHTML = rows.map(p => {
    const oc = String(p.outcome || '').toUpperCase();
    const reason = [p.reason || '', p.invalidation ? '失效：' + p.invalidation : ''].filter(Boolean).join(' ｜ ');
    return `<tr>
      <td>${esc(p.question || p.market_id)}<br><span class="muted">${esc(p.question_original || '')}</span></td>
      <td><b>${oc}</b></td><td>${shares(p.qty)}</td><td>${cents(p.avg_cost)}</td>
      <td>${cents(p.entry_price)}</td><td>${cents(p.target_price)}</td><td>${cents(p.stop_loss)}</td>
      <td>${p.deadline_utc ? esc(toBeijing(p.deadline_utc)) : '—'}</td>
      <td>${esc(reason || '—')}</td>
      <td>${usd(p.unrealized_pnl)}<br><span class="muted">最近价 ${cents(p.mark_price)}</span></td></tr>`;
  }).join('') || '<tr><td colspan="10" class="muted">暂无 AI 持仓</td></tr>';
  const decisions = d.decisions || [];
  $('aiDecisionList').innerHTML = decisions.map(x => {
    const t = AI_DECISION_ZH[x.type] || x.type;
    const det = x.details || {};
    const rejects = (det.reasons || []).map(r => AI_GATE_ZH[r] || r).join('；');
    return `<div class="item"><span class="tag">${esc(t)}</span>${esc(x.message)}
      ${rejects ? `<br><span class="muted">拒单原因：${esc(rejects)}</span>` : ''}
      <span class="muted"> · ${esc(toBeijing(x.ts))}</span></div>`;
  }).join('') || '<span class="muted">暂无决策记录</span>';
}

let aiViewVersion = 0;
async function clearAiHistory(path, label) {
  if (!confirm(`${label} 仅从当前列表移除，成交、账本和退出计划保留。`)) return;
  try {
    const d = await api('/api/ai-trading/' + path, {method: 'DELETE', mutate: true});
    aiViewVersion++;
    renderAiTrading(d);
    toast(`已清理 ${d.deleted} 条`);
  } catch (e) { toast('清理失败：' + errText(e), true); }
}

async function loadAiTrading() {
  const version = aiViewVersion;
  try {
    const d = await api('/api/ai-trading');
    if (version === aiViewVersion) renderAiTrading(d);
  }
  catch (e) { toast('AI 交易加载失败：' + errText(e), true); }
}

async function aiTradingPost(path, body) {
  try {
    const d = await api(path, { method: 'POST', body: body || {}, mutate: true });
    aiViewVersion++;
    renderAiTrading(d);
    return d;
  } catch (e) { toast('操作失败：' + errText(e), true); return null; }
}

let eventsViewVersion = 0;
async function loadEvents() {
  const version = ++eventsViewVersion;
  try {
    const [alerts, risks] = await Promise.all([api('/api/alerts?limit=300'), api('/api/risk-events?limit=300')]);
    if (version !== eventsViewVersion) return;
    $('alertList').innerHTML = alerts.map(a => `<div class="item"><span class="tag ${a.level}">${zh(T.level, a.level)}</span>
      <b>${esc(zh(T.alertType, a.alert_type) || a.title)}</b> <span class="muted">${esc(toBeijing(a.created_at))}</span>
      ${a.read_at ? '<span class="muted">已读</span>' : `<button class="small" data-alert-read="${esc(a.id)}">标为已读</button>`}
      <br>${esc(a.body)}</div>`).join('') || '<span class="muted">暂无提醒</span>';
    $('alertList').querySelectorAll('[data-alert-read]').forEach(btn => btn.addEventListener('click', async () => {
      try {
        await mutate('/api/alerts/' + encodeURIComponent(btn.dataset.alertRead) + '/read');
        await loadEvents();
      } catch (e) { toast('标记已读失败：' + errText(e), true); }
    }));
    $('riskList').innerHTML = risks.map(r => `<div class="item"><span class="tag ${r.severity}">${zh(T.level, r.severity)}</span>
      <b>${esc(zh(T.eventType, r.event_type))}</b> <span class="muted">${esc(toBeijing(r.created_at))}</span><br>${esc(r.message)}</div>`).join('') ||
      '<span class="muted">暂无风控事件</span>';
  } catch (e) { toast('事件加载失败：' + errText(e), true); }
}

// ---------- 配置 ----------
async function loadSettings() {
  try {
    const cfg = await api('/api/settings');
    const rows = Object.keys(cfg).sort((a, b) => cfgLabel(a).localeCompare(cfgLabel(b), 'zh-CN')).map(k => `<tr data-key="${esc(k)}">
      <td>${esc(cfgLabel(k))}<br><span class="muted">${esc(k)}</span></td>
      <td><input class="cfg-input" data-key="${esc(k)}" value='${esc(JSON.stringify(cfg[k]))}'></td></tr>`).join('');
    document.querySelector('#settingsTable tbody').innerHTML = rows;
    filterSettings();
  } catch (e) { toast('配置加载失败：' + errText(e), true); }
}

function filterSettings() {
  const q = $('settingsQuery').value.trim().toLowerCase();
  const tbody = document.querySelector('#settingsTable tbody');
  for (const row of tbody.querySelectorAll('tr[data-key]')) {
    const match = `${row.dataset.key} ${cfgLabel(row.dataset.key)}`.toLowerCase().includes(q);
    row.classList[match ? 'remove' : 'add']('page-filtered');
  }
  if (typeof Event !== 'undefined') tbody.dispatchEvent(new Event('pager-update'));
}

async function saveSettings() {
  const body = {};
  try {
    document.querySelectorAll('.cfg-input').forEach(inp => {
      try { body[inp.dataset.key] = JSON.parse(inp.value); }
      catch (err) { throw new Error(`配置“${cfgLabel(inp.dataset.key)}”的值不是合法 JSON`); }
    });
  } catch (err) { toast(err.message, true); return; }
  try {
    await api('/api/settings', { method: 'PUT', body, mutate: true });
    toast('配置已保存');
    loadSettings();
  } catch (e) { toast('保存失败：' + errText(e), true); }
}

// ---------- 模式按钮 ----------
function mutate(path, body) {
  return api(path, { method: 'POST', body: body || {}, mutate: true });
}

let refreshAllBusy = false;
async function refreshAll() {
  if (refreshAllBusy) return false;
  refreshAllBusy = true;
  const btn = $('btnRefreshAll');
  if (btn) { btn.disabled = true; btn.textContent = '刷新中…'; }
  const list = $('marketList');
  const expanded = new Set();
  if (list && typeof list.querySelectorAll === 'function') {
    list.querySelectorAll('.market-group.expanded').forEach(el => {
      if (el && el.dataset && el.dataset.group) expanded.add(el.dataset.group);
    });
  }
  const detailOpen = $('marketDetail') && !$('marketDetail').classList.contains('hidden');
  const openId = state.market && detailOpen ? state.market.id : null;
  const openToken = openId ? $('ordToken').value : null;
  try {
    await refreshHealth();
    // 并行加载：真实账户需要外部网络，失败/变慢时不阻塞市场列表等其它区域
    await Promise.all([
      loadLiveWallet(false), loadMarkets(false, { preserveExpanded: expanded }),
      loadOrders(), loadRedemptions(), loadEvents(),
    ]);
    if (openId && marketById[openId]) {
      await openMarket(openId, openToken || undefined, undefined, null, { noScroll: true });
    }
    return true;
  } finally {
    refreshAllBusy = false;
    if (btn) { btn.disabled = false; btn.textContent = '刷新数据'; }
  }
}

// ---------- 本地条件单（Phase 5） ----------
const CO_TYPE = { TAKE_PROFIT: '止盈', STOP_LOSS: '止损' };
const CO_STATUS = { ACTIVE: '监控中', TRIGGERED: '已触发（待执行/仅提醒）', COMPLETED: '已完成', CANCELED: '已取消', EXPIRED: '已失效', FAILED: '失败' };

async function loadConditionalOrders() {
  try {
    const rows = await api('/api/conditional-orders?limit=200');
    document.querySelector('#conditionalTable tbody').innerHTML = rows.map(c => `<tr>
      <td>${CO_TYPE[c.type] || esc(c.type)}</td><td>${cents(c.trigger_price)}</td>
      <td>${shares(c.size)}</td>
      <td>${cents(c.slippage_cap)}</td><td>${CO_STATUS[c.status] || esc(c.status)}</td>
      <td>${c.attempts}</td><td>${c.linked_order_id ? esc(c.linked_order_id.slice(0, 8)) + '…' : '—'}</td>
      <td>${esc(toBeijing(c.created_at))}</td>
      <td>${['ACTIVE', 'TRIGGERED'].includes(c.status) ? `<button class="small danger" data-co-cancel="${esc(c.id)}">取消</button>` : ''}</td>
    </tr>`).join('') || '<tr><td colspan="9" class="muted">暂无条件单</td></tr>';
    document.querySelectorAll('[data-co-cancel]').forEach(btn => btn.addEventListener('click', async () => {
      try { await api('/api/conditional-orders/' + btn.dataset.coCancel, { method: 'DELETE', mutate: true }); toast('条件单已取消'); loadConditionalOrders(); }
      catch (e) { toast('取消失败：' + errText(e), true); }
    }));
  } catch (e) { toast('条件单加载失败：' + errText(e), true); }
}

async function createConditionalOrder() {
  if (!state.market) return toast('请先选择市场', true);
  const body = {
    market_id: state.market.id, token_id: $('ordToken').value, type: $('coType').value,
    size: $('coSize').value.trim(),
  };
  const tp = $('coTrigger').value.trim();
  if (tp) body.trigger_price = tp;
  const sl = $('coSlippage').value.trim();
  if (sl) body.slippage_cap = sl;
  try {
    const co = await api('/api/conditional-orders', { method: 'POST', body, mutate: true });
    toast(`条件单已创建：${CO_TYPE[co.type] || co.type} ${shares(co.size)} 股（状态 ${CO_STATUS[co.status] || co.status}）`);
    loadConditionalOrders();
  } catch (e) { toast('创建条件单失败：' + errText(e), true); }
}

// ---------- 扫描与策略实验室（Phase 4） ----------
const SCAN_SOURCE_ZH = { LIVE: '实时盘口', SNAPSHOT: '历史快照' };
const SCAN_STATUS_ZH = { REVIEWABLE: '可复核', WATCH: '待观察', EXCLUDED: '已排除' };

function fmtEdgePoints(v) {
  if (v === null || v === undefined || v === '') return '—';
  const n = Number(v);
  if (!isFinite(n)) return '—';
  const pts = n * 100;
  return (pts >= 0 ? '+' : '') + fmtNum(pts, 2) + ' 个百分点';
}

function scanBookText(inp) {
  const src = inp.book_source || '—';
  const srcZh = SCAN_SOURCE_ZH[src] || src;
  const ts = inp.book_ts ? toBeijing(inp.book_ts) : '—';
  const age = inp.book_age_sec !== null && inp.book_age_sec !== undefined
    ? `（${fmtNum(inp.book_age_sec, 1)} 秒前）` : '';
  return `${srcZh} · ${ts}${age}`;
}

function scanReasonText(it, res) {
  const codes = it.failed_filters || [];
  if (!codes.length) return '通过全部硬过滤';
  const labels = (it.reasons && it.reasons.length)
    ? it.reasons.map(r => r.label)
    : codes.map(c => ((res && res.reason_labels) || {})[c] || c);
  return labels.join('；');
}

function scanActionButtons(it) {
  const inp = it.inputs || {};
  if (!inp.market_id || !inp.token_id) return '—';
  const oc = String(inp.outcome || 'YES').toUpperCase();
  let html = `<button class="small" data-scan-book="${esc(inp.market_id)}" data-scan-token="${esc(inp.token_id)}" data-scan-outcome="${esc(oc)}">看盘口</button>`;
  if (it.next_action === 'PREDICT' || !inp.model_probability) {
    html += ` <button class="small" data-scan-predict="${esc(inp.market_id)}">去预测</button>`;
  }
  return html;
}

function scanRowHtml(it, res) {
  const inp = it.inputs || {};
  const q = inp.question_zh || inp.question || inp.market_id;
  const qSub = inp.question_zh && inp.question ? `<br><span class="muted">${esc(inp.question)}</span>` : '';
  const cat = inp.category ? `<br><span class="muted">${esc(zhCat(inp.category))}</span>` : '';
  const oc = String(inp.outcome || '').toUpperCase();
  const reason = scanReasonText(it, res);
  const llmErr = it.llm_error ? `<br><span class="muted">LLM 补全失败：${esc(it.llm_error)}</span>` : '';
  return `<tr>
    <td>${esc(q)}${qSub}${cat}</td>
    <td><b>${oc === 'NO' ? 'NO（否）' : 'YES（是）'}</b></td>
    <td>${fmtEdgePoints(inp.net_edge)}</td>
    <td>${fmtNum(inp.buy_depth_shares ?? inp.depth_shares, 1)}</td>
    <td>${fmtNum(inp.sell_depth_shares, 1)}</td>
    <td>${esc(scanBookText(inp))}</td>
    <td>${inp.prediction_time ? esc(toBeijing(inp.prediction_time)) : '<span class="muted">无预测</span>'}</td>
    <td>${inp.end_date_utc ? esc(toBeijing(inp.end_date_utc)) : '—'}</td>
    <td>${esc(reason)}${llmErr}</td>
    <td>${scanActionButtons(it)}</td></tr>`;
}

function scanOutcomePlain(oc) {
  return oc === 'NO' ? 'NO（看好不会发生）' : 'YES（看好会发生）';
}

function scanDecisionRowHtml(d, res) {
  const it = d.item || d;
  const inp = it.inputs || {};
  const status = d.status || it.status;
  const oc = String(inp.outcome || d.outcome || 'YES').toUpperCase();
  const q = inp.question_zh || inp.question || inp.market_id || '—';
  const qSub = inp.question_zh && inp.question ? `<br><span class="muted">${esc(inp.question)}</span>` : '';
  const cat = inp.category ? `<br><span class="muted">${esc(zhCat(inp.category))}</span>` : '';
  const sideHtml = status === 'REVIEWABLE'
    ? `<span class="scan-buy ${oc === 'NO' ? 'buy-no' : 'buy-yes'}">买 ${esc(scanOutcomePlain(oc))}</span>`
    : `<b>${oc === 'NO' ? 'NO（否）' : 'YES（是）'}</b><br><span class="muted">${SCAN_STATUS_ZH[status] || esc(status)}</span>`;
  const sizeRaw = inp.size ?? (res && res.thresholds && res.thresholds.size) ?? '';
  const size = Number(sizeRaw);
  let costText = '—';
  if (inp.net_cost_per_share !== null && inp.net_cost_per_share !== undefined && isFinite(size) && size > 0) {
    const c = Number(inp.net_cost_per_share) * size;
    if (isFinite(c)) costText = usd(c);
  }
  const notes = [];
  if (status === 'REVIEWABLE') notes.push('✓ 通过全部硬过滤');
  else notes.push(scanReasonText(it, res));
  if (d.note) notes.push(d.note);
  for (const o of (d.other_sides || [])) {
    const labels = (o.reasons || []).map(r => r.label).filter(Boolean);
    const why = labels.length ? labels.join('；') : (SCAN_STATUS_ZH[o.status] || o.status || '');
    notes.push(`另一边 ${o.outcome || '—'}：${why}`);
  }
  if (inp.model_probability !== null && inp.model_probability !== undefined) {
    const pt = inp.prediction_time ? `（预测 ${toBeijing(inp.prediction_time)}）` : '';
    notes.push(`模型概率 ${ratioPct(inp.model_probability)}${pt}`);
  }
  if (it.llm_error) notes.push(`LLM 补全失败：${it.llm_error}`);
  const sizeAttr = isFinite(size) && size > 0 ? ` data-scan-size="${esc(String(sizeRaw))}"` : '';
  let actions = '—';
  if (inp.market_id && inp.token_id) {
    const base = `data-scan-book="${esc(inp.market_id)}" data-scan-token="${esc(inp.token_id)}" data-scan-outcome="${esc(oc)}"`;
    if (status === 'REVIEWABLE') {
      actions = `<button class="small primary" ${base}${sizeAttr}>去下单（预填 ${esc(fmtNum(size, 2))} 股）</button>`;
    } else {
      actions = `<button class="small" ${base}>看盘口</button>`;
      if (it.next_action === 'PREDICT' || !inp.model_probability) {
        actions += ` <button class="small" data-scan-predict="${esc(inp.market_id)}">去预测</button>`;
      }
    }
  }
  const depthTxt = `${fmtNum(inp.buy_depth_shares ?? inp.depth_shares, 1)} / ${fmtNum(inp.sell_depth_shares, 1)}`;
  return `<tr>
    <td>${esc(q)}${qSub}${cat}</td>
    <td>${sideHtml}</td>
    <td>${cents(inp.p_exec)}</td>
    <td>${fmtEdgePoints(inp.net_edge)}</td>
    <td>${status === 'REVIEWABLE' ? costText : '—'}</td>
    <td>${depthTxt}</td>
    <td>${esc(scanBookText(inp))}</td>
    <td>${inp.end_date_utc ? esc(toBeijing(inp.end_date_utc)) : '—'}</td>
    <td>${notes.map(esc).join('<br>')}</td>
    <td>${actions}</td></tr>`;
}

function bindScanActions() {
  document.querySelectorAll('[data-scan-book]').forEach(btn => btn.addEventListener('click', () => {
    const sz = btn.dataset.scanSize || null;
    jumpToTrade(btn.dataset.scanBook, btn.dataset.scanToken, btn.dataset.scanOutcome, 'BUY', sz);
  }));
  document.querySelectorAll('[data-scan-predict]').forEach(btn => btn.addEventListener('click', () => {
    jumpToPredict(btn.dataset.scanPredict);
  }));
}

async function jumpToPredict(marketId) {
  let target = state.market && state.market.id === marketId ? state.market : null;
  if (!target) {
    try { target = await api('/api/markets/' + encodeURIComponent(marketId)); }
    catch (e) { target = { id: marketId }; }
  }
  activateTab('predict');
  loadCredibilityGuide(); loadRecommendations();
  await populatePredMarkets(target);
  if (!$('tab-predict').classList.contains('active')) return;
  loadPredBudget(); loadPredictions(); loadScoreboard();
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

function renderScanResult(res) {
  if (!res) {
    $('scanMeta').textContent = '暂无缓存结果；点击「运行扫描」生成。';
    $('scanScopeBox').innerHTML = '';
    for (const id of ['scanReasonSummary', 'scanWeightsBox', 'scanReviewableCount', 'scanWatchCount', 'scanExcludedCount']) $(id).textContent = '';
    for (const id of ['scanReviewableTable', 'scanWatchTable', 'scanExcludedTable', 'scanFactorTable']) {
      document.querySelector(`#${id} tbody`).innerHTML = '';
    }
    return;
  }
  const all = res.all_items || [];
  const scope = res.scope || {};
  const legacy = (arr, status) => (arr || []).map(it => ({
    market_id: (it.inputs || {}).market_id, status,
    recommendation: status === 'REVIEWABLE' ? `买 ${(it.inputs || {}).outcome || ''}` : null,
    outcome: (it.inputs || {}).outcome, item: it, other_sides: [], both_reviewable: false, note: null,
  }));
  const reviewable = res.candidate_decisions || legacy(res.reviewable_items || res.items || [], 'REVIEWABLE');
  const watch = res.watch_decisions || legacy(res.watch_items || [], 'WATCH');
  const excluded = res.excluded_decisions || legacy(res.excluded_items || [], 'EXCLUDED');
  $('scanMeta').textContent = `生成时间：${toBeijing(res.generated_at)}；评估市场 ${res.evaluated_markets} 个（每市场 YES/NO 两边分别评估）；可交易候选 ${reviewable.length} 个（每市场只推荐一边）、待观察 ${watch.length}、已排除 ${excluded.length}；LLM 调用 ${res.llm_calls} 次`;
  kv('scanScopeBox', [
    ['扫描范围', scope.label || '本地市场扫描（仅本地缓存 OPEN 市场）'],
    ['本地 OPEN 市场总数', scope.total_open_local ?? '—'],
    ['类别过滤排除', scope.excluded_by_category ?? '—'],
    ['时间窗口外（已过期/太近/太远）排除', scope.excluded_by_time_window ?? '—'],
    ['过滤后可选市场', scope.eligible_markets ?? '—'],
    ['本次取样', scope.selected_markets !== undefined
      ? `${scope.selected_markets} 个市场（上限 ${scope.market_limit}；顺序：${scope.order || '固定顺序'}）` : '—'],
    ['评估结果条数', `${res.evaluated_outcomes ?? all.length}（YES/NO 分开评估）`],
    ['推荐规则', '每个市场 YES / NO 分别按各自盘口与净优势评估，最多只推荐优势更高的一边（买 YES 或 买 NO）；两边都不达标则不进候选'],
  ]);
  const rc = res.reason_counts || {};
  const labels = res.reason_labels || {};
  const parts = Object.entries(rc).sort((a, b) => b[1] - a[1])
    .map(([k, v]) => `${labels[k] || k} ${v}`);
  $('scanReasonSummary').textContent = parts.length
    ? '未通过原因汇总：' + parts.join(' · ')
    : '暂无未通过原因（或尚未运行扫描）。';

  const body = (rows, emptyMsg) => rows.map(d => scanDecisionRowHtml(d, res)).join('')
    || `<tr><td colspan="10" class="muted">${emptyMsg}</td></tr>`;
  document.querySelector('#scanReviewableTable tbody').innerHTML =
    body(reviewable, '没有可交易候选：每个市场只推荐一边，两边都不达标的不进候选；请看下方「待观察 / 已排除」的原因汇总。');
  document.querySelector('#scanWatchTable tbody').innerHTML = body(watch, '暂无待观察项');
  document.querySelector('#scanExcludedTable tbody').innerHTML = body(excluded, '暂无已排除项');
  $('scanReviewableCount').textContent = `（${reviewable.length}）`;
  $('scanWatchCount').textContent = `（${watch.length}）`;
  $('scanExcludedCount').textContent = `（${excluded.length}）`;

  $('scanWeightsBox').textContent = '权重：' + JSON.stringify(res.weights || {}) +
    '；阈值：' + JSON.stringify(res.thresholds || {});
  document.querySelector('#scanFactorTable tbody').innerHTML = reviewable.map(d => d.item || d).map(it => {
    const inp = it.inputs || {};
    const oc = String(inp.outcome || '').toUpperCase();
    const fs = Object.entries(it.factors || {}).map(([k, v]) => `${k}:${fmtNum(v.normalized, 2)}`).join('  ');
    const raw = JSON.stringify(Object.fromEntries(Object.entries(it.factors || {}).map(([k, v]) => [k, v.raw])));
    return `<tr>
      <td>${esc(inp.question_zh || inp.question || inp.market_id)}</td>
      <td>${oc === 'NO' ? 'NO（否）' : 'YES（是）'}</td>
      <td>${fmtNum(it.total_score, 2)}</td>
      <td>${inp.expected_roi_per_share === null || inp.expected_roi_per_share === undefined ? '—' : pct(Number(inp.expected_roi_per_share) * 100)}</td>
      <td>${esc(fs)}</td>
      <td class="muted">${esc(raw)}</td></tr>`;
  }).join('') || '<tr><td colspan="6" class="muted">暂无可复核候选的评分明细</td></tr>';
  bindScanActions();
}

let scanViewVersion = 0;
async function runScan(enrichLLM) {
  const version = ++scanViewVersion;
  try {
    toast(enrichLLM ? '正在扫描并对重点候选调用 LLM（可能较慢、需真实网络）…' : '正在执行纯 Python 本地市场扫描…');
    const res = await api('/api/scan/run', { method: 'POST', body: { enrich_llm: !!enrichLLM, manual: true }, mutate: true });
    if (version === scanViewVersion) renderScanResult(res);
    const dc = res.decision_counts || {};
    toast(`扫描完成：可交易候选 ${dc.reviewable ?? res.included_count ?? 0} 个（每市场只推荐一边）、待观察 ${dc.watch ?? res.watch_count ?? 0}、已排除 ${dc.excluded ?? res.excluded_count ?? 0}；LLM 调用 ${res.llm_calls} 次`);
  } catch (e) { toast('扫描失败：' + errText(e), true); }
}

async function loadScan() {
  const version = scanViewVersion;
  try {
    const result = await api('/api/scan');
    if (version === scanViewVersion) renderScanResult(result);
  }
  catch (e) { toast('加载扫描结果失败：' + errText(e), true); }
}

async function loadStrategies() {
  try {
    const list = await api('/api/strategies');
    $('strategyButtons').innerHTML = list.map(s => `<button class="small" data-gen="${esc(s.strategy_id)}">${esc(s.name)}：生成信号（已 ${s.signal_count}）</button>`).join('');
    $('backtestStrategy').innerHTML = list.map(s => `<option value="${esc(s.strategy_id)}">${esc(s.name)}（${esc(s.strategy_id)}）</option>`).join('');
    document.querySelectorAll('[data-gen]').forEach(btn => btn.addEventListener('click', async () => {
      try {
        const r = await api('/api/strategies/' + encodeURIComponent(btn.dataset.gen) + '/generate', { method: 'POST', body: {}, mutate: true });
        toast(`生成信号：新增 ${r.generated}，已存在跳过 ${r.skipped_existing}`);
        loadStrategies(); loadStrategySignals();
      } catch (e) { toast('生成失败：' + errText(e), true); }
    }));
    loadStrategySignals();
  } catch (e) { toast('策略列表加载失败：' + errText(e), true); }
}

async function loadStrategySignals() {
  try {
    const rows = await api('/api/strategies/signals?limit=300');
    document.querySelector('#strategySignalTable tbody').innerHTML = rows.map(s => `<tr>
      <td>${esc(toBeijing(s.signal_time))}</td><td>${esc(s.strategy_id)}</td>
      <td>${esc(String(s.market_id || '').slice(0, 10))}…</td><td>${zhSide(s.side)}</td>
      <td>${cents(s.ref_price)}</td><td>${ratioPct(s.model_probability)}</td><td>${fmtNum(s.net_edge, 4)}</td>
      <td>${esc(s.confidence || '—')}</td><td>${esc(s.status)}</td>
      <td><button class="small danger" data-sig-del="${esc(s.id)}">删除</button></td></tr>`).join('') ||
      '<tr><td colspan="10" class="muted">暂无策略信号</td></tr>';
    document.querySelectorAll('[data-sig-del]').forEach(btn => btn.addEventListener('click', async () => {
      if (!confirm('确认删除这条策略信号？')) return;
      try {
        await api('/api/strategies/signals/' + encodeURIComponent(btn.dataset.sigDel), { method: 'DELETE', mutate: true });
        toast('策略信号已删除');
        await loadStrategies(); await loadStrategySignals();
      } catch (err) { toast('删除失败：' + errText(err), true); }
    }));
  } catch (e) { /* ignore */ }
}

function backtestSkipText(dc) {
  const s = (dc && dc.skipped) || {};
  const labels = { no_price: '无信号后价格且无参考价', unresolved: '未结算/无结算结果', invalid: '无效信号或价格越界' };
  const parts = Object.entries(s).filter(([, v]) => Number(v) > 0)
    .map(([k, v]) => `${labels[k] || k} ${v}`);
  return parts.length ? parts.join(' · ') : '无';
}

async function runBacktestNow() {
  const sid = $('backtestStrategy').value;
  if (!sid) return;
  try {
    toast('正在运行回测…');
    const r = await api('/api/backtests', { method: 'POST', body: { strategy_id: sid }, mutate: true });
    const m = r.metrics || {};
    const dc = r.data_coverage || m.data_coverage || {};
    const em = r.exploratory_metrics || m.exploratory_metrics || {};
    const strictN = m.samples ?? dc.strict_entries ?? 0;
    const refN = dc.ref_price_fallbacks ?? em.samples ?? r.ref_price_samples ?? 0;
    $('backtestOut').textContent = `运行 ${r.run_id.slice(0, 8)}…：严格样本 ${strictN} 笔` +
      `（${m.sample_status === 'INSUFFICIENT_SAMPLE' ? '样本不足' : '样本充足'}）` +
      (refN ? `；参考价回退探索样本 ${refN} 笔（不计入严格结果）` : '');
    // 首屏先展示样本数 / 数据覆盖 / 估算成交比例 / 跳过原因，再展示收益率
    kv('backtestCoverage', [
      ['严格入场样本数', strictN],
      ['信号总数', dc.signals_total ?? m.signals_total ?? '—'],
      ['数据覆盖（有入场结果 / 信号总数）', dc.entry_coverage_ratio !== undefined ? ratioPct(dc.entry_coverage_ratio) : '—'],
      ['估算成交比例（参考价回退 / 全部入场）', dc.estimated_fill_ratio !== undefined ? ratioPct(dc.estimated_fill_ratio) : '—'],
      ['严格入场占比（严格 / 全部入场）', dc.strict_entry_ratio !== undefined ? ratioPct(dc.strict_entry_ratio) : '—'],
      ['参考价回退（探索）样本', refN],
      ['跳过原因', backtestSkipText(dc)],
    ]);
    kv('backtestMetrics', [
      ['严格样本状态', m.sample_status === 'OK' ? '样本充足' : '样本不足'],
      ['严格净收益', usd(m.net_pnl)],
      ['严格总收益率', m.total_return_pct === null || m.total_return_pct === undefined ? '—' : pct(Number(m.total_return_pct) * 100)],
      ['每笔 EV（USD）', m.ev_usd_per_trade === null || m.ev_usd_per_trade === undefined ? '—' : usd(m.ev_usd_per_trade)],
      ['每笔 EV ROI', m.ev_roi_per_trade === null || m.ev_roi_per_trade === undefined ? '—' : ratioPct(m.ev_roi_per_trade)],
      ['胜率', m.win_rate === null || m.win_rate === undefined ? '—' : ratioPct(m.win_rate)],
      ['盈亏比', fmtNum(m.profit_factor, 2)],
      ['最大回撤（绝对）', usd(m.max_drawdown_abs)],
      ['最大回撤（比例）', m.max_drawdown_pct === null || m.max_drawdown_pct === undefined ? '未定义' : pct(Number(m.max_drawdown_pct) * 100)],
      ['回撤口径', m.max_drawdown_basis],
    ]);
    if (refN > 0) {
      kv('backtestExploratory', [
        ['探索结果（参考价回退，估算入场，不混入严格收益）', `${em.samples ?? refN} 笔`],
        ['探索样本状态', em.sample_status === 'OK' ? '样本充足' : '样本不足'],
        ['探索净收益', usd(em.net_pnl)],
        ['探索总收益率', em.total_return_pct === null || em.total_return_pct === undefined ? '—' : pct(Number(em.total_return_pct) * 100)],
        ['探索胜率', em.win_rate === null || em.win_rate === undefined ? '—' : ratioPct(em.win_rate)],
        ['探索最大回撤（绝对）', usd(em.max_drawdown_abs)],
      ]);
    } else {
      kv('backtestExploratory', [['参考价回退探索结果', '无：全部入场都使用信号后的存档价格']]);
    }
    $('backtestAssumptions').textContent = JSON.stringify(r.assumptions || {});
    await loadBacktestRuns();
  } catch (e) { toast('回测失败：' + errText(e), true); }
}

async function loadBacktestRuns() {
  try {
    const rows = await api('/api/backtests?limit=100');
    document.querySelector('#backtestRunsTable tbody').innerHTML = rows.map(r => `<tr>
      <td>${esc(toBeijing(r.created_at))}</td>
      <td>${esc(r.strategy_id)}（${esc(r.strategy_version || '—')}）</td>
      <td>${fmt(r.strict_entries ?? r.samples)}</td>
      <td>${fmt(r.ref_price_fallbacks)}</td>
      <td>${r.net_pnl === null || r.net_pnl === undefined ? '—' : usd(r.net_pnl)}</td>
      <td>${esc(r.status)}</td>
      <td><button class="small danger" data-bt-del="${esc(r.id)}">删除</button></td></tr>`).join('') ||
      '<tr><td colspan="7" class="muted">暂无回测记录</td></tr>';
    document.querySelectorAll('[data-bt-del]').forEach(btn => btn.addEventListener('click', async () => {
      if (!confirm('确认删除这条回测记录？')) return;
      try {
        await api('/api/backtests/' + encodeURIComponent(btn.dataset.btDel), { method: 'DELETE', mutate: true });
        toast('回测记录已删除');
        await loadBacktestRuns();
      } catch (err) { toast('删除失败：' + errText(err), true); }
    }));
  } catch (e) { toast('回测记录加载失败：' + errText(e), true); }
}

// ---------- 初始化 ----------
function bind() {
  bindListPagers();
  $('btnClearPositionCheck').addEventListener('click', () => {
    positionCheckVersion++;
    $('positionCheckResults').textContent = '';
  });
  document.querySelectorAll('.tab').forEach(tab => tab.addEventListener('click', () => {
    activateTab(tab.dataset.tab);
    if (tab.dataset.tab === 'settings') loadSettings();
    if (tab.dataset.tab === 'events') loadEvents();
    if (tab.dataset.tab === 'positions') { loadLiveWallet(false); loadRedemptions(); }
    if (tab.dataset.tab === 'predict') { populatePredMarkets(); loadPredBudget(); loadCredibilityGuide(); loadPredictions(); loadRecommendations(); loadScoreboard(); }
    if (tab.dataset.tab === 'smart') { populateSmMarkets(); loadSmartWallets(); loadSmartReference(); }
    if (tab.dataset.tab === 'ai') loadAiTrading();
    if (tab.dataset.tab === 'lab') { loadScan(); loadStrategies(); loadBacktestRuns(); }
    if (tab.dataset.tab === 'orders') { loadOrders(); loadConditionalOrders(); }
  }));
  $('btnCreateConditional').addEventListener('click', createConditionalOrder);
  $('btnDailySummary').addEventListener('click', async () => {
    try {
      const r = await api('/api/alerts/daily-summary', { method: 'POST', body: {}, mutate: true });
      toast(r.alert_created ? '每日摘要已生成并写入提醒' : '今日摘要已存在（去重未重复提醒）');
      loadEvents();
    } catch (e) { toast('生成每日摘要失败：' + errText(e), true); }
  });
  $('btnScanRun').addEventListener('click', () => runScan(false));
  $('btnScanRunLLM').addEventListener('click', () => runScan(true));
  $('btnScanReload').addEventListener('click', loadScan);
  $('btnClearScan').addEventListener('click', async () => {
    if (!confirm('清空上次扫描结果？不会删除预测或回测。')) return;
    try {
      await api('/api/scan', {method: 'DELETE', mutate: true});
      scanViewVersion++;
      renderScanResult(null);
      toast('扫描缓存已清空');
    } catch (e) { toast('清理失败：' + errText(e), true); }
  });
  $('btnClearAiJudgments').addEventListener('click', () => clearAiHistory('judgments', '清理当前授权的判断？'));
  $('btnClearAiDecisions').addEventListener('click', () => clearAiHistory('decisions', '清理非成交的判断、拒绝和等待日志？'));
  $('btnClearReadAlerts').addEventListener('click', async () => {
    if (!confirm('清理已读的普通提醒？未读和警告/严重提醒会保留。')) return;
    try {
      const d = await api('/api/alerts/read', {method: 'DELETE', mutate: true});
      toast(`已清理 ${d.deleted} 条已读提醒`);
      await loadEvents();
    } catch (e) { toast('清理失败：' + errText(e), true); }
  });
  $('settingsQuery').addEventListener('input', filterSettings);
  $('btnRunBacktest').addEventListener('click', runBacktestNow);
  $('btnClearSignals').addEventListener('click', async () => {
    if (!confirm('确认清空全部策略信号？清空后需要重新生成。')) return;
    try {
      const r = await api('/api/strategies/signals', { method: 'DELETE', mutate: true });
      toast(`已清空策略信号 ${r.deleted ?? 0} 条`);
      await loadStrategies(); await loadStrategySignals();
    } catch (e) { toast('清空失败：' + errText(e), true); }
  });
  $('btnClearBacktests').addEventListener('click', async () => {
    if (!confirm('确认清空全部历史回测记录？')) return;
    try {
      const r = await api('/api/backtests', { method: 'DELETE', mutate: true });
      toast(`已清空回测记录 ${r.deleted ?? 0} 条`);
      $('backtestOut').textContent = '';
      ['backtestCoverage', 'backtestMetrics', 'backtestExploratory', 'backtestAssumptions'].forEach(id => { $(id).innerHTML = ''; });
      await loadBacktestRuns();
    } catch (e) { toast('清空失败：' + errText(e), true); }
  });
  async function clearPredictions(marketId = '') {
    const scope = marketId ? '所选盘口的' : '全部';
    if (!confirm(`确认清理${scope}预测及其评分？不会删除费用记录。`)) return;
    try {
      const qs = marketId ? '?' + new URLSearchParams({market_id: marketId}) : '';
      const r = await api('/api/predictions' + qs, { method: 'DELETE', mutate: true });
      toast(`已清理预测记录 ${r.deleted ?? 0} 条`);
      if (r.deleted) {
        scanViewVersion++;
        renderScanResult(null);
      }
      await Promise.all([loadPredictions(), loadRecommendations(), loadScoreboard()]);
    } catch (e) { toast('清理失败：' + errText(e), true); }
  }
  $('btnClearPredictions').addEventListener('click', () => clearPredictions());
  $('btnClearMarketPredictions').addEventListener('click', async () => {
    const g = predGroupsByKey[$('predMarket').value];
    const subId = $('predSubMarket') ? $('predSubMarket').value : '';
    const ids = subId ? [subId] : ((g && g.markets) || []).map(m => m && m.id).filter(Boolean);
    if (!ids.length) return toast('请先选择要清理的盘口', true);
    if (ids.length === 1) return clearPredictions(ids[0]);
    if (!confirm(`确认清理所选主盘口下 ${ids.length} 个子盘口的预测及其评分？不会删除费用记录。`)) return;
    try {
      let total = 0;
      for (const mid of ids) {
        const r = await api('/api/predictions?' + new URLSearchParams({ market_id: mid }), { method: 'DELETE', mutate: true });
        total += r.deleted || 0;
      }
      toast(`已清理 ${ids.length} 个子盘口的预测记录 ${total} 条`);
      if (total) {
        scanViewVersion++;
        renderScanResult(null);
      }
      await Promise.all([loadPredictions(), loadRecommendations(), loadScoreboard()]);
    } catch (e) { toast('清理失败：' + errText(e), true); }
  });
  $('btnClearSmart').addEventListener('click', async () => {
    if (!confirm('确认清空全部聪明钱钱包画像、成交、持仓与信号？')) return;
    try {
      const r = await api('/api/smart-money', { method: 'DELETE', mutate: true });
      toast(`已清空钱包研究数据（钱包 ${r.wallets ?? 0}、成交 ${r.trades ?? 0}、信号 ${r.signals ?? 0}）`);
      resetSmartDetail();
      await Promise.all([loadSmartWallets(), loadSmartReference()]);
    } catch (e) { toast('清空失败：' + errText(e), true); }
  });
  $('btnSmDiscover').addEventListener('click', () => {
    const cid = $('smMarket').value;
    if (!cid) return toast('请先选择市场', true);
    smRefresh({ condition_id: cid, discover_limit: 50, refresh_found: true });
  });
  $('btnSmRefresh').addEventListener('click', () => {
    const w = $('smWallet').value.trim();
    if (!w) return toast('请输入钱包地址', true);
    smRefresh({ wallets: [w] });
  });
  $('btnSmReload').addEventListener('click', loadSmartWallets);
  $('btnAiReload').addEventListener('click', loadAiTrading);
  $('btnAiAuthorize').addEventListener('click', async () => {
    const budget = $('aiBudget').value.trim(), maxLoss = $('aiMaxLoss').value.trim(), days = parseInt($('aiDays').value, 10);
    if (!confirm(`确认授权 AI 模拟交易？\n预算 $${budget}，已实现亏损达到 $${maxLoss} 后停止开新仓，期限 ${days} 天。\n这不是最大亏损保证。仅限模拟盘，不动真钱或手动持仓。`)) return;
    toast('正在创建 AI 模拟交易授权…');
    const d = await aiTradingPost('/api/ai-trading/authorize', { budget_cap: budget, max_loss_cap: maxLoss, days });
    if (d) toast('AI 模拟交易已授权');
  });
  $('btnAiRun').addEventListener('click', async () => {
    toast('正在筛选热门盘口、检查退出，并让 AI 给出 YES / NO 判断…');
    const d = await aiTradingPost('/api/ai-trading/run', {});
    if (!d) return;
    const c = d.last_cycle || {};
    const filtered = Object.values(c.screened_out || {}).reduce((total, count) => total + count, 0);
    toast(`本轮给出 ${fmt(c.plans || 0)} 个判断：模拟买入 ${fmt(c.entries || 0)} 笔、模型不建议买 ${fmt(c.no_trade || 0)} 个；盘口初筛跳过 ${filtered} 个。退出检查：${aiExitSummary(c.exits)}` + (c.skipped ? `（跳过：${c.skipped}）` : ''));
  });
  $('btnAiExits').addEventListener('click', async () => {
    toast('正在检查止盈 / 止损 / 到期退出…');
    const d = await aiTradingPost('/api/ai-trading/exits', {});
    if (d) toast(`退出检查完成：${aiExitSummary(d.exits)}`);
  });
  $('btnAiPause').addEventListener('click', async () => {
    const d = await aiTradingPost('/api/ai-trading/pause', {});
    if (d) toast('已暂停 AI 新开仓（已有持仓仍按规则退出）');
  });
  $('btnAiResume').addEventListener('click', async () => {
    const d = await aiTradingPost('/api/ai-trading/resume', {});
    if (d) toast('已恢复 AI 开新仓');
  });
  $('smOnlyStrong').addEventListener('change', () => {
    smartRefOnlyStrong = !!$('smOnlyStrong').checked;
    renderSmartReference();
  });
  $('btnSmRefRefresh').addEventListener('click', async () => {
    try {
      if (!smartRefAddrs.length) await loadSmartReference();
      const total = smartRefAddrs.length;
      if (!total) return toast('没有参考钱包可刷新', true);
      let okN = 0;
      const errs = [];
      for (let i = 0; i < total; i++) {
        toast(`正在刷新参考钱包 ${i + 1}/${total}（抓取最新成交与持仓，单个约需数十秒）…`);
        try {
          const res = await api('/api/smart-money/reference/refresh',
            { method: 'POST', body: { address: smartRefAddrs[i] }, mutate: true });
          okN += (res.refreshed || []).length;
          errs.push(...(res.errors || []));
        } catch (e) { errs.push({ name: smartRefAddrs[i].slice(0, 8), error: errText(e) }); }
        await loadSmartReference();
      }
      toast(`参考钱包已刷新 ${okN} 个` + (errs.length ? `；失败 ${errs.length} 个：${errs[0].name}（${errs[0].error}）` : ''));
      await loadSmartWallets();
    } catch (e) { toast('刷新参考钱包失败：' + errText(e), true); }
  });
  $('btnSmConsensus').addEventListener('click', async () => {
    try {
      const res = await api('/api/smart-money/consensus/run', { method: 'POST', body: {}, mutate: true });
      toast(`共识运行完成：命中 ${res.length} 组` + (res.length ? '；' + res.map(r => `${r.side}×${r.wallets} 钱包`).join('，') : ''));
    } catch (e) { toast('共识运行失败：' + errText(e), true); }
  });
  $('btnClearSmBacktest').addEventListener('click', () => {
    smartBacktestVersion++;
    $('smBacktestOut').textContent = '';
  });
  $('btnSmBacktest').addEventListener('click', async () => {
    if (!currentSmartWallet) return;
    const version = ++smartBacktestVersion;
    try {
      const res = await api('/api/smart-money/' + encodeURIComponent(currentSmartWallet) + '/follow-backtest',
        { method: 'POST', body: {}, mutate: true });
      if (version !== smartBacktestVersion) return;
      $('smBacktestOut').textContent = `样本 ${res.samples}，净收益 ${usd(res.net_pnl)}，总 ROI ${ratioPct(res.roi)}，胜率 ${ratioPct(res.win_rate)}，最大回撤 ${ratioPct(res.max_drawdown_pct)}，立即跟单对比 ${usd(res.hold_net_pnl)}（延迟 ${(res.assumptions || {}).delay_sec} 秒）`;
    } catch (e) {
      if (version === smartBacktestVersion) toast('跟单回测失败：' + errText(e), true);
    }
  });
  $('btnRunPrediction').addEventListener('click', runPrediction);
  $('btnScoreRefresh').addEventListener('click', async () => {
    try {
      toast('正在补查预测市场的结算状态并评分…');
      const r = await api('/api/scoreboard/score', { method: 'POST', body: {}, mutate: true });
      const ref = r.refreshed || {};
      toast(`评分完成：检查市场 ${ref.checked || 0} 个、新结算 ${ref.resolved || 0} 个、本次评分 ${r.scored} 条、作废 ${r.void} 条、仍待结算 ${r.pending} 条`);
      await loadPredictions();
      await loadScoreboard();
    } catch (e) { toast('评分失败：' + errText(e), true); }
  });
  $('btnRefreshPredictions').addEventListener('click', async () => {
    await Promise.all([populatePredMarkets(), loadPredictions(), loadRecommendations(), loadScoreboard(), loadPredBudget()]);
    toast('预测、盘口下拉列表与记分板已刷新');
  });
  if ($('predMarket')) $('predMarket').addEventListener('change', () => {
    predLastGroupKey = $('predMarket').value;
    populatePredSubMarkets(predLastGroupKey, null);
  });
  $('tokenInput').value = state.token;
  $('saveTokenBtn').addEventListener('click', () => {
    state.token = $('tokenInput').value.trim();
    sessionStorage.setItem('pm_token', state.token);
    toast('访问口令已保存在本标签页');
  });
  $('btnRefreshAll').addEventListener('click', async () => {
    toast('正在刷新数据…');
    const ok = await refreshAll();
    if (ok) toast(`数据已刷新（${localClockText()}）`);
  });
  $('btnPositionCheck').addEventListener('click', () => runPositionCheck());
  $('btnRefreshLive').addEventListener('click', async () => {
    toast('正在从 Polymarket 同步真实余额与持仓…');
    const result = await loadLiveWallet(true);
    if (result === 'FRESH') toast('真实账户已刷新');
    else if (result === 'STALE') toast('刷新失败，当前显示上次成功同步的数据', true);
    else if (result === 'PARTIAL') toast('部分账户数据刷新失败，请查看同步提示', true);
    else if (result === 'UNAVAILABLE') toast('真实账户未同步，请查看账户状态', true);
  });
  $('btnUnlockLive').addEventListener('click', async () => {
    if (!confirm('确认开启手动真实交易？\n会先与 Polymarket 对账真实余额和持仓，通过后可在市场详情里手动下真实订单；每笔订单仍会再次确认。')) return;
    const btn = $('btnUnlockLive');
    btn.disabled = true; btn.textContent = '正在对账解锁…';
    try {
      toast('正在同步真实余额/持仓并对账…');
      await mutate('/api/mode/unlock-live', { scope: 'MANUAL', confirm: true });
      toast('真实交易已开启：打开市场详情即可下单');
      await refreshHealth();
      await loadLiveWallet(true);
      await loadOrders();
    } catch (e) { toast('开启失败：' + errText(e), true); await refreshHealth(); }
    finally { btn.disabled = false; btn.textContent = '开启手动真实交易'; }
  });
  $('btnReconcile').addEventListener('click', async () => {
    const btn = $('btnReconcile');
    btn.disabled = true;
    try {
      toast('正在对账…');
      const r = await mutate('/api/reconcile/run', {});
      const mismatches = (r.mismatches || []).map(m => m.type).join('、');
      toast(r.status === 'OK' ? '对账正常' : '对账不一致：' + (mismatches || '未知'), r.status !== 'OK');
      await refreshHealth(); await loadLiveWallet(true); await loadOrders();
    } catch (e) { toast('对账失败：' + errText(e), true); await refreshHealth(); }
    finally { btn.disabled = false; }
  });
  $('btnLock').addEventListener('click', async () => {
    if (!confirm('确认锁定真实交易？\n将切回只读模式并隐藏下单区；已有真实挂单不会自动撤销，如需撤单请到「订单」页操作。')) return;
    const btn = $('btnLock');
    btn.disabled = true;
    try {
      await mutate('/api/mode/lock');
      toast('已锁定真实交易（切回只读；已有挂单未撤销）');
      await refreshAll();
    } catch (e) { toast(errText(e), true); }
    finally { btn.disabled = false; }
  });
  $('btnKillOn').addEventListener('click', async () => {
    const btn = $('btnKillOn');
    if (btn.disabled) return;
    const reason = prompt('冻结原因（会写入审计）', '手动冻结');
    if (reason === null) return;
    btn.disabled = true;
    try {
      await mutate('/api/kill-switch', { engaged: true, reason });
      toast('总开关已冻结：新下单与下单预览会被拦截（已有挂单不会自动撤销）');
      await refreshAll();
    } catch (e) { toast(errText(e), true); btn.disabled = false; }
  });
  $('btnKillOff').addEventListener('click', async () => {
    const btn = $('btnKillOff');
    if (btn.disabled) return;
    if (!confirm('确认解除总开关冻结？解除后（在真实交易已解锁时）可以继续下单。')) return;
    btn.disabled = true;
    try {
      await mutate('/api/kill-switch', { engaged: false });
      toast('已解除总开关冻结');
      await refreshAll();
    } catch (e) { toast(errText(e), true); btn.disabled = false; }
  });
  $('btnSearchMarket').addEventListener('click', () => loadMarkets(false));
  const marketNewOnlyBox = $('marketNewOnly');
  if (marketNewOnlyBox) marketNewOnlyBox.addEventListener('change', () => loadMarkets(false));
  $('btnSearchRemote').addEventListener('click', async () => {
    const q = $('marketQuery').value.trim();
    if (!q) return toast('请先输入关键词，再点在线搜索', true);
    try {
      toast('正在 Polymarket 全站搜索并入库…');
      const r = await api('/api/markets/search_remote?q=' + encodeURIComponent(q) + '&limit=30');
      await loadMarkets(false);
      toast(`在线搜索完成：入库 ${r.upserted} 个市场，已在下方列表显示（点市场行查看详情 / AI 分析）`);
    } catch (e) { toast('在线搜索失败：' + errText(e), true); }
  });
  $('btnRefreshMarket').addEventListener('click', async () => {
    toast('正在从 Polymarket 拉取市场…');
    if (!await loadMarkets(true)) return;
    try {
      toast('正在把英文标题翻译为中文…');
      const st = await api('/api/markets/translate', { method: 'POST', body: {}, mutate: true });
      await loadMarkets(false);
      toast(`市场已刷新，已翻译 ${st.translated} 个标题` + (st.error ? `（部分失败：${st.error}）` : ''));
    } catch (e) {
      await loadMarkets(false);
      toast('市场已刷新，但翻译失败：' + errText(e), true);
    }
  });
  $('btnTranslate').addEventListener('click', async () => {
    try {
      let total = 0, remaining = null, lastErr = null;
      for (let i = 0; i < 10; i++) {
        toast(`正在翻译英文标题…（第 ${i + 1} 批）`);
        const st = await api('/api/markets/translate', { method: 'POST', body: {}, mutate: true });
        total += st.translated || 0;
        remaining = st.remaining;
        if (st.error) { lastErr = st.error; break; }
        if (st.remaining === 0 || (st.translated || 0) === 0) break;
      }
      await loadMarkets(false);
      toast(`翻译完成：本次共翻译 ${total} 个，剩余未翻译 ${remaining === null ? '—' : remaining} 个` + (lastErr ? `（错误：${lastErr}）` : ''));
    } catch (e) { toast('翻译失败：' + errText(e), true); }
  });
  $('btnPreview').addEventListener('click', () => previewOrder());
  $('btnLiveSizing').addEventListener('click', () => previewOrder(true));
  $('btnClosePreview').addEventListener('click', clearPreview);
  $('btnCloseDetail').addEventListener('click', closeDetail);
  $('btnGoPredict').addEventListener('click', async () => {
    if (!state.market) return;
    const enter = await openPredictTabFor(state.market, $('ordToken').value);
    if (enter) window.scrollTo({ top: 0, behavior: 'smooth' });
  });
  $('btnStopAiAnalysis').addEventListener('click', () => {
    if (!aiAnalysisState.running) return;
    aiAnalysisState.cancel = true;
    $('aiAnalysisText').textContent = $('aiAnalysisText').textContent + '（正在停止，当前请求返回后结束）';
  });
  $('btnCloseAiAnalysis').addEventListener('click', hideAiAnalysisStatus);
  $('marketAutoRefresh').addEventListener('change', () => {
    const on = $('marketAutoRefresh').checked !== false;
    try { if (typeof localStorage !== 'undefined') localStorage.setItem('pm_market_auto_refresh', on ? '1' : '0'); } catch (e) { /* ignore */ }
    if (on) marketAutoRefreshTick(true);
  });
  $('btnReturnMarket').addEventListener('click', async () => {
    if (!returnMarket) return;
    const { id, token, query } = returnMarket;
    activateTab('trade');
    if ($('marketQuery').value !== query) {
      $('marketQuery').value = query;
      await loadMarkets(false);
    }
    if (!$('tab-trade').classList.contains('active')) return;
    if (state.market?.id === id && $('ordToken').value === token) {
      $('marketDetail').scrollIntoView({ block: 'nearest' });
    } else {
      await openMarket(id, token);
    }
  });
  $('btnSubmit').addEventListener('click', submitOrder);
  $('btnCancelAll').addEventListener('click', async () => {
    if (!confirm('确认撤销全部挂单？')) return;
    try { await api('/api/orders', { method: 'DELETE', mutate: true }); toast('已全部撤销'); loadOrders(); }
    catch (e) { toast('全部撤销失败：' + errText(e), true); }
  });
  $('btnSaveSettings').addEventListener('click', saveSettings);
  $('ordToken').addEventListener('change', loadSelectedBook);
  for (const id of ['ordPrice', 'ordSize', 'ordExp']) $(id).addEventListener('input', clearPreview);
  if ($('ordPriceMode')) $('ordPriceMode').addEventListener('change', syncOrdPriceMode);
  syncOrdPriceMode();
  for (const id of ['ordSide', 'ordType']) $(id).addEventListener('change', clearPreview);
  try {
    if (typeof localStorage !== 'undefined' && localStorage.getItem('pm_market_auto_refresh') === '0') {
      $('marketAutoRefresh').checked = false;
    }
  } catch (e) { /* ignore */ }
  startMarketAutoRefreshScheduler();
}

bind();
refreshAll();
loadSettings();
