"use strict";

const LOT_CHIPS = [
  ["100", 100],
  ["1千", 1000],
  ["1万", 10000],
  ["10万", 100000],
];
const AMOUNT_CHIPS = [
  ["1000万", 1e7],
  ["1亿", 1e8],
  ["10亿", 1e9],
  ["100亿", 1e10],
];

const state = {
  symbol: sessionStorage.getItem("symbol") || "880001",
  tf: "1m",
  mode: "amount",
  orderType: "market",
  last: null,
  ordering: false,
  timer: 0,
};

const chart = {
  follow: true,
  viewCount: 120,
  viewEnd: null,
  pointer: null,
  drag: null,
  layout: null,
};

const els = {
  clock: document.getElementById("clock"),
  phase: document.getElementById("phase"),
  breadth: document.getElementById("breadth"),
  equity: document.getElementById("h-equity"),
  today: document.getElementById("h-today"),
  cash: document.getElementById("h-cash"),
  mEquity: document.getElementById("m-equity"),
  mToday: document.getElementById("m-today"),
  mCash: document.getElementById("m-cash"),
  name: document.getElementById("q-name"),
  meta: document.getElementById("q-meta"),
  flag: document.getElementById("q-flag"),
  price: document.getElementById("q-price"),
  pct: document.getElementById("q-pct"),
  ohlc: document.getElementById("ohlc"),
  positions: document.getElementById("positions"),
  trades: document.getElementById("trades"),
  tape: document.getElementById("tape"),
  estimate: document.getElementById("estimate"),
  canBuy: document.getElementById("can-buy"),
  canSell: document.getElementById("can-sell"),
  qty: document.getElementById("qty"),
  qtyLabel: document.getElementById("qty-label"),
  chips: document.getElementById("chips"),
  limitBox: document.getElementById("limit-box"),
  limitPrice: document.getElementById("limit-price"),
  orders: document.getElementById("orders"),
  buy: document.getElementById("buy"),
  sell: document.getElementById("sell"),
  follow: document.getElementById("follow"),
  gauge: document.getElementById("gauge"),
  active: document.getElementById("r-active"),
  net: document.getElementById("r-net"),
  buyN: document.getElementById("r-buy-n"),
  sellN: document.getElementById("r-sell-n"),
  followStrength: document.getElementById("r-follow"),
  ownership: document.getElementById("r-own"),
  retailSub: document.getElementById("retail-sub"),
  psychLabel: document.getElementById("r-psych"),
  psychBars: document.getElementById("psych-bars"),
  depthAsks: document.getElementById("depth-asks"),
  depthBids: document.getElementById("depth-bids"),
  depthSpread: document.getElementById("depth-spread"),
  depthSum: document.getElementById("depth-sum"),
  bookSub: document.getElementById("book-sub"),
  chart: document.getElementById("chart"),
  curve: document.getElementById("curve"),
  toasts: document.getElementById("toasts"),
};

function setHtml(el, html) {
  const scroller = el.closest(".table-wrap") || el;
  const top = scroller.scrollTop;
  el.innerHTML = html;
  scroller.scrollTop = top;
}

function esc(value) {
  return String(value).replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[ch]));
}

function tone(value) {
  if (value > 0) return "up";
  if (value < 0) return "down";
  return "flat";
}

function fmtPct(value) {
  const sign = value > 0 ? "+" : "";
  return `${sign}${value.toFixed(2)}%`;
}

function fmtPrice(value) {
  return Number(value).toFixed(2);
}

function fmtMoney(value) {
  const sign = value < 0 ? "-" : "";
  const abs = Math.abs(value);
  if (abs >= 1e8) return `${sign}${(abs / 1e8).toFixed(2)}亿`;
  if (abs >= 1e4) return `${sign}${(abs / 1e4).toFixed(2)}万`;
  return `${sign}${abs.toFixed(2)}`;
}

function fmtCount(value) {
  const abs = Math.abs(value);
  if (abs >= 1e8) return `${(value / 1e8).toFixed(2)}亿`;
  if (abs >= 1e4) return `${(value / 1e4).toFixed(2)}万`;
  return String(Math.round(value));
}

function toast(message, kind) {
  const item = document.createElement("div");
  item.className = `toast ${kind || ""}`;
  item.textContent = message;
  els.toasts.appendChild(item);
  setTimeout(() => item.remove(), 3600);
}

function priceImpact(notional, turnover) {
  const frac = notional / Math.max(turnover, 1);
  return Math.min(0.4, 0.1 * Math.log1p(frac * 5));
}

function renderChips() {
  const chips = state.mode === "lots" ? LOT_CHIPS : AMOUNT_CHIPS;
  const extra = state.mode === "lots" ? `<button type="button" data-chip="all">全部</button>` : "";
  els.chips.innerHTML = chips.map(([label, value]) => (
    `<button type="button" data-chip="${value}">${label}</button>`
  )).join("") + extra;
  els.qtyLabel.textContent = state.mode === "lots" ? "手数" : "金额（元）";
}

function setMode(mode) {
  state.mode = mode;
  document.querySelectorAll("[data-mode]").forEach((button) => {
    button.classList.toggle("on", button.dataset.mode === mode);
  });
  renderChips();
  updateEstimate();
}

function orderNotional() {
  const detail = state.last && state.last.detail;
  if (!detail) return null;
  const raw = Number(els.qty.value);
  if (!Number.isFinite(raw) || raw <= 0) return null;
  if (state.mode === "lots") return Math.floor(raw) * 100 * detail.price;
  return raw;
}

function setOrderType(otype) {
  state.orderType = otype === "limit" ? "limit" : "market";
  document.querySelectorAll("[data-otype]").forEach((button) => {
    button.classList.toggle("on", button.dataset.otype === state.orderType);
  });
  els.limitBox.hidden = state.orderType !== "limit";
  els.buy.textContent = state.orderType === "limit" ? "限价买" : "买入";
  els.sell.textContent = state.orderType === "limit" ? "限价卖" : "卖出";
  if (state.orderType === "limit" && !els.limitPrice.value) {
    syncLimitPrice("last");
  }
  updateEstimate();
}

function syncLimitPrice(kind) {
  const detail = state.last && state.last.detail;
  if (!detail) return;
  const book = detail.book || {};
  const bid = book.bids && book.bids[0] ? book.bids[0].price : detail.price;
  const ask = book.asks && book.asks[0] ? book.asks[0].price : detail.price;
  let px = detail.price;
  if (kind === "bid") px = bid;
  else if (kind === "ask") px = ask;
  else if (kind === "mid") px = (Number(bid) + Number(ask)) / 2;
  els.limitPrice.value = fmtPrice(px);
  updateEstimate();
}

function updateEstimate() {
  const detail = state.last && state.last.detail;
  const notional = orderNotional();
  if (!detail || notional == null) {
    els.estimate.textContent = "输入有效的手数或金额";
    return;
  }
  const cageLow = detail.cageLow != null ? detail.cageLow : detail.price * 0.98;
  const cageHigh = detail.cageHigh != null ? detail.cageHigh : detail.price * 1.02;
  if (state.orderType === "limit") {
    const limitPx = Number(els.limitPrice.value);
    if (!Number.isFinite(limitPx) || limitPx <= 0) {
      els.estimate.textContent = `笼子 ${fmtPrice(cageLow)}~${fmtPrice(cageHigh)} · 请输入限价`;
      return;
    }
    const outside = limitPx < cageLow - 1e-9 || limitPx > cageHigh + 1e-9;
    els.estimate.textContent = outside
      ? `限价 ${fmtPrice(limitPx)} 可挂 · 当前笼子 ${fmtPrice(cageLow)}~${fmtPrice(cageHigh)}，笼子覆盖后才会成交`
      : `限价 ${fmtPrice(limitPx)} 常驻盘口 · 笼子 ${fmtPrice(cageLow)}~${fmtPrice(cageHigh)} · 价到即成交`;
    return;
  }
  const impact = priceImpact(notional, detail.turnover);
  let buyFill = detail.price * Math.exp(impact * 0.7);
  let sellFill = detail.price * Math.exp(-impact * 0.7);
  buyFill = Math.min(buyFill, cageHigh);
  sellFill = Math.max(sellFill, cageLow);
  els.estimate.textContent =
    `笼子 ${fmtPrice(cageLow)}~${fmtPrice(cageHigh)} · 冲击 ±${(impact * 100).toFixed(2)}%` +
    ` · 买约 ${fmtPrice(buyFill)} · 卖约 ${fmtPrice(sellFill)}`;
}

function render(data) {
  state.last = data;
  if (!data.quotes.some((item) => item.code === state.symbol)) {
    state.symbol = data.quotes[0].code;
  }
  els.clock.textContent = data.clock.text;
  els.phase.textContent = data.paused ? "已暂停" : data.clock.phase;
  els.phase.classList.toggle("paused", data.paused);
  els.breadth.textContent =
    `${data.quotes[0] ? data.quotes[0].name : ""}  散户净流 ${fmtMoney(data.market.retailNet)}`;
  const account = data.account;
  els.equity.textContent = fmtMoney(account.equity);
  els.today.textContent = fmtMoney(account.todayPnl);
  els.today.className = `num ${tone(account.todayPnl)}`;
  els.cash.textContent = fmtMoney(account.cash);
  els.mEquity.textContent = fmtMoney(account.equity);
  els.mToday.textContent = fmtMoney(account.todayPnl);
  els.mToday.className = `num ${tone(account.todayPnl)}`;
  els.mCash.textContent = fmtMoney(account.cash);

  document.querySelectorAll("[data-speed]").forEach((button) => {
    button.classList.toggle("on", Number(button.dataset.speed) === data.speed);
  });

  const detail = data.detail;
  els.name.textContent = detail.name;
  els.meta.textContent =
    `${detail.code} · ${detail.sector} · 股本 ${fmtCount(detail.totalShares)}` +
    ` · 余 ${fmtCount(detail.availableShares)}`;
  els.flag.hidden = true;
  els.price.textContent = fmtPrice(detail.price);
  els.price.className = `num ${tone(detail.pct)}`;
  els.pct.textContent = fmtPct(detail.pct);
  els.pct.className = `num ${tone(detail.pct)}`;
  els.canBuy.textContent = `可买约 ${fmtCount(detail.affordableLots)} 手`;
  const heldLots = Number(detail.heldLots) || 0;
  const freeLots = detail.freeLots == null ? heldLots : Number(detail.freeLots) || 0;
  const frozenLots = Number(detail.frozenLots) || 0;
  const absorbLots = detail.absorbableLots == null ? freeLots : Number(detail.absorbableLots) || 0;
  const sellCap = Math.min(freeLots, absorbLots);
  els.canSell.textContent = frozenLots
    ? `可卖 ${fmtCount(sellCap)} 手（挂冻 ${fmtCount(frozenLots)}）`
    : detail.absorbableLots != null && freeLots > absorbLots
      ? `可卖 ${fmtCount(sellCap)} 手（盘口承接）`
      : `可卖 ${fmtCount(freeLots)} 手`;

  const net = detail.retailBuyAmt - detail.retailSellAmt;
  els.active.textContent = fmtCount(detail.activeRetail);
  els.net.textContent = fmtMoney(net);
  els.net.className = `num ${tone(net)}`;
  els.buyN.textContent = fmtCount(detail.retailBuyN);
  els.sellN.textContent = fmtCount(detail.retailSellN);
  const follow = detail.follow || 0;
  els.followStrength.textContent = follow === 0 ? "平静" : `${follow > 0 ? "追买" : "跟卖"} ${Math.abs(follow).toFixed(2)}`;
  els.followStrength.className = `num ${tone(follow)}`;
  els.ownership.textContent = `${(detail.ownershipPct || 0).toFixed(2)}%`;
  const psych = detail.psych || {};
  const psychLabel = psych.label || "观望";
  els.psychLabel.textContent = psychLabel;
  const psychTips = {
    "恐慌砸盘": "回撤加速，市价抛售、撤买单",
    "追涨FOMO": "靠近高点追买，挂单贴市",
    "贪婪惜售": "涨势中偏买、卖盘变薄",
    "恐惧避险": "偏卖、挂单远离、买盘变薄",
    "落袋为安": "处置效应：逢高兑现",
    "套牢抄底": "套牢惜售，下跌中抄底挂买",
    "跟风羊群": "跟随主力大单追买",
    "跟风出逃": "跟随主力大单抛售",
    "观望": "情绪平稳，按量能节奏成交",
  };
  els.retailSub.textContent = psychTips[psychLabel] || "心理驱动买卖与挂单形态";
  if (els.psychBars) {
    ["fear", "greed", "fomo", "panic"].forEach((key) => {
      const bar = els.psychBars.querySelector(`[data-k="${key}"]`);
      if (!bar) return;
      const val = Math.max(0, Math.min(1, Number(psych[key]) || 0));
      bar.style.setProperty("--w", `${(val * 100).toFixed(0)}%`);
    });
  }
  const gauge = Math.max(0, Math.min(100, (detail.sentiment + 1) * 50));
  els.gauge.style.left = `${gauge}%`;

  renderBook(detail);

  setHtml(els.tape, detail.tape.length ? detail.tape.map((item) => `
    <li class="${item.whale ? "whale" : ""}">
      <span>${esc(item.time)}</span>
      <span class="${item.side === "buy" ? "up" : "down"}">${item.whale ? "主力" : "散户"}${item.side === "buy" ? "买" : "卖"}</span>
      <span class="num">${fmtCount(item.qty)}</span>
      <span class="num">${fmtPrice(item.price)}</span>
    </li>
  `).join("") : `<li class="empty">等待成交</li>`);

  setHtml(els.positions, data.positions.length ? data.positions.map((row) => `
    <tr data-code="${row.code}">
      <td>${esc(row.name)}<br><span class="muted">${row.code}</span></td>
      <td class="num">${fmtCount(row.lots)}手</td>
      <td class="num">${fmtPrice(row.avg)}</td>
      <td class="num">${fmtPrice(row.price)}</td>
      <td class="num ${tone(row.pnl)}">${fmtMoney(row.pnl)}<br>${fmtPct(row.pnlPct)}</td>
    </tr>
  `).join("") : `<tr><td class="empty" colspan="5">暂无持仓</td></tr>`);

  const orders = data.orders || [];
  setHtml(els.orders, orders.length ? orders.map((row) => `
    <tr data-code="${row.code}">
      <td class="${row.side === "buy" ? "up" : "down"}">${row.side === "buy" ? "买" : "卖"}</td>
      <td class="num">${fmtPrice(row.price)}</td>
      <td class="num">${fmtCount(row.lots)}/${fmtCount(row.origLots)}</td>
      <td><button type="button" class="cancel-btn" data-cancel="${row.id}">撤单</button></td>
    </tr>
  `).join("") : `<tr><td class="empty" colspan="4">暂无挂单</td></tr>`);

  setHtml(els.trades, data.trades.length ? data.trades.slice(0, 30).map((row) => `
    <tr data-code="${row.code}">
      <td>${esc(row.time.slice(-5))}</td>
      <td>${esc(row.name)}</td>
      <td class="${row.side === "buy" ? "up" : "down"}">${row.side === "buy" ? "买入" : "卖出"}</td>
      <td class="num">${fmtPrice(row.price)}</td>
      <td class="num">${fmtMoney(row.amount)}</td>
      <td class="num ${tone(row.impact)}">${row.impact > 0 ? "+" : ""}${row.impact.toFixed(2)}%</td>
    </tr>
  `).join("") : `<tr><td class="empty" colspan="6">暂无成交</td></tr>`);

  els.follow.hidden = chart.follow;
  updateEstimate();
  drawChart();
  drawCurve(data.curve || []);
  showOhlc(hoveredCandle() || data.candles[data.candles.length - 1]);
}

function renderBook(detail) {
  const book = detail.book || { bids: [], asks: [], bidLots: 0, askLots: 0, locked: false };
  const asks = book.asks || [];
  const bids = book.bids || [];
  const fp = [
    book.locked ? 1 : 0,
    book.bidLevels || bids.length,
    book.askLevels || asks.length,
    book.bidLots || 0,
    book.askLots || 0,
    book.whaleBidLots || 0,
    book.whaleAskLots || 0,
    bids[0] && bids[0].price,
    bids[0] && bids[0].lots,
    asks[0] && asks[0].price,
    asks[0] && asks[0].lots,
    bids[bids.length - 1] && bids[bids.length - 1].price,
    asks[asks.length - 1] && asks[asks.length - 1].price,
  ].join("|");
  if (state.bookFp === fp) {
    const mine =
      (book.whaleBidLots || book.whaleAskLots)
        ? ` · 我方买${fmtCount(book.whaleBidLots || 0)}/卖${fmtCount(book.whaleAskLots || 0)}`
        : "";
    els.depthSum.textContent =
      `买${book.bidLevels || bids.length}档 ${fmtCount(book.bidLots || 0)}手` +
      ` / 卖${book.askLevels || asks.length}档 ${fmtCount(book.askLots || 0)}手` + mine;
    return;
  }
  state.bookFp = fp;

  let maxLots = 1;
  for (const row of asks) maxLots = Math.max(maxLots, row.lots || 0);
  for (const row of bids) maxLots = Math.max(maxLots, row.lots || 0);

  // 远端在上、卖一靠近中间；买一在上、远端在下
  const askRows = asks.slice().reverse().map((row) => {
    const width = row.lots ? Math.max(4, (row.lots / maxLots) * 100) : 0;
    const mine = row.whaleLots ? " mine" : "";
    const qty = row.lots
      ? (row.whaleLots ? `${fmtCount(row.lots)}(${fmtCount(row.whaleLots)})` : fmtCount(row.lots))
      : "--";
    return (
      `<div class="depth-row ask${row.lots ? "" : " empty"}${mine}">` +
      `<i class="bar" style="width:${width}%"></i>` +
      `<span class="tag">卖${row.level}</span>` +
      `<span class="px num">${row.lots ? fmtPrice(row.price) : "--"}</span>` +
      `<span class="qty num">${qty}</span>` +
      `</div>`
    );
  }).join("");

  const bidRows = bids.map((row) => {
    const width = row.lots ? Math.max(4, (row.lots / maxLots) * 100) : 0;
    const mine = row.whaleLots ? " mine" : "";
    const qty = row.lots
      ? (row.whaleLots ? `${fmtCount(row.lots)}(${fmtCount(row.whaleLots)})` : fmtCount(row.lots))
      : "--";
    return (
      `<div class="depth-row bid${row.lots ? "" : " empty"}${mine}">` +
      `<i class="bar" style="width:${width}%"></i>` +
      `<span class="tag">买${row.level}</span>` +
      `<span class="px num">${row.lots ? fmtPrice(row.price) : "--"}</span>` +
      `<span class="qty num">${qty}</span>` +
      `</div>`
    );
  }).join("");

  const askNearBottom = els.depthAsks.scrollHeight - els.depthAsks.scrollTop - els.depthAsks.clientHeight < 48;
  const bidNearTop = els.depthBids.scrollTop < 48;
  els.depthAsks.innerHTML = askRows || `<div class="depth-row ask empty"><span class="tag">卖</span><span class="px">--</span><span class="qty">--</span></div>`;
  els.depthBids.innerHTML = bidRows || `<div class="depth-row bid empty"><span class="tag">买</span><span class="px">--</span><span class="qty">--</span></div>`;
  if (askNearBottom) els.depthAsks.scrollTop = els.depthAsks.scrollHeight;
  if (bidNearTop) els.depthBids.scrollTop = 0;

  const bestAsk = asks.find((row) => row.lots > 0);
  const bestBid = bids.find((row) => row.lots > 0);
  if (bestAsk && bestBid) {
    els.depthSpread.textContent = `价差 ${(bestAsk.price - bestBid.price).toFixed(2)}`;
  } else if (book.locked) {
    els.depthSpread.textContent = "锁仓 · 仅买盘";
  } else {
    els.depthSpread.textContent = "价差 --";
  }
  const mine =
    (book.whaleBidLots || book.whaleAskLots)
      ? ` · 我方买${fmtCount(book.whaleBidLots || 0)}/卖${fmtCount(book.whaleAskLots || 0)}`
      : "";
  els.depthSum.textContent =
    `买${book.bidLevels || bids.length}档 ${fmtCount(book.bidLots || 0)}手` +
    ` / 卖${book.askLevels || asks.length}档 ${fmtCount(book.askLots || 0)}手` + mine;
  els.bookSub.textContent = book.locked
    ? "锁仓·仅买盘"
    : `撮合定价 · ${book.levels || 1000}档`;
}

function showOhlc(candle) {
  if (!candle) {
    els.ohlc.innerHTML = "";
    return;
  }
  const pct = candle.o ? ((candle.c / candle.o - 1) * 100) : 0;
  const cells = [
    ["时间", candle.t],
    ["开", fmtPrice(candle.o)],
    ["高", fmtPrice(candle.h)],
    ["低", fmtPrice(candle.l)],
    ["收", fmtPrice(candle.c)],
    ["量", fmtCount(candle.v)],
    ["涨跌", fmtPct(pct)],
  ];
  els.ohlc.innerHTML = cells.map(([name, value]) => `<div><dt>${name}</dt><dd class="num">${value}</dd></div>`).join("");
}

function movingAverage(candles, period) {
  const result = new Array(candles.length).fill(null);
  let sum = 0;
  for (let i = 0; i < candles.length; i += 1) {
    sum += candles[i].c;
    if (i >= period) sum -= candles[i - period].c;
    if (i >= period - 1) result[i] = sum / period;
  }
  return result;
}

function visibleWindow(candles) {
  const total = candles.length;
  const count = Math.min(chart.viewCount, total);
  let end = chart.follow || chart.viewEnd == null ? total : chart.viewEnd;
  end = Math.max(count, Math.min(total, end));
  return { start: end - count, end, count, total };
}

function hoveredCandle() {
  const data = state.last;
  if (!data || !chart.pointer || !chart.layout) return null;
  const { start, slot, left, width } = chart.layout;
  if (chart.pointer.x < left || chart.pointer.x > left + width) return null;
  const index = start + Math.floor((chart.pointer.x - left) / slot);
  return data.candles[index] || null;
}

function drawChart() {
  const canvas = els.chart;
  const data = state.last;
  const rect = canvas.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  canvas.width = Math.max(1, Math.floor(rect.width * dpr));
  canvas.height = Math.max(1, Math.floor(rect.height * dpr));
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, rect.width, rect.height);
  ctx.font = "12px Liberation Sans, sans-serif";
  if (!data || !data.candles.length || rect.width < 20) {
    ctx.fillStyle = "#8b98ab";
    ctx.fillText("等待行情", 16, 28);
    return;
  }

  const candles = data.candles;
  const ma5 = movingAverage(candles, 5);
  const ma10 = movingAverage(candles, 10);
  const ma20 = movingAverage(candles, 20);
  const view = visibleWindow(candles);
  const left = 8;
  const right = 68;
  const top = 12;
  const bottom = 22;
  const gap = 10;
  const plotW = Math.max(10, rect.width - left - right);
  const plotH = Math.max(10, rect.height - top - bottom);
  const volH = Math.max(28, plotH * 0.22);
  const priceH = plotH - volH - gap;
  const slot = plotW / view.count;

  let low = Infinity;
  let high = -Infinity;
  let volMax = 1;
  const markByKey = new Map();
  for (const mark of data.marks || []) {
    if (!markByKey.has(mark.key)) markByKey.set(mark.key, []);
    markByKey.get(mark.key).push(mark);
  }
  for (let i = view.start; i < view.end; i += 1) {
    const candle = candles[i];
    low = Math.min(low, candle.l);
    high = Math.max(high, candle.h);
    volMax = Math.max(volMax, candle.v);
    for (const series of [ma5, ma10, ma20]) {
      if (series[i] != null) {
        low = Math.min(low, series[i]);
        high = Math.max(high, series[i]);
      }
    }
    for (const mark of markByKey.get(candle.key) || []) {
      low = Math.min(low, mark.price);
      high = Math.max(high, mark.price);
    }
  }
  if (!Number.isFinite(low) || high - low < 1e-6) {
    const mid = candles[view.end - 1].c;
    low = mid * 0.99;
    high = mid * 1.01;
  }
  const pad = (high - low) * 0.08;
  low -= pad;
  high += pad;

  chart.layout = { start: view.start, end: view.end, slot, left, width: plotW, top, priceH, low, high };

  const yPrice = (value) => top + (high - value) / (high - low) * priceH;
  const yVol = (value) => top + priceH + gap + (1 - value / volMax) * volH;

  ctx.strokeStyle = "#243041";
  ctx.lineWidth = 1;
  ctx.beginPath();
  for (let i = 0; i <= 4; i += 1) {
    const y = top + (priceH * i) / 4;
    ctx.moveTo(left, y);
    ctx.lineTo(left + plotW, y);
    const price = high - (high - low) * (i / 4);
    ctx.fillStyle = "#8b98ab";
    ctx.textAlign = "left";
    ctx.fillText(fmtPrice(price), left + plotW + 6, y + 4);
  }
  ctx.stroke();

  const last = candles[view.end - 1];
  ctx.strokeStyle = "rgba(224,177,90,0.45)";
  ctx.setLineDash([3, 3]);
  ctx.beginPath();
  const lastY = yPrice(last.c);
  ctx.moveTo(left, lastY);
  ctx.lineTo(left + plotW, lastY);
  ctx.stroke();
  ctx.setLineDash([]);
  ctx.fillStyle = last.c >= last.o ? "#ff5d63" : "#2fce86";
  ctx.fillRect(left + plotW + 4, lastY - 8, 58, 16);
  ctx.fillStyle = "#0b0e13";
  ctx.fillText(fmtPrice(last.c), left + plotW + 8, lastY + 4);

  function drawLine(series, color) {
    ctx.beginPath();
    let started = false;
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.2;
    for (let i = view.start; i < view.end; i += 1) {
      if (series[i] == null) continue;
      const x = left + (i - view.start + 0.5) * slot;
      const y = yPrice(series[i]);
      if (!started) {
        ctx.moveTo(x, y);
        started = true;
      } else {
        ctx.lineTo(x, y);
      }
    }
    ctx.stroke();
  }

  for (let i = view.start; i < view.end; i += 1) {
    const candle = candles[i];
    const x = left + (i - view.start + 0.5) * slot;
    const up = candle.c >= candle.o;
    const color = up ? "#ff5d63" : "#2fce86";
    ctx.strokeStyle = color;
    ctx.fillStyle = color;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(x, yPrice(candle.h));
    ctx.lineTo(x, yPrice(candle.l));
    ctx.stroke();
    const bodyTop = yPrice(Math.max(candle.o, candle.c));
    const bodyBot = yPrice(Math.min(candle.o, candle.c));
    const bodyH = Math.max(1, bodyBot - bodyTop);
    const bodyW = Math.max(1, slot * 0.66);
    ctx.fillRect(x - bodyW / 2, bodyTop, bodyW, bodyH);
    ctx.globalAlpha = 0.45;
    ctx.fillRect(x - bodyW / 2, yVol(candle.v), bodyW, top + priceH + gap + volH - yVol(candle.v));
    ctx.globalAlpha = 1;
    const marks = markByKey.get(candle.key) || [];
    marks.slice(0, 4).forEach((mark, index) => {
      const y = yPrice(mark.price) + (index - (marks.length - 1) / 2) * 6;
      drawMark(ctx, x, y, mark.side === "buy");
    });
  }
  drawLine(ma5, "#e0b15a");
  drawLine(ma10, "#63a1ff");
  drawLine(ma20, "#c084fc");

  ctx.fillStyle = "#8b98ab";
  const ticks = plotW < 380 ? 2 : plotW < 560 ? 3 : 4;
  for (let i = 0; i < ticks; i += 1) {
    const index = Math.round(view.start + ((view.count - 1) * i) / Math.max(1, ticks - 1));
    const candle = candles[index];
    if (!candle) continue;
    const x = left + (index - view.start + 0.5) * slot;
    if (i === 0) ctx.textAlign = "left";
    else if (i === ticks - 1) ctx.textAlign = "right";
    else ctx.textAlign = "center";
    const labelX = i === 0 ? left : i === ticks - 1 ? left + plotW : x;
    ctx.fillText(candle.t, labelX, rect.height - 6);
  }

  if (chart.pointer && chart.pointer.x >= left && chart.pointer.x <= left + plotW) {
    const index = view.start + Math.min(view.count - 1, Math.max(0, Math.floor((chart.pointer.x - left) / slot)));
    const x = left + (index - view.start + 0.5) * slot;
    ctx.strokeStyle = "rgba(230,237,246,0.35)";
    ctx.setLineDash([2, 2]);
    ctx.beginPath();
    ctx.moveTo(x, top);
    ctx.lineTo(x, top + priceH + gap + volH);
    if (chart.pointer.y >= top && chart.pointer.y <= top + priceH) {
      ctx.moveTo(left, chart.pointer.y);
      ctx.lineTo(left + plotW, chart.pointer.y);
    }
    ctx.stroke();
    ctx.setLineDash([]);
    showOhlc(candles[index]);
  }
}

function drawMark(ctx, x, y, buy) {
  ctx.fillStyle = buy ? "#ff5d63" : "#2fce86";
  ctx.beginPath();
  if (buy) {
    ctx.moveTo(x, y - 6);
    ctx.lineTo(x + 4.5, y + 3);
    ctx.lineTo(x - 4.5, y + 3);
  } else {
    ctx.moveTo(x, y + 6);
    ctx.lineTo(x + 4.5, y - 3);
    ctx.lineTo(x - 4.5, y - 3);
  }
  ctx.closePath();
  ctx.fill();
}

function drawCurve(points) {
  const canvas = els.curve;
  const ctx = canvas.getContext("2d");
  const width = canvas.width;
  const height = canvas.height;
  ctx.clearRect(0, 0, width, height);
  if (!points || points.length < 2) return;
  const values = points.map((item) => item.equity);
  let low = Math.min(...values);
  let high = Math.max(...values);
  if (high - low < 1) {
    low -= 1;
    high += 1;
  }
  ctx.beginPath();
  values.forEach((value, index) => {
    const x = (index / (values.length - 1)) * (width - 2) + 1;
    const y = 4 + (1 - (value - low) / (high - low)) * (height - 8);
    if (index === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  });
  ctx.strokeStyle = values[values.length - 1] >= values[0] ? "#ff5d63" : "#2fce86";
  ctx.lineWidth = 1.4;
  ctx.stroke();
}

async function poll() {
  try {
    const response = await fetch(`/api/state?symbol=${encodeURIComponent(state.symbol)}&tf=${state.tf}`);
    if (!response.ok) return;
    render(await response.json());
  } catch (error) {
    els.phase.textContent = "连接中断";
  }
}

async function place(side) {
  if (state.ordering || !state.last) return;
  const raw = Number(els.qty.value);
  if (!Number.isFinite(raw) || raw <= 0) {
    toast("请输入有效的手数或金额", "bad");
    return;
  }
  const payload = { symbol: state.symbol, side, type: state.orderType };
  if (state.mode === "lots") payload.lots = Math.floor(raw);
  else payload.amount = raw;
  if (state.orderType === "limit") {
    const limitPx = Number(els.limitPrice.value);
    if (!Number.isFinite(limitPx) || limitPx <= 0) {
      toast("请输入有效限价", "bad");
      return;
    }
    payload.price = limitPx;
  }
  state.ordering = true;
  els.buy.disabled = true;
  els.sell.disabled = true;
  try {
    const response = await fetch("/api/order", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const result = await response.json();
    toast(result.ok ? result.message : result.error, result.ok ? "ok" : "bad");
    await poll();
  } catch (error) {
    toast("下单失败，请确认服务还在运行", "bad");
  } finally {
    state.ordering = false;
    els.buy.disabled = false;
    els.sell.disabled = false;
  }
}

async function cancelOrder(orderId) {
  try {
    const response = await fetch("/api/cancel", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ orderId }),
    });
    const result = await response.json();
    toast(result.ok ? result.message : result.error, result.ok ? "ok" : "bad");
    await poll();
  } catch (error) {
    toast("撤单失败", "bad");
  }
}

async function setSpeed(speed) {
  await fetch("/api/control", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ speed }),
  });
  await poll();
}

function selectSymbol(code) {
  state.symbol = code;
  sessionStorage.setItem("symbol", code);
  chart.follow = true;
  chart.viewEnd = null;
  poll();
}

function bind() {
  renderChips();
  document.getElementById("order-types").addEventListener("click", (event) => {
    const button = event.target.closest("[data-otype]");
    if (button) setOrderType(button.dataset.otype);
  });
  document.getElementById("modes").addEventListener("click", (event) => {
    const button = event.target.closest("[data-mode]");
    if (button) setMode(button.dataset.mode);
  });
  els.chips.addEventListener("click", (event) => {
    const button = event.target.closest("[data-chip]");
    if (!button) return;
    if (button.dataset.chip === "all") {
      const detail = state.last ? state.last.detail : null;
      const lots = detail ? (detail.freeLots != null ? detail.freeLots : detail.heldLots) : 0;
      if (!lots) {
        toast("当前股票没有可卖持仓", "bad");
        return;
      }
      setMode("lots");
      els.qty.value = String(lots);
      updateEstimate();
      return;
    }
    els.qty.value = button.dataset.chip;
    updateEstimate();
  });
  document.getElementById("price-chips").addEventListener("click", (event) => {
    const button = event.target.closest("[data-px]");
    if (button) syncLimitPrice(button.dataset.px);
  });
  els.qty.addEventListener("input", updateEstimate);
  els.limitPrice.addEventListener("input", updateEstimate);
  els.buy.addEventListener("click", () => place("buy"));
  els.sell.addEventListener("click", () => place("sell"));
  els.orders.addEventListener("click", (event) => {
    const button = event.target.closest("[data-cancel]");
    if (button) cancelOrder(Number(button.dataset.cancel));
  });
  document.getElementById("speeds").addEventListener("click", (event) => {
    const button = event.target.closest("[data-speed]");
    if (button) setSpeed(Number(button.dataset.speed));
  });
  document.getElementById("tf").addEventListener("click", (event) => {
    const button = event.target.closest("[data-tf]");
    if (!button) return;
    state.tf = button.dataset.tf;
    document.querySelectorAll("[data-tf]").forEach((item) => {
      item.classList.toggle("on", item === button);
    });
    chart.follow = true;
    chart.viewEnd = null;
    chart.viewCount = state.tf === "1d" ? 140 : 120;
    poll();
  });
  document.getElementById("positions").addEventListener("click", (event) => {
    const row = event.target.closest("tr[data-code]");
    if (row) selectSymbol(row.dataset.code);
  });
  document.getElementById("trades").addEventListener("click", (event) => {
    const row = event.target.closest("tr[data-code]");
    if (row) selectSymbol(row.dataset.code);
  });
  document.getElementById("reset").addEventListener("click", async () => {
    if (!window.confirm("清空持仓和成交，资金恢复为 1000 亿？行情不会重置。")) return;
    const response = await fetch("/api/reset", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    const result = await response.json();
    toast(result.message || "已重置", "ok");
    await poll();
  });
  els.follow.addEventListener("click", () => {
    chart.follow = true;
    chart.viewEnd = null;
    drawChart();
    els.follow.hidden = true;
  });

  const canvas = els.chart;
  canvas.addEventListener("pointerdown", (event) => {
    canvas.setPointerCapture(event.pointerId);
    const total = state.last ? state.last.candles.length : 0;
    chart.drag = {
      x: event.clientX,
      end: chart.follow ? total : chart.viewEnd,
      moved: false,
    };
  });
  canvas.addEventListener("pointermove", (event) => {
    const rect = canvas.getBoundingClientRect();
    chart.pointer = { x: event.clientX - rect.left, y: event.clientY - rect.top };
    if (chart.drag && chart.layout) {
      const dx = event.clientX - chart.drag.x;
      if (Math.abs(dx) > 4) chart.drag.moved = true;
      if (chart.drag.moved) {
        const shift = Math.round(dx / chart.layout.slot);
        const total = state.last.candles.length;
        const count = Math.min(chart.viewCount, total);
        let end = chart.drag.end - shift;
        if (end >= total) {
          chart.follow = true;
          chart.viewEnd = null;
        } else {
          chart.follow = false;
          chart.viewEnd = Math.max(count, end);
        }
        els.follow.hidden = chart.follow;
      }
    }
    drawChart();
  });
  canvas.addEventListener("pointerup", () => { chart.drag = null; });
  canvas.addEventListener("pointerleave", () => {
    if (!chart.drag) {
      chart.pointer = null;
      drawChart();
      if (state.last) showOhlc(state.last.candles[state.last.candles.length - 1]);
    }
  });
  canvas.addEventListener("wheel", (event) => {
    event.preventDefault();
    const factor = event.deltaY > 0 ? 1.15 : 0.87;
    chart.viewCount = Math.max(24, Math.min(420, Math.round(chart.viewCount * factor)));
    drawChart();
  }, { passive: false });
  new ResizeObserver(() => drawChart()).observe(canvas.parentElement);
}

bind();
poll();
state.timer = setInterval(poll, 400);
