/* Cyron Terminal —— 通用小工具（各脚本共用，按 index.html 里的顺序加载） */
'use strict';

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const APP_NAME = 'Cyron Terminal';
const USER = window.__USER__ || { username: 'guest', display_name: '访客' };
const mobileQuery = window.matchMedia('(max-width: 899px)');
const isMobile = () => mobileQuery.matches;

/* 本地偏好按账号分开存；深浅色是整台设备的偏好，登录页也要用，所以不分账号 */
const store = {
  key: (name) => (name === 'theme' ? 'a2a.theme' : `a2a.${USER.username}.${name}`),
  get(name, fallback) {
    try {
      const raw = localStorage.getItem(this.key(name));
      return raw === null ? fallback : JSON.parse(raw);
    } catch {
      return fallback;
    }
  },
  set(name, value) {
    try { localStorage.setItem(this.key(name), JSON.stringify(value)); } catch { /* 隐私模式下写不进去，忽略 */ }
  },
};

async function api(path, options) {
  const res = await fetch(window.location.origin + path, options);
  if (res.status === 401) {          // 登录过期：刷新后服务器会给出登录页
    window.location.reload();
    throw new Error('登录已过期');
  }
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

const postJson = (path, body, method = 'POST') => api(path, {
  method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
});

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

const isNum = (value) => value !== null && value !== undefined && value !== '' && Number.isFinite(Number(value));

function fmt(value, digits = 2) {
  return isNum(value) ? Number(value).toFixed(digits) : '-';
}

function signed(value, digits = 2) {
  if (!isNum(value)) return '-';
  const num = Number(value);
  return (num > 0 ? '+' : '') + num.toFixed(digits);
}

function signClass(value) {
  if (!isNum(value) || Number(value) === 0) return '';
  return Number(value) > 0 ? 'pos' : 'neg';
}

/** 大数字缩写：1234567 -> 123.5万 */
function bigNumber(value, digits = 1) {
  if (!isNum(value) || !Number(value)) return '-';
  const num = Number(value);
  if (num >= 1e12) return (num / 1e12).toFixed(2) + '万亿';
  if (num >= 1e8) return (num / 1e8).toFixed(digits) + '亿';
  if (num >= 1e4) return (num / 1e4).toFixed(digits) + '万';
  return num.toFixed(0);
}

const MARKET_LABEL = { cn: 'A股', us: '美股', hk: '港股' };
const keyOf = (item) => `${item.market}:${item.symbol}`;
const sameStock = (a, b) => !!a && !!b && a.market === b.market && a.symbol === b.symbol;
// A 股代码带交易所前缀（sh600519），给人看的时候去掉
const codeOf = (item) => item.code ||
  (item.market === 'cn' ? String(item.symbol).replace(/^(sh|sz|bj)(?=\d{6}$)/i, '') : item.symbol);
// 行情源里有些名字带空格（"五 粮 液"），显示时去掉
const cleanName = (name) => String(name || '').replace(/(?<=[一-鿿])\s+(?=[一-鿿A-Za-z])/g, '');
const nameOf = (item) => cleanName(item.name) || codeOf(item);
const itemsParam = (items) => encodeURIComponent(items.map(keyOf).join(','));

const cssVar = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

function hexAlpha(hex, alpha) {
  const m = /^#?([0-9a-f]{6})$/i.exec(hex);
  if (!m) return hex;
  const n = parseInt(m[1], 16);
  return `rgba(${n >> 16}, ${(n >> 8) & 255}, ${n & 255}, ${alpha})`;
}

let toastTimer = null;
function toast(text, ms = 2600) {
  const box = $('#toast');
  box.textContent = text;
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { box.hidden = true; }, ms);
}

const ICON = {
  star: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m12 3.5 2.6 5.4 5.9.8-4.3 4.1 1 5.8L12 16.9l-5.2 2.7 1-5.8-4.3-4.1 5.9-.8L12 3.5Z"/></svg>',
  x: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18"/></svg>',
  check: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m5 12.5 4.5 4.5L19 7.5"/></svg>',
  back: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m14 6-6 6 6 6"/></svg>',
};
