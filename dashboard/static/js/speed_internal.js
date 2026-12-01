/* 内部评估速度与状态反面视图: 并发槽位总览、4 速率 KPI、合并分页评测记录（活跃+历史）、48h 趋势。 */
import { $, esc, fmt, segmented, showTip, hideTip } from "./core.js";

const CHART_PAD = { L: 48, R: 24, T: 18, B: 32 };
const RING_OUT_C = 2 * Math.PI * 64;
const RING_IN_C = 2 * Math.PI * 49;
const MINI_RING_C = 2 * Math.PI * 10;
const PAGE_SIZE = 6;

const STEPS = [
  { key: "queued", label: "排队" },
  { key: "preparing_bench", label: "抽题" },
  { key: "dispatching", label: "下发" },
  { key: "waiting_inference", label: "推理" },
  { key: "evaluating", label: "评测" },
  { key: "finalizing", label: "收尾" },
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

const MODE_LABEL = {
  live: "实测",
  slice: "复用",
  answer_only: "仅答",
};

const FLIP_ICON = `<svg class="sp-flip-ico" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M2.5 5.5h9.5m0 0L9.5 3m2.5 2.5L9.5 8M13.5 10.5H4m0 0L6.5 8M4 10.5L6.5 13" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
const CHEV_ICON = `<svg class="spi-chev" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M4.5 6.25 8 9.75l3.5-3.5" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
const LINK_ICON = `<svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M6.5 3.5H4a1.5 1.5 0 0 0-1.5 1.5v7A1.5 1.5 0 0 0 4 13.5h7a1.5 1.5 0 0 0 1.5-1.5V9.5M9.5 2.5h4v4M13.5 2.5 7.5 8.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>`;

const num = (v) => (v == null || !Number.isFinite(Number(v)) ? "—" : fmt(Number(v)));
const rateText = (v) => (v == null || !Number.isFinite(Number(v)) ? "—" : fmt(Number(v), 1));
const pctText = (v) => (v == null || !Number.isFinite(Number(v)) ? "—" : `${fmt(Number(v), 1)}%`);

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

function miniRingSVG(pctVal, tone) {
  const r = Math.max(0, Math.min(1, (Number(pctVal) || 0) / 100));
  const off = (MINI_RING_C * (1 - r)).toFixed(2);
  return `<svg class="spi-mring is-${esc(tone)}" viewBox="0 0 24 24" aria-hidden="true">
    <g transform="rotate(-90 12 12)">
      <circle class="spi-mring-track" cx="12" cy="12" r="10"/>
      <circle class="spi-mring-arc" cx="12" cy="12" r="10" stroke-dasharray="${MINI_RING_C.toFixed(2)}" stroke-dashoffset="${off}"/>
    </g>
  </svg>`;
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

function stageSplitSummary(timings) {
  const list = Array.isArray(timings) ? timings : [];
  const byKey = Object.fromEntries(list.map((x) => [x.stage, Number(x.seconds) || 0]));
  const inf = byKey.waiting_inference || 0;
  const ev = byKey.evaluating || 0;
  const tipRows = list
    .filter((x) => (Number(x.seconds) || 0) > 0)
    .map((x) => `<div class="t-row">${esc(x.label || STAGE_LABEL[x.stage] || x.stage)}<b class="num">${esc(fmtDuration(x.seconds))}</b></div>`)
    .join("");
  const text = inf || ev ? `${inf ? fmtDuration(inf) : "—"} / ${ev ? fmtDuration(ev) : "—"}` : "—";
  if (!tipRows) return `<span class="num">${text}</span>`;
  return `<span class="spi-split-cell num" data-tip-html="${esc(`<div class="t-head">阶段耗时</div>${tipRows}`)}">${text}</span>`;
}

export function internalShellHTML() {
  const cOut = RING_OUT_C.toFixed(2);
  const cIn = RING_IN_C.toFixed(2);
  return `<div class="bento sp-bento spi-bento">
    <article class="card sp-ov-card spi-ov-card" style="--span:12">
      <header class="card-head">
        <h2>内部评估</h2>
        <div class="sp-model-pills spi-track-pills" id="spiTrackPills" role="tablist" aria-label="评测轨道筛选"></div>
        <div class="sp-head-pills">
          <span class="sp-conn" id="spiState"><i></i><span id="spiStateText">读取中</span></span>
          <div class="seg sp-face-seg" id="spFaceSegInternal" role="group" aria-label="评测速度视图">
            <span class="seg-knob" aria-hidden="true"></span>
            <button type="button" data-value="daily" aria-pressed="false">日常评测</button>
            <button type="button" data-value="internal" aria-pressed="true">${FLIP_ICON}<span>内部评估</span><span class="sp-face-badge num" id="spInternalBadgeBack" hidden></span></button>
          </div>
          <button type="button" class="sp-conn is-quiet is-refresh" id="spiConn" title="点击立即刷新实时数据"><svg class="sp-conn-ico" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M13.2 8a5.2 5.2 0 1 1-1.4-3.55M13.2 2.8v2.6h-2.6" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg><span id="spiConnText">30s 实时</span></button>
        </div>
      </header>
      <div class="sp-ov-wrap">
        <div class="sp-ov-ring" role="img" aria-label="并发与排队槽位占用">
          <svg viewBox="0 0 156 156" aria-hidden="true">
            <g transform="rotate(-90 78 78)">
              <circle class="sp-ring-track" cx="78" cy="78" r="64"/>
              <circle class="sp-ring-arc is-attr" id="spiRingRun" cx="78" cy="78" r="64" stroke-dasharray="${cOut}" stroke-dashoffset="${cOut}"/>
              <circle class="sp-ring-track" cx="78" cy="78" r="49"/>
              <circle class="sp-ring-arc is-cl" id="spiRingQueue" cx="78" cy="78" r="49" stroke-dasharray="${cIn}" stroke-dashoffset="${cIn}"/>
            </g>
          </svg>
          <div class="sp-ring-center">
            <b class="num" id="spiSlotRun">—</b>
            <span>并发槽位</span>
            <em class="sp-ring-cl num" id="spiSlotQueue">排队 —</em>
          </div>
        </div>
        <div class="sp-ov">
          <div class="sp-ov-stat" style="--c:var(--t2)">
            <span class="sp-ov-lbl">活跃任务</span>
            <div class="sp-ov-val"><span class="big num" id="spiActiveCount">—</span><span class="unit">轮</span></div>
            <span class="sp-ov-sub" id="spiActiveSub">剩余 —</span>
          </div>
          <div class="sp-ov-stat" style="--c:var(--accent)">
            <span class="sp-ov-lbl">近 7 天完成</span>
            <div class="sp-ov-val"><span class="big num" id="spiWeekRuns">—</span><span class="unit">轮</span></div>
            <span class="sp-ov-sub" id="spiWeekRate">成功率 —</span>
          </div>
          <div class="sp-ov-stat" style="--c:var(--loc-ulq)">
            <span class="sp-ov-lbl">近 7 天产出</span>
            <div class="sp-ov-val"><span class="big num" id="spiWeekCases">—</span><span class="unit">case</span></div>
            <span class="sp-ov-sub" id="spiWeekErr">异常 —</span>
          </div>
        </div>
      </div>
    </article>

    <article class="card sp-rate-card is-rate-attr" style="--span:3">
      <header class="card-head"><h2>评测速率</h2></header>
      <div class="sp-rate"><span class="big num" id="spiEvalRate">—</span><span class="unit">case/分钟</span></div>
      <p class="sp-rate-sub num" id="spiEvalRateSub">近 1h —</p>
    </article>

    <article class="card sp-rate-card is-rate-comp" style="--span:3">
      <header class="card-head"><h2>推理速率</h2></header>
      <div class="sp-rate"><span class="big num" id="spiInfRate">—</span><span class="unit">题/分钟</span></div>
      <p class="sp-rate-sub num" id="spiInfRateSub">运行中 —</p>
    </article>

    <article class="card sp-rate-card is-rate-cl" style="--span:3">
      <header class="card-head"><h2>在途异常</h2></header>
      <div class="sp-rate"><span class="big num" id="spiErrCount">—</span><span class="unit">case</span></div>
      <p class="sp-rate-sub num" id="spiErrSub">告警 —</p>
    </article>

    <article class="card sp-rate-card" style="--span:3">
      <header class="card-head"><h2>预计完成</h2></header>
      <div class="sp-rate"><span class="big num" id="spiEta">—</span></div>
      <p class="sp-rate-sub num" id="spiEtaSub">剩余 —</p>
    </article>

    <article class="card spi-runs-card" id="spiRunsCard" style="--span:12">
      <header class="card-head sp-date-card-head">
        <h2>评测记录</h2>
        <div class="sp-model-pills" id="spiRunFilters" role="group" aria-label="记录筛选"></div>
        <span class="sp-conn is-quiet end num" id="spiRunsBadge">—</span>
      </header>
      <div class="spi-runs-body" id="spiRunsBody"><div class="spi-ev-empty">读取中…</div></div>
      <div class="spi-pager" id="spiPager" hidden></div>
    </article>

    <article class="card" style="--span:12">
      <header class="card-head">
        <h2>速度趋势</h2>
        <div class="sp-legend" id="spiChartLegend">
          <span><i style="--c:var(--accent)"></i>评测完成 (case/分)</span>
          <span><i style="--c:var(--sev-0)"></i>失败/拒收</span>
        </div>
        <div class="sp-chart-tools">
          <div class="seg" id="spiRange" role="group" aria-label="历史窗口">
            <span class="seg-knob" aria-hidden="true"></span>
            <button type="button" data-value="300">5 分钟</button>
            <button type="button" data-value="3600">1 小时</button>
            <button type="button" data-value="21600">6 小时</button>
            <button type="button" data-value="86400">24 小时</button>
            <button type="button" data-value="172800">48 小时</button>
          </div>
        </div>
      </header>
      <div class="sp-chart-wrap" id="spiChartWrap">
        <svg class="sp-chart" id="spiChart" viewBox="0 0 960 256" role="img" aria-label="内部评估完成速率实时趋势">
          <g class="sp-grid" id="spiGrid"></g>
          <path class="sp-area sp-area-attr" id="spiArea1" d=""></path>
          <line class="sp-hover-line" id="spiHoverLine" x1="0" x2="0" y1="18" y2="224" visibility="hidden"></line>
          <path class="sp-line sp-line-attr" id="spiLine1" d=""></path>
          <path class="sp-line spi-line-err" id="spiLine2" d=""></path>
          <g class="sp-axis" id="spiAxis"></g>
          <g id="spiPointLayer"></g>
        </svg>
        <div class="sp-chart-empty" id="spiChartEmpty" hidden>暂无趋势数据</div>
      </div>
    </article>
  </div>`;
}

function stepperHTML(run) {
  const { status: dispStatus, activeSteps } = resolveRunDisplay(run);
  const activeSet = new Set(activeSteps);
  const minActive = activeSteps.length ? Math.min(...activeSteps) : 1;
  const maxActive = activeSteps.length ? Math.max(...activeSteps) : 1;
  const rawSt = String(run.status || "");
  const isErr = rawSt === "failed" || rawSt === "cancelled";
  const isWarn = dispStatus === "waiting_drop" || dispStatus === "cancelling";
  return `<div class="spi-stepper" role="list" aria-label="流水线阶段">${STEPS.map((step, idx) => {
    const n = idx + 1;
    let cls = "is-todo";
    if (rawSt === "succeeded" || rawSt === "completed_with_errors") cls = "is-done";
    else if (activeSet.has(n)) cls = isErr ? "is-bad" : (isWarn ? "is-warn" : "is-now");
    else if (n < minActive) cls = "is-done";
    const linkAfter = n < maxActive ? " has-active-after" : "";
    return `<span class="spi-step ${cls}${linkAfter}" role="listitem"><i aria-hidden="true"></i><em>${esc(step.label)}</em></span>`;
  }).join("")}</div>`;
}

export function drillHTML(run) {
  const cands = Array.isArray(run.candidates) ? run.candidates : [];
  const timings = Array.isArray(run.stage_timings) ? run.stage_timings : [];
  const events = Array.isArray(run.events) ? run.events : [];

  const stageItems = timings
    .filter((x) => (Number(x.seconds) || 0) > 0)
    .map((x) => `<span class="spi-st-item"><em>${esc(x.label || STAGE_LABEL[x.stage] || x.stage)}</em><b class="num">${esc(fmtDuration(x.seconds))}</b></span>`)
    .join("");

  const candRows = cands.length
    ? cands.map((c) => {
        const failCnt = (Number(c.failed) || 0) + (Number(c.rejected) || 0);
        const pct = Math.max(0, Math.min(100, Number(c.ready_pct) || 0));
        return `<tr>
          <td><span class="spi-cand-cell"><span class="spi-cand-name">${esc(c.description || c.candidate_key)}</span>${c.is_baseline ? `<span class="spi-tag is-base">基线</span>` : ""}</span></td>
          <td class="spi-mode-cell ${c.source_mode === "slice" ? "is-slice" : ""}">${esc(MODE_LABEL[c.source_mode] || c.source_mode || "—")}</td>
          <td class="num">${num(c.pending)}</td>
          <td class="num">${num(c.in_progress)}</td>
          <td class="num">${num(c.ready)}</td>
          <td class="num ${failCnt > 0 ? "is-err" : ""}">${num(failCnt)}</td>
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
    <div class="spi-drill-left">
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
    <div class="spi-drill-right">
      <div class="spi-ev-list">${evRows}</div>
    </div>
  </div>`;
}

export function runCardHTML(run, { expanded = false } = {}) {
  const { status: dispStatus } = resolveRunDisplay(run);
  const meta = statusMeta(dispStatus);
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

  return `<div class="spi-run ${expanded ? "is-open" : ""}" data-spi-run="${esc(run.round_key)}">
    <div class="spi-run-head">
      <div class="spi-run-id">
        <span class="spi-tag is-track-${esc(run.eval_type)}">${esc(run.eval_type_label || run.eval_type)}</span>
        <span class="spi-tag">${esc(modelLabel(run.model))}</span>
        <b class="spi-run-title">${esc(run.title || run.version_tag || run.round_key)}</b>
        <span class="spi-pill is-${meta.tone}"><i></i>${esc(meta.label)}</span>
        ${failCnt > 0 ? `<span class="spi-pill is-bad num">失败 ${num(failCnt)}</span>` : ""}
      </div>
      <div class="spi-run-metrics num">
        <span><em>速率</em><b>${rateText(run.eval_rate_per_min)}</b>/分</span>
        <span><em>ETA</em><b>${fmtDuration(run.eta_seconds)}</b></span>
        <span><em>已耗时</em><b>${fmtDuration(run.exec_duration_s)}</b></span>
      </div>
      <div class="spi-run-actions">
        <button type="button" class="spi-act-btn" data-spi-compare="${esc(run.round_key)}" title="在版本对比中查看" aria-label="在版本对比中查看">${LINK_ICON}</button>
        <button type="button" class="spi-act-btn spi-exp-btn" data-spi-toggle="${esc(run.round_key)}" aria-expanded="${expanded ? "true" : "false"}" aria-label="展开详情">${CHEV_ICON}</button>
      </div>
    </div>
    <div class="spi-run-grid">
      ${stepperHTML(run)}
      <div class="spi-dual-rings">
        <div class="spi-ring-stat">
          ${miniRingSVG(infPct, "inf")}
          <span class="spi-rs-lbl">推理</span>
          <b class="spi-rs-pct num">${pctText(infPct)}</b>
          <em class="spi-rs-cnt num">${num(infDone)}/${num(infTot)}</em>
        </div>
        <div class="spi-ring-stat">
          ${miniRingSVG(evalPct, "eval")}
          <span class="spi-rs-lbl">评测</span>
          <b class="spi-rs-pct num">${pctText(evalPct)}</b>
          <em class="spi-rs-cnt num">${num(evalNum)}/${num(evalDenom)}</em>
        </div>
      </div>
    </div>
    ${expanded ? drillHTML(run) : ""}
  </div>`;
}

function queuedRowHTML(run) {
  return `<div class="spi-qrow" data-spi-run="${esc(run.round_key)}">
    <span class="spi-qpos num">#${num(run.queue_position)}</span>
    <span class="spi-tag is-track-${esc(run.eval_type)}">${esc(run.eval_type_label || run.eval_type)}</span>
    <span class="spi-tag">${esc(modelLabel(run.model))}</span>
    <b class="spi-run-title">${esc(run.title || run.version_tag || run.round_key)}</b>
    <span class="spi-qmeta num">${num(run.total_targets)} 题 × ${num(run.candidate_count)} 候选</span>
    <span class="spi-qwait num">已等 ${fmtDuration(run.total_duration_s)}</span>
  </div>`;
}

export function historyRowsHTML(runs, expandedKeys = new Set()) {
  if (!runs.length) return `<tr><td colspan="11" class="empty">暂无记录</td></tr>`;
  return runs.map((r) => {
    const meta = statusMeta(r.status);
    const failCnt = (Number(r.failed) || 0) + (Number(r.rejected) || 0);
    const open = expandedKeys.has(r.round_key);
    const row = `<tr class="spi-hrow ${open ? "is-open" : ""}" data-spi-toggle="${esc(r.round_key)}">
      <td><span class="spi-htitle">${esc(r.title || r.version_tag || r.round_key)}</span></td>
      <td><span class="spi-tag is-track-${esc(r.eval_type)}">${esc(r.eval_type_label || r.eval_type)}</span></td>
      <td class="spi-model-cell">${esc(modelLabel(r.model))}</td>
      <td><span class="spi-pill is-${meta.tone}"><i></i>${esc(meta.label)}</span></td>
      <td class="num">${num(r.total_targets)}×${num(r.candidate_count)}</td>
      <td class="num">${fmtDuration(r.total_duration_s)}</td>
      <td class="num">${stageSplitSummary(r.stage_timings)}</td>
      <td class="num">${r.eval_rate_per_min != null ? `${rateText(r.eval_rate_per_min)}/分` : "—"}</td>
      <td class="num ${failCnt > 0 ? "is-err" : ""}">${num(failCnt)}</td>
      <td class="num">${esc(shortDateTime(r.finished_at || r.updated_at))}</td>
      <td class="num"><span class="spi-row-acts">
        <button type="button" class="spi-act-btn" data-spi-compare="${esc(r.round_key)}" title="版本对比" aria-label="在版本对比中查看">${LINK_ICON}</button>
        <button type="button" class="spi-act-btn spi-exp-btn" data-spi-toggle="${esc(r.round_key)}" aria-expanded="${open ? "true" : "false"}" aria-label="展开详情">${CHEV_ICON}</button>
      </span></td>
    </tr>`;
    const sub = open ? `<tr class="spi-drill-row"><td colspan="11">${drillHTML(r)}</td></tr>` : "";
    return row + sub;
  }).join("");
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

function niceAxisMax(rawMax, ticks = 4) {
  if (!rawMax || rawMax <= 0) return 4;
  const step = rawMax / ticks;
  const mag = 10 ** Math.floor(Math.log10(step));
  const norm = step / mag;
  const nice = norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 5 ? 5 : 10;
  return nice * mag * ticks;
}

function axisLabel(back, plotSpan) {
  if (back <= 0) return "现在";
  if (plotSpan <= 3600) return `-${Math.round(back / 60)}m`;
  return `-${Math.round(back / 3600)}h`;
}

function drawInternalChart(root, state) {
  const svg = $("#spiChart", root);
  if (!svg) return;
  const data = state.data;
  const track = state.selectedTrack;
  const rawSeries = track === "__all__" ? (data?.series || []) : (data?.series_by_type?.[track] || []);
  const nowTs = data?.now_epoch || Math.floor(Date.now() / 1000);
  const { samples, plotStart, plotSpan } = buildInternalSpeedSamples(rawSeries, state.range, nowTs);
  state.chartSamples = samples;
  state.chartPlotStart = plotStart;
  state.chartPlotSpan = plotSpan;

  const hasData = samples.some((s) => s.v1 > 0 || s.v2 > 0);
  const emptyEl = $("#spiChartEmpty", root);
  if (emptyEl) emptyEl.hidden = hasData;

  const W = 960;
  const H = 256;
  const { L, R, T, B } = CHART_PAD;
  const pw = W - L - R;
  const ph = H - T - B;
  const maxVal = niceAxisMax(Math.max(1, ...samples.map((s) => Math.max(s.v1, s.v2))));

  const xOf = (t) => L + ((t - plotStart) / plotSpan) * pw;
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
    const back = plotSpan * (1 - frac);
    if (i > 0 && i < vCount) gridLines.push(`<line class="sp-grid-v" x1="${x}" x2="${x}" y1="${T}" y2="${H - B}"/>`);
    axisLabels.push(`<text x="${x}" y="${H - 8}" text-anchor="${i === 0 ? "start" : i === vCount ? "end" : "middle"}">${axisLabel(back, plotSpan)}</text>`);
  }
  setHTML(root, "spiGrid", gridLines.join(""));
  setHTML(root, "spiAxis", axisLabels.join(""));

  const line1 = $("#spiLine1", root);
  const line2 = $("#spiLine2", root);
  const area1 = $("#spiArea1", root);
  if (!hasData) {
    line1?.setAttribute("d", "");
    line2?.setAttribute("d", "");
    area1?.setAttribute("d", "");
    setHTML(root, "spiPointLayer", "");
    return;
  }

  const pts1 = samples.map((s) => `${xOf(s.t).toFixed(1)},${yOf(s.v1).toFixed(1)}`);
  const d1 = `M${pts1.join(" L")}`;
  const baseY = (T + ph).toFixed(1);
  const a1 = `${d1} L${xOf(samples[samples.length - 1].t).toFixed(1)},${baseY} L${xOf(samples[0].t).toFixed(1)},${baseY} Z`;
  line1?.setAttribute("d", d1);
  area1?.setAttribute("d", a1);

  const hasErr = samples.some((s) => s.v2 > 0);
  if (hasErr) {
    const pts2 = samples.map((s) => `${xOf(s.t).toFixed(1)},${yOf(s.v2).toFixed(1)}`);
    line2?.setAttribute("d", `M${pts2.join(" L")}`);
  } else {
    line2?.setAttribute("d", "");
  }
  setHTML(root, "spiPointLayer", "");
}

function handleInternalChartMove(event, root, state) {
  const svg = $("#spiChart", root);
  const samples = state.chartSamples || [];
  if (!svg || !samples.length) return;
  const rect = svg.getBoundingClientRect();
  if (!rect.width) return;
  const rx = ((event.clientX - rect.left) / rect.width) * 960;
  const { L, R, T, B } = CHART_PAD;
  const pw = 960 - L - R;
  const ph = 256 - T - B;
  const clamped = Math.max(L, Math.min(960 - R, rx));
  const targetT = state.chartPlotStart + ((clamped - L) / pw) * state.chartPlotSpan;
  let best = samples[0];
  let bestD = Infinity;
  for (const s of samples) {
    const d = Math.abs(s.t - targetT);
    if (d < bestD) { bestD = d; best = s; }
  }
  const maxVal = niceAxisMax(Math.max(1, ...samples.map((s) => Math.max(s.v1, s.v2))));
  const cx = L + ((best.t - state.chartPlotStart) / state.chartPlotSpan) * pw;
  const cy1 = T + ph - (Math.max(0, best.v1) / maxVal) * ph;

  const hoverLine = $("#spiHoverLine", root);
  if (hoverLine) {
    hoverLine.setAttribute("x1", cx.toFixed(1));
    hoverLine.setAttribute("x2", cx.toFixed(1));
    hoverLine.setAttribute("visibility", "visible");
  }
  const ptLayer = $("#spiPointLayer", root);
  if (ptLayer) {
    ptLayer.innerHTML = `<circle class="sp-point sp-point-attr" cx="${cx.toFixed(1)}" cy="${cy1.toFixed(1)}" r="4"/>`;
  }
  const dt = new Date(best.t * 1000).toLocaleTimeString("zh-CN", { hour12: false, hour: "2-digit", minute: "2-digit" });
  showTip(
    `<div class="t-head">${dt}</div>
     <div class="t-row">评测完成<b class="num">${rateText(best.v1)} /分 (${num(best.ready)})</b></div>
     <div class="t-row">失败/拒收<b class="num">${num(best.err)}</b></div>`,
    event.clientX,
    event.clientY,
  );
}

function handleInternalChartLeave(root) {
  $("#spiHoverLine", root)?.setAttribute("visibility", "hidden");
  setHTML(root, "spiPointLayer", "");
  hideTip();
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
    expanded: new Set(),
    chartSamples: [],
    chartPlotStart: 0,
    chartPlotSpan: 3600,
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

  // Top status pill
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

  // Slot ring (global occupancy vs cap)
  const gRun = Number(slots.running) || 0;
  const gQueue = Number(slots.queued) || 0;
  setRing($("#spiRingRun", root), RING_OUT_C, maxConc > 0 ? gRun / maxConc : 0);
  setRing($("#spiRingQueue", root), RING_IN_C, maxQueue > 0 ? gQueue / maxQueue : 0);
  setText(root, "spiSlotRun", `${gRun}/${maxConc}`);
  setText(root, "spiSlotQueue", `排队 ${gQueue}/${maxQueue}`);

  // 3 overview stats
  const remCases = active.reduce((s, r) => s + (Number(r.in_progress) || 0) + (Number(r.pending) || 0), 0)
    + queued.reduce((s, r) => s + (Number(r.total_cases) || 0), 0);
  setText(root, "spiActiveCount", num(runningCnt + queuedCnt));
  setText(root, "spiActiveSub", `剩余 ${num(remCases)} case`);

  const sumObj = data.summary || {};
  const byEt = sumObj.by_eval_type || {};
  let weekFin = 0;
  let weekSuc = 0;
  let weekNonCancel = 0;
  let weekReady = 0;
  let weekErr = 0;
  if (state.selectedTrack === "__all__") {
    weekFin = Number(sumObj.finished_runs_7d) || 0;
    weekReady = Number(sumObj.ready_cases_7d) || 0;
    weekErr = Number(sumObj.error_cases_7d) || 0;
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
    weekErr = Number(v.error_cases) || 0;
  }
  const weekRateStr = weekNonCancel > 0 ? `${fmt((weekSuc / weekNonCancel) * 100, 1)}%` : "—";
  setText(root, "spiWeekRuns", num(weekFin));
  setText(root, "spiWeekRate", `成功率 ${weekRateStr}`);
  setText(root, "spiWeekCases", num(weekReady));
  setText(root, "spiWeekErr", `异常 ${num(weekErr)}`);

  // 4 KPI cards
  const rates = data.rates || {};
  const rawSeries = state.selectedTrack === "__all__" ? (data.series || []) : (data.series_by_type?.[state.selectedTrack] || []);
  const nowTs = data.now_epoch || Math.floor(Date.now() / 1000);
  let eval5m = Number(rates.eval_5m) || 0;
  let eval1h = Number(rates.eval_1h) || 0;
  if (state.selectedTrack !== "__all__") {
    const winStart = (Math.floor(nowTs / 60) - 4) * 60;
    const winMin = Math.max(1, (nowTs - winStart) / 60);
    let c5 = 0; let c1h = 0;
    for (const row of rawSeries) {
      if (row[0] >= nowTs - 3600) {
        c1h += Number(row[1]) || 0;
        if (row[0] >= winStart) c5 += Number(row[1]) || 0;
      }
    }
    eval5m = +(c5 / winMin).toFixed(2);
    eval1h = +(c1h / 60).toFixed(2);
  }
  const activeInfRates = active.map((r) => r.inf_rate_per_min).filter((x) => x != null && Number.isFinite(Number(x)));
  const infRate = activeInfRates.length ? activeInfRates.reduce((a, b) => a + Number(b), 0) : null;
  const activeErrs = active.reduce((s, r) => s + (Number(r.failed) || 0) + (Number(r.rejected) || 0), 0);
  const activeWarns = active.reduce((s, r) => s + (Number(r.warn_error_events) || 0), 0);
  const activeEtas = active.map((r) => r.eta_seconds).filter((x) => x != null && Number.isFinite(Number(x)));
  const maxEta = activeEtas.length ? Math.max(...activeEtas) : (runningCnt === 0 && queuedCnt === 0 ? 0 : null);

  setText(root, "spiEvalRate", rateText(eval5m));
  setText(root, "spiEvalRateSub", `近 1h ${rateText(eval1h)} /分`);
  setText(root, "spiInfRate", infRate != null ? rateText(infRate) : "—");
  setText(root, "spiInfRateSub", `运行中 ${num(runningCnt)} 轮`);
  setText(root, "spiErrCount", num(activeErrs));
  setText(root, "spiErrSub", `告警 ${num(activeWarns)} · 7d ${weekRateStr}`);
  setText(root, "spiEta", maxEta === 0 ? "空闲" : fmtDuration(maxEta));
  setText(root, "spiEtaSub", `剩余 ${num(remCases)} case`);

  // Merged runs card (active + queued + history, filtered & paginated)
  const merged = [
    ...active.map((r) => ({ kind: "active", run: r })),
    ...queued.map((r) => ({ kind: "queued", run: r })),
    ...history.map((r) => ({ kind: "history", run: r })),
  ];
  const models = Array.from(new Set(merged.map((x) => x.run.model).filter(Boolean))).sort();
  const filterHTML = [
    `<button type="button" class="sp-model-pill ${state.filterModel === "__all__" ? "is-active" : ""}" data-spi-rmodel="__all__">全部模型</button>`,
    ...models.map((m) => `<button type="button" class="sp-model-pill ${state.filterModel === m ? "is-active" : ""}" data-spi-rmodel="${esc(m)}">${esc(modelLabel(m))}</button>`),
    `<span class="spi-fsep" aria-hidden="true"></span>`,
    ...([
      ["__all__", "全部状态"],
      ["__active__", "进行中"],
      ["succeeded", "已完成"],
      ["completed_with_errors", "部分失败"],
      ["failed", "已失败"],
    ].map(([k, lbl]) => `<button type="button" class="sp-model-pill ${state.filterStatus === k ? "is-active" : ""}" data-spi-rstatus="${esc(k)}">${esc(lbl)}</button>`)),
  ].join("");
  setHTML(root, "spiRunFilters", filterHTML);

  const filtered = merged.filter(({ kind, run }) => {
    if (state.filterModel !== "__all__" && run.model !== state.filterModel) return false;
    if (state.filterStatus === "__active__") return kind === "active" || kind === "queued";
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

  const pageActive = pageSlice.filter((x) => x.kind === "active").map((x) => x.run);
  const pageQueued = pageSlice.filter((x) => x.kind === "queued").map((x) => x.run);
  const pageHistory = pageSlice.filter((x) => x.kind === "history").map((x) => x.run);

  const bodyParts = [];
  if (pageActive.length) {
    bodyParts.push(`<div class="spi-run-list">${pageActive.map((r) => runCardHTML(r, { expanded: state.expanded.has(r.round_key) })).join("")}</div>`);
  }
  if (pageQueued.length) {
    bodyParts.push(`<div class="spi-qlist">${pageQueued.map(queuedRowHTML).join("")}</div>`);
  }
  if (pageHistory.length) {
    bodyParts.push(`<div class="md-table sp-table spi-table ${pageActive.length || pageQueued.length ? "has-active-above" : ""}">
      <table>
        <thead>
          <tr>
            <th>版本</th>
            <th>轨道</th>
            <th>模型</th>
            <th>状态</th>
            <th class="num">规模</th>
            <th class="num">总耗时</th>
            <th class="num">推理 / 评测</th>
            <th class="num">均速</th>
            <th class="num">失败</th>
            <th class="num">完成时间</th>
            <th class="num">操作</th>
          </tr>
        </thead>
        <tbody>${historyRowsHTML(pageHistory, state.expanded)}</tbody>
      </table>
    </div>`);
  }
  if (!bodyParts.length) {
    bodyParts.push(`<div class="spi-ev-empty">暂无记录</div>`);
  }
  setHTML(root, "spiRunsBody", bodyParts.join(""));

  const pagerEl = $("#spiPager", root);
  if (pagerEl) {
    pagerEl.hidden = totalItems <= 0;
    pagerEl.innerHTML = pagerHTML(state.page, totalPages, totalItems);
  }

  // Trend chart (bottom)
  drawInternalChart(root, state);
}

export function wireInternalControls(root, state, { onRefresh, onOpenCompare } = {}) {
  const rangeEl = $("#spiRange", root);
  if (rangeEl) {
    state.rangeSeg = segmented(rangeEl, (v) => {
      state.range = Number(v) || 3600;
      drawInternalChart(root, state);
      handleInternalChartLeave(root);
    });
    state.rangeSeg.set(String(state.range), { silent: true });
  }

  const chart = $("#spiChart", root);
  if (chart) {
    chart.addEventListener("pointermove", (e) => handleInternalChartMove(e, root, state));
    chart.addEventListener("pointerleave", () => handleInternalChartLeave(root));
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
    root.addEventListener("click", (e) => {
      if (e.target.closest("#spiConn")) {
        onRefresh?.();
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
        state.page = 1;
        applyInternalData(root, state.data, state);
        return;
      }
      const rmBtn = e.target.closest("[data-spi-rmodel]");
      if (rmBtn && state.data) {
        state.filterModel = rmBtn.dataset.spiRmodel || "__all__";
        state.page = 1;
        applyInternalData(root, state.data, state);
        return;
      }
      const rsBtn = e.target.closest("[data-spi-rstatus]");
      if (rsBtn && state.data) {
        state.filterStatus = rsBtn.dataset.spiRstatus || "__all__";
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
      const togEl = e.target.closest("[data-spi-toggle]");
      if (togEl && state.data) {
        const rk = togEl.dataset.spiToggle || "";
        if (!rk) return;
        if (state.expanded.has(rk)) state.expanded.delete(rk);
        else state.expanded.add(rk);
        hideTip();
        applyInternalData(root, state.data, state);
      }
    });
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
