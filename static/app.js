/* Cyron Terminal —— 主逻辑（原生 JS，无构建链）
 *
 *   左栏   搜索、大盘指数、我的自选（可增删、拖动排序、勾选对比）
 *   看板   单只股票（K 线 + 指标）/ 多只对比（并排 K 线、涨幅叠加）/ 列表
 *   对话   流式接收后端事件：回答边出边显示，看板跟着工具结果实时切换
 */
'use strict';

const newSessionId = () => 'web-' + Math.random().toString(36).slice(2, 10);
const OVERVIEW = [
  { market: 'cn', symbol: 'sh000001', name: '上证指数' },
  { market: 'cn', symbol: 'sz399006', name: '创业板指' },
  { market: 'us', symbol: '^GSPC', name: '标普500' },
  { market: 'us', symbol: '^IXIC', name: '纳斯达克' },
];
const MAX_COMPARE = 4;

const state = {
  sessionId: store.get('sid', null) || newSessionId(),
  focus: store.get('focus', null),          // 上次看的那只：{ market, symbol, name }
  period: 'day',
  range: store.get('range', 130),
  layers: store.get('layers', { boll: true, ma: !isMobile(), td: true }),
  sub: store.get('sub', 'rsi'),
  tts: store.get('tts', false),
  ttsUnlocked: false,
  asr: false,
  busy: false,
  abort: null,
  chartData: null,
  chartLoadedAt: 0,
  back: null,                               // 单只股票视图左上角的"返回"去哪：'table' | 'compare' | null
  table: null,
  compare: {
    title: '', items: [], data: [], charts: [], overlay: null, from: null,
    mode: store.get('cmpMode', 'grid'), range: store.get('cmpRange', 130),
  },
  watch: [],
  indexes: [],
  picking: false,
  picked: [],                               // 勾选了要对比的股票
  history: store.get('msgs', []),
  lastTrace: [],
};
store.set('sid', state.sessionId);

let mainChart = null;

/* ------------------------------------------------------------------ 视图切换 */
function setPage(page) {
  document.body.dataset.page = page;
  $$('#page-seg button').forEach((btn) => btn.classList.toggle('on', btn.dataset.page === page));
}

function currentView() {
  return ['stock', 'compare', 'table'].find((name) => !$('#view-' + name).hidden);
}

function showView(name) {
  if (name !== 'compare') destroyCompareCharts();
  for (const view of ['stock', 'compare', 'table']) $('#view-' + view).hidden = view !== name;
  // 手机上的"解读"卡片：单只股票时放在信号条下面，其它视图放在最上面
  const insight = $('#insight');
  if (name === 'stock') $('#signal').after(insight);
  else $('#board').prepend(insight);
  markActive();
}

function scrollBoardTop() {
  if (isMobile()) window.scrollTo({ top: 0, behavior: 'smooth' });
  else $('#board').scrollTo({ top: 0 });
}

/* ------------------------------------------------------------------ 单只股票 */
function setChartState(text) {
  $('#view-stock').classList.toggle('loading', text.startsWith('正在'));
  const box = $('#chart-state');
  box.hidden = !text;
  box.textContent = text || '';
}

function lastBars(data) {
  const rows = data.rows || [];
  const last = rows[rows.length - 1];
  const prev = rows[rows.length - 2];
  if (!last) return {};
  const change = prev ? last.close - prev.close : null;
  return { price: last.close, change, pct: prev && prev.close ? (change / prev.close) * 100 : null, date: String(last.date).slice(0, 10) };
}

/** 标题行优先用实时快照；快照没有（数据源抽风）就退回最后一根 K 线 */
function headline(data) {
  const q = data.quote || {};
  if (isNum(q.price) && isNum(q.change_pct)) {
    const change = isNum(q.change) ? q.change : (isNum(q.prev_close) ? q.price - q.prev_close : null);
    return { price: q.price, change, pct: q.change_pct };
  }
  return lastBars(data);
}

function renderStockHead(data) {
  const title = nameOf(data);
  const code = codeOf(data);
  const head = data.rows ? headline(data) : null;
  const backLabel = { table: '返回列表', compare: '返回对比' }[state.back];
  const tag = data.is_index ? '指数' : MARKET_LABEL[data.market];
  $('#stock-head').innerHTML = `
    ${backLabel ? `<button type="button" class="back-btn" id="back-btn">${ICON.back}${backLabel}</button>` : ''}
    <span class="stock-name">${esc(title)}</span>
    ${title === code ? '' : `<span class="stock-code">${esc(code)}</span>`}
    <span class="tag">${tag}</span>
    <button type="button" class="star ${isWatched(data) ? 'on' : ''}" id="star-btn"
      title="${isWatched(data) ? '移出自选' : '加入自选'}" aria-label="自选">${ICON.star}</button>
    <span class="stock-quote">${head
      ? `<span class="stock-price ${signClass(head.pct)}">${fmt(head.price)}</span>
         <span class="stock-chg ${signClass(head.pct)}">${signed(head.change)}　${signed(head.pct)}%</span>`
      : '<span class="muted">正在取数…</span>'}</span>`;
  document.title = `${title} · ${APP_NAME}`;
}

function renderStats(data) {
  const q = data.quote || {};
  const bars = lastBars(data);
  const stats = [];
  const add = (label, value) => { if (value && value !== '-') stats.push(`<span>${label}<b>${value}</b></span>`); };
  add('今开', fmt(q.open));
  add('最高', fmt(q.high));
  add('最低', fmt(q.low));
  add('昨收', fmt(q.prev_close));
  if (isNum(q.volume)) add('成交量', bigNumber(q.volume) + q.volume_unit);
  if (isNum(q.turnover_rate)) add('换手', fmt(q.turnover_rate) + '%');
  if (isNum(q.volume_ratio)) add('量比', fmt(q.volume_ratio));
  if (isNum(q.pe)) add('市盈率', fmt(q.pe, 1));
  if (isNum(q.market_cap)) add('市值', bigNumber(q.market_cap));
  add('日K 截至', bars.date);
  $('#stock-stats').innerHTML = stats.join('');
}

/** 把指标读数翻译成一句大白话 + 几个读数 */
function readSignal(ind) {
  const boll = ind.boll || {};
  const rsi = ind.rsi || {};
  const ma = ind.ma || {};
  const td = ind.td || {};
  const macd = ind.macd || {};

  let score = 0;
  if (ma.above_ma20 === true) score += 1; else if (ma.above_ma20 === false) score -= 1;
  if (ma.bull_align === true) score += 1; else if (ma.bull_align === false) score -= 1;
  if (rsi.value >= 55) score += 1; else if (rsi.value <= 45) score -= 1;
  const tone = score >= 2 ? 'strong' : score <= -2 ? 'weak' : 'flat';
  const title = { strong: '走势偏强', weak: '走势偏弱', flat: '震荡整理' }[tone];

  const nearLower = isNum(boll.dist_to_lower_pct) && boll.dist_to_lower_pct <= 1;
  const nearUpper = isNum(boll.dist_to_upper_pct) && boll.dist_to_upper_pct >= -1;
  const notes = [];
  if (ma.above_ma20 != null) notes.push(ma.above_ma20 ? '股价在 20 日均线上方' : '股价在 20 日均线下方');
  if (ma.bull_align != null) notes.push(ma.bull_align ? '短期均线向上' : '短期均线向下');
  if (nearLower) notes.push('已经碰到布林下轨，属于超跌位置');
  else if (nearUpper) notes.push('已经碰到布林上轨，短线有压力');
  if (rsi.value < 30) notes.push('RSI 进入超卖区');
  else if (rsi.value > 70) notes.push('RSI 进入超买区，偏热');
  if (macd.cross) notes.push(`MACD 刚出现${macd.cross}`);
  if (td.count >= 9) notes.push(td.direction === 'buy' ? '九转买入结构走完，留意反弹' : '九转卖出结构走完，留意回落');

  const position = {
    跌破下轨: '跌破下轨', 下轨与中轨之间: '中轨下方', 中轨与上轨之间: '中轨上方', 突破上轨: '突破上轨',
  }[boll.position];
  const chips = [];
  if (position) {
    // 离哪条轨近就报哪条
    const edge = (boll.percent_b ?? 0.5) < 0.5
      ? `距下轨 ${fmt(Math.abs(boll.dist_to_lower_pct), 1)}%` : `距上轨 ${fmt(Math.abs(boll.dist_to_upper_pct), 1)}%`;
    chips.push({ label: '布林', value: `${position} · ${edge}`, hit: nearLower || nearUpper });
  }
  if (isNum(rsi.value)) chips.push({ label: 'RSI', value: `${fmt(rsi.value, 1)} ${rsi.zone || ''}`, hit: rsi.value < 30 || rsi.value > 70 });
  if (ma.bull_align != null) chips.push({ label: '均线', value: ma.bull_align ? '多头排列' : '空头排列', hit: false });
  if (isNum(macd.hist)) chips.push({ label: 'MACD', value: macd.cross || (macd.hist > 0 ? '红柱' : '绿柱'), hit: !!macd.cross });
  if (td.direction) chips.push({ label: '九转', value: `${td.direction === 'buy' ? '买入' : '卖出'}第 ${td.count} 根`, hit: td.count >= 9 });
  return { tone, title, notes, chips };
}

function renderSignal(ind) {
  const sig = readSignal(ind);
  $('#signal').className = `signal tone-${sig.tone}`;
  $('#signal').innerHTML = `
    <span class="signal-title"><span class="tone-dot"></span>${sig.title}</span>
    <span class="signal-text">${esc(sig.notes.join('；'))}${sig.notes.length ? '。' : ''}</span>
    <span class="chips">${sig.chips.map((c) =>
      `<span class="chip-s ${c.hit ? 'hit' : ''}">${c.label} <b>${esc(c.value)}</b></span>`).join('')}</span>`;
}

function renderMetrics(ind) {
  const boll = ind.boll || {};
  const ma = ind.ma || {};
  const macd = ind.macd || {};
  const items = [
    ['收盘价', fmt(ind.last_close)],
    ['数据日期', esc(String(ind.last_date || '-').slice(0, 10))],
    ['布林上轨', fmt(boll.upper)],
    ['布林中轨', fmt(boll.mid)],
    ['布林下轨', fmt(boll.lower)],
    ['布林带宽', fmt(boll.bandwidth_pct, 1) + '%'],
    ['MA5', fmt(ma.ma5)],
    ['MA10', fmt(ma.ma10)],
    ['MA20', fmt(ma.ma20)],
    ['MA60', fmt(ma.ma60)],
    ['距 20 日线', signed(ma.dist_to_ma20_pct, 1) + '%'],
    [`RSI(${(ind.rsi || {}).n || 14})`, fmt((ind.rsi || {}).value, 1)],
    ['MACD DIF', fmt(macd.dif, 3)],
    ['MACD DEA', fmt(macd.dea, 3)],
    ['MACD 柱', fmt(macd.hist, 3)],
    ['神奇九转', esc((ind.td || {}).label || '-')],
    ['K 线根数', ind.bars ?? '-'],
  ];
  $('#metrics').innerHTML = items
    .map(([k, v]) => `<div class="metric"><span>${k}</span><span>${v}</span></div>`)
    .join('');
}

function renderLegend(index) {
  if (!mainChart) return;
  const at = mainChart.at(index == null ? mainChart.rows.length - 1 : index);
  if (!at) { $('#legend').innerHTML = ''; return; }
  const dot = (color) => `<span class="dot" style="background:${color}"></span>`;
  const { row, pct, boll, ma, rsi, macd } = at;
  const parts = [
    `<span><b>${esc(row.date)}</b></span>`,
    `<span>开 <b>${fmt(row.open)}</b> 高 <b>${fmt(row.high)}</b> 低 <b>${fmt(row.low)}</b> 收 <b class="${signClass(pct)}">${fmt(row.close)}</b>` +
      (pct == null ? '' : ` <b class="${signClass(pct)}">${signed(pct)}%</b>`) + '</span>',
  ];
  if (state.layers.boll && boll.upper != null) {
    parts.push(`<span>${dot(LINE_COLORS.boll)}布林 <b>${fmt(boll.upper)}</b> / <b>${fmt(boll.mid)}</b> / <b>${fmt(boll.lower)}</b></span>`);
  }
  if (state.layers.ma) {
    for (const key of ['ma5', 'ma10', 'ma60']) {
      if (ma[key] != null) parts.push(`<span>${dot(LINE_COLORS[key])}${key.toUpperCase()} <b>${fmt(ma[key])}</b></span>`);
    }
  }
  if (state.sub === 'macd' && macd.dif != null) {
    parts.push(`<span>${dot(LINE_COLORS.dif)}DIF <b>${fmt(macd.dif, 3)}</b></span>`);
    parts.push(`<span>${dot(LINE_COLORS.dea)}DEA <b>${fmt(macd.dea, 3)}</b></span>`);
    parts.push(`<span>柱 <b class="${signClass(macd.hist)}">${fmt(macd.hist, 3)}</b></span>`);
  } else if (rsi != null) {
    parts.push(`<span>${dot(cssVar('--accent'))}RSI <b>${fmt(rsi, 1)}</b></span>`);
  }
  $('#legend').innerHTML = parts.join('');
}

function syncChartControls() {
  $$('#period-seg button').forEach((b) => b.classList.toggle('on', b.dataset.period === state.period));
  $$('#range-seg button').forEach((b) => b.classList.toggle('on', Number(b.dataset.range) === state.range));
  $('#range-seg').hidden = state.period !== 'day';   // 周 K / 月 K 根数不多，直接全放出来
  $$('#layer-toggles .tog').forEach((b) => b.classList.toggle('on', !!state.layers[b.dataset.layer]));
  $$('#sub-seg button').forEach((b) => b.classList.toggle('on', b.dataset.sub === state.sub));
}

function renderStock(data) {
  renderStockHead(data);
  renderStats(data);
  renderSignal(data.indicators || {});
  renderMetrics(data.indicators || {});
  if (!mainChart) mainChart = new KChart($('#chart'), { sub: state.sub, onMove: renderLegend });
  mainChart.layers = state.layers;
  mainChart.range = data.period === 'day' ? state.range : data.period === 'week' ? 104 : 0;
  mainChart.setData(data);
  syncChartControls();
  renderLegend(null);
}

let chartToken = 0;
async function openStock(item, { back = null, force = false, quiet = false } = {}) {
  const target = { market: item.market, symbol: item.symbol, name: item.name || '' };
  if (!quiet) {
    state.back = back;
    showView('stock');
    setPage('board');
  }
  const same = sameStock(state.chartData, target) && state.chartData.period === state.period;
  state.focus = target;
  store.set('focus', target);
  markActive();
  if (same && !force && Date.now() - state.chartLoadedAt < 60000) {
    renderStockHead(state.chartData);   // 只需要刷新"返回"按钮和星号
    return;
  }

  const token = ++chartToken;
  if (!quiet) {
    renderStockHead({ ...target, rows: null });
    setChartState('正在取数…');
  }
  try {
    const data = await api(
      `/api/chart?market=${target.market}&symbol=${encodeURIComponent(target.symbol)}&period=${state.period}`);
    if (token !== chartToken) return;
    state.chartData = data;
    state.chartLoadedAt = Date.now();
    state.focus = { market: data.market, symbol: data.symbol, name: data.name };
    store.set('focus', state.focus);
    renderStock(data);
    setChartState('');
  } catch (err) {
    if (token !== chartToken || quiet) return;
    setChartState('没取到数据：' + err.message);
  }
}

/** 每分钟把标题行的价格刷新一下；K 线超过 3 分钟没更新就悄悄重取 */
async function refreshFocus() {
  if (currentView() !== 'stock' || !state.chartData) return;
  const shown = state.chartData;
  if (state.period === 'day' && Date.now() - state.chartLoadedAt > 180000) {
    openStock(shown, { back: state.back, force: true, quiet: true });
    return;
  }
  try {
    const data = await api('/api/quotes?items=' + itemsParam([shown]));
    if (state.chartData !== shown || !data.quotes.length) return;
    shown.quote = data.quotes[0];
    renderStockHead(shown);
    renderStats(shown);
  } catch { /* 刷不到就保持原样 */ }
}

/* ------------------------------------------------------------------ 对比 */
function destroyCompareCharts() {
  state.compare.charts.forEach((c) => c && c.destroy());
  state.compare.charts = [];
  if (state.compare.overlay) { state.compare.overlay.destroy(); state.compare.overlay = null; }
}

function cellSub(index, barIndex) {
  const chartObj = state.compare.charts[index];
  const data = state.compare.data[index];
  const el = $(`#cmp-grid .cell[data-i="${index}"] .cell-sub`);
  if (!el || !data || data.error) return;
  if (barIndex == null || !chartObj) {
    const sig = readSignal(data.indicators || {});
    const rsi = (data.indicators.rsi || {}).value;
    el.innerHTML = `${sig.title}${isNum(rsi) ? ` · RSI ${fmt(rsi, 1)}` : ''}`;
    return;
  }
  const at = chartObj.at(barIndex);
  if (!at) return;
  el.innerHTML = `${esc(at.row.date)}　收 <b class="${signClass(at.pct)}">${fmt(at.row.close)}</b>` +
    (at.pct == null ? '' : ` <span class="${signClass(at.pct)}">${signed(at.pct)}%</span>`);
}

/** 几张图的时间范围和十字线联动 */
function linkCharts(charts) {
  const live = charts.filter(Boolean);
  live.forEach((c) => {
    c.api.timeScale().subscribeVisibleLogicalRangeChange((range) => {
      if (!range) return;
      for (const other of live) {
        if (other === c) continue;
        // 各市场交易日不完全一样，按"离最新一根有多远"对齐
        const shift = other.rows.length - c.rows.length;
        const now = other.api.timeScale().getVisibleLogicalRange();
        if (now && Math.abs(now.from - range.from - shift) < 0.01 && Math.abs(now.to - range.to - shift) < 0.01) continue;
        other.api.timeScale().setVisibleLogicalRange({ from: range.from + shift, to: range.to + shift });
      }
    });
    c.onMove = (index) => {
      charts.forEach((other, j) => {
        if (!other) return;
        if (other === c) { cellSub(j, index); return; }
        if (index == null) { other.api.clearCrosshairPosition(); cellSub(j, null); return; }
        cellSub(j, other.pointAt(c.rows[index].date));
      });
    };
  });
}

function renderCompare() {
  const cmp = state.compare;
  destroyCompareCharts();
  $('#cmp-title').textContent = cmp.title || `对比 ${cmp.items.length} 只`;
  document.title = `${$('#cmp-title').textContent} · ${APP_NAME}`;
  $$('#cmp-mode button').forEach((b) => b.classList.toggle('on', b.dataset.mode === cmp.mode));
  $$('#cmp-range button').forEach((b) => b.classList.toggle('on', Number(b.dataset.range) === cmp.range));
  $('#cmp-grid').hidden = cmp.mode !== 'grid';
  $('#cmp-overlay').hidden = cmp.mode !== 'overlay';

  if (cmp.mode === 'overlay') {
    const ok = cmp.data.filter((d) => d && !d.error);
    cmp.overlay = new OverlayChart($('#cmp-chart'));
    const last = cmp.overlay.setData(ok, cmp.range);
    $('#cmp-legend').innerHTML = ok.map((d, i) =>
      `<span><span class="swatch" style="background:${SERIES_COLORS[i % SERIES_COLORS.length]}"></span>${esc(nameOf(d))}
        <b class="${signClass(last[i])}">${signed(last[i], 1)}%</b></span>`).join('') +
      '<span class="muted">以这段时间第一天的收盘价为起点</span>';
    return;
  }

  $('#cmp-grid').classList.toggle('one', cmp.items.length === 1);
  $('#cmp-grid').innerHTML = cmp.items.map((item, i) => {
    const data = cmp.data[i];
    const head = data && !data.error ? headline(data) : null;
    return `<div class="cell" data-i="${i}">
      <div class="cell-head">
        <span class="cell-name">${esc(nameOf(data && !data.error ? data : item))}</span>
        <span class="muted">${esc(codeOf(item))}</span>
        ${head ? `<span class="cell-px ${signClass(head.pct)}">${fmt(head.price)}　${signed(head.pct)}%</span>` : '<span class="cell-px muted"></span>'}
        <button type="button" class="cell-x" title="移出对比" aria-label="移出对比">${ICON.x}</button>
      </div>
      <div class="cell-sub">${data && data.error ? esc('没取到数据：' + data.error) : data ? '' : '正在取数…'}</div>
      <div class="cell-chart"><div class="fill"></div></div>
    </div>`;
  }).join('');

  cmp.charts = cmp.items.map((item, i) => {
    const data = cmp.data[i];
    if (!data || data.error) return null;
    const chartObj = new KChart($(`#cmp-grid .cell[data-i="${i}"] .fill`), { mini: true });
    chartObj.layers = { boll: state.layers.boll, ma: false, td: state.layers.td };
    chartObj.range = cmp.range;
    chartObj.setData(data);
    return chartObj;
  });
  linkCharts(cmp.charts);
  cmp.items.forEach((_, i) => cellSub(i, null));
}

let compareToken = 0;
async function openCompare(items, { title = '', from = null } = {}) {
  const unique = [];
  for (const item of items) {
    if (!unique.some((u) => sameStock(u, item))) unique.push({ market: item.market, symbol: item.symbol, name: item.name || '' });
  }
  const cmp = state.compare;
  cmp.items = unique.slice(0, MAX_COMPARE);
  cmp.title = title;
  cmp.from = from;
  cmp.data = [];
  showView('compare');
  setPage('board');
  renderCompare();

  const token = ++compareToken;
  const results = await Promise.all(cmp.items.map((item) =>
    api(`/api/chart?market=${item.market}&symbol=${encodeURIComponent(item.symbol)}&period=day`)
      .catch((err) => ({ ...item, error: err.message }))));
  if (token !== compareToken) return;
  cmp.data = results;
  if (currentView() === 'compare') renderCompare();
}

function exitCompare() {
  if (state.compare.from === 'table' && state.table) showView('table');
  else if (state.focus) openStock(state.focus);
  else showView('compare');
}

const openOverview = () => openCompare(OVERVIEW, { title: '大盘概览' });

/* ------------------------------------------------------------------ 列表视图 */
function rowHtml(kind, item) {
  const chips = [];
  let hit = false;
  let price = '';
  const chip = (label, value, isHit = false) => {
    if (isHit) hit = true;
    chips.push(`<span class="chip-s ${isHit ? 'hit' : ''}">${label} <b>${value}</b></span>`);
  };

  if (kind === 'indicators') {
    const nearLower = isNum(item.dist_to_lower_pct) && item.dist_to_lower_pct <= 1;
    const nearUpper = isNum(item.dist_to_upper_pct) && item.dist_to_upper_pct >= -1;
    if (nearLower) chip('布林', `触及下轨（${signed(item.dist_to_lower_pct, 1)}%）`, true);
    else if (nearUpper) chip('布林', `触及上轨（${signed(item.dist_to_upper_pct, 1)}%）`, true);
    else if (item.boll_position) chip('布林', `${esc(item.boll_position)} · 距下轨 ${fmt(item.dist_to_lower_pct, 1)}%`);
    if (isNum(item.rsi)) chip('RSI', `${fmt(item.rsi, 1)} ${esc(item.rsi_zone || '')}`, item.rsi < 30 || item.rsi > 70);
    if (item.macd_cross) chip('MACD', esc(item.macd_cross), true);
    if (item.td_label) chip('九转', esc(item.td_label), item.td_count >= 9);
    price = `<div class="num">${fmt(item.price)}</div><div class="sub">${esc(String(item.date || '').slice(5, 10))} 收盘</div>`;
  } else if (kind === 'fundamentals') {
    if (isNum(item.forward_pe)) chip('预期PE', fmt(item.forward_pe, 1));
    if (isNum(item.trailing_pe)) chip('PE(TTM)', fmt(item.trailing_pe, 1));
    if (item.sector) chip('行业', esc(item.sector));
    price = `<div class="num">${bigNumber(item.market_cap)}</div><div class="sub">市值</div>`;
  } else {
    if (isNum(item.turnover_rate)) chip('换手', fmt(item.turnover_rate) + '%');
    if (isNum(item.volume_ratio)) chip('量比', fmt(item.volume_ratio));
    const pe = item.pe ?? item.pe_dynamic;
    if (isNum(pe)) chip('市盈率', fmt(pe, 1));
    price = !isNum(item.price)
      ? '<div class="sub">行情加载中</div>'
      : `<div class="num ${signClass(item.change_pct)}">${fmt(item.price)}</div>
         <div class="sub ${signClass(item.change_pct)}">${signed(item.change_pct)}%</div>`;
  }

  const html = `<button type="button" class="row ${hit ? 'hit' : ''}" data-key="${esc(keyOf(item))}">
    <div><div class="row-name">${esc(nameOf(item))}</div><div class="row-code">${esc(codeOf(item))} · ${MARKET_LABEL[item.market]}</div></div>
    <div class="row-tags">${chips.join('')}</div>
    <div class="row-price">${price}</div>
  </button>`;
  return { html, hit };
}

function renderTable(table) {
  $('#table-title').textContent = table.title || '列表';
  $('#table-compare').hidden = (table.items || []).length < 2;
  // 触轨 / 超买超卖 / 九转成结构的排在最前面
  const rows = (table.items || []).map((item) => rowHtml(table.kind, item));
  rows.sort((a, b) => Number(b.hit) - Number(a.hit));
  $('#rows').innerHTML = rows.length
    ? rows.map((r) => r.html).join('')
    : '<p class="empty">没有符合条件的股票</p>';
}

async function openTable(table) {
  state.table = table;
  renderTable(table);
  showView('table');
  setPage('board');
  document.title = `${table.title || '列表'} · ${APP_NAME}`;
  if (!table.fill || !table.items.length) return;
  try {   // 后端只给了代码，价格和涨跌幅在这里补上
    const data = await api('/api/quotes?items=' + itemsParam(table.items));
    const byKey = new Map(data.quotes.map((q) => [keyOf(q), q]));
    table.items = table.items.map((item) => ({ ...item, ...(byKey.get(keyOf(item)) || {}) }));
    table.fill = false;
    if (state.table === table) renderTable(table);
  } catch { /* 补不上就只显示名称 */ }
}

/* ------------------------------------------------------------------ 左栏：大盘 + 自选 */
const isWatched = (item) => state.watch.some((w) => sameStock(w, item));
const isPicked = (item) => state.picked.some((p) => sameStock(p, item));

function itemHtml(q, { removable = false } = {}) {
  const market = q.is_index ? '' : ` · ${MARKET_LABEL[q.market]}`;
  return `<div class="item ${isPicked(q) ? 'picked' : ''}" role="button" tabindex="0"
      data-key="${esc(keyOf(q))}" ${removable ? 'draggable="true"' : ''}>
    <span class="check">${ICON.check}</span>
    <span class="nm">${esc(nameOf(q))}</span>
    <span class="px ${signClass(q.change_pct)}">${fmt(q.price)}</span>
    <span class="cd">${esc(codeOf(q))}${market}</span>
    <span class="pc ${signClass(q.change_pct)}">${isNum(q.change_pct) ? signed(q.change_pct) + '%' : '-'}</span>
    ${removable ? `<button type="button" class="rm" title="移出自选" aria-label="移出自选">${ICON.x}</button>` : ''}
  </div>`;
}

function markActive() {
  const active = currentView() === 'stock' && state.focus ? keyOf(state.focus) : '';
  $$('#side .item').forEach((el) => el.classList.toggle('on', el.dataset.key === active));
}

function renderSide() {
  $('#index-list').innerHTML = state.indexes.map((q) => itemHtml(q)).join('') ||
    '<p class="empty">指数行情暂时取不到</p>';
  $('#watch-list').innerHTML = state.watch.map((q) => itemHtml(q, { removable: true })).join('') ||
    '<p class="empty">还没有自选股。<br>在上面搜名称或代码，点星号就能加进来；也可以对它说"把英伟达加到自选"。</p>';
  $('#side').classList.toggle('picking', state.picking);
  $('#btn-pick').textContent = state.picking ? '取消' : '对比';
  $('#pick-bar').hidden = !state.picking;
  $('#pick-count').textContent = `已选 ${state.picked.length} / ${MAX_COMPARE}`;
  $('#pick-go').disabled = state.picked.length < 2;
  markActive();
}

const findListed = (key) => [...state.watch, ...state.indexes].find((q) => keyOf(q) === key);

async function loadIndexes() {
  try {
    state.indexes = (await api('/api/indexes')).quotes || [];
    renderSide();
  } catch { /* 保留上一次的 */ }
}

async function loadWatch() {
  try {
    state.watch = (await api('/api/watchlist')).items || [];
    renderSide();
    renderQuick();
    const star = $('#star-btn');
    if (star && state.chartData) star.classList.toggle('on', isWatched(state.chartData));
  } catch { /* 保留上一次的 */ }
}

async function toggleWatch(item) {
  const watched = isWatched(item);
  try {
    if (watched) await api(`/api/watchlist?market=${item.market}&symbol=${encodeURIComponent(item.symbol)}`, { method: 'DELETE' });
    else await postJson('/api/watchlist', { market: item.market, symbol: item.symbol, name: item.name || '' });
    toast(watched ? `已把${nameOf(item)}移出自选` : `已把${nameOf(item)}加入自选`);
    await loadWatch();
  } catch (err) {
    toast('没保存成功：' + err.message);
  }
}

function setPicking(on) {
  state.picking = on;
  if (!on) state.picked = [];
  renderSide();
}

function togglePick(item) {
  if (isPicked(item)) state.picked = state.picked.filter((p) => !sameStock(p, item));
  else if (state.picked.length >= MAX_COMPARE) { toast(`一次最多对比 ${MAX_COMPARE} 只`); return; }
  else state.picked.push({ market: item.market, symbol: item.symbol, name: item.name });
  renderSide();
}

function onSideClick(event) {
  const el = event.target.closest('.item');
  if (!el) return;
  const item = findListed(el.dataset.key);
  if (!item) return;
  if (event.target.closest('.rm')) { toggleWatch(item); return; }
  if (state.picking) { togglePick(item); return; }
  openStock(item);
}

/* 自选股拖动排序（电脑上） */
let dragKey = null;
function bindDrag() {
  const list = $('#watch-list');
  list.addEventListener('dragstart', (e) => {
    const el = e.target.closest('.item');
    if (!el || state.picking) { e.preventDefault(); return; }
    dragKey = el.dataset.key;
    el.classList.add('dragging');
    e.dataTransfer.effectAllowed = 'move';
  });
  list.addEventListener('dragover', (e) => {
    if (!dragKey) return;
    e.preventDefault();
    $$('.item', list).forEach((el) => el.classList.remove('drop-above'));
    const over = e.target.closest('.item');
    if (over && over.dataset.key !== dragKey) over.classList.add('drop-above');
  });
  list.addEventListener('drop', (e) => {
    e.preventDefault();
    const over = e.target.closest('.item');
    if (dragKey && over && over.dataset.key !== dragKey) {
      const moved = state.watch.find((q) => keyOf(q) === dragKey);
      const rest = state.watch.filter((q) => keyOf(q) !== dragKey);
      rest.splice(rest.findIndex((q) => keyOf(q) === over.dataset.key), 0, moved);
      state.watch = rest;
      postJson('/api/watchlist/order', { keys: rest.map((q) => [q.market, q.symbol]) }).catch(() => {});
    }
    dragKey = null;
    renderSide();
  });
  list.addEventListener('dragend', () => { dragKey = null; renderSide(); });
}

/* ------------------------------------------------------------------ 搜索 */
let searchTimer = null;
let searchSeq = 0;
let searchResults = [];

function closeSearch() {
  $('#search-pop').hidden = true;
  $('#search-pop').innerHTML = '';
  searchResults = [];
}

function renderSearch() {
  const pop = $('#search-pop');
  pop.innerHTML = searchResults.length
    ? searchResults.map((m, i) => `<div class="search-item ${i === 0 ? 'on' : ''}" data-i="${i}">
        <span class="tag">${m.tag || MARKET_LABEL[m.market]}</span>
        <span class="nm">${esc(nameOf(m))}</span><span class="code">${esc(codeOf(m))}</span>
        <button type="button" class="star ${isWatched(m) ? 'on' : ''}" title="${isWatched(m) ? '移出自选' : '加入自选'}" aria-label="自选">${ICON.star}</button>
      </div>`).join('')
    : '<p class="empty">没有找到，换个名字或代码试试</p>';
  pop.hidden = false;
}

function runSearch() {
  const q = $('#search').value.trim();
  clearTimeout(searchTimer);
  if (!q) { closeSearch(); return; }
  searchTimer = setTimeout(async () => {
    const seq = ++searchSeq;
    try {
      const data = await api('/api/resolve?q=' + encodeURIComponent(q));
      if (seq !== searchSeq) return;
      searchResults = data.matches || [];
      renderSearch();
    } catch { /* 搜索失败不打扰用户 */ }
  }, 220);
}

function pickSearch(index) {
  const item = searchResults[index];
  if (!item) return;
  $('#search').value = '';
  $('#search').blur();
  closeSearch();
  openStock(item);
}

/* ------------------------------------------------------------------ 对话 */
function scrollMessages() {
  const box = $('#messages');
  box.scrollTop = box.scrollHeight;
}

function addMessage(role, text) {
  const el = document.createElement('div');
  el.className = `msg ${role}`;
  el.innerHTML = '<div class="bubble"></div>';
  const bubble = el.firstChild;
  if (role === 'user') bubble.textContent = text;
  else bubble.innerHTML = `<div class="md">${mdToHtml(text)}</div>`;
  $('#messages').appendChild(el);
  scrollMessages();
  return { el, bubble, role, text, trace: [] };
}

function setFoot(msg, html) {
  let foot = $('.msg-foot', msg.el);
  if (!html) { if (foot) foot.remove(); return null; }
  if (!foot) {
    foot = document.createElement('div');
    foot.className = 'msg-foot';
    msg.el.appendChild(foot);
  }
  foot.innerHTML = html;
  return foot;
}

/* 手机上的"解读"卡片，内容和当前这条回答同步 */
function insightStep(text) {
  $('#insight').hidden = false;
  $('#insight-step').textContent = text || '';
}

function insightRender(html) {
  const body = $('#insight-body');
  body.innerHTML = html;
  body.classList.remove('clamp');
  const more = $('#insight-more');
  const limit = parseFloat(getComputedStyle(body).fontSize) * 9.4;
  const tooLong = body.scrollHeight > limit + 24;
  more.hidden = !tooLong;
  more.textContent = '展开全文';
  if (tooLong) body.classList.add('clamp');
}

async function readEvents(res, onEvent) {
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let cut;
    while ((cut = buffer.indexOf('\n\n')) >= 0) {
      const block = buffer.slice(0, cut);
      buffer = buffer.slice(cut + 2);
      for (const line of block.split('\n')) {
        if (line.startsWith('data:')) onEvent(JSON.parse(line.slice(5)));
      }
    }
  }
}

function setBusy(busy) {
  state.busy = busy;
  $('#mic').disabled = busy;
  $('#send').classList.toggle('stop', busy);       // 回答过程中，发送键变成"停止"
  $('#send').setAttribute('aria-label', busy ? '停止' : '发送');
  autoGrow();
}

/** 对话里一出数据，看板立刻跟着切过去 */
function applyBoard(event, turn) {
  if (event.view === 'compare') {
    turn.compared = true;
    openCompare(event.items || []);
  } else if (event.view === 'stock') {
    if (!turn.compared) openStock(event);
  } else if (event.view === 'table') {
    // 这一轮已经按要求打开了并排对比，就不让随后的列表把它顶掉
    if (turn.compared) state.table = event; else openTable(event);
  }
  scrollBoardTop();
}

async function ask(text) {
  const question = String(text || '').trim();
  if (!question) return;
  if (state.busy) { toast('上一个问题还在回答，稍等一下'); return; }
  setBusy(true);
  closeChat();
  stopSpeaking();
  state.abort = new AbortController();

  addMessage('user', question);
  state.history.push({ role: 'user', text: question });
  const msg = addMessage('assistant', '');
  setFoot(msg, '<span class="spinner"></span><span>正在理解问题</span>');
  insightStep('正在理解问题');
  insightRender('');

  const turn = { compared: false };
  let answer = '';
  let scheduled = false;
  const paint = () => {
    scheduled = false;
    const html = mdToHtml(answer);
    $('.md', msg.bubble).innerHTML = html;
    insightRender(html);
    scrollMessages();
  };
  const schedule = () => {
    if (!scheduled) { scheduled = true; requestAnimationFrame(paint); }
  };

  try {
    const res = await fetch(window.location.origin + '/api/chat/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message: question, session_id: state.sessionId }),
      signal: state.abort.signal,
    });
    if (res.status === 401) { window.location.reload(); return; }
    if (!res.ok || !res.body) throw new Error(`服务器开小差了（${res.status}）`);

    await readEvents(res, (event) => {
      if (event.type === 'step') {
        setFoot(msg, `<span class="spinner"></span><span>${esc(event.text)}</span>`);
        insightStep(event.text);
      } else if (event.type === 'trace') {
        msg.trace.push(event.trace);
      } else if (event.type === 'board') {
        applyBoard(event, turn);
      } else if (event.type === 'watchlist') {
        loadWatch();
      } else if (event.type === 'delta') {
        answer += event.text;
        schedule();
      } else if (event.type === 'reset') {
        answer = '';
        schedule();
      } else if (event.type === 'done') {
        answer = event.answer;
        msg.trace = event.trace || msg.trace;
        schedule();
      } else if (event.type === 'error') {
        throw new Error(event.message);
      }
    });

    if (!answer) throw new Error('没有收到回答，请再试一次');
    msg.text = answer;
    state.history.push({ role: 'assistant', text: answer });
    state.lastTrace = msg.trace;
    insightStep('');
    const foot = setFoot(msg, msg.trace.length
      ? `<button type="button" class="link-btn">调用了 ${msg.trace.length} 次智能体 · 看链路</button>` : '');
    if (foot) $('.link-btn', foot).addEventListener('click', () => openTech(msg.trace));
    speak(firstLine(answer));
  } catch (err) {
    const stopped = err.name === 'AbortError';
    insightStep('');
    if (stopped && answer) {
      // 已经出了一部分回答：留着，标一下是被打断的
      state.history.push({ role: 'assistant', text: answer });
      setFoot(msg, '<span>已停止</span>');
    } else {
      msg.el.className = 'msg error';
      msg.bubble.textContent = stopped ? '已停止' : '出错了：' + err.message;
      insightRender(`<p>${esc(msg.bubble.textContent)}</p>`);
      const foot = setFoot(msg, '<button type="button" class="link-btn">重试</button>');
      $('.link-btn', foot).addEventListener('click', () => { msg.el.remove(); ask(question); });
    }
  } finally {
    state.abort = null;
    store.set('msgs', state.history.slice(-24));
    setBusy(false);
    scrollMessages();
  }
}

function openChat() {
  $('#chat').classList.add('open');
  $('#chat-backdrop').hidden = false;
  scrollMessages();
}

function closeChat() {
  $('#chat').classList.remove('open');
  $('#chat-backdrop').hidden = true;
}

function greet() {
  addMessage('assistant',
    `${USER.display_name}，想看哪只股票直接说名字，比如"看看英伟达"。\n\n` +
    '还可以说"把它加到自选"，或者"对比英伟达和台积电"。');
}

function clearChat() {
  state.history = [];
  state.sessionId = newSessionId();   // 换一个会话，后端的上下文也随之清空
  store.set('sid', state.sessionId);
  store.set('msgs', []);
  $('#messages').innerHTML = '';
  $('#insight').hidden = true;
  greet();
}

/** 快捷问题跟着自选股变：有自选就拿自选举例，没有就教怎么加 */
function renderQuick() {
  const names = state.watch.filter((q) => !q.is_index).map(nameOf);
  const list = ['今天大盘怎么样'];
  if (names.length) list.push('我的自选股今天怎么样', '自选股里哪只跌到布林下轨了');
  else list.push('把英伟达加到自选');
  if (names.length >= 2) list.push(`对比${names[0]}和${names[1]}`);
  list.push('美股七巨头谁最强');
  $('#quick').innerHTML =
    '<button type="button" class="open-chat">对话记录</button>' +
    list.map((q) => `<button type="button" data-q="${esc(q)}">${esc(q)}</button>`).join('');
}

function autoGrow() {
  const input = $('#input');
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, 120) + 'px';
  $('#send').classList.toggle('ready', !state.busy && !!input.value.trim());
}

function submitInput() {
  if (state.busy) {                    // 发送键此时是"停止"
    if (state.abort) state.abort.abort();
    return;
  }
  const input = $('#input');
  const text = input.value;
  if (!text.trim()) return;
  input.value = '';
  autoGrow();
  unlockTts();
  if (isMobile()) input.blur();
  ask(text);
}

/* ------------------------------------------------------------------ 技术细节 */
function renderTrace(trace) {
  $('#trace').innerHTML = trace && trace.length
    ? trace.map((t) => `<div class="step">
        <span class="arrow">Client →</span><b>${esc(t.service_name)}</b><code>${esc(t.skill)}</code>
        <span class="${t.state === 'completed' ? 'ok' : 'bad'}">${esc(t.state)}</span>
        <span class="ms">${t.ms} ms</span>
        ${(t.progress || []).length ? `<span class="note">${esc(t.progress.join(' / '))}</span>` : ''}
      </div>`).join('')
    : '<span class="muted">这次回答没有调用智能体</span>';
}

async function openTech(trace) {
  const dialog = $('#tech');
  renderTrace(trace || state.lastTrace);
  if (dialog.showModal) dialog.showModal(); else dialog.setAttribute('open', '');
  try {
    const data = await api('/api/services');
    $('#agents').innerHTML = data.services.map((s) => `
      <div class="agent ${s.online ? '' : 'off'}" title="${esc(s.description || s.error || '')}">
        <span class="state"></span><b>${esc(s.name)}</b>
        <small>${s.online ? `${s.skills.length} 个技能 · A2A ${esc(s.protocolVersion)}${s.streaming ? ' · 流式' : ''}` : '离线'}</small>
      </div>`).join('');
  } catch {
    $('#agents').innerHTML = '<span class="muted">连不上后端</span>';
  }
}

/* ------------------------------------------------------------------ 主题 / 手机适配 */
function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  $('#theme-color').setAttribute('content', cssVar('--panel'));
  // 图表颜色是创建时定的，换主题直接重建
  if (mainChart) { mainChart.rebuild(); renderLegend(null); }
  if (currentView() === 'compare') renderCompare();
}

function watchDock() {
  // 手机上底部对话栏是悬浮的，页面要给它让出同样高的空白
  const dock = $('#chat');
  const sync = () => {
    if (!dock.classList.contains('open')) {
      document.documentElement.style.setProperty('--dock-h', dock.offsetHeight + 'px');
    }
  };
  new ResizeObserver(sync).observe(dock);
  sync();

  // 键盘弹出时把对话栏顶到键盘上面
  const vv = window.visualViewport;
  if (!vv) return;
  const lift = () => {
    const covered = Math.max(0, window.innerHeight - vv.height - vv.offsetTop);
    document.documentElement.style.setProperty('--kb', (isMobile() ? covered : 0) + 'px');
  };
  vv.addEventListener('resize', lift);
  vv.addEventListener('scroll', lift);
}

/* ------------------------------------------------------------------ 事件绑定 */
function bind() {
  // 对话
  $('#composer').addEventListener('submit', (e) => { e.preventDefault(); submitInput(); });
  $('#input').addEventListener('input', autoGrow);
  $('#input').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); if (!state.busy) submitInput(); }
  });
  $('#mic').addEventListener('click', startVoice);
  $('#voice-cancel').addEventListener('click', cancelVoice);
  $('#voice-done').addEventListener('click', finishVoice);
  $('#quick').addEventListener('click', (e) => {
    const btn = e.target.closest('button');
    if (!btn) return;
    if (btn.classList.contains('open-chat')) { openChat(); return; }
    unlockTts();
    ask(btn.dataset.q);
  });
  $('#chat-close').addEventListener('click', closeChat);
  $('#chat-backdrop').addEventListener('click', closeChat);
  $('#chat-clear').addEventListener('click', clearChat);
  $('#insight-open').addEventListener('click', openChat);
  $('#insight-more').addEventListener('click', () => {
    const clamped = $('#insight-body').classList.toggle('clamp');
    $('#insight-more').textContent = clamped ? '展开全文' : '收起';
  });

  // 左栏
  $('#index-list').addEventListener('click', onSideClick);
  $('#watch-list').addEventListener('click', onSideClick);
  $('#side').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && e.target.classList.contains('item')) e.target.click();
  });
  bindDrag();
  $('#btn-overview').addEventListener('click', openOverview);
  $('#btn-pick').addEventListener('click', () => setPicking(!state.picking));
  $('#pick-cancel').addEventListener('click', () => setPicking(false));
  $('#pick-go').addEventListener('click', () => {
    const items = state.picked.slice();
    setPicking(false);
    openCompare(items);
  });

  // 搜索
  $('#search').addEventListener('input', runSearch);
  $('#search').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); pickSearch(0); }
    if (e.key === 'Escape') { $('#search').value = ''; closeSearch(); }
  });
  $('#search-pop').addEventListener('click', async (e) => {
    const el = e.target.closest('.search-item');
    if (!el) return;
    const index = Number(el.dataset.i);
    if (e.target.closest('.star')) {
      await toggleWatch(searchResults[index]);
      if (searchResults.length) renderSearch();
      return;
    }
    pickSearch(index);
  });
  document.addEventListener('click', (e) => {
    if (!e.target.closest('#search-box')) closeSearch();
    if (!e.target.closest('#user-pop') && !e.target.closest('#btn-user')) $('#user-pop').hidden = true;
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === '/' && !/^(INPUT|TEXTAREA)$/.test(document.activeElement.tagName)) {
      e.preventDefault();
      setPage('watch');
      $('#search').focus();
    }
  });

  // 单只股票
  $('#stock-head').addEventListener('click', (e) => {
    if (e.target.closest('#star-btn') && state.chartData) toggleWatch(state.chartData);
    if (e.target.closest('#back-btn')) {
      if (state.back === 'compare') { showView('compare'); renderCompare(); }
      else showView('table');
    }
  });
  $('#period-seg').addEventListener('click', (e) => {
    const btn = e.target.closest('button');
    if (!btn || btn.dataset.period === state.period || !state.focus) return;
    state.period = btn.dataset.period;
    syncChartControls();
    openStock(state.focus, { back: state.back, force: true });
  });
  $('#range-seg').addEventListener('click', (e) => {
    const btn = e.target.closest('button');
    if (!btn || !mainChart) return;
    state.range = Number(btn.dataset.range);
    store.set('range', state.range);
    mainChart.setRange(state.range);
    syncChartControls();
  });
  $('#layer-toggles').addEventListener('click', (e) => {
    const btn = e.target.closest('.tog');
    if (!btn || !mainChart) return;
    state.layers[btn.dataset.layer] = !state.layers[btn.dataset.layer];
    store.set('layers', state.layers);
    mainChart.applyLayers(state.layers);
    syncChartControls();
    renderLegend(null);
  });
  $('#sub-seg').addEventListener('click', (e) => {
    const btn = e.target.closest('button');
    if (!btn || !mainChart) return;
    state.sub = btn.dataset.sub;
    store.set('sub', state.sub);
    mainChart.setSub(state.sub);
    syncChartControls();
    renderLegend(null);
  });

  // 对比
  $('#cmp-mode').addEventListener('click', (e) => {
    const btn = e.target.closest('button');
    if (!btn) return;
    state.compare.mode = btn.dataset.mode;
    store.set('cmpMode', state.compare.mode);
    renderCompare();
  });
  $('#cmp-range').addEventListener('click', (e) => {
    const btn = e.target.closest('button');
    if (!btn) return;
    state.compare.range = Number(btn.dataset.range);
    store.set('cmpRange', state.compare.range);
    renderCompare();
  });
  $('#cmp-exit').addEventListener('click', exitCompare);
  $('#cmp-grid').addEventListener('click', (e) => {
    const cell = e.target.closest('.cell');
    if (!cell) return;
    const index = Number(cell.dataset.i);
    const cmp = state.compare;
    if (e.target.closest('.cell-x')) {
      cmp.items.splice(index, 1);
      cmp.data.splice(index, 1);
      if (cmp.items.length) renderCompare(); else exitCompare();
    } else if (e.target.closest('.cell-name')) {
      openStock(cmp.data[index] && !cmp.data[index].error ? cmp.data[index] : cmp.items[index], { back: 'compare' });
    }
  });

  // 列表
  $('#rows').addEventListener('click', (e) => {
    const row = e.target.closest('.row');
    const item = row && state.table.items.find((i) => keyOf(i) === row.dataset.key);
    if (item) openStock(item, { back: 'table' });
  });
  $('#table-compare').addEventListener('click', () => {
    if (state.table) openCompare(state.table.items, { title: state.table.title, from: 'table' });
  });

  // 顶栏
  $('#page-seg').addEventListener('click', (e) => {
    const btn = e.target.closest('button');
    if (btn) { setPage(btn.dataset.page); window.scrollTo({ top: 0 }); }
  });
  const flipTheme = () => {
    const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    store.set('theme', next);
    applyTheme(next);
  };
  $('#btn-theme').addEventListener('click', flipTheme);
  // 手机顶栏放不下，这两个入口收在账号菜单里
  $('#menu-theme').addEventListener('click', () => { $('#user-pop').hidden = true; flipTheme(); });
  $('#menu-tech').addEventListener('click', () => { $('#user-pop').hidden = true; openTech(); });
  $('#btn-tts').addEventListener('click', () => {
    state.tts = !state.tts;
    store.set('tts', state.tts);
    $('#btn-tts').setAttribute('aria-pressed', String(state.tts));
    if (state.tts) { state.ttsUnlocked = true; speak('已打开朗读'); } else stopSpeaking();
    toast(state.tts ? '已打开朗读：回答的第一句会念出来' : '已关闭朗读');
  });
  $('#btn-tech').addEventListener('click', () => openTech());
  $('#tech-close').addEventListener('click', () => $('#tech').close());
  $('#tech').addEventListener('click', (e) => { if (e.target === $('#tech')) $('#tech').close(); });
  $('#btn-chat').addEventListener('click', () => {
    const hidden = document.body.classList.toggle('chat-hidden');
    store.set('chatHidden', hidden);
    $('#btn-chat').setAttribute('aria-pressed', String(!hidden));
  });
  $('#btn-user').addEventListener('click', () => { $('#user-pop').hidden = !$('#user-pop').hidden; });
  $('#btn-logout').addEventListener('click', async () => {
    await fetch(window.location.origin + '/api/logout', { method: 'POST' }).catch(() => {});
    window.location.reload();
  });

  document.addEventListener('visibilitychange', () => { if (!document.hidden) tick(); });
}

function tick() {
  loadIndexes();
  loadWatch();
  refreshFocus();
}

/* ------------------------------------------------------------------ 启动 */
function init() {
  bind();
  $('#btn-user').textContent = USER.display_name;
  $('#user-who').textContent = `账号：${USER.username}`;
  $('#btn-tts').setAttribute('aria-pressed', String(state.tts));
  $('#theme-color').setAttribute('content', cssVar('--panel'));
  $('#metrics-box').open = false;
  if (store.get('chatHidden', false)) {
    document.body.classList.add('chat-hidden');
    $('#btn-chat').setAttribute('aria-pressed', 'false');
  }
  syncChartControls();
  renderSide();
  renderQuick();

  if (state.history.length) state.history.forEach((m) => addMessage(m.role, m.text));
  else greet();

  watchDock();
  api('/api/config').then((cfg) => { state.asr = !!cfg.asr; }).catch(() => {});
  loadIndexes();
  loadWatch();
  setInterval(() => { if (!document.hidden) tick(); }, 60000);

  // 有上次看的股票就接着看，否则先看大盘
  if (state.focus) openStock(state.focus);
  else openOverview();
}

init();
