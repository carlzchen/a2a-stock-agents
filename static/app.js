/* 看盘台 —— 前端逻辑（原生 JS + Lightweight Charts，无构建链）
 *
 * 三件事：
 *   1. 看板：K 线 + 指标 / 列表 / 指标对比，三种视图
 *   2. 对话：流式接收后端事件，回答边出边显示，看板跟着工具结果实时切换
 *   3. 语音：按一下说话 -> 录成 16k WAV -> /api/asr 转文字 -> 自动发送
 */
'use strict';

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const LC = window.LightweightCharts;
const mobileQuery = window.matchMedia('(max-width: 899px)');
const isMobile = () => mobileQuery.matches;

const store = {
  get(key, fallback) {
    try {
      const raw = localStorage.getItem('a2a.' + key);
      return raw === null ? fallback : JSON.parse(raw);
    } catch {
      return fallback;
    }
  },
  set(key, value) {
    try { localStorage.setItem('a2a.' + key, JSON.stringify(value)); } catch { /* 隐私模式下写不进去，忽略 */ }
  },
};

const QUICK = [
  '今天自选股怎么样',
  '自选股里哪只跌到布林下轨了',
  '自选股里量比最高的是哪只',
  '美股七巨头谁最强',
  '看看茅台',
];

const newSessionId = () => 'web-' + Math.random().toString(36).slice(2, 10);

const state = {
  sessionId: store.get('sid', null) || newSessionId(),
  market: store.get('market', 'cn'),
  focus: store.get('focus', { market: 'cn', symbol: '600519' }),
  range: store.get('range', 130),
  layers: store.get('layers', { boll: true, ma: !isMobile(), td: true }),
  tts: store.get('tts', false),
  ttsUnlocked: false,
  asr: false,
  busy: false,
  chartData: null,
  chartLoadedAt: 0,
  table: null,          // 当前的列表 / 对比数据；打开单只股票后可以返回
  history: store.get('msgs', []),
  lastTrace: [],
};
store.set('sid', state.sessionId);

/* ------------------------------------------------------------------ 工具 */
async function api(path, options) {
  const res = await fetch(window.location.origin + path, options);
  const raw = await res.text();
  let data;
  try {
    data = raw ? JSON.parse(raw) : {};
  } catch {
    throw new Error('服务器返回异常');
  }
  if (!res.ok) throw new Error(data.detail || data.error || `HTTP ${res.status}`);
  return data;
}

function esc(text) {
  return String(text ?? '').replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

/** 把模型返回的 Markdown 渲染成 HTML，并去掉可能注入的脚本 */
function mdToHtml(text) {
  const html = marked.parse(String(text ?? ''));
  return html
    .replace(/<script[\s\S]*?<\/script>/gi, '')
    .replace(/<iframe[\s\S]*?<\/iframe>/gi, '')
    .replace(/\son\w+\s*=\s*("[^"]*"|'[^']*'|[^\s>]+)/gi, '')
    .replace(/javascript:/gi, '');
}

function fmt(value, digits = 2) {
  if (value === null || value === undefined || value === '') return '-';
  const num = Number(value);
  return Number.isFinite(num) ? num.toFixed(digits) : '-';
}

function signed(value, digits = 2) {
  const num = Number(value);
  if (value === null || value === undefined || !Number.isFinite(num)) return '-';
  return (num > 0 ? '+' : '') + num.toFixed(digits);
}

function signClass(value) {
  const num = Number(value);
  if (value === null || value === undefined || !Number.isFinite(num) || num === 0) return '';
  return num > 0 ? 'pos' : 'neg';
}

// 行情源里有些名字带空格（"五 粮 液"），显示时去掉
const cleanName = (name) => String(name || '').replace(/(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fffA-Za-z])/g, '');
const plainSymbol = (symbol) => String(symbol || '').toUpperCase().replace(/^(SH|SZ|BJ)(?=\d{6}$)/, '');
const marketLabel = (market) => (market === 'cn' ? 'A股' : '美股');
const cssVar = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

function hexAlpha(hex, alpha) {
  const m = /^#?([0-9a-f]{6})$/i.exec(hex);
  if (!m) return hex;
  const n = parseInt(m[1], 16);
  return `rgba(${n >> 16}, ${(n >> 8) & 255}, ${n & 255}, ${alpha})`;
}

function bigNumber(value) {
  const num = Number(value);
  if (!value || !Number.isFinite(num)) return '-';
  if (num >= 1e12) return (num / 1e12).toFixed(2) + ' 万亿';
  if (num >= 1e8) return (num / 1e8).toFixed(0) + ' 亿';
  return num.toFixed(0);
}

let toastTimer = null;
function toast(text, ms = 2600) {
  const box = $('#toast');
  box.textContent = text;
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { box.hidden = true; }, ms);
}

/* ------------------------------------------------------------------ K 线图 */
const chart = { api: null, series: {}, markers: null, rows: [] };
const LINE_COLORS = { boll: '#8b7cf6', ma5: '#f59e0b', ma10: '#06b6d4', ma60: '#ec4899' };

function chartOptions() {
  const muted = cssVar('--muted');
  return {
    autoSize: true,
    layout: {
      background: { type: 'solid', color: cssVar('--surface') },
      textColor: muted,
      fontSize: 12,
      fontFamily: cssVar('--font'),
      attributionLogo: false,   // 署名放在"技术细节"里
      panes: { separatorColor: cssVar('--line'), enableResize: false },
    },
    grid: { vertLines: { visible: false }, horzLines: { color: cssVar('--grid') } },
    rightPriceScale: { borderVisible: false },
    timeScale: { borderVisible: false, rightOffset: 2, minBarSpacing: 1.5 },
    crosshair: {
      mode: LC.CrosshairMode.Normal,
      vertLine: { color: muted, labelBackgroundColor: cssVar('--text') },
      horzLine: { color: muted, labelBackgroundColor: cssVar('--text') },
    },
    localization: { locale: 'zh-CN', dateFormat: 'yyyy-MM-dd' },
    // 手机上竖着滑是翻页面，横着滑才是拖 K 线
    handleScroll: { vertTouchDrag: false },
  };
}

function buildChart() {
  if (chart.api) chart.api.remove();
  const api_ = LC.createChart($('#chart'), chartOptions());
  const up = cssVar('--up');
  const down = cssVar('--down');
  const quiet = { priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false };
  const line = (color, extra = {}, pane = 0) =>
    api_.addSeries(LC.LineSeries, { color, lineWidth: 1, ...quiet, ...extra }, pane);

  const s = {};
  s.candle = api_.addSeries(LC.CandlestickSeries, {
    upColor: up, downColor: down, borderUpColor: up, borderDownColor: down, wickUpColor: up, wickDownColor: down,
    priceLineColor: cssVar('--muted'),
  });
  s.bollUpper = line(LINE_COLORS.boll, { lineStyle: LC.LineStyle.Dashed });
  s.bollMid = line(hexAlpha(LINE_COLORS.boll, 0.55));
  s.bollLower = line(LINE_COLORS.boll, { lineStyle: LC.LineStyle.Dashed });
  s.ma5 = line(LINE_COLORS.ma5);
  s.ma10 = line(LINE_COLORS.ma10);
  s.ma60 = line(LINE_COLORS.ma60);
  s.volume = api_.addSeries(LC.HistogramSeries, { priceFormat: { type: 'volume' }, ...quiet }, 1);
  s.rsi = api_.addSeries(LC.LineSeries, {
    color: cssVar('--accent'), lineWidth: 2, priceLineVisible: false, crosshairMarkerVisible: false,
    priceFormat: { type: 'price', precision: 1, minMove: 0.1 },
    autoscaleInfoProvider: () => ({ priceRange: { minValue: 0, maxValue: 100 } }),
  }, 2);
  for (const level of [70, 30]) {
    s.rsi.createPriceLine({
      price: level, color: cssVar('--muted'), lineWidth: 1, lineStyle: LC.LineStyle.Dotted, axisLabelVisible: false, title: '',
    });
  }

  const panes = api_.panes();
  if (panes.length === 3) {
    panes[0].setStretchFactor(6);
    panes[1].setStretchFactor(1.3);
    panes[2].setStretchFactor(2);
  }

  chart.api = api_;
  chart.series = s;
  chart.markers = LC.createSeriesMarkers(s.candle, []);
  api_.subscribeCrosshairMove((param) => {
    const index = param && param.logical != null ? Math.round(param.logical) : -1;
    renderLegend(index >= 0 && index < chart.rows.length ? index : chart.rows.length - 1);
  });
}

function setChartData(data) {
  if (!chart.api) buildChart();
  const rows = [];
  const keep = [];           // rows 在原数组里的下标，指标序列按它对齐
  let lastDate = '';
  (data.rows || []).forEach((r, i) => {
    const date = String(r.date || '').slice(0, 10);
    if (!date || date <= lastDate) return;   // 图表库要求时间严格递增
    lastDate = date;
    rows.push({ ...r, date });
    keep.push(i);
  });
  chart.rows = rows;
  chart.ind = (data.indicators || {}).series || {};
  chart.keep = keep;

  const s = chart.series;
  const up = cssVar('--up');
  const down = cssVar('--down');
  const pick = (arr) => rows.map((r, i) => {
    const v = arr ? arr[keep[i]] : null;
    return v == null ? { time: r.date } : { time: r.date, value: v };
  });

  s.candle.setData(rows.map((r) => ({
    time: r.date,
    open: r.open ?? r.close,
    high: r.high ?? Math.max(r.open ?? r.close, r.close),
    low: r.low ?? Math.min(r.open ?? r.close, r.close),
    close: r.close,
  })));
  const boll = chart.ind.boll || {};
  const ma = chart.ind.ma || {};
  s.bollUpper.setData(pick(boll.upper));
  s.bollMid.setData(pick(boll.mid));
  s.bollLower.setData(pick(boll.lower));
  s.ma5.setData(pick(ma.ma5));
  s.ma10.setData(pick(ma.ma10));
  s.ma60.setData(pick(ma.ma60));
  s.volume.setData(rows.map((r) => ({
    time: r.date,
    value: r.volume ?? 0,
    color: hexAlpha(r.close >= (r.open ?? r.close) ? up : down, 0.5),
  })));
  s.rsi.setData(pick(chart.ind.rsi));

  applyLayers();
  applyRange();
  renderLegend(rows.length - 1);
}

function applyLayers() {
  const s = chart.series;
  if (!s.candle) return;
  const { boll, ma, td } = state.layers;
  for (const key of ['bollUpper', 'bollMid', 'bollLower']) s[key].applyOptions({ visible: boll });
  for (const key of ['ma5', 'ma10', 'ma60']) s[key].applyOptions({ visible: ma });

  // 神奇九转：只在"第 9 根"那一天打标记
  const marks = [];
  if (td && chart.ind && chart.ind.td) {
    chart.rows.forEach((r, i) => {
      const item = chart.ind.td[chart.keep[i]];
      if (!item || item.count !== 9) return;
      const buy = item.direction === 'buy';
      marks.push({
        time: r.date,
        position: buy ? 'belowBar' : 'aboveBar',
        shape: buy ? 'arrowUp' : 'arrowDown',
        color: buy ? cssVar('--up') : cssVar('--down'),
        text: '9',
      });
    });
  }
  chart.markers.setMarkers(marks);
  $$('#layer-toggles .tog').forEach((btn) => btn.classList.toggle('on', !!state.layers[btn.dataset.layer]));
}

function applyRange() {
  const total = chart.rows.length;
  if (!chart.api || !total) return;
  const span = Math.min(state.range, total);
  chart.api.timeScale().setVisibleLogicalRange({ from: total - span - 0.5, to: total + 1.5 });
  $$('#range-seg button').forEach((btn) => btn.classList.toggle('on', Number(btn.dataset.range) === state.range));
}

function renderLegend(index) {
  const row = chart.rows[index];
  if (!row) { $('#legend').innerHTML = ''; return; }
  const prev = chart.rows[index - 1];
  const pct = prev ? ((row.close - prev.close) / prev.close) * 100 : null;
  const at = (arr) => (arr ? arr[chart.keep[index]] : null);
  const ind = chart.ind || {};
  const boll = ind.boll || {};
  const ma = ind.ma || {};
  const dot = (color) => `<span class="dot" style="background:${color}"></span>`;
  const parts = [
    `<span><b>${esc(row.date)}</b></span>`,
    `<span>开 <b>${fmt(row.open)}</b> 高 <b>${fmt(row.high)}</b> 低 <b>${fmt(row.low)}</b> 收 <b class="${signClass(pct)}">${fmt(row.close)}</b>` +
      (pct == null ? '' : ` <b class="${signClass(pct)}">${signed(pct)}%</b>`) + '</span>',
  ];
  if (state.layers.boll && at(boll.upper) != null) {
    parts.push(`<span>${dot(LINE_COLORS.boll)}布林 <b>${fmt(at(boll.upper))}</b> / <b>${fmt(at(boll.mid))}</b> / <b>${fmt(at(boll.lower))}</b></span>`);
  }
  if (state.layers.ma) {
    for (const key of ['ma5', 'ma10', 'ma60']) {
      if (at(ma[key]) != null) parts.push(`<span>${dot(LINE_COLORS[key])}${key.toUpperCase()} <b>${fmt(at(ma[key]))}</b></span>`);
    }
  }
  if (at(ind.rsi) != null) parts.push(`<span>${dot(cssVar('--accent'))}RSI <b>${fmt(at(ind.rsi), 1)}</b></span>`);
  $('#legend').innerHTML = parts.join('');
}

function setChartState(text) {
  $('#view-stock').classList.toggle('loading', text.startsWith('正在'));
  const box = $('#chart-state');
  box.hidden = !text;
  box.textContent = text || '';
}

/* ------------------------------------------------------------------ 单只股票视图 */
function renderStockHead({ market, symbol, name, rows }) {
  const code = plainSymbol(symbol);
  const title = name && name !== code ? cleanName(name) : code;
  const last = rows && rows[rows.length - 1];
  const prev = rows && rows[rows.length - 2];
  const change = last && prev ? last.close - prev.close : null;
  const pct = change != null && prev.close ? (change / prev.close) * 100 : null;
  const back = state.table
    ? `<button type="button" class="back-btn" id="back-btn"><svg viewBox="0 0 24 24"><path d="m14 6-6 6 6 6"/></svg>返回列表</button>`
    : '';
  const quote = last
    ? `<span class="stock-price ${signClass(pct)}">${fmt(last.close)}</span>
       <span class="pill ${signClass(pct)}">${signed(change)}　${signed(pct)}%</span>
       <span class="stock-date">${esc(String(last.date).slice(0, 10))} 收盘</span>`
    : `<span class="stock-date">正在取数…</span>`;
  $('#stock-head').innerHTML = `
    <div class="stock-id">
      ${back}
      <span class="stock-name">${esc(title)}</span>
      <span class="mkt">${marketLabel(market)}</span>
      ${title === code ? '' : `<span class="stock-code">${esc(code)}</span>`}
    </div>
    <div class="stock-quote">${quote}</div>`;
  const backBtn = $('#back-btn');
  if (backBtn) backBtn.addEventListener('click', () => showView('table'));
  document.title = `${title} · 看盘台`;
}

/** 把指标读数翻译成一句大白话 + 四个读数格子 */
function renderVerdict(ind) {
  const boll = ind.boll || {};
  const rsi = ind.rsi || {};
  const ma = ind.ma || {};
  const td = ind.td || {};

  let score = 0;
  if (ma.above_ma20 === true) score += 1; else if (ma.above_ma20 === false) score -= 1;
  if (ma.bull_align === true) score += 1; else if (ma.bull_align === false) score -= 1;
  if (rsi.value >= 55) score += 1; else if (rsi.value <= 45) score -= 1;
  const tone = score >= 2 ? 'strong' : score <= -2 ? 'weak' : 'flat';
  const title = { strong: '走势偏强', weak: '走势偏弱', flat: '震荡整理' }[tone];

  const nearLower = boll.dist_to_lower_pct != null && boll.dist_to_lower_pct <= 1;
  const nearUpper = boll.dist_to_upper_pct != null && boll.dist_to_upper_pct >= -1;
  const notes = [];
  if (ma.above_ma20 != null) notes.push(ma.above_ma20 ? '股价在 20 日均线上方' : '股价在 20 日均线下方');
  if (ma.bull_align != null) notes.push(ma.bull_align ? '短期均线向上' : '短期均线向下');
  if (nearLower) notes.push('已经碰到布林下轨，属于超跌位置');
  else if (nearUpper) notes.push('已经碰到布林上轨，短线有压力');
  if (rsi.value < 30) notes.push('RSI 进入超卖区');
  else if (rsi.value > 70) notes.push('RSI 进入超买区，偏热');
  if (td.count >= 9) notes.push(td.direction === 'buy' ? '九转买入结构走完，留意反弹' : '九转卖出结构走完，留意回落');

  const position = {
    跌破下轨: '跌破下轨', 下轨与中轨之间: '中轨下方', 中轨与上轨之间: '中轨上方', 突破上轨: '突破上轨',
  }[boll.position] || '-';
  const tiles = [
    {
      label: '布林带位置', value: position, hit: nearLower || nearUpper,
      // 离哪条轨近就报哪条
      sub: boll.lower == null ? '' : (boll.percent_b ?? 0.5) < 0.5
        ? `距下轨 ${fmt(Math.abs(boll.dist_to_lower_pct), 1)}%`
        : `距上轨 ${fmt(Math.abs(boll.dist_to_upper_pct), 1)}%`,
    },
    { label: `RSI(${rsi.n || 14})`, value: fmt(rsi.value, 1), hit: rsi.value < 30 || rsi.value > 70, sub: rsi.zone || '' },
    {
      label: '均线', value: ma.bull_align == null ? '-' : ma.bull_align ? '多头排列' : '空头排列', hit: false,
      sub: ma.ma20 == null ? '' : `20 日线 ${fmt(ma.ma20)}`,
    },
    {
      label: '神奇九转', hit: td.count >= 9,
      value: td.direction ? `${td.direction === 'buy' ? '买入' : '卖出'}第 ${td.count} 根` : '无结构',
      sub: td.count >= 9 ? '结构已完成' : '连续 9 根成结构',
    },
  ];

  $('#verdict').className = `card verdict tone-${tone}`;
  $('#verdict').innerHTML = `
    <div class="verdict-main">
      <div class="verdict-title"><span class="tone-dot"></span>${title}</div>
      <div class="verdict-text">${esc(notes.join('；'))}${notes.length ? '。' : ''}</div>
    </div>
    <div class="tiles">${tiles.map((t) => `
      <div class="tile ${t.hit ? 'hit' : ''}">
        <div class="tile-label">${esc(t.label)}</div>
        <div class="tile-value">${esc(t.value)}</div>
        <div class="tile-sub">${esc(t.sub)}</div>
      </div>`).join('')}
    </div>`;
}

function renderMetrics(ind) {
  const boll = ind.boll || {};
  const ma = ind.ma || {};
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
    ['神奇九转', esc((ind.td || {}).label || '-')],
    ['K 线根数', ind.bars ?? '-'],
  ];
  $('#metrics').innerHTML = items
    .map(([k, v]) => `<div class="metric"><span>${k}</span><span>${v}</span></div>`)
    .join('');
}

let chartToken = 0;
async function openStock(market, symbol, { name = '', keepTable = false } = {}) {
  if (!keepTable) state.table = null;
  showView('stock');
  const same = state.chartData && state.chartData.market === market &&
    plainSymbol(state.chartData.symbol) === plainSymbol(symbol);
  state.focus = { market, symbol: plainSymbol(symbol) };
  store.set('focus', state.focus);
  markActiveChip();

  if (same && Date.now() - state.chartLoadedAt < 60000) {
    renderStockHead(state.chartData);   // 只需要刷新"返回列表"按钮
    return;
  }
  const token = ++chartToken;
  renderStockHead({ market, symbol, name, rows: null });
  setChartState('正在取数…');
  try {
    const data = await api(`/api/chart?symbol=${encodeURIComponent(symbol)}&market=${market}`);
    if (token !== chartToken) return;
    state.chartData = data;
    state.chartLoadedAt = Date.now();
    renderStockHead(data);
    renderVerdict(data.indicators || {});
    renderMetrics(data.indicators || {});
    setChartData(data);
    setChartState('');
  } catch (err) {
    if (token !== chartToken) return;
    setChartState('没取到数据：' + err.message);
  }
}

/* ------------------------------------------------------------------ 列表 / 对比视图 */
function rowHtml(kind, item) {
  const code = plainSymbol(item.symbol || item.code);
  const tags = [];
  let hit = false;
  let price = '';
  const tag = (label, value, isHit = false) => {
    if (isHit) hit = true;
    tags.push(`<span class="tag ${isHit ? 'hit' : ''}">${label} <b>${value}</b></span>`);
  };

  if (kind === 'indicators') {
    const nearLower = item.dist_to_lower_pct != null && item.dist_to_lower_pct <= 1;
    const nearUpper = item.dist_to_upper_pct != null && item.dist_to_upper_pct >= -1;
    if (nearLower) tag('布林', `触及下轨（${signed(item.dist_to_lower_pct, 1)}%）`, true);
    else if (nearUpper) tag('布林', `触及上轨（${signed(item.dist_to_upper_pct, 1)}%）`, true);
    else if (item.boll_position) tag('布林', `${esc(item.boll_position)} · 距下轨 ${fmt(item.dist_to_lower_pct, 1)}%`);
    if (item.rsi != null) tag('RSI', `${fmt(item.rsi, 1)} ${esc(item.rsi_zone || '')}`, item.rsi < 30 || item.rsi > 70);
    if (item.td_label) tag('九转', esc(item.td_label), item.td_count >= 9);
    price = `<div class="num">${fmt(item.price)}</div><div class="sub">${esc(String(item.date || '').slice(5, 10))} 收盘</div>`;
  } else if (kind === 'fundamentals') {
    if (item.forward_pe != null) tag('预期PE', fmt(item.forward_pe, 1));
    if (item.trailing_pe != null) tag('PE(TTM)', fmt(item.trailing_pe, 1));
    if (item.sector) tag('行业', esc(item.sector));
    price = `<div class="num">${bigNumber(item.market_cap)}</div><div class="sub">市值（美元）</div>`;
  } else {
    if (item.turnover_rate != null) tag('换手', fmt(item.turnover_rate) + '%');
    if (item.volume_ratio != null) tag('量比', fmt(item.volume_ratio));
    if (item.pe_dynamic != null) tag('动态PE', fmt(item.pe_dynamic, 1));
    price = item.price == null
      ? '<div class="sub">行情加载中</div>'
      : `<div class="num ${signClass(item.change_pct)}">${fmt(item.price)}</div>
         <div class="sub ${signClass(item.change_pct)}">${signed(item.change_pct)}%</div>`;
  }

  const name = item.name && item.name !== code ? cleanName(item.name) : code;
  const html = `<button type="button" class="row ${hit ? 'hit' : ''}" data-market="${esc(item.market)}" data-symbol="${esc(code)}" data-name="${esc(name)}">
    <div class="row-main"><div class="row-name">${esc(name)}</div><div class="row-code">${esc(code)} · ${marketLabel(item.market)}</div></div>
    <div class="row-tags">${tags.join('')}</div>
    <div class="row-price tnum">${price}</div>
  </button>`;
  return { html, hit };
}

function renderTable(table) {
  $('#table-title').textContent = table.title || '列表';
  const items = table.items || [];
  // 触轨 / 超买超卖 / 九转成结构的排在最前面
  const rows = items.map((item) => rowHtml(table.kind, item));
  rows.sort((a, b) => Number(b.hit) - Number(a.hit));
  $('#rows').innerHTML = items.length
    ? rows.map((r) => r.html).join('')
    : '<p class="muted" style="padding:12px 10px">没有符合条件的股票</p>';
}

async function openTable(table) {
  state.table = table;
  renderTable(table);
  showView('table');
  document.title = `${table.title || '列表'} · 看盘台`;
  if (!table.fill || !table.items.length) return;
  // 后端只给了代码，价格和涨跌幅在这里补上
  const market = table.items[0].market;
  try {
    const codes = table.items.map((i) => i.symbol).join(',');
    const data = await api(`/api/quotes?market=${market}&codes=${encodeURIComponent(codes)}`);
    const bySymbol = new Map(data.quotes.map((q) => [plainSymbol(q.code || q.symbol), q]));
    table.items = table.items.map((item) => ({ ...item, ...(bySymbol.get(plainSymbol(item.symbol)) || {}), symbol: item.symbol, market }));
    table.fill = false;
    if (state.table === table) renderTable(table);
  } catch { /* 补不上就只显示名称 */ }
}

function showView(name) {
  $('#view-stock').hidden = name !== 'stock';
  $('#view-table').hidden = name !== 'table';
  // 手机上的"解读"卡片：单只股票时放在结论卡下面，列表时放在最上面
  const insight = $('#insight');
  if (name === 'stock') $('#verdict').after(insight);
  else $('#board').prepend(insight);
  if (name === 'table') markActiveChip(true);
}

/** 对话里一出数据，看板立刻跟着切过去 */
function applyBoard(event) {
  if (event.view === 'stock') openStock(event.market, event.symbol, { name: event.name || '' });
  else if (event.view === 'table') openTable(event);
  if (isMobile()) window.scrollTo({ top: 0, behavior: 'smooth' });
  else $('#board').scrollTo({ top: 0, behavior: 'smooth' });
}

/* ------------------------------------------------------------------ 自选股 */
function markActiveChip(none = false) {
  $$('#watch-chips .chip').forEach((chip) => {
    chip.classList.toggle('on', !none && chip.dataset.market === state.focus.market &&
      chip.dataset.symbol === plainSymbol(state.focus.symbol));
  });
}

function renderWatch(market, quotes) {
  const box = $('#watch-chips');
  if (!quotes.length) {
    box.innerHTML = '<span class="muted" style="padding:8px 4px">行情暂时取不到</span>';
    return;
  }
  box.innerHTML = quotes.map((q) => {
    const code = plainSymbol(q.code || q.symbol);
    const name = q.name && q.name !== code ? cleanName(q.name) : code;
    return `<button type="button" class="chip" data-market="${market}" data-symbol="${esc(code)}" data-name="${esc(name)}">
      <span class="chip-name">${esc(name)}</span>
      <span class="chip-num ${signClass(q.change_pct)}">${fmt(q.price)}　${signed(q.change_pct)}%</span>
    </button>`;
  }).join('');
  markActiveChip($('#view-stock').hidden);
}

async function loadWatch() {
  const market = state.market;
  $$('#market-seg button').forEach((btn) => btn.classList.toggle('on', btn.dataset.market === market));
  try {
    const data = await api(`/api/quotes?market=${market}`);
    if (market === state.market) renderWatch(market, data.quotes || []);
  } catch {
    if (market === state.market && !$('#watch-chips .chip')) renderWatch(market, []);
  }
}

/* ------------------------------------------------------------------ 搜索 */
let searchTimer = null;
let searchSeq = 0;

function closeSearch() {
  $('#search-pop').hidden = true;
  $('#search-pop').innerHTML = '';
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
      const pop = $('#search-pop');
      pop.innerHTML = data.matches.length
        ? data.matches.map((m, i) => `<button type="button" class="search-item ${i === 0 ? 'on' : ''}"
            data-market="${m.market}" data-symbol="${esc(m.symbol)}" data-name="${esc(m.name)}">
            <span class="mkt">${marketLabel(m.market)}</span><span>${esc(m.name)}</span><span class="code">${esc(m.symbol)}</span>
          </button>`).join('')
        : '<div class="muted" style="padding:10px">没有找到，换个名字或代码试试</div>';
      pop.hidden = false;
    } catch { /* 搜索失败不打扰用户 */ }
  }, 220);
}

function pickSearch(item) {
  if (!item) return;
  $('#search').value = '';
  $('#search').blur();
  closeSearch();
  openStock(item.dataset.market, item.dataset.symbol, { name: item.dataset.name });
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
  if (!html) { if (foot) foot.remove(); return; }
  if (!foot) {
    foot = document.createElement('div');
    foot.className = 'msg-foot';
    msg.el.appendChild(foot);
  }
  foot.innerHTML = html;
}

function saveHistory() {
  store.set('msgs', state.history.slice(-24));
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
  $('#send').disabled = busy;
  $('#mic').disabled = busy;
}

async function ask(text) {
  const question = String(text || '').trim();
  if (!question) return;
  if (state.busy) { toast('上一个问题还在回答，稍等一下'); return; }
  setBusy(true);
  closeChat();
  stopSpeaking();

  addMessage('user', question);
  state.history.push({ role: 'user', text: question });
  const msg = addMessage('assistant', '');
  setFoot(msg, '<span class="spinner"></span><span>正在理解问题</span>');
  insightStep('正在理解问题');
  insightRender('');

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
    });
    if (!res.ok || !res.body) throw new Error(`服务器开小差了（${res.status}）`);

    await readEvents(res, (event) => {
      if (event.type === 'step') {
        setFoot(msg, `<span class="spinner"></span><span>${esc(event.text)}</span>`);
        insightStep(event.text);
      } else if (event.type === 'trace') {
        msg.trace.push(event.trace);
      } else if (event.type === 'board') {
        applyBoard(event);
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
    if (msg.trace.length) {
      setFoot(msg, `<button type="button" class="link-btn">调用了 ${msg.trace.length} 次智能体 · 看链路</button>`);
      $('.link-btn', msg.el).addEventListener('click', () => openTech(msg.trace));
    } else {
      setFoot(msg, '');
    }
    speak(firstLine(answer));
  } catch (err) {
    msg.el.className = 'msg error';
    msg.bubble.textContent = '出错了：' + err.message;
    setFoot(msg, '');
    insightStep('');
    insightRender(`<p>${esc('出错了：' + err.message)}</p>`);
  } finally {
    saveHistory();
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
    '想看哪只股票，直接说名字就行，比如"看看茅台"。\n\n也可以问："自选股里哪只跌到下轨了？"');
}

function clearChat() {
  state.history = [];
  state.sessionId = newSessionId();   // 换一个会话，后端的上下文也随之清空
  store.set('sid', state.sessionId);
  saveHistory();
  $('#messages').innerHTML = '';
  $('#insight').hidden = true;
  greet();
}

function autoGrow() {
  const input = $('#input');
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, 120) + 'px';
  $('#send').classList.toggle('ready', !!input.value.trim());
}

function submitInput() {
  const input = $('#input');
  const text = input.value;
  if (!text.trim() || state.busy) return;
  input.value = '';
  autoGrow();
  unlockTts();
  if (isMobile()) input.blur();
  ask(text);
}

/* ------------------------------------------------------------------ 朗读 */
function firstLine(answer) {
  const line = String(answer).split('\n').map((s) => s.trim()).find(Boolean) || '';
  return line.replace(/[*_#>`|]/g, '').slice(0, 120);
}

function stopSpeaking() {
  if ('speechSynthesis' in window) window.speechSynthesis.cancel();
}

/** iPhone 上第一次发声必须由点击触发，这里借用户的一次点击"解锁" */
function unlockTts() {
  if (!state.tts || state.ttsUnlocked || !('speechSynthesis' in window)) return;
  const silent = new SpeechSynthesisUtterance(' ');
  silent.volume = 0;
  window.speechSynthesis.speak(silent);
  state.ttsUnlocked = true;
}

function speak(text) {
  if (!state.tts || !text || !('speechSynthesis' in window)) return;
  const synth = window.speechSynthesis;
  synth.cancel();
  const utter = new SpeechSynthesisUtterance(text);
  utter.lang = 'zh-CN';
  const voiceZh = synth.getVoices().find((v) => /zh[-_]CN/i.test(v.lang));
  if (voiceZh) utter.voice = voiceZh;
  synth.speak(utter);
}

function renderTtsButton() {
  $('#btn-tts').setAttribute('aria-pressed', String(state.tts));
}

/* ------------------------------------------------------------------ 语音输入 */
const voice = {
  mode: null,        // 'record'（录音 + 服务器识别）或 'browser'（浏览器自带识别）
  cancelled: false,
  stream: null, ctx: null, proc: null, chunks: [],
  startedAt: 0, floorSum: 0, floorCount: 0, loudMs: 0, lastLoud: 0, spoke: false, finishing: false,
  rec: null, text: '', sendTimer: null, openTimer: null, watchdog: null,
};

function voiceUi(stateText, { thinking = false, text = null, canFinish = true } = {}) {
  $('#voice').hidden = false;
  $('#voice').classList.toggle('thinking', thinking);
  $('#voice-state').textContent = stateText;
  if (text !== null) $('#voice-text').textContent = text;
  $('#voice-done').hidden = !canFinish;
}

function releaseVoice() {
  clearTimeout(voice.sendTimer);
  clearTimeout(voice.openTimer);
  clearInterval(voice.watchdog);
  if (voice.proc) { voice.proc.onaudioprocess = null; try { voice.proc.disconnect(); } catch { /* 已断开 */ } }
  if (voice.stream) voice.stream.getTracks().forEach((t) => t.stop());
  if (voice.ctx) voice.ctx.close().catch(() => {});
  if (voice.rec) { voice.rec.onend = null; try { voice.rec.abort(); } catch { /* 已结束 */ } }
  Object.assign(voice, { stream: null, ctx: null, proc: null, rec: null, chunks: [], mode: null });
}

function closeVoice() {
  releaseVoice();
  $('#voice').hidden = true;
  $('#voice-ring').style.setProperty('--level', 0);
}

function cancelVoice() {
  voice.cancelled = true;
  closeVoice();
}

/** 识别出文字后停一下再发，让人看一眼识别得对不对，不对可以点取消 */
function deliverVoice(text) {
  if (voice.cancelled) return;
  if (!text) {
    closeVoice();
    toast('没有听清，再点一下麦克风试试');
    return;
  }
  voiceUi('马上发送', { text, canFinish: false });
  voice.sendTimer = setTimeout(() => {
    closeVoice();
    ask(text);
  }, 900);
}

function encodeWav(chunks, inRate, outRate = 16000) {
  const total = chunks.reduce((n, c) => n + c.length, 0);
  const flat = new Float32Array(total);
  let offset = 0;
  for (const c of chunks) { flat.set(c, offset); offset += c.length; }

  const ratio = inRate / outRate;
  const outLen = Math.floor(total / ratio);
  const buffer = new ArrayBuffer(44 + outLen * 2);
  const view = new DataView(buffer);
  const ascii = (pos, str) => { for (let i = 0; i < str.length; i++) view.setUint8(pos + i, str.charCodeAt(i)); };
  ascii(0, 'RIFF'); view.setUint32(4, 36 + outLen * 2, true); ascii(8, 'WAVE');
  ascii(12, 'fmt '); view.setUint32(16, 16, true); view.setUint16(20, 1, true); view.setUint16(22, 1, true);
  view.setUint32(24, outRate, true); view.setUint32(28, outRate * 2, true); view.setUint16(32, 2, true); view.setUint16(34, 16, true);
  ascii(36, 'data'); view.setUint32(40, outLen * 2, true);
  // 降采样：每个输出点取对应输入区间的平均值（顺带起到低通的作用）
  for (let i = 0; i < outLen; i++) {
    const from = Math.floor(i * ratio);
    const to = Math.min(total, Math.max(from + 1, Math.floor((i + 1) * ratio)));
    let sum = 0;
    for (let j = from; j < to; j++) sum += flat[j];
    const sample = Math.max(-1, Math.min(1, sum / (to - from)));
    view.setInt16(44 + i * 2, sample < 0 ? sample * 0x8000 : sample * 0x7fff, true);
  }
  return new Blob([buffer], { type: 'audio/wav' });
}

async function finishRecording() {
  if (voice.finishing || voice.mode !== 'record') return;
  voice.finishing = true;
  const chunks = voice.chunks;
  const rate = voice.ctx.sampleRate;
  const spoke = voice.spoke;
  clearInterval(voice.watchdog);
  voice.proc.onaudioprocess = null;
  voice.stream.getTracks().forEach((t) => t.stop());

  if (!spoke || !chunks.length) {
    closeVoice();
    toast('没有听到声音，再点一下麦克风试试');
    return;
  }
  voiceUi('正在识别…', { thinking: true, canFinish: false });
  try {
    const data = await api('/api/asr', {
      method: 'POST', headers: { 'Content-Type': 'audio/wav' }, body: encodeWav(chunks, rate),
    });
    deliverVoice(data.text);
  } catch (err) {
    if (voice.cancelled) return;
    closeVoice();
    toast(err.message || '语音识别失败');
  }
}

function onAudio(event) {
  const input = event.inputBuffer.getChannelData(0);
  voice.chunks.push(new Float32Array(input));
  let sum = 0;
  for (let i = 0; i < input.length; i++) sum += input[i] * input[i];
  const rms = Math.sqrt(sum / input.length);
  const frameMs = (input.length / voice.ctx.sampleRate) * 1000;
  const now = performance.now();
  const elapsed = now - voice.startedAt;

  // 开头 300 毫秒当作环境噪声，说话的判定门槛跟着环境走
  if (elapsed < 300) { voice.floorSum += rms; voice.floorCount += 1; }
  const floor = voice.floorCount ? Math.min(voice.floorSum / voice.floorCount, 0.012) : 0.005;
  const threshold = Math.max(0.018, floor * 3.5);
  if (rms > threshold) {
    voice.loudMs += frameMs;
    voice.lastLoud = now;
    if (voice.loudMs > 250 && !voice.spoke) {
      voice.spoke = true;
      voiceUi('听到了，说完会自动发送');
    }
  }
  $('#voice-ring').style.setProperty('--level', Math.min(1, rms * 7).toFixed(2));
}

/** 定时检查该不该收尾。不放在音频回调里，是因为麦克风没数据时回调根本不会来 */
function voiceTick() {
  if (voice.mode !== 'record' || voice.finishing) return;
  const now = performance.now();
  const elapsed = now - voice.startedAt;
  if (voice.spoke && now - voice.lastLoud > 1500) finishRecording();       // 说完停顿 1.5 秒
  else if (!voice.spoke && elapsed > 9000) finishRecording();              // 一直没声音
  else if (elapsed > 30000) finishRecording();                             // 最长 30 秒
}

async function startRecording() {
  const AudioCtx = window.AudioContext || window.webkitAudioContext;
  Object.assign(voice, {
    mode: 'record', cancelled: false, chunks: [], floorSum: 0, floorCount: 0,
    loudMs: 0, lastLoud: 0, spoke: false, finishing: false,
  });
  // AudioContext 必须在点击事件里同步创建，否则 iPhone 不让它出声 / 收音
  voice.ctx = new AudioCtx();
  voiceUi('正在打开麦克风…', { text: '', canFinish: false });
  voice.openTimer = setTimeout(() => {
    if (voice.mode === 'record' && !voice.stream) {
      cancelVoice();
      toast('麦克风没有打开，请在浏览器设置里允许这个网站使用麦克风', 4500);
    }
  }, 15000);
  try {
    voice.stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
  } catch (err) {
    closeVoice();
    toast(err && err.name === 'NotAllowedError'
      ? '需要允许使用麦克风：在浏览器地址栏左边点"网站设置"打开麦克风'
      : '打不开麦克风', 4500);
    return;
  }
  if (voice.cancelled) { releaseVoice(); return; }
  await voice.ctx.resume();
  const source = voice.ctx.createMediaStreamSource(voice.stream);
  voice.proc = voice.ctx.createScriptProcessor(4096, 1, 1);
  const mute = voice.ctx.createGain();
  mute.gain.value = 0;                 // 接到输出端才会触发回调，但不能把自己的声音放出来
  source.connect(voice.proc);
  voice.proc.connect(mute);
  mute.connect(voice.ctx.destination);
  voice.startedAt = performance.now();
  voice.proc.onaudioprocess = onAudio;
  voice.watchdog = setInterval(voiceTick, 300);
  voiceUi('正在听，请说话');
}

function startBrowserRecognition(Recognition) {
  Object.assign(voice, { mode: 'browser', cancelled: false, text: '' });
  const rec = new Recognition();
  voice.rec = rec;
  rec.lang = 'zh-CN';
  rec.interimResults = true;
  rec.continuous = false;
  rec.onresult = (event) => {
    voice.text = [...event.results].map((r) => r[0].transcript).join('');
    voiceUi('听到了，说完会自动发送', { text: voice.text });
  };
  rec.onerror = (event) => {
    if (event.error === 'not-allowed') toast('需要允许使用麦克风', 4000);
  };
  rec.onend = () => deliverVoice(voice.text.trim().replace(/[。.]$/, ''));
  voiceUi('正在听，请说话', { text: '' });
  try { rec.start(); } catch { closeVoice(); toast('语音暂时用不了'); }
}

function startVoice() {
  if (state.busy) { toast('上一个问题还在回答，稍等一下'); return; }
  stopSpeaking();
  unlockTts();
  const canRecord = navigator.mediaDevices && navigator.mediaDevices.getUserMedia &&
    (window.AudioContext || window.webkitAudioContext);
  const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (state.asr && canRecord) startRecording();
  else if (Recognition) startBrowserRecognition(Recognition);
  else toast('这个浏览器不支持语音，可以用键盘上的麦克风键', 4000);
}

function finishVoice() {
  if (voice.mode === 'record') finishRecording();
  else if (voice.mode === 'browser' && voice.rec) voice.rec.stop();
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

/* ------------------------------------------------------------------ 主题 */
function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  $('#theme-color').setAttribute('content', cssVar('--bg'));
  if (chart.api) {
    // 图表颜色是创建时定的，换主题直接重建最省事
    chart.api.remove();
    chart.api = null;
    if (state.chartData) setChartData(state.chartData);
  }
}

/* ------------------------------------------------------------------ 手机适配 */
function watchDock() {
  // 底部对话栏是悬浮的，页面要给它让出同样高的空白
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
  $('#composer').addEventListener('submit', (e) => { e.preventDefault(); submitInput(); });
  $('#input').addEventListener('input', autoGrow);
  $('#input').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); submitInput(); }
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

  $('#market-seg').addEventListener('click', (e) => {
    const btn = e.target.closest('button');
    if (!btn || btn.dataset.market === state.market) return;
    state.market = btn.dataset.market;
    store.set('market', state.market);
    $('#watch-chips').innerHTML = '<span class="chip skeleton"></span>'.repeat(5);
    loadWatch();
  });
  $('#watch-chips').addEventListener('click', (e) => {
    const chip = e.target.closest('.chip[data-symbol]');
    if (chip) openStock(chip.dataset.market, chip.dataset.symbol, { name: chip.dataset.name });
  });
  $('#rows').addEventListener('click', (e) => {
    const row = e.target.closest('.row');
    if (row) openStock(row.dataset.market, row.dataset.symbol, { name: row.dataset.name, keepTable: true });
  });

  $('#range-seg').addEventListener('click', (e) => {
    const btn = e.target.closest('button');
    if (!btn) return;
    state.range = Number(btn.dataset.range);
    store.set('range', state.range);
    applyRange();
  });
  $('#layer-toggles').addEventListener('click', (e) => {
    const btn = e.target.closest('.tog');
    if (!btn) return;
    state.layers[btn.dataset.layer] = !state.layers[btn.dataset.layer];
    store.set('layers', state.layers);
    applyLayers();
    renderLegend(chart.rows.length - 1);
  });

  $('#search').addEventListener('input', runSearch);
  $('#search').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); pickSearch($('#search-pop .search-item')); }
    if (e.key === 'Escape') { $('#search').value = ''; closeSearch(); }
  });
  $('#search-pop').addEventListener('click', (e) => pickSearch(e.target.closest('.search-item')));
  document.addEventListener('click', (e) => { if (!e.target.closest('#search-box')) closeSearch(); });
  document.addEventListener('keydown', (e) => {
    if (e.key === '/' && !/^(INPUT|TEXTAREA)$/.test(document.activeElement.tagName)) {
      e.preventDefault();
      $('#search').focus();
    }
  });

  $('#btn-theme').addEventListener('click', () => {
    const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    store.set('theme', next);
    applyTheme(next);
  });
  $('#btn-tts').addEventListener('click', () => {
    state.tts = !state.tts;
    store.set('tts', state.tts);
    renderTtsButton();
    if (state.tts) { state.ttsUnlocked = true; speak('已打开朗读'); } else stopSpeaking();
    toast(state.tts ? '已打开朗读：回答的第一句会念出来' : '已关闭朗读');
  });
  $('#btn-tech').addEventListener('click', () => openTech());
  $('#tech-close').addEventListener('click', () => $('#tech').close());
  $('#tech').addEventListener('click', (e) => { if (e.target === $('#tech')) $('#tech').close(); });

  document.addEventListener('visibilitychange', () => { if (!document.hidden) loadWatch(); });
}

/* ------------------------------------------------------------------ 启动 */
function init() {
  bind();
  renderTtsButton();
  $('#theme-color').setAttribute('content', cssVar('--bg'));
  $('#metrics-box').open = !isMobile();
  $('#quick').innerHTML =
    '<button type="button" class="open-chat">对话记录</button>' +
    QUICK.map((q) => `<button type="button" data-q="${esc(q)}">${esc(q)}</button>`).join('');

  if (state.history.length) state.history.forEach((m) => addMessage(m.role, m.text));
  else greet();

  watchDock();
  api('/api/config').then((cfg) => { state.asr = !!cfg.asr; }).catch(() => {});
  loadWatch();
  setInterval(() => { if (!document.hidden) loadWatch(); }, 60000);
  openStock(state.focus.market, state.focus.symbol);
}

init();
