import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

// compare.js only touches the DOM inside render(); the pure seam needs the same globals as
// the other front-end tests (core.js reads location.search at import time).
globalThis.location = { search: "" };
globalThis.window = {};
const compareJs = fs.readFileSync(new URL("../static/js/compare.js", import.meta.url), "utf8");
const { parseCompareURL, resolveCompareFace, pickRound, sortPairs, filterPairs, pairDiffKind, pairP0Kind, pairTurnKind, pairModelEntries, roundModelColumns, isSingleModelCompare, rowCountsHTML, severityCountsFromDetail, severityCountsFromRef, severityDistHTML, compareSideIds, compareSideIdsHTML, roundShortTime, roundCandidateSummary, sliceTimelineWindow, filterTimelineRounds, timelineZoomBarHTML, timelineBrushHTML, timelineOverviewModel, timelineOverviewHTML, pagePairs, pairGaps, readyOf, detailReady, timelineModel, splitRoundTitle, timelinePlotHTML, roundEvalType, groupRoundsByTrack } =
  await import("../static/js/compare.js");

const pair = (eq, before, after, q = `题目 ${eq}`) => ({ id: `t${eq}`, eq, q, before: { n: before, detail: "s1" }, after: after == null ? null : { n: after, detail: eq } });

test("compare URL keeps round and pair as separate optional selections", () => {
  assert.deepEqual(parseCompareURL(""), { round: null, pair: null });
  assert.deepEqual(parseCompareURL("?view=compare&product=aime&round=version_20261106_aime_expert&pair=t7"),
    { round: "version_20261106_aime_expert", pair: "t7" });
  assert.deepEqual(parseCompareURL("?view=compare&round=&pair="),
    { round: null, pair: null });
  assert.equal(parseCompareURL("?pair=0").pair, "0");
});

test("an unknown round falls back to the latest, never to nothing", () => {
  const rounds = [{ id: "v1030" }, { id: "v1106" }];
  assert.equal(pickRound(rounds, "v1030").id, "v1030");
  assert.equal(pickRound(rounds, "missing").id, "v1106");
  assert.equal(pickRound(rounds, null).id, "v1106");
  assert.equal(pickRound([], "v1106"), null);
});

test("the question list ranks comparable pairs first, then by how much the question moved", () => {
  const list = sortPairs([pair(3, 2, 2), pair(1, 4, 0), pair(2, 1, 3), pair(4, 5, 0)]);
  assert.deepEqual(list.map((entry) => entry.eq), [4, 1, 2, 3]);
  assert.deepEqual(sortPairs([]), []);
  // A retest without its own detail is one-sided: a real pair always outranks it.
  assert.deepEqual(sortPairs([pair(1, 3, null), pair(2, 0, 1)]).map((entry) => entry.eq), [2, 1]);
  // A fast-model baseline (before === null) is also one-sided, ranked by its after count.
  const fast = { id: "t9", eq: 9, q: "fast", before: null, after: { n: 2, detail: 9 } };
  assert.deepEqual(sortPairs([pair(1, 3, null), fast, pair(2, 0, 1)]).map((entry) => entry.eq), [2, 1, 9]);
});

test("search filters on the question text only and leaves the order alone", () => {
  const list = [pair(1, 0, 1, "问财净利润"), pair(2, 0, 1, "AIME geometry"), pair(3, 0, 1, "净利润排名")];
  assert.deepEqual(filterPairs(list, " 净利润 ").map((entry) => entry.eq), [1, 3]);
  assert.deepEqual(filterPairs(list, "aime").map((entry) => entry.eq), [2]);
  assert.deepEqual(filterPairs(list, "").map((entry) => entry.eq), [1, 2, 3]);
  assert.deepEqual(filterPairs(list, "没有这道题"), []);
  assert.deepEqual(filterPairs([{ id: "x", eq: 1 }], "任意"), []);
});

test("paging clamps to the real page count instead of inventing empty pages", () => {
  const list = Array.from({ length: 120 }, (_, i) => pair(i + 1, 0, 0));
  assert.deepEqual(pagePairs(list, 1), { rows: list.slice(0, 50), page: 1, pages: 3 });
  assert.deepEqual(pagePairs(list, 99).rows, list.slice(100));
  assert.equal(pagePairs(list, 99).page, 3);
  assert.equal(pagePairs(list, 0).page, 1);
  assert.deepEqual(pagePairs([], 5), { rows: [], page: 1, pages: 1 });
});

test("a side without its own detail is a gap, not a copy of the other side", () => {
  assert.deepEqual(pairGaps(pair(1, 2, 3)), { before: false, after: false });
  // eq 0 is a real detail reference.
  assert.deepEqual(pairGaps({ before: { detail: "slug" }, after: { detail: 0 } }), { before: false, after: false });
  assert.deepEqual(pairGaps({ before: { detail: "slug" }, after: { detail: null } }), { before: false, after: true });
  assert.deepEqual(pairGaps({ before: { detail: null }, after: null }), { before: true, after: true });
  assert.deepEqual(pairGaps({ before: null, after: { detail: 3 } }), { before: true, after: false });
  assert.deepEqual(pairGaps({}), { before: true, after: true });
});

test("a lone round sits in the middle of a padded time window, never in a corner", () => {
  const model = timelineModel([{ id: "0_version1106_test", label: "v1106", released_at: "2026-11-06" }], 1200);
  assert.equal(model.nodes.length, 1);
  assert.equal(model.nodes[0].round.id, "0_version1106_test");
  assert.equal(model.nodes[0].side, "up");
  assert.ok(model.nodes[0].x > 40 && model.nodes[0].x < 65, `x=${model.nodes[0].x}`);
  // The ruler spans the padded window: enough months for a full-width hero, all inside the plot.
  assert.ok(model.months.length >= 4, `months=${model.months.length}`);
  const xs = model.months.map((month) => month.x);
  assert.deepEqual(xs, xs.slice().sort((a, b) => a - b));
  assert.ok(xs[0] >= 4 && xs[xs.length - 1] <= 96);
  assert.match(model.months[0].label, /^2026\.\d{1,2}$/);
});

test("rounds are laid out by release date, alternating above and below the axis", () => {
  const rounds = [
    { id: "late", label: "v1112", released_at: "2026-11-12" },
    { id: "early", label: "v1030", released_at: "2026-10-30" },
    { id: "mid", label: "v1106", released_at: "2026-11-06" },
  ];
  const model = timelineModel(rounds, 1200);
  assert.deepEqual(model.nodes.map((node) => node.round.id), ["early", "mid", "late"]);
  assert.deepEqual(model.nodes.map((node) => node.side), ["up", "down", "up"]);
  const xs = model.nodes.map((node) => node.x);
  assert.deepEqual(xs, xs.slice().sort((a, b) => a - b));
});

test("rounds released on the same days keep each side's labels apart", () => {
  const rounds = Array.from({ length: 6 }, (_, i) => ({ id: `r${i}`, label: `v${i}`, released_at: `2026-11-0${i + 1}` }));
  const model = timelineModel(rounds, 1200);
  assert.equal(model.nodes.length, 6);
  for (const side of ["up", "down"]) {
    const xs = model.nodes.filter((node) => node.side === side).map((node) => node.x).sort((a, b) => a - b);
    assert.equal(xs.length, 3);
    for (let i = 1; i < xs.length; i += 1) assert.ok(xs[i] - xs[i - 1] >= 12.5, `${side}: ${xs}`);
  }
  assert.ok(model.nodes.every((node) => node.x >= 4 && node.x <= 96));
});

test("an empty payload or rounds without a release date still produce a usable timeline", () => {
  assert.deepEqual(timelineModel([], 1200), { nodes: [], months: [] });
  const model = timelineModel([{ id: "a", label: "vA" }, { id: "b", label: "vB" }], 1200);
  assert.equal(model.nodes.length, 2);
  assert.ok(model.nodes.every((node) => Number.isFinite(node.x)));
});

test("resolveCompareFace defaults to timeline and enters ab / detail on explicit params or standalone", () => {
  assert.equal(resolveCompareFace("?view=compare&product=aime", { hasAB: true, isStandalone: false }), "timeline");
  assert.equal(resolveCompareFace("?view=compare&product=aime&round=v1106", { hasAB: true, isStandalone: false }), "ab");
  assert.equal(resolveCompareFace("?view=compare&product=aime&face=ab", { hasAB: true, isStandalone: false }), "ab");
  assert.equal(resolveCompareFace("?view=compare&face=detail", { hasAB: true, isStandalone: false }), "detail");
  assert.equal(resolveCompareFace("?view=compare&pair=t7", { hasAB: true, isStandalone: false }), "detail");
  assert.equal(resolveCompareFace("?view=compare", { hasAB: true, isStandalone: true }), "detail");
  assert.equal(resolveCompareFace("?view=compare", { hasAB: false, isStandalone: false }), "detail");
});

test("splitRoundTitle separates parenthetical notes and timelinePlotHTML renders title tooltip", () => {
  assert.deepEqual(splitRoundTitle("1127 内部评测"), { title: "1127 内部评测", note: "" });
  assert.deepEqual(splitRoundTitle("1127 内部评测（Bench500+专项203）"), {
    title: "1127 内部评测",
    note: "Bench500+专项203",
  });
  const model = timelineModel([
    { id: "r1", label: "1127 内部评测（Bench500+专项203）", title: "AIME v1127 内部评测", released_at: "2026-11-27", models: ["expert"] },
  ], 1200);
  const html = timelinePlotHTML(model);
  assert.match(html, /class="compare-tl-name">1127 内部评测</);
  assert.match(html, /class="compare-tl-note">Bench500\+专项203</);
  assert.match(html, /title="AIME v1127 内部评测 · expert"/);
});

test("diff and P0 filters match better, worse, added P0, and cleared P0 pairs", () => {
  const mk = (eq, bN, aN, bP0 = 0, aP0 = 0, bSev = "", aSev = "") => ({
    id: `t${eq}`,
    eq,
    q: `题目 ${eq}`,
    before: { n: bN, p0: bP0, sev: bSev, detail: `b${eq}` },
    after: { n: aN, p0: aP0, sev: aSev, detail: `a${eq}` },
  });
  const list = [
    mk(1, 5, 2, 1, 0, "P0", "P2"), // better + cleared P0
    mk(2, 2, 6, 0, 2, "P2", "P0"), // worse + added P0
    mk(3, 3, 3, 1, 1, "P0", "P0"), // flat + kept P0
    mk(4, 1, 1, 0, 0, "P1", "P0"), // flat + added P0 via sev fallback
    { id: "t5", eq: 5, q: "题目 5", before: null, after: { n: 2, p0: 1, sev: "P0", detail: "a5" } },
  ];
  assert.equal(pairDiffKind(list[0]), "better");
  assert.equal(pairDiffKind(list[1]), "worse");
  assert.equal(pairDiffKind(list[2]), "flat");
  assert.equal(pairDiffKind(list[4]), "");
  assert.equal(pairP0Kind(list[0]), "clear");
  assert.equal(pairP0Kind(list[1]), "add");
  assert.equal(pairP0Kind(list[2]), "keep");
  assert.equal(pairP0Kind(list[3]), "add");
  assert.deepEqual(filterPairs(list, "", "better").map((p) => p.eq), [1]);
  assert.deepEqual(filterPairs(list, "", "worse").map((p) => p.eq), [2]);
  assert.deepEqual(filterPairs(list, "", "p0-add").map((p) => p.eq), [2, 4]);
  assert.deepEqual(filterPairs(list, "", "p0-clear").map((p) => p.eq), [1]);
  assert.deepEqual(filterPairs(list, "题目 4", "p0-add").map((p) => p.eq), [4]);
});

test("rowCountsHTML renders compact color-coded counts for 2 models and N models", () => {
  const two = rowCountsHTML(
    { before: { n: 3 }, after: { n: 7 } },
    { before_label: "线上旧版", after_label: "线上新版(20261127 online-expert)" },
  );
  assert.equal(two.tip, "线上旧版 3 · 线上新版(20261127 online-expert) 7");
  assert.match(two.html, /class="cmp-pair"/);
  assert.match(two.html, />3<\/b>.*>7<\/b>/);

  const four = rowCountsHTML({
    models: [
      { label: "模型A", n: 9 },
      { label: "模型B", n: 4 },
      { label: "模型C", n: 2 },
      { label: "模型D", n: 5 },
    ],
  });
  assert.equal(pairModelEntries({ models: [{ label: "A", n: 1 }, { label: "B", n: 2 }, { label: "C", n: 3 }, { label: "D", n: 4 }] }).length, 4);
  assert.equal(four.count, 4);
  assert.equal(four.tip, "模型A 9 · 模型B 4 · 模型C 2 · 模型D 5");
  assert.match(four.html, /class="cmp-series"/);
  assert.match(four.html, />9<\/b>.*>4<\/b>.*>2<\/b>.*>5<\/b>/);
});

test("pairTurnKind and filterPairs filter single-turn and multi-turn conversations", () => {
  const rows = [
    { id: "s1", eq: 1, q: "single worse", turn: "single", before: { n: 1 }, after: { n: 3 } },
    { id: "m1", eq: 2, q: "multi better", turn: "multi", before: { n: 5 }, after: { n: 2 } },
    { id: "m2", eq: 3, q: "multi worse", session_round: 3, before: { n: 1 }, after: { n: 4 } },
    { id: "u1", eq: 4, q: "unknown", before: { n: 2 }, after: { n: 2 } },
  ];
  assert.equal(pairTurnKind(rows[0]), "single");
  assert.equal(pairTurnKind(rows[1]), "multi");
  assert.equal(pairTurnKind(rows[2]), "multi");
  assert.equal(pairTurnKind(rows[3]), "");
  assert.deepEqual(filterPairs(rows, "", "", "single").map((p) => p.eq), [1]);
  assert.deepEqual(filterPairs(rows, "", "", "multi").map((p) => p.eq), [2, 3]);
  assert.deepEqual(filterPairs(rows, "", "worse", "multi").map((p) => p.eq), [3]);
});

test("groupRoundsByTrack keeps RSI on top, internal_eval below, and appends future tracks dynamically", () => {
  const rounds = [
    { id: "r_legacy", label: "v1106", released_at: "2026-11-06" },
    { id: "r_ie_1", label: "实验A", eval_type: "internal_eval", released_at: "2026-11-30" },
    { id: "r_shadow", label: "影子测试", eval_type: "shadow_eval", released_at: "2026-12-01" },
  ];
  assert.equal(roundEvalType(rounds[0]), "rsi");
  assert.equal(roundEvalType(rounds[1]), "internal_eval");
  const tracks = groupRoundsByTrack(rounds, [
    { key: "rsi", label: "RSI迭代评测" },
    { key: "internal_eval", label: "训练中评测" },
    { key: "shadow_eval", label: "影子评估" },
  ]);
  assert.deepEqual(tracks.map((t) => [t.key, t.label, t.rounds.length]), [
    ["rsi", "RSI迭代评测", 1],
    ["internal_eval", "训练中评测", 1],
    ["shadow_eval", "影子评估", 1],
  ]);

  // Empty internal_eval track is still preserved below RSI
  const onlyRsi = groupRoundsByTrack([rounds[0]]);
  assert.deepEqual(onlyRsi.map((t) => [t.key, t.rounds.length]), [
    ["rsi", 1],
    ["internal_eval", 0],
  ]);
});

test("timelinePlotHTML renders single-candidate pass rate and in-progress badge", () => {
  const model = timelineModel([
    {
      id: "ie_single",
      label: "研报优化单测",
      eval_type: "internal_eval",
      in_progress: true,
      released_at: "2026-12-01",
      models: ["expert"],
      sides: { before: { traces: 100, problem_traces: 18, hits: 25 }, after: null },
    },
  ], 1200);
  const html = timelinePlotHTML(model);
  assert.match(html, /class="compare-tl-status">评测中</);
  assert.match(html, /通过率 82\.0%/);
  assert.match(html, /25 问题/);
});

test("timelineModel and timelinePlotHTML still render time axis ticks when track has zero rounds", () => {
  const fallback = [{ id: "r1", released_at: "2026-11-12" }];
  const emptyModel = timelineModel([], 1200, fallback);
  assert.equal(emptyModel.nodes.length, 0);
  assert.ok(emptyModel.months.length >= 2);
  const html = timelinePlotHTML(emptyModel, "暂无训练中评测轮次");
  assert.match(html, /class="compare-tl-axis"/);
  assert.match(html, /class="compare-tl-tick"/);
  assert.match(html, /暂无训练中评测轮次/);
});

test("severityCountsFromDetail and severityDistHTML render P0-P4 distribution instead of 落点", () => {
  const detail = {
    attribution: {
      turns: [{ problems: [0, 1, 2, 3] }],
      problems: [
        { id: 0, sev: "P0" },
        { id: 1, sev: "P1" },
        { id: 2, sev: "P4" },
        { id: 3, sev: "P4" },
      ],
    },
  };
  const counts = severityCountsFromDetail(detail);
  assert.deepEqual(counts, { P0: 1, P1: 1, P2: 0, P3: 0, P4: 2, total: 4, known: true });
  const html = severityDistHTML(counts);
  assert.doesNotMatch(html, /落点/);
  assert.match(html, /data-act="jump-sev" data-sev="P0"/);
  assert.match(html, /data-act="jump-sev" data-sev="P4"/);
  assert.match(html, /class="cmp-sev-item is-zero[^"]*" data-sev="P2"/);
  assert.match(html, /共 4 项/);

  const clean = severityCountsFromRef({ n: 0 });
  assert.deepEqual(clean, { P0: 0, P1: 0, P2: 0, P3: 0, P4: 0, total: 0, known: true });
  assert.match(severityDistHTML(clean), /无问题/);

  const fromArray = severityCountsFromRef({ sv: [0, 2, 1, 0, 3] });
  assert.deepEqual(fromArray, { P0: 0, P1: 2, P2: 1, P3: 0, P4: 3, total: 6, known: true });
});

test("roundModelColumns, rowCountsHTML and single-model filters match exact 1..N configured models", () => {
  const singleRound = {
    id: "ie_v1201",
    eval_type: "internal_eval",
    models: ["expert"],
    before_label: "线上默认模型联调",
    after_label: "",
    eval_candidates: [{ key: "before", label: "线上默认模型联调", is_baseline: true, ready: true }],
  };
  const p1 = {
    id: "t1", eq: 1, q: "Q1",
    before: { n: 4, p0: 1, sev: "P0", detail: "before-1" },
    after: null,
    models: [{ key: "before", label: "线上默认模型联调", n: 4, p0: 1, sev: "P0", detail: "before-1" }],
  };
  const p2 = {
    id: "t2", eq: 2, q: "Q2",
    before: { n: 0, p0: 0, sev: "GOLD", detail: "before-2" },
    after: null,
    models: [{ key: "before", label: "线上默认模型联调", n: 0, p0: 0, sev: "GOLD", detail: "before-2" }],
  };
  assert.equal(isSingleModelCompare(singleRound, [p1, p2]), true);
  assert.deepEqual(roundModelColumns(singleRound, p1).map((c) => [c.prefix, c.label]), [["b", "线上默认模型联调"]]);
  const singleRow = rowCountsHTML(p1, singleRound);
  assert.equal(singleRow.count, 1);
  assert.match(singleRow.html, /class="cmp-single"/);
  assert.match(singleRow.html, />4<\/b>/);
  assert.deepEqual(filterPairs([p1, p2], "", "has-prob").map((p) => p.eq), [1]);
  assert.deepEqual(filterPairs([p1, p2], "", "clean").map((p) => p.eq), [2]);
  assert.deepEqual(filterPairs([p1, p2], "", "has-p0").map((p) => p.eq), [1]);

  // 3 configured models yield exactly 3 columns
  const threePair = {
    id: "t3", eq: 3, q: "Q3",
    models: [
      { key: "before", label: "基线", n: 5, detail: "before-3" },
      { key: "after", label: "候选A", n: 2, detail: "after-3" },
      { key: "candidate_model_3", label: "候选B", n: 1, detail: "candidate_model_3-3" },
    ],
  };
  assert.deepEqual(roundModelColumns({ models: ["expert"] }, threePair).map((c) => [c.prefix, c.label]), [
    ["b", "基线"],
    ["a", "候选A"],
    ["m2", "候选B"],
  ]);

  // Two-model row renders centered inline SVG arrow
  const twoRow = rowCountsHTML({ before: { n: 0 }, after: { n: 9 } });
  assert.match(twoRow.html, /class="cmp-arr-svg"/);

  // Single-node timeline splits 通过率 prefix from percentage figure
  const tlHtml = timelinePlotHTML(timelineModel([{
    id: "ie_v1201", label: "v1201", eval_type: "internal_eval", released_at: "2026-12-01",
    sides: { before: { traces: 9, problem_traces: 6, hits: 9 }, after: null },
  }], 1200));
  assert.match(tlHtml, /class="compare-tl-pct-k">通过率<\/small> 33\.3%/);
});

test("compareSideIds and compareSideIdsHTML expose session id and trace id without truncation or hover title", () => {
  const detail = {
    ids: { session: "thread_17ba4532ef304091bc2fc0d9104a5cb0", trace: "trace-fallback-0" },
    input: { traces: [{ trace_id: "e23fc0d4-f5b8-48af-a603-53fc2947fb12" }, { trace_id: "trace-round-2" }] },
  };
  assert.deepEqual(compareSideIds(detail, { trace: 0 }), [
    ["Session ID", "thread_17ba4532ef304091bc2fc0d9104a5cb0"],
    ["Trace ID", "e23fc0d4-f5b8-48af-a603-53fc2947fb12"],
  ]);
  assert.deepEqual(compareSideIds(detail, { trace: 1 }), [
    ["Session ID", "thread_17ba4532ef304091bc2fc0d9104a5cb0"],
    ["Trace ID", "trace-round-2"],
  ]);
  // Fallback to ref trace before detail finishes loading
  assert.deepEqual(compareSideIds(null, null, { trace: "f635826f-d415-445e-bc97-fbc2417b5c3b" }), [
    ["Trace ID", "f635826f-d415-445e-bc97-fbc2417b5c3b"],
  ]);
  const html = compareSideIdsHTML(detail, { trace: 0 });
  assert.match(html, /data-copy="thread_17ba4532ef304091bc2fc0d9104a5cb0"/);
  assert.match(html, /data-copy="e23fc0d4-f5b8-48af-a603-53fc2947fb12"/);
  assert.match(html, />thread_17ba4532ef304091bc2fc0d9104a5cb0<\/code>/);
  assert.doesNotMatch(html, /title=/);
});

test("adaptive timeline scales to hours/days and slices frequent training evals into 6-node windows", () => {
  // 12 high-frequency training evals across 2026-12-01 (same day, hourly timestamps)
  const sameDayRuns = Array.from({ length: 12 }, (_, i) => ({
    id: `ie_${i}`,
    label: i % 2 === 0 ? `线上模型小批量测试 #${i}` : `ckpt_${i * 100}`,
    eval_type: "internal_eval",
    in_progress: i === 3 || i === 11,
    released_at: "2026-12-01",
    created_at: `2026-12-01T${String(9 + Math.floor(i / 2)).padStart(2, "0")}:${i % 2 === 0 ? "10" : "45"}:00+08:00`,
    models: [i % 3 === 0 ? "fast" : "expert"],
    targets: 10,
    common: { total: i === 11 ? 7 : 10 },
    eval_candidates: [{ key: "before", label: `cand_${i}` }],
    sides: { before: { traces: 10, problem_traces: 4, hits: 12 }, after: null },
  }));

  // Default window lands on the latest 6 rounds (page 2 of 2)
  const latestWin = sliceTimelineWindow(sameDayRuns, { adaptive: true });
  assert.equal(latestWin.total, 12);
  assert.equal(latestWin.totalPages, 2);
  assert.equal(latestWin.page, 2);
  assert.equal(latestWin.rangeStart, 7);
  assert.equal(latestWin.rangeEnd, 12);
  assert.deepEqual(latestWin.items.map((r) => r.id), ["ie_6", "ie_7", "ie_8", "ie_9", "ie_10", "ie_11"]);

  // Adaptive scale picks hourly ticks for same-day timestamped runs (never fake future months like 2027.01)
  const hourModel = timelineModel(latestWin.items, 1200, [], { adaptive: true });
  assert.equal(hourModel.scale, "hour");
  assert.equal(hourModel.nodes.length, 6);
  assert.ok(hourModel.months.every((m) => !/2027/.test(m.label || "")));
  assert.match(hourModel.months[0].label, /^\d{2}-\d{2} \d{2}:00$/);

  // Strict zero-overlap & edge-safe guarantee for fixed 216px cards across clustered same-day timestamps
  for (const w of [960, 1200]) {
    const tightModel = timelineModel([
      { id: "c1", label: "Fast SFT-v4 摸底", released_at: "2026-12-01", created_at: "2026-12-01T14:12:00+08:00" },
      { id: "c2", label: "ckpt_1000 专项回归", released_at: "2026-12-01", created_at: "2026-12-01T15:45:00+08:00" },
      { id: "c3", label: "v1201", released_at: "2026-12-01", created_at: "2026-12-01T16:00:00+08:00" },
      { id: "c4", label: "ckpt_1200 RL 对比", released_at: "2026-12-01", created_at: "2026-12-01T17:20:00+08:00" },
      { id: "c5", label: "线上模型小批量测试", released_at: "2026-12-01", created_at: "2026-12-01T18:10:00+08:00" },
      { id: "c6", label: "线上模型小批量测试", released_at: "2026-12-01", created_at: "2026-12-01T18:35:00+08:00" },
    ], w, [], { adaptive: true });
    for (const side of ["up", "down"]) {
      const xsPx = tightModel.nodes.filter((n) => n.side === side).map((n) => (n.x / 100) * w).sort((a, b) => a - b);
      assert.ok(xsPx[0] >= 108, `left clip at w=${w}: ${xsPx[0]}`);
      assert.ok(xsPx[xsPx.length - 1] <= w - 108, `right clip at w=${w}: ${xsPx[xsPx.length - 1]}`);
      for (let i = 1; i < xsPx.length; i += 1) {
        assert.ok(xsPx[i] - xsPx[i - 1] >= 239.5, `overlap on ${side} at w=${w}: ${xsPx}`);
      }
    }
  }

  const plotHtml = timelinePlotHTML(hourModel, "", { preciseTime: true, isLatestWindow: true });
  assert.match(plotHtml, /7\/10 题/);
  assert.match(plotHtml, /is-latest/);
  assert.match(plotHtml, /12-01 \d{2}:\d{2}/);

  // Earlier window does not highlight latest dot
  const earlierWin = sliceTimelineWindow(sameDayRuns, { page: 1, adaptive: true });
  assert.equal(earlierWin.page, 1);
  assert.deepEqual(earlierWin.items.map((r) => r.id), ["ie_0", "ie_1", "ie_2", "ie_3", "ie_4", "ie_5"]);
  const earlierHtml = timelinePlotHTML(timelineModel(earlierWin.items, 1200, [], { adaptive: true }), "", {
    preciseTime: true,
    isLatestWindow: false,
  });
  assert.doesNotMatch(earlierHtml, /is-latest/);

  // Multi-day runs (or date-only same-day runs) pick daily ticks instead of hourly or monthly
  const multiDayRuns = [
    { id: "d1", label: "d1", released_at: "2026-11-28", created_at: "2026-11-28T10:00:00+08:00" },
    { id: "d2", label: "d2", released_at: "2026-12-01", created_at: "2026-12-01T14:00:00+08:00" },
  ];
  const dayModel = timelineModel(multiDayRuns, 1200, [], { adaptive: true });
  assert.equal(dayModel.scale, "day");
  assert.match(dayModel.months[0].label, /^\d{2}-\d{2}$/);

  const dateOnlySameDay = [
    { id: "s1", label: "s1", released_at: "2026-12-01" },
    { id: "s2", label: "s2", released_at: "2026-12-01" },
  ];
  const dateOnlyModel = timelineModel(dateOnlySameDay, 1200, [], { adaptive: true });
  assert.equal(dateOnlyModel.scale, "day");
  assert.ok(dateOnlyModel.months.every((m) => !/2027/.test(m.label || "")));

  // Continuous offset scrubbing supports smooth lens dragging (e.g. offset 2 -> items 2..7)
  const scrubbed = sliceTimelineWindow(sameDayRuns, { offset: 2, windowSize: 6, adaptive: true });
  assert.equal(scrubbed.start, 2);
  assert.equal(scrubbed.end, 8);
  assert.deepEqual(scrubbed.items.map((r) => r.id), ["ie_2", "ie_3", "ie_4", "ie_5", "ie_6", "ie_7"]);

  // Zoom bar uses a clean sliding segmented 全览/局部 switch (no +/- or 较早/较新) uniformly for any track with >=2 rounds
  const zoomLocal = timelineZoomBarHTML({ zoom: "local", total: 12 });
  assert.match(zoomLocal, /data-tl-zoomseg/);
  assert.match(zoomLocal, /seg-knob/);
  assert.match(zoomLocal, /全览/);
  assert.match(zoomLocal, /局部/);
  assert.doesNotMatch(zoomLocal, /data-tl-zoom=|较早|较新/);
  assert.match(timelineZoomBarHTML({ zoom: "local", total: 3 }), /data-tl-zoomseg/);
  assert.equal(timelineZoomBarHTML({ zoom: "local", total: 1 }), "");
  // Status filter pills (评测中/已完成) removed from timeline headers to save space
  assert.ok(!compareJs.includes("data-tl-status"), "timeline header must not render 评测中/已完成 status filter pills");

  // Overview mode plots ALL 12 runs on a panoramic trend timeline without card overlap
  const ovModel = timelineOverviewModel(sameDayRuns, 1200, [], { adaptive: true });
  assert.equal(ovModel.nodes.length, 12);
  const ovHtml = timelineOverviewHTML(ovModel, "", { preciseTime: true });
  assert.match(ovHtml, /compare-tl-ov-line/);
  assert.match(ovHtml, /compare-tl-ov-dot/);
  assert.match(ovHtml, /data-ov-pop/);

  // Bottom panoramic brush renders all 12 tick-dots and draggable lens
  const brushHtml = timelineBrushHTML(latestWin, { preciseTime: true });
  assert.match(brushHtml, /compare-tl-brush/);
  assert.match(brushHtml, /data-tl-lens/);
  assert.match(brushHtml, /7–12 \/ 12/);
  assert.equal(timelineBrushHTML(sliceTimelineWindow(sameDayRuns.slice(0, 4), { adaptive: true })), "");

  // Inline filters by status, model, and search query
  assert.deepEqual(filterTimelineRounds(sameDayRuns, { status: "running" }).map((r) => r.id), ["ie_3", "ie_11"]);
  assert.equal(filterTimelineRounds(sameDayRuns, { status: "done" }).length, 10);
  assert.equal(filterTimelineRounds(sameDayRuns, { model: "fast" }).length, 4);
  assert.equal(filterTimelineRounds(sameDayRuns, { q: "ckpt_500" }).length, 1);

  // Helper formatting
  assert.equal(roundShortTime({ released_at: "2026-12-01" }), "2026-12-01");
  assert.match(roundShortTime({ created_at: "2026-12-01T18:15:00+08:00" }), /^\d{2}-\d{2} \d{2}:\d{2}$/);
  assert.equal(roundCandidateSummary({ eval_candidates: [{ label: "A" }, { label: "B" }] }), "A vs B");
  assert.equal(roundCandidateSummary({ eval_candidates: [{ label: "A" }, { label: "B" }, { label: "C" }] }), "A / B +1");
});
