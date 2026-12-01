import assert from "node:assert/strict";
import test from "node:test";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

// The detail pane lives in one module so samples and compare share it; these checks keep the
// seam honest: prefixed ids for side-by-side panes, no second copy of the detail code.
globalThis.location = { search: "" };
globalThis.window = {};
const dir = path.dirname(fileURLToPath(import.meta.url));
const {
  detailPaneHTML, detailIds, utOf, isLostRow, USER_TYPE_SHORT,
  mergeSessionDetails, dropSubsetParts, hasSessionComment, roundQuestionOf,
  sortSessionRows, canLazyLoadSession, pickLazyRound, buildLazyRoundDetail,
  blockPageLimit, splitBlockPages, pageIndexForOffset, pageWindow,
  isContextBlock, splitUserBlocks, contextMeta,
  extractUserStamp, formatMessageTime, userMessageTime, extractTurnHistory,
  isLongFoldText, canFlipHumanRead, effectiveDetail, humanReadPillHTML,
} = await import("../static/js/sample_detail.js");
const { sessionRows } = await import("../static/js/compare.js");

test("detail pane ids carry the prefix so two panes can coexist", () => {
  const first = detailPaneHTML("");
  const second = detailPaneHTML("b");
  for (const name of ["shead", "sanatomy", "sout", "stl", "sattr"]) {
    assert.ok(first.includes(`id="${name}"`), `${name} in the unprefixed pane`);
    assert.ok(second.includes(`id="b${name}"`), `${name} in the prefixed pane`);
    assert.ok(!second.includes(`id="${name}"`), `${name} must not stay unprefixed`);
  }
  assert.ok(second.includes('class="pane-scroll"'));
});

test("id line shows the current trace once and never a case id", () => {
  const D = {
    ids: { session: "thread_s1", trace: "thread_s1", case: "case_1" },
    input: { traces: [{ trace_id: "t1" }, { trace_id: "t2" }] },
  };
  assert.deepEqual(detailIds(D, 1), [["会话 ID", "thread_s1"], ["Trace ID", "t2"]]);
  const same = { ids: { session: "thread_s1", trace: "thread_s1" }, input: { traces: [{ trace_id: "thread_s1" }] } };
  assert.deepEqual(detailIds(same, 0), [["会话 ID", "thread_s1"]],
    "a trace id equal to the session id is redundant");
});

test("user type helpers match the dashboard vocabulary", () => {
  assert.equal(utOf({ ut: "real" }), "real");
  assert.equal(utOf({ ut: "nope" }), "unknown");
  assert.equal(USER_TYPE_SHORT.real, "真实");
  assert.equal(isLostRow({ ul: 1 }), true);
  assert.equal(isLostRow({ sp: "lost" }), true);
  assert.equal(isLostRow({}), false);
});

test("samples.js keeps the list and delegates the detail to the shared module", () => {
  const source = fs.readFileSync(path.join(dir, "../static/js/samples.js"), "utf8");
  assert.ok(source.includes("createSampleDetail"));
  assert.ok(source.includes("roundQuestion: true"), "samples page headline must follow the selected round's user message");
  assert.ok(source.includes("detailPaneHTML()"));
  for (const gone of ["function loadSession", "function renderOut", "function attrHTML", "function drawThreads"]) {
    assert.ok(!source.includes(gone), `${gone} must live in sample_detail.js only`);
  }
});

test("roundQuestionOf follows the selected trace's user message and falls back in session view", () => {
  const D = {
    question: "National security is easily rationalized",
    input: {
      traces: [
        { messages: [{ k: "user", blocks: [{ x: ["Round 1 question"] }] }] },
        { messages: [{ k: "user", blocks: [{ x: ["Suppose to work that way"] }] }] },
        { messages: [{ k: "answer", blocks: [{ x: ["No user msg"] }] }] },
      ],
    },
  };
  assert.equal(roundQuestionOf(D, 0, false), "Round 1 question");
  assert.equal(roundQuestionOf(D, 1, false), "Suppose to work that way");
  assert.equal(roundQuestionOf(D, 2, false), "National security is easily rationalized");
  assert.equal(roundQuestionOf(D, 1, true), "National security is easily rationalized");
});


/* ---- 单 trace 输出 → 会话详情聚合 ------------------------------------------------- */
function traceDetail(trace, summary = "", problems = 1) {
  return {
    slug: trace,
    detail: {
      product: "aime", split: "daily", model: "aime_fast", date: "2026-10-01",
      question: "Q", question_zh: null, lang: "en",
      ids: { session: "thread_s1", trace }, meta: { request_time: "2026-10-01 10:00:00", app: "app", comefrom: "web" },
      session_meta: { app: "app", comefrom: "web" },
      input: { traces: [{ trace_id: trace, meta: { trace_id: trace }, messages: [{ k: "user", blocks: [] }] }], missing: false },
      attribution: {
        summary,
        turns: [{ trace_id: trace, summary: summary || "trace summary", problems: Array.from({ length: problems }, (_, i) => i) }],
        problems: Array.from({ length: problems }, (_, i) => ({ id: i, ev: [i] })),
        session_problems: [],
      },
      compact: { overview: [], turns: [] },
      evidence: Array.from({ length: problems }, (_, i) => ({ q: `ev${i}` })),
    },
  };
}

test("per-trace parts merge into one session with re-indexed problems and evidence", () => {
  const a = traceDetail("t1");
  const b = traceDetail("t2");
  const D = mergeSessionDetails([a, b], { sp: "daily", m: "aime_fast", sid: "thread_s1", q: "Q", d: "2026-10-01" }, "aime");
  assert.equal(D.input.traces.length, 2);
  assert.equal(D.attribution.turns.length, 2);
  assert.equal(D.attribution.problems.length, 2);
  assert.equal(D.evidence.length, 2);
  assert.deepEqual(D.attribution.problems.map((p) => p.id), [0, 1]);
  assert.deepEqual(D.attribution.problems[1].ev, [1], "second part's evidence ids are offset into the merged list");
  assert.deepEqual(D.rounds.map((r) => r.trace), [0, 1]);
  assert.deepEqual(D.rounds.map((r) => r.tid), ["t1", "t2"]);
  assert.deepEqual(D.session_meta, { app: "app", comefrom: "web" });
  assert.deepEqual(D.input.traces.map((t) => t.meta.trace_id), ["t1", "t2"]);
});

test("session comment only exists when a part carries a session_summary field", () => {
  const plain = mergeSessionDetails([traceDetail("t1"), traceDetail("t2")],
    { sp: "daily", m: "aime_fast", sid: "thread_s1", q: "Q", d: "2026-10-01" }, "aime");
  assert.equal(plain.attribution.summary, "");
  assert.equal(hasSessionComment(plain), false, "new per-trace output must not invent a session comment");

  const withComment = mergeSessionDetails([traceDetail("t1", "整段会话点评"), traceDetail("t2")],
    { sp: "daily", m: "aime_fast", sid: "thread_s1", q: "Q", d: "2026-10-01" }, "aime");
  assert.equal(withComment.attribution.summary, "整段会话点评");
  assert.equal(hasSessionComment(withComment), true, "old / post-processed data keeps its session comment");
});

test("a full-session part wins over its per-trace parts", () => {
  const full = traceDetail("t1", "会话点评");
  full.detail.attribution.turns.push({ trace_id: "t2", summary: "", problems: [1] });
  full.detail.input.traces.push({ messages: [] });
  full.detail.attribution.problems.push({ id: 1, ev: [1] });
  full.detail.evidence.push({ q: "ev1" });
  const onlyT1 = traceDetail("t1");
  const onlyT2 = traceDetail("t2");
  const kept = dropSubsetParts([onlyT1, full, onlyT2]);
  assert.deepEqual(kept.map((part) => part.slug), ["t1"], "the aggregated detail contains both traces");
  const D = mergeSessionDetails(kept, { sp: "daily", m: "aime_fast", sid: "thread_s1", q: "Q", d: "2026-10-01" }, "aime");
  assert.equal(D.attribution.turns.length, 2);
  assert.equal(D.attribution.summary, "会话点评");
});

test("compare finds the whole session's rows by session id and model", () => {
  const rows = [
    { s: "a", sid: "thread_s1", m: "aime_fast", sp: "daily" },
    { s: "b", sid: "thread_s1", m: "aime_fast", sp: "daily" },
    { s: "c", sid: "thread_s1", m: "aime_expert", sp: "daily" },
    { s: "d", sid: "thread_s2", m: "aime_fast", sp: "daily" },
  ];
  assert.deepEqual(sessionRows(rows, "thread_s1", "aime_fast", "daily").map((row) => row.s), ["a", "b"]);
  assert.deepEqual(sessionRows(rows, "thread_s1", "", "").map((row) => row.s), ["a", "b", "c"]);
  assert.deepEqual(sessionRows(rows, "missing", "", ""), []);
});

test("large per-trace sessions use lazy round loading with deterministic ordering and targeting", () => {
  const rows = Array.from({ length: 25 }, (_, i) => ({
    s: `slug_${String(24 - i).padStart(2, "0")}`,
    d: i < 10 ? "2026-11-21" : "2026-11-20",
    tid: `20003020${String(1000 + (24 - i))}`,
    w: i === 5 ? "P0" : "P2",
    sv: i === 5 ? [1, 0, 0, 0, 0] : [0, 0, 1, 0, 0],
  }));
  const sorted = sortSessionRows(rows);
  assert.equal(canLazyLoadSession(sorted), true);
  assert.equal(canLazyLoadSession(sorted.slice(0, 5)), false, "small sessions stay eager");
  assert.equal(canLazyLoadSession([{ ...sorted[0], tr: 2 }, ...sorted.slice(1)]), false, "multi-trace parts stay eager");
  assert.equal(canLazyLoadSession(sorted.map(({ tid, ...rest }) => rest), "t-missing"), false, "deep-link trace falls back when tid is absent");

  assert.equal(pickLazyRound(sorted).round, 24, "defaults to the chronologically last round");
  assert.equal(pickLazyRound(sorted, { focusSlug: "slug_10" }).round, sorted.findIndex((r) => r.s === "slug_10"));
  assert.equal(pickLazyRound(sorted, { focusTrace: "200030201012" }).round, sorted.findIndex((r) => r.tid === "200030201012"));
  assert.equal(pickLazyRound(sorted, { focusTrace: "nonexistent" }).traceMiss, "nonexistent");
  assert.equal(pickLazyRound(sorted, { sev: "P0" }).round, sorted.findIndex((r) => r.w === "P0"));

  const active = traceDetail("200030201024").detail;
  const D = buildLazyRoundDetail(active, sorted, 24, { sid: "thread_s1" }, "aime");
  assert.equal(D.rounds.length, 25);
  assert.equal(D.rounds[24].loaded, true);
  assert.equal(D.rounds[24].trace, 0);
  assert.equal(D.rounds[0].loaded, false);
  assert.equal(D.rounds[0].trace, -1);
});

test("splitBlockPages preserves every character without elision and snaps to line breaks", () => {
  assert.deepEqual(splitBlockPages("", 1000), []);
  assert.equal(splitBlockPages("short text", 1000).length, 1);
  // Slightly over pageSize (<= 1.2x) stays on one page to avoid a tiny trailing page.
  assert.equal(splitBlockPages("a".repeat(1150), 1000).length, 1);

  const lines = Array.from({ length: 200 }, (_, i) => `line-${String(i).padStart(3, "0")}: ${"x".repeat(40)}\n`).join("");
  const pages = splitBlockPages(lines, 1000);
  assert.ok(pages.length > 5);
  assert.equal(pages.map((p) => p.text).join(""), lines, "concatenation must recover the exact original text");
  assert.equal(pages[0].start, 0);
  assert.equal(pages[pages.length - 1].end, lines.length);
  for (let i = 1; i < pages.length; i += 1) {
    assert.equal(pages[i].start, pages[i - 1].end, "pages must be contiguous");
    assert.ok(pages[i - 1].text.endsWith("\n"), "page cuts should snap to newline boundaries when nearby");
  }
  assert.equal(pageIndexForOffset(pages, 0), 0);
  assert.equal(pageIndexForOffset(pages, lines.length - 1), pages.length - 1);
  const mid = Math.floor(lines.length / 2);
  const midPage = pageIndexForOffset(pages, mid);
  assert.ok(mid >= pages[midPage].start && mid < pages[midPage].end);
});

test("splitBlockPages handles long single-line JSON and UTF-16 surrogate pairs safely", () => {
  const raw = "A".repeat(999) + "😀" + "B".repeat(2500);
  const pages = splitBlockPages(raw, 1000);
  assert.ok(pages.length >= 3);
  assert.equal(pages.map((p) => p.text).join(""), raw);
  // Ensure no page ends with an unpaired high surrogate.
  for (const p of pages) {
    const last = p.text.charCodeAt(p.text.length - 1);
    assert.ok(!(last >= 0xd800 && last <= 0xdbff), "must not split a surrogate pair");
  }
  assert.equal(blockPageLimit("result"), 3200);
  assert.equal(blockPageLimit("answer"), 14000);
  assert.equal(blockPageLimit("llm", "think"), 3200);
});

test("pageWindow keeps page navigation compact for large blocks", () => {
  assert.deepEqual(pageWindow(0, 5), [0, 1, 2, 3, 4]);
  assert.deepEqual(pageWindow(0, 12), [0, 1, 2, 3, "…", 11]);
  assert.deepEqual(pageWindow(5, 12), [0, "…", 4, 5, 6, "…", 11]);
  assert.deepEqual(pageWindow(11, 12), [0, "…", 8, 9, 10, 11]);
});

test("splitUserBlocks and contextMeta separate injected context and exclude it from roundQuestionOf", () => {
  const blocks = [
    { l: null, x: ["Ok noted"], n: 8 },
    { l: "context:attachments_empty", x: ["# Content of attachments...\n"], n: 558 },
    { l: "context:internal", x: ["# Context (internal)\nUser KYC..."], n: 4700 },
  ];
  assert.equal(isContextBlock(blocks[0]), false);
  assert.equal(isContextBlock(blocks[1]), true);
  assert.equal(isContextBlock("context:planning"), true);
  assert.equal(blockPageLimit("user", "context:internal"), 4000);

  const { main, context } = splitUserBlocks(blocks);
  assert.deepEqual(main.map((x) => x.bi), [0]);
  assert.deepEqual(context.map((x) => x.bi), [1, 2]);

  const meta = contextMeta(context);
  assert.equal(meta.totalChars, 5258);
  assert.equal(meta.hasAttachments, false);
  assert.equal(meta.sections[0].empty, true);
  assert.equal(meta.sections[1].empty, false);
  assert.equal(meta.sections[1].label, "内部上下文");

  const withAtt = contextMeta([{ b: { l: "context:attachments", x: ["file content"], n: 12 }, bi: 1 }]);
  assert.equal(withAtt.hasAttachments, true);
  assert.equal(withAtt.sections[0].empty, false);

  const D = {
    question: "Fallback",
    input: { traces: [{ messages: [{ k: "user", blocks }] }] },
  };
  assert.equal(roundQuestionOf(D, 0, false), "Ok noted");
});

test("userMessageTime extracts inline stamp or falls back to trace/meta request_time in product timezone", () => {
  const stampedMsg = {
    k: "user",
    blocks: [{ l: null, x: ["[2026-11-30T08:33:47-05:00] I misspoke, I meant IBB AND XBI rotation"] }],
  };
  assert.deepEqual(extractUserStamp(stampedMsg), {
    iso: "2026-11-30T08:33:47-05:00",
    stripLen: "[2026-11-30T08:33:47-05:00] ".length,
  });
  const D1 = { product: "aime", input: { traces: [{ meta: {}, messages: [stampedMsg] }] } };
  assert.equal(userMessageTime(D1, 0, stampedMsg)?.label, "2026-11-30 08:33:47");
  assert.equal(roundQuestionOf(D1, 0, false), "I misspoke, I meant IBB AND XBI rotation");

  const plainMsg = { k: "user", blocks: [{ l: null, x: ["Delete all three META alerts"] }] };
  const D2 = {
    product: "aime",
    meta: { request_time: "2026-11-30T13:31:05Z" },
    input: { traces: [{ meta: {}, messages: [plainMsg] }] },
  };
  assert.equal(userMessageTime(D2, 0, plainMsg)?.label, "2026-11-30 08:31:05");
  assert.equal(formatMessageTime("2026-11-30T13:31:05Z", "wencai")?.label, "2026-11-30 21:31:05");
  assert.equal(formatMessageTime("2026-11-30", "aime")?.label, "2026-11-30");
});

test("extractTurnHistory packs prior QA turns cleanly from multi-turn trace or D.history", () => {
  const multiD = { product: "aime", input: { traces: [{ meta: {}, messages: [] }] } };
  const msgs = [
    { k: "user", blocks: [{ l: null, x: ["[2026-11-30T08:33:47-05:00] First question"] }, { l: "context:internal", x: ["hidden"] }] },
    { k: "llm", blocks: [{ l: "think", x: ["thinking..."] }, { l: "call:search", x: ["{}"] }] },
    { k: "llm", blocks: [{ l: null, x: ["First intermediate draft"] }] },
    { k: "answer", blocks: [{ l: null, x: ["First final answer"] }] },
    { k: "user", blocks: [{ l: null, x: ["[2026-11-30T08:36:20-05:00] Second question"] }] },
    { k: "llm", blocks: [{ l: "think", x: ["plan"] }] },
    { k: "llm", blocks: [{ l: null, x: ["Second fallback llm answer"] }] },
    { k: "user", blocks: [{ l: null, x: ["[2026-11-30T08:40:25-05:00] Current question"] }] },
    { k: "answer", blocks: [{ l: null, x: ["Current answer"] }] },
  ];
  const r1 = extractTurnHistory(multiD, 0, msgs);
  assert.equal(r1.source, "trace");
  assert.equal(r1.activeStartIdx, 7);
  assert.equal(r1.historyTurns.length, 2);
  assert.equal(r1.historyTurns[0].q, "First question");
  assert.equal(r1.historyTurns[0].a, "First final answer");
  assert.equal(r1.historyTurns[0].ts?.label, "2026-11-30 08:33:47");
  assert.equal(r1.historyTurns[1].q, "Second question");
  assert.equal(r1.historyTurns[1].a, "Second fallback llm answer");

  const extD = {
    product: "aime",
    history: [
      { q: "[2026-11-30T08:33:47-05:00] First question", a: "Old first answer", ts: "2026-11-30T08:33:47-05:00" },
      { q: "Second question", a: "Old second answer" },
    ],
  };
  const singleMsgs = [{ k: "user", blocks: [{ l: null, x: ["Current question"] }] }];
  const r2 = extractTurnHistory(extD, 0, singleMsgs);
  assert.equal(r2.source, "external");
  assert.equal(r2.activeStartIdx, 0);
  assert.equal(r2.historyTurns.length, 2);
  assert.equal(r2.historyTurns[0].q, "First question");
  assert.equal(r2.historyTurns[0].ts?.label, "2026-11-30 08:33:47");
  assert.equal(r2.historyTurns[1].a, "Old second answer");

  const mergedD = {
    product: "aime",
    history: [
      { q: "Zero question", a: "Zero answer" },
      { q: "First question", a: "First final answer" },
      { q: "Second question", a: "Second fallback llm answer" },
    ],
    input: { traces: [{ meta: {}, messages: [] }] },
  };
  const r3 = extractTurnHistory(mergedD, 0, msgs);
  assert.equal(r3.historyTurns.length, 3);
  assert.deepEqual(r3.historyTurns.map((h) => h.turnNo), [1, 2, 3]);
  assert.equal(r3.historyTurns[0].q, "Zero question");
  assert.equal(r3.historyTurns[2].qIdx, 4);
  assert.equal(r3.historyTurns[2].aIdx, 6);
});

test("isLongFoldText skips collapse chrome on short prompts and folds genuinely long text", () => {
  assert.equal(isLongFoldText("Should I buy google now? Give me a clear Buy / Watch / Avoid call with the top 3 reasons and the key risks — in plain terms."), false);
  assert.equal(isLongFoldText("line 1\nline 2\nline 3\nline 4"), false);
  assert.equal(isLongFoldText("line 1\nline 2\nline 3\nline 4\nline 5"), true);
  assert.equal(isLongFoldText("a".repeat(245)), true);
});

test("effectiveDetail flips cleanly between human_read and raw without mutating source, including merged sessions", () => {
  const part1 = traceDetail("t1", "人话总评", 1);
  part1.detail.human_read = true;
  part1.detail.attribution.turns[0].summary = "人话点评1";
  part1.detail.attribution.problems[0].label = "人话问题1";
  part1.detail.compact.turns = [{ turn: 0, plans: [{ c: "人话规划1", ev: [] }] }];
  part1.detail.raw_overlay = {
    summary: "原始总评",
    turns: { "0": "原始点评1" },
    problems: { "0": { label: "原始问题1" } },
    compact: { "0": { plans: { "0": "原始规划1" } } },
  };
  const part2 = traceDetail("t2", "", 1);
  part2.detail.human_read = true;
  part2.detail.attribution.turns[0].summary = "人话点评2";
  part2.detail.attribution.problems[0].label = "人话问题2";
  part2.detail.raw_overlay = {
    turns: { "0": "原始点评2" },
    problems: { "0": { label: "原始问题2" } },
  };
  const merged = mergeSessionDetails([part1, part2], { sp: "daily", m: "aime_expert", sid: "s1", q: "Q", d: "2026-12-01" }, "aime");
  assert.equal(canFlipHumanRead(merged, 0, false), true);
  assert.equal(canFlipHumanRead(merged, 1, false), true);
  assert.equal(effectiveDetail(merged, false).attribution.turns[1].summary, "人话点评2");
  const rawView = effectiveDetail(merged, true);
  assert.equal(rawView.attribution.summary, "原始总评");
  assert.equal(rawView.attribution.turns[0].summary, "原始点评1");
  assert.equal(rawView.attribution.turns[1].summary, "原始点评2");
  assert.equal(rawView.attribution.problems[0].label, "原始问题1");
  assert.equal(rawView.attribution.problems[1].label, "原始问题2");
  assert.equal(rawView.compact.turns[0].plans[0].c, "原始规划1");
  // Original human_read detail stays untouched
  assert.equal(merged.attribution.problems[1].label, "人话问题2");

  const btnHr = humanReadPillHTML({ humanRead: true, canFlip: true, showRaw: false });
  assert.match(btnHr, /<button[^>]*data-act="toggle-hr"[^>]*aria-pressed="false"/);
  assert.match(btnHr, />human_read</);
  const btnRaw = humanReadPillHTML({ humanRead: true, canFlip: true, showRaw: true });
  assert.match(btnRaw, /aria-pressed="true"/);
  assert.match(btnRaw, />raw</);
  const staticRaw = humanReadPillHTML({ humanRead: false, canFlip: false, showRaw: false });
  assert.match(staticRaw, /<span[^>]*is-static is-raw/);
  assert.doesNotMatch(staticRaw, /data-act="toggle-hr"/);
});
