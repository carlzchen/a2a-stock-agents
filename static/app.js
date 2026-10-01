/* A2A 多智能体看盘台 —— 前端逻辑（原生 JS + ECharts，无构建链） */

const $ = (sel) => document.querySelector(sel);
const UP = '#ef4444';      // 涨/阳线（A股习惯：红涨绿跌）
const DOWN = '#22c55e';
const WARN = '#f59e0b';

const state = {
  chart: null,
  sessionId: 'web-' + Math.random().toString(36).slice(2, 10),
  pools: {},
  busy: false,
};

/* ------------------------------------------------------------------ 工具 */
// 用 location.origin 拼绝对地址：若直接用相对路径，在
// http://user:pass@host/ 这种带凭据的地址下 baseURI 会含 userinfo，
// 浏览器 fetch 规范禁止构造这种 Request，会直接抛错。
const API_BASE = window.location.origin;

function apiUrl(path) {
  return /^https?:\/\//i.test(path) ? path : API_BASE + path;
}

async function api(path, options) {
  const res = await fetch(apiUrl(path), options);
  const raw = await res.text();
  let data;
  try {
    data = raw ? JSON.parse(raw) : {};
  } catch {
    throw new Error('返回内容不是 JSON：' + raw.slice(0, 200));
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
  let html = marked.parse(String(text ?? ''));
  return html
    .replace(/<script[\s\S]*?<\/script>/gi, '')
    .replace(/<iframe[\s\S]*?<\/iframe>/gi, '')
    .replace(/\son\w+\s*=\s*("[^"]*"|'[^']*'|[^\s>]+)/gi, '')
    .replace(/javascript:/gi, '');
}

function fmt(value, digits = 2) {
  if (value === null || value === undefined || value === '') return '-';
  const num = Number(value);
  if (!Number.isFinite(num)) return '-';
  return num.toFixed(digits);
}

function signClass(value) {
  if (value === null || value === undefined) return '';
  return Number(value) > 0 ? 'pos' : Number(value) < 0 ? 'neg' : '';
}

/* ------------------------------------------------------------------ 智能体状态 */
async function loadServices() {
  const box = $('#agent-status');
  try {
    const data = await api('/api/services');
    state.pools = data.pools || {};
    box.innerHTML = data.services
      .map(
        (s) => `<div class="agent ${s.online ? '' : 'off'}" title="${esc(s.description || s.error || '')}">
          <span class="dot"></span>${esc(s.name)}
          <small>${s.online ? `${s.skills.length} 技能 · A2A ${esc(s.protocolVersion)}` : '离线'}</small>
        </div>`
      )
      .join('');
    const offline = data.services.filter((s) => !s.online);
    if (offline.length) {
      addMessage('assistant', `⚠️ 有 ${offline.length} 个 Service 未启动：${offline.map((s) => esc(s.name)).join('、')}。请确认 run.py 已把所有服务拉起。`);
    }
  } catch (err) {
    box.innerHTML = `<div class="agent off"><span class="dot"></span>无法连接后端</div>`;
  }
}

/* ------------------------------------------------------------------ 对话 */
function addMessage(role, html) {
  const wrap = document.createElement('div');
  wrap.className = `msg ${role}`;
  wrap.innerHTML = `<div class="who">${role === 'user' ? '你' : 'Client 编排助手'}</div><div class="bubble">${html}</div>`;
  $('#messages').appendChild(wrap);
  $('#messages').scrollTop = $('#messages').scrollHeight;
  return wrap;
}

function renderTrace(trace) {
  const box = $('#trace');
  if (!trace || !trace.length) {
    box.innerHTML = '<div class="title">本轮 A2A 调用链路：无</div>';
    return;
  }
  const rows = trace
    .map((t) => {
      const note = (t.progress || []).join(' / ');
      return `<div class="step">
        <span class="arrow">Client →</span>
        <b>${esc(t.service_name)}</b>
        <span class="tag">${esc(t.skill)}</span>
        <span class="${t.state === 'completed' ? 'ok' : 'bad'}">${esc(t.state)}</span>
        <span class="msg-text">${t.ms} ms</span>
        <span class="msg-text">${esc(note)}</span>
      </div>`;
    })
    .join('');
  box.innerHTML = `<div class="title">本轮 A2A 调用链路（${trace.length} 次）</div>${rows}`;
}

async function send(text) {
  if (state.busy) return;
  const question = (text || $('#chat-input').value).trim();
  if (!question) return;
  state.busy = true;
  $('#send-btn').disabled = true;
  addMessage('user', esc(question));
  $('#chat-input').value = '';
  const pending = addMessage('assistant', '<span class="pending">正在通过 A2A 调度 Service …</span>');

  try {
    const data = await api('/api/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message: question, session_id: state.sessionId }),
    });
    pending.querySelector('.bubble').innerHTML = mdToHtml(data.answer);
    renderTrace(data.trace);
  } catch (err) {
    pending.className = 'msg error';
    pending.querySelector('.bubble').textContent = '出错：' + err.message;
  } finally {
    state.busy = false;
    $('#send-btn').disabled = false;
    $('#messages').scrollTop = $('#messages').scrollHeight;
  }
}

/* ------------------------------------------------------------------ 图表 */
function lineStyle(color, type = 'solid', width = 1.4) {
  return {
    symbol: 'none',
    smooth: true,
    connectNulls: false,
    lineStyle: { color, type, width },
    itemStyle: { color },
  };
}

/** 神奇九转标记：结构完成（计数 >= 9）的位置标在 K 线上下方 */
function tdMarkPoints(td, rows) {
  if (!td || !td.length) return undefined;
  const points = [];
  let lastShown = -99;
  td.forEach((item, i) => {
    if (!item || item.count < 9 || i >= rows.length) return;
    if (i - lastShown < 3) return; // 避免标记太密集
    lastShown = i;
    const row = rows[i];
    const isBuy = item.direction === 'buy';
    const y = isBuy ? Number(row.low) * 0.982 : Number(row.high) * 1.018;
    points.push({
      name: '九转',
      coord: [row.date, y],
      value: item.count,
      symbol: 'pin',
      symbolSize: 30,
      itemStyle: { color: isBuy ? WARN : '#a78bfa' },
      label: { color: '#0b1020', fontSize: 10, fontWeight: 'bold', formatter: '{c}' },
    });
  });
  return points.length ? { data: points } : undefined;
}

function renderChart(data) {
  const rows = data.rows || [];
  const ind = data.indicators || {};
  const s = ind.series || {};
  const dates = rows.map((r) => r.date);

  const candle = rows.map((r) => [r.open, r.close, r.low, r.high]);
  const volumes = rows.map((r) => ({
    value: r.volume,
    itemStyle: { color: r.close >= r.open ? 'rgba(239,68,68,.55)' : 'rgba(34,197,94,.55)' },
  }));

  const series = [
    {
      name: 'K线',
      type: 'candlestick',
      data: candle,
      itemStyle: { color: UP, color0: DOWN, borderColor: UP, borderColor0: DOWN },
      markPoint: tdMarkPoints(s.td, rows),
    },
  ];

  if (s.boll) {
    series.push({ name: 'BOLL上轨', type: 'line', data: s.boll.upper, ...lineStyle(WARN, 'dashed') });
    series.push({ name: 'BOLL中轨', type: 'line', data: s.boll.mid, ...lineStyle('#eab308') });
    series.push({ name: 'BOLL下轨', type: 'line', data: s.boll.lower, ...lineStyle(WARN, 'dashed') });
  }
  if (s.ma) {
    const colors = { ma5: '#60a5fa', ma10: '#38bdf8', ma20: '#a78bfa', ma60: '#f472b6' };
    Object.entries(s.ma).forEach(([key, values]) =>
      series.push({ name: key.toUpperCase(), type: 'line', data: values, ...lineStyle(colors[key] || '#94a3b8') }));
  }
  series.push({ name: '成交量', type: 'bar', xAxisIndex: 1, yAxisIndex: 1, data: volumes, barWidth: '62%' });

  if (s.rsi) {
    series.push({
      name: `RSI${s.rsi_n || 14}`,
      type: 'line',
      xAxisIndex: 2,
      yAxisIndex: 2,
      data: s.rsi,
      ...lineStyle('#38bdf8', 'solid', 1.6),
      markLine: {
        silent: true,
        symbol: 'none',
        data: [{ yAxis: 70 }, { yAxis: 30 }],
        lineStyle: { color: '#64748b', type: 'dashed' },
        label: { formatter: '{c}', color: '#94a3b8' },
      },
    });
  }

  state.chart.setOption(
    {
      backgroundColor: 'transparent',
      animation: false,
      textStyle: { color: '#cbd5e1' },
      legend: {
        top: 4, left: 10, itemWidth: 14, itemHeight: 8,
        textStyle: { color: '#8b9ab8', fontSize: 11 },
        data: series.map((x) => x.name),
      },
      tooltip: { trigger: 'axis', axisPointer: { type: 'cross' }, backgroundColor: '#0f172a', borderColor: '#24304f' },
      axisPointer: { link: [{ xAxisIndex: 'all' }] },
      grid: [
        { left: 58, right: 20, top: 34, height: '48%' },
        { left: 58, right: 20, top: '58%', height: '13%' },
        { left: 58, right: 20, top: '75%', height: '17%' },
      ],
      xAxis: [0, 1, 2].map((i) => ({
        type: 'category',
        gridIndex: i,
        data: dates,
        boundaryGap: true,
        axisLine: { lineStyle: { color: '#24304f' } },
        axisLabel: { show: i === 2, color: '#8b9ab8', fontSize: 11 },
        axisTick: { show: false },
        splitLine: { show: false },
        min: 'dataMin',
        max: 'dataMax',
      })),
      yAxis: [
        {
          scale: true, gridIndex: 0, position: 'left',
          splitLine: { lineStyle: { color: '#1b2440' } },
          axisLabel: { color: '#8b9ab8', fontSize: 11 },
        },
        {
          gridIndex: 1, splitNumber: 2, axisLabel: { show: false },
          splitLine: { show: false }, axisLine: { show: false }, axisTick: { show: false },
        },
        {
          gridIndex: 2, min: 0, max: 100, splitNumber: 2,
          axisLabel: { color: '#8b9ab8', fontSize: 11 },
          splitLine: { lineStyle: { color: '#1b2440' } },
        },
      ],
      dataZoom: [
        { type: 'inside', xAxisIndex: [0, 1, 2], start: 55, end: 100 },
        { type: 'slider', xAxisIndex: [0, 1, 2], bottom: 4, height: 16, start: 55, end: 100,
          textStyle: { color: '#8b9ab8', fontSize: 10 } },
      ],
      series,
    },
    true
  );
}

function renderSummary(ind) {
  const boll = ind.boll || {};
  const rsi = ind.rsi || {};
  const td = ind.td || {};
  const hitLower = (boll.dist_to_lower_pct ?? 99) <= 1;
  const hitUpper = (boll.dist_to_upper_pct ?? -99) >= -1;

  const chips = [
    `<div class="chip ${hitLower ? 'hit' : ''}">BOLL 位置 <b>${esc(boll.position || '-')}</b></div>`,
    `<div class="chip ${hitLower ? 'hit' : ''}">距下轨 <b>${fmt(boll.dist_to_lower_pct, 2)}%</b></div>`,
    `<div class="chip ${hitUpper ? 'hit' : ''}">距上轨 <b>${fmt(boll.dist_to_upper_pct, 2)}%</b></div>`,
    `<div class="chip ${rsi.value < 30 || rsi.value > 70 ? 'hit' : ''}">RSI <b>${fmt(rsi.value, 2)}</b> ${esc(rsi.zone || '')}</div>`,
    `<div class="chip ${td.count >= 9 ? 'hit' : ''}">九转 <b>${esc(td.label || '-')}</b></div>`,
  ];
  $('#summary').innerHTML = chips.join('');
}

function renderMetrics(data) {
  const ind = data.indicators || {};
  const boll = ind.boll || {};
  const ma = ind.ma || {};
  const rows = [
    ['收盘价', fmt(ind.last_close, 3)],
    ['数据日期', esc(ind.last_date)],
    ['K线根数', ind.bars],
    [`BOLL(${boll.n},${boll.k}) 中轨`, fmt(boll.mid, 3)],
    ['BOLL 上轨', fmt(boll.upper, 3)],
    ['BOLL 下轨', fmt(boll.lower, 3)],
    ['距下轨', fmt(boll.dist_to_lower_pct, 2) + '%'],
    ['距上轨', fmt(boll.dist_to_upper_pct, 2) + '%'],
    ['带宽', fmt(boll.bandwidth_pct, 2) + '%'],
    ['MA5', fmt(ma.ma5, 3)],
    ['MA10', fmt(ma.ma10, 3)],
    ['MA20', fmt(ma.ma20, 3)],
    ['MA60', fmt(ma.ma60, 3)],
    [`RSI(${(ind.rsi || {}).n || 14})`, fmt((ind.rsi || {}).value, 2)],
    ['神奇九转', esc((ind.td || {}).label || '-')],
  ];
  $('#metrics').innerHTML =
    `<thead><tr><th>指标</th><th>数值</th></tr></thead><tbody>` +
    rows.map(([k, v]) => `<tr><td>${k}</td><td>${v}</td></tr>`).join('') +
    '</tbody>';

  const signals = ind.signals || [];
  $('#signals').innerHTML = signals.length
    ? '信号：' + signals.map((x) => `<span class="tag hit">${esc(x)}</span>`).join(' ')
    : '';
}

function renderChartTitle(data) {
  const ind = data.indicators || {};
  const rows = data.rows || [];
  const symbol = data.symbol || '';
  const name = data.name && data.name !== symbol ? data.name : '';
  const close = ind.last_close;
  const prev = rows.length > 1 ? rows[rows.length - 2].close : null;
  const change = close != null && prev ? close - prev : null;
  const pct = change != null && prev ? (change / prev) * 100 : null;

  const head = name
    ? `<span>${esc(name)}</span><span class="code">${esc(symbol)}</span>`
    : `<span>${esc(symbol)}</span>`;
  const tail =
    `<span class="price ${signClass(pct)}">${fmt(close, 3)}</span>` +
    (pct == null
      ? ''
      : `<span class="${signClass(pct)}">${pct >= 0 ? '+' : ''}${fmt(pct, 2)}%</span>`) +
    `<span class="code">${esc(ind.last_date || '')} · ${ind.bars || rows.length} 根日K</span>`;
  $('#chart-title').innerHTML = head + tail;
}

async function loadChart(symbol, market, days) {
  symbol = (symbol || $('#symbol').value).trim();
  market = market || $('#market').value;
  days = Number(days || $('#days').value);
  if (!symbol) return;

  if (!state.chart) {
    $('#chart').innerHTML = '<div class="pending" style="padding:20px;color:#8b9ab8">正在通过 A2A 取数并计算指标 …</div>';
  } else {
    $('#summary').innerHTML = '<div class="chip"><b>加载中…</b></div>';
  }

  try {
    const data = await api(`/api/chart?symbol=${encodeURIComponent(symbol)}&market=${market}&days=${days}`);
    if (!state.chart) {
      $('#chart').innerHTML = '';
      state.chart = echarts.init($('#chart'));
    }
    state.chart.resize();
    renderChart(data);
    renderChartTitle(data);
    renderSummary(data.indicators || {});
    renderMetrics(data);
    $('#symbol').value = symbol;
    $('#market').value = market;
    document.title = `${data.name || data.symbol} · A2A 看盘台`;
  } catch (err) {
    $('#summary').innerHTML = `<div class="chip hit">加载失败：${esc(err.message)}</div>`;
    if (!state.chart) {
      $('#chart').innerHTML = `<div class="pending" style="padding:20px;color:#ffb4b4">加载失败：${esc(err.message)}</div>`;
    }
  }
}

/* ------------------------------------------------------------------ 表格 */
function renderListing(title, quotes) {
  $('#listing-title').innerHTML = title;
  if (!quotes.length) {
    $('#listing').innerHTML = '<tbody><tr><td>没有数据</td></tr></tbody>';
    return;
  }
  const head = `<thead><tr>
    <th>代码</th><th>名称</th><th>最新价</th><th>涨跌幅</th>
    <th>换手率</th><th>量比</th><th>动态PE</th>
  </tr></thead>`;
  const body = quotes
    .map((q) => `<tr>
      <td class="clickable" data-symbol="${esc(q.code || q.symbol)}">${esc(q.code || q.symbol)}</td>
      <td>${esc(q.name || '-')}</td>
      <td>${fmt(q.price, 3)}</td>
      <td class="${signClass(q.change_pct)}">${fmt(q.change_pct, 2)}%</td>
      <td>${fmt(q.turnover_rate, 2)}%</td>
      <td>${fmt(q.volume_ratio, 2)}</td>
      <td>${fmt(q.pe_dynamic, 2)}</td>
    </tr>`)
    .join('');
  $('#listing').innerHTML = head + '<tbody>' + body + '</tbody>';
  $('#listing').querySelectorAll('td.clickable').forEach((cell) => {
    cell.addEventListener('click', () => {
      const code = cell.dataset.symbol;
      loadChart(code, /^\d{6}$/.test(code) ? 'cn' : 'us');
    });
  });
}

async function loadQuotes() {
  const market = $('#market').value;
  try {
    const data = await api(`/api/quotes?market=${market}`);
    renderListing(`自选股行情（${market === 'cn' ? 'A股' : '美股'}，经 A2A 取自行情智能体）`, data.quotes);
  } catch (err) {
    renderListing('自选股行情加载失败：' + esc(err.message), []);
  }
}

async function loadScreen() {
  try {
    const data = await api('/api/screen?volume_ratio_min=1');
    renderListing(`A股自选股筛选：量比 > 1（命中 ${data.matched_count} / ${data.scanned}）`, data.matched || []);
  } catch (err) {
    renderListing('筛选失败：' + esc(err.message), []);
  }
}

/* ------------------------------------------------------------------ 事件绑定 */
function bind() {
  $('#chat-form').addEventListener('submit', (e) => {
    e.preventDefault();
    send();
  });
  $('#chat-input').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) {
      e.preventDefault();
      send();
    }
  });
  document.querySelectorAll('.quick button').forEach((btn) =>
    btn.addEventListener('click', () => send(btn.dataset.q)));
  $('#load-chart').addEventListener('click', () => loadChart());
  $('#load-quotes').addEventListener('click', loadQuotes);
  $('#load-screen').addEventListener('click', loadScreen);
  $('#symbol').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); loadChart(); }
  });
  $('#symbol').addEventListener('blur', () => {
    const v = $('#symbol').value.trim();
    if (/^\d{6}$/.test(v)) $('#market').value = 'cn';
    else if (/^[A-Za-z.]{1,6}$/.test(v)) $('#market').value = 'us';
  });
  window.addEventListener('resize', () => state.chart && state.chart.resize());
}

async function init() {
  bind();
  addMessage(
    'assistant',
    '你好，我是 <b>Client 编排智能体</b>。你可以直接用中文提问，我会通过 <b>A2A 协议</b>把任务派给行情和指标 Service，' +
      '并把每次调用链路显示在下方。右上角是三个 Service 的在线状态。<br><br>' +
      '试试左边的问题模板，或者右上角「加载图表」看 K 线 + BOLL + RSI。'
  );
  await loadServices();
  await loadChart('AAPL', 'us', 180);
}

init();
