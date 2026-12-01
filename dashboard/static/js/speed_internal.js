/* 内部评估监控台: 紧凑槽位顶条、同图多任务速度趋势（色点联动）、单行排队条 + 统一 3 行翻页任务卡。 */
import { $, $$, esc, fmt, segmented, hideTip, uiScale } from "./core.js";

const CHART_PAD = { L: 44, R: 16, T: 14, B: 26 };
const SLOT_RING_C = 2 * Math.PI * 8;
const PAGE_SIZE = 6;
const MAX_CHART_TASKS = 5;

export const TASK_COLORS = [
  "#2563eb", // cobalt
  "#0d9488", // teal
  "#d97706", // amber
  "#e11d48", // crimson
  "#0284c7", // sky
  "#65a30d", // olive
];

const STATUS_META = {
  queued: { label: "排队中", tone: "warn" },
  preparing_bench: { label: "抽题中", tone: "live" },
  dispatching: { label: "下发中", tone: "live" },
  waiting_inference: { label: "推理中", tone: "live" },
  streaming: { label: "推评并行", tone: "live" },
  waiting_drop: { label: "待落盘", tone: "warn" },
  evaluating: { label: "评测中", tone: "live" },
  finalizing: { label: "收尾中", tone: "live" },
  cancelling: { label: "取消中", tone: "warn" },
  succeeded: { label: "已完成", tone: "ok" },
  completed_with_errors: { label: "部分失败", tone: "warn" },
  failed: { label: "已失败", tone: "bad" },
  cancelled: { label: "已取消", tone: "muted" },
};

const STAGE_LABEL = {
  queued: "排队",
  preparing_bench: "抽题",
  dispatching: "下发",
  waiting_inference: "推理",
  evaluating: "评测",
  finalizing: "收尾",
  recovery: "恢复",
  prepare: "准备",
  cancel: "取消",
};

const MODEL_SHORT = {
  aime_expert: "Expert",
  aime_fast: "Fast",
};

const TRACK_SHORT = {
  internal_eval: "训练中",
  rsi: "RSI",
};

const MODE_LABEL = {
  live: "实测",
  slice: "复用",
  answer_only: "仅答",
};

const FLIP_ICON = `<svg class="sp-flip-ico" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M2.5 5.5h9.5m0 0L9.5 3m2.5 2.5L9.5 8M13.5 10.5H4m0 0L6.5 8M4 10.5L6.5 13" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
const BACK_ICON = `<svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M9.75 4.25 6 8l3.75 3.75" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
const CHEV_ICON = `<svg class="spi-chev" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M4.5 6.25 8 9.75l3.5-3.5" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
const LINK_ICON = `<svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M6.5 3.5H4a1.5 1.5 0 0 0-1.5 1.5v7A1.5 1.5 0 0 0 4 13.5h7a1.5 1.5 0 0 0 1.5-1.5V9.5M9.5 2.5h4v4M13.5 2.5 7.5 8.5" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>`;

const num = (v) => (v == null || !Number.isFinite(Number(v)) ? "—" : fmt(Number(v)));
const rateText = (v) => (v == null || !Number.isFinite(Number(v)) ? "—" : fmt(Number(v), 1));
const pctInt = (v) => (v == null || !Number.isFinite(Number(v)) ? "—" : `${Math.round(Number(v))}%`);

export function fmtDuration(seconds) {
  if (seconds == null || !Number.isFinite(Number(seconds))) return "—";
  const s = Math.max(0, Math.round(Number(seconds)));
  if (s < 60) return `${s}s`;
  if (s < 3600) {
    const m = Math.floor(s / 60);
    const r = s % 60;
    return r ? `${m}m ${r}s` : `${m}m`;
  }
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  return m ? `${h}h ${m}m` : `${h}h`;
}

function clockTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "—" : d.toLocaleTimeString("zh-CN", { hour12: false });
}

function shortDateTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  const mm = String(d.getMonth() + 1).padStart(2, "0");
  const dd = String(d.getDate()).padStart(2, "0");
  const hh = String(d.getHours()).padStart(2, "0");
  const mi = String(d.getMinutes()).padStart(2, "0");
  return `${mm}-${dd} ${hh}:${mi}`;
}

function setText(root, id, value) {
  const el = $(`#${id}`, root);
  if (el) el.textContent = value;
}

function setHTML(root, id, html) {
  const el = $(`#${id}`, root);
  if (el) el.innerHTML = html;
}

function setRing(el, circ, ratio) {
  if (!el) return;
  const r = Math.max(0, Math.min(1, Number(ratio) || 0));
  el.setAttribute("stroke-dashoffset", (circ * (1 - r)).toFixed(2));
}

export function resolveRunDisplay(run) {
  const rawStatus = String(run?.status || "");
  if (run?.display_status && Array.isArray(run?.active_steps) && run.active_steps.length) {
    return { status: String(run.display_status), activeSteps: run.active_steps.map(Number) };
  }
  const infObj = run?.inference || {};
  const tmStatus = String(infObj.tm_status || "");
  const tmTot = Number(infObj.total_count) || Number(run?.total_targets) || 0;
  const tmDone = (Number(infObj.completed_count) || 0) + (Number(infObj.partial_count) || 0) + (Number(infObj.failed_count) || 0);
  const liveTot = Number(run?.live_cases) || 0;
  const liveDone = run?.live_done != null ? Number(run.live_done) : (Number(run?.ready) || 0);
  const livePend = Number(run?.pending) || 0;
  const liveInProg = Number(run?.in_progress) || 0;
  const infComplete = tmStatus === "completed" || tmStatus === "not_needed" || (tmTot > 0 && tmDone >= tmTot) || (Number(run?.inf_pct) >= 100);

  if (rawStatus === "waiting_inference") {
    if (liveTot > 0 && liveDone >= liveTot) return { status: "finalizing", activeSteps: [6] };
    if (infComplete) {
      return { status: (liveInProg > 0 || livePend === 0) ? "evaluating" : "waiting_drop", activeSteps: [5] };
    }
    if (liveDone > 0 || liveInProg > 0) return { status: "streaming", activeSteps: [4, 5] };
    return { status: "waiting_inference", activeSteps: [4] };
  }
  const stepNum = Number(run?.current_step) || (rawStatus === "queued" ? 1 : rawStatus === "preparing_bench" ? 2 : rawStatus === "dispatching" ? 3 : rawStatus === "evaluating" ? 5 : 6);
  return { status: rawStatus, activeSteps: [stepNum] };
}

function statusMeta(status) {
  return STATUS_META[String(status || "")] || { label: String(status || "—"), tone: "muted" };
}

function modelLabel(m) {
  return MODEL_SHORT[m] || m || "—";
}

function trackShortLabel(r) {
  return TRACK_SHORT[r?.eval_type] || r?.eval_type_label || r?.eval_type || "";
}

function stageTimingTip(timings) {
  const list = Array.isArray(timings) ? timings : [];
  const rows = list
    .filter((x) => (Number(x.seconds) || 0) > 0)
    .map((x) => `<div class="t-row">${esc(x.label || STAGE_LABEL[x.stage] || x.stage)}<b class="num">${esc(fmtDuration(x.seconds))}</b></div>`)
    .join("");
  return rows ? `<div class="t-head">阶段耗时</div>${rows}` : "";
}

export function internalShellHTML() {
  const cSlot = SLOT_RING_C.toFixed(2);
  return `<div class="bento sp-bento spi-bento">
    <article class="card spi-bar-card" style="--span:12">
      <div class="spi-bar">
        <div class="spi-bar-left">
          <h2>内部评估</h2>
          <div class="sp-model-pills spi-track-pills" id="spiTrackPills" role="tablist" aria-label="评测轨道筛选"></div>
        </div>
        <div class="spi-bar-stats" aria-label="并发与近7天摘要">
          <div class="spi-bstat">
            <svg class="spi-slot-ring" viewBox="0 0 20 20" aria-hidden="true">
              <g transform="rotate(-90 10 10)">
                <circle class="spi-slot-track" cx="10" cy="10" r="8"/>
                <circle class="spi-slot-arc" id="spiRingRun" cx="10" cy="10" r="8" stroke-dasharray="${cSlot}" stroke-dashoffset="${cSlot}"/>
              </g>
            </svg>
            <span class="spi-bstat-k">并发</span>
            <b class="num" id="spiSlotRun">—</b>
            <span class="spi-bstat-sep" aria-hidden="true">·</span>
            <span class="spi-bstat-k">排队</span>
            <b class="num" id="spiSlotQueue">—</b>
          </div>
          <span class="spi-bar-div" aria-hidden="true"></span>
          <div class="spi-bstat">
            <span class="spi-bstat-k">近 7 天</span>
            <b class="num" id="spiWeekRuns">—</b><span class="spi-bstat-u">轮</span>
            <span class="spi-bstat-sep" aria-hidden="true">·</span>
            <b class="num" id="spiWeekCases">—</b><span class="spi-bstat-u">case</span>
            <span class="spi-bstat-sep" aria-hidden="true">·</span>
            <span class="spi-bstat-k" id="spiWeekRate">成功率 —</span>
          </div>
        </div>
        <div class="sp-head-pills">
          <span class="sp-conn" id="spiState"><i></i><span id="spiStateText">读取中</span></span>
          <div class="seg sp-face-seg" id="spFaceSegInternal" role="group" aria-label="评测速度视图">
            <span class="seg-knob" aria-hidden="true"></span>
            <button type="button" data-value="daily" aria-pressed="false">日常评测</button>
            <button type="button" data-value="internal" aria-pressed="true">${FLIP_ICON}<span>内部评估</span><span class="sp-face-badge num" id="spInternalBadgeBack" hidden></span></button>
          </div>
          <button type="button" class="sp-conn is-quiet is-refresh" id="spiConn" title="立即刷新"><svg class="sp-conn-ico" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M13.2 8a5.2 5.2 0 1 1-1.4-3.55M13.2 2.8v2.6h-2.6" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg><span id="spiConnText">30s 实时</span></button>
        </div>
      </div>
    </article>

    <article class="card spi-chart-card" style="--span:12">
      <header class="card-head spi-chart-head">
        <h2>任务速度趋势</h2>
        <span class="spi-chart-unit">case/分</span>
        <span class="spi-scrub-readout num" id="spiScrubTime" aria-live="polite" aria-hidden="true"></span>
        <div class="sp-chart-tools">
          <div class="seg" id="spiRange" role="group" aria-label="历史窗口">
            <span class="seg-knob" aria-hidden="true"></span>
            <button type="button" data-value="900">15 分钟</button>
            <button type="button" data-value="3600">1 小时</button>
            <button type="button" data-value="21600">6 小时</button>
            <button type="button" data-value="86400">24 小时</button>
            <button type="button" data-value="172800">48 小时</button>
          </div>
        </div>
      </header>
      <div class="spi-task-legend" id="spiChartLegend" role="list" aria-label="任务曲线图例"></div>
      <div class="spi-task-picker" id="spiTaskPicker" hidden aria-label="其余任务曲线切换"></div>
      <div class="sp-chart-wrap" id="spiChartWrap">
        <svg class="sp-chart spi-chart" id="spiChart" viewBox="0 0 960 176" role="img" aria-label="各内部评估任务完成速率实时对比">
          <g class="sp-grid" id="spiGrid"></g>
          <g class="spi-lines" id="spiLines"></g>
          <line class="sp-hover-line spi-hover-line" id="spiHoverLine" x1="0" x2="0" y1="14" y2="150"></line>
          <g class="sp-axis" id="spiAxis"></g>
          <g id="spiPointLayer"></g>
        </svg>
        <div class="sp-chart-empty" id="spiChartEmpty" hidden>当前时间窗口暂无任务产出</div>
      </div>
    </article>

    <article class="card spi-runs-card" id="spiRunsCard" style="--span:12">
      <header class="card-head sp-date-card-head">
        <h2>评测记录</h2>
        <div class="sp-model-pills" id="spiRunFilters" role="group" aria-label="记录筛选"></div>
        <span class="sp-conn is-quiet end num" id="spiRunsBadge">—</span>
      </header>
      <div class="spi-queue-bar" id="spiQueueBar" hidden></div>
      <div class="spi-runs-body" id="spiRunsBody"><div class="spi-ev-empty">读取中…</div></div>
      <div class="spi-pager" id="spiPager" hidden></div>
    </article>
  </div>`;
}

function stageTimingInlineHTML(timings) {
  const items = (Array.isArray(timings) ? timings : [])
    .filter((x) => (Number(x.seconds) || 0) > 0)
    .map((x) => `<span><em>${esc(x.label || STAGE_LABEL[x.stage] || x.stage)}</em><b class="num">${esc(fmtDuration(x.seconds))}</b></span>`);
  return items.length ? `<div class="spi-focus-stages">${items.join(`<i aria-hidden="true">·</i>`)}</div>` : "";
}

function runProgressCounts(run) {
  const infPct = Math.max(0, Math.min(100, Number(run.inf_pct) || 0));
  const evalPct = Math.max(0, Math.min(100, Number(run.eval_pct) || 0));
  const failCnt = (Number(run.failed) || 0) + (Number(run.rejected) || 0);
  const infObj = run.inference || {};
  const infTot = Number(infObj.total_count) || Number(run.total_targets) || 0;
  const infDoneRaw = (Number(infObj.completed_count) || 0) + (Number(infObj.partial_count) || 0) + (Number(infObj.failed_count) || 0);
  const infDone = infTot > 0 ? Math.min(infTot, infDoneRaw) : infDoneRaw;
  const evalDenom = Number(run.live_cases) || Number(run.total_cases) || 0;
  const liveCands = Array.isArray(run.candidates) ? run.candidates.filter((c) => c.source_mode !== "slice") : [];
  const evalNum = Number(run.live_cases) > 0
    ? (run.live_done != null
      ? Number(run.live_done)
      : (run.live_ready != null
        ? Number(run.live_ready)
        : (liveCands.length
          ? liveCands.reduce((s, c) => s + (Number(c.ready) || 0) + (Number(c.failed) || 0) + (Number(c.rejected) || 0), 0)
          : Math.min(evalDenom, Number(run.ready) || 0))))
    : (Number(run.ready) || 0);
  return { infPct, evalPct, failCnt, infTot, infDone, evalDenom, evalNum };
}

export function drillHTML(run, { showStages = true } = {}) {
  const cands = Array.isArray(run.candidates) ? run.candidates : [];
  const timings = Array.isArray(run.stage_timings) ? run.stage_timings : [];
  const events = Array.isArray(run.events) ? run.events : [];

  const stageItems = showStages
    ? timings
        .filter((x) => (Number(x.seconds) || 0) > 0)
        .map((x) => `<span class="spi-st-item"><em>${esc(x.label || STAGE_LABEL[x.stage] || x.stage)}</em><b class="num">${esc(fmtDuration(x.seconds))}</b></span>`)
        .join("")
    : "";

  const candRows = cands.length
    ? cands.map((c) => {
        const pendCnt = Number(c.pending) || 0;
        const inProgCnt = Number(c.in_progress) || 0;
        const readyCnt = Number(c.ready) || 0;
        const failCnt = (Number(c.failed) || 0) + (Number(c.rejected) || 0);
        const pct = Math.max(0, Math.min(100, Number(c.ready_pct) || 0));
        return `<tr>
          <td><span class="spi-cand-cell"><span class="spi-cand-name">${esc(c.description || c.candidate_key)}</span>${c.is_baseline ? `<span class="spi-base-mark">基线</span>` : ""}</span></td>
          <td class="spi-mode-cell ${c.source_mode === "slice" ? "is-slice" : ""}">${esc(MODE_LABEL[c.source_mode] || c.source_mode || "—")}</td>
          <td class="num${pendCnt === 0 ? " is-zero" : ""}">${num(c.pending)}</td>
          <td class="num${inProgCnt > 0 ? " is-live" : " is-zero"}">${num(c.in_progress)}</td>
          <td class="num${readyCnt === 0 ? " is-zero" : ""}">${num(c.ready)}</td>
          <td class="num${failCnt > 0 ? " is-err" : " is-zero"}">${num(failCnt)}</td>
          <td class="num"><b class="spi-cand-pct num">${pct.toFixed(0)}%</b></td>
        </tr>`;
      }).join("")
    : `<tr><td colspan="7" class="empty">无候选数据</td></tr>`;

  const evRows = events.length
    ? events.map((ev) => {
        const lvl = String(ev.level || "info").toLowerCase();
        const tone = lvl === "error" ? "is-err" : (lvl === "warn" || lvl === "warning" ? "is-warn" : "");
        return `<div class="spi-ev-row ${tone}">
          <span class="spi-ev-dot" aria-hidden="true"><i></i></span>
          <time class="num">${esc(clockTime(ev.created_at))}</time>
          <span class="spi-ev-stage">${esc(STAGE_LABEL[ev.stage] || ev.stage || "—")}</span>
          <span class="spi-ev-msg">${esc(ev.message)}</span>
        </div>`;
      }).join("")
    : `<div class="spi-ev-empty">暂无事件</div>`;

  return `<div class="spi-drill">
    <div class="spi-drill-pane spi-drill-left">
      ${stageItems ? `<div class="spi-stage-metrics">${stageItems}</div>` : ""}
      <div class="md-table sp-table spi-cand-table">
        <table>
          <thead>
            <tr>
              <th>候选</th><th>模式</th><th class="num">待拉</th><th class="num">在途</th><th class="num">就绪</th><th class="num">失败</th><th class="num">进度</th>
            </tr>
          </thead>
          <tbody>${candRows}</tbody>
        </table>
      </div>
    </div>
    <div class="spi-drill-pane spi-drill-right">
      <div class="spi-ev-list">${evRows}</div>
    </div>
  </div>`;
}

export function queueBarHTML(queued) {
  const list = Array.isArray(queued) ? queued : [];
  if (!list.length) return "";
  const items = list.map((r) => {
    const title = r.title || r.version_tag || r.round_key;
    return `<span class="spi-qchip" data-spi-q="${esc(r.round_key)}">
      <b class="spi-qidx num">#${num(r.queue_position)}</b>
      <span class="spi-qname">${esc(title)}</span>
      <span class="spi-qmeta num">${num(r.total_targets)}×${num(r.candidate_count)} · ${fmtDuration(r.total_duration_s)}</span>
    </span>`;
  }).join("");
  return `<span class="spi-qbar-lbl"><i aria-hidden="true"></i>排队 <b class="num">${num(list.length)}</b></span>
    <div class="spi-qbar-list">${items}</div>`;
}

export function runCardHTML(run, { expanded = false, focused = false, color = "" } = {}) {
  const { status: dispStatus } = resolveRunDisplay(run);
  const meta = statusMeta(dispStatus);
  const { evalPct, failCnt, infTot, infDone, evalDenom, evalNum } = runProgressCounts(run);
  const title = run.title || run.version_tag || run.round_key;
  const metaText = [trackShortLabel(run), modelLabel(run.model)].filter(Boolean).join(" · ");
  const tcStyle = color ? ` style="--tc:${esc(color)}"` : "";
  const isOpen = expanded || focused;

  return `<article class="spi-card is-active ${color ? "has-color" : ""} ${isOpen ? "is-open" : ""}${focused ? " is-focused" : ""}" data-spi-run="${esc(run.round_key)}"${tcStyle}>
    <div class="spi-card-head"${focused ? "" : ` data-spi-toggle="${esc(run.round_key)}"`}>
      <div class="spi-card-id">
        <i class="spi-cdot${color ? " is-mapped" : ""}" aria-hidden="true"></i>
        <b class="spi-run-title">${esc(title)}</b>
      </div>
      <div class="spi-card-end">
        <span class="spi-st is-${meta.tone}"><i></i>${esc(meta.label)}</span>
        ${failCnt > 0 ? `<span class="spi-err-txt num">失败 ${num(failCnt)}</span>` : ""}
        <div class="spi-run-actions">
          <button type="button" class="spi-act-btn" data-spi-compare="${esc(run.round_key)}" title="在版本对比中查看" aria-label="在版本对比中查看">${LINK_ICON}</button>
          <button type="button" class="spi-act-btn spi-exp-btn" data-spi-toggle="${esc(run.round_key)}" aria-expanded="${isOpen ? "true" : "false"}" aria-label="${isOpen ? "收起详情" : "查看详情"}">${CHEV_ICON}</button>
        </div>
      </div>
    </div>
    <div class="spi-card-main">
      <div class="spi-hstats">
        <div class="spi-hstat"><span>推理</span><b class="num">${num(infDone)}/${num(infTot)}</b></div>
        <div class="spi-hstat is-primary"><span>评测</span><b class="num">${num(evalNum)}/${num(evalDenom)}<small>${pctInt(evalPct)}</small></b></div>
        <div class="spi-hstat"><span>速率</span><b class="num">${rateText(run.eval_rate_per_min)}/分</b></div>
      </div>
    </div>
    <div class="spi-card-foot">
      <span class="spi-foot-meta">${esc(metaText)}</span>
      <span class="spi-foot-right num">ETA <b>${fmtDuration(run.eta_seconds)}</b> · 已耗 <b>${fmtDuration(run.exec_duration_s)}</b></span>
    </div>
    ${isOpen ? drillHTML(run) : ""}
  </article>`;
}

export function historyCardHTML(r, { expanded = false, focused = false, color = "" } = {}) {
  const meta = statusMeta(r.status);
  const failCnt = (Number(r.failed) || 0) + (Number(r.rejected) || 0);
  const title = r.title || r.version_tag || r.round_key;
  const metaText = [trackShortLabel(r), modelLabel(r.model)].filter(Boolean).join(" · ");
  const tipHtml = stageTimingTip(r.stage_timings);
  const durEl = tipHtml
    ? `<b class="num spi-split-cell" data-tip-html="${esc(tipHtml)}">${fmtDuration(r.total_duration_s)}</b>`
    : `<b class="num">${fmtDuration(r.total_duration_s)}</b>`;
  const tcStyle = color ? ` style="--tc:${esc(color)}"` : "";
  const isOpen = expanded || focused;

  return `<article class="spi-card is-history ${color ? "has-color" : ""} ${isOpen ? "is-open" : ""}${focused ? " is-focused" : ""}" data-spi-run="${esc(r.round_key)}"${tcStyle}>
    <div class="spi-card-head"${focused ? "" : ` data-spi-toggle="${esc(r.round_key)}"`}>
      <div class="spi-card-id">
        <i class="spi-cdot${color ? " is-mapped" : ""}" aria-hidden="true"></i>
        <b class="spi-run-title">${esc(title)}</b>
      </div>
      <div class="spi-card-end">
        <span class="spi-st is-${meta.tone}"><i></i>${esc(meta.label)}</span>
        <div class="spi-run-actions">
          <button type="button" class="spi-act-btn" data-spi-compare="${esc(r.round_key)}" title="在版本对比中查看" aria-label="在版本对比中查看">${LINK_ICON}</button>
          <button type="button" class="spi-act-btn spi-exp-btn" data-spi-toggle="${esc(r.round_key)}" aria-expanded="${isOpen ? "true" : "false"}" aria-label="${isOpen ? "收起详情" : "查看详情"}">${CHEV_ICON}</button>
        </div>
      </div>
    </div>
    <div class="spi-card-main">
      <div class="spi-hstats">
        <div class="spi-hstat"><span>规模</span><b class="num">${num(r.total_targets)}×${num(r.candidate_count)}</b></div>
        <div class="spi-hstat"><span>总耗时</span>${durEl}</div>
        <div class="spi-hstat"><span>均速</span><b class="num">${r.eval_rate_per_min != null ? `${rateText(r.eval_rate_per_min)}/分` : "—"}</b></div>
      </div>
    </div>
    <div class="spi-card-foot">
      <span class="spi-foot-meta">${esc(metaText)}</span>
      <span class="spi-foot-right num">
        ${failCnt > 0 ? `<b class="spi-err-txt">异常 ${num(failCnt)}</b> · ` : ""}${esc(shortDateTime(r.finished_at || r.updated_at))}
      </span>
    </div>
    ${isOpen ? drillHTML(r) : ""}
  </article>`;
}

export function focusedTaskHTML(entry, { idx = 0, total = 1, prevKey = "", nextKey = "", color = "" } = {}) {
  const run = entry.run;
  const isActive = entry.kind === "active";
  const meta = isActive ? statusMeta(resolveRunDisplay(run).status) : statusMeta(run.status);
  const title = run.title || run.version_tag || run.round_key;
  const metaText = [trackShortLabel(run), modelLabel(run.model)].filter(Boolean).join(" · ");
  const tcStyle = color ? ` style="--tc:${esc(color)}"` : "";
  const stagesHTML = stageTimingInlineHTML(run.stage_timings);

  let failCnt = (Number(run.failed) || 0) + (Number(run.rejected) || 0);
  let metricsHTML = "";
  if (isActive) {
    const counts = runProgressCounts(run);
    failCnt = counts.failCnt;
    metricsHTML = `<div class="spi-focus-metrics is-active">
      <div class="spi-fkpi">
        <span class="spi-fkpi-k">推理</span>
        <b class="spi-fkpi-v num">${num(counts.infDone)}/${num(counts.infTot)}${counts.infTot > 0 ? `<small>${pctInt(counts.infPct)}</small>` : ""}</b>
      </div>
      <div class="spi-fkpi is-primary">
        <span class="spi-fkpi-k">评测</span>
        <b class="spi-fkpi-v num">${num(counts.evalNum)}/${num(counts.evalDenom)}<small class="is-accent">${pctInt(counts.evalPct)}</small></b>
      </div>
      <div class="spi-fkpi">
        <span class="spi-fkpi-k">当前速率</span>
        <b class="spi-fkpi-v num">${rateText(run.eval_rate_per_min)}<small>/分</small></b>
      </div>
      <div class="spi-fkpi">
        <span class="spi-fkpi-k">预计剩余</span>
        <b class="spi-fkpi-v num">${fmtDuration(run.eta_seconds)}</b>
      </div>
      <div class="spi-fkpi is-wide">
        <span class="spi-fkpi-k">已耗时</span>
        <div class="spi-fkpi-dur">
          <b class="spi-fkpi-v num">${fmtDuration(run.exec_duration_s)}</b>
          ${stagesHTML}
        </div>
      </div>
    </div>`;
  } else {
    metricsHTML = `<div class="spi-focus-metrics is-history">
      <div class="spi-fkpi">
        <span class="spi-fkpi-k">规模</span>
        <b class="spi-fkpi-v num">${num(run.total_targets)}×${num(run.candidate_count)}</b>
      </div>
      <div class="spi-fkpi">
        <span class="spi-fkpi-k">均速</span>
        <b class="spi-fkpi-v num">${run.eval_rate_per_min != null ? `${rateText(run.eval_rate_per_min)}<small>/分</small>` : "—"}</b>
      </div>
      <div class="spi-fkpi">
        <span class="spi-fkpi-k">完成时间</span>
        <b class="spi-fkpi-v num">${esc(shortDateTime(run.finished_at || run.updated_at))}${failCnt > 0 ? `<small class="is-err">异常 ${num(failCnt)}</small>` : ""}</b>
      </div>
      <div class="spi-fkpi is-wide">
        <span class="spi-fkpi-k">总耗时</span>
        <div class="spi-fkpi-dur">
          <b class="spi-fkpi-v num">${fmtDuration(run.total_duration_s)}</b>
          ${stagesHTML}
        </div>
      </div>
    </div>`;
  }

  const nav = total > 1
    ? `<div class="spi-focus-nav">
        <button type="button" class="spi-fnav-btn" data-spi-focus="${esc(prevKey)}"${prevKey ? "" : " disabled"}>上一条</button>
        <span class="spi-focus-pos num">${idx + 1} / ${total}</span>
        <button type="button" class="spi-fnav-btn" data-spi-focus="${esc(nextKey)}"${nextKey ? "" : " disabled"}>下一条</button>
      </div>`
    : "";

  return `<div class="spi-focus-view">
    <div class="spi-focus-bar">
      <button type="button" class="spi-back-btn" data-spi-unfocus>${BACK_ICON}<span>全部记录</span></button>
      ${nav}
    </div>
    <article class="spi-card spi-focus-card ${isActive ? "is-active" : "is-history"} ${color ? "has-color" : ""} is-open is-focused" data-spi-run="${esc(run.round_key)}"${tcStyle}>
      <div class="spi-focus-head">
        <div class="spi-focus-id">
          <i class="spi-cdot${color ? " is-mapped" : ""}" aria-hidden="true"></i>
          <b class="spi-focus-title">${esc(title)}</b>
          ${metaText ? `<span class="spi-focus-meta">${esc(metaText)}</span>` : ""}
        </div>
        <div class="spi-card-end">
          <span class="spi-st is-${meta.tone}"><i></i>${esc(meta.label)}</span>
          ${failCnt > 0 ? `<span class="spi-err-txt num">失败 ${num(failCnt)}</span>` : ""}
          <button type="button" class="spi-compare-btn" data-spi-compare="${esc(run.round_key)}">${LINK_ICON}<span>版本对比</span></button>
        </div>
      </div>
      ${metricsHTML}
      ${drillHTML(run, { showStages: false })}
    </article>
  </div>`;
}

export function historyCardsHTML(runs, expandedKeys = new Set(), colorMap = new Map()) {
  if (!runs.length) return `<div class="spi-ev-empty">暂无记录</div>`;
  return runs.map((r) => historyCardHTML(r, {
    expanded: expandedKeys.has(r.round_key),
    color: colorMap.get(r.round_key) || "",
  })).join("");
}

export function pagerHTML(page, totalPages, totalItems) {
  if (totalItems <= 0) return "";
  const pages = [];
  if (totalPages <= 7) {
    for (let i = 1; i <= totalPages; i++) pages.push(i);
  } else {
    pages.push(1);
    if (page > 3) pages.push("…");
    for (let i = Math.max(2, page - 1); i <= Math.min(totalPages - 1, page + 1); i++) pages.push(i);
    if (page < totalPages - 2) pages.push("…");
    pages.push(totalPages);
  }
  const btns = pages.map((p) => (p === "…"
    ? `<span class="spi-pg-dots">…</span>`
    : `<button type="button" class="spi-pg-btn num ${p === page ? "is-active" : ""}" data-spi-page="${p}" ${p === page ? 'aria-current="page"' : ""}>${p}</button>`)).join("");
  return `<span class="spi-pg-info num">第 ${page} / ${totalPages} 页 · 共 ${num(totalItems)} 条</span>
    <div class="spi-pg-nav">
      <button type="button" class="spi-pg-btn" data-spi-page="${Math.max(1, page - 1)}" ${page <= 1 ? "disabled" : ""}>上一页</button>
      ${btns}
      <button type="button" class="spi-pg-btn" data-spi-page="${Math.min(totalPages, page + 1)}" ${page >= totalPages ? "disabled" : ""}>下一页</button>
    </div>`;
}

export function buildInternalSpeedSamples(series, range, nowTs) {
  const span = Math.max(300, Number(range) || 3600);
  const now = Number(nowTs) || Math.floor(Date.now() / 1000);
  const bucketSec = span <= 3600 ? 60 : (span <= 21600 ? 300 : (span <= 86400 ? 900 : 1800));
  const curBucket = Math.floor(now / bucketSec) * bucketSec;
  const start = curBucket - span + bucketSec;

  const map = new Map();
  for (const row of (series || [])) {
    if (!Array.isArray(row) || row.length < 2) continue;
    const ts = Number(row[0]);
    if (!Number.isFinite(ts) || ts < start - bucketSec || ts > now + 60) continue;
    const b = Math.floor(ts / bucketSec) * bucketSec;
    const prev = map.get(b) || [0, 0];
    prev[0] += Number(row[1]) || 0;
    prev[1] += Number(row[2]) || 0;
    map.set(b, prev);
  }

  const samples = [];
  const bucketMins = bucketSec / 60;
  for (let t = start; t <= curBucket; t += bucketSec) {
    const val = map.get(t) || [0, 0];
    samples.push({
      t,
      ready: val[0],
      err: val[1],
      v1: +(val[0] / bucketMins).toFixed(2),
      v2: +(val[1] / bucketMins).toFixed(2),
    });
  }
  return { samples, plotStart: start, plotSpan: Math.max(bucketSec, curBucket - start) };
}

/* Build aligned multi-task rate curves on one shared time axis.
   When many tasks exist in the window (>5), keep Top 5 distinct foreground curves (always
   promoting focused/pinned and active runs) and aggregate the rest into one quiet dashed
   "其余 N 个任务" envelope so the chart stays faithful without turning into spaghetti. */
export function buildTaskSpeedSeries(data, range, nowTs, selectedTrack = "__all__", { promoteKeys = [] } = {}) {
  const span = Math.max(300, Number(range) || 3600);
  const now = Number(nowTs) || Math.floor(Date.now() / 1000);
  const bucketSec = span <= 3600 ? 60 : (span <= 21600 ? 300 : (span <= 86400 ? 900 : 1800));
  const curBucket = Math.floor(now / bucketSec) * bucketSec;
  const start = curBucket - span + bucketSec;
  const bucketMins = bucketSec / 60;
  const times = [];
  for (let t = start; t <= curBucket; t += bucketSec) times.push(t);

  const matchTrack = (et) => !selectedTrack || selectedTrack === "__all__" || et === selectedTrack;
  const activeRuns = (Array.isArray(data?.active_runs) ? data.active_runs : []).filter((r) => matchTrack(r.eval_type));
  const activeByKey = new Map(activeRuns.map((r) => [r.round_key, r]));
  const promotedSet = new Set((Array.isArray(promoteKeys) ? promoteKeys : []).filter(Boolean));

  const rawByRun = Array.isArray(data?.series_by_run) ? data.series_by_run.filter((x) => matchTrack(x.eval_type)) : [];
  const entries = [];
  const seenKeys = new Set();

  const bucketPoints = (pts) => {
    const map = new Map();
    let totalReady = 0;
    let totalErr = 0;
    let lastActiveTs = 0;
    for (const row of (pts || [])) {
      if (!Array.isArray(row) || row.length < 2) continue;
      const ts = Number(row[0]);
      if (!Number.isFinite(ts) || ts < start - bucketSec || ts > now + 60) continue;
      const b = Math.floor(ts / bucketSec) * bucketSec;
      const rc = Number(row[1]) || 0;
      const ec = Number(row[2]) || 0;
      const prev = map.get(b) || [0, 0];
      prev[0] += rc;
      prev[1] += ec;
      map.set(b, prev);
      totalReady += rc;
      totalErr += ec;
      if ((rc > 0 || ec > 0) && b > lastActiveTs) lastActiveTs = b;
    }
    const samples = times.map((t) => {
      const val = map.get(t) || [0, 0];
      return {
        t,
        ready: val[0],
        err: val[1],
        rate: +(val[0] / bucketMins).toFixed(2),
      };
    });
    return { samples, totalReady, totalErr, lastActiveTs };
  };

  for (const item of rawByRun) {
    const rk = String(item.round_key || "").trim();
    if (!rk || seenKeys.has(rk)) continue;
    const isActive = Boolean(item.is_active || activeByKey.has(rk));
    const built = bucketPoints(item.points);
    if (!isActive && built.totalReady === 0 && built.totalErr === 0) continue;
    seenKeys.add(rk);
    const liveRun = activeByKey.get(rk);
    const lastNonZero = [...built.samples].reverse().find((s) => s.rate > 0);
    entries.push({
      round_key: rk,
      title: liveRun?.title || item.title || rk,
      eval_type: item.eval_type || liveRun?.eval_type || "internal_eval",
      is_active: isActive,
      currentRate: liveRun?.eval_rate_per_min != null ? Number(liveRun.eval_rate_per_min) : (lastNonZero?.rate || 0),
      ...built,
    });
  }

  // Always include currently active runs even if their output in the window is 0 (so stalled runs show up!)
  for (const run of activeRuns) {
    if (seenKeys.has(run.round_key)) continue;
    seenKeys.add(run.round_key);
    entries.push({
      round_key: run.round_key,
      title: run.title || run.version_tag || run.round_key,
      eval_type: run.eval_type || "internal_eval",
      is_active: true,
      currentRate: run.eval_rate_per_min != null ? Number(run.eval_rate_per_min) : 0,
      samples: times.map((t) => ({ t, ready: 0, err: 0, rate: 0 })),
      totalReady: 0,
      totalErr: 0,
      lastActiveTs: 0,
    });
  }

  // Graceful fallback for older backends without series_by_run
  if (!entries.length) {
    const fallbackSeries = selectedTrack === "__all__"
      ? (data?.series || [])
      : (data?.series_by_type?.[selectedTrack] || []);
    const built = bucketPoints(fallbackSeries);
    if (built.totalReady > 0 || built.totalErr > 0) {
      const lastNonZero = [...built.samples].reverse().find((s) => s.rate > 0);
      entries.push({
        round_key: "__total__",
        title: "全部任务",
        eval_type: selectedTrack,
        is_active: activeRuns.length > 0,
        currentRate: lastNonZero?.rate || 0,
        ...built,
      });
    }
  }

  entries.sort((a, b) => (
    (promotedSet.has(b.round_key) ? 1 : 0) - (promotedSet.has(a.round_key) ? 1 : 0)
    || (b.is_active ? 1 : 0) - (a.is_active ? 1 : 0)
    || b.lastActiveTs - a.lastActiveTs
    || b.totalReady - a.totalReady
  ));

  const tasks = entries.slice(0, MAX_CHART_TASKS).map((entry, idx) => ({
    ...entry,
    color: TASK_COLORS[idx % TASK_COLORS.length],
  }));
  const overflowTasks = entries.slice(MAX_CHART_TASKS);

  let othersSeries = null;
  if (overflowTasks.length > 0) {
    let totalReady = 0;
    let totalErr = 0;
    const samples = times.map((t, idx) => {
      let ready = 0;
      let err = 0;
      for (const task of overflowTasks) {
        const s = task.samples[idx];
        if (s) { ready += s.ready; err += s.err; }
      }
      totalReady += ready;
      totalErr += err;
      return { t, ready, err, rate: +(ready / bucketMins).toFixed(2) };
    });
    const lastNonZero = [...samples].reverse().find((s) => s.rate > 0);
    othersSeries = {
      round_key: "__others__",
      title: `其余 ${overflowTasks.length} 个任务`,
      count: overflowTasks.length,
      is_active: overflowTasks.some((t) => t.is_active),
      is_others: true,
      color: "var(--muted)",
      currentRate: lastNonZero?.rate || 0,
      totalReady,
      totalErr,
      samples,
    };
  }

  const allSeries = othersSeries ? [...tasks, othersSeries] : tasks;
  const colorMap = new Map(tasks.map((t) => [t.round_key, t.color]));
  const maxRate = allSeries.reduce((mx, task) => (
    Math.max(mx, ...task.samples.map((s) => s.rate))
  ), 0);

  return {
    times,
    tasks,
    overflowTasks,
    othersSeries,
    allSeries,
    totalTasks: entries.length,
    colorMap,
    maxRate,
    plotStart: start,
    plotSpan: Math.max(bucketSec, curBucket - start),
  };
}

function niceAxisMax(rawMax, ticks = 4) {
  if (!rawMax || rawMax <= 0) return 4;
  const step = rawMax / ticks;
  const mag = 10 ** Math.floor(Math.log10(step));
  const norm = step / mag;
  const nice = norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 5 ? 5 : 10;
  return nice * mag * ticks;
}

/* Fritsch-Carlson clamped monotone cubic Bezier spline: silky curves that stay strictly
   monotonic between points so flat zero baselines never dip and peaks never overshoot. */
export function smoothCurvePath(pts) {
  const n = Array.isArray(pts) ? pts.length : 0;
  if (!n) return "";
  if (n === 1) return `M${pts[0].x.toFixed(1)},${pts[0].y.toFixed(1)}`;
  if (n === 2) return `M${pts[0].x.toFixed(1)},${pts[0].y.toFixed(1)} L${pts[1].x.toFixed(1)},${pts[1].y.toFixed(1)}`;
  const dx = new Array(n - 1);
  const m = new Array(n - 1);
  for (let i = 0; i < n - 1; i++) {
    dx[i] = pts[i + 1].x - pts[i].x;
    m[i] = dx[i] > 0 ? (pts[i + 1].y - pts[i].y) / dx[i] : 0;
  }
  const t = new Array(n);
  t[0] = m[0];
  t[n - 1] = m[n - 2];
  for (let i = 1; i < n - 1; i++) {
    if (m[i - 1] * m[i] <= 0) {
      t[i] = 0;
    } else {
      const w1 = 2 * dx[i] + dx[i - 1];
      const w2 = dx[i] + 2 * dx[i - 1];
      t[i] = (w1 + w2) / (w1 / m[i - 1] + w2 / m[i]);
    }
  }
  for (let i = 0; i < n - 1; i++) {
    if (Math.abs(m[i]) < 1e-9) {
      t[i] = 0;
      t[i + 1] = 0;
    } else {
      const a = t[i] / m[i];
      const b = t[i + 1] / m[i];
      const r2 = a * a + b * b;
      if (r2 > 9) {
        const tau = 3 / Math.sqrt(r2);
        t[i] = tau * a * m[i];
        t[i + 1] = tau * b * m[i];
      }
    }
  }
  let d = `M${pts[0].x.toFixed(1)},${pts[0].y.toFixed(1)}`;
  for (let i = 0; i < n - 1; i++) {
    const h = dx[i] / 3;
    const cx1 = pts[i].x + h;
    const cy1 = pts[i].y + t[i] * h;
    const cx2 = pts[i + 1].x - h;
    const cy2 = pts[i + 1].y - t[i + 1] * h;
    d += ` C${cx1.toFixed(1)},${cy1.toFixed(1)} ${cx2.toFixed(1)},${cy2.toFixed(1)} ${pts[i + 1].x.toFixed(1)},${pts[i + 1].y.toFixed(1)}`;
  }
  return d;
}

function axisLabel(back, plotSpan) {
  if (back <= 0) return "现在";
  if (plotSpan <= 3600) return `-${Math.round(back / 60)}m`;
  return `-${Math.round(back / 3600)}h`;
}

function syncTaskHighlight(root, state) {
  const focusKey = state.hoverTask || state.focusedKey || state.pinnedTask || "";
  const chart = $("#spiChart", root);
  const legend = $("#spiChartLegend", root);
  chart?.classList?.toggle("has-focus", Boolean(focusKey));
  legend?.classList?.toggle("has-focus", Boolean(focusKey));
  $$("[data-spi-line]", root).forEach((el) => {
    const match = focusKey && el.dataset.spiLine === focusKey;
    el.classList.toggle("is-hl", Boolean(match));
    el.classList.toggle("is-dim", Boolean(focusKey && !match));
  });
  $$("[data-spi-legend]", root).forEach((el) => {
    const k = el.dataset.spiLegend;
    el.classList.toggle("is-hl", Boolean(focusKey && k === focusKey));
    el.classList.toggle("is-pinned", Boolean((state.focusedKey || state.pinnedTask) && k === (state.focusedKey || state.pinnedTask)));
    el.classList.toggle("is-dim", Boolean(focusKey && k !== focusKey));
  });
  $$(".spi-card[data-spi-run]", root).forEach((el) => {
    const match = focusKey && el.dataset.spiRun === focusKey;
    el.classList.toggle("is-linked", Boolean(match));
  });
}

function drawInternalChart(root, state) {
  const svg = $("#spiChart", root);
  if (!svg) return;
  const data = state.data;
  const nowTs = data?.now_epoch || Math.floor(Date.now() / 1000);
  const promoteKeys = [state.focusedKey, state.promotedTask, state.pinnedTask].filter((k) => k && k !== "__others__");
  const built = buildTaskSpeedSeries(data, state.range, nowTs, state.selectedTrack, { promoteKeys });
  state.chartModel = built;
  state.taskColors = built.colorMap;

  const hasPoints = built.allSeries.some((t) => t.totalReady > 0 || t.totalErr > 0);
  const emptyEl = $("#spiChartEmpty", root);
  if (emptyEl) emptyEl.hidden = hasPoints;

  // Render single-row multi-task legend chips + compact overflow picker when >5 tasks
  const legendItems = built.tasks.map((t) => {
    const rest = rateText(t.currentRate);
    return `
    <button type="button" class="spi-tleg${t.is_active ? " is-live" : ""}${state.pinnedTask === t.round_key ? " is-pinned" : ""}" data-spi-legend="${esc(t.round_key)}" style="--tc:${esc(t.color)}" role="listitem">
      <i aria-hidden="true"></i>
      <span class="spi-tleg-name">${esc(t.title)}</span>
      <b class="spi-tleg-rate num" data-spi-rate="${esc(t.round_key)}" data-rest-rate="${esc(rest)}">${rest}/分</b>
    </button>
  `;
  });
  if (built.othersSeries) {
    const restOthers = rateText(built.othersSeries.currentRate);
    legendItems.push(`
      <button type="button" class="spi-tleg is-others${state.othersOpen ? " is-open" : ""}" data-spi-legend="__others__" data-spi-others-toggle aria-expanded="${state.othersOpen ? "true" : "false"}" role="listitem">
        <i aria-hidden="true"></i>
        <span class="spi-tleg-name">其余 ${num(built.othersSeries.count)} 个任务</span>
        <b class="spi-tleg-rate num" data-spi-rate="__others__" data-rest-rate="${esc(restOthers)}">${restOthers}/分</b>
        <span class="spi-tleg-caret" aria-hidden="true">▾</span>
      </button>
    `);
  }
  setHTML(root, "spiChartLegend", legendItems.join(""));
  state.scrubIdx = -1;
  $("#spiHoverLine", root)?.classList?.remove("is-on");
  const scrubTimeEl = $("#spiScrubTime", root);
  if (scrubTimeEl) {
    scrubTimeEl.classList?.remove("is-on");
    scrubTimeEl.setAttribute?.("aria-hidden", "true");
  }
  $("#spiChartLegend", root)?.classList?.remove("is-scrubbing");

  const pickerEl = $("#spiTaskPicker", root);
  if (pickerEl) {
    if (!built.overflowTasks.length) state.othersOpen = false;
    pickerEl.hidden = !state.othersOpen || !built.overflowTasks.length;
    pickerEl.innerHTML = built.overflowTasks.length
      ? built.overflowTasks.map((t) => `
          <button type="button" class="spi-tpick-item" data-spi-promote="${esc(t.round_key)}">
            <span class="spi-tpick-name">${esc(t.title)}</span>
            <span class="spi-tpick-meta num">${num(t.totalReady)} case · ${rateText(t.currentRate)}/分</span>
          </button>
        `).join("")
      : "";
  }

  const s = uiScale();
  const rect = typeof svg.getBoundingClientRect === "function" ? svg.getBoundingClientRect() : null;
  const W = Math.max(Math.round(320 * s), Math.round(rect?.width || 960 * s));
  const H = Math.max(Math.round(140 * s), Math.round(rect?.height || 176 * s));
  const L = Math.round(CHART_PAD.L * s);
  const R = Math.round(CHART_PAD.R * s);
  const T = Math.round(CHART_PAD.T * s);
  const B = Math.round(CHART_PAD.B * s);
  state.chartW = W;
  state.chartH = H;
  state.chartPad = { L, R, T, B };
  svg.setAttribute?.("viewBox", `0 0 ${W} ${H}`);
  const hoverLine = $("#spiHoverLine", root);
  if (hoverLine) {
    hoverLine.setAttribute("y1", String(T));
    hoverLine.setAttribute("y2", String(H - B));
  }
  const pw = W - L - R;
  const ph = H - T - B;
  const maxVal = niceAxisMax(Math.max(1, built.maxRate));
  state.chartMaxVal = maxVal;

  const xOf = (t) => L + ((t - built.plotStart) / built.plotSpan) * pw;
  const yOf = (v) => T + ph - (Math.max(0, v) / maxVal) * ph;

  const gridLines = [];
  const axisLabels = [];
  for (let i = 0; i <= 4; i++) {
    const val = (maxVal / 4) * i;
    const y = yOf(val).toFixed(1);
    gridLines.push(`<line x1="${L}" x2="${W - R}" y1="${y}" y2="${y}"/>`);
    axisLabels.push(`<text x="${L - 8}" y="${Number(y) + 4}" text-anchor="end">${fmt(val, maxVal < 4 ? 1 : 0)}</text>`);
  }
  const vCount = 4;
  for (let i = 0; i <= vCount; i++) {
    const frac = i / vCount;
    const x = (L + frac * pw).toFixed(1);
    const back = built.plotSpan * (1 - frac);
    if (i > 0 && i < vCount) gridLines.push(`<line class="sp-grid-v" x1="${x}" x2="${x}" y1="${T}" y2="${H - B}"/>`);
    axisLabels.push(`<text x="${x}" y="${H - 6}" text-anchor="${i === 0 ? "start" : i === vCount ? "end" : "middle"}">${axisLabel(back, built.plotSpan)}</text>`);
  }
  setHTML(root, "spiGrid", gridLines.join(""));
  setHTML(root, "spiAxis", axisLabels.join(""));

  if (!hasPoints) {
    setHTML(root, "spiLines", "");
    setHTML(root, "spiPointLayer", "");
    return;
  }

  const baseY = (T + ph).toFixed(1);
  const singleTask = built.allSeries.length === 1;
  // Draw quiet aggregate "其余 N 个任务" behind foreground colored curves
  const orderedDraw = built.othersSeries ? [built.othersSeries, ...built.tasks] : built.tasks;
  const linesHTML = orderedDraw.map((task) => {
    const coords = task.samples.map((s) => ({ x: xOf(s.t), y: yOf(s.rate) }));
    const d = smoothCurvePath(coords);
    const isOthers = Boolean(task.is_others);
    const area = singleTask && !isOthers && coords.length
      ? `<path class="spi-task-area" d="${d} L${coords[coords.length - 1].x.toFixed(1)},${baseY} L${coords[0].x.toFixed(1)},${baseY} Z" style="fill:${esc(task.color)}"/>`
      : "";
    const lastPt = task.samples[task.samples.length - 1];
    const endDot = !isOthers && task.is_active && lastPt
      ? `<circle class="spi-end-dot" cx="${xOf(lastPt.t).toFixed(1)}" cy="${yOf(lastPt.rate).toFixed(1)}" r="3.5" style="fill:${esc(task.color)}"/>`
      : "";
    const errDots = !isOthers
      ? task.samples
          .filter((s) => s.err > 0)
          .map((s) => `<circle class="spi-err-dot" cx="${xOf(s.t).toFixed(1)}" cy="${yOf(s.rate).toFixed(1)}" r="2.6"/>`)
          .join("")
      : "";
    return `<g class="spi-task-g${task.is_active ? " is-live" : ""}${isOthers ? " is-others" : ""}" data-spi-line="${esc(task.round_key)}">
      ${area}
      <path class="spi-task-line${isOthers ? " is-others" : ""}" d="${d}"${isOthers ? "" : ` style="stroke:${esc(task.color)}"`}/>
      ${errDots}
      ${endDot}
    </g>`;
  }).join("");
  const dotsHTML = orderedDraw.map((task) => {
    const isOthers = Boolean(task.is_others);
    return `<circle class="sp-point spi-scrub-dot${isOthers ? " is-others" : ""}" data-spi-dot="${esc(task.round_key)}" cx="0" cy="0" r="${isOthers ? "3" : "3.5"}" style="fill:${isOthers ? "var(--muted)" : esc(task.color)}" opacity="0"/>`;
  }).join("");
  setHTML(root, "spiLines", linesHTML);
  setHTML(root, "spiPointLayer", dotsHTML);
  syncTaskHighlight(root, state);
}

/* Calm Stageshow chart scrub: hairline + persistent dots glide along buckets while live
   readouts dock steadily in the header badge and legend chips (zero jumping tooltip box). */
function handleInternalChartMove(event, root, state) {
  const svg = $("#spiChart", root);
  const model = state.chartModel;
  if (!svg || !model || !model.times.length || !model.allSeries.length) return;
  const rect = svg.getBoundingClientRect();
  if (!rect.width) return;
  const W = state.chartW || 960;
  const H = state.chartH || 176;
  const rx = ((event.clientX - rect.left) / rect.width) * W;
  const { L, R, T, B } = state.chartPad || CHART_PAD;
  const pw = W - L - R;
  const ph = H - T - B;
  const clamped = Math.max(L, Math.min(W - R, rx));
  const targetT = model.plotStart + ((clamped - L) / pw) * model.plotSpan;

  let bestIdx = 0;
  let bestD = Infinity;
  for (let i = 0; i < model.times.length; i++) {
    const d = Math.abs(model.times[i] - targetT);
    if (d < bestD) { bestD = d; bestIdx = i; }
  }
  if (state.scrubIdx === bestIdx) return;
  state.scrubIdx = bestIdx;

  const t = model.times[bestIdx];
  const maxVal = state.chartMaxVal || niceAxisMax(Math.max(1, model.maxRate));
  const cx = L + ((t - model.plotStart) / model.plotSpan) * pw;
  const focusKey = state.hoverTask || state.focusedKey || state.pinnedTask || "";

  const hoverLine = $("#spiHoverLine", root);
  if (hoverLine) {
    hoverLine.setAttribute("x1", cx.toFixed(1));
    hoverLine.setAttribute("x2", cx.toFixed(1));
    hoverLine.classList?.add("is-on");
  }

  let totalRate = 0;
  let totalErr = 0;
  const sampleByKey = new Map();
  for (const task of model.allSeries) {
    const s = task.samples[bestIdx] || { rate: 0, ready: 0, err: 0 };
    sampleByKey.set(task.round_key, { task, ...s });
    totalRate += Number(s.rate) || 0;
    totalErr += Number(s.err) || 0;
  }

  $$("[data-spi-dot]", root).forEach((dot) => {
    const row = sampleByKey.get(dot.dataset.spiDot);
    if (!row) { dot.setAttribute("opacity", "0"); return; }
    const cy = T + ph - (Math.max(0, row.rate) / maxVal) * ph;
    dot.setAttribute("cx", cx.toFixed(1));
    dot.setAttribute("cy", cy.toFixed(1));
    const active = row.rate > 0 || row.err > 0 || (focusKey && focusKey === row.task.round_key);
    const dim = Boolean(focusKey && focusKey !== row.task.round_key);
    dot.setAttribute("opacity", active ? (dim ? "0.35" : "1") : "0");
  });

  const dt = new Date(t * 1000).toLocaleTimeString("zh-CN", { hour12: false, hour: "2-digit", minute: "2-digit" });
  const scrubTimeEl = $("#spiScrubTime", root);
  if (scrubTimeEl) {
    const ratePart = totalRate > 0 ? `共 ${rateText(totalRate)}/分` : (totalErr > 0 ? "0.0/分" : "无产出");
    const errPart = totalErr > 0 ? ` · 错 ${num(totalErr)}` : "";
    scrubTimeEl.textContent = `${dt} · ${ratePart}${errPart}`;
    scrubTimeEl.setAttribute("aria-hidden", "false");
    scrubTimeEl.classList?.add("is-on");
  }

  const legend = $("#spiChartLegend", root);
  legend?.classList?.add("is-scrubbing");
  $$("[data-spi-legend]", root).forEach((chip) => {
    const k = chip.dataset.spiLegend;
    const row = sampleByKey.get(k);
    const rateEl = chip.querySelector?.("[data-spi-rate]");
    if (row && rateEl) {
      rateEl.textContent = `${rateText(row.rate)}/分`;
    }
    chip.classList?.toggle("is-scrub-zero", Boolean(!row || (row.rate === 0 && row.err === 0)));
  });
}

function handleInternalChartLeave(root, state) {
  if (state) state.scrubIdx = -1;
  $("#spiHoverLine", root)?.classList?.remove("is-on");
  $$("[data-spi-dot]", root).forEach((dot) => dot.setAttribute("opacity", "0"));
  const scrubTimeEl = $("#spiScrubTime", root);
  if (scrubTimeEl) {
    scrubTimeEl.classList?.remove("is-on");
    scrubTimeEl.setAttribute?.("aria-hidden", "true");
  }
  const legend = $("#spiChartLegend", root);
  legend?.classList?.remove("is-scrubbing");
  $$("[data-spi-legend]", root).forEach((chip) => {
    chip.classList?.remove("is-scrub-zero");
    const rateEl = chip.querySelector?.("[data-spi-rate]");
    if (rateEl && rateEl.dataset?.restRate != null) {
      rateEl.textContent = `${rateEl.dataset.restRate}/分`;
    }
  });
}

function filterByTrack(runs, track) {
  if (!track || track === "__all__") return runs || [];
  return (runs || []).filter((r) => r.eval_type === track);
}

export function createInternalState() {
  return {
    data: null,
    selectedTrack: "__all__",
    filterModel: "__all__",
    filterStatus: "__all__",
    page: 1,
    pageSize: PAGE_SIZE,
    range: 3600,
    rangeSeg: null,
    focusedKey: "",
    promotedTask: "",
    othersOpen: false,
    hoverTask: "",
    pinnedTask: "",
    scrubIdx: -1,
    taskColors: new Map(),
    chartModel: null,
    chartMaxVal: 4,
    chartRO: null,
  };
}

export function applyInternalData(root, data, state) {
  state.data = data;
  if (!root || !data) return;

  const slots = data.slots || {};
  const maxConc = Number(slots.max_concurrent) || 3;
  const maxQueue = Number(slots.max_queued) || 20;
  const allActive = Array.isArray(data.active_runs) ? data.active_runs : [];
  const allQueued = Array.isArray(data.queued_runs) ? data.queued_runs : [];
  const allHistory = Array.isArray(data.history_runs) ? data.history_runs : [];

  const evalTypes = Array.isArray(data.eval_types) ? data.eval_types : [];
  const trackCounts = new Map();
  for (const r of [...allActive, ...allQueued, ...allHistory]) {
    trackCounts.set(r.eval_type, (trackCounts.get(r.eval_type) || 0) + 1);
  }
  const pillsHTML = [
    `<button type="button" class="sp-model-pill ${state.selectedTrack === "__all__" ? "is-active" : ""}" data-spi-track="__all__">全部<em>${num(allActive.length + allQueued.length + allHistory.length)}</em></button>`,
    ...evalTypes.map((et) => {
      const cnt = trackCounts.get(et.key) || 0;
      return `<button type="button" class="sp-model-pill ${state.selectedTrack === et.key ? "is-active" : ""}" data-spi-track="${esc(et.key)}">${esc(et.label)}<em>${num(cnt)}</em></button>`;
    }),
  ].join("");
  setHTML(root, "spiTrackPills", pillsHTML);

  const active = filterByTrack(allActive, state.selectedTrack);
  const queued = filterByTrack(allQueued, state.selectedTrack);
  const history = filterByTrack(allHistory, state.selectedTrack);

  // Top live status pill
  const stEl = $("#spiState", root);
  const runningCnt = active.length;
  const queuedCnt = queued.length;
  if (stEl) {
    if (!data.ok) {
      stEl.className = "sp-conn is-bad";
      setText(root, "spiStateText", "读取异常");
    } else if (runningCnt > 0) {
      stEl.className = "sp-conn is-ok is-live";
      setText(root, "spiStateText", `运行中 · ${runningCnt}`);
    } else if (queuedCnt > 0) {
      stEl.className = "sp-conn is-warn";
      setText(root, "spiStateText", `排队中 · ${queuedCnt}`);
    } else {
      stEl.className = "sp-conn is-ok";
      setText(root, "spiStateText", "空闲");
    }
  }

  // Inline slot ring & 7-day summary in top strip
  const gRun = Number(slots.running) || 0;
  const gQueue = Number(slots.queued) || 0;
  setRing($("#spiRingRun", root), SLOT_RING_C, maxConc > 0 ? gRun / maxConc : 0);
  setText(root, "spiSlotRun", `${gRun}/${maxConc}`);
  setText(root, "spiSlotQueue", `${gQueue}/${maxQueue}`);

  const sumObj = data.summary || {};
  const byEt = sumObj.by_eval_type || {};
  let weekFin = 0;
  let weekSuc = 0;
  let weekNonCancel = 0;
  let weekReady = 0;
  if (state.selectedTrack === "__all__") {
    weekFin = Number(sumObj.finished_runs_7d) || 0;
    weekReady = Number(sumObj.ready_cases_7d) || 0;
    for (const v of Object.values(byEt)) {
      weekSuc += (Number(v.succeeded_runs) || 0) + (Number(v.partial_runs) || 0);
      weekNonCancel += Math.max(0, (Number(v.finished_runs) || 0) - (Number(v.cancelled_runs) || 0));
    }
  } else {
    const v = byEt[state.selectedTrack] || {};
    weekFin = Number(v.finished_runs) || 0;
    weekSuc = (Number(v.succeeded_runs) || 0) + (Number(v.partial_runs) || 0);
    weekNonCancel = Math.max(0, weekFin - (Number(v.cancelled_runs) || 0));
    weekReady = Number(v.ready_cases) || 0;
  }
  const weekRateStr = weekNonCancel > 0 ? `${fmt((weekSuc / weekNonCancel) * 100, 1)}%` : "—";
  setText(root, "spiWeekRuns", num(weekFin));
  setText(root, "spiWeekCases", num(weekReady));
  setText(root, "spiWeekRate", `成功率 ${weekRateStr}`);

  // Draw multi-task chart FIRST so taskColors are ready for card dots
  drawInternalChart(root, state);

  // Compact single-line queue strip (queued runs no longer waste full grid cards!)
  const qBar = $("#spiQueueBar", root);
  if (qBar) {
    qBar.hidden = queued.length === 0;
    qBar.innerHTML = queueBarHTML(queued);
  }

  // Task cards (active + history only, uniform 3-row layout, paginated)
  const merged = [
    ...active.map((r) => ({ kind: "active", run: r })),
    ...history.map((r) => ({ kind: "history", run: r })),
  ];
  const models = Array.from(new Set(merged.map((x) => x.run.model).filter(Boolean))).sort();
  const filterHTML = [
    `<button type="button" class="sp-model-pill ${state.filterModel === "__all__" ? "is-active" : ""}" data-spi-rmodel="__all__">全部模型</button>`,
    ...models.map((m) => `<button type="button" class="sp-model-pill ${state.filterModel === m ? "is-active" : ""}" data-spi-rmodel="${esc(m)}">${esc(modelLabel(m))}</button>`),
    `<span class="spi-fsep" aria-hidden="true"></span>`,
    ...([
      ["__all__", "全部状态"],
      ["__active__", "运行中"],
      ["succeeded", "已完成"],
      ["completed_with_errors", "部分失败"],
      ["failed", "已失败"],
    ].map(([k, lbl]) => `<button type="button" class="sp-model-pill ${state.filterStatus === k ? "is-active" : ""}" data-spi-rstatus="${esc(k)}">${esc(lbl)}</button>`)),
  ].join("");
  setHTML(root, "spiRunFilters", filterHTML);

  const filtered = merged.filter(({ kind, run }) => {
    if (state.filterModel !== "__all__" && run.model !== state.filterModel) return false;
    if (state.filterStatus === "__active__") return kind === "active";
    if (state.filterStatus !== "__all__") return run.status === state.filterStatus;
    return true;
  });

  const pageSize = Math.max(1, Number(state.pageSize) || PAGE_SIZE);
  const totalItems = filtered.length;
  const totalPages = Math.max(1, Math.ceil(totalItems / pageSize));
  state.page = Math.max(1, Math.min(totalPages, Number(state.page) || 1));
  const startIdx = (state.page - 1) * pageSize;
  const pageSlice = filtered.slice(startIdx, startIdx + pageSize);

  const badgeParts = [];
  if (runningCnt > 0) badgeParts.push(`${runningCnt} 运行`);
  if (queuedCnt > 0) badgeParts.push(`${queuedCnt} 排队`);
  if (!badgeParts.length) badgeParts.push("空闲");
  badgeParts.push(`共 ${num(totalItems)} 条`);
  setText(root, "spiRunsBadge", badgeParts.join(" · "));

  const colorMap = state.taskColors || new Map();
  const focusIdx = state.focusedKey
    ? filtered.findIndex((x) => x.run.round_key === state.focusedKey)
    : -1;
  if (state.focusedKey && focusIdx < 0) state.focusedKey = "";

  const pagerEl = $("#spiPager", root);
  if (focusIdx >= 0) {
    const entry = filtered[focusIdx];
    const prevKey = focusIdx > 0 ? filtered[focusIdx - 1].run.round_key : "";
    const nextKey = focusIdx < filtered.length - 1 ? filtered[focusIdx + 1].run.round_key : "";
    if (qBar) qBar.hidden = true;
    setHTML(
      root,
      "spiRunsBody",
      focusedTaskHTML(entry, {
        idx: focusIdx,
        total: filtered.length,
        prevKey,
        nextKey,
        color: colorMap.get(entry.run.round_key) || "",
      }),
    );
    if (pagerEl) pagerEl.hidden = true;
  } else {
    const cards = pageSlice.map(({ kind, run }) => {
      const color = colorMap.get(run.round_key) || "";
      if (kind === "active") return runCardHTML(run, { expanded: false, color });
      return historyCardHTML(run, { expanded: false, color });
    });
    setHTML(
      root,
      "spiRunsBody",
      cards.length
        ? `<div class="spi-card-grid">${cards.join("")}</div>`
        : `<div class="spi-ev-empty">暂无记录</div>`,
    );
    if (pagerEl) {
      pagerEl.hidden = totalItems <= 0;
      pagerEl.innerHTML = pagerHTML(state.page, totalPages, totalItems);
    }
  }
  syncTaskHighlight(root, state);
}

export function wireInternalControls(root, state, { onRefresh, onOpenCompare } = {}) {
  const rangeEl = $("#spiRange", root);
  if (rangeEl) {
    state.rangeSeg = segmented(rangeEl, (v) => {
      state.range = Number(v) || 3600;
      if (state.data) applyInternalData(root, state.data, state);
      handleInternalChartLeave(root, state);
    });
    state.rangeSeg.set(String(state.range), { silent: true });
  }

  const chart = $("#spiChart", root);
  if (chart) {
    chart.addEventListener("pointermove", (e) => handleInternalChartMove(e, root, state));
    chart.addEventListener("pointerleave", () => handleInternalChartLeave(root, state));
    if (typeof ResizeObserver === "function") {
      state.chartRO?.disconnect();
      let raf = 0;
      state.chartRO = new ResizeObserver(() => {
        if (raf) return;
        raf = requestAnimationFrame(() => {
          raf = 0;
          if (state.data) drawInternalChart(root, state);
        });
      });
      state.chartRO.observe(chart);
    }
  }

  if (!root._spiWired) {
    root._spiWired = true;
    // Legend hover focus stays strictly inside the legend bar (container-level leave with
    // short settle so sliding across chip gaps or hovering task cards below never strobes).
    let legLeaveTimer = 0;
    const legendEl = $("#spiChartLegend", root);
    if (legendEl) {
      legendEl.addEventListener("pointerover", (e) => {
        const leg = e.target.closest("[data-spi-legend]");
        if (!leg) return;
        clearTimeout(legLeaveTimer);
        const k = leg.dataset.spiLegend || "";
        if (state.hoverTask !== k) {
          state.hoverTask = k;
          syncTaskHighlight(root, state);
        }
      });
      legendEl.addEventListener("pointerleave", () => {
        clearTimeout(legLeaveTimer);
        legLeaveTimer = setTimeout(() => {
          if (state.hoverTask) {
            state.hoverTask = "";
            syncTaskHighlight(root, state);
          }
        }, 70);
      });
    }
    root.addEventListener("click", (e) => {
      if (e.target.closest("#spiConn")) {
        onRefresh?.();
        return;
      }
      if (e.target.closest("[data-spi-others-toggle]") && state.data) {
        state.othersOpen = !state.othersOpen;
        drawInternalChart(root, state);
        return;
      }
      const promoteBtn = e.target.closest("[data-spi-promote]");
      if (promoteBtn && state.data) {
        const rk = promoteBtn.dataset.spiPromote || "";
        if (rk) {
          state.promotedTask = rk;
          state.pinnedTask = rk;
          state.othersOpen = false;
          applyInternalData(root, state.data, state);
        }
        return;
      }
      const legBtn = e.target.closest("[data-spi-legend]");
      if (legBtn) {
        const k = legBtn.dataset.spiLegend || "";
        state.pinnedTask = state.pinnedTask === k ? "" : k;
        syncTaskHighlight(root, state);
        return;
      }
      const cmpBtn = e.target.closest("[data-spi-compare]");
      if (cmpBtn) {
        e.stopPropagation();
        const rk = cmpBtn.dataset.spiCompare || "";
        if (rk) onOpenCompare?.(rk);
        return;
      }
      const trackBtn = e.target.closest("[data-spi-track]");
      if (trackBtn && state.data) {
        state.selectedTrack = trackBtn.dataset.spiTrack || "__all__";
        state.focusedKey = "";
        state.pinnedTask = "";
        state.page = 1;
        applyInternalData(root, state.data, state);
        return;
      }
      const rmBtn = e.target.closest("[data-spi-rmodel]");
      if (rmBtn && state.data) {
        state.filterModel = rmBtn.dataset.spiRmodel || "__all__";
        state.focusedKey = "";
        state.page = 1;
        applyInternalData(root, state.data, state);
        return;
      }
      const rsBtn = e.target.closest("[data-spi-rstatus]");
      if (rsBtn && state.data) {
        state.filterStatus = rsBtn.dataset.spiRstatus || "__all__";
        state.focusedKey = "";
        state.page = 1;
        applyInternalData(root, state.data, state);
        return;
      }
      const pgBtn = e.target.closest("[data-spi-page]");
      if (pgBtn && !pgBtn.disabled && state.data) {
        const nextPage = Number(pgBtn.dataset.spiPage);
        if (Number.isFinite(nextPage) && nextPage >= 1 && nextPage !== state.page) {
          state.page = nextPage;
          hideTip();
          applyInternalData(root, state.data, state);
        }
        return;
      }
      if (e.target.closest("[data-spi-unfocus]") && state.data) {
        state.focusedKey = "";
        state.hoverTask = "";
        hideTip();
        applyInternalData(root, state.data, state);
        return;
      }
      const focusJump = e.target.closest("[data-spi-focus]");
      if (focusJump && !focusJump.disabled && state.data) {
        const rk = focusJump.dataset.spiFocus || "";
        if (rk) {
          state.focusedKey = rk;
          state.hoverTask = "";
          hideTip();
          applyInternalData(root, state.data, state);
        }
        return;
      }
      const togEl = e.target.closest("[data-spi-toggle]");
      if (togEl && state.data) {
        const rk = togEl.dataset.spiToggle || "";
        if (!rk) return;
        state.focusedKey = state.focusedKey === rk ? "" : rk;
        state.hoverTask = "";
        hideTip();
        applyInternalData(root, state.data, state);
      }
    });
    if (typeof document !== "undefined" && !root._spiKeyWired) {
      root._spiKeyWired = true;
      document.addEventListener("keydown", (e) => {
        if (e.key === "Escape" && state.focusedKey && state.data) {
          state.focusedKey = "";
          state.hoverTask = "";
          hideTip();
          applyInternalData(root, state.data, state);
        }
      });
    }
  }
}

export function updateInternalHeartbeat(root, { inflight, lastPollAt, pollMs, updatedAt, ok }) {
  if (!root) return;
  if (inflight) {
    setText(root, "spiConnText", "正在刷新…");
    return;
  }
  if (ok) {
    const elapsed = Math.max(0, Date.now() - (lastPollAt || Date.now()));
    const remSec = Math.max(1, Math.ceil((pollMs - elapsed) / 1000));
    setText(root, "spiConnText", `${remSec}s 后刷新 · ${clockTime(updatedAt)}`);
  }
}
