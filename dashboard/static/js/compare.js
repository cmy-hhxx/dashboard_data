/* 版本对比: one fixed question set before / after a release, shown as three columns — the
   before and after sample details (prefix "b" / "a") and the GPT answer (prefix "g").
   The left pane picks the question; the right pane mounts the shared sample-detail factory
   twice and the plain GPT answer once. An `online` sample has no same-question twin, so it
   is shown alone in the same page.

   Route: ?view=compare&product=…&round=<roundId>&pair=<口径① trace>[&online=<slug>]
   Sample entries in the A/B panel land here; every other sample entry stays on 具体数据. */
import { $, $$, esc, fmt, getJSON, hideTip, segmented, REDUCED, SEV, sevColor, uiScale } from "./core.js";
import { md } from "./render.js";
import { createSampleDetail, detailPaneHTML, flash, humanReadPillHTML, copyText } from "./sample_detail.js";
import { mountAB } from "./abtest.js";
import { mountABCellTrend } from "./sample_drawer.js";

const PAGE = 50;
const AB_CACHE = new Map();
const AB_STATES = new Map();
const SAMPLE_VIEW_RESET = {
  detail: null, ed: null, em: null, ep: null, edp: null, p: null, q: null, w: null, split: null,
  model: null, scene: null, sub: null, stage: null, mech: null, case: null, trace: null,
};

const C = {
  root: null, ctx: null, product: null, round: null, pairs: [], list: [], page: 1, query: "",
  pairId: null, gen: "", skelKey: "", listKey: "", sidesKey: "", token: 0, details: [], detailsBySide: new Map(),
  listOff: false, syncScroll: false, verifyOnly: false, diffFilter: "", turnFilter: "", sides: {},
};

/* ---------------------------------------------------------------- pure helpers (tested) */
export function parseCompareURL(search) {
  const q = new URLSearchParams(search || "");
  const clean = (value) => (value == null || value === "" ? null : value);
  return { round: clean(q.get("round")), pair: clean(q.get("pair")) };
}

export function resolveCompareFace(search, { hasAB = true, isStandalone = false } = {}) {
  if (isStandalone || !hasAB) return "detail";
  const q = new URLSearchParams(search || "");
  if (q.get("face") === "detail" || q.get("pair")) return "detail";
  if (q.get("round") || q.get("face") === "ab") return "ab";
  return "timeline";
}

export function pickRound(rounds, id) {
  const list = Array.isArray(rounds) ? rounds : [];
  if (!list.length) return null;
  if (id != null) {
    const hit = list.find((round) => String(round.id) === String(id));
    if (hit) return hit;
  }
  return list[list.length - 1];
}

/* Latest prediction accuracy for one model. The compare page only reads the same optional
   prediction feed as 预测体系; when it is absent the row still exists and reads —. */
export function predictionRate(productData, model) {
  const rows = Array.isArray(productData?.prediction?.accuracy) ? productData.prediction.accuracy : [];
  let latest = null;
  rows.forEach((row) => {
    if (model && row.model && String(row.model) !== String(model)) return;
    const total = Number(row.total) || 0;
    const rate = total > 0 ? (100 * (Number(row.correct) || 0)) / total : Number(row.accuracy) * 100;
    if (!Number.isFinite(rate)) return;
    const at = Date.parse(row.at || "") || 0;
    if (!latest || at >= latest.at) latest = { at, rate };
  });
  return latest ? latest.rate : null;
}

const roundName = (round, i = 0) => round?.label || round?.title || round?.version || `第 ${i + 1} 期`;
const roundDate = (round) => String(round?.released_at || round?.release_label || "").slice(0, 10);

export const DEFAULT_EVAL_TYPES = [
  { key: "rsi", label: "RSI迭代评测" },
  { key: "internal_eval", label: "训练中评测" },
];
const EVAL_TYPE_LABEL = { rsi: "RSI迭代评测", internal_eval: "训练中评测" };

export function roundEvalType(round) {
  const raw = String(round?.eval_type || "rsi").trim().toLowerCase();
  return raw || "rsi";
}

export function evalTypeLabel(key, evalTypes = null) {
  const norm = String(key || "rsi").trim().toLowerCase() || "rsi";
  if (EVAL_TYPE_LABEL[norm]) return EVAL_TYPE_LABEL[norm];
  if (Array.isArray(evalTypes)) {
    const hit = evalTypes.find((t) => String(t?.key || "").toLowerCase() === norm);
    if (hit?.label) return String(hit.label);
  }
  return norm;
}

/* Group rounds into ordered tracks: RSI always on top, internal_eval right below, and any future
   eval_type appended automatically without frontend changes. */
export function groupRoundsByTrack(rounds, evalTypes = null) {
  const list = Array.isArray(rounds) ? rounds : [];
  const order = [];
  const labelMap = new Map();
  const register = (key, label) => {
    const k = String(key || "").trim().toLowerCase();
    if (!k) return;
    if (!order.includes(k)) order.push(k);
    if (label && !labelMap.has(k)) labelMap.set(k, String(label));
  };
  DEFAULT_EVAL_TYPES.forEach((t) => register(t.key, t.label));
  if (Array.isArray(evalTypes)) {
    evalTypes.forEach((t) => register(t?.key, t?.label));
  }
  list.forEach((r) => register(roundEvalType(r), evalTypeLabel(roundEvalType(r), evalTypes)));
  return order.map((key) => ({
    key,
    label: labelMap.get(key) || evalTypeLabel(key, evalTypes),
    rounds: list.filter((r) => roundEvalType(r) === key),
  }));
}

export function splitRoundTitle(raw) {
  const text = String(raw || "").trim();
  const match = text.match(/^(.+?)\s*[（(]([^）)]+)[）)]\s*$/);
  if (!match) return { title: text, note: "" };
  return { title: match[1].trim(), note: match[2].trim() };
}

/* ---------------------------------------------------------------- testset timeline */
const HOUR = 3600000;
const DAY = 86400000;
const TIMELINE_WINDOW = 6;
const TIMELINE_CARD_W = 216;
const TIMELINE_CARD_GUTTER = 24;
const monthStart = (ms) => {
  const d = new Date(ms);
  return Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), 1);
};
const nextMonth = (ms) => {
  const d = new Date(ms);
  return Date.UTC(d.getUTCFullYear(), d.getUTCMonth() + 1, 1);
};
const roundAxisTime = (round, precise = false) => {
  if (precise) {
    for (const raw of [round?.created_at, round?.generated_at]) {
      const s = String(raw || "").trim();
      if (s && /[T\s]\d{2}:\d{2}/.test(s)) {
        const ms = Date.parse(s);
        if (Number.isFinite(ms)) return { ms, hasClock: true };
      }
    }
  }
  const ms = Date.parse(roundDate(round));
  return Number.isFinite(ms) ? { ms, hasClock: false } : { ms: null, hasClock: false };
};

/* The first screen is a crisp horizontal release timeline per track.
   Low-frequency RSI releases sit on a monthly calendar ruler; high-frequency training evals
   automatically adapt to hourly (same-day) or daily ticks and paginate in 6-node windows so
   same-day runs never get shoved onto fake future dates. */
export function timelineModel(rounds, width = 1200, fallbackRounds = [], { adaptive = false } = {}) {
  const list = (Array.isArray(rounds) ? rounds : []).map((round, order) => {
    const t = roundAxisTime(round, adaptive);
    return { round, order, time: t.ms, hasClock: t.hasClock };
  });
  const refDated = (Array.isArray(fallbackRounds) ? fallbackRounds : [])
    .map((round) => Date.parse(roundDate(round)))
    .filter((ms) => Number.isFinite(ms))
    .sort((a, b) => a - b);
  if (!list.length && !refDated.length) return { nodes: [], months: [] };
  const dated = list.filter((item) => item.time != null).sort((a, b) => a.time - b.time);
  const anchor = dated.length
    ? dated[dated.length - 1].time
    : (refDated.length ? refDated[refDated.length - 1] : Date.now());
  list.forEach((item) => { if (item.time == null) item.time = anchor; });
  const ordered = list.slice().sort((a, b) => a.time - b.time || a.order - b.order);
  const min = ordered.length ? ordered[0].time : (refDated[0] ?? (anchor - 45 * DAY));
  const max = ordered.length ? ordered[ordered.length - 1].time : (refDated[refDated.length - 1] ?? anchor);
  const span = max - min;
  const hasClock = ordered.some((item) => item.hasClock);

  let scale = "month";
  if (adaptive && ordered.length >= 1) {
    if (ordered.length >= 2 && hasClock && span <= 36 * HOUR) scale = "hour";
    else if (span <= 21 * DAY) scale = "day";
  }

  let start;
  let end;
  if (scale === "hour") {
    const pad = Math.max(2 * HOUR, span * 0.16);
    start = Math.floor((min - pad) / HOUR) * HOUR;
    end = Math.ceil((max + pad) / HOUR) * HOUR;
  } else if (scale === "day") {
    const pad = span > 0 ? Math.max(12 * HOUR, span * 0.14) : 2 * DAY;
    const d0 = new Date(min - pad);
    const d1 = new Date(max + pad);
    start = Date.UTC(d0.getUTCFullYear(), d0.getUTCMonth(), d0.getUTCDate());
    end = Date.UTC(d1.getUTCFullYear(), d1.getUTCMonth(), d1.getUTCDate() + 1);
  } else {
    const pad = span > 0 ? Math.max(20 * DAY, span * 0.12) : 78 * DAY;
    start = monthStart(min - pad);
    end = nextMonth(monthStart(max + pad));
  }

  const total = Math.max(1, end - start);
  const s = uiScale();
  const cardW = TIMELINE_CARD_W * s;
  const cardGap = TIMELINE_CARD_GUTTER * s;
  const rulerInset = Math.max(48 * s, Math.min(84 * s, width * 0.055));
  const usable = Math.max(1, width - rulerInset * 2);
  const at = (ms) => ((rulerInset + ((ms - start) / total) * usable) / width) * 100;
  const nodes = ordered.map((item, i) => ({
    round: item.round, time: item.time,
    side: i % 2 ? "down" : "up", x: at(item.time),
  }));
  // Keep every fixed-width card inside the plot edge and separated by >=gutter on its side.
  const nodeInset = Math.min(Math.max(rulerInset, cardW / 2 + 12 * s), width * 0.16);
  const lo = (nodeInset / width) * 100;
  const hi = 100 - lo;
  const gap = ((cardW + cardGap) / width) * 100;
  const spread = (side) => {
    const items = nodes.filter((node) => node.side === side).sort((a, b) => a.x - b.x);
    if (!items.length) return;
    if (items.length === 1) {
      items[0].x = Math.max(lo, Math.min(hi, items[0].x));
      return;
    }
    const room = (items.length - 1) * gap <= hi - lo + 1e-9;
    if (room) {
      let prev = -Infinity;
      items.forEach((item) => { item.x = Math.max(item.x, lo, prev + gap); prev = item.x; });
      const over = items[items.length - 1].x - hi;
      if (over > 0) {
        items.forEach((item) => { item.x -= over; });
        prev = -Infinity;
        items.forEach((item) => { item.x = Math.max(item.x, lo, prev + gap); prev = item.x; });
      }
    }
    // Too many rounds for the width: even spacing still reads, an overlap does not.
    if (!room || items[items.length - 1].x > hi + 1e-9) {
      const step = (hi - lo) / (items.length - 1);
      items.forEach((item, i) => { item.x = lo + step * i; });
    }
  };
  spread("up");
  spread("down");

  const months = [];
  if (scale === "hour") {
    const hours = Math.max(1, Math.round((end - start) / HOUR));
    const maxTicks = Math.max(4, Math.floor(usable / (118 * s)));
    const stepH = [1, 2, 3, 4, 6, 8, 12].find((st) => Math.ceil(hours / st) <= maxTicks) || 12;
    let prevDay = "";
    for (let cursor = start; cursor <= end; cursor += stepH * HOUR) {
      const d = new Date(cursor);
      const dayKey = `${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
      const hm = `${String(d.getHours()).padStart(2, "0")}:00`;
      const lbl = !prevDay || dayKey !== prevDay ? `${dayKey} ${hm}` : hm;
      prevDay = dayKey;
      months.push({ x: at(cursor), year: d.getFullYear(), month: d.getMonth() + 1, label: lbl });
    }
  } else if (scale === "day") {
    const days = Math.max(1, Math.round((end - start) / DAY));
    const maxTicks = Math.max(4, Math.floor(usable / (108 * s)));
    const stepD = [1, 2, 3, 4, 5, 7].find((st) => Math.ceil(days / st) <= maxTicks) || 7;
    for (let cursor = start; cursor <= end; cursor += stepD * DAY) {
      const d = new Date(cursor);
      const lbl = `${String(d.getUTCMonth() + 1).padStart(2, "0")}-${String(d.getUTCDate()).padStart(2, "0")}`;
      months.push({ x: at(cursor), year: d.getUTCFullYear(), month: d.getUTCMonth() + 1, label: lbl });
    }
  } else {
    for (let cursor = start; cursor < end; cursor = nextMonth(cursor)) {
      const d = new Date(cursor);
      months.push({ x: at(cursor), year: d.getUTCFullYear(), month: d.getUTCMonth() + 1, label: null });
    }
    const every = Math.max(1, Math.ceil(months.length / Math.max(4, Math.floor(usable / (112 * s)))));
    months.forEach((month, i) => {
      const first = i === 0;
      const yearStart = !first && month.year !== months[i - 1].year;
      if (first || yearStart) month.label = `${month.year}.${String(month.month).padStart(2, "0")}`;
      else if (i % every === 0) month.label = `${month.month}月`;
    });
  }
  return { nodes, months, scale };
}

export function sliceTimelineWindow(rounds, { offset = null, page = null, windowSize = TIMELINE_WINDOW, adaptive = false } = {}) {
  const ordered = (Array.isArray(rounds) ? rounds : [])
    .map((round, order) => ({ round, order, ms: roundAxisTime(round, adaptive).ms ?? 0 }))
    .sort((a, b) => a.ms - b.ms || a.order - b.order)
    .map((x) => x.round);
  const total = ordered.length;
  const size = Math.max(1, Math.min(total || 1, Number(windowSize) || TIMELINE_WINDOW));
  const maxStart = Math.max(0, total - size);
  const totalPages = Math.max(1, Math.ceil(total / size));
  let start;
  if (offset != null && Number.isFinite(Number(offset))) {
    start = Math.max(0, Math.min(maxStart, Math.round(Number(offset))));
  } else if (page != null && Number.isFinite(Number(page))) {
    const curPage = Math.max(1, Math.min(totalPages, Math.round(Number(page))));
    start = Math.min(maxStart, (curPage - 1) * size);
  } else {
    start = maxStart;
  }
  const items = ordered.slice(start, start + size);
  const curPage = total ? Math.min(totalPages, Math.floor(start / size) + 1) : 1;
  return {
    ordered,
    items,
    start,
    end: start + items.length,
    maxStart,
    windowSize: size,
    page: curPage,
    totalPages,
    total,
    rangeStart: total ? start + 1 : 0,
    rangeEnd: start + items.length,
    isLatestWindow: start + items.length >= total,
  };
}

function roundDeltaSummary(round) {
  const b = round?.sides?.before;
  const a = round?.sides?.after;
  const bHits = b && b.hits != null ? Number(b.hits) : null;
  const aHits = a && a.hits != null ? Number(a.hits) : null;
  if (bHits != null && aHits != null) {
    const delta = aHits - bHits;
    const pctNum = bHits > 0 ? (100 * Math.abs(delta)) / bHits : null;
    const sign = delta > 0 ? "+" : delta < 0 ? "−" : "";
    const pctText = pctNum == null
      ? (delta === 0 ? "0%" : `${sign}${fmt(Math.abs(delta))}`)
      : `${sign}${pctNum >= 100 ? fmt(pctNum, 0) : fmt(pctNum, 1)}%`;
    const tone = delta < 0 ? "is-better" : delta > 0 ? "is-worse" : "is-flat";
    return { ready: true, bHits, aHits, delta, pctText, tone };
  }
  if (bHits != null) {
    const traces = Number(b?.traces) || 0;
    const probTraces = b?.problem_traces != null ? Number(b.problem_traces) : null;
    if (traces > 0 && probTraces != null) {
      const passRate = Math.max(0, Math.min(100, ((traces - probTraces) / traces) * 100));
      return {
        ready: false,
        single: true,
        bHits,
        aHits: null,
        delta: null,
        pctPrefix: "通过率",
        pctText: `${fmt(passRate, 1)}%`,
        ariaText: `通过率 ${fmt(passRate, 1)}%`,
        subText: `${fmt(bHits)} 问题`,
        tone: "is-flat",
      };
    }
    return { ready: false, single: true, bHits, aHits: null, delta: null, pctPrefix: "", pctText: `${fmt(bHits)} 问题`, ariaText: `${fmt(bHits)} 问题`, subText: "", tone: "is-flat" };
  }
  return null;
}

function timelineModelTag(round) {
  const models = new Set((Array.isArray(round?.models) ? round.models : []).map((m) => String(m || "").toLowerCase()));
  const fast = models.has("fast");
  const expert = models.has("expert");
  if (fast && expert) return "fast+expert";
  if (expert) return "expert";
  if (fast) return "fast";
  return (Array.isArray(round?.models) ? round.models : []).filter(Boolean).join("+");
}

function timelineCardBodyHTML(round, i = 0, { preciseTime = false } = {}) {
  const name = roundName(round, i);
  const { title, note } = splitRoundTitle(name);
  const date = preciseTime ? (roundShortTime(round) || roundDate(round)) : roundDate(round);
  const tag = timelineModelTag(round);
  const inProgress = Boolean(round?.in_progress);
  const qText = roundProgressText(round);
  const qCount = Number(round?.common?.total) || (Array.isArray(round?.pairs) ? round.pairs.length : 0) || Number(round?.targets) || 0;
  const stat = roundDeltaSummary(round);
  const metricHTML = stat
    ? (stat.ready
      ? `<span class="compare-tl-metric">
          <b class="compare-tl-pct num ${stat.tone}">${esc(stat.pctText)}</b>
          <span class="compare-tl-io num">${fmt(stat.bHits)} → ${fmt(stat.aHits)}</span>
        </span>`
      : `<span class="compare-tl-metric">
          <b class="compare-tl-pct num">${stat.pctPrefix ? `<small class="compare-tl-pct-k">${esc(stat.pctPrefix)}</small> ` : ""}${esc(stat.pctText)}</b>
          ${stat.subText ? `<span class="compare-tl-io num">${esc(stat.subText)}</span>` : ""}
        </span>`)
    : "";
  const footHTML = (date || qText || qCount)
    ? `<span class="compare-tl-foot num">${date ? `<span class="compare-tl-date">${esc(date)}</span>` : ""}${qText ? `<span class="compare-tl-qcount">${esc(qText)}</span>` : (qCount ? `<span class="compare-tl-qcount">${fmt(qCount)} 题</span>` : "")}</span>`
    : "";
  const badges = `${inProgress ? `<span class="compare-tl-status">评测中</span>` : ""}${tag ? `<span class="compare-tl-model">${esc(tag)}</span>` : ""}`;
  return {
    name,
    tag,
    inProgress,
    stat,
    date,
    qText,
    qCount,
    bodyHTML: `<span class="compare-tl-body">
      <span class="compare-tl-top">
        <span class="compare-tl-name">${esc(title)}</span>
        ${badges ? `<span class="compare-tl-badges">${badges}</span>` : ""}
      </span>
      ${note ? `<span class="compare-tl-note">${esc(note)}</span>` : ""}
      ${metricHTML}
      ${footHTML}
    </span>`,
  };
}

export function timelinePlotHTML(model, emptyLabel = "", { preciseTime = false, isLatestWindow = true, highlightId = "" } = {}) {
  const ticks = model.months.map((month, i) => `<span class="compare-tl-tick" style="--x:${month.x.toFixed(3)}%;--i:${i}" aria-hidden="true"><i></i><b${month.label ? "" : " hidden"}>${esc(month.label || "")}</b></span>`).join("");
  if (!model.nodes.length) {
    return `<span class="compare-tl-axis" aria-hidden="true"></span>
      <div class="compare-tl-ruler" aria-hidden="true">${ticks}</div>
      <div class="compare-tl-empty-badge">${esc(emptyLabel || "暂无轮次")}</div>`;
  }
  const lastIdx = model.nodes.length - 1;
  const nodes = model.nodes.map((node, i) => {
    const round = node.round;
    const card = timelineCardBodyHTML(round, i, { preciseTime });
    const isLatest = isLatestWindow && i === lastIdx;
    const isFocused = highlightId && String(round.id) === String(highlightId);
    const tipBase = round?.title && round.title !== card.name ? round.title : card.name;
    const tip = `${tipBase}${card.tag ? ` · ${card.tag}` : ""}${card.inProgress ? " · 评测中" : ""}`;
    const aria = [card.name, card.tag, card.inProgress ? "评测中" : "", card.stat?.ready ? `${card.stat.pctText}（${fmt(card.stat.bHits)} → ${fmt(card.stat.aHits)}）` : (card.stat?.ariaText || card.stat?.pctText || ""), card.date, card.qText || (card.qCount ? `${fmt(card.qCount)} 题` : "")].filter(Boolean).join("，");
    return `<button type="button" class="compare-tl-node${isLatest ? " is-latest" : ""}${card.inProgress ? " is-running" : ""}${isFocused ? " is-focused" : ""}" data-round="${esc(round.id)}" data-side="${node.side}" style="--x:${node.x.toFixed(3)}%;--i:${i};--dir:${node.side === "up" ? -1 : 1}" title="${esc(tip)}" aria-label="${esc(aria)}">
      ${card.bodyHTML}
      <span class="compare-tl-stem" aria-hidden="true"></span>
      <span class="compare-tl-dot" aria-hidden="true"></span>
    </button>`;
  }).join("");
  const guide = model.nodes.length === 1
    ? `<span class="compare-tl-guide" style="--x:${model.nodes[0].x.toFixed(3)}%" aria-hidden="true"></span>`
    : "";
  const spanBar = model.nodes.length >= 2
    ? (() => {
        const xs = model.nodes.map((n) => n.x);
        const x0 = Math.min(...xs);
        const x1 = Math.max(...xs);
        return `<span class="compare-tl-span" style="--x0:${x0.toFixed(3)}%;--x1:${x1.toFixed(3)}%" aria-hidden="true"></span>`;
      })()
    : "";
  return `<span class="compare-tl-axis" aria-hidden="true"></span>${spanBar}${guide}
    <div class="compare-tl-ruler" aria-hidden="true">${ticks}</div>
    <div class="compare-tl-nodes">${nodes}</div>`;
}

/* Resizing only moves the existing nodes: rebuilding them would replay the entrance. */
function positionTimeline(root, model) {
  const plot = $(".compare-tl-plot", root);
  if (!plot) return;
  $$(".compare-tl-node", plot).forEach((el, i) => {
    if (model.nodes[i]) el.style.setProperty("--x", `${model.nodes[i].x.toFixed(3)}%`);
  });
  const guide = $(".compare-tl-guide", plot);
  if (guide && model.nodes.length === 1) guide.style.setProperty("--x", `${model.nodes[0].x.toFixed(3)}%`);
  const spanBar = $(".compare-tl-span", plot);
  if (spanBar && model.nodes.length >= 2) {
    const xs = model.nodes.map((n) => n.x);
    spanBar.style.setProperty("--x0", `${Math.min(...xs).toFixed(3)}%`);
    spanBar.style.setProperty("--x1", `${Math.max(...xs).toFixed(3)}%`);
  }
  const ruler = $(".compare-tl-ruler", plot);
  const existingTicks = $$(".compare-tl-tick", plot);
  if (ruler && existingTicks.length !== model.months.length) {
    ruler.innerHTML = model.months.map((month, i) => `<span class="compare-tl-tick" style="--x:${month.x.toFixed(3)}%;--i:${i}" aria-hidden="true"><i></i><b${month.label ? "" : " hidden"}>${esc(month.label || "")}</b></span>`).join("");
  } else {
    existingTicks.forEach((el, i) => {
      const month = model.months[i];
      const label = el.lastElementChild;
      if (!month || !label) return;
      el.style.setProperty("--x", `${month.x.toFixed(3)}%`);
      label.textContent = month.label || "";
      label.hidden = !month.label;
    });
  }
}

let pickerRO = null;
function stopPickerObserver() {
  if (pickerRO) { pickerRO.disconnect(); pickerRO = null; }
}

const PICKER_STATE = new Map();

function pickerStateFor(key) {
  if (!PICKER_STATE.has(key)) {
    PICKER_STATE.set(key, {
      q: "",
      status: "__all__",
      model: "__all__",
      zoom: "local",
      windowSize: TIMELINE_WINDOW,
      offset: null,
      highlightId: "",
    });
  }
  return PICKER_STATE.get(key);
}

export function roundShortTime(round) {
  for (const raw of [round?.created_at, round?.generated_at]) {
    const s = String(raw || "").trim();
    if (!s) continue;
    if (/[T\s]\d{2}:\d{2}/.test(s)) {
      const d = new Date(s);
      if (!Number.isNaN(d.getTime())) {
        const mm = String(d.getMonth() + 1).padStart(2, "0");
        const dd = String(d.getDate()).padStart(2, "0");
        const hh = String(d.getHours()).padStart(2, "0");
        const mi = String(d.getMinutes()).padStart(2, "0");
        return `${mm}-${dd} ${hh}:${mi}`;
      }
    }
  }
  return roundDate(round);
}

export function roundCandidateSummary(round) {
  let labels = [];
  if (Array.isArray(round?.eval_candidates) && round.eval_candidates.length) {
    labels = round.eval_candidates.map((c) => String(c?.label || c?.description || c?.key || "").trim()).filter(Boolean);
  } else if (Array.isArray(round?.candidates) && round.candidates.length) {
    labels = round.candidates
      .filter((c) => c && c.source_mode !== "answer_only")
      .map((c) => String(c.description || c.label || c.key || "").trim())
      .filter(Boolean);
  } else {
    labels = [round?.before_label, round?.after_label].map((x) => String(x || "").trim()).filter(Boolean);
  }
  if (!labels.length) return "";
  if (labels.length === 1) return labels[0];
  if (labels.length === 2) return `${labels[0]} vs ${labels[1]}`;
  return `${labels[0]} / ${labels[1]} +${labels.length - 2}`;
}

function roundProgressText(round) {
  const evalCnt = Number(round?.common?.total)
    || Number(round?.sides?.before?.traces)
    || (Array.isArray(round?.pairs) ? round.pairs.length : 0);
  const targetCnt = Number(round?.targets) || Number(round?.fixed?.total) || evalCnt;
  if (round?.in_progress && targetCnt > 0 && evalCnt < targetCnt) {
    return `${fmt(evalCnt)}/${fmt(targetCnt)} 题`;
  }
  const count = evalCnt || targetCnt;
  return count ? `${fmt(count)} 题` : "";
}

export function filterTimelineRounds(rounds, { q = "", status = "__all__", model = "__all__" } = {}) {
  const needle = String(q || "").trim().toLowerCase();
  return (Array.isArray(rounds) ? rounds : []).filter((round) => {
    if (status === "running" && !round?.in_progress) return false;
    if (status === "done" && round?.in_progress) return false;
    if (model && model !== "__all__") {
      const tag = timelineModelTag(round).toLowerCase();
      const models = (Array.isArray(round?.models) ? round.models : []).map((m) => String(m || "").toLowerCase());
      if (tag !== model.toLowerCase() && !models.includes(model.toLowerCase())) return false;
    }
    if (needle) {
      const hay = [
        round?.id,
        round?.label,
        round?.title,
        round?.version,
        roundDate(round),
        roundCandidateSummary(round),
        timelineModelTag(round),
      ].filter(Boolean).join(" ").toLowerCase();
      if (!hay.includes(needle)) return false;
    }
    return true;
  });
}

function roundOverviewScore(round) {
  const stat = roundDeltaSummary(round);
  if (!stat) return { score: 0.48, tone: "is-flat", shortStat: "" };
  if (stat.ready && stat.bHits > 0) {
    const pctDelta = ((stat.aHits - stat.bHits) / stat.bHits) * 100;
    const score = Math.max(0.12, Math.min(0.88, 0.5 - pctDelta / 90));
    return { score, tone: stat.tone, shortStat: stat.pctText };
  }
  const b = round?.sides?.before;
  const traces = Number(b?.traces) || 0;
  const probTraces = b?.problem_traces != null ? Number(b.problem_traces) : null;
  if (traces > 0 && probTraces != null) {
    const passRatio = Math.max(0, Math.min(1, (traces - probTraces) / traces));
    return { score: 0.1 + passRatio * 0.8, tone: passRatio >= 0.5 ? "is-better" : "is-flat", shortStat: `${fmt(passRatio * 100, 0)}%` };
  }
  return { score: 0.45, tone: stat.tone || "is-flat", shortStat: stat.pctText || "" };
}

/* Panoramic overview model: maps EVERY round in the track onto one full-range trend timeline
   without card collisions, keeping exact chronological placement & adaptive ruler ticks. */
export function timelineOverviewModel(rounds, width = 1200, fallbackRounds = [], { adaptive = false } = {}) {
  const base = timelineModel(rounds, width, fallbackRounds, { adaptive });
  if (!base.nodes.length) return { nodes: [], months: base.months, scale: base.scale || "month" };
  const ordered = (Array.isArray(rounds) ? rounds : [])
    .map((round, order) => ({ round, order, ms: roundAxisTime(round, adaptive).ms ?? 0 }))
    .sort((a, b) => a.ms - b.ms || a.order - b.order);
  const n = ordered.length;
  const minT = ordered[0].ms;
  const maxT = ordered[n - 1].ms;
  const span = maxT - minT;
  const lo = 6;
  const hi = 94;
  const pts = ordered.map((item, i) => {
    const rawX = span > 0 ? lo + ((item.ms - minT) / span) * (hi - lo) : (n === 1 ? 50 : lo + (i / (n - 1)) * (hi - lo));
    const { score, tone, shortStat } = roundOverviewScore(item.round);
    const y = 62 - score * 40; // 22% (high) .. 62% (low), safely above 76% axis
    return {
      round: item.round,
      index: i,
      time: item.ms,
      x: rawX,
      y,
      tone,
      shortStat,
    };
  });
  // Separate tied/near-identical timestamps gently so every dot remains individually clickable.
  const minSep = Math.min(2.4, (hi - lo) / Math.max(1, n - 1));
  if (n >= 2) {
    let prev = -Infinity;
    pts.forEach((p) => { p.x = Math.max(lo, p.x, prev + minSep); prev = p.x; });
    const over = pts[n - 1].x - hi;
    if (over > 0) {
      pts.forEach((p) => { p.x -= over; });
      prev = -Infinity;
      pts.forEach((p) => { p.x = Math.max(lo, p.x, prev + minSep); prev = p.x; });
    }
    if (pts[n - 1].x > hi + 0.01) {
      const step = (hi - lo) / (n - 1);
      pts.forEach((p, i) => { p.x = lo + step * i; });
    }
  }
  return { nodes: pts, months: base.months, scale: base.scale || "month" };
}

export function timelineOverviewHTML(model, emptyLabel = "", { preciseTime = false } = {}) {
  const ticks = model.months.map((month, i) => `<span class="compare-tl-tick" style="--x:${month.x.toFixed(3)}%;--i:${i}" aria-hidden="true"><i></i><b${month.label ? "" : " hidden"}>${esc(month.label || "")}</b></span>`).join("");
  if (!model.nodes.length) {
    return `<span class="compare-tl-axis" aria-hidden="true"></span>
      <div class="compare-tl-ruler" aria-hidden="true">${ticks}</div>
      <div class="compare-tl-empty-badge">${esc(emptyLabel || "暂无轮次")}</div>`;
  }
  const n = model.nodes.length;
  const x0 = model.nodes[0].x;
  const x1 = model.nodes[n - 1].x;
  const axisY = 76; // matches CSS --axis: 76% in .is-overview
  const svgW = 1000;
  const svgH = 220;
  const sx = (p) => (p.x / 100) * svgW;
  const sy = (p) => (p.y / 100) * svgH;
  const ay = (axisY / 100) * svgH;
  const polyPts = model.nodes.map((p) => `${sx(p).toFixed(1)},${sy(p).toFixed(1)}`).join(" ");
  const areaPath = n >= 2
    ? `M${sx(model.nodes[0]).toFixed(1)},${ay.toFixed(1)} ${model.nodes.map((p) => `L${sx(p).toFixed(1)},${sy(p).toFixed(1)}`).join(" ")} L${sx(model.nodes[n - 1]).toFixed(1)},${ay.toFixed(1)} Z`
    : "";
  const stems = model.nodes.map((p, i) => `<line class="compare-tl-ov-stem${p.round?.in_progress ? " is-run" : ""}" style="--i:${i}" x1="${sx(p).toFixed(1)}" x2="${sx(p).toFixed(1)}" y1="${sy(p).toFixed(1)}" y2="${ay.toFixed(1)}"/>`).join("");

  // Pick up to 4 well-spaced anchor labels (first, latest, plus standout interior nodes)
  const labeled = new Set();
  const labelXs = [];
  const tryLabel = (idx) => {
    const p = model.nodes[idx];
    if (!p || labeled.has(idx)) return;
    if (labelXs.some((lx) => Math.abs(lx - p.x) < 15)) return;
    labeled.add(idx);
    labelXs.push(p.x);
  };
  tryLabel(n - 1);
  tryLabel(0);
  // Best & running interior highlights
  let bestIdx = -1;
  let bestY = Infinity;
  model.nodes.forEach((p, i) => {
    if (p.y < bestY) { bestY = p.y; bestIdx = i; }
  });
  if (bestIdx >= 0) tryLabel(bestIdx);
  for (let i = n - 2; i >= 1 && labeled.size < 4; i -= 1) {
    if (model.nodes[i].round?.in_progress) tryLabel(i);
  }
  for (let i = Math.floor(n / 2); i < n - 1 && labeled.size < 4; i += 1) tryLabel(i);

  const dots = model.nodes.map((p, i) => {
    const r = p.round;
    const isLatest = i === n - 1;
    const isRun = Boolean(r?.in_progress);
    const { title } = splitRoundTitle(roundName(r, i));
    const shortName = title.length > 12 ? `${title.slice(0, 11)}…` : title;
    const lblHTML = labeled.has(i)
      ? `<span class="compare-tl-ov-lbl${isLatest ? " is-latest" : ""}">${esc(shortName)}${p.shortStat ? ` <b class="num">${esc(p.shortStat)}</b>` : ""}</span>`
      : "";
    return `<button type="button" class="compare-tl-ov-dot ${p.tone}${isRun ? " is-running" : ""}${isLatest ? " is-latest" : ""}" data-ov-idx="${i}" data-ov-round="${esc(r.id)}" style="--x:${p.x.toFixed(3)}%;--y:${p.y.toFixed(3)}%;--i:${i}" aria-label="${esc(roundName(r, i))}，点击放大查看局部">
      <span class="compare-tl-ov-ring" aria-hidden="true"></span>
      ${lblHTML}
    </button>`;
  }).join("");

  return `<span class="compare-tl-axis" aria-hidden="true"></span>
    <span class="compare-tl-span" style="--x0:${x0.toFixed(3)}%;--x1:${x1.toFixed(3)}%" aria-hidden="true"></span>
    <svg class="compare-tl-ov-svg" viewBox="0 0 ${svgW} ${svgH}" preserveAspectRatio="none" aria-hidden="true">
      <line class="compare-tl-ov-mid" x1="40" x2="${svgW - 40}" y1="${(0.42 * svgH).toFixed(1)}" y2="${(0.42 * svgH).toFixed(1)}"/>
      ${areaPath ? `<path class="compare-tl-ov-area" d="${areaPath}"/>` : ""}
      ${stems}
      ${n >= 2 ? `<polyline class="compare-tl-ov-line" pathLength="100" points="${polyPts}"/>` : ""}
    </svg>
    <div class="compare-tl-ruler" aria-hidden="true">${ticks}</div>
    <div class="compare-tl-ov-nodes">${dots}</div>
    <div class="compare-tl-ov-pop" data-ov-pop aria-hidden="true"></div>`;
}

export function timelineZoomBarHTML({ zoom = "local", total = 0 } = {}) {
  if (total < 2) return "";
  return `<div class="seg compare-tl-win" data-tl-zoomseg role="group" aria-label="时间轴视图">
    <span class="seg-knob" aria-hidden="true"></span>
    <button type="button" data-value="overview" aria-pressed="${zoom === "overview" ? "true" : "false"}">全览</button>
    <button type="button" data-value="local" aria-pressed="${zoom === "local" ? "true" : "false"}">局部</button>
  </div>`;
}

export function timelineBrushHTML(win, { preciseTime = false } = {}) {
  if (!win || win.total <= win.windowSize) return "";
  const n = win.total;
  const firstLbl = preciseTime ? roundShortTime(win.ordered[0]) : roundDate(win.ordered[0]);
  const lastLbl = preciseTime ? roundShortTime(win.ordered[n - 1]) : roundDate(win.ordered[n - 1]);
  const dots = win.ordered.map((r, i) => {
    const pctPos = n > 1 ? 3 + (i / (n - 1)) * 94 : 50;
    const inWin = i >= win.start && i < win.end;
    const isLatest = i === n - 1;
    const isRun = Boolean(r?.in_progress);
    return `<i class="compare-tl-bdot${inWin ? " is-in" : ""}${isRun ? " is-run" : ""}${isLatest ? " is-latest" : ""}" style="--bx:${pctPos.toFixed(2)}%"></i>`;
  }).join("");
  const startPct = (win.start / n) * 100;
  const widthPct = Math.max(12, (win.items.length / n) * 100);
  const clampedLeft = Math.min(100 - widthPct, startPct);
  return `<div class="compare-tl-brush" data-brush-total="${n}" data-brush-win="${win.windowSize}" data-brush-start="${win.start}">
    <span class="compare-tl-bdate num">${esc(firstLbl)}</span>
    <div class="compare-tl-btrack" data-tl-btrack role="slider" tabindex="0" aria-label="拖拽调整局部时间窗" aria-valuemin="1" aria-valuemax="${n}" aria-valuenow="${win.rangeStart}" aria-valuetext="第 ${win.rangeStart} 至 ${win.rangeEnd} 期，共 ${n} 期">
      <div class="compare-tl-bdots" aria-hidden="true">${dots}</div>
      <div class="compare-tl-lens" data-tl-lens style="left:${clampedLeft.toFixed(2)}%;width:${widthPct.toFixed(2)}%">
        <span class="compare-tl-lgrip" aria-hidden="true"></span>
        <span class="compare-tl-llbl num">${win.rangeStart}–${win.rangeEnd} / ${fmt(n)}</span>
        <span class="compare-tl-lgrip" aria-hidden="true"></span>
      </div>
    </div>
    <span class="compare-tl-bdate num">${esc(lastLbl)}</span>
  </div>`;
}

function testsetPicker(root, ctx, rounds, { toAb = false, evalTypes = null } = {}) {
  destroyDetails();
  root._cmpAbApi?.destroy?.();
  root._cmpAbApi = null;
  C.skelKey = ""; C.listKey = ""; C.sidesKey = "";
  stopPickerObserver();
  const list = Array.isArray(rounds) ? rounds : [];
  if (!list.length) {
    root.innerHTML = `<section class="compare-tl compare-tl-empty"><div class="empty">暂无版本对比数据</div></section>`;
    return;
  }
  const tracks = groupRoundsByTrack(list, evalTypes);
  const still = !!ctx?.refresh;

  const trackShellHTML = (tr) => {
    const state = pickerStateFor(`${ctx?.product || "default"}:${tr.key}`);
    const filtered = filterTimelineRounds(tr.rounds, state);
    const count = tr.rounds.length;
    const models = Array.from(new Set(tr.rounds.map(timelineModelTag).filter(Boolean))).sort();
    const modelPills = models.length >= 2
      ? [["__all__", "全模型"], ...models.map((m) => [m, m])].map(([k, lbl]) => `<button type="button" class="compare-tl-fpill${state.model === k ? " is-active" : ""}" data-tl-model="${esc(k)}">${esc(lbl)}</button>`).join("")
      : "";
    const searchBox = count > TIMELINE_WINDOW
      ? `<input type="search" class="compare-tl-search" data-tl-search value="${esc(state.q)}" placeholder="搜索版本" autocomplete="off" aria-label="搜索${esc(tr.label)}">`
      : "";
    const hasFilters = Boolean(searchBox || modelPills);
    return `<section class="compare-tl${filtered.length === 1 ? " is-single" : ""}${!filtered.length ? " is-empty-track" : ""}${still ? " is-still" : ""}" data-track="${esc(tr.key)}" aria-label="${esc(tr.label)}时间轴">
      <header class="card-head compare-tl-head">
        <h2>${esc(tr.label)}</h2>
        <span class="compare-tl-total num" data-tl-total>${fmt(count)} 期</span>
        <div class="compare-tl-controls">
          ${hasFilters ? `<div class="compare-tl-filters">${searchBox}${modelPills}</div>` : ""}
          <div class="compare-tl-winhost" data-tl-win>${timelineZoomBarHTML({ zoom: state.zoom, total: filtered.length })}</div>
        </div>
      </header>
      <div class="compare-tl-plot"></div>
      <div class="compare-tl-brushhost" data-tl-brush></div>
    </section>`;
  };

  root.innerHTML = `<div class="compare-tl-stack">${tracks.map(trackShellHTML).join("")}</div>`;

  const stack = $(".compare-tl-stack", root);
  const trackedPlots = [];

  const bindZoomSeg = (entry) => {
    const segEl = $("[data-tl-zoomseg]", entry.section);
    if (!segEl) { entry.zoomSeg = null; return; }
    const state = pickerStateFor(`${ctx?.product || "default"}:${entry.tr.key}`);
    entry.zoomSeg = segmented(segEl, (nextMode) => {
      const mode = nextMode === "overview" ? "overview" : "local";
      if (mode !== state.zoom) {
        transitionZoom(entry, mode, { originX: 50 });
      }
    });
    entry.zoomSeg.set(state.zoom === "overview" ? "overview" : "local", { silent: true });
  };

  const paintTrack = (entry, { animate = true, morphDir = "" } = {}) => {
    const { section, plot, tr } = entry;
    const state = pickerStateFor(`${ctx?.product || "default"}:${tr.key}`);
    const filtered = filterTimelineRounds(tr.rounds, state);
    if (filtered.length < 2 && state.zoom === "overview") state.zoom = "local";
    const isOverview = state.zoom === "overview" && filtered.length >= 2;
    const usePreciseTime = tr.key !== "rsi";
    const win = sliceTimelineWindow(filtered, {
      offset: state.offset,
      windowSize: TIMELINE_WINDOW,
      adaptive: true,
    });
    if (state.offset != null) state.offset = win.start;
    entry.visibleRounds = isOverview ? win.ordered : win.items;
    entry.filtered = filtered;
    entry.win = win;
    entry.isOverview = isOverview;

    section.classList.toggle("is-single", !isOverview && win.items.length === 1);
    section.classList.toggle("is-empty-track", filtered.length === 0);
    section.classList.toggle("is-overview", isOverview);
    section.classList.toggle("is-still", !animate && !morphDir);
    section.classList.remove("is-morph-in", "is-morph-out");
    if (morphDir === "in") section.classList.add("is-morph-in");
    else if (morphDir === "out") section.classList.add("is-morph-out");

    const hasFilter = Boolean(state.q || state.model !== "__all__");
    const emptyMsg = hasFilter ? "没有匹配的评测轮次" : `暂无${tr.label}轮次`;
    const width = plot.clientWidth || 1200;

    if (isOverview) {
      const ovModel = timelineOverviewModel(filtered, width, list, { adaptive: true });
      entry.ovModel = ovModel;
      plot.innerHTML = timelineOverviewHTML(ovModel, emptyMsg, { preciseTime: usePreciseTime });
    } else {
      entry.ovModel = null;
      const model = timelineModel(win.items, width, list, { adaptive: true });
      plot.innerHTML = timelinePlotHTML(model, emptyMsg, {
        preciseTime: usePreciseTime,
        isLatestWindow: win.isLatestWindow,
        highlightId: state.highlightId,
      });
    }

    const winHost = $("[data-tl-win]", section);
    if (winHost) {
      const shouldShow = filtered.length >= 2;
      const hasSeg = Boolean($("[data-tl-zoomseg]", winHost));
      if (shouldShow && !hasSeg) {
        winHost.innerHTML = timelineZoomBarHTML({ zoom: isOverview ? "overview" : "local", total: filtered.length });
        bindZoomSeg(entry);
      } else if (!shouldShow && hasSeg) {
        winHost.innerHTML = "";
        entry.zoomSeg = null;
      } else if (shouldShow && entry.zoomSeg) {
        entry.zoomSeg.set(isOverview ? "overview" : "local", { silent: true });
      }
    }
    const brushHost = $("[data-tl-brush]", section);
    if (brushHost) {
      const brushHTML = isOverview ? "" : timelineBrushHTML(win, { preciseTime: usePreciseTime });
      brushHost.innerHTML = brushHTML;
      brushHost.classList.toggle("is-collapsed", !brushHTML);
    }
    const totalEl = $("[data-tl-total]", section);
    if (totalEl) {
      totalEl.textContent = filtered.length !== tr.rounds.length
        ? `${fmt(filtered.length)} / ${fmt(tr.rounds.length)} 期`
        : `${fmt(tr.rounds.length)} 期`;
    }
    $$("[data-tl-model]", section).forEach((b) => b.classList.toggle("is-active", b.dataset.tlModel === state.model));
  };

  /* Choreographed Stageshow zoom morph between 全览 (overview) and 局部 (local) anchored at originX. */
  const transitionZoom = (entry, nextMode, { originX = 50, nextOffset = undefined, highlightId = "" } = {}) => {
    const state = pickerStateFor(`${ctx?.product || "default"}:${entry.tr.key}`);
    const apply = () => {
      state.zoom = nextMode;
      if (nextOffset !== undefined) state.offset = nextOffset;
      state.highlightId = highlightId;
      entry.zoomSeg?.set(nextMode, { silent: true });
      paintTrack(entry, { animate: false, morphDir: nextMode === "local" ? "in" : "out" });
    };
    const plot = entry.plot;
    if (REDUCED || typeof plot.animate !== "function") {
      apply();
      return;
    }
    if (entry.morphAnim) {
      try { entry.morphAnim.cancel(); } catch (_) {}
      entry.morphAnim = null;
    }
    const zoomingIn = nextMode === "local";
    plot.style.transformOrigin = `${originX.toFixed(1)}% 52%`;
    const outAnim = plot.animate(
      [
        { opacity: 1, transform: "scale(1)" },
        { opacity: 0, transform: zoomingIn ? "scale(1.035, 1.015)" : "scale(0.955, 0.98)" },
      ],
      { duration: 150, easing: "cubic-bezier(0.45, 0, 0.1, 1)", fill: "forwards" },
    );
    entry.morphAnim = outAnim;
    outAnim.finished.then(() => {
      outAnim.cancel();
      apply();
      const inAnim = plot.animate(
        [
          { opacity: 0, transform: zoomingIn ? "scale(0.96, 0.985)" : "scale(1.03, 1.015)" },
          { opacity: 1, transform: "scale(1)" },
        ],
        { duration: 280, easing: "cubic-bezier(0.25, 0.8, 0.25, 1)" },
      );
      entry.morphAnim = inAnim;
      return inAnim.finished;
    }).catch(() => {}).finally(() => {
      if (entry.morphAnim) entry.morphAnim = null;
      plot.style.transformOrigin = "";
    });
  };

  tracks.forEach((tr) => {
    const section = stack.querySelector(`.compare-tl[data-track="${tr.key}"]`);
    const plot = section ? $(".compare-tl-plot", section) : null;
    if (!section || !plot) return;
    const entry = { section, plot, tr, visibleRounds: [], filtered: [], win: null, isOverview: false, ovModel: null, zoomSeg: null, morphAnim: null };
    bindZoomSeg(entry);
    paintTrack(entry, { animate: !still });
    trackedPlots.push(entry);

    const state = pickerStateFor(`${ctx?.product || "default"}:${tr.key}`);
    let timer = 0;
    const searchEl = $("[data-tl-search]", section);
    searchEl?.addEventListener("input", () => {
      clearTimeout(timer);
      timer = setTimeout(() => {
        state.q = searchEl.value.trim();
        state.offset = null;
        state.highlightId = "";
        paintTrack(entry, { animate: false });
      }, 120);
    });

    // Overview dot hover preview card (kept mounted for smooth Stageshow glide, never pops)
    let ovPopTimer = 0;
    const showOvPop = (dotBtn) => {
      clearTimeout(ovPopTimer);
      const pop = $("[data-ov-pop]", plot);
      if (!pop || !entry.ovModel) return;
      const idx = Number(dotBtn.dataset.ovIdx);
      const node = entry.ovModel.nodes[idx];
      if (!node) return;
      const card = timelineCardBodyHTML(node.round, idx, { preciseTime: tr.key !== "rsi" });
      pop.innerHTML = card.bodyHTML;
      const clampedX = Math.max(14, Math.min(86, node.x));
      pop.style.left = `${clampedX.toFixed(2)}%`;
      pop.classList.toggle("is-below", node.y < 32);
      pop.style.top = node.y < 32 ? `${Math.min(68, node.y + 8).toFixed(1)}%` : `${Math.max(4, node.y - 6).toFixed(1)}%`;
      pop.setAttribute("aria-hidden", "false");
      pop.classList.add("is-on");
    };
    const hideOvPop = (immediate = false) => {
      clearTimeout(ovPopTimer);
      const drop = () => {
        const pop = $("[data-ov-pop]", plot);
        if (pop) {
          pop.classList.remove("is-on");
          pop.setAttribute("aria-hidden", "true");
        }
      };
      if (immediate) drop();
      else ovPopTimer = setTimeout(drop, 90);
    };
    plot.addEventListener("pointerover", (e) => {
      const dot = e.target.closest("[data-ov-idx]");
      if (dot) showOvPop(dot);
    });
    plot.addEventListener("pointerout", (e) => {
      const dot = e.target.closest("[data-ov-idx]");
      if (!dot) return;
      if (e.relatedTarget && dot.contains(e.relatedTarget)) return;
      hideOvPop(false);
    });
    plot.addEventListener("pointerleave", () => hideOvPop(true));
    plot.addEventListener("focusin", (e) => {
      const dot = e.target.closest("[data-ov-idx]");
      if (dot) showOvPop(dot);
    });
    plot.addEventListener("focusout", (e) => {
      if (e.target.closest("[data-ov-idx]")) hideOvPop(true);
    });

    // Brush lens drag + track click scrubbing (capture on persistent section so redraws never drop drag)
    let drag = null;
    section.addEventListener("pointerdown", (event) => {
      const trackEl = event.target.closest("[data-tl-btrack]");
      if (!trackEl || !entry.win) return;
      const rect = trackEl.getBoundingClientRect();
      if (!rect.width) return;
      const { total, windowSize, start, maxStart } = entry.win;
      if (maxStart <= 0) return;
      const lensEl = event.target.closest("[data-tl-lens]");
      if (lensEl) {
        drag = {
          pointerId: event.pointerId,
          startX: event.clientX,
          origStart: start,
          trackW: rect.width,
          total,
          maxStart,
        };
        section.classList.add("is-scrubbing");
        section.setPointerCapture?.(event.pointerId);
        event.preventDefault();
      } else {
        const frac = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
        const centerIdx = Math.round(frac * (total - 1));
        const nextStart = Math.max(0, Math.min(maxStart, centerIdx - Math.floor(windowSize / 2)));
        if (nextStart !== start) {
          state.offset = nextStart;
          state.highlightId = "";
          paintTrack(entry, { animate: false });
        }
      }
    });
    section.addEventListener("pointermove", (event) => {
      if (!drag || event.pointerId !== drag.pointerId) return;
      const dx = event.clientX - drag.startX;
      const deltaItems = Math.round((dx / drag.trackW) * drag.total);
      const nextStart = Math.max(0, Math.min(drag.maxStart, drag.origStart + deltaItems));
      if (nextStart !== (entry.win?.start ?? -1)) {
        state.offset = nextStart;
        state.highlightId = "";
        paintTrack(entry, { animate: false });
      }
    });
    const endDrag = (event) => {
      if (!drag || event.pointerId !== drag.pointerId) return;
      section.classList.remove("is-scrubbing");
      section.releasePointerCapture?.(event.pointerId);
      drag = null;
    };
    section.addEventListener("pointerup", endDrag);
    section.addEventListener("pointercancel", endDrag);

    // Gentle horizontal wheel pan over local plot (never hijacks browser pinch zoom)
    let wheelCarry = 0;
    plot.addEventListener("wheel", (event) => {
      if (event.ctrlKey || event.metaKey) return;
      if (!entry.isOverview && entry.win && entry.win.maxStart > 0 && Math.abs(event.deltaX) > Math.abs(event.deltaY) && Math.abs(event.deltaX) > 4) {
        event.preventDefault();
        wheelCarry += event.deltaX;
        if (Math.abs(wheelCarry) >= 44) {
          const step = wheelCarry > 0 ? 1 : -1;
          wheelCarry = 0;
          const nextStart = Math.max(0, Math.min(entry.win.maxStart, entry.win.start + step));
          if (nextStart !== entry.win.start) {
            state.offset = nextStart;
            state.highlightId = "";
            paintTrack(entry, { animate: false });
          }
        }
      }
    }, { passive: false });

    section.addEventListener("click", (event) => {
      const ovDot = event.target.closest("[data-ov-idx]");
      if (ovDot && entry.ovModel) {
        event.stopPropagation();
        const idx = Number(ovDot.dataset.ovIdx);
        const node = entry.ovModel.nodes[idx];
        const total = entry.filtered.length;
        const nextOffset = Math.max(0, Math.min(Math.max(0, total - TIMELINE_WINDOW), idx - Math.floor(TIMELINE_WINDOW / 2)));
        transitionZoom(entry, "local", {
          originX: node?.x ?? 50,
          nextOffset,
          highlightId: node?.round?.id ? String(node.round.id) : "",
        });
        return;
      }
      const mBtn = event.target.closest("[data-tl-model]");
      if (mBtn) {
        state.model = mBtn.dataset.tlModel || "__all__";
        state.offset = null;
        state.highlightId = "";
        paintTrack(entry, { animate: false });
      }
    });
    section.addEventListener("keydown", (event) => {
      if (event.target.closest("[data-tl-btrack]") && entry.win && entry.win.maxStart > 0) {
        if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
          event.preventDefault();
          const nextStart = Math.max(0, Math.min(entry.win.maxStart, entry.win.start + (event.key === "ArrowRight" ? 1 : -1)));
          if (nextStart !== entry.win.start) {
            state.offset = nextStart;
            state.highlightId = "";
            paintTrack(entry, { animate: false });
          }
          return;
        }
      }
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      const nodes = $$(".compare-tl-node, .compare-tl-ov-dot", section);
      const idx = nodes.indexOf(document.activeElement);
      if (idx < 0 || nodes.length < 2) return;
      event.preventDefault();
      const next = nodes[(idx + (event.key === "ArrowRight" ? 1 : -1) + nodes.length) % nodes.length];
      next?.focus();
    });
  });

  stack.addEventListener("click", (event) => {
    const node = event.target.closest("[data-round]");
    if (node && C.ctx) C.ctx.navigate({ round: node.dataset.round, face: toAb ? "ab" : null, pair: null });
  });

  if (trackedPlots.length) {
    pickerRO = new ResizeObserver(() => {
      if (!C.root || C.root !== root) return;
      trackedPlots.forEach((entry) => {
        if (entry.isOverview) {
          paintTrack(entry, { animate: false });
        } else {
          positionTimeline(entry.section, timelineModel(entry.visibleRounds, entry.plot.clientWidth || 1200, list, { adaptive: true }));
        }
      });
    });
    trackedPlots.forEach(({ plot }) => pickerRO.observe(plot));
  }
}

/* The list sorts by how comparable a question is, then by how much it moved: both sides
   openable first, one side next, then |改版后 − 改版前| and the fixed-question order. A fast-model
   baseline (before === null) or a retest without attribution never outranks a real pair. */
export const detailReady = (side) => !!side && side.detail != null;
export const readyOf = (pair) => {
  if (Array.isArray(pair?.models) && pair.models.length) {
    return pair.models.reduce((acc, m) => acc + (detailReady(m) ? 1 : 0), 0);
  }
  return (detailReady(pair?.before) ? 1 : 0) + (detailReady(pair?.after) ? 1 : 0);
};
const changeOf = (pair) => {
  if (Array.isArray(pair?.models) && pair.models.length) {
    if (pair.models.length === 1) return Number(pair.models[0]?.n || 0);
    const nums = pair.models.map((m) => (m?.n != null ? Number(m.n) : null)).filter((v) => v != null);
    if (nums.length >= 2) return Math.max(...nums) - Math.min(...nums);
    return nums[0] || 0;
  }
  return Math.abs(Number(pair?.after?.n || 0) - Number(pair?.before?.n || 0));
};
export function sortPairs(pairs) {
  return (Array.isArray(pairs) ? pairs : [])
    .slice()
    .sort((a, b) => readyOf(b) - readyOf(a) || changeOf(b) - changeOf(a) || Number(a.eq || 0) - Number(b.eq || 0));
}

export function sideHasP0(side) {
  return !!side && (Number(side.p0 || 0) > 0 || String(side.sev || "").toUpperCase() === "P0");
}

export function pairDiffKind(pair) {
  if (!pair?.before || !pair?.after) return "";
  const bn = pair.before.n;
  const an = pair.after.n;
  if (bn == null || an == null) return "";
  const diff = Number(an) - Number(bn);
  if (diff < 0) return "better";
  if (diff > 0) return "worse";
  return "flat";
}

export function pairP0Kind(pair) {
  if (!pair?.before || !pair?.after) return "";
  const beforeP0 = sideHasP0(pair.before);
  const afterP0 = sideHasP0(pair.after);
  if (!beforeP0 && afterP0) return "add";
  if (beforeP0 && !afterP0) return "clear";
  if (beforeP0 && afterP0) return "keep";
  return "";
}

export function pairTurnKind(pair) {
  const turn = String(pair?.turn || "").trim().toLowerCase();
  if (turn === "single" || turn === "multi") return turn;
  const sr = Number(pair?.session_round || 0);
  if (sr > 1) return "multi";
  if (sr === 1) return "single";
  return "";
}

const primaryModelRef = (pair) => (Array.isArray(pair?.models) && pair.models.length ? pair.models[0] : (pair?.before || pair?.after || null));

export function matchesDiffFilter(pair, diffFilter = "") {
  if (!diffFilter) return true;
  if (diffFilter === "better") return pairDiffKind(pair) === "better";
  if (diffFilter === "worse") return pairDiffKind(pair) === "worse";
  if (diffFilter === "p0-add") return pairP0Kind(pair) === "add";
  if (diffFilter === "p0-clear") return pairP0Kind(pair) === "clear";
  if (diffFilter === "has-prob") {
    const ref = primaryModelRef(pair);
    return !!ref && Number(ref.n || 0) > 0;
  }
  if (diffFilter === "clean") {
    const ref = primaryModelRef(pair);
    return !!ref && ref.n != null && Number(ref.n) === 0;
  }
  if (diffFilter === "has-p0") {
    const list = Array.isArray(pair?.models) && pair.models.length ? pair.models : [pair?.before, pair?.after].filter(Boolean);
    return list.some(sideHasP0);
  }
  return true;
}

export function filterPairs(pairs, query, diffFilter = "", turnFilter = "") {
  const needle = String(query || "").trim().toLowerCase();
  const list = Array.isArray(pairs) ? pairs : [];
  if (!needle && !diffFilter && !turnFilter) return list.slice();
  return list.filter((pair) => {
    if (needle && !String(pair.q || "").toLowerCase().includes(needle)) return false;
    if (turnFilter && pairTurnKind(pair) !== turnFilter) return false;
    return matchesDiffFilter(pair, diffFilter);
  });
}

export function pagePairs(pairs, page, size = PAGE) {
  const list = Array.isArray(pairs) ? pairs : [];
  const pages = Math.max(1, Math.ceil(list.length / size));
  const at = Math.max(1, Math.min(pages, Number(page) || 1));
  return { rows: list.slice((at - 1) * size, at * size), page: at, pages };
}

/* 缺详情分支: a side without a detail keeps its label but leaves the pane to the empty state. */
export function pairGaps(pair) {
  const before = pair && pair.before ? pair.before : null;
  const after = pair && pair.after ? pair.after : null;
  return { before: !(before && before.detail), after: !(after && after.detail != null) };
}

/* ---------------------------------------------------------------- data */
function loadAB(ctx) {
  const key = `${ctx.product}|${ctx.data?.generated_at || ""}`;
  if (!AB_CACHE.has(key)) AB_CACHE.set(key, getJSON(`abtests-${ctx.product}.json`).catch(() => null));
  return AB_CACHE.get(key);
}

/* ---------------------------------------------------------------- icons (one 16px chevron set) */
const ICON = (d) => `<svg viewBox="0 0 16 16" width="16" height="16" fill="none" aria-hidden="true"><path d="${d}" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
const CHEV_LEFT = ICON("M10 3.5 5.5 8 10 12.5");
const CHEV_RIGHT = ICON("M6 3.5 10.5 8 6 12.5");
const SYNC_ICON = ICON("M3 5.5h7.5M8.5 3.5 10.5 5.5 8.5 7.5M13 10.5H5.5M7.5 8.5 5.5 10.5 7.5 12.5");
const EXPAND_ICON = ICON("M3 6V3h3M10 3h3v3M13 10v3h-3M6 13H3v-3");
const COLLAPSE_ICON = ICON("M6 3v3H3m7-3v3h3m0 4h-3v3m-4 0v-3H3");

const modelMode = (round) => (Array.isArray(round?.models) ? round.models : [])
  .filter(Boolean)
  .map((model) => {
    const text = String(model);
    return text.length <= 3 ? text.toUpperCase() : text.charAt(0).toUpperCase() + text.slice(1);
  })
  .join(" + ");
const roundCount = (round) => Number(round?.fixed?.total) || Number(round?.targets)
  || (Array.isArray(round?.pairs) ? round.pairs.length : 0);
const isVerified = (pair) => !!C.round?.verify?.[pair?.id];
const verifiedCount = (round) => (Array.isArray(round?.pairs) ? round.pairs : [])
  .filter((pair) => !!round.verify?.[pair.id]).length;
const hasP0Meta = (pairs) => (Array.isArray(pairs) ? pairs : []).some(
  (pair) => (pair?.before && (pair.before.p0 != null || pair.before.sev != null))
    || (pair?.after && (pair.after.p0 != null || pair.after.sev != null)),
);
const hasTurnMeta = (pairs) => (Array.isArray(pairs) ? pairs : []).some((pair) => !!pairTurnKind(pair));
const MODEL_DOTS = [
  "var(--muted)",
  "var(--accent)",
  "var(--loc-vir)",
  "var(--loc-ulq)",
  "var(--sev-2)",
  "var(--ink-2)",
];
const DIFF_FILTERS = [
  { key: "better", label: "变好", tone: "is-better", title: "问题数减少的题目" },
  { key: "worse", label: "变差", tone: "is-worse", title: "问题数增多的题目" },
  { key: "p0-add", label: "新增P0", tone: "is-p0-add", title: "对比版本新出现 P0 的题目" },
  { key: "p0-clear", label: "消除P0", tone: "is-p0-clear", title: "对比版本消除 P0 的题目" },
];
const SINGLE_FILTERS = [
  { key: "has-prob", label: "有问题", tone: "is-worse", title: "存在归因问题的题目" },
  { key: "clean", label: "无问题", tone: "is-better", title: "无归因问题的题目" },
  { key: "has-p0", label: "含P0", tone: "is-p0-add", title: "存在 P0 级问题的题目" },
];
const TURN_FILTERS = [
  { key: "single", label: "单轮对话", title: "仅看单轮对话题目" },
  { key: "multi", label: "多轮对话", title: "仅看多轮对话题目" },
];

export function roundModelColumns(round, pair = null) {
  const fallbackModel = Array.isArray(round?.models) && round.models.length === 1 ? round.models[0] : "";
  const cols = [];
  if (Array.isArray(pair?.models) && pair.models.length) {
    pair.models.forEach((m, idx) => {
      const prefix = m.key === "before" || idx === 0 ? "b" : (m.key === "after" || idx === 1 ? "a" : `m${idx}`);
      cols.push({
        prefix,
        key: m.key || (idx === 0 ? "before" : idx === 1 ? "after" : `m${idx}`),
        label: m.label || m.description || m.model || `模型 ${idx + 1}`,
        ref: m,
        gap: !detailReady(m),
        model: m.model || fallbackModel,
        dot: MODEL_DOTS[idx % MODEL_DOTS.length],
        gpt: false,
      });
    });
  } else if (Array.isArray(round?.eval_candidates) && round.eval_candidates.length) {
    round.eval_candidates.forEach((c, idx) => {
      const prefix = c.key === "before" || idx === 0 ? "b" : (c.key === "after" || idx === 1 ? "a" : `m${idx}`);
      const ref = idx === 0 ? (pair?.before || null) : (idx === 1 ? (pair?.after || null) : null);
      cols.push({
        prefix,
        key: c.key || (idx === 0 ? "before" : idx === 1 ? "after" : `m${idx}`),
        label: c.label || c.description || `模型 ${idx + 1}`,
        ref,
        gap: !detailReady(ref),
        model: ref?.model || fallbackModel,
        dot: MODEL_DOTS[idx % MODEL_DOTS.length],
        gpt: false,
      });
    });
  } else if (Array.isArray(round?.candidates)) {
    const evalCands = round.candidates.filter((c) => c && c.source_mode !== "answer_only");
    if (evalCands.length) {
      const ordered = evalCands.slice().sort((a, b) => (a.is_baseline ? 0 : 1) - (b.is_baseline ? 0 : 1) || Number(a.idx || 0) - Number(b.idx || 0));
      ordered.forEach((c, idx) => {
        const prefix = idx === 0 ? "b" : idx === 1 ? "a" : `m${idx}`;
        const ref = idx === 0 ? (pair?.before || null) : (idx === 1 ? (pair?.after || null) : null);
        const label = idx === 0 ? (round?.before_label || c.description || "优化前")
          : idx === 1 ? (round?.after_label || c.description || "优化后")
            : (c.description || c.key || `模型 ${idx + 1}`);
        cols.push({
          prefix,
          key: idx === 0 ? "before" : idx === 1 ? "after" : (c.key || `cand_${c.idx ?? idx + 1}`),
          label,
          ref,
          gap: !detailReady(ref),
          model: ref?.model || fallbackModel,
          dot: MODEL_DOTS[idx % MODEL_DOTS.length],
          gpt: false,
        });
      });
    }
  }
  if (!cols.length) {
    const before = pair?.before || null;
    const after = pair?.after || null;
    const gaps = pairGaps(pair);
    cols.push(
      { prefix: "b", key: "before", label: round?.before_label || "优化前", ref: before, gap: gaps.before, model: before?.model || fallbackModel, dot: MODEL_DOTS[0], gpt: false },
      { prefix: "a", key: "after", label: round?.after_label || "优化后", ref: after, gap: gaps.after, model: after?.model || fallbackModel, dot: MODEL_DOTS[1], gpt: false },
    );
  }
  if (round?.gpt) {
    const gptRef = pair?.gpt || { key: pair?.id || "", has: false, model: round.gpt?.model || "GPT" };
    cols.push({
      prefix: "g",
      key: "gpt",
      label: "GPT",
      ref: gptRef,
      gap: !gptRef.has,
      model: gptRef.model || round.gpt?.model || "GPT",
      dot: MODEL_DOTS[cols.length % MODEL_DOTS.length],
      gpt: true,
    });
  }
  return cols;
}

export function isSingleModelCompare(round, pairs = null) {
  const samplePair = Array.isArray(pairs) && pairs.length ? pairs[0] : (Array.isArray(round?.pairs) && round.pairs.length ? round.pairs[0] : null);
  const modelCols = roundModelColumns(round, samplePair).filter((col) => !col.gpt);
  return modelCols.length === 1;
}

export function pairModelEntries(pair, round = null) {
  const list = Array.isArray(pair?.models) ? pair.models
    : Array.isArray(pair?.candidates) ? pair.candidates : null;
  if (list && list.length) {
    return list.map((item, idx) => ({
      label: item?.label || item?.description || item?.model || `模型 ${idx + 1}`,
      n: item?.n != null ? Number(item.n) : null,
      p0: Number(item?.p0 || 0),
      sev: item?.sev || "",
    }));
  }
  if (round && isSingleModelCompare(round, pair ? [pair] : [])) {
    const beforeName = round?.before_label || round?.eval_candidates?.[0]?.label || "评测模型";
    return [{
      label: beforeName,
      n: pair?.before ? Number(pair.before.n || 0) : null,
      p0: Number(pair?.before?.p0 || 0),
      sev: pair?.before?.sev || "",
    }];
  }
  const beforeName = round?.before_label || "基线";
  const afterName = round?.after_label || "对比";
  return [
    {
      label: beforeName,
      n: pair?.before ? Number(pair.before.n || 0) : null,
      p0: Number(pair?.before?.p0 || 0),
      sev: pair?.before?.sev || "",
    },
    {
      label: afterName,
      n: pair?.after ? Number(pair.after.n || 0) : null,
      p0: Number(pair?.after?.p0 || 0),
      sev: pair?.after?.sev || "",
    },
  ];
}
function listPairs() {
  const base = filterPairs(sortPairs(C.pairs), C.query, C.diffFilter, C.turnFilter);
  return C.verifyOnly ? base.filter(isVerified) : base;
}

/* ---------------------------------------------------------------- shell */
function skeleton(host, round, hasAB = false) {
  const mode = modelMode(round);
  const totalCount = roundCount(round);
  const singleModel = isSingleModelCompare(round);
  const totalCols = roundModelColumns(round, round?.pairs?.[0] || null).length;
  const backBtn = hasAB
    ? `<button type="button" class="compare-back compare-to-ab" data-act="to-ab" title="返回版本对比分析" aria-label="返回版本对比分析">${CHEV_LEFT}<span>分析</span></button>`
    : `<button type="button" class="compare-back" data-act="testsets" title="返回测试集" aria-label="返回测试集">${CHEV_LEFT}</button>`;
  const railBackBtn = hasAB
    ? `<button type="button" class="compare-rail-ab" data-act="to-ab" title="返回版本对比分析" aria-label="返回版本对比分析">${CHEV_LEFT}<span>分析</span></button>`
    : "";
  const activeFilters = singleModel ? SINGLE_FILTERS : DIFF_FILTERS;
  const primaryDiffs = activeFilters.slice(0, 2);
  const extraDiffs = activeFilters.slice(2);
  const primaryHTML = primaryDiffs.map((f) => `<button type="button" class="compare-qfilter ${f.tone}" data-act="diff-filter" data-filter="${f.key}" aria-pressed="${C.diffFilter === f.key}"><span class="compare-qfilter-k"><i></i><span>${f.label}</span></span><b class="num" data-fcount="${f.key}">0</b></button>`).join("");
  const extraDiffHTML = extraDiffs.map((f) => `<button type="button" class="compare-qfilter ${f.tone}" data-act="diff-filter" data-filter="${f.key}" aria-pressed="${C.diffFilter === f.key}"><span class="compare-qfilter-k"><i></i><span>${f.label}</span></span><b class="num" data-fcount="${f.key}">0</b></button>`).join("");
  const turnFilterHTML = TURN_FILTERS.map((f) => `<button type="button" class="compare-qfilter is-turn" data-act="turn-filter" data-turn="${f.key}" aria-pressed="${C.turnFilter === f.key}"><span class="compare-qfilter-k"><span>${f.label}</span></span><b class="num" data-tcount="${f.key}">0</b></button>`).join("");
  const verifyHTMLBtn = verifiedCount(round)
    ? `<button type="button" class="compare-qfilter is-verify" data-act="verify-only" aria-pressed="${C.verifyOnly}"><span class="compare-qfilter-k">${VERIFY_ICON}<span>有核验</span></span><b class="num">${verifiedCount(round)}</b></button>`
    : "";
  host.innerHTML = `<div class="compare-standalone-head">
      <b class="compare-top-name">${esc(roundName(round))}</b>
      ${mode ? `<span class="compare-mode">${esc(mode)} 模式</span>` : ""}
      <span class="compare-top-count num">${fmt(totalCount)} 道题目</span>
    </div>
    <div class="bench bench-compare">
    <aside class="pane pane-sticky compare-list" aria-label="题目列表">
      ${railBackBtn}
      <button type="button" class="compare-rail-btn" data-act="toggle-list" title="展开题目列表" aria-label="展开题目列表">${CHEV_RIGHT}<span class="compare-rail-label">${singleModel ? "题目列表" : "同题列表"}</span></button>
      <div class="pane-head compare-list-head">
        <div class="compare-round">
          ${backBtn}
          <b class="compare-top-name" title="${esc(roundName(round))}">${esc(roundName(round))}</b>
          <span class="compare-round-meta">
            ${mode ? `<span class="compare-mode-tag">${esc(mode)}</span>` : ""}
            <span class="compare-top-count num">${fmt(totalCount)} 题</span>
          </span>
        </div>
        <div class="compare-models" role="group" aria-label="选择要展示的版本列" hidden></div>
        <div class="search-row">
          <input class="search" id="cmpq" type="search" placeholder="搜索问题" autocomplete="off">
          ${totalCols > 1 ? `<button type="button" class="compare-icon-btn compare-sync" data-act="sync" aria-pressed="${C.syncScroll}" title="同步滚动" aria-label="同步滚动">${SYNC_ICON}</button>` : ""}
          <button type="button" class="compare-icon-btn collapse-btn" data-act="toggle-list" title="折叠列表" aria-label="折叠列表">${CHEV_LEFT}</button>
        </div>
        <div class="compare-filters-bar" role="group" aria-label="快速筛选">
          ${primaryHTML}
          <button type="button" class="compare-more-btn" data-act="more-filters" aria-expanded="false"><span>筛选</span><b class="num" id="cmpmorecnt" hidden></b><span class="cmp-chev" aria-hidden="true"></span></button>
        </div>
        <div class="compare-filters-more" id="cmpmorefilters" hidden>
          <div class="compare-filters">${extraDiffHTML}${turnFilterHTML}${verifyHTMLBtn}</div>
        </div>
        <div class="list-meta">
          <span id="cmpcount" class="num"></span>
          <span class="meta-end">
            <button type="button" class="reset" id="cmpreset" data-act="reset-filters" hidden>重置</button>
          </span>
        </div>
      </div>
      <div class="pane-scroll" id="cmplist" tabindex="0" aria-label="题目"></div>
      <div class="pager" id="cmppager" hidden></div>
    </aside>
    <div class="compare-panes" id="cmppanes"></div>
  </div>`;
  wireSkeleton(host);
}

/* 单侧展开：直接切为单列工作台（与在顶部只选单个模型效果一致），再次点击或按 Esc 恢复多列。 */
let fullRestore = null;

function defaultSidesFor(round, pair = null) {
  return Object.fromEntries(roundModelColumns(round, pair).map((col) => [col.prefix, true]));
}

function closeSideFull(restoreView = true) {
  const restore = fullRestore;
  fullRestore = null;
  const pair = (C.pairs || []).find((item) => String(item.id) === String(C.pairId));
  C.sides = restore || defaultSidesFor(C.round, pair);
  if (restoreView) {
    C.sidesKey = "";
    if (pair) paintSides(C.round, pair);
  }
}

async function toggleSideFull(side) {
  if (!side) return;
  const prefix = side.dataset.side;
  const pair = (C.pairs || []).find((item) => String(item.id) === String(C.pairId));
  if (!pair) return;
  const allKeys = roundModelColumns(C.round, pair).map((col) => col.prefix);
  if (allKeys.length <= 1) return;
  const activeKeys = allKeys.filter((key) => C.sides[key] !== false);
  if (activeKeys.length <= 1) {
    closeSideFull(true);
    return;
  }
  fullRestore = { ...C.sides };
  C.sides = Object.fromEntries(allKeys.map((key) => [key, key === prefix]));
  C.sidesKey = "";
  await paintSides(C.round, pair);
}

if (typeof document !== "undefined") {
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && fullRestore) closeSideFull(true);
  });
}

function wireSkeleton(host) {
  let timer = 0;
  const search = $("#cmpq", host);
  search.value = C.query;
  search.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      C.query = search.value.trim();
      C.page = 1;
      C.list = listPairs();
      C.listKey = "";
      paintList(pagePairs(C.list, C.page));
    }, 140);
  });
  $("#cmppager", host).addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-page]");
    if (!btn) return;
    const current = pagePairs(C.list, C.page);
    C.page = btn.dataset.page === "first" ? 1
      : btn.dataset.page === "last" ? current.pages
        : btn.dataset.page === "prev" ? C.page - 1 : C.page + 1;
    C.page = Math.max(1, Math.min(current.pages, C.page));
    C.listKey = "";
    paintList(pagePairs(C.list, C.page));
    $("#cmplist", host).scrollTop = 0;
  });
  $("#cmplist", host).addEventListener("click", (e) => {
    const row = e.target.closest(".srow");
    if (!row) return;
    if (String(row.dataset.pair) === String(C.pairId)) return;
    C.ctx.navigate({ pair: row.dataset.pair, face: "detail" });
  });
  $(".bench-compare", host).addEventListener("click", (e) => {
    const act = e.target.closest("[data-act]");
    if (act?.dataset.act === "to-ab") {
      hideTip();
      C.ctx?.navigate({ face: "ab", round: C.round?.id || null, pair: null });
      return;
    }
    if (act?.dataset.act === "toggle-list") {
      C.listOff = !C.listOff;
      applyLayout();
      return;
    }
    if (act?.dataset.act === "expand") {
      toggleSideFull(act.closest(".compare-side"));
      return;
    }
    if (act?.dataset.act === "toggle-hr") {
      if (act.closest(".compare-side-head")) {
        const sideEl = act.closest(".compare-side");
        const detail = sideEl ? C.detailsBySide.get(sideEl.dataset.side) : null;
        if (detail?.toggleHumanRead?.()) {
          const btn = sideEl.querySelector(".compare-hr-slot .hr-flip-btn");
          if (btn && !REDUCED) {
            btn.classList.remove("is-hr-flip");
            void btn.offsetWidth;
            btn.classList.add("is-hr-flip");
          }
        }
      }
      return;
    }
    if (act?.dataset.act === "jump-sev") {
      const sideEl = act.closest(".compare-side");
      const sev = act.dataset.sev;
      if (!sideEl || !sev) return;
      const card = sideEl.querySelector(`.pcard[data-sev="${sev}"]`);
      if (card) flash(card, true);
      return;
    }
    const copyBtn = e.target.closest(".compare-side-head [data-copy]");
    if (copyBtn) {
      const value = copyBtn.dataset.copy || "";
      if (!value) return;
      const valEl = copyBtn.querySelector(".cmp-id-v");
      if (copyBtn._copyTimer) clearTimeout(copyBtn._copyTimer);
      copyText(value).then((ok) => {
        if (valEl) valEl.textContent = ok ? "已复制" : "复制失败";
        copyBtn.classList.add("is-copied");
        copyBtn._copyTimer = setTimeout(() => {
          if (valEl) valEl.textContent = value;
          copyBtn.classList.remove("is-copied");
          copyBtn._copyTimer = 0;
        }, 1200);
      });
    }
  });
  $(".compare-list-head", host).addEventListener("click", (e) => {
    const act = e.target.closest("[data-act]");
    if (act?.dataset.act === "testsets") {
      if (C.ctx) C.ctx.navigate({ round: null, pair: null });
      return;
    }
    if (act?.dataset.act === "more-filters") {
      C.moreFiltersOpen = !C.moreFiltersOpen;
      syncListHeadMeta(host);
      return;
    }
    if (act?.dataset.act === "sync") {
      C.syncScroll = !C.syncScroll;
      act.setAttribute("aria-pressed", String(C.syncScroll));
      wireSyncScroll();
      return;
    }
    if (act?.dataset.act === "verify-only") {
      C.verifyOnly = !C.verifyOnly;
      act.setAttribute("aria-pressed", String(C.verifyOnly));
      C.page = 1;
      C.list = listPairs();
      C.listKey = "";
      paintList(pagePairs(C.list, C.page));
      $("#cmplist", host).scrollTop = 0;
      return;
    }
    if (act?.dataset.act === "diff-filter") {
      const next = act.dataset.filter || "";
      C.diffFilter = C.diffFilter === next ? "" : next;
      C.page = 1;
      C.list = listPairs();
      C.listKey = "";
      paintList(pagePairs(C.list, C.page));
      $("#cmplist", host).scrollTop = 0;
      return;
    }
    if (act?.dataset.act === "turn-filter") {
      const next = act.dataset.turn || "";
      C.turnFilter = C.turnFilter === next ? "" : next;
      C.page = 1;
      C.list = listPairs();
      C.listKey = "";
      paintList(pagePairs(C.list, C.page));
      $("#cmplist", host).scrollTop = 0;
      return;
    }
    if (act?.dataset.act === "reset-filters") {
      C.query = "";
      C.diffFilter = "";
      C.turnFilter = "";
      C.verifyOnly = false;
      const search = $("#cmpq", host);
      if (search) search.value = "";
      C.page = 1;
      C.list = listPairs();
      C.listKey = "";
      paintList(pagePairs(C.list, C.page));
      $("#cmplist", host).scrollTop = 0;
      return;
    }
    if (act?.dataset.act === "side") {
      const side = act.dataset.side;
      const pair = (C.pairs || []).find((item) => String(item.id) === String(C.pairId));
      const allKeys = roundModelColumns(C.round, pair).map((col) => col.prefix);
      if (!side || !allKeys.includes(side)) return;
      const cur = Object.fromEntries(allKeys.map((k) => [k, C.sides[k] !== false]));
      const next = { ...cur, [side]: !cur[side] };
      if (!allKeys.some((k) => next[k])) return;
      fullRestore = null;
      C.sides = next;
      C.sidesKey = "";
      if (pair) paintSides(C.round, pair);
    }
  });
}

/* The question list can fold to a rail; the model columns always stay side by side. */
function applyLayout() {
  const bench = $(".bench-compare", C.root);
  const list = $(".compare-list", C.root);
  if (!bench || !list) return;
  bench.classList.toggle("is-list-off", C.listOff);
  list.classList.toggle("is-collapsed", C.listOff);
  alignCompareHeads($("#cmppanes", C.root));
}

const VERIFY_ICON = `<svg viewBox="0 0 16 16" width="14" height="14" fill="none" aria-hidden="true"><path d="M3.5 8.5 6.5 11.5 12.5 4.5" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
const ARROW_ICON = `<svg class="cmp-arr-svg" viewBox="0 0 14 10" width="13" height="10" fill="none" aria-hidden="true"><path d="M1.5 5h10.5M8.5 1.8 12 5l-3.5 3.2" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"/></svg>`;

export function rowCountsHTML(pair, round = null) {
  const entries = pairModelEntries(pair, round);
  const dotAt = (idx) => MODEL_DOTS[idx % MODEL_DOTS.length];
  const tip = entries.map((e) => `${e.label} ${e.n == null ? "—" : fmt(e.n)}`).join(" · ");
  if (entries.length === 1) {
    const [only] = entries;
    const nVal = only.n;
    const text = nVal == null ? "—" : (nVal === 0 ? "无问题" : `${fmt(nVal)} 问题`);
    return {
      count: 1,
      entries,
      tip,
      html: `<span class="cmp-single"><span class="cmp-n${nVal === 0 ? " is-clean" : ""}"><i class="cmp-dot" style="--dot:${nVal === 0 ? "var(--loc-ulq)" : dotAt(1)}" aria-hidden="true"></i><b>${nVal == null ? "—" : fmt(nVal)}</b>${nVal != null ? `<small class="cmp-unit">${nVal === 0 ? "无问题" : "问题"}</small>` : ""}</span></span>`,
    };
  }
  if (entries.length === 2) {
    const [b, a] = entries;
    const bText = b.n == null ? "—" : fmt(b.n);
    const aText = a.n == null ? "—" : fmt(a.n);
    return {
      count: 2,
      entries,
      tip,
      html: `<span class="cmp-pair"><span class="cmp-n is-before"><i class="cmp-dot" style="--dot:${dotAt(0)}" aria-hidden="true"></i><b>${bText}</b></span><span class="cmp-arr" aria-hidden="true">${ARROW_ICON}</span><span class="cmp-n is-after"><i class="cmp-dot" style="--dot:${dotAt(1)}" aria-hidden="true"></i><b>${aText}</b></span></span>`,
    };
  }
  const items = entries.map((e, idx) => `<span class="cmp-n"><i class="cmp-dot" style="--dot:${dotAt(idx)}" aria-hidden="true"></i><b>${e.n == null ? "—" : fmt(e.n)}</b></span>`);
  return {
    count: entries.length,
    entries,
    tip,
    html: `<span class="cmp-series">${items.join("")}</span>`,
  };
}

function rowHTML(pair) {
  const before = pair.before ? Number(pair.before.n || 0) : null;
  const after = pair.after ? Number(pair.after.n || 0) : null;
  const verified = !!C.round?.verify?.[pair.id];
  const counts = rowCountsHTML(pair, C.round);
  const isSingle = counts.count === 1;
  const isTwo = counts.count === 2;
  const diffKind = isTwo ? pairDiffKind(pair) : "";
  const p0Kind = isTwo ? pairP0Kind(pair) : "";
  const anyP0 = !isTwo && counts.entries.some((e) => e.p0 > 0 || String(e.sev || "").toUpperCase() === "P0");
  const singleN = isSingle ? counts.entries[0]?.n : null;
  const delta = isTwo && before != null && after != null ? after - before : null;
  const barColor = p0Kind === "add" || anyP0 ? "var(--sev-0)"
    : isSingle ? (singleN > 0 ? "var(--sev-1)" : singleN === 0 ? "var(--loc-ulq)" : "var(--t4)")
      : diffKind === "worse" ? "var(--sev-1)"
        : diffKind === "better" ? "var(--accent)"
          : "var(--t4)";
  const deltaHTML = delta == null ? ""
    : delta < 0 ? `<span class="cmp-delta is-better">−${fmt(-delta)}</span>`
      : delta > 0 ? `<span class="cmp-delta is-worse">+${fmt(delta)}</span>`
        : `<span class="cmp-delta is-flat">持平</span>`;
  const p0HTML = p0Kind === "add" ? `<span class="cmp-p0 is-add">新增P0</span>`
    : p0Kind === "clear" ? `<span class="cmp-p0 is-clear">消P0</span>`
      : p0Kind === "keep" || anyP0 ? `<span class="cmp-p0 is-keep">P0</span>`
        : "";
  const verifyBadge = verified ? `<span class="srow-verify" role="img" aria-label="事实核验" title="事实核验">${VERIFY_ICON}</span>` : "";
  const endTags = verifyBadge || p0HTML || deltaHTML
    ? `<span class="cmp-row-end">${verifyBadge}${p0HTML}${deltaHTML}</span>`
    : "";
  return `<button type="button" class="srow" data-pair="${esc(pair.id)}" style="--c:${barColor}">
    <span class="bar"></span>
    <span class="srow-body"><span class="q">${esc(pair.q || "（无提问）")}</span>
    <span class="m num" title="${esc(counts.tip)}">${counts.html}${endTags}</span></span>
  </button>`;
}

function syncListHeadMeta(root) {
  const pool = C.verifyOnly ? C.pairs.filter(isVerified) : C.pairs;
  const diffPool = C.turnFilter ? pool.filter((pair) => pairTurnKind(pair) === C.turnFilter) : pool;
  const turnPool = C.diffFilter ? pool.filter((pair) => matchesDiffFilter(pair, C.diffFilter)) : pool;
  const counts = { better: 0, worse: 0, "p0-add": 0, "p0-clear": 0, "has-prob": 0, clean: 0, "has-p0": 0 };
  diffPool.forEach((pair) => {
    const dk = pairDiffKind(pair);
    if (dk === "better") counts.better += 1;
    else if (dk === "worse") counts.worse += 1;
    const pk = pairP0Kind(pair);
    if (pk === "add") counts["p0-add"] += 1;
    else if (pk === "clear") counts["p0-clear"] += 1;
    if (matchesDiffFilter(pair, "has-prob")) counts["has-prob"] += 1;
    if (matchesDiffFilter(pair, "clean")) counts.clean += 1;
    if (matchesDiffFilter(pair, "has-p0")) counts["has-p0"] += 1;
  });
  const turnCounts = { single: 0, multi: 0 };
  turnPool.forEach((pair) => {
    const tk = pairTurnKind(pair);
    if (tk === "single" || tk === "multi") turnCounts[tk] += 1;
  });
  const p0Ready = hasP0Meta(C.pairs) || C.pairs.some((p) => (p.models || []).some((m) => m.p0 != null || m.sev != null));
  const turnReady = hasTurnMeta(C.pairs);
  $$("[data-act='diff-filter']", root).forEach((btn) => {
    const key = btn.dataset.filter;
    btn.setAttribute("aria-pressed", String(C.diffFilter === key));
    const numEl = btn.querySelector("[data-fcount]");
    const isP0 = key === "p0-add" || key === "p0-clear" || key === "has-p0";
    if (numEl) numEl.textContent = isP0 && !p0Ready ? "—" : fmt(counts[key] || 0);
    btn.classList.toggle("is-dim", isP0 && !p0Ready);
  });
  $$("[data-act='turn-filter']", root).forEach((btn) => {
    const key = btn.dataset.turn;
    btn.setAttribute("aria-pressed", String(C.turnFilter === key));
    const numEl = btn.querySelector("[data-tcount]");
    if (numEl) numEl.textContent = turnReady ? fmt(turnCounts[key] || 0) : "—";
    btn.classList.toggle("is-dim", !turnReady);
  });
  const verifyBtn = $("[data-act='verify-only']", root);
  if (verifyBtn) verifyBtn.setAttribute("aria-pressed", String(C.verifyOnly));
  const extraCount = (C.diffFilter === "p0-add" || C.diffFilter === "p0-clear" || C.diffFilter === "has-p0" ? 1 : 0)
    + (C.turnFilter ? 1 : 0)
    + (C.verifyOnly ? 1 : 0);
  const moreOpen = !!(C.moreFiltersOpen || extraCount > 0);
  const morePanel = $("#cmpmorefilters", root);
  if (morePanel) morePanel.hidden = !moreOpen;
  const moreBtn = $("[data-act='more-filters']", root);
  if (moreBtn) {
    moreBtn.setAttribute("aria-expanded", String(moreOpen));
    moreBtn.classList.toggle("has-active", extraCount > 0);
  }
  const moreCnt = $("#cmpmorecnt", root);
  if (moreCnt) {
    moreCnt.hidden = extraCount === 0;
    moreCnt.textContent = extraCount > 0 ? String(extraCount) : "";
  }
  const resetBtn = $("#cmpreset", root);
  if (resetBtn) resetBtn.hidden = !(C.query || C.diffFilter || C.turnFilter || C.verifyOnly);
}

function paintList(page) {
  const root = C.root;
  const key = `${C.gen}|${C.round.id}|${C.query}|${C.diffFilter}|${C.turnFilter}|${C.page}|${C.list.length}|${C.verifyOnly ? 1 : 0}`;
  const totalPool = C.verifyOnly ? verifiedCount(C.round) : C.pairs.length;
  const unitLabel = isSingleModelCompare(C.round, C.pairs) ? "道题目" : "道同题";
  $("#cmpcount", root).textContent = C.verifyOnly
    ? `${fmt(C.list.length)} / ${fmt(totalPool)} 有核验`
    : `${fmt(C.list.length)} / ${fmt(totalPool)} ${unitLabel}`;
  syncListHeadMeta(root);
  const list = $("#cmplist", root);
  if (key !== C.listKey) {
    C.listKey = key;
    list.innerHTML = page.rows.length ? page.rows.map(rowHTML).join("") : `<div class="empty">没有符合条件的题目</div>`;
    renderPager(page.pages);
  }
  $$(".srow", list).forEach((row) => row.setAttribute("aria-current", String(String(row.dataset.pair) === String(C.pairId))));
}

function renderPager(pages) {
  const el = $("#cmppager", C.root);
  el.hidden = pages <= 1;
  if (el.hidden) {
    el.innerHTML = "";
    return;
  }
  const btn = (key, label, off) => `<button type="button" data-page="${key}"${off ? " disabled" : ""}>${label}</button>`;
  el.innerHTML = `${btn("first", "«", C.page === 1)}${btn("prev", "上一页", C.page === 1)}
    <span class="pager-info">第 <b class="num">${C.page}</b> / ${pages} 页</span>
    ${btn("next", "下一页", C.page === pages)}${btn("last", "»", C.page === pages)}`;
}

/* ---------------------------------------------------------------- detail panes */
const VERDICT_CLASS = {
  "对": "is-ok", "部分对": "is-part", "错": "is-bad", "没回答": "is-bad", "未到期": "is-wait",
};
const verdictClass = (value) => VERDICT_CLASS[String(value || "").trim()] || "is-wait";

/* verify.jsonl 现在按模型分块（before_release / after_retest / 以后追加的 gpt），每块里是
   common + special 两组已合并好的 facts。先认 id 语义，再按模型列表顺序回退；GPT 列排在
   第三，所以它的回退下标是 2。 */
function verifyItems(entry, side) {
  if (!entry) return null;
  const models = Array.isArray(entry.models) ? entry.models : [];
  const match = (id) => {
    const text = String(id || "").toLowerCase();
    if (side === "g") return text.includes("gpt");
    if (side === "b") return text.includes("before");
    return text.includes("after");
  };
  let hit = models.find((model) => match(model?.id || model?.model_id));
  if (!hit) {
    const at = side === "a" ? 1 : side === "g" ? 2 : 0;
    hit = models[at] || (at === 0 && models.length <= 1 ? models[0] : null);
  }
  const facts = Array.isArray(hit?.facts) ? hit.facts : [];
  return facts.length ? facts : null;
}

const SOURCE_URL_RE = /(https?:\/\/[^\s]+)/;
function sourceLink(text) {
  const match = text.match(SOURCE_URL_RE);
  if (!match) return esc(text);
  const label = text.slice(0, match.index).replace(/[；;:：\s]+$/, "") || match[0];
  return `<a href="${esc(match[0])}" target="_blank" rel="noopener" title="${esc(text)}">${esc(label)}</a>`;
}

function verifyHTML(round, pair, side) {
  const entry = pair ? round?.verify?.[pair.id] : null;
  const items = verifyItems(entry, side);
  if (!items) return "";
  const tally = new Map();
  items.forEach((item) => {
    const value = String(item.is_correct || "").trim();
    if (value) tally.set(value, (tally.get(value) || 0) + 1);
  });
  const counts = [...tally.entries()]
    .map(([value, n]) => `<span class="cv-tally-item ${verdictClass(value)}">${esc(value)} <b class="num">${n}</b></span>`)
    .join("");
  const rows = items.map((item) => {
    const verdict = String(item.is_correct || "").trim();
    const fact = item.fact_id ? `<span class="cv-id num">${esc(item.fact_id)}</span>` : "";
    const attribution = item.attribution ?? item.why_wrong ?? "";
    const source = String(item.correct_answer_source || "").trim();
    const component = String(item.responsible_component || "").trim();
    return `<article class="cv-item" data-v="${esc(verdict)}">
      <div class="cv-top">${fact}<span class="cv-check">${esc(item.what_to_check || "—")}</span><span class="cv-verdict ${verdictClass(verdict)}">${esc(verdict || "—")}</span></div>
      ${item.model_answer ? `<p class="cv-line"><span class="cv-k2">回复</span><span>${esc(item.model_answer)}</span></p>` : ""}
      ${item.correct_answer ? `<p class="cv-line"><span class="cv-k2">事实</span><span>${esc(item.correct_answer)}</span></p>` : ""}
      ${source ? `<div class="cv-line cv-source"><span class="cv-k2">来源</span><span>${sourceLink(source)}</span></div>` : ""}
      <p class="cv-why"><span class="cv-k2">归因</span><span>${esc(attribution || "—")}${component ? `<span class="cv-comp">${esc(component)}</span>` : ""}</span></p>
    </article>`;
  }).join("");
  return `<section class="compare-verify" aria-label="事实核验">
    <header class="cv-head"><span class="cv-k">事实核验</span><span class="cv-tally">${counts}</span></header>
    <div class="cv-list">${rows}</div>
  </section>`;
}

/* 从单侧详情提取当前轮的 P0-P4 严重度分布，与归因卡片完全同口径。 */
export function severityCountsFromDetail(D, { round = null, turn = null, sessionView = false } = {}) {
  const counts = { P0: 0, P1: 0, P2: 0, P3: 0, P4: 0 };
  const attr = D?.attribution;
  const problems = Array.isArray(attr?.problems) ? attr.problems : [];
  let list = [];
  if (sessionView) {
    list = (Array.isArray(attr?.session_problems) ? attr.session_problems : []).map((i) => problems[i]).filter(Boolean);
  } else {
    const turns = Array.isArray(attr?.turns) ? attr.turns : [];
    if (turns.length) {
      const roundIdx = round != null ? round : 0;
      const turnIdx = turn != null ? turn : (D?.rounds?.[roundIdx]?.turn ?? roundIdx);
      const cur = turns[Math.max(0, Math.min(turnIdx, turns.length - 1))];
      list = (Array.isArray(cur?.problems) ? cur.problems : []).map((i) => problems[i]).filter(Boolean);
    } else {
      list = problems;
    }
  }
  let other = 0;
  list.forEach((p) => {
    const sev = String(p?.sev || "").toUpperCase();
    if (sev in counts) counts[sev] += 1;
    else other += 1;
  });
  const total = SEV.reduce((s, k) => s + counts[k], 0) + other;
  return { ...counts, total, known: true };
}

export function severityCountsFromRef(ref) {
  if (!ref) return null;
  const sv = ref.sv;
  if (Array.isArray(sv) && sv.length >= 5) {
    const counts = {
      P0: Number(sv[0]) || 0,
      P1: Number(sv[1]) || 0,
      P2: Number(sv[2]) || 0,
      P3: Number(sv[3]) || 0,
      P4: Number(sv[4]) || 0,
    };
    const total = SEV.reduce((s, k) => s + counts[k], 0);
    return { ...counts, total, known: true };
  }
  if (sv && typeof sv === "object") {
    const counts = Object.fromEntries(SEV.map((k) => [k, Number(sv[k] ?? sv[k.toLowerCase()] ?? 0) || 0]));
    const total = SEV.reduce((s, k) => s + counts[k], 0);
    return { ...counts, total, known: true };
  }
  const n = ref.n != null ? Number(ref.n) : null;
  if (n === 0) return { P0: 0, P1: 0, P2: 0, P3: 0, P4: 0, total: 0, known: true };
  return { P0: null, P1: null, P2: null, P3: null, P4: null, total: n, known: false };
}

export function severityDistHTML(counts) {
  if (!counts) return "";
  const known = counts.known !== false;
  const total = counts.total != null ? Number(counts.total) : null;
  const items = SEV.map((sev, idx) => {
    const val = known ? Number(counts[sev] || 0) : null;
    const has = val != null && val > 0;
    const tone = idx <= 1 ? "is-high" : idx === 2 ? "is-mid" : "is-low";
    const body = `<i class="cmp-sev-dot" aria-hidden="true"></i><span class="cmp-sev-k">${sev}</span><b class="cmp-sev-v num">${val == null ? "—" : fmt(val)}</b>`;
    if (has) {
      return `<button type="button" class="cmp-sev-item has-val ${tone}" data-act="jump-sev" data-sev="${sev}" style="--sc:${sevColor(idx)}" title="定位到 ${sev} 问题（${fmt(val)} 项）">${body}</button>`;
    }
    return `<span class="cmp-sev-item ${val == null ? "is-pending" : "is-zero"} ${tone}" data-sev="${sev}" style="--sc:${sevColor(idx)}">${body}</span>`;
  }).join("");
  const summary = total === 0
    ? `<span class="cmp-sev-total is-clean">无问题</span>`
    : total != null
      ? `<span class="cmp-sev-total num">共 ${fmt(total)} 项</span>`
      : "";
  return `<div class="cmp-sev-dist" aria-label="P0-P4 严重度分布"><div class="cmp-sev-slots">${items}</div>${summary}</div>`;
}

export function compareSideIds(D, state = null, ref = null) {
  const traceIndex = Number.isInteger(state?.trace) ? state.trace : 0;
  const round = (D?.rounds || []).find((r) => r.trace === traceIndex);
  const session = String(D?.ids?.session || D?.session_meta?.session_id || ref?.session || "").trim();
  const trace = String(
    D?.input?.traces?.[traceIndex]?.trace_id
    || round?.tid
    || D?.ids?.trace
    || D?.ab?.side_trace
    || D?.ab?.trace
    || ref?.trace
    || "",
  ).trim();
  const items = [];
  if (session) items.push(["Session ID", session]);
  if (trace) items.push(["Trace ID", trace]);
  return items;
}

export function compareSideIdsHTML(D, state = null, ref = null) {
  const items = compareSideIds(D, state, ref);
  if (!items.length) return "";
  return items
    .map(([k, v]) => `<button type="button" class="cmp-id-copy" data-copy="${esc(v)}" aria-label="${esc(`复制 ${k} ${v}`)}"><span class="cmp-id-k">${esc(k)}</span><code class="cmp-id-v num">${esc(v)}</code></button>`)
    .join("");
}

function paneHeadHTML(label, model, { dot = "", badge = "", distHTML = "", idsHTML = "", expanded = false, canExpand = true, hrSlot = true } = {}) {
  const tag = model ? `<small class="compare-model-tag">${esc(model)}</small>` : "";
  const title = expanded ? "恢复多列对比" : `单列查看${label}`;
  const expandBtn = canExpand
    ? `<button type="button" class="compare-icon-btn compare-expand" data-act="expand" aria-pressed="${expanded}" title="${esc(title)}" aria-label="${esc(title)}"><span class="ico-expand">${EXPAND_ICON}</span><span class="ico-collapse">${COLLAPSE_ICON}</span></button>`
    : "";
  return `<div class="pane-head compare-side-head">
    <div class="compare-side-top">
      <div class="compare-side-main">
        <span class="compare-side-id">${dot ? `<i class="cmp-dot" style="--dot:${dot}" aria-hidden="true"></i>` : ""}<span class="compare-side-name">${esc(label)}</span>${tag}${hrSlot ? `<span class="compare-hr-slot"></span>` : ""}${badge || ""}</span>
        <div class="compare-side-ids" aria-label="Session ID 与 Trace ID">${idsHTML}</div>
      </div>
      ${expandBtn}
    </div>
    ${distHTML ? `<div class="compare-side-dist">${distHTML}</div>` : ""}
  </div>`;
}

function sideHTML(prefix, label, ref, gap, model, withThreads = true, dot = "", canExpand = true) {
  const distHTML = gap ? "" : severityDistHTML(severityCountsFromRef(ref));
  const idsHTML = gap ? "" : compareSideIdsHTML(null, null, ref);
  const body = gap ? `<div class="empty">这一侧没有可用的评测详情</div>` : detailPaneHTML(prefix, withThreads);
  return `<section class="pane pane-out pane-sticky compare-side${gap ? " is-gap" : ""}" data-side="${prefix}" aria-label="${esc(label)}">${paneHeadHTML(label, model, { dot, distHTML, idsHTML, expanded: withThreads, canExpand, hrSlot: !gap })}${body}</section>`;
}

/* GPT 只有一段回答，没有归因 / 轨迹可挂：一列纯回答，头部保留单列切换键，正文懒加载。 */
function gptPaneHTML(label, ref, model, expanded = false, dot = "", canExpand = true) {
  const badge = ref?.has ? "" : `<span class="pill">待补</span>`;
  const body = ref?.has
    ? `<div class="empty">正在读取 GPT 回答…</div>`
    : `<div class="empty">这道题的 GPT 回答待补</div>`;
  return `<section class="pane pane-out pane-sticky compare-side compare-gpt" data-side="g" aria-label="${esc(label)}">${paneHeadHTML(label, model, { dot, badge, expanded, canExpand, hrSlot: false })}<div class="pane-scroll" id="gptscroll"><div id="gptbody">${body}</div></div></section>`;
}

function gptBodyHTML(data, verify) {
  const meta = [
    data.effort ? `${data.effort} effort` : "",
    Number.isFinite(Number(data.latency_s)) && data.latency_s != null ? `${fmt(Number(data.latency_s), 1)} s` : "",
    data.question_time ? String(data.question_time).replace("T", " ").slice(0, 16) : "",
  ].filter(Boolean);
  const sources = Array.isArray(data.sources) && data.sources.length
    ? `<div class="gpt-sources"><span class="gpt-k">来源</span>${data.sources.map((item) => `<a href="${esc(item.url)}" target="_blank" rel="noopener" title="${esc(item.title || item.url)}">${esc(item.title || item.url)}</a>`).join("")}</div>`
    : "";
  const searches = Array.isArray(data.searches) && data.searches.length
    ? `<details class="gpt-searches"><summary>检索 ${data.searches.length} 次</summary><ul>${data.searches.map((query) => `<li>${esc(query)}</li>`).join("")}</ul></details>`
    : "";
  return `${verify}
    <div class="gpt-body">
      <div class="gpt-meta">${meta.map((item) => `<span>${esc(item)}</span>`).join("")}</div>
      ${data.question ? `<p class="gpt-question">${esc(data.question)}</p>` : ""}
      <div class="gpt-answer">${md(data.answer)}</div>
      ${sources}${searches}
    </div>`;
}

async function mountGpt(host, round, pair, ref) {
  if (!host || !ref?.has) return;
  const body = $("#gptbody", host);
  try {
    const data = await getJSON(`gpt_samples/${encodeURIComponent(round.id)}/${encodeURIComponent(ref.key)}.json`);
    const idsHost = host.querySelector(".compare-side-ids");
    if (idsHost) {
      idsHost.innerHTML = compareSideIdsHTML({
        ids: { session: data?.session_id || "", trace: data?.trace_id || "" },
      }, null, ref);
    }
    if (body) body.innerHTML = gptBodyHTML(data, verifyHTML(round, pair, "g"));
    alignCompareHeads($("#cmppanes", C.root));
  } catch (err) {
    if (body) body.innerHTML = `<div class="empty">GPT 回答读取失败</div>`;
  }
}

/* One switch mirrors the two model columns. Ratio keeps the same part of both details visible
   even when their collapsed heights differ; the lock prevents the mirrored scroll from echoing. */
function wireSyncScroll() {
  const panes = $("#cmppanes", C.root);
  if (!panes) return;
  if (panes._syncCleanup) { panes._syncCleanup(); panes._syncCleanup = null; }
  if (!C.syncScroll) return;
  const scrollers = [...panes.querySelectorAll(".compare-side .pane-scroll")];
  if (scrollers.length < 2) return;
  let activeSource = null;
  let clearTimer = 0;
  let raf = 0;
  const markActive = (el) => {
    activeSource = el;
    clearTimeout(clearTimer);
    clearTimer = setTimeout(() => { activeSource = null; }, 140);
  };
  const onScroll = (event) => {
    const source = event.currentTarget;
    if (activeSource && activeSource !== source) return;
    markActive(source);
    if (raf) return;
    raf = requestAnimationFrame(() => {
      raf = 0;
      const max = source.scrollHeight - source.clientHeight;
      const ratio = max > 0 ? source.scrollTop / max : 0;
      scrollers.forEach((target) => {
        if (target !== source) {
          target.scrollTop = ratio * Math.max(0, target.scrollHeight - target.clientHeight);
        }
      });
    });
  };
  const onInteract = (event) => markActive(event.currentTarget);
  scrollers.forEach((el) => {
    el.addEventListener("wheel", onInteract, { passive: true });
    el.addEventListener("pointerdown", onInteract, { passive: true });
    el.addEventListener("touchstart", onInteract, { passive: true });
    el.addEventListener("scroll", onScroll, { passive: true });
  });
  panes._syncCleanup = () => {
    clearTimeout(clearTimer);
    if (raf) cancelAnimationFrame(raf);
    scrollers.forEach((el) => {
      el.removeEventListener("wheel", onInteract);
      el.removeEventListener("pointerdown", onInteract);
      el.removeEventListener("touchstart", onInteract);
      el.removeEventListener("scroll", onScroll);
    });
  };
}

function destroyDetails() {
  if (headSyncRO) { headSyncRO.disconnect(); headSyncRO = null; }
  C.details.forEach((detail) => {
    try { detail.destroy?.(); } catch (e) { /* already detached */ }
  });
  C.details = [];
  C.detailsBySide = new Map();
}

/* 单 trace 评测把一个会话拆成了多行；对比页拿到的 detail 往往只是其中一条 trace。
   这里按 session id 把同一会话的其它行找回来，交给详情组件重新拼成一整段会话。 */
const INDEX_ROWS = new Map();
async function sampleRows(ctx) {
  const product = ctx.product;
  if (!INDEX_ROWS.has(product)) {
    const index = await ctx.loadIndex(product);
    INDEX_ROWS.set(product, index?.products?.[product]?.rows || []);
  }
  return INDEX_ROWS.get(product);
}

export function sessionRows(rows, sid, model = "", split = "") {
  return (Array.isArray(rows) ? rows : []).filter((row) => String(row.sid || "") === String(sid || "")
    && (!model || !row.m || row.m === model)
    && (!split || !row.sp || row.sp === split));
}

async function expandSession(session, ctx, loadDetail, seed) {
  if (!session || session.rows.length !== 1) return session;
  try {
    const slug = session.rows[0].s;
    if (!seed[slug]) seed[slug] = await loadDetail(slug);
    const detail = seed[slug];
    const sid = detail?.ids?.session;
    // 一份已经聚合好的多 trace 详情就是整段会话，不需要再找兄弟行。
    const traces = Math.max(detail?.input?.traces?.length || 0, detail?.attribution?.turns?.length || 0);
    if (!sid || traces > 1) return session;
    const model = detail.model || session.m || "";
    const split = detail.split || session.sp || "";
    let sibs = null;
    if (typeof ctx.recallSlice === "function") {
      const sliced = await ctx.recallSlice(ctx.product, { mode: "session", sid, m: model, sp: split });
      if (sliced && Array.isArray(sliced.rows)) sibs = sliced.rows;
    }
    if (!sibs) {
      const rows = await sampleRows(ctx);
      sibs = sessionRows(rows, sid, model, split);
    }
    if (sibs.length <= 1) return session;
    return { ...session, sid, rows: sibs.map((row) => ({ s: row.s })) };
  } catch (err) {
    // 索引导出失败不该把对比页打空：退回单条详情，详情组件自己会给错误态。
    return session;
  }
}

async function mountDetail(host, spec) {
  const ctx = C.ctx;
  const seed = {};
  const session = spec.expand ? await expandSession(spec.session, ctx, spec.loadDetail, seed) : spec.session;
  const detail = createSampleDetail(host, ctx, {
    prefix: spec.prefix,
    product: ctx.product,
    prod: ctx.data?.products?.[ctx.product],
    sessions: [session],
    seedDetails: seed,
    loadDetail: spec.loadDetail,
    // The compared pair is one question inside a whole session; the pane title must name that
    // round, not the session's first question.
    roundQuestion: true,
    // 版本对比的详情栏用更紧凑的折叠：轨迹可收起、中间链路默认收起、最终答案可收起。
    compareFolds: spec.compareFolds === true,
    // 版本对比把标题行、chip 组和轮次标签换成一屏事实核验区（标题已在左栏列表里）。
    compareHead: spec.compareHead === true,
    headExtra: spec.headExtra || "",
    folds: spec.folds || null,
    // Cluster paths have no filter on this page; 具体数据 already owns that drill.
    onPattern: (path) => ctx.navigate({ ...SAMPLE_VIEW_RESET, view: "samples", product: ctx.product, pattern: path }),
    onRender: (D, state) => {
      const distHost = host?.querySelector?.(".compare-side-dist");
      if (distHost) distHost.innerHTML = severityDistHTML(severityCountsFromDetail(D, state));
      const hrHost = host?.querySelector?.(".compare-hr-slot");
      if (hrHost) hrHost.innerHTML = humanReadPillHTML(state);
      const idsHost = host?.querySelector?.(".compare-side-ids");
      if (idsHost) idsHost.innerHTML = compareSideIdsHTML(D, state, spec.ref);
      alignCompareHeads($("#cmppanes", C.root));
    },
  });
  C.details.push(detail);
  C.detailsBySide.set(spec.prefix, detail);
  await detail.load(session, spec.focus);
  detail.refreshThreads?.();
}

function candidateSession(round, pair, ref) {
  return {
    key: `ab:${round.id}:${ref.detail}`, rows: [{ s: String(ref.detail) }],
    sid: "", m: ref.model || "", sp: "", d: "", q: pair.q || "", uid: "", ut: "", case: "",
  };
}

/* 仅同步多列对比顶部候选标题行的高度，确保左右 P0-P4 分布条与 Trace 点评始终在同一水平线上，
   不再拉伸正文内容区制造空白。 */
let headSyncRO = null;
function alignCompareHeads(panes) {
  if (headSyncRO) { headSyncRO.disconnect(); headSyncRO = null; }
  const row = panes?.querySelector?.(".compare-side-row");
  if (!row) return;
  const sync = () => {
    const tops = $$(".compare-side-top", row);
    const heads = $$(".compare-side-head", row);
    tops.forEach((el) => { el.style.minHeight = ""; });
    heads.forEach((el) => { el.style.minHeight = ""; });
    if (row.classList.contains("is-single") || tops.length < 2) return;
    const maxTop = Math.ceil(Math.max(...tops.map((el) => el.getBoundingClientRect().height)));
    if (maxTop > 0) tops.forEach((el) => { el.style.minHeight = `${maxTop}px`; });
    const maxHead = Math.ceil(Math.max(...heads.map((el) => el.getBoundingClientRect().height)));
    if (maxHead > 0) heads.forEach((el) => { el.style.minHeight = `${maxHead}px`; });
  };
  sync();
  if (typeof ResizeObserver === "function") {
    headSyncRO = new ResizeObserver(sync);
    headSyncRO.observe(row);
  }
}

function wireBandSync() {}

async function paintSides(round, pair) {
  const panes = $("#cmppanes", C.root);
  const allColumns = roundModelColumns(round, pair);
  const allKeys = allColumns.map((col) => col.prefix);
  if (!allKeys.some((k) => C.sides[k] !== false)) {
    C.sides = Object.fromEntries(allKeys.map((k) => [k, true]));
  }
  const sidesKey = allKeys.map((k) => `${k}:${C.sides[k] !== false ? 1 : 0}`).join(",");
  const key = `${C.gen}|pair|${C.product}|${round.id}|${pair.id}|${sidesKey}`;
  if (C.sidesKey === key) return;
  C.sidesKey = key;
  destroyDetails();
  const token = ++C.token;
  const productData = C.ctx.data?.products?.[C.product];
  const columns = allColumns.filter((column) => C.sides[column.prefix] !== false);
  const canExpand = allColumns.length > 1;
  panes.classList.toggle("is-single", columns.length === 1);
  const folds = columns.length > 1;
  const modelHost = $(".compare-models", C.root);
  if (modelHost) {
    const stacked = allColumns.length === 1 || allColumns.some((col) => String(col.label || "").length > 9);
    modelHost.hidden = false;
    modelHost.dataset.cols = String(allColumns.length);
    modelHost.classList.toggle("is-stacked", stacked);
    modelHost.classList.toggle("is-single-only", allColumns.length === 1);
    if (allColumns.length === 1) {
      const only = allColumns[0];
      modelHost.innerHTML = `<div class="compare-model is-static" aria-pressed="true" title="${esc(`${only.label}${only.model ? ` · ${only.model}` : ""}`)}"><i class="cmp-dot" style="--dot:${only.dot}" aria-hidden="true"></i><span class="compare-model-label">${esc(only.label)}</span></div>`;
    } else {
      modelHost.innerHTML = allColumns.map((column) => {
        const on = C.sides[column.prefix] !== false;
        return `<button type="button" class="compare-model" data-act="side" data-side="${column.prefix}" aria-pressed="${on}" title="${esc(`${on ? "隐藏" : "显示"} ${column.label}${column.model ? ` · ${column.model}` : ""}`)}"><i class="cmp-dot" style="--dot:${column.dot}" aria-hidden="true"></i><span class="compare-model-label">${esc(column.label)}</span>${stacked ? `<span class="compare-model-state" aria-hidden="true">${on ? VERIFY_ICON : ""}</span>` : ""}</button>`;
      }).join("");
    }
  }
  const rates = columns.map((column) => predictionRate(productData, column.model));
  const hasPrediction = rates.some((rate) => rate != null);
  const caps = rates.map((rate) => `<div class="compare-cap-cell">${rate == null ? "—" : `${fmt(rate, 1)}%`}</div>`).join("");
  panes.classList.toggle("no-pred", !hasPrediction);
  panes.innerHTML = `${hasPrediction ? `<div class="compare-pred">
      <span class="compare-cap-label">预测能力</span>
      <div class="compare-cap-row" style="--cols:${columns.length}">${caps}</div>
    </div>` : ""}
    <div class="compare-side-row${columns.length === 1 ? " is-single" : ""}" style="--cols:${columns.length}">${columns.map((column) => (column.gpt
      ? gptPaneHTML(column.label, column.ref, column.model, !folds, column.dot, canExpand)
      : sideHTML(column.prefix, column.label, column.ref, column.gap, column.model, !folds, column.dot, canExpand))).join("")}</div>`;
  applyLayout();
  const jobs = [];
  const initialFolds = folds ? { traj: false, chain: false } : null;
  columns.forEach((column) => {
    if (column.gpt) {
      jobs.push(mountGpt(panes.querySelector(`[data-side="${column.prefix}"]`), round, pair, column.ref));
      return;
    }
    if (column.gap || !column.ref) return;
    jobs.push(mountDetail(panes.querySelector(`[data-side="${column.prefix}"]`), {
      prefix: column.prefix,
      ref: column.ref,
      session: candidateSession(round, pair, column.ref),
      focus: {},
      compareFolds: folds,
      compareHead: true,
      headExtra: verifyHTML(round, pair, column.prefix),
      folds: initialFolds,
      loadDetail: (ref) => getJSON(`ab_samples/${encodeURIComponent(round.id)}/${encodeURIComponent(ref)}.json`),
    }));
  });
  wireSyncScroll();
  wireBandSync(panes);
  await Promise.all(jobs);
  if (token !== C.token) return;
  alignCompareHeads(panes);
}

let abEscDoc = null;

function abStateFor(product, rounds) {
  if (!AB_STATES.has(product)) {
    AB_STATES.set(product, {
      full: false,
      round: Math.max(0, rounds.length - 1),
      metric: "",
      cell: null,
      mxRows: [],
      mxCols: [],
      mxTrail: [],
      orbit: {},
      orbitSide: "before",
      overviewOpen: "",
    });
  }
  const st = AB_STATES.get(product);
  if (!(Number(st.round) >= 0 && Number(st.round) < rounds.length)) st.round = Math.max(0, rounds.length - 1);
  return st;
}

async function mountBackDetail(backHost, ctx, payload, round, url, hasAB) {
  const pairs = Array.isArray(round?.pairs) ? round.pairs : [];
  if (!pairs.length) {
    destroyDetails();
    C.skelKey = ""; C.listKey = ""; C.sidesKey = "";
    C.round = round;
    const backBtn = hasAB
      ? `<button type="button" class="compare-back compare-to-ab" data-act="to-ab" title="返回版本对比分析" aria-label="返回版本对比分析">${CHEV_LEFT}<span>分析</span></button>`
      : `<button type="button" class="compare-back" data-act="testsets" title="返回测试集" aria-label="返回测试集">${CHEV_LEFT}</button>`;
    backHost.innerHTML = `<div class="compare-empty-head">
      ${backBtn}
      <b class="compare-top-name">${esc(roundName(round))}</b>
      <span class="compare-top-count num">${fmt(roundCount(round))} 道题目</span>
    </div><div class="bento"><div class="card" style="--span:12"><div class="empty">暂无同题详情</div></div></div>`;
    $(".compare-empty-head", backHost).addEventListener("click", (event) => {
      if (hasAB && event.target.closest("[data-act='to-ab']")) {
        ctx.navigate({ face: "ab", round: round?.id || null, pair: null });
      } else if (event.target.closest("[data-act='testsets']")) {
        ctx.navigate({ round: null, face: null, pair: null });
      }
    });
    return;
  }
  C.round = round;
  const skelKey = `${ctx.product}|${round.id}|${hasAB ? 1 : 0}`;
  if (C.skelKey !== skelKey || !backHost.querySelector(".bench-compare")) {
    destroyDetails();
    C.query = "";
    C.page = 1;
    C.verifyOnly = false;
    C.diffFilter = "";
    C.turnFilter = "";
    C.moreFiltersOpen = false;
    C.sides = defaultSidesFor(round, pairs[0] || null);
    skeleton(backHost, round, hasAB);
    C.skelKey = skelKey;
    C.listKey = "";
    C.sidesKey = "";
  }
  C.gen = payload?.generated_at || "";
  C.round = round;
  C.pairs = pairs;
  C.list = listPairs();
  let wanted = url.pair ? C.list.find((pair) => String(pair.id) === String(url.pair)) : null;
  if (url.pair && !wanted) {
    if (C.query || C.verifyOnly || C.diffFilter || C.turnFilter) {
      C.query = "";
      C.verifyOnly = false;
      C.diffFilter = "";
      C.turnFilter = "";
      $("#cmpq", backHost).value = "";
      C.list = listPairs();
      wanted = url.pair ? C.list.find((pair) => String(pair.id) === String(url.pair)) : null;
    }
  }
  if (wanted) C.page = Math.floor(C.list.indexOf(wanted) / PAGE) + 1;
  const page = pagePairs(C.list, C.page);
  C.page = page.page;
  const selected = wanted || page.rows[0] || pairs[0];
  C.pairId = selected ? selected.id : null;
  paintList(page);
  await paintSides(round, selected);
}

/* ---------------------------------------------------------------- render */
export async function render(root, ctx) {
  fullRestore = null;
  stopPickerObserver();
  document.body.classList.remove("is-ab-full");
  C.root = root;
  C.ctx = ctx;
  C.product = ctx.product;
  const payload = await loadAB(ctx);
  const rounds = Array.isArray(payload?.rounds) ? payload.rounds : [];
  const url = parseCompareURL(location.search);
  const isStandalone = document.documentElement.dataset.compare === "1";

  if (isStandalone || !rounds.length) {
    const round = url.round ? rounds.find((item) => String(item.id) === String(url.round)) : null;
    if (!round) {
      if (isStandalone) {
        root.innerHTML = `<div class="bento"><div class="card" style="--span:12"><div class="empty">缺少对比参数</div></div></div>`;
        return;
      }
      testsetPicker(root, ctx, rounds);
      return;
    }
    await mountBackDetail(root, ctx, payload, round, url, false);
    return;
  }

  const tax = ctx.data?.taxonomy || null;
  const targetFace = resolveCompareFace(location.search, { hasAB: true, isStandalone: false });
  if (targetFace === "timeline") {
    testsetPicker(root, ctx, rounds, { toAb: true, evalTypes: payload?.eval_types });
    return;
  }
  const selectedRound = url.round ? pickRound(rounds, url.round) : pickRound(rounds, null);
  const activeTrack = roundEvalType(selectedRound);
  const trackRounds = rounds.filter((r) => roundEvalType(r) === activeTrack);
  const activeRounds = trackRounds.length ? trackRounds : rounds;
  const trackPayload = { ...payload, rounds: activeRounds };
  const trackTitle = `版本对比 · ${evalTypeLabel(activeTrack, payload?.eval_types)}`;
  const abState = abStateFor(`${ctx.product}:${activeTrack}`, activeRounds);
  if (url.round) {
    const preIdx = activeRounds.findIndex((r) => String(r.id) === String(url.round));
    if (preIdx >= 0) abState.round = preIdx;
  }
  const stageKey = `${ctx.product}|${activeTrack}|${payload?.generated_at || ""}`;
  let stage = root.querySelector("#cmpStage");

  if (!stage || stage.dataset.cmpKey !== stageKey) {
    root._cmpAbApi?.destroy?.();
    destroyDetails();
    C.skelKey = ""; C.listKey = ""; C.sidesKey = "";
    root.innerHTML = `<div class="cmp-stage" id="cmpStage" data-cmp-key="${esc(stageKey)}" data-face="ab">
      <div class="cmp-face cmp-front" id="cmpFront">
        <article class="card cmp-ab-card" id="cmpAbCard">
          <div class="cmp-ab-inner">
            <header class="card-head ab-card-head">
              <button type="button" class="compare-back compare-to-tl" id="cmpBackTl" title="返回时间轴" aria-label="返回时间轴">${CHEV_LEFT}<span>时间轴</span></button>
              <h2>${esc(trackTitle)}</h2>
              <div class="ab-rounds" id="abRounds" role="group" aria-label="AB 测试期次"></div>
              <div class="ab-head-actions">
                <div class="seg cmp-face-seg" id="cmpFaceSeg" role="group" aria-label="版本对比模式">
                  <span class="seg-knob" aria-hidden="true"></span>
                  <button type="button" data-value="ab" aria-pressed="true">对比分析</button>
                  <button type="button" data-value="detail" aria-pressed="false">具体数据</button>
                </div>
                <button type="button" class="icon-btn ab-full" id="abFull" aria-pressed="false" aria-label="全屏查看对比分析" title="全屏">
                  <svg class="i-abfull-open" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M6 2.5H2.5V6M10 2.5h3.5V6M6 13.5H2.5V10M10 13.5h3.5V10" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>
                  <svg class="i-abfull-close" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M2.5 6H6V2.5M13.5 6H10V2.5M2.5 10H6v3.5M13.5 10H10v3.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>
                </button>
              </div>
            </header>
            <div class="ab-body" id="abBody"></div>
          </div>
        </article>
      </div>
      <div class="cmp-face cmp-back" id="cmpBack" hidden></div>
    </div>`;

    stage = $("#cmpStage", root);
    const frontEl = $("#cmpFront", stage);
    const backEl = $("#cmpBack", stage);
    const abCard = $("#cmpAbCard", stage);
    const abBody = $("#abBody", stage);
    const roundsHost = $("#abRounds", stage);
    const abFullBtn = $("#abFull", stage);
    const faceSegEl = $("#cmpFaceSeg", stage);
    const backTlBtn = $("#cmpBackTl", stage);

    backTlBtn?.addEventListener("click", () => {
      hideTip();
      if (abCard.classList.contains("is-full")) setAbFull(false, false);
      C.ctx?.navigate({ round: null, face: null, pair: null });
    });

    const setAbFull = (on, animate = true) => {
      const had = abCard.classList.contains("is-full");
      abState.full = on;
      if (had === on) return;
      const first = animate && !REDUCED ? abCard.getBoundingClientRect() : null;
      abCard.classList.toggle("is-full", on);
      document.body.classList.toggle("is-ab-full", on);
      abFullBtn?.setAttribute("aria-pressed", String(on));
      if (abFullBtn) abFullBtn.title = on ? "退出全屏" : "全屏";
      if (!first) return;
      const last = abCard.getBoundingClientRect();
      abCard.animate([
        { transform: `translate(${first.left - last.left}px, ${first.top - last.top}px) scale(${first.width / Math.max(1, last.width)}, ${first.height / Math.max(1, last.height)})`, transformOrigin: "0 0" },
        { transform: "none" },
      ], { duration: 340, easing: "cubic-bezier(0.16, 1, 0.3, 1)" });
    };
    abFullBtn?.addEventListener("click", () => setAbFull(!abCard.classList.contains("is-full")));

    if (abEscDoc) document.removeEventListener("keydown", abEscDoc);
    abEscDoc = (e) => {
      if (e.key !== "Escape" || !abCard.isConnected || !abCard.classList.contains("is-full")) return;
      if (abCard.querySelector(".mxt-sample-layout.is-open")) return;
      setAbFull(false);
    };
    document.addEventListener("keydown", abEscDoc);

    const openDetailPatch = (patch = {}) => {
      if (abCard.classList.contains("is-full")) setAbFull(false, false);
      const activeRound = activeRounds[abState.round];
      const nextRound = patch.round || activeRound?.id || null;
      C.ctx?.navigate({ face: "detail", round: nextRound, pair: patch.pair ?? null });
    };

    const faceSeg = faceSegEl
      ? segmented(faceSegEl, (v) => {
          if (v === "detail") openDetailPatch({});
          else C.ctx?.navigate({ face: "ab", round: activeRounds[abState.round]?.id || null, pair: null });
        })
      : null;
    root._cmpFaceSeg = faceSeg;

    const prodObj = ctx.data?.products?.[ctx.product] || { id: ctx.product, unified: false };
    const abApi = mountAB(abBody, trackPayload, abState, tax, prodObj, {
      roundsHost,
      onRoundChange: (nextRound) => {
        if (nextRound?.id && C.ctx) C.ctx.navigate({ round: nextRound.id, face: "ab", pair: null }, { replace: true });
      },
      openCompare: openDetailPatch,
      mountCellTrend: (plot, spec) => mountABCellTrend(plot, spec, C.ctx, openDetailPatch),
    });
    root._cmpAbApi = abApi;
    if (abState.full && targetFace === "ab") setAbFull(true, false);

    let flipBusy = false;
    root._cmpFlipTo = async (nextFace, animate = true) => {
      const curFace = stage.dataset.face || "ab";
      faceSeg?.set(nextFace, { silent: true });
      if (curFace === nextFace) return;
      if (nextFace === "detail" && abCard.classList.contains("is-full")) setAbFull(false, false);
      const fromEl = curFace === "ab" ? frontEl : backEl;
      const toEl = nextFace === "ab" ? frontEl : backEl;
      const sign = nextFace === "detail" ? 1 : -1;

      if (!animate || REDUCED || flipBusy || !stage.animate) {
        fromEl.hidden = true;
        toEl.hidden = false;
        stage.dataset.face = nextFace;
        if (nextFace === "ab") root._cmpAbApi?.fit?.();
        return;
      }

      flipBusy = true;
      stage.classList.add("is-flipping");
      try {
        const out = fromEl.animate(
          [
            { transform: "perspective(2000px) rotateY(0deg) scale(1)", opacity: 1 },
            { transform: `perspective(2000px) rotateY(${-6 * sign}deg) scale(0.988)`, opacity: 0 },
          ],
          { duration: 180, easing: "cubic-bezier(0.45, 0, 0.1, 1)", fill: "forwards" },
        );
        await out.finished.catch(() => {});
        out.cancel();
        fromEl.hidden = true;
        toEl.hidden = false;
        stage.dataset.face = nextFace;
        if (nextFace === "ab") root._cmpAbApi?.fit?.();
        const enter = toEl.animate(
          [
            { transform: `perspective(2000px) rotateY(${6 * sign}deg) scale(0.988)`, opacity: 0 },
            { transform: "perspective(2000px) rotateY(0deg) scale(1)", opacity: 1 },
          ],
          { duration: 320, easing: "cubic-bezier(0.25, 0.8, 0.25, 1)", fill: "forwards" },
        );
        await enter.finished.catch(() => {});
        enter.cancel();
      } finally {
        flipBusy = false;
        stage.classList.remove("is-flipping");
      }
    };
  }

  const frontEl = $("#cmpFront", stage);
  const backEl = $("#cmpBack", stage);
  if (targetFace === "detail") {
    const activeAbRound = activeRounds[abState.round];
    const round = url.round ? pickRound(activeRounds, url.round) : (activeAbRound || pickRound(activeRounds, null));
    const roundIdx = activeRounds.findIndex((r) => String(r.id) === String(round?.id));
    if (roundIdx >= 0 && roundIdx !== abState.round) {
      root._cmpAbApi?.setRound?.(roundIdx);
    }
    const detailJob = mountBackDetail(backEl, ctx, trackPayload, round, url, true);
    const shouldAnimate = (stage.dataset.face || "ab") !== "detail";
    await Promise.all([root._cmpFlipTo("detail", shouldAnimate), detailJob]);
  } else {
    root._cmpFaceSeg?.set("ab", { silent: true });
    await root._cmpFlipTo("ab", (stage.dataset.face || "ab") !== "ab");
    if (url.round) {
      const ri = activeRounds.findIndex((r) => String(r.id) === String(url.round));
      if (ri >= 0 && ri !== abState.round) root._cmpAbApi?.setRound?.(ri);
    }
    frontEl.hidden = false;
  }
}
