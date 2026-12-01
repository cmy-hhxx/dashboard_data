import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

globalThis.location = { search: "" };
globalThis.window = {};
const { deriveEvalStatus, shellHTML, stageHTML, flipToFace, modelRowsHTML, buildMonthlySeries, monthBarHTML, dateChartHTML, dateDetailHTML, applyData, buildPgSpeedSamples, buildPgRpmSamples } = await import("../static/js/speed.js");
const { internalShellHTML, createInternalState, applyInternalData, buildInternalSpeedSamples, buildTaskSpeedSeries, smoothCurvePath, queueBarHTML, runCardHTML, historyCardHTML, historyCardsHTML, resolveRunDisplay, pagerHTML } = await import("../static/js/speed_internal.js");
const speedCss = fs.readFileSync(new URL("../static/css/speed.css", import.meta.url), "utf8");
const systemCss = fs.readFileSync(new URL("../static/css/system.css", import.meta.url), "utf8");
const speedJs = fs.readFileSync(new URL("../static/js/speed.js", import.meta.url), "utf8");
const speedInternalJs = fs.readFileSync(new URL("../static/js/speed_internal.js", import.meta.url), "utf8");

const SAMPLE_TAX = {
  phases: [{ id: "execute", name: "执行" }],
  stages: [{ id: "S1", name: "工具调用", phase: "execute", def: "调用外部工具" }],
  mechanisms: [{ id: "M1", name: "空转未执行", def: "未触发步骤" }],
  l2: {},
  patterns: {
    "S1.M1.1": { name: "工具未调用", plain: "未发起必须的工具请求" },
    "S1.M1.2": { name: "重试缺失", plain: "失败后未重试" },
  },
};
const SAMPLE_PD = { clusters: { "S1.M1.1": 120, "S1.M1.2": 40 } };

const PAYLOAD = {
  available: true,
  ok: true,
  total: 1000,
  input_sessions: 400,
  input_traces: 1000,
  attr_sessions: 300,
  attr_traces: 750,
  compact: 900,
  remaining_sessions: 100,
  remaining_traces: 250,
  progress: 0.75,
  eta_minutes: 12,
  updated_at: "2026-11-19T08:30:00Z",
  rates: { attr: 20, compact: 25, parts_attr: 18, parts_compact: 22, realtime_rpm: 140, active_writers: 2, newest_part_age_s: 3 },
  cluster: { traces: 600, pending: 150, models: [{ name: "aime_fast", traces: 600, output_traces: 750, pending: 150 }] },
  queue: { running: 1, locks: [{ model: "aime_fast", heartbeat_age_s: 4 }] },
  models: [{
    name: "aime_fast", input_sessions: 400, input_traces: 1000, attr_traces: 750, compact: 900,
    dates: [
      { date: "2026-10-30", input_sessions: 100, input_traces: 250, attr_traces: 250, compact: 250, remaining_traces: 0 },
      { date: "2026-11-18", input_sessions: 160, input_traces: 400, attr_traces: 300, compact: 360, remaining_traces: 100 },
      { date: "2026-11-19", input_sessions: 140, input_traces: 350, attr_traces: 200, compact: 290, remaining_traces: 150 },
    ],
  }],
  gateways: {
    count: 1, healthy: 1, realtime_rpm: 140, rpm_limit: 500, active_writers: 2, newest_part_age_s: 3, active_replicas: 2,
    control: { paused: false, model_requests: 17, concurrency: 34, compact_backlog: 0 },
    items: [{ name: "gw1", url: "http://gw/v1", ok: true, healthy: true, code: 200, models: ["v4.1"], rpm: 140, rpm_limit: 500, permits: 17, concurrency: 34, active_replicas: 2, active_writers: 2, latency_ms: 42.3, active_ago_s: 4 }],
  },
  history: [[1000, 700, 840], [1300, 750, 900]],
  rpm_history: [[1000, 130, 18, 22], [1300, 140, 18, 22]],
};

test("speed UI has no chunk, no funnel progress bar, and no verbose meta clutter", () => {
  const html = shellHTML(SAMPLE_TAX, SAMPLE_PD);
  assert.ok(!/chunk/i.test(html));
  assert.ok(!/chunk/i.test(speedCss));
  assert.ok(!html.includes("sp-funnel"));
  assert.ok(!speedCss.includes("sp-funnel"));
  assert.ok(!html.includes("spQueue"));
  assert.ok(!html.includes('class="meta'));
  assert.ok(!html.includes(".parts"));
  assert.ok(!speedJs.includes("sp-gw-url"));
  assert.ok(!speedJs.includes("Math.sin(") && !speedJs.includes("Math.cos("), "gateway RPM/latency/rates must never use synthetic sine-wave jitter");
});

test("overview card uses concentric ring chart without explanatory ring tags and shows input, evaluated and clustered traces", () => {
  const html = shellHTML(SAMPLE_TAX, SAMPLE_PD);
  const ov = html.slice(0, html.indexOf("评测流水线"));
  for (const id of ["spRingAttr", "spRingCl", "spRingPct", "spRingClPct", "spInputTraces", "spInputSessions", "spAttrTraces", "spClusterTraces", "spEvalState"]) {
    assert.ok(ov.includes(`id="${id}"`), `overview missing ${id}`);
  }
  assert.ok(!ov.includes("外环") && !ov.includes("内环"), "overview must not contain redundant ring tags");
  assert.ok(!ov.includes("sp-ring-tag") && !speedCss.includes(".sp-ring-tag"));
  assert.ok(!ov.includes("spAttrSessions"), "evaluated count must be trace-only");
});

test("pipeline card reuses native horizontal fx-diagram with pending cluster pool, Ant Design active surge, and no fake controls", () => {
  const html = shellHTML(SAMPLE_TAX, SAMPLE_PD);
  for (const token of [
    'class="fx-diagram is-horiz is-headless has-pool"',
    'class="fx-tree is-horiz"',
    'id="spfxDiagram"',
    'id="spfxPool"',
    'id="spfxPoolFill"',
    'id="spfxPoolNum"',
    "待聚类",
    'id="spfxTree"',
    'id="spfxRootClip"',
    'data-rw="86"',
    'data-rh="156"',
    "is-vroot",
    "fx-leaf-bar",
    'viewBox="0 0 940 540"',
    "fx-ant-active",
    "fx-box fx-in",
    "fx-hub",
    "fx-ring",
    "fx-core",
    "fx-box fx-out",
    "fx-ico is-sev",
    "全部问题",
    "is-phase",
    "is-stage",
    "is-cell",
    "is-leaf",
  ]) {
    assert.ok(html.includes(token), `native horizontal pipeline missing ${token}`);
  }
  for (const removed of ["spfxPause", "spfxSpeed", "fx-label", "原始对话", "轨迹压缩", "问题归因", "层级聚类"]) {
    assert.ok(!html.includes(removed), `speed pipeline must not contain ${removed}`);
  }
  assert.ok(systemCss.includes(".fx-diagram.is-idle") && systemCss.includes("fx-ant-active") && systemCss.includes(".fx-pool"), "pool & Ant Design active surge styles missing");
  assert.ok(html.indexOf("评测流水线") > html.indexOf("评测总览"));
  assert.ok(html.lastIndexOf("<article") < html.indexOf("日期分布"), "日期分布 must be the last card");
  assert.ok(html.includes('id="spDateView"'));
});

test("deriveEvalStatus distinguishes 评测中 / 重评中 / 聚类中 / 空闲中 / 中断中 / 已完成 / 采集中断", () => {
  assert.equal(deriveEvalStatus({ ok: false }).label, "采集中断");
  assert.equal(deriveEvalStatus({ ok: true, gateways: { control: { paused: true } }, rates: { active_writers: 2 } }).label, "中断中");
  const running = deriveEvalStatus({ ok: true, input_traces: 10, remaining_traces: 4, rates: { active_writers: 2 }, gateways: { active_replicas: 3, control: {} } });
  assert.equal(running.label, "评测中");
  assert.equal(running.evalRunning, true);
  assert.equal(running.detail, "3 实例");
  const reevalRunning = deriveEvalStatus({
    ok: true, mode: "pg", input_traces: 100, remaining_traces: 12,
    new_remaining_traces: 0, reeval_remaining_traces: 12,
    rates: { attr: 4.5, cluster: 0 },
    pg_pipeline: { eval_rate_5m: 4.5, cluster_rate_5m: 0, active_workers: [{ worker: "va-0", claimed: 2, expired: 0 }] },
    queue: { running: 2 }, gateways: { control: {} },
  });
  assert.equal(reevalRunning.label, "重评中");
  assert.equal(reevalRunning.reeval, true);
  assert.equal(reevalRunning.evalRunning, true);
  assert.equal(reevalRunning.clusterRunning, false);
  assert.equal(reevalRunning.detail, "1 实例");
  const reevalClaimedZeroRate = deriveEvalStatus({
    ok: true, mode: "pg", input_traces: 100, remaining_traces: 5,
    new_remaining_traces: 0, reeval_remaining_traces: 5,
    rates: { attr: 0, cluster: 0 },
    pg_pipeline: { eval_rate_5m: 0, cluster_rate_5m: 0, active_workers: [{ worker: "va-0", claimed: 5, expired: 0 }] },
    queue: { running: 5 }, gateways: { control: {} },
  });
  assert.equal(reevalClaimedZeroRate.label, "重评中");
  assert.equal(reevalClaimedZeroRate.evalRunning, true);
  const mixedRunning = deriveEvalStatus({
    ok: true, mode: "pg", input_traces: 100, remaining_traces: 15,
    new_remaining_traces: 3, reeval_remaining_traces: 12,
    rates: { attr: 5.0, cluster: 0 },
    pg_pipeline: { eval_rate_5m: 5.0, cluster_rate_5m: 0, active_workers: [{ worker: "va-0", claimed: 3, expired: 0 }] },
    queue: { running: 3 }, gateways: { control: {} },
  });
  assert.equal(mixedRunning.label, "评测中");
  assert.equal(mixedRunning.reeval, false);
  const stalled = deriveEvalStatus({
    ok: true, input_traces: 10, remaining_traces: 4,
    rates: { active_writers: 0, realtime_rpm: 0, newest_part_age_s: 900, attr: 0, compact: 0 },
    queue: { running: 0, locks: [] }, gateways: { control: {}, items: [{ ok: true, active_ago_s: 600 }] },
  });
  assert.equal(stalled.label, "中断中");
  const done = deriveEvalStatus({
    ok: true, input_traces: 10, remaining_traces: 0, cluster: { pending: 0 },
    rates: {}, queue: { locks: [] }, gateways: { control: {}, items: [] },
  });
  assert.equal(done.label, "已完成");
});

test("modelRowsHTML renders compact model selector pills with live progress stats", () => {
  const html = modelRowsHTML(PAYLOAD);
  assert.ok(html.includes('data-sp-model="aime_fast"'));
  assert.ok(html.includes("sp-model-pill"));
  assert.ok(html.includes("75%"));
  assert.ok(html.includes("1,000"));
  assert.ok(html.includes("600"));
  assert.ok(html.includes("250"));
});

test("date distribution uses monthly bar chart and click-to-open concentric ring detail", () => {
  const series = buildMonthlySeries(PAYLOAD, "aime_fast", "");
  assert.deepEqual(series.months, ["2026-10", "2026-11"]);
  assert.equal(series.activeMonth, "2026-11");
  // Trims empty trailing/leading days (PAYLOAD has 11-18 and 11-19 -> 2 focused columns)
  assert.equal(series.days.length, 2);
  assert.equal(series.totals.input_traces, 750);
  assert.equal(series.totals.attr_traces, 500);

  const barHead = monthBarHTML(series);
  assert.ok(barHead.includes("2026 年 11 月"));
  assert.ok(barHead.includes('data-sp-month="2026-10"'));

  const chart = dateChartHTML(series, "2026-11-18");
  assert.ok(chart.includes("sp-mchart-bars"));
  assert.ok(chart.includes('data-sp-day="2026-11-18"'));
  assert.ok(chart.includes('is-selected'));
  assert.ok(chart.includes("sp-bar-val") && chart.includes("sp-bar-pct"));
  assert.ok(!chart.includes("sp-ring-card"));
  assert.ok(speedCss.includes(".sp-day-detail[hidden] { display: none; }"), "close button requires [hidden] to override display:grid");

  const detail = dateDetailHTML(series.byDate.get("2026-11-18"), "aime_fast", "2026-10-30", "2026-11-19");
  assert.ok(detail.includes("2026-11-18"));
  assert.ok(detail.includes("sp-dd-ring"));
  assert.ok(detail.includes("sp-dd-arc is-comp"));
  assert.ok(detail.includes("sp-dd-arc is-attr"));
  assert.ok(detail.includes("75.0%"));
  assert.ok(detail.includes("待测 100"));
});

test("applyData updates concentric rings and KPI counters from real numbers", () => {
  const byId = new Map();
  const node = (id) => {
    const el = {
      id, className: "", textContent: "", _html: "", hidden: false, disabled: false,
      style: { setProperty() {} }, dataset: {}, attributes: {},
      classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
      set innerHTML(v) { this._html = String(v); },
      get innerHTML() { return this._html; },
      setAttribute(k, v) { this.attributes[k] = String(v); },
      getAttribute(k) { return this.attributes[k]; },
      appendChild() {}, replaceChildren() {}, addEventListener() {},
      querySelectorAll() { return []; }, querySelector() { return null; },
      getBoundingClientRect() { return { width: 960, height: 256, left: 0, top: 0, right: 960, bottom: 256 }; },
    };
    byId.set(id, el);
    return el;
  };
  const ids = speedJs.match(/id="(sp[A-Za-z0-9]+)"/g).map((x) => x.slice(4, -1));
  for (const id of new Set(ids)) node(id);
  globalThis.document = {
    documentElement: { dataset: { view: "speed" }, classList: { add() {}, remove() {}, contains() { return false; } } },
    hidden: true,
    createElementNS: (_ns, tag) => node(`ns-${tag}-${Math.random()}`),
    querySelectorAll: () => [],
  };
  const root = {
    querySelector(sel) { return sel.startsWith("#") ? byId.get(sel.slice(1)) || null : null; },
    querySelectorAll() { return []; },
  };
  applyData(root, PAYLOAD);
  assert.equal(byId.get("spInputTraces").textContent, "1,000");
  assert.equal(byId.get("spInputSessions").textContent, "400");
  assert.equal(byId.get("spAttrTraces").textContent, "750");
  assert.equal(byId.get("spClusterTraces").textContent, "600");
  assert.equal(byId.get("spRingPct").textContent, "75.0%");
  assert.equal(byId.get("spRingClPct").textContent, "聚类 60.0%");
  assert.equal(byId.get("spAttrPct").textContent, "待评测 250");
  assert.equal(byId.get("spClusterPct").textContent, "待聚类 150");
  assert.ok(!byId.get("spAttrPct").textContent.includes("占输入"));
  assert.ok(!byId.get("spClusterPct").textContent.includes("占输入"));
  const outOff = Number(byId.get("spRingAttr").getAttribute("stroke-dashoffset"));
  const inOff = Number(byId.get("spRingCl").getAttribute("stroke-dashoffset"));
  assert.ok(Math.abs(outOff - 2 * Math.PI * 64 * 0.25) < 0.05);
  assert.ok(Math.abs(inOff - 2 * Math.PI * 49 * 0.40) < 0.05);
  assert.equal(byId.get("spEvalStateText").textContent, "评测中 · 2 实例");
  assert.ok(byId.get("spModels").innerHTML.includes("aime_fast"));
  applyData(root, { ...PAYLOAD, gateways: { ...PAYLOAD.gateways, control: { paused: true } } });
  assert.equal(byId.get("spEvalStateText").textContent, "中断中 · 调度暂停");
  // When input_traces grows, both evaluated and clustered ratios must adjust downward proportionally.
  applyData(root, { ...PAYLOAD, input_traces: 1500, remaining_traces: 750 });
  assert.equal(byId.get("spRingPct").textContent, "50.0%");
  assert.equal(byId.get("spRingClPct").textContent, "聚类 40.0%");
  const grownOutOff = Number(byId.get("spRingAttr").getAttribute("stroke-dashoffset"));
  const grownInOff = Number(byId.get("spRingCl").getAttribute("stroke-dashoffset"));
  assert.ok(Math.abs(grownOutOff - 2 * Math.PI * 64 * 0.5) < 0.05);
  assert.ok(Math.abs(grownInOff - 2 * Math.PI * 49 * 0.6) < 0.05);
  // When attr_traces and cluster.traces grow on refresh, +n danmu badges trigger only on core counters.
  applyData(root, {
    ...PAYLOAD,
    input_traces: 1500,
    attr_traces: 785,
    cluster: { ...PAYLOAD.cluster, traces: 622, pending: 163 },
  });
  assert.equal(byId.get("spAttrTraces").dataset.lastDanmu, "+35");
  assert.equal(byId.get("spClusterTraces").dataset.lastDanmu, "+22");
  assert.equal(byId.get("spInputTraces").dataset.lastDanmu, undefined);
  assert.equal(byId.get("spClusterPct").dataset.lastDanmu, undefined);
  // When requeue drops attr_traces downward, counters sync immediately without fake +n danmu.
  delete byId.get("spAttrTraces").dataset.lastDanmu;
  applyData(root, {
    ...PAYLOAD,
    mode: "pg",
    input_traces: 1500,
    attr_traces: 600,
    remaining_traces: 900,
    new_remaining_traces: 0,
    reeval_remaining_traces: 900,
    cluster: { traces: 500, pending: 100, models: [{ name: "aime_fast", traces: 500, output_traces: 600, pending: 100 }] },
    pg_pipeline: { eval_rate_5m: 5.0, cluster_rate_5m: 0, active_workers: [{ worker: "va-0", claimed: 2, expired: 0 }], series: [] },
  });
  assert.equal(byId.get("spAttrTraces").textContent, "600");
  assert.equal(byId.get("spAttrPct").textContent, "待重评 900");
  assert.equal(byId.get("spEvalStateText").textContent, "重评中 · 1 实例");
  assert.equal(byId.get("spAttrTraces").dataset.lastDanmu, undefined);
  // Zero throughput must not report running even when locks or gateway probe are fresh.
  const zeroSpeed = deriveEvalStatus({
    ok: true, input_traces: 100, remaining_traces: 40,
    rates: { active_writers: 0, realtime_rpm: 0, attr: 0, compact: 0, parts_attr: 0, parts_compact: 0 },
    queue: { running: 2, locks: [{ heartbeat_age_s: 5 }] },
    gateways: { control: {}, items: [{ ok: true, active_ago_s: 2 }] },
  });
  assert.equal(zeroSpeed.running, false);
  assert.equal(zeroSpeed.label, "中断中");
  assert.ok(speedCss.includes(".sp-danmu") && systemCss.includes(".fx-pool-danmu"));

  // PG mode: eval & cluster speed bucketing, idle status, and cluster-rate card rendering
  const nowTs = 1795759200;
  const pgSeries = [
    [nowTs - 180, 12, 12, 8, 24],
    [nowTs - 120, 18, 18, 10, 30],
    [nowTs - 60, 15, 15, 6, 18],
  ];
  const pgBuilt = buildPgSpeedSamples(pgSeries, 300, nowTs, "eval_cluster");
  assert.equal(pgBuilt.step, 60);
  assert.ok(pgBuilt.samples.some((s) => s.v1 === 18 && s.v2 === 10));
  const pgIdle = deriveEvalStatus({
    ok: true, mode: "pg", input_traces: 100, remaining_traces: 5, cluster: { pending: 0 },
    rates: { attr: 0, cluster: 0, active_writers: 0 }, queue: { running: 0, locks: [] }, gateways: { control: {} },
  });
  assert.equal(pgIdle.label, "空闲中");
  assert.equal(pgIdle.detail, "待评测 5");
  const pgReevalIdle = deriveEvalStatus({
    ok: true, mode: "pg", input_traces: 100, remaining_traces: 7,
    new_remaining_traces: 0, reeval_remaining_traces: 7, cluster: { pending: 0 },
    rates: { attr: 0, cluster: 0, active_writers: 0 }, queue: { running: 0, locks: [] }, gateways: { control: {} },
  });
  assert.equal(pgReevalIdle.label, "空闲中");
  assert.equal(pgReevalIdle.detail, "待重评 7");
  const pgClRun = deriveEvalStatus({
    ok: true, mode: "pg", input_traces: 100, remaining_traces: 0, cluster: { pending: 20 },
    rates: { attr: 0, cluster: 12.5, active_writers: 0 }, queue: { running: 0, locks: [] }, gateways: { control: {} },
  });
  assert.equal(pgClRun.label, "聚类中");
  assert.equal(pgClRun.running, true);
  assert.equal(pgClRun.evalRunning, false);
  assert.equal(pgClRun.clusterRunning, true);

  // PG mode: live gateway RPM & utilization in top card, gateway KPI/table, and RPM chart bucketing
  const pgRpmBuilt = buildPgRpmSamples([[nowTs - 120, 225, 10, 10], [nowTs - 60, 240, 11, 11]], 300, nowTs);
  assert.equal(pgRpmBuilt.step, 60);
  assert.ok(pgRpmBuilt.samples.some((s) => s.v1 === 225 && s.pa === 10));

  applyData(root, {
    ...PAYLOAD,
    mode: "pg",
    new_remaining_traces: 0,
    reeval_remaining_traces: 250,
    pg_pipeline: {
      now_epoch: nowTs,
      eval_rate_5m: 9.8,
      eval_rate_1h: 7.2,
      eval_24h: 12000,
      compact_rate_5m: 9.8,
      cluster_rate_5m: 14.0,
      cluster_rate_1h: 11.5,
      cluster_24h: 320,
      cluster_prob_rate_5m: 42.0,
      cluster_pending_problems: 80,
      cluster_eta_minutes: 5.7,
      last_eval_ago_s: 2,
      last_cluster_ago_s: 15,
      expired_leases: 0,
      active_workers: [{ worker: "va-0", model: "aime_fast", claimed: 25, expired: 0, age_s: 3 }],
      series: pgSeries,
    },
    gateways: {
      count: 1, healthy: 1, realtime_rpm: 221.4, rpm_1h: 175.0, rpm_limit: 300, rpm_source: "key",
      rpm_utilization: 0.738, active_replicas: 3, active_writers: 3, control: { paused: false, model_requests: 200, concurrency: 150 },
      items: [{
        name: "evaluation-gateway", url: "http://gw/v1", ok: true, healthy: true, code: 200,
        models: ["deepseek-v4.1-flash"], rpm: 221.4, rpm_limit: 300, rpm_utilization: 0.738,
        permits: 200, concurrency: 150, latency_ms: 28.4, active_ago_s: 1,
      }],
    },
    rpm_history: [[nowTs - 120, 225, 10, 10], [nowTs - 60, 240, 11, 11]],
  });
  assert.equal(byId.get("spTopGwRpm").textContent, "221.4");
  assert.equal(byId.get("spTopGwUtil").textContent, "73.8%");
  assert.equal(byId.get("spTopGwSub").textContent, "配额 300 · 1h 175.0");
  assert.equal(byId.get("spGwRpm").textContent, "221.4");
  assert.equal(byId.get("spGwRpmSub").textContent, "配额 300");
  assert.equal(byId.get("spPartsAttrSub").textContent, "1h 均速 7.2 · 24h 12,000");
  assert.equal(byId.get("spPartsCompactSub").textContent, "1h 均速 11.5 · 24h 320");
  assert.equal(byId.get("spEtaSub").textContent, "待重评 250 · 待聚类 150");
  assert.equal(byId.get("spGwPartsSub").textContent, "待重评 250");
  assert.equal(byId.get("spGwControlSub").textContent, "未聚类问题 80");
  assert.ok(byId.get("spGateways").innerHTML.includes("73.8%"));
  assert.ok(byId.get("spGateways").innerHTML.includes("evaluation-gateway"));
  assert.equal(byId.get("spWorkersWrap").hidden, false);
  assert.ok(byId.get("spWorkers").innerHTML.includes("va-0"));
});

test("reeval date board and decoupled pipeline idle classes stay consistent", async () => {
  const reevalSeries = buildMonthlySeries({
    models: [{
      name: "aime_expert",
      dates: [{
        date: "2026-11-27", input_sessions: 40, input_traces: 100,
        attr_traces: 80, compact: 80, remaining_traces: 15, reeval_remaining: 15,
      }],
    }],
  }, "aime_expert", "2026-11");
  assert.equal(reevalSeries.totals.remaining_traces, 15);
  assert.equal(reevalSeries.totals.reeval_remaining, 15);
  assert.ok(monthBarHTML(reevalSeries).includes("待重评 <b>15</b>"));
  assert.ok(dateChartHTML(reevalSeries).includes("待重评 15"));
  const detail = dateDetailHTML(reevalSeries.byDate.get("2026-11-27"), "aime_expert");
  assert.ok(detail.includes("待重评 15"));
  assert.ok(detail.includes("<span>待重评</span>"));

  assert.ok(systemCss.includes(".fx-diagram.is-eval-idle") && systemCss.includes(".fx-diagram.is-cluster-idle"));

  // Check mountFxDiagram decoupled evalRunning / clusterRunning classes in headless mode
  const { mountFxDiagram } = await import("../static/js/system.js");
  const classes = new Set();
  const makeEl = () => ({
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      toggle: (c, f) => (f ? classes.add(c) : classes.delete(c)),
      contains: (c) => classes.has(c),
    },
    dataset: {},
    style: { setProperty() {} },
    setAttribute() {},
    getBoundingClientRect: () => ({ left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 }),
    querySelector: () => null,
    querySelectorAll: () => [],
  });
  const diagramEl = makeEl();
  const rootStub = {
    querySelector: (sel) => (sel === "#spfxDiagram" ? diagramEl : null),
    querySelectorAll: () => [],
  };
  globalThis.document = {
    documentElement: { hasAttribute: () => true },
    addEventListener() {},
    removeEventListener() {},
  };
  const ctl = mountFxDiagram(rootStub, SAMPLE_TAX, SAMPLE_PD, { horizontal: true, idPrefix: "spfx", liveControl: true });
  ctl.setLiveProgress({ ratio: 0.8, pending: 20, evalRunning: true, clusterRunning: false, evalRate: 5.0, clusterRate: 0 });
  assert.equal(classes.has("is-idle"), false);
  assert.equal(classes.has("is-eval-idle"), false);
  assert.equal(classes.has("is-cluster-idle"), true);
  ctl.setLiveProgress({ ratio: 0.8, pending: 20, evalRunning: false, clusterRunning: true, evalRate: 0, clusterRate: 6.0 });
  assert.equal(classes.has("is-idle"), false);
  assert.equal(classes.has("is-eval-idle"), true);
  assert.equal(classes.has("is-cluster-idle"), false);
  ctl.destroy();
});

test("distinct active_workers deduplicates multi-model hosts across banner and summary", () => {
  const workers = [
    { worker: "va-0", model: "aime_fast", claimed: 32, expired: 0, age_s: 2 },
    { worker: "va-1", model: "aime_fast", claimed: 32, expired: 0, age_s: 3 },
    { worker: "va-2", model: "aime_fast", claimed: 33, expired: 0, age_s: 4 },
    { worker: "va-2", model: "aime_expert", claimed: 1, expired: 0, age_s: 4 },
  ];
  const pgMultiModelPayload = {
    ok: true,
    mode: "pg",
    input_traces: 1000,
    remaining_traces: 98,
    new_remaining_traces: 0,
    reeval_remaining_traces: 98,
    rates: { attr: 10, cluster: 10 },
    pg_pipeline: {
      eval_rate_5m: 10,
      cluster_rate_5m: 10,
      active_workers: workers,
      active_worker_count: 3,
    },
    queue: { running: 98, reeval_pending: 98, failed: 0, skipped: 0 },
    cluster: { traces: 800, pending: 20 },
    gateways: { control: {}, items: [] },
    models: [],
  };
  const st = deriveEvalStatus(pgMultiModelPayload);
  assert.equal(st.label, "重评中");
  assert.equal(st.detail, "3 实例");

  const byId = new Map();
  const makeNode = (id) => {
    const el = {
      id, className: "", textContent: "", _html: "", hidden: false, disabled: false,
      style: { setProperty() {} }, dataset: {}, attributes: {},
      classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
      set innerHTML(v) { this._html = String(v); },
      get innerHTML() { return this._html; },
      setAttribute(k, v) { this.attributes[k] = String(v); },
      getAttribute(k) { return this.attributes[k]; },
      appendChild() {}, replaceChildren() {}, addEventListener() {},
      querySelectorAll() { return []; }, querySelector() { return null; },
      getBoundingClientRect() { return { width: 960, height: 256, left: 0, top: 0, right: 960, bottom: 256 }; },
    };
    byId.set(id, el);
    return el;
  };
  for (const id of new Set(speedJs.match(/id="(sp[A-Za-z0-9]+)"/g).map((x) => x.slice(4, -1)))) makeNode(id);
  globalThis.document = {
    documentElement: { dataset: { view: "speed" }, classList: { add() {}, remove() {}, contains() { return false; } } },
    hidden: true,
    createElementNS: (_ns, tag) => makeNode(`ns-${tag}-${Math.random()}`),
    querySelectorAll: () => [],
  };
  const root = {
    querySelector(sel) { return sel.startsWith("#") ? byId.get(sel.slice(1)) || null : null; },
    querySelectorAll() { return []; },
  };
  applyData(root, pgMultiModelPayload);
  assert.equal(byId.get("spEvalStateText").textContent, "重评中 · 3 实例");
  assert.equal(byId.get("spGwSummary").textContent, "3 活跃 worker · 持有 98 条");
});

test("3D flip stage and internal_eval back-face enforce zero subheadings/meta clutter and full data alignment", async () => {
  const stage = stageHTML(SAMPLE_TAX, SAMPLE_PD);
  assert.ok(stage.includes('id="spStage"'));
  assert.ok(stage.includes('id="spFront"'));
  assert.ok(stage.includes('id="spBack" hidden'));
  assert.ok(stage.includes('id="spFaceSegDaily"'));
  assert.ok(stage.includes('id="spFaceSegInternal"'));

  const backHtml = internalShellHTML();
  assert.ok(!/<h[3-6]\b/i.test(backHtml), "internal_eval view must not contain secondary headings (h3-h6)");
  assert.ok(!backHtml.includes('class="meta'), "internal_eval view must not contain explanatory .meta text");
  assert.ok(!/chunk/i.test(backHtml));
  assert.ok(!backHtml.includes("sp-rate-card"), "internal_eval must not render redundant 4 rate KPI cards");
  assert.ok(!speedCss.includes("drop-shadow("), "speed.css must not use colored SVG drop-shadow glows");
  assert.ok(!/border-left\s*:/.test(speedCss), "speed.css must not use border-left styling");
  assert.ok(!/\.spi-card\.is-open\s*\{[^}]*grid-column/.test(speedCss), "cards must open in single-task focus view rather than spanning mid-grid");
  for (const title of ["内部评估", "任务速度趋势", "评测记录"]) {
    assert.ok(backHtml.includes(`<h2>${title}</h2>`), `missing card heading ${title}`);
  }
  assert.ok(backHtml.indexOf("<h2>任务速度趋势</h2>") < backHtml.indexOf("<h2>评测记录</h2>"), "任务速度趋势 must sit above 评测记录");
  assert.ok(backHtml.includes('id="spiQueueBar"'), "queued runs must render in a compact single-line queue strip");
  assert.ok(backHtml.includes('id="spiScrubTime"'), "chart scrub readout must dock calmly in the header instead of popping a floating tooltip");
  assert.ok(!speedInternalJs.includes("showTip("), "task speed chart must not use jumping floating showTip popups");
  assert.ok(!/\.spi-task-g\.is-dim\s*\{\s*opacity:\s*0\.14\b/.test(speedCss), "curve dim must stay calm rather than slamming to 0.14");

  // Clamped monotone cubic spline stays smooth and never dips below baseline
  const spikePath = smoothCurvePath([
    { x: 0, y: 150 },
    { x: 20, y: 150 },
    { x: 40, y: 60 },
    { x: 60, y: 150 },
    { x: 80, y: 150 },
  ]);
  assert.ok(spikePath.includes(" C"), "multi-point series must use smooth cubic Bezier curves");
  const ys = [...spikePath.matchAll(/,(-?\d+(?:\.\d+)?)/g)].map((m) => Number(m[1]));
  assert.ok(ys.every((y) => y >= 60 && y <= 150), `monotone curve must stay within [60, 150], got ${ys}`);

  const nowTs = Math.floor(Date.now() / 1000);
  const samplePayload = {
    available: true,
    ok: true,
    updated_at: "2026-12-01T07:30:00Z",
    now_epoch: nowTs,
    slots: { running: 1, max_concurrent: 3, queued: 1, max_queued: 20 },
    rates: { eval_5m: 6.4, eval_1h: 5.1, eval_24h: 420, inference_per_min: 12.5, eta_seconds: 480 },
    summary: {
      active_remaining_cases: 92,
      active_failed_cases: 2,
      active_warn_events: 1,
      finished_runs_7d: 5,
      ready_cases_7d: 850,
      error_cases_7d: 4,
      success_rate_7d: 0.8,
      by_eval_type: {
        internal_eval: { finished_runs: 3, succeeded_runs: 2, partial_runs: 1, failed_runs: 0, cancelled_runs: 0, ready_cases: 500, error_cases: 2 },
        rsi: { finished_runs: 2, succeeded_runs: 1, partial_runs: 0, failed_runs: 1, cancelled_runs: 0, ready_cases: 350, error_cases: 2 },
      },
    },
    eval_types: [
      { key: "rsi", label: "RSI迭代评测" },
      { key: "internal_eval", label: "训练中评测" },
    ],
    active_runs: [{
      round_id: 101, round_key: "run_live_1", model: "aime_expert", eval_type: "internal_eval",
      eval_type_label: "训练中评测", version_tag: "ckpt_800", title: "ckpt_800",
      status: "evaluating", stage: "evaluating", current_step: 5,
      total_targets: 100, candidate_count: 2, total_cases: 200, live_cases: 100,
      pending: 15, ready: 58, failed: 2, rejected: 0, in_progress: 25,
      inf_pct: 85.0, eval_pct: 60.0, eval_rate_per_min: 6.4, inf_rate_per_min: 12.5,
      eta_seconds: 480, exec_duration_s: 720, total_duration_s: 780, warn_error_events: 1,
      inference: { total_count: 100, completed_count: 80, partial_count: 5 },
      candidates: [
        { candidate_key: "base", description: "基线", is_baseline: true, source_mode: "slice", total: 100, pending: 0, in_progress: 0, ready: 100, failed: 0, rejected: 0, ready_pct: 100 },
        { candidate_key: "c1", description: "ckpt_800", is_baseline: false, source_mode: "live", total: 100, pending: 15, in_progress: 25, ready: 58, failed: 2, rejected: 0, ready_pct: 58 },
      ],
      stage_timings: [
        { stage: "queued", label: "排队", seconds: 60 },
        { stage: "waiting_inference", label: "推理", seconds: 420 },
        { stage: "evaluating", label: "评测", seconds: 300 },
      ],
      events: [{ event_id: 1, level: "warn", stage: "waiting_inference", message: "TM partial 重试", created_at: "2026-12-01T07:28:00Z" }],
    }],
    queued_runs: [{
      round_id: 102, round_key: "run_q_2", model: "aime_fast", eval_type: "rsi",
      eval_type_label: "RSI迭代评测", version_tag: "v1201", title: "v1201",
      status: "queued", queue_position: 1, total_targets: 50, candidate_count: 2, total_cases: 100, total_duration_s: 120,
    }],
    history_runs: [{
      round_id: 100, round_key: "run_done_0", model: "aime_expert", eval_type: "rsi",
      eval_type_label: "RSI迭代评测", version_tag: "v1130", title: "v1130",
      status: "succeeded", total_targets: 100, candidate_count: 2, total_duration_s: 1800,
      eval_rate_per_min: 5.2, failed: 0, rejected: 0, finished_at: "2026-12-01T04:00:00Z",
      stage_timings: [{ stage: "evaluating", label: "评测", seconds: 1800 }],
      candidates: [], events: [],
    }],
    series: [[nowTs - 120, 6, 0], [nowTs - 60, 7, 1]],
    series_by_type: { internal_eval: [[nowTs - 120, 6, 0], [nowTs - 60, 7, 1]], rsi: [] },
    series_by_run: [
      { round_key: "run_live_1", title: "ckpt_800", eval_type: "internal_eval", status: "evaluating", is_active: true, points: [[nowTs - 120, 6, 0], [nowTs - 60, 7, 1]] },
      { round_key: "run_done_0", title: "v1130", eval_type: "rsi", status: "succeeded", is_active: false, points: [[nowTs - 180, 5, 0], [nowTs - 120, 4, 0]] },
    ],
  };

  const expandedCard = runCardHTML(samplePayload.active_runs[0], { expanded: true, color: "#2563eb" });
  assert.ok(!/<h[3-6]\b/i.test(expandedCard), "expanded run drilldown must have no h3-h6 subheadings");
  assert.ok(!expandedCard.includes("spi-stage-bar"), "spi-stage-bar must be removed");
  assert.ok(!expandedCard.includes("spi-stepper"), "noisy 6-step stepper must be removed");
  assert.ok(!expandedCard.includes("spi-prog") && !expandedCard.includes('role="progressbar"'), "task cards must not render progress bars");
  assert.ok(!speedCss.includes(".spi-prog"), "speed.css must not keep unused .spi-prog progress bar styles");
  assert.ok(expandedCard.includes("spi-hstats") && expandedCard.includes("spi-cdot is-mapped"));
  assert.ok(expandedCard.includes("spi-drill") && expandedCard.includes("TM partial 重试"));

  const collapsedHist = historyCardHTML(samplePayload.history_runs[0], { color: "#0d9488" });
  assert.ok(collapsedHist.includes("spi-card is-history") && collapsedHist.includes("spi-hstats") && collapsedHist.includes("v1130"));
  assert.ok(!collapsedHist.includes("<table") && !collapsedHist.includes("<tr"), "collapsed history card must render as a card, not a table row");

  const histHtml = historyCardsHTML(samplePayload.history_runs, new Set(["run_done_0"]));
  assert.ok(histHtml.includes("spi-card is-history") && histHtml.includes("is-open") && histHtml.includes("spi-drill") && histHtml.includes("v1130"));
  assert.ok(!histHtml.includes("spi-hrow") && !histHtml.includes("spi-drill-row"), "expanded history card must not use legacy table rows");

  const qBarHtml = queueBarHTML(samplePayload.queued_runs);
  assert.ok(qBarHtml.includes("spi-qchip") && qBarHtml.includes("#1") && qBarHtml.includes("v1201"));
  assert.equal(queueBarHTML([]), "");

  const byId = new Map();
  const makeNode = (id) => {
    const classes = new Set();
    const el = {
      id, className: "", textContent: "", _html: "", hidden: false, disabled: false,
      style: { setProperty() {} }, dataset: {}, attributes: {},
      classList: {
        add(c) { classes.add(c); },
        remove(c) { classes.delete(c); },
        toggle(c, f) { if (f === undefined) { if (classes.has(c)) classes.delete(c); else classes.add(c); } else if (f) classes.add(c); else classes.delete(c); },
        contains(c) { return classes.has(c); },
      },
      set innerHTML(v) { this._html = String(v); },
      get innerHTML() { return this._html; },
      setAttribute(k, v) { this.attributes[k] = String(v); },
      getAttribute(k) { return this.attributes[k]; },
      getBoundingClientRect() { return { width: 960, height: 176, left: 0, top: 0, right: 960, bottom: 176 }; },
    };
    byId.set(id, el);
    return el;
  };
  for (const id of new Set([
    ...speedInternalJs.match(/id="(sp[A-Za-z0-9]+)"/g).map((x) => x.slice(4, -1)),
    "spStage", "spFront", "spBack", "spFaceSegDaily", "spFaceSegInternal", "spInternalBadgeFront", "spInternalBadgeBack",
  ])) makeNode(id);
  byId.get("spStage").dataset.face = "daily";
  byId.get("spBack").hidden = true;

  const root = {
    querySelector(sel) { return sel.startsWith("#") ? byId.get(sel.slice(1)) || null : null; },
    querySelectorAll() { return []; },
  };
  const ist = createInternalState();
  applyInternalData(root, samplePayload, ist);
  assert.equal(byId.get("spiSlotRun").textContent, "1/3");
  assert.equal(byId.get("spiSlotQueue").textContent, "1/20");
  assert.equal(byId.get("spiQueueBar").hidden, false);
  assert.ok(byId.get("spiQueueBar").innerHTML.includes("#1") && byId.get("spiQueueBar").innerHTML.includes("v1201"));
  assert.ok(byId.get("spiChartLegend").innerHTML.includes("ckpt_800") && byId.get("spiChartLegend").innerHTML.includes("v1130"));
  assert.ok(byId.get("spiChartLegend").innerHTML.includes('data-spi-rate="run_live_1"'));
  assert.ok(byId.get("spiLines").innerHTML.includes('data-spi-line="run_live_1"') && byId.get("spiLines").innerHTML.includes('data-spi-line="run_done_0"'));
  assert.ok(byId.get("spiLines").innerHTML.includes(" C"), "rendered speed curves must use smooth cubic segments");
  assert.ok(byId.get("spiPointLayer").innerHTML.includes('data-spi-dot="run_live_1"'), "persistent scrub dots must be pre-mounted");
  assert.ok(byId.get("spiRunsBody").innerHTML.includes("spi-card-grid"));
  assert.ok(byId.get("spiRunsBody").innerHTML.includes("run_live_1"));
  assert.ok(byId.get("spiRunsBody").innerHTML.includes("v1130"));
  assert.ok(!byId.get("spiRunsBody").innerHTML.includes("run_q_2"), "queued runs must stay in the queue bar, never occupy task cards");
  assert.ok(!byId.get("spiRunsBody").innerHTML.includes("<table"), "collapsed paginated card grid must not mix legacy tables");
  assert.equal(byId.get("spiPager").hidden, false);
  assert.ok(byId.get("spiPager").innerHTML.includes("第 1 / 1 页"));
  assert.ok(speedCss.includes(".spi-card-grid") && speedCss.includes(".spi-focus-view") && speedCss.includes(".spi-queue-bar"));

  // Single-task focused view shows ONLY that one task in a dedicated no-progress-bar workbench and hides grid & pager
  ist.focusedKey = "run_live_1";
  applyInternalData(root, samplePayload, ist);
  const focusHtml = byId.get("spiRunsBody").innerHTML;
  assert.ok(focusHtml.includes("spi-focus-view") && focusHtml.includes("全部记录"));
  assert.ok(focusHtml.includes("spi-focus-card") && focusHtml.includes("spi-focus-metrics") && focusHtml.includes("spi-focus-stages"));
  assert.ok(focusHtml.includes("run_live_1") && focusHtml.includes("spi-drill"));
  assert.ok(!focusHtml.includes("spi-prog") && !focusHtml.includes('role="progressbar"'), "focused task view must have zero progress bars");
  assert.ok(!/<h[3-6]\b/i.test(focusHtml), "focused task view must not contain h3-h6 subheadings");
  assert.ok(!focusHtml.includes("v1130"), "focused view must show only the single focused task");
  assert.equal(byId.get("spiPager").hidden, true);
  assert.equal(byId.get("spiQueueBar").hidden, true);
  ist.focusedKey = "";
  applyInternalData(root, samplePayload, ist);
  assert.ok(byId.get("spiRunsBody").innerHTML.includes("spi-card-grid"));

  // Multi-task chart series alignment assigns distinct colors across concurrent/recent runs
  const multi = buildTaskSpeedSeries(samplePayload, 3600, nowTs, "__all__");
  assert.equal(multi.tasks.length, 2);
  assert.equal(multi.tasks[0].round_key, "run_live_1");
  assert.equal(multi.tasks[1].round_key, "run_done_0");
  assert.notEqual(multi.tasks[0].color, multi.tasks[1].color);
  assert.equal(multi.othersSeries, null);

  // Many tasks (>5): keep Top 5 foreground curves + aggregate remainder into "其余 N 个任务", with promotion support
  const manyRunsPayload = {
    ...samplePayload,
    active_runs: [],
    series_by_run: Array.from({ length: 8 }, (_, i) => ({
      round_key: `rk_${i}`,
      title: `任务 ${i}`,
      eval_type: "internal_eval",
      status: i === 0 ? "evaluating" : "succeeded",
      is_active: i === 0,
      points: [[nowTs - (10 + i) * 60, 4 + (i % 3), 0]],
    })),
  };
  const capped = buildTaskSpeedSeries(manyRunsPayload, 3600, nowTs, "__all__");
  assert.equal(capped.tasks.length, 5);
  assert.equal(capped.overflowTasks.length, 3);
  assert.equal(capped.othersSeries.round_key, "__others__");
  assert.equal(capped.othersSeries.count, 3);
  // Promoting task rk_7 moves it into the Top 5 foreground curves
  const promoted = buildTaskSpeedSeries(manyRunsPayload, 3600, nowTs, "__all__", { promoteKeys: ["rk_7"] });
  assert.equal(promoted.tasks[0].round_key, "rk_7");
  assert.ok(speedCss.includes(".sp-workers-wrap") && /max-height\s*:/.test(speedCss) && speedCss.includes("position: sticky"));

  // Closed-loop state derivation (TM 10/10 completed + 9/10 evaluated must NOT show 推理中)
  const dropRun = {
    status: "waiting_inference",
    total_targets: 10,
    live_cases: 10,
    live_done: 9,
    pending: 1,
    in_progress: 0,
    inf_pct: 100.0,
    eval_pct: 90.0,
    inference: { tm_status: "completed", total_count: 10, completed_count: 10, partial_count: 0, failed_count: 0 },
  };
  const resolved = resolveRunDisplay(dropRun);
  assert.equal(resolved.status, "waiting_drop");
  assert.deepEqual(resolved.activeSteps, [5]);
  const dropCard = runCardHTML({ ...samplePayload.active_runs[0], ...dropRun });
  assert.ok(dropCard.includes("待落盘") && !dropCard.includes("推理中"));

  // Pagination across > pageSize runs
  const manyHistory = Array.from({ length: 8 }, (_, i) => ({
    ...samplePayload.history_runs[0],
    round_id: 300 + i,
    round_key: `run_hist_${i}`,
    title: `Hist ${i}`,
  }));
  const pagedPayload = { ...samplePayload, active_runs: [], queued_runs: [], history_runs: manyHistory };
  ist.page = 2;
  applyInternalData(root, pagedPayload, ist);
  assert.ok(byId.get("spiPager").innerHTML.includes("第 2 / 2 页 · 共 8 条"));
  assert.ok(byId.get("spiRunsBody").innerHTML.includes("Hist 6") && !byId.get("spiRunsBody").innerHTML.includes("Hist 0"));
  assert.ok(pagerHTML(1, 3, 18).includes('data-spi-page="3"'));

  // 3D flip face state switch
  globalThis.document = {
    ...(globalThis.document || {}),
    documentElement: { dataset: { view: "speed" }, classList: { add() {}, remove() {}, contains() { return false; } } },
    hidden: true,
    getElementById: () => null,
    querySelectorAll: () => [],
  };
  await flipToFace(root, "internal", { animate: false, syncUrl: false, fetch: false });
  assert.equal(byId.get("spStage").dataset.face, "internal");
  assert.equal(byId.get("spFront").hidden, true);
  assert.equal(byId.get("spBack").hidden, false);

  await flipToFace(root, "daily", { animate: false, syncUrl: false, fetch: false });
  assert.equal(byId.get("spStage").dataset.face, "daily");
  assert.equal(byId.get("spFront").hidden, false);
  assert.equal(byId.get("spBack").hidden, true);

  // Series bucketing
  const { samples } = buildInternalSpeedSamples(samplePayload.series, 300, nowTs);
  assert.ok(samples.length >= 4 && samples.some((s) => s.ready === 7));
});
