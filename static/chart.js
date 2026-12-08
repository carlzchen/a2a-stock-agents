/* Cyron Terminal —— 图表封装（TradingView Lightweight Charts）
 *
 *   KChart        一张 K 线图。完整版带成交量 + RSI/MACD 副图；mini 版只有主图，给"并排对比"用
 *   OverlayChart  涨幅叠加：几只股票各画一条"相对起点涨跌幅"的线
 */
'use strict';

const LC = window.LightweightCharts;
const LINE_COLORS = { boll: '#8b7cf6', ma5: '#f59e0b', ma10: '#06b6d4', ma60: '#ec4899', dif: '#f59e0b', dea: '#3b82f6' };
// 叠加图里区分不同股票的颜色：故意避开红绿，红绿只表示涨跌
const SERIES_COLORS = ['#3b82f6', '#f59e0b', '#8b5cf6', '#14b8a6'];

function chartOptions(mini) {
  const muted = cssVar('--muted');
  return {
    autoSize: true,
    layout: {
      background: { type: 'solid', color: cssVar('--panel') },
      textColor: muted,
      fontSize: mini ? 11 : 12,
      fontFamily: cssVar('--font'),
      attributionLogo: false,   // 署名放在"技术细节"里
      panes: { separatorColor: cssVar('--line'), enableResize: false },
    },
    grid: { vertLines: { visible: false }, horzLines: { color: cssVar('--grid') } },
    rightPriceScale: { borderVisible: false },
    timeScale: { borderVisible: false, rightOffset: 2, minBarSpacing: 1.2 },
    crosshair: {
      mode: LC.CrosshairMode.Normal,
      vertLine: { color: muted, labelBackgroundColor: cssVar('--text'), labelVisible: !mini },
      horzLine: { color: muted, labelBackgroundColor: cssVar('--text') },
    },
    localization: { locale: 'zh-CN', dateFormat: 'yyyy-MM-dd' },
    // 手机上竖着滑是翻页面，横着滑才是拖 K 线
    handleScroll: { vertTouchDrag: false },
  };
}

class KChart {
  /** opts: { mini, sub: 'rsi' | 'macd', onMove(index | null) } */
  constructor(el, opts = {}) {
    this.el = el;
    this.mini = !!opts.mini;
    this.sub = opts.sub || 'rsi';
    this.onMove = opts.onMove || (() => {});
    this.layers = { boll: true, ma: false, td: true };
    this.rows = [];
    this.keep = [];
    this.ind = {};
    this.data = null;
    this.range = 130;
    this.build();
  }

  build() {
    if (this.api) this.api.remove();
    const api = LC.createChart(this.el, chartOptions(this.mini));
    const up = cssVar('--up');
    const down = cssVar('--down');
    const quiet = { priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false };
    const line = (color, extra = {}, pane = 0) =>
      api.addSeries(LC.LineSeries, { color, lineWidth: 1, ...quiet, ...extra }, pane);

    const s = {};
    s.candle = api.addSeries(LC.CandlestickSeries, {
      upColor: up, downColor: down, borderUpColor: up, borderDownColor: down, wickUpColor: up, wickDownColor: down,
      priceLineColor: cssVar('--muted'),
    });
    s.bollUpper = line(LINE_COLORS.boll, { lineStyle: LC.LineStyle.Dashed });
    s.bollMid = line(hexAlpha(LINE_COLORS.boll, 0.55));
    s.bollLower = line(LINE_COLORS.boll, { lineStyle: LC.LineStyle.Dashed });
    s.ma5 = line(LINE_COLORS.ma5);
    s.ma10 = line(LINE_COLORS.ma10);
    s.ma60 = line(LINE_COLORS.ma60);

    if (!this.mini) {
      s.volume = api.addSeries(LC.HistogramSeries, { priceFormat: { type: 'volume' }, ...quiet }, 1);
      if (this.sub === 'macd') {
        s.hist = api.addSeries(LC.HistogramSeries, { ...quiet, priceFormat: { type: 'price', precision: 3, minMove: 0.001 } }, 2);
        s.dif = line(LINE_COLORS.dif, { priceFormat: { type: 'price', precision: 3, minMove: 0.001 } }, 2);
        s.dea = line(LINE_COLORS.dea, { priceFormat: { type: 'price', precision: 3, minMove: 0.001 } }, 2);
      } else {
        s.rsi = api.addSeries(LC.LineSeries, {
          color: cssVar('--accent'), lineWidth: 2, priceLineVisible: false, crosshairMarkerVisible: false,
          priceFormat: { type: 'price', precision: 1, minMove: 0.1 },
          autoscaleInfoProvider: () => ({ priceRange: { minValue: 0, maxValue: 100 } }),
        }, 2);
        for (const level of [70, 30]) {
          s.rsi.createPriceLine({
            price: level, color: cssVar('--muted'), lineWidth: 1, lineStyle: LC.LineStyle.Dotted,
            axisLabelVisible: false, title: '',
          });
        }
      }
      const panes = api.panes();
      if (panes.length === 3) {
        panes[0].setStretchFactor(6);
        panes[1].setStretchFactor(1.2);
        panes[2].setStretchFactor(2);
      }
    }

    this.api = api;
    this.series = s;
    this.markers = LC.createSeriesMarkers(s.candle, []);
    api.subscribeCrosshairMove((param) => {
      const index = param && param.logical != null ? Math.round(param.logical) : -1;
      this.onMove(index >= 0 && index < this.rows.length && param.point ? index : null);
    });
  }

  setData(data) {
    this.data = data;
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
    this.rows = rows;
    this.keep = keep;
    this.ind = (data.indicators || {}).series || {};
    this.dateIndex = new Map(rows.map((r, i) => [r.date, i]));

    const s = this.series;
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
    const boll = this.ind.boll || {};
    const ma = this.ind.ma || {};
    s.bollUpper.setData(pick(boll.upper));
    s.bollMid.setData(pick(boll.mid));
    s.bollLower.setData(pick(boll.lower));
    s.ma5.setData(pick(ma.ma5));
    s.ma10.setData(pick(ma.ma10));
    s.ma60.setData(pick(ma.ma60));
    if (s.volume) {
      s.volume.setData(rows.map((r) => ({
        time: r.date, value: r.volume ?? 0,
        color: hexAlpha(r.close >= (r.open ?? r.close) ? up : down, 0.5),
      })));
    }
    if (s.rsi) s.rsi.setData(pick(this.ind.rsi));
    if (s.hist) {
      const macd = this.ind.macd || {};
      s.hist.setData(rows.map((r, i) => {
        const v = macd.hist ? macd.hist[keep[i]] : null;
        return v == null ? { time: r.date } : { time: r.date, value: v, color: hexAlpha(v >= 0 ? up : down, 0.7) };
      }));
      s.dif.setData(pick(macd.dif));
      s.dea.setData(pick(macd.dea));
    }
    this.applyLayers(this.layers);
    this.setRange(this.range);
    // 图表刚创建时还没量出自己的宽度，这时设的显示范围不生效；
    // 尺寸要到下一帧排版之后才量出来，所以隔两帧再设一次
    requestAnimationFrame(() => requestAnimationFrame(() => { if (this.api) this.setRange(this.range); }));
  }

  applyLayers(layers) {
    this.layers = { ...layers };
    const s = this.series;
    for (const key of ['bollUpper', 'bollMid', 'bollLower']) s[key].applyOptions({ visible: !!layers.boll });
    for (const key of ['ma5', 'ma10', 'ma60']) s[key].applyOptions({ visible: !!layers.ma });

    // 神奇九转：只在"第 9 根"那一天打标记
    const marks = [];
    if (layers.td && this.ind.td) {
      this.rows.forEach((r, i) => {
        const item = this.ind.td[this.keep[i]];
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
    this.markers.setMarkers(marks);
  }

  /** 只显示最近 bars 根；0 表示全部 */
  setRange(bars) {
    this.range = bars;
    const total = this.rows.length;
    if (!total) return;
    const span = bars ? Math.min(bars, total) : total;
    this.api.timeScale().setVisibleLogicalRange({ from: total - span - 0.5, to: total + 1.5 });
  }

  setSub(sub) {
    if (this.mini || sub === this.sub) return;
    this.sub = sub;
    this.rebuild();
  }

  /** 换主题 / 换副图时整张重建（颜色和副图结构都是创建时定的） */
  rebuild() {
    this.build();
    if (this.data) this.setData(this.data);
  }

  /** 第 index 根 K 线上各指标的值，给图例用 */
  at(index) {
    const row = this.rows[index];
    if (!row) return null;
    const k = this.keep[index];
    const ind = this.ind;
    const get = (arr) => (arr ? arr[k] : null);
    const prev = this.rows[index - 1];
    return {
      row,
      pct: prev ? ((row.close - prev.close) / prev.close) * 100 : null,
      boll: { upper: get((ind.boll || {}).upper), mid: get((ind.boll || {}).mid), lower: get((ind.boll || {}).lower) },
      ma: { ma5: get((ind.ma || {}).ma5), ma10: get((ind.ma || {}).ma10), ma60: get((ind.ma || {}).ma60) },
      rsi: get(ind.rsi),
      macd: { dif: get((ind.macd || {}).dif), dea: get((ind.macd || {}).dea), hist: get((ind.macd || {}).hist) },
    };
  }

  /** 把十字线移到某个日期（并排对比时几张图联动）；这张图没有那一天就取之前最近的一天 */
  pointAt(date) {
    let index = this.dateIndex.get(date);
    if (index === undefined) {
      index = -1;
      for (let i = this.rows.length - 1; i >= 0; i--) {
        if (this.rows[i].date <= date) { index = i; break; }
      }
    }
    if (index < 0) { this.api.clearCrosshairPosition(); return null; }
    const row = this.rows[index];
    this.api.setCrosshairPosition(row.close, row.date, this.series.candle);
    return index;
  }

  destroy() {
    if (this.api) this.api.remove();
    this.api = null;
  }
}

class OverlayChart {
  constructor(el) {
    this.el = el;
    this.api = null;
  }

  /** list: [{ name, rows }]；bars: 取最近多少根，以这一段的第一根收盘价为 0% */
  setData(list, bars) {
    if (this.api) this.api.remove();
    this.api = LC.createChart(this.el, chartOptions(false));
    const last = [];
    list.forEach((item, i) => {
      const rows = (item.rows || []).filter((r) => r.close != null);
      const slice = bars ? rows.slice(-bars) : rows;
      if (!slice.length) { last.push(null); return; }
      const base = slice[0].close;
      const series = this.api.addSeries(LC.LineSeries, {
        color: SERIES_COLORS[i % SERIES_COLORS.length], lineWidth: 2, priceLineVisible: false,
        priceFormat: { type: 'percent' },
      });
      const seen = new Set();
      const points = [];
      for (const r of slice) {
        const date = String(r.date).slice(0, 10);
        if (seen.has(date)) continue;
        seen.add(date);
        points.push({ time: date, value: (r.close / base - 1) * 100 });
      }
      series.setData(points);
      last.push(points[points.length - 1].value);
    });
    this.api.timeScale().fitContent();
    return last;   // 每只股票这段时间的累计涨跌幅，给图例用
  }

  destroy() {
    if (this.api) this.api.remove();
    this.api = null;
  }
}
