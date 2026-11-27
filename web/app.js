/* 金价观测台 —— 前端
   每 3 秒轮询 /api/state；数字频繁刷新，因此价格本身不做动画，
   只有图表重绘和报警浮层的入场有动作。 */

const POLL_MS = 3000;
const GAP_BREAK_S = 600;   // 超过 10 分钟的空档（午休/收盘）不连线

const el = (id) => document.getElementById(id);
const ui = {
  live: el('live'), liveText: el('liveText'),
  price: el('price'),
  priceLabel: el('priceLabel'), sourceNote: el('sourceNote'),
  deltaLow: el('deltaLow'), deltaLowText: el('deltaLowText'),
  deltaHigh: el('deltaHigh'), deltaHighText: el('deltaHighText'),
  windowLabel: el('windowLabel'), tickTime: el('tickTime'),
  xau: el('xau'), xauChg: el('xauChg'), fx: el('fx'), conv: el('conv'),
  dayRange: el('dayRange'), rangeText: el('rangeText'),
  pointCount: el('pointCount'), alertList: el('alertList'), alertCount: el('alertCount'),
  threshold: el('thresholdAbs'), window: el('window'), cooldown: el('cooldown'),
  sound: el('sound'), notify: el('notify'), testBtn: el('testBtn'),
  dataPath: el('dataPath'), chart: el('chart'),
};

let state = null;
let seenAlerts = new Set();
let overlayTimer = null;
let lastSeriesKey = '';

// ── 格式化 ──────────────────────────────────────────────

const nf = (v, d = 2) => (v === null || v === undefined || Number.isNaN(v))
  ? '—'
  : Number(v).toLocaleString('zh-CN', { minimumFractionDigits: d, maximumFractionDigits: d });

const hhmmss = (iso) => iso ? iso.slice(11, 19) : '—';
const hhmm = (iso) => iso ? iso.slice(11, 16) : '—';
const pct = (v) => `${v > 0 ? '+' : ''}${v.toFixed(2)}%`;
const yuan = (v) => `${v > 0 ? '+' : ''}${v.toFixed(2)}`;
const minutes = (s) => (s >= 3600 ? `${Math.round(s / 3600)} 小时` : `${Math.round(s / 60)} 分钟`);

// ── 轮询 ────────────────────────────────────────────────

async function poll() {
  try {
    const res = await fetch('/api/state', { cache: 'no-store' });
    state = await res.json();
    render(state);
    setLive('ok');
  } catch {
    setLive('error');
  }
  setTimeout(poll, POLL_MS);
}

function setLive(kind) {
  const map = { ok: '实时', error: '连不上本地服务', waiting: '连接中', stale: '数据滞后' };
  const stale = state?.latest ? Date.now() - state.latest.ts * 1000 : Infinity;
  const next = (kind === 'ok' && stale > 30000) ? 'stale' : kind;
  ui.live.dataset.state = next;
  ui.liveText.textContent = map[next] || '实时';
}

// ── 渲染 ────────────────────────────────────────────────

function render(s) {
  const cfg = s.config || {};
  const latest = s.latest;
  const series = s.series || [];
  const win = s.window;

  if (document.activeElement?.tagName !== 'INPUT') {
    ui.threshold.value = cfg.threshold_abs;
    ui.window.value = cfg.window_seconds;
    ui.cooldown.value = cfg.cooldown_seconds;
  }
  ui.sound.checked = cfg.sound !== false;
  ui.notify.checked = cfg.notify !== false;

  if (!latest) {
    ui.price.textContent = '—';
    return;
  }

  ui.price.textContent = nf(latest.cny_gram, 2);
  ui.tickTime.textContent = hhmmss(latest.iso);
  ui.windowLabel.textContent = `近 ${minutes(cfg.window_seconds)}区间`;

  // 沪金收盘后自动切到国际金折算，标题和提示都要跟着变，否则用户以为价格卡住了
  const stale = !!latest.au0_stale;
  ui.priceLabel.textContent = stale ? '国际金折算 · 人民币/克' : '沪金连续 · 人民币/克';
  if (stale) {
    const closed = latest.au0_close_iso || '收盘';
    ui.sourceNote.hidden = false;
    ui.sourceNote.textContent =
      `沪金 ${closed} 已收盘，改按伦敦金 × 汇率 ÷ 31.1035 折算（与沪金有升水差，仅供参考）`;
  } else {
    ui.sourceNote.hidden = true;
  }

  // 距离窗口低点 / 高点的绝对价差（元/克）
  if (win) {
    const upAbs = latest.cny_gram - win.low;
    const downAbs = win.high - latest.cny_gram;
    ui.deltaLowText.textContent = `${yuan(upAbs)} 元`;
    ui.deltaHighText.textContent = `${yuan(-downAbs)} 元`;
    // 接近阈值时上色，平时保持中性
    const near = cfg.threshold_abs * 0.6;
    ui.deltaLow.dataset.dir = upAbs >= cfg.threshold_abs ? 'up' : (upAbs >= near ? 'warn' : 'flat');
    ui.deltaHigh.dataset.dir = downAbs >= cfg.threshold_abs ? 'down' : (downAbs >= near ? 'warn' : 'flat');
  }

  // 明细
  const xauLast = latest.xau_usd;
  const fx = latest.usdcny;
  ui.xau.textContent = xauLast ? nf(xauLast, 2) : '—';
  const xauSeries = series.map((p) => p.xau_usd).filter(Boolean);
  if (xauLast && xauSeries.length > 1 && xauSeries[0]) {
    const c = (xauLast - xauSeries[0]) / xauSeries[0] * 100;
    ui.xauChg.textContent = `${pct(c)} 较今日首笔`;
    ui.xauChg.style.color = c >= 0 ? 'var(--up)' : 'var(--down)';
  } else {
    ui.xauChg.textContent = '—';
    ui.xauChg.style.color = '';
  }
  ui.fx.textContent = fx ? nf(fx, 4) : '—';
  ui.conv.textContent = (xauLast && fx) ? nf(xauLast * fx / 31.1034768, 2) : '—';

  const srcPrices = series.filter((p) => p.source === latest.source).map((p) => p.cny_gram).filter(Boolean);
  if (srcPrices.length > 1) {
    const lo = Math.min(...srcPrices), hi = Math.max(...srcPrices);
    ui.dayRange.textContent = `${nf(lo, 1)}–${nf(hi, 1)}`;
    ui.rangeText.textContent = `当日振幅 ${nf((hi - lo) / lo * 100, 2)}%`;
  }

  const st = s.series_stats || {};
  ui.pointCount.textContent = st.downsampled
    ? `原始 ${st.raw.toLocaleString('zh-CN')} 点 · 显示 ${st.shown} 点`
    : `${(st.raw || series.length).toLocaleString('zh-CN')} 个采样点`;

  renderAlerts(s.alerts || []);

  const key = `${series.length}|${series[series.length - 1]?.ts || 0}|${win?.low || 0}|${win?.high || 0}`;
  if (key !== lastSeriesKey) {
    lastSeriesKey = key;
    drawChart(series, win, s.alerts || []);
  }

  ui.dataPath.textContent = s.paths?.database
    ? `${s.paths.database} · 今日 ${(s.db?.today_rows ?? 0).toLocaleString('zh-CN')} 行`
    : '—';
}

function basisLabel(a) {
  const m = Math.round((a.window_seconds || 0) / 60);
  return a.direction === 'up' ? `自${m}分钟低点` : `自${m}分钟高点`;
}

function renderAlerts(alerts) {
  const recent = [...alerts].reverse().slice(0, 6);
  ui.alertCount.textContent = `${alerts.length} 次`;

  if (!recent.length) {
    const th = (state?.config?.threshold_abs ?? 5);
    ui.alertList.innerHTML =
      `<li class="empty">还没有触发过报警。相对 30 分钟低点/高点变动超过 ${th} 元/克才会响。</li>`;
  } else {
    ui.alertList.innerHTML = recent.map((a) => {
      const tag = a.direction === 'up' ? '激增' : '急跌';
      const sim = a.simulated ? '<span class="sim">试</span>' : '';
      return `
      <li>
        <span class="tag ${a.direction}">${tag}${sim}</span>
        <span class="prices">${basisLabel(a)} · ${nf(a.from_price, 2)} → ${nf(a.to_price, 2)} · ${hhmm(a.iso)}</span>
        <span class="pct ${a.direction}">${yuan(a.delta_abs)} 元</span>
      </li>`;
    }).join('');
  }

  for (const a of alerts) {
    if (seenAlerts.has(a.ts)) continue;
    seenAlerts.add(a.ts);
    if (isFreshAlert(a)) showOverlay(a);
  }
  if (!alerts.length) seenAlerts = new Set();
}

const isFreshAlert = (a) => Date.now() - a.ts * 1000 < 15000;

// ── 报警浮层 ────────────────────────────────────────────

function showOverlay(a) {
  const up = a.direction === 'up';
  el('overlayCard').dataset.dir = up ? 'up' : 'down';
  el('overlayBadge').textContent = up ? '激增' : '急跌';
  el('overlayPct').textContent = `${yuan(a.delta_abs)} 元`;
  el('overlaySub').textContent = `${nf(a.from_price, 2)} → ${nf(a.to_price, 2)} 元/克`;
  el('overlayWindow').textContent = `${basisLabel(a)} · 约 ${nf(Math.abs(a.delta_pct), 2)}%`;
  el('overlayTime').textContent = `${hhmmss(a.iso)} · 沪金连续`;

  const overlay = el('overlay');
  overlay.hidden = false;
  overlay.dataset.phase = 'enter';
  requestAnimationFrame(() => requestAnimationFrame(() => { overlay.dataset.phase = 'shown'; }));

  beep(up);
  clearTimeout(overlayTimer);
  overlayTimer = setTimeout(hideOverlay, 25000);

  if ('Notification' in window && Notification.permission === 'granted') {
    new Notification(up ? '金价激增' : '金价急跌', {
      body: `${basisLabel(a)} ${yuan(a.delta_abs)} 元 · ${nf(a.from_price, 2)} → ${nf(a.to_price, 2)}`,
    });
  }
}

function hideOverlay() {
  const overlay = el('overlay');
  if (overlay.hidden) return;
  clearTimeout(overlayTimer);
  overlay.hidden = true;
}

el('overlayClose').addEventListener('click', hideOverlay);
el('overlayDismiss').addEventListener('click', hideOverlay);
el('overlay').addEventListener('click', (e) => { if (e.target.id === 'overlay') hideOverlay(); });
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') hideOverlay(); });

// 页面内声音兜底（浏览器要求先有交互；系统提醒由服务端 afplay 负责）
let audioCtx = null;
function beep(up) {
  try {
    audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtx.state === 'suspended') return;
    const now = audioCtx.currentTime;
    const notes = up ? [880, 1174] : [660, 440];
    notes.forEach((freq, i) => {
      const osc = audioCtx.createOscillator();
      const gain = audioCtx.createGain();
      osc.type = 'sine';
      osc.frequency.value = freq;
      gain.gain.setValueAtTime(0.0001, now + i * 0.16);
      gain.gain.exponentialRampToValueAtTime(0.12, now + i * 0.16 + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + i * 0.16 + 0.26);
      osc.connect(gain).connect(audioCtx.destination);
      osc.start(now + i * 0.16);
      osc.stop(now + i * 0.16 + 0.28);
    });
  } catch { /* 静默失败：系统提醒仍在 */ }
}

// ── 图表：当日走势 ──────────────────────────────────────

const canvas = ui.chart;
const ctx = canvas.getContext('2d');
let chartSeries = [];
let chartWindow = null;
let chartAlerts = [];
let geom = null;      // 当前绘制的几何信息，供鼠标命中测试用
let chartPts = [];
let hover = null;     // { ts, price } 鼠标指向的采样点

function sizeCanvas() {
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const rect = canvas.getBoundingClientRect();
  canvas.width = Math.max(1, Math.round(rect.width * dpr));
  canvas.height = Math.max(1, Math.round(rect.height * dpr));
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
}

function drawChart(series, win, alerts) {
  chartSeries = series; chartWindow = win; chartAlerts = alerts;
  paint();
}

/* 数据跨午休/收盘、或来源切换（沪金 → 国际金折算）时断开，
   避免把两段不同口径的行情用一条直线连起来 */
function splitSegments(points) {
  const segs = [];
  let cur = [];
  for (let i = 0; i < points.length; i++) {
    const p = points[i];
    const prev = cur[cur.length - 1];
    if (prev && (p.ts - prev.ts > GAP_BREAK_S || p.source !== prev.source)) {
      segs.push(cur);
      cur = [];
    }
    cur.push(p);
  }
  if (cur.length) segs.push(cur);
  return segs;
}

function paint() {
  sizeCanvas();
  const W = canvas.clientWidth;
  const H = canvas.clientHeight;
  const padL = 2, padR = 54, padT = 14, padB = 22;
  ctx.clearRect(0, 0, W, H);

  const pts = chartSeries.filter((p) => p.cny_gram);
  chartPts = pts;
  if (pts.length < 2) {
    ctx.fillStyle = 'rgba(255,255,255,0.28)';
    ctx.font = '12px -apple-system, sans-serif';
    ctx.fillText('今日数据积累中，稍等片刻…', 10, H / 2);
    return;
  }

  const t0 = pts[0].ts, t1 = pts[pts.length - 1].ts;
  const span = Math.max(60, t1 - t0);

  let lo = Math.min(...pts.map((p) => p.cny_gram));
  let hi = Math.max(...pts.map((p) => p.cny_gram));
  const minSpan = Math.max(hi * 0.0012, 0.05);
  if (hi - lo < minSpan) {
    const mid = (hi + lo) / 2;
    lo = mid - minSpan / 2;
    hi = mid + minSpan / 2;
  }
  const pad = (hi - lo) * 0.16;
  lo -= pad; hi += pad;
  const ySpan = hi - lo;

  const x = (ts) => padL + ((ts - t0) / span) * (W - padL - padR);
  const y = (v) => padT + (1 - (v - lo) / ySpan) * (H - padT - padB);
  geom = { t0, span, lo, hi, padL, padR, padT, padB, W, H, x, y };

  // 报警窗口（近 30 分钟）底纹
  if (chartWindow) {
    const wx0 = x(t1 - chartWindow.window_seconds);
    const wx1 = x(t1);
    if (wx1 > wx0 + 2) {
      ctx.fillStyle = 'rgba(227,178,100,0.05)';
      ctx.fillRect(Math.max(wx0, padL), padT, wx1 - Math.max(wx0, padL), H - padT - padB);
      ctx.strokeStyle = 'rgba(227,178,100,0.22)';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(Math.max(wx0, padL) + 0.5, padT);
      ctx.lineTo(Math.max(wx0, padL) + 0.5, H - padB);
      ctx.stroke();
    }
  }

  // 横向参考线 + 右侧刻度值
  ctx.lineWidth = 1;
  ctx.font = '10px "SF Mono", ui-monospace, monospace';
  ctx.textAlign = 'left';
  for (let i = 0; i <= 3; i++) {
    const gy = padT + (i / 3) * (H - padT - padB);
    ctx.strokeStyle = 'rgba(255,255,255,0.055)';
    ctx.beginPath();
    ctx.moveTo(padL, gy + 0.5);
    ctx.lineTo(W - padR, gy + 0.5);
    ctx.stroke();

    const value = hi - (i / 3) * ySpan;
    ctx.fillStyle = 'rgba(255,255,255,0.34)';
    ctx.fillText(value.toFixed(2), W - padR + 7, gy + 3.5);
  }

  const segs = splitSegments(pts);

  // 面积（逐段，避免跨空档连成一片）
  const grad = ctx.createLinearGradient(0, padT, 0, H - padB);
  grad.addColorStop(0, 'rgba(227,178,100,0.24)');
  grad.addColorStop(0.62, 'rgba(227,178,100,0.06)');
  grad.addColorStop(1, 'rgba(227,178,100,0)');
  ctx.fillStyle = grad;
  for (const seg of segs) {
    if (seg.length < 3) continue;
    ctx.beginPath();
    ctx.moveTo(x(seg[0].ts), y(seg[0].cny_gram));
    for (const p of seg) ctx.lineTo(x(p.ts), y(p.cny_gram));
    ctx.lineTo(x(seg[seg.length - 1].ts), H - padB);
    ctx.lineTo(x(seg[0].ts), H - padB);
    ctx.closePath();
    ctx.fill();
  }

  // 口径切换点（沪金收盘 → 国际金折算）：虚线标注，避免误读成价格跳空
  for (let i = 1; i < segs.length; i++) {
    const a = segs[i - 1][segs[i - 1].length - 1];
    const b = segs[i][0];
    if (a.source === b.source) continue;
    const bx = x(b.ts);
    ctx.save();
    ctx.setLineDash([3, 3]);
    ctx.strokeStyle = 'rgba(227,178,100,0.42)';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(bx + 0.5, padT);
    ctx.lineTo(bx + 0.5, H - padB);
    ctx.stroke();
    ctx.restore();
    ctx.fillStyle = 'rgba(227,178,100,0.8)';
    ctx.font = '10px -apple-system, sans-serif';
    ctx.textAlign = 'right';
    ctx.fillText('沪金收盘·转折算', bx - 5, padT + 9);
    ctx.textAlign = 'left';
  }

  // 折线
  ctx.strokeStyle = '#e3b264';
  ctx.lineWidth = 1.5;
  ctx.lineJoin = 'round';
  ctx.lineCap = 'round';
  for (const seg of segs) {
    if (seg.length < 2) continue;
    ctx.beginPath();
    seg.forEach((p, i) => {
      const px = x(p.ts), py = y(p.cny_gram);
      if (i === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
    });
    ctx.stroke();
  }

  // 报警标记
  for (const a of chartAlerts) {
    if (a.ts < t0) continue;
    const ax = x(a.ts);
    ctx.strokeStyle = a.direction === 'up' ? 'rgba(255,95,109,0.5)' : 'rgba(53,196,139,0.5)';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(ax + 0.5, padT);
    ctx.lineTo(ax + 0.5, H - padB);
    ctx.stroke();
    ctx.fillStyle = a.direction === 'up' ? '#ff5f6d' : '#35c48b';
    ctx.beginPath();
    ctx.arc(ax, padT + 3, 2, 0, Math.PI * 2);
    ctx.fill();
  }

  // 末点
  const last = pts[pts.length - 1];
  const lx = x(last.ts), ly = y(last.cny_gram);
  ctx.beginPath();
  ctx.arc(lx, ly, 7, 0, Math.PI * 2);
  ctx.fillStyle = 'rgba(227,178,100,0.16)';
  ctx.fill();
  ctx.beginPath();
  ctx.arc(lx, ly, 2.6, 0, Math.PI * 2);
  ctx.fillStyle = '#f6d9a6';
  ctx.fill();

  // 时间轴
  ctx.fillStyle = 'rgba(255,255,255,0.3)';
  ctx.font = '10.5px "SF Mono", ui-monospace, monospace';
  const ticks = 5;
  for (let i = 0; i <= ticks; i++) {
    const t = t0 + (i / ticks) * span;
    const label = new Date(t * 1000).toTimeString().slice(0, 5);
    const tx = x(t);
    ctx.textAlign = i === 0 ? 'left' : (i === ticks ? 'right' : 'center');
    ctx.fillText(label, Math.min(Math.max(tx, 2), W - 2), H - 6);
  }
  ctx.textAlign = 'left';

  // ── 悬停十字线 + 数值气泡 ──
  if (hover) {
    const hx = x(hover.ts);
    const hy = y(hover.price);

    ctx.save();
    ctx.setLineDash([3, 3]);
    ctx.strokeStyle = 'rgba(255,255,255,0.28)';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(hx + 0.5, padT);
    ctx.lineTo(hx + 0.5, H - padB);
    ctx.stroke();
    ctx.restore();

    ctx.beginPath();
    ctx.arc(hx, hy, 4.5, 0, Math.PI * 2);
    ctx.fillStyle = 'rgba(10,10,11,0.9)';
    ctx.fill();
    ctx.beginPath();
    ctx.arc(hx, hy, 3, 0, Math.PI * 2);
    ctx.fillStyle = '#f6d9a6';
    ctx.fill();

    const tLabel = new Date(hover.ts * 1000).toTimeString().slice(0, 8);
    const pLabel = hover.price.toFixed(2);
    ctx.font = '11px "SF Mono", ui-monospace, monospace';
    const w1 = ctx.measureText(tLabel).width;
    const w2 = ctx.measureText(pLabel).width;
    const boxW = Math.max(w1, w2 + 30) + 18;
    const boxH = 40;
    let bx = hx + 12;
    if (bx + boxW > W - 2) bx = hx - 12 - boxW;
    let by = hy - boxH - 8;
    if (by < 2) by = hy + 10;

    ctx.fillStyle = 'rgba(20,19,18,0.94)';
    ctx.strokeStyle = 'rgba(255,255,255,0.14)';
    ctx.lineWidth = 1;
    const r = 8;
    ctx.beginPath();
    ctx.roundRect(bx, by, boxW, boxH, r);
    ctx.fill();
    ctx.stroke();

    ctx.fillStyle = 'rgba(255,255,255,0.45)';
    ctx.fillText(tLabel, bx + 9, by + 15);
    ctx.fillStyle = '#f6e6c8';
    ctx.font = '12px "SF Mono", ui-monospace, monospace';
    ctx.fillText(pLabel, bx + 9, by + 31);
    const priceW = ctx.measureText(pLabel).width;
    ctx.fillStyle = 'rgba(255,255,255,0.32)';
    ctx.font = '9.5px -apple-system, sans-serif';
    ctx.fillText('元/克', bx + 9 + priceW + 4, by + 31);
  }
}

let rafId = null;
const scheduleRepaint = () => {
  if (rafId) return;
  rafId = requestAnimationFrame(() => { rafId = null; paint(); });
};
new ResizeObserver(scheduleRepaint).observe(canvas);

// ── 悬停取样 ────────────────────────────────────────────

function pointerToPoint(clientX) {
  if (!geom || !chartPts.length) return null;
  const rect = canvas.getBoundingClientRect();
  const px = clientX - rect.left;
  if (px < geom.padL - 4 || px > geom.W - geom.padR + 4) return null;
  const ratio = (px - geom.padL) / Math.max(1, geom.W - geom.padL - geom.padR);
  const ts = geom.t0 + ratio * geom.span;

  // 采样点按时间有序，二分找最近
  let lo = 0, hi = chartPts.length - 1;
  while (hi - lo > 1) {
    const mid = (lo + hi) >> 1;
    if (chartPts[mid].ts < ts) lo = mid; else hi = mid;
  }
  const a = chartPts[lo], b = chartPts[hi];
  return Math.abs(a.ts - ts) <= Math.abs(b.ts - ts) ? a : b;
}

canvas.addEventListener('pointermove', (e) => {
  const p = pointerToPoint(e.clientX);
  if (!p) {
    if (hover) { hover = null; scheduleRepaint(); }
    return;
  }
  if (hover && hover.ts === p.ts) return;   // 同一采样点不重复重绘
  hover = { ts: p.ts, price: p.cny_gram };
  scheduleRepaint();
});

canvas.addEventListener('pointerleave', () => {
  if (!hover) return;
  hover = null;
  scheduleRepaint();
});

// ── 设置 ────────────────────────────────────────────────

async function saveConfig(patch) {
  try {
    await fetch('/api/config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    });
  } catch { /* 下一轮轮询会显示服务端状态 */ }
}

const numberField = (input, key, min, max) => {
  input.addEventListener('change', () => {
    let v = parseFloat(input.value);
    if (!Number.isFinite(v)) return;
    v = Math.min(max, Math.max(min, v));
    input.value = v;
    saveConfig({ [key]: v });
  });
};

numberField(ui.threshold, 'threshold_abs', 0.5, 100);
numberField(ui.window, 'window_seconds', 60, 86400);
numberField(ui.cooldown, 'cooldown_seconds', 30, 7200);

ui.sound.addEventListener('change', () => saveConfig({ sound: ui.sound.checked }));
ui.notify.addEventListener('change', () => saveConfig({ notify: ui.notify.checked }));

ui.testBtn.addEventListener('click', async () => {
  if ('Notification' in window && Notification.permission === 'default') {
    try { await Notification.requestPermission(); } catch { /* 忽略 */ }
  }
  try {
    const res = await fetch('/api/test-alert', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ direction: 'up' }),
    });
    const data = await res.json();
    if (data.alert) {
      seenAlerts.add(data.alert.ts);
      showOverlay(data.alert);
    }
  } catch { /* 静默 */ }
});

poll();