#!/usr/bin/env node
/**
 * fetch_min5.js — 刷新「五日分时」数据 (kline.min5)
 *
 * 背景：腾讯自选股 westock 连接器 data_kline 仅支持 day/week/month，不含分钟级，
 * 故五日分时(min5)无法经 westock 刷新。
 *
 * 数据源（二选一，自动回退）：
 *   主用：腾讯代理「分时K线」接口
 *     proxy.finance.qq.com/ifzqgtimg/appstock/app/kline/mkline?param=<前缀+代码>,m5,,<count>
 *     直接返回 5 分钟 OHLC 棒数组（含 open/close/high/low/volume），无需再聚合 1 分钟。
 *     单根：["YYYYMMDDHHMM", open, close, high, low, vol, {}, ...]
 *   兜底：腾讯代理「1分钟分时」接口（历史旧路径，偶发只回首日片段时回退）
 *     proxy.finance.qq.com/ifzqgtimg/appstock/app/minute/query?code=<前缀+代码>&day=YYYY-MM-DD
 *
 * min5 单根格式（与 stock-selection-system.html prepData 完全一致）：
 *   [ "YYYYMMDD HHMM", open, close, high, low, vol(手) ]
 *
 * 容错原则：
 *  - 某股票某交易日拉取失败 / 返回空 → 跳过该日，不编造数据
 *  - 某股票全部交易日都失败 → 保留其原有 min5（不清空，避免数据丢失）
 *  - 网络层异常 → 记录并继续，整体不中断
 *
 * 用法：
 *   node fetch_min5.js [importFinalPath] [days] [--out=path] [--anchor=YYYY-MM-DD]
 *   默认 importFinalPath = 选股结果/import_final.json，days = 5
 */
'use strict';

const fs = require('fs');
const path = require('path');

// ---------- 参数 ----------
const argv = process.argv.slice(2);
let importPath = 'D:/WorkBuddy/选股结果/import_final.json';
let days = 5;
let outPath = null;
let anchor = null; // 可选：锚定“今天”的日期(YYYY-MM-DD)，用于节假日场景下取最近 N 个交易日
for (const a of argv) {
  if (a.startsWith('--out=')) outPath = a.slice('--out='.length);
  else if (a.startsWith('--anchor=')) anchor = a.slice('--anchor='.length);
  else if (/^\d+$/.test(a)) days = parseInt(a, 10);
  else if (a && !a.startsWith('--')) importPath = a;
}
if (!outPath) outPath = importPath;

const MKLINE = 'https://proxy.finance.qq.com/ifzqgtimg/appstock/app/kline/mkline';
const MINUTE = 'https://proxy.finance.qq.com/ifzqgtimg/appstock/app/minute/query';
const MKLINE_COUNT = 480;   // 取近 ~10 个交易日 5 分钟棒，足以覆盖锚定日前 5 个交易日
const CONCURRENCY = 6;      // 并发请求数
const REQ_TIMEOUT = 12000;  // 单请求超时(ms)
const RETRIES = 2;          // 失败重试次数

// ---------- 工具 ----------
function marketPrefix(code) {
  const c = String(code).trim();
  const lead = c[0];
  return (lead === '6' || lead === '9') ? 'sh' : 'sz';
}
function ymdToCompact(ymd) { // "2026-07-28" -> "20260728"
  return ymd.replace(/-/g, '');
}
function pad2(n) { return n < 10 ? '0' + n : '' + n; }

// 生成候选交易日（从锚定日期往回 lookback 个日历日，仅工作日），返回 YYYY-MM-DD 数组（新->旧）
function candidateTradingDates(n, lookback, anchorStr) {
  const out = [];
  const today = anchorStr ? new Date(anchorStr + 'T00:00:00') : new Date();
  for (let i = 0; i < lookback && out.length < n; i++) {
    const d = new Date(today);
    d.setDate(today.getDate() - i);
    const dow = d.getDay();
    if (dow === 0 || dow === 6) continue; // 跳过周末
    out.push(d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate()));
  }
  return out; // 新->旧
}

// 单日 1 分钟分时 -> 5 分钟 OHLC 聚合（兜底路径用）
function aggregateDay(points, dateCompact) {
  const bars = [];
  let prevCum = 0;
  let cur = null;
  let bi = -1;
  for (let i = 0; i < points.length; i++) {
    const parts = String(points[i]).trim().split(/\s+/);
    if (parts.length < 3) continue;
    const hhmm = parts[0];
    const price = parseFloat(parts[1]);
    const cumVol = parseFloat(parts[2]);
    if (!hhmm || isNaN(price) || isNaN(cumVol)) continue;
    const bucket = Math.floor(i / 5);
    if (cur === null || bucket !== bi) {
      if (cur) { cur.vol = Math.max(0, cur.cumEnd - prevCum); bars.push(cur); prevCum = cur.cumEnd; }
      bi = bucket;
      cur = { t: dateCompact + ' ' + hhmm, open: price, high: price, low: price, close: price, cumEnd: cumVol };
    } else {
      if (price > cur.high) cur.high = price;
      if (price < cur.low) cur.low = price;
      cur.close = price; cur.cumEnd = cumVol;
    }
  }
  if (cur) { cur.vol = Math.max(0, cur.cumEnd - prevCum); bars.push(cur); }
  return bars.map(b => [b.t, b.open, b.close, b.high, b.low, b.vol]);
}

// 主用：mkline m5 直接返回 5 分钟 OHLC；按候选日期集合过滤，时间格式 YYYYMMDDHHMM -> YYYYMMDD HHMM
function parseMkline(arr, dateSet) {
  const out = [];
  for (const b of arr) {
    if (!Array.isArray(b) || b.length < 6) continue;
    const tRaw = String(b[0]);
    if (tRaw.length < 12) continue;
    const date8 = tRaw.slice(0, 8);
    if (dateSet && !dateSet.has(date8)) continue; // 只保留锚定日前 N 交易日
    const time4 = tRaw.slice(8, 12);
    const t = date8 + ' ' + time4;
    const open = parseFloat(b[1]); const close = parseFloat(b[2]);
    const high = parseFloat(b[3]); const low = parseFloat(b[4]); const vol = parseFloat(b[5]);
    if ([open, close, high, low, vol].some(x => isNaN(x))) continue;
    out.push([t, open, close, high, low, vol]);
  }
  out.sort((a, b) => a[0] < b[0] ? -1 : (a[0] > b[0] ? 1 : 0));
  return out;
}

async function fetchUrl(url) {
  for (let attempt = 0; attempt <= RETRIES; attempt++) {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), REQ_TIMEOUT);
    try {
      const r = await fetch(url, { headers: { 'User-Agent': 'Mozilla/5.0', 'Referer': 'https://gu.qq.com/' }, signal: ctrl.signal });
      clearTimeout(timer);
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return await r.json();
    } catch (e) {
      clearTimeout(timer);
      if (attempt === RETRIES) throw e;
      await new Promise(r => setTimeout(r, 300));
    }
  }
  throw new Error('unreachable');
}

// 取单只股票的 min5（主用 mkline，兜底 minute/query）
async function fetchStockMin5(full, dateList) {
  // 主用 mkline
  try {
    const j = await fetchUrl(`${MKLINE}?param=${full},m5,,${MKLINE_COUNT}`);
    const node = j && j.data && j.data[full];
    const arr = node && node.m5;
    if (Array.isArray(arr) && arr.length) {
      const bars = parseMkline(arr, new Set(dateList.map(ymdToCompact)));
      if (bars.length) return bars;
    }
  } catch (e) { /* fall through */ }

  // 兜底：逐日 minute/query（旧路径，部分历史日可能只回首日片段，但尽力补全）
  const out = [];
  let any = false;
  for (const ymd of dateList) {
    try {
      const j = await fetchUrl(`${MINUTE}?code=${full}&day=${ymd}`);
      const node = j && j.data && j.data[full] && j.data[full].data;
      const arr = node && node.data;
      if (Array.isArray(arr) && arr.length) {
        const dayBars = aggregateDay(arr, ymdToCompact(ymd));
        if (dayBars.length) { any = true; for (const b of dayBars) out.push(b); }
      }
    } catch (e) { /* skip day */ }
  }
  if (!any) return null;
  out.sort((a, b) => a[0] < b[0] ? -1 : (a[0] > b[0] ? 1 : 0));
  return out;
}

// 并发池执行
async function pool(items, worker, conc) {
  const out = new Array(items.length);
  let idx = 0;
  async function run() {
    while (idx < items.length) {
      const my = idx++;
      out[my] = await worker(items[my], my);
    }
  }
  const ps = [];
  for (let i = 0; i < conc; i++) ps.push(run());
  await Promise.all(ps);
  return out;
}

// ---------- 主流程 ----------
async function main() {
  console.log(`[fetch_min5] 读取 ${importPath}`);
  const raw = fs.readFileSync(importPath, 'utf8');
  const data = JSON.parse(raw);
  const items = Array.isArray(data) ? data : (data.items || []);
  if (!items.length) { console.log('[fetch_min5] 无候选股，退出'); return; }

  const dateList = candidateTradingDates(days, Math.max(14, days * 3 + 4), anchor);
  console.log(`[fetch_min5] 候选交易日(${dateList.length}): ${dateList.join(', ')}`);

  let okStocks = 0, skipStocks = 0, totalBars = 0;
  const perDayCount = {};

  const results = await pool(items, async (stock) => {
    const code = stock.code;
    if (!code) return null;
    const full = marketPrefix(code) + code;
    let bars = null;
    try { bars = await fetchStockMin5(full, dateList); }
    catch (e) { bars = null; }
    return { code, bars };
  }, CONCURRENCY);

  for (let i = 0; i < items.length; i++) {
    const res = results[i];
    const stock = items[i];
    if (!res || !res.bars || !res.bars.length) { skipStocks++; continue; }
    const dayBars = res.bars;
    // 与既有 min5 合并去重（按时间），保留历史避免部分失败丢数据
    const merged = {};
    const existing = (stock.kline && stock.kline.min5) || [];
    for (const b of existing) merged[b[0]] = b;
    for (const b of dayBars) merged[b[0]] = b;
    const finalBars = Object.values(merged).sort((a, b) => a[0] < b[0] ? -1 : (a[0] > b[0] ? 1 : 0));
    if (!stock.kline || typeof stock.kline !== 'object') stock.kline = {};
    stock.kline.min5 = finalBars;
    stock.kline.min5UpdatedAt = new Date().toISOString().slice(0, 10);
    okStocks++;
    totalBars += finalBars.length;
    for (const b of finalBars) { const d = b[0].slice(0, 10); perDayCount[d] = (perDayCount[d] || 0) + 1; }
  }

  // 写回（先备份）
  const bak = outPath + '.min5bak';
  fs.writeFileSync(bak, raw, 'utf8');
  fs.writeFileSync(outPath, JSON.stringify(data, null, 2), 'utf8');

  console.log(`[fetch_min5] 完成: 成功 ${okStocks} 只 / 跳过(无数据) ${skipStocks} 只 / 总K线 ${totalBars} 根`);
  console.log(`[fetch_min5] 各交易日命中股票数: ${Object.entries(perDayCount).map(([d, c]) => d + '=' + c).join(', ')}`);
  console.log(`[fetch_min5] 备份: ${bak}`);
}

main().then(() => process.exit(0)).catch(e => {
  console.error('[fetch_min5] FATAL', e);
  process.exit(1);
});
