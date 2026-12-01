/* AB Test: one fixed question set before / after a release, plus post-release real-user
   online validation. The outer step answers whether the fixed-set problems moved; the next
   step keeps the normal cluster-matrix interaction (scene × cluster drill, cell trend).

   The three sides are deliberately not one denominator:
   - before / after are the same fixed targets and can be subtracted;
   - online is a different real-user population and is never subtracted from the fixed set.
   The matrix reads 同题变化 (fixed set alone), 发版前, 发版后同题 or 发版后线上, matching the
   orbit tree's release side.  State lives in data.js's u.ab so an in-place dashboard refresh
   returns to the same round, summary / matrix step, metric and selected cell. */
import { bindTips, compact, esc, fmt, hideTip, pct, REDUCED, segmented } from "./core.js";
import { patternOf } from "./taxonomy.js";
import { sunburst } from "./sunburst.js";
import { createKlineChart } from "./kline_chart.js";
import { trendSampleFrame, abTrendSampleRefs, abLeafRefs } from "./trend_samples.js";

const SIDES = ["before", "after"];
const FALLBACK_SIDE_LABEL = { before: "优化前", after: "优化后" };

export function configuredSides(rnd) {
  if (Array.isArray(rnd?.eval_candidates) && rnd.eval_candidates.length) {
    return rnd.eval_candidates.map((c, idx) => {
      const key = String(c.key || (idx === 0 ? "before" : idx === 1 ? "after" : `cand_${c.idx ?? idx + 1}`));
      return {
        key,
        label: String(c.label || c.description || FALLBACK_SIDE_LABEL[key] || `模型 ${idx + 1}`),
        is_baseline: Boolean(c.is_baseline) || idx === 0,
        ready: Boolean(rnd.sides?.[key]) || Boolean(c.ready),
      };
    });
  }
  if (Array.isArray(rnd?.candidates)) {
    const evalCands = rnd.candidates.filter((c) => c && c.source_mode !== "answer_only");
    if (evalCands.length) {
      const ordered = evalCands.slice().sort((a, b) => (a.is_baseline ? 0 : 1) - (b.is_baseline ? 0 : 1) || Number(a.idx || 0) - Number(b.idx || 0));
      return ordered.map((c, idx) => {
        const key = idx === 0 ? "before" : idx === 1 ? "after" : (String(c.key || "").trim() || `cand_${c.idx ?? idx + 1}`);
        const fallback = idx === 0 ? (rnd.before_label || FALLBACK_SIDE_LABEL.before) : idx === 1 ? (rnd.after_label || FALLBACK_SIDE_LABEL.after) : `模型 ${idx + 1}`;
        return {
          key,
          label: String((idx === 0 ? rnd.before_label : idx === 1 ? rnd.after_label : "") || c.description || fallback),
          is_baseline: Boolean(c.is_baseline) || idx === 0,
          ready: Boolean(rnd.sides?.[key]),
        };
      });
    }
  }
  return SIDES.map((key, idx) => ({
    key,
    label: String((key === "before" ? rnd?.before_label : rnd?.after_label) || FALLBACK_SIDE_LABEL[key]),
    is_baseline: idx === 0,
    ready: Boolean(rnd?.sides?.[key]),
  }));
}

export const isSingleModelRound = (rnd) => configuredSides(rnd).length === 1;

const sideLabel = (rnd, side) => {
  const hit = configuredSides(rnd).find((c) => c.key === side);
  if (hit?.label) return hit.label;
  return (side === "before" ? rnd?.before_label : side === "after" ? rnd?.after_label : "")
    || FALLBACK_SIDE_LABEL[side]
    || String(side || "");
};
const METRICS = [["paired", "同题变化"]];
const METRIC_LABEL = { paired: "同题变化", before: "优化前", after: "优化后" };
const TREND_LABEL = METRIC_LABEL;
const TREE_LABEL = { before: "优化前", after: "优化后" };
const NO_SCENE = "未接入分类体系";
const metricLabel = (key) => METRIC_LABEL[key] || "";
// The round may test one model or both; the page only needs the three pre-defined tags.
const MODEL_BADGE = { expert: "expert", fast: "fast", both: "fast+expert" };
const modelBadge = (rnd) => {
  const models = new Set((Array.isArray(rnd.models) ? rnd.models : []).map((m) => String(m || "").toLowerCase()));
  const fast = models.has("fast");
  const expert = models.has("expert");
  if (fast && expert) return MODEL_BADGE.both;
  if (expert) return MODEL_BADGE.expert;
  if (fast) return MODEL_BADGE.fast;
  return "";
};
const DASH = "—";
const num = (v) => Number(v) || 0;
const signed = (v) => (v > 0 ? `+${fmt(v)}` : v < 0 ? `−${fmt(-v)}` : "0");
const sumOf = (list) => list.reduce((s, v) => s + num(v), 0);
const pathRelated = (a, b) => a === b || String(a).startsWith(`${b}.`) || String(b).startsWith(`${a}.`);
const SIDE_TONE = { before: "var(--t2)", after: "var(--accent)" };
const sideTone = (side, idx = 0) => SIDE_TONE[side] || (idx === 0 ? "var(--t2)" : "var(--accent)");
/* The overview is three cards sharing one row: the release tree, the paired change with its four
   flows, and the ranked movers.  Any card can take the row while the other two fold, borrowing
   the bento push-pull: measure, switch the layout, play every card from its old box. */
const OVERVIEW_CARDS = ["orbit", "change", "ranks"];
const PUSH_ICON = `<svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M2.5 8h3.2M2.5 8 5.1 5.4M2.5 8 5.1 10.6M13.5 8H10.3M13.5 8l-2.6-2.6M13.5 8l-2.6 2.6" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
// An open card folds back with the same left-pointing arrow every 收起 uses.
const BACK_ICON = `<svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M10 3.5 5.5 8l4.5 4.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
const FILTER_ICON = `<svg class="ab-round-ico" viewBox="0 0 16 16" width="14" height="14" fill="none" aria-hidden="true"><path d="M2.5 4h11M4.5 8h7M6.5 12h3" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>`;
const CHEV_DOWN_ICON = `<svg class="ab-round-chev" viewBox="0 0 16 16" width="14" height="14" fill="none" aria-hidden="true"><path d="M4.25 6.25 8 10l3.75-3.75" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
const CHECK_ICON = `<svg viewBox="0 0 16 16" width="14" height="14" fill="none" aria-hidden="true"><path d="M3.5 8.5 6.5 11.5 12.5 4.5" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
const SEARCH_ICON = `<svg class="ab-round-search-ico" viewBox="0 0 16 16" width="14" height="14" fill="none" aria-hidden="true"><circle cx="7.2" cy="7.2" r="4.4" stroke="currentColor" stroke-width="1.4"/><path d="m10.5 10.5 2.8 2.8" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>`;

const sideReady = (rnd, side) => Boolean(side && rnd?.sides && rnd.sides[side]);
const defaultCompareSide = (rnd) => {
  const others = configuredSides(rnd).slice(1);
  if (!others.length) return "";
  return (others.find((c) => sideReady(rnd, c.key)) || others[0]).key;
};
const metricReady = (rnd, metric, targetSide = "after") => metric === "paired"
  ? (!isSingleModelRound(rnd) && sideReady(rnd, "before") && sideReady(rnd, targetSide || "after"))
  : sideReady(rnd, metric);
const defaultMetric = (rnd, targetSide = "") => {
  if (isSingleModelRound(rnd)) return "before";
  const tgt = targetSide || defaultCompareSide(rnd) || "after";
  return sideReady(rnd, "before") && sideReady(rnd, tgt) ? "paired" : "before";
};
const roundLabel = (rnd, i) => rnd.label || rnd.release_label || `第 ${i + 1} 期`;
const roundDate = (rnd) => rnd.released_at || (rnd.dates || [])[1] || null;

/* The AB cell trend is a K-line like every other trend: one candle per release round on its
   release date. 同题变化 opens at the before-release count and closes at the after-release count of
   the same questions, so the candle colour reads better / worse at a glance; a single-side reading
   opens at the previous round's value. Volume is the round's fixed question set; every round's
   release is a vertical line. Rounds without a date cannot sit on a date axis and are left out. */
export function abTrendKline(rounds, values, metric, label) {
  const picks = new Map();
  const candles = [];
  let previous = null;
  rounds.forEach((rnd, i) => {
    const date = roundDate(rnd);
    const v = values[i];
    if (!date || !v) return;
    const paired = metric === "paired";
    const open = paired ? v.before : (previous ?? v[metric]);
    const close = paired ? v.after : v[metric];
    if (open == null || close == null) return;
    previous = close;
    candles.push({
      time: date, open, close, high: Math.max(open, close), low: Math.min(open, close),
      volume: Number(rnd.targets) || 0, from: date, to: date, label: v.label,
    });
    picks.set(date, { round: rnd, sides: paired ? ["before", "after"] : [metric] });
  });
  const spec = {
    candles, period: "day", height: 260, compact: false,
    releases: rounds.map((rnd, i) => ({ date: roundDate(rnd), label: roundLabel(rnd, i) })).filter((r) => r.date),
    openLabel: metric === "paired" ? "发版前" : "上一轮", closeLabel: metric === "paired" ? "发版后同题" : label,
    volumeName: "固定题", volumeLabel: "固定题", emptyText: "该格没有带发版日期的轮次",
    tipTime: (candle) => `${candle.label} · ${candle.time}`,
  };
  return { spec, picks };
}

/* The comparison records live in one compact filterable selector in the card head, so any
   number of releases / eval rounds stays quiet and scannable instead of tiling across the bar. */
export function abRoundsHTML(rounds, active) {
  const list = Array.isArray(rounds) ? rounds : [];
  if (!list.length) return "";
  const activeIdx = active >= 0 && active < list.length ? Number(active) : list.length - 1;
  const cur = list[activeIdx];
  const curLabel = roundLabel(cur, activeIdx);
  const curBadge = modelBadge(cur);
  const curTip = cur.title && cur.title !== curLabel ? cur.title : curLabel;
  const distinctModels = [...new Set(list.map((r) => modelBadge(r)).filter(Boolean))];
  const modelFilterHTML = distinctModels.length >= 2
    ? `<div class="ab-round-mfilters" role="group" aria-label="按模型筛选">
        <button type="button" class="ab-round-mf" data-act="round-model" data-model="" aria-pressed="true">全部</button>
        ${distinctModels.map((m) => `<button type="button" class="ab-round-mf" data-act="round-model" data-model="${esc(m)}" aria-pressed="false">${esc(m)}</button>`).join("")}
      </div>`
    : "";
  const order = list.map((_, i) => i).reverse();
  const optionsHTML = order.map((i) => {
    const r = list[i];
    const badge = modelBadge(r);
    const label = roundLabel(r, i);
    const tip = r.title && r.title !== label ? r.title : label;
    const date = String(roundDate(r) || "").slice(0, 10);
    const qCount = Number(r?.common?.total) || (Array.isArray(r?.pairs) ? r.pairs.length : 0) || Number(r?.targets) || 0;
    const subParts = [date, qCount ? `${fmt(qCount)} 题` : ""].filter(Boolean);
    const searchText = [label, r.title || "", date, badge].filter(Boolean).join(" ").toLowerCase();
    const isSel = i === activeIdx;
    return `<button type="button" class="ab-round ab-round-opt" data-act="round" data-i="${i}" data-model="${esc(badge)}" data-search="${esc(searchText)}" role="option" aria-pressed="${isSel}" aria-selected="${isSel}" title="${esc(tip)}${badge ? ` · ${badge}` : ""}">
      <span class="ab-round-check" aria-hidden="true">${isSel ? CHECK_ICON : ""}</span>
      <span class="ab-round-main">
        <b class="ab-round-name">${esc(label)}</b>
        ${subParts.length ? `<span class="ab-round-sub num">${esc(subParts.join(" · "))}</span>` : ""}
      </span>
      <span class="ab-round-end">
        ${r?.in_progress ? `<span class="ab-round-live">评测中</span>` : ""}
        ${badge ? `<small class="ab-model">${esc(badge)}</small>` : ""}
      </span>
    </button>`;
  }).join("");
  const multi = list.length > 1;
  return `<div class="ab-round-picker" data-count="${list.length}">
    <button type="button" class="ab-round-trigger" data-act="round-menu" aria-haspopup="listbox" aria-expanded="false" aria-label="筛选期次：${esc(curLabel)}">
      ${FILTER_ICON}
      <b class="ab-round-cur">${esc(curLabel)}</b>
      ${curBadge ? `<small class="ab-model">${esc(curBadge)}</small>` : ""}
      ${multi ? `<span class="ab-round-total num">${list.length} 期</span>` : ""}
      ${CHEV_DOWN_ICON}
    </button>
    <div class="ab-round-menu" role="dialog" aria-label="筛选评测期次" hidden>
      ${multi ? `<div class="ab-round-menu-top">
        <label class="ab-round-search-wrap">
          ${SEARCH_ICON}
          <input type="search" class="ab-round-search" data-round-search placeholder="筛选期次或日期" autocomplete="off" aria-label="筛选期次">
        </label>
        ${modelFilterHTML}
      </div>` : ""}
      <div class="ab-round-list" role="listbox" aria-label="可选期次">
        ${optionsHTML}
        <div class="ab-round-empty" hidden>没有匹配的期次</div>
      </div>
    </div>
  </div>`;
}

/* 三批问题数量收成一行读数：变化构成的卡头不再重复画一组柱子，每一批只留问题数与其体量。
   基线与复测之间仍是一条发丝红虚线，线上真实是另一批人，不参与相减。 */
export function abComparisonHTML(rnd, activeSide = "") {
  return `<div class="ab-batches" role="group" aria-label="双侧问题数量">${SIDES.map((side) => {
    const label = sideLabel(rnd, side);
    const result = rnd.sides?.[side];
    const n = result ? num(result.hits) : null;
    const traces = result?.traces == null ? DASH : fmt(result.traces);
    const problemTraces = result?.problem_traces;
    const aria = result
      ? `${label}：同题交集 ${traces} 条 Trace，其中 ${problemTraces == null ? DASH : fmt(problemTraces)} 条有问题；共 ${fmt(n)} 个问题`
      : `${label}暂无数据`;
    const active = Boolean(result && activeSide === side);
    return `<button type="button" class="ab-batch is-${side}${result ? "" : " is-missing"}" data-act="abbatch" data-side="${side}" data-tip="ab-batch:${side}" aria-pressed="${active}" aria-label="${esc(aria)}"${result ? "" : " disabled"}>
      <span>${esc(label)}</span>
      <b class="num">${n == null ? DASH : fmt(n)}</b>
    </button>`;
  }).join("")}</div>`;
}

function crossFor(rnd, side) {
  if (!sideReady(rnd, side)) return null;
  const source = rnd.matrix && rnd.matrix[side];
  if (Array.isArray(source)) return source;
  // sides says the batch exists but its matrix has not been rebuilt yet: do not fall back to
  // leaves for after/online, or an empty batch would read as "everything improved".
  if (Array.isArray(rnd.leaves) && side !== "before") return null;
  // Compatibility with schema 1: matrix files can be rebuilt before the browser cache rolls.
  const leaves = Array.isArray(rnd.leaves) ? rnd.leaves : [];
  const pats = leaves.map((leaf) => [leaf.id, leaf[side]]).filter(([, n]) => n != null && num(n) > 0);
  return pats.length ? [[NO_SCENE, "", pats]] : [];
}

function allCross(rnd, targetSide = "after") {
  const keys = isSingleModelRound(rnd)
    ? ["before"]
    : [...new Set(["before", targetSide || "after"])];
  return keys.flatMap((side) => crossFor(rnd, side) || []);
}

export function metricValue(cell, metric, rnd, targetSide = "after") {
  if (metric === "before") return sideReady(rnd, "before") ? num(cell.before) : null;
  if (metric === "paired") return sideReady(rnd, targetSide) && sideReady(rnd, "before") ? num(cell.after) - num(cell.before) : null;
  if (metric === "after") return sideReady(rnd, targetSide) ? num(cell.after) : null;
  return sideReady(rnd, metric) ? num(cell[metric] ?? cell.before) : null;
}

/* The tooltip explains the number printed in the cell; 同题变化 still reads the fixed set alone. */
export function metricTip(cell, metric, rnd, targetSide = "after") {
  if (metric === "paired") {
    const value = metricValue(cell, "paired", rnd, targetSide);
    return {
      value: value == null ? `同题变化 ${DASH}` : `同题变化 ${signed(value)}`,
      note: `${sideLabel(rnd, "before")} ${fmt(cell.before)} → ${sideLabel(rnd, targetSide)} ${fmt(cell.after)}`,
    };
  }
  return { value: `${sideLabel(rnd, metric) || metricLabel(metric)} ${fmt(cell[metric])}`, note: "" };
}

function sceneMatches(node, task, sub) {
  return node.group ? (node.tasks || []).includes(task) : node.sub ? node.task === task && node.sub === sub : !node.task || node.task === task;
}

function sceneTree(cross) {
  const tasks = new Map();
  cross.forEach(([task, sub, pats]) => {
    const name = task || NO_SCENE;
    const n = sumOf(pats.map((x) => x[1]));
    let t = tasks.get(name);
    if (!t) tasks.set(name, (t = { name, task: name, n: 0, sessions: 0, tasks: [name], subs: new Map() }));
    t.n += n;
    t.sessions += 1;
    if (sub) {
      let s = t.subs.get(sub);
      if (!s) t.subs.set(sub, (s = { name: sub, task: name, sub, n: 0, sessions: 0 }));
      s.n += n;
      s.sessions += 1;
    }
  });
  return [...tasks.values()]
    .sort((a, b) => b.n - a.n || a.name.localeCompare(b.name))
    .map((t) => {
      const subs = [...t.subs.values()].sort((a, b) => b.n - a.n || a.name.localeCompare(b.name));
      return {
        name: t.name, task: t.task, n: t.n, sessions: t.sessions, tasks: t.tasks,
        children: subs.length ? subs.map((s) => ({ name: s.name, task: s.task, sub: s.sub, n: s.n, sessions: s.sessions, children: [] })) : [],
      };
    });
}

function capScenes(nodes) {
  if (nodes.length <= 12) return nodes;
  const rest = nodes.slice(10);
  return [
    ...nodes.slice(0, 10),
    { name: "其他场景", group: true, n: sumOf(rest.map((x) => x.n)), sessions: sumOf(rest.map((x) => x.sessions)),
      tasks: rest.flatMap((x) => x.tasks || [x.task]), children: rest },
  ];
}

function clusterTree(cross, tax, names) {
  const root = { name: "全部", children: [] };
  const byId = new Map();
  const add = (parent, id, depth) => {
    const key = parent === root ? id : `${parent.prefix}.${id}`;
    let node = byId.get(key);
    if (!node) {
      const stage = depth === 1 ? (tax.stages || []).find((x) => x.id === id) : null;
      const mech = depth === 2 ? (tax.mechanisms || []).find((x) => x.id === id) : null;
      const pattern = depth >= 3 ? patternOf(tax, key) : null;
      node = { name: (stage && stage.name) || (mech && mech.name) || (pattern && pattern.name) || names.get(key) || id,
        id, prefix: key, pat: key, children: [] };
      byId.set(key, node);
      parent.children.push(node);
    }
    return node;
  };
  cross.forEach(([, , pats]) => pats.forEach(([path]) => {
    let parent = root;
    String(path).split(".").forEach((part, i) => { parent = add(parent, part, i + 1); });
  }));
  const order = (id) => String(id).split(".").map((p) => Number(p.replace(/\D/g, "")) || 0);
  const sort = (node) => {
    node.children.sort((a, b) => {
      const x = order(a.prefix), y = order(b.prefix);
      for (let i = 0; i < Math.max(x.length, y.length); i += 1) {
        const d = (x[i] || 0) - (y[i] || 0);
        if (d) return d;
      }
      return a.name.localeCompare(b.name);
    });
    node.children.forEach(sort);
  };
  sort(root);
  return root;
}

function matrixViewAb(rnd, rows, cols, metric, targetSide = "after") {
  const cells = rows.map(() => cols.map(() => ({ before: 0, after: 0, pats: new Map() })));
  const traces = { before: rows.map(() => 0), after: rows.map(() => 0) };
  const addPaths = (ri, side, paths) => {
    (paths || []).forEach((pid) => {
      const ci = cols.findIndex((c) => pid === c.prefix || String(pid).startsWith(`${c.prefix}.`));
      if (ci < 0) return;
      const cell = cells[ri][ci];
      cell[side] += 1;
      cell.pats.set(pid, (cell.pats.get(pid) || 0) + 1);
    });
  };
  const customTarget = targetSide && targetSide !== "after";
  const common = !customTarget && Array.isArray(rnd.common?.rows) ? rnd.common.rows : null;
  if (common && common.length) {
    common.forEach(([task, sub, beforePaths, afterPaths]) => {
      const ri = rows.findIndex((r) => sceneMatches(r, task || NO_SCENE, sub || ""));
      if (ri < 0) return;
      traces.before[ri] += 1;
      traces.after[ri] += 1;
      if (metric === "paired" || metric === "before") addPaths(ri, "before", beforePaths);
      if (metric === "paired" || metric === "after") addPaths(ri, "after", afterPaths);
    });
  } else if (metric === "paired" && customTarget && Array.isArray(rnd.pairs) && rnd.pairs.length) {
    rnd.pairs.forEach((pair) => {
      const ri = rows.findIndex((r) => sceneMatches(r, pair.scene || NO_SCENE, pair.sub || ""));
      if (ri < 0) return;
      const models = Array.isArray(pair.models) ? pair.models : [];
      const bRef = models.find((m) => m.key === "before") || pair.before;
      const tRef = models.find((m) => m.key === targetSide);
      if (!bRef || !tRef || bRef.n == null || tRef.n == null) return;
      traces.before[ri] += 1;
      traces.after[ri] += 1;
      addPaths(ri, "before", bRef.paths);
      addPaths(ri, "after", tRef.paths);
    });
  } else if (metric === "paired") {
    // Old payloads without `common`: recall list is the only paired source available.
    const pairs = Array.isArray(rnd.pairs) ? rnd.pairs : [];
    pairs.forEach((pair) => {
      const ri = rows.findIndex((r) => sceneMatches(r, pair.scene || NO_SCENE, pair.sub || ""));
      if (ri < 0) return;
      ["before", "after"].forEach((side) => {
        const ref = pair[side];
        if (!ref) return;
        traces[side][ri] += 1;
        addPaths(ri, side, ref.paths);
      });
    });
  } else {
    const activeSides = isSingleModelRound(rnd) ? [["before", "before"]] : [["before", "before"], [targetSide || "after", "after"]];
    activeSides.forEach(([srcSide, slot]) => {
      const cross = crossFor(rnd, srcSide);
      if (!cross) return;
      cross.forEach(([task, sub, pats, sceneTraces]) => {
        const ri = rows.findIndex((r) => sceneMatches(r, task || NO_SCENE, sub || ""));
        if (ri < 0) return;
        traces[slot][ri] += num(sceneTraces);
        pats.forEach(([pid, n]) => {
          const ci = cols.findIndex((c) => pid === c.prefix || String(pid).startsWith(`${c.prefix}.`));
          if (ci < 0) return;
          const cell = cells[ri][ci];
          cell[slot] += num(n);
          cell.pats.set(pid, (cell.pats.get(pid) || 0) + num(n));
        });
      });
    });
  }
  cells.forEach((row) => row.forEach((cell) => { cell.n = metricValue(cell, metric, rnd, targetSide); }));
  return { rows, cols, cells, traces };
}

const ratioText = (delta, base) => (base
  ? `${fmt(Math.abs((100 * delta) / base), 1)}%`
  : DASH);

/* 同题变化 reads one cell as four numbers: 发版前问题数 → 发版后问题数, the net move and its rate. */
function changeCellData(before, after) {
  const b = num(before), a = num(after), d = a - b;
  // 数字本身居中，正负号和百分号挂在数字外侧，不参与列宽/中心计算。
  const sign = d > 0 ? "+" : d < 0 ? "−" : "";
  const rate = ratioText(d, b);
  const pctNum = b ? Math.abs((100 * d) / b) : null;
  // 比例也遵守 K/M/B 缩写，避免 1,000.0% 把 104px 的格子撑出边界。
  const rateText = pctNum == null ? rate
    : pctNum >= 1000 ? `${compact(pctNum)}%`
      : pctNum >= 10 ? `${fmt(pctNum, 0)}%`
        : `${fmt(pctNum, 1)}%`;
  return `<span class="cell-data is-change"><span class="cell-pair"><b class="is-from">${compact(b)}</b><i class="cell-arrow" aria-hidden="true">→</i><b class="is-to">${compact(a)}</b></span><span class="cell-delta"><b class="cell-delta-num"><span class="cell-sign">${sign}</span>${compact(Math.abs(d))}</b><i class="cell-dot" aria-hidden="true">·</i><span class="cell-ratio">${rateText}</span></span></span>`;
}
function countCellData(v, den) {
  return `<span class="cell-data"><span class="cell-main"><b>${fmt(v)}</b></span><span class="cell-pct">${pct(v, den, 1)}</span></span>`;
}

function matrixTableAb(view, rnd, metric, selected, targetSide = "after") {
  const { rows, cols, cells, traces } = view;
  if (!rows.length || !cols.length) return `<div class="empty">暂无聚类矩阵数据</div>`;
  const change = metric === "paired";
  const side = change ? null : metric;
  const rowDen = (ri) => (side && traces?.[side] ? traces[side][ri] || 0 : 0);
  const grandDen = sumOf(rows.map((_, ri) => rowDen(ri)));
  // The totals are the same readout as the cells: same semantic tone classes, same heat ramp.
  const toneOf = (v) => change && v != null ? (v < 0 ? " is-better" : v > 0 ? " is-worse" : " is-zero") : "";
  const maxDelta = Math.max(1, ...cells.flatMap((row) => row.map((x) => (x.n == null ? 0 : Math.abs(x.n)))));
  const maxCount = Math.max(1, ...cells.flatMap((row) => row.map((x) => num(x[side]))));
  const heatDelta = (v) => (0.08 + 0.62 * Math.sqrt(Math.min(1, Math.abs(v) / maxDelta))).toFixed(3);
  // 发版前 / 发版后同题 / 线上真实 和外部矩阵用同一条热力坡道。
  const heatCount = (v) => (0.08 + 0.72 * Math.sqrt(Math.min(1, v / maxCount))).toFixed(3);
  const rowBefore = rows.map((_, ri) => sumOf(cells[ri].map((x) => num(x.before))));
  const rowAfter = rows.map((_, ri) => sumOf(cells[ri].map((x) => num(x.after))));
  const rowCount = rows.map((_, ri) => sumOf(cells[ri].map((x) => num(x[side]))));
  const heads = cols.map((c, ci) => {
    const title = `${c.prefix ? `${c.prefix} · ` : ""}${c.name}`;
    const label = `<span class="mx-lab">${esc(c.name)}</span>`;
    return c.children?.length
      ? `<button type="button" class="mh" data-act="abcol" data-ci="${ci}" title="${esc(title)}" aria-label="下钻 ${esc(c.name)}">${label}<i class="mx-caret" aria-hidden="true"></i></button>`
      : `<span class="mh" title="${esc(title)}">${label}</span>`;
  }).join("");
  // 发版前矩阵 / 发版后矩阵 / 同题变化矩阵共用「发版前已评测 ∩ 发版后已重测」这一个交集；
  // 场景 volume 是这个交集里的 Trace 数（含无问题 Trace），问题数只影响格子。
  const sharedRows = Array.isArray(rnd.common?.scenes) ? rnd.common.scenes : null;
  const fixedCount = (row) => sharedRows
    ? sharedRows.reduce((n, [task, sub, count]) => n + (sceneMatches(row, task || NO_SCENE, sub || "") ? num(count) : 0), 0)
    : (Array.isArray(rnd.pairs)
      ? rnd.pairs.reduce((n, pair) => n + (sceneMatches(row, pair.scene || NO_SCENE, pair.sub || "") ? 1 : 0), 0)
      : null);
  let rowLabels = "", gridCells = "", tots = "";
  rows.forEach((r, ri) => {
    const fixed = change ? fixedCount(r) : null;
    const volume = `${fmt(fixed == null ? (change ? (traces?.before?.[ri] || 0) : rowDen(ri)) : fixed)}`;
    const label = `<span class="mx-lab">${esc(r.name)}<em class="mx-vol num">${volume}</em></span>`;
    rowLabels += r.children?.length
      ? `<button type="button" class="rh" data-act="abrow" data-ri="${ri}" title="${esc(r.name)}" aria-label="下钻 ${esc(r.name)}">${label}<i class="mx-caret" aria-hidden="true"></i></button>`
      : `<span class="rh" title="${esc(r.name)}">${label}</span>`;
    cols.forEach((c, ci) => {
      const cell = cells[ri][ci];
      const on = selected && selected.ri === ri && selected.ci === ci ? " is-sel" : "";
      if (change) {
        const b = num(cell.before), a = num(cell.after), d = a - b;
        if (!b && !a) { gridCells += `<span class="cell is-empty" data-abmx="${ri}:${ci}"></span>`; return; }
        const tip = `${r.name} · ${c.name}|同题变化 ${signed(d)} · ${ratioText(d, b)}|${sideLabel(rnd, "before")} ${fmt(b)} → ${sideLabel(rnd, targetSide)} ${fmt(a)}`;
        gridCells += `<span class="cell num${toneOf(d)}${on}" style="--v:${heatDelta(d)}" data-act="cell" data-ri="${ri}" data-ci="${ci}" data-abmx="${ri}:${ci}" data-tip="${esc(tip)}">${changeCellData(b, a)}</span>`;
        return;
      }
      const v = num(cell[side]);
      const den = rowDen(ri);
      if (!v) { gridCells += `<span class="cell is-empty" data-abmx="${ri}:${ci}"></span>`; return; }
      const hv = heatCount(v);
      const tip = `${r.name} · ${c.name}|${fmt(v)} 个问题 · ${pct(v, den, 1)}|${sideLabel(rnd, side) || metricLabel(metric)} · ${fmt(den)} 条 Trace`;
      gridCells += `<span class="cell num${Number(hv) > 0.5 ? " hot" : ""}${on}" style="--v:${hv}" data-act="cell" data-ri="${ri}" data-ci="${ci}" data-abmx="${ri}:${ci}" data-tip="${esc(tip)}">${countCellData(v, den)}</span>`;
    });
    if (change) {
      const d = rowAfter[ri] - rowBefore[ri];
      tots += `<span class="rowtot num${toneOf(d)}" style="--v:${heatDelta(d)}">${changeCellData(rowBefore[ri], rowAfter[ri])}</span>`;
    } else {
      tots += `<span class="rowtot num">${fmt(rowCount[ri])}</span>`;
    }
  });
  const totalFixed = (sharedRows || Array.isArray(rnd.pairs)) ? sumOf(rows.map((r) => fixedCount(r))) : null;
  // 场景合计后的数与各行口径一致：变化矩阵是固定题集条数，其余是当前侧 Trace 数。
  const totalVolume = change
    ? (totalFixed == null ? sumOf(traces?.before || []) : totalFixed)
    : grandDen;
  const fixedInfo = rnd.fixed;
  const commonInfo = rnd.common;
  const totalTitle = change
    ? [
      `矩阵口径：发版前已评测 ∩ 发版后已重测 ${fmt(commonInfo?.total ?? totalVolume)} 条 Trace（含无问题）`,
      fixedInfo?.total != null ? `固定题集 ${fmt(fixedInfo.total)} 条` : "",
      fixedInfo?.before != null ? `发版前已评测 ${fmt(fixedInfo.before)} 条` : "",
      fixedInfo?.after != null ? `发版后已重测 ${fmt(fixedInfo.after)} 条` : "",
      Array.isArray(rnd.pairs) ? `两侧都有详情 ${fmt(rnd.pairs.length)} 条` : "",
    ].filter(Boolean).join("；")
    : "当前口径下全部场景的 Trace 数";
  const foot = cols.map((c, ci) => {
    if (change) {
      const before = sumOf(rows.map((_, ri) => num(cells[ri][ci].before)));
      const after = sumOf(rows.map((_, ri) => num(cells[ri][ci].after)));
      const d = after - before;
      return `<button type="button" class="cell coltot num${toneOf(d)}" style="--v:${heatDelta(d)}" data-act="cell" data-ri="total" data-ci="${ci}" title="全部场景 · ${esc(c.name)}">${changeCellData(before, after)}</button>`;
    }
    const v = sumOf(rows.map((_, ri) => num(cells[ri][ci][side])));
    return `<button type="button" class="cell coltot num" style="--v:0.08" data-act="cell" data-ri="total" data-ci="${ci}" title="全部场景 · ${esc(c.name)}">${countCellData(v, grandDen)}</button>`;
  }).join("");
  let footTotal;
  if (change) {
    const before = sumOf(rowBefore), after = sumOf(rowAfter), d = after - before;
    footTotal = `<span class="rowtot rowtot-foot num${toneOf(d)}" style="--v:${heatDelta(d)}">${changeCellData(before, after)}</span>`;
  } else {
    footTotal = `<span class="rowtot rowtot-foot num" style="--v:0.08">${fmt(sumOf(rowCount))}</span>`;
  }
  return `<div class="matrix abmatrix${change ? " is-change" : ""}" style="--cols:${cols.length};--rows:${rows.length}">
    <div class="mx-rows"><span class="mx-corner" aria-hidden="true"></span>${rowLabels}<span class="rh"><span class="mx-lab mx-total-lab" title="${esc(totalTitle)}">场景合计<em class="mx-vol num">${fmt(totalVolume)}</em></span></span></div>
    <div class="mx-scroll"><div class="mx-grid">${heads}${gridCells}${foot}</div></div>
    <div class="mx-tots"><span class="rowtot-head" title="这个场景按当前筛选的问题数加起来"><span class="mx-lab mx-total-lab">${change ? "变化合计" : "问题合计"}</span></span>${tots}${footTotal}</div>
  </div>`;
}

function fitMatrix(m) {
  if (!m) return;
  const pane = m.querySelector(".mx-scroll");
  // 变化矩阵的列宽交给 CSS（下限 82px，其余按可用宽度均分），这里只维护溢出状态。
  if (m.classList.contains("is-change")) {
    if (pane) {
      pane.classList.toggle("is-overflow", pane.scrollWidth > pane.clientWidth + 1);
      pane.classList.toggle("is-at-end", pane.scrollLeft + pane.clientWidth >= pane.scrollWidth - 2);
    }
    return;
  }
  const labs = [...m.querySelectorAll(".mh .mx-lab")];
  if (!labs.length) return;
  const widths = [...labs, ...m.querySelectorAll(".mx-grid .cell-main")].map((el) => el.scrollWidth);
  const need = Math.ceil(Math.max(...widths)) + 9;
  m.style.setProperty("--mx-colw", `${need}px`);
  if (pane) {
    pane.classList.toggle("is-overflow", pane.scrollWidth > pane.clientWidth + 1);
    pane.classList.toggle("is-at-end", pane.scrollLeft + pane.clientWidth >= pane.scrollWidth - 2);
  }
}

const rowScope = (row) => ({ name: row.name, task: row.task, sub: row.sub, group: !!row.group, tasks: row.tasks || [] });

function treeCount(rnd, side, row, colPrefix) {
  const cross = crossFor(rnd, side);
  if (!cross) return null;
  let total = 0;
  cross.forEach(([task, sub, pats]) => {
    if (!row.all && !sceneMatches(row, task || NO_SCENE, sub || "")) return;
    pats.forEach(([pid, n]) => {
      if (pid === colPrefix || String(pid).startsWith(`${colPrefix}.`)) total += num(n);
    });
  });
  return total;
}

export function mountAB(host, data, state, tax, product = null, actions = {}) {
  const rounds = data && Array.isArray(data.rounds) ? data.rounds : [];
  if (!rounds.length) {
    host.innerHTML = `<div class="empty">暂无 AB 测试数据</div>`;
    return { destroy() {}, setRound() {}, fit() {} };
  }
  const labels = data.labels || {};
  if (!(Number(state.round) >= 0 && Number(state.round) < rounds.length)) state.round = rounds.length - 1;
  state.round = Number(state.round);
  const current = rounds[state.round];
  const initCfg = configuredSides(current);
  const initKeys = initCfg.map((c) => c.key);
  state.orbit = state.orbit && typeof state.orbit === "object" ? state.orbit : {};
  initKeys.forEach((side) => { state.orbit[side] = state.orbit[side] || {}; });
  state.orbitSide = initKeys.includes(state.orbitSide) ? state.orbitSide : (initKeys[0] || "before");
  if (!sideReady(current, state.orbitSide)) {
    state.orbitSide = initKeys.find((side) => sideReady(current, side)) || initKeys[0] || "before";
  }
  const initCompare = defaultCompareSide(current);
  state.compareSide = initKeys.slice(1).includes(state.compareSide) ? state.compareSide : initCompare;
  state.metric = METRICS.some(([k]) => k === state.metric) ? state.metric : defaultMetric(current, state.compareSide);
  if (!metricReady(current, state.metric, state.compareSide)) state.metric = defaultMetric(current, state.compareSide);
  state.overviewOpen = OVERVIEW_CARDS.includes(state.overviewOpen) ? state.overviewOpen : "";
  if (!state.cell || typeof state.cell !== "object") state.cell = null;
  state.mxRows = Array.isArray(state.mxRows) ? state.mxRows : [];
  state.mxCols = Array.isArray(state.mxCols) ? state.mxCols : [];
  state.mxTrail = Array.isArray(state.mxTrail) ? state.mxTrail : [];
  state.changeFlow = ["clear", "down", "up", "add"].includes(state.changeFlow) ? state.changeFlow : "";
  state.changeStage = typeof state.changeStage === "string" ? state.changeStage : "";
  state.changeDir = ["better", "worse"].includes(state.changeDir) ? state.changeDir : "";
  let mxNow = null;
  let cellTrendChart = null;
  let cellTrendDrawer = null;
  let orbitApi = null;
  let overviewTimer = 0;
  let changeSnap = null;
  /* The records and the fullscreen control sit in the card head, outside the body re-rendered here. */
  const face = typeof host.closest === "function" ? host.closest(".mx-ab-face, .cmp-ab-card") : null;
  const roundsHost = actions.roundsHost || (face ? face.querySelector("#abRounds") : null);

  function pickRound(i) {
    if (!(i >= 0 && i < rounds.length) || i === state.round) return;
    state.round = i;
    const cfg = configuredSides(rounds[i]);
    const keys = cfg.map((c) => c.key);
    state.compareSide = defaultCompareSide(rounds[i]);
    state.metric = defaultMetric(rounds[i], state.compareSide);
    state.orbit = Object.fromEntries(keys.map((k) => [k, {}]));
    state.orbitSide = keys.find((side) => sideReady(rounds[i], side)) || keys[0] || "before";
    state.overviewOpen = "";
    state.cell = null;
    state.mxRows = [];
    state.mxCols = [];
    state.mxTrail = [];
    state.changeFlow = "";
    state.changeStage = "";
    state.changeDir = "";
    actions.onRoundChange?.(rounds[i], i);
    render();
  }

  let onRoundsClick = null;
  let onRoundsInput = null;
  let onRoundsKeydown = null;
  let onDocPointerDown = null;
  let onDocKeydown = null;
  let roundModelFilter = "";

  const setRoundMenuOpen = (open, { focusSearch = false, focusTrigger = false } = {}) => {
    if (!roundsHost) return;
    const picker = roundsHost.querySelector(".ab-round-picker");
    const trigger = roundsHost.querySelector(".ab-round-trigger");
    const menu = roundsHost.querySelector(".ab-round-menu");
    if (!picker || !trigger || !menu) return;
    picker.classList.toggle("is-open", open);
    trigger.setAttribute("aria-expanded", String(open));
    menu.hidden = !open;
    if (open) {
      hideTip();
      roundModelFilter = "";
      const input = menu.querySelector("[data-round-search]");
      if (input) input.value = "";
      menu.querySelectorAll('[data-act="round-model"]').forEach((b) => {
        b.setAttribute("aria-pressed", String(!b.dataset.model));
      });
      filterRoundMenu();
      // Keep the popover inside the viewport horizontally on narrower layouts.
      menu.classList.remove("is-right");
      if (typeof window !== "undefined") {
        const rect = menu.getBoundingClientRect();
        if (rect.right > window.innerWidth - 12) menu.classList.add("is-right");
      }
      if (focusSearch && input) input.focus();
    } else if (focusTrigger) {
      trigger.focus();
    }
  };

  const filterRoundMenu = () => {
    if (!roundsHost) return;
    const menu = roundsHost.querySelector(".ab-round-menu");
    if (!menu) return;
    const q = String(menu.querySelector("[data-round-search]")?.value || "").trim().toLowerCase();
    let visible = 0;
    menu.querySelectorAll(".ab-round-opt").forEach((opt) => {
      const hay = opt.dataset.search || "";
      const model = opt.dataset.model || "";
      const ok = (!q || hay.includes(q)) && (!roundModelFilter || model === roundModelFilter);
      opt.hidden = !ok;
      if (ok) visible += 1;
    });
    const emptyEl = menu.querySelector(".ab-round-empty");
    if (emptyEl) emptyEl.hidden = visible > 0;
  };

  if (roundsHost) {
    onRoundsClick = (e) => {
      const trigger = e.target.closest('[data-act="round-menu"]');
      if (trigger) {
        const picker = roundsHost.querySelector(".ab-round-picker");
        const nextOpen = !picker?.classList.contains("is-open");
        setRoundMenuOpen(nextOpen, { focusSearch: nextOpen });
        return;
      }
      const mBtn = e.target.closest('[data-act="round-model"]');
      if (mBtn) {
        roundModelFilter = mBtn.dataset.model || "";
        roundsHost.querySelectorAll('[data-act="round-model"]').forEach((b) => {
          b.setAttribute("aria-pressed", String((b.dataset.model || "") === roundModelFilter));
        });
        filterRoundMenu();
        return;
      }
      const btn = e.target.closest('[data-act="round"]');
      if (btn) {
        const idx = Number(btn.dataset.i);
        setRoundMenuOpen(false);
        pickRound(idx);
      }
    };
    onRoundsInput = (e) => {
      if (e.target.closest?.("[data-round-search]")) filterRoundMenu();
    };
    onRoundsKeydown = (e) => {
      const picker = roundsHost.querySelector(".ab-round-picker");
      if (!picker?.classList.contains("is-open")) return;
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        setRoundMenuOpen(false, { focusTrigger: true });
        return;
      }
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        const opts = [...roundsHost.querySelectorAll(".ab-round-opt")].filter((el) => !el.hidden);
        if (!opts.length) return;
        e.preventDefault();
        const idx = opts.indexOf(document.activeElement);
        const next = idx < 0
          ? (e.key === "ArrowDown" ? opts[0] : opts[opts.length - 1])
          : opts[(idx + (e.key === "ArrowDown" ? 1 : -1) + opts.length) % opts.length];
        next?.focus();
      }
    };
    roundsHost.addEventListener("click", onRoundsClick);
    roundsHost.addEventListener("input", onRoundsInput);
    roundsHost.addEventListener("keydown", onRoundsKeydown);
    if (typeof document !== "undefined") {
      onDocPointerDown = (e) => {
        if (!roundsHost.isConnected) return;
        const picker = roundsHost.querySelector(".ab-round-picker");
        if (picker?.classList.contains("is-open") && !roundsHost.contains(e.target)) {
          setRoundMenuOpen(false);
        }
      };
      onDocKeydown = (e) => {
        if (e.key !== "Escape" || !roundsHost.isConnected) return;
        const picker = roundsHost.querySelector(".ab-round-picker");
        if (picker?.classList.contains("is-open")) {
          e.stopPropagation();
          setRoundMenuOpen(false, { focusTrigger: true });
        }
      };
      document.addEventListener("pointerdown", onDocPointerDown);
      document.addEventListener("keydown", onDocKeydown, true);
    }
  }

  /* The leaf list is the current round's own batch, not the main taxonomy's examples: a
     pre-release ref opens the paired baseline, a retest ref opens its generated detail, and an
     online ref has no same-question twin so it opens the compare page on its own. */
  function samplePane(node) {
    const rnd = rounds[state.round];
    const sides = [state.orbitSide];
    const refs = abLeafRefs(rnd, sides, node.id);
    const cfg = configuredSides(rnd);
    const body = refs.length
      ? refs.map((ref, i) => {
          const jump = `data-compare-pair="${esc(ref.pair || ref.trace || "")}"`;
          const cIdx = Math.max(0, cfg.findIndex((c) => c.key === ref.side));
          return `<button type="button" class="gl-r" style="--i:${Math.min(i, 8)};--c:${sideTone(ref.side, cIdx)}" ${jump} title="${esc(ref.q || "")}">
          <i></i><span>${esc(ref.q || "（无提问）")}</span><b>${esc(sideLabel(rnd, ref.side))}</b>
        </button>`;
        }).join("")
      : `<p class="ab-sample-empty">暂无具体样本</p>`;
    return `<div class="gx-side ab-sample-pane">
      <div class="ab-sample-head"><span title="${esc(node.name)}">${esc(node.name)}</span><button type="button" class="link" data-act="orbitBack">← 概览</button></div>
      <div class="gl-sum"><b class="num">${fmt(refs.length)}</b><small>个样本</small></div>
      <div class="gx-list ab-sample-list">${body}</div>
    </div>`;
  }

  /* One quiet control in each card's corner: it is the way into the card and the way back out. */
  function pushButton(card, name) {
    const open = state.overviewOpen === card;
    const label = `${open ? "收起" : "放大"}${name}`;
    return `<button type="button" class="ab-card-btn" data-act="abcard" data-card="${card}" aria-pressed="${open}" aria-label="${label}" title="${esc(label)}">${open ? BACK_ICON : PUSH_ICON}</button>`;
  }

  function orbitCard(rnd) {
    const cfg = configuredSides(rnd);
    let ctrlHTML = "";
    if (cfg.length === 1) {
      ctrlHTML = `<span class="ab-single-model" title="${esc(cfg[0].label)}">${esc(cfg[0].label)}</span>`;
    } else if (cfg.length <= 3) {
      const sides = cfg.map((c) => `<button type="button" data-value="${esc(c.key)}" aria-pressed="${state.orbitSide === c.key}"${sideReady(rnd, c.key) ? "" : " disabled"}>${esc(c.label)}</button>`).join("");
      ctrlHTML = `<div class="seg ab-orbit-switch" id="abOrbitSides" role="group" aria-label="聚类树版本">
          <span class="seg-knob" aria-hidden="true"></span>
          ${sides}
        </div>`;
    } else {
      const pills = cfg.map((c) => `<button type="button" class="ab-orbit-pill" data-act="aborbit" data-side="${esc(c.key)}" aria-pressed="${state.orbitSide === c.key}"${sideReady(rnd, c.key) ? "" : " disabled"}>${esc(c.label)}</button>`).join("");
      ctrlHTML = `<div class="ab-orbit-pills" role="group" aria-label="聚类树版本">${pills}</div>`;
    }
    return `<section class="ab-card ab-orbit-card${state.overviewOpen === "orbit" ? " is-deep" : state.overviewOpen ? " is-compact" : ""}" data-abcard="orbit" data-abname="聚类树">
      <div class="ab-card-top">
        <span class="ab-card-title">聚类树</span>
        ${ctrlHTML}
        ${pushButton("orbit", "聚类树")}
      </div>
      <div class="ab-orbit-sunburst" id="abOrbit" aria-label="聚类树"></div>
    </section>`;
  }

  const activeTargetSide = (rnd) => {
    const cfg = configuredSides(rnd);
    if (cfg.length <= 1) return "";
    const nonBase = cfg.slice(1);
    if (state.compareSide && nonBase.some((c) => c.key === state.compareSide)) return state.compareSide;
    return defaultCompareSide(rnd) || "after";
  };

  const leafPairVal = (leaf, targetSide) => {
    const a = leaf?.[targetSide];
    return a == null ? null : { before: num(leaf.before), after: num(a) };
  };

  const leafFlowKey = (leaf, targetSide = "after") => {
    const pair = leafPairVal(leaf, targetSide);
    if (!pair) return "";
    const { before: b, after: a } = pair;
    if (b > 0 && a === 0) return "clear";
    if (b > 0 && a > 0 && a < b) return "down";
    if (b === 0 && a > 0) return "add";
    if (b > 0 && a > b) return "up";
    return "";
  };

  /* 同题变化 split by what the release did to each problem: cleared out, fallen back, climbed, or
     newly appeared.  The four flows add up to the same net the two bars carry. */
  function changeFlows(rnd, stageId = "", targetSide = "after") {
    const flows = [
      { key: "clear", name: "消除", sign: -1, dir: "is-better", n: 0, count: 0, top: [] },
      { key: "down", name: "减少", sign: -1, dir: "is-better", n: 0, count: 0, top: [] },
      { key: "up", name: "增加", sign: 1, dir: "is-worse", n: 0, count: 0, top: [] },
      { key: "add", name: "新增", sign: 1, dir: "is-worse", n: 0, count: 0, top: [] },
    ];
    const by = new Map(flows.map((flow) => [flow.key, flow]));
    let same = 0;
    (Array.isArray(rnd.leaves) ? rnd.leaves : []).forEach((leaf) => {
      const pair = leafPairVal(leaf, targetSide);
      if (!pair) return;
      if (stageId && String(leaf.id || "").split(".")[0] !== stageId) return;
      const { before, after } = pair;
      if (before > 0 && after === before) {
        same += 1;
        return;
      }
      const key = leafFlowKey(leaf, targetSide);
      const flow = by.get(key);
      if (!flow) return;
      const mag = key === "clear" ? before : key === "down" ? before - after : key === "add" ? after : after - before;
      flow.n += mag;
      flow.count += 1;
      flow.top.push({ id: leaf.id, name: leaf.name || leaf.id, before, after, d: after - before, mag });
    });
    flows.forEach((f) => {
      f.top.sort((a, b) => b.mag - a.mag || b.before - a.before);
      f.top = f.top.slice(0, 3);
      f.same = same;
    });
    return flows;
  }

  /* Net change per stage (S1, S2 …): where the release moved problems, largest first. */
  function stageChanges(rnd, flowKey = "", targetSide = "after") {
    const names = new Map((Array.isArray(rnd.nodes) ? rnd.nodes : []).map((n) => [n.id, n.name || n.id]));
    const by = new Map();
    (Array.isArray(rnd.leaves) ? rnd.leaves : []).forEach((leaf) => {
      const pair = leafPairVal(leaf, targetSide);
      if (!pair) return;
      if (flowKey && leafFlowKey(leaf, targetSide) !== flowKey) return;
      const id = String(leaf.id || "").split(".")[0];
      if (!id) return;
      const { before, after } = pair;
      const d = after - before;
      const row = by.get(id) || { id, name: names.get(id) || id, before: 0, after: 0, better: 0, worse: 0, classes: 0, top: [] };
      row.before += before;
      row.after += after;
      row.classes += 1;
      if (d < 0) row.better += 1;
      else if (d > 0) row.worse += 1;
      row.top.push({ id: leaf.id, name: leaf.name || leaf.id, before, after, d });
      by.set(id, row);
    });
    return [...by.values()]
      .map((row) => {
        row.top.sort((a, b) => Math.abs(b.d) - Math.abs(a.d) || b.before - a.before);
        row.top = row.top.slice(0, 3);
        return { ...row, d: row.after - row.before };
      })
      .filter((row) => row.d)
      .sort((a, b) => Math.abs(b.d) - Math.abs(a.d));
  }

  function singleStageTotals(rnd) {
    const names = new Map((Array.isArray(rnd.nodes) ? rnd.nodes : []).map((n) => [n.id, n.name || n.id]));
    const by = new Map();
    (Array.isArray(rnd.leaves) ? rnd.leaves : []).forEach((leaf) => {
      const n = num(leaf.before);
      if (n <= 0) return;
      const id = String(leaf.id || "").split(".")[0];
      if (!id) return;
      const row = by.get(id) || { id, name: names.get(id) || id, n: 0, classes: 0, top: [] };
      row.n += n;
      row.classes += 1;
      row.top.push({ id: leaf.id, name: leaf.name || leaf.id, n });
      by.set(id, row);
    });
    return [...by.values()]
      .map((row) => {
        row.top.sort((a, b) => b.n - a.n);
        row.top = row.top.slice(0, 3);
        return row;
      })
      .sort((a, b) => b.n - a.n);
  }

  function singleOverviewPaneHTML(rnd) {
    const b = rnd.sides?.before || {};
    const traces = num(b.traces);
    const hits = num(b.hits);
    const probTraces = b.problem_traces != null ? num(b.problem_traces) : null;
    const cleanTraces = probTraces != null ? Math.max(0, traces - probTraces) : null;
    const passRate = traces > 0 && cleanTraces != null ? (100 * cleanTraces) / traces : null;
    const stages = singleStageTotals(rnd);
    const selectedStage = state.changeStage ? stages.find((s) => s.id === state.changeStage) : null;
    if (state.changeStage && !selectedStage) state.changeStage = "";
    const maxStage = Math.max(1, ...stages.map((s) => s.n));
    changeSnap = {
      rnd,
      single: true,
      steps: new Map(),
      stages: new Map(stages.map((s) => [s.id, s])),
      stagesScoped: new Map(stages.map((s) => [s.id, s])),
    };
    const passPct = passRate != null ? Math.max(0, Math.min(100, passRate)) : 0;
    const probPct = passRate != null ? Math.max(0, 100 - passPct) : 0;
    const topStages = stages.slice(0, state.overviewOpen === "change" ? 10 : 5);
    const stageBars = topStages.map((st) => {
      const w = Math.max(8, (100 * st.n) / maxStage);
      const active = state.changeStage === st.id;
      const dim = Boolean(state.changeStage && !active);
      return `<button type="button" class="ab-sbar-row${active ? " is-active" : ""}${dim ? " is-dim" : ""}" data-act="abstage" data-stage="${esc(st.id)}" aria-pressed="${active}" title="${esc(`${st.name} · ${fmt(st.n)} 个问题（${st.classes} 类）`)}">
        <span class="ab-sbar-name">${esc(st.name)}</span>
        <span class="ab-sbar-track" aria-hidden="true"><i style="width:${w.toFixed(1)}%"></i></span>
        <b class="ab-sbar-val num">${fmt(st.n)}</b>
      </button>`;
    }).join("");
    const chips = [
      traces ? `<span class="ab-sstat">共 <b class="num">${fmt(traces)}</b> 题</span>` : "",
      cleanTraces != null ? `<span class="ab-sstat is-better"><b class="num">${fmt(cleanTraces)}</b> 通过</span>` : "",
      probTraces != null ? `<span class="ab-sstat is-worse"><b class="num">${fmt(probTraces)}</b> 有问题</span>` : "",
      `<span class="ab-sstat"><b class="num">${fmt(hits)}</b> 个问题</span>`,
    ].filter(Boolean).join("");
    return `<div class="ab-card-top">
        <span class="ab-card-title">评测概览</span>
        ${selectedStage ? `<button type="button" class="ab-filter-pill" data-act="abclear">${esc(selectedStage.name)} ✕</button>` : ""}
      </div>
      <div class="ab-bridge-main">
        <b class="num${passRate != null && passRate >= 50 ? " is-better" : ""}">${passRate != null ? `${fmt(passRate, 1)}%` : fmt(hits)}</b>
        <small>${passRate != null ? "通过率" : "个问题"}</small>
        <span class="ab-bridge-chips">${chips}</span>
      </div>
      ${passRate != null ? `<div class="ab-single-bar" role="img" aria-label="通过 ${fmt(cleanTraces)} 题，有问题 ${fmt(probTraces)} 题">
        <span class="ab-single-pass" style="width:${passPct.toFixed(1)}%"></span>
        <span class="ab-single-prob" style="width:${probPct.toFixed(1)}%"></span>
      </div>` : ""}
      ${stageBars ? `<div class="ab-single-stages" aria-label="各环节问题分布">${stageBars}</div>` : `<p class="ab-rankempty">暂无问题分布</p>`}`;
  }

  function stageRows(stages, limit) {
    const top = stages.slice(0, limit);
    const max = Math.max(1, ...top.map((row) => Math.abs(row.d)));
    const hasActiveStage = Boolean(state.changeStage);
    return top.map((row) => {
      const h = Math.max(10, (44 * Math.abs(row.d)) / max);
      const tone = row.d < 0 ? "is-better" : "is-worse";
      const active = state.changeStage === row.id;
      const dirDim = (state.changeDir === "better" && row.d > 0) || (state.changeDir === "worse" && row.d < 0);
      const dim = (hasActiveStage && !active) || dirDim;
      return `<button type="button" class="ab-stage-col ${tone}${active ? " is-active" : ""}${dim ? " is-dim" : ""}" data-act="abstage" data-stage="${esc(row.id)}" data-tip="ab-stage:${esc(row.id)}" aria-pressed="${active}">
        <b class="ab-stage-val num">${signed(row.d)}</b>
        <span class="ab-stage-plot" aria-hidden="true"><span class="ab-stage-stem" style="${row.d > 0 ? "bottom:50%" : "top:50%"};height:${h.toFixed(1)}%"><i></i></span></span>
        <span class="ab-stage-name">${esc(row.name)}</span>
      </button>`;
    }).join("");
  }

  function changePaneHTML(rnd) {
    if (isSingleModelRound(rnd)) return singleOverviewPaneHTML(rnd);
    const cfg = configuredSides(rnd);
    const targetSide = activeTargetSide(rnd) || "after";
    const measured = sideReady(rnd, "before") && sideReady(rnd, targetSide);
    const stageAll = measured ? stageChanges(rnd, "", targetSide) : [];
    const selectedStage = state.changeStage ? stageAll.find((s) => s.id === state.changeStage) : null;
    if (state.changeStage && !selectedStage) state.changeStage = "";

    const before = selectedStage ? selectedStage.before : num(rnd.sides?.before?.hits);
    const after = selectedStage ? selectedStage.after : num(rnd.sides?.[targetSide]?.hits);
    const net = after - before;
    const flows = changeFlows(rnd, state.changeStage, targetSide);
    const grossMove = flows.reduce((acc, f) => acc + f.n, 0);
    const better = flows.filter((f) => f.sign < 0).reduce((n, f) => n + f.count, 0);
    const worse = flows.filter((f) => f.sign > 0).reduce((n, f) => n + f.count, 0);
    const stages = measured ? stageChanges(rnd, state.changeFlow, targetSide) : [];

    let level = before;
    const steps = flows.map((flow) => {
      const from = level;
      level += flow.sign * flow.n;
      return { ...flow, from, to: level, delta: flow.sign * flow.n };
    });
    const levels = [before, ...steps.map((step) => step.to)];
    const lo = Math.min(...levels);
    const hi = Math.max(...levels);
    const pad = Math.max(1, (hi - lo) * 0.12);
    const floor = lo - pad;
    const span = Math.max(1, hi + pad - floor);
    const y = (value) => (100 * (1 - (value - floor) / span)).toFixed(2);
    const wfPts = [[0, y(before)], [12.5, y(steps[0].to)], [37.5, y(steps[1].to)], [62.5, y(steps[2].to)], [87.5, y(steps[3].to)], [100, y(steps[3].to)]];
    const wfLine = wfPts.map(([px, py]) => `${px},${py}`).join(" ");
    const wfArea = `M0,${wfPts[0][1]} ${wfPts.slice(1).map(([px, py]) => `L${px},${py}`).join(" ")} L100,100 L0,100 Z`;
    const flowMatchesDir = (f) => !state.changeDir || (state.changeDir === "better" ? f.sign < 0 : f.sign > 0);
    const wfFiltering = Boolean(state.changeFlow || state.changeDir);

    changeSnap = {
      rnd,
      steps: new Map(steps.map((s) => [s.key, { ...s, grossMove }])),
      stages: new Map(stageAll.map((s) => [s.id, s])),
      stagesScoped: new Map(stages.map((s) => [s.id, s])),
    };

    const cols = steps.map((step, i) => {
      const top = Math.min(Number(y(step.from)), Number(y(step.to)));
      const h = Math.abs(Number(y(step.from)) - Number(y(step.to)));
      const bar = step.n ? `<i class="ab-wf-bar" style="top:${top.toFixed(2)}%;height:${h.toFixed(2)}%"></i>` : "";
      const link = i < steps.length - 1 ? `<span class="ab-wf-link" style="top:${y(step.to)}%"></span>` : "";
      const isAct = state.changeFlow === step.key || (!state.changeFlow && state.changeDir && flowMatchesDir(step));
      return `<div class="ab-wf-col ${step.dir}${isAct ? " is-active" : ""}" data-flow="${step.key}" data-act="abflow" data-tip="ab-wf:${step.key}" role="button" tabindex="0" aria-pressed="${state.changeFlow === step.key}">${bar}${link}</div>`;
    }).join("");

    const labels = steps.map((step) => `<div class="ab-wf-label"><span>${step.name}</span><b class="num" data-flow="${step.key}">${signed(step.delta)}</b></div>`).join("");

    const activeFilterTags = [
      selectedStage?.name,
      state.changeFlow ? steps.find((s) => s.key === state.changeFlow)?.name : "",
      state.changeDir === "better" ? "变好" : state.changeDir === "worse" ? "变差" : "",
    ].filter(Boolean);
    const activeFilterText = activeFilterTags.join(" · ");

    const multiPicker = cfg.length >= 3
      ? `<div class="ab-cmp-pick" role="group" aria-label="选择对比模型">${cfg.slice(1).map((c) => `<button type="button" class="ab-cmp-opt" data-act="abcompare" data-side="${esc(c.key)}" aria-pressed="${c.key === targetSide}"${sideReady(rnd, c.key) ? "" : " disabled"}>vs ${esc(c.label)}</button>`).join("")}</div>`
      : "";

    const aria = `变化构成：${steps.map((step) => `${step.name} ${signed(step.delta)}`).join("，")}；${fmt(before)} → ${fmt(after)}`;
    return `<div class="ab-card-top">
        <span class="ab-card-title">变化构成</span>
        ${multiPicker}
        ${activeFilterText ? `<button type="button" class="ab-filter-pill" data-act="abclear">${esc(activeFilterText)} ✕</button>` : ""}
      </div>
      <div class="ab-bridge-main"><b class="num${measured && net < 0 ? " is-better" : measured && net > 0 ? " is-worse" : ""}">${measured ? signed(net) : DASH}</b><small>${measured ? "个问题" : "待复测"}</small>${measured && (before || after) ? `<span class="ab-bridge-chips"><span class="ab-pct-tag num${net < 0 ? " is-better" : net > 0 ? " is-worse" : ""}">${before ? `${net > 0 ? "+" : net < 0 ? "−" : ""}${((100 * Math.abs(net)) / before).toFixed(1)}%` : "新增"}</span><button type="button" class="ab-dir-chip is-better" data-act="abdir" data-dir="better" aria-pressed="${state.changeDir === "better"}"><b class="num">${fmt(better)}</b> 类变好</button><button type="button" class="ab-dir-chip is-worse" data-act="abdir" data-dir="worse" aria-pressed="${state.changeDir === "worse"}"><b class="num">${fmt(worse)}</b> 类变差</button></span>` : ""}</div>
      ${measured ? `<div class="ab-wf${wfFiltering ? " is-filtering" : ""}" role="img" aria-label="${esc(aria)}">
        <div class="ab-wf-plot">
          <svg class="ab-wf-svg" viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
            <line class="ab-wf-ref" x1="0" y1="${y(before)}" x2="100" y2="${y(before)}"/>
            <path class="ab-wf-area" d="${wfArea}"/>
            <polyline class="ab-wf-curve" points="${wfLine}"/>
          </svg>
          <span class="ab-wf-anchor is-start" style="top:${y(before)}%"><i aria-hidden="true"></i><b class="num">${fmt(before)}</b></span>
          <span class="ab-wf-anchor is-end ${net > 0 ? "is-worse" : "is-better"}" style="top:${y(steps[steps.length - 1].to)}%"><i aria-hidden="true"></i><b class="num">${fmt(after)}</b></span>
          ${cols}
        </div>
        <div class="ab-wf-labels">${labels}</div>
      </div>` : ""}
      ${stages.length ? `<div class="ab-stages${state.changeStage ? " is-filtering" : ""}" aria-label="各环节净变化">${stageRows(stages, state.overviewOpen === "change" ? 10 : 5)}</div>` : ""}`;
  }

  function changeCard(rnd) {
    const cardName = isSingleModelRound(rnd) ? "评测概览" : "变化构成";
    return `<section class="ab-card ab-change-card ab-overview-side${state.overviewOpen === "change" ? " is-deep" : state.overviewOpen ? " is-compact" : ""}" id="abOverviewSide" data-abcard="change" data-abname="${cardName}">
      <div class="ab-change-pane">${changePaneHTML(rnd)}</div>
      <div class="ab-side-pane" data-pane="samples"></div>
    </section>`;
  }

  function singleRankCard(rnd) {
    const open = state.overviewOpen === "ranks";
    const list = (Array.isArray(rnd.leaves) ? rnd.leaves : [])
      .map((leaf) => ({ leaf, n: num(leaf.before), stage: String(leaf.id || "").split(".")[0] }))
      .filter((x) => x.n > 0)
      .sort((a, b) => b.n - a.n);
    const totalHits = Math.max(1, sumOf(list.map((x) => x.n)));
    const maxN = Math.max(1, list[0]?.n || 1);
    const top = list.slice(0, open ? 14 : 8);
    const rowsHTML = top.length
      ? top.map((row) => {
          const w = Math.max(6, (100 * row.n) / maxN);
          return `<div class="ab-rankrow is-single-rank" data-stage="${esc(row.stage)}" title="${esc(`${row.leaf.name || row.leaf.id} · ${fmt(row.n)} 次（占 ${pct(row.n, totalHits, 1)}）`)}">
            <span class="ab-rankname">${esc(row.leaf.name || row.leaf.id)}</span>
            <span class="ab-sbar-track" aria-hidden="true"><i style="width:${w.toFixed(1)}%"></i></span>
            <b class="ab-rdelta num">${fmt(row.n)}</b>
            <span class="ab-rshare num">${pct(row.n, totalHits, 0)}</span>
          </div>`;
        }).join("")
      : `<p class="ab-rankempty">暂无问题命中</p>`;
    return `<section class="ab-card ab-rank-card is-single-ranks${open ? " is-deep" : state.overviewOpen ? " is-compact" : ""}" data-abcard="ranks" data-abname="问题排行">
      <div class="ab-card-top">
        <span class="ab-card-title">问题排行</span>
        <span class="ab-rank-total num">${fmt(list.length)} 类</span>
      </div>
      <div class="ab-rank is-single-list">${rowsHTML}</div>
    </section>`;
  }

  /* 问题变化：每行用斜率趋势火花线直观展示 改版前 → 改版后 的降幅/增幅斜率。 */
  function rankCard(rnd, improved, worsened, max, targetSide) {
    if (isSingleModelRound(rnd)) return singleRankCard(rnd);
    const open = state.overviewOpen === "ranks";
    const limit = open ? 12 : 5;
    return `<section class="ab-card ab-rank-card${open ? " is-deep" : state.overviewOpen ? " is-compact" : ""}" data-abcard="ranks" data-abname="问题变化">
      <div class="ab-card-top">
        <span class="ab-card-title" title="同一道题优化后的结果减去优化前的结果">问题变化</span>
      </div>
      ${rankPanel("变好", improved.slice(0, limit), "is-better", max, improved.length, rnd, targetSide)}
      ${rankPanel("变差", worsened.slice(0, limit), "is-worse", max, worsened.length, rnd, targetSide)}
    </section>`;
  }

  function overview(rnd, improved, worsened, max, targetSide) {
    return `<section class="ab-overview${isSingleModelRound(rnd) ? " is-single-model" : ""}" id="abOverview" data-open="${state.overviewOpen}" data-cards="3" aria-label="版本评测问题概览">
      ${orbitCard(rnd)}
      ${changeCard(rnd)}
      ${rankCard(rnd, improved, worsened, max, targetSide)}
    </section>`;
  }

  function orbitTree(rnd, side) {
    const nodes = Array.isArray(rnd.nodes) ? rnd.nodes : [];
    const root = { id: "ab/root", name: "全部", n: 0, children: [] };
    const byId = new Map();
    nodes.forEach((node) => {
      const n = num(node[side]);
      if (n > 0) byId.set(node.id, { id: node.id, name: node.name || node.id, n, children: [] });
    });
    nodes.forEach((node) => {
      const item = byId.get(node.id);
      if (!item) return;
      const parent = node.parent ? byId.get(node.parent) : root;
      if (parent) parent.children.push(item);
    });
    root.n = root.children.reduce((s, node) => s + node.n, 0);
    return root;
  }

  function changes(rnd, targetSide = "after") {
    return (Array.isArray(rnd.leaves) ? rnd.leaves : [])
      .filter((leaf) => leaf?.[targetSide] != null)
      .map((leaf) => ({
        leaf, before: num(leaf.before), after: num(leaf[targetSide]), d: num(leaf[targetSide]) - num(leaf.before),
      }));
  }

  /* 前 / 后各一个点、中间一根连线（哑铃），两条轴都画在 0–max 的同一把尺上：读数不再只剩 |Δ|，
     两行之间的差距也能直接比出来。  0…max 的公共刻度由 summary() 传进来，两块面板因此可比。 */
  function rankPanel(title, rows, tone, max, total, rnd, targetSide = "after") {
    const body = rows.length
      ? rows.map((row) => {
          const scaleRef = Math.max(1, Math.sqrt(Math.max(row.before, row.after, 1) * max));
          const yFor = (v) => (20.5 - Math.min(1, Math.max(0, v / scaleRef)) * 17).toFixed(1);
          const yFrom = yFor(row.before);
          const yTo = yFor(row.after);
          const curveD = `M4,${yFrom} C19,${yFrom} 29,${yTo} 44,${yTo}`;
          const areaD = `${curveD} L44,23 L4,23 Z`;
          const flowKey = leafFlowKey(row.leaf, targetSide);
          const stageId = String(row.leaf.id || "").split(".")[0];
          return `<div class="ab-rankrow ${tone}" data-flow="${esc(flowKey)}" data-stage="${esc(stageId)}" data-dir="${tone === "is-better" ? "better" : "worse"}" title="${esc(`${row.leaf.name || row.leaf.id} · 前 ${fmt(row.before)} → 后 ${fmt(row.after)} · 净 ${signed(row.d)}`)}">
          <span class="ab-rankname">${esc(row.leaf.name || row.leaf.id)}</span>
          <svg class="ab-slope" viewBox="0 0 48 24" aria-hidden="true">
            <path class="ab-slope-area" d="${areaD}"/>
            <path class="ab-slope-line" d="${curveD}"/>
            <circle class="ab-slope-from" cx="4" cy="${yFrom}" r="2.2"/>
            <circle class="ab-slope-to" cx="44" cy="${yTo}" r="3"/>
          </svg>
          <span class="ab-rnums num">
            <span class="ab-rfrom">${fmt(row.before)}</span>
            <span class="ab-rarr" aria-hidden="true">→</span>
            <span class="ab-rto">${fmt(row.after)}</span>
          </span>
          <b class="ab-rdelta num">${signed(row.d)}</b>
        </div>`;
        }).join("")
      : `<p class="ab-rankempty">${sideReady(rnd, targetSide) ? "暂无变化" : "优化后暂无结果"}</p>`;
    return `<section class="ab-rank ${tone}"><header><span>${title}</span><b class="num">${total}</b></header>
      ${body}</section>`;
  }

  function summary(rnd) {
    const targetSide = activeTargetSide(rnd) || "after";
    const changesNow = isSingleModelRound(rnd) ? [] : changes(rnd, targetSide);
    const improved = changesNow.filter((x) => x.d < 0).sort((a, b) => a.d - b.d || b.before - a.before);
    const worsened = changesNow.filter((x) => x.d > 0).sort((a, b) => b.d - a.d || b.after - a.after);
    const max = Math.max(1, ...changesNow.map((x) => Math.max(x.before, x.after)));
    return `<section class="ab-summary">${overview(rnd, improved, worsened, max, targetSide)}</section>`;
  }

  function showOrbitPane(node) {
    const wrap = host.querySelector("#abOverviewSide");
    if (!wrap) return;
    const samples = wrap.querySelector('[data-pane="samples"]');
    const leaf = node && (!node.children || !node.children.length);
    if (!leaf) {
      wrap.classList.remove("is-sample");
      if (samples) samples.innerHTML = "";
      return;
    }
    if (samples) samples.innerHTML = samplePane(node);
    wrap.classList.add("is-sample");
  }

  function mountOrbit(rnd, animate = true) {
    const orbitHost = host.querySelector("#abOrbit");
    if (!orbitHost) { orbitApi = null; return; }
    const tree = orbitTree(rnd, state.orbitSide);
    const ready = sideReady(rnd, state.orbitSide);
    orbitApi = sunburst(orbitHost, tree, {
      unit: ready ? "个问题" : "暂无结果", sort: true, state: state.orbit[state.orbitSide], animate: animate && !REDUCED,
      onChange: (_focus, open) => showOrbitPane(open),
    });
  }

function trend(rnd, selectedCell, metric) {
    if (!selectedCell) return "";
    const { row, col } = selectedCell;
    const targetSide = activeTargetSide(rnd) || "after";
    const values = rounds.map((r, i) => ({
      label: roundLabel(r, i),
      before: treeCount(r, "before", row, col.prefix),
      after: treeCount(r, targetSide, row, col.prefix),
    }));
    const cur = values[state.round];
    const label = TREND_LABEL[metric] || metricLabel(metric);
    const kline = abTrendKline(rounds, values, metric, label);
    const refsBySide = {
      before: abTrendSampleRefs(rnd, ["before"], row, col.prefix),
      [targetSide]: abTrendSampleRefs(rnd, [targetSide], row, col.prefix),
    };
    const stat = (side, name, count) => {
      const refs = refsBySide[side] || [];
      const body = `<span class="ab-trendstat-k">${esc(name)}</span><b class="num">${count == null ? DASH : fmt(count)}</b><span>个问题</span><span class="ab-trendstat-sep">·</span><b class="num">${fmt(refs.length)}</b><span>条 Trace</span>`;
      return refs.length
        ? `<button type="button" class="ab-trendstat" data-trend-samples data-sides="${side}" data-source="${esc(name)}" title="召回${esc(name)}命中的 ${fmt(refs.length)} 条 Trace">${body}</button>`
        : `<span class="ab-trendstat is-empty">${body}</span>`;
    };
    const beforeName = sideLabel(rnd, "before");
    const afterName = sideLabel(rnd, targetSide);
    const stats = metric === "paired"
      ? `${stat("before", beforeName, cur.before)}${stat(targetSide, afterName, cur.after)}`
      : stat(metric, sideLabel(rnd, metric) || label, cur[metric]);
    const amount = (v) => (v == null ? "无" : fmt(v));
    const aria = metric === "paired"
      ? `AB 趋势：${row.name} · ${col.name}，${values.map((v) => `${v.label} ${beforeName} ${amount(v.before)} ${afterName} ${amount(v.after)}`).join("；")}`
      : `AB 趋势：${row.name} · ${col.name}，${values.map((v) => `${v.label} ${label} ${amount(v[metric])}`).join("；")}`;
    cellTrendChart = { kline: kline.spec, picks: kline.picks, row, node: col.prefix, colName: col.name, round: rnd };
    return `<section class="ab-trend is-on" aria-live="polite">
      <div class="ab-trendhead">
        <span class="ab-trendname">${esc(row.name)} · ${esc(col.name)}</span>
        <span class="ab-trendmetric">${stats}</span>
      </div>
      ${trendSampleFrame(`<div class="mxt-plot" id="abCellTrend" role="img" aria-label="${esc(aria)}"></div>`)}
    </section>`;
  }

  function matrix(rnd) {
    const targetSide = activeTargetSide(rnd) || "after";
    const names = new Map((Array.isArray(rnd.nodes) ? rnd.nodes : []).map((n) => [n.id, n.name]));
    const cross = allCross(rnd, targetSide);
    const sceneRoot = { name: "全部", children: capScenes(sceneTree(cross)) };
    const clusterRoot = clusterTree(cross, tax || {}, names);
    const walk = (root, keys, keyOf) => {
      const path = [root];
      for (const k of Array.isArray(keys) ? keys : []) {
        const next = (path[path.length - 1].children || []).find((n) => keyOf(n) === k);
        if (!next) break;
        path.push(next);
      }
      return path;
    };
    const rowPath = walk(sceneRoot, state.mxRows, (n) => n.name);
    const colPath = walk(clusterRoot, state.mxCols, (n) => n.prefix || n.name);
    state.mxRows = rowPath.slice(1).map((n) => n.name);
    state.mxCols = colPath.slice(1).map((n) => n.prefix || n.name);
    state.mxTrail = state.mxTrail.filter((a) => (a === "r" ? rowPath.length > 1 : colPath.length > 1));
    const rowNode = rowPath[rowPath.length - 1];
    const colNode = colPath[colPath.length - 1];
    let view = matrixViewAb(rnd, rowNode.children || [], colNode.children || [], state.metric, targetSide);
    // Only the scenes that carry this reading stay; each batch keeps its own empty state.
    const keep = view.rows.map((_, i) => i).filter((i) => view.cells[i].some((x) => state.metric === "paired"
      ? num(x.before) + num(x.after) > 0
      : num(x[state.metric]) > 0));
    if (keep.length && keep.length < view.rows.length) {
      view = {
        rows: keep.map((i) => view.rows[i]),
        cols: view.cols,
        cells: keep.map((i) => view.cells[i]),
        traces: Object.fromEntries(Object.entries(view.traces).map(([side, arr]) => [side, keep.map((i) => arr[i])])),
      };
    }
    // Same for the clusters: a stage that only appears in a batch outside this reading is not a column of this matrix.
    const keepCols = view.cols.map((_, ci) => ci).filter((ci) => view.cells.some((row) => state.metric === "paired"
      ? num(row[ci].before) + num(row[ci].after) > 0
      : num(row[ci][state.metric]) > 0));
    if (keepCols.length && keepCols.length < view.cols.length) {
      view = {
        rows: view.rows,
        cols: keepCols.map((ci) => view.cols[ci]),
        cells: view.cells.map((row) => keepCols.map((ci) => row[ci])),
        traces: view.traces,
      };
    }
    let selectedIdx = null;
    if (state.cell && !state.cell.row.all) {
      const ri = view.rows.findIndex((r) => r.name === state.cell.row.name || sceneMatches(state.cell.row, r.task || NO_SCENE, r.sub || ""));
      const ci = view.cols.findIndex((c) => c.prefix === state.cell.col.prefix);
      if (ri >= 0 && ci >= 0) selectedIdx = { ri, ci };
      else state.cell = null;
    }
    mxNow = { view, rowPath, colPath };
    const drilled = rowPath.length > 1 || colPath.length > 1;
    return `<section class="ab-matrixstep">
      <div class="ab-matrixhead"><div class="ab-matrix-title"><h3>聚类矩阵</h3>${drilled ? `<button type="button" class="mx-back" data-act="abmx-back" aria-label="返回上一级">← 返回</button>` : ""}</div><span class="ab-matrixmeta">${esc(roundLabel(rnd, state.round))} · ${esc(rnd.released_at || (rnd.dates || []).join(" ~ ") || "")}</span></div>
      <div class="ab-mxshell" id="abMxShell">${matrixTableAb(view, rnd, state.metric, selectedIdx, targetSide)}</div>
      ${trend(rnd, state.cell, state.metric)}
    </section>`;
  }

  /* Open one overview card and fold the other two, the same move the bento cards make: switch the
     row first, then play every card from its old box so neighbours stay edge to edge. */
  function setOverviewOpen(next) {
    const row = host.querySelector("#abOverview");
    if (!row) return;
    if (state.overviewOpen === next) next = "";
    const cards = [...row.querySelectorAll(":scope > .ab-card")];
    const first = new Map(cards.map((card) => [card, card.getBoundingClientRect()]));
    state.overviewOpen = next;
    row.dataset.open = next;
    cards.forEach((card) => {
      const deep = card.dataset.abcard === next;
      card.classList.toggle("is-deep", deep);
      card.classList.toggle("is-compact", !!next && !deep);
      const btn = card.querySelector(".ab-card-btn");
      if (btn) {
        const label = `${deep ? "收起" : "放大"}${card.dataset.abname || ""}`;
        btn.setAttribute("aria-pressed", String(deep));
        btn.setAttribute("aria-label", label);
        btn.title = label;
        btn.innerHTML = deep ? BACK_ICON : PUSH_ICON;
      }
    });
    if (!REDUCED) {
      cards.forEach((card) => {
        const a = first.get(card);
        const b = card.getBoundingClientRect();
        if (!a || (Math.abs(a.left - b.left) < 0.5 && Math.abs(a.width - b.width) < 0.5)) return;
        card.getAnimations().forEach((anim) => anim.cancel());
        card.animate([
          { transform: `translateX(${a.left - b.left}px)`, width: `${a.width}px` },
          { transform: "none", width: `${b.width}px` },
        ], { duration: 460, easing: "cubic-bezier(0.16, 1, 0.3, 1)" });
      });
    }
    // The tree is drawn for its box: redraw it once the row has settled.
    clearTimeout(overviewTimer);
    overviewTimer = setTimeout(() => {
      if (host.isConnected) mountOrbit(rounds[state.round], false);
    }, 480);
  }

  function mountMatrixTail() {
    const rnd = rounds[state.round];
    const chartHost = host.querySelector("#abCellTrend");
    if (chartHost && cellTrendChart) {
      if (actions.mountCellTrend) cellTrendDrawer = actions.mountCellTrend(chartHost, cellTrendChart);
      else cellTrendDrawer = { ...createKlineChart(chartHost, cellTrendChart.kline), openPick: () => {} };
    }
    host.querySelectorAll("[data-trend-samples]").forEach((chip) => {
      chip.addEventListener("click", () => {
        if (!cellTrendDrawer || !cellTrendChart) return;
        const sides = chip.dataset.sides.split(",");
        // The chart's own clickable points still recall their side; these chips recall a side that
        // the current metric does not draw (e.g. online samples while reading the paired change).
        cellTrendDrawer.openPick?.({
          date: chip.dataset.source,
          series: { label: cellTrendChart.colName, samples: [{ round: rnd, sides }] },
          seriesIndex: -1,
          index: 0,
        });
      });
    });
    requestAnimationFrame(() => fitMatrix(host.querySelector(".abmatrix")));
  }

  /* Drill one layer without rebuilding the summary: only the matrix step is replaced, so the
     orbit, the cards' widths and the scroll position above stay exactly where they were. */
  function renderMatrix(animate = false) {
    const old = host.querySelector(".ab-matrixstep");
    if (!old || !host.isConnected) { render(); return; }
    cellTrendDrawer?.destroy();
    cellTrendDrawer = null;
    cellTrendChart = null;
    old.outerHTML = matrix(rounds[state.round]);
    const next = host.querySelector(".ab-matrixstep");
    if (animate && !REDUCED && next?.animate) {
      next.animate([
        { opacity: 0.35, transform: "translateY(-3px)" },
        { opacity: 1, transform: "none" },
      ], { duration: 180, easing: "cubic-bezier(0.2, 0.7, 0.2, 1)" });
    }
    mountMatrixTail();
  }

  let orbitControl = null;

  function syncRankInteract(hoverFlow = "", hoverStage = "") {
    const rankCardEl = host.querySelector(".ab-rank-card");
    if (!rankCardEl) return;
    const fFlow = state.changeFlow || hoverFlow;
    const fStage = state.changeStage || hoverStage;
    const fDir = state.changeDir;
    const active = Boolean(fFlow || fStage || fDir);
    rankCardEl.classList.toggle("is-filtered", active);
    rankCardEl.querySelectorAll(".ab-rankrow").forEach((row) => {
      const match = active
        && (!fFlow || row.dataset.flow === fFlow)
        && (!fStage || row.dataset.stage === fStage)
        && (!fDir || row.dataset.dir === fDir);
      row.classList.toggle("is-match", match);
    });
  }

  function syncWfLabels() {
    const wf = host.querySelector("#abOverviewSide .ab-wf");
    if (!wf) return;
    const activeFlow = state.changeFlow;
    wf.querySelectorAll(".ab-wf-label").forEach((lbl) => {
      const k = lbl.querySelector("b[data-flow]")?.dataset.flow || "";
      const on = Boolean(
        (activeFlow && k === activeFlow)
        || (!activeFlow && state.changeDir && (
          (state.changeDir === "better" && (k === "clear" || k === "down"))
          || (state.changeDir === "worse" && (k === "up" || k === "add"))
        ))
      );
      lbl.classList.toggle("is-active", on);
      lbl.classList.toggle("is-dim", Boolean((activeFlow || state.changeDir) && !on));
    });
  }

  function repaintChangePane() {
    const pane = host.querySelector("#abOverviewSide .ab-change-pane");
    if (!pane) return;
    pane.innerHTML = changePaneHTML(rounds[state.round]);
    syncWfLabels();
    syncRankInteract();
  }

  function render() {
    cellTrendDrawer?.destroy();
    cellTrendDrawer = null;
    cellTrendChart = null;
    orbitControl = null;
    const rnd = rounds[state.round];
    if (roundsHost) roundsHost.innerHTML = abRoundsHTML(rounds, state.round);
    host.innerHTML = `<div class="abw">${summary(rnd)}${matrix(rnd)}</div>`;
    const sideSwitch = host.querySelector("#abOrbitSides");
    if (sideSwitch) {
      orbitControl = segmented(sideSwitch, (side) => {
        if (side === state.orbitSide || !sideReady(rnd, side)) return;
        state.orbitSide = side;
        showOrbitPane(null);
        const orbitHost = host.querySelector("#abOrbit");
        if (!orbitHost) return;
        mountOrbit(rnd, true);
      });
      orbitControl.set(state.orbitSide, { silent: true });
    }
    mountOrbit(rnd, true);
    syncWfLabels();
    syncRankInteract();
    mountMatrixTail();
  }

  if (typeof document !== "undefined") {
    const abTipHTML = ({ title, tone, big, tag, metaHTML, top }) => `<div class="ab-tip ${tone}">
      <div class="ab-tip-hero">
        <span class="ab-tip-title"><i class="ab-tip-dot" aria-hidden="true"></i>${esc(title)}</span>
        <span class="ab-tip-val"><b class="ab-tip-big num">${esc(big)}</b>${tag ? `<span class="ab-tip-tag num">${esc(tag)}</span>` : ""}</span>
      </div>
      <div class="ab-tip-meta num">${metaHTML}</div>
      ${top.length ? `<div class="ab-tip-list">${top.map((t) => `<div class="ab-tip-row">
        <span class="ab-tip-name">${esc(t.name)}</span>
        <span class="ab-tip-io num">${fmt(t.before)}→${fmt(t.after)}</span>
        <b class="ab-tip-d num ${t.d < 0 ? "is-better" : "is-worse"}">${signed(t.d)}</b>
      </div>`).join("")}</div>` : ""}
    </div>`;

    bindTips(host, (el) => {
      const tip = el?.dataset?.tip || "";
      if (!tip || !changeSnap) return null;
      if (tip.startsWith("ab-wf:")) {
        const step = changeSnap.steps.get(tip.slice(6));
        if (!step) return null;
        const share = step.grossMove ? `${Math.round((100 * step.n) / step.grossMove)}%` : "";
        return abTipHTML({
          title: step.name,
          tone: step.dir,
          big: signed(step.delta),
          tag: share,
          metaHTML: `<span><b>${fmt(step.count)}</b> 类</span><span>${fmt(step.from)} → ${fmt(step.to)}</span>`,
          top: step.top,
        });
      }
      if (tip.startsWith("ab-stage:")) {
        const sid = tip.slice(9);
        const st = changeSnap.stagesScoped.get(sid) || changeSnap.stages.get(sid);
        if (!st) return null;
        const rate = st.before ? `${st.d > 0 ? "+" : "−"}${Math.round((100 * Math.abs(st.d)) / st.before)}%` : "新增";
        return abTipHTML({
          title: st.name,
          tone: st.d < 0 ? "is-better" : "is-worse",
          big: signed(st.d),
          tag: rate,
          metaHTML: `<span>${fmt(st.before)} → ${fmt(st.after)}</span><span><b class="is-better">${st.better} 好</b> · <b class="is-worse">${st.worse} 差</b></span>`,
          top: st.top,
        });
      }
      return null;
    });
  }

  host.addEventListener("click", (e) => {
    const ref = e.target.closest("[data-compare-pair]");
    if (ref) {
      const rnd = rounds[state.round];
      actions.openCompare && actions.openCompare({ pair: ref.dataset.comparePair, round: rnd.id });
      return;
    }
    let action = e.target.closest("[data-act]");
    if (!action) {
      const wfLbl = e.target.closest(".ab-wf-label");
      const flowKey = wfLbl?.querySelector("b[data-flow]")?.dataset.flow || "";
      if (flowKey) {
        state.changeFlow = state.changeFlow === flowKey ? "" : flowKey;
        if (state.changeFlow) state.changeDir = "";
        repaintChangePane();
      }
      return;
    }
    const act = action.dataset.act;
    const rnd = rounds[state.round];
    if (act === "orbitBack") { if (orbitApi) orbitApi.up(); return; }
    if (act === "abcard") { setOverviewOpen(action.dataset.card); return; }
    if (act === "round") { pickRound(Number(action.dataset.i)); return; }
    if (act === "aborbit") {
      const side = action.dataset.side || "";
      if (!side || side === state.orbitSide || !sideReady(rnd, side)) return;
      state.orbitSide = side;
      state.orbit[side] = state.orbit[side] || {};
      host.querySelectorAll('.ab-orbit-pill[data-act="aborbit"]').forEach((b) => {
        b.setAttribute("aria-pressed", String(b.dataset.side === side));
      });
      showOrbitPane(null);
      mountOrbit(rnd, true);
      return;
    }
    if (act === "abcompare") {
      const side = action.dataset.side || "";
      if (!side || side === state.compareSide || !sideReady(rnd, side)) return;
      state.compareSide = side;
      state.metric = defaultMetric(rnd, side);
      state.changeFlow = "";
      state.changeStage = "";
      state.changeDir = "";
      state.cell = null;
      render();
      return;
    }
    if (act === "abflow") {
      const flowKey = action.dataset.flow || "";
      state.changeFlow = state.changeFlow === flowKey ? "" : flowKey;
      if (state.changeFlow) state.changeDir = "";
      repaintChangePane();
      return;
    }
    if (act === "abstage") {
      const sid = action.dataset.stage || "";
      state.changeStage = state.changeStage === sid ? "" : sid;
      repaintChangePane();
      return;
    }
    if (act === "abdir") {
      const dir = action.dataset.dir || "";
      state.changeDir = state.changeDir === dir ? "" : dir;
      if (state.changeDir) state.changeFlow = "";
      repaintChangePane();
      return;
    }
    if (act === "abclear") {
      state.changeFlow = "";
      state.changeStage = "";
      state.changeDir = "";
      repaintChangePane();
      return;
    }
    if (act === "metric") {
      const next = action.dataset.metric;
      if (!METRICS.some(([key]) => key === next) || action.disabled || !metricReady(rnd, next)) return;
      state.metric = next;
      state.cell = null;
      renderMatrix();
      return;
    }
    if (act === "abrow") {
      const node = mxNow?.view.rows[Number(action.dataset.ri)];
      if (!node?.children?.length) return;
      state.mxRows = [...state.mxRows, node.name];
      state.mxTrail = [...state.mxTrail, "r"];
      state.cell = null;
      renderMatrix(true);
      return;
    }
    if (act === "abcol") {
      const node = mxNow?.view.cols[Number(action.dataset.ci)];
      if (!node?.children?.length) return;
      state.mxCols = [...state.mxCols, node.prefix || node.name];
      state.mxTrail = [...state.mxTrail, "c"];
      state.cell = null;
      renderMatrix(true);
      return;
    }
    if (act === "abmx-back") {
      const axis = state.mxTrail.pop();
      if (axis === "r" && state.mxRows.length) state.mxRows = state.mxRows.slice(0, -1);
      else if (axis === "c" && state.mxCols.length) state.mxCols = state.mxCols.slice(0, -1);
      else if (state.mxCols.length) state.mxCols = state.mxCols.slice(0, -1);
      else if (state.mxRows.length) state.mxRows = state.mxRows.slice(0, -1);
      state.cell = null;
      renderMatrix(true);
      return;
    }
    if (act === "cell") {
      if (!mxNow) return;
      const { view } = mxNow;
      const total = action.dataset.ri === "total";
      const ri = Number(action.dataset.ri);
      const ci = Number(action.dataset.ci);
      const col = view.cols[ci];
      if (!col) return;
      if (total) {
        state.cell = { row: { name: "全部场景", all: true }, col: { name: col.name, prefix: col.prefix } };
      } else {
        const row = view.rows[ri];
        if (!row) return;
        state.cell = { row: rowScope(row), col: { name: col.name, prefix: col.prefix } };
      }
      renderMatrix();
    }
  });

  host.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" && e.key !== " ") return;
    const wf = e.target.closest?.('.ab-wf-col[data-act="abflow"]');
    if (!wf) return;
    e.preventDefault();
    const flowKey = wf.dataset.flow || "";
    state.changeFlow = state.changeFlow === flowKey ? "" : flowKey;
    if (state.changeFlow) state.changeDir = "";
    repaintChangePane();
  });

  host.addEventListener("pointerover", (e) => {
    const wfTarget = e.target.closest?.('.ab-wf-col[data-flow], .ab-wf-label, .ab-stage-col[data-stage], .ab-sbar-row[data-stage]');
    if (wfTarget && !state.changeFlow && !state.changeStage && !state.changeDir) {
      const hf = wfTarget.dataset.flow || wfTarget.querySelector?.("b[data-flow]")?.dataset.flow || "";
      const hs = wfTarget.dataset.stage || "";
      syncRankInteract(hf, hs);
    } else if (!e.target.closest?.("#abOverviewSide")) {
      syncRankInteract("", "");
    }
    const cell = e.target.closest(".cell[data-abmx]");
    const table = host.querySelector(".abmatrix");
    if (!table) return;
    if (!cell || cell.classList.contains("is-empty")) {
      table.querySelectorAll(".is-hl, .is-cur").forEach((x) => x.classList.remove("is-hl", "is-cur"));
      return;
    }
    const [ri, ci] = cell.dataset.abmx.split(":").map(Number);
    table.querySelectorAll(".is-hl, .is-cur").forEach((x) => x.classList.remove("is-hl", "is-cur"));
    table.querySelector(`.cell[data-abmx="${ri}:${ci}"]`)?.classList.add("is-cur");
    table.querySelectorAll(".rh").forEach((h, i) => h.classList.toggle("is-hl", i === ri));
    table.querySelectorAll(".mh").forEach((h, i) => h.classList.toggle("is-hl", i === ci));
    table.querySelectorAll(".rowtot").forEach((h, i) => h.classList.toggle("is-hl", i === ri));
    table.querySelectorAll(".coltot").forEach((h, i) => h.classList.toggle("is-hl", i === ci));
  });

  host.addEventListener("scroll", (e) => {
    const pane = e.target;
    if (!pane.classList || !pane.classList.contains("mx-scroll")) return;
    pane.classList.toggle("is-at-end", pane.scrollLeft + pane.clientWidth >= pane.scrollWidth - 2);
  }, true);

  host.addEventListener("pointerleave", () => syncRankInteract("", ""));

  const onResize = () => {
    if (!host.isConnected) {
      window.removeEventListener("resize", onResize);
      if (ro) ro.disconnect();
      return;
    }
    fitMatrix(host.querySelector(".abmatrix"));
  };
  window.addEventListener("resize", onResize);
  /* The card width changes on its own when it goes full screen, not only on a window resize. */
  let ro = null;
  if (typeof ResizeObserver === "function") {
    let lastWidth = host.getBoundingClientRect().width || 0;
    let refit = 0;
    ro = new ResizeObserver(() => {
      if (!host.isConnected) { ro.disconnect(); return; }
      const width = host.getBoundingClientRect().width || 0;
      if (Math.abs(width - lastWidth) < 8) return;
      lastWidth = width;
      clearTimeout(refit);
      refit = setTimeout(() => {
        if (!host.isConnected) return;
        fitMatrix(host.querySelector(".abmatrix"));
        mountOrbit(rounds[state.round], false);
      }, 160);
    });
    ro.observe(host);
  }
  render();
  return {
    setRound: pickRound,
    fit: () => fitMatrix(host.querySelector(".abmatrix")),
    destroy: () => {
      clearTimeout(overviewTimer);
      window.removeEventListener("resize", onResize);
      if (ro) ro.disconnect();
      if (roundsHost && onRoundsClick) roundsHost.removeEventListener("click", onRoundsClick);
      if (roundsHost && onRoundsInput) roundsHost.removeEventListener("input", onRoundsInput);
      if (roundsHost && onRoundsKeydown) roundsHost.removeEventListener("keydown", onRoundsKeydown);
      if (typeof document !== "undefined") {
        if (onDocPointerDown) document.removeEventListener("pointerdown", onDocPointerDown);
        if (onDocKeydown) document.removeEventListener("keydown", onDocKeydown, true);
      }
      cellTrendDrawer?.destroy();
    },
  };
}
