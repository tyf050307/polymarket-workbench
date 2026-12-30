const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

const source = fs.readFileSync(path.join(__dirname, '../app/web/app.js'), 'utf8')
  .replace(/\nbind\(\);\r?\nrefreshAll\(\);\r?\nloadSettings\(\);\s*$/, '\nbind();');

function panel() {
  const nodes = new Map();
  const pending = new Map();
  const requests = [];
  const orderCalls = [];
  const confirmations = [];
  const confirmAnswers = [];
  const rejectRequest = url => pending.get(url)?.reject(new TypeError('offline'));
  const evaluate = expression => vm.runInContext(expression, context);
  function el(id) {
    if (!nodes.has(id)) {
      const classes = new Set(['marketDetail', 'previewWrap'].includes(id) ? ['hidden'] : []);
      const events = new Map();
      nodes.set(id, {
        value: id === 'ordSize' ? '5' : (id === 'ordPriceMode' ? 'LIMIT' : ''),
        get textContent() { return this.text || ''; },
        set textContent(value) { this.text = value; this.html = value; },
        get innerHTML() { return this.html || ''; },
        set innerHTML(value) {
          this.html = value;
          if (id === 'ordToken') this.value = value.match(/<option value="([^"]+)"/)?.[1] || '';
        },
        classList: { add: c => classes.add(c), remove: c => classes.delete(c), contains: c => classes.has(c) },
        appendChild(node) { node.parentElement = this; },
        scrollIntoView() {}, querySelectorAll: () => [],
        addEventListener(type, fn) { events.set(type, fn); },
        fire: type => events.get(type)?.(),
      });
    }
    return nodes.get(id);
  }
  el('detailHolder').parentElement = el('listCard');
  el('detailHolder').appendChild(el('marketDetail'));
  const context = vm.createContext({
    document: { getElementById: el, querySelectorAll: () => [], querySelector: el },
    window: { scrollTo() {} },
    location: { hash: '' }, sessionStorage: { getItem: () => '' }, URLSearchParams,
    confirm: message => { confirmations.push(message); return confirmAnswers.shift() ?? true; },
    fetch: (url, options) => new Promise((resolve, reject) => {
      requests.push({url, options: options || {}});
      if (url === '/api/orders') orderCalls.push(JSON.parse(options.body));
      pending.set(url, {resolve, reject});
    }),
    setTimeout: () => 1, clearTimeout() {},
  });
  vm.runInContext(source, context);
  function reply(url, data, ok = true) {
    const resolve = pending.get(url)?.resolve;
    assert.ok(resolve, `没有发送请求：${url}`);
    pending.delete(url);
    resolve({ ok, status: ok ? 200 : 503, json: async () => ok ? { data } : { error: { message: '测试网络异常' } } });
  }
  function detachReply(url) {
    const {resolve} = pending.get(url);
    pending.delete(url);
    return data => resolve({ok: true, status: 200, json: async () => ({data})});
  }
  const tick = () => new Promise(setImmediate);
  const detail = id => reply(`/api/markets/${id}`, {
    id, question: `市场 ${id}`, tokens: [{ token_id: `${id}1`, outcome: 'YES' }, { token_id: `${id}2`, outcome: 'NO' }],
  });
  const quote = (id, ask, token = `${id}1`) => reply(`/api/markets/${id}/book?token_id=${token}`, { best_ask: ask });
  const open = id => evaluate(`openMarket(${JSON.stringify(id)})`);
  async function start(id) {
    const request = open(id);
    detail(id);
    await tick();
    return { request };
  }
  async function show(id, ask) {
    const { request } = await start(id);
    quote(id, ask);
    await request;
  }
  const hasPending = url => pending.has(url);
  return { el, evaluate, open, detail, reply, quote, start, show, tick, requests, hasPending, orderCalls, confirmations, confirmAnswers, rejectRequest, detachReply };
}

test('AI 仓位卡解释 0 股且不会把模拟股数带到交易页', () => {
  const p = panel();
  p.evaluate(`renderAiJudgments([{market_id:'m',size:'9',status:'REJECTED',judgment:{favored_outcome:'NO'},
    sizing:{qty:'0',cost_usd:'0',max_loss_usd:'0',budget_usd:'1',min_qty:'5',min_order_cost_usd:'2.80',reason:'BELOW_MIN_ORDER_SIZE'}}])`);
  const html = p.el('aiJudgmentList').innerHTML;
  assert.match(html, /0(?:\.0+)? 股/);
  assert.match(html, /最低.*2\.8/);
  assert.doesNotMatch(html, /data-ai-jump-size/);
});

test('分页默认 30 条，清理后自动回到有效页', () => {
  const p = panel();
  const window = p.evaluate('pageWindow(61, 1)');
  assert.equal(window.start, 30);
  assert.equal(window.end, 60);
  assert.equal(window.pages, 3);
  assert.equal(p.evaluate('pageWindow(12, 2).page'), 0);
});

test('交易跳转换盘口时不沿用旧股数（回到默认 5 股），缺 token 时仍按 NO 选择', async () => {
  const p = panel();
  p.el('ordSize').value = '90';
  const jump = p.evaluate("jumpToTrade('A', null, 'NO')");
  p.detail('A');
  await p.tick();
  assert.equal(p.el('ordToken').value, 'A2');
  assert.equal(p.el('ordSize').value, '5');
  p.quote('A', '0.60', 'A2');
  await jump;
});

test('清空扫描后，迟到的缓存响应不会恢复旧结果', async () => {
  const p = panel();
  p.el('#scanReviewableTable tbody').innerHTML = '旧扫描结果';
  const read = p.evaluate('loadScan()');
  const replyOld = p.detachReply('/api/scan');
  const clear = p.el('btnClearScan').fire('click');
  p.reply('/api/scan', {deleted: 1});
  await clear;
  replyOld({evaluated_markets: 1, generated_at: '2026-12-20T10:00:00Z'});
  await read;
  assert.match(p.el('scanMeta').textContent, /暂无缓存/);
  assert.equal(p.el('#scanReviewableTable tbody').innerHTML, '');
});

test('交易跳转为不在默认列表的市场补上预测选项', async () => {
  const p = panel();
  await p.show('B', '0.27');
  const jump = p.el('btnGoPredict').fire('click');
  p.reply('/api/market-groups?limit=100', [{ group_key: 'market:A', event_id: 'eA', title: '市场 A', is_group: false,
    hot_market: { id: 'A', question: '市场 A' }, markets: [{ id: 'A', question: '市场 A' }] }]);
  await jump;
  assert.match(p.el('predMarket').innerHTML, /市场 A/);
  assert.match(p.el('predMarket').innerHTML, /<option value="market:B">市场 B<\/option>/);
  assert.equal(p.el('predMarket').value, 'market:B');
  assert.match(p.el('predSubMarket').innerHTML, /<option value="">全部判断（1 个子盘口）<\/option>/);
  assert.match(p.el('predSubMarket').innerHTML, /<option value="B">市场 B<\/option>/);
  assert.equal(p.el('predSubMarket').value, 'B');
});

test('晚到的钱包 A 不覆盖后选的钱包 B', async () => {
  const p = panel();
  const old = p.evaluate('openSmartWallet("A")');
  const latest = p.evaluate('openSmartWallet("B")');
  p.reply('/api/smart-money/B', {});
  await latest;
  p.reply('/api/smart-money/A', {});
  await old;
  assert.equal(p.el('smDetailTitle').textContent, '钱包 B');
});

test('手动刷新余额 HTTP 失败时不报成功', async () => {
  const p = panel();
  const refresh = p.el('btnRefreshLive').fire('click');
  p.reply('/api/account/live?refresh=true', null, false);
  await refresh;
  assert.match(p.el('toast').textContent, /失败/);
});

test('手动刷新余额返回历史快照时提示未刷新', async () => {
  const p = panel();
  const refresh = p.el('btnRefreshLive').fire('click');
  p.reply('/api/account/live?refresh=true', {available: true, stale: true, errors: ['余额接口超时']});
  await refresh;
  assert.match(p.el('toast').textContent, /上次成功同步/);
});

test('可赎回持仓提供外部页面链接', async () => {
  const p = panel();
  const refresh = p.evaluate('loadLiveWallet()');
  p.reply('/api/account/live', {available: true, positions: [{redeemable: true}]});
  await refresh;
  assert.match(p.el('#livePositionTable tbody').innerHTML, /<a [^>]*href="https:\/\/polymarket\.com\/portfolio"[^>]*>去 Polymarket 网页赎回<\/a>/);
});

test('第一笔提交等待响应时不再发送第二笔', async () => {
  const p = panel();
  await p.show('A', '0.131');
  p.el('ordPrice').value = '0.131';
  p.el('ordSize').value = '5';
  p.evaluate('refreshAll = async () => {}');
  const first = p.evaluate('submitOrder()');
  const second = p.evaluate('submitOrder()');
  assert.equal(p.orderCalls.length, 1);
  assert.equal(p.el('btnSubmit').disabled, true);
  p.reply('/api/orders', {id: 'mock-order', status: 'OPEN'});
  await Promise.all([first, second]);
  assert.equal(p.el('btnSubmit').disabled, false);
});

test('网络断开后提示先查订单，再允许手动确认新单', async () => {
  const p = panel();
  await p.show('A', '0.131');
  p.el('ordPrice').value = '0.131';
  const first = p.evaluate('submitOrder()');
  p.rejectRequest('/api/orders');
  await first;
  assert.match(p.el('toast').textContent, /结果未知.*对账/);
  p.confirmAnswers.push(false);
  await p.evaluate('submitOrder()');
  assert.match(p.confirmations.at(-1), /结果未知.*对账/);
  assert.equal(p.orderCalls.length, 1);
});

test('后端返回 UNKNOWN 时不显示提交成功', async () => {
  const p = panel();
  await p.show('A', '0.131');
  p.el('ordPrice').value = '0.131';
  p.evaluate('refreshAll = async () => {}');
  const first = p.evaluate('submitOrder()');
  p.reply('/api/orders', {id: 'mock-order', status: 'UNKNOWN'});
  await first;
  assert.match(p.el('toast').textContent, /结果未知.*对账/);
});

test('历史盘口显示来源和时间而不自动填价', async () => {
  const p = panel();
  const { request } = await p.start('A');
  p.reply('/api/markets/A/book?token_id=A1', {best_bid: '0.12', best_ask: '0.131', source: 'SNAPSHOT', ts_ms: Date.UTC(2026, 11, 19, 0, 0)});
  await request;
  assert.equal(p.el('ordPrice').value, '');
  assert.match(p.el('bookBox').innerHTML, /历史快照/);
  assert.match(p.el('bookBox').innerHTML, /08:00:00/);
});

test('金额与数字显示默认保留合适精度', () => {
  const p = panel();
  assert.equal(p.evaluate('usd("10.00000000")'), '$10.00');
  assert.equal(p.evaluate('usd("0.655")'), '$0.66');
  assert.equal(p.evaluate('usd("-1.2")'), '-$1.20');
  assert.equal(p.evaluate('shares("5.00000000")'), '5');
  assert.equal(p.evaluate('shares("12.345")'), '12.35');
  assert.equal(p.evaluate('cents("0.131")'), '13.1¢');
  assert.equal(p.evaluate('cents("0.5")'), '50¢');
  assert.equal(p.evaluate('usdFine("0.00123456")'), '$0.0012');
  assert.equal(p.evaluate('fmtNum("0.12345678", 2)'), '0.12');
  assert.equal(p.evaluate('ratioPct("0.456789")'), '45.68%');
});

test('不再自动填价：价格留空时按市价单，持仓股数仍向下取 2 位', async () => {
  const p = panel();
  p.el('ordSide').value = 'SELL';
  const { request } = await p.start('A');
  p.reply('/api/markets/A/book?token_id=A1', { best_bid: '0.33', best_ask: '0.35' });
  await request;
  assert.equal(p.el('ordPrice').value, '');
  assert.equal(p.evaluate('orderBody().market_order'), false);
  p.el('ordPriceMode').value = 'MARKET';
  assert.equal(p.evaluate('orderBody().market_order'), true);
  assert.equal(p.evaluate('orderBody().price'), '');
  assert.equal(p.evaluate('orderShares("11.3333")'), '11.33');
  assert.equal(p.evaluate('orderShares("5")'), '5');
});

test('手动填写的限价保持原始精度且不当作市价单', async () => {
  const p = panel();
  await p.show('A', '0.131');
  assert.equal(p.el('ordPrice').value, '');
  p.el('ordPriceMode').value = 'LIMIT';
  p.el('ordPrice').value = '0.131';
  assert.equal(p.evaluate('orderBody().price'), '0.131');
  assert.equal(p.evaluate('orderBody().market_order'), false);
});

test('晚到的旧市场盘口不覆盖当前报价', async () => {
  const p = panel();
  const { request } = await p.start('A');
  await p.show('B', '0.27');
  p.quote('A', '0.88');
  await request;
  assert.equal(p.el('detailTitle').textContent, '市场 B');
  assert.equal(p.el('ordPrice').value, '');
  assert.match(p.el('bookBox').innerHTML, /27¢/);
});

test('晚到的旧市场详情不重新打开旧市场', async () => {
  const p = panel();
  const request = p.open('A');
  await p.show('B', '0.27');
  p.detail('A');
  await p.tick();
  assert.equal(p.el('detailTitle').textContent, '市场 B');
  await request;
});

test('切换结果立即移除旧报价并忽略晚到响应', async () => {
  const p = panel();
  await p.show('A', '0.27');
  p.el('ordToken').value = 'A2';
  const first = p.el('ordToken').fire('change');
  assert.equal(p.el('ordPrice').value, '');
  assert.doesNotMatch(p.el('bookBox').innerHTML, /27¢/);
  p.el('ordToken').value = 'A1';
  const second = p.el('ordToken').fire('change');
  p.quote('A', '0.35');
  await second;
  p.quote('A', '0.72', 'A2');
  await first;
  assert.equal(p.el('ordPrice').value, '');
  assert.match(p.el('bookBox').innerHTML, /35¢/);
});

test('收起面板后晚到的盘口不填价', async () => {
  const p = panel();
  const { request } = await p.start('A');
  p.evaluate('closeDetail()');
  p.quote('A', '0.27');
  await request;
  assert.equal(p.el('ordPrice').value, '');
  assert.ok(p.el('marketDetail').classList.contains('hidden'));
});

test('列表重载后晚到的详情不打开面板', async () => {
  const p = panel();
  const request = p.open('A');
  const listing = p.evaluate('loadMarkets()');
  p.reply('/api/market-groups?limit=50', []);
  await listing;
  p.detail('A');
  await p.tick();
  assert.ok(p.el('marketDetail').classList.contains('hidden'));
  await request;
});

test('没有卖价时留空而不是填入默认价格', async () => {
  const p = panel();
  await p.show('A', null);
  assert.equal(p.el('ordPrice').value, '');
});

test('盘口请求失败时不保留上一个市场的报价', async () => {
  const p = panel();
  await p.show('A', '0.27');
  const { request } = await p.start('B');
  p.reply('/api/markets/B/book?token_id=B1', null, false);
  await request;
  assert.equal(p.el('ordPrice').value, '');
  assert.doesNotMatch(p.el('bookBox').innerHTML, /27¢/);
  assert.match(p.el('bookBox').innerHTML, /盘口不可用/);
});

test('盘口响应不覆盖等待期间手动填写的价格', async () => {
  const p = panel();
  const { request } = await p.start('A');
  p.el('ordPrice').value = '0.19';
  p.quote('A', '0.27');
  await request;
  assert.equal(p.el('ordPrice').value, '0.19');
});

test('切换结果后旧预览响应不显示', async () => {
  const p = panel();
  await p.show('A', '0.27');
  p.el('ordPrice').value = '0.27';
  const preview = p.evaluate('previewOrder()');
  p.el('ordToken').value = 'A2';
  const book = p.el('ordToken').fire('change');
  p.quote('A', '0.72', 'A2');
  await book;
  p.reply('/api/orders/preview', { risk_passed: true });
  await preview;
  assert.ok(p.el('previewWrap').classList.contains('hidden'));
});

test('旧搜索迟到不覆盖新列表或关闭新详情', async () => {
  const p = panel();
  p.el('marketQuery').value = 'A';
  const old = p.evaluate('loadMarkets()');
  p.el('marketQuery').value = 'B';
  const latest = p.evaluate('loadMarkets()');
  p.reply('/api/market-groups?limit=50&q=B', [{id: 'B', question: '搜索 B'}]);
  await latest;
  await p.show('B', '0.27');
  p.reply('/api/market-groups?limit=50&q=A', [{id: 'A', question: '搜索 A'}]);
  await old;
  assert.match(p.el('marketList').innerHTML, /搜索 B/);
  assert.equal(p.el('ordPrice').value, '');
});

test('修改股数后丢弃未返回的旧预览', async () => {
  const p = panel();
  await p.show('A', '0.27');
  p.el('ordPrice').value = '0.27';
  p.el('ordSize').value = '5';
  const preview = p.evaluate('previewOrder()');
  p.el('ordSize').value = '50';
  p.el('ordSize').fire('input');
  p.reply('/api/orders/preview', {risk_passed: true});
  await preview;
  assert.ok(p.el('previewWrap').classList.contains('hidden'));
});

test('远程刷新失败时停止后续流程并保留错误提示', async () => {
  const p = panel();
  const refresh = p.el('btnRefreshMarket').fire('click');
  p.reply('/api/market-groups?limit=50&refresh=true', null, false);
  const finished = await Promise.race([refresh.then(() => true), p.tick().then(() => false)]);
  assert.equal(finished, true);
  assert.match(p.el('toast').textContent, /市场加载失败/);
});

test('扫描结果行保留 YES/NO、原因与去预测入口', () => {
  const p = panel();
  const item = {
    status: 'WATCH', failed_filters: ['NO_MODEL_PROBABILITY'],
    reasons: [{ code: 'NO_MODEL_PROBABILITY', label: '缺少模型预测' }],
    next_action: 'PREDICT', total_score: '0', factors: {},
    inputs: {
      market_id: 'M1', token_id: 'T-NO', outcome: 'NO', question: 'Q?', question_zh: '测试市场',
      net_edge: null, buy_depth_shares: '100', sell_depth_shares: '200',
      book_source: 'LIVE', book_ts: null, book_age_sec: null,
      prediction_time: null, end_date_utc: null, model_probability: null,
    },
  };
  const html = p.evaluate('scanRowHtml(' + JSON.stringify(item) + ', ' + JSON.stringify({ reason_labels: { NO_MODEL_PROBABILITY: '缺少模型预测' } }) + ')');
  assert.match(html, /NO（否）/);
  assert.match(html, /data-scan-token="T-NO"/);
  assert.match(html, /data-scan-outcome="NO"/);
  assert.match(html, /去预测/);
  assert.match(html, /缺少模型预测/);
});

test('扫描看盘口跳转选中正确 token', async () => {
  const p = panel();
  p.evaluate("jumpToTrade('A', 'A2', 'NO', 'BUY')");
  p.detail('A');
  await p.tick();
  await p.tick();
  p.quote('A', '0.42', 'A2');
  await p.tick();
  await p.tick();
  assert.equal(p.el('ordToken').value, 'A2');
  assert.equal(p.el('ordPrice').value, '');
});

test('首页只显示主盘口及最热子选项，点击展开全部子选项', async () => {
  const p = panel();
  const listing = p.evaluate('loadMarkets()');
  p.reply('/api/market-groups?limit=50', [
    {group_key: 'event:e1', event_id: 'e1', title: '哪些人工智能公司会在 2028 年之前倒闭？',
      title_original: 'Which AI companies default before 2028?', is_group: true, market_count: 2,
      hot_market: {id: 'a1', question: 'Will OpenAI default?', question_zh: 'OpenAI会违约吗？',
        option_label: 'OpenAI', option_label_zh: 'OpenAI', yes_price: '0.065', category: 'tech', status: 'OPEN'},
      markets: [
        {id: 'a1', question: 'Will OpenAI default?', question_zh: 'OpenAI会违约吗？', option_label: 'OpenAI',
         yes_price: '0.065', category: 'tech', status: 'OPEN'},
        {id: 'a2', question: 'Will Cohere default?', question_zh: 'Cohere会违约吗？', option_label: 'Cohere',
         yes_price: '0.03', category: 'tech', status: 'OPEN'},
      ]},
    {group_key: 'market:s1', event_id: 'e2', title: '单个市场', is_group: false, market_count: 1,
      hot_market: {id: 's1', question: 'Single', question_zh: '单个市场', category: 'economics', status: 'OPEN'},
      markets: [{id: 's1', question: 'Single', question_zh: '单个市场', category: 'economics', status: 'OPEN'}]},
  ]);
  await listing;
  const html = p.el('marketList').innerHTML;
  const idx = (s) => html.indexOf(s);
  assert.ok(idx('哪些人工智能公司会在 2028 年之前倒闭？') >= 0);
  assert.match(html, /最热子选项/);
  const groupHeader = html.slice(idx('data-group-toggle="e1"'), idx('market-group-children'));
  assert.match(groupHeader, /最热子选项参考价 · <b class="hot-opt-name">OpenAI<\/b>/);
  assert.match(groupHeader, /主盘口/);
  assert.doesNotMatch(groupHeader, /group-hot/);
  assert.equal((html.match(/最热子选项/g) || []).length, 1);
  assert.doesNotMatch(groupHeader, /基础费率/);
  assert.match(html.slice(idx('market-group-children')), /子选项列表/);
  assert.match(html, /单一市场/);
  assert.doesNotMatch(groupHeader, /倒闭吗|OpenAI会违约吗/);
  assert.match(html, /OpenAI/);
  assert.match(html, /共 2 个选项/);
  assert.match(html, /展开/);
  assert.match(html, /data-group-toggle="e1"/);
  assert.match(html, /market-group-children/);
  // 子选项仍在展开容器中，顺序保留；单市场直接显示普通行
  assert.ok(idx('data-id="a1"') > 0 && idx('data-id="a1"') < idx('data-id="a2"'));
  assert.ok(idx('data-id="s1"') > 0);
  assert.equal((html.match(/class="market-row/g) || []).length, 3); // a1,a2 子行 + s1 普通行
  assert.match(p.el('marketMeta').textContent, /2 个主盘口/);
});

test('市场列表显示赞成占比，最小价位/股数改为特殊标记并在详情展示', async () => {
  const p = panel();
  const listing = p.evaluate('loadMarkets()');
  p.reply('/api/market-groups?limit=50', [
    {id: 'm1', question: 'Will X?', yes_price: '0.63000000', price_change_24h: '0.05000000', tick_size: '0.01', min_order_size: '5', category: 'politics', status: 'OPEN'},
    {id: 'm2', question: 'Will Y?', yes_price: '0.00250000', price_change_24h: '-0.02', tick_size: '0.001', min_order_size: '15', category: 'politics', status: 'OPEN'},
    {id: 'm3', question: 'Will Z?', yes_price: null, tick_size: '0.01', min_order_size: '5', category: 'politics', status: 'OPEN'},
  ]);
  await listing;
  const html = p.el('marketList').innerHTML;
  assert.match(html, /63%/);
  assert.match(html, /0\.25%/);
  assert.match(html, /vote-bar/);
  assert.match(html, /▲[^<]*5\.0\s*pp/);
  assert.match(html, /▼[^<]*2\.0\s*pp/);
  assert.match(html, /24 小时变动（百分点）/);
  assert.match(html, /YES 报价暂无数据/);
  // 常规最小价位/股数不再逐行写字；特殊档位只用颜色圆点标记（细节在悬停提示与详情里）
  assert.ok(!html.includes('0.01 / 5'));
  assert.match(html, /tick-dot tick-fine/);
  assert.match(html, /title="最小价位 0\.001/);
  assert.match(html, /minq-dot/);
  assert.match(html, /title="最小股数 15 股/);
  assert.equal((html.match(/tick-dot tick-fine/g) || []).length, 1);
  assert.equal((html.match(/minq-dot/g) || []).length, 1);
  assert.ok(!html.includes('价位 0.001</span>'));
  assert.ok(!html.includes('≥15股</span>'));

  const request = p.open('m1');
  p.reply('/api/markets/m1', {
    id: 'm1', question: '市场 m1', tick_size: '0.01', min_order_size: '5',
    tokens: [{token_id: 'm11', outcome: 'YES'}, {token_id: 'm12', outcome: 'NO'}],
  });
  await p.tick();
  p.quote('m1', '0.50');
  await request;
  assert.match(p.el('detailOriginal').textContent, /最小价位 0\.01/);
  assert.match(p.el('detailOriginal').textContent, /最小股数 5/);
});

test('YES 和 NO 参考价分别展示，缺一侧不补算', () => {
  const p = panel();
  const both = p.evaluate(`voteCell({yes_price:'0.635',no_price:'0.39'})`);
  assert.match(both, />63\.5%</);
  assert.match(both, />39%</);
  assert.doesNotMatch(both, /36\.5%/);
  const noOnly = p.evaluate(`voteCell({yes_price:null,no_price:'0.39'})`);
  assert.match(noOnly, /YES 报价暂无数据/);
  assert.match(noOnly, />39%</);
  const yesOnly = p.evaluate(`voteCell({yes_price:'0.635'})`);
  assert.match(yesOnly, /NO 报价暂无数据/);
  assert.doesNotMatch(yesOnly, /36\.5%/);
});

test('开放子选项只展示买 YES 与买 NO，不再展示状态或选择', () => {
  const p = panel();
  const html = p.evaluate(`marketRowHtml({id:'a',status:'OPEN'}, 'child-row', 1)`);
  assert.match(html, /data-child-outcome="YES"[^>]*>买 YES/);
  assert.match(html, /data-child-outcome="NO"[^>]*>买 NO/);
  assert.doesNotMatch(html, /开放交易|>选择</);
  assert.doesNotMatch(p.evaluate(`marketRowHtml({id:'a',status:'CLOSED'}, 'child-row', 1)`), />买 (YES|NO)/);
});

test('买 NO 只打开 NO 盘口并预选买入，不复用卖出方向或提交订单', async () => {
  const p = panel();
  p.el('ordSide').value = 'SELL';
  const request = p.evaluate(`openMarket('a', undefined, 'NO')`);
  p.detail('a');
  await p.tick();
  p.quote('a', '0.41', 'a2');
  await request;
  assert.equal(p.el('ordSide').value, 'BUY');
  assert.equal(p.el('ordToken').value, 'a2');
  assert.equal(p.orderCalls.length, 0);
  assert.equal(p.confirmations.length, 0);
});

test('市场行区分基础费率、明确免费和缺失，不把启用收费但费率为零当作免费', () => {
  const p = panel();
  const row = fields => p.evaluate(`marketRowHtml(${JSON.stringify({id:'f1', question:'Fee market', ...fields})})`);
  assert.match(row({fees_enabled:1, fee_rate:'0.0125'}), /基础费率 1\.25%/);
  assert.match(row({fees_enabled:0, fee_rate:null}), /免交易手续费/);
  for (const fields of [{}, {fees_enabled:1, fee_rate:''}, {fees_enabled:1, fee_rate:'0'}]) {
    assert.match(row(fields), /费率未确认/);
    assert.doesNotMatch(row(fields), /免交易手续费/);
  }
});

test('市场列表表头顺序与每行数据列顺序一致（市场/赞成占比/类别/到期/24h成交量/操作）', () => {
  const html = fs.readFileSync(path.join(__dirname, '../app/web/index.html'), 'utf8');
  const head = html.match(/<div class="market-head">([\s\S]*?)<\/div>\s*<div id="marketList"/);
  assert.ok(head, '未找到 market-head');
  const cols = [...head[1].matchAll(/<div>([\s\S]*?)<\/div>/g)].map(m => m[1].trim());
  assert.deepEqual(cols, ['市场 / 主盘口', '参考价（YES / NO）', '类别', '到期 / 选项数', '24h 成交量', '']);
});

test('主盘口行展示最热子项名称、最早到期与剩余天数、24h 成交量，类别用中文映射', () => {
  const p = panel();
  const soon = new Date(Date.now() + 4.5 * 86400000).toISOString();
  const far = new Date(Date.now() + 40.5 * 86400000).toISOString();
  const group = {
    event_id: 'e9', title: '测试主盘口', is_group: true, market_count: 2, total_volume: '434875.28',
    hot_market: { id: 'h1', question_zh: '热门选项', option_label: '热门A', yes_price: '0.6', no_price: '0.4',
      display_category: 'politics', category: 'politics_elections', status: 'OPEN',
      end_date_utc: far, end_date_beijing: '2028-01-31 12:59 北京时间' },
    markets: [
      { id: 'h1', question_zh: '热门选项', option_label: '热门A', yes_price: '0.6', no_price: '0.4',
        display_category: 'politics', category: 'politics_elections', status: 'OPEN',
        end_date_utc: soon, end_date_beijing: '2027-01-01 12:59 北京时间' },
      { id: 'h2', question_zh: '普通选项', option_label: '普通B', yes_price: '0.4', no_price: '0.6',
        display_category: 'politics', category: 'politics_elections', status: 'OPEN',
        end_date_utc: far, end_date_beijing: '2028-01-31 12:59 北京时间' },
    ],
  };
  const html = p.evaluate(`marketGroupHtml(${JSON.stringify(group)})`);
  assert.match(html, /最热子选项参考价 · <b class="hot-opt-name">热门A<\/b>/);
  assert.match(html, /<div>政治<\/div>/);
  assert.doesNotMatch(html, /politics_elections/);
  assert.match(html, /最早 2027-01-01 12:59（北京）/);
  assert.match(html, /剩 5 天/);
  assert.match(html, /days-left soon/);
  assert.match(html, /\$43\.5万/);
  assert.doesNotMatch(html, /开放交易/);
  // 缺 display_category 时回退手续费分类的中文映射；单市场行同样显示到期/剩余天数/成交量
  const single = p.evaluate(`marketRowHtml(${JSON.stringify({
    id: 's1', question_zh: '单一市场', category: 'zero', status: 'OPEN',
    end_date_utc: far, end_date_beijing: '2028-01-31 12:59 北京时间',
  })}, '', null, false, '12345')`);
  assert.match(single, /其他（零费率）/);
  assert.doesNotMatch(single, />zero</);
  assert.match(single, /\$1\.2万/);
  assert.match(single, /剩 /);
  assert.doesNotMatch(single, /days-left soon/);
  assert.doesNotMatch(single, /开放交易/);
});

test('聪明钱研究展示参考钱包的擅长板块与最近买入', async () => {
  const p = panel();
  const request = p.evaluate('loadSmartReference()');
  p.reply('/api/smart-money/reference', {
    snapshot_date: '2026-12-17', source: '10_SMART_MONEY_REFERENCE.md', note: '仅研究参考',
    not_follow: [{name: 'BotMaker', reason: '高频做市机器人'}],
    wallets: [{
      name: 'MysticFind', address: '0x7cf93583951552553bc0d243a8582a3410ed2798',
      sectors: [{label: '经济/Fed', share: 0.71}, {label: '伊朗地缘', share: 0.18}],
      summary: '稳健型宏观 + 地缘', caution: '利润靠少数大单',
      sample_status: 'DATA_INCOMPLETE', last_synced_at: '2026-12-19T00:00:00.000Z',
      recent_buys: [{
        traded_at: '2026-12-19T01:00:00.000Z', question: 'Will the Fed cut?',
        question_zh: '美联储会降息吗？', option_label: null, outcome: 'YES',
        price: '0.62000000', size: '100.00000000', notional: '62.00000000',
        sector_match: '经济/Fed', category: 'economics',
      }],
      open_positions: [],
    }],
  });
  await request;
  const html = p.el('smRefList').innerHTML;
  assert.match(html, /MysticFind/);
  assert.match(html, /经济\/Fed 71%/);
  assert.match(html, /美联储会降息吗/);
  assert.match(html, /YES/);
  assert.match(html, /擅长/);
  assert.match(html, /62¢|62\.0¢/);
  assert.match(p.el('smBlacklist').innerHTML, /BotMaker/);
  assert.match(p.el('smRefMeta').textContent, /2026-12-17/);
});

test('聪明钱参考面板默认只看擅长板块买入，可切换查看全部', async () => {
  const p = panel();
  const request = p.evaluate('loadSmartReference()');
  p.reply('/api/smart-money/reference', {
    snapshot_date: '2026-12-17', source: 'doc', note: '仅研究参考', not_follow: [],
    wallets: [{
      name: 'seal7', address: '0x2b9dbf4b6e0e11309a9d6d2a09b72f65f652adc0',
      sectors: [{label: '政治/选举', share: 0.6}], summary: '全球选举专精', caution: '别抄加密',
      sample_status: 'DATA_INCOMPLETE', last_synced_at: '2026-12-19T00:00:00.000Z',
      recent_buys: [
        {traded_at: '2026-12-19T02:00:00.000Z', question: 'Will X win election?', question_zh: 'X会赢得选举吗？',
         outcome: 'YES', price: '0.55', size: '10', notional: '5.5', category: 'politics_elections',
         sector_match: '政治/选举'},
        {traded_at: '2026-12-19T01:00:00.000Z', question: 'Will BTC dip?', question_zh: '比特币会跌吗？',
         outcome: 'NO', price: '0.80', size: '10', notional: '8', category: 'crypto_v2',
         sector_match: null},
      ],
      open_positions: [],
    }],
  });
  await request;
  let html = p.el('smRefList').innerHTML;
  assert.match(html, /X会赢得选举吗/);
  assert.ok(!html.includes('比特币会跌吗'));  // 默认隐藏非擅长板块
  assert.match(html, /只看擅长板块/);
  p.evaluate('smartRefOnlyStrong = false; renderSmartReference();');
  html = p.el('smRefList').innerHTML;
  assert.match(html, /比特币会跌吗/);  // 取消勾选后显示全部
});

test('聪明钱页面有外行引导且进阶工具默认折叠', () => {
  const html = fs.readFileSync(path.join(__dirname, '../app/web/index.html'), 'utf8');
  assert.match(html, /class="howto"/);
  assert.match(html, /id="smAdvanced"[^>]*>/);
  const adv = html.match(/<details[^>]*id="smAdvanced"[^>]*>/)[0];
  assert.ok(!/\bopen\b/.test(adv));
  assert.match(html, /id="smOnlyStrong"[^>]*checked/);
});

test('扫描候选行明确只推荐一边：买 NO 并可直接去下单', () => {
  const p = panel();
  const item = {
    status: 'REVIEWABLE', failed_filters: [], reasons: [], next_action: null,
    total_score: '88', factors: {},
    inputs: {
      market_id: 'M1', token_id: 'T-NO', outcome: 'NO', size: '50',
      question: 'Q?', question_zh: '测试市场', category: 'politics',
      p_exec: '0.40000000', net_cost_per_share: '0.40240000', fee_per_share: '0.00240000',
      net_edge: '0.29760000', model_probability: '0.70000000',
      buy_depth_shares: '1000', sell_depth_shares: '1000',
      book_source: 'LIVE', book_ts: '2026-12-19T12:00:00.000Z', book_age_sec: '1',
      prediction_time: '2026-12-19T11:00:00.000Z', end_date_utc: '2027-01-01T00:00:00.000Z',
    },
  };
  const d = {
    market_id: 'M1', status: 'REVIEWABLE', recommendation: '买 NO', outcome: 'NO', item,
    other_sides: [{ outcome: 'YES', status: 'EXCLUDED', failed_filters: ['NET_EDGE_TOO_LOW'],
                    reasons: [{ code: 'NET_EDGE_TOO_LOW', label: '扣费后净优势不足' }], net_edge: '-0.2' }],
    both_reviewable: false, note: null,
  };
  const html = p.evaluate('scanDecisionRowHtml(' + JSON.stringify(d) + ', ' + JSON.stringify({ reason_labels: {}, thresholds: { size: 50 } }) + ')');
  assert.match(html, /买 NO（看好不会发生）/);
  assert.match(html, /40¢/);
  assert.match(html, /\+29\.76 个百分点/);
  assert.match(html, /data-scan-token="T-NO"/);
  assert.match(html, /data-scan-outcome="NO"/);
  assert.match(html, /data-scan-size="50"/);
  assert.match(html, /去下单/);
  assert.match(html, /另一边 YES/);
  assert.match(html, /扣费后净优势不足/);
  assert.ok(!html.includes('买 YES'));
});

test('扫描结果主视图按市场级决策渲染，每市场一条且不出现两边都推荐', () => {
  const p = panel();
  const mkItem = (oc) => ({
    status: 'REVIEWABLE', failed_filters: [], reasons: [], next_action: null, total_score: '80', factors: {},
    inputs: { market_id: 'M1', token_id: 'T-' + oc, outcome: oc, size: '50', question: 'Q?', question_zh: '市场一',
      p_exec: '0.40', net_cost_per_share: '0.4024', fee_per_share: '0.0024', net_edge: '0.30',
      model_probability: oc === 'YES' ? '0.7' : '0.3', buy_depth_shares: '1000', sell_depth_shares: '1000',
      book_source: 'LIVE', book_ts: '2026-12-19T12:00:00.000Z', book_age_sec: '1',
      prediction_time: '2026-12-19T11:00:00.000Z', end_date_utc: '2027-01-01T00:00:00.000Z' },
  });
  const res = {
    generated_at: '2026-12-19T12:00:00.000Z', evaluated_markets: 1, llm_calls: 0,
    scope: { label: '本地市场扫描', selected_markets: 1 }, thresholds: { size: '50' },
    candidate_decisions: [{ market_id: 'M1', status: 'REVIEWABLE', recommendation: '买 YES',
      outcome: 'YES', item: mkItem('YES'),
      other_sides: [{ outcome: 'NO', status: 'EXCLUDED', failed_filters: [], reasons: [], net_edge: '-0.1' }],
      both_reviewable: false, note: null }],
    watch_decisions: [], excluded_decisions: [], reason_counts: {}, reason_labels: {},
    decision_counts: { reviewable: 1, watch: 0, excluded: 0 },
  };
  p.evaluate('renderScanResult(' + JSON.stringify(res) + ')');
  const html = p.el('#scanReviewableTable tbody').innerHTML;
  assert.match(html, /买 YES（看好会发生）/);
  assert.equal((html.match(/data-scan-book="M1"/g) || []).length, 1);
  assert.match(p.el('scanMeta').textContent, /可交易候选 1/);
  assert.ok(!html.includes('买 NO（看好不会发生）</span>'));
});

test('AI 交易页面存在，并渲染预算/持仓/决策记录', () => {
  const html = fs.readFileSync(path.join(__dirname, '../app/web/index.html'), 'utf8');
  assert.match(html, /data-tab="ai"/);
  assert.match(html, /id="tab-ai"/);
  assert.match(html, /id="btnAiAuthorize"/);
  const p = panel();
  const d = {
    account: { id: 'a1', mode: 'PAPER', status: 'ACTIVE', budget_cap: '10.00000000',
      max_loss_cap: '3.00000000', authorized_at: '2026-12-19T12:00:00Z', expires_at: '2026-12-26T12:00:00Z' },
    mode_note: '首版只支持模拟盘（PAPER）',
    scorecard: { available_cash: '8.00', positions_value: '2.5', equity: '10.5', realized_pnl: '0.5',
      unrealized_pnl: '0.1', net_pnl: '0.6', fees_usd: '0.05', gross_pnl_before_fees: '0.65',
      model_calls: 2, model_cost_cny: '0.012', order_fill_count: 2, rejected_count: 1, no_trade_count: 1 },
    positions: [{ market_id: 'm1', question: 'AI 市场', question_original: 'AI market', outcome: 'YES',
      qty: '9.09', avg_cost: '0.50250000', entry_price: '0.50000000', target_price: '0.70000000',
      stop_loss: '0.40000000', deadline_utc: '2026-12-20T12:00:00Z', reason: 'misprice',
      invalidation: 'news', mark_price: '0.55', unrealized_pnl: '0.43' }],
    decisions: [{ id: 'd1', ts: '2026-12-19T12:01:00Z', type: 'GATE_REJECTED', message: '风控/规则拒绝：X',
      details: { reasons: ['TARGET_NET_EDGE_TOO_LOW'] } }],
  };
  p.evaluate('renderAiTrading(' + JSON.stringify(d) + ')');
  assert.match(p.el('aiAccountBox').innerHTML, /模拟盘 PAPER/);
  assert.match(p.el('aiAccountBox').innerHTML, /累计手续费/);
  assert.match(p.el('#aiPosTable tbody').innerHTML, /AI 市场/);
  assert.match(p.el('#aiPosTable tbody').innerHTML, /46¢|50¢/);
  assert.match(p.el('aiDecisionList').innerHTML, /风控拒绝/);
  assert.match(p.el('aiDecisionList').innerHTML, /目标价扣双边费后空间不足/);
});

test('AI 交易区分授权和后台盯仓，并提示旧仓挡住新授权', () => {
  const p = panel();
  p.evaluate(`renderAiTrading({account: {mode: 'PAPER', status: 'ACTIVE'},
    exit_watch: {status: 'DISABLED'}})`);
  assert.match(p.el('aiAccountBox').innerHTML, /已授权.*手动/);
  assert.match(p.el('aiWatchStatus').textContent, /未开启/);
  p.evaluate(`renderAiTrading({account: {mode: 'PAPER', status: 'EXPIRED'}, can_authorize: false,
    prior_open_positions: [{question: '历史市场', outcome: 'YES', qty: '5'}],
    exit_watch: {status: 'ENABLED', interval_sec: 30,
      last_run: {finished_at: '2026-12-20T12:00:00Z', wait_reasons: {INSUFFICIENT_TARGET_DEPTH: 1}}}})`);
  assert.match(p.el('aiWatchStatus').textContent, /够价买盘不足/);
  assert.match(p.el('aiPriorPositions').textContent, /历史市场/);
});

test('手动退出检查不把等待流动性算作成交', () => {
  const p = panel();
  const summary = p.evaluate(`aiExitSummary([{action: 'WAIT', reason: 'INSUFFICIENT_TARGET_DEPTH'},
    {action: 'STOP_LOSS_EXIT'}])`);
  assert.match(summary, /成交 1 笔.*等待 1 笔.*够价买盘不足/);
});

test('热门盘口不买也显示看好方向、概率和反证', () => {
  const p = panel();
  p.evaluate(`renderAiTrading({account: {mode: 'PAPER', status: 'ACTIVE'}, plans: [
    {question: '热门盘口', status: 'NO_TRADE', reason: '主要理由', confidence: 'LOW', judgment: {
      favored_outcome: 'NO', favored_probability: '0.65', entry_reference_price: '0.72',
      trade_reason: '价格偏贵', counter_evidence: '<b>重要反证</b>'}},
    {question: '旧版记录', status: 'NO_TRADE'}]})`);
  const html = p.el('aiJudgmentList').innerHTML;
  assert.match(html, /看好 NO/);
  assert.match(html, /65(?:\.0+)?%/);
  assert.match(html, /72(?:\.0+)?¢/);
  assert.match(html, /不建议买入/);
  assert.match(html, /价格偏贵/);
  assert.match(html, /&lt;b&gt;重要反证&lt;\/b&gt;/);
  assert.doesNotMatch(html, /旧版记录/);
});

test('热门盘口判断区分缓存报价并提供查看盘口跳转', () => {
  const p = panel();
  const plan = {
    id: 'p1', created_at: '2026-12-19T12:00:00Z', market_id: 'M1', question: '测试判断市场',
    status: 'NO_TRADE', confidence: 'MEDIUM', reason: '理由文字', outcome: null,
    favored_outcome: 'NO', trade_token_id: 'T-NO', size: null, reject_reasons: [],
    judgment: { favored_outcome: 'NO', favored_probability: '0.58000000', counter_evidence: '反证文字',
      trade_reason: '价格太贵', entry_reference_price: '0.45000000', entry_reference_source: 'CACHE',
      compared_option_count: 8, live_option_count: 3, prompt_version: 'hot_direction_v3' },
  };
  p.evaluate('renderAiJudgments(' + JSON.stringify([plan]) + ')');
  const html = p.el('aiJudgmentList').innerHTML;
  assert.match(html, /看好 NO/);
  assert.match(html, /<dt>估计概率<\/dt>\s*<dd>58%/);
  assert.equal((html.match(/class="ai-stat"/g) || []).length, 4);
  assert.match(html, /<dt>建议仓位<\/dt>/);
  assert.ok(!html.includes('0.58%'));
  assert.match(html, /data-ai-jump-market="M1"/);
  assert.match(html, /data-ai-jump-token="T-NO"/);
  assert.match(html, /data-ai-jump-outcome="NO"/);
  assert.match(html, /查看 NO 盘口/);
  assert.match(html, /比较 8 个子选项，其中 3 个有实时盘口/);
  assert.match(html, /缓存参考价（非可成交价）/);
  assert.doesNotMatch(html, /去购买 NO/);
});

async function waitPending(p, url, tries = 30) {
  for (let i = 0; i < tries; i++) {
    if (p.hasPending(url)) return;
    await p.tick();
  }
  assert.fail(`等待请求超时：${url}`);
}

const GROUP_FIXTURE = {
  event_id: 'e1', group_key: 'event:e1', title: '谁会赢？', is_group: true, market_count: 2,
  hot_market: { id: 'a1', question_zh: '选项一', option_label: 'A1', yes_price: '0.60', status: 'OPEN' },
  markets: [
    { id: 'a2', question_zh: '选项二', option_label: 'A2', yes_price: '0.20', status: 'OPEN' },
    { id: 'a1', question_zh: '选项一', option_label: 'A1', yes_price: '0.60', status: 'OPEN' },
  ],
};

test('主盘口与子项都有 AI 分析，展开提示保留，新盘口可标记且展开状态可保留', () => {
  const p = panel();
  const html = p.evaluate(`marketGroupHtml(${JSON.stringify(GROUP_FIXTURE)})`);
  assert.match(html, /data-ai-analyze-group="e1"/);
  assert.doesNotMatch(html, /class="[^"]*group-toggle/);
  assert.match(html, /AI 分析/);
  assert.match(html, /点行展开\/收起/);
  assert.match(html, /data-ai-analyze-market="a1"/);
  assert.match(html, /data-ai-analyze-market="a2"/);
  const single = p.evaluate(`marketGroupHtml(${JSON.stringify({
    event_id: 'e2', group_key: 'market:s1', title: '单个市场', is_group: false, market_count: 1,
    hot_market: { id: 's1', question_zh: '单个市场', status: 'OPEN' },
    markets: [{ id: 's1', question_zh: '单个市场', status: 'OPEN' }],
  })})`);
  assert.match(single, /data-ai-analyze-market="s1"/);
  assert.doesNotMatch(single, />选择</);
  const marked = p.evaluate(`marketGroupHtml(${JSON.stringify(GROUP_FIXTURE)}, new Set(['a2']), new Set(['e1']))`);
  assert.match(marked, /class="market-group expanded"/);
  assert.match(marked, /aria-expanded="true"/);
  assert.match(marked, /data-id="a2"[\s\S]*?new-badge/);
  assert.doesNotMatch(marked, /data-id="a1"[\s\S]*?new-badge/);
});

test('定时静默刷新保留展开状态、标出新盘口并更新提示', async () => {
  const p = panel();
  const mk = ids => ({
    event_id: 'e1', group_key: 'event:e1', title: '主盘口', is_group: true, market_count: ids.length,
    hot_market: { id: ids[0], question_zh: '选项 ' + ids[0], status: 'OPEN' },
    markets: ids.map(id => ({ id, question_zh: '选项 ' + id, status: 'OPEN' })),
  });
  const first = p.evaluate('loadMarkets()');
  p.reply('/api/market-groups?limit=50', [mk(['a1', 'a2'])]);
  await first;
  assert.match(p.el('marketList').innerHTML, /data-id="a1"/);
  assert.doesNotMatch(p.el('marketList').innerHTML, /new-badge/);

  const list = p.el('marketList');
  const origQsa = list.querySelectorAll;
  list.querySelectorAll = (sel) => sel === '.market-group.expanded' ? [{ dataset: { group: 'e1' } }] : origQsa(sel);
  const refresh = p.evaluate('silentRefreshMarkets()');
  assert.ok(p.hasPending('/api/market-groups?limit=50&refresh=true'));
  p.reply('/api/market-groups?limit=50&refresh=true', [mk(['a1', 'a2', 'a3'])]);
  assert.equal(await refresh, true);
  list.querySelectorAll = origQsa;

  const html = list.innerHTML;
  assert.match(html, /class="market-group expanded"/);
  assert.match(html, /aria-expanded="true"/);
  assert.match(html, /data-id="a3"/);
  assert.match(html, /data-id="a3"[\s\S]*?new-badge/);
  assert.equal(p.evaluate('newMarketIds.has("a3")'), true);
  assert.equal(p.evaluate('newMarketIds.has("a1")'), false);
  assert.match(p.el('marketMeta').textContent, /自动刷新/);
  assert.match(p.el('marketMeta').textContent, /发现 1 个新盘口/);
  assert.match(p.el('toast').textContent, /发现 1 个新盘口/);
  assert.equal(p.evaluate('marketAutoRefreshBusy'), false);
});

test('静默刷新失败时保留原列表并提示失败', async () => {
  const p = panel();
  const first = p.evaluate('loadMarkets()');
  p.reply('/api/market-groups?limit=50', [GROUP_FIXTURE]);
  await first;
  const before = p.el('marketList').innerHTML;
  const refresh = p.evaluate('silentRefreshMarkets()');
  p.reply('/api/market-groups?limit=50&refresh=true', null, false);
  assert.equal(await refresh, false);
  assert.equal(p.el('marketList').innerHTML, before);
  assert.match(p.el('marketMeta').textContent, /自动刷新失败/);
});

test('自动刷新只在交易页可见且无搜索词时触发', async () => {
  const p = panel();
  p.el('marketQuery').value = 'abc';
  assert.equal(await p.evaluate('marketAutoRefreshTick(true)'), false);
  assert.equal(p.hasPending('/api/market-groups?limit=50&refresh=true'), false);
  p.el('marketQuery').value = '';
  assert.equal(await p.evaluate('marketAutoRefreshTick(true)'), false);
  assert.equal(p.hasPending('/api/market-groups?limit=50&refresh=true'), false);
  p.el('tab-trade').classList.add('active');
  p.el('marketAutoRefresh').checked = false;
  assert.equal(await p.evaluate('marketAutoRefreshTick(true)'), false);
  p.el('marketAutoRefresh').checked = true;
  const tick = p.evaluate('marketAutoRefreshTick(true)');
  await p.tick();
  assert.ok(p.hasPending('/api/market-groups?limit=50&refresh=true'));
  p.reply('/api/market-groups?limit=50&refresh=true', []);
  assert.equal(await tick, true);
});

test('主盘口 AI 分析逐个分析全部子选项并跳到 AI 预测页', async () => {
  const p = panel();
  const run = p.evaluate(`startGroupAiAnalysis(${JSON.stringify(GROUP_FIXTURE)})`);
  await waitPending(p, '/api/market-groups?limit=100');
  p.reply('/api/market-groups?limit=100', [GROUP_FIXTURE]);
  await waitPending(p, '/api/predictions');
  assert.equal(p.el('tab-predict').classList.contains('active'), true);
  assert.equal(p.el('predMarket').value, 'event:e1');
  assert.equal(p.el('predSubMarket').value, '');
  assert.match(p.el('aiAnalysisText').textContent, /正在分析/);
  p.reply('/api/predictions', { predictions: [{ recommendation: { outcome: 'YES', probability: '0.6' } }], errors: [] });
  await p.tick();
  await p.tick();
  await waitPending(p, '/api/predictions');
  p.reply('/api/predictions', { predictions: [], errors: [] });
  for (let i = 0; i < 10 && p.evaluate('aiAnalysisState.running'); i++) await p.tick();
  await p.tick();
  for (const url of ['/api/predictions?limit=300', '/api/predictions/recommendations?limit=5', '/api/scoreboard', '/api/costs/usage?limit=1']) {
    if (!p.hasPending(url)) continue;
    p.reply(url, url === '/api/scoreboard' ? { groups: [] }
      : url.startsWith('/api/costs') ? { budget: {} } : []);
  }
  const res = await run;
  assert.equal(res.ok, 2);
  assert.equal(res.failed, 0);
  assert.equal(res.stopped, false);
  const postIds = p.requests.filter(r => r.url === '/api/predictions' && r.options.method === 'POST')
    .map(r => JSON.parse(r.options.body).market_id);
  assert.deepEqual(postIds, ['a1', 'a2']);
  assert.match(p.el('aiAnalysisText').textContent, /成功 2\/2/);
  assert.equal(p.evaluate('aiAnalysisState.running'), false);
});

test('AI 分析进行中再次点击不会重复发起，单市场分析也使用相同入口', async () => {
  const p = panel();
  const run = p.evaluate(`startMarketAiAnalysis('a1')`);
  await waitPending(p, '/api/market-groups?limit=100');
  p.reply('/api/market-groups?limit=100', [GROUP_FIXTURE]);
  await waitPending(p, '/api/predictions');
  assert.equal(p.el('predSubMarket').value, 'a1');
  const again = await p.evaluate(`startMarketAiAnalysis('a2')`);
  assert.equal(again, null);
  assert.match(p.el('toast').textContent, /已有 AI 分析正在进行/);
  const posts = () => p.requests.filter(r => r.url === '/api/predictions' && r.options.method === 'POST');
  assert.equal(posts().length, 1);
  assert.deepEqual(JSON.parse(posts()[0].options.body), { market_id: 'a1', manual: true });
  p.reply('/api/predictions', { predictions: [], errors: [] });
  for (let i = 0; i < 10 && p.evaluate('aiAnalysisState.running'); i++) await p.tick();
  await p.tick();
  for (const url of ['/api/predictions?limit=300', '/api/predictions/recommendations?limit=5', '/api/scoreboard', '/api/costs/usage?limit=1']) {
    if (!p.hasPending(url)) continue;
    p.reply(url, url === '/api/scoreboard' ? { groups: [] }
      : url.startsWith('/api/costs') ? { budget: {} } : []);
  }
  const res = await run;
  assert.equal(res.ok, 1);
  assert.equal(res.failed, 0);
  assert.equal(res.stopped, false);
});

test('交易控制按钮随状态启用/隐藏：冻结与解除互斥，只读时隐藏锁定与对账', async () => {
  const p = panel();
  const health = {
    trading_mode: 'READ_ONLY', allow_live_trading: true, kill_switch_engaged: false, a09_verified: true,
    recon_status: 'UNKNOWN', last_reconciled_at: null, scheduler_running: true, heartbeat_age_sec: 1.2,
  };
  const h1 = p.evaluate('refreshHealth()');
  p.reply('/api/health', health);
  await h1;
  assert.equal(p.el('btnKillOn').disabled, false);
  assert.equal(p.el('btnKillOff').disabled, true);
  assert.equal(p.el('btnLock').classList.contains('hidden'), true);
  assert.equal(p.el('btnReconcile').classList.contains('hidden'), true);
  assert.equal(p.el('btnUnlockLive').classList.contains('hidden'), false);
  assert.match(p.el('gateHint').textContent, /当前模式：只读/);
  assert.match(p.el('gateHint').textContent, /总开关：正常/);

  const h2 = p.evaluate('refreshHealth()');
  p.reply('/api/health', { ...health, trading_mode: 'LIVE', live_scope: 'MANUAL', kill_switch_engaged: true,
    recon_status: 'OK', last_reconciled_at: '2026-12-21T05:00:00Z' });
  await h2;
  assert.equal(p.el('btnKillOn').disabled, true);
  assert.equal(p.el('btnKillOff').disabled, false);
  assert.equal(p.el('btnLock').classList.contains('hidden'), false);
  assert.equal(p.el('btnReconcile').classList.contains('hidden'), false);
  assert.equal(p.el('btnUnlockLive').classList.contains('hidden'), true);
  assert.match(p.el('gateHint').textContent, /总开关：已冻结/);
  assert.match(p.el('gateHint').textContent, /最近/);
});

test('刷新数据保留已展开主盘口和打开的详情面板，完成后恢复按钮', async () => {
  const p = panel();
  p.evaluate(`loadLiveWallet = async () => 'FRESH'; loadOrders = async () => {}; loadRedemptions = async () => {}; loadEvents = async () => {};`);
  const first = p.evaluate('loadMarkets()');
  p.reply('/api/market-groups?limit=50', [GROUP_FIXTURE]);
  await first;
  const open = p.open('a1');
  p.detail('a1');
  await p.tick();
  p.quote('a1', '0.60', 'a11');
  await open;
  const list = p.el('marketList');
  const origQsa = list.querySelectorAll;
  list.querySelectorAll = (sel) => sel === '.market-group.expanded' ? [{ dataset: { group: 'e1' } }] : origQsa(sel);

  const health = { trading_mode: 'READ_ONLY', allow_live_trading: true, kill_switch_engaged: false,
    a09_verified: true, recon_status: 'UNKNOWN', last_reconciled_at: null, scheduler_running: true, heartbeat_age_sec: 1 };
  const refresh = p.evaluate('refreshAll()');
  assert.equal(p.el('btnRefreshAll').disabled, true);
  assert.equal(p.el('btnRefreshAll').textContent, '刷新中…');
  await waitPending(p, '/api/health');
  p.reply('/api/health', health);
  await waitPending(p, '/api/market-groups?limit=50');
  p.reply('/api/market-groups?limit=50', [GROUP_FIXTURE]);
  await waitPending(p, '/api/markets/a1');
  p.reply('/api/markets/a1', { id: 'a1', question: '市场 a1', tokens: [{ token_id: 'a11', outcome: 'YES' }, { token_id: 'a12', outcome: 'NO' }] });
  await waitPending(p, '/api/markets/a1/book?token_id=a11');
  p.reply('/api/markets/a1/book?token_id=a11', { best_ask: '0.60' });
  assert.equal(await refresh, true);
  list.querySelectorAll = origQsa;
  assert.match(list.innerHTML, /class="market-group expanded"/);
  assert.equal(p.evaluate('state.market.id'), 'a1');
  assert.equal(p.el('marketDetail').classList.contains('hidden'), false);
  assert.equal(p.el('btnRefreshAll').disabled, false);
  assert.equal(p.el('btnRefreshAll').textContent, '刷新数据');
});

test('锁定真实交易需确认并提示已有挂单不会自动撤销，取消则不请求', async () => {
  const p = panel();
  p.evaluate('refreshAll = async () => true;');
  p.confirmAnswers.push(false);
  await p.el('btnLock').fire('click');
  assert.equal(p.confirmations.length, 1);
  assert.match(p.confirmations[0], /已有真实挂单不会自动撤销/);
  assert.equal(p.hasPending('/api/mode/lock'), false);
  p.confirmAnswers.push(true);
  const click = p.el('btnLock').fire('click');
  assert.ok(p.hasPending('/api/mode/lock'));
  p.reply('/api/mode/lock', { trading_mode: 'READ_ONLY' });
  await click;
  assert.match(p.el('toast').textContent, /已锁定真实交易/);
});

test('解除冻结需要确认，冻结提示不撤销已有挂单', async () => {
  const p = panel();
  p.evaluate('refreshAll = async () => true;');
  p.confirmAnswers.push(false);
  await p.el('btnKillOff').fire('click');
  assert.equal(p.hasPending('/api/kill-switch'), false);
  p.confirmAnswers.push(true);
  const off = p.el('btnKillOff').fire('click');
  p.reply('/api/kill-switch', { kill_switch_engaged: false });
  await off;
  assert.match(p.el('toast').textContent, /已解除总开关冻结/);
  p.evaluate(`prompt = () => '测试冻结'`);
  const on = p.el('btnKillOn').fire('click');
  p.reply('/api/kill-switch', { kill_switch_engaged: true });
  await on;
  assert.match(p.el('toast').textContent, /已有挂单不会自动撤销/);
});

test('AI 预测页双下拉框：主盘口 + 子盘口，默认全部判断，刷新保留选择', async () => {
  const p = panel();
  const single = { group_key: 'market:s9', event_id: 'e9', title: '单个市场', is_group: false, market_count: 1,
    hot_market: { id: 's9', question_zh: '单个市场', status: 'OPEN' },
    markets: [{ id: 's9', question_zh: '单个市场', status: 'OPEN' }] };
  const pop = p.evaluate('populatePredMarkets()');
  p.reply('/api/market-groups?limit=100', [GROUP_FIXTURE, single]);
  await pop;
  assert.match(p.el('predMarket').innerHTML, /谁会赢？（2 个选项）/);
  assert.match(p.el('predMarket').innerHTML, /单个市场/);
  assert.equal(p.el('predMarket').value, 'event:e1');
  assert.match(p.el('predSubMarket').innerHTML, /<option value="">全部判断（2 个子盘口）<\/option>/);
  assert.match(p.el('predSubMarket').innerHTML, /<option value="a1">A1 — 选项一<\/option>/);
  assert.equal(p.el('predSubMarket').value, '');
  // 刷新列表时保留当前选择
  p.el('predSubMarket').value = 'a2';
  const pop2 = p.evaluate('populatePredMarkets()');
  p.reply('/api/market-groups?limit=100', [GROUP_FIXTURE, single]);
  await pop2;
  assert.equal(p.el('predMarket').value, 'event:e1');
  assert.equal(p.el('predSubMarket').value, 'a2');
  // 切换主盘口后，子盘口回到“全部判断”
  p.el('predMarket').value = 'market:s9';
  p.el('predMarket').fire('change');
  assert.match(p.el('predSubMarket').innerHTML, /全部判断（1 个子盘口）/);
  assert.equal(p.el('predSubMarket').value, '');
});

test('AI 预测页：不选子盘口默认逐个判断整个主盘口，选中子盘口只跑一个', async () => {
  const p = panel();
  const pop = p.evaluate('populatePredMarkets()');
  p.reply('/api/market-groups?limit=100', [GROUP_FIXTURE]);
  await pop;
  const run = p.evaluate('runPrediction()');
  await waitPending(p, '/api/predictions');
  assert.match(p.el('aiAnalysisText').textContent, /1\/2/);
  assert.match(p.el('aiAnalysisText').textContent, /正在分析/);
  p.reply('/api/predictions', { predictions: [], errors: [] });
  await p.tick();
  await p.tick();
  await waitPending(p, '/api/predictions');
  p.reply('/api/predictions', { predictions: [], errors: [] });
  for (let i = 0; i < 10 && p.evaluate('aiAnalysisState.running'); i++) await p.tick();
  await p.tick();
  for (const url of ['/api/predictions?limit=300', '/api/predictions/recommendations?limit=5', '/api/scoreboard', '/api/costs/usage?limit=1']) {
    if (!p.hasPending(url)) continue;
    p.reply(url, url === '/api/scoreboard' ? { groups: [] } : url.startsWith('/api/costs') ? { budget: {} } : []);
  }
  const res = await run;
  assert.equal(res.ok, 2);
  assert.match(p.el('aiAnalysisText').textContent, /成功 2\/2/);
  const postIds = () => p.requests.filter(r => r.url === '/api/predictions' && r.options.method === 'POST')
    .map(r => JSON.parse(r.options.body).market_id);
  assert.deepEqual(postIds(), ['a1', 'a2']);

  p.el('predSubMarket').value = 'a2';
  const one = p.evaluate('runPrediction()');
  await waitPending(p, '/api/predictions');
  p.reply('/api/predictions', { predictions: [], errors: [] });
  for (const url of ['/api/predictions?limit=300', '/api/predictions/recommendations?limit=5', '/api/scoreboard', '/api/costs/usage?limit=1']) {
    await p.tick();
    if (!p.hasPending(url)) continue;
    p.reply(url, url === '/api/scoreboard' ? { groups: [] } : url.startsWith('/api/costs') ? { budget: {} } : []);
  }
  await one;
  assert.deepEqual(postIds(), ['a1', 'a2', 'a2']);
});

test('清理所选盘口：子盘口为全部判断时逐个清理该主盘口下所有子盘口', async () => {
  const p = panel();
  const pop = p.evaluate('populatePredMarkets()');
  p.reply('/api/market-groups?limit=100', [GROUP_FIXTURE]);
  await pop;
  const click = p.el('btnClearMarketPredictions').fire('click');
  await waitPending(p, '/api/predictions?market_id=a2');
  p.reply('/api/predictions?market_id=a2', { deleted: 1 });
  await waitPending(p, '/api/predictions?market_id=a1');
  p.reply('/api/predictions?market_id=a1', { deleted: 0 });
  for (const url of ['/api/predictions?limit=300', '/api/predictions/recommendations?limit=5', '/api/scoreboard']) {
    await waitPending(p, url);
    p.reply(url, url === '/api/scoreboard' ? { groups: [] } : []);
  }
  await click;
  assert.match(p.confirmations.at(-1), /2 个子盘口/);
  assert.match(p.el('toast').textContent, /已清理 2 个子盘口的预测记录 1 条/);
});

test('配置页：备份与保留期的新配置键都有中文标签', () => {
  const p = panel();
  const keys = ['retention_days', 'job_runs_retention_days', 'job_runs_failed_retention_days',
    'backup_enabled', 'backup_keep_count', 'backup_hour_utc', 'backup_minute_utc',
    'ai_web_search_enabled', 'ai_web_search_count',
    'prediction_web_search_enabled', 'prediction_web_search_count',
    'market_new_days', 'market_new_min_liquidity_usd', 'market_new_refresh_limit'];
  for (const key of keys) {
    const label = p.evaluate(`cfgLabel(${JSON.stringify(key)})`);
    assert.notEqual(label, key);
    assert.match(label, /[\u4e00-\u9fff]/);
  }
});

test('AI 预测表区分联网引用与未核实/失败/未启用状态', async () => {
  const p = panel();
  const row = (id, payload, sources = []) => ({
    id, market_id: 'M1', provider: 'deepseek', model_name: 'deepseek-flash', role: 'primary',
    probability_yes: '0.70000000', confidence: 'MEDIUM', rationale: '理由', sources, payload,
    created_at: '2026-12-19T12:00:00Z', status: 'PENDING', market: { question_zh: '测试市场' },
    recommendation: {},
  });
  const call = p.evaluate('loadPredictions()');
  p.reply('/api/predictions?limit=300', [
    row('p1', { search_status: 'verified' }, [{ title: '消息A', url: 'https://example.com/a' }]),
    row('p2', { search_status: 'unverified' }),
    row('p3', { search_status: 'failed:DeepSeekSearchError' }),
    row('p4', { search_status: 'disabled' }),
  ]);
  await call;
  const html = p.el('#predictionTable tbody').innerHTML;
  assert.match(html, /消息A/);
  assert.match(html, /已搜索，但未核实/);
  assert.match(html, /联网搜索失败/);
  assert.match(html, /未启用联网搜索/);
});

test('AI 预测表概率用百分号而非 ¢，选项/事件优先显示中文', async () => {
  const p = panel();
  const call = p.evaluate('loadPredictions()');
  p.reply('/api/predictions?limit=300', [{
    id: 'p1', market_id: 'M1', provider: 'deepseek', model_name: 'deepseek-flash', role: 'primary',
    probability_yes: '0.12000000', confidence: 'MEDIUM', rationale: '理由', sources: [],
    payload: { search_status: 'verified' }, created_at: '2026-12-23T00:00:00Z', status: 'PENDING',
    market_price_at_prediction: '0.25',
    market: { question_zh: 'AI芯片出口许可今年会成为法律吗？',
      option_label: 'AI-chip export licensing', option_label_zh: 'AI芯片出口许可',
      event_title: 'Which bills will become law in 2026?', event_title_zh: '哪些法案将在2026年成为法律？' },
    recommendation: { outcome: 'NO', probability: '0.88000000', credibility_score: 60, grade_zh: '中' },
  }]);
  await call;
  const html = p.el('#predictionTable tbody').innerHTML;
  assert.match(html, /12%/);
  assert.match(html, /88%/);
  assert.doesNotMatch(html, /12\.0¢|88\.0¢/);
  assert.match(html, /25¢/); // 参考价仍按美分显示
  assert.match(html, /选项：AI芯片出口许可（事件：哪些法案将在2026年成为法律？）/);
  assert.match(html, /指：「AI芯片出口许可」不发生/);
});

test('只看新盘口复选框切换 view=new 查询并显示新盘口说明', async () => {
  const p = panel();
  p.el('marketNewOnly').checked = true;
  const call = p.evaluate('loadMarkets(false)');
  assert.ok(p.hasPending('/api/market-groups?limit=50&view=new'));
  p.reply('/api/market-groups?limit=50&view=new', []);
  await call;
  assert.match(p.el('marketMeta').textContent, /新盘口视图/);
  // 自动刷新同样带 view=new
  p.evaluate("document.visibilityState = 'visible'");
  const refresh = p.evaluate('silentRefreshMarkets()');
  assert.ok(p.hasPending('/api/market-groups?limit=50&refresh=true&view=new'));
  p.reply('/api/market-groups?limit=50&refresh=true&view=new', []);
  await refresh;
});

test('搜索时不受只看新盘口限制：带关键词不传 view=new 并显示搜索说明', async () => {
  const p = panel();
  p.el('marketNewOnly').checked = true;
  p.el('marketQuery').value = 'Which bills will become law in 2026?';
  const call = p.evaluate('loadMarkets(false)');
  assert.ok(p.hasPending('/api/market-groups?limit=50&q=Which+bills+will+become+law+in+2026%3F'));
  assert.equal(p.hasPending('/api/market-groups?limit=50&q=Which+bills+will+become+law+in+2026%3F&view=new'), false);
  p.reply('/api/market-groups?limit=50&q=Which+bills+will+become+law+in+2026%3F', [{id: 'bill1', question: 'Will AI-chip export licensing become law this year?'}]);
  await call;
  assert.match(p.el('marketMeta').textContent, /本地搜索/);
  assert.match(p.el('marketMeta').textContent, /不受「只看新盘口」/);
  assert.match(p.el('marketList').innerHTML, /AI-chip export licensing/);
});

test('下单区默认市价单、默认 5 股', () => {
  const html = fs.readFileSync(path.join(__dirname, '../app/web/index.html'), 'utf8');
  assert.match(html, /<option value="MARKET" selected>市价单/);
  assert.match(html, /<input id="ordSize" value="5"/);
});

test('界面 HTML 不含未渲染的 Markdown 星号', () => {
  const html = fs.readFileSync(path.join(__dirname, '../app/web/index.html'), 'utf8');
  assert.equal(html.includes('**'), false);
});

test('总开关：请求进行中重复点击不会重复提交', async () => {
  const p = panel();
  p.evaluate("refreshAll = async () => true; prompt = () => '测试冻结';");
  const first = p.el('btnKillOn').fire('click');
  const second = p.el('btnKillOn').fire('click');
  assert.equal(p.requests.filter(r => r.url === '/api/kill-switch').length, 1);
  assert.equal(p.el('btnKillOn').disabled, true);
  p.reply('/api/kill-switch', { kill_switch_engaged: true });
  await first;
  await second;
  assert.match(p.el('toast').textContent, /已有挂单不会自动撤销/);
});

test('热门盘口判断显示联网来源并过滤危险链接', () => {
  const p = panel();
  const plan = {
    id: 'p1', created_at: '2026-12-19T12:00:00Z', market_id: 'M1', question: '联网判断市场',
    status: 'NO_TRADE', confidence: 'MEDIUM', reason: '理由', outcome: null,
    favored_outcome: 'NO', trade_token_id: 'T-NO', size: null, reject_reasons: [],
    judgment: { favored_outcome: 'NO', favored_probability: '0.58000000', counter_evidence: '反证',
      trade_reason: '太贵', web_search_requests: 2,
      web_sources: [
        { url: 'https://example.com/a?x=1&y=2', title: '消息<A>' },
        { url: 'javascript:alert(1)', title: 'bad' },
        { url: 'https://example.com/b', title: '消息B' },
      ] },
  };
  p.evaluate('renderAiJudgments(' + JSON.stringify([plan]) + ')');
  const html = p.el('aiJudgmentList').innerHTML;
  assert.match(html, /联网来源（搜索 2 次）/);
  assert.match(html, /href="https:\/\/example\.com\/a\?x=1&amp;y=2"/);
  assert.match(html, /消息&lt;A&gt;/);
  assert.ok(!html.includes('javascript:alert'));
  assert.ok(!html.includes('bad'));
});



test('判断卡区分支持结论的引用与搜索候选，并标明未核实', () => {
  const p = panel();
  const base = {
    id: 'p1', created_at: '2026-12-21T12:00:00Z', market_id: 'M1', question: '测试',
    status: 'NO_TRADE', confidence: 'MEDIUM', reason: '理由', outcome: null,
    favored_outcome: 'YES', trade_token_id: 'T-YES', size: null, reject_reasons: [],
  };
  const verified = { ...base, judgment: {
    favored_outcome: 'YES', favored_probability: '0.6', counter_evidence: '反证', trade_reason: '结论',
    search_status: 'verified',
    evidence_sources: [{ index: 1, url: 'https://www.nasa.gov/artemis-ii', title: 'NASA 任务页' }],
    search_sources: [
      { index: 1, url: 'https://www.nasa.gov/artemis-ii', title: 'NASA 任务页' },
      { index: 2, url: 'https://example.com/other', title: '候选链接' },
      { index: 3, url: 'javascript:alert(1)', title: 'bad' },
    ] } };
  p.evaluate('renderAiJudgments(' + JSON.stringify([verified]) + ')');
  const html = p.el('aiJudgmentList').innerHTML;
  assert.match(html, /支持结论的引用（来自本次检索）/);
  assert.match(html, /href="https:\/\/www\.nasa\.gov\/artemis-ii"/);
  assert.match(html, /搜索候选（未作为结论依据）/);
  assert.match(html, /候选链接/);
  assert.ok(!html.includes('javascript:alert'));
  assert.ok(!html.includes('已搜索，但未核实'));

  const unverified = { ...base, judgment: {
    favored_outcome: 'YES', favored_probability: '0.6', counter_evidence: '反证', trade_reason: '结论',
    search_status: 'unverified', evidence_sources: [],
    search_sources: [{ index: 1, url: 'https://example.com/a', title: '候选A' }] } };
  p.evaluate('renderAiJudgments(' + JSON.stringify([unverified]) + ')');
  assert.match(p.el('aiJudgmentList').innerHTML, /已搜索，但未核实/);
});

test('热门盘口判断卡在顶部显示子选项官方盘口跳转，缺 slug 时不显示', () => {
  const p = panel();
  const base = {
    id: 'p1', created_at: '2026-12-25T12:00:00Z', market_id: 'M1', question: '2027年美联储会加息2次吗？',
    status: 'NO_TRADE', confidence: 'MEDIUM', reason: '理由', outcome: null,
    favored_outcome: 'YES', trade_token_id: 'T-YES', size: null, reject_reasons: [],
    judgment: { favored_outcome: 'YES', favored_probability: '0.6', counter_evidence: '反证',
      trade_reason: '结论', compared_option_count: 3, selected_label: '2' },
  };
  const withSlug = { ...base, market_slug: 'will 2/fed?rate=hike' };
  p.evaluate('renderAiJudgments(' + JSON.stringify([withSlug]) + ')');
  const html = p.el('aiJudgmentList').innerHTML;
  assert.match(html, /Polymarket 官方盘口/);
  assert.match(html, /href="https:\/\/polymarket\.com\/market\/will%202%2Ffed%3Frate%3Dhike"/);
  assert.match(html, /target="_blank" rel="noopener noreferrer"/);
  assert.ok(html.indexOf('Polymarket 官方盘口') < html.indexOf('主盘口整体比较'), '链接应位于比较说明上方');

  p.evaluate('renderAiJudgments(' + JSON.stringify([base]) + ')');
  assert.ok(!p.el('aiJudgmentList').innerHTML.includes('polymarket.com/market/'));
});
